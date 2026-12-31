"""One damaged stored operation refuses its own session, truthfully, and no other."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import insert, select
from tests.helpers.composer_operations import build_composer_operation_app, message_body
from tests.unit.web.sessions.test_routes import _ExecutionServiceStub

from elspeth.web.sessions.models import sessions_table, token_usage_ledger_table

_DAMAGE = {
    "field": "request_id = ''",
    "digest": "request_hash = '" + "0" * 64 + "', request_id = ''",
    "timestamp": "updated_at = 'not a time'",
    "text": "request_id = CAST(X'ff' AS TEXT)",
}
_REFUSAL = {
    "error_type": "composer_operation_damaged",
    "detail": (
        "A stored request in this session is damaged and cannot continue. Your other sessions are not affected. "
        "If this session accepts no new messages, archive it and start a new one."
    ),
}


def _client(setup) -> httpx.AsyncClient:
    # A server error must reach the test as a response, as it reaches a browser.
    transport = httpx.ASGITransport(app=setup.app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test", headers={"Authorization": f"Bearer {setup.token}"})


def _damage(engine, operation_id: str, assignment: str) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_composer_async_operations_transition_guard")
        changed = conn.exec_driver_sql(f"UPDATE composer_async_operations SET {assignment} WHERE operation_id = ?", (operation_id,))
        assert changed.rowcount == 1


def _record_usage(engine, session_id: str) -> None:
    """Give a session the durable history that makes its removal an archive."""
    with engine.begin() as conn:
        conn.execute(
            insert(token_usage_ledger_table).values(
                entry_id=str(uuid4()), source="composer", session_id=session_id, model="test/model", recorded_at=datetime.now(UTC)
            )
        )


def _stored(engine):
    with engine.connect() as conn:
        return conn.exec_driver_sql(
            "SELECT hex(operation_id), status, hex(request_id), hex(updated_at), attempt, cancel_requested_at"
            " FROM composer_async_operations ORDER BY rowid"
        ).all()


def _assert_refused(response: httpx.Response) -> None:
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail.pop("request_id")
    assert detail == _REFUSAL
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("durable_history", [False, True], ids=["deleted", "archived"])
@pytest.mark.parametrize("damage", _DAMAGE)
async def test_damaged_request_refuses_its_session_and_leaves_the_others(tmp_path, damage: str, durable_history: bool) -> None:
    setup = await build_composer_operation_app(tmp_path)
    # Only a started application has its execution service; archiving needs its locks.
    setup.app.state.execution_service = _ExecutionServiceStub()
    engine = setup.app.state.session_engine
    other = await setup.app.state.session_service.create_session(
        user_id="transport-user", title="Another session", auth_provider_type="local"
    )
    operation_id = str(uuid4())
    async with _client(setup) as client:
        sessions = f"/api/sessions/{setup.session_id}"
        accepted = await client.post(f"{sessions}/messages", json=message_body("Build", operation_id=operation_id))
        assert accepted.status_code == 202, accepted.text
        if durable_history:
            _record_usage(engine, str(setup.session_id))
        _damage(engine, operation_id, _DAMAGE[damage])
        before = _stored(engine)

        operation = f"{sessions}/operations/{operation_id}"
        _assert_refused(await client.post(f"{sessions}/messages", json=message_body("Build more")))
        _assert_refused(await client.post(f"{sessions}/messages", json=message_body("Build", operation_id=operation_id)))
        _assert_refused(await client.get(operation))
        _assert_refused(await client.post(f"{operation}/cancel"))
        _assert_refused(await client.get(f"{operation}/stream"))
        assert _stored(engine) == before

        sound = await client.post(f"/api/sessions/{other.id}/messages", json=message_body("Build"))
        assert sound.status_code == 202, sound.text
        read = await client.get(f"/api/sessions/{other.id}/operations/{sound.json()['operation_id']}")
        assert read.status_code == 200, read.text

        # The way out that the refusal names.
        archived = await client.delete(sessions)
        assert archived.status_code == 204, archived.text
        listed = await client.get("/api/sessions")
        assert [row["id"] for row in listed.json()] == [str(other.id)]
        started = await client.post("/api/sessions", json={"title": "A new session"})
        assert started.status_code == 201, started.text
        again = await client.post(f"/api/sessions/{started.json()['id']}/messages", json=message_body("Build"))
        assert again.status_code == 202, again.text
    with engine.connect() as conn:
        archived_at = conn.execute(select(sessions_table.c.archived_at).where(sessions_table.c.id == str(setup.session_id))).scalars().all()
    if durable_history:
        # Archiving hides the session and keeps the damaged record as it was.
        assert len(archived_at) == 1 and archived_at[0] is not None
        assert before[0] in _stored(engine)
    else:
        assert archived_at == []
        assert before[0] not in _stored(engine)


@pytest.mark.asyncio
@pytest.mark.parametrize("assignment", ["request_id = CAST(X'ff' AS TEXT)", "result_sha256 = '" + "0" * 64 + "'"], ids=["text", "digest"])
async def test_a_damaged_finished_request_refuses_its_reads_but_not_a_new_message(tmp_path, assignment: str) -> None:
    setup = await build_composer_operation_app(tmp_path)
    engine = setup.app.state.session_engine
    operation_id = str(uuid4())
    async with _client(setup) as client:
        sessions = f"/api/sessions/{setup.session_id}"
        accepted = await client.post(f"{sessions}/messages", json=message_body("Build", operation_id=operation_id))
        assert accepted.status_code == 202, accepted.text
        stopped = await client.post(f"{sessions}/operations/{operation_id}/cancel")
        assert stopped.json()["status"] == "failed", stopped.text
        _damage(engine, operation_id, assignment)
        _assert_refused(await client.get(f"{sessions}/operations/{operation_id}"))
        _assert_refused(await client.get(f"{sessions}/operations"))
        sent = await client.post(f"{sessions}/messages", json=message_body("Build again"))
        assert sent.status_code == 202, sent.text
