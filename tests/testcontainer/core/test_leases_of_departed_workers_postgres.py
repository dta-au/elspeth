"""PostgreSQL ends the leases of a worker that left the run, and finds that worker through the indexes."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import text
from tests.fixtures.landscape import make_recorder_with_run
from tests.helpers.claim_queue import claimer, seed_waiting_items
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_leases_of_departed_workers import (
    _add_departed_workers,
    holder_plan,
    scenario_a_departure_in_another_run,
    scenario_a_joined_workers_row,
    scenario_a_row_that_a_joined_worker_failed,
    scenario_the_next_leader_takes_every_row,
)

from elspeth.contracts.scheduler import TokenWorkStatus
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


@pytest.mark.parametrize("ended", ["error", "kill"])
def test_the_next_leader_takes_every_row_of_the_former_one(db: LandscapeDB, ended: str) -> None:
    scenario_the_next_leader_takes_every_row(ended, db=db)


@pytest.mark.parametrize("state", ["departed", "evicted", "living", "without a heartbeat", "without a registration"])
def test_a_joined_workers_row_is_taken_back_only_when_its_lease_has_ended(db: LandscapeDB, state: str) -> None:
    scenario_a_joined_workers_row(state, db=db)


@pytest.mark.parametrize("state", ["departed", "evicted", "living", "decided"])
def test_a_row_that_a_joined_worker_failed_is_taken_back_only_when_it_has_left(db: LandscapeDB, state: str) -> None:
    scenario_a_row_that_a_joined_worker_failed(state, db=db)


def test_a_departure_in_another_run_ends_no_lease_here(db: LandscapeDB) -> None:
    scenario_a_departure_in_another_run(db=db)


def test_the_holders_that_left_are_found_through_the_indexes(db: LandscapeDB) -> None:
    """The leader itself holds many rows, as while it writes an output, and three workers have left."""
    setup = make_recorder_with_run(run_id="run-holders", db=db)
    seed_waiting_items(setup, count=2000, status=TokenWorkStatus.PENDING_SINK)
    claim = claimer(setup, TokenWorkStatus.PENDING_SINK)
    for _ in range(1000):
        assert claim() is not None
    _add_departed_workers(setup, 3)
    plans = {"no statistics": holder_plan(setup, "EXPLAIN")}
    with db.engine.begin() as conn:
        conn.execute(text("ANALYZE token_work_items, run_workers"))
    plans["analyzed"] = holder_plan(setup, "EXPLAIN")
    for state, plan in plans.items():
        print(f"{state}:\n{plan}\n")
        assert "Seq Scan on token_work_items" not in plan and "lease_owner" in plan.partition("token_work_items")[2], f"{state}:\n{plan}"
