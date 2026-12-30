"""Emergency diagnostic functions for the Landscape audit database.

Functions: diagnose, get_failure_context, get_recent_activity.

All functions accept (db, factory) as their first two parameters.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from elspeth.contracts.enums import TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json_loads
from elspeth.core.landscape.data_flow.serialization import read_transform_verdict
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.factory import LandscapeReadRepositories, RecorderFactory
from elspeth.core.landscape.query_repository import standing_node_failure
from elspeth.core.landscape.rejected_rows import failed_at_own_source
from elspeth.mcp.types import (
    DiagnosticReport,
    ErrorResult,
    FailureContextReport,
    RecentActivityReport,
)

AnalyzerRepositories = LandscapeReadRepositories | RecorderFactory


def diagnose(db: LandscapeDB, factory: AnalyzerRepositories) -> DiagnosticReport:
    """Emergency diagnostic: What's broken right now?

    Scans for failures, long runs, open operations and recent source quarantines.
    This is the first tool to use when something is wrong.

    Args:
        db: Database connection
        factory: Recorder factory

    Returns:
        Diagnostic summary with problems, recent failures, and recommendations
    """
    from sqlalchemy import func, select

    from elspeth.core.landscape.schema import (
        operations_table,
        rows_table,
        run_coordination_table,
        runs_table,
        token_outcomes_table,
        tokens_table,
        validation_errors_table,
    )

    problems: list[dict[str, Any]] = []
    recommendations: list[str] = []
    recent_limit = 10

    with db.connection() as conn:
        now = read_landscape_decision_time(conn)
        long_cutoff = now - timedelta(hours=1)
        # Find failed runs (most critical)
        failed_runs = conn.execute(
            select(runs_table.c.run_id, func.count().over().label("total"))
            .where(runs_table.c.status == "failed")
            .order_by(runs_table.c.started_at.desc())
            .limit(5)
        ).fetchall()

        if failed_runs:
            problems.append(
                {
                    "severity": "CRITICAL",
                    "type": "failed_runs",
                    "count": failed_runs[0].total,
                    "run_ids": [r.run_id for r in failed_runs],
                    "message": "Failed runs. Sample of up to five recent IDs.",
                }
            )
            recommendations.append("Use get_run_summary(run_id) on failed runs to see error counts")

        running = select(runs_table.c.run_id, func.count().over().label("total")).where(
            runs_table.c.status == "running", runs_table.c.completed_at.is_(None)
        )
        expiry = run_coordination_table.c.leader_heartbeat_expires_at
        expired = conn.execute(running.join(run_coordination_table).where(expiry < now).order_by(expiry).limit(5)).fetchall()
        if expired:
            problems.append(
                {
                    "severity": "WARNING",
                    "type": "stuck_runs",
                    "count": expired[0].total,
                    "run_ids": [r.run_id for r in expired],
                    "message": "Possible stall. Leader heartbeat expired. Sample of up to five runs.",
                }
            )

        long_runs = conn.execute(running.where(runs_table.c.started_at < long_cutoff).order_by(runs_table.c.started_at).limit(5)).fetchall()

        if long_runs:
            problems.append(
                {
                    "severity": "WARNING",
                    "type": "long_running_runs",
                    "count": long_runs[0].total,
                    "run_ids": [r.run_id for r in long_runs],
                    "message": "Running for over an hour. Sample of up to five oldest runs.",
                }
            )
            recommendations.append("Check worker progress before diagnosing a stall.")

        long_ops = conn.execute(
            select(
                func.count().over().label("total"),
                operations_table.c.operation_id,
                operations_table.c.run_id,
                operations_table.c.operation_type,
                operations_table.c.started_at,
            )
            .where(operations_table.c.status == "open")
            .where(operations_table.c.started_at < long_cutoff)
            .order_by(operations_table.c.started_at)
            .limit(5)
        ).fetchall()

        if long_ops:
            problems.append(
                {
                    "severity": "WARNING",
                    "type": "long_running_operations",
                    "count": long_ops[0].total,
                    "operations": [
                        {
                            "operation_id": op.operation_id,
                            "run_id": op.run_id,
                            "type": op.operation_type,
                            "started": op.started_at.isoformat() if op.started_at else None,
                        }
                        for op in long_ops
                    ],
                    "message": "Open for over an hour. Sample of up to five oldest operations.",
                }
            )
            recommendations.append("Use list_operations with a listed run ID and status='open' to inspect open operations.")

        # Find runs with high error counts
        error_rates = conn.execute(
            select(
                runs_table.c.run_id,
                func.count(validation_errors_table.c.error_id).label("val_errors"),
                func.count().over().label("total"),
            )
            .outerjoin(validation_errors_table, runs_table.c.run_id == validation_errors_table.c.run_id)
            .where(runs_table.c.status.in_(("completed", "completed_with_failures")))
            .group_by(runs_table.c.run_id)
            .having(func.count(validation_errors_table.c.error_id) > 10)
            .order_by(func.count(validation_errors_table.c.error_id).desc())
            .limit(5)
        ).fetchall()

        if error_rates:
            problems.append(
                {
                    "severity": "WARNING",
                    "type": "high_error_counts",
                    "count": error_rates[0].total,
                    "runs": [{"run_id": r.run_id, "errors": r.val_errors} for r in error_rates],
                    "message": "Over ten validation errors. Sample of up to five runs with the highest counts.",
                }
            )
            recommendations.append("Use get_error_analysis(run_id) to identify error patterns")

        # Get recent run summary
        recent_runs = conn.execute(
            select(
                runs_table.c.run_id,
                runs_table.c.status,
                runs_table.c.started_at,
                func.count().over().label("total"),
            )
            .order_by(runs_table.c.started_at.desc())
            .limit(recent_limit)
        ).fetchall()

        # A transform discard shares the quarantine path. Require a failed
        # source state, including when the quarantine output refused the row.
        quarantined_count = conn.execute(
            select(func.count())
            .select_from(token_outcomes_table)
            .join(tokens_table, tokens_table.c.token_id == token_outcomes_table.c.token_id)
            .join(rows_table, rows_table.c.row_id == tokens_table.c.row_id)
            .join(runs_table, runs_table.c.run_id == token_outcomes_table.c.run_id)
            .where(runs_table.c.started_at >= now - timedelta(hours=24))
            .where(token_outcomes_table.c.completed == 1, failed_at_own_source())
            .where(
                token_outcomes_table.c.path.in_(
                    (TerminalPath.QUARANTINED_AT_SOURCE, TerminalPath.SINK_FALLBACK_TO_FAILSINK, TerminalPath.SINK_DISCARDED)
                )
            )
        ).scalar_one()

        if quarantined_count > 0:
            problems.append(
                {
                    "severity": "INFO",
                    "type": "quarantined_rows",
                    "count": quarantined_count,
                    "message": f"{quarantined_count} row(s) quarantined in recent runs",
                }
            )
            recommendations.append("Inspect source rejections with get_errors and error_type='validation'.")

    recent_summary = [
        {
            "run_id": r.run_id,
            "status": r.status,
            "started": r.started_at.isoformat() if r.started_at else None,
        }
        for r in recent_runs
    ]

    return {
        "status": "CRITICAL" if any(p["severity"] == "CRITICAL" for p in problems) else "OK" if not problems else "WARNING",
        "problems": problems,  # type: ignore[typeddict-item]  # structurally correct dict literals
        "run_count": recent_runs[0].total if recent_runs else 0,
        "recent_run_sample_limit": recent_limit,
        "recent_runs": recent_summary,  # type: ignore[typeddict-item]
        "recommendations": recommendations,
        "next_steps": [
            "Use list_runs() to inspect run statuses",
            "Use get_run_summary(run_id) on a specific run for details",
            "Use get_error_analysis(run_id) to understand error patterns",
            "Use explain_token(run_id, token_id=...) to trace a specific failure",
        ],
    }


def get_failure_context(db: LandscapeDB, factory: AnalyzerRepositories, run_id: str, limit: int = 10) -> FailureContextReport | ErrorResult:
    """Get comprehensive context about failures in a run.

    Use this when investigating why a run failed. Returns failed node states,
    error samples, and the surrounding context.

    Args:
        db: Database connection
        factory: Recorder factory
        run_id: Run ID to investigate
        limit: Max failures to return

    Returns:
        Failure context with node states, errors, and recommendations
    """
    from sqlalchemy import func, select

    from elspeth.core.landscape.schema import (
        node_states_table,
        nodes_table,
        transform_errors_table,
        validation_errors_table,
    )

    run = factory.run_lifecycle.get_run(run_id)
    if run is None:
        return {"error": f"Run '{run_id}' not found"}

    with db.connection() as conn:
        # Get failed node states with node info using composite key
        failed_states = conn.execute(
            select(
                func.count().over().label("total"),
                node_states_table.c.state_id,
                node_states_table.c.token_id,
                node_states_table.c.node_id,
                node_states_table.c.step_index,
                node_states_table.c.attempt,
                node_states_table.c.started_at,
                node_states_table.c.completed_at,
                nodes_table.c.plugin_name,
                nodes_table.c.node_type,
            )
            .outerjoin(
                nodes_table,
                (node_states_table.c.node_id == nodes_table.c.node_id) & (node_states_table.c.run_id == nodes_table.c.run_id),
            )
            .where(standing_node_failure(run_id))
            .order_by(node_states_table.c.started_at.desc())
            .limit(limit)
        ).fetchall()

        # Get transform errors with details
        transform_errors = conn.execute(
            select(
                func.count().over().label("total"),
                transform_errors_table.c.token_id,
                transform_errors_table.c.transform_id,
                transform_errors_table.c.error_details_json,
                nodes_table.c.plugin_name,
            )
            .outerjoin(
                nodes_table,
                (transform_errors_table.c.transform_id == nodes_table.c.node_id)
                & (transform_errors_table.c.run_id == nodes_table.c.run_id),
            )
            .where(transform_errors_table.c.run_id == run_id)
            .order_by(transform_errors_table.c.created_at.desc())
            .limit(limit)
        ).fetchall()

        # Get validation errors
        validation_errors = conn.execute(
            select(
                func.count().over().label("total"),
                validation_errors_table.c.node_id,
                validation_errors_table.c.row_hash,
                validation_errors_table.c.row_data_json,
                nodes_table.c.plugin_name,
            )
            .outerjoin(
                nodes_table,
                (validation_errors_table.c.node_id == nodes_table.c.node_id) & (validation_errors_table.c.run_id == nodes_table.c.run_id),
            )
            .where(validation_errors_table.c.run_id == run_id)
            .order_by(validation_errors_table.c.created_at.desc())
            .limit(limit)
        ).fetchall()

    # Corruption guard: failed node_states always reference a node — missing node is Tier 1 corruption
    for s in failed_states:
        if s.plugin_name is None:
            msg = (
                f"Tier-1 corruption: node_states row (state_id={s.state_id!r}) "
                f"references node_id={s.node_id!r} but no matching node exists "
                f"in nodes table for run_id={run_id!r}"
            )
            raise AuditIntegrityError(msg)

    failed_state_list = [
        {
            "state_id": s.state_id,
            "token_id": s.token_id,
            "plugin": s.plugin_name,
            "type": s.node_type,
            "step": s.step_index,
            "attempt": s.attempt,
            "started": s.started_at.isoformat() if s.started_at else None,
        }
        for s in failed_states
    ]

    # Corruption guard: transform_errors always reference a transform node
    for e in transform_errors:
        if e.plugin_name is None:
            msg = (
                f"Tier-1 corruption: transform_errors row references "
                f"transform_id={e.transform_id!r} but no matching node exists "
                f"in nodes table for run_id={run_id!r}"
            )
            raise AuditIntegrityError(msg)

    transform_error_list = [
        {
            "token_id": e.token_id,
            "plugin": e.plugin_name,
            "details": read_transform_verdict(e.error_details_json),
        }
        for e in transform_errors
    ]

    validation_error_list = []
    for e in validation_errors:
        if e.node_id is not None and e.plugin_name is None:
            # node_id is set but outerjoin found no matching node — Tier 1 corruption
            msg = (
                f"Tier-1 corruption: validation_errors row has node_id={e.node_id!r} "
                f"but no matching node in nodes table for run_id={run_id!r}"
            )
            raise AuditIntegrityError(msg)
        plugin = e.plugin_name  # None means no associated plugin node — don't fabricate "unknown"
        validation_error_list.append(
            {
                "plugin": plugin,
                "row_hash": e.row_hash[:12] + "..." if e.row_hash else None,
                "sample_data": canonical_json_loads(e.row_data_json) if e.row_data_json else None,
            }
        )

    # Identify patterns
    plugins_with_failures = list({s["plugin"] for s in failed_state_list if s["plugin"]})
    has_retries = any(s["attempt"] > 0 for s in failed_state_list)

    return {
        "run_id": run_id,
        "run_status": run.status.value,
        "sample_limit": limit,
        "failed_node_states": failed_state_list,  # type: ignore[typeddict-item]  # structurally correct dict literals
        "transform_errors": transform_error_list,  # type: ignore[typeddict-item]
        "validation_errors": validation_error_list,  # type: ignore[typeddict-item]
        "patterns": {
            "plugins_failing": plugins_with_failures,
            "has_retries": has_retries,
            "failure_count": failed_states[0].total if failed_states else 0,
            "transform_error_count": transform_errors[0].total if transform_errors else 0,
            "validation_error_count": validation_errors[0].total if validation_errors else 0,
        },
        "next_steps": [
            "If a token ID is listed, pass it and this run ID to explain_token to trace its attempts.",
            "Pass this run ID to get_error_analysis to check for terminal transform failures.",
        ],
    }


def get_recent_activity(db: LandscapeDB, factory: AnalyzerRepositories, minutes: int = 60) -> RecentActivityReport:
    """Get recent pipeline activity timeline.

    Use this to understand what happened recently when investigating issues.

    Args:
        db: Database connection
        factory: Recorder factory
        minutes: Look back this many minutes (default 60)

    Returns:
        Timeline of recent runs and their status
    """
    from sqlalchemy import func, select

    from elspeth.core.landscape.schema import (
        node_states_table,
        rows_table,
        runs_table,
    )

    cutoff = datetime.now(tz=UTC) - timedelta(minutes=minutes)

    with db.connection() as conn:
        # Get runs started in the time window
        recent_runs = conn.execute(
            select(
                runs_table.c.run_id,
                runs_table.c.status,
                runs_table.c.started_at,
                runs_table.c.completed_at,
            )
            .where(runs_table.c.started_at >= cutoff)
            .order_by(runs_table.c.started_at.desc())
        ).fetchall()

        if not recent_runs:
            run_stats: list[dict[str, Any]] = []
        else:
            # Collect run IDs for batch queries
            run_ids = [run.run_id for run in recent_runs]

            # Batch query: row counts grouped by run_id
            row_counts_result = conn.execute(
                select(rows_table.c.run_id, func.count().label("cnt")).where(rows_table.c.run_id.in_(run_ids)).group_by(rows_table.c.run_id)
            ).fetchall()
            row_counts: dict[str, int] = {r.run_id: r.cnt for r in row_counts_result}

            # Batch query: state counts grouped by run_id
            state_counts_result = conn.execute(
                select(node_states_table.c.run_id, func.count().label("cnt"))
                .where(node_states_table.c.run_id.in_(run_ids))
                .group_by(node_states_table.c.run_id)
            ).fetchall()
            state_counts: dict[str, int] = {r.run_id: r.cnt for r in state_counts_result}

            run_stats = []
            for run in recent_runs:
                duration = None
                if run.started_at and run.completed_at:
                    duration = (run.completed_at - run.started_at).total_seconds()

                run_stats.append(
                    {
                        "run_id": run.run_id[:12] + "...",
                        "full_run_id": run.run_id,
                        "status": run.status,
                        "started": run.started_at.isoformat() if run.started_at else None,
                        "duration_seconds": duration,
                        "rows_processed": row_counts.get(run.run_id, 0),
                        "node_executions": state_counts.get(run.run_id, 0),
                    }
                )

    status_counts: dict[str, int] = {}
    for r in run_stats:
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1

    return {
        "time_window_minutes": minutes,
        "total_runs": len(run_stats),
        "status_summary": status_counts,
        "runs": run_stats,  # type: ignore[typeddict-item]  # structurally correct dict literals
    }
