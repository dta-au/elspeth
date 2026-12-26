"""Decision cards and proposals say what stands in the draft, through real compose turns and HTTP."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.unit.web.composer._helpers import _make_llm_response
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    NODE,
    _accept,
    _call,
    _compose_turn,
    _Harness,
    _harness,
    _pending_cards,
)

from elspeth.web.composer.state import CompositionState
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    NO_LLM_TEXT_DRAFT,
    InterpretationReviewPending,
    materialize_state_for_execution,
)
from elspeth.web.sessions.converters import state_from_record

UPPER = "row['score'] >= 80"
LOWER = "row['score'] >= 50"
ROW = {"kind": "pipeline_decision", "user_term": GATE_CONDITION_AUTHORED_USER_TERM, "draft": "Use 80 as cutoff."}
GATE: dict[str, Any] = {
    "id": "g",
    "node_type": "gate",
    "input": "source_out",
    "condition": UPPER,
    "routes": {"true": "main", "false": "discard"},
    "on_error": "discard",
}
DECIDED_GATE = {**GATE, "options": {"interpretation_requirements": [ROW]}}
FILE_POLICY = {"mode": "write", "collision_policy": "auto_increment"}
TERM = "category"
TERM_ID = f"{TERM}:{NODE}"

Write = tuple[str, dict[str, Any]]


def _only_source_and_output(state: CompositionState) -> CompositionState:
    return replace(state, nodes=())


async def _turn(harness: _Harness, write: Write) -> None:
    """One compose turn with one write. The call id is new each time: a session keeps every id it has seen."""
    name, arguments = write
    await _compose_turn(
        harness, lambda _state, _id: (_call(name, arguments, f"edit-{uuid4()}"), _make_llm_response(content="Done.")), "Edit it"
    )


async def _write(harness: _Harness, write: Write) -> None:
    """One turn with one write, accepted by the user where the session asks for approval; the draft has moved afterwards."""
    before = await harness.service.get_current_state(harness.session_id)
    await _turn(harness, write)
    for proposal in await harness.service.list_composition_proposals(harness.session_id, status="pending"):
        accepted = await _accept(harness, proposal.id)
        assert accepted.status_code == 200, accepted.text
    assert (await harness.service.get_current_state(harness.session_id)).id != before.id, "the write was not applied"


async def _decide(harness: _Harness, event_id: UUID) -> Any:
    async with AsyncClient(transport=ASGITransport(app=harness.app, raise_app_exceptions=False), base_url="http://test") as client:
        return await client.post(
            f"/api/sessions/{harness.session_id}/interpretations/{event_id}/resolve", json={"choice": "accepted_as_drafted"}
        )


async def _open_cards(harness: _Harness) -> list[dict[str, Any]]:
    """The open cards as the page receives them."""
    async with AsyncClient(transport=ASGITransport(app=harness.app, raise_app_exceptions=False), base_url="http://test") as client:
        response = await client.get(f"/api/sessions/{harness.session_id}/interpretations", params={"status": "pending"})
    assert response.status_code == 200, response.text
    return response.json()["events"]


def _facts(card: dict[str, Any]) -> list[tuple[str, str | None, str]]:
    return [(fact["name"], fact["label"], fact["value"]) for fact in card["decision"]["facts"]]


def _gate_facts(condition: str) -> list[tuple[str, str | None, str]]:
    return [("condition", None, condition), ("route", "false", "discard"), ("route", "true", "main")]


async def _gate_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, *, decided: bool) -> _Harness:
    harness = await _harness(tmp_path, monkeypatch, mode, seed=_only_source_and_output)
    await _write(harness, ("upsert_node", DECIDED_GATE))
    if decided:
        [card] = await _pending_cards(harness)
        response = await _decide(harness, card.id)
        assert response.status_code == 200, response.text
        assert await _pending_cards(harness) == []
    return harness


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["main", "discard"], ids=["changed", "same"])
async def test_gate_review_follows_the_failure_choice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, choice: str) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=True)
    await _turn(harness, ("upsert_node", {**GATE, "on_error": choice}))
    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    gate = next(node for node in head.nodes if node.id == "g")
    assert gate.on_error == choice
    [row] = gate.options["interpretation_requirements"]
    cards = await _open_cards(harness)
    if choice == "main":
        assert row["status"] == "pending"
        assert len(cards) == 1
        assert type(materialize_state_for_execution(head)) is InterpretationReviewPending
    else:
        assert row["status"] == "resolved"
        assert cards == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize("decided", [True, False], ids=["accepted", "open"])
async def test_changed_gate_written_without_its_row_has_an_open_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, decided: bool
) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, mode, decided=decided)

    await _write(harness, ("upsert_node", {**GATE, "condition": LOWER}))

    head = await harness.service.get_current_state(harness.session_id)
    assert [(card.affected_node_id, card.user_term) for card in await _pending_cards(harness)] == [("g", GATE_CONDITION_AUTHORED_USER_TERM)]
    assert type(materialize_state_for_execution(state_from_record(head))) is InterpretationReviewPending


@pytest.mark.asyncio
async def test_first_gate_card_carries_condition_and_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=False)

    [card] = await _open_cards(harness)

    assert _facts(card) == _gate_facts(UPPER)
    assert card["decision"]["llm_gave_text"] is True


@pytest.mark.asyncio
async def test_gate_card_with_earlier_wording_carries_the_condition_that_stands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=True)

    await _write(harness, ("upsert_node", {**DECIDED_GATE, "condition": LOWER}))

    [card] = await _open_cards(harness)
    assert card["llm_draft"] == ROW["draft"]
    assert _facts(card) == _gate_facts(LOWER)


@pytest.mark.asyncio
async def test_card_of_a_row_taken_over_says_that_the_llm_gave_no_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=True)

    await _write(harness, ("upsert_node", {**GATE, "condition": LOWER}))

    [card] = await _open_cards(harness)
    assert card["llm_draft"] == NO_LLM_TEXT_DRAFT
    assert card["decision"]["llm_gave_text"] is False
    assert _facts(card) == _gate_facts(LOWER)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
async def test_card_of_an_earlier_draft_is_refused_and_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, mode, decided=False)
    [earlier] = await _pending_cards(harness)

    await _write(harness, ("upsert_node", {**DECIDED_GATE, "condition": LOWER}))

    refused = await _decide(harness, earlier.id)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "interpretation_superseded"
    [current] = await _pending_cards(harness)
    assert current.id != earlier.id


@pytest.mark.asyncio
async def test_card_stays_when_only_the_description_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=False)
    [card] = await _pending_cards(harness)

    await _write(harness, ("upsert_node", {**DECIDED_GATE, "description": "Check the score."}))

    assert [now.id for now in await _pending_cards(harness)] == [card.id]
    assert (await _decide(harness, card.id)).status_code == 200


@pytest.mark.asyncio
async def test_accepted_card_accepted_again_is_already_resolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=False)
    [card] = await _pending_cards(harness)
    assert (await _decide(harness, card.id)).status_code == 200

    again = await _decide(harness, card.id)

    assert again.status_code == 409, again.text
    assert again.json()["detail"]["code"] == "interpretation_already_resolved"


async def _one_turn(harness: _Harness, *writes: Write) -> None:
    """One compose turn in which the LLM makes one write after the other."""
    before = await harness.service.get_current_state(harness.session_id)
    calls = tuple(_call(name, arguments, f"edit-{uuid4()}") for name, arguments in writes)
    await _compose_turn(harness, lambda _state, _head: calls)
    assert (await harness.service.get_current_state(harness.session_id)).id != before.id, "no write was applied"


@pytest.mark.asyncio
@pytest.mark.parametrize("decided", [True, False], ids=["accepted", "open"])
@pytest.mark.parametrize("node_id", ["g", "score_check"], ids=["same_id", "renamed"])
async def test_gate_removed_and_added_again_in_one_turn_has_an_open_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decided: bool, node_id: str
) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=decided)

    await _one_turn(harness, ("remove_node", {"id": "g"}), ("upsert_node", {**GATE, "id": node_id, "condition": LOWER}))

    [card] = await _open_cards(harness)
    assert (card["affected_node_id"], card["user_term"]) == (node_id, GATE_CONDITION_AUTHORED_USER_TERM)
    assert _facts(card) == _gate_facts(LOWER)


@pytest.mark.asyncio
async def test_equal_gate_removed_and_added_again_in_one_turn_stays_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=True)

    await _one_turn(harness, ("remove_node", {"id": "g"}), ("upsert_node", GATE))

    assert await _pending_cards(harness) == []
    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    [row] = next(node for node in head.nodes if node.id == "g").options["interpretation_requirements"]
    assert row["status"] == "resolved"


@pytest.mark.asyncio
async def test_proposals_that_remove_and_add_a_gate_in_one_turn_never_lift_the_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever the user accepts of them, no gate with the new condition stands without an open card."""
    harness = await _gate_session(tmp_path, monkeypatch, "explicit_approve", decided=True)
    calls = (
        _call("remove_node", {"id": "g"}, f"edit-{uuid4()}"),
        _call("upsert_node", {**GATE, "condition": LOWER}, f"edit-{uuid4()}"),
    )
    await _compose_turn(harness, lambda _state, _head: calls)

    for proposal in await harness.service.list_composition_proposals(harness.session_id, status="pending"):
        await _accept(harness, proposal.id)

    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    changed = [node.id for node in head.nodes if node.condition == LOWER]
    assert [card.affected_node_id for card in await _pending_cards(harness)] == changed
