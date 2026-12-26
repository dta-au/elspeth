"""Local durability and exact readback for stable payload operations.

Authority, DB-time decisions and the complete receipt identity belong to the
operation. The caller may use its result only after this context returns.
An unknown result never authorizes an effect or a retry of the old decision.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from threading import Lock

from sqlalchemy import Connection, Engine, event, func, or_
from sqlalchemy.engine import RootTransaction
from sqlalchemy.engine.interfaces import DBAPICursor
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB, _maybe_serialize_shared_connection, begin_write
from elspeth.core.landscape.lease_deadlines import install_deadline_guard, rollback_failed_commit
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.arbitration import (
    ArbitrationScope,
    ConfirmationReader,
    PayloadContentionError,
    PayloadDeadlineError,
    Phase,
    PhaseWaits,
    confirmation_reader,
)


class PayloadDurabilityError(PayloadLedgerError):
    """The transaction cannot provide the required commit guarantees."""


class PayloadCommitUnknown(PayloadDurabilityError):
    """A stable commit was attempted but its operation is unconfirmed."""


class PayloadRemovalRefused(PayloadDurabilityError):
    """The server accepts runs, but a payload removal on it could not be confirmed after a failover."""


class _CommitRoute(Enum):
    SQLITE_FULL = auto()
    POSTGRES_LOCAL = auto()
    AURORA_STORAGE = auto()
    UNQUALIFIED = auto()


# The commit profile, in the argument order of require_postgres_route. The last
# column recognises Aurora PostgreSQL. Its version function counts only in
# pg_catalog, where an ordinary role cannot create one. SQL cannot create a
# setting without a dot in its name. Both forms return a value on every server.
POSTGRES_DURABILITY_COLUMNS = (
    func.pg_catalog.current_setting("fsync").label("fsync"),
    func.pg_catalog.current_setting("full_page_writes").label("pages"),
    func.pg_catalog.current_setting("synchronous_commit").label("sync"),
    func.pg_catalog.current_setting("synchronous_standby_names").label("standbys"),
    func.pg_catalog.pg_is_in_recovery().label("recovery"),
    or_(
        func.pg_catalog.to_regprocedure("pg_catalog.aurora_version()").is_not(None),
        func.pg_catalog.current_setting("apg_enable_batch_mode_function_execution", True).is_not(None),
    ).label("aurora"),
)
# The same columns as one fixed statement, for a raw cursor and a session of its
# own. A test compiles the columns and requires exactly this text.
POSTGRES_DURABILITY_SQL = (
    "SELECT pg_catalog.current_setting('fsync') AS fsync, pg_catalog.current_setting('full_page_writes') AS pages, "
    "pg_catalog.current_setting('synchronous_commit') AS sync, "
    "pg_catalog.current_setting('synchronous_standby_names') AS standbys, pg_catalog.pg_is_in_recovery() AS recovery, "
    "pg_catalog.to_regprocedure('pg_catalog.aurora_version()') IS NOT NULL "
    "OR pg_catalog.current_setting('apg_enable_batch_mode_function_execution', true) IS NOT NULL AS aurora"
)
_SWITCH = ("on", "off")
_GUIDANCE = 'See docs/runbooks/database-maintenance.md, "Commit requirements".'
_COMMIT_LEVELS = ("on", "off", "local", "remote_write", "remote_apply")


def _shown(value: object, known: tuple[str, ...]) -> str:
    """Print a setting only when it is a known word. A server can report anything."""
    return value if isinstance(value, str) and value in known else "unrecognised"


def _flag(value: object, yes: str, no: str) -> str:
    if not isinstance(value, bool):
        return "unrecognised"
    return yes if value else no


def _refused_settings(fsync: object, pages: object, sync: object, standbys: object, recovery: object, aurora: object) -> list[str]:
    """Name every setting that leaves a commit unqualified on the recognised service.

    Aurora acknowledges a commit after its storage quorum has the log and never
    flushes data pages, so the local disk settings do not describe it. Every
    level but ``off`` flushes an ordinary primary's own log before the commit
    returns, whatever the standbys do. Standby names therefore decide neither.
    """
    refused = []
    if type(aurora) is not bool:
        refused.append("service=unrecognised (required: a recognised service)")
    if aurora is not True:
        if fsync != "on":
            refused.append(f"fsync={_shown(fsync, _SWITCH)} (required: on)")
        if pages != "on":
            refused.append(f"full_page_writes={_shown(pages, _SWITCH)} (required: on)")
    accepted = ("on",) if aurora is True else ("on", "local", "remote_apply", "remote_write")
    if sync not in accepted:
        refused.append(f"synchronous_commit={_shown(sync, _COMMIT_LEVELS)} (required: {' or '.join(accepted)})")
    if type(standbys) is not str:
        refused.append("synchronous_standby_names=unrecognised (required: text)")
    if recovery is not False:
        refused.append(f"in_recovery={_flag(recovery, 'true', 'false')} (required: false)")
    return refused


def _postgres_route(fsync: object, pages: object, sync: object, standbys: object, recovery: object, aurora: object) -> _CommitRoute:
    """Classify actual server settings by what the primary itself keeps."""
    if _refused_settings(fsync, pages, sync, standbys, recovery, aurora):
        return _CommitRoute.UNQUALIFIED
    return _CommitRoute.AURORA_STORAGE if aurora else _CommitRoute.POSTGRES_LOCAL


def _observed(fsync: object, pages: object, sync: object, standbys: object, recovery: object, aurora: object) -> str:
    names = _flag(bool(standbys), "set", "empty") if isinstance(standbys, str) else "unrecognised"
    return (
        f"Observed: service={_flag(aurora, 'aurora-postgresql', 'postgresql')}, fsync={_shown(fsync, _SWITCH)}, "
        f"full_page_writes={_shown(pages, _SWITCH)}, synchronous_commit={_shown(sync, _COMMIT_LEVELS)}, "
        f"synchronous_standby_names={names}, in_recovery={_flag(recovery, 'true', 'false')}."
    )


def require_postgres_route(fsync: object, pages: object, sync: object, standbys: object, recovery: object, aurora: object) -> _CommitRoute:
    """Require a durable route from POSTGRES_DURABILITY_SQL on the target transaction."""
    settings = (fsync, pages, sync, standbys, recovery, aurora)
    route = _postgres_route(*settings)
    if route is _CommitRoute.UNQUALIFIED:
        raise PayloadDurabilityError(
            f"Landscape database cannot confirm durable commits: {', '.join(_refused_settings(*settings))}. {_observed(*settings)} {_GUIDANCE}"
        )
    return route


def require_removal_route(conn: Connection) -> None:
    """Refuse a payload removal while an ordinary server names synchronous standbys.

    A removal cannot be undone. A cancelled standby wait still returns driver
    success, so a failover can lose the record that permitted it. This release
    has no verifier for the standby's copy. Every other write stays allowed.
    """
    if conn.dialect.name == "sqlite":
        return
    settings = conn.exec_driver_sql(POSTGRES_DURABILITY_SQL).one()
    if require_postgres_route(*settings) is _CommitRoute.POSTGRES_LOCAL and settings[3]:
        raise PayloadRemovalRefused(
            "Payload removal is refused while the Landscape database has synchronous standbys: synchronous_standby_names=set "
            f"(required: empty). {_observed(*settings)} {_GUIDANCE}"
        )


def postgres_commit_profile(conn: Connection) -> str:
    """Describe the accepted route for an operator, or raise the refusal that a write would raise."""
    settings = conn.exec_driver_sql(POSTGRES_DURABILITY_SQL).one()
    route = require_postgres_route(*settings)
    service = "Aurora PostgreSQL storage commits" if route is _CommitRoute.AURORA_STORAGE else "Locally durable PostgreSQL commits"
    return f"{service}. {_observed(*settings)}"


def require_postgres_cursor(cursor: DBAPICursor) -> None:
    """Check the exact route on a journal transaction using its own DBAPI cursor."""
    cursor.execute(POSTGRES_DURABILITY_SQL)
    settings = cursor.fetchone()
    if not isinstance(settings, tuple) or len(settings) != 6 or cursor.fetchone() is not None:
        raise PayloadDurabilityError("Expected exactly one PostgreSQL durability profile")
    require_postgres_route(*settings)


def _require_local(conn: Connection) -> _CommitRoute:
    driver = conn.connection.driver_connection
    if driver is None:
        raise PayloadDurabilityError("No physical connection for payload authority")
    if conn.dialect.name == "sqlite":
        sync = conn.exec_driver_sql("PRAGMA synchronous").scalar_one()
        if driver.in_transaction is not True or type(sync) is not int or sync != 2:
            raise PayloadDurabilityError("Payload authority requires SQLite synchronous=FULL")
        return _CommitRoute.SQLITE_FULL
    if conn.dialect.name == "postgresql":
        if driver.autocommit is not False:
            raise PayloadDurabilityError("Payload authority requires a PostgreSQL transaction")
        return require_postgres_route(*conn.exec_driver_sql(POSTGRES_DURABILITY_SQL).one())
    raise PayloadDurabilityError("Unqualified payload authority commit route")


@dataclass(slots=True)
class _Guard:
    transaction: RootTransaction
    route: _CommitRoute
    ready: bool = False
    dispatched: bool = False


_OPTION = "elspeth_payload_durability"
_IDLE = object()
_INSTALL_LOCK = Lock()


def _before_commit(conn: Connection) -> None:
    options = conn.get_execution_options()
    if _OPTION not in options or options[_OPTION] is _IDLE:
        return
    try:
        guard = options[_OPTION]
        if (
            not isinstance(guard, _Guard)
            or not guard.ready
            or guard.dispatched
            or conn.get_transaction() is not guard.transaction
            or conn.in_nested_transaction()
        ):
            raise PayloadDurabilityError("Expected the complete payload authority transaction")
        if _require_local(conn) is not guard.route:
            raise PayloadDurabilityError("Payload authority route changed before commit")
        if guard.route in (_CommitRoute.POSTGRES_LOCAL, _CommitRoute.AURORA_STORAGE):
            # This is the final statement, after journal work, issued deadline
            # checks and durability readback. Keep deciding SQL time-limited.
            conn.exec_driver_sql("SET LOCAL statement_timeout = '0ms'")
        guard.dispatched = True
    except BaseException:
        rollback_failed_commit(conn)
        raise


def install_durability_guard(engine: Engine) -> None:
    """Install once during Landscape setup, after journal and deadline hooks."""
    with _INSTALL_LOCK:
        if not event.contains(engine, "commit", _before_commit):
            event.listen(engine, "commit", _before_commit)


def _arm(engine: Engine, conn: Connection) -> _Guard:
    transaction = conn.get_transaction()
    options = conn.get_execution_options()
    if (
        conn.engine is not engine
        or transaction is None
        or not transaction.is_active
        or conn.in_nested_transaction()
        or WRITE_INTENT_OPTION not in options
        or options[WRITE_INTENT_OPTION] is not True
        or (_OPTION in options and options[_OPTION] is not _IDLE)
        or not event.contains(engine, "commit", _before_commit)
    ):
        raise PayloadDurabilityError("Expected a fresh payload authority write transaction")
    guard = _Guard(transaction, _require_local(conn))
    conn.execution_options(**{_OPTION: guard})
    return guard


def _confirm(
    engine: Engine,
    guard: _Guard,
    reader: Callable[[], AbstractContextManager[Connection]],
    confirm: Callable[[Connection], bool],
) -> None:
    read = False

    def observe(connection: Connection, cursor: DBAPICursor, statement: str, params: object, context: object, many: bool) -> None:
        nonlocal read
        if cursor.description is not None:
            read = True

    try:
        require_no_active_transaction(engine)
        # Only a read with a budget of its own is repeated. It changes nothing,
        # and the commit it decides is never sent again.
        waits = reader.waits() if isinstance(reader, ConfirmationReader) else None
        with nullcontext() if waits is None else waits:
            while True:
                read = False
                try:
                    with reader() as conn:
                        if conn.engine is not engine or conn.get_transaction() is guard.transaction:
                            raise PayloadDurabilityError("Expected an independent confirmation transaction")
                        if _require_local(conn) is not guard.route:
                            raise PayloadDurabilityError("Payload authority route changed during confirmation")
                        # Require an actual lookup on this new transaction. A cached
                        # success from the deciding transaction cannot acknowledge it.
                        event.listen(conn, "after_cursor_execute", observe)
                        try:
                            matched = confirm(conn) is True and read
                        finally:
                            event.remove(conn, "after_cursor_execute", observe)
                    break
                except (PayloadDeadlineError, PayloadContentionError, DBAPIError) as exc:
                    if waits is None:
                        raise
                    waits.absorb(exc)
    except PayloadDurabilityError as exc:
        # These messages print only known setting words, so an operator may read them.
        raise PayloadCommitUnknown(f"Payload authority confirmation unavailable: {exc}") from exc
    except Exception as exc:
        raise PayloadCommitUnknown("Payload authority confirmation unavailable") from exc
    if not matched:
        raise PayloadCommitUnknown("Exact payload authority operation not confirmed")


@contextmanager
def durable_transaction(
    db: LandscapeDB,
    *,
    confirm: Callable[[Connection], bool],
    transaction: Callable[[], AbstractContextManager[Connection]] | None = None,
) -> Iterator[Connection]:
    """Commit through an owned transaction and verify in a fresh read transaction.

    Supply the namespace arbitration opener when required. The readback
    callback must compare the full operation key, generation and disposition
    on the supplied connection. A disconnect can lose a successful reply.
    Never replay the body or turn a later journal failure into success.
    """
    opener = db.write_connection if transaction is None else transaction
    with _stable_write(db.engine, opener, db.read_only_connection, confirm, pair_budget=True) as conn:
        yield conn


def durable_phase[T](
    db: LandscapeDB,
    deadline: float,
    phase: Phase,
    *,
    transaction: Callable[[], AbstractContextManager[Connection]],
    body: Callable[[Connection], T],
    confirm: Callable[[Connection, T], bool],
) -> T:
    """Run one durable transaction, and again in a new one after a wait that came before its COMMIT.

    The transaction is opened here, so what is repeated is always one whole
    durable transaction: a failure at or after COMMIT is decided by
    ``confirm`` in a fresh read and is never repeated. ``body`` runs once per
    attempt on that attempt's connection, so an identifier that names the
    attempt is made inside it and returned; ``confirm`` receives what the
    body of the same attempt returned. Work that follows the commit, such as
    journal delivery, belongs after this call.
    """
    with PhaseWaits(db, deadline, phase) as waits:
        while True:
            try:
                return _attempt(db, transaction, body, confirm)
            except (PayloadDeadlineError, PayloadContentionError, DBAPIError) as exc:
                waits.absorb(exc)


def _attempt[T](
    db: LandscapeDB,
    transaction: Callable[[], AbstractContextManager[Connection]],
    ledger_step: Callable[[Connection], T],
    confirm: Callable[[Connection, T], bool],
) -> T:
    done: list[T] = []

    def committed(conn: Connection) -> bool:
        # A commit is sent only after the step returned.
        return confirm(conn, done[0])

    with durable_transaction(db, transaction=transaction, confirm=committed) as conn:
        done.append(ledger_step(conn))
    return done[0]


@contextmanager
def _stable_write(
    engine: Engine,
    opener: Callable[[], AbstractContextManager[Connection]],
    reader: Callable[[], AbstractContextManager[Connection]],
    confirm: Callable[[Connection], bool],
    *,
    pair_budget: bool = False,
) -> Iterator[Connection]:
    require_no_active_transaction(engine)
    guard = None
    try:
        with opener() as conn:
            if pair_budget:
                reader = confirmation_reader(conn, reader)
            guard = _arm(engine, conn)
            yield conn
            if conn.get_transaction() is not guard.transaction or conn.in_nested_transaction():
                raise PayloadDurabilityError("Payload authority transaction ended prematurely")
            guard.ready = True
    except Exception as exc:
        if guard is None or not guard.dispatched:
            raise
        if not isinstance(exc, DBAPIError) or not exc.connection_invalidated:
            raise PayloadCommitUnknown("Payload authority commit was not acknowledged") from exc
    if guard is None or not guard.dispatched:
        raise PayloadCommitUnknown("Payload authority commit not observed")
    _confirm(engine, guard, reader, confirm)


def _driver_busy(conn: Connection) -> bool:
    driver = conn.connection.driver_connection
    if driver is None:
        raise PayloadDurabilityError("No physical connection for the reserved handle")
    if conn.dialect.name == "sqlite":
        return driver.in_transaction is True
    if conn.dialect.name == "postgresql":
        return bool(driver.info.transaction_status)
    raise PayloadDurabilityError("Unsupported reserved connection")


def _require_idle(engine: Engine, conn: Connection) -> None:
    if (
        not isinstance(conn, Connection)
        or conn.engine is not engine
        or conn.closed
        or conn.invalidated
        or conn.get_transaction() is not None
        or _driver_busy(conn)
    ):
        raise PayloadDurabilityError("Expected a reserved idle connection on the exact Landscape engine")
    options = conn.get_execution_options()
    if _OPTION in options and options[_OPTION] is not _IDLE:
        raise PayloadDurabilityError("Reserved handle has an unresolved authority operation")


@contextmanager
def _reserved_transaction(engine: Engine, reserved: Connection, *, writing: bool) -> Iterator[Connection]:
    _require_idle(engine, reserved)
    options = reserved.get_execution_options()
    previous = WRITE_INTENT_OPTION in options and options[WRITE_INTENT_OPTION] is True
    reserved.execution_options(**{WRITE_INTENT_OPTION: writing})
    try:
        with reserved.begin():
            yield reserved
    finally:
        if not reserved.closed and not reserved.invalidated:
            # SQLAlchemy can deactivate a failed COMMIT while its driver
            # still owns the transaction. No pool check-in will reset it.
            if _driver_busy(reserved):
                rollback_failed_commit(reserved)
            reserved.execution_options(**{WRITE_INTENT_OPTION: previous, _OPTION: _IDLE})
            _require_idle(engine, reserved)


@contextmanager
def durable_engine_transaction(
    engine: Engine,
    *,
    confirm: Callable[[Connection], bool],
    reserved: Connection | None = None,
    arbitration: ArbitrationScope | None = None,
) -> Iterator[Connection]:
    """Stable engine-only leadership operation with optional reserved capacity.

    A reserved SQLAlchemy handle stays checked out across the write and the
    fresh confirmation transaction. Never borrow another pool slot on failure.
    """
    if reserved is not None:
        _require_idle(engine, reserved)
    require_no_active_transaction(engine)
    # Coordination repositories can own a standalone, configured Tier-1 engine.
    install_deadline_guard(engine)
    install_durability_guard(engine)

    if arbitration is not None:
        if reserved is not None or type(arbitration) is not ArbitrationScope:
            raise PayloadDurabilityError("Arbitration requires its own coordination transactions")
        # The scope bounds both shared-connection serialization and DB waits.
        # Retain the same durability guard and independent commit confirmation.
        with _stable_write(
            engine,
            partial(arbitration.coordination_transaction, engine),
            partial(arbitration.coordination_transaction, engine, read_only=True),
            confirm,
        ) as conn:
            yield conn
        return

    def writer() -> AbstractContextManager[Connection]:
        return begin_write(engine) if reserved is None else _reserved_transaction(engine, reserved, writing=True)

    @contextmanager
    def reader() -> Iterator[Connection]:
        if reserved is None:
            with engine.begin() as conn, _read_only(conn):
                yield conn
        else:
            with _reserved_transaction(engine, reserved, writing=False) as conn, _read_only(conn):
                yield conn

    with _maybe_serialize_shared_connection(engine), _stable_write(engine, writer, reader, confirm) as conn:
        yield conn


@contextmanager
def _read_only(conn: Connection) -> Iterator[None]:
    if conn.dialect.name == "postgresql":
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        yield
    elif conn.dialect.name == "sqlite":
        conn.exec_driver_sql("PRAGMA query_only = ON")
        try:
            yield
        finally:
            if not conn.invalidated:
                conn.exec_driver_sql("PRAGMA query_only = OFF")
    else:
        raise PayloadDurabilityError("Unsupported confirmation dialect")
