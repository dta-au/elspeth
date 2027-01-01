"""Owned inputs and closed outcomes for authoring prompt-guard services."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Final, Literal, TypeGuard

from elspeth.contracts.composer_provider_request import ProviderMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_freeze
from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.contracts.literal_values import literal_values

PromptGuardRole = Literal["composer", "advisor"]
PromptGuardMode = Literal["required", "debug-when-unconfigured"]
PromptGuardDisposition = Literal["allow", "blocked", "unavailable", "cancelled", "debug_bypass"]
PromptGuardReason = Literal[
    "clean",
    "policy_blocked",
    "service_error",
    "timeout",
    "invalid_response",
    "unsupported_input",
    "cancelled",
    "guard_not_configured",
    "invalid_http_header_value",
]

_PROMPT_GUARD_ROLES: Final = literal_values(PromptGuardRole)
_PROMPT_GUARD_REASONS_BY_DISPOSITION: Final[Mapping[PromptGuardDisposition, tuple[PromptGuardReason, ...]]] = MappingProxyType(
    {
        "allow": ("clean",),
        "blocked": ("policy_blocked",),
        "unavailable": (
            "service_error",
            "timeout",
            "invalid_response",
            "unsupported_input",
            "guard_not_configured",
            "invalid_http_header_value",
        ),
        "cancelled": ("cancelled",),
        "debug_bypass": ("guard_not_configured",),
    }
)

# Azure Prompt Shields limits each physical call, not the complete authoring
# history. Longer inspection runs are sent in as many calls as required.
# https://learn.microsoft.com/en-us/azure/ai-services/content-safety/region-availability#service-limits
PROMPT_GUARD_MAX_TEXT_CHARACTERS = 10_000
PROMPT_GUARD_MAX_DOCUMENTS_PER_CALL = 5


class PromptGuardTrust(Enum):
    """In-process provenance minted by owned builders, never decoded from JSON."""

    INSTRUCTION = "operator_instruction"
    REFERENCE = "operator_reference"


@dataclass(frozen=True, slots=True)
class PromptGuardContentPart:
    """One complete producer-rendered unit, untrusted by default.

    ``text`` covers exact wire bytes. Owned serializers may separately carry
    decoded ``inspection_text`` so the detector reads the original words;
    an absent projection inspects ``text`` directly. Neither grants trust.
    """

    text: str = field(repr=False)
    trust: PromptGuardTrust | None = None
    inspection_text: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.text) is not str
            or (self.trust is not None and type(self.trust) is not PromptGuardTrust)
            or (self.inspection_text is not None and type(self.inspection_text) is not str)
        ):
            raise AuditIntegrityError("Prompt guard content part lacks exact owned provenance")


@dataclass(frozen=True, slots=True)
class PromptGuardToolArgumentParts:
    """Lossless untrusted units of one already-decoded tool argument string."""

    tool_call_index: int
    parts: tuple[PromptGuardContentPart, ...] = field(repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.tool_call_index) is not int
            or self.tool_call_index < 0
            or type(self.parts) is not tuple
            or any(type(part) is not PromptGuardContentPart or part.trust is not None for part in self.parts)
        ):
            raise AuditIntegrityError("Prompt guard tool arguments require owned untrusted semantic units")


@dataclass(frozen=True, slots=True)
class PromptGuardThinkingParts:
    """Lossless untrusted inspection of one provider-native thinking field."""

    parts: tuple[PromptGuardContentPart, ...] = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.parts) is not tuple or any(type(part) is not PromptGuardContentPart or part.trust is not None for part in self.parts):
            raise AuditIntegrityError("Provider thinking partitions require owned untrusted units")


@dataclass(frozen=True, slots=True)
class _ToolTransportBinding:
    call_id: str
    content: str = field(repr=False)
    origin: ToolResultOrigin
    content_parts: tuple[PromptGuardContentPart, ...] | None = field(repr=False)


def _equals_lowered_message(message: object, lowered: object) -> TypeGuard[ProviderMessage]:
    """Whether ``message`` equals the row its producer lowered, which is a provider message."""
    equal: bool = deep_freeze(message) == lowered
    return equal


@dataclass(frozen=True, slots=True)
class DetachedPromptGuardEvidence:
    """Immutable inspection evidence bound to the exact projected message values."""

    trusted_message_indexes: frozenset[int]
    credential_scan_message_indexes: frozenset[int]
    content_parts: tuple[tuple[PromptGuardContentPart, ...] | None, ...] = field(repr=False)
    tool_argument_parts: tuple[tuple[PromptGuardToolArgumentParts, ...] | None, ...] = field(repr=False)
    thinking_parts: tuple[PromptGuardThinkingParts | None, ...] = field(repr=False)
    _tool_bindings: tuple[_ToolTransportBinding | None, ...] = field(repr=False)
    _bound_messages: tuple[Mapping[str, object], ...] = field(repr=False)

    def __post_init__(self) -> None:
        # A caller may retain aliases to the detached SDK containers. Capture
        # the complete subject of trust before any of those containers escape.
        object.__setattr__(self, "_bound_messages", deep_freeze(self._bound_messages))
        bound = self._bound_messages
        if any(type(row) is not MappingProxyType for row in bound):
            raise AuditIntegrityError("Prompt guard evidence requires a message object for every bound row")
        if type(self.credential_scan_message_indexes) is not frozenset or any(
            type(index) is not int or index < 0 or index >= len(bound) for index in self.credential_scan_message_indexes
        ):
            raise AuditIntegrityError("Credential-scan evidence lacks exact message positions")

    def for_transport(self, messages: Sequence[Mapping[str, object]]) -> list[ProviderMessage]:
        """Check the prepared wire against producer evidence without serializing it.

        The intermediate wire copy can acquire cache markers or pass through
        canonical JSON while being audited. Keep origins bound to their
        message positions, call IDs and content through those operations.
        """
        if len(messages) != len(self._tool_bindings):
            raise AuditIntegrityError("Message positions changed before physical dispatch")
        for message, binding in zip(messages, self._tool_bindings, strict=True):
            is_tool = "role" in message and message["role"] == "tool"
            if binding is None:
                if is_tool:
                    raise AuditIntegrityError("Tool result changed before physical dispatch")
                continue
            if (
                type(message) is not dict
                or not is_tool
                or "tool_call_id" not in message
                or type(call_id := message["tool_call_id"]) is not str
                or "content" not in message
                or type(content := message["content"]) is not str
                or call_id != binding.call_id
                or content != binding.content
            ):
                raise AuditIntegrityError("Tool result changed before physical dispatch")
        validate_prompt_guard_content_parts(messages, self.content_parts)
        validate_prompt_guard_tool_argument_parts(messages, self.tool_argument_parts)
        validate_prompt_guard_thinking_parts(messages, self.thinking_parts)
        transport: list[ProviderMessage] = []
        for message, original in zip(messages, self._bound_messages, strict=True):
            if type(message) is not dict:
                raise AuditIntegrityError("Expected an exact wire message before physical dispatch")
            expected = original
            if "cache_control" not in original and "cache_control" in message and message["cache_control"] == {"type": "ephemeral"}:
                # A cache breakpoint may be added between inspection and send.
                expected = {**original, "cache_control": message["cache_control"]}
            if not _equals_lowered_message(message, expected):
                raise AuditIntegrityError("Message changed before physical dispatch")
            transport.append(message)
        return transport


def validate_prompt_guard_content_parts(
    messages: Sequence[Mapping[str, Any]], content_parts: tuple[tuple[PromptGuardContentPart, ...] | None, ...]
) -> None:
    """Reject foreign, missing or overlapping coverage before interpreting trust."""
    if type(content_parts) is not tuple or len(content_parts) != len(messages):
        raise AuditIntegrityError("Prompt guard content partition lacks exact message positions")
    for message, parts in zip(messages, content_parts, strict=True):
        if parts is None:
            continue
        if type(parts) is not tuple or any(type(part) is not PromptGuardContentPart for part in parts):
            raise AuditIntegrityError("Prompt guard content partition is not an owned producer identity")
        if "content" not in message or type(message["content"]) is not str or "".join(part.text for part in parts) != message["content"]:
            raise AuditIntegrityError("Prompt guard content partition does not cover the complete wire content")


def validate_prompt_guard_thinking_parts(
    messages: Sequence[Mapping[str, Any]], partitions: tuple[PromptGuardThinkingParts | None, ...]
) -> None:
    """Bind nominal inspection units to the complete original native field."""
    if type(partitions) is not tuple or len(partitions) != len(messages):
        raise AuditIntegrityError("Provider thinking partition lacks exact message positions")
    for message, entry in zip(messages, partitions, strict=True):
        if entry is None:
            continue
        if (
            type(entry) is not PromptGuardThinkingParts
            or "role" not in message
            or message["role"] != "assistant"
            or "thinking_blocks" not in message
        ):
            raise AuditIntegrityError("Provider thinking partition has no owned assistant field")
        try:
            serialized = json.dumps(message["thinking_blocks"], ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            raise AuditIntegrityError("Provider thinking field is not finite wire JSON") from None
        if "".join(part.text for part in entry.parts) != serialized:
            raise AuditIntegrityError("Provider thinking partition does not cover its complete wire field")


def validate_prompt_guard_tool_argument_parts(
    messages: Sequence[Mapping[str, Any]], partitions: tuple[tuple[PromptGuardToolArgumentParts, ...] | None, ...]
) -> None:
    """Bind each unique argument partition to its complete original wire string."""
    if type(partitions) is not tuple or len(partitions) != len(messages):
        raise AuditIntegrityError("Prompt guard tool argument partition lacks exact message positions")
    for message, entries in zip(messages, partitions, strict=True):
        if entries is None:
            continue
        if type(entries) is not tuple or any(type(entry) is not PromptGuardToolArgumentParts for entry in entries):
            raise AuditIntegrityError("Prompt guard tool argument partition is not an owned producer identity")
        if len({entry.tool_call_index for entry in entries}) != len(entries):
            raise AuditIntegrityError("Prompt guard tool argument partition overlaps a tool call")
        calls = message["tool_calls"] if "tool_calls" in message else None
        if not isinstance(calls, (list, tuple)):
            raise AuditIntegrityError("Prompt guard tool argument partition has no complete wire tool calls")
        for entry in entries:
            if entry.tool_call_index >= len(calls):
                raise AuditIntegrityError("Prompt guard tool argument partition names an absent tool call")
            call = calls[entry.tool_call_index]
            function = call["function"] if isinstance(call, Mapping) and "function" in call else None
            arguments = function["arguments"] if isinstance(function, Mapping) and "arguments" in function else None
            if type(arguments) is not str or "".join(part.text for part in entry.parts) != arguments:
                raise AuditIntegrityError("Prompt guard tool argument partition does not cover the complete wire arguments")


@dataclass(frozen=True, slots=True)
class PromptGuardRequest:
    """Exact request evidence, with genuine user input separate from documents."""

    role: PromptGuardRole
    user_prompt: str = field(repr=False)
    documents: tuple[str, ...] = field(repr=False)
    request_hash: str

    def __post_init__(self) -> None:
        if self.role not in _PROMPT_GUARD_ROLES:
            raise AuditIntegrityError("Prompt guard target is outside its closed vocabulary")
        if type(self.user_prompt) is not str or type(self.documents) is not tuple or any(type(item) is not str for item in self.documents):
            raise AuditIntegrityError("Prompt guard content lacks immutable text provenance")
        if not is_lower_sha256_hex(self.request_hash):
            raise AuditIntegrityError("Prompt guard request lacks an exact content binding")


@dataclass(frozen=True, slots=True)
class PromptGuardDecision:
    """A specialist service's admitted decision; never arbitrary provider prose."""

    disposition: PromptGuardDisposition
    reason: PromptGuardReason

    def __post_init__(self) -> None:
        pairs = _PROMPT_GUARD_REASONS_BY_DISPOSITION
        if self.disposition not in pairs or self.reason not in pairs[self.disposition]:
            raise AuditIntegrityError("Prompt guard decision is outside its closed coherent vocabulary")


@dataclass(frozen=True, slots=True)
class PromptGuardCall:
    """One complete physical request and the input positions it carries."""

    payload: bytes = field(repr=False)
    document_indexes: tuple[int, ...]
    carries_user_prompt: bool

    def __post_init__(self) -> None:
        if (
            type(self.payload) is not bytes
            or type(self.document_indexes) is not tuple
            or any(type(index) is not int or index < 0 for index in self.document_indexes)
            or type(self.carries_user_prompt) is not bool
        ):
            raise AuditIntegrityError("Prompt guard call lacks exact owned payload coverage")


@dataclass(frozen=True, slots=True)
class PromptGuardUnsupportedInput:
    """The adapter cannot cover this complete request."""


@dataclass(frozen=True, slots=True)
class PromptGuardCallPlan:
    """Ordered physical calls or an explicit unsupported-input outcome."""

    calls: tuple[PromptGuardCall, ...] | PromptGuardUnsupportedInput

    def __post_init__(self) -> None:
        if type(self.calls) is PromptGuardUnsupportedInput:
            return
        if type(self.calls) is not tuple or not self.calls or any(type(call) is not PromptGuardCall for call in self.calls):
            raise AuditIntegrityError("Prompt guard call plan requires owned physical calls")


@dataclass(frozen=True, slots=True)
class PromptGuardCallResult:
    """The admitted decision from one physical request."""

    decision: PromptGuardDecision
    retryable: bool = False

    def __post_init__(self) -> None:
        if type(self.decision) is not PromptGuardDecision or type(self.retryable) is not bool:
            raise AuditIntegrityError("Prompt guard call result requires an owned decision")
        if self.retryable and (self.decision.disposition != "unavailable" or self.decision.reason not in ("service_error", "timeout")):
            raise AuditIntegrityError("Only a transport or service failure permits retry")


class PromptGuardRequestUnavailable(Exception):
    """An adapter could not complete one planned request; carries its owned unavailable decision."""

    def __init__(self, decision: PromptGuardDecision) -> None:
        if type(decision) is not PromptGuardDecision or decision.disposition != "unavailable":
            raise AuditIntegrityError("Prompt guard request failure requires an owned unavailable decision")
        super().__init__(decision.reason)
        self.decision = decision


class PromptGuardClient(ABC):
    """Nominal extension point for dedicated detector transports."""

    @property
    @abstractmethod
    def adapter(self) -> str:
        """Nonsecret registered adapter identity."""

    @property
    @abstractmethod
    def policy_fingerprint(self) -> str:
        """Stable identity of the operator's nonsecret service/policy settings."""

    @property
    @abstractmethod
    def timeout_seconds(self) -> float:
        """Bound for a complete invocation, not each individual segment."""

    @property
    def pack_characters(self) -> int:
        """Maximum characters in one packed document."""
        return PROMPT_GUARD_MAX_TEXT_CHARACTERS

    @abstractmethod
    def plan_calls(self, request: PromptGuardRequest) -> PromptGuardCallPlan:
        """Deterministically describe every physical request without I/O."""

    @abstractmethod
    async def inspect_call(self, call: PromptGuardCall) -> PromptGuardCallResult:
        """Send one physical request and admit its decision."""

    @abstractmethod
    def request_context(self) -> AbstractAsyncContextManager[None]:
        """Keep transport resources scoped to one planned request.

        Every physical call of the request runs inside it. An adapter that
        cannot open or close its transport raises
        ``PromptGuardRequestUnavailable`` with the decision for the request.
        """
