"""YAML export points to the decision that still needs an answer."""

from pathlib import Path

import pytest
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import _client, _message, _session_with_a_decision
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import _open_cards

from elspeth.web.interpretation_state import GATE_CONDITION_AUTHORED_USER_TERM


@pytest.mark.asyncio
async def test_export_directs_the_user_to_chat_until_the_gate_decision_is_answered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    term = GATE_CONDITION_AUTHORED_USER_TERM
    harness, call = await _session_with_a_decision(tmp_path, monkeypatch, term)
    assert (await _message(harness, call)).status_code == 200
    [card] = await _open_cards(harness)
    assert card["user_term"] == term
    root = f"/api/sessions/{harness.session_id}"
    async with _client(harness) as client:
        blocked = await client.get(f"{root}/state/yaml")
        assert blocked.status_code == 409
        detail = blocked.json()["detail"].lower()
        assert "decision" in detail and "card" in detail and "chat" in detail
        assert f"for {card['affected_node_id']!r}" in detail
        assert term not in detail and card["llm_draft"] not in blocked.text
        resolved = await client.post(f"{root}/interpretations/{card['id']}/resolve", json={"choice": "accepted_as_drafted"})
        assert resolved.status_code == 200, resolved.text
        exported = await client.get(f"{root}/state/yaml")
        assert exported.status_code == 200 and exported.json()["yaml"]
