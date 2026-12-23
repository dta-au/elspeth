"""A sent tool is a closed contract: ELSPETH decides every key but those of the JSON Schema.

The records are compared with what the tool lists write.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any, TypeAliasType, TypedDict, get_args, get_origin, get_type_hints, is_typeddict

import pytest
from pydantic import JsonValue, TypeAdapter

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_provider_request import FunctionTool
from elspeth.contracts.open_mappings import JsonSchemaNode
from elspeth.web.composer.llm_response_parsing import apply_anthropic_cache_markers
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions


def _unclosed(annotation: Any, path: str = "") -> set[str]:
    """The paths under ``annotation`` where the type does not decide the keys or the value.

    That is every mapping that is not a record, ``Any``, ``object``, and a container
    without a content type. Aliases and records are entered; ``JsonValue`` is a
    closed value type and is not.
    """
    if annotation in (Any, object):
        return {path}
    if annotation is JsonValue:
        return set()
    if isinstance(annotation, TypeAliasType):
        return _unclosed(annotation.__value__, path)
    if is_typeddict(annotation):
        return {found for name, hint in get_type_hints(annotation).items() for found in _unclosed(hint, f"{path}.{name}" if path else name)}
    arguments = get_args(annotation)
    container = get_origin(annotation) or annotation
    if isinstance(container, type) and container not in (str, bytes):
        if issubclass(container, Mapping):
            return {path}
        if issubclass(container, Collection):
            return {found for argument in arguments for found in _unclosed(argument, f"{path}[]")} if arguments else {path}
    return {found for argument in arguments for found in _unclosed(argument, path)}


type _LooseAlias = dict[str, Any]


class _RecordWithLooseField(TypedDict):
    block: list[_LooseAlias | None]


@pytest.mark.parametrize(
    ("annotation", "found"),
    [
        (Any, {""}),
        (dict, {""}),
        (list, {""}),
        (list[object], {"[]"}),
        (dict[str, Any], {""}),
        (dict[str, str], {""}),
        (_LooseAlias, {""}),
        (JsonSchemaNode, {""}),
        (_RecordWithLooseField, {"block[]"}),
        (str | tuple[str, ...] | None, set()),
        (JsonValue, set()),
    ],
    ids=str,
)
def test_an_open_type_is_found_under_every_spelling(annotation: Any, found: set[str]) -> None:
    assert _unclosed(annotation) == found


def test_only_the_json_schema_of_a_tool_is_open() -> None:
    """A JSON Schema's keys belong to the standard."""
    assert _unclosed(FunctionTool) == {"function.parameters"}


def _assert_exact(record: Any, written: object) -> None:
    """The strict parse drops a key that the record does not name, so equality proves that there is none."""
    assert TypeAdapter(record).validate_python(written, strict=True) == written


@pytest.mark.parametrize("dialect", ToolContractDialect)
def test_every_sent_tool_fits_its_record(dialect: ToolContractDialect) -> None:
    for tools in (composer_loop_tool_definitions(dialect), planner_tool_definitions(dialect=dialect)):
        _, marked = apply_anthropic_cache_markers([], tools)
        assert marked is not None and "cache_control" in marked[-1]
        for tool in [*tools, *marked]:
            _assert_exact(FunctionTool, tool)


@pytest.mark.parametrize(
    "written",
    [
        {"type": "function", "function": {"name": "n", "description": "d", "parameters": {}, "strictt": True}},
        {"type": "function", "function": {"name": "n", "description": "d", "parameters": {}}, "cache": {"type": "ephemeral"}},
        {"type": "function", "function": {"name": "n", "parameters": {}}},
    ],
    ids=["function key", "tool key", "missing key"],
)
def test_a_tool_outside_the_record_is_seen(written: object) -> None:
    with pytest.raises((AssertionError, ValueError)):
        _assert_exact(FunctionTool, written)
