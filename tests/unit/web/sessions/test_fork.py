"""Tests for session fork — service-level fork_session and route-level fork endpoint."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import structlog
from fastapi import FastAPI
from sqlalchemy import LargeBinary, cast, func, null, select, text, update
from sqlalchemy.pool import StaticPool

from elspeth.contracts.blobs import StorageAccountingUnavailableError
from elspeth.contracts.composer_audit import PrivateToolAuthoring, ToolArgumentErrorCategory
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.blobs.protocol import BlobForkWriteFence, fork_blob_id
from elspeth.web.blobs.routes import create_blobs_router
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer._compose_loop_carriers import _AdmittedAssistantMessage, _AdmittedToolCall, _AdmittedToolFunction, _ToolOutcome
from elspeth.web.composer.audit import begin_dispatch_or_arg_error, finish_arg_error
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.diagnostic_evidence import build_private_tool_evidence
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.turn_audit import persist_turn_audit
from elspeth.web.composer.visible_tool_event import VISIBLE_TOOL_EVENT_KIND
from elspeth.web.config import WebSettings
from elspeth.web.coordination.repository import _ForkChildSessionMutations
from elspeth.web.sessions._persist_payload import AuditMessageDraft
from elspeth.web.sessions.composer_operations import ComposerOperationRunning
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    blobs_table,
    chat_messages_table,
    composition_states_table,
    interpretation_events_table,
    message_ingress_receipts_table,
    session_operation_fences_table,
    session_operation_receipts_table,
    sessions_table,
)
from elspeth.web.sessions.operation_receipts import operation_receipt_response_hash
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    InvalidForkTargetError,
    MessageIngressFresh,
    OperationReceiptClaimed,
    OperationReceiptTakenOver,
    SessionForkParentAuthority,
    SessionForkSettlementCommand,
)
from elspeth.web.sessions.routes import create_session_router
from elspeth.web.sessions.routes.sessions import _rewrite_inline_content_blob_refs
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.schemas import ForkSessionResponse
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.state_envelope import envelope_state_column
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from elspeth.web.sessions.transcript_reads import validate_transcript_private_custody
from tests.fixtures.identities import ensure_test_identity, wire_test_pipeline_user_authority
from tests.helpers.session_fences import acquire_compose_context, create_blob_under_fence, read_blob_content_under_fence
from tests.helpers.stored_tool_turn import store_tool_turn
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness
from tests.unit.web.sessions.test_service import _admit_durable_ingress


@pytest.mark.parametrize(
    ("blob_ref", "refusal"),
    [
        (42, "inline_content blob_ref type int"),
        ("not-a-uuid", "non-UUID inline_content blob_ref"),
        ("6f0c2f8e-3f0b-4c53-9d0b-0d6a4a3f1c11", "the source blob was not copied"),
    ],
)
def test_inline_marker_reports_a_wrong_blob_ref_before_a_missing_sha256(blob_ref: object, refusal: str) -> None:
    with pytest.raises(AuditIntegrityError, match=refusal):
        _rewrite_inline_content_blob_refs(
            {"mode": "inline_content", "blob_ref": blob_ref},
            {},
            composition_state_id=uuid.uuid4(),
            new_session_id=uuid.uuid4(),
            field_path="nodes[0].options",
        )


@pytest.fixture
def engine():
    eng = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(eng)
    with eng.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    return eng


@pytest.fixture
def service(engine):
    return FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )


async def _fork_session(
    service: SessionServiceImpl,
    *,
    source_session_id: uuid.UUID,
    fork_message_id: uuid.UUID,
    new_message_content: str,
    user_id: str,
    auth_provider_type: str,
):
    """Exercise the hard-cut staged service through atomic settlement."""
    parent = await service.get_session(source_session_id)
    assert parent.user_id == user_id
    assert parent.auth_provider_type == auth_provider_type
    parent_context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=source_session_id,
            operation_kind=SessionOperationKind.SESSION_FORK,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    staged = None
    try:
        reserved = await service.reserve_operation_receipt(
            session_id=source_session_id,
            operation_id=str(uuid.uuid4()),
            kind="session_fork",
            request_hash="a" * 64,
            actor="composer_route",
            lease_seconds=300,
            session_operation_context=parent_context,
        )
        assert type(reserved) in {OperationReceiptClaimed, OperationReceiptTakenOver}
        parent_authority = SessionForkParentAuthority(
            parent_context=parent_context,
            receipt_fence=reserved.fence,
        )
        staged = await service.fork_session(
            parent_authority,
            fork_message_id=fork_message_id,
            new_message_content=new_message_content,
        )
        active = await service.settle_fork_operation_receipt(
            SessionForkSettlementCommand(
                authority=staged.authority,
                expected_current_state_id=staged.state.id if staged.state is not None else None,
                edited_message_id=staged.messages[-1].id,
                rewritten_state_id=None,
                rewritten_state=None,
                response_hash="b" * 64,
                actor="composer_route",
            )
        )
        return active, list(staged.messages), staged.state
    finally:
        if staged is not None:
            await service._run_sync(
                service.session_operation_authority.release,
                staged.authority.child_context,
            )
        await service._run_sync(
            service.session_operation_authority.release,
            parent_context,
        )


class TestForkSession:
    """Tests for SessionServiceImpl.fork_session."""

    @pytest.mark.asyncio
    async def test_bad_blob_size_refuses_only_its_fork(self, tmp_path: Path) -> None:
        _, service, blobs = _make_fork_app(tmp_path)
        bad = await service.create_session("alice", "Bad", "local")
        healthy = await service.create_session("alice", "Healthy", "local")
        source = await create_blob_under_fence(service, blobs, bad.id, "data.csv", b"x\n1", "text/csv")
        damaged = await service.add_message(bad.id, "user", "Read", writer_principal="route_user_message")
        neighbour = await service.add_message(healthy.id, "user", "Read", writer_principal="route_user_message")
        with service._engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
            try:
                conn.execute(update(blobs_table).where(blobs_table.c.id == str(source.id)).values(size_bytes=-1))
            finally:
                conn.exec_driver_sql("PRAGMA ignore_check_constraints = OFF")

        with pytest.raises(AuditIntegrityError, match="Invalid ready blob"):
            await _fork_session(
                service,
                source_session_id=bad.id,
                fork_message_id=damaged.id,
                new_message_content="Again",
                user_id="alice",
                auth_provider_type="local",
            )
        with service._engine.connect() as conn:
            assert set(conn.execute(select(sessions_table.c.id)).scalars()) == {str(bad.id), str(healthy.id)}
        child, _, _ = await _fork_session(
            service,
            source_session_id=healthy.id,
            fork_message_id=neighbour.id,
            new_message_content="Again",
            user_id="alice",
            auth_provider_type="local",
        )
        assert child.id != healthy.id

    @pytest.mark.asyncio
    async def test_copied_inline_blob_requires_the_entire_marker(self, tmp_path: Path) -> None:
        _, service, blobs = _make_fork_app(tmp_path)
        session = await service.create_session("alice", "Files", "local")
        blob = await create_blob_under_fence(service, blobs, session.id, "body.txt", b"note", "text/plain")
        original = uuid.uuid4()
        marker = {"mode": "inline_content", "blob_ref": str(original), "sha256": blob.content_hash}

        def rewrite(value):
            return _rewrite_inline_content_blob_refs(
                value, {original: blob}, composition_state_id=uuid.uuid4(), new_session_id=session.id, field_path="node:n.options.prompt"
            )

        for missing in ("blob_ref", "sha256"):
            with pytest.raises(AuditIntegrityError):
                rewrite({k: v for k, v in marker.items() if k != missing})
        for invalid in ({"encoding": False}, {"sha256": None}, {"extra": 0}, {"sha256": "b" * 64}):
            with pytest.raises(AuditIntegrityError):
                rewrite(marker | invalid)
        assert not rewrite({"ordinary": True})
        assert rewrite(marker)
        assert marker["blob_ref"] == str(blob.id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "envelope",
        [
            pytest.param({"_version": True, "data": []}, id="boolean-version"),
            pytest.param({"_version": 1.0, "data": []}, id="float-version"),
            pytest.param({"_version": 1, "data": [], "extra": None}, id="extra-field"),
            pytest.param({"_version": 1, "data": None}, id="wrapped-null"),
        ],
    )
    async def test_fork_refuses_a_noncanonical_state_envelope_without_staging(self, service, engine, envelope: object) -> None:
        session = await service.create_session("alice", "Parent", "local")
        saved = await service.save_composition_state(
            session.id, CompositionStateData(metadata_={"name": "Draft", "description": ""}), provenance="session_seed"
        )
        message = await service.add_message(
            session.id, "user", "Continue the draft", composition_state_id=saved.id, writer_principal="route_user_message"
        )
        with engine.begin() as conn:
            conn.execute(update(composition_states_table).where(composition_states_table.c.id == str(saved.id)).values(edges=envelope))

        tables = (sessions_table, composition_states_table, chat_messages_table, interpretation_events_table)
        with engine.connect() as conn:
            before = tuple(conn.execute(select(table).order_by(table.c.id)).all() for table in tables)

        with pytest.raises(AuditIntegrityError, match="Saved composition state column has"):
            await _fork_session(
                service,
                source_session_id=session.id,
                fork_message_id=message.id,
                new_message_content="Continue here instead",
                user_id="alice",
                auth_provider_type="local",
            )

        with engine.connect() as conn:
            assert tuple(conn.execute(select(table).order_by(table.c.id)).all() for table in tables) == before

    @pytest.mark.asyncio
    async def test_fork_refuses_populated_singular_source_before_staging_a_child(self, service, engine) -> None:
        session = await service.create_session("alice", "Parent", "local")
        source = {"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard", "options": {}}
        saved = await service.save_composition_state(
            session.id,
            CompositionStateData(sources={"primary": source}, metadata_={"name": "Parent", "description": ""}),
            provenance="session_seed",
        )
        message = await service.add_message(
            session.id, "user", "Read the CSV", composition_state_id=saved.id, writer_principal="route_user_message"
        )
        bad_column = envelope_state_column(source)
        with engine.begin() as conn:
            conn.execute(update(composition_states_table).where(composition_states_table.c.id == str(saved.id)).values(source=bad_column))

        with pytest.raises(AuditIntegrityError, match="populated singular source column"):
            await _fork_session(
                service,
                source_session_id=session.id,
                fork_message_id=message.id,
                new_message_content="Read the CSV again",
                user_id="alice",
                auth_provider_type="local",
            )

        with engine.connect() as conn:
            assert conn.execute(select(sessions_table.c.id)).scalars().all() == [str(session.id)]
            assert conn.execute(select(composition_states_table.c.id, composition_states_table.c.source)).all() == [
                (str(saved.id), bad_column)
            ]

    @pytest.mark.asyncio
    async def test_fork_does_not_copy_private_composer_evidence(self, service, engine) -> None:
        session = await service.create_session("alice", "Private evidence", "local")
        await service.add_message(session.id, "user", "First", writer_principal="route_user_message")
        async with acquire_compose_context(service, session.id) as context:
            envelope = build_private_tool_evidence(
                session_id=str(session.id),
                operation_id=context.fence.operation_id,
                operation_epoch=context.fence.operation_epoch,
                tool_call_id="source-only",
                tool_name="patch_node_options",
                status="success",
                arguments_canonical="{}",
                result_canonical='{"success":true}',
            ).to_envelope()
            await service.add_messages_atomic(
                session.id,
                (AuditMessageDraft(role="audit", content="Private evidence recorded.", tool_calls=(envelope,)),),
                writer_principal="compose_loop",
                session_operation_context=context,
            )
        private = (await service.get_messages(session.id, limit=None))[-1]
        assert private.tool_calls[0]["evidence_id"] == envelope["evidence_id"]
        envelope["evidence_sha256"] = "0" * 64
        with engine.begin() as conn:
            assert (
                conn.execute(
                    update(chat_messages_table).where(chat_messages_table.c.id == str(private.id)).values(tool_calls=[envelope])
                ).rowcount
                == 1
            )
        await service.add_message(session.id, "audit", "Ordinary audit marker", writer_principal="compose_loop")
        fork_message = await service.add_message(session.id, "user", "Next", writer_principal="route_user_message")

        child, messages, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_message.id,
            new_message_content="Clarified next step",
            user_id="alice",
            auth_provider_type="local",
        )

        # The private kind is excluded even if its payload is damaged. Forking
        # does not authorize copying it or reinterpret it as public evidence.
        assert all(message.content != private.content for message in messages)
        child_rows = await service.get_messages(child.id, limit=None)
        assert all(message.content != private.content for message in child_rows)
        assert any(message.content == "Ordinary audit marker" for message in child_rows)
        columns = chat_messages_table.c
        with engine.connect() as conn:
            validate_transcript_private_custody(conn, str(child.id))
            keys = conn.execute(
                select(columns.private_call_operation_id, columns.private_call_operation_epoch, columns.private_call_tool_call_id).where(
                    columns.session_id == str(child.id)
                )
            ).all()
        assert keys == [(None, None, None)] * len(child_rows)
        source_rows = await service.get_messages(session.id, limit=None)
        (source_private,) = (message for message in source_rows if message.id == private.id)
        assert source_private.tool_calls[0]["evidence_sha256"] == "0" * 64

    @pytest.mark.asyncio
    async def test_fork_copies_visible_tool_envelopes_byte_for_byte(self, service, engine) -> None:
        session = await service.create_session("alice", "Visible tool evidence", "local")
        await service.add_message(session.id, "user", "Inspect the pipeline", writer_principal="route_user_message")
        call_id, tool_name = "visible-call", "get_pipeline_state"
        arguments = {"limit": 2**60}
        call = _AdmittedToolCall(call_id, _AdmittedToolFunction(tool_name, json.dumps(arguments)))
        category = ToolArgumentErrorCategory.SCHEMA_BOUND
        custody_safe = CustodySafeArguments.of_call(tool_name, arguments)
        dispatch, _ = begin_dispatch_or_arg_error(call_id, tool_name, custody_safe, version_before=0, actor="test")
        invocation = finish_arg_error(
            dispatch,
            error_class="ToolArgumentError",
            error_category=category,
            error_message="invalid number",
            error_payload={"error": "invalid number"},
        )
        async with acquire_compose_context(service, session.id) as context:
            await persist_turn_audit(
                sessions_service=service,
                redaction_telemetry=NoopRedactionTelemetry(),
                tool_outcomes=(_ToolOutcome(call, None, "ToolArgumentError", category, "invalid number", 0, 0),),
                decoded_args_by_call_id={call_id: custody_safe},
                private_authorings=(PrivateToolAuthoring(call_id, tool_name, dispatch.arguments_canonical, None, call.function.arguments),),
                private_invocations=(invocation,),
                assistant_message=_AdmittedAssistantMessage("I will check the pipeline."),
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
        fork_message = await service.add_message(session.id, "user", "Try again", writer_principal="route_user_message")
        child, _, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_message.id,
            new_message_content="Try again with the default limit",
            user_id="alice",
            auth_provider_type="local",
        )

        columns = chat_messages_table.c
        visible_rows = (
            select(
                columns.role,
                cast(columns.tool_calls, LargeBinary),
                columns.private_call_operation_id,
                columns.private_call_operation_epoch,
                columns.private_call_tool_call_id,
            )
            .where(columns.role.in_(("assistant", "tool")))
            .order_by(columns.sequence_no)
        )
        with engine.connect() as conn:
            source_rows = conn.execute(visible_rows.where(columns.session_id == str(session.id))).all()
            child_rows = conn.execute(visible_rows.where(columns.session_id == str(child.id))).all()
        (assistant_role, request_bytes, *assistant_keys), (tool_role, result_bytes, *tool_keys) = source_rows
        assert (assistant_role, tool_role) == ("assistant", "tool")
        (request,) = json.loads(request_bytes)
        (result,) = json.loads(result_bytes)
        assert (request["id"], request["function"]["name"]) == (call_id, tool_name)
        assert (result["_kind"], result["tool_call_id"], result["tool_name"]) == (VISIBLE_TOOL_EVENT_KIND, call_id, tool_name)
        assert assistant_keys == tool_keys == [None, None, None]
        assert child_rows == source_rows

    @pytest.mark.asyncio
    async def test_fork_bulk_copy_refuses_private_evidence_after_preparation(self, service, engine, monkeypatch) -> None:
        session = await service.create_session("alice", "Fork source", "local")
        await service.add_message(session.id, "user", "First", writer_principal="route_user_message")
        fork_message = await service.add_message(session.id, "user", "Next", writer_principal="route_user_message")
        async with acquire_compose_context(service, session.id) as context:
            evidence = build_private_tool_evidence(
                session_id=str(session.id),
                operation_id=context.fence.operation_id,
                operation_epoch=context.fence.operation_epoch,
                tool_call_id="source-only",
                tool_name="patch_node_options",
                status="success",
                arguments_canonical="{}",
                result_canonical='{"success":true}',
            )
        append = _ForkChildSessionMutations.append_child_messages

        def inject_private(writer, messages):
            first, *rest = messages
            assert first.content == "First"
            append(writer, (replace(first, tool_calls=(evidence.to_envelope(),)), *rest))

        monkeypatch.setattr(_ForkChildSessionMutations, "append_child_messages", inject_private)
        with pytest.raises(AuditIntegrityError, match="requires the typed chat writer"):
            await _fork_session(
                service,
                source_session_id=session.id,
                fork_message_id=fork_message.id,
                new_message_content="Clarified next step",
                user_id="alice",
                auth_provider_type="local",
            )
        with engine.connect() as conn:
            assert conn.execute(select(chat_messages_table.c.id).where(chat_messages_table.c.session_id != str(session.id))).all() == []

    @pytest.mark.asyncio
    async def test_fork_creates_new_session_with_provenance(self, service) -> None:
        """Forked session has forked_from fields set."""
        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "Hello", writer_principal="route_user_message")
        await service.add_message(session.id, "assistant", "Hi there", writer_principal="compose_loop")
        msg2 = await service.add_message(session.id, "user", "Do something", writer_principal="route_user_message")

        new_session, _messages, _state = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=msg2.id,
            new_message_content="Do something else",
            user_id="alice",
            auth_provider_type="local",
        )

        assert new_session.forked_from_session_id == session.id
        assert new_session.forked_from_message_id == msg2.id
        assert new_session.user_id == "alice"
        assert "(fork)" in new_session.title

    @pytest.mark.asyncio
    async def test_fork_copies_messages_before_fork_point(self, service) -> None:
        """Only messages before the fork message are copied."""
        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "First", writer_principal="route_user_message")
        await service.add_message(session.id, "assistant", "Response 1", writer_principal="compose_loop")
        fork_msg = await service.add_message(session.id, "user", "Second", writer_principal="route_user_message")
        await service.add_message(session.id, "assistant", "Response 2", writer_principal="compose_loop")

        _, messages, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="Second (edited)",
            user_id="alice",
            auth_provider_type="local",
        )

        # Messages: First, Response 1, system fork msg, edited user msg
        assert len(messages) == 4
        assert messages[0].content == "First"
        assert messages[0].role == "user"
        assert messages[1].content == "Response 1"
        assert messages[1].role == "assistant"
        assert messages[2].role == "system"
        assert "forked" in messages[2].content.lower()
        assert messages[3].content == "Second (edited)"
        assert messages[3].role == "user"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("later", ["none", "same", "different", "model_id", "damaged"])
    async def test_fork_reviews_the_chosen_inputs_and_keeps_only_matching_acknowledgement(self, service, later, monkeypatch) -> None:
        from elspeth.web.composer.state import CompositionState
        from elspeth.web.interpretation_state import PROMPT_SHIELD_USER_TERM
        from elspeth.web.sessions.converters import state_from_committed_record
        from elspeth.web.sessions.graph_recovery import checkpoint_data
        from tests.unit.web.composer.test_decision_rows_stay_owed import _decided, _shield_rows, _unshielded
        from tests.unit.web.composer.test_planner_authoring_aids import _trained_view

        _, snapshot = _trained_view()
        service._plugin_snapshot_factory = lambda user_id: snapshot
        session = await service.create_session("alice", "Parent", "local")
        original = _unshielded(upstream="scraped")
        state = await service.save_composition_state(session.id, checkpoint_data(original), provenance="session_seed")
        message = await service.add_message(
            session.id, "user", "Edit the draft", composition_state_id=state.id, writer_principal="route_user_message"
        )
        if later != "none":
            target = _unshielded(upstream="passed") if later == "different" else original
            accepted = _decided(target, "model", PROMPT_SHIELD_USER_TERM, accepted=True)
            if later == "model_id":
                raw = accepted.to_dict()
                raw["nodes"][-1]["options"]["interpretation_requirements"][0]["id"] = "model_choice_of_id"
                accepted = CompositionState.from_dict(raw)
            head = await service.save_composition_state(session.id, checkpoint_data(accepted), provenance="session_seed")
            if later == "damaged":

                def read_record(record):
                    if record.id == head.id:
                        raise ValueError("Unreadable head")
                    return state_from_committed_record(record)

                monkeypatch.setattr("elspeth.web.sessions.service.state_from_committed_record", read_record)
        _, _, copied = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=message.id,
            new_message_content="Edit again",
            user_id="alice",
            auth_provider_type="local",
        )
        child = state_from_committed_record(copied)
        assert child.nodes[-1].input == "scraped"
        [row] = _shield_rows(child)
        if later in ("same", "model_id"):
            assert [row] == _shield_rows(accepted)
        else:
            assert row["status"] == "pending" and "steer the model" in row["draft"]

    @pytest.mark.asyncio
    async def test_fork_copies_composition_state_at_fork_point(self, service) -> None:
        """Fork copies the pre-send state from the forked message, not latest."""
        session = await service.create_session("alice", "Original", "local")

        # Save initial state
        state_v1 = await service.save_composition_state(
            session.id,
            CompositionStateData(
                source={"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard", "options": {"path": "data.csv"}},
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )

        # User message records pre-send state = v1
        fork_msg = await service.add_message(
            session.id,
            "user",
            "Build a pipeline",
            composition_state_id=state_v1.id,
            writer_principal="route_user_message",
        )

        # Assistant responds and mutates state to v2
        state_v2 = await service.save_composition_state(
            session.id,
            CompositionStateData(
                source={"plugin": "json", "on_success": "rows", "on_validation_failure": "discard", "options": {"path": "data.json"}},
                nodes=[
                    {
                        "id": "n1",
                        "node_type": "transform",
                        "plugin": "llm",
                        "input": "rows",
                        "on_success": None,
                        "on_error": "discard",
                        "options": {},
                    }
                ],
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
        await service.add_message(
            session.id,
            "assistant",
            "Done!",
            composition_state_id=state_v2.id,
            writer_principal="compose_loop",
        )

        # Fork from the user message — should get state v1, not v2
        _, _, copied_state = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="Build a different pipeline",
            user_id="alice",
            auth_provider_type="local",
        )

        assert copied_state is not None
        assert copied_state.sources == state_v1.sources
        # v2 had nodes; v1 did not
        assert copied_state.nodes is None

    @pytest.mark.asyncio
    async def test_fork_preserves_named_sources_at_fork_point(self, service) -> None:
        session = await service.create_session("alice", "Original", "local")
        sources = {
            "orders": {"plugin": "csv", "on_success": "orders_rows", "on_validation_failure": "discard", "options": {"path": "orders.csv"}},
            "refunds": {
                "plugin": "csv",
                "on_success": "refunds_rows",
                "on_validation_failure": "discard",
                "options": {"path": "refunds.csv"},
            },
        }
        state = await service.save_composition_state(
            session.id,
            CompositionStateData(sources=sources, metadata_={"name": "Draft", "description": ""}, is_valid=True),
            provenance="session_seed",
        )
        fork_msg = await service.add_message(
            session.id,
            "user",
            "Build this",
            composition_state_id=state.id,
            writer_principal="route_user_message",
        )

        _, _, copied_state = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="Build that",
            user_id="alice",
            auth_provider_type="local",
        )

        assert copied_state is not None
        assert copied_state.sources == sources

    @pytest.mark.asyncio
    async def test_fork_raises_audit_integrity_error_for_cross_session_fork_message_state(
        self,
        service,
        engine,
    ) -> None:
        """Corrupted cross-session message provenance must fail loudly.

        fork_session() reads composition_state_id indirectly from a message in the
        source session, so it must use the session-scoped guard rather than the
        raw get_state() helper.
        """
        from elspeth.contracts.errors import AuditIntegrityError

        session_a = await service.create_session("alice", "Session A", "local")
        session_b = await service.create_session("alice", "Session B", "local")

        state_in_a = await service.save_composition_state(
            session_a.id,
            CompositionStateData(
                source={"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard", "options": {"path": "a.csv"}},
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
        fork_msg = await service.add_message(session_b.id, "user", "Fork me", writer_principal="route_user_message")

        raw = engine.raw_connection()
        try:
            cursor = raw.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=OFF")
                cursor.execute(
                    "UPDATE chat_messages SET composition_state_id = ? WHERE id = ?",
                    (str(state_in_a.id), str(fork_msg.id)),
                )
                raw.commit()
                cursor.execute("PRAGMA foreign_keys=ON")
                raw.commit()
            finally:
                cursor.close()
        finally:
            raw.close()

        with pytest.raises(AuditIntegrityError, match="Tier 1 audit anomaly"):
            await _fork_session(
                service,
                source_session_id=session_b.id,
                fork_message_id=fork_msg.id,
                new_message_content="Fork me differently",
                user_id="alice",
                auth_provider_type="local",
            )

        sessions = await service.list_sessions("alice", "local")
        assert len(sessions) == 2

    @pytest.mark.asyncio
    async def test_fork_preserves_original_session(self, service) -> None:
        """Original session is unchanged after fork."""
        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "Hello", writer_principal="route_user_message")
        msg2 = await service.add_message(session.id, "user", "World", writer_principal="route_user_message")

        original_messages_before = await service.get_messages(session.id)

        await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=msg2.id,
            new_message_content="Universe",
            user_id="alice",
            auth_provider_type="local",
        )

        original_messages_after = await service.get_messages(session.id)
        assert len(original_messages_after) == len(original_messages_before)
        original_session = await service.get_session(session.id)
        assert original_session.title == "Original"

    @pytest.mark.asyncio
    async def test_fork_from_nonexistent_message_raises(self, service) -> None:
        """Fork fails if message doesn't exist in session."""
        session = await service.create_session("alice", "Test", "local")
        await service.add_message(session.id, "user", "Hello", writer_principal="route_user_message")

        with pytest.raises(ValueError, match="not found"):
            await _fork_session(
                service,
                source_session_id=session.id,
                fork_message_id=uuid.uuid4(),
                new_message_content="Hi",
                user_id="alice",
                auth_provider_type="local",
            )

    @pytest.mark.asyncio
    async def test_fork_from_assistant_message_raises(self, service) -> None:
        """Fork fails if target message is not a user message."""
        session = await service.create_session("alice", "Test", "local")
        await service.add_message(session.id, "user", "Hello", writer_principal="route_user_message")
        assistant_msg = await service.add_message(session.id, "assistant", "Hi", writer_principal="compose_loop")

        with pytest.raises(InvalidForkTargetError):
            await _fork_session(
                service,
                source_session_id=session.id,
                fork_message_id=assistant_msg.id,
                new_message_content="Hi",
                user_id="alice",
                auth_provider_type="local",
            )

    @pytest.mark.asyncio
    async def test_fork_from_first_message(self, service) -> None:
        """Forking from the first message copies no prior history."""
        session = await service.create_session("alice", "Test", "local")
        first_msg = await service.add_message(session.id, "user", "First", writer_principal="route_user_message")
        await service.add_message(session.id, "assistant", "Response", writer_principal="compose_loop")

        _, messages, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=first_msg.id,
            new_message_content="First (edited)",
            user_id="alice",
            auth_provider_type="local",
        )

        # Only: system fork msg + edited user msg (no prior messages to copy)
        assert len(messages) == 2
        assert messages[0].role == "system"
        assert messages[1].content == "First (edited)"

    @pytest.mark.asyncio
    async def test_fork_without_composition_state(self, service) -> None:
        """Fork works even when no composition state exists."""
        session = await service.create_session("alice", "Test", "local")
        msg = await service.add_message(session.id, "user", "Hello", writer_principal="route_user_message")

        new_session, _messages, state = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=msg.id,
            new_message_content="Hello edited",
            user_id="alice",
            auth_provider_type="local",
        )

        assert state is None
        assert new_session.forked_from_session_id == session.id

    @pytest.mark.asyncio
    async def test_fork_new_messages_have_new_ids(self, service) -> None:
        """Copied messages get new IDs, not the originals."""
        session = await service.create_session("alice", "Test", "local")
        original_msg = await service.add_message(session.id, "user", "Hello", writer_principal="route_user_message")
        fork_msg = await service.add_message(session.id, "user", "World", writer_principal="route_user_message")

        _, messages, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="Universe",
            user_id="alice",
            auth_provider_type="local",
        )

        copied_ids = {m.id for m in messages}
        assert original_msg.id not in copied_ids

    @pytest.mark.asyncio
    async def test_forked_history_does_not_copy_ingress_request_identity(self, engine, service) -> None:
        session = await service.create_session("alice", "Request identity", "local")
        request_id = uuid.uuid4()
        authority, admitted, fresh = _admit_durable_ingress(
            service, session.id, operation_id=request_id, content="first", requested_state_id=None
        )
        assert fresh and admitted.operation_id == str(request_id)
        (claim,) = authority.claim_next(limit=1)
        context = service.session_operation_authority.start_composer_async_operation(
            claim,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
            auth_provider_type="local",
        )
        try:
            first = await service.add_message_with_transcript(
                session.id,
                "user",
                "first",
                operation_id=request_id,
                requested_state_id=None,
                writer_principal="route_user_message",
                session_operation_context=context,
                running=ComposerOperationRunning(claim=claim, session_operation_context=context),
            )
        finally:
            service.session_operation_authority.release(context)
        assert isinstance(first, MessageIngressFresh)
        assert first.message.operation_id == request_id
        with engine.connect() as conn:
            parent_receipt = conn.execute(
                select(message_ingress_receipts_table.c.operation_id, message_ingress_receipts_table.c.user_message_id).where(
                    message_ingress_receipts_table.c.session_id == str(session.id)
                )
            ).one()
        assert parent_receipt == (str(request_id), str(first.message.id))
        fork_point = await service.add_message(session.id, "user", "second", writer_principal="route_user_message")
        child, _, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_point.id,
            new_message_content="edited",
            user_id="alice",
            auth_provider_type="local",
        )
        child_messages = await service.get_messages(child.id, limit=None)
        assert any(message.content == "first" for message in child_messages)
        assert all(message.operation_id is None for message in child_messages)
        with engine.connect() as conn:
            assert (
                conn.scalar(
                    select(func.count())
                    .select_from(message_ingress_receipts_table)
                    .where(message_ingress_receipts_table.c.session_id == str(child.id))
                )
                == 0
            )

    @pytest.mark.asyncio
    async def test_fork_preserves_assistant_raw_content_for_copied_history(self, service) -> None:
        """Fork copies raw model provenance for historical assistant messages."""
        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "Build it", writer_principal="route_user_message")
        await service.add_message(
            session.id,
            "assistant",
            "I cannot mark this pipeline complete yet because runtime preflight failed: bad config.",
            raw_content="The pipeline is complete and valid.",
            writer_principal="compose_loop",
        )
        fork_msg = await service.add_message(session.id, "user", "Try again", writer_principal="route_user_message")

        _, messages, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="Try a different way",
            user_id="alice",
            auth_provider_type="local",
        )

        copied_assistant = next(message for message in messages if message.role == "assistant")
        assert copied_assistant.content.startswith("I cannot mark this pipeline complete")
        assert copied_assistant.raw_content == "The pipeline is complete and valid."
        assert all(message.raw_content is None for message in messages if message.role in {"system", "user"})

    # ── §14.6 fork sweep regressions ────────────────────────────────────

    @pytest.mark.asyncio
    async def test_fork_session_preserves_copied_writer_principal(self, service) -> None:
        """Copied rows must keep the source row's stored ``writer_principal``;
        fork-time inserts (system notice + new edited user) use ``session_fork``."""
        from sqlalchemy import select

        from elspeth.web.sessions import models

        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "Build it", writer_principal="route_user_message")
        await service.add_message(session.id, "assistant", "OK", writer_principal="compose_loop")
        fork_msg = await service.add_message(session.id, "user", "Try again", writer_principal="route_user_message")

        new_session, _new_messages, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="Different approach",
            user_id="alice",
            auth_provider_type="local",
        )

        with service._engine.begin() as conn:
            rows = conn.execute(
                select(
                    models.chat_messages_table.c.role,
                    models.chat_messages_table.c.writer_principal,
                    models.chat_messages_table.c.sequence_no,
                )
                .where(models.chat_messages_table.c.session_id == str(new_session.id))
                .order_by(models.chat_messages_table.c.sequence_no)
            ).fetchall()

        # Copied: user (route_user_message), assistant (compose_loop).
        # Synthetic: system (session_fork), user (session_fork).
        assert [(r.role, r.writer_principal) for r in rows] == [
            ("user", "route_user_message"),
            ("assistant", "compose_loop"),
            ("system", "session_fork"),
            ("user", "session_fork"),
            ("audit", "session_fork"),
        ]

    @pytest.mark.asyncio
    async def test_fork_session_assigns_contiguous_sequence_no(self, service) -> None:
        """``sequence_no`` for the new session must be ``[1, 2, ..., N+2]``
        with no gaps — N copied rows plus 2 fork-time inserts (system + user)."""
        from sqlalchemy import select

        from elspeth.web.sessions import models

        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "1", writer_principal="route_user_message")
        await service.add_message(session.id, "assistant", "2", writer_principal="compose_loop")
        await service.add_message(session.id, "user", "3", writer_principal="route_user_message")
        await service.add_message(session.id, "assistant", "4", writer_principal="compose_loop")
        fork_msg = await service.add_message(session.id, "user", "5", writer_principal="route_user_message")

        new_session, _, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="edit",
            user_id="alice",
            auth_provider_type="local",
        )

        with service._engine.begin() as conn:
            seqs = (
                conn.execute(
                    select(models.chat_messages_table.c.sequence_no)
                    .where(models.chat_messages_table.c.session_id == str(new_session.id))
                    .order_by(models.chat_messages_table.c.sequence_no)
                )
                .scalars()
                .all()
            )

        # 4 copied + system notice + edited user + frozen plan audit row.
        assert seqs == [1, 2, 3, 4, 5, 6, 7]

    @pytest.mark.asyncio
    async def test_fork_session_preserves_tool_call_id_and_parent(self, service) -> None:
        """Tool-row fork: ``tool_call_id`` is carried verbatim; ``parent_assistant_id``
        is REWRITTEN from the source assistant id to the COPIED assistant id."""
        from sqlalchemy import select

        from elspeth.web.sessions import models

        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "go", writer_principal="route_user_message")
        assistant_msg, _ = await store_tool_turn(service, session.id, "ok", call_id="call_abc", name="get_pipeline_state")
        fork_msg = await service.add_message(session.id, "user", "again", writer_principal="route_user_message")

        new_session, _, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="retry",
            user_id="alice",
            auth_provider_type="local",
        )

        with service._engine.begin() as conn:
            assistant_row = conn.execute(
                select(models.chat_messages_table.c.id)
                .where(models.chat_messages_table.c.session_id == str(new_session.id))
                .where(models.chat_messages_table.c.role == "assistant")
            ).scalar_one()
            tool_row = conn.execute(
                select(
                    models.chat_messages_table.c.tool_call_id,
                    models.chat_messages_table.c.parent_assistant_id,
                )
                .where(models.chat_messages_table.c.session_id == str(new_session.id))
                .where(models.chat_messages_table.c.role == "tool")
            ).first()

        assert tool_row is not None
        assert tool_row.tool_call_id == "call_abc"
        # parent_assistant_id was rewritten to point at the COPIED assistant,
        # not the source assistant id.
        assert tool_row.parent_assistant_id == assistant_row
        assert tool_row.parent_assistant_id != str(assistant_msg.id)

    @pytest.mark.asyncio
    async def test_fork_session_rejects_tool_with_out_of_slice_parent(self, service) -> None:
        """If the slice ``[:fork_idx]`` excludes the assistant message a tool
        row depends on, fork must crash with the precise named error rather
        than letting the FK fire generically.

        The natural production flow can't easily produce this state (the
        compose loop always writes the assistant before its tool rows, and
        fork_idx is a user message), so we synthesize the slice by injecting
        a synthetic tool row into ``get_messages``' return whose
        ``parent_assistant_id`` is a UUID outside the slice. This exercises
        the offensive-programming guard directly, parallel to
        ``_assert_state_in_session``.
        """
        from uuid import uuid4

        from elspeth.web.sessions.protocol import ChatMessageRecord

        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "first", writer_principal="route_user_message")
        fork_msg = await service.add_message(session.id, "user", "edit", writer_principal="route_user_message")

        original_get_messages = service.get_messages

        async def patched_get_messages(*args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
            real = await original_get_messages(*args, **kwargs)
            synthetic_tool = ChatMessageRecord(
                id=uuid4(),
                session_id=session.id,
                role="tool",
                content="{}",
                created_at=real[0].created_at,
                writer_principal="compose_loop",
                tool_call_id="call_orphan",
                parent_assistant_id=uuid4(),
            )
            # Place the synthetic tool BEFORE fork_msg so it falls inside
            # the [:fork_idx] slice.
            return [real[0], synthetic_tool, real[1]]

        service.get_messages = patched_get_messages  # type: ignore[method-assign]
        try:
            with pytest.raises(RuntimeError, match="fork slice excludes parent assistant"):
                await _fork_session(
                    service,
                    source_session_id=session.id,
                    fork_message_id=fork_msg.id,
                    new_message_content="retry",
                    user_id="alice",
                    auth_provider_type="local",
                )
        finally:
            service.get_messages = original_get_messages  # type: ignore[method-assign]

    @pytest.mark.asyncio
    async def test_fork_session_preserves_admin_tool_writer_principal_on_copied_rows(self, service) -> None:
        """Source rows with non-default ``writer_principal`` (e.g. ``admin_tool``)
        must be copied verbatim — fork-time provenance fabrication via role-
        keyed defaults is forbidden."""
        from sqlalchemy import select

        from elspeth.web.sessions import models

        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "admin annotation", writer_principal="admin_tool")
        fork_msg = await service.add_message(session.id, "user", "fork here", writer_principal="route_user_message")

        new_session, _, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="ok",
            user_id="alice",
            auth_provider_type="local",
        )

        with service._engine.begin() as conn:
            principals = (
                conn.execute(
                    select(models.chat_messages_table.c.writer_principal)
                    .where(models.chat_messages_table.c.session_id == str(new_session.id))
                    .where(models.chat_messages_table.c.content == "admin annotation")
                )
                .scalars()
                .all()
            )
        assert principals == ["admin_tool"]

    @pytest.mark.asyncio
    async def test_fork_session_excludes_audit_rows_from_response_but_preserves_in_db(self, service) -> None:
        """Plan §2909: copied ``role="audit"`` rows live in the DB for audit
        fidelity, but must be excluded from the fork response payload."""
        from sqlalchemy import select

        from elspeth.web.sessions import models

        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "go", writer_principal="route_user_message")
        await service.add_message(
            session.id,
            "audit",
            '{"_kind":"llm_call_audit","status":"ok"}',
            writer_principal="compose_loop",
        )
        fork_msg = await service.add_message(session.id, "user", "again", writer_principal="route_user_message")

        new_session, new_messages, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="retry",
            user_id="alice",
            auth_provider_type="local",
        )

        # Response payload — no audit row should be visible.
        assert all(m.role != "audit" for m in new_messages)

        # DB — audit row must still be persisted in the new session.
        with service._engine.begin() as conn:
            audit_rows = (
                conn.execute(
                    select(models.chat_messages_table.c.id)
                    .where(models.chat_messages_table.c.session_id == str(new_session.id))
                    .where(models.chat_messages_table.c.role == "audit")
                )
                .scalars()
                .all()
            )
        # Historical audit evidence plus this operation's strict blob plan.
        assert len(audit_rows) == 2

    @pytest.mark.asyncio
    async def test_fork_and_archive_parent_session_with_durable_history(self, service) -> None:
        """Archiving a fork parent with durable history soft-archives the parent."""
        session = await service.create_session("alice", "Original", "local")
        state = await service.save_composition_state(
            session.id,
            CompositionStateData(
                source={"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard", "options": {"path": "data.csv"}},
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
        await service.add_message(session.id, "user", "Hello", composition_state_id=state.id, writer_principal="route_user_message")
        msg = await service.add_message(session.id, "user", "World", composition_state_id=state.id, writer_principal="route_user_message")

        await service.create_run(session.id, state.id)

        child_session, _, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=msg.id,
            new_message_content="Universe",
            user_id="alice",
            auth_provider_type="local",
        )

        await service.archive_session(session.id)

        archived_session = await service.get_session(session.id)
        assert archived_session.archived_at is not None

        child = await service.get_session(child_session.id)
        assert child.forked_from_session_id == session.id

    @pytest.mark.asyncio
    async def test_completed_outgoing_fork_retains_archived_parent_history(self, service) -> None:
        """A completed outgoing fork is durable parent history."""
        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "Hello", writer_principal="route_user_message")
        msg = await service.add_message(session.id, "user", "World", writer_principal="route_user_message")

        child_session, _, _ = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=msg.id,
            new_message_content="Universe",
            user_id="alice",
            auth_provider_type="local",
        )

        await service.archive_session(session.id)

        archived_parent = await service.get_session(session.id)
        assert archived_parent.archived_at is not None

        child = await service.get_session(child_session.id)
        assert child.forked_from_session_id == session.id

    @pytest.mark.asyncio
    async def test_fork_preserves_composer_meta(self, service) -> None:
        """A fork preserves its mode-neutral composition metadata."""
        session = await service.create_session("alice", "Plain", "local")
        state = await service.save_composition_state(
            session.id,
            CompositionStateData(
                sources={"s": {"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard", "options": {"path": "x.csv"}}},
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
                composer_meta={"repair_turns_used": 2},
            ),
            provenance="session_seed",
        )
        fork_msg = await service.add_message(
            session.id, "user", "Build", composition_state_id=state.id, writer_principal="route_user_message"
        )
        _, _, copied_state = await _fork_session(
            service,
            source_session_id=session.id,
            fork_message_id=fork_msg.id,
            new_message_content="Build other",
            user_id="alice",
            auth_provider_type="local",
        )
        assert copied_state is not None
        assert copied_state.composer_meta == {"repair_turns_used": 2}


# ── Route-level tests ───────────────────────────────────────────────────


def _expire_dead_fork_worker_leases(
    service: SessionServiceImpl,
    *,
    parent_id: uuid.UUID,
    operation_id: str,
    child_id: uuid.UUID,
    expired_at: datetime,
) -> None:
    """Age every database-clocked lease a fork worker held past ``expired_at``.

    Three rows, not two: the durable receipt row, the parent's live
    SESSION_FORK fence, and the child's live SESSION_FORK fence, which
    ``_insert_fork_child`` mints as a shadow of the parent lease (same owner,
    same expiry). A worker that died holds none of them.
    """
    with service._engine.begin() as conn:
        conn.execute(
            update(session_operation_receipts_table)
            .where(
                session_operation_receipts_table.c.session_id == str(parent_id),
                session_operation_receipts_table.c.operation_id == operation_id,
            )
            .values(lease_expires_at=expired_at)
        )
        for session_id in (parent_id, child_id):
            conn.execute(
                update(session_operation_fences_table)
                .where(
                    session_operation_fences_table.c.session_id == str(session_id),
                    session_operation_fences_table.c.operation_kind == SessionOperationKind.SESSION_FORK.value,
                    session_operation_fences_table.c.released_at.is_(None),
                )
                .values(lease_expires_at=expired_at)
            )


def _fork_responses_diagnostic(winner_response: Any, stale_response: Any) -> str:
    """Both responses' status and body, so a red carries the server's own reason.

    The integrity envelope is fixed text; the exception message lives only in
    the ``session.fork_rewrite_integrity_error`` server log line. The body
    still names the failure code, which is what distinguishes a takeover
    refusal from a crash.
    """
    return f"winner={winner_response.status_code} {winner_response.text!r}; stale={stale_response.status_code} {stale_response.text!r}"


def _make_fork_app(
    tmp_path: Path,
    user_id: str = "alice",
    *,
    file_backed: bool = False,
) -> tuple[FastAPI, SessionServiceImpl, BlobServiceImpl]:
    """Create a test app with session + blob services for fork testing."""
    if file_backed:
        engine = create_session_engine(f"sqlite:///{tmp_path / 'fork-sessions.db'}")
    else:
        engine = create_session_engine(
            "sqlite:///:memory:",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    session_service = FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )
    blob_service = BlobServiceImpl(engine, tmp_path)

    app = FastAPI()

    identity = UserIdentity(user_id=user_id, username=user_id)

    async def mock_user():
        return identity

    app.dependency_overrides[get_current_user] = mock_user

    app.state.session_service = session_service
    app.state.blob_service = blob_service
    app.state.settings = WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    wire_test_pipeline_user_authority(app, identity_id=user_id, engine=engine)
    app.state.composer_service = None

    from elspeth.web.middleware.rate_limit import ComposerRateLimiter

    app.state.rate_limiter = ComposerRateLimiter(limit=100)

    router = create_session_router()
    app.include_router(router)
    app.include_router(create_blobs_router())

    return app, session_service, blob_service


def _read_composition_state_provenances(service: SessionServiceImpl, session_id: str) -> list[str]:
    from sqlalchemy import text

    with service._engine.connect() as conn:
        rows = conn.execute(
            text("SELECT provenance FROM composition_states WHERE session_id = :sid ORDER BY version"),
            {"sid": session_id},
        ).fetchall()
    return [row.provenance for row in rows]


class TestForkEndpoint:
    """Route-level tests for POST /api/sessions/{id}/fork."""

    @pytest.mark.asyncio
    async def test_fork_review_surfacing_propagates_audit_integrity_error(self, tmp_path) -> None:
        app, service, _blob_service = _make_fork_app(tmp_path)
        session = await service.create_session("alice", "Original", "local")
        state = await service.save_composition_state(
            session.id,
            CompositionStateData(metadata_={"name": "Draft", "description": ""}, is_valid=True),
            provenance="session_seed",
        )
        message = await service.add_message(
            session.id,
            "user",
            "Continue",
            composition_state_id=state.id,
            writer_principal="route_user_message",
        )
        failure = AuditIntegrityError("review evidence integrity")
        with (
            patch(
                "elspeth.web.sessions.routes.composer.state._surface_reverted_interpretation_reviews",
                side_effect=failure,
            ),
            pytest.raises(AuditIntegrityError) as caught,
        ):
            TestClient(app).post(
                f"/api/sessions/{session.id}/fork",
                json={
                    "operation_id": str(uuid.uuid4()),
                    "from_message_id": str(message.id),
                    "new_message_content": "Continue with this copy",
                },
            )
        assert caught.value is failure

    @pytest.mark.asyncio
    async def test_missing_reservation_records_the_fence_reason_without_request_identity(self, tmp_path) -> None:
        """The fork's local 404 mapping must retain the same operator diagnostic."""
        from structlog.testing import capture_logs

        from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost

        app, service, _blob_service = _make_fork_app(tmp_path)
        session = await service.create_session("alice", "Original", "local")
        message = await service.add_message(session.id, "user", "Go", writer_principal="route_user_message")
        body = {
            "operation_id": str(uuid.uuid4()),
            "from_message_id": str(message.id),
            "new_message_content": "Go edited",
        }
        with (
            patch(
                "elspeth.web.sessions.routes.sessions.reserve_or_replay_operation_receipt",
                autospec=True,
                side_effect=SessionOperationFenceLost(FenceLossReason.MISSING),
            ),
            capture_logs() as logs,
        ):
            response = TestClient(app).post(
                f"/api/sessions/{session.id}/fork?token=SECRET",
                json=body,
                headers={"X-User": "private-user-identity"},
            )

        assert response.status_code == 404
        assert response.content == b'{"detail":"Session not found"}'
        assert logs == [
            {
                "event": "http_session_operation_fence_lost",
                "reason": "missing",
                "method": "POST",
                "route": "/api/sessions/{session_id}/fork",
                "log_level": "warning",
            }
        ]
        for marker in (str(session.id), body["operation_id"], "SECRET", "private-user-identity"):
            assert marker not in repr(logs)
            assert marker not in response.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("phase", ["staging", "blob_copy"])
    async def test_fork_storage_accounting_outage_returns_and_replays_503(self, tmp_path, phase: str) -> None:
        """Both pre-child and staged failures preserve the accounting refusal."""
        app, service, blob_service = _make_fork_app(tmp_path)
        session = await service.create_session("alice", "Original", "local")
        msg = await service.add_message(session.id, "user", "Go", writer_principal="route_user_message")
        body = {
            "operation_id": str(uuid.uuid4()),
            "from_message_id": str(msg.id),
            "new_message_content": "Go edited",
        }
        target = service if phase == "staging" else blob_service
        method = "fork_session" if phase == "staging" else "copy_blobs_for_fork"
        with patch.object(target, method, side_effect=StorageAccountingUnavailableError(str(session.id))) as failing:
            client = TestClient(app)
            response = client.post(f"/api/sessions/{session.id}/fork", json=body)
            replay = client.post(f"/api/sessions/{session.id}/fork", json=body)
        assert response.status_code == replay.status_code == 503
        assert (
            response.json()
            == replay.json()
            == {
                "detail": {
                    "error_type": "session_operation_terminal_failure",
                    "failure_code": "storage_accounting_unavailable",
                    "detail": "Storage accounting is unavailable. Try again later.",
                }
            }
        )
        assert failing.call_count == 1
        assert len(await service.list_sessions("alice", "local")) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("damage", [None, "null_metadata", "malformed_edges"])
    async def test_fork_refuses_unregistered_review_before_reservation(self, tmp_path, damage: str | None) -> None:
        """An unreadable checkpoint takes precedence over an unregistered term."""
        from elspeth.web.middleware.request_id import RequestIdMiddleware
        from tests.helpers.earlier_release_reviews import (
            EARLIER_RELEASE_PUBLIC_DETAIL,
            earlier_release_state_dict,
        )
        from tests.unit.web.sessions.test_routes import _install_stored_review_handlers

        app, service, _blob_service = _make_fork_app(tmp_path)
        app.add_middleware(RequestIdMiddleware)
        _install_stored_review_handlers(app, tmp_path)
        session = await service.create_session("alice", "Unregistered review", "local")
        data = earlier_release_state_dict()
        saved = await service.save_composition_state(
            session.id,
            CompositionStateData(
                sources=data["sources"],
                nodes=data["nodes"],
                edges=data["edges"],
                outputs=data["outputs"],
                metadata_=data["metadata"],
                is_valid=False,
            ),
            provenance="session_seed",
        )
        message = await service.add_message(
            session.id, "user", "Continue the draft", composition_state_id=saved.id, writer_principal="route_user_message"
        )
        with service._engine.begin() as conn:
            checkpoint = update(composition_states_table).where(composition_states_table.c.id == str(saved.id))
            if damage == "null_metadata":
                conn.execute(checkpoint.values(metadata_=null()))
            elif damage == "malformed_edges":
                conn.execute(checkpoint.values(edges=envelope_state_column({})))
            history = conn.exec_driver_sql("SELECT * FROM composition_states ORDER BY version").all()
            messages = conn.execute(select(chat_messages_table)).all()
            ingress = conn.execute(select(message_ingress_receipts_table)).all()
        body = {"operation_id": str(uuid.uuid4()), "from_message_id": str(message.id), "new_message_content": "Continue differently"}
        client = TestClient(app)
        first = client.post(f"/api/sessions/{session.id}/fork", json=body)
        repeat = client.post(f"/api/sessions/{session.id}/fork", json=body)

        for response in (first, repeat):
            if damage is None:
                assert response.status_code == 409, response.text
                detail = response.json()["detail"]
                assert type(detail.pop("request_id")) is str
                assert detail == EARLIER_RELEASE_PUBLIC_DETAIL
            else:
                assert response.status_code == 409, response.text
                detail = response.json()["detail"]
                assert detail["error_type"] == "composition_state_unavailable"
                assert detail["state_id"] == str(saved.id)
                assert detail["revert_target"] == "empty"
        assert len(await service.list_sessions("alice", "local")) == 1
        with service._engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(session_operation_receipts_table)).scalar_one() == 0
            assert conn.exec_driver_sql("SELECT * FROM composition_states ORDER BY version").all() == history
            assert conn.execute(select(chat_messages_table)).all() == messages
            assert conn.execute(select(message_ingress_receipts_table)).all() == ingress

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "damage", ["unreadable_envelope", "malformed_edges", "nontext_checkpoint_term", "cross_session_checkpoint", "null_metadata"]
    )
    async def test_fork_repeats_checkpoint_refusal_before_reservation(self, tmp_path, damage: str) -> None:
        """Only an owned checkpoint can offer recovery. Neither refusal reserves an operation."""
        from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY
        from elspeth.web.middleware.request_id import RequestIdMiddleware
        from tests.helpers.earlier_release_reviews import earlier_release_node
        from tests.unit.web.sessions.test_routes import _install_stored_review_handlers

        app, service, _blob_service = _make_fork_app(tmp_path)
        app.add_middleware(RequestIdMiddleware)
        _install_stored_review_handlers(app, tmp_path)
        session = await service.create_session("alice", "Damaged", "local")
        if damage != "cross_session_checkpoint":
            saved = await service.save_composition_state(
                session.id, CompositionStateData(metadata_={"name": "Draft", "description": ""}), provenance="session_seed"
            )
            message = await service.add_message(
                session.id, "user", "Continue the draft", composition_state_id=saved.id, writer_principal="route_user_message"
            )
            with service._engine.begin() as conn:
                checkpoint = update(composition_states_table).where(composition_states_table.c.id == str(saved.id))
                if damage == "nontext_checkpoint_term":
                    node = earlier_release_node()
                    node["options"][INTERPRETATION_REQUIREMENTS_KEY][0]["user_term"] = 17
                    conn.execute(checkpoint.values(nodes=envelope_state_column([node])))
                elif damage == "null_metadata":
                    conn.execute(checkpoint.values(metadata_=null()))
                else:
                    edges = {"_version": True, "data": []} if damage == "unreadable_envelope" else envelope_state_column({})
                    conn.execute(checkpoint.values(edges=edges))
        else:
            other = await service.create_session("alice", "Other", "local")
            foreign = await service.save_composition_state(
                other.id, CompositionStateData(metadata_={"name": "Foreign", "description": ""}), provenance="session_seed"
            )
            message = await service.add_message(session.id, "user", "Continue the draft", writer_principal="route_user_message")
            raw = service._engine.raw_connection()
            try:
                cursor = raw.cursor()
                try:
                    cursor.execute("PRAGMA foreign_keys=OFF")
                    cursor.execute("UPDATE chat_messages SET composition_state_id = ? WHERE id = ?", (str(foreign.id), str(message.id)))
                    raw.commit()
                    cursor.execute("PRAGMA foreign_keys=ON")
                    raw.commit()
                finally:
                    cursor.close()
            finally:
                raw.close()
        if damage == "null_metadata":
            history_before = await service.get_state_versions(session.id)
            messages_before = await service.get_messages(session.id, limit=None)
        body = {"operation_id": str(uuid.uuid4()), "from_message_id": str(message.id), "new_message_content": "Continue differently"}
        client = TestClient(app, raise_server_exceptions=False)
        first = client.post(f"/api/sessions/{session.id}/fork", json=body)
        repeat = client.post(f"/api/sessions/{session.id}/fork", json=body)

        for response in (first, repeat):
            if damage == "cross_session_checkpoint":
                assert response.status_code == 500, response.text
                assert response.json()["error_type"] == "audit_integrity_error"
            else:
                assert response.status_code == 409, response.text
                detail = response.json()["detail"]
                assert detail["error_type"] == "composition_state_unavailable"
                assert detail["state_id"] == str(saved.id)
                assert detail["revert_target"] == "empty"
        expected_sessions = 2 if damage == "cross_session_checkpoint" else 1
        assert len(await service.list_sessions("alice", "local")) == expected_sessions
        with service._engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(session_operation_receipts_table)).scalar_one() == 0
        if damage == "null_metadata":
            assert await service.get_state_versions(session.id) == history_before
            assert await service.get_messages(session.id, limit=None) == messages_before

    @pytest.mark.asyncio
    async def test_partial_copy_stale_worker_takeover_completes_without_stale_cleanup(self, tmp_path) -> None:
        """A worker fenced after one copy joins the takeover winner without compensating it."""

        app, service, blob_service = _make_fork_app(tmp_path, file_backed=True)
        parent = await service.create_session("alice", "Parent", "local")
        source_blobs = [
            await create_blob_under_fence(service, blob_service, parent.id, f"source-{index}.csv", f"v\n{index}\n".encode(), "text/csv")
            for index in range(2)
        ]
        message = await service.add_message(
            parent.id,
            "user",
            "fork",
            writer_principal="route_user_message",
        )
        operation_id = str(uuid.uuid4())
        body = {
            "operation_id": operation_id,
            "from_message_id": str(message.id),
            "new_message_content": "edited",
        }
        client = TestClient(app, raise_server_exceptions=False)
        original_copy = blob_service.copy_blobs_for_fork
        original_cleanup = blob_service.cleanup_blobs_for_fork
        partial_copied = threading.Barrier(2)
        resume_stale = threading.Barrier(2)
        call_guard = threading.Lock()
        copy_calls = 0
        cleanup_calls = 0

        async def controlled_copy(*args: Any, **kwargs: Any):
            nonlocal copy_calls
            with call_guard:
                copy_calls += 1
                invocation = copy_calls
            checkpoint = kwargs["checkpoint"]
            checkpoint_count = 0

            async def controlled_checkpoint() -> None:
                nonlocal checkpoint_count
                await checkpoint()
                checkpoint_count += 1
                if invocation == 1 and checkpoint_count == 3:
                    await run_sync_in_worker(partial_copied.wait, 60)
                    await run_sync_in_worker(resume_stale.wait, 60)

            return await original_copy(*args, **{**kwargs, "checkpoint": controlled_checkpoint})

        async def observed_cleanup(*args: Any, **kwargs: Any):
            nonlocal cleanup_calls
            cleanup_calls += 1
            return await original_cleanup(*args, **kwargs)

        with (
            patch.object(blob_service, "copy_blobs_for_fork", new=controlled_copy),
            patch.object(blob_service, "cleanup_blobs_for_fork", new=observed_cleanup),
        ):
            stale_task = asyncio.create_task(
                run_sync_in_worker(
                    client.post,
                    f"/api/sessions/{parent.id}/fork",
                    json=body,
                )
            )
            await run_sync_in_worker(partial_copied.wait, 60)
            with service._engine.connect() as conn:
                operation = conn.execute(
                    select(session_operation_receipts_table).where(
                        session_operation_receipts_table.c.session_id == str(parent.id),
                        session_operation_receipts_table.c.operation_id == operation_id,
                    )
                ).one()
                child_id = uuid.UUID(operation.result_session_id)
                assert (
                    conn.execute(
                        select(func.count()).select_from(blobs_table).where(blobs_table.c.session_id == str(child_id))
                    ).scalar_one()
                    == 1
                )
            # A dead worker loses EVERY database-clocked lease it held: the
            # receipt row, the parent's SESSION_FORK fence, and the
            # child's SESSION_FORK fence that was minted as a shadow of that
            # parent lease (same owner, same expiry). Expire all three so the
            # takeover winner acquires the parent lease honestly and then takes
            # the child over as an expired fence.
            #
            # Expiring only the parent's two leases made this test a
            # same-second race: the winner's re-acquired parent lease expires
            # at CURRENT_TIMESTAMP + lease (one-second resolution on SQLite),
            # and ``_resume_or_take_over_fork_child`` adopts a still-live child
            # only when its expiry EQUALS that value -- true exactly when the
            # stale worker's acquire and the winner's fell in the same clock
            # second, and false (an ``AuditIntegrityError``, "bound fork child
            # has an independently live session authority", answered as the
            # 500 integrity envelope) whenever the box was slow enough for the
            # two to straddle a boundary. The control below pins that refusal
            # deterministically.
            expired_at = datetime.now(UTC) - timedelta(seconds=1)
            _expire_dead_fork_worker_leases(
                service,
                parent_id=parent.id,
                operation_id=operation_id,
                child_id=child_id,
                expired_at=expired_at,
            )

            winner_response = await run_sync_in_worker(
                client.post,
                f"/api/sessions/{parent.id}/fork",
                json=body,
            )
            await run_sync_in_worker(resume_stale.wait, 60)
            stale_response = await stale_task

        assert winner_response.status_code == stale_response.status_code == 201, _fork_responses_diagnostic(winner_response, stale_response)
        assert winner_response.content == stale_response.content, _fork_responses_diagnostic(winner_response, stale_response)
        assert winner_response.json() == {"session_id": str(child_id)}
        assert copy_calls == 2
        assert cleanup_calls == 0
        child = await service.get_session(child_id)
        assert child.archived_at is None
        child_blob_ids = {item.id for item in await blob_service.list_blobs(child_id, limit=None)}
        assert child_blob_ids == {fork_blob_id(target_session_id=child_id, source_blob_id=source_blob.id) for source_blob in source_blobs}
        with service._engine.connect() as conn:
            assert (
                conn.execute(
                    select(func.count()).select_from(sessions_table).where(sessions_table.c.forked_from_session_id == str(parent.id))
                ).scalar_one()
                == 1
            )
            operation = conn.execute(
                select(session_operation_receipts_table).where(
                    session_operation_receipts_table.c.session_id == str(parent.id),
                    session_operation_receipts_table.c.operation_id == operation_id,
                )
            ).one()
            assert operation.status == "completed"
            assert operation.attempt == 2
            assert operation.result_session_id == str(child_id)

    @pytest.mark.asyncio
    async def test_a_bound_child_whose_fence_outlives_the_parent_lease_is_refused_not_adopted(self, tmp_path) -> None:
        """A live child fence the winner's parent lease does not cover is an integrity refusal.

        Deterministic form of the race the takeover test above used to lose:
        the parent's two leases are expired, the child's fence is left LIVE
        with an expiry no future acquire can equal (its own value plus an
        hour). ``_resume_or_take_over_fork_child`` then finds a child that
        is neither expired nor the shadow of the winner's parent lease and
        raises ``AuditIntegrityError("bound fork child has an independently
        live session authority")``; the route settles the winner's attempt as
        the closed ``integrity_error`` envelope. Under the old two-lease
        expiry the same refusal fired whenever the stale worker's acquire and
        the winner's straddled a CURRENT_TIMESTAMP second, so it needed no
        load to reproduce -- only a slow enough box. No sleep is needed here.
        """

        app, service, blob_service = _make_fork_app(tmp_path, file_backed=True)
        parent = await service.create_session("alice", "Parent", "local")
        for index in range(2):
            await create_blob_under_fence(service, blob_service, parent.id, f"source-{index}.csv", f"v\n{index}\n".encode(), "text/csv")
        message = await service.add_message(
            parent.id,
            "user",
            "fork",
            writer_principal="route_user_message",
        )
        operation_id = str(uuid.uuid4())
        body = {
            "operation_id": operation_id,
            "from_message_id": str(message.id),
            "new_message_content": "edited",
        }
        client = TestClient(app, raise_server_exceptions=False)
        original_copy = blob_service.copy_blobs_for_fork
        partial_copied = threading.Barrier(2)
        resume_stale = threading.Barrier(2)
        call_guard = threading.Lock()
        copy_calls = 0

        async def controlled_copy(*args: Any, **kwargs: Any):
            nonlocal copy_calls
            with call_guard:
                copy_calls += 1
                invocation = copy_calls
            checkpoint = kwargs["checkpoint"]
            checkpoint_count = 0

            async def controlled_checkpoint() -> None:
                nonlocal checkpoint_count
                await checkpoint()
                checkpoint_count += 1
                if invocation == 1 and checkpoint_count == 3:
                    await run_sync_in_worker(partial_copied.wait, 60)
                    await run_sync_in_worker(resume_stale.wait, 60)

            return await original_copy(*args, **{**kwargs, "checkpoint": controlled_checkpoint})

        with patch.object(blob_service, "copy_blobs_for_fork", new=controlled_copy):
            stale_task = asyncio.create_task(
                run_sync_in_worker(
                    client.post,
                    f"/api/sessions/{parent.id}/fork",
                    json=body,
                )
            )
            await run_sync_in_worker(partial_copied.wait, 60)
            with service._engine.connect() as conn:
                operation = conn.execute(
                    select(session_operation_receipts_table).where(
                        session_operation_receipts_table.c.session_id == str(parent.id),
                        session_operation_receipts_table.c.operation_id == operation_id,
                    )
                ).one()
                child_id = uuid.UUID(operation.result_session_id)
                child_fence = conn.execute(
                    select(session_operation_fences_table).where(
                        session_operation_fences_table.c.session_id == str(child_id),
                        session_operation_fences_table.c.released_at.is_(None),
                    )
                ).one()
            expired_at = datetime.now(UTC) - timedelta(seconds=1)
            _expire_dead_fork_worker_leases(
                service,
                parent_id=parent.id,
                operation_id=operation_id,
                child_id=child_id,
                expired_at=expired_at,
            )
            # Revive the child's fence alone, an hour past its minted expiry:
            # still live, and equal to no lease the winner can acquire. (One
            # second would NOT do: the winner's lease is CURRENT_TIMESTAMP +
            # 30 s, so a winner acquiring exactly one second after the stale
            # worker would match it -- that offset made this control flake
            # once in three runs before it was widened.)
            with service._engine.begin() as conn:
                conn.execute(
                    update(session_operation_fences_table)
                    .where(
                        session_operation_fences_table.c.session_id == str(child_id),
                        session_operation_fences_table.c.operation_id == child_fence.operation_id,
                    )
                    .values(lease_expires_at=child_fence.lease_expires_at + timedelta(hours=1))
                )

            winner_response = await run_sync_in_worker(
                client.post,
                f"/api/sessions/{parent.id}/fork",
                json=body,
            )
            await run_sync_in_worker(resume_stale.wait, 60)
            stale_response = await stale_task

        diagnostic = _fork_responses_diagnostic(winner_response, stale_response)
        assert winner_response.status_code == 500, diagnostic
        assert winner_response.json() == {
            "detail": {
                "error_type": "session_operation_terminal_failure",
                "failure_code": "integrity_error",
                "detail": "The operation could not verify its audit evidence.",
            }
        }, diagnostic
        assert copy_calls == 1, diagnostic
        with service._engine.connect() as conn:
            operation = conn.execute(
                select(session_operation_receipts_table).where(
                    session_operation_receipts_table.c.session_id == str(parent.id),
                    session_operation_receipts_table.c.operation_id == operation_id,
                )
            ).one()
            assert operation.status == "failed", diagnostic
            fence = conn.execute(
                select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(child_id))
            ).one()
            # The refusal adopted nothing: the child's fence is the row the
            # stale worker minted, untouched.
            assert fence.operation_id == child_fence.operation_id, diagnostic
            assert fence.operation_epoch == child_fence.operation_epoch, diagnostic

    @pytest.mark.asyncio
    async def test_successful_fork_lost_response_replays_exact_locator_and_rejects_hash_tamper(self, tmp_path) -> None:
        """A committed response is byte-stable, copy-once, and hash-verified on replay."""

        app, service, blob_service = _make_fork_app(tmp_path)
        parent = await service.create_session("alice", "Parent", "local")
        await create_blob_under_fence(service, blob_service, parent.id, "source.csv", b"a,b\n1,2\n", "text/csv")
        message = await service.add_message(
            parent.id,
            "user",
            "fork",
            writer_principal="route_user_message",
        )
        operation_id = str(uuid.uuid4())
        body = {
            "operation_id": operation_id,
            "from_message_id": str(message.id),
            "new_message_content": "edited",
        }
        original_copy = blob_service.copy_blobs_for_fork
        copy_calls = 0

        async def observed_copy(*args: Any, **kwargs: Any):
            nonlocal copy_calls
            copy_calls += 1
            return await original_copy(*args, **kwargs)

        client = TestClient(app, raise_server_exceptions=False)
        with patch.object(blob_service, "copy_blobs_for_fork", new=observed_copy):
            first = client.post(f"/api/sessions/{parent.id}/fork", json=body)
            replay = client.post(f"/api/sessions/{parent.id}/fork", json=body)

        assert first.status_code == replay.status_code == 201
        assert first.content == replay.content
        child_id = uuid.UUID(first.json()["session_id"])
        assert copy_calls == 1
        expected_hash = operation_receipt_response_hash(ForkSessionResponse(session_id=child_id))
        with service._engine.connect() as conn:
            assert (
                conn.execute(
                    select(func.count()).select_from(sessions_table).where(sessions_table.c.forked_from_session_id == str(parent.id))
                ).scalar_one()
                == 1
            )
            operation = conn.execute(
                select(session_operation_receipts_table).where(
                    session_operation_receipts_table.c.session_id == str(parent.id),
                    session_operation_receipts_table.c.operation_id == operation_id,
                )
            ).one()
            assert operation.response_hash == expected_hash

        with service._engine.begin() as conn:
            conn.execute(text("DROP TRIGGER trg_session_operation_receipts_terminal_immutable"))
            conn.execute(
                update(session_operation_receipts_table)
                .where(
                    session_operation_receipts_table.c.session_id == str(parent.id),
                    session_operation_receipts_table.c.operation_id == operation_id,
                )
                .values(response_hash="f" * 64)
            )
        tampered = client.post(f"/api/sessions/{parent.id}/fork", json=body)
        assert tampered.status_code == 500

    @pytest.mark.asyncio
    async def test_partial_copy_failure_cleans_exact_cohort_once_and_replays_terminal_failure(self, tmp_path) -> None:
        """The fail-CAS winner cleans copied blobs once while retaining strict evidence."""

        app, service, blob_service = _make_fork_app(tmp_path)
        parent = await service.create_session("alice", "Parent", "local")
        source_blobs = [
            await create_blob_under_fence(service, blob_service, parent.id, f"source-{index}.csv", f"v\n{index}\n".encode(), "text/csv")
            for index in range(2)
        ]
        message = await service.add_message(
            parent.id,
            "user",
            "fork",
            writer_principal="route_user_message",
        )
        operation_id = str(uuid.uuid4())
        body = {
            "operation_id": operation_id,
            "from_message_id": str(message.id),
            "new_message_content": "edited",
        }
        original_copy = blob_service.copy_blobs_for_fork
        original_cleanup = blob_service.cleanup_blobs_for_fork
        copy_calls = 0
        cleanup_calls = 0
        cleanup_results: list[Any] = []

        async def fail_after_first_copy(*args: Any, **kwargs: Any):
            nonlocal copy_calls
            copy_calls += 1
            checkpoint = kwargs["checkpoint"]
            checkpoint_count = 0

            async def failing_checkpoint() -> None:
                nonlocal checkpoint_count
                await checkpoint()
                checkpoint_count += 1
                if checkpoint_count == 3:
                    raise RuntimeError("injected fault after first durable blob copy")

            return await original_copy(*args, **{**kwargs, "checkpoint": failing_checkpoint})

        async def observed_cleanup(*args: Any, **kwargs: Any):
            nonlocal cleanup_calls
            cleanup_calls += 1
            result = await original_cleanup(*args, **kwargs)
            cleanup_results.append(result)
            return result

        client = TestClient(app, raise_server_exceptions=False)
        with (
            patch.object(blob_service, "copy_blobs_for_fork", new=fail_after_first_copy),
            patch.object(blob_service, "cleanup_blobs_for_fork", new=observed_cleanup),
        ):
            first = client.post(f"/api/sessions/{parent.id}/fork", json=body)
            replay = client.post(f"/api/sessions/{parent.id}/fork", json=body)

        assert first.status_code == replay.status_code == 500
        assert first.content == replay.content
        assert first.json()["detail"]["failure_code"] == "operation_failed"
        assert copy_calls == cleanup_calls == 1
        assert len(cleanup_results) == 1
        with service._engine.connect() as conn:
            operation = conn.execute(
                select(session_operation_receipts_table).where(
                    session_operation_receipts_table.c.session_id == str(parent.id),
                    session_operation_receipts_table.c.operation_id == operation_id,
                )
            ).one()
            assert operation.status == "failed"
            assert operation.failure_code == "operation_failed"
            assert operation.result_session_id is None
            child_id = uuid.UUID(
                conn.execute(select(sessions_table.c.id).where(sessions_table.c.forked_from_session_id == str(parent.id))).scalar_one()
            )
            child = conn.execute(select(sessions_table).where(sessions_table.c.id == str(child_id))).one()
            assert child.archived_at is not None
            assert (
                conn.execute(select(func.count()).select_from(blobs_table).where(blobs_table.c.session_id == str(child_id))).scalar_one()
                == 0
            )
            plan_rows = conn.execute(
                select(chat_messages_table.c.content).where(
                    chat_messages_table.c.session_id == str(child_id),
                    chat_messages_table.c.role == "audit",
                    chat_messages_table.c.writer_principal == "session_fork",
                )
            ).all()
        assert len(plan_rows) == 1
        plan = json.loads(plan_rows[0].content)
        assert plan["schema"] == "session-fork-blob-plan.v1"
        assert plan["source_session_id"] == str(parent.id)
        assert plan["child_session_id"] == str(child_id)
        assert plan["operation_id"] == operation_id
        assert {entry["source_blob_id"] for entry in plan["source_blobs"]} == {str(blob.id) for blob in source_blobs}
        assert set(cleanup_results[0].deleted_ids) == {
            fork_blob_id(target_session_id=child_id, source_blob_id=uuid.UUID(plan["source_blobs"][0]["source_blob_id"]))
        }
        assert cleanup_results[0].errors == ()

    @pytest.mark.asyncio
    async def test_staged_archived_child_is_404_through_session_and_blob_public_gates(self, tmp_path) -> None:
        from fastapi import HTTPException

        from elspeth.web.sessions.ownership import verify_session_ownership

        app, service, blob_service = _make_fork_app(tmp_path)
        parent = await service.create_session("alice", "Parent", "local")
        fork_message = await service.add_message(
            parent.id,
            "user",
            "fork",
            writer_principal="route_user_message",
        )
        # The staged child's only blobs are the fork's own copies: its fence
        # is held by the fork operation, so nothing else can create there.
        parent_blob = await create_blob_under_fence(service, blob_service, parent.id, "staged.csv", b"private staged bytes", "text/csv")
        parent_context = await service._run_sync(
            lambda: service.session_operation_authority.acquire(
                session_id=parent.id,
                operation_kind=SessionOperationKind.SESSION_FORK,
                owner_instance_id=service.session_operation_owner_instance_id,
                lease_seconds=service.session_operation_lease_seconds,
            )
        )
        claimed = await service.reserve_operation_receipt(
            session_id=parent.id,
            operation_id=str(uuid.uuid4()),
            kind="session_fork",
            request_hash="a" * 64,
            actor="test",
            lease_seconds=300,
            session_operation_context=parent_context,
        )
        assert isinstance(claimed, OperationReceiptClaimed)
        staged = await service.fork_session(
            SessionForkParentAuthority(parent_context=parent_context, receipt_fence=claimed.fence),
            fork_message_id=fork_message.id,
            new_message_content="edited",
        )

        async def checkpoint() -> None:
            return None

        copied = await blob_service.copy_blobs_for_fork(
            parent.id,
            staged.session.id,
            staged.blob_plan,
            BlobForkWriteFence(
                source_session_id=parent.id,
                target_session_id=staged.session.id,
                operation_id=claimed.fence.operation_id,
                lease_token=claimed.fence.lease_token,
                attempt=claimed.fence.attempt,
            ),
            checkpoint=checkpoint,
        )
        staged_blob = copied[parent_blob.id]
        assert staged_blob.session_id == staged.session.id
        client = TestClient(app)

        listed = client.get("/api/sessions?include_archived=true")
        assert listed.status_code == 200
        assert str(staged.session.id) not in {item["id"] for item in listed.json()}
        assert client.get(f"/api/sessions/{staged.session.id}").status_code == 404
        assert client.get(f"/api/sessions/{staged.session.id}/messages").status_code == 404
        assert client.get(f"/api/sessions/{staged.session.id}/blobs").status_code == 404
        assert client.get(f"/api/sessions/{staged.session.id}/blobs/{staged_blob.id}").status_code == 404
        assert client.delete(f"/api/sessions/{staged.session.id}/blobs/{staged_blob.id}").status_code == 404
        with pytest.raises(HTTPException) as shared_gate:
            await verify_session_ownership(
                staged.session.id,
                UserIdentity(user_id="alice", username="alice"),
                type("RequestStub", (), {"app": app})(),
            )
        assert shared_gate.value.status_code == 404

    @pytest.mark.asyncio
    async def test_fork_endpoint_creates_session(self, tmp_path) -> None:
        app, service, _ = _make_fork_app(tmp_path)
        client = TestClient(app)

        session = await service.create_session("alice", "Original", "local")
        msg = await service.add_message(session.id, "user", "Hello world", writer_principal="route_user_message")

        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg.id),
                "new_message_content": "Hello universe",
            },
        )

        assert response.status_code == 201
        body = response.json()
        assert set(body) == {"session_id"}
        child_id = uuid.UUID(body["session_id"])
        child = await service.get_session(child_id)
        assert child.forked_from_session_id == session.id
        assert child.forked_from_message_id == msg.id
        assert "(fork)" in child.title

        # New session should have system + edited user messages
        msgs = await service.get_messages(child_id, limit=None)
        assert any(message.role == "system" for message in msgs)
        assert any(message.content == "Hello universe" for message in msgs)

    @pytest.mark.asyncio
    async def test_fork_blob_rewrite_persists_session_fork_provenance(self, tmp_path) -> None:
        """Fork-time blob remapping is still part of the fork writer path."""
        app, service, blob_service = _make_fork_app(tmp_path)
        client = TestClient(app)

        session = await service.create_session("alice", "Original", "local")
        blob = await create_blob_under_fence(
            service,
            blob_service,
            session.id,
            "data.csv",
            b"a,b\n1,2",
            "text/csv",
        )
        source_state = await service.save_composition_state(
            session.id,
            CompositionStateData(
                sources={
                    "my_csv": {
                        "plugin": "csv",
                        "on_success": "rows",
                        "on_validation_failure": "discard",
                        "options": {
                            "blob_ref": str(blob.id),
                            "path": blob.storage_path,
                        },
                    }
                },
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
        msg = await service.add_message(
            session.id,
            "user",
            "Process this",
            composition_state_id=source_state.id,
            writer_principal="route_user_message",
        )

        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg.id),
                "new_message_content": "Process that instead",
            },
        )

        assert response.status_code == 201
        fork_session_id = response.json()["session_id"]
        assert _read_composition_state_provenances(service, fork_session_id) == ["session_fork"]

    @pytest.mark.asyncio
    async def test_fork_endpoint_idor_protection(self, tmp_path) -> None:
        """Fork endpoint returns 404 for sessions not owned by the user."""
        app, service, _ = _make_fork_app(tmp_path, user_id="alice")
        client = TestClient(app)

        # Create a session as "bob" directly in the service (bypassing auth)
        with service._engine.begin() as conn:
            ensure_test_identity(conn, identity_id="bob")
        bob_session = await service.create_session("bob", "Bob's Session", "local")
        msg = await service.add_message(bob_session.id, "user", "Hello", writer_principal="route_user_message")

        # Alice tries to fork Bob's session
        response = client.post(
            f"/api/sessions/{bob_session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg.id),
                "new_message_content": "Hi",
            },
        )

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_fork_endpoint_nonexistent_message(self, tmp_path) -> None:
        app, service, _ = _make_fork_app(tmp_path)
        client = TestClient(app)

        session = await service.create_session("alice", "Test", "local")
        await service.add_message(session.id, "user", "Hello", writer_principal="route_user_message")

        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(uuid.uuid4()),
                "new_message_content": "Hi",
            },
        )

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_fork_preserves_original_messages(self, tmp_path) -> None:
        """Original session is unchanged after fork via endpoint."""
        app, service, _ = _make_fork_app(tmp_path)
        client = TestClient(app)

        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "First", writer_principal="route_user_message")
        msg2 = await service.add_message(session.id, "user", "Second", writer_principal="route_user_message")

        # Get message count before fork
        msgs_before = await service.get_messages(session.id)

        client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg2.id),
                "new_message_content": "Second edited",
            },
        )

        # Verify original unchanged
        msgs_after = await service.get_messages(session.id)
        assert len(msgs_after) == len(msgs_before)

    @pytest.mark.asyncio
    async def test_fork_copies_blobs(self, tmp_path) -> None:
        """Blobs from source session are copied to forked session."""
        app, service, blob_service = _make_fork_app(tmp_path)
        client = TestClient(app)

        session = await service.create_session("alice", "Original", "local")
        await create_blob_under_fence(
            service,
            blob_service,
            session.id,
            "data.csv",
            b"a,b,c\n1,2,3",
            "text/csv",
        )
        msg = await service.add_message(session.id, "user", "Process this", writer_principal="route_user_message")

        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg.id),
                "new_message_content": "Process that instead",
            },
        )

        assert response.status_code == 201
        new_session_id = uuid.UUID(response.json()["session_id"])

        # Verify blob was copied to new session
        new_blobs = await blob_service.list_blobs(new_session_id)
        assert len(new_blobs) == 1
        assert new_blobs[0].filename == "data.csv"
        assert new_blobs[0].session_id == new_session_id

        # Verify content matches
        content = await read_blob_content_under_fence(service, blob_service, new_session_id, new_blobs[0].id)
        assert content == b"a,b,c\n1,2,3"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source_key", ["path", "file"])
    async def test_fork_rewrites_blob_backed_source_paths_to_copied_blob(
        self,
        tmp_path,
        source_key: str,
    ) -> None:
        """Forked composition state must point at the copied blob, not the source session.

        The blob subsystem accepts both ``path`` and ``file`` as blob-backed
        source references, so fork rewriting must remap both shapes.
        """
        app, service, blob_service = _make_fork_app(tmp_path)
        client = TestClient(app)

        session = await service.create_session("alice", "Original", "local")
        original_blob = await create_blob_under_fence(
            service,
            blob_service,
            session.id,
            "data.csv",
            b"a,b,c\n1,2,3",
            "text/csv",
        )
        source_state = await service.save_composition_state(
            session.id,
            CompositionStateData(
                source={
                    "plugin": "csv",
                    "on_success": "rows",
                    "on_validation_failure": "discard",
                    "options": {
                        source_key: original_blob.storage_path,
                    },
                },
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
        msg = await service.add_message(
            session.id,
            "user",
            "Process this",
            composition_state_id=source_state.id,
            writer_principal="route_user_message",
        )

        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg.id),
                "new_message_content": "Process that instead",
            },
        )

        assert response.status_code == 201
        new_session_id = uuid.UUID(response.json()["session_id"])

        copied_blobs = await blob_service.list_blobs(new_session_id)
        assert len(copied_blobs) == 1
        copied_blob = copied_blobs[0]

        copied_state = await service.get_current_state(new_session_id)
        assert copied_state is not None
        options = copied_state.sources["source"]["options"]
        assert options["blob_ref"] == str(copied_blob.id)
        assert options[source_key] == copied_blob.storage_path
        assert options[source_key] != original_blob.storage_path

    @pytest.mark.asyncio
    async def test_fork_rewrites_inline_content_markers_to_copied_blobs(self, tmp_path) -> None:
        """Forked inline_content refs must point at copied blobs in the target session."""
        app, service, blob_service = _make_fork_app(tmp_path)
        client = TestClient(app)

        session = await service.create_session("alice", "Original", "local")
        original_blob = await create_blob_under_fence(
            service,
            blob_service,
            session.id,
            "prompt.txt",
            b"Classify this row.",
            "text/plain",
        )
        marker = {
            "blob_ref": str(original_blob.id),
            "mode": "inline_content",
            "sha256": original_blob.content_hash,
            "encoding": "utf-16",
        }
        source_state = await service.save_composition_state(
            session.id,
            CompositionStateData(
                source={
                    "plugin": "csv",
                    "on_success": "rows",
                    "on_validation_failure": "discard",
                    "options": {
                        "path": original_blob.storage_path,
                    },
                },
                nodes=[
                    {
                        "id": "classify",
                        "node_type": "transform",
                        "plugin": "llm",
                        "input": "rows",
                        "on_success": "results",
                        "on_error": "discard",
                        "options": {"prompt_template": marker},
                    }
                ],
                outputs=[
                    {
                        "name": "results",
                        "plugin": "json",
                        "on_write_failure": "discard",
                        "options": {"header": marker},
                    }
                ],
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
        msg = await service.add_message(
            session.id,
            "user",
            "Process this",
            composition_state_id=source_state.id,
            writer_principal="route_user_message",
        )

        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg.id),
                "new_message_content": "Process that instead",
            },
        )

        assert response.status_code == 201
        new_session_id = uuid.UUID(response.json()["session_id"])
        copied_blob = (await blob_service.list_blobs(new_session_id))[0]

        copied_state = await service.get_current_state(new_session_id)
        assert copied_state is not None
        assert copied_state.nodes is not None
        assert copied_state.outputs is not None
        copied_node_marker = copied_state.nodes[0]["options"]["prompt_template"]
        copied_output_marker = copied_state.outputs[0]["options"]["header"]

        assert copied_node_marker == {
            "blob_ref": str(copied_blob.id),
            "mode": "inline_content",
            "sha256": original_blob.content_hash,
            "encoding": "utf-16",
        }
        assert copied_output_marker == copied_node_marker
        state_blob_refs = repr((copied_state.sources, copied_state.nodes, copied_state.outputs))
        assert str(original_blob.id) not in state_blob_refs

    @pytest.mark.asyncio
    async def test_fork_inline_content_marker_without_copied_blob_fails_closed(self, tmp_path) -> None:
        """Inline-content refs must be audited even when no source blobs are copied."""
        app, service, _blob_service = _make_fork_app(tmp_path)

        session = await service.create_session("alice", "Original", "local")
        missing_blob_id = uuid.uuid4()
        source_state = await service.save_composition_state(
            session.id,
            CompositionStateData(
                nodes=[
                    {
                        "id": "classify",
                        "node_type": "transform",
                        "plugin": "llm",
                        "input": "rows",
                        "on_success": "results",
                        "on_error": "discard",
                        "options": {
                            "prompt_template": {
                                "blob_ref": str(missing_blob_id),
                                "mode": "inline_content",
                                "sha256": "a" * 64,
                            }
                        },
                    }
                ],
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
        msg = await service.add_message(
            session.id,
            "user",
            "Process this",
            composition_state_id=source_state.id,
            writer_principal="route_user_message",
        )

        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg.id),
                "new_message_content": "Process that instead",
            },
        )

        assert response.status_code == 409, response.text
        assert "classify" in response.json()["detail"] and str(missing_blob_id) in response.text
        with service._engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(sessions_table)) == 1
            assert conn.scalar(select(func.count()).select_from(session_operation_receipts_table)) == 0

    @pytest.mark.asyncio
    async def test_fork_preserves_original_messages_status_check(self, tmp_path) -> None:
        """Fork endpoint returns 201 and original session is unchanged."""
        app, service, _ = _make_fork_app(tmp_path)
        client = TestClient(app)

        session = await service.create_session("alice", "Original", "local")
        await service.add_message(session.id, "user", "First", writer_principal="route_user_message")
        msg2 = await service.add_message(session.id, "user", "Second", writer_principal="route_user_message")

        msgs_before = await service.get_messages(session.id)

        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg2.id),
                "new_message_content": "Second edited",
            },
        )

        assert response.status_code == 201
        msgs_after = await service.get_messages(session.id)
        assert len(msgs_after) == len(msgs_before)

    @pytest.mark.asyncio
    async def test_fork_from_assistant_message_returns_422(self, tmp_path) -> None:
        """Forking from an assistant message returns 422, not 404."""
        app, service, _ = _make_fork_app(tmp_path)
        client = TestClient(app)

        session = await service.create_session("alice", "Test", "local")
        await service.add_message(session.id, "user", "Hello", writer_principal="route_user_message")
        assistant_msg = await service.add_message(session.id, "assistant", "Hi", writer_principal="compose_loop")

        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(assistant_msg.id),
                "new_message_content": "Hi",
            },
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_fork_blob_quota_exceeded_returns_413(self, tmp_path) -> None:
        """Fork returns and replays the same closed, safe 413 quota failure."""
        # Create blob service with very small quota
        from sqlalchemy.pool import StaticPool

        engine = create_session_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="alice")
        session_service = FencedSessionServiceHarness(
            engine,
            telemetry=build_sessions_telemetry(),
            log=structlog.get_logger("test"),
        )
        # Source blob service has generous quota; we'll swap to a tight one for the fork
        blob_service = BlobServiceImpl(engine, tmp_path, max_storage_per_session=500)

        app = FastAPI()

        identity = UserIdentity(user_id="alice", username="alice")

        async def mock_user():
            return identity

        app.dependency_overrides[get_current_user] = mock_user
        app.state.session_service = session_service
        app.state.blob_service = blob_service
        app.state.settings = WebSettings(
            data_dir=tmp_path,
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        wire_test_pipeline_user_authority(app, identity_id="alice", engine=engine)
        app.state.composer_service = None

        from elspeth.web.middleware.rate_limit import ComposerRateLimiter

        app.state.rate_limiter = ComposerRateLimiter(limit=100)
        router = create_session_router()
        app.include_router(router)

        client = TestClient(app)

        # Create source session with blobs using the generous-quota service
        session = await session_service.create_session("alice", "Original", "local")
        await create_blob_under_fence(
            session_service,
            blob_service,
            session.id,
            "big.csv",
            b"x" * 200,
            "text/csv",
        )

        # Now swap the blob service on the app to one with a tiny quota (50 bytes)
        # so the fork's copy will exceed the target session quota
        tight_blob_service = BlobServiceImpl(engine, tmp_path, max_storage_per_session=50)
        app.state.blob_service = tight_blob_service
        msg = await session_service.add_message(session.id, "user", "Go", writer_principal="route_user_message")

        operation_id = str(uuid.uuid4())
        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": operation_id,
                "from_message_id": str(msg.id),
                "new_message_content": "Go edited",
            },
        )
        replay = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": operation_id,
                "from_message_id": str(msg.id),
                "new_message_content": "Go edited",
            },
        )

        assert response.status_code == replay.status_code == 413
        assert (
            response.json()
            == replay.json()
            == {
                "detail": {
                    "error_type": "session_operation_terminal_failure",
                    "failure_code": "quota_exceeded",
                    "detail": "The operation exceeded the session storage quota.",
                }
            }
        )

        # The staged child remains hidden as integrity evidence.
        sessions = await session_service.list_sessions("alice", "local")
        assert len(sessions) == 1  # Only the original remains

    @pytest.mark.asyncio
    async def test_fork_with_non_uuid_blob_ref_raises_audit_integrity_error_and_archives(self, tmp_path) -> None:
        """Tier 1 anomaly: non-UUID blob_ref in composition_states.source must crash.

        composition_states.source is our own data (Tier 1).  blob_ref is
        written by composer/tools.py as a UUID string; a malformed value at
        fork time indicates a write-path bug, DB corruption, or tampering
        and must crash under the Tier 1 rules in
        docs/guides/data-trust-and-error-handling.md §The Three-Tier Trust
        Model.  Silently skipping
        the remap would leave the forked session's blob_ref pointing at the
        source session's blob (cross-session reference, audit-contradictory).

        The fork coordinator must fail the operation, retain its already
        archived child and frozen plan as evidence, and compensate only any
        copied child blobs. The partial child must remain hidden from users.
        """
        app, service, blob_service = _make_fork_app(tmp_path)

        session = await service.create_session("alice", "Original", "local")

        # Tier 1 anomaly: persist a non-UUID blob_ref (simulates corrupt
        # or tampered source data).
        await service.save_composition_state(
            session.id,
            CompositionStateData(
                source={
                    "plugin": "csv",
                    "on_success": "rows",
                    "on_validation_failure": "discard",
                    "options": {"blob_ref": "not-a-valid-uuid", "path": "/data/x.csv"},
                },
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )

        current_state = await service.get_current_state(session.id)
        assert current_state is not None
        msg = await service.add_message(
            session.id,
            "user",
            "Hello",
            composition_state_id=current_state.id,
            writer_principal="route_user_message",
        )

        # Create a blob so blob_map is non-empty (triggers the rewrite path).
        await create_blob_under_fence(
            service,
            blob_service,
            session.id,
            "data.csv",
            b"a,b\n1,2",
            "text/csv",
        )

        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg.id),
                "new_message_content": "Hello edited",
            },
        )
        assert response.status_code == 500

        # The failed archived child is retained as evidence but stays hidden;
        # only the original remains visible to the owner.
        sessions = await service.list_sessions("alice", "local")
        assert len(sessions) == 1

    @pytest.mark.asyncio
    async def test_fork_with_non_string_blob_ref_raises_audit_integrity_error_and_archives(self, tmp_path) -> None:
        """Tier 1 anomaly: blob_ref must be the composer-written UUID string."""
        app, service, blob_service = _make_fork_app(tmp_path)

        session = await service.create_session("alice", "Original", "local")

        await service.save_composition_state(
            session.id,
            CompositionStateData(
                source={
                    "plugin": "csv",
                    "on_success": "rows",
                    "on_validation_failure": "discard",
                    "options": {"blob_ref": 123, "path": "/data/x.csv"},
                },
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )

        current_state = await service.get_current_state(session.id)
        assert current_state is not None
        msg = await service.add_message(
            session.id,
            "user",
            "Hello",
            composition_state_id=current_state.id,
            writer_principal="route_user_message",
        )

        await create_blob_under_fence(
            service,
            blob_service,
            session.id,
            "data.csv",
            b"a,b\n1,2",
            "text/csv",
        )

        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg.id),
                "new_message_content": "Hello edited",
            },
        )
        assert response.status_code == 500

        sessions = await service.list_sessions("alice", "local")
        assert len(sessions) == 1

    @pytest.mark.asyncio
    async def test_fork_non_quota_blob_error_archives_session(self, tmp_path) -> None:
        """Non-quota blob failures during fork must archive the new session.

        copy_blobs_for_fork can fail for reasons other than quota (missing
        blob row, filesystem error, DB disconnect). The fork route must fail
        the operation, retain its hidden archived child and frozen plan, and
        compensate only copied child blobs.
        """
        app, service, blob_service = _make_fork_app(tmp_path)

        session = await service.create_session("alice", "Original", "local")
        await create_blob_under_fence(service, blob_service, session.id, "data.csv", b"a,b\n1,2", "text/csv")
        msg = await service.add_message(session.id, "user", "Go", writer_principal="route_user_message")

        # Use raise_server_exceptions=False so the 500 is returned as an
        # HTTP response rather than propagated as a Python exception.
        client = TestClient(app, raise_server_exceptions=False)

        async def fail_copy_blobs_for_fork(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("disk I/O error")

        with patch.object(
            blob_service,
            "copy_blobs_for_fork",
            new=fail_copy_blobs_for_fork,
        ):
            response = client.post(
                f"/api/sessions/{session.id}/fork",
                json={
                    "operation_id": str(uuid.uuid4()),
                    "from_message_id": str(msg.id),
                    "new_message_content": "Go edited",
                },
            )

        assert response.status_code == 500

        # The retained failed child is hidden from the public list.
        sessions = await service.list_sessions("alice", "local")
        assert len(sessions) == 1  # Only the original remains

    @pytest.mark.asyncio
    async def test_fork_state_rewrite_failure_archives_session(self, tmp_path) -> None:
        """Failure during state rewrite after blob copy must archive the fork.

        If settlement fails after staging and blob copy, the copied blobs must
        be compensated while the hidden archived child and frozen plan remain
        as failure evidence.
        """
        app, service, blob_service = _make_fork_app(tmp_path)

        session = await service.create_session("alice", "Original", "local")

        # Save a state with a blob_ref so the rewrite path is triggered
        blob = await create_blob_under_fence(
            service,
            blob_service,
            session.id,
            "data.csv",
            b"a,b\n1,2",
            "text/csv",
        )
        await service.save_composition_state(
            session.id,
            CompositionStateData(
                source={
                    "plugin": "csv",
                    "on_success": "rows",
                    "on_validation_failure": "discard",
                    "options": {"blob_ref": str(blob.id), "path": blob.storage_path},
                },
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )

        current_state = await service.get_current_state(session.id)
        assert current_state is not None
        msg = await service.add_message(
            session.id,
            "user",
            "Go",
            composition_state_id=current_state.id,
            writer_principal="route_user_message",
        )

        # Use raise_server_exceptions=False so the 500 is returned as an
        # HTTP response rather than propagated as a Python exception.
        client = TestClient(app, raise_server_exceptions=False)

        async def fail_settle_fork_operation_receipt(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("DB write failed")

        with patch.object(
            service,
            "settle_fork_operation_receipt",
            new=fail_settle_fork_operation_receipt,
        ):
            response = client.post(
                f"/api/sessions/{session.id}/fork",
                json={
                    "operation_id": str(uuid.uuid4()),
                    "from_message_id": str(msg.id),
                    "new_message_content": "Go edited",
                },
            )

        assert response.status_code == 500

        # The retained failed child is hidden from the public list.
        sessions = await service.list_sessions("alice", "local")
        assert len(sessions) == 1  # Only the original remains

    @pytest.mark.asyncio
    async def test_fork_cleanup_failure_preserves_primary_exception_with_note(self, tmp_path) -> None:
        """Fork-blob compensation failure must not mask the real cause.

        If copy_blobs_for_fork raises and cleanup_blobs_for_fork also fails,
        the operator must still see the original blob-copy failure as the
        headline. A RecoveryFailed[...] note identifies copied blob residue
        on the retained archived evidence child for manual cleanup.

        Without this guarantee, a rare cleanup failure would replace the
        true root cause in tracebacks, sending operators down the wrong
        investigation path.
        """
        app, service, blob_service = _make_fork_app(tmp_path)

        session = await service.create_session("alice", "Original", "local")
        await create_blob_under_fence(service, blob_service, session.id, "data.csv", b"a,b\n1,2", "text/csv")
        msg = await service.add_message(session.id, "user", "Go", writer_principal="route_user_message")

        primary = RuntimeError("disk I/O error during blob copy")
        cleanup = OSError("permission denied removing blob dir")

        # The route maps the primary to a closed HTTP error. Inspect its
        # retained notes and the independent operator cleanup record.
        client = TestClient(app)

        async def fail_copy_blobs_for_fork(*args: Any, **kwargs: Any) -> None:
            raise primary

        async def fail_cleanup_blobs_for_fork(*args: Any, **kwargs: Any) -> None:
            raise cleanup

        operation_id = str(uuid.uuid4())
        with (
            patch.object(
                blob_service,
                "copy_blobs_for_fork",
                new=fail_copy_blobs_for_fork,
            ),
            patch.object(
                blob_service,
                "cleanup_blobs_for_fork",
                new=fail_cleanup_blobs_for_fork,
            ),
            structlog.testing.capture_logs() as logs,
        ):
            response = client.post(
                f"/api/sessions/{session.id}/fork",
                json={
                    "operation_id": operation_id,
                    "from_message_id": str(msg.id),
                    "new_message_content": "Go edited",
                },
            )

        assert response.status_code == 500

        # RecoveryFailed[...] note identifies residual copied-blob custody.
        notes = primary.__notes__
        assert any("RecoveryFailed[OSError]" in note for note in notes), f"expected RecoveryFailed[OSError] note, got: {notes!r}"
        assert all("permission denied removing blob dir" not in note for note in notes)
        assert any("fork blob cleanup failed" in note.lower() for note in notes)
        records = [record for record in logs if record["event"] == "session.fork_blob_cleanup_failed"]
        assert len(records) == 1
        record = records[0]
        assert record["session_id"] == str(session.id)
        assert record["operation_id"] == operation_id
        assert record["exc_class"] == "OSError"
        child_id = record["child_session_id"]
        assert child_id != str(session.id)
        assert any(child_id in note for note in notes)
        assert "permission denied removing blob dir" not in repr(records)
        assert "permission denied removing blob dir" not in response.text

    @pytest.mark.asyncio
    async def test_fork_cleanup_integrity_survives_failure_settlement_fence_loss(self, tmp_path) -> None:
        from elspeth.contracts.errors import AuditIntegrityError
        from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost

        app, service, blob_service = _make_fork_app(tmp_path)
        session = await service.create_session("alice", "Original", "local")
        msg = await service.add_message(session.id, "user", "Go", writer_principal="route_user_message")
        integrity = AuditIntegrityError("fork compensation integrity")
        fence_loss = SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
        settlements = 0

        async def fail_copy(*args: Any, **kwargs: Any) -> None:
            raise OSError("copy failed")

        async def fail_cleanup(*args: Any, **kwargs: Any) -> None:
            raise integrity

        async def fail_settlement(*args: Any, **kwargs: Any) -> None:
            nonlocal settlements
            settlements += 1
            raise fence_loss

        with (
            patch.object(blob_service, "copy_blobs_for_fork", new=fail_copy),
            patch.object(blob_service, "cleanup_blobs_for_fork", new=fail_cleanup),
            patch.object(service, "fail_fork_operation_receipt", new=fail_settlement),
            pytest.raises(AuditIntegrityError) as caught,
        ):
            TestClient(app).post(
                f"/api/sessions/{session.id}/fork",
                json={"operation_id": str(uuid.uuid4()), "from_message_id": str(msg.id), "new_message_content": "Edited"},
            )
        assert caught.value is integrity
        assert integrity.__cause__ is fence_loss
        assert settlements == 1

    @pytest.mark.asyncio
    async def test_fork_top_level_blob_ref_without_copied_blob_fails_closed(self, tmp_path) -> None:
        """sources[].options.blob_ref must be guarded even when blob_map is empty.

        When copy_blobs_for_fork returns {} (because the referenced blob was
        deleted from the source session before the fork), the per-source loop
        was gated on ``blob_map`` being non-empty.  That made the inner guard
        at ``if old_uuid not in blob_map: raise AuditIntegrityError(...)``
        unreachable in exactly the case it protects: a source whose options
        carry a stale blob_ref with no corresponding copied blob.

        Refuse the missing file before staging. A stale parent reference
        must never reach a child, even a hidden one.
        """
        app, service, _blob_service = _make_fork_app(tmp_path)

        session = await service.create_session("alice", "Original", "local")

        # Persist a composition state whose source options carry a blob_ref
        # for a blob that does NOT exist (simulating a deleted blob).
        # No actual blob is created → copy_blobs_for_fork returns {}.
        missing_blob_id = uuid.uuid4()
        source_state = await service.save_composition_state(
            session.id,
            CompositionStateData(
                sources={
                    "my_csv": {
                        "plugin": "csv",
                        "on_success": "rows",
                        "on_validation_failure": "discard",
                        "options": {
                            "blob_ref": str(missing_blob_id),
                            "path": "/data/deleted.csv",
                        },
                    }
                },
                metadata_={"name": "Draft", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
        msg = await service.add_message(
            session.id,
            "user",
            "Process this",
            composition_state_id=source_state.id,
            writer_principal="route_user_message",
        )

        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            f"/api/sessions/{session.id}/fork",
            json={
                "operation_id": str(uuid.uuid4()),
                "from_message_id": str(msg.id),
                "new_message_content": "Process that instead",
            },
        )
        assert response.status_code == 409, response.text
        assert "my_csv" in response.json()["detail"] and str(missing_blob_id) in response.text
        with service._engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(sessions_table)) == 1
            assert conn.scalar(select(func.count()).select_from(session_operation_receipts_table)) == 0


async def _lapse_and_delete_parent(service: SessionServiceImpl, parent_id: uuid.UUID) -> None:
    """A stalled fork's leases lapse by the database clock, then the user deletes the parent."""
    from elspeth.web.coordination.database_clock import database_now

    with service._engine.begin() as conn:
        lapsed = database_now(conn) - timedelta(hours=1)
        conn.execute(
            update(session_operation_receipts_table)
            .where(
                session_operation_receipts_table.c.session_id == str(parent_id),
                session_operation_receipts_table.c.status == "in_progress",
            )
            .values(lease_expires_at=lapsed)
        )
        conn.execute(
            update(session_operation_fences_table)
            .where(session_operation_fences_table.c.session_id == str(parent_id))
            .values(lease_expires_at=lapsed)
        )
    await service.archive_session(parent_id)


class TestForkParentArchivedUnderRejoin:
    """A fork whose parent was deleted while its fence had lapsed answers 404, never the exhausted-rejoin 500.

    Every fence-loss ``continue`` in the fork route's rejoin loop (settlement,
    failure before staging, blob cleanup, failure after staging) re-enters the
    reservation, which meets the archived parent as
    ``FenceLossReason.OWNER_INACTIVE``.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "site",
        ["control_archived_before_request", "settlement", "failure_before_staging", "cleanup_after_staging", "failure_after_staging"],
    )
    async def test_fork_whose_parent_was_deleted_under_a_lapsed_fence_returns_404(self, tmp_path, site: str) -> None:
        from structlog.testing import capture_logs

        from elspeth.contracts.blobs import BlobForkFenceLostError
        from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost

        app, service, blob_service = _make_fork_app(tmp_path)
        session = await service.create_session("alice", "Original", "local")
        message = await service.add_message(session.id, "user", "Go", writer_principal="route_user_message")
        operation_id = str(uuid.uuid4())
        body = {"operation_id": operation_id, "from_message_id": str(message.id), "new_message_content": "Go edited"}

        async def lapse_delete_and_lose_fence(*_args: object, **_kwargs: object) -> None:
            await _lapse_and_delete_parent(service, session.id)
            raise SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)

        async def lapse_delete_and_lose_blob_fence(*_args: object, **_kwargs: object) -> None:
            await _lapse_and_delete_parent(service, session.id)
            raise BlobForkFenceLostError(operation_id, attempt=1)

        async def fail_step(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("fork step failed")

        patches: list[Any] = []
        if site == "control_archived_before_request":
            # Control: a parent soft-archived before the request is refused by
            # the ownership check (404) before the fork loop runs, so this case
            # holds with or without the OWNER_INACTIVE mapping. The other four
            # meet the archived parent only on rejoin.
            with service._engine.begin() as conn:
                conn.execute(
                    update(sessions_table).where(sessions_table.c.id == str(session.id)).values(archived_at=func.current_timestamp())
                )
        elif site == "settlement":
            patches = [patch.object(service, "settle_fork_operation_receipt", new=lapse_delete_and_lose_fence)]
        elif site == "failure_before_staging":
            patches = [
                patch.object(service, "fork_session", new=fail_step),
                patch.object(service, "fail_operation_receipt", new=lapse_delete_and_lose_fence),
            ]
        elif site == "cleanup_after_staging":
            patches = [
                patch.object(blob_service, "copy_blobs_for_fork", new=fail_step),
                patch.object(blob_service, "cleanup_blobs_for_fork", new=lapse_delete_and_lose_blob_fence),
            ]
        else:
            patches = [
                patch.object(blob_service, "copy_blobs_for_fork", new=fail_step),
                patch.object(service, "fail_fork_operation_receipt", new=lapse_delete_and_lose_fence),
            ]
        for active in patches:
            active.start()
        try:
            with capture_logs() as logs:
                response = TestClient(app, raise_server_exceptions=False).post(f"/api/sessions/{session.id}/fork", json=body)
        finally:
            for active in reversed(patches):
                active.stop()

        assert response.status_code == 404, response.text
        assert response.content == b'{"detail":"Session not found"}'
        # The 404's cause: on rejoin the reservation met the archived parent as
        # OWNER_INACTIVE. The control is refused by the ownership check before
        # any reservation, so it records no fence loss.
        fence_losses = [entry["reason"] for entry in logs if entry["event"] == "http_session_operation_fence_lost"]
        assert fence_losses == ([] if site == "control_archived_before_request" else ["owner_inactive"])
        with service._engine.connect() as conn:
            parent = conn.execute(select(sessions_table).where(sessions_table.c.id == str(session.id))).one()
            visible = conn.execute(
                select(func.count()).select_from(sessions_table).where(sessions_table.c.archived_at.is_(None))
            ).scalar_one()
            completed = conn.execute(
                select(func.count())
                .select_from(session_operation_receipts_table)
                .where(
                    session_operation_receipts_table.c.operation_id == operation_id,
                    session_operation_receipts_table.c.status == "completed",
                )
            ).scalar_one()
        assert parent.archived_at is not None
        assert visible == 0
        assert completed == 0


class TestForkRebasesSessionOwnedSinkOptions:
    """Same-user fork moves a sink target from the parent's session folders to the child's."""

    _PARENT = uuid.UUID("11111111-1111-4111-8111-111111111111")
    _CHILD = uuid.UUID("22222222-2222-4222-8222-222222222222")

    def _rewrite(self, options: dict[str, Any], data_dir: Path) -> tuple[dict[str, Any], bool]:
        from elspeth.web.sessions.routes.sessions import _rewrite_session_owned_sink_options

        return _rewrite_session_owned_sink_options(
            options,
            data_dir=data_dir,
            parent_session_id=self._PARENT,
            child_session_id=self._CHILD,
            field_path="outputs[0].options",
        )

    def test_rebases_outputs_blobs_and_relative_forms_to_the_child(self, tmp_path: Path) -> None:
        base = tmp_path.resolve()
        options = {
            "path": str(base / "outputs" / str(self._PARENT) / "nested" / "report.csv"),
            "file": f"blobs/{self._PARENT}/out.jsonl",
            "persist_directory": None,
            "schema": {"mode": "observed"},
        }

        rebuilt, rewritten = self._rewrite(options, tmp_path)

        assert rewritten is True
        assert rebuilt == {
            "path": str(base / "outputs" / str(self._CHILD) / "nested" / "report.csv"),
            "file": str(base / "blobs" / str(self._CHILD) / "out.jsonl"),
            "persist_directory": None,
            "schema": {"mode": "observed"},
        }

    def test_leaves_paths_outside_the_parent_folders_unchanged(self, tmp_path: Path) -> None:
        options = {"path": "outputs/report.csv", "file": "/srv/elsewhere/out.csv"}

        rebuilt, rewritten = self._rewrite(options, tmp_path)

        assert rewritten is False
        assert rebuilt == options
