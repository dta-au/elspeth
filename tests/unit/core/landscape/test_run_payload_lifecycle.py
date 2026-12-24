"""Run lifecycle authority, sticky retirement and atomic header admission."""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Connection, Insert, Update, event, select
from sqlalchemy.engine.interfaces import ExecutionContext

from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts import RunStatus
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_admission import AuditOnlyAdmission, ClaimRequest, PayloadAdmissionError, RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadLedgerError, PayloadRunMode
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape import run_lifecycle_repository as lifecycle
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadHolderState
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import run_coordination_events_table as events
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.admission import matches_admission_on, resolve_run_authority_on
from elspeth.core.payload_ledger.attempts import claim_on
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.core.payload_ledger.publication import PublicationReceipt
from tests.fixtures.landscape import leader_token_for, make_factory
from tests.unit.core.payload_ledger.test_admission import _reserve, _seal
from tests.unit.core.payload_ledger.test_retirement import _writer


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


@dataclass(frozen=True, slots=True)
class _Active:
    db: LandscapeDB
    repo: lifecycle.RunLifecycleRepository
    token: CoordinationToken

    def mark(self, grade: Grade | None, *, stamp: bool = False) -> datetime:
        # Exercise the finalization backstop with a valid seat and an otherwise
        # writable RUN header, even if a normal terminal path would refuse first.
        with self.db.write_connection() as conn:
            mark = read_landscape_decision_time(conn)
            updated = conn.execute(
                runs.update()
                .where(runs.c.run_id == self.token.run_id)
                .values(payloads_purged_at=mark, reproducibility_grade=grade, completed_at=mark - timedelta(hours=1) if stamp else None)
            )
            assert updated.rowcount == 1
        return mark

    def image(self) -> tuple[object, ...]:
        with self.db.read_only_connection() as conn:
            return tuple(
                conn.execute(
                    select(runs.c.status, runs.c.payloads_purged_at, runs.c.reproducibility_grade, runs.c.completed_at).where(
                        runs.c.run_id == self.token.run_id
                    )
                ).one()
            )


class LifecycleCases:
    @pytest.fixture
    def active(self, ledger_db: LandscapeDB, tmp_path: Path) -> _Active:
        writer = _writer(ledger_db, tmp_path)
        assert writer.authority.token is not None
        return _Active(ledger_db, make_factory(ledger_db).run_lifecycle, writer.authority.token)

    @pytest.mark.parametrize("status", [RunStatus.RUNNING, RunStatus.FAILED, RunStatus.INTERRUPTED])
    def test_no_direct_revival_or_marked_status_change(self, active: _Active, status: RunStatus) -> None:
        active.mark(Grade.ATTRIBUTABLE_ONLY, stamp=True)
        before = active.image()
        with pytest.raises(AuditIntegrityError, match=r"leadership|purged"):
            active.repo.update_run_status(status, coordination_token=active.token)
        assert active.image() == before

    @pytest.mark.parametrize("stored", [None, Grade.FULL_REPRODUCIBLE, Grade.REPLAY_REPRODUCIBLE, Grade.ATTRIBUTABLE_ONLY])
    def test_marked_finalize_updates_cannot_raise_grade(self, active: _Active, stored: Grade | None) -> None:
        active.mark(stored, stamp=True)
        _, mark, _, completion = active.image()
        assert active.repo.compute_reproducibility_grade(active.token.run_id) is Grade.FULL_REPRODUCIBLE
        run = active.repo.finalize_run(RunStatus.COMPLETED, coordination_token=active.token)
        assert run.reproducibility_grade is stored
        assert active.image() == (RunStatus.COMPLETED, mark, stored, completion)

    @pytest.mark.parametrize(
        ("stored", "requested", "expected"),
        [
            (None, Grade.REPLAY_REPRODUCIBLE, None),
            (Grade.REPLAY_REPRODUCIBLE, Grade.FULL_REPRODUCIBLE, Grade.REPLAY_REPRODUCIBLE),
            (Grade.ATTRIBUTABLE_ONLY, Grade.REPLAY_REPRODUCIBLE, Grade.ATTRIBUTABLE_ONLY),
            (Grade.REPLAY_REPRODUCIBLE, None, Grade.REPLAY_REPRODUCIBLE),
            (Grade.REPLAY_REPRODUCIBLE, Grade.ATTRIBUTABLE_ONLY, Grade.ATTRIBUTABLE_ONLY),
            (Grade.FULL_REPRODUCIBLE, Grade.REPLAY_REPRODUCIBLE, Grade.REPLAY_REPRODUCIBLE),
        ],
    )
    def test_marked_complete_preserves_the_grade_ceiling(
        self, active: _Active, stored: Grade | None, requested: Grade | None, expected: Grade | None
    ) -> None:
        active.mark(stored)
        _, mark, _, _ = active.image()
        run = active.repo.complete_run(RunStatus.FAILED, reproducibility_grade=requested, coordination_token=active.token)
        assert run.reproducibility_grade is expected
        state = active.image()
        assert state[:3] == (RunStatus.FAILED, mark, expected)
        assert state[3] is not None

    @pytest.mark.parametrize("stored", [None, Grade.REPLAY_REPRODUCIBLE, Grade.ATTRIBUTABLE_ONLY])
    def test_independent_update_refuses_a_faulty_grade_computation(
        self, active: _Active, stored: Grade | None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        active.mark(stored)
        before = active.image()
        observed: list[tuple[Grade | None, Grade]] = []

        def promote(current: Grade | None, requested: Grade) -> Grade:
            observed.append((current, requested))
            return requested

        monkeypatch.setattr(lifecycle, "_clamp_marked_grade", promote)
        with pytest.raises(AuditIntegrityError, match="grade"):
            active.repo.finalize_run(RunStatus.COMPLETED, coordination_token=active.token)
        assert observed == [(stored, Grade.FULL_REPRODUCIBLE)]
        assert active.image() == before
        with active.db.read_only_connection() as conn:
            assert conn.scalar(select(events.c.run_id).where(events.c.event_type == "finalize")) is None

    def test_unmarked_finalize_assigns_the_computed_grade(self, active: _Active) -> None:
        run = active.repo.finalize_run(RunStatus.COMPLETED, coordination_token=active.token)
        assert run.reproducibility_grade is Grade.FULL_REPRODUCIBLE
        assert run.completed_at is not None

    def test_audit_only_header_has_zero_obligations_and_cannot_acquire_payload_authority(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        repo = make_factory(ledger_db).run_lifecycle
        run = repo.begin_run({}, "v1", run_id="observer")
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(runs.c.payload_mode, runs.c.payload_generation, runs.c.payload_admission_hash)).one() == (
                PayloadRunMode.AUDIT_ONLY,
                None,
                None,
            )
            assert conn.scalar(select(holders.c.holder_id)) is None
            assert conn.scalar(select(publications.c.publication_id)) is None
        token = leader_token_for(ledger_db, run.run_id)
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with (
            fenced_leader_transaction(ledger_db.engine, token=token, window_seconds=80, verb="resolve") as conn,
            pytest.raises(PayloadLedgerError),
        ):
            resolve_run_authority_on(conn, binding, token=token)
        with pytest.raises(PayloadLedgerError):
            _reserve(ledger_db, tmp_path, run_id=run.run_id)
        with pytest.raises(AuditIntegrityError):
            repo.begin_run(
                {},
                "v1",
                run_id="with-permit",
                payload_admission=AuditOnlyAdmission(),
                run_start_permit=RunStartPermitBinding("with-permit", "permit", 1, "e" * 64),
            )
        with pytest.raises(AuditIntegrityError):
            repo.begin_run(
                {},
                "v1",
                run_id="with-fields",
                payload_admission=AuditOnlyAdmission(),
                payload_associations=(PayloadAssociation("envelope", "a" * 64, True),),
            )
        with ledger_db.read_only_connection() as conn:
            assert conn.scalars(select(runs.c.run_id)).all() == [run.run_id]

    @pytest.mark.parametrize("staged_with_permit", [True, False])
    def test_first_header_refuses_adding_or_removing_the_staging_permit(
        self, ledger_db: LandscapeDB, tmp_path: Path, staged_with_permit: bool
    ) -> None:
        permit = RunStartPermitBinding("run", "permit", 1, "c" * 64)
        stage = _reserve(ledger_db, tmp_path, run_id="run", permit=permit if staged_with_permit else None)
        repo = make_factory(ledger_db).run_lifecycle
        with pytest.raises(PayloadAdmissionError, match="exact RUN and cancellation permit"):
            repo.begin_run({}, "v1", run_id="run", run_start_permit=None if staged_with_permit else permit, payload_admission=stage)
        with ledger_db.read_only_connection() as conn:
            for table in (runs, permits, seats, workers, events):
                assert conn.scalar(select(table.c.run_id)) is None
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.STAGING

    @pytest.mark.parametrize("permitted", [True, False])
    def test_exact_header_retry_proves_staged_association_and_does_not_remint(
        self, ledger_db: LandscapeDB, tmp_path: Path, permitted: bool
    ) -> None:
        repo = make_factory(ledger_db).run_lifecycle
        permit = RunStartPermitBinding("run", "permit", 1, "c" * 64) if permitted else None
        stage = _reserve(ledger_db, tmp_path, run_id="run", permit=permit)
        seal = _seal(ledger_db, stage, "1", "2")
        admission = replace(stage, sealed=(seal,))
        fields = (PayloadAssociation("first", "1" * 64, True), PayloadAssociation("second", "2" * 64, False))

        def begin(associations: tuple[PayloadAssociation, ...], request: RunPayloadAdmission = admission) -> None:
            repo.begin_run(
                {"config": "value"},
                "v1",
                run_id="run",
                run_start_permit=permit,
                payload_admission=request,
                payload_associations=associations,
            )

        begin(fields)
        with ledger_db.read_only_connection() as conn:
            assert matches_admission_on(conn, run_id="run", admission=admission, permit=permit)
            assert conn.execute(select(runs.c.payload_mode, runs.c.payload_generation, runs.c.payload_admission_hash)).one() == (
                PayloadRunMode.RUNNABLE,
                stage.staging.holder.generation,
                admission.fingerprint(permit),
            )
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.ACTIVE
            assert conn.execute(select(publications.c.owner_table, publications.c.owner_key)).one() == ("runs", "run")
            assert set(conn.execute(select(obligations.c.sha256, obligations.c.critical))) == {("1" * 64, True), ("2" * 64, False)}
            before = conn.execute(select(seats)).one()
        begin(tuple(reversed(fields)))
        with pytest.raises(AuditIntegrityError):
            begin((replace(fields[0], critical=False), fields[1]))
        with pytest.raises(PayloadAdmissionError, match="mismatched RUN"):
            begin((), stage)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(seats)).one() == before
            assert len(conn.scalars(select(workers.c.worker_id)).all()) == 1
            assert len(conn.scalars(select(publications.c.publication_id)).all()) == 1

    @pytest.mark.parametrize("cancelled", [False, True])
    def test_failure_after_header_permit_and_seat_has_no_partial_outcome(
        self, ledger_db: LandscapeDB, tmp_path: Path, cancelled: bool
    ) -> None:
        repo = make_factory(ledger_db).run_lifecycle
        permit = RunStartPermitBinding("run", "permit", 1, "e" * 64)
        stage = _reserve(ledger_db, tmp_path, run_id="run", permit=permit)
        seal = _seal(ledger_db, stage, "1")
        target = seats if cancelled else publications

        def stop(connection: Connection, cursor: object, statement: str, params: object, context: ExecutionContext, many: bool) -> None:
            operation = context.invoked_statement
            if isinstance(operation, Insert) and operation.table is target:
                raise LookupError("rollback testing")

        event.listen(ledger_db.engine, "after_cursor_execute", stop)
        try:
            with pytest.raises(LookupError, match="rollback testing"):
                if cancelled:
                    request = replace(stage, mode=PayloadRunMode.CANCELLED, cancellation_id="stop")
                    repo.materialize_cancelled_permit(
                        permit, {}, "v1", openrouter_catalog_sha256="a" * 64, openrouter_catalog_source="bundled", payload_admission=request
                    )
                else:
                    repo.begin_run(
                        {},
                        "v1",
                        run_id="run",
                        run_start_permit=permit,
                        payload_admission=replace(stage, sealed=(seal,)),
                        payload_associations=(PayloadAssociation("envelope", "1" * 64, True),),
                    )
        finally:
            event.remove(ledger_db.engine, "after_cursor_execute", stop)
        with ledger_db.read_only_connection() as conn:
            for table in (runs, permits, seats, workers, events):
                assert conn.scalar(select(table.c.run_id)) is None
            assert conn.scalar(select(publications.c.publication_id)) is None
            assert conn.scalar(select(holders.c.state)) == PayloadHolderState.STAGING
            assert conn.scalar(select(attempts.c.state)) == PayloadAttemptState.SEALED

    def test_cancellation_is_terminal_with_vacant_seat_and_exact_disposition(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        repo = make_factory(ledger_db).run_lifecycle
        permit = RunStartPermitBinding("run", "permit", 1, "e" * 64)
        stage = _reserve(ledger_db, tmp_path, run_id="run", permit=permit)
        _seal(ledger_db, stage, "1")
        with ledger_db.write_connection() as conn:
            claim_on(conn, stage.binding, stage.staging, attempt_id=uuid4().hex, members=(ClaimRequest("2" * 64, True),))

        def cancel(disposition: str) -> None:
            admission = replace(stage, mode=PayloadRunMode.CANCELLED, cancellation_id=disposition)
            run = repo.materialize_cancelled_permit(
                permit, {}, "v1", openrouter_catalog_sha256="a" * 64, openrouter_catalog_source="bundled", payload_admission=admission
            )
            assert run.completed_at is not None and run.status == RunStatus.INTERRUPTED

        cancel("stop")
        original = repo.get_run("run")
        cancel("stop")
        with pytest.raises(AuditIntegrityError, match="generation"):
            cancel("other")
        assert original == repo.get_run("run")
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(seats.c.leader_worker_id, seats.c.leader_epoch, seats.c.leader_heartbeat_expires_at)).one() == (
                None,
                1,
                None,
            )
            assert conn.scalar(select(workers.c.worker_id)) is None
            assert conn.scalar(select(publications.c.publication_id)) is None
            assert conn.scalar(select(runs.c.payload_mode)) == PayloadRunMode.CANCELLED
            assert conn.scalar(select(permits.c.state)) == "prepared"
            assert conn.execute(select(holders.c.state, holders.c.retirement_id)).one() == (PayloadHolderState.RETIRED, "stop")
            assert set(conn.scalars(select(attempts.c.state))) == {PayloadAttemptState.RETIRED, PayloadAttemptState.INVALIDATED}

    def test_header_retry_after_unconfirmed_publication_and_then_purge(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_factory(ledger_db).run_lifecycle
        permit = RunStartPermitBinding("run", "permit", 1, "c" * 64)
        stage = _reserve(ledger_db, tmp_path, run_id="run", permit=permit)
        admission = replace(stage, sealed=(_seal(ledger_db, stage, "1"),))
        fields = (PayloadAssociation("envelope", "1" * 64, True),)
        acknowledgements: list[str] = []

        def unavailable(conn: Connection, receipt: PublicationReceipt) -> bool:
            assert conn.scalar(select(publications.c.publication_id)) == receipt.publication_id
            acknowledgements.append(receipt.publication_id)
            return False

        def begin() -> None:
            repo.begin_run({}, "v1", run_id="run", run_start_permit=permit, payload_admission=admission, payload_associations=fields)

        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "matches_publication_on", unavailable)
            with pytest.raises(PayloadCommitUnknown, match="not confirmed"):
                begin()
        assert len(acknowledgements) == 1
        token = leader_token_for(ledger_db, "run")
        begin()
        active = _Active(ledger_db, repo, token)
        active.mark(Grade.ATTRIBUTABLE_ONLY, stamp=True)
        before = active.image()
        with pytest.raises(AuditIntegrityError, match="purged"):
            begin()
        assert active.image() == before
        assert leader_token_for(ledger_db, "run") == token
        with ledger_db.read_only_connection() as conn:
            assert conn.scalars(select(publications.c.publication_id)).all() == acknowledgements
            assert conn.scalars(select(workers.c.worker_id)).all() == [token.worker_id]

    def test_final_leader_deadline_follows_staging_promotion(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        repo = make_factory(ledger_db).run_lifecycle
        stage = _reserve(ledger_db, tmp_path, run_id="run")
        updates: list[tuple[str, object]] = []

        def record(connection: Connection, cursor: object, statement: str, params: object, context: ExecutionContext, many: bool) -> None:
            operation = context.invoked_statement
            if isinstance(operation, Update) and (operation.table is holders or operation.table is workers or operation.table is seats):
                changed = context.compiled_parameters[0]
                updates.append((operation.table.name, changed["state"] if "state" in changed else None))

        event.listen(ledger_db.engine, "after_cursor_execute", record)
        try:
            repo.begin_run({}, "v1", run_id="run", payload_admission=stage)
        finally:
            event.remove(ledger_db.engine, "after_cursor_execute", record)
        # The start may renew the hold of its reservation first, when the clock has moved past its old end.
        assert updates[-3:] == [(holders.name, PayloadHolderState.ACTIVE), (seats.name, None), (workers.name, None)]
        assert set(updates[:-3]) <= {(holders.name, None)}


class TestRunPayloadLifecycleSQLite(LifecycleCases):
    """SQLite lifecycle checks."""
