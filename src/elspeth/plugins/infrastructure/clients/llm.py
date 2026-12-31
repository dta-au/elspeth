"""Audited LLM client with automatic call recording."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

import httpx
import structlog

import elspeth.contracts.errors as contract_errors
from elspeth.contracts import CallStatus, CallType, RunMode
from elspeth.contracts.call_data import CallPayload, LLMCallError, LLMCallRequest, LLMCallResponse, LLMErrorCategory, RawCallPayload
from elspeth.contracts.call_dispatch import InvalidCallRequest, PendingCall
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.chat_parts import ChatMessage, audit_messages, image_response_is_audit_safe, wire_messages
from elspeth.contracts.completion_verdict import (
    MALFORMED_COMPLETION_ERROR_TYPE,
    CompletionCheck,
    CompletionVerdict,
    completion_error,
    read_completion_finish_reason,
)
from elspeth.contracts.composer_llm_audit import ComposerLLMProviderCostSource
from elspeth.contracts.configured_address import CONFIGURED_ADDRESS_ERROR, configured_address_response
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.events import ExternalCallCompleted
from elspeth.contracts.freeze import deep_freeze
from elspeth.contracts.generation import LLMClientError as LLMClientError
from elspeth.contracts.generation import MalformedGenerationError as MalformedGenerationError
from elspeth.contracts.generation import model_refusal, refusal_category
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue, require_provider_headers
from elspeth.contracts.malformed_response import MalformedResponseError, MalformedResponseReason
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.llm_pricing import calculate_missing_provider_cost, provider_cost_from_captured_usage
from elspeth.plugins.infrastructure.clients.base import AuditedClientBase, CallTiming, TelemetryEmitCallback

if TYPE_CHECKING:
    from elspeth.contracts import Call
    from elspeth.contracts.audit_protocols import CallRecorder
    from elspeth.contracts.call_mode import CallModeSession, ReplayCallEvidence
    from elspeth.contracts.contexts import LimiterProtocol

logger = structlog.get_logger(__name__)

_AUDIT_SAFE_PROVIDER_ERROR = "LLM provider request failed"
_AUDIT_SAFE_IMAGE_ERROR = "LLM response refused by image audit policy"
_INVALID_RESPONSE_JSON = "LLM provider returned invalid JSON"
_CONVERSION_FAILED = "SDK could not convert the provider response"
_SERIALIZATION_FAILED = "Failed to serialize LLM response"
_EMPTY_CHOICES = "LLM returned empty choices array"
_INVALID_MODEL_OR_CHOICES = "Invalid model or choices in LLM response at Tier 3 boundary."
_MISSING_ATTRIBUTE = "LLM response missing expected attribute at Tier-3 boundary"
_INVALID_CONTENT = "LLM response content has unexpected type, expected str"
_INVALID_EVIDENCE = "SDK completion evidence does not match the returned completion"
_UNKNOWN_FINISH = "Unrecognized completion finish reason"
_HEADER_OPTION_FIELDS: Final = ("headers", "extra_headers")


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """Response from an LLM call.

    Frozen: LLM responses are immutable evidence — the content, model,
    usage, and raw response must not be modified after construction.

    Attributes:
        content: The generated text response
        model: The actual model that processed the request
        usage: Token counts (prompt_tokens, completion_tokens)
        latency_ms: Provider round-trip in milliseconds, if measured
        raw_response: Full response object for debugging (optional)
    """

    content: str
    model: str
    usage: TokenUsage = field(default_factory=TokenUsage.unknown)
    latency_ms: float | None = None
    raw_response: Mapping[str, Any] | None = None
    call_id: str | None = None

    def __post_init__(self) -> None:
        if self.latency_ms is not None and (self.latency_ms < 0 or not math.isfinite(self.latency_ms)):
            raise ValueError(f"LLMResponse.latency_ms must be non-negative and finite, got {self.latency_ms}")
        if self.raw_response is not None and not isinstance(self.raw_response, MappingProxyType):
            object.__setattr__(self, "raw_response", deep_freeze(self.raw_response))

    @property
    def total_tokens(self) -> int | None:
        """Total tokens used (prompt + completion), or None if unknown."""
        return self.usage.total_tokens


class ProviderConversionError(Exception):
    """A successful provider reply failed SDK conversion after the adapter observed its stop and usage."""

    def __init__(self, finish_reason: str | None, *, usage: TokenUsage = UNKNOWN_TOKEN_USAGE) -> None:
        super().__init__(_CONVERSION_FAILED)
        self.finish_reason = finish_reason
        self.usage = usage


class RateLimitError(LLMClientError):
    """Rate limit exceeded - retryable.

    Raised when the LLM provider returns a rate limit error (HTTP 429).
    Always marked as retryable since rate limits are transient.
    """

    category: LLMErrorCategory = "rate_limit"
    service_away = True

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=True)


class NetworkError(LLMClientError):
    """Network/connection error - retryable.

    Raised for transient network issues like timeouts, connection refused,
    DNS failures, etc. These errors are typically transient and should be retried.
    ``service_away`` says that no connection was made. An answer that does not
    arrive in time can belong to the one request.
    """

    category: LLMErrorCategory = "network"

    def __init__(self, message: str, *, service_away: bool = False) -> None:
        super().__init__(message, retryable=True)
        self.service_away = service_away


class ServerError(LLMClientError):
    """Server error (5xx) - retryable.

    ``service_away`` says that the service declared itself busy or away
    (``SERVICE_AWAY_STATUSES``). Any other server error can belong to the one
    request, for example a text on which the service always fails.
    """

    category: LLMErrorCategory = "server"

    def __init__(self, message: str, *, service_away: bool = False) -> None:
        super().__init__(message, retryable=True)
        self.service_away = service_away


class ContentPolicyError(LLMClientError):
    """Content policy violation - not retryable.

    Raised when the LLM provider rejects the request due to content
    policy violations. Retrying with the same prompt will always fail.
    """

    category: LLMErrorCategory = "content_policy"

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class ContextLengthError(LLMClientError):
    """Context length exceeded - not retryable.

    Raised when the prompt exceeds the model's maximum context length.
    Retrying with the same prompt will always fail.
    """

    category: LLMErrorCategory = "context_length"

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class EmptyCompletionError(LLMClientError):
    """The provider exhausted its budget before producing text."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class FilteredCompletionError(ContentPolicyError):
    """The provider refused or filtered the completion, leaving no text - not retryable.

    The message is owned ELSPETH text; it never carries provider-controlled text.
    """


# These ELSPETH-owned messages are persisted replay values. Changing their exact
# text requires a compatibility decision for previously recorded call rows.
EMPTY_COMPLETION_FILTERED_MESSAGE: Final = "LLM returned empty content: provider refused or filtered the response"
EMPTY_COMPLETION_LENGTH_MESSAGE: Final = "LLM exhausted the output token budget before returning content"
EMPTY_COMPLETION_UNEXPLAINED_MESSAGE: Final = "LLM returned empty content without an explicit refusal"
COMPLETION_ERROR_MESSAGE: Final = "LLM response reports an error beside its answer"
UNSUPPORTED_TOOL_CALLS_MESSAGE: Final = "LLM returned tool_calls response (not supported by ELSPETH)"


def classify_empty_completion(finish_reason: object, *, refused: bool) -> LLMClientError:
    """Classify before parsing. Only an unexplained blank or unexpected tools warrant another generation."""
    if refused or finish_reason == "content_filter":
        return FilteredCompletionError(EMPTY_COMPLETION_FILTERED_MESSAGE)
    if finish_reason == "length":
        return EmptyCompletionError(EMPTY_COMPLETION_LENGTH_MESSAGE)
    if finish_reason == "tool_calls":
        return MalformedGenerationError("unexpected_tool_calls", message=UNSUPPORTED_TOOL_CALLS_MESSAGE)
    if finish_reason not in (None, "stop"):
        return LLMClientError(_UNKNOWN_FINISH)
    return MalformedGenerationError("empty_completion", message=EMPTY_COMPLETION_UNEXPLAINED_MESSAGE)


def apply_output_contract(error: LLMClientError, completion_check: CompletionCheck | None) -> LLMClientError:
    """Only a query with a declared output contract can request another truncated reply."""
    if isinstance(error, EmptyCompletionError) and completion_check is not None:
        return MalformedGenerationError("response_truncated")
    return error


@trust_boundary(
    tier=3,
    source="provider chat-completion envelope captured by the SDK's model_dump() (choices[0].message.refusal)",
    source_param="raw_response",
    suppresses=("R1", "R5"),
    invariant=(
        "True only for a non-blank str at choices[0].message.refusal; every other shape, "
        "including an absent member, is False — never a raise"
    ),
    non_raising=True,
)
def _completion_declares_refusal(raw_response: object) -> bool:
    """Read only whether the provider declared an explicit refusal."""
    if not isinstance(raw_response, Mapping):
        return False
    choices = raw_response.get("choices")
    if not isinstance(choices, Sequence) or isinstance(choices, str) or not choices:
        return False
    first_choice = choices[0]
    if not isinstance(first_choice, Mapping):
        return False
    message = first_choice.get("message")
    if not isinstance(message, Mapping):
        return False
    refusal = message.get("refusal")
    return isinstance(refusal, str) and bool(refusal.strip())


def completion_declares_tools(envelope: object) -> bool:
    """Some providers set tool_calls on the message while reporting an ordinary stop."""
    match envelope:
        case {"choices": [{"message": {"tool_calls": [_, *_]}}, *_]}:
            return True
    return False


def _reports_something(error: object) -> bool:
    """Some services send an error field without content beside every good answer."""
    return any(error.values()) if isinstance(error, Mapping) else bool(error)


def completion_declares_error(envelope: object) -> bool:
    """A 200 can report a failed generation beside its text, on top or in the first choice."""
    match envelope:
        case {"error": error} if _reports_something(error):
            return True
        case {"choices": [{"error": error}, *_]} if _reports_something(error):
            return True
    return False


def _malformed_reply(finish_reason: object, message: str) -> LLMClientError:
    if finish_reason not in (None, "stop", "tool_calls"):
        return classify_empty_completion(finish_reason, refused=False)
    return MalformedGenerationError("malformed_response", message=message)


def wire_failure(envelope: object, message: str) -> LLMClientError:
    """A malformed envelope cannot override a visible stop or refusal."""
    if _completion_declares_refusal(envelope):
        return FilteredCompletionError(EMPTY_COMPLETION_FILTERED_MESSAGE)
    match envelope:
        case {"choices": [{"finish_reason": finish}, *_]}:
            return _malformed_reply(finish, message)
    return _malformed_reply(None, message)


def _unsafe_image_diagnostic(messages: Sequence[ChatMessage], exc: Exception) -> bool:
    """Check unretained diagnostics locally. Never format an SDK error into a call row."""
    if isinstance(exc, UnicodeDecodeError):
        return not image_response_is_audit_safe(messages, RawCallPayload({}), body=exc.object)
    values = (exc.doc, *exc.args) if isinstance(exc, json.JSONDecodeError) else exc.args
    return any(
        not image_response_is_audit_safe(messages, RawCallPayload({}), body=value.encode("utf-8", errors="surrogatepass"))
        for value in values
        if isinstance(value, str)
    )


def _unretained_stop(response: object, snapshot: object) -> LLMClientError | None:
    """An incomplete SDK dump must not turn a declared stop into a usable or repeatable reply."""
    # A message can declare a refusal even when its finish field is absent.
    match response:
        case object(choices=[object(message=object(refusal=str() as refusal)), *_]) if refusal.strip():
            declared: LLMClientError = FilteredCompletionError(EMPTY_COMPLETION_FILTERED_MESSAGE)
        case object(choices=[object(finish_reason=finish), *_]) if finish not in (None, "stop", "tool_calls"):
            declared = classify_empty_completion(finish, refused=False)
        case _:
            return None
    retained = wire_failure(snapshot, _SERIALIZATION_FAILED)
    if isinstance(retained, MalformedGenerationError):
        return declared
    if isinstance(retained, EmptyCompletionError) and not isinstance(declared, EmptyCompletionError):
        # A declared output contract can retry length but never a policy stop.
        return declared
    return None


def public_llm_error_category(error: LLMClientError) -> LLMErrorCategory:
    """Name the public exception behavior retained in an LLM audit error."""
    return error.category


_RATE_LIMIT_PATTERNS = (
    re.compile(r"\brate[\s_-]*limit(?:ed|ing)?\b"),
    re.compile(r"\brate(?:\s+has\s+been)?\s+exceeded\b"),
    re.compile(r"\btoo many requests\b"),
    re.compile(r"\bthrottl(?:e|ed|ing)\b"),
)
# The service, or a proxy before it, says that it is busy or away. 504 is not
# here: it says that an answer took too long, which one request can cause.
# Cloudflare got no connection that works to the service in 521, 522 and 523. 520 (broken answer) and 524 (too slow) can be one request.
SERVICE_AWAY_STATUSES: Final = frozenset({429, 502, 503, 521, 522, 523, 529})
_SERVER_ERROR_CODE_PATTERN = re.compile(r"\b(?:500|502|503|504|529)\b")
_CLIENT_ERROR_CODE_PATTERN = re.compile(r"\b(?:400|401|403|404|422)\b")
# The request got no whole answer. The other HTTP errors are faults of the request or of its settings.
_NO_ANSWER_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError)
_NETWORK_ERROR_PATTERNS = (
    "timeout",
    "timed out",
    "connection refused",
    "connection reset",
    "connection aborted",
    "network unreachable",
    "host unreachable",
    "dns",
    "getaddrinfo failed",
)
_CONTENT_POLICY_PATTERNS = (
    "content_policy_violation",
    "content_filter",
    "content policy",
    "safety system",
)
CONTEXT_LENGTH_PATTERNS = (
    "context_length_exceeded",  # OpenAI / Azure OpenAI canonical code
    "context length",  # OpenAI / Azure verbose wording ("maximum context length is X")
    "context window",  # LiteLLM Bedrock wrapper ("Context Window Error")
    "maximum context",  # Catches "maximum context length", "exceeds maximum context"
    "prompt is too long",  # Anthropic via OpenRouter ("prompt is too long: N tokens > M maximum")
)


def _http_failure(exception: BaseException) -> httpx.HTTPError | None:
    """The HTTP exception that an SDK wrapped in its own.

    An SDK's own text and status do not always say what happened: OpenAI names
    an unreachable service only "Connection error.", and LiteLLM gives it the
    status 500 and reports a 500 of the service as 503.
    """
    seen: set[int] = set()
    current: BaseException | None = exception
    while current is not None and id(current) not in seen:
        if isinstance(current, httpx.HTTPError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def is_unreachable(exception: BaseException) -> bool:
    """Whether no connection to the service was made, so nothing about the request can be the cause."""
    return isinstance(_http_failure(exception), (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError))


def _http_status(exception: Exception) -> int | None:
    """The status of the answer: the one on the wire if there is one, else the one that the SDK's exception carries."""
    failure = _http_failure(exception)
    if isinstance(failure, httpx.HTTPStatusError):
        return failure.response.status_code
    status_code = exception.__dict__.get("status_code")
    return status_code if type(status_code) is int else None


@trust_boundary(
    tier=3,
    source="provider/SDK exception objects raised by the LLM client library (OpenAI, Azure, LiteLLM, httpx)",
    source_param="exception",
    suppresses=("R1",),
    invariant=(
        "classifies by message text and by an optional instance-level status_code; "
        "returns 'unknown' rather than raising when the exception carries neither"
    ),
    non_raising=True,
)
def _classify_llm_error(exception: Exception) -> LLMErrorCategory:
    """Classify an LLM error into a canonical category.

    Tier 3 boundary: the exception is constructed by the provider SDK, so its
    attribute set is not ours to assume. ``status_code`` is read from the
    instance dict only — a class-level or property ``status_code`` on an SDK
    exception type is not a per-response fact.
    """
    status_code = _http_status(exception)
    if refusal := model_refusal(status_code, code=exception.__dict__.get("code")):
        return refusal
    if status_code == 429:
        return "rate_limit"
    error_str = str(exception).lower()

    if any(pattern in error_str for pattern in _CONTENT_POLICY_PATTERNS):
        return "content_policy"
    if any(pattern in error_str for pattern in CONTEXT_LENGTH_PATTERNS):
        return "context_length"

    if isinstance(_http_failure(exception), _NO_ANSWER_ERRORS):
        return "network"
    if status_code is not None:
        if status_code == 408:
            return "network"
        if 500 <= status_code <= 599:
            return "server"
        if status_code in (400, 403, 404, 409, 413, 422, 424):
            return "client"

    # Text fallback is for exceptions without a recognized HTTP status. A
    # request reference in an authentication error must not turn it retryable.
    if re.search(r"\b429\b", error_str) or any(pattern.search(error_str) for pattern in _RATE_LIMIT_PATTERNS):
        return "rate_limit"
    if _SERVER_ERROR_CODE_PATTERN.search(error_str):
        return "server"
    if any(pattern in error_str for pattern in _NETWORK_ERROR_PATTERNS):
        return "network"
    if _CLIENT_ERROR_CODE_PATTERN.search(error_str):
        return "client"
    return "unknown"


@trust_boundary(
    tier=3,
    source="provider token-usage payloads returned by the LLM client library (OpenAI, Azure, LiteLLM) — an SDK object, a mapping, or a partial aggregate-only payload",
    source_param="usage",
    suppresses=("R1", "R5"),
    invariant=(
        "normalizes mapping- and attribute-shaped usage payloads through TokenUsage.from_dict; "
        "an absent payload becomes TokenUsage.unknown() and absent or non-int counters become "
        "explicit None — never a fabricated zero, never a raise"
    ),
    non_raising=True,
)
def _extract_usage_from_provider_response(usage: Any) -> TokenUsage:
    """Normalize provider usage objects at the Tier 3 boundary.

    Providers may return usage as an SDK object with attributes, a mapping, or
    a partial aggregate-only payload. Reconstruct through ``TokenUsage.from_dict``
    so missing and non-int fields become explicit ``None`` rather than raising.
    """
    if usage is None:
        return TokenUsage.unknown()

    if isinstance(usage, Mapping):
        return TokenUsage.from_dict(usage)
    else:
        usage_data = {
            "prompt_tokens": getattr(usage, "prompt_tokens", None),
            "completion_tokens": getattr(usage, "completion_tokens", None),
            "total_tokens": getattr(usage, "total_tokens", None),
            "cached_prompt_tokens": getattr(usage, "cached_prompt_tokens", None),
            "cache_creation_input_tokens": getattr(usage, "cache_creation_input_tokens", None),
            "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", None),
            "reasoning_tokens": getattr(usage, "reasoning_tokens", None),
        }
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        completion_details = getattr(usage, "completion_tokens_details", None)
        usage_data["prompt_tokens_details"] = (
            prompt_details if isinstance(prompt_details, Mapping) else {"cached_tokens": getattr(prompt_details, "cached_tokens", None)}
        )
        usage_data["completion_tokens_details"] = (
            completion_details
            if isinstance(completion_details, Mapping)
            else {"reasoning_tokens": getattr(completion_details, "reasoning_tokens", None)}
        )

    return TokenUsage.from_dict(usage_data)


def _validate_provider_response_model(model: Any) -> str:
    """Require provider model metadata to be a non-empty string."""
    if type(model) is not str:
        raise ValueError(f"LLM response model is {type(model).__name__}, expected non-empty str")
    if not model.strip():
        raise ValueError("LLM response model must be non-empty")
    return model


def build_llm_call_request(
    *,
    model: str,
    messages: Sequence[ChatMessage],
    temperature: float | None,
    provider: str,
    max_tokens: int | None,
    max_tokens_param: str = "max_tokens",
    **kwargs: Any,
) -> LLMCallRequest:
    """Build the exact semantic request used by admission and audit."""
    return LLMCallRequest(
        model=model,
        messages=audit_messages(messages),
        temperature=temperature,
        provider=provider,
        max_tokens=max_tokens,
        max_tokens_param=max_tokens_param,
        extra_kwargs=kwargs,
    )


_RECORDED_RESPONSE_FIELDS = frozenset(
    {
        "content",
        "model",
        "usage",
        "raw_response",
        "pricing_model",
        "provider_cost",
        "provider_cost_source",
    }
)


def _rebuild_recorded_response(evidence: ReplayCallEvidence) -> LLMCallResponse:
    """Rebuild the exact typed response DTO a source run recorded for replay."""
    response_data = evidence.response_data
    if response_data is None:
        raise ValueError("Recorded LLM call has no response payload")
    if set(response_data) != _RECORDED_RESPONSE_FIELDS:
        raise ValueError("Recorded LLM response has incomplete fields")
    usage_data = response_data["usage"]
    usage = TokenUsage.from_dict(usage_data)
    if usage.to_dict() != usage_data:
        raise ValueError("Recorded LLM usage is malformed")
    return LLMCallResponse(
        content=response_data["content"],
        model=response_data["model"],
        usage=usage,
        raw_response=response_data["raw_response"],
        pricing_model=response_data["pricing_model"],
        provider_cost=response_data["provider_cost"],
        provider_cost_source=response_data["provider_cost_source"],
    )


def _rebuild_recorded_error(evidence: ReplayCallEvidence) -> LLMCallError:
    """Require precisely the current public error shape, including a boolean retry flag."""
    error = evidence.error_data
    if error is None or set(error) != {
        "type",
        "message",
        "retryable",
        "pricing_model",
        "provider_cost",
        "provider_cost_source",
        "category",
    }:
        raise ValueError("Recorded LLM error lacks a complete public classification")
    if error["category"] is None:
        raise ValueError("Recorded LLM error has no replayable public classification")
    return LLMCallError(
        type=error["type"],
        message=error["message"],
        retryable=error["retryable"],
        pricing_model=error["pricing_model"],
        provider_cost=error["provider_cost"],
        provider_cost_source=error["provider_cost_source"],
        category=error["category"],
    )


def _provider_error(category: LLMErrorCategory, *, service_away: bool = False) -> LLMClientError:
    """Expose only the bounded provider failure, for both dispatch and replay.

    A replay gives no ``service_away``: the record decides there how long a row was tried.
    """
    if category == "rate_limit":
        return RateLimitError(_AUDIT_SAFE_PROVIDER_ERROR)
    if category == "content_policy":
        return ContentPolicyError(_AUDIT_SAFE_PROVIDER_ERROR)
    if category == "context_length":
        return ContextLengthError(_AUDIT_SAFE_PROVIDER_ERROR)
    if category == "server":
        return ServerError(_AUDIT_SAFE_PROVIDER_ERROR, service_away=service_away)
    if category == "network":
        return NetworkError(_AUDIT_SAFE_PROVIDER_ERROR, service_away=service_away)
    return LLMClientError(_AUDIT_SAFE_PROVIDER_ERROR, refusal=refusal_category(category))


def _retained_finish(response: LLMCallResponse) -> str | None:
    """Require a reproducible first choice, including the distinction between missing and null content."""
    if response.content.strip():
        return read_completion_finish_reason(response.raw_response, response.content)
    match response.raw_response:
        case {"choices": [{"message": {"content": content}, "finish_reason": finish}, *_]}:
            if (
                (content is None or isinstance(content, str))
                and (content or "") == response.content
                and (finish is None or isinstance(finish, str))
            ):
                return finish
    raise MalformedResponseError(_INVALID_EVIDENCE, reason=MalformedResponseReason.COMPLETION_ENVELOPE)


def _completion_rejection(response: LLMCallResponse, finish: str | None, completion_check: CompletionCheck | None) -> LLMClientError | None:
    """Failures raised by the SDK client. Nonblank finish decisions go to the caller."""
    if _completion_declares_refusal(response.raw_response):
        return classify_empty_completion(finish, refused=True)
    if finish == "tool_calls" or (finish in (None, "stop") and completion_declares_tools(response.raw_response)):
        return classify_empty_completion("tool_calls", refused=False)
    if completion_declares_error(response.raw_response):
        return apply_output_contract(wire_failure(response.raw_response, COMPLETION_ERROR_MESSAGE), completion_check)
    if not response.content.strip():
        return apply_output_contract(classify_empty_completion(finish, refused=False), completion_check)
    return None


def _check_replayed_rejection(error: LLMCallError, rejection: LLMClientError, *, wire_type: str | None = None) -> None:
    """Check the exact owned verdict. A generic response-processing record is insufficient."""
    if (
        error.type != (wire_type or type(rejection).__name__)
        or error.message != str(rejection)
        or error.category != rejection.category
        or error.retryable is not rejection.retryable
    ):
        raise ValueError("Recorded LLM response-processing classification disagrees with its evidence")


def _replay_without_response(error: LLMCallError, completion_check: CompletionCheck | None) -> LLMClientError:
    """Only dispatch, decoding, serialization and image-policy errors may lack a response."""
    if error.type == "ResponseProcessingError":
        if error.message in (_INVALID_RESPONSE_JSON, _SERIALIZATION_FAILED, _CONVERSION_FAILED):
            rejection: LLMClientError = MalformedGenerationError("malformed_response", message=error.message)
        elif error.message == EMPTY_COMPLETION_FILTERED_MESSAGE:
            rejection = classify_empty_completion("content_filter", refused=False)
        elif error.message == _UNKNOWN_FINISH:
            rejection = LLMClientError(_UNKNOWN_FINISH)
        elif error.message in (EMPTY_COMPLETION_LENGTH_MESSAGE, "response_truncated"):
            rejection = apply_output_contract(EmptyCompletionError(EMPTY_COMPLETION_LENGTH_MESSAGE), completion_check)
        else:
            raise ValueError("Recorded LLM response-processing error has no replayable classification")
        _check_replayed_rejection(error, rejection, wire_type="ResponseProcessingError")
        return rejection
    if error.type == "ImageResponsePolicyError":
        if error.message != _AUDIT_SAFE_IMAGE_ERROR or error.retryable or error.category != "response_processing":
            raise ValueError("Recorded LLM image-policy classification is invalid")
        return LLMClientError(_AUDIT_SAFE_IMAGE_ERROR)
    if error.message != _AUDIT_SAFE_PROVIDER_ERROR or error.category is None or error.category == "response_processing":
        raise ValueError("Recorded LLM classification requires a response payload")
    provider_error = _provider_error(error.category)
    if error.retryable is not provider_error.retryable:
        raise ValueError("Recorded LLM error classification disagrees with retryability")
    return provider_error


def _read_replay_outcome(
    evidence: ReplayCallEvidence, completion_check: CompletionCheck | None, *, header_refused: bool
) -> tuple[LLMCallResponse | RawCallPayload | None, LLMCallError | None, LLMClientError | contract_errors.LimiterWaitExceeded | None]:
    """Recover what to record and whether to raise, before copying any source evidence."""
    error_data = evidence.error_data
    if header_refused or (error_data is not None and "type" in error_data and error_data["type"] == InvalidHTTPHeaderValue.__name__):
        # Explicit options are refused before the limiter. A provider environment
        # check can also refuse after acquisition and retain its measured wait.
        header_error = LLMCallError.invalid_header()
        if (
            evidence.status is not CallStatus.ERROR
            or evidence.response_data is not None
            or evidence.token_usage != UNKNOWN_TOKEN_USAGE
            or evidence.latency_ms is not None
            or (header_refused and evidence.limiter_wait_ms is not None)
            or canonical_json(error_data) != canonical_json(header_error.to_dict())
        ):
            raise contract_errors.AuditIntegrityError("Replayed LLM header refusal has inconsistent no-send evidence")
        return None, header_error, LLMClientError(header_error.message)
    if error_data is not None and "type" in error_data and error_data["type"] == contract_errors.LimiterWaitExceeded.__name__:
        refusal = contract_errors.LimiterWaitExceeded.from_audit_dict(error_data)
        refusal_error = LLMCallError.from_limiter_refusal(refusal)
        if (
            evidence.status is not CallStatus.ERROR
            or evidence.response_data is not None
            or evidence.token_usage != UNKNOWN_TOKEN_USAGE
            or evidence.latency_ms is not None
            or evidence.limiter_wait_ms is None
            or error_data != refusal_error.to_dict()
        ):
            raise contract_errors.AuditIntegrityError("Replayed LLM limiter refusal has inconsistent no-send evidence")
        return None, refusal_error, refusal
    error = None
    if evidence.status is CallStatus.ERROR:
        try:
            error = _rebuild_recorded_error(evidence)
        except (TypeError, ValueError) as exc:
            if evidence.response_data is not None:
                raise contract_errors.AuditIntegrityError("Replayed LLM call has invalid terminal error evidence") from exc
            raise
        if evidence.response_data is None:
            rejection = _replay_without_response(error, completion_check)
            # Only conversion, serialization and image rejection can occur
            # after the SDK has supplied usage, including a measured zero.
            if error.message in (_AUDIT_SAFE_PROVIDER_ERROR, _INVALID_RESPONSE_JSON) and (
                error.provider_cost is not None or evidence.token_usage.has_data
            ):
                raise contract_errors.AuditIntegrityError("Replayed LLM error has usage from before a response was observed")
            return None, error, rejection
        if error.type == "ResponseProcessingError":
            raise ValueError("Recorded LLM response-processing classification cannot include a response")
        if error.type == MALFORMED_COMPLETION_ERROR_TYPE and error.message != CompletionVerdict.UNEXPECTED_FINISH.value:
            if set(evidence.response_data) == _RECORDED_RESPONSE_FIELDS:
                raise ValueError("Recorded wire failure has a typed completion payload")
            raw = RawCallPayload(evidence.response_data)
            # A malformed envelope retains the provider snapshot, including any
            # explicit stop. Only the writer's bounded wire diagnoses are valid.
            diagnostic = (
                error.message
                if error.message in (_INVALID_MODEL_OR_CHOICES, _MISSING_ATTRIBUTE, _INVALID_CONTENT, _INVALID_EVIDENCE)
                else _INVALID_EVIDENCE
            )
            rejection = apply_output_contract(wire_failure(raw.data, diagnostic), completion_check)
            _check_replayed_rejection(error, rejection, wire_type=MALFORMED_COMPLETION_ERROR_TYPE)
            return raw, error, rejection
    elif evidence.status is not CallStatus.SUCCESS or evidence.error_data is not None:
        raise ValueError("Recorded LLM call has an unsupported status or error payload")

    try:
        response = _rebuild_recorded_response(evidence)
        if error is not None and (
            error.pricing_model != response.pricing_model
            or error.provider_cost != response.provider_cost
            or error.provider_cost_source != response.provider_cost_source
        ):
            raise contract_errors.AuditIntegrityError("Replayed LLM error pricing differs from the retained response")
        if error is not None and error.type == "EmptyChoicesError":
            match response.raw_response:
                case {"choices": []} if response.content == "":
                    rejection = MalformedGenerationError("malformed_response", message=_EMPTY_CHOICES)
                    _check_replayed_rejection(error, rejection, wire_type="EmptyChoicesError")
                    return response, error, rejection
            raise ValueError("Recorded empty choices classification disagrees with the response")
        finish = _retained_finish(response)
    except (TypeError, ValueError, MalformedResponseError) as exc:
        if evidence.status is CallStatus.SUCCESS:
            raise contract_errors.AuditIntegrityError("Replayed LLM call has unreadable completion evidence") from exc
        raise ValueError("Recorded LLM error has unreadable completion evidence") from exc
    if not response.content.strip() and error is None:
        raise ValueError("Recorded LLM success has empty content")
    failure = _completion_rejection(response, finish, completion_check)
    if failure is not None:
        if error is None:
            raise contract_errors.AuditIntegrityError("Replayed LLM call has contradictory usable-response classification")
        _check_replayed_rejection(error, failure)
        return response, error, failure

    expected = completion_error(finish, response, completion_check)
    if canonical_json(None if error is None else error.to_dict()) != canonical_json(None if expected is None else expected.to_dict()):
        if error is not None and error.type in {"EmptyCompletionError", "FilteredCompletionError"}:
            raise ValueError("Recorded empty completion disagrees with a nonblank response")
        raise contract_errors.AuditIntegrityError("Replayed LLM call has contradictory usable-response classification")
    return response, error, None


class AuditedLLMClient(AuditedClientBase):
    """LLM client that automatically records all calls to audit trail.

    Wraps an OpenAI-compatible client to ensure every LLM call is
    recorded to the Landscape audit trail. Supports:
    - Automatic request/response recording
    - Latency measurement
    - Error recording with retry classification
    - Token usage tracking
    - Telemetry emission after successful audit recording
    - Rate limiting (when limiter provided)

    Example:
        client = AuditedLLMClient(
            execution=execution_repo,
            state_id=state_id,
            run_id=run_id,
            telemetry_emit=telemetry_emit,
            underlying_client=openai.OpenAI(api_key="..."),
            provider="openai",
            limiter=registry.get_limiter("openai"),
        )

        response = client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )
        print(response.content)
    """

    def __init__(
        self,
        execution: CallRecorder,
        state_id: str | None,
        run_id: str,
        telemetry_emit: TelemetryEmitCallback,
        underlying_client: Any,  # openai.OpenAI or openai.AzureOpenAI
        *,
        provider: str = "openai",
        pricing_model: str | None = None,
        limiter: LimiterProtocol | None = None,
        token_id: str | None = None,
        operation_id: str | None = None,
        coordination_token: CoordinationToken | None = None,
        member_token: WorkerMembershipToken | None = None,
        work_item: TokenWorkItem | None = None,
        llm_call_governance: LLMCallGovernance | None = None,
        max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens",
        call_mode_session: CallModeSession | None = None,
        provider_header_check: Callable[[], None] | None = None,
    ) -> None:
        """Initialize audited LLM client.

        Args:
            execution: CallRecorder for audit trail storage
            state_id: Node state ID to associate calls with
            run_id: Pipeline run ID for telemetry correlation
            telemetry_emit: Callback to emit telemetry events
            underlying_client: OpenAI-compatible client instance
            provider: Provider name for audit trail (default: "openai")
            limiter: Optional rate limiter for throttling requests
            token_id: Optional token identity for telemetry correlation
            operation_id: Optional operation parent for runtime preflight calls
            provider_header_check: Recheck provider-specific headers after any
                limiter wait and before chargeable SDK admission.
            max_tokens_param: Wire name the output budget is sent and recorded
                under. Reasoning deployments reject ``max_tokens`` and require
                ``max_completion_tokens``; the choice is the provider's, never
                inferred from the model name.
        """
        super().__init__(
            execution,
            state_id,
            run_id,
            telemetry_emit,
            operation_id=operation_id,
            limiter=limiter,
            token_id=token_id,
            coordination_token=coordination_token,
            member_token=member_token,
            work_item=work_item,
            llm_call_governance=llm_call_governance,
        )
        self._client = underlying_client
        self._provider = provider
        self._pricing_model = pricing_model
        self._max_tokens_param = max_tokens_param
        self._call_mode_session = call_mode_session
        self._provider_header_check = provider_header_check

    def _replay_completion(
        self,
        *,
        messages: Sequence[ChatMessage],
        request_dto: LLMCallRequest,
        header_refused: bool,
        call_index: int,
        approved_prompt_artifact_hash: str | None,
        completion_check: CompletionCheck | None,
        timing: CallTiming,
    ) -> LLMResponse:
        """Recompute the semantic decision before appending a linked replay call."""
        session = self._call_mode_session
        if session is None or session.mode is not RunMode.REPLAY:
            raise RuntimeError("LLM replay requested without a replay session")
        evidence = session.replay_call(
            call_type=CallType.LLM,
            request_data=request_dto.to_dict(),
            current_state_id=self._state_id,
            current_operation_id=self._operation_id,
            current_call_index=call_index,
        )
        # Check retained input before parsing, including malformed error evidence.
        for payload in (evidence.response_data, evidence.error_data):
            if payload is not None and not image_response_is_audit_safe(messages, RawCallPayload(payload)):
                raise contract_errors.AuditIntegrityError("Recorded LLM evidence violates image audit policy")
        response, error, rejection = _read_replay_outcome(evidence, completion_check, header_refused=header_refused)
        timing.latency_ms = evidence.latency_ms
        timing.limiter_wait_ms = evidence.limiter_wait_ms
        usage = response.usage if isinstance(response, LLMCallResponse) else evidence.token_usage
        if isinstance(response, RawCallPayload) and "usage" in response.data:
            # A malformed snapshot can omit or change counters captured by the
            # SDK before serialization. Only recover fields absent from the row.
            extra = TokenUsage.from_dict(response.data["usage"])
            usage = replace(
                usage,
                reported_total=extra.reported_total,
                cache_creation_input_tokens=extra.cache_creation_input_tokens,
                cache_read_input_tokens=extra.cache_read_input_tokens,
            )
        call = self._record_image_call(
            messages=messages,
            call_index=call_index,
            call_type=CallType.LLM,
            status=evidence.status,
            request_data=request_dto,
            response_data=response,
            error=error,
            timing=timing,
            approved_prompt_artifact_hash=approved_prompt_artifact_hash,
            token_usage=usage,
            source_call_id=evidence.source_call_id,
        )
        self._emit_telemetry_after_audit(
            call_status=evidence.status,
            timing=timing,
            request_data=request_dto.to_dict(),
            request_payload=request_dto,
            response_data=None if response is None else response.to_dict(),
            response_payload=response,
            token_usage=usage if usage.has_data else None,
        )
        if rejection is not None:
            if isinstance(rejection, LLMClientError):
                rejection.call_id = call.call_id
            raise rejection
        if not isinstance(response, LLMCallResponse):
            raise contract_errors.AuditIntegrityError("Replayed completion lacks its typed response")
        return LLMResponse(
            content=response.content,
            model=response.model,
            usage=usage,
            latency_ms=timing.latency_ms,
            raw_response=response.raw_response,
            call_id=call.call_id,
        )

    def _record_image_call(
        self,
        *,
        messages: Sequence[ChatMessage],
        call_index: int,
        call_type: CallType,
        status: CallStatus,
        request_data: CallPayload,
        timing: CallTiming,
        response_data: CallPayload | None = None,
        error: CallPayload | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        llm_call_attempt: str | None = None,
        source_call_id: str | None = None,
        image_rejected: bool = False,
        pending: PendingCall | None = None,
    ) -> Call:
        image_rejected = image_rejected or any(
            payload is not None and not image_response_is_audit_safe(messages, payload) for payload in (response_data, error)
        )
        if image_rejected:
            if self._call_mode_session is not None and self._call_mode_session.mode is RunMode.REPLAY:
                raise contract_errors.AuditIntegrityError("Recorded LLM evidence violates image audit policy")
            pricing = next((payload for payload in (error, response_data) if isinstance(payload, (LLMCallError, LLMCallResponse))), None)
            pricing_model = None if pricing is None else pricing.pricing_model
            if not image_response_is_audit_safe(messages, RawCallPayload({"pricing_model": pricing_model})):
                pricing_model = None
            status = CallStatus.ERROR
            response_data = None
            error = LLMCallError(
                type="ImageResponsePolicyError",
                message=_AUDIT_SAFE_IMAGE_ERROR,
                retryable=False,
                category="response_processing",
                pricing_model=pricing_model,
                provider_cost=None if pricing is None else pricing.provider_cost,
                provider_cost_source="not_available" if pricing is None else pricing.provider_cost_source,
            )
        call = super()._record_call(
            pending=pending,
            call_index=call_index,
            call_type=call_type,
            status=status,
            request_data=request_data,
            response_data=response_data,
            error=error,
            latency_ms=timing.latency_ms,
            limiter_wait_ms=timing.limiter_wait_ms,
            approved_prompt_artifact_hash=approved_prompt_artifact_hash,
            token_usage=token_usage,
            llm_call_attempt=llm_call_attempt,
            source_call_id=source_call_id,
        )
        session = self._call_mode_session
        if session is not None and session.mode is RunMode.VERIFY:
            session.verify_call(
                call_type=call_type,
                request_data=request_data.to_dict(),
                current_state_id=self._state_id,
                current_operation_id=self._operation_id,
                current_call_index=call_index,
                current_call_id=call.call_id,
                live_status=status,
                live_response_data=None if response_data is None else response_data.to_dict(),
                live_error_data=None if error is None else error.to_dict(),
            )
        if image_rejected:
            self._emit_telemetry_after_audit(
                call_status=CallStatus.ERROR,
                timing=timing,
                request_data=request_data.to_dict(),
                request_payload=request_data,
                response_data=None,
                response_payload=None,
                token_usage=token_usage if token_usage.has_data else None,
            )
            image_error = LLMClientError(_AUDIT_SAFE_IMAGE_ERROR)
            image_error.call_id = call.call_id
            raise image_error from None
        return call

    def _emit_telemetry_after_audit(
        self,
        *,
        call_status: CallStatus,
        timing: CallTiming,
        request_data: Mapping[str, Any],
        request_payload: CallPayload,
        response_data: Mapping[str, Any] | None,
        response_payload: CallPayload | None,
        token_usage: TokenUsage | None,
    ) -> None:
        """Emit LLM telemetry after audit recording, crashing on programmer bugs.

        Telemetry is best-effort operational visibility emitted *after* the
        authoritative Landscape record already succeeded (telemetry primacy
        order). This is the single named best-effort path for the LLM client:
        Tier-1 audit-integrity violations and programming errors re-raise (they
        are bugs in our code and must crash). Other callback failures are
        acknowledged through the last-resort logger without changing the
        already-audited call outcome.
        The telemetry callback is a bare ``Callable`` supplied by the caller, so
        the residual catch cannot be narrowed to a typed telemetry error. Event
        construction — hashing included — happens BEFORE the try: a failure
        there is a first-party bug and crashes without ever entering the
        best-effort containment below, which wraps only the callback delivery.
        """
        event = ExternalCallCompleted(
            timestamp=datetime.now(UTC),
            run_id=self._run_id,
            call_type=CallType.LLM,
            provider=self._provider,
            status=call_status,
            latency_ms=timing.latency_ms,
            limiter_wait_ms=timing.limiter_wait_ms,
            state_id=self._telemetry_state_id(),
            operation_id=self._telemetry_operation_id(),
            token_id=self._telemetry_token_id(),
            request_hash=stable_hash(request_data),
            response_hash=stable_hash(response_data) if response_data is not None else None,
            request_payload=request_payload,
            response_payload=response_payload,
            token_usage=token_usage,
        )
        try:
            self._telemetry_emit(event)
        except contract_errors.TIER_1_ERRORS:
            raise  # System bugs and audit integrity violations must crash
        except (TypeError, AttributeError, KeyError, NameError):
            raise  # Programming errors must crash
        except Exception as tel_err:
            # Telemetry failure must not corrupt the audited call flow — Landscape
            # already holds the authoritative record; telemetry is best-effort.
            logger.warning(
                "telemetry_emit_failed",
                error_type=type(tel_err).__name__,
                run_id=self._run_id,
                state_id=self._telemetry_state_id(),
                operation_id=self._telemetry_operation_id(),
                call_type="llm",
            )

    @staticmethod
    def _header_options_admissible(header_options: Sequence[object]) -> bool:
        try:
            for header_option in header_options:
                require_provider_headers(header_option)
        except InvalidHTTPHeaderValue:
            return False
        return True

    def _provider_headers_admissible(self) -> bool:
        if self._provider_header_check is not None:
            try:
                self._provider_header_check()
            except InvalidHTTPHeaderValue:
                return False
        return True

    @classmethod
    def _header_audited_request(
        cls,
        *,
        model: str,
        messages: Sequence[ChatMessage],
        temperature: float | None,
        provider: str,
        max_tokens: int | None,
        max_tokens_param: str,
        **kwargs: Any,
    ) -> tuple[bool, LLMCallRequest]:
        """Build the audited request; inadmissible header options are recorded by their refusal code only."""
        refused = not cls._header_options_admissible([kwargs[field] for field in _HEADER_OPTION_FIELDS if field in kwargs])
        audited = (
            {key: InvalidHTTPHeaderValue.code if key in _HEADER_OPTION_FIELDS else value for key, value in kwargs.items()}
            if refused
            else kwargs
        )
        request = build_llm_call_request(
            model=model,
            messages=messages,
            temperature=temperature,
            provider=provider,
            max_tokens=max_tokens,
            max_tokens_param=max_tokens_param,
            **audited,
        )
        return refused, request

    def chat_completion(
        self,
        model: str,
        messages: Sequence[ChatMessage],
        *,
        temperature: float | None = 0.0,
        max_tokens: int | None = None,
        approved_prompt_artifact_hash: str | None = None,
        completion_check: CompletionCheck | None = None,
        timing: CallTiming | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Make chat completion call with automatic audit recording.

        Args:
            model: Model identifier (e.g., "gpt-4", "gpt-3.5-turbo")
            messages: Ordered chat messages. The SDK sees the wire projection
                (base64 image data URIs); the audit trail sees the bytes-free
                projection.
            temperature: Sampling temperature (default: 0.0 for determinism).
                None omits the parameter so the provider default applies —
                reasoning deployments reject any explicit value.
            max_tokens: Maximum tokens to generate (optional), sent under
                this client's ``max_tokens_param`` wire name
            approved_prompt_artifact_hash: Phase 5b Task 9 cross-DB anchor.
                When the LLM transform is downstream of a resolved
                interpretation event, the runtime reads the SHA-256 from
                ``options.approved_prompt_artifact_hash`` on the node config
                and forwards it here. Persisted to
                ``calls.approved_prompt_artifact_hash`` on every call this
                method records (SUCCESS or ERROR), making the cross-DB
                hash join discoverable from any LLM-call audit row.
                ``None`` for non-interpretation LLM transforms.
            completion_check: Validate declared output before recording the
                semantic call. This is local and never sent to the SDK.
            timing: Optional output for this attempt's provider latency and
                limiter wait, including failures and replay.
            **kwargs: Additional arguments passed to the underlying client

        Returns:
            LLMResponse with content, model, usage, and latency

        Raises:
            LimiterWaitExceeded: A configured wait cap prevented dispatch.
            RateLimitError: If rate limited (retryable)
            LLMClientError: For other errors (check retryable flag)
        """
        if timing is None:
            timing = CallTiming()
        else:
            timing.latency_ms = timing.limiter_wait_ms = None
        call_index = self._next_call_index()

        # Build request DTO - frozen dataclass ensures construction-time type safety;
        # to_dict() conditionally omits temperature and max_tokens when None (hash-stable).
        # DTO stays alive for typed telemetry payload; dict form used for Landscape hashing.
        header_refused, request_dto = self._header_audited_request(
            model=model,
            messages=messages,
            temperature=temperature,
            provider=self._provider,
            max_tokens=max_tokens,
            max_tokens_param=self._max_tokens_param,
            **kwargs,
        )
        request_data = request_dto.to_dict()

        if self._call_mode_session is not None and self._call_mode_session.mode is RunMode.REPLAY:
            return self._replay_completion(
                messages=messages,
                request_dto=request_dto,
                header_refused=header_refused,
                call_index=call_index,
                approved_prompt_artifact_hash=approved_prompt_artifact_hash,
                completion_check=completion_check,
                timing=timing,
            )

        if self._call_mode_session is not None and self._call_mode_session.mode is RunMode.VERIFY:
            self._call_mode_session.admit_verify_call(
                call_type=CallType.LLM,
                request_data=request_data,
                current_state_id=self._state_id,
                current_operation_id=self._operation_id,
                current_call_index=call_index,
            )

        llm_call_attempt: str | None = None
        pending: PendingCall | None = None
        usage = TokenUsage.unknown()

        pricing_model = self._pricing_model or model
        provider_cost: float | None = None
        provider_cost_source: ComposerLLMProviderCostSource = "not_available"

        def record_sdk_attempt(payload: CallPayload | None, error: LLMCallError | None, *, image_rejected: bool = False) -> str:
            status = CallStatus.SUCCESS if error is None else CallStatus.ERROR
            call = self._record_image_call(
                pending=pending,
                messages=messages,
                llm_call_attempt=llm_call_attempt,
                call_index=call_index,
                call_type=CallType.LLM,
                status=status,
                request_data=request_dto,
                response_data=payload,
                error=error,
                timing=timing,
                approved_prompt_artifact_hash=approved_prompt_artifact_hash,
                token_usage=usage,
                image_rejected=image_rejected,
            )
            self._emit_telemetry_after_audit(
                call_status=status,
                timing=timing,
                request_data=request_data,
                request_payload=request_dto,
                response_data=None if payload is None else payload.to_dict(),
                response_payload=payload,
                token_usage=usage if usage.has_data else None,
            )
            return call.call_id

        def record_rejection(
            error: LLMClientError,
            payload: CallPayload | None,
            *,
            wire_type: str | None = None,
            image_rejected: bool = False,
        ) -> LLMClientError:
            error = apply_output_contract(error, completion_check)
            error.call_id = record_sdk_attempt(
                payload,
                LLMCallError(
                    type=wire_type or type(error).__name__,
                    pricing_model=pricing_model,
                    provider_cost=provider_cost,
                    provider_cost_source=provider_cost_source,
                    message=str(error),
                    retryable=error.retryable,
                    category=error.category,
                ),
                image_rejected=image_rejected,
            )
            return error

        def record_header_refusal() -> LLMClientError:
            error = LLMCallError.invalid_header()
            refusal = LLMClientError(error.message)
            refusal.call_id = record_sdk_attempt(None, error)
            return refusal

        if header_refused:
            raise record_header_refusal() from None

        # SDK admission is chargeable. A local refusal must be recorded before
        # admission, with no provider duration or token usage.
        try:
            self._acquire_rate_limit(timing=timing)
        except contract_errors.LimiterWaitExceeded as refusal:
            record_sdk_attempt(None, LLMCallError.from_limiter_refusal(refusal))
            raise
        if not self._provider_headers_admissible():
            raise record_header_refusal() from None

        # Materialize image bytes only after acquisition. Omit optional sampling
        # parameters when unset because providers may reject explicit JSON null.
        sdk_kwargs: dict[str, Any] = {
            "model": model,
            "messages": wire_messages(messages),
            **kwargs,
        }
        if temperature is not None:
            sdk_kwargs["temperature"] = temperature
        if max_tokens is not None:
            sdk_kwargs[self._max_tokens_param] = max_tokens

        llm_call_attempt = self._before_llm_call()
        # The host can change the provider environment during admission.
        if llm_call_attempt is not None and not self._provider_headers_admissible():
            raise record_header_refusal() from None
        try:
            pending = self._begin_call(
                call_index=call_index,
                call_type=CallType.LLM,
                effect_class=CallEffect.PAID,
                request_data=request_dto,
                approved_prompt_artifact_hash=approved_prompt_artifact_hash,
                llm_call_attempt=llm_call_attempt,
            )
        except InvalidCallRequest as invalid:
            rejected = LLMClientError("LLM request cannot be serialized")
            rejected.call_id = invalid.call_id
            raise rejected from None
        try:
            with timing.provider_call():
                response = self._client.chat.completions.create(**sdk_kwargs)
        except InvalidHTTPHeaderValue:
            # The adapter can reject final headers after admission. Settle the
            # existing attempt with the same value-free no-send evidence.
            raise record_header_refusal() from None
        except ProviderConversionError as conversion_error:
            usage = conversion_error.usage
            provider_cost, provider_cost_source = calculate_missing_provider_cost(usage.to_dict(), pricing_model=pricing_model)
            raise record_rejection(
                _malformed_reply(conversion_error.finish_reason, _CONVERSION_FAILED),
                None,
                wire_type="ResponseProcessingError",
            ) from None
        except (json.JSONDecodeError, UnicodeDecodeError) as decoding_error:
            # Azure raises while decoding the HTTP 200 body, before exposing any usage.
            raise record_rejection(
                MalformedGenerationError("malformed_response", message=_INVALID_RESPONSE_JSON),
                None,
                wire_type="ResponseProcessingError",
                image_rejected=_unsafe_image_diagnostic(messages, decoding_error),
            ) from None
        except Exception as exc:
            status = _http_status(exc)
            configured_address = configured_address_response(exc)
            category = "client" if configured_address else _classify_llm_error(exc)
            provider_error = _provider_error(category, service_away=is_unreachable(exc) or status in SERVICE_AWAY_STATUSES)
            if configured_address:
                provider_error = LLMClientError(CONFIGURED_ADDRESS_ERROR)
            provider_error.call_id = record_sdk_attempt(
                None,
                LLMCallError(
                    type=type(exc).__name__,
                    pricing_model=pricing_model,
                    message=_AUDIT_SAFE_PROVIDER_ERROR,
                    retryable=provider_error.retryable,
                    category=category,
                ),
            )
            # External details remain in the cause for diagnostics only.
            raise provider_error from exc

        # The SDK call consumed a call index and possibly tokens. Capture
        # usage once, even if serialization or admission subsequently fails.
        raw_response = None
        try:
            try:
                provider_usage = response.usage
                usage = _extract_usage_from_provider_response(provider_usage)
                provider_cost, provider_cost_source, _provider_cost_malformed = provider_cost_from_captured_usage(
                    response, provider_usage, pricing_model=pricing_model
                )
            finally:
                raw_response = response.model_dump()
            if not isinstance(raw_response, Mapping):
                raise ValueError("Expected a provider response object")
            # A snapshot with non-finite values cannot reach Landscape hashing.
            canonical_json(raw_response)
        except (TypeError, ValueError, RecursionError, AttributeError) as serialization_error:
            raise record_rejection(
                _unretained_stop(response, raw_response) or wire_failure(raw_response, _SERIALIZATION_FAILED),
                None,
                wire_type="ResponseProcessingError",
                image_rejected=_unsafe_image_diagnostic(messages, serialization_error),
            ) from None

        unretained_stop = _unretained_stop(response, raw_response)
        if unretained_stop is not None:
            # The SDK failed to serialize the decision. As for a failed dump,
            # retain the bounded diagnosis and costs, never a contradictory snapshot.
            raise record_rejection(
                unretained_stop,
                None,
                wire_type="ResponseProcessingError",
                image_rejected=not image_response_is_audit_safe(messages, RawCallPayload(raw_response)),
            )

        def record_invalid_envelope(message: str) -> LLMClientError:
            return record_rejection(
                wire_failure(raw_response, message), RawCallPayload(raw_response), wire_type=MALFORMED_COMPLETION_ERROR_TYPE
            )

        try:
            response_model = _validate_provider_response_model(response.model)
            choices = response.choices
            if not isinstance(choices, list):
                raise ValueError("Expected choices array")
        except (ValueError, AttributeError):
            raise record_invalid_envelope(_INVALID_MODEL_OR_CHOICES) from None

        if not choices:
            if "choices" not in raw_response or raw_response["choices"] != []:
                raise record_invalid_envelope(_INVALID_EVIDENCE)
            raise record_rejection(
                MalformedGenerationError("malformed_response", message=_EMPTY_CHOICES),
                LLMCallResponse(
                    content="",
                    model=response_model,
                    pricing_model=pricing_model,
                    provider_cost=provider_cost,
                    provider_cost_source=provider_cost_source,
                    usage=usage,
                    raw_response=raw_response,
                ),
                wire_type="EmptyChoicesError",
            )

        try:
            content = choices[0].message.content
            finish_reason = choices[0].finish_reason
        except AttributeError:
            raise record_invalid_envelope(_MISSING_ATTRIBUTE) from None
        if content is not None and type(content) is not str:
            raise record_invalid_envelope(_INVALID_CONTENT)

        response_dto = LLMCallResponse(
            content="" if content is None else content,
            model=response_model,
            pricing_model=pricing_model,
            provider_cost=provider_cost,
            provider_cost_source=provider_cost_source,
            usage=usage,
            raw_response=raw_response,
        )
        try:
            retained_finish = _retained_finish(response_dto)
        except MalformedResponseError:
            raise record_invalid_envelope(_INVALID_EVIDENCE) from None
        if retained_finish != finish_reason:
            raise record_invalid_envelope(_INVALID_EVIDENCE)

        rejection = _completion_rejection(response_dto, retained_finish, completion_check)
        if rejection is not None:
            raise record_rejection(rejection, response_dto)
        verdict_error = completion_error(retained_finish, response_dto, completion_check)
        call_id = record_sdk_attempt(response_dto, verdict_error)
        return LLMResponse(
            content=response_dto.content,
            model=response_model,
            usage=usage,
            latency_ms=timing.latency_ms,
            raw_response=response_dto.raw_response,
            call_id=call_id,
        )
