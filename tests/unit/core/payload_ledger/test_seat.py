"""Run leadership, export leases and payload generation transitions."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import Connection, event, select
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipLost, mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError
from elspeth.contracts.payload_admission import ClaimRequest, PendingAttempt, RunPayloadAdmission, VerifiedMember
from elspeth.contracts.payload_identity import PayloadAuthorityError, PayloadLedgerError, PayloadRunMode
from elspeth.core.checkpoint.recovery import NonResumableRunError, check_run_status_resumable
from elspeth.core.landscape import run_coordination_repository as coordination
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import (
    RunCoordinationRepository,
    SeatReleaseOutcome,
    fenced_leader_transaction,
)
from elspeth.core.landscape.schema import (
    PayloadAttemptState,
    payload_acquisitions_table,
    payload_attempts_table,
    payload_claims_table,
    payload_digests_table,
    run_coordination_events_table,
    run_coordination_table,
    run_workers_table,
    runs_table,
)
from elspeth.core.payload_ledger import arbitration, durability
from elspeth.core.payload_ledger.admission import admit_run_on, resolve_run_authority_on
from elspeth.core.payload_ledger.arbitration import ArbitrationScope, PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.attempts import claim_on, reap_on, require_seal_on, seal_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from tests.fixtures.landscape import expire_leader_seat, expire_worker, insert_crashed_leader_seat, leader_token_for, reseat_crashed_leader
from tests.unit.core.payload_ledger.test_admission import _PERMIT, _RUN, _header, _reserve, _seat
from tests.unit.core.payload_ledger.test_arbitration import purge, writer

_WINDOW = 80


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _admit(db: LandscapeDB, path: Path) -> tuple[RunPayloadAdmission, CoordinationToken]:
    request = _reserve(db, path)
    with db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=request, permit=None) as created:
        _header(conn, created, permit=None)
        leader = _seat(conn, RunCoordinationRepository(db.engine))
    return request, leader


def _terminal(db: LandscapeDB, leader: CoordinationToken, *, marked: bool) -> None:
    with db.write_connection() as conn:
        now = read_landscape_decision_time(conn)
        conn.execute(
            runs_table.update()
            .where(runs_table.c.run_id == _RUN)
            .values(status=RunStatus.FAILED, completed_at=now, payloads_purged_at=now if marked else None)
        )
    assert RunCoordinationRepository(db.engine).release_seat(token=leader) is SeatReleaseOutcome.RELEASED


def _image(db: LandscapeDB) -> list[list[tuple[object, ...]]]:
    with db.read_only_connection() as conn:
        return [
            [tuple(row) for row in conn.execute(select(table).order_by(*table.primary_key.columns))]
            for table in (
                runs_table,
                run_coordination_table,
                run_workers_table,
                run_coordination_events_table,
                payload_attempts_table,
                payload_acquisitions_table,
                payload_claims_table,
                payload_digests_table,
            )
        ]


def _export(repo: RunCoordinationRepository) -> CoordinationToken:
    return repo.acquire_export_leadership(run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=_WINDOW)


def _pending(db: LandscapeDB, request: RunPayloadAdmission, leader: CoordinationToken, key: str) -> PendingAttempt:
    with db.write_connection() as conn:
        active = resolve_run_authority_on(conn, request.binding, token=leader)
        return claim_on(conn, request.binding, active, attempt_id=uuid4().hex, members=(ClaimRequest(key * 64, True),))


@contextmanager
def _held_seat(db: LandscapeDB) -> Iterator[None]:
    locked, done = Event(), Event()

    def hold() -> None:
        with db.write_connection() as conn:
            conn.execute(select(run_coordination_table.c.run_id).where(run_coordination_table.c.run_id == _RUN).with_for_update()).one()
            locked.set()
            assert done.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold)
        try:
            assert locked.wait(5)
            yield
        finally:
            done.set()
            holder.result(timeout=5)


class SeatCases:
    def test_scoped_reconciliation_requires_matching_active_exclusive_scope(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        request, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader, marked=False)
        before = _image(ledger_db)
        repo = RunCoordinationRepository(ledger_db.engine)
        binding = request.binding

        def acquire(scope: ArbitrationScope) -> CoordinationToken:
            return repo.acquire_reconciliation_leadership(
                run_id=_RUN,
                worker_id=mint_worker_id(_RUN),
                window_seconds=_WINDOW,
                expected_status=RunStatus.FAILED,
                payload_binding=binding,
                arbitration=scope,
            )

        with writer(ledger_db, binding) as shared, pytest.raises(PayloadLedgerError):
            acquire(shared)
        with purge(ledger_db, binding) as scope, pytest.raises(PayloadLedgerError):
            repo.acquire_reconciliation_leadership(
                run_id=_RUN,
                worker_id=mint_worker_id(_RUN),
                window_seconds=_WINDOW,
                expected_status=RunStatus.FAILED,
                payload_binding=replace(binding, root_id="f" * 32),
                arbitration=scope,
            )
        with pytest.raises(PayloadLedgerError):
            acquire(scope)
        assert _image(ledger_db) == before
        with purge(ledger_db, binding) as current:
            token = acquire(current)
            with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'other.db'}") as other, pytest.raises(PayloadBindingError):
                RunCoordinationRepository(other.engine).release_seat(token=token, arbitration=current)
            with monkeypatch.context() as clock:
                clock.setattr(arbitration, "monotonic", lambda: current.deadline + 1)
                with pytest.raises(PayloadDeadlineError):
                    repo.release_seat(token=token, arbitration=current)
        with pytest.raises(PayloadLedgerError):
            repo.release_seat(token=token, arbitration=current)
        with purge(ledger_db, binding) as fresh:
            assert repo.release_seat(token=token, arbitration=fresh) is SeatReleaseOutcome.RELEASED
            assert repo.release_seat(token=token, arbitration=fresh) is SeatReleaseOutcome.FENCE_REFUSED

    def test_scoped_reconciliation_bounds_seat_waits(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader, marked=False)
        repo = RunCoordinationRepository(ledger_db.engine)
        with purge(ledger_db, request.binding) as scope:

            def acquire() -> CoordinationToken:
                return repo.acquire_reconciliation_leadership(
                    run_id=_RUN,
                    worker_id=mint_worker_id(_RUN),
                    window_seconds=_WINDOW,
                    expected_status=RunStatus.FAILED,
                    payload_binding=request.binding,
                    arbitration=scope,
                )

            with _held_seat(ledger_db), pytest.raises(PayloadContentionError):
                acquire()
            token = acquire()
            with _held_seat(ledger_db), pytest.raises(PayloadContentionError):
                repo.release_seat(token=token, arbitration=scope)
            assert repo.release_seat(token=token, arbitration=scope) is SeatReleaseOutcome.RELEASED

    def test_crashed_seat_fixtures_leave_an_active_leader_with_paired_expiry(self, ledger_db: LandscapeDB) -> None:
        repo = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn:
            _header(conn, None, permit=None)
            insert_crashed_leader_seat(conn, run_id=_RUN)
        previous = None
        for cycle in range(2):
            if cycle:
                reseat_crashed_leader(ledger_db, _RUN)
            token = leader_token_for(ledger_db, _RUN)
            assert token.worker_id != previous
            with ledger_db.read_only_connection() as conn:
                member = conn.execute(select(run_workers_table).where(run_workers_table.c.status == "active")).one()
                seat = conn.execute(select(run_coordination_table)).one()
                assert member.worker_id == seat.leader_worker_id == token.worker_id
                assert member.role == "leader" and member.run_id == _RUN and member.entry_point == "run"
                assert seat.leader_heartbeat_expires_at == member.heartbeat_expires_at
                assert member.registered_at < member.heartbeat_expires_at
            assert repo.live_leader(run_id=_RUN) is None
            assert repo.release_seat(token=token) is SeatReleaseOutcome.RELEASED
            previous = token.worker_id

    def test_reserved_connection_is_idle_and_transactions_are_distinct(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.engine.connect() as reserved:
            checked_out: list[bool] = []

            def observe(dbapi: object, record: object, proxy: object) -> None:
                checked_out.append(True)

            def confirm(conn: Connection) -> bool:
                assert conn is reserved
                assert conn.in_transaction() and conn.get_transaction() is not writer
                return conn.scalar(select(runs_table.c.run_id)) is None

            event.listen(ledger_db.engine, "checkout", observe)
            try:
                for _ in range(2):
                    with durability.durable_engine_transaction(ledger_db.engine, reserved=reserved, confirm=confirm) as conn:
                        assert conn is reserved and conn.in_transaction()
                        writer = conn.get_transaction()
                    assert not reserved.in_transaction()
            finally:
                event.remove(ledger_db.engine, "checkout", observe)
            assert not checked_out
            with (
                reserved.begin(),
                pytest.raises(durability.PayloadDurabilityError),
                durability.durable_engine_transaction(ledger_db.engine, reserved=reserved, confirm=confirm),
            ):
                pytest.fail("borrowed active writer")
            with (
                LandscapeDB.in_memory() as other,
                pytest.raises(durability.PayloadDurabilityError),
                durability.durable_engine_transaction(other.engine, reserved=reserved, confirm=confirm),
            ):
                pytest.fail("borrowed handle of another engine")

    def test_reserved_confirmation_requires_real_read_and_enforces_read_only(self, ledger_db: LandscapeDB) -> None:
        def forbidden(conn: Connection) -> bool:
            conn.execute(runs_table.update().values(status=RunStatus.RUNNING))
            return True

        with ledger_db.engine.connect() as reserved:
            with (
                pytest.raises(durability.PayloadCommitUnknown),
                durability.durable_engine_transaction(ledger_db.engine, reserved=reserved, confirm=lambda conn: True),
            ):
                pass
            assert not reserved.in_transaction()
            with (
                pytest.raises(durability.PayloadCommitUnknown) as error,
                durability.durable_engine_transaction(ledger_db.engine, reserved=reserved, confirm=forbidden),
            ):
                pass
            assert isinstance(error.value.__cause__, DBAPIError)
            assert not reserved.in_transaction()
            with reserved.begin():
                assert reserved.execute(runs_table.update().values(status=RunStatus.RUNNING)).rowcount == 0

    def test_reserved_rejects_driver_transaction_without_rolling_it_back(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.engine.connect() as reserved:
            driver = reserved.connection.driver_connection
            assert driver is not None
            cursor = driver.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE" if reserved.dialect.name == "sqlite" else "SELECT 1")
                assert not reserved.in_transaction()
                with (
                    pytest.raises(durability.PayloadDurabilityError),
                    durability.durable_engine_transaction(ledger_db.engine, reserved=reserved, confirm=lambda conn: True),
                ):
                    pytest.fail("borrowed a physically active transaction")
                assert driver.in_transaction if reserved.dialect.name == "sqlite" else driver.info.transaction_status
            finally:
                cursor.close()
                driver.rollback()

    def test_reserved_rejects_missing_physical_handle(self, ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
        with ledger_db.engine.connect() as reserved:
            with monkeypatch.context() as patch:
                patch.setattr(type(reserved.connection), "driver_connection", property(lambda _: None))
                with (
                    pytest.raises(durability.PayloadDurabilityError, match="No physical connection"),
                    durability.durable_engine_transaction(ledger_db.engine, reserved=reserved, confirm=lambda conn: True),
                ):
                    pytest.fail("missing driver reached write")
                with pytest.raises(durability.PayloadDurabilityError, match="No physical connection"):
                    durability._require_local(reserved)
            assert not reserved.in_transaction()

    def test_reserved_rejects_a_preexisting_guard_without_overwriting_it(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.engine.connect() as reserved:
            stale = object()
            reserved.execution_options(**{durability._OPTION: stale})
            with (
                pytest.raises(durability.PayloadDurabilityError),
                durability.durable_engine_transaction(ledger_db.engine, reserved=reserved, confirm=lambda conn: True),
            ):
                pytest.fail("unexpected guard accepted")
            assert reserved.get_execution_options()[durability._OPTION] is stale

    @pytest.mark.parametrize("committed", [True, False])
    def test_reserved_lost_reply_uses_exact_readback_and_leaves_no_open_transaction(
        self, ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch, committed: bool
    ) -> None:
        original = ledger_db.engine.dialect.do_commit
        lost = False

        def lose_once(raw: DBAPIConnection) -> None:
            nonlocal lost
            if not lost:
                lost = True
                if committed:
                    original(raw)
                raise DBAPIError(None, None, ConnectionResetError(), connection_invalidated=True)
            original(raw)

        def confirm(conn: Connection) -> bool:
            return conn.scalar(select(runs_table.c.run_id)) == _RUN

        with ledger_db.engine.connect() as reserved:
            monkeypatch.setattr(ledger_db.engine.dialect, "do_commit", lose_once)
            if committed:
                with durability.durable_engine_transaction(ledger_db.engine, reserved=reserved, confirm=confirm) as conn:
                    _header(conn, None, permit=None)
            else:
                with (
                    pytest.raises(durability.PayloadCommitUnknown),
                    durability.durable_engine_transaction(ledger_db.engine, reserved=reserved, confirm=confirm) as conn,
                ):
                    _header(conn, None, permit=None)
            assert lost and not reserved.in_transaction()
            with reserved.begin():
                assert confirm(reserved) is committed

    @pytest.mark.parametrize("marked", [False, True])
    def test_failed_run_preflight_observes_the_purge_mark(self, ledger_db: LandscapeDB, tmp_path: Path, marked: bool) -> None:
        _, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader, marked=marked)
        before = _image(ledger_db)
        status, check = check_run_status_resumable(ledger_db, _RUN)
        assert status is RunStatus.FAILED
        assert check.can_resume is not marked
        assert check.cause is (ResumeRefusalCause.PAYLOADS_PURGED if marked else None)
        assert _image(ledger_db) == before

    @pytest.mark.parametrize("entry", ["resume", "prepared-restart", "export"])
    def test_marked_refusal_precedes_mutation_and_reconciliation_remains_available(
        self, ledger_db: LandscapeDB, tmp_path: Path, entry: str
    ) -> None:
        _, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader, marked=True)
        before = _image(ledger_db)
        repo = RunCoordinationRepository(ledger_db.engine)
        mutations: list[str] = []

        def observe(conn: Connection, cursor: object, statement: str, params: object, context: object, many: bool) -> None:
            if statement.startswith(("UPDATE ", "INSERT ", "DELETE ")):
                mutations.append(statement)

        event.listen(ledger_db.engine, "before_cursor_execute", observe)
        try:
            with pytest.raises(NonResumableRunError) as raised:
                if entry == "export":
                    _export(repo)
                else:
                    assert entry in ("resume", "prepared-restart")
                    repo.acquire_run_leadership(run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=_WINDOW, entry_point=entry)
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", observe)
        assert raised.value.cause is ResumeRefusalCause.PAYLOADS_PURGED
        assert not mutations
        assert _image(ledger_db) == before
        token = repo.acquire_reconciliation_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=_WINDOW, expected_status=RunStatus.FAILED
        )
        assert repo.release_seat(token=token) is SeatReleaseOutcome.RELEASED
        assert _image(ledger_db)[0] == before[0]

    @pytest.mark.parametrize("export", [False, True])
    def test_guarded_run_update_rolls_back_seat_when_a_mark_crosses_the_precheck(
        self, ledger_db: LandscapeDB, tmp_path: Path, export: bool
    ) -> None:
        _, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader, marked=False)
        before = _image(ledger_db)
        repo = RunCoordinationRepository(ledger_db.engine)
        crosses: list[bool] = []

        def cross(conn: Connection, cursor: object, statement: str, params: object, context: object, many: bool) -> None:
            if not crosses and statement.startswith("UPDATE run_coordination SET" if export else "UPDATE runs SET"):
                crosses.append(True)
                conn.execute(
                    runs_table.update().where(runs_table.c.run_id == _RUN).values(payloads_purged_at=read_landscape_decision_time(conn))
                )

        event.listen(ledger_db.engine, "before_cursor_execute", cross)
        try:
            with pytest.raises(NonResumableRunError) as raised:
                if export:
                    _export(repo)
                else:
                    repo.acquire_run_leadership(run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=_WINDOW, entry_point="resume")
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", cross)
        assert raised.value.cause is ResumeRefusalCause.PAYLOADS_PURGED
        assert crosses == [True]
        assert _image(ledger_db) == before

    def test_pending_survives_unopposed_expiry_but_a_real_takeover_invalidates_only_pending(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        request, leader = _admit(ledger_db, tmp_path)
        stale = _pending(ledger_db, request, leader, "a")
        verified = _pending(ledger_db, request, leader, "b")
        with ledger_db.write_connection() as conn:
            sealed = seal_on(
                conn, request.binding, verified, verified=(VerifiedMember.for_attempt(verified, verified.members[0], byte_receipt="b"),)
            )
        expire_leader_seat(ledger_db, _RUN)
        expire_worker(ledger_db.engine, leader.worker_id, seconds_ago=5)
        with fenced_leader_transaction(ledger_db.engine, token=leader, window_seconds=_WINDOW, verb="renew") as conn:
            assert (
                conn.scalar(select(payload_attempts_table.c.state).where(payload_attempts_table.c.attempt_id == stale.attempt_id))
                == PayloadAttemptState.PENDING
            )
        expire_leader_seat(ledger_db, _RUN)
        repo = RunCoordinationRepository(ledger_db.engine)
        before = _image(ledger_db)
        with pytest.raises(PayloadLedgerError):
            repo.acquire_run_leadership(run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=_WINDOW, entry_point="resume")
        assert _image(ledger_db) == before
        with pytest.raises(PayloadLedgerError):
            repo.acquire_run_leadership(
                run_id=_RUN,
                worker_id=mint_worker_id(_RUN),
                window_seconds=_WINDOW,
                entry_point="resume",
                payload_binding=replace(request.binding, root_id=uuid4().hex),
            )
        assert _image(ledger_db) == before
        successor = repo.acquire_run_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=_WINDOW, entry_point="resume", payload_binding=request.binding
        )
        assert successor.leader_epoch == leader.leader_epoch + 1
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadAuthorityError):
                seal_on(conn, request.binding, stale, verified=(VerifiedMember.for_attempt(stale, stale.members[0], byte_receipt="a"),))
            with pytest.raises(PayloadAuthorityError):
                require_seal_on(conn, request.binding, sealed)
            rows = {row.attempt_id: row for row in conn.execute(select(payload_attempts_table))}
            assert rows[stale.attempt_id].state == PayloadAttemptState.INVALIDATED
            assert rows[stale.attempt_id].invalidated_at is not None and rows[stale.attempt_id].disposition_id is not None
            assert rows[verified.attempt_id].state == PayloadAttemptState.SEALED
            for table in (payload_claims_table, payload_acquisitions_table):
                assert {row.attempt_id: row.protection_ended_by for row in conn.execute(select(table))} == {
                    stale.attempt_id: rows[stale.attempt_id].disposition_id,
                    verified.attempt_id: None,
                }
            assert {row.sha256: row.protection_hint for row in conn.execute(select(payload_digests_table))} == {"a" * 64: 0, "b" * 64: 1}
            reap_on(conn, request.binding, attempt_id=stale.attempt_id)
        assert _pending(ledger_db, request, successor, "a").attempt_id != stale.attempt_id

    def test_export_lapse_without_takeover_cannot_renew_or_register(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader, marked=False)
        repo = RunCoordinationRepository(ledger_db.engine)
        export = _export(repo)
        with ledger_db.engine.connect() as reserved:
            repo.renew_export_leadership(token=export, window_seconds=_WINDOW, reserved=reserved)
            assert not reserved.in_transaction()
        with pytest.raises(RunLeadershipLostError):
            repo.renew_export_leadership(token=replace(export, leader_epoch=export.leader_epoch + 1), window_seconds=_WINDOW)
        with pytest.raises(RunLeadershipLostError):
            repo.renew_export_leadership(token=replace(export, worker_id="other"), window_seconds=_WINDOW)
        before = _image(ledger_db)
        with fenced_leader_transaction(ledger_db.engine, token=export, window_seconds=2 * _WINDOW, verb="register"):
            pass
        assert _image(ledger_db) == before
        expire_leader_seat(ledger_db, _RUN)
        assert isinstance(repo.worker_heartbeat(member_token=export.membership, window_seconds=_WINDOW), WorkerMembershipLost)
        with (
            pytest.raises(RunLeadershipLostError),
            fenced_leader_transaction(ledger_db.engine, token=export, window_seconds=_WINDOW, verb="register"),
        ):
            pytest.fail("lapsed export admitted for registration")
        with pytest.raises(RunLeadershipLostError):
            repo.renew_export_leadership(token=export, window_seconds=_WINDOW)
        replacement = _export(repo)
        assert replacement.leader_epoch == export.leader_epoch + 1
        assert repo.release_seat(token=export) is SeatReleaseOutcome.FENCE_REFUSED
        assert repo.release_seat(token=replacement) is SeatReleaseOutcome.RELEASED

    @pytest.mark.parametrize("condition", ["expired-member", "later-member", "exact-expiry"])
    def test_export_renewal_requires_the_same_unexpired_deadline_on_both_records(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str
    ) -> None:
        _, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader, marked=False)
        repo = RunCoordinationRepository(ledger_db.engine)
        token = _export(repo)
        with ledger_db.write_connection() as conn:
            instant = read_landscape_decision_time(conn)
            seat_deadline = instant if condition == "exact-expiry" else instant + timedelta(seconds=_WINDOW)
            if condition == "expired-member":
                member_deadline = instant - timedelta(seconds=1)
            elif condition == "later-member":
                member_deadline = seat_deadline + timedelta(seconds=1)
            else:
                assert condition == "exact-expiry"
                member_deadline = seat_deadline
            conn.execute(
                run_coordination_table.update()
                .where(run_coordination_table.c.run_id == _RUN)
                .values(leader_heartbeat_expires_at=seat_deadline)
            )
            conn.execute(
                run_workers_table.update()
                .where(run_workers_table.c.worker_id == token.worker_id)
                .values(heartbeat_expires_at=member_deadline)
            )
        before = _image(ledger_db)
        observations: list[Connection] = []

        def sample(conn: Connection) -> datetime:
            observations.append(conn)
            return instant

        monkeypatch.setattr(coordination, "read_landscape_decision_time", sample)
        with ledger_db.engine.connect() as reserved:
            with pytest.raises(RunLeadershipLostError):
                repo.renew_export_leadership(token=token, window_seconds=_WINDOW, reserved=reserved)
            assert observations == [reserved]
        assert _image(ledger_db) == before
        with (
            pytest.raises(RunLeadershipLostError),
            fenced_leader_transaction(ledger_db.engine, token=token, window_seconds=_WINDOW, verb="register"),
        ):
            pytest.fail("registration started on an expired or inconsistent export pair")

    @pytest.mark.parametrize("damage", ["missing", "role", "purpose"])
    def test_export_cannot_become_an_ordinary_seat_without_its_active_leader(
        self, ledger_db: LandscapeDB, tmp_path: Path, damage: str
    ) -> None:
        _, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader, marked=False)
        repo = RunCoordinationRepository(ledger_db.engine)
        token = _export(repo)
        worker = run_workers_table.c.worker_id == token.worker_id
        with ledger_db.write_connection() as conn:
            if damage == "missing":
                conn.execute(run_workers_table.delete().where(worker))
            elif damage == "role":
                conn.execute(run_workers_table.update().where(worker).values(role="follower"))
            else:
                assert damage == "purpose"
                conn.execute(run_workers_table.update().where(worker).values(entry_point=None))
        before = _image(ledger_db)
        with (
            pytest.raises(AuditIntegrityError),
            fenced_leader_transaction(ledger_db.engine, token=token, window_seconds=_WINDOW, verb="register"),
        ):
            pytest.fail("damaged export membership authorized registration")
        assert _image(ledger_db) == before

    def test_expiry_during_registration_rolls_back_the_payload(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader, marked=False)
        repo = RunCoordinationRepository(ledger_db.engine)
        token = _export(repo)
        with (
            pytest.raises(RunLeadershipLostError),
            fenced_leader_transaction(ledger_db.engine, token=token, window_seconds=_WINDOW, verb="register") as conn,
        ):
            conn.execute(runs_table.update().where(runs_table.c.run_id == _RUN).values(export_status="completed"))
            conn.execute(
                run_coordination_table.update()
                .where(run_coordination_table.c.run_id == _RUN)
                .values(leader_heartbeat_expires_at=read_landscape_decision_time(conn) - timedelta(seconds=1))
            )
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(runs_table.c.export_status)) is None

    def test_cancelled_run_begins_vacant_without_minting_a_worker(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = replace(_reserve(ledger_db, tmp_path, permit=_PERMIT), mode=PayloadRunMode.CANCELLED, cancellation_id="cancel")
        repo = RunCoordinationRepository(ledger_db.engine)
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=request, permit=_PERMIT) as created:
            _header(conn, created)
            repo.register_cancelled_run_on(conn, run_id=_RUN)
        with ledger_db.read_only_connection() as conn:
            seat = conn.execute(select(run_coordination_table)).one()
            assert seat.leader_epoch == 1 and seat.leader_worker_id is None and seat.leader_heartbeat_expires_at is None
            assert conn.execute(select(run_workers_table)).all() == []
        with pytest.raises(NonResumableRunError):
            repo.acquire_run_leadership(run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=_WINDOW, entry_point="resume")


class TestSQLiteSeat(SeatCases):
    """Run against file-backed SQLite."""

    def test_incomplete_second_page_rolls_back_the_entire_export_takeover(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request, leader = _admit(ledger_db, tmp_path)
        with ledger_db.write_connection() as conn:
            active = resolve_run_authority_on(conn, request.binding, token=leader)
            for index in range(101):
                claim_on(conn, request.binding, active, attempt_id=f"{index:032x}", members=(ClaimRequest(f"{index:064x}", True),))
            conn.exec_driver_sql(
                "CREATE TRIGGER skip_last BEFORE UPDATE ON payload_acquisitions "
                "WHEN NEW.protection_ended_by IS NOT NULL AND NEW.attempt_id LIKE '%64' BEGIN SELECT RAISE(IGNORE); END"
            )
        _terminal(ledger_db, leader, marked=False)
        repo = RunCoordinationRepository(ledger_db.engine)
        before = _image(ledger_db)
        with pytest.raises(PayloadLedgerError):
            repo.acquire_export_leadership(
                run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=_WINDOW, payload_binding=request.binding
            )
        assert _image(ledger_db) == before
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql("DROP TRIGGER skip_last")
        token = repo.acquire_export_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=_WINDOW, payload_binding=request.binding
        )
        assert token.leader_epoch == leader.leader_epoch + 1
        with ledger_db.read_only_connection() as conn:
            attempts = conn.execute(select(payload_attempts_table)).all()
            assert len(attempts) == 101
            assert all(row.state == PayloadAttemptState.INVALIDATED for row in attempts)
            assert len({row.disposition_id for row in attempts}) == 1
            assert all(row.protection_hint == 0 for row in conn.execute(select(payload_digests_table)))
