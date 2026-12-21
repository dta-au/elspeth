"""Real PostgreSQL caller transactions for purge reservations and permits."""

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_issuance import IssuanceCases, _open, _prior_reservation

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.payload_ledger import issuance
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
def suppressed_writes(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_write() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_permit BEFORE INSERT ON payload_permits FOR EACH ROW "
            "WHEN (NEW.issuance_id = 'omitted') EXECUTE FUNCTION skip_write()"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_terminal BEFORE UPDATE ON payload_members FOR EACH ROW "
            "WHEN (NEW.terminal_id = 'omitted') EXECUTE FUNCTION skip_write()"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_transfer BEFORE UPDATE ON payload_reservations FOR EACH ROW "
            "WHEN (NEW.epoch_id = 'omitted') EXECUTE FUNCTION skip_write()"
        )


class TestPostgresIssuance(IssuanceCases):
    """Run the same cases on a fresh schema per test."""

    def test_rewritten_permit_identity_rolls_back(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        held = _prior_reservation(ledger_db, binding, _open(ledger_db, binding))
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql(
                "CREATE FUNCTION rewrite_id() RETURNS trigger AS $$ BEGIN NEW.issuance_id := 'different'; "
                "RETURN NEW; END; $$ LANGUAGE plpgsql"
            )
            conn.exec_driver_sql(
                "CREATE TRIGGER rewrite_permit BEFORE INSERT ON payload_permits FOR EACH ROW EXECUTE FUNCTION rewrite_id()"
            )
            with pytest.raises(issuance.PayloadIssuanceError):
                issuance.issue_on(conn, binding, held, issuance_id="request")
            assert conn.execute(select(permits)).first() is None
