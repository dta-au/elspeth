"""Which rows the shared count of the failed rows that their output refused takes."""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import product

import pytest
from sqlalchemy import insert, select
from sqlalchemy.dialects import sqlite

from elspeth.contracts import NodeStateStatus
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import ExecutionError
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.rejected_rows import RefusedFailedRows, refused_failed_rows
from elspeth.core.landscape.schema import token_outcomes_table, token_work_items_table, tokens_table
from tests.fixtures.landscape import leader_coordination_token, make_factory, make_recorder_with_run


def _hand_to_its_output(db: LandscapeDB, run_id: str, token_id: str, path: TerminalPath) -> None:
    """The record that sent the row to the output, after the write."""
    now = datetime.now(UTC)
    failed = path is TerminalPath.ON_ERROR_ROUTED
    decision = {
        "pending_error_hash": "a" * 16,
        "pending_error_message": "no",
        "pending_decision_kind": "gate_divert",
        "pending_decision_ref": "b" * 64,
    }
    with db.write_connection() as conn:
        row_id = conn.execute(select(tokens_table.c.row_id).where(tokens_table.c.token_id == token_id)).scalar_one()
        conn.execute(
            insert(token_work_items_table).values(
                work_item_id=f"work-{token_id}",
                run_id=run_id,
                token_id=token_id,
                row_id=row_id,
                step_index=1,
                ingest_sequence=0,
                row_payload_json="{}",
                lineage_path_json="[]",
                status=TokenWorkStatus.TERMINAL.value,
                pending_sink_name="output",
                pending_outcome=(TerminalOutcome.FAILURE if failed else TerminalOutcome.SUCCESS).value,
                pending_path=path.value,
                attempt=1,
                available_at=now,
                created_at=now,
                updated_at=now,
                **(decision if failed else {}),
            )
        )


def write_run_with_refused_rows(db: LandscapeDB, run_id: str) -> None:
    """Rows refused by their output, on the fallback and discarded: ``rejected`` by the source, ``failed`` at a step, or neither."""
    factory = make_recorder_with_run(db=db, run_id=run_id, source_node_id=f"source-{run_id}").factory
    leader = leader_coordination_token(factory, run_id)
    for index, (name, where) in enumerate(product(("rejected", "failed", "good"), ("fallback", "discarded"))):
        token_id = f"{run_id}-{name}-{where}"
        factory.data_flow.create_row_with_token(
            f"source-{run_id}",
            index,
            {"n": index},
            source_row_index=index,
            ingest_sequence=index,
            token_id=token_id,
            coordination_token=leader,
        )
        state = factory.execution.begin_node_state(token_id, f"source-{run_id}", 0, {"n": index}, member_token=leader.membership)
        if name == "rejected":
            error = ExecutionError(exception="wrong type", exception_type="ValidationError")
            factory.execution.complete_node_state(
                state_id=state.state_id, status=NodeStateStatus.FAILED, error=error, duration_ms=0.0, member_token=leader.membership
            )
        else:
            factory.execution.complete_node_state(
                state_id=state.state_id,
                status=NodeStateStatus.COMPLETED,
                output_data={"n": index},
                duration_ms=0.0,
                member_token=leader.membership,
            )
            _hand_to_its_output(db, run_id, token_id, TerminalPath.ON_ERROR_ROUTED if name == "failed" else TerminalPath.DEFAULT_FLOW)
        with db.write_connection() as conn:
            conn.execute(
                insert(token_outcomes_table).values(
                    outcome_id=f"outcome-{token_id}",
                    run_id=run_id,
                    token_id=token_id,
                    outcome=(TerminalOutcome.TRANSIENT if where == "fallback" else TerminalOutcome.FAILURE).value,
                    path=(TerminalPath.SINK_FALLBACK_TO_FAILSINK if where == "fallback" else TerminalPath.SINK_DISCARDED).value,
                    completed=1,
                    recorded_at=datetime.now(UTC),
                    sink_name="fallback" if where == "fallback" else "__discard__",
                    error_hash="a" * 16,
                )
            )


def assert_only_failed_rows_are_taken(db: LandscapeDB) -> None:
    for run_id in ("run-1", "run-2", "run-3"):
        write_run_with_refused_rows(db, run_id)
    with db.connection() as conn:
        rows = {tuple(row) for row in conn.execute(refused_failed_rows(("run-1", "run-3")))}
    assert rows == {
        (run_id, f"{run_id}-{name}-{where}", outcome, name == "rejected")
        for run_id in ("run-1", "run-3")
        for name in ("rejected", "failed")
        for where, outcome in (("fallback", "transient"), ("discarded", "failure"))
    }
    counts = make_factory(db).run_status_projection.count_refused_failed_rows("run-1")
    assert counts == RefusedFailedRows(on_fallback=2, rejected_by_source=2)


def test_only_failed_rows_of_the_asked_runs_are_taken() -> None:
    db = LandscapeDB.in_memory()
    try:
        assert_only_failed_rows_are_taken(db)
    finally:
        db.close()


@pytest.mark.parametrize("created_last", ["ix_token_work_items_run_id", "ix_token_work_items_pending_sink_token"])
def test_a_handoff_is_looked_up_by_its_token_whatever_order_the_indexes_were_created_in(created_last: str) -> None:
    """Pin the PLAN: a lookup by the run alone would read every handoff of the run once per refused row."""
    columns = {
        "ix_token_work_items_run_id": "run_id",
        "ix_token_work_items_pending_sink_token": "run_id, token_id, status, pending_sink_name",
    }
    db = LandscapeDB.in_memory()
    try:
        with db.write_connection() as conn:
            conn.exec_driver_sql(f"DROP INDEX {created_last}")
            conn.exec_driver_sql(f"CREATE INDEX {created_last} ON token_work_items ({columns[created_last]})")
        with db.read_only_connection() as conn:
            query = refused_failed_rows(("run-1",)).compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
            plan = [row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {query}")]
    finally:
        db.close()

    [lookup] = [detail for detail in plan if "token_work_items" in detail]
    assert "(run_id=? AND token_id=?)" in lookup, plan
