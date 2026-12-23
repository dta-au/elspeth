"""PostgreSQL names a lost claim of an earlier work item with the claim, through the index of the token's work items."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import text
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_claim_names_an_earlier_lost_claim import (
    FIRST_STEP,
    SECOND_STEP,
    RunOfThreeWorkers,
    statements_of,
)

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer
_INDEX_OF_A_TOKENS_WORK_ITEMS = "token_work_items_run_id_token_id_node_id_attempt_key"


@pytest.fixture
def db() -> Iterator[LandscapeDB]:
    with postgres_test_target(driver="psycopg") as url:
        database = LandscapeDB.from_url(url)
        try:
            yield database
        finally:
            database.close()


def test_the_claim_of_a_later_work_item_names_a_lost_claim_of_an_earlier_one_to_every_worker(db: LandscapeDB) -> None:
    run = RunOfThreeWorkers(db.engine)
    other = run.token(2)
    run.gives_work(other, FIRST_STEP)
    run.finishes(run.claim("worker-a"))
    run.gives_work("token-1", FIRST_STEP)
    run.loses_its_claim(run.claim("worker-a"))
    second = run.claim("worker-b")
    assert (second.token_id, second.attempt, second.earlier_claim_lost) == ("token-1", 2, False)
    run.finishes(second)
    run.gives_work("token-1", SECOND_STEP)
    run.gives_work(other, SECOND_STEP)

    third = run.claim("worker-c")
    control = run.claim("worker-c")

    assert (third.token_id, third.node_id, third.attempt, third.earlier_claim_lost) == ("token-1", SECOND_STEP, 1, True)
    assert (control.token_id, control.node_id, control.attempt, control.earlier_claim_lost) == (other, SECOND_STEP, 1, False)


def test_the_fact_is_read_through_the_index_of_a_tokens_work_items(db: LandscapeDB) -> None:
    """The plan PostgreSQL takes once the table has statistics, which autovacuum gives it.

    Before the table's first ANALYZE the planner expects next to no rows in it
    and weighs every index alike, for this lookup as for the read of the
    claimed item itself; that state is not pinned here.
    """
    with db.engine.begin() as conn:
        conn.execute(text("ALTER TABLE token_work_items SET (autovacuum_enabled = false)"))
    run = RunOfThreeWorkers(db.engine)
    for number in range(2, 302):
        run.gives_work(run.token(number), FIRST_STEP)
        run.finishes(run.claim("worker-a"))
    run.gives_work("token-1", FIRST_STEP)
    with db.engine.begin() as conn:
        conn.execute(text("ANALYZE token_work_items"))
    [(statement, parameters)] = [sent for sent in statements_of(run, lambda: run.claim("worker-a")) if "earlier_work" in sent[0]]

    with db.engine.connect() as conn:
        plan = "\n".join(str(row[0]) for row in conn.exec_driver_sql(f"EXPLAIN {statement}", parameters))
        # Control: the same statement where the planner may not use an index.
        conn.exec_driver_sql("SET LOCAL enable_indexscan = off")
        conn.exec_driver_sql("SET LOCAL enable_bitmapscan = off")
        conn.exec_driver_sql("SET LOCAL enable_indexonlyscan = off")
        control = "\n".join(str(row[0]) for row in conn.exec_driver_sql(f"EXPLAIN {statement}", parameters))

    print(f"{plan}\n\ncontrol:\n{control}")
    assert f"using {_INDEX_OF_A_TOKENS_WORK_ITEMS} on token_work_items earlier_work" in plan, plan
    assert "Seq Scan on token_work_items earlier_work" not in plan, plan
    assert "Seq Scan on token_work_items earlier_work" in control, control
