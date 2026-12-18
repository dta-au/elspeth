"""Resource cleanup when initializing a persistent rate limiter fails."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest


def test_busy_timeout_refusal_closes_startup_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.rate_limit import RateLimiter

    def authorize(action: int, pragma: str | None, _argument: str | None, _database: str | None, _source: str | None) -> int:
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_PRAGMA and pragma == "busy_timeout" else sqlite3.SQLITE_OK

    path = tmp_path / "limiter.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.set_authorizer(authorize)

        def connect(_path: str, *, check_same_thread: bool) -> sqlite3.Connection:
            return connection

        monkeypatch.setattr(sqlite3, "connect", connect)
        with pytest.raises(sqlite3.DatabaseError, match=r"\Anot authorized\Z"):
            RateLimiter(name="test", requests_per_minute=60, persistence_path=str(path))
        with pytest.raises(sqlite3.ProgrammingError, match=r"Cannot operate on a closed database"):
            connection.execute("SELECT 1")
