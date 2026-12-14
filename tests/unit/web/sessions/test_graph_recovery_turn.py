"""Recovery crosses real admission, turn ownership and atomic terminal storage."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from functools import partial
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.audit import begin_dispatch, finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.availability import ComposerAvailability
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.graph_recovery import GraphRecoveryIntent
from elspeth.web.composer.protocol import ComposerResult, ComposerService, GraphRecoveryResponse
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.stored_tool_invocation import EarlierReleaseStoredToolInvocationError
from elspeth.web.sessions.graph_recovery import checkpoint_data
from elspeth.web.sessions.models import chat_messages_table, composition_states_table
from elspeth.web.sessions.schemas import MessageWithStateResponse
from tests.fixtures.resource_identity import PARK_UUID_SPELLINGS, case_bearing_uuid, park_uuid_spelling
from tests.helpers.composer_operations import SettledComposerOperation, message_body, settle_composer_operation
from tests.helpers.session_fences import fenced_operation_context
from tests.integration.web.conftest import _build_audit_readiness_app, _lifespan_test_client, _seed_session_with_state_async
from tests.unit.web.composer._helpers import _make_settings
from tests.unit.web.composer.test_compose_loop_interpretation_review_dispatch import _build_composer
from tests.unit.web.composer.test_compose_loop_persistence import _tool_batch_response
from tests.unit.web.composer.test_pipeline_planner import _response_with_call_id
from tests.unit.web.sessions.test_composer_recovery_security import _park
from tests.unit.web.sessions.test_routes import _EMPTY_STATE, _make_app
from tests.unit.web.sessions.test_run_composer_turn import _run, _running_job, _seed_output_only_draft


async def _seed_recovery_tool_history(app, service, session_id):
    invocation = finish_success(
        begin_dispatch("stored-call", "get_pipeline_state", {}, version_before=1, actor="composer"),
        result_payload={"success": True},
        version_after=1,
    )
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    with fenced_operation_context(app.state.session_engine, session_id) as context:
        stored = await service.add_message(
            session_id, "audit", content, writer_principal="compose_loop", tool_calls=[envelope], session_operation_context=context
        )
    return stored, envelope


def test_route_recovers_malformed_head_even_with_corrupt_tool_history(tmp_path):
    app = _build_audit_readiness_app(tmp_path, authed_user_id="alice")
    service = app.state.session_service
    composer = create_autospec(ComposerService, instance=True)
    intent = GraphRecoveryIntent("reset_to_safe_checkpoint", "Please choose the input.", None, "recover-call")
    composer.compose_recovery.return_value = GraphRecoveryResponse(intent=intent, llm_calls=(), tool_invocations=())

    async def seed():
        session_id = await _seed_session_with_state_async(app, user_id="alice")
        initial = await service.get_current_state(session_id)
        assert initial is not None
        stored, envelope = await _seed_recovery_tool_history(app, service, session_id)
        envelope["invocation"]["display_result_variant"] = "unexpected_variant"
        with app.state.session_engine.begin() as conn:
            conn.execute(update(chat_messages_table).where(chat_messages_table.c.id == str(stored.id)).values(tool_calls=[envelope]))
        return session_id, initial.id

    with _lifespan_test_client(app) as client:
        app.state.composer_service = composer
        session_id, initial_id = asyncio.run(seed())
        path = f"/api/sessions/{session_id}/messages"

        def send(content: str) -> SettledComposerOperation:
            body = message_body(content, state_id=initial_id)
            accepted = client.post(path, json=body)
            assert accepted.status_code == 202, accepted.text
            terminal = client.run_in_one_loop(partial(settle_composer_operation, session_id=session_id, operation_id=body["operation_id"]))
            # The owner keeps custody for a moment after the row reads terminal (watcher join, lease release).
            # Leaving the lifespan inside that window cancels a live owner, so wait for the worker to own no job.
            deadline = time.monotonic() + 10.0
            while app.state.composer_async_worker._jobs:
                assert time.monotonic() < deadline, "the composer worker still owns the operation"
                time.sleep(0.005)
            return SettledComposerOperation(accepted, terminal)

        ordinary = send("Continue the draft.")
        assert ordinary.final.json()["status"] == "failed"
        status, error = ordinary.error()
        assert status == 500
        assert error["error_type"] == "audit_integrity_error"
        composer.compose.assert_not_awaited()
        composer.compose_recovery.assert_not_awaited()

        with app.state.session_engine.begin() as conn:
            conn.execute(
                update(composition_states_table)
                .where(composition_states_table.c.id == str(initial_id))
                .values(nodes={"invalid": "not a state envelope"})
            )
        recovery = send("Recover the draft.")
        assert recovery.final.json()["status"] == "completed"
        result = recovery.result()
        assert result["message"]["content"] == intent.message
        assert result["recovery_notice"] is not None
        assert result["state"]["id"] != str(initial_id)
        composer.compose.assert_not_awaited()
        composer.compose_recovery.assert_awaited_once()
        assert composer.compose_recovery.await_args.kwargs["recovery_context"].malformed_head


@pytest.mark.asyncio
async def test_malformed_head_reaches_recovery_and_commits_chat_without_validation(tmp_path, monkeypatch):
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Recovery", "local")
    initial = await service.save_composition_state(session.id, checkpoint_data(_EMPTY_STATE), provenance="session_seed")
    composer = create_autospec(ComposerService, instance=True)
    intent = GraphRecoveryIntent("reset_to_safe_checkpoint", "Which input should we use?", None, "recover-call")
    composer.compose_recovery.return_value = GraphRecoveryResponse(intent=intent, llm_calls=(), tool_invocations=())
    app.state.composer_service = composer

    def forbid_validation(_state):
        raise AssertionError("Recovery must not invoke construction validation")

    async with _running_job(app, service, session.id, kind="compose_message", content="Recover and let us discuss the input.") as job:
        with app.state.session_engine.begin() as conn:
            conn.execute(
                update(composition_states_table)
                .where(composition_states_table.c.id == str(initial.id))
                .values(nodes={"invalid": "not a state envelope"})
            )
        monkeypatch.setattr(CompositionState, "validate", forbid_validation)
        record = await _run(app, job)
        assert job.observation.audit_cohort_durable

    assert record.status == "completed"
    response = MessageWithStateResponse.model_validate_json(record.result_json)
    assert response.message.content == intent.message
    assert response.recovery_notice is not None
    assert "empty authoring workspace" in response.recovery_notice.content
    assert response.state is not None
    assert response.state.id != str(initial.id)
    assert response.state.version == initial.version + 1
    assert response.state.is_valid is False
    assert response.state.composer_meta is None
    composer.compose.assert_not_called()
    composer.compose_recovery.assert_awaited_once()
    assert composer.compose_recovery.await_args.kwargs["recovery_context"].malformed_head
    with app.state.session_engine.begin() as conn:
        original = conn.execute(
            select(composition_states_table.c.nodes).where(composition_states_table.c.id == str(initial.id))
        ).scalar_one()
    assert original == {"invalid": "not a state envelope"}
    messages = await service.get_messages(session.id, limit=None)
    assert len([row for row in messages if str(row.id) == response.message.id]) == 1
    assert len([row for row in messages if str(row.id) == response.recovery_notice.id]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_head", [True, False], ids=["recovery", "ordinary-refuses"])
@pytest.mark.parametrize("damage", ["earlier-release", "corrupt"])
async def test_only_ordinary_turn_requires_advisor_history_tool_variants(tmp_path, malformed_head, damage):
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Stored tool history", "local")
    initial = await service.save_composition_state(session.id, checkpoint_data(_EMPTY_STATE), provenance="session_seed")
    stored, envelope = await _seed_recovery_tool_history(app, service, session.id)

    composer = create_autospec(ComposerService, instance=True)
    intent = GraphRecoveryIntent("reset_to_safe_checkpoint", "Please choose the input.", None, "recover-call")
    composer.compose_recovery.return_value = GraphRecoveryResponse(intent=intent, llm_calls=(), tool_invocations=())
    app.state.composer_service = composer

    async with _running_job(app, service, session.id, kind="compose_message", content="Help with the draft.") as job:
        if damage == "earlier-release":
            del envelope["invocation"]["display_result_variant"]
        else:
            envelope["invocation"]["display_result_variant"] = "unexpected_variant"
        with app.state.session_engine.begin() as conn:
            conn.execute(update(chat_messages_table).where(chat_messages_table.c.id == str(stored.id)).values(tool_calls=[envelope]))
            if malformed_head:
                conn.execute(
                    update(composition_states_table)
                    .where(composition_states_table.c.id == str(initial.id))
                    .values(nodes={"invalid": "not a state envelope"})
                )
        if malformed_head:
            record = await _run(app, job)
            assert record.status == "completed"
            response = MessageWithStateResponse.model_validate_json(record.result_json)
            assert response.message.content == intent.message
            assert response.recovery_notice is not None
            composer.compose_recovery.assert_awaited_once()
        else:
            expected_error = EarlierReleaseStoredToolInvocationError if damage == "earlier-release" else AuditIntegrityError
            with pytest.raises(expected_error):
                await _run(app, job)
            composer.compose_recovery.assert_not_awaited()
        composer.compose.assert_not_awaited()


@pytest.mark.asyncio
async def test_requested_missing_park_finishes_with_trusted_refusal_not_model_success(tmp_path):
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Recovery refusal", "local")
    composer = create_autospec(ComposerService, instance=True)
    intent = GraphRecoveryIntent("restore_parked_graph", "I restored it successfully.", str(uuid4()), "restore-call")
    composer.compose.return_value = ComposerResult(message=intent.message, state=_EMPTY_STATE, graph_recovery_intent=intent)
    app.state.composer_service = composer
    async with _running_job(app, service, session.id, kind="compose_message", content="Restore the parked graph.") as job:
        record = await _run(app, job)
    response = MessageWithStateResponse.model_validate_json(record.result_json)
    assert response.state is None
    assert intent.message not in response.message.content
    assert response.message.raw_content is None
    stored = await service.get_messages(session.id, limit=None)
    assert next(row for row in stored if str(row.id) == response.message.id).raw_content == ""
    assert all(segment.kind == "trusted_system_notice" for segment in response.message.segments)
    assert response.recovery_notice is not None
    assert "did not complete" in response.recovery_notice.content
    composer.compose.assert_awaited_once()
    composer.compose_recovery.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_head", [False, True])
@pytest.mark.parametrize("spelling", PARK_UUID_SPELLINGS)
@pytest.mark.parametrize("foreign_target", [False, True])
async def test_refused_provider_recovery_retains_exact_private_control_and_physical_binding(
    tmp_path, monkeypatch, malformed_head, spelling, foreign_target
):
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Private recovery audit", "local")
    initial = await _seed_output_only_draft(app, service, session.id)
    composer = _build_composer(tmp_path, service)
    monkeypatch.setattr(composer, "_availability", ComposerAvailability(True, "anthropic/claude-opus-4-7", "anthropic"))
    app.state.composer_service = composer
    if foreign_target:
        foreign_session = await service.create_session("alice", "Foreign park", "local")
        foreign_state = await service.save_composition_state(foreign_session.id, checkpoint_data(_EMPTY_STATE), provenance="session_seed")
        inaccessible = _park(app.state.session_engine, foreign_session.id, foreign_state.id)
    else:
        inaccessible = str(case_bearing_uuid())
    arguments = {"park_id": park_uuid_spelling(inaccessible, spelling), "message": "I restored the previous draft successfully."}

    async def provider(*args, **kwargs):
        return _tool_batch_response(("private-restore", "restore_parked_graph", arguments))

    monkeypatch.setattr("litellm.acompletion", provider)
    async with _running_job(app, service, session.id, kind="compose_message", content="Restore the parked graph.") as job:
        if malformed_head:
            with app.state.session_engine.begin() as conn:
                conn.execute(
                    update(composition_states_table)
                    .where(composition_states_table.c.id == str(initial.id))
                    .values(nodes={"invalid": "not a state envelope"})
                )
        record = await _run(app, job)
    response = MessageWithStateResponse.model_validate_json(record.result_json)
    assert record.status == "completed"
    expected_assistant = (
        "\n\n---\n\n[ELSPETH-SYSTEM] The requested graph recovery did not complete. Choose another saved draft or clarify how to continue."
    )
    expected_notice = (
        "Graph recovery did not complete: the requested draft could not be preserved or restored. The current graph is unchanged."
    )
    if malformed_head:
        expected_notice += " The previous stored graph or its completion metadata could not be decoded; its historical row was preserved."
    assert response.message.content == expected_assistant
    assert response.recovery_notice is not None
    assert response.recovery_notice.content == expected_notice
    for public_text in (response.message.content, response.recovery_notice.content):
        assert arguments["message"] not in public_text
        assert inaccessible not in public_text
        assert arguments["park_id"] not in public_text
    with app.state.session_engine.connect() as conn:
        assert conn.execute(
            select(composition_states_table.c.id).where(composition_states_table.c.session_id == str(session.id))
        ).scalars().all() == [str(initial.id)]
    rows = await service.get_messages(session.id, limit=None)
    private = [
        ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id))
        for row in rows
        if row.tool_calls and row.tool_calls[0].get("_kind") == "composer_diagnostic_evidence"
    ]
    (received,) = [item for item in private if item.tool_name == "restore_parked_graph"]
    assert json.loads(received.arguments.content) == arguments
    assert received.operation_id == record.session_operation_id
    assert received.operation_epoch == record.session_operation_epoch
    facts = json.loads(received.result.content)
    assert facts["provider_tool_call_id"] == "private-restore"
    assert facts["physical_call_id"]
    public = await service.get_messages(session.id, limit=None, include_private_evidence=False)
    assert all(not row.tool_calls or all(slot.get("_kind") != "composer_diagnostic_evidence" for slot in row.tool_calls) for row in public)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["freeform", "planner", "malformed-head"])
@pytest.mark.parametrize("dialect", [ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT])
@pytest.mark.parametrize("spelling", PARK_UUID_SPELLINGS)
async def test_provider_park_alias_restores_exact_advertised_graph_and_retains_raw_evidence(
    tmp_path, monkeypatch, entry, dialect, spelling
):
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Park aliases", "local")
    target_graph = replace(_EMPTY_STATE, metadata=PipelineMetadata(name="Exact parked draft", description="Unfinished work"))
    target = await service.save_composition_state(session.id, checkpoint_data(target_graph), provenance="session_seed")
    park_id = _park(app.state.session_engine, session.id, target.id)
    if entry == "planner":
        initial = await service.save_composition_state(session.id, checkpoint_data(_EMPTY_STATE), provenance="session_seed")
    else:
        initial = await _seed_output_only_draft(app, service, session.id)
    model = "openrouter/openai/gpt-4o" if dialect is ToolContractDialect.OPENAI_STRICT else "anthropic/claude-opus-4-7"
    composer = ComposerServiceImpl.for_trained_operator(
        catalog=app.state.catalog_service,
        settings=_make_settings(data_dir=tmp_path, composer_model=model),
        sessions_service=service,
        session_engine=app.state.session_engine,
    )
    assert composer._planner_dialect is dialect
    monkeypatch.setattr(
        composer, "_availability", ComposerAvailability(True, model, "openrouter" if "openrouter" in model else "anthropic")
    )
    app.state.composer_service = composer
    arguments = {"park_id": park_uuid_spelling(park_id, spelling), "message": " \tLet's edit that draft.\n"}
    requests = []

    async def provider(*args, **kwargs):
        requests.append(kwargs)
        definitions = {tool["function"]["name"]: tool["function"] for tool in kwargs["tools"]}
        assert "restore_parked_graph" in definitions
        assert definitions["restore_parked_graph"].get("strict", False) is (dialect is ToolContractDialect.OPENAI_STRICT)
        assert ("emit_pipeline_proposal" in definitions) is (entry == "planner")
        if entry == "malformed-head":
            assert set(definitions) == {"handoff_to_user", "restore_parked_graph"}
        assert park_id in json.dumps(kwargs["messages"])
        assert str(target.id) in json.dumps(kwargs["messages"])
        return _response_with_call_id("alias-restore", "restore_parked_graph", arguments)

    original_validate = CompositionState.validate

    def forbid_restored_validation(state):
        if state.metadata == target_graph.metadata:
            raise AssertionError("Graph restoration grants no execution validation")
        return original_validate(state)

    monkeypatch.setattr("litellm.acompletion", provider)
    async with _running_job(app, service, session.id, kind="compose_message", content="Restore the advertised parked draft.") as job:
        if entry == "malformed-head":
            with app.state.session_engine.begin() as conn:
                conn.execute(
                    update(composition_states_table).where(composition_states_table.c.id == str(initial.id)).values(nodes={"bad": True})
                )
        monkeypatch.setattr(CompositionState, "validate", forbid_restored_validation)
        record = await _run(app, job)
        assert job.observation.audit_cohort_durable
    assert len(requests) == 1
    assert record.status == "completed"
    response = MessageWithStateResponse.model_validate_json(record.result_json)
    assert response.message.content == arguments["message"]
    assert response.recovery_notice is not None and "did not complete" not in response.recovery_notice.content
    assert response.state is not None
    assert response.state.id not in {str(initial.id), str(target.id)}
    assert response.state.version == initial.version + 1
    assert response.state.derived_from_state_id == str(target.id)
    assert response.state.metadata == target_graph.to_dict()["metadata"]
    assert response.state.is_valid is False and response.state.composer_meta is None
    restored = await service.get_current_state(session.id)
    assert str(restored.id) == response.state.id
    assert restored.derived_from_state_id == target.id
    with app.state.session_engine.connect() as conn:
        assert (
            conn.execute(
                select(composition_states_table.c.provenance).where(composition_states_table.c.id == str(restored.id))
            ).scalar_one()
            == "graph_recovery"
        )
    assert restored.outputs == () and restored.nodes == ()
    rows = await service.get_messages(session.id, limit=None)
    private = [
        ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id))
        for row in rows
        if row.tool_calls and row.tool_calls[0].get("_kind") == "composer_diagnostic_evidence"
    ]
    received_calls = [
        (item, json.loads(item.result.content))
        for item in private
        if item.status == "received_response" and item.result.content is not None
    ]
    ((received, facts),) = [(item, facts) for item, facts in received_calls if facts.get("provider_tool_call_id") == "alias-restore"]
    assert json.loads(received.arguments.content) == arguments
    assert received.operation_id == record.session_operation_id
    assert received.operation_epoch == record.session_operation_epoch
    assert facts["provider_tool_name"] == "restore_parked_graph" and facts["physical_call_id"]
    assert received.tool_name == "restore_parked_graph"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["handoff_to_user", "hallucinated_tool"])
async def test_planner_received_tool_category_is_persisted(tmp_path, monkeypatch, tool_name):
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Receipt classification", "local")
    await service.save_composition_state(session.id, checkpoint_data(_EMPTY_STATE), provenance="session_seed")
    model = "anthropic/claude-opus-4-7"
    composer = ComposerServiceImpl.for_trained_operator(
        catalog=app.state.catalog_service,
        settings=_make_settings(data_dir=tmp_path, composer_model=model),
        sessions_service=service,
        session_engine=app.state.session_engine,
    )
    monkeypatch.setattr(composer, "_availability", ComposerAvailability(True, model, "anthropic"))
    app.state.composer_service = composer
    requests = []

    async def provider(*args, **kwargs):
        requests.append(kwargs)
        return _response_with_call_id("category-call", tool_name, {"action": "reset_to_turn_start", "message": "Let's clarify the input."})

    monkeypatch.setattr("litellm.acompletion", provider)
    async with _running_job(app, service, session.id, kind="compose_message", content="Let's clarify the input.") as job:
        if tool_name == "hallucinated_tool":
            with pytest.raises(HTTPException) as refused:
                await _run(app, job)
            assert refused.value.status_code == 502
            assert refused.value.detail["planner_code"] == "DISCOVERY_ONLY"
        else:
            await _run(app, job)
        assert job.observation.audit_cohort_durable
    assert len(requests) == 1
    rows = await service.get_messages(session.id, limit=None)
    private = [
        ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id))
        for row in rows
        if row.tool_calls and row.tool_calls[0].get("_kind") == "composer_diagnostic_evidence"
    ]
    (received,) = [
        item
        for item in private
        if item.status == "received_response"
        and item.result.content is not None
        and json.loads(item.result.content).get("provider_tool_call_id") == "category-call"
    ]
    assert received.tool_name == ("unknown_tool" if tool_name == "hallucinated_tool" else tool_name)
    assert received.operation_id == job.lease.context.fence.operation_id
    assert received.operation_epoch == job.lease.context.fence.operation_epoch


@pytest.mark.asyncio
async def test_reload_exposes_only_scalar_head_when_graph_cannot_hydrate(tmp_path):
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Broken graph", "local")
    state = await service.save_composition_state(session.id, checkpoint_data(_EMPTY_STATE), provenance="session_seed")
    with app.state.session_engine.begin() as conn:
        conn.execute(
            update(composition_states_table).where(composition_states_table.c.id == str(state.id)).values(nodes={"sensitive": "bad"})
        )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/sessions/{session.id}/state")
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["error_type"] == "composition_state_unavailable"
        assert detail["state_id"] == str(state.id)
        assert detail["version"] == state.version
        assert "sensitive" not in response.text
        head = await client.get(f"/api/sessions/{session.id}/state/head")
        assert head.status_code == 200
        assert head.json() == {"state_id": str(state.id), "version": state.version}
