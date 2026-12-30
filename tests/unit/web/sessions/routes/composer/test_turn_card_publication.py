"""A turn may change the draft without taking the user's open work with it."""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from tests.helpers.composer_operations import message_body, running_operation_async
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import (
    ASK,
    RENAME,
    VAGUE,
    _client,
    _message,
    _session,
    _session_with_a_decision,
    _stop_asking,
)
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import (
    DECIDED_GATE,
    LOWER,
    _open_cards,
)
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import NODE, _accept, _call, _only_pending_proposal
from tests.unit.web.sessions.routes.composer.test_term_cards_and_proposal_lines import _accept_shield_review

from elspeth.web.interpretation_state import GATE_CONDITION_AUTHORED_USER_TERM, PROMPT_SHIELD_USER_TERM
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import PendingInterpretationCreationResult


@pytest.mark.asyncio
async def test_failed_edit_preserves_open_card_and_proposal_until_the_next_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness, gate = await _session_with_a_decision(tmp_path, monkeypatch, GATE_CONDITION_AUTHORED_USER_TERM)
    assert (await _message(harness, gate)).status_code == 200
    [card] = await _open_cards(harness)
    update_mode = harness.service.update_composer_preferences
    await update_mode(harness.session_id, trust_mode="explicit_approve", density_default="high", actor="user:alice")
    assert (await _message(harness, RENAME)).status_code == 200
    await update_mode(harness.session_id, trust_mode="auto_commit", density_default="high", actor="user:alice")
    proposal = await _only_pending_proposal(harness, "set_metadata")

    failed = await _message(harness, ("remove_node", {"id": "g"}), TimeoutError())
    assert failed.status_code == 422
    assert failed.json()["detail"]["partial_state"]["nodes"] == []
    assert await _open_cards(harness) == [card]
    assert await _only_pending_proposal(harness, "set_metadata") == proposal
    assert (await harness.service.get_current_state(harness.session_id)).id == proposal.base_state_id

    assert (await _message(harness, ("upsert_node", {**DECIDED_GATE, "condition": LOWER}))).status_code == 200
    [replacement] = await _open_cards(harness)
    assert replacement["id"] != card["id"]
    assert (await harness.service.get_current_state(harness.session_id)).id != proposal.base_state_id
    stale = await _accept(harness, proposal.id)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["error_type"] == "proposal_base_state_changed"


@pytest.mark.asyncio
async def test_working_review_card_is_not_offered_during_or_after_a_failed_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    harness.provider.load(_call(*VAGUE), _call(*ASK, call_id="review"))
    created = asyncio.Event()
    release = asyncio.Event()
    create_card = harness.service.create_pending_interpretation_event

    async def pause_after_card(**kwargs: Any) -> PendingInterpretationCreationResult:
        result = await create_card(**kwargs)
        created.set()
        await asyncio.wait_for(release.wait(), timeout=30)
        return result

    sid = harness.session_id
    async with _client(harness) as client:
        with patch.object(harness.service, "create_pending_interpretation_event", pause_after_card):
            async with running_operation_async(
                client, harness.app, path=f"/api/sessions/{sid}/messages", body=message_body("Rate rows", state_id=harness.seed_state_id)
            ) as operation:
                await asyncio.wait_for(created.wait(), timeout=30)
                try:
                    assert len(await harness.service.list_interpretation_events(sid, status="pending")) == 1
                    assert await _open_cards(harness) == []
                    assert (await client.post(f"{operation.poll_path}/cancel")).status_code in (200, 202)
                finally:
                    release.set()
                await operation.drive
                assert (await client.get(operation.poll_path)).json()["error"]["http_status"] == 499
    assert await harness.service.list_interpretation_events(sid, status="pending") == []
    assert await _open_cards(harness) == []
    assert (await _message(harness, VAGUE, ASK)).status_code == 200
    assert "vague_term" in {card["kind"] for card in await _open_cards(harness)}


@pytest.mark.asyncio
async def test_automatic_decisions_retire_the_old_cards_only_at_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    demand = ("patch_node_options", {"node_id": NODE, "patch": {"required_input_fields": ["text"]}})
    assert (await _message(harness, (VAGUE, demand))).status_code == 200
    head = await harness.service.get_current_state(harness.session_id)
    async with acquire_compose_context(harness.service, harness.session_id) as context:
        await harness.app.state.interpretation_surfacing.surface_pending_interpretation_reviews(
            state_from_record(head),
            session_id=str(harness.session_id),
            current_state_id=str(head.id),
            session_operation_context=context,
        )
    original = await _open_cards(harness)
    assert sorted(card["kind"] for card in original) == ["llm_prompt_template", "pipeline_decision", "source_data_contract", "vague_term"]
    [shield] = [card for card in original if card["kind"] == "pipeline_decision"]
    assert (shield["affected_node_id"], shield["user_term"]) == (NODE, PROMPT_SHIELD_USER_TERM)
    await _stop_asking(harness)
    failed = await _message(harness, RuntimeError("provider unavailable"))
    assert failed.status_code != 200
    assert await _open_cards(harness) == original
    before = harness.provider.calls
    good = await _message(harness)
    assert good.status_code == 200, good.text
    [remaining] = await _open_cards(harness)
    assert remaining["id"] == shield["id"]
    assert harness.provider.calls == before + 1
    assert "interpretation_review_orphaned" not in good.text
    await _accept_shield_review(harness)
    assert await _open_cards(harness) == []
