"""Run result payload controls in an isolated PostgreSQL schema per case."""

import pytest
from tests.testcontainer.core.test_payload_arbitration_postgres import ledger_db as ledger_db
from tests.testcontainer.core.test_payload_arbitration_postgres import postgres_url as postgres_url
from tests.unit.core.landscape.test_result_payloads import ResultPayloadCases

pytestmark = pytest.mark.testcontainer


class TestPostgresResults(ResultPayloadCases):
    """Exercise fenced writes, durable replay and independent readers."""
