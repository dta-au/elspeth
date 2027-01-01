"""A term card closes with its term, and a proposal names what it changes; through real compose turns."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.unit.web.composer._helpers import _make_llm_response
from tests.unit.web.composer.test_prompt_patch_reviews import _approved_state
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    NODE,
    OTHER_MODEL,
    SHIELD_SITE,
    _accept,
    _call,
    _card_sites,
    _compose_turn,
    _Harness,
    _harness,
    _last_tool_payload,
    _pending_cards,
)

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState, NodeSpec
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    approved_prompt_artifact_hash_from_options,
    prompt_review_anchor_hash_from_options,
)
from elspeth.web.sessions import pending_interpretation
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


async def _accept_shield_review(harness: _Harness, *alongside: tuple[str, str, InterpretationKind]) -> None:
    cards = await _pending_cards(harness)
    assert sorted(_card_sites(cards)) == sorted([SHIELD_SITE, *alongside])
    [shield] = [card for card in cards if card.kind is InterpretationKind.PIPELINE_DECISION]
    accepted = await _decide(harness, shield.id)
    assert accepted.status_code == 200, accepted.text
    assert sorted(_card_sites(await _pending_cards(harness))) == sorted(alongside)


async def _gate_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, *, decided: bool) -> _Harness:
    harness = await _harness(tmp_path, monkeypatch, mode, seed=_only_source_and_output)
    await _write(harness, ("upsert_node", DECIDED_GATE))
    if decided:
        [card] = await _pending_cards(harness)
        response = await _decide(harness, card.id)
        assert response.status_code == 200, response.text
        assert await _pending_cards(harness) == []
    return harness


def _open_term(_state: CompositionState) -> CompositionState:
    """The approved structured prompt; its paths are the ones the harness prepared."""
    state = _approved_state(structured=True)
    node = state.nodes[0]
    options = deep_thaw(node.options)
    options["prompt_template_parts"] = [
        {"kind": "text", "text": "Classify "},
        {"kind": "interpretation_ref", "requirement_id": TERM_ID},
        {"kind": "text", "text": " for {{ row.text }}."},
    ]
    for row in options["interpretation_requirements"]:
        if row["id"] == TERM:
            row["id"] = TERM_ID
    review = next(row for row in options["interpretation_requirements"] if row["kind"] == "llm_prompt_template")
    review["resolved_prompt_template_hash"] = prompt_review_anchor_hash_from_options(options)
    options["approved_prompt_artifact_hash"] = approved_prompt_artifact_hash_from_options(options)
    return _state.with_node(replace(node, options=options))


def _term_row(draft: str) -> dict[str, str]:
    return {"kind": "vague_term", "user_term": TERM, "draft": draft}


def _reopen_term() -> Write:
    """The prompt gets other words around the same term, so the term is open with a new definition."""
    return (
        "patch_node_options",
        {
            "node_id": NODE,
            "patch": {
                "prompt_template": "Sort by pending interpretation for {{ row.text }}.",
                "prompt_template_parts": [
                    {"kind": "text", "text": "Sort by "},
                    {"kind": "interpretation_ref", "requirement_id": TERM_ID},
                    {"kind": "text", "text": " for {{ row.text }}."},
                ],
                "interpretation_requirements": [_term_row("sales categories")],
            },
        },
    )


def _drop_term() -> Write:
    return (
        "patch_node_options",
        {
            "node_id": NODE,
            "patch": {
                "prompt_template": "Classify {{ row.text }}.",
                "prompt_template_parts": None,
                "interpretation_requirements": [],
            },
        },
    )


async def _term_cards(harness: _Harness) -> list[str]:
    return [card.user_term for card in await _pending_cards(harness) if card.kind.value == "vague_term"]


@pytest.mark.asyncio
async def test_card_is_closed_when_its_term_left_the_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_open_term)
    await _write(harness, _reopen_term())
    assert await _term_cards(harness) == [TERM]

    await _write(harness, _drop_term())

    assert await _term_cards(harness) == []


@pytest.mark.asyncio
async def test_card_stays_while_its_term_stands_in_the_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_open_term)
    await _write(harness, _reopen_term())

    await _write(harness, ("patch_node_options", {"node_id": NODE, "patch": {"model": OTHER_MODEL}}))

    assert await _term_cards(harness) == [TERM]


@pytest.mark.asyncio
async def test_card_left_from_an_earlier_draft_closes_with_the_next_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_open_term)
    await _write(harness, _reopen_term())
    with monkeypatch.context() as earlier_rule:
        earlier_rule.setattr(pending_interpretation, "_vague_term_placeholders", lambda *_args, **_kwargs: [object()])
        await _write(harness, _drop_term())
    assert await _term_cards(harness) == [TERM]

    await _write(harness, ("patch_node_options", {"node_id": NODE, "patch": {"model": OTHER_MODEL}}))

    assert await _term_cards(harness) == []


def _whole(gate: dict[str, Any]) -> Callable[[CompositionState], Write]:
    def write(state: CompositionState) -> Write:
        source, output = state.sources["source"], state.outputs[0]
        pipeline = {
            "sources": {
                "source": {
                    "plugin": source.plugin,
                    "on_success": source.on_success,
                    "options": deep_thaw(source.options),
                    "on_validation_failure": source.on_validation_failure,
                }
            },
            "nodes": [gate],
            "edges": [],
            "outputs": [
                {
                    "sink_name": output.name,
                    "plugin": output.plugin,
                    "options": {**deep_thaw(output.options), **FILE_POLICY},
                    "on_write_failure": output.on_write_failure,
                }
            ],
            "metadata": {"name": "Scores", "description": ""},
        }
        return "set_pipeline", pipeline

    return write


async def _proposed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Callable[[CompositionState], Write]) -> str:
    """The sentence beside Accept for one write on a session whose gate decision is accepted."""
    harness = await _gate_session(tmp_path, monkeypatch, "explicit_approve", decided=True)
    name, arguments = build(state_from_record(await harness.service.get_current_state(harness.session_id)))
    await _turn(harness, (name, arguments))
    [proposal] = await harness.service.list_composition_proposals(harness.session_id, status="pending")
    assert proposal.tool_name == name
    return proposal.summary


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda _state: ("upsert_node", {**GATE, "condition": LOWER}), id="upsert_node"),
        pytest.param(_whole({**GATE, "condition": LOWER}), id="set_pipeline"),
    ],
)
async def test_proposal_names_the_condition_before_and_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Callable[[CompositionState], Write]
) -> None:
    summary = await _proposed(tmp_path, monkeypatch, build)

    assert UPPER in summary
    assert LOWER in summary


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda _state: ("upsert_node", {**GATE, "routes": {"true": "discard", "false": "main"}}), id="upsert_node"),
        pytest.param(_whole({**GATE, "routes": {"true": "discard", "false": "main"}}), id="set_pipeline"),
        pytest.param(
            lambda _state: ("upsert_edge", {"id": "e", "from_node": "g", "to_node": "main", "edge_type": "route_false"}), id="upsert_edge"
        ),
    ],
)
async def test_proposal_names_a_changed_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Callable[[CompositionState], Write]
) -> None:
    summary = await _proposed(tmp_path, monkeypatch, build)

    assert "discard" in summary
    assert "main" in summary


BARRIER: dict[str, Any] = {
    "id": "j",
    "node_type": "coalesce",
    "input": "x2",
    "policy": "require_all",
    "merge": "union",
    "on_success": "main",
}


def _two_sources_and_a_barrier(state: CompositionState) -> CompositionState:
    source = state.sources["source"]
    empty = dict.fromkeys(("plugin", "on_error", "condition", "routes", "fork_to"))
    barrier = NodeSpec(**empty, **BARRIER, options={}, branches={"2": "x2", "10": "x10"})
    return replace(state, sources={"source": source, "extra": replace(source, on_success="main")}, nodes=(barrier,))


def _sources_turned(state: CompositionState) -> Write:
    name, pipeline = _whole(GATE)(state)
    [source] = pipeline["sources"].values()
    return name, {**pipeline, "sources": {"extra": {**source, "on_success": "main"}, "source": source}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("build", "line"),
    [
        pytest.param(
            lambda _state: ("upsert_node", {**BARRIER, "branches": {"10": "x10", "2": "x2"}}),
            'Node "j", branches: {"2": "x2", "10": "x10"} becomes {"10": "x10", "2": "x2"}.',
            id="branches",
        ),
        pytest.param(_sources_turned, 'Order of the sources: ["source", "extra"] becomes ["extra", "source"].', id="sources"),
    ],
)
async def test_a_changed_order_is_still_named_when_the_page_reads_the_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Callable[[CompositionState], Write], line: str
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "explicit_approve", seed=_two_sources_and_a_barrier)
    await _turn(harness, build(state_from_record(await harness.service.get_current_state(harness.session_id))))

    async with AsyncClient(transport=ASGITransport(app=harness.app), base_url="http://test") as client:
        response = await client.get(f"/api/sessions/{harness.session_id}/proposals", params={"status": "pending"})
    assert response.status_code == 200, response.text
    [proposal] = response.json()
    assert line in proposal["summary"].split("\n")


@pytest.mark.asyncio
async def test_proposal_without_a_routing_change_keeps_its_sentence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    summary = await _proposed(
        tmp_path, monkeypatch, lambda _state: ("patch_output_options", {"sink_name": "main", "patch": {"delimiter": ";", **FILE_POLICY}})
    )

    assert summary == 'Update options for output "main".'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("build", "sentence"),
    [
        pytest.param(lambda _state: ("upsert_node", {**GATE, "condition": LOWER}), "Apply composer tool upsert_node.", id="upsert_node"),
        pytest.param(
            _whole({**GATE, "condition": LOWER}),
            "Replace the pipeline with 1 input, 1 processing node, and 1 output.",
            id="set_pipeline",
        ),
    ],
)
async def test_the_model_gets_the_sentence_and_the_user_the_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Callable[[CompositionState], Write], sentence: str
) -> None:
    harness = await _gate_session(tmp_path, monkeypatch, "explicit_approve", decided=True)
    name, arguments = build(state_from_record(await harness.service.get_current_state(harness.session_id)))
    told: list[dict[str, Any]] = []

    def _finish(messages: list[dict[str, Any]]) -> Any:
        told.append(_last_tool_payload(messages))
        return _make_llm_response(content="Done.")

    await _compose_turn(harness, lambda _state, _id: (_call(name, arguments, "edit-last"), _finish), "Edit it")

    [proposal] = await harness.service.list_composition_proposals(harness.session_id, status="pending")
    assert [payload["data"]["summary"] for payload in told] == [sentence]
    first, *changes = proposal.summary.split("\n")
    assert first == sentence
    assert f'Node "g", condition: "{UPPER}" becomes "{LOWER}".' in changes
