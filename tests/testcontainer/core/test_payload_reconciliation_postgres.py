"""Local orphan reconciliation against a disposable PostgreSQL authority."""

import pytest
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.core.payload_ledger.test_reconciliation import ReconciliationCases
from tests.unit.core.payload_ledger.test_reconciliation import root as root

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresReconciliation(ReconciliationCases):
    """Run the same filesystem and committed-state assertions on PostgreSQL."""
