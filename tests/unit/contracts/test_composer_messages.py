"""Composer ownership, exact guard coverage and the physical request projection."""

import json
from dataclasses import FrozenInstanceError, fields, replace
from typing import Any

import pytest

from elspeth.contracts.composer_messages import (
    OMITTED,
    AssistantMessage,
    AssistantTextBlocks,
    ProviderThinking,
    SystemMessage,
    TextBlock,
    ToolCallRecord,
    ToolResultMessage,
    UserMessage,
    is_assistant_replay_content,
    lower_for_provider,
)
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.prompt_guard import (
    PromptGuardContentPart,
    PromptGuardThinkingParts,
    PromptGuardToolArgumentParts,
    PromptGuardTrust,
)


def _thinking_parts(blocks: list[dict[str, str]]) -> PromptGuardThinkingParts:
    text = json.dumps(blocks, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return PromptGuardThinkingParts((PromptGuardContentPart(text),))


def test_native_replay_and_bindings_survive_detached_wire_mutation() -> None:
    blocks = [
        {"signature": " opaque\n", "type": "thinking", "thinking": "☃"},
        {"type": "redacted_thinking", "data": "A+/="},
    ]
    inspection = _thinking_parts(blocks)
    thinking = ProviderThinking.from_blocks(blocks, inspection)
    blocks[0]["signature"] = "modified"
    raw = '{ "z": 2, "a": 1 }'
    calls = (ToolCallRecord("first", "list_sources", '{"_elspeth_no_arguments":true}'), ToolCallRecord("second", "inspect", raw))
    arguments = (PromptGuardToolArgumentParts(1, (PromptGuardContentPart(raw),)),)
    assistant = AssistantMessage(None, calls, arguments, thinking)
    origin = ToolResultOrigin("inspect", ToolResultVariant.COMPLETED)
    parts = (PromptGuardContentPart("answer", inspection_text="decoded"),)
    result = ToolResultMessage("second", "answer", parts, origin)
    records = (SystemMessage("recovery"), UserMessage("input", user_authored=True, user_message_id="user-1"), assistant, result)
    projection = lower_for_provider(records)
    evidence = projection.evidence
    assert projection.messages[:2] == [{"role": "system", "content": "recovery"}, {"role": "user", "content": "input"}]
    assert evidence.trusted_message_indexes == frozenset()
    assert evidence.credential_scan_message_indexes == frozenset({1, 2, 3})
    assert evidence.content_parts == (None, None, None, parts)
    assert evidence.tool_argument_parts == (None, None, arguments, None)
    assert evidence.thinking_parts == (None, None, inspection, None)
    assert tuple(projection.messages[2]) == ("role", "content", "tool_calls", "thinking_blocks")
    assert tuple(projection.messages[3]) == ("role", "tool_call_id", "content")
    native = projection.messages[2]["thinking_blocks"]
    assert isinstance(native, list)
    assert list(native[0].items()) == [("signature", " opaque\n"), ("type", "thinking"), ("thinking", "☃")]
    wire_calls = projection.messages[2]["tool_calls"]
    assert isinstance(wire_calls, list)
    assert tuple(wire_calls[1]) == ("id", "type", "function")
    assert wire_calls[1]["function"] == {"name": "inspect", "arguments": raw}
    assert wire_calls[0]["function"]["arguments"] == calls[0].arguments
    native.clear()
    wire_calls.clear()
    projection.messages[3]["content"] = "different"
    fresh = lower_for_provider(records)
    assert fresh.messages[2]["thinking_blocks"] == thinking.wire_blocks()
    assert fresh.messages[2]["tool_calls"]
    assert fresh.messages[3]["content"] == "answer"
    with pytest.raises(AuditIntegrityError):
        fresh.evidence.for_transport(list(reversed(fresh.messages)))
    with pytest.raises(AuditIntegrityError):
        fresh.evidence.for_transport(projection.messages)


def test_mutable_wire_is_separate_from_frozen_guard_authority() -> None:
    records = [SystemMessage((TextBlock("instruction", cache_control=True),), trust=PromptGuardTrust.INSTRUCTION)]
    projection = lower_for_provider(records)
    evidence = projection.evidence
    assert "messages" not in {item.name for item in fields(evidence)}
    bound = evidence._bound_messages
    assert isinstance(bound, tuple)
    blocks = bound[0]["content"]
    assert isinstance(blocks, tuple)
    with pytest.raises(FrozenInstanceError):
        evidence._bound_messages = ()
    with pytest.raises(TypeError):
        bound[0]["role"] = "user"
    with pytest.raises(TypeError):
        blocks[0]["cache_control"]["type"] = "changed"
    wire = projection.messages[0]["content"]
    assert isinstance(wire, list)
    wire[0]["text"] = "changed"
    assert blocks[0]["text"] == "instruction"
    with pytest.raises(AuditIntegrityError):
        evidence.for_transport(projection.messages)
    fresh = lower_for_provider(records)
    assert evidence.for_transport(fresh.messages) == fresh.messages


def test_assistant_receipt_agrees_with_replay_except_omitted_content() -> None:
    for content in (None, "", "prose", (), ("first", "second")):
        assert is_assistant_replay_content(content)
        assert AssistantMessage(content).content == content
    assert not is_assistant_replay_content(OMITTED)
    assert AssistantMessage().content is OMITTED
    invalid: Any
    for invalid in (["first"], ("first", None), {"text": "first"}):
        assert not is_assistant_replay_content(invalid)
        with pytest.raises(AuditIntegrityError):
            AssistantMessage(invalid)


@pytest.mark.parametrize("as_tuple", [False, True])
def test_assistant_blocks_keep_native_order_and_detach_nested_fields(as_tuple: bool) -> None:
    cache = {"ttl": "1h", "type": "ephemeral"}
    blocks = [
        {"text": "first ☃", "type": "text"},
        {"type": "text", "cache_control": None, "text": ""},
        {"cache_control": {"type": "ephemeral"}, "text": "second", "type": "text"},
        {"type": "text", "text": "third", "cache_control": {"type": "ephemeral", "ttl": "5m"}},
        {"cache_control": cache, "type": "text", "text": "last\n"},
    ]
    expected = json.dumps(blocks)
    content = AssistantTextBlocks.from_blocks(tuple(blocks) if as_tuple else blocks)
    message = AssistantMessage(content, tool_calls=(ToolCallRecord("id", "list_sources", "{}"),))
    cache.clear()
    blocks[0].clear()
    assert "first" not in repr(content)
    projection = lower_for_provider([message])
    evidence = projection.evidence
    assert evidence.content_parts == (None,) and not evidence.trusted_message_indexes
    wire = evidence.for_transport(projection.messages)[0]["content"]
    assert isinstance(wire, list)
    assert json.dumps(wire) == expected
    wire[-1]["cache_control"].clear()
    assert json.dumps(lower_for_provider([message]).messages[0]["content"]) == expected
    with pytest.raises(AuditIntegrityError):
        replace(message, content_parts=(PromptGuardContentPart("first ☃"),))


def test_only_owned_frozen_text_blocks_enter_assistant_messages() -> None:
    raw: Any = {"type": "text", "text": "ordinary text"}
    with pytest.raises(AuditIntegrityError):
        AssistantTextBlocks((raw,))
    with pytest.raises(AuditIntegrityError):
        AssistantMessage((raw,))
    content = AssistantTextBlocks.from_blocks([raw])
    with pytest.raises(FrozenInstanceError):
        content.blocks[0].text = "changed"
    with pytest.raises(FrozenInstanceError):
        content.blocks = ()


def test_empty_assistant_blocks_are_an_explicit_array() -> None:
    values = [AssistantTextBlocks.from_blocks([]), (), None, OMITTED]
    assert lower_for_provider([AssistantMessage(value) for value in values]).messages == [
        {"role": "assistant", "content": []},
        {"role": "assistant", "content": ()},
        {"role": "assistant", "content": None},
        {"role": "assistant"},
    ]


@pytest.mark.parametrize(
    "value",
    [
        None,
        "text",
        {},
        ["text"],
        [{"text": "x"}],
        [{"type": "text"}],
        [{"type": "image", "text": "x"}],
        [{"type": "text", "text": 1}],
        [{"type": "text", "text": "ok"}, {"type": "text", "text": "x", "other": "extra"}],
        *[
            [{"type": "text", "text": "x", "cache_control": cache}]
            for cache in (
                False,
                {},
                [],
                {"type": "other"},
                {"type": "ephemeral", "extra": "y"},
                {"type": "ephemeral", "ttl": None},
                {"type": "ephemeral", "ttl": "1m"},
            )
        ],
    ],
)
def test_invalid_provider_blocks_are_rejected(value: object) -> None:
    with pytest.raises(ValueError):
        AssistantTextBlocks.from_blocks(value)


def test_cached_advisor_and_sparse_replay_fields() -> None:
    blocks = (TextBlock("skill", cache_control=True), TextBlock("trigger"))
    parts = (PromptGuardContentPart("quoted"),)
    stub = ToolResultMessage("id", "stub", None, ToolResultOrigin("read", ToolResultVariant.SUBSTITUTION))
    projection = lower_for_provider(
        [
            SystemMessage(blocks, trust=PromptGuardTrust.INSTRUCTION),
            UserMessage("catalog", trust=PromptGuardTrust.REFERENCE),
            AssistantMessage(tool_calls=(ToolCallRecord("id", "read", "{}"),)),
            stub,
            AssistantMessage(None, tool_calls=()),
            AssistantMessage(("tuple", "content")),
            AssistantMessage("quoted", content_parts=parts),
        ]
    )
    assert projection.evidence.trusted_message_indexes == {0, 1}
    assert projection.messages[0]["content"] == [
        {"type": "text", "text": "skill", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "trigger"},
    ]
    assert "content" not in projection.messages[2]
    assert projection.evidence.content_parts[3] is None
    assert projection.messages[4] == {"role": "assistant", "content": None, "tool_calls": []}
    assert projection.messages[5] == {"role": "assistant", "content": ("tuple", "content")}
    assert projection.evidence.content_parts[6] == parts


def test_replacement_checks_coverage_before_publication() -> None:
    parts = (PromptGuardContentPart("text"),)
    user = UserMessage("text", content_parts=parts)
    with pytest.raises(AuditIntegrityError):
        replace(user, trust=PromptGuardTrust.REFERENCE)
    with pytest.raises(AuditIntegrityError):
        replace(user, content="other")
    with pytest.raises(FrozenInstanceError):
        user.content = "other"
    call = ToolCallRecord("id", "f", "text")
    entry = PromptGuardToolArgumentParts(0, parts)
    assistant = AssistantMessage(None, (call,), (entry,))
    with pytest.raises(AuditIntegrityError):
        replace(assistant, tool_calls=(replace(call, arguments="changed"),))
    with pytest.raises(AuditIntegrityError):
        replace(assistant, tool_argument_parts=(entry, entry))
    with pytest.raises(AuditIntegrityError):
        replace(assistant, tool_argument_parts=(replace(entry, tool_call_index=1),))
    with pytest.raises(AuditIntegrityError):
        replace(assistant, tool_calls=(call, call))
    with pytest.raises(AuditIntegrityError):
        ToolResultMessage("id", "other", parts, ToolResultOrigin("f", ToolResultVariant.COMPLETED))


def test_unowned_inputs_do_not_acquire_authority() -> None:
    foreign: Any = {"role": "user", "content": "text"}
    with pytest.raises(AuditIntegrityError):
        lower_for_provider([foreign])
    with pytest.raises(AuditIntegrityError):
        SystemMessage("text", trust=foreign)
    with pytest.raises(AuditIntegrityError):
        UserMessage("text", user_authored=foreign)
    with pytest.raises(AuditIntegrityError):
        UserMessage("text", user_message_id="id")
    with pytest.raises(AuditIntegrityError):
        AssistantMessage(None, tool_calls=(foreign,))
    with pytest.raises(AuditIntegrityError):
        ToolResultMessage("id", "text", (PromptGuardContentPart("text"),), foreign)
    with pytest.raises(AuditIntegrityError):
        UserMessage("human", user_authored=True, trust=PromptGuardTrust.REFERENCE)
    with pytest.raises(AuditIntegrityError):
        UserMessage("human", user_authored=True, content_parts=(PromptGuardContentPart("human", PromptGuardTrust.REFERENCE),))


def test_malformed_fields_fail_when_constructed() -> None:
    foreign: Any = 1
    for message in (SystemMessage("system"), UserMessage("user"), AssistantMessage("reply")):
        with pytest.raises(AuditIntegrityError):
            replace(message, cache_control=foreign)
    with pytest.raises(AuditIntegrityError):
        ProviderThinking.from_blocks([foreign], _thinking_parts([]))
    with pytest.raises(AuditIntegrityError):
        AssistantMessage(None, thinking=foreign)
    with pytest.raises(AuditIntegrityError):
        ToolResultMessage("call", "text", None, ToolResultOrigin("f", ToolResultVariant.COMPLETED))
    with pytest.raises(AuditIntegrityError):
        ToolCallRecord("id", "f", foreign)


def test_native_thinking_checks_shape_and_exact_coverage() -> None:
    blocks = [{"type": "thinking", "thinking": "x", "signature": "sig"}]
    wrong = _thinking_parts(blocks)
    blocks[0]["thinking"] = "changed"
    with pytest.raises(AuditIntegrityError):
        ProviderThinking.from_blocks(blocks, wrong)
    for invalid in [dict(blocks[0], extra="field"), dict(blocks[0], signature=""), {"type": "unknown"}]:
        with pytest.raises(AuditIntegrityError):
            ProviderThinking.from_blocks([invalid], _thinking_parts([invalid]))


@pytest.mark.parametrize("changed", ["call", "origin", "content", "partition", "substitution"])
def test_attributed_tool_copy_cannot_relabel_a_result_before_lowering(changed: str) -> None:
    origin = ToolResultOrigin("list_sources", ToolResultVariant.COMPLETED)
    result = ToolResultMessage("call", "source", (PromptGuardContentPart("source"),), origin)
    cached = replace(result, cache_control=True)
    projection = lower_for_provider([cached])
    assert projection.evidence.for_transport(projection.messages)[0]["content"] == "source"
    with pytest.raises(AuditIntegrityError, match="Tool result changed"):
        if changed == "substitution":
            stub = ToolResultMessage("call", "stub", None, ToolResultOrigin("list_sources", ToolResultVariant.SUBSTITUTION))
            replace(stub, content="sink")
        elif changed == "call":
            replace(result, tool_call_id="other")
        elif changed == "origin":
            replace(result, origin=ToolResultOrigin("list_sinks", ToolResultVariant.COMPLETED))
        elif changed == "partition":
            replace(result, content_parts=(PromptGuardContentPart("source", inspection_text="different"),))
        else:
            replace(result, content="sink", content_parts=(PromptGuardContentPart("sink"),))


def test_transport_preserves_wire_fields_without_provenance() -> None:
    origin = ToolResultOrigin("read", ToolResultVariant.COMPLETED)
    reply = ToolResultMessage("call", "ok", (PromptGuardContentPart("ok"),), origin)
    projection = lower_for_provider([reply])
    evidence = projection.evidence
    assert evidence.for_transport(projection.messages) == [{"role": "tool", "tool_call_id": "call", "content": "ok"}]
    with pytest.raises(AuditIntegrityError):
        evidence.for_transport([{**projection.messages[0], "tool_call_id": "another"}])
    with pytest.raises(AuditIntegrityError):
        evidence.for_transport([])


def test_cache_breakpoint_follows_any_history_tail() -> None:
    stub = ToolResultMessage("id", "stub", None, ToolResultOrigin("read", ToolResultVariant.SUBSTITUTION))
    for message in (SystemMessage("instruction"), UserMessage("catalog"), AssistantMessage("answer"), stub):
        original = lower_for_provider([message]).messages[0]
        marked = lower_for_provider([replace(message, cache_control=True)]).messages[0]
        assert marked == {**original, "cache_control": {"type": "ephemeral"}}
        assert tuple(marked) == (*original, "cache_control")
        assert "cache_control" not in original
