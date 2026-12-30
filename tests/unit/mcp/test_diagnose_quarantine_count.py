"""Source quarantine needs the terminal route and a failed source state."""

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import NodeStateStatus, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import ExecutionError
from elspeth.mcp.analyzers.diagnostics import diagnose
from tests.fixtures.audit_hashing import fake_error_hash
from tests.fixtures.landscape import make_recorder_with_run


def test_diagnose_counts_quarantined_under_new_path() -> None:
    setup = make_recorder_with_run(run_id="quarantine-run", source_node_id="source-0")

    for row_index in range(3):
        _row, token = setup.data_flow.create_row_with_token(
            coordination_token=setup.coordination_token,
            source_node_id=setup.source_node_id,
            row_index=row_index,
            data={"col": f"bad-{row_index}"},
            source_row_index=row_index,
            ingest_sequence=row_index,
        )
        member = setup.coordination_token.membership
        state = setup.execution.begin_node_state(token.token_id, setup.source_node_id, 0, {"col": f"bad-{row_index}"}, member_token=member)
        setup.execution.complete_node_state(
            state.state_id, NodeStateStatus.FAILED, duration_ms=1.0, error=ExecutionError("invalid", "ValueError"), member_token=member
        )
        setup.data_flow.record_token_outcome_leader(
            coordination_token=setup.coordination_token,
            ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash=fake_error_hash(f"{row_index:064x}"),
        )

    setup.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=setup.coordination_token)

    result = diagnose(setup.db, setup.factory)

    quarantine_problems = [p for p in result["problems"] if p["type"] == "quarantined_rows"]
    assert len(quarantine_problems) == 1
    assert quarantine_problems[0]["count"] == 3
