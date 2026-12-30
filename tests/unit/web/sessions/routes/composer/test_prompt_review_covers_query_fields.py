"""Another row field behind a query's variable puts the prompt before the user again."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from tests.unit.web.composer._helpers import _make_llm_response
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    NODE,
    PROMPT_SITE,
    _call,
    _compose_turn,
    _Harness,
    _harness,
    _pending_cards,
    _upload_prompt_file,
)
from tests.unit.web.sessions.routes.composer.test_term_cards_and_proposal_lines import _accept_shield_review

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState
from elspeth.web.interpretation_state import (
    InterpretationReviewPending,
    approved_prompt_artifact_hash_from_options,
    materialize_state_for_execution,
    prompt_review_anchor_hash_from_options,
    prompt_review_draft_from_options,
)
from elspeth.web.sessions.converters import state_from_record

FIRST = {"name": "first", "input_fields": {"text": "text"}, "template": "Is this kind? {{ row.text }}"}
SECOND = {"name": "second", "input_fields": {"text": "text"}, "template": "Is this clear? {{ row.text }}"}


# A step with several queries states how long it may wait for a busy provider.
QUERIES = {"queries": [FIRST, SECOND], "max_capacity_retry_seconds": 30}


def _with_declared_fields(state: CompositionState) -> CompositionState:
    """The source states its fields, so no question about them stands beside the prompt review."""
    source = state.sources["source"]
    fields = {"mode": "flexible", "fields": ["text: str", "note: str", "photo: str"]}
    return state.with_source(replace(source, options={**deep_thaw(source.options), "schema": fields}))


def _two_approved_queries(state: CompositionState) -> CompositionState:
    state = _with_declared_fields(state)
    node = state.nodes[0]
    options = {**deep_thaw(node.options), **QUERIES}
    review = next(row for row in options["interpretation_requirements"] if row["kind"] == "llm_prompt_template")
    review["draft"] = review["accepted_value"] = prompt_review_draft_from_options(options)
    review["resolved_prompt_template_hash"] = prompt_review_anchor_hash_from_options(options)
    options["approved_prompt_artifact_hash"] = approved_prompt_artifact_hash_from_options(options)
    return state.with_node(replace(node, options=options))


async def _edit(harness: _Harness, name: str, arguments: dict[str, Any], call_id: str) -> None:
    before = await harness.service.get_current_state(harness.session_id)
    await _compose_turn(harness, lambda _state, _id: (_call(name, arguments, call_id), _make_llm_response(content="Done.")))
    assert (await harness.service.get_current_state(harness.session_id)).id != before.id, "the write was not applied"


async def _prompt_cards(harness: _Harness) -> list[Any]:
    return [card for card in await _pending_cards(harness) if card.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]


async def _queries(harness: _Harness) -> list[dict[str, Any]]:
    state = state_from_record(await harness.service.get_current_state(harness.session_id))
    return deep_thaw(state.nodes[0].options)["queries"]


async def _approve(harness: _Harness, card: Any) -> dict[str, Any]:
    """Approve the card as the page does: over the text that the server shows for it."""
    path = f"/api/sessions/{harness.session_id}/interpretations/{card.id}"
    async with AsyncClient(transport=ASGITransport(app=harness.app, raise_app_exceptions=False), base_url="http://test") as client:
        shown = await client.get(f"{path}/prompt")
        assert shown.status_code == 200, shown.text
        accepted = await client.post(f"{path}/resolve", json={"choice": "accepted_as_drafted", "reviewed_anchor": shown.json()["anchor"]})
    assert accepted.status_code == 200, accepted.text
    return shown.json()


async def _run_is_open(harness: _Harness) -> bool:
    state = state_from_record(await harness.service.get_current_state(harness.session_id))
    return type(materialize_state_for_execution(state)) is not InterpretationReviewPending


@pytest.mark.asyncio
async def test_another_field_behind_a_variable_opens_the_prompt_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_two_approved_queries)
    assert await _prompt_cards(harness) == []

    moved = [{**FIRST, "input_fields": {"text": "note"}}, SECOND]
    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": {"queries": moved}}, "edit-1")

    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _prompt_cards(harness)
    assert "Query 'first':\nReads: row.text = \"note\"\n" in card.llm_draft
    assert not await _run_is_open(harness)
    shown = await _approve(harness, card)
    assert shown["authored_surface"]["queries"][0]["input_fields"] == {"text": "note"}
    assert await _run_is_open(harness)


@pytest.mark.asyncio
async def test_reading_earlier_answers_opens_the_prompt_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_two_approved_queries)

    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": {"query_input_mode": "ordered"}}, "edit-1")

    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _prompt_cards(harness)
    assert "can be the answer of an earlier query." in card.llm_draft
    # The page draws the card from this surface, so it has to carry the mode.
    assert (await _approve(harness, card))["authored_surface"]["query_input_mode"] == "ordered"
    assert await _run_is_open(harness)


@pytest.mark.asyncio
async def test_a_setting_that_sends_nothing_else_opens_no_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_two_approved_queries)

    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": {"temperature": 0.5}}, "edit-1")

    await _accept_shield_review(harness)
    assert await _prompt_cards(harness) == []
    assert await _run_is_open(harness)


@pytest.mark.asyncio
async def test_another_field_beside_an_approved_file_opens_the_prompt_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_two_approved_queries)
    blob_id = await _upload_prompt_file(harness, b"Is this short? {{ row.text }}")
    slot = f"node:{NODE}.options.queries.0.template"
    await _edit(harness, "wire_blob_inline_ref", {"field_path": slot, "blob_id": str(blob_id)}, "edit-1")
    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _prompt_cards(harness)
    await _approve(harness, card)
    assert await _prompt_cards(harness) == []

    [first, second] = await _queries(harness)
    moved = [first, {**second, "input_fields": {"text": "note"}}]
    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": {"queries": moved}}, "edit-2")

    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _prompt_cards(harness)
    assert not await _run_is_open(harness)
    shown = await _approve(harness, card)
    assert shown["authored_surface"]["queries"][1]["input_fields"] == {"text": "note"}
    assert await _run_is_open(harness)
