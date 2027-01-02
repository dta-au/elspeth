"""Strict, audited adapters for Amazon Textract operations.

Two row-scoped adapters share one SDK-construction helper, one sanitized
error taxonomy, and one audit/telemetry discipline: ``TextractClient``
drives the asynchronous StartDocumentAnalysis/GetDocumentAnalysis pair,
and ``TextractInlineClient`` drives the synchronous AnalyzeDocument call
used by the inline (payload-store bytes) transform.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, cast

import structlog

import elspeth.contracts.errors as contract_errors
from elspeth.contracts import CallStatus, CallType, RunMode
from elspeth.contracts.audit import Call
from elspeth.contracts.call_data import HTTPCallError, RawCallPayload
from elspeth.contracts.call_mode import CallModeSession, ReplayCallEvidence
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, PluginRetryableError, TransformErrorReason
from elspeth.contracts.events import ExternalCallCompleted
from elspeth.contracts.freeze import deep_freeze, freeze_fields
from elspeth.contracts.malformed_response import (
    MalformedResponseReason,
    ResponseReason,
    ResponseRefusedReason,
    ServiceReportedFailureReason,
)
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.plugins.infrastructure.clients.base import AuditedClientBase, CallTiming, TelemetryEmitCallback
from elspeth.plugins.transforms.aws._sdk_attempts import (
    DOCUMENT_TRANSPORT_ERRORS,
    AttemptHooks,
    RepeatStopped,
    after_settlement,
    sdk_error_types,
)
from elspeth.plugins.transforms.aws.replay_sdk import require_replay_fields
from elspeth.plugins.transforms.aws.textract_result import (
    MalformedTextractResponse,
    NormalizedTextractResult,
    TextractPage,
    normalize_analyze_document_result,
    normalize_textract_pages,
    parse_textract_page,
)

if TYPE_CHECKING:
    from elspeth.contracts.audit_protocols import CallRecorder
    from elspeth.contracts.call_dispatch import PendingCall
    from elspeth.contracts.contexts import LimiterProtocol

logger = structlog.get_logger(__name__)

_RETRYABLE_CODES = frozenset(
    {
        "InternalServerError",
        "ThrottlingException",
        "ProvisionedThroughputExceededException",
        "LimitExceededException",
    }
)
_IDEMPOTENCY_MISMATCH_CODE = "IdempotentParameterMismatchException"
_MAX_ERROR_CODE_LENGTH = 128
_MAX_JOB_ID_LENGTH = 64
_MAX_NEXT_TOKEN_LENGTH = 1024
SDK_TOTAL_MAX_ATTEMPTS = 3


class _SendAttempts(threading.local):
    """Count-only observation for the S3 bucket check.

    The class attribute is the per-thread initial value, so the slot exists on
    every thread before its first ``before-send`` event fires.
    """

    count: int = 0


_send_attempts = _SendAttempts()


def _record_send_attempt(**_: Any) -> None:
    """Count one started HTTP attempt; registered on botocore's before-send event."""
    _send_attempts.count += 1


def _reset_send_attempts() -> None:
    _send_attempts.count = 0


def _observed_send_attempts() -> int:
    return max(1, _send_attempts.count)


class TextractResponseError(ValueError):
    """Raised when provider data cannot be safely retained."""

    def __init__(self, message: str = "malformed Amazon Textract response", *, category: str = "malformed_response") -> None:
        super().__init__(message)
        self.category = category


class TextractServiceError(RuntimeError):
    """Sanitized terminal SDK failure."""

    def __init__(self, *, code: str, retryable: bool) -> None:
        super().__init__("Amazon Textract request failed")
        self.code = code
        self.retryable = retryable


class TextractIdempotencyInvariantError(RuntimeError):
    """Raised when AWS reports reuse of a token with different parameters."""

    def __init__(self) -> None:
        super().__init__("Amazon Textract idempotency invariant failed")


def _replay_attempts(evidence: ReplayCallEvidence, *, operation: str) -> tuple[RawCallPayload, int]:
    retained = require_replay_fields(
        evidence.response_data, fields=("operation", "attempts", "status"), source_call_id=evidence.source_call_id
    )
    payload = retained.data
    if payload["operation"] != operation:
        raise AuditIntegrityError(f"Textract replay call {evidence.source_call_id} lacks {operation} evidence")
    attempts = payload["attempts"]
    refusal = payload["status"] == "rate_limiter_refusal"
    if type(attempts) is not int or attempts < 0 or (attempts == 0) != refusal:
        raise AuditIntegrityError(f"Textract replay call {evidence.source_call_id} has invalid attempts")
    if refusal and (
        set(payload) != {"operation", "status", "attempts"}
        or evidence.status is not CallStatus.ERROR
        or evidence.latency_ms is not None
        or evidence.limiter_wait_ms is None
    ):
        raise AuditIntegrityError(f"Textract replay call {evidence.source_call_id} has contradictory no-send evidence")
    return retained, attempts


def _transport_retry(code: str) -> PluginRetryableError:
    return PluginRetryableError(f"Amazon Textract document transport failure: {code}", retryable=True)


def _document_transport_failure(
    operation: str, error: TimeoutError | ConnectionError, attempts: int
) -> tuple[PluginRetryableError, RawCallPayload, RawCallPayload]:
    """Native transport exceptions retry the whole row, even during polling.

    Keep these distinct from botocore service errors, which the poll loop
    retries in place. Only the verified document transform owns the flight.
    """
    code = "timeout" if isinstance(error, TimeoutError) else "connection"
    response = RawCallPayload({"operation": operation, "status": "transport_error", "attempts": attempts})
    failure = RawCallPayload({"type": "transport_error", "code": code, "retryable": True})
    return _transport_retry(code), response, failure


def _replay_error(evidence: ReplayCallEvidence, *, operation: str, inline: bool = False) -> Exception:
    retained, attempts = _replay_attempts(evidence, operation=operation)
    payload = retained.data
    if attempts == 0:
        if evidence.error_data is None or "retryable" in evidence.error_data:
            raise AuditIntegrityError(f"Textract replay call {evidence.source_call_id} lacks a retained HTTP limiter refusal")
        return LimiterWaitExceeded.from_audit_dict(evidence.error_data)
    error = require_replay_fields(evidence.error_data, fields=("type", "retryable"), source_call_id=evidence.source_call_id).data
    status = payload["status"]
    if operation in ("get_document_analysis", "analyze_document") and (
        set(payload) != {"status", "attempts", "operation"} or "reason" in error
    ):
        raise AuditIntegrityError(f"Textract replay call {evidence.source_call_id} lacks retained semantic evidence")
    if evidence.status is not CallStatus.ERROR or error["type"] != status:
        raise AuditIntegrityError(f"Textract replay call {evidence.source_call_id} has contradictory error evidence")
    if status == "transport_error":
        if (
            inline
            or operation not in ("start_document_analysis", "get_document_analysis")
            or set(payload) != {"operation", "status", "attempts"}
            or set(error) != {"type", "code", "retryable"}
            or type(error["code"]) is not str
            or error["code"] not in ("timeout", "connection")
            or error["retryable"] is not True
        ):
            raise AuditIntegrityError(f"Textract replay call {evidence.source_call_id} has invalid document transport evidence")
        return _transport_retry(error["code"])
    if status in ("malformed_response", "response_too_large") and error["retryable"] is False:
        message = (
            "Amazon Textract response exceeded the maximum response size"
            if status == "response_too_large"
            else "malformed Amazon Textract response"
        )
        return TextractResponseError(message, category=status)
    if status == "idempotency_invariant" and not inline:
        code = error["code"] if "code" in error else None
        retryable = error["retryable"]
        if type(code) is str and code == _IDEMPOTENCY_MISMATCH_CODE and retryable is False:
            return TextractIdempotencyInvariantError()
    if status == "service_error":
        code = error["code"] if "code" in error else None
        retryable = error["retryable"]
        if type(code) is str and 1 <= len(code) <= _MAX_ERROR_CODE_LENGTH and type(retryable) is bool:
            return TextractServiceError(code=code, retryable=retryable)
    raise AuditIntegrityError(f"Textract replay call {evidence.source_call_id} has incomplete error evidence")


@dataclass(frozen=True, slots=True)
class StartAnalysisReceipt:
    job_id: str


@dataclass(frozen=True, slots=True)
class AnalysisResultPage:
    semantic_response: Mapping[str, Any]
    next_token: str | None

    def __post_init__(self) -> None:
        # Retained provider data: it is audited, size-bounded, and re-read by
        # the polling loop, so it must not change after construction.
        # ``get_document_analysis`` already passes the ``deep_freeze``d form
        # from ``_bounded_semantic_response``, so on the production path this
        # guard re-walks an already-frozen mapping; it is stated for the
        # constructors that do NOT pre-freeze (test doubles pass live dicts).
        freeze_fields(self, "semantic_response")


@dataclass(frozen=True, slots=True)
class InlineAnalysisResult:
    """One frozen semantic AnalyzeDocument response plus its SDK attempt count.

    ``sdk_attempts`` surfaces how many billable HTTP attempts botocore made
    for this logical call — AnalyzeDocument has no idempotency token, so
    every attempt may bill.
    """

    semantic_response: Mapping[str, Any]
    sdk_attempts: int

    def __post_init__(self) -> None:
        # Same contract as ``AnalysisResultPage.semantic_response``:
        # ``analyze_document`` passes the already-``deep_freeze``d form, so
        # this guard covers the non-production constructors.
        freeze_fields(self, "semantic_response")


@dataclass(frozen=True, slots=True)
class TextractVerdict:
    """One semantic decision shared by call recording and the transform."""

    normalized: NormalizedTextractResult | None = None
    row_error: TransformErrorReason | None = None
    reason: ResponseReason | None = None
    aggregate: bool = False

    def error_payload(self, prior_ids: Sequence[str]) -> RawCallPayload | None:
        if self.row_error is None:
            return None
        if type(self.reason) is MalformedResponseReason:
            family = "malformed_response"
        elif type(self.reason) is ResponseRefusedReason:
            family = "response_refused"
        elif type(self.reason) is ServiceReportedFailureReason:
            if self.reason is ServiceReportedFailureReason.JOB_FAILED:
                return RawCallPayload({"type": "service_error", "code": "unknown", "retryable": False})
            family = "service_reported_failure"
        else:
            raise ValueError("Missing Textract response classification")
        # Landscape assigns the current row's own id inside record_call.
        # The current call plus the ordered preceding page ids cover the graph.
        scope = {"prior_page_call_ids": tuple(prior_ids), "includes_current_call": True} if self.aggregate else {}
        return RawCallPayload({"type": family, "reason": self.reason.value, "retryable": False, **scope})


@dataclass(frozen=True, slots=True)
class ParsedAnalysisPage(AnalysisResultPage):
    verdict: TextractVerdict


@dataclass(frozen=True, slots=True)
class ParsedInlineResult(InlineAnalysisResult):
    verdict: TextractVerdict


def _invalid_result(error: MalformedTextractResponse, reason: MalformedResponseReason, *, aggregate: bool = False) -> TextractVerdict:
    return TextractVerdict(
        row_error={"reason": error.category, "error_type": "result_validation"},
        reason=reason if error.category == "malformed_response" else ResponseRefusedReason.RESULT_LIMIT,
        aggregate=aggregate,
    )


def admit_inline(
    result: InlineAnalysisResult, *, feature_types: tuple[str, ...], max_blocks: int, max_result_bytes: int
) -> TextractVerdict:
    try:
        normalized = normalize_analyze_document_result(
            response=result.semantic_response, feature_types=feature_types, max_blocks=max_blocks, max_result_bytes=max_result_bytes
        )
    except MalformedTextractResponse as exc:
        return _invalid_result(exc, MalformedResponseReason.RESULT_INLINE)
    if normalized.page_count != 1:
        return TextractVerdict(
            row_error={"reason": "validation_failed", "error_type": "page_count", "expected": "1", "actual": str(normalized.page_count)},
            reason=ResponseRefusedReason.PAGE_COUNT,
        )
    return TextractVerdict(normalized=normalized)


@dataclass(slots=True, kw_only=True)
class TextractPoll:
    """A single job's bounded pages and the audit identities of accepted continuations."""

    feature_types: tuple[str, ...]
    s3_version: str | None
    max_blocks: int
    max_result_bytes: int
    max_result_pages: int
    pages: list[TextractPage] = field(default_factory=list, init=False)
    tokens: set[str] = field(default_factory=set, init=False)
    call_ids: list[str] = field(default_factory=list, init=False)
    source_ids: list[str] = field(default_factory=list, init=False)
    result_bytes: int = field(default=0, init=False)
    blocks: int = field(default=0, init=False)

    def admit(self, page: AnalysisResultPage, *, job_id: str) -> TextractVerdict:
        data = page.semantic_response
        invalid = MalformedResponseReason.RESULT_PAGE
        limit = ResponseRefusedReason.RESULT_LIMIT
        if "JobStatus" not in data or type(data["JobStatus"]) is not str:
            return TextractVerdict(row_error={"reason": "malformed_response", "error_type": "job_status"}, reason=invalid)
        status = data["JobStatus"]
        token = page.next_token
        if status == "IN_PROGRESS":
            if token is not None:
                return TextractVerdict(row_error={"reason": "malformed_response", "error_type": "premature_next_token"}, reason=invalid)
            return TextractVerdict()
        if status == "FAILED":
            return TextractVerdict(row_error={"reason": "analysis_failed"}, reason=ServiceReportedFailureReason.JOB_FAILED)
        if status == "PARTIAL_SUCCESS":
            return TextractVerdict(row_error={"reason": "partial_success"}, reason=ServiceReportedFailureReason.PARTIAL_SUCCESS)
        if status != "SUCCEEDED":
            return TextractVerdict(row_error={"reason": "malformed_response", "error_type": "unknown_status"}, reason=invalid)
        self.result_bytes += len(canonical_json(data).encode("utf-8"))
        if self.result_bytes > self.max_result_bytes:
            return TextractVerdict(row_error={"reason": "result_too_large"}, reason=limit, aggregate=bool(self.pages))
        if "Blocks" not in data or type(data["Blocks"]) not in (list, tuple):
            return TextractVerdict(row_error={"reason": "malformed_response", "error_type": "blocks"}, reason=invalid)
        self.blocks += len(data["Blocks"])
        if self.blocks > self.max_blocks:
            return TextractVerdict(row_error={"reason": "too_many_blocks"}, reason=limit, aggregate=bool(self.pages))
        try:
            parsed = parse_textract_page(data, index=len(self.pages), max_blocks=self.max_blocks)
        except MalformedTextractResponse as exc:
            return _invalid_result(exc, invalid)
        if token is not None:
            if token in self.tokens:
                return TextractVerdict(row_error={"reason": "pagination_cycle"}, reason=invalid)
            if len(self.pages) + 1 >= self.max_result_pages:
                return TextractVerdict(row_error={"reason": "pagination_limit_exceeded"}, reason=limit)
            self.tokens.add(token)
            self.pages.append(parsed)
            return TextractVerdict()
        try:
            normalized = normalize_textract_pages(
                (*self.pages, parsed),
                job_id=job_id,
                feature_types=self.feature_types,
                s3_version=self.s3_version,
                max_result_bytes=self.max_result_bytes,
            )
        except MalformedTextractResponse as exc:
            return _invalid_result(exc, MalformedResponseReason.RESULT_AGGREGATE, aggregate=True)
        return TextractVerdict(normalized=normalized)


@dataclass(frozen=True, slots=True)
class _SemanticOutcome:
    verdict: TextractVerdict | None
    response: RawCallPayload
    error: RawCallPayload | None
    failure: Exception | None

    @property
    def status(self) -> CallStatus:
        return CallStatus.SUCCESS if self.error is None else CallStatus.ERROR


def _classify(
    response: RawCallPayload,
    parse: Callable[[], TextractVerdict],
    *,
    poll: TextractPoll | None = None,
    replay: ReplayCallEvidence | None = None,
) -> _SemanticOutcome:
    try:
        verdict = parse()
        error = verdict.error_payload(poll.call_ids if poll else ())
    except Exception as exc:
        return _SemanticOutcome(
            None,
            RawCallPayload({**response.data, "status": "classifier_failed"}),
            RawCallPayload({"type": type(exc).__name__, "reason": MalformedResponseReason.CLASSIFIER_FAILED.value, "retryable": False}),
            exc,
        )
    status = "success" if error is None else error.data["type"]
    classified = _SemanticOutcome(verdict, RawCallPayload({**response.data, "status": status}), error, None)
    if replay is not None:
        expected = verdict.error_payload(poll.source_ids if poll else ())
        if (
            replay.status is not classified.status
            or response.data["status"] != status
            or canonical_json(replay.error_data) != canonical_json(None if expected is None else expected.to_dict())
        ):
            raise AuditIntegrityError(f"Textract replay call {replay.source_call_id} has contradictory semantic evidence")
    return classified


class TextractSDKClient(Protocol):
    """SDK operations used by the asynchronous document-analysis plugin."""

    def start_document_analysis(self, **kwargs: Any) -> object: ...

    def get_document_analysis(self, **kwargs: Any) -> object: ...

    def close(self) -> None: ...


class TextractSyncSDKClient(Protocol):
    """SDK operations used by the synchronous inline-analysis plugin."""

    def analyze_document(self, **kwargs: Any) -> object: ...

    def close(self) -> None: ...


@trust_boundary(
    tier=3,
    source="botocore Amazon Textract response envelope (externally derived)",
    source_param="value",
    suppresses=("R5",),
    invariant="raises TextractResponseError unless value is a Mapping whose every key is a str; never coerces or defaults",
    test_ref="tests/unit/plugins/transforms/aws/test_textract_client.py::test_mapping_boundary_rejects_non_mapping_and_non_string_keys",
    test_fingerprint="4ecbd9d50a771b063f92e0cd9bd8a08c899c08c98d51ddcdcba0006cd1380151",
)
def _mapping(value: object) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not all(type(key) is str for key in value):
        raise TextractResponseError
    return value


def _bounded_string(value: object, *, maximum: int) -> str:
    if type(value) is not str or not 1 <= len(value) <= maximum:
        raise TextractResponseError
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise TextractResponseError from error
    return value


def _parse_response_metadata(response: Mapping[str, Any]) -> tuple[object, int]:
    """Read the attempt count before validating the optional request ID.

    botocore attaches ``ResponseMetadata`` to every real response; a fake that
    omits it counts as one attempt with no request id. Its two optional members
    are read by presence — a present-but-malformed member fails closed rather
    than defaulting.
    """
    if "ResponseMetadata" not in response:
        return None, 1
    metadata = _mapping(response["ResponseMetadata"])
    retry_attempts: object = metadata["RetryAttempts"] if "RetryAttempts" in metadata else 0
    if type(retry_attempts) is not int or not 0 <= retry_attempts <= 10:
        raise TextractResponseError
    request_id = metadata["RequestId"] if "RequestId" in metadata else None
    return request_id, retry_attempts + 1


def _request_id_present(request_id: object) -> bool:
    if request_id is not None and (type(request_id) is not str or not 1 <= len(request_id) <= 256):
        raise TextractResponseError
    return request_id is not None


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _query_request(queries: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Project the plugins' config-derived query mappings onto the SDK request shape.

    ``queries`` is Tier-2: both Textract plugins build every entry from a
    validated ``TextractQueryConfig`` with all three keys present (``alias``
    is ``None`` and ``pages`` is empty when unset), so the keys are read
    directly and only the values are re-asserted before they reach the wire.
    """
    result: list[Mapping[str, Any]] = []
    for query in queries:
        text = query["text"]
        alias = query["alias"]
        pages = query["pages"]
        if type(text) is not str or not text:
            raise ValueError("Textract query text must be a non-empty string")
        if alias is not None and (type(alias) is not str or not alias):
            raise ValueError("Textract query alias must be a non-empty string when set")
        if type(pages) not in (list, tuple):
            raise ValueError("Textract query pages must be a list or tuple")
        if any(type(page) is not str or not page for page in pages):
            raise ValueError("Textract query page selectors must be non-empty strings")
        request: dict[str, Any] = {"Text": text}
        if alias is not None:
            request["Alias"] = alias
        if pages:
            request["Pages"] = list(pages)
        result.append(request)
    return result


@trust_boundary(
    tier=3,
    source="botocore exception raised by an Amazon Textract SDK call (externally derived)",
    source_param="error",
    suppresses=("R1", "R5"),
    invariant=(
        "returns a sanitized (code, retryable, attempts, idempotency_mismatch) tuple for every botocore exception; "
        "HTTP 429 is retryable even without a valid error code. Unknown exception classes are non-retryable."
    ),
    non_raising=True,
)
def _provider_error(error: Exception, *, observed_attempts: int) -> tuple[str, bool, int, bool]:
    """Classify one botocore exception into ELSPETH's sanitized error taxonomy.

    The exception's ``response`` envelope is vendor data: every member is read
    once, bounded, and re-asserted before it becomes part of the audit record.
    """
    from botocore.exceptions import ClientError, HTTPClientError
    from botocore.exceptions import ConnectionError as BotocoreConnectionError

    # botocore's standard retry mode retries exactly these two families
    # (TransientRetryableChecker), so they are transport failures whose every
    # started HTTP attempt was observed by the before-send hook.
    if isinstance(error, (BotocoreConnectionError, HTTPClientError)):
        return "transport_error", True, observed_attempts, False
    if not isinstance(error, ClientError):
        return "botocore_error", False, observed_attempts, False

    error_data = error.response.get("Error")
    code = "unknown"
    if isinstance(error_data, Mapping):
        raw_code = error_data.get("Code")
        if type(raw_code) is str and raw_code:
            candidate = raw_code[:_MAX_ERROR_CODE_LENGTH]
            # Only a Unicode scalar sequence can identify a service error in the audit record.
            if not any("\ud800" <= char <= "\udfff" for char in candidate):
                code = candidate
    attempts = 1
    response_metadata = error.response.get("ResponseMetadata")
    if isinstance(response_metadata, Mapping):
        raw_retries = response_metadata.get("RetryAttempts", 0)
        if type(raw_retries) is int and 0 <= raw_retries <= 10:
            attempts = raw_retries + 1
        status = response_metadata.get("HTTPStatusCode")
        if type(status) is int and status == 429:
            return code, True, attempts, False
    return code, code in _RETRYABLE_CODES, attempts, code == _IDEMPOTENCY_MISMATCH_CODE


_hooks = AttemptHooks(_provider_error)


def _textract_provider_exception_types() -> tuple[type[Exception], ...]:
    return (*sdk_error_types(), RepeatStopped)


def build_textract_sdk_client(
    *,
    region: str,
    aws_access_key_id: str | None,
    aws_secret_access_key: str | None,
    aws_session_token: str | None,
    read_timeout: float = 30.0,
) -> TextractSDKClient:
    """Build one shared SDK client with botocore as the sole retry owner."""
    import boto3
    from botocore.config import Config

    kwargs: dict[str, Any] = {
        "region_name": region,
        "config": Config(
            connect_timeout=10,
            read_timeout=read_timeout,
            retries={"mode": "standard", "total_max_attempts": SDK_TOTAL_MAX_ATTEMPTS},
        ),
    }
    if aws_access_key_id is not None:
        if aws_secret_access_key is None:
            raise ValueError("explicit AWS access and secret credentials must be provided together")
        kwargs["aws_access_key_id"] = aws_access_key_id
        kwargs["aws_secret_access_key"] = aws_secret_access_key
        if aws_session_token is not None:
            kwargs["aws_session_token"] = aws_session_token
    client = boto3.client("textract", **kwargs)
    _hooks.register(client.meta.events.register, "textract")
    return cast("TextractSDKClient", client)


def build_textract_sync_sdk_client(
    *,
    region: str,
    aws_access_key_id: str | None,
    aws_secret_access_key: str | None,
    aws_session_token: str | None,
    read_timeout: float,
) -> TextractSyncSDKClient:
    """Build the shared SDK client typed for synchronous AnalyzeDocument use.

    The one boto3 Textract client implements both operation surfaces; the two
    protocols exist so each plugin depends only on the operations it calls.
    """
    return cast(
        "TextractSyncSDKClient",
        build_textract_sdk_client(
            region=region,
            aws_access_key_id=aws_access_key_id,
            aws_secret_access_key=aws_secret_access_key,
            aws_session_token=aws_session_token,
            read_timeout=read_timeout,
        ),
    )


class _TextractAuditedClient(AuditedClientBase):
    """Shared audit/telemetry discipline for row-scoped Textract adapters."""

    def __init__(
        self,
        execution: CallRecorder,
        state_id: str,
        run_id: str,
        telemetry_emit: TelemetryEmitCallback,
        *,
        region: str,
        max_response_bytes: int,
        limiter: LimiterProtocol | None = None,
        token_id: str | None = None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        call_mode_session: CallModeSession | None = None,
    ) -> None:
        super().__init__(
            execution, state_id, run_id, telemetry_emit, limiter=limiter, token_id=token_id, member_token=member_token, work_item=work_item
        )
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        self._region = region
        self._max_response_bytes = max_response_bytes
        self._call_mode_session = call_mode_session

    def _replay_evidence(
        self,
        *,
        call_index: int,
        request_payload: RawCallPayload,
        operation: str,
        lookup_request: RawCallPayload | None = None,
    ) -> ReplayCallEvidence | None:
        session = self._call_mode_session
        if session is None or session.mode is not RunMode.REPLAY:
            return None
        evidence = session.replay_call(
            call_type=CallType.HTTP,
            request_data=request_payload.to_dict() if lookup_request is None else lookup_request.to_dict(),
            current_state_id=self._state_id,
            current_operation_id=self._operation_id,
            current_call_index=call_index,
        )
        return evidence

    @staticmethod
    def _effect(request_payload: RawCallPayload) -> CallEffect:
        return CallEffect.READS if request_payload.data["operation"] == "get_document_analysis" else CallEffect.PAID

    def _prepare_dispatch(
        self,
        *,
        call_index: int,
        request_payload: RawCallPayload,
        telemetry_request: RawCallPayload,
        lookup_request: RawCallPayload | None = None,
    ) -> CallTiming:
        """Check the source request before waiting, then admit one SDK invocation."""
        session = self._call_mode_session
        if session is not None and session.mode is RunMode.VERIFY:
            session.admit_verify_call(
                call_type=CallType.HTTP,
                request_data=request_payload.to_dict() if lookup_request is None else lookup_request.to_dict(),
                current_state_id=self._state_id,
                current_operation_id=self._operation_id,
                current_call_index=call_index,
            )
        timing = CallTiming()
        try:
            self._acquire_rate_limit(timing=timing)
        except LimiterWaitExceeded as refusal:
            # No SDK invocation took place. A prior submit or poll on this
            # worker owns its own before-send count and its own audit record.
            response = RawCallPayload({"operation": request_payload.data["operation"], "status": "rate_limiter_refusal", "attempts": 0})
            self._record_mode_outcome(
                call_index=call_index,
                request_payload=request_payload,
                response_payload=response,
                error_payload=HTTPCallError.from_limiter_refusal(refusal),
                status=CallStatus.ERROR,
                timing=timing,
                telemetry_request=telemetry_request,
                telemetry_response=response,
                lookup_request=lookup_request,
            )
            raise
        return timing

    def _record_mode_outcome(
        self,
        *,
        call_index: int,
        request_payload: RawCallPayload,
        response_payload: RawCallPayload,
        error_payload: RawCallPayload | HTTPCallError | None,
        status: CallStatus,
        timing: CallTiming,
        telemetry_request: RawCallPayload,
        telemetry_response: RawCallPayload,
        pending: PendingCall | None = None,
        replay_evidence: ReplayCallEvidence | None = None,
        lookup_request: RawCallPayload | None = None,
        classifier_failure: Exception | None = None,
        poll_page: tuple[TextractPoll, ParsedAnalysisPage] | None = None,
    ) -> Call:
        call = self._record_call(
            pending=pending,
            effect_class=self._effect(request_payload),
            call_index=call_index,
            call_type=CallType.HTTP,
            status=status,
            request_data=request_payload,
            response_data=response_payload,
            error=error_payload,
            latency_ms=timing.latency_ms,
            limiter_wait_ms=timing.limiter_wait_ms,
            source_call_id=None if replay_evidence is None else replay_evidence.source_call_id,
        )
        # Once the row is durable, verification or telemetry must not replace
        # an unexpected classifier exception. Audit write failures still win.
        session = self._call_mode_session
        try:
            if session is not None and session.mode is RunMode.VERIFY:
                # The persisted row links this run's calls. Compare the same
                # logical pages using the source run's parent-local identities.
                comparison_error = error_payload
                if poll_page is not None:
                    poll, page = poll_page
                    if page.verdict.aggregate:
                        comparison_error = page.verdict.error_payload(poll.source_ids)
                decision = session.verify_call(
                    call_type=CallType.HTTP,
                    request_data=request_payload.to_dict() if lookup_request is None else lookup_request.to_dict(),
                    current_state_id=self._state_id,
                    current_operation_id=self._operation_id,
                    current_call_index=call_index,
                    current_call_id=call.call_id,
                    live_status=status,
                    live_response_data=response_payload.to_dict(),
                    live_error_data=None if comparison_error is None else comparison_error.to_dict(),
                )
                if poll_page is not None and page.next_token is not None and status is CallStatus.SUCCESS:
                    if decision.source_call_id is None:
                        raise AuditIntegrityError("Textract continuation verification has no source call")
                    poll.source_ids.append(decision.source_call_id)
            self._emit_after_audit(
                status=status,
                timing=timing,
                request_payload=request_payload,
                response_payload=response_payload,
                telemetry_request=telemetry_request,
                telemetry_response=telemetry_response,
            )
        except Exception as secondary:
            if classifier_failure is None:
                raise
            if classifier_failure.__cause__ is None:
                classifier_failure.__cause__ = secondary
            else:
                classifier_failure.add_note(f"Secondary failure after audit: {type(secondary).__name__}")
        if classifier_failure is not None:
            if replay_evidence is not None:
                raise AuditIntegrityError(
                    f"Textract replay call {replay_evidence.source_call_id} classifier_failed"
                ) from classifier_failure
            raise classifier_failure
        return call

    def _finish_replay(
        self,
        *,
        evidence: ReplayCallEvidence,
        call_index: int,
        request_payload: RawCallPayload,
        telemetry_request: RawCallPayload,
        operation: str,
        lookup_request: RawCallPayload | None = None,
        classified: _SemanticOutcome | None = None,
    ) -> Call:
        payload = evidence.response_data
        if payload is None:
            raise AuditIntegrityError(f"Textract replay call {evidence.source_call_id} has no response")
        response_payload = RawCallPayload(payload)
        error_payload = None if evidence.error_data is None else RawCallPayload(evidence.error_data)
        status = evidence.status
        if classified is not None:
            status = classified.status
            response_payload = classified.response
            error_payload = classified.error
        telemetry_response = RawCallPayload(
            {"operation": operation, "status": response_payload.data["status"], "attempts": payload["attempts"]}
        )
        return self._record_mode_outcome(
            call_index=call_index,
            request_payload=request_payload,
            response_payload=response_payload,
            error_payload=error_payload,
            status=status,
            timing=CallTiming(latency_ms=evidence.latency_ms, limiter_wait_ms=evidence.limiter_wait_ms),
            replay_evidence=evidence,
            lookup_request=lookup_request,
            telemetry_request=telemetry_request,
            telemetry_response=telemetry_response,
            classifier_failure=None if classified is None else classified.failure,
        )

    def _bounded_semantic_response(
        self,
        response: Mapping[str, Any],
        *,
        exclude: frozenset[str],
    ) -> tuple[dict[str, Any], Mapping[str, Any]]:
        """Return the size-bounded semantic response and its frozen form."""
        semantic = {key: value for key, value in response.items() if key not in exclude}
        try:
            semantic_size = len(canonical_json(semantic).encode("utf-8"))
        except (TypeError, ValueError, RecursionError, UnicodeError) as error:
            raise TextractResponseError from error
        if semantic_size > self._max_response_bytes:
            raise TextractResponseError(
                "Amazon Textract response exceeded the maximum response size",
                category="response_too_large",
            )
        try:
            frozen = cast("Mapping[str, Any]", deep_freeze(semantic))
        except (TypeError, ValueError, RecursionError, UnicodeError) as error:
            raise TextractResponseError from error
        return semantic, frozen

    def _emit_after_audit(
        self,
        *,
        status: CallStatus,
        timing: CallTiming,
        request_payload: RawCallPayload,
        response_payload: RawCallPayload,
        telemetry_request: RawCallPayload,
        telemetry_response: RawCallPayload,
    ) -> None:
        # Event construction — hashing and payload conversion included —
        # happens BEFORE the try: a failure there is a first-party bug and
        # crashes without entering the best-effort containment below, which
        # wraps only the callback delivery.
        event = ExternalCallCompleted(
            timestamp=datetime.now(UTC),
            run_id=self._run_id,
            call_type=CallType.HTTP,
            provider="aws-textract",
            status=status,
            latency_ms=timing.latency_ms,
            limiter_wait_ms=timing.limiter_wait_ms,
            state_id=self._telemetry_state_id(),
            token_id=self._telemetry_token_id(),
            request_hash=stable_hash(request_payload.to_dict()),
            response_hash=stable_hash(response_payload.to_dict()),
            request_payload=telemetry_request,
            response_payload=telemetry_response,
            token_usage=None,
        )
        try:
            self._telemetry_emit(event)
        except contract_errors.TIER_1_ERRORS:
            raise
        except (TypeError, AttributeError, KeyError, NameError):
            raise
        except Exception as error:
            logger.warning(
                "telemetry_emit_failed",
                error_type=type(error).__name__,
                run_id=self._run_id,
                state_id=self._telemetry_state_id(),
                call_type="aws_textract",
                exc_info=True,
            )


class TextractClient(_TextractAuditedClient):
    """Row-scoped audited wrapper around one shared asynchronous Textract SDK client."""

    def __init__(
        self,
        execution: CallRecorder,
        state_id: str,
        run_id: str,
        telemetry_emit: TelemetryEmitCallback,
        *,
        region: str,
        sdk_client: TextractSDKClient,
        max_response_bytes: int,
        limiter: LimiterProtocol | None = None,
        token_id: str | None = None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        call_mode_session: CallModeSession | None = None,
    ) -> None:
        super().__init__(
            execution,
            state_id,
            run_id,
            telemetry_emit,
            region=region,
            max_response_bytes=max_response_bytes,
            limiter=limiter,
            token_id=token_id,
            member_token=member_token,
            work_item=work_item,
            call_mode_session=call_mode_session,
        )
        self._sdk_client = sdk_client
        # Parent-local index of this adapter's latest call. A row state's
        # Textract calls are sequential on one worker thread, so the next
        # call takes the following index; replay uses it to ask the archive
        # whether the source run made that call.
        self._last_call_index: int | None = None
        # Verify mode: the source run's provider-generated job id, pinned at
        # the row's first poll so every later poll must name the same job.
        self._source_job_id: str | None = None

    def start_document_analysis(
        self,
        *,
        bucket: str,
        key: str,
        version: str | None,
        feature_types: tuple[str, ...],
        queries: Sequence[Mapping[str, Any]],
        client_request_token: str,
        audit_identity: Mapping[str, str] | None = None,
        source_client_request_token_fingerprint: str | None = None,
    ) -> StartAnalysisReceipt:
        # ``audit_identity`` substitutes the operator-safe location identity
        # (e.g. {"profile": alias, "key": relative_key}) for the literal
        # bucket/key pair in the persisted call record; the SDK request itself
        # always uses the real bucket and executable key.
        canonical_features = tuple(sorted(feature_types))
        query_requests = _query_request(queries)
        s3_object: dict[str, str] = {"Bucket": bucket, "Name": key}
        if version is not None:
            s3_object["Version"] = version
        sdk_request: dict[str, Any] = {
            "DocumentLocation": {"S3Object": s3_object},
            "FeatureTypes": list(canonical_features),
            "ClientRequestToken": client_request_token,
        }
        if query_requests:
            sdk_request["QueriesConfig"] = {"Queries": query_requests}

        call_index = self._next_call_index()
        self._last_call_index = call_index
        location_identity: Mapping[str, str | None] = {"bucket": bucket, "key": key} if audit_identity is None else dict(audit_identity)
        request_payload = RawCallPayload(
            {
                "operation": "start_document_analysis",
                "region": self._region,
                **location_identity,
                "version": version,
                "feature_types": canonical_features,
                "queries": query_requests,
                "client_request_token_fingerprint": _fingerprint(client_request_token),
            }
        )
        telemetry_request = RawCallPayload(
            {
                "operation": "start_document_analysis",
                "region": self._region,
                "feature_count": len(canonical_features),
                "query_count": len(query_requests),
            }
        )
        lookup_request: RawCallPayload | None = None
        if self._call_mode_session is not None:
            if (
                type(source_client_request_token_fingerprint) is not str
                or len(source_client_request_token_fingerprint) != 64
                or any(char not in "0123456789abcdef" for char in source_client_request_token_fingerprint)
            ):
                raise AuditIntegrityError("Textract replay/verify requires the source-run client token fingerprint")
            source_request = request_payload.to_dict()
            source_request["client_request_token_fingerprint"] = source_client_request_token_fingerprint
            lookup_request = RawCallPayload(source_request)
        replay = self._replay_evidence(
            call_index=call_index,
            request_payload=request_payload,
            operation="start_document_analysis",
            lookup_request=lookup_request,
        )
        if replay is not None:
            retained, _attempts = _replay_attempts(replay, operation="start_document_analysis")
            payload = retained.data
            if replay.status is CallStatus.ERROR:
                replay_error = _replay_error(replay, operation="start_document_analysis")
                self._finish_replay(
                    evidence=replay,
                    call_index=call_index,
                    request_payload=request_payload,
                    telemetry_request=telemetry_request,
                    operation="start_document_analysis",
                    lookup_request=lookup_request,
                )
                raise replay_error
            payload = require_replay_fields(payload, fields=("job_id", "request_id_present"), source_call_id=replay.source_call_id).data
            job_id = payload["job_id"]
            if (
                replay.status is not CallStatus.SUCCESS
                or payload["status"] != "success"
                or type(payload["request_id_present"]) is not bool
                or type(job_id) is not str
                or not 1 <= len(job_id) <= _MAX_JOB_ID_LENGTH
                or replay.error_data is not None
            ):
                raise AuditIntegrityError(f"Textract replay call {replay.source_call_id} has incomplete start receipt")
            self._finish_replay(
                evidence=replay,
                call_index=call_index,
                request_payload=request_payload,
                telemetry_request=telemetry_request,
                operation="start_document_analysis",
                lookup_request=lookup_request,
            )
            return StartAnalysisReceipt(job_id=job_id)
        timing = self._prepare_dispatch(
            call_index=call_index,
            request_payload=request_payload,
            telemetry_request=telemetry_request,
            lookup_request=lookup_request,
        )
        terminal_error: Exception | None = None
        attempts = 1
        pending = None
        invocation = _hooks.invocation(self._limiter)
        try:
            send = self._sdk_client.start_document_analysis
            pending = self._begin_call(
                call_index=call_index, call_type=CallType.HTTP, request_data=request_payload, effect_class=self._effect(request_payload)
            )
            with invocation.provider_call(timing):
                raw_response = send(**sdk_request)
            response = _mapping(raw_response)
            request_id, attempts = _parse_response_metadata(response)
            request_id_present = _request_id_present(request_id)
            if "JobId" not in response:
                raise TextractResponseError
            job_id = _bounded_string(response["JobId"], maximum=_MAX_JOB_ID_LENGTH)
            receipt: StartAnalysisReceipt | None = StartAnalysisReceipt(job_id=job_id)
            response_payload = RawCallPayload(
                {
                    "operation": "start_document_analysis",
                    "status": "success",
                    "job_id": job_id,
                    "request_id_present": request_id_present,
                    "attempts": attempts,
                }
            )
            call_status = CallStatus.SUCCESS
            error_payload = None
        except TextractResponseError as error:
            terminal_error = error
            receipt = None
            response_payload = RawCallPayload({"operation": "start_document_analysis", "status": error.category, "attempts": attempts})
            call_status = CallStatus.ERROR
            error_payload = RawCallPayload({"type": error.category, "retryable": False})
        except _textract_provider_exception_types() as error:
            code, retryable, attempts, idempotency_mismatch = invocation.failure(error)
            receipt = None
            if idempotency_mismatch:
                terminal_error = TextractIdempotencyInvariantError()
                error_type = "idempotency_invariant"
            else:
                terminal_error = TextractServiceError(code=code, retryable=retryable)
                error_type = "service_error"
            terminal_error = after_settlement(error, terminal_error, document=True)
            response_payload = RawCallPayload({"operation": "start_document_analysis", "status": error_type, "attempts": attempts})
            call_status = CallStatus.ERROR
            error_payload = RawCallPayload({"type": error_type, "code": code, "retryable": retryable})
        except DOCUMENT_TRANSPORT_ERRORS as error:
            receipt = None
            attempts = max(1, invocation.count)
            terminal_error, response_payload, error_payload = _document_transport_failure("start_document_analysis", error, attempts)
            call_status = CallStatus.ERROR

        telemetry_response = RawCallPayload(
            {
                "operation": "start_document_analysis",
                "status": response_payload.to_dict()["status"],
                "attempts": attempts,
            }
        )
        self._record_mode_outcome(
            pending=pending,
            call_index=call_index,
            status=call_status,
            request_payload=request_payload,
            response_payload=response_payload,
            error_payload=error_payload,
            timing=timing,
            lookup_request=lookup_request,
            telemetry_request=telemetry_request,
            telemetry_response=telemetry_response,
        )
        if terminal_error is not None:
            raise terminal_error
        assert receipt is not None
        return receipt

    @staticmethod
    def _poll_request_payload(*, job_id: str, next_token: str | None) -> RawCallPayload:
        return RawCallPayload(
            {
                "operation": "get_document_analysis",
                "job_id": job_id,
                "next_token_present": next_token is not None,
                "next_token_fingerprint": None if next_token is None else _fingerprint(next_token),
                "max_results": 1000,
            }
        )

    def source_has_next_poll(self, *, job_id: str, next_token: str | None) -> bool:
        """Replay only: whether the source run made this poll as the row's next call.

        The source run ended its poll loop on a wall-clock deadline (or a
        shutdown); replay answers each poll at once, so the clock cannot
        reproduce that decision. The archive can: the replayed job id and
        page tokens are the source run's, so the next poll's request is
        exactly the one the source would have recorded at the next index.
        """
        session = self._call_mode_session
        if session is None or session.mode is not RunMode.REPLAY:
            raise contract_errors.FrameworkBugError("Textract source poll lookup is replay-only")
        if self._last_call_index is None:
            raise contract_errors.FrameworkBugError("Textract source poll lookup before the start call")
        return session.has_source_call(
            call_type=CallType.HTTP,
            request_data=self._poll_request_payload(job_id=job_id, next_token=next_token).to_dict(),
            current_state_id=self._state_id,
            current_operation_id=self._operation_id,
            current_call_index=self._last_call_index + 1,
        )

    def _verify_poll_lookup(self, *, call_index: int, request_payload: RawCallPayload) -> RawCallPayload:
        """Verify only: the live poll request with the source run's provider-generated identities.

        A verify run's ClientRequestToken derives from the verify run id, so
        Textract starts a new job: the live JobId and every NextToken differ
        from the source run's and cannot be derived. They are substituted
        from the archived source request at this index, as the start call
        substitutes the source token fingerprint; every other request member
        (operation, next-token presence, page size) is still compared exactly.
        The source job id is pinned at the row's first poll and must not change.
        """
        session = self._call_mode_session
        assert session is not None
        archived = session.archived_call_request(
            call_type=CallType.HTTP,
            current_state_id=self._state_id,
            current_operation_id=self._operation_id,
            current_call_index=call_index,
        ).request_data
        if "operation" not in archived or archived["operation"] != "get_document_analysis":
            raise AuditIntegrityError(f"Textract verify source call at index {call_index} is not a GetDocumentAnalysis poll")
        source_job_id = archived["job_id"] if "job_id" in archived else None
        if type(source_job_id) is not str or not 1 <= len(source_job_id) <= _MAX_JOB_ID_LENGTH:
            raise AuditIntegrityError(f"Textract verify source poll at index {call_index} has no valid job id")
        if self._source_job_id is None:
            self._source_job_id = source_job_id
        elif source_job_id != self._source_job_id:
            raise AuditIntegrityError("Textract verify source job id changed within one row")
        live = request_payload.to_dict()
        if "next_token_fingerprint" not in archived:
            raise AuditIntegrityError(f"Textract verify source poll at index {call_index} has no next-token fingerprint member")
        source_fingerprint = archived["next_token_fingerprint"]
        if live["next_token_present"]:
            if (
                type(source_fingerprint) is not str
                or len(source_fingerprint) != 64
                or any(char not in "0123456789abcdef" for char in source_fingerprint)
            ):
                raise AuditIntegrityError(f"Textract verify source poll at index {call_index} has no next-token fingerprint")
        elif source_fingerprint is not None:
            raise AuditIntegrityError(f"Textract verify source poll at index {call_index} paginates where the live poll does not")
        live["job_id"] = source_job_id
        live["next_token_fingerprint"] = source_fingerprint
        return RawCallPayload(live)

    def get_document_analysis(self, *, job_id: str, next_token: str | None, poll: TextractPoll) -> ParsedAnalysisPage:
        sdk_request: dict[str, Any] = {"JobId": job_id, "MaxResults": 1000}
        if next_token is not None:
            sdk_request["NextToken"] = next_token
        call_index = self._next_call_index()
        self._last_call_index = call_index
        request_payload = self._poll_request_payload(job_id=job_id, next_token=next_token)
        telemetry_request = RawCallPayload(
            {
                "operation": "get_document_analysis",
                "next_token_present": next_token is not None,
                "max_results": 1000,
            }
        )
        replay = self._replay_evidence(call_index=call_index, request_payload=request_payload, operation="get_document_analysis")
        if replay is not None:
            retained, _attempts = _replay_attempts(replay, operation="get_document_analysis")
            payload = retained.data
            if replay.status is CallStatus.ERROR and "semantic_response" not in payload:
                replay_error = _replay_error(replay, operation="get_document_analysis")
                self._finish_replay(
                    evidence=replay,
                    call_index=call_index,
                    request_payload=request_payload,
                    telemetry_request=telemetry_request,
                    operation="get_document_analysis",
                )
                raise replay_error
            payload = require_replay_fields(
                payload,
                fields=("next_token", "semantic_response", "request_id_present", "next_token_present", "next_token_fingerprint"),
                source_call_id=replay.source_call_id,
            ).data
            token = payload["next_token"]
            semantic = payload["semantic_response"]
            if (
                type(payload["request_id_present"]) is not bool
                or (token is not None and (type(token) is not str or not 1 <= len(token) <= _MAX_NEXT_TOKEN_LENGTH))
                or payload["next_token_present"] is not (token is not None)
                or payload["next_token_fingerprint"] != (None if token is None else _fingerprint(token))
                or type(semantic) is not MappingProxyType
                or set(payload)
                != {
                    "operation",
                    "status",
                    "attempts",
                    "request_id_present",
                    "next_token_present",
                    "next_token",
                    "next_token_fingerprint",
                    "semantic_response",
                }
                or "NextToken" in semantic
                or "ResponseMetadata" in semantic
            ):
                raise AuditIntegrityError(f"Textract replay call {replay.source_call_id} lacks complete result page")
            try:
                self._bounded_semantic_response(semantic, exclude=frozenset())
            except TextractResponseError as error:
                raise AuditIntegrityError(f"Textract replay call {replay.source_call_id} has invalid result page") from error
            page = AnalysisResultPage(semantic, token)
            classified = _classify(retained, lambda: poll.admit(page, job_id=job_id), poll=poll, replay=replay)
            call = self._finish_replay(
                evidence=replay,
                call_index=call_index,
                request_payload=request_payload,
                telemetry_request=telemetry_request,
                operation="get_document_analysis",
                classified=classified,
            )
            assert classified.verdict is not None
            if token is not None and classified.status is CallStatus.SUCCESS:
                poll.source_ids.append(replay.source_call_id)
                poll.call_ids.append(call.call_id)
            return ParsedAnalysisPage(semantic, token, classified.verdict)
        lookup_request: RawCallPayload | None = None
        session = self._call_mode_session
        if session is not None and session.mode is RunMode.VERIFY:
            lookup_request = self._verify_poll_lookup(call_index=call_index, request_payload=request_payload)
        timing = self._prepare_dispatch(
            call_index=call_index,
            request_payload=request_payload,
            telemetry_request=telemetry_request,
            lookup_request=lookup_request,
        )
        terminal_error: Exception | None = None
        attempts = 1
        classifier_failure: Exception | None = None
        error_payload: RawCallPayload | None
        pending = None
        invocation = _hooks.invocation(self._limiter)
        try:
            send = self._sdk_client.get_document_analysis
            pending = self._begin_call(
                call_index=call_index, call_type=CallType.HTTP, request_data=request_payload, effect_class=self._effect(request_payload)
            )
            with invocation.provider_call(timing):
                raw_response = send(**sdk_request)
            response = _mapping(raw_response)
            request_id, attempts = _parse_response_metadata(response)
            request_id_present = _request_id_present(request_id)
            returned_next_token = (
                _bounded_string(response["NextToken"], maximum=_MAX_NEXT_TOKEN_LENGTH) if "NextToken" in response else None
            )
            semantic_response, frozen_semantic = self._bounded_semantic_response(
                response,
                exclude=frozenset({"ResponseMetadata", "NextToken"}),
            )
            result_page: ParsedAnalysisPage | None
            page = AnalysisResultPage(
                semantic_response=frozen_semantic,
                next_token=returned_next_token,
            )
            response_payload = RawCallPayload(
                {
                    "operation": "get_document_analysis",
                    "status": "success",
                    "attempts": attempts,
                    "request_id_present": request_id_present,
                    "next_token_present": returned_next_token is not None,
                    "next_token": returned_next_token,
                    "next_token_fingerprint": None if returned_next_token is None else _fingerprint(returned_next_token),
                    "semantic_response": semantic_response,
                }
            )
        except TextractResponseError as error:
            terminal_error = error
            result_page = None
            returned_next_token = None
            response_payload = RawCallPayload({"operation": "get_document_analysis", "status": error.category, "attempts": attempts})
            call_status = CallStatus.ERROR
            error_payload = RawCallPayload({"type": error.category, "retryable": False})
        except _textract_provider_exception_types() as error:
            code, retryable, attempts, idempotency_mismatch = invocation.failure(error)
            result_page = None
            returned_next_token = None
            if idempotency_mismatch:
                terminal_error = TextractIdempotencyInvariantError()
                error_type = "idempotency_invariant"
            else:
                terminal_error = TextractServiceError(code=code, retryable=retryable)
                error_type = "service_error"
            terminal_error = after_settlement(error, terminal_error, document=True)
            response_payload = RawCallPayload({"operation": "get_document_analysis", "status": error_type, "attempts": attempts})
            call_status = CallStatus.ERROR
            error_payload = RawCallPayload({"type": error_type, "code": code, "retryable": retryable})
        except DOCUMENT_TRANSPORT_ERRORS as error:
            result_page = None
            returned_next_token = None
            attempts = max(1, invocation.count)
            terminal_error, response_payload, error_payload = _document_transport_failure("get_document_analysis", error, attempts)
            call_status = CallStatus.ERROR

        else:
            classified = _classify(response_payload, lambda: poll.admit(page, job_id=job_id), poll=poll)
            call_status, response_payload, error_payload, classifier_failure = (
                classified.status,
                classified.response,
                classified.error,
                classified.failure,
            )
            result_page = (
                None if classified.verdict is None else ParsedAnalysisPage(page.semantic_response, page.next_token, classified.verdict)
            )

        telemetry_response = RawCallPayload(
            {
                "operation": "get_document_analysis",
                "status": response_payload.to_dict()["status"],
                "attempts": attempts,
                "next_token_present": returned_next_token is not None,
            }
        )
        call = self._record_mode_outcome(
            pending=pending,
            call_index=call_index,
            status=call_status,
            request_payload=request_payload,
            response_payload=response_payload,
            error_payload=error_payload,
            timing=timing,
            lookup_request=lookup_request,
            telemetry_request=telemetry_request,
            telemetry_response=telemetry_response,
            classifier_failure=classifier_failure,
            poll_page=(poll, result_page) if result_page is not None else None,
        )
        if returned_next_token is not None and call_status is CallStatus.SUCCESS:
            poll.call_ids.append(call.call_id)
        if terminal_error is not None:
            raise terminal_error
        assert result_page is not None
        return result_page


class TextractInlineClient(_TextractAuditedClient):
    """Row-scoped audited wrapper for one synchronous AnalyzeDocument call.

    The audited request never contains document bytes or base64: the
    payload SHA-256 already binds the call to the integrity-checked source
    content held in the payload store, so the hash plus byte length is the
    complete reproducible identity of what was sent.
    """

    def __init__(
        self,
        execution: CallRecorder,
        state_id: str,
        run_id: str,
        telemetry_emit: TelemetryEmitCallback,
        *,
        region: str,
        sdk_client: TextractSyncSDKClient,
        max_response_bytes: int,
        limiter: LimiterProtocol | None = None,
        token_id: str | None = None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        call_mode_session: CallModeSession | None = None,
    ) -> None:
        super().__init__(
            execution,
            state_id,
            run_id,
            telemetry_emit,
            region=region,
            max_response_bytes=max_response_bytes,
            limiter=limiter,
            token_id=token_id,
            member_token=member_token,
            work_item=work_item,
            call_mode_session=call_mode_session,
        )
        self._sdk_client = sdk_client

    def analyze_document(
        self,
        *,
        document_bytes: bytes,
        document_sha256: str,
        document_format: str,
        feature_types: tuple[str, ...],
        queries: Sequence[Mapping[str, Any]],
        max_blocks: int,
    ) -> ParsedInlineResult:
        """Run one audited AnalyzeDocument call and return the frozen semantic response.

        AnalyzeDocument has no idempotency token, so botocore's standard
        retry policy may repeat a billable attempt; the recorded attempt
        count is the caller-visible evidence of that.
        """
        canonical_features = tuple(sorted(feature_types))
        query_requests = _query_request(queries)
        sdk_request: dict[str, Any] = {
            "Document": {"Bytes": document_bytes},
            "FeatureTypes": list(canonical_features),
        }
        if query_requests:
            sdk_request["QueriesConfig"] = {"Queries": query_requests}

        call_index = self._next_call_index()
        request_payload = RawCallPayload(
            {
                "operation": "analyze_document",
                "region": self._region,
                "document_sha256": document_sha256,
                "document_size_bytes": len(document_bytes),
                "document_format": document_format,
                "feature_types": canonical_features,
                "queries": query_requests,
            }
        )
        telemetry_request = RawCallPayload(
            {
                "operation": "analyze_document",
                "region": self._region,
                "document_size_bytes": len(document_bytes),
                "feature_count": len(canonical_features),
                "query_count": len(query_requests),
            }
        )
        replay = self._replay_evidence(call_index=call_index, request_payload=request_payload, operation="analyze_document")
        if replay is not None:
            retained, attempts = _replay_attempts(replay, operation="analyze_document")
            payload = retained.data
            if replay.status is CallStatus.ERROR and "semantic_response" not in payload:
                replay_error = _replay_error(replay, operation="analyze_document", inline=True)
                self._finish_replay(
                    evidence=replay,
                    call_index=call_index,
                    request_payload=request_payload,
                    telemetry_request=telemetry_request,
                    operation="analyze_document",
                )
                raise replay_error
            payload = require_replay_fields(
                payload, fields=("semantic_response", "request_id_present"), source_call_id=replay.source_call_id
            ).data
            semantic = payload["semantic_response"]
            if (
                type(payload["request_id_present"]) is not bool
                or type(semantic) is not MappingProxyType
                or set(payload) != {"operation", "status", "attempts", "request_id_present", "semantic_response"}
                or "ResponseMetadata" in semantic
            ):
                raise AuditIntegrityError(f"Textract replay call {replay.source_call_id} lacks complete inline result")
            try:
                self._bounded_semantic_response(semantic, exclude=frozenset())
            except TextractResponseError as error:
                raise AuditIntegrityError(f"Textract replay call {replay.source_call_id} has invalid inline result") from error
            inline = InlineAnalysisResult(semantic, attempts)
            classified = _classify(
                retained,
                lambda: admit_inline(inline, feature_types=feature_types, max_blocks=max_blocks, max_result_bytes=self._max_response_bytes),
                replay=replay,
            )
            self._finish_replay(
                evidence=replay,
                call_index=call_index,
                request_payload=request_payload,
                telemetry_request=telemetry_request,
                operation="analyze_document",
                classified=classified,
            )
            assert classified.verdict is not None
            return ParsedInlineResult(semantic, attempts, classified.verdict)
        timing = self._prepare_dispatch(
            call_index=call_index,
            request_payload=request_payload,
            telemetry_request=telemetry_request,
        )
        terminal_error: Exception | None = None
        attempts = 1
        classifier_failure: Exception | None = None
        error_payload: RawCallPayload | None
        pending = None
        invocation = _hooks.invocation(self._limiter)
        try:
            send = self._sdk_client.analyze_document
            pending = self._begin_call(
                call_index=call_index, call_type=CallType.HTTP, request_data=request_payload, effect_class=self._effect(request_payload)
            )
            with invocation.provider_call(timing):
                raw_response = send(**sdk_request)
            response = _mapping(raw_response)
            request_id, attempts = _parse_response_metadata(response)
            request_id_present = _request_id_present(request_id)
            semantic_response, frozen_semantic = self._bounded_semantic_response(
                response,
                exclude=frozenset({"ResponseMetadata"}),
            )
            result: ParsedInlineResult | None
            inline = InlineAnalysisResult(
                semantic_response=frozen_semantic,
                sdk_attempts=attempts,
            )
            response_payload = RawCallPayload(
                {
                    "operation": "analyze_document",
                    "status": "success",
                    "attempts": attempts,
                    "request_id_present": request_id_present,
                    "semantic_response": semantic_response,
                }
            )
        except TextractResponseError as error:
            terminal_error = error
            result = None
            response_payload = RawCallPayload({"operation": "analyze_document", "status": error.category, "attempts": attempts})
            call_status = CallStatus.ERROR
            error_payload = RawCallPayload({"type": error.category, "retryable": False})
        except _textract_provider_exception_types() as error:
            # AnalyzeDocument sends no idempotency token, so the mismatch
            # classification cannot legitimately fire; if AWS returns it
            # anyway it is an ordinary non-retryable service error here.
            code, retryable, attempts, _idempotency_mismatch = invocation.failure(error)
            result = None
            terminal_error = after_settlement(error, TextractServiceError(code=code, retryable=retryable))
            response_payload = RawCallPayload({"operation": "analyze_document", "status": "service_error", "attempts": attempts})
            call_status = CallStatus.ERROR
            error_payload = RawCallPayload({"type": "service_error", "code": code, "retryable": retryable})

        else:
            classified = _classify(
                response_payload,
                lambda: admit_inline(inline, feature_types=feature_types, max_blocks=max_blocks, max_result_bytes=self._max_response_bytes),
            )
            call_status, response_payload, error_payload, classifier_failure = (
                classified.status,
                classified.response,
                classified.error,
                classified.failure,
            )
            result = None if classified.verdict is None else ParsedInlineResult(inline.semantic_response, attempts, classified.verdict)

        telemetry_response = RawCallPayload(
            {
                "operation": "analyze_document",
                "status": response_payload.to_dict()["status"],
                "attempts": attempts,
            }
        )
        self._record_mode_outcome(
            pending=pending,
            call_index=call_index,
            status=call_status,
            request_payload=request_payload,
            response_payload=response_payload,
            error_payload=error_payload,
            timing=timing,
            classifier_failure=classifier_failure,
            telemetry_request=telemetry_request,
            telemetry_response=telemetry_response,
        )
        if terminal_error is not None:
            raise terminal_error
        assert result is not None
        return result
