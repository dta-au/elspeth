"""Resource cleanup when Landscape initialization fails."""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine, event
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.exc import DatabaseError

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB


@pytest.mark.parametrize("in_memory", [False, True], ids=["constructor", "in-memory"])
def test_pragma_refusal_disposes_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_memory: bool) -> None:
    configure_sqlite = LandscapeDB._configure_sqlite
    configured: list[Engine] = []
    disposed: list[Engine] = []

    def set_busy_timeout(connection: DBAPIConnection, _record: object) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=42")
        finally:
            cursor.close()

    def configure_and_plant_refusal(engine: Engine, *, read_only: bool = False) -> None:
        configured.append(engine)
        configure_sqlite(engine, read_only=read_only)
        event.listen(engine, "connect", set_busy_timeout)
        event.listen(engine, "engine_disposed", disposed.append)

    monkeypatch.setattr(LandscapeDB, "_configure_sqlite", staticmethod(configure_and_plant_refusal))
    try:
        with pytest.raises(AuditIntegrityError, match="PRAGMA busy_timeout: expected '5000', observed '42'"):
            if in_memory:
                LandscapeDB.in_memory()
            else:
                LandscapeDB(f"sqlite:///{tmp_path / 'startup.db'}")
        assert len(configured) == 1
        assert disposed == configured
    finally:
        for engine in configured:
            engine.dispose()


def test_key_statement_failure_closes_creator_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def authorize(action: int, pragma: str | None, _argument: str | None, _database: str | None, _source: str | None) -> int:
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_PRAGMA and pragma == "key" else sqlite3.SQLITE_OK

    with closing(sqlite3.connect(tmp_path / "startup.db")) as connection:
        connection.set_authorizer(authorize)

        def connect(_path: str, *, check_same_thread: bool) -> sqlite3.Connection:
            return connection

        monkeypatch.setitem(sys.modules, "sqlcipher3", SimpleNamespace(connect=connect))
        engine = LandscapeDB._create_sqlcipher_engine(f"sqlite:///{tmp_path / 'startup.db'}", "test-value")
        try:
            with pytest.raises(DatabaseError, match="not authorized"):
                engine.connect()
            with pytest.raises(sqlite3.ProgrammingError, match=r"Cannot operate on a closed database"):
                connection.execute("SELECT 1")
        finally:
            engine.dispose()
