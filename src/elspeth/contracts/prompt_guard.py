"""Owned inputs and closed outcomes for authoring prompt-guard services."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Final, Literal

from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin
from elspeth.contracts.errors import AuditIntegrityError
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

PROMPT_GUARD_TRUST_KEY = "_elspeth_prompt_guard_trust"
PROMPT_GUARD_CONTENT_PARTS_KEY = "_elspeth_prompt_guard_content_parts"
PROMPT_GUARD_TOOL_ARGUMENT_PARTS_KEY = "_elspeth_prompt_guard_tool_argument_parts"
PROMPT_GUARD_THINKING_PARTS_KEY = "_elspeth_prompt_guard_thinking_parts"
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


type PromptGuardTextMessage = dict[str, str | PromptGuardTrust | tuple[PromptGuardContentPart, ...]]


@dataclass(frozen=True, slots=True)
class _ToolTransportBinding:
    call_id: str
    content: str = field(repr=False)
    origin: ToolResultOrigin


@dataclass(slots=True)
class DetachedPromptGuardEvidence:
    """Mutable detached wire values and separate, immutable producer evidence.

    SDK preparation needs ordinary lists and dictionaries. Provider replay
    values await serialization, and producer evidence is revalidated before
    dispatch.
    """

    messages: list[dict[str, object]] = field(repr=False)
    trusted_message_indexes: frozenset[int]
    content_parts: tuple[tuple[PromptGuardContentPart, ...] | None, ...] = field(repr=False)
    tool_argument_parts: tuple[tuple[PromptGuardToolArgumentParts, ...] | None, ...] = field(repr=False)
    thinking_parts: tuple[PromptGuardThinkingParts | None, ...] = field(repr=False)
    _tool_bindings: tuple[_ToolTransportBinding | None, ...] = field(repr=False)

    def for_transport(self, messages: Sequence[dict[str, object]]) -> list[dict[str, object]]:
        """Carry the admitted origins to the final detachment before the SDK.

        The intermediate wire copy can acquire cache markers or pass through
        canonical JSON while being audited. Keep origins bound to their
        message positions, call IDs and content through those operations.
        """
        if len(messages) != len(self._tool_bindings):
            raise AuditIntegrityError("Message positions changed before physical dispatch")
        marked: list[dict[str, object]] = []
        for message, binding in zip(messages, self._tool_bindings, strict=True):
            is_tool = "role" in message and message["role"] == "tool"
            if binding is None:
                if is_tool:
                    raise AuditIntegrityError("Tool result changed before physical dispatch")
                marked.append(message)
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
            marked.append({**message, TOOL_RESULT_ORIGIN_KEY: binding.origin})
        return marked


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


def detach_prompt_guard_evidence(messages: Sequence[Mapping[str, Any]]) -> DetachedPromptGuardEvidence:
    """Separate nominal producer provenance from detached, marker-free wire input.

    Call this before wire hashing, provider-context capture or dispatch. A
    string decoded from user/model JSON cannot mint trusted provenance.
    """
    wire: list[dict[str, object]] = []
    trusted: set[int] = set()
    content_parts: list[tuple[PromptGuardContentPart, ...] | None] = []
    tool_argument_parts: list[tuple[PromptGuardToolArgumentParts, ...] | None] = []
    thinking_parts: list[PromptGuardThinkingParts | None] = []
    tool_bindings: list[_ToolTransportBinding | None] = []
    for index, message in enumerate(messages):
        binding = None
        if message.get("role") == "tool":
            if type(message) is not dict:
                raise AuditIntegrityError("Tool result must be an exact dict")
            if TOOL_RESULT_ORIGIN_KEY not in message:
                raise AuditIntegrityError("Tool result lacks its origin record")
            origin = message[TOOL_RESULT_ORIGIN_KEY]
            if type(origin) is not ToolResultOrigin:
                raise AuditIntegrityError("Tool result origin is not an owned tool record")
            if (
                "tool_call_id" not in message
                or type(call_id := message["tool_call_id"]) is not str
                or "content" not in message
                or type(content := message["content"]) is not str
            ):
                raise AuditIntegrityError("Tool result binding requires an exact string call ID and content")
            binding = _ToolTransportBinding(call_id, content, origin)
        elif TOOL_RESULT_ORIGIN_KEY in message:
            raise AuditIntegrityError("Tool result origin is not an owned tool record")
        tool_bindings.append(binding)
        if PROMPT_GUARD_TRUST_KEY in message:
            marker = message[PROMPT_GUARD_TRUST_KEY]
            if type(marker) is not PromptGuardTrust:
                raise AuditIntegrityError("Prompt guard trust marker is not an owned producer identity")
            trusted.add(index)
        parts = message[PROMPT_GUARD_CONTENT_PARTS_KEY] if PROMPT_GUARD_CONTENT_PARTS_KEY in message else None
        if PROMPT_GUARD_CONTENT_PARTS_KEY in message and (parts is None or PROMPT_GUARD_TRUST_KEY in message):
            raise AuditIntegrityError("Prompt guard content partition conflicts with whole-message provenance")
        content_parts.append(parts)
        arguments = message[PROMPT_GUARD_TOOL_ARGUMENT_PARTS_KEY] if PROMPT_GUARD_TOOL_ARGUMENT_PARTS_KEY in message else None
        if PROMPT_GUARD_TOOL_ARGUMENT_PARTS_KEY in message and (arguments is None or PROMPT_GUARD_TRUST_KEY in message):
            raise AuditIntegrityError("Prompt guard tool argument partition conflicts with whole-message provenance")
        tool_argument_parts.append(arguments)
        thinking = message[PROMPT_GUARD_THINKING_PARTS_KEY] if PROMPT_GUARD_THINKING_PARTS_KEY in message else None
        if PROMPT_GUARD_THINKING_PARTS_KEY in message and (thinking is None or PROMPT_GUARD_TRUST_KEY in message):
            raise AuditIntegrityError("Provider thinking partitions conflict with whole-message provenance")
        thinking_parts.append(thinking)
        wire.append(
            {
                key: value
                for key, value in message.items()
                if key
                not in (
                    PROMPT_GUARD_TRUST_KEY,
                    PROMPT_GUARD_CONTENT_PARTS_KEY,
                    PROMPT_GUARD_TOOL_ARGUMENT_PARTS_KEY,
                    PROMPT_GUARD_THINKING_PARTS_KEY,
                    TOOL_RESULT_ORIGIN_KEY,
                )
            }
        )
    detached = deepcopy(wire)
    admitted_parts = tuple(content_parts)
    validate_prompt_guard_content_parts(detached, admitted_parts)
    admitted_arguments = tuple(tool_argument_parts)
    validate_prompt_guard_tool_argument_parts(detached, admitted_arguments)
    admitted_thinking = tuple(thinking_parts)
    validate_prompt_guard_thinking_parts(detached, admitted_thinking)
    return DetachedPromptGuardEvidence(
        detached, frozenset(trusted), admitted_parts, admitted_arguments, admitted_thinking, tuple(tool_bindings)
    )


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


def detach_prompt_guard_messages(messages: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, object]], frozenset[int]]:
    """Preserve the existing two-value wire projection while stripping both markers."""
    evidence = detach_prompt_guard_evidence(messages)
    return evidence.messages, evidence.trusted_message_indexes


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
