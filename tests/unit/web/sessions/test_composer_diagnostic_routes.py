"""Private Composer evidence has an explicit, attributed read boundary."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update

from elspeth.contracts.composer_admission import AdmissionScope, AdmittedOperation
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.core.canonical import canonical_json
from elspeth.web.composer.audit import PrivateCandidateStatus, PrivateCandidateWithoutResult, PrivatePlannerCandidate
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence, build_private_tool_evidence, diagnostic_evidence_identity
from elspeth.web.composer.planning_application import PlanningApplication
from elspeth.web.sessions._persist_payload import AuditMessageDraft
from elspeth.web.sessions.models import chat_messages_table
from elspeth.web.sessions.routes._helpers import _composer_chat_history
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.composer_effect_receipts import seed_create_effect_receipts
from tests.helpers.session_fences import acquire_compose_context, fenced_operation_context
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.sessions.test_record_audit_grade_view import _get


@pytest.mark.asyncio
async def test_audit_export_returns_owner_receipts_and_records_each_read(test_client: SyncASGITestClient) -> None:
    service = test_client.app.state.session_service
    session = await service.create_session("alice", "Audit export", "local")
    with fenced_operation_context(test_client.app.state.phase3_engine, session.id) as context:
        await seed_create_effect_receipts(service, context, {"call_export": None})
    path = f"/api/sessions/{session.id}/audit-export"
    assert service.list_audit_access_log(session_id=str(session.id)) == []

    for count in (1, 2):
        response = await _get(test_client, path)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        body = response.json()
        assert set(body) == {"composer_effect_receipts"}
        (finding,) = body["composer_effect_receipts"]
        assert set(finding) == {"receipt", "outcome", "evidence_id"}
        assert finding["outcome"] == "missing_evidence"
        assert finding["evidence_id"] is None
        receipt = finding["receipt"]
        assert set(receipt) == {
            "session_id",
            "operation_id",
            "operation_epoch",
            "provider_attempt_id",
            "user_message_id",
            "tool_call_id",
            "tool_name",
            "blob_id",
            "effect_kind",
            "admission_reference",
            "arguments_hash",
            "result_snapshot",
            "result_hash",
            "candidate_evidence_id",
            "proposal_locator",
            "created_at",
        }
        assert (receipt["session_id"], receipt["tool_call_id"], receipt["tool_name"], receipt["effect_kind"]) == (
            str(session.id),
            "call_export",
            "create_blob",
            "create",
        )
        snapshot = receipt["result_snapshot"]
        assert set(snapshot) == {"blob_id", "content_hash", "size_bytes", "status"}
        assert (snapshot["blob_id"], snapshot["size_bytes"], snapshot["status"]) == (receipt["blob_id"], 1, "ready")
        accesses = service.list_audit_access_log(session_id=str(session.id))
        assert len(accesses) == count
        assert all((row.request_path, row.requesting_principal, row.query_args) == (path, "alice", {}) for row in accesses)


@pytest.mark.asyncio
async def test_audit_export_refuses_a_non_owner_before_disclosure(test_client: SyncASGITestClient) -> None:
    service = test_client.app.state.session_service
    with test_client.app.state.phase3_engine.begin() as conn:
        ensure_test_identity(conn, identity_id="bob")
    session = await service.create_session("bob", "Private audit export", "local")

    response = await _get(test_client, f"/api/sessions/{session.id}/audit-export")

    assert response.status_code == 404
    assert response.json()["detail"] == "Session not found"
    assert service.list_audit_access_log(session_id=str(session.id)) == []


@pytest.mark.asyncio
async def test_private_admission_follows_the_exact_planner_attempt(test_client: SyncASGITestClient) -> None:
    from tests.unit.web.composer.test_operation_outcome_persistence import _web_dispatch

    service = test_client.app.state.session_service
    session = await service.create_session("alice", "Planner admission", "local")
    _, discovery = await _web_dispatch("list_sources", session_id=str(session.id))
    assert discovery.admission is not None
    scope = AdmissionScope(stable_hash({"session_scope": f"session:{session.id}"}), 1, "b" * 64, None, None)
    operation = AdmittedOperation("emit_pipeline_proposal", "c" * 64, scope)
    received = PrivatePlannerCandidate(
        diagnostic_evidence_identity("planner-candidate", "request:1:shared"),
        "shared",
        operation.tool_name,
        '{"pipeline":{}}',
        '{"pipeline":{}}',
        '{"pipeline":{}}',
    )
    accepted = replace(
        received,
        evidence_id=diagnostic_evidence_identity("planner-candidate", "request:2:shared"),
        disposition=PrivateCandidateWithoutResult(PrivateCandidateStatus.ACCEPTED),
        admission=operation,
    )
    async with acquire_compose_context(service, session.id) as context:
        drafts = PlanningApplication._pipeline_planner_audit_drafts(
            Mock(spec=PlanningApplication),
            session_id=session.id,
            llm_calls=(),
            planner_attempts=(),
            invocations=(discovery,),
            withheld_replies=(),
            private_candidates=(received, accepted),
            session_operation_context=context,
        )
        await service.add_messages_atomic(session.id, drafts, writer_principal="compose_loop", session_operation_context=context)
    path = f"/api/sessions/{session.id}/diagnostic-evidence?limit=5"
    response = await _get(test_client, path)
    assert response.status_code == 200
    rows = [ComposerDiagnosticEvidence.from_dict(record["evidence"]) for record in response.json()]
    assert [(record.tool_call_id, record.admission.reference if record.admission is not None else None) for record in rows] == [
        (discovery.tool_call_id, discovery.admission.reference),
        ("shared", None),
        ("shared", operation.reference),
    ]
    assert [row.evidence_id for row in rows[1:]] == [received.evidence_id, accepted.evidence_id]
    generic = await _get(test_client, f"/api/sessions/{session.id}/messages?include_tool_rows=true&include_raw_content=true")
    assert generic.status_code == 200
    assert operation.reference not in generic.text and discovery.admission.reference not in generic.text


async def _write_private_evidence(
    service,
    session_id: UUID,
    *,
    call_id: str = "call_private",
    arguments: dict[str, Any] | None = None,
):
    async with acquire_compose_context(service, session_id) as context:
        envelope = build_private_tool_evidence(
            session_id=str(session_id),
            operation_id=context.fence.operation_id,
            operation_epoch=context.fence.operation_epoch,
            tool_call_id=call_id,
            tool_name="patch_node_options",
            status="success",
            arguments_canonical=canonical_json(
                arguments or {"node_id": "classify", "patch": {"prompt_template": "Keep the full ordinary reference."}}
            ),
            result_canonical=canonical_json({"success": False, "message": "Please clarify the reference category."}),
        ).to_envelope()
        await service.add_messages_atomic(
            session_id,
            (AuditMessageDraft(role="audit", content="Private evidence recorded.", tool_calls=(envelope,)),),
            writer_principal="compose_loop",
            session_operation_context=context,
        )
    private = (await service.get_messages(session_id, limit=None))[-1]
    assert private.tool_calls[0]["evidence_id"] == envelope["evidence_id"]
    return private, envelope


def _corrupt_evidence(engine, message_id: UUID, **changes: Any) -> None:
    messages = chat_messages_table
    with engine.begin() as conn:
        assert conn.execute(update(messages).where(messages.c.id == str(message_id)).values(**changes)).rowcount == 1


@pytest.mark.asyncio
async def test_diagnostic_evidence_read_is_explicit_and_attributed(test_client: SyncASGITestClient) -> None:
    service = test_client.app.state.session_service
    session = await service.create_session("alice", "Diagnostic evidence", "local")

    response = await _get(test_client, f"/api/sessions/{session.id}/diagnostic-evidence?limit=5&offset=0")

    assert response.status_code == 200
    assert response.json() == []
    accesses = service.list_audit_access_log(session_id=str(session.id))
    assert len(accesses) == 1
    assert accesses[0].request_path == f"/api/sessions/{session.id}/diagnostic-evidence"
    assert accesses[0].query_args == {"limit": "5", "offset": "0"}


@pytest.mark.asyncio
async def test_diagnostic_evidence_refuses_another_sessions_owner(test_client: SyncASGITestClient) -> None:
    service = test_client.app.state.session_service
    with test_client.app.state.phase3_engine.begin() as conn:
        ensure_test_identity(conn, identity_id="bob")
    session = await service.create_session("bob", "Private diagnostics", "local")

    response = await _get(test_client, f"/api/sessions/{session.id}/diagnostic-evidence")

    assert response.status_code == 404
    assert service.list_audit_access_log(session_id=str(session.id)) == []


@pytest.mark.asyncio
async def test_diagnostic_evidence_refuses_disclosure_without_access_receipt(
    test_client: SyncASGITestClient,
    inject_audit_access_log_write_failure,
) -> None:
    service = test_client.app.state.session_service
    session = await service.create_session("alice", "Diagnostic evidence", "local")
    inject_audit_access_log_write_failure(service)

    response = await _get(test_client, f"/api/sessions/{session.id}/diagnostic-evidence", raise_app_exceptions=False)

    assert response.status_code == 500
    assert response.json()["error_type"] == "audit_access_log_write_failed"


@pytest.mark.asyncio
async def test_private_evidence_roundtrips_but_all_generic_views_and_history_exclude_it(test_client: SyncASGITestClient) -> None:
    service = test_client.app.state.session_service
    session = await service.create_session("alice", "Diagnostic evidence", "local")
    await service.add_message(session.id, "user", "Build the requested pipeline.", writer_principal="route_user_message")
    private, _ = await _write_private_evidence(service, session.id)

    response = await _get(test_client, f"/api/sessions/{session.id}/diagnostic-evidence")

    assert response.status_code == 200
    row = response.json()[0]
    assert row["message_id"] == str(private.id)
    assert row["created_at"]
    assert json.loads(row["evidence"]["arguments"]["content"])["patch"]["prompt_template"] == "Keep the full ordinary reference."
    assert json.loads(row["evidence"]["result"]["content"])["message"] == "Please clarify the reference category."
    all_flags = "include_tool_rows=true&include_llm_audit=true&include_raw_content=true&include_rejection_reasons=true"
    for query in ("", f"?{all_flags}"):
        generic = await _get(test_client, f"/api/sessions/{session.id}/messages{query}")
        assert generic.status_code == 200
        assert [message["content"] for message in generic.json()] == ["Build the requested pipeline."]
    history = _composer_chat_history(await service.get_messages(session.id, limit=None))
    assert len(history) == 1
    assert history[0].content == "Build the requested pipeline."


@pytest.mark.asyncio
async def test_filtered_unsupported_evidence_reaches_the_diagnostic_response_with_content(test_client: SyncASGITestClient) -> None:
    service = test_client.app.state.session_service
    session = await service.create_session("alice", "Filtered diagnostics", "local")
    await _write_private_evidence(
        service,
        session.id,
        arguments={"node_id": "classify", "patch": {}, "outside": "not disclosed"},
    )

    response = await _get(test_client, f"/api/sessions/{session.id}/diagnostic-evidence")

    arguments = response.json()[0]["evidence"]["arguments"]
    assert arguments["disposition"] == "filtered"
    assert arguments["reasons"] == ["unsupported"]
    assert "filtered: unsupported" in arguments["content"]
    assert "not disclosed" not in arguments["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["session", "operation", "retained_content", "envelope_hash", "role", "mixed", "writer"])
async def test_private_evidence_read_refuses_corrupt_or_cross_bound_records(test_client: SyncASGITestClient, corruption: str) -> None:
    service = test_client.app.state.session_service
    session = await service.create_session("alice", "Diagnostic evidence", "local")
    private, evidence = await _write_private_evidence(service, session.id)
    if corruption == "session":
        owned = ComposerDiagnosticEvidence.from_envelope(evidence, expected_session_id=str(session.id))
        evidence = replace(owned, session_id=str(uuid4())).to_envelope()
    elif corruption == "operation":
        evidence["operation_id"] = str(uuid4())
    elif corruption == "retained_content":
        evidence["evidence"]["arguments"]["content"] = '{"changed":true}'
    elif corruption == "envelope_hash":
        evidence["evidence_sha256"] = "0" * 64
    if corruption == "mixed":
        _corrupt_evidence(test_client.app.state.phase3_engine, private.id, tool_calls=[evidence, {"_kind": "llm_call_audit", "call": {}}])
    elif corruption in {"role", "writer"}:
        # Keep the private envelope in a row without a typed locator so the
        # reader gets to check the invalid role or writer.
        custody = {"role": "assistant"} if corruption == "role" else {"writer_principal": "admin_tool"}
        _corrupt_evidence(
            test_client.app.state.phase3_engine,
            private.id,
            private_call_operation_id=None,
            private_call_operation_epoch=None,
            private_call_tool_call_id=None,
            **custody,
        )
    else:
        _corrupt_evidence(test_client.app.state.phase3_engine, private.id, tool_calls=[evidence])

    diagnostic_path = f"/api/sessions/{session.id}/diagnostic-evidence"
    response = await _get(test_client, diagnostic_path, raise_app_exceptions=False)

    assert response.status_code == 500
    assert "Keep the full ordinary reference." not in response.text
    assert "Please clarify the reference category." not in response.text
    if corruption in {"role", "mixed"}:
        messages_path = f"/api/sessions/{session.id}/messages?include_llm_audit=true"
        generic = await _get(test_client, messages_path, raise_app_exceptions=False)
        assert generic.status_code == 500
        with pytest.raises(AuditIntegrityError, match=r"^Private Composer evidence requires a dedicated Composer audit row$"):
            await _get(test_client, messages_path)
    if corruption == "role":
        # Both reads reject the assistant row before the history builder sees it.
        with pytest.raises(AuditIntegrityError, match=r"^Stored assistant tool calls are unreadable$"):
            await _get(test_client, diagnostic_path)
        with pytest.raises(AuditIntegrityError, match=r"^Stored assistant tool calls are unreadable$"):
            await service.get_messages(session.id, limit=None)
        with pytest.raises(AuditIntegrityError, match=r"^Private Composer evidence requires a dedicated Composer audit row$"):
            _composer_chat_history([replace(private, role="assistant")])
    elif corruption in {"mixed", "writer"}:
        with pytest.raises(AuditIntegrityError, match=r"^Private Composer evidence requires a dedicated Composer audit row$"):
            await _get(test_client, diagnostic_path)
        messages = await service.get_messages(session.id, limit=None)
        with pytest.raises(AuditIntegrityError, match=r"^Private Composer evidence requires a dedicated Composer audit row$"):
            _composer_chat_history(messages)


@pytest.mark.asyncio
async def test_private_evidence_pagination_ignores_conversation_rows(test_client: SyncASGITestClient) -> None:
    service = test_client.app.state.session_service
    session = await service.create_session("alice", "Evidence pagination", "local")
    for index in range(2):
        await service.add_message(session.id, "user", f"Message {index}", writer_principal="route_user_message")
        await _write_private_evidence(service, session.id, call_id=f"call_{index}")

    response = await _get(test_client, f"/api/sessions/{session.id}/diagnostic-evidence?offset=1&limit=1")

    assert response.status_code == 200
    assert [row["evidence"]["tool_call_id"] for row in response.json()] == ["call_1"]
    conversation = await _get(test_client, f"/api/sessions/{session.id}/messages?offset=1&limit=1")
    assert conversation.status_code == 200
    assert [row["content"] for row in conversation.json()] == ["Message 1"]


@pytest.mark.asyncio
async def test_private_read_pages_storage_and_stops_before_unrequested_suffix(test_client: SyncASGITestClient, monkeypatch) -> None:
    service = test_client.app.state.session_service
    session = await service.create_session("alice", "Bounded evidence read", "local")
    for index in range(3):
        await service.add_message(session.id, "user", f"Message {index}", writer_principal="route_user_message")
        private, evidence = await _write_private_evidence(service, session.id, call_id=f"call_{index}")
        if index == 2:
            evidence["evidence_sha256"] = "0" * 64
            _corrupt_evidence(test_client.app.state.phase3_engine, private.id, tool_calls=[evidence])
    original = service.get_messages
    reads: list[tuple[int | None, int]] = []

    async def bounded_get_messages(session_id: UUID, limit: int | None = 100, offset: int = 0):
        reads.append((limit, offset))
        assert limit == 1, "Private reads must not materialize the entire session"
        return await original(session_id, limit=limit, offset=offset)

    monkeypatch.setattr(service, "get_messages", bounded_get_messages)

    response = await _get(test_client, f"/api/sessions/{session.id}/diagnostic-evidence?offset=1&limit=1")

    assert response.status_code == 200
    assert [row["evidence"]["tool_call_id"] for row in response.json()] == ["call_1"]
    assert reads == [(1, 0), (1, 1), (1, 2), (1, 3)]
    corrupt_page = await _get(test_client, f"/api/sessions/{session.id}/diagnostic-evidence?offset=2&limit=1", raise_app_exceptions=False)
    assert corrupt_page.status_code == 500


@pytest.mark.asyncio
async def test_private_read_refuses_oversized_page(test_client: SyncASGITestClient) -> None:
    service = test_client.app.state.session_service
    session = await service.create_session("alice", "Bounded evidence page", "local")
    response = await _get(test_client, f"/api/sessions/{session.id}/diagnostic-evidence?limit=6")
    assert response.status_code == 422
