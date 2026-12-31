"""An approval of other content than the step holds is an open review: its card comes up, and other edits go on."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.composer._helpers import _make_llm_response
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    LEGACY_TERM,
    MODEL_SITE,
    NODE,
    PROMPT_SITE,
    SHIELD_SITE,
    Seed,
    _call,
    _card_sites,
    _compose_turn,
    _Harness,
    _harness,
    _pending_cards,
    _save_composition_state,
    _seed_legacy_vague_placeholder,
    _seed_resolved_shield_behind_scrape,
    _upload_prompt_file,
)
from tests.unit.web.sessions.routes.composer.test_prompt_review_covers_query_fields import _approve, _edit, _run_is_open
from tests.unit.web.sessions.routes.composer.test_term_cards_and_proposal_lines import _accept_shield_review, _decide

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.state import CompositionState
from elspeth.web.interpretation_state import GATE_CONDITION_AUTHORED_USER_TERM, NO_LLM_TEXT_DRAFT, InterpretationReviewIntegrityError
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import CompositionStateData

TERM_TEXT = "calm and plain"
OTHER_SYSTEM = "Be very strict."
SOURCE_EDIT = ("patch_source_options", {"patch": {"csv_options": {"delimiter": ";"}}})


def _with_options(**changes: Any) -> Seed:
    """The approved seed step, holding other content than its approvals are about."""

    def seed(state: CompositionState) -> CompositionState:
        node = state.nodes[0]
        return state.with_node(replace(node, options={**deep_thaw(node.options), **changes}))

    return seed


def _with_prompt_review_open(state: CompositionState) -> CompositionState:
    state = _seed_legacy_vague_placeholder(state)
    node = state.nodes[0]
    options = deep_thaw(node.options)
    options.pop("approved_prompt_artifact_hash")
    review = next(row for row in options["interpretation_requirements"] if row["kind"] == "llm_prompt_template")
    review.update(status="pending", event_id=None, accepted_value=None, resolved_prompt_template_hash=None)
    return state.with_node(replace(node, options=options))


def _with_a_shield_decision_of_another_way(state: CompositionState) -> CompositionState:
    """The user accepted the step without a shield; the rows reach it by another way than on the card."""
    state = _seed_resolved_shield_behind_scrape(state)
    return state.with_node(replace(next(node for node in state.nodes if node.id == NODE), input="inbound"))


def _with_a_damaged_approval(state: CompositionState) -> CompositionState:
    node = state.nodes[0]
    options = deep_thaw(node.options)
    review = next(row for row in options["interpretation_requirements"] if row["kind"] == "llm_prompt_template")
    review["resolved_prompt_template_hash"] = "no hash"
    return state.with_node(replace(node, options=options))


async def _store_with_options(harness: _Harness, **changes: Any) -> None:
    """A stored version whose step holds other content than its approvals are about."""
    head = await harness.service.get_current_state(harness.session_id)
    stored = _with_options(**changes)(state_from_record(head)).to_dict()
    await _save_composition_state(
        harness.service,
        harness.session_id,
        CompositionStateData(
            sources=stored["sources"],
            nodes=stored["nodes"],
            edges=stored["edges"],
            outputs=stored["outputs"],
            metadata_=stored["metadata"],
            is_valid=False,
        ),
        provenance="session_seed",
    )


async def _load_page(harness: _Harness) -> list[Any]:
    """The cards after the pass that POST /validate runs when the page loads the pipeline."""
    head = await harness.service.get_current_state(harness.session_id)
    async with acquire_compose_context(harness.service, harness.session_id) as context:
        await harness.app.state.interpretation_surfacing.surface_pending_interpretation_reviews(
            state_from_record(head),
            session_id=str(harness.session_id),
            current_state_id=str(head.id),
            only_missing_evidence=True,
            session_operation_context=context,
        )
    return await _pending_cards(harness)


async def _ask_for_the_term(harness: _Harness) -> None:
    review = {"kind": "vague_term", "affected_node_id": NODE, "user_term": LEGACY_TERM, "llm_draft": TERM_TEXT}
    await _compose_turn(
        harness, lambda _state, _id: (_call("request_interpretation_review", review, "ask-1"), _make_llm_response(content="Asked."))
    )


@pytest.mark.parametrize("order", [("vague_term", "llm_prompt_template"), ("llm_prompt_template", "vague_term")], ids=["term", "prompt"])
@pytest.mark.asyncio
async def test_a_term_and_a_prompt_can_be_approved_in_either_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: tuple[str, str]
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", _with_prompt_review_open)
    await _ask_for_the_term(harness)

    approved: list[str] = []
    for kind in (*order, "llm_prompt_template"):
        for card in [card for card in await _load_page(harness) if card.kind.value == kind]:
            assert not await _run_is_open(harness)
            if card.kind is InterpretationKind.VAGUE_TERM:
                assert (await _decide(harness, card.id)).status_code == 200
            else:
                approved.append(card.llm_draft)
                await _approve(harness, card)

    # The last prompt the user approved is the one with the accepted text in it.
    assert TERM_TEXT in approved[-1]
    assert await _run_is_open(harness)
    assert await _load_page(harness) == []


@pytest.mark.asyncio
async def test_a_term_accepted_after_an_approved_prompt_puts_the_prompt_before_the_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", _with_prompt_review_open)
    await _ask_for_the_term(harness)
    cards = {card.kind: card for card in await _load_page(harness)}
    assert set(cards) == {InterpretationKind.LLM_PROMPT_TEMPLATE, InterpretationKind.VAGUE_TERM}
    assert TERM_TEXT not in cards[InterpretationKind.LLM_PROMPT_TEMPLATE].llm_draft
    await _approve(harness, cards[InterpretationKind.LLM_PROMPT_TEMPLATE])
    assert not await _run_is_open(harness)
    [term] = await _pending_cards(harness)
    assert (await _decide(harness, term.id)).status_code == 200

    [card] = await _load_page(harness)
    assert _card_sites([card]) == [PROMPT_SITE]
    assert TERM_TEXT in card.llm_draft
    assert not await _run_is_open(harness)
    await _approve(harness, card)
    assert await _run_is_open(harness)
    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": {"temperature": 0.5}}, "edit-1")
    assert not await _run_is_open(harness)
    await _accept_shield_review(harness)
    assert await _run_is_open(harness)


@pytest.mark.parametrize(
    ("changes", "site", "shown"),
    [({"system_prompt": OTHER_SYSTEM}, PROMPT_SITE, OTHER_SYSTEM), ({"model": "openai/gpt-4o-mini"}, MODEL_SITE, "openai/gpt-4o-mini")],
    ids=["prompt", "model"],
)
@pytest.mark.asyncio
async def test_a_stored_draft_opens_its_card_when_the_page_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any], site: tuple[str, str, InterpretationKind], shown: str
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", _with_options(**changes))
    head = await harness.service.get_current_state(harness.session_id)

    [card] = await _load_page(harness)

    assert _card_sites([card]) == [site]
    assert shown in card.llm_draft
    assert not await _run_is_open(harness)
    assert (await harness.service.get_current_state(harness.session_id)).id == head.id, "looking at a draft writes no version"
    assert [again.id for again in await _load_page(harness)] == [card.id]


@pytest.mark.asyncio
async def test_an_edit_of_another_step_goes_through_and_the_card_stays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", _with_options(system_prompt=OTHER_SYSTEM))

    await _edit(harness, *SOURCE_EDIT, "edit-1")

    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _pending_cards(harness)
    assert _card_sites([card]) == [PROMPT_SITE]
    assert OTHER_SYSTEM in card.llm_draft
    assert not await _run_is_open(harness)
    await _approve(harness, card)
    assert await _run_is_open(harness)


@pytest.mark.asyncio
async def test_a_shield_decision_about_another_way_opens_its_card_and_can_be_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", _with_a_shield_decision_of_another_way)
    [shown] = await _load_page(harness)
    assert _card_sites([shown]) == [SHIELD_SITE]
    assert shown.llm_draft == NO_LLM_TEXT_DRAFT
    assert not await _run_is_open(harness)

    await _edit(harness, *SOURCE_EDIT, "edit-1")

    [card] = await _pending_cards(harness)
    assert _card_sites([card]) == [SHIELD_SITE]
    assert not await _run_is_open(harness)
    accepted = await _decide(harness, card.id)
    assert accepted.status_code == 200, accepted.text
    assert await _run_is_open(harness)
    assert await _load_page(harness) == []


@pytest.mark.asyncio
async def test_a_file_prompt_keeps_its_card_when_the_session_asks_for_no_reviews(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit")
    blob_id = await _upload_prompt_file(harness, b"Is this short? {{ row.text }}")
    await _edit(harness, "wire_blob_inline_ref", {"field_path": f"node:{NODE}.options.prompt_template", "blob_id": str(blob_id)}, "edit-1")
    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _pending_cards(harness)
    await _approve(harness, card)
    async with acquire_compose_context(harness.service, harness.session_id) as context:
        await harness.service.record_session_interpretation_opt_out(
            session_id=harness.session_id, actor="user:alice", session_operation_context=context
        )

    await _store_with_options(harness, system_prompt=OTHER_SYSTEM)

    assert _card_sites(await _load_page(harness)) == [PROMPT_SITE]
    await _edit(harness, *SOURCE_EDIT, "edit-2")
    assert _card_sites(await _pending_cards(harness)) == [PROMPT_SITE]
    assert not await _run_is_open(harness)


def _with_a_gate_decision_on_a_plain_step(state: CompositionState) -> CompositionState:
    """A stored draft: the step was a gate when the user decided, and passes rows on now."""
    model = state.nodes[0]
    row = {
        "id": f"{GATE_CONDITION_AUTHORED_USER_TERM}:plain",
        "kind": "pipeline_decision",
        "user_term": GATE_CONDITION_AUTHORED_USER_TERM,
        "status": "resolved",
        "draft": "Keep the good ones.",
        "event_id": "gate-event",
        "accepted_value": "Keep the good ones.",
        "accepted_artifact_hash": stable_hash("the gate it was"),
        "resolved_prompt_template_hash": None,
    }
    plain = replace(
        model,
        id="plain",
        plugin="passthrough",
        on_success="plain_out",
        options={"schema": {"mode": "observed"}, "interpretation_requirements": [row]},
    )
    return replace(state, nodes=(plain, replace(model, input="plain_out")))


@pytest.mark.asyncio
async def test_a_decision_left_on_a_step_of_another_kind_goes_when_the_step_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", _with_a_gate_decision_on_a_plain_step)
    plain = next(node for node in harness.seed_state.nodes if node.id == "plain")
    with pytest.raises(InterpretationReviewIntegrityError):
        await _run_is_open(harness)
    write = {
        "id": "plain",
        "node_type": "transform",
        "plugin": "passthrough",
        "input": plain.input,
        "on_success": plain.on_success,
        "on_error": plain.on_error,
        "options": {"schema": {"mode": "observed"}},
    }

    await _edit(harness, "upsert_node", write, "edit-1")

    assert not await _run_is_open(harness)
    await _accept_shield_review(harness)
    assert await _run_is_open(harness)
    assert await _load_page(harness) == []


@pytest.mark.asyncio
async def test_a_step_with_a_damaged_approval_is_replaced_in_one_reply_and_can_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The step again under another name, both edits in one reply: its prompt and its model are asked again."""
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", _with_a_damaged_approval)
    step = next(node for node in harness.seed_state.nodes if node.id == NODE)
    left_out = ("interpretation_requirements", "approved_prompt_artifact_hash")
    again = {
        "id": "themes_again",
        "node_type": "transform",
        "plugin": "llm",
        "input": step.input,
        "on_success": step.on_success,
        "on_error": step.on_error,
        "options": {key: value for key, value in deep_thaw(step.options).items() if key not in left_out},
    }
    reply = _make_llm_response(
        tool_calls=[
            {"id": "remove-1", "name": "remove_node", "arguments": {"id": NODE}},
            {"id": "add-1", "name": "upsert_node", "arguments": again},
        ]
    )

    await _compose_turn(harness, lambda _state, _id: (reply, _make_llm_response(content="Done.")))

    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    assert [node.id for node in head.nodes] == ["themes_again"]
    cards = await _load_page(harness)
    assert sorted(_card_sites(cards)) == [
        ("themes_again", "llm_model_choice:themes_again", InterpretationKind.LLM_MODEL_CHOICE),
        ("themes_again", "llm_prompt_template:themes_again", InterpretationKind.LLM_PROMPT_TEMPLATE),
        ("themes_again", SHIELD_SITE[1], InterpretationKind.PIPELINE_DECISION),
    ]
    assert not await _run_is_open(harness)
    for card in cards:
        if card.kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
            await _approve(harness, card)
        else:
            assert (await _decide(harness, card.id)).status_code == 200
    assert await _run_is_open(harness)


@pytest.mark.asyncio
async def test_a_damaged_approval_opens_no_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", _with_a_damaged_approval)

    assert await _load_page(harness) == []

    head = await harness.service.get_current_state(harness.session_id)
    await _compose_turn(harness, lambda _state, _id: (_call(*SOURCE_EDIT, "edit-1"), _make_llm_response(content="Done.")))
    assert (await harness.service.get_current_state(harness.session_id)).id == head.id
