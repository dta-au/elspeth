"""Computed analysis report functions for the Landscape audit database.

Functions: get_run_summary, get_dag_structure, get_performance_report,
get_error_analysis, get_llm_usage_report, describe_schema, get_outcome_analysis.

All functions accept (db, factory) as their first two parameters.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass

from elspeth.contracts.audit import ValidationErrorSchemaMode, validate_limiter_wait_ms
from elspeth.contracts.enums import CallStatus, NodeType, RoutingMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json_loads
from elspeth.core.landscape.data_flow.serialization import read_transform_verdict
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import LandscapeReadRepositories, RecorderFactory
from elspeth.mcp.limits import MCP_RESULT_LIMIT_MAX
from elspeth.mcp.types import (
    CollectorGroupFailureGroup,
    DAGStructureReport,
    ErrorAnalysisReport,
    ErrorResult,
    LLMPluginStats,
    LLMSummary,
    LLMUsageReport,
    OutcomeAnalysisReport,
    PerformanceReport,
    RunSummaryReport,
    SchemaDescription,
)

AnalyzerRepositories = LandscapeReadRepositories | RecorderFactory


def get_run_summary(db: LandscapeDB, factory: AnalyzerRepositories, run_id: str) -> RunSummaryReport | ErrorResult:
    """Get summary statistics for a run.

    Args:
        db: Database connection
        factory: Recorder factory
        run_id: The run ID to analyze

    Returns:
        Summary with counts, durations, and error information
    """
    from sqlalchemy import func, select

    from elspeth.core.landscape.schema import (
        node_states_table,
        nodes_table,
        operations_table,
        rows_table,
        token_outcomes_table,
        tokens_table,
        validation_errors_table,
    )
    from elspeth.core.landscape.terminal_transform_failures import (
        deciding_collector_group_failures,
        deciding_transform_errors,
        failed_collector_groups,
    )

    run = factory.run_lifecycle.get_run(run_id)
    if run is None:
        return {"error": f"Run '{run_id}' not found"}

    with db.connection() as conn:
        # Count rows
        row_count = conn.execute(select(func.count()).select_from(rows_table).where(rows_table.c.run_id == run_id)).scalar() or 0

        # Count tokens
        token_count = conn.execute(select(func.count()).select_from(tokens_table).where(tokens_table.c.run_id == run_id)).scalar() or 0

        # Count nodes
        node_count = conn.execute(select(func.count()).select_from(nodes_table).where(nodes_table.c.run_id == run_id)).scalar() or 0

        # Count node states
        state_count = (
            conn.execute(select(func.count()).select_from(node_states_table).where(node_states_table.c.run_id == run_id)).scalar() or 0
        )

        # Count operations (source/sink I/O)
        operation_count = (
            conn.execute(select(func.count()).select_from(operations_table).where(operations_table.c.run_id == run_id)).scalar() or 0
        )

        # Count source_load operations
        source_load_count = (
            conn.execute(
                select(func.count())
                .select_from(operations_table)
                .where((operations_table.c.run_id == run_id) & (operations_table.c.operation_type == "source_load"))
            ).scalar()
            or 0
        )

        # Count sink_write operations
        sink_write_count = (
            conn.execute(
                select(func.count())
                .select_from(operations_table)
                .where((operations_table.c.run_id == run_id) & (operations_table.c.operation_type == "sink_write"))
            ).scalar()
            or 0
        )

        # Count runtime_preflight operations
        runtime_preflight_count = (
            conn.execute(
                select(func.count())
                .select_from(operations_table)
                .where((operations_table.c.run_id == run_id) & (operations_table.c.operation_type == "runtime_preflight"))
            ).scalar()
            or 0
        )

        # G: failed collector groups, a structural count in groups (a group no
        # member reached counts here and nowhere else).
        collector_groups_failed = conn.execute(select(func.count()).select_from(failed_collector_groups((run_id,)).subquery())).scalar_one()

        # Count validation errors
        validation_error_count = (
            conn.execute(
                select(func.count()).select_from(validation_errors_table).where(validation_errors_table.c.run_id == run_id)
            ).scalar()
            or 0
        )

        # Count tokens whose terminal outcome is a failure a transform error
        # decided, not transform_errors rows: a row records an ATTEMPT, and a
        # resumed attempt can fail again (another row) or succeed and deliver
        # the row (a row for a token that never failed).
        deciding = deciding_transform_errors((run_id,)).subquery()
        transform_error_count = conn.execute(select(func.count(func.distinct(deciding.c.token_id)))).scalar_one()

        # M: tokens whose collector group failed, each once. Disjoint from the
        # transform count by terminal path, so the two add.
        collector_group_member_count = len(deciding_collector_group_failures(conn, (run_id,)))

        # Get outcome distribution. ADR-019 makes outcome path-aware:
        # outcome is TerminalOutcome.value or NULL, path is always populated.
        outcome_query = (
            select(
                token_outcomes_table.c.outcome,
                token_outcomes_table.c.path,
                token_outcomes_table.c.completed,
                func.count().label("count"),
            )
            .where(token_outcomes_table.c.run_id == run_id)
            .group_by(
                token_outcomes_table.c.outcome,
                token_outcomes_table.c.path,
                token_outcomes_table.c.completed,
            )
        )
        outcome_rows = conn.execute(outcome_query).fetchall()
        outcome_distribution = [
            {
                "outcome": row.outcome,
                "path": row.path,
                "completed": bool(row.completed),
                "count": row.count,
            }
            for row in outcome_rows
        ]

        # Calculate average processing duration per node state
        avg_duration = conn.execute(select(func.avg(node_states_table.c.duration_ms)).where(node_states_table.c.run_id == run_id)).scalar()

    # Calculate run duration
    run_duration_seconds = None
    if run.started_at and run.completed_at:
        run_duration_seconds = (run.completed_at - run.started_at).total_seconds()

    return {
        "run_id": run_id,
        "status": run.status.value,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "run_duration_seconds": run_duration_seconds,
        "counts": {
            "rows": row_count,
            "tokens": token_count,
            "nodes": node_count,
            "node_states": state_count,
            "operations": operation_count,
            "source_loads": source_load_count,
            "sink_writes": sink_write_count,
            "runtime_preflights": runtime_preflight_count,
            "collector_groups_failed": collector_groups_failed,
        },
        "errors": {
            "validation": validation_error_count,
            "transform": transform_error_count,
            "collector_group": collector_group_member_count,
            "total": validation_error_count + transform_error_count + collector_group_member_count,
        },
        "outcome_distribution": outcome_distribution,  # type: ignore[typeddict-item]  # SA Row attr types
        "avg_state_duration_ms": round(avg_duration, 2) if avg_duration is not None else None,
    }


def get_dag_structure(db: LandscapeDB, factory: AnalyzerRepositories, run_id: str) -> DAGStructureReport | ErrorResult:
    """Get the DAG structure for a run as a structured object.

    Returns nodes, edges, and a mermaid diagram for visualization.

    Args:
        db: Database connection
        factory: Recorder factory
        run_id: Run ID to analyze

    Returns:
        DAG structure with nodes, edges, and mermaid diagram
    """
    nodes = factory.data_flow.get_nodes(run_id)
    edges = factory.data_flow.get_edges(run_id)

    if not nodes:
        return {"error": f"Run '{run_id}' not found or has no nodes"}

    # Build simplified structure
    node_list = [
        {
            "node_id": n.node_id,
            "plugin_name": n.plugin_name,
            "node_type": n.node_type.value,
            "sequence": n.sequence_in_pipeline,
        }
        for n in nodes
    ]

    edge_list = [
        {
            "from": e.from_node_id,
            "to": e.to_node_id,
            "label": e.label,
            "mode": e.default_mode.value,
            "flow_type": "divert" if e.default_mode == RoutingMode.DIVERT else "normal",
        }
        for e in edges
    ]

    # Build terminal sink map: processing node → sink name for on_success/MOVE edges
    sink_id_to_name = {n.node_id: n.plugin_name for n in nodes if n.node_type == NodeType.SINK}
    terminal_sink_map: dict[str, str] = {}
    for e in edges:
        if e.label == "on_success" and e.default_mode == RoutingMode.MOVE and e.to_node_id in sink_id_to_name:
            terminal_sink_map[e.from_node_id] = sink_id_to_name[e.to_node_id]

    # Generate mermaid diagram
    # Use sequential aliases (N0, N1, ...) for unique Mermaid node IDs.
    # Truncating node_id to 8 chars caused collisions (e.g. all transforms
    # shared the "transfor" prefix).
    node_alias = {n.node_id: f"N{i}" for i, n in enumerate(nodes)}
    lines = ["graph TD"]
    for n in nodes:
        alias = node_alias[n.node_id]
        label = f"{n.plugin_name}[{n.node_type.value}]"
        lines.append(f'    {alias}["{label}"]')
    for e in edges:
        from_alias = node_alias[e.from_node_id]
        to_alias = node_alias[e.to_node_id]
        if e.default_mode == RoutingMode.DIVERT:
            arrow = f"-.->|{e.label}|"
        elif e.label == "continue":
            arrow = "-->"
        else:
            arrow = f"-->|{e.label}|"
        lines.append(f"    {from_alias} {arrow} {to_alias}")

    return {
        "run_id": run_id,
        "nodes": node_list,  # type: ignore[typeddict-item]  # structurally correct dict literals
        "edges": edge_list,  # type: ignore[typeddict-item]  # functional TypedDict with "from" keyword
        "node_count": len(nodes),
        "edge_count": len(edges),
        "terminal_sink_map": terminal_sink_map,
        "mermaid": "\n".join(lines),
    }


def get_performance_report(db: LandscapeDB, factory: AnalyzerRepositories, run_id: str) -> PerformanceReport | ErrorResult:
    """Get performance analysis for a run.

    Identifies slow nodes, outliers, and processing bottlenecks.

    Args:
        db: Database connection
        factory: Recorder factory
        run_id: Run ID to analyze

    Returns:
        Performance report with timing analysis
    """
    from sqlalchemy import func, select

    from elspeth.core.landscape.schema import node_states_table, nodes_table

    run = factory.run_lifecycle.get_run(run_id)
    if run is None:
        return {"error": f"Run '{run_id}' not found"}

    with db.connection() as conn:
        # Get per-node timing statistics using composite key join
        stats_query = (
            select(
                nodes_table.c.node_id,
                nodes_table.c.plugin_name,
                nodes_table.c.node_type,
                func.count(node_states_table.c.state_id).label("executions"),
                func.avg(node_states_table.c.duration_ms).label("avg_ms"),
                func.min(node_states_table.c.duration_ms).label("min_ms"),
                func.max(node_states_table.c.duration_ms).label("max_ms"),
                func.sum(node_states_table.c.duration_ms).label("total_ms"),
            )
            .join(
                nodes_table,
                (node_states_table.c.node_id == nodes_table.c.node_id) & (node_states_table.c.run_id == nodes_table.c.run_id),
            )
            .where(node_states_table.c.run_id == run_id)
            .group_by(nodes_table.c.node_id, nodes_table.c.plugin_name, nodes_table.c.node_type)
            .order_by(func.sum(node_states_table.c.duration_ms).desc())
        )
        stats_rows = conn.execute(stats_query).fetchall()

        # Get failed states count per node
        failed_query = (
            select(
                node_states_table.c.node_id,
                func.count(node_states_table.c.state_id).label("failures"),
            )
            .where((node_states_table.c.run_id == run_id) & (node_states_table.c.status == "failed"))
            .group_by(node_states_table.c.node_id)
        )
        failed_rows = conn.execute(failed_query).fetchall()
        failures_by_node = {row.node_id: row.failures for row in failed_rows}

    # Calculate total processing time
    total_time_ms = sum(row.total_ms or 0 for row in stats_rows)

    # Build node performance list
    node_performance = []
    for row in stats_rows:
        pct_of_total = ((row.total_ms or 0) / total_time_ms * 100) if total_time_ms > 0 else 0
        node_performance.append(
            {
                "node_id": row.node_id,
                "plugin": row.plugin_name,
                "type": row.node_type,
                "executions": row.executions,
                "avg_ms": round(row.avg_ms, 2) if row.avg_ms is not None else None,
                "min_ms": row.min_ms,
                "max_ms": row.max_ms,
                "total_ms": row.total_ms,
                "pct_of_total": round(pct_of_total, 1),
                "failures": failures_by_node.get(row.node_id, 0),
            }
        )

    # Identify bottlenecks (nodes taking > 20% of total time)
    bottlenecks = [n for n in node_performance if n["pct_of_total"] > 20]

    # Identify high-variance nodes (max > 5x avg)
    high_variance = [n for n in node_performance if n["avg_ms"] is not None and n["max_ms"] is not None and n["max_ms"] > 5 * n["avg_ms"]]

    return {
        "run_id": run_id,
        "total_processing_time_ms": total_time_ms,
        "node_count": len(node_performance),
        "bottlenecks": bottlenecks,  # type: ignore[typeddict-item]  # structurally correct dict literals
        "high_variance_nodes": high_variance,  # type: ignore[typeddict-item]
        "node_performance": node_performance,  # type: ignore[typeddict-item]
    }


def get_error_analysis(db: LandscapeDB, factory: AnalyzerRepositories, run_id: str) -> ErrorAnalysisReport | ErrorResult:
    """Analyze errors for a run, grouping by type and identifying patterns.

    Args:
        db: Database connection
        factory: Recorder factory
        run_id: Run ID to analyze

    Returns:
        Error analysis with groupings and patterns
    """
    from sqlalchemy import func, select

    from elspeth.core.landscape.schema import (
        nodes_table,
        transform_errors_table,
        validation_errors_table,
    )
    from elspeth.core.landscape.terminal_transform_failures import (
        deciding_collector_group_failures,
        deciding_transform_errors,
        failed_collector_groups,
    )

    run = factory.run_lifecycle.get_run(run_id)
    if run is None:
        return {"error": f"Run '{run_id}' not found"}

    with db.connection() as conn:
        # Validation errors by source node using composite key
        val_by_node = (
            select(
                validation_errors_table.c.node_id,
                nodes_table.c.plugin_name,
                validation_errors_table.c.schema_mode,
                func.count(validation_errors_table.c.error_id).label("failures"),
            )
            .outerjoin(
                nodes_table,
                (validation_errors_table.c.node_id == nodes_table.c.node_id) & (validation_errors_table.c.run_id == nodes_table.c.run_id),
            )
            .where(validation_errors_table.c.run_id == run_id)
            .group_by(validation_errors_table.c.node_id, nodes_table.c.plugin_name, validation_errors_table.c.schema_mode)
            .order_by(validation_errors_table.c.node_id, validation_errors_table.c.schema_mode)
        )
        val_rows = conn.execute(val_by_node).fetchall()

        # Corruption guard over EVERY transform_errors row, not only the
        # deciding ones counted below: a row naming no node is Tier-1
        # corruption whether or not its token terminally failed, and gating
        # the guard on the count would let such a row vanish silently.
        orphaned_token_count = conn.execute(
            select(func.count(func.distinct(transform_errors_table.c.token_id)))
            .select_from(
                transform_errors_table.outerjoin(
                    nodes_table,
                    (transform_errors_table.c.transform_id == nodes_table.c.node_id)
                    & (transform_errors_table.c.run_id == nodes_table.c.run_id),
                )
            )
            .where(transform_errors_table.c.run_id == run_id)
            .where(nodes_table.c.node_id.is_(None))
        ).scalar_one()

        # Terminally failed tokens by the transform node whose error decided
        # them. A transform_errors row records an ATTEMPT: a resumed attempt
        # can fail again (another row) or succeed and deliver the row, and
        # neither is a second failure or a failure at all.
        deciding = deciding_transform_errors((run_id,)).subquery()
        trans_by_node = (
            select(
                deciding.c.transform_id.label("node_id"),
                nodes_table.c.plugin_name,
                func.count(func.distinct(deciding.c.token_id)).label("failures"),
            )
            .select_from(
                deciding.join(
                    nodes_table,
                    (deciding.c.transform_id == nodes_table.c.node_id) & (deciding.c.run_id == nodes_table.c.run_id),
                )
            )
            .group_by(deciding.c.transform_id, nodes_table.c.plugin_name)
            .order_by(deciding.c.transform_id)
        )
        trans_rows = conn.execute(trans_by_node).fetchall()

        # Sample error details for pattern matching
        sample_val = conn.execute(
            select(validation_errors_table.c.row_data_json).where(validation_errors_table.c.run_id == run_id).limit(5)
        ).fetchall()

        sample_trans = conn.execute(select(deciding.c.error_details_json).order_by(deciding.c.token_id).limit(5)).fetchall()

        # Collector groups that FAILED as a whole: G from the verdict rows (a
        # group no member reached still counts), M from the members'
        # verdict holds. Only the recorded reason code is reported, never a
        # flush state's text: flush states are attempt evidence.
        failed_groups = conn.execute(failed_collector_groups((run_id,))).all()
        member_failures = deciding_collector_group_failures(conn, (run_id,))
        plugin_by_node = {
            str(row.node_id): str(row.plugin_name)
            for row in conn.execute(select(nodes_table.c.node_id, nodes_table.c.plugin_name).where(nodes_table.c.run_id == run_id))
        }

    # Corruption guard: transform_errors always reference a transform node.
    if orphaned_token_count:
        msg = (
            f"Tier-1 corruption: transform_errors for {orphaned_token_count} token(s) reference "
            f"transform_id(s) with no matching node in nodes table "
            f"for run_id={run_id!r}"
        )
        raise AuditIntegrityError(msg)

    # Roll up every group before bounding the node lists.
    sources: Counter[tuple[str, ValidationErrorSchemaMode]] = Counter()
    transforms: Counter[str] = Counter()
    for validation in val_rows:
        if validation.plugin_name is None:
            raise AuditIntegrityError(f"Missing source node {validation.node_id!r} for validation errors in run {run_id}")
        sources[validation.plugin_name, validation.schema_mode] += validation.failures
    for transform in trans_rows:
        transforms[transform.plugin_name] += transform.failures

    groups_by_collector = Counter((str(group.collector_node_id), str(group.failure_reason)) for group in failed_groups)
    members_by_collector = Counter((member.collector_node_id, member.failure_reason.value) for member in member_failures)
    # Every member's (node, reason) is its group's (the authority cross-checks
    # each hold against its group row), so iterating the group keys loses no
    # member; a group no member reached reports member_tokens = 0.
    collector_summary: list[CollectorGroupFailureGroup] = [
        {
            "collector_plugin": plugin_by_node[node_id],
            "node_id": node_id,
            "failure_reason": failure_reason,
            "groups": groups,
            "member_tokens": members_by_collector[(node_id, failure_reason)],
        }
        for (node_id, failure_reason), groups in sorted(groups_by_collector.items())
    ]

    return {
        "run_id": run_id,
        "validation_errors": {
            "total": sources.total(),
            "by_source": [{"source_plugin": p, "schema_mode": m, "count": n} for (p, m), n in sources.items()],
            "by_node": [
                {"node_id": r.node_id, "source_plugin": r.plugin_name, "schema_mode": r.schema_mode, "count": r.failures}
                for r in val_rows[:MCP_RESULT_LIMIT_MAX]
            ],
            "sample_data": [canonical_json_loads(r[0]) if r[0] else None for r in sample_val],
        },
        "transform_errors": {
            "total": transforms.total(),
            "by_transform": [{"transform_plugin": p, "count": n} for p, n in transforms.items()],
            "by_node": [
                {"node_id": r.node_id, "transform_plugin": r.plugin_name, "count": r.failures} for r in trans_rows[:MCP_RESULT_LIMIT_MAX]
            ],
            "sample_details": [read_transform_verdict(r[0]) for r in sample_trans],
        },
        "collector_group_failures": {
            "groups_total": len(failed_groups),
            "member_tokens_total": len(member_failures),
            "by_collector": collector_summary,
        },
    }


@dataclass(slots=True)
class _LLMUsage:
    """Each duration has its own population of non-null measurements."""

    calls: int = 0
    successful: int = 0
    failed: int = 0
    sent: int = 0
    latency_count: int = 0
    total_latency: float = 0.0
    wait_count: int = 0
    total_wait: float = 0.0

    def summary(self) -> LLMSummary:
        # Finite groups can still overflow when combined across statuses or plugins.
        validate_limiter_wait_ms(self.total_wait)
        return {
            "total_calls": self.calls,
            "sent": self.sent,
            "total_latency_ms": self.total_latency if self.latency_count else None,
            "avg_latency_ms": round(self.total_latency / self.latency_count, 2) if self.latency_count else None,
            "total_limiter_wait_ms": self.total_wait if self.wait_count else None,
            "avg_limiter_wait_ms": round(self.total_wait / self.wait_count, 2) if self.wait_count else None,
        }


def get_llm_usage_report(db: LandscapeDB, factory: AnalyzerRepositories, run_id: str) -> LLMUsageReport | ErrorResult:
    """Get LLM usage statistics for a run.

    Analyzes external calls that were LLM API calls.

    Args:
        db: Database connection
        factory: Recorder factory
        run_id: Run ID to analyze

    Returns:
        Call counts and independently measured provider and rate limiter durations.
    """
    from sqlalchemy import func, select, union_all

    from elspeth.core.landscape.schema import (
        calls_table,
        node_states_table,
        nodes_table,
        operations_table,
    )

    run = factory.run_lifecycle.get_run(run_id)
    if run is None:
        return {"error": f"Run '{run_id}' not found"}

    with db.connection() as conn:
        # LLM calls via transform state_id path
        llm_state_query = (
            select(
                nodes_table.c.plugin_name,
                calls_table.c.call_type,
                calls_table.c.status,
                calls_table.c.latency_ms,
                calls_table.c.limiter_wait_ms,
            )
            .join(node_states_table, calls_table.c.state_id == node_states_table.c.state_id)
            .join(
                nodes_table,
                (node_states_table.c.node_id == nodes_table.c.node_id) & (node_states_table.c.run_id == nodes_table.c.run_id),
            )
            .where(node_states_table.c.run_id == run_id)
            .where(calls_table.c.call_type == "llm")
        )

        # LLM calls via operation_id path (source/sink operations)
        llm_op_query = (
            select(
                nodes_table.c.plugin_name,
                calls_table.c.call_type,
                calls_table.c.status,
                calls_table.c.latency_ms,
                calls_table.c.limiter_wait_ms,
            )
            .join(operations_table, calls_table.c.operation_id == operations_table.c.operation_id)
            .join(
                nodes_table,
                (operations_table.c.node_id == nodes_table.c.node_id) & (operations_table.c.run_id == nodes_table.c.run_id),
            )
            .where(operations_table.c.run_id == run_id)
            .where(calls_table.c.call_type == "llm")
        )

        # Union both paths and aggregate
        combined_llm = union_all(llm_state_query, llm_op_query).subquery()
        llm_query = select(
            combined_llm.c.plugin_name,
            combined_llm.c.call_type,
            combined_llm.c.status,
            func.count().label("call_count"),
            func.count(combined_llm.c.latency_ms).label("latency_count"),
            func.sum(combined_llm.c.latency_ms).label("total_latency"),
            func.count(combined_llm.c.limiter_wait_ms).label("wait_count"),
            func.min(combined_llm.c.limiter_wait_ms).label("min_wait"),
            func.max(combined_llm.c.limiter_wait_ms).label("max_wait"),
            func.sum(combined_llm.c.limiter_wait_ms).label("total_wait"),
        ).group_by(combined_llm.c.plugin_name, combined_llm.c.call_type, combined_llm.c.status)
        llm_rows = conn.execute(llm_query).fetchall()

        # Count all call types (both state_id and operation_id paths)
        call_types_state_query = (
            select(calls_table.c.call_type)
            .join(node_states_table, calls_table.c.state_id == node_states_table.c.state_id)
            .where(node_states_table.c.run_id == run_id)
        )
        call_types_op_query = (
            select(calls_table.c.call_type)
            .join(operations_table, calls_table.c.operation_id == operations_table.c.operation_id)
            .where(operations_table.c.run_id == run_id)
        )
        combined_types = union_all(call_types_state_query, call_types_op_query).subquery()
        call_types_query = select(
            combined_types.c.call_type,
            func.count().label("call_count"),
        ).group_by(combined_types.c.call_type)
        call_type_rows = conn.execute(call_types_query).fetchall()

    call_type_summary = {row.call_type: row.call_count for row in call_type_rows}

    if not llm_rows:
        return {
            "run_id": run_id,
            "message": "No LLM calls found in this run",
            "call_types": call_type_summary,
        }

    overall = _LLMUsage()
    grouped: defaultdict[str, _LLMUsage] = defaultdict(_LLMUsage)
    for row in llm_rows:
        # Inspect both bounds in the existing grouped query. SUM alone can
        # mask negative values or treat nonnumeric SQLite values as zero.
        validate_limiter_wait_ms(row.min_wait)
        validate_limiter_wait_ms(row.max_wait)
        for stats in (overall, grouped[row.plugin_name]):
            stats.calls += row.call_count
            if row.status == CallStatus.SUCCESS:
                stats.successful += row.call_count
            elif row.status == CallStatus.ERROR:
                stats.failed += row.call_count
            elif row.status == CallStatus.SENT:
                stats.sent += row.call_count
            else:
                raise AuditIntegrityError("Invalid status in Landscape LLM call report")
            if row.latency_count:
                stats.latency_count += row.latency_count
                stats.total_latency += row.total_latency
            if row.wait_count:
                stats.wait_count += row.wait_count
                stats.total_wait += row.total_wait

    by_plugin: dict[str, LLMPluginStats] = {
        plugin: {**stats.summary(), "successful": stats.successful, "failed": stats.failed} for plugin, stats in grouped.items()
    }

    return {
        "run_id": run_id,
        "call_types": call_type_summary,
        "llm_summary": overall.summary(),
        "by_plugin": by_plugin,
    }


def describe_schema(db: LandscapeDB, factory: AnalyzerRepositories) -> SchemaDescription:
    """Describe the database schema for ad-hoc query exploration.

    Args:
        db: Database connection
        factory: Recorder factory

    Returns:
        Schema description with tables and columns
    """
    from sqlalchemy import inspect

    from elspeth.mcp.sql_policy import in_query_scope

    inspector = inspect(db.engine)
    tables = {}

    for table_name in inspector.get_table_names():
        if not in_query_scope(table_name):
            continue
        columns = []
        for col in inspector.get_columns(table_name):
            columns.append(
                {
                    "name": col["name"],
                    "type": str(col["type"]),
                    "nullable": col["nullable"],
                }
            )

        # Get primary key
        pk = inspector.get_pk_constraint(table_name)
        pk_columns = pk["constrained_columns"] if pk else []

        # Get foreign keys
        fks = inspector.get_foreign_keys(table_name)
        fk_info = [
            {
                "columns": fk["constrained_columns"],
                "references": f"{fk['referred_table']}({', '.join(fk['referred_columns'])})",
            }
            for fk in fks
        ]

        tables[table_name] = {
            "columns": columns,
            "primary_key": pk_columns,
            "foreign_keys": fk_info,
        }

    return {
        "tables": tables,  # type: ignore[typeddict-item]  # nested dict literals from SA inspector
        "table_count": len(tables),
        "hint": "Use the 'query' tool with SELECT statements to explore data",
    }


def get_outcome_analysis(db: LandscapeDB, factory: AnalyzerRepositories, run_id: str) -> OutcomeAnalysisReport | ErrorResult:
    """Analyze token outcomes for a run.

    Shows terminal state distribution, fork/join patterns, and sink routing.

    Args:
        db: Database connection
        factory: Recorder factory
        run_id: Run ID to analyze

    Returns:
        Outcome analysis with distributions and patterns
    """
    from sqlalchemy import func, select

    from elspeth.contracts.enums import FrameKind
    from elspeth.core.landscape.schema import token_lineage_frames_table, token_outcomes_table, tokens_table

    run = factory.run_lifecycle.get_run(run_id)
    if run is None:
        return {"error": f"Run '{run_id}' not found"}

    with db.connection() as conn:
        # Outcome distribution
        outcome_dist = (
            select(
                token_outcomes_table.c.outcome,
                token_outcomes_table.c.path,
                token_outcomes_table.c.completed,
                func.count(token_outcomes_table.c.outcome_id).label("count"),
            )
            .where(token_outcomes_table.c.run_id == run_id)
            .group_by(
                token_outcomes_table.c.outcome,
                token_outcomes_table.c.path,
                token_outcomes_table.c.completed,
            )
        )
        outcome_rows = conn.execute(outcome_dist).fetchall()

        # Sink distribution
        sink_dist = (
            select(
                token_outcomes_table.c.sink_name,
                func.count(token_outcomes_table.c.outcome_id).label("count"),
            )
            .where((token_outcomes_table.c.run_id == run_id) & (token_outcomes_table.c.sink_name.isnot(None)))
            .group_by(token_outcomes_table.c.sink_name)
        )
        sink_rows = conn.execute(sink_dist).fetchall()

        # Fork/join counts (spec §4.1: fork events counted over token_lineage_frames,
        # join events counted over the surviving tokens.join_group_id column — the
        # deleted token_outcomes fork/join columns are never read here, ruling 21).
        fork_count = (
            conn.execute(
                select(func.count(func.distinct(token_lineage_frames_table.c.group_id)))
                .select_from(token_lineage_frames_table)
                .where((token_lineage_frames_table.c.run_id == run_id) & (token_lineage_frames_table.c.kind == FrameKind.FORK.value))
            ).scalar()
            or 0
        )

        join_count = (
            conn.execute(
                select(func.count(func.distinct(tokens_table.c.join_group_id)))
                .select_from(tokens_table)
                .where((tokens_table.c.run_id == run_id) & (tokens_table.c.join_group_id.isnot(None)))
            ).scalar()
            or 0
        )

        expand_count = (
            conn.execute(
                select(func.count(func.distinct(token_lineage_frames_table.c.group_id)))
                .select_from(token_lineage_frames_table)
                .where((token_lineage_frames_table.c.run_id == run_id) & (token_lineage_frames_table.c.kind == FrameKind.EXPAND.value))
            ).scalar()
            or 0
        )

        token_count = conn.execute(select(func.count()).select_from(tokens_table).where(tokens_table.c.run_id == run_id)).scalar() or 0

    outcomes = [
        {
            "outcome": row.outcome,
            "path": row.path,
            "completed": bool(row.completed),
            "count": row.count,
        }
        for row in outcome_rows
    ]

    sinks = {row.sink_name: row.count for row in sink_rows}

    terminal_count = sum(o["count"] for o in outcomes if o["completed"])
    # A token has at most one completed outcome, and a token with one is
    # terminal whatever earlier rows it carries: an aggregation records a
    # non-completed BUFFERED row each time it holds a token, and those rows
    # stay after the token finishes.
    non_terminal_count = token_count - terminal_count

    return {
        "run_id": run_id,
        "summary": {
            "terminal_tokens": terminal_count,
            "non_terminal_tokens": non_terminal_count,
            "fork_operations": fork_count,
            "join_operations": join_count,
            "expand_operations": expand_count,
        },
        "outcome_distribution": outcomes,  # type: ignore[typeddict-item]  # structurally correct dict literals
        "sink_distribution": sinks,  # type: ignore[typeddict-item]  # SA Row attr types
    }
