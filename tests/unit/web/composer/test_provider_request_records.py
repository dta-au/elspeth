"""A sent message and a sent tool are closed contracts: ELSPETH decides every key but those of the JSON Schema.

The records are compared with what the lowering and the tool lists write.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from typing import Any, TypeAliasType, TypedDict, get_args, get_origin, get_type_hints, is_typeddict

import pytest
from pydantic import JsonValue, TypeAdapter

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_messages import (
    AssistantMessage,
    AssistantTextBlocks,
    ComposerMessage,
    SystemMessage,
    TextBlock,
    ToolCallRecord,
    ToolResultMessage,
    UserMessage,
    lower_for_provider,
)
from elspeth.contracts.composer_provider_request import FunctionTool, ProviderMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.open_mappings import JsonSchemaNode
from elspeth.contracts.prompt_guard import PromptGuardContentPart
from elspeth.core.canonical import canonical_json
from elspeth.web.composer.llm_response_parsing import apply_anthropic_cache_markers
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.provider_thinking import attach_provider_thinking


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
    assert _unclosed(ProviderMessage) == set()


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


_CALLS = (ToolCallRecord("call_a", "list_sources", "{}"),)
_THINKING = [{"type": "thinking", "thinking": "why", "signature": "opaque"}, {"type": "redacted_thinking", "data": "opaque"}]
_REPLAYED_BLOCKS = [
    {"type": "text", "text": "plain"},
    {"type": "text", "text": "null marker", "cache_control": None},
    {"type": "text", "text": "marked", "cache_control": {"type": "ephemeral"}},
    {"type": "text", "text": "marked with a lifetime", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
]
_MESSAGES: dict[str, ComposerMessage] = {
    "system text": SystemMessage("rules"),
    "system blocks": SystemMessage((TextBlock("one", cache_control=True), TextBlock("two"))),
    "user": UserMessage("question", cache_control=True),
    "assistant without content": AssistantMessage(tool_calls=_CALLS),
    "assistant null": AssistantMessage(None, tool_calls=_CALLS),
    "assistant text": AssistantMessage("answer", cache_control=True),
    "assistant texts": AssistantMessage(("one", "two")),
    "assistant blocks": AssistantMessage(AssistantTextBlocks.from_blocks(_REPLAYED_BLOCKS)),
    "assistant no blocks": AssistantMessage(AssistantTextBlocks.from_blocks([])),
    "assistant thinking": attach_provider_thinking(AssistantMessage("answer", tool_calls=_CALLS), _THINKING),
    "tool": ToolResultMessage(
        "call_a", "{}", (PromptGuardContentPart("{}"),), ToolResultOrigin("list_sources", ToolResultVariant.COMPLETED), cache_control=True
    ),
}


@pytest.mark.parametrize("message", _MESSAGES.values(), ids=_MESSAGES)
def test_every_sent_message_fits_its_record(message: ComposerMessage) -> None:
    projection = lower_for_provider([message])
    # The planner sends the rows after a canonical JSON round trip, the other callers as they were lowered.
    for wire in (projection.messages, json.loads(canonical_json(projection.messages))):
        (sent,) = projection.evidence.for_transport(wire)
        _assert_exact(ProviderMessage, sent)


@pytest.mark.parametrize(
    "written",
    [
        {"role": "developer", "content": "text"},
        {"role": "user", "content": "text", "name": "n"},
        {"role": "user", "content": "text", "cache_control": {"type": "ephemeral", "ttl": "5m"}},
        {"role": "tool", "content": "text"},
        {"role": "assistant", "content": [{"type": "text", "text": "t", "cache_control": {"type": "ephemeral", "ttl": "2h"}}]},
        {"role": "system", "content": "text", "cache_control": {"type": "ephemeral", "ttl": "5m"}},
        {"role": "user", "content": [{"type": "text", "text": "t"}]},
        {"role": "tool", "tool_call_id": "call_a", "content": None},
        {"role": "assistant", "content": "text", "name": "n"},
        {"role": "assistant", "content": "text", "reasoning_content": "why"},
        {"role": "assistant", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "n", "arguments": "{}"}, "index": 0}]},
        {
            "role": "assistant",
            "thinking_blocks": [{"type": "thinking", "thinking": "t", "signature": "s", "cache_control": {"type": "ephemeral"}}],
        },
    ],
    ids=[
        "role",
        "message key",
        "message marker with a lifetime",
        "missing call id",
        "unknown lifetime",
        "system marker with a lifetime",
        "user blocks",
        "tool null",
        "assistant name",
        "assistant reasoning",
        "tool call index",
        "marked thinking block",
    ],
)
def test_a_message_outside_the_record_is_seen(written: object) -> None:
    with pytest.raises((AssertionError, ValueError)):
        _assert_exact(ProviderMessage, written)
