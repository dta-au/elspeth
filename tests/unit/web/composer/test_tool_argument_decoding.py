"""Every reader of a tool call's argument text decodes it the same way."""

from __future__ import annotations

import json

import pytest

from elspeth.web.composer._compose_loop_carriers import (
    UnusableModelResponse,
    _AdmittedToolBatch,
    _AdmittedToolCall,
    _AdmittedToolFunction,
)
from elspeth.web.composer.bounded_json import DuplicateJsonObjectNameError, JsonBoundaryError, bounded_json_loads, bounded_tool_arguments
from elspeth.web.composer.recovery_controls import RECOVERY_TOOL_NAMES, parse_recovery_tool_batch


@pytest.mark.parametrize(
    "text",
    ("{}", '{"a": 1, "b": {"a": [1.5, null, {"a": "x"}]}}', '{"a": 1, "A": 2, "": 3}', '[{"a": 1}, {"a": 2}]', '"text"', "null"),
)
def test_sound_text_decodes_as_ordinary_json(text: str) -> None:
    decoded = bounded_tool_arguments(text, label="call arguments")
    assert decoded == json.loads(text) == bounded_json_loads(text, label="call arguments")
    assert type(decoded) is type(json.loads(text))


@pytest.mark.parametrize(
    "text",
    (
        '{"w1": 1, "w1": 1}',
        '{"a": {"w1": 1, "b": 2, "w1": 3}}',
        '{"w1": 1, "\\u0077\\u0031": 2}',
        '{"a": {"b": {"w1": 1, "\\u0077\\u0031": 2}}}',
        '{"a": [{"b": 1}, {"w1": 1, "\\u0077\\u0031": 2}]}',
        '[{"w1": 1, "\\u0077\\u0031": 2}]',
    ),
    ids=("text-1", "text-2", "text-3", "text-4", "text-5", "text-6"),
)
def test_refused_text_names_the_call_and_quotes_nothing_from_it(text: str) -> None:
    with pytest.raises(DuplicateJsonObjectNameError) as caught:
        bounded_tool_arguments(text, label="call arguments")
    assert type(caught.value) is DuplicateJsonObjectNameError
    assert str(caught.value) == "call arguments repeat a member name in one object"


def test_the_resource_bounds_still_apply() -> None:
    with pytest.raises(JsonBoundaryError):
        bounded_tool_arguments('{"a":' * 1_000 + "1" + "}" * 1_000, label="call arguments")


@pytest.mark.parametrize("name", sorted(RECOVERY_TOOL_NAMES))
def test_a_recovery_control_takes_only_well_formed_arguments(name: str) -> None:
    call = _AdmittedToolCall("call", _AdmittedToolFunction(name, '{"message": "a", "message": "b"}'))
    with pytest.raises(UnusableModelResponse, match="arguments are not valid JSON"):
        parse_recovery_tool_batch(_AdmittedToolBatch((call,), frozenset({"call"})))
