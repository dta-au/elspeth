"""Real PostgreSQL snapshot CAS and repeatable-read proof."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from sqlalchemy import func, select
from tests.fixtures.landscape import insert_crashed_leader_seat, leader_token_for
from tests.helpers.postgres_target import postgres_test_target

from elspeth.contracts.audit import AuditExportSnapshot, AuditExportSnapshotChunk
from elspeth.contracts.audit_export import (
    AuditExportContentDescriptor,
    AuditExportContentStoreResolver,
    AuditExportDerivationConfig,
    IterableBoundAuditExportContentReader,
    RegisteredAuditExportContent,
    derive_audit_export_bundle,
)
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.sink_effects import AuditExportFormat, AuditExportSigningMode
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.audit_export_snapshots import (
    AuditExportSnapshotCandidate,
    AuditExportSnapshotReadLimits,
    AuditExportSnapshotRepository,
)
from elspeth.core.landscape.export_read_model import open_export_read_transaction
from elspeth.core.landscape.exporter import LandscapeExporter
from elspeth.core.landscape.schema import audit_export_snapshots_table, run_attributions_table, runs_table, secret_resolutions_table

pytestmark = pytest.mark.testcontainer
COMPLETED_AT = datetime(2026, 7, 16, 3, 4, 5, 678901, tzinfo=UTC)
COMPLETED_AT_TEXT = "2026-07-16T03:04:05.678901Z"


@pytest.fixture
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as postgres_url:
        yield postgres_url


@pytest.fixture
def postgres_db(postgres_url: str) -> Iterator[LandscapeDB]:
    db = LandscapeDB(postgres_url)
    try:
        yield db
    finally:
        db.close()


def _seed_run(db: LandscapeDB) -> None:
    with db.engine.begin() as connection:
        connection.execute(
            runs_table.insert().values(
                run_id="pg-export",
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
        # The registry write is leader-fenced (ADR-048 §2); a raw-SQL run has
        # no seat, so leave the lapsed one a finished run's leader left.
        insert_crashed_leader_seat(connection, run_id="pg-export")


def _allow_any_signer_rotation(_existing_signer_key_id: str) -> None:
    """The caller's rotation policy; this scenario does not exercise rotation."""


class _MemoryContentStore:
    content_store_id = "durable-store"
    namespace = "audit/export"

    def __init__(self) -> None:
        self.content: dict[str, bytes] = {}

    def is_durable(self) -> bool:
        return True

    def put_immutable(self, content: bytes, *, candidate_id: str, object_kind: str) -> str:
        del candidate_id, object_kind
        content_ref = f"sha256:{sha256(content).hexdigest()}"
        self.content.setdefault(content_ref, content)
        return content_ref

    def open_registered(self, registration: RegisteredAuditExportContent) -> IterableBoundAuditExportContentReader:
        return IterableBoundAuditExportContentReader(self.content[registration.descriptor.content_ref])

    def mark_candidate_orphans(
        self,
        candidate_id: str,
        descriptors: tuple[AuditExportContentDescriptor, ...],
    ) -> None:
        del candidate_id, descriptors


def _candidate(store: _MemoryContentStore) -> AuditExportSnapshotCandidate:
    config = AuditExportDerivationConfig(
        source_run_id="pg-export",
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
        signing_mode="unsigned",
        signer_key_id="UNSIGNED",
        signing_key=None,
    )
    bundle = derive_audit_export_bundle(
        [
            {"record_type": "audit_export_config", "public_config": config.public_snapshot_config()},
            {
                "record_type": "auth_event_coverage",
                "policy": "omitted",
                "selection_cutoff": None,
                "selection_basis": None,
                "selected_count": None,
                "reason": "not_requested",
            },
            {"record_type": "run"},
        ],
        config,
    )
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
        source_run_id="pg-export",
        source_status=RunStatus.COMPLETED,
        source_completed_at=COMPLETED_AT,
        exported_at=COMPLETED_AT,
        registry_key_hash=bundle.registry_key_hash,
        exporter_version=config.exporter_version,
        serialization_version="audit-export-v5",
        export_format=AuditExportFormat.JSON,
        signing_mode=AuditExportSigningMode.UNSIGNED,
        signer_key_id="UNSIGNED",
        derivation_version="audit-export-derivation-v1",
        public_export_config_hash=bundle.public_export_config_hash,
        chunking_algorithm_version="complete-frame-v1",
        per_chunk_record_limit=100,
        per_chunk_byte_limit=1024,
        record_count=len(bundle.record_frames),
        total_bytes=sum(chunk.descriptor.size_bytes for chunk in bundle.chunks),
        chunk_count=1,
        terminal_chunk_ordinal=0,
        content_store_id="durable-store",
        manifest_hash=bundle.manifest_hash,
        last_chunk_seal_hash=bundle.last_chunk_seal_hash,
        snapshot_hash=bundle.snapshot_hash,
        snapshot_seal_hash=bundle.snapshot_seal_hash,
        signature_hex=None,
        record_chain_algorithm="sha256_concat_record_sha256_v1",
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


def test_postgres_concurrent_registry_cas_uses_distinct_backends_and_one_winner(postgres_db: LandscapeDB) -> None:
    """Two live PostgreSQL backends race the registry; exactly one inserts.

    ADR-048 moved the CAS inside the repository's own leader-fenced
    transaction, so the two contenders no longer share the test's connection:
    each holds its own observer session across the barrier (proving two
    distinct backends are genuinely racing) and then calls the fenced verb,
    whose verify-and-extend UPDATE on the seat row serialises them. The
    outcome contract is unchanged — one insert, one winner, one row — and the
    ``IntegrityError`` arm underneath stays as the durable backstop.
    """
    _seed_run(postgres_db)
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    candidate = _candidate(store)
    token = leader_token_for(postgres_db, "pg-export")
    barrier = threading.Barrier(2)
    pids: list[int] = []

    def contender() -> tuple[bool, str]:
        with postgres_db.engine.connect() as observer:
            pids.append(int(observer.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()))
            barrier.wait(timeout=20)
            registration = AuditExportSnapshotRepository(postgres_db.engine).register_candidate(
                candidate,
                coordination_token=token,
                assert_signer_rotation_allowed=_allow_any_signer_rotation,
                content_store_resolver=resolver,
                limits=AuditExportSnapshotReadLimits(),
                signed_manifest_verifier=lambda _content, _descriptor: None,
            )
            return registration.inserted, registration.winner.snapshot.snapshot_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=30) for future in (pool.submit(contender), pool.submit(contender))]

    assert len(set(pids)) == 2
    assert sorted(inserted for inserted, _snapshot_id in results) == [False, True]
    assert {snapshot_id for _inserted, snapshot_id in results} == {candidate.snapshot.snapshot_id}
    with postgres_db.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 1


def test_postgres_export_read_model_is_repeatable_read_and_excludes_later_insert(postgres_db: LandscapeDB) -> None:
    _seed_run(postgres_db)
    with open_export_read_transaction(postgres_db.engine) as model:
        reader_pid = int(model.connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
        isolation = str(model.connection.exec_driver_sql("SHOW transaction_isolation").scalar_one())
        assert isolation == "repeatable read"
        assert model.get_export_terminal_witness("pg-export").source_completed_at == COMPLETED_AT
        assert model.get_run_attribution("pg-export") is None
        with postgres_db.engine.begin() as writer:
            writer_pid = int(writer.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            writer.execute(
                run_attributions_table.insert().values(
                    run_id="pg-export",
                    recorded_at=COMPLETED_AT,
                    initiated_by_user_id="later-user",
                    auth_provider_type="local",
                )
            )
        assert reader_pid != writer_pid
        assert model.get_run_attribution("pg-export") is None


def test_postgres_public_signed_export_uses_one_repeatable_read_snapshot(postgres_db: LandscapeDB) -> None:
    _seed_run(postgres_db)
    with postgres_db.engine.begin() as writer:
        writer.execute(runs_table.update().where(runs_table.c.run_id == "pg-export").values(settings_json='{"version": 1}'))

    records = LandscapeExporter(
        postgres_db,
        signing_key=b"snapshot-signing-key",
        signer_key_id="snapshot-signer-v1",
        compartment_id="research-a",
    ).export_run("pg-export", sign=True)
    first = next(records)
    assert first["record_type"] == "run"
    assert first["settings"] == {"version": 1}

    with postgres_db.engine.begin() as writer:
        writer.execute(runs_table.update().where(runs_table.c.run_id == "pg-export").values(settings_json='{"version": 2}'))
        writer.execute(
            secret_resolutions_table.insert().values(
                resolution_id="later-secret",
                occurrence_id="later-occurrence",
                occurrence_kind="run",
                run_id="pg-export",
                timestamp=1234.5,
                env_var_name="LATER_SECRET",
                source="env",
                outcome="pending",
            )
        )
        writer.execute(
            secret_resolutions_table.update()
            .where(secret_resolutions_table.c.resolution_id == "later-secret")
            .values(outcome="success", settled_at=1234.6, fingerprint="f" * 64, resolution_latency_ms=0.1)
        )

    remaining = list(records)
    assert (
        next(record for record in remaining if record["record_type"] == "audit_export_config")["public_config"]["compartment_id"]
        == "research-a"
    )
    assert not [record for record in remaining if record["record_type"] == "secret_resolution"]
    with postgres_db.engine.connect() as connection:
        assert connection.scalar(select(runs_table.c.settings_json).where(runs_table.c.run_id == "pg-export")) == '{"version": 2}'
        assert connection.scalar(select(secret_resolutions_table.c.resolution_id)) == "later-secret"
