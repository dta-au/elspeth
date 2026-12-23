"""Argument edits retain receipt evidence and update the active batch only."""

import json
from dataclasses import replace

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_messages import AssistantMessage, ComposerMessage, ToolCallRecord, ToolResultMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptOwner
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.prompt_guard_rendering import json_content_parts
from elspeth.web.composer.tool_batch import _BatchAssistant, _replace_llm_tool_call_arguments


def _assistant() -> AssistantMessage:
    return AssistantMessage(
        content="Editing",
        tool_calls=(ToolCallRecord("first", "set_metadata", "{}"), ToolCallRecord("second", "set_metadata", '{"patch":{}}')),
    )


def test_visible_receipt_requires_content_even_when_provider_text_is_unavailable() -> None:
    owner = AdvisorTranscriptOwner(request="Edit the draft")
    with pytest.raises(AuditIntegrityError, match="content"):
        owner.record_provider_reply(provider_call_id="physical", message={"role": "assistant"})
    owner.record_provider_reply(provider_call_id="physical", message={"role": "assistant", "content": None})
    (event,) = json.loads(owner.snapshot().provider_json)["events"]
    assert event["content"] is None and event["tool_calls"] == []


def test_restore_received_arguments_updates_immediate_storage() -> None:
    owner = AdvisorTranscriptOwner(request="Edit the draft")
    assistant = _assistant()
    assert assistant.tool_calls
    owner.record_provider_reply(
        provider_call_id="physical",
        message={
            "role": "assistant",
            "content": assistant.content,
            "tool_calls": [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}} for c in assistant.tool_calls
            ],
        },
    )
    messages: list[ComposerMessage] = [assistant]
    owner.observe_messages(messages)
    active = _BatchAssistant(0, assistant, owner)
    active = active.edit_call(messages, call_index=0, tool_call_id="first", tool_name="set_metadata")
    original = owner.snapshot()
    assert active.message.tool_argument_parts
    first_part = active.message.tool_argument_parts[0]
    saved = []
    for arguments, expected in [({"patch": {"name": "edited"}}, '{"patch":{"name":"edited"}}'), ({"patch": {}}, '{"patch":{}}')]:
        active = _replace_llm_tool_call_arguments(
            messages,
            active=active,
            call_index=1,
            tool_name="set_metadata",
            tool_call_id="second",
            arguments=CustodySafeArguments.of_call("set_metadata", arguments),
            dialect=ToolContractDialect.NONE,
        )
        assert owner.current_tool_strings("second", "set_metadata") == ('{"patch":{}}', expected, None, None)
        assert messages[0] is active.message
        assert active.message.tool_calls and active.message.tool_calls[0] is assistant.tool_calls[0]
        assert active.message.tool_calls[1].arguments == expected
        assert [p.tool_call_index for p in active.message.tool_argument_parts or ()] == [0, 1]
        assert active.message.tool_argument_parts and active.message.tool_argument_parts[0] is first_part
        saved.append(owner.snapshot())
    owner.observe_messages(messages)
    assert original.provider_json == owner.snapshot().provider_json == saved[1].provider_json
    (event,) = json.loads(saved[0].provider_json)["events"]
    assert event["event_id"] == "provider:physical"
    edited = event["tool_calls"][1]
    assert edited["argument_provenance"] == "provider_received_then_backend_finalized"
    assert edited["effective_arguments"] == '{"patch":{"name":"edited"}}'
    assert assistant.tool_calls[1].arguments == '{"patch":{}}'
    content = '{"success": true}'
    messages.append(
        ToolResultMessage("second", content, json_content_parts(content), ToolResultOrigin("set_metadata", ToolResultVariant.COMPLETED))
    )
    owner.observe_messages(messages)
    assert owner.current_tool_strings("second", "set_metadata") == ('{"patch":{}}', '{"patch":{}}', content, ToolResultVariant.COMPLETED)


def test_transcript_rejects_edit_with_changed_sibling_or_content() -> None:
    owner = AdvisorTranscriptOwner(request="Edit the draft")
    assistant = _assistant()
    assert assistant.tool_calls
    first, second = assistant.tool_calls
    owner.observe_messages([assistant])
    original = owner.snapshot()
    inspected = (
        _BatchAssistant(0, assistant, None).edit_call([assistant], call_index=1, tool_call_id=second.id, tool_name=second.name).message
    )
    for invalid in (
        replace(assistant),
        replace(inspected, content="Changed"),
        replace(inspected, cache_control=True),
        replace(inspected, tool_calls=(replace(first, arguments='{"other":true}'), second)),
        replace(inspected, tool_calls=(first, replace(second, name="set_source"))),
    ):
        with pytest.raises(AuditIntegrityError):
            owner.replace_observed_assistant(assistant, invalid, call_index=1)
        assert owner.snapshot().provider_json == original.provider_json


@pytest.mark.parametrize("fault", ["unobserved", "position", "identity", "index", "name", "id", "duplicate"])
def test_bad_target_preserves_both_owners(fault: str) -> None:
    owner = AdvisorTranscriptOwner(request="Edit the draft")
    assistant = _assistant()
    messages: list[ComposerMessage] = [assistant]
    if fault != "unobserved":
        owner.observe_messages(messages)
    if fault == "identity":
        messages[0] = replace(assistant)
    if fault == "duplicate":
        messages.append(assistant)
    before = messages.copy()
    original = owner.snapshot()
    active = _BatchAssistant(1 if fault == "position" else 0, assistant, owner)
    with pytest.raises(AuditIntegrityError):
        active.edit_call(
            messages,
            call_index=0 if fault == "index" else 1,
            tool_call_id="first" if fault == "id" else "second",
            tool_name="wrong" if fault == "name" else "set_metadata",
            encoded="{}",
        )
    assert all(left is right for left, right in zip(before, messages, strict=True))
    assert owner.snapshot().provider_json == original.provider_json


def test_edit_without_evidence_does_not_search_by_reused_id() -> None:
    assistant = _assistant()
    other = _assistant()
    messages: list[ComposerMessage] = [assistant, other]
    updated = _BatchAssistant(0, assistant, None).edit_call(
        messages, call_index=1, tool_call_id="second", tool_name="set_metadata", encoded="{}"
    )
    assert messages[0] is updated.message and messages[1] is other
    assert updated.message.tool_calls and updated.message.tool_calls[1].arguments == "{}"
