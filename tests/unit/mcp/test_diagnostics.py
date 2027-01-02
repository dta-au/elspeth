# tests/unit/mcp/test_diagnostics.py
"""Tests for MCP diagnostics analyzer behavior."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from elspeth.contracts import NodeStateStatus, NodeType, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.errors import ExecutionError
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import operations_table, runs_table
from elspeth.mcp.analyzers.diagnostics import diagnose
from elspeth.mcp.types import DiagnosticProblem, DiagnosticReport
from tests.fixtures import landscape
from tests.fixtures.landscape import expire_leader_seat, leader_coordination_token, make_factory, make_landscape_db, make_recorder_with_run

_DYNAMIC_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})


def _set_run_started_at(db: LandscapeDB, run_id: str, started_at: datetime) -> None:
    with db.write_connection() as conn:
        conn.execute(runs_table.update().where(runs_table.c.run_id == run_id).values(started_at=started_at))


def _create_running_run(factory: RecorderFactory) -> str:
    run = factory.run_lifecycle.begin_run(
        config={"source": {"plugin": "csv"}},
        canonical_version="v1",
        status=RunStatus.RUNNING,
    )
    return run.run_id


def _create_completed_run_with_quarantine(
    db: LandscapeDB,
    factory: RecorderFactory,
    *,
    run_id: str,
    started_at: datetime | None = None,
) -> str:
    """Create a completed run with one quarantined token."""
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, run_id),
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id=f"source-{run_id}",
        schema_config=_DYNAMIC_SCHEMA,
    )
    _row, token = factory.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(factory, run_id),
        source_node_id=f"source-{run_id}",
        row_index=0,
        data={"col": "bad-value"},
        source_row_index=0,
        ingest_sequence=0,
    )
    member = leader_coordination_token(factory, run_id).membership
    state = factory.execution.begin_node_state(token.token_id, f"source-{run_id}", 0, {"col": "bad-value"}, member_token=member)
    factory.execution.complete_node_state(
        state.state_id, NodeStateStatus.FAILED, duration_ms=1.0, error=ExecutionError("invalid", "ValueError"), member_token=member
    )
    factory.data_flow.record_token_outcome_leader(
        coordination_token=leader_coordination_token(factory, run_id),
        ref=TokenRef(token_id=token.token_id, run_id=run_id),
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.QUARANTINED_AT_SOURCE,
        error_hash="deadbeef" * 2,
    )
    factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, run_id))
    if started_at is not None:
        _set_run_started_at(db, run_id, started_at)
    return run_id


def _get_problem(report: DiagnosticReport, problem_type: str) -> DiagnosticProblem | None:
    for problem in report["problems"]:
        if problem.get("type") == problem_type:
            return problem
    return None


def test_diagnose_does_not_flag_recent_running_run_as_long() -> None:
    """A newly started run should not appear in long_running_runs."""
    db = make_landscape_db()
    factory = make_factory(db)
    _create_running_run(factory)

    report = diagnose(db, factory)

    assert _get_problem(report, "long_running_runs") is None


def test_diagnose_labels_a_long_run_without_claiming_a_stall() -> None:
    """A running run older than one hour should appear in long_running_runs."""
    db = make_landscape_db()
    factory = make_factory(db)
    run_id = _create_running_run(factory)

    _set_run_started_at(db, run_id, datetime.now(UTC) - timedelta(hours=2))
    report = diagnose(db, factory)

    assert _get_problem(report, "stuck_runs") is None
    long_running_runs = _get_problem(report, "long_running_runs")
    assert long_running_runs is not None
    assert long_running_runs["count"] == 1
    assert long_running_runs["run_ids"] == [run_id]

    expire_leader_seat(db, run_id)
    stalled = _get_problem(diagnose(db, factory), "stuck_runs")
    assert stalled is not None and stalled["run_ids"] == [run_id]
    assert "heartbeat" in stalled["message"]


def test_diagnose_reports_only_old_runs_in_mixed_running_set() -> None:
    """Only runs beyond the one-hour threshold should be reported."""
    db = make_landscape_db()
    factory = make_factory(db)
    recent_run_id = _create_running_run(factory)
    old_run_id = _create_running_run(factory)

    _set_run_started_at(db, old_run_id, datetime.now(UTC) - timedelta(hours=2))
    report = diagnose(db, factory)

    long_running_runs = _get_problem(report, "long_running_runs")
    assert long_running_runs is not None
    assert long_running_runs["count"] == 1
    assert long_running_runs["run_ids"] == [old_run_id]
    assert recent_run_id not in long_running_runs["run_ids"]


def test_open_operation_age_is_not_proof_of_a_stall() -> None:
    setup = make_recorder_with_run(run_id="run-with-an-open-operation")
    op = setup.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
    assert _get_problem(diagnose(setup.db, setup.factory), "long_running_operations") is None
    with setup.db.write_connection() as conn:
        conn.execute(
            operations_table.update()
            .where(operations_table.c.operation_id == op.operation_id)
            .values(started_at=datetime.now(UTC) - timedelta(hours=2))
        )
    report = diagnose(setup.db, setup.factory)
    assert _get_problem(report, "stuck_operations") is None
    problem = _get_problem(report, "long_running_operations")
    assert problem is not None and problem["count"] == 1
    (sample,) = problem["operations"]
    assert (sample["run_id"], sample["operation_id"]) == (setup.run_id, op.operation_id)


def test_failed_count_is_not_capped_by_the_sample() -> None:
    db = make_landscape_db()
    factory = make_factory(db)
    for _ in range(6):
        run_id = _create_running_run(factory)
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, run_id))
    for _ in range(5):
        _create_running_run(factory)
    report = diagnose(db, factory)
    assert report["run_count"] == 11
    assert len(report["recent_runs"]) == report["recent_run_sample_limit"] == 10
    problem = _get_problem(report, "failed_runs")
    assert problem is not None
    assert problem["count"] == 6 and len(problem["run_ids"]) == 5
    assert "sample" in problem["message"].lower()


# --- T5: Quarantine count scoping ---


def test_diagnose_quarantine_count_excludes_old_runs() -> None:
    """Quarantine count should only reflect recent runs, not all history."""
    db = make_landscape_db()
    factory = make_factory(db)

    # Old run (30 days ago) with quarantined row
    _create_completed_run_with_quarantine(
        db,
        factory,
        run_id="old-run",
        started_at=datetime.now(UTC) - timedelta(days=30),
    )
    # Recent run (1 hour ago) — no quarantines
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="recent-run")
    factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "recent-run"))

    report = diagnose(db, factory)

    # Old quarantines should NOT appear in the report
    quarantined = _get_problem(report, "quarantined_rows")
    assert quarantined is None, (
        f"Old quarantined rows from 30 days ago should not appear in diagnose(), but got count={quarantined['count']}"
    )


def test_diagnose_quarantine_count_includes_recent_runs() -> None:
    """Quarantine count should include quarantines from recent runs."""
    db = make_landscape_db()
    factory = make_factory(db)

    # Recent run with quarantined row
    _create_completed_run_with_quarantine(
        db,
        factory,
        run_id="recent-run",
    )

    report = diagnose(db, factory)

    quarantined = _get_problem(report, "quarantined_rows")
    assert quarantined is not None
    assert quarantined["count"] == 1


def test_diagnose_quarantine_count_scoped_to_recent_runs_only() -> None:
    """With both old and recent quarantines, only recent ones counted."""
    db = make_landscape_db()
    factory = make_factory(db)

    # Old run with 1 quarantine
    _create_completed_run_with_quarantine(
        db,
        factory,
        run_id="old-run",
        started_at=datetime.now(UTC) - timedelta(days=30),
    )
    # Recent run with 1 quarantine
    _create_completed_run_with_quarantine(
        db,
        factory,
        run_id="recent-run",
    )

    report = diagnose(db, factory)

    quarantined = _get_problem(report, "quarantined_rows")
    assert quarantined is not None
    # Should only count the recent run's quarantine, not the old one
    assert quarantined["count"] == 1, f"Expected 1 quarantined row (recent only), got {quarantined['count']}"


def test_diagnose_reports_high_error_completed_with_failures_runs() -> None:
    """High-error completed_with_failures runs should be diagnostic warnings."""
    db = make_landscape_db()
    factory = make_factory(db)
    run_id = "high-error-mixed-run"
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, run_id),
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source",
        schema_config=_DYNAMIC_SCHEMA,
    )
    for index in range(11):
        landscape.SourceErrors(factory.data_flow).record(
            "source",
            {"bad": f"value-{index}"},
            "missing field",
            "observed",
            "quarantine",
            coordination_token=leader_coordination_token(factory, run_id),
        )
    factory.run_lifecycle.complete_run(RunStatus.COMPLETED_WITH_FAILURES, coordination_token=leader_coordination_token(factory, run_id))

    report = diagnose(db, factory)

    high_errors = _get_problem(report, "high_error_counts")
    assert high_errors is not None
    assert {"run_id": run_id, "errors": 11} in high_errors["runs"]
