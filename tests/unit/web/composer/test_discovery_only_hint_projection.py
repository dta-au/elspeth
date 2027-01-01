"""Offer projection uses server-attributed cards and post-call envelopes."""

from __future__ import annotations

import asyncio
import json
import sys
from collections import UserDict
from collections.abc import Callable
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import pytest
import pytest_asyncio
from pydantic import JsonValue

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_messages import (
    AssistantMessage,
    ComposerMessage,
    ToolCallRecord,
    ToolResultMessage,
    UserMessage,
    lower_for_provider,
)
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.contracts.plugin_capabilities import WebConfigAuthority
from elspeth.contracts.prompt_guard import PromptGuardTrust
from elspeth.web.catalog.schemas import PluginKind, PluginSchemaInfo
from elspeth.web.composer import hint_projection, planner_authoring_aids
from elspeth.web.composer._compose_loop_carriers import _CallModelOutcome
from elspeth.web.composer.advisor_abandonment import build_abandonment_review
from elspeth.web.composer.advisor_context import AdvisorContextRequest, build_advisor_user_message
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptOwner, AdvisorVisibleTranscript
from elspeth.web.composer.anti_anchor import AntiAnchorTracker
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.context_budget_apply import stubbed_tool_message
from elspeth.web.composer.hint_projection import (
    CorruptDiscoveryResultError,
    project_advisor_transcript,
    project_hatch_transcript,
    project_request_messages,
    project_wire_result,
)
from elspeth.web.composer.planner_authoring_aids import PlannerPluginContract, read_planner_plugin_contract_wire
from elspeth.web.composer.prompt_guard_rendering import json_content_parts
from elspeth.web.composer.provider_gateway import _admit_composer_llm_completion
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tool_offer import ToolOffer
from elspeth.web.composer.tools._generation_schema_response import (
    PLUGIN_SCHEMA_RESPONSE_CONTRACT,
    SchemaSecretRequirement,
    read_plugin_schema_wire,
)
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.unit.web.composer._helpers import _empty_state, _make_llm_response, _make_settings, with_loop_offer


def _origin(name: str, variant: ToolResultVariant = ToolResultVariant.COMPLETED) -> ToolResultOrigin:
    return ToolResultOrigin(name, variant)


def _completed(*, success: bool, data: object | None = None) -> dict[str, object]:
    validation = {
        "is_valid": success,
        "errors": [],
        "warnings": [],
        "suggestions": [],
        "semantic_contracts": [],
        "graph_repair_suggestions": [],
    }
    result: dict[str, object] = {"success": success, "validation": validation, "affected_nodes": [], "version": 2}
    if data is not None:
        result["data"] = data
    return result


def _stored_csv_schema() -> Any:
    schema = create_catalog_service().get_schema("source", "csv")
    return PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(schema).to_wire()


def _message(name: str, result: object, variant: ToolResultVariant = ToolResultVariant.COMPLETED) -> ToolResultMessage:
    content = json.dumps(result)
    return ToolResultMessage("call_1", content, json_content_parts(content), _origin(name, variant))


def _transcript(name: str, result: object, variant: ToolResultVariant = ToolResultVariant.COMPLETED) -> AdvisorVisibleTranscript:
    event = {
        "event_id": "current:1",
        "source": "current_request",
        "authorship": "tool",
        "role": "tool",
        "tool_name": name,
        "result_variant": variant.value,
        "content": json.dumps(result),
    }
    return AdvisorVisibleTranscript(
        request="request", binding="binding", provider_json=json.dumps({"events": [event]}), semantic_binding="semantic"
    )


@pytest.mark.parametrize("tool", ["set_source", "diff_pipeline"])
def test_post_call_hints_follow_each_offer_without_changing_nested_data(tool: str) -> None:
    nested = {"post_call_hints": ["user data"]}
    result = _completed(success=True, data=nested)
    result["post_call_hints"] = [
        {"text": "Always", "requires_tools": []},
        {"text": "Both", "requires_tools": ["inspect_source", "preview_pipeline"]},
    ]
    message = _message(tool, result)
    transcript = _transcript(tool, result)
    partial = frozenset({"inspect_source"})
    full = partial | {"preview_pipeline"}
    [delivered] = project_request_messages([message], partial)
    assert json.loads(delivered.content) == {**result, "post_call_hints": ["Always"]}
    for projected, expected in (
        (project_advisor_transcript(transcript), ["Always"]),
        (project_hatch_transcript(transcript, full), ["Always", "Both"]),
    ):
        [event] = json.loads(projected.provider_json)["events"]
        assert json.loads(event["content"]) == {**result, "post_call_hints": expected}
    assert message == _message(tool, result)
    assert transcript == _transcript(tool, result)


@pytest.mark.parametrize("card_type", ["schema", "planner", "assistance"])
@pytest.mark.parametrize("surface", ["provider", "listing"])
def test_unknown_tool_requirement_is_invalid_even_when_hint_would_be_hidden(card_type: str, surface: str) -> None:
    tool = "get_plugin_schema"
    variant = ToolResultVariant.COMPLETED
    if card_type == "schema":
        card = _stored_csv_schema()
    elif card_type == "planner":
        variant = ToolResultVariant.PLANNER_SCHEMA
        card = PlannerPluginContract("source/csv", "schema", {}, {"fields": []}, ()).to_dict()
    else:
        tool = "get_plugin_assistance"
        card = {
            "plugin_type": "source",
            "plugin_name": "csv",
            "issue_code": "columns",
            "summary": "Check column names.",
            "suggested_fixes": [],
            "examples": [],
        }

    def render(required: str) -> list[str]:
        card["composer_hints"] = [{"text": "Inspect the columns.", "requires_tools": [required]}]
        result = _completed(success=True, data=card)
        if surface == "provider":
            message = _message(tool, result, variant)
            projected = project_request_messages([message], frozenset())[0]
            content = projected.content
            assert type(content) is str
        else:
            content = hint_projection._project_listed_content(json.dumps(result), tool, variant)
        return json.loads(content)["data"]["composer_hints"]

    assert render("inspect_source") == ([] if surface == "provider" else ["Inspect the columns."])
    with pytest.raises(CorruptDiscoveryResultError) as caught:
        render("unknown_tool")
    assert "unknown_tool" not in str(caught.value)


@pytest.mark.parametrize("position", ["top", "nested", "content_string"])
def test_non_discovery_results_keep_card_shaped_values_on_each_carrier(position: str) -> None:
    card = {"plugin_type": "source", "name": "csv", "composer_hints": [{"text": "Keep", "requires_tools": ["missing"]}]}
    value = card if position == "top" else {"nested": card} if position == "nested" else {"content": json.dumps(card)}
    original = {"success": True, "data": value}
    message = _message("get_blob_content", original)
    assert project_request_messages([message], frozenset()) == [message]
    assert project_wire_result(original, frozenset(), "get_blob_content", ToolResultVariant.COMPLETED) == original
    transcript = _transcript("get_blob_content", original)
    assert project_hatch_transcript(transcript, frozenset()).provider_json == transcript.provider_json


def test_raw_user_mapping_is_not_an_owned_message() -> None:
    with pytest.raises(CorruptDiscoveryResultError, match="owned Composer message"):
        project_request_messages([cast(Any, {"role": "user", "content": "request"})], frozenset())


def test_unattributed_rows_fail_closed_without_reclassifying_user_content() -> None:
    card = {"success": True, "data": {"plugin_type": "source", "name": "csv", "composer_hints": ["old text"]}}
    row = {"role": "tool", "tool_call_id": "call_1", "content": json.dumps(card)}
    user = UserMessage(json.dumps(card))
    assert project_request_messages([user], frozenset()) == [user]
    with pytest.raises(CorruptDiscoveryResultError, match="owned Composer message"):
        project_request_messages([row, user], frozenset())


def test_abandonment_review_refuses_tool_mapping_without_an_origin() -> None:
    row = UserDict({"role": "tool", "tool_call_id": "call_1", "content": json.dumps({"retained": "inventory"})})
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    with pytest.raises(AuditIntegrityError, match="owned Composer message"):
        build_abandonment_review(
            request="Review the visible inventory.",
            state=state,
            plugin_snapshot=snapshot,
            messages=[row],
            request_identity="review",
            request_scope=(None, None, "review"),
            registration_revision=1,
        )
    with pytest.raises(CorruptDiscoveryResultError, match="owned Composer message"):
        project_request_messages([row], frozenset())


@pytest.fixture
def abandonment_review():
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    state = _empty_state()

    def review(messages):
        return build_abandonment_review(
            request="Review the visible evidence.",
            state=state,
            plugin_snapshot=snapshot,
            messages=messages,
            request_identity="review",
            request_scope=(None, None, "review"),
            registration_revision=1,
        )

    return review


def test_abandonment_projected_transcript_content_requires_exact_text(abandonment_review, monkeypatch):

    schema = _stored_csv_schema()
    schema_content = json.dumps(_completed(success=True, data=schema))
    messages = [
        ToolResultMessage("schema", schema_content, json_content_parts(schema_content), _origin("get_plugin_schema")),
        ToolResultMessage("state", "{}", json_content_parts("{}"), _origin("get_pipeline_state")),
        AssistantMessage("These are the visible fields."),
    ]
    projected = lower_for_provider(project_request_messages(messages, frozenset())).messages
    contents = [row["content"] for row in projected]
    assert all(type(content) is str for content in contents)
    assert contents[0] != schema_content
    assert contents[1:] == ["{}", "These are the visible fields."]
    review = abandonment_review(messages)
    assert review.delivery_records is not None
    assert [record.content for record in review.delivery_records[-3:]] == contents
    assert review.records[-3].content == schema_content
    gated = next(hint["text"] for hint in schema["composer_hints"] if hint["requires_tools"] == ["inspect_source"])
    visible = json.loads(review.delivery_records[-3].content)["data"]["composer_hints"]
    assert visible == [hint["text"] for hint in schema["composer_hints"] if not hint["requires_tools"]]
    assert gated not in visible
    with_inspect = project_request_messages(messages, frozenset({"inspect_source"}))
    assert gated in json.loads(with_inspect[0].content)["data"]["composer_hints"]

    def with_malformed_projection(rows, offered):
        delivered = project_request_messages(rows, offered)
        # Only the delivery copy changes. The original stays eligible for review.
        delivered[-1] = AssistantMessage(("These are the visible fields.",))
        return delivered

    monkeypatch.setattr(hint_projection, "project_request_messages", with_malformed_projection)
    with pytest.raises(AuditIntegrityError, match="Advisor delivery transcript lacks its projected text"):
        abandonment_review(messages)


@pytest_asyncio.fixture
async def tool_call_replays(tmp_path: Path) -> list[AssistantMessage]:
    from elspeth.web.composer.pipeline_planner import _assistant_tool_calls_message, _parse_response_tool_calls
    from tests.unit.web.composer.test_pipeline_planner import _response

    catalog = create_catalog_service()
    service = ComposerServiceImpl.for_trained_operator(catalog=catalog, settings=_make_settings(data_dir=tmp_path))
    snapshot, policy_catalog = service._policy_context.build(None)
    state = _empty_state()
    thinking = [{"type": "thinking", "thinking": "Consider the available sources.", "signature": "opaque"}]
    replays = []
    for blocks in (None, thinking):
        response = _make_llm_response(tool_calls=[{"id": "composer-state", "name": "get_pipeline_state", "arguments": {}}])
        response.choices[0].message.__dict__["thinking_blocks"] = blocks
        messages: list[ComposerMessage] = []
        await service._dispatch_tool_batch(
            call_model=_CallModelOutcome(with_loop_offer(_admit_composer_llm_completion(response))),
            state=state,
            last_validation=None,
            last_runtime_preflight=None,
            llm_messages=messages,
            recorder=BufferingRecorder(),
            anti_anchor=AntiAnchorTracker(),
            discovery_cache={},
            runtime_preflight_cache={},
            session_id=None,
            user_id=None,
            user_message_id=None,
            user_message_content=None,
            current_state_id=None,
            actor="composer-web:test",
            initial_version=state.version,
            deadline=asyncio.get_running_loop().time() + 30,
            progress=None,
            session_scope="test",
            advisor_calls_used=0,
            cancellation_requested=asyncio.Event(),
            plugin_snapshot=snapshot,
            policy_catalog=policy_catalog,
            composition_turns_used=0,
            discovery_turns_used=0,
            failed_turn=None,
        )
        assert isinstance(messages[0], AssistantMessage)
        assert (messages[0].thinking is not None) == (blocks is not None)
        replays.append(messages[0])

    response = _response(("list_sources", {"_elspeth_no_arguments": True}), ("list_sinks", {}))
    message, calls = _parse_response_tool_calls(
        response,
        max_tool_calls=2,
        dialect=ToolContractDialect.OPENAI_STRICT,
        offer=ToolOffer(("list_sources", "list_sinks")),
    )
    assert calls[0].wire_error is None
    assert calls[1].wire_error is not None
    replays.append(_assistant_tool_calls_message(message, calls))
    replays.append(_assistant_tool_calls_message(message, calls[:1], thinking_blocks=thinking))
    return replays


@pytest.mark.asyncio
async def test_abandonment_tool_call_and_function_require_exact_dicts(abandonment_review, tool_call_replays):
    detached = lower_for_provider(tool_call_replays).messages
    for row in detached:
        calls = row["tool_calls"]
        assert type(calls) is list and calls
        for call in calls:
            assert type(call) is dict
            assert type(call["function"]) is dict
    review = abandonment_review(tool_call_replays)
    assert sum(record.label.startswith("attempted tool ") for record in review.records) == 5

    row = detached[0]
    (call,) = row["tool_calls"]
    function = call["function"]
    # Even a complete wire dictionary cannot stand in for an owned call.
    for malformed in (
        call,
        UserDict(call),
        {"id": call["id"], "type": "function"},
        {**call, "function": UserDict(function)},
        {**call, "function": {"arguments": function["arguments"]}},
        {**call, "function": {"name": function["name"]}},
    ):
        with pytest.raises(AuditIntegrityError, match="Assistant requires owned tool calls"):
            replace(tool_call_replays[0], tool_calls=(cast(Any, malformed),))
    for missing in ("name", "arguments"):
        fields = {"id": call["id"], **function}
        del fields[missing]
        with pytest.raises(TypeError, match=f"missing 1 required positional argument: '{missing}'"):
            ToolCallRecord(**fields)


@pytest.mark.asyncio
async def test_abandonment_tool_name_and_arguments_require_exact_text(abandonment_review, tool_call_replays):
    from elspeth.web.composer.call_arguments import INVALID_TOOL_ARGUMENTS_REDACTION_STATUS

    detached = lower_for_provider(tool_call_replays).messages
    functions = [call["function"] for row in detached for call in row["tool_calls"]]
    assert all(type(function["name"]) is str and type(function["arguments"]) is str for function in functions)
    assert [function["name"] for function in functions] == [
        "get_pipeline_state",
        "get_pipeline_state",
        "list_sources",
        "list_sinks",
        "list_sources",
    ]
    assert [function["arguments"] for function in functions[:3]] == ["{}", "{}", '{"_elspeth_no_arguments": true}']
    assert json.loads(functions[3]["arguments"]) == {
        "_redaction_status": INVALID_TOOL_ARGUMENTS_REDACTION_STATUS,
        "error_class": "ToolArgumentError",
    }
    assert functions[4] == functions[2]
    review = abandonment_review(tool_call_replays)
    assert [record.content for record in review.records if record.label.startswith("attempted tool ")] == [
        function["arguments"] for function in functions
    ]

    class ForeignText(str):
        pass

    (original,) = tool_call_replays[0].tool_calls
    assert type(original) is ToolCallRecord
    for field in ("name", "arguments"):
        for malformed in (7, ForeignText(functions[0][field])):
            with pytest.raises(AuditIntegrityError, match="Invalid Composer tool call"):
                replace(original, **{field: cast(Any, malformed)})


@pytest.mark.parametrize("case", ["foreign-mapping", "missing-origin"])
def test_prompt_guard_requires_exact_tool_rows(case: str) -> None:
    row = {"role": "tool", "tool_call_id": "call_1", "content": "{}"}
    with pytest.raises(AuditIntegrityError, match="owned Composer messages"):
        lower_for_provider([cast(Any, UserDict(row) if case == "foreign-mapping" else row)])


def test_tool_origin_refuses_a_variant_for_another_tool_at_construction() -> None:
    with pytest.raises(AuditIntegrityError, match="invalid tool or result variant"):
        ToolResultOrigin("get_blob_content", ToolResultVariant.PLANNER_SCHEMA)


def test_audit_wire_projection_preserves_origin_for_final_detachment() -> None:
    from elspeth.contracts.prompt_guard import PromptGuardContentPart

    origin = _origin("list_sources")
    row = ToolResultMessage("call_1", "{}", (PromptGuardContentPart("{}"),), origin)
    projection = lower_for_provider([row])
    evidence = projection.evidence
    audited = json.loads(json.dumps(projection.messages))
    audited[0]["cache_control"] = {"type": "ephemeral"}
    transport = evidence.for_transport(audited)

    assert evidence._tool_bindings[0] is not None
    assert evidence._tool_bindings[0].origin is origin
    assert "_elspeth_tool_result_origin" not in audited[0]
    assert transport == audited
    with pytest.raises(AuditIntegrityError, match="changed before physical dispatch"):
        evidence.for_transport([{**audited[0], "tool_call_id": "another_call"}])


@pytest.mark.parametrize("claimed_key", ["tool_calls", "content", "arguments"])
def test_provider_claimed_origin_does_not_attribute_a_tool_row(claimed_key: str) -> None:
    card = {"plugin_type": "source", "name": "csv", "composer_hints": ["old text"]}
    claim = {"_elspeth_tool_result_origin": {"tool_name": "get_plugin_schema", "variant": "completed"}, "data": card}
    row = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": json.dumps(claim if claimed_key == "content" else _completed(success=True, data=card)),
    }
    messages: list[ComposerMessage] = []
    if claimed_key != "content":
        name = "get_plugin_schema" if claimed_key == "tool_calls" else "other_tool"
        messages.append(AssistantMessage("request", (ToolCallRecord("call_1", name, json.dumps(claim)),)))
    messages.append(cast(Any, row))
    with pytest.raises(CorruptDiscoveryResultError, match="owned Composer message"):
        project_request_messages(messages, frozenset())


@pytest.mark.parametrize("record", [None, {}, {"tool_name": "get_plugin_schema", "variant": "completed"}, "get_plugin_schema"])
def test_present_malformed_origin_fails_closed(record: object) -> None:
    row = _message("get_plugin_schema", _completed(success=False))
    with pytest.raises(AuditIntegrityError, match="owned origin"):
        replace(row, origin=cast(Any, record))


class _CallIdSubclass(str):
    pass


@pytest.mark.parametrize("call_id", [None, 7, _CallIdSubclass("call_1")], ids=["missing", "non-string", "string-subclass"])
@pytest.mark.parametrize("variant", [ToolResultVariant.COMPLETED, ToolResultVariant.SUBSTITUTION], ids=["completed", "substitution"])
def test_request_projection_requires_exact_tool_call_id(call_id: object, variant: ToolResultVariant) -> None:
    result = {"status": "size_retry"} if variant is ToolResultVariant.SUBSTITUTION else _completed(success=False)
    row = _message("get_plugin_schema", result, variant)
    with pytest.raises(AuditIntegrityError, match="call ID"):
        replace(row, tool_call_id=cast(Any, call_id))


def test_unowned_row_names_the_request_position_without_disclosing_its_fields() -> None:
    tool_name = "sample_unknown_tool"
    call_id = "sample-provider-call-687"
    row = {
        "role": "tool",
        "tool_call_id": call_id,
        "content": "{}",
        "_elspeth_tool_result_origin": {"tool_name": tool_name, "variant": "invalid"},
    }

    with pytest.raises(CorruptDiscoveryResultError, match="owned Composer message") as caught:
        project_request_messages([UserMessage("request"), cast(Any, row)], frozenset())

    message = str(caught.value)
    assert "request messages[1]" in message
    assert tool_name not in message
    assert call_id not in message


def test_advisor_and_hatch_events_use_the_server_result_origin() -> None:
    owner = AdvisorTranscriptOwner(request="request")
    owner.observe_messages([_message("get_plugin_schema", _completed(success=False))])
    snapshot = owner.snapshot()
    for projected in (project_advisor_transcript(snapshot), project_hatch_transcript(snapshot, frozenset())):
        (event,) = json.loads(projected.provider_json)["events"]
        assert event["tool_name"] == "get_plugin_schema"
        assert event["result_variant"] == ToolResultVariant.COMPLETED.value
        assert "_elspeth_tool_result_origin" not in event


@pytest.mark.parametrize("construction", ["dict", "unpack", "update", "copy"])
def test_transcript_owner_requires_origin_on_newly_observed_tool_row(construction: str) -> None:
    fields = {"role": "tool", "tool_call_id": "call-1", "content": "{}"}
    if construction == "dict":
        row = dict(fields)
    elif construction == "unpack":
        row = {**fields}
    elif construction == "update":
        row = {}
        row.update(**fields)
    else:
        row = fields.copy()
        row["content"] = '{"different": true}'
    owner = AdvisorTranscriptOwner(request="request")
    with pytest.raises(AuditIntegrityError, match="owned Composer message"):
        owner.observe_messages([row])


@pytest.mark.parametrize("reader", ["advisor", "hatch"])
@pytest.mark.parametrize("copy", ["selected", "canonical"])
@pytest.mark.parametrize("case", ["persisted-missing", "live-missing", "present-invalid"])
def test_transcript_result_variants_are_checked_for_each_copy(reader: str, copy: str, case: str) -> None:
    result = json.dumps({"retained": "earlier inventory"})
    transcript = _transcript("get_pipeline_state", {})
    event = json.loads(transcript.provider_json)["events"][0]
    event.pop("content")
    event.pop("result_variant")
    event["source"] = "current_request" if case == "live-missing" else "persisted_session"
    event["history_availability"] = "stored_projection_original_result_bytes_unavailable"
    if copy == "selected":
        target, key = event, "content"
        variant_key = "result_variant" if case == "live-missing" else "selected_variant"
        if case != "live-missing":
            event["selected_result_retained"] = True
        if case == "live-missing":
            del event["tool_name"]
    else:
        target, key = {"tool_name": "get_pipeline_state"}, "result_canonical"
        variant_key = "result_variant"
        event["legacy_invocations"] = [target]
        event["content_ref"] = "legacy_invocations[0].result_canonical"
    target[key] = result
    if case == "present-invalid":
        target[variant_key] = ToolResultVariant.PLANNER_SCHEMA.value
    transcript = replace(transcript, provider_json=json.dumps({"events": [event]}))

    def read() -> AdvisorVisibleTranscript:
        if reader == "hatch":
            return project_hatch_transcript(transcript, frozenset())
        return project_advisor_transcript(transcript)

    if case != "persisted-missing":
        with pytest.raises(
            CorruptDiscoveryResultError, match="lacks its result variant" if case == "live-missing" else "invalid stored result variant"
        ):
            read()
    else:
        with pytest.raises(CorruptDiscoveryResultError, match=rf"missing {variant_key}"):
            read()


@pytest.mark.parametrize("display_shape", ["selected", "canonical-reference", "legacy-only"])
def test_hatch_refuses_untagged_discovery_content_in_each_representation(display_shape: str) -> None:
    transcript = _transcript("get_plugin_schema", {"legacy_hint": "historical selected hint"})
    event = json.loads(transcript.provider_json)["events"][0]
    event["source"] = "persisted_session"
    event["history_availability"] = "stored_projection_original_result_bytes_unavailable"
    event.pop("result_variant")
    canonical = json.dumps({"legacy_hint": "historical canonical hint"})
    digest = sha256(canonical.encode()).hexdigest()
    event["legacy_invocations"] = [
        {
            "tool_name": "get_plugin_schema",
            "arguments_canonical": '{"name":"csv"}',
            "result_canonical": canonical,
            "result_hash": digest,
        }
    ]
    if display_shape == "canonical-reference":
        event.pop("content")
        event["content_ref"] = "legacy_invocations[0].result_canonical"
    elif display_shape == "legacy-only":
        event.pop("tool_name")
    transcript = replace(transcript, provider_json=json.dumps({"events": [event]}))

    with pytest.raises(CorruptDiscoveryResultError, match=r"missing .*variant"):
        project_hatch_transcript(transcript, frozenset({"get_plugin_schema"}))


def test_hatch_refuses_variantless_history_for_tools_without_hints() -> None:
    transcript = _transcript("get_blob_content", {"data": "older result"})
    event = json.loads(transcript.provider_json)["events"][0]
    event["source"] = "persisted_session"
    event["history_availability"] = "ordinary_visible_event_secret_redacted"
    event.pop("result_variant")
    event["legacy_invocations"] = [{"tool_name": "get_blob_content", "result_canonical": event["content"]}]
    transcript = replace(transcript, provider_json=json.dumps({"events": [event]}))

    with pytest.raises(CorruptDiscoveryResultError, match=r"missing .*variant"):
        project_hatch_transcript(transcript, frozenset())


@pytest.mark.parametrize("representation", ["selected", "canonical"])
def test_hatch_rejects_present_invalid_result_variant(representation: str) -> None:
    transcript = _transcript("get_plugin_schema", _completed(success=True, data=_stored_csv_schema()))
    event = json.loads(transcript.provider_json)["events"][0]
    event["source"] = "persisted_session"
    event.pop("result_variant")
    if representation == "selected":
        event["selected_result_retained"] = True
        event["selected_variant"] = None
    else:
        event["display_variant"] = ToolResultVariant.COMPLETED.value
        event["legacy_invocations"] = [
            {"tool_name": "get_plugin_schema", "result_canonical": event["content"], "result_variant": "unknown"}
        ]
    transcript = replace(transcript, provider_json=json.dumps({"events": [event]}))

    with pytest.raises(CorruptDiscoveryResultError, match="invalid stored result variant"):
        project_hatch_transcript(transcript, frozenset())


def test_corrupt_attributed_discovery_result_stops_turn() -> None:
    row = _message("get_plugin_schema", {"unexpected": "row"})
    with pytest.raises(CorruptDiscoveryResultError, match="outcome"):
        project_request_messages([row], frozenset())


@pytest.mark.parametrize("display", [False, True], ids=["selected", "display"])
@pytest.mark.parametrize(
    "value",
    ['{"key":1,"key":2}', "NaN", "[" * sys.getrecursionlimit() + "]" * sys.getrecursionlimit()],
    ids=["duplicate", "nonfinite", "too-deep"],
)
def test_discovery_result_requires_strict_json(display: bool, value: str) -> None:
    body = json.dumps(_completed(success=False))[:-1] + ',"extra":' + value + "}"
    with pytest.raises(CorruptDiscoveryResultError, match="contains invalid JSON"):
        hint_projection._project_offered_result(
            body, "get_plugin_schema", ToolResultVariant.COMPLETED, frozenset(), "result", display=display
        )


@pytest.mark.parametrize("value", ['{"key":1,"key":2}', "NaN"], ids=["duplicate", "nonfinite"])
def test_damaged_result_of_another_tool_is_refused_and_not_passed_on_as_text(value: str) -> None:
    body = json.dumps(_completed(success=True))[:-1] + ',"extra":' + value + "}"
    with pytest.raises(CorruptDiscoveryResultError, match="contains invalid JSON"):
        hint_projection._project_offered_result(body, "get_pipeline_state", ToolResultVariant.COMPLETED, frozenset(), "result")


def test_selected_substitution_and_opaque_non_discovery_text_are_unchanged() -> None:
    for tool, variant in (("get_plugin_schema", ToolResultVariant.SUBSTITUTION), ("get_pipeline_state", ToolResultVariant.COMPLETED)):
        assert hint_projection._project_offered_result("plain text", tool, variant, frozenset(), "result") is None


def test_completed_refusal_argument_error_and_substitution_are_admitted() -> None:
    rows = [
        _message("get_plugin_schema", _completed(success=False)),
        _message("get_plugin_schema", {"error": "bad arguments"}, ToolResultVariant.ARGUMENT_ERROR),
        _message("get_plugin_schema", {"_redaction_status": "response_projection_limit"}),
        _message("get_plugin_schema", {"status": "size_retry"}, ToolResultVariant.SUBSTITUTION),
        _message("emit_pipeline_proposal", {"_redaction_status": "response_projection_limit"}, ToolResultVariant.TERMINAL_FEEDBACK),
    ]
    assert project_request_messages(rows, frozenset()) == rows


@pytest.mark.parametrize("name", ["list_sources", "list_sinks", "get_plugin_assistance", "get_plugin_schema"])
def test_direct_discovery_refusal_has_no_card(name: str) -> None:
    row = _message(name, _completed(success=False))
    assert project_request_messages([row], frozenset()) == [row]


@pytest.mark.parametrize("name", ["list_sources", "list_sinks", "get_plugin_assistance", "get_plugin_schema"])
def test_web_argument_error_has_no_card(name: str) -> None:
    row = _message(name, {"error": "invalid arguments"}, ToolResultVariant.ARGUMENT_ERROR)
    assert project_request_messages([row], frozenset()) == [row]


def test_planner_argument_rejection_has_no_card() -> None:
    row = _message(
        "get_plugin_schema", {"success": False, "data": {"argument_error": "invalid arguments"}}, ToolResultVariant.ARGUMENT_ERROR
    )
    assert project_request_messages([row], frozenset()) == [row]


def test_planner_terminal_feedback_without_contracts_has_no_card() -> None:
    row = _message(
        "emit_pipeline_proposal",
        {"success": False, "validation": {"errors": [{"message": "invalid graph"}]}},
        ToolResultVariant.TERMINAL_FEEDBACK,
    )
    assert project_request_messages([row], frozenset()) == [row]


def test_mcp_saved_state_export_refusal_has_no_card() -> None:
    result = {"success": False, "error": "collision policy required", "state": {}}
    assert project_wire_result(result, frozenset(), "generate_yaml", ToolResultVariant.SUBSTITUTION) == result


@pytest.mark.parametrize(
    "name",
    [
        "list_sources",
        "list_sinks",
        "get_plugin_assistance",
        "get_plugin_schema",
        "set_source",
        "set_source_from_blobs",
        "set_source_from_blob",
        "patch_source_options",
        "upsert_node",
        "change_substring",
        "patch_node_options",
        "splice_transform",
        "set_output",
        "patch_output_options",
        "set_pipeline",
        "emit_pipeline_proposal",
    ],
)
def test_redaction_projection_limit_has_no_card(name: str) -> None:
    row = _message(name, {"_redaction_status": "response_projection_limit"})
    assert project_request_messages([row], frozenset()) == [row]


@pytest.mark.parametrize(
    "name",
    [
        "set_source",
        "set_source_from_blobs",
        "set_source_from_blob",
        "patch_source_options",
        "upsert_node",
        "change_substring",
        "patch_node_options",
        "splice_transform",
        "set_output",
        "patch_output_options",
        "set_pipeline",
    ],
)
def test_mutation_failure_without_schema_attachment_has_no_card(name: str) -> None:
    row = _message(name, _completed(success=False))
    assert project_request_messages([row], frozenset()) == [row]


def test_size_substitution_rebinds_the_origin_and_passes() -> None:
    row = _message("get_plugin_schema", _completed(success=False))
    stubbed = stubbed_tool_message(row)
    assert stubbed.origin == _origin("get_plugin_schema", ToolResultVariant.SUBSTITUTION)
    assert project_request_messages([stubbed], frozenset()) == [stubbed]


def test_failure_attachment_projects_canonical_schema_hints() -> None:
    card = _stored_csv_schema()
    result = _completed(success=False)
    result["plugin_schemas"] = {"source/csv": card}
    projected = project_request_messages([_message("set_source", result)], frozenset())[0]
    hints = json.loads(projected.content)["plugin_schemas"]["source/csv"]["composer_hints"]
    assert hints
    assert hints == [hint["text"] for hint in card["composer_hints"] if not hint["requires_tools"]]


def test_filtered_schema_preserves_the_producers_reference_partition() -> None:
    from elspeth.web.catalog.policy_view import PolicyCatalogView
    from elspeth.web.composer.discovery_cache import tool_result_content_parts
    from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
    from tests.helpers.tool_calls import execute_tool
    from tests.unit.web.composer.test_tools import _empty_state

    catalog = create_catalog_service()
    schema = catalog.get_schema("source", "csv")
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    view = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    result = admit_discovery_result(
        "get_plugin_schema",
        execute_tool("get_plugin_schema", {"plugin_type": "source", "name": "csv"}, _empty_state(), view, plugin_snapshot=snapshot),
    )
    content = serialize_admitted_discovery_result(result)
    original_parts = tool_result_content_parts(result, content)
    row = ToolResultMessage("call_1", content, original_parts, _origin("get_plugin_schema"))
    offered = frozenset(tool for hint in schema.composer_hints for tool in hint.requires_tools)
    fully_offered = project_request_messages([row], offered)[0]
    assert json.loads(fully_offered.content)["data"]["composer_hints"] == [hint.text for hint in schema.composer_hints]
    with pytest.raises(CorruptDiscoveryResultError, match="owned wire contract"):
        project_request_messages([fully_offered], offered)
    projected = project_request_messages([row], offered - {"inspect_source"})[0]
    assert isinstance(projected, ToolResultMessage) and projected.content_parts is not None
    assert row.content == content and row.content_parts == original_parts
    assert projected.content != content
    reference = [part for part in projected.content_parts if part.trust is PromptGuardTrust.REFERENCE]
    assert len(reference) == 1
    assert json.loads(reference[0].text) == json.loads(projected.content)["data"]
    assert "".join(part.text for part in projected.content_parts) == projected.content


def test_delivery_refuses_none_as_an_offer() -> None:
    row = _message("get_plugin_schema", _completed(success=True, data=_stored_csv_schema()))
    with pytest.raises(TypeError, match="offered Composer tools must be a frozenset"):
        project_request_messages([row], None)


def test_hatch_filters_both_retained_schema_representations_and_keeps_the_audit_hash() -> None:
    card = _stored_csv_schema()
    transcript = _transcript("get_plugin_schema", _completed(success=True, data=card))
    payload = json.loads(transcript.provider_json)
    (event,) = payload["events"]
    event["source"] = "persisted_session"
    event["selected_result_retained"] = True
    event["selected_variant"] = event.pop("result_variant")
    canonical = json.dumps(json.loads(event["content"]), sort_keys=True)
    digest = sha256(canonical.encode()).hexdigest()
    event["legacy_invocations"] = [
        {"tool_name": "get_plugin_schema", "result_variant": "completed", "result_canonical": canonical, "result_hash": digest}
    ]
    bound = replace(transcript, provider_json=json.dumps(payload))
    projected = project_hatch_transcript(bound, frozenset())
    (filtered,) = json.loads(projected.provider_json)["events"]
    (invocation,) = filtered["legacy_invocations"]
    expected = [hint["text"] for hint in card["composer_hints"] if not hint["requires_tools"]]
    assert len(expected) < len(card["composer_hints"])
    assert json.loads(filtered["content"])["data"]["composer_hints"] == expected
    assert json.loads(invocation["result_canonical"])["data"]["composer_hints"] == expected
    assert invocation["result_hash"] == digest
    assert json.loads(bound.provider_json)["events"][0]["legacy_invocations"][0]["result_canonical"] == canonical


def test_advisor_prompt_uses_an_explicit_empty_offer() -> None:
    from tests.unit.web.composer._advisor_request_builders import advisor_request

    card = _stored_csv_schema()
    gated = next(hint["text"] for hint in card["composer_hints"] if hint["requires_tools"] == ["inspect_source"])
    transcript = _transcript("get_plugin_schema", _completed(success=True, data=card))
    message = build_advisor_user_message(advisor_request(advisor_transcript=transcript, problem_summary="Review the evidence."))
    (packet,) = (json.loads(line) for line in message.splitlines() if line.startswith('{"events":'))
    (event,) = packet["events"]
    visible = json.loads(event["content"])["data"]["composer_hints"]
    assert visible == [hint["text"] for hint in card["composer_hints"] if not hint["requires_tools"]]
    assert gated not in visible

    # The Advisor entry point fixes the offer. The same delivery projector
    # includes the gated text when explicitly given the required tool.
    with_inspect = hint_projection._project_transcript(transcript, frozenset({"inspect_source"}), hatch=False)
    (event,) = json.loads(with_inspect.provider_json)["events"]
    assert gated in json.loads(event["content"])["data"]["composer_hints"]
    assert with_inspect.binding == transcript.binding


def test_mcp_dispatch_passes_its_owned_completed_result(tmp_path: Path) -> None:
    from elspeth.composer_mcp.server import _dispatch_tool
    from tests.unit.web.composer.test_tools import _empty_state

    completed: list[ToolResultVariant] = []
    wire = _dispatch_tool(
        "get_plugin_schema",
        {"plugin_type": "source", "name": "csv"},
        _empty_state(),
        create_catalog_service(),
        tmp_path,
        result_sink=completed,
    )
    assert completed == [ToolResultVariant.COMPLETED]
    projected = project_wire_result(json.loads(json.dumps(wire)), frozenset(), "get_plugin_schema", completed[0])
    hints = projected["data"]["composer_hints"]
    assert hints
    assert hints == [hint["text"] for hint in wire["data"]["composer_hints"] if not hint["requires_tools"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("list_sources_offered", [False, True], ids=["list-sources-withheld", "list-sources-offered"])
async def test_mcp_schema_hints_follow_advertised_offer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, list_sources_offered: bool
) -> None:
    from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, ListToolsRequest, ListToolsResult, TextContent

    from elspeth.composer_mcp import server as mcp_server

    definitions = mcp_server._build_tool_defs()
    if not list_sources_offered:
        definitions = [definition for definition in definitions if definition["name"] != "list_sources"]
    monkeypatch.setattr(mcp_server, "_build_tool_defs", lambda: definitions)
    catalog = create_catalog_service()
    get_schema = catalog.get_schema
    original = get_schema("source", "csv")
    # CSV's authored tool requirements are outside the MCP registry.
    gated = ComposerHint("List source plugins before choosing a CSV configuration.", frozenset({"list_sources"}))
    schema = original.model_copy(update={"composer_hints": (*original.composer_hints, gated)})

    def _get_schema(kind: PluginKind, name: str) -> PluginSchemaInfo:
        return schema if (kind, name) == ("source", "csv") else get_schema(kind, name)

    monkeypatch.setattr(catalog, "get_schema", _get_schema)
    server = mcp_server.create_server(catalog, tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    advertised = (await server.request_handlers[ListToolsRequest](ListToolsRequest(method="tools/list"))).root
    assert isinstance(advertised, ListToolsResult)
    offered = {tool.name for tool in advertised.tools}
    assert ("list_sources" in offered) is list_sources_offered
    request = CallToolRequest(
        method="tools/call",
        params=CallToolRequestParams(name="get_plugin_schema", arguments={"plugin_type": "source", "name": "csv"}),
    )
    response = (await server.request_handlers[CallToolRequest](request)).root
    assert isinstance(response, CallToolResult) and not response.isError
    (text,) = response.content
    assert isinstance(text, TextContent)
    visible = json.loads(text.text)["data"]["composer_hints"]
    assert (gated.text in visible) is list_sources_offered
    assert visible == [hint.text for hint in schema.composer_hints if hint.requires_tools <= offered]


@pytest.mark.parametrize("tool", ["list_sources", "list_sinks", "list_transforms"])
def test_mcp_inventory_omits_hints_before_and_after_projection(tmp_path: Path, tool: str) -> None:
    from elspeth.composer_mcp.server import _dispatch_tool

    catalog = create_catalog_service()
    wire = _dispatch_tool(tool, {}, _empty_state(), catalog, tmp_path)
    assert wire["data"]["available"]
    assert all("composer_hints" not in row for row in wire["data"]["available"])
    assert project_wire_result(json.loads(json.dumps(wire)), frozenset(), tool, ToolResultVariant.COMPLETED) == wire


def test_mcp_attributed_corrupt_result_fails_closed() -> None:
    with pytest.raises(CorruptDiscoveryResultError, match="outcome"):
        project_wire_result({"unexpected": "row"}, frozenset(), "get_plugin_schema", ToolResultVariant.COMPLETED)


def test_hatch_attributed_corrupt_result_fails_closed() -> None:
    with pytest.raises(CorruptDiscoveryResultError, match="outcome"):
        project_hatch_transcript(_transcript("get_plugin_schema", {"unexpected": "row"}), frozenset())


def test_unrecognized_redaction_status_is_refused_even_with_a_valid_outcome() -> None:
    result = _completed(success=False) | {"_redaction_status": "unexpected_status"}
    transcript = _transcript("emit_pipeline_proposal", result)
    with pytest.raises(CorruptDiscoveryResultError, match="unrecognized redaction status"):
        project_advisor_transcript(transcript)
    with pytest.raises(CorruptDiscoveryResultError, match="unrecognized redaction status"):
        project_hatch_transcript(transcript, frozenset())


@pytest.mark.parametrize("origin_fields", [{}, {"_elspeth_tool_result_origin": "get_pipeline_state"}], ids=["missing", "invalid"])
def test_stubbing_refuses_missing_or_invalid_tool_origin(origin_fields: dict[str, object]) -> None:
    row = {"role": "tool", "tool_call_id": "call_1", "content": "result", **origin_fields}

    with pytest.raises(AuditIntegrityError, match="owned tool message"):
        stubbed_tool_message(row)


def test_schema_owned_wire_reader_round_trips() -> None:
    schema = create_catalog_service().get_schema("source", "csv")
    admitted = PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(schema).snapshot
    wire = json.loads(json.dumps(PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(schema).to_wire()))
    assert read_plugin_schema_wire(wire) == admitted


def test_planner_contract_owned_wire_reader_round_trips() -> None:
    owned = PlannerPluginContract(
        "source/csv",
        "schema",
        {"type": "object"},
        {"fields": []},
        (ComposerHint("Keep"),),
        usage_when_not_to_use="Avoid writing records.",
        web_config_authority=WebConfigAuthority.OPERATOR_PROFILED,
        secret_requirements=(SchemaSecretRequirement("api_key", ("EXAMPLE_KEY", "SECOND_EXAMPLE_KEY")),),
    )
    assert read_planner_plugin_contract_wire(json.loads(json.dumps(owned.to_dict()))) == owned


@pytest.mark.parametrize("key", ["visible_when", "required_when"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("form", ["ordinary", "planner"])
def test_a_stored_card_compares_a_knob_with_text(key: str, nested: bool, form: str) -> None:
    """No plugin writes any other comparison, so a stored card with one is a damaged record."""
    schema = create_catalog_service().get_schema("sink", "json")
    owned: Any = PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(schema).to_wire()
    read: Callable[[JsonValue], object] = read_plugin_schema_wire
    refusal: type[Exception] = FrameworkBugError
    if form == "planner":
        owned, read = planner_authoring_aids.planner_plugin_contract(schema).to_dict(), read_planner_plugin_contract_wire
        refusal = CorruptDiscoveryResultError
    card = json.loads(json.dumps(owned))
    predicate: dict[str, object] = {"field": "mode", "equals": "write"}
    knob = {"name": "inner", "kind": "text", "required": False, key: predicate}
    outer = {"name": "outer", "kind": "json-object", "required": False, "item_schema": {"fields": [knob]}}
    card["knob_schema"]["fields"].append(outer if nested else knob)
    read(card)
    predicate["equals"] = 1
    with pytest.raises(refusal):
        read(card)


@pytest.mark.parametrize("modes", [pytest.param(["transform"], id="list"), pytest.param(("transform", 1), id="non-string-member")])
def test_planner_contract_requires_tuple_of_string_modes(modes: Any) -> None:
    with pytest.raises(TypeError, match="aggregation_output_modes"):
        PlannerPluginContract("transform/example", "schema", {}, {"fields": []}, (), aggregation_output_modes=modes)


@pytest.mark.parametrize(
    ("field", "candidates", "message"),
    [
        pytest.param("api_key", ["EXAMPLE_KEY"], "candidates", id="list"),
        pytest.param("api_key", ("EXAMPLE_KEY", 1), "candidates", id="non-string-member"),
        pytest.param(1, ("EXAMPLE_KEY",), "field", id="non-string-field"),
    ],
)
def test_schema_secret_requirement_requires_immutable_strings(field: Any, candidates: Any, message: str) -> None:
    with pytest.raises(TypeError, match=message):
        SchemaSecretRequirement(field, candidates)


def test_planner_contract_tuple_modes_are_frozen() -> None:
    contract: Any = PlannerPluginContract("transform/example", "schema", {}, {"fields": []}, (), aggregation_output_modes=("transform",))
    with pytest.raises(FrozenInstanceError):
        contract.aggregation_output_modes += ("passthrough",)
    assert contract.aggregation_output_modes == ("transform",)


@pytest.fixture
def planner_contract_wire() -> dict[str, JsonValue]:
    contract = PlannerPluginContract("source/csv", "schema", {}, {"fields": []}, ())
    return cast(dict[str, JsonValue], contract.to_dict())


@pytest.mark.parametrize(
    ("field", "value", "cause_type"),
    [
        pytest.param("composer_hints", ["old hint"], TypeError, id="hint"),
        pytest.param("composer_hints", [{"text": "", "requires_tools": []}], ValueError, id="hint-empty-text"),
        pytest.param(
            "composer_hints",
            [{"text": "Use it.", "requires_tools": ["inspect_source", "inspect_source"]}],
            ValueError,
            id="hint-duplicate-tool",
        ),
        pytest.param("web_config_authority", "unknown", ValueError, id="authority"),
        pytest.param("secret_requirements", {}, ValueError, id="secret-container"),
        pytest.param("secret_requirements", [{"field": 1, "candidates": ["EXAMPLE_KEY"]}], ValueError, id="secret-field"),
        pytest.param("secret_requirements", [{"field": "api_key", "candidates": [1]}], ValueError, id="secret-candidate"),
    ],
)
def test_planner_contract_wire_chains_malformed_field_errors(
    planner_contract_wire: dict[str, JsonValue], field: str, value: JsonValue, cause_type: type[Exception]
) -> None:
    planner_contract_wire[field] = value
    with pytest.raises(CorruptDiscoveryResultError) as caught:
        read_planner_plugin_contract_wire(planner_contract_wire)
    assert isinstance(caught.value.__cause__, cause_type)


def test_planner_contract_wire_propagates_unrelated_framework_bug(
    planner_contract_wire: dict[str, JsonValue], monkeypatch: pytest.MonkeyPatch
) -> None:
    defect = FrameworkBugError("unexpected failure reading secret requirements")

    def fail_read(_value: JsonValue) -> tuple[SchemaSecretRequirement, ...]:
        raise defect

    monkeypatch.setattr(planner_authoring_aids, "read_schema_secret_requirements_wire", fail_read)
    with pytest.raises(FrameworkBugError) as caught:
        read_planner_plugin_contract_wire(planner_contract_wire)
    assert caught.value is defect


def test_planner_contract_wire_propagates_unrelated_secret_reader_value_error(
    planner_contract_wire: dict[str, JsonValue], monkeypatch: pytest.MonkeyPatch
) -> None:
    defect = ValueError("unexpected failure reading secret requirements")

    def fail_read(_value: JsonValue) -> tuple[SchemaSecretRequirement, ...]:
        raise defect

    monkeypatch.setattr(planner_authoring_aids, "read_schema_secret_requirements_wire", fail_read)
    with pytest.raises(ValueError) as caught:
        read_planner_plugin_contract_wire(planner_contract_wire)
    assert caught.value is defect


@pytest.mark.parametrize(
    ("plugin_id", "modes"),
    [
        pytest.param("transform/example", ["passthrough"], id="invalid-combination"),
        pytest.param("source/csv", ["transform"], id="source-with-modes"),
    ],
)
def test_planner_contract_wire_rejects_invalid_aggregation_modes(
    planner_contract_wire: dict[str, JsonValue], plugin_id: str, modes: list[JsonValue]
) -> None:
    planner_contract_wire.update(plugin_id=plugin_id, aggregation_output_modes=modes)
    with pytest.raises(CorruptDiscoveryResultError):
        read_planner_plugin_contract_wire(planner_contract_wire)


@pytest.mark.parametrize(
    "faults",
    [
        pytest.param({"usage_when_not_to_use": 1, "aggregation_output_modes": ["passthrough"]}, id="usage-and-modes"),
        pytest.param({"web_config_authority": None, "composer_hints": ["bad"]}, id="authority-and-hint"),
    ],
)
def test_planner_contract_wire_checks_field_types_before_field_values(
    planner_contract_wire: dict[str, JsonValue], faults: dict[str, JsonValue]
) -> None:
    planner_contract_wire.update(faults)
    with pytest.raises(CorruptDiscoveryResultError) as caught:
        read_planner_plugin_contract_wire(planner_contract_wire)
    assert str(caught.value) == "planner plugin contract has invalid fields"
    assert caught.value.__cause__ is None


@pytest.mark.parametrize(
    ("plugin_id", "modes"),
    [
        pytest.param("transform/example", ["transform"], id="transform-only"),
        pytest.param("transform/example", ["transform", "passthrough"], id="transform-and-passthrough"),
        pytest.param("source/csv", [], id="source-without-modes"),
    ],
)
def test_planner_contract_wire_accepts_valid_aggregation_modes(
    planner_contract_wire: dict[str, JsonValue], plugin_id: str, modes: list[JsonValue]
) -> None:
    planner_contract_wire.update(plugin_id=plugin_id, aggregation_output_modes=modes)
    assert read_planner_plugin_contract_wire(planner_contract_wire).aggregation_output_modes == tuple(modes)


def _incomplete_planner_card() -> dict[str, JsonValue]:
    return {
        "plugin_id": "source/csv",
        "schema_hash": "a" * 64,
        "json_schema": {"type": "object"},
        "knob_schema": {"fields": []},
        "composer_hints": [],
        "aggregation_output_modes": [],
    }


def test_planner_contract_wire_rejects_incomplete_fields() -> None:
    incomplete = _incomplete_planner_card()
    with pytest.raises(CorruptDiscoveryResultError, match="invalid wire shape"):
        read_planner_plugin_contract_wire(incomplete)
    with pytest.raises(CorruptDiscoveryResultError, match="invalid wire shape"):
        read_planner_plugin_contract_wire(incomplete | {"usage_when_not_to_use": None})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("plugin_id", 1, id="plugin-id-not-string"),
        pytest.param("schema_hash", None, id="schema-hash-not-string"),
        pytest.param("json_schema", "x", id="json-schema-not-dict"),
        pytest.param("knob_schema", [], id="knob-schema-not-dict"),
        pytest.param("composer_hints", {}, id="hints-not-list"),
        pytest.param("composer_hints", ["not a hint"], id="malformed-hint"),
        pytest.param("aggregation_output_modes", "transform", id="modes-not-list"),
        pytest.param("aggregation_output_modes", [1], id="mode-not-string"),
        pytest.param("aggregation_output_modes", ["passthrough"], id="invalid-mode-combination"),
    ],
)
@pytest.mark.parametrize("complete", [False, True])
def test_planner_contract_wire_rejects_invalid_field_values(
    planner_contract_wire: dict[str, JsonValue], field: str, value: JsonValue, complete: bool
) -> None:
    card = planner_contract_wire if complete else _incomplete_planner_card()
    card[field] = value
    with pytest.raises(CorruptDiscoveryResultError) as caught:
        read_planner_plugin_contract_wire(card)
    assert type(caught.value) is CorruptDiscoveryResultError


@pytest.mark.parametrize("representation", ["selected", "canonical"])
def test_advisor_request_refuses_incomplete_planner_schema_in_stored_transcript(representation: str) -> None:
    result = _completed(success=True, data=_incomplete_planner_card())
    transcript = _transcript("get_plugin_schema", result, ToolResultVariant.PLANNER_SCHEMA)
    (event,) = json.loads(transcript.provider_json)["events"]
    event["source"] = "persisted_session"
    variant = event.pop("result_variant")
    if representation == "selected":
        event["selected_variant"] = variant
        event["selected_result_retained"] = True
    else:
        canonical = event.pop("content")
        event["content_ref"] = "legacy_invocations[0].result_canonical"
        event["legacy_invocations"] = [{"tool_name": "get_plugin_schema", "result_canonical": canonical, "result_variant": variant}]
    transcript = replace(transcript, provider_json=json.dumps({"events": [event]}))
    arguments = AdvisorContextRequest(
        trigger="deterministic_end_checkpoint",
        problem_summary="Review this answer.",
        recent_errors=(),
        attempted_actions=(),
        advisor_transcript=transcript,
    )
    with pytest.raises(CorruptDiscoveryResultError) as caught:
        build_advisor_user_message(arguments)
    assert type(caught.value) is CorruptDiscoveryResultError


def test_legacy_abandonment_request_refuses_an_attributed_incomplete_planner_schema() -> None:
    from elspeth.web.sessions.composer_operation_errors import project_composer_operation_error

    row = _message("get_plugin_schema", _completed(success=True, data=_incomplete_planner_card()), ToolResultVariant.PLANNER_SCHEMA)
    catalog = create_catalog_service()
    with pytest.raises(CorruptDiscoveryResultError) as caught:
        build_abandonment_review(
            request="Continue",
            state=_empty_state(),
            plugin_snapshot=PluginAvailabilitySnapshot.for_trained_operator(catalog),
            messages=[row],
            request_identity="request",
            request_scope=(None, None, "request"),
            registration_revision=0,
        )
    outcome = project_composer_operation_error(caught.value, request_id="request")
    assert outcome.http_status == 500
    assert outcome.error_type == "audit_integrity_error"


def test_planner_schema_and_terminal_feedback_project_contract_hints() -> None:
    contract = PlannerPluginContract(
        plugin_id="source/csv",
        schema_hash="schema",
        json_schema={},
        knob_schema={"fields": []},
        composer_hints=(ComposerHint("Keep"), ComposerHint("Omit", frozenset({"inspect_source"}))),
    ).to_dict()
    schema_row = _message("get_plugin_schema", _completed(success=True, data=contract), ToolResultVariant.PLANNER_SCHEMA)
    feedback = {"success": False, "validation": {"is_valid": False, "errors": [{"plugin_contracts": [contract]}]}}
    terminal_row = _message("emit_pipeline_proposal", feedback, ToolResultVariant.TERMINAL_FEEDBACK)
    projected = project_request_messages([schema_row, terminal_row], frozenset())
    schema_hints = json.loads(projected[0].content)["data"]["composer_hints"]
    feedback_hints = json.loads(projected[1].content)["validation"]["errors"][0]["plugin_contracts"][0]["composer_hints"]
    assert schema_hints == feedback_hints == ["Keep"]


def test_old_string_hint_in_attributed_schema_is_refused() -> None:
    card = create_catalog_service().get_schema("source", "csv").model_dump(mode="json")
    card["composer_hints"] = ["older hint"]
    with pytest.raises(CorruptDiscoveryResultError, match="owned wire contract"):
        project_request_messages([_message("get_plugin_schema", _completed(success=True, data=card))], frozenset())
    with pytest.raises(CorruptDiscoveryResultError, match="owned wire contract"):
        project_hatch_transcript(_transcript("get_plugin_schema", _completed(success=True, data=card)), frozenset())


def test_server_origin_is_removed_from_wire_message() -> None:
    row = _message("get_plugin_schema", _completed(success=False))
    wire = lower_for_provider([row]).messages
    assert "_elspeth_tool_result_origin" not in wire[0]
