"""A decision whose step has gone stays known: a new step of the kind has a card, also some messages later.

Every write is one user message through ``POST /messages``; the run is asked
for through ``POST /execute`` rules on the stored draft.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import RENAME, _message, _session
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import (
    DECIDED_GATE,
    GATE,
    LOWER,
    ROW,
    UPPER,
    Write,
    _decide,
    _facts,
    _gate_facts,
    _only_source_and_output,
    _open_cards,
    _scrape,
    _whole_pipeline,
)
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import _accept, _Harness

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    InterpretationReviewPending,
    materialize_state_for_execution,
)
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.state_envelope import envelope_state_column

REMOVE: Write = ("remove_node", {"id": "g"})
MODES = pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
DECIDED = pytest.mark.parametrize("decided", [True, False], ids=["accepted", "open"])


async def _write(harness: _Harness, write: Write) -> None:
    """One user message with one write, accepted by the user where the session asks for approval."""
    before = await harness.service.get_current_state(harness.session_id)
    answer = await _message(harness, write)
    assert answer.status_code == 200, answer.text
    for proposal in await harness.service.list_composition_proposals(harness.session_id, status="pending"):
        accepted = await _accept(harness, proposal.id)
        assert accepted.status_code == 200, accepted.text
    assert (await harness.service.get_current_state(harness.session_id)).id != before.id, "the write was not applied"


async def _gate_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str = "auto_commit", *, decided: bool = True) -> _Harness:
    harness = await _session(tmp_path, monkeypatch, mode, seed=_only_source_and_output)
    await _write(harness, ("upsert_node", DECIDED_GATE))
    if decided:
        await _accept_the_card(harness, "g")
    return harness


async def _accept_the_card(harness: _Harness, node_id: str) -> None:
    [card] = await _open_cards(harness)
    assert card["affected_node_id"] == node_id
    answer = await _decide(harness, card["id"])
    assert answer.status_code == 200, answer.text
    assert await _open_cards(harness) == []


async def _waits_for(harness: _Harness, node_id: str, condition: str) -> None:
    [card] = await _open_cards(harness)
    assert card["affected_node_id"] == node_id
    assert _facts(card) == _gate_facts(condition)
    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    assert type(materialize_state_for_execution(head)) is InterpretationReviewPending


@pytest.mark.asyncio
@MODES
@DECIDED
@pytest.mark.parametrize("node_id", ["g", "score_check"], ids=["same_id", "renamed"])
async def test_gate_removed_in_one_message_and_added_in_the_next_has_a_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, decided: bool, node_id: str
) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, mode, decided=decided)
    await _write(harness, REMOVE)

    await _write(harness, ("upsert_node", {**GATE, "id": node_id, "condition": LOWER}))

    await _waits_for(harness, node_id, LOWER)


@pytest.mark.asyncio
@DECIDED
async def test_other_messages_in_between_change_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decided: bool) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, decided=decided)
    await _write(harness, REMOVE)
    await _write(harness, RENAME)
    assert (await _message(harness)).status_code == 200

    await _write(harness, ("upsert_node", {**GATE, "condition": LOWER}))

    await _waits_for(harness, "g", LOWER)


@pytest.mark.asyncio
@DECIDED
async def test_whole_pipeline_written_without_and_then_with_a_gate_has_a_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decided: bool
) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, decided=decided)
    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    await _write(harness, REMOVE)

    await _write(harness, _whole_pipeline(head, {**GATE, "condition": LOWER}))

    await _waits_for(harness, "g", LOWER)


@pytest.mark.asyncio
@MODES
@DECIDED
async def test_every_new_gate_has_a_card_until_the_user_has_decided_on_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, decided: bool
) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, mode, decided=decided)
    await _write(harness, REMOVE)
    await _write(harness, ("upsert_node", {**GATE, "condition": LOWER}))
    await _write(harness, REMOVE)

    await _write(harness, ("upsert_node", {**GATE, "id": "third", "condition": LOWER}))

    await _waits_for(harness, "third", LOWER)


@pytest.mark.asyncio
async def test_decision_on_a_new_gate_ends_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user has decided on such a step: what follows is as in a session that lost no decision."""
    harness = await _gate_session(tmp_path, monkeypatch)
    await _write(harness, REMOVE)
    row = {**ROW, "draft": "Use 50 as cutoff."}
    await _write(harness, ("upsert_node", {**GATE, "condition": LOWER, "options": {"interpretation_requirements": [row]}}))
    await _accept_the_card(harness, "g")

    await _write(harness, RENAME)

    assert await _open_cards(harness) == []


@pytest.mark.asyncio
async def test_decision_on_one_of_two_new_gates_leaves_the_other_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The note ends with the first answer; the other gate keeps its own open row, and the run waits for it."""
    harness = await _gate_session(tmp_path, monkeypatch)
    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    await _write(harness, REMOVE)
    first = {**GATE, "id": "first", "condition": LOWER, "routes": {"true": "kept", "false": "discard"}}
    await _write(harness, _whole_pipeline(head, first, {**GATE, "id": "second", "condition": UPPER, "input": "kept"}))
    assert await _gates_with_an_open_card(harness) == {"first", "second"}

    [card] = [card for card in await _open_cards(harness) if card["affected_node_id"] == "first"]
    assert (await _decide(harness, card["id"])).status_code == 200

    assert await _noted(harness) == {}
    await _waits_for(harness, "second", UPPER)
    await _write(harness, RENAME)
    await _waits_for(harness, "second", UPPER)


@pytest.mark.asyncio
async def test_gate_in_a_session_that_never_had_a_decision_has_no_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
    await _write(harness, ("upsert_node", GATE))
    await _write(harness, REMOVE)

    await _write(harness, ("upsert_node", {**GATE, "condition": LOWER}))

    assert await _open_cards(harness) == []


@pytest.mark.asyncio
async def test_gate_that_stands_untouched_is_not_asked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch)
    change: dict[str, Any] = {**GATE, "description": "Check the score.", "condition": UPPER}

    await _write(harness, ("upsert_node", change))
    await _write(harness, RENAME)

    assert await _open_cards(harness) == []


GATE_YAML = """
sources:
  source:
    plugin: csv
    on_success: rows
    options: {schema: {mode: observed}}
    on_validation_failure: discard
gates:
  - name: imported
    input: rows
    condition: "row['score'] >= 10"
    routes: {"true": main, "false": discard}
    on_error: discard
sinks:
  main:
    plugin: csv
    options: {path: outputs/out.csv, schema: {mode: observed}}
    on_write_failure: discard
"""


async def _post(harness: _Harness, path: str, body: dict[str, Any]) -> Any:
    async with AsyncClient(transport=ASGITransport(app=harness.app, raise_app_exceptions=False), base_url="http://test") as client:
        answer = await client.post(f"/api/sessions/{harness.session_id}{path}", json=body)
    assert answer.status_code in (200, 201), answer.text
    return answer.json()


async def _noted(harness: _Harness) -> dict[str, list[str]]:
    metadata = deep_thaw((await harness.service.get_current_state(harness.session_id)).metadata_)
    return metadata["owed_decisions"] if "owed_decisions" in metadata else {}


async def _gates_with_an_open_card(harness: _Harness) -> set[str]:
    return {card["affected_node_id"] for card in await _open_cards(harness) if card["user_term"] == GATE_CONDITION_AUTHORED_USER_TERM}


@pytest.mark.asyncio
@MODES
@pytest.mark.parametrize("node_id", ["scrape", "fetch"], ids=["same_id", "renamed"])
async def test_web_request_step_removed_in_one_message_and_added_in_the_next_has_a_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, node_id: str
) -> None:
    harness = await _session(tmp_path, monkeypatch, mode, seed=_only_source_and_output)
    await _write(harness, ("upsert_node", _scrape("ops@example.org", row=True)))
    await _write(harness, ("remove_node", {"id": "scrape"}))

    await _write(harness, ("upsert_node", _scrape("other@example.net", row=False, node_id=node_id)))

    [card] = await _open_cards(harness)
    assert (card["affected_node_id"], card["user_term"]) == (node_id, WEB_SCRAPE_HTTP_IDENTITY_USER_TERM)
    assert ("abuse_contact", None, "other@example.net") in _facts(card)


@pytest.mark.asyncio
async def test_decision_on_a_gate_that_already_stood_does_not_end_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user judged a gate they knew before; the one that went has no successor yet."""
    harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
    first = {**DECIDED_GATE, "routes": {"true": "kept", "false": "discard"}}
    second = {**DECIDED_GATE, "id": "stood", "input": "kept"}
    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    await _write(harness, _whole_pipeline(head, first, second))
    await _write(harness, _whole_pipeline(head, {**second, "input": GATE["input"]}))
    await _accept_the_card(harness, "stood")
    assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: ["stood"]}

    await _write(harness, _whole_pipeline(head, {**second, "input": "kept"}, {**GATE, "id": "new", "routes": first["routes"]}))

    assert await _gates_with_an_open_card(harness) == {"new"}


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["earlier", "empty_draft", "import"])
async def test_draft_the_user_picks_keeps_the_note_and_asks_nothing_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, choice: str
) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
    await _write(harness, ("upsert_node", {**GATE, "id": "stated", "condition": UPPER}))
    chosen = await harness.service.get_current_state(harness.session_id)
    head = state_from_record(chosen)
    await _write(harness, ("remove_node", {"id": "stated"}))
    empty = await harness.service.get_current_state(harness.session_id)
    await _write(harness, ("upsert_node", DECIDED_GATE))
    await _write(harness, REMOVE)
    assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: []}

    if choice == "import":
        await _post(harness, "/state/yaml", {"yaml": GATE_YAML})
        kept = ["imported"]
    else:
        target, kept = (chosen, ["stated"]) if choice == "earlier" else (empty, [])
        await _post(harness, "/state/revert", {"operation_id": str(uuid4()), "state_id": str(target.id)})

    assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: kept}
    assert await _open_cards(harness) == []
    if choice != "import":
        standing = [{**GATE, "id": name, "condition": UPPER, "input": "kept"} for name in kept]
        new = {**GATE, "id": "new", "condition": LOWER, "routes": {"true": "kept" if standing else "main", "false": "discard"}}
        await _write(harness, _whole_pipeline(head, new, *standing))
        assert await _gates_with_an_open_card(harness) == {"new"}


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["import", "revert"])
async def test_user_choice_leaves_the_published_draft_after_an_unfinished_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, choice: str
) -> None:
    """Taking the newest row instead of the published version imports a failed edit's decision note."""
    harness = await _gate_session(tmp_path, monkeypatch)
    published = await harness.service.get_current_state(harness.session_id)
    assert (await _message(harness, REMOVE, TimeoutError())).status_code == 422
    latest = (await harness.service.get_state_versions(harness.session_id))[-1]
    assert latest.version > published.version
    assert deep_thaw(latest.metadata_)["owed_decisions"] == {GATE_CONDITION_AUTHORED_USER_TERM: []}
    assert (await harness.service.get_current_state(harness.session_id)).id == published.id
    assert await _noted(harness) == {}

    if choice == "import":
        await _post(harness, "/state/yaml", {"yaml": GATE_YAML})
    else:
        await _post(harness, "/state/revert", {"operation_id": str(uuid4()), "state_id": str(harness.seed_state_id)})
    assert (await harness.service.get_current_state(harness.session_id)).version > latest.version
    assert await _noted(harness) == {}


async def _damage_the_note(harness: _Harness) -> None:
    head = await harness.service.get_current_state(harness.session_id)
    metadata = {**deep_thaw(head.metadata_), "owed_decisions": {GATE_CONDITION_AUTHORED_USER_TERM: ["b", "a"]}}
    column = composition_states_table.c
    with harness.service._engine.begin() as conn:
        conn.execute(composition_states_table.update().where(column.id == str(head.id)).values(metadata_=envelope_state_column(metadata)))


@pytest.mark.asyncio
async def test_restore_over_a_head_whose_note_is_damaged_goes_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Raising prevents the restore, silent fallback loses the notice."""
    harness = await _gate_session(tmp_path, monkeypatch)
    target = await harness.service.get_current_state(harness.session_id)
    await _write(harness, REMOVE)
    await _damage_the_note(harness)

    await _post(harness, "/state/revert", {"operation_id": str(uuid4()), "state_id": str(target.id)})

    assert await _noted(harness) == {}
    messages = await harness.service.get_messages(harness.session_id, limit=None)
    assert any("The decision note on the draft you left could not be read." in m.content for m in messages if m.role == "system")


@pytest.mark.asyncio
async def test_import_over_an_unreadable_note_warns_in_the_response(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Raising blocks the import, silent fallback omits the warning from the import response."""
    harness = await _gate_session(tmp_path, monkeypatch)
    await _write(harness, REMOVE)
    await _damage_the_note(harness)
    reply = await _post(harness, "/state/yaml", {"yaml": GATE_YAML})
    assert any("The decision note on the draft you left could not be read." in w["message"] for w in reply["validation_warnings"])
    assert await _noted(harness) == {}


@pytest.mark.asyncio
async def test_draft_restored_over_a_damaged_head_keeps_its_own_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The damaged head's note is lost with it; the user picked a draft whose steps they see."""
    harness = await _gate_session(tmp_path, monkeypatch)
    await _write(harness, REMOVE)
    target = await harness.service.get_current_state(harness.session_id)
    await _write(harness, ("upsert_node", _scrape("ops@example.org", row=True)))
    await _write(harness, ("remove_node", {"id": "scrape"}))
    assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: [], WEB_SCRAPE_HTTP_IDENTITY_USER_TERM: []}
    await _damage_the_note(harness)

    await _post(harness, "/state/revert", {"operation_id": str(uuid4()), "state_id": str(target.id)})

    assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: []}


@pytest.mark.asyncio
async def test_fork_carries_the_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch)
    await _write(harness, REMOVE)
    harness.app.state.blob_service = harness.blob_service
    head = await harness.service.get_current_state(harness.session_id)
    async with acquire_compose_context(harness.service, harness.session_id) as context:
        point = await harness.service.add_message(
            harness.session_id,
            "user",
            "Go on",
            writer_principal="route_user_message",
            composition_state_id=head.id,
            session_operation_context=context,
        )

    forked = await _post(
        harness, "/fork", {"operation_id": str(uuid4()), "from_message_id": str(point.id), "new_message_content": "Go on here"}
    )

    child = await harness.service.get_current_state(UUID(forked["session_id"]))
    assert deep_thaw(child.metadata_)["owed_decisions"] == {GATE_CONDITION_AUTHORED_USER_TERM: []}


@pytest.mark.asyncio
async def test_page_does_not_receive_the_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _gate_session(tmp_path, monkeypatch)
    await _write(harness, REMOVE)
    assert await _noted(harness) == {GATE_CONDITION_AUTHORED_USER_TERM: []}

    async with AsyncClient(transport=ASGITransport(app=harness.app, raise_app_exceptions=False), base_url="http://test") as client:
        draft = (await client.get(f"/api/sessions/{harness.session_id}/state")).json()
        versions = (await client.get(f"/api/sessions/{harness.session_id}/state/versions")).json()

    assert set(draft["metadata"]) == {"name", "description"}
    assert "owed_decisions" not in str(versions)
