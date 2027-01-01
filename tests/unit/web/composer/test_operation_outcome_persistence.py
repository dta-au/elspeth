"""Completed tool refusals retain their outcome and evidence on every surface."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import structlog
from evals.lib.battery_capture import Capture, tool_outcomes
from evals.lib.decode_tools import decode_tool_sequence
from mcp.types import CallToolRequest, CallToolRequestParams, TextContent
from scripts.staging.turn_evidence import _timed_invocation

from elspeth.composer_mcp import server as mcp_server
from elspeth.composer_mcp.audit import JsonlEventRecorder, events_sidecar_path, verify_events_sidecar_integrity
from elspeth.composer_mcp.server import create_server
from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, PrivateToolAuthoring, ToolArgumentErrorCategory
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer._compose_loop_carriers import (
    _AdmittedAssistantMessage,
    _AdmittedToolCall,
    _AdmittedToolFunction,
    _ToolOutcome,
)
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptHistory, AdvisorTranscriptOwner
from elspeth.web.composer.audit import BufferingRecorder, dispatch_with_audit, finish_advisor_disposition, finish_arg_error, finish_success
from elspeth.web.composer.audit_storage import private_tool_invocation_draft, redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.context_budget import CONTEXT_BUDGET_TOOL_RESULT_STUB
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence, build_private_tool_evidence
from elspeth.web.composer.hint_projection import project_hatch_transcript
from elspeth.web.composer.no_tool_policy import (
    blocking_result_from_tool_invocations,
    failed_composition_blocker,
    last_mutation_was_pending_proposal,
)
from elspeth.web.composer.pipeline_commit import PipelineDispatchAuditBinding
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tools._common import ToolResult, _failure_result
from elspeth.web.composer.turn_audit import persist_turn_audit
from elspeth.web.composer.turn_effects import TurnEvidence
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.runtime_preflight import RuntimePreflightCoordinator
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.proposal_authority import _pipeline_dispatch_recovery_from_envelope
from elspeth.web.sessions.protocol import ChatMessageRecord
from elspeth.web.sessions.routes._helpers import (
    _composer_conversation_tool_or_llm_audit_messages,
    _message_response,
    _tool_call_outcomes_by_call_id,
)
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.composer_lifecycle_probe import _probe_result as _embedded_probe_result
from tests.helpers.composer_stdio_probe import _probe_result as _stdio_probe_result
from tests.helpers.session_fences import fenced_operation_context, make_compose_context
from tests.helpers.tool_calls import begin_dispatch, execute_tool
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness


async def _web_dispatch(
    tool_name: str, *, node_id: str | None = None, session_id: str | None = None
) -> tuple[ToolResult, ComposerToolInvocation]:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy_catalog = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    arguments = {"node_id": node_id} if node_id is not None else {"patch": {}} if tool_name == "set_metadata" else {}
    if tool_name == "set_pipeline":
        arguments = {
            "source": {"plugin": "not_registered", "on_success": "rows", "on_validation_failure": "discard"},
            "nodes": [],
            "edges": [],
            "outputs": [],
        }
    elif tool_name == "set_source":
        arguments = {"plugin": "csv", "options": {}, "on_success": "rows", "on_validation_failure": "discard"}
    elif tool_name == "get_plugin_schema":
        arguments = {"plugin_type": "source", "name": "csv"}
    recorder = BufferingRecorder()
    admission = AdmissionCapture.for_call(tool_name, state, session_scope=f"session:{session_id}", plugin_snapshot=snapshot)

    async def dispatch() -> ToolResult:
        return execute_tool(
            tool_name,
            arguments,
            state,
            policy_catalog,
            plugin_snapshot=snapshot,
            session_id=session_id,
            admission=admission,
            validate_arguments=True,
            raise_schema_argument_errors=True,
        )

    outcome = await dispatch_with_audit(
        recorder=recorder,
        audit=begin_dispatch("call-1", tool_name, arguments, version_before=state.version, actor="composer", admission=admission),
        do_dispatch=dispatch,
        version_after_provider=lambda result: result.updated_state.version,
        arg_error_payload_factory=lambda _exc: {"error": "unused"},
    )
    (invocation,) = recorder.invocations
    return outcome.result, invocation


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["inspect_prompt_targets", "not_registered"])
async def test_mcp_completed_refusal_sets_error_bit_and_records_result(tmp_path: Path, tool: str) -> None:
    recorder = BufferingRecorder()
    server = create_server(
        create_catalog_service(), tmp_path, recorder=recorder, runtime_preflight=None, runtime_preflight_settings_hash=None
    )
    request = CallToolRequest(
        method="tools/call",
        params=CallToolRequestParams(name=tool, arguments={"node_id": "missing"} if tool == "inspect_prompt_targets" else {}),
    )
    response = (await server.request_handlers[CallToolRequest](request)).root
    (content,) = response.content
    assert isinstance(content, TextContent)
    payload = json.loads(content.text)
    assert payload["success"] is False
    assert response.isError is True
    (invocation,) = recorder.invocations
    assert invocation.status.value == "failed"
    assert invocation.error_category is None
    assert invocation.version_after == invocation.version_before
    assert invocation.result_canonical is not None
    assert json.loads(invocation.result_canonical) == payload
    assert invocation.result_hash == hashlib.sha256(invocation.result_canonical.encode()).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["inspect_prompt_targets", "not_registered"])
async def test_web_completed_refusal_is_a_failed_dispatch(tool: str) -> None:
    result, invocation = await _web_dispatch(tool, node_id="missing" if tool == "inspect_prompt_targets" else None)
    assert result.success is False
    assert invocation.status.value == "failed"
    assert invocation.error_category is None
    assert invocation.version_before == invocation.version_after == 1
    assert invocation.result_canonical is not None
    assert json.loads(invocation.result_canonical)["success"] is False
    assert invocation.result_hash == hashlib.sha256(invocation.result_canonical.encode()).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("shape", "with_schemas"),
    [
        ("tool", False),
        ("audit", False),
        ("audit-with-visible-companion", False),
        pytest.param("audit-with-visible-companion", True, id="completed-refusal-with-schema"),
    ],
)
async def test_refusal_writer_database_and_advisor_history_round_trip(tmp_path: Path, shape: str, with_schemas: bool) -> None:
    _, invocation = await (_web_dispatch("set_source") if with_schemas else _web_dispatch("inspect_prompt_targets", node_id="missing"))
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="actor")
        service = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
        session = await service.create_session("actor", "Test", "local")
        if shape == "tool":
            parent = await service.add_message(session.id, "assistant", "Checking the draft", writer_principal="compose_loop")
            await service.add_message(
                session.id,
                "tool",
                content,
                writer_principal="compose_loop",
                tool_calls=[envelope],
                tool_call_id=invocation.tool_call_id,
                parent_assistant_id=parent.id,
            )
        elif shape == "audit-with-visible-companion":
            with fenced_operation_context(engine, session.id) as context:
                visible = VisibleToolEvent.capture(
                    context=context,
                    request_id=None,
                    tool_call_id=invocation.tool_call_id,
                    tool_name=invocation.tool_name,
                    received_arguments=None,
                    effective_arguments=invocation.arguments_canonical,
                    selected_result=invocation.result_canonical,
                    result_variant=ToolResultVariant.COMPLETED,
                    display_arguments=envelope["invocation"]["arguments_canonical"],
                    display_result=content,
                )
                await service.add_message(
                    session.id,
                    "audit",
                    content,
                    writer_principal="compose_loop",
                    tool_calls=[envelope, visible.to_envelope()],
                    session_operation_context=context,
                )
        else:
            await service.add_message(session.id, "audit", content, writer_principal="compose_loop", tool_calls=[envelope])
        current = await service.add_message(session.id, "user", "Continue", writer_principal="route_user_message")
        records = await service.get_messages(session.id, limit=None)
        decoded = decode_tool_sequence(str(tmp_path / "sessions.db"), str(session.id))
        assert any(item["tool_name"] == invocation.tool_name and str(item["result_summary"]).startswith(content[:100]) for item in decoded)
    finally:
        engine.dispose()
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(session.id),
        actor_user_id="actor",
        current_request_id=str(current.id),
        request=current.content,
        records=records,
    )
    (stored,) = (event["legacy_invocations"][0] for event in json.loads(history.events_json) if "legacy_invocations" in event)
    assert stored["status"] == "failed"
    assert json.loads(stored["result_canonical"])["success"] is False
    assert stored["result_canonical"] == content
    assert stored["result_hash"] == hashlib.sha256(content.encode()).hexdigest()

    # The staging consumer sees only the detached GET listing. Standalone
    # invocation audit rows remain available to the SQLite and Advisor readers.
    listed = [_message_response(record).model_dump(mode="json") for record in _composer_conversation_tool_or_llm_audit_messages(records)]
    if shape == "tool":
        (tool,) = (row for row in listed if row["role"] == "tool")
        (entry,) = tool["tool_calls"]
        timing, _ = _timed_invocation(entry, tool)
        assert timing == {"tool": invocation.tool_name, "status": "failed", "latency_ms": invocation.latency_ms}
    else:
        assert [row["role"] for row in listed] == ["user"]
    advisor = AdvisorTranscriptOwner(request=current.content, history=history).snapshot()
    (projected,) = (event for event in json.loads(advisor.provider_json)["events"] if "legacy_invocations" in event)
    assert projected["legacy_invocations"][0]["status"] == "failed"
    assert "recovered_read" not in projected
    if shape == "audit-with-visible-companion":
        assert projected["selected_result_retained"] is True
    if with_schemas:
        assert projected["selected_variant"] == ToolResultVariant.COMPLETED.value
        assert projected["display_variant"] == ToolResultVariant.COMPLETED.value
        original = json.loads(projected["content"])["plugin_schemas"]["source/csv"]["composer_hints"]
        assert any(hint["requires_tools"] for hint in original)
        replay = json.loads(project_hatch_transcript(advisor, frozenset()).provider_json)["events"]
        (delivered,) = (event for event in replay if "legacy_invocations" in event)
        hints = json.loads(delivered["content"])["plugin_schemas"]["source/csv"]["composer_hints"]
        assert hints == [hint["text"] for hint in original if not hint["requires_tools"]]
        assert delivered["legacy_invocations"][0]["result_hash"] == stored["result_hash"]

    envelope["invocation"]["status"] = "made_up"
    corrupted = [replace(row, tool_calls=[envelope]) if row.role in {"audit", "tool"} else row for row in records]
    with pytest.raises(AuditIntegrityError, match="Historical tool audit"):
        AdvisorTranscriptHistory.from_records(
            session_id=str(session.id),
            actor_user_id="actor",
            current_request_id=str(current.id),
            request=current.content,
            records=corrupted,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_pipeline_state", "set_metadata"])
async def test_success_is_not_inferred_from_graph_validity_or_edit_receipt(tool: str) -> None:
    result, invocation = await _web_dispatch(tool)
    assert result.success is True
    assert result.validation.is_valid is False
    if tool == "set_metadata":
        assert result.data is not None and result.data["changed_fields"] == ()
    else:
        assert invocation.version_after == invocation.version_before
    assert invocation.status.value == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "status"), [(asyncio.CancelledError(), "cancelled"), (RuntimeError("handler"), "plugin_crash")])
async def test_uncompleted_web_dispatch_keeps_its_status(error: BaseException, status: str) -> None:
    recorder = BufferingRecorder()

    async def dispatch() -> ToolResult:
        raise error

    with pytest.raises(type(error)):
        await dispatch_with_audit(
            recorder=recorder,
            audit=begin_dispatch("call-1", "inspect_prompt_targets", {"node_id": "missing"}, version_before=1, actor="composer"),
            do_dispatch=dispatch,
            version_after_provider=lambda result: result.updated_state.version,
            arg_error_payload_factory=lambda _exc: {"error": "unused"},
        )
    (invocation,) = recorder.invocations
    assert invocation.status.value == status
    assert invocation.result_canonical is invocation.result_hash is invocation.version_after is None


@pytest.mark.asyncio
async def test_private_diagnostic_and_sidecar_keep_refusal_and_verify_bindings(tmp_path: Path) -> None:
    _, invocation = await _web_dispatch("inspect_prompt_targets", node_id="missing")
    s_id, op_id = str(uuid4()), str(uuid4())
    private = build_private_tool_evidence(
        session_id=s_id,
        operation_id=op_id,
        operation_epoch=1,
        tool_call_id=invocation.tool_call_id,
        tool_name=invocation.tool_name,
        status=invocation.status.value,
        arguments_canonical=invocation.arguments_canonical,
        result_canonical=invocation.result_canonical,
    )
    envelope = private.to_envelope()
    reloaded = ComposerDiagnosticEvidence.from_envelope(
        envelope,
        expected_session_id=s_id,
        expected_operation_id=op_id,
        expected_tool_call_id=invocation.tool_call_id,
    )
    assert reloaded.status == "failed"
    assert reloaded.result.content is not None
    assert json.loads(reloaded.result.content)["success"] is False
    with pytest.raises(AuditIntegrityError):
        ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id=str(uuid4()), expected_operation_id=op_id)
    for stem in ("arguments", "result"):
        altered = private.to_envelope()
        altered["evidence"][stem]["retained_sha256"] = "0" * 64
        altered["evidence_sha256"] = hashlib.sha256(canonical_json(altered["evidence"]).encode()).hexdigest()
        with pytest.raises(AuditIntegrityError, match="payload"):
            ComposerDiagnosticEvidence.from_envelope(altered, expected_session_id=s_id, expected_operation_id=op_id)

    JsonlEventRecorder(tmp_path, lambda: s_id).record(invocation)
    path = events_sidecar_path(tmp_path, s_id)
    verify_events_sidecar_integrity(path)
    row = json.loads(path.read_text())
    assert row["status"] == "failed"
    assert json.loads(row["result_canonical"])["success"] is False
    for field in ("arguments_hash", "result_hash"):
        path.write_text(json.dumps({**row, field: "0" * 64}) + "\n")
        with pytest.raises(ValueError, match=f"{field} mismatch"):
            verify_events_sidecar_integrity(path)


@pytest.mark.parametrize("shape", ["primary", "envelope", "both", "contradictory-delta"])
@pytest.mark.asyncio
async def test_failed_dispatch_projects_as_rejected_in_conversation_and_eval(shape: str) -> None:
    _, invocation = await _web_dispatch("inspect_prompt_targets", node_id="missing")
    result, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    if shape == "contradictory-delta":
        envelope["invocation"]["version_after"] = 2
    call_id = invocation.tool_call_id
    session, parent = uuid4(), uuid4()
    if shape == "primary":
        event = VisibleToolEvent.capture(
            context=make_compose_context(session),
            request_id=None,
            tool_call_id=call_id,
            tool_name=invocation.tool_name,
            received_arguments=None,
            effective_arguments=invocation.arguments_canonical,
            selected_result=invocation.result_canonical,
            result_variant=ToolResultVariant.COMPLETED,
            display_arguments=envelope["invocation"]["arguments_canonical"],
            display_result=result,
        ).with_parent(str(parent))
        envelopes = [event.to_envelope()]
    else:
        envelopes = [envelope]
    row = ChatMessageRecord(
        id=uuid4(),
        session_id=session,
        parent_assistant_id=parent,
        role="tool",
        content=result,
        created_at=datetime.now(UTC),
        writer_principal="compose_loop",
        sequence_no=1,
        tool_call_id=call_id,
        tool_calls=envelopes,
    )
    if shape in {"envelope", "contradictory-delta"}:
        mismatched = replace(row, content="{}")
        assert _tool_call_outcomes_by_call_id([mismatched], state_versions_by_id={})[call_id].outcome.value == "rejected"
        with pytest.raises(AuditIntegrityError, match="unreadable"):
            _message_response(mismatched)
    [projected] = _tool_call_outcomes_by_call_id([row], state_versions_by_id={}).values()
    assert projected.outcome.value == "rejected"
    assert projected.applied_state_version is None
    captured_row = _message_response(row).model_dump(mode="json")
    capture = Capture(messages=[captured_row], state=None, validate=None, reviews=[], meta={})
    assert tool_outcomes(capture) == {call_id: "rejected"}
    capture.messages.append(captured_row.copy())
    assert tool_outcomes(capture) == {call_id: "unknown"}


@pytest.mark.asyncio
async def test_failed_envelope_keeps_the_producers_node_not_found_guidance() -> None:
    _, invocation = await _web_dispatch("inspect_prompt_targets", node_id="missing")
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    assert envelope["invocation"]["status"] == "failed"
    row = ChatMessageRecord(
        id=uuid4(),
        session_id=uuid4(),
        role="tool",
        content=content,
        created_at=datetime.now(UTC),
        writer_principal="compose_loop",
        sequence_no=1,
        tool_call_id=invocation.tool_call_id,
        tool_calls=[envelope],
    )
    projected = _tool_call_outcomes_by_call_id([row], state_versions_by_id={})[invocation.tool_call_id]
    assert projected.rejection is not None
    assert projected.rejection.error_code == "node_not_found"
    assert len(projected.rejection.guidance) == 2


@pytest.mark.parametrize(("payload", "error"), [({}, KeyError), ({"success": 1}, TypeError), ({"success": "false"}, TypeError)])
def test_finish_success_requires_an_explicit_boolean(payload, error) -> None:
    audit = begin_dispatch("exact-outcome", "set_pipeline", {}, version_before=1, actor="test")
    with pytest.raises(error, match="success"):
        finish_success(audit, result_payload=payload, version_after=1)


def test_advisor_disposition_preserves_its_existing_success_status() -> None:
    audit = begin_dispatch("advisor-disposition", "request_advisor_hint", {}, version_before=1, actor="test")
    payload = {"status": "BUDGET_EXHAUSTED", "budget_used": 2, "budget_remaining": 0}
    invocation = finish_advisor_disposition(audit, result_payload=payload, version_after=1)
    assert invocation.status is ComposerToolStatus.SUCCESS
    assert json.loads(invocation.result_canonical) == payload
    with pytest.raises(TypeError, match="Advisor disposition"):
        finish_advisor_disposition(audit, result_payload={"success": False}, version_after=1)


def test_argument_error_without_canonical_result_keeps_display_variant() -> None:
    invocation = finish_arg_error(
        begin_dispatch("arg-error", "list_sources", {}, version_before=1, actor="test"),
        error_class="CredentialMaterialRefused",
        error_category=ToolArgumentErrorCategory.CREDENTIAL_MATERIAL,
        error_message="credential material refused",
    )
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    public = envelope["invocation"]
    assert public["result_canonical"] is None and "result_variant" not in public
    assert public["display_result_variant"] == ToolResultVariant.ARGUMENT_ERROR.value
    assert json.loads(content)["_redaction_status"] == "arg_error"


@pytest.mark.asyncio
async def test_chat_writer_refuses_success_status_with_a_refusal_result() -> None:
    _, refusal = await _web_dispatch("inspect_prompt_targets", node_id="missing")
    historical = replace(refusal, status=ComposerToolStatus.SUCCESS)
    with pytest.raises(AuditIntegrityError, match="Successful tool invocation carries a refusal result"):
        redacted_tool_invocation_content_and_envelope(historical)


@pytest.mark.asyncio
async def test_eval_marks_pre_0821_success_status_with_refusal_result_unknown() -> None:
    _, invocation = await _web_dispatch("inspect_prompt_targets", node_id="missing")
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    record = ChatMessageRecord(
        id=uuid4(),
        session_id=uuid4(),
        role="tool",
        content=content,
        created_at=datetime.now(UTC),
        writer_principal="compose_loop",
        sequence_no=1,
        tool_call_id=invocation.tool_call_id,
        tool_calls=[envelope],
    )
    row = _message_response(record).model_dump(mode="json")
    capture = Capture(messages=[row], state=None, validate=None, reviews=[], meta={})
    assert tool_outcomes(capture) == {invocation.tool_call_id: "rejected"}
    row["tool_calls"][0]["invocation"]["status"] = "success"
    assert tool_outcomes(capture) == {invocation.tool_call_id: "unknown"}


@pytest.mark.asyncio
async def test_live_blockers_do_not_use_pre_0821_success_status_with_refusal_result() -> None:
    _, refusal = await _web_dispatch("set_pipeline")
    historical = replace(refusal, status=ComposerToolStatus.SUCCESS)
    assert failed_composition_blocker((historical,)) is None
    assert "returned success=false" not in blocking_result_from_tool_invocations((historical,))
    assert last_mutation_was_pending_proposal((historical,)) is False


@pytest.mark.asyncio
async def test_unregistered_error_code_is_absent_from_public_chat_content() -> None:
    result, invocation = await _web_dispatch("inspect_prompt_targets", node_id="missing")
    code = "unregistered_validation_code_canary"
    refusal = _failure_result(result.updated_state, "Inspection refused.", error_code=code)
    changed = finish_success(
        begin_dispatch("call-1", invocation.tool_name, {"node_id": "missing"}, version_before=1, actor="composer"),
        result_payload=refusal.to_dict(),
        version_after=1,
    )
    assert code in changed.result_canonical
    content, _ = redacted_tool_invocation_content_and_envelope(changed)
    assert json.loads(content)["success"] is False
    assert code not in content


@pytest.mark.asyncio
async def test_failed_private_tool_draft_refuses_a_tampered_result_hash(tmp_path: Path) -> None:
    _, invocation = await _web_dispatch("inspect_prompt_targets", node_id="missing")
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="actor")
        service = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
        session = await service.create_session("actor", "Private refusal", "local")
        with fenced_operation_context(engine, session.id) as context:
            private_tool_invocation_draft(invocation, session_id=str(session.id), session_operation_context=context)
            with pytest.raises(AuditIntegrityError, match="completed tool refusal hash mismatch"):
                private_tool_invocation_draft(
                    replace(invocation, result_hash="0" * 64),
                    session_id=str(session.id),
                    session_operation_context=context,
                )
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", [None, ToolResultVariant.SUBSTITUTION], ids=["missing", "selected-substitution"])
async def test_turn_writer_refuses_a_selected_result_without_its_variant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: ToolResultVariant | None
) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="actor")
        service = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
        session = await service.create_session("actor", "Missing producing variant", "local")
        result, invocation = await _web_dispatch("list_sources", session_id=str(session.id))
        call = _AdmittedToolCall(invocation.tool_call_id, _AdmittedToolFunction(invocation.tool_name, "{}"))
        authoring = PrivateToolAuthoring(call.id, call.function.name, invocation.arguments_canonical, None, call.function.arguments)
        with fenced_operation_context(engine, session.id) as context:
            evidence = TurnEvidence(
                session_id=str(session.id),
                session_operation_context=context,
                request_id="catalogue-request",
                request="List sources",
                initial_state_id=None,
                initial_state=result.updated_state,
            )
            monkeypatch.setattr(
                evidence.transcript, "current_tool_strings", lambda *_: ("{}", "{}", CONTEXT_BUDGET_TOOL_RESULT_STUB, variant)
            )
            expected = (
                pytest.raises(AuditIntegrityError, match="selected result lacks its producing variant")
                if variant is None
                else nullcontext()
            )
            with expected:
                await persist_turn_audit(
                    sessions_service=service,
                    redaction_telemetry=NoopRedactionTelemetry(),
                    tool_outcomes=(_ToolOutcome(call, result, None, None, None, 1, 1),),
                    decoded_args_by_call_id={call.id: CustodySafeArguments.of_call(call.function.name, {})},
                    private_authorings=(authoring,),
                    private_invocations=(invocation,),
                    assistant_message=_AdmittedAssistantMessage("Checking the catalogue."),
                    raw_assistant_content=None,
                    assistant_tool_calls=(call,),
                    crash_pending=False,
                    session_id=str(session.id),
                    session_operation_context=context,
                    current_state_id=None,
                    persisted_tool_call_turn=False,
                    persisted_assistant_message_id=None,
                    persisted_assistant_content=None,
                    assistant_row_uses_current_dispatch=True,
                    turn_evidence=evidence,
                )
        records = await service.get_messages(session.id, limit=None, include_private_evidence=False)
        if variant is None:
            assert records == []
        else:
            (tool_row,) = (record for record in records if record.role == "tool")
            (envelope,) = tool_row.tool_calls
            stored = json.loads(VisibleToolEvent.from_envelope(envelope).payload_json)
            assert stored["selected_result"] == CONTEXT_BUDGET_TOOL_RESULT_STUB
            assert stored["result_variant"] == variant.value
            assert stored["display_result_variant"] == ToolResultVariant.COMPLETED.value
            reloaded = await service.get_messages(session.id, limit=None)
            (private,) = (record for record in reloaded if record.role == "audit")
            assert private.tool_calls is not None and invocation.admission is not None
            decoded = ComposerDiagnosticEvidence.from_envelope(private.tool_calls[0], expected_session_id=str(session.id))
            assert decoded.admission is not None and decoded.admission.reference == invocation.admission.reference
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_turn_writer_refuses_a_failed_outcome_with_a_changed_revision(tmp_path: Path) -> None:
    result, invocation = await _web_dispatch("inspect_prompt_targets", node_id="missing")
    call = _AdmittedToolCall(invocation.tool_call_id, _AdmittedToolFunction(invocation.tool_name, '{"node_id":"missing"}'))
    authoring = PrivateToolAuthoring(call.id, call.function.name, invocation.arguments_canonical, None, call.function.arguments)
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="actor")
        service = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
        session = await service.create_session("actor", "Turn refusal", "local")
        with (
            fenced_operation_context(engine, session.id) as context,
            pytest.raises(AuditIntegrityError, match="Completed tool refusal has inconsistent turn outcome metadata"),
        ):
            await persist_turn_audit(
                sessions_service=service,
                redaction_telemetry=NoopRedactionTelemetry(),
                tool_outcomes=(_ToolOutcome(call, result, None, None, None, 1, 2),),
                decoded_args_by_call_id={call.id: CustodySafeArguments.of_call(call.function.name, {"node_id": "missing"})},
                private_authorings=(authoring,),
                private_invocations=(invocation,),
                assistant_message=_AdmittedAssistantMessage("Checking the draft."),
                raw_assistant_content=None,
                assistant_tool_calls=(call,),
                crash_pending=False,
                session_id=str(session.id),
                session_operation_context=context,
                current_state_id=None,
                persisted_tool_call_turn=False,
                persisted_assistant_message_id=None,
                persisted_assistant_content=None,
                assistant_row_uses_current_dispatch=True,
            )
        assert await service.get_messages(session.id, limit=None) == []
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_failed_pipeline_dispatch_has_no_recovery_or_terminal_authority() -> None:
    result, invocation = await _web_dispatch("set_pipeline")
    assert result.success is False
    assert invocation.status.value == "failed"
    _, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    assert _pipeline_dispatch_recovery_from_envelope(json.loads(json.dumps(envelope)), expected_tool_call_id="call-1") is None
    with pytest.raises(AuditIntegrityError, match="requires a successful dispatch"):
        PipelineDispatchAuditBinding.from_invocation(invocation)
    with pytest.raises(AuditIntegrityError, match="requires a successful dispatch"):
        PipelineDispatchAuditBinding.from_persisted_envelope(envelope)
    envelope["invocation"]["status"] = "made_up"
    with pytest.raises(AuditIntegrityError, match="status is malformed"):
        _pipeline_dispatch_recovery_from_envelope(json.loads(json.dumps(envelope)), expected_tool_call_id="call-1")


@pytest.mark.parametrize(
    ("status", "payload", "expected_failure", "expected_result"),
    [
        (
            ComposerToolStatus.FAILED,
            {"success": False, "validation": {"errors": [{"message": "invalid source"}]}, "error": "fallback"},
            "set_pipeline returned success=false: invalid source",
            "set_pipeline returned success=false: invalid source",
        ),
        (
            ComposerToolStatus.FAILED,
            {"success": False, "error": "missing output"},
            "set_pipeline returned success=false: missing output",
            "set_pipeline returned success=false: missing output",
        ),
        (ComposerToolStatus.FAILED, {"success": False}, "set_pipeline returned success=false.", "set_pipeline returned success=false."),
        (ComposerToolStatus.FAILED, {}, None, None),
        (ComposerToolStatus.FAILED, {"success": 0}, None, None),
        (ComposerToolStatus.FAILED, {"success": None}, None, None),
        (ComposerToolStatus.FAILED, {"success": True, "data": {"status": "APPROVAL_REQUIRED"}}, None, None),
        (ComposerToolStatus.FAILED, [], None, None),
        (ComposerToolStatus.SUCCESS, [], None, "the model ended the turn without calling any build/edit tool."),
        (
            ComposerToolStatus.SUCCESS,
            {"success": True},
            None,
            "set_pipeline succeeded without mutating CompositionState (version stayed 1).",
        ),
        (ComposerToolStatus.SUCCESS, {"success": 1}, None, "the model ended the turn without calling any build/edit tool."),
        (
            ComposerToolStatus.SUCCESS,
            {"success": True, "data": {"status": "APPROVAL_REQUIRED"}},
            "set_source returned success=false: earlier refusal",
            "set_pipeline succeeded without mutating CompositionState (version stayed 1).",
        ),
    ],
)
def test_completed_invocation_blockers(
    status: ComposerToolStatus, payload: object, expected_failure: str | None, expected_result: str | None
) -> None:
    invocation = finish_success(
        begin_dispatch("edit", "set_pipeline", {}, version_before=1, actor="test"),
        result_payload={"success": status is ComposerToolStatus.SUCCESS},
        version_after=1,
    )
    text = canonical_json(payload)
    invocations: tuple[ComposerToolInvocation, ...] = (
        replace(invocation, result_canonical=text, result_hash=hashlib.sha256(text.encode()).hexdigest()),
    )
    if status is ComposerToolStatus.SUCCESS and expected_failure is not None:
        earlier = finish_success(
            begin_dispatch("source", "set_source", {}, version_before=1, actor="test"),
            result_payload={"success": False, "error": "earlier refusal"},
            version_after=1,
        )
        invocations = (earlier, *invocations)
    if expected_result is None:
        for reader in (failed_composition_blocker, blocking_result_from_tool_invocations):
            with pytest.raises(AuditIntegrityError) as exc:
                reader(invocations)
            assert str(exc.value) == "Failed composer invocation is missing its refusal payload"
        return
    assert failed_composition_blocker(invocations) == expected_failure
    assert blocking_result_from_tool_invocations(invocations) == expected_result


@pytest.mark.asyncio
async def test_failed_edit_keeps_its_leading_validation_reason_and_is_not_pending_approval() -> None:
    result, invocation = await _web_dispatch("set_pipeline")
    leading, *_ = result.validation.errors
    assert leading.error_code == "plugin_not_installed"
    assert last_mutation_was_pending_proposal((invocation,)) is False
    assert failed_composition_blocker((invocation,)) == f"set_pipeline returned success=false: {leading.message}"
    cancelled = replace(invocation, status=type(invocation.status).CANCELLED, result_canonical=None, result_hash=None, version_after=None)
    assert failed_composition_blocker((cancelled,)) is None


@pytest.mark.asyncio
async def test_failed_public_tool_row_refuses_a_tampered_result_hash() -> None:
    _, invocation = await _web_dispatch("inspect_prompt_targets", node_id="missing")
    damaged = replace(invocation, result_hash="0" * 64)
    with pytest.raises(AuditIntegrityError, match="completed tool refusal hash mismatch"):
        redacted_tool_invocation_content_and_envelope(damaged)


@pytest.mark.asyncio
async def test_mcp_pre_admission_argument_error_is_not_a_domain_refusal(tmp_path: Path) -> None:
    recorder = BufferingRecorder()
    server = create_server(
        create_catalog_service(), tmp_path, recorder=recorder, runtime_preflight=None, runtime_preflight_settings_hash=None
    )
    response = await server.request_handlers[CallToolRequest](
        CallToolRequest(method="tools/call", params=CallToolRequestParams(name="inspect_prompt_targets", arguments={"node_id": 42}))
    )
    assert response.root.isError is True
    (invocation,) = recorder.invocations
    assert invocation.status.value == "arg_error"
    assert invocation.error_category is not None
    assert invocation.version_after is None


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_result", [_embedded_probe_result, _stdio_probe_result], ids=["embedded", "stdio"])
async def test_mcp_probe_keeps_domain_payload_distinct_from_transport_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_result
) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    handler = server.request_handlers[CallToolRequest]
    refused = await handler(
        CallToolRequest(method="tools/call", params=CallToolRequestParams(name="inspect_prompt_targets", arguments={"node_id": "missing"}))
    )
    assert refused.root.isError is True
    assert probe_result(refused.root) == json.loads(refused.root.content[0].text)
    invalid = await handler(
        CallToolRequest(method="tools/call", params=CallToolRequestParams(name="inspect_prompt_targets", arguments={"node_id": 12}))
    )
    assert invalid.root.isError is True
    # Refused arguments are a tool result too: the same typed body every caller gets.
    assert probe_result(invalid.root) == {
        "success": False,
        "error_code": "schema_validation",
        "error": "Tool 'inspect_prompt_targets' arguments do not match the declared schema.",
        "validation_errors": [{"loc": ["node_id"], "msg": "Value has invalid type", "type": "invalid_type"}],
    }

    def unexpected_validation_failure(*args, **kwargs):
        raise RuntimeError("Synthetic argument validator fault")

    monkeypatch.setattr(mcp_server, "_validate_tool_arguments", unexpected_validation_failure)
    crashed = await handler(
        CallToolRequest(method="tools/call", params=CallToolRequestParams(name="inspect_prompt_targets", arguments={"node_id": "missing"}))
    )
    assert crashed.root.isError is True
    assert probe_result(crashed.root) == {"transport_error": crashed.root.content[0].text}


@pytest.mark.asyncio
async def test_mcp_exception_escaping_argument_validation_is_audited_as_plugin_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_validation_failure(*args, **kwargs):
        raise RuntimeError("Synthetic argument validator fault")

    monkeypatch.setattr(mcp_server, "_validate_tool_arguments", unexpected_validation_failure)
    recorder = BufferingRecorder()
    server = create_server(
        create_catalog_service(), tmp_path, recorder=recorder, runtime_preflight=None, runtime_preflight_settings_hash=None
    )
    response = await server.request_handlers[CallToolRequest](
        CallToolRequest(method="tools/call", params=CallToolRequestParams(name="inspect_prompt_targets", arguments={"node_id": "missing"}))
    )
    assert response.root.isError is True
    (invocation,) = recorder.invocations
    assert invocation.status is ComposerToolStatus.PLUGIN_CRASH
    assert invocation.error_class == "RuntimeError"
    assert invocation.result_canonical is invocation.result_hash is invocation.version_after is None


@pytest.mark.asyncio
async def test_mcp_cancelled_preflight_is_not_a_completed_dispatch(tmp_path: Path) -> None:
    recorder = BufferingRecorder()
    coordinator = RuntimePreflightCoordinator()
    started = asyncio.Event()
    release = asyncio.Event()

    async def preflight(_state: CompositionState) -> ValidationResult:
        started.set()
        await release.wait()
        return ValidationResult(
            is_valid=True,
            checks=[],
            errors=[],
            readiness=ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[]),
        )

    server = create_server(
        create_catalog_service(),
        tmp_path,
        recorder=recorder,
        runtime_preflight=preflight,
        runtime_preflight_settings_hash="a" * 64,
        runtime_preflight_coordinator=coordinator,
    )
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name="preview_pipeline", arguments={}))
    call = asyncio.ensure_future(server.request_handlers[CallToolRequest](request))
    await started.wait()
    call.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await call
    finally:
        release.set()
        await coordinator.seal_and_join()
    (invocation,) = recorder.invocations
    assert invocation.status.value == "cancelled"
    assert invocation.version_after is invocation.result_canonical is invocation.result_hash is None
