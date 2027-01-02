"""The installation state belongs to the store, independent of any run."""

import multiprocessing
import os
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, Insert, create_engine, event, inspect, select
from sqlalchemy.exc import IntegrityError

from elspeth.contracts import RunStatus
from elspeth.core.landscape.database import LandscapeDB, LandscapeSchemaShape, SchemaCompatibilityError, probe_schema_shape
from elspeth.core.landscape.exporter import LandscapeExporter
from elspeth.core.landscape.schema import metadata, schema_identity_table
from elspeth.mcp.analyzer import LandscapeAnalyzer
from elspeth.mcp.sql_policy import SQLPolicyError
from elspeth.web.schema_probe import init_landscape_schema
from tests.fixtures.landscape import make_recorder_with_run


def _initialize(url: str, web: bool) -> None:
    if web:
        engine = create_engine(url)
        try:
            init_landscape_schema(engine)
        finally:
            engine.dispose()
    else:
        LandscapeDB.from_url(url).close()


@pytest.mark.parametrize("web", [False, True])
@pytest.mark.parametrize("closed", [False, True])
def test_new_installation_is_open_and_reopening_preserves_it(tmp_path: Path, web: bool, closed: bool) -> None:
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    _initialize(url, web)
    with LandscapeDB.from_url(url, create_tables=False) as db:
        assert "system_state" in inspect(db.engine).get_table_names()
        state = metadata.tables["system_state"]
        with db.write_connection() as conn:
            row = conn.execute(select(state)).one()
            assert (row.singleton_id, row.generation, row.closed_at, row.maintenance_id, row.changed_by, row.note) == (
                1,
                0,
                None,
                None,
                None,
                None,
            )
            assert isinstance(row.changed_at, datetime)
            conn.execute(state.update().values(generation=3, maintenance_id="m" * 64, changed_by="x" * 255, note="n" * 500))
            if closed:
                conn.execute(state.update().values(closed_at=row.changed_at))
            expected = conn.execute(select(state)).one()
            assert expected.closed_at == (row.changed_at if closed else None)
    _initialize(url, not web)
    with LandscapeDB.from_url(url) as db, db.connection() as conn:
        assert conn.execute(select(state)).one() == expected


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("generation", -1),
        ("generation", 1.5),
        ("generation", "bad"),
        ("maintenance_id", " "),
        ("maintenance_id", "\t\n"),
        ("maintenance_id", "x" * 65),
        ("changed_by", ""),
        ("changed_by", "\u2003"),
        ("changed_by", "x" * 256),
        ("note", "x" * 501),
        ("note", "a\x00b"),
        ("changed_at", None),
    ],
)
def test_installation_rejects_invalid_values(tmp_path: Path, field: str, value: str | float | None) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        state = metadata.tables["system_state"]
        with pytest.raises(IntegrityError), db.write_connection() as conn:
            conn.execute(state.update().values({field: value}))


def test_installation_rejects_a_second_row(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        state = metadata.tables["system_state"]
        with pytest.raises(IntegrityError), db.write_connection() as conn:
            row = conn.execute(select(state)).one()
            conn.execute(state.insert().values(dict(row._mapping) | {"singleton_id": 2}))


@pytest.mark.parametrize("damage", ["missing", "key", "generation", "type", "timestamp", "closure", "note", "constraint"])
def test_both_openers_preserve_damaged_installation(tmp_path: Path, damage: str) -> None:
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    with LandscapeDB.from_url(url) as db:
        state = metadata.tables["system_state"]
        with db.write_connection() as conn:
            if damage == "missing":
                conn.execute(state.delete())
            elif damage == "timestamp":
                conn.exec_driver_sql("UPDATE system_state SET changed_at = 'invalid'")
            elif damage == "closure":
                conn.exec_driver_sql("UPDATE system_state SET closed_at = 'invalid'")
            elif damage == "constraint":
                ddl = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name='system_state'").scalar_one()
                assert ddl.count("generation >= 0") == 1
                conn.exec_driver_sql("ALTER TABLE system_state RENAME TO original")
                conn.exec_driver_sql(ddl.replace("generation >= 0", "generation >= -1"))
                conn.exec_driver_sql("INSERT INTO system_state SELECT * FROM original")
                conn.exec_driver_sql("DROP TABLE original")
            else:
                conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
                try:
                    if damage == "key":
                        conn.execute(state.update().values(singleton_id=2))
                    elif damage == "note":
                        conn.execute(state.update().values(note="x" * 501))
                    else:
                        conn.execute(state.update().values(generation=-1 if damage == "generation" else "bad"))
                finally:
                    conn.exec_driver_sql("PRAGMA ignore_check_constraints = OFF")
            before = conn.exec_driver_sql("SELECT * FROM system_state").all()
        assert probe_schema_shape(db.engine) is LandscapeSchemaShape.DIVERGENT
        for web in (True, False):
            with pytest.raises(SchemaCompatibilityError):
                _initialize(url, web)
            with db.connection() as conn:
                assert conn.exec_driver_sql("SELECT * FROM system_state").all() == before


def _die_at_stamp(url: str, web: bool, phase: str) -> None:
    def observe(_conn, statement, *_args):
        if isinstance(statement, Insert) and statement.table.name == schema_identity_table.name:
            os._exit(17)

    if phase != "after":
        event.listen(Engine, "before_execute" if phase == "before" else "after_execute", observe)
    _initialize(url, web)
    if phase == "after":
        os._exit(17)


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("web", [False, True])
@pytest.mark.parametrize("phase", ["before", "during", "after"])
def test_death_at_installation_stamp(tmp_path: Path, phase: str, web: bool) -> None:
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    child = multiprocessing.get_context("spawn").Process(target=_die_at_stamp, args=(url, web, phase))
    child.start()
    child.join()
    assert child.exitcode == 17
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            for table in (schema_identity_table, metadata.tables["system_state"]):
                assert conn.execute(select(table.c.singleton_id)).scalars().all() == ([1] if phase == "after" else [])
        if phase == "after":
            assert probe_schema_shape(engine) is LandscapeSchemaShape.MATCHES
        else:
            with pytest.raises(SchemaCompatibilityError):
                _initialize(url, not web)
    finally:
        engine.dispose()


def test_installation_changes_leave_audit_export_unchanged(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        setup = make_recorder_with_run(db=db)
        setup.factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=setup.coordination_token)
        exporter = LandscapeExporter(db, compartment_id="test-compartment")
        before = list(exporter.iter_unsigned_run_records(setup.run_id))
        assert before[0]["record_type"] == "run"
        with db.write_connection() as conn:
            conn.execute(
                metadata.tables["system_state"].update().values(generation=1, maintenance_id="maint", changed_by="operator", note="work")
            )
        assert list(exporter.iter_unsigned_run_records(setup.run_id)) == before


@pytest.mark.parametrize("encrypted", [False, True])
def test_sqlite_analysis_is_limited_to_audit_data(tmp_path: Path, encrypted: bool) -> None:
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    if encrypted:
        pytest.importorskip("sqlcipher3")
    passphrase = os.urandom(16).hex() if encrypted else None
    LandscapeDB.from_url(url, passphrase=passphrase).close()
    with closing(LandscapeAnalyzer(url, passphrase=passphrase)) as analyzer:
        assert analyzer.query("SELECT run_id FROM runs") == []
        for sql in (
            'SELECT count(*) FROM main."SYSTEM_STATE"',
            "SELECT generation FROM system_state",
            'SELECT count(*) FROM "SysTem_State"',
            "SELECT 1 FROM System_State",
        ):
            with pytest.raises(SQLPolicyError):
                analyzer.query(sql)
        assert analyzer.query("SELECT 'system_state' AS label") == [{"label": "system_state"}]
        assert "system_state" not in analyzer.describe_schema()["tables"]
