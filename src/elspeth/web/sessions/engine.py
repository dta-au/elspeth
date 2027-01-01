"""Session database engine factory.

Centralizes session engine construction so PRAGMA invariants — chiefly
``foreign_keys=ON``, WAL journal mode, and ``busy_timeout=5000`` —
cannot be bypassed by accident. Every caller that needs a session engine
MUST use ``create_session_engine()``. Bare ``sqlalchemy.create_engine``
calls that target the sessions DB are forbidden and caught by CI lint.

The sessions database is Tier 1 ("our data"); silent FK non-enforcement
or absent WAL mode is a Tier 1 integrity / availability failure, not a
warning, so the factory also asserts both PRAGMAs took effect on first
connect and refuses to return an engine that does not meet production
guarantees on SQLite.

PRAGMA discipline mirrors ``core/landscape/database.py:_configure_sqlite``:
both Tier 1 databases (Landscape and session) use the same WAL + FK +
busy_timeout + synchronous=FULL settings.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import MethodType
from typing import Any
from urllib.parse import quote

from sqlalchemy import ColumnElement, Engine, create_engine, event, func, text
from sqlalchemy.engine import Connection
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.pool import ConnectionPoolEntry

from elspeth.contracts.database_url import parse_database_url
from elspeth.contracts.url import require_sqlite_filename
from elspeth.core.landscape.connection_keepalive import keep_connections_alive
from elspeth.core.landscape.unanswered import record_write_refusal
from elspeth.core.sqlite_files import create_private_sqlite_file
from elspeth.core.sqlite_inspection import static_sqlite_read

_SESSION_WRITE_INTENT_OPTION = "elspeth_session_write_intent"

# SQLite's built-in ``lower()`` folds ASCII only, so ``lower('Élodie')`` keeps
# its capital and a case-insensitive search for the name as displayed finds
# nothing. Every SQLite session connection carries this Unicode-aware
# replacement under its OWN name: redefining ``lower`` itself would change the
# meaning of any expression already stored in the schema.
# The name is spelled again in ``session_unicode_lower``: SQLAlchemy names a
# function by attribute, and this tree does not reach attributes dynamically.
_SQLITE_UNICODE_LOWER = "elspeth_unicode_lower"


def _unicode_lower(value: str | None) -> str | None:
    return None if value is None else value.lower()


def session_unicode_lower(engine: Engine) -> Callable[..., ColumnElement[str]]:
    """The SQL ``lower`` that folds what Python's ``str.lower`` folds, on this engine's dialect."""
    if engine.dialect.name == "sqlite":
        lowered: Callable[..., ColumnElement[str]] = func.elspeth_unicode_lower
        return lowered
    return func.lower


def create_session_engine(url: str, *, read_only: bool = False, **kwargs: Any) -> Engine:
    """Build an engine for the sessions DB with PRAGMA discipline wired in.

    For SQLite engines, registers a ``connect`` event listener that runs
    the production PRAGMA block on every new DBAPI connection, then opens
    a probe connection to assert the PRAGMAs actually took effect:

    - ``foreign_keys=ON`` — Tier 1 referential integrity.
    - ``journal_mode=WAL`` — concurrent-read tolerance under writer load.
    - ``synchronous=FULL`` — WAL keeps the database consistent after a crash.
      FULL also syncs acknowledged commits so they survive power loss on
      storage that honours sync requests.
    - ``busy_timeout=5000`` — survive transient contention without
      raising ``SQLITE_BUSY`` to the application layer.

    Raises ``RuntimeError`` if SQLite rejects FK enforcement, WAL mode on a
    writable file database, or full sync on a writable connection.

    The WAL probe is gated to file-backed DBs because SQLite's
    ``:memory:`` databases cannot enter WAL — they report
    ``journal_mode='memory'``. The connect listener still issues the
    PRAGMA (SQLite silently ignores it), so the production behaviour is
    identical; only the assertion is skipped for in-memory test DBs.

    PostgreSQL connections use the same TCP keepalives as Landscape.
    Values in the URL or connect arguments take precedence.

    Parameters
    ----------
    url:
        SQLAlchemy URL for the sessions database.
    **kwargs:
        Forwarded to ``sqlalchemy.create_engine`` (e.g. ``poolclass``,
        ``connect_args``).
    """
    parsed = parse_database_url(url)
    require_sqlite_filename(parsed)
    if read_only:
        if parsed.get_backend_name() != "sqlite" or parsed.database in (None, ":memory:"):
            raise ValueError("read_only session admission requires a file-backed SQLite database")
        assert parsed.database is not None
        if parsed.database.startswith("file:") or parsed.query:
            raise ValueError("read_only session admission requires a plain SQLite file URL")
        query = {"mode": "ro", "uri": "true"}
        if static_sqlite_read(Path(parsed.database)):
            query["immutable"] = "1"
        parsed = parsed.set(
            database=f"file:{quote(str(Path(parsed.database).absolute()), safe='/')}",
            query=query,
        )
    if not read_only and parsed.get_backend_name() == "sqlite" and parsed.database not in (None, ":memory:"):
        assert parsed.database is not None
        if parsed.database.startswith("file:") or parsed.query:
            raise ValueError("Session database admission requires a plain SQLite file URL; preserve existing stores")
        if Path(parsed.database).is_symlink():
            raise ValueError("Session database target must not be a symlink; preserve existing stores")
        if Path(parsed.database).exists():
            from elspeth.web.schema_probe import SchemaState, probe_session_schema
            from elspeth.web.sessions.schema import explain_non_current_schema

            admission_engine = create_session_engine(url, read_only=True)
            try:
                if probe_session_schema(admission_engine) not in (SchemaState.CURRENT, SchemaState.MISSING):
                    explain_non_current_schema(admission_engine)
            finally:
                admission_engine.dispose()
    engine = create_engine(parsed, hide_parameters=True, **kwargs)

    try:
        event.listen(engine, "handle_error", record_write_refusal)
        if engine.dialect.name != "sqlite":
            keep_connections_alive(engine)
            return engine

        @event.listens_for(engine, "connect")
        def _configure_sqlite_session(
            dbapi_conn: DBAPIConnection,
            _record: ConnectionPoolEntry,  # unused
        ) -> None:
            cursor = dbapi_conn.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                if read_only:
                    cursor.execute("PRAGMA query_only=ON")
                else:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=FULL")
                cursor.execute("PRAGMA busy_timeout=5000")
            finally:
                cursor.close()
            # Take manual control of transaction starts so SQLAlchemy's begin
            # event below is the only BEGIN source. Without this pysqlite can emit
            # its own deferred BEGIN before the first DML statement, preserving the
            # read-then-write lock-upgrade race this engine is meant to close.
            dbapi_conn.isolation_level = None
            dbapi_conn.create_function(_SQLITE_UNICODE_LOWER, 1, _unicode_lower, deterministic=True)

        @event.listens_for(engine, "begin")
        def _begin_immediate(conn: Connection) -> None:
            if conn.dialect.name != "sqlite":
                return
            execution_options = conn.get_execution_options()
            if _SESSION_WRITE_INTENT_OPTION in execution_options and execution_options[_SESSION_WRITE_INTENT_OPTION]:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                conn.exec_driver_sql("BEGIN")

        @contextmanager
        def _begin_session_write(self: Engine) -> Iterator[Connection]:
            # SQLAlchemy's begin event does not distinguish explicit
            # engine.begin() from autobegin on a plain engine.connect().execute().
            # Mark only the explicit session write transaction as IMMEDIATE so
            # bare read connections keep the lock-free deferred BEGIN path.
            with self.connect() as conn:
                write_conn = conn.execution_options(**{_SESSION_WRITE_INTENT_OPTION: True})
                with write_conn.begin():
                    yield write_conn

        engine.begin = MethodType(_begin_session_write, engine)  # type: ignore[method-assign]

        # Startup probe. On QueuePool this connection is a fresh checkout
        # whose ``connect`` listener just ran, so reading the PRAGMAs here
        # genuinely validates that the listener took effect for newly
        # pooled connections. On StaticPool (the test configuration) the
        # same single connection is reused for every checkout, so this
        # probe is tautologically true — but it is still the canonical
        # failure site if the listener is ever deleted, reordered, or
        # shadowed by a subclass, and the cost is three trivial queries at
        # process start. Removing it "because tests don't need it" would
        # silently weaken production's Tier 1 guarantee, so do not.
        create_private_sqlite_file(parsed)
        with engine.connect() as conn:
            foreign_keys = conn.execute(text("PRAGMA foreign_keys")).scalar_one()
            journal_mode = conn.execute(text("PRAGMA journal_mode")).scalar_one()
            synchronous = conn.execute(text("PRAGMA synchronous")).scalar_one() if not read_only else None
        if foreign_keys != 1:
            raise RuntimeError(
                "Session engine rejected PRAGMA foreign_keys=ON "
                f"(got {foreign_keys!r}). Refusing to start — Tier 1 integrity requires "
                f"foreign-key enforcement on SQLite."
            )
        if not read_only and synchronous != 2:
            raise RuntimeError(
                "Session engine rejected PRAGMA synchronous=FULL "
                f"(got {synchronous!r}). Refusing to start — writable SQLite connections require full sync."
            )
        # WAL mode is meaningless on ``:memory:`` databases — SQLite reports
        # ``journal_mode='memory'`` and there is no on-disk file to journal
        # against. Skip the WAL assertion for in-memory DBs so the
        # production listener can be unit-tested with the cheap ``:memory:``
        # fixture without producing a spurious "WAL refused" crash. File-
        # backed DBs (the production deployment shape) still trip the
        # assertion.
        db_path = engine.url.database
        is_memory_db = db_path is None or db_path == ":memory:"
        if not read_only and not is_memory_db and journal_mode != "wal":
            raise RuntimeError(
                "Session engine did not enter WAL mode "
                f"(got {journal_mode!r}). Refusing to start — production requires WAL "
                f"for concurrent read/write tolerance under the Phase 5b session DB "
                f"workload."
            )
    except BaseException:
        engine.dispose()
        raise

    return engine
