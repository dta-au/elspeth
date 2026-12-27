"""A short database stall must not end a payload acquisition.

Each phase of an acquisition is one transaction. A lock wait, time limit or
lost connection before its COMMIT repeats that phase alone, until the
operation budget ends. A failure at COMMIT is never repeated.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Any, cast, get_args
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, create_engine, select
from sqlalchemy.exc import DBAPIError, OperationalError

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.contracts.payload_policy import OperationDeadline, RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.held_locks import LockWaitStopped, RunLockWaits
from elspeth.core.landscape.refused_sessions import report_refused_sessions
from elspeth.core.landscape.schema import (
    PayloadAttemptState,
    payload_attempts_table,
    payload_manifest_members_table,
    payload_namespaces_table,
)
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger import store as module
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError, Phase
from elspeth.core.payload_ledger.attempts import PayloadAttemptError
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, durable_phase
from elspeth.core.payload_ledger.store import LedgerStore
from tests.fixtures import retention
from tests.unit.core.payload_ledger.test_arbitration import one_clock
from tests.unit.core.payload_ledger.test_store import _DATA, _KEY, _store

PHASES = frozenset({"start", "claim", "seal", "abort", "settle", "check", "confirmation"})
REASONS = frozenset({"lock", "deadlock", "serialization", "statement_timeout", "idle_timeout", "disconnect", "connect"})


def test_the_closed_sets_are_the_ones_the_code_declares() -> None:
    assert frozenset(get_args(arbitration.Phase.__value__)) == PHASES
    assert frozenset(get_args(arbitration._Reason.__value__)) == REASONS
    # Every step has its statement of what is known when its budget runs out.
    assert frozenset(arbitration._SAVED) == PHASES


def run_phase[T](db: LandscapeDB, deadline: float, phase: Phase, attempt: Callable[[], T]) -> T:
    """Run a phase whose transaction opens only when ``attempt`` returns. What it raises is met before anything is sent."""
    returned: list[T] = []

    @contextmanager
    def opening() -> Iterator[Connection]:
        returned.append(attempt())
        with db.write_connection() as conn:
            yield conn

    def read_back(conn: Connection, value: T) -> bool:
        return conn.execute(select(1)).scalar_one() == 1 and value is returned[-1]

    return durable_phase(db, deadline, phase, transaction=opening, body=lambda conn: returned[-1], confirm=read_back)


@pytest.fixture(name="ledger_db")
def sqlite_ledger(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


class _Recorder:
    def __init__(self) -> None:
        self.added: list[dict[str, str]] = []

    def add(self, amount: int, attributes: dict[str, str]) -> None:
        # Nothing but the two closed sets may reach telemetry.
        assert amount == 1
        assert set(attributes) == {"phase", "reason"}
        assert attributes["phase"] in PHASES and attributes["reason"] in REASONS
        self.added.append(dict(attributes))


class Counts:
    """Stand-ins for the three counters. Each keeps every increment and its attributes."""

    def __init__(self) -> None:
        self.waits, self.retries, self.exhausted = _Recorder(), _Recorder(), _Recorder()

    @staticmethod
    def of(recorder: _Recorder, **attributes: str) -> int:
        return sum(1 for item in recorder.added if all(item[key] == value for key, value in attributes.items()))

    def nothing(self) -> bool:
        return not (self.waits.added or self.retries.added or self.exhausted.added)


def record_counts(monkeypatch: pytest.MonkeyPatch) -> Counts:
    recorded = Counts()
    monkeypatch.setattr(arbitration, "_PHASE_WAITS", recorded.waits)
    monkeypatch.setattr(arbitration, "_PHASE_RETRIES", recorded.retries)
    monkeypatch.setattr(arbitration, "_PHASE_EXHAUSTED", recorded.exhausted)
    return recorded


@pytest.fixture(name="counts")
def recorded_counts(monkeypatch: pytest.MonkeyPatch) -> Counts:
    return record_counts(monkeypatch)


def shipped_store(db: LandscapeDB, root: Path) -> tuple[LedgerStore, RunPayloadPolicy]:
    policy = RunPayloadPolicy.for_storage(shared=False)
    return replace(_store(db, root), limits=policy.limits), policy


def attempt_states(db: LandscapeDB) -> list[str]:
    with db.connection() as conn:
        return list(conn.execute(select(payload_attempts_table.c.state)).scalars())


@contextmanager
def hold_database(db: LandscapeDB, release: Event) -> Iterator[None]:
    """Another writer keeps the lock every claim needs: the namespace row, and on SQLite the whole database."""
    holding = Event()

    def hold() -> None:
        with db.write_connection() as blocker:
            blocker.execute(select(payload_namespaces_table).with_for_update()).all()
            holding.set()
            assert release.wait(60)

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold)
        try:
            assert holding.wait(20)
            yield
        finally:
            release.set()
            holder.result()


def first_call_fails(original: Callable[..., Any], failure: Callable[[Connection], None]) -> tuple[Callable[..., Any], list[Connection]]:
    """Do the real work on the phase's connection, then fail the first call before its COMMIT."""
    seen: list[Connection] = []

    def run(conn: Connection, *args: Any, **kwargs: Any) -> Any:
        result = original(conn, *args, **kwargs)
        seen.append(conn)
        if len(seen) == 1:
            failure(conn)
        return result

    return run, seen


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
    @pytest.mark.parametrize("phase", ["claim", "seal"])
    def test_wait_before_commit_repeats_only_that_phase(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, phase: str) -> None:
        store = _store(ledger_db, tmp_path)
        claim, claims = first_call_fails(module.claim_on, contend if phase == "claim" else lambda conn: None)
        seal, seals = first_call_fails(module.seal_on, contend if phase == "seal" else lambda conn: None)
        with patch.object(module, "claim_on", side_effect=claim), patch.object(module, "seal_on", side_effect=seal):
            sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        repeated, other = (claims, seals) if phase == "claim" else (seals, claims)
        assert len(repeated) == 2 and repeated[0] is not repeated[1]
        assert len(other) == 1
        # The first transaction rolled back whole, so only one attempt exists.
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]
        assert store.read_held(sealed, _KEY) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": phase, "reason": "lock"}]
        assert counts.exhausted.added == []

    def test_wait_in_a_confirmation_read_repeats_the_read_and_not_the_commit(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts
    ) -> None:
        store = _store(ledger_db, tmp_path)
        matches, reads = first_call_fails(module.matches_attempt_on, contend)
        with (
            patch.object(module, "matches_attempt_on", side_effect=matches),
            patch.object(module, "claim_on", wraps=module.claim_on) as claim,
            patch.object(module, "seal_on", wraps=module.seal_on) as seal,
        ):
            sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        assert claim.call_count == seal.call_count == 1
        # Two reads confirmed the claim, one the seal.
        assert len(reads) == 3 and reads[0] is not reads[1]
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]
        assert store.read_held(sealed, _KEY) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": "confirmation", "reason": "lock"}]
        assert counts.exhausted.added == []

    @pytest.mark.parametrize("committed", [True, False], ids=["reply-lost", "commit-failed"])
    def test_failure_at_commit_is_decided_by_the_confirmation_read_and_never_repeated(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, monkeypatch: pytest.MonkeyPatch, committed: bool
    ) -> None:
        store = _store(ledger_db, tmp_path)
        commit = ledger_db.engine.dialect.do_commit
        claim = module.claim_on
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
        with patch.object(module, "claim_on", side_effect=claimed):
            if committed:
                sealed = store.acquire(_DATA, deadline=monotonic() + 20)
                assert store.read_held(sealed, _KEY) == _DATA
            else:
                with pytest.raises(PayloadCommitUnknown):
                    store.acquire(_DATA, deadline=monotonic() + 20)
        assert failed == [True]
        assert len(claims) == 1
        assert attempt_states(ledger_db) == ([PayloadAttemptState.SEALED] if committed else [])
        assert counts.nothing()

    def test_unclassified_failure_is_not_repeated(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)

        def break_statement(conn: Connection) -> None:
            conn.exec_driver_sql("SELECT * FROM missing_table")

        claim, claims = first_call_fails(module.claim_on, break_statement)
        with patch.object(module, "claim_on", side_effect=claim), pytest.raises(DBAPIError) as failure:
            store.acquire(_DATA, deadline=monotonic() + 20)
        assert arbitration.transient_reason(failure.value, ledger_db.engine) is None
        assert len(claims) == 1
        assert attempt_states(ledger_db) == []
        assert counts.nothing()

    def test_lock_released_inside_the_budget_is_outlived(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        release = Event()
        with hold_database(ledger_db, release), ThreadPoolExecutor(max_workers=1) as pool:
            # Several lock waits of 80 ms fit inside the hold.
            pool.submit(lambda: (sleep(0.6), release.set()))
            sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        assert store.read_held(sealed, _KEY) == _DATA
        assert Counts.of(counts.retries, phase="claim", reason="lock") >= 1
        assert counts.waits.added == counts.retries.added
        assert counts.exhausted.added == []
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]

    def test_lock_held_past_the_budget_ends_with_the_typed_error_at_the_budget(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts
    ) -> None:
        store = _store(ledger_db, tmp_path)
        # Long enough for several 80 ms lock waits on a busy host.
        budget = 2.0
        with hold_database(ledger_db, Event()):
            start = monotonic()
            # The last lock wait, or the deadline that a late attempt met with that wait as its cause.
            with pytest.raises((PayloadContentionError, PayloadDeadlineError)) as failure:
                store.acquire(_DATA, deadline=start + budget)
            elapsed = monotonic() - start
        assert isinstance(failure.value, PayloadContentionError) or isinstance(failure.value.__cause__, PayloadContentionError)
        # Not before the budget. A late attempt meets the deadline up to 1 ms early.
        assert elapsed >= budget - 0.005
        assert counts.exhausted.added == [{"phase": "claim", "reason": "lock"}]
        assert len(counts.retries.added) >= 1
        assert len(counts.waits.added) == len(counts.retries.added) + 1
        assert attempt_states(ledger_db) == []

    def test_a_run_at_work_outlives_a_lock_that_is_held_longer_than_the_budget(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts
    ) -> None:
        store = _store(ledger_db, tmp_path)
        deadline = OperationDeadline(monotonic() + 1.0)
        release = Event()
        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=Event()).at_work(),
            hold_database(ledger_db, release),
            ThreadPoolExecutor(1) as pool,
        ):
            pool.submit(lambda: (sleep(2.5), release.set()))
            sealed = store.acquire(_DATA, deadline=deadline)
        # The seal after the wait still had time of its own, and the wait was added to the budget once.
        assert store.read_held(sealed, _KEY) == _DATA
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]
        # The lock is held for 2.5 s. The last pause before it is seen free is up to 1 s, and the attempt itself
        # takes its time. A wait counted twice would be 5 s or more.
        assert 2.4 <= deadline.end - float(deadline) < 4.5
        assert counts.exhausted.added == []

    @pytest.mark.parametrize("way", ["saved", "stop", "limit"])
    def test_a_step_that_no_longer_waits_is_no_wait_of_the_run(self, ledger_db: LandscapeDB, tmp_path: Path, way: str) -> None:
        """However the wait ended, and while somebody still has its error."""
        store = _store(ledger_db, tmp_path)
        release, stop = Event(), Event()
        waits = RunLockWaits(ledger_db.engine, run_id="a-run", stop=stop)
        with waits.at_work(), hold_database(ledger_db, release), ThreadPoolExecutor(1) as pool:
            if way == "limit":
                waits.limit()
            else:
                pool.submit(lambda: (sleep(1.5), (release if way == "saved" else stop).set()))
            expected = {"stop": LockWaitStopped, "limit": (PayloadContentionError, PayloadDeadlineError)}.get(way)
            with nullcontext() if expected is None else pytest.raises(expected):
                store.acquire(_DATA, deadline=OperationDeadline(monotonic() + 0.5))
            assert not waits.waiting
            assert waits.held_since is None

    def test_a_stop_ends_the_wait_for_a_held_lock(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        stop = Event()
        waits = RunLockWaits(ledger_db.engine, run_id="a-run", stop=stop)
        with waits.at_work():
            with hold_database(ledger_db, Event()), ThreadPoolExecutor(1) as pool:
                pool.submit(lambda: (sleep(1.5), stop.set()))
                start = monotonic()
                with pytest.raises(LockWaitStopped):
                    store.acquire(_DATA, deadline=OperationDeadline(start + 0.5))
                assert 1.5 <= monotonic() - start < 4
            assert attempt_states(ledger_db) == []
            # A step that begins after the stop ends the same way. What records the end has its ordinary limit.
            for ends_as in (LockWaitStopped, (PayloadContentionError, PayloadDeadlineError)):
                with hold_database(ledger_db, Event()):
                    start = monotonic()
                    with pytest.raises(ends_as):
                        store.acquire(_DATA, deadline=OperationDeadline(start + 0.5))
                    assert monotonic() - start < 4
                assert attempt_states(ledger_db) == []
                waits.limit()

    @pytest.mark.parametrize("signals", [1, 2, 3])
    def test_an_interrupt_in_the_pause_ends_the_wait_and_the_next_one_the_process(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signals: int
    ) -> None:
        """The first signal is the stop and raises nothing. Without a stop an interrupt goes on as it came."""
        store = _store(ledger_db, tmp_path)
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
                    store.acquire(_DATA, deadline=OperationDeadline(start + 0.5))
                assert not waits.gave_up
                return
            pause = arbitration.PhaseWaits(ledger_db, OperationDeadline(start + 0.5), "claim")
            stop.set()
            # This wait began before the stop and has its 80 s from here.
            pause.absorb(PayloadContentionError("held"))
            assert waits.gave_up
            with pytest.raises(LockWaitStopped if signals == 2 else KeyboardInterrupt):
                if signals == 3:
                    waits.limit()
                    ending = arbitration.PhaseWaits(ledger_db, OperationDeadline(start + 9), "claim")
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
                arbitration.PhaseWaits(ledger_db, OperationDeadline(monotonic() + 9), "claim").absorb(PayloadContentionError("held"))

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
        with RunLockWaits(ledger_db.engine, run_id="a-run", stop=Event()).at_work(), hold_database(ledger_db, Event()):
            start = monotonic()
            with pytest.raises((PayloadContentionError, PayloadDeadlineError)):
                store.acquire(_DATA, deadline=start + 0.5)
            assert monotonic() - start < 4

    def test_a_wait_has_its_ordinary_limit_again_when_the_run_ends(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = _store(ledger_db, tmp_path)
        waits = RunLockWaits(ledger_db.engine, run_id="a-run", stop=Event())
        with waits.at_work(), hold_database(ledger_db, Event()), ThreadPoolExecutor(1) as pool:
            pool.submit(lambda: (sleep(1.5), waits.limit()))
            start = monotonic()
            with pytest.raises((PayloadContentionError, PayloadDeadlineError)):
                store.acquire(_DATA, deadline=OperationDeadline(start + 0.5))
            assert 1.5 <= monotonic() - start < 6

    def test_lost_authority_ends_the_wait_before_a_stop_does(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        stop = Event()

        def lost() -> None:
            stop.set()
            raise PayloadAttemptError("authority lost")

        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=stop, check_authority=lost).at_work(),
            hold_database(ledger_db, Event()),
            pytest.raises(PayloadAttemptError, match="authority lost"),
        ):
            store.acquire(_DATA, deadline=OperationDeadline(monotonic() + 20))
        assert attempt_states(ledger_db) == []

    @pytest.mark.parametrize(
        ("reason", "at_work"), [("connect", True), ("connect", False), ("disconnect", False), ("deadlock", False), ("serialization", False)]
    )
    def test_every_other_reason_uses_the_budget_up(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, reason: str, at_work: bool
    ) -> None:
        store = _store(ledger_db, tmp_path)
        deadline = OperationDeadline(monotonic() + 1.0)

        def always(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            raise OperationalError("SELECT 1", None, ConnectionResetError("reply lost"))

        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=None).at_work() if at_work else nullcontext(),
            patch.object(arbitration, "transient_reason", return_value=reason),
            patch.object(module, "claim_on", side_effect=always),
            pytest.raises(DBAPIError),
        ):
            store.acquire(_DATA, deadline=deadline)
        assert deadline.end == float(deadline)
        assert monotonic() >= deadline.end - 0.3
        assert counts.exhausted.added == [{"phase": "claim", "reason": reason}]

    @pytest.mark.parametrize("reason", ["deadlock", "serialization", "idle_timeout", "disconnect"])
    def test_a_run_at_work_may_lose_eight_long_attempts_in_a_row(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, reason: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(arbitration, "_BACKOFF_LONGEST_SECONDS", 0.05)
        store = _store(ledger_db, tmp_path)
        original = module.claim_on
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
            patch.object(module, "claim_on", side_effect=loses),
        ):
            # Each attempt works for longer than the operation may wait, and the ninth one is saved.
            store.acquire(_DATA, deadline=OperationDeadline(monotonic() + 0.27))
            assert len(claims) == losses + 1
            assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]
            # Attempts that never succeed still end, with an error after which the run is resumed.
            claims.clear()
            losses = 100
            with pytest.raises(DBAPIError) as failure:
                store.acquire(b"next", deadline=OperationDeadline(monotonic() + 1.0))
        assert "elspeth resume" in failure.value.__notes__[0] and f"last wait was: {reason}" in failure.value.__notes__[0]
        assert 9 <= len(claims) <= 12
        assert counts.exhausted.added == [{"phase": "claim", "reason": reason}]
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]

    @pytest.mark.parametrize("ends_in", ["seal", "abort", "repair"])
    def test_file_work_that_outlasts_the_budget_does_not_end_the_operation(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, ends_in: str
    ) -> None:
        store = _store(ledger_db, tmp_path)
        store = replace(store, limits=replace(store.limits, completion_timeout_ms=500))
        if ends_in == "repair":
            store.acquire(_DATA, deadline=monotonic() + 20)
            (store.binding.root / _KEY[:2] / _KEY).unlink()
        verify = module.files.verify_member
        refused = PayloadAttemptError("the member was refused")

        def slow(*args: Any, **kwargs: Any) -> Any:
            sleep(2.0)
            if ends_in == "abort":
                raise refused
            return verify(*args, **kwargs)

        deadline = OperationDeadline(monotonic() + 1.0)
        with patch.object(module.files, "verify_member", side_effect=slow):
            if ends_in == "abort":
                with pytest.raises(PayloadAttemptError) as failure:
                    store.acquire(_DATA, deadline=deadline)
                assert failure.value is refused
            else:
                # Two members: the second one starts after the budget as well.
                sealed = store.acquire_many(supplied=(_DATA, b"second"), adopt=(), deadline=deadline)
                assert store.read_held(sealed, _KEY) == _DATA
        states = {
            "seal": [PayloadAttemptState.SEALED],
            "abort": [PayloadAttemptState.INVALIDATED],
            "repair": [PayloadAttemptState.SEALED, PayloadAttemptState.INVALIDATED, PayloadAttemptState.SEALED],
        }
        assert sorted(attempt_states(ledger_db)) == sorted(states[ends_in])
        assert counts.nothing()

    # A completion that has more time than the operation has a clock of its own.
    @pytest.mark.parametrize("completion_ms", [500, 5000])
    def test_transactions_that_outlast_the_budget_do_not_end_the_operation(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, completion_ms: int
    ) -> None:
        store = _store(ledger_db, tmp_path)
        store = replace(store, limits=replace(store.limits, completion_timeout_ms=completion_ms))
        store.acquire(_DATA, deadline=monotonic() + 20)
        (store.binding.root / _KEY[:2] / _KEY).unlink()

        def slow(original: Callable[..., Any]) -> Callable[..., Any]:
            def run(conn: Connection, *args: Any, **kwargs: Any) -> Any:
                result = original(conn, *args, **kwargs)
                sleep(1.5)
                return result

            return run

        # The lost payload takes a claim, an abort, a second claim and a seal, and each of them alone takes longer than the budget.
        with (
            patch.object(module, "claim_on", side_effect=slow(module.claim_on)) as claims,
            patch.object(module, "abort_on", side_effect=slow(module.abort_on)) as aborts,
            patch.object(module, "seal_on", side_effect=slow(module.seal_on)) as seals,
        ):
            sealed = store.acquire(_DATA, deadline=OperationDeadline(monotonic() + 1.0))
        assert (claims.call_count, aborts.call_count, seals.call_count) == (2, 1, 1)
        assert store.read_held(sealed, _KEY) == _DATA
        assert counts.nothing()

    def test_a_claim_that_commits_late_is_still_sealed(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        deadline = monotonic() + 1.5

        def outlast_the_budget(conn: Connection) -> None:
            while monotonic() <= deadline:
                sleep(0.02)

        claim, claims = first_call_fails(module.claim_on, outlast_the_budget)
        # The claim's commit was sent and is confirmed after the budget. Its seal has a budget of its own.
        with patch.object(module, "claim_on", side_effect=claim):
            sealed = store.acquire(_DATA, deadline=deadline)
        assert monotonic() > deadline
        assert len(claims) == 1
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]
        assert store.read_held(sealed, _KEY) == _DATA
        assert counts.nothing()

    def test_a_late_claim_that_cannot_be_verified_is_still_aborted(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        deadline = monotonic() + 1.5

        def outlast_the_budget(conn: Connection) -> None:
            while monotonic() <= deadline:
                sleep(0.02)

        claim, _ = first_call_fails(module.claim_on, outlast_the_budget)
        refused = PayloadAttemptError("the member was refused")
        with (
            patch.object(module, "claim_on", side_effect=claim),
            patch.object(module.files, "verify_member", side_effect=refused),
            pytest.raises(PayloadAttemptError) as failure,
        ):
            store.acquire(_DATA, deadline=deadline)
        assert failure.value is refused
        assert attempt_states(ledger_db) == [PayloadAttemptState.INVALIDATED]

    def test_an_abort_that_finds_no_time_does_not_hide_the_failure(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        refused = PayloadAttemptError("the member was refused")
        late = PayloadDeadlineError("no time to invalidate")
        with (
            patch.object(module.files, "verify_member", side_effect=refused),
            patch.object(module, "abort_on", side_effect=late),
            pytest.raises(PayloadAttemptError) as failure,
        ):
            store.acquire(_DATA, deadline=monotonic() + 20)
        assert failure.value is refused and failure.value.__cause__ is late
        (note,) = refused.__notes__
        assert "could not be invalidated in time" in note and "PayloadDeadlineError" in note
        assert attempt_states(ledger_db) == [PayloadAttemptState.PENDING]

    @pytest.mark.parametrize(
        ("step", "error", "known", "left"),
        [
            # The claim never sent its COMMIT.
            (
                "claim",
                (PayloadContentionError, PayloadDeadlineError),
                "claim step; the last wait was: lock. This step saved nothing. Check",
                0,
            ),
            # The claim is confirmed. Its seal never sent its COMMIT.
            (
                "seal",
                (PayloadContentionError, PayloadDeadlineError),
                "seal step; the last wait was: lock. This step saved nothing. The claim",
                1,
            ),
            # The claim's COMMIT was sent and the read that confirms it ran out of time.
            ("confirmation", PayloadCommitUnknown, "confirmation step; the last wait was: lock. It is not known whether", 1),
        ],
    )
    def test_the_error_at_the_budget_says_what_is_known_of_the_ledger(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, step: str, error: Any, known: str, left: int
    ) -> None:
        """The clock is the test's own: only the pauses between two attempts use the budget, however slow the machine is."""
        store = _store(ledger_db, tmp_path)
        store = replace(store, limits=replace(store.limits, completion_timeout_ms=5_000, confirmation_timeout_ms=5_000))
        payloads = (b"first payload", b"second payload", b"third payload")

        def pause(seconds: float) -> None:
            clock.return_value += seconds

        name, original = {
            "claim": ("claim_on", module.claim_on),
            "seal": ("seal_on", module.seal_on),
            "confirmation": ("matches_attempt_on", module.matches_attempt_on),
        }[step]

        def always_waits(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            # The real work runs on the step's connection and is rolled back with it.
            original(conn, *args, **kwargs)
            raise PayloadContentionError("injected lock wait")

        with (
            one_clock(monotonic(), module) as clock,
            patch.object(arbitration, "sleep", pause),
            patch.object(module, name, side_effect=always_waits),
            pytest.raises(error) as failure,
        ):
            store.acquire_many(supplied=payloads, adopt=(), deadline=clock.return_value + 5)
        # A read that ran out is the cause of the error that reports the unknown outcome.
        carrier = failure.value.__cause__ if step == "confirmation" else failure.value
        assert carrier is not None
        (note,) = carrier.__notes__
        assert known in note
        # What the note says is what the ledger holds: nothing, or one pending attempt with every member.
        assert attempt_states(ledger_db) == [PayloadAttemptState.PENDING] * left
        with ledger_db.connection() as conn:
            assert len(conn.execute(select(payload_manifest_members_table)).all()) == left * len(payloads)
        assert counts.exhausted.added == [{"phase": step, "reason": "lock"}]

    def test_a_failure_in_the_body_repeats_the_whole_transaction_with_a_new_identity(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts
    ) -> None:
        store = _store(ledger_db, tmp_path)
        minted: list[str] = []
        confirmed: list[str] = []
        abort = module.abort_on

        def aborting(conn: Connection, *args: Any, disposition_id: str, **kwargs: Any) -> None:
            abort(conn, *args, disposition_id=disposition_id, **kwargs)
            minted.append(disposition_id)
            if len(minted) == 1:
                raise PayloadContentionError("injected lock wait after the work was done")

        refused = PayloadAttemptError("the member was refused")
        with (
            patch.object(module.files, "verify_member", side_effect=refused),
            patch.object(module, "abort_on", side_effect=aborting),
            pytest.raises(PayloadAttemptError),
        ):
            store.acquire(_DATA, deadline=monotonic() + 20)
        with ledger_db.connection() as conn:
            confirmed = list(conn.execute(select(payload_attempts_table.c.disposition_id)).scalars())
        # The first transaction rolled back whole. The record carries the second attempt's own identifier.
        assert len(minted) == 2 and minted[0] != minted[1]
        assert confirmed == [minted[1]]
        assert counts.waits.added == counts.retries.added == [{"phase": "abort", "reason": "lock"}]


class TestSQLitePhaseRetry(PhaseRetryCases):
    @pytest.mark.parametrize("held_seconds", [1.6, 4.0])
    def test_another_writer_holding_the_database_does_not_end_a_claim(
        self, ledger_db: LandscapeDB, tmp_path: Path, held_seconds: float
    ) -> None:
        store, policy = shipped_store(ledger_db, tmp_path)
        holding = Event()

        def hold() -> None:
            with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as rival, rival.write_connection():
                holding.set()
                sleep(held_seconds)

        with ThreadPoolExecutor(max_workers=1) as pool:
            holder = pool.submit(hold)
            assert holding.wait(20)
            sealed = store.acquire(_DATA, deadline=policy.deadline())
            holder.result()
        assert store.read_held(sealed, _KEY) == _DATA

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
        run_phase(ledger_db, deadline, "seal", attempt)
    assert str(failure.value) == f"wait {len(attempts)}"
    # The error that ends the phase says how long, how often, where and what to do.
    (note,) = failure.value.__notes__
    assert f"waited 6 s over {len(attempts)} attempts" in note
    assert f"sqlite local {ledger_db.engine.url.database}" in note
    assert "seal step" in note and "last wait was: lock" in note and "This step saved nothing. The claim before it is saved" in note
    assert "long-held locks or heavy load" in note and "`elspeth resume`" in note
    # One sign for the whole stall, not one per attempt.
    (sign,) = [record for record in caplog.records if record.name == arbitration.__name__]
    assert sign.levelno == logging.WARNING
    assert "is waiting for the Landscape database" in sign.getMessage() and "seal step: lock" in sign.getMessage()
    # Raised at the budget and not before it.
    assert clock.now >= deadline
    assert len(attempts) > 5
    assert len(counts.waits.added) == len(attempts)
    assert len(counts.retries.added) == len(attempts) - 1
    assert counts.exhausted.added == [{"phase": "seal", "reason": "lock"}]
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
        run_phase(ledger_db, 200.0, "claim", attempt)
    assert isinstance(failure.value.__cause__, PayloadContentionError)
    assert "over 1 attempts" in failure.value.__notes__[0]
    assert outcomes == []
    assert counts.exhausted.added == [{"phase": "claim", "reason": "lock"}]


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
        run_phase(ledger_db, 200.0, "claim", attempt)
    assert failure.value is error
    assert attempts == [True] and clock.pauses == []
    assert counts.nothing()


def test_shipped_limits_are_nested_and_fit_inside_every_lease() -> None:
    policy = RunPayloadPolicy.for_storage(shared=False)
    limits = policy.limits
    # A statement contains its lock wait. An idle session outlives one statement.
    assert limits.lock_timeout_ms < limits.statement_timeout_ms <= limits.idle_timeout_ms
    assert limits.statement_timeout_ms / 1000 < policy.operation_seconds
    # The leader seat and a staging reservation outlast a whole operation, the
    # completion of a late claim and the last confirmation.
    longest = policy.operation_seconds + (limits.completion_timeout_ms + limits.confirmation_timeout_ms) / 1000
    assert limits.lock_timeout_ms <= limits.completion_timeout_ms
    assert longest < policy.window_seconds == DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
    assert timedelta(seconds=longest) < policy.staging_duration
    # A purge batch stays inside the preference ticket that announces it.
    purge = retention._POLICY
    assert purge.batch_seconds == purge.disposition_seconds == limits.preference_seconds < policy.operation_seconds
    assert purge.batch_seconds + purge.disposition_seconds < policy.operation_seconds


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
        assert run_phase(ledger_db, 200.0, "seal", once_busy) == "sealed"
        with pytest.raises(PayloadContentionError):
            run_phase(ledger_db, 101.0, "claim", always_busy)
        points = {
            (metric.name, tuple(sorted(dict(point.attributes).items()))): point.value
            for resource in reader.get_metrics_data().resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            for point in metric.data.data_points
        }
    finally:
        reader.shutdown()
    seal, claim = (("phase", "seal"), ("reason", "lock")), (("phase", "claim"), ("reason", "lock"))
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
    pytest.importorskip("psycopg")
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
    pytest.importorskip(driver)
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
        waits = arbitration.PhaseWaits(cast(LandscapeDB, SimpleNamespace(engine=engine)), clock[0] + 7.0, "claim")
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
    assert counts.waits.added == [{"phase": "claim", "reason": "connect"}] * 3
    assert (len(counts.retries.added), len(counts.exhausted.added)) == (2, 1)
    assert "This step saved nothing." in failure.value.__notes__[0]


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
@pytest.mark.parametrize("opened_by", [LandscapeDB, LandscapeDB.from_url], ids=["constructor", "from_url"])
def test_every_writable_landscape_reports_a_refused_session(opened_by: Callable[[str], LandscapeDB], driver: str) -> None:
    pytest.importorskip(driver)
    url = f"postgresql+{driver}://user:secret@127.0.0.1:1/ledger"
    with pytest.raises(OperationalError) as failure:
        opened_by(url)
    assert arbitration.transient_reason(failure.value, create_engine(url)) == "connect"


def test_a_completion_deadline_belongs_to_its_arbitration(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    store = _store(ledger_db, tmp_path)
    budget = store.limits.completion_timeout_ms / 1000
    deadline = monotonic() + 0.3
    with arbitration.arbitrate(ledger_db, store.binding, arbitration.LockMode.SHARED, limits=store.limits, deadline=deadline) as scope:
        early = scope.completion_deadline()
        # With time left, the larger of the two: the rest of the operation or a completion budget from now.
        assert deadline <= early <= deadline + budget
        sleep(0.4)
        late = scope.completion_deadline()
        assert monotonic() < late <= deadline + budget
        with scope.transaction(completing=late) as conn:
            assert conn.execute(select(1)).scalar_one() == 1
        with (
            pytest.raises(arbitration.PayloadLedgerError, match="completion deadline"),
            scope.transaction(completing=deadline + budget + 1),
        ):
            pytest.fail("opened past the completion budget")
        with pytest.raises(PayloadDeadlineError), scope.transaction():
            pytest.fail("the operation budget itself has ended")
