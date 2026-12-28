"""PostgreSQL PayloadLedger checks on isolated schemas."""

import pytest
from tests.fixtures.payload_postgres import ledger_db as ledger_db
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.unit.core.landscape.payload_ledger_cases import PayloadLedgerSchemaCases

pytestmark = pytest.mark.testcontainer


class TestPostgresPayloadLedger(PayloadLedgerSchemaCases):
    """Use the same evidence checks as SQLite."""
