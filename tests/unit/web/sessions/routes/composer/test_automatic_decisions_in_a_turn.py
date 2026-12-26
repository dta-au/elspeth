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

import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.helpers.composer_operations import message_body
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _make_llm_response
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    NODE,
    _accept,
    _Harness,
    _harness,
    _only_pending_proposal,
)
from tests.unit.web.sessions.test_routes import _settled_composer_response_async

from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationKind
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.web.composer.advisor_audit import AdvisorCheckpointPassRecord, persist_advisor_checkpoint_pass
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointVerdict
from elspeth.web.composer.state import CompositionState
from elspeth.web.interpretation_state import interpretation_sites
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import CompositionStateData

Call = tuple[str, dict[str, Any]]
REPLY = "The step judges each row."
DRAFT = "modern, useful, engaging, and clear for the public."
PLAIN: Call = ("patch_node_options", {"node_id": NODE, "patch": {"prompt_template": "Rate this row: {{ row.text }}"}})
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
RENAME: Call = ("set_metadata", {"patch": {"name": "Rated rows"}})


async def _session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str = "auto_commit",
    during_review: Callable[[_Harness, SessionOperationContext], Awaitable[None]] | None = None,
    seed: Callable[[CompositionState], CompositionState] | None = None,
) -> _Harness:
    harness = await (_harness(tmp_path, monkeypatch, mode) if seed is None else _harness(tmp_path, monkeypatch, mode, seed=seed))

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
    return harness


def _client(harness: _Harness) -> AsyncClient:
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
    assert await _owed(harness) != []
    await _stop_asking(harness)

    answer = await _message(harness)

    assert answer.status_code == 200, answer.text
    assert await _owed(harness) == []
    assert (await _message(harness)).status_code == 200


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
    assert len(await harness.service.list_interpretation_events(harness.session_id)) == 1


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
    assert await _owed(harness) == []
    head = await harness.service.get_current_state(harness.session_id)
    [node] = [node for node in state_from_record(head).nodes if node.id == NODE]
    if edit is RENAME:
        assert head.metadata_["name"] == "Rated rows"
    else:
        assert node.options["temperature"] == 0.25
    assert DRAFT in node.options["prompt_template"]


@pytest.mark.asyncio
async def test_last_answer_of_a_spent_turn_stands_on_the_decided_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    await _stop_asking(harness)
    monkeypatch.setattr(harness.composer, "_max_composition_turns", 1)

    answer = await _message(harness, PLAIN)

    assert answer.status_code == 200, answer.text
    assert "cannot run" not in answer.json()["message"]["content"]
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
    assert await _owed(harness) == []
    assert (await _message(harness)).status_code == 200


@pytest.mark.asyncio
async def test_abandoned_change_returns_to_the_decided_start_of_the_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    assert (await _message(harness, PLAIN)).status_code == 200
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
    failed_before = await _message(harness, RuntimeError("provider down"))
    await _stop_asking(harness)

    failed = await _message(harness, RuntimeError("provider down"))

    assert failed.status_code == failed_before.status_code != 200
    assert "audit_integrity_error" not in failed.text
    assert await _owed(harness) == []
    assert (await _message(harness)).status_code == 200


async def _other_tab_writes(harness: _Harness, context: SessionOperationContext) -> None:
    head = await harness.service.get_current_state(harness.session_id)
    await harness.service.save_composition_state(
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
    written: list[None] = []

    async def _then_the_other_tab(**kwargs: Any) -> Any:
        outcome = await persist(**kwargs)
        if not written:
            written.append(await _other_tab_writes(harness, kwargs["session_operation_context"]))
        return outcome

    monkeypatch.setattr(harness.service, "persist_compose_turn_async", _then_the_other_tab)

    answer = await _message(harness, *calls)

    assert answer.status_code == 409, answer.text
    assert "stale_compose_state" in answer.text
    assert (await harness.service.get_current_state(harness.session_id)).metadata_["name"] == "Other tab"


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
