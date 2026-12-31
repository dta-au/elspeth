"""Make a Landscape engine fail a chosen statement with an error that SQLite itself made.

The error object is produced by SQLite (a second connection that meets a held
write lock, a database at its page limit, a file that is not a database) and
is then raised from the engine's own statement hook. SQLAlchemy wraps it and
reports it exactly as it would for a statement that the driver refused, so the
repositories, the classifier and the run's failure handler all see the real
thing at a moment the test chooses.
"""

from __future__ import annotations

import sqlite3
from copy import copy
from pathlib import Path
from typing import Literal

from sqlalchemy import Engine, event

type SqliteFault = Literal["busy", "full", "corrupt"]

# Transaction control is not a statement of the caller's unit: a refused BEGIN
# is asked again by the engine, so a fault there would never reach the run.
_CONTROL = ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE", "PRAGMA")


def real_sqlite_error(kind: SqliteFault, workdir: Path) -> sqlite3.Error:
    """Have SQLite raise the named error against a throwaway file, and return the error object."""
    workdir.mkdir(parents=True, exist_ok=True)
    path = workdir / f"fault-{kind}.db"
    if kind == "busy":
        holder = sqlite3.connect(path, timeout=0, isolation_level=None)
        waiter = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            holder.execute("BEGIN IMMEDIATE")
            try:
                waiter.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                return exc
        finally:
            waiter.close()
            holder.close()
    elif kind == "full":
        full = sqlite3.connect(path, isolation_level=None)
        try:
            full.execute("CREATE TABLE filler (body BLOB)")
            full.execute(f"PRAGMA max_page_count = {full.execute('PRAGMA page_count').fetchone()[0]}")
            try:
                full.execute("INSERT INTO filler VALUES (zeroblob(1048576))")
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_FULL
                return exc
        finally:
            full.close()
    else:
        path.write_bytes(b"this file is not a database " * 64)
        broken = sqlite3.connect(path, isolation_level=None)
        try:
            try:
                broken.execute("SELECT count(*) FROM sqlite_master")
            except sqlite3.DatabaseError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_NOTADB
                return exc
        finally:
            broken.close()
    raise AssertionError(f"SQLite did not raise the {kind} error")


class StatementFault:
    """Fail statements of one engine with a prepared driver error, from the moment a test arms it."""

    def __init__(self, engine: Engine, error: sqlite3.Error) -> None:
        self._error = error
        self._remaining: int | None = 0
        self.raised = 0
        event.listen(engine, "do_execute", self._on_execute)
        event.listen(engine, "do_execute_no_params", self._on_execute)
        event.listen(engine, "do_executemany", self._on_execute)

    def arm(self, statements: int | None = 1) -> None:
        """Fail the next ``statements`` data statements, or keep failing until disarmed for ``None``."""
        self._remaining = statements

    def disarm(self) -> None:
        self._remaining = 0

    def _on_execute(self, cursor: object, statement: str, *rest: object) -> bool:
        del cursor, rest
        if (self._remaining is None or self._remaining > 0) and not statement.lstrip().upper().startswith(_CONTROL):
            if self._remaining is not None:
                self._remaining -= 1
            self.raised += 1
            # A driver makes a new error for each statement. One object raised
            # twice would lose what was being handled when it was first raised.
            raise copy(self._error)
        return False


class HeldWriteLock:
    """Another connection that holds the write lock of a SQLite audit database until it is let go."""

    def __init__(self, database: Path) -> None:
        self._holder = sqlite3.connect(database, timeout=5, isolation_level=None, check_same_thread=False)

    def take(self) -> None:
        self._holder.execute("BEGIN IMMEDIATE")

    def let_go(self) -> None:
        if self._holder.in_transaction:
            self._holder.execute("ROLLBACK")

    def close(self) -> None:
        self._holder.close()
