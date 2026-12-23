"""PostgreSQL ends the leases of a worker that left the run, and finds that worker through the indexes."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import event, text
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

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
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


def _rows_dropped(node: dict[str, Any]) -> int:
    """The rows that this plan node and those below it read and compared for nothing."""
    dropped = sum(node.get(f"Rows Removed by {what}", 0) for what in ("Filter", "Join Filter", "Index Recheck"))
    return int(dropped * node["Actual Loops"]) + sum(_rows_dropped(child) for child in node.get("Plans", ()))


def test_the_search_for_failed_rows_never_compares_each_with_every_outcome(db: LandscapeDB) -> None:
    """A joined worker failed one row, beside many finished ones. PostgreSQL may not have counted the tables yet."""
    count = 720
    with db.engine.begin() as conn:
        for table in ("token_work_items", "token_outcomes", "scheduler_events", "run_workers"):
            conn.execute(text(f"ALTER TABLE {table} SET (autovacuum_enabled = false)"))
    setup = make_recorder_with_run(run_id="run-failed-rows", db=db)
    seed_waiting_items(setup, count=count + 1, status=TokenWorkStatus.READY)
    scheduler, seat = setup.factory.scheduler, setup.coordination_token
    run = setup.run_lifecycle.get_run(setup.run_id)
    assert run is not None
    member = setup.factory.run_coordination.admit_follower(
        run_id=setup.run_id, worker_id="peer", config_hash=run.config_hash, window_seconds=80
    )
    owed = scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=300)
    assert owed is not None
    scheduler.mark_failed(member_token=member, work_item_id=owed.work_item_id, expected_lease_owner=member.worker_id)
    claim = claimer(setup, TokenWorkStatus.READY)
    for _ in range(count):
        item = claim()
        assert item is not None
        setup.data_flow.record_token_outcome(
            TokenRef(token_id=item.token_id, run_id=setup.run_id),
            TerminalOutcome.FAILURE,
            TerminalPath.UNROUTED,
            member_token=seat.membership,
            work_item=item,
            error_hash="0123456789abcdef",
        )
        scheduler.mark_failed(member_token=seat.membership, work_item_id=item.work_item_id, expected_lease_owner=seat.worker_id)
    sent: list[tuple[str, Any]] = []

    def capture(_conn: object, _cursor: object, statement: str, parameters: object, _context: object, _many: bool) -> None:
        if "token_outcomes" in statement:
            sent.append((statement, parameters))

    event.listen(db.engine, "before_cursor_execute", capture)
    try:
        found = scheduler.reads.peers_that_left_failed_work(run_id=setup.run_id, caller_owner=seat.worker_id)
    finally:
        event.remove(db.engine, "before_cursor_execute", capture)
    assert found == {member.worker_id: False}
    [(statement, parameters)] = sent
    for state in ("no statistics", "analyzed"):
        with db.engine.begin() as conn:
            if state == "analyzed":
                conn.execute(text("ANALYZE token_work_items, token_outcomes, scheduler_events, run_workers"))
            [[[document]]] = conn.exec_driver_sql(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {statement}", parameters).fetchall()
        plan = document["Plan"]
        dropped, buffers = _rows_dropped(plan), plan["Shared Hit Blocks"] + plan["Shared Read Blocks"]
        print(f"{state}: {dropped} rows compared for nothing, {buffers} buffers")
        assert dropped < 10 * count and buffers < 6 * count, f"{state}: {dropped} rows, {buffers} buffers\n{document}"
