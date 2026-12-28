"""PostgreSQL AdoptionTime cases on independent connections."""

import pytest
from tests.fixtures.payload_postgres import ledger_db as ledger_db
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.helpers.payload_clock import controlled_clock as controlled_clock
from tests.unit.core.payload_ledger.test_adoption_time import AdoptionTimeCases

pytestmark = pytest.mark.testcontainer


class TestPostgresAdoptionTime(AdoptionTimeCases):
    pass
