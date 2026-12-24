"""The text of a request which the prompt guard blocked names two ways to carry on. Both work."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Request, Response

from elspeth.web.blobs.service import BlobServiceImpl
from tests.helpers.composer_operations import SettledComposerOperation, message_body, recompose_body, submit_and_settle
from tests.unit.web.sessions.test_run_composer_turn import _seed_output_only_draft
from tests.unit.web.sessions.test_tool_argument_refusal_route import _app

_BLOCKED = "Describe the harbour lights."
_CHANGED = "What can you do?"
_TEXT = (
    "The content check blocked this request. To carry on in the chat, change your last message with its pencil button "
    "('Edit and fork from this message'), which continues in a new branch. If the chat stays blocked, start a new session."
)


def _flag_the_blocked_text(request: Request) -> Response:
    payload = json.loads(request.content)
    documents = [{"attackDetected": _BLOCKED in text} for text in payload["documents"]]
    return Response(200, json={"userPromptAnalysis": {"attackDetected": _BLOCKED in payload["userPrompt"]}, "documentsAnalysis": documents})


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _new_session(app: FastAPI) -> UUID:
    async with _client(app) as client:
        created = await client.post("/api/sessions", json={"title": "Harbour"})
    assert created.status_code == 201, created.text
    session_id = UUID(created.json()["id"])
    await _seed_output_only_draft(app, app.state.session_service, session_id)
    return session_id


async def _send(app: FastAPI, session_id: UUID, text: str) -> SettledComposerOperation:
    head = await app.state.session_service.get_current_state(session_id)
    async with _client(app) as client:
        body = message_body(text, state_id=head.id)
        return await submit_and_settle(client, app, path=f"/api/sessions/{session_id}/messages", body=body)


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    app, _requests = _app(tmp_path, monkeypatch, "", 0, shield=_flag_the_blocked_text)
    app.state.blob_service = BlobServiceImpl(app.state.session_engine, tmp_path)
    return app


@pytest.mark.asyncio
async def test_the_text_of_a_blocked_request_says_how_to_carry_on(app: FastAPI) -> None:
    session_id = await _new_session(app)
    status, body = (await _send(app, session_id, _BLOCKED)).error()
    assert (status, body["detail"]["error_type"]) == (422, "prompt_guard_blocked")
    assert body["detail"]["detail"] == _TEXT


@pytest.mark.asyncio
async def test_a_branch_from_the_blocked_message_with_a_changed_text_is_answered(app: FastAPI) -> None:
    session_id = await _new_session(app)
    (await _send(app, session_id, "How do I start?")).result()
    (await _send(app, session_id, _BLOCKED)).error()
    # Without a branch the chat stays blocked: a later request carries the blocked message.
    status, _body = (await _send(app, session_id, _CHANGED)).error()
    assert status == 422

    service = app.state.session_service
    rows = await service.get_messages(session_id, limit=None)
    (blocked,) = [row for row in rows if row.role == "user" and row.content == _BLOCKED]
    async with _client(app) as client:
        fork = {"operation_id": str(uuid4()), "from_message_id": str(blocked.id), "new_message_content": _CHANGED}
        forked = await client.post(f"/api/sessions/{session_id}/fork", json=fork)
        assert forked.status_code == 201, forked.text
        branch = UUID(forked.json()["session_id"])
        latest = [row for row in await service.get_messages(branch, limit=None) if row.role == "user"][-1]
        head = await service.get_current_state(branch)
        body = recompose_body(latest.id, state_id=head.id)
        answered = await submit_and_settle(client, app, path=f"/api/sessions/{branch}/recompose", body=body)
    assert answered.result()["message"]["role"] == "assistant"
    (await _send(app, branch, "And what else?")).result()


@pytest.mark.asyncio
async def test_a_new_session_is_answered(app: FastAPI) -> None:
    (await _send(app, await _new_session(app), _BLOCKED)).error()
    assert (await _send(app, await _new_session(app), _CHANGED)).result()["message"]["role"] == "assistant"
