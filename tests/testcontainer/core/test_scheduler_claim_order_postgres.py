"""PostgreSQL finds the next waiting item in the claim-order index, with and without statistics."""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from pathlib import Path

import pytest
from sqlalchemy import text
from tests.fixtures.landscape import make_recorder_with_run
from tests.helpers.claim_queue import CLAIM_INDEX, candidate_plan, claimer, seed_waiting_items
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline.test_sibling_order import exercise_sibling_resume

from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer
_WAITING = pytest.mark.parametrize("status", [TokenWorkStatus.READY, TokenWorkStatus.PENDING_SINK])


def test_postgres_split_claims_survive_lease_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the production multi-value INSERT, restart and reclaim on PostgreSQL."""
    with postgres_test_target(driver="psycopg") as url:
        exercise_sibling_resume(tmp_path, monkeypatch, database_url=url)


@pytest.fixture
def db() -> Iterator[LandscapeDB]:
    with postgres_test_target(driver="psycopg") as url:
        database = LandscapeDB.from_url(url)
        try:
            yield database
        finally:
            database.close()


@_WAITING
def test_claims_follow_the_whole_order_ties_included(db: LandscapeDB, status: TokenWorkStatus) -> None:
    setup = make_recorder_with_run(run_id="run-claims", db=db)
    expected = seed_waiting_items(setup, count=32, status=status)
    claim = claimer(setup, status)
    claimed = []
    while (item := claim()) is not None:
        claimed.append(item.work_item_id)
    assert claimed == expected


@_WAITING
@pytest.mark.parametrize("finished", [0, 4000], ids=["only-waiting-items", "beside-finished-items"])
def test_a_claim_reads_the_index_of_its_waiting_items_without_a_sort(db: LandscapeDB, status: TokenWorkStatus, finished: int) -> None:
    """Without statistics, with statistics from before the items waited, and with fresh ones."""
    with db.engine.begin() as conn:
        conn.execute(text("ALTER TABLE token_work_items SET (autovacuum_enabled = false)"))
    setup = make_recorder_with_run(run_id="run-claims", db=db)
    if finished:
        seed_waiting_items(setup, count=finished, status=TokenWorkStatus.READY)
        with db.engine.begin() as conn:
            conn.execute(text("UPDATE token_work_items SET status = 'terminal'"))
    waiting = partial(seed_waiting_items, setup, status=status, start=finished)
    plans = {}

    def explain(state: str) -> None:
        plans[state] = candidate_plan(setup, status, "EXPLAIN")
        plans[f"{state}, generic"] = candidate_plan(setup, status, "EXPLAIN", generic=True)

    analyze = text("ANALYZE token_work_items")
    with db.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM pg_stats WHERE tablename = 'token_work_items'")).scalar_one() == 0
    if finished:
        with db.engine.begin() as conn:
            conn.execute(analyze)
        waiting(count=2000)
        explain("statistics from before")
        with db.engine.begin() as conn:
            conn.execute(text("DELETE FROM pg_statistic WHERE starelid = 'token_work_items'::regclass"))
    else:
        waiting(count=2000)
    explain("no statistics")
    with db.engine.begin() as conn:
        conn.execute(analyze)
    explain("fresh statistics")
    for state, plan in plans.items():
        print(f"{status.value}, {state}:\n{plan}\n")
        assert f"{CLAIM_INDEX[status]} " in plan and "Sort" not in plan, f"{state}:\n{plan}"
