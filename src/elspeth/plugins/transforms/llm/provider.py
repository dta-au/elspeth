"""LLM provider protocol and response DTOs.

The LLMProvider protocol defines the narrow interface between LLMTransform
(shared logic) and provider-specific transport (Azure SDK, OpenRouter HTTP).

Providers are responsible for:
1. Client lifecycle (creation, caching per audit parent, cleanup)
2. LLM API calls (transport-specific)
3. Tier 3 boundary validation (response parsing, NaN rejection)
4. Error classification (raising typed exceptions)
5. Audit trail recording (via their Audited*Client)
6. Finish reason normalization (provider-specific → FinishReason enum)

The transform above the provider never sees raw SDK/HTTP responses.
raw_response is NOT on LLMQueryResult — providers record audit data
via their Audited*Client (D2 from architecture remediation).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, TypedDict, runtime_checkable

import httpx

from elspeth.contracts import Call, CallStatus, CallType, RunMode
from elspeth.contracts.audit_protocols import CallRecorder
from elspeth.contracts.call_data import CallPayload, LLMCallError, LLMCallRequest, LLMCallResponse, RawCallPayload
from elspeth.contracts.call_dispatch import InvalidCallRequest, PendingCall
from elspeth.contracts.call_governance import PERMIT_WAIT_ENDED, LLMCallGovernance
from elspeth.contracts.call_mode import CallModeSession
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.completion_verdict import CompletionCheck, accepts_finish_reason, completion_error
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, LimiterWaitInterrupted, TransformErrorCategory
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.generation import LLMClientError, MalformedGenerationError
from elspeth.contracts.malformed_response import (
    MalformedResponseError,
    MalformedResponseReason,
    ResponseRefusedError,
    ResponseRefusedReason,
)
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.canonical import canonical_json
from elspeth.core.llm_pricing import provider_cost_from_response
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.infrastructure.clients.http import ResponseParse
from elspeth.plugins.infrastructure.clients.llm import (
    COMPLETION_ERROR_MESSAGE,
    EmptyCompletionError,
    completion_declares_error,
    public_llm_error_category,
    wire_failure,
)
from elspeth.plugins.infrastructure.clients.response_text import ResponseAdmissionError, decode_response_text, parse_response_json


@dataclass(frozen=True, slots=True)
class CompletionEnvelope:
    """HTTP has established the envelope shape. The LLM still has to judge its contents."""

    data: Mapping[str, object]
    choice: Mapping[str, object]
    message: Mapping[str, object]

    def __post_init__(self) -> None:
        freeze_fields(self, "data", "choice", "message")


class CompletionParser:
    """One HTTP attempt. Only a validated envelope can become a completion.

    A rejected reply may still declare a stop or report billable usage.
    Retain that observation independently of the cached transport verdict.
    """

    def __init__(self, *, contract_matches: Callable[[httpx.Response], bool] | None = None) -> None:
        self._contract_matches = contract_matches
        self.data: Mapping[str, object] | None = None
        self.transport = ResponseParse(self._parse)

    @property
    def usage(self) -> TokenUsage:
        if self.data is None or "usage" not in self.data:
            return UNKNOWN_TOKEN_USAGE
        return TokenUsage.from_dict(self.data["usage"])

    def _capture(self, data: object) -> None:
        self.data = data if isinstance(data, dict) else None

    def _read(self, response: httpx.Response) -> object:
        self.data = None
        try:
            text = decode_response_text(response, media="json")
        except (MalformedResponseError, ResponseRefusedError) as header_error:
            # A malformed field cannot override a stop in an otherwise readable
            # UTF-8 document. The original header error still rejects the reply.
            try:
                text = response.content.decode("utf-8")
                parse_response_json(text, check_depth=True, observe=self._capture)
            except (UnicodeDecodeError, MalformedResponseError, ResponseRefusedError):
                raise header_error from None
            raise
        return parse_response_json(text, check_depth=True, observe=self._capture)

    def observe_error(self, response: httpx.Response) -> bool:
        """Observe an HTTP failure. Only valid documents can establish a service code."""
        try:
            self._read(response)
        except (MalformedResponseError, ResponseRefusedError, ResponseAdmissionError):
            return False
        return True

    def _parse(self, response: httpx.Response) -> CompletionEnvelope:
        if self._contract_matches is not None and not self._contract_matches(response):
            self.observe_error(response)
            raise MalformedResponseError("Gateway LLM request failed", reason=MalformedResponseReason.COMPLETION_CONTRACT)
        data = self._read(response)
        reason = MalformedResponseReason.COMPLETION_ENVELOPE
        if not isinstance(data, dict):
            raise MalformedResponseError(f"Response is not a JSON object: {type(data).__name__}", reason=reason)
        choices = data["choices"] if "choices" in data else None
        if not choices:
            raise MalformedResponseError("Empty or missing choices in response", reason=reason)
        if completion_declares_error(data):
            raise MalformedResponseError(COMPLETION_ERROR_MESSAGE, reason=reason)
        first_choice = choices[0] if isinstance(choices, list) else None
        if not isinstance(first_choice, dict):
            raise MalformedResponseError("Malformed response structure: choices[0]", reason=reason)
        message = first_choice["message"] if "message" in first_choice else None
        if not isinstance(message, dict):
            raise MalformedResponseError("Malformed response structure: message.content", reason=reason)
        try:
            canonical_json(data)
            return CompletionEnvelope(data, first_choice, message)
        except (ValueError, RecursionError) as exc:
            raise ResponseRefusedError("Unrepresentable completion response", reason=ResponseRefusedReason.JSON_CANONICAL_LIMIT) from exc

    def require(
        self, response: httpx.Response, *, classify_failure: Callable[[object, str], LLMClientError] = wire_failure
    ) -> CompletionEnvelope:
        """Classify a rejected reply for the LLM while retaining the HTTP reason."""
        try:
            return self.transport(response)
        except MalformedResponseError as exc:
            message = "Response is not valid JSON" if exc.reason is MalformedResponseReason.INVALID_JSON else str(exc)
            raise classify_failure(self.data, message) from exc
        except ResponseAdmissionError as exc:
            raise MalformedGenerationError("malformed_response", message="Completion response has no body") from exc
        except ResponseRefusedError as exc:
            # Overflow in usage violates the completion contract independently
            # of the reader's numeric range. Elsewhere, keep the local refusal.
            if exc.reason is ResponseRefusedReason.JSON_LIMIT:
                match self.data:
                    case {"usage": dict() as usage} if any(type(value) is float and not math.isfinite(value) for value in usage.values()):
                        raise classify_failure(self.data, "Non-finite value in usage") from exc
            failure = classify_failure(self.data, "Completion response exceeds local admission policy")
            # A structured query can retry truncation, but it cannot change
            # the reader's admission policy by asking for another generation.
            if not failure.retryable and not isinstance(failure, EmptyCompletionError):
                raise failure from exc
            raise LLMClientError("Completion response exceeds local admission policy") from exc


class _AuditClientKwargs(TypedDict):
    state_id: str | None
    token_id: str | None
    operation_id: str | None
    coordination_token: CoordinationToken | None
    member_token: WorkerMembershipToken | None
    work_item: TokenWorkItem | None


@dataclass(frozen=True, slots=True)
class LLMAuditParent:
    """Validated audit parent for an LLM provider call."""

    state_id: str | None = None
    token_id: str | None = None
    operation_id: str | None = None
    coordination_token: CoordinationToken | None = None
    member_token: WorkerMembershipToken | None = None
    work_item: TokenWorkItem | None = None

    def __post_init__(self) -> None:
        for field_name, value in (
            ("state_id", self.state_id),
            ("token_id", self.token_id),
            ("operation_id", self.operation_id),
        ):
            if value is not None and type(value) is not str:
                raise TypeError(f"{field_name} must be a string, got {type(value).__name__}")

        row_parent = self.state_id is not None or self.token_id is not None
        operation_parent = self.operation_id is not None
        if row_parent == operation_parent:
            raise ValueError("LLMAuditParent requires exactly one row or operation parent")
        if row_parent and (not self.state_id or not self.state_id.strip() or not self.token_id or not self.token_id.strip()):
            raise ValueError("row audit parent requires non-empty state_id and token_id")
        if operation_parent and (not self.operation_id or not self.operation_id.strip()):
            raise ValueError("operation audit parent requires a non-empty operation_id")

    @classmethod
    def for_row(cls, *, state_id: str, token_id: str, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> LLMAuditParent:
        return cls(state_id=state_id, token_id=token_id, member_token=member_token, work_item=work_item)

    @classmethod
    def for_operation(cls, *, operation_id: str, coordination_token: CoordinationToken) -> LLMAuditParent:
        return cls(operation_id=operation_id, coordination_token=coordination_token)

    def _require_coordination_token(self) -> CoordinationToken:
        if not isinstance(self.coordination_token, CoordinationToken):
            raise RuntimeError("LLM operation audit parent lacks leader authority")
        return self.coordination_token

    def _require_member_token(self) -> WorkerMembershipToken:
        if not isinstance(self.member_token, WorkerMembershipToken):
            raise RuntimeError("LLM row audit parent lacks member authority")
        return self.member_token

    def _require_work_item(self) -> TokenWorkItem:
        if not isinstance(self.work_item, TokenWorkItem):
            raise RuntimeError("LLM row audit parent lacks its claimed work item")
        return self.work_item

    @property
    def cache_key(self) -> str:
        if self.operation_id is not None:
            return f"operation:{self.operation_id}"
        if self.state_id is None:
            raise RuntimeError("validated row parent lost state_id")
        return f"state:{self.state_id}"

    def client_kwargs(self) -> _AuditClientKwargs:
        return {
            "state_id": self.state_id,
            "token_id": self.token_id,
            "operation_id": self.operation_id,
            "coordination_token": self.coordination_token,
            "member_token": self.member_token,
            "work_item": self.work_item,
        }

    def tracing_metadata(self) -> dict[str, str]:
        """Return the validated tracing identity without fabricating token ids."""
        if self.operation_id is not None:
            return {"operation_id": self.operation_id}
        if self.state_id is None or self.token_id is None:
            raise RuntimeError("validated row parent lost tracing identity")
        return {"state_id": self.state_id, "token_id": self.token_id}

    def allocate_call_index(self, recorder: CallRecorder) -> int:
        """Allocate the next semantic-call index under this parent."""
        if self.operation_id is not None:
            return recorder.allocate_operation_call_index(self.operation_id, coordination_token=self._require_coordination_token())
        if self.state_id is None:
            raise RuntimeError("validated row parent lost state_id")
        return recorder.allocate_call_index(self.state_id, member_token=self._require_member_token(), work_item=self._require_work_item())

    def admit_http_completion(
        self,
        recorder: CallRecorder,
        *,
        request: LLMCallRequest,
        timing: CallTiming | None,
        pricing_model: str | None,
        approved_prompt_artifact_hash: str | None,
        call_mode_session: CallModeSession | None,
        governance: LLMCallGovernance | None,
    ) -> HTTPCompletionAudit:
        """Admit the semantic attempt before HTTP acquires capacity."""
        if call_mode_session is not None and call_mode_session.mode is RunMode.VERIFY:
            call_mode_session.preflight_verify_request(
                call_type=CallType.LLM,
                request_data=request.to_dict(),
                current_state_id=self.state_id,
                current_operation_id=self.operation_id,
            )
        if call_mode_session is not None and call_mode_session.mode is RunMode.REPLAY:
            governance = None
        return HTTPCompletionAudit(
            parent=self,
            recorder=recorder,
            request=request,
            timing=CallTiming() if timing is None else timing,
            pricing_model=pricing_model or request.model,
            approved_prompt_artifact_hash=approved_prompt_artifact_hash,
            call_mode_session=call_mode_session,
            governance=governance,
            attempt_id=governance.before_call() if governance is not None else None,
        )

    def record_call(
        self,
        recorder: CallRecorder,
        *,
        call_index: int,
        call_type: CallType,
        status: CallStatus,
        request_data: CallPayload,
        response_data: CallPayload | None = None,
        error: CallPayload | None = None,
        latency_ms: float | None = None,
        limiter_wait_ms: float | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        call_mode_session: CallModeSession | None = None,
        call_id: str | None = None,
        created_at: datetime | None = None,
        pending: PendingCall | None = None,
    ) -> Call:
        """Record a semantic call under this validated parent."""
        source_call_id: str | None = None
        if call_mode_session is not None and call_mode_session.mode is RunMode.REPLAY:
            evidence = call_mode_session.replay_call(
                call_type=call_type,
                request_data=request_data.to_dict(),
                current_state_id=self.state_id,
                current_operation_id=self.operation_id,
                current_call_index=call_index,
            )
            actual_response = None if response_data is None else response_data.to_dict()
            actual_error = None if error is None else error.to_dict()
            if evidence.status is not status:
                raise AuditIntegrityError("Replayed semantic LLM call has contradictory usable-response classification")
            if canonical_json(evidence.response_data) != canonical_json(actual_response) or canonical_json(
                evidence.error_data
            ) != canonical_json(actual_error):
                raise AuditIntegrityError("Replayed semantic LLM response differs from its source call")
            source_call_id = evidence.source_call_id
            latency_ms = evidence.latency_ms
            limiter_wait_ms = evidence.limiter_wait_ms
        if call_mode_session is not None and call_mode_session.mode is RunMode.VERIFY:
            call_mode_session.admit_verify_call(
                call_type=call_type,
                request_data=request_data.to_dict(),
                current_state_id=self.state_id,
                current_operation_id=self.operation_id,
                current_call_index=call_index,
            )
        if pending is not None:
            call = pending.settle(
                status=status,
                response_data=response_data,
                error=error,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                token_usage=token_usage,
                settled_at=created_at,
            )
        elif self.operation_id is not None:
            call = recorder.record_operation_call(
                coordination_token=self._require_coordination_token(),
                operation_id=self.operation_id,
                call_index=call_index,
                call_type=call_type,
                status=status,
                request_data=request_data,
                response_data=response_data,
                error=error,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                approved_prompt_artifact_hash=approved_prompt_artifact_hash,
                token_usage=token_usage,
                source_call_id=source_call_id,
                call_id=call_id,
                created_at=created_at,
            )
        else:
            if self.state_id is None:
                raise RuntimeError("validated row parent lost state_id")
            call = recorder.record_call(
                member_token=self._require_member_token(),
                work_item=self._require_work_item(),
                state_id=self.state_id,
                call_index=call_index,
                call_type=call_type,
                status=status,
                request_data=request_data,
                response_data=response_data,
                error=error,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                approved_prompt_artifact_hash=approved_prompt_artifact_hash,
                token_usage=token_usage,
                source_call_id=source_call_id,
                call_id=call_id,
                created_at=created_at,
            )
        if call_mode_session is not None and call_mode_session.mode is RunMode.VERIFY:
            call_mode_session.verify_call(
                call_type=call_type,
                request_data=request_data.to_dict(),
                current_state_id=self.state_id,
                current_operation_id=self.operation_id,
                current_call_index=call_index,
                current_call_id=call.call_id,
                live_status=status,
                live_response_data=None if response_data is None else response_data.to_dict(),
                live_error_data=None if error is None else error.to_dict(),
            )
        return call


class FinishReason(StrEnum):
    """Validated finish reasons from LLM providers."""

    STOP = "stop"
    LENGTH = "length"
    CONTENT_FILTER = "content_filter"
    TOOL_CALLS = "tool_calls"


@dataclass(frozen=True, slots=True)
class UnrecognizedFinishReason:
    """Sentinel for finish reasons not in our FinishReason enum.

    Preserves the raw value for audit trail recording, unlike None which
    conflates "absent" (no finish_reason in response) with "unrecognized"
    (provider sent a value we don't know about).
    """

    raw: str

    def __post_init__(self) -> None:
        if not isinstance(self.raw, str):
            raise TypeError(f"raw must be a string, got {type(self.raw).__name__}: {self.raw!r}")


#: Type alias for parsed finish reasons.  ``None`` means the provider did
#: not include a finish_reason field at all (absent).
ParsedFinishReason = FinishReason | UnrecognizedFinishReason | None


@dataclass(frozen=True, slots=True)
class FinishReasonFailure:
    """Provider-neutral failure verdict for a non-success finish reason."""

    reason: TransformErrorCategory
    finish_reason: str
    error_message: str


_FINISH_REASON_FAILURES: dict[FinishReason, FinishReasonFailure] = {
    FinishReason.LENGTH: FinishReasonFailure(
        reason="response_truncated",
        finish_reason=FinishReason.LENGTH.value,
        error_message="Response truncated (finish_reason=length)",
    ),
    FinishReason.CONTENT_FILTER: FinishReasonFailure(
        reason="content_filtered",
        finish_reason=FinishReason.CONTENT_FILTER.value,
        error_message="Response blocked by provider content filter",
    ),
}


def check_generation_finish(finish_reason: ParsedFinishReason, *, structured: bool, call_id: str | None) -> None:
    """Raise only for finish signals that warrant another generation."""
    if finish_reason is FinishReason.LENGTH and structured:
        raise MalformedGenerationError("response_truncated", call_id=call_id)
    if finish_reason is FinishReason.TOOL_CALLS:
        raise MalformedGenerationError("unexpected_tool_calls", call_id=call_id)


def check_smoke_finish(finish_reason: ParsedFinishReason, *, call_id: str | None = None) -> None:
    """The preflight smoke request has no structured output contract."""
    check_generation_finish(finish_reason, structured=False, call_id=call_id)
    if not accepts_finish_reason(finish_reason):
        error = LLMClientError("Provider preflight returned an unusable finish reason")
        error.call_id = call_id
        raise error


def classify_finish_reason_failure(finish_reason: ParsedFinishReason) -> FinishReasonFailure | None:
    """Return a bounded failure verdict, or ``None`` for accepted completion forms.

    Explicit ``stop`` and an absent finish reason are accepted. Every other
    value fails closed. The returned description is independent of transform
    row/query context so source and transform plugins can share the verdict.
    """
    if accepts_finish_reason(finish_reason):
        return None
    assert finish_reason is not None
    if isinstance(finish_reason, FinishReason):
        if finish_reason in _FINISH_REASON_FAILURES:
            return _FINISH_REASON_FAILURES[finish_reason]
        raw_value = finish_reason.value
    else:
        raw_value = finish_reason.raw
    return FinishReasonFailure(
        reason="unexpected_finish_reason",
        finish_reason=raw_value,
        error_message="Unexpected finish reason",
    )


def parse_finish_reason(raw: str | None) -> ParsedFinishReason:
    """Parse raw finish_reason string into validated enum.

    Returns:
        FinishReason: If the raw value is a known enum member.
        UnrecognizedFinishReason: If the raw value is not recognized.
            Preserves the raw string for audit recording.
        None: If raw is None (no finish_reason in response).

    Providers should normalize their known finish reasons BEFORE calling
    this function (e.g. Anthropic "end_turn" → "stop").

    IMPORTANT: Callers MUST NOT call this with raw=None to represent
    "no finish_reason in response" — pass None directly instead. This
    function should only be called when a non-None raw value exists.
    """
    if raw is None:
        return None
    try:
        return FinishReason(raw)
    except ValueError:
        return UnrecognizedFinishReason(raw)


@trust_boundary(
    tier=3,
    source="SDK-deserialized chat-completion envelope carried as LLMResponse.raw_response (externally derived)",
    source_param="raw_response",
    suppresses=("R1", "R5"),
    invariant=(
        "returns the parsed finish_reason of the first choice when the envelope carries one and None on an absent "
        "envelope or any shape failure; never raises on the envelope and reads no other member"
    ),
    non_raising=True,
)
def finish_reason_from_raw_response(raw_response: Mapping[str, Any] | None) -> ParsedFinishReason:
    """Read only ``choices[0].finish_reason`` from an SDK provider's raw envelope.

    The envelope is the SDK's deserialized API response, deep-frozen by
    ``LLMResponse`` (lists arrive as tuples, dicts as mapping proxies), so the
    shape is discriminated structurally rather than by exact builtin type.
    Missing/empty choices or an absent envelope yield ``None``. The full
    envelope is already recorded in the audit trail via
    ``AuditedLLMClient.record_call()``, so anomalies are diagnosable there.
    """
    if raw_response is None:
        return None
    choices = raw_response.get("choices")
    if not isinstance(choices, Sequence) or isinstance(choices, str) or not choices:
        return None
    first_choice = choices[0]
    if not isinstance(first_choice, Mapping):
        return None
    raw_finish_reason = first_choice.get("finish_reason")
    if raw_finish_reason is None:
        return None
    return parse_finish_reason(str(raw_finish_reason))


@dataclass(frozen=True, slots=True)
class LLMQueryResult:
    """Normalized, validated result from any LLM provider.

    All Tier 3 validation has already happened inside the provider.
    Content is guaranteed non-null, non-empty, non-whitespace-only string.
    Usage is normalized via TokenUsage.known/unknown.

    NOTE: raw_response is NOT included here. Providers own audit recording
    via their Audited*Client (chat_completion/post methods record internally
    via their Landscape recorder) — the raw SDK/HTTP response stays within
    the provider boundary (D2 principle).
    """

    content: str
    usage: TokenUsage
    model: str
    finish_reason: ParsedFinishReason = None
    call_id: str | None = None

    def __post_init__(self) -> None:
        if not self.content or not self.content.strip():
            raise ValueError("LLMQueryResult.content must be non-empty (whitespace-only rejected)")
        if not self.model or not self.model.strip():
            raise ValueError("LLMQueryResult.model must be non-empty")
        if not isinstance(self.usage, TokenUsage):
            raise TypeError(f"LLMQueryResult.usage must be a TokenUsage instance, got {type(self.usage).__name__}")
        if self.finish_reason is not None and not isinstance(self.finish_reason, (FinishReason, UnrecognizedFinishReason)):
            raise TypeError(
                f"LLMQueryResult.finish_reason must be FinishReason, UnrecognizedFinishReason, or None, "
                f"got {type(self.finish_reason).__name__}: {self.finish_reason!r}"
            )


@dataclass(slots=True)
class HTTPCompletionAudit:
    """One logical attempt paired with one HTTP dispatch or local refusal."""

    parent: LLMAuditParent
    recorder: CallRecorder
    request: LLMCallRequest
    timing: CallTiming
    pricing_model: str
    approved_prompt_artifact_hash: str | None
    call_mode_session: CallModeSession | None
    governance: LLMCallGovernance | None
    attempt_id: str | None
    call_index: int | None = None
    pending: PendingCall | None = None

    def begin(self) -> None:
        """Publish the semantic request at the transport's dispatch boundary."""
        self.call_index = self.parent.allocate_call_index(self.recorder)
        self.pending = self.recorder.begin_call(
            state_id=self.parent.state_id,
            operation_id=self.parent.operation_id,
            member_token=self.parent.member_token,
            work_item=self.parent.work_item,
            coordination_token=self.parent.coordination_token,
            call_index=self.call_index,
            call_type=CallType.LLM,
            effect_class=CallEffect.PAID,
            request_data=self.request,
            approved_prompt_artifact_hash=self.approved_prompt_artifact_hash,
            call_id=self.attempt_id,
        )

    def record_invalid_request(self, exc: InvalidCallRequest) -> LLMClientError:
        """A local refusal can occur in either request projection."""
        refusal = LLMClientError("LLM request cannot be serialized")
        if self.call_index is None:
            error = RawCallPayload({"type": type(exc).__name__, "request_sent": False})
            refusal.call_id = self._record(UNKNOWN_TOKEN_USAGE, error=error)
        else:
            refusal.call_id = exc.call_id
            if self.governance is not None and self.attempt_id is not None:
                self.governance.after_call(self.attempt_id, exc.call_id)
        return refusal

    def record_completion(
        self, result: LLMQueryResult, raw_response: Mapping[str, object], completion_check: CompletionCheck | None
    ) -> LLMQueryResult:
        cost, source = provider_cost_from_response(raw_response, pricing_model=self.pricing_model)
        response = LLMCallResponse(
            content=result.content,
            model=result.model,
            pricing_model=self.pricing_model,
            provider_cost=cost,
            provider_cost_source=source,
            usage=result.usage,
            raw_response=raw_response,
        )
        error = completion_error(result.finish_reason, response, completion_check)
        call_id = self._record(result.usage, response=response, error=error)
        return replace(result, call_id=call_id)

    def record_header_refusal(self) -> LLMClientError:
        """Settle an admitted attempt whose transport rejected final headers."""
        error = LLMCallError.invalid_header()
        refusal = LLMClientError(error.message)
        refusal.call_id = self._record(UNKNOWN_TOKEN_USAGE, error=error)
        return refusal

    def record_wait_loss(self, exc: BaseException) -> None:
        if self.call_index is not None or self.timing.limiter_wait_ms is None:
            return
        if self.governance is not None and isinstance(exc, self.governance.permit_failures):
            try:
                self._record(UNKNOWN_TOKEN_USAGE, error=PERMIT_WAIT_ENDED)
            except Exception as failure:
                if failure is not exc:
                    raise exc from failure

    def record_failure(self, exc: LLMClientError | LimiterWaitExceeded | LimiterWaitInterrupted, parser: CompletionParser) -> None:
        if isinstance(exc, LimiterWaitInterrupted):
            self._record(UNKNOWN_TOKEN_USAGE, error=LLMCallError.interrupted_before_send())
            return
        if isinstance(exc, LimiterWaitExceeded):
            self._record(UNKNOWN_TOKEN_USAGE, error=LLMCallError.from_limiter_refusal(exc))
            return
        cost, source = provider_cost_from_response(parser.data, pricing_model=self.pricing_model)
        error = LLMCallError(
            type=type(exc).__name__,
            message=str(exc) or type(exc).__name__,
            retryable=exc.retryable,
            category=public_llm_error_category(exc),
            pricing_model=self.pricing_model,
            provider_cost=cost,
            provider_cost_source=source,
        )
        exc.call_id = self._record(parser.usage, error=error)

    def _record(self, usage: TokenUsage, *, error: CallPayload | None, response: LLMCallResponse | None = None) -> str:
        call = self.parent.record_call(
            self.recorder,
            call_index=self.parent.allocate_call_index(self.recorder) if self.call_index is None else self.call_index,
            pending=self.pending,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS if error is None else CallStatus.ERROR,
            request_data=self.request,
            response_data=response,
            error=error,
            token_usage=usage,
            latency_ms=self.timing.latency_ms,
            limiter_wait_ms=self.timing.limiter_wait_ms,
            approved_prompt_artifact_hash=self.approved_prompt_artifact_hash,
            call_mode_session=self.call_mode_session,
            call_id=self.attempt_id,
            created_at=self.governance.timestamp_for_outcome(self.attempt_id) if self.governance is not None else None,
        )
        if self.governance is not None:
            if self.attempt_id is None:
                raise RuntimeError("Governed LLM call has no admission attempt")
            self.governance.after_call(self.attempt_id, call.call_id)
        return call.call_id


@runtime_checkable
class LLMProvider(Protocol):
    """What LLMTransform needs from a provider. Narrow interface.

    Providers raise typed exceptions from elspeth.plugins.infrastructure.clients.llm:
    - RateLimitError: 429 / rate limit (retryable)
    - NetworkError: connection failures (retryable)
    - ServerError: 5xx errors (retryable)
    - ContentPolicyError: content filtering (not retryable)
    - ContextLengthError: context too long (not retryable)
    - LLMClientError: other failures (not retryable)

    Local limiter refusals raise LimiterWaitExceeded before any request is sent.
    Callers can provide a fresh CallTiming to observe either outcome.

    Note: LLMClientError (exception in plugins/clients/llm.py) is NOT the
    same as LLMCallError (frozen dataclass in contracts/call_data.py for
    audit recording). Providers RAISE LLMClientError; they RECORD LLMCallError.
    """

    def execute_query(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str,
        temperature: float | None,
        max_tokens: int | None,
        audit_parent: LLMAuditParent,
        response_format: dict[str, Any] | None = None,
        completion_check: CompletionCheck | None = None,
        timing: CallTiming | None = None,
    ) -> LLMQueryResult: ...

    def runtime_preflight(self, *, operation_id: str, model: str, temperature: float | None, coordination_token: CoordinationToken) -> None:
        """Validate reachability with the resolved sampling value used for row processing."""
        ...

    def close(self) -> None: ...
