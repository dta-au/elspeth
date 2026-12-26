"""The lock waits of a run inside a PostgreSQL server, seen and ended from another session.

SQLite waits in the driver, which asks again and so can stop asking. A
PostgreSQL server keeps the statement until the lock is free: the thread that
sent it learns nothing before that, and no signal reaches it.
"""

from __future__ import annotations

import os
import re
from hashlib import sha256
from secrets import token_hex
from threading import Lock, current_thread, main_thread
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import Connection, Engine, event, text
from sqlalchemy.pool import ConnectionPoolEntry

__all__ = [
    "end_waits",
    "let_a_run_name_its_sessions",
    "longest_wait_of_run",
    "name_sessions",
    "sessions_of_the_main_thread",
    "waiting_sessions",
]

_NAMED = "elspeth_session_name"
_NAME_IT = "SELECT pg_catalog.set_config('application_name', %s, false)"

# The sessions of one kind that wait for a lock which any other session holds.
# Those that wait for each other only go on by themselves.
_WAITERS = """
SELECT a.pid, coalesce(extract(epoch FROM clock_timestamp() - min(l.waitstart)), 0)::float8 AS seconds
  FROM pg_catalog.pg_stat_activity AS a
  JOIN pg_catalog.pg_locks AS l ON l.pid = a.pid AND NOT l.granted
 WHERE a.datname = pg_catalog.current_database()
   AND"""
_AND_A_BLOCKER = """
   AND EXISTS (
       SELECT 1
         FROM unnest(pg_catalog.pg_blocking_pids(a.pid)) AS b(pid)
         LEFT JOIN pg_catalog.pg_stat_activity AS o ON o.pid = b.pid
        WHERE"""
_IS_ANOTHER = """ IS NOT TRUE)
 GROUP BY a.pid
"""
# To end a wait: those of one process. Another worker of the run is somebody else.
_WAITING = _WAITERS + " a.application_name = :name" + _AND_A_BLOCKER + " (o.application_name = :name)" + _IS_ANOTHER
# To tell a user of a wait: those of the run, in whatever process.
_RUN_WAITING = _WAITERS + " starts_with(a.application_name, :run)" + _AND_A_BLOCKER + " starts_with(o.application_name, :run)" + _IS_ANOTHER
_WHO_WAITS = "SELECT w.pid FROM (" + _WAITING + ") AS w"
_LONGEST_OF_RUN = "SELECT max(w.seconds) FROM (" + _RUN_WAITING + ") AS w"
# CASE keeps the order: of two conditions the planner may run the cancelling one first, and for every row.
_END = "SELECT count(*) FROM (" + _WAITING + ") AS w WHERE CASE WHEN w.seconds >= :at_least THEN pg_catalog.pg_cancel_backend(w.pid) END"

# One name in the server serves two questions. The part before the last colon
# is the same for every process of a run; the last part is this process.
_TOKEN = token_hex(16)
_LONGEST_RUN_ID = 63 - len("elspeth::") - 8  # PostgreSQL keeps 63 bytes of a name.


class _Sessions:
    """The name that the sessions of one engine have to have, once a run uses it, and which of them the main thread uses."""

    def __init__(self) -> None:
        self.name: str | None = None
        #: The number in the server of each session that the main thread has checked out, by the pool's entry.
        self.of_main_thread: dict[int, int] = {}


_SESSIONS: WeakKeyDictionary[Engine, _Sessions] = WeakKeyDictionary()
_GUARD = Lock()


def _this_process() -> str:
    # Its number is read at each use: a forked process has the same token.
    return sha256(f"{_TOKEN}:{os.getpid()}".encode()).hexdigest()[:8]


def _name_of_run(run_id: str) -> str:
    if len(run_id) > _LONGEST_RUN_ID or not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
        digest = sha256(run_id.encode()).hexdigest()[:12]
        run_id = f"{re.sub(r'[^A-Za-z0-9._-]', '_', run_id)[: _LONGEST_RUN_ID - 13]}-{digest}"
    return f"elspeth:{run_id}:"


def let_a_run_name_its_sessions(engine: Engine) -> None:
    """Prepare a PostgreSQL engine for :func:`name_sessions`. Call it once, before the engine connects."""
    if engine.dialect.name != "postgresql":
        return
    sessions = _Sessions()
    with _GUARD:
        _SESSIONS[engine] = sessions
    driver = engine.dialect.loaded_dbapi

    @event.listens_for(engine, "checkout")
    def name_the_session(connection: Any, record: ConnectionPoolEntry, _proxy: object) -> None:
        if current_thread() is main_thread():
            sessions.of_main_thread[id(record)] = connection.info.backend_pid
        # A session that was opened before the run began gets the name here too.
        if sessions.name is None or record.info.get(_NAMED) == sessions.name:
            return
        connection.autocommit = True
        try:
            with connection.cursor() as cursor:
                cursor.execute(_NAME_IT, (sessions.name,))
            record.info[_NAMED] = sessions.name
        except driver.Error:
            # Without the name nobody finds its waits, and it works as before. The next use asks for it again.
            pass
        finally:
            if not connection.closed:
                connection.autocommit = False

    @event.listens_for(engine, "checkin")
    def given_back(_connection: object, record: ConnectionPoolEntry) -> None:
        sessions.of_main_thread.pop(id(record), None)


def sessions_of_the_main_thread(engine: Engine) -> frozenset[int]:
    """The numbers in the server of the sessions that the main thread uses now. A signal interrupts no other thread."""
    with _GUARD:
        sessions = _SESSIONS.get(engine)
    return frozenset() if sessions is None else frozenset(tuple(sessions.of_main_thread.values()))


def name_sessions(engine: Engine, run_id: str) -> str | None:
    """Name the PostgreSQL sessions of a run, from the next use of each. Return the name, or None for another database."""
    with _GUARD:
        sessions = _SESSIONS.get(engine)
    if sessions is None:
        return None
    sessions.name = f"{_name_of_run(run_id)}{_this_process()}"
    return sessions.name


def waiting_sessions(conn: Connection, name: str) -> frozenset[int]:
    """The numbers in the server of the sessions of this name that wait for somebody else's lock."""
    return frozenset(conn.scalars(text(_WHO_WAITS), {"name": name}))


def longest_wait_of_run(conn: Connection, run_id: str) -> float | None:
    """For how many seconds a session of this run, in whatever process, has waited for a lock that is not the run's own."""
    seconds: float | None = conn.scalar(text(_LONGEST_OF_RUN), {"run": _name_of_run(run_id)})
    return seconds


def end_waits(conn: Connection, name: str, *, at_least: float) -> int:
    """Cancel each statement of these sessions that has waited this long. Its transaction then saves nothing."""
    ended: int = conn.execute(text(_END), {"name": name, "at_least": at_least}).scalar_one()
    return ended
