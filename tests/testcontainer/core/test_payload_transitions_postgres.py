"""PostgreSQL digest guard and caller-owned transition cases."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_digest_state_graph import DigestStateGraphCases
from tests.unit.core.payload_ledger.test_transitions import TransitionCases

from elspeth.core.landscape.database import LandscapeDB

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
def ignore_decision_insert(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_decision() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_decision BEFORE INSERT ON payload_audit_events "
            "FOR EACH ROW WHEN (NEW.event_kind = 'DECISION') EXECUTE FUNCTION skip_decision()"
        )


class TestPostgresDigestStateGraph(DigestStateGraphCases):
    """Exercise the digest guard on PostgreSQL."""


class TestPostgresTransitions(TransitionCases):
    """Exercise transitions on PostgreSQL."""
