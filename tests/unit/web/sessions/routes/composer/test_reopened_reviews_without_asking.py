"""A session that asks for no reviews, on a draft whose approval is about other content than the step holds.

What the server may decide itself it decides again on the present content, before the turn is judged. The
web identity and the LLM step without a shield wait for the user, as when they come up for the first time.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.unit.web.sessions.routes.composer.test_a_review_of_other_content_opens import (
    OTHER_SYSTEM,
    SOURCE_EDIT,
    _store_with_options,
    _with_a_shield_decision_of_another_way,
    _with_options,
)
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import (
    REPLY,
    Call,
    _decided,
    _message,
    _owed,
    _owed_decisions,
    _session,
    _session_with_a_decision,
    _stop_asking,
)
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import _decide, _open_cards
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import NODE, _Harness
from tests.unit.web.sessions.routes.composer.test_term_cards_and_proposal_lines import _accept_shield_review

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState
from elspeth.web.interpretation_state import (
    PROMPT_SHIELD_USER_TERM,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    approved_prompt_artifact_hash_from_options,
)
from elspeth.web.sessions.converters import state_from_record


def _with_another_system_prompt(state: CompositionState) -> CompositionState:
    """The approved step with other content, and the digest the server stores with it."""
    state = _with_options(system_prompt=OTHER_SYSTEM)(state)
    node = state.nodes[0]
    options = deep_thaw(node.options)
    return state.with_node(
        replace(node, options={**options, "approved_prompt_artifact_hash": approved_prompt_artifact_hash_from_options(options)})
    )


@pytest.mark.parametrize("calls", [(), (SOURCE_EDIT,)], ids=["question_only", "another_step_written"])
@pytest.mark.asyncio
async def test_a_prompt_in_the_step_is_decided_again_on_what_the_step_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: tuple[Call, ...]
) -> None:
    harness = await _session(tmp_path, monkeypatch, seed=_with_another_system_prompt)
    await _stop_asking(harness)
    assert await _owed(harness) != []

    answer = await _message(harness, *calls)

    assert answer.status_code == 200, answer.text
    assert REPLY in answer.json()["message"]["content"]
    if calls:
        await _accept_shield_review(harness)
    assert await _owed(harness) == []
    [(step, kind, draft)] = await _decided(harness)
    assert (step, kind) == (NODE, "llm_prompt_template")
    assert OTHER_SYSTEM in draft
    assert (await _message(harness)).status_code == 200
    assert len(await _decided(harness)) == 1


async def _with_a_web_identity_of_another_address(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Harness:
    harness, write = await _session_with_a_decision(tmp_path, monkeypatch, WEB_SCRAPE_HTTP_IDENTITY_USER_TERM)
    assert (await _message(harness, write)).status_code == 200
    [card] = await _open_cards(harness)
    assert (await _decide(harness, card["id"])).status_code == 200
    head = state_from_record(await harness.service.get_current_state(harness.session_id))
    http: dict[str, Any] = deep_thaw(head.nodes[0].options)["http"]
    await _store_with_options(harness, http={**http, "abuse_contact": "other@example.org"})
    return harness


@pytest.mark.parametrize("term", [WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, PROMPT_SHIELD_USER_TERM])
@pytest.mark.asyncio
async def test_web_identity_and_missing_shield_wait_for_the_user_when_they_open_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, term: str
) -> None:
    if term == PROMPT_SHIELD_USER_TERM:
        harness = await _session(tmp_path, monkeypatch, seed=_with_a_shield_decision_of_another_way)
    else:
        harness = await _with_a_web_identity_of_another_address(tmp_path, monkeypatch)
    await _stop_asking(harness)

    assert (await _message(harness)).status_code == 200
    [card] = await _open_cards(harness)
    assert card["user_term"] == term
    assert (await _message(harness, SOURCE_EDIT)).status_code == 200

    assert await _owed_decisions(harness) == [term]
    assert "pipeline_decision" not in {kind for _step, kind, _draft in await _decided(harness)}
    [card] = await _open_cards(harness)
    assert card["user_term"] == term
    accepted = await _decide(harness, card["id"])
    assert accepted.status_code == 200, accepted.text
    assert await _owed_decisions(harness) == []
    assert (await _message(harness)).status_code == 200
