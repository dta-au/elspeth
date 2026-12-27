"""POST /validate with a named version: the newest draft gets its missing cards, an older version is only judged.

A turn that dies after its save leaves a draft with an open review and no card.
The check of the newest draft repairs that: it makes the card, or takes the
decision in a session that asks for no reviews. The reviews of an older version
are not the newest draft's, so nothing is written for them.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient, Response
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import (
    _decided,
    _other_tab_writes,
    _owed,
    _session,
    _stop_asking,
)
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import _open_cards
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import NODE, _Harness

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState
from elspeth.web.execution.routes import create_execution_router
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult
from elspeth.web.sessions.protocol import CompositionStateRecord, StaleComposeStateError

OWED = [(NODE, InterpretationKind.LLM_PROMPT_TEMPLATE)]


class _Judge:
    """Stands in for the execution service: notes which version it was given."""

    def __init__(self) -> None:
        self.judged: list[int] = []

    async def validate_state(self, state: CompositionState, **_scope: Any) -> ValidationResult:
        self.judged.append(state.version)
        readiness = ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[])
        return ValidationResult(is_valid=True, checks=[], errors=[], readiness=readiness)


def _with_an_open_prompt_review(state: CompositionState) -> CompositionState:
    node = state.nodes[0]
    options = deep_thaw(node.options)
    del options["approved_prompt_artifact_hash"]
    [row] = [row for row in options["interpretation_requirements"] if row["kind"] == InterpretationKind.LLM_PROMPT_TEMPLATE.value]
    row.update(status="pending", event_id=None, accepted_value=None, accepted_artifact_hash=None, resolved_prompt_template_hash=None)
    return state.with_node(replace(node, options=options))


async def _two_drafts_without_a_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reviews: bool
) -> tuple[_Harness, _Judge, CompositionStateRecord, CompositionStateRecord]:
    harness = await _session(tmp_path, monkeypatch, seed=_with_an_open_prompt_review)
    judge = _Judge()
    harness.app.state.execution_service = judge
    harness.app.include_router(create_execution_router())
    if not reviews:
        await _stop_asking(harness)
    older = await harness.service.get_current_state(harness.session_id)
    async with acquire_compose_context(harness.service, harness.session_id) as context:
        await _other_tab_writes(harness, context)
    newest = await harness.service.get_current_state(harness.session_id)
    assert newest.version > older.version
    assert await _owed(harness) == OWED
    assert await _open_cards(harness) == []
    return harness, judge, older, newest


async def _validate(harness: _Harness, state_id: UUID) -> Response:
    """The app of the test maps no errors, so an error of the route is raised here."""
    async with AsyncClient(transport=ASGITransport(app=harness.app), base_url="http://test") as client:
        return await client.post(f"/api/sessions/{harness.session_id}/validate", params={"state_id": str(state_id)})


@pytest.mark.asyncio
@pytest.mark.parametrize("reviews", [True, False], ids=["reviews_on", "reviews_off"])
async def test_older_version_is_judged_and_nothing_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reviews: bool) -> None:
    harness, judge, older, newest = await _two_drafts_without_a_card(tmp_path, monkeypatch, reviews=reviews)

    answer = await _validate(harness, older.id)

    assert answer.status_code == 200, answer.text
    assert judge.judged == [older.version]
    assert (await harness.service.get_current_state(harness.session_id)).id == newest.id
    assert await _owed(harness) == OWED
    assert await _open_cards(harness) == []
    assert await _decided(harness) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reviews", [True, False], ids=["reviews_on", "reviews_off"])
async def test_newest_draft_gets_its_card_or_its_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reviews: bool) -> None:
    harness, judge, _older, newest = await _two_drafts_without_a_card(tmp_path, monkeypatch, reviews=reviews)

    answer = await _validate(harness, newest.id)

    assert answer.status_code == 200, answer.text
    assert judge.judged == [newest.version]
    head = await harness.service.get_current_state(harness.session_id)
    cards = [(card["affected_node_id"], card["kind"], card["composition_state_id"]) for card in await _open_cards(harness)]
    if reviews:
        assert head.id == newest.id
        assert cards == [(NODE, InterpretationKind.LLM_PROMPT_TEMPLATE.value, str(newest.id))]
    else:
        assert head.version == newest.version + 1
        assert cards == []
        assert await _owed(harness) == []


@pytest.mark.asyncio
async def test_draft_saved_after_the_comparison_is_not_decided_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness, judge, _older, newest = await _two_drafts_without_a_card(tmp_path, monkeypatch, reviews=False)
    surfacing = harness.app.state.interpretation_surfacing
    repair = surfacing.surface_pending_interpretation_reviews

    async def _another_save_first(*args: Any, **kwargs: Any) -> Any:
        async with acquire_compose_context(harness.service, harness.session_id) as own:
            await _other_tab_writes(harness, own)
        return await repair(*args, **kwargs)

    monkeypatch.setattr(surfacing, "surface_pending_interpretation_reviews", _another_save_first)

    with pytest.raises(StaleComposeStateError):
        await _validate(harness, newest.id)

    assert judge.judged == []
    assert await _decided(harness) == []
    assert await _owed(harness) == OWED
    head = await harness.service.get_current_state(harness.session_id)
    assert (head.version, head.metadata_["name"]) == (newest.version + 1, "Other tab")
