"""Route-facing exception selection after real SQLite session lease exits.

The wrapper tests import ``route_session_operation`` in their own bodies so that the route tests in this
module, and the modules that reuse its helpers, also collect on a tree that predates the wrapper.
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.web.composer.tools._common import _options_with_default_llm_reviews
from elspeth.web.coordination.contracts import CloseReleaseOutcome, FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.library_authority import LibraryCompartmentNotConfigured, RepositoryLibraryAuthority
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.sessions.protocol import InterpretationEventAlreadyResolvedError
from tests.unit.web.sessions import test_route_group_reduction_http as group_http
from tests.unit.web.sessions.test_interpretation_events_routes import _llm_node
from tests.unit.web.sessions.test_routes import _save_test_composition_state

operation_store = group_http.operation_store
group_route_app = group_http.group_route_app


async def _acquire(service, session_id):
    return await SessionOperationLease.acquire(
        service.session_operation_authority,
        session_id=session_id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=service.session_operation_owner_instance_id,
        lease_seconds=service.session_operation_lease_seconds,
    )


@pytest.fixture
def expired_releases(operation_store):
    _, repository, _, _, _ = operation_store
    release = repository.release_at_close
    expired: list[SessionOperationContext] = []

    def observe(context):
        outcome = release(context)
        if outcome is CloseReleaseOutcome.RELEASED_AFTER_EXPIRY:
            expired.append(context)
        return outcome

    with patch.object(repository, "release_at_close", new=observe):
        yield expired


@pytest.mark.asyncio
async def test_wrapper_reduces_body_and_close_fences(operation_store, expired_releases):
    from elspeth.web.sessions.http_group_reduction import route_session_operation

    engine, _, _, service, sid = operation_store
    lease = await _acquire(service, sid)
    body_losses = []
    update_title = service.update_session_title

    with pytest.raises(SessionOperationFenceLost) as caught:
        async with route_session_operation(lease, method="PATCH", route=None) as entered:
            assert entered is lease
            group_http._expire_fence(engine, entered.context)
            try:
                await update_title(sid, "Expired title change", session_operation_context=entered.context)
            except SessionOperationFenceLost as error:
                body_losses.append(error)
                raise

    assert expired_releases == [lease.context]
    assert body_losses == [caught.value]
    assert caught.value.reason is FenceLossReason.LEASE_EXPIRED


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_on_close", [False, True], ids=["clean-close", "grouped-close"])
async def test_wrapper_preserves_winner_context_and_cause(operation_store, expired_releases, lose_on_close):
    from elspeth.web.sessions.http_group_reduction import route_session_operation

    engine, _, _, service, sid = operation_store
    lease = await _acquire(service, sid)
    winner = HTTPException(status_code=409, detail="refused")
    own_context = OSError("original context")
    own_cause = ValueError("original cause")

    with pytest.raises(HTTPException) as caught:
        try:
            raise RuntimeError("outer handler")
        except RuntimeError:
            async with route_session_operation(lease, method="POST", route=None):
                if lose_on_close:
                    group_http._expire_fence(engine, lease.context)
                try:
                    raise own_context
                except OSError:
                    try:
                        raise winner from own_cause
                    except HTTPException:
                        if lose_on_close:
                            raise
                        raise ExceptionGroup("body failure", [winner, SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)]) from None

    assert expired_releases == ([lease.context] if lose_on_close else [])
    assert lease.closed
    assert caught.value is winner
    assert winner.__context__ is own_context
    assert winner.__cause__ is own_cause
    assert winner.__suppress_context__ is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(ValueError("ordinary body error"), id="non-group"),
        pytest.param(asyncio.CancelledError("original cancellation"), id="cancellation"),
        pytest.param(ExceptionGroup("unclassified", [KeyError("body fault")]), id="unchanged-group"),
    ],
)
async def test_wrapper_passes_through_by_identity(operation_store, failure):
    from elspeth.web.sessions.http_group_reduction import route_session_operation

    _, _, _, service, sid = operation_store
    lease = await _acquire(service, sid)

    with pytest.raises(type(failure)) as caught:
        async with route_session_operation(lease, method="POST", route=None):
            raise failure

    assert lease.closed
    assert caught.value is failure


@pytest.mark.asyncio
async def test_wrapper_passes_through_unchanged_close_group_by_identity(operation_store):
    from elspeth.web.sessions.http_group_reduction import route_session_operation

    _, repository, _, service, sid = operation_store
    lease = await _acquire(service, sid)
    close_group = ExceptionGroup("unclassified close failures", [OSError("close fault"), ValueError("release witness")])
    release = repository.release_at_close

    def fail_after_release(context):
        assert release(context) is CloseReleaseOutcome.RELEASED_LIVE
        raise close_group

    with patch.object(repository, "release_at_close", new=fail_after_release), pytest.raises(ExceptionGroup) as caught:
        async with route_session_operation(lease, method="PATCH", route=None):
            pass

    assert lease.closed
    assert caught.value is close_group


@pytest.mark.asyncio
async def test_wrapper_preserves_body_cancellation_after_successful_owned_close(operation_store):
    from elspeth.web.sessions.http_group_reduction import route_session_operation

    _, _, _, service, sid = operation_store
    lease = await _acquire(service, sid)
    join_finish = SessionOperationLease._join_finish_task
    body_cancellation = asyncio.CancelledError("body")
    waiter_cancellation = asyncio.CancelledError("waiter")

    async def interrupted_waiter(current, task):
        await join_finish(current, task)
        raise waiter_cancellation

    with patch.object(SessionOperationLease, "_join_finish_task", new=interrupted_waiter), pytest.raises(asyncio.CancelledError) as caught:
        async with route_session_operation(lease, method="PATCH", route=None):
            raise body_cancellation

    assert lease.closed
    assert caught.value is body_cancellation


@pytest.mark.asyncio
async def test_resolve_translates_refusal_after_close_loses_lease(operation_store, group_route_app, expired_releases):
    engine, _, _, service, sid = operation_store
    async with await _acquire(service, sid) as setup:
        event = await service.record_session_interpretation_opt_out(
            session_id=sid,
            actor="user:alice",
            session_operation_context=setup.context,
        )
    resolve = service.resolve_interpretation_event
    refused = []

    async def expire_after_refusal(*args, session_operation_context, **kwargs):
        try:
            return await resolve(*args, session_operation_context=session_operation_context, **kwargs)
        except InterpretationEventAlreadyResolvedError:
            refused.append(session_operation_context)
            group_http._expire_fence(engine, session_operation_context)
            raise

    with patch.object(service, "resolve_interpretation_event", new=expire_after_refusal):
        async with group_http._client(group_route_app) as client:
            response = await client.post(
                f"/api/sessions/{sid}/interpretations/{event.id}/resolve",
                json={"choice": "accepted_as_drafted"},
            )

    assert len(refused) == 1
    assert expired_releases == refused
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "interpretation_already_resolved"


@pytest.mark.asyncio
async def test_opt_out_reduces_write_and_close_fence_losses(operation_store, group_route_app, expired_releases):
    engine, _, _, service, sid = operation_store
    opt_out = service.record_session_interpretation_opt_out
    refused = []

    async def expire_before_write(*args, session_operation_context, **kwargs):
        group_http._expire_fence(engine, session_operation_context)
        try:
            return await opt_out(*args, session_operation_context=session_operation_context, **kwargs)
        except SessionOperationFenceLost:
            refused.append(session_operation_context)
            raise

    with patch.object(service, "record_session_interpretation_opt_out", new=expire_before_write):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/interpretations/opt_out")

    assert len(refused) == 1
    assert expired_releases == refused
    group_http._assert_fence_response(response)


@pytest.mark.asyncio
async def test_library_publish_keeps_refusal_after_close_loses_lease(operation_store, group_route_app, expired_releases, tmp_path):
    engine, repository, _, service, sid = operation_store
    await _save_test_composition_state(service, sid, group_http._restorable_state(), provenance="session_seed")
    group_route_app.state.settings = group_route_app.state.settings.model_copy(
        update={"workflow_governance": "on", "compartment_id": None},
    )
    authority = RepositoryLibraryAuthority(engine, payload_store=FilesystemPayloadStore(tmp_path / "library"))
    group_route_app.state.library_authority = authority
    acquire = repository.acquire
    publish = authority.publish
    acquired = []

    def capture_acquire(**kwargs):
        context = acquire(**kwargs)
        acquired.append(context)
        return context

    def expire_after_refusal(self, **kwargs):
        assert self is authority
        try:
            return publish(**kwargs)
        except LibraryCompartmentNotConfigured:
            (context,) = acquired
            group_http._expire_fence(engine, context)
            raise

    with (
        patch.object(repository, "acquire", new=capture_acquire),
        # The authority class uses __slots__, so publish is replaced on the class (autospec passes self and
        # enforces the signature) and restored when the block exits.
        patch.object(RepositoryLibraryAuthority, "publish", autospec=True, side_effect=expire_after_refusal) as patched_publish,
    ):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/library/publish", json={"title": "Public draft"})

    assert len(acquired) == 1
    assert expired_releases == acquired
    assert patched_publish.call_count == 1
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error_type"] == "compartment_not_configured"


@pytest.mark.asyncio
async def test_revert_repair_reduces_write_and_close_fence_losses(operation_store, group_route_app, expired_releases):
    engine, _, _, service, sid = operation_store
    node = _llm_node()
    node["options"]["prompt_template"] = "Score this: {{ row.value }}"
    node["options"] = dict(_options_with_default_llm_reviews(node_id=node["id"], plugin=node["plugin"], options=node["options"]))
    target = await _save_test_composition_state(
        service, sid, group_http._restorable_state("csv", "before", nodes=[node], is_valid=False), provenance="session_seed"
    )
    await _save_test_composition_state(service, sid, group_http._restorable_state("json", "after"), provenance="session_seed")
    write = service.create_pending_interpretation_event
    refused = []

    async def expire_before_repair(*args, session_operation_context, **kwargs):
        group_http._expire_fence(engine, session_operation_context)
        try:
            return await write(*args, session_operation_context=session_operation_context, **kwargs)
        except SessionOperationFenceLost:
            refused.append(session_operation_context)
            raise

    with patch.object(service, "create_pending_interpretation_event", new=expire_before_repair):
        async with group_http._client(group_route_app) as client:
            response = await client.post(
                f"/api/sessions/{sid}/state/revert",
                json={"operation_id": str(uuid4()), "state_id": str(target.id)},
            )

    assert len(refused) == 1
    assert expired_releases == refused
    group_http._assert_fence_response(response)
    head = await service.get_current_state(sid)
    assert head is not None and head.derived_from_state_id == target.id
