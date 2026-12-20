"""PostgreSQL coverage for independent payload attempts."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_attempts import AttemptCases, X, _Ledger

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_attempts_table, payload_digests_table
from elspeth.core.payload_ledger.attempts import PayloadAttemptError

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
def ignore_second_claim(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_claim() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_second BEFORE INSERT ON payload_claims FOR EACH ROW "
            "WHEN (left(NEW.sha256, 1) = '2') EXECUTE FUNCTION skip_claim()"
        )


@pytest.fixture
def ignore_seal(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_seal() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_seal BEFORE UPDATE ON payload_attempts FOR EACH ROW "
            "WHEN (NEW.state = 'SEALED') EXECUTE FUNCTION skip_seal()"
        )


class TestPostgresAttempts(AttemptCases):
    """Run the shared cases in isolated PostgreSQL schemas."""

    def test_same_row_count_with_rewritten_temp_fails_admission(self, ledger: _Ledger) -> None:
        """A PostgreSQL trigger can silently change an INSERT's identity before RETURNING."""
        with ledger.db.write_connection() as conn:
            conn.exec_driver_sql(
                "CREATE FUNCTION change_temp() RETURNS trigger AS $$ BEGIN "
                "NEW.temp_id := '11111111111111111111111111111111'; RETURN NEW; END; $$ LANGUAGE plpgsql"
            )
            conn.exec_driver_sql(
                "CREATE TRIGGER rewrite_temp BEFORE INSERT ON payload_acquisitions FOR EACH ROW EXECUTE FUNCTION change_temp()"
            )
        with pytest.raises(PayloadAttemptError, match="exact coverage"):
            ledger.claim(X)
        with ledger.db.connection() as conn:
            assert conn.execute(select(payload_attempts_table)).first() is None
            assert conn.execute(select(payload_digests_table)).first() is None
