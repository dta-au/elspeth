"""Let both ends of a PostgreSQL connection notice that the machine at the other end is gone.

A machine that disappears closes no connection. PostgreSQL then keeps the
locks of its open transaction, and a client waits for an answer, until TCP
gives the connection up. The usual defaults of an operating system take more
than two hours for that. A peer that is alive but slow answers the probes in
its kernel, so it is not cut off, however long its transaction takes.
"""

from __future__ import annotations

from typing import Any, TypedDict

from sqlalchemy import Engine, event

# An idle connection is given up after 30 + 3 x 10 = 60 seconds without any
# answer. That is shorter than the 80 seconds of the run liveness window, so
# the lock of a holder that is gone is free before its run may be taken over.
# The session store uses the same probes because its default 30-second
# operation lease can expire while a transaction still holds the session lock.
# A network that is away for less than about 50 seconds does no harm.
KEEPALIVE_IDLE_SECONDS = 30
KEEPALIVE_INTERVAL_SECONDS = 10
KEEPALIVE_PROBES = 3

_ASK_THE_SERVER = (
    "SELECT pg_catalog.set_config('tcp_keepalives_idle', %s, false), "
    "pg_catalog.set_config('tcp_keepalives_interval', %s, false), "
    "pg_catalog.set_config('tcp_keepalives_count', %s, false)"
)


class _ConnectOptions(TypedDict, total=False):
    """The connect options that are set here. The others pass through unread."""

    keepalives_idle: int | str
    keepalives_interval: int | str
    keepalives_count: int | str


def keep_connections_alive(engine: Engine) -> None:
    """Probe a silent peer from both ends of each PostgreSQL connection of ``engine``.

    A value that the database URL or the connect arguments already give wins,
    for the server's end too. ``keepalives=0`` leaves both ends alone.
    """
    if engine.dialect.name != "postgresql":
        return
    driver = engine.dialect.loaded_dbapi

    @event.listens_for(engine, "do_connect")
    def probe_the_server(_dialect: object, _record: object, _args: object, options: _ConnectOptions) -> None:
        options.setdefault("keepalives_idle", KEEPALIVE_IDLE_SECONDS)
        options.setdefault("keepalives_interval", KEEPALIVE_INTERVAL_SECONDS)
        options.setdefault("keepalives_count", KEEPALIVE_PROBES)

    @event.listens_for(engine, "connect")
    def ask_to_be_probed(connection: Any, _record: object) -> None:
        # libpq reports what this connection was opened with.
        info = connection.info
        used: dict[str, str] = info.dsn_parameters if engine.dialect.driver == "psycopg2" else info.get_parameters()
        if used.get("keepalives") == "0" or "tcp_keepalives_" in used.get("options", ""):
            return
        # An engine opened with isolation_level="AUTOCOMMIT" has set this already.
        autocommit = connection.autocommit
        connection.autocommit = True
        try:
            with connection.cursor() as cursor:
                cursor.execute(_ASK_THE_SERVER, (used["keepalives_idle"], used["keepalives_interval"], used["keepalives_count"]))
        except driver.Error:
            # A pooler or a server that refuses the setting is still usable:
            # only the server's end keeps its own values. If the connection
            # was lost, its first statement reports that.
            pass
        finally:
            if not connection.closed:
                connection.autocommit = autocommit
