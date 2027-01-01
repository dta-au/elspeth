"""Private authoring evidence must settle with its existing display cohort."""

import asyncio
import hashlib
import json
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import UUID

import pytest
from sqlalchemy import select, update

from elspeth.contracts.composer_audit import PrivateToolAuthoring, ToolArgumentErrorCategory
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.web.composer._compose_loop_carriers import _AdmittedAssistantMessage, _AdmittedToolCall, _AdmittedToolFunction, _ToolOutcome
from elspeth.web.composer.audit import (
    BufferingRecorder,
    ComposerToolCancellation,
    begin_dispatch_or_arg_error,
    finish_arg_error,
    finish_cancelled,
    finish_success,
)
from elspeth.web.composer.audit_storage import private_tool_invocation_draft, redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.authority_hashing import composer_authority_canonical_json
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence, build_private_tool_evidence, diagnostic_evidence_identity
from elspeth.web.composer.pipeline_planner import PlannerCustodyConfig, PlannerOriginatingMessage
from elspeth.web.composer.protocol import ComposerRuntimePreflightError
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import SourceSpec
from elspeth.web.composer.turn_audit import persist_turn_audit
from elspeth.web.composer.visible_tool_event import VISIBLE_TOOL_EVENT_KIND, VisibleToolEvent
from elspeth.web.sessions._persist_payload import AuditMessageDraft, RedactedToolRow
from elspeth.web.sessions.models import chat_messages_table, quota_provider_attempts_table
from elspeth.web.sessions.routes import _helpers
from elspeth.web.sessions.transcript_reads import validate_transcript_private_custody
from tests.helpers.session_fences import acquire_compose_context
from tests.helpers.tool_calls import begin_dispatch
from tests.helpers.web_sources import inline_csv_source
from tests.unit.web.composer._helpers import _empty_state, _make_llm_response
from tests.unit.web.composer.conftest import _make_settings, _mock_catalog
from tests.unit.web.composer.test_compose_loop_persistence import _tool_batch_response
from tests.unit.web.sessions.test_token_usage_adapters import _quota_service


class _SDKTransportGuard:
    def __init__(self):
        self.unexpected_calls = 0

    async def __call__(self, **kwargs):
        self.unexpected_calls += 1
        raise AssertionError("Private persistence controls must explicitly mock SDK transport")

    def assert_unused(self):
        assert self.unexpected_calls == 0, "Unmocked SDK transport was attempted, even if the caller caught its failure"


@pytest.fixture(autouse=True)
def forbid_unmocked_sdk_transport(monkeypatch):
    import litellm

    guard = _SDKTransportGuard()
    monkeypatch.setattr(litellm, "acompletion", guard)
    yield guard
    guard.assert_unused()


@pytest.mark.asyncio
async def test_private_persistence_guard_refuses_unmocked_sdk_transport(
    forbid_unmocked_sdk_transport, composer_service_with_real_sessions, result_session_id, monkeypatch
):
    from uuid import uuid4

    import httpx
    import litellm
    from pydantic import SecretStr

    from elspeth.web.composer.prompt_guard import PromptGuardMount, prompt_guard_user_scope
    from elspeth.web.composer.prompt_guard_clients import AzurePromptGuardClient
    from elspeth.web.composer.provider_quota import ProviderInvocationOwner
    from elspeth.web.composer.state import CompositionState, PipelineMetadata
    from elspeth.web.composer.turn_effects import TurnEvidence
    from elspeth.web.prompt_guard_config import PromptGuardSettings
    from elspeth.web.required_work import (
        RequiredAuthorityKind,
        RequiredWorkAuthority,
        RequiredWorkBinding,
        RequiredWorkCoordinator,
        RequiredWorkRole,
    )

    guard_requests = []

    def inspect(request):
        body = json.loads(request.content)
        guard_requests.append(body)
        return httpx.Response(
            200,
            json={
                "userPromptAnalysis": {"attackDetected": False},
                "documentsAnalysis": [{"attackDetected": False} for _ in body["documents"]],
            },
        )

    guard_settings = PromptGuardSettings(endpoint="https://guard.example.test", subscription_key=SecretStr("synthetic-test-key"))
    client = AzurePromptGuardClient(guard_settings, http_transport=httpx.MockTransport(inspect))
    composer = composer_service_with_real_sessions
    sessions = composer._require_sessions_service()
    advisor = composer._advisor_checkpoint
    monkeypatch.setattr(
        advisor,
        "_settings",
        advisor._settings.model_copy(update={"composer_prompt_guard_mode": "required", "composer_advisor_prompt_guard": guard_settings}),
    )
    monkeypatch.setattr(advisor, "_prompt_guard_mount", PromptGuardMount(client))
    state = CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    assert litellm.acompletion is forbid_unmocked_sdk_transport
    async with acquire_compose_context(sessions, UUID(result_session_id)) as context:
        user_message = await sessions.add_message(
            UUID(result_session_id),
            "user",
            "Explain",
            writer_principal="route_user_message",
            session_operation_context=context,
        )
        coordinator = RequiredWorkCoordinator(
            RequiredWorkAuthority(RequiredAuthorityKind.SYNCHRONOUS_COMPOSE, context, invocation_id=str(uuid4()))
        )
        owner = ProviderInvocationOwner(service=sessions, required_work=RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN))
        evidence = TurnEvidence(
            session_id=result_session_id,
            session_operation_context=context,
            request_id=str(user_message.id),
            request=user_message.content,
            initial_state_id=None,
            initial_state=state,
        )
        with prompt_guard_user_scope(user_message.content), pytest.raises(AssertionError, match="must explicitly mock SDK transport"):
            await advisor._run_advisor_checkpoint(
                phase="end",
                state=state,
                session_id=result_session_id,
                session_operation_context=context,
                recorder=BufferingRecorder(),
                user_message=user_message.content,
                publication_review=evidence.review_candidate(candidate="Explanation", request="Explain", current_state=state),
                provider_owner=owner,
            )
        coordinator.assert_completed()
        # One check: one call carrying the user prompt with the documents.
        assert [request["userPrompt"] for request in guard_requests] == [user_message.content]
        assert guard_requests[0]["documents"]
    assert forbid_unmocked_sdk_transport.unexpected_calls == 1
    # The teardown gate rejects an attempted call even after a consumer catches
    # its exception. Only this deliberate negative control acknowledges it.
    with pytest.raises(AssertionError, match="even if the caller caught"):
        forbid_unmocked_sdk_transport.assert_unused()
    forbid_unmocked_sdk_transport.unexpected_calls = 0


@pytest.fixture
def private_writer(tmp_path):
    engine, authority, service = _quota_service(tmp_path)
    session = authority.create_session_with_initial_fence(
        user_id="alice", title="Private evidence", auth_provider_type="local", owner_instance_id="owner", lease_seconds=60
    )
    context = authority.acquire(
        session_id=session.id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="owner", lease_seconds=60
    )
    evidence = build_private_tool_evidence(
        session_id=str(session.id),
        operation_id=context.fence.operation_id,
        operation_epoch=context.fence.operation_epoch,
        tool_call_id="private-call",
        tool_name="create_blob",
        status="success",
        arguments_canonical=canonical_json({"filename": "ordinary.txt", "mime_type": "text/plain", "content": "ordinary authored text"}),
        result_canonical=canonical_json({"success": True}),
    )
    yield service, session, context, evidence
    authority.release(context)
    engine.dispose()


def _normal_kwargs(session, context, evidence):
    from elspeth.contracts.composer_result_origin import ToolResultVariant

    companion = VisibleToolEvent.capture(
        context=context,
        request_id=None,
        tool_call_id="private-call",
        tool_name="create_blob",
        received_arguments=None,
        effective_arguments=None,
        selected_result=None,
        result_variant=ToolResultVariant.COMPLETED,
        display_arguments="{}",
        display_result="{}",
    )
    return {
        "session_id": str(session.id),
        "assistant_content": "",
        "raw_content": None,
        "redacted_assistant_tool_calls": (
            {
                "id": "private-call",
                "type": "function",
                "function": {"name": "create_blob", "arguments": "{}"},
                "strict_sent": None,
                "wire_conformant": None,
            },
        ),
        "redacted_tool_rows": (RedactedToolRow("private-call", "{}", None, companion),),
        "private_tool_evidence": (evidence,),
        "parent_composition_state_id": None,
        "expected_current_state_id": None,
        "writer_principal": "compose_loop",
        "plugin_crash_pending": False,
        "session_operation_context": context,
    }


@pytest.mark.asyncio
async def test_companion_required_before_visible_write(private_writer):
    service, session, context, evidence = private_writer
    args = _normal_kwargs(session, context, evidence)
    (row,) = args["redacted_tool_rows"]
    args["redacted_tool_rows"] = (replace(row, visible_event=None),)
    with pytest.raises(AuditIntegrityError, match="Visible tool evidence"):
        await service.persist_compose_turn_async(**args)
    assert await service.get_messages(session.id) == []
    await service.persist_compose_turn_async(**_normal_kwargs(session, context, evidence))
    assert [row.role for row in await service.get_messages(session.id)] == ["assistant", "tool", "audit"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "defect", ["missing", "extra", "id", "oversize", "surrogate", "blank", "arguments", "function", "flag", "duplicate", "empty"]
)
async def test_assistant_calls_admitted_at_hydration_and_fork(private_writer, defect):
    from elspeth.web.sessions.composer_effect_receipts import normalize_untyped_chat_tool_calls

    service, session, context, evidence = private_writer
    args = _normal_kwargs(session, context, evidence)
    await service.persist_compose_turn_async(**args)
    later = await service.add_message(session.id, "user", "Next", writer_principal="route_user_message", session_operation_context=context)
    first, *_ = await service.get_messages(session.id)
    original = deep_thaw(first.tool_calls)
    assert original == list(args["redacted_assistant_tool_calls"])
    assert _helpers._message_response(first).tool_calls == original
    assert normalize_untyped_chat_tool_calls(first.tool_calls, role="assistant") == original
    assert normalize_untyped_chat_tool_calls(None, role="assistant") is None
    (call,) = original
    bad = {
        "missing": [{k: v for k, v in call.items() if k != "wire_conformant"}],
        "extra": [dict(call, unknown=True)],
        "id": [dict(call, id=42)],
        "oversize": [dict(call, id="x" * 257)],
        "surrogate": [dict(call, id="\ud800")],
        "blank": [dict(call, function=dict(call["function"], name=" "))],
        "arguments": [dict(call, function=dict(call["function"], arguments="[]"))],
        "function": [dict(call, function=[])],
        "flag": [dict(call, strict_sent=1)],
        "duplicate": [call, call],
        "empty": [],
    }[defect]
    with pytest.raises(AuditIntegrityError):
        normalize_untyped_chat_tool_calls(bad, role="assistant")
    with service._engine.begin() as conn:
        conn.execute(update(chat_messages_table).where(chat_messages_table.c.id == str(first.id)).values(tool_calls=bad))
    with pytest.raises(AuditIntegrityError):
        await service.get_messages(session.id, include_private_evidence=False)
    listing = await service.get_messages(session.id, include_private_evidence=False, for_listing=True)
    assert listing[0].tool_calls is listing[0].raw_content is None
    assert listing[0].content == "The saved tool calls could not be read."
    assert listing[-1].id == later.id and listing[-1].content == "Next"


@pytest.mark.asyncio
async def test_advisor_publication_withheld_origin_preserves_private_hash_and_replay_exclusion(private_writer):
    from elspeth.web.composer.withheld_replies import COMPOSER_WITHHELD_REPLY_KIND, COMPOSER_WITHHELD_REPLY_SCHEMA, withheld_reply_envelope

    service, session, context, _ = private_writer
    candidate = "UNREVIEWED_COMPLETION_CANARY: all requested edits are complete."
    envelope = withheld_reply_envelope("advisor_publication_withheld", candidate)
    row = await service.add_message(
        session.id, "audit", candidate, writer_principal="compose_loop", tool_calls=[envelope], session_operation_context=context
    )
    rows = await service.get_messages(session.id, limit=None)
    assert [record.id for record in rows] == [row.id]
    assert rows[0].content == candidate
    assert deep_thaw(rows[0].tool_calls) == [
        {
            "_kind": COMPOSER_WITHHELD_REPLY_KIND,
            "schema": COMPOSER_WITHHELD_REPLY_SCHEMA,
            "origin": "advisor_publication_withheld",
            "content_hash": hashlib.sha256(candidate.encode("utf-8")).hexdigest(),
        }
    ]
    assert _helpers._composer_chat_history(rows) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", ["missing", "duplicate", "wrong_operation", "extra", "public_writer"])
async def test_normal_private_evidence_requires_exact_bound_set_before_any_write(private_writer, violation):
    service, session, context, evidence = private_writer
    kwargs = _normal_kwargs(session, context, evidence)
    kwargs["private_tool_evidence"] = {
        "missing": (),
        "duplicate": (evidence, evidence),
        "wrong_operation": (replace(evidence, operation_id="another-operation"),),
        "extra": (
            evidence,
            replace(evidence, tool_call_id="another-call", evidence_id=diagnostic_evidence_identity("tool-authoring", "another-call")),
        ),
        "public_writer": (evidence,),
    }[violation]
    if violation == "public_writer":
        kwargs["writer_principal"] = "user"
    with pytest.raises(AuditIntegrityError):
        await service.persist_compose_turn_async(**kwargs)
    assert await service.get_messages(session.id, limit=None) == []


@pytest.mark.asyncio
async def test_private_insert_failure_rolls_back_assistant_and_tool(private_writer, monkeypatch):
    service, session, context, evidence = private_writer
    original = service._insert_chat_message
    attempted = []

    def insert(conn, **kwargs):
        attempted.append(kwargs["role"])
        if kwargs["role"] == "audit":
            raise AuditIntegrityError("injected private sibling failure")
        return original(conn, **kwargs)

    monkeypatch.setattr(service, "_insert_chat_message", insert)
    with pytest.raises(AuditIntegrityError, match="injected private sibling"):
        await service.persist_compose_turn_async(**_normal_kwargs(session, context, evidence))
    assert attempted == ["assistant", "tool", "audit"]
    assert await service.get_messages(session.id, limit=None) == []


@pytest.mark.asyncio
async def test_private_failure_sibling_is_atomic_and_replays_with_primary(private_writer, monkeypatch):
    from elspeth.web.composer.audit_storage import private_failure_evidence
    from elspeth.web.composer.diagnostic_evidence import diagnostic_evidence_identity
    from elspeth.web.composer.private_diagnostic_facts import capture_failure_facts

    service, session, context, evidence = private_writer
    failure = private_failure_evidence(
        capture_failure_facts(ValueError("ordinary missing reference")),
        identity=diagnostic_evidence_identity("tool-failure", evidence.tool_call_id),
        tool_call_id=evidence.tool_call_id,
        status="tool_failure",
        context=context,
    )
    original = service._insert_chat_message
    injected = AuditIntegrityError("injected private failure sibling insert")

    def insert(conn, **kwargs):
        evidence = kwargs.get("private_evidence")
        if kwargs["role"] == "audit" and evidence is not None and evidence.status == "tool_failure":
            raise injected
        return original(conn, **kwargs)

    kwargs = _normal_kwargs(session, context, evidence)
    kwargs["private_tool_failures"] = (failure,)
    with monkeypatch.context() as controlled:
        controlled.setattr(service, "_insert_chat_message", insert)
        with pytest.raises(AuditIntegrityError, match="injected private failure sibling insert") as caught:
            await service.persist_compose_turn_async(**kwargs)
        assert caught.value is injected
    assert await service.get_messages(session.id, limit=None) == []
    await service.persist_compose_turn_async(**kwargs)
    before = await service.get_messages(session.id, limit=None)
    assert len(before) == 4
    columns = chat_messages_table.c
    with service._engine.connect() as conn:
        private = conn.execute(
            select(
                columns.tool_calls,
                columns.private_call_operation_id,
                columns.private_call_operation_epoch,
                columns.private_call_tool_call_id,
            ).where(columns.session_id == str(session.id), columns.role == "audit")
        ).all()
    assert len(private) == 2
    assert {
        ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id)).evidence_id for row in private
    } == {evidence.evidence_id, failure.evidence_id}
    assert all(row[1:] == (failure.operation_id, failure.operation_epoch, failure.tool_call_id) for row in private)
    await service.add_messages_atomic(
        session.id,
        tuple(
            AuditMessageDraft(role="audit", content="Private credential-filtered tool evidence", tool_calls=(value.to_envelope(),))
            for value in (evidence, failure)
        ),
        writer_principal="compose_loop",
        session_operation_context=context,
        audit_only=True,
    )
    assert await service.get_messages(session.id, limit=None) == before


@pytest.mark.asyncio
async def test_explicit_unbound_state_cannot_be_claimed_by_tool_evidence(private_writer):
    service, session, context, evidence = private_writer
    with pytest.raises(AuditIntegrityError, match="unbound"):
        await service.add_messages_atomic(
            session.id,
            (AuditMessageDraft(role="audit", content="private", tool_calls=(evidence.to_envelope(),), inherit_composition_state=False),),
            writer_principal="compose_loop",
            session_operation_context=context,
            audit_only=True,
        )
    assert await service.get_messages(session.id, limit=None) == []


@pytest.mark.asyncio
async def test_private_cohort_exact_replay_deduplicates_and_conflict_fails(private_writer):
    service, session, context, evidence = private_writer

    async def write(value):
        await service.add_messages_atomic(
            session.id,
            (AuditMessageDraft(role="audit", content="Private credential-filtered tool evidence", tool_calls=(value.to_envelope(),)),),
            writer_principal="compose_loop",
            session_operation_context=context,
            audit_only=True,
        )

    await write(evidence)
    await write(evidence)
    assert len(await service.get_messages(session.id, limit=None)) == 1
    with pytest.raises(AuditIntegrityError, match="replay changed"):
        await write(replace(evidence, status="cancelled"))
    assert len(await service.get_messages(session.id, limit=None)) == 1


@pytest.mark.asyncio
async def test_private_cohort_rejects_wrong_epoch_and_public_role(private_writer):
    service, session, context, evidence = private_writer
    for value, role in ((replace(evidence, operation_epoch=evidence.operation_epoch + 1), "audit"), (evidence, "assistant")):
        with pytest.raises(AuditIntegrityError):
            await service.add_messages_atomic(
                session.id,
                (AuditMessageDraft(role=role, content="private", tool_calls=(value.to_envelope(),)),),
                writer_principal="compose_loop",
                session_operation_context=context,
                audit_only=True,
            )
    assert await service.get_messages(session.id, limit=None) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value", [("operation_id", "tampered"), ("operation_epoch", 99), ("evidence_id", "tampered"), ("_kind", "tampered")]
)
async def test_private_replay_finds_and_refuses_tampered_outer_binding(private_writer, field, value):
    service, session, context, evidence = private_writer
    draft = AuditMessageDraft(role="audit", content="private", tool_calls=(evidence.to_envelope(),))
    await service.add_messages_atomic(
        session.id, (draft,), writer_principal="compose_loop", session_operation_context=context, audit_only=True
    )
    tampered = evidence.to_envelope()
    tampered[field] = value
    with service._engine.begin() as conn:
        conn.execute(update(chat_messages_table).where(chat_messages_table.c.session_id == str(session.id)).values(tool_calls=[tampered]))
    with pytest.raises(AuditIntegrityError):
        await service.add_messages_atomic(
            session.id, (draft,), writer_principal="compose_loop", session_operation_context=context, audit_only=True
        )
    assert len(await service.get_messages(session.id, limit=None)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("surviving_key", ["envelope", "payload"])
async def test_private_replay_checks_unlocated_identity_with_discriminator_on_other_copy(private_writer, surviving_key):
    service, session, context, evidence = private_writer
    draft = AuditMessageDraft(role="audit", content="private", tool_calls=(evidence.to_envelope(),))
    await service.add_messages_atomic(
        session.id, (draft,), writer_principal="compose_loop", session_operation_context=context, audit_only=True
    )
    damaged = evidence.to_envelope()
    if surviving_key == "envelope":
        del damaged["_kind"]
        del damaged["evidence"]["evidence_id"]
    else:
        del damaged["evidence"]["schema_version"]
        del damaged["operation_id"]
    with service._engine.begin() as conn:
        assert (
            conn.execute(
                update(chat_messages_table)
                .where(chat_messages_table.c.session_id == str(session.id))
                .values(
                    tool_calls=[damaged],
                    private_call_operation_id=None,
                    private_call_operation_epoch=None,
                    private_call_tool_call_id=None,
                )
            ).rowcount
            == 1
        )
    with pytest.raises(AuditIntegrityError):
        await service.add_messages_atomic(
            session.id, (draft,), writer_principal="compose_loop", session_operation_context=context, audit_only=True
        )
    assert len(await service.get_messages(session.id, limit=None)) == 1


@pytest.mark.asyncio
async def test_cancelled_alternate_tool_has_authored_arguments_and_absent_result(private_writer):
    service, session, context, _ = private_writer
    invocation = finish_cancelled(
        begin_dispatch(
            "cancelled-call",
            "create_blob",
            {"filename": "unfinished.txt", "mime_type": "text/plain", "content": "unfinished authored content"},
            version_before=1,
            actor="test",
        ),
        exc=asyncio.CancelledError("arbitrary external cancellation reason"),
    )
    draft = private_tool_invocation_draft(invocation, session_id=str(session.id), session_operation_context=context)
    await service.add_messages_atomic(
        session.id,
        (draft,),
        writer_principal="compose_loop",
        session_operation_context=context,
        audit_only=True,
    )
    (row,) = await service.get_messages(session.id, limit=None)
    restored = ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id))
    assert restored.status == "cancelled"
    assert "unfinished authored content" in restored.arguments.content
    assert restored.result.disposition == "not_returned"
    assert restored.wire_arguments.disposition == "unavailable"
    assert row.tool_call_id is None
    assert row.parent_assistant_id is None


@pytest.mark.asyncio
async def test_normal_private_evidence_retains_monotone_contiguous_cohort(private_writer):
    service, session, context, evidence = private_writer
    await service.persist_compose_turn_async(**_normal_kwargs(session, context, evidence))
    rows = await service.get_messages(session.id, limit=None)
    assert [row.role for row in rows] == ["assistant", "tool", "audit"]
    assert [row.sequence_no for row in rows] == [1, 2, 3]
    assert rows[1].parent_assistant_id == rows[0].id
    assert rows[2].parent_assistant_id is None
    assert rows[2].tool_call_id is None
    columns = chat_messages_table.c
    with service._engine.connect() as conn:
        assistant, tool, private = conn.execute(
            select(
                columns.tool_calls,
                columns.private_call_operation_id,
                columns.private_call_operation_epoch,
                columns.private_call_tool_call_id,
            )
            .where(columns.session_id == str(session.id))
            .order_by(columns.sequence_no)
        ).all()
    assert assistant[1:] == tool[1:] == (None, None, None)
    decoded = ComposerDiagnosticEvidence.from_envelope(private.tool_calls[0], expected_session_id=str(session.id))
    assert private[1:] == (decoded.operation_id, decoded.operation_epoch, decoded.tool_call_id)


@pytest.mark.asyncio
async def test_transcript_sql_excludes_dedicated_private_payload_before_hydration(private_writer, monkeypatch):
    service, session, context, evidence = private_writer
    await service.persist_compose_turn_async(**_normal_kwargs(session, context, evidence))
    rows = await service.get_messages(session.id, limit=None)
    private_row = rows[2]
    calls = [{"_kind": "composer_diagnostic_evidence", "damaged_body": "x" * (1024 * 1024)}]
    with service._engine.begin() as conn:
        conn.execute(update(chat_messages_table).where(chat_messages_table.c.id == str(private_row.id)).values(tool_calls=calls))
    raw = await service.get_messages(session.id, limit=None)
    assert raw[2].tool_calls[0]["damaged_body"] == "x" * (1024 * 1024)
    convert = service._row_to_chat_message_record

    def reject_private_hydration(row, *, operation_id=None):
        assert row.id != str(private_row.id)
        return convert(row, operation_id=operation_id)

    monkeypatch.setattr(service, "_row_to_chat_message_record", reject_private_hydration)
    transcript = await service.get_messages(session.id, limit=None, include_private_evidence=False)
    assert [row.id for row in transcript] == [row.id for row in rows[:2]]
    assert [row.role for row in transcript] == ["assistant", "tool"]
    assert await service.get_messages(session.id, limit=1, offset=1, include_private_evidence=False) == transcript[1:]


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", ["mixed_first", "mixed_last", "wrong_role", "wrong_writer"])
async def test_transcript_sql_refuses_corrupt_private_custody_without_hydration(private_writer, violation, monkeypatch):
    service, session, context, evidence = private_writer
    await service.persist_compose_turn_async(**_normal_kwargs(session, context, evidence))
    rows = await service.get_messages(session.id, limit=None)
    calls = [evidence.to_envelope()]
    values = {"tool_calls": calls}
    if violation.startswith("mixed"):
        calls.insert(0 if violation == "mixed_last" else 1, {"_kind": "llm_call_audit"})
    else:
        # The database refuses a located private row with another role or writer
        # (ck_chat_messages_private_call_custody), so the only stored shape this
        # reader can meet is an unlocated one. The scan's role and writer arms are
        # therefore subsumed by that CHECK and the unlocated-row arm; they stay as
        # a defensive read.
        values.update(private_call_operation_id=None, private_call_operation_epoch=None, private_call_tool_call_id=None)
        if violation == "wrong_role":
            values["role"] = "assistant"
        else:
            values["writer_principal"] = "route_user_message"
    with service._engine.begin() as conn:
        conn.execute(update(chat_messages_table).where(chat_messages_table.c.id == str(rows[2].id)).values(**values))

    def forbid_hydration(*args, **kwargs):
        raise AssertionError("Corrupt custody must refuse before payload hydration")

    monkeypatch.setattr(service, "_row_to_chat_message_record", forbid_hydration)
    with pytest.raises(AuditIntegrityError, match="dedicated Composer audit row"):
        await service.get_messages(session.id, limit=None, include_private_evidence=False)


@pytest.mark.asyncio
async def test_send_turn_propagates_unlocated_private_transcript_refusal(tmp_path):
    from tests.unit.web.sessions.test_routes import _make_app, _make_composer_mock
    from tests.unit.web.sessions.test_run_composer_turn import _run, _running_job

    app, service = _make_app(tmp_path)
    engine = app.state.session_engine
    composer = _make_composer_mock()
    app.state.composer_service = composer
    try:
        session = await service.create_session("alice", "Private transcript", "local")
        async with acquire_compose_context(service, session.id) as context:
            audit = begin_dispatch("prior-call", "get_pipeline_state", {}, version_before=1, actor="composer-web:user:alice")
            draft = private_tool_invocation_draft(
                finish_success(audit, result_payload={"success": True}, version_after=1),
                session_id=str(session.id),
                session_operation_context=context,
            )
            await service.add_messages_atomic(session.id, (draft,), writer_principal="compose_loop", session_operation_context=context)
        (private_row,) = await service.get_messages(session.id, limit=None)
        messages = chat_messages_table
        with engine.begin() as conn:
            assert (
                conn.execute(
                    update(messages)
                    .where(messages.c.id == str(private_row.id), messages.c.session_id == str(session.id))
                    .values(private_call_operation_id=None, private_call_operation_epoch=None, private_call_tool_call_id=None)
                ).rowcount
                == 1
            )

        async with _running_job(app, service, session.id, kind="compose_message", content="Continue.") as job:
            with pytest.raises(AuditIntegrityError, match="Private Composer evidence requires a dedicated Composer audit row"):
                await _run(app, job)

        composer.compose.assert_not_awaited()
        assert await service.get_messages(session.id, limit=None) == [private_row]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_numeric_domain_argument_error_keeps_checkpoint_and_explicit_unavailable_evidence(private_writer):
    service, session, context, _ = private_writer
    call = _AdmittedToolCall("numeric-call", _AdmittedToolFunction("get_pipeline_state", json.dumps({"limit": 2**60})))
    arguments = CustodySafeArguments.of_call("get_pipeline_state", {"limit": 2**60})
    dispatch, _ = begin_dispatch_or_arg_error("numeric-call", "get_pipeline_state", arguments, version_before=0, actor="test")
    invocation = finish_arg_error(
        dispatch,
        error_class="ToolArgumentError",
        error_category=ToolArgumentErrorCategory.SCHEMA_BOUND,
        error_message="invalid number",
        error_payload={"error": "invalid number"},
    )
    await persist_turn_audit(
        sessions_service=service,
        redaction_telemetry=NoopRedactionTelemetry(),
        tool_outcomes=(_ToolOutcome(call, None, "ToolArgumentError", ToolArgumentErrorCategory.SCHEMA_BOUND, "invalid number", 0, 0),),
        decoded_args_by_call_id={"numeric-call": arguments},
        private_authorings=(
            PrivateToolAuthoring("numeric-call", "get_pipeline_state", dispatch.arguments_canonical, None, call.function.arguments),
        ),
        private_invocations=(invocation,),
        assistant_message=_AdmittedAssistantMessage(""),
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
    (row,) = _private_rows(await service.get_messages(session.id, limit=None))
    evidence = ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id))
    assert evidence.status == "arg_error"
    assert evidence.arguments.disposition == "unavailable"
    assert evidence.wire_arguments.disposition == "unavailable"


@pytest.fixture
def planner_audit_composer(request, composer_service_with_real_sessions):
    request.addfinalizer(composer_service_with_real_sessions._sessions_service._engine.dispose)
    return composer_service_with_real_sessions


@asynccontextmanager
async def _planner_cohort(composer, session_id, tmp_path):
    sessions = composer._sessions_service
    session = await sessions.get_session(UUID(session_id))
    content = "Use this CSV: name,score\nada,42\n"
    message = await sessions.add_message(session.id, "user", content, writer_principal="route_user_message")
    origin = PlannerOriginatingMessage(
        session_id=str(message.session_id), message_id=str(message.id), content=content, user_id=session.user_id
    )
    async with acquire_compose_context(sessions, session.id) as context:
        custody = PlannerCustodyConfig(
            data_dir=str(tmp_path),
            session_engine=sessions._engine,
            max_storage_per_session=1_000_000,
            secret_service=None,
            runtime_preflight=None,
            session_operation_context=context,
            session_operation_authority=sessions.session_operation_authority,
        )
        yield origin, custody, context


async def _persist_and_read_planner_evidence(composer, origin, recorder, context):
    service = composer._sessions_service
    session_id = origin.session_id
    assert context.fence.session_id == session_id, "planner evidence must be persisted in its originating session"
    await composer._planning_application._persist_pipeline_planner_audit(
        session_id=UUID(session_id),
        current_state_id=None,
        llm_calls=recorder.llm_calls,
        planner_attempts=recorder.planner_attempts,
        invocations=recorder.invocations,
        withheld_replies=recorder.withheld_replies,
        private_candidates=recorder.private_candidates,
        session_operation_context=context,
    )
    rows = _private_rows(await service.get_messages(UUID(session_id), limit=None))
    public_rows = await service.get_messages(UUID(session_id), limit=None, include_private_evidence=False)
    assert not _private_rows(public_rows)
    evidence = [ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=session_id) for row in rows]
    assert all(
        (item.operation_id, item.operation_epoch) == (context.fence.operation_id, context.fence.operation_epoch) for item in evidence
    )
    return evidence


@pytest.mark.asyncio
async def test_received_and_accepted_one_shot_candidates_settle_in_actual_planner_cohort(
    tmp_path, tool_context, planner_audit_composer, result_session_id
):
    from tests.unit.web.composer.test_pipeline_planner import _pipeline, _plan, _response, _ScriptedCompletion

    recorder = BufferingRecorder()
    async with _planner_cohort(planner_audit_composer, result_session_id, tmp_path) as (origin, custody, context):
        pipeline = _pipeline(tmp_path, session_id=origin.session_id)
        completion = _ScriptedCompletion(
            _response(("list_sources", {}), ("emit_pipeline_proposal", {"pipeline": pipeline})),
            _response(("emit_pipeline_proposal", {"pipeline": pipeline})),
        )
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            originating_message=origin,
            custody_config=custody,
        )
        evidence = await _persist_and_read_planner_evidence(planner_audit_composer, origin, recorder, context)
    received = [item for item in evidence if item.status == "received_response"]
    assert len(received) == 3
    requests = [item for item in evidence if item.status == "provider_request"]
    assert len(requests) == len(recorder.llm_calls) == 2
    assert all(item.admission is None for item in (*requests, *received))
    for request, call in zip(requests, recorder.llm_calls, strict=True):
        assert request.arguments.content == call.private_request.canonical
    evidence = [item for item in evidence if item.status not in {"received_response", "provider_request"}]
    assert [item.status for item in evidence] == ["received_not_dispatched", "accepted"]
    assert evidence[0].admission is None
    assert evidence[1].admission.reference == recorder.private_candidates[1].admission.reference
    assert all(type(item.status) is str for item in evidence)
    assert all(item.authority_arguments is not None for item in evidence)
    assert all(item.wire_arguments.disposition == "retained" for item in evidence)
    assert all(item.result.disposition == "not_returned" and item.result.content is None for item in evidence)


@pytest.mark.asyncio
async def test_rejected_and_interrupted_one_shot_candidates_settle_in_actual_planner_cohort(
    tmp_path, tool_context, planner_audit_composer, result_session_id
):
    from tests.unit.web.composer.test_pipeline_planner import (
        _inline_pipeline,
        _pipeline,
        _plan,
        _response,
        _ScriptedCompletion,
    )

    raw_canary = "private_unknown_node_canary"
    finalizer_calls = 0

    def finalize(_before, _candidate):
        nonlocal finalizer_calls
        finalizer_calls += 1
        if finalizer_calls == 1:
            raise asyncio.CancelledError

    recorder = BufferingRecorder()
    async with _planner_cohort(planner_audit_composer, result_session_id, tmp_path) as (origin, custody, context):
        invalid_schema = json.dumps(_pipeline(tmp_path, session_id=origin.session_id))
        invalid_graph = _pipeline(tmp_path, session_id=origin.session_id)
        invalid_graph["edges"] = [{"id": "invalid_edge", "from_node": "source", "to_node": raw_canary, "edge_type": "on_success"}]
        invalid_arg = _inline_pipeline(tmp_path)
        invalid_arg["source"]["inline_blob"]["filename"] = ""
        interrupted = _pipeline(tmp_path, session_id=origin.session_id)
        completion = _ScriptedCompletion(
            *(
                _response(("emit_pipeline_proposal", {"pipeline": pipeline}))
                for pipeline in (invalid_schema, invalid_graph, invalid_arg, interrupted)
            )
        )
        with pytest.raises(asyncio.CancelledError):
            await _plan(
                tmp_path=tmp_path,
                tool_context=tool_context,
                completion=completion,
                recorder=recorder,
                repair_budget=3,
                candidate_finalizer=finalize,
                originating_message=origin,
                custody_config=custody,
            )
        evidence = await _persist_and_read_planner_evidence(planner_audit_composer, origin, recorder, context)
    by_identity = {item.evidence_id: item for item in evidence}
    candidates = recorder.private_candidates
    stored = [by_identity[candidate.evidence_id] for candidate in candidates]
    assert [item.status for item in stored] == ["rejected", "rejected", "arg_error", "candidate_evaluation_started"]
    assert [item.admission.reference if item.admission is not None else None for item in stored] == [
        candidate.admission.reference if candidate.admission is not None else None for candidate in candidates
    ]
    assert stored[0].admission is None
    assert stored[1].admission is not None and stored[3].admission is not None
    assert all(type(item.status) is str for item in stored)
    assert [item.result.disposition for item in stored] == ["retained", "retained", "retained", "not_returned"]
    assert [item.result.content for item in stored] == [candidate.result_canonical for candidate in candidates]
    assert stored[0].result.content == completion.requests[1]["messages"][-1]["content"]
    # The refusal names the edge and its code. The rejected endpoint stays in the candidate's private arguments.
    (refused_edge,) = json.loads(stored[1].result.content)["validation"]["errors"]
    assert refused_edge["error_code"] == "edge_unknown_node"
    assert "invalid_edge" in refused_edge["message"]
    assert raw_canary not in stored[1].result.content
    for retained in (stored[1].arguments, stored[1].authority_arguments, stored[1].wire_arguments):
        assert retained.disposition == "retained"
        assert raw_canary in retained.content
    assert raw_canary not in completion.requests[2]["messages"][-1]["content"]
    # Argument refusals reach the provider in reading order and are stored as the canonical form of the same body.
    refused_filename = json.loads(completion.requests[3]["messages"][-1]["content"])
    assert refused_filename["error_code"] == "semantic_rule"
    assert stored[2].result.content == canonical_json(refused_filename)
    assert stored[3].result.content is None and stored[3].result.retained_sha256 is None


def _private_rows(messages):
    return [
        message
        for message in messages
        if message.role == "audit" and message.tool_calls and message.tool_calls[0]["_kind"] == "composer_diagnostic_evidence"
    ]


async def _assert_private_requests(service, session_id, messages, *, expected_attempts, hidden, visible_canaries):
    """Check each provider checkpoint and return the tool rows and ordered requests separately."""
    tool_rows = []
    requests = []
    for row in _private_rows(messages):
        item = ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session_id))
        if item.status == "provider_request":
            assert item.tool_name == "composer_provider_context"
            requests.append(item)
        else:
            assert item.tool_name != "composer_provider_context"
            tool_rows.append(row)

    attempts = quota_provider_attempts_table.c
    with service._engine.connect() as conn:
        attempt_ids = conn.scalars(select(attempts.attempt_id).where(attempts.session_id == str(session_id))).all()
    assert len(requests) == len(attempt_ids) == expected_attempts
    assert {request.tool_call_id for request in requests} == set(attempt_ids)

    display = await service.get_messages(session_id, limit=None, include_private_evidence=False)
    assert not _private_rows(display)
    display_json = json.dumps(deep_thaw([(row.content, row.raw_content, row.tool_calls) for row in display]))
    assert "prepared_litellm_messages_and_tools" not in display_json
    assistants = [row for row in display if row.role == "assistant"]
    assistant_calls = json.dumps(deep_thaw([row.tool_calls for row in assistants]))
    for canary in hidden:
        assert canary not in assistant_calls

    # Advisor evidence keeps ordinary authored text separately from the assistant projection.
    events = [
        (row, VisibleToolEvent.from_envelope(envelope))
        for row in display
        for envelope in row.tool_calls or ()
        if envelope.get("_kind") == VISIBLE_TOOL_EVENT_KIND
    ]
    assert [event.tool_call_id for _, event in events] == list(visible_canaries)
    for row, event in events:
        assert row.role == "tool" and row.tool_call_id == event.tool_call_id
        assert row.parent_assistant_id in {assistant.id for assistant in assistants if assistant.tool_calls}
        # Authored tool arguments stay out of replayed provider dialogue and the assistant display projection
        # (assistant rows' tool_calls). The session owner's audit-grade recovery view may include
        # them in the visible tool event, so we expect the canary here.
        effective = json.loads(event.payload_json)["effective_arguments"]
        assert visible_canaries[event.tool_call_id] in effective

    # The public call identifies the exact messages and tool definitions by hash.
    calls = {}
    for row in display:
        if row.role == "audit" and row.tool_calls and row.tool_calls[0]["_kind"] == "llm_call_audit":
            call = row.tool_calls[0]["call"]
            calls[call["call_id"]] = call
    for request in requests:
        assert request.evidence_id == diagnostic_evidence_identity("provider-request", request.tool_call_id)
        assert request.arguments.disposition == "retained"
        context = json.loads(request.arguments.content)
        assert set(context) == {"schema_version", "capture_boundary", "messages", "tools"}
        assert context["capture_boundary"] == "prepared_litellm_messages_and_tools"
        call = calls[request.tool_call_id]
        assert stable_hash(context["messages"]) == call["messages_hash"]
        assert stable_hash(context["tools"]) == call["tools_spec_hash"]
        assert request.authority_arguments is None
        assert request.result.disposition == "not_returned"
        assert request.wire_arguments.disposition == "unavailable"
        assert request.wire_arguments.reasons == ("not_recorded",)
        assert request.wire_arguments.content is None
    return tool_rows, requests


def test_recorder_binds_owned_receipt_and_public_projection_never_carries_it():
    receipt = PrivateToolAuthoring(
        "receipt-call", "create_blob", canonical_json({"content": "PRIVATE RECEIPT CANARY"}), None, "original wire"
    )
    invocation = finish_success(
        begin_dispatch(
            "receipt-call",
            "create_blob",
            {"filename": "ordinary.txt", "mime_type": "text/plain", "content": "public execution value"},
            version_before=1,
            actor="test",
        ),
        result_payload={
            "success": True,
            "validation": {
                "is_valid": True,
                "errors": [],
                "warnings": [],
                "suggestions": [],
                "semantic_contracts": [],
                "graph_repair_suggestions": [],
            },
            "affected_nodes": [],
            "version": 0,
        },
        version_after=1,
    )
    recorder = BufferingRecorder()
    with pytest.raises(TypeError, match="owned receipt"):
        recorder.record_private_tool_authoring(object())
    recorder.record_private_tool_authoring(receipt)
    with pytest.raises(ValueError, match="another dispatch"):
        recorder.record(replace(invocation, tool_name="another-tool", admission=None))
    recorder.record(invocation)
    (bound,) = recorder.invocations
    assert bound.private_authoring is receipt
    assert bound.to_dict() == invocation.to_dict()
    assert "PRIVATE RECEIPT CANARY" not in repr(bound)
    assert "PRIVATE RECEIPT CANARY" not in repr(receipt)
    content, envelope = redacted_tool_invocation_content_and_envelope(bound)
    assert (content, envelope) == redacted_tool_invocation_content_and_envelope(invocation)
    assert "PRIVATE RECEIPT CANARY" not in json.dumps(envelope)
    assert "PRIVATE RECEIPT CANARY" not in content
    assert "private_authoring" not in envelope["invocation"]
    with pytest.raises(AuditIntegrityError, match="closed"):
        recorder.record_private_tool_authoring(receipt)


def _edit_state(state):
    # A draft selects the ordinary editing loop even with a real originating
    # message. Keep it in memory so a failed turn still has no saved head.
    assert not state.sources
    return state.with_source(
        SourceSpec(plugin="csv", on_success="rows", options={"schema": {"mode": "observed"}}, on_validation_failure="discard")
    )


async def _compose_edit(composer, session_id, context):
    message = await composer._require_sessions_service().add_message(
        UUID(session_id), "user", "Edit this draft.", writer_principal="route_user_message", session_operation_context=context
    )
    return await composer.compose(
        message.content,
        [],
        _edit_state(_empty_state()),
        session_id=session_id,
        user_message_id=str(message.id),
        session_operation_context=context,
    )


def _install_route_edit_composer(app, service, tmp_path):
    # Bind admission and audit to the worker's own service. As in the unit
    # fixture, leave file storage unconfigured so the inline edit is rejected.
    composer = ComposerServiceImpl.for_trained_operator(
        catalog=_mock_catalog(), settings=_make_settings(tmp_path), sessions_service=service
    )

    class DraftComposer:
        async def compose(self, message, messages, state, **kwargs):
            return await composer.compose(message, messages, _edit_state(state), **kwargs)

    app.state.composer_service = DraftComposer()
    return composer


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["preflight_crash", "child_cancel"])
async def test_aborted_batch_after_prior_checkpoint_retains_original_inline_receipt_in_alternate_sql(
    composer_service_with_real_sessions, fake_llm_one_set_pipeline_tool_call, result_session_id, monkeypatch, outcome
):
    composer = composer_service_with_real_sessions
    service = composer._sessions_service
    original = fake_llm_one_set_pipeline_tool_call.take_response()
    arguments = json.loads(original.tool_batch.calls[0].function.arguments)
    pipeline = arguments["pipeline"]
    inline_content = "value\noriginal failed batch receipt\n"
    pipeline["source"] = inline_csv_source(pipeline["source"], "original.csv", inline_content)
    responses = [
        _tool_batch_response(
            ("prior-durable", "set_metadata", {"patch": {"name": "Prior durable mutation", "description": "Synthetic description"}})
        ),
        _tool_batch_response(("failed-inline", "set_pipeline", arguments), ("failed-preview", "preview_pipeline", {})),
    ]
    visible_canaries = {"prior-durable": "Prior durable mutation"}
    hidden: tuple[str, ...] = ("original failed batch receipt",)
    original_failure: RuntimeError | asyncio.CancelledError
    if outcome == "preflight_crash":
        original_failure = RuntimeError("private primary preflight failure")
        hidden += (str(original_failure),)
    else:
        # Cancellation records a closed reason code, without the caller's diagnostic text.
        original_failure = asyncio.CancelledError()

    async def completion(**kwargs):
        return responses.pop(0)

    async def fail_preflight(state, **kwargs):
        if outcome == "child_cancel":
            raise original_failure
        raise ComposerRuntimePreflightError.capture(original_failure, state=state, initial_version=state.version)

    monkeypatch.setattr("litellm.acompletion", completion)
    monkeypatch.setattr(composer._preflight, "cached_runtime_preflight", fail_preflight)
    async with acquire_compose_context(service, UUID(result_session_id)) as context:
        with pytest.raises(ComposerRuntimePreflightError if outcome == "preflight_crash" else ComposerToolCancellation) as caught:
            await _compose_edit(composer, result_session_id, context)
        session_id = UUID(result_session_id)
        rows = await service.get_messages(session_id, limit=None)
        before, requests = await _assert_private_requests(
            service, session_id, rows, expected_attempts=2, hidden=hidden, visible_canaries=visible_canaries
        )
        # Both requests precede the failed inline response. Only the second has the prior edit.
        assert "Prior durable mutation" not in requests[0].arguments.content
        assert "Prior durable mutation" in requests[1].arguments.content
        for request in requests:
            assert "Edit this draft." in request.arguments.content
            for canary in hidden:
                assert canary not in request.arguments.content
        assert [row.tool_calls[0]["tool_call_id"] for row in before] == ["prior-durable"]
        prior_state_id = before[0].composition_state_id
        assert prior_state_id is not None
        failure = caught.value
        assert [item.tool_call_id for item in failure.tool_invocations] == ["failed-inline", "failed-preview"]
        if outcome == "child_cancel":
            assert failure.original_cancellation is original_failure
            assert failure.__cause__ is original_failure
            assert [item.tool_call_id for item in failure.tool_invocations] == ["failed-inline", "failed-preview"]
        else:
            assert failure.original_exc is original_failure
        await _helpers._persist_turn_audit_cohort(
            service,
            UUID(result_session_id),
            failure.tool_invocations,
            failure.llm_calls,
            tool_composition_state_id=None,
            llm_composition_state_id=None,
            plugin_crash_pending=True,
            session_operation_context=context,
        )
    rows = await service.get_messages(session_id, limit=None)
    tool_rows, after_requests = await _assert_private_requests(
        service, session_id, rows, expected_attempts=2, hidden=hidden, visible_canaries=visible_canaries
    )
    assert after_requests == requests
    evidence = [ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=result_session_id) for row in tool_rows]
    assert sum(item.tool_call_id == "prior-durable" for item in evidence) == 1
    assert next(row.composition_state_id for row in tool_rows if row.tool_calls[0]["tool_call_id"] == "prior-durable") == prior_state_id
    inline = next(item for item in evidence if item.tool_call_id == "failed-inline")
    assert inline.arguments.content == canonical_json(pipeline)
    assert inline.authority_arguments.content == composer_authority_canonical_json(pipeline)
    assert inline.wire_arguments.content == json.dumps(arguments)
    if outcome == "preflight_crash":
        (diagnostic,) = [item for item in evidence if item.tool_call_id == "failed-preview" and item.status == "tool_failure"]
        assert str(original_failure) in diagnostic.result.content
    else:
        (preview,) = [item for item in evidence if item.tool_call_id == "failed-preview"]
        assert preview.status == "cancelled"
        assert preview.result.disposition == "not_returned"
    public_rows = [row for row in rows if row not in _private_rows(rows)]
    assert inline_content not in json.dumps(deep_thaw([row.tool_calls for row in public_rows]))
    public_inline = next(
        row.tool_calls[0]["invocation"]
        for row in public_rows
        if row.role == "audit"
        and row.tool_calls
        and row.tool_calls[0].get("_kind") == "audit"
        and row.tool_calls[0]["invocation"]["tool_call_id"] == "failed-inline"
    )
    assert json.loads(public_inline["arguments_canonical"])["source"]["inline_blob"] == "[redacted inline content held for custody]"
    assert public_inline["arguments_hash"] == hashlib.sha256(public_inline["arguments_canonical"].encode()).hexdigest()
    assert public_inline["authority_arguments_hash"] == hashlib.sha256(public_inline["authority_arguments_canonical"].encode()).hexdigest()


@pytest.mark.asyncio
async def test_actual_child_cancellation_joins_private_display_cohort_before_route_reraise(
    tmp_path, fake_llm_one_set_pipeline_tool_call, monkeypatch
):
    from elspeth.web.sessions import composer_turn
    from elspeth.web.sessions.composer_app_services import composer_app_services
    from tests.unit.web.sessions.test_routes import _make_app
    from tests.unit.web.sessions.test_run_composer_turn import _run, _running_job

    app, service = _make_app(tmp_path)
    composer = _install_route_edit_composer(app, service, tmp_path)
    session = await service.create_session("alice", "Child cancel receipt", "local")
    original = fake_llm_one_set_pipeline_tool_call.take_response()
    arguments = json.loads(original.tool_batch.calls[0].function.arguments)
    pipeline = arguments["pipeline"]
    pipeline["source"] = inline_csv_source(pipeline["source"], "authored.csv", "value\nroute cancellation receipt\n")
    original_cancel = asyncio.CancelledError()

    async def completion(**kwargs):
        return _tool_batch_response(("route-inline", "set_pipeline", arguments), ("route-preview", "preview_pipeline", {}))

    async def fail_preflight(state, **kwargs):
        raise original_cancel

    monkeypatch.setattr("litellm.acompletion", completion)
    monkeypatch.setattr(composer._preflight, "cached_runtime_preflight", fail_preflight)
    async with _running_job(app, service, session.id, kind="compose_message", content="Build it.") as job:
        with pytest.raises(ComposerToolCancellation) as caught:
            await _run(app, job)
        assert caught.value.original_cancellation is original_cancel
        assert job.observation.audit_cohort_durable is True
        assert [item.tool_call_id for item in job.observation.pending_exception_tool_invocations] == ["route-inline", "route-preview"]
        await composer_turn.persist_cancelled_turn_audit(composer_app_services(app), job.running, job.observation)
    rows = await service.get_messages(session.id, limit=None)
    evidence = [
        ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id)) for row in _private_rows(rows)
    ]
    requests = [item for item in evidence if item.status == "provider_request"]
    assert len(requests) == 1
    assert requests[0].arguments.disposition == "retained"
    evidence = [item for item in evidence if item.status != "provider_request"]
    assert [item.tool_call_id for item in evidence] == ["route-inline", "route-preview"]
    assert evidence[0].arguments.content == canonical_json(pipeline)
    assert evidence[0].wire_arguments.content == json.dumps(arguments)
    assert evidence[1].status == "cancelled"
    assert evidence[1].result.disposition == "not_returned"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage",
    [
        "cache_progress",
        "start_progress",
        "pipeline_proposal",
        "component_proposal",
        "advisor",
        "review_preflight",
        "review_handler",
        "tolerant_preview",
    ],
)
async def test_open_async_dispatch_cancellation_records_current_received_tool(
    composer_service_with_real_sessions, fake_llm_one_set_pipeline_tool_call, result_session_id, monkeypatch, stage
):
    from elspeth.web.composer import tool_batch
    from elspeth.web.composer.progress import tool_started_progress_event
    from elspeth.web.sessions.models import sessions_table
    from tests.unit.web.composer.test_advisor_checkpoint import _pending_handoff_preflight

    composer = composer_service_with_real_sessions
    service = composer._sessions_service
    cancellation = asyncio.CancelledError()
    hits = 0

    async def cancel(*args, **kwargs):
        nonlocal hits
        hits += 1
        raise cancellation

    async def no_findings(*args, **kwargs):
        return None

    if stage in {"review_preflight", "review_handler"}:
        tool_name = "request_interpretation_review"
        arguments = {
            "affected_node_id": "classify_category",
            "kind": "vague_term",
            "user_term": "category",
            "llm_draft": "billing, outage, or other",
        }
        monkeypatch.setattr(tool_batch, "_pending_review_runtime_findings", cancel if stage == "review_preflight" else no_findings)
        if stage == "review_handler":
            monkeypatch.setattr(composer._session_tools, "_dispatch_session_aware_tool", cancel)
    elif stage == "advisor":
        tool_name = "request_advisor_hint"
        arguments = {
            "trigger": "proactive_security_safety",
            "problem_summary": "Review ordinary candidate",
            "recent_errors": ["ordinary validation issue"],
            "attempted_actions": ["checked schema"],
        }
        monkeypatch.setattr(composer._advisor_checkpoint, "_call_advisor_for_tool", cancel)
    elif stage == "tolerant_preview":
        tool_name, arguments = "preview_pipeline", {}

        async def preflight(*args, **kwargs):
            return await cancel() if kwargs.get("interpretation_tolerant") else _pending_handoff_preflight()

        monkeypatch.setattr(composer._preflight, "cached_runtime_preflight", preflight)
    elif stage in {"pipeline_proposal", "component_proposal"}:
        with service._engine.begin() as conn:
            conn.execute(update(sessions_table).where(sessions_table.c.id == result_session_id).values(trust_mode="explicit_approve"))
        if stage == "pipeline_proposal":
            tool_name = "set_pipeline"
            original = fake_llm_one_set_pipeline_tool_call.take_response()
            arguments = json.loads(original.tool_batch.calls[0].function.arguments)
            monkeypatch.setattr(service, "create_pipeline_composition_proposal", cancel)
        else:
            tool_name, arguments = "set_metadata", {"patch": {"name": "ordinary candidate"}}
            monkeypatch.setattr(service, "create_composition_proposal", cancel)
    else:
        tool_name, arguments = ("list_sources", {}) if stage == "cache_progress" else ("get_pipeline_state", {})

        async def progress(sink, event):
            if (stage == "cache_progress" and event.headline == "I'm reusing recently checked tool information.") or (
                stage == "start_progress" and event == tool_started_progress_event(tool_name)
            ):
                await cancel()

        monkeypatch.setattr(tool_batch, "emit_progress", progress)
    calls = [("current-cancel", tool_name, arguments)]
    if stage == "cache_progress":
        calls.insert(0, ("cache-seed", tool_name, arguments))

    async def completion(**kwargs):
        return _tool_batch_response(*calls)

    monkeypatch.setattr("litellm.acompletion", completion)
    async with acquire_compose_context(service, UUID(result_session_id)) as context:
        with pytest.raises(ComposerToolCancellation) as caught:
            await _compose_edit(composer, result_session_id, context)
        assert hits == 1
        assert caught.value.original_cancellation is cancellation
        current = [invocation for invocation in caught.value.tool_invocations if invocation.tool_call_id == "current-cancel"]
        assert len(current) == 1
        assert current[0].status.value == "cancelled"
        assert current[0].private_authoring is not None
        await _helpers._persist_turn_audit_cohort(
            service,
            UUID(result_session_id),
            caught.value.tool_invocations,
            caught.value.llm_calls,
            tool_composition_state_id=None,
            llm_composition_state_id=None,
            plugin_crash_pending=True,
            session_operation_context=context,
        )
    rows = _private_rows(await service.get_messages(UUID(result_session_id), limit=None))
    current_private = [row for row in rows if row.tool_calls[0]["tool_call_id"] == "current-cancel"]
    assert len(current_private) == 1
    evidence = ComposerDiagnosticEvidence.from_envelope(current_private[0].tool_calls[0], expected_session_id=result_session_id)
    assert evidence.status == "cancelled"
    assert evidence.arguments.content == current[0].private_authoring.arguments_canonical


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fatal", "caller_cancel", "caller_cancel_audit_failure"])
async def test_rejected_receipt_then_fatal_assertion_drains_private_audit_before_original_route_failure(
    tmp_path, fake_llm_one_set_pipeline_tool_call, monkeypatch, mode
):
    from elspeth.web.composer import tool_batch
    from tests.unit.web.sessions.test_routes import _make_app
    from tests.unit.web.sessions.test_run_composer_turn import _run, _running_job

    app, service = _make_app(tmp_path)
    _install_route_edit_composer(app, service, tmp_path)
    session = await service.create_session("alice", "Fatal receipt", "local")
    original = fake_llm_one_set_pipeline_tool_call.take_response()
    arguments = json.loads(original.tool_batch.calls[0].function.arguments)
    pipeline = arguments["pipeline"]
    pipeline["source"] = inline_csv_source(pipeline["source"], "authored.csv", "value\nfatal batch receipt\n")
    original_failure = AssertionError("private primary assertion detail")
    original_cause = ValueError("original cause")
    original_failure.__cause__ = original_cause
    real_execute = tool_batch.execute_tool
    hits = 0
    loop = asyncio.get_running_loop()
    worker_started = asyncio.Event()
    release_worker = threading.Event()

    def execute(tool_name, *args, **kwargs):
        nonlocal hits
        if tool_name == "get_pipeline_state":
            hits += 1
            if mode != "fatal":
                loop.call_soon_threadsafe(worker_started.set)
                if not release_worker.wait(90):
                    raise TimeoutError("controlled worker was not released")
            raise original_failure
        return real_execute(tool_name, *args, **kwargs)

    async def completion(**kwargs):
        return _tool_batch_response(("fatal-inline", "set_pipeline", arguments), ("fatal-current", "get_pipeline_state", {}))

    monkeypatch.setattr(tool_batch, "execute_tool", execute)
    monkeypatch.setattr("litellm.acompletion", completion)
    if mode == "caller_cancel_audit_failure":
        real_insert = service._insert_chat_message

        def insert(*args, **kwargs):
            # Let the provider guard write its audit before faulting the failed tool cohort.
            if hits and kwargs.get("role") == "audit":
                raise AuditIntegrityError("controlled required audit failure")
            return real_insert(*args, **kwargs)

        monkeypatch.setattr(service, "_insert_chat_message", insert)
    async with _running_job(app, service, session.id, kind="compose_message", content="Build it.") as job:
        if mode == "fatal":
            with pytest.raises(AssertionError) as caught:
                await _run(app, job)
            assert caught.value is original_failure
            assert caught.value.__cause__ is original_cause
        else:
            task = asyncio.create_task(_run(app, job))
            await asyncio.wait_for(worker_started.wait(), timeout=60)
            task.cancel("synthetic caller cancellation")
            await asyncio.sleep(0)
            release_worker.set()
            if mode == "caller_cancel_audit_failure":
                with pytest.raises(AuditIntegrityError, match="controlled required audit failure"):
                    await task
            else:
                with pytest.raises(ComposerToolCancellation) as cancelled:
                    await task
                assert cancelled.value.original_cancellation.args == ("synthetic caller cancellation",)
                assert cancelled.value.__cause__ is original_failure
        assert hits == 1
        assert job.observation.audit_cohort_durable is (mode != "caller_cancel_audit_failure")
    rows = await service.get_messages(session.id, limit=None)
    assert not [row for row in rows if row.role in {"assistant", "tool"}]
    assert await service.get_current_state(session.id) is None
    if mode == "caller_cancel_audit_failure":
        hidden = ("fatal batch receipt", "private primary assertion detail", "original cause")
        evidence, (request,) = await _assert_private_requests(
            service, session.id, rows, expected_attempts=1, hidden=hidden, visible_canaries={}
        )
        assert "Build it." in request.arguments.content
        for canary in hidden:
            assert canary not in request.arguments.content
        assert evidence == []
        return
    evidence = [
        ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id)) for row in _private_rows(rows)
    ]
    failures = [item for item in evidence if item.status == "tool_failure"]
    assert len(failures) == 1
    assert "private primary assertion detail" in failures[0].result.content
    assert "original cause" in failures[0].result.content
    requests = [item for item in evidence if item.status == "provider_request"]
    assert len(requests) == 1
    assert requests[0].arguments.disposition == "retained"
    evidence = [item for item in evidence if item.status not in {"tool_failure", "provider_request"}]
    assert [item.tool_call_id for item in evidence] == ["fatal-inline", "fatal-current"]
    assert evidence[0].arguments.content == canonical_json(pipeline)
    assert evidence[0].wire_arguments.content == json.dumps(arguments)
    assert evidence[1].status == "plugin_crash"
    assert evidence[1].result.disposition == "not_returned"
    public_rows = [row for row in rows if not row.tool_calls or row.tool_calls[0].get("_kind") != "composer_diagnostic_evidence"]
    assert "private primary assertion detail" not in json.dumps(deep_thaw([row.tool_calls for row in public_rows]))


@pytest.mark.asyncio
async def test_normal_tool_turn_retains_private_authored_content(composer_service_with_real_sessions, result_session_id, monkeypatch):
    from tests.unit.web.composer._helpers import _clean_advisor_checkpoint

    # This control owns P4 authoring privacy, not provider/END policy. Its
    # explicit stub still requires the actual candidate/evidence binding.
    monkeypatch.setattr(composer_service_with_real_sessions._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    replies = [
        _tool_batch_response(
            ("call_sensitive", "create_blob", {"filename": "secret.txt", "mime_type": "text/plain", "content": "top-secret"})
        ),
        _make_llm_response(content="Done."),
    ]

    async def completion(**kwargs):
        return replies.pop(0)

    monkeypatch.setattr("litellm.acompletion", completion)
    async with acquire_compose_context(composer_service_with_real_sessions._require_sessions_service(), UUID(result_session_id)) as context:
        await _compose_edit(composer_service_with_real_sessions, result_session_id, context)
    service = composer_service_with_real_sessions._sessions_service
    messages = await service.get_messages(UUID(result_session_id), limit=None)
    private, (first, follow_up) = await _assert_private_requests(
        service,
        UUID(result_session_id),
        messages,
        expected_attempts=2,
        hidden=("top-secret",),
        visible_canaries={"call_sensitive": "top-secret"},
    )
    assert "Edit this draft." in first.arguments.content
    assert "top-secret" not in first.arguments.content
    assert "top-secret" in follow_up.arguments.content
    assert len(private) == 1
    with service._engine.connect() as conn:
        validate_transcript_private_custody(conn, result_session_id)
    assert "top-secret" in json.dumps(deep_thaw(private[0].tool_calls))
    display = [message for message in messages if message.role == "assistant"]
    assert "top-secret" not in json.dumps(deep_thaw([message.tool_calls for message in display]))


@pytest.mark.asyncio
async def test_alternate_tool_cohort_filters_undeclared_nested_options(tmp_path):
    engine, authority, service = _quota_service(tmp_path)
    session = authority.create_session_with_initial_fence(
        user_id="alice", title="Private evidence", auth_provider_type="local", owner_instance_id="owner", lease_seconds=60
    )
    context = authority.acquire(
        session_id=session.id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="owner", lease_seconds=60
    )
    invocation = finish_success(
        begin_dispatch(
            "call_private_options",
            "set_source",
            {
                "plugin": "csv",
                "on_success": "out",
                "on_validation_failure": "discard",
                "options": {"path": "ordinary.csv", "prompt_template": "Classify {{ row.category }}."},
            },
            version_before=1,
            actor="composer-web:user:alice",
        ),
        result_payload={
            "success": False,
            "validation": {
                "is_valid": False,
                "errors": [{"component": "source", "severity": "error", "message": "Rejected ordinary authored candidate"}],
                "warnings": [],
                "suggestions": [],
                "semantic_contracts": [],
                "graph_repair_suggestions": [],
            },
            "affected_nodes": [],
            "version": 0,
        },
        version_after=1,
    )
    await _helpers._persist_turn_audit_cohort(
        service,
        session.id,
        (invocation,),
        (),
        tool_composition_state_id=None,
        llm_composition_state_id=None,
        plugin_crash_pending=False,
        session_operation_context=context,
    )
    messages = await service.get_messages(session.id, limit=None)
    private = _private_rows(messages)
    assert len(private) == 1
    private_json = json.dumps(deep_thaw(private[0].tool_calls))
    assert "ordinary.csv" in private_json
    assert "Classify {{ row.category }}." not in private_json
    assert "unsupported at an undeclared place" in private_json
    assert "Rejected ordinary authored candidate" in private_json
    assert len(messages) == 2
    authority.release(context)
    engine.dispose()
