"""Which waiting item a claim takes, and that finding it does not cost more when more wait."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from elspeth.contracts.scheduler import TokenWorkStatus
from tests.fixtures.landscape import make_recorder_with_run
from tests.helpers.claim_queue import CLAIM_INDEX, candidate_plan, claimer, seed_waiting_items
from tests.helpers.sqlite_steps import sqlite_steps

_WAITING = pytest.mark.parametrize("status", [TokenWorkStatus.READY, TokenWorkStatus.PENDING_SINK])


@_WAITING
def test_claims_follow_the_whole_order_ties_included(status: TokenWorkStatus) -> None:
    setup = make_recorder_with_run(run_id="run-claims")
    expected = seed_waiting_items(setup, count=32, status=status)
    claim = claimer(setup, status)
    claimed = []
    while (item := claim()) is not None:
        claimed.append(item.work_item_id)
    assert claimed == expected


def test_an_item_that_is_not_yet_available_is_passed_over() -> None:
    setup = make_recorder_with_run(run_id="run-claims")
    later, *expected = seed_waiting_items(setup, count=16, status=TokenWorkStatus.READY, first_available_later=True)
    claim = claimer(setup, TokenWorkStatus.READY)
    claimed = []
    while (item := claim()) is not None:
        claimed.append(item.work_item_id)
    assert claimed == expected
    assert later not in claimed


@_WAITING
def test_a_claim_does_the_same_work_whatever_the_number_waiting(status: TokenWorkStatus) -> None:
    steps = []
    for count in (40, 800):
        setup = make_recorder_with_run(run_id="run-claims")
        seed_waiting_items(setup, count=count, status=status)
        steps.append(sqlite_steps(setup.db.engine, claimer(setup, status)))
    few, many = steps
    assert few < many * 1.1 and many < few * 1.1


@_WAITING
def test_a_claim_reads_the_index_of_its_waiting_items_without_a_sort(status: TokenWorkStatus) -> None:
    plans = []
    for indexed in (True, False):
        # A second store for the control: SQLite keeps the text of a plan it
        # has explained before, although the index is gone.
        setup = make_recorder_with_run(run_id="run-claims")
        seed_waiting_items(setup, count=40, status=status)
        if not indexed:
            with setup.db.engine.begin() as conn:
                conn.execute(text(f"DROP INDEX {CLAIM_INDEX[status]}"))
        plans.append(candidate_plan(setup, status, "EXPLAIN QUERY PLAN"))
    plan, control = plans
    assert f"{CLAIM_INDEX[status]} " in plan and "TEMP B-TREE" not in plan, plan
    assert "TEMP B-TREE" in control, control
