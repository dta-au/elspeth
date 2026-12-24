"""Run the grant cases on a real, isolated PostgreSQL Landscape."""

import pytest
from tests.testcontainer.core.test_payload_arbitration_postgres import ledger_db as ledger_db
from tests.testcontainer.core.test_payload_arbitration_postgres import postgres_url as postgres_url
from tests.unit.core.payload_ledger.test_grants import GrantCases

pytestmark = pytest.mark.testcontainer


class TestPostgresGrants(GrantCases):
    """Use the project PostgreSQL fixture and real file I/O."""
