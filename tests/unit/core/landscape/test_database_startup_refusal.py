"""Resource cleanup when Landscape initialization fails."""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.exc import DatabaseError

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.journal import LandscapeJournal


def test_setup_engine_failure_keeps_original_error_and_closes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _EarlyFailure(Exception):
        pass

    def fail_setup(_db: LandscapeDB, **_engine_kwargs: object) -> None:
        raise _EarlyFailure("engine setup stopped before creation")

    close = LandscapeDB.close
    close_steps: list[str] = []

    def track_close(db: LandscapeDB) -> None:
        close_steps.append("called")
        close(db)
        close_steps.append("returned")

    monkeypatch.setattr(LandscapeDB, "_setup_engine", fail_setup)
    monkeypatch.setattr(LandscapeDB, "close", track_close)

    with pytest.raises(_EarlyFailure, match=r"\Aengine setup stopped before creation\Z") as excinfo:
        LandscapeDB(f"sqlite:///{tmp_path / 'startup.db'}")

    assert excinfo.type is _EarlyFailure
    assert excinfo.value.__context__ is None
    assert excinfo.value.__cause__ is None
    assert close_steps == ["called", "returned"]


def test_journal_recovery_failure_keeps_original_error_and_disposes_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _RecoveryFailure(Exception):
        pass

    recovery_engines: list[Engine] = []
    disposed: list[Engine] = []

    def fail_recovery(_journal: LandscapeJournal, engine: Engine) -> None:
        recovery_engines.append(engine)
        event.listen(engine, "engine_disposed", disposed.append)
        raise _RecoveryFailure("journal recovery stopped after engine setup")

    monkeypatch.setattr(LandscapeJournal, "recover_pending", fail_recovery)
    try:
        with pytest.raises(_RecoveryFailure, match=r"\Ajournal recovery stopped after engine setup\Z") as excinfo:
            LandscapeDB(
                f"sqlite:///{tmp_path / 'startup.db'}",
                dump_to_jsonl=True,
                dump_to_jsonl_path=str(tmp_path / "journal" / "startup.jsonl"),
            )

        assert excinfo.type is _RecoveryFailure
        assert excinfo.value.__context__ is None
        assert excinfo.value.__cause__ is None
        assert len(recovery_engines) == 1
        assert disposed == recovery_engines
    finally:
        for engine in recovery_engines:
            engine.dispose()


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


def test_connect_listener_pragma_failure_closes_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    cursors: list[sqlite3.Cursor] = []
    refused_cursors: list[sqlite3.Cursor] = []

    class TrackingConnection(sqlite3.Connection):
        pass

    def authorize(action: int, pragma: str | None, _argument: str | None, _database: str | None, _source: str | None) -> int:
        if action == sqlite3.SQLITE_PRAGMA and pragma == "foreign_keys":
            refused_cursors.append(cursors[-1])
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with closing(sqlite3.connect(":memory:", factory=TrackingConnection)) as connection:
        open_cursor = connection.cursor

        def track_cursor() -> sqlite3.Cursor:
            cursor = open_cursor()
            cursors.append(cursor)
            return cursor

        monkeypatch.setattr(connection, "cursor", track_cursor)
        connection.set_authorizer(authorize)
        engine = create_engine("sqlite://", creator=lambda: connection)
        try:
            LandscapeDB._configure_sqlite(engine)
            with pytest.raises(DatabaseError, match="not authorized"), engine.connect():
                pass

            (cursor,) = refused_cursors
            with pytest.raises(sqlite3.ProgrammingError, match="Cannot operate on a closed cursor"):
                cursor.execute("SELECT 1")
        finally:
            engine.dispose()
