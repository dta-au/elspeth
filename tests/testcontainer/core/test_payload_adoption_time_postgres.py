"""The time of an adoption bounds a standstill on PostgreSQL as well."""

import pytest
from tests.testcontainer.core.test_payload_arbitration_postgres import ledger_db as ledger_db
from tests.testcontainer.core.test_payload_arbitration_postgres import postgres_url as postgres_url
from tests.unit.core.payload_ledger.test_adoption_time import AdoptionTimeCases
from tests.unit.core.payload_ledger.test_adoption_time import clock as clock

pytestmark = pytest.mark.testcontainer


class TestPostgresAdoptionTime(AdoptionTimeCases):
    """Run the same proofs on the second dialect."""
