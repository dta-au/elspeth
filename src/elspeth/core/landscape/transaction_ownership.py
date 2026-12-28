"""Refuse payload admission inside a transaction on its own Landscape engine."""

from __future__ import annotations

from threading import local
from typing import Any
from weakref import WeakSet

from sqlalchemy import Connection, Engine, event
from sqlalchemy.pool import StaticPool

_OWNER_KEY = "elspeth_transaction_owner"


class _ThreadTransactions(local):
    """A copied context in an independent worker does not inherit sync connections."""

    def __init__(self) -> None:
        self.owner = object()
        self.connections: WeakSet[Connection] = WeakSet()


_transactions = _ThreadTransactions()


def _observe_begin(connection: Connection) -> None:
    # SQLite StaticPool handles share one physical transaction and one
    # info dictionary. A second BEGIN cannot take it over, even while the
    # original SQLAlchemy begin/commit callbacks are still running.
    if isinstance(connection.engine.pool, StaticPool) and connection.dialect.name == "sqlite":
        driver: Any = connection.connection.dbapi_connection
        if driver.in_transaction is True:
            return
    # An idle connection may move to another worker before its next begin.
    connection.info[_OWNER_KEY] = _transactions.owner
    _transactions.connections.add(connection)


def install_transaction_ownership(engine: Engine) -> None:
    """Install once during Landscape construction, before handing out connections."""
    if not event.contains(engine, "begin", _observe_begin):
        event.listen(engine, "begin", _observe_begin)


def _active(connection: Connection) -> bool:
    # Accessing connection.connection on an invalidated handle can reconnect.
    if connection.closed or connection.invalidated:
        return False
    proxy = connection.connection
    driver: Any = proxy.dbapi_connection
    if driver is None or _OWNER_KEY not in proxy.info or proxy.info[_OWNER_KEY] is not _transactions.owner:
        return False
    if connection.in_transaction():
        return True

    # SQLAlchemy deactivates the root even when a commit failed before the
    # physical transaction ended. Neither observation issues SQL.
    if connection.dialect.name == "sqlite":
        return driver.in_transaction is True
    if connection.dialect.name == "postgresql":
        # Both psycopg drivers expose the libpq transaction status (IDLE = 0).
        return bool(driver.info.transaction_status)
    raise NotImplementedError(f"Unsupported Landscape transaction dialect {connection.dialect.name!r}")


def require_no_active_transaction(engine: Engine) -> None:
    """Call before any advisory hint, cache lookup, lock or checkout.

    SQLAlchemy commit and rollback events run before physical completion.
    Check the live handles at admission, including during journal precommit.
    """
    # A caller may retain a closed handle indefinitely. Weak references alone
    # would rescan the whole run on every admission. Closed handles cannot be
    # reused, unlike idle ones. Snapshot before pruning the thread's weak set.
    connections = _transactions.connections
    for connection in tuple(connections):
        if connection.closed:
            connections.discard(connection)
            continue
        # Engine.execution_options() makes a distinct view over the same
        # dialect and pool. Separately constructed engines do not alias.
        if connection.engine.pool is engine.pool and connection.engine.dialect is engine.dialect and _active(connection):
            # The ledger's binding checks import the Landscape database module.
            from elspeth.core.payload_ledger.arbitration import NestedAcquisitionError

            raise NestedAcquisitionError("payload admission inside a Landscape transaction")
