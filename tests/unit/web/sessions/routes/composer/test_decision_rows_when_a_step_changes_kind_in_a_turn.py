"""A decided step becomes another kind of step, through real compose turns, with and without approval."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.unit.web.composer._helpers import _make_llm_response
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import (
    DECIDED_GATE,
    ROW,
    Write,
    _decide,
    _only_source_and_output,
    _scrape,
    _turn,
    _whole_pipeline,
    _write,
)
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    NODE,
    _call,
    _compose_turn,
    _Harness,
    _harness,
    _pending_cards,
    _seed_resolved,
)
from tests.unit.web.sessions.routes.composer.test_pipeline_accept_oversize_prompt_file import _mount_manual_proposal_handler

from elspeth.contracts.freeze import deep_thaw
from elspeth.web import interpretation_state
from elspeth.web.composer.state import CompositionState, NodeSpec
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    PROMPT_SHIELD_USER_TERM,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
)
from elspeth.web.sessions.converters import state_from_record

STEPS = {
    GATE_CONDITION_AUTHORED_USER_TERM: ("g", "a gate"),
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM: ("scrape", "a web_scrape step"),
    PROMPT_SHIELD_USER_TERM: (NODE, "an LLM step"),
}


async def _head(harness: _Harness) -> CompositionState:
    return state_from_record(await harness.service.get_current_state(harness.session_id))


def _step(state: CompositionState, node_id: str) -> NodeSpec:
    return next(node for node in state.nodes if node.id == node_id)


async def _open_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, decision: str) -> _Harness:
    """A session whose step of the right kind carries the decision, with its card open."""
    seed = _seed_resolved if decision == PROMPT_SHIELD_USER_TERM else _only_source_and_output
    harness = await _harness(tmp_path, monkeypatch, mode, seed=seed)
    _mount_manual_proposal_handler(harness.app, tmp_path)
    if decision == GATE_CONDITION_AUTHORED_USER_TERM:
        await _write(harness, ("upsert_node", DECIDED_GATE))
    elif decision == WEB_SCRAPE_HTTP_IDENTITY_USER_TERM:
        await _write(harness, ("upsert_node", _scrape("ops@example.org", row=True)))
    else:
        stored = deep_thaw(_step(await _head(harness), NODE).options)["interpretation_requirements"]
        authored = [{key: row[key] for key in ("kind", "user_term", "draft")} for row in stored]
        rows = [*authored, {**ROW, "user_term": decision}]
        await _write(harness, ("patch_node_options", {"node_id": NODE, "patch": {"interpretation_requirements": rows}}))
    assert [card.user_term for card in await _pending_cards(harness)] == [decision]
    return harness


def _plain(way: str, state: CompositionState, decision: str, *, row: bool) -> Write:
    """The decided step written as a plain transform, alone or with the whole pipeline."""
    node = _step(state, STEPS[decision][0])
    options: dict[str, Any] = {"schema": {"mode": "observed"}}
    if row:
        options["interpretation_requirements"] = [{**ROW, "user_term": decision}]
    step = {
        "id": node.id,
        "node_type": "transform",
        "plugin": "passthrough",
        "input": node.input,
        "on_success": state.outputs[0].name,
        "on_error": "discard",
        "options": options,
    }
    return _whole_pipeline(state, step) if way == "set_pipeline" else ("upsert_node", step)


async def _answers(harness: _Harness, *writes: Write) -> list[str]:
    """One compose turn with these writes in a row; returns what the LLM read for each."""
    calls = tuple(_call(name, arguments, f"edit-{uuid4()}") for name, arguments in writes)
    answers: list[str] = []

    def _end(messages: list[dict[str, Any]]) -> Any:
        answers.extend(message["content"] for message in messages if message["role"] == "tool")
        return _make_llm_response(content="Done.")

    await _compose_turn(harness, lambda _state, _head: (*calls, _end))
    return answers


async def _accept(harness: _Harness, proposal: Any) -> Any:
    """The user accepts the proposal; one for the whole pipeline names the draft the user read."""
    metadata = proposal.pipeline_metadata
    async with AsyncClient(transport=ASGITransport(app=harness.app, raise_app_exceptions=False), base_url="http://test") as client:
        return await client.post(
            f"/api/sessions/{harness.session_id}/proposals/{proposal.id}/accept",
            json=None if metadata is None else {"draft_hash": metadata.draft_hash},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
@pytest.mark.parametrize("decision", STEPS)
@pytest.mark.parametrize("way", ["upsert_node", "set_pipeline"])
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
async def test_row_is_refused_on_another_kind_of_step_and_the_next_write_without_it_goes_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, way: str, decision: str, accepted: bool
) -> None:
    harness = await _open_decision(tmp_path, monkeypatch, mode, decision)
    if accepted:
        [card] = await _pending_cards(harness)
        decided = await _decide(harness, card.id)
        assert decided.status_code == 200, decided.text
    open_cards = [card.id for card in await _pending_cards(harness)]
    assert len(open_cards) == (0 if accepted else 1)
    before = await _head(harness)
    node_id, kind = STEPS[decision]

    refused, _taken = await _answers(harness, _plain(way, before, decision, row=True), _plain(way, before, decision, row=False))

    assert f"is about {kind}, and node '{node_id}' is none" in refused
    proposals = await harness.service.list_composition_proposals(harness.session_id, status="pending")
    assert len(proposals) == (1 if mode == "explicit_approve" else 0)
    for proposal in proposals:
        assert [card.id for card in await _pending_cards(harness)] == open_cards, "only the accept moves the draft"
        applied = await _accept(harness, proposal)
        assert applied.status_code == 200, applied.text
    step = _step(await _head(harness), node_id)
    assert step.plugin == "passthrough"
    assert "interpretation_requirements" not in step.options
    assert decision not in {card.user_term for card in await _pending_cards(harness)}


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", STEPS)
@pytest.mark.parametrize("way", ["upsert_node", "set_pipeline"])
async def test_stored_proposal_with_such_a_row_is_not_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str, decision: str
) -> None:
    """The accept asks the same question as the tool. For a whole pipeline its answer names no reason, only the refused check."""
    harness = await _open_decision(tmp_path, monkeypatch, "explicit_approve", decision)
    before = await harness.service.get_current_state(harness.session_id)
    cards = [card.id for card in await _pending_cards(harness)]
    with monkeypatch.context() as lenient:
        lenient.setattr(interpretation_state, "_refuse_unfit_decision_rows", lambda _previous, _proposed: None)
        await _turn(harness, _plain(way, state_from_record(before), decision, row=True))
    [proposal] = await harness.service.list_composition_proposals(harness.session_id, status="pending")

    refused = await _accept(harness, proposal)

    assert refused.status_code == 422, refused.text
    node_id, kind = STEPS[decision]
    reason = {
        "upsert_node": f"is about {kind}, and node '{node_id}' is none",
        "set_pipeline": "pipeline proposal failed current candidate validation",
    }[way]
    assert reason in refused.text
    assert (await harness.service.get_current_state(harness.session_id)).id == before.id
    assert [card.id for card in await _pending_cards(harness)] == cards
