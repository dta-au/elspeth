"""ELSPETH LLM Gateway provider.

Defines :class:`GatewayConfig` (config + schema, Phase 2 Task 2) and
:class:`GatewayLLMProvider` (HTTP transport against the Phase 1 compatibility
gateway, Phase 2 Task 3).

Endpoint validation follows the design's contract:
- HTTPS is required, except the exact loopback form ``http://127.0.0.1:<port>/v1``.
  ``localhost`` and other loopback spellings (``::1``) are deliberately NOT
  treated as the accepted loopback form — only the literal ``127.0.0.1``
  address qualifies.
- Userinfo, query strings, and fragments are rejected outright (userinfo via
  the shared ``validate_credential_safe_https_url`` helper).
- The path must end with the versioned base ``/v1``, with no empty (doubled
  slash), ``.``, or ``..`` segments anywhere in the path — this rejects both
  a path that extends past the versioned base (e.g. ``/v1/extra``) and one
  that spells its way back to ``/v1`` through path tricks (e.g. ``//v1``,
  ``/v1/../v1``).
- The port, if present, must parse cleanly — a malformed port fails at
  config-validation time rather than at connect time.

``GatewayLLMProvider`` implements the current three-method ``LLMProvider``
protocol: it POSTs to ``{endpoint}/chat/completions`` with a static bearer
credential (``GatewayConfig.api_key`` — an already-resolved secret value,
supplied on the config the same way ``AzureOpenAIConfig.api_key`` and
``OpenRouterConfig.api_key`` are; see Phase 2 Task 4's report for why the
gateway's credential seam was reconciled onto this shared convention) and
the ``X-ELSPETH-LLM-Gateway-Contract`` header, validates the echoed contract
header and the response envelope, and maps the gateway's ``error.code``-only
error contract to ELSPETH's existing typed LLM error hierarchy.
``runtime_preflight`` checks gateway readiness (contract major, model alias,
capabilities) THEN performs one bounded real completion — a readiness
document alone is never accepted as proof of health.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from threading import Lock
from typing import TYPE_CHECKING, Any, ClassVar, Literal

import httpx
import structlog
from pydantic import Field, field_validator, model_validator

from elspeth.contracts import CallStatus, CallType, RunMode
from elspeth.contracts.audit_protocols import PluginAuditWriter
from elspeth.contracts.call_data import LLMCallError, LLMCallRequest, LLMCallResponse
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.chat_parts import ChatMessage, audit_messages, image_response_is_audit_safe, wire_messages
from elspeth.contracts.completion_verdict import CompletionCheck, completion_error
from elspeth.contracts.composer_llm_audit import ComposerLLMProviderCostSource
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.malformed_response import (
    MalformedResponseError,
    MalformedResponseReason,
    ResponseRefusedError,
    ResponseRefusedReason,
    ServiceReportedFailureError,
    ServiceReportedFailureReason,
)
from elspeth.contracts.token_usage import TokenUsage
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.contracts.value_source import ValueSource
from elspeth.core.llm_pricing import provider_cost_from_response
from elspeth.plugins.infrastructure.clients.http import (
    AuditedHTTPClient,
    HTTPResponseAuditRejectedError,
    HTTPResponseBodyRefused,
    ResponseClassifier,
    ResponseParse,
)
from elspeth.plugins.infrastructure.clients.llm import (
    ContentPolicyError,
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
    public_llm_error_category,
    wire_failure,
)
from elspeth.plugins.infrastructure.clients.response_text import ResponseAdmissionError, decode_response_text, parse_response_json
from elspeth.plugins.infrastructure.telemetry import emit_resource_cleanup_failed
from elspeth.plugins.llm.config_validation import (
    GATEWAY_MAX_TOKENS_LIMIT,
    GATEWAY_MAX_TOKENS_MIN_EXCLUSIVE,
    GATEWAY_MODEL_MAX_LENGTH,
    GATEWAY_MODEL_MIN_LENGTH,
    GATEWAY_TIMEOUT_MAX_SECONDS,
    GATEWAY_TIMEOUT_MIN_EXCLUSIVE,
    GATEWAY_VALUE_SOURCES,
    GATEWAY_VERSIONED_BASE,
    validate_gateway_capabilities,
    validate_gateway_contract_major,
    validate_gateway_endpoint,
    validate_gateway_single_prompt_structured_output_capability,
    validate_gateway_structured_output_capability,
)
from elspeth.plugins.transforms.llm.base import LLMConfig
from elspeth.plugins.transforms.llm.multi_query import ResponseFormat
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

__all__ = ["GatewayConfig", "GatewayLLMProvider"]

#: The gateway's inbound/outbound contract-major header. Required on every
#: request; the gateway echoes the same header on every response (success or
#: error) so ELSPETH can detect a contract drift on the wire, not just at
#: config time.
_GATEWAY_CONTRACT_HEADER = "X-ELSPETH-LLM-Gateway-Contract"

#: Audit-safe static message used for EVERY exception this provider raises.
#: Per the binding error-mapping contract, ELSPETH maps gateway failures on
#: ``error.code`` only and never surfaces ``error.message`` or any other
#: agency/gateway-controlled text through an exception message — the full
#: response body remains available only through the audited HTTP payload.
_STATIC_GATEWAY_ERROR = "Gateway LLM request failed"

# The gateway permits up to 131072 completion tokens. Leave ample envelope
# headroom while bounding both decoded payloads and compressed transfer bytes.
_MAX_RESPONSE_BODY_BYTES = 16 * 1024 * 1024
_MAX_ENCODED_RESPONSE_BYTES = 16 * 1024 * 1024

logger = structlog.get_logger(__name__)


class GatewayConfig(LLMConfig):
    """Configuration for the ELSPETH LLM Gateway provider.

    The gateway fronts every real upstream agency behind one stable HTTP
    contract (see ``docs/specs/2026-07-30-elspeth-llm-gateway-
    integration-design.md``). ``model`` here is a *logical* alias the
    gateway resolves server-side — it is not a raw upstream model id, so
    unlike OpenRouter there is no authoritative local catalog to validate
    against. The LLM plugin is registered with the value-source walker, so
    every provider variant must still declare its participation contract.
    """

    VALUE_SOURCES: ClassVar[tuple[ValueSource, ...]] = GATEWAY_VALUE_SOURCES

    provider: Literal["gateway"] = Field(default="gateway", description="LLM provider")
    model: str = Field(
        ...,
        min_length=GATEWAY_MODEL_MIN_LENGTH,
        max_length=GATEWAY_MODEL_MAX_LENGTH,
        description="Logical model alias resolved server-side by the gateway",
    )
    endpoint: str = Field(..., description="Gateway base URL; must end with the versioned base path '/v1'", repr=False)
    api_key: str = Field(..., description="Resolved gateway bearer credential", repr=False)
    contract_major: int = Field(
        default=1,
        description="Gateway contract major version this configuration expects",
    )
    required_capabilities: tuple[str, ...] = Field(
        default=(),
        description="Gateway capabilities this configuration requires; closed set",
    )
    timeout_seconds: float = Field(
        default=60.0,
        gt=GATEWAY_TIMEOUT_MIN_EXCLUSIVE,
        le=GATEWAY_TIMEOUT_MAX_SECONDS,
        description="Total wall-clock seconds from dispatch for each provider HTTP request, including DNS, connect, TLS, send, headers, body, and every redirect hop. Rate-limiter waits are bounded separately by the same number of seconds.",
    )
    max_tokens: int | None = Field(
        default=None,
        gt=GATEWAY_MAX_TOKENS_MIN_EXCLUSIVE,
        le=GATEWAY_MAX_TOKENS_LIMIT,
        description="Maximum tokens in response",
    )
    tracing: dict[str, Any] | None = Field(default=None, description="Tier 2 tracing configuration", repr=False)

    @field_validator("endpoint")
    @classmethod
    def _validate_endpoint(cls, value: str) -> str:
        return validate_gateway_endpoint(value)

    @field_validator("contract_major")
    @classmethod
    def _validate_contract_major(cls, value: int) -> int:
        return validate_gateway_contract_major(value)

    @field_validator("required_capabilities")
    @classmethod
    def _validate_required_capabilities(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return validate_gateway_capabilities(value)

    @model_validator(mode="after")
    def _validate_structured_output_capability(self) -> GatewayConfig:
        """Reject a structured request the declared gateway cannot be trusted to serve.

        Multi-query mode declares ``response_format`` per query; single-prompt
        mode declares it at the config top level. Both lower ``output_fields``
        into the same API-native json_schema payload, so both make the same
        capability demand. Resolving the queries here mirrors what
        ``LLMConfig``'s own validators already do.
        """
        if self.queries is None:
            validate_gateway_single_prompt_structured_output_capability(
                self.response_format is ResponseFormat.STRUCTURED,
                self.required_capabilities,
            )
            return self
        structured = tuple(spec.name for spec in self.resolved_queries() if spec.response_format is ResponseFormat.STRUCTURED)
        validate_gateway_structured_output_capability(structured, self.required_capabilities)
        return self


# ---------------------------------------------------------------------------
# GatewayLLMProvider — HTTP transport against the Phase 1 compatibility gateway
# ---------------------------------------------------------------------------


def _contract_matches(response: httpx.Response, contract_major: int) -> bool:
    """Reject a response whose echoed contract header doesn't match ours.

    The gateway echoes ``X-ELSPETH-LLM-Gateway-Contract`` on every response,
    success or error. A missing/mismatched header means ELSPETH and the
    gateway disagree about the wire contract for this reply.
    """
    return _GATEWAY_CONTRACT_HEADER in response.headers and response.headers[_GATEWAY_CONTRACT_HEADER] == str(contract_major)


def _gateway_completion_parser(contract_major: int) -> CompletionParser:
    return CompletionParser(contract_matches=lambda response: _contract_matches(response, contract_major))


@trust_boundary(
    tier=3,
    source="ELSPETH LLM Gateway decoded error envelope (externally derived)",
    source_param="envelope",
    suppresses=("R1", "R5"),
    invariant=(
        "returns envelope.error.code when it is a str and None on any shape failure; "
        "never raises on the envelope and never reads error.message"
    ),
    non_raising=True,
)
def _error_code_from_envelope(envelope: Any) -> str | None:
    """Read only ``error.code`` from a decoded gateway error envelope.

    Never reads ``error.message`` (agency-adjacent free text) or any other
    field. Any shape failure returns ``None`` — callers fail closed
    (non-retryable) rather than raise a second, unrelated exception.
    """
    if not isinstance(envelope, Mapping):
        return None
    error = envelope.get("error")
    if not isinstance(error, Mapping):
        return None
    code = error.get("code")
    return code if isinstance(code, str) else None


#: Gateway error codes that ELSPETH treats as a non-retryable configuration
#: failure — the request itself, the contract, the target model, or a
#: requested capability is wrong, and retrying the identical request cannot
#: change that.
_GATEWAY_NON_RETRYABLE_CONFIG_CODES = frozenset(
    {
        "invalid_request",
        "contract_mismatch",
        "model_not_allowed",
        "capability_unsupported",
        "upstream_unauthorized",
        "upstream_request_rejected",
        "upstream_response_invalid",
        "internal_error",
        # ELSPETH's own static bearer was rejected by the gateway's inbound
        # auth layer — not in the binding mapping table (which covers
        # upstream/agency-facing codes), but named explicitly here rather
        # than left to fall through anonymously to the default branch below,
        # so "our own credential is wrong" is diagnosable from the code path.
        "inbound_authentication_failed",
    }
)

#: Gateway error codes that map to ELSPETH's existing retryable transport/
#: server failure — the gateway or its upstream OAuth/agency call hit a
#: transient condition that may clear on retry.
_GATEWAY_SERVER_ERROR_CODES = frozenset({"upstream_unavailable", "oauth_token_unavailable"})


def _gateway_error_for_code(code: str | None) -> LLMClientError:
    """Map a gateway ``error.code`` to the matching typed ELSPETH exception.

    Binding mapping (see the Phase 2 plan and gateway error contract):
    unknown or missing codes fail closed as non-retryable — a code outside
    the closed vocabulary is itself a contract violation, not a reason to
    guess at retryability.
    """
    if code in _GATEWAY_NON_RETRYABLE_CONFIG_CODES:
        return LLMClientError(_STATIC_GATEWAY_ERROR, retryable=False)
    if code == "context_length_exceeded":
        return ContextLengthError(_STATIC_GATEWAY_ERROR)
    if code == "content_policy_rejected":
        return ContentPolicyError(_STATIC_GATEWAY_ERROR)
    if code == "upstream_rate_limited":
        return RateLimitError(_STATIC_GATEWAY_ERROR)
    if code == "upstream_timeout":
        return NetworkError(_STATIC_GATEWAY_ERROR)
    if code in _GATEWAY_SERVER_ERROR_CODES:
        return ServerError(_STATIC_GATEWAY_ERROR)
    # Unknown / missing code: fail closed, non-retryable.
    return LLMClientError(_STATIC_GATEWAY_ERROR, retryable=False)


def _gateway_wire_failure(envelope: object, message: str) -> LLMClientError:
    """A rejected envelope can still carry a terminal gateway decision."""
    code = _error_code_from_envelope(envelope)
    if code in ("content_policy_rejected", "context_length_exceeded"):
        return _gateway_error_for_code(code)
    return wire_failure(envelope, message)


def _classify_gateway_http_error(response: httpx.Response, contract_major: int, parser: CompletionParser) -> LLMClientError:
    valid = parser.observe_error(response)
    observed = _gateway_wire_failure(parser.data, _STATIC_GATEWAY_ERROR)
    if not observed.retryable:
        return observed
    if not valid:
        # Keep a declared stop even if another field is malformed. An unreadable
        # HTTP error cannot establish a transient gateway code.
        return LLMClientError(_STATIC_GATEWAY_ERROR, retryable=False)
    failure = _gateway_error_for_code(_error_code_from_envelope(parser.data))
    if not failure.retryable:
        return failure
    if not _contract_matches(response, contract_major):
        return observed
    return failure


class _ReadyzRefused(ResponseRefusedError, LLMClientError):
    """The advertised contract, model or capabilities are incompatible."""


class _NotReady(ServiceReportedFailureError, LLMClientError):
    """The gateway reports that it is unavailable."""


@trust_boundary(
    tier=3,
    source="ELSPETH LLM Gateway /readyz document (externally derived)",
    source_param="response",
    suppresses=("R1", "R5"),
    invariant=(
        "accepts only a JSON object reporting ready=true with the configured contract_major, "
        "a well-formed adapter identity block, the configured model alias, and a capabilities list covering every "
        "required capability; never defaults a missing member"
    ),
    test_ref="tests/unit/plugins/llm/test_provider_gateway.py::TestReadyzPayloadBoundary::test_not_ready_document_raises",
    test_fingerprint="358504b1b4521b75a73e9d01023904cedbdc854a8e5734930266cb1925607b1b",
)
def _validate_readyz_payload(
    response: httpx.Response,
    *,
    contract_major: int,
    model: str,
    required_capabilities: tuple[str, ...],
) -> dict[str, str | int]:
    """Parse and validate a ``/readyz`` document against this configuration.

    Per the integration design ("checks gateway readiness, contract major,
    ADAPTER IDENTITY, model alias, and capabilities"), readiness is not just
    ``ready: true`` — every declared member must be present and shaped right.
    The adapter identity block is returned as forensic metadata; it is NOT
    compared against an *expected* identity (that needs a new GatewayConfig
    field, which is out of scope here — see the report).
    """
    payload = parse_response_json(decode_response_text(response, media="json"), check_depth=True)
    reason = MalformedResponseReason.READINESS_DOCUMENT
    if not isinstance(payload, dict):
        raise MalformedResponseError("Gateway readiness response is not a JSON object", reason=reason)

    # A readiness document alone is not health — but an unready document,
    # or one that disagrees with our configuration, is still a config-level
    # failure worth surfacing distinctly from "the actual completion failed"
    # (checked next, in the caller).
    if response.status_code != 200 or type(payload.get("ready")) is not bool:
        raise MalformedResponseError("Gateway readiness status or ready field is invalid", reason=reason)
    if not payload["ready"]:
        raise _NotReady("Gateway reports not ready", reason=ServiceReportedFailureReason.NOT_READY)

    declared_contract_major = payload.get("contract_major")
    # type() is int, not ==: True == 1 == 1.0 in Python, and bool is an int
    # subclass, so equality alone admits a malformed document.
    if type(declared_contract_major) is not int:
        raise MalformedResponseError("Gateway readiness contract_major is malformed", reason=reason)
    if declared_contract_major != contract_major:
        raise _ReadyzRefused(
            "Gateway readiness contract_major does not match configuration", reason=ResponseRefusedReason.CONTRACT_MISMATCH
        )

    adapter = payload.get("adapter")
    if not isinstance(adapter, dict):
        raise MalformedResponseError("Gateway readiness adapter identity block is missing or malformed", reason=reason)

    name = adapter.get("name")
    version = adapter.get("version")
    adapter_api_major = adapter.get("adapter_api_major")
    fingerprint = adapter.get("fingerprint")

    if (
        not isinstance(name, str)
        or not name.strip()
        or not isinstance(version, str)
        or not version.strip()
        # bool is an int subclass — exclude it explicitly, same discipline
        # as TokenUsage.from_dict's non-bool int coercion.
        or not isinstance(adapter_api_major, int)
        or isinstance(adapter_api_major, bool)
        or not isinstance(fingerprint, str)
        or not fingerprint.strip()
    ):
        raise MalformedResponseError("Gateway readiness adapter identity block is missing or malformed", reason=reason)

    model_aliases = payload.get("model_aliases")
    if not isinstance(model_aliases, list) or any(type(alias) is not str for alias in model_aliases):
        raise MalformedResponseError("Gateway readiness model aliases are missing or malformed", reason=reason)

    declared_capabilities = payload.get("capabilities")
    if not isinstance(declared_capabilities, list):
        # Missing/malformed capabilities is a malformed document, NOT an
        # empty declared set — treating it as empty would let a profile with
        # no required_capabilities silently pass against a readyz body that
        # never actually reported any.
        raise MalformedResponseError("Gateway readiness capabilities field is missing or malformed", reason=reason)
    if any(type(capability) is not str for capability in declared_capabilities):
        # Checked before the set arithmetic below: an unhashable element
        # would otherwise escape this boundary as a raw TypeError.
        raise MalformedResponseError("Gateway readiness capabilities field is missing or malformed", reason=reason)
    if model not in model_aliases:
        raise _ReadyzRefused("Gateway readiness does not report the configured model alias", reason=ResponseRefusedReason.MODEL_NOT_SERVED)
    missing = set(required_capabilities) - set(declared_capabilities)
    if missing:
        raise _ReadyzRefused(
            f"Gateway readiness does not report {len(missing)} required capabilit(y/ies)",
            reason=ResponseRefusedReason.CAPABILITY_MISSING,
        )

    return {
        "name": name,
        "version": version,
        "adapter_api_major": adapter_api_major,
        "fingerprint": fingerprint,
    }


@trust_boundary(
    tier=3,
    source="ELSPETH LLM Gateway chat-completion success body (externally derived)",
    source_param="response",
    suppresses=("R1", "R5"),
    invariant=(
        "raises LLMClientError (or a typed subclass of it) unless the body is a JSON object whose first choice carries "
        "non-empty str content, whose usage values are finite, and whose model is a non-empty str; never echoes body "
        "content into an exception message"
    ),
    test_ref="tests/unit/plugins/llm/test_provider_gateway.py::TestSuccessPathLeakGuard::test_sentinel_in_top_level_key_never_leaks",
    test_fingerprint="88c7bc5e12f698e6b96cd00bf73dcbf3542e453e8f0ea9eebb3af96ba8f79bc6",
)
def _validate_gateway_success_response(
    response: httpx.Response,
    *,
    usage_required: bool,
    parser: CompletionParser | None = None,
) -> tuple[Mapping[str, object], str, TokenUsage, ParsedFinishReason, str]:
    """Parse and validate a gateway chat-completion success body.

    Mirrors OpenRouter's Tier 3 validation shape (structural diagnostics
    such as type/key names are safe to surface; response *content* is
    never echoed into an exception message).
    """
    envelope = (CompletionParser() if parser is None else parser).require(response, classify_failure=_gateway_wire_failure)
    data, first_choice, message = envelope.data, envelope.choice, envelope.message
    code = _error_code_from_envelope(data)
    if code in ("content_policy_rejected", "context_length_exceeded"):
        raise _gateway_error_for_code(code)
    raw_finish_reason = first_choice.get("finish_reason")
    if _completion_declares_refusal(data):
        raise classify_empty_completion(raw_finish_reason, refused=True)
    if raw_finish_reason == "tool_calls" or (raw_finish_reason in (None, "stop") and completion_declares_tools(data)):
        raise classify_empty_completion("tool_calls", refused=False)
    if "content" not in message:
        raise wire_failure(data, "Gateway response has a malformed choice structure: message.content")
    content = message["content"]

    if content is not None and not isinstance(content, str):
        raise wire_failure(data, f"Gateway response content is {type(content).__name__}, expected str")
    if content is None or not content.strip():
        raise classify_empty_completion(raw_finish_reason, refused=False)

    raw_usage = data.get("usage")
    if usage_required and raw_usage is None:
        raise wire_failure(data, "Gateway response omitted usage data required by this profile's required_capabilities")
    usage = TokenUsage.from_dict(raw_usage)
    if usage_required and (usage.prompt_tokens is None or usage.completion_tokens is None):
        # TokenUsage.from_dict coerces malformed members to None by design; a
        # profile that requires usage must not accept that coercion as usage.
        raise wire_failure(data, "Gateway response usage data required by this profile's required_capabilities is malformed")

    finish_reason = parse_finish_reason(str(raw_finish_reason)) if raw_finish_reason is not None else None

    raw_model = data["model"] if "model" in data else None
    if not isinstance(raw_model, str) or not raw_model.strip():
        missing_desc = "missing" if raw_model is None else f"{type(raw_model).__name__}/empty"
        raise wire_failure(data, f"Gateway response 'model' is {missing_desc}, expected non-empty str")
    response_model = raw_model

    return data, content, usage, finish_reason, response_model


class GatewayLLMProvider:
    """ELSPETH LLM Gateway provider — HTTP transport with Tier 3 validation.

    Speaks the Phase 1 compatibility gateway's contract major 1: POSTs to
    ``{endpoint}/chat/completions`` with a static bearer credential and the
    ``X-ELSPETH-LLM-Gateway-Contract`` header, validates the echoed contract
    header and the OpenAI-shaped response envelope, and maps the gateway's
    stable error envelope (``error.code`` ONLY — never ``error.message`` or
    any other agency-adjacent text) to ELSPETH's existing typed LLM error
    hierarchy.

    Like OpenRouterLLMProvider, the underlying transport is HTTP, so
    ``AuditedHTTPClient`` records the raw transport row automatically; the
    semantic ``CallType.LLM`` row is recorded here so
    ``calls.approved_prompt_artifact_hash`` remains attached only to
    ``CallType.LLM`` rows.

    ELSPETH owns all retry/pooling/row-level policy — this provider issues
    exactly one HTTP call per ``execute_query()`` and contains no retry loop.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str,
        contract_major: int,
        required_capabilities: tuple[str, ...] = (),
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
        # Re-validate defensively (mirrors OpenRouterLLMProvider): GatewayConfig
        # already enforces this shape at config-construction time, but this
        # provider can also be constructed directly (tests, future callers).
        self._base_url = validate_gateway_endpoint(endpoint)
        self._contract_major = validate_gateway_contract_major(contract_major)
        self._required_capabilities = required_capabilities
        self._usage_required = "usage" in required_capabilities
        # Populated by _check_readyz — forensic-only until a GatewayConfig
        # field pins an *expected* adapter identity (owed; see report).
        self._last_readyz_adapter_identity: dict[str, str | int] | None = None
        # Pre-built auth + contract headers — avoids storing the raw bearer
        # token as a separately named attribute.
        self._request_headers = {
            "Authorization": f"Bearer {api_key}",
            _GATEWAY_CONTRACT_HEADER: str(contract_major),
        }
        self._timeout = timeout_seconds
        self._recorder = recorder
        self._run_id = run_id
        self._telemetry_emit = telemetry_emit
        self._limiter = limiter
        self._approved_prompt_artifact_hash = approved_prompt_artifact_hash
        self._llm_call_governance = llm_call_governance
        self._pricing_model = pricing_model
        self._call_mode_session = call_mode_session

        # Client cache with reference counting for parallel multi-query safety
        # — same pattern as OpenRouterLLMProvider.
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
    ) -> LLMQueryResult:
        """Execute one gateway chat-completion request.

        Raises:
            RateLimitError: gateway ``upstream_rate_limited`` (retryable)
            ServerError: gateway ``upstream_unavailable``/``oauth_token_unavailable`` (retryable)
            NetworkError: transport failure or gateway ``upstream_timeout`` (retryable)
            ContentPolicyError: gateway refusal or filter (not retryable)
            ContextLengthError: gateway ``context_length_exceeded`` (not retryable)
            MalformedGenerationError: the reply failed the completion contract (retryable)
            LLMClientError: every other failure (not retryable)
        """
        cache_key = audit_parent.cache_key
        llm_request_payload = self._build_llm_request_payload(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
        )
        if self._call_mode_session is not None and self._call_mode_session.mode is RunMode.VERIFY:
            self._call_mode_session.preflight_verify_request(
                call_type=CallType.LLM,
                request_data=llm_request_payload.to_dict(),
                current_state_id=audit_parent.state_id,
                current_operation_id=audit_parent.operation_id,
            )
        logical_start = time.perf_counter()

        replaying = self._call_mode_session is not None and self._call_mode_session.mode is RunMode.REPLAY
        attempt_id = self._llm_call_governance.before_call() if self._llm_call_governance is not None and not replaying else None
        http_client = self._get_http_client(audit_parent)
        primary_error: BaseException | None = None
        parser = _gateway_completion_parser(self._contract_major)
        try:
            request_body: dict[str, Any] = {
                "model": model,
                "messages": wire_messages(messages),
            }
            if temperature is not None:
                request_body["temperature"] = temperature
            if max_tokens is not None:
                request_body["max_tokens"] = max_tokens
            if response_format is not None:
                request_body["response_format"] = response_format

            response = self._post_chat_completion(http_client, request_body, messages, response_classifier=parser.transport.classify)
            if not response.is_success:
                raise _classify_gateway_http_error(response, self._contract_major, parser)

            data, content, usage, finish_reason, response_model = _validate_gateway_success_response(
                response, usage_required=self._usage_required, parser=parser
            )

            result = LLMQueryResult(
                content=content,
                usage=usage,
                model=response_model,
                finish_reason=finish_reason,
            )
            call_id = self._record_logical_llm_completion(
                audit_parent=audit_parent,
                started_at=logical_start,
                request_payload=llm_request_payload,
                content=content,
                model=response_model,
                usage=usage,
                raw_response=data,
                finish_reason=finish_reason,
                completion_check=completion_check,
                attempt_id=attempt_id,
            )
            return replace(result, call_id=call_id)
        except LLMClientError as failure:
            exc = apply_output_contract(failure, completion_check)
            primary_error = exc
            observed_cost, observed_cost_source = provider_cost_from_response(parser.data, pricing_model=self._pricing_model or model)
            self._record_logical_llm_error(
                audit_parent=audit_parent,
                started_at=logical_start,
                request_payload=llm_request_payload,
                exc=exc,
                usage=parser.usage,
                provider_cost=observed_cost,
                provider_cost_source=observed_cost_source,
                attempt_id=attempt_id,
            )
            if exc is failure:
                raise
            raise exc from failure
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            cleanup_failures: list[BaseException] = []
            self._release_http_client(cache_key, on_close_error=cleanup_failures.append)
            if cleanup_failures:
                cleanup_error = cleanup_failures[0]
                emit_resource_cleanup_failed(
                    self._telemetry_emit,
                    run_id=self._run_id,
                    component="gateway_provider",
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

    def _post_chat_completion(
        self,
        http_client: AuditedHTTPClient,
        request_body: dict[str, Any],
        messages: Sequence[ChatMessage],
        *,
        response_classifier: ResponseClassifier,
    ) -> httpx.Response:
        """POST one request, mapping transport failures.

        ``httpx.TimeoutException`` is a subclass of ``httpx.RequestError`` —
        the timeout-specific except clause is listed first (mirroring the
        OpenRouter provider's transport handling) so a future refinement
        that gives timeouts distinct handling cannot be silently shadowed by
        the broader ``RequestError`` clause below it.
        """
        try:
            response = http_client.post(
                "/chat/completions",
                response_classifier=response_classifier,
                json=request_body,
                audit_json={**request_body, "messages": audit_messages(messages)},
                response_admission=lambda response, body: image_response_is_audit_safe(messages, response, body=body),
                headers={"Content-Type": "application/json"},
            )
        except HTTPResponseBodyRefused as e:
            if isinstance(e.reason, MalformedResponseReason):
                raise MalformedGenerationError("malformed_response", message=_STATIC_GATEWAY_ERROR) from e
            raise LLMClientError(_STATIC_GATEWAY_ERROR, retryable=False) from e
        except HTTPResponseAuditRejectedError as e:
            raise LLMClientError(_STATIC_GATEWAY_ERROR, retryable=False) from e
        except httpx.TimeoutException as e:
            raise NetworkError(_STATIC_GATEWAY_ERROR) from e
        except httpx.RequestError as e:
            raise NetworkError(_STATIC_GATEWAY_ERROR) from e

        return response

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
            provider="gateway",
            max_tokens=max_tokens,
            extra_kwargs=extra_kwargs,
        )

    def _record_logical_llm_completion(
        self,
        *,
        audit_parent: LLMAuditParent,
        started_at: float,
        request_payload: LLMCallRequest,
        content: str,
        model: str,
        usage: TokenUsage,
        raw_response: Mapping[str, object],
        finish_reason: ParsedFinishReason,
        completion_check: CompletionCheck | None,
        attempt_id: str | None,
    ) -> str:
        """Record the semantic LLM call that the HTTP transport fulfilled."""
        pricing_model = self._pricing_model or request_payload.model
        provider_cost, provider_cost_source = provider_cost_from_response(raw_response, pricing_model=pricing_model)
        response = LLMCallResponse(
            content=content,
            model=model,
            pricing_model=pricing_model,
            provider_cost=provider_cost,
            provider_cost_source=provider_cost_source,
            usage=usage,
            raw_response=raw_response,
        )
        error = completion_error(finish_reason, response, completion_check)
        call_index = audit_parent.allocate_call_index(self._recorder)
        call = audit_parent.record_call(
            self._recorder,
            call_index=call_index,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS if error is None else CallStatus.ERROR,
            request_data=request_payload,
            response_data=response,
            error=error,
            token_usage=usage,
            latency_ms=(time.perf_counter() - started_at) * 1000,
            approved_prompt_artifact_hash=self._approved_prompt_artifact_hash,
            call_mode_session=self._call_mode_session,
            call_id=attempt_id,
            created_at=self._llm_call_governance.timestamp_for_outcome(attempt_id)
            if self._llm_call_governance is not None and attempt_id is not None
            else None,
        )
        if self._llm_call_governance is not None and (
            self._call_mode_session is None or self._call_mode_session.mode is not RunMode.REPLAY
        ):
            if attempt_id is None:
                raise RuntimeError("Governed LLM call has no admission attempt")
            self._llm_call_governance.after_call(attempt_id, call.call_id)
        return call.call_id

    def _record_logical_llm_error(
        self,
        *,
        audit_parent: LLMAuditParent,
        started_at: float,
        request_payload: LLMCallRequest,
        exc: LLMClientError,
        usage: TokenUsage,
        provider_cost: float | None,
        provider_cost_source: ComposerLLMProviderCostSource,
        attempt_id: str | None,
    ) -> None:
        call_index = audit_parent.allocate_call_index(self._recorder)
        message = str(exc) or type(exc).__name__
        call = audit_parent.record_call(
            self._recorder,
            call_index=call_index,
            call_type=CallType.LLM,
            status=CallStatus.ERROR,
            token_usage=usage,
            request_data=request_payload,
            error=LLMCallError(
                type=type(exc).__name__,
                message=message,
                retryable=exc.retryable,
                category=public_llm_error_category(exc),
                pricing_model=self._pricing_model or request_payload.model,
                provider_cost=provider_cost,
                provider_cost_source=provider_cost_source,
            ),
            latency_ms=(time.perf_counter() - started_at) * 1000,
            approved_prompt_artifact_hash=self._approved_prompt_artifact_hash,
            call_mode_session=self._call_mode_session,
            call_id=attempt_id,
            created_at=self._llm_call_governance.timestamp_for_outcome(attempt_id)
            if self._llm_call_governance is not None and attempt_id is not None
            else None,
        )
        if self._llm_call_governance is not None and (
            self._call_mode_session is None or self._call_mode_session.mode is not RunMode.REPLAY
        ):
            if attempt_id is None:
                raise RuntimeError("Governed LLM call has no admission attempt")
            self._llm_call_governance.after_call(attempt_id, call.call_id)
        exc.call_id = call.call_id

    def runtime_preflight(self, *, operation_id: str, model: str, temperature: float | None, coordination_token: CoordinationToken) -> None:
        """Validate gateway readiness, THEN run one bounded real completion.

        A readyz document alone is never accepted as proof of health (an
        explicit design requirement) — readiness only gates whether the
        second half (an actual authenticated completion) runs at all.
        """
        self._check_readyz(operation_id=operation_id, model=model, coordination_token=coordination_token)
        self._smoke_test_completion(operation_id=operation_id, model=model, temperature=temperature, coordination_token=coordination_token)

    def _readyz_base_url(self) -> str:
        """The gateway root (``/readyz`` lives one level above ``/v1``)."""
        return self._base_url.removesuffix(GATEWAY_VERSIONED_BASE)

    def _check_readyz(self, *, operation_id: str, model: str, coordination_token: CoordinationToken) -> None:
        http_client = AuditedHTTPClient(
            execution=self._recorder,
            state_id=None,
            operation_id=operation_id,
            coordination_token=coordination_token,
            run_id=self._run_id,
            telemetry_emit=self._telemetry_emit,
            timeout=self._timeout,
            base_url=self._readyz_base_url(),
            headers=self._request_headers,
            max_response_body_bytes=_MAX_RESPONSE_BODY_BYTES,
            max_encoded_response_bytes=_MAX_ENCODED_RESPONSE_BYTES,
            limiter=self._limiter,
            call_mode_session=self._call_mode_session,
        )

        def admit(candidate: httpx.Response) -> dict[str, str | int]:
            if not _contract_matches(candidate, self._contract_major):
                raise MalformedResponseError(_STATIC_GATEWAY_ERROR, reason=MalformedResponseReason.READINESS_DOCUMENT)
            return _validate_readyz_payload(
                candidate, contract_major=self._contract_major, model=model, required_capabilities=self._required_capabilities
            )

        parse = ResponseParse(admit)
        try:
            try:
                response = http_client.get("/readyz", response_classifier=parse.classify)
            except HTTPResponseBodyRefused as e:
                if isinstance(e.reason, MalformedResponseReason):
                    raise MalformedGenerationError("malformed_response", message=_STATIC_GATEWAY_ERROR) from e
                raise LLMClientError(_STATIC_GATEWAY_ERROR, retryable=False) from e
            except httpx.TimeoutException as e:
                raise NetworkError(_STATIC_GATEWAY_ERROR) from e
            except httpx.RequestError as e:
                raise NetworkError(_STATIC_GATEWAY_ERROR) from e

            if not response.is_success:
                raise LLMClientError("Gateway reports not ready")
            try:
                self._last_readyz_adapter_identity = parse(response)
            except _ReadyzRefused:
                raise
            except ResponseRefusedError as exc:
                raise LLMClientError(str(exc)) from exc
            except (MalformedResponseError, ResponseAdmissionError) as exc:
                raise MalformedGenerationError("malformed_response", message=_STATIC_GATEWAY_ERROR) from exc
        finally:
            http_client.close()

    def _smoke_test_completion(
        self, *, operation_id: str, model: str, temperature: float | None, coordination_token: CoordinationToken
    ) -> None:
        """Run a minimal audited gateway completion under an operation parent."""
        reply = self.execute_query(
            [ChatMessage(role="user", content="This is a pre-flight smoke test. Please reply with ok.")],
            model=model,
            temperature=temperature,
            max_tokens=32,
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
