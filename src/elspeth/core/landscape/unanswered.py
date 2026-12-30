"""Whether Landscape gave no answer or refused a write, judged with the engine that raised the error.

A database that did not answer (a held lock, a lost connection, a server
that opened no session, a pool with no free connection) says nothing about
the run that asked. This module names those errors for the one caller that
may then leave its run alone instead of recording it as failed. Everything
else is an answer. Only a write refusal can also leave a run for a successor.

A database error object does not say which engine raised it, and a plugin
may hold an engine of its own (a database sink, for one). So an engine is
watched first: from then on each of its errors is recorded against it, and
only a recorded error is judged, with the dialect of its own engine.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from threading import Lock
from typing import Literal
from weakref import WeakKeyDictionary

from sqlalchemy import Engine, event
from sqlalchemy.engine import ExceptionContext
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

import elspeth.contracts.errors as contract_errors
from elspeth.core.landscape.database import SQLiteBeginBusy, sqlite_result_code, sqlite_storage_is_away
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError, transient_reason
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown

type UnansweredReason = Literal[
    "lock", "deadlock", "serialization", "idle_timeout", "disconnect", "connect", "pool_timeout", "commit_unknown", "deadline"
]
type StoreDeferralReason = UnansweredReason | Literal["write_refused", "storage_away"]


def driver_refused_write(error: DBAPIError, engine: Engine) -> bool:
    """A full disk or a read-only transaction, by the driver's code alone."""
    if engine.dialect.name == "sqlite":
        # DBMOVED concerns the identity of the open file. Unknown extensions stay errors.
        return isinstance(error.orig, sqlite3.Error) and sqlite_result_code(error.orig) in {
            sqlite3.SQLITE_FULL,
            sqlite3.SQLITE_READONLY,
            sqlite3.SQLITE_READONLY_DIRECTORY,
            sqlite3.SQLITE_READONLY_RECOVERY,
            sqlite3.SQLITE_READONLY_ROLLBACK,
            sqlite3.SQLITE_READONLY_CANTLOCK,
            sqlite3.SQLITE_READONLY_CANTINIT,
        }
    if engine.dialect.name == "postgresql":
        errors = engine.dialect.loaded_dbapi.errors
        return isinstance(error.orig, (errors.DiskFull, errors.ReadOnlySqlTransaction))
    return False


_LOCK = Lock()
# Identity only: an error object is recorded against the engine whose own
# error hook saw it raised. The entry goes when the error object does.
_RAISED_BY: WeakKeyDictionary[DBAPIError, tuple[Engine, bool]] = WeakKeyDictionary()


def _record_origin(context: ExceptionContext, *, setup: bool = False) -> None:
    raised = context.sqlalchemy_exception
    engine = context.engine
    if isinstance(raised, DBAPIError) and engine is not None:
        with _LOCK:
            _RAISED_BY[raised] = (engine, not setup)


def record_write_refusal(ctx: ExceptionContext) -> None:
    _record_origin(ctx, setup=True)
    if ctx.sqlalchemy_exception is None and ctx.engine is not None and "landscape_descriptor" in ctx.engine.get_execution_options():
        import sqlcipher3

        original = ctx.original_exception
        if isinstance(original, sqlcipher3.OperationalError):
            cause = sqlite3.OperationalError(*original.args)
            cause.sqlite_errorcode = sqlite_result_code(original)
            # The class that plain SQLite raises here, so one handler meets both stores.
            error = OperationalError(ctx.statement, None, cause)
            # BEGIN keeps its driver error for the existing write-lock waiter.
            busy = ctx.statement != "BEGIN IMMEDIATE" and transient_reason(error, ctx.engine) == "lock"
            if busy or driver_refused_write(error, ctx.engine) or sqlite_storage_is_away(error, ctx.engine):
                with _LOCK:
                    _RAISED_BY[error] = (ctx.engine, event.contains(ctx.engine, "handle_error", _record_origin))
                raise error from original


def setup_store_origin(exc: BaseException) -> Engine | None:
    error = exc.__cause__ if type(exc) is LandscapeRecordError else exc
    if not isinstance(error, DBAPIError) or any(isinstance(e, contract_errors.TIER_1_ERRORS) for e in _linked_errors(exc)):
        return None
    with _LOCK:
        return _RAISED_BY[error][0] if error in _RAISED_BY else None


def watch_engine_errors(engine: Engine) -> None:
    """Install once. From here on a database error of this engine is known to be this engine's."""
    with _LOCK:
        if not event.contains(engine, "handle_error", _record_origin):
            event.listen(engine, "handle_error", _record_origin)


def _database_reason(exc: SQLAlchemyError) -> StoreDeferralReason | None:
    if isinstance(exc, PoolTimeoutError):
        # Raised by a connection pool that had no free connection in time. It
        # carries no engine, so it is named for whichever pool raised it.
        return "pool_timeout"
    if not isinstance(exc, DBAPIError):
        return None
    with _LOCK:
        if exc not in _RAISED_BY:
            return None
        engine, watched = _RAISED_BY[exc]
    if driver_refused_write(exc, engine):
        return "write_refused"
    if not watched:
        return None
    if sqlite_storage_is_away(exc, engine):
        return "storage_away"
    reason = transient_reason(exc, engine)
    # ``transient_reason`` names a cancelled statement a statement timeout when
    # the limit that this thread's latest ledger attempt set has run out. That
    # note outlives the attempt, and a run-level statement sets no limit, so
    # for an error that reaches a run's end the name would be a guess.
    return None if reason is None or reason == "statement_timeout" else reason


def _linked_errors(exc: BaseException) -> Iterator[BaseException]:
    """Every other error that ``exc`` leads to by cause, by context or as a member of a group, each once."""
    seen = {id(exc)}
    pending = [exc]
    while pending:
        current = pending.pop()
        members = current.exceptions if isinstance(current, BaseExceptionGroup) else ()
        for linked in (current.__cause__, current.__context__, *members):
            if linked is not None and id(linked) not in seen:
                seen.add(id(linked))
                pending.append(linked)
                yield linked


def store_unanswered_reason(exc: BaseException) -> UnansweredReason | None:
    """A write refusal is an answer. It never authorizes repeating a sink operation."""
    reason = store_deferral_reason(exc)
    if reason == "storage_away":
        return None
    return None if reason == "write_refused" else reason


def store_deferral_reason(exc: BaseException) -> StoreDeferralReason | None:
    """Name why a watched Landscape database leaves the run for another worker.

    ``exc`` itself is judged, never an error further down its chain. The rest
    of the chain can only refuse: an integrity finding that was being handled
    when the database went away is still a finding, so a Tier-1 error in the
    chain that is not itself the database not answering makes this None.
    """
    reason = _reason(exc)
    if reason is None:
        return None
    linked = {_reason(error) for error in _linked_errors(exc) if isinstance(error, contract_errors.TIER_1_ERRORS)}
    if None in linked:
        return None
    if "write_refused" in linked:
        return "write_refused"
    return "storage_away" if "storage_away" in linked else reason


def _reason(exc: BaseException) -> StoreDeferralReason | None:
    """Judge an error, or a group of errors that ended the work together.

    A group is named, by its first member, when each member is: the database
    gave no answer to several askers at once. One member that is an answer or
    a finding makes the whole group an answer.
    """
    if not isinstance(exc, BaseExceptionGroup):
        return _single_reason(exc)
    reasons = [_single_reason(member, in_group=True) for member in _members(exc)]
    if None in reasons:
        return None
    if "write_refused" in reasons:
        return "write_refused"
    return "storage_away" if "storage_away" in reasons else reasons[0]


def _members(group: BaseExceptionGroup) -> Iterator[BaseException]:
    for member in group.exceptions:
        if isinstance(member, BaseExceptionGroup):
            yield from _members(member)
        else:
            yield member


def _single_reason(exc: BaseException, *, in_group: bool = False) -> StoreDeferralReason | None:
    """Judge one error by its owned class. At most two wrappers are opened, each once and in this order:

    - an ``AuditIntegrityError``. While the database is still away the engine
      cannot record the first failure either, and raises that class from the
      second one. A subclass has a meaning of its own and is not opened here,
      nor is a second such wrapper;
    - a ``LandscapeRecordError``: the repositories wrap a failed statement or
      a failed payload step once. For ``LandscapePostCommitError`` the row was
      written before the database went away. A process that dies at that point
      leaves the same record, and a successor continues from it.

    Both are judged by their direct cause. A group may be that cause, but not
    below a member of another group: a cause can lead back to its own group.
    """
    if type(exc) is contract_errors.AuditIntegrityError:
        wrapped = exc.__cause__
        if wrapped is None or type(wrapped) is contract_errors.AuditIntegrityError:
            return None
        if isinstance(wrapped, BaseExceptionGroup):
            return None if in_group else _reason(wrapped)
        return _single_reason(wrapped, in_group=in_group)
    # Exact classes here too: another worker that owns an effect, or a row that
    # is not there, is an answer whatever it was raised from.
    if type(exc) in (LandscapeRecordError, LandscapePostCommitError):
        wrapped = exc.__cause__
        if isinstance(wrapped, BaseExceptionGroup):
            return None if in_group else _reason(wrapped)
        return None if wrapped is None else _unwrapped_reason(wrapped)
    return _unwrapped_reason(exc)


def _unwrapped_reason(exc: BaseException) -> StoreDeferralReason | None:
    """Judge an error that is no wrapper:

    - ``SQLiteBeginBusy``: the write lock was not obtained, nothing ran;
    - ``PayloadContentionError``: a step of the payload ledger, which lives in
      the same database, did not obtain its lock;
    - ``PayloadDeadlineError``: such a step used up its time. Time that ran
      out says nothing about the run, so no cause is asked for;
    - ``PayloadCommitUnknown``: a commit was sent and its answer did not come;
    - a database error that a watched engine raised.
    """
    if isinstance(exc, SQLiteBeginBusy | PayloadContentionError):
        return "lock"
    if isinstance(exc, PayloadDeadlineError):
        return "deadline"
    if isinstance(exc, PayloadCommitUnknown):
        return "commit_unknown"
    if isinstance(exc, SQLAlchemyError):
        return _database_reason(exc)
    return None
