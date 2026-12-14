"""Mounted routes presenting grouped failures after their own recorders."""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from starlette.exceptions import HTTPException as StarletteHTTPException

from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.llm_response_parsing import build_llm_call_record
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material
from elspeth.web.execution import routes as execution_routes
from elspeth.web.execution.schemas import RunDiagnosticsResponse, RunDiagnosticSummary, RunStatusResponse
from elspeth.web.interpretation_state import UnregisteredStoredDecisionReviewError
from elspeth.web.middleware.rate_limit import ComposerRateLimiter
from elspeth.web.sessions.models import runs_table
from elspeth.web.sessions.protocol import CompositionStateData, SessionReceiptInProgressError
from tests.helpers.earlier_release_reviews import EARLIER_RELEASE_PUBLIC_DETAIL
from tests.unit.web.execution.test_routes import _execution_service
from tests.unit.web.sessions import test_route_group_reduction_http as group_http
from tests.unit.web.sessions import test_route_lease_wrapper as lease_http
from tests.unit.web.sessions.test_routes import _save_test_composition_state

operation_store = group_http.operation_store
group_route_app = group_http.group_route_app
expired_releases = lease_http.expired_releases


def _assert_fault_response(response):
    assert response.status_code == 500, response.text
    assert response.text == "Internal Server Error"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["refusal", "fault"])
async def test_diagnostics_persists_original_before_final_raise(operation_store, group_route_app, expired_releases, failure):
    engine, _, _, service, sid = operation_store
    state = await _save_test_composition_state(service, sid, CompositionStateData(is_valid=True), provenance="session_seed")
    run_id = uuid4()
    started_at = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            runs_table.insert().values(id=str(run_id), session_id=str(sid), state_id=str(state.id), status="pending", started_at=started_at)
        )
    diagnostics = RunDiagnosticsResponse(
        run_id=str(run_id),
        landscape_run_id=str(run_id),
        run_status="pending",
        summary=RunDiagnosticSummary(
            token_count=0,
            preview_limit=50,
            preview_truncated=False,
            discard_count=0,
            state_counts={},
            operation_counts={},
            latest_activity_at=None,
        ),
        tokens=[],
        operations=[],
        artifacts=[],
        discards=[],
    )
    execution_service = _execution_service()
    execution_service.get_status.return_value = RunStatusResponse(
        run_id=str(run_id),
        status="pending",
        started_at=started_at,
        finished_at=None,
        error=None,
        landscape_run_id=None,
    )
    group_route_app.state.execution_service = execution_service
    group_route_app.state.rate_limiter = ComposerRateLimiter(limit=100)
    persist = service.add_run_diagnostics_audit_messages_atomic
    original_at_persist = []
    persisted = []
    body_errors = []

    class FailingComposer:
        async def explain_run_diagnostics(self, snapshot, *, recorder, session_operation_context, provider_custody):
            assert provider_custody.context is session_operation_context
            assert provider_custody.service is service
            try:
                if failure == "refusal":
                    require_no_credential_material("ghp_" + "a" * 36, surface="composer_provider_response")
                    pytest.fail("The planted value must be refused")
                raise KeyError("diagnostics projection failed")
            except (CredentialMaterialRefused, KeyError) as error:
                body_errors.append(error)
                recorder.record_llm_call(
                    build_llm_call_record(
                        model_requested="test/diagnostics",
                        messages=[{"role": "user", "content": "Summarize the run"}],
                        tools=None,
                        status=ComposerLLMCallStatus.MALFORMED_RESPONSE if failure == "refusal" else ComposerLLMCallStatus.API_ERROR,
                        started_at=started_at,
                        started_ns=time.monotonic_ns(),
                        temperature=None,
                        seed=None,
                        error_class=type(error).__name__,
                        error_message="Diagnostics call failed",
                        failure=error,
                    )
                )
                group_http._expire_fence(engine, session_operation_context)
                raise

    async def observe_persist(authority, drafts):
        original_at_persist.append(sys.exception())
        assert authority.run_id == run_id
        assert len(drafts) == 1
        persisted.extend(await persist(authority, drafts))

    group_route_app.state.composer_service = FailingComposer()
    with (
        patch.object(execution_routes, "load_run_diagnostics_for_settings", return_value=diagnostics),
        patch.object(service, "add_run_diagnostics_audit_messages_atomic", new=observe_persist),
    ):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/runs/{run_id}/diagnostics/evaluate")

    assert len(expired_releases) == 1
    (original,) = original_at_persist
    assert isinstance(original, ExceptionGroup)
    body, close = group_http.originals(original)
    assert body_errors == [body]
    assert isinstance(close, SessionOperationFenceLost)
    assert close.reason is FenceLossReason.LEASE_EXPIRED
    (audit_row,) = persisted
    assert audit_row.tool_calls[0]["run_id"] == str(run_id)
    if failure == "refusal":
        assert response.status_code == 422, response.text
        assert "credential_material_rejected" in response.text
    else:
        _assert_fault_response(response)


async def _fork_request(service, sid):
    async with await lease_http._acquire(service, sid) as setup:
        message = await service.add_message(
            sid,
            "user",
            "Original request",
            writer_principal="route_user_message",
            session_operation_context=setup.context,
        )
    return {
        "operation_id": str(uuid4()),
        "from_message_id": str(message.id),
        "new_message_content": "Changed request",
    }


@pytest.mark.asyncio
async def test_fork_reservation_reduces_without_rejoining(operation_store, group_route_app, expired_releases):
    engine, _, _, service, sid = operation_store
    body = await _fork_request(service, sid)
    reserve = service.reserve_operation_receipt
    attempts = []

    async def expire_first_reservation(*args, session_operation_context, **kwargs):
        attempts.append(session_operation_context)
        if len(attempts) == 1:
            group_http._expire_fence(engine, session_operation_context)
        return await reserve(*args, session_operation_context=session_operation_context, **kwargs)

    with patch.object(service, "reserve_operation_receipt", new=expire_first_reservation):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/fork", json=body)

    assert len(attempts) == 1, "A grouped reservation loss must leave the route without rejoining"
    assert expired_releases == attempts
    group_http._assert_fence_response(response)


@pytest.mark.asyncio
async def test_fork_cleanup_presents_integrity_leaf(operation_store, group_route_app, expired_releases):
    engine, _, _, service, sid = operation_store
    body = await _fork_request(service, sid)
    adopt = SessionOperationLease.adopt_fork_child
    children = []
    integrity = AuditIntegrityError("owned fork child failed")
    delivered = []
    handle_integrity = group_route_app.exception_handlers[AuditIntegrityError]

    async def fail_owned_work():
        raise integrity

    async def adopt_and_register(*args, **kwargs):
        child = await adopt(*args, **kwargs)
        children.append(child)
        child.create_task(fail_owned_work())
        return child

    async def interrupt_copy(*args, **kwargs):
        (child,) = children
        group_http._expire_fence(engine, child.context)
        # Bypass ordinary fork failure settlement so reverse-close owns
        # both observations from this still-open child lease.
        raise asyncio.CancelledError("copy interrupted")

    async def observe_integrity(request, error):
        delivered.append(error)
        return await handle_integrity(request, error)

    group_route_app.state.blob_service = SimpleNamespace(copy_blobs_for_fork=interrupt_copy)
    group_route_app.add_exception_handler(AuditIntegrityError, observe_integrity)
    with patch.object(SessionOperationLease, "adopt_fork_child", new=adopt_and_register):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/fork", json=body)

    (child,) = children
    assert child.closed
    assert expired_releases == [child.context]
    assert delivered == [integrity]
    assert integrity.__cause__ is None
    group_http._assert_integrity_response(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["receipt", "fence", "fault"])
async def test_delete_reduces_archive_escape(operation_store, group_route_app, expired_releases, failure):
    engine, repository, _, service, sid = operation_store
    execution_service = _execution_service()
    execution_service.get_session_lock.return_value = asyncio.Lock()
    group_route_app.state.execution_service = execution_service
    if failure == "receipt":
        async with await lease_http._acquire(service, sid) as setup:
            await service.reserve_operation_receipt(
                session_id=sid,
                operation_id=str(uuid4()),
                kind="state_revert",
                request_hash="a" * 64,
                actor="composer_route",
                lease_seconds=30,
                session_operation_context=setup.context,
            )

    mutate = repository.mutate
    archive = service.archive_session
    archived_errors = []
    rendered = []
    fault = KeyError("archive decision failed")
    handle_http = group_route_app.exception_handlers[StarletteHTTPException]

    def archive_decision(context, operation):
        assert context.operation_kind is SessionOperationKind.ARCHIVE
        if failure != "receipt":
            group_http._expire_fence(engine, context)
            if failure == "fault":
                raise fault
        try:
            return mutate(context, operation)
        except SessionReceiptInProgressError:
            group_http._expire_fence(engine, context)
            raise

    async def observe_archive(*args, **kwargs):
        try:
            await archive(*args, **kwargs)
        except ExceptionGroup as original:
            archived_errors.append(original)
            raise

    async def observe_http(request, error):
        rendered.append(error)
        return await handle_http(request, error)

    group_route_app.add_exception_handler(StarletteHTTPException, observe_http)
    with patch.object(repository, "mutate", new=archive_decision), patch.object(service, "archive_session", new=observe_archive):
        async with group_http._client(group_route_app) as client:
            response = await client.delete(f"/api/sessions/{sid}")

    assert len(expired_releases) == 1
    (original,) = archived_errors
    first, close = group_http.originals(original)
    assert isinstance(close, SessionOperationFenceLost)
    assert close.reason is FenceLossReason.LEASE_EXPIRED
    if failure == "receipt":
        assert isinstance(first, SessionReceiptInProgressError)
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": "Cannot archive a session while a session operation is in progress."}
        (http_error,) = rendered
        assert http_error.__cause__ is first
    elif failure == "fence":
        assert isinstance(first, SessionOperationFenceLost)
        group_http._assert_fence_response(response)
    else:
        assert first is fault
        _assert_fault_response(response)
    assert (await service.get_session(sid)).archived_at is None


async def _revert_request(service, sid):
    target = await _save_test_composition_state(service, sid, group_http._restorable_state("csv", "before"), provenance="session_seed")
    await _save_test_composition_state(service, sid, group_http._restorable_state("json", "after"), provenance="session_seed")
    return {"operation_id": str(uuid4()), "state_id": str(target.id)}


def _assert_revert_failure(response, failure):
    if failure == "fence" or failure == "terminal-receipt":
        group_http._assert_fence_response(response)
    elif failure == "integrity":
        group_http._assert_integrity_response(response)
    else:
        _assert_fault_response(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["fence", "integrity", "fault"])
async def test_revert_reservation_reduces_final_escape(operation_store, group_route_app, expired_releases, failure):
    engine, _, _, service, sid = operation_store
    body = await _revert_request(service, sid)
    reserve = service.reserve_operation_receipt
    attempted = []

    async def expired_reservation(*args, session_operation_context, **kwargs):
        attempted.append(session_operation_context)
        group_http._expire_fence(engine, session_operation_context)
        if failure == "integrity":
            raise AuditIntegrityError("receipt reservation audit failed")
        if failure == "fault":
            raise KeyError("receipt reservation failed")
        return await reserve(*args, session_operation_context=session_operation_context, **kwargs)

    with patch.object(service, "reserve_operation_receipt", new=expired_reservation):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/state/revert", json=body)

    assert len(attempted) == 1
    assert expired_releases == attempted
    _assert_revert_failure(response, failure)


@pytest.mark.asyncio
async def test_revert_reservation_hands_a_stored_review_refusal_to_the_client(operation_store, group_route_app):
    _engine, _, _, service, sid = operation_store
    body = await _revert_request(service, sid)
    attempted = []

    async def refuse_in_reservation(*args, session_operation_context, **kwargs):
        attempted.append(session_operation_context)
        raise UnregisteredStoredDecisionReviewError(component_id="node", user_term="retired term")

    with patch.object(service, "reserve_operation_receipt", new=refuse_in_reservation):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/state/revert", json=body)

    assert len(attempted) == 1
    assert response.status_code == 409, response.text
    body = response.json()
    assert type(body["detail"].pop("request_id")) is str
    assert body == {"detail": EARLIER_RELEASE_PUBLIC_DETAIL}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["fence", "integrity", "fault", "terminal-receipt"])
async def test_revert_guard_reduces_final_escape(operation_store, group_route_app, expired_releases, failure):
    engine, repository, _, service, sid = operation_store
    body = await _revert_request(service, sid)
    fail_receipt = service.fail_operation_receipt
    attempted = []

    async def fail_in_guard(*args, session_operation_context, **kwargs):
        attempted.append(session_operation_context)
        group_http._expire_fence(engine, session_operation_context)
        if failure == "fence":
            # A completed receipt masks the lease check in the actual fail
            # operation. Supply the real authority failure at this seam so
            # the unchanged guard joins it with its independent close loss.
            repository.compare_and_swap(session_operation_context)
            pytest.fail("The expired lease unexpectedly passed its authority check")
        if failure == "integrity":
            raise AuditIntegrityError("receipt read failed integrity")
        if failure == "fault":
            raise KeyError("receipt cleanup failed")
        return await fail_receipt(*args, session_operation_context=session_operation_context, **kwargs)

    with patch.object(service, "fail_operation_receipt", new=fail_in_guard):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/state/revert", json=body)

    assert len(attempted) == 1
    assert expired_releases == attempted
    _assert_revert_failure(response, failure)
    head = await service.get_current_state(sid)
    assert head is not None and str(head.derived_from_state_id) == body["state_id"]
