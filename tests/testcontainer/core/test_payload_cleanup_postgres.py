"""PostgreSQL Cleanup checks on isolated schemas."""

import pytest
from tests.fixtures.payload_postgres import ledger_db as ledger_db
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.unit.core.payload_ledger.test_cleanup import CleanupCases

pytestmark = pytest.mark.testcontainer


class TestPostgresCleanup(CleanupCases):
    """Use the same evidence checks as SQLite."""
