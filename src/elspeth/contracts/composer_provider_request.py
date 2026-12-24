"""The tool definitions that the Composer sends to a model provider.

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
