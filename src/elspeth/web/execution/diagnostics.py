"""Run diagnostics projection for the web execution UI.

This module reads Landscape, the audit source of truth, and returns a bounded
operator-facing snapshot. It intentionally omits row payloads and node context
JSON; those are audit/debug payloads, not safe default UI material.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal, get_args

from pydantic import JsonValue
from sqlalchemy import and_, func, select
from sqlalchemy.engine import Connection

from elspeth.contracts.database_url import database_url_location
from elspeth.contracts.errors import TransformActionCategory, TransformErrorCategory
from elspeth.contracts.hashing import canonical_json_loads
from elspeth.contracts.identifiers import is_valid_field_name
from elspeth.contracts.results import require_recorded_database_location
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.index_use import checked_only
from elspeth.core.landscape.data_flow.serialization import InvalidRecordedSyntaxError, read_node_error
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.export_mappers import artifact_producer_kind, validate_artifact_publication_projection
from elspeth.core.landscape.lineage_frames import load_lineage_frame
from elspeth.core.landscape.rejected_rows import discarded_by_source
from elspeth.core.landscape.schema import (
    artifacts_table,
    node_states_table,
    operations_table,
    rows_table,
    token_lineage_frames_table,
    token_outcomes_table,
    tokens_table,
    validation_errors_table,
)
from elspeth.web.config import WebSettings
from elspeth.web.execution.discard_summary import _sqlite_database_file_missing
from elspeth.web.execution.schemas import (
    RunDiagnosticArtifact,
    RunDiagnosticDiscard,
    RunDiagnosticFailureDetail,
    RunDiagnosticLineageFrame,
    RunDiagnosticNodeState,
    RunDiagnosticOperation,
    RunDiagnosticsResponse,
    RunDiagnosticSummary,
    RunDiagnosticToken,
)
from elspeth.web.sessions.protocol import SessionRunStatus
from elspeth.web.sessions.time_normalization import restore_utc

_DEFAULT_DIAGNOSTIC_LIMIT = 50
_MAX_DIAGNOSTIC_LIMIT = 100
_OPERATION_PREVIEW_LIMIT = 20
_ARTIFACT_PREVIEW_LIMIT = 20

# How many of the most recent failed node_states to consider when correlating a
# failed operation to the node that raised it. A run can accumulate many failed
# states that never failed the run (rows diverted by on_error), so the scan is
# bounded rather than unbounded, and finding no match is a normal outcome.
# A residual neither bound closes: with the true-cause state evicted from this
# window while a coincidental candidate clearing the substring floor below stays
# inside it, ranking still names the bystander — narrowing either limit only
# shrinks the odds, and a schema-level operation -> state linkage is what would
# remove the failure mode.
_FAILED_STATE_CORRELATION_SCAN_LIMIT = 50

# A correlating exception shorter than the operation's whole message must be at
# least this long. A rendered exception message identifies the failure it came
# from; a bare token ("2", "None", "Error", "Timeout") turns up inside unrelated
# error text by coincidence, and one coincidence is enough to name a bystander.
# Exact matches are exempt at any length: a candidate equal to the whole message
# is positive identification, not a fragment that happens to appear in one.
_MINIMUM_SUBSTRING_CORRELATION_LENGTH = 12
# ExecutionError.exception_type values written by SinkExecutor's diversion
# anchors (discard mode and the failsink primary anchor respectively).
_DIVERSION_ERROR_TYPES = frozenset({"SinkDiscard", "SinkDiversion"})

_SafeFailureClassification = Literal[
    "authentication_failed",
    "authorization_denied",
    "connectivity_failure",
    "provider_unavailable",
    "rate_limited",
    "source_object_unreadable",
    "timeout",
]
_SAFE_TRANSFORM_ERROR_REASONS: Final[frozenset[object]] = frozenset(get_args(TransformErrorCategory))
_PROVIDER_FAILURE_CLASSIFICATIONS: Final[dict[tuple[str, str, str], _SafeFailureClassification]] = {
    ("submit_failed", "service_error", "AccessDeniedException"): "authorization_denied",
    ("submit_failed", "service_error", "ThrottlingException"): "rate_limited",
    ("poll_failed", "service_error", "AccessDeniedException"): "authorization_denied",
    ("poll_failed", "service_error", "ThrottlingException"): "rate_limited",
}
_EXCEPTION_FAILURE_CLASSIFICATIONS: Final[dict[str, _SafeFailureClassification]] = {
    "ConnectionResetError": "connectivity_failure",
    "PermissionError": "authorization_denied",
    "TimeoutError": "timeout",
}
_TEXTRACT_OBJECT_UNREADABLE_TUPLE: Final[tuple[str, str, str, str]] = (
    "submit_failed",
    "service_error",
    "InvalidS3ObjectException",
    "s3_object_unreadable",
)
_TEXTRACT_OBJECT_UNREADABLE_REMEDIATION: Final = (
    "Check that the pipeline AWS role can read the referenced S3 object and that the object is in the Amazon Textract endpoint region."
)
_STATUS_FAILURE_CLASSIFICATIONS: Final[dict[int, _SafeFailureClassification]] = {
    401: "authentication_failed",
    403: "authorization_denied",
    408: "timeout",
    429: "rate_limited",
}
_JSON_PAYLOAD_TYPE_NAMES: Final[dict[type[object], str]] = {
    bool: "bool",
    dict: "dict",
    float: "float",
    int: "int",
    list: "list",
    str: "str",
}


class RunDiagnosticsAuditUnavailableError(RuntimeError):
    """Raised when a linked run's expected Landscape store cannot be read.

    Sibling of ``outputs.RunOutputsAuditUnavailableError``. A run row that
    carries a ``landscape_run_id`` was admitted to Landscape, so the store
    existed; a missing file now is deleted, unmounted, or misconfigured audit
    storage. Rendering that as a zero-record diagnostics projection would be
    indistinguishable from a genuinely clean run and would conceal evidence
    loss (elspeth-1d24bb0d96), so the read raises instead and the routes
    translate it to an explicit 503.
    """

    def __init__(self, *, landscape_run_id: str, landscape_url: str) -> None:
        audit_location = database_url_location(landscape_url, sqlite_path=True)
        self.landscape_run_id = landscape_run_id
        self.audit_location = audit_location
        super().__init__(f"Run diagnostics audit database is unavailable for landscape_run_id={landscape_run_id!r} at {audit_location!r}")


def llm_safe_diagnostics_snapshot(diagnostics: RunDiagnosticsResponse) -> dict[str, Any]:
    """Return a diagnostics projection safe to embed in an LLM prompt.

    The REST diagnostics response intentionally keeps raw operation error text
    for the operator UI. The diagnostics explanation LLM is a different
    boundary: provider/runtime error bodies are untrusted text, so they are
    replaced with generated summaries before prompt construction.
    """
    snapshot = diagnostics.model_dump(mode="json")
    for token in snapshot["tokens"]:
        for state in token["states"]:
            state["error"] = _summarize_error_payload_for_llm(state["error"])
            if (reason := state["success_reason"]) is not None:
                state["success_reason"] = _summarize_success_for_llm(reason)
    for operation in snapshot["operations"]:
        operation["error_message"] = _redacted_error_message_for_llm(operation["error_message"])
    for discard in snapshot["discards"]:
        discard["error"] = _redacted_error_message_for_llm(discard["error"])
    failure_detail = snapshot["failure_detail"]
    if failure_detail is not None:
        failure_detail["error_message"] = _redacted_error_message_for_llm(failure_detail["error_message"])
    return snapshot


def _summarize_success_for_llm(reason: JsonValue) -> dict[str, bool | int | str | list[str] | dict[str, int | str]]:
    summary: dict[str, bool | int | str | list[str] | dict[str, int | str]] = {"redacted": True}
    if type(reason) is not dict:
        return summary
    for key, value in reason.items():
        if key == "action" and type(value) is str and value in get_args(TransformActionCategory):
            summary[key] = value
        elif key in ("fields_added", "fields_modified", "fields_removed") and type(value) is list:
            summary[key] = [name for name in value if is_valid_field_name(name)]
        elif key == "queries_completed" and type(value) is int and value >= 0:
            summary[key] = value
        elif key == "validation_warnings" and type(value) is list:
            summary["validation_warning_count"] = len(value)
        elif key == "metadata" and type(value) is dict:
            counts = ("row_count", "page_count", "block_count", "warning_count", "chunk_count", "skipped_count", "quarantined_count")
            codes = (("result_status", "succeeded"), ("finish_reason", "stop"))
            summary["metadata_count"] = len(value)
            counted: dict[str, int | str] = {k: v for k, v in value.items() if k in counts and type(v) is int and v >= 0}
            summary[key] = counted | {k: code for k, code in codes if k in value and value[k] == code}
    return summary


def _redacted_error_message_for_llm(error_message: str | None) -> str | None:
    if error_message is None:
        return None
    return f"[diagnostic error text redacted before LLM prompt; chars={len(error_message)}; lines={len(error_message.splitlines()) or 1}]"


@trust_boundary(
    tier=3,
    source="RunDiagnosticNodeState.error (typed Any) — the JSON-decoded node_states.error_json audit column, "
    "whose body is an ExecutionError envelope carrying provider/runtime error bodies and arbitrary exception "
    "to_audit_dict() content; no first-party contract guarantees its keys or their value types",
    source_param="error_payload",
    suppresses=("R1",),
    invariant="never raises on error_payload shape; returns None only for an absent payload, and otherwise a "
    "fixed-key summary envelope that emits reason/status/classification/remediation only for values passing "
    "their own exact-type and membership checks, so an unrecognised or malformed payload degrades to the "
    "redacted shape-only summary rather than leaking payload text",
    non_raising=True,
)
def _summarize_error_payload_for_llm(error_payload: Any | None) -> dict[str, object] | None:
    if error_payload is None:
        return None
    try:
        serialized_chars = len(json.dumps(error_payload, sort_keys=True, allow_nan=False))
    except (RecursionError, TypeError, UnicodeError, ValueError):
        serialized_chars = None
    summary: dict[str, object] = {
        "redacted": True,
        "payload_type": _JSON_PAYLOAD_TYPE_NAMES.get(type(error_payload), "unknown"),
        "serialized_chars": serialized_chars,
    }
    if type(error_payload) is dict:
        reason = error_payload.get("reason")
        if type(reason) is str and reason in _SAFE_TRANSFORM_ERROR_REASONS:
            summary["reason"] = reason

        valid_statuses: list[int] = []
        for field_name in ("status_code", "http_status"):
            status = error_payload.get(field_name)
            if type(status) is int and 100 <= status <= 599:
                summary[field_name] = status
                valid_statuses.append(status)

        classification: _SafeFailureClassification | None = None
        remediation: str | None = None
        error_type = error_payload.get("error_type")
        code = error_payload.get("code")
        cause = error_payload.get("cause")
        if type(reason) is str and type(error_type) is str and type(code) is str:
            if type(cause) is str and (reason, error_type, code, cause) == _TEXTRACT_OBJECT_UNREADABLE_TUPLE:
                classification = "source_object_unreadable"
                remediation = _TEXTRACT_OBJECT_UNREADABLE_REMEDIATION
            else:
                classification = _PROVIDER_FAILURE_CLASSIFICATIONS.get((reason, error_type, code))
        if classification is None and "reason" not in error_payload:
            exception_type = error_payload.get("type")
            if type(exception_type) is str and type(error_payload.get("exception")) is str:
                classification = _EXCEPTION_FAILURE_CLASSIFICATIONS.get(exception_type)
        if classification is None and valid_statuses and all(status == valid_statuses[0] for status in valid_statuses):
            status = valid_statuses[0]
            classification = _STATUS_FAILURE_CLASSIFICATIONS.get(status)
            if classification is None and 500 <= status <= 599:
                classification = "provider_unavailable"
        if classification is not None:
            summary["failure_classification"] = classification
            if remediation is not None:
                summary["remediation"] = remediation
    return summary


def _bounded_limit(limit: int) -> int:
    if limit < 1:
        raise ValueError("diagnostics limit must be >= 1")
    return min(limit, _MAX_DIAGNOSTIC_LIMIT)


def _decode_json(value: str | None) -> Any | None:
    if value is None:
        return None
    return canonical_json_loads(value)


@dataclass(frozen=True, slots=True)
class _NodeStateErrorEnvelope:
    """The two correlation-relevant fields of one decoded ``node_states.error_json`` value.

    An ELSPETH-owned projection of a Tier-3 envelope, constructed only by
    :func:`_node_state_error_envelope`. Both fields are normalised to "a
    non-blank ``str``, or ``None``" so the correlation policy that consumes
    them reads owned attributes nominally instead of re-checking payload
    shapes — and so ``error_type`` is always hashable, which a raw
    ``payload["type"]`` is not (a list or mapping there would raise
    ``TypeError`` on the ``_DIVERSION_ERROR_TYPES`` membership test).
    """

    error_type: str | None
    exception_text: str | None


@trust_boundary(
    tier=3,
    source="the JSON-decoded body of node_states.error_json — a Landscape Text column holding a serialised "
    "ExecutionError envelope whose shape is not schema-enforced, predates the current envelope guarantees, "
    "and carries exception text originating in third-party driver and provider exceptions",
    source_param="payload",
    suppresses=("R1", "R5"),
    invariant="never raises on payload shape; returns None for any non-mapping payload and otherwise a "
    "_NodeStateErrorEnvelope whose every field is a non-blank str or None, so an unrecognised envelope "
    "degrades to 'this state does not correlate' rather than propagating an unvalidated value",
    non_raising=True,
)
def _node_state_error_envelope(payload: Any | None) -> _NodeStateErrorEnvelope | None:
    """Project a decoded error envelope onto the fields correlation reads.

    ``exception`` is the field to key on — ``ExecutionError`` requires it
    non-empty, whereas ``context`` is an optional structured payload only
    populated for exceptions exposing ``to_audit_dict()``. It is read as a
    fallback for envelopes predating that guarantee.
    """
    if not isinstance(payload, dict):
        return None
    error_type = payload.get("type")
    exception_text = payload.get("exception")
    if not isinstance(exception_text, str) or not exception_text.strip():
        context = payload.get("context")
        exception_text = context.get("message") if isinstance(context, dict) else None
    if not isinstance(exception_text, str) or not exception_text.strip():
        exception_text = None
    return _NodeStateErrorEnvelope(
        error_type=error_type if isinstance(error_type, str) else None,
        exception_text=exception_text,
    )


def _node_state_error_correlating_exception(error_json: str | None, operation_error_message: str | None) -> str | None:
    """The exception this failed node_state records, when it explains the operation.

    There is no persisted linkage from an operation to the node_state that
    aborted it, so correlate on the recorded error instead. Both sides render
    the same exception through the same scrubber: ``operations.error_message``
    is ``scrub_text_for_audit(str(exc))`` (``core/operations.py``
    ``_render_exception``) and ``ExecutionError.exception`` is the same scrub of
    the same string (``contracts/errors.py`` ``__post_init__``). So when the
    state is the operation's cause, its ``exception`` appears verbatim inside
    the operation's message. Substring rather than equality: the operation
    message may carry wrapper/cause chain text around it. A substring that is
    not the whole message must clear ``_MINIMUM_SUBSTRING_CORRELATION_LENGTH``.

    The matched text is returned rather than a verdict because correlation does
    not decide attribution on its own: several states can correlate to one
    operation, and the caller ranks them by how specifically each matches.

    Envelope shape is not this function's problem:
    :func:`_node_state_error_envelope` is the Tier-3 boundary that parses the
    decoded payload into an owned ``_NodeStateErrorEnvelope``, so everything
    below reads normalised owned attributes.

    Returns None for an absent, syntactically undecodable, or unrecognised
    exception envelope, an empty message that would match
    indiscriminately, or a fragment too short to identify a failure. A false
    negative costs scope-owner attribution (the prior behaviour); a false
    positive names an unrelated node, which is the defect this exists to
    prevent.
    """
    if error_json is None:
        return None
    try:
        payload = read_node_error(error_json)
    except InvalidRecordedSyntaxError:
        # Only this optional attribution scan may skip undecodable text.
        # Duplicate fields, retired verdicts and damaged evidence still fail.
        return None
    if not operation_error_message:
        return None
    envelope = _node_state_error_envelope(payload)
    if envelope is None:
        return None
    if envelope.error_type in _DIVERSION_ERROR_TYPES:
        # A diverted row is never the cause of a failed operation: its batch
        # effect published, and the operation that failed is a different one.
        # This was structurally unreachable while these states recorded only
        # `effect-diversion:<hash>`, which could not appear inside another
        # exception's message. Now that they disclose the sink's own prose
        # (elspeth-9595abb7b0), a diversion sharing a driver-error phrase with a
        # genuinely failed operation could out-rank the true raiser and point
        # the operator at a sink that merely dropped a row. Excluded by kind
        # rather than left to the substring gate, because the kind is exactly
        # what makes it a non-cause.
        return None
    candidate = envelope.exception_text
    if candidate is None:
        return None
    if candidate == REDACTED_SECRET_TEXT:
        # The scrubber replaces a whole secret-bearing message with one
        # constant, so two unrelated exceptions can become byte-identical here.
        # That equality carries no causal information — and it would otherwise
        # take the exact-match rank, naming a bystander confidently.
        return None
    if candidate == operation_error_message:
        return candidate
    if len(candidate) < _MINIMUM_SUBSTRING_CORRELATION_LENGTH:
        return None
    return candidate if candidate in operation_error_message else None


def _max_datetime(values: list[datetime | None]) -> datetime | None:
    present = [value for value in values if value is not None]
    if not present:
        return None
    return restore_utc(max(present))


def _count_by_value(conn: Connection, table: Any, column: Any, *, run_id: str) -> dict[Any, Any]:
    stmt = select(column, func.count().label("count")).where(table.c.run_id == run_id).group_by(column)
    return {row[0]: row._mapping["count"] for row in conn.execute(stmt)}


def _empty_diagnostics(
    *,
    run_id: str,
    landscape_run_id: str,
    run_status: SessionRunStatus,
    cancel_requested: bool = False,
    limit: int,
) -> RunDiagnosticsResponse:
    preview_limit = _bounded_limit(limit)
    return RunDiagnosticsResponse(
        run_id=run_id,
        landscape_run_id=landscape_run_id,
        run_status=run_status,
        cancel_requested=cancel_requested,
        summary=RunDiagnosticSummary(
            token_count=0,
            preview_limit=preview_limit,
            preview_truncated=False,
            discard_count=0,
            state_counts={},
            operation_counts={},
            latest_activity_at=None,
        ),
        tokens=[],
        operations=[],
        artifacts=[],
        discards=[],
    )


def load_run_diagnostics_for_settings(
    settings: WebSettings,
    *,
    run_id: str,
    landscape_run_id: str | None,
    run_status: SessionRunStatus,
    cancel_requested: bool = False,
    limit: int = _DEFAULT_DIAGNOSTIC_LIMIT,
) -> RunDiagnosticsResponse:
    """Open Landscape from web settings and return a bounded run snapshot.

    ``landscape_run_id`` is the raw link from the sessions run row — ``None``
    when the engine has not admitted the run to Landscape. That distinction is
    what makes a missing store file classifiable: a linked run's store existed
    when the link was written, so its absence is evidence loss and raises
    :class:`RunDiagnosticsAuditUnavailableError`; an unlinked run has nothing
    recorded yet, so the empty projection is the honest answer (and querying
    would create an empty audit database on fresh deployments). The service
    links the run row moments before it opens the store for writing, so a
    poll racing that window sees a retryable 503 rather than a false clean.
    """
    effective_landscape_run_id = landscape_run_id or run_id
    landscape_url = settings.get_landscape_url()
    if _sqlite_database_file_missing(landscape_url):
        if landscape_run_id is not None:
            raise RunDiagnosticsAuditUnavailableError(landscape_run_id=landscape_run_id, landscape_url=landscape_url)
        return _empty_diagnostics(
            run_id=run_id,
            landscape_run_id=effective_landscape_run_id,
            run_status=run_status,
            cancel_requested=cancel_requested,
            limit=limit,
        )

    db = LandscapeDB.from_url(
        landscape_url,
        passphrase=settings.landscape_passphrase,
        create_tables=False,
        read_only=True,
    )
    try:
        return load_run_diagnostics_from_db(
            db,
            run_id=run_id,
            landscape_run_id=effective_landscape_run_id,
            run_status=run_status,
            cancel_requested=cancel_requested,
            limit=limit,
        )
    finally:
        db.close()


def load_run_diagnostics_from_db(
    db: LandscapeDB,
    *,
    run_id: str,
    landscape_run_id: str,
    run_status: SessionRunStatus,
    cancel_requested: bool = False,
    limit: int = _DEFAULT_DIAGNOSTIC_LIMIT,
) -> RunDiagnosticsResponse:
    """Return a bounded diagnostics snapshot for one Landscape run."""
    preview_limit = _bounded_limit(limit)

    with db.read_only_connection() as conn:
        token_count = int(
            conn.execute(select(func.count()).select_from(tokens_table).where(tokens_table.c.run_id == landscape_run_id)).scalar_one()
        )

        token_stmt = (
            select(
                tokens_table.c.token_id,
                tokens_table.c.row_id,
                rows_table.c.row_index,
                tokens_table.c.join_group_id,
                tokens_table.c.step_in_pipeline,
                tokens_table.c.created_at,
                token_outcomes_table.c.outcome.label("terminal_outcome"),
            )
            .select_from(
                tokens_table.join(
                    rows_table,
                    and_(
                        tokens_table.c.row_id == rows_table.c.row_id,
                        tokens_table.c.run_id == rows_table.c.run_id,
                    ),
                ).outerjoin(
                    token_outcomes_table,
                    and_(
                        token_outcomes_table.c.token_id == tokens_table.c.token_id,
                        token_outcomes_table.c.run_id == tokens_table.c.run_id,
                        token_outcomes_table.c.completed == 1,
                    ),
                )
            )
            .where(tokens_table.c.run_id == landscape_run_id)
            .order_by(rows_table.c.row_index.asc(), tokens_table.c.created_at.asc(), tokens_table.c.token_id.asc())
            .limit(preview_limit)
        )
        token_rows = list(conn.execute(token_stmt))
        token_ids = tuple(row.token_id for row in token_rows)

        lineage_by_token: dict[str, list[RunDiagnosticLineageFrame]] = {token_id: [] for token_id in token_ids}
        if token_ids:
            lineage_stmt = (
                select(
                    token_lineage_frames_table.c.token_id,
                    token_lineage_frames_table.c.depth,
                    token_lineage_frames_table.c.kind,
                    token_lineage_frames_table.c.group_id,
                    token_lineage_frames_table.c.member_key,
                )
                .where(token_lineage_frames_table.c.run_id == landscape_run_id)
                .where(token_lineage_frames_table.c.token_id.in_(token_ids))
                .order_by(token_lineage_frames_table.c.token_id, token_lineage_frames_table.c.depth)
            )
            for frame_row in conn.execute(lineage_stmt):
                _, frame = load_lineage_frame(frame_row, run_id=landscape_run_id)
                lineage_by_token[frame_row.token_id].append(
                    RunDiagnosticLineageFrame(kind=frame.kind.value, group_id=frame.group_id, member_key=frame.member_key)
                )

        states_by_token: dict[str, list[RunDiagnosticNodeState]] = {token_id: [] for token_id in token_ids}
        if token_ids:
            state_stmt = (
                select(
                    node_states_table.c.state_id,
                    node_states_table.c.token_id,
                    node_states_table.c.node_id,
                    node_states_table.c.step_index,
                    node_states_table.c.attempt,
                    node_states_table.c.status,
                    node_states_table.c.duration_ms,
                    node_states_table.c.started_at,
                    node_states_table.c.completed_at,
                    node_states_table.c.error_json,
                    node_states_table.c.success_reason_json,
                )
                .where(
                    and_(
                        checked_only(node_states_table.c.run_id == landscape_run_id),
                        node_states_table.c.token_id.in_(token_ids),
                    )
                )
                .order_by(
                    node_states_table.c.token_id.asc(),
                    node_states_table.c.step_index.asc(),
                    node_states_table.c.attempt.asc(),
                    node_states_table.c.started_at.asc(),
                )
            )
            for row in conn.execute(state_stmt):
                states_by_token[row.token_id].append(
                    RunDiagnosticNodeState(
                        state_id=row.state_id,
                        token_id=row.token_id,
                        node_id=row.node_id,
                        step_index=row.step_index,
                        attempt=row.attempt,
                        status=row.status,
                        duration_ms=row.duration_ms,
                        started_at=restore_utc(row.started_at),
                        completed_at=None if row.completed_at is None else restore_utc(row.completed_at),
                        error=read_node_error(row.error_json) if row.error_json is not None or row.status == "failed" else None,
                        success_reason=_decode_json(row.success_reason_json),
                    )
                )

        operation_stmt = (
            select(
                operations_table.c.operation_id,
                operations_table.c.node_id,
                operations_table.c.operation_type,
                operations_table.c.sink_effect_id,
                operations_table.c.status,
                operations_table.c.duration_ms,
                operations_table.c.started_at,
                operations_table.c.completed_at,
                operations_table.c.error_message,
            )
            .where(operations_table.c.run_id == landscape_run_id)
            .order_by(operations_table.c.started_at.asc(), operations_table.c.operation_id.asc())
            .limit(_OPERATION_PREVIEW_LIMIT)
        )
        operations = [
            RunDiagnosticOperation(
                operation_id=row.operation_id,
                node_id=row.node_id,
                operation_type=row.operation_type,
                sink_effect_id=row.sink_effect_id,
                status=row.status,
                duration_ms=row.duration_ms,
                started_at=restore_utc(row.started_at),
                completed_at=None if row.completed_at is None else restore_utc(row.completed_at),
                error_message=row.error_message,
            )
            for row in conn.execute(operation_stmt)
        ]

        # Latest failed operation — surfaces the cause when the operations
        # preview limit (_OPERATION_PREVIEW_LIMIT) would have buried it. We pick
        # the most recently completed failed op with a non-empty error_message;
        # the Landscape recorder writes the full exception chain text there
        # (wrapper + cause + any HTTP response body captured at the wrap site).
        failure_stmt = (
            select(
                operations_table.c.operation_id,
                operations_table.c.node_id,
                operations_table.c.operation_type,
                operations_table.c.error_message,
                operations_table.c.completed_at,
                operations_table.c.started_at,
            )
            .where(
                and_(
                    operations_table.c.run_id == landscape_run_id,
                    operations_table.c.status == "failed",
                    operations_table.c.error_message.isnot(None),
                )
            )
            .order_by(
                operations_table.c.completed_at.desc().nulls_last(),
                operations_table.c.started_at.desc(),
                operations_table.c.operation_id.asc(),
            )
            .limit(1)
        )
        failure_row = conn.execute(failure_stmt).first()
        failure_detail: RunDiagnosticFailureDetail | None = None
        if failure_row is not None:
            failed_at = failure_row.completed_at or failure_row.started_at
            failure_node_id = failure_row.node_id

            # Attribution: operations.node_id names the node OWNING the
            # operation scope, not the node that raised. A source_load scope
            # spans the whole row loop, so a transform crash propagating up
            # through it lands on an operation row carrying the SOURCE node
            # (elspeth-8e5cc5ced0). The failed node_state written by
            # NodeStateGuard carries the true raising node, so prefer it.
            # Queried independently of the preview-limited token query above:
            # the failing token may sort outside the preview window.
            #
            # But ONLY when that state is the operation's own cause. "Latest
            # failed node_state" is a positional guess, not a causal link, and
            # a run can hold a failed state that never failed the run at all —
            # a row diverted by on_error, say — while the operation aborted for
            # an unrelated reason. Attributing the source's own crash to a
            # discarded row's transform is the original defect in the opposite
            # direction. There is no persisted operation->state linkage to join
            # on, so correlate on the recorded error: both sides render the
            # SAME exception through the audit scrubber, so the state's message
            # appears verbatim in operations.error_message when it is the cause.
            # No correlated state => keep the operation's owner, which is at
            # least the scope that aborted.
            failed_state_stmt = (
                select(
                    node_states_table.c.node_id,
                    node_states_table.c.completed_at,
                    node_states_table.c.error_json,
                )
                .where(
                    and_(
                        node_states_table.c.run_id == landscape_run_id,
                        node_states_table.c.status == "failed",
                    )
                )
                .order_by(
                    node_states_table.c.completed_at.desc().nulls_last(),
                    node_states_table.c.started_at.desc(),
                    node_states_table.c.state_id.asc(),
                )
                .limit(_FAILED_STATE_CORRELATION_SCAN_LIMIT)
            )
            # Rank the correlated states; do not take the first one found. One
            # exception can terminalize several nodes' states with the same
            # message — a failsink boundary failure terminalizes the failsink
            # states that raised AND the primary divert anchors that did not
            # (executors/sink.py, elspeth-2a75af7f8f) — and a substring match
            # can correlate a state that shares no exception at all, so the
            # scan's recency order alone picks whichever was written last,
            # which need not be the raiser.
            #
            # Ordering, strongest term first: the operation's OWN node recorded
            # a correlating failure; the candidate is the operation's whole
            # message rather than a fragment of it; the candidate is longer,
            # so the more specific match; then scan order, which leaves
            # equally-specific candidates resolved by recency as before.
            #
            # Matching the operation's node is positive evidence when present;
            # its ABSENCE is not evidence, because for a scope-owning operation
            # (source_load) no failed state carries the source's node at all —
            # the case this correlation was built for. So no term can be
            # settled early and the scan runs to completion: a node match found
            # first is not evidence that no better candidate follows it.
            correlated_state = None
            correlated_rank: tuple[bool, bool, int] | None = None
            for failed_state_row in conn.execute(failed_state_stmt):
                candidate = _node_state_error_correlating_exception(failed_state_row.error_json, failure_row.error_message)
                if candidate is None:
                    continue
                rank = (
                    failed_state_row.node_id == failure_row.node_id,
                    candidate == failure_row.error_message,
                    len(candidate),
                )
                if correlated_rank is None or rank > correlated_rank:
                    correlated_state = failed_state_row
                    correlated_rank = rank
            if correlated_state is not None:
                failure_node_id = correlated_state.node_id
                if correlated_state.completed_at is not None:
                    failed_at = correlated_state.completed_at

            failure_detail = RunDiagnosticFailureDetail(
                operation_id=failure_row.operation_id,
                node_id=failure_node_id,
                operation_type=failure_row.operation_type,
                error_message=failure_row.error_message,
                failed_at=restore_utc(failed_at),
            )

        artifact_stmt = (
            select(
                artifacts_table.c.artifact_id,
                artifacts_table.c.sink_node_id,
                artifacts_table.c.produced_by_state_id,
                artifacts_table.c.sink_effect_id,
                artifacts_table.c.artifact_type,
                artifacts_table.c.path_or_uri,
                artifacts_table.c.size_bytes,
                artifacts_table.c.publication_performed,
                artifacts_table.c.publication_evidence_kind,
                artifacts_table.c.created_at,
            )
            .where(artifacts_table.c.run_id == landscape_run_id)
            .order_by(artifacts_table.c.created_at.desc(), artifacts_table.c.artifact_id.asc())
            .limit(_ARTIFACT_PREVIEW_LIMIT)
        )
        artifacts: list[RunDiagnosticArtifact] = []
        for row in conn.execute(artifact_stmt):
            producer_kind = artifact_producer_kind(
                produced_by_state_id=row.produced_by_state_id,
                sink_effect_id=row.sink_effect_id,
            )
            require_recorded_database_location(row.artifact_type, row.path_or_uri)
            validate_artifact_publication_projection(
                producer_kind=producer_kind,
                publication_performed=row.publication_performed,
                publication_evidence_kind=row.publication_evidence_kind,
            )
            artifacts.append(
                RunDiagnosticArtifact(
                    artifact_id=row.artifact_id,
                    sink_node_id=row.sink_node_id,
                    producer_kind=producer_kind,
                    produced_by_state_id=row.produced_by_state_id,
                    sink_effect_id=row.sink_effect_id,
                    artifact_type=row.artifact_type,
                    path_or_uri=row.path_or_uri,
                    size_bytes=row.size_bytes,
                    publication_performed=row.publication_performed,
                    publication_evidence_kind=row.publication_evidence_kind,
                    created_at=restore_utc(row.created_at),
                )
            )

        # Source-validation discards (elspeth-43f52d69a4). A row discarded at
        # source validation was never admitted: no rows entry, no token, no
        # node_state, and the source_load operation COMPLETES — so every
        # token- and operation-anchored query above is structurally blind to
        # it, and failure_detail (which requires a FAILED operation) is the
        # wrong carrier. validation_errors is the one table holding the
        # reason; project it directly, scoped to the 'discard' sentinel —
        # a quarantined row (destination = a sink name) has a token trail
        # that already discloses its reason through `tokens`.
        discard_count = int(
            conn.execute(
                select(func.count()).select_from(validation_errors_table).where(discarded_by_source((landscape_run_id,)))
            ).scalar_one()
        )
        discards: list[RunDiagnosticDiscard] = []
        if discard_count:
            discard_stmt = (
                select(
                    validation_errors_table.c.node_id,
                    validation_errors_table.c.schema_mode,
                    validation_errors_table.c.error,
                    validation_errors_table.c.created_at,
                )
                .where(discarded_by_source((landscape_run_id,)))
                .order_by(validation_errors_table.c.created_at.asc(), validation_errors_table.c.error_id.asc())
                .limit(preview_limit)
            )
            discards = [
                RunDiagnosticDiscard(
                    stage="source_validation",
                    node_id=row.node_id,
                    schema_mode=row.schema_mode,
                    error=row.error,
                    created_at=restore_utc(row.created_at),
                )
                for row in conn.execute(discard_stmt)
            ]

        latest_candidates: list[datetime | None] = [
            conn.execute(select(func.max(tokens_table.c.created_at)).where(tokens_table.c.run_id == landscape_run_id)).scalar_one_or_none(),
            conn.execute(
                select(func.max(node_states_table.c.started_at)).where(node_states_table.c.run_id == landscape_run_id)
            ).scalar_one_or_none(),
            conn.execute(
                select(func.max(node_states_table.c.completed_at)).where(node_states_table.c.run_id == landscape_run_id)
            ).scalar_one_or_none(),
            conn.execute(
                select(func.max(operations_table.c.started_at)).where(operations_table.c.run_id == landscape_run_id)
            ).scalar_one_or_none(),
            conn.execute(
                select(func.max(operations_table.c.completed_at)).where(operations_table.c.run_id == landscape_run_id)
            ).scalar_one_or_none(),
            conn.execute(
                select(func.max(artifacts_table.c.created_at)).where(artifacts_table.c.run_id == landscape_run_id)
            ).scalar_one_or_none(),
        ]

        state_counts = _count_by_value(conn, node_states_table, node_states_table.c.status, run_id=landscape_run_id)
        operation_counts = _count_by_value(conn, operations_table, operations_table.c.operation_type, run_id=landscape_run_id)

    return RunDiagnosticsResponse(
        run_id=run_id,
        landscape_run_id=landscape_run_id,
        run_status=run_status,
        cancel_requested=cancel_requested,
        summary=RunDiagnosticSummary(
            token_count=token_count,
            preview_limit=preview_limit,
            preview_truncated=token_count > preview_limit,
            discard_count=discard_count,
            state_counts=state_counts,
            operation_counts=operation_counts,
            latest_activity_at=_max_datetime(latest_candidates),
        ),
        tokens=[
            RunDiagnosticToken(
                token_id=row.token_id,
                row_id=row.row_id,
                row_index=row.row_index,
                lineage=lineage_by_token[row.token_id],
                join_group_id=row.join_group_id,
                step_in_pipeline=row.step_in_pipeline,
                created_at=restore_utc(row.created_at),
                terminal_outcome=row.terminal_outcome,
                states=states_by_token[row.token_id],
            )
            for row in token_rows
        ],
        operations=operations,
        artifacts=artifacts,
        discards=discards,
        failure_detail=failure_detail,
    )
