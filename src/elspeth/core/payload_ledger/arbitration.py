"""Bounded scheduling around a complete payload acquisition or one purge batch.

The file lock and preference ticket are advisory. Every decision still needs
a fresh write transaction, caller authority and locked namespace validation.
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import local
from time import monotonic, sleep

from sqlalchemy import Connection, Engine, Insert, Update, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_policy import ArbitrationLimits
from elspeth.core.landscape.database import LandscapeDB, SQLiteBeginBusy, _shared_connection_lock, sqlite_busy_timeout
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.journal import defer_journal_delivery
from elspeth.core.landscape.schema import payload_purge_intents_table as intents
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import liveness
from elspeth.core.payload_ledger.binding import PayloadBindingError, recheck_payload_binding
from elspeth.core.payload_ledger.liveness import LockMode, LockReport, NestedAcquisitionError, liveness_lock


class _Owner(local):
    # A copied Context cannot carry a live scope into a second thread or
    # reopen it after the file descriptor was released.
    active: object | None = None


_owner = _Owner()


class PayloadContentionError(PayloadLedgerError):
    """A database lock wait failed. Retry only in a fresh transaction."""


class PayloadDeadlineError(PayloadLedgerError):
    """The caller has no remaining time to start another decision."""


@dataclass(frozen=True, slots=True)
class PurgeTicket:
    namespace: str
    owner_id: str
    ticket: int


def _remaining_ms(deadline: float) -> int:
    remaining = int((deadline - monotonic()) * 1000)
    if remaining < 1:
        raise PayloadDeadlineError("payload arbitration deadline reached")
    return remaining


def _set_local(conn: Connection, limits: ArbitrationLimits, deadline: float) -> None:
    """SET LOCAL reverts on transaction completion, including rollback."""
    remaining = _remaining_ms(deadline)
    if remaining < 2:
        raise PayloadDeadlineError("insufficient time for separate lock and statement budgets")
    statement = min(limits.statement_timeout_ms, remaining)
    lock = min(limits.lock_timeout_ms, statement - 1)
    idle = limits.idle_timeout_ms
    conn.exec_driver_sql(f"SET LOCAL lock_timeout = '{lock}ms'")
    conn.exec_driver_sql(f"SET LOCAL statement_timeout = '{statement}ms'")
    conn.exec_driver_sql(f"SET LOCAL idle_in_transaction_session_timeout = '{idle}ms'")
    # A pg_settings scan enumerates the entire server configuration on every
    # acquisition. Read back just these three effective values. PostgreSQL may
    # display exact multiples in seconds, minutes, hours or days.
    actual = (
        conn.exec_driver_sql(
            "SELECT EXTRACT(EPOCH FROM pg_catalog.current_setting('lock_timeout')::pg_catalog.interval) * 1000, "
            "EXTRACT(EPOCH FROM pg_catalog.current_setting('statement_timeout')::pg_catalog.interval) * 1000, "
            "EXTRACT(EPOCH FROM pg_catalog.current_setting('idle_in_transaction_session_timeout')::pg_catalog.interval) * 1000"
        )
        .tuples()
        .one()
    )
    if actual != (lock, statement, idle):
        raise PayloadLedgerError("PostgreSQL arbitration budgets did not take effect")


def _contention(exc: OperationalError, db: LandscapeDB) -> bool:
    if db.engine.dialect.name == "sqlite":
        if isinstance(exc.orig, sqlite3.Error):
            return exc.orig.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        return False
    # Both supported PostgreSQL dialects expose these driver exception types.
    errors = db.engine.dialect.loaded_dbapi.errors
    if isinstance(exc.orig, (errors.LockNotAvailable, errors.DeadlockDetected)):
        return True
    if not isinstance(exc.orig, errors.QueryCanceled):
        return False
    # A queue can consume several per-lock budgets in one FOR UPDATE.
    # 57014 also covers user cancellation. Only recognise the server's
    # exact C-locale timeout and namespace row-lock diagnostics. Propagate
    # translated, missing or unfamiliar evidence as the original error.
    diag = exc.orig.diag
    return (
        diag.sqlstate == "57014"
        and diag.message_primary == "canceling statement due to statement timeout"
        and isinstance(diag.context, str)
        and re.fullmatch(r'while locking tuple \([0-9]+,[0-9]+\) in relation "payload_namespaces"', diag.context) is not None
    )


_CONFIRMATION = "elspeth_payload_confirmation_budget"


@dataclass(frozen=True, slots=True)
class _ConfirmationBudget:
    db: LandscapeDB
    limits: ArbitrationLimits
    deadline: float

    def reader(self) -> AbstractContextManager[Connection]:
        return _transaction(self.db, self.limits, self.deadline, read_only=True)


def confirmation_reader(
    writer: Connection, ordinary: Callable[[], AbstractContextManager[Connection]]
) -> Callable[[], AbstractContextManager[Connection]]:
    """Capture the actual writer's budget before the connection is returned."""
    options = writer.get_execution_options()
    if _CONFIRMATION not in options:
        return ordinary
    budget = options[_CONFIRMATION]
    if type(budget) is not _ConfirmationBudget or budget.db.engine is not writer.engine:
        raise PayloadBindingError("Invalid arbitration confirmation budget")
    return budget.reader


@contextmanager
def _transaction(db: LandscapeDB, limits: ArbitrationLimits, deadline: float, *, read_only: bool = False) -> Iterator[Connection]:
    require_no_active_transaction(db.engine)
    remaining = _remaining_ms(deadline)
    lock = _shared_connection_lock(db.engine)
    if lock is not None and not lock.acquire(timeout=min(remaining, limits.lock_timeout_ms) / 1000):
        raise PayloadContentionError("payload shared connection busy")
    body_done = False
    try:
        if read_only:
            context = db.read_only_connection()
        elif db.engine.dialect.name == "sqlite":
            context = db.write_connection(sqlite_busy_timeout_ms=lambda: min(limits.lock_timeout_ms, _remaining_ms(deadline)))
        else:
            context = db.write_connection()
        with (
            context as conn,
            sqlite_busy_timeout(conn, lambda: min(limits.lock_timeout_ms, _remaining_ms(deadline)))
            if read_only and conn.dialect.name == "sqlite"
            else nullcontext(),
        ):
            if conn.dialect.name == "postgresql":
                _set_local(conn, limits, deadline)
            if not read_only:
                conn.execution_options(**{_CONFIRMATION: _ConfirmationBudget(db, limits, deadline)})
            _remaining_ms(deadline)
            yield conn
            if read_only:
                _remaining_ms(deadline)
            body_done = True
    except SQLiteBeginBusy as exc:
        raise PayloadContentionError("payload SQLite lock contention") from exc
    except OperationalError as exc:
        # Never turn an error at COMMIT into a retryable refusal.
        if body_done or not _contention(exc, db):
            raise
        raise PayloadContentionError("payload database lock contention") from exc
    finally:
        if lock is not None:
            lock.release()


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _preference_remaining(conn: Connection, binding: PayloadBinding) -> float:
    expiry = conn.scalar(select(intents.c.expires_at).where(intents.c.namespace == binding.namespace))
    if expiry is None:
        return 0.0
    now = read_landscape_decision_time(conn)
    return max(0.0, (_utc(expiry) - now).total_seconds())


def _reserve_on(conn: Connection, binding: PayloadBinding, limits: ArbitrationLimits, owner_id: str) -> PurgeTicket | None:
    recheck_payload_binding(conn, binding)
    # The namespace lock serializes even the first insertion. Expired rows
    # retain their last ticket and cannot be replaced until cooldown ends.
    match = intents.c.namespace == binding.namespace
    previous = conn.execute(select(intents.c.ticket, intents.c.cooldown_until).where(match).with_for_update()).one_or_none()
    now = read_landscape_decision_time(conn)
    ticket = 1
    if previous is not None:
        if _utc(previous.cooldown_until) > now:
            return None
        ticket = previous.ticket + 1
    expires = now + timedelta(seconds=limits.preference_seconds)
    values = {
        "ticket": ticket,
        "owner_id": owner_id,
        "expires_at": expires,
        "cooldown_until": expires + timedelta(seconds=limits.cooldown_seconds),
    }
    statement: Insert | Update
    if previous is None:
        statement = intents.insert().values(namespace=binding.namespace, **values)
    else:
        statement = intents.update().where(match, intents.c.ticket == previous.ticket, intents.c.cooldown_until <= now).values(**values)
    saved = conn.execute(
        statement.returning(intents.c.ticket, intents.c.owner_id, intents.c.expires_at, intents.c.cooldown_until)
    ).one_or_none()
    if (
        saved is None
        or saved.ticket != ticket
        or saved.owner_id != owner_id
        or _utc(saved.expires_at) != expires
        or _utc(saved.cooldown_until) != values["cooldown_until"]
    ):
        raise PayloadLedgerError("purge preference ticket was not recorded")
    return PurgeTicket(binding.namespace, owner_id, ticket)


def _clear_on(conn: Connection, binding: PayloadBinding, ticket: PurgeTicket) -> None:
    recheck_payload_binding(conn, binding)
    now = read_landscape_decision_time(conn)
    conn.execute(
        intents.update()
        .where(
            intents.c.namespace == ticket.namespace,
            intents.c.owner_id == ticket.owner_id,
            intents.c.ticket == ticket.ticket,
            intents.c.expires_at > now,
        )
        .values(expires_at=now)
    )


@dataclass(frozen=True, slots=True)
class ArbitrationScope:
    db: LandscapeDB
    binding: PayloadBinding
    limits: ArbitrationLimits
    deadline: float
    lock_report: LockReport
    advisory_seconds: float
    ticket: PurgeTicket | None

    @property
    def batch_limit(self) -> int:
        return self.limits.batch_limit if self.lock_report.fallback is None else self.limits.fallback_batch_limit

    def _require_active(self) -> None:
        if _owner.active is not self or not liveness._active.get():
            raise PayloadLedgerError("inactive payload arbitration")

    @contextmanager
    def coordination_transaction(self, engine: Engine, *, read_only: bool = False) -> Iterator[Connection]:
        """Bound the seat owner's transaction without taking the namespace ahead of the seat."""
        self._require_active()
        if engine is not self.db.engine or self.lock_report.mode is not LockMode.EXCLUSIVE:
            raise PayloadBindingError("Reconciliation requires this Landscape's exclusive arbitration")
        with _transaction(self.db, self.limits, self.deadline, read_only=read_only) as conn:
            yield conn

    def recheck_on(self, conn: Connection) -> None:
        """Verify the binding after seat and holder waits, within the remaining budget."""
        self._require_active()
        if conn.engine is not self.db.engine:
            raise PayloadBindingError("Arbitration belongs to another Landscape")
        remaining = _remaining_ms(self.deadline)
        if conn.dialect.name == "postgresql" and remaining <= self.limits.lock_timeout_ms:
            _set_local(conn, self.limits, self.deadline)
        recheck_payload_binding(conn, self.binding)
        _remaining_ms(self.deadline)

    @contextmanager
    def transaction(self, *, before_binding: Callable[[Connection], None] | None = None) -> Iterator[Connection]:
        """Open one phase. Take the seat and holder before the namespace."""
        self._require_active()
        with _transaction(self.db, self.limits, self.deadline) as conn:
            if before_binding is not None:
                before_binding(conn)
            self.recheck_on(conn)
            yield conn


def require_arbitration_entry(db: LandscapeDB, binding: PayloadBinding) -> None:
    """Reject nested or unbound work before any checkout, including a purge preflight."""
    require_no_active_transaction(db.engine)
    if _owner.active is not None or liveness._active.get():
        raise NestedAcquisitionError("nested payload arbitration")
    if db.is_read_only or not isinstance(binding, PayloadBinding):
        raise PayloadBindingError("payload arbitration requires a writable bound store")


@contextmanager
def arbitrate(
    db: LandscapeDB,
    binding: PayloadBinding,
    mode: LockMode,
    *,
    limits: ArbitrationLimits,
    deadline: float,
    owner_id: str | None = None,
) -> Iterator[ArbitrationScope]:
    """Acquire once for all phases. Deadline is absolute monotonic time."""
    require_arbitration_entry(db, binding)
    if not isinstance(limits, ArbitrationLimits) or not isinstance(mode, LockMode):
        raise PayloadLedgerError("invalid payload arbitration inputs")
    if type(deadline) not in (float, int) or not math.isfinite(deadline):
        raise PayloadDeadlineError("expected an absolute monotonic deadline")
    if mode is LockMode.EXCLUSIVE:
        if type(owner_id) is not str or not 1 <= len(owner_id) <= 128 or "\x00" in owner_id:
            raise PayloadLedgerError("expected a purge preference owner")
    elif owner_id is not None:
        raise PayloadLedgerError("unexpected writer preference owner")

    _remaining_ms(deadline)
    # Commit outbox tickets normally, including the preference release. Drain
    # on an independent connection only after every arbitration resource exits.
    with defer_journal_delivery(db.engine), _window(db, binding, mode, limits, deadline, owner_id) as scope:
        yield scope


@contextmanager
def _window(
    db: LandscapeDB,
    binding: PayloadBinding,
    mode: LockMode,
    limits: ArbitrationLimits,
    deadline: float,
    owner_id: str | None,
) -> Iterator[ArbitrationScope]:
    start = monotonic()
    budget = limits.writer_advisory_seconds if mode is LockMode.SHARED else limits.purge_advisory_seconds
    # Preserve a DB lock window, even if the caller supplied a short deadline.
    advisory_end = min(start + budget, deadline - limits.lock_timeout_ms / 1000)
    ticket = None
    _owner.active = object()
    try:
        try:
            if owner_id is None:
                with _transaction(db, limits, advisory_end, read_only=True) as conn:
                    wait = _preference_remaining(conn, binding)
                delay = min(wait, advisory_end - monotonic())
                if delay > 0:
                    sleep(delay)
            else:
                with _transaction(db, limits, advisory_end) as conn:
                    ticket = _reserve_on(conn, binding, limits, owner_id)
        except (PayloadContentionError, PayloadDeadlineError):
            # A busy or expired scheduling attempt grants no authority.
            pass
        with liveness_lock(binding, mode, budget_seconds=max(0, advisory_end - monotonic())) as report:
            _remaining_ms(deadline)
            scope = ArbitrationScope(db, binding, limits, deadline, report, monotonic() - start, ticket)
            _owner.active = scope
            yield scope
        # On failure let the ticket expire. A second checkout could mask the
        # original error, including an unknown commit outcome.
        if ticket is not None:
            try:
                with _transaction(db, limits, deadline) as conn:
                    _clear_on(conn, binding, ticket)
            except (PayloadContentionError, PayloadDeadlineError):
                # Cleanup cannot renew or extend a ticket. It self-expires.
                pass
    finally:
        _owner.active = None
