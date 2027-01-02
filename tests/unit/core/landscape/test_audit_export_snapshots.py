"""Durable audit-export snapshot registry and capability tests."""

from __future__ import annotations

import hmac
import json
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from elspeth.contracts.audit import AuditExportSnapshot, AuditExportSnapshotChunk
from elspeth.contracts.audit_export import (
    AuditExportContentDescriptor,
    AuditExportContentStoreResolver,
    AuditExportDerivationConfig,
    C,
    IterableBoundAuditExportContentReader,
    RegisteredAuditExportContent,
    derive_audit_export_bundle,
)
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.sink_effects import AuditExportFormat, AuditExportSignedManifestInput, AuditExportSigningMode
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.audit_export_snapshots import (
    AuditExportSnapshotCandidate,
    AuditExportSnapshotReadLimits,
    AuditExportSnapshotRegistryKey,
    AuditExportSnapshotRepository,
    VerifiedAuditExportCandidate,
)
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    audit_export_snapshot_chunks_table,
    audit_export_snapshots_table,
    run_coordination_events_table,
    run_coordination_table,
    runs_table,
)
from tests.fixtures.landscape import insert_crashed_leader_seat, leader_token_for

COMPLETED_AT = datetime(2026, 7, 16, 1, 2, 3, 456789, tzinfo=UTC)
COMPLETED_AT_TEXT = "2026-07-16T01:02:03.456789Z"
HMAC_KEY = b"audit-export-test-key"


class _MemoryContentStore:
    def __init__(self, content_store_id: str = "durable-store") -> None:
        self.content_store_id = content_store_id
        self.namespace = "audit/export"
        self.content: dict[str, bytes] = {}
        self.opened: list[RegisteredAuditExportContent] = []
        self.orphans: list[tuple[str, tuple[AuditExportContentDescriptor, ...]]] = []

    def is_durable(self) -> bool:
        return True

    def put_immutable(self, content: bytes, *, candidate_id: str, object_kind: str) -> str:
        del candidate_id, object_kind
        content_ref = f"sha256:{sha256(content).hexdigest()}"
        self.content.setdefault(content_ref, content)
        return content_ref

    def open_registered(self, registration: RegisteredAuditExportContent) -> IterableBoundAuditExportContentReader:
        assert registration.content_store_id == self.content_store_id
        assert registration.namespace == self.namespace
        self.opened.append(registration)
        return IterableBoundAuditExportContentReader(self.content[registration.descriptor.content_ref])

    def mark_candidate_orphans(
        self,
        candidate_id: str,
        descriptors: tuple[AuditExportContentDescriptor, ...],
    ) -> None:
        self.orphans.append((candidate_id, descriptors))


def _insert_terminal_run(db: LandscapeDB, run_id: str = "run-export") -> None:
    with db.engine.begin() as connection:
        connection.execute(
            runs_table.insert().values(
                run_id=run_id,
                started_at=COMPLETED_AT,
                completed_at=COMPLETED_AT,
                config_hash="0" * 64,
                settings_json="{}",
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="v1",
                status="completed",
                openrouter_catalog_sha256="1" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        # The registry write is leader-fenced (ADR-048 §2) and the fence reads
        # this seat back. A run written by raw SQL has none, so leave the one a
        # finished run's leader left: the fence predicate is identity+epoch, so
        # an expired seat still passes its own leader's fence.
        insert_crashed_leader_seat(connection, run_id=run_id)


def _derivation_config(*, signed: bool = False) -> AuditExportDerivationConfig:
    return AuditExportDerivationConfig(
        source_run_id="run-export",
        source_status="completed",
        source_completed_at=COMPLETED_AT_TEXT,
        export_format="json",
        exporter_version="landscape-exporter-auth-v2",
        compartment_id="test-compartment",
        serialization_version="audit-export-v5",
        chunking_algorithm_version="complete-frame-v1",
        include_raw_error_rows=False,
        per_chunk_record_limit=100,
        per_chunk_byte_limit=1024,
        signing_mode="hmac_sha256" if signed else "unsigned",
        signer_key_id="audit-key-v1" if signed else "UNSIGNED",
        signing_key=HMAC_KEY if signed else None,
    )


def _registry_key() -> AuditExportSnapshotRegistryKey:
    config = _derivation_config()
    bundle = derive_audit_export_bundle(_covered_records(config), config)
    return AuditExportSnapshotRegistryKey(
        source_run_id=bundle.config.source_run_id,
        exporter_version=bundle.config.exporter_version,
        serialization_version=bundle.config.serialization_version,
        export_format=AuditExportFormat(bundle.config.export_format),
        signing_mode=AuditExportSigningMode(bundle.config.signing_mode),
        signer_key_id=bundle.config.signer_key_id,
        public_export_config_hash=bundle.public_export_config_hash,
        registry_key_hash=bundle.registry_key_hash,
        chunking_algorithm_version=bundle.config.chunking_algorithm_version,
        per_chunk_record_limit=bundle.config.per_chunk_record_limit,
        per_chunk_byte_limit=bundle.config.per_chunk_byte_limit,
    )


def _covered_records(config: AuditExportDerivationConfig, records: list[dict[str, object]] | None = None) -> list[dict[str, object]]:
    covered = list(records) if records is not None else [{"record_type": "run"}]
    if not any(record["record_type"] == "audit_export_config" for record in covered):
        covered.append({"record_type": "audit_export_config", "public_config": config.public_snapshot_config()})
    if not any(record["record_type"] == "auth_event_coverage" for record in covered):
        if config.auth_events != "omitted":
            raise ValueError("deployment_snapshot test records require explicit auth_event_coverage")
        covered.append(
            {
                "record_type": "auth_event_coverage",
                "policy": "omitted",
                "selection_cutoff": None,
                "selected_count": None,
                "reason": "not_requested",
                "selection_basis": None,
            }
        )
    return covered


def _candidate(
    store: _MemoryContentStore,
    *,
    records: list[dict[str, object]] | None = None,
    signed: bool = False,
    config: AuditExportDerivationConfig | None = None,
) -> AuditExportSnapshotCandidate:
    derivation = config or _derivation_config(signed=signed)
    bundle = derive_audit_export_bundle(_covered_records(derivation, records), derivation)
    for chunk in bundle.chunks:
        assert (
            store.put_immutable(
                chunk.content,
                candidate_id=bundle.snapshot_id,
                object_kind="data_chunk",
            )
            == chunk.descriptor.content_ref
        )
    assert (
        store.put_immutable(
            bundle.signed_manifest_bytes,
            candidate_id=bundle.snapshot_id,
            object_kind="final_manifest",
        )
        == bundle.signed_manifest.content_ref
    )
    snapshot = AuditExportSnapshot(
        snapshot_id=bundle.snapshot_id,
        source_run_id=bundle.config.source_run_id,
        source_status=RunStatus.COMPLETED,
        source_completed_at=COMPLETED_AT,
        exported_at=COMPLETED_AT,
        registry_key_hash=bundle.registry_key_hash,
        exporter_version=bundle.config.exporter_version,
        serialization_version=bundle.config.serialization_version,
        export_format=AuditExportFormat(bundle.config.export_format),
        signing_mode=AuditExportSigningMode(bundle.config.signing_mode),
        signer_key_id=bundle.config.signer_key_id,
        derivation_version="audit-export-derivation-v1",
        public_export_config_hash=bundle.public_export_config_hash,
        chunking_algorithm_version=bundle.config.chunking_algorithm_version,
        per_chunk_record_limit=bundle.config.per_chunk_record_limit,
        per_chunk_byte_limit=bundle.config.per_chunk_byte_limit,
        record_count=len(bundle.record_frames),
        total_bytes=sum(chunk.descriptor.size_bytes for chunk in bundle.chunks),
        chunk_count=len(bundle.chunks),
        terminal_chunk_ordinal=bundle.chunks[-1].ordinal,
        content_store_id=store.content_store_id,
        manifest_hash=bundle.manifest_hash,
        last_chunk_seal_hash=bundle.last_chunk_seal_hash,
        snapshot_hash=bundle.snapshot_hash,
        snapshot_seal_hash=bundle.snapshot_seal_hash,
        signature_hex=bundle.signed_manifest.signature,
        record_chain_algorithm=bundle.record_chain_algorithm,
        final_hash=bundle.final_hash,
        signed_manifest_schema="elspeth.audit-export-manifest.v2",
        signed_manifest_hash=bundle.signed_manifest.content_hash,
        signed_manifest_ref=bundle.signed_manifest.content_ref,
        signed_manifest_size_bytes=bundle.signed_manifest.size_bytes,
    )
    chunks = tuple(
        AuditExportSnapshotChunk(
            snapshot_id=bundle.snapshot_id,
            ordinal=chunk.ordinal,
            content_ref=chunk.descriptor.content_ref,
            content_hash=chunk.descriptor.content_hash,
            size_bytes=chunk.descriptor.size_bytes,
            record_count=chunk.record_count,
            predecessor_seal_hash=chunk.predecessor_seal_hash,
            cumulative_records=chunk.cumulative_records,
            cumulative_bytes=chunk.cumulative_bytes,
            chunk_seal_hash=chunk.chunk_seal_hash,
        )
        for chunk in bundle.chunks
    )
    return AuditExportSnapshotCandidate(snapshot=snapshot, chunks=chunks)


def test_reader_rejects_resigned_false_auth_event_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _MemoryContentStore()
    config = replace(_derivation_config(signed=True), auth_events="deployment_snapshot")
    records = [
        {"record_type": "run"},
        {
            "record_type": "auth_event_coverage",
            "policy": "deployment_snapshot",
            "selection_cutoff": COMPLETED_AT_TEXT,
            "selected_count": 1,
            "reason": "deployment_snapshot",
            "selection_basis": "visible_rows_at_or_before_run_completion",
        },
    ]
    # Model a signer bypassing producer admission: every cryptographic binding
    # is recomputed honestly around a semantically false coverage declaration.
    with monkeypatch.context() as producer:
        producer.setattr("elspeth.contracts.audit_export._coverage_checked_records", lambda records, config: iter(records))
        config_record = {"record_type": "audit_export_config", "public_config": config.public_snapshot_config()}
        false_candidate = _candidate(store, records=[*records, config_record], signed=True, config=config)
        true_records = [records[0], {**records[1], "selected_count": 0}]
        true_candidate = _candidate(store, records=[*true_records, config_record], signed=True, config=config)
        false_config_candidate = _candidate(
            store,
            records=[
                *true_records,
                {
                    "record_type": "audit_export_config",
                    "public_config": {**config.public_snapshot_config(), "include_raw_error_rows": True},
                },
            ],
            signed=True,
            config=config,
        )
    from elspeth.core.landscape.execution.audit_export_snapshots import _verify_snapshot_graph

    _verify_snapshot_graph(
        true_candidate.snapshot,
        true_candidate.chunks,
        resolve_registered=store.content.__getitem__,
        signed_manifest_verifier=_signed_manifest_verifier,
        record_signature_verifier=_record_signature_verifier,
    )
    with pytest.raises(AuditIntegrityError, match="coverage"):
        _verify_snapshot_graph(
            false_candidate.snapshot,
            false_candidate.chunks,
            resolve_registered=store.content.__getitem__,
            signed_manifest_verifier=_signed_manifest_verifier,
            record_signature_verifier=_record_signature_verifier,
        )
    with pytest.raises(AuditIntegrityError, match="public_export_config_hash"):
        _verify_snapshot_graph(
            false_config_candidate.snapshot,
            false_config_candidate.chunks,
            resolve_registered=store.content.__getitem__,
            signed_manifest_verifier=_signed_manifest_verifier,
            record_signature_verifier=_record_signature_verifier,
        )


def test_reader_verifies_compartment_marking_and_refuses_resigned_omission(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.landscape.execution.audit_export_snapshots import _verify_snapshot_graph

    store = _MemoryContentStore()
    config = replace(
        _derivation_config(signed=True),
        exporter_version="landscape-exporter-auth-v2",
        compartment_id="research-a",
    )
    config_record = {"record_type": "audit_export_config", "public_config": config.public_snapshot_config()}
    coverage = {
        "record_type": "auth_event_coverage",
        "policy": "omitted",
        "selection_cutoff": None,
        "selected_count": None,
        "reason": "not_requested",
        "selection_basis": None,
    }
    valid = _candidate(store, records=[{"record_type": "run"}, config_record, coverage], signed=True, config=config)
    _verify_snapshot_graph(
        valid.snapshot,
        valid.chunks,
        resolve_registered=store.content.__getitem__,
        signed_manifest_verifier=_signed_manifest_verifier,
        record_signature_verifier=_record_signature_verifier,
    )

    # Even a signer that re-signs every byte cannot remove the required v2
    # field and have the registered reader accept the artifact.
    missing = {key: value for key, value in config.public_snapshot_config().items() if key != "compartment_id"}
    with monkeypatch.context() as producer:
        producer.setattr("elspeth.contracts.audit_export._coverage_checked_records", lambda records, config: iter(records))
        forged = _candidate(
            store,
            records=[{"record_type": "run"}, {"record_type": "audit_export_config", "public_config": missing}, coverage],
            signed=True,
            config=config,
        )
    with pytest.raises(AuditIntegrityError, match="coverage"):
        _verify_snapshot_graph(
            forged.snapshot,
            forged.chunks,
            resolve_registered=store.content.__getitem__,
            signed_manifest_verifier=_signed_manifest_verifier,
            record_signature_verifier=_record_signature_verifier,
        )


@pytest.mark.parametrize("unsupported_version", ["landscape-exporter-v1", "landscape-exporter-auth-v1"])
@pytest.mark.parametrize("signed", [False, True])
def test_reader_refuses_unsupported_version_before_registered_content_read(unsupported_version: str, signed: bool) -> None:
    from elspeth.core.landscape.execution.audit_export_snapshots import _verify_snapshot_graph

    store = _MemoryContentStore()
    candidate = _candidate(store, signed=signed)
    forged_snapshot = replace(candidate.snapshot, exporter_version=unsupported_version)

    def unexpected_read(_ref: str) -> bytes:
        pytest.fail("unsupported snapshot reached registered content read")

    with pytest.raises(AuditIntegrityError, match="exporter_version"):
        _verify_snapshot_graph(
            forged_snapshot,
            candidate.chunks,
            resolve_registered=unexpected_read,
            signed_manifest_verifier=_signed_manifest_verifier,
            record_signature_verifier=_record_signature_verifier if signed else None,
        )


def _repository(db: LandscapeDB) -> AuditExportSnapshotRepository:
    return AuditExportSnapshotRepository(db.engine)


def _leader_token(db: LandscapeDB, run_id: str = "run-export") -> CoordinationToken:
    """The run's OWN seat, read back — never minted here (ADR-048 §5)."""
    return leader_token_for(db, run_id)


def _allow_any_signer_rotation(_existing_signer_key_id: str) -> None:
    """The caller's rotation policy; these scenarios do not exercise rotation."""


def _resolver_for(store: _MemoryContentStore) -> AuditExportContentStoreResolver:
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    return resolver


def _signed_manifest_verifier(content: bytes, descriptor: AuditExportSignedManifestInput) -> None:
    manifest = json.loads(content)
    signature = manifest.pop("signature")
    expected = hmac.new(HMAC_KEY, C("audit-export-final-manifest-signing-body-v2", manifest), sha256).hexdigest()
    if not hmac.compare_digest(signature, expected) or descriptor.signature != signature:
        raise ValueError("invalid final manifest HMAC")


def _record_signature_verifier(unsigned_bytes: bytes, signature: str) -> None:
    expected = hmac.new(HMAC_KEY, unsigned_bytes, sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError("invalid record HMAC")


def _register_candidate(db: LandscapeDB, candidate: AuditExportSnapshotCandidate, store: _MemoryContentStore):
    """Register through the leader-fenced verb, which owns its own transaction."""
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    return _repository(db).register_candidate(
        candidate,
        coordination_token=_leader_token(db),
        assert_signer_rotation_allowed=_allow_any_signer_rotation,
        content_store_resolver=resolver,
        limits=AuditExportSnapshotReadLimits(),
        signed_manifest_verifier=lambda _content, _descriptor: None,
    )


def _insert_unverified_candidate(connection: object, candidate: AuditExportSnapshotCandidate) -> None:
    chunk_values = [asdict(chunk) for chunk in candidate.chunks]
    snapshot_values = asdict(candidate.snapshot) | {
        "source_status": candidate.snapshot.source_status.value,
        "export_format": candidate.snapshot.export_format.value,
        "signing_mode": candidate.snapshot.signing_mode.value,
    }
    connection.execute(audit_export_snapshot_chunks_table.insert(), chunk_values)  # type: ignore[attr-defined]
    connection.execute(audit_export_snapshots_table.insert().values(**snapshot_values))  # type: ignore[attr-defined]


def _forge_chunk_seal(
    store: _MemoryContentStore,
    candidate: AuditExportSnapshotCandidate,
) -> AuditExportSnapshotCandidate:
    forged_seal = "f" * 64
    assert forged_seal != candidate.chunks[-1].chunk_seal_hash
    manifest = json.loads(store.content[candidate.snapshot.signed_manifest_ref])
    manifest["last_chunk_seal_hash"] = forged_seal
    manifest_bytes = canonical_json(manifest).encode("utf-8")
    manifest_hash = sha256(manifest_bytes).hexdigest()
    manifest_ref = store.put_immutable(
        manifest_bytes,
        candidate_id=candidate.snapshot.snapshot_id,
        object_kind="final_manifest",
    )
    return AuditExportSnapshotCandidate(
        snapshot=replace(
            candidate.snapshot,
            last_chunk_seal_hash=forged_seal,
            signed_manifest_hash=manifest_hash,
            signed_manifest_ref=manifest_ref,
            signed_manifest_size_bytes=len(manifest_bytes),
        ),
        chunks=(*candidate.chunks[:-1], replace(candidate.chunks[-1], chunk_seal_hash=forged_seal)),
    )


def test_writable_factory_exposes_one_snapshot_repository_capability() -> None:
    db = LandscapeDB.in_memory()
    try:
        factory = RecorderFactory(db)
        assert type(factory.audit_export_snapshots) is AuditExportSnapshotRepository
        assert factory.write_repositories().audit_export_snapshots is factory.audit_export_snapshots
    finally:
        db.close()


def test_registry_cas_inserts_once_and_reuses_exact_winner() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    candidate = _candidate(store)
    try:
        _insert_terminal_run(db)
        first = _register_candidate(db, candidate, store)
        second = _register_candidate(db, candidate, store)

        assert first.inserted is True
        assert second.inserted is False
        assert first.winner == second.winner
        with db.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 1
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshot_chunks_table)) == 1
    finally:
        db.close()


def test_registry_cas_reuses_byte_identical_winner_from_prior_content_store() -> None:
    db = LandscapeDB.in_memory()
    old_store = _MemoryContentStore("durable-store-v1")
    new_store = _MemoryContentStore("durable-store-v2")
    resolver = AuditExportContentStoreResolver()
    resolver.register(old_store)
    resolver.register(new_store)
    old_candidate = _candidate(old_store)
    new_candidate = _candidate(new_store)
    repository = _repository(db)
    try:
        _insert_terminal_run(db)
        first = repository.register_candidate(
            old_candidate,
            coordination_token=_leader_token(db),
            assert_signer_rotation_allowed=_allow_any_signer_rotation,
            content_store_resolver=resolver,
            limits=AuditExportSnapshotReadLimits(),
            signed_manifest_verifier=lambda _content, _descriptor: None,
        )
        second = repository.register_candidate(
            new_candidate,
            coordination_token=_leader_token(db),
            assert_signer_rotation_allowed=_allow_any_signer_rotation,
            content_store_resolver=resolver,
            limits=AuditExportSnapshotReadLimits(),
            signed_manifest_verifier=lambda _content, _descriptor: None,
        )

        assert first.inserted is True
        assert second.inserted is False
        assert second.winner.snapshot.content_store_id == old_store.content_store_id
        assert second.winner.snapshot.snapshot_id == new_candidate.snapshot.snapshot_id
    finally:
        db.close()


def test_registry_lookup_exact_checks_every_shaping_field_and_signer_id() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    candidate = _candidate(store)
    try:
        _insert_terminal_run(db)
        _register_candidate(db, candidate, store)
        with db.engine.connect() as connection:
            assert _repository(db).find_winner(connection, _registry_key()) is not None
            with pytest.raises(AuditIntegrityError, match="registry key"):
                _repository(db).find_winner(connection, replace(_registry_key(), signer_key_id="rotated-key"))
    finally:
        db.close()


def test_same_registry_key_with_divergent_candidate_fails_closed() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    first = _candidate(store)
    divergent = _candidate(store, records=[{"record_type": "run", "value": "divergent"}])
    try:
        _insert_terminal_run(db)
        _register_candidate(db, first, store)
        with pytest.raises(AuditIntegrityError, match="divergent"):
            _register_candidate(db, divergent, store)
        with db.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 1
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshot_chunks_table)) == 1
    finally:
        db.close()


def test_bound_winner_reader_resolves_only_registered_store_content() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    candidate = _candidate(store)
    try:
        _insert_terminal_run(db)
        winner = _register_candidate(db, candidate, store).winner

        effect_input = _repository(db).bind_winner(
            winner,
            coordination_token=_leader_token(db),
            content_store_resolver=resolver,
            limits=AuditExportSnapshotReadLimits(),
            signed_manifest_verifier=lambda _content, _descriptor: None,
        )

        chunks = list(effect_input.reader.iter_verified_chunks())
        assert chunks == [store.content[chunk.content_ref] for chunk in candidate.chunks]
        assert [json.loads(line)["record_type"] for chunk in chunks for line in chunk.splitlines()] == [
            "run",
            "audit_export_config",
            "auth_event_coverage",
        ]
        manifest = effect_input.reader.read_verified_signed_manifest()
        assert manifest.endswith(b"}") and not manifest.endswith(b"\n")
        assert {item.descriptor.object_kind for item in store.opened} == {"data_chunk", "final_manifest"}
    finally:
        db.close()


@pytest.mark.parametrize("signed", [False, True])
def test_reader_verifies_a_double_beyond_2_53_printed_in_integer_notation(signed: bool) -> None:
    """RFC 8785 prints 1e17 as ``100000000000000000``; the reader must decode it as the double.

    A plain ``json.loads`` reads the literal back as an ``int`` beyond 2**53,
    which the canonical encoder refuses when the reader re-derives the frame.
    """
    from elspeth.core.landscape.execution.audit_export_snapshots import _verify_snapshot_graph

    store = _MemoryContentStore()
    candidate = _candidate(store, records=[{"record_type": "run", "settings": {"threshold": 1e17}}], signed=signed)
    assert b'"threshold":100000000000000000' in store.content[candidate.chunks[0].content_ref]

    _verify_snapshot_graph(
        candidate.snapshot,
        candidate.chunks,
        resolve_registered=store.content.__getitem__,
        signed_manifest_verifier=_signed_manifest_verifier if signed else (lambda _content, _descriptor: None),
        record_signature_verifier=_record_signature_verifier if signed else None,
    )


def test_bound_winner_rejects_chunk_seal_not_derived_from_registered_bytes() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    forged = _forge_chunk_seal(store, _candidate(store))
    try:
        _insert_terminal_run(db)
        with db.engine.begin() as connection:
            _insert_unverified_candidate(connection, forged)
            winner = _repository(db).find_winner(connection, AuditExportSnapshotRegistryKey.from_snapshot(forged.snapshot))
            assert winner is not None

        with pytest.raises(AuditIntegrityError, match="chunk seal"):
            _repository(db).bind_winner(
                winner,
                coordination_token=_leader_token(db),
                content_store_resolver=resolver,
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )
    finally:
        db.close()


def test_verified_candidate_carrier_cannot_be_hand_built() -> None:
    store = _MemoryContentStore()
    candidate = _candidate(store)
    with pytest.raises(TypeError, match="verify_candidate"):
        VerifiedAuditExportCandidate(candidate=candidate)
    with pytest.raises(TypeError, match="verify_candidate"):
        VerifiedAuditExportCandidate(candidate=candidate, _proof=object())


def test_register_verified_candidate_registers_without_content_store_reads() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    candidate = _candidate(store)
    repository = _repository(db)
    try:
        _insert_terminal_run(db)
        verified = repository.verify_candidate(
            candidate,
            content_store_resolver=resolver,
            limits=AuditExportSnapshotReadLimits(),
            signed_manifest_verifier=lambda _content, _descriptor: None,
        )
        reads_after_verification = len(store.opened)

        registration = repository.register_verified_candidate(
            verified,
            coordination_token=_leader_token(db),
            assert_signer_rotation_allowed=_allow_any_signer_rotation,
        )

        assert registration.inserted is True
        assert len(store.opened) == reads_after_verification
        with pytest.raises(TypeError, match="VerifiedAuditExportCandidate"):
            repository.register_verified_candidate(
                candidate,  # type: ignore[arg-type]
                coordination_token=_leader_token(db),
                assert_signer_rotation_allowed=_allow_any_signer_rotation,
            )
    finally:
        db.close()


def test_register_verified_candidate_rejects_replaced_carrier() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    repository = _repository(db)
    try:
        _insert_terminal_run(db)
        verified = repository.verify_candidate(
            _candidate(store),
            content_store_resolver=resolver,
            limits=AuditExportSnapshotReadLimits(),
            signed_manifest_verifier=lambda _content, _descriptor: None,
        )
        forged_candidate = _forge_chunk_seal(store, verified.candidate)
        forged_carriers = (
            replace(verified, candidate=forged_candidate),
            VerifiedAuditExportCandidate(candidate=forged_candidate, _proof=verified._proof),
            VerifiedAuditExportCandidate(candidate=verified.candidate, _proof=verified._proof),
        )

        for forged in forged_carriers:
            with pytest.raises(TypeError, match="from verify_candidate"):
                repository.register_verified_candidate(
                    forged,
                    coordination_token=_leader_token(db),
                    assert_signer_rotation_allowed=_allow_any_signer_rotation,
                )

        with db.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 0
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshot_chunks_table)) == 0
    finally:
        db.close()


def test_registration_rejects_forged_graph_before_registry_insert() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    forged = _forge_chunk_seal(store, _candidate(store))
    try:
        _insert_terminal_run(db)
        with pytest.raises(AuditIntegrityError, match="chunk seal"):
            _repository(db).register_candidate(
                forged,
                coordination_token=_leader_token(db),
                assert_signer_rotation_allowed=_allow_any_signer_rotation,
                content_store_resolver=resolver,
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )
        with db.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 0
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshot_chunks_table)) == 0
    finally:
        db.close()


@pytest.mark.parametrize(
    ("field_name", "message", "read_field"),
    (
        pytest.param(
            "public_export_config_hash",
            "public_export_config_hash",
            lambda snapshot: snapshot.public_export_config_hash,
            id="public_export_config_hash",
        ),
        pytest.param("registry_key_hash", "registry_key_hash", lambda snapshot: snapshot.registry_key_hash, id="registry_key_hash"),
        pytest.param("snapshot_hash", "snapshot_hash", lambda snapshot: snapshot.snapshot_hash, id="snapshot_hash"),
        pytest.param("snapshot_id", "snapshot_id", lambda snapshot: snapshot.snapshot_id, id="snapshot_id"),
        pytest.param("manifest_hash", "manifest_hash", lambda snapshot: snapshot.manifest_hash, id="manifest_hash"),
        pytest.param("snapshot_seal_hash", "snapshot_seal_hash", lambda snapshot: snapshot.snapshot_seal_hash, id="snapshot_seal_hash"),
        pytest.param("final_hash", "final_hash", lambda snapshot: snapshot.final_hash, id="final_hash"),
    ),
)
def test_bound_winner_recomputes_persisted_graph_hashes_from_registered_bytes(
    field_name: str, message: str, read_field: Callable[[AuditExportSnapshot], str]
) -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    candidate = _candidate(store)
    observed = read_field(candidate.snapshot)
    forged_hash = "f" * 64 if observed != "f" * 64 else "e" * 64
    if field_name == "public_export_config_hash":
        forged_snapshot = replace(candidate.snapshot, public_export_config_hash=forged_hash)
    elif field_name == "registry_key_hash":
        forged_snapshot = replace(candidate.snapshot, registry_key_hash=forged_hash)
    elif field_name == "snapshot_hash":
        forged_snapshot = replace(candidate.snapshot, snapshot_hash=forged_hash)
    elif field_name == "snapshot_id":
        forged_snapshot = replace(candidate.snapshot, snapshot_id=forged_hash)
    elif field_name == "manifest_hash":
        forged_snapshot = replace(candidate.snapshot, manifest_hash=forged_hash)
    elif field_name == "snapshot_seal_hash":
        forged_snapshot = replace(candidate.snapshot, snapshot_seal_hash=forged_hash)
    else:
        assert field_name == "final_hash"
        forged_snapshot = replace(candidate.snapshot, final_hash=forged_hash)
    forged_chunks = candidate.chunks
    if field_name == "snapshot_id":
        forged_chunks = tuple(replace(chunk, snapshot_id=forged_hash) for chunk in candidate.chunks)
    forged = AuditExportSnapshotCandidate(snapshot=forged_snapshot, chunks=forged_chunks)
    try:
        _insert_terminal_run(db)
        with db.engine.begin() as connection:
            _insert_unverified_candidate(connection, forged)
            winner = _repository(db).find_winner(connection, AuditExportSnapshotRegistryKey.from_snapshot(forged.snapshot))
            assert winner is not None

        with pytest.raises(AuditIntegrityError, match=message):
            _repository(db).bind_winner(
                winner,
                coordination_token=_leader_token(db),
                content_store_resolver=resolver,
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )
    finally:
        db.close()


def test_bound_winner_rejects_noncanonical_registered_record_bytes() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    candidate = _candidate(store)
    noncanonical = b'{"record_type": "run"}\n'
    content_ref = store.put_immutable(noncanonical, candidate_id="forged", object_kind="data_chunk")
    chunk = replace(
        candidate.chunks[0],
        content_ref=content_ref,
        content_hash=sha256(noncanonical).hexdigest(),
        size_bytes=len(noncanonical),
        cumulative_bytes=len(noncanonical),
    )
    forged = AuditExportSnapshotCandidate(
        snapshot=replace(candidate.snapshot, total_bytes=len(noncanonical)),
        chunks=(chunk,),
    )
    try:
        _insert_terminal_run(db)
        with db.engine.begin() as connection:
            _insert_unverified_candidate(connection, forged)
            winner = _repository(db).find_winner(connection, AuditExportSnapshotRegistryKey.from_snapshot(forged.snapshot))
            assert winner is not None

        with pytest.raises(AuditIntegrityError, match="non-canonical record bytes"):
            _repository(db).bind_winner(
                winner,
                coordination_token=_leader_token(db),
                content_store_resolver=resolver,
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )
    finally:
        db.close()


def test_bound_winner_rejects_record_hmac_not_derived_from_unsigned_record_bytes() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    candidate = _candidate(store, signed=True)
    frames = store.content[candidate.chunks[0].content_ref].splitlines(keepends=True)
    emitted = json.loads(frames[0])
    emitted["signature"] = "0" * 64
    forged_content = canonical_json(emitted).encode("utf-8") + b"\n" + b"".join(frames[1:])
    assert len(forged_content) == candidate.chunks[0].size_bytes
    content_ref = store.put_immutable(forged_content, candidate_id="forged", object_kind="data_chunk")
    chunk = replace(
        candidate.chunks[0],
        content_ref=content_ref,
        content_hash=sha256(forged_content).hexdigest(),
    )
    forged = AuditExportSnapshotCandidate(snapshot=candidate.snapshot, chunks=(chunk,))
    try:
        _insert_terminal_run(db)
        with db.engine.begin() as connection:
            _insert_unverified_candidate(connection, forged)
            winner = _repository(db).find_winner(connection, AuditExportSnapshotRegistryKey.from_snapshot(forged.snapshot))
            assert winner is not None

        with pytest.raises(AuditIntegrityError, match="record HMAC"):
            _repository(db).bind_winner(
                winner,
                coordination_token=_leader_token(db),
                content_store_resolver=resolver,
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=_signed_manifest_verifier,
                record_signature_verifier=_record_signature_verifier,
            )
    finally:
        db.close()


def test_bound_winner_rejects_final_manifest_bytes_not_derived_from_graph() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    candidate = _candidate(store)
    original = store.content[candidate.snapshot.signed_manifest_ref]
    forged = original.replace(b'"hash_algorithm":"sha256"', b'"hash_algorithm":"sha257"')
    assert forged != original and len(forged) == len(original)
    store.content[candidate.snapshot.signed_manifest_ref] = forged
    try:
        _insert_terminal_run(db)
        with db.engine.begin() as connection:
            _insert_unverified_candidate(connection, candidate)
            winner = _repository(db).find_winner(connection, AuditExportSnapshotRegistryKey.from_snapshot(candidate.snapshot))
            assert winner is not None

        with pytest.raises(AuditIntegrityError, match="signed manifest bytes"):
            _repository(db).bind_winner(
                winner,
                coordination_token=_leader_token(db),
                content_store_resolver=resolver,
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )
    finally:
        db.close()


def test_bound_winner_rejects_final_manifest_signature_metadata_not_derived_from_bytes() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    candidate = _candidate(store, signed=True)
    assert candidate.snapshot.signature_hex != "f" * 64
    forged = AuditExportSnapshotCandidate(
        snapshot=replace(candidate.snapshot, signature_hex="f" * 64),
        chunks=candidate.chunks,
    )
    try:
        _insert_terminal_run(db)
        with db.engine.begin() as connection:
            _insert_unverified_candidate(connection, forged)
            winner = _repository(db).find_winner(connection, AuditExportSnapshotRegistryKey.from_snapshot(forged.snapshot))
            assert winner is not None

        with pytest.raises(AuditIntegrityError, match="signed manifest bytes"):
            _repository(db).bind_winner(
                winner,
                coordination_token=_leader_token(db),
                content_store_resolver=resolver,
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=_signed_manifest_verifier,
                record_signature_verifier=_record_signature_verifier,
            )
    finally:
        db.close()


def test_winner_store_resolution_failure_never_substitutes_current_store() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    candidate = _candidate(store)
    try:
        _insert_terminal_run(db)
        winner = _register_candidate(db, candidate, store).winner
        with pytest.raises(LookupError, match="unresolvable"):
            _repository(db).bind_winner(
                winner,
                coordination_token=_leader_token(db),
                content_store_resolver=AuditExportContentStoreResolver(),
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )
    finally:
        db.close()


def test_current_acceptance_limits_are_enforced_without_changing_identity() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    candidate = _candidate(store)
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    try:
        _insert_terminal_run(db)
        winner = _repository(db).winner_from_candidate(candidate)

        with pytest.raises(ValueError, match="configured reader limits"):
            _repository(db).bind_winner(
                winner,
                coordination_token=_leader_token(db),
                content_store_resolver=resolver,
                limits=AuditExportSnapshotReadLimits(max_total_bytes=candidate.snapshot.total_bytes - 1),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )
    finally:
        db.close()


def test_reader_rechecks_content_bytes_before_yielding_any_bad_chunk() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    candidate = _candidate(store)
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    try:
        _insert_terminal_run(db)
        winner = _repository(db).winner_from_candidate(candidate)
        reader = (
            _repository(db)
            .bind_winner(
                winner,
                coordination_token=_leader_token(db),
                content_store_resolver=resolver,
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )
            .reader
        )
        store.content[candidate.chunks[0].content_ref] = b"tampered\n"

        with pytest.raises(ValueError, match=r"chunk (size|hash)"):
            list(reader.iter_verified_chunks())
    finally:
        db.close()


def test_register_verified_candidate_refused(  # F-10 retained stale-token evidence
) -> None:
    """A deposed export leader's registry CAS is refused with zero mutation.

    The F-10 contract for every fenced verb (ADR-030 §H): the epoch fence is
    the FIRST statement of the write transaction, so a stale token raises
    ``RunLeadershipLostError``, records exactly one ``fence_refusal`` event
    naming the verb, and leaves no registry row behind.
    """
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    try:
        _insert_terminal_run(db)
        repository = _repository(db)
        verified = repository.verify_candidate(
            _candidate(store),
            content_store_resolver=_resolver_for(store),
            limits=AuditExportSnapshotReadLimits(),
            signed_manifest_verifier=lambda _content, _descriptor: None,
        )
        stale = _leader_token(db)
        # A takeover bumped the seat epoch out from under this worker.
        with db.engine.begin() as connection:
            connection.execute(
                update(run_coordination_table)
                .where(run_coordination_table.c.run_id == "run-export")
                .values(leader_epoch=run_coordination_table.c.leader_epoch + 1)
            )

        with pytest.raises(RunLeadershipLostError):
            repository.register_verified_candidate(
                verified,
                coordination_token=stale,
                assert_signer_rotation_allowed=_allow_any_signer_rotation,
            )

        with db.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 0
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshot_chunks_table)) == 0
            refusals = [
                dict(row)
                for row in connection.execute(
                    select(run_coordination_events_table).where(run_coordination_events_table.c.event_type == "fence_refusal")
                )
                .mappings()
                .all()
            ]
        assert len(refusals) == 1
        assert json.loads(str(refusals[0]["context_json"]))["verb"] == "register_verified_candidate"
    finally:
        db.close()


def test_register_candidate_refused(  # F-10 retained stale-token evidence
) -> None:
    """The verify-and-register convenience verb owns its own fence, and refuses too.

    ``register_candidate`` does not delegate to
    :func:`register_verified_candidate`; it opens its own fenced transaction,
    so it needs its own stale-token evidence rather than inheriting it.
    """
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    candidate = _candidate(store)
    try:
        _insert_terminal_run(db)
        stale = _leader_token(db)
        with db.engine.begin() as connection:
            connection.execute(
                update(run_coordination_table)
                .where(run_coordination_table.c.run_id == "run-export")
                .values(leader_epoch=run_coordination_table.c.leader_epoch + 1)
            )

        with pytest.raises(RunLeadershipLostError):
            _repository(db).register_candidate(
                candidate,
                coordination_token=stale,
                assert_signer_rotation_allowed=_allow_any_signer_rotation,
                content_store_resolver=_resolver_for(store),
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )

        with db.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 0
            refusals = [
                dict(row)
                for row in connection.execute(
                    select(run_coordination_events_table).where(run_coordination_events_table.c.event_type == "fence_refusal")
                )
                .mappings()
                .all()
            ]
        assert len(refusals) == 1
        assert json.loads(str(refusals[0]["context_json"]))["verb"] == "register_candidate"
    finally:
        db.close()


def test_registration_refuses_a_candidate_from_another_run() -> None:
    """ADR-048 §2: the token's run is the only run an export may register.

    Without this the fence would extend the seat of one run while the CAS
    inserted another run's snapshot — a leader with no authority over the
    bytes it seals.
    """
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    candidate = _candidate(store)
    try:
        _insert_terminal_run(db)
        _insert_terminal_run(db, run_id="run-other")
        repository = _repository(db)
        verified = repository.verify_candidate(
            candidate,
            content_store_resolver=_resolver_for(store),
            limits=AuditExportSnapshotReadLimits(),
            signed_manifest_verifier=lambda _content, _descriptor: None,
        )

        with pytest.raises(AuditIntegrityError, match="under a leader token for run 'run-other'"):
            repository.register_verified_candidate(
                verified,
                coordination_token=_leader_token(db, "run-other"),
                assert_signer_rotation_allowed=_allow_any_signer_rotation,
            )

        with db.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 0
    finally:
        db.close()


def test_bound_winner_refuses_a_winner_from_another_run() -> None:
    """The bound reader publishes audit bytes; it must belong to the token's run."""
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    candidate = _candidate(store)
    try:
        _insert_terminal_run(db)
        _insert_terminal_run(db, run_id="run-other")
        winner = _register_candidate(db, candidate, store).winner

        with pytest.raises(AuditIntegrityError, match="bound under a leader token for run 'run-other'"):
            _repository(db).bind_winner(
                winner,
                coordination_token=_leader_token(db, "run-other"),
                content_store_resolver=_resolver_for(store),
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )
    finally:
        db.close()


def test_signer_rotation_recheck_runs_inside_the_fenced_write_and_blocks_the_insert() -> None:
    """The rotation policy is rechecked under the registry's own write lock.

    The recheck used to sit in the orchestrator's raw ``write_connection``
    beside the CAS. It now runs inside the leader-fenced transaction the
    repository opens, so the policy decision and the insert it authorises
    still cannot be interleaved by another writer.
    """
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    try:
        _insert_terminal_run(db)
        first = _register_candidate(db, _candidate(store), store)
        assert first.inserted is True
        sealed_signer_key_id = first.winner.snapshot.signer_key_id
        seen: list[str] = []

        def refuse_rotation(existing_signer_key_id: str) -> None:
            seen.append(existing_signer_key_id)
            raise ValueError("single_export rotation policy refuses a different signer_key_id")

        divergent = _candidate(store, records=[{"record_type": "run", "value": "divergent"}])
        repository = _repository(db)
        verified = repository.verify_candidate(
            divergent,
            content_store_resolver=_resolver_for(store),
            limits=AuditExportSnapshotReadLimits(),
            signed_manifest_verifier=lambda _content, _descriptor: None,
        )
        with pytest.raises(ValueError, match="rotation policy"):
            repository.register_verified_candidate(
                verified,
                coordination_token=_leader_token(db),
                assert_signer_rotation_allowed=refuse_rotation,
            )

        assert seen == [sealed_signer_key_id]
        with db.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 1
    finally:
        db.close()


def test_sealed_registry_rows_remain_database_immutable() -> None:
    db = LandscapeDB.in_memory()
    store = _MemoryContentStore()
    try:
        _insert_terminal_run(db)
        _register_candidate(db, _candidate(store), store)
        with pytest.raises(IntegrityError), db.engine.begin() as connection:
            connection.execute(update(audit_export_snapshots_table).values(content_store_id="replacement"))
        with pytest.raises(IntegrityError), db.engine.begin() as connection:
            connection.execute(update(audit_export_snapshot_chunks_table).values(size_bytes=999))
    finally:
        db.close()
