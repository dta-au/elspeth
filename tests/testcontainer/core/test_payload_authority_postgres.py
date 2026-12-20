"""PostgreSQL holder lifecycle and concurrent first reservation."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import Connection, create_engine, event, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_authority import AuthorityCases, _reserve

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import payload_holders_table
from elspeth.core.payload_ledger.authority import PayloadAuthority, PayloadAuthorityError
from elspeth.core.payload_ledger.provisioning import provision_payload_root

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"ledger_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:
        yield db


@pytest.fixture
def skip_write(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_write() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_creation BEFORE INSERT ON payload_holders FOR EACH ROW "
            "WHEN (NEW.request_id='skip') EXECUTE FUNCTION skip_write()"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_retirement BEFORE UPDATE ON payload_holders FOR EACH ROW "
            "WHEN (NEW.retirement_id='skip') EXECUTE FUNCTION skip_write()"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_invalidation BEFORE UPDATE ON payload_attempts FOR EACH ROW "
            "WHEN (NEW.disposition_id='partial') EXECUTE FUNCTION skip_write()"
        )


class TestPostgresAuthority(AuthorityCases):
    """Run the same cases on PostgreSQL."""


@pytest.mark.parametrize("request_id", ["create", "other"])
def test_concurrent_creator_rechecks_first_generation(ledger_db: LandscapeDB, tmp_path: Path, request_id: str) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "payload")
    inspected = Event()

    def concurrent_reservation() -> PayloadAuthority:
        with ledger_db.write_connection() as second:

            @event.listens_for(second, "after_cursor_execute")
            def observe(connection: Connection, cursor: object, statement: str, params: object, context: object, many: bool) -> None:
                if "FROM payload_holders" in statement and "FOR UPDATE" in statement:
                    inspected.set()

            return _reserve(second, binding, request_id=request_id, expires_at=until)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with ledger_db.write_connection() as first:
            until = read_landscape_decision_time(first) + timedelta(minutes=10)
            admitted = _reserve(first, binding, expires_at=until)
            retry = pool.submit(concurrent_reservation)
            # The second holder lookup observed no committed first row.
            assert inspected.wait(30)
        if request_id == "create":
            assert retry.result() == admitted
        else:
            with pytest.raises(PayloadAuthorityError):
                retry.result()
        with ledger_db.engine.connect() as conn:
            assert conn.execute(select(payload_holders_table.c.generation)).scalars().all() == [1]


def test_rewritten_reservation_does_not_commit_another_owner(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "payload")
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE FUNCTION change_owner() RETURNS trigger AS $$ BEGIN NEW.owner_id := 'other'; RETURN NEW; END; $$ LANGUAGE plpgsql"
        )
        conn.exec_driver_sql("CREATE TRIGGER change_owner BEFORE INSERT ON payload_holders FOR EACH ROW EXECUTE FUNCTION change_owner()")
        with pytest.raises(PayloadAuthorityError):
            _reserve(conn, binding)
        assert conn.execute(select(payload_holders_table)).all() == []
