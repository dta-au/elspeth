"""Run child publication controls on an isolated PostgreSQL schema per case."""

import pytest
from tests.testcontainer.core.test_payload_arbitration_postgres import ledger_db as ledger_db
from tests.testcontainer.core.test_payload_arbitration_postgres import postgres_url as postgres_url
from tests.unit.core.landscape.test_token_payload_controls import ChildPublicationCases

pytestmark = pytest.mark.testcontainer


class TestPostgresChildPublications(ChildPublicationCases):
    """Use real fenced repository transactions and registered payload storage."""
