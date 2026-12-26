"""One failure per terminal result counted by the command line."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import cast

from sqlalchemy import JSON, ColumnElement, and_, case, func, literal_column, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.engine import Connection
from sqlalchemy.sql.selectable import Subquery

from elspeth.contracts.diversion import OutputRefusalKind
from elspeth.contracts.enums import NodeStateStatus, NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, TransformErrorCategory
from elspeth.contracts.transform_failures import (
    CompletionReason,
    CompletionSummary,
    RowFailure,
    TransformFailureDetailsError,
    TransformFailureRow,
    TransformFailureSummary,
)
from elspeth.core.landscape.data_flow.serialization import read_transform_verdict
from elspeth.core.landscape.rejected_rows import refused_failed_rows
from elspeth.core.landscape.schema import node_states_table, nodes_table, rows_table, token_outcomes_table, tokens_table
from elspeth.core.landscape.terminal_transform_failures import deciding_transform_errors
from elspeth.core.landscape.transform_failure_summary import TRANSFORM_FAILURE_LIMIT, TRANSFORM_REASON_TEXT

_logger = logging.getLogger(__name__)


_ROW_REASON_TEXT: Mapping[RowFailure, str] = {
    RowFailure.SOURCE: "The row failed source validation.",
    RowFailure.GATE: "The gate could not evaluate its condition.",
    RowFailure.UNROUTED: "The row failed before it could reach an output.",
    RowFailure.OUTPUT_TYPE: "A value had the wrong type.",
    RowFailure.OUTPUT_MISSING: "A required field was missing.",
    RowFailure.OUTPUT_SCHEMA: "The row did not match the output schema.",
    RowFailure.OUTPUT_ENCODING: "The output could not encode the row.",
    RowFailure.OUTPUT_CONSTRAINT: "The row violated a database constraint.",
    RowFailure.OUTPUT_REJECTED: "The output rejected the row.",
}


def reason_text(reason: CompletionReason) -> str:
    """Render only a known category."""
    return _ROW_REASON_TEXT[reason] if isinstance(reason, RowFailure) else TRANSFORM_REASON_TEXT[reason]


def _reason(code: str, is_transform: bool) -> CompletionReason:
    if not is_transform:
        return RowFailure(code)
    if code not in TRANSFORM_REASON_TEXT:
        raise AuditIntegrityError("Invalid transform failure category")
    return cast(TransformErrorCategory, code)


def _transform_reason(text: str | None) -> str | None:
    """A malformed verdict invalidates the report even beyond the sample."""
    try:
        return cast(TransformErrorCategory, read_transform_verdict(text)["reason"])
    except AuditIntegrityError:
        return None


def _json_field(conn: Connection, text: ColumnElement[str], *path: str) -> ColumnElement[str]:
    """Invalid stored JSON yields no discriminator, never a database diagnostic containing the input."""
    if conn.dialect.name == "sqlite":
        return case((func.json_valid(text), func.json_extract(text, "$." + ".".join(path))))
    valid = text.bool_op("IS")(literal_column("JSON OBJECT WITH UNIQUE KEYS"))
    return case((valid, sql_cast(text, JSON)[path].as_string()))


def _output_reason(conn: Connection, text: ColumnElement[str]) -> ColumnElement[str]:
    """Only fixed categories leave SQL, including when recovery retained only a hash."""
    error_type = _json_field(conn, text, "type")
    kind = _json_field(conn, text, "context", "diversion_kind")
    return case((and_(error_type == "SinkDiscard", kind.in_(tuple(OutputRefusalKind))), kind))


def _failures(conn: Connection, run_id: str) -> Subquery:
    """Use the same terminal population as derive_terminal_status_from_audit."""
    outcomes, tokens, rows = token_outcomes_table, tokens_table, rows_table
    refused = refused_failed_rows((run_id,)).subquery("refused")
    deciding = deciding_transform_errors((run_id,)).subquery("deciding")
    path = outcomes.c.path
    source = or_(path == TerminalPath.QUARANTINED_AT_SOURCE, refused.c.rejected_by_source)
    gate = or_(path.in_((TerminalPath.GATE_ERROR_DISCARDED, TerminalPath.ON_ERROR_ROUTED)), refused.c.token_id.is_not(None))

    # A retry can leave several failed states. A second refusal leaves a
    # SinkDiversion at the primary and a deeper SinkDiscard at the fallback.
    # Prefer that last output even if the clock moved during recovery.
    states, nodes = node_states_table, nodes_table
    output_depth = case((nodes.c.node_type == NodeType.SINK, states.c.step_index), else_=0)
    last_state = (
        select(states.c.state_id)
        .join(nodes, and_(nodes.c.run_id == states.c.run_id, nodes.c.node_id == states.c.node_id))
        .where(
            states.c.token_id == outcomes.c.token_id,
            states.c.status == NodeStateStatus.FAILED,
            or_(path == TerminalPath.UNROUTED, nodes.c.node_type == case((gate, NodeType.GATE), else_=NodeType.SINK)),
        )
        .order_by(output_depth.desc(), states.c.completed_at.desc(), states.c.attempt.desc(), states.c.step_index.desc(), states.c.state_id)
        .limit(1)
        .correlate(outcomes, refused)
        .scalar_subquery()
    )
    transform = deciding.c.token_id.is_not(None)
    verdict = deciding.c.error_details_json
    category: ColumnElement[str]
    if conn.dialect.name == "sqlite":
        category = func.elspeth_transform_reason(verdict)
    else:
        recorded = _json_field(conn, verdict, "reason")
        category = case((recorded.in_(tuple(TRANSFORM_REASON_TEXT)), recorded))
    reason = case(
        (transform, category),
        (source, RowFailure.SOURCE),
        (gate, RowFailure.GATE),
        (path == TerminalPath.SINK_DISCARDED, _output_reason(conn, states.c.error_json)),
        else_=RowFailure.UNROUTED,
    )
    node = case((transform, deciding.c.transform_id), (source, rows.c.source_node_id), else_=states.c.node_id)
    return (
        select(
            outcomes.c.token_id,
            tokens.c.row_id,
            rows.c.source_row_index,
            func.coalesce(node, "unknown").label("node_id"),
            reason.label("reason"),
            transform.label("is_transform"),
            verdict.label("verdict"),
        )
        .select_from(outcomes)
        .outerjoin(refused, and_(refused.c.run_id == outcomes.c.run_id, refused.c.token_id == outcomes.c.token_id))
        .outerjoin(deciding, and_(deciding.c.run_id == outcomes.c.run_id, deciding.c.token_id == outcomes.c.token_id))
        .outerjoin(tokens, and_(tokens.c.run_id == outcomes.c.run_id, tokens.c.token_id == outcomes.c.token_id))
        .outerjoin(rows, and_(rows.c.run_id == tokens.c.run_id, rows.c.row_id == tokens.c.row_id))
        .outerjoin(states, states.c.state_id == last_state)
        .where(
            outcomes.c.run_id == run_id,
            outcomes.c.completed == 1,
            or_(outcomes.c.outcome == TerminalOutcome.FAILURE, refused.c.token_id.is_not(None)),
        )
        .subquery("failures")
    )


def read_completion_failures(conn: Connection, run_id: str) -> CompletionSummary:
    """Group every failed result in SQL and return at most five source positions."""
    if conn.dialect.name != "sqlite":
        return _read_summary(conn, run_id)
    # Validate each verdict inside SQLite so grouping never sends the full
    # error stream to the caller. Keep the function local to this read.
    driver = conn.connection.driver_connection
    if driver is None:
        raise AuditIntegrityError("Missing SQLite connection")
    driver.create_function("elspeth_transform_reason", 1, _transform_reason)
    try:
        return _read_summary(conn, run_id)
    finally:
        driver.create_function("elspeth_transform_reason", 1, None)


def _read_summary(conn: Connection, run_id: str) -> CompletionSummary:
    failures = _failures(conn, run_id)
    f = failures.c
    invalid_position = or_(f.row_id.is_(None), f.source_row_index.is_(None), f.source_row_index < 0)
    if conn.dialect.name == "sqlite":
        invalid_position = or_(invalid_position, func.typeof(f.source_row_index) != "integer")
    grouped = select(f.node_id, f.reason, f.is_transform, func.count(), func.max(case((invalid_position, 1), else_=0))).group_by(
        f.node_id, f.reason, f.is_transform
    )
    counts: dict[tuple[str, CompletionReason], int] = {}
    total = 0
    error = None
    for node, reason, is_transform, count, bad_position in conn.execute(grouped):
        total += count
        if bad_position:
            error = TransformFailureDetailsError("Missing or invalid source position in the audit record.")
        elif reason is None:
            error = TransformFailureDetailsError(
                "Invalid transform failure details in the audit record."
                if is_transform
                else "Invalid output failure details in the audit record."
            )
        else:
            counts[node, _reason(reason, is_transform)] = count

    sample: list[TransformFailureRow[CompletionReason]] = []
    if total and error is None:
        query = select(failures).order_by(f.source_row_index, f.node_id, f.row_id, f.token_id).limit(TRANSFORM_FAILURE_LIMIT)
        for row in conn.execute(query):
            if row.is_transform and _transform_reason(row.verdict) != row.reason:
                error = TransformFailureDetailsError("Invalid transform failure details in the audit record.")
                break
            sample.append(
                TransformFailureRow(row.row_id, row.source_row_index, row.token_id, row.node_id, _reason(row.reason, row.is_transform))
            )
    if error is not None:
        _logger.error("Run %s: %s: %s", run_id, error.error_type, error.message)
        return TransformFailureSummary(total, {}, (), error)
    return TransformFailureSummary(total, counts, tuple(sample))
