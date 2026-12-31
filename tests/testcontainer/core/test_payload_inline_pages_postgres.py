"""PostgreSQL InlinePages cases on independent connections."""

import pytest
from tests.fixtures.payload_postgres import ledger_db as ledger_db
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.unit.core.payload_ledger.test_inline_pages import InlinePageCases

pytestmark = pytest.mark.testcontainer


class TestPostgresInlinePages(InlinePageCases):
    pass
