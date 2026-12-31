"""A late file leaves no lasting mark on the PostgreSQL ledger."""

import pytest
from tests.fixtures import payload_postgres as postgres
from tests.unit.core.payload_ledger.test_late_files import LateFileCases

ledger_db, postgres_url = postgres.ledger_db, postgres.postgres_url
pytestmark = pytest.mark.testcontainer


class TestPostgresLateFiles(LateFileCases):
    pass
