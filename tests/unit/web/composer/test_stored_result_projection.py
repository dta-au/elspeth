"""Tool display and selected result bytes are separate writer products."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.composer_messages import ToolResultMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.prompt_guard import PromptGuardDecision
from elspeth.web.composer.advisor_request import advisor_feedback_payload
from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript
from elspeth.web.composer.audit import finish_advisor_disposition, finish_arg_error, finish_cancelled, finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.context_budget_apply import stubbed_tool_message
from elspeth.web.composer.hint_projection import (
    CorruptDiscoveryResultError,
    UnreadableToolDisplay,
    project_advisor_transcript,
    project_hatch_transcript,
    project_listed_tool_result,
)
from elspeth.web.composer.prompt_guard import PromptGuardRefused
from elspeth.web.composer.prompt_guard_rendering import json_content_parts
from elspeth.web.composer.redaction import redact_tool_call_response
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.stored_tool_invocation import require_readable_stored_tool_invocations
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
from elspeth.web.sessions.protocol import ChatMessageRecord
from tests.helpers.session_fences import make_compose_context
from tests.helpers.tool_calls import begin_dispatch


def _refusal() -> dict[str, object]:
    return {
        "success": False,
        "affected_nodes": [],
        "version": 1,
        "validation": {
            "is_valid": False,
            "errors": [{"component": "source", "severity": "high", "message": "Refused"}],
            "warnings": [],
            "suggestions": [],
            "graph_repair_suggestions": [],
            "semantic_contracts": [],
        },
    }


def _visible(
    name: str,
    text: str,
    selected: str | None = None,
    *,
    variant: ToolResultVariant = ToolResultVariant.COMPLETED,
    selected_variant: ToolResultVariant = ToolResultVariant.COMPLETED,
) -> VisibleToolEvent:
    return VisibleToolEvent.capture(
        context=make_compose_context(uuid4()),
        request_id=None,
        tool_call_id="call",
        tool_name=name,
        received_arguments="{}",
        effective_arguments="{}",
        display_arguments="{}",
        display_result=text,
        selected_result=selected,
        result_variant=selected_variant,
        display_result_variant=variant,
    )


def _show(name: str, text: str, variant: ToolResultVariant = ToolResultVariant.COMPLETED) -> str:
    event = _visible(name, text, variant=variant)
    return project_listed_tool_result(text, event.to_envelope(), event)


def _history(name: str, text: str) -> AdvisorVisibleTranscript:
    event = {
        "source": "persisted_session",
        "role": "tool",
        "content": text,
        "tool_name": name,
        "display_variant": "completed",
    }
    return AdvisorVisibleTranscript("question", "binding", json.dumps({"events": [event]}), "semantic")


@pytest.mark.parametrize("tool", ["get_blob_content", "get_plugin_schema"])
@pytest.mark.parametrize(
    "bad",
    [
        "7",
        "[]",
        "{}",
        "null",
        "{",
        '{"success":false,"success":true}',
        json.dumps(_refusal() | {"validation": {"errors": 42}}),
        json.dumps(_refusal() | {"version": True}),
        json.dumps(_refusal() | {"validation": None}),
        json.dumps({"success": False, "affected_nodes": [], "version": 1}),
    ],
)
def test_invalid_display_stops_at_the_call_even_with_a_matching_display_hash(tool: str, bad: str) -> None:
    event = _visible(tool, bad)
    detached = event.to_envelope()
    with pytest.raises(UnreadableToolDisplay):
        project_listed_tool_result(bad, detached, event)
    assert detached == event.to_envelope()
    with pytest.raises(CorruptDiscoveryResultError):
        project_advisor_transcript(_history(tool, bad))
    with pytest.raises(CorruptDiscoveryResultError):
        project_hatch_transcript(_history(tool, bad), frozenset())
    valid = canonical_json(_refusal())
    neighbor = _visible(tool, valid)
    assert project_listed_tool_result(valid, neighbor.to_envelope(), neighbor) == valid
    assert project_advisor_transcript(_history(tool, valid)) == _history(tool, valid)


def test_stored_selected_content_is_checked_independently() -> None:
    display = canonical_json(_refusal())
    opaque = _visible("get_blob_content", display, "[]")
    assert project_listed_tool_result(display, opaque.to_envelope(), opaque) == display
    bad = _visible("get_plugin_schema", display, "[]")
    with pytest.raises(CorruptDiscoveryResultError):
        project_listed_tool_result(display, bad.to_envelope(), bad)
    good = _visible("get_blob_content", display)
    assert project_listed_tool_result(display, good.to_envelope(), good) == display
    with pytest.raises(UnreadableToolDisplay):
        project_listed_tool_result(display + " ", good.to_envelope(), good)


@pytest.mark.parametrize("tool", ["get_blob_content", "read_attachment"])
def test_successful_bounded_read_can_omit_validation(tool: str) -> None:
    content = canonical_json({"success": True, "affected_nodes": [], "version": 2, "data": {"content": "text"}})
    event = _visible(tool, content)
    assert project_listed_tool_result(content, event.to_envelope(), event) == content
    other = _visible("get_pipeline_state", content)
    with pytest.raises(UnreadableToolDisplay):
        project_listed_tool_result(content, other.to_envelope(), other)


def test_fallback_display_and_canonical_result_must_agree() -> None:
    audit = begin_dispatch("call", "set_metadata", {"patch": {"name": "example"}}, version_before=1, actor="composer")
    call = finish_success(audit, result_payload=_refusal(), version_after=1)
    content, envelope = redacted_tool_invocation_content_and_envelope(call)
    with pytest.raises(UnreadableToolDisplay):
        project_listed_tool_result(canonical_json(_refusal() | {"version": 2}), envelope, None)
    assert project_listed_tool_result(content, envelope, None) == content


def test_failure_without_canonical_result_still_has_its_own_written_text() -> None:
    audit = begin_dispatch("call", "set_metadata", {"patch": {}}, version_before=1, actor="composer")
    call = finish_arg_error(
        audit, error_class="ToolArgumentError", error_category=ToolArgumentErrorCategory.MODEL_VALIDATION, error_message="invalid"
    )
    content, envelope = redacted_tool_invocation_content_and_envelope(call)
    assert envelope["invocation"]["result_canonical"] is None
    with pytest.raises(UnreadableToolDisplay):
        project_listed_tool_result("{}", envelope, None)
    assert project_listed_tool_result(content, envelope, None) == content


def test_projected_branch_mode_and_other_validation_fields_are_independent() -> None:
    union = {"branches": [{"branch": "left", "mode": "fixed", "fields": []}], "conflicting_fields": []}
    result = _refusal()
    validation = result["validation"]
    assert isinstance(validation, dict)
    validation["errors"][0]["row_union_schema"] = union
    projected = redact_tool_call_response("upsert_node", result, telemetry=NoopRedactionTelemetry())
    _show("upsert_node", canonical_json(projected))
    projected["validation"]["errors"][0]["message"] = 7
    with pytest.raises(UnreadableToolDisplay):
        _show("upsert_node", canonical_json(projected))


@pytest.mark.parametrize("variant", [ToolResultVariant.ARGUMENT_ERROR, ToolResultVariant.SUBSTITUTION, ToolResultVariant.TERMINAL_FEEDBACK])
def test_stored_display_requires_the_corresponding_writer(variant: ToolResultVariant) -> None:
    event = {
        "source": "persisted_session",
        "role": "tool",
        "tool_name": "emit_pipeline_proposal",
        "display_variant": variant.value,
        "content": json.dumps({"success": False, "validation": {"errors": [{}]}}),
    }
    transcript = AdvisorVisibleTranscript("question", "binding", json.dumps({"events": [event]}), "semantic")
    with pytest.raises(CorruptDiscoveryResultError):
        project_advisor_transcript(transcript)


def _check_history(event: VisibleToolEvent, display: str) -> None:
    envelope = event.to_envelope()
    assert project_listed_tool_result(display, envelope, event) == display
    payload = json.loads(event.payload_json)
    assert json.loads(envelope["payload_json"])["selected_result"] == payload["selected_result"]
    selected = payload["selected_result"]
    item = {
        "source": "persisted_session",
        "role": "tool",
        "tool_name": event.tool_name,
        "display_variant": payload["display_result_variant"],
        "selected_variant": payload["result_variant"],
        "selected_result_retained": selected is not None,
        "content": display if selected is None else selected,
    }
    history = AdvisorVisibleTranscript("question", "binding", json.dumps({"events": [item]}), "semantic")
    assert project_advisor_transcript(history) == history
    assert project_hatch_transcript(history, frozenset()) == history


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "BUDGET_EXHAUSTED", "guidance": "stop"},
        {"status": "DEADLINE_TOO_CLOSE", "outbound_call_made": False},
        {"status": "ADVISOR_ERROR", "error": "Advisor call failed; no guidance returned.", "error_class": "TimeoutError"},
        {
            "status": "SUCCESS",
            "guidance": "answer",
            "model": "m",
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "cached_prompt_tokens": None,
            "advisor_latency_ms": 1,
            "note": "n",
            "abandonment_decision": None,
            "review_binding": None,
        },
        {"status": "COMPOSE_TIMEOUT", "error": "timeout"},
    ],
)
def test_advisor_accounting_is_only_required_on_display(fields: dict[str, object]) -> None:
    name = "request_advisor_hint"
    result = {**fields, "budget_used": 1, "budget_remaining": 2}
    call = finish_advisor_disposition(
        begin_dispatch("call", name, {}, version_before=1, actor="composer"), result_payload=result, version_after=1
    )
    display, receipt = redacted_tool_invocation_content_and_envelope(call)
    assert project_listed_tool_result(display, receipt, None) == display
    selected = None if fields["status"] == "COMPOSE_TIMEOUT" else json.dumps(advisor_feedback_payload(result))
    event = _visible(
        name, display, selected, selected_variant=ToolResultVariant.COMPLETED if selected is None else ToolResultVariant.SUBSTITUTION
    )
    assert json.loads(event.payload_json)["selected_result"] == selected
    _check_history(event, display)
    if selected is not None:
        stub = stubbed_tool_message(
            ToolResultMessage("call", selected, json_content_parts(selected), ToolResultOrigin(name, ToolResultVariant.SUBSTITUTION))
        )
        _check_history(_visible(name, display, stub.content, selected_variant=stub.origin.variant), display)


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("budget_used", True),
        ("budget_remaining", False),
        ("budget_used", 1.0),
        ("budget_remaining", "2"),
        ("budget_used", None),
        ("budget_remaining", None),
        ("status", "UNKNOWN"),
    ],
)
def test_advisor_display_requires_accounting_and_disposition(key: str, bad: object) -> None:
    name = "request_advisor_hint"
    display = redact_tool_call_response(
        name,
        {"status": "DEADLINE_TOO_CLOSE", "budget_used": 1, "budget_remaining": 2, "outbound_call_made": False},
        telemetry=NoopRedactionTelemetry(),
    )
    if bad is None:
        del display[key]
    else:
        display[key] = bad
    # Keep the injected 1.0 on the wire. Canonical JSON would write it as 1.
    with pytest.raises(CorruptDiscoveryResultError, match="invalid advisor disposition"):
        project_advisor_transcript(_history(name, json.dumps(display)))


@pytest.mark.parametrize(
    "decision",
    [
        PromptGuardDecision("blocked", "policy_blocked"),
        PromptGuardDecision("unavailable", "service_error"),
        PromptGuardDecision("unavailable", "unsupported_input"),
    ],
)
def test_guard_refusal_has_no_advisor_budget(decision: PromptGuardDecision) -> None:
    name = "request_advisor_hint"
    refusal = PromptGuardRefused(decision=decision, audit_id="a")
    result = {"success": False, "outbound_call_made": False, **refusal.to_payload()}
    call = finish_success(begin_dispatch("call", name, {}, version_before=1, actor="composer"), result_payload=result, version_after=1)
    display, receipt = redacted_tool_invocation_content_and_envelope(call)
    assert project_listed_tool_result(display, receipt, None) == display
    _check_history(_visible(name, display), display)
    for patch in ({"success": True}, {"success": 0}, {"_unknown_response": "wrong"}, {"extra": 1}):
        with pytest.raises(UnreadableToolDisplay):
            _show(name, canonical_json(json.loads(display) | patch))


def test_redacted_selection_preserves_json_and_history_accepts_opaque_text() -> None:
    name = "get_blob_content"
    content = '"https://h.blob.core.windows.net/c/x?sv=2020-01-01&sig=abcdefghijklmnop%3D"'
    result = {
        "success": True,
        "affected_nodes": [],
        "version": 1,
        "data": {
            "blob_id": str(uuid4()),
            "filename": "example.txt",
            "mime_type": "text/plain",
            "content": content,
            "truncated": False,
            "size_bytes": len(content),
            "content_hash": sha256(content.encode()).hexdigest(),
            "total_chars": len(content),
            "start_char": 0,
            "end_char": len(content),
            "next_offset_chars": None,
            "created_by": "user",
            "creation_modality": "verbatim",
        },
    }
    display = canonical_json(redact_tool_call_response(name, result, telemetry=NoopRedactionTelemetry()))
    event = _visible(name, display, json.dumps(result))
    retained = json.loads(event.payload_json)["selected_result"]
    assert json.loads(json.loads(retained)["data"]["content"]) == "<redacted-sensitive:credential_url>"
    _check_history(event, display)

    opaque = _visible(name, display, "plain text")
    with pytest.raises(json.JSONDecodeError):
        json.loads(json.loads(opaque.payload_json)["selected_result"])
    _check_history(opaque, display)


@pytest.mark.parametrize(
    ("cancelled", "variant", "damage", "reason"),
    [
        (False, ToolResultVariant.PLANNER_SCHEMA, {}, "lacks its recorded disposition"),
        (False, ToolResultVariant.SUBSTITUTION, {}, "inconsistent disposition"),
        (False, ToolResultVariant.ARGUMENT_ERROR, {"error_category": "invented"}, "invalid argument failure"),
        (True, ToolResultVariant.SUBSTITUTION, {"error_category": None}, "invalid failure envelope"),
    ],
)
def test_written_disposition_cannot_be_relabelled(
    cancelled: bool, variant: ToolResultVariant, damage: dict[str, object], reason: str
) -> None:
    name = "get_plugin_schema"
    audit = begin_dispatch("call", name, {}, version_before=1, actor="composer")
    call = (
        finish_cancelled(audit, exc=asyncio.CancelledError())
        if cancelled
        else finish_arg_error(
            audit, error_class="ToolArgumentError", error_category=ToolArgumentErrorCategory.MODEL_VALIDATION, error_message="invalid"
        )
    )
    display, receipt = redacted_tool_invocation_content_and_envelope(call)
    correct = ToolResultVariant(receipt["invocation"]["display_result_variant"])
    assert project_listed_tool_result(display, receipt, None) == display
    assert _show(name, display, correct) == display
    with pytest.raises(UnreadableToolDisplay) as caught:
        _show(name, canonical_json(json.loads(display) | damage), variant)
    assert reason in str(caught.value.__cause__)


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ({"success": True}, "lacks its completed discovery outcome"),
        ({"extra": True}, "invalid completed discovery envelope"),
        ({"_unknown_response": "wrong"}, "invalid completed discovery envelope"),
    ],
)
def test_even_bound_receipt_must_match_its_status_and_keys(damage: dict[str, object], reason: str) -> None:
    audit = begin_dispatch("call", "set_metadata", {"patch": {}}, version_before=1, actor="composer")
    display, envelope = redacted_tool_invocation_content_and_envelope(finish_success(audit, result_payload=_refusal(), version_after=1))
    altered = canonical_json(json.loads(display) | damage)
    envelope["invocation"]["result_canonical"] = altered
    envelope["invocation"]["result_hash"] = sha256(altered.encode()).hexdigest()
    with pytest.raises(UnreadableToolDisplay) as caught:
        project_listed_tool_result(altered, envelope, None)
    assert reason in str(caught.value.__cause__)


def test_fork_checks_receipt_display_only_in_copied_prefix() -> None:
    audit = begin_dispatch("call", "set_metadata", {"patch": {}}, version_before=1, actor="composer")
    display, envelope = redacted_tool_invocation_content_and_envelope(finish_success(audit, result_payload=_refusal(), version_after=1))
    good = ChatMessageRecord(
        id=uuid4(),
        session_id=uuid4(),
        role="audit",
        content=display,
        created_at=datetime.now(UTC),
        writer_principal="compose_loop",
        sequence_no=1,
        tool_calls=[envelope],
    )
    damaged = replace(good, id=uuid4(), sequence_no=2, content="{}")
    require_readable_stored_tool_invocations([good, damaged], before=damaged.id)
    with pytest.raises(AuditIntegrityError, match="display differs"):
        require_readable_stored_tool_invocations([good, damaged])

    tool = replace(good, role="tool", parent_assistant_id=uuid4(), tool_call_id="call")
    require_readable_stored_tool_invocations([tool])
    with pytest.raises(AuditIntegrityError, match="requires one stored envelope"):
        require_readable_stored_tool_invocations([replace(tool, tool_calls=None)])
