"""Operation publications on one disposable PostgreSQL target."""

import pytest
from tests.fixtures.payload_postgres import ledger_db as ledger_db
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.unit.core.landscape.test_operation_payload_publication import OperationCases

pytestmark = pytest.mark.testcontainer


class TestOperationPublicationPostgres(OperationCases):
    """Exercise the same operation writer and durable receipt on PostgreSQL."""
