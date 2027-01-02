"""Recovery proofs for the dedicated zero-member audit-export effect path."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, BinaryIO, cast
from unittest.mock import patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import Engine

from elspeth.contracts import CallType, NodeType
from elspeth.contracts.audit_export import (
    AuditExportContentDescriptor,
    AuditExportContentStoreResolver,
    IterableBoundAuditExportContentReader,
    RegisteredAuditExportContent,
)
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    AuditExportFormat,
    RestrictedSinkEffectContext,
    SinkEffectAttemptAction,
    SinkEffectAuditExportSnapshotInput,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectInputKind,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectInspectionRequest,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileResult,
    SinkEffectState,
)
from elspeth.core.audit_export_content_store import FilesystemAuditExportContentStore
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.config import AuditExportContentStoreSettings, LandscapeExportSettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.export_read_model import ConnectionBoundExportReadModel
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import audit_export_snapshots_table, runs_table, sink_effects_table
from elspeth.engine.executors.sink_effects import SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.engine.orchestrator.audit_export_effects import execute_audit_export_effect, prepare_audit_export_snapshot
from tests.fixtures.landscape import (
    expire_sink_effect_lease,
    insert_crashed_leader_seat,
    leader_coordination_token,
    leader_token_for,
    register_test_node,
)

_COMPLETED_AT = datetime(2026, 7, 16, 7, 8, 9, 123456, tzinfo=UTC)


class _MemoryContentStore:
    def __init__(self, content_store_id: str = "audit-store-v1") -> None:
        self.content_store_id = content_store_id
        self.namespace = "audit/export"
        self.content: dict[str, bytes] = {}
        self.put_count = 0
        self.orphans: list[tuple[str, tuple[AuditExportContentDescriptor, ...]]] = []

    def is_durable(self) -> bool:
        return True

    def put_immutable(self, content: bytes, *, candidate_id: str, object_kind: str) -> str:
        del candidate_id, object_kind
        self.put_count += 1
        content_ref = f"sha256:{sha256(content).hexdigest()}"
        self.content.setdefault(content_ref, content)
        return content_ref

    def open_registered(self, registration: RegisteredAuditExportContent) -> IterableBoundAuditExportContentReader:
        assert registration.content_store_id == self.content_store_id
        return IterableBoundAuditExportContentReader(self.content[registration.descriptor.content_ref])

    def mark_candidate_orphans(
        self,
        candidate_id: str,
        descriptors: tuple[AuditExportContentDescriptor, ...],
    ) -> None:
        self.orphans.append((candidate_id, descriptors))


@dataclass(slots=True)
class _Target:
    publication_count: int = 0
    effect_id: str | None = None
    descriptor: ArtifactDescriptor | None = None
    content: bytes | None = None


class _AuditExportSink:
    effect_call_type = CallType.FILESYSTEM

    def __init__(self, target: _Target) -> None:
        self.target = target

    def inspect_effect(
        self,
        request: SinkEffectInspectionRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectInspection:
        del request, ctx
        return SinkEffectInspection(
            mode=SinkEffectInspectionMode.NO_INSPECTION_REQUIRED,
            reference="audit-export-inspection:v1",
            evidence=MappingProxyType({}),
        )

    def prepare_effect(
        self,
        request: SinkEffectPrepareRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectPlan:
        del ctx
        snapshot = cast(SinkEffectAuditExportSnapshotInput, request.effect_input)
        content = b"".join(snapshot.reader.iter_verified_chunks()) + snapshot.reader.read_verified_signed_manifest()
        descriptor = ArtifactDescriptor(
            artifact_type="file",
            path_or_uri="file:///tmp/audit-export.json",
            content_hash=sha256(content).hexdigest(),
            size_bytes=len(content),
        )
        return SinkEffectPlan(
            effect_id=request.effect_id,
            protocol_version=SINK_EFFECT_PROTOCOL_VERSION,
            input_kind=request.input_kind,
            descriptor_mode=SinkEffectDescriptorMode.PRECOMPUTED,
            inspection_mode=request.inspection.mode,
            target=descriptor.path_or_uri,
            plan_hash=stable_hash(
                {
                    "content_hash": descriptor.content_hash,
                    "effect_id": request.effect_id,
                    "schema": "audit-export-test-plan-v1",
                }
            ),
            payload_hash=descriptor.content_hash,
            expected_descriptor=descriptor,
            safe_evidence={"inspection_reference": request.inspection.reference},
        )

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        del ctx
        assert plan.expected_descriptor is not None
        self.target.publication_count += 1
        self.target.effect_id = plan.effect_id
        self.target.descriptor = plan.expected_descriptor
        return SinkEffectCommitResult(
            descriptor=plan.expected_descriptor,
            evidence={"effect_id": plan.effect_id},
            accepted_ordinals=(),
            diverted_ordinals=(),
        )

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del ctx
        if self.target.effect_id is None:
            return SinkEffectReconcileResult.not_applied(evidence={"target": "absent"})
        if self.target.effect_id == plan.effect_id and self.target.descriptor == plan.expected_descriptor:
            assert self.target.descriptor is not None
            return SinkEffectReconcileResult.applied(self.target.descriptor, evidence={"effect_id": plan.effect_id})
        return SinkEffectReconcileResult.unknown(evidence={"target": "divergent"})


def _insert_terminal_run(db: LandscapeDB, run_id: str = "run-export") -> None:
    with db.engine.begin() as connection:
        connection.execute(
            runs_table.insert().values(
                run_id=run_id,
                started_at=_COMPLETED_AT,
                completed_at=_COMPLETED_AT,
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
        # A run written by raw SQL has no seat; the export re-drive takes the
        # lapsed seat a crashed leader leaves (ADR-048 §4), so mint that image.
        insert_crashed_leader_seat(connection, run_id=run_id)


def _export_seat(db: LandscapeDB, *, worker_id: str, run_id: str = "run-export") -> CoordinationToken:
    """Take the export seat a direct ``execute_audit_export_effect`` acts under.

    Production reaches that verb through ``resume_audit_export``, which claims
    this same seat first (ADR-048 §4); a test that drives the verb directly
    owes the same claim, so the token is read from the CAS rather than minted.
    One seat covers a scenario's fault run and its re-drive: both act as the
    same export worker.
    """
    return RecorderFactory(db).run_coordination.acquire_export_leadership(
        run_id=run_id,
        worker_id=worker_id,
        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    )


def _config(**overrides: object) -> LandscapeExportSettings:
    config = LandscapeExportSettings(
        enabled=True,
        sink="output",
        format="json",
        signing_mode="unsigned",
        signer_key_id="UNSIGNED",
        exporter_version="landscape-exporter-auth-v2",
        compartment_id="test-compartment",
        serialization_version="audit-export-v5",
        chunking_algorithm_version="record-framing-v1",
        total_record_limit=10_000,
        total_byte_limit=10 * 1024 * 1024,
        chunk_limit=100,
        per_chunk_record_limit=100,
        per_chunk_byte_limit=1024 * 1024,
        spool_root=Path(".elspeth/audit-export-spool/recovery"),
        content_store=AuditExportContentStoreSettings(
            content_store_id="audit-store-v1",
            namespace="audit/export",
            root=Path(".elspeth/audit-export-content-store/recovery"),
            policy_version="v1",
            retention_days=30,
            durability="fsync",
        ),
    )
    return config.model_copy(update=overrides)


@pytest.mark.parametrize("legacy_version", ["landscape-exporter-v1", "landscape-exporter-auth-v1"])
@pytest.mark.parametrize("signed", [False, True])
def test_unsupported_version_snapshot_is_refused_before_content_store_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_version: str, signed: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    with LandscapeDB.in_memory() as db:
        _insert_terminal_run(db)
        seat = _export_seat(db, worker_id="legacy-sign-refusal")
        store = _MemoryContentStore()
        config = _config(
            signing_mode="hmac_sha256" if signed else "unsigned",
            signer_key_id="legacy-key" if signed else "UNSIGNED",
            signing_secret_ref="LEGACY_KEY" if signed else None,
            exporter_version=legacy_version,
        )

        with pytest.raises(ValueError, match="exporter_version"):
            prepare_audit_export_snapshot(
                db,
                coordination_token=seat,
                config=config,
                signing_key=b"legacy-key" if signed else None,
                content_store=store,
            )
        assert store.put_count == 0


def test_unsupported_version_cannot_replay_registered_winner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller cannot reinterpret a registered v2 winner as auth-v1."""
    monkeypatch.chdir(tmp_path)
    with LandscapeDB.in_memory() as db:
        _insert_terminal_run(db)
        seat = _export_seat(db, worker_id="legacy-sign-replay")
        store = _MemoryContentStore()
        config = _config(signing_mode="hmac_sha256", signer_key_id="legacy-key", signing_secret_ref="LEGACY_KEY")

        historical = prepare_audit_export_snapshot(
            db,
            coordination_token=seat,
            config=config,
            signing_key=b"legacy-key",
            content_store=store,
        )
        old_put_count = store.put_count

        with pytest.raises(ValueError, match="exporter_version"):
            prepare_audit_export_snapshot(
                db,
                coordination_token=seat,
                config=config.model_copy(update={"exporter_version": "landscape-exporter-auth-v1"}),
                signing_key=b"legacy-key",
                content_store=store,
            )
        assert historical.snapshot_id
        assert store.put_count == old_put_count


def test_registered_auth_v1_lineage_refuses_resume_and_rederivation_before_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An old row must not disappear behind a version-scoped v2 key lookup."""
    from elspeth.engine.orchestrator.export import resume_audit_export

    monkeypatch.chdir(tmp_path)
    with LandscapeDB.in_memory() as db:
        _insert_terminal_run(db)
        seat = _export_seat(db, worker_id="seed-v2")
        store = _MemoryContentStore()
        resolver = AuditExportContentStoreResolver()
        resolver.register(store)
        config = _config()
        prepare_audit_export_snapshot(
            db,
            coordination_token=seat,
            config=config,
            signing_key=None,
            content_store=store,
            content_store_resolver=resolver,
        )
        RecorderFactory(db).run_coordination.release_seat(token=seat)
        _set_export_status_row(db, "run-export", "failed", "old publication failed")
        # Simulate a pre-cutover sealed row by changing only the version.
        # The test restores the immutability trigger immediately; production
        # still cannot update a registered snapshot.
        with db.engine.begin() as connection:
            connection.exec_driver_sql("DROP TRIGGER trg_audit_export_snapshot_immutable")
            connection.execute(audit_export_snapshots_table.update().values(exporter_version="landscape-exporter-auth-v1"))
            connection.exec_driver_sql(
                "CREATE TRIGGER trg_audit_export_snapshot_immutable BEFORE UPDATE ON audit_export_snapshots "
                "BEGIN SELECT RAISE(ABORT, 'sealed audit export snapshot is immutable'); END"
            )
        prior_put_count = store.put_count
        sink_options = {"path": str(tmp_path / "audit.jsonl"), "format": "jsonl", "mode": "write", "schema": {"mode": "observed"}}

        def unexpected_sink_factory(_sink_name: str) -> None:
            pytest.fail("old lineage must refuse before sink construction")

        with pytest.raises(ValueError, match="unsupported exporter_version"):
            resume_audit_export(
                db,
                "run-export",
                _resume_settings_bundle(sink_options, config),
                unexpected_sink_factory,
                payload_store=object(),
                audit_export_content_store=store,
                audit_export_content_store_resolver=resolver,
                worker_id="resume-old-lineage",
            )
        with db.read_only_connection() as connection:
            assert connection.scalar(select(runs_table.c.export_status).where(runs_table.c.run_id == "run-export")) == "failed"
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 1
            assert connection.scalar(select(func.count()).select_from(sink_effects_table)) == 0
        assert store.put_count == prior_put_count

        direct_seat = _export_seat(db, worker_id="direct-old-lineage")
        with pytest.raises(ValueError, match="unsupported exporter_version"):
            prepare_audit_export_snapshot(
                db,
                coordination_token=direct_seat,
                config=config,
                signing_key=None,
                content_store=store,
                content_store_resolver=resolver,
            )
        assert store.put_count == prior_put_count
        with db.read_only_connection() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 1


@pytest.mark.parametrize(
    ("overrides", "error"),
    (
        ({"total_record_limit": 1, "per_chunk_record_limit": 1}, "max_total_records"),
        ({"total_byte_limit": 700, "per_chunk_byte_limit": 700}, "max_total_bytes"),
        ({"chunk_limit": 1, "per_chunk_record_limit": 1}, "max_chunks"),
    ),
)
def test_configured_total_limits_fail_before_content_store_or_registry_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, int],
    error: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'bounded.db'}")
    store = _MemoryContentStore()
    try:
        _insert_terminal_run(db)
        register_test_node(RecorderFactory(db).data_flow, "run-export", "one-record-is-already-too-many")

        with pytest.raises(ValueError, match=error):
            prepare_audit_export_snapshot(
                db,
                coordination_token=leader_token_for(db, "run-export"),
                config=_config(**overrides),
                signing_key=None,
                content_store=store,
            )

        assert store.put_count == 0
        with db.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 0
    finally:
        db.close()


def test_candidate_verification_reads_run_outside_the_write_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chunk/manifest reread and graph verification must complete before the
    short registry write/CAS transaction begins (elspeth-107ecfec1c)."""
    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'verify-outside.db'}")
    store = _MemoryContentStore()
    in_write_transaction = False
    verification_reads_under_write_lock: list[str] = []

    original_open = store.open_registered

    def observing_open(registration: RegisteredAuditExportContent) -> IterableBoundAuditExportContentReader:
        if in_write_transaction:
            verification_reads_under_write_lock.append(registration.descriptor.content_ref)
        return original_open(registration)

    store.open_registered = observing_open  # type: ignore[method-assign]

    real_write_connection = db.write_connection

    @contextmanager
    def observing_write_connection():  # type: ignore[no-untyped-def]
        nonlocal in_write_transaction
        in_write_transaction = True
        try:
            with real_write_connection() as connection:
                yield connection
        finally:
            in_write_transaction = False

    monkeypatch.setattr(db, "write_connection", observing_write_connection)
    try:
        _insert_terminal_run(db)
        snapshot = prepare_audit_export_snapshot(
            db,
            coordination_token=leader_token_for(db, "run-export"),
            config=_config(),
            signing_key=None,
            content_store=store,
        )

        assert snapshot.snapshot_id
        assert verification_reads_under_write_lock == []
    finally:
        db.close()


def test_cleanup_failure_does_not_mask_primary_export_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing orphan-marking cleanup must not replace the original export
    error (elspeth-1c31195f26)."""
    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'cleanup-mask.db'}")
    store = _MemoryContentStore()

    def failing_put(content: bytes, *, candidate_id: str, object_kind: str) -> str:
        del content, candidate_id, object_kind
        raise RuntimeError("primary export failure")

    def failing_mark(candidate_id: str, descriptors: tuple[AuditExportContentDescriptor, ...]) -> None:
        del candidate_id, descriptors
        raise OSError("orphan marking failure")

    store.put_immutable = failing_put  # type: ignore[method-assign]
    store.mark_candidate_orphans = failing_mark  # type: ignore[method-assign]
    try:
        _insert_terminal_run(db)
        with caplog.at_level("ERROR"), pytest.raises(RuntimeError, match="primary export failure"):
            prepare_audit_export_snapshot(
                db,
                coordination_token=leader_token_for(db, "run-export"),
                config=_config(),
                signing_key=None,
                content_store=store,
            )
        assert any("orphan" in record.getMessage() for record in caplog.records)
    finally:
        db.close()


def test_cleanup_logging_failure_preserves_pending_integrity_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.engine.orchestrator import audit_export_effects

    primary = AuditIntegrityError("primary audit corruption")

    def fail_cleanup() -> None:
        raise OSError("cleanup failed")

    def fail_logging(*args: object, **kwargs: object) -> None:
        raise RuntimeError("logging failed")

    monkeypatch.setattr(audit_export_effects.logger, "exception", fail_logging)
    with pytest.raises(AuditIntegrityError) as raised:
        try:
            raise primary
        except AuditIntegrityError:
            audit_export_effects._contain_cleanup_failure(fail_cleanup, "test spool", pending_exc=primary)
            raise

    assert raised.value is primary
    assert primary.__notes__ == ["Audit-export cleanup failed: test spool; cleanup_error=OSError; diagnostic_error=RuntimeError"]


def test_fatal_orphan_marking_still_closes_private_spool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.engine.orchestrator import audit_export_effects

    failure = AuditIntegrityError("orphan registry corruption")
    primary = OSError("object write failed")
    spools: list[BinaryIO] = []
    real_temporary_file = audit_export_effects.TemporaryFile

    def tracked_temporary_file(*args: Any, **kwargs: Any) -> BinaryIO:
        spool = cast(BinaryIO, real_temporary_file(*args, **kwargs))
        spools.append(spool)
        return spool

    class FailingStore(_MemoryContentStore):
        def put_immutable(self, content: bytes, *, candidate_id: str, object_kind: str) -> str:
            raise primary

        def mark_candidate_orphans(self, candidate_id: str, descriptors: tuple[AuditExportContentDescriptor, ...]) -> None:
            raise failure

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(audit_export_effects, "TemporaryFile", tracked_temporary_file)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'orphan-fatal.db'}")
    try:
        _insert_terminal_run(db)
        with pytest.raises(AuditIntegrityError) as raised:
            prepare_audit_export_snapshot(
                db,
                coordination_token=leader_token_for(db, "run-export"),
                config=_config(),
                signing_key=None,
                content_store=FailingStore(),
            )
        assert raised.value is failure
        assert failure.__context__ is primary
        assert len(spools) == 1
        assert spools[0].closed
    finally:
        for spool in spools:
            spool.close()
        db.close()


def test_read_transaction_exit_failure_closes_export_spool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.engine.orchestrator import audit_export_effects

    real_transaction = audit_export_effects.open_export_read_transaction

    @contextmanager
    def fail_on_exit(engine: Engine) -> Iterator[ConnectionBoundExportReadModel]:
        with real_transaction(engine) as read_model:
            yield read_model
            raise OSError("read transaction exit failed")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(audit_export_effects, "open_export_read_transaction", fail_on_exit)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'read-exit.db'}")
    try:
        _insert_terminal_run(db)
        with (
            audit_export_effects.TemporaryFile() as spool,
            patch.object(audit_export_effects, "TemporaryFile", return_value=spool),
        ):
            with pytest.raises(OSError, match="read transaction exit failed"):
                prepare_audit_export_snapshot(
                    db,
                    coordination_token=leader_token_for(db, "run-export"),
                    config=_config(),
                    signing_key=None,
                    content_store=_MemoryContentStore(),
                )
            assert spool.closed
    finally:
        db.close()


@pytest.mark.parametrize(
    "close_error",
    [OSError("spool close failure"), AuditIntegrityError("spool integrity failed"), FrameworkBugError("spool invariant failed")],
)
def test_spool_close_failure_preserves_integrity_priority_after_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    close_error: Exception,
) -> None:
    """Ordinary close failures are contained; integrity failures still raise."""
    from elspeth.engine.orchestrator import audit_export_effects

    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'spool-close.db'}")
    store = _MemoryContentStore()

    class _ExplodingCloseSpool:
        """Explicit ``BinaryIO``-shaped spool whose ``close()`` fails.

        Every member the derivation and read-back paths use is written out and
        delegates to the real temporary file. There is deliberately no
        catch-all ``__getattr__``: a spool path that starts using a new file
        member raises ``AttributeError`` here instead of being forwarded
        silently, which would let this test drift away from the real shape.
        """

        def __init__(self, inner: BinaryIO) -> None:
            self._inner = inner

        def tell(self) -> int:
            return self._inner.tell()

        def write(self, data: Any) -> int:
            return self._inner.write(data)

        def seek(self, offset: int, whence: int = 0) -> int:
            return self._inner.seek(offset, whence)

        def read(self, size: int = -1) -> bytes:
            return self._inner.read(size)

        def flush(self) -> None:
            self._inner.flush()

        def fileno(self) -> int:
            return self._inner.fileno()

        def close(self) -> None:
            self._inner.close()
            raise close_error

    real_temporary_file = audit_export_effects.TemporaryFile

    def exploding_temporary_file(*args: object, **kwargs: object) -> _ExplodingCloseSpool:
        return _ExplodingCloseSpool(cast(BinaryIO, real_temporary_file(*args, **kwargs)))

    monkeypatch.setattr(audit_export_effects, "TemporaryFile", exploding_temporary_file)
    try:
        _insert_terminal_run(db)
        if isinstance(close_error, AuditIntegrityError | FrameworkBugError):
            with pytest.raises(type(close_error)) as raised:
                prepare_audit_export_snapshot(
                    db,
                    coordination_token=leader_token_for(db, "run-export"),
                    config=_config(),
                    signing_key=None,
                    content_store=store,
                )
            assert raised.value is close_error
            return
        with caplog.at_level("ERROR"):
            snapshot = prepare_audit_export_snapshot(
                db,
                coordination_token=leader_token_for(db, "run-export"),
                config=_config(),
                signing_key=None,
                content_store=store,
            )

        assert snapshot.snapshot_id
        assert store.orphans == []
        assert any("spool" in record.getMessage() for record in caplog.records)
    finally:
        db.close()


def test_registry_hit_reuses_verified_winner_without_rewriting_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'reuse.db'}")
    store = _MemoryContentStore()
    try:
        _insert_terminal_run(db)
        first = prepare_audit_export_snapshot(
            db,
            coordination_token=leader_token_for(db, "run-export"),
            config=_config(),
            signing_key=None,
            content_store=store,
        )
        put_count = store.put_count
        with patch(
            "elspeth.core.landscape.export_read_model.ConnectionBoundExportReadModel.get_export_terminal_witness",
            side_effect=lambda *_args, **_kwargs: pytest.fail("registry hit must not query the source run"),
        ):
            second = prepare_audit_export_snapshot(
                db,
                coordination_token=leader_token_for(db, "run-export"),
                config=_config(),
                signing_key=None,
                content_store=store,
            )

        assert first.snapshot_id == second.snapshot_id
        assert store.put_count == put_count
        assert b"".join(second.reader.iter_verified_chunks()).endswith(b"\n")
        assert second.reader.read_verified_signed_manifest().endswith(b"}")
    finally:
        db.close()


def test_production_filesystem_store_materializes_and_reopens_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'filesystem-store.db'}")
    config = _config()
    assert config.content_store is not None
    store = FilesystemAuditExportContentStore(config.content_store)
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    try:
        _insert_terminal_run(db)
        first = prepare_audit_export_snapshot(
            db,
            coordination_token=leader_token_for(db, "run-export"),
            config=config,
            signing_key=None,
            content_store=store,
            content_store_resolver=resolver,
        )
        second = prepare_audit_export_snapshot(
            db,
            coordination_token=leader_token_for(db, "run-export"),
            config=config,
            signing_key=None,
            content_store=store,
            content_store_resolver=resolver,
        )

        assert second.snapshot_id == first.snapshot_id
        assert b"".join(second.reader.iter_verified_chunks()).endswith(b"\n")
        assert second.reader.read_verified_signed_manifest().endswith(b"}")
    finally:
        db.close()


def test_hmac_snapshot_streaming_derivation_and_production_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'hmac.db'}")
    store = _MemoryContentStore()
    try:
        _insert_terminal_run(db)
        snapshot = prepare_audit_export_snapshot(
            db,
            coordination_token=leader_token_for(db, "run-export"),
            config=_config(
                signing_mode="hmac_sha256",
                signer_key_id="audit-key-v1",
                signing_secret_ref="AUDIT_EXPORT_TEST_KEY",
                exporter_version="landscape-exporter-auth-v2",
                compartment_id="test-compartment",
            ),
            signing_key=b"integration-signing-key",
            content_store=store,
        )

        records = [json.loads(line) for chunk in snapshot.reader.iter_verified_chunks() for line in chunk.splitlines()]
        manifest = json.loads(snapshot.reader.read_verified_signed_manifest())
        assert [record["record_type"] for record in records] == ["run", "audit_export_config", "auth_event_coverage"]
        assert all(isinstance(record["signature"], str) and len(record["signature"]) == 64 for record in records)
        assert isinstance(manifest["signature"], str) and len(manifest["signature"]) == 64
    finally:
        db.close()


def test_single_export_rotation_policy_refuses_a_different_signer_winner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'single-export.db'}")
    store = _MemoryContentStore()
    try:
        _insert_terminal_run(db)
        prepare_audit_export_snapshot(
            db,
            coordination_token=leader_token_for(db, "run-export"),
            config=_config(
                signing_mode="hmac_sha256",
                signer_key_id="audit-key-v1",
                signing_secret_ref="AUDIT_EXPORT_TEST_KEY_V1",
                signer_rotation_policy="single_export",
                exporter_version="landscape-exporter-auth-v2",
                compartment_id="test-compartment",
            ),
            signing_key=b"first-signing-key",
            content_store=store,
        )

        with pytest.raises(ValueError, match="single_export"):
            prepare_audit_export_snapshot(
                db,
                coordination_token=leader_token_for(db, "run-export"),
                config=_config(
                    signing_mode="hmac_sha256",
                    signer_key_id="audit-key-v2",
                    signing_secret_ref="AUDIT_EXPORT_TEST_KEY_V2",
                    signer_rotation_policy="single_export",
                    exporter_version="landscape-exporter-auth-v2",
                    compartment_id="test-compartment",
                ),
                signing_key=b"second-signing-key",
                content_store=store,
            )

        with db.engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(audit_export_snapshots_table)) == 1
    finally:
        db.close()


def test_rotated_store_reuses_prior_winner_only_through_persistent_resolver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'rotation.db'}")
    old_store = _MemoryContentStore("audit-store-v1")
    new_store = _MemoryContentStore("audit-store-v2")
    resolver = AuditExportContentStoreResolver()
    try:
        _insert_terminal_run(db)
        first = prepare_audit_export_snapshot(
            db,
            coordination_token=leader_token_for(db, "run-export"),
            config=_config(),
            signing_key=None,
            content_store=old_store,
            content_store_resolver=resolver,
        )
        second = prepare_audit_export_snapshot(
            db,
            coordination_token=leader_token_for(db, "run-export"),
            config=_config(),
            signing_key=None,
            content_store=new_store,
            content_store_resolver=resolver,
        )

        assert second.snapshot_id == first.snapshot_id
        assert new_store.put_count == 0
        assert b"".join(second.reader.iter_verified_chunks()).endswith(b"\n")

        with pytest.raises(LookupError, match=r"audit-store-v1.*unresolvable"):
            prepare_audit_export_snapshot(
                db,
                coordination_token=leader_token_for(db, "run-export"),
                config=_config(),
                signing_key=None,
                content_store=new_store,
                content_store_resolver=AuditExportContentStoreResolver(),
            )
    finally:
        db.close()


@pytest.mark.parametrize(
    "seam",
    (
        SinkEffectExecutionSeam.AFTER_INSPECTION,
        SinkEffectExecutionSeam.BEFORE_EFFECT,
        SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN,
        SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE,
        SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE,
    ),
)
def test_interrupted_audit_export_effect_reuses_snapshot_and_publishes_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam: SinkEffectExecutionSeam,
) -> None:
    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'recovery.db'}")
    store = _MemoryContentStore()
    try:
        _insert_terminal_run(db)
        # Production order (ADR-048 §4): the export seat is claimed first and
        # every export write runs under it — see the csv scenario for why the
        # crashed leader's token must not be used here.
        export_token = _export_seat(db, worker_id="audit-export-worker")
        snapshot = prepare_audit_export_snapshot(
            db,
            coordination_token=export_token,
            config=_config(),
            signing_key=None,
            content_store=store,
        )
        factory = RecorderFactory(db)
        sink_node_id = register_test_node(
            factory.data_flow,
            "run-export",
            "audit-export",
            node_type=NodeType.SINK,
            plugin_name="audit-export-test",
        )
        target = _Target()
        injected = False

        def fail_once(observed: SinkEffectExecutionSeam) -> None:
            nonlocal injected
            if observed is seam and not injected:
                injected = True
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            execute_audit_export_effect(
                factory=factory,
                snapshot=snapshot,
                sink=_AuditExportSink(target),
                sink_node_id=sink_node_id,
                target_config={"path": "audit-export.json"},
                worker_id="audit-export-worker",
                coordination_token=export_token,
                fault_hook=fail_once,
            )

        factory = RecorderFactory(db)
        (effect_before,) = factory.execution.sink_effects.get_effects_for_run("run-export")
        (operation_before,) = tuple(
            operation for operation in factory.execution.get_operations_for_run("run-export") if operation.sink_effect_id is not None
        )
        assert operation_before.sink_effect_id == effect_before.effect_id
        if seam is SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE:
            assert effect_before.state is SinkEffectState.FINALIZED
            assert operation_before.status == "completed"
            assert operation_before.completed_at is not None
        else:
            expected = SinkEffectState.RESERVED if seam is SinkEffectExecutionSeam.AFTER_INSPECTION else SinkEffectState.IN_FLIGHT
            assert effect_before.state is expected
            assert operation_before.status == "open"
            assert operation_before.completed_at is None

        result = execute_audit_export_effect(
            factory=RecorderFactory(db),
            snapshot=snapshot,
            sink=_AuditExportSink(target),
            sink_node_id=sink_node_id,
            target_config={"path": "audit-export.json"},
            worker_id="audit-export-worker",
            coordination_token=export_token,
        )

        assert target.publication_count == 1
        assert result.artifact.sink_effect_id == target.effect_id
        assert result.state_ids == () and result.outcome_ids == ()
        factory = RecorderFactory(db)
        (effect_after,) = factory.execution.sink_effects.get_effects_for_run("run-export")
        (operation_after,) = tuple(
            operation for operation in factory.execution.get_operations_for_run("run-export") if operation.sink_effect_id is not None
        )
        assert effect_after.state is SinkEffectState.FINALIZED
        assert effect_after.effect_id == effect_before.effect_id
        attempts = factory.execution.sink_effects.get_attempts(effect_after.effect_id)
        assert [a.generation for a in attempts if a.action is SinkEffectAttemptAction.INSPECT] == [1]
        assert effect_after.artifact_id == effect_before.artifact_id
        assert operation_after.operation_id == operation_before.operation_id
        assert operation_after.sink_effect_id == effect_after.effect_id
        assert operation_after.status == "completed"
        assert operation_after.completed_at is not None
    finally:
        db.close()


@pytest.mark.parametrize("signed", [False, True])
def test_json_sink_replays_verified_snapshot_and_exact_manifest_after_response_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    signed: bool,
) -> None:
    from elspeth.plugins.sinks import _local_file_effects
    from elspeth.plugins.sinks.json_sink import JSONSink

    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'json-adapter.db'}")
    store = _MemoryContentStore()
    try:
        _insert_terminal_run(db)
        # Production order (ADR-048 §4): the export seat is claimed first and
        # every export write runs under it — see the csv scenario for why the
        # crashed leader's token must not be used here.
        export_token = _export_seat(db, worker_id="audit-export-json-worker")
        snapshot = prepare_audit_export_snapshot(
            db,
            coordination_token=export_token,
            config=_config(
                format="json",
                signing_mode="hmac_sha256" if signed else "unsigned",
                signer_key_id="audit-key-v1" if signed else "UNSIGNED",
                signing_secret_ref="AUDIT_EXPORT_TEST_KEY" if signed else None,
                exporter_version="landscape-exporter-auth-v2",
                compartment_id="test-compartment",
            ),
            signing_key=b"integration-signing-key" if signed else None,
            content_store=store,
        )
        assert snapshot.export_format is AuditExportFormat.JSON
        expected = b"".join(snapshot.reader.iter_verified_chunks()) + snapshot.reader.read_verified_signed_manifest()
        output = tmp_path / "audit.jsonl"
        sink_options = {"path": str(output), "format": "jsonl", "mode": "write", "schema": {"mode": "observed"}}
        factory = RecorderFactory(db)
        sink_node_id = register_test_node(
            factory.data_flow,
            "run-export",
            "audit-export-json",
            node_type=NodeType.SINK,
            plugin_name="json",
        )
        publications: list[Path] = []
        monkeypatch.setattr(_local_file_effects, "_after_replace", lambda path: publications.append(path))

        with pytest.raises(SinkEffectInjectedFault):
            execute_audit_export_effect(
                factory=factory,
                snapshot=snapshot,
                sink=JSONSink(sink_options),
                sink_node_id=sink_node_id,
                target_config=sink_options,
                worker_id="audit-export-json-worker",
                coordination_token=export_token,
                fault_hook=lambda seam: (
                    (_ for _ in ()).throw(SinkEffectInjectedFault(seam))
                    if seam is SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE
                    else None
                ),
            )

        result = execute_audit_export_effect(
            factory=RecorderFactory(db),
            snapshot=snapshot,
            sink=JSONSink(sink_options),
            sink_node_id=sink_node_id,
            target_config=sink_options,
            worker_id="audit-export-json-worker",
            coordination_token=export_token,
        )

        assert output.read_bytes() == expected
        assert output.read_bytes().endswith(snapshot.reader.read_verified_signed_manifest())
        assert publications == [output]
        assert result.artifact.content_hash == sha256(expected).hexdigest()
    finally:
        db.close()


def test_csv_sink_recovers_exact_bundle_without_republication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from elspeth.plugins.sinks import _audit_export_bundle_effects
    from elspeth.plugins.sinks.csv_sink import CSVSink

    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'csv-adapter.db'}")
    store = _MemoryContentStore()
    try:
        _insert_terminal_run(db)
        # Production order (ADR-048 §4): resume_audit_export CLAIMS the export
        # seat first, and every export write then runs under it. Preparing under
        # the CRASHED leader's token instead fences with that dead seat's own
        # identity, and the fence's verify-and-extend then EXTENDS it — reviving
        # the leader this scenario's takeover exists to depose.
        export_token = _export_seat(db, worker_id="audit-export-csv-worker")
        snapshot = prepare_audit_export_snapshot(
            db,
            coordination_token=export_token,
            config=_config(format="csv"),
            signing_key=None,
            content_store=store,
        )
        assert snapshot.export_format is AuditExportFormat.CSV
        target = tmp_path / "audit-bundle"
        sink_options = {"path": str(target), "mode": "write", "schema": {"mode": "observed"}}
        factory = RecorderFactory(db)
        sink_node_id = register_test_node(
            factory.data_flow,
            "run-export",
            "audit-export-csv",
            node_type=NodeType.SINK,
            plugin_name="csv",
        )
        publications: list[Path] = []
        monkeypatch.setattr(
            _audit_export_bundle_effects,
            "_after_parent_fsync_before_return",
            lambda path: publications.append(path),
        )

        with pytest.raises(SinkEffectInjectedFault):
            execute_audit_export_effect(
                factory=factory,
                snapshot=snapshot,
                sink=CSVSink(sink_options),
                sink_node_id=sink_node_id,
                target_config=sink_options,
                worker_id="audit-export-csv-worker",
                coordination_token=export_token,
                fault_hook=lambda seam: (
                    (_ for _ in ()).throw(SinkEffectInjectedFault(seam))
                    if seam is SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE
                    else None
                ),
            )

        result = execute_audit_export_effect(
            factory=RecorderFactory(db),
            snapshot=snapshot,
            sink=CSVSink(sink_options),
            sink_node_id=sink_node_id,
            target_config=sink_options,
            worker_id="audit-export-csv-worker",
            coordination_token=export_token,
        )

        assert (target / _audit_export_bundle_effects.AUDIT_MANIFEST_NAME).read_bytes() == snapshot.reader.read_verified_signed_manifest()
        assert publications == [target]
        assert result.artifact.path_or_uri.endswith("/audit-bundle")
    finally:
        db.close()


def _resume_settings_bundle(sink_options: dict[str, object], config: LandscapeExportSettings) -> SimpleNamespace:
    """Settings view carrying the exact export authority resume_audit_export reads."""
    return SimpleNamespace(
        sinks={"output": SimpleNamespace(plugin="json", options=dict(sink_options))},
        landscape=SimpleNamespace(export=config),
    )


def _json_sink_factory(sink_options: dict[str, object]):  # type: ignore[no-untyped-def]
    from elspeth.engine.orchestrator.preflight import SinkEffectExecutionPurpose, SinkEffectRuntimeBinding
    from elspeth.plugins.sinks.json_sink import JSONSink

    def factory(sink_name: str) -> SinkEffectRuntimeBinding:
        sink = JSONSink(dict(sink_options))
        return SinkEffectRuntimeBinding(
            sink_name=sink_name,
            sink=sink,
            sink_type=JSONSink,
            config_fingerprint=stable_hash(dict(sink_options)),
            purpose=SinkEffectExecutionPurpose.AUDIT_EXPORT,
            effect_mode=JSONSink._resolve_sink_effect_mode(
                dict(sink_options),
                purpose=SinkEffectExecutionPurpose.AUDIT_EXPORT,
            ),
        )

    return factory


def _set_export_status_row(db: LandscapeDB, run_id: str, status: str | None, error: str | None = None) -> None:
    with db.engine.begin() as connection:
        connection.execute(runs_table.update().where(runs_table.c.run_id == run_id).values(export_status=status, export_error=error))


def test_resume_audit_export_recovers_lost_publication_response_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """elspeth-8fd1f415b9: a completed run whose export crashed mid-publication
    (export PENDING/FAILED, effect PREPARED/IN_FLIGHT) is recoverable through
    the production resume driver: the snapshot winner is reused, the durable
    effect is reconciled without republication, and export status converges
    to COMPLETED."""
    from elspeth.contracts import ExportStatus
    from elspeth.core.landscape.execution import sink_effect_lifecycle
    from elspeth.engine.clock import MockClock
    from elspeth.engine.orchestrator import audit_export_effects
    from elspeth.engine.orchestrator.export import resume_audit_export
    from elspeth.plugins.sinks import _local_file_effects

    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'resume-driver.db'}")
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    try:
        _insert_terminal_run(db)
        # The crashed original attempt left the export marked PENDING.
        _set_export_status_row(db, "run-export", "pending")

        output = tmp_path / "audit.jsonl"
        sink_options: dict[str, object] = {
            "path": str(output),
            "format": "jsonl",
            "mode": "write",
            "schema": {"mode": "observed"},
        }
        settings = _resume_settings_bundle(sink_options, _config())
        sink_factory = _json_sink_factory(sink_options)
        lease_ttl = timedelta(seconds=2)
        clock = MockClock(start=datetime.now(UTC).timestamp())
        poll_sleeps: list[float] = []
        original_execute = audit_export_effects.execute_audit_export_effect
        # The crashed attempt's lease lapses on the Landscape database clock
        # (ADR-047), which the mock clock cannot move: once the resume has
        # polled for a TTL, the deadline is written into the database's past
        # exactly where it would have lapsed on the resume's own clock.
        held_lease: list[str] = []

        def advance_clock(seconds: float) -> None:
            assert seconds > 0.0
            poll_sleeps.append(seconds)
            clock.advance(seconds)
            if held_lease and sum(poll_sleeps) >= lease_ttl.total_seconds():
                expire_sink_effect_lease(db.engine, held_lease.pop())

        def execute_with_deterministic_lease(**kwargs: object):  # type: ignore[no-untyped-def]
            return original_execute(
                **kwargs,
                lease_ttl=lease_ttl,
                clock=clock,
                sleep=advance_clock,
                poll_interval=0.25,
            )

        monkeypatch.setattr(sink_effect_lifecycle, "now", clock.now_utc)
        monkeypatch.setattr(audit_export_effects, "execute_audit_export_effect", execute_with_deterministic_lease)

        # Attempt 1: the publication lands durably but the response is lost.
        def lose_response(_target: Path) -> None:
            raise RuntimeError("publication response lost")

        monkeypatch.setattr(_local_file_effects, "_after_replace", lose_response)
        with pytest.raises(RuntimeError, match="publication response lost"):
            resume_audit_export(
                db,
                "run-export",
                settings,
                sink_factory,
                payload_store=object(),
                audit_export_content_store=store,
                audit_export_content_store_resolver=resolver,
                worker_id="audit-export-resume-worker-1",
            )

        run = RecorderFactory(db).run_lifecycle.get_run("run-export")
        assert run is not None
        assert run.export_status is ExportStatus.FAILED
        assert run.export_error is not None and "publication response lost" in run.export_error
        factory = RecorderFactory(db)
        (effect_before,) = factory.execution.sink_effects.get_effects_for_run("run-export")
        assert effect_before.state is SinkEffectState.IN_FLIGHT
        assert effect_before.input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT
        assert effect_before.required_snapshot_slot == 0
        assert effect_before.required_member_ordinal is None
        assert effect_before.lease_expires_at is not None
        assert effect_before.lease_expires_at.replace(tzinfo=UTC) > clock.now_utc()

        # Attempt 2: resume reconciles the applied effect without republishing.
        held_lease.append(effect_before.effect_id)
        republications: list[Path] = []
        monkeypatch.setattr(_local_file_effects, "_after_replace", lambda path: republications.append(path))
        resume_audit_export(
            db,
            "run-export",
            settings,
            sink_factory,
            payload_store=object(),
            audit_export_content_store=store,
            audit_export_content_store_resolver=resolver,
            worker_id="audit-export-resume-worker-2",
        )

        run = RecorderFactory(db).run_lifecycle.get_run("run-export")
        assert run is not None
        assert run.export_status is ExportStatus.COMPLETED
        assert republications == [], "reconciled effect must not republish"
        factory = RecorderFactory(db)
        (effect_after,) = factory.execution.sink_effects.get_effects_for_run("run-export")
        assert effect_after.state is SinkEffectState.FINALIZED
        assert effect_after.effect_id == effect_before.effect_id
        assert effect_after.artifact_id == effect_before.artifact_id
        assert effect_after.input_kind is effect_before.input_kind
        assert effect_after.config_hash == effect_before.config_hash
        assert effect_after.membership_or_manifest_hash == effect_before.membership_or_manifest_hash
        assert effect_after.group_payload_hash == effect_before.group_payload_hash
        assert effect_after.target_json == effect_before.target_json
        assert poll_sleeps
        assert all(0.0 < seconds <= 0.25 for seconds in poll_sleeps)
        assert sum(poll_sleeps) <= lease_ttl.total_seconds() + 0.25
        # Both resume attempts released the export seat on the way out
        # (ADR-048 §4), so this re-derivation takes the seat the way a third
        # export leader would rather than reading a vacant one back.
        assertion_token = RecorderFactory(db).run_coordination.acquire_export_leadership(
            run_id="run-export",
            worker_id="audit-export-assertion-worker",
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
        )
        snapshot = prepare_audit_export_snapshot(
            db,
            coordination_token=assertion_token,
            config=_config(),
            signing_key=None,
            content_store=store,
            content_store_resolver=resolver,
        )
        assert effect_after.group_payload_hash == snapshot.snapshot_hash
        assert effect_after.membership_or_manifest_hash == snapshot.manifest_hash
        expected = b"".join(snapshot.reader.iter_verified_chunks()) + snapshot.reader.read_verified_signed_manifest()
        assert output.read_bytes() == expected
    finally:
        db.close()


def test_resume_audit_export_adopts_completion_won_during_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delayed resume worker cannot regress COMPLETED after its stale read."""
    from elspeth.contracts import ExportStatus
    from elspeth.engine.orchestrator import export as export_module

    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'resume-admission-race.db'}")
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    sink_options: dict[str, object] = {
        "path": str(tmp_path / "audit.jsonl"),
        "format": "jsonl",
        "mode": "write",
        "schema": {"mode": "observed"},
    }
    try:
        _insert_terminal_run(db)
        _set_export_status_row(db, "run-export", "pending")

        def complete_during_target_check(*_args: object, **_kwargs: object) -> None:
            # The peer that wins is an export leader in its own right: it takes
            # the lapsed seat, completes under it, and vacates it (ADR-048 §4).
            # The delayed loser then takes the vacant seat and must adopt.
            repositories = RecorderFactory(db)
            peer_token = repositories.run_coordination.acquire_export_leadership(
                run_id="run-export",
                worker_id="audit-export-peer",
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            )
            repositories.run_lifecycle.set_export_status(ExportStatus.COMPLETED, coordination_token=peer_token)
            repositories.run_coordination.release_seat(token=peer_token)
            return None

        monkeypatch.setattr(export_module, "_audit_export_resume_target_refusal", complete_during_target_check)
        monkeypatch.setattr(
            export_module,
            "export_landscape",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("completed loser must not export")),
        )

        export_module.resume_audit_export(
            db,
            "run-export",
            _resume_settings_bundle(sink_options, _config()),
            _json_sink_factory(sink_options),
            payload_store=object(),
            audit_export_content_store=store,
            audit_export_content_store_resolver=resolver,
            worker_id="audit-export-loser",
        )

        run = RecorderFactory(db).run_lifecycle.get_run("run-export")
        assert run is not None
        assert run.export_status is ExportStatus.COMPLETED
        assert run.exported_at is not None
        assert run.export_error is None
    finally:
        db.close()


@pytest.mark.parametrize("lease_contention", (True, False))
def test_resume_audit_export_only_adopts_peer_completion_for_lease_contention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lease_contention: bool,
) -> None:
    """Peer completion is equivalent success only for the typed lease loser."""
    from elspeth.contracts import ExportStatus
    from elspeth.engine.executors.sink_effects import SinkEffectLeaseHeld
    from elspeth.engine.orchestrator import export as export_module

    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / f'resume-failure-race-{lease_contention}.db'}")
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    sink_options: dict[str, object] = {
        "path": str(tmp_path / "audit.jsonl"),
        "format": "jsonl",
        "mode": "write",
        "schema": {"mode": "observed"},
    }
    try:
        _insert_terminal_run(db)
        _set_export_status_row(db, "run-export", "failed", "retry me")

        def completed_peer_then_fail(*_args: object, **_kwargs: object) -> None:
            RecorderFactory(db).run_lifecycle.set_export_status(
                ExportStatus.COMPLETED, coordination_token=leader_coordination_token(RecorderFactory(db), "run-export")
            )
            if lease_contention:
                raise SinkEffectLeaseHeld("peer still owns the sink-effect lease")
            raise RuntimeError("unrelated export corruption")

        monkeypatch.setattr(export_module, "export_landscape", completed_peer_then_fail)
        call = lambda: export_module.resume_audit_export(  # noqa: E731
            db,
            "run-export",
            _resume_settings_bundle(sink_options, _config()),
            _json_sink_factory(sink_options),
            payload_store=object(),
            audit_export_content_store=store,
            audit_export_content_store_resolver=resolver,
            worker_id="audit-export-loser",
        )
        if lease_contention:
            call()
        else:
            with pytest.raises(RuntimeError, match="unrelated export corruption"):
                call()

        run = RecorderFactory(db).run_lifecycle.get_run("run-export")
        assert run is not None
        assert run.export_status is ExportStatus.COMPLETED
        assert run.exported_at is not None
        assert run.export_error is None
    finally:
        db.close()


@pytest.mark.parametrize("mutation", ("path", "bucket", "key", "options", "format"))
def test_resume_audit_export_refuses_a_different_persisted_target_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """A lost publication response may only reconcile the original target."""
    from elspeth.contracts import ExportStatus
    from elspeth.engine.orchestrator.export import resume_audit_export
    from elspeth.plugins.sinks import _local_file_effects

    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / f'resume-target-{mutation}.db'}")
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    try:
        _insert_terminal_run(db)
        _set_export_status_row(db, "run-export", "pending")
        original_output = tmp_path / "audit-original.jsonl"
        original_options: dict[str, object] = {
            "path": str(original_output),
            "format": "jsonl",
            "mode": "write",
            "schema": {"mode": "observed"},
        }

        monkeypatch.setattr(
            _local_file_effects,
            "_after_replace",
            lambda _target: (_ for _ in ()).throw(RuntimeError("publication response lost")),
        )
        with pytest.raises(RuntimeError, match="publication response lost"):
            resume_audit_export(
                db,
                "run-export",
                _resume_settings_bundle(original_options, _config()),
                _json_sink_factory(original_options),
                payload_store=object(),
                audit_export_content_store=store,
                audit_export_content_store_resolver=resolver,
                worker_id="audit-export-original-worker",
            )

        with db.engine.begin() as connection:
            connection.execute(
                sink_effects_table.update().values(
                    lease_expires_at=datetime(2020, 1, 1, tzinfo=UTC),
                    lease_heartbeat_at=datetime(2020, 1, 1, tzinfo=UTC),
                )
            )

        changed_output = tmp_path / "audit-changed.jsonl"
        changed_options = dict(original_options)
        changed_config = _config()
        if mutation == "path":
            changed_options["path"] = str(changed_output)
        elif mutation == "bucket":
            changed_options["bucket"] = "different-bucket"
        elif mutation == "key":
            changed_options["key"] = "different/audit.jsonl"
        elif mutation == "options":
            changed_options["schema"] = {"mode": "strict"}
        else:
            changed_config = _config(format="csv")

        def unexpected_sink_factory(_sink_name: str):  # type: ignore[no-untyped-def]
            raise AssertionError("target mismatch must be refused before sink construction")

        monkeypatch.setattr(_local_file_effects, "_after_replace", lambda _target: None)
        with pytest.raises(ValueError, match="target identity"):
            resume_audit_export(
                db,
                "run-export",
                _resume_settings_bundle(changed_options, changed_config),
                unexpected_sink_factory,
                payload_store=object(),
                audit_export_content_store=store,
                audit_export_content_store_resolver=resolver,
                worker_id="audit-export-changed-worker",
            )

        run = RecorderFactory(db).run_lifecycle.get_run("run-export")
        assert run is not None
        assert run.export_status is ExportStatus.FAILED
        assert run.export_format == "json"
        assert run.export_sink == "output"
        assert original_output.exists()
        assert not changed_output.exists()
        with db.read_only_connection() as connection:
            assert connection.scalar(select(func.count()).select_from(sink_effects_table)) == 1
    finally:
        db.close()


def test_resume_audit_export_refuses_ineligible_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail closed: resume refuses missing runs, non-export-terminal runs, and
    already-completed exports before any mutation or publication."""
    from elspeth.engine.orchestrator.export import resume_audit_export

    monkeypatch.chdir(tmp_path)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'resume-refusals.db'}")
    store = _MemoryContentStore()
    resolver = AuditExportContentStoreResolver()
    resolver.register(store)
    sink_options: dict[str, object] = {
        "path": str(tmp_path / "audit.jsonl"),
        "format": "jsonl",
        "mode": "write",
        "schema": {"mode": "observed"},
    }
    settings = _resume_settings_bundle(sink_options, _config())
    sink_factory = _json_sink_factory(sink_options)

    def attempt(run_id: str) -> None:
        resume_audit_export(
            db,
            run_id,
            settings,
            sink_factory,
            payload_store=object(),
            audit_export_content_store=store,
            audit_export_content_store_resolver=resolver,
            worker_id="audit-export-resume-worker",
        )

    try:
        with pytest.raises(NonResumableRunError, match="not found") as exc_info:
            attempt("run-missing")
        assert exc_info.value.cause is ResumeRefusalCause.RUN_NOT_FOUND

        with db.engine.begin() as connection:
            connection.execute(
                runs_table.insert().values(
                    run_id="run-running",
                    started_at=_COMPLETED_AT,
                    completed_at=None,
                    config_hash="0" * 64,
                    settings_json="{}",
                    payload_mode=PayloadRunMode.AUDIT_ONLY,
                    rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                    canonical_version="v1",
                    status="running",
                    openrouter_catalog_sha256="1" * 64,
                    openrouter_catalog_source="bundled",
                )
            )
        with pytest.raises(NonResumableRunError, match="export-terminal") as exc_info:
            attempt("run-running")
        assert exc_info.value.cause is ResumeRefusalCause.RUN_NOT_FINALIZED

        _insert_terminal_run(db, "run-export-done")
        _set_export_status_row(db, "run-export-done", "completed")
        with pytest.raises(NonResumableRunError, match="already completed") as exc_info:
            attempt("run-export-done")
        assert exc_info.value.cause is ResumeRefusalCause.EXPORT_ALREADY_COMPLETED

        assert store.put_count == 0, "refusals must precede any content-store write"
    finally:
        db.close()
