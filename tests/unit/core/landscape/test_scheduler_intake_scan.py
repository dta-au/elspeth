"""What an intake pass finds among the held rows, and that rows already adopted cost it nothing."""

from __future__ import annotations

from functools import partial

from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from tests.fixtures.landscape import RecorderSetup, expire_leader_seat, make_recorder_with_run
from tests.helpers.claim_queue import intake_plan, seed_waiting_items
from tests.helpers.sqlite_steps import sqlite_steps


def _found(setup: RecorderSetup) -> list[str]:
    return [item.work_item_id for item in setup.factory.scheduler.list_pending_blocked_barrier_items(run_id=setup.run_id)]


def test_an_intake_finds_the_rows_nobody_adopted_in_order() -> None:
    setup = make_recorder_with_run(run_id="run-claims")
    order = seed_waiting_items(setup, count=32, status=TokenWorkStatus.BLOCKED, adopted=7)
    assert _found(setup) == order[7:]


def test_a_new_leader_finds_what_the_former_left_and_gave_back() -> None:
    """The former leader adopted some rows and died. Its epoch still counts as adoption."""
    setup = make_recorder_with_run(run_id="run-claims")
    order = seed_waiting_items(setup, count=16, status=TokenWorkStatus.BLOCKED, adopted=5)
    expire_leader_seat(setup.db, setup.run_id)
    successor = RunCoordinationRepository(setup.db.engine).acquire_run_leadership(
        run_id=setup.run_id, worker_id="worker:run-claims:successor", window_seconds=300, entry_point="resume"
    )
    assert successor.leader_epoch > setup.coordination_token.leader_epoch
    assert _found(setup) == order[5:]

    # Its restore gives back a row whose hold was never written.
    scheduler = setup.factory.scheduler
    assert scheduler.reset_adoption_marker_to_pending(work_item_ids=[order[2]], coordination_token=successor) == 1
    assert _found(setup) == [order[2], *order[5:]]


def test_adopted_rows_do_not_add_to_the_work_of_an_intake_pass() -> None:
    steps = []
    for adopted in (40, 800):
        setup = make_recorder_with_run(run_id="run-claims")
        seed_waiting_items(setup, count=adopted + 4, status=TokenWorkStatus.BLOCKED, adopted=adopted)
        steps.append(sqlite_steps(setup.db.engine, partial(_found, setup)))
    few, many = steps
    assert many == few


def test_the_intake_reads_its_index_without_a_sort() -> None:
    setup = make_recorder_with_run(run_id="run-claims")
    seed_waiting_items(setup, count=40, status=TokenWorkStatus.BLOCKED, adopted=30)
    plan = intake_plan(setup, "EXPLAIN QUERY PLAN")
    assert "ix_token_work_items_intake" in plan and "TEMP B-TREE" not in plan, plan
