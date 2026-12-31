"""What a beat makes of a database that does not answer, and of one that is broken.

The beat runs for real, through the real repository. The PostgreSQL engine has
no database behind it: its port is closed, so a new session is really refused,
or a loopback server answers the start-up exchange, so that both drivers raise
errors of their own. A test that needs an open session gives the repository a
stand-in for one.
The rules that tell the two kinds apart belong to the payload ledger.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import Connection, Dialect, Engine, create_engine, event, select
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken, mint_worker_id
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError, RunMembershipLostError, RunWorkerEvictedError
from elspeth.core.landscape import run_coordination_repository
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine
from elspeth.core.landscape.refused_sessions import report_refused_sessions
from elspeth.core.landscape.run_coordination_repository import (
    RunCoordinationRepository,
    fenced_leader_transaction,
    fenced_member_transaction,
)
from elspeth.core.landscape.schema import run_coordination_events_table, run_coordination_table, run_workers_table, runs_table
from elspeth.core.payload_ledger import arbitration
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from tests.helpers.postgres_startup import startup_server
from tests.helpers.run_coordination import register_run_leader
from tests.unit.core.landscape.test_run_coordination_liveness import RUN_ID, _seed_run

_MEMBER = WorkerMembershipToken(run_id=RUN_ID, worker_id="worker:beat")
_DRIVERS = ("psycopg", "psycopg2")


@pytest.fixture(params=_DRIVERS)
def postgres(request: pytest.FixtureRequest) -> Iterator[Tier1Engine]:
    engine = _engine(request.param)
    yield Tier1Engine(engine)
    engine.dispose()


def _engine(driver: str, *, host: str = "127.0.0.1", port: int = 1) -> Engine:
    pytest.importorskip(driver)
    engine = create_engine(f"postgresql+{driver}://user:secret@{host}:{port}/landscape", connect_args={"connect_timeout": 2})
    report_refused_sessions(engine)
    return engine


def _beat_on_a_new_session(driver: str, *, host: str = "127.0.0.1", port: int = 1) -> RunHeartbeatThread:
    engine = _engine(driver, host=host, port=port)
    thread = RunHeartbeatThread(
        RunCoordinationRepository(Tier1Engine(engine)), member_token=_MEMBER, degraded_threshold=2, answered_beats=AnsweredBeats()
    )
    try:
        thread._step_beat()
    finally:
        engine.dispose()
    return thread


class _Session:
    """An open session whose first query of the beat ends in ``fail``."""

    def __init__(self, dialect: Dialect, fail: Callable[[], Exception]) -> None:
        self.dialect = dialect
        self._fail = fail

    def exec_driver_sql(self, statement: str) -> None:
        assert statement.startswith("SET LOCAL ")

    def execute(self, statement: object) -> None:
        raise self._fail()


def _beat_on_a_session(
    engine: Tier1Engine, monkeypatch: pytest.MonkeyPatch, fail: Callable[[], Exception], *, after_seconds: float = 0.0
) -> RunHeartbeatThread:
    """One beat whose query fails ``after_seconds`` into its transaction."""
    now = 1000.0
    monkeypatch.setattr(arbitration, "monotonic", lambda: now)

    def fail_later() -> Exception:
        nonlocal now
        now += after_seconds
        return fail()

    @contextmanager
    def opened(_engine: Tier1Engine, **_options: object) -> Iterator[_Session]:
        yield _Session(engine.dialect, fail_later)

    monkeypatch.setattr(run_coordination_repository, "begin_write", opened)
    thread = RunHeartbeatThread(
        RunCoordinationRepository(engine), member_token=_MEMBER, degraded_threshold=2, answered_beats=AnsweredBeats()
    )
    thread._step_beat()
    return thread


def _driver_error(engine: Tier1Engine, name: str, sqlstate: str) -> Exception:
    """The driver's own class, carrying the server's SQLSTATE as a real reply does."""
    base: type[Exception] = vars(engine.dialect.loaded_dbapi.errors)[name]
    code = "sqlstate" if engine.dialect.driver == "psycopg" else "pgcode"
    error: Exception = type(name, (base,), {"diag": SimpleNamespace(sqlstate=sqlstate), code: sqlstate})("driver diagnostic")
    return error


def _assert_unanswered(thread: RunHeartbeatThread, caplog: pytest.LogCaptureFixture) -> None:
    """Counted, reported at the threshold, and never an end of the run."""
    assert (thread._consecutive_busy, thread._fatal_exc) == (1, None)
    thread._step_beat()
    assert (thread._consecutive_busy, thread._fatal_exc) == (2, None)
    # The database still does not answer, so the event is asked for and lost.
    assert len([record for record in caplog.records if "'heartbeat_degraded'" in record.getMessage()]) == 1
    assert not thread.coordination_lost
    thread.check_and_raise()


def _assert_fatal(thread: RunHeartbeatThread, expected: type[BaseException]) -> None:
    assert thread._consecutive_busy == 0
    with pytest.raises(expected):
        thread.check_and_raise()


@pytest.mark.parametrize(
    ("name", "sqlstate"),
    [
        ("LockNotAvailable", "55P03"),
        ("DeadlockDetected", "40P01"),
        ("SerializationFailure", "40001"),
        ("IdleInTransactionSessionTimeout", "25P03"),
    ],
)
def test_a_wait_the_ledger_repeats_is_unanswered(
    postgres: Tier1Engine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str, sqlstate: str
) -> None:
    thread = _beat_on_a_session(postgres, monkeypatch, lambda: OperationalError("SELECT", None, _driver_error(postgres, name, sqlstate)))
    _assert_unanswered(thread, caplog)


def test_the_beats_own_statement_limit_is_unanswered(
    postgres: Tier1Engine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cancelled = OperationalError("SELECT", None, _driver_error(postgres, "QueryCanceled", "57014"))
    thread = _beat_on_a_session(postgres, monkeypatch, lambda: cancelled, after_seconds=5.0)
    _assert_unanswered(thread, caplog)


def test_a_lost_connection_is_unanswered(postgres: Tier1Engine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    lost = OperationalError(
        "SELECT", None, postgres.dialect.loaded_dbapi.OperationalError("server closed the connection"), connection_invalidated=True
    )
    _assert_unanswered(_beat_on_a_session(postgres, monkeypatch, lambda: lost), caplog)


def test_a_refused_tcp_connect_is_unanswered(postgres: Tier1Engine, caplog: pytest.LogCaptureFixture) -> None:
    thread = RunHeartbeatThread(
        RunCoordinationRepository(postgres), member_token=_MEMBER, degraded_threshold=2, answered_beats=AnsweredBeats()
    )
    thread._step_beat()
    _assert_unanswered(thread, caplog)


def _assert_busy(thread: RunHeartbeatThread) -> None:
    assert (thread._consecutive_busy, thread._fatal_exc) == (1, None)
    thread.check_and_raise()


@pytest.mark.parametrize("driver", _DRIVERS)
def test_a_host_that_does_not_answer_is_unanswered(driver: str) -> None:
    with startup_server(None) as port:
        _assert_busy(_beat_on_a_new_session(driver, port=port))


@pytest.mark.parametrize("driver", _DRIVERS)
def test_a_host_name_that_does_not_resolve_is_unanswered(driver: str) -> None:
    _assert_busy(_beat_on_a_new_session(driver, host="no-such-host.invalid"))


@pytest.mark.parametrize("driver", _DRIVERS)
def test_a_server_that_takes_no_sessions_yet_is_unanswered(driver: str) -> None:
    """It is starting, stopping or recovering (57P03), and says so before it asks for a password."""
    with startup_server("57P03") as port:
        _assert_busy(_beat_on_a_new_session(driver, port=port))


@pytest.mark.parametrize("sqlstate", ["28P01", "3D000", "42501"], ids=["password", "database", "privilege"])
@pytest.mark.parametrize("driver", _DRIVERS)
def test_a_servers_answer_to_the_password_ends_the_run(driver: str, sqlstate: str) -> None:
    """Another session would get the same answer."""
    with startup_server(sqlstate, after_password=True) as port:
        _assert_fatal(_beat_on_a_new_session(driver, port=port), OperationalError)


def test_an_answer_at_commit_is_not_a_refused_session(postgres: Tier1Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """COMMIT has no statement text either, and the driver attaches no connection to the server's answer."""
    full = OperationalError(None, None, postgres.dialect.loaded_dbapi.errors.DiskFull("could not extend file"))
    _assert_fatal(_beat_on_a_session(postgres, monkeypatch, lambda: full, after_seconds=6.0), OperationalError)


def test_a_cancellation_by_a_user_ends_the_run(postgres: Tier1Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled = OperationalError("SELECT", None, _driver_error(postgres, "QueryCanceled", "57014"))
    _assert_fatal(_beat_on_a_session(postgres, monkeypatch, lambda: cancelled, after_seconds=4.9), OperationalError)


@pytest.mark.parametrize(
    ("name", "sqlstate"),
    [
        ("ReadOnlySqlTransaction", "25006"),
        ("IoError", "58030"),
        ("DiskFull", "53100"),
        ("InsufficientPrivilege", "42501"),
        ("UndefinedTable", "42P01"),
    ],
)
def test_a_broken_postgresql_store_ends_the_run(postgres: Tier1Engine, monkeypatch: pytest.MonkeyPatch, name: str, sqlstate: str) -> None:
    broken = DBAPIError("SELECT", None, _driver_error(postgres, name, sqlstate))
    _assert_fatal(_beat_on_a_session(postgres, monkeypatch, lambda: broken, after_seconds=6.0), DBAPIError)


@pytest.mark.parametrize(
    "failure",
    [
        AuditIntegrityError("tampered"),
        RuntimeError("unknown"),
        OSError("unknown"),
        # No driver error behind it: the text alone is no evidence of a wait.
        OperationalError("database is locked", None, Exception("no driver error")),
    ],
    ids=lambda failure: type(failure).__name__,
)
def test_any_other_failure_ends_the_run(postgres: Tier1Engine, monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    _assert_fatal(_beat_on_a_session(postgres, monkeypatch, lambda: failure, after_seconds=6.0), type(failure))


@pytest.fixture
def sqlite_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


def _leader(db: LandscapeDB, window_seconds: float) -> CoordinationToken:
    _seed_run(db.engine)
    return register_run_leader(
        RunCoordinationRepository(db.engine), run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=window_seconds
    )


@contextmanager
def _refusing(db: LandscapeDB, code: int) -> Iterator[None]:
    """Every BEGIN of this worker's engine is refused with the SQLite result ``code``."""

    def refuse(conn: Connection) -> None:
        cause = sqlite3.OperationalError("database is locked" if code == sqlite3.SQLITE_BUSY else "refused")
        cause.sqlite_errorcode = code
        raise OperationalError("BEGIN IMMEDIATE", None, cause)

    event.listen(db.engine, "begin", refuse, insert=True)
    try:
        yield
    finally:
        event.remove(db.engine, "begin", refuse)


@pytest.mark.parametrize(
    ("code", "unanswered"),
    [
        (sqlite3.SQLITE_BUSY, True),
        (sqlite3.SQLITE_IOERR, False),
        (sqlite3.SQLITE_CANTOPEN, False),
        (sqlite3.SQLITE_READONLY, False),
        (sqlite3.SQLITE_FULL, False),
        (sqlite3.SQLITE_CORRUPT, False),
    ],
)
def test_only_a_held_lock_is_unanswered_on_sqlite(sqlite_db: LandscapeDB, code: int, unanswered: bool) -> None:
    thread = RunHeartbeatThread(
        RunCoordinationRepository(sqlite_db.engine), member_token=_leader(sqlite_db, 80.0).membership, answered_beats=AnsweredBeats()
    )
    with _refusing(sqlite_db, code):
        thread._step_beat()
    if unanswered:
        assert thread._consecutive_busy == 1
        thread.check_and_raise()
    else:
        _assert_fatal(thread, OperationalError)


def test_an_error_without_a_result_code_is_reported_itself(sqlite_db: LandscapeDB) -> None:
    """Python's own checks raise a sqlite3 error that carries no SQLite result code."""
    thread = RunHeartbeatThread(
        RunCoordinationRepository(sqlite_db.engine), member_token=_leader(sqlite_db, 80.0).membership, answered_beats=AnsweredBeats()
    )

    def close_the_session(conn: Connection) -> None:
        driver = conn.connection.driver_connection
        assert isinstance(driver, sqlite3.Connection)
        driver.close()
        conn.exec_driver_sql("SELECT 1")

    event.listen(sqlite_db.engine, "begin", close_the_session, insert=True)
    try:
        thread._step_beat()
    finally:
        event.remove(sqlite_db.engine, "begin", close_the_session)
    _assert_fatal(thread, ProgrammingError)


def test_a_leader_replaced_after_unanswered_beats_writes_nothing_more_and_stops(tmp_path: Path, sqlite_db: LandscapeDB) -> None:
    window = 1.0
    token = _leader(sqlite_db, window)
    thread = RunHeartbeatThread(
        RunCoordinationRepository(sqlite_db.engine), member_token=token.membership, window_seconds=window, answered_beats=AnsweredBeats()
    )

    def authority() -> list[object]:
        with other.engine.connect() as conn:
            return [conn.execute(select(table)).all() for table in (runs_table, run_coordination_table, run_workers_table)]

    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as other:
        with _refusing(sqlite_db, sqlite3.SQLITE_BUSY):
            thread._step_beat()
            successor = None
            while successor is None:
                # Database time decides when the seat has lapsed.
                holder = RunCoordinationRepository(other.engine).seat_holder(run_id=RUN_ID)
                assert holder is not None
                if holder.seat_live:
                    thread._step_beat()
                    continue
                successor = RunCoordinationRepository(other.engine).acquire_run_leadership(
                    run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=80.0, entry_point="resume"
                )
            thread.check_and_raise()
        # The database answers the first leader again.
        before = authority()
        with (
            pytest.raises(RunLeadershipLostError),
            fenced_leader_transaction(sqlite_db.engine, token=token, window_seconds=window, verb="late"),
        ):
            pytest.fail("the replaced leader entered a leader transaction")
        with pytest.raises(RunMembershipLostError), fenced_member_transaction(sqlite_db.engine, member_token=token.membership, verb="late"):
            pytest.fail("the replaced leader entered a member transaction")
        thread._step_beat()
        with pytest.raises(RunWorkerEvictedError):
            thread.check_and_raise()
        assert authority() == before
        assert successor.leader_epoch == token.leader_epoch + 1
        with other.engine.connect() as conn:
            events = run_coordination_events_table.c
            late = conn.execute(
                select(events.event_type).where(events.worker_id == token.worker_id, events.event_type == "fence_refusal")
            ).all()
        assert len(late) == 3
