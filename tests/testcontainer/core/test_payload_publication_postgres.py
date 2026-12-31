"""PostgreSQL owner readback and deadline issuance."""

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.fixtures import payload_postgres
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.helpers.payload_writes import _leader, _row, _source
from tests.unit.core.payload_ledger.test_publication import PublicationCases

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import payload_uses_table, rows_table, run_coordination_table, tokens_table

ledger_db = payload_postgres.ledger_db
pytestmark = pytest.mark.testcontainer


class TestPostgresPublication(PublicationCases):
    def test_silently_rewritten_role_rolls_back_the_owner(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        _source(store)
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql(
                "CREATE FUNCTION change_role() RETURNS trigger AS $$ BEGIN "
                "NEW.site := left(NEW.site,64) || repeat('0',64); RETURN NEW; END; $$ LANGUAGE plpgsql"
            )
            conn.exec_driver_sql("CREATE TRIGGER rewrite_role BEFORE INSERT ON payload_uses FOR EACH ROW EXECUTE FUNCTION change_role()")
        with pytest.raises(AuditIntegrityError, match="sites"):
            _row(store, "row", {"id": 1})
        with ledger_db.read_only_connection() as conn:
            for table in (rows_table, tokens_table, payload_uses_table):
                assert not conn.execute(select(table)).all()

    def test_registration_renews_live_authority_from_database_clock(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, leader = _leader(ledger_db, tmp_path)
        with ledger_db.read_only_connection() as conn:
            start = read_landscape_decision_time(conn)
        store.store(b"registered")
        with ledger_db.read_only_connection() as conn:
            seat = conn.execute(select(run_coordination_table)).one()
            assert (seat.leader_worker_id, seat.leader_epoch) == (leader.worker_id, leader.leader_epoch)
            sample = seat.leader_heartbeat_expires_at - timedelta(seconds=store.policy.window_seconds)
            assert start <= sample <= read_landscape_decision_time(conn)
