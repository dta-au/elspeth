"""PostgreSQL Semantics checks on isolated schemas."""

from pathlib import Path

import pytest
from sqlalchemy import select
from tests.fixtures import payload_postgres
from tests.fixtures.run_payload_admission import promoted, staged
from tests.helpers.payload_writes import _another_process
from tests.unit.core.payload_ledger.test_semantics import SemanticCases

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table as uses

pytestmark = pytest.mark.testcontainer
ledger_db = payload_postgres.ledger_db
postgres_url = payload_postgres.postgres_url


class TestPostgresSemantics(SemanticCases):
    """Use the same evidence checks as SQLite."""

    def test_read_committed_can_mix_statement_snapshots(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = staged(ledger_db, tmp_path)
        key = stage.store.store(b"new")
        with _another_process(ledger_db) as other, other.read_only_connection() as conn:
            assert conn.get_isolation_level() == "READ COMMITTED"
            assert conn.scalars(select(uses.c.digest)).all() == []
            promoted(stage)
            assert conn.scalars(select(uses.c.digest)).all() == [key]
