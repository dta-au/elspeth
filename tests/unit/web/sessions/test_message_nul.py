"""Message validation happens before durable admission."""

from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from tests.helpers.composer_operations import message_body, submit_and_settle
from tests.unit.web.sessions.test_tool_argument_refusal_route import _app, _open


@pytest.mark.asyncio
async def test_send_message_refuses_nul_before_admission(tmp_path, monkeypatch):
    app, requests = _app(tmp_path, monkeypatch, "{}", 0)
    service = app.state.session_service
    session_id = await _open(app)
    head = await service.get_current_state(session_id)
    path = f"/api/sessions/{session_id}/messages"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = message_body("Use these rows:\ncolour,size\nred\x00dark,1\n", state_id=head.id)
        response = await client.post(path, json=body)
        assert response.status_code == 422, response.text
        [error] = response.json()["detail"]
        assert "must not contain NUL" in error["msg"]
        assert await service.get_messages(session_id, limit=None) == []
        assert requests == []
        text = "Use red\fand blue\x1b."
        settled = await submit_and_settle(client, app, path=path, body=message_body(text, state_id=head.id))
        assert settled.final.json()["status"] == "completed"
        assert [row.content for row in await service.get_messages(session_id, limit=None) if row.role == "user"] == [text]


@pytest.mark.asyncio
async def test_other_stored_texts_refuse_nul(tmp_path, monkeypatch):
    app, _ = _app(tmp_path, monkeypatch, "{}", 0)
    session_id = await _open(app)
    fork = {"operation_id": str(uuid4()), "from_message_id": str(uuid4()), "new_message_content": "a\x00b"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for response in (
            await client.post("/api/sessions", json={"title": "a\x00b"}),
            await client.patch(f"/api/sessions/{session_id}", json={"title": "a\x00b"}),
            await client.post(f"/api/sessions/{session_id}/fork", json=fork),
        ):
            assert response.status_code == 422, response.text
            [error] = response.json()["detail"]
            assert "must not contain NUL" in error["msg"]
