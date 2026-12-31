from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import Connection, event


@dataclass
class _SQLiteWork:
    steps: int = 0


@contextmanager
def _sqlite_work(conn: Connection) -> Iterator[_SQLiteWork]:
    """Count executed VM instructions separately from statement preparation."""
    raw = conn.connection.driver_connection
    assert isinstance(raw, sqlite3.Connection)
    executing = False
    work = _SQLiteWork()

    def preparing(*args: object) -> None:
        nonlocal executing
        executing = False

    def started(query: str) -> None:
        nonlocal executing
        executing = True

    def tick() -> int:
        if executing:
            work.steps += 1
        return 0

    # SQLite can also call the progress handler while compiling SQL, which
    # varies with statement cache reuse. Trace starts after preparation.
    event.listen(conn, "before_cursor_execute", preparing)
    raw.set_trace_callback(started)
    raw.set_progress_handler(tick, 1)
    try:
        yield work
    finally:
        raw.set_progress_handler(None, 0)
        raw.set_trace_callback(None)
        event.remove(conn, "before_cursor_execute", preparing)
