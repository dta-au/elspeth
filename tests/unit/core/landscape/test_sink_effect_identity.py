"""Bounded lineage and deterministic sink-effect identity contracts."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from dataclasses import fields as dataclass_fields
from hashlib import sha256
from types import SimpleNamespace

import pytest
import yaml
from azure.storage.blob import BlobServiceClient
from rfc8785 import CanonicalizationError, IntegerDomainError

from elspeth.contracts.azure_storage import storage_endpoint
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.sink_effects import (
    AuditExportFormat,
    AuditExportSignedManifestInput,
    AuditExportSigningMode,
    AuditExportSnapshotChunkInput,
    SinkEffectAuditExportSnapshotInput,
    SinkEffectInputKind,
    SinkEffectMember,
    SinkEffectMemberCandidate,
    SinkEffectRole,
    _create_restricted_audit_export_snapshot_reader,
)
from elspeth.core.config import node_identity_config, sanitize_node_config_for_audit, sink_effect_target_config
from elspeth.core.landscape.execution import sink_effect_identity
from elspeth.core.landscape.execution.sink_effect_identity import (
    MAX_LINEAGE_DEPTH,
    MAX_LINEAGE_EVIDENCE_BYTES,
    MAX_LINEAGE_NODES_PER_MEMBER,
    MAX_LINEAGE_PARENTS,
    compute_audit_export_effect_identity,
    compute_pipeline_effect_identity,
    compute_pipeline_effect_request_hashes,
    compute_sink_effect_target_hash,
    resolve_sink_effect_members,
)
from elspeth.plugins.infrastructure.manager import PluginManager
from elspeth.plugins.infrastructure.secret_declarations import declared_plugin_secret_config_paths


@dataclass(frozen=True)
class _Token:
    token_id: str
    row_id: str
    run_id: str
    join_group_id: str | None = None
    lineage_path: tuple[LineageFrame, ...] = ()


@dataclass(frozen=True)
class _Row:
    row_id: str
    run_id: str
    ingest_sequence: int


@dataclass(frozen=True)
class _Parent:
    token_id: str
    parent_token_id: str
    ordinal: int


class _LineageSource:
    def __init__(
        self,
        *,
        tokens: tuple[_Token, ...],
        rows: tuple[_Row, ...],
        parents: tuple[_Parent, ...],
    ) -> None:
        self.query = self
        self.tokens = {token.token_id: token for token in tokens}
        self.rows = {row.row_id: row for row in rows}
        self.parents: dict[str, list[_Parent]] = {}
        for parent in parents:
            self.parents.setdefault(parent.token_id, []).append(parent)

    def get_tokens_by_ids(self, token_ids: tuple[str, ...]) -> list[_Token]:
        return [self.tokens[token_id] for token_id in token_ids if token_id in self.tokens]

    def get_token_parents_for_tokens(self, token_ids: tuple[str, ...]) -> list[_Parent]:
        return [parent for token_id in token_ids for parent in self.parents.get(token_id, ())]

    def get_rows_by_ids(self, row_ids: tuple[str, ...]) -> list[_Row]:
        return [self.rows[row_id] for row_id in row_ids if row_id in self.rows]


class _CountingLineageSource(_LineageSource):
    def __init__(self, *, tokens: tuple[_Token, ...], rows: tuple[_Row, ...], parents: tuple[_Parent, ...]) -> None:
        super().__init__(tokens=tokens, rows=rows, parents=parents)
        self.reads = {"tokens": 0, "parents": 0, "rows": 0}
        self.named = {"tokens": 0, "parents": 0, "rows": 0}

    def _count(self, kind: str, ids: tuple[str, ...]) -> None:
        self.reads[kind] += 1
        self.named[kind] += len(ids)

    def get_tokens_by_ids(self, token_ids: tuple[str, ...]) -> list[_Token]:
        self._count("tokens", token_ids)
        return super().get_tokens_by_ids(token_ids)

    def get_token_parents_for_tokens(self, token_ids: tuple[str, ...]) -> list[_Parent]:
        self._count("parents", token_ids)
        return super().get_token_parents_for_tokens(token_ids)

    def get_rows_by_ids(self, row_ids: tuple[str, ...]) -> list[_Row]:
        self._count("rows", row_ids)
        return super().get_rows_by_ids(row_ids)


def _candidate(token_id: str, value: int = 1) -> SinkEffectMemberCandidate:
    return SinkEffectMemberCandidate(token_id=token_id, row={"value": value})


def _logical_graph() -> tuple[_LineageSource, tuple[SinkEffectMemberCandidate, ...]]:
    tokens = tuple(
        _Token(token_id, row_id, "run-1")
        for token_id, row_id in (
            ("root", "row-0"),
            ("fork-0", "row-0"),
            ("fork-1", "row-0"),
            ("joined", "row-0"),
            ("next-root", "row-1"),
        )
    )
    rows = (_Row("row-0", "run-1", 0), _Row("row-1", "run-1", 1))
    parents = (
        _Parent("fork-0", "root", 0),
        _Parent("fork-1", "root", 1),
        _Parent("joined", "fork-0", 0),
        _Parent("joined", "fork-1", 1),
    )
    candidates = tuple(_candidate(token_id, index) for index, token_id in enumerate(("next-root", "joined", "fork-1", "fork-0")))
    return _LineageSource(tokens=tokens, rows=rows, parents=parents), candidates


def test_member_order_uses_ingest_then_recursive_parent_ordinals() -> None:
    source, candidates = _logical_graph()
    ordered = resolve_sink_effect_members(source, reversed(candidates))
    # Recursive tuple ordering is structural: the join begins with its
    # ordinal-zero parent's path and therefore sorts before the ordinal-one
    # fork sibling for the same ingest sequence.
    assert [member.token_id for member in ordered] == ["fork-0", "joined", "fork-1", "next-root"]
    assert [member.ordinal for member in ordered] == list(range(len(candidates)))
    assert ordered[0].lineage_json == "[[0,[]]]"
    assert ordered[1].lineage_json == "[[0,[[0,[]]]],[1,[[1,[]]]]]"
    assert ordered[2].lineage_json == "[[1,[]]]"


@pytest.mark.parametrize("sibling_count", [100, 500])
def test_shared_ancestors_are_read_once_and_a_level_at_a_time(sibling_count: int) -> None:
    depth = 16
    tokens = tuple(_Token(f"chain-{i}", "row-0", "run-1") for i in range(depth)) + tuple(
        _Token(f"member-{i}", "row-0", "run-1") for i in range(sibling_count)
    )
    parents = tuple(_Parent(f"chain-{i}", f"chain-{i - 1}", 0) for i in range(1, depth)) + tuple(
        _Parent(f"member-{i}", f"chain-{depth - 1}", i) for i in range(sibling_count)
    )
    source = _CountingLineageSource(tokens=tokens, rows=(_Row("row-0", "run-1", 0),), parents=parents)
    members = resolve_sink_effect_members(source, (_candidate(f"member-{i}") for i in range(sibling_count)))

    assert len(members) == sibling_count
    assert [member.token_id for member in members] == [f"member-{i}" for i in range(sibling_count)]
    # One read for each level, and each token and row named once.
    assert source.reads == {"tokens": depth + 1, "parents": depth + 1, "rows": 1}
    assert source.named == {"tokens": sibling_count + depth, "parents": sibling_count + depth, "rows": 1}


def test_the_reads_of_an_output_write_grow_by_the_page_of_its_members() -> None:
    def reads(members: int) -> dict[str, int]:
        source = _CountingLineageSource(
            tokens=tuple(_Token(f"t{i}", f"row-{i}", "run-1") for i in range(members)),
            rows=tuple(_Row(f"row-{i}", "run-1", i) for i in range(members)),
            parents=(),
        )
        resolved = resolve_sink_effect_members(source, tuple(_candidate(f"t{i}") for i in reversed(range(members))))
        assert [member.ingest_sequence for member in resolved] == list(range(members))
        return source.reads

    page = sink_effect_identity._MEMBER_PAGE
    assert reads(1) == reads(page) == {"tokens": 1, "parents": 1, "rows": 1}
    assert reads(page + 1) == {"tokens": 2, "parents": 2, "rows": 2}


def test_loading_ahead_stops_and_the_member_is_still_judged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Loading ahead ends one level past the bound. The resolver names the refusal."""
    source = _CountingLineageSource(
        tokens=tuple(_Token(f"t{i}", "row-0", "run-1") for i in range(12)),
        rows=(_Row("row-0", "run-1", 0),),
        parents=tuple(_Parent(f"t{i}", f"t{i - 1}", 0) for i in range(1, 12)),
    )
    loaded: list[int] = []
    load = sink_effect_identity._LineageQueryCache.load

    def counting(self: sink_effect_identity._LineageQueryCache, token_ids: tuple[str, ...]) -> None:
        load(self, token_ids)
        loaded.append(len(self._tokens))

    monkeypatch.setattr(sink_effect_identity._LineageQueryCache, "load", counting)
    monkeypatch.setattr(sink_effect_identity, "MAX_LINEAGE_NODES_PER_MEMBER", 3)
    with pytest.raises(AuditIntegrityError, match="node count exceeds 3"):
        resolve_sink_effect_members(source, (_candidate("t11"),))
    assert loaded == [4]


def test_shared_read_cache_does_not_waive_per_member_node_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _CountingLineageSource(
        tokens=tuple(_Token(f"t{i}", "row-0", "run-1") for i in range(5)),
        rows=(_Row("row-0", "run-1", 0),),
        parents=tuple(_Parent(f"t{i}", f"t{i - 1}", 0) for i in range(1, 5)),
    )
    monkeypatch.setattr(sink_effect_identity, "MAX_LINEAGE_NODES_PER_MEMBER", 4)
    assert len(resolve_sink_effect_members(source, (_candidate("t3"),))) == 1
    with pytest.raises(AuditIntegrityError, match="node count"):
        resolve_sink_effect_members(source, (_candidate("t3"), _candidate("t4")))


def test_shared_read_cache_does_not_waive_later_member_cycle() -> None:
    source = _CountingLineageSource(
        tokens=tuple(_Token(token_id, "row-0", "run-1") for token_id in ("root", "shared", "bad")),
        rows=(_Row("row-0", "run-1", 0),),
        parents=(_Parent("shared", "root", 0), _Parent("bad", "shared", 0), _Parent("bad", "bad", 1)),
    )
    assert len(resolve_sink_effect_members(source, (_candidate("shared"),))) == 1
    with pytest.raises(AuditIntegrityError, match="cycle"):
        resolve_sink_effect_members(source, (_candidate("shared"), _candidate("bad")))


def test_shared_read_cache_rejects_unrequested_parent_token() -> None:
    class UnexpectedParentSource(_LineageSource):
        def get_tokens_by_ids(self, token_ids: tuple[str, ...]) -> list[_Token]:
            return [*super().get_tokens_by_ids(token_ids), _Token("unexpected", "row-0", "run-1")]

    source = UnexpectedParentSource(
        tokens=(_Token("child", "row-0", "run-1"), _Token("parent", "row-0", "run-1")),
        rows=(_Row("row-0", "run-1", 0),),
        parents=(_Parent("child", "parent", 0),),
    )
    with pytest.raises(AuditIntegrityError, match="not asked for"):
        resolve_sink_effect_members(source, (_candidate("child"),))


@pytest.mark.parametrize(
    "corruption", ["cycle", "missing_parent", "duplicate_ordinal", "non_dense_ordinal", "cross_run", "repeated_parent"]
)
def test_lineage_corruption_fails_closed(corruption: str) -> None:
    tokens = [_Token("child", "row-0", "run-1"), _Token("parent", "row-0", "run-1")]
    parents = [_Parent("child", "parent", 0)]
    if corruption == "cycle":
        parents.append(_Parent("parent", "child", 0))
    elif corruption == "missing_parent":
        parents[0] = _Parent("child", "absent", 0)
    elif corruption == "duplicate_ordinal":
        tokens.append(_Token("other", "row-0", "run-1"))
        parents.append(_Parent("child", "other", 0))
    elif corruption == "non_dense_ordinal":
        tokens.append(_Token("other", "row-0", "run-1"))
        parents.append(_Parent("child", "other", 2))
    elif corruption == "cross_run":
        tokens[1] = _Token("parent", "row-x", "run-2")
    else:
        parents.append(_Parent("child", "parent", 1))
    source = _LineageSource(
        tokens=tuple(tokens),
        rows=(_Row("row-0", "run-1", 0), _Row("row-x", "run-2", 0)),
        parents=tuple(parents),
    )
    with pytest.raises(AuditIntegrityError):
        resolve_sink_effect_members(source, (_candidate("child"),))


@pytest.mark.parametrize(
    ("limit_name", "source", "candidate"),
    [
        (
            "depth",
            _LineageSource(
                tokens=tuple(_Token(f"t{i}", "row-0", "run-1") for i in range(MAX_LINEAGE_DEPTH + 2)),
                rows=(_Row("row-0", "run-1", 0),),
                parents=tuple(_Parent(f"t{i}", f"t{i - 1}", 0) for i in range(1, MAX_LINEAGE_DEPTH + 2)),
            ),
            _candidate(f"t{MAX_LINEAGE_DEPTH + 1}"),
        ),
        (
            "fan-in",
            _LineageSource(
                tokens=tuple(
                    [_Token("child", "row-0", "run-1")] + [_Token(f"p{i}", "row-0", "run-1") for i in range(MAX_LINEAGE_PARENTS + 1)]
                ),
                rows=(_Row("row-0", "run-1", 0),),
                parents=tuple(_Parent("child", f"p{i}", i) for i in range(MAX_LINEAGE_PARENTS + 1)),
            ),
            _candidate("child"),
        ),
    ],
)
def test_lineage_resource_limits_fail_closed(limit_name: str, source: _LineageSource, candidate: SinkEffectMemberCandidate) -> None:
    with pytest.raises(AuditIntegrityError, match=limit_name):
        resolve_sink_effect_members(source, (candidate,))


def test_lineage_contract_limits_are_exact() -> None:
    assert (MAX_LINEAGE_DEPTH, MAX_LINEAGE_NODES_PER_MEMBER, MAX_LINEAGE_PARENTS, MAX_LINEAGE_EVIDENCE_BYTES) == (
        256,
        4096,
        1024,
        64 * 1024,
    )


def test_relation_child_mismatch_and_claimed_lineage_without_parent_fail_closed() -> None:
    row = _Row("row-0", "run-1", 0)
    mismatched = _LineageSource(
        tokens=(_Token("child", "row-0", "run-1"), _Token("parent", "row-0", "run-1")),
        rows=(row,),
        parents=(_Parent("different-child", "parent", 0),),
    )
    # Route the corrupt row through the child's lookup bucket, as a damaged
    # loader/query could do despite its embedded child ID.
    mismatched.parents["child"] = list(mismatched.parents.pop("different-child"))
    with pytest.raises(AuditIntegrityError, match="relation child"):
        resolve_sink_effect_members(mismatched, (_candidate("child"),))

    missing_relation = _LineageSource(
        tokens=(_Token("child", "row-0", "run-1", lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fork-1", member_key="a"),)),),
        rows=(row,),
        parents=(),
    )
    with pytest.raises(AuditIntegrityError, match="claims lineage"):
        resolve_sink_effect_members(missing_relation, (_candidate("child"),))


def test_parent_row_ownership_corruption_fails_closed() -> None:
    source = _LineageSource(
        tokens=(_Token("child", "row-0", "run-1"), _Token("parent", "row-x", "run-1")),
        rows=(_Row("row-0", "run-1", 0), _Row("row-x", "run-1", 1)),
        parents=(_Parent("child", "parent", 0),),
    )
    with pytest.raises(AuditIntegrityError, match="row"):
        resolve_sink_effect_members(source, (_candidate("child"),))


def test_lineage_node_and_evidence_limits_fail_closed() -> None:
    # 1 root + 1,024 parents + 4 unique grandparents each exceeds 4,096
    # visited nodes without exceeding either depth or per-token fan-in.
    node_tokens = [_Token("root", "row-0", "run-1")]
    node_parents: list[_Parent] = []
    for parent_index in range(MAX_LINEAGE_PARENTS):
        parent_id = f"p{parent_index}"
        node_tokens.append(_Token(parent_id, "row-0", "run-1"))
        node_parents.append(_Parent("root", parent_id, parent_index))
        for child_index in range(4):
            grandparent_id = f"g{parent_index}-{child_index}"
            node_tokens.append(_Token(grandparent_id, "row-0", "run-1"))
            node_parents.append(_Parent(parent_id, grandparent_id, child_index))
    node_source = _LineageSource(
        tokens=tuple(node_tokens),
        rows=(_Row("row-0", "run-1", 0),),
        parents=tuple(node_parents),
    )
    with pytest.raises(AuditIntegrityError, match="node count"):
        resolve_sink_effect_members(node_source, (_candidate("root"),))

    # A bounded shared ancestor chain is repeated structurally beneath 1,000
    # distinct root parents. Unique visited nodes remain below 4,096, while
    # the canonical evidence necessarily exceeds 64 KiB.
    evidence_tokens = [_Token("root", "row-0", "run-1")]
    evidence_parents: list[_Parent] = []
    for depth in range(101):
        evidence_tokens.append(_Token(f"chain-{depth}", "row-0", "run-1"))
        if depth:
            evidence_parents.append(_Parent(f"chain-{depth}", f"chain-{depth - 1}", 0))
    for parent_index in range(1_000):
        parent_id = f"repeat-{parent_index}"
        evidence_tokens.append(_Token(parent_id, "row-0", "run-1"))
        evidence_parents.append(_Parent("root", parent_id, parent_index))
        evidence_parents.append(_Parent(parent_id, "chain-100", parent_index))
    evidence_source = _LineageSource(
        tokens=tuple(evidence_tokens),
        rows=(_Row("row-0", "run-1", 0),),
        parents=tuple(evidence_parents),
    )
    with pytest.raises(AuditIntegrityError, match="lineage evidence"):
        resolve_sink_effect_members(evidence_source, (_candidate("root"),))


def test_state_attempt_ids_do_not_change_effect_identity() -> None:
    source, candidates = _logical_graph()
    members = resolve_sink_effect_members(source, candidates)
    first = compute_pipeline_effect_identity(
        run_id="run-1",
        sink_node_id="sink-1",
        role=SinkEffectRole.PRIMARY,
        sink_config={"format": "json"},
        target_config={"path": "safe/output.json"},
        members=members,
    )
    first_resolution = SimpleNamespace(members=members, current_state_ids=("state-attempt-0",))
    second_resolution = SimpleNamespace(members=members, current_state_ids=("state-attempt-1",))
    second = compute_pipeline_effect_identity(
        run_id="run-1",
        sink_node_id="sink-1",
        role=SinkEffectRole.PRIMARY,
        sink_config={"format": "json"},
        target_config={"path": "safe/output.json"},
        members=second_resolution.members,
    )
    assert first_resolution.current_state_ids != second_resolution.current_state_ids
    assert first == second
    assert first.member_ids == tuple(member.member_effect_id for member in first.members)
    assert all(first.member_ids)
    for identifier in (
        first.effect_id,
        first.artifact_id,
        first.artifact_idempotency_key,
        first.stream_id,
        *first.member_ids,
    ):
        assert len(identifier) == 64
        int(identifier, 16)


def test_failsink_identity_binds_each_members_primary_effect_id() -> None:
    source, candidates = _logical_graph()
    members = resolve_sink_effect_members(source, candidates)
    first_members = tuple(replace(member, primary_effect_id="a" * 64) for member in members)
    second_members = tuple(replace(member, primary_effect_id="b" * 64) for member in members)

    def identity(bound_members):
        return compute_pipeline_effect_identity(
            run_id="run-1",
            sink_node_id="failsink-1",
            role=SinkEffectRole.FAILSINK,
            sink_config={"format": "json"},
            target_config={"path": "safe/failsink.json"},
            members=bound_members,
        )

    first = identity(first_members)
    second = identity(second_members)

    assert first.membership_or_manifest_hash != second.membership_or_manifest_hash
    assert first.effect_id != second.effect_id


def test_pipeline_identity_binds_ordered_payload_and_safe_target_without_leaking_values() -> None:
    source, candidates = _logical_graph()
    members = resolve_sink_effect_members(source, candidates)
    baseline = compute_pipeline_effect_identity(
        run_id="run-1",
        sink_node_id="sink-1",
        role=SinkEffectRole.PRIMARY,
        sink_config={"format": "json"},
        target_config={"bucket": "public-output", "prefix": "daily"},
        members=members,
    )
    changed = compute_pipeline_effect_identity(
        run_id="run-1",
        sink_node_id="sink-1",
        role=SinkEffectRole.PRIMARY,
        sink_config={"format": "json"},
        target_config={"bucket": "public-output", "prefix": "weekly"},
        members=members,
    )
    assert baseline.effect_id != changed.effect_id
    assert baseline.stream_id != changed.stream_id
    rendered = repr(baseline)
    assert "public-output" not in rendered and "daily" not in rendered
    with pytest.raises(ValueError, match="credential-free"):
        compute_pipeline_effect_identity(
            run_id="run-1",
            sink_node_id="sink-1",
            role=SinkEffectRole.PRIMARY,
            sink_config={"format": "json"},
            target_config={"url": "https://user:pass@example.com/x"},
            members=members,
        )


def _export_input() -> SinkEffectAuditExportSnapshotInput:
    chunk_bytes = b'{"record":1}\n'
    chunk_hash = sha256(chunk_bytes).hexdigest()
    chunk = AuditExportSnapshotChunkInput(0, f"sha256:{chunk_hash}", chunk_hash, len(chunk_bytes), 1)
    manifest_bytes = (
        b'{"chunk_count":1,"derivation_version":"audit-export-derivation-v1","export_format":"json",'
        b'"exported_at":"2026-07-16T01:02:03.456789Z","final_hash":"' + b"6" * 64 + b'",'
        b'"hash_algorithm":"sha256","last_chunk_seal_hash":"' + b"7" * 64 + b'","manifest_hash":"' + b"3" * 64 + b'",'
        b'"record_chain_algorithm":"sha256_concat_record_sha256_v1","record_count":1,"record_type":"manifest",'
        b'"registry_key_hash":"' + b"2" * 64 + b'","run_id":"source-run-1","schema":"elspeth.audit-export-manifest.v2",'
        b'"signature":null,"signature_algorithm":"unsigned","signature_key_id":"UNSIGNED","snapshot_hash":"' + b"4" * 64 + b'",'
        b'"snapshot_id":"' + b"1" * 64 + b'","snapshot_seal_hash":"' + b"8" * 64 + b'",'
        b'"source_completed_at":"2026-07-16T01:02:03.456789Z","source_status":"completed","total_bytes":13}'
    )
    manifest_hash = sha256(manifest_bytes).hexdigest()
    descriptor = AuditExportSignedManifestInput(
        content_ref=f"sha256:{manifest_hash}",
        content_hash=manifest_hash,
        size_bytes=len(manifest_bytes),
        manifest_schema="elspeth.audit-export-manifest.v2",
        derivation_version="audit-export-derivation-v1",
        signature_algorithm=AuditExportSigningMode.UNSIGNED,
        signature_key_id="UNSIGNED",
        record_chain_algorithm="sha256_concat_record_sha256_v1",
        final_hash="6" * 64,
        signature=None,
    )
    objects = {chunk.content_ref: chunk_bytes, descriptor.content_ref: manifest_bytes}
    reader = _create_restricted_audit_export_snapshot_reader(
        snapshot_id="1" * 64,
        source_run_id="source-run-1",
        registry_key_hash="2" * 64,
        manifest_hash="3" * 64,
        snapshot_hash="4" * 64,
        export_format=AuditExportFormat.JSON,
        signing_mode=AuditExportSigningMode.UNSIGNED,
        signer_key_id="UNSIGNED",
        record_count=1,
        total_bytes=len(chunk_bytes),
        serialization_version="audit-export-v4",
        exported_at="2026-07-16T01:02:03.456789Z",
        source_completed_at="2026-07-16T01:02:03.456789Z",
        source_status="completed",
        last_chunk_seal_hash="7" * 64,
        snapshot_seal_hash="8" * 64,
        chunks=(chunk,),
        signed_manifest=descriptor,
        store_resolver=objects.__getitem__,
        record_counter=lambda content: content.count(b"\n"),
        signed_manifest_verifier=lambda _content, _descriptor: None,
    )
    return SinkEffectAuditExportSnapshotInput(
        snapshot_id="1" * 64,
        source_run_id="source-run-1",
        registry_key_hash="2" * 64,
        manifest_hash="3" * 64,
        snapshot_hash="4" * 64,
        serialization_version="audit-export-v4",
        export_format=AuditExportFormat.JSON,
        signing_mode=AuditExportSigningMode.UNSIGNED,
        signer_key_id="UNSIGNED",
        record_count=1,
        total_bytes=len(chunk_bytes),
        chunk_count=1,
        chunks=(chunk,),
        signed_manifest=descriptor,
        reader=reader,
    )


def test_audit_export_identity_binds_manifest_without_synthetic_members() -> None:
    snapshot = _export_input()
    identity = compute_audit_export_effect_identity(
        snapshot,
        {"path": "safe/export.json"},
        sink_node_id="audit-export",
        role=SinkEffectRole.PRIMARY,
    )
    assert identity.input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT
    assert identity.member_ids == ()
    assert identity.members == ()
    assert identity.snapshot_hash == snapshot.snapshot_hash


def test_exact_final_manifest_descriptor_converges_across_reader_instances() -> None:
    first = _export_input()
    second = _export_input()
    assert first.reader is not second.reader
    assert compute_audit_export_effect_identity(
        first, {"path": "safe/export.json"}, sink_node_id="audit-export", role=SinkEffectRole.PRIMARY
    ) == compute_audit_export_effect_identity(
        second, {"path": "safe/export.json"}, sink_node_id="audit-export", role=SinkEffectRole.PRIMARY
    )


def test_export_cross_mapping_fails_before_hashing() -> None:
    snapshot = _export_input()
    # Explicit field-by-field copy of the owned snapshot input: the forgery has to
    # carry every field, and the coverage assertion below fails if the dataclass
    # grows one, so the lookalike can never go stale and pass vacuously.
    forged_fields: dict[str, object] = {
        "snapshot_id": snapshot.snapshot_id,
        "source_run_id": snapshot.source_run_id,
        "registry_key_hash": snapshot.registry_key_hash,
        "manifest_hash": snapshot.manifest_hash,
        "snapshot_hash": snapshot.snapshot_hash,
        "serialization_version": snapshot.serialization_version,
        "export_format": snapshot.export_format,
        "signing_mode": snapshot.signing_mode,
        "signer_key_id": snapshot.signer_key_id,
        "record_count": snapshot.record_count,
        "total_bytes": snapshot.total_bytes,
        "chunk_count": snapshot.chunk_count,
        "chunks": snapshot.chunks,
        "signed_manifest": snapshot.signed_manifest,
        "reader": snapshot.reader,
    }
    declared = {field.name for field in dataclass_fields(SinkEffectAuditExportSnapshotInput)}
    assert forged_fields.keys() == declared, (
        f"forged lookalike drifted from SinkEffectAuditExportSnapshotInput: "
        f"missing={declared - forged_fields.keys()}, extra={forged_fields.keys() - declared}"
    )
    forged = SimpleNamespace(**forged_fields)
    forged.signer_key_id = "different-key"
    with pytest.raises((TypeError, ValueError), match=r"signer|snapshot"):
        compute_audit_export_effect_identity(forged, {"path": "safe/export.json"}, sink_node_id="audit-export", role=SinkEffectRole.PRIMARY)


def _plain_member(ordinal: int, **changes: object) -> SinkEffectMember:
    row = {"v": ordinal}
    lineage_json = "[]"
    member = SinkEffectMember(
        ordinal=ordinal,
        token_id=f"token-{ordinal}",
        row_id=f"row-{ordinal}",
        ingest_sequence=ordinal,
        lineage_json=lineage_json,
        lineage_hash=sha256(lineage_json.encode()).hexdigest(),
        payload_hash=sha256(canonical_json(row).encode()).hexdigest(),
        row=row,
    )
    return replace(member, **changes) if changes else member


def _raising_members() -> Iterator[SinkEffectMember]:
    raise RuntimeError("members iterated")
    yield _plain_member(0)


def _nested(depth: int, value: object) -> object:
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize(
    "large",
    [
        pytest.param({f"c{number}": "str" for number in range(600)}, id="wide mapping"),
        pytest.param([f"c{number}: str" for number in range(600)], id="wide list"),
        pytest.param([["a: str"] * 100] * 50, id="many values"),
        pytest.param(_nested(40, "text"), id="deep"),
        pytest.param("word " * 60_000, id="long text"),
    ],
)
def test_the_size_of_the_settings_is_no_credential_and_hides_none(large: object) -> None:
    assert compute_sink_effect_target_hash({"fields": large, "path": "out.csv"})
    with pytest.raises(ValueError, match="target_config must be credential-free"):
        compute_sink_effect_target_hash({"fields": large, "url": "https://user:pass@example.com/x"})
    with pytest.raises(ValueError, match="target_config must be credential-free"):
        compute_sink_effect_target_hash({"fields": [large, {"value": "ghp_" + "a" * 36}]})


def _example_options() -> dict[str, dict[str, object]]:
    """The options each registered output shows as its example, with an address in the place of a deployment's own."""
    manager = PluginManager()
    manager.register_builtin_plugins()
    options = {sink.name: next(iter(yaml.safe_load(sink.example_use or "")["sinks"].values()))["options"] for sink in manager.get_sinks()}
    options["database"]["url"] = "postgresql+psycopg://writer@records.example.org:5432/results?sslmode=require"
    return options


def test_the_options_of_every_output_without_a_credential_are_read_as_they_are() -> None:
    options = _example_options()
    assert {"azure_blob", "csv", "database", "dataverse", "json"} <= options.keys()
    for plugin, example in options.items():
        assert sink_effect_target_config(example, plugin_name=plugin) == example, plugin
        assert node_identity_config(example, plugin_name=plugin) == example, plugin


def test_each_declared_output_credential_is_removed_before_effect_hash() -> None:
    manager = PluginManager()
    manager.register_builtin_plugins()
    plain_value = "invented declared output option material"
    seen: set[tuple[str, tuple[str, ...]]] = set()

    for sink in manager.get_sinks():
        for path in declared_plugin_secret_config_paths(sink):
            assert path
            options: dict[str, object] = {"ordinary_option": "ordinary output option material"}
            target = options
            for field in path[:-1]:
                child: dict[str, object] = {}
                target[field] = child
                target = child
            target[path[-1]] = plain_value

            hash_input = sink_effect_target_config(options, plugin_name=sink.name)

            assert plain_value not in canonical_json(hash_input), (sink.name, path)
            assert compute_sink_effect_target_hash(hash_input)
            seen.add((sink.name, path))

    assert ("database", ("url",)) in seen
    assert ("dataverse", ("auth", "client_secret")) in seen
    assert ("power_automate", ("auth", "trigger_url_secret")) in seen


_SECRET = "only-in-the-settings-Zq7"


@pytest.mark.parametrize(
    ("plugin", "changed"),
    [
        ("azure_blob", {"connection_string": f"AccountName=a;AccountKey={_SECRET}"}),
        ("azure_blob", {"sas_token": f"sv=1&sig={_SECRET}"}),
        ("azure_blob", {"client_secret": _SECRET}),
        ("dataverse", {"auth": {"method": "service_principal", "client_secret": _SECRET}}),
        ("database", {"url": f"postgresql+psycopg://writer:{_SECRET}@records.example.org/results"}),
        ("database", {"url": f"postgresql+psycopg://records.example.org/results?user=writer&password={_SECRET}"}),
        ("csv", {"headers": {"customer_key": _SECRET}}),
        ("dataverse", {"lookups": {"customer_key": {"target_entity": "accounts", "target_field": _SECRET}}}),
        ("csv", {"parts": [{"api_key": _SECRET}]}),
    ],
    ids=["connection_string", "sas_token", "client_secret", "nested_client_secret", "url", "url_query", "column_title", "lookup", "list"],
)
def test_the_identity_holds_neither_a_credential_nor_its_fingerprint(
    monkeypatch: pytest.MonkeyPatch, plugin: str, changed: dict[str, object]
) -> None:
    options = _example_options()[plugin]
    hashes = set()
    # An empty key counts as none.
    for key in ("one-key", "another-key", ""):
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        target = sink_effect_target_config({**options, **changed}, plugin_name=plugin)
        assert _SECRET not in canonical_json(target)
        hashes.add(compute_sink_effect_target_hash(target))
    assert len(hashes) == 1
    assert hashes != {compute_sink_effect_target_hash(options)}


_ACCOUNT = "DefaultEndpointsProtocol=https;AccountName=results;AccountKey=first;EndpointSuffix=core.windows.net"
_ENDPOINT = "BlobEndpoint=https://results.example.org/box;SharedAccessSignature=sv=1&sig=first"
_DATABASE = "postgresql+psycopg://writer:first@records.example.org/results"


def _target_hash(plugin: str, option: str, value: str) -> str:
    return compute_sink_effect_target_hash(sink_effect_target_config({option: value, "table": "people"}, plugin_name=plugin))


@pytest.mark.parametrize(
    ("plugin", "option", "address"),
    [
        ("azure_blob", "connection_string", _ACCOUNT),
        ("azure_blob", "connection_string", _ENDPOINT),
        ("azure_blob", "connection_string", "BlobEndpoint=https://results.example.org/box?sv=1&sig=first"),
        ("azure_blob", "connection_string", "BlobEndpoint=https://writer:first@results.example.org/box"),
        ("database", "url", _DATABASE),
        ("database", "url", "postgresql+psycopg://records.example.org/results?user=writer&password=first"),
        ("database", "url", "mysql://writer:first@records.example.org/results"),  # secret-scan: allow-this-line
    ],
    ids=["account", "endpoint", "endpoint_query", "endpoint_login", "database", "database_query", "database_refused"],
)
def test_the_identity_stays_when_only_the_credential_changes(plugin: str, option: str, address: str) -> None:
    assert address.count("first") == 1
    assert _target_hash(plugin, option, address) == _target_hash(plugin, option, address.replace("first", "second"))


@pytest.mark.parametrize(
    "connection_string",
    [
        _ACCOUNT,
        "AccountName=results;AccountKey=first",
        _ENDPOINT,
        "UseDevelopmentStorage=true",
        f"UseDevelopmentStorage=true;{_ACCOUNT}",
        "AccountName=other;AccountKey=first;BlobEndpoint=http://127.0.0.1:10000/results",
    ],
)
def test_the_identity_names_the_endpoint_that_the_client_uses(connection_string: str) -> None:
    client = BlobServiceClient.from_connection_string(connection_string)
    used = client.url.partition("://")[2].partition("?")[0].rstrip("/")
    assert storage_endpoint(connection_string) == used


@pytest.mark.parametrize("empty", [None, "", {}, []], ids=["none", "text", "mapping", "list"])
def test_an_empty_value_is_no_credential_of_an_output(empty: object) -> None:
    assert sink_effect_target_config({"client_secret": empty}, plugin_name="azure_blob") == {"client_secret": empty}


_NODE_OPTIONS: dict[str, object] = {
    "api_key": "first",
    "fields": {"customer_key": 50, "id": 3},
    "lookups": {"customer_key": {"target_entity": "accounts", "client_secret": "first"}},
    "queries": [{"token": ["a", "b"], "password": "first"}],
    "secret": True,
}


def test_the_identity_of_a_node_hides_what_its_record_hides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "one-key")
    identity = node_identity_config(_NODE_OPTIONS, plugin_name="llm")
    assert identity == sanitize_node_config_for_audit(_NODE_OPTIONS, plugin_name="llm")
    assert "first" not in canonical_json(identity)


@pytest.mark.parametrize("key", ["", "one-key"], ids=["no_key", "key"])
def test_the_identity_of_a_node_reads_every_value_that_is_no_text(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    if key:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    else:
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    changes: list[dict[str, object]] = [
        {},
        {"fields": {"customer_key": 2, "id": 3}},
        {"lookups": {"customer_key": {"target_entity": "contacts", "client_secret": "first"}}},
        {"queries": [{"token": ["a", "c"], "password": "first"}]},
        {"secret": False},
        {"secret": "true"},
    ]
    identities = {canonical_json(node_identity_config({**_NODE_OPTIONS, **change}, plugin_name="llm")) for change in changes}
    assert len(identities) == len(changes)
    if key:
        assert "first" not in "".join(identities)
    else:
        assert "first" in "".join(identities)


def test_the_identity_of_a_node_changes_with_its_credential_and_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    def identity(plugin: str, option: str, value: str) -> str:
        cleaned = canonical_json(node_identity_config({option: value}, plugin_name=plugin))
        assert "first" not in cleaned and "second" not in cleaned
        return cleaned

    for plugin, option, address in (("azure_blob", "connection_string", _ACCOUNT), ("database", "url", _DATABASE)):
        seen = set()
        for key in ("one-key", "another-key"):
            monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
            seen |= {identity(plugin, option, address), identity(plugin, option, address.replace("first", "second"))}
        assert len(seen) == 4


@pytest.mark.parametrize("key", [None, "one-key"], ids=["developer_mode", "fingerprinted"])
def test_database_node_identity_records_password_presence_without_the_password(
    monkeypatch: pytest.MonkeyPatch,
    key: str | None,
) -> None:
    if key is None:
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    else:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

    with_password = node_identity_config({"url": _DATABASE}, plugin_name="database")
    without_password = node_identity_config({"url": _DATABASE.replace(":first@", "@")}, plugin_name="database")

    assert with_password != without_password
    assert "first" not in canonical_json(with_password)
    if key is None:
        assert with_password == sanitize_node_config_for_audit({"url": _DATABASE}, plugin_name="database")
        assert with_password["url_password_redacted"] is True


@pytest.mark.parametrize(
    ("plugin", "option", "address", "part"),
    [
        ("azure_blob", "connection_string", _ACCOUNT, "AccountName=results"),
        ("azure_blob", "connection_string", _ACCOUNT, "core.windows.net"),
        ("azure_blob", "connection_string", _ENDPOINT, "results.example.org"),
        ("azure_blob", "connection_string", _ENDPOINT, "/box"),
        ("database", "url", _DATABASE, "records.example.org"),
        ("database", "url", _DATABASE, "/results"),
        ("database", "url", _DATABASE, "writer"),
    ],
)
def test_the_identity_changes_with_the_address_beside_a_credential(plugin: str, option: str, address: str, part: str) -> None:
    assert address.count(part) == 1
    assert _target_hash(plugin, option, address) != _target_hash(plugin, option, address.replace(part, f"{part}2"))


_GOOD_PIPELINE_INPUT: dict[str, object] = {
    "run_id": "run-1",
    "sink_node_id": "sink-1",
    "role": SinkEffectRole.PRIMARY,
    "sink_config": {"format": "json"},
    "target_config": {"path": "safe/output.json"},
    "members": (_plain_member(0), _plain_member(1)),
}

# (input change, exact exception type, exact message), in the full identity's refusal order.
_PIPELINE_REFUSALS: dict[str, tuple[dict[str, object], type[BaseException], str]] = {
    "role_not_exact": ({"role": "primary"}, TypeError, "role must be exact SinkEffectRole"),
    "run_id_empty": ({"run_id": ""}, ValueError, "run_id and sink_node_id must be non-empty"),
    "sink_node_id_empty": ({"sink_node_id": ""}, ValueError, "run_id and sink_node_id must be non-empty"),
    "members_empty": ({"members": ()}, ValueError, "pipeline identity requires exact non-empty members"),
    "member_not_exact": ({"members": (_plain_member(0), object())}, ValueError, "pipeline identity requires exact non-empty members"),
    "members_not_dense": ({"members": (_plain_member(0), _plain_member(2))}, ValueError, "pipeline members must be dense and ordered"),
    "members_reversed": ({"members": (_plain_member(1), _plain_member(0))}, ValueError, "pipeline members must be dense and ordered"),
    "sink_config_credential": ({"sink_config": {"value": "ghp_" + "a" * 36}}, ValueError, "sink_config must be credential-free"),
    "target_config_credential": (
        {"target_config": {"url": "https://user:pass@example.com/x"}},
        ValueError,
        "target_config must be credential-free",
    ),
    # Two defects: the earlier check wins, before members are iterated.
    "role_and_members_none": ({"role": "primary", "members": None}, TypeError, "role must be exact SinkEffectRole"),
    "run_id_and_raising_members": ({"run_id": "", "members": _raising_members()}, ValueError, "run_id and sink_node_id must be non-empty"),
    "members_and_sink_config": (
        {"members": (_plain_member(0), _plain_member(2)), "sink_config": {"value": "ghp_" + "a" * 36}},
        ValueError,
        "pipeline members must be dense and ordered",
    ),
    # Refused by the identity encodings, not by an explicit check.
    "ingest_sequence_beyond_2_53": (
        {"members": (_plain_member(0), _plain_member(1, ingest_sequence=2**53))},
        IntegerDomainError,
        "9007199254740992 exceeds safe integer domain for JSON floats",
    ),
    "run_id_lone_surrogate": ({"run_id": "run-\ud800"}, CanonicalizationError, "input contains non-UTF-8 codepoints"),
    "sink_node_id_lone_surrogate": ({"sink_node_id": "sink-\udfff"}, CanonicalizationError, "input contains non-UTF-8 codepoints"),
    "token_id_lone_surrogate": (
        {"members": (_plain_member(0, token_id="token-\ud800"), _plain_member(1))},
        CanonicalizationError,
        "input contains non-UTF-8 codepoints",
    ),
    "row_id_lone_surrogate": (
        {"members": (_plain_member(0), _plain_member(1, row_id="row-\udc00"))},
        CanonicalizationError,
        "input contains non-UTF-8 codepoints",
    ),
}


@pytest.mark.parametrize("function", [compute_pipeline_effect_identity, compute_pipeline_effect_request_hashes])
@pytest.mark.parametrize("case", list(_PIPELINE_REFUSALS))
def test_pipeline_identity_and_request_hashes_refuse_alike_in_order(function: Callable[..., object], case: str) -> None:
    """The engine's request-hash path refuses exactly what the full identity
    refuses, with the same exception and message and in the same order, before
    the caller persists anything."""
    change, error_type, message = _PIPELINE_REFUSALS[case]
    if case == "run_id_and_raising_members":
        change = {**change, "members": _raising_members()}
    with pytest.raises(error_type) as caught:
        function(**{**_GOOD_PIPELINE_INPUT, **change})
    assert type(caught.value) is error_type
    assert str(caught.value) == message


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"members": [_plain_member(0), _plain_member(1)]},
        {"members": (_plain_member(0), _plain_member(1, ingest_sequence=2**53 - 1))},
        {"run_id": "run-é中"},
        {"role": SinkEffectRole.FAILSINK, "sink_node_id": "failsink-1"},
    ],
    ids=["tuple", "list", "max_safe_ingest_sequence", "non_ascii_run_id", "failsink"],
)
def test_request_hashes_are_the_full_identitys_two_hashes(change: dict[str, object]) -> None:
    pipeline_input = {**_GOOD_PIPELINE_INPUT, **change}
    identity = compute_pipeline_effect_identity(**pipeline_input)
    assert compute_pipeline_effect_request_hashes(**pipeline_input) == (identity.config_hash, identity.requested_target_hash)
