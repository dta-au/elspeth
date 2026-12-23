"""Pages of publications of an executing RUN on PostgreSQL."""

import pytest
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.core.payload_ledger.test_inline_pages import InlinePageCases

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresInlinePages(InlinePageCases):
    """PostgreSQL."""
