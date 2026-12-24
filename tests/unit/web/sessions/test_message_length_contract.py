"""One chat message has one length limit: the page, the server and the prompt guard agree on it."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from elspeth.contracts.prompt_guard import PROMPT_GUARD_MAX_TEXT_CHARACTERS
from elspeth.web.sessions.schemas import CHAT_MESSAGE_MAX_CHARACTERS
from tests.helpers.composer_operations import message_body, submit_and_settle
from tests.unit.web.sessions.test_tool_argument_refusal_route import _app, _open


def _pasted_table(characters: int) -> str:
    """CSV text of an exact length, with quotes, line breaks and characters outside the basic plane."""
    rows = "id,name,note\r\n" + 'x7,"quoted ""name"", with comma",\U0001f600 caf\u00e9\r\n' * (characters // 30)
    return rows[: characters - 1] + "Z"


def test_the_page_and_the_guard_agree_with_the_limit() -> None:
    page = Path(__file__).resolve().parents[4] / "src/elspeth/web/frontend/src/lib/messageLength.ts"
    (number,) = re.findall(r"^export const MESSAGE_MAX_CHARACTERS = ([0-9_]+);$", page.read_text(encoding="utf-8"), re.MULTILINE)
    assert int(number) == CHAT_MESSAGE_MAX_CHARACTERS
    assert CHAT_MESSAGE_MAX_CHARACTERS <= PROMPT_GUARD_MAX_TEXT_CHARACTERS


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ("p" * CHAT_MESSAGE_MAX_CHARACTERS, _pasted_table(CHAT_MESSAGE_MAX_CHARACTERS)), ids=("plain", "table"))
async def test_a_message_at_the_limit_passes_in_its_own_turn_and_as_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    assert len(text) == CHAT_MESSAGE_MAX_CHARACTERS
    app, requests = _app(tmp_path, monkeypatch, "{}", 0)
    service = app.state.session_service
    session_id = await _open(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for message in (text, "A second question?", "A third question?"):
            head = await service.get_current_state(session_id)
            assert head is not None
            settled = await submit_and_settle(
                client, app, path=f"/api/sessions/{session_id}/messages", body=message_body(message, state_id=head.id)
            )
            assert settled.result()["message"]["content"].startswith("I can explain pipelines.")
    assert len(requests) == 3


@pytest.mark.asyncio
async def test_a_longer_message_is_refused_before_anything_is_stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, requests = _app(tmp_path, monkeypatch, "{}", 0)
    service = app.state.session_service
    session_id = await _open(app)
    head = await service.get_current_state(session_id)
    assert head is not None
    body = message_body("x" * (CHAT_MESSAGE_MAX_CHARACTERS + 1), state_id=head.id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        refused = await client.post(f"/api/sessions/{session_id}/messages", json=body)
    assert refused.status_code == 422
    assert f"at most {CHAT_MESSAGE_MAX_CHARACTERS} characters" in refused.text
    assert await service.get_messages(session_id, limit=None) == []
    assert requests == []
