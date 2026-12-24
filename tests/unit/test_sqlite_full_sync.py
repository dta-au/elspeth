"""Read back full sync on SQLite connections whose prior setting was implicit."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from sqlite3 import connect as original_sqlite_connect

import pytest
import sqlalchemy
from sqlalchemy import Engine, event
from typer.testing import CliRunner

from elspeth.core.rate_limit.limiter import RateLimiter
from elspeth.web import doctor, readiness
from elspeth.web.auth import local, local_schema
from elspeth.web.schema_probe import SchemaState
from tests.fixtures.sqlite_sync import PlantedSQLiteConnections, assert_planted
from tests.fixtures.sqlite_sync import plant_sqlite_normal_sync as plant_sqlite_normal_sync


def _assert_full_sync(connection: sqlite3.Connection) -> None:
    assert connection.execute("PRAGMA synchronous").fetchone() == (2,)


def _check_full_sync_and_negative_control(planted: PlantedSQLiteConnections, connection: sqlite3.Connection) -> None:
    assert_planted(planted, connection)
    _assert_full_sync(connection)
    connection.execute("PRAGMA synchronous=NORMAL")
    try:
        with pytest.raises(AssertionError):
            _assert_full_sync(connection)
    finally:
        connection.execute("PRAGMA synchronous=FULL")


def test_plain_sqlite_connection_starts_at_normal_sync(sqlite_starts_at_normal_sync: PlantedSQLiteConnections) -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        assert_planted(sqlite_starts_at_normal_sync, connection)
        assert connection.execute("PRAGMA synchronous").fetchone() == (1,)


def test_unplanted_sqlite_connection_retains_default_sync(sqlite_starts_at_normal_sync: PlantedSQLiteConnections) -> None:
    with closing(sqlite3.connect(":memory:")) as planted, closing(original_sqlite_connect(":memory:")) as unplanted:
        assert_planted(sqlite_starts_at_normal_sync, planted)
        with pytest.raises(AssertionError, match="connection did not start at NORMAL"):
            assert_planted(sqlite_starts_at_normal_sync, unplanted)
        compile_options: list[tuple[str]] = unplanted.execute("PRAGMA compile_options").fetchall()
        prefix = "DEFAULT_SYNCHRONOUS="
        # SQLite defaults to FULL (2) if the build does not specify a value.
        expected_default = next((int(option.removeprefix(prefix)) for (option,) in compile_options if option.startswith(prefix)), 2)
        assert unplanted.execute("PRAGMA synchronous").fetchone() == (expected_default,)
        assert expected_default != 1, "SQLite defaults to NORMAL, so the sync plant cannot demonstrate a change from the build default"


def test_persistent_rate_limiter_connection_has_full_sync(tmp_path: Path, sqlite_starts_at_normal_sync: PlantedSQLiteConnections) -> None:
    limiter = RateLimiter("sync_guard", 10, persistence_path=str(tmp_path / "limiter.db"))
    try:
        assert limiter._conn is not None
        # The bucket's cleanup thread starts transactions on this connection.
        # SQLite permits changing synchronous only outside a transaction.
        assert limiter._sqlite_bucket_lock is not None
        with limiter._sqlite_bucket_lock:
            _check_full_sync_and_negative_control(sqlite_starts_at_normal_sync, limiter._conn)
    finally:
        limiter.close()


def test_writable_local_auth_connection_has_full_sync(tmp_path: Path, sqlite_starts_at_normal_sync: PlantedSQLiteConnections) -> None:
    with closing(local._connect_owner_only_database(tmp_path / "auth.db")) as connection:
        _check_full_sync_and_negative_control(sqlite_starts_at_normal_sync, connection)


def test_local_auth_reference_catalogue_has_full_sync(
    monkeypatch: pytest.MonkeyPatch, sqlite_starts_at_normal_sync: PlantedSQLiteConnections
) -> None:
    create_schema = local_schema.create_local_auth_schema
    checked: list[None] = []

    def check_reference_schema_connection(reference: sqlite3.Connection) -> None:
        _check_full_sync_and_negative_control(sqlite_starts_at_normal_sync, reference)
        checked.append(None)
        create_schema(reference)

    with closing(sqlite3.connect(":memory:")) as existing:
        create_schema(existing)
        monkeypatch.setattr(local_schema, "create_local_auth_schema", check_reference_schema_connection)
        assert local_schema.admit_local_auth_schema(existing) is False
    assert checked == [None]


@pytest.mark.parametrize("fail", [False, True])
def test_cli_health_sqlite_connection_has_full_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sqlite_starts_at_normal_sync: PlantedSQLiteConnections, fail: bool
) -> None:
    from elspeth.cli import app

    url = f"sqlite:///{tmp_path / 'health.db'}"
    engine = sqlalchemy.create_engine(url)
    checked: list[None] = []
    disposed: list[Engine] = []
    event.listen(engine, "engine_disposed", disposed.append)

    @event.listens_for(engine, "checkout")
    def check_health_connection(connection: sqlite3.Connection, record: object, proxy: object) -> None:
        _check_full_sync_and_negative_control(sqlite_starts_at_normal_sync, connection)
        checked.append(None)
        if fail:
            raise RuntimeError("synthetic checkout failure")

    def health_engine(db_url: sqlalchemy.URL) -> Engine:
        assert db_url == engine.url
        return engine

    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setattr(sqlalchemy, "create_engine", health_engine)
    try:
        result = CliRunner().invoke(app, ["health", "--json", "--skip-web"])
        expected = {"status": "error", "value": "RuntimeError"} if fail else {"status": "ok", "value": "connected"}
        assert json.loads(result.stdout)["checks"]["database"] == expected
        assert checked == [None]
        assert disposed == [engine]
    finally:
        engine.dispose()


def test_readiness_landscape_sqlite_connection_is_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "readiness.db"
    path.touch()

    def inspect_connection(conn: sqlalchemy.Connection) -> SchemaState:
        raw = conn.connection.driver_connection
        assert isinstance(raw, sqlite3.Connection)
        assert raw.execute("PRAGMA query_only").fetchone() == (1,)
        raw.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            raw.execute("CREATE TABLE unexpected (value TEXT)")
        return SchemaState.CURRENT

    monkeypatch.setattr(readiness, "probe_landscape_schema", inspect_connection)
    checks = readiness._owned_database_check(f"sqlite:///{path}", kind="landscape", schema_verdicts=readiness.SchemaShapeVerdicts())
    assert checks[1].ok
    assert path.read_bytes() == b""


def _check_engine_connection(engine: Engine, planted: PlantedSQLiteConnections) -> None:
    try:
        with engine.connect() as conn:
            raw = conn.connection.driver_connection
            assert isinstance(raw, sqlite3.Connection)
            _check_full_sync_and_negative_control(planted, raw)
    finally:
        engine.dispose()


def test_doctor_landscape_sqlite_connection_has_full_sync(tmp_path: Path, sqlite_starts_at_normal_sync: PlantedSQLiteConnections) -> None:
    _check_engine_connection(doctor._build_engine("landscape_schema", f"sqlite:///{tmp_path / 'doctor.db'}"), sqlite_starts_at_normal_sync)
