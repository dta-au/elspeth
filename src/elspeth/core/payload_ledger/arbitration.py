"""Bounded scheduling around a complete payload acquisition or one purge batch.

The file lock and preference ticket are advisory. Every decision still needs
a fresh write transaction, caller authority and locked namespace validation.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from random import uniform
from threading import local
from time import monotonic, sleep
from types import TracebackType
from typing import Literal

from opentelemetry import metrics
from sqlalchemy import Connection, Engine, Insert, Update, select
from sqlalchemy.exc import DBAPIError, OperationalError

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_policy import ArbitrationLimits, OperationDeadline, RunPayloadPolicy, deadline_end
from elspeth.core.landscape.database import LandscapeDB, SQLiteBeginBusy, _shared_connection_lock, sqlite_busy_timeout, sqlite_result_code
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.held_locks import (
    HeldLockWait,
    LockWaitStopped,
    bound_server_waits,
    run_is_registered,
    stop_is_asked,
    wait_was_ended_in_server,
)
from elspeth.core.landscape.journal import defer_journal_delivery
from elspeth.core.landscape.refused_sessions import session_refused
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


class _StatementLimit(local):
    # The statement limit that this thread's latest PostgreSQL attempt set,
    # and when. A cancelled statement is that limit only after it has run out.
    seconds: float | None = None
    since: float = 0.0


_statement_limit = _StatementLimit()


def start_statement_limit(seconds: float | None) -> None:
    """Note the statement limit that this thread's transaction is about to set. Call it just before the SET."""
    _statement_limit.seconds, _statement_limit.since = seconds, monotonic()


# The server's timer and this clock are read at different moments.
_LIMIT_TOLERANCE_SECONDS = 0.05

logger = logging.getLogger(__name__)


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
    remaining = int((deadline_end(deadline) - monotonic()) * 1000)
    if remaining < 1:
        raise PayloadDeadlineError("payload arbitration deadline reached")
    return remaining


# Provisional until measured. The server starts the two timers at different
# moments, so limits one millisecond apart can end in either order.
_LOCK_MARGIN_MS = 100


def _set_local(conn: Connection, limits: ArbitrationLimits, deadline: float) -> None:
    """SET LOCAL reverts on transaction completion, including rollback."""
    remaining = _remaining_ms(deadline)
    if remaining < 2:
        raise PayloadDeadlineError("insufficient time for separate lock and statement budgets")
    if isinstance(deadline, OperationDeadline):
        # A statement at work is not cut short by what is left for waiting.
        statement = limits.statement_timeout_ms * deadline.statement_factor
    else:
        statement = min(limits.statement_timeout_ms, remaining)
    # A lock wait must end as a lock wait. When the deadline shortens the
    # statement limit, keep the lock limit clear of it where there is room.
    gap = _LOCK_MARGIN_MS if statement > 2 * _LOCK_MARGIN_MS else 1
    lock = min(limits.lock_timeout_ms, statement - gap, remaining)
    idle = limits.idle_timeout_ms
    start_statement_limit(statement / 1000)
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


def _contention(exc: DBAPIError, engine: Engine) -> bool:
    if engine.dialect.name == "sqlite":
        if isinstance(exc.orig, sqlite3.Error):
            # Another connection holds the lock. A plain SQLITE_LOCKED is a
            # conflict inside one connection, which no wait resolves.
            code = sqlite_result_code(exc.orig)
            return code & 0xFF == sqlite3.SQLITE_BUSY or code == sqlite3.SQLITE_LOCKED_SHAREDCACHE
        return False
    # Both supported PostgreSQL dialects expose these driver exception types.
    errors = engine.dialect.loaded_dbapi.errors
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


# "settle" is for a caller outside this package that settles an earlier entry in a transaction of its own.
type Phase = Literal["start", "claim", "seal", "abort", "settle", "check", "confirmation"]
type _Reason = Literal["lock", "deadlock", "serialization", "statement_timeout", "idle_timeout", "disconnect", "connect"]

# What is known about the ledger when a step's budget runs out. A write step
# that is repeated here has not sent its COMMIT, so it saved nothing. A seal or
# an abort follows a claim that was confirmed. A confirmation read decides a
# COMMIT that was sent: when the read runs out, the outcome is not known.
_SAVED: dict[Phase, str] = {
    "start": "This step saved nothing.",
    "claim": "This step saved nothing.",
    "settle": "This step saved nothing.",
    "check": "This step only reads.",
    "seal": "This step saved nothing. The claim before it is saved; its attempt stays pending until a takeover or a resume settles it.",
    "abort": "This step saved nothing. The claim before it is saved; its attempt stays pending until a takeover or a resume settles it.",
    "confirmation": "It is not known whether the step that this read confirms was saved. A resume checks it.",
}

# Provisional until measured: first pause, doubling to the longest pause, each
# shortened at random by up to half so that waiting writers do not move together.
_BACKOFF_FIRST_SECONDS = 0.05
_BACKOFF_LONGEST_SECONDS = 1.0
# Provisional until measured. An attempt needs time to open a session, set
# its limits and keep the lock limit clear of the statement limit. With less
# than this left, the rest of the budget is waited out and no attempt is started.
_SHORTEST_ATTEMPT_SECONDS = 0.25
# Losing is chance and not work, so a run at work is not ended by how long the
# attempts took: this many in a row are free, then the budget counts. A server
# that opens no session ("connect") is an outage and keeps the budget alone.
_FREE_LOSSES = 8
_LOSSES: frozenset[_Reason] = frozenset({"deadlock", "serialization", "idle_timeout", "disconnect"})
_HELD = "a lock in the Landscape database that a payload step needs"

# Operational counts only. The attributes come from the two closed sets above
# and never name a run, session, operation, attempt or digest.
_meter = metrics.get_meter(__name__)
_PHASE_WAITS: metrics.Counter = _meter.create_counter(
    "payload_ledger_phase_waits_total",
    description="Count of payload ledger transactions that ended on a lock wait, time limit or lost connection before commit",
)
_PHASE_RETRIES: metrics.Counter = _meter.create_counter(
    "payload_ledger_phase_retries_total",
    description="Count of payload ledger transactions repeated in a new transaction after such a wait",
)
_PHASE_EXHAUSTED: metrics.Counter = _meter.create_counter(
    "payload_ledger_phase_budget_exhausted_total",
    description="Count of payload ledger operations whose time budget ran out while waiting",
)


def transient_reason(exc: DBAPIError, engine: Engine) -> _Reason | None:
    """Name a failure that a new transaction can outlive.

    A caller that repeats its transaction must know that COMMIT was not sent.
    """
    cause = exc.orig
    if engine.dialect.name == "sqlite":
        if _contention(exc, engine):
            return "lock"
        # The WAL lock protocol gave up after its own retries. Nothing was written.
        protocol = isinstance(cause, sqlite3.Error) and sqlite_result_code(cause) & 0xFF == sqlite3.SQLITE_PROTOCOL
        return "lock" if protocol else None
    errors = engine.dialect.loaded_dbapi.errors
    if isinstance(cause, errors.LockNotAvailable):
        return "lock"
    if isinstance(cause, errors.DeadlockDetected):
        return "deadlock"
    if isinstance(cause, errors.SerializationFailure):
        return "serialization"
    if isinstance(cause, errors.IdleInTransactionSessionTimeout):
        return "idle_timeout"
    if isinstance(cause, errors.QueryCanceled) and wait_was_ended_in_server(engine):
        return "lock"
    # 57014 is also a cancellation by a user. It is the statement limit that
    # this thread's attempt set only when that limit has run out since it was
    # set; an earlier cancellation stays the original error.
    if isinstance(cause, errors.QueryCanceled):
        limit = _statement_limit.seconds
        ran_out = limit is not None and monotonic() - _statement_limit.since >= limit - _LIMIT_TOLERANCE_SECONDS
        return "statement_timeout" if cause.diag.sqlstate == "57014" and ran_out else None
    if exc.connection_invalidated:
        return "disconnect"
    return "connect" if session_refused(exc, engine) else None


def _database_label(db: LandscapeDB) -> str:
    """Name the database for an operator: dialect, host and database only, never a credential or a query option."""
    url = db.engine.url
    return f"{url.get_backend_name()} {url.host or 'local'} {url.database or 'memory'}"


@contextmanager
def _discard_after_transient(conn: Connection) -> Iterator[None]:
    """Close the PostgreSQL session of a failed attempt, so that a repeat starts on a new one."""
    try:
        yield
    except DBAPIError as exc:
        if conn.dialect.name == "postgresql" and not conn.invalidated and transient_reason(exc, conn.engine) is not None:
            conn.invalidate(exc)
        raise


@dataclass(slots=True)
class PhaseWaits:
    """The waits of one phase. After each failed attempt it decides whether another may start.

    A run that is at work waits for a held lock for as long as it is held.
    That time is added to the operation's deadline. The first eight attempts
    in a row that such a run loses to a deadlock or with its session do not
    count, however long each of them worked. A statement that reached its
    limit was at work, so the step is repeated with twice the limit for this
    operation alone, and its time does not count either. That holds outside a
    run at work too, and the doubling has no upper end. Every other reason,
    and a held lock or a lost attempt outside a run at work, uses the deadline
    up. Each attempt was a transaction of its own and has been rolled back, so
    no database lock is held between two attempts.
    """

    db: LandscapeDB
    deadline: float
    phase: Phase
    _pause: float = _BACKOFF_FIRST_SECONDS
    _failure: PayloadContentionError | DBAPIError | None = None
    _reason: _Reason = "lock"
    _attempts: int = 0
    _lost: int = 0
    _told: bool = False
    _since: float = field(default_factory=lambda: monotonic())
    _attempt_since: float = field(default_factory=lambda: monotonic())
    _held: HeldLockWait = field(init=False)

    def __post_init__(self) -> None:
        self._held = HeldLockWait(self.db.engine, _HELD)

    def __enter__(self) -> PhaseWaits:
        return self

    def __exit__(self, _type: type[BaseException] | None, _exc: BaseException | None, _traceback: TracebackType | None) -> None:
        self._held.over()

    def _exhausted(self, exc: PayloadDeadlineError | PayloadContentionError | DBAPIError) -> None:
        _PHASE_EXHAUSTED.add(1, {"phase": self.phase, "reason": self._reason})
        exc.add_note(
            f"The payload ledger waited {monotonic() - self._since:.0f} s over {self._attempts} attempts for the Landscape database "
            f"({_database_label(self.db)}) in its {self.phase} step; the last wait was: {self._reason}. {_SAVED[self.phase]} "
            "Check the database for long-held locks or heavy load, then resume the run with `elspeth resume`."
        )

    def _lock_is_held(self) -> bool:
        return self._reason == "lock" and self._held.goes_on()

    def _work_was_cut_off(self, deadline: OperationDeadline) -> bool:
        # A wait for one lock ends earlier, by the lock limit.
        reached = _statement_limit.seconds
        if self._reason != "statement_timeout" or reached is None:
            return False
        self._held.may_repeat()
        deadline.statement_factor *= 2
        logger.warning(
            "A statement of the payload ledger's %s step in the Landscape database (%s) reached its time limit of %g s. "
            "The step is repeated from its start, and each statement now has %g s. The database is slow or under heavy load.",
            self.phase,
            _database_label(self.db),
            reached,
            reached * 2,
        )
        return True

    def _is_a_free_loss(self) -> bool:
        if self._reason not in _LOSSES or self._lost == _FREE_LOSSES or not self._held.may_repeat():
            return False
        self._lost += 1
        self._tell()
        return True

    def _tell(self) -> None:
        """Say once for this step that it is repeated: a command line run exports no counters. No run or payload is named."""
        if self._told:
            return
        self._told = True
        logger.warning(
            "The payload ledger is waiting for the Landscape database (%s) in its %s step: %s. It repeats the step within its limits.",
            _database_label(self.db),
            self.phase,
            self._reason,
        )

    def _sleep(self, seconds: float) -> None:
        try:
            sleep(seconds)
        except KeyboardInterrupt:
            # As in a write: the second signal of a stop ends the wait only.
            if not self._held.interrupted():
                raise

    def absorb(self, exc: PayloadDeadlineError | PayloadContentionError | DBAPIError) -> None:
        """Return after a pause when another attempt may start. Otherwise raise the error that ends the phase.

        The caller must know that the failed attempt did not send COMMIT.
        """
        if isinstance(exc, PayloadDeadlineError):
            if self._failure is None:
                raise exc
            # The waits used the budget. Keep the deadline as the error and
            # name the last wait as its cause.
            self._exhausted(exc)
            raise exc from self._failure
        if isinstance(exc, DBAPIError):
            found = transient_reason(exc, self.db.engine)
            if found is None:
                raise exc
            self._reason = found
        else:
            # A deadlock ended with this transaction, so nobody holds that lock now.
            cause = exc.__cause__
            deadlock = isinstance(cause, DBAPIError) and transient_reason(cause, self.db.engine) == "deadlock"
            self._reason = "deadlock" if deadlock else "lock"
        self._failure = exc
        self._attempts += 1
        labels = {"phase": self.phase, "reason": self._reason}
        _PHASE_WAITS.add(1, labels)
        wait = self._pause * uniform(0.5, 1.0)
        self._pause = min(self._pause * 2, _BACKOFF_LONGEST_SECONDS)
        if isinstance(self.deadline, OperationDeadline) and (
            self._work_was_cut_off(self.deadline) or self._lock_is_held() or self._is_a_free_loss()
        ):
            self._sleep(wait)
            now = monotonic()
            self.deadline.extend(now - self._attempt_since)
            self._attempt_since = now
            _PHASE_RETRIES.add(1, labels)
            return
        if self._reason == "lock" and self._held.asks_once:
            # As in ``begin_write``: a stopped run that gave up waiting writes its end soon or not at all.
            self._exhausted(exc)
            raise exc
        self._tell()
        now = monotonic()
        remaining = deadline_end(self.deadline) - now
        needed = _SHORTEST_ATTEMPT_SECONDS
        if self._reason == "connect":
            # The driver's connect limit is not cut to the budget. The next
            # connect may take as long as this one, and must still fit.
            needed = max(needed, now - self._attempt_since)
        if remaining > 0:
            self._sleep(wait if remaining - wait >= needed else remaining)
        self._attempt_since = monotonic()
        if deadline_end(self.deadline) - self._attempt_since < needed:
            self._exhausted(exc)
            raise exc
        _PHASE_RETRIES.add(1, labels)


def repeat_while_held[T](db: LandscapeDB, step: Callable[[], T], *, policy: RunPayloadPolicy) -> T:
    """Run one step of a run's start, and again from its beginning while somebody else holds a lock that it needs.

    A step holds no lock between two attempts, and a failed one has saved
    nothing. A commit without an answer is not repeated: it ends as
    PayloadCommitUnknown. Outside a run the policy's time bounds the waits.
    """
    with PhaseWaits(db, policy.deadline(), "start") as waits:
        while True:
            try:
                return step()
            except (PayloadDeadlineError, PayloadContentionError, DBAPIError) as exc:
                try:
                    waits.absorb(exc)
                except (PayloadDeadlineError, PayloadContentionError, DBAPIError):
                    # A step that began after the stop has only its own limit.
                    if stop_is_asked(db.engine):
                        raise LockWaitStopped("Stopped while the start of the run waited for a held lock") from exc
                    raise


def is_repeated(engine: Engine, exc: DBAPIError) -> bool:
    """Whether the start of a run repeats a step that failed like this, so the error must reach it as it is."""
    return run_is_registered(engine) and transient_reason(exc, engine) is not None


@contextmanager
def start_transaction(db: LandscapeDB) -> Iterator[Connection]:
    """A write transaction of a run's start. Each wait for a lock ends within its limit, so that a stop is noticed.

    Its statements have no limit of the ledger, because some of them store the rows of all payloads.
    """
    with db.write_connection() as conn:
        # This thread's transaction sets no statement limit of its own.
        start_statement_limit(None)
        bound_server_waits(conn)
        yield conn


_CONFIRMATION = "elspeth_payload_confirmation_budget"


@dataclass(frozen=True, slots=True)
class _ConfirmationBudget:
    db: LandscapeDB
    limits: ArbitrationLimits
    deadline: float


@dataclass(slots=True)
class ConfirmationReader:
    """Fresh read transactions that decide one sent commit, within a budget of their own."""

    budget: _ConfirmationBudget
    _end: float | None = None

    def _deadline(self) -> float:
        # Start the budget at the first read, after the commit was sent.
        if self._end is None:
            budget = self.budget
            self._end = OperationDeadline(max(deadline_end(budget.deadline), monotonic() + budget.limits.confirmation_timeout_ms / 1000))
        return self._end

    def __call__(self) -> AbstractContextManager[Connection]:
        budget = self.budget
        return _transaction(budget.db, budget.limits, self._deadline(), read_only=True)

    def waits(self) -> PhaseWaits:
        """A read changes nothing, so a failed one may be repeated until it decides or its budget ends."""
        return PhaseWaits(self.budget.db, self._deadline(), "confirmation")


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
    return ConfirmationReader(budget)


@contextmanager
def _transaction(db: LandscapeDB, limits: ArbitrationLimits, deadline: float, *, read_only: bool = False) -> Iterator[Connection]:
    require_no_active_transaction(db.engine)
    remaining = _remaining_ms(deadline)
    lock = _shared_connection_lock(db.engine)
    if lock is not None and not lock.acquire(timeout=min(remaining, limits.lock_timeout_ms) / 1000):
        raise PayloadContentionError("payload shared connection busy")
    body_done = False
    # From BEGIN to the end of COMMIT the operation works. The time of a
    # transaction that failed counts, unless its caller decides otherwise.
    clock: OperationDeadline | None = None
    committed = False
    try:
        if read_only:
            context = db.read_only_connection()
        elif db.engine.dialect.name == "sqlite":
            context = db.write_connection(sqlite_busy_timeout_ms=lambda: min(limits.lock_timeout_ms, _remaining_ms(deadline)))
        else:
            context = db.write_connection()
        with (
            context as conn,
            _discard_after_transient(conn),
            sqlite_busy_timeout(conn, lambda: min(limits.lock_timeout_ms, _remaining_ms(deadline)))
            if read_only and conn.dialect.name == "sqlite"
            else nullcontext(),
        ):
            if isinstance(deadline, OperationDeadline):
                clock = deadline
                clock.start_work()
            if conn.dialect.name == "postgresql":
                _set_local(conn, limits, deadline)
            if not read_only:
                conn.execution_options(**{_CONFIRMATION: _ConfirmationBudget(db, limits, deadline)})
            _remaining_ms(deadline)
            yield conn
            if read_only:
                _remaining_ms(deadline)
            body_done = True
        committed = True
    except SQLiteBeginBusy as exc:
        raise PayloadContentionError("payload SQLite lock contention") from exc
    except OperationalError as exc:
        # Never turn an error at COMMIT into a retryable refusal.
        if body_done or not _contention(exc, db.engine):
            raise
        raise PayloadContentionError("payload database lock contention") from exc
    finally:
        if clock is not None:
            clock.end_work(spent=committed)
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
        self._recheck(conn, self.deadline)

    def _recheck(self, conn: Connection, deadline: float) -> None:
        self._require_active()
        if conn.engine is not self.db.engine:
            raise PayloadBindingError("Arbitration belongs to another Landscape")
        remaining = _remaining_ms(deadline)
        if conn.dialect.name == "postgresql" and remaining <= self.limits.lock_timeout_ms:
            _set_local(conn, self.limits, deadline)
        recheck_payload_binding(conn, self.binding)
        _remaining_ms(deadline)

    def completion_deadline(self) -> OperationDeadline:
        """When the seal or abort of a claim that has just committed must end.

        A claim that committed late leaves an attempt that only its seal or
        abort can settle, so these get a budget of their own from now. It
        never ends later than that budget after the scope's own deadline.
        """
        budget = self.limits.completion_timeout_ms / 1000
        end = deadline_end(self.deadline)
        return OperationDeadline(min(max(end, monotonic() + budget), end + budget))

    @contextmanager
    def transaction(
        self, *, before_binding: Callable[[Connection], None] | None = None, completing: float | None = None
    ) -> Iterator[Connection]:
        """Open one phase. Take the seat and holder before the namespace.

        ``completing`` is a value of :meth:`completion_deadline`.
        """
        self._require_active()
        deadline = self.deadline
        if completing is not None:
            if not isinstance(completing, float) or completing > deadline_end(deadline) + self.limits.completion_timeout_ms / 1000:
                raise PayloadLedgerError("Expected a completion deadline of this arbitration")
            deadline = max(deadline, completing, key=deadline_end)
        with _transaction(self.db, self.limits, deadline) as conn:
            if before_binding is not None:
                before_binding(conn)
            self._recheck(conn, deadline)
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
    if type(deadline) not in (OperationDeadline, float, int) or not math.isfinite(deadline):
        raise PayloadLedgerError("expected an absolute monotonic deadline")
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
    advisory_end = min(start + budget, deadline_end(deadline) - limits.lock_timeout_ms / 1000)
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
