"""Re-drive authority survives slow snapshots and ends at database expiry."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from threading import Event, Thread, current_thread
from typing import BinaryIO, cast
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts import ExportStatus
from elspeth.contracts.audit_export import (
    AuditExportContentStoreResolver,
    AuditExportTerminalWitness,
    IterableBoundAuditExportContentReader,
    RegisteredAuditExportContent,
)
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.sink_effects import SinkEffectAttemptAction, SinkEffectAttemptState, SinkEffectState
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.config import ElspethSettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.export_read_model import ConnectionBoundExportReadModel
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import audit_export_snapshots_table, runs_table
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam
from elspeth.engine.orchestrator import export
from elspeth.plugins.sinks import _local_file_effects
from tests.fixtures.landscape import expire_leader_seat, expire_sink_effect_lease
from tests.fixtures.stores import MockPayloadStore
from tests.integration.pipeline.test_audit_export_effect_recovery import (
    _config,
    _insert_terminal_run,
    _json_sink_factory,
    _MemoryContentStore,
    _resume_settings_bundle,
)

_RUN = "run-export"


@pytest.fixture
def export_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB(f"sqlite:///{tmp_path / 'export.db'}", pool_size=2, max_overflow=0, pool_timeout=0.5) as db:
        yield db


def _resume(db: LandscapeDB, store: _MemoryContentStore, *, worker: str = "exporter") -> None:
    options: dict[str, object] = {
        "path": str(Path.cwd() / "audit.jsonl"),
        "format": "jsonl",
        "mode": "write",
        "schema": {"mode": "observed"},
    }
    export.resume_audit_export(
        db,
        _RUN,
        cast(ElspethSettings, _resume_settings_bundle(options, _config())),
        _json_sink_factory(options),
        payload_store=MockPayloadStore(),
        audit_export_content_store=store,
        audit_export_content_store_resolver=AuditExportContentStoreResolver(),
        worker_id=worker,
    )


def _retirement_seat(db: LandscapeDB) -> CoordinationToken:
    return RunCoordinationRepository(db.engine).acquire_reconciliation_leadership(
        run_id=_RUN, worker_id="retire", window_seconds=80, expected_status=RunStatus.COMPLETED
    )


def _assert_pending(db: LandscapeDB) -> None:
    run = RecorderFactory(db).run_lifecycle.get_run(_RUN)
    assert run is not None
    assert run.export_status is ExportStatus.PENDING
    assert run.export_error is None


class ExportRenewalCases:
    @pytest.fixture(autouse=True)
    def _isolated(self, export_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        _insert_terminal_run(export_db)

    def test_mark_after_advisory_admission_refuses_before_hydration(self, export_db: LandscapeDB) -> None:
        store = _MemoryContentStore()

        def mark_after_preflight(*args: object) -> None:
            with export_db.write_connection() as conn:
                conn.execute(
                    runs_table.update().where(runs_table.c.run_id == _RUN).values(payloads_purged_at=read_landscape_decision_time(conn))
                )

        with (
            patch.object(export, "_audit_export_resume_target_refusal", side_effect=mark_after_preflight),
            patch.object(export, "prepare_audit_export_binding", wraps=export.prepare_audit_export_binding) as hydrate,
            pytest.raises(NonResumableRunError) as refusal,
        ):
            _resume(export_db, store)
        assert refusal.value.cause is ResumeRefusalCause.PAYLOADS_PURGED
        hydrate.assert_not_called()
        assert store.put_count == 0
        run = RecorderFactory(export_db).run_lifecycle.get_run(_RUN)
        assert run is not None and run.export_status is None
        # Both slots must be returned even if the grant itself was refused.
        with export_db.engine.connect() as first, export_db.engine.connect() as second:
            assert first.connection.driver_connection is not second.connection.driver_connection

    @pytest.mark.parametrize("takeover", [False, True])
    def test_export_expiry_refuses_without_takeover(self, export_db: LandscapeDB, takeover: bool) -> None:
        store = _MemoryContentStore()
        put = store.put_immutable
        successors: list[CoordinationToken] = []

        def lapse(content: bytes, *, candidate_id: str, object_kind: str) -> str:
            ref = put(content, candidate_id=candidate_id, object_kind=object_kind)
            if store.put_count == 1:
                expire_leader_seat(export_db, _RUN)
                if takeover:
                    successors.append(_retirement_seat(export_db))
            return ref

        with patch.object(store, "put_immutable", side_effect=lapse), pytest.raises(RuntimeError, match="may be partial"):
            _resume(export_db, store)
        assert store.put_count == 1
        assert store.orphans == []
        with export_db.read_only_connection() as conn:
            assert conn.scalar(select(audit_export_snapshots_table.c.snapshot_id)) is None
        _assert_pending(export_db)
        if takeover:
            holder = RunCoordinationRepository(export_db.engine).seat_holder(run_id=_RUN)
            assert holder is not None
            assert holder.leader_worker_id == successors[0].worker_id
            assert holder.leader_epoch == successors[0].leader_epoch
        else:
            _resume(export_db, store, worker="successor")
            assert Path("audit.jsonl").exists()

    def test_expiry_during_reread_refuses_next_object_and_registration(self, export_db: LandscapeDB) -> None:
        store = _MemoryContentStore()
        read = store.open_registered

        def lapse(registration: RegisteredAuditExportContent) -> IterableBoundAuditExportContentReader:
            opened = read(registration)
            expire_leader_seat(export_db, _RUN)
            return opened

        with (
            patch.object(store, "open_registered", side_effect=lapse) as reads,
            patch.object(
                IterableBoundAuditExportContentReader, "read", autospec=True, side_effect=IterableBoundAuditExportContentReader.read
            ) as fetch,
            pytest.raises(RuntimeError, match="may be partial"),
        ):
            _resume(export_db, store)
        reads.assert_called_once()
        fetch.assert_not_called()
        assert store.orphans == []
        with export_db.read_only_connection() as conn:
            assert conn.scalar(select(audit_export_snapshots_table.c.snapshot_id)) is None
        _assert_pending(export_db)

    def test_expiry_during_snapshot_prevents_first_put(self, export_db: LandscapeDB) -> None:
        from elspeth.engine.orchestrator import audit_export_effects

        store = _MemoryContentStore()
        original = audit_export_effects._read_spooled

        def expire_during_read(spool: BinaryIO, offset: int, size: int) -> bytes:
            content = original(spool, offset, size)
            expire_leader_seat(export_db, _RUN)
            return content

        with patch.object(audit_export_effects, "_read_spooled", expire_during_read), pytest.raises(RuntimeError, match="may be partial"):
            _resume(export_db, store)
        assert store.put_count == 0
        assert not store.orphans
        _assert_pending(export_db)

    def test_expiry_after_attempt_before_send(self, export_db: LandscapeDB) -> None:
        def expire_before_dispatch(coordinator: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
                expire_leader_seat(export_db, _RUN)

        with patch.object(SinkEffectCoordinator, "_fault", expire_before_dispatch), pytest.raises(RuntimeError, match="may be partial"):
            _resume(export_db, _MemoryContentStore())
        assert not Path("audit.jsonl").exists()
        _assert_pending(export_db)

    def test_lost_confirmation_during_publication_leaves_attempt_for_reconciliation(
        self, export_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from elspeth.engine.orchestrator import export_renewal

        store = _MemoryContentStore()
        renew = RunCoordinationRepository.renew_export_leadership
        publishing, failed = Event(), Event()
        monkeypatch.setattr(export_renewal, "DEFAULT_RUN_HEARTBEAT_SECONDS", 0.05)

        def lose_confirmation(
            repo: RunCoordinationRepository, *, token: CoordinationToken, window_seconds: float, reserved: Connection | None = None
        ) -> None:
            renew(repo, token=token, window_seconds=window_seconds, reserved=reserved)
            if publishing.is_set():
                failed.set()
                raise PayloadCommitUnknown("renewal confirmation unavailable")

        def after_send(target: Path) -> None:
            assert target.is_file()
            publishing.set()
            assert failed.wait(10)

        with (
            patch.object(RunCoordinationRepository, "renew_export_leadership", lose_confirmation),
            patch.object(_local_file_effects, "_after_replace", after_send),
            pytest.raises(export_renewal.ExportAuthorityLost) as failure,
        ):
            _resume(export_db, store)
        assert isinstance(failure.value.__cause__, PayloadCommitUnknown)
        _assert_pending(export_db)
        effects = RecorderFactory(export_db).execution.sink_effects
        (effect,) = effects.get_effects_for_run(_RUN)
        assert effect.state is SinkEffectState.IN_FLIGHT and effect.finalized_at is None
        (commit,) = [a for a in effects.get_attempts(effect.effect_id) if a.action is SinkEffectAttemptAction.COMMIT]
        assert commit.state is SinkEffectAttemptState.INTENT
        expire_sink_effect_lease(export_db.engine, effect.effect_id)
        with patch.object(_local_file_effects, "_after_replace") as second:
            _resume(export_db, store, worker="next")
        second.assert_not_called()
        (reconciled,) = effects.get_effects_for_run(_RUN)
        assert reconciled.state is SinkEffectState.FINALIZED and reconciled.artifact_id == effect.artifact_id

    def test_expiry_during_failed_put_reports_uncertain_export(self, export_db: LandscapeDB) -> None:
        store = _MemoryContentStore()
        original = OSError("write response lost")

        def expire_and_fail(*args: object, **kwargs: object) -> None:
            expire_leader_seat(export_db, _RUN)
            raise original

        with (
            patch.object(store, "put_immutable", side_effect=expire_and_fail),
            pytest.raises(RuntimeError, match="may be partial") as failure,
        ):
            _resume(export_db, store)
        assert failure.value.__context__ is original
        _assert_pending(export_db)
        assert store.orphans == []

    def test_export_expiry_during_publication_refuses_settlement(self, export_db: LandscapeDB) -> None:
        def expire_after_publish(target: Path) -> None:
            assert target.is_file()
            expire_leader_seat(export_db, _RUN)

        with patch.object(_local_file_effects, "_after_replace", expire_after_publish), pytest.raises(RuntimeError, match="may be partial"):
            _resume(export_db, _MemoryContentStore())
        assert Path("audit.jsonl").exists()
        _assert_pending(export_db)
        (effect,) = RecorderFactory(export_db).execution.sink_effects.get_effects_for_run(_RUN)
        assert effect.state is SinkEffectState.IN_FLIGHT and effect.finalized_at is None

    def test_renews_while_snapshot_and_put_are_blocked(self, export_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.engine.orchestrator import export_renewal

        store = _MemoryContentStore()
        read = ConnectionBoundExportReadModel.get_export_terminal_witness
        put = store.put_immutable
        renew = RunCoordinationRepository.renew_export_leadership
        release = RunCoordinationRepository.release_seat
        worker: list[Thread] = []
        drivers: list[object] = []
        beat = Event()
        released = Event()
        monkeypatch.setattr(export_renewal, "DEFAULT_RUN_HEARTBEAT_SECONDS", 0.05)

        def observe(
            repo: RunCoordinationRepository, *, token: CoordinationToken, window_seconds: float, reserved: Connection | None = None
        ) -> None:
            renew(repo, token=token, window_seconds=window_seconds, reserved=reserved)
            if reserved is not None:
                worker.append(current_thread())
                drivers.append(reserved.connection.driver_connection)
                beat.set()

        def slow_read(model: ConnectionBoundExportReadModel, run_id: str) -> AuditExportTerminalWitness:
            witness = read(model, run_id)
            beat.clear()
            assert beat.wait(10)
            assert model.connection.in_transaction()
            assert model.connection.connection.driver_connection is not drivers[-1]
            assert current_thread() is not worker[-1]
            return witness

        def slow_put(content: bytes, *, candidate_id: str, object_kind: str) -> str:
            repository = RunCoordinationRepository(export_db.engine)
            initial = repository.live_leader(run_id=_RUN)
            assert initial is not None
            beat.clear()
            assert beat.wait(10)
            renewed = repository.live_leader(run_id=_RUN)
            assert renewed is not None and renewed.leader_epoch == initial.leader_epoch
            assert renewed.leader_heartbeat_expires_at > initial.leader_heartbeat_expires_at
            with pytest.raises(NonResumableRunError) as held:
                _retirement_seat(export_db)
            assert held.value.cause is ResumeRefusalCause.LEADER_LIVE
            return put(content, candidate_id=candidate_id, object_kind=object_kind)

        def joined(repo: RunCoordinationRepository, *, token: CoordinationToken) -> None:
            assert worker and all(not thread.is_alive() for thread in worker)
            release(repo, token=token)
            released.set()

        with (
            patch.object(RunCoordinationRepository, "renew_export_leadership", observe),
            patch.object(RunCoordinationRepository, "release_seat", joined),
            patch.object(ConnectionBoundExportReadModel, "get_export_terminal_witness", slow_read),
            patch.object(store, "put_immutable", side_effect=slow_put),
        ):
            _resume(export_db, store)
        assert released.is_set()
        assert len(set(worker)) == 1
        assert all(driver is drivers[0] for driver in drivers)
        assert Path("audit.jsonl").is_file()
        assert RunCoordinationRepository(export_db.engine).seat_holder(run_id=_RUN) is None


class TestSQLiteExportRenewal(ExportRenewalCases):
    pass


@pytest.mark.parametrize(
    ("body", "worker", "worker_first"),
    [
        (OSError("snapshot"), AuditIntegrityError("renewal"), True),
        (AuditIntegrityError("snapshot"), OSError("renewal"), False),
        (AuditIntegrityError("snapshot"), SystemExit(2), True),
        (OSError("snapshot"), PayloadCommitUnknown("renewal"), False),
    ],
)
def test_concurrent_export_and_renewal_failures(
    export_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch, body: BaseException, worker: BaseException, worker_first: bool
) -> None:
    from elspeth.engine.orchestrator import export_renewal

    repository = RunCoordinationRepository(export_db.engine)
    renewal = export_renewal.ExportRenewal(export_db, repository)
    exporting, failed = Event(), Event()
    monkeypatch.setattr(export_renewal, "DEFAULT_RUN_HEARTBEAT_SECONDS", 0.05)

    def heartbeat(*, token: CoordinationToken, window_seconds: float, reserved: Connection | None = None) -> None:
        if exporting.is_set():
            failed.set()
            raise worker

    primary, secondary = (worker, body) if worker_first else (body, worker)
    original = ValueError("snapshot input") if isinstance(body, OSError) else None
    with patch.object(repository, "renew_export_leadership", heartbeat), pytest.raises(type(primary)) as caught, renewal.reserve():
        renewal.activate(CoordinationToken(_RUN, "exporter", 1))
        exporting.set()
        assert failed.wait(10)
        raise body from original
    assert caught.value is primary
    if primary is body and original is not None:
        assert isinstance(caught.value.__cause__, BaseExceptionGroup)
        assert caught.value.__cause__.exceptions == (original, secondary)
    else:
        assert caught.value.__cause__ is secondary


def test_renewal_check_does_not_chain_integrity_failure_to_itself(export_db: LandscapeDB) -> None:
    from elspeth.engine.orchestrator import export_renewal

    repository = RunCoordinationRepository(export_db.engine)
    renewal = export_renewal.ExportRenewal(export_db, repository)
    error = AuditIntegrityError("renewal")
    with (
        patch.object(repository, "renew_export_leadership", side_effect=error),
        pytest.raises(AuditIntegrityError) as caught,
        renewal.reserve(),
    ):
        renewal.activate(CoordinationToken(_RUN, "exporter", 1))
    assert caught.value is error
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("shared", [True, False])
def test_independent_renewal_capacity_required(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    monkeypatch.chdir(tmp_path)
    db = (
        LandscapeDB.in_memory()
        if shared
        else LandscapeDB(f"sqlite:///{tmp_path / 'one.db'}", pool_size=1, max_overflow=0, pool_timeout=0.01)
    )
    with db:
        _insert_terminal_run(db)
        store = _MemoryContentStore()
        with pytest.raises(RuntimeError, match="independent"):
            _resume(db, store)
        assert store.put_count == 0
        run = RecorderFactory(db).run_lifecycle.get_run(_RUN)
        assert run is not None and run.export_status is None
