"""Decision cards and proposals say what stands in the draft, through real compose turns and HTTP."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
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

from elspeth.contracts.freeze import deep_thaw
from elspeth.web import interpretation_state
from elspeth.web.composer.protocol import PIPELINE_DECISION_NAME_EXPECTATION
from elspeth.web.composer.state import CompositionState
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    NO_LLM_TEXT_DRAFT,
    PROMPT_SHIELD_USER_TERM,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    InterpretationReviewPending,
    UnregisteredStoredDecisionReviewError,
    materialize_state_for_execution,
)
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import composition_states_table, interpretation_events_table
from elspeth.web.sessions.routes._helpers import _open_decision_matters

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
    return [("condition", None, condition), ("route", "false", "discard"), ("route", "true", "main"), ("on_error", None, "discard")]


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
        [card] = cards
        assert ("on_error", None, "main") in _facts(card)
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


async def _one_turn(harness: _Harness, *writes: Write) -> list[str]:
    """One compose turn in which the LLM makes one write after the other; returns the answers it read."""
    before = await harness.service.get_current_state(harness.session_id)
    calls = tuple(_call(name, arguments, f"edit-{uuid4()}") for name, arguments in writes)
    answers: list[str] = []

    def _end(messages: list[dict[str, Any]]) -> Any:
        answers.extend(message["content"] for message in messages if message["role"] == "tool")
        return _make_llm_response(content="Done.")

    await _compose_turn(harness, lambda _state, _head: (*calls, _end))
    assert (await harness.service.get_current_state(harness.session_id)).id != before.id, "no write was applied"
    return answers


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
async def test_gate_removed_and_written_with_the_whole_pipeline_in_one_turn_has_an_open_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=True)
    head = state_from_record(await harness.service.get_current_state(harness.session_id))

    await _one_turn(harness, ("remove_node", {"id": "g"}), _whole_pipeline(head, {**GATE, "condition": LOWER}))

    [card] = await _open_cards(harness)
    assert _facts(card) == _gate_facts(LOWER)


def _whole_pipeline(state: CompositionState, *nodes: dict[str, Any]) -> Write:
    stored = deep_thaw(state.to_dict())
    source = {key: stored["sources"]["source"][key] for key in ("plugin", "on_success", "options", "on_validation_failure")}
    if "blob_ref" in source["options"]:
        source["blob_id"] = source["options"].pop("blob_ref")
        del source["options"]["path"]
    outputs = [
        {
            "sink_name": out["name"],
            "plugin": out["plugin"],
            "options": {**out["options"], **FILE_POLICY},
            "on_write_failure": out["on_write_failure"],
        }
        for out in stored["outputs"]
    ]
    return (
        "set_pipeline",
        {
            "source": source,
            "nodes": list(nodes),
            "edges": [],
            "outputs": outputs,
            "metadata": {"name": "decided", "description": ""},
        },
    )


SPELLINGS = [
    pytest.param("{} ", id="blank_behind"),
    pytest.param(" {}", id="blank_before"),
    pytest.param("{}\u00a0", id="no_break_space"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("spelling", SPELLINGS)
async def test_card_asked_for_under_another_spelling_is_the_card_with_the_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    """The request is refused; the changed gate has the one card of its real name."""
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=True)
    request = {
        "affected_node_id": "g",
        "kind": "pipeline_decision",
        "user_term": spelling.format(GATE_CONDITION_AUTHORED_USER_TERM),
        "llm_draft": ROW["draft"],
    }

    [_, refused] = await _one_turn(
        harness, ("upsert_node", {**DECIDED_GATE, "condition": LOWER}), ("request_interpretation_review", request)
    )

    assert PIPELINE_DECISION_NAME_EXPECTATION in refused
    assert GATE_CONDITION_AUTHORED_USER_TERM in PIPELINE_DECISION_NAME_EXPECTATION
    [card] = await _open_cards(harness)
    assert card["user_term"] == GATE_CONDITION_AUTHORED_USER_TERM
    assert card["decision"]["shown_by_value"] is True
    assert _facts(card) == _gate_facts(LOWER)
    assert (await _decide(harness, UUID(card["id"]))).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("spelling", SPELLINGS)
async def test_stored_card_under_another_spelling_can_be_neither_shown_by_value_nor_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=False)
    [stored] = await _pending_cards(harness)
    with harness.service._engine.begin() as conn:
        conn.execute(
            interpretation_events_table.update()
            .where(interpretation_events_table.c.id == str(stored.id))
            .values(user_term=spelling.format(GATE_CONDITION_AUTHORED_USER_TERM))
        )

    [card] = await _open_cards(harness)
    assert card["decision"] is None
    async with AsyncClient(transport=ASGITransport(app=harness.app), base_url="http://test") as client:
        with pytest.raises(UnregisteredStoredDecisionReviewError):
            await client.post(
                f"/api/sessions/{harness.session_id}/interpretations/{stored.id}/resolve", json={"choice": "accepted_as_drafted"}
            )
    assert [now.id for now in await _pending_cards(harness)] == [stored.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("spelling", SPELLINGS)
async def test_proposal_with_a_row_under_another_spelling_is_not_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    """The accept asks the same question as the tool: a stored proposal is no way past it."""
    harness = await _harness(tmp_path, monkeypatch, "explicit_approve", seed=_only_source_and_output)
    row = {**ROW, "user_term": spelling.format(GATE_CONDITION_AUTHORED_USER_TERM)}
    with monkeypatch.context() as lenient:
        lenient.setattr(interpretation_state, "is_registered_decision_term", lambda term: term.strip() == GATE_CONDITION_AUTHORED_USER_TERM)
        await _turn(harness, ("upsert_node", {**GATE, "options": {"interpretation_requirements": [row]}}))
    [proposal] = await harness.service.list_composition_proposals(harness.session_id, status="pending")
    before = await harness.service.get_current_state(harness.session_id)

    refused = await _accept(harness, proposal.id)

    assert 400 <= refused.status_code < 500, refused.text
    assert (await harness.service.get_current_state(harness.session_id)).id == before.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lack", "missing"),
    [({"condition": None}, "condition"), ({"routes": None}, "routes for its rows"), ({"routes": {}}, "routes for its rows")],
    ids=["no_condition", "no_routes", "empty_routes"],
)
async def test_card_of_a_gate_without_its_values_is_not_accepted_until_they_stand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lack: dict[str, Any], missing: str
) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=False)
    [open_card] = await _pending_cards(harness)
    _change_stored_gate(harness, open_card.composition_state_id, lack)

    [card] = await _open_cards(harness)
    refused = await _decide(harness, open_card.id)

    assert (card["decision"]["shown_by_value"], card["decision"]["facts"]) == (True, [])
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "interpretation_decision_values_missing"
    assert f"Step 'g' has no {missing}" in refused.json()["detail"]["message"]
    assert [now.id for now in await _pending_cards(harness)] == [open_card.id]
    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    assert type(materialize_state_for_execution(head)) is InterpretationReviewPending

    await _write(harness, ("upsert_node", {**DECIDED_GATE, "condition": LOWER}))
    [current] = await _open_cards(harness)
    assert _facts(current) == _gate_facts(LOWER)
    assert (await _decide(harness, UUID(current["id"]))).status_code == 200


def _change_stored_gate(harness: _Harness, state_id: UUID, change: dict[str, Any]) -> None:
    """A stored draft whose gate lacks a value while its card is open; a value that is not stated has no key."""
    column = composition_states_table.c
    with harness.service._engine.begin() as conn:
        stored = conn.execute(select(column.nodes).where(column.id == str(state_id))).scalar_one()
        for node in stored["data"]:
            if node["id"] == "g":
                node.update(change)
                for name in [name for name, value in change.items() if value is None]:
                    del node[name]
        conn.execute(composition_states_table.update().where(column.id == str(state_id)).values(nodes=stored))


def _identity(contact: str) -> dict[str, Any]:
    return {"abuse_contact": contact, "scraping_reason": "Synthetic test page", "allowed_hosts": "public_only"}


def _scrape(contact: str, *, row: bool, node_id: str = "scrape") -> dict[str, Any]:
    options: dict[str, Any] = {
        "schema": {"mode": "observed"},
        "url_field": "text",
        "content_field": "content",
        "fingerprint_field": "fingerprint",
        "format": "markdown",
        "http": _identity(contact),
    }
    if row:
        options["interpretation_requirements"] = [{**ROW, "user_term": WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, "draft": "Use our contact."}]
    return {
        "id": node_id,
        "node_type": "transform",
        "plugin": "web_scrape",
        "input": "source_out",
        "on_success": "main",
        "on_error": "discard",
        "options": options,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("node_id", ["scrape", "fetch"], ids=["same_id", "renamed"])
async def test_web_request_step_removed_and_added_again_in_one_turn_has_a_card_with_its_contact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, node_id: str
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_only_source_and_output)
    await _write(harness, ("upsert_node", _scrape("ops@example.org", row=True)))
    [first] = await _open_cards(harness)
    assert ("abuse_contact", None, "ops@example.org") in _facts(first)
    assert (await _decide(harness, UUID(first["id"]))).status_code == 200

    await _one_turn(harness, ("remove_node", {"id": "scrape"}), ("upsert_node", _scrape("other@example.net", row=False, node_id=node_id)))

    [card] = await _open_cards(harness)
    assert (card["affected_node_id"], card["user_term"]) == (node_id, WEB_SCRAPE_HTTP_IDENTITY_USER_TERM)
    assert _facts(card) == [
        ("abuse_contact", None, "other@example.net"),
        ("scraping_reason", None, "Synthetic test page"),
        ("allowed_hosts", None, "public_only"),
        ("request", "address_field", "text"),
        ("request", "method", "GET"),
    ]


@pytest.mark.asyncio
async def test_shield_card_carries_the_llm_step_and_what_stands_before_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit")
    row = {**ROW, "user_term": PROMPT_SHIELD_USER_TERM, "draft": "No shield."}
    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    options = deep_thaw(next(node for node in head.nodes if node.id == NODE).options)
    authored = [{key: kept[key] for key in ("kind", "user_term", "draft")} for kept in options["interpretation_requirements"]]

    await _write(harness, ("patch_node_options", {"node_id": NODE, "patch": {"interpretation_requirements": [*authored, row]}}))

    [card] = [card for card in await _open_cards(harness) if card["user_term"] == PROMPT_SHIELD_USER_TERM]
    assert _facts(card) == [
        ("llm_step", None, NODE),
        ("shield_risk", None, "Whoever writes the text could steer the model toward a decision that benefits them."),
        ("whole_row", None, "All columns"),
        ("source_before", NODE, "source"),
    ]
    assert (await _decide(harness, UUID(card["id"]))).status_code == 200


@pytest.mark.asyncio
async def test_card_values_are_read_from_the_draft_of_the_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The accept is bound to that draft, so the values of a later one do not belong on the card."""
    harness = await _gate_session(tmp_path, monkeypatch, "auto_commit", decided=False)
    [open_card] = await _pending_cards(harness)
    asked: list[UUID] = []

    class _Drafts:
        async def get_state_in_session(self, state_id: UUID, session_id: UUID) -> Any:
            asked.append(state_id)
            return await harness.service.get_state_in_session(state_id, session_id)

    matters = await _open_decision_matters(_Drafts(), harness.session_id, [open_card])

    assert asked == [open_card.composition_state_id]
    assert [fact.value for fact in matters[open_card.id].facts] == [UPPER, "discard", "main", "discard"]
