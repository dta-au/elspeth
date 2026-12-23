"""PostgreSQL finds the losses that no leader replayed in their own index, also with a generic plan."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import text
from tests.fixtures.landscape import make_recorder_with_run
from tests.helpers.claim_queue import replay_losses, replay_plan, seed_group_losses
from tests.helpers.postgres_target import postgres_test_target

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


def test_the_replay_reads_its_index_without_a_sort(db: LandscapeDB) -> None:
    with db.engine.begin() as conn:
        conn.execute(text("ALTER TABLE group_losses SET (autovacuum_enabled = false)"))
    setup = make_recorder_with_run(run_id="run-losses", db=db)
    expected = seed_group_losses(setup, adopted=6400, waiting=10)
    assert replay_losses(setup) == expected
    plans = {}

    def explain(state: str) -> None:
        plans[state] = replay_plan(setup, "EXPLAIN")
        plans[f"{state}, generic"] = replay_plan(setup, "EXPLAIN", generic=True)

    explain("no statistics")
    with db.engine.begin() as conn:
        conn.execute(text("ANALYZE group_losses"))
    explain("fresh statistics")
    for state, plan in plans.items():
        print(f"{state}:\n{plan}\n")
        assert "ix_group_losses_unadopted" in plan and "Sort" not in plan, f"{state}:\n{plan}"
