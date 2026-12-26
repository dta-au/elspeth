"""One failure per terminal result counted by the command line."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping
from typing import cast

from sqlalchemy import JSON, ColumnElement, and_, case, func, literal_column, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.engine import Connection
from sqlalchemy.sql.selectable import Subquery

from elspeth.contracts.diversion import OutputRefusalKind
from elspeth.contracts.enums import AggregationMemberAction, NodeStateStatus, NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, TransformErrorCategory
from elspeth.contracts.transform_failures import (
    CompletionReason,
    CompletionSummary,
    RowFailure,
    TransformFailureDetailsError,
    TransformFailureRow,
    TransformFailureSummary,
)
from elspeth.core.landscape.data_flow.serialization import read_node_error, read_transform_verdict
from elspeth.core.landscape.rejected_rows import failed_at_own_source, refused_failed_rows
from elspeth.core.landscape.schema import (
    aggregation_result_members_table,
    batches_table,
    node_states_table,
    nodes_table,
    rows_table,
    token_outcomes_table,
    tokens_table,
    transform_errors_table,
)
from elspeth.core.landscape.terminal_transform_failures import deciding_error_id
from elspeth.core.landscape.transform_failure_summary import TRANSFORM_FAILURE_LIMIT, TRANSFORM_REASON_TEXT

_logger = logging.getLogger(__name__)


_ROW_REASON_TEXT: Mapping[RowFailure, str] = {
    RowFailure.SOURCE: "The row failed source validation.",
    RowFailure.STEP_OMITTED: "The step left the row out of its result.",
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


def _transform_reason(text: str | None) -> TransformErrorCategory | None:
    """A malformed verdict invalidates the report even beyond the sample."""
    try:
        return cast(TransformErrorCategory, read_transform_verdict(text)["reason"])
    except AuditIntegrityError:
        return None


def _doubtful_reason(text: str | None, is_transform: bool) -> CompletionReason | None:
    """The recorded-error readers decide cases SQL cannot classify."""
    if is_transform:
        return _transform_reason(text)
    try:
        recorded = read_node_error(text)
    except AuditIntegrityError:
        return None
    if "type" not in recorded or recorded["type"] != "SinkDiscard" or "context" not in recorded:
        return None
    context = recorded["context"]
    if not isinstance(context, dict) or "diversion_kind" not in context:
        return None
    kind = context["diversion_kind"]
    return RowFailure(kind) if isinstance(kind, str) and kind in tuple(OutputRefusalKind) else None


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
    allowed = and_(error_type == "SinkDiscard", kind.in_(tuple(OutputRefusalKind)))
    if conn.dialect.name == "sqlite":
        # json_extract silently takes the first of two identical keys.
        tree = func.json_tree(text).table_valued("parent", "key")
        duplicate = select(tree.c.parent).group_by(tree.c.parent, tree.c.key).having(func.count() > 1).exists()
        return case((allowed, case((~duplicate, kind))))
    return case((allowed, kind))


def _omitted_members(run_id: str) -> Subquery:
    """Use the receipt for the rejecting batch, excluding earlier passthroughs."""
    members, batches = aggregation_result_members_table.c, batches_table.c
    return (
        select(members.token_id, func.min(batches.aggregation_node_id).label("node_id"))
        .select_from(aggregation_result_members_table)
        .join(batches_table, and_(members.run_id == batches.run_id, members.batch_id == batches.batch_id))
        .where(members.run_id == run_id, members.action == AggregationMemberAction.QUARANTINE)
        .group_by(members.token_id)
        .having(func.min(batches.aggregation_node_id) == func.max(batches.aggregation_node_id))
        .subquery("omitted")
    )


def _failures(conn: Connection, run_id: str) -> Subquery:
    """Use the same terminal population as derive_terminal_status_from_audit."""
    outcomes, tokens, rows = token_outcomes_table.alias("failed"), tokens_table, rows_table
    refused = refused_failed_rows((run_id,)).subquery("refused")
    deciding = transform_errors_table
    path = outcomes.c.path
    omitted = _omitted_members(run_id)
    quarantined = path == TerminalPath.QUARANTINED_AT_SOURCE
    source = or_(and_(quarantined, failed_at_own_source()), refused.c.rejected_by_source)
    gate = or_(path.in_((TerminalPath.GATE_ERROR_DISCARDED, TerminalPath.ON_ERROR_ROUTED)), refused.c.token_id.is_not(None))

    states, nodes = node_states_table, nodes_table
    # Attempts are local to a token and node. A later success clears the
    # failure and a later failure replaces it, even if the clock moved back.
    # The (token_id, node_id, attempt) index bounds this lookup to one step.
    later = states.alias("later")
    superseded = (
        select(later.c.state_id)
        .where(
            later.c.token_id == states.c.token_id,
            later.c.node_id == states.c.node_id,
            later.c.attempt > states.c.attempt,
            later.c.status.in_((NodeStateStatus.COMPLETED, NodeStateStatus.FAILED)),
        )
        .correlate(states)
        .exists()
    )
    # A second refusal leaves a SinkDiversion at the primary and a deeper
    # SinkDiscard at the fallback. Prefer that last output across recovery.
    output_depth = case((nodes.c.node_type == NodeType.SINK, states.c.step_index), else_=0)
    last_state = (
        select(states.c.state_id)
        .join(nodes, and_(nodes.c.run_id == states.c.run_id, nodes.c.node_id == states.c.node_id))
        .where(
            states.c.token_id == outcomes.c.token_id,
            states.c.status == NodeStateStatus.FAILED,
            ~superseded,
            or_(
                path == TerminalPath.UNROUTED,
                nodes.c.node_type == case((quarantined, NodeType.COLLECTOR), (gate, NodeType.GATE), else_=NodeType.SINK),
            ),
        )
        .order_by(output_depth.desc(), states.c.completed_at.desc(), states.c.step_index.desc(), states.c.state_id)
        .limit(1)
        .correlate(outcomes, refused)
        .scalar_subquery()
    )
    transform = deciding.c.token_id.is_not(None)
    verdict = deciding.c.error_details_json
    output_error = states.c.error_json
    category: ColumnElement[str]
    if conn.dialect.name == "sqlite":
        category = func.elspeth_transform_reason(verdict)
    else:
        # PostgreSQL can accept a damaged noncanonical number such as 1.50 outside the sample.
        recorded = _json_field(conn, verdict, "reason")
        category = case((recorded.in_(tuple(TRANSFORM_REASON_TEXT)), recorded))
    reason = case(
        (transform, category),
        (source, RowFailure.SOURCE),
        (quarantined, RowFailure.STEP_OMITTED),
        (gate, RowFailure.GATE),
        (path == TerminalPath.SINK_DISCARDED, _output_reason(conn, output_error)),
        else_=RowFailure.UNROUTED,
    )
    node = case(
        (transform, deciding.c.transform_id),
        (source, rows.c.source_node_id),
        (quarantined, func.coalesce(omitted.c.node_id, states.c.node_id)),
        else_=states.c.node_id,
    )
    return (
        select(
            outcomes.c.token_id,
            tokens.c.row_id,
            rows.c.source_row_index,
            func.coalesce(node, "unknown").label("node_id"),
            reason.label("reason"),
            transform.label("is_transform"),
            case((transform, verdict), else_=output_error).label("details"),
        )
        .select_from(outcomes)
        .outerjoin(omitted, omitted.c.token_id == outcomes.c.token_id)
        .outerjoin(refused, and_(refused.c.run_id == outcomes.c.run_id, refused.c.token_id == outcomes.c.token_id))
        .outerjoin(deciding, deciding.c.error_id == deciding_error_id(outcomes))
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


def _invalid_details(is_transform: bool) -> TransformFailureDetailsError:
    if is_transform:
        return TransformFailureDetailsError("Invalid transform failure details in the audit record.")
    return TransformFailureDetailsError("Invalid output failure details in the audit record.")


def _read_summary(conn: Connection, run_id: str) -> CompletionSummary:
    failures = _failures(conn, run_id)
    f = failures.c
    invalid_position = or_(f.row_id.is_(None), f.source_row_index.is_(None), f.source_row_index < 0)
    if conn.dialect.name == "sqlite":
        invalid_position = or_(invalid_position, func.typeof(f.source_row_index) != "integer")
    grouped = select(f.node_id, f.reason, f.is_transform, func.count(), func.max(case((invalid_position, 1), else_=0))).group_by(
        f.node_id, f.reason, f.is_transform
    )
    counts: Counter[tuple[str, CompletionReason]] = Counter()
    total = 0
    doubtful = False
    error = None
    for node, reason, is_transform, count, bad_position in conn.execute(grouped):
        total += count
        if bad_position:
            error = TransformFailureDetailsError("Missing or invalid source position in the audit record.")
        elif reason is None:
            doubtful = True
        else:
            counts[node, _reason(reason, is_transform)] += count

    # PostgreSQL's JSON guard can reject a valid escaped NUL. Fetch only
    # unclassified records, with a server-side cursor even for a large run.
    if doubtful and error is None:
        unresolved = select(f.node_id, f.is_transform, f.details).where(f.reason.is_(None))
        with conn.execute(unresolved.execution_options(yield_per=1)) as records:
            for node, is_transform, details in records:
                resolved = _doubtful_reason(details, is_transform)
                if resolved is None:
                    error = _invalid_details(is_transform)
                    break
                counts[node, resolved] += 1

    sample: list[TransformFailureRow[CompletionReason]] = []
    if total and error is None:
        query = select(failures).order_by(f.source_row_index, f.node_id, f.row_id, f.token_id).limit(TRANSFORM_FAILURE_LIMIT)
        for row in conn.execute(query):
            if row.reason is None or row.is_transform:
                resolved = _doubtful_reason(row.details, row.is_transform)
                if resolved is None or (row.reason is not None and resolved != row.reason):
                    error = _invalid_details(row.is_transform)
                    break
            else:
                resolved = _reason(row.reason, row.is_transform)
            sample.append(TransformFailureRow(row.row_id, row.source_row_index, row.token_id, row.node_id, resolved))
    if error is not None:
        _logger.error("Run %s: %s: %s", run_id, error.error_type, error.message)
        return TransformFailureSummary(total, {}, (), error)
    return TransformFailureSummary(total, counts, tuple(sample))
