"""Run the held seat cases in an isolated PostgreSQL schema per case."""

import pytest
from tests.testcontainer.core.test_payload_arbitration_postgres import ledger_db as ledger_db
from tests.testcontainer.core.test_payload_arbitration_postgres import postgres_url as postgres_url
from tests.unit.engine.orchestrator.test_held_seat_lock import HeldSeatCases

pytestmark = pytest.mark.testcontainer


class TestPostgresHeldSeat(HeldSeatCases):
    """The leader's transaction holds the row lock of the seat."""
