"""Closed argument schemas shared by dispatch and call-record projection."""

from __future__ import annotations

from functools import cache
from types import MappingProxyType
from typing import Final, cast

from pydantic import JsonValue

from elspeth.contracts.composer_provider_request import FrozenToolDefinition
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.capability_skill import PLANNER_TERMINAL_TOOL_NAME

type ToolArgumentSchema = dict[str, JsonValue]

ENVELOPE_TOOL: Final = "set_pipeline"
ENVELOPE_KEY: Final = "pipeline"


@cache
def declared_tool_argument_schemas() -> MappingProxyType[str, ToolArgumentSchema]:
    from elspeth.web.composer.tools._registry import _TOOL_DEFS_BY_NAME

    return MappingProxyType(
        {name: cast(ToolArgumentSchema, deep_thaw(definition.parameters)) for name, definition in _TOOL_DEFS_BY_NAME.items()}
    )


def tool_argument_schemas_with(additional: tuple[FrozenToolDefinition, ...]) -> MappingProxyType[str, ToolArgumentSchema]:
    schemas = dict(declared_tool_argument_schemas())
    for definition in additional:
        if definition.name in schemas:
            raise RuntimeError("A tool argument schema has more than one owner")
        schemas[definition.name] = cast(ToolArgumentSchema, deep_thaw(definition.parameters))
    return MappingProxyType(schemas)


def enveloped(document: ToolArgumentSchema) -> ToolArgumentSchema:
    inner = dict(document)
    definitions = inner.pop("$defs", None)
    wrapper: ToolArgumentSchema = {
        "type": "object",
        "properties": {ENVELOPE_KEY: inner},
        "required": [ENVELOPE_KEY],
        "additionalProperties": False,
    }
    if definitions is not None:
        wrapper["$defs"] = definitions
    return wrapper


@cache
def tool_argument_schemas() -> MappingProxyType[str, ToolArgumentSchema]:
    from elspeth.web.composer.intercepted_tools import INTERCEPTED_TOOLS

    declared = dict(declared_tool_argument_schemas())
    intercepted = {name: cast(ToolArgumentSchema, tool.model.model_json_schema()) for name, tool in INTERCEPTED_TOOLS.items()}
    intercepted[PLANNER_TERMINAL_TOOL_NAME] = enveloped(intercepted[PLANNER_TERMINAL_TOOL_NAME])
    if declared.keys() & intercepted.keys():
        raise RuntimeError("A tool argument schema has more than one owner")
    return MappingProxyType({**declared, **intercepted})


@cache
def tool_argument_schema(tool_name: str) -> ToolArgumentSchema | None:
    declared = declared_tool_argument_schemas()
    if tool_name in declared:
        return declared[tool_name]
    return tool_argument_schemas().get(tool_name)
