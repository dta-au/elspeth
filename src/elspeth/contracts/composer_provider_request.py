"""The messages and tool definitions that the Composer sends to a model provider.

ELSPETH writes every key here, so each record is closed. Only ``parameters`` stays
open: it is a JSON Schema document, whose keys the JSON Schema standard decides.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict, cast

from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.open_mappings import JsonSchemaNode


class ToolDefinition(TypedDict):
    """One tool of the registry as plain JSON."""

    name: str
    description: str
    parameters: JsonSchemaNode


class SentToolFunction(ToolDefinition):
    """``strict`` is present, true or false, exactly on the ``openai_strict`` dialect."""

    strict: NotRequired[bool]


class CacheControl(TypedDict):
    type: Literal["ephemeral"]


class FunctionTool(TypedDict):
    """One entry of a request's ``tools`` list."""

    type: Literal["function"]
    function: SentToolFunction
    cache_control: NotRequired[CacheControl]


class ProviderToolCallFunction(TypedDict):
    """The tool a call names, and its arguments as JSON text."""

    name: str
    arguments: str


class ProviderToolCall(TypedDict):
    """One tool call of an assistant message, as it is sent back to the provider."""

    id: str
    type: Literal["function"]
    function: ProviderToolCallFunction


class ReplayCacheControl(CacheControl):
    """The cache marker of a replayed assistant block, which may carry a lifetime."""

    ttl: NotRequired[Literal["5m", "1h"]]


class ProviderTextBlock(TypedDict):
    """One text block of a system message or of a replayed assistant message."""

    type: Literal["text"]
    text: str
    cache_control: NotRequired[ReplayCacheControl | None]


class ProviderThinkingBlock(TypedDict):
    type: Literal["thinking"]
    thinking: str
    signature: str


class ProviderRedactedThinkingBlock(TypedDict):
    type: Literal["redacted_thinking"]
    data: str


class ProviderSystemMessage(TypedDict):
    role: Literal["system"]
    content: str | list[ProviderTextBlock]
    cache_control: NotRequired[CacheControl]


class ProviderUserMessage(TypedDict):
    role: Literal["user"]
    content: str
    cache_control: NotRequired[CacheControl]


class ProviderAssistantMessage(TypedDict):
    """``content`` is absent, null, text, several texts or text blocks, as the provider wrote it.

    Several texts are a tuple when lowered and a list after a JSON round trip.
    """

    role: Literal["assistant"]
    content: NotRequired[str | tuple[str, ...] | list[str] | list[ProviderTextBlock] | None]
    tool_calls: NotRequired[list[ProviderToolCall]]
    thinking_blocks: NotRequired[list[ProviderThinkingBlock | ProviderRedactedThinkingBlock]]
    cache_control: NotRequired[CacheControl]


class ProviderToolMessage(TypedDict):
    role: Literal["tool"]
    tool_call_id: str
    content: str
    cache_control: NotRequired[CacheControl]


type ProviderMessage = ProviderSystemMessage | ProviderUserMessage | ProviderAssistantMessage | ProviderToolMessage
"""One entry of a request's ``messages`` list."""


@dataclass(frozen=True, slots=True)
class FrozenToolDefinition:
    """The registry's own copy of a tool definition. Callers get a fresh one from :meth:`thawed`."""

    name: str
    description: str
    parameters: JsonSchemaNode

    def __post_init__(self) -> None:
        freeze_fields(self, "parameters")

    def thawed(self) -> ToolDefinition:
        """Return plain JSON that shares nothing with this record: lists for every array, key order kept."""
        return {"name": self.name, "description": self.description, "parameters": cast(JsonSchemaNode, deep_thaw(self.parameters))}
