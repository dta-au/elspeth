"""The advisor's block stays until the advisor clears it.

A review the server decides after "stop asking" is written as a new draft. That
draft carries the block of the draft it was decided on, also where the block is
stored only in the review committed for that draft. Only a CLEAN review lifts it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import update
from tests.helpers.composer_operations import message_body
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _make_llm_response
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import (
    ASK_SHIELD,
    PLAIN,
    REPLY,
    Call,
    _client,
    _message,
    _owed,
    _session,
    _session_with_a_decision,
    _stop_asking,
)
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import GATE, _open_cards, _whole_pipeline
from tests.unit.web.sessions.routes.composer.test_decision_rows_when_a_step_changes_kind_in_a_turn import _accept
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    NODE,
    PROMPT_SITE,
    _Harness,
    _only_pending_proposal,
    _upload_prompt_file,
)
from tests.unit.web.sessions.routes.composer.test_term_cards_and_proposal_lines import _accept_shield_review
from tests.unit.web.sessions.test_routes import _settled_composer_response_async

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.payload_ledger.grants import ShareGrants
from elspeth.web.audit_readiness.service import ReadinessService
from elspeth.web.blobs.prompt_text_routes import create_prompt_text_router
from elspeth.web.composer.advisor_audit import AdvisorCheckpointPassRecord, persist_advisor_checkpoint_pass
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointVerdict
from elspeth.web.composer.state import CompositionState
from elspeth.web.coordination.repository import SessionDerivedCustodyError
from elspeth.web.execution.completion_gates import (
    AdvisorSignoffGateFact,
    CompletionGateFacts,
    merge_completion_gates,
    parse_completion_gates,
)
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.interpretation_state import PROMPT_SHIELD_USER_TERM, interpretation_sites
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import chat_messages_table
from elspeth.web.sessions.pending_interpretation import _SessionPendingInterpretationPlanner
from elspeth.web.shareable_reviews.service import CompositionNotRunnableError, ShareableReviewService
from elspeth.web.shareable_reviews.signer import ShareTokenSigner

CASES = ["flagged", "unavailable"]
DESCRIBE = ("set_metadata", {"patch": {"description": "Rates every row."}})
# A clean review counts only in a turn that also checked the pipeline.
CHECK = ("preview_pipeline", {})


class _Advisor:
    """The advisor of one session; it says CLEAN until ``answer`` is changed."""

    def __init__(self, harness: _Harness) -> None:
        self.answer = "clean"
        self._harness = harness
        self._clean = harness.composer._advisor_checkpoint._run_advisor_checkpoint

    async def __call__(self, **kwargs: Any) -> AdvisorCheckpointVerdict:
        if self.answer == "clean" or kwargs["phase"] != "end":
            return await self._clean(**kwargs)
        binding = (await _clean_advisor_checkpoint(**kwargs)).publication_binding
        flagged = self.answer == "flagged"
        verdict = (
            AdvisorCheckpointVerdict(
                ok=True,
                blocking=True,
                findings_text="The rating has no scale.",
                publication_verdict="WITHHOLD",
                publication_binding=binding,
            )
            if flagged
            else AdvisorCheckpointVerdict(ok=False, blocking=False, findings_text="No answer.", failure_class="unavailable")
        )
        await persist_advisor_checkpoint_pass(
            sessions=self._harness.service,
            session_id=kwargs["session_id"],
            session_operation_context=kwargs["session_operation_context"],
            record=AdvisorCheckpointPassRecord.from_findings(
                phase="end",
                pass_index=kwargs.get("pass_index", 1),
                verdict=self.answer,
                source="model",
                findings_text=verdict.findings_text,
                provider_attempts=1,
                first_attempt_schema_valid=True if flagged else None,
                first_attempt_accepted=True if flagged else None,
                format_reprompt_sent=False,
                step_ids_offered=0 if flagged else None,
                step_ids_kept=0 if flagged else None,
                note_present=False if flagged else None,
                url_redactions=0 if flagged else None,
                publication_verdict="WITHHOLD" if flagged else None,
                publication_binding=binding if flagged else None,
            ),
        )
        return verdict


async def _ask_only(harness: _Harness) -> None:
    """A message to which the LLM only ever replies, however often it is asked again."""
    head = await harness.service.get_current_state(harness.session_id)
    harness.provider.load(*[_make_llm_response(content=REPLY) for _ in range(12)])
    async with _client(harness) as client:
        answer = await _settled_composer_response_async(
            client,
            harness.app,
            path=f"/api/sessions/{harness.session_id}/messages",
            body=message_body("is this right?", state_id=str(head.id), operation_id=str(uuid4())),
        )
    assert answer.status_code == 200, answer.text


async def _block(harness: _Harness) -> AdvisorSignoffGateFact | None:
    head = await harness.service.get_current_state(harness.session_id)
    facts = parse_completion_gates(head.composer_meta)
    return None if facts is None else facts.advisor_signoff


async def _plain_prompt(_harness: _Harness) -> Call:
    return PLAIN


async def _blocked_with_an_open_card(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    mode: str = "auto_commit",
    change: Callable[[_Harness], Awaitable[Call | tuple[Call, ...]]] = _plain_prompt,
) -> tuple[_Harness, _Advisor, AdvisorSignoffGateFact]:
    """A draft with an open card, then a message that changes nothing and ends in a block."""
    harness = await _session(tmp_path, monkeypatch, mode)
    advisor = _Advisor(harness)
    monkeypatch.setattr(harness.composer._advisor_checkpoint, "_run_advisor_checkpoint", advisor)
    assert (await _message(harness, await change(harness))).status_code == 200
    for proposal in await harness.service.list_composition_proposals(harness.session_id, status="pending"):
        assert (await _accept(harness, proposal)).status_code == 200
    await _accept_shield_review(harness, PROMPT_SITE)
    before = await harness.service.get_current_state(harness.session_id)
    advisor.answer = answer
    await _ask_only(harness)
    advisor.answer = "clean"
    head = await harness.service.get_current_state(harness.session_id)
    assert head.id == before.id
    assert head.review_projection is not None, "the block has to live only in the review of this draft"
    assert parse_completion_gates(head.review_projection.stored.composer_meta) in (None, CompletionGateFacts(advisor_signoff=None))
    block = await _block(harness)
    assert block is not None
    return harness, advisor, block


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", CASES)
@pytest.mark.parametrize("reviews", ["off", "on"])
async def test_block_stays_when_the_provider_fails_after_the_cards_were_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, reviews: str
) -> None:
    harness, _advisor, block = await _blocked_with_an_open_card(tmp_path, monkeypatch, answer)
    if reviews == "off":
        await _stop_asking(harness)
    before = await _owed(harness)
    assert before

    assert (await _message(harness, RuntimeError("provider down"))).status_code != 200

    assert await _owed(harness) == before
    history = await harness.service.get_state_versions(harness.session_id)
    assert bool(interpretation_sites(state_from_record(history[-1]))) is (reviews == "on")
    assert await _block(harness) == block


async def _settle_card_outside_turn(harness: _Harness) -> None:
    head = await harness.service.get_current_state(harness.session_id)

    async with acquire_compose_context(harness.service, harness.session_id) as context:
        await harness.app.state.interpretation_surfacing.surface_pending_interpretation_reviews(
            state_from_record(head),
            session_id=str(harness.session_id),
            current_state_id=str(head.id),
            session_operation_context=context,
        )

    assert (await harness.service.get_current_state(harness.session_id)).version > head.version
    assert await _owed(harness) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", CASES)
async def test_block_stays_when_a_missing_card_is_settled_outside_a_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    harness, _advisor, block = await _blocked_with_an_open_card(tmp_path, monkeypatch, answer)
    await _stop_asking(harness)
    await _settle_card_outside_turn(harness)
    assert await _block(harness) == block


@pytest.mark.asyncio
async def test_writer_refuses_a_decision_that_drops_the_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness, _advisor, block = await _blocked_with_an_open_card(tmp_path, monkeypatch, "flagged")
    await _stop_asking(harness)
    head = await harness.service.get_current_state(harness.session_id)
    assert head.review_projection is not None
    stored_meta = head.review_projection.stored.composer_meta
    plan = _SessionPendingInterpretationPlanner.plan
    dropped: list[None] = []

    def _plan_with_the_stored_row_only(*args: Any, **kwargs: Any) -> Any:
        decision = plan(*args, **kwargs)
        appended = decision.appended_state
        assert appended is not None
        dropped.append(None)
        return replace(decision, appended_state=replace(appended, data=replace(appended.data, composer_meta=stored_meta)))

    monkeypatch.setattr(_SessionPendingInterpretationPlanner, "plan", staticmethod(_plan_with_the_stored_row_only))
    async with acquire_compose_context(harness.service, harness.session_id) as context:
        with pytest.raises(SessionDerivedCustodyError):
            await harness.app.state.interpretation_surfacing.surface_pending_interpretation_reviews(
                state_from_record(head),
                session_id=str(harness.session_id),
                current_state_id=str(head.id),
                session_operation_context=context,
            )

    assert dropped
    assert (await harness.service.get_current_state(harness.session_id)).id == head.id
    assert await _block(harness) == block


async def _accept_prompt_card(harness: _Harness, card_id: str) -> Any:
    path = f"/api/sessions/{harness.session_id}/interpretations/{card_id}"
    async with _client(harness) as client:
        shown = (await client.get(f"{path}/prompt")).json()
        return await client.post(f"{path}/resolve", json={"choice": "accepted_as_drafted", "reviewed_anchor": shown["anchor"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", CASES)
async def test_block_stays_when_the_user_accepts_the_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    harness, _advisor, block = await _blocked_with_an_open_card(tmp_path, monkeypatch, answer)
    [card] = await _open_cards(harness)
    accepted = await _accept_prompt_card(harness, card["id"])

    assert accepted.status_code == 200, accepted.text
    assert await _owed(harness) == []
    assert await _block(harness) == block


@pytest.mark.asyncio
@pytest.mark.parametrize("reviews", ["off", "on"])
@pytest.mark.parametrize("tool", ["set_metadata", "set_pipeline"])
async def test_block_stays_when_the_user_accepts_a_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, reviews: str
) -> None:
    harness, advisor, _was = await _blocked_with_an_open_card(tmp_path, monkeypatch, "flagged", "explicit_approve")
    if reviews == "off":
        await _stop_asking(harness)
    advisor.answer = "flagged"
    state = state_from_record(await harness.service.get_current_state(harness.session_id))
    assert (await _message(harness, DESCRIBE if tool == "set_metadata" else _whole_pipeline(state, GATE))).status_code == 200
    before = await harness.service.get_current_state(harness.session_id)
    block = await _block(harness)
    assert block is not None

    accepted = await _accept(harness, await _only_pending_proposal(harness, tool))

    assert accepted.status_code == 200, accepted.text
    assert (await harness.service.get_current_state(harness.session_id)).version > before.version
    assert await _block(harness) == block


PROMPT_FILE = "Rate this row from a file: {{ row.text }}"


async def _prompt_from_a_file(harness: _Harness) -> tuple[Call, ...]:
    """The step reads its prompt from a file and has no other prompt text, which the editor would not show."""
    blob_id = await _upload_prompt_file(harness, PROMPT_FILE.encode())
    return (
        ("patch_node_options", {"node_id": NODE, "patch": {"system_prompt": None}}),
        ("wire_blob_inline_ref", {"field_path": f"node:{NODE}.options.prompt_template", "blob_id": str(blob_id)}),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("card_open", [True, False], ids=["card_open", "approved_before"])
async def test_block_stays_when_the_user_saves_the_prompt_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, card_open: bool) -> None:
    harness, _advisor, block = await _blocked_with_an_open_card(tmp_path, monkeypatch, "flagged", change=_prompt_from_a_file)
    harness.app.state.blob_service = harness.blob_service
    harness.app.include_router(create_prompt_text_router())
    [card] = await _open_cards(harness)
    if not card_open:
        assert (await _accept_prompt_card(harness, card["id"])).status_code == 200
    before = await harness.service.get_current_state(harness.session_id)
    head = state_from_record(before)
    [node] = [node for node in head.nodes if node.id == NODE]
    blob_id = node.options["prompt_template"]["blob_ref"]

    async with _client(harness) as client:
        saved = await client.put(
            f"/api/sessions/{harness.session_id}/blobs/{blob_id}/prompt-text",
            json={
                "content": f"{PROMPT_FILE} Be brief.",
                "expected_sha256": sha256(PROMPT_FILE.encode()).hexdigest(),
                "node_id": NODE,
                "field_path": "prompt_template",
            },
        )

    assert saved.status_code == 200, saved.text
    assert (await harness.service.get_current_state(harness.session_id)).version == before.version + 2
    assert await _owed(harness) == []
    assert await _block(harness) == block


@pytest.mark.asyncio
async def test_objection_beside_a_card_names_only_the_review_that_still_waits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The answer of a withheld reply stands on the draft whose other reviews this turn has settled."""
    harness, write = await _session_with_a_decision(tmp_path, monkeypatch, PROMPT_SHIELD_USER_TERM)
    advisor = _Advisor(harness)
    monkeypatch.setattr(harness.composer._advisor_checkpoint, "_run_advisor_checkpoint", advisor)
    await _stop_asking(harness)
    advisor.answer = "flagged"

    answer = await _message(harness, write, PLAIN, ASK_SHIELD)

    assert answer.status_code == 200, answer.text
    assert await _block(harness) is not None
    assert await _owed(harness) == [(NODE, InterpretationKind.PIPELINE_DECISION)]
    [waiting] = answer.json()["state"]["validation_errors"]
    assert PROMPT_SHIELD_USER_TERM in waiting["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", CASES)
async def test_clean_review_lifts_the_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    harness, _advisor, _was = await _blocked_with_an_open_card(tmp_path, monkeypatch, answer)
    await _stop_asking(harness)

    assert (await _message(harness, CHECK)).status_code == 200

    assert await _owed(harness) == []
    assert await _block(harness) is None


@pytest.mark.asyncio
async def test_review_that_lifted_the_block_counts_for_the_next_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stored row can still hold the block that the review of that same draft has lifted."""
    harness, advisor, _was = await _blocked_with_an_open_card(tmp_path, monkeypatch, "unavailable")
    advisor.answer = "unavailable"
    assert (await _message(harness, DESCRIBE)).status_code == 200
    advisor.answer = "clean"
    assert (await _message(harness, CHECK)).status_code == 200
    head = await harness.service.get_current_state(harness.session_id)
    assert head.review_projection is not None
    stored = parse_completion_gates(head.review_projection.stored.composer_meta)
    assert stored is not None and stored.advisor_signoff is not None
    assert await _block(harness) is None
    assert await _owed(harness) != []
    await _stop_asking(harness)

    assert (await _message(harness, RuntimeError("provider down"))).status_code != 200

    assert (await harness.service.get_current_state(harness.session_id)).id == head.id
    assert await _owed(harness) != []
    decided = (await harness.service.get_state_versions(harness.session_id))[-1]
    assert decided.derived_from_state_id == head.id
    assert not interpretation_sites(state_from_record(decided))
    gates = parse_completion_gates(decided.composer_meta)
    assert gates is None or gates.advisor_signoff is None
    assert await _block(harness) is None


class _RealPreflight:
    """Validates as the execution service does: preflight, then the stored block."""

    def __init__(self, harness: _Harness) -> None:
        self._harness = harness

    async def validate_state(self, state: CompositionState, *, completion_gates: CompletionGateFacts | None, **_: Any) -> ValidationResult:
        verdict = self._harness.composer._preflight.runtime_preflight(state, "alice", str(self._harness.session_id))
        assert verdict.is_valid, verdict.errors
        return merge_completion_gates(verdict, completion_gates, state)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", CASES)
async def test_blocked_draft_is_not_shared_for_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    harness, _advisor, block_before = await _blocked_with_an_open_card(tmp_path, monkeypatch, answer)
    await _stop_asking(harness)
    before = await harness.service.get_current_state(harness.session_id)
    assert (await _message(harness, RuntimeError("provider down"))).status_code != 200
    assert (await harness.service.get_current_state(harness.session_id)).id == before.id
    assert await _block(harness) == block_before
    # Settle the still-open card outside the failed turn so the only
    # obstacle to sharing is the advisor's block, as the real preflight checks.
    await _settle_card_outside_turn(harness)
    assert await _block(harness) == block_before
    settings = harness.app.state.settings
    sharing = ShareableReviewService(
        session_service=harness.service,
        execution_service=_RealPreflight(harness),
        readiness_service=MagicMock(spec=ReadinessService),
        signer=MagicMock(spec=ShareTokenSigner),
        settings=settings,
        sessions_db_engine=harness.service._engine,
        session_operation_authority=harness.service.session_operation_authority,
        grants=MagicMock(spec=ShareGrants),
        telemetry=harness.app.state.sessions_telemetry,
        blob_service=harness.blob_service,
    )

    async with acquire_compose_context(harness.service, harness.session_id) as context:
        with pytest.raises(CompositionNotRunnableError) as refusal:
            await sharing.mark_ready_for_review(
                session_id=harness.session_id, user_id="alice", username="alice", session_operation_context=context
            )

    assert refusal.value.reason == "completion_not_ready"


@pytest.mark.asyncio
async def test_damaged_review_of_the_draft_refuses_the_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness, _advisor, _was = await _blocked_with_an_open_card(tmp_path, monkeypatch, "flagged")
    await _stop_asking(harness)
    head = await harness.service.get_current_state(harness.session_id)
    review = head.review_projection.review.to_envelope()
    with harness.service._engine.begin() as connection:
        damaged = connection.execute(
            update(chat_messages_table)
            .where(chat_messages_table.c.tool_calls[0]["_kind"].as_string() == review["_kind"])
            .values(tool_calls=[{**review, "review": {**review["review"], "content_hash": "0" * 64}}])
        )
    assert damaged.rowcount == 1

    async with acquire_compose_context(harness.service, harness.session_id) as context:
        with pytest.raises(AuditIntegrityError):
            await harness.app.state.interpretation_surfacing.surface_pending_interpretation_reviews(
                state_from_record(head),
                session_id=str(harness.session_id),
                current_state_id=str(head.id),
                session_operation_context=context,
            )

    assert await harness.service.list_interpretation_events(harness.session_id, status="pending") != []
