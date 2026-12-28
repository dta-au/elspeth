"""One check covers a page of payload reads on PostgreSQL as well."""

import pytest
from tests.fixtures.payload_postgres import ledger_db as ledger_db
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.unit.core.payload_ledger.test_read_pages import ReadPageCases

pytestmark = pytest.mark.testcontainer


class TestPostgresReadPages(ReadPageCases):
    """Run the same proofs on the second dialect."""
