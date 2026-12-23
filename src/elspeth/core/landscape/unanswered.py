"""Whether the Landscape database gave no answer, judged with the engine that raised the error.

A database that did not answer (a held lock, a lost connection, a server
that opened no session, a pool with no free connection) says nothing about
the run that asked. This module names those errors for the one caller that
may then leave its run alone instead of recording it as failed. Everything
else is an answer and is not named: a full disk, a corrupt file, a refused
password, a constraint, a statement the server cancelled.

A database error object does not say which engine raised it, and a plugin
may hold an engine of its own (a database sink, for one). So an engine is
watched first: from then on each of its errors is recorded against it, and
only a recorded error is judged, with the dialect of its own engine.
"""

from __future__ import annotations

from threading import Lock
from typing import Literal
from weakref import WeakKeyDictionary

from sqlalchemy import Engine, event
from sqlalchemy.engine import ExceptionContext
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from elspeth.core.landscape.database import SQLiteBeginBusy
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.payload_ledger.arbitration import transient_reason
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown

type UnansweredReason = Literal[
    "lock", "deadlock", "serialization", "idle_timeout", "disconnect", "connect", "pool_timeout", "commit_unknown"
]

_LOCK = Lock()
# Identity only: an error object is recorded against the engine whose own
# error hook saw it raised. The entry goes when the error object does.
_RAISED_BY: WeakKeyDictionary[DBAPIError, Engine] = WeakKeyDictionary()


def _record_origin(context: ExceptionContext) -> None:
    raised = context.sqlalchemy_exception
    engine = context.engine
    if isinstance(raised, DBAPIError) and engine is not None:
        with _LOCK:
            _RAISED_BY[raised] = engine


def watch_engine_errors(engine: Engine) -> None:
    """Install once. From here on a database error of this engine is known to be this engine's."""
    with _LOCK:
        if not event.contains(engine, "handle_error", _record_origin):
            event.listen(engine, "handle_error", _record_origin)


def _database_reason(exc: SQLAlchemyError) -> UnansweredReason | None:
    if isinstance(exc, PoolTimeoutError):
        # Raised by a connection pool that had no free connection in time. It
        # carries no engine, so it is named for whichever pool raised it.
        return "pool_timeout"
    if not isinstance(exc, DBAPIError):
        return None
    with _LOCK:
        if exc not in _RAISED_BY:
            return None
        engine = _RAISED_BY[exc]
    reason = transient_reason(exc, engine)
    # ``transient_reason`` names a cancelled statement a statement timeout when
    # the limit that this thread's latest ledger attempt set has run out. That
    # note outlives the attempt, and a run-level statement sets no limit, so
    # for an error that reaches a run's end the name would be a guess.
    return None if reason is None or reason == "statement_timeout" else reason


def store_unanswered_reason(exc: BaseException) -> UnansweredReason | None:
    """Name why a watched Landscape database gave no answer, or None when ``exc`` is anything else.

    One hop only, by owned class:

    - a database error that a watched engine raised;
    - a ``LandscapeRecordError`` whose direct cause is such an error (the
      repositories wrap a failed statement once). ``LandscapePostCommitError``
      is not one: there the row was written;
    - ``SQLiteBeginBusy``: the write lock was not obtained, nothing ran;
    - ``PayloadCommitUnknown``: a commit was sent and its answer did not come.

    Longer chains are not walked. An error wrapped twice is not named.
    """
    if isinstance(exc, LandscapePostCommitError):
        return None
    if isinstance(exc, LandscapeRecordError):
        cause = exc.__cause__
        return _database_reason(cause) if isinstance(cause, SQLAlchemyError) else None
    if isinstance(exc, SQLiteBeginBusy):
        return "lock"
    if isinstance(exc, PayloadCommitUnknown):
        return "commit_unknown"
    if isinstance(exc, SQLAlchemyError):
        return _database_reason(exc)
    return None
