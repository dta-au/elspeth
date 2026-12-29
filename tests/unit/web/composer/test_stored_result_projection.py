"""Tool display and selected result bytes are separate writer products."""

from __future__ import annotations

import json
from hashlib import sha256

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript
from elspeth.web.composer.audit import finish_arg_error, finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.hint_projection import (
    CorruptDiscoveryResultError,
    UnreadableToolDisplay,
    project_advisor_transcript,
    project_hatch_transcript,
    project_listed_tool_result,
    require_primary_tool_display,
)
from elspeth.web.composer.redaction import redact_tool_call_response
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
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


def _visible(name: str, text: str, selected: str | None = None) -> VisibleToolEvent:
    payload = json.dumps(
        {
            "received_arguments": "{}",
            "effective_arguments": "{}",
            "selected_result": selected,
            "display_result_variant": ToolResultVariant.COMPLETED.value,
            "result_variant": ToolResultVariant.COMPLETED.value,
            "availability_gaps": [],
        }
    )
    return VisibleToolEvent(
        "session",
        "operation",
        1,
        None,
        "call",
        name,
        sha256(b"{}").hexdigest(),
        sha256(text.encode()).hexdigest(),
        payload,
        sha256(payload.encode()).hexdigest(),
    )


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
    with pytest.raises(UnreadableToolDisplay):
        require_primary_tool_display(bad)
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
    bad = _visible("get_blob_content", display, "[]")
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
    require_primary_tool_display(canonical_json(projected))
    projected["validation"]["errors"][0]["message"] = 7
    with pytest.raises(UnreadableToolDisplay):
        require_primary_tool_display(canonical_json(projected))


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


def test_retained_substitution_is_a_stub_or_a_written_provider_envelope() -> None:
    from elspeth.web.composer.context_budget import CONTEXT_BUDGET_TOOL_RESULT_STUB

    def history(body: str) -> AdvisorVisibleTranscript:
        event = {
            "source": "persisted_session",
            "role": "tool",
            "tool_name": "request_advisor_hint",
            "display_variant": "completed",
            "selected_variant": "substitution",
            "selected_result_retained": True,
            "content": body,
        }
        return AdvisorVisibleTranscript("question", "binding", json.dumps({"events": [event]}), "semantic")

    with pytest.raises(CorruptDiscoveryResultError):
        project_advisor_transcript(history("[]"))
    for body in (
        CONTEXT_BUDGET_TOOL_RESULT_STUB,
        json.dumps({"status": "BUDGET_EXHAUSTED", "budget_used": 1, "budget_remaining": 0, "guidance": "stop"}),
    ):
        assert project_advisor_transcript(history(body)) == history(body)
