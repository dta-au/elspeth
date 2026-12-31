"""Connection setup for tests that verify who sets SQLite's sync mode."""

import sqlite3
import sqlite3.dbapi2
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from typing import Any

import pytest
from sqlalchemy.engine.interfaces import DBAPICursor

PlantedSQLiteConnections = list[sqlite3.Connection]


def assert_planted(planted: Sequence[object], connection: object) -> None:
    assert any(candidate is connection for candidate in planted), "connection did not start at NORMAL"


def set_normal_sync(cursor: sqlite3.Cursor | DBAPICursor) -> None:
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA synchronous")
    assert cursor.fetchone() == (1,)


@pytest.fixture(name="sqlite_starts_at_normal_sync")
def plant_sqlite_normal_sync(monkeypatch: pytest.MonkeyPatch) -> Iterator[PlantedSQLiteConnections]:
    original_connect: Callable[..., sqlite3.Connection] = sqlite3.connect
    planted: PlantedSQLiteConnections = []

    def connect_with_normal_sync(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = original_connect(*args, **kwargs)
        try:
            with closing(connection.cursor()) as cursor:
                set_normal_sync(cursor)
        except BaseException:
            connection.close()
            raise
        planted.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect_with_normal_sync)
    monkeypatch.setattr(sqlite3.dbapi2, "connect", connect_with_normal_sync)
    yield planted
