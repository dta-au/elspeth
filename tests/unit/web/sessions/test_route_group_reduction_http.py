"""Mounted HTTP routes with real SQLite session-operation lifecycle failures."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import update

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.web.composer.interpretation_surfacing import InterpretationSurfacing
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.coordination.contracts import CloseReleaseOutcome, FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.sessions.models import session_operation_fences_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures import composer_operation_store
from tests.helpers.proposal_admission import current_staged_admission
from tests.integration.web.composer.test_pipeline_proposal_lifecycle import _plan, _runnable_pipeline
from tests.unit.web.sessions.test_pipeline_rejection_callers import mounted_app, originals

operation_store = composer_operation_store.operation_store

_TITLE = "Renamed session"
_RENEWAL_WAIT_SECONDS = 15


def _restorable_state(
    plugin: str = "csv", name: str = "before", *, nodes: list[dict[str, object]] | None = None, is_valid: bool = True
) -> CompositionStateData:
    """Return state data the routes can restore, shaped as the route revert tests save it."""
    return CompositionStateData(
        sources={"source": {"plugin": plugin, "on_success": "rows", "options": {}, "on_validation_failure": "discard"}},
        nodes=nodes,
        metadata_={"name": name, "description": ""},
        is_valid=is_valid,
    )


@pytest.fixture
def group_route_app(operation_store, tmp_path):
    _, _, _, service, _ = operation_store
    app = mounted_app(operation_store, tmp_path)
    app.state.interpretation_surfacing = InterpretationSurfacing(
        sessions_service=service,
        per_term_cap=5,
        per_session_day_cap=20,
        model_identifier="planner-model",
        provider="test",
        composer_skill_hash=stable_hash("skill"),
    )
    return app


@pytest_asyncio.fixture
async def accept_request(operation_store, tmp_path):
    _, repository, _, service, sid = operation_store
    pipeline = _runnable_pipeline(tmp_path, sid)
    source_file = tmp_path / "blobs" / str(sid) / "input.csv"
    source_file.parent.mkdir(parents=True, exist_ok=True)
    source_file.write_text("value\n1\n", encoding="utf-8")
    plan = _plan(pipeline=pipeline)
    plan = replace(plan, admission=await current_staged_admission(service, "set_pipeline", pipeline, session_id=sid))
    context = repository.acquire(
        session_id=sid, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="test-owner", lease_seconds=30
    )
    try:
        proposal = await service.create_pipeline_composition_proposal(
            session_id=sid,
            plan=plan,
            summary="Build a CSV pipeline",
            rationale="Requested by the operator",
            affects=("graph",),
            arguments_redacted_json=redact_tool_call_arguments("set_pipeline", pipeline, telemetry=NoopRedactionTelemetry()),
            actor="composer-web:user:alice",
            composer_model_identifier=plan.model_identifier,
            composer_model_version=plan.model_version,
            composer_provider=plan.provider,
            session_operation_context=context,
        )
    finally:
        repository.release(context)
    return f"/api/sessions/{sid}/proposals/{proposal.id}/accept", {"draft_hash": plan.proposal.draft_hash}


def _expire_fence(engine, context: SessionOperationContext) -> None:
    fence = context.fence
    table = session_operation_fences_table
    with engine.begin() as conn:
        expired = conn.execute(
            update(table)
            .where(
                table.c.session_id == fence.session_id,
                table.c.operation_id == fence.operation_id,
                table.c.lease_token == fence.lease_token,
                table.c.operation_epoch == fence.operation_epoch,
                table.c.operation_kind == context.operation_kind.value,
                table.c.released_at.is_(None),
            )
            .values(lease_expires_at=database_now(conn) - timedelta(seconds=1))
        )
        assert expired.rowcount == 1


def _client(app, *, raise_app_exceptions: bool = False) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions), base_url="http://test")


def _assert_fence_response(response: httpx.Response) -> None:
    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "Session not found"}


def _assert_integrity_response(response: httpx.Response) -> None:
    assert response.status_code == 500, response.text
    assert response.headers.get("content-type", "").startswith("application/json"), response.text
    assert response.json()["error_type"] == "audit_integrity_error"


@pytest.fixture
def take_over_fence(operation_store):
    engine, repository, _, _, _ = operation_store
    replacements: list[SessionOperationContext] = []

    def take_over(context: SessionOperationContext) -> None:
        _expire_fence(engine, context)
        replacement = repository.acquire(
            session_id=UUID(context.fence.session_id),
            operation_kind=context.operation_kind,
            owner_instance_id="second-test-owner",
            lease_seconds=30,
        )
        replacements.append(replacement)
        assert replacement.fence.operation_epoch == context.fence.operation_epoch + 1

    yield take_over, replacements

    for replacement in replacements:
        repository.release_at_close(replacement)


@pytest.fixture
def lapse_on_title_write(operation_store):
    engine, _, _, service, _ = operation_store
    update_title = service.update_session_title
    losses: list[FenceLossReason] = []

    async def lapse(*args, session_operation_context: SessionOperationContext, **kwargs):
        _expire_fence(engine, session_operation_context)
        try:
            return await update_title(*args, session_operation_context=session_operation_context, **kwargs)
        except SessionOperationFenceLost as error:
            losses.append(error.reason)
            raise

    with patch.object(service, "update_session_title", new=lapse):
        yield losses


@pytest.fixture
def invalid_close_outcome(operation_store):
    _, repository, _, _, _ = operation_store
    release_at_close = repository.release_at_close
    releases: list[CloseReleaseOutcome] = []

    def release_without_outcome(context: SessionOperationContext) -> None:
        releases.append(release_at_close(context))

    with patch.object(repository, "release_at_close", new=release_without_outcome):
        yield releases


@pytest.mark.asyncio
async def test_r1_accept_groups_expired_write_and_renewal(operation_store, group_route_app, accept_request):
    """The dispatch audit write at service.py:10480 and close at proposals.py:397 give 500 on base."""
    engine, repository, _, service, _ = operation_store
    real_renew = repository.renew
    persist_dispatch = service.add_messages_atomic
    loop = asyncio.get_running_loop()
    renewal_failed = asyncio.Event()
    renewals: list[tuple[SessionOperationContext, SessionOperationFenceLost]] = []
    body_losses: list[SessionOperationFenceLost] = []

    def observe_renewal(context: SessionOperationContext, *, lease_seconds: int) -> SessionOperationContext:
        try:
            return real_renew(context, lease_seconds=lease_seconds)
        except SessionOperationFenceLost as error:
            renewals.append((context, error))
            loop.call_soon_threadsafe(renewal_failed.set)
            raise

    async def expire_before_dispatch(*args, session_operation_context: SessionOperationContext, **kwargs):
        _expire_fence(engine, session_operation_context)
        await asyncio.wait_for(renewal_failed.wait(), timeout=_RENEWAL_WAIT_SECONDS)
        try:
            return await persist_dispatch(*args, session_operation_context=session_operation_context, **kwargs)
        except SessionOperationFenceLost as error:
            body_losses.append(error)
            assert renewals[0][0] == session_operation_context
            raise

    url, body = accept_request
    with (
        patch.object(service, "_session_operation_lease_seconds", new=3),
        patch.object(repository, "renew", new=observe_renewal),
        patch.object(service, "add_messages_atomic", new=expire_before_dispatch),
    ):
        async with _client(group_route_app) as client:
            response = await client.post(url, json=body)

    assert renewal_failed.is_set(), f"No real renewal loss reached the write hook: {response.text}"
    ((_, renewal_loss),) = renewals
    (body_loss,) = body_losses
    assert body_loss is not renewal_loss
    assert body_loss.reason is renewal_loss.reason is FenceLossReason.LEASE_EXPIRED
    _assert_fence_response(response)


@pytest.mark.asyncio
async def test_r2_accept_after_sqlite_takeover(operation_store, group_route_app, accept_request, take_over_fence):
    """The dispatch audit write at service.py:10480 and close at proposals.py:397 give 500 on base."""
    _, _, _, service, sid = operation_store
    take_over, replacements = take_over_fence
    persist_dispatch = service.add_messages_atomic

    async def take_over_before_dispatch(*args, session_operation_context: SessionOperationContext, **kwargs):
        take_over(session_operation_context)
        return await persist_dispatch(*args, session_operation_context=session_operation_context, **kwargs)

    url, body = accept_request
    with patch.object(service, "add_messages_atomic", new=take_over_before_dispatch):
        async with _client(group_route_app) as client:
            response = await client.post(url, json=body)

    assert [replacement.fence.session_id for replacement in replacements] == [str(sid)]
    _assert_fence_response(response)


@pytest.mark.asyncio
async def test_r2_patch_after_sqlite_takeover(operation_store, group_route_app, take_over_fence):
    """The title write and lease exit at routes/sessions.py:877 give 500 on base."""
    _, _, _, service, sid = operation_store
    take_over, replacements = take_over_fence
    update_title = service.update_session_title

    async def take_over_before_title(*args, session_operation_context: SessionOperationContext, **kwargs):
        take_over(session_operation_context)
        return await update_title(*args, session_operation_context=session_operation_context, **kwargs)

    with patch.object(service, "update_session_title", new=take_over_before_title):
        async with _client(group_route_app) as client:
            response = await client.patch(f"/api/sessions/{sid}", json={"title": _TITLE})

    assert [replacement.fence.session_id for replacement in replacements] == [str(sid)]
    _assert_fence_response(response)


@pytest.mark.asyncio
async def test_r3_patch_after_lease_expiry(operation_store, group_route_app, lapse_on_title_write):
    """The fenced title write at service.py:2634 and exit at routes/sessions.py:877 give 500 on base."""
    _, _, _, _, sid = operation_store
    async with _client(group_route_app) as client:
        response = await client.patch(f"/api/sessions/{sid}", json={"title": _TITLE})

    assert lapse_on_title_write == [FenceLossReason.LEASE_EXPIRED]
    _assert_fence_response(response)


@pytest.mark.asyncio
async def test_r4_accept_without_draft_hash_and_with_expired_lease(operation_store, group_route_app, accept_request):
    """The missing-hash refusal and lease close grouped at proposals.py:375 give 500 on base."""
    engine, repository, _, service, _ = operation_store
    acquire = repository.acquire
    release_at_close = repository.release_at_close
    read_proposal = service.get_authoritative_composition_proposal
    acquired: list[SessionOperationContext] = []
    releases: list[CloseReleaseOutcome] = []

    def observe_acquisition(**kwargs):
        context = acquire(**kwargs)
        acquired.append(context)
        return context

    async def expire_before_read(**kwargs):
        (context,) = acquired
        _expire_fence(engine, context)
        return await read_proposal(**kwargs)

    def observe_close(context: SessionOperationContext) -> CloseReleaseOutcome:
        result = release_at_close(context)
        releases.append(result)
        return result

    url, _ = accept_request
    with (
        patch.object(repository, "acquire", new=observe_acquisition),
        patch.object(repository, "release_at_close", new=observe_close),
        patch.object(service, "get_authoritative_composition_proposal", new=expire_before_read),
    ):
        async with _client(group_route_app) as client:
            response = await client.post(url, json={})

    assert releases == [CloseReleaseOutcome.RELEASED_AFTER_EXPIRY]
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": "Canonical pipeline proposal acceptance requires draft_hash."}


@pytest.mark.asyncio
async def test_t1_accept_prefers_close_integrity_failure(group_route_app, accept_request, invalid_close_outcome):
    """The missing-hash refusal at proposals.py:369 and lifecycle.py:1300 give a generic 500 on base."""
    url, _ = accept_request
    async with _client(group_route_app) as client:
        response = await client.post(url, json={})

    assert invalid_close_outcome == [CloseReleaseOutcome.RELEASED_LIVE]
    _assert_integrity_response(response)


@pytest.mark.asyncio
async def test_t1b_patch_prefers_close_integrity_failure(operation_store, group_route_app, lapse_on_title_write, invalid_close_outcome):
    """The title fence loss at service.py:1326 and lifecycle.py:1300 give a generic 500 on base."""
    _, _, _, _, sid = operation_store
    async with _client(group_route_app) as client:
        response = await client.patch(f"/api/sessions/{sid}", json={"title": _TITLE})

    assert lapse_on_title_write == [FenceLossReason.LEASE_EXPIRED]
    assert invalid_close_outcome == [CloseReleaseOutcome.RELEASED_AFTER_EXPIRY]
    _assert_integrity_response(response)


@pytest.mark.asyncio
async def test_n1_patch_commits_before_close_loses_lease(operation_store, group_route_app):
    """The successful write at service.py:2641 and bare close loss at lifecycle.py:1842 give 404 on base."""
    engine, _, _, service, sid = operation_store
    update_title = service.update_session_title

    async def expire_after_title(*args, session_operation_context: SessionOperationContext, **kwargs):
        updated = await update_title(*args, session_operation_context=session_operation_context, **kwargs)
        _expire_fence(engine, session_operation_context)
        return updated

    with patch.object(service, "update_session_title", new=expire_after_title):
        async with _client(group_route_app) as client:
            response = await client.patch(f"/api/sessions/{sid}", json={"title": _TITLE})

    _assert_fence_response(response)
    assert (await service.get_session(sid)).title == _TITLE


@pytest.mark.asyncio
async def test_n2_accept_succeeds(group_route_app, accept_request):
    """Successful canonical settlement and close return 200 at proposals.py:412 on base."""
    url, body = accept_request
    async with _client(group_route_app) as client:
        response = await client.post(url, json=body)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "committed"


@pytest.mark.asyncio
async def test_n2_patch_succeeds(operation_store, group_route_app):
    """A successful fenced title write and close return 200 at routes/sessions.py:891 on base."""
    _, _, _, _, sid = operation_store
    async with _client(group_route_app) as client:
        response = await client.patch(f"/api/sessions/{sid}", json={"title": _TITLE})

    assert response.status_code == 200, response.text
    assert response.json()["title"] == _TITLE


@pytest.mark.asyncio
async def test_n3_patch_preserves_both_runtime_errors(operation_store, group_route_app):
    """Body and renewal RuntimeErrors escape as an ExceptionGroup at lifecycle.py:1856 on base."""
    _, repository, _, service, sid = operation_store
    real_renew = repository.renew
    loop = asyncio.get_running_loop()
    renewal_entered = asyncio.Event()
    body_error = RuntimeError("title update failed")
    renewal_error = RuntimeError("renewal failed after reaching the repository")

    def fail_renewal(context: SessionOperationContext, *, lease_seconds: int) -> SessionOperationContext:
        real_renew(context, lease_seconds=lease_seconds)
        loop.call_soon_threadsafe(renewal_entered.set)
        raise renewal_error

    async def fail_title(*args, **kwargs):
        await asyncio.wait_for(renewal_entered.wait(), timeout=_RENEWAL_WAIT_SECONDS)
        raise body_error

    with (
        patch.object(service, "_session_operation_lease_seconds", new=6),
        patch.object(repository, "renew", new=fail_renewal),
        patch.object(service, "update_session_title", new=fail_title),
    ):
        async with _client(group_route_app, raise_app_exceptions=True) as client:
            with pytest.raises(ExceptionGroup) as caught:
                await client.patch(f"/api/sessions/{sid}", json={"title": _TITLE})

    assert originals(caught.value) == (body_error, renewal_error)


@pytest.mark.asyncio
async def test_n4_patch_preserves_key_error_with_real_fence_loss(operation_store, group_route_app):
    """A body KeyError and fence loss escape as an ExceptionGroup at lifecycle.py:1856 on base."""
    engine, _, _, service, sid = operation_store
    body_error = KeyError("title projection failed")

    async def expire_then_fail(*args, session_operation_context: SessionOperationContext, **kwargs):
        _expire_fence(engine, session_operation_context)
        raise body_error

    with patch.object(service, "update_session_title", new=expire_then_fail):
        async with _client(group_route_app, raise_app_exceptions=True) as client:
            with pytest.raises(ExceptionGroup) as caught:
                await client.patch(f"/api/sessions/{sid}", json={"title": _TITLE})

    body_loss, close_loss = originals(caught.value)
    assert body_loss is body_error
    assert isinstance(close_loss, SessionOperationFenceLost)
    assert close_loss.reason is FenceLossReason.LEASE_EXPIRED
