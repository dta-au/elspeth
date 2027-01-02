"""OpenRouter LLM provider.

Handles raw HTTP transport with full Tier 3 boundary validation:
- JSON parsing with NaN/Infinity rejection
- Content extraction from choices[0].message.content
- Missing content with explicit refusal or filtering → ContentPolicyError
- Malformed, unexplained missing, or budget-exhausted output → LLMClientError
- Non-finite usage values → LLMClientError
- HTTP status code → typed exception mapping

Client caching is per-audit-parent with a threading lock. Uses AuditedHTTPClient
for transport-level HTTP audit recording and records a logical LLM call row for
chat-completion semantics.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from threading import Lock
from typing import TYPE_CHECKING, Any, ClassVar, Literal

import httpx
import structlog
from pydantic import Field, field_validator

from elspeth.contracts.audit_protocols import PluginAuditWriter
from elspeth.contracts.call_data import LLMCallRequest
from elspeth.contracts.call_dispatch import InvalidCallRequest
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.chat_parts import ChatMessage, audit_messages, image_response_is_audit_safe, wire_messages
from elspeth.contracts.completion_verdict import CompletionCheck
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import LimiterWaitExceeded, LimiterWaitInterrupted
from elspeth.contracts.generation import model_refusal
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue, require_bearer_token
from elspeth.contracts.known_sent_values import KnownSentValues
from elspeth.contracts.malformed_response import MalformedResponseError, MalformedResponseReason, ResponseRefusedError
from elspeth.contracts.token_usage import TokenUsage
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.contracts.value_source import ValueSource
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.infrastructure.clients.http import (
    AuditedHTTPClient,
    HTTPResponseAuditRejectedError,
    HTTPResponseBodyRefused,
)
from elspeth.plugins.infrastructure.clients.llm import (
    CONTEXT_LENGTH_PATTERNS,
    SERVICE_AWAY_STATUSES,
    ContextLengthError,
    LLMClientError,
    MalformedGenerationError,
    NetworkError,
    RateLimitError,
    ServerError,
    _completion_declares_refusal,
    apply_output_contract,
    classify_empty_completion,
    completion_declares_tools,
    is_unreachable,
    wire_failure,
)
from elspeth.plugins.infrastructure.clients.response_text import ResponseAdmissionError, decode_response_text
from elspeth.plugins.infrastructure.telemetry import emit_resource_cleanup_failed
from elspeth.plugins.llm.config_validation import (
    OPENROUTER_BASE_URL,
    OPENROUTER_BASE_URL_APPLIES_WHEN,
    OPENROUTER_MODEL_VALUE_SOURCES,
    normalize_openrouter_base_url,
    validate_openrouter_base_url,
)
from elspeth.plugins.transforms.llm.base import LLMConfig
from elspeth.plugins.transforms.llm.provider import (
    CompletionParser,
    LLMAuditParent,
    LLMQueryResult,
    ParsedFinishReason,
    check_smoke_finish,
    parse_finish_reason,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from elspeth.contracts.call_mode import CallModeSession
    from elspeth.plugins.infrastructure.clients.base import TelemetryEmitCallback

__all__ = [
    "OPENROUTER_APP_REFERER",
    "OPENROUTER_APP_TITLE",
    "OPENROUTER_BASE_URL",
    "OPENROUTER_BASE_URL_APPLIES_WHEN",
    "OpenRouterConfig",
    "OpenRouterLLMProvider",
    "normalize_openrouter_base_url",
]


OPENROUTER_APP_REFERER = "https://github.com/dta-au/elspeth"
"""Canonical public project URL used for OpenRouter app attribution."""

OPENROUTER_APP_TITLE = "Elspeth"
"""Canonical OpenRouter app display title."""

logger = structlog.get_logger(__name__)

# Bound the complete completion envelope independently of provider token limits.
# 16 MiB leaves room for large completions and JSON metadata while the streamed
# decoded and encoded ceilings also bound compressed responses and audit copies.
_MAX_RESPONSE_BODY_BYTES = 16 * 1024 * 1024
_MAX_ENCODED_RESPONSE_BYTES = 16 * 1024 * 1024


def _summarize_http_error_body(response: httpx.Response) -> tuple[str, str]:
    """Return private classification text and a redacted diagnostic suffix.

    Provider response bodies are Tier-3 remote text and can contain credentials,
    request echoes, or private provider diagnostics. The full HTTP response body
    remains available through the audited call payload; web-visible exception
    text only records bounded metadata that a body existed.
    """
    try:
        body = decode_response_text(response, media="text")
    except (httpx.ResponseNotRead, ResponseAdmissionError):
        return "", ""
    except (MalformedResponseError, ResponseRefusedError):
        # Keep the HTTP status authoritative. Invalid text supplies no evidence
        # of a context-length failure, even if part of it looks like one.
        return "", f" | provider error body redacted (body_present=true; bytes={len(response.content)})" if response.content else ""
    if not body:
        return "", ""
    return body, f" | provider error body redacted (body_present=true; chars={len(body)})"


@trust_boundary(
    tier=3,
    source="OpenRouter chat-completion success body (externally derived)",
    source_param="response",
    suppresses=("R1", "R5"),
    invariant=(
        "raises LLMClientError (or a typed subclass of it) unless the body is a JSON object whose first choice carries "
        "non-empty str content, whose usage values are finite, and whose model is a non-empty str; never echoes body "
        "content into an exception message"
    ),
    test_ref="tests/unit/plugins/llm/test_provider_openrouter.py::test_validate_chat_completion_response_rejects_malformed_bodies",
    test_fingerprint="848eb27c7567682ffdaa9fd292309b8629b1d76799e5e8507e7ec1cdc1f33fef",
)
def _validate_chat_completion_response(
    response: httpx.Response, *, parser: CompletionParser | None = None
) -> tuple[Mapping[str, object], str, TokenUsage, ParsedFinishReason, str]:
    """Parse and validate an OpenRouter chat-completion response body.

    Structural diagnostics such as type and member names are safe to surface;
    response *content* (keys, values, finish_reason text) is never echoed into
    an exception message.
    """
    envelope = (CompletionParser() if parser is None else parser).require(response)
    data, first_choice, message = envelope.data, envelope.choice, envelope.message
    raw_finish_reason = first_choice.get("finish_reason")
    if _completion_declares_refusal(data):
        raise classify_empty_completion(raw_finish_reason, refused=True)
    if raw_finish_reason == "tool_calls" or (raw_finish_reason in (None, "stop") and completion_declares_tools(data)):
        raise classify_empty_completion("tool_calls", refused=False)
    if "content" not in message:
        raise wire_failure(data, "Malformed response structure: message.content")
    content = message["content"]

    if content is not None and not isinstance(content, str):
        raise wire_failure(data, f"Expected string content, got {type(content).__name__}")

    if content is None or not content.strip():
        raise classify_empty_completion(raw_finish_reason, refused=False)

    usage = TokenUsage.from_dict(data.get("usage"))

    finish_reason = parse_finish_reason(str(raw_finish_reason)) if raw_finish_reason is not None else None

    # The provider MUST report which model served the request. Substituting the
    # requested model would fabricate a Tier-3 datum; callers record/use the
    # response model as an audited fact.
    raw_model = data["model"] if "model" in data else None
    if not isinstance(raw_model, str) or not raw_model.strip():
        missing_desc = "missing" if raw_model is None else f"{type(raw_model).__name__}/empty"
        raise wire_failure(
            data,
            f"LLM response 'model' is {missing_desc}, expected non-empty str. Provider returned malformed data at the Tier 3 boundary.",
        )
    response_model = raw_model

    return data, content, usage, finish_reason, response_model


class OpenRouterConfig(LLMConfig):
    """OpenRouter-specific configuration.

    Extends LLMConfig with OpenRouter API settings:
    - api_key (str): OpenRouter API key (required)
    - base_url: API base URL (default: https://openrouter.ai/api/v1)
    - timeout_seconds limits each request to 60 seconds by default. Local
      rate-limiter waits are excluded and have an optional operator-set cap.

    Tier 2 tracing:
    - tracing: Optional Langfuse configuration (azure_ai not supported for OpenRouter)
    """

    # OpenRouter configs always have provider="openrouter" — narrowed Literal prevents misconfiguration
    provider: Literal["openrouter"] = Field(default="openrouter", description="LLM provider")

    # Override base model to make it required — OpenRouter has no deployment_name fallback
    model: str = Field(..., description="Model identifier (e.g., 'openai/gpt-4o')")

    api_key: str = Field(..., description="OpenRouter API key", repr=False, json_schema_extra={"elspeth_secret_config": True})
    base_url: str = Field(
        default=OPENROUTER_BASE_URL,
        description="OpenRouter API base URL",
        repr=False,
    )
    timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        description=(
            "Total seconds per provider HTTP request, including DNS lookup, connection, TLS, sending the request "
            "and reading the response. Local rate-limiter waits are excluded. "
            "These waits have no time limit unless the operator sets a default or per-service cap."
        ),
    )

    @field_validator("api_key")
    @classmethod
    def _validate_api_key(cls, value: str) -> str:
        require_bearer_token(value, config_field="api_key")
        return value

    @field_validator("base_url")
    @classmethod
    def _normalize_base_url(cls, value: str) -> str:
        # allow_http_loopback=True: HTTPS is required for real (network-reachable)
        # bearer endpoints, but HTTP is permitted for loopback hosts so the
        # documented local ChaosLLM/OpenAI-compatible dev servers
        # (http://127.0.0.1:8199/v1, used by the shipped examples) validate and
        # run. The bearer token never leaves the local machine, so this does not
        # weaken the "no bearer over plaintext to a remote host" guarantee.
        return validate_openrouter_base_url(value)

    # Catalog membership for ``model`` is enforced as a value-source concern,
    # NOT in config construction: the ``CatalogValueSource`` declaration below
    # is checked by the bundle walker at instantiation
    # (engine/orchestrator/preflight.validate_value_source_compliance) and by the
    # composer's per-node prevalidation
    # (web/composer/tools._prevalidate_plugin_options via
    # check_config_value_sources). Both yield a structured, node-attributed
    # finding with a list_models hint — which the composer repair loop consumes —
    # rather than the opaque construction-time PluginConfigError a model_validator
    # would raise. Keeping it out of construction also keeps OpenRouterConfig
    # deterministically constructible without the optional, runtime-primed
    # catalog being available.

    # Tier 2: Plugin-internal tracing (optional, Langfuse only)
    # Azure AI tracing is NOT supported - it auto-instruments the OpenAI SDK,
    # but OpenRouter uses HTTP directly via httpx.
    tracing: dict[str, Any] | None = Field(
        default=None,
        description="Tier 2 tracing configuration (langfuse only - azure_ai not supported)",
        repr=False,
        json_schema_extra={"elspeth_secret_config": ["connection_string", "public_key", "secret_key"]},
    )

    # Value-source declaration: ``model`` must appear in the OpenRouter
    # slice of ``litellm.model_list``, BUT only when this config targets
    # the canonical OpenRouter endpoint. When an operator overrides
    # ``base_url`` (e.g. to a private HTTPS OpenAI-compatible gateway), the model identifier
    # semantics are owned by that endpoint — not by litellm's OpenRouter
    # slug list. The ``applies_when`` predicate keeps the catalog check
    # in lock-step with the actual HTTP boundary the runtime targets.
    # ClassVar so Pydantic v2 ignores it.
    VALUE_SOURCES: ClassVar[tuple[ValueSource, ...]] = OPENROUTER_MODEL_VALUE_SOURCES


class OpenRouterLLMProvider:
    """OpenRouter provider — raw HTTP with Tier 3 validation.

    Responsibilities:
    1. Create/cache AuditedHTTPClient per audit parent (thread-safe)
    2. Make HTTP POST to /chat/completions
    3. Parse JSON response with NaN rejection
    4. Validate content, usage, finish_reason at Tier 3 boundary
    5. Map HTTP errors to typed exceptions
    6. Record a logical LLM audit row with the validated request/response
    7. Let validated data flow as LLMQueryResult

    The underlying OpenRouter transport is HTTP, so AuditedHTTPClient records
    the raw transport row. The LLM semantic row is recorded here so
    ``calls.approved_prompt_artifact_hash`` remains attached only to
    ``CallType.LLM`` rows.
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = OPENROUTER_BASE_URL,
        timeout_seconds: float = 60.0,
        recorder: PluginAuditWriter,
        run_id: str,
        telemetry_emit: TelemetryEmitCallback,
        limiter: Any = None,
        approved_prompt_artifact_hash: str | None = None,
        llm_call_governance: LLMCallGovernance | None = None,
        pricing_model: str | None = None,
        call_mode_session: CallModeSession | None = None,
    ) -> None:
        # Pre-build auth headers — avoids storing the raw API key as a named attribute
        require_bearer_token(api_key)
        self._request_headers = {
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": OPENROUTER_APP_REFERER,
            "X-OpenRouter-Title": OPENROUTER_APP_TITLE,
        }
        self._known_sent_values = KnownSentValues((api_key,))
        # allow_http_loopback=True: mirror the config field-validator — local
        # loopback dev servers (ChaosLLM at http://127.0.0.1:8199/v1) are
        # permitted; the bearer token stays on the local machine. Remote hosts
        # still require HTTPS.
        self._base_url = validate_openrouter_base_url(base_url)
        self._timeout = timeout_seconds
        self._recorder = recorder
        self._run_id = run_id
        self._telemetry_emit = telemetry_emit
        self._limiter = limiter
        # Phase 5b Task 9 — cross-DB hash anchor. Forwarded to every HTTP
        # post() call so the Landscape ``calls`` row carries the matching
        # SHA-256.
        self._approved_prompt_artifact_hash = approved_prompt_artifact_hash
        self._llm_call_governance = llm_call_governance
        self._pricing_model = pricing_model
        self._call_mode_session = call_mode_session

        # Client cache with reference counting for parallel multi-query safety.
        # Multiple parallel queries share the same row parent, so _get_http_client()
        # returns the same cached client. Reference counting ensures the client is
        # only closed when the last query releases it.
        self._http_clients: dict[str, AuditedHTTPClient] = {}
        self._http_client_refs: dict[str, int] = {}
        self._http_clients_lock = Lock()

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
    ) -> LLMQueryResult:
        """Execute LLM query via OpenRouter HTTP API.

        Full Tier 3 validation pipeline:
        1. HTTP POST with error classification
        2. JSON parse with NaN rejection
        3. Content extraction and null check
        4. Usage validation (non-finite rejection)
        5. Finish reason normalization

        Args:
            response_format: OpenAI-compatible response_format dict
                (e.g., {"type": "json_object"})

        Raises:
            LimiterWaitExceeded: local wait budget exhausted before dispatch (not retryable)
            RateLimitError: HTTP 429 (retryable)
            ServerError: HTTP 5xx (retryable)
            NetworkError: Connection/timeout failures and HTTP 408 (retryable)
            ContentPolicyError: Missing content with explicit provider refusal
                or filtering (not retryable)
            MalformedGenerationError: A bounded re-request can satisfy the contract
            LLMClientError: Other failures (not retryable)
        """
        cache_key = audit_parent.cache_key
        llm_request_payload = self._build_llm_request_payload(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
        )
        audit = audit_parent.admit_http_completion(
            self._recorder,
            request=llm_request_payload,
            timing=timing,
            pricing_model=self._pricing_model,
            approved_prompt_artifact_hash=self._approved_prompt_artifact_hash,
            call_mode_session=self._call_mode_session,
            governance=self._llm_call_governance,
        )
        http_client = self._get_http_client(audit_parent)
        primary_error: BaseException | None = None
        parser = CompletionParser()
        try:
            # Build request body
            wire = wire_messages(messages)
            request_body: dict[str, Any] = {
                "model": model,
                "messages": wire,
            }
            if temperature is not None:
                request_body["temperature"] = temperature
            if max_tokens is not None:
                request_body["max_tokens"] = max_tokens
            if response_format is not None:
                request_body["response_format"] = response_format

            # HTTP call — raise_for_status for error classification
            try:
                response = http_client.post(
                    "/chat/completions",
                    response_classifier=parser.transport.classify,
                    timing=audit.timing,
                    begin_completion=audit.begin,
                    json=request_body,
                    audit_json={**request_body, "messages": audit_messages(messages)},
                    response_admission=lambda response, body: image_response_is_audit_safe(messages, response, body=body),
                    headers={"Content-Type": "application/json"},
                )
                response.raise_for_status()
            except httpx.HTTPStatusError as e:
                valid = parser.observe_error(e.response)
                declared = wire_failure(parser.data, "OpenRouter request failed")
                status_code = e.response.status_code
                # Whatever its body says, a 429 means: try again later.
                if status_code != 429 and not declared.retryable:
                    raise declared from e
                body, detail = _summarize_http_error_body(e.response)
                code = None
                match parser.data:
                    case {"error": {"code": str() as reported}} if valid:
                        code = reported
                if refusal := model_refusal(status_code, code=code):
                    raise LLMClientError(f"HTTP {status_code}{detail}", refusal=refusal) from e
                if status_code == 429:
                    raise RateLimitError(f"Rate limited (HTTP {status_code}){detail}") from e
                elif status_code == 408:
                    raise NetworkError(f"Request timed out (HTTP {status_code}){detail}") from e
                elif status_code >= 500:
                    raise ServerError(
                        f"Server error (HTTP {status_code}){detail}", service_away=status_code in SERVICE_AWAY_STATUSES
                    ) from e
                else:
                    # Check response body for context length indicators before
                    # falling through to generic LLMClientError. Imports the shared
                    # pattern tuple so the provider classifier and AuditedLLMClient
                    # cannot drift — adding a wording in one place reaches both.
                    error_body = body.lower()
                    if any(p in error_body for p in CONTEXT_LENGTH_PATTERNS):
                        raise ContextLengthError(
                            f"Context length exceeded{detail}",
                        ) from e
                    raise LLMClientError(
                        f"HTTP {status_code}{detail}",
                        retryable=False,
                    ) from e
            except HTTPResponseAuditRejectedError as e:
                raise LLMClientError("Provider response violated image audit policy", retryable=False) from e
            except HTTPResponseBodyRefused as e:
                if e.response_payload.status_code == 429:
                    raise RateLimitError("Rate limited (HTTP 429)") from e
                if isinstance(e.reason, MalformedResponseReason):
                    raise MalformedGenerationError("malformed_response", message="Provider returned a malformed HTTP body") from e
                raise LLMClientError("Provider response exceeded HTTP transport limits", retryable=False) from e
            except httpx.RequestError as e:
                # Fixed text: httpx/h11 transport errors can quote URLs and
                # bytes the server sent, and this message reaches the audit
                # row, the transform error and Langfuse. The original stays
                # on __cause__.
                raise NetworkError("Network error: OpenRouter request failed", service_away=is_unreachable(e)) from e

            data, content, usage, finish_reason, response_model = _validate_chat_completion_response(response, parser=parser)

            result = LLMQueryResult(
                content=content,
                usage=usage,
                model=response_model,
                finish_reason=finish_reason,
            )
            return audit.record_completion(result, data, completion_check)
        except InvalidCallRequest as invalid:
            primary_error = audit.record_invalid_request(invalid)
            raise primary_error from None
        except InvalidHTTPHeaderValue:
            primary_error = audit.record_header_refusal()
            raise primary_error from None
        except (LLMClientError, LimiterWaitExceeded, LimiterWaitInterrupted) as failure:
            exc = apply_output_contract(failure, completion_check) if isinstance(failure, LLMClientError) else failure
            primary_error = exc
            audit.record_failure(exc, parser)
            if exc is failure:
                raise
            raise exc from failure
        except BaseException as exc:
            primary_error = exc
            audit.record_wait_loss(exc)
            raise
        finally:
            cleanup_failures: list[BaseException] = []
            self._release_http_client(cache_key, on_close_error=cleanup_failures.append)
            if cleanup_failures:
                cleanup_error = cleanup_failures[0]
                emit_resource_cleanup_failed(
                    self._telemetry_emit,
                    run_id=self._run_id,
                    component="openrouter_provider",
                    resource="audited_http_client",
                    error=cleanup_error,
                    suppressed=primary_error is not None,
                    logger=logger,
                    state_id=audit_parent.state_id,
                    token_id=audit_parent.token_id,
                    operation_id=audit_parent.operation_id,
                )
                if primary_error is None:
                    raise cleanup_error

    def _build_llm_request_payload(
        self,
        *,
        model: str,
        messages: Sequence[ChatMessage],
        temperature: float | None,
        max_tokens: int | None,
        response_format: dict[str, Any] | None,
    ) -> LLMCallRequest:
        extra_kwargs: dict[str, Any] = {}
        if response_format is not None:
            extra_kwargs["response_format"] = response_format
        return LLMCallRequest(
            model=model,
            messages=audit_messages(messages),
            temperature=temperature,
            provider="openrouter",
            max_tokens=max_tokens,
            extra_kwargs=extra_kwargs,
        )

    def runtime_preflight(self, *, operation_id: str, model: str, temperature: float | None, coordination_token: CoordinationToken) -> None:
        """Run a minimal audited OpenRouter call under an operation parent."""
        reply = self.execute_query(
            [ChatMessage(role="user", content="This is a pre-flight smoke test. Please reply with ok.")],
            model=model,
            temperature=temperature,
            # The allowance includes reasoning tokens as well as reply text.
            max_tokens=256,
            audit_parent=LLMAuditParent.for_operation(operation_id=operation_id, coordination_token=coordination_token),
        )
        check_smoke_finish(reply.finish_reason, call_id=reply.call_id)

    def _get_http_client(self, audit_parent: LLMAuditParent) -> AuditedHTTPClient:
        """Get or create AuditedHTTPClient for an audit parent (thread-safe).

        Increments reference count so parallel queries sharing an audit parent
        keep the client alive until the last query releases it.
        """
        cache_key = audit_parent.cache_key
        with self._http_clients_lock:
            if cache_key not in self._http_clients:
                self._http_clients[cache_key] = AuditedHTTPClient(
                    post_effect=CallEffect.PAID,
                    execution=self._recorder,
                    run_id=self._run_id,
                    telemetry_emit=self._telemetry_emit,
                    timeout=self._timeout,
                    base_url=self._base_url,
                    headers=self._request_headers,
                    max_response_body_bytes=_MAX_RESPONSE_BODY_BYTES,
                    max_encoded_response_bytes=_MAX_ENCODED_RESPONSE_BYTES,
                    limiter=self._limiter,
                    call_mode_session=self._call_mode_session,
                    known_sent_values=self._known_sent_values,
                    **audit_parent.client_kwargs(),
                )
                self._http_client_refs[cache_key] = 0
            self._http_client_refs[cache_key] += 1
            return self._http_clients[cache_key]

    def _release_http_client(
        self,
        cache_key: str,
        *,
        on_close_error: Callable[[BaseException], None] | None = None,
    ) -> None:
        """Decrement reference count and close client when last user releases it."""
        client_to_close: AuditedHTTPClient | None = None
        with self._http_clients_lock:
            if cache_key not in self._http_client_refs:
                raise RuntimeError(
                    f"_release_http_client called for unknown cache_key={cache_key!r}. "
                    f"This is a refcount underflow — _get_http_client() was never called "
                    f"for this audit parent, or it was already fully released."
                )
            count = self._http_client_refs[cache_key] - 1
            self._http_client_refs[cache_key] = count
            if count <= 0:
                # Both maps are written together in _get_http_client and the
                # refcount presence was asserted above, so a missing entry
                # here is a real invariant break, not an idempotent release.
                client_to_close = self._http_clients.pop(cache_key)
                del self._http_client_refs[cache_key]
        if client_to_close is not None:
            try:
                client_to_close.close()
            except BaseException as exc:
                if on_close_error is None:
                    raise
                on_close_error(exc)

    def close(self) -> None:
        """Release all cached clients."""
        with self._http_clients_lock:
            for client in self._http_clients.values():
                client.close()
            self._http_clients.clear()
            self._http_client_refs.clear()
