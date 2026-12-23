"""Whether a PostgreSQL server opened no session before it judged a credential.

That is a host that does not answer or resolve, a refused connection, and a
server that is starting, stopping or recovering: a new session may succeed
later. An answer that follows the password exchange (a wrong password, an
unknown database, a connection limit of the role or the database) is
definite. A server that has no free connection slot at all says so before
it asks for a password: that is a wait. Neither driver gives a connect
error a SQLSTATE, so the state of the connection that failed decides, never
the message.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypedDict

from sqlalchemy import Engine, event
from sqlalchemy.exc import DBAPIError


class SessionNotOpened(Exception):
    """Set as the cause of a psycopg2 connect error that came before a credential was judged."""


class _ConnectOptions(TypedDict, total=False):
    """The one option of a psycopg2 connect that is set here; the others pass through unread."""

    connection_factory: Callable[..., Any]


def _unjudged(link: Any) -> bool:
    """``link`` is the failed connection as psycopg or psycopg2 reports it. Both ask libpq."""
    return link.backend_pid == 0 and not link.used_password and not link.needs_password


def report_refused_sessions(engine: Engine) -> None:
    """Let ``session_refused`` judge a failed connect of this engine. psycopg needs no help.

    A psycopg2 error does not carry the connection that failed, so its state
    is read here, while that connection still exists.
    """
    if engine.dialect.driver != "psycopg2":
        return
    driver = engine.dialect.loaded_dbapi

    def connect(dsn: str, **options: Any) -> Any:
        link = driver.extensions.connection.__new__(driver.extensions.connection)
        try:
            link.__init__(dsn, **options)
        except driver.OperationalError as exc:
            if _unjudged(link.info):
                raise exc from SessionNotOpened()
            raise
        return link

    @event.listens_for(engine, "do_connect")
    def report(_dialect: object, _record: object, _args: object, options: _ConnectOptions) -> None:
        options.setdefault("connection_factory", connect)


def session_refused(exc: DBAPIError, engine: Engine) -> bool:
    """Whether ``exc`` is a connect that ended before a server judged a credential."""
    dialect = engine.dialect
    cause = exc.orig
    if exc.statement is not None or not isinstance(cause, dialect.loaded_dbapi.OperationalError):
        return False
    if dialect.driver == "psycopg2":
        return isinstance(cause.__cause__, SessionNotOpened)
    # An error at COMMIT has no statement either, but there the server's
    # answer has a SQLSTATE. Without a connection the host did not resolve or
    # did not answer in time.
    return cause.sqlstate is None and (cause.pgconn is None or _unjudged(cause.pgconn))
