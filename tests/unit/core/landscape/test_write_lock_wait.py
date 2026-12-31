"""A Landscape write waits for the SQLite write lock for as long as a run's authority can last.

A busy ``BEGIN IMMEDIATE`` has run no statement of the caller's unit, so the
wait needs no repeat of work. A fence is verified after the lock is granted,
so a writer that waited past its authority is still refused.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Connection, create_engine, event, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, mint_worker_id
from elspeth.contracts.errors import HeartbeatUnansweredError, RunLeadershipLostError
from elspeth.core.landscape import database
from elspeth.core.landscape.auth_audit_repository import AuthAuditRepository
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine, begin_write
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.held_locks import HeldLockWait, LockStillHeld, LockWaitStopped, RunLockWaits, seconds_waited_in_this_process
from elspeth.core.landscape.run_coordination_repository import (
    BestEffortEventOutcome,
    RunCoordinationRepository,
    _record_best_effort_event,
    fenced_heartbeat_transaction,
    fenced_leader_transaction,
    fenced_member_transaction,
)
from elspeth.core.landscape.schema import metadata, run_coordination_table
from tests.helpers.run_coordination import register_run_leader
from tests.unit.core.landscape.test_run_coordination_liveness import RUN_ID, _seed_run

# The standing wait of every connection in these tests, in place of the
# shipped 5 s, so that a hold of one second outlasts it several times.
_STANDING_MS = 150
_HOLD_SECONDS = 1.0
# A lock that a test means to keep is given up after this long, so that a wait
# without an end fails the test and does not hold the suite.
_GIVE_UP_SECONDS = 60.0


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Tier1Engine]:
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    raw = create_engine(url)
    LandscapeDB._configure_sqlite(raw)
    LandscapeDB._verify_sqlite_pragmas(raw, url)

    @event.listens_for(raw, "connect")
    def shorten(dbapi_connection: sqlite3.Connection, record: object) -> None:
        dbapi_connection.execute(f"PRAGMA busy_timeout={_STANDING_MS}")

    monkeypatch.setattr(database, "_SQLITE_STANDING_BUSY_MS", _STANDING_MS, raising=False)
    # The connection that verified the shipped settings keeps them; drop it.
    raw.dispose()
    metadata.create_all(raw)
    yield Tier1Engine(raw)
    raw.dispose()


@pytest.fixture
def leader(engine: Tier1Engine) -> CoordinationToken:
    _seed_run(engine)
    return register_run_leader(
        RunCoordinationRepository(engine),
        run_id=RUN_ID,
        worker_id=mint_worker_id(RUN_ID),
        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    )


@contextmanager
def write_lock_held(
    engine: Tier1Engine, seconds: float | None = None, *, before_release: Callable[[sqlite3.Connection], None] | None = None
) -> Iterator[None]:
    """Hold until the test exits, or release after a specified delay to simulate a slow commit."""
    holder = sqlite3.connect(str(engine.url.database), isolation_level=None, check_same_thread=False)

    def release() -> None:
        if before_release is not None:
            before_release(holder)
        holder.execute("COMMIT")

    holder.execute("BEGIN IMMEDIATE")
    timer = threading.Timer(30 if seconds is None else seconds, release)
    timer.start()
    try:
        yield
    finally:
        try:
            if seconds is None:
                timer.cancel()
            timer.join()
            if seconds is None:
                assert holder.in_transaction, "the safety timer released the lock before the writer returned"
            else:
                assert not holder.in_transaction
        finally:
            holder.close()


def _set_standing_wait(engine: Tier1Engine, milliseconds: int) -> None:
    @event.listens_for(engine, "checkout")
    def lengthen(dbapi_connection: sqlite3.Connection, record: object, proxy: object) -> None:
        dbapi_connection.execute(f"PRAGMA busy_timeout={milliseconds}")


@contextmanager
def _one_attempt_while_locked(engine: Tier1Engine) -> Iterator[None]:
    """Only the writer's own cap can end the wait before the guard."""
    _set_standing_wait(engine, 30_000)
    attempts = 0

    @event.listens_for(engine, "before_cursor_execute")
    def count(conn: Connection, cursor: object, statement: str, parameters: object, context: object, executemany: bool) -> None:
        nonlocal attempts
        if statement == "BEGIN IMMEDIATE":
            attempts += 1

    with write_lock_held(engine):
        yield
        assert attempts == 1


def _opener(kind: str, engine: Tier1Engine, leader: CoordinationToken) -> AbstractContextManager[Connection]:
    if kind == "leader":
        return fenced_leader_transaction(engine, token=leader, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, verb="probe")
    if kind == "member":
        return fenced_member_transaction(engine, member_token=leader.membership, verb="probe")
    return begin_write(engine)


@pytest.mark.parametrize("kind", ["leader", "member", "unfenced"])
def test_a_write_outlives_a_lock_held_longer_than_the_standing_wait(
    engine: Tier1Engine, leader: CoordinationToken, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    started = time.monotonic()
    with (
        caplog.at_level(logging.WARNING, logger=database.__name__),
        write_lock_held(engine, _HOLD_SECONDS),
        _opener(kind, engine, leader) as conn,
    ):
        waited = time.monotonic() - started
        assert conn.execute(select(run_coordination_table.c.leader_epoch)).scalar_one() == leader.leader_epoch
    assert waited >= _HOLD_SECONDS - 0.05
    # However often it asked again, the operator is told once.
    (told,) = [record.getMessage() for record in caplog.records if record.name == database.__name__]
    assert "waiting for the SQLite write lock" in told


def test_the_fence_still_decides_after_the_wait(engine: Tier1Engine, leader: CoordinationToken) -> None:
    def depose(holder: sqlite3.Connection) -> None:
        holder.execute("UPDATE run_coordination SET leader_epoch = leader_epoch + 1")

    entered = False
    with (
        write_lock_held(engine, _HOLD_SECONDS, before_release=depose),
        pytest.raises(RunLeadershipLostError),
        _opener("leader", engine, leader),
    ):
        entered = True
    assert not entered
    with engine.connect() as conn:
        assert conn.execute(select(run_coordination_table.c.leader_epoch)).scalar_one() == leader.leader_epoch + 1


@pytest.mark.parametrize("kind", ["leader", "member", "unfenced"])
def test_the_wait_ends_at_the_window_with_the_lock_error_and_what_to_check(
    engine: Tier1Engine, leader: CoordinationToken, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = 0.5
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", window, raising=False)
    with write_lock_held(engine, 3 * window):
        started = time.monotonic()
        with pytest.raises(OperationalError, match="database is locked") as refused, _opener(kind, engine, leader):
            pytest.fail("entered without the lock")
        waited = time.monotonic() - started
    assert window <= waited < 3 * window
    (note,) = refused.value.__notes__
    assert "Waited" in note and "Nothing was written" in note and "resume" in note


def test_a_heartbeat_asks_once_and_stays_joinable(engine: Tier1Engine, leader: CoordinationToken) -> None:
    with _one_attempt_while_locked(engine):
        started = time.monotonic()
        with (
            pytest.raises(OperationalError, match="database is locked"),
            fenced_heartbeat_transaction(engine, member_token=leader.membership, verb="worker_heartbeat"),
        ):
            pytest.fail("entered without the lock")
        waited = time.monotonic() - started
    assert waited < 5


def test_a_writer_with_its_own_budget_asks_once(engine: Tier1Engine) -> None:
    with _one_attempt_while_locked(engine):
        started = time.monotonic()
        with pytest.raises(OperationalError, match="database is locked"), begin_write(engine, sqlite_busy_timeout_ms=lambda: 100):
            pytest.fail("entered without the lock")
        waited = time.monotonic() - started
    assert waited < 5


def test_a_write_that_asks_once_says_that_the_lock_is_still_held(engine: Tier1Engine, leader: CoordinationToken) -> None:
    with (
        write_lock_held(engine, _HOLD_SECONDS),
        pytest.raises(LockStillHeld),
        fenced_member_transaction(engine, member_token=leader.membership, verb="probe", one_try=True),
    ):
        pytest.fail("entered")


def test_a_wait_that_a_stop_ended_is_a_held_lock_for_a_write_that_asks_once(engine: Tier1Engine, leader: CoordinationToken) -> None:
    """The end of a run goes on without this write, as with any other held lock."""
    for one_try, ending in ((True, LockStillHeld), (False, LockWaitStopped)):
        with (
            pytest.raises(ending),
            fenced_member_transaction(engine, member_token=leader.membership, verb="probe", one_try=one_try),
        ):
            raise LockWaitStopped("stopped")


def _stop_ends_the_wait_of(engine: Tier1Engine, start: str) -> None:
    @event.listens_for(engine, "before_cursor_execute")
    def cut(conn: Connection, cursor: object, statement: str, parameters: object, context: object, executemany: bool) -> None:
        if statement.startswith(start):
            raise LockWaitStopped("stopped")


def test_a_heartbeat_whose_wait_a_stop_ended_got_no_answer(engine: Tier1Engine, leader: CoordinationToken) -> None:
    """The thread that beats goes on: the run still has its last writes to do."""

    _stop_ends_the_wait_of(engine, "UPDATE run_workers")
    with pytest.raises(HeartbeatUnansweredError) as unanswered:
        RunCoordinationRepository(engine).worker_heartbeat(
            member_token=leader.membership, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
        )
    assert unanswered.value.reason == "lock"


def test_a_note_whose_wait_a_stop_ended_is_only_lost(engine: Tier1Engine, leader: CoordinationToken) -> None:
    """The thread that beats writes one when it gets no answer. Its error would take the place of the run's own end."""
    _stop_ends_the_wait_of(engine, "INSERT INTO run_coordination_events")
    outcome = _record_best_effort_event(
        engine,
        run_id=RUN_ID,
        event_type="heartbeat_degraded",
        worker_id=leader.worker_id,
        leader_epoch=None,
        recorded_at=datetime.now(UTC),
    )
    assert outcome is BestEffortEventOutcome.LOST_TO_DB_FAULT


@pytest.mark.parametrize("one_try", [False, True])
@pytest.mark.parametrize("wrapped", [False, True], ids=["as it is", "inside a record error"])
@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR], ids=["busy", "disk full", "disk error"])
def test_only_a_held_lock_is_called_one(engine: Tier1Engine, leader: CoordinationToken, code: int, wrapped: bool, one_try: bool) -> None:
    failed = _refusal("UPDATE node_states", code)
    with (
        pytest.raises((LockStillHeld, LandscapeRecordError, OperationalError)) as ended,
        fenced_member_transaction(engine, member_token=leader.membership, verb="probe", one_try=one_try),
    ):
        if wrapped:
            raise LandscapeRecordError("refused") from failed
        raise failed
    if one_try and code == sqlite3.SQLITE_BUSY:
        assert type(ended.value) is LockStillHeld
    else:
        assert type(ended.value) is (LandscapeRecordError if wrapped else OperationalError)


def test_a_run_knows_for_how_long_somebody_else_has_held_the_lock(engine: Tier1Engine) -> None:
    waits = RunLockWaits(engine, run_id="a-run", stop=None)
    seen: list[float | None] = []

    def write() -> None:
        with begin_write(engine):
            # Its own second write waits for the run itself.
            second.start()
            time.sleep(3 * _STANDING_MS / 1000)
            seen.append(seconds_waited_in_this_process("a-run"))

    def write_again() -> None:
        with begin_write(engine):
            pass

    first, second = threading.Thread(target=write), threading.Thread(target=write_again)
    with waits.at_work():
        assert seconds_waited_in_this_process("a-run") is None
        with write_lock_held(engine, _HOLD_SECONDS):
            started = time.monotonic()
            first.start()
            time.sleep(0.7 * _HOLD_SECONDS)
            waited = seconds_waited_in_this_process("a-run")
            assert waited is not None and time.monotonic() - started - 0.2 < waited <= time.monotonic() - started
            assert seconds_waited_in_this_process("another-run") is None
        first.join(10)
        second.join(10)
        seen.append(seconds_waited_in_this_process("a-run"))
    assert seen == [None, None]
    assert seconds_waited_in_this_process("a-run") is None


class _AuthorityLost(Exception):
    pass


@pytest.mark.parametrize("way", ["granted", "own budget", "error in the work", "limit", "stop", "authority lost", "another error"])
def test_a_wait_that_is_over_is_no_wait_of_the_run(engine: Tier1Engine, monkeypatch: pytest.MonkeyPatch, way: str) -> None:
    """However it ended, and while somebody still has its error: a signal and the page of the run ask for the waits."""
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 2 * _STANDING_MS / 1000)
    stop = threading.Event()
    asked: list[int] = []

    def authority() -> None:
        asked.append(1)
        if way == "authority lost" and len(asked) == 3:
            raise _AuthorityLost
        if way == "stop" and len(asked) == 3:
            stop.set()

    waits = RunLockWaits(engine, run_id="a-run", stop=stop, check_authority=authority)
    held_for = {"granted": 3, "error in the work": 3, "own budget": 0}.get(way, 12) * _STANDING_MS / 1000
    expected = {
        "error in the work": ValueError,
        "limit": OperationalError,
        "stop": LockWaitStopped,
        "authority lost": _AuthorityLost,
        "another error": MemoryError,
    }.get(way)
    if way == "another error":

        def fails(_engine: object) -> None:
            raise MemoryError

        monkeypatch.setattr(database, "_maybe_serialize_shared_connection", fails)
    with waits.at_work(), write_lock_held(engine, held_for):
        if way == "limit":
            waits.limit()
        if way == "own budget":
            time.sleep(0.1)
        with (
            nullcontext() if expected is None else pytest.raises(expected) as kept,
            begin_write(engine, sqlite_busy_timeout_ms=(lambda: _STANDING_MS) if way == "own budget" else None),
        ):
            assert not waits.waiting
            if way == "error in the work":
                raise ValueError
        assert (kept is None) == (expected is None)
        assert not waits.waiting
        assert waits.held_since is None
        assert seconds_waited_in_this_process("a-run") is None


@pytest.mark.parametrize("waiter", ["main thread", "another thread"])
def test_only_a_wait_of_the_main_thread_takes_the_second_signal(engine: Tier1Engine, waiter: str) -> None:
    """A wait of another thread ends beside it: nobody but the main thread is interrupted by a signal."""
    stop = threading.Event()
    waits = RunLockWaits(engine, run_id="a-run", stop=None)
    answers: list[bool] = []
    ended: list[type[BaseException]] = []

    def write() -> None:
        try:
            with begin_write(engine):
                pytest.fail("entered without the lock")
        except LockWaitStopped as stopped:
            ended.append(type(stopped))

    def signalled() -> None:
        deadline = time.monotonic() + 5
        while waits.held_since is None:
            if stop.wait(0.01) or time.monotonic() >= deadline:
                return
        stop.set()
        answers.append(waits.second_signal())

    @event.listens_for(engine, "checkout")
    def lengthen_after_refusal(dbapi_connection: sqlite3.Connection, record: object, proxy: object) -> None:
        # The first short refusal establishes held_since. Later requests must notice the stop.
        if waits.held_since is not None:
            dbapi_connection.execute("PRAGMA busy_timeout=30000")

    with waits.at_work(), waits.stopped_by(stop), write_lock_held(engine):
        started = time.monotonic()
        other = threading.Thread(target=signalled if waiter == "main thread" else write)
        other.start()
        try:
            (write if waiter == "main thread" else signalled)()
            other.join(5)
            assert not other.is_alive()
            assert time.monotonic() - started < 5
        finally:
            stop.set()
            other.join()
    assert answers == [waiter == "main thread"]
    assert ended == [LockWaitStopped]
    assert waits.gave_up


def test_a_wait_that_ended_with_an_error_does_not_take_the_second_signal(engine: Tier1Engine) -> None:
    """The lock is free again, but somebody keeps the error of the wait."""
    stop = threading.Event()
    lost: list[bool] = []

    def authority() -> None:
        if lost:
            raise _AuthorityLost

    waits = RunLockWaits(engine, run_id="a-run", stop=None, check_authority=authority)
    with waits.at_work(), waits.stopped_by(stop):
        lost.append(True)
        with write_lock_held(engine, 2 * _STANDING_MS / 1000), pytest.raises(_AuthorityLost) as kept, begin_write(engine):
            pytest.fail("entered without the lock")
        stop.set()
        assert not waits.second_signal()
        assert not waits.gave_up
    assert kept.value.__traceback__ is not None


@pytest.mark.parametrize("stopped", [False, True], ids=["no-stop", "stopped"])
def test_an_interrupt_in_the_work_of_a_write_is_not_one_of_its_wait(engine: Tier1Engine, stopped: bool) -> None:
    stop = threading.Event()
    waits = RunLockWaits(engine, run_id="a-run", stop=None)
    with waits.at_work(), waits.stopped_by(stop):
        if stopped:
            stop.set()
        with pytest.raises(KeyboardInterrupt), begin_write(engine):
            raise KeyboardInterrupt
    assert not waits.gave_up


@pytest.mark.parametrize("own_budget", [False, True], ids=["standing wait", "own budget"])
def test_a_run_that_gave_up_waiting_asks_shortly_and_once(engine: Tier1Engine, own_budget: bool) -> None:
    """Its last writes together must not hold a stop for another standing wait each."""
    _set_standing_wait(engine, 5000)
    stop = threading.Event()
    waits = RunLockWaits(engine, run_id="a-run", stop=stop)
    with waits.at_work():
        stop.set()
        waits.give_up()
        waits.limit()
        with write_lock_held(engine, 2 * _HOLD_SECONDS):
            started = time.monotonic()
            with (
                pytest.raises(OperationalError, match="database is locked"),
                begin_write(engine, sqlite_busy_timeout_ms=(lambda: 5000) if own_budget else None),
            ):
                pytest.fail("entered without the lock")
            waited = time.monotonic() - started
    assert waited < 1.5 * _HOLD_SECONDS


def test_the_standing_wait_of_a_connection_is_unchanged(engine: Tier1Engine, leader: CoordinationToken) -> None:
    with _opener("member", engine, leader) as conn:
        during = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
    with engine.connect() as conn:
        after = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
    assert during == after == _STANDING_MS


def _refusal(statement: str, code: int) -> OperationalError:
    cause = sqlite3.OperationalError("database is locked")
    cause.sqlite_errorcode = code
    return OperationalError(statement, None, cause)


@pytest.mark.parametrize(
    ("statement", "code", "busy"),
    [
        ("BEGIN IMMEDIATE", sqlite3.SQLITE_BUSY, True),
        ("BEGIN IMMEDIATE", sqlite3.SQLITE_BUSY_SNAPSHOT, True),
        ("BEGIN IMMEDIATE", sqlite3.SQLITE_LOCKED_SHAREDCACHE, True),
        # A conflict inside one connection. No wait resolves it.
        ("BEGIN IMMEDIATE", sqlite3.SQLITE_LOCKED, False),
        ("BEGIN IMMEDIATE", sqlite3.SQLITE_IOERR, False),
        ("BEGIN IMMEDIATE", sqlite3.SQLITE_CANTOPEN, False),
        ("INSERT INTO runs DEFAULT VALUES", sqlite3.SQLITE_BUSY, False),
        ("COMMIT", sqlite3.SQLITE_BUSY, False),
    ],
)
def test_only_a_busy_begin_is_asked_again(statement: str, code: int, busy: bool) -> None:
    assert database._sqlite_write_lock_busy(_refusal(statement, code)) is busy


def test_another_failure_at_begin_is_not_asked_again(engine: Tier1Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    @event.listens_for(engine, "begin", insert=True)
    def refuse(conn: Connection) -> None:
        asked.append("begin")
        raise _refusal("BEGIN IMMEDIATE", sqlite3.SQLITE_IOERR)

    with pytest.raises(OperationalError), begin_write(engine):
        pytest.fail("entered")
    assert asked == ["begin"]


def test_an_encrypted_database_waits_the_same_way(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sqlcipher3 = pytest.importorskip("sqlcipher3", reason="sqlcipher3 not installed")
    path = tmp_path / "sealed.db"
    with LandscapeDB.from_url(f"sqlite:///{path}", passphrase="write-lock-wait") as db:

        @event.listens_for(db.engine, "connect")
        def shorten(dbapi_connection: sqlite3.Connection, record: object) -> None:
            dbapi_connection.execute(f"PRAGMA busy_timeout={_STANDING_MS}")

        db.engine.dispose()
        holder = sqlcipher3.connect(str(path), isolation_level=None, check_same_thread=False)
        holder.execute("PRAGMA key='write-lock-wait'")
        holder.execute("BEGIN IMMEDIATE")
        release = threading.Timer(_HOLD_SECONDS, lambda: holder.execute("COMMIT"))
        release.start()
        try:
            started = time.monotonic()
            with db.write_connection() as conn:
                waited = time.monotonic() - started
                assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == _STANDING_MS
        finally:
            release.join(30)
            holder.close()
        assert waited >= _HOLD_SECONDS - 0.05

        monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 0.3, raising=False)
        holder = sqlcipher3.connect(str(path), isolation_level=None, check_same_thread=False)
        holder.execute("PRAGMA key='write-lock-wait'")
        holder.execute("BEGIN IMMEDIATE")
        # The lock is given up after a limit, so a wait that never ends at its
        # window gets in and fails here, and does not hold the suite.
        limit = threading.Timer(_GIVE_UP_SECONDS, lambda: holder.execute("ROLLBACK"))
        limit.start()
        try:
            started = time.monotonic()
            with pytest.raises(sqlcipher3.OperationalError, match="database is locked") as refused, db.write_connection():
                pytest.fail("entered without the lock")
            waited = time.monotonic() - started
        finally:
            limit.cancel()
            limit.join(30)
            if holder.in_transaction:
                holder.execute("ROLLBACK")
            holder.close()
        # The shipped wait is 5 s: a shortened one that is not used would show here.
        assert waited < 5.0
        assert "Nothing was written" in refused.value.__notes__[0]


def test_a_best_effort_event_asks_once(engine: Tier1Engine, leader: CoordinationToken) -> None:
    with _one_attempt_while_locked(engine):
        started = time.monotonic()
        outcome = _record_best_effort_event(
            engine,
            run_id=RUN_ID,
            event_type="fence_refusal",
            worker_id=leader.worker_id,
            leader_epoch=leader.leader_epoch,
            recorded_at=datetime.now(UTC),
            context={"verb": "probe"},
        )
        waited = time.monotonic() - started
    assert waited < 5
    assert outcome is BestEffortEventOutcome.LOST_TO_DB_FAULT


def test_the_sign_in_audit_asks_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(database, "_SQLITE_STANDING_BUSY_MS", _STANDING_MS, raising=False)
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db, _one_attempt_while_locked(db.engine):
        started = time.monotonic()
        with pytest.raises(LandscapeRecordError):
            AuthAuditRepository(db).record_login_outcome(
                outcome="failure",
                provider="local",
                user_id=None,
                username="someone",
                failure_category="invalid_credentials",
                request_id=None,
                client_host=None,
                user_agent=None,
                metadata={},
            )
        waited = time.monotonic() - started
    assert waited < 5


@pytest.mark.parametrize("in_flight", [KeyboardInterrupt, ValueError])
@pytest.mark.parametrize("spent", [False, True], ids=["second signal", "third signal"])
def test_only_a_third_signal_outlives_the_refused_clean_up_writes_on_its_way_out(in_flight: type[BaseException], spent: bool) -> None:
    """The second one ends the waits, and the run then ends in order. So does a failed step that finds the lock held."""
    engine = create_engine("sqlite://")
    stop = threading.Event()
    waits = RunLockWaits(engine, run_id="a-run", stop=None)
    with waits.at_work(), waits.stopped_by(stop):
        stop.set()
        waits.give_up()
        if spent:
            waits.interrupting_signal()
        with pytest.raises((LockWaitStopped, KeyboardInterrupt)) as ended:
            try:
                raise in_flight
            finally:
                HeldLockWait(engine, "a lock").may_repeat()
    assert ended.type is (KeyboardInterrupt if spent and in_flight is KeyboardInterrupt else LockWaitStopped)
