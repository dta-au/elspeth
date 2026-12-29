"""Owned Composer messages and their projection into detached provider requests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import ClassVar, Final, Literal, TypeIs, final

from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.prompt_guard import (
    DetachedPromptGuardEvidence,
    PromptGuardContentPart,
    PromptGuardThinkingParts,
    PromptGuardToolArgumentParts,
    PromptGuardTrust,
    _ToolTransportBinding,
    validate_prompt_guard_content_parts,
    validate_prompt_guard_thinking_parts,
    validate_prompt_guard_tool_argument_parts,
)

type _ContentParts = tuple[PromptGuardContentPart, ...] | None
type _ArgumentParts = tuple[PromptGuardToolArgumentParts, ...] | None

_OWNED_PROVIDER_CONTEXT_TOOL_RESULTS: Final = frozenset(
    {
        "diff_pipeline",
        "get_expression_grammar",
        "get_pipeline_state",
        "get_plugin_assistance",
        "get_plugin_schema",
        "inspect_prompt_targets",
        "list_sinks",
        "list_sources",
        "list_transforms",
    }
)


class _Omitted(Enum):
    CONTENT = "omitted"


OMITTED: Final = _Omitted.CONTENT


def is_assistant_replay_content(value: object) -> TypeIs[str | tuple[str, ...] | None]:
    """Recognize visible provider content, preserving tuple text until canonical serialization."""
    return value is None or type(value) is str or (type(value) is tuple and all(type(item) is str for item in value))


def _validate_content(
    content: str | tuple[TextBlock, ...] | tuple[str, ...] | AssistantTextBlocks | None | _Omitted,
    trust: PromptGuardTrust | None,
    parts: _ContentParts,
    cache_control: bool,
) -> None:
    if type(cache_control) is not bool:
        raise AuditIntegrityError("Invalid Composer cache marker")
    if trust is not None and (type(trust) is not PromptGuardTrust or parts is not None):
        raise AuditIntegrityError("Whole-message trust requires an owned identity and excludes content partitions")
    if parts is not None:
        validate_prompt_guard_content_parts([{"content": content}], (parts,))


@final
@dataclass(frozen=True, slots=True)
class TextBlock:
    """An advisor system text block with an optional ephemeral cache breakpoint."""

    text: str = field(repr=False)
    cache_control: bool = False

    def __post_init__(self) -> None:
        if type(self.text) is not str or type(self.cache_control) is not bool:
            raise AuditIntegrityError("Invalid Composer text block")


@final
@dataclass(frozen=True, slots=True)
class _ReplayTextBlock:
    """One provider text block. Preserve field order at both levels of the wire."""

    text: str = field(repr=False)
    keys: tuple[str, ...]
    cache_control: tuple[tuple[str, str], ...] | None

    def __post_init__(self) -> None:
        if type(self.text) is not str or type(self.keys) is not tuple or any(type(key) is not str for key in self.keys):
            raise ValueError("Invalid assistant text block")
        required = {"type", "text"}
        if self.cache_control is not None or "cache_control" in self.keys:
            required.add("cache_control")
        if len(self.keys) != len(required) or set(self.keys) != required:
            raise ValueError("Invalid assistant text block fields")
        if self.cache_control is None:
            return
        if type(self.cache_control) is not tuple or any(
            type(pair) is not tuple or len(pair) != 2 or type(pair[0]) is not str or type(pair[1]) is not str for pair in self.cache_control
        ):
            raise ValueError("Invalid assistant cache fields")
        cache = dict(self.cache_control)
        if len(cache) != len(self.cache_control) or cache not in (
            {"type": "ephemeral"},
            {"type": "ephemeral", "ttl": "5m"},
            {"type": "ephemeral", "ttl": "1h"},
        ):
            raise ValueError("Unsupported assistant cache control")

    @classmethod
    def from_block(cls, value: object) -> _ReplayTextBlock:
        if (
            type(value) is not dict
            or "type" not in value
            or "text" not in value
            or type(value["type"]) is not str
            or value["type"] != "text"
        ):
            raise ValueError("Expected an assistant text block")
        cache = value["cache_control"] if "cache_control" in value else None
        if cache is not None and type(cache) is not dict:
            raise ValueError("Expected an assistant cache object or null")
        return cls(value["text"], tuple(value), None if cache is None else tuple(cache.items()))

    def wire_block(self) -> dict[str, str | dict[str, str] | None]:
        fields = {"type": "text", "text": self.text, "cache_control": None if self.cache_control is None else dict(self.cache_control)}
        return {key: fields[key] for key in self.keys}


@final
@dataclass(frozen=True, slots=True)
class AssistantTextBlocks:
    """Immutable assistant replay, including the explicit empty array."""

    blocks: tuple[_ReplayTextBlock, ...]

    def __post_init__(self) -> None:
        if type(self.blocks) is not tuple or any(type(block) is not _ReplayTextBlock for block in self.blocks):
            raise AuditIntegrityError("Assistant replay requires owned text blocks")

    @classmethod
    def from_blocks(cls, value: object) -> AssistantTextBlocks:
        if type(value) is not list and type(value) is not tuple:
            raise ValueError("Expected a sequence of assistant text blocks")
        return cls(tuple(_ReplayTextBlock.from_block(block) for block in value))


@final
@dataclass(frozen=True, slots=True)
class ToolCallRecord:
    """An admitted function call retaining its exact encoded arguments."""

    id: str
    name: str
    arguments: str = field(repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.id) is not str
            or not self.id.strip()
            or type(self.name) is not str
            or not self.name.strip()
            or type(self.arguments) is not str
        ):
            raise AuditIntegrityError("Invalid Composer tool call")


@final
@dataclass(frozen=True, slots=True)
class ProviderThinking:
    """Ordered native fields and their separate, lossless inspection evidence."""

    blocks: tuple[tuple[tuple[str, str], ...], ...] = field(repr=False)
    parts: PromptGuardThinkingParts = field(repr=False)

    @classmethod
    def from_blocks(cls, blocks: Sequence[Mapping[str, str]], parts: PromptGuardThinkingParts) -> ProviderThinking:
        """Freeze fields already admitted by the provider response boundary."""
        frozen = []
        for block in blocks:
            if not isinstance(block, Mapping):
                raise AuditIntegrityError("Provider thinking requires native block objects")
            frozen.append(tuple(block.items()))
        return cls(tuple(frozen), parts)

    def __post_init__(self) -> None:
        if type(self.blocks) is not tuple or not self.blocks or type(self.parts) is not PromptGuardThinkingParts:
            raise AuditIntegrityError("Provider thinking requires complete native blocks and inspection parts")
        for block in self.blocks:
            if type(block) is not tuple or any(
                type(pair) is not tuple or len(pair) != 2 or type(pair[0]) is not str or type(pair[1]) is not str for pair in block
            ):
                raise AuditIntegrityError("Invalid provider thinking fields")
            fields = dict(block)
            if len(fields) != len(block) or "type" not in fields:
                raise AuditIntegrityError("Invalid provider thinking field names")
            if fields["type"] == "thinking":
                valid = set(fields) == {"type", "thinking", "signature"} and bool(fields["signature"])
            elif fields["type"] == "redacted_thinking":
                valid = set(fields) == {"type", "data"} and bool(fields["data"])
            else:
                valid = False
            if not valid:
                raise AuditIntegrityError("Invalid provider thinking block")
            for value in fields.values():
                try:
                    value.encode("utf-8")
                except UnicodeEncodeError:
                    raise AuditIntegrityError("Invalid provider thinking UTF-8") from None
        validate_prompt_guard_thinking_parts([{"role": "assistant", "thinking_blocks": self.wire_blocks()}], (self.parts,))

    def wire_blocks(self) -> list[dict[str, str]]:
        return [dict(block) for block in self.blocks]


@final
@dataclass(frozen=True, slots=True)
class SystemMessage:
    role: ClassVar[Literal["system"]] = "system"
    content: str | tuple[TextBlock, ...] = field(repr=False)
    trust: PromptGuardTrust | None = None
    content_parts: _ContentParts = field(default=None, repr=False)
    cache_control: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if type(self.content) is not str and (
            type(self.content) is not tuple or not self.content or any(type(block) is not TextBlock for block in self.content)
        ):
            raise AuditIntegrityError("System message requires exact text or owned text blocks")
        _validate_content(self.content, self.trust, self.content_parts, self.cache_control)


@final
@dataclass(frozen=True, slots=True)
class UserMessage:
    role: ClassVar[Literal["user"]] = "user"
    content: str = field(repr=False)
    trust: PromptGuardTrust | None = None
    content_parts: _ContentParts = field(default=None, repr=False)
    user_authored: bool = False
    user_message_id: str | None = None
    cache_control: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if type(self.content) is not str or type(self.user_authored) is not bool:
            raise AuditIntegrityError("Invalid Composer user message")
        if self.user_message_id is not None and (
            not self.user_authored or type(self.user_message_id) is not str or not self.user_message_id.strip()
        ):
            raise AuditIntegrityError("Only human-authored messages can carry a user message ID")
        _validate_content(self.content, self.trust, self.content_parts, self.cache_control)
        if self.user_authored and (
            self.trust is not None or (self.content_parts is not None and any(part.trust is not None for part in self.content_parts))
        ):
            raise AuditIntegrityError("Human-authored text cannot carry operator trust")


@final
@dataclass(frozen=True, slots=True)
class AssistantMessage:
    role: ClassVar[Literal["assistant"]] = "assistant"
    trust: ClassVar[None] = None
    content: str | tuple[str, ...] | AssistantTextBlocks | None | _Omitted = field(default=OMITTED, repr=False)
    tool_calls: tuple[ToolCallRecord, ...] | None = None
    tool_argument_parts: _ArgumentParts = field(default=None, repr=False)
    thinking: ProviderThinking | None = field(default=None, repr=False)
    content_parts: _ContentParts = field(default=None, repr=False)
    cache_control: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if self.content is not OMITTED and type(self.content) is not AssistantTextBlocks and not is_assistant_replay_content(self.content):
            raise AuditIntegrityError("Invalid assistant replay content")
        _validate_content(self.content, self.trust, self.content_parts, self.cache_control)
        if self.thinking is not None and type(self.thinking) is not ProviderThinking:
            raise AuditIntegrityError("Assistant thinking must be an owned provider record")
        if self.tool_calls is None:
            if self.tool_argument_parts is not None:
                raise AuditIntegrityError("Argument partitions require assistant tool calls")
            return
        if type(self.tool_calls) is not tuple or any(type(call) is not ToolCallRecord for call in self.tool_calls):
            raise AuditIntegrityError("Assistant requires owned tool calls")
        if len({call.id for call in self.tool_calls}) != len(self.tool_calls):
            raise AuditIntegrityError("Assistant repeats a tool call ID")
        if self.tool_argument_parts is not None:
            validate_prompt_guard_tool_argument_parts(
                [{"tool_calls": [{"function": {"arguments": call.arguments}} for call in self.tool_calls]}],
                (self.tool_argument_parts,),
            )


@final
@dataclass(frozen=True, slots=True)
class ToolResultMessage:
    role: ClassVar[Literal["tool"]] = "tool"
    trust: ClassVar[None] = None
    tool_call_id: str
    content: str = field(repr=False)
    content_parts: _ContentParts = field(repr=False)
    origin: ToolResultOrigin
    cache_control: bool = field(default=False, kw_only=True)
    _binding: _ToolTransportBinding | None = field(default=None, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if type(self.origin) is not ToolResultOrigin:
            raise AuditIntegrityError("Composer tool result requires an owned origin")
        if type(self.tool_call_id) is not str or not self.tool_call_id.strip() or type(self.content) is not str:
            raise AuditIntegrityError("Invalid tool result call ID or content")
        if self.content_parts is None and self.origin.variant is not ToolResultVariant.SUBSTITUTION:
            raise AuditIntegrityError("A tool result requires its content partition")
        _validate_content(self.content, self.trust, self.content_parts, self.cache_control)
        # Bind at the producer. A dataclass copy carries the original binding,
        # so it can add a cache marker but cannot relabel or rewrite the result.
        binding = _ToolTransportBinding(self.tool_call_id, self.content, self.origin, self.content_parts)
        if self._binding is None:
            object.__setattr__(self, "_binding", binding)
        elif type(self._binding) is not _ToolTransportBinding or self._binding != binding:
            raise AuditIntegrityError("Tool result changed after construction")


type ComposerMessage = SystemMessage | UserMessage | AssistantMessage | ToolResultMessage


@dataclass(slots=True)
class ProviderMessageProjection:
    """Mutable JSON for SDK preparation alongside its separate, immutable evidence."""

    messages: list[dict[str, object]] = field(repr=False)
    evidence: DetachedPromptGuardEvidence = field(repr=False)


def lower_for_provider(messages: Sequence[ComposerMessage]) -> ProviderMessageProjection:
    """Allocate fresh wire containers, binding immutable producer evidence by position."""
    records = tuple(messages)
    if any(type(row) not in (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage) for row in records):
        raise AuditIntegrityError("Only owned Composer messages can be lowered")
    wire_messages: list[dict[str, object]] = []
    for message in records:
        wire_messages.append({"role": message.role})
        wire = wire_messages[-1]
        if isinstance(message, ToolResultMessage):
            wire["tool_call_id"] = message.tool_call_id
            wire["content"] = message.content
        elif isinstance(message, AssistantMessage):
            if isinstance(message.content, AssistantTextBlocks):
                wire["content"] = [block.wire_block() for block in message.content.blocks]
            elif message.content is not OMITTED:
                wire["content"] = message.content
            if message.tool_calls is not None:
                wire["tool_calls"] = [
                    {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
                    for call in message.tool_calls
                ]
            if message.thinking is not None:
                wire["thinking_blocks"] = message.thinking.wire_blocks()
        else:
            wire["content"] = (
                [
                    {"type": "text", "text": block.text, **({"cache_control": {"type": "ephemeral"}} if block.cache_control else {})}
                    for block in message.content
                ]
                if isinstance(message.content, tuple)
                else message.content
            )
        if message.cache_control:
            wire["cache_control"] = {"type": "ephemeral"}
    evidence = DetachedPromptGuardEvidence(
        _bound_messages=tuple(wire_messages),
        trusted_message_indexes=frozenset(i for i, row in enumerate(records) if row.trust is not None),
        credential_scan_message_indexes=frozenset(
            i
            for i, row in enumerate(records)
            if (type(row) is UserMessage and row.trust is None)
            or type(row) is AssistantMessage
            or (type(row) is ToolResultMessage and row.origin.tool_name not in _OWNED_PROVIDER_CONTEXT_TOOL_RESULTS)
        ),
        content_parts=tuple(row.content_parts for row in records),
        tool_argument_parts=tuple(row.tool_argument_parts if isinstance(row, AssistantMessage) else None for row in records),
        thinking_parts=tuple(
            row.thinking.parts if isinstance(row, AssistantMessage) and row.thinking is not None else None for row in records
        ),
        _tool_bindings=tuple(row._binding if isinstance(row, ToolResultMessage) else None for row in records),
    )
    return ProviderMessageProjection(wire_messages, evidence)
