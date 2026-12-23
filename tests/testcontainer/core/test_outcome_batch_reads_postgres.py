"""Run the outcome batch cases in an isolated PostgreSQL schema per case."""

import pytest
from tests.testcontainer.core.test_payload_arbitration_postgres import ledger_db as ledger_db
from tests.testcontainer.core.test_payload_arbitration_postgres import postgres_url as postgres_url
from tests.unit.core.landscape.test_outcome_batch_reads import OutcomeBatchCases

pytestmark = pytest.mark.testcontainer


class TestPostgresOutcomeBatches(OutcomeBatchCases):
    """The token locks of the batch keep the facts stable."""
