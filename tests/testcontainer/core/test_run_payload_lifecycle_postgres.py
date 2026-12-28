"""PostgreSQL RunPayloadLifecycle checks on isolated schemas."""

import pytest
from tests.fixtures.payload_postgres import ledger_db as ledger_db
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.unit.core.landscape.test_run_payload_lifecycle import LifecycleCases

pytestmark = pytest.mark.testcontainer


class TestPostgresRunPayloadLifecycle(LifecycleCases):
    """Use the same evidence checks as SQLite."""
