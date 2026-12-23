"""PostgreSQL finds the next waiting item in the claim-order index, with and without statistics."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import text
from tests.fixtures.landscape import make_recorder_with_run
from tests.helpers.claim_queue import candidate_plan, claimer, seed_waiting_items
from tests.helpers.postgres_target import postgres_test_target

from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer
_WAITING = pytest.mark.parametrize("status", [TokenWorkStatus.READY, TokenWorkStatus.PENDING_SINK])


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
def test_a_claim_reads_the_claim_order_index_without_a_sort(db: LandscapeDB, status: TokenWorkStatus) -> None:
    with db.engine.begin() as conn:
        conn.execute(text("ALTER TABLE token_work_items SET (autovacuum_enabled = false)"))
    setup = make_recorder_with_run(run_id="run-claims", db=db)
    seed_waiting_items(setup, count=4000, status=status)
    with db.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM pg_stats WHERE tablename = 'token_work_items'")).scalar_one() == 0
    plans = {"no statistics": candidate_plan(setup, status, "EXPLAIN")}
    with db.engine.begin() as conn:
        conn.execute(text("ANALYZE token_work_items"))
    plans["analyzed"] = candidate_plan(setup, status, "EXPLAIN")
    for state, plan in plans.items():
        print(f"{status.value}, {state}:\n{plan}\n")
        assert "ix_token_work_items_claim_order" in plan and "Sort" not in plan, f"{state}:\n{plan}"
