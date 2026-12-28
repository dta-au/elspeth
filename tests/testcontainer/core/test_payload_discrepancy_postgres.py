"""PostgreSQL refusal evidence must survive exact readback on the writing connection."""

from pathlib import Path

import pytest
from sqlalchemy import select
from tests.fixtures import payload_postgres
from tests.fixtures.payload_files import DATA, KEY
from tests.fixtures.run_payload_admission import WEB_POLICY, promoted, staged
from tests.helpers.payload_writes import _another_process, owner_uses
from tests.unit.core.payload_ledger.test_active_quarantine import refuse
from tests.unit.core.payload_ledger.test_discrepancy import DiscrepancyCases

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_refusals_table, run_attributions_table, run_coordination_table, runs_table

pytestmark = pytest.mark.testcontainer
ledger_db = payload_postgres.ledger_db
postgres_url = payload_postgres.postgres_url


class TestPostgresDiscrepancy(DiscrepancyCases):
    @pytest.mark.parametrize(
        "table,change",
        [
            ("run_attributions", "NEW.initiated_by_user_id := 'different'"),
            ("run_attributions", "NEW.auth_provider_type := 'oidc'"),
            ("payload_uses", "NEW.digest := repeat('a',64)"),
            ("payload_uses", "RETURN NULL"),
        ],
    )
    def test_admission_actor_and_file_evidence_are_exact(self, ledger_db: LandscapeDB, tmp_path: Path, table: str, change: str) -> None:
        context = staged(ledger_db, tmp_path, policy=WEB_POLICY)
        assert context.store.store_as(DATA, field_name="input", critical=True) == KEY
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql(
                f"CREATE FUNCTION substitute() RETURNS trigger AS $body$ BEGIN {change}; RETURN NEW; END; $body$ LANGUAGE plpgsql"
            )
            conn.exec_driver_sql(f"CREATE TRIGGER substitute BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION substitute()")
        with pytest.raises((AuditIntegrityError, PayloadAdmissionError)):
            promoted(context)
        with _another_process(ledger_db) as other:
            assert owner_uses(other, "RUN", context.run_id) == set()
            with other.read_only_connection() as conn:
                for record in (runs_table, run_attributions_table, run_coordination_table):
                    assert conn.scalar(select(record.c.run_id).where(record.c.run_id == context.run_id)) is None
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql(f"DROP TRIGGER substitute ON {table}")
        store = context.activate(token=promoted(context))
        assert owner_uses(ledger_db, "RUN", store.run_id) == {
            (store.binding.namespace, "RUN", store.run_id, p, "", KEY) for p in ("CONTENT", "SUPPLIED")
        }
        assert store.retrieve(KEY) == DATA

    @pytest.mark.parametrize("change", ["NEW.worker_id := 'other'", "NEW.digest := repeat('a',64)", "NEW.row_id := 'other'", "RETURN NULL"])
    def test_same_key_substitution_rolls_back(self, ledger_db: LandscapeDB, tmp_path: Path, change: str) -> None:
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql(f"CREATE FUNCTION substitute() RETURNS trigger AS $$ BEGIN {change}; RETURN NEW; END; $$ LANGUAGE plpgsql")
            conn.exec_driver_sql("CREATE TRIGGER substitute BEFORE INSERT ON payload_refusals FOR EACH ROW EXECUTE FUNCTION substitute()")
        with pytest.raises(AuditIntegrityError, match="refusal was not retained"):
            refuse(ledger_db, tmp_path)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(payload_refusals_table)).all() == []
