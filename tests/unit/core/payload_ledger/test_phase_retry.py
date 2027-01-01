"""A short database stall must not end a payload acquisition.

Each phase of an acquisition is one transaction. A lock wait, time limit or
lost connection before its COMMIT repeats that phase alone, until the
operation budget ends. A failure at COMMIT is never repeated.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Any, cast, get_args
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, create_engine
from sqlalchemy.exc import DBAPIError, OperationalError

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.contracts.payload_identity import PayloadAuthorityError
from elspeth.contracts.payload_policy import OperationDeadline, RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.held_locks import LockWaitStopped, RunLockWaits
from elspeth.core.landscape.refused_sessions import report_refused_sessions
from elspeth.core.payload_ledger import arbitration, files
from elspeth.core.payload_ledger import store as module
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError, Phase
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.core.payload_ledger.uses import PayloadUse
from tests.fixtures.payload_files import _DATA, _KEY, ledger_store
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.helpers.payload_waits import Counts, first_call_fails, hold_database, record_counts, shipped_store
from tests.helpers.payload_writes import owner_uses

PHASES = frozenset({"start", "settle", "check", "confirmation"})
REASONS = frozenset({"lock", "deadlock", "serialization", "statement_timeout", "idle_timeout", "disconnect", "connect"})


def test_the_closed_sets_are_the_ones_the_code_declares() -> None:
    assert frozenset(get_args(arbitration.Phase.__value__)) == PHASES
    assert frozenset(get_args(arbitration._Reason.__value__)) == REASONS
    # Every step has its statement of what is known when its budget runs out.
    assert frozenset(arbitration._SAVED) == PHASES


def run_phase[T](db: LandscapeDB, deadline: float, phase: Phase, attempt: Callable[[], T]) -> T:
    """Run a phase whose transaction opens only when ``attempt`` returns. What it raises is met before anything is sent."""
    with arbitration.PhaseWaits(db, deadline, phase) as waits:
        while True:
            try:
                return attempt()
            except (PayloadDeadlineError, PayloadContentionError, DBAPIError) as exc:
                waits.absorb(exc)


def _store(db: LandscapeDB, tmp_path: Path) -> LedgerStore:
    return ledger_store(db, tmp_path / "payload")


def write_file(store: LedgerStore, content: bytes) -> PayloadUse:
    """Write the payload file. It is on the disk before the clock of the operation that records it starts."""
    digest = sha256(content).hexdigest()
    files.install(store.binding, digest, content, policy=store.policy.reopen_policy)
    return PayloadUse(store.binding.namespace, "RUN", store.authority.run_id, "CONTENT", "", digest)


def save(store: LedgerStore, fact: PayloadUse, *, deadline: float) -> None:
    """Supply an exact operation clock to the real fenced settlement."""
    with patch.object(RunPayloadPolicy, "deadline", return_value=deadline):
        store.register((fact,))


def register(store: LedgerStore, content: bytes, *, deadline: float) -> None:
    """Write the file and record it. A clock of two seconds or less needs ``write_file`` and ``save``: a slow disk can use it up."""
    save(store, write_file(store, content), deadline=deadline)


def registered(store: LedgerStore) -> set[tuple[str, str, str, str, str, str]]:
    return owner_uses(store.db, "RUN", store.authority.run_id)


def expected(store: LedgerStore) -> set[tuple[str, str, str, str, str, str]]:
    return {(store.binding.namespace, "RUN", store.authority.run_id, "CONTENT", "", _KEY)}


def read(store: LedgerStore) -> bytes:
    assert registered(store) == expected(store)
    return RunPayloadStore(store).retrieve(_KEY)


@pytest.fixture(name="counts")
def recorded_counts(monkeypatch: pytest.MonkeyPatch) -> Counts:
    return record_counts(monkeypatch)


def contend(conn: Connection) -> None:
    raise PayloadContentionError("injected lock wait")


def retryable_before_commit(db: LandscapeDB) -> OperationalError:
    """A database error that would be repeated, had it arrived before COMMIT."""
    cause: Exception
    if db.engine.dialect.name == "sqlite":
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        cause = busy
    else:
        cause = ConnectionResetError("reply lost")
    error = OperationalError("COMMIT", None, cause, connection_invalidated=True)
    assert arbitration.transient_reason(error, db.engine) is not None
    return error


class PhaseRetryCases:
    def test_start_retries_before_commit_without_duplicating_inputs(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        from elspeth.core.payload_ledger import admission
        from tests.fixtures.run_payload_admission import promoted, staged

        context = staged(ledger_db, tmp_path)
        assert context.store.store_as(_DATA, field_name="input", critical=True) == _KEY
        insert, attempts = first_call_fails(admission.write_uses_on, contend)
        with patch.object(admission, "write_uses_on", insert):
            token = arbitration.repeat_while_held(ledger_db, lambda: promoted(context), policy=context.store.policy)
        store = context.activate(token=token)
        assert len(attempts) == 2 and attempts[0] is not attempts[1]
        assert counts.waits.added == counts.retries.added == [{"phase": "start", "reason": "lock"}]
        assert counts.exhausted.added == []
        assert owner_uses(ledger_db, "RUN", store.run_id) == expected(store._ledger)
        assert store.retrieve(_KEY) == _DATA

    @pytest.mark.parametrize("phase", ["check", "settle"])
    def test_wait_before_commit_repeats_only_that_phase(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, phase: str) -> None:
        store = _store(ledger_db, tmp_path)
        writer = RunPayloadStore(store)
        from elspeth.core.payload_ledger import runtime

        write, writes = first_call_fails(module.write_uses_on, contend if phase == "settle" else lambda conn: None)
        check, checks = first_call_fails(runtime.registered_on, contend if phase == "check" else lambda conn: None)
        with (
            patch.object(module, "write_uses_on", write),
            patch.object(runtime, "registered_on", check),
            patch.object(files, "install", wraps=files.install) as install,
        ):
            assert writer.store(_DATA) == _KEY
        repeated, other = (writes, checks) if phase == "settle" else (checks, writes)
        assert len(repeated) == 2 and repeated[0] is not repeated[1]
        assert len(other) == 1
        install.assert_called_once()
        assert read(store) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": phase, "reason": "lock"}]
        assert not counts.exhausted.added

    def test_wait_in_a_confirmation_read_repeats_the_read_and_not_the_commit(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts
    ) -> None:
        store = _store(ledger_db, tmp_path)
        matches, reads = first_call_fails(module.recorded_on, contend)
        with (
            patch.object(module, "recorded_on", side_effect=matches),
            patch.object(module, "write_uses_on", wraps=module.write_uses_on) as claim,
        ):
            register(store, _DATA, deadline=monotonic() + 20)
        assert claim.call_count == 1
        assert len(reads) == 2 and reads[0] is not reads[1]
        assert registered(store) == expected(store)
        assert read(store) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": "confirmation", "reason": "lock"}]
        assert counts.exhausted.added == []

    @pytest.mark.parametrize("committed", [True, False], ids=["reply-lost", "commit-failed"])
    def test_failure_at_commit_is_decided_by_the_confirmation_read_and_never_repeated(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, monkeypatch: pytest.MonkeyPatch, committed: bool
    ) -> None:
        store = _store(ledger_db, tmp_path)
        commit = ledger_db.engine.dialect.do_commit
        claim = module.write_uses_on
        claims: list[Connection] = []
        failed: list[bool] = []

        def claimed(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            claims.append(conn)
            return claim(conn, *args, **kwargs)

        def fail_the_claim_commit(raw: Any) -> None:
            if len(claims) != 1 or failed:
                commit(raw)
                return
            failed.append(True)
            if committed:
                commit(raw)
            raise retryable_before_commit(ledger_db)

        monkeypatch.setattr(ledger_db.engine.dialect, "do_commit", fail_the_claim_commit)
        with patch.object(module, "write_uses_on", side_effect=claimed):
            if committed:
                register(store, _DATA, deadline=monotonic() + 20)
                assert read(store) == _DATA
            else:
                with pytest.raises(PayloadCommitUnknown):
                    register(store, _DATA, deadline=monotonic() + 20)
        assert failed == [True]
        assert len(claims) == 1
        assert registered(store) == (expected(store) if committed else set())
        assert counts.nothing()

    def test_unclassified_failure_is_not_repeated(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)

        def break_statement(conn: Connection) -> None:
            conn.exec_driver_sql("SELECT * FROM missing_table")

        claim, claims = first_call_fails(module.write_uses_on, break_statement)
        with patch.object(module, "write_uses_on", side_effect=claim), pytest.raises(DBAPIError) as failure:
            register(store, _DATA, deadline=monotonic() + 20)
        assert arbitration.transient_reason(failure.value, ledger_db.engine) is None
        assert len(claims) == 1
        assert registered(store) == set()
        assert counts.nothing()

    def test_lock_released_inside_the_budget_is_outlived(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        release = Event()
        with hold_database(ledger_db, release), ThreadPoolExecutor(max_workers=1) as pool:
            # Several lock waits of 80 ms fit inside the hold.
            pool.submit(lambda: (sleep(0.6), release.set()))
            register(store, _DATA, deadline=monotonic() + 20)
        assert read(store) == _DATA
        assert Counts.of(counts.retries, phase="settle", reason="lock") >= 1
        assert counts.waits.added == counts.retries.added
        assert counts.exhausted.added == []
        assert registered(store) == expected(store)

    def test_lock_held_past_the_budget_ends_with_the_typed_error_at_the_budget(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts
    ) -> None:
        store = _store(ledger_db, tmp_path)
        fact = write_file(store, _DATA)
        # Long enough for several 80 ms lock waits on a busy host.
        budget = 2.0
        with hold_database(ledger_db, Event()):
            start = monotonic()
            # The last lock wait, or the deadline that a late attempt met with that wait as its cause.
            with pytest.raises((PayloadContentionError, PayloadDeadlineError)) as failure:
                save(store, fact, deadline=start + budget)
            elapsed = monotonic() - start
        assert isinstance(failure.value, PayloadContentionError) or isinstance(failure.value.__cause__, PayloadContentionError)
        # Not before the budget. A late attempt meets the deadline up to 1 ms early.
        assert elapsed >= budget - 0.005
        assert counts.exhausted.added == [{"phase": "settle", "reason": "lock"}]
        assert len(counts.retries.added) >= 1
        assert len(counts.waits.added) == len(counts.retries.added) + 1
        assert registered(store) == set()

    def test_a_run_at_work_outlives_a_lock_that_is_held_longer_than_the_budget(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts
    ) -> None:
        store = _store(ledger_db, tmp_path)
        fact = write_file(store, _DATA)
        deadline = OperationDeadline(monotonic() + 1.0)
        release = Event()
        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=Event()).at_work(),
            hold_database(ledger_db, release),
            ThreadPoolExecutor(1) as pool,
        ):
            pool.submit(lambda: (sleep(2.5), release.set()))
            save(store, fact, deadline=deadline)
        # The seal after the wait still had time of its own, and the wait was added to the budget once.
        assert read(store) == _DATA
        assert registered(store) == expected(store)
        # The lock is held for 2.5 s. The last pause before it is seen free is up to 1 s, and the attempt itself
        # takes its time. A wait counted twice would be 5 s or more.
        assert 2.4 <= deadline.end - float(deadline) < 4.5
        assert counts.exhausted.added == []

    @pytest.mark.parametrize("way", ["saved", "stop", "limit"])
    def test_a_step_that_no_longer_waits_is_no_wait_of_the_run(self, ledger_db: LandscapeDB, tmp_path: Path, way: str) -> None:
        """However the wait ended, and while somebody still has its error."""
        store = _store(ledger_db, tmp_path)
        fact = write_file(store, _DATA)
        release, stop = Event(), Event()
        waits = RunLockWaits(ledger_db.engine, run_id="a-run", stop=stop)
        with waits.at_work(), hold_database(ledger_db, release), ThreadPoolExecutor(1) as pool:
            if way == "limit":
                waits.limit()
            else:
                pool.submit(lambda: (sleep(1.5), (release if way == "saved" else stop).set()))
            expected = {"stop": LockWaitStopped, "limit": (PayloadContentionError, PayloadDeadlineError)}.get(way)
            with nullcontext() if expected is None else pytest.raises(expected):
                save(store, fact, deadline=OperationDeadline(monotonic() + 0.5))
            assert not waits.waiting
            assert waits.held_since is None

    def test_a_stop_ends_the_wait_for_a_held_lock(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        fact = write_file(store, _DATA)
        stop = Event()
        waits = RunLockWaits(ledger_db.engine, run_id="a-run", stop=stop)
        with waits.at_work():
            with hold_database(ledger_db, Event()), ThreadPoolExecutor(1) as pool:
                pool.submit(lambda: (sleep(1.5), stop.set()))
                start = monotonic()
                with pytest.raises(LockWaitStopped):
                    save(store, fact, deadline=OperationDeadline(start + 0.5))
                assert 1.5 <= monotonic() - start < 4
            assert registered(store) == set()
            # A step that begins after the stop ends the same way. What records the end has its ordinary limit.
            for ends_as in (LockWaitStopped, (PayloadContentionError, PayloadDeadlineError)):
                with hold_database(ledger_db, Event()):
                    start = monotonic()
                    with pytest.raises(ends_as):
                        save(store, fact, deadline=OperationDeadline(start + 0.5))
                    assert monotonic() - start < 4
                assert registered(store) == set()
                waits.limit()

    @pytest.mark.parametrize("signals", [1, 2, 3])
    def test_an_interrupt_in_the_pause_ends_the_wait_and_the_next_one_the_process(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signals: int
    ) -> None:
        """The first signal is the stop and raises nothing. Without a stop an interrupt goes on as it came."""
        store = _store(ledger_db, tmp_path)
        fact = write_file(store, _DATA)
        stop = Event()
        waits = RunLockWaits(ledger_db.engine, run_id="a-run", stop=None)

        def interrupted(_seconds: float) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(arbitration, "sleep", interrupted)
        start = monotonic()
        with waits.at_work(), waits.stopped_by(stop), hold_database(ledger_db, Event()):
            if signals == 1:
                # No stop is in hand, so this is the first signal of all.
                with pytest.raises(KeyboardInterrupt):
                    save(store, fact, deadline=OperationDeadline(start + 0.5))
                assert not waits.gave_up
                return
            pause = arbitration.PhaseWaits(ledger_db, OperationDeadline(start + 0.5), "settle")
            stop.set()
            # This wait began before the stop and has its 80 s from here.
            pause.absorb(PayloadContentionError("held"))
            assert waits.gave_up
            with pytest.raises(LockWaitStopped if signals == 2 else KeyboardInterrupt):
                if signals == 3:
                    waits.limit()
                    ending = arbitration.PhaseWaits(ledger_db, OperationDeadline(start + 9), "settle")
                    # A write that ends the run asks once now, and does not pause.
                    with pytest.raises(PayloadContentionError, match="held"):
                        ending.absorb(PayloadContentionError("held"))
                    # It comes in a pause for another reason.
                    ending._sleep(0.1)
                pause.absorb(PayloadContentionError("held"))
        assert monotonic() - start < 20

    def test_a_step_that_begins_after_the_run_gave_up_waiting_ends_as_stopped(self, ledger_db: LandscapeDB) -> None:
        """An error of its own there would record the stopped run as failed."""
        stop = Event()
        waits = RunLockWaits(ledger_db.engine, run_id="a-run", stop=None)
        with waits.at_work(), waits.stopped_by(stop), hold_database(ledger_db, Event()):
            stop.set()
            waits.give_up()
            with pytest.raises(LockWaitStopped):
                arbitration.PhaseWaits(ledger_db, OperationDeadline(monotonic() + 9), "settle").absorb(PayloadContentionError("held"))

    @pytest.mark.parametrize("asked", [True, False], ids=["stopped", "no-stop"])
    def test_a_step_of_the_start_that_begins_after_the_stop_ends_as_stopped(self, ledger_db: LandscapeDB, asked: bool) -> None:
        """Without a stop the same failure keeps its own error."""
        refused: list[OperationalError] = []

        def step() -> None:
            refused.append(retryable_before_commit(ledger_db))
            raise refused[-1]

        stop = Event()
        waits = RunLockWaits(ledger_db.engine, run_id="a-run", stop=stop)
        with waits.at_work():
            stop.set() if asked else waits.limit()
            with pytest.raises(LockWaitStopped if asked else (PayloadContentionError, OperationalError)) as ended:
                arbitration.repeat_while_held(ledger_db, step, policy=RunPayloadPolicy(operation_seconds=1.0))
        assert refused
        if asked:
            # The answer of the database stays with it.
            assert refused[-1] in (ended.value.__cause__, ended.value.__context__)

    def test_a_fixed_deadline_ends_the_wait_beside_a_run_at_work(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        fact = write_file(store, _DATA)
        with RunLockWaits(ledger_db.engine, run_id="a-run", stop=Event()).at_work(), hold_database(ledger_db, Event()):
            start = monotonic()
            with pytest.raises((PayloadContentionError, PayloadDeadlineError)):
                save(store, fact, deadline=start + 0.5)
            assert monotonic() - start < 4

    def test_a_wait_has_its_ordinary_limit_again_when_the_run_ends(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        fact = write_file(store, _DATA)
        waits = RunLockWaits(ledger_db.engine, run_id="a-run", stop=Event())
        with waits.at_work(), hold_database(ledger_db, Event()), ThreadPoolExecutor(1) as pool:
            pool.submit(lambda: (sleep(1.5), waits.limit()))
            start = monotonic()
            with pytest.raises((PayloadContentionError, PayloadDeadlineError)):
                save(store, fact, deadline=OperationDeadline(start + 0.5))
            assert 1.5 <= monotonic() - start < 6

    def test_lost_authority_ends_the_wait_before_a_stop_does(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        stop = Event()

        def lost() -> None:
            stop.set()
            raise PayloadAuthorityError("authority lost")

        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=stop, check_authority=lost).at_work(),
            hold_database(ledger_db, Event()),
            pytest.raises(PayloadAuthorityError, match="authority lost"),
        ):
            register(store, _DATA, deadline=OperationDeadline(monotonic() + 20))
        assert registered(store) == set()

    @pytest.mark.parametrize(
        ("reason", "at_work"), [("connect", True), ("connect", False), ("disconnect", False), ("deadlock", False), ("serialization", False)]
    )
    def test_every_other_reason_uses_the_budget_up(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, reason: str, at_work: bool
    ) -> None:
        store = _store(ledger_db, tmp_path)
        fact = write_file(store, _DATA)
        deadline = OperationDeadline(monotonic() + 1.0)

        def always(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            raise OperationalError("SELECT 1", None, ConnectionResetError("reply lost"))

        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=None).at_work() if at_work else nullcontext(),
            patch.object(arbitration, "transient_reason", return_value=reason),
            patch.object(module, "write_uses_on", side_effect=always),
            pytest.raises(DBAPIError),
        ):
            save(store, fact, deadline=deadline)
        assert deadline.end == float(deadline)
        assert monotonic() >= deadline.end - 0.3
        assert counts.exhausted.added == [{"phase": "settle", "reason": reason}]

    @pytest.mark.parametrize("reason", ["deadlock", "serialization", "idle_timeout", "disconnect"])
    def test_a_run_at_work_may_lose_eight_long_attempts_in_a_row(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, reason: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(arbitration, "_BACKOFF_LONGEST_SECONDS", 0.05)
        store = _store(ledger_db, tmp_path)
        fact = write_file(store, _DATA)
        original = module.write_uses_on
        claims: list[Connection] = []
        losses = 8

        def loses(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            claims.append(conn)
            assert len(claims) < 30, "repeated without a limit"
            claimed = original(conn, *args, **kwargs)
            if len(claims) > losses:
                return claimed
            sleep(0.3)
            raise OperationalError("SELECT 1", None, ConnectionResetError("lost"))

        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=None).at_work(),
            patch.object(arbitration, "transient_reason", return_value=reason),
            patch.object(module, "write_uses_on", side_effect=loses),
        ):
            # Each attempt works for longer than the operation may wait, and the ninth one is saved.
            save(store, fact, deadline=OperationDeadline(monotonic() + 0.27))
            assert len(claims) == losses + 1
            assert registered(store) == expected(store)
            # Attempts that never succeed still end, with an error after which the run is resumed.
            claims.clear()
            losses = 100
            fact = write_file(store, b"next")
            with pytest.raises(DBAPIError) as failure:
                save(store, fact, deadline=OperationDeadline(monotonic() + 1.0))
        assert "elspeth resume" in failure.value.__notes__[0] and f"last wait was: {reason}" in failure.value.__notes__[0]
        assert 9 <= len(claims) <= 12
        assert counts.exhausted.added == [{"phase": "settle", "reason": reason}]
        assert registered(store) == expected(store)

    @pytest.mark.parametrize("slow", ["file", "write", "confirmation"])
    def test_slow_work_does_not_use_up_wait_budget(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, slow: str) -> None:
        store = _store(ledger_db, tmp_path)
        writer = RunPayloadStore(replace(store, policy=replace(store.policy, operation_seconds=0.5)))
        target, name = {"file": (files, "install"), "write": (module, "write_uses_on"), "confirmation": (module, "recorded_on")}[slow]
        original = vars(target)[name]

        def delayed(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            sleep(1)
            return result

        with patch.object(target, name, side_effect=delayed) as calls:
            assert writer.store(_DATA) == _KEY
        calls.assert_called_once()
        assert read(store) == _DATA
        assert counts.nothing()

    @pytest.mark.parametrize("phase", ["settle", "confirmation"])
    def test_exhaustion_reports_only_known_work(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, phase: str) -> None:
        store = _store(ledger_db, tmp_path)
        fact = write_file(store, _DATA)
        target = "write_uses_on" if phase == "settle" else "recorded_on"
        error = PayloadContentionError if phase == "settle" else PayloadCommitUnknown
        with patch.object(module, target, side_effect=PayloadContentionError("busy")), pytest.raises(error) as raised:
            save(store, fact, deadline=monotonic() + 0.6)
        cause = raised.value if phase == "settle" else raised.value.__cause__
        assert isinstance(cause, PayloadContentionError)
        assert (
            "This step saved nothing." if phase == "settle" else "It is not known whether the step that this read confirms was saved"
        ) in cause.__notes__[0]
        assert registered(store) == (expected(store) if phase == "confirmation" else set())
        assert counts.exhausted.added == [{"phase": phase, "reason": "lock"}]


class TestSQLitePhaseRetry(PhaseRetryCases):
    @pytest.mark.parametrize("held_seconds", [1.6, 4.0])
    def test_another_writer_holding_the_database_does_not_end_a_claim(
        self, ledger_db: LandscapeDB, tmp_path: Path, held_seconds: float
    ) -> None:
        store, policy = shipped_store(ledger_db, tmp_path / "payload")
        holding = Event()

        def hold() -> None:
            with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as rival, rival.write_connection():
                holding.set()
                sleep(held_seconds)

        with ThreadPoolExecutor(max_workers=1) as pool:
            holder = pool.submit(hold)
            assert holding.wait(20)
            register(store, _DATA, deadline=policy.deadline())
            holder.result()
        assert read(store) == _DATA

    def test_shipped_lock_wait_matches_other_landscape_writes(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.connection() as conn:
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == RunPayloadPolicy().limits.lock_timeout_ms


class _Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 100.0
        self.pauses: list[float] = []
        monkeypatch.setattr(arbitration, "monotonic", lambda: self.now)
        monkeypatch.setattr(arbitration, "sleep", self.sleep)

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.pauses.append(seconds)
        self.now += seconds


def test_repeats_stop_at_the_budget_with_the_last_wait(
    ledger_db: LandscapeDB, counts: Counts, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = _Clock(monkeypatch)
    deadline = clock.now + 6
    attempts: list[float] = []

    def attempt() -> None:
        assert clock.now < deadline, "attempted after the budget"
        attempts.append(clock.now)
        clock.now += 0.1
        raise PayloadContentionError(f"wait {len(attempts)}")

    with caplog.at_level(logging.WARNING, logger=arbitration.__name__), pytest.raises(PayloadContentionError) as failure:
        run_phase(ledger_db, deadline, "check", attempt)
    assert str(failure.value) == f"wait {len(attempts)}"
    # The error that ends the phase says how long, how often, where and what to do.
    (note,) = failure.value.__notes__
    assert f"waited 6 s over {len(attempts)} attempts" in note
    assert f"sqlite local {ledger_db.engine.url.database}" in note
    assert "check step" in note and "last wait was: lock" in note and "This step only reads." in note
    assert "long-held locks or heavy load" in note and "`elspeth resume`" in note
    # One sign for the whole stall, not one per attempt.
    (sign,) = [record for record in caplog.records if record.name == arbitration.__name__]
    assert sign.levelno == logging.WARNING
    assert "is waiting for the Landscape database" in sign.getMessage() and "check step: lock" in sign.getMessage()
    # Raised at the budget and not before it.
    assert clock.now >= deadline
    assert len(attempts) > 5
    assert len(counts.waits.added) == len(attempts)
    assert len(counts.retries.added) == len(attempts) - 1
    assert counts.exhausted.added == [{"phase": "check", "reason": "lock"}]
    # 50 ms doubling to 1 s, each shortened by up to half. The last pause waits out the budget.
    assert 0.025 <= clock.pauses[0] <= 0.05
    assert all(pause <= 1.0 for pause in clock.pauses[:-1])
    assert max(clock.pauses[:-1]) > 0.5


def test_deadline_met_by_a_repeat_names_the_wait_that_used_the_budget(
    ledger_db: LandscapeDB, counts: Counts, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Clock(monkeypatch)
    outcomes: list[Exception] = [PayloadContentionError("the wait"), PayloadDeadlineError("no time")]

    def attempt() -> None:
        raise outcomes.pop(0)

    with pytest.raises(PayloadDeadlineError, match="no time") as failure:
        run_phase(ledger_db, 200.0, "settle", attempt)
    assert isinstance(failure.value.__cause__, PayloadContentionError)
    assert "over 1 attempts" in failure.value.__notes__[0]
    assert outcomes == []
    assert counts.exhausted.added == [{"phase": "settle", "reason": "lock"}]


@pytest.mark.parametrize("error", [PayloadDeadlineError("no time"), PayloadCommitUnknown("sent"), ValueError("refused")])
def test_other_failures_end_the_phase_at_once(
    ledger_db: LandscapeDB, counts: Counts, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    clock = _Clock(monkeypatch)
    attempts: list[bool] = []

    def attempt() -> None:
        attempts.append(True)
        raise error

    with pytest.raises(type(error)) as failure:
        run_phase(ledger_db, 200.0, "settle", attempt)
    assert failure.value is error
    assert attempts == [True] and clock.pauses == []
    assert counts.nothing()


def test_shipped_limits_are_nested_and_fit_inside_every_lease() -> None:
    policy = RunPayloadPolicy.for_storage(shared=False)
    limits = policy.limits
    # A statement contains its lock wait. An idle session outlives one statement.
    assert limits.lock_timeout_ms < limits.statement_timeout_ms <= limits.idle_timeout_ms
    assert limits.statement_timeout_ms / 1000 < policy.operation_seconds
    assert policy.operation_seconds + limits.confirmation_timeout_ms / 1000 < policy.window_seconds == DEFAULT_RUN_LIVENESS_WINDOW_SECONDS


def test_counts_reach_a_meter_with_only_the_closed_attributes(ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    _Clock(monkeypatch)
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter(arbitration.__name__)
    names = {
        "_PHASE_WAITS": "payload_ledger_phase_waits_total",
        "_PHASE_RETRIES": "payload_ledger_phase_retries_total",
        "_PHASE_EXHAUSTED": "payload_ledger_phase_budget_exhausted_total",
    }
    for attribute, name in names.items():
        monkeypatch.setattr(arbitration, attribute, meter.create_counter(name))
    outcomes: list[Exception | None] = [PayloadContentionError("wait"), None]

    def once_busy() -> str:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        return "sealed"

    busy: list[bool] = []

    def always_busy() -> None:
        busy.append(True)
        assert len(busy) < 100, "repeated without end"
        raise PayloadContentionError("wait")

    try:
        assert run_phase(ledger_db, 200.0, "check", once_busy) == "sealed"
        with pytest.raises(PayloadContentionError):
            run_phase(ledger_db, 101.0, "settle", always_busy)
        points = {
            (metric.name, tuple(sorted(dict(point.attributes).items()))): point.value
            for resource in reader.get_metrics_data().resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            for point in metric.data.data_points
        }
    finally:
        reader.shutdown()
    seal, claim = (("phase", "check"), ("reason", "lock")), (("phase", "settle"), ("reason", "lock"))
    assert points[names["_PHASE_WAITS"], seal] == points[names["_PHASE_RETRIES"], seal] == 1
    assert points[names["_PHASE_EXHAUSTED"], claim] == 1
    assert points[names["_PHASE_WAITS"], claim] == points[names["_PHASE_RETRIES"], claim] + 1
    assert {attributes for _, attributes in points} == {seal, claim}


def _sqlite_refusal(code: int) -> OperationalError:
    cause = sqlite3.OperationalError("refused")
    cause.sqlite_errorcode = code
    return OperationalError("INSERT", None, cause)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (sqlite3.SQLITE_BUSY, "lock"),
        (sqlite3.SQLITE_BUSY_SNAPSHOT, "lock"),
        (sqlite3.SQLITE_LOCKED_SHAREDCACHE, "lock"),
        # The WAL lock protocol gave up after its own retries.
        (sqlite3.SQLITE_PROTOCOL, "lock"),
        # A conflict inside one connection. No wait resolves it.
        (sqlite3.SQLITE_LOCKED, None),
        (sqlite3.SQLITE_IOERR, None),
        (sqlite3.SQLITE_FULL, None),
        (sqlite3.SQLITE_CORRUPT, None),
    ],
)
def test_sqlite_waits_are_told_from_permanent_refusals(ledger_db: LandscapeDB, code: int, reason: str | None) -> None:
    assert arbitration.transient_reason(_sqlite_refusal(code), ledger_db.engine) == reason


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        # Nothing listens on this port: a server that is down or restarting.
        ("postgresql+psycopg://user:secret@127.0.0.1:1/ledger", "connect"),
        # A name service can fail for a moment while a database moves to another host.
        ("postgresql+psycopg://user:secret@no-such-host.invalid:5432/ledger", "connect"),
    ],
)
def test_a_session_that_no_server_judged_is_a_wait(url: str, reason: str) -> None:
    engine = create_engine(url, connect_args={"connect_timeout": 3})
    try:
        with pytest.raises(OperationalError) as failure:
            engine.connect()
        assert arbitration.transient_reason(failure.value, engine) == reason
    finally:
        engine.dispose()


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
def test_a_connect_that_may_not_fit_the_budget_is_not_started(counts: Counts, driver: str) -> None:
    """The driver's connect limit (here 2 s) is not cut to what is left of the budget.

    The clock is the test's own: each connect takes 2 s of it and each pause what it asks for, so
    the count of attempts does not depend on the machine.
    """
    engine = create_engine(f"postgresql+{driver}://user:secret@127.0.0.1:1/ledger")
    report_refused_sessions(engine)
    clock = [1000.0]
    pauses: list[float] = []
    connects = 0

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        clock[0] += seconds

    with (
        patch.object(arbitration, "monotonic", lambda: clock[0]),
        patch.object(arbitration, "sleep", pause),
        patch.object(arbitration, "uniform", lambda low, high: high),
    ):
        waits = arbitration.PhaseWaits(cast(LandscapeDB, SimpleNamespace(engine=engine)), clock[0] + 7.0, "settle")
        with pytest.raises(OperationalError) as failure:
            while True:
                try:
                    connects += 1
                    engine.connect()
                except OperationalError as exc:
                    clock[0] += 2.0
                    waits.absorb(exc)
    engine.dispose()
    # Two connects of 2 s and their pauses leave less than 2 s after the third: no fourth starts.
    assert connects == 3 and len(pauses) == 3
    assert clock[0] == pytest.approx(1007.0)
    assert counts.waits.added == [{"phase": "settle", "reason": "connect"}] * 3
    assert (len(counts.retries.added), len(counts.exhausted.added)) == (2, 1)
    assert "This step saved nothing." in failure.value.__notes__[0]


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
@pytest.mark.parametrize("opened_by", [LandscapeDB, LandscapeDB.from_url], ids=["constructor", "from_url"])
def test_every_writable_landscape_reports_a_refused_session(opened_by: Callable[[str], LandscapeDB], driver: str) -> None:
    url = f"postgresql+{driver}://user:secret@127.0.0.1:1/ledger"
    with pytest.raises(OperationalError) as failure:
        opened_by(url)
    assert arbitration.transient_reason(failure.value, create_engine(url)) == "connect"
