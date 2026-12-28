"""Run the grant cases on a real, isolated PostgreSQL Landscape."""

import pytest
from tests.fixtures import payload_postgres as postgres
from tests.unit.core.payload_ledger.test_grants import GrantCases

ledger_db, postgres_url = postgres.ledger_db, postgres.postgres_url
pytestmark = pytest.mark.testcontainer


class TestPostgresGrants(GrantCases):
    """Use the project PostgreSQL fixture and real file I/O."""
