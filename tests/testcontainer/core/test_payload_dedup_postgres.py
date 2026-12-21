"""PostgreSQL deduplication and purge on a disposable local payload root."""

import pytest
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.core.payload_ledger.test_dedup import DedupCases

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresDedup(DedupCases):
    """Independent PostgreSQL connections."""
