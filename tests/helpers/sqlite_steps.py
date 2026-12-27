"""Count the SQLite virtual machine steps of a call: its work, independent of the machine's load."""

from __future__ import annotations

from collections.abc import Callable
from sqlite3 import Connection
from threading import get_ident

from sqlalchemy import Engine, event


def sqlite_steps(engine: Engine, call: Callable[[], object]) -> int:
    """Run ``call`` and return the steps SQLite took on the connections it checked out in this thread.

    A connection of another thread is left alone. To take the counter off while
    that thread is inside SQLite blocks both for good: it waits for the
    interpreter and this one, which has it, waits for the connection.
    """
    steps, me = 0, get_ident()
    counted: list[Connection] = []

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    def count(connection: Connection, _record: object, _proxy: object) -> None:
        if get_ident() == me:
            connection.set_progress_handler(tick, 1)
            counted.append(connection)

    def let_go(connection: Connection | None, _record: object) -> None:
        # Before the pool can give it to another thread.
        if connection is not None and get_ident() == me and connection in counted:
            connection.set_progress_handler(None, 0)
            counted.remove(connection)

    event.listen(engine, "checkout", count)
    event.listen(engine, "checkin", let_go)
    try:
        call()
    finally:
        event.remove(engine, "checkout", count)
        event.remove(engine, "checkin", let_go)
        for connection in counted:
            connection.set_progress_handler(None, 0)
    assert steps > 0, "no connection was checked out, so nothing was counted"
    return steps
