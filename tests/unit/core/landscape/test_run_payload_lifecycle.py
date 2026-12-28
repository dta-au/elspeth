"""Finalization and header identity after payload admission."""

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import Connection, Insert, Update, event, select
from sqlalchemy.engine.interfaces import ExecutionContext

from elspeth.contracts import Determinism, RunStatus
from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_admission import AuditOnlyAdmission, PayloadAdmissionError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import nodes_table as nodes
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.landscape.schema import run_coordination_events_table as events
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import leader_token_for, make_factory
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import _BODY, _FIRST, _PERMIT, _RUN, cancel_permit, promoted, staged
from tests.helpers.payload_faults import at_owner_commit
from tests.helpers.payload_writes import _leader, _source, owner_uses


class LifecycleCases:
    @pytest.mark.parametrize("status", [RunStatus.COMPLETED, RunStatus.INTERRUPTED, RunStatus.FAILED])
    @pytest.mark.parametrize(
        ("determinism", "grade"), [(Determinism.DETERMINISTIC, Grade.FULL_REPRODUCIBLE), (Determinism.IO_READ, Grade.REPLAY_REPRODUCIBLE)]
    )
    def test_terminal_grade_and_no_direct_revival(
        self, ledger_db: LandscapeDB, tmp_path: Path, status: RunStatus, determinism: Determinism, grade: Grade
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        _source(store, determinism)
        repo = make_factory(ledger_db, payload_store=store).run_lifecycle
        assert set(Grade) == {Grade.FULL_REPRODUCIBLE, Grade.REPLAY_REPRODUCIBLE}
        assert repo.compute_reproducibility_grade(_RUN) is grade
        result = repo.finalize_run(status, coordination_token=token)
        assert (result.status, result.reproducibility_grade) == (status, grade)
        assert result.completed_at is not None
        with pytest.raises(AuditIntegrityError, match="takeover"):
            repo.update_run_status(RunStatus.RUNNING, coordination_token=token)
        if status is RunStatus.COMPLETED:
            with pytest.raises(AuditIntegrityError):
                repo.update_run_status(RunStatus.FAILED, coordination_token=token)
        assert repo.get_run(_RUN) == result

    def test_invalid_determinism_cannot_be_finalized(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        _source(store)
        repo = make_factory(ledger_db).run_lifecycle
        with ledger_db.write_connection() as conn:
            conn.execute(nodes.update().values(determinism="unknown"))
        with pytest.raises(AuditIntegrityError, match="determinism"):
            repo.finalize_run(RunStatus.COMPLETED, coordination_token=token)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(runs.c.status, runs.c.completed_at, runs.c.reproducibility_grade)).one() == ("running", None, None)
            assert conn.scalar(select(events.c.run_id).where(events.c.event_type == "finalize")) is None

    def test_audit_only_cannot_acquire_payload_authority(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        repo = make_factory(ledger_db).run_lifecycle
        repo.begin_run(
            {},
            "v1",
            run_id=_RUN,
            payload_admission=AuditOnlyAdmission(),
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        token = leader_token_for(ledger_db, _RUN)
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with pytest.raises(PayloadAdmissionError):
            RunPayloadStore.resume(ledger_db, binding=binding, token=token)
        with pytest.raises(PayloadAdmissionError):
            staged(ledger_db, tmp_path)
        with pytest.raises(AuditIntegrityError, match="audit-only"):
            repo.begin_run(
                {},
                "v1",
                run_id=_RUN,
                run_start_permit=_PERMIT,
                payload_admission=AuditOnlyAdmission(),
                openrouter_catalog_sha256="a" * 64,
                openrouter_catalog_source="bundled",
            )
        assert not owner_uses(ledger_db, "RUN", _RUN)

    @pytest.mark.parametrize("permitted", [True, False])
    def test_header_rejects_changed_permit_or_input(self, ledger_db: LandscapeDB, tmp_path: Path, permitted: bool) -> None:
        permit = _PERMIT if permitted else None
        context = staged(ledger_db, tmp_path, permit=permit)
        context.store.store_as(_BODY, field_name=_FIRST.field_name, critical=True)
        with pytest.raises(PayloadAdmissionError, match="exact RUN"):
            promoted(context, permit=None if permitted else _PERMIT)
        with ledger_db.read_only_connection() as conn:
            for table in (runs, permits, seats, workers, events, uses):
                assert not conn.execute(select(table)).all()
        token = promoted(context, permit=permit)
        for role in (replace(_FIRST, critical=False), replace(_FIRST, field_name="other")):
            with pytest.raises(PayloadAdmissionError):
                RunPayloadStore.resume(
                    ledger_db,
                    binding=context.store.binding,
                    token=token,
                    prepared_permit=permit,
                    policy=context.store.policy,
                    expected=replace(context.admission, inputs=(role,)),
                )
        assert promoted(context, permit=permit) == token

    @pytest.mark.parametrize("cancelled", [True, False])
    def test_failure_after_seat_aborts_everything(self, ledger_db: LandscapeDB, tmp_path: Path, cancelled: bool) -> None:
        context = staged(ledger_db, tmp_path, permit=_PERMIT)
        context.store.store(_BODY)

        def stop(connection: Connection, cursor: object, statement: str, params: object, context: ExecutionContext, many: bool) -> None:
            op = context.invoked_statement
            if isinstance(op, Insert) and op.table is seats:
                raise LookupError("rollback testing")

        event.listen(ledger_db.engine, "after_cursor_execute", stop)
        try:
            with pytest.raises(LookupError, match="rollback testing"):
                if cancelled:
                    cancel_permit(ledger_db, tmp_path / "payload", _PERMIT)
                else:
                    promoted(context, permit=_PERMIT)
        finally:
            event.remove(ledger_db.engine, "after_cursor_execute", stop)
        with ledger_db.read_only_connection() as conn:
            for table in (runs, permits, seats, workers, events, uses):
                assert not conn.execute(select(table)).all()

    def test_header_retry_after_unconfirmed_commit(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path, permit=_PERMIT)
        digest = context.store.store(_BODY)

        def lost() -> None:
            raise OSError("reply lost")

        with at_owner_commit(ledger_db, lost, after=True), pytest.raises(PayloadCommitUnknown):
            promoted(context, permit=_PERMIT)
        token = leader_token_for(ledger_db, _RUN)
        assert promoted(context, permit=_PERMIT) == token
        assert owner_uses(ledger_db, "RUN", _RUN) == {
            (context.store.binding.namespace, "RUN", _RUN, p, "", digest) for p in ("CONTENT", "SUPPLIED")
        }
        with ledger_db.read_only_connection() as conn:
            assert conn.scalars(select(workers.c.worker_id)).all() == [token.worker_id]

    def test_final_deadline_follows_last_use(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        context.store.store(_BODY)
        writes = []

        def record(connection: Connection, cursor: object, statement: str, params: object, context: ExecutionContext, many: bool) -> None:
            op = context.invoked_statement
            if (isinstance(op, Insert) and op.table is uses) or (isinstance(op, Update) and op.table in (seats, workers)):
                writes.append(op.table.name)

        event.listen(ledger_db.engine, "after_cursor_execute", record)
        try:
            promoted(context)
        finally:
            event.remove(ledger_db.engine, "after_cursor_execute", record)
        assert writes[-3:] == [uses.name, seats.name, workers.name]


class TestRunPayloadLifecycleSQLite(LifecycleCases):
    """SQLite lifecycle checks."""
