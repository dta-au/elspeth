"""Composer LLM-call audit primitives (L0).

Captures metadata for each outbound model call made by the web composer.
The record deliberately stores request/response metadata, integrity hashes,
and provider-supplied reasoning artifacts only when the provider returns them.
It never stores raw prompts, system prompt text, tool specs, or full provider
responses. Construction sites in L3 compute canonical hashes for the actual
messages/tools payloads sent to LiteLLM.

Layer: L0 (contracts). Imports nothing above contracts.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, Literal, NotRequired, Protocol, Self, TypedDict, get_args

from pydantic import JsonValue

from elspeth.contracts.composer_audit import PrivateFailureFacts, PrivateReceivedDiagnostic
from elspeth.contracts.composer_provider_context import PrivateProviderContext
from elspeth.contracts.credential_material import CredentialCategory
from elspeth.contracts.freeze import deep_thaw, freeze_fields, require_int
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.provider_rejection import ReasonSource

type AdmittedThinkingArtifact = tuple[MappingProxyType[str, str], ...] | str | None
"""The native thinking blocks of one response, the fixed text for blocks that could not be read, or none."""

# The composer call a context-budget decision was made for: a compose-loop
# call, the reply stage's call, a planner call, or an escape-hatch call.
ContextBudgetSurface = Literal["compose_loop", "reply", "planner", "hatch"]
# Where the measured density that priced the byte rate came from: a successful
# call earlier in this exchange, the session's stored calls, or neither (the
# policy's fallback rate).
ContextBudgetDensitySource = Literal["live_call", "stored_call", "fallback"]
# How the byte rate was priced: from the previous call, from the policy, or from the authored prefix.
ContextBudgetPricingMode = Literal["anchored", "conservative", "authored_prefix"]
ReasoningArtifactField = Literal["reasoning_content", "reasoning_details", "thinking_blocks"]

ContextBudgetAnchorStatus = Literal[
    "no_previous_call",
    "model_or_dialect_changed",
    "previous_call_failed",
    "request_unavailable",
    "invalid_prompt_count",
    "anchored",
    "authored_evidence_unavailable",
    "bounds",
    "unsupported",
    "malformed_json",
    "duplicate_keys",
    "credential_field",
    "recognized_credential",
]

ComposerLLMProviderCostSource = Literal[
    "not_available",
    "response_usage.cost",
    "_hidden_params.response_cost",
    "litellm.cost_per_token",
]

ComposerRefusalCostSource = Literal["request_refused", "rate_limited"]
ComposerCallCostSource = ComposerLLMProviderCostSource | ComposerRefusalCostSource

PROVIDER_COST_SOURCE_NOT_AVAILABLE: ComposerLLMProviderCostSource = "not_available"
PROVIDER_COST_SOURCE_RESPONSE_USAGE_COST: ComposerLLMProviderCostSource = "response_usage.cost"
PROVIDER_COST_SOURCE_HIDDEN_PARAMS_RESPONSE_COST: ComposerLLMProviderCostSource = "_hidden_params.response_cost"
PROVIDER_COST_SOURCE_COST_PER_TOKEN: ComposerLLMProviderCostSource = "litellm.cost_per_token"
_VALID_PROVIDER_COST_SOURCES = {
    PROVIDER_COST_SOURCE_NOT_AVAILABLE,
    PROVIDER_COST_SOURCE_RESPONSE_USAGE_COST,
    PROVIDER_COST_SOURCE_HIDDEN_PARAMS_RESPONSE_COST,
    PROVIDER_COST_SOURCE_COST_PER_TOKEN,
    *get_args(ComposerRefusalCostSource),
}

# Recorded in place of a served-endpoint name that is present but outside the
# closed provider-name shape. Fixed and value-free: provider bytes that fail
# the shape never reach the audit row.
PROVIDER_SERVED_UNRECOGNISED: Final[str] = "unrecognised"


class ReasoningWithholdRecord(TypedDict):
    """One removed provider reasoning field, as the call record holds it."""

    surface: str
    category: CredentialCategory
    detector_version: str
    field_class: ReasoningArtifactField


class RequestByteSplitRecord(TypedDict):
    """The measured parts of one request, as the call record holds them."""

    message_bytes: list[int]
    tools_bytes: int | None
    total_bytes: int


class ContextBudgetWire(TypedDict):
    """One context-budget decision, as the call record holds it.

    A key that is absent was not recorded: absence never means "false".
    """

    policy_hash: str
    bytes_per_token: str
    estimated_tokens_before: int
    estimated_tokens_after: int
    request_wire_bytes: int
    shed_history_indices: list[int]
    stubbed_tool_call_ids: list[str]
    shed_hatch_event_indices: list[int]
    pricing_mode: NotRequired[ContextBudgetPricingMode]
    anchor_prompt_tokens: NotRequired[int | None]
    anchor_wire_bytes: NotRequired[int]
    anchor_shared_bytes: NotRequired[int]
    decision_wire_bytes: NotRequired[int]
    decision_wire_bytes_after: NotRequired[int]
    anchor_status: NotRequired[ContextBudgetAnchorStatus | None]
    authored_bytes: NotRequired[int | None]
    authored_refuted: NotRequired[bool]
    over_estimate: NotRequired[bool]
    max_prompt_tokens: NotRequired[int | None]
    retry_after_provider_rejection: NotRequired[bool]
    surface: NotRequired[ContextBudgetSurface]
    density_source: NotRequired[ContextBudgetDensitySource]
    measured_bytes_per_token: NotRequired[str]


class LLMCallRecord(TypedDict):
    """One composer model call as its audit sidecar holds it.

    Every public field of :class:`ComposerLLMCall`; the private evidence is
    never part of it.
    """

    model_requested: str
    model_returned: str | None
    status: str
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    latency_ms: int
    provider_request_id: str | None
    messages_hash: str
    tools_spec_hash: str | None
    declared_tool_names: list[str]
    started_at: str
    finished_at: str
    error_class: str | None
    error_message: str | None
    temperature: float | None
    seed: int | None
    finish_reason: str | None
    cached_prompt_tokens: int | None
    cache_creation_input_tokens: int | None
    cache_read_input_tokens: int | None
    reasoning_tokens: int | None
    reasoning_content: str | None
    reasoning_details: JsonValue
    thinking_blocks: list[dict[str, str]] | str | None
    reasoning_withholds: list[ReasoningWithholdRecord]
    provider_cost: float | None
    pricing_model: str | None
    provider_cost_source: ComposerCallCostSource
    max_completion_tokens_requested: int | None
    planner_policy_hash: str | None
    planner_call_ordinal: int | None
    call_id: str | None
    provider_served: str | None
    tool_contract_dialect: str | None
    strict_tool_count: int | None
    request_byte_split: RequestByteSplitRecord | None
    context_budget: ContextBudgetWire | None
    rejection_reason_source: ReasonSource | None


class LLMCallPublicRecord(TypedDict):
    """The part of a recorded model call that session messages may show, in stored order.

    The provider's reasoning is left out, because it can repeat hidden prompt or
    tool text: ``reasoning_content``, ``reasoning_details`` and ``thinking_blocks``.
    """

    call_id: str | None
    model_requested: str
    model_returned: str | None
    status: str
    finish_reason: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    cached_prompt_tokens: int | None
    cache_creation_input_tokens: int | None
    cache_read_input_tokens: int | None
    reasoning_tokens: int | None
    reasoning_withholds: list[ReasoningWithholdRecord]
    latency_ms: int
    provider_request_id: str | None
    messages_hash: str
    tools_spec_hash: str | None
    declared_tool_names: list[str]
    started_at: str
    finished_at: str
    error_class: str | None
    error_message: str | None
    temperature: float | None
    seed: int | None
    provider_cost: float | None
    provider_cost_source: ComposerCallCostSource
    pricing_model: str | None
    max_completion_tokens_requested: int | None
    planner_policy_hash: str | None
    planner_call_ordinal: int | None
    provider_served: str | None
    tool_contract_dialect: str | None
    strict_tool_count: int | None
    request_byte_split: RequestByteSplitRecord | None
    context_budget: ContextBudgetWire | None
    rejection_reason_source: ReasonSource | None


class LLMCallAuditEnvelope(TypedDict):
    """The stored ``tool_calls`` envelope of one public model-call record."""

    _kind: Literal["llm_call_audit"]
    call: LLMCallPublicRecord


@dataclass(frozen=True, slots=True)
class ReasoningWithhold:
    """Value-free evidence of one removed provider reasoning field."""

    surface: str
    category: CredentialCategory
    detector_version: str
    field_class: ReasoningArtifactField

    def to_dict(self) -> ReasoningWithholdRecord:
        return {
            "surface": self.surface,
            "category": self.category,
            "detector_version": self.detector_version,
            "field_class": self.field_class,
        }


# The closed shape of an OpenRouter served-endpoint name (the response's
# top-level ``provider`` field): 1-64 characters, letters, digits, space, dot,
# underscore and hyphen, starting and ending with a letter or digit. Every
# ``provider_name`` the OpenRouter endpoints API listed for the measured
# planner, advisor and default models on 2026-09-23 fits it (longest: 14).
_PROVIDER_SERVED_SHAPE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._-]{0,62}[A-Za-z0-9])?")


def is_provider_served_name(value: str) -> bool:
    """Return whether ``value`` has the closed served-endpoint-name shape."""
    return _PROVIDER_SERVED_SHAPE.fullmatch(value) is not None


class ComposerLLMCallStatus(StrEnum):
    """Outcome of one outbound composer model call."""

    SUCCESS = "success"
    TIMEOUT = "timeout"
    API_ERROR = "api_error"
    AUTH_ERROR = "auth_error"
    BAD_REQUEST_ERROR = "bad_request_error"
    MALFORMED_RESPONSE = "malformed_response"
    CANCELLED = "cancelled"


class ToolContractDialect(StrEnum):
    """The shape of the tool list a composer model call was sent.

    ``NONE`` is the flat registry schema (plus the web set_pipeline
    envelope) with no ``strict`` key: today's bytes. ``OPENAI_STRICT`` makes
    every optional property of a strict-capable tool required and nullable,
    and stamps every tool with an explicit ``strict`` flag. The web wire
    projection builds one tool list per dialect; the LLM-call audit record
    reads the dialect, so the type lives here rather than under ``web/``.
    """

    OPENAI_STRICT = "openai_strict"
    NONE = "none"


def _require_component_bytes(value: object, field_name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{field_name} must be int, got {type(value).__name__}: {value!r}")
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value}")
    return value


@dataclass(frozen=True, slots=True)
class ComposerLLMRequestByteSplit:
    """Per-component UTF-8 byte sizes of one composer model call's request.

    Measured at the capture point from the exact objects the call record
    hashes (``messages_hash`` / ``tools_spec_hash``), which are the objects
    handed to the provider client, without a second serialization:

    - ``message_bytes``: one entry per sent message, in send order. A message
      whose ``content`` is a string counts that content's UTF-8 bytes; any
      other message (an assistant tool-call turn, structured content) counts
      its canonical JSON encoding as hashed. For the pipeline planner the
      first three are the rendered skill (system), the catalog reference block
      (user 1: authoring aids and schema-contract evidence) and the provider
      request (user 2); later entries are the accumulated continuation.
    - ``tools_bytes``: the canonical JSON encoding of the whole tool-definition
      array (the bytes ``tools_spec_hash`` covers), or ``None`` when the call
      carried no tool list.
    - ``total_bytes``: the sum of the components. Wire framing (roles, keys,
      separators) is deliberately not accounted; a total that is not the sum
      is refused.

    Sizes are bytes, not tokens. No tokenizer for the routed models is
    available in-process, so no per-component token count is recorded; the
    provider's ``prompt_tokens`` on the call record is the only token total.
    """

    message_bytes: tuple[int, ...]
    tools_bytes: int | None
    total_bytes: int

    def __post_init__(self) -> None:
        if type(self.message_bytes) is not tuple:
            raise TypeError(f"message_bytes must be tuple, got {type(self.message_bytes).__name__}")
        for index, size in enumerate(self.message_bytes):
            _require_component_bytes(size, f"message_bytes[{index}]")
        if self.tools_bytes is not None:
            _require_component_bytes(self.tools_bytes, "tools_bytes")
        if type(self.total_bytes) is not int:
            raise TypeError(f"total_bytes must be int, got {type(self.total_bytes).__name__}: {self.total_bytes!r}")
        expected_total = sum(self.message_bytes) + (0 if self.tools_bytes is None else self.tools_bytes)
        if self.total_bytes != expected_total:
            raise ValueError(f"total_bytes {self.total_bytes} does not reconcile with the sum of its components ({expected_total})")

    def to_dict(self) -> RequestByteSplitRecord:
        """JSON-friendly dict for sidecar serialization."""
        return {
            "message_bytes": list(self.message_bytes),
            "tools_bytes": self.tools_bytes,
            "total_bytes": self.total_bytes,
        }


def _require_index_tuple(value: object, field_name: str) -> None:
    if type(value) is not tuple:
        raise TypeError(f"{field_name} must be tuple, got {type(value).__name__}")
    for index, item in enumerate(value):
        _require_component_bytes(item, f"{field_name}[{index}]")


@dataclass(frozen=True, slots=True)
class ComposerContextBudgetRecord:
    """The context-budget decision made before one composer model call.

    Carries integer counts, the policy hash and the identifiers of what was
    shed; never any content. ``bytes_per_token`` records the byte rate the
    estimate applied: the policy fallback, or the anchor's measured density
    when that is denser, for the byte arm (``pricing_mode`` ``authored_prefix``,
    which since policy schema v4 prices every byte, not only an authored
    prefix); ``"1.0"`` for anchored pricing, which uses a measured prompt count
    plus one token per non-shared byte. ``conservative`` (one token per byte)
    is no longer written. Older records carry the older meanings and remain
    readable; ``policy_hash`` tells the two apart.
    ``request_wire_bytes`` is the size of the request this
    call sent: the canonical JSON of its ``{messages, tools}``, which counts
    content, tool-call arguments, thinking blocks and tool definitions. The
    token estimates are on that same measure. ``estimated_tokens_before``
    is the estimate of the unshed request including re-render allowances. ``estimated_tokens_after`` is an
    UPPER BOUND on the estimate of the request sent, not that estimate: it
    credits each shed segment with a lower bound of what shedding it saves
    and includes the decision's re-render allowance, so it can be larger
    than ``request_wire_bytes`` over the persisted conservative or fallback
    rate. ``request_byte_split`` on the call stays the content split.
    The shed decisions are by position
    (``shed_history_indices``, ``shed_hatch_event_indices``, ascending) or by
    tool-call id (``stubbed_tool_call_ids``, in request order).
    """

    policy_hash: str
    bytes_per_token: str
    estimated_tokens_before: int
    estimated_tokens_after: int
    request_wire_bytes: int
    shed_history_indices: tuple[int, ...]
    stubbed_tool_call_ids: tuple[str, ...]
    shed_hatch_event_indices: tuple[int, ...]
    pricing_mode: ContextBudgetPricingMode | None = None
    anchor_prompt_tokens: int | None = None
    anchor_wire_bytes: int = 0
    anchor_shared_bytes: int = 0
    decision_wire_bytes: int = 0
    decision_wire_bytes_after: int = 0
    anchor_status: ContextBudgetAnchorStatus | None = None
    authored_bytes: int | None = None
    authored_refuted: bool | None = None
    # Whether this request was sent although its estimate was above
    # ``max_prompt_tokens`` (the token setting it was judged against), with
    # everything that could be left out already left out. ``None`` on a record
    # written before these fields existed, or by a path that still refuses
    # over the estimate: absence never means "false".
    over_estimate: bool | None = None
    max_prompt_tokens: int | None = None
    # ``True`` on the one retry sent after the provider rejected the previous
    # request of the turn as over its context limit, with every earlier turn
    # left out. ``None`` on every other record: absence never means "false".
    retry_after_provider_rejection: bool | None = None
    # The call this decision was made for, and where the density that priced
    # its byte rate came from. ``measured_bytes_per_token`` is that density as
    # measured (wire bytes over the provider's prompt count, before the policy's
    # margin), set exactly when one was used; ``bytes_per_token`` stays the rate
    # the estimate applied, which an anchor may lower. The call's own status,
    # ``error_message`` and ``rejection_reason_source`` say whether the request
    # was accepted. ``None`` on a record written before these were kept:
    # absence means unknown.
    surface: ContextBudgetSurface | None = None
    density_source: ContextBudgetDensitySource | None = None
    measured_bytes_per_token: str | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.policy_hash, "policy_hash")
        _require_non_empty_str(self.bytes_per_token, "bytes_per_token")
        _require_component_bytes(self.estimated_tokens_before, "estimated_tokens_before")
        _require_component_bytes(self.estimated_tokens_after, "estimated_tokens_after")
        _require_component_bytes(self.request_wire_bytes, "request_wire_bytes")
        for name, value in (
            ("anchor_wire_bytes", self.anchor_wire_bytes),
            ("anchor_shared_bytes", self.anchor_shared_bytes),
            ("decision_wire_bytes", self.decision_wire_bytes),
            ("decision_wire_bytes_after", self.decision_wire_bytes_after),
        ):
            _require_component_bytes(value, name)
        if self.authored_bytes is not None:
            _require_component_bytes(self.authored_bytes, "authored_bytes")
        if self.pricing_mode is not None and self.pricing_mode not in get_args(ContextBudgetPricingMode):
            raise ValueError("invalid pricing_mode")
        if self.authored_refuted is not None and type(self.authored_refuted) is not bool:
            raise TypeError("authored_refuted must be bool or None")
        if self.over_estimate is not None and type(self.over_estimate) is not bool:
            raise TypeError("over_estimate must be bool or None")
        if self.retry_after_provider_rejection is not None and self.retry_after_provider_rejection is not True:
            raise ValueError("retry_after_provider_rejection is True or absent")
        if self.surface is not None:
            _require_non_empty_str(self.surface, "surface")
            if self.surface not in get_args(ContextBudgetSurface):
                raise ValueError("invalid surface")
        if self.density_source is not None:
            _require_non_empty_str(self.density_source, "density_source")
            if self.density_source not in get_args(ContextBudgetDensitySource):
                raise ValueError("invalid density_source")
        if (self.measured_bytes_per_token is not None) != (self.density_source in ("live_call", "stored_call")):
            raise ValueError("a measured density is recorded exactly when one was used")
        if self.measured_bytes_per_token is not None:
            _require_non_empty_str(self.measured_bytes_per_token, "measured_bytes_per_token")
            measured = float(self.measured_bytes_per_token)
            if not math.isfinite(measured) or measured <= 0:
                raise ValueError("measured_bytes_per_token must be a positive finite rate")
        if (self.over_estimate is None) != (self.max_prompt_tokens is None):
            raise ValueError("over_estimate and max_prompt_tokens are recorded together")
        if self.max_prompt_tokens is not None:
            _require_component_bytes(self.max_prompt_tokens, "max_prompt_tokens")
            if self.max_prompt_tokens == 0:
                raise ValueError("max_prompt_tokens must be positive")
        if self.anchor_status is not None:
            _require_non_empty_str(self.anchor_status, "anchor_status")
            if self.anchor_status not in get_args(ContextBudgetAnchorStatus):
                raise ValueError("invalid anchor_status")
        if self.anchor_prompt_tokens is not None:
            _require_component_bytes(self.anchor_prompt_tokens, "anchor_prompt_tokens")
            if self.anchor_prompt_tokens == 0:
                raise ValueError("anchor_prompt_tokens must be positive")
        _require_index_tuple(self.shed_history_indices, "shed_history_indices")
        _require_index_tuple(self.shed_hatch_event_indices, "shed_hatch_event_indices")
        if type(self.stubbed_tool_call_ids) is not tuple:
            raise TypeError(f"stubbed_tool_call_ids must be tuple, got {type(self.stubbed_tool_call_ids).__name__}")
        for index, tool_call_id in enumerate(self.stubbed_tool_call_ids):
            if type(tool_call_id) is not str:
                raise TypeError(f"stubbed_tool_call_ids[{index}] must be str, got {type(tool_call_id).__name__}: {tool_call_id!r}")

    @classmethod
    def from_shed_keys(
        cls,
        *,
        policy_hash: str,
        bytes_per_token: float,
        estimated_tokens_before: int,
        estimated_tokens_after: int,
        request_wire_bytes: int,
        shed_keys: Sequence[str],
    ) -> Self:
        """Partition budgeter shed keys: ``history:<int>``, ``tool:<id>``, ``hatch:<int>``.

        A tool-call id may itself contain colons, so each key splits on its
        first colon only. Any other form is refused.
        """
        history: list[int] = []
        tool_ids: list[str] = []
        hatch: list[int] = []
        for key in shed_keys:
            kind, separator, rest = key.partition(":")
            if not separator:
                raise ValueError(f"unrecognised shed key {key!r}")
            if kind == "tool":
                tool_ids.append(rest)
            elif kind in ("history", "hatch"):
                try:
                    position = int(rest)
                except ValueError:
                    raise ValueError(f"unrecognised shed key {key!r}") from None
                (history if kind == "history" else hatch).append(position)
            else:
                raise ValueError(f"unrecognised shed key {key!r}")
        return cls(
            policy_hash=policy_hash,
            bytes_per_token=repr(bytes_per_token),
            estimated_tokens_before=estimated_tokens_before,
            estimated_tokens_after=estimated_tokens_after,
            request_wire_bytes=request_wire_bytes,
            shed_history_indices=tuple(sorted(history)),
            stubbed_tool_call_ids=tuple(tool_ids),
            shed_hatch_event_indices=tuple(sorted(hatch)),
        )

    def to_dict(self) -> ContextBudgetWire:
        """JSON-friendly dict for sidecar serialization."""
        result: ContextBudgetWire = {
            "policy_hash": self.policy_hash,
            "bytes_per_token": self.bytes_per_token,
            "estimated_tokens_before": self.estimated_tokens_before,
            "estimated_tokens_after": self.estimated_tokens_after,
            "request_wire_bytes": self.request_wire_bytes,
            "shed_history_indices": list(self.shed_history_indices),
            "stubbed_tool_call_ids": list(self.stubbed_tool_call_ids),
            "shed_hatch_event_indices": list(self.shed_hatch_event_indices),
        }
        if self.pricing_mode is not None:
            result["pricing_mode"] = self.pricing_mode
            result["anchor_prompt_tokens"] = self.anchor_prompt_tokens
            result["anchor_wire_bytes"] = self.anchor_wire_bytes
            result["anchor_shared_bytes"] = self.anchor_shared_bytes
            result["decision_wire_bytes"] = self.decision_wire_bytes
            result["decision_wire_bytes_after"] = self.decision_wire_bytes_after
            result["anchor_status"] = self.anchor_status
            result["authored_bytes"] = self.authored_bytes
        if self.authored_refuted is not None:
            result["authored_refuted"] = self.authored_refuted
        if self.over_estimate is not None:
            result["over_estimate"] = self.over_estimate
            result["max_prompt_tokens"] = self.max_prompt_tokens
        if self.retry_after_provider_rejection is not None:
            result["retry_after_provider_rejection"] = self.retry_after_provider_rejection
        if self.surface is not None:
            result["surface"] = self.surface
        if self.density_source is not None:
            result["density_source"] = self.density_source
        if self.measured_bytes_per_token is not None:
            result["measured_bytes_per_token"] = self.measured_bytes_per_token
        return result


def _require_non_empty_str(value: object, field_name: str, *, optional: bool = False) -> None:
    if optional and value is None:
        return
    if type(value) is not str:
        raise TypeError(f"{field_name} must be str, got {type(value).__name__}: {value!r}")
    if not value.strip():
        raise ValueError(f"{field_name} must be non-empty")


def _require_datetime(value: object, field_name: str) -> None:
    if type(value) is not datetime:
        raise TypeError(f"{field_name} must be datetime, got {type(value).__name__}: {value!r}")


def _require_optional_finite_number(value: object, field_name: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be int or float, got {type(value).__name__}: {value!r}")
    if not math.isfinite(float(value)):
        raise ValueError(f"{field_name} must be finite, got {value!r}")


@dataclass(frozen=True, slots=True)
class ComposerLLMCall:
    """One outbound LLM call as recorded for composer audit.

    ``messages_hash`` is the canonical hash of the exact
    ``request.messages`` array sent to LiteLLM, including system prompt,
    accumulated history, assistant/tool-call turns, and the current user turn.
    It is an integrity check over the bytes sent to LiteLLM, not a stable
    identifier across deployments.

    ``tools_spec_hash`` is the canonical hash of the exact ``tools=[...]``
    specification sent to LiteLLM, or ``None`` when the call did not carry
    tools (for example diagnostics text generation).

    ``declared_tool_names`` is the ordered, public-safe projection of the
    exact transmitted tool list. It proves declaration, not selection;
    ``tools_spec_hash`` remains the integrity proof over the complete specs.

    Cache-token fields (``cached_prompt_tokens``,
    ``cache_creation_input_tokens``, ``cache_read_input_tokens``) capture
    provider-reported prompt-cache statistics. They default to ``None``
    because most providers do not report cache metadata when caching is
    not active for the call. An absent cache field stays ``None`` rather
    than coerced to zero: absence is evidence, and a fabricated zero is
    indistinguishable from a measured one. An auditor can therefore
    distinguish "no cache reported" from "cache reported zero hits."

    ``reasoning_tokens`` and the reasoning artifact fields capture
    provider-reported reasoning metadata from APIs that expose it (for
    example OpenRouter ``message.reasoning`` / ``message.reasoning_details``
    and LiteLLM ``reasoning_content`` / ``thinking_blocks`` shapes). These
    fields are hidden audit data for operator debugging of tool-call and
    config failures; normal session-message APIs must not surface them as
    assistant chat content. Missing fields stay ``None`` rather than being
    fabricated.

    ``finish_reason`` is the provider's own termination signal for the call,
    stored as the **raw provider string, verbatim** — never normalised,
    mapped, or coerced into an ELSPETH vocabulary. It is the only audit
    evidence that distinguishes a completed answer (``stop``) from one the
    provider truncated (``length``) or refused (``content_filter``); without
    it a truncated composer turn is indistinguishable from a short one.
    Recording the string as-received means an unrecognised or newly
    introduced provider value survives to the audit trail intact rather than
    being flattened into a known bucket. A response that carries no finish
    reason stays ``None`` — the same fabrication policy the cache and
    reasoning fields follow. This field is *evidence only*: unlike the
    pipeline LLM transform, the composer does not treat a non-``stop`` value
    as an error, so it makes truncation visible without changing control flow.

    ``max_completion_tokens_requested`` is the completion cap the request
    sent (``None`` when it sent none, as the compose loop does). Planner calls
    carry it with ``planner_policy_hash`` and ``planner_call_ordinal``;
    advisor calls carry it alone. Beside ``finish_reason`` it shows whether a
    ``length`` stop was the cap that was sent.

    Provider-authored strings (``model_returned``, ``provider_request_id``,
    ``finish_reason``, ``error_message``, ``reasoning_content``) arrive
    already bounded: ``web/composer/llm_response_parsing.build_llm_call_record``
    is the sole construction site in ``src`` and caps each one at extraction,
    so the envelope, the rendered summary, and the sidecar all inherit one
    bounded value. This contract deliberately does **not** re-check their
    length. Rejecting an oversized field would raise instead of recording —
    discarding the very evidence that the endpoint misbehaved — and a second
    bound in a second place would be a second limit to keep in sync. The
    guarantee is therefore capture-point-enforced, not contract-enforced: a
    record constructed directly (a test, or future code that bypasses
    ``build_llm_call_record``) is not bounded by anything here.

    ``temperature`` and ``seed`` capture the sampling parameters actually sent
    on composer LLM requests. Both are operator-set
    (``WebSettings.composer_temperature`` / ``composer_seed``) and recorded as
    sent: the configured value when set, or ``None`` when the operator left it
    unset and it was omitted from the request. The audit row mirrors the request
    so a reviewer can correlate failures with the precise sampling regime.

    ``provider_served`` is the endpoint that served the call, as OpenRouter
    names it in the response's top-level ``provider`` field (one model id is
    routed across many endpoints). It is provider-authored, so unlike the
    strings above it is persisted only in a closed, public-safe shape: the
    capture point records a conforming name verbatim, any other present value
    as the fixed :data:`PROVIDER_SERVED_UNRECOGNISED` token, and absence as
    ``None``. This contract enforces the same shape, because the persisted
    audit projection exposes the field.

    ``tool_contract_dialect`` and ``strict_tool_count`` say which
    :class:`ToolContractDialect` the transmitted tool list was sent under and
    how many of its tools carried ``strict: true``. The capture point derives
    both from the same ``tools`` list that ``tools_spec_hash`` covers. They are
    both ``None`` when the call carried no tools, and a ``none`` dialect always
    has a count of ``0``.

    ``request_byte_split`` is the per-component size of what the call sent
    (:class:`ComposerLLMRequestByteSplit`): each message's and the tool
    list's UTF-8 byte length and their sum. It is derived at the capture point
    from the same serialization the two hashes use, carries sizes only (never
    content), and is ``None`` only on a record constructed without it.

    ``context_budget`` is the :class:`ComposerContextBudgetRecord` of the
    pre-call context-budget decision (estimates, policy hash, what was shed),
    or ``None`` when the call was not budgeted.

    ``rejection_reason_source`` says what recognised a size rejection (an
    ``error_message`` of ``context_length_exceeded`` or ``request_too_large``):
    a structured SDK or HTTP field (``sdk_body``, ``http_response``), litellm's
    context-window exception class (``sdk_class``), the HTTP status
    (``http_status``), or ELSPETH's fixed-wording match on the provider's
    message (``message_pattern``). ``sdk_class`` is not typed evidence: on some
    routes (Anthropic, Bedrock, OpenAI-compatible) litellm itself assigns that
    class by matching the provider's wording. ``None`` on every other call, and
    on records written before it was kept.
    """

    model_requested: str
    model_returned: str | None
    status: ComposerLLMCallStatus
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    latency_ms: int
    provider_request_id: str | None
    messages_hash: str
    tools_spec_hash: str | None
    declared_tool_names: tuple[str, ...]
    started_at: datetime
    finished_at: datetime
    error_class: str | None
    error_message: str | None
    temperature: float | None
    seed: int | None
    finish_reason: str | None = None
    cached_prompt_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    reasoning_tokens: int | None = None
    reasoning_content: str | None = None
    reasoning_details: Any | None = None
    thinking_blocks: AdmittedThinkingArtifact = None
    reasoning_withholds: tuple[ReasoningWithhold, ...] = field(default=(), kw_only=True)
    provider_cost: float | None = None
    # Catalog identity configured for fallback pricing, independent of routing.
    pricing_model: str | None = None
    provider_cost_source: ComposerCallCostSource = PROVIDER_COST_SOURCE_NOT_AVAILABLE
    max_completion_tokens_requested: int | None = None
    planner_policy_hash: str | None = None
    planner_call_ordinal: int | None = None
    call_id: str | None = None
    provider_served: str | None = None
    tool_contract_dialect: ToolContractDialect | None = None
    strict_tool_count: int | None = None
    request_byte_split: ComposerLLMRequestByteSplit | None = None
    context_budget: ComposerContextBudgetRecord | None = None
    rejection_reason_source: ReasonSource | None = None
    private_failure: PrivateFailureFacts | None = field(default=None, repr=False)
    private_diagnostics: tuple[PrivateReceivedDiagnostic, ...] = field(default=(), repr=False)
    private_request: PrivateProviderContext | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.private_request is not None and type(self.private_request) is not PrivateProviderContext:
            raise TypeError("LLM private request context must be owned")
        if self.private_failure is not None and type(self.private_failure) is not PrivateFailureFacts:
            raise TypeError("LLM private failure facts must be owned")
        if type(self.private_diagnostics) is not tuple or any(
            type(item) is not PrivateReceivedDiagnostic for item in self.private_diagnostics
        ):
            raise TypeError("LLM private diagnostics must be an owned tuple")
        if type(self.status) is not ComposerLLMCallStatus:
            raise TypeError(f"status must be ComposerLLMCallStatus, got {type(self.status).__name__}: {self.status!r}")
        if self.request_byte_split is not None and type(self.request_byte_split) is not ComposerLLMRequestByteSplit:
            raise TypeError(f"request_byte_split must be ComposerLLMRequestByteSplit or None, got {type(self.request_byte_split).__name__}")
        if self.request_byte_split is not None and (self.request_byte_split.tools_bytes is None) != (self.tools_spec_hash is None):
            raise ValueError("request_byte_split.tools_bytes and tools_spec_hash must agree on whether tools were sent")
        if self.context_budget is not None and type(self.context_budget) is not ComposerContextBudgetRecord:
            raise TypeError(f"context_budget must be ComposerContextBudgetRecord or None, got {type(self.context_budget).__name__}")
        if self.tool_contract_dialect is not None and type(self.tool_contract_dialect) is not ToolContractDialect:
            raise TypeError(f"tool_contract_dialect must be ToolContractDialect or None, got {type(self.tool_contract_dialect).__name__}")
        if self.strict_tool_count is not None:
            if type(self.strict_tool_count) is not int:
                raise TypeError(f"strict_tool_count must be int or None, got {type(self.strict_tool_count).__name__}")
            if self.strict_tool_count < 0:
                raise ValueError(f"strict_tool_count must be >= 0, got {self.strict_tool_count}")
        if (self.tool_contract_dialect is None) != (self.strict_tool_count is None):
            raise ValueError("tool_contract_dialect and strict_tool_count must be supplied together")
        if self.tool_contract_dialect is ToolContractDialect.NONE and self.strict_tool_count != 0:
            raise ValueError("a tool list sent under the none dialect carries no strict tools")
        _require_non_empty_str(self.model_requested, "model_requested")
        _require_non_empty_str(self.pricing_model, "pricing_model", optional=True)
        _require_non_empty_str(self.call_id, "call_id", optional=True)
        _require_non_empty_str(self.model_returned, "model_returned", optional=True)
        _require_non_empty_str(self.provider_request_id, "provider_request_id", optional=True)
        _require_non_empty_str(self.provider_served, "provider_served", optional=True)
        if self.provider_served is not None and not is_provider_served_name(self.provider_served):
            raise ValueError("provider_served must match the closed served-endpoint-name shape")
        # An empty/whitespace finish_reason is not "the provider said nothing"
        # — absence is ``None``. A blank string reaching here is a defect in
        # the extraction site, not provider data worth recording.
        _require_non_empty_str(self.finish_reason, "finish_reason", optional=True)
        _require_non_empty_str(self.messages_hash, "messages_hash")
        _require_non_empty_str(self.tools_spec_hash, "tools_spec_hash", optional=True)
        if type(self.declared_tool_names) is not tuple:
            raise TypeError(f"declared_tool_names must be tuple, got {type(self.declared_tool_names).__name__}")
        for name in self.declared_tool_names:
            if type(name) is not str or not name:
                raise ValueError("declared_tool_names entries must be non-empty strings")
            if not ("a" <= name[0] <= "z") or any(
                not (("a" <= character <= "z") or ("0" <= character <= "9") or character == "_") for character in name
            ):
                raise ValueError("declared_tool_names entries must be tool names containing lowercase letters, digits, and underscores")
        if len(set(self.declared_tool_names)) != len(self.declared_tool_names):
            raise ValueError("declared_tool_names entries must be unique")
        if self.declared_tool_names and self.tools_spec_hash is None:
            raise ValueError("declared_tool_names require tools_spec_hash")
        _require_datetime(self.started_at, "started_at")
        _require_datetime(self.finished_at, "finished_at")
        if self.finished_at < self.started_at:
            raise ValueError("finished_at must be >= started_at")
        require_int(self.prompt_tokens, "prompt_tokens", optional=True, min_value=0)
        require_int(self.completion_tokens, "completion_tokens", optional=True, min_value=0)
        require_int(self.total_tokens, "total_tokens", optional=True, min_value=0)
        require_int(self.latency_ms, "latency_ms", min_value=0)
        require_int(self.seed, "seed", optional=True)
        require_int(self.cached_prompt_tokens, "cached_prompt_tokens", optional=True, min_value=0)
        require_int(self.cache_creation_input_tokens, "cache_creation_input_tokens", optional=True, min_value=0)
        require_int(self.cache_read_input_tokens, "cache_read_input_tokens", optional=True, min_value=0)
        require_int(self.reasoning_tokens, "reasoning_tokens", optional=True, min_value=0)
        require_int(
            self.max_completion_tokens_requested,
            "max_completion_tokens_requested",
            optional=True,
            min_value=1,
        )
        require_int(self.planner_call_ordinal, "planner_call_ordinal", optional=True, min_value=1)
        _require_non_empty_str(self.planner_policy_hash, "planner_policy_hash", optional=True)
        if self.planner_policy_hash is not None and (
            len(self.planner_policy_hash) != 64 or any(character not in "0123456789abcdef" for character in self.planner_policy_hash)
        ):
            raise ValueError("planner_policy_hash must be exactly 64 lowercase hexadecimal characters")
        # A planner call carries its policy hash, its ordinal and the cap it
        # sent; an advisor call carries only the cap it sent.
        planner_identity = (self.planner_policy_hash, self.planner_call_ordinal)
        if any(value is not None for value in planner_identity) and (
            not all(value is not None for value in planner_identity) or self.max_completion_tokens_requested is None
        ):
            raise ValueError("planner request evidence fields must be supplied together")
        _require_optional_finite_number(self.temperature, "temperature")
        if self.temperature is not None:
            object.__setattr__(self, "temperature", float(self.temperature))
        _require_non_empty_str(self.error_class, "error_class", optional=True)
        _require_non_empty_str(self.error_message, "error_message", optional=True)
        if self.status is ComposerLLMCallStatus.SUCCESS and (self.error_class is not None or self.error_message is not None):
            raise ValueError("SUCCESS calls must not include error_class or error_message")
        if self.status is not ComposerLLMCallStatus.SUCCESS and (self.error_class is None or self.error_message is None):
            raise ValueError("non-success calls must include error_class and error_message")
        if self.rejection_reason_source is not None:
            _require_size_rejection_source(self.rejection_reason_source, self.status, self.error_message)
        if self.reasoning_content is not None and type(self.reasoning_content) is not str:
            raise TypeError(f"reasoning_content must be str or None, got {type(self.reasoning_content).__name__}")
        freeze_fields(self, "declared_tool_names", "reasoning_details", "thinking_blocks", "reasoning_withholds")
        if self.provider_cost_source not in _VALID_PROVIDER_COST_SOURCES:
            raise ValueError(
                f"provider_cost_source must be one of {sorted(_VALID_PROVIDER_COST_SOURCES)}, got {self.provider_cost_source!r}"
            )
        if self.provider_cost is not None:
            if (
                type(self.provider_cost) is bool
                or type(self.provider_cost) not in (int, float)
                or not math.isfinite(float(self.provider_cost))
                or self.provider_cost < 0
            ):
                raise ValueError("provider_cost must be a finite non-negative number or None")
            object.__setattr__(self, "provider_cost", float(self.provider_cost))
        if self.provider_cost is None and self.provider_cost_source != PROVIDER_COST_SOURCE_NOT_AVAILABLE:
            raise ValueError("provider_cost_source must be not_available when provider_cost is None")
        if self.provider_cost is not None and self.provider_cost_source == PROVIDER_COST_SOURCE_NOT_AVAILABLE:
            raise ValueError("provider_cost_source must identify the cost evidence when provider_cost is set")
        if self.provider_cost_source in get_args(ComposerRefusalCostSource):
            matching_failure = (
                self.status is ComposerLLMCallStatus.BAD_REQUEST_ERROR
                if self.provider_cost_source == "request_refused"
                else self.status is ComposerLLMCallStatus.API_ERROR
            )
            if not matching_failure or self.provider_cost != 0.0:
                raise ValueError("A refusal cost source requires the matching failure and zero cost")
        # The public projection drops private evidence. Reject a contradictory
        # refusal before the quota ledger can receive that narrower projection.
        if self.error_class == InvalidHTTPHeaderValue.__name__ and not self.is_header_refusal:
            raise ValueError("Local header refusal cannot carry a provider outcome")

    @property
    def is_header_refusal(self) -> bool:
        """A pre-dispatch refusal retains request metadata and elapsed admission time.

        No provider response was observed, even a zero token count or cost.
        """
        return (
            self.status is ComposerLLMCallStatus.API_ERROR
            and self.error_class == InvalidHTTPHeaderValue.__name__
            and self.error_message == InvalidHTTPHeaderValue.message
            and self.model_returned is None
            and self.provider_served is None
            and self.provider_request_id is None
            and self.finish_reason is None
            and self.prompt_tokens is None
            and self.completion_tokens is None
            and self.total_tokens is None
            and self.cached_prompt_tokens is None
            and self.cache_creation_input_tokens is None
            and self.cache_read_input_tokens is None
            and self.reasoning_tokens is None
            and self.reasoning_content is None
            and self.reasoning_details is None
            and self.thinking_blocks is None
            and self.reasoning_withholds == ()
            and self.provider_cost is None
            and self.provider_cost_source == PROVIDER_COST_SOURCE_NOT_AVAILABLE
            and self.rejection_reason_source is None
            and self.private_failure is None
            and self.private_diagnostics == ()
            and self.private_request is None
        )

    def to_dict(self) -> LLMCallRecord:
        """JSON-friendly record for sidecar serialization, in field order, without the private evidence."""
        return {
            "model_requested": self.model_requested,
            "model_returned": self.model_returned,
            "status": self.status.value,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "latency_ms": self.latency_ms,
            "provider_request_id": self.provider_request_id,
            "messages_hash": self.messages_hash,
            "tools_spec_hash": self.tools_spec_hash,
            "declared_tool_names": list(self.declared_tool_names),
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "error_class": self.error_class,
            "error_message": self.error_message,
            "temperature": self.temperature,
            "seed": self.seed,
            "finish_reason": self.finish_reason,
            "cached_prompt_tokens": self.cached_prompt_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "reasoning_content": self.reasoning_content,
            "reasoning_details": deep_thaw(self.reasoning_details),
            "thinking_blocks": deep_thaw(self.thinking_blocks),
            "reasoning_withholds": [event.to_dict() for event in self.reasoning_withholds],
            "provider_cost": self.provider_cost,
            "pricing_model": self.pricing_model,
            "provider_cost_source": self.provider_cost_source,
            "max_completion_tokens_requested": self.max_completion_tokens_requested,
            "planner_policy_hash": self.planner_policy_hash,
            "planner_call_ordinal": self.planner_call_ordinal,
            "call_id": self.call_id,
            "provider_served": self.provider_served,
            "tool_contract_dialect": self.tool_contract_dialect.value if self.tool_contract_dialect is not None else None,
            "strict_tool_count": self.strict_tool_count,
            "request_byte_split": self.request_byte_split.to_dict() if self.request_byte_split is not None else None,
            "context_budget": self.context_budget.to_dict() if self.context_budget is not None else None,
            "rejection_reason_source": self.rejection_reason_source,
        }


# Every source that can recognise a rejection's reason. ``unavailable`` names a
# rejection with no reason, so it never describes a size rejection.
_SIZE_REJECTION_SOURCES: Final[frozenset[str]] = frozenset(get_args(ReasonSource)) - {"unavailable"}


def _require_size_rejection_source(source: object, status: ComposerLLMCallStatus, error_message: str | None) -> None:
    """A recorded reason source must describe the size rejection the call records."""
    if type(source) is not str or source not in _SIZE_REJECTION_SOURCES:
        raise ValueError(f"rejection_reason_source must be one of {sorted(_SIZE_REJECTION_SOURCES)}, got {source!r}")
    if status is not ComposerLLMCallStatus.BAD_REQUEST_ERROR:
        raise ValueError("rejection_reason_source is recorded only on a rejected request")
    if error_message not in ("context_length_exceeded", "request_too_large"):
        raise ValueError("rejection_reason_source is recorded only on a size rejection")
    if (source == "http_status") != (error_message == "request_too_large"):
        raise ValueError("a request-too-large rejection is recognised only from its HTTP status")


class ComposerLLMCallRecorder(Protocol):
    """Append-only sink for :class:`ComposerLLMCall` records."""

    def record_llm_call(self, call: ComposerLLMCall) -> None:
        """Persist or buffer one LLM call record."""
        ...

    def resolve_session(self, session_id: str) -> None:
        """Hint that the session_id is now resolved."""
        ...
