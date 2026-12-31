"""The leader reads the losses it has not replayed before each claim, so adopted ones must cost nothing."""

from __future__ import annotations

from functools import partial

from tests.fixtures.landscape import make_recorder_with_run
from tests.helpers.claim_queue import replay_losses, replay_plan, seed_group_losses
from tests.helpers.sqlite_steps import sqlite_steps


def test_the_replay_reads_only_unadopted_losses_in_their_order() -> None:
    setup = make_recorder_with_run(run_id="run-losses")
    expected = seed_group_losses(setup, adopted=20, waiting=9)
    assert len(expected) == 9
    assert replay_losses(setup) == expected
    plan = replay_plan(setup, "EXPLAIN QUERY PLAN")
    assert "ix_group_losses_unadopted" in plan and "TEMP B-TREE" not in plan, plan


def test_adopted_losses_do_not_add_to_the_work_of_the_replay() -> None:
    steps = []
    for adopted in (40, 800):
        setup = make_recorder_with_run(run_id="run-losses")
        seed_group_losses(setup, adopted=adopted, waiting=2)
        steps.append(sqlite_steps(setup.db.engine, partial(replay_losses, setup)))
    few, many = steps
    assert many == few
