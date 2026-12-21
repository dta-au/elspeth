"""File-backed acquisitions and exact readback on the PostgreSQL ledger."""

import pytest
from tests.testcontainer.core.test_payload_arbitration_postgres import ledger_db as ledger_db
from tests.testcontainer.core.test_payload_arbitration_postgres import postgres_url as postgres_url
from tests.unit.core.payload_ledger.test_store import StoreCases

pytestmark = pytest.mark.testcontainer


class TestPostgresStore(StoreCases):
    pass
