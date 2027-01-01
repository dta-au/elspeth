"""Ordinary visible evidence survives the actual joined P4 storage boundary."""

import hashlib
import json
import threading
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.canonical import canonical_json
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptHistory, AdvisorTranscriptOwner
from elspeth.web.composer.audit import finish_arg_error
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.diagnostic_evidence import build_private_tool_evidence
from elspeth.web.composer.hint_projection import (
    CorruptDiscoveryResultError,
    project_advisor_transcript,
    project_hatch_transcript,
    project_wire_result,
)
from elspeth.web.composer.planner_authoring_aids import planner_plugin_contract
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation
from elspeth.web.composer.tool_error_payloads import unknown_tool_response_redaction
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.sessions._persist_payload import RedactedToolRow
from elspeth.web.sessions.models import chat_messages_table
from elspeth.web.sessions.routes._helpers import _composer_chat_history, _message_response
from tests.helpers.tool_calls import begin_dispatch
from tests.unit.web.sessions.test_token_usage_adapters import _quota_service


@pytest.fixture
def visible_writer(tmp_path, monkeypatch):
    import litellm

    async def no_provider(**_kwargs):
        raise AssertionError("Storage controls must never call an external provider")

    monkeypatch.setattr(litellm, "acompletion", no_provider)
    engine, authority, service = _quota_service(tmp_path)
    session = authority.create_session_with_initial_fence(
        user_id="alice",
        title="Visible evidence",
        auth_provider_type="local",
        owner_instance_id="owner",
        lease_seconds=300,
    )
    holder = {
        "context": authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id="owner",
            lease_seconds=300,
        )
    }
    yield service, session, authority, holder
    if holder["context"] is not None:
        authority.release(holder["context"])
    engine.dispose()


def _completed_display():
    from elspeth.web.composer.redaction import GetBlobContentValidationModel

    validation = GetBlobContentValidationModel(
        is_valid=True, errors=[], warnings=[], suggestions=[], semantic_contracts=[], graph_repair_suggestions=[]
    )
    return {"success": True, "validation": validation.model_dump(), "affected_nodes": [], "version": 1}


def _kwargs(session, context, *, retain_selected=True):
    original = ' { "content": "ordinary authored text" } '
    effective = '{"content":"ordinary authored text"}'
    selected = json.dumps({"success": True, "data": {"rule": "A generic rule. " * 2000 + "DURABLE_TAIL_CANARY"}})
    display_arguments, display_result = '{"content":"[redacted]"}', json.dumps(_completed_display())
    companion = VisibleToolEvent.capture(
        context=context,
        request_id="actual-request",
        tool_call_id="visible-call",
        tool_name="create_blob",
        received_arguments=original,
        effective_arguments=effective,
        selected_result=selected if retain_selected else None,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments=display_arguments,
        display_result=display_result,
    )
    private = build_private_tool_evidence(
        session_id=str(session.id),
        operation_id=context.fence.operation_id,
        operation_epoch=context.fence.operation_epoch,
        tool_call_id="visible-call",
        tool_name="create_blob",
        status="success",
        arguments_canonical=effective,
        result_canonical=canonical_json(json.loads(selected)),
        raw_arguments=original,
    )
    return (
        {
            "session_id": str(session.id),
            "assistant_content": "A visible tool action",
            "raw_content": None,
            "redacted_assistant_tool_calls": (
                {
                    "id": "visible-call",
                    "type": "function",
                    "function": {"name": "create_blob", "arguments": display_arguments},
                    "strict_sent": None,
                    "wire_conformant": None,
                },
            ),
            "redacted_tool_rows": (RedactedToolRow("visible-call", display_result, None, companion),),
            "private_tool_evidence": (private,),
            "parent_composition_state_id": None,
            "expected_current_state_id": None,
            "writer_principal": "compose_loop",
            "plugin_crash_pending": False,
            "session_operation_context": context,
        },
        original,
        effective,
        selected,
    )


async def _history(service, session, context):
    rows, transcript = await _stored_transcript(service, session, context)
    return rows, json.loads(transcript.provider_json)


async def _stored_transcript(service, session, context):
    current = await service.add_message(
        session.id, "user", "Continue", writer_principal="route_user_message", session_operation_context=context
    )
    rows = await service.get_messages(session.id, limit=None, include_private_evidence=False)
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(session.id),
        actor_user_id="alice",
        current_request_id=str(current.id),
        request="Continue",
        records=rows,
    )
    return rows, AdvisorTranscriptOwner(request="Continue", history=history).snapshot()


async def _stored_guidance(visible_writer, name, *, invalid_copy=None):
    from tests.unit.web.composer.test_operation_outcome_persistence import _web_dispatch

    service, session, _, holder = visible_writer
    context = holder["context"]
    result, invocation = await _web_dispatch(name)
    assert result.success
    if name == "set_metadata":
        hints = (ComposerHint("Always"), ComposerHint("Inspect", frozenset({"inspect_source"})))
        selected = replace(result, post_call_hints=hints).to_dict()
        if invalid_copy == "selected":
            selected["post_call_hints"] = [hint.text for hint in hints]
        elif invalid_copy == "empty_selected":
            selected["post_call_hints"] = []
    else:
        # The dispatcher encodes live PluginSummary objects at the wire boundary.
        assert invocation.result_canonical is not None
        selected = json.loads(invocation.result_canonical)
        # Keep a real row without unrelated example UUIDs rewritten during capture.
        csv = next(row for row in selected["data"]["available"] if row["name"] == "csv")
        selected["data"]["available"] = [csv | {"composer_hints": []}]
    canonical = canonical_json(selected)
    invocation = replace(invocation, result_canonical=canonical, result_hash=hashlib.sha256(canonical.encode()).hexdigest())
    display, public = redacted_tool_invocation_content_and_envelope(invocation)
    assert display != canonical
    if name == "set_metadata":
        assert json.loads(display)["post_call_hints"] == "<redacted-response-sequence>"
    else:
        assert "data" not in json.loads(display)
    arguments = public["invocation"]["arguments_canonical"]
    # The turn writer binds visible evidence to its own assistant. An
    # invocation-only tool row belongs to a separate assistant and call.
    call_id = "visible-call"
    companion = VisibleToolEvent.capture(
        context=context,
        request_id=None,
        tool_call_id=call_id,
        tool_name=name,
        received_arguments=invocation.arguments_canonical,
        effective_arguments=invocation.arguments_canonical,
        selected_result=canonical,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments=arguments,
        display_result=display,
    )
    private = build_private_tool_evidence(
        session_id=str(session.id),
        operation_id=context.fence.operation_id,
        operation_epoch=context.fence.operation_epoch,
        tool_call_id=call_id,
        tool_name=name,
        status="success",
        arguments_canonical=invocation.arguments_canonical,
        result_canonical=canonical,
        raw_arguments=invocation.arguments_canonical,
    )
    function = {"name": name, "arguments": arguments}
    await service.persist_compose_turn_async(
        session_id=str(session.id),
        assistant_content="Inspect the tool result",
        raw_content=None,
        redacted_assistant_tool_calls=(
            {"id": call_id, "type": "function", "function": function, "strict_sent": None, "wire_conformant": None},
        ),
        redacted_tool_rows=(RedactedToolRow(call_id, display, None, companion),),
        private_tool_evidence=(private,),
        parent_composition_state_id=None,
        expected_current_state_id=None,
        writer_principal="compose_loop",
        plugin_crash_pending=False,
        session_operation_context=context,
    )
    if invalid_copy == "public":
        # The earlier declarative redactor replaced each string separately.
        display = canonical_json(json.loads(display) | {"post_call_hints": ["<redacted-response-text>"] * 2})
        public["invocation"]["result_canonical"] = display
        public["invocation"]["result_hash"] = hashlib.sha256(display.encode()).hexdigest()
    assistant = await service.add_message(
        session.id,
        "assistant",
        "Inspect the public result",
        writer_principal="compose_loop",
        tool_calls=[
            {"id": invocation.tool_call_id, "type": "function", "function": function, "strict_sent": None, "wire_conformant": None}
        ],
        session_operation_context=context,
    )
    await service.add_message(
        session.id,
        "tool",
        display,
        writer_principal="compose_loop",
        tool_calls=[public],
        tool_call_id=invocation.tool_call_id,
        parent_assistant_id=assistant.id,
        session_operation_context=context,
    )
    rows, transcript = await _stored_transcript(service, session, context)
    row, audit_row = (row for row in rows if row.role == "tool")
    event, audit_event = (event for event in json.loads(transcript.provider_json)["events"] if event["role"] == "tool")
    assert event["content"] == canonical
    assert audit_event["legacy_invocations"][0]["result_canonical"] == display
    return row, audit_row, transcript


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "invalid_copy", "reason"),
    [
        ("set_metadata", "selected", "invalid post-call hints"),
        ("set_metadata", "empty_selected", "invalid post-call hints"),
        ("set_metadata", "public", "invalid post-call hints"),
        ("list_sources", "selected", "inventory outside"),
        ("list_sinks", "selected", "inventory outside"),
    ],
)
async def test_completed_guidance_refuses_invalid_stored_shapes(visible_writer, name, invalid_copy, reason):
    row, audit_row, transcript = await _stored_guidance(visible_writer, name, invalid_copy=invalid_copy)
    _message_response(row if invalid_copy == "public" else audit_row)
    if invalid_copy == "public":
        with pytest.raises(CorruptDiscoveryResultError, match="stored tool display is unreadable") as unreadable:
            _message_response(audit_row)
        assert isinstance(unreadable.value.__cause__, CorruptDiscoveryResultError)
        assert reason in str(unreadable.value.__cause__)
    else:
        with pytest.raises(CorruptDiscoveryResultError, match=reason):
            _message_response(row)
    with pytest.raises(CorruptDiscoveryResultError, match=reason):
        project_advisor_transcript(transcript)
    with pytest.raises(CorruptDiscoveryResultError, match=reason):
        project_hatch_transcript(transcript, frozenset({"inspect_source"}))


@pytest.mark.asyncio
async def test_completed_guidance_projects_detached_views_of_stored_evidence(visible_writer):
    row, audit_row, transcript = await _stored_guidance(visible_writer, "set_metadata")
    (public,) = audit_row.tool_calls
    (companion,) = row.tool_calls
    selected = json.loads(json.loads(companion["payload_json"])["selected_result"])
    assert selected["post_call_hints"] == [
        {"text": "Always", "requires_tools": []},
        {"text": "Inspect", "requires_tools": ["inspect_source"]},
    ]
    listed = _message_response(row)
    (visible,) = listed.tool_calls
    (audit,) = _message_response(audit_row).tool_calls
    assert visible["stored_payload_hash"] == companion["payload_hash"]
    assert visible["stored_display_result_hash"] == companion["display_result_hash"]
    assert audit["invocation"]["stored_result_hash"] == public["invocation"]["result_hash"]
    assert "post_call_hints" not in json.loads(listed.content)
    assert "post_call_hints" not in json.loads(audit["invocation"]["result_canonical"])
    assert json.loads(json.loads(visible["payload_json"])["selected_result"])["post_call_hints"] == ["Always", "Inspect"]
    offered = frozenset({"inspect_source"})
    for tools, projected, expected in (
        (frozenset(), project_advisor_transcript(transcript), ["Always"]),
        (offered, project_hatch_transcript(transcript, offered), ["Always", "Inspect"]),
    ):
        event, audit_event = (event for event in json.loads(projected.provider_json)["events"] if event["role"] == "tool")
        assert json.loads(event["content"])["post_call_hints"] == expected
        assert "post_call_hints" not in json.loads(audit_event["legacy_invocations"][0]["result_canonical"])
        mcp = project_wire_result(selected, tools, "set_metadata", ToolResultVariant.COMPLETED)
        assert mcp["post_call_hints"] == expected
    service, session, _, _ = visible_writer
    rows = await service.get_messages(session.id, limit=None, include_private_evidence=False)
    for original in (row, audit_row):
        assert next(stored for stored in rows if stored.id == original.id).tool_calls == original.tool_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [False, True], ids=["inventory", "compact-schema"])
@pytest.mark.parametrize("missing_copy", [None, "selected", "canonical"], ids=["complete", "missing-selected", "missing-canonical"])
async def test_stored_result_requires_each_copys_own_variant(visible_writer, compact, missing_copy):
    from tests.unit.web.composer.test_operation_outcome_persistence import _web_dispatch

    service, session, _, holder = visible_writer
    context = holder["context"]
    if compact:
        name = "get_plugin_schema"
        schema = create_catalog_service().get_schema("source", "csv")
        result, invocation = await _web_dispatch(name)
        assert result.success
        selected = json.dumps(result.to_dict() | {"data": planner_plugin_contract(schema).to_dict()})
        selected_variant = ToolResultVariant.PLANNER_SCHEMA
    else:
        name = "list_sources"
        _, invocation = await _web_dispatch(name)
        assert invocation.result_canonical is not None
        selected = invocation.result_canonical
        selected_variant = ToolResultVariant.COMPLETED

    display, public = redacted_tool_invocation_content_and_envelope(invocation)
    assert selected != display
    companion = VisibleToolEvent.capture(
        context=context,
        request_id=None,
        tool_call_id=invocation.tool_call_id,
        tool_name=name,
        received_arguments=invocation.arguments_canonical,
        effective_arguments=invocation.arguments_canonical,
        selected_result=selected,
        result_variant=selected_variant,
        display_arguments=public["invocation"]["arguments_canonical"],
        display_result=display,
        display_result_variant=ToolResultVariant.COMPLETED,
    )
    row = await service.add_message(
        session.id,
        "audit",
        display,
        writer_principal="compose_loop",
        tool_calls=[public, companion.to_envelope()],
        session_operation_context=context,
    )
    if missing_copy is not None:
        # Remove mandatory evidence after the writer has checked it.
        if missing_copy == "selected":
            payload = json.loads(companion.payload_json)
            del payload["result_variant"], payload["display_result_variant"]
            stored_json = json.dumps(payload)
            companion = replace(companion, payload_json=stored_json, payload_hash=hashlib.sha256(stored_json.encode()).hexdigest())
        else:
            del public["invocation"]["result_variant"], public["invocation"]["display_result_variant"]
        with service._engine.begin() as conn:
            conn.execute(
                update(chat_messages_table)
                .where(chat_messages_table.c.id == str(row.id))
                .values(tool_calls=[public, companion.to_envelope()])
            )
        with pytest.raises(AuditIntegrityError, match="missing display_result_variant"):
            await _history(service, session, context)
        return

    _, transcript = await _history(service, session, context)
    event = next(item for item in transcript["events"] if item["event_id"] == str(row.id))
    (canonical,) = event["legacy_invocations"]
    assert event["selected_variant"] == selected_variant.value
    assert event["display_variant"] == canonical["result_variant"] == ToolResultVariant.COMPLETED.value
    assert event["content"] == json.loads(companion.payload_json)["selected_result"]
    assert canonical["result_canonical"] == display


@pytest.mark.asyncio
@pytest.mark.parametrize("companion_variant", [ToolResultVariant.ARGUMENT_ERROR, ToolResultVariant.SUBSTITUTION])
async def test_companion_display_variant_is_bound_even_when_canonical_result_is_absent(visible_writer, companion_variant):
    service, session, _, holder = visible_writer
    context = holder["context"]
    invocation = finish_arg_error(
        begin_dispatch("variant-display", "list_sources", {}, version_before=1, actor="composer"),
        error_class="ToolArgumentError",
        error_category=ToolArgumentErrorCategory.MODEL_VALIDATION,
        error_message="Tool arguments were rejected.",
    )
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    public = envelope["invocation"]
    assert public["result_canonical"] is None
    assert public["display_result_variant"] == ToolResultVariant.ARGUMENT_ERROR.value
    companion = VisibleToolEvent.capture(
        context=context,
        request_id=None,
        tool_call_id=invocation.tool_call_id,
        tool_name=invocation.tool_name,
        received_arguments=None,
        effective_arguments=None,
        selected_result=None,
        result_variant=ToolResultVariant.ARGUMENT_ERROR,
        display_result_variant=companion_variant,
        display_arguments=public["arguments_canonical"],
        display_result=content,
    )
    row = await service.add_message(
        session.id,
        "audit",
        content,
        writer_principal="compose_loop",
        tool_calls=[envelope, companion.to_envelope()],
        session_operation_context=context,
    )
    if companion_variant is ToolResultVariant.SUBSTITUTION:
        with pytest.raises(AuditIntegrityError, match="display result variants disagree"):
            await _history(service, session, context)
    else:
        _, delivered = await _history(service, session, context)
        event = next(event for event in delivered["events"] if event["event_id"] == str(row.id))
        assert event["display_variant"] == ToolResultVariant.ARGUMENT_ERROR.value
        assert "selected_variant" not in event


@pytest.mark.asyncio
async def test_advisor_refuses_untagged_result_before_sending_request(tmp_path, monkeypatch):
    from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript
    from elspeth.web.composer.audit import BufferingRecorder
    from tests.unit.web.composer.test_advisor_transcript_budget import _arguments, _owner, _transport

    event = {
        "event_id": "earlier-tool",
        "source": "persisted_session",
        "authorship": "tool",
        "role": "tool",
        "content": "EARLIER_DISPLAY_CANARY",
        "history_availability": "stored_projection_original_result_bytes_unavailable",
        "legacy_invocations": [{"tool_name": "list_sources", "result_canonical": "EARLIER_CANONICAL_CANARY"}],
    }
    transcript = AdvisorVisibleTranscript(
        request="Continue",
        binding="history",
        provider_json=json.dumps({"events": [event], "availability_gaps": []}),
        semantic_binding="history",
    )
    requests = _transport(monkeypatch)
    with pytest.raises(AuditIntegrityError, match=r"missing .*variant"):
        await _owner(tmp_path)._call_advisor_with_audit(_arguments(transcript), recorder=BufferingRecorder())
    assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["dispatch", "unwind", "settlement"])
@pytest.mark.parametrize("name", ["list_sources", "inspect_prompt_targets"], ids=["success", "refusal"])
async def test_invocation_only_writers_reload_with_result_variant(visible_writer, writer, name, tmp_path):
    from elspeth.web.sessions.composer_turn import _turn_audit_cohort_drafts
    from elspeth.web.sessions.engine import create_session_engine
    from elspeth.web.sessions.routes._helpers import _persist_tool_invocations, _persist_turn_audit_cohort
    from tests.unit.web.composer.test_operation_outcome_persistence import _web_dispatch

    service, session, _, holder = visible_writer
    context = holder["context"]
    _, invocation = await _web_dispatch(name, node_id="missing" if name == "inspect_prompt_targets" else None, session_id=str(session.id))
    assert invocation.admission is not None
    if writer == "dispatch":
        await _persist_tool_invocations(
            service, session.id, (invocation,), None, plugin_crash_pending=True, required_audit=True, session_operation_context=context
        )
    elif writer == "unwind":
        await _persist_turn_audit_cohort(
            service,
            session.id,
            (invocation,),
            (),
            tool_composition_state_id=None,
            llm_composition_state_id=None,
            plugin_crash_pending=True,
            required_audit=True,
            session_operation_context=context,
        )
    else:
        drafts, _ = _turn_audit_cohort_drafts(
            (invocation,),
            (),
            tool_composition_state_id=None,
            llm_composition_state_id=None,
            parent_assistant_id=None,
            session_operation_context=context,
        )
        await service.add_messages_atomic(session.id, drafts, writer_principal="compose_loop", session_operation_context=context)

    reader = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        with reader.connect() as connection:
            calls = connection.scalars(select(chat_messages_table.c.tool_calls).where(chat_messages_table.c.session_id == str(session.id)))
            (receipt,) = (item for group in calls for item in group or () if item["_kind"] == "audit")
    finally:
        reader.dispose()
    assert StoredToolInvocation.from_envelope(receipt).admission_reference == invocation.admission.reference
    await _assert_retained_invocation_reaches_hatch(service, session, context, name, success=name == "list_sources")


async def _assert_retained_invocation_reaches_hatch(service, session, context, name, *, success):
    rows, _ = await _history(service, session, context)
    current = rows[-1]
    (stored,) = (
        envelope["invocation"]
        for row in rows
        for envelope in row.tool_calls or ()
        if envelope["_kind"] == "audit" and envelope["invocation"]["tool_name"] == name
    )
    assert stored["result_variant"] == ToolResultVariant.COMPLETED.value
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(session.id), actor_user_id="alice", current_request_id=str(current.id), request=current.content, records=rows
    )
    transcript = AdvisorTranscriptOwner(request=current.content, history=history).snapshot()
    for projected in (project_advisor_transcript(transcript), project_hatch_transcript(transcript, frozenset())):
        (event,) = (event for event in json.loads(projected.provider_json)["events"] if event.get("tool_name") == name)
        assert event["content_ref"] == "legacy_invocations[0].result_canonical"
        (canonical,) = event["legacy_invocations"]
        assert "admission_" not in projected.provider_json
        assert canonical["result_variant"] == ToolResultVariant.COMPLETED.value
        assert json.loads(canonical["result_canonical"])["success"] is success


@pytest.mark.asyncio
@pytest.mark.parametrize("arg_error", [False, True], ids=["completed", "argument-error"])
async def test_planner_only_tool_outside_palette_lists_and_projects_stored_refusal(visible_writer, arg_error):
    from tests.unit.web.composer.test_operation_outcome_persistence import _web_dispatch

    service, session, _, holder = visible_writer
    context = holder["context"]
    name = "emit_pipeline_proposal"
    if arg_error:
        invocation = finish_arg_error(
            begin_dispatch("out-of-palette", name, {}, version_before=1, actor="composer"),
            error_class="ToolArgumentError",
            error_category=ToolArgumentErrorCategory.MODEL_VALIDATION,
            error_message="Tool arguments were rejected.",
            error_payload={"error": "Tool arguments were rejected."},
        )
        variant = ToolResultVariant.ARGUMENT_ERROR
    else:
        result, invocation = await _web_dispatch(name)
        assert result.success is False
        variant = ToolResultVariant.COMPLETED
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    # An argument error keeps its own value-free refusal; a completed call of a
    # tool without a redaction entry keeps the fixed text.
    if arg_error:
        expected = json.loads(content)
        assert expected["_redaction_status"] == "arg_error" and expected["error_category"] == "model_validation"
    else:
        expected = unknown_tool_response_redaction()
    assistant = await service.add_message(
        session.id,
        "assistant",
        "",
        writer_principal="compose_loop",
        tool_calls=[
            {
                "id": invocation.tool_call_id,
                "type": "function",
                "function": {"name": name, "arguments": envelope["invocation"]["arguments_canonical"]},
                "strict_sent": None,
                "wire_conformant": None,
            }
        ],
        session_operation_context=context,
    )
    stored = await service.add_message(
        session.id,
        "tool",
        content,
        writer_principal="compose_loop",
        tool_calls=[envelope],
        tool_call_id=invocation.tool_call_id,
        parent_assistant_id=assistant.id,
        session_operation_context=context,
    )
    current = await service.add_message(
        session.id, "user", "Continue", writer_principal="route_user_message", session_operation_context=context
    )
    rows = await service.get_messages(session.id, limit=None, include_private_evidence=False)
    stored_row = next(row for row in rows if row.id == stored.id)
    listed = _message_response(stored_row)
    assert listed.content == content
    (listed_envelope,) = listed.tool_calls
    assert json.loads(listed_envelope["invocation"]["result_canonical"]) == expected
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(session.id), actor_user_id="alice", current_request_id=str(current.id), request=current.content, records=rows
    )
    transcript = AdvisorTranscriptOwner(request=current.content, history=history).snapshot()
    for projected in (project_advisor_transcript(transcript), project_hatch_transcript(transcript, frozenset())):
        (event,) = (row for row in json.loads(projected.provider_json)["events"] if row["event_id"] == str(stored.id))
        (canonical,) = event["legacy_invocations"]
        assert event["tool_name"] == name
        assert canonical["result_variant"] == variant.value
        assert json.loads(canonical["result_canonical"]) == expected


@pytest.mark.asyncio
async def test_successful_sibling_in_failed_planner_batch_reaches_later_hatch(visible_writer, tmp_path, tool_context, monkeypatch):
    from elspeth.web.composer import pipeline_planner
    from elspeth.web.composer.audit import BufferingRecorder
    from elspeth.web.composer.planning_application import PlanningApplication
    from tests.unit.web.composer.test_llm_call_audit_summary import _PlannerAuditHost
    from tests.unit.web.composer.test_pipeline_planner import _custody, _plan, _response, _ScriptedCompletion

    success_recorded = threading.Event()
    original = pipeline_planner.execute_discovery_tool_with_context

    class Recorder(BufferingRecorder):
        def record(self, invocation):
            super().record(invocation)
            if invocation.tool_name == "list_sources":
                success_recorded.set()

    def discovery(name, *args, **kwargs):
        if name == "list_sinks":
            assert success_recorded.wait(5), "the successful dispatch must reach the recorder first"
            raise RuntimeError("discovery sibling failed")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(pipeline_planner, "execute_discovery_tool_with_context", discovery)
    service, session, authority, holder = visible_writer
    context = holder["context"]
    intent = "Select a source and sink."
    human = await service.add_message(session.id, "user", intent, writer_principal="route_user_message", session_operation_context=context)
    recorder = Recorder()
    with pytest.raises(RuntimeError, match="discovery sibling failed"):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=_ScriptedCompletion(_response(("list_sources", {}), ("list_sinks", {}))),
            recorder=recorder,
            intent=intent,
            originating_message=pipeline_planner.PlannerOriginatingMessage(
                session_id=str(session.id), message_id=str(human.id), user_id="alice", content=intent
            ),
            custody_config=replace(
                _custody(tmp_path), session_engine=service._engine, session_operation_context=context, session_operation_authority=authority
            ),
        )
    assert {item.tool_name: item.status.value for item in recorder.invocations} == {"list_sources": "success", "list_sinks": "plugin_crash"}
    await PlanningApplication._persist_pipeline_planner_audit(
        _PlannerAuditHost(service),
        session_id=session.id,
        current_state_id=None,
        llm_calls=recorder.llm_calls,
        planner_attempts=recorder.planner_attempts,
        invocations=recorder.invocations,
        withheld_replies=recorder.withheld_replies,
        private_candidates=recorder.private_candidates,
        session_operation_context=context,
        visible_tool_events=recorder.visible_tool_events,
    )
    await _assert_retained_invocation_reaches_hatch(service, session, context, "list_sources", success=True)


@pytest.mark.asyncio
async def test_actual_persist_reload_keeps_original_effective_and_long_selected_result(visible_writer):
    service, session, _authority, holder = visible_writer
    context = holder["context"]
    kwargs, original, effective, selected = _kwargs(session, context)
    outcome = await service.persist_compose_turn_async(**kwargs)
    rows, value = await _history(service, session, context)
    assistant, tool = value["events"][:2]
    call = assistant["tool_calls"][0]
    assert call["received_arguments"] == original and call["effective_arguments"] == effective
    assert tool["content"] == selected and "DURABLE_TAIL_CANARY" in tool["content"]
    assert tool["history_availability"] == "ordinary_visible_event_secret_redacted"
    assert str(rows[1].parent_assistant_id) == outcome.assistant_id
    assert rows[1].operation_id is None  # User-ingress provenance is not repurposed.
    assert rows[1].tool_calls[0]["parent_assistant_id"] == outcome.assistant_id
    assert rows[1].tool_calls[0]["operation_id"] == context.fence.operation_id
    assert not any(message.role in {"tool", "audit"} for message in _composer_chat_history(rows))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        "session_id",
        "operation_id",
        "operation_epoch",
        "tool_call_id",
        "tool_name",
        "display_arguments_hash",
        "display_result_hash",
        "payload_hash",
        "parent_assistant_id",
    ],
)
async def test_companion_mismatch_refuses_before_any_rows_are_written(visible_writer, field):
    service, session, _authority, holder = visible_writer
    kwargs, *_ = _kwargs(session, holder["context"])
    row = kwargs["redacted_tool_rows"][0]
    replacement = row.visible_event.operation_epoch + 1 if field == "operation_epoch" else "different-value"
    kwargs["redacted_tool_rows"] = (replace(row, visible_event=replace(row.visible_event, **{field: replacement})),)
    with pytest.raises(AuditIntegrityError):
        await service.persist_compose_turn_async(**kwargs)
    assert await service.get_messages(session.id, limit=None) == []


@pytest.mark.asyncio
async def test_visible_companion_rolls_back_with_its_actual_tool_cohort(visible_writer, monkeypatch):
    service, session, _authority, holder = visible_writer
    kwargs, *_ = _kwargs(session, holder["context"])
    insert = service._insert_chat_message

    def fail_sibling(conn, **arguments):
        if arguments["role"] == "audit":
            raise AuditIntegrityError("controlled sibling failure")
        return insert(conn, **arguments)

    monkeypatch.setattr(service, "_insert_chat_message", fail_sibling)
    with pytest.raises(AuditIntegrityError, match="controlled sibling"):
        await service.persist_compose_turn_async(**kwargs)
    assert await service.get_messages(session.id, limit=None) == []


def test_capture_redacts_a_maker_marked_value_in_declared_text_and_keeps_an_ordinary_identity():
    from tests.unit.web.composer.test_turn_effects import CONTEXT

    def capture(description: str) -> VisibleToolEvent:
        value = json.dumps({"patch": {"name": "12345678-1234-1234-1234-123456789012", "description": description}})
        return VisibleToolEvent.capture(
            context=CONTEXT,
            request_id="request",
            tool_call_id="call",
            tool_name="set_metadata",
            received_arguments=value,
            effective_arguments=value,
            selected_result=value,
            result_variant=ToolResultVariant.COMPLETED,
            display_arguments="{}",
            display_result="{}",
        )

    captured = capture("sk-" + "d" * 20 + "T3Bl" + "bkFJ" + "D" * 20)
    payload = json.loads(captured.payload_json)
    assert payload["availability_gaps"] == []
    expected = {"patch": {"name": "12345678-1234-1234-1234-123456789012", "description": "<redacted-sensitive:api_key>"}}
    for name in ("received_arguments", "effective_arguments", "selected_result"):
        assert json.loads(payload[name]) == expected
    assert captured.payload_hash == hashlib.sha256(captured.payload_json.encode()).hexdigest()


def test_retained_tool_text_finds_a_key_after_a_written_line_break() -> None:
    from elspeth.web.composer.visible_tool_event import _retained_text

    candidate = "gh" + "p_" + "aB3" * 12
    retained = json.dumps("ordinary line\n" + candidate)
    gaps: list[str] = []

    result = _retained_text("create_blob", "selected_result", retained, gaps)

    assert result is not None
    assert candidate not in result
    assert gaps == []


@pytest.mark.parametrize(
    ("inline_value", "recordable"),
    [
        ({"content": "INLINE_CUSTODY_PRIVATE_CANARY", "filename": "input.csv", "mime_type": "text/csv"}, True),
        ("INLINE_CUSTODY_PRIVATE_CANARY", True),
        (["INLINE_CUSTODY_PRIVATE_CANARY", {"nested": "INLINE_CUSTODY_PRIVATE_CANARY"}], True),
        ({"unknown": {"nested": "INLINE_CUSTODY_PRIVATE_CANARY"}}, True),
        ({"content": "bad\udc80INLINE_CUSTODY_PRIVATE_CANARY"}, False),
    ],
    ids=("valid", "string", "array", "unknown-fields", "surrogate"),
)
def test_capture_excludes_inline_custody_bytes_from_every_visible_tool_string(inline_value, recordable):
    from tests.unit.web.composer.test_turn_effects import CONTEXT

    authored = json.dumps({"source": {"inline_blob": inline_value}, "metadata": {"description": "KEEP_ORDINARY_CANARY"}})
    captured = VisibleToolEvent.capture(
        context=CONTEXT,
        request_id="request",
        tool_call_id="call",
        tool_name="set_pipeline",
        received_arguments=authored,
        effective_arguments=authored,
        selected_result=json.dumps({"data": {"pipeline": json.loads(authored)}}),
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result="{}",
    )
    assert "INLINE_CUSTODY_PRIVATE_CANARY" not in captured.payload_json
    payload = json.loads(captured.payload_json)
    if recordable:
        for name in ("received_arguments", "effective_arguments", "selected_result"):
            assert "KEEP_ORDINARY_CANARY" in payload[name]
    else:
        assert payload["received_arguments"] is payload["effective_arguments"] is None
        assert "INLINE_CUSTODY_PRIVATE_CANARY" not in payload["selected_result"]
        assert "KEEP_ORDINARY_CANARY" in payload["selected_result"]
        assert payload["availability_gaps"] == [
            "received_arguments_malformed_json",
            "effective_arguments_malformed_json",
        ]
    assert captured.payload_hash == hashlib.sha256(captured.payload_json.encode()).hexdigest()


@pytest.mark.parametrize(
    ("malformed", "repeated"),
    [
        ('{"source":{"inline_blob":"INLINE_CUSTODY_PRIVATE_CANARY"}', False),
        ('{"source":{"inline_blob":"INLINE_CUSTODY_PRIVATE_CANARY"},"source":{}}', True),
    ],
    ids=("invalid-json", "duplicate-keys"),
)
def test_capture_distinguishes_broken_json_from_repeated_names_without_losing_ordinary_other_tools(malformed, repeated):
    from tests.unit.web.composer.test_turn_effects import CONTEXT

    pipeline = VisibleToolEvent.capture(
        context=CONTEXT,
        request_id="request",
        tool_call_id="pipeline",
        tool_name="set_pipeline",
        received_arguments=malformed,
        effective_arguments=malformed,
        selected_result=malformed,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result="{}",
    )
    assert "INLINE_CUSTODY_PRIVATE_CANARY" not in pipeline.payload_json
    payload = json.loads(pipeline.payload_json)
    reason = "duplicate_keys" if repeated else "malformed_json"
    assert payload["received_arguments"] is payload["effective_arguments"] is payload["selected_result"] is None
    assert payload["availability_gaps"] == [
        f"received_arguments_{reason}",
        f"effective_arguments_{reason}",
        "selected_result_inline_custody_projection_unavailable",
    ]
    ordinary = json.dumps({"patch": {"description": "ordinary tool text"}})
    control = VisibleToolEvent.capture(
        context=CONTEXT,
        request_id="request",
        tool_call_id="ordinary",
        tool_name="set_metadata",
        received_arguments=ordinary,
        effective_arguments=ordinary,
        selected_result=ordinary,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result="{}",
    )
    assert json.loads(control.payload_json)["received_arguments"] == ordinary


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", ("received_arguments", "effective_arguments", "selected_result"))
async def test_historical_hash_valid_inline_evidence_is_private_readable_but_refused_publicly(visible_writer, slot):
    service, session, _authority, holder = visible_writer
    context = holder["context"]
    kwargs, *_ = _kwargs(session, context)
    authored = json.dumps({"source": {"inline_blob": {"content": "HISTORICAL_INLINE_PRIVATE_CANARY"}}})
    completed = _completed_display()
    display = json.dumps(completed)
    safe = VisibleToolEvent.capture(
        context=context,
        request_id="request",
        tool_call_id="visible-call",
        tool_name="set_pipeline",
        received_arguments=authored,
        effective_arguments=authored,
        selected_result=json.dumps(completed | {"data": json.loads(authored)}),
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result=display,
    )
    kwargs["redacted_assistant_tool_calls"] = (
        {
            "id": "visible-call",
            "type": "function",
            "function": {"name": "set_pipeline", "arguments": "{}"},
            "strict_sent": None,
            "wire_conformant": None,
        },
    )
    kwargs["redacted_tool_rows"] = (RedactedToolRow("visible-call", display, None, safe),)
    kwargs["private_tool_evidence"] = (
        build_private_tool_evidence(
            session_id=str(session.id),
            operation_id=context.fence.operation_id,
            operation_epoch=context.fence.operation_epoch,
            tool_call_id="visible-call",
            tool_name="set_pipeline",
            status="success",
            arguments_canonical=canonical_json(json.loads(authored)),
            result_canonical="{}",
        ),
    )
    await service.persist_compose_turn_async(**kwargs)
    public = await service.get_messages(session.id, limit=None, include_private_evidence=False)
    safe_row = next(row for row in public if row.role == "tool")
    assert "HISTORICAL_INLINE_PRIVATE_CANARY" not in _message_response(safe_row).model_dump_json()
    safe_envelope = safe_row.tool_calls[0]
    assert VisibleToolEvent.from_envelope(safe_envelope).payload_hash == safe.payload_hash

    # Corrupt a companion in storage while retaining a matching hash. The
    # public reader must refuse it without rewriting the original audit bytes.
    payload = json.loads(safe.payload_json)
    payload[slot] = authored
    legacy_json = json.dumps(payload)
    legacy = replace(
        safe,
        parent_assistant_id=str(safe_row.parent_assistant_id),
        payload_json=legacy_json,
        payload_hash=hashlib.sha256(legacy_json.encode()).hexdigest(),
    )
    legacy_envelope = legacy.to_envelope()
    with service._engine.begin() as conn:
        conn.execute(update(chat_messages_table).where(chat_messages_table.c.id == str(safe_row.id)).values(tool_calls=[legacy_envelope]))
    with pytest.raises(AuditIntegrityError, match="inline custody"):
        VisibleToolEvent.from_envelope(legacy_envelope)
    with pytest.raises(AuditIntegrityError, match="inline custody"):
        await service.get_messages(session.id, limit=None, include_private_evidence=False)
    private = await service.get_messages(session.id, limit=None)
    legacy_row = next(row for row in private if row.id == safe_row.id)
    assert legacy_row.tool_calls[0]["payload_json"] == legacy_json
    with pytest.raises(AuditIntegrityError, match="inline custody"):
        _message_response(legacy_row)
    with service._engine.connect() as conn:
        stored = conn.execute(select(chat_messages_table.c.tool_calls).where(chat_messages_table.c.id == str(safe_row.id))).scalar_one()
    assert stored == [legacy_envelope]


@pytest.mark.parametrize("name", ["set_pipeline", "emit_pipeline_proposal", "upsert_node", "patch_node_options"])
@pytest.mark.parametrize("tail", ['" first', '\\\\" first', "\\", ""])
def test_capture_preserves_json_quoting_in_all_three_retained_strings(name, tail):
    from tests.unit.web.composer.test_turn_effects import CONTEXT

    note = 'Read "https://user:SYNTHETIC_LOGIN_CANARY@db.test/' + tail

    def arguments(value):
        return {
            "set_pipeline": {"nodes": [], "metadata": {"name": "KEEP", "description": value}},
            "emit_pipeline_proposal": {"pipeline": {"nodes": [], "metadata": {"name": "KEEP", "description": value}}},
            "upsert_node": {
                "id": "KEEP",
                "node_type": "transform",
                "plugin": "llm",
                "input": "rows",
                "on_success": "output",
                "on_error": "discard",
                "options": {"model": value},
            },
            "patch_node_options": {"node_id": "KEEP", "patch": {"model": value}},
        }[name]

    authored = json.dumps(arguments(note))
    event = VisibleToolEvent.capture(
        context=CONTEXT,
        request_id="request",
        tool_call_id="call",
        tool_name=name,
        received_arguments=authored,
        effective_arguments=authored,
        selected_result=authored,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result="{}",
    )
    payload = json.loads(event.payload_json)
    assert payload["availability_gaps"] == []
    expected = 'Read "<redacted-sensitive:credential_url>' + tail
    for slot in ("received_arguments", "effective_arguments", "selected_result"):
        assert json.loads(payload[slot]) == arguments(expected)
    assert "SYNTHETIC_LOGIN_CANARY" not in event.payload_json
    assert VisibleToolEvent.from_envelope(event.to_envelope()) == event


@pytest.mark.parametrize("ending", ["", "\\", "\\\\", '" next', '\\" next'])
def test_capture_preserves_nested_json_around_both_redacted_addresses(ending: str) -> None:
    from tests.unit.web.composer.test_turn_effects import CONTEXT

    inner = {
        "first": "https://alice:FIRST_LOGIN_CANARY@one.test/path" + ending,
        "second": "http://bob:SECOND_LOGIN_CANARY@two.test/" + ending,
        "ordinary": "KEEP",
    }
    authored = json.dumps({"patch": {"name": "KEEP", "description": json.dumps({"inner": json.dumps(inner)})}})
    event = VisibleToolEvent.capture(
        context=CONTEXT,
        request_id="request",
        tool_call_id="call",
        tool_name="set_metadata",
        received_arguments=authored,
        effective_arguments=authored,
        selected_result=authored,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result="{}",
    )
    assert "FIRST_LOGIN_CANARY" not in event.payload_json
    assert "SECOND_LOGIN_CANARY" not in event.payload_json
    payload = json.loads(event.payload_json)
    assert payload["availability_gaps"] == []
    expected = "<redacted-sensitive:credential_url>" + ending
    for slot in ("received_arguments", "effective_arguments", "selected_result"):
        outer = json.loads(payload[slot])
        middle = json.loads(outer["patch"]["description"])
        assert json.loads(middle["inner"]) == {"first": expected, "second": expected, "ordinary": "KEEP"}
    assert VisibleToolEvent.from_envelope(event.to_envelope()) == event


def test_pipeline_capture_whose_redaction_breaks_the_json_records_explicit_gaps_and_roundtrips():
    from tests.unit.web.composer.test_turn_effects import CONTEXT

    authored = json.dumps(
        {
            "source": {"inline_blob": {"content": "PRIVATE_INLINE_CANARY"}},
            "ordinary": "KEEP",
            # Redaction produces duplicate JSON keys. No value can be chosen.
            "options": {"https://user:SYNTHETIC_LOGIN_CANARY@db.test/": 1, "https://user:second@db.test/": 2},
        },
        separators=(",", ":"),
    )
    event = VisibleToolEvent.capture(
        context=CONTEXT,
        request_id="request",
        tool_call_id="call",
        tool_name="set_pipeline",
        received_arguments=authored,
        effective_arguments=authored,
        selected_result=authored,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result="{}",
    )
    payload = json.loads(event.payload_json)
    for slot in ("received_arguments", "effective_arguments", "selected_result"):
        assert payload[slot] is None
        assert slot + "_credential_redaction_invalid_json" in payload["availability_gaps"]
    assert "PRIVATE_INLINE_CANARY" not in event.payload_json
    assert "SYNTHETIC_LOGIN_CANARY" not in event.payload_json
    assert VisibleToolEvent.from_envelope(event.to_envelope()) == event


@pytest.mark.parametrize("slot", ("received_arguments", "effective_arguments", "selected_result"))
def test_stored_outer_duplicate_fields_cannot_hide_inline_custody_bytes(slot):
    from tests.unit.web.composer.test_turn_effects import CONTEXT

    safe = VisibleToolEvent.capture(
        context=CONTEXT,
        request_id="request",
        tool_call_id="call",
        tool_name="set_pipeline",
        received_arguments="{}",
        effective_arguments="{}",
        selected_result="{}",
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result="{}",
    )
    unsafe = json.dumps({"source": {"inline_blob": {"content": "HIDDEN_PRIVATE_CANARY"}}})
    payload = "{" + json.dumps(slot) + ":" + json.dumps(unsafe) + "," + safe.payload_json[1:]
    legacy = replace(safe, payload_json=payload, payload_hash=hashlib.sha256(payload.encode()).hexdigest())
    with pytest.raises(AuditIntegrityError, match="stored payload"):
        VisibleToolEvent.from_envelope(legacy.to_envelope())


@pytest.mark.parametrize(
    "body",
    [
        "{",
        '{"received_arguments":"\\udc80","effective_arguments":null,"selected_result":null,"availability_gaps":[],'
        '"result_variant":"completed","display_result_variant":"completed"}',
        '{"received_arguments":"\udc80","effective_arguments":null,"selected_result":null,"availability_gaps":[],'
        '"result_variant":"completed","display_result_variant":"completed"}',
    ],
)
def test_stored_outer_parse_and_unicode_failures_raise_audit_integrity_error(body):
    from tests.unit.web.composer.test_turn_effects import CONTEXT

    safe = VisibleToolEvent.capture(
        context=CONTEXT,
        request_id="request",
        tool_call_id="call",
        tool_name="set_pipeline",
        received_arguments="{}",
        effective_arguments="{}",
        selected_result="{}",
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result="{}",
    )
    corrupted = replace(safe, payload_json=body, payload_hash=hashlib.sha256(body.encode(errors="surrogatepass")).hexdigest())
    with pytest.raises(AuditIntegrityError, match="stored payload"):
        VisibleToolEvent.from_envelope(corrupted.to_envelope())


def test_capture_roundtrips_large_aggregate_without_omitting_any_ordinary_slot():
    from tests.unit.web.composer.test_turn_effects import CONTEXT

    original = json.dumps({"patch": {"description": "a" * 400_000}})
    event = VisibleToolEvent.capture(
        context=CONTEXT,
        request_id="request",
        tool_call_id="call",
        tool_name="set_metadata",
        received_arguments=original,
        effective_arguments=original,
        selected_result=original,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result="{}",
    )
    assert len(event.payload_json.encode()) > 1024 * 1024
    restored = VisibleToolEvent.from_envelope(event.to_envelope())
    payload = json.loads(restored.payload_json)
    assert payload["availability_gaps"] == []
    for slot in ("received_arguments", "effective_arguments", "selected_result"):
        assert payload[slot] == original


@pytest.mark.asyncio
async def test_actual_fork_retains_source_binding_as_explicit_gap_not_child_authority(visible_writer):
    from tests.unit.web.sessions.test_fork import _fork_session

    service, session, authority, holder = visible_writer
    context = holder["context"]
    kwargs, *_ = _kwargs(session, context)
    await service.persist_compose_turn_async(**kwargs)
    target = await service.add_message(
        session.id, "user", "Fork from here", writer_principal="route_user_message", session_operation_context=context
    )
    authority.release(context)
    holder["context"] = None
    child, rows, _state = await _fork_session(
        service,
        source_session_id=session.id,
        fork_message_id=target.id,
        new_message_content="Continue copied draft",
        user_id="alice",
        auth_provider_type="local",
    )
    current = rows[-1]
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(child.id),
        actor_user_id="alice",
        current_request_id=str(current.id),
        request=current.content,
        records=rows,
    )
    snapshot = AdvisorTranscriptOwner(request=current.content, history=history).snapshot()
    for projected in (project_advisor_transcript(snapshot), project_hatch_transcript(snapshot, frozenset())):
        (event,) = (event for event in json.loads(projected.provider_json)["events"] if event["role"] == "tool")
        assert event["visible_event_availability"] == "unavailable_original_session_or_operation_binding"
        assert event["display_variant"] == ToolResultVariant.COMPLETED.value
        assert event["tool_name"] == "create_blob"
        assert event["content"] == json.dumps(_completed_display())
        assert "DURABLE_TAIL_CANARY" not in projected.provider_json


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence", ["selected", "display", "writer-gap", "absent"], ids=["same-session", "display-only", "writer-gap", "absent"]
)
async def test_same_session_companion_supplies_projection_fields(visible_writer, evidence):
    service, session, _, holder = visible_writer
    context = holder["context"]
    kwargs, _, _, selected = _kwargs(session, context, retain_selected=evidence != "display")
    await service.persist_compose_turn_async(**kwargs)
    current = await service.add_message(
        session.id, "user", "Continue", writer_principal="route_user_message", session_operation_context=context
    )
    rows = await service.get_messages(session.id, limit=None, include_private_evidence=False)
    if evidence == "writer-gap":
        # Model the stored writer-gap branch with neither row attesting to compose-loop custody.
        rows = [replace(row, writer_principal="session_fork") if row.role in {"assistant", "tool"} else row for row in rows]
    elif evidence == "absent":
        rows = [replace(row, tool_calls=None) if row.role == "tool" else row for row in rows]
        with pytest.raises(AuditIntegrityError, match="unsupported provenance"):
            AdvisorTranscriptHistory.from_records(
                session_id=str(session.id), actor_user_id="alice", current_request_id=str(current.id), request=current.content, records=rows
            )
        return
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(session.id), actor_user_id="alice", current_request_id=str(current.id), request=current.content, records=rows
    )
    snapshot = AdvisorTranscriptOwner(request=current.content, history=history).snapshot()
    for projected in (project_advisor_transcript(snapshot), project_hatch_transcript(snapshot, frozenset())):
        (event,) = (event for event in json.loads(projected.provider_json)["events"] if event["role"] == "tool")
        assert event["tool_name"] == "create_blob"
        assert event["display_variant"] == ToolResultVariant.COMPLETED.value
        if evidence == "selected":
            assert event["selected_variant"] == ToolResultVariant.COMPLETED.value
            assert event["content"] == selected
        else:
            assert "selected_variant" not in event
            assert event["content"] == json.dumps(_completed_display())
            if evidence == "writer-gap":
                assert event["visible_event_availability"] == "unavailable_writer_custody"


@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [False, True], ids=["inventory", "compact-schema"])
async def test_actual_planner_tools_and_public_call_gaps_survive_joined_cohort_reload(visible_writer, tmp_path, tool_context, compact):
    from elspeth.web.composer.audit import BufferingRecorder
    from elspeth.web.composer.hint_projection import project_hatch_transcript
    from elspeth.web.composer.pipeline_planner import PlannerOriginatingMessage
    from elspeth.web.composer.planning_application import PlanningApplication
    from elspeth.web.composer.turn_effects import TurnEvidence
    from tests.unit.web.composer.test_llm_call_audit_summary import _PlannerAuditHost
    from tests.unit.web.composer.test_pipeline_planner import (
        _custody,
        _empty_state,
        _inline_pipeline,
        _invalid_pipeline,
        _plan,
        _response_with_call_id,
        _ScriptedCompletion,
    )

    service, session, authority, holder = visible_writer
    context = holder["context"]
    intent = "Build a generic inline pipeline."
    human = await service.add_message(session.id, "user", intent, writer_principal="route_user_message", session_operation_context=context)
    recorder = BufferingRecorder()
    completion = _ScriptedCompletion(
        _response_with_call_id("discover-schema", "get_plugin_schema", {"plugin_type": "source", "name": "csv"})
        if compact
        else _response_with_call_id("discover-sources", "list_sources", {}),
        _response_with_call_id("initial-proposal", "emit_pipeline_proposal", {"pipeline": _inline_pipeline(tmp_path)}),
    )
    await _plan(
        tmp_path=tmp_path,
        tool_context=tool_context,
        completion=completion,
        recorder=recorder,
        intent=intent,
        originating_message=PlannerOriginatingMessage(
            session_id=str(session.id), message_id=str(human.id), user_id="alice", content=intent
        ),
        custody_config=replace(
            _custody(tmp_path), session_engine=service._engine, session_operation_context=context, session_operation_authority=authority
        ),
    )
    assert len(recorder.visible_tool_events) == 1
    invocation, companion = recorder.visible_tool_events[0]
    assert invocation is recorder.invocations[0]
    await PlanningApplication._persist_pipeline_planner_audit(
        _PlannerAuditHost(service),
        session_id=session.id,
        current_state_id=None,
        llm_calls=recorder.llm_calls,
        planner_attempts=recorder.planner_attempts,
        invocations=recorder.invocations,
        withheld_replies=recorder.withheld_replies,
        private_candidates=recorder.private_candidates,
        session_operation_context=context,
        visible_tool_events=recorder.visible_tool_events,
    )
    rows, value = await _history(service, session, context)
    tools = [event for event in value["events"] if event.get("history_availability") == "ordinary_visible_event_secret_redacted"]
    assert len(tools) == 1
    restored = tools[0]
    assert restored["content"] == json.loads(companion.payload_json)["selected_result"]
    assert restored["legacy_invocations"][0]["received_arguments"] == json.loads(companion.payload_json)["received_arguments"]
    gaps = [event["visible_response_coverage_gap"] for event in value["events"] if "visible_response_coverage_gap" in event]
    assert len(gaps) == len(recorder.llm_calls) == 2
    assert {gap["provider_call_id"] for gap in gaps} == {call.call_id for call in recorder.llm_calls}
    assert all(gap["operation_provenance"] == "write_time_COMPOSE_attested" for gap in gaps)
    assert all("no response bytes" in gap["reason"] for gap in gaps)
    assert all(message.role not in {"tool", "audit"} for message in _composer_chat_history(rows))

    request = rows[-1]
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(session.id), actor_user_id="alice", current_request_id=str(request.id), request=request.content, records=rows
    )
    snapshot = AdvisorTranscriptOwner(request=request.content, history=history).snapshot()
    (filtered,) = (
        event
        for event in json.loads(project_hatch_transcript(snapshot, frozenset()).provider_json)["events"]
        if "legacy_invocations" in event
    )
    data = json.loads(filtered["content"])["data"]
    stored_data = json.loads(restored["content"])["data"]
    if compact:
        assert data["composer_hints"]
        assert data["composer_hints"] == [hint["text"] for hint in stored_data["composer_hints"] if not hint["requires_tools"]]
    else:
        assert data == stored_data
        assert any(card["name"] == "csv" for card in data["available"])
        assert all("composer_hints" not in card for card in data["available"])
    assert filtered["legacy_invocations"][0]["result_hash"] == restored["legacy_invocations"][0]["result_hash"]
    evidence = TurnEvidence(
        session_id=str(session.id),
        session_operation_context=context,
        request_id=str(request.id),
        request=request.content,
        initial_state_id=None,
        initial_state=_empty_state(),
        actor_user_id="alice",
        advisor_history=history,
    )
    retry = _ScriptedCompletion(
        _response_with_call_id("invalid-proposal", "emit_pipeline_proposal", {"pipeline": _invalid_pipeline(tmp_path)}),
        _response_with_call_id("repaired-proposal", "emit_pipeline_proposal", {"pipeline": _inline_pipeline(tmp_path)}),
    )
    await _plan(
        tmp_path=tmp_path,
        tool_context=tool_context,
        completion=retry,
        intent=request.content,
        originating_message=PlannerOriginatingMessage(
            session_id=str(session.id), message_id=str(request.id), user_id="alice", content=request.content
        ),
        custody_config=replace(
            _custody(tmp_path), session_engine=service._engine, session_operation_context=context, session_operation_authority=authority
        ),
        turn_evidence=evidence,
        repair_budget=0,
        model_overrides={"escape_hatch_model": "openrouter/advisor-under-test", "escape_hatch_provider": "openrouter"},
    )
    assert retry.requests[1]["model"] == "openrouter/advisor-under-test"
    assert restored["selected_variant"] == ("planner_schema" if compact else "completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", [None, "operation", "public_hash", "call_id", "role", "writer", "proposal"])
async def test_public_response_gap_has_actual_fence_and_call_binding(visible_writer, violation):
    from elspeth.web.composer.audit import llm_call_audit_envelope
    from elspeth.web.composer.visible_tool_event import visible_response_gap
    from elspeth.web.sessions._persist_payload import AuditMessageDraft
    from tests.unit.web.composer.test_llm_call_audit_summary import _call

    service, session, authority, holder = visible_writer
    context = holder["context"]
    call = replace(_call(finish_reason="length"), call_id=str(uuid4()))
    public = llm_call_audit_envelope(call)
    gap = visible_response_gap(call, context, public)
    role, writer = "audit", "compose_loop"
    if violation == "operation":
        gap["operation_id"] = "another-operation"
    elif violation == "public_hash":
        gap["public_call_hash"] = "0" * 64
    elif violation == "call_id":
        gap["provider_call_id"] = "another-call"
    elif violation == "role":
        role = "system"
    elif violation == "writer":
        writer = "route_user_message"
    elif violation == "proposal":
        authority.release(context)
        context = authority.acquire(
            session_id=session.id, operation_kind=SessionOperationKind.PROPOSAL, owner_instance_id="owner", lease_seconds=300
        )
        holder["context"] = context
    draft = AuditMessageDraft(role=role, content="Public call result recorded.", tool_calls=(public, gap))

    async def write():
        await service.add_messages_atomic(
            session.id, (draft,), writer_principal=writer, session_operation_context=context, session_operation_kind=context.operation_kind
        )

    if violation is not None:
        with pytest.raises(AuditIntegrityError):
            await write()
        assert await service.get_messages(session.id, limit=None) == []
    else:
        await write()
        _rows, value = await _history(service, session, context)
        event = value["events"][0]
        assert event["visible_response_coverage_gap"]["provider_call_id"] == call.call_id
        assert event["visible_response_coverage_gap"]["status"] == "success"
        assert "thinking" not in event and "tool_calls" not in event
