"""PostgreSQL measures the work a run still owes in one statement."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_remaining_work import (
    scenario_a_dead_peers_sink_leases_are_handoffs_until_they_are_taken_back,
    scenario_the_work_of_a_run_is_measured_in_one_statement,
)

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def db() -> Iterator[LandscapeDB]:
    with postgres_test_target(driver="psycopg") as url:
        database = LandscapeDB.from_url(url)
        try:
            yield database
        finally:
            database.close()


def test_the_work_of_a_run_is_measured_in_one_statement(db: LandscapeDB) -> None:
    scenario_the_work_of_a_run_is_measured_in_one_statement(db=db)


def test_a_dead_peers_sink_leases_are_handoffs_until_they_are_taken_back(db: LandscapeDB) -> None:
    scenario_a_dead_peers_sink_leases_are_handoffs_until_they_are_taken_back(db=db)
