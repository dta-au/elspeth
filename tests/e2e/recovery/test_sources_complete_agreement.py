"""One rule says whether a run has read all of its input, and it has three users."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import insert, update

from elspeth.contracts.coordination import StoreUnansweredPolicy
from elspeth.core.checkpoint.recovery import check_source_lifecycle_resumable
from elspeth.core.landscape.database import SQLiteBeginBusy
from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository
from elspeth.core.landscape.schema import RunSourceLifecycleState, run_sources_table, validation_errors_table
from elspeth.core.landscape.source_lifecycle import incomplete_sources
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator.unanswered_ending import leaves_run_for_successor
from tests.e2e.recovery.harness import _T0, _run_to_interrupted_checkpoint
from tests.fixtures.landscape import recorded_error_ordinals


def test_the_resume_gate_the_abandonment_sweep_and_this_ending_agree_on_complete_sources(tmp_path: Path) -> None:
    """One rule says whether a run has read all of its input. Its three users must give one answer for every state."""
    crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
    blip = SQLiteBeginBusy("the write lock was not obtained")
    complete = set()

    refusal = {"error_id": "verr_agreement", "run_id": crashed.run_id, "row_hash": "0" * 64, "error": "the rest cannot be read"}
    with crashed.db.engine.begin() as conn:
        conn.execute(
            insert(validation_errors_table).values(
                **refusal,
                node_id=crashed.source_node_id,
                source_error_ordinal=recorded_error_ordinals()[0],
                schema_mode="parse",
                destination="discard",
                created_at=datetime.now(UTC),
            )
        )

    for state in RunSourceLifecycleState:
        error_id = "verr_agreement" if state is RunSourceLifecycleState.CUT_SHORT else None
        recorded = {"lifecycle_state": state.value, "cut_short_error_id": error_id}
        with crashed.db.engine.begin() as conn:
            conn.execute(update(run_sources_table).where(run_sources_table.c.run_id == crashed.run_id).values(**recorded))

        gate = check_source_lifecycle_resumable(crashed.db, crashed.run_id)
        with crashed.db.engine.connect() as conn:
            sweep_arms, sweep_incomplete = RunLifecycleRepository._non_resumability_in(conn, run_id=crashed.run_id)
        left = leaves_run_for_successor(
            StoreUnansweredPolicy.LEAVE, blip, gate.lifecycle_by_source, run_id=crashed.run_id, heartbeat_failure=None
        )

        assert len(gate.lifecycle_by_source) == 1
        assert dict(gate.incomplete_sources) == sweep_incomplete == incomplete_sources(gate.lifecycle_by_source)
        assert gate.check.can_resume is left
        assert ("incomplete_sources" not in sweep_arms) is left
        if left:
            complete.add(state)

    assert complete == {RunSourceLifecycleState.EXHAUSTED, RunSourceLifecycleState.CUT_SHORT}
