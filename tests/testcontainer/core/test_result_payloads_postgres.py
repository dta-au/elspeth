"""Run result payload controls in an isolated PostgreSQL schema per case."""

import pytest
from tests.fixtures.payload_postgres import ledger_db as ledger_db
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.fixtures.payload_results import result_writer as result_writer
from tests.unit.core.landscape.test_result_payloads import ResultPayloadCases

pytestmark = pytest.mark.testcontainer


class TestPostgresResults(ResultPayloadCases):
    """Exercise fenced writes, durable replay and independent readers."""
