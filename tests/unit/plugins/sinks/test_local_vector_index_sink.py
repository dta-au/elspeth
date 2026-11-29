"""Local vector index sink: config, start checks, member partition, commit and reconcile.

The store is the in-memory ``MemoryVectorStore`` behind the owned store
boundary, substituted for the embedded store at ``open_local_vector_store``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import create_autospec

import pytest

from elspeth.contracts.contexts import LifecycleContext
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json as contract_canonical_json
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.sink_effects import (
    ResolvedSinkEffectMode,
    RestrictedSinkEffectContext,
    SinkEffectDescriptorMode,
    SinkEffectExecutionPurpose,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileKind,
)
from elspeth.plugins.infrastructure.clients.embedding import (
    EmbeddingIdentity,
    HashingEmbedder,
    HashingEmbeddingConfig,
    OpenAICompatibleVectorsConfig,
    openai_compatible_identity,
)
from elspeth.plugins.infrastructure.clients.retrieval.local_vector import LocalVectorStoreError, StoredPoint
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sinks import local_vector_index_sink as sink_module
from elspeth.plugins.sinks.local_vector_index_sink import LocalVectorIndexSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.local_vector_store import MemoryVectorStore

_SENTINEL = "SNTL_LVIDX_VALUE_7731"
_EMBEDDER = HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=128))


def _config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "collection": "approved_documents",
        "persist_directory": "outputs/vector-store",
        "embedding": {"provider": "hashing", "dimensions": 128},
        "field_mapping": {"id_field": "doc_id", "content_field": "body", "metadata_fields": ["title", "rank"]},
        "schema": {"mode": "observed"},
    }
    config.update(overrides)
    return config


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryVectorStore:
    memory = MemoryVectorStore(_EMBEDDER, exists=False)
    opened: list[object] = []

    def open_store(connection: object, *, create: bool) -> MemoryVectorStore:
        # The index sink always creates the store file when it is absent.
        assert create is True
        opened.append(connection)
        return memory

    monkeypatch.setattr(sink_module, "open_local_vector_store", open_store)
    return memory


def _ctx() -> RestrictedSinkEffectContext:
    return RestrictedSinkEffectContext(
        run_id="run-1",
        run_started_at=datetime(2026, 11, 29, tzinfo=UTC),
        operation_id="operation-1",
        sink_node_id="sink-1",
    )


def _started_sink(**overrides: Any) -> LocalVectorIndexSink:
    sink = inject_write_failure(LocalVectorIndexSink(_config(**overrides)))
    sink.on_start(_lifecycle_ctx())
    return sink


def _lifecycle_ctx() -> Any:
    ctx = create_autospec(LifecycleContext, instance=True, spec_set=True)
    ctx.run_id = "run-1"
    ctx.node_id = "sink-node"
    ctx.landscape = None
    ctx.rate_limit_registry = None
    return ctx


def _member(ordinal: int, row: dict[str, object]) -> SinkEffectMember:
    lineage_json = "[]"
    return SinkEffectMember(
        ordinal=ordinal,
        token_id=f"token-{ordinal}",
        row_id=f"row-{ordinal}",
        ingest_sequence=ordinal,
        lineage_json=lineage_json,
        lineage_hash=hashlib.sha256(lineage_json.encode()).hexdigest(),
        payload_hash=hashlib.sha256(contract_canonical_json(row).encode()).hexdigest(),
        row=row,
        member_effect_id=stable_hash({"effect": "b" * 64, "ordinal": ordinal}),
    )


def _prepare(
    sink: LocalVectorIndexSink, rows: list[dict[str, object]]
) -> tuple[SinkEffectPlan, tuple[SinkEffectMember, ...], SinkEffectPipelineMembersInput]:
    members = tuple(_member(ordinal, row) for ordinal, row in enumerate(rows))
    effect_input = SinkEffectPipelineMembersInput(members, members, len(members))
    ctx = _ctx()
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id="b" * 64, target="{}", predecessor_descriptor=None), ctx)
    plan = sink.prepare_effect(SinkEffectPrepareRequest(effect_id="b" * 64, effect_input=effect_input, inspection=inspection), ctx)
    return plan, members, effect_input


def _row(doc_id: object = "doc-1", body: str = "Refunds take ten working days.", **extra: object) -> dict[str, object]:
    return {"doc_id": doc_id, "body": body, "title": "Refunds", **extra}


class TestConfig:
    def test_declares_id_and_text_as_required_and_metadata_as_named_columns(self) -> None:
        sink = LocalVectorIndexSink(_config())
        assert {"doc_id", "body"} <= sink.declared_required_fields
        assert {"title", "rank"} <= sink.config_named_input_columns()

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            pytest.param({"collection": "x"}, "3-64", id="collection"),
            pytest.param({"persist_directory": "../elsewhere"}, "'..'", id="traversal"),
            pytest.param({"embedding": {"provider": "hashing", "dimensions": 8}}, "greater than or equal", id="dimensions"),
            pytest.param({"on_duplicate": "skip"}, "overwrite", id="duplicate-policy"),
            pytest.param({"field_mapping": {"id_field": "doc_id", "content_field": "doc_id"}}, "distinct", id="same-field"),
        ],
    )
    def test_invalid_config_is_refused(self, overrides: dict[str, Any], message: str) -> None:
        with pytest.raises(PluginConfigError, match=message):
            LocalVectorIndexSink(_config(**overrides))

    def test_fixed_schema_refuses_unknown_and_mistyped_mapped_fields(self) -> None:
        LocalVectorIndexSink(_config(schema={"mode": "fixed", "fields": ["doc_id: str", "body: str", "title: str", "rank: int"]}))
        with pytest.raises(PluginConfigError, match="not in the schema"):
            LocalVectorIndexSink(_config(schema={"mode": "fixed", "fields": ["doc_id: str", "body: str", "title: str"]}))
        with pytest.raises(PluginConfigError, match="of type 'int'"):
            LocalVectorIndexSink(_config(schema={"mode": "fixed", "fields": ["doc_id: int", "body: str", "title: str", "rank: int"]}))

    def test_effect_mode_resolves_to_overwrite_except_for_audit_export(self) -> None:
        assert LocalVectorIndexSink._resolve_sink_effect_mode({}, purpose=SinkEffectExecutionPurpose.FRESH) == ResolvedSinkEffectMode(
            "overwrite"
        )
        assert LocalVectorIndexSink._resolve_sink_effect_mode({}, purpose=SinkEffectExecutionPurpose.AUDIT_EXPORT) is None

    def test_effect_target_names_no_local_path(self) -> None:
        sink = LocalVectorIndexSink(_config(persist_directory=f"outputs/{_SENTINEL}"))
        assert _SENTINEL not in sink._effect_target


class _LostRaceStore(MemoryVectorStore):
    """Another worker created the collection, with another size, just before this one."""

    def create(self, identity: EmbeddingIdentity) -> None:
        del identity
        super().create(HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=64)).identity)


class TestStart:
    def test_creates_a_missing_collection_for_the_embedding_size(self, store: MemoryVectorStore) -> None:
        _started_sink()
        assert store.created == [_EMBEDDER.identity]

    def test_accepts_an_existing_collection_built_by_the_same_embedding(self, store: MemoryVectorStore) -> None:
        store.exists = True
        store.add("doc-0", "existing refunds document")
        _started_sink()
        assert store.created == []

    def test_refuses_a_collection_of_another_size(self, store: MemoryVectorStore) -> None:
        store.exists, store.dimensions = True, 64
        with pytest.raises(ValueError, match="64-dimension"):
            _started_sink()

    def test_refuses_a_collection_holding_vectors_from_another_embedding(self, store: MemoryVectorStore) -> None:
        store.exists = True
        store.points["old"] = StoredPoint("old", "refunds", "another-fingerprint", (1.0,) * 128, {})
        with pytest.raises(ValueError, match="different embedding"):
            _started_sink()

    def test_an_unreadable_store_stops_the_start(self, store: MemoryVectorStore) -> None:
        store.error = LocalVectorStoreError("database disk image is malformed", retryable=False)
        sink = inject_write_failure(LocalVectorIndexSink(_config()))
        with pytest.raises(RuntimeError, match="database disk image is malformed"):
            sink.on_start(_lifecycle_ctx())
        # close() is not called after a failed on_start: the sink released the store itself.
        assert store.closed

    def test_an_interpreter_that_cannot_load_the_extension_is_refused_at_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(connection: object, *, create: bool) -> MemoryVectorStore:
            raise LocalVectorStoreError("this Python's sqlite3 module cannot load extensions", retryable=False)

        monkeypatch.setattr(sink_module, "open_local_vector_store", refuse)
        sink = inject_write_failure(LocalVectorIndexSink(_config()))
        with pytest.raises(RuntimeError, match=r"cannot open the store .* cannot load extensions"):
            sink.on_start(_lifecycle_ctx())

    def test_a_collection_another_worker_created_first_is_reinspected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # create() is a no-op when another process won the race; the sink checks what exists.
        raced = _LostRaceStore(_EMBEDDER, exists=False)
        monkeypatch.setattr(sink_module, "open_local_vector_store", lambda connection, *, create: raced)
        with pytest.raises(ValueError, match="64-dimension"):
            _started_sink()
        assert raced.closed

    def test_a_refused_collection_is_released_before_the_start_fails(self, store: MemoryVectorStore) -> None:
        store.exists, store.dimensions = True, 64
        with pytest.raises(ValueError):
            _started_sink()
        assert store.closed


class TestPrepare:
    def test_invalid_members_divert_individually_with_value_free_reasons(self, store: MemoryVectorStore) -> None:
        sink = _started_sink()
        rows: list[dict[str, object]] = [
            _row("doc-1"),
            _row("   "),
            _row("doc-3", body=""),
            _row("doc-4", body="the and of"),
            _row("doc-1", body=f"duplicate {_SENTINEL}"),
            _row("doc-6", rank={"nested": _SENTINEL}),
            {"doc_id": "doc-7", "title": "no body"},
            _row(7),
            _row("x" * 513),
        ]
        plan, _members, _effect_input = _prepare(sink, rows)
        evidence = deep_thaw(plan.safe_evidence)
        assert evidence["accepted_ordinals"] == [0]
        assert evidence["diverted_ordinals"] == list(range(1, 9))
        assert evidence["embedding"] == _EMBEDDER.fingerprint
        assert plan.descriptor_mode is SinkEffectDescriptorMode.PRECOMPUTED
        assert _SENTINEL not in json.dumps(evidence)
        assert store.upserts == []

    def test_a_group_with_no_publishable_member_is_a_no_publication_effect(self, store: MemoryVectorStore) -> None:
        plan, _members, _effect_input = _prepare(_started_sink(), [_row("doc-1", body="   ")])
        assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
        assert deep_thaw(plan.safe_evidence)["publication_kind"] == "virtual"

    def test_the_plan_is_deterministic_and_binds_the_embedding(self, store: MemoryVectorStore) -> None:
        rows = [_row("doc-1"), _row("doc-2", body="Passwords rotate quarterly.")]
        first, _m, _i = _prepare(_started_sink(), rows)
        second, _m, _i = _prepare(_started_sink(), rows)
        assert (first.plan_hash, first.payload_hash) == (second.plan_hash, second.payload_hash)
        # prepare needs no store: the other embedding's plan is built without starting the sink.
        unstarted = inject_write_failure(LocalVectorIndexSink(_config(embedding={"provider": "hashing", "dimensions": 256})))
        other, _m, _i = _prepare(unstarted, rows)
        assert other.payload_hash != first.payload_hash


class TestCommitAndReconcile:
    def test_commit_upserts_the_embedded_point_and_reconcile_reads_it_back(self, store: MemoryVectorStore) -> None:
        sink = _started_sink()
        plan, members, effect_input = _prepare(sink, [_row("doc-1", rank=3)])
        result = sink.commit_member_effect(plan, members[0], effect_input, _ctx())
        assert result.accepted_ordinals == (0,)
        (point,) = store.upserts
        assert (point.doc_id, point.document, point.embedding) == ("doc-1", "Refunds take ten working days.", _EMBEDDER.fingerprint)
        assert dict(point.metadata) == {"title": "Refunds", "rank": 3}
        assert point.vector == _EMBEDDER.embed("Refunds take ten working days.")
        reconciled = sink.reconcile_member_effect(plan, members[0], effect_input, _ctx())
        assert reconciled.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR

    def test_absent_metadata_fields_are_not_stored(self, store: MemoryVectorStore) -> None:
        sink = _started_sink()
        plan, members, effect_input = _prepare(sink, [{"doc_id": "doc-1", "body": "Refunds take ten days."}])
        sink.commit_member_effect(plan, members[0], effect_input, _ctx())
        assert dict(store.upserts[0].metadata) == {}

    def test_a_store_failure_in_commit_propagates_for_reconciliation(self, store: MemoryVectorStore) -> None:
        sink = _started_sink()
        plan, members, effect_input = _prepare(sink, [_row("doc-1")])
        store.error = LocalVectorStoreError("disk full", retryable=True)
        with pytest.raises(LocalVectorStoreError):
            sink.commit_member_effect(plan, members[0], effect_input, _ctx())

    def test_reconcile_classifies_missing_divergent_and_unverifiable(self, store: MemoryVectorStore) -> None:
        sink = _started_sink()
        plan, members, effect_input = _prepare(sink, [_row("doc-1", rank=3)])
        assert sink.reconcile_member_effect(plan, members[0], effect_input, _ctx()).kind is SinkEffectReconcileKind.NOT_APPLIED
        sink.commit_member_effect(plan, members[0], effect_input, _ctx())
        written = store.points["doc-1"]
        for divergent in (
            StoredPoint(written.doc_id, "changed text", written.embedding, written.vector, written.metadata),
            StoredPoint(written.doc_id, written.document, "other", written.vector, written.metadata),
            StoredPoint(written.doc_id, written.document, written.embedding, written.vector, {"title": "Refunds", "rank": True}),
            StoredPoint(written.doc_id, written.document, written.embedding, tuple(v + 0.01 for v in written.vector), written.metadata),
        ):
            store.points["doc-1"] = divergent
            assert sink.reconcile_member_effect(plan, members[0], effect_input, _ctx()).kind is SinkEffectReconcileKind.UNKNOWN
        store.points["doc-1"] = written
        store.error = LocalVectorStoreError("locked", retryable=True)
        assert sink.reconcile_member_effect(plan, members[0], effect_input, _ctx()).kind is SinkEffectReconcileKind.UNKNOWN

    def test_a_diverted_member_never_reaches_the_store(self, store: MemoryVectorStore) -> None:
        sink = _started_sink()
        plan, members, effect_input = _prepare(sink, [_row("doc-1"), _row("doc-2", body="")])
        with pytest.raises(ValueError, match="diverted during preparation"):
            sink.commit_member_effect(plan, members[1], effect_input, _ctx())
        assert store.upserts == []

    def test_close_releases_the_store(self, store: MemoryVectorStore) -> None:
        sink = _started_sink()
        sink.close()
        assert store.closed


_DECLARED = OpenAICompatibleVectorsConfig(provider="openai_compatible", model="text-embedding-test", dimensions=4)
_ROW_VECTOR_OPTIONS: dict[str, Any] = {
    "embedding": {"provider": "openai_compatible", "model": "text-embedding-test", "dimensions": 4},
    "field_mapping": {"id_field": "doc_id", "content_field": "body", "vector_field": "body_vector", "metadata_fields": ["title"]},
}


def _vector_row(doc_id: str = "doc-1", vector: object = (0.5, -0.25, 0.0, 1.0)) -> dict[str, object]:
    return {"doc_id": doc_id, "body": "Refunds take ten working days.", "title": "Refunds", "body_vector": vector}


class TestRowVectors:
    """embedding: openai_compatible stores the vectors an upstream embedding transform wrote."""

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            pytest.param(
                {"field_mapping": {"id_field": "doc_id", "content_field": "body", "vector_field": "v"}},
                "with embedding provider hashing the sink embeds the text itself",
                id="hashing-with-vector-field",
            ),
            pytest.param(
                {"embedding": dict(_ROW_VECTOR_OPTIONS["embedding"])},
                "needs field_mapping.vector_field",
                id="model-without-vector-field",
            ),
            pytest.param(
                {**_ROW_VECTOR_OPTIONS, "embedding": {**_ROW_VECTOR_OPTIONS["embedding"], "endpoint": "https://e.example.com/v1"}},
                "endpoint",
                id="sink-takes-no-endpoint",
            ),
        ],
    )
    def test_the_vector_source_is_unambiguous(self, overrides: dict[str, Any], message: str) -> None:
        with pytest.raises(PluginConfigError, match=message):
            LocalVectorIndexSink(_config(**overrides))

    def test_the_vector_field_is_a_required_read(self) -> None:
        assert "body_vector" in LocalVectorIndexSink(_config(**_ROW_VECTOR_OPTIONS)).declared_required_fields

    def test_the_collection_records_the_declared_model(self, store: MemoryVectorStore) -> None:
        _started_sink(**_ROW_VECTOR_OPTIONS)
        assert store.created == [openai_compatible_identity(_DECLARED)]

    def test_a_hashing_collection_of_the_same_size_is_refused(self, store: MemoryVectorStore) -> None:
        store.exists, store.dimensions = True, 4
        with pytest.raises(ValueError, match="was built with hashing, 128 dimensions; this configuration uses openai_compatible"):
            _started_sink(**_ROW_VECTOR_OPTIONS)
        assert store.closed

    def test_malformed_row_vectors_divert_individually(self, store: MemoryVectorStore) -> None:
        sink = _started_sink(**_ROW_VECTOR_OPTIONS)
        rows: list[dict[str, object]] = [
            _vector_row("doc-0"),
            _vector_row("doc-1", (0.5, 0.5, 0.5)),
            _vector_row("doc-2", ("0.5", 0.5, 0.5, 0.5)),
            _vector_row("doc-3", (True, 0.5, 0.5, 0.5)),
            _vector_row("doc-4", (0, 0, 0, 0)),
            _vector_row("doc-5", "not a vector"),
            {"doc_id": "doc-6", "body": "no vector", "title": "t"},
            _vector_row("doc-7", [1, 2, 3, 4]),
        ]
        plan, _members, _effect_input = _prepare(sink, rows)
        evidence = deep_thaw(plan.safe_evidence)
        assert evidence["accepted_ordinals"] == [0, 7]
        assert evidence["diverted_ordinals"] == [1, 2, 3, 4, 5, 6]
        assert evidence["embedding"] == openai_compatible_identity(_DECLARED).fingerprint

    def test_the_plan_binds_the_row_vector(self, store: MemoryVectorStore) -> None:
        first, _m, _i = _prepare(_started_sink(**_ROW_VECTOR_OPTIONS), [_vector_row()])
        same, _m, _i = _prepare(_started_sink(**_ROW_VECTOR_OPTIONS), [_vector_row()])
        moved, _m, _i = _prepare(_started_sink(**_ROW_VECTOR_OPTIONS), [_vector_row(vector=(0.5, -0.25, 0.0, 0.9))])
        assert (first.plan_hash, first.payload_hash) == (same.plan_hash, same.payload_hash)
        assert moved.payload_hash != first.payload_hash

    def test_commit_stores_the_row_vector_and_reconcile_reads_it_back(self, store: MemoryVectorStore) -> None:
        sink = _started_sink(**_ROW_VECTOR_OPTIONS)
        plan, members, effect_input = _prepare(sink, [_vector_row(vector=[1, 0.5, 0, 2])])
        sink.commit_member_effect(plan, members[0], effect_input, _ctx())
        (point,) = store.upserts
        assert point.vector == (1.0, 0.5, 0.0, 2.0)
        assert point.embedding == openai_compatible_identity(_DECLARED).fingerprint
        reconciled = sink.reconcile_member_effect(plan, members[0], effect_input, _ctx())
        assert reconciled.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
