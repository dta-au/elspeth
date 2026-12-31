"""PostgreSQL finds the held rows nobody adopted in their own index, also with a generic plan."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import text
from tests.fixtures.landscape import make_recorder_with_run
from tests.helpers.claim_queue import intake_plan, seed_waiting_items
from tests.helpers.postgres_target import postgres_test_target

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


def test_the_intake_reads_its_index_without_a_sort(db: LandscapeDB) -> None:
    with db.engine.begin() as conn:
        conn.execute(text("ALTER TABLE token_work_items SET (autovacuum_enabled = false)"))
    setup = make_recorder_with_run(run_id="run-claims", db=db)
    order = seed_waiting_items(setup, count=4000, status=TokenWorkStatus.BLOCKED, adopted=3990)
    found = setup.factory.scheduler.list_pending_blocked_barrier_items(run_id=setup.run_id)
    assert [item.work_item_id for item in found] == order[3990:]
    with db.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM pg_stats WHERE tablename = 'token_work_items'")).scalar_one() == 0
    plans = {"no statistics": intake_plan(setup, "EXPLAIN"), "no statistics, generic": intake_plan(setup, "EXPLAIN", generic=True)}
    with db.engine.begin() as conn:
        conn.execute(text("ANALYZE token_work_items"))
    plans |= {"analyzed": intake_plan(setup, "EXPLAIN"), "analyzed, generic": intake_plan(setup, "EXPLAIN", generic=True)}
    for state, plan in plans.items():
        print(f"{state}:\n{plan}\n")
        assert "ix_token_work_items_intake" in plan and "Sort" not in plan, f"{state}:\n{plan}"
