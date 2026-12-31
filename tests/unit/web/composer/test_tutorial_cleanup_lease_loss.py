"""Exercise tutorial orphan cleanup through the mounted HTTP app."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch
from uuid import UUID

import httpx
import pytest
from sqlalchemy import update

from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.web.coordination.contracts import CloseReleaseOutcome, FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.preferences.service import PreferencesService
from elspeth.web.sessions.models import session_operation_fences_table
from tests.fixtures import composer_operation_store
from tests.unit.web.sessions.test_pipeline_rejection_callers import mounted_app

operation_store = composer_operation_store.operation_store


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


@pytest.mark.asyncio
async def test_x1_cleanup_continues_after_first_rename_loses_lease(operation_store, tmp_path):
    """The exit at tutorial_service.py:835 leaves later orphans untouched and gives 500 on base."""
    engine, repository, _, service, _ = operation_store
    pending_title = "First-run tutorial (in progress)"
    orphan_a = await service.create_session("alice", pending_title, "local")
    orphan_b = await service.create_session("alice", pending_title, "local")
    app = mounted_app(operation_store, tmp_path)
    app.state.preferences_service = PreferencesService(engine)
    update_title = service.update_session_title
    release_at_close = repository.release_at_close
    attempted: list[UUID] = []
    losses: list[FenceLossReason] = []
    releases: dict[UUID, CloseReleaseOutcome] = {}

    async def expire_first_rename(session_id: UUID, title: str, *, session_operation_context: SessionOperationContext):
        if not attempted:
            _expire_fence(engine, session_operation_context)
        attempted.append(session_id)
        try:
            return await update_title(session_id, title, session_operation_context=session_operation_context)
        except SessionOperationFenceLost as error:
            losses.append(error.reason)
            raise

    def observe_close(context: SessionOperationContext) -> CloseReleaseOutcome:
        outcome = release_at_close(context)
        releases[UUID(context.fence.session_id)] = outcome
        return outcome

    with (
        patch.object(service, "update_session_title", new=expire_first_rename),
        patch.object(repository, "release_at_close", new=observe_close),
    ):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.delete("/api/tutorial/orphans")

    assert losses == [FenceLossReason.LEASE_EXPIRED]
    assert releases[attempted[0]] is CloseReleaseOutcome.RELEASED_AFTER_EXPIRY
    assert response.status_code == 200, response.text
    assert response.json() == {"deleted_count": 1}
    assert set(attempted) == {orphan_a.id, orphan_b.id}
    skipped, cleaned = attempted
    assert (await service.get_session(skipped)).title == pending_title
    assert (await service.get_session(cleaned)).title.startswith("First-run tutorial (abandoned ")


@pytest.mark.asyncio
async def test_cleanup_counts_committed_rename_when_close_loses_lease(operation_store, tmp_path):
    engine, repository, _, service, _ = operation_store
    orphan = await service.create_session("alice", "First-run tutorial (in progress)", "local")
    app = mounted_app(operation_store, tmp_path)
    app.state.preferences_service = PreferencesService(engine)
    update_title = service.update_session_title
    release_at_close = repository.release_at_close
    releases = []

    async def expire_after_rename(session_id: UUID, title: str, *, session_operation_context: SessionOperationContext):
        renamed = await update_title(session_id, title, session_operation_context=session_operation_context)
        assert renamed.id == orphan.id
        assert renamed.title == title
        _expire_fence(engine, session_operation_context)
        return renamed

    def observe_close(context: SessionOperationContext) -> CloseReleaseOutcome:
        outcome = release_at_close(context)
        releases.append((context.fence.session_id, outcome))
        return outcome

    with (
        patch.object(service, "update_session_title", new=expire_after_rename),
        patch.object(repository, "release_at_close", new=observe_close),
    ):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.delete("/api/tutorial/orphans")

    assert releases == [(str(orphan.id), CloseReleaseOutcome.RELEASED_AFTER_EXPIRY)]
    assert response.status_code == 200, response.text
    assert response.json() == {"deleted_count": 1}
    assert (await service.get_session(orphan.id)).title.startswith("First-run tutorial (abandoned ")
