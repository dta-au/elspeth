"""Semantic evidence and owner retirement on a disposable PostgreSQL schema."""

from pathlib import Path

import pytest
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.core.payload_ledger.test_runtime import promoted, staged
from tests.unit.core.payload_ledger.test_semantics import SemanticCases

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.semantics import PayloadEvidenceError, require_complete_on

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresSemantics(SemanticCases):
    """Run the same ownership and snapshot checks against PostgreSQL."""

    def test_report_refuses_to_mix_statement_snapshots(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = staged(ledger_db, tmp_path)
        promoted(stage)
        binding = stage.admission.binding
        with ledger_db.read_only_connection() as conn, pytest.raises(PayloadEvidenceError, match="stable PostgreSQL snapshot"):
            assert conn.get_isolation_level() == "READ COMMITTED"
            require_complete_on(conn, binding)
