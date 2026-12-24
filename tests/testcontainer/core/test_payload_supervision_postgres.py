"""Direct-child supervision on a disposable PostgreSQL authority."""

import pytest
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.core.payload_ledger.test_supervision import SupervisorCases

pytestmark = [pytest.mark.testcontainer, pytest.mark.timing_sensitive]
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresSupervisor(SupervisorCases):
    """The same local process schedules with PostgreSQL transactions."""
