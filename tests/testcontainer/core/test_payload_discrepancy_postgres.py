"""PostgreSQL discrepancy, repair and manual clearance under namespace locks."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_discrepancy import DiscrepancyCases, _miss, _observe, _repair
from tests.unit.core.payload_ledger.test_files import KEY, _Root

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine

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
def ignore_original(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION ignore_original() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_original BEFORE INSERT ON payload_quarantine FOR EACH ROW "
            "WHEN (left(NEW.sha256, 1) = 'b') EXECUTE FUNCTION ignore_original()"
        )


@pytest.fixture
def ignore_repair(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION ignore_repair() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_repair BEFORE UPDATE ON payload_quarantine FOR EACH ROW "
            "WHEN (NEW.repair_event_id IS NOT NULL) EXECUTE FUNCTION ignore_repair()"
        )


class TestPostgresDiscrepancy(DiscrepancyCases):
    """Exercise the shared cases in isolated PostgreSQL schemas."""

    def test_rewritten_actor_with_correct_primary_key_refuses(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import PayloadDiscrepancyError, record_discrepancy_on

        with root.db.write_connection() as conn:
            conn.exec_driver_sql(
                "CREATE FUNCTION change_actor() RETURNS trigger AS $$ BEGIN NEW.actor_id := 'other'; RETURN NEW; END; $$ LANGUAGE plpgsql"
            )
            conn.exec_driver_sql(
                "CREATE TRIGGER change_actor BEFORE INSERT ON payload_audit_events FOR EACH ROW EXECUTE FUNCTION change_actor()"
            )
            with pytest.raises(PayloadDiscrepancyError):
                record_discrepancy_on(
                    conn, root.binding, sha256=KEY, incarnation=1, operation_id="work", reason="missing", actor_id="planner"
                )
            assert conn.execute(select(events)).all() == []
            assert conn.execute(select(quarantine)).all() == []

    def test_repair_cannot_close_the_quarantine_with_a_rewritten_link(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import PayloadDiscrepancyError

        _, pending, observed = _miss(root)
        _observe(root, pending, observed)
        with root.db.write_connection() as conn:
            conn.exec_driver_sql(
                "CREATE FUNCTION premature_clearance() RETURNS trigger AS $$ BEGIN "
                "INSERT INTO payload_audit_events VALUES ('unexpected', NEW.namespace, NEW.sha256, "
                "'CLEARANCE', 'other', 'other', now(), '{}'); NEW.clearance_event_id := 'unexpected'; "
                "RETURN NEW; END; $$ LANGUAGE plpgsql"
            )
            conn.exec_driver_sql(
                "CREATE TRIGGER premature_clearance BEFORE UPDATE ON payload_quarantine FOR EACH ROW "
                "WHEN (NEW.repair_event_id IS NOT NULL) EXECUTE FUNCTION premature_clearance()"
            )
        with pytest.raises(PayloadDiscrepancyError):
            _repair(root, observed)
        with root.db.connection() as conn:
            assert conn.execute(select(quarantine.c.repair_event_id, quarantine.c.clearance_event_id)).one() == (None, None)
