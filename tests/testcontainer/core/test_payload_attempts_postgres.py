"""PostgreSQL Attempts checks on isolated schemas."""

from pathlib import Path

import pytest
from sqlalchemy import select
from tests.fixtures import payload_postgres
from tests.fixtures.run_payload_admission import promoted, staged
from tests.unit.core.payload_ledger.test_attempts import AttemptCases

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table, run_workers_table, runs_table

pytestmark = pytest.mark.testcontainer
ledger_db = payload_postgres.ledger_db
postgres_url = payload_postgres.postgres_url


class TestPostgresAttempts(AttemptCases):
    """Use the same evidence checks as SQLite."""

    @pytest.mark.parametrize("rewrite", ["NEW.digest := repeat('1',64); RETURN NEW", "RETURN NULL"])
    def test_altered_or_omitted_use_aborts_all_inputs(self, ledger_db: LandscapeDB, tmp_path: Path, rewrite: str) -> None:
        context = staged(ledger_db, tmp_path)
        context.store.store(b"first")
        key = context.store.store(b"second")
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql(f"CREATE FUNCTION alter_use() RETURNS trigger AS $$ BEGIN {rewrite}; END; $$ LANGUAGE plpgsql")
            conn.exec_driver_sql(
                f"CREATE TRIGGER alter_use BEFORE INSERT ON payload_uses FOR EACH ROW WHEN (NEW.digest='{key}') EXECUTE FUNCTION alter_use()"
            )
        with pytest.raises((AuditIntegrityError, PayloadAdmissionError)):
            promoted(context)
        with ledger_db.read_only_connection() as conn:
            for table in (runs_table, payload_uses_table, run_workers_table):
                assert conn.execute(select(table)).first() is None
