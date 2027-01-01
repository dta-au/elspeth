"""Visible chronology is review evidence, never provider protocol or authority."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.composer_messages import (
    AssistantMessage,
    ComposerMessage,
    SystemMessage,
    ToolCallRecord,
    ToolResultMessage,
    UserMessage,
)
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.prompt_guard import PromptGuardContentPart
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptHistory, AdvisorTranscriptOwner
from elspeth.web.composer.audit import llm_call_audit_envelope
from elspeth.web.composer.hint_projection import project_hatch_transcript
from elspeth.web.composer.provider_thinking import attach_provider_thinking
from elspeth.web.composer.redaction import redact_arg_error_response, redact_failure_response, redact_tool_call_response
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.tool_batch import _BatchAssistant
from elspeth.web.composer.tools._generation_schema_response import PLUGIN_SCHEMA_RESPONSE_CONTRACT
from elspeth.web.composer.visible_tool_event import VisibleToolEvent, validate_visible_response_gap, visible_response_gap
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.sessions.protocol import ChatMessageRecord
from elspeth.web.validation import _redact_sensitive_content
from tests.helpers.proposal_admission import stored_admission
from tests.helpers.session_fences import make_compose_context
from tests.unit.web.composer.test_llm_call_audit_summary import _call

_CURRENT_INVOCATION_FIELDS = {
    "error_class": None,
    "error_message": None,
    "started_at": "2026-05-04T00:00:00+00:00",
    "finished_at": "2026-05-04T00:00:00+00:00",
    "latency_ms": 0,
    "actor": "test",
    "cache_hit": False,
    "error_category": None,
    "strict_sent": None,
    "wire_conformant": None,
}


def _admission_fields(invocation: dict) -> dict:
    return {**invocation, **stored_admission(invocation["tool_name"])}


def _row(session, role, content, *, writer="compose_loop", **kwargs):
    return ChatMessageRecord(
        id=uuid4(),
        session_id=session,
        role=role,
        content=content,
        created_at=datetime.now(UTC),
        writer_principal=writer,
        **kwargs,
    )


def test_authenticated_history_preserves_repeated_humans_and_current_request_reference():
    sid = uuid4()
    first = _row(sid, "user", "Same requirement", writer="route_user_message", sequence_no=1)
    second = _row(sid, "user", "Same requirement", writer="route_user_message", sequence_no=2)
    current = _row(sid, "user", "Complete current request", writer="route_user_message", sequence_no=3)
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(sid),
        actor_user_id="actor",
        current_request_id=str(current.id),
        request=current.content,
        records=(first, second, current),
    )
    owner = AdvisorTranscriptOwner(request=current.content, history=history)
    value = json.loads(owner.snapshot().provider_json)
    assert [event["event_id"] for event in value["events"]] == [str(first.id), str(second.id), str(current.id)]
    assert [event["content"] for event in value["events"][:2]] == [first.content, second.content]
    assert value["events"][2]["content_ref"] == "complete_original_user_request_section"
    assert "content" not in value["events"][2]
    with pytest.raises(AuditIntegrityError):
        history.validate_for(session_id=str(uuid4()), actor_user_id="actor", request_id=str(current.id), request=current.content)
    assert owner.covers_prior_requests([first.content, second.content])
    assert not owner.covers_prior_requests([first.content, second.content, first.content])
    assert not owner.covers_prior_requests(["A distinct caller-owned amendment"])
    assert not AdvisorTranscriptOwner(request=current.content).covers_prior_requests([first.content])


def test_current_events_keep_original_args_linked_to_backend_finalization_and_deleted_notices():
    owner = AdvisorTranscriptOwner(request="Build the requested draft")
    messages: list[ComposerMessage] = [SystemMessage("STATIC_SKILL_CANARY"), UserMessage("CATALOG_CANARY")]
    owner.begin_messages(messages)
    received = '{ "patch": {"name": "authored"} }'
    assistant = attach_provider_thinking(
        AssistantMessage(content="A visible explanation", tool_calls=(ToolCallRecord("call-1", "set_metadata", received),)),
        [{"type": "thinking", "thinking": "HIDDEN_CANARY", "signature": "opaque"}],
    )
    messages.append(assistant)
    owner.observe_messages(messages)
    effective = '{"patch":{"name":"authored","description":"backend-added"}}'
    active = _BatchAssistant(len(messages) - 1, assistant, owner)
    updated = active.edit_call(messages, call_index=0, tool_call_id="call-1", tool_name="set_metadata", encoded=effective)
    assert updated.message.thinking is assistant.thinking
    notice = UserMessage("Visible backend notice")
    messages.append(notice)
    owner.observe_messages(messages)
    messages.remove(notice)
    owner.observe_messages(messages)
    snapshot = owner.snapshot()
    value = json.loads(snapshot.provider_json)
    call = value["events"][0]["tool_calls"][0]
    assert call["received_arguments"] == received
    assert call["effective_arguments"] == effective
    assert call["argument_provenance"] == "provider_received_then_backend_finalized"
    assert value["events"][1]["content"] == notice.content
    assert "STATIC_SKILL_CANARY" not in snapshot.provider_json and "CATALOG_CANARY" not in snapshot.provider_json
    assert "HIDDEN_CANARY" not in snapshot.provider_json


def test_interleaved_argument_edits_keep_each_receipt_and_latest_effective_value() -> None:
    owner = AdvisorTranscriptOwner(request="Edit the draft")
    first = ToolCallRecord("first", "set_metadata", '{ "patch": {} }')
    second = ToolCallRecord("second", "set_metadata", '{"patch":{"name":"initial"}}')
    assistant = AssistantMessage(content="Editing", tool_calls=(first, second))
    owner.record_provider_reply(
        provider_call_id="physical",
        message={
            "role": "assistant",
            "content": assistant.content,
            "tool_calls": [
                {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
                for call in (first, second)
            ],
        },
    )
    messages: list[ComposerMessage] = [assistant]
    owner.observe_messages(messages)
    active = _BatchAssistant(0, assistant, owner)
    interim = '{"patch":{"name":"interim"}}'
    sibling = '{"patch":{"name":"sibling"}}'
    final = '{"patch":{"name":"final"}}'
    for index, call, encoded in ((0, first, interim), (1, second, sibling), (0, first, final)):
        active = active.edit_call(messages, call_index=index, tool_call_id=call.id, tool_name=call.name, encoded=encoded)
        owner.observe_messages(messages)
        assert owner.current_tool_strings(call.id, call.name) == (call.arguments, encoded, None, None)

    (event,) = json.loads(owner.snapshot().provider_json)["events"]
    assert event["event_id"] == "provider:physical"
    for visible, original, effective in zip(event["tool_calls"], (first, second), (final, sibling), strict=True):
        assert visible["tool_call_id"] == original.id
        assert visible["received_arguments"] == original.arguments
        assert visible["effective_arguments"] == effective
        assert "effective_arguments_ref" not in visible
        assert visible["argument_provenance"] == "provider_received_then_backend_finalized"
        assert owner.current_tool_strings(original.id, original.name) == (original.arguments, effective, None, None)


@pytest.mark.parametrize(
    ("received", "marker"),
    [
        ('{"patch":{"description":"MADE_UP"', "received_arguments_malformed_json"),
        ('{"patch":{"description":"MADE_UP","description":"second"}}', "received_arguments_duplicate_keys"),
        ('{"patch":{"description":' + "[" * 70 + '"MADE_UP"' + "]" * 70 + "}}", "received_arguments_malformed_json"),
    ],
    ids=["broken", "repeated-name", "deep"],
)
def test_a_model_argument_gap_does_not_block_the_advisor_from_reading_its_correction(received: str, marker: str) -> None:
    corrected = '{"patch":{"description":"Corrected"}}'
    owner = AdvisorTranscriptOwner(request="Edit the draft")
    owner.record_provider_reply(
        provider_call_id="physical",
        message={
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call", "type": "function", "function": {"name": "set_metadata", "arguments": received}}],
        },
    )
    owner.observe_messages([AssistantMessage(content=None, tool_calls=(ToolCallRecord("call", "set_metadata", corrected),))])

    (event,) = json.loads(owner.snapshot().provider_json)["events"]
    call = event["tool_calls"][0]
    assert "MADE_UP" not in json.dumps(call)
    assert marker in json.dumps(call)
    assert call["effective_arguments"] == corrected


def _tool_result(call_id: str, content: str, origin: ToolResultOrigin) -> ToolResultMessage:
    return ToolResultMessage(call_id, content, (PromptGuardContentPart(content),), origin)


def test_transcript_redacts_secrets_and_losslessly_guards_long_tail_and_nested_json():
    owner = AdvisorTranscriptOwner(request="Current")
    owner.begin_messages([])
    body = "Read these supplied rules. " * 1700 + "TAIL_REQUIREMENT_CANARY"
    owner.observe_messages([_tool_result("read-1", json.dumps({"content": body}), _READ_ORIGIN)])
    secret = "sk-" + "z" * 20 + "T3Bl" + "bkFJ" + "Z" * 20
    owner.observe_messages([AssistantMessage("Visible " + secret)])
    snapshot = owner.snapshot()
    assert secret not in snapshot.provider_json
    assert "TAIL_REQUIREMENT_CANARY" in snapshot.provider_json
    parts = snapshot.untrusted_content_parts()
    assert "".join(part.text for part in parts) == snapshot.provider_json
    assert all(
        part.trust is None and len(part.inspection_text if part.inspection_text is not None else part.text) < 10000 for part in parts
    )
    assert "TAIL_REQUIREMENT_CANARY" in "".join(part.inspection_text or part.text for part in parts)
    before = snapshot.binding
    owner.observe_messages([AssistantMessage("A new visible event")])
    assert owner.snapshot().binding != before


def test_text_redaction_hides_a_key_under_any_name_and_keeps_an_ordinary_identity():
    from elspeth.web.composer.advisor_transcript import _redact_text

    secret = "sk-" + "t" * 20 + "T3Bl" + "bkFJ" + "T" * 20
    assert "t" * 20 not in _redact_text(json.dumps({"api_key": secret}))
    digit_identity = "12345678-1234-1234-1234-123456789012"
    for key in ("blob_id", "ordinary_key"):
        value = json.dumps({key: digit_identity})
        assert _redact_text(value) == _redact_sensitive_content(value) == value
        assert "t" * 20 not in _redact_text(json.dumps({key: secret}))
    ordinary = '{ "safe": "ordinary visible value" }'
    assert _redact_text(ordinary) == ordinary


def test_text_redaction_finds_a_key_after_a_written_line_break() -> None:
    from elspeth.web.composer.advisor_transcript import _redact_text

    candidate = "gh" + "p_" + "aB3" * 12
    retained = json.dumps("ordinary line\n" + candidate)

    assert candidate not in _redact_text(retained)


def test_cross_session_rows_and_forged_current_human_are_refused():
    sid = uuid4()
    current = _row(sid, "user", "Current", writer="compose_loop")
    with pytest.raises(AuditIntegrityError):
        AdvisorTranscriptHistory.from_records(
            session_id=str(sid),
            actor_user_id="actor",
            current_request_id=str(current.id),
            request=current.content,
            records=(current,),
        )
    human = _row(sid, "user", "Current", writer="route_user_message")
    with pytest.raises(AuditIntegrityError):
        AdvisorTranscriptHistory.from_records(
            session_id=str(sid),
            actor_user_id="actor",
            current_request_id=str(human.id),
            request=human.content,
            records=(_row(uuid4(), "assistant", "Other session"), human),
        )


_READ_ORIGIN = ToolResultOrigin("get_blob_content", ToolResultVariant.COMPLETED)
_STATE_ORIGIN = ToolResultOrigin("get_pipeline_state", ToolResultVariant.COMPLETED)


def _read_history(*, offset=0, end=None, session_id=None, omit_companion=False, body_suffix=""):
    sid = session_id or uuid4()
    # Keep the fixture selector stable through the visible event's PII redaction.
    blob = "abcdefab-cdef-4abc-8def-abcdefabcdef"
    context = make_compose_context(sid)
    operation = UUID(context.fence.operation_id)
    text = "Generic normative instructions. " * 1000 + "REFERENCE_TAIL_CANARY" + body_suffix
    raw = text.encode()
    digest = hashlib.sha256(raw).hexdigest()
    end = len(text) if end is None else end
    arguments = json.dumps({"blob_id": blob, "expected_content_hash": digest, "offset_chars": offset})
    assistant = _row(
        sid,
        "assistant",
        "",
        sequence_no=1,
        operation_id=operation,
        tool_calls=[
            {
                "id": "read-call",
                "type": "function",
                "strict_sent": None,
                "wire_conformant": None,
                "function": {
                    "name": "get_blob_content",
                    "arguments": arguments,
                },
            }
        ],
    )
    result = {
        "success": True,
        "version": 1,
        "affected_nodes": [],
        "data": {
            "blob_id": blob,
            "filename": "example.txt",
            "mime_type": "text/plain",
            "content": text[offset:end],
            "content_hash": digest,
            "size_bytes": len(raw),
            "total_chars": len(text),
            "start_char": offset,
            "end_char": end,
            "next_offset_chars": end if end < len(text) else None,
            "truncated": end < len(text),
            "created_by": "user",
            "creation_modality": "verbatim",
        },
    }
    content = json.dumps(redact_tool_call_response("get_blob_content", result, telemetry=NoopRedactionTelemetry()))
    visible = VisibleToolEvent.capture(
        context=context,
        request_id=None,
        tool_call_id="read-call",
        tool_name="get_blob_content",
        received_arguments=arguments,
        effective_arguments=arguments,
        selected_result=None,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments=arguments,
        display_result=content,
    ).with_parent(str(assistant.id))
    tool_calls = None if omit_companion else [visible.to_envelope()]
    tool = _row(
        sid,
        "tool",
        content,
        sequence_no=2,
        tool_call_id="read-call",
        parent_assistant_id=assistant.id,
        operation_id=operation,
        tool_calls=tool_calls,
    )
    current = _row(sid, "user", "Continue", writer="route_user_message", sequence_no=3)
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(sid),
        actor_user_id="actor",
        current_request_id=str(current.id),
        request=current.content,
        records=(assistant, tool, current),
    )
    metadata = {
        "id": blob,
        "session_id": str(sid),
        "status": "ready",
        "size_bytes": len(raw),
        "content_hash": digest,
        "created_by": "user",
        "creation_modality": "verbatim",
    }
    return history, metadata, raw, text


def test_stored_read_without_its_visible_companion_is_refused_at_hydration():
    with pytest.raises(AuditIntegrityError, match="unsupported provenance"):
        _read_history(omit_companion=True)


@pytest.mark.parametrize("representation", ["selected", "canonical"])
@pytest.mark.parametrize("variant", ["missing", "invalid"])
def test_historical_recovery_requires_read_variant(representation, variant):
    history, metadata, raw, _ = _read_history()
    events = json.loads(history.events_json)
    event = events[1]
    del event["display_variant"]
    if representation == "canonical":
        call = events[0]["tool_calls"][0]
        result_record = {
            "tool_name": call["tool_name"],
            "arguments_canonical": call["effective_arguments"],
            "result_canonical": event.pop("content"),
            "status": "success",
        }
        event["legacy_invocations"] = [result_record]
    else:
        result_record = event
    if variant == "invalid":
        result_record["result_variant" if representation == "canonical" else "display_variant"] = "unknown"
    history = replace(history, events_json=json.dumps(events))
    calls = []
    owner = AdvisorTranscriptOwner(request="Continue", history=history, blob_reader=lambda blob: calls.append(blob) or (metadata, raw))
    if variant == "invalid":
        with pytest.raises(AuditIntegrityError, match="invalid stored result variant"):
            owner.snapshot()
        assert not calls
    else:
        with pytest.raises(AuditIntegrityError, match="lacks its result variant"):
            owner.snapshot()
        assert not calls


@pytest.mark.parametrize("case", ["valid", "partial", "stale", "missing", "wrong_origin", "credential"])
def test_rehydrate_only_actual_recorded_read_under_current_custody(case):
    if case == "partial":
        history, metadata, raw, text = _read_history(offset=17, end=73)
    elif case == "credential":
        history, metadata, raw, text = _read_history(body_suffix=" sk-" + "x" * 20 + "T3Bl" + "bkFJ" + "X" * 20)
    else:
        history, metadata, raw, text = _read_history()
    calls = []

    def reader(blob_id):
        calls.append(blob_id)
        assert blob_id == metadata["id"]  # parent argument, never result's redacted selector
        if case == "missing":
            return None
        if case == "stale":
            return metadata | {"content_hash": "a" * 64}, raw
        if case == "wrong_origin":
            return metadata | {"created_by": "llm"}, raw
        return metadata, raw

    owner = AdvisorTranscriptOwner(request="Continue", history=history, blob_reader=reader)
    snapshot = owner.snapshot()
    event = json.loads(snapshot.provider_json)["events"][1]
    if case in {"valid", "partial"}:
        assert event["recovered_read"]["content"] == (text[17:73] if case == "partial" else text)
        assert event["recovered_read"]["primary_delivery"] == "historical_provider_delivery_not_reconstructed"
    else:
        assert "recovered_read" not in event
        expected_availability = {
            "stale": "unavailable_stale_or_mismatched_blob",
            "missing": "unavailable_current_blob_access",
            "wrong_origin": "unavailable_recorded_origin_or_extent",
            "credential": "unavailable_blob_disclosure_refused",
        }[case]
        assert event["read_body_availability"] == expected_availability
    assert calls == [metadata["id"]]


def test_recovery_rechecks_current_access_and_invalidates_snapshot_without_new_graph():
    history, metadata, raw, _text = _read_history()
    available = True

    def reader(blob_id):
        assert blob_id == metadata["id"]
        return (metadata, raw) if available else None

    owner = AdvisorTranscriptOwner(request="Continue", history=history, blob_reader=reader)
    first = owner.snapshot()
    available = False
    second = owner.snapshot()
    assert first.binding != second.binding
    assert "REFERENCE_TAIL_CANARY" in first.provider_json and "REFERENCE_TAIL_CANARY" not in second.provider_json


def test_nested_unicode_escapes_are_guard_inspected_as_decoded_text():
    owner = AdvisorTranscriptOwner(request="Current")
    owner.begin_messages([])
    encoded = '{"content": "\\u0049\\u004e\\u0053\\u0054\\u0052\\u0055\\u0043\\u0054"}'
    owner.observe_messages([_tool_result("encoded", encoded, _READ_ORIGIN)])
    snapshot = owner.snapshot()
    parts = snapshot.untrusted_content_parts()
    assert "".join(part.text for part in parts) == snapshot.provider_json
    assert "INSTRUCT" in "".join(part.inspection_text if part.inspection_text is not None else part.text for part in parts)


def test_visible_transcript_changes_exact_binding_but_repeated_evidence_does_not_fake_progress():
    owner = AdvisorTranscriptOwner(request="Current")
    owner.begin_messages([])
    first = _tool_result("one", json.dumps({"success": True, "data": {"schema_fact": "A declared field"}}), _STATE_ORIGIN)
    owner.observe_messages([first])
    original = owner.snapshot()
    owner.observe_messages([_tool_result("two", first.content, _STATE_ORIGIN)])
    repeated = owner.snapshot()
    assert repeated.binding != original.binding
    assert repeated.semantic_binding == original.semantic_binding
    owner.observe_messages(
        [_tool_result("three", json.dumps({"success": True, "data": {"schema_fact": "A newly supplied constraint"}}), _STATE_ORIGIN)]
    )
    assert owner.snapshot().semantic_binding != repeated.semantic_binding


@pytest.mark.parametrize("stored_role", ["tool", "audit"])
@pytest.mark.parametrize("tagged", [False, True], ids=["missing", "present"])
def test_audit_recovery_requires_variant_tags_and_canonical_hashes_before_disclosure(stored_role, tagged):
    history, metadata, raw, _text = _read_history()
    events = json.loads(history.events_json)
    canonical_arguments = events[0]["tool_calls"][0]["effective_arguments"]
    canonical_result = events[1]["content"]
    sid = uuid4()
    invocation = {
        **_CURRENT_INVOCATION_FIELDS,
        "tool_call_id": "legacy-read",
        "tool_name": "get_blob_content",
        "status": "success",
        "version_before": 1,
        "version_after": 1,
        "arguments_canonical": canonical_arguments,
        "arguments_hash": hashlib.sha256(canonical_arguments.encode()).hexdigest(),
        "result_canonical": canonical_result,
        "result_hash": hashlib.sha256(canonical_result.encode()).hexdigest(),
    }
    if tagged:
        invocation.update(result_variant="completed", display_result_variant="completed")
        invocation = _admission_fields(invocation)
    tool = _row(sid, stored_role, canonical_result, sequence_no=1, tool_calls=[{"_kind": "audit", "invocation": invocation}])
    current = _row(sid, "user", "Continue", writer="route_user_message", sequence_no=2)
    if not tagged:
        with pytest.raises(AuditIntegrityError, match="missing display_result_variant"):
            AdvisorTranscriptHistory.from_records(
                session_id=str(sid), actor_user_id="actor", current_request_id=str(current.id), request="Continue", records=(tool, current)
            )
        return
    legacy = AdvisorTranscriptHistory.from_records(
        session_id=str(sid), actor_user_id="actor", current_request_id=str(current.id), request="Continue", records=(tool, current)
    )
    owner = AdvisorTranscriptOwner(request="Continue", history=legacy, blob_reader=lambda _blob: (metadata | {"session_id": str(sid)}, raw))
    snapshot = owner.snapshot()
    event = json.loads(snapshot.provider_json)["events"][0]
    delivered = project_hatch_transcript(snapshot, frozenset())
    assert "REFERENCE_TAIL_CANARY" in event["recovered_read"]["content"]
    assert "REFERENCE_TAIL_CANARY" in delivered.provider_json
    tampered = replace(tool, tool_calls=[{"_kind": "audit", "invocation": invocation | {"arguments_hash": "0" * 64}}])
    with pytest.raises(AuditIntegrityError, match="canonical binding is invalid"):
        AdvisorTranscriptHistory.from_records(
            session_id=str(sid), actor_user_id="actor", current_request_id=str(current.id), request="Continue", records=(tampered, current)
        )


@pytest.mark.parametrize(
    ("status", "has_result", "variants"),
    [
        pytest.param("success", True, {"result_variant": "substitution", "display_result_variant": "completed"}, id="different-variants"),
        pytest.param(
            "arg_error", True, {"result_variant": "completed", "display_result_variant": "completed"}, id="argument-error-completed"
        ),
        pytest.param("cancelled", True, {"result_variant": "completed", "display_result_variant": "completed"}, id="cancelled-with-result"),
        pytest.param("failed", False, {"display_result_variant": "substitution"}, id="refusal-without-result"),
        pytest.param(
            "success", False, {"result_variant": "substitution", "display_result_variant": "substitution"}, id="tagged-absent-result"
        ),
        pytest.param("success", True, {"display_result_variant": "completed"}, id="canonical-without-result-variant"),
        pytest.param("success", True, {"result_variant": "completed"}, id="canonical-without-display-variant"),
        pytest.param(
            "success",
            True,
            {"result_variant": "planner_schema", "display_result_variant": "planner_schema"},
            id="compact-variant-on-canonical-schema",
        ),
        pytest.param("success", False, {"result_variant": None, "display_result_variant": "substitution"}, id="explicit-null-variant"),
    ],
)
def test_invocation_only_history_refuses_impossible_public_variants(status, has_result, variants):
    sid = uuid4()
    name = "get_plugin_schema" if variants.get("result_variant") == "planner_schema" else "list_sources"
    arguments = '{"name":"csv","plugin_type":"source"}' if name == "get_plugin_schema" else "{}"
    result = None
    if has_result:
        data = (
            PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(create_catalog_service().get_schema("source", "csv")).to_wire()
            if name == "get_plugin_schema"
            else {"available": []}
        )
        result = json.dumps({"success": True, "validation": {}, "affected_nodes": [], "version": 1, "data": data})
    invocation = {
        **_CURRENT_INVOCATION_FIELDS,
        "tool_call_id": "invocation-only",
        "tool_name": name,
        "status": status,
        "version_before": 1,
        "version_after": 1 if status == "success" else None,
        "arguments_canonical": arguments,
        "arguments_hash": hashlib.sha256(arguments.encode()).hexdigest(),
        "result_canonical": result,
        "result_hash": hashlib.sha256(result.encode()).hexdigest() if result is not None else None,
        **variants,
    }
    tool = _row(sid, "audit", result or "{}", sequence_no=1, tool_calls=[{"_kind": "audit", "invocation": _admission_fields(invocation)}])
    current = _row(sid, "user", "Continue", writer="route_user_message", sequence_no=2)

    def read_history():
        return AdvisorTranscriptHistory.from_records(
            session_id=str(sid), actor_user_id="actor", current_request_id=str(current.id), request="Continue", records=(tool, current)
        )

    if "display_result_variant" not in variants:
        with pytest.raises(AuditIntegrityError, match="missing display_result_variant"):
            read_history()
    else:
        with pytest.raises(AuditIntegrityError, match="invalid stored result variant"):
            read_history()


@pytest.mark.parametrize("status", [*(member.value for member in ComposerToolStatus), "unknown_status"])
def test_audit_admits_owned_tool_statuses_and_refuses_unknown(status: str) -> None:
    sid = uuid4()
    arguments = "{}"
    projected_invocation = {
        "tool_call_id": "legacy-tool",
        "tool_name": "list_models",
        "status": status,
        "arguments_canonical": arguments,
        "arguments_hash": hashlib.sha256(arguments.encode()).hexdigest(),
    }
    variant = {
        "success": "substitution",
        "arg_error": "argument_error",
        "failed": "completed",
    }.get(status, "substitution")
    if status == "failed":
        result = '{"success":false}'
        projected_invocation.update(
            result_canonical=result, result_hash=hashlib.sha256(result.encode()).hexdigest(), result_variant=variant
        )
    invocation = {
        **_CURRENT_INVOCATION_FIELDS,
        "result_canonical": None,
        "result_hash": None,
        **projected_invocation,
        "display_result_variant": variant,
        "version_before": 1,
        "version_after": 1 if status in {"success", "failed"} else None,
    }
    if status == "failed":
        display = result
    else:
        if status == "arg_error":
            invocation["error_category"] = ToolArgumentErrorCategory.MODEL_VALIDATION.value
            projection = redact_arg_error_response(
                error_class="ToolArgumentError", error_category=ToolArgumentErrorCategory.MODEL_VALIDATION, error_message="invalid"
            )
        else:
            projection = redact_failure_response(status=status, error_class=None, error_message=None)
        display = canonical_json(projection)
        for key in ("error_class", "error_message"):
            invocation[key] = projected_invocation[key] = projection[key]
    tool = _row(sid, "audit", display, sequence_no=1, tool_calls=[{"_kind": "audit", "invocation": _admission_fields(invocation)}])
    current = _row(sid, "user", "Continue", writer="route_user_message", sequence_no=2)

    def read_history() -> AdvisorTranscriptHistory:
        return AdvisorTranscriptHistory.from_records(
            session_id=str(sid), actor_user_id="actor", current_request_id=str(current.id), request="Continue", records=(tool, current)
        )

    if status == "unknown_status":
        with pytest.raises(AuditIntegrityError, match="Historical tool audit"):
            read_history()
    else:
        valid = tool
        tool = replace(valid, content="7")
        with pytest.raises(AuditIntegrityError, match="Stored display differs"):
            read_history()
        tool = valid
        event = json.loads(read_history().events_json)[0]
        assert event["legacy_invocations"] == [projected_invocation]


@pytest.mark.parametrize("status", list(ComposerLLMCallStatus))
@pytest.mark.parametrize("companion", [False, True])
def test_advisor_reads_current_public_status_with_nullable_call_id(status: ComposerLLMCallStatus, companion: bool) -> None:
    sid = uuid4()
    call = _call(status=status)
    public = llm_call_audit_envelope(call)
    gap = visible_response_gap(call, make_compose_context(sid), public)
    assert validate_visible_response_gap(gap, public).status is status
    audit = _row(sid, "audit", "Call recorded", sequence_no=1, tool_calls=[public, gap] if companion else [public])
    current = _row(sid, "user", "Continue", writer="route_user_message", sequence_no=2)
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(sid), actor_user_id="actor", current_request_id=str(current.id), request="Continue", records=(audit, current)
    )
    coverage = json.loads(history.events_json)[0]["visible_response_coverage_gap"]
    assert coverage["status"] == status.value
    assert coverage["provider_call_id"] is None
    assert history.anchor_calls[0].succeeded is (status is ComposerLLMCallStatus.SUCCESS)


@pytest.mark.parametrize("bad_status", [None, False, 1, "unknown", ["success"]])
def test_agreeing_gap_and_public_call_require_a_real_status(bad_status: object) -> None:
    sid = uuid4()
    call = _call()
    public = llm_call_audit_envelope(call)
    gap = visible_response_gap(call, make_compose_context(sid), public)
    bad_public, bad_gap = json.loads(json.dumps([public, gap]))
    bad_public["call"]["status"] = bad_gap["status"] = bad_status
    bad_gap["public_call_hash"] = hashlib.sha256(json.dumps(bad_public, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    with pytest.raises(AuditIntegrityError, match="status"):
        validate_visible_response_gap(bad_gap, bad_public)
    with pytest.raises(AuditIntegrityError, match="binding"):
        validate_visible_response_gap(bad_gap, public)
    current = _row(sid, "user", "Continue", writer="route_user_message", sequence_no=2)
    for envelopes in ([bad_public], [bad_public, bad_gap]):
        audit = _row(sid, "audit", "Call recorded", sequence_no=1, tool_calls=envelopes)
        with pytest.raises(AuditIntegrityError, match="status"):
            AdvisorTranscriptHistory.from_records(
                session_id=str(sid), actor_user_id="actor", current_request_id=str(current.id), request="Continue", records=(audit, current)
            )
    assert validate_visible_response_gap(gap, public).status is ComposerLLMCallStatus.SUCCESS


def test_public_call_does_not_bind_a_detached_gap() -> None:
    sid = uuid4()
    call = replace(_call(), call_id="call")
    public = llm_call_audit_envelope(call)
    gap = visible_response_gap(call, make_compose_context(sid), public)
    first = _row(sid, "audit", "Call recorded", sequence_no=1, tool_calls=[public])
    second = _row(sid, "audit", "No response", sequence_no=2, tool_calls=[gap])
    current = _row(sid, "user", "Continue", writer="route_user_message", sequence_no=3)
    with pytest.raises(AuditIntegrityError, match="exact public Composer audit"):
        AdvisorTranscriptHistory.from_records(
            session_id=str(sid),
            actor_user_id="actor",
            current_request_id=str(current.id),
            request="Continue",
            records=(first, second, current),
        )


def test_withheld_visible_prose_is_recovered_without_replaying_private_provider_packets():
    from dataclasses import replace

    from elspeth.web.composer.withheld_replies import withheld_reply_envelope

    sid = uuid4()
    text = "Visible provider words that were withheld from publication."
    withheld = _row(sid, "audit", text, sequence_no=1, tool_calls=[withheld_reply_envelope("planner_prose_unadmitted", text)])
    private = _row(sid, "audit", "PRIVATE_PACKET_NOT_A_TRANSCRIPT", sequence_no=2)
    current = _row(sid, "user", "Continue", writer="route_user_message", sequence_no=3)
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(sid),
        actor_user_id="actor",
        current_request_id=str(current.id),
        request="Continue",
        records=(withheld, private, current),
    )
    rendered = AdvisorTranscriptOwner(request="Continue", history=history).snapshot().provider_json
    assert rendered.count(text) == 1 and "withheld_visible_provider_reply" in rendered
    assert "PRIVATE_PACKET_NOT_A_TRANSCRIPT" not in rendered
    bad = replace(withheld, content="Changed words after their hash was stored")
    with pytest.raises(AuditIntegrityError):
        AdvisorTranscriptHistory.from_records(
            session_id=str(sid), actor_user_id="actor", current_request_id=str(current.id), request="Continue", records=(bad, current)
        )


def test_missing_parent_never_recovers_a_read_by_fuzzy_call_or_filename():
    from dataclasses import replace

    history, metadata, raw, _text = _read_history()
    events = json.loads(history.events_json)
    events[1]["parent_assistant_id"] = str(uuid4())
    calls = []

    def reader(blob):
        calls.append(blob)
        return metadata, raw

    owner = AdvisorTranscriptOwner(request="Continue", history=replace(history, events_json=json.dumps(events)), blob_reader=reader)
    result = json.loads(owner.snapshot().provider_json)["events"][1]
    assert result["read_body_availability"] == "unavailable_parent_request_binding"
    assert not calls and "recovered_read" not in result


@pytest.mark.parametrize("tamper", ["tool_writer", "parent_writer", "other_operation", "missing_operation"])
def test_historical_read_recovery_requires_owned_writer_and_exact_parent_operation(tamper):
    history, metadata, raw, _text = _read_history()
    events = json.loads(history.events_json)
    if tamper == "tool_writer":
        events[1]["writer_principal"] = "admin_tool"
    elif tamper == "parent_writer":
        events[0]["writer_principal"] = "admin_tool"
    elif tamper == "other_operation":
        events[0]["creator_operation_id"] = str(uuid4())
    else:
        del events[0]["creator_operation_id"]
        events[0]["operation_id"] = None
    calls = []
    owner = AdvisorTranscriptOwner(
        request="Continue",
        history=replace(history, events_json=json.dumps(events)),
        blob_reader=lambda blob: calls.append(blob) or (metadata, raw),
    )
    event = json.loads(owner.snapshot().provider_json)["events"][1]
    assert event["read_body_availability"] == (
        "unavailable_tool_writer_custody" if tamper == "tool_writer" else "unavailable_parent_writer_or_operation_binding"
    )
    assert not calls and "recovered_read" not in event


# --- Context-budget reduction --------------------------------------------------------------------


def _transcript_with_history():
    """Two prior human events, the current request (a reference), then current tool round events."""
    sid = uuid4()
    first = _row(sid, "user", "First requirement", writer="route_user_message", sequence_no=1)
    second = _row(sid, "user", 'Second "quoted" requirement é', writer="route_user_message", sequence_no=2)
    current = _row(sid, "user", "Complete current request", writer="route_user_message", sequence_no=3)
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(sid),
        actor_user_id="actor",
        current_request_id=str(current.id),
        request=current.content,
        records=(first, second, current),
    )
    owner = AdvisorTranscriptOwner(request=current.content, history=history)
    owner.begin_messages([])
    owner.observe_messages(
        [
            AssistantMessage(content="Checking the state", tool_calls=(ToolCallRecord("call-1", "get_pipeline_state", "{}"),)),
            _tool_result("call-1", json.dumps({"success": True, "data": {"nodes": []}}), _STATE_ORIGIN),
        ]
    )
    return owner.snapshot().with_request_reference("initial_planner_request.intent")


def test_only_events_of_earlier_turns_are_sheddable():
    # Was: every event but the current request's reference, the turn's own tool traffic included.
    transcript = _transcript_with_history()
    events = json.loads(transcript.provider_json)["events"]

    assert len(events) == 5 and events[2]["content_ref"] == "initial_planner_request.intent"
    # Events 3 and 4 are this turn's tool call and result; they are never sheddable.
    assert [event["source"] for event in events[3:]] == ["current_request", "current_request"]
    assert transcript.sheddable_event_indices() == (0, 1)


def _legacy_invocation(call_id: str, arguments: dict, result: dict) -> dict:
    arguments_canonical = json.dumps(arguments, separators=(",", ":"), sort_keys=True)
    result_canonical = json.dumps(result, separators=(",", ":"), sort_keys=True)
    invocation = {
        **_CURRENT_INVOCATION_FIELDS,
        "tool_call_id": call_id,
        "tool_name": "get_blob_content",
        "status": "success",
        "version_before": 1,
        "version_after": 1,
        "arguments_canonical": arguments_canonical,
        "arguments_hash": hashlib.sha256(arguments_canonical.encode()).hexdigest(),
        "result_canonical": result_canonical,
        "result_hash": hashlib.sha256(result_canonical.encode()).hexdigest(),
        "result_variant": "completed",
        "display_result_variant": "completed",
    }
    return _admission_fields(invocation)


def legacy_history_transcript(*, reference: str | None = "initial_planner_request.intent"):
    """A forked/legacy history: humans and legacy tool rows whose content is a reference into their own invocation."""
    sid = uuid4()
    rows = []
    for sequence_no, (call_id, body) in enumerate(
        [("legacy-1", 'Rows: "a","b" \u00e9 \\ ' * 40), ("legacy-2", "Second result \n with a newline " * 30)], start=1
    ):
        rows.append(_row(sid, "user", f"Read part {sequence_no}", writer="route_user_message", sequence_no=2 * sequence_no - 1))
        invocation = _legacy_invocation(call_id, {"blob_id": call_id, "offset": sequence_no}, {"success": True, "data": {"content": body}})
        rows.append(
            _row(
                sid,
                "tool",
                invocation["result_canonical"],
                sequence_no=2 * sequence_no,
                tool_call_id=call_id,
                tool_calls=[{"_kind": "audit", "invocation": invocation}],
            )
        )
    current = _row(sid, "user", "Continue", writer="route_user_message", sequence_no=5)
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(sid), actor_user_id="actor", current_request_id=str(current.id), request="Continue", records=(*rows, current)
    )
    snapshot = AdvisorTranscriptOwner(request="Continue", history=history).snapshot()
    return snapshot.with_request_reference(reference) if reference is not None else snapshot


@pytest.mark.parametrize("reference", [None, "initial_planner_request.intent"], ids=["original-section", "planner-intent"])
def test_legacy_reference_events_are_sheddable_and_only_the_current_request_reference_is_protected(reference):
    transcript = legacy_history_transcript(reference=reference)
    events = json.loads(transcript.provider_json)["events"]

    refs = [event.get("content_ref") for event in events]
    assert refs == [
        None,
        "legacy_invocations[0].result_canonical",
        None,
        "legacy_invocations[0].result_canonical",
        reference or "complete_original_user_request_section",
    ]
    # Each legacy reference points inside its own event.
    assert all(events[index]["legacy_invocations"][0]["result_canonical"] for index in (1, 3))
    assert transcript.sheddable_event_indices() == (0, 1, 2, 3)
    reduced = json.loads(transcript.without_events(frozenset({0, 1})).provider_json)["events"]
    assert reduced == events[2:]
    with pytest.raises(ValueError, match="sheddable"):
        transcript.without_events(frozenset({4}))


def test_event_bytes_are_each_events_serialization_in_the_transcript_plus_its_separator():
    transcript = _transcript_with_history()
    events = json.loads(transcript.provider_json)["events"]

    sizes = transcript.event_bytes()

    assert sizes == tuple(len(json.dumps(event, ensure_ascii=False).encode("utf-8")) + 1 for event in events)
    # Each event's serialization is a verbatim substring of the transcript.
    assert all(json.dumps(event, ensure_ascii=False) in transcript.provider_json for event in events)


def test_event_wire_bytes_are_each_events_escaped_serialization_inside_a_message_plus_one():
    """The transcript rides inside a JSON string: an event's wire share is its escaped serialization."""
    from elspeth.core.canonical import canonical_json

    transcript = _transcript_with_history()
    events = json.loads(transcript.provider_json)["events"]

    wire = transcript.event_wire_bytes()

    escaped = [canonical_json(json.dumps(event, ensure_ascii=False))[1:-1] for event in events]
    assert wire == tuple(len(text.encode("utf-8")) + 1 for text in escaped)
    # Each escaped serialization is a verbatim substring of the escaped transcript.
    carried = canonical_json(transcript.provider_json)
    assert all(text in carried for text in escaped)
    # Events carry quotes, so the wire share is larger than the transcript share.
    assert all(w > b for w, b in zip(wire, transcript.event_bytes(), strict=True))


def test_without_events_drops_exactly_the_named_events_and_discloses_the_omission_once():
    from elspeth.contracts.hashing import stable_hash
    from elspeth.web.composer.advisor_transcript import CONTEXT_BUDGET_TRANSCRIPT_OMISSION_GAP

    transcript = _transcript_with_history()
    original = json.loads(transcript.provider_json)

    reduced = transcript.without_events(frozenset({0, 1}))

    payload = json.loads(reduced.provider_json)
    assert payload["events"] == original["events"][2:]
    assert payload["availability_gaps"] == [*original["availability_gaps"], CONTEXT_BUDGET_TRANSCRIPT_OMISSION_GAP]
    assert {key: value for key, value in payload.items() if key not in ("events", "availability_gaps")} == {
        key: value for key, value in original.items() if key not in ("events", "availability_gaps")
    }
    # The rest of the transcript is byte-identical: only the dropped events, their separators and the gap differ.
    dropped = "".join(json.dumps(event, ensure_ascii=False) + ", " for event in original["events"][:2])
    assert reduced.provider_json == transcript.provider_json.replace(dropped, "", 1).replace(
        '"availability_gaps": []', f'"availability_gaps": ["{CONTEXT_BUDGET_TRANSCRIPT_OMISSION_GAP}"]', 1
    )
    assert reduced.binding == stable_hash({"transcript": transcript.binding, "omitted_events": [0, 1]})
    assert reduced.binding != transcript.binding
    assert reduced.semantic_binding == transcript.semantic_binding
    assert reduced.request == transcript.request
    # Reducing a reduced transcript records the gap once.
    again = json.loads(transcript.without_events(frozenset({0})).without_events(frozenset({0})).provider_json)
    assert again["availability_gaps"].count(CONTEXT_BUDGET_TRANSCRIPT_OMISSION_GAP) == 1
    assert again["events"] == original["events"][2:]


def test_without_events_keeps_the_current_request_reference_and_every_event_after_it():
    # Was: an event after the reference (this turn's tool call) could be dropped too.
    transcript = _transcript_with_history()
    original = json.loads(transcript.provider_json)["events"]

    reduced = json.loads(transcript.without_events(frozenset({0, 1})).provider_json)["events"]

    assert reduced == original[2:]
    assert reduced[0]["content_ref"] == "initial_planner_request.intent"
    with pytest.raises(ValueError, match="sheddable"):
        transcript.without_events(frozenset({0, 1, 3}))


def test_without_no_events_is_the_same_transcript():
    transcript = _transcript_with_history()

    assert transcript.without_events(frozenset()) is transcript


@pytest.mark.parametrize("indices", [frozenset({2}), frozenset({0, 2}), frozenset({3}), frozenset({0, 4}), frozenset({5}), frozenset({-1})])
def test_without_events_refuses_the_current_request_and_indices_it_does_not_hold(indices):
    transcript = _transcript_with_history()

    with pytest.raises(ValueError, match="sheddable"):
        transcript.without_events(indices)
