"""Detachment preserves replay values and binds tool origins for dispatch."""

import json
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_messages import (
    AssistantMessage,
    ComposerMessage,
    SystemMessage,
    ToolCallRecord,
    ToolResultMessage,
    UserMessage,
    lower_for_provider,
)
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.prompt_guard import PromptGuardContentPart
from elspeth.core.canonical import canonical_json
from elspeth.web.composer.context_budget_apply import detached_request_wire_bytes
from elspeth.web.composer.llm_response_parsing import apply_anthropic_cache_markers
from elspeth.web.composer.pipeline_planner import _assistant_tool_calls_message, _parse_response_tool_calls
from elspeth.web.composer.tool_offer import ToolOffer


@pytest.mark.parametrize("edit", ["reorder", "call-id", "content-swap", "cache-shared-row"])
def test_transport_refuses_changes_to_aliased_tool_rows(edit: str) -> None:
    source_content = '{"source": 1}'
    sink_content = '{"sink": 2}'
    source = ToolResultMessage(
        "call-1", source_content, (PromptGuardContentPart(source_content),), ToolResultOrigin("list_sources", ToolResultVariant.COMPLETED)
    )
    sink = ToolResultMessage(
        "call-2", sink_content, (PromptGuardContentPart(sink_content),), ToolResultOrigin("list_sinks", ToolResultVariant.COMPLETED)
    )
    projection = lower_for_provider([source, sink])
    wire_messages = projection.messages
    assert projection.evidence.for_transport(wire_messages) == [
        {"role": "tool", "tool_call_id": "call-1", "content": source_content},
        {"role": "tool", "tool_call_id": "call-2", "content": sink_content},
    ]

    if edit == "cache-shared-row":
        original = [source, sink]
        marked, _ = apply_anthropic_cache_markers(original, [], mark_history_tail=True)
        assert marked is not original
        assert marked[0] is source and marked[1] is not sink
        assert not sink.cache_control and marked[1].cache_control
        projection = lower_for_provider(marked)
        wire_messages = projection.evidence.for_transport(projection.messages)
        assert wire_messages is not projection.messages
        assert wire_messages[0] is projection.messages[0]
        assert wire_messages[1]["cache_control"] == {"type": "ephemeral"}
        wire_messages[0]["content"] = '{"source": 99}'
    elif edit == "reorder":
        wire_messages.reverse()
    elif edit == "call-id":
        wire_messages[0]["tool_call_id"] = "call-replacement"
    elif edit == "content-swap":
        wire_messages[0]["content"], wire_messages[1]["content"] = wire_messages[1]["content"], wire_messages[0]["content"]
    else:
        pytest.fail(f"Unknown edit {edit}")

    with pytest.raises(AuditIntegrityError, match="Tool result changed before physical dispatch"):
        projection.evidence.for_transport(wire_messages)


@pytest.mark.parametrize(
    "message", [SystemMessage("rules"), UserMessage("question"), AssistantMessage(("one", "two"))], ids=lambda message: message.role
)
def test_transport_hands_over_the_rows_it_compared(message: ComposerMessage) -> None:
    projection = lower_for_provider([message])
    (row,) = json.loads(canonical_json(projection.messages))
    marked = {**row, "cache_control": {"type": "ephemeral"}}
    (sent,) = projection.evidence.for_transport([marked])
    assert sent is marked
    assert sent == {**row, "cache_control": {"type": "ephemeral"}}

    # The added marker excuses no other change, and only the exact marker is excused.
    for change in ({"content": "changed"}, {"name": "added"}, {"cache_control": {"type": "ephemeral", "ttl": "5m"}}):
        for changed in ({**row, **change}, {**marked, **change}):
            with pytest.raises(AuditIntegrityError, match="Message changed before physical dispatch"):
                projection.evidence.for_transport([changed])


@pytest.mark.parametrize("wrap", [MappingProxyType, OrderedDict], ids=["read-only", "dict-subclass"])
@pytest.mark.parametrize(
    ("message", "refusal"),
    [
        (SystemMessage("rules"), "Expected an exact wire message before physical dispatch"),
        (UserMessage("question"), "Expected an exact wire message before physical dispatch"),
        (AssistantMessage("answer"), "Expected an exact wire message before physical dispatch"),
        (
            ToolResultMessage(
                "call-1", "{}", (PromptGuardContentPart("{}"),), ToolResultOrigin("list_sources", ToolResultVariant.COMPLETED)
            ),
            "Tool result changed before physical dispatch",
        ),
    ],
    ids=["system", "user", "assistant", "tool"],
)
def test_transport_refuses_an_equal_row_that_is_not_exactly_a_dict(
    message: ComposerMessage, refusal: str, wrap: Callable[[dict[str, object]], Mapping[str, object]]
) -> None:
    """The parameter admits any mapping to the type checker; only an exact ``dict`` goes to the provider."""
    projection = lower_for_provider([message])
    (row,) = projection.messages
    assert projection.evidence.for_transport([row]) == [row]
    assert wrap(row) == row
    with pytest.raises(AuditIntegrityError, match=refusal):
        projection.evidence.for_transport([wrap(row)])


@pytest.mark.parametrize("bound", ["text", ("role", "user"), None, 7, frozenset({"role"})], ids=["text", "tuple", "null", "number", "set"])
def test_evidence_refuses_a_bound_row_that_is_no_message(bound: Any) -> None:
    evidence = lower_for_provider([UserMessage("first"), UserMessage("second")]).evidence
    assert replace(evidence, _bound_messages=evidence._bound_messages) == evidence
    with pytest.raises(AuditIntegrityError, match="requires a message object for every bound row"):
        replace(evidence, _bound_messages=(evidence._bound_messages[0], bound))


def test_planner_replay_content_is_preserved_until_canonical_serialization() -> None:
    content = ("Consider the available inputs.", "Inspect their schemas.")
    response = {
        "choices": [
            {
                "message": {
                    "content": content,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "list_sources", "arguments": '{"_elspeth_no_arguments": true}'},
                        }
                    ],
                }
            }
        ]
    }
    message, calls = _parse_response_tool_calls(
        response,
        max_tool_calls=1,
        dialect=ToolContractDialect.OPENAI_STRICT,
        offer=ToolOffer(("list_sources",)),
    )
    (call,) = calls
    assert call.wire_error is None
    replay = _assistant_tool_calls_message(message, calls)
    assert replay.tool_calls == (ToolCallRecord("call-1", "list_sources", '{"_elspeth_no_arguments": true}'),)
    projection = lower_for_provider([replay])
    (detached,) = projection.messages
    assert type(detached["content"]) is tuple
    assert detached["content"] == content
    assert detached["tool_calls"] == response["choices"][0]["message"]["tool_calls"]

    serialized = canonical_json({"messages": projection.messages, "tools": []})
    assert json.loads(serialized)["messages"][0]["content"] == list(content)
    assert detached_request_wire_bytes(projection.messages, []) == len(serialized.encode("utf-8"))
