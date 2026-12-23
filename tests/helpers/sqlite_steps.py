"""Count the SQLite virtual machine steps of a call: its work, independent of the machine's load."""

from __future__ import annotations

from collections.abc import Callable
from sqlite3 import Connection

from sqlalchemy import Engine, event


def sqlite_steps(engine: Engine, call: Callable[[], object]) -> int:
    """Run ``call`` and return the steps SQLite took on the connections it checked out."""
    steps = 0
    counted: list[Connection] = []

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    def count(connection: Connection, _record: object, _proxy: object) -> None:
        connection.set_progress_handler(tick, 1)
        counted.append(connection)

    event.listen(engine, "checkout", count)
    try:
        call()
    finally:
        event.remove(engine, "checkout", count)
        for connection in counted:
            connection.set_progress_handler(None, 0)
    assert steps > 0, "no connection was checked out, so nothing was counted"
    return steps
