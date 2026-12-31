"""Run the source and output publication checks on isolated PostgreSQL schemas."""

import pytest
from tests.fixtures.payload_postgres import ledger_db as ledger_db
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.unit.core.landscape.test_token_payload_publication import SourcePublicationCases

pytestmark = pytest.mark.testcontainer


class TestPostgresSourcePublications(SourcePublicationCases):
    """A new schema and payload namespace per case."""
