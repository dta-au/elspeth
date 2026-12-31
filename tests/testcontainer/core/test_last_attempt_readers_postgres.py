"""PostgreSQL proof of two Web readers that choose among a token's attempts.

The gate-error count of the discard summary picks one gate per discarded
token with an ordered, limited subquery; the failed-node reader leaves out a
failed attempt that a later attempt replaced. The SQLite cases in
``tests/unit/web/execution`` prove the meaning; these send the same statements
to PostgreSQL.
"""

from __future__ import annotations

from collections.abc import Iterator
from itertools import count

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.web.execution.test_discard_summary import FAILED_AT_TWO_GATES, a_token_discarded_by_a_gate_error
from tests.unit.web.execution.test_most_recent_failed_node import attempt_at, run_with_two_rows

from elspeth.contracts import NodeStateStatus
from elspeth.contracts.audit import NodeAttempt
from elspeth.core.landscape.database import LandscapeDB
from elspeth.web.execution.discard_summary import load_discard_summaries_from_db
from elspeth.web.execution.service import _load_most_recent_failed_node_id

pytestmark = pytest.mark.testcontainer

_runs = count()


@pytest.fixture(scope="module")
def postgres_db() -> Iterator[LandscapeDB]:
    with postgres_test_target(driver="psycopg") as postgres_url:
        db = LandscapeDB.from_url(postgres_url)
        try:
            assert db.engine.dialect.name == "postgresql"
            yield db
        finally:
            db.close()


@pytest.mark.parametrize(("attempts", "discarded_at"), FAILED_AT_TWO_GATES)
def test_a_row_is_counted_once_at_the_gate_that_discarded_it_on_postgres(
    postgres_db: LandscapeDB, attempts: list[tuple[str, int, NodeAttempt, NodeStateStatus]], discarded_at: str
) -> None:
    setup = a_token_discarded_by_a_gate_error(f"pg-gate-error-{next(_runs)}", attempts, db=postgres_db)

    summary = load_discard_summaries_from_db(postgres_db, [setup.run_id])[setup.run_id]

    assert summary.gate_errors == 1
    assert summary.total == 1
    assert [stage.model_dump() for stage in summary.stages] == [{"stage": "gate_evaluation", "node_id": discarded_at, "count": 1}]


def test_a_replaced_failed_attempt_is_not_named_on_postgres(postgres_db: LandscapeDB) -> None:
    setup, (first, second) = run_with_two_rows("pg-failed-node-replaced", db=postgres_db)
    attempt_at(setup, first, "early", 0, NodeStateStatus.FAILED)
    attempt_at(setup, second, "late", 0, NodeStateStatus.FAILED)
    assert _load_most_recent_failed_node_id(postgres_db, run_id=setup.run_id) == "late", (
        "control: the newest failure is named while it stands"
    )

    attempt_at(setup, second, "late", 1, NodeStateStatus.COMPLETED)

    assert _load_most_recent_failed_node_id(postgres_db, run_id=setup.run_id) == "early"
