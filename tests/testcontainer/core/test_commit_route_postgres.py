"""Commit routes on a disposable server whose settings and catalog belong to this file.

A superuser can give an ordinary server the marker of the managed service. That
exercises recognition and the resulting rules here. It cannot show which marker
or which setting values the managed service itself reports.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import Connection, create_engine, event, literal, make_url, select
from tests.helpers.payload_writes import _leader, owner_uses
from tests.helpers.postgres_target import postgres_test_target, provisioned_postgres_url
from tests.unit.core.payload_ledger.test_durability import _INSERT, create_cases, exact_readback

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.payload_ledger import durability
from elspeth.core.payload_ledger.durability import PayloadDurabilityError, _CommitRoute, durable_transaction
from elspeth.web.deployment_contract import ContractCheck
from elspeth.web.doctor import _inspect_database
from elspeth.web.schema_probe import SchemaState, probe_landscape_schema

pytestmark = pytest.mark.testcontainer

_MARKER = "CREATE FUNCTION {schema}.aurora_version() RETURNS text LANGUAGE sql AS $$ SELECT '16.13' $$"
_SETTING = "apg_enable_batch_mode_function_execution"


@contextmanager
def _admin(url: str) -> Iterator[psycopg.Connection]:
    uri = make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(uri, autocommit=True, connect_timeout=5) as conn:
        yield conn


def _pages(url: str, expected: str) -> None:
    end = monotonic() + 8
    while True:
        with _admin(url) as admin:
            if admin.execute("SHOW full_page_writes").fetchone() == (expected,):
                return
        if monotonic() >= end:
            pytest.fail("Disposable server did not reload full_page_writes")
        sleep(0.01)


@pytest.fixture(scope="module")
def cluster() -> Iterator[str]:
    """A server started for this file alone, with full_page_writes off for its lifetime."""
    if provisioned_postgres_url() is not None:
        pytest.fail("Changing server settings requires its own disposable test container")
    name = f"elspeth-route-{uuid4().hex}"
    with postgres_test_target(driver="psycopg", command=f"postgres -c cluster_name={name}") as url:
        try:
            with _admin(url) as admin:
                assert admin.execute("SHOW cluster_name").fetchone() == (name,)
                admin.execute("ALTER SYSTEM SET full_page_writes = off")
                admin.execute("SELECT pg_reload_conf()")
            _pages(url, "off")
            yield url
        finally:
            with _admin(url) as admin:
                admin.execute("ALTER SYSTEM RESET full_page_writes")
                admin.execute("SELECT pg_reload_conf()")
            _pages(url, "on")


def _database(cluster: str, *, marker: bool) -> str:
    name = f"route_{uuid4().hex}"
    with _admin(cluster) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = make_url(cluster).set(database=name).render_as_string(hide_password=False)
    if marker:
        with _admin(url) as admin:
            admin.execute(_MARKER.format(schema="pg_catalog"))
    return url


@pytest.fixture
def marked(cluster: str) -> str:
    return _database(cluster, marker=True)


@pytest.fixture
def plain(cluster: str) -> str:
    return _database(cluster, marker=False)


@contextmanager
def _landscape(url: str, journal: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(url, dump_to_jsonl=True, dump_to_jsonl_path=str(journal), dump_to_jsonl_fail_on_error=True) as db:
        yield db


def test_recognised_service_starts_a_run_and_delivers_its_journal(marked: str, tmp_path: Path) -> None:
    journal = tmp_path / "journal.jsonl"
    with _landscape(marked, journal) as db:
        run, _ = _leader(db, tmp_path, run_id="recognised")
        digest = sha256(b"registered").hexdigest()
        assert run.store(b"registered") == digest
        assert owner_uses(db, "RUN", run.run_id) == {(run.binding.namespace, "RUN", run.run_id, "CONTENT", "", digest)}
        with db.read_only_connection() as conn:
            assert conn.exec_driver_sql("SHOW full_page_writes").scalar_one() == "off"
            assert conn.exec_driver_sql("SELECT run_id FROM runs").scalar_one() == run.run_id
            assert conn.exec_driver_sql("SELECT count(*) FROM sidecar_journal_receipts").scalar_one() > 0
        assert "recognised" in journal.read_text() and digest in journal.read_text()


def test_ordinary_server_with_the_same_settings_is_refused(plain: str, tmp_path: Path) -> None:
    refusal = r"commits: full_page_writes=off \(required: on\)\. Observed: service=postgresql,"
    with LandscapeDB.from_url(plain) as db:
        with pytest.raises(PayloadDurabilityError, match=refusal):
            RecorderFactory(db).run_lifecycle.begin_run(config={}, canonical_version="v1")
        with db.read_only_connection() as conn:
            assert conn.exec_driver_sql("SELECT count(*) FROM runs").scalar_one() == 0
    # A journalled handle meets the same rule at its own first commit.
    journal = tmp_path / "journal.jsonl"
    with pytest.raises(PayloadDurabilityError, match=refusal), _landscape(plain, journal) as db, db.write_connection() as conn:
        conn.exec_driver_sql("CREATE TABLE unreachable (id INTEGER)")
    assert not journal.exists()


def test_recognised_service_refuses_a_relaxed_last_statement(marked: str, tmp_path: Path) -> None:
    with _landscape(marked, tmp_path / "journal.jsonl") as db:
        create_cases(db)
        with (
            pytest.raises(PayloadDurabilityError, match=r"synchronous_commit=off \(required: on\)"),
            durable_transaction(db, confirm=exact_readback) as conn,
        ):
            conn.exec_driver_sql(_INSERT)
            conn.exec_driver_sql("SET LOCAL synchronous_commit = off")
        with db.read_only_connection() as conn:
            assert not exact_readback(conn)


@pytest.mark.parametrize("level", ["on", "local"])
def test_a_payload_registers_beside_its_record_by_the_same_rule(marked: str, tmp_path: Path, level: str) -> None:
    """The registering transaction reads the route in a statement of its own, not in the fixed one."""
    with LandscapeDB.from_url(marked) as db:
        store, _ = _leader(db, tmp_path)
        before = owner_uses(db, "RUN", store.run_id)
        reference = sha256(b"content").hexdigest()
        with _admin(marked) as admin:
            admin.execute(f'ALTER DATABASE "{make_url(marked).database}" SET synchronous_commit = {level}')
        db.engine.dispose()
        if level == "on":
            assert store.store(b"content") == reference
            assert (
                owner_uses(db, "RUN", store.run_id) == before | {(store.binding.namespace, "RUN", store.run_id, "CONTENT", "", reference)}
                and store.retrieve(reference) == b"content"
            )
            return
        with pytest.raises(PayloadDurabilityError, match=r"synchronous_commit=local \(required: on\)"):
            assert store.store(b"content") == reference
        assert owner_uses(db, "RUN", store.run_id) == before


def test_ordinary_role_cannot_imitate_the_service(plain: str) -> None:
    role = f"imitator_{uuid4().hex}"
    with _admin(plain) as admin:
        admin.execute(f"CREATE ROLE {role} NOSUPERUSER")
        admin.execute(f"GRANT CREATE, USAGE ON SCHEMA public TO {role}")
        admin.execute(f"SET ROLE {role}")
        admin.execute("SET search_path = public")
        admin.execute(_MARKER.format(schema="public"))
        assert admin.execute("SELECT to_regprocedure('aurora_version()') IS NOT NULL").fetchone() == (True,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            admin.execute(_MARKER.format(schema="pg_catalog"))
        with pytest.raises(psycopg.errors.UndefinedObject):
            admin.execute(f"SET {_SETTING} = on")
        with pytest.raises(PayloadDurabilityError, match="service=postgresql,"):
            durability.require_postgres_cursor(admin.cursor())


def test_the_profile_is_read_from_the_server_catalog(plain: str) -> None:
    """Each column is the server's own answer, whatever the role's search path finds first."""
    shadows = (
        "current_setting(text) RETURNS text LANGUAGE sql AS $$ SELECT 'other'::text $$",
        "current_setting(text, boolean) RETURNS text LANGUAGE sql AS $$ SELECT 'other'::text $$",
        "pg_is_in_recovery() RETURNS boolean LANGUAGE sql AS $$ SELECT true $$",
        "to_regprocedure(text) RETURNS regprocedure LANGUAGE sql AS $$ SELECT 'pg_catalog.now()'::regprocedure $$",
    )
    with _admin(plain) as admin:
        expected = admin.execute(durability.POSTGRES_DURABILITY_SQL).fetchone()
        assert expected == ("on", "off", "on", "", False, False)
        admin.execute("CREATE SCHEMA other")
        for shadow in shadows:
            admin.execute(f"CREATE FUNCTION other.{shadow}")
        admin.execute("SET search_path = other, pg_catalog")
        assert admin.execute(durability.POSTGRES_DURABILITY_SQL).fetchone() == expected
        # Control: without its schema every column finds one of the other functions.
        found = admin.execute(durability.POSTGRES_DURABILITY_SQL.replace("pg_catalog.", "")).fetchone()
        assert found == ("other", "other", "other", "other", True, True)


@pytest.mark.parametrize("recognised", [True, False])
def test_the_profile_columns_serve_a_larger_statement(cluster: str, recognised: bool) -> None:
    """A read that also needs the route can select the same columns, with the same value types."""
    engine = create_engine(_database(cluster, marker=recognised))
    try:
        with engine.connect() as conn:
            row = conn.execute(select(literal(1).label("one"), *durability.POSTGRES_DURABILITY_COLUMNS)).one()
            assert tuple(row)[1:] == tuple(conn.exec_driver_sql(durability.POSTGRES_DURABILITY_SQL).one())
            assert row.aurora is recognised
    finally:
        engine.dispose()


def test_doctor_inspects_the_schema_after_the_profile_cannot_be_read(plain: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed statement ends the transaction. The schema probe then runs in another one."""
    monkeypatch.setattr(durability, "POSTGRES_DURABILITY_SQL", "SELECT missing_function()")
    inspection = _inspect_database("landscape_schema", plain, probe_landscape_schema, require_authenticated_tls=False)
    assert inspection.commit_route is not None and inspection.commit_route.ok is False
    assert inspection.commit_route.detail == "commit settings could not be read (ProgrammingError)"
    assert inspection.state is SchemaState.MISSING


def test_setting_marker_alone_is_enough(plain: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """No SQL can add an undotted setting, so name one that this server has."""
    sql = durability.POSTGRES_DURABILITY_SQL
    assert sql.count(_SETTING) == 1
    engine = create_engine(plain)
    try:
        with engine.connect() as conn:
            with pytest.raises(PayloadDurabilityError, match="service=postgresql,"):
                durability._require_local(conn)
            monkeypatch.setattr(durability, "POSTGRES_DURABILITY_SQL", sql.replace(_SETTING, "server_version"))
            assert durability._require_local(conn) is _CommitRoute.AURORA_STORAGE
    finally:
        engine.dispose()


def test_final_commit_on_the_recognised_service_has_no_statement_limit(marked: str, tmp_path: Path) -> None:
    observed: list[str] = []

    def observe(connection: Connection, cursor: object, statement: str, params: object, context: object, many: bool) -> None:
        observed.append(statement)

    with _landscape(marked, tmp_path / "journal.jsonl") as db:
        create_cases(db)
        with durable_transaction(db, confirm=exact_readback) as conn:
            event.listen(conn, "after_cursor_execute", observe)
            conn.exec_driver_sql("SET LOCAL statement_timeout = 5000")
            conn.exec_driver_sql(_INSERT)
            assert conn.exec_driver_sql("SHOW statement_timeout").scalar_one() == "5s"
        assert observed[-1] == "SET LOCAL statement_timeout = '0ms'"
        assert observed.count("SET LOCAL statement_timeout = '0ms'") == 1


@pytest.mark.parametrize("recognised", [True, False])
def test_doctor_reports_the_route_a_run_will_get(cluster: str, recognised: bool) -> None:
    inspection = _inspect_database(
        "landscape_schema", _database(cluster, marker=recognised), probe_landscape_schema, require_authenticated_tls=False
    )
    assert inspection.state is SchemaState.MISSING
    service = "aurora-postgresql" if recognised else "postgresql"
    observed = (
        f"Observed: service={service}, fsync=on, full_page_writes=off, synchronous_commit=on, "
        "synchronous_standby_names=empty, in_recovery=false."
    )
    refusal = "Landscape database cannot confirm durable commits: full_page_writes=off (required: on). "
    guidance = ' See docs/runbooks/database-maintenance.md, "Commit requirements".'
    assert inspection.commit_route == ContractCheck(
        "landscape_commit_route",
        recognised,
        f"Aurora PostgreSQL storage commits. {observed}" if recognised else f"{refusal}{observed}{guidance}",
    )
