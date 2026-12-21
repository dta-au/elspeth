"""Committed attempt and staging cleanup on disposable PostgreSQL schemas."""

import pytest
from tests.testcontainer.core.test_payload_arbitration_postgres import ledger_db as ledger_db
from tests.testcontainer.core.test_payload_arbitration_postgres import postgres_url as postgres_url
from tests.unit.core.payload_ledger.test_cleanup import CleanupCases

pytestmark = pytest.mark.testcontainer


class TestPostgresCleanup(CleanupCases):
    """Run the same proofs on the second dialect."""
