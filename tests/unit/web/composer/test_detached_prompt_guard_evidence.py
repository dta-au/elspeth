"""Detachment preserves replay values and binds tool origins for dispatch."""

import json

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.prompt_guard import PromptGuardContentPart, detach_prompt_guard_evidence
from elspeth.core.canonical import canonical_json
from elspeth.web.composer.context_budget_apply import detached_request_wire_bytes
from elspeth.web.composer.llm_response_parsing import apply_anthropic_cache_markers
from elspeth.web.composer.pipeline_planner import _assistant_tool_calls_message, _parse_response_tool_calls
from elspeth.web.composer.tool_result_message import build_tool_result_message


@pytest.mark.parametrize("edit", ["reorder", "call-id", "content-swap", "cache-shared-row"])
def test_transport_refuses_changes_to_aliased_tool_rows(edit: str) -> None:
    source_content = '{"source": 1}'
    sink_content = '{"sink": 2}'
    source = build_tool_result_message(
        "call-1", source_content, (PromptGuardContentPart(source_content),), ToolResultOrigin("list_sources", ToolResultVariant.COMPLETED)
    )
    sink = build_tool_result_message(
        "call-2", sink_content, (PromptGuardContentPart(sink_content),), ToolResultOrigin("list_sinks", ToolResultVariant.COMPLETED)
    )
    evidence = detach_prompt_guard_evidence([source, sink])
    wire_messages = evidence.messages

    if edit == "cache-shared-row":
        wire_messages, _ = apply_anthropic_cache_markers(wire_messages, [], mark_history_tail=True)
        assert wire_messages is not evidence.messages
        assert wire_messages[0] is evidence.messages[0]
        assert wire_messages[1] is not evidence.messages[1]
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
        evidence.for_transport(wire_messages)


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
        sent_tool_names=frozenset({"list_sources"}),
    )
    (call,) = calls
    assert call.wire_error is None
    replay = _assistant_tool_calls_message(message, calls)
    evidence = detach_prompt_guard_evidence([replay])
    (detached,) = evidence.messages
    assert type(detached["content"]) is tuple
    assert detached["content"] == content
    assert detached["tool_calls"] == replay["tool_calls"]

    serialized = canonical_json({"messages": evidence.messages, "tools": []})
    assert json.loads(serialized)["messages"][0]["content"] == list(content)
    assert detached_request_wire_bytes(evidence.messages, []) == len(serialized.encode("utf-8"))
