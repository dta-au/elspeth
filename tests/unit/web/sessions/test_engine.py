"""Tests for session DB engine PRAGMA discipline and schema-epoch guard.

Phase 5b Task 1.5 (archived issue elspeth-6815a49a7d). Pins WAL mode,
busy_timeout, foreign-key enforcement, and the schema-version sentinel
that tells operators to preserve a stale session DB and configure a new one.

The core engine checks cover:

1. WAL journal_mode actually takes effect on a fresh file-backed DB.
2. busy_timeout is set to 5000ms (matches Landscape PRAGMA discipline).
3. PRAGMA foreign_keys=ON (existing Tier 1 invariant preserved).
4. After ``initialize_session_schema``, PRAGMA application_id and
   user_version carry the project's SESSION_DB_APPLICATION_ID and
   SESSION_SCHEMA_EPOCH sentinels.
5. A stale DB (correct application_id but mismatched user_version) is
   rejected with the actionable "Preserve this store unchanged"
   message rather than failing later with a cryptic SQLAlchemy error.

In-memory DBs are deliberately avoided for the WAL test: SQLite reports
journal_mode='memory' for ``:memory:`` databases and never enters WAL,
so a meaningful WAL assertion requires a file-backed DB.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.pool import StaticPool

import elspeth.web.sessions.engine as session_engine
from elspeth.web.sessions import schema
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    SESSION_DB_APPLICATION_ID,
    SESSION_SCHEMA_EPOCH,
    schema_identity_table,
)
from elspeth.web.sessions.schema import (
    SessionSchemaError,
    initialize_session_schema,
)
from tests.fixtures.sqlite_sync import PlantedSQLiteConnections, assert_planted
from tests.fixtures.sqlite_sync import plant_sqlite_normal_sync as plant_sqlite_normal_sync


@pytest.fixture
def file_db_url(tmp_path: Path) -> str:
    """File-backed sqlite URL. WAL only works on real files."""
    return f"sqlite:///{tmp_path / 'session_test.db'}"


@pytest.mark.parametrize(("query", "count"), [("", 3), ("?keepalives_count=5", "5")], ids=["defaults", "url-override"])
def test_postgres_session_keepalive_options(query: str, count: int | str) -> None:
    class StopBeforeConnect(Exception):
        pass

    engine = create_session_engine(f"postgresql://db.example/sessions{query}")

    @event.listens_for(engine, "do_connect")
    def check_options(_dialect: object, _record: object, _args: object, options: dict[str, object]) -> None:
        # Runs after the factory's listeners and before the driver opens a socket.
        assert options["keepalives_idle"] == 30
        assert options["keepalives_interval"] == 10
        assert options["keepalives_count"] == count
        raise StopBeforeConnect

    try:
        with pytest.raises(StopBeforeConnect):
            engine.connect()
    finally:
        engine.dispose()


def test_create_session_engine_enters_wal_mode_on_file_db(file_db_url: str) -> None:
    """A fresh on-disk session DB MUST report journal_mode=wal.

    Mirrors the Landscape DB's WAL discipline at
    ``core/landscape/database.py:_configure_sqlite``. Production session
    workload involves concurrent reads (route handlers) alongside writes
    (compose loop, audit persistence), which is exactly WAL's strength.
    """
    engine = create_session_engine(file_db_url)
    with engine.connect() as conn:
        journal_mode = conn.execute(text("PRAGMA journal_mode")).scalar_one()
    assert journal_mode == "wal", f"session engine did not enter WAL mode (got {journal_mode!r}). Phase 5b requires WAL for the session DB."


def test_create_session_engine_sets_busy_timeout(file_db_url: str) -> None:
    """PRAGMA busy_timeout MUST be 5000ms (matches Landscape discipline)."""
    engine = create_session_engine(file_db_url)
    with engine.connect() as conn:
        busy_timeout = conn.execute(text("PRAGMA busy_timeout")).scalar_one()
    assert busy_timeout == 5000


def test_create_session_engine_enables_foreign_keys(file_db_url: str) -> None:
    """PRAGMA foreign_keys=ON is the pre-existing Tier 1 invariant; this
    test pins it across the PRAGMA listener extension so a future edit
    cannot quietly drop FK enforcement while adding WAL/busy_timeout.
    """
    engine = create_session_engine(file_db_url)
    with engine.connect() as conn:
        foreign_keys = conn.execute(text("PRAGMA foreign_keys")).scalar_one()
    assert foreign_keys == 1


def test_create_session_engine_reapplies_sqlite_pragmas_after_reconnect(
    file_db_url: str,
    sqlite_starts_at_normal_sync: PlantedSQLiteConnections,
) -> None:
    """PRAGMA discipline MUST be per DBAPI connection, not one-shot setup.

    ``foreign_keys``, ``busy_timeout``, and ``synchronous`` are connection-
    scoped in SQLite. Disposing the pool forces the next checkout to create
    a new DBAPI connection, so this pins the connect-listener guarantee.
    """
    engine = create_session_engine(file_db_url)
    with engine.connect() as conn:
        assert_planted(sqlite_starts_at_normal_sync, conn.connection.driver_connection)
        first = {
            "foreign_keys": conn.execute(text("PRAGMA foreign_keys")).scalar_one(),
            "journal_mode": conn.execute(text("PRAGMA journal_mode")).scalar_one(),
            "busy_timeout": conn.execute(text("PRAGMA busy_timeout")).scalar_one(),
            "synchronous": conn.execute(text("PRAGMA synchronous")).scalar_one(),
        }

    engine.dispose()

    with engine.connect() as conn:
        assert_planted(sqlite_starts_at_normal_sync, conn.connection.driver_connection)
        second = {
            "foreign_keys": conn.execute(text("PRAGMA foreign_keys")).scalar_one(),
            "journal_mode": conn.execute(text("PRAGMA journal_mode")).scalar_one(),
            "busy_timeout": conn.execute(text("PRAGMA busy_timeout")).scalar_one(),
            "synchronous": conn.execute(text("PRAGMA synchronous")).scalar_one(),
        }

    assert first == {
        "foreign_keys": 1,
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "synchronous": 2,
    }
    assert second == first


def test_create_session_engine_sets_full_sync_on_memory_db(sqlite_starts_at_normal_sync: PlantedSQLiteConnections) -> None:
    engine = create_session_engine("sqlite:///:memory:")
    try:
        with engine.connect() as conn:
            assert_planted(sqlite_starts_at_normal_sync, conn.connection.driver_connection)
            assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
    finally:
        engine.dispose()


def test_create_session_engine_rejects_normal_sync_at_startup(file_db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def set_normal(dbapi_connection: DBAPIConnection, _record: object) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()

    def listens_for(engine: Engine, name: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
        def register(listener: Callable[..., None]) -> Callable[..., None]:
            event.listen(engine, name, listener)
            if name == "connect":
                event.listen(engine, name, set_normal)
            return listener

        return register

    # Run after the production connect listener and before the startup probe.
    monkeypatch.setattr(session_engine, "event", SimpleNamespace(listens_for=listens_for, listen=event.listen))
    with pytest.raises(RuntimeError, match=r"rejected PRAGMA synchronous=FULL \(got 1\)"):
        create_session_engine(file_db_url).dispose()


def _attach_trace(engine: Engine) -> list[str]:
    captured: list[str] = []
    raw = engine.raw_connection()
    try:
        driver_conn = raw.driver_connection
        assert driver_conn is not None
        driver_conn.set_trace_callback(captured.append)
    finally:
        raw.close()
    return captured


def _begin_statements(trace: list[str]) -> list[str]:
    return [statement.strip() for statement in trace if statement.strip().upper().startswith("BEGIN")]


def test_session_engine_begin_uses_begin_immediate(file_db_url: str) -> None:
    """Session write transactions take the SQLite write lock at BEGIN.

    A plain SQLAlchemy ``engine.begin()`` must emit exactly one
    ``BEGIN IMMEDIATE`` before the first write. This prevents the
    read-then-write lock-upgrade race that the preferences PATCH path hit
    under concurrent writers.
    """
    engine = create_session_engine(
        file_db_url,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE begin_probe (id INTEGER PRIMARY KEY)"))

    trace = _attach_trace(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO begin_probe (id) VALUES (1)"))

    assert _begin_statements(trace) == ["BEGIN IMMEDIATE"]
    begin_idx = next(index for index, statement in enumerate(trace) if statement.strip().upper() == "BEGIN IMMEDIATE")
    insert_idx = next(index for index, statement in enumerate(trace) if statement.lstrip().upper().startswith("INSERT"))
    assert begin_idx < insert_idx


def test_session_engine_connect_read_does_not_use_begin_immediate(file_db_url: str) -> None:
    """Bare read connections must not take the sessions DB write lock."""
    engine = create_session_engine(
        file_db_url,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    trace = _attach_trace(engine)
    with engine.connect() as conn:
        conn.execute(text("SELECT 1")).all()

    assert "BEGIN IMMEDIATE" not in _begin_statements(trace)


def test_initialize_session_schema_stamps_application_id_and_user_version(
    file_db_url: str,
) -> None:
    """A freshly-initialized session DB MUST carry both schema sentinels.

    ``application_id`` lets the operator (and forensics tooling) confirm a
    given SQLite file is in fact an ELSPETH session DB rather than some
    other SQLite file that happens to live at the configured path.
    ``user_version`` tracks SESSION_SCHEMA_EPOCH; the startup guard reads
    it to detect stale DBs that survive across a schema bump.
    """
    engine = create_session_engine(file_db_url)
    initialize_session_schema(engine)
    with engine.connect() as conn:
        app_id = conn.execute(text("PRAGMA application_id")).scalar_one()
        user_ver = conn.execute(text("PRAGMA user_version")).scalar_one()
    assert app_id == SESSION_DB_APPLICATION_ID
    assert user_ver == SESSION_SCHEMA_EPOCH


def test_initialize_session_schema_rejects_stale_user_version(
    file_db_url: str,
) -> None:
    """Pin the full startup refusal for an epoch-79 SQLite header."""
    engine = create_session_engine(file_db_url)
    initialize_session_schema(engine)
    with engine.begin() as conn:
        conn.execute(text("PRAGMA user_version = 79"))

    with pytest.raises(SessionSchemaError) as refusal:
        initialize_session_schema(engine)
    assert str(refusal.value) == (
        f"Session DB schema version 79 does not match SESSION_SCHEMA_EPOCH={SESSION_SCHEMA_EPOCH}. "
        "Pre-release ELSPETH does not migrate session databases. "
        "Preserve this store unchanged and configure an explicitly new session database. "
        "See the upgrade notes for this release."
    )
    engine.dispose()


def test_initialize_session_schema_rejects_stale_identity(file_db_url: str) -> None:
    """Pin the shared identity-row refusal with a current SQLite header."""
    engine = create_session_engine(file_db_url)
    initialize_session_schema(engine)
    with engine.begin() as conn:
        conn.execute(schema_identity_table.update().values(schema_epoch=79))

    with pytest.raises(SessionSchemaError) as refusal:
        initialize_session_schema(engine)
    assert str(refusal.value) == (
        f"Session DB schema identity mismatch (schema_epoch) for SESSION_SCHEMA_EPOCH={SESSION_SCHEMA_EPOCH}. "
        "Pre-release ELSPETH does not migrate session databases. "
        "Preserve this store unchanged and configure an explicitly new session database. "
        "See the upgrade notes for this release."
    )
    engine.dispose()


def _assert_schema_refusals_have_upgrade_notes_pointer(source: str) -> None:
    tree = ast.parse(source)
    constructors = []
    shared_paths = []
    for node in ast.walk(tree):
        match node:
            case ast.Call(func=ast.Name(id="SessionSchemaError")):
                constructors.append(node)
            case ast.Call(func=ast.Name(id="_schema_error")):
                shared_paths.append(node)

    # Every delegated path formats its final message through this raise.
    assert shared_paths
    formatter = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_schema_error")
    shared_raise = formatter.body[-1]
    assert isinstance(shared_raise, ast.Raise) and shared_raise.exc in constructors

    # These two diagnostics describe defects in the build itself. Consume
    # each exemption once so a new refusal cannot silently inherit it.
    build_defect_prefixes = {
        "Session database schema was reported as not current, but re-validating it found nothing wrong.",
        "Session database initialization created no ",
    }
    for call in constructors:
        site = f"schema.py:{call.lineno}"
        assert len(call.args) == 1 and isinstance(call.args[0], ast.JoinedStr), f"{site}: inspect the refusal message"
        message = call.args[0]
        first = message.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            prefix = next((prefix for prefix in build_defect_prefixes if first.value.startswith(prefix)), None)
            if prefix is not None:
                build_defect_prefixes.remove(prefix)
                continue

        suffix = message.values[-1]
        assert (
            isinstance(suffix, ast.FormattedValue)
            and isinstance(suffix.value, ast.Name)
            and suffix.value.id == "_UPGRADE_NOTES_POINTER"
            and suffix.conversion == -1
            and suffix.format_spec is None
        ), f"{site}: refusal must end with _UPGRADE_NOTES_POINTER"
        pointer_uses = [node for node in ast.walk(message) if isinstance(node, ast.Name) and node.id == "_UPGRADE_NOTES_POINTER"]
        assert len(pointer_uses) == 1, f"{site}: refusal must use the pointer exactly once"
    assert not build_defect_prefixes


def test_all_session_schema_refusals_include_upgrade_notes_pointer() -> None:
    source = Path(schema.__file__).read_text(encoding="utf-8")
    _assert_schema_refusals_have_upgrade_notes_pointer(source)


@pytest.mark.parametrize("store_epoch,reader_epoch", [(75, 76), (76, 75)])
@pytest.mark.parametrize("identity_only", [False, True])
def test_graph_review_epoch_cut_refuses_both_directions_without_store_changes(
    file_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
    store_epoch: int,
    reader_epoch: int,
    identity_only: bool,
) -> None:
    """Existing exact sentinels protect semantic format changes, not just DDL.

    This fixture uses the unchanged guard with each reader's declared epoch;
    it does not migrate a real store or claim to run the old application.
    The separate private source control checks the actual 0.8.5 reader.
    """
    engine = create_session_engine(file_db_url)
    with monkeypatch.context() as creation:
        creation.setattr(schema, "SESSION_SCHEMA_EPOCH", store_epoch)
        creation.setattr(schema, "_COORDINATION_HARD_CUT_EPOCH", store_epoch)
        initialize_session_schema(engine)
    with engine.begin() as conn:
        # Isolate the shared identity-row fence independently of SQLite's
        # PRAGMA guard. Zero is its existing unmarked sentinel, not a migration.
        if identity_only:
            conn.execute(text("PRAGMA user_version = 0"))
        before = conn.execute(text("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")).all()
        identity = conn.execute(schema_identity_table.select()).all()
        version = conn.execute(text("PRAGMA user_version")).scalar_one()
    with monkeypatch.context() as reader:
        reader.setattr(schema, "SESSION_SCHEMA_EPOCH", reader_epoch)
        reader.setattr(schema, "_COORDINATION_HARD_CUT_EPOCH", reader_epoch)
        with pytest.raises(SessionSchemaError, match="Preserve this store unchanged and configure an explicitly new session database"):
            initialize_session_schema(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")).all() == before
        assert conn.execute(schema_identity_table.select()).all() == identity
        assert conn.execute(text("PRAGMA user_version")).scalar_one() == version
    engine.dispose()


def test_initialize_session_schema_rejects_foreign_application_id(
    file_db_url: str,
) -> None:
    """A SQLite file with a non-zero, non-ELSP application_id MUST be
    rejected. Catches the failure mode where someone configures the
    session DB URL to point at a SQLite file produced by some other
    application — we refuse to overwrite it.
    """
    engine = create_session_engine(file_db_url)
    # Stamp a foreign application_id BEFORE any schema work, simulating
    # a pre-existing non-ELSPETH SQLite file at the configured path.
    with engine.connect() as conn:
        conn.execute(text("PRAGMA application_id = 305419896"))  # 0x12345678
        conn.commit()
        # Force the DB file to materialise something so the validator
        # sees the application_id we just stamped on a subsequent open.
        conn.execute(text("CREATE TABLE _foreign_marker (id INTEGER)"))
        conn.commit()

    with pytest.raises(SessionSchemaError, match="Preserve this store unchanged"):
        initialize_session_schema(engine)
