"""PostgreSQL finds the groups without members in their own index, also with a generic plan."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import text
from tests.fixtures.landscape import make_recorder_with_run
from tests.helpers.claim_queue import empty_groups, empty_groups_plan, seed_expand_groups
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


def test_the_search_for_empty_groups_reads_their_index(db: LandscapeDB) -> None:
    with db.engine.begin() as conn:
        conn.execute(text("ALTER TABLE group_records SET (autovacuum_enabled = false)"))
    setup = make_recorder_with_run(run_id="run-groups", db=db)
    expected = seed_expand_groups(setup, with_members=6400, empty=10)
    assert empty_groups(setup) == expected
    plans = {}

    def explain(state: str) -> None:
        plans[state] = empty_groups_plan(setup, "EXPLAIN")
        plans[f"{state}, generic"] = empty_groups_plan(setup, "EXPLAIN", generic=True)

    explain("no statistics")
    with db.engine.begin() as conn:
        conn.execute(text("ANALYZE group_records"))
    explain("fresh statistics")
    for state, plan in plans.items():
        print(f"{state}:\n{plan}\n")
        assert "ix_group_records_empty" in plan, f"{state}:\n{plan}"
