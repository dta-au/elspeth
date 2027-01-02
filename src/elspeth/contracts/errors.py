"""Error and reason schema contracts.

Frozen dataclasses and TypedDict schemas for structured error payloads
in the audit trail.  These provide consistent shapes for executor error
recording.
"""

import math
from collections.abc import Mapping
from dataclasses import InitVar, dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NotRequired, Required, TypedDict, cast

from elspeth.contracts.audit_evidence import AuditEvidenceBase
from elspeth.contracts.declaration_contracts import DeclarationContractViolation
from elspeth.contracts.field_spelling import HEADER_SPELLING_RULE, HeaderSpelling, describe_header_spellings
from elspeth.contracts.freeze import deep_freeze, freeze_fields
from elspeth.contracts.secret_scrub import render_exception_for_audit, scrub_payload_for_audit, scrub_text_for_audit

# Re-export FrameworkBugError which lives in tier_registry to break the import
# cycle between the registry primitive and the public exception module. Apply
# @tier_1_error here so the decoration happens in errors.py (the canonical
# Tier-1 declaration site). The re-exported name is identical to the class
# object in tier_registry — isinstance/except identity is preserved.
from elspeth.contracts.tier_registry import FrameworkBugError as _FrameworkBugError
from elspeth.contracts.tier_registry import tier_1_error

_REDACTED_SECRET = "<redacted-secret>"
_TRACEBACK_SECRET_WINDOW_SIZE = 4

FrameworkBugError = tier_1_error(
    reason="ADR-008: framework internal inconsistency — engine bug",
    caller_module=__name__,
)(_FrameworkBugError)

if TYPE_CHECKING:
    from elspeth.contracts.call_data import ModelRefusal
    from elspeth.contracts.checkpoint import ResumeRefusalCause
    from elspeth.contracts.coalesce_metadata import CoalesceMetadata
    from elspeth.contracts.coordination import RegisteredWorker


# TIER-2: Configuration/preflight refusal for sinks that cannot satisfy the recoverable-effect contract; no audit mutation has begun.
class SinkEffectCapabilityError(ValueError):
    """A sink cannot safely participate in recoverable effect publication."""


# TIER-2: An expected negative verify verdict over intact evidence; no integrity failure occurred.
class VerificationMismatchError(Exception):
    """A live verify input or result differs from intact source-run evidence."""


def _scrub_traceback_for_audit(traceback_text: str) -> str:
    """Scrub traceback lines independently so safe frame diagnostics survive."""
    lines = traceback_text.splitlines(keepends=True)
    line_parts = [_split_line_ending(line) for line in lines]

    redacted_indexes: set[int] = set()
    scrubbed_content_by_index: dict[int, str] = {}
    for index, (content, _line_ending) in enumerate(line_parts):
        scrubbed_content = scrub_text_for_audit(content)
        scrubbed_content_by_index[index] = scrubbed_content
        if scrubbed_content != content:
            redacted_indexes.add(index)

    nonstructural_runs = _nonstructural_traceback_runs(line_parts)
    for run_start, run_stop in nonstructural_runs:
        tail_start = _traceback_exception_tail_start(line_parts, run_start, run_stop)
        if tail_start is not None:
            tail_text = _join_line_parts(line_parts[tail_start:run_stop])
            if scrub_text_for_audit(tail_text) != tail_text:
                redacted_indexes.update(range(tail_start, run_stop))

    # Scan bounded windows across every line boundary. Exception text is
    # attacker-controlled and may itself look like traceback structure, so a
    # structural classification must not create a secret-scrubbing boundary.
    for window_size in range(2, _TRACEBACK_SECRET_WINDOW_SIZE + 1):
        for start in range(len(line_parts) - window_size + 1):
            stop = start + window_size
            window_indexes = range(start, stop)
            if any(index in redacted_indexes for index in window_indexes):
                continue
            window_text = _join_line_parts(line_parts[start:stop])
            if scrub_text_for_audit(window_text) != window_text:
                redacted_indexes.update(window_indexes)

    return "".join(
        f"{scrubbed_content_by_index[index] if index not in redacted_indexes else _REDACTED_SECRET}{line_ending}"
        for index, (_content, line_ending) in enumerate(line_parts)
    )


def _split_line_ending(line: str) -> tuple[str, str]:
    content = line.rstrip("\r\n")
    return content, line[len(content) :]


def _nonstructural_traceback_runs(line_parts: list[tuple[str, str]]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    run_start: int | None = None
    for index, (content, _line_ending) in enumerate(line_parts):
        if _is_traceback_structure_line(content):
            if run_start is not None:
                runs.append((run_start, index))
                run_start = None
            continue
        if run_start is None:
            run_start = index
    if run_start is not None:
        runs.append((run_start, len(line_parts)))
    return runs


def _traceback_exception_tail_start(line_parts: list[tuple[str, str]], run_start: int, run_stop: int) -> int | None:
    for index in range(run_start, run_stop):
        content = line_parts[index][0]
        if _is_traceback_exception_message_line(content):
            return index
    return None


def _is_traceback_exception_message_line(content: str) -> bool:
    candidate = content.lstrip(" |")
    type_name, separator, _message = candidate.partition(":")
    if not separator:
        return False
    return bool(type_name) and all(part.isidentifier() for part in type_name.split("."))


def _is_traceback_structure_line(content: str) -> bool:
    return (
        content.endswith("Traceback (most recent call last):")
        or content.lstrip().startswith('File "')
        or content.startswith("During handling of the above exception")
        or content.startswith("The above exception was the direct cause")
    )


def _join_line_parts(line_parts: list[tuple[str, str]]) -> str:
    return "".join(f"{content}{line_ending}" for content, line_ending in line_parts)


@dataclass(frozen=True, slots=True)
class FailedTurnMetadata:
    """Route-visible metadata for a compose turn whose audit path failed."""

    assistant_message_id: str | None
    tool_calls_attempted: int
    tool_responses_persisted: int | None = None


# TIER-2: Frozen audit DTO (not a raiseable exception) — records structured error payloads to the Landscape audit trail.
@dataclass(frozen=True, slots=True)
class ExecutionError:
    """Frozen dataclass for execution error payloads.

    Used by executors when recording node state failures.
    Immutable and validated at construction time, consistent with
    other audit DTOs (TokenUsage, LLMCallRequest, etc.).

    The ``exception_type`` field is renamed from ``type`` to avoid
    shadowing the Python builtin.  ``to_dict()`` serializes it back
    as ``"type"`` for hash stability with existing audit records.

    The optional ``context`` field carries structured per-exception payload
    (e.g., ``PassThroughContractViolation.to_audit_dict()``). It is populated
    by ``NodeStateGuard.__exit__`` when the wrapped exception exposes
    ``to_audit_dict()`` — see ``engine/executors/state_guard.py``.
    Serialized as the top-level ``context`` key by ``to_dict()`` so triage
    queries can filter on ``json_extract(error_data, '$.context.<field>')``.
    """

    exception: str  # Secret-scrubbed string representation of the exception
    exception_type: str  # Exception class name (e.g., "ValueError")
    traceback: str | None = None  # Optional full traceback
    phase: str | None = None  # Optional phase indicator (e.g., "flush" for sink flush errors)
    context: Mapping[str, Any] | None = None  # Structured per-exception audit payload (ADR-008)
    recorded_reason: InitVar["RecordedReason | None"] = field(default=None, kw_only=True)

    def __post_init__(self, recorded_reason: "RecordedReason | None") -> None:
        """Validate that required error fields are non-empty.

        These fields are recorded in the audit trail. Empty strings would
        produce valid-looking but uninformative error records.
        """
        object.__setattr__(self, "exception", scrub_text_for_audit(self.exception))
        if self.traceback is not None:
            object.__setattr__(self, "traceback", _scrub_traceback_for_audit(self.traceback))
        if not self.exception:
            raise ValueError("ExecutionError.exception must not be empty")
        if not self.exception_type:
            raise ValueError("ExecutionError.exception_type must not be empty")
        # Deep-freeze the structured context payload (ADR-008) so the Tier-1
        # audit-recording path cannot be mutated after construction.
        if recorded_reason is not None:
            from elspeth.contracts.recorded_error import checked_verdict

            if self.context is not None or self.exception_type != "TransformError":
                raise AuditIntegrityError("A recorded context requires a transform error without a separate context")
            object.__setattr__(self, "context", deep_freeze(checked_verdict(recorded_reason)))
        elif self.context is not None:
            try:
                context_keys = self.context.keys()
            except AttributeError as exc:
                raise TypeError(f"ExecutionError.context must be a mapping, got {type(self.context).__name__}") from exc
            if any(type(key) is not str for key in context_keys):
                raise TypeError("ExecutionError.context keys must be strings")
            object.__setattr__(self, "context", scrub_payload_for_audit(self.context))
            freeze_fields(self, "context")

    @classmethod
    def from_recorded(cls, carrier: "RecordedReason", *, exception: str, phase: str) -> "ExecutionError":
        """Use the recorded verdict's own redaction and per-detail limits.

        The exception label is ordinary text. Only the context is taken from
        validated record bytes, never from an independent plugin mapping.
        """
        if carrier is None:
            raise AuditIntegrityError("A recorded transform error requires its original verdict")
        return cls(exception=exception, exception_type="TransformError", phase=phase, recorded_reason=carrier)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to audit-trail dict.

        Uses ``"type"`` as the key name (not ``exception_type``) to
        maintain hash stability with existing audit records.
        Omits None-valued optional fields.
        """
        d: dict[str, Any] = {
            "exception": self.exception,
            "type": self.exception_type,
        }
        if self.traceback is not None:
            d["traceback"] = self.traceback
        if self.phase is not None:
            d["phase"] = self.phase
        if self.context is not None:
            d["context"] = self.context
        return d


@dataclass(frozen=True, slots=True)
class RowUnionFailureReason:
    """Frozen DTO for row_union barrier failure payloads.

    Used by RowUnionExecutor when recording fork-branch UNION ALL barrier
    failures. v1 is require_all with no partial release, so every failure
    consumes the whole pending group: any timeout, lost branch, or
    end-of-source flush of an incomplete group fails all held branches.
    """

    failure_reason: str  # Why the union failed (e.g., "row_union_timeout")
    expected_branches: tuple[str, ...]  # Branches declared for the union
    branches_arrived: tuple[str, ...]  # Branches held when the failure fired
    timeout_ms: int | None = None  # Timeout that triggered failure (if applicable)

    def __post_init__(self) -> None:
        """Validate row_union failure record invariants."""
        if not self.failure_reason:
            raise ValueError("RowUnionFailureReason.failure_reason must not be empty")
        if not self.expected_branches:
            raise ValueError("RowUnionFailureReason.expected_branches must not be empty")
        if self.timeout_ms is not None and self.timeout_ms < 0:
            raise ValueError(f"RowUnionFailureReason.timeout_ms must be non-negative, got {self.timeout_ms}")
        freeze_fields(self, "expected_branches", "branches_arrived")

    def to_dict(self) -> dict[str, Any]:
        """Serialize to audit-trail dict.

        Omits None-valued optional fields for compact JSON.
        """
        d: dict[str, Any] = {
            "failure_reason": self.failure_reason,
            "expected_branches": list(self.expected_branches),
            "branches_arrived": list(self.branches_arrived),
        }
        if self.timeout_ms is not None:
            d["timeout_ms"] = self.timeout_ms
        return d


@dataclass(frozen=True, slots=True)
class CoalesceFailureReason:
    """Frozen DTO for coalesce/barrier failure payloads.

    Used by CoalesceExecutor when recording fork-join barrier failures.
    These are internal engine errors, not transform or plugin errors.
    """

    failure_reason: str  # Why coalesce failed (e.g., "quorum_not_met")
    expected_branches: tuple[str, ...]  # Branches expected to arrive
    branches_arrived: tuple[str, ...]  # Branches that actually arrived
    merge_policy: str  # Merge policy in effect
    timeout_ms: int | None = None  # Timeout that triggered failure (if applicable)
    select_branch: str | None = None  # Target branch for select policy (if applicable)
    # META-40: the settlement disposition of the MEMBER whose hold this
    # payload closes (a GroupSettlementReason value — "scope_group_failed"
    # for a survivor of the failing group), carried BESIDE the group-level
    # cause in ``failure_reason``. Omitted from the audit dict when None.
    member_disposition: str | None = None

    def __post_init__(self) -> None:
        """Validate coalesce failure record invariants."""
        if not self.failure_reason:
            raise ValueError("CoalesceFailureReason.failure_reason must not be empty")
        if self.member_disposition is not None and not self.member_disposition:
            raise ValueError("CoalesceFailureReason.member_disposition must not be empty when set")
        if not self.merge_policy:
            raise ValueError("CoalesceFailureReason.merge_policy must not be empty")
        if not self.expected_branches:
            raise ValueError("CoalesceFailureReason.expected_branches must not be empty")
        if self.timeout_ms is not None and self.timeout_ms < 0:
            raise ValueError(f"CoalesceFailureReason.timeout_ms must be non-negative, got {self.timeout_ms}")
        freeze_fields(self, "expected_branches", "branches_arrived")

    def to_dict(self) -> dict[str, Any]:
        """Serialize to audit-trail dict.

        Omits None-valued optional fields for compact JSON.
        """
        d: dict[str, Any] = {
            "failure_reason": self.failure_reason,
            "expected_branches": list(self.expected_branches),
            "branches_arrived": list(self.branches_arrived),
            "merge_policy": self.merge_policy,
        }
        if self.timeout_ms is not None:
            d["timeout_ms"] = self.timeout_ms
        if self.select_branch is not None:
            d["select_branch"] = self.select_branch
        if self.member_disposition is not None:
            d["member_disposition"] = self.member_disposition
        return d


class ConfigGateReason(TypedDict):
    """Reason from config-driven gate (expression evaluation).

    Used by gates defined via GateSettings with condition expressions.
    Constructed by GateExecutor.execute_config_gate().

    Fields:
        condition: The expression that was evaluated (e.g., "row['score'] > 100")
        result: The route label that matched (e.g., "true", "false")
    """

    condition: str
    result: str


class ConfigGateErrorReason(TypedDict):
    """Reason for diverting a row whose config-gate expression failed.

    This is row-scoped failure evidence, distinct from ``ConfigGateReason``:
    the latter proves a successful routing decision, while this payload proves
    why no configured route label could be produced for this row.
    """

    condition: str
    error_type: str
    error: str


# RoutingReason union is defined after TransformErrorReason (see RoutingReason below)


# Literal type for transform success actions recorded in Tier 1 audit data.
TransformActionCategory = Literal[
    # Processing actions
    "processed",  # Generic successful processing
    "mapped",  # Field mapping completed
    "validated",  # Validation passed
    "enriched",  # Data enrichment from external source
    "transformed",  # Data transformation applied
    "normalized",  # Data normalization applied
    "filtered",  # Row passed filter criteria
    "classified",  # Classification assigned
    "coerced",  # Type coercion applied
    "assembled_report",  # Report assembly completed
    # Skip/passthrough actions
    "passthrough",  # No changes made (intentional)
    "skipped",  # Processing skipped (e.g., data already present)
    "cached",  # Result retrieved from cache
    # Multi-row/batch actions
    "split",  # One input row emitted multiple output rows
    "aggregated",  # Multiple input rows emitted aggregate output
    # Plugin-specific actions
    "expanded_blob",  # Blob parser emitted rows from stored payload bytes
    "query_completed",  # LLM single-query completion
    "multi_query_enriched",  # LLM multi-query execution completed
    "rag_retrieval",  # RAG retrieval pipeline completed
    # Test/helper action
    "test",  # Generic test fixture success
]


class TransformSuccessReason(TypedDict):
    """Metadata for successful transform operations.

    Provides structured audit information about what a transform did,
    beyond just the input/output data. This enables:
    - Efficient audit queries (fields_modified without diffing)
    - Data quality monitoring (validation_warnings for non-blocking warnings)
    - Conditional path tracking (action distinguishes code paths)

    Used when transforms return TransformResult.success() with optional
    success_reason parameter.

    Required field:
        action: What the transform did. Use TransformActionCategory values
                for common and plugin-specific actions.

    Optional fields:
        fields_modified: List of field names that were changed
        fields_added: List of field names that were added
        fields_removed: List of field names that were removed
        validation_warnings: Non-blocking validation issues (data quality flags)
        metadata: Additional plugin-specific context

    Example usage:
        # Simple action tracking
        TransformResult.success(row, success_reason={"action": "enriched"})

        # Field change tracking
        TransformResult.success(row, success_reason={
            "action": "mapped",
            "fields_modified": ["customer_id", "amount"],
            "fields_added": ["currency_code"],
        })

        # Data quality warning
        TransformResult.success(row, success_reason={
            "action": "validated",
            "validation_warnings": ["amount near threshold (995 of 1000 limit)"],
        })
    """

    action: TransformActionCategory

    # Multi-query success context
    queries_completed: NotRequired[int]  # Number of queries completed in multi-query

    # Field tracking
    fields_modified: NotRequired[list[str]]
    fields_added: NotRequired[list[str]]
    fields_removed: NotRequired[list[str]]

    # Data quality
    validation_warnings: NotRequired[list[str]]

    # Extensibility
    metadata: NotRequired[dict[str, Any]]


# =============================================================================
# Transform Error Reason Types
# =============================================================================


class TemplateErrorEntry(TypedDict):
    """Entry in template_errors list for batch processing failures."""

    row_index: int
    error: str


class RowErrorEntry(TypedDict):
    """Entry in row_errors list for batch processing failures.

    The ``error`` field accepts both simple strings and structured dicts.
    Plugins handling external-API responses may store structured error
    bodies, which are persisted as-is in the audit trail.
    """

    row_index: int
    reason: str
    error: NotRequired[str | dict[str, Any]]


class BucketRegionVerificationEvidence(TypedDict):
    """Safe per-row proof that an S3 bucket region was verified."""

    configured_region: str
    observed_region: str
    proof_source: Literal["response_field", "response_header", "error_header"]
    http_status: int
    cache_status: Literal["live", "cached"]
    flight_id: str
    provider_code: NotRequired[str]


class UsageStats(TypedDict, total=False):
    """LLM token usage statistics.

    Values are ``int | None`` because providers may omit individual fields.
    ``None`` means "provider did not report this value" — distinct from ``0``.
    """

    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None


class QueryFailureDetail(TypedDict):
    """Detailed information about a failed query in multi-query transforms.

    Used when transforms need to report more than just the query name.
    """

    query: str
    error: NotRequired[str]
    error_type: NotRequired[str]
    status_code: NotRequired[int]


class ErrorDetail(TypedDict):
    """Detailed information about an error in batch processing.

    Used when more context is needed than a simple error message string.
    """

    message: str
    error_type: NotRequired[str]
    row_index: NotRequired[int]
    details: NotRequired[str]


# Literal type for compile-time validation of error categories
TransformErrorCategory = Literal[
    "required_input_field_blank",  # A present required LLM input lacks permitted content
    # API/Network errors
    "api_error",
    "api_call_failed",
    "llm_call_failed",
    "limiter_wait_exceeded",
    "network_error",
    "permanent_error",
    "retry_exhausted",  # Engine retry budget exhausted; final underlying error is preserved
    "retry_timeout",
    "transient_error_no_retry",  # Transient error (connection/timeout) but retry disabled
    # Field/validation errors
    "missing_field",
    "missing_scan_field",
    "no_scannable_fields",  # Security scan in 'all' mode found no string-valued fields
    "type_mismatch",
    "validation_failed",
    "invalid_input",
    "too_many_lines",  # Line-expanding transform input exceeds configured max_lines
    "output_too_large",  # Line-expanding transform's estimated aggregate output exceeds configured max_output_bytes
    "blob_not_found",
    "blob_too_large",
    "decode_failed",
    "empty_csv",
    "csv_exhausted_during_skip_rows",
    "csv_parse_error",
    "csv_header_error",
    "csv_config_error",
    "csv_column_count_mismatch",
    "too_many_rows",
    "too_many_images",  # Row-declared image inputs exceed configured max_images_per_call
    "expand_width_exceeded",  # ENGINE-synthesized (like retry_exhausted): a multi-row expansion exceeds
    # settings.max_expand_group_width; refused at the opener before the mint transaction (elspeth-258bd49d81)
    # PDF rasterization (Tier 2 - document bytes that did not survive rendering)
    "pdf_encrypted",  # password/security-protected PDF; no password path exists
    "pdf_malformed",  # pdfium could not parse the document
    "pdf_page_render_failed",  # page(s) refused for render error, memory exhaustion, or invalid geometry; fires under
    # on_page_failure=fail_document, and unconditionally when zero pages survive regardless of on_page_failure
    "pdf_page_too_large",  # a page exceeded max_page_pixels or max_page_bytes; fires under on_page_failure=fail_document,
    # and unconditionally when zero pages survive regardless of on_page_failure
    "pdf_output_too_large",  # cumulative encoded page bytes exceeded max_total_bytes; the whole document is refused
    "render_timeout",  # the document exceeded render_timeout_seconds (wall clock or CPU budget)
    # Template errors
    "template_rendering_failed",
    "template_context_failed",  # Multi-query template context build failed (missing field)
    "all_templates_failed",
    # JSON/response parsing errors
    "json_parse_failed",
    "invalid_json",  # Generic JSON parse failure
    "invalid_json_response",
    "invalid_json_type",
    "empty_choices",
    "empty_completion",
    "unexpected_tool_calls",
    "unexpected_finish_reason",
    "malformed_response",
    "missing_output_field",
    "response_truncated",
    # Batch processing errors
    "batch_error",
    "batch_create_failed",
    "batch_failed",
    "batch_cancelled",
    "batch_expired",
    "batch_timeout",
    "batch_retrieve_failed",
    "file_upload_failed",
    "file_download_failed",
    "all_output_lines_malformed",
    "all_rows_failed",
    "result_not_found",
    "query_failed",
    "multi_query_failed",  # Non-retryable LLM error in multi-query (atomic failure)
    "context_length_exceeded",  # LLM context too long (not retryable — shorten prompt)
    "rate_limited",
    # Content extraction errors (Tier 3 boundary - external HTML/text parsing)
    "content_extraction_failed",
    "non_text_content_type",  # Response content-type is not text/* -- refused before extraction
    "unsupported_content_type",
    "body_too_large",  # Response body exceeds configured max_body_bytes limit
    # Retrieval errors (RAG retrieval transform)
    "retrieval_failed",
    "no_results",
    "no_regex_match",
    "regex_timeout",
    # Content filtering
    "blocked_content",
    "content_filtered",
    "content_safety_violation",
    "prompt_injection_detected",
    "guardrail_partial_coverage",  # Guardrail scanned only part of the input (fail-closed, oversized input)
    "unknown_category",  # Unknown category from external API (fail-closed)
    "non_string_field",  # Explicitly-configured field is non-string (security fail-closed)
    # Field type validation (Tier 3 - LLM output value type mismatch)
    "field_type_mismatch",
    # Field collision (output would overwrite input fields)
    "field_collision",
    # Field-name spelling rule (operator ruling 2026-09-25): a declaration names
    # a field by the header spelling of one the arriving row carries. Stable,
    # value-free codes: the reason carries config literals and their canonical
    # names only.
    "declared_field_is_header_spelling",  # a declared READ (schema field, required or column option)
    "target_is_header_spelling",  # a CREATED name (value_transform target, rename target, output field)
    # Contract violations (schema validation)
    "contract_violation",
    "multiple_contract_violations",
    # Numeric/computation errors
    "float_overflow",  # Arithmetic overflow producing inf (e.g., sum of large floats)
    "non_finite_usage",  # LLM API returned NaN/Infinity in usage metadata
    # Executor lifecycle
    "shutdown_requested",  # Worker stopped mid-retry due to executor shutdown
    # Cancel arrived after this row's claim had already run a plugin; not handed back, because resume would repeat that work
    "cancelled_after_partial_work",
    "unexpected_pool_error",  # Worker future raised unexpected exception — buffer slot recovered
    # Generic (for tests and edge cases)
    "test_error",
    "property_test_error",
    "simulated_failure",
    "deliberate_failure",
    "intentional_failure",
    # Batch processing
    "empty_batch",
    "all_non_finite",  # All values in batch were NaN/Inf — no real data to aggregate
    # Transport/network (batch processing)
    "transport_exception",  # HTTP transport error during batch retrieval
    # Replication errors
    "invalid_copies",  # Invalid copies value in batch_replicate transform
    # Azure Document Intelligence (async analyze long-running operation)
    "analysis_failed",  # Azure analyze operation reported status=failed
    "poll_timeout",  # async analyze operation did not reach a terminal status within budget
    "operation_location_missing",  # 202 response lacked the Operation-Location header
    "operation_location_untrusted",  # Operation-Location host != configured endpoint (security)
    # Amazon Textract asynchronous document analysis
    "bucket_region_mismatch",
    "bucket_region_unverified",
    "submit_failed",
    "poll_failed",
    "partial_success",
    "pagination_cycle",
    "pagination_limit_exceeded",
    "too_many_blocks",
    "result_too_large",
    # reference_join: the row key was absent from the reference table, or an
    # output path did not resolve against the entry that matched.
    "reference_miss",
    # file_inject (mode select): the row's key value names no files entry and
    # on_miss is fail.
    "file_inject_miss",
]


class RejectedAttempt(TypedDict):
    """A rejected generation linked to the semantic call that produced it."""

    call_id: str
    reason: str


@dataclass(frozen=True, slots=True, repr=False)
class RecordedReason:
    """The exact recorded text is the only stored fact about the verdict."""

    text: str

    @property
    def digest(self) -> str:
        return sha256(self.text.encode("utf-8")).hexdigest()

    @property
    def category(self) -> TransformErrorCategory:
        return self.reason["reason"]

    @property
    def reason(self) -> "TransformErrorReason":
        """Detached read-only view for consumers of a transform result."""
        from elspeth.contracts.recorded_error import ReasonView

        return cast(TransformErrorReason, ReasonView(self.text))


class TransformErrorReason(TypedDict):
    """Reason for transform processing error.

    Used when transforms return TransformResult.error().
    The reason field describes what category of error occurred.
    Additional fields provide context specific to the error type.

    Recorded in the audit trail (Tier 1 - full trust) for legal traceability.
    Every transform error must be attributable to its cause.

    Required field:
        reason: Error category from TransformErrorCategory literal type.
                Compile-time validated to prevent typos.

    Common context fields:
        error: Exception message or detailed error description
        field: Field name for field-related errors
        error_type: Sub-category (e.g., "http_error", "network_error")
        message: Human-readable error message (alternative to error)

    Multi-query/template context:
        query: Which query in multi-query failed
        template_hash: Template version for debugging
        template_errors: List of per-row template failures (batch processing)

    LLM response context:
        max_tokens: Configured max tokens limit
        completion_tokens: Actual tokens used in response
        prompt_tokens: Tokens used in prompt
        raw_response: Truncated raw LLM response content
        content_after_fence_strip: Content after markdown fence removal
        usage: Token usage stats from LLM response
        response: Full response object for debugging
        response_keys: Keys present in response dict
        body_preview: HTTP body preview for errors
        content_type: Raw Content-Type header value; None when the header was absent

    Type validation context:
        expected: Expected type or value
        actual: Actual type or value received
        actual_type: Actual Python type name for type checks

    Contract violation context:
        violation_type: Specific ContractViolation subclass name
        original_field: Original field name before normalization
        count: Number of violations (multiple_contract_violations only)
        violations: Per-violation reason entries (multiple_contract_violations only)

    RAG retrieval context:
        provider: Retrieval provider name (e.g., "azure_search")
        cause: Sub-cause within an error category (e.g., "null_value", "empty_query")
        pattern: Regex pattern string (for no_regex_match/regex_timeout errors)
        skipped_count: Number of candidate hits rejected before final output
        skipped_reasons: Structured reasons for candidate hits rejected before final output

    Rate limiting/timeout context:
        attempts: Total attempts made before an engine retry budget was exhausted
        elapsed_seconds: Time elapsed before timeout
        max_seconds: Maximum allowed time
        status_code: HTTP status code

    Content filtering context:
        matched_pattern: Regex pattern that matched
        match_context: Context around the match
        categories: Content safety violation categories

    Batch processing context:
        batch_id: Azure/OpenRouter batch job ID
        operation: Computation step that failed within a batch transform
        queries_completed: Number of queries completed before failure
        row_errors: List of per-row error entries
        row_errors_omitted: Number of additional per-row errors beyond the retained entries

    Example usage:
        # API error with exception details
        TransformResult.error({
            "reason": "api_error",
            "error": str(e),
            "error_type": "http_error",
        })

        # Field-related error
        TransformResult.error({
            "reason": "missing_field",
            "field": "customer_id",
        })

        # LLM response truncation
        TransformResult.error({
            "reason": "response_truncated",
            "error": "Response was truncated at 1000 tokens",
            "query": "sentiment",
            "max_tokens": 1000,
            "completion_tokens": 1000,
        })
    """

    # REQUIRED - error category (Literal-typed for compile-time validation)
    reason: TransformErrorCategory

    # Common context
    error: NotRequired[str]
    service: NotRequired[str]
    refusal_category: NotRequired[Literal["rate_limiter"]]
    wait_budget_seconds: NotRequired[float]
    request_sent: NotRequired[bool]
    field: NotRequired[str]
    error_type: NotRequired[str]
    refusal: NotRequired[Literal["link.not_allowed"]]
    message: NotRequired[str]
    code: NotRequired[str]
    configured_region: NotRequired[str]
    observed_region: NotRequired[str]
    bucket_region_verification: NotRequired[BucketRegionVerificationEvidence]
    flight_id: NotRequired[str]
    # A bucket_region_unverified outcome inherited from a concurrent row's
    # single-flight HeadBucket call: this row made no call of its own.
    cache_status: NotRequired[Literal["shared_failure"]]
    url: NotRequired[str]
    blob_ref: NotRequired[str]
    encoding: NotRequired[str]

    # Field collision context
    collisions: NotRequired[list[str]]  # Field names that would be overwritten
    collisions_omitted: NotRequired[int]  # Additional colliding fields beyond the diagnostic sample
    fields: NotRequired[list[str]]
    canonical_fields: NotRequired[list[str]]  # Canonical names of header-spelled declarations, aligned with `fields`

    # Multi-query/template context
    query: NotRequired[str]
    query_name: NotRequired[str]  # Named query identifier in multi-query
    query_index: NotRequired[int]  # Position of query in multi-query sequence
    failed_query_name: NotRequired[str]  # Name of query that caused atomic failure
    failed_query_index: NotRequired[int]  # Index of query that caused atomic failure
    discarded_successful_queries: NotRequired[int]  # Successful queries discarded (atomic failure)
    template_hash: NotRequired[str]
    template_file_path: NotRequired[str]  # Path to template file; absent = inline template
    template_errors: NotRequired[list[TemplateErrorEntry]]
    failed_queries: NotRequired[list[str | QueryFailureDetail]]  # Query names or detailed failures
    succeeded_count: NotRequired[int]  # Number of successful queries
    total_count: NotRequired[int]  # Total number of queries attempted

    # LLM response context
    available_fields: NotRequired[list[str]]  # Diagnostic labels for fields present in the JSON record or response
    available_fields_count: NotRequired[int]  # Total available fields before diagnostic sampling
    available_fields_omitted: NotRequired[int]  # Available field labels beyond the retained sample
    content_length: NotRequired[int]  # Length of LLM response content
    max_tokens: NotRequired[int]
    completion_tokens: NotRequired[int | None]
    prompt_tokens: NotRequired[int | None]
    finish_reason: NotRequired[str | None]  # LLM finish reason (e.g., "stop", "length")
    raw_response: NotRequired[str]  # LLM response text; absent = empty/unavailable
    content_after_fence_strip: NotRequired[str]
    usage: NotRequired[UsageStats | dict[str, int]]
    response: NotRequired[dict[str, Any]]
    response_keys: NotRequired[list[str] | None]
    body_preview: NotRequired[str]  # HTTP body preview; absent = empty/unavailable
    content_type: NotRequired[str | None]  # Raw Content-Type header; None = the server sent none
    body_size: NotRequired[int]  # Actual response body size in bytes (body_too_large errors)
    max_body_bytes: NotRequired[int]  # Configured limit in bytes (body_too_large errors)
    max_blob_bytes: NotRequired[int]  # Configured blob parser limit in bytes
    list_index: NotRequired[int]  # Position within a list-valued row column (image_inputs)
    max_images: NotRequired[int]  # Configured max_images_per_call limit (too_many_images)
    phase: NotRequired[str]  # Parser phase: skip_rows, header, data, etc.
    line_number: NotRequired[int]  # Source text line number for parser errors
    row_number: NotRequired[int]  # Data row number for parser errors
    row_count: NotRequired[int]  # Observed rows before rejecting expansion
    max_output_rows: NotRequired[int]  # Configured row-expansion limit
    skip_rows: NotRequired[int]  # Configured leading rows to skip
    rows_skipped: NotRequired[int]  # Actual rows skipped before exhaustion

    # Reference-table join context (reference_join)
    unresolved_fields: NotRequired[list[str]]  # Output fields the lookup could not produce
    lookup_index: NotRequired[int]  # Position of the failed independent reference lookup
    table: NotRequired[str]  # Authored table name, never reference contents or a row key value

    # PDF rasterization context
    detail: NotRequired[str]  # Renderer-supplied detail string (document or page refusal)
    max_pages: NotRequired[int]  # Configured page-count ceiling (too_many_rows from pdf_rasterize)
    page_count: NotRequired[int]  # Observed page count, when the renderer reported one
    refused_pages: NotRequired[list[dict[str, Any]]]  # Per-page {page_number, kind, detail} refusal entries

    # Type validation context
    expected: NotRequired[str]
    actual: NotRequired[str]
    actual_type: NotRequired[str]
    emitted_index: NotRequired[int]  # Which emitted row broke a declared output type (ADR-050)
    authorship: NotRequired[Literal["computed", "carried"]]  # Transform created the field / rewrote an input field (ADR-050)
    declared_by: NotRequired[Literal["operator", "plugin", "upstream"]]  # Who declared the violated type (ADR-050 D6)
    line_count: NotRequired[int]  # Observed lines before rejecting line-expanding input
    max_lines: NotRequired[int]  # Configured line-expansion limit
    estimated_output_bytes: NotRequired[int]  # Estimated serialized bytes a line expansion would emit
    max_output_bytes: NotRequired[int]  # Configured aggregate line-expansion output limit

    # Contract violation context
    violation_type: NotRequired[str]
    original_field: NotRequired[str]
    count: NotRequired[int]
    violations: NotRequired[list[dict[str, Any]]]

    # Rate limiting/timeout context
    rejected_attempts: NotRequired[list[RejectedAttempt]]
    attempts: NotRequired[int]  # Total attempts made before the engine retry budget was exhausted
    elapsed_seconds: NotRequired[float]
    max_seconds: NotRequired[float]
    elapsed_hours: NotRequired[float]  # Batch timeout (hours scale)
    max_wait_hours: NotRequired[float]  # Batch max wait time (hours)
    status_code: NotRequired[int]

    # RAG retrieval context
    provider: NotRequired[str]  # Retrieval provider name (e.g., "azure_search")
    cause: NotRequired[str]  # Sub-cause within error category (e.g., "null_value", "empty_query")
    pattern: NotRequired[str]  # Regex pattern string (for no_regex_match/regex_timeout errors)
    skipped_count: NotRequired[int]  # Candidate hits rejected before final output
    skipped_reasons: NotRequired[list[dict[str, Any]]]  # Structured reasons for rejected candidate hits

    # Content filtering context
    matched_pattern: NotRequired[str]
    match_context: NotRequired[str]
    match_position: NotRequired[int]  # Start offset of match in field value
    match_length: NotRequired[int]  # Length of matched substring
    field_length: NotRequired[int]  # Total length of scanned field value
    part_index: NotRequired[int]  # One-based request part containing the failure
    part_count: NotRequired[int]  # Total request parts for this field
    part_start: NotRequired[int]  # Inclusive character offset in the field
    part_end: NotRequired[int]  # Exclusive character offset in the field
    categories: NotRequired[list[str] | dict[str, dict[str, Any]]]  # List of names OR detailed severity/threshold map
    attacks: NotRequired[dict[str, bool]]  # Prompt shield attack flags (user_prompt_attack, document_attack)
    coverage_key: NotRequired[str]  # Guardrail coverage bucket that was partial (textCharacters | images)
    guarded_units: NotRequired[int]  # Guardrail coverage units actually scanned (guardrail_partial_coverage)
    total_units: NotRequired[int]  # Guardrail coverage units in the input (guardrail_partial_coverage)

    # Batch processing context
    batch_id: NotRequired[str]
    operation: NotRequired[str]
    batch_size: NotRequired[int]  # Total rows in batch
    group_by: NotRequired[str]  # Grouping field for grouped batch errors
    valid_count: NotRequired[int]  # Rows that passed validation within batch
    queries_completed: NotRequired[int]
    row_errors: NotRequired[list[RowErrorEntry]]
    row_errors_omitted: NotRequired[int]
    output_file_id: NotRequired[str]  # Batch output file reference
    malformed_count: NotRequired[int]  # Count of malformed batch lines
    errors: NotRequired[list[str | ErrorDetail]]  # Error messages or structured errors
    skipped_non_finite: NotRequired[int]  # Count of NaN/Inf values skipped
    skipped_non_finite_indices: NotRequired[list[int]]  # Retained row indices with non-finite values
    skipped_non_finite_indices_omitted: NotRequired[int]  # Additional indices beyond the diagnostic sample


@dataclass(frozen=True, slots=True)
class QuarantineSubstitution:
    path: str
    type: str
    repr: str


class QuarantineSubstitutionRecord(TypedDict):
    """One storage substitution at a JSON Pointer in the rejected source row."""

    path: str
    type: str
    repr: str


class SourceQuarantineReason(TypedDict):
    """Reason for source quarantine routing.

    Used when source validation fails and the row is routed to a quarantine sink
    via a DIVERT edge. The quarantine_error field distinguishes this variant from
    gate and transform reasons.

    Required field:
        quarantine_error: Description of the validation failure that caused quarantine
    """

    quarantine_error: str
    substitutions: NotRequired[list[QuarantineSubstitutionRecord]]


def source_quarantine_reason(error: str, substitutions: tuple[QuarantineSubstitution, ...]) -> SourceQuarantineReason:
    reason = SourceQuarantineReason(quarantine_error=error)
    if substitutions:
        reason["substitutions"] = [QuarantineSubstitutionRecord(path=item.path, type=item.type, repr=item.repr) for item in substitutions]
    return reason


class SinkDiversionReason(TypedDict):
    """Reason for sink diversion routing.

    Used when a sink's write() diverts a row to a failsink via a __failsink__
    DIVERT edge. The diversion_reason field distinguishes this variant from
    gate, transform, and quarantine reasons.

    Required field:
        diversion_reason: Description of why the external system rejected the row
    """

    diversion_reason: str


# Discriminated union - field presence distinguishes variants:
# - ConfigGateReason has "condition" and "result"
# - ConfigGateErrorReason has "condition", "error_type", and "error"
# - TransformErrorReason has "reason" (error category string)
# - SourceQuarantineReason has "quarantine_error"
# - SinkDiversionReason has "diversion_reason"
RoutingReason = ConfigGateReason | ConfigGateErrorReason | TransformErrorReason | SourceQuarantineReason | SinkDiversionReason


# =============================================================================
# Control Flow Exceptions
# =============================================================================


class MaxRetriesExceeded(Exception):
    """Raised when max retry attempts are exceeded.

    This is a control-flow exception used by RetryManager to signal that
    all retry attempts have been exhausted. FailureInfo uses this to
    construct structured error records for the audit trail.

    Attributes:
        attempts: Number of attempts made before giving up
        last_error: The exception from the final attempt
    """

    def __init__(self, attempts: int, last_error: BaseException) -> None:
        self.attempts = attempts
        self.last_error = last_error
        message = render_exception_for_audit(last_error)
        # Audit readers recognize the whole-message redaction sentinel.
        if message != _REDACTED_SECRET:
            message = f"Max retries ({attempts}) exceeded: {message}"
        super().__init__(message)


# TIER-2: Control-flow signal for interrupted runs (SIGINT/SIGTERM) — not a system corruption or framework bug.
class GracefulShutdownError(Exception):
    """Raised when a pipeline run is interrupted by a shutdown signal.

    This is a CONTROL-FLOW SIGNAL. It indicates the
    orchestrator stopped processing new rows due to SIGINT/SIGTERM but
    completed all in-flight work (aggregation flush, sink writes, checkpoints).

    The run is marked INTERRUPTED. Whether it is *resumable* depends on
    state this exception cannot see (source lifecycle, resume baseline —
    elspeth-1f5b83cd28), so the message suggests the ``elspeth resume``
    dry-run probe rather than promising ``--execute`` will succeed; the CLI
    handlers consult the shared gate and print the definitive guidance.
    """

    def __init__(
        self,
        rows_processed: int,
        run_id: str,
        *,
        rows_succeeded: int = 0,
        rows_failed: int = 0,
        rows_quarantined: int = 0,
        rows_sent_to_fallback: int = 0,
        rows_split_or_combined: bool = False,
        rows_routed_success: int = 0,
        rows_routed_failure: int = 0,
        routed_destinations: dict[str, int] | None = None,
    ) -> None:
        self.rows_processed = rows_processed
        self.run_id = run_id
        self.rows_succeeded = rows_succeeded
        self.rows_failed = rows_failed
        self.rows_quarantined = rows_quarantined
        self.rows_sent_to_fallback = rows_sent_to_fallback
        self.rows_split_or_combined = rows_split_or_combined
        self.rows_routed_success = rows_routed_success
        self.rows_routed_failure = rows_routed_failure
        self.routed_destinations: Mapping[str, int] = deep_freeze(dict(routed_destinations) if routed_destinations is not None else {})
        super().__init__(
            f"Pipeline interrupted after {rows_processed} rows (run_id={run_id}). Check resumability with: elspeth resume {run_id}"
        )


# TIER-2: Cooperative stop during a continued run's model check.
class ModelCheckStopped(GracefulShutdownError):
    def __init__(self, rows_processed: int, run_id: str, *, refusal: ModelRefusal | None = None) -> None:
        super().__init__(rows_processed, run_id)
        self.refusal = refusal

    def __str__(self) -> str:
        if self.refusal == "key_refused":
            return "The model service refused the key during the start-up check. The run was stopped."
        if self.refusal == "no_credit":
            return "The model service reported no credit during the start-up check. The run was stopped."
        return "The model service did not answer the start-up check before the run was stopped."


# TIER-2: Control-flow signal for a stop (SIGINT/SIGTERM or a cancel) in the wait for a held lock at a start or takeover — not an audit fault.
class RunStartStoppedError(GracefulShutdownError):
    """A stop ended the start or the takeover of a run while it waited for a held lock. No row was read."""

    _STAGES: ClassVar[Mapping[str, str]] = {
        "start": "Stopped before the run started; nothing was written",
        "activation": "Stopped while the run was starting, before its first row",
        "takeover": "Stopped before the run was taken over; nothing was changed",
    }

    def __init__(self, run_id: str, *, stage: Literal["start", "activation", "takeover"]) -> None:
        super().__init__(0, run_id)
        self.stage = stage
        self.args = (f"{self._STAGES[stage]} (run_id={run_id}).",)


@tier_1_error(
    reason="ADR-008: audit trail corruption — permanent OPEN state",
    caller_module=__name__,
)
class AuditIntegrityError(Exception):
    """Raised when audit database operations fail unexpectedly.

    This indicates catastrophic failure: database corruption, transaction
    failure, or bug in Landscape recording code. Per Tier 1 trust model,
    ELSPETH cannot continue with compromised audit integrity.

    Examples of conditions that trigger this:
    - Run record not found after INSERT/UPDATE
    - NodeState not found after completion update
    - Batch record not found after update
    - State marked terminal but still shows OPEN status

    Recovery: These errors are NOT recoverable. The pipeline must stop
    and the database must be investigated for corruption or tampering.

    ``damaged_session_state`` is set only where the damaged value belongs to
    one Composer session: its stored composition, or the interpretation
    events and drafts that the web reads with the same parsers. A server that
    holds many sessions can then refuse that session alone. Leave it unset
    when the damage could belong to anything else.
    """

    def __init__(
        self,
        *args: object,
        failed_turn: FailedTurnMetadata | None = None,
        damaged_session_state: bool = False,
    ) -> None:
        super().__init__(*args)
        self.failed_turn = failed_turn
        self.damaged_session_state = damaged_session_state


def carries_audit_integrity_failure(error: BaseException) -> bool:
    """Detect an audit fault directly or among group members without splitting the original failure."""
    return isinstance(error, AuditIntegrityError) or (
        isinstance(error, BaseExceptionGroup) and error.subgroup(AuditIntegrityError) is not None
    )


def is_confined_to_session_state(error: BaseException) -> bool:
    """Report whether every audit fault in ``error`` is damage to one session's stored data."""
    if isinstance(error, AuditIntegrityError):
        return error.damaged_session_state
    if not isinstance(error, BaseExceptionGroup):
        return False
    faults = [member for member in error.exceptions if carries_audit_integrity_failure(member)]
    return bool(faults) and all(is_confined_to_session_state(member) for member in faults)


# TIER-2: Authoring-state lowering defect — the state is malformed, no audit mutation has begun, and the author can repair and retry.
class PipelineLoweringError(ValueError):
    """Raised when a composition state cannot be lowered to runtime pipeline YAML.

    This names one half of a family split at the lowering layer:

    - **Authoring-state defects** (this class): the state itself is malformed —
      a gate without a condition, a coalesce without a policy, a transform whose
      ``on_error`` was never defaulted at the mutation boundary. The
      ``validate_pipeline`` seam converts these into red validation verdicts so the
      author (human or LLM) gets a repairable signal instead of a 500.
    - **Code invariants** (``RuntimeError``, ``AuditIntegrityError``, and friends):
      the lowering code or its inputs violate an invariant ELSPETH owns — node-type
      lowering drift, a non-dict YAML document, a hand-constructed contract type.
      These must keep escaping as 500s; converting them would misroute a bug into
      the author-repairable channel.

    Subclassing ``ValueError`` keeps existing ``except ValueError`` handlers on the
    non-validation lowering paths (export, MCP, shareable reviews) behaving as
    before, while letting the validation seam catch exactly this type.
    """


# TIER-2: Multi-worker lease coordination signal — the worker's lease was reaped
# by a peer (lease expired AND peer-reaper succeeded), so this worker no longer
# owns the row. The audit trail is intact (the peer-recovered row is a new
# attempt under a new ``work_item_id``); the original holder must abandon its
# in-flight work WITHOUT a follow-up ``mark_failed`` (CAS would fail, cascading
# into a Tier-1 ``AuditIntegrityError``). The drain loop catches this
# specifically and skips both the result emission and the failure write.
# Distinct from ``AuditIntegrityError`` because it represents legitimate
# coordination under multi-worker N>1 (alive-but-slow worker reaped by peer),
# not framework corruption. See archived issue elspeth-ddde8144b6.
# TIER-2: Legitimate multi-worker coordination — a peer reaped/reassigned the lease; the drain loop manages it cleanly, not audit corruption.
class SchedulerLeaseLostError(Exception):
    """Raised when a heartbeat or transition discovers the lease was reaped.

    The lease was either expired (peer reaper claimed the row under a bumped
    ``attempt`` and new ``work_item_id``) or transferred (peer worker captured
    the row directly). Either way, this worker no longer owns the row and must
    abandon its in-flight processing cleanly.

    Attributes:
        work_item_id: The original work_item_id this worker held the lease on.
        lease_owner: The lease_owner identity this worker claimed under.
        run_id: The run_id the lease belonged to.
    """

    def __init__(self, *, work_item_id: str, lease_owner: str, run_id: str) -> None:
        self.work_item_id = work_item_id
        self.lease_owner = lease_owner
        self.run_id = run_id
        super().__init__(
            f"Scheduler lease lost for work_item_id={work_item_id!r} under "
            f"lease_owner={lease_owner!r} on run_id={run_id!r}: the row has been "
            "reaped or reassigned by a peer worker. This worker must abandon "
            "its in-flight processing without a follow-up scheduler write."
        )


# The run's leader seat moved to a new epoch (takeover CAS, ADR-030 §B.4), so
# this worker's fenced transaction was refused by the verify-and-extend CAS and
# rolled back with ZERO durable mutation. The audit trail is intact (the refusal
# itself is best-effort attributed via a fence_refusal coordination event); the
# deposed worker must abandon cleanly, the same discipline as
# SchedulerLeaseLostError at the item level. Not corruption: the
# immutability/uniqueness backstops beneath the fence remain Tier-1.
# TIER-2: Legitimate multi-worker coordination — a peer took over the leader seat; the fenced write rolled back cleanly with zero mutation, not audit corruption.
class RunLeadershipLostError(Exception):
    """Raised when the leader verify-and-extend epoch fence CAS misses (ADR-030 §C.4).

    The first statement of every leader-fenced transaction is a conditional
    UPDATE on ``run_coordination`` matching ``(run_id, leader_worker_id,
    leader_epoch)``. Rowcount 0 means the seat was taken over (epoch bumped)
    or released: the entire transaction rolls back before any payload write,
    and this worker — a deposed leader — must abandon its run-scoped work
    without further audit writes.

    Attributes:
        run_id: The run whose seat fence refused this worker.
        worker_id: The identity this worker held the (stale) token under.
        leader_epoch: The stale epoch the refused token carried.
        verb: The fenced verb that was refused (forensic attribution; also
            recorded in the best-effort ``fence_refusal`` coordination event).
    """

    def __init__(self, *, run_id: str, worker_id: str, leader_epoch: int, verb: str) -> None:
        self.run_id = run_id
        self.worker_id = worker_id
        self.leader_epoch = leader_epoch
        self.verb = verb
        super().__init__(
            f"Run leadership lost for run_id={run_id!r}: worker_id={worker_id!r} "
            f"holds stale leader_epoch={leader_epoch} (refused at verb {verb!r}). "
            "The seat was taken over or released; this worker must abandon its "
            "run-scoped work without further audit writes."
        )


# This worker's run_workers row is no longer 'active' (departed, or evicted by
# the leader's housekeeping sweep / a takeover), so its membership-fenced
# transaction was refused by the membership verify-UPDATE and rolled back with
# ZERO durable mutation (ADR-030 D4, second fence). The refusal is best-effort
# attributed via a fence_refusal coordination event; the worker abandons
# cleanly under the single-use identity doctrine. Sibling of
# RunLeadershipLostError: same discipline, one fence down.
# TIER-2: Legitimate multi-worker coordination — this worker's membership ended; the fenced write rolled back cleanly with zero mutation, not audit corruption.
class RunMembershipLostError(Exception):
    """Raised when the membership fence verify-UPDATE misses (ADR-030 D4).

    The first statement of every membership-fenced transaction is a
    conditional UPDATE on ``run_workers`` matching ``(run_id, worker_id,
    status='active')``. When no active row matches, an existing registration
    means this worker departed or was evicted. The entire transaction rolls
    back before any payload write, and the worker must abandon this identity.
    A missing registration raises ``AuditIntegrityError`` instead.

    Attributes:
        run_id: The run whose membership fence refused this worker.
        worker_id: The identity whose ``run_workers`` row is no longer active.
        verb: The fenced verb that was refused (forensic attribution; also
            recorded in the best-effort ``fence_refusal`` coordination event).
    """

    def __init__(self, *, run_id: str, worker_id: str, verb: str) -> None:
        self.run_id = run_id
        self.worker_id = worker_id
        self.verb = verb
        super().__init__(
            f"Run membership lost for run_id={run_id!r}: worker_id={worker_id!r} "
            f"is no longer an active member (refused at verb {verb!r}). "
            "The worker departed or was evicted; abandon work under this identity."
        )


# This worker's run_workers registry row left 'active' (evicted by the leader's
# housekeeping sweep, or departed at finalize). Single-use identity doctrine
# (ADR-030): the row never returns to 'active'; the drain loop abandons
# in-flight work cleanly at the next boundary, exactly the
# SchedulerLeaseLostError discipline.
# TIER-2: Legitimate multi-worker coordination — registry eviction/departure is a clean abandon signal handled by the drain loop, not audit corruption.
class RunWorkerEvictedError(Exception):
    """Raised when a worker observes membership loss or leader-seat deposition.

    Latched from the heartbeat CAS miss (slice-4 thread); raised by the claim
    re-probes (``claim_ready_row`` and ``claim_pending_sink``) when a claim
    statement matches zero rows and the worker is no longer an active member;
    raised by the claimed-child enqueue's membership precheck, which runs
    before its insert; and raised by the follower when a
    membership-fenced verb's :class:`RunMembershipLostError` reaches it while
    the run is still running. The membership fence that opens every
    membership-fenced transaction refuses with :class:`RunMembershipLostError`
    instead (ADR-030 D4). The worker abandons in-flight processing without
    emitting; a returning process mints a fresh worker identity and re-admits.

    Attributes:
        worker_id: The evicted/departed worker identity.
        run_id: The run the registration belonged to.
        reason: Which coordination loss was observed, when the raiser carried
            that observation forward (the heartbeat latch distinguishes "the
            membership fence refused the beat" from "the seat was taken by
            another leader"); ``None`` when it did not, in which case the
            message is unchanged. The follower's conversion passes the verb the
            membership fence refused. The three claim re-probes and the enqueue
            precheck pass ``None``, for two different reasons: two of them (one
            claim re-probe and the enqueue precheck) probe a boolean
            ``active_worker_fence_clause`` EXISTS and hold no status to report,
            while the other two read ``run_workers.status`` to branch on and do
            not carry the observed value forward. ``None`` therefore
            asserts only that no observation was supplied — never that none
            was available.
    """

    def __init__(self, *, worker_id: str, run_id: str, reason: str | None = None) -> None:
        self.worker_id = worker_id
        self.run_id = run_id
        self.reason: str | None = reason
        # Appended only when the raiser supplied an observed loss, so a caller
        # that passes none still produces the original message verbatim.
        detail = f" Observed: {reason}." if reason is not None else ""
        summary = (
            f"Worker {worker_id!r} is no longer an active member of run {run_id!r} (evicted or departed)."
            if reason is None
            else f"Worker {worker_id!r} lost coordination for run {run_id!r}."
        )
        super().__init__(
            f"{summary} Worker identities are single-use; abandon "
            f"in-flight work and re-admit under a fresh identity if appropriate.{detail}"
        )


# TIER-2: The database did not answer one heartbeat; it says nothing about the audit trail or this worker's authority.
class HeartbeatUnansweredError(Exception):
    """The Landscape database did not answer a heartbeat, for a reason that a later one can outlive.

    Raised by ``worker_heartbeat`` for a lock wait, a time limit, a lost
    connection or a session that the server refused to open. Whether the beat
    was saved is not known. Liveness is then unknown too: this is never
    evidence of eviction, and a store that is broken is never reported so.

    Attributes:
        reason: The wait, from the payload ledger's closed set of names.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"The Landscape database did not answer a heartbeat ({reason}).")


# Joining this run is not currently admissible (run terminal, config-hash
# mismatch, no live leader, or a failed filesystem preflight). The audit DB is
# intact; same register as NonResumableRunError on the resume path.
# TIER-2: Operator-interpretable refuse signal — join admission precondition failed, carried as run_id + reason; the audit DB is intact, not corruption.
class JoinRefusedError(Exception):
    """Raised when ``elspeth join`` admission is refused (ADR-030 §B.1).

    Carries ``run_id`` and a human-readable ``reason`` so CLI/API callers can
    surface a precise refusal (e.g. "run is terminal", "FAILED — use
    ``elspeth resume``", "no live leader", config-hash mismatch, or an
    actionable filesystem-writability failure) without parsing text.
    """

    def __init__(self, run_id: str, reason: str, *, departure_failure: str | None = None) -> None:
        self.run_id = run_id
        self.reason = reason
        self.departure_failure = departure_failure
        super().__init__(f"Cannot join run {run_id!r}: {reason}")


# TIER-2: Retryable join refusal while the leader is registering the run graph.
class JoinNotReadyError(JoinRefusedError):
    """Raised when a follower must retry after graph registration completes."""


# ADR-030 §B.1 step 5: leader seat expired while a follower was draining.
# The follower departed cleanly but the run is NOT complete — the operator
# must use `elspeth resume` to continue.  Distinct from RunWorkerEvictedError
# (our row left 'active') and JoinRefusedError (admission-time refusal).
# Seat death during drain is operator-actionable; the run is intact but leaderless.
# TIER-2: Mid-drain follower abandon signal; the operator must resume the run.
class FollowerSeatDeadError(Exception):
    """Raised when the leader seat expires while the follower is draining.

    The follower has already departed cleanly (``depart_worker`` called).
    The run is NOT complete — the operator must take it over with
    ``elspeth resume`` when the shared resume gates admit it, or finalize it
    with ``elspeth abandon`` when they refuse (design §B.1 step 5, §C.3;
    elspeth-5dd23f4df9). The CLI consults the gates and prints whichever verb
    can succeed.

    Attributes:
        worker_id: The follower's worker identity.
        run_id: The run the follower was attached to.
    """

    def __init__(self, *, worker_id: str, run_id: str) -> None:
        self.worker_id = worker_id
        self.run_id = run_id
        super().__init__(
            f"Follower {worker_id!r} detected no live leader for run {run_id!r}. "
            "The follower has departed cleanly. "
            f"Take over the run with `elspeth resume {run_id}` if it is resumable, "
            f"or finalize it with `elspeth abandon {run_id}`."
        )


# elspeth-5dd23f4df9: `elspeth abandon` preflight refusal — the run is absent,
# already terminal, or led by a LIVE seat. Operator-interpretable, zero
# mutation; the takeover CAS stays the arbiter for the preflight/write race.
# TIER-2: Operator-interpretable refuse signal, not audit corruption — abandon refuses rather than seizing a live or terminal run.
class AbandonRefusedError(Exception):
    """Raised when ``elspeth abandon`` cannot act on the named run.

    The advisory preflight (``engine/orchestrator/abandon.py``) refuses before
    any mutation when the run does not exist, is already terminal, or is led
    by a LIVE seat — only a dead (expired or vacant) leader seat may be taken
    over. The takeover CAS remains the arbiter for the race between the
    preflight and the seat write; a CAS loss surfaces as
    :class:`~elspeth.core.checkpoint.recovery.NonResumableRunError`.
    """

    def __init__(self, run_id: str, reason: str, *, cause: "ResumeRefusalCause") -> None:
        self.run_id = run_id
        self.reason = reason
        self.cause = cause
        super().__init__(f"Cannot abandon run {run_id!r}: {reason}")


# ADR-030 §B.4 distinguishes write contention from a clean seat-CAS loss.
# Registration records identify candidates for local operator investigation,
# not confirmed lock holders. Generic error surfaces omit those records.
# TIER-2: Operator-actionable environmental refusal — a held WAL write lock surfaced with pid forensics for remediation; the audit DB is intact, not corruption.
class WriteLockHeldError(Exception):
    """Raised when a coordination write times out on the audit DB write lock.

    Distinct from ``NonResumableRunError`` (clean seat-CAS loss to a live
    leader): a busy timeout means some process — live or frozen — holds the
    WAL write lock. Carries the run's registered workers (pid/hostname/role
    forensics from ``run_workers``) as structured data for trusted operator
    surfaces. The local CLI explicitly renders these candidates; the default
    string remains safe for generic API and logging paths.

    Attributes:
        run_id: The run whose coordination write was refused.
        workers: Registered ``run_workers`` rows for the run at refusal time
            (read on a plain read connection; WAL readers don't block on the
            writer). Empty means no rows were available or the registry could
            not be read. Records may be stale and may omit the actual holder.
    """

    def __init__(self, *, run_id: str, workers: tuple["RegisteredWorker", ...]) -> None:
        self.run_id = run_id
        self.workers = workers
        worker_count = len(workers)
        worker_label = "registered worker" if worker_count == 1 else "registered workers"
        super().__init__(
            f"The audit database write lock prevented a coordination write for run {run_id!r}. "
            f"Registered workers: {worker_count} {worker_label}. "
            "Inspect the database writer and verify its process identity before stopping it; "
            "retry after the lock is released."
        )


# TIER-2: Config-elected enforcement failure (union collision policy = fail). Not a system corruption; pipeline author chose fail-fast on merge conflicts.
class CoalesceCollisionError(Exception):
    """Raised when union_collision_policy=fail and a field collision occurs.

    This is NOT an engine bug or audit-integrity failure — it's a config-elected
    enforcement. The pipeline author chose to fail-fast on union merge collisions
    rather than allow last_wins/first_wins resolution. The CoalesceMetadata is
    captured BEFORE raising so the orchestrator's failure path can persist
    value-independent collision provenance to the audit trail without
    storing the raw colliding branch values.

    Attributes:
        metadata: CoalesceMetadata with union_field_origins and
                  union_field_collisions populated without value-derived material.
    """

    def __init__(self, message: str, *, metadata: "CoalesceMetadata") -> None:
        super().__init__(message)
        self.metadata = metadata


@tier_1_error(
    reason="ADR-008: orchestration invariant broken — executor bug",
    caller_module=__name__,
)
class OrchestrationInvariantError(Exception):
    """Raised when orchestration invariants are violated.

    This indicates a bug in the engine: node_id not set before execution,
    routing to non-existent edges, etc. These are programming errors
    that must crash immediately.

    Examples of conditions that trigger this:
    - Transform/Gate/Sink executed without node_id assigned
    - Edge resolution fails due to missing node_id
    - Last transform in pipeline has no node_id

    Recovery: These errors indicate bugs in orchestration code that must
    be fixed. They should never occur in correct operation.
    """

    pass


BatchQuarantineContradictionKind = Literal["quarantine_metadata_invalid", "every_input_quarantined_with_emission"]


class BatchQuarantineContradictionAudit(TypedDict):
    """Value-free audit payload of ``BatchQuarantineContradictionError``."""

    exception_type: str
    failure_kind: BatchQuarantineContradictionKind
    plugin: str
    node_id: str
    run_id: str
    buffered_token_count: int
    emitted_row_count: int


@tier_1_error(
    reason="ADR-009: a batch plugin's in-batch quarantine record contradicts itself or its emission — plugin bug at the flush cross-check",
    caller_module=__name__,
)
class BatchQuarantineContradictionError(AuditEvidenceBase, OrchestrationInvariantError):
    """A batch transform's ``quarantined_indices`` cannot be honoured.

    Raised by the aggregation flush cross-check in two cases. Either the
    metadata is malformed (not a dict or list, a non-int index, or an index out
    of range), or a TRANSFORM-mode emission is non-empty while every buffered
    input is claimed quarantined. The pass-through intersection is computed
    over the validated set, so the check runs before the declaration dispatch
    and pre-empts any declaration violation in the same output.

    Like the batch-flush declaration violations, it is audit evidence. The
    processor records every buffered token FAILURE / UNROUTED with
    ``to_audit_dict`` and then raises it. The message may quote the plugin's
    metadata, so it is exception text only. ``to_audit_dict`` carries the
    kind, the identities and the counts, never the message.
    """

    def __init__(
        self,
        message: str,
        *,
        failure_kind: BatchQuarantineContradictionKind,
        plugin: str,
        node_id: str,
        run_id: str,
        buffered_token_count: int,
        emitted_row_count: int,
    ) -> None:
        super().__init__(message)
        self.failure_kind: BatchQuarantineContradictionKind = failure_kind
        self.plugin = plugin
        self.node_id = node_id
        self.run_id = run_id
        self.buffered_token_count = buffered_token_count
        self.emitted_row_count = emitted_row_count

    def to_audit_dict(self) -> BatchQuarantineContradictionAudit:
        return {
            "exception_type": type(self).__name__,
            "failure_kind": self.failure_kind,
            "plugin": self.plugin,
            "node_id": self.node_id,
            "run_id": self.run_id,
            "buffered_token_count": self.buffered_token_count,
            "emitted_row_count": self.emitted_row_count,
        }


BatchPassthroughShapeKind = Literal["single_row_result", "row_count_mismatch", "quarantined_indices_declared"]


class BatchPassthroughShapeAudit(TypedDict):
    """Value-free audit payload of ``BatchPassthroughShapeError``."""

    exception_type: str
    failure_kind: BatchPassthroughShapeKind
    plugin: str
    node_id: str
    run_id: str
    buffered_token_count: int
    emitted_row_count: int


@tier_1_error(
    reason="ADR-009: a passthrough aggregation's flush is not one row per buffered row — plugin bug at the flush cross-check",
    caller_module=__name__,
)
class BatchPassthroughShapeError(AuditEvidenceBase, OrchestrationInvariantError):
    """A passthrough aggregation's successful flush is not one row per buffered row.

    ``output_mode: passthrough`` continues each buffered token with its own
    output row, so the flush must be ``success_multi`` with exactly one row per
    buffered row (or none) and must not quarantine an input. Only a plugin that
    declares ``flush_emits_one_row_per_buffered_row`` is admitted to that mode
    at build, so reaching this is that plugin breaking its own declaration.

    Raised by the aggregation flush cross-check before the declaration
    dispatch. It is audit evidence: the processor records every buffered token
    FAILURE / UNROUTED with ``to_audit_dict`` and then raises it, so no token
    of the batch is left without a terminal outcome. ``to_audit_dict`` carries
    the kind, the identities and the counts, never the message.
    """

    def __init__(
        self,
        message: str,
        *,
        failure_kind: BatchPassthroughShapeKind,
        plugin: str,
        node_id: str,
        run_id: str,
        buffered_token_count: int,
        emitted_row_count: int,
    ) -> None:
        super().__init__(message)
        self.failure_kind: BatchPassthroughShapeKind = failure_kind
        self.plugin = plugin
        self.node_id = node_id
        self.run_id = run_id
        self.buffered_token_count = buffered_token_count
        self.emitted_row_count = emitted_row_count

    def to_audit_dict(self) -> BatchPassthroughShapeAudit:
        return {
            "exception_type": type(self).__name__,
            "failure_kind": self.failure_kind,
            "plugin": self.plugin,
            "node_id": self.node_id,
            "run_id": self.run_id,
            "buffered_token_count": self.buffered_token_count,
            "emitted_row_count": self.emitted_row_count,
        }


# TIER-2: Operator-interpretable refuse signal — audit DB is intact and truthful (records that no rows were committed); not a corruption or framework bug. Inherits OrchestrationInvariantError so the broad catch still matches, but the semantic tier is Tier-2 (clean refuse with run_id), not Tier-1 (invariant violation).
class EmptyResumeStateError(OrchestrationInvariantError):
    """Raised when resume is attempted for a run with no recorded work.

    ``ResumeState.source_names_by_source`` (one entry per ``run_sources``
    record) is non-empty by invariant. The construction-time guard in
    ``ResumeState.__post_init__`` is the chokepoint that pins the
    invariant; this exception is the upstream refuse path so callers
    can distinguish "nothing to resume" from "audit corruption
    invariant violation" without parsing exception messages.

    Empty-state resume is not an invariant violation in the usual
    Tier-1 sense — the audit DB is intact, it just records that no
    rows were committed and no ``run_sources`` records were written
    before the prior run failed (an ``on_start`` failure, a
    source-level abort before the first ingest, or an infrastructure
    crash before the first row was persisted). The audit trail is
    truthful: the run did no work. The correct operator-facing
    outcome is "start a fresh run", not a crash dump.

    Inherits from :class:`OrchestrationInvariantError` deliberately so
    every existing ``except OrchestrationInvariantError`` block
    continues to catch this case — the type contract is preserved.
    Code paths that want the *interpretable* outcome (clean exit with
    operator message rather than a Tier-1 fatal traceback) must catch
    ``EmptyResumeStateError`` explicitly *before* the broader
    ``OrchestrationInvariantError`` / ``TIER_1_ERRORS`` handler.

    Carries ``run_id`` so the upstream caller (CLI, orchestrator
    supervisor) has the identifier for its operator-facing message
    without having to reconstruct it from the exception text.
    """

    def __init__(self, run_id: str, message: str | None = None) -> None:
        self.run_id = run_id
        super().__init__(
            message
            or (
                f"Resume requested for run {run_id!r}, but no rows were "
                "committed and no run_sources records were written. The "
                "run failed before any work was persisted to the audit "
                "trail. Start a fresh run."
            )
        )


# Operator-interpretable refuse signal — persisted rows can be replayed, but the
# audit trail proves at least one source was interrupted before it reached a
# source-complete lifecycle_state (loaded/exhausted). The current resume
# architecture replays persisted row payloads through NullSource; it cannot prove
# that unread source rows do not exist. Refuse rather than fabricating completion.
# TIER-2: Operator-interpretable refuse signal, not audit corruption — resume can't prove source exhaustion, so it refuses.
class IncompleteSourceResumeError(Exception):
    """Raised when resume would falsely complete an interrupted source.

    Carries the affected source names so CLI/API callers can surface a
    precise "not resumable" outcome without treating the audit trail as
    corrupt. This is distinct from :class:`EmptyResumeStateError`: here the
    run did commit rows and source metadata, but the source lifecycle proves
    source exhaustion was not recorded.
    """

    def __init__(self, run_id: str, source_states: Mapping[str, str]) -> None:
        if not source_states:
            raise ValueError("IncompleteSourceResumeError requires at least one source state")
        self.run_id = run_id
        self.source_states = dict(source_states)
        source_summary = ", ".join(f"{source}={state}" for source, state in sorted(source_states.items()))
        super().__init__(
            f"Cannot resume run {run_id!r} to completion: source lifecycle is incomplete "
            f"({source_summary}). Current resume replays only persisted row payloads; "
            "unread source rows may exist. Start a fresh run."
        )


class DeclaredRequiredInputFieldsPayload(TypedDict):
    """Audit payload for ADR-013 declared-input-field mismatches."""

    declared: Required[list[str]]
    effective_input_fields: Required[list[str]]
    missing: Required[list[str]]


@tier_1_error(
    reason="ADR-013: undeclared transform input dependency corrupts attribution",
    caller_module=__name__,
)
class DeclaredRequiredInputFieldsViolation(DeclarationContractViolation):
    """Raised when a transform runs on input missing its declared fields.

    ``declared_input_fields`` is trusted as the transform's precondition
    surface. If runtime input does not satisfy that declaration, any later
    plugin crash or emitted output would be attributed on false premises.
    """

    payload_schema: ClassVar[type] = DeclaredRequiredInputFieldsPayload


class DeclaredOutputFieldRowViolationPayload(TypedDict):
    """Per-emitted-row evidence for ADR-011 declared-output-fields mismatches."""

    emitted_index: Required[int]
    runtime_observed: Required[list[str]]
    runtime_observed_count: NotRequired[int]
    runtime_observed_truncated: NotRequired[bool]
    missing: Required[list[str]]


class DeclaredOutputFieldsPayload(TypedDict):
    """Audit payload for ADR-011 declared-output-fields mismatches."""

    declared: Required[list[str]]
    violation_count: Required[int]
    violations_truncated: Required[bool]
    violations: Required[list[DeclaredOutputFieldRowViolationPayload]]


@tier_1_error(
    reason="ADR-011: declared output-field lie corrupts downstream lineage",
    caller_module=__name__,
)
class DeclaredOutputFieldsViolation(DeclarationContractViolation):
    """Raised when a transform emits rows missing declared output fields.

    ``declared_output_fields`` is trusted by DAG/schema propagation. If a
    transform advertises output fields the emitted rows do not actually carry,
    downstream lineage and required-field reasoning become silently wrong.
    This is audit-integrity corruption, not a row-level data error, so the
    violation is Tier 1 and must never be absorbed by ``on_error`` routing.
    """

    payload_schema: ClassVar[type] = DeclaredOutputFieldsPayload


class UndeclaredOutputFieldRowViolationPayload(TypedDict):
    """Per-emitted-row evidence for ADR-050 undeclared created fields."""

    emitted_index: Required[int]
    undeclared: Required[list[str]]


class UndeclaredOutputFieldsPayload(TypedDict):
    """Audit payload for ADR-050 output-declaration completeness failures."""

    stamped: Required[list[str]]
    carried: Required[list[str]]
    violation_count: Required[int]
    violations_truncated: Required[bool]
    violations: Required[list[UndeclaredOutputFieldRowViolationPayload]]


@tier_1_error(
    reason="ADR-050: a created field without a declared contract makes the node's recorded output contract a per-row measurement",
    caller_module=__name__,
)
class UndeclaredOutputFieldsViolation(DeclarationContractViolation):
    """Raised when a transform emits a created field it never declared.

    The reverse of ADR-011: ADR-011 checks that every declared field is
    emitted; this checks that every emitted field the transform CREATED —
    a key absent from its input row and not carried from an input field —
    carries a ``source="declared"`` contract, i.e. went through the
    declaration stamp (ADR-050). A created field that bypassed the stamp is
    typed from this row's value, so the node's recorded output contract
    would become a per-row measurement and two rows could conflict at the
    node-contract merge. That is owned-code drift (a plugin not declaring
    what it creates), not a row fault, so it is Tier 1 and ends the run
    after the token's terminal is recorded.
    """

    payload_schema: ClassVar[type] = UndeclaredOutputFieldsPayload


class SourceGuaranteedFieldsPayload(TypedDict):
    """Audit payload for ADR-016 source guaranteed-field mismatches."""

    declared: Required[list[str]]
    runtime_observed: Required[list[str]]
    missing: Required[list[str]]


@tier_1_error(
    reason="ADR-016: source guaranteed-field lie corrupts downstream propagation and audit lineage",
    caller_module=__name__,
)
class SourceGuaranteedFieldsViolation(DeclarationContractViolation):
    """Raised when a source emits a row missing a guaranteed field.

    Source guaranteed fields feed the framework's producer-side propagation
    logic. If a source advertises a stable field that the emitted row does not
    actually carry at runtime, downstream reasoning is built on fabricated
    provenance.
    """

    payload_schema: ClassVar[type] = SourceGuaranteedFieldsPayload


class SinkRequiredFieldsPayload(TypedDict):
    """Audit payload for ADR-017 sink required-field mismatches."""

    declared: Required[list[str]]
    runtime_observed: Required[list[str]]
    runtime_observed_count: NotRequired[int]
    runtime_observed_truncated: NotRequired[bool]
    runtime_observed_omitted_count: NotRequired[int]
    runtime_observed_omitted_hashes: NotRequired[list[str]]
    runtime_observed_omitted_hashes_truncated: NotRequired[bool]
    missing: Required[list[str]]


@tier_1_error(
    reason="ADR-017: sink required-field contract failure corrupts sink-intent attribution",
    caller_module=__name__,
)
class SinkRequiredFieldsViolation(DeclarationContractViolation):
    """Raised when a row reaches a sink missing declared required fields.

    This is the framework-owned Layer 1 sink boundary contract. It fires
    before schema validation and before sink I/O so attribution stays on the
    sink's declared intent surface rather than collapsing into a generic
    validation or transactional failure.

    It ends the run only for a field that the build proved present. Otherwise
    the sink refuses that row alone, and the violation is part of its reason.
    """

    payload_schema: ClassVar[type] = SinkRequiredFieldsPayload


class SchemaConfigFieldMetadataMismatch(TypedDict):
    """Per-field metadata drift evidence for ADR-014 schema-mode mismatches."""

    field: Required[str]
    expected_type: Required[str]
    observed_type: Required[str]
    expected_required: Required[bool]
    observed_required: Required[bool]
    expected_nullable: Required[bool]
    observed_nullable: Required[bool]
    observed_present: Required[bool]


class SchemaConfigModePayload(TypedDict):
    """Audit payload for ADR-014 schema-mode/runtime-semantic mismatches."""

    emitted_index: Required[int]
    declared_mode: Required[str]
    observed_mode: Required[str]
    declared_locked: Required[bool]
    observed_locked: Required[bool]
    runtime_observed_fields: NotRequired[list[str]]
    missing_required_fields: NotRequired[list[str]]
    undeclared_extra_fields: NotRequired[list[str]]
    field_metadata_mismatches: NotRequired[list[SchemaConfigFieldMetadataMismatch]]


@tier_1_error(
    reason="ADR-014: emitted runtime schema semantics diverge from declared config mode",
    caller_module=__name__,
)
class SchemaConfigModeViolation(DeclarationContractViolation):
    """Raised when emitted row contracts disagree with declared schema mode.

    ``_output_schema_config`` is the transform's runtime declaration surface for
    schema semantics. If emitted contracts advertise a different mode/lock
    posture, or a FIXED schema leaks undeclared output fields, auditors query a
    fabricated contract view rather than the transform's declared one.

    A fault of the transform's code. Where only the row's data breaks the
    author's options, ``SchemaPromiseUnmetByRowViolation`` routes the row.
    """

    payload_schema: ClassVar[type] = SchemaConfigModePayload


class UnexpectedEmptyEmissionPayload(TypedDict):
    """Audit payload for ADR-012 unexpected empty-emission mismatches."""

    passes_through_input: Required[bool]
    can_drop_rows: Required[bool]
    emitted_count: Required[int]


# TIER-2: Plugin declaration mismatch — row-level failure is fully auditable and does not imply framework or audit-record corruption.
class UnexpectedEmptyEmissionViolation(DeclarationContractViolation):
    """Raised when a pass-through transform emits zero rows without opting in.

    Tier 2 by design. The row-level terminal state remains auditable and the
    failure reflects a plugin declaration bug, not a corruption of Tier-1
    framework state.
    """

    payload_schema: ClassVar[type] = UnexpectedEmptyEmissionPayload


# TIER-2: Plugin retry signal — transient operational failure eligible for RetryManager retry, not a system corruption or framework bug.
class PluginRetryableError(Exception):
    """Base for plugin exceptions eligible for engine retry.

    All plugin error types that may be retried by the engine's RetryManager
    must inherit from this class. The processor catches PluginRetryableError
    and dispatches to retry logic based on the retryable attribute.

    Deliberate engine-classified carve-out: the processor additionally treats
    the Python runtime's canonical transient transport signals —
    ``ConnectionError`` and ``TimeoutError`` — and the contract-owned
    ``CapacityError`` as retryable by nominal classification, because they
    can surface from beneath provider SDKs without a plugin seam to classify
    them. No other unclassified exception is retried; in particular bare
    ``OSError`` (``FileNotFoundError``, ``PermissionError``, ...) is a plugin
    bug-class and crashes.

    Attributes:
        retryable: Whether the error is transient and should be retried.
        status_code: HTTP status code if applicable (for audit context).
    """

    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code

    def to_transform_error_reason(self, reason: TransformErrorCategory) -> TransformErrorReason:
        """Describe this attempt when the engine routes the row after a plugin exception.

        A plugin can add its own response evidence to the returned reason.
        The engine supplies the disposition and applies the shared audit scrub.
        """
        return {"reason": reason, "error": render_exception_for_audit(self)}


# TIER-2: Shared storage has not shown a recorded file to this server yet. The row that needs it fails, never the run.
class PayloadNotYetVisibleError(PluginRetryableError):
    """A step read a file that the audit record names and storage does not show yet.

    The lookup already waited as long as it may, so the engine does not repeat
    the call. This is not a wrong reference: the same row can succeed later.
    """

    message: ClassVar[str] = (
        "The storage has not shown this file yet, although the audit record says that it exists. Try again in a few minutes."
    )

    def __init__(self, sha256: str, *, fields: tuple[str, ...] = ()) -> None:
        self.sha256 = sha256
        self.fields = fields
        named = f" Field: {', '.join(fields)}." if fields else ""
        super().__init__(f"{self.message}{named} File: {sha256}.", retryable=False)


class PermitWaitLoss(Exception):
    """A store or lease failure that can end a request for permission."""


# TIER-2: The caller stopped a local permit wait before dispatch.
class LimiterWaitInterrupted(InterruptedError):
    """Cancellation before acquiring a permit. Other interruptions may follow a send."""

    message: ClassVar[str] = "Limiter wait interrupted before dispatch"

    def __init__(self) -> None:
        super().__init__(self.message)


# TIER-2: An operator-configured local wait ended before provider dispatch.
class LimiterWaitExceeded(PluginRetryableError, AuditEvidenceBase):
    """A terminal, known no-send outcome, independent of the time actually waited."""

    request_sent: ClassVar[Literal[False]] = False
    refusal_category: ClassVar[Literal["rate_limiter"]] = "rate_limiter"

    def __init__(self, service: str, wait_budget_seconds: float) -> None:
        if type(service) is not str or not service.strip():
            raise ValueError("A limiter refusal requires a service name")
        if type(wait_budget_seconds) not in (float, int) or not math.isfinite(wait_budget_seconds) or wait_budget_seconds <= 0:
            raise ValueError("A limiter refusal requires a finite positive operator cap")
        self.service = service
        self.wait_budget_seconds = float(wait_budget_seconds)
        super().__init__(
            f"Rate-limiter wait exceeded {self.wait_budget_seconds}s for {service}. No request was sent.",
            retryable=False,
        )

    def to_transform_error_reason(self, reason: TransformErrorCategory = "limiter_wait_exceeded") -> TransformErrorReason:
        return {
            "reason": "limiter_wait_exceeded",
            "error": str(self),
            "service": self.service,
            "request_sent": self.request_sent,
            "refusal_category": self.refusal_category,
            "wait_budget_seconds": self.wait_budget_seconds,
        }

    def to_audit_dict(self) -> Mapping[str, str | float | bool]:
        return {
            "type": type(self).__name__,
            "message": str(self),
            "service": self.service,
            "request_sent": self.request_sent,
            "refusal_category": self.refusal_category,
            "wait_budget_seconds": self.wait_budget_seconds,
        }

    @classmethod
    def from_audit_dict(cls, data: Mapping[str, object]) -> "LimiterWaitExceeded":
        """Accept exactly an HTTP refusal or its uncharged semantic LLM record."""
        message = "Invalid retained rate-limiter refusal"
        try:
            service = data["service"]
            cap = data["wait_budget_seconds"]
            if not isinstance(service, str) or not isinstance(cap, (int, float)) or data["request_sent"] is not False:
                raise AuditIntegrityError(message)
            refusal = cls(service, cap)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise AuditIntegrityError(message) from exc
        expected: dict[str, object] = dict(refusal.to_audit_dict())
        if "retryable" in data:
            if data["retryable"] is not False:
                raise AuditIntegrityError(message)
            expected.update(retryable=False, pricing_model=None, provider_cost=None, provider_cost_source="not_available")
        if data != expected:
            raise AuditIntegrityError(message)
        return refusal


# TIER-2: Delivery expiry remains a retryable row timeout after a verified worker success.
class BatchDeliveryTimeout(TimeoutError, AuditEvidenceBase):
    """The worker completed but the waiting attempt missed its delivery deadline."""

    MESSAGE = "Batch result delivery timed out after worker completion"

    def __init__(self, *, token_id: str, state_id: str, flight_id: str) -> None:
        super().__init__(self.MESSAGE)
        self.token_id = token_id
        self.state_id = state_id
        self.flight_id = flight_id

    def to_audit_dict(self) -> Mapping[str, str]:
        return {
            "token_id": self.token_id,
            "state_id": self.state_id,
            "flight_id": self.flight_id,
            "role": "leader" if self.state_id == self.flight_id else "follower",
            "worker_status": "success",
            "decision": "batch_delivery_timeout",
        }


# TIER-2: Transient S3 proof failure stays row-retryable while carrying its audited flight identity.
class BucketRegionRetryableError(PluginRetryableError, AuditEvidenceBase):
    """HeadBucket retry signal with a durable source-flight binding."""

    def __init__(self, *, code: str, flight_id: str, inherited: bool) -> None:
        super().__init__(f"Amazon S3 HeadBucket could not verify the bucket region (transient): {code}", retryable=True)
        self.flight_id = flight_id
        self.inherited = inherited

    def to_audit_dict(self) -> Mapping[str, str | bool]:
        return {"flight_id": self.flight_id, "inherited": self.inherited}


# TIER-2: A verified S3 flight remains attributable when later Textract work needs a row retry.
class VerifiedDocumentRetryableError(PluginRetryableError, AuditEvidenceBase):
    """Preserve the producing HeadBucket flight across a Textract retry."""

    def __init__(self, message: str, *, flight_id: str, status_code: int | None = None) -> None:
        super().__init__(message, retryable=True, status_code=status_code)
        self.flight_id = flight_id

    def to_audit_dict(self) -> Mapping[str, str]:
        return {"flight_id": self.flight_id}


# TIER-2: Runtime provider readiness failed before row processing; the failure is auditable plugin/runtime evidence, not Tier-1 framework corruption.
class RuntimePreflightFailedError(AuditEvidenceBase, Exception):
    """Provider/runtime readiness check failed before row processing."""

    error_class = "pre_flight_failed"

    def __init__(
        self,
        *,
        plugin_name: str,
        provider: str,
        cause: BaseException,
    ) -> None:
        self.plugin_name = plugin_name
        self.provider = provider
        self.cause_type = type(cause).__name__
        self.cause = cause
        retryable_cause = cast(PluginRetryableError, cause) if issubclass(type(cause), PluginRetryableError) else None
        self.retryable = retryable_cause.retryable if retryable_cause is not None else False
        message = (
            f"{self.error_class}: {plugin_name} provider {provider} failed runtime preflight "
            f"before row processing: {self.cause_type}: {cause}"
        )
        super().__init__(message)

    def to_audit_dict(self) -> dict[str, Any]:
        """Canonical structured payload for audit/event consumers."""
        return {
            "error_class": self.error_class,
            "plugin_name": self.plugin_name,
            "provider": self.provider,
            "cause_type": self.cause_type,
            "retryable": self.retryable,
            "message": scrub_text_for_audit(str(self)),
        }


# TIER-2: Plugin contract violation — plugin bug (row-level failure). Recording FAILED state is accurate; not system corruption. Base class excluded from TIER_1_ERRORS (ADR-008).
class PluginContractViolation(AuditEvidenceBase, RuntimeError):
    """Raised when a plugin violates its contract with the framework.

    This indicates a bug in a plugin (Source, Transform, Gate, Sink) that must
    be fixed. It is nonetheless TIER 2 — a row-level failure, as the marker
    above says. At the transform seam the engine ROUTES it through the node's
    ``on_error`` destination and counts the row as failed, rather than aborting
    the run (elspeth-181db83da7); registering a subclass in ``TIER_1_ERRORS`` is
    what opts it back out of that, per ADR-008 §"TIER_1 registration is
    load-bearing". The batch seams route it too (operator ruling 2026-09-23,
    elspeth-5887fb7928 B2): a violation raised before a flush records any
    terminal — the buffered-input preflight, the batch plugin itself, the
    result's canonical hashing and its output checks — fails the WHOLE batch,
    which follows the aggregation's ``on_error`` or, at a collector, fails the
    group. The flush's declaration cross-check is the exception: it writes each
    member's terminal before it raises, so its violation still aborts. The sink
    seam refuses a row that does not fit the sink before the sink sees it; a
    violation raised there is no fault of a row and aborts.

    The per-row and aggregation seams build the routed reason with
    :meth:`to_transform_error_reason`, so its shape is one rule; the collector
    records :meth:`to_audit_dict` on its flush state and fails the group.

    This docstring previously read "plugin bugs MUST crash the pipeline per
    CLAUDE.md's 'plugin bugs must crash' rule", citing a CLAUDE.md section that
    no longer exists, and contradicted its own tier marker six lines above.

    Examples of conditions that trigger this:
    - Transform emits non-canonical data (NaN, Infinity, non-serializable types)
    - Plugin returns wrong type from method
    - Plugin violates interface contract

    Recovery: Fix the plugin. These errors indicate bugs in plugin code — a
    routed row records the bug as evidence, it does not excuse it.

    Base class accepts a positional message, matching RuntimeError. Subclasses
    add structured fields and override to_audit_dict() to contribute them to
    the audit trail via ExecutionError.context.
    """

    def to_audit_dict(self) -> dict[str, Any]:
        """Canonical audit-recording payload for ExecutionError.context.

        Base implementation is message-only. Subclasses should override to
        surface structured fields. Return value must be JSON-serializable —
        the Landscape records it through canonical JSON serialization.
        """
        return {"exception_type": type(self).__name__, "message": render_exception_for_audit(self)}

    def to_transform_error_reason(self) -> TransformErrorReason:
        """The reason a routed violation carries to ``on_error``.

        Secret-scrubbed; value discipline is the raise site's (the engine's own
        schema checks render ``contracts.safe_validation_errors``).
        """
        return {"reason": "contract_violation", "error": render_exception_for_audit(self)}


@tier_1_error(reason="A plugin supplied an invalid transform evidence type or ambiguous structure", caller_module=__name__)
class TransformEvidenceViolation(PluginContractViolation):
    """A malformed plugin verdict cannot itself be routed as an ordinary row failure."""


# TIER-2: Pipeline configuration fault seen on the arriving row — a declaration spelled by the header of a field the row carries; routed via on_error like the field-collision preflight, never audit corruption.
class HeaderSpelledDeclarationViolation(PluginContractViolation):
    """A node declares a field by the header spelling of one the arriving row carries.

    The runtime residual of the field-name spelling rule (operator ruling
    2026-09-25; ``contracts.field_spelling``). The build refuses the same
    declaration wherever a participating upstream proves it
    (``validate_declared_field_spellings``); an abstaining or open upstream is
    settled here, on the first row whose keys show it. It is the operator's
    configuration, not our code and not the row's data, so it is Tier 2 and
    ROUTED at the transform and batch seams (like the collision preflight's
    "pipeline configuration error"), never a Tier-1 abort; the sink seam ends
    the run with every token's terminal recorded, because refusing every row
    would hide the wrong setting.

    Value-free by construction: the message and reason carry only config
    literals and their normalized forms, never a row value and never the
    header the row actually carried (``FieldContract.original_name``, which is
    row-derived). A stable ``reason`` gives every row one ``error_hash``, so the
    failure reads as one configuration category, not N row faults.
    """

    def __init__(self, *, component: str, spellings: tuple[HeaderSpelling, ...]) -> None:
        if not spellings:
            raise ValueError("HeaderSpelledDeclarationViolation requires at least one spelling")
        self.component = component
        self.spellings = spellings
        super().__init__(
            f"{component} declares field names the arriving row carries under their canonical spelling: "
            f"{describe_header_spellings(spellings)}. {HEADER_SPELLING_RULE} This is a pipeline configuration error."
        )

    def to_transform_error_reason(self) -> TransformErrorReason:
        """The routed reason: a stable code, the config literals and their canonical names only."""
        return {
            "reason": "target_is_header_spelling"
            if any(spelling.kind == "create" for spelling in self.spellings)
            else "declared_field_is_header_spelling",
            "error": render_exception_for_audit(self),
            "fields": [spelling.literal for spelling in self.spellings],
            "canonical_fields": [spelling.canonical for spelling in self.spellings],
        }


# TIER-2: A row lacks an input field its node derives from its own options and the build could not prove present (observed or open upstream) — a fact about that row, routed via on_error with a value-free, row-invariant reason; never audit corruption.
class DeclaredInputFieldAbsentViolation(PluginContractViolation):
    """A row arrives without a declared input field the build never proved present.

    The routed half of a declared-input miss (ADR-013 Amendment 2026-09-27).
    A node's option-derived input declaration (web_scrape's ``url_field``,
    type_coerce's ``conversions[].field``, a batch plugin's ``value_field`` …)
    names a column. Behind an ``observed`` or otherwise open upstream, or a
    ``merge: union`` coalesce whose policy can lose the branch that creates the
    field, the build cannot settle that the column exists, so it admits the
    pipeline and the engine settles each row: a row that does not carry the column is a fact
    about THAT row, like a wrong type, and is refused before the plugin runs
    and routed through ``on_error`` (operator ruling 2026-09-23 B2; Q4
    doctrine §4 cond. 2). The miss of a field the build PROVED present, or of
    one the row's payload carries while its contract lost it, is not this
    class: it stays the Tier-1 ``DeclaredRequiredInputFieldsViolation`` at a
    transform and ``BatchDeclaredInputFieldsViolation`` at a batch seam.

    Raised by the engine's preflight, never by a declaration contract: the
    ADR-010 dispatcher catches only ``DeclarationContractViolation``, and the
    ADR-013 contract keeps one Tier-1 ``violation_class``. This class is row
    validation, not an ADR-010 adopter.

    Value-free AND row-invariant by construction: the message and reason carry
    the component name and the field names from the node's CONFIG only —
    never a row value, never the row's own keys, never a row or token id — so
    every row missing the same fields at a node records one ``error_hash`` and
    reads as one failure category. Reason ``missing_field``, the category the
    plugins' own absent-field guards already use.

    The remedy in the message must hold for EVERY member of the routed class,
    and the runtime cannot tell them apart: behind an observed source a column
    the source reads and a field an undeclaring transform creates vote alike.
    So it names each shape's own remedy instead of choosing one — "declare it
    in the source's schema fields" alone discards every row at the source when
    the field is created downstream (R2 review r2 F1).
    """

    def __init__(self, *, component: str, fields: tuple[str, ...]) -> None:
        if not fields:
            raise ValueError("DeclaredInputFieldAbsentViolation requires at least one field")
        self.component = component
        self.fields = fields
        super().__init__(
            f"{component} requires input field(s) {list(fields)} that the arriving row does not carry. "
            "The build proves a field only when every path into this node guarantees it, and it could not prove "
            "these, so the row is routed instead of processed. Where every row should carry them: declare a column "
            "the source reads in the source's schema fields (a source row lacking it is then handled by the source's "
            "on_validation_failure); a field a transform creates must be created on every row and guaranteed by that "
            "transform's output schema; after a merge: union coalesce whose policy can lose a branch (best_effort, "
            "first, or a quorum below the branch count), every branch must guarantee it."
        )

    def to_transform_error_reason(self) -> TransformErrorReason:
        """The routed reason: ``missing_field`` with the config field names only."""
        return {
            "reason": "missing_field",
            "error": render_exception_for_audit(self),
            "fields": list(self.fields),
        }


BatchDeclaredInputMissKind = Literal["proven_field_absent", "contract_payload_divergence"]


class BatchDeclaredInputFieldsAudit(TypedDict):
    """Value-free audit payload of ``BatchDeclaredInputFieldsViolation``."""

    exception_type: str
    failure_kind: BatchDeclaredInputMissKind
    plugin: str
    node_kind: str
    missing: list[str]


@tier_1_error(
    reason="ADR-013 Amendment 2026-09-27: a batch input field the build proved present, or one the row's payload carries but its contract lost, is missing — engine defect at the batch input seam",
    caller_module=__name__,
)
class BatchDeclaredInputFieldsViolation(AuditEvidenceBase, OrchestrationInvariantError):
    """A buffered row misses a required batch input field in a way only our code can cause.

    The Tier-1 half of a declared-input miss at an aggregation or collector
    input seam (ADR-013 Amendment 2026-09-27), classified by the same rule as
    the per-row transform preflight:

    - ``proven_field_absent`` — the build PROVED the field present on every
      row arriving here (every live predecessor's presence vote lists it, each
      backed by an upstream val), yet a row lacks it: a contract-propagation,
      merge or restore defect;
    - ``contract_payload_divergence`` — the row's payload carries the field but
      its contract does not: the contract lost a field the data still has.

    An unproven field absent from the row is NOT this class; it is the routed
    ``DeclaredInputFieldAbsentViolation``. The aggregation records every
    buffered token FAILURE / UNROUTED with ``to_audit_dict`` before raising,
    so no token of the batch is left without a terminal outcome. Value-free:
    config field names, the plugin and the node kind only.
    """

    def __init__(
        self,
        message: str,
        *,
        failure_kind: BatchDeclaredInputMissKind,
        plugin: str,
        node_kind: str,
        missing: frozenset[str],
    ) -> None:
        super().__init__(message)
        self.failure_kind: BatchDeclaredInputMissKind = failure_kind
        self.plugin = plugin
        self.node_kind = node_kind
        self.missing = missing

    def to_audit_dict(self) -> BatchDeclaredInputFieldsAudit:
        return {
            "exception_type": type(self).__name__,
            "failure_kind": self.failure_kind,
            "plugin": self.plugin,
            "node_kind": self.node_kind,
            "missing": sorted(self.missing),
        }


# TIER-2: Plugin success-empty misuse — row-level contract bug remains fully auditable and does not imply Tier-1 framework or audit-record corruption.
class ZeroEmissionSuccessContractViolation(PluginContractViolation):
    """Raised when ``success_empty()`` is used outside the filter declaration path.

    Tier 2 by design. The engine can still record a row-level FAILED outcome,
    so this is a plugin contract bug rather than Tier-1 audit corruption.
    """

    def __init__(
        self,
        *,
        transform: str,
        transform_node_id: str,
        run_id: str,
        row_id: str,
        token_id: str,
        passes_through_input: bool,
        can_drop_rows: bool,
        emitted_count: int,
        message: str,
    ) -> None:
        super().__init__(message)
        self.transform = transform
        self.transform_node_id = transform_node_id
        self.run_id = run_id
        self.row_id = row_id
        self.token_id = token_id
        self.passes_through_input = passes_through_input
        self.can_drop_rows = can_drop_rows
        self.emitted_count = emitted_count

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "exception_type": "ZeroEmissionSuccessContractViolation",
            "message": render_exception_for_audit(self),
            "transform": self.transform,
            "transform_node_id": self.transform_node_id,
            "run_id": self.run_id,
            "row_id": self.row_id,
            "token_id": self.token_id,
            "passes_through_input": self.passes_through_input,
            "can_drop_rows": self.can_drop_rows,
            "emitted_count": self.emitted_count,
        }


# TIER-2: The author's schema options promise a field that this row did not bring, or forbid one that its data names — a fact about that row, routed via on_error with names from the options only; never audit corruption.
class SchemaPromiseUnmetByRowViolation(PluginContractViolation):
    """A row does not hold what the author's ``schema`` options say about every row.

    The routed half of ADR-014. ``schema.guaranteed_fields`` and required
    ``schema.fields`` of a step are the author's statement about rows that
    come from outside. A row that arrived without such a field, and that the
    step did not have to complete, leaves through ``on_error``. The same holds
    for a column that only the data names (blob_csv_expand's headers) under
    ``mode: fixed``. A field that the step writes itself, or one that arrived
    and is gone afterwards, stays the Tier-1 ``SchemaConfigModeViolation``.

    Raised by the engine's check beside the declaration contracts, never by a
    contract: the ADR-010 dispatcher routes nothing.

    Value-free and row-invariant: the message names the step and the promised
    names from the options. Names that come from the data are counted, not
    shown. No row id, no value, no batch position. With ``several_inputs`` the
    same text is the reason of every member of a batch, also of those that
    brought the field.
    """

    def __init__(self, *, component: str, absent_fields: tuple[str, ...], unnamed_field_count: int, several_inputs: bool) -> None:
        if not absent_fields and unnamed_field_count < 1:
            raise ValueError("SchemaPromiseUnmetByRowViolation requires an absent field or an unnamed one")
        self.component = component
        self.absent_fields = absent_fields
        self.unnamed_field_count = unnamed_field_count
        self.several_inputs = several_inputs
        brought = "not every input row brought them" if several_inputs else "the data brought none"
        problems: list[str] = []
        if absent_fields:
            problems.append(
                f"the schema of {component} promises field(s) {list(absent_fields)} on every row (guaranteed_fields, or fields "
                f"without '?'), and {brought}. Where rows may lack them, take them out of guaranteed_fields or mark "
                "them optional ('name: type?'); where every row should carry them, correct the data or the step that creates them"
            )
        if unnamed_field_count:
            problems.append(
                f"the data brought {unnamed_field_count} field(s) that the fixed schema of {component} does not name. "
                "Name them in schema.fields, or use mode: flexible"
            )
        text = "; ".join(problems)
        super().__init__(f"{text[0].upper()}{text[1:]}.")

    def to_transform_error_reason(self) -> TransformErrorReason:
        """The routed reason: the promised names from the options, never a name from the data."""
        if self.absent_fields:
            return {"reason": "missing_field", "error": render_exception_for_audit(self), "fields": list(self.absent_fields)}
        return {"reason": "contract_violation", "error": render_exception_for_audit(self)}


# TIER-2: Declared output-type violation — an emitted value breaks the type its field was declared with (ADR-050); a row-level plugin fault the engine routes through on_error, never audit corruption.
class DeclaredOutputTypeViolation(PluginContractViolation):
    """Raised when an emitted value breaks the type declared for its field.

    The engine's value check of a transform's output declaration (ADR-050):
    every field a transform declares with a concrete type — an operator's
    ``schema.fields`` type, or a type the plugin declares for a field it
    computes — is checked against the emitted value at the post-emission
    seam, and a value of another type raises this. It is Tier 2 like every
    ``PluginContractViolation``: the row is routed through ``on_error`` with
    the reason below, and the run goes on (operator ruling 2026-09-25,
    elspeth-5887fb7928 S1).

    Two bits say whose declaration broke and how the field got there:

    * ``declared_by`` — who declared the violated type. ``operator``: the
      pipeline author's ``schema.fields`` (a data fault, or a wrong
      declaration). ``plugin``: a type the plugin's own code fixes for a
      value it computes — the case whose disposition may later tighten from
      routing to ending the run (operator ruling 2026-09-25, RC-2), which is
      why the bit is recorded now. ``upstream``: the field arrived on the
      input row under a declaration made before this transform, and the
      transform rewrote it.
    * ``authorship`` — ``computed`` when the transform created the field (its
      normalized name was not a key of the input row, or the output is a
      batch flush's),
      ``carried`` when the field arrived on the input row and the transform
      rewrote its value. An unchanged input value is never checked, and
      neither is a ``carried_output_fields()`` rename target, so ``carried``
      never means "passed through".

    The reason never carries the value: the field name, the two type names,
    the emitted row's index and the two bits only.
    """

    def __init__(
        self,
        *,
        transform: str,
        field: str,
        expected_type: str,
        actual_type: str,
        emitted_index: int,
        authorship: Literal["computed", "carried"],
        declared_by: Literal["operator", "plugin", "upstream"],
    ) -> None:
        action = "created" if authorship == "computed" else "rewrote"
        if declared_by == "operator":
            declarer, guidance = (
                "by the pipeline's schema",
                "The value does not match the declared type: correct the data or the declaration.",
            )
        elif declared_by == "plugin":
            declarer, guidance = "by the transform itself", "The transform broke its own declaration: fix the transform."
        else:
            declarer, guidance = "upstream of this transform", "The transform replaced a declared input field with a value of another type."
        super().__init__(
            f"Transform '{transform}' emitted row {emitted_index} with field '{field}' of type {actual_type}, "
            f"but the field is declared {expected_type} {declarer} (the transform {action} the field). {guidance}"
        )
        self.transform = transform
        self.field = field
        self.expected_type = expected_type
        self.actual_type = actual_type
        self.emitted_index = emitted_index
        self.authorship = authorship
        self.declared_by = declared_by

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "exception_type": "DeclaredOutputTypeViolation",
            "message": render_exception_for_audit(self),
            "transform": self.transform,
            "field": self.field,
            "expected_type": self.expected_type,
            "actual_type": self.actual_type,
            "emitted_index": self.emitted_index,
            "authorship": self.authorship,
            "declared_by": self.declared_by,
        }

    def to_transform_error_reason(self) -> TransformErrorReason:
        """The routed reason: the field, both type names, the index and the two bits — never the value."""
        return {
            "reason": "contract_violation",
            "error": render_exception_for_audit(self),
            "field": self.field,
            "expected": self.expected_type,
            "actual": self.actual_type,
            "emitted_index": self.emitted_index,
            "authorship": self.authorship,
            "declared_by": self.declared_by,
        }


@tier_1_error(
    reason=(
        "ADR-010 §H2 landing scope F3: sink transactional-boundary invariant "
        "distinct from pre-write VAL contract — must crash, never absorbed by on_error."
    ),
    caller_module=__name__,
)
class SinkTransactionalInvariantError(PluginContractViolation):
    """Raised by a sink's inline commit-boundary check when state diverges
    between contract evaluation and the transactional write.

    **Two-layer sink invariant architecture** (ADR-010 §H2 landing scope F3):

    - **Layer 1 — pre-write declaration contract** (currently
      ``SinkRequiredFieldsContract``): dispatcher-owned, fires BEFORE
      ``sink.write()``, raises a ``DeclarationContractViolation`` subclass
      with a ``payload_schema``. Triage SQL:
      ``WHERE exception_type = '<SubclassName>Violation'``.

    - **Layer 2 — transactional backstop, THIS class**: catches the rare
      case where row state diverges between contract evaluation and commit
      (e.g. cross-token mutation during batch assembly, or a required field
      deleted by a transformation layered between contract and commit that
      the contract could not see). Raises ``SinkTransactionalInvariantError``
      from the inline sink check. Triage SQL:
      ``WHERE exception_type = 'SinkTransactionalInvariantError'``.

    Before the F3 split (pre-ADR-010 §Semantics amendment, 2026-04-20) both layers
    raised ``PluginContractViolation`` and the audit table conflated pre-
    write contract failures with commit-boundary failures — the auditor
    could not distinguish "intent validation failed" from "state diverged
    mid-transaction" without reading the message text. The F3 amendment
    separates the triage surfaces by exception class.

    Inherits ``PluginContractViolation`` (not ``DeclarationContractViolation``)
    because the backstop is NOT dispatcher-owned. It is an inline offensive
    assertion at the sink's own commit boundary — plugin-level guarding,
    not framework-level contract dispatch.

    Registered in TIER_1_ERRORS via ``@tier_1_error`` so ``on_error``
    routing cannot absorb it; the orchestrator must propagate.
    """


class PassThroughPayload(TypedDict):
    """Audit payload for pass-through declaration mismatches."""

    static_contract: Required[list[str]]
    runtime_observed: Required[list[str]]
    divergence_set: Required[list[str]]


@tier_1_error(
    reason="ADR-008: pass-through annotation lie corrupts batch audit fields",
    caller_module=__name__,
)
class PassThroughContractViolation(DeclarationContractViolation):
    """Raised by TransformExecutor when a passes_through_input=True transform
    drops input fields from its emitted row(s).

    This is a framework contract violation, not a row-level data error — hence
    registration in ``TIER_1_ERRORS``. It cannot be silenced by on_error
    routing or generic ``except Exception`` handlers. A mis-annotation is
    evidence tampering: the static validator was told the transform emits a
    superset of input, and runtime observed otherwise; routing past that
    divergence would corrupt the audit trail.

    Attributes:
        transform: Name of the offending transform class.
        transform_node_id: DAG node identifier.
        run_id: Pipeline run identifier for audit correlation.
        row_id: Source row identifier.
        token_id: DAG token identifier (post-fork/join lineage).
        static_contract: Fields the static validator computed for output.
        runtime_observed: Fields the emitted row actually exposes at runtime —
            the intersection of ``emitted_row.contract.fields`` and
            ``emitted_row.keys()``. ``PipelineRow`` treats contract and
            payload as independent references, so a field is only "kept"
            if it appears in both.
        divergence_set: ``input_fields - runtime_observed`` (the dropped fields).
    """

    __slots__ = (
        "divergence_set",
        "runtime_observed",
        "static_contract",
        "transform",
        "transform_node_id",
    )

    payload_schema: ClassVar[type] = PassThroughPayload

    def __init__(
        self,
        *,
        transform: str,
        transform_node_id: str,
        run_id: str,
        row_id: str,
        token_id: str,
        static_contract: frozenset[str],
        runtime_observed: frozenset[str],
        divergence_set: frozenset[str],
        message: str,
    ) -> None:
        super().__init__(
            plugin=transform,
            node_id=transform_node_id,
            run_id=run_id,
            row_id=row_id,
            token_id=token_id,
            payload={
                "static_contract": sorted(static_contract),
                "runtime_observed": sorted(runtime_observed),
                "divergence_set": sorted(divergence_set),
            },
            message=message,
        )
        self.transform = transform
        self.transform_node_id = transform_node_id
        self.static_contract = static_contract
        self.runtime_observed = runtime_observed
        self.divergence_set = divergence_set

    def _audit_details(self) -> dict[str, list[str]]:
        # This projection writes all three field lists in full, including
        # names beyond the generic payload scrubber's width limit.
        return {key: list(names) for key, names in self.payload.items()}

    def to_audit_dict(self) -> dict[str, Any]:
        """Return the pass-through details or the shared unavailable projection.

        frozenset fields are sorted into lists for canonical JSON
        determinism — the Landscape serializer requires stable ordering.
        """
        if self._payload_unavailable:
            return dict(super().to_audit_dict())
        return {
            "exception_type": "PassThroughContractViolation",
            "message": scrub_text_for_audit(str(self)),
            "transform": self.transform,
            "transform_node_id": self.transform_node_id,
            "run_id": self.run_id,
            "row_id": self.row_id,
            "token_id": self.token_id,
            **self._audit_details(),
        }


# =============================================================================
# Tier 1 Guard Tuple — Live View (ADR-010 §Decision 2)
# =============================================================================
# TIER_1_ERRORS is materialized from the tier_registry on each attribute
# access. This is a MODULE __getattr__ (PEP 562) — NOT a from-import
# re-export. The v0 plan used `from tier_registry import TIER_1_ERRORS` which
# captured a snapshot at errors.py import time; late registrations never
# reached callers doing `from elspeth.contracts.errors import TIER_1_ERRORS`.
# The live view closes reviewer finding B8.
#
# Usage: `except TIER_1_ERRORS: raise` before any `except Exception:` block.
#
# PluginContractViolation (the base class) is intentionally excluded: it
# represents a plugin bug (row-level failure), not system corruption.
# Recording FAILED state for a PluginContractViolation is accurate;
# recording it for the base members is misleading.
#
# PassThroughContractViolation IS included (ADR-008) because a pass-through-
# annotation lie is a framework contract violation (the static validator was
# told the transform emits a superset of input; runtime observed otherwise),
# not a row-level data error. Audit integrity demands it crash, not be
# absorbed by on_error routing.
# =============================================================================


if TYPE_CHECKING:
    # Declare the type of TIER_1_ERRORS for mypy / static tools.
    # At runtime the name is resolved via __getattr__ (PEP 562) below;
    # at type-check time this declaration wins, giving callers the right type.
    TIER_1_ERRORS: tuple[type[Exception], ...]


def __getattr__(name: str) -> tuple[type[Exception], ...]:
    if name == "TIER_1_ERRORS":
        from elspeth.contracts.tier_registry import _TIER_1_ERRORS_VIEW

        # Materialise a fresh tuple on every access so callers can use it in
        # ``except`` clauses (which require a tuple, not a custom view) while
        # still seeing any registrations that occurred after import time.
        # This is distinct from the _Tier1ErrorsView live-view object in
        # tier_registry (which supports membership tests and iteration but is
        # NOT a tuple).
        return tuple(_TIER_1_ERRORS_VIEW)  # type: ignore[arg-type]  # _Tier1ErrorsView yields BaseException subclasses; Exception is a subtype
    raise AttributeError(name)


# =============================================================================
# Schema Contract Violation Types (Tier 3 - External Data)
# =============================================================================
# These exceptions represent validation failures on external/user data.
# They result in row quarantine, NOT crashes. Per the three-tier trust model
# (docs/guides/data-trust-and-error-handling.md §The Three-Tier Trust Model),
# Tier 3 data (external) can be "literal trash" and must be handled gracefully.
#
# Error messages follow "'original' (normalized)" format for debuggability:
#   "Required field 'Customer ID' (customer_id) is missing"
# This shows both what the user sees (original) and what code uses (normalized).
# =============================================================================


# TIER-2: Tier-3 data validation base — external data error resulting in row quarantine, not system corruption.
class ContractViolation(Exception):
    """Base exception for schema contract violations.

    All schema contract violations track both the normalized field name
    (used internally by code) and the original field name (from user's
    perspective, e.g., CSV column headers).

    Attributes:
        normalized_name: Internal field name used by code (e.g., "customer_id")
        original_name: Original field name from external data (e.g., "Customer ID")
    """

    def __init__(self, *, normalized_name: str, original_name: str) -> None:
        """Initialize ContractViolation.

        Args:
            normalized_name: Internal field name used by code
            original_name: Original field name from external data
        """
        self.normalized_name = normalized_name
        self.original_name = original_name
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        """Format the error message. Override in subclasses for specific messages."""
        return f"Contract violation on field '{self.original_name}' ({self.normalized_name})"

    def to_error_reason(self) -> dict[str, Any]:
        """Convert violation to TransformErrorReason dict.

        Returns:
            Dict with 'reason' key suitable for TransformResult.error().
            The violation_type is derived from the class name.
        """
        return {
            "reason": "contract_violation",
            "violation_type": self.__class__.__name__,
            "field": self.normalized_name,
            "original_field": self.original_name,
        }


# TIER-2: Tier-3 data validation — required field absent in external data; results in row quarantine.
class MissingFieldViolation(ContractViolation):
    """Raised when a required field is missing from the data.

    This is a Tier 3 data violation - the external data is missing a field
    that the schema declares as required. Results in row quarantine.

    Example:
        >>> raise MissingFieldViolation(normalized_name="customer_id", original_name="Customer ID")
        MissingFieldViolation: Required field 'Customer ID' (customer_id) is missing
    """

    def _format_message(self) -> str:
        """Format message showing required field is missing."""
        return f"Required field '{self.original_name}' ({self.normalized_name}) is missing"


# TIER-2: Tier-3 data validation — external data type mismatch; results in row quarantine.
class TypeMismatchViolation(ContractViolation):
    """Raised when a field value has the wrong type.

    This is a Tier 3 data violation - the external data has a value that
    doesn't match the expected type. Results in row quarantine.

    Attributes:
        expected_type: The type that was expected (e.g., int, str)
        actual_type: The type that was received (e.g., str, float)
        actual_value: The actual value received (for debugging)

    Note:
        The `actual_value` attribute is accessible programmatically for debugging
        purposes, but is intentionally excluded from the error message (str/repr).
        This prevents potentially sensitive user data from being exposed in logs,
        audit trails, or error reports. Callers needing the value for investigation
        should access the attribute directly.

    Example:
        >>> raise TypeMismatchViolation(
        ...     normalized_name="amount",
        ...     original_name="Amount",
        ...     expected_type=int,
        ...     actual_type=str,
        ...     actual_value="not_a_number"
        ... )
        TypeMismatchViolation: Field 'Amount' (amount) expected type 'int', got 'str'
    """

    def __init__(
        self,
        *,
        normalized_name: str,
        original_name: str,
        expected_type: type,
        actual_type: type,
        actual_value: Any,
    ) -> None:
        """Initialize TypeMismatchViolation.

        Args:
            normalized_name: Internal field name used by code
            original_name: Original field name from external data
            expected_type: The type that was expected
            actual_type: The type that was received
            actual_value: The actual value received
        """
        self.expected_type = expected_type
        self.actual_type = actual_type
        self.actual_value = actual_value
        super().__init__(normalized_name=normalized_name, original_name=original_name)

    def _format_message(self) -> str:
        """Format message showing type mismatch."""
        return f"Field '{self.original_name}' ({self.normalized_name}) expected type '{self.expected_type.__name__}', got '{self.actual_type.__name__}'"

    def to_error_reason(self) -> dict[str, Any]:
        """Convert violation to TransformErrorReason dict with type details.

        Returns:
            Dict with 'reason' key and type-specific fields suitable for
            TransformResult.error(). Includes expected and actual type names
            only. Raw values are intentionally excluded to prevent sensitive
            or unbounded data from reaching the audit trail.
        """
        base = super().to_error_reason()
        base.update(
            {
                "expected": self.expected_type.__name__,
                "actual": self.actual_type.__name__,
            }
        )
        return base


# TIER-2: Tier-3 data validation — unexpected field in FIXED schema mode; results in row quarantine.
class ExtraFieldViolation(ContractViolation):
    """Raised when an unexpected field is present in FIXED schema mode.

    This is a Tier 3 data violation - the external data contains a field
    that is not declared in the schema, and the schema is in FIXED mode
    (no extra fields allowed). Results in row quarantine.

    Example:
        >>> raise ExtraFieldViolation(normalized_name="unknown_col", original_name="Unknown Col")
        ExtraFieldViolation: Extra field 'Unknown Col' (unknown_col) not allowed in FIXED mode
    """

    def _format_message(self) -> str:
        """Format message showing extra field not allowed."""
        return f"Extra field '{self.original_name}' ({self.normalized_name}) not allowed in FIXED mode"


# TIER-2: Neutral conflict signal from a raising contract merge; each caller assigns the tier (coalesce routes the row, node evolution re-raises FrameworkBugError).
class ContractMergeError(ValueError):
    """Raised when two schema contracts type the same field differently.

    Seam-neutral: the error carries only the field name and the two type
    names, and its meaning is the CALLER's. It is raised by the two raising
    merges — ``merge_union_contracts`` (a coalesce) and
    ``SchemaContract.merge_for_node_evolution`` (a node's recorded output
    contract) — and each caller decides what the conflict is:

    - a runtime coalesce fails that row (``contract_type_conflict``, routed
      through the coalesce's error edge): the two branches carry one row's
      data with different types, which is a fact about that row;
    - the node-evolution writer raises ``FrameworkBugError`` for a type
      conflict in the data or a plugin error (ADR-050);
    - the build-time coalesce check translates the underlying
      ``UnionTypeConflictError`` into ``GraphValidationError`` before this
      class is ever built.

    The description join used where several producers meet
    (``SchemaContract.merge_for_batch``) never raises this.

    Inherits from ValueError because the schema contracts conflict.

    Attributes:
        field: The field name with conflicting types
        type_a: The type from one path
        type_b: The type from another path

    Example:
        >>> raise ContractMergeError(field="amount", type_a="int", type_b="str")
        ContractMergeError: Cannot merge contracts: field 'amount' has conflicting types 'int' and 'str'
    """

    def __init__(self, *, field: str, type_a: str, type_b: str) -> None:
        """Initialize ContractMergeError.

        Args:
            field: The field name with conflicting types
            type_a: The type from one path
            type_b: The type from another path
        """
        self.field = field
        self.type_a = type_a
        self.type_b = type_b
        super().__init__(f"Cannot merge contracts: field '{field}' has conflicting types '{type_a}' and '{type_b}'")


# =============================================================================
# Contract Violation to Error Conversion Helpers
# =============================================================================


def violations_to_error_reason(violations: list[ContractViolation]) -> dict[str, Any]:
    """Convert list of violations to TransformErrorReason.

    Provides a convenient way to convert one or more contract violations
    into a dict suitable for TransformResult.error().

    Args:
        violations: List of ContractViolation instances

    Returns:
        Single violation: its to_error_reason() directly
        Multiple violations: wrapped dict with count and list

    Raises:
        ValueError: If violations list is empty

    Example:
        >>> violations = [
        ...     MissingFieldViolation(normalized_name="id", original_name="ID"),
        ...     TypeMismatchViolation(
        ...         normalized_name="amount",
        ...         original_name="Amount",
        ...         expected_type=int,
        ...         actual_type=str,
        ...         actual_value="bad"
        ...     ),
        ... ]
        >>> reason = violations_to_error_reason(violations)
        >>> reason["reason"]
        'multiple_contract_violations'
        >>> reason["count"]
        2
    """
    if not violations:
        raise ValueError("violations list cannot be empty")

    if len(violations) == 1:
        return violations[0].to_error_reason()

    return {
        "reason": "multiple_contract_violations",
        "count": len(violations),
        "violations": [v.to_error_reason() for v in violations],
    }


# =============================================================================
# RAG Ingestion Pipeline Errors
# =============================================================================


# TIER-2: Pipeline dependency failure signal — upstream dependency did not complete; pipeline cannot proceed, but this is not a framework/audit corruption.
class DependencyFailedError(Exception):
    """A pipeline dependency failed to complete successfully."""

    def __init__(self, *, dependency_name: str, run_id: str, reason: str) -> None:
        if not dependency_name:
            raise ValueError("dependency_name must not be empty")
        if not run_id:
            raise ValueError("run_id must not be empty")
        if not reason:
            raise ValueError("reason must not be empty")
        self.dependency_name = dependency_name
        self.run_id = run_id
        self.reason = reason
        super().__init__(f"Dependency '{dependency_name}' failed (run_id={run_id}): {reason}")


# TIER-2: Commencement gate failure signal — config-driven pre-flight check rejected the run; not a framework bug or audit corruption.
class CommencementGateFailedError(Exception):
    """A commencement gate evaluated to falsy or raised an error.

    Note:
        Raw ``context_snapshot`` is retained for programmatic inspection, but
        deliberately excluded from generic messages, CLI output and telemetry
        because its nested values may contain sensitive context. Retention does
        not imply that failed snapshots are persisted in the audit trail.
    """

    def __init__(
        self,
        *,
        gate_name: str,
        condition: str,
        reason: str,
        context_snapshot: Mapping[str, Any],
    ) -> None:
        if not gate_name:
            raise ValueError("gate_name must not be empty")
        if not condition:
            raise ValueError("condition must not be empty")
        if not reason:
            raise ValueError("reason must not be empty")
        self.gate_name = gate_name
        self.condition = condition
        self.reason = reason
        self.context_snapshot: Mapping[str, Any] = deep_freeze(context_snapshot)
        super().__init__(f"Commencement gate '{gate_name}' failed: {reason} (condition: {condition})")


# TIER-2: Retrieval readiness signal — collection unavailable at run time; operational failure, not audit corruption or framework bug.
class RetrievalNotReadyError(Exception):
    """A retrieval provider's collection is empty or unreachable."""

    def __init__(self, *, collection: str, reason: str) -> None:
        if not collection:
            raise ValueError("collection must not be empty")
        if not reason:
            raise ValueError("reason must not be empty")
        self.collection = collection
        self.reason = reason
        super().__init__(f"Collection {collection!r} not ready: {reason}")


# Capacity error classification for pooled API transforms.
#
# Capacity errors are transient overload conditions that should be retried
# with AIMD throttling. They are distinct from "normal" errors (auth failures,
# malformed requests) which use standard retry limits.
#
# HTTP Status Codes:
# - 429: Too Many Requests (universal)
# - 503: Service Unavailable (universal)
# - 529: Overloaded (Azure, some other providers)
#
# Lives in contracts/ (L0) so engine retry classification can import it without
# crossing the L2→L3 layer boundary; pooled transforms in plugins/ raise it.

CAPACITY_ERROR_CODES: frozenset[int] = frozenset({429, 503, 529})


def is_capacity_error(status_code: int) -> bool:
    """Check if HTTP status code indicates a capacity error.

    Capacity errors are transient overload conditions that should trigger
    AIMD throttle backoff and be retried with increasing delays.
    """
    return status_code in CAPACITY_ERROR_CODES


# TIER-2: pooled-API capacity/rate-limit signal — transient overload, retried until budget exhausted.
class CapacityError(Exception):
    """Exception for capacity/rate limit errors.

    Raised when an API call fails due to capacity limits.
    These errors trigger AIMD throttle and are retried until
    max_capacity_retry_seconds is exceeded.

    Attributes:
        status_code: HTTP status code that triggered this error
    """

    def __init__(self, status_code: int, message: str) -> None:
        if not (100 <= status_code <= 599):
            raise ValueError(f"CapacityError.status_code must be a valid HTTP status (100-599), got {status_code}")
        super().__init__(message)
        self.status_code = status_code


# Classes the processor records as the row's own failure. Check the live
# TIER_1_ERRORS registry first: a registered subclass still ends the run.
ROW_SCOPED_PLUGIN_ERRORS: tuple[type[Exception], ...] = (
    InterruptedError,
    PluginRetryableError,
    ConnectionError,
    TimeoutError,
    CapacityError,
    PluginContractViolation,
)


# TIER-2: telemetry-subsystem configuration/initialization failure.
# Lives in contracts/ so the engine can reference it without crossing the
# L2→L3 layer boundary; the telemetry package re-exports it for its
# internal subsystem consumers.
# TIER-2: telemetry exporter configuration/initialization failure, not audit-integrity corruption.
class TelemetryExporterError(Exception):
    """Raised when an exporter encounters a configuration or initialization error.

    This is raised during exporter setup (configure/initialization), NOT during
    handled export transport failures. Export operations report handled
    transport failures to TelemetryManager with a False return value.

    Attributes:
        exporter_name: Name of the exporter that failed
        message: Human-readable error description
    """

    def __init__(self, exporter_name: str, message: str) -> None:
        self.exporter_name = exporter_name
        self.message = message
        super().__init__(f"Exporter '{exporter_name}' failed: {message}")


# TIER-2: owned composer settlement failed before a durable result; operational
# failure outranks cancellation, independently of audit-integrity corruption.
class ComposerOwnedSettlementFailure(RuntimeError):
    """An owned settlement child failed before its outcome became durable."""

    def __init__(self) -> None:
        super().__init__("Composer owned settlement did not complete")
