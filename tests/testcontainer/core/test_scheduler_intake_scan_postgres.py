"""PostgreSQL finds the held rows nobody adopted in their own index, also with a generic plan."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from sqlalchemy import event, text
from tests.fixtures.landscape import RecorderSetup, make_recorder_with_run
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


def _generic_plan(setup: RecorderSetup) -> str:
    """Prepare the scan as the driver does after some repeats, and explain it without its values."""
    sent: list[tuple[str, dict[str, object]]] = []

    def capture(_conn: object, _cursor: object, statement: str, parameters: dict[str, object], _context: object, _many: bool) -> None:
        if "ORDER BY token_work_items.barrier_key" in statement:
            sent.append((statement, parameters))

    event.listen(setup.db.engine, "before_cursor_execute", capture)
    try:
        setup.factory.scheduler.list_pending_blocked_barrier_items(run_id=setup.run_id)
    finally:
        event.remove(setup.db.engine, "before_cursor_execute", capture)
    [(statement, parameters)] = sent
    names = re.findall(r"%\((\w+)\)s", statement)
    for number, name in enumerate(names, start=1):
        statement = statement.replace(f"%({name})s", f"${number}", 1)
    values = ", ".join(f"'{parameters[name]}'" for name in names)
    with setup.db.engine.connect() as conn:
        conn.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
        conn.exec_driver_sql(f"PREPARE intake AS {statement}")
        plan = "\n".join(str(row[0]) for row in conn.exec_driver_sql(f"EXPLAIN EXECUTE intake({values})"))
        conn.exec_driver_sql("DEALLOCATE intake")
    assert "$1" in plan, f"not a generic plan:\n{plan}"
    return plan


def test_the_intake_reads_its_index_without_a_sort(db: LandscapeDB) -> None:
    with db.engine.begin() as conn:
        conn.execute(text("ALTER TABLE token_work_items SET (autovacuum_enabled = false)"))
    setup = make_recorder_with_run(run_id="run-claims", db=db)
    order = seed_waiting_items(setup, count=4000, status=TokenWorkStatus.BLOCKED, adopted=3990)
    found = setup.factory.scheduler.list_pending_blocked_barrier_items(run_id=setup.run_id)
    assert [item.work_item_id for item in found] == order[3990:]
    with db.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM pg_stats WHERE tablename = 'token_work_items'")).scalar_one() == 0
    plans = {"no statistics": intake_plan(setup, "EXPLAIN"), "no statistics, generic": _generic_plan(setup)}
    with db.engine.begin() as conn:
        conn.execute(text("ANALYZE token_work_items"))
    plans |= {"analyzed": intake_plan(setup, "EXPLAIN"), "analyzed, generic": _generic_plan(setup)}
    for state, plan in plans.items():
        print(f"{state}:\n{plan}\n")
        assert "ix_token_work_items_intake" in plan and "Sort" not in plan, f"{state}:\n{plan}"
