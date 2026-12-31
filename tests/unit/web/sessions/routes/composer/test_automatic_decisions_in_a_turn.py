"""A session that asks for no reviews: what the server decides itself, the turn goes on from.

After "stop asking" the server settles a review the moment it would have made
a card for it, and writes that as a new draft. The turn that caused it is still
running, so it goes on from that draft: its text, its next write and its last
save all stand on it. A draft that somebody else wrote meanwhile is not taken
over; the turn then ends as stale and that draft stays.

Every turn runs the real composer behind ``POST /messages``; only the provider
and the advisor's verdict are scripted.
"""

from __future__ import annotations

import ast
import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.helpers.composer_operations import current_head_state_id, message_body, recompose_body, running_operation_async
from tests.helpers.session_fences import acquire_compose_context
from tests.helpers.tree_gate import iter_gate_sources
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _make_llm_response
from tests.unit.web.composer.test_row_union_authority_hashing import _node as _row_union
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import (
    DECIDED_GATE,
    ROW,
    _decide,
    _only_source_and_output,
    _open_cards,
    _scrape,
)
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    NODE,
    OTHER_MODEL,
    PROMPT_SITE,
    SHIELD_SITE,
    _accept,
    _card_sites,
    _Harness,
    _harness,
    _only_pending_proposal,
    _TurnHarness,
)
from tests.unit.web.sessions.routes.composer.test_term_cards_and_proposal_lines import _accept_shield_review
from tests.unit.web.sessions.test_routes import _settled_composer_response_async

from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationKind, InterpretationSurfaceOrigin
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.web.composer import interpretation_surfacing
from elspeth.web.composer.advisor_audit import AdvisorCheckpointPassRecord, persist_advisor_checkpoint_pass
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointVerdict
from elspeth.web.composer.state import CompositionState
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.repository import SessionOperationConflictError
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    PROMPT_SHIELD_USER_TERM,
    RAW_HTML_CLEANUP_USER_TERM,
    REGISTERED_PIPELINE_DECISION_USER_TERMS,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    interpretation_sites,
)
from elspeth.web.sessions import prompt_file_review
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.current_state import current_state_id, publish_state
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    CompositionStateRecord,
    PendingInterpretationCreationResult,
    StaleComposeStateError,
)

Call = tuple[str, dict[str, Any]]
# What a session that asks for no reviews settles without the user. A new kind
# or decision has to be placed here by a person before it can be settled so.
SETTLED_WITHOUT_THE_USER = {
    (InterpretationKind.VAGUE_TERM, ""): True,
    (InterpretationKind.INVENTED_SOURCE, ""): True,
    (InterpretationKind.LLM_MODEL_CHOICE, ""): True,
    (InterpretationKind.SOURCE_DATA_CONTRACT, ""): True,
    (InterpretationKind.LLM_PROMPT_TEMPLATE, "written into the step"): True,
    (InterpretationKind.LLM_PROMPT_TEMPLATE, "read from a file"): False,
    (InterpretationKind.PIPELINE_DECISION, GATE_CONDITION_AUTHORED_USER_TERM): True,
    (InterpretationKind.PIPELINE_DECISION, RAW_HTML_CLEANUP_USER_TERM): True,
    (InterpretationKind.PIPELINE_DECISION, WEB_SCRAPE_HTTP_IDENTITY_USER_TERM): False,
    (InterpretationKind.PIPELINE_DECISION, PROMPT_SHIELD_USER_TERM): False,
}
SURFACERS = (
    "surface_reviews_on_held_draft",
    "surface_pending_interpretation_reviews_for_state",
    "surface_pending_interpretation_reviews",
    "settle_automatic_decisions",
    "_auto_surface_prompt_template_reviews",
    "_auto_surface_prompt_template_reviews_for_state",
    "_surface_pending_interpretation_reviews_under_writer",
)
REPLY = "The step judges each row."
DRAFT = "modern, useful, engaging, and clear for the public."
PLAIN: Call = ("patch_node_options", {"node_id": NODE, "patch": {"prompt_template": "Rate this row: {{ row.text }}"}})
PLAIN_SECOND: Call = ("patch_node_options", {"node_id": "second", "patch": {"prompt_template": "Look again: {{ row.text }}"}})
VAGUE: Call = (
    "patch_node_options",
    {
        "node_id": NODE,
        "patch": {
            "prompt_template": f"Rate how cool ({DRAFT}) this row is: {{{{ row.text }}}}",
            "prompt_template_parts": [
                {"kind": "text", "text": "Rate how cool ("},
                {"kind": "interpretation_ref", "requirement_id": f"cool:{NODE}"},
                {"kind": "text", "text": ") this row is: {{ row.text }}"},
            ],
            "interpretation_requirements": [{"kind": "vague_term", "user_term": "cool", "draft": DRAFT}],
        },
    },
)
ASK: Call = ("request_interpretation_review", {"affected_node_id": NODE, "kind": "vague_term", "user_term": "cool"})
ASK_SHIELD: Call = (
    "request_interpretation_review",
    {"affected_node_id": NODE, "kind": "pipeline_decision", "user_term": PROMPT_SHIELD_USER_TERM},
)
RENAME: Call = ("set_metadata", {"patch": {"name": "Rated rows"}})


async def _session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str = "auto_commit",
    during_review: Callable[[_Harness, SessionOperationContext], Awaitable[Any]] | None = None,
    seed: Callable[[CompositionState], CompositionState] | None = None,
    *,
    rows: bytes | None = None,
) -> _Harness:
    harness = await (
        _harness(tmp_path, monkeypatch, mode, rows=rows) if seed is None else _harness(tmp_path, monkeypatch, mode, seed=seed, rows=rows)
    )
    _install_advisor(harness, monkeypatch, during_review)
    return harness


def _install_advisor(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    during_review: Callable[[_Harness, SessionOperationContext], Awaitable[Any]] | None = None,
) -> None:

    async def _advisor_with_its_record(**kwargs: Any) -> AdvisorCheckpointVerdict:
        """Says CLEAN and stores the pass, which the end of a turn looks up."""
        verdict = await _clean_advisor_checkpoint(**kwargs)
        at_end = kwargs["phase"] == "end"
        if at_end and during_review is not None:
            await during_review(harness, kwargs["session_operation_context"])
        await persist_advisor_checkpoint_pass(
            sessions=harness.service,
            session_id=kwargs["session_id"],
            session_operation_context=kwargs["session_operation_context"],
            record=AdvisorCheckpointPassRecord.from_findings(
                phase=kwargs["phase"],
                pass_index=kwargs.get("pass_index", 1),
                verdict="clean",
                source="model",
                findings_text=verdict.findings_text,
                provider_attempts=1,
                first_attempt_schema_valid=True,
                first_attempt_accepted=True,
                format_reprompt_sent=False,
                step_ids_offered=0,
                step_ids_kept=0,
                note_present=False,
                url_redactions=0,
                publication_verdict="ADMIT" if at_end else None,
                publication_binding=verdict.publication_binding if at_end else None,
            ),
        )
        return verdict

    monkeypatch.setattr(harness.composer._advisor_checkpoint, "_run_advisor_checkpoint", _advisor_with_its_record)
    harness.app.state.composer_service = harness.composer


def _client(harness: _TurnHarness) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=harness.app, raise_app_exceptions=False), base_url="http://test")


async def _stop_asking(harness: _Harness) -> None:
    async with _client(harness) as client:
        answer = await client.post(f"/api/sessions/{harness.session_id}/interpretations/opt_out", json={})
    assert answer.status_code == 200, answer.text


async def _message(harness: _Harness, *answers: Call | tuple[Call, ...] | Exception) -> Any:
    """One user message; each item is one answer of the LLM, whose calls succeed, then comes its reply."""

    def _reply(messages: list[dict[str, Any]]) -> Any:
        for told in [message["content"] for message in messages if message["role"] == "tool"]:
            assert json.loads(told)["success"] is True, told
        return _make_llm_response(content=REPLY)

    def _answer(answer: Any) -> Any:
        if isinstance(answer, Exception):

            def _fail(_messages: list[dict[str, Any]]) -> Any:
                raise answer

            return _fail
        calls = answer if isinstance(answer[0], tuple) else (answer,)
        return _make_llm_response(tool_calls=[{"id": f"call-{uuid4()}", "name": name, "arguments": arguments} for name, arguments in calls])

    harness.provider.load(*(_answer(answer) for answer in answers), _reply)
    head = await harness.service.get_current_state(harness.session_id)
    async with _client(harness) as client:
        answer = await _settled_composer_response_async(
            client,
            harness.app,
            path=f"/api/sessions/{harness.session_id}/messages",
            body=message_body("rate the rows", state_id=str(head.id), operation_id=str(uuid4())),
        )
    if answer.status_code == 200:
        # The page sends its next message on the draft it was told of last.
        told = answer.json()["state"]
        after = await harness.service.get_current_state(harness.session_id)
        assert (told["id"] if told is not None else str(head.id)) == str(after.id), "the page does not know the draft"
    return answer


async def _owed(harness: _Harness) -> list[tuple[str, InterpretationKind]]:
    head = await harness.service.get_current_state(harness.session_id)
    return [(site.component_id, site.kind) for site in interpretation_sites(state_from_record(head))]


async def _decided(harness: _Harness) -> list[tuple[str, str, str]]:
    """Every decision the server took itself, by step, kind and draft."""
    events = await harness.service.list_interpretation_events(harness.session_id)
    return sorted(
        (event.affected_node_id, event.kind.value, event.llm_draft)
        for event in events
        if event.choice is InterpretationChoice.OPTED_OUT and event.kind is not None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("calls", [(VAGUE, ASK), (VAGUE,), (PLAIN,)], ids=["term_asked_for", "term_not_asked_for", "plain_prompt"])
async def test_change_in_a_session_without_reviews_is_settled_and_the_turn_ends_well(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: tuple[Call, ...]
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    await _stop_asking(harness)

    answer = await _message(harness, *calls)

    assert answer.status_code == 200, answer.text
    assert REPLY in answer.json()["message"]["content"]
    assert "cannot run" not in answer.json()["message"]["content"]
    await _accept_shield_review(harness)
    assert await _owed(harness) == []
    decided = await _decided(harness)
    assert decided
    assert len(decided) == len(set(decided)), "a decision was taken twice"

    assert (await _message(harness)).status_code == 200
    assert await _decided(harness) == decided


@pytest.mark.asyncio
async def test_open_cards_are_settled_when_the_user_only_asks_something_after_switching_reviews_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    assert (await _message(harness, PLAIN)).status_code == 200
    await _accept_shield_review(harness, PROMPT_SITE)
    assert await _owed(harness) != []
    await _stop_asking(harness)

    answer = await _message(harness)

    assert answer.status_code == 200, answer.text
    assert await _owed(harness) == []
    assert (await _message(harness)).status_code == 200


async def _session_with_a_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, term: str) -> tuple[_Harness, Call]:
    """A session, and the write with which the LLM asks for the decision ``term``."""
    if term != PROMPT_SHIELD_USER_TERM:
        harness = await _session(tmp_path, monkeypatch, seed=_only_source_and_output)
        step = DECIDED_GATE if term == GATE_CONDITION_AUTHORED_USER_TERM else _scrape("ops@example.org", row=True)
        return harness, ("upsert_node", step)
    harness = await _session(tmp_path, monkeypatch)
    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    [node] = [node for node in head.nodes if node.id == NODE]
    stored = deep_thaw(node.options)["interpretation_requirements"]
    rows = [{key: row[key] for key in ("kind", "user_term", "draft")} for row in stored]
    patch = {"interpretation_requirements": [*rows, {**ROW, "user_term": term, "draft": "The source is trusted."}]}
    return harness, ("patch_node_options", {"node_id": NODE, "patch": patch})


async def _owed_decisions(harness: _Harness) -> list[str]:
    head = await harness.service.get_current_state(harness.session_id)
    sites = interpretation_sites(state_from_record(head))
    return [site.user_term for site in sites if site.kind is InterpretationKind.PIPELINE_DECISION]


def test_every_kind_and_every_registered_decision_has_its_place() -> None:
    assert {kind for kind, _case in SETTLED_WITHOUT_THE_USER} == set(InterpretationKind)
    decisions = {case for kind, case in SETTLED_WITHOUT_THE_USER if kind is InterpretationKind.PIPELINE_DECISION}
    assert decisions == REGISTERED_PIPELINE_DECISION_USER_TERMS


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "case"), SETTLED_WITHOUT_THE_USER, ids=lambda value: str(value).replace(" ", "_"))
async def test_only_what_is_placed_so_is_settled_without_the_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: InterpretationKind, case: str
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    head = await harness.service.get_current_state(harness.session_id)
    monkeypatch.setattr(prompt_file_review, "node_binds_prompt_file", lambda _state, _node_id: case == "read from a file")

    settled = prompt_file_review.review_follows_opt_out(head, node_id=NODE, kind=kind, user_term=case)

    assert settled is SETTLED_WITHOUT_THE_USER[kind, case]
    if kind is InterpretationKind.PIPELINE_DECISION:
        assert not prompt_file_review.review_follows_opt_out(head, node_id=NODE, kind=kind, user_term="a new decision")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "case"), [place for place in SETTLED_WITHOUT_THE_USER if place[0] is not InterpretationKind.LLM_PROMPT_TEMPLATE]
)
async def test_other_reviews_of_a_step_do_not_depend_on_where_its_prompt_is_read_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: InterpretationKind, case: str
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    head = await harness.service.get_current_state(harness.session_id)
    monkeypatch.setattr(prompt_file_review, "node_binds_prompt_file", lambda _state, _node_id: True)

    settled = prompt_file_review.review_follows_opt_out(head, node_id=NODE, kind=kind, user_term=case)

    assert settled is SETTLED_WITHOUT_THE_USER[kind, case]


@pytest.mark.asyncio
@pytest.mark.parametrize("card_open", [True, False], ids=["card_open_before", "asked_for_first_now"])
async def test_card_that_stays_and_reviews_that_are_settled_meet_in_one_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, card_open: bool
) -> None:
    harness, write = await _session_with_a_decision(tmp_path, monkeypatch, PROMPT_SHIELD_USER_TERM)
    if card_open:
        assert (await _message(harness, write)).status_code == 200
        await _stop_asking(harness)
        answer = await _message(harness, PLAIN, ASK_SHIELD)
    else:
        await _stop_asking(harness)
        answer = await _message(harness, write, PLAIN, ASK_SHIELD)

    assert answer.status_code == 200, answer.text
    assert REPLY in answer.json()["message"]["content"]
    assert await _owed(harness) == [(NODE, InterpretationKind.PIPELINE_DECISION)]
    [card] = await _open_cards(harness)
    assert card["user_term"] == PROMPT_SHIELD_USER_TERM
    assert "llm_prompt_template" in {kind for _step, kind, _draft in await _decided(harness)}
    [waiting] = answer.json()["state"]["validation_errors"]
    assert PROMPT_SHIELD_USER_TERM in waiting["message"]
    assert (await _decide(harness, card["id"])).status_code == 200
    assert await _owed(harness) == []
    assert (await _message(harness)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("card_open", [True, False], ids=["card_open_before", "asked_for_afterwards"])
@pytest.mark.parametrize("term", [WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, PROMPT_SHIELD_USER_TERM])
async def test_web_identity_and_missing_shield_wait_for_the_user_also_with_reviews_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, term: str, card_open: bool
) -> None:
    harness, write = await _session_with_a_decision(tmp_path, monkeypatch, term)
    if card_open:
        assert (await _message(harness, write)).status_code == 200
        assert [card["user_term"] for card in await _open_cards(harness)] == [term]
        await _stop_asking(harness)
        answer = await _message(harness)
    else:
        await _stop_asking(harness)
        answer = await _message(harness, write)

    assert answer.status_code == 200, answer.text
    assert await _owed_decisions(harness) == [term]
    [card] = await _open_cards(harness)
    assert card["user_term"] == term
    assert (await _message(harness, RENAME)).status_code == 200
    assert [(card["id"], card["user_term"]) for card in await _open_cards(harness)] == [(card["id"], term)]
    assert "pipeline_decision" not in {kind for _step, kind, _draft in await _decided(harness)}

    accepted = await _decide(harness, card["id"])

    assert accepted.status_code == 200, accepted.text
    assert await _owed(harness) == []
    assert (await _message(harness)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("card_open", [True, False], ids=["card_open_before", "asked_for_afterwards"])
async def test_gate_condition_is_settled_with_reviews_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, card_open: bool) -> None:
    harness, write = await _session_with_a_decision(tmp_path, monkeypatch, GATE_CONDITION_AUTHORED_USER_TERM)
    if card_open:
        assert (await _message(harness, write)).status_code == 200
        assert len(await _open_cards(harness)) == 1
        await _stop_asking(harness)
        answer = await _message(harness)
    else:
        await _stop_asking(harness)
        answer = await _message(harness, write)

    assert answer.status_code == 200, answer.text
    assert await _owed(harness) == []
    assert await _open_cards(harness) == []
    assert [step for step, _kind, _draft in await _decided(harness)] == [DECIDED_GATE["id"]]


@pytest.mark.asyncio
async def test_reviews_that_are_on_still_wait_for_the_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)

    answer = await _message(harness, VAGUE, ASK)

    assert answer.status_code == 200, answer.text
    assert await _owed(harness) != []
    assert await _decided(harness) == []


@pytest.mark.asyncio
async def test_reviews_that_are_on_get_their_card_after_the_draft_was_judged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cards_while_judged: list[int] = []

    async def _count_cards(harness: _Harness, _context: SessionOperationContext) -> None:
        cards_while_judged.append(len(await harness.service.list_interpretation_events(harness.session_id)))

    harness = await _session(tmp_path, monkeypatch, during_review=_count_cards)

    assert (await _message(harness, PLAIN)).status_code == 200

    assert cards_while_judged == [0]
    assert _card_sites(await harness.service.list_interpretation_events(harness.session_id)) == [PROMPT_SITE, SHIELD_SITE]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edit",
    [RENAME, ("patch_node_options", {"node_id": NODE, "patch": {"temperature": 0.25}})],
    ids=["another_part", "the_same_step"],
)
async def test_change_made_together_with_the_request_is_not_lost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: Call) -> None:
    harness = await _session(tmp_path, monkeypatch)
    await _stop_asking(harness)

    answer = await _message(harness, VAGUE, (edit, ASK))

    assert answer.status_code == 200, answer.text
    assert "cannot run" not in answer.json()["message"]["content"]
    await _accept_shield_review(harness)
    assert await _owed(harness) == []
    head = await harness.service.get_current_state(harness.session_id)
    [node] = [node for node in state_from_record(head).nodes if node.id == NODE]
    if edit is RENAME:
        assert head.metadata_["name"] == "Rated rows"
    else:
        assert node.options["temperature"] == 0.25
    assert DRAFT in node.options["prompt_template"]


def _with_three_branches(state: CompositionState) -> CompositionState:
    [step] = state.nodes
    fork = replace(
        step,
        id="split_rows",
        node_type="gate",
        plugin=None,
        options={},
        on_success=None,
        condition="True",
        routes={"true": "fork", "false": "fork"},
        fork_to=("a", "b", "c"),
    )
    arms = tuple(
        replace(
            step, id=f"pass_{name}", input=name, on_success=f"{name}_in", plugin="passthrough", options={"schema": {"mode": "observed"}}
        )
        for name in ("a", "b", "c")
    )
    return replace(state, nodes=(fork, *arms, _row_union("abc"), replace(step, input="union_out")))


@pytest.mark.asyncio
async def test_turn_saves_branch_order_alongside_a_review_of_another_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_with_three_branches)
    await _stop_asking(harness)
    reorder: Call = (
        "upsert_node",
        {
            "id": "union",
            "node_type": "row_union",
            "input": "a_in",
            "on_success": "union_out",
            "branches": {"a": "a_in", "c": "c_in", "b": "b_in"},
            "timeout_seconds": 30.0,
        },
    )

    answer = await _message(harness, VAGUE, (reorder, ASK))

    assert answer.status_code == 200, answer.text
    assert (NODE, "vague_term", DRAFT) in await _decided(harness)
    head = await harness.service.get_current_state(harness.session_id)
    [node] = [step for step in state_from_record(head).nodes if step.id == "union"]
    assert type(node.branches) is MappingProxyType
    assert list(node.branches.items()) == [("a", "a_in"), ("c", "c_in"), ("b", "b_in")]


@pytest.mark.asyncio
async def test_last_answer_of_a_spent_turn_stands_on_the_decided_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    await _stop_asking(harness)
    monkeypatch.setattr(harness.composer, "_max_composition_turns", 1)

    answer = await _message(harness, PLAIN)

    assert answer.status_code == 200, answer.text
    assert "cannot run" not in answer.json()["message"]["content"]
    await _accept_shield_review(harness)
    assert await _owed(harness) == []


def _with_a_lost_source_file(state: CompositionState) -> CompositionState:
    source = state.sources["source"]
    return state.with_source(replace(source, options={**deep_thaw(source.options), "blob_ref": str(uuid4())}))


@pytest.mark.asyncio
async def test_turn_that_ends_at_an_unreadable_source_stands_on_the_decided_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_with_a_lost_source_file)
    await _stop_asking(harness)

    answer = await _message(harness, (PLAIN, ("preview_pipeline", {})))

    assert answer.status_code == 200, answer.text
    assert "could not be verified as ready" in answer.json()["message"]["content"]
    await _accept_shield_review(harness)
    assert await _owed(harness) == []
    assert (await _message(harness)).status_code == 200


@pytest.mark.asyncio
async def test_abandoned_change_returns_to_the_decided_start_of_the_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    assert (await _message(harness, PLAIN)).status_code == 200
    await _accept_shield_review(harness, PROMPT_SITE)
    assert await _owed(harness) != []
    await _stop_asking(harness)

    answer = await _message(
        harness, RENAME, ("handoff_to_user", {"action": "reset_to_turn_start", "message": "I left the name as it was."})
    )

    assert answer.status_code == 200, answer.text
    head = await harness.service.get_current_state(harness.session_id)
    assert head.metadata_["name"] != "Rated rows"
    assert await _owed(harness) == []


@pytest.mark.asyncio
async def test_change_decided_within_the_turn_can_still_be_abandoned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    assert (await _message(harness, ("set_metadata", {"patch": {"description": "Review rows"}}))).status_code == 200
    await _accept_shield_review(harness)
    await _stop_asking(harness)
    before = await harness.service.get_current_state(harness.session_id)

    answer = await _message(
        harness, VAGUE, ASK, ("handoff_to_user", {"action": "reset_to_turn_start", "message": "I left the step as it was."})
    )

    assert answer.status_code == 200, answer.text
    assert "I left the step as it was." in answer.json()["message"]["content"]
    head = await harness.service.get_current_state(harness.session_id)
    assert state_from_record(head).nodes == state_from_record(before).nodes


@pytest.mark.asyncio
async def test_proposal_made_after_switching_reviews_off_can_be_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch, "explicit_approve")
    assert (await _message(harness, PLAIN)).status_code == 200
    proposal = await _only_pending_proposal(harness, "patch_node_options")
    assert (await _accept(harness, proposal.id)).status_code == 200
    await _accept_shield_review(harness, PROMPT_SITE)
    assert await _owed(harness) != []
    await _stop_asking(harness)

    answer = await _message(harness, RENAME)

    assert answer.status_code == 200, answer.text
    assert await _owed(harness) == []
    accepted = await _accept(harness, (await _only_pending_proposal(harness, "set_metadata")).id)
    assert accepted.status_code == 200, accepted.text
    head = await harness.service.get_current_state(harness.session_id)
    assert head.metadata_["name"] == "Rated rows"
    assert await _owed(harness) == []


@pytest.mark.asyncio
async def test_provider_failure_after_the_open_cards_were_settled_is_reported_as_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    assert (await _message(harness, PLAIN)).status_code == 200
    await _accept_shield_review(harness, PROMPT_SITE)
    failed_before = await _message(harness, RuntimeError("provider down"))
    await _stop_asking(harness)
    before = await _owed(harness)
    assert before

    failed = await _message(harness, RuntimeError("provider down"))

    assert failed.status_code == failed_before.status_code != 200
    assert "audit_integrity_error" not in failed.text
    assert await _owed(harness) == before
    decision = (await harness.service.get_state_versions(harness.session_id))[-1]
    assert not interpretation_sites(state_from_record(decision))
    assert (await _message(harness)).status_code == 200
    assert await _owed(harness) == []


def _calls_that_drop_the_draft() -> list[str]:
    """The callers of a surfacer that do not take what it returns."""
    root = Path(prompt_file_review.__file__).parents[1]
    found = []
    for parsed in iter_gate_sources(root):
        for statement in ast.walk(parsed.tree):
            if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Await)):
                continue
            call = statement.value.value
            if not isinstance(call, ast.Call):
                continue
            name = call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id if isinstance(call.func, ast.Name) else ""
            if name in SURFACERS:
                found.append(f"{parsed.path.relative_to(root)}:{name}")
    return found


def test_only_routes_that_hold_no_draft_drop_what_a_surfacer_returns() -> None:
    for name in SURFACERS:
        assert name in vars(interpretation_surfacing) or name in vars(interpretation_surfacing.InterpretationSurfacing)
    # The validate route surfaces a missing card in two arms, the revert route
    # repairs the state it has just written; neither goes on with a draft.
    assert _calls_that_drop_the_draft() == [
        "execution/routes.py:surface_pending_interpretation_reviews",
        "execution/routes.py:surface_pending_interpretation_reviews",
        "sessions/routes/composer/state.py:surface_pending_interpretation_reviews_for_state",
    ]


def _with_a_second_llm_step(state: CompositionState) -> CompositionState:
    [first] = state.nodes
    options = {
        key: value
        for key, value in deep_thaw(first.options).items()
        if key not in ("interpretation_requirements", "approved_prompt_artifact_hash")
    }
    return replace(state, nodes=(replace(first, on_success="rated"), replace(first, id="second", input="rated", options=options)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seed", "calls"),
    [
        pytest.param(None, (VAGUE,), id="two_reviews_of_one_step"),
        pytest.param(_with_a_second_llm_step, (PLAIN, PLAIN_SECOND), id="two_steps_with_a_prompt"),
    ],
)
async def test_every_decision_names_the_draft_it_was_taken_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seed: Callable[[CompositionState], CompositionState] | None,
    calls: tuple[Call, ...],
) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=seed)
    await _stop_asking(harness)

    assert (await _message(harness, *calls)).status_code == 200

    events = await harness.service.list_interpretation_events(harness.session_id)
    named = [event.composition_state_id for event in events if event.choice is InterpretationChoice.OPTED_OUT and event.kind is not None]
    assert len(named) > 1
    assert len(set(named)) == len(named), "two decisions name the same draft"
    head = await harness.service.get_current_state(harness.session_id)
    assert head.id not in named


@pytest.mark.asyncio
@pytest.mark.parametrize(("end", "retry"), [("stop", False), ("stop", True), ("lease", False)], ids=["stop", "stop_retry", "lease"])
async def test_turn_ends_between_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: Literal["stop", "lease"], retry: bool
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    service = harness.service
    sid = harness.session_id
    model: Call = ("patch_node_options", {"node_id": NODE, "patch": {"model": OTHER_MODEL}})
    assert (await _message(harness, (VAGUE, model))).status_code == 200
    [shield] = [card for card in await _open_cards(harness) if card["kind"] == "pipeline_decision"]
    assert (shield["affected_node_id"], shield["user_term"]) == (NODE, PROMPT_SHIELD_USER_TERM)
    assert (await _decide(harness, shield["id"])).status_code == 200
    cards = await _open_cards(harness)
    assert sorted(card["kind"] for card in cards) == ["llm_model_choice", "llm_prompt_template", "vague_term"]
    await _stop_asking(harness)
    base = await service.get_current_state(sid)
    earlier_users = [message.id for message in await service.get_messages(sid) if message.role == "user"]
    calls = harness.provider.calls
    create = service.create_pending_interpretation_event
    committed = asyncio.Event()
    refused: list[FenceLossReason] = []

    async def _between_decisions(**kwargs: Any) -> PendingInterpretationCreationResult:
        if not committed.is_set():
            first = await create(**kwargs)
            assert first.produced_state is not None
            committed.set()
            if end == "stop":
                await asyncio.Event().wait()  # The worker cancels this task on the user's request.
            return first
        context: SessionOperationContext = kwargs["session_operation_context"]
        await service._run_sync(service.session_operation_authority.release, context)
        async with acquire_compose_context(service, sid) as other:
            assert other.fence.operation_epoch > context.fence.operation_epoch
        try:
            return await create(**kwargs)
        except SessionOperationFenceLost as exc:
            refused.append(exc.reason)
            raise

    async with _client(harness) as client:
        with patch.object(service, "create_pending_interpretation_event", _between_decisions):
            async with running_operation_async(
                client, harness.app, path=f"/api/sessions/{sid}/messages", body=message_body("Check these rows", state_id=base.id)
            ) as operation:
                await asyncio.wait_for(committed.wait(), timeout=30)
                if end == "stop":
                    stopped = await client.post(f"{operation.poll_path}/cancel")
                    assert stopped.status_code in (200, 202), stopped.text
                await operation.drive
                terminal = await client.get(operation.poll_path)
        assert terminal.status_code == 200, terminal.text
        outcome = terminal.json()
        assert outcome["status"] == "failed"
        if end == "stop":
            assert outcome["error"]["http_status"] == 499
            assert outcome["error"]["error_type"] == "request_cancelled"
            assert outcome["error"]["failure_code"] == "request_cancelled"
        else:
            assert outcome["error"]["http_status"] == 503
            assert refused == [FenceLossReason.STALE_EPOCH]
        assert harness.provider.calls == calls
        users = [message for message in await service.get_messages(sid) if message.role == "user"]
        assert [message.id for message in users[:-1]] == earlier_users
        user = users[-1]
        assert user.content == "Check these rows"
        assert user.composition_state_id == base.id
        head = await current_head_state_id(client, sid)
        await _assert_decision_history(harness, base, cards, count=1)
        assert head == str(base.id)

        if retry:
            harness.provider.load(_make_llm_response(content=REPLY))
            answer = await _settled_composer_response_async(
                client, harness.app, path=f"/api/sessions/{sid}/recompose", body=recompose_body(user.id, state_id=head)
            )
            assert answer.status_code == 200, answer.text
            assert [m.id for m in await service.get_messages(sid) if m.role == "user"] == [*earlier_users, user.id]
        else:
            assert (await _message(harness)).status_code == 200
    assert harness.provider.calls == calls + 1, "the settled term must not trigger repair on the new draft"
    await _assert_decision_history(harness, base, cards, count=4)


async def _assert_decision_history(harness: _Harness, base: CompositionStateRecord, cards: list[dict[str, Any]], *, count: int) -> None:
    service, sid = harness.service, harness.session_id
    drafts = [draft for draft in await service.get_state_versions(sid) if draft.version >= base.version]
    assert len(drafts) == count + 1
    assert drafts[0].id == base.id
    assert (base if count == 1 else drafts[-1]).id == (await service.get_current_state(sid)).id
    events = await service.list_interpretation_events(sid)
    original_ids = {card["id"] for card in cards}
    [marker] = [event for event in events if event.kind is None]
    assert marker.choice is InterpretationChoice.OPTED_OUT
    assert marker.composition_state_id is None
    [shield] = [event for event in events if event.choice is InterpretationChoice.ACCEPTED_AS_DRAFTED]
    assert _card_sites([shield]) == [SHIELD_SITE]
    decisions = [event for event in events if event.id not in (marker.id, shield.id) and str(event.id) not in original_ids]
    assert len(decisions) == count
    # The first turn made one decision and stopped. The next starts over on
    # the same base and must decide every open question on its own branch.
    remaining = {card["kind"]: card for card in cards}
    before = base
    for index, (after, event) in enumerate(zip(drafts[1:], decisions, strict=True)):
        if index == 1:
            before = base
            remaining = {card["kind"]: card for card in cards}
        assert event.composition_state_id == before.id
        assert event.choice is InterpretationChoice.OPTED_OUT
        if before.id == base.id:
            assert event.kind is InterpretationKind.LLM_PROMPT_TEMPLATE
        assert after.derived_from_state_id == before.id
        assert event.kind is not None
        card = remaining.pop(event.kind.value)
        assert event.llm_draft == card["llm_draft"]
        assert (event.affected_node_id, event.user_term, event.accepted_value) == (NODE, card["user_term"], card["llm_draft"])
        assert sorted(site.kind.value for site in interpretation_sites(state_from_record(after))) == sorted(remaining)
        before = after
    expected_open = original_ids if count == 1 else set()
    assert sorted(card["id"] for card in await _open_cards(harness)) == sorted(expected_open)
    assert {str(event.id) for event in events if event.choice is InterpretationChoice.SUPERSEDED} == original_ids - expected_open


@pytest.mark.asyncio
async def test_no_decision_is_written_on_a_draft_that_is_not_the_newest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    assert (await _message(harness, PLAIN)).status_code == 200
    await _stop_asking(harness)
    held = await harness.service.get_current_state(harness.session_id)
    async with acquire_compose_context(harness.service, harness.session_id) as context:
        await _other_tab_writes(harness, context)
        head = await harness.service.get_current_state(harness.session_id)

        with pytest.raises(StaleComposeStateError):
            await interpretation_surfacing.surface_pending_interpretation_reviews_for_state(
                state_from_record(held),
                sessions_service=harness.service,
                session_id=str(harness.session_id),
                current_state_id=str(held.id),
                surface_origin=InterpretationSurfaceOrigin.STATE_REVERT,
                model_identifier=None,
                model_version=None,
                provider=None,
                composer_skill_hash=None,
                session_operation_context=context,
            )

    assert await _decided(harness) == []
    assert (await harness.service.get_current_state(harness.session_id)).id == head.id


@pytest.mark.asyncio
async def test_other_tab_cannot_write_while_the_turn_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refused: list[str] = []

    async def _write_with_a_hold_of_its_own(harness: _Harness, _turn: SessionOperationContext) -> None:
        with pytest.raises(SessionOperationConflictError) as refusal:
            async with acquire_compose_context(harness.service, harness.session_id) as own:
                await _other_tab_writes(harness, own)
        refused.append(type(refusal.value).__name__)

    harness = await _session(tmp_path, monkeypatch, during_review=_write_with_a_hold_of_its_own)
    await _stop_asking(harness)

    answer = await _message(harness, PLAIN)

    assert answer.status_code == 200, answer.text
    assert refused
    assert (await harness.service.get_current_state(harness.session_id)).metadata_["name"] != "Other tab"


async def _other_tab_writes(harness: _Harness, context: SessionOperationContext) -> UUID:
    # Preserve the review site on the held draft. Changing only the name
    # isolates stale-state refusal from a missing review requirement.
    with harness.service._engine.connect() as conn:
        working_id = conn.scalar(select(current_state_id(str(harness.session_id), context)))
    [head] = [record for record in await harness.service.get_state_versions(harness.session_id) if str(record.id) == working_id]
    saved = await harness.service.save_composition_state(
        harness.session_id,
        CompositionStateData(
            sources=head.sources,
            nodes=head.nodes,
            edges=head.edges,
            outputs=head.outputs,
            metadata_={**head.metadata_, "name": "Other tab"},
            is_valid=False,
        ),
        provenance="session_seed",
        session_operation_context=context,
    )
    # This race injector borrows the held lease to get past admission. Model
    # the competing writer's publication too, since the turn's own saves are
    # private until its reply. The test above checks real admission separately.
    with harness.service._engine.begin() as conn:
        publish_state(conn, str(harness.session_id), str(saved.id))
    return saved.id


@pytest.mark.asyncio
@pytest.mark.parametrize("calls", [(PLAIN,), (VAGUE, ASK)], ids=["at_the_end_of_the_turn", "in_the_request"])
@pytest.mark.parametrize("reviews", ["off", "on"])
async def test_draft_another_tab_wrote_before_the_decision_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: tuple[Call, ...], reviews: str
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    if reviews == "off":
        await _stop_asking(harness)
    persist = harness.service.persist_compose_turn_async
    written: list[UUID] = []

    async def _then_the_other_tab(**kwargs: Any) -> Any:
        outcome = await persist(**kwargs)
        if not written:
            written.append(await _other_tab_writes(harness, kwargs["session_operation_context"]))
        return outcome

    monkeypatch.setattr(harness.service, "persist_compose_turn_async", _then_the_other_tab)

    answer = await _message(harness, *calls)

    assert answer.status_code == 409, answer.text
    assert "stale_compose_state" in answer.text
    assert [(await harness.service.get_current_state(harness.session_id)).id] == written
    assert await _decided(harness) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reviews", ["off", "on"])
async def test_draft_another_tab_wrote_after_the_decision_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reviews: str) -> None:
    harness = await _session(tmp_path, monkeypatch, during_review=_other_tab_writes)
    if reviews == "off":
        await _stop_asking(harness)

    answer = await _message(harness, PLAIN)

    assert answer.status_code == 409, answer.text
    assert "stale_compose_state" in answer.text
    assert (await harness.service.get_current_state(harness.session_id)).metadata_["name"] == "Other tab"
