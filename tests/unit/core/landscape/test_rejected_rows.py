"""Which rows the shared count of source-rejected rows that their output refused takes."""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import product

from sqlalchemy import insert

from elspeth.contracts import NodeStateStatus
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import ExecutionError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.rejected_rows import RefusedRejectedRows, refused_rejected_rows
from elspeth.core.landscape.schema import token_outcomes_table
from tests.fixtures.landscape import leader_coordination_token, make_factory, make_recorder_with_run


def _run_with_rows(db: LandscapeDB, run_id: str) -> None:
    """Refused by their output, two on the fallback and two discarded: ``rejected`` by their source and ``accepted`` by it."""
    factory = make_recorder_with_run(db=db, run_id=run_id, source_node_id=f"source-{run_id}").factory
    leader = leader_coordination_token(factory, run_id)
    for index, (name, where) in enumerate(product(("rejected", "accepted"), ("fallback", "discarded"))):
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


def test_only_rejected_rows_of_the_asked_runs_are_taken() -> None:
    db = LandscapeDB.in_memory()
    try:
        for run_id in ("run-1", "run-2", "run-3"):
            _run_with_rows(db, run_id)
        with db.connection() as conn:
            rows = {tuple(row) for row in conn.execute(refused_rejected_rows(("run-1", "run-3")))}
        assert rows == {
            (run_id, f"{run_id}-rejected-{where}", outcome)
            for run_id in ("run-1", "run-3")
            for where, outcome in (("fallback", "transient"), ("discarded", "failure"))
        }
        counts = make_factory(db).run_status_projection.count_refused_rejected_rows("run-1")
        assert counts == RefusedRejectedRows(on_fallback=1, discarded=1)
    finally:
        db.close()
