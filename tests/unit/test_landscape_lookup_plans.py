"""SQLite plans for the actual Landscape statements, without timing thresholds."""

from datetime import UTC, datetime

import pytest

from elspeth.core.landscape.schema import operations_table, tokens_table
from elspeth.mcp.analyzers.queries import list_tokens
from tests.fixtures.landscape import make_recorder_with_run
from tests.helpers.index_order_plans import recorded_statements


def test_next_occurrence_uses_partial_index_even_with_damaged_operations() -> None:
    setup = make_recorder_with_run()
    with setup.db.engine.begin() as conn:
        for name, occurrence in (("missing", None), ("damaged", 7)):
            conn.execute(
                operations_table.insert().values(
                    operation_id=name,
                    run_id=setup.run_id,
                    node_id=setup.source_node_id,
                    operation_type="source_load",
                    occurrence_index=occurrence,
                    started_at=datetime.now(UTC),
                    status="unknown",
                )
            )
    with recorded_statements() as statements:
        operation = setup.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
    assert operation.occurrence_index == 8
    (query,) = (s for s in statements.values() if "max(operations.occurrence_index)" in s.sql)
    with setup.db.connection() as conn:
        plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + query.sql, query.parameters).all()
    assert any("SEARCH operations" in step[3] and "uq_operations_occurrence" in step[3] for step in plan), plan


@pytest.mark.parametrize("run_index_last", [False, True])
def test_tokens_for_one_row_seek_by_row_in_either_index_order(run_index_last: bool) -> None:
    setup = make_recorder_with_run()
    row, token = setup.data_flow.create_row_with_token(
        setup.source_node_id, row_index=0, data={"x": 1}, source_row_index=0, ingest_sequence=0, coordination_token=setup.coordination_token
    )
    indexes = {str(index.name): index for index in tokens_table.indexes}
    order = ("ix_tokens_row_id", "ix_tokens_run_id")
    with setup.db.engine.begin() as conn:
        for name in order:
            indexes[name].drop(conn)
        for name in order if run_index_last else reversed(order):
            indexes[name].create(conn)
    with recorded_statements() as statements:
        records = list_tokens(setup.db, setup.factory, setup.run_id, row_id=row.row_id)
    assert [record["token_id"] for record in records] == [token.token_id]
    (query,) = (s for s in statements.values() if "FROM tokens WHERE" in " ".join(s.sql.split()))
    with setup.db.connection() as conn:
        plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + query.sql, query.parameters).all()
    assert any("SEARCH tokens" in step[3] and "ix_tokens_row_id" in step[3] for step in plan), plan
