"""A stored shield decision follows the inputs shown on the card, through edit, revert and run admission."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from elspeth.web.composer.state import CompositionState
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, PROMPT_SHIELD_USER_TERM, _open_decision_row
from elspeth.web.secrets.wiring_policy import SecretWiringRuleSettings
from elspeth.web.sessions.converters import state_from_record
from tests.integration.web.test_a_reopened_prompt_review_holds_the_run import NODE, PLAIN, _app, _Session, _session
from tests.integration.web.test_secret_reference_scope_routes import _settings
from tests.unit.web.composer.test_shield_decision_counts_every_branch import _fork, _join, _open_shield, _queue, _renamed_source, _step

SHIELD_REF = "AZURE_CONTENT_SAFETY_KEY"


async def _current(session: _Session) -> CompositionState:
    return state_from_record(await session.app.state.session_service.get_current_state(UUID(session.session_id)))


def _with_inputs(base: CompositionState, change: str) -> CompositionState:
    [node] = base.nodes
    rows = [*node.options[INTERPRETATION_REQUIREMENTS_KEY], _open_decision_row(NODE, PROMPT_SHIELD_USER_TERM)]
    model = replace(node, options={**node.options, INTERPRETATION_REQUIREMENTS_KEY: rows})
    if change == "order":
        join = replace(_join("join", "coalesce", {"left": "left_out", "right": "right_out"}), merge="union")
        return replace(
            base,
            nodes=(
                _fork("split", "rows", "left", "right"),
                _step("left_step", "pass", "left", "left_out"),
                _step("right_step", "pass", "right", "right_out"),
                join,
                replace(model, input="join"),
            ),
        )
    first, pool, _ = _queue(sources=("direct",), step="shield" if change == "option" else "pass").nodes
    if change == "option":
        options = {
            **first.options,
            "endpoint": "https://matrix.cognitiveservices.azure.com",
            "fields": "all",
            "api_key": {"secret_ref": SHIELD_REF},
        }
        first = replace(first, options=options)
    return replace(
        base,
        nodes=(first, pool, replace(model, input="pool")),
        sources={**base.sources, "direct": replace(base.sources["source"], on_success="pool")},
    )


def _changed(state: CompositionState, change: str) -> CompositionState:
    if change == "order":
        join = state.nodes[-2]
        assert isinstance(join.branches, Mapping)
        return state.with_node(replace(join, branches=dict(reversed(tuple(join.branches.items())))))
    if change == "option":
        return _open_shield(state)
    if change == "add":
        return state.with_named_source("more", state.sources["direct"])
    assert change == "rename"
    return _renamed_source(state)


def _facts(card: dict[str, Any]) -> set[tuple[str, str | None, str]]:
    assert card["user_term"] == PROMPT_SHIELD_USER_TERM
    assert card["decision"]["shown_by_value"] is True
    return {(fact["name"], fact["label"], fact["value"]) for fact in card["decision"]["facts"]}


async def _revert(session: _Session, target: UUID) -> None:
    status, response = await session.request("POST", "/state/revert", json={"operation_id": str(uuid4()), "state_id": str(target)})
    assert status == 200, response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "shown"),
    [
        ("rename", ("source_before", "pool", "other")),
        ("add", ("source_before", "pool", "more")),
        ("order", ("branch_order", "join", '"right", then "left" (fed by "right_step", then "left_step")')),
        ("option", ("step_before", "azure_prompt_shield", "first_step")),
    ],
)
async def test_changed_inputs_reopen_the_card_until_the_user_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, shown: tuple[str, str, str]
) -> None:
    work = tmp_path / "work"
    settings = _settings(work)
    plugins: tuple[str, ...] = ("transform:passthrough",)
    if change == "option":
        monkeypatch.setenv(SHIELD_REF, "fixture-shield-material")
        rule = SecretWiringRuleSettings(secret=SHIELD_REF, component_type="transform", plugin="azure_prompt_shield", option_key="api_key")
        settings = settings.model_copy(
            update={"server_secret_allowlist": (*settings.server_secret_allowlist, SHIELD_REF), "secret_wiring_allowlist": (rule,)}
        )
        plugins = (*plugins, "transform:azure_prompt_shield")
    async with _app(work, monkeypatch, settings=settings.model_copy(update={"plugin_allowlist": plugins})) as (app, client, headers):
        session = await _session(app, client, headers)
        await session.store(work, PLAIN)
        seed = _with_inputs(await _current(session), change)
        assert not seed.validate().errors
        await session.save(seed)
        _, cards = await session.load_page()
        [original] = [card for card in cards if card["kind"] == "pipeline_decision"]
        assert shown not in _facts(original)
        for card in cards:
            await session.approve(card)
        fitting = await app.state.session_service.get_current_state(UUID(session.session_id))
        accepted = state_from_record(fitting)
        assert (await session.load_page())[0]["is_valid"] is True

        # A stored version still carries the earlier answer. Opening the page
        # must judge it before any new write has reconciled the rows.
        changed = _changed(accepted, change)
        assert not changed.validate().errors
        mismatched = await session.save(changed)
        validation, [reopened] = await session.load_page()
        assert [error["error_code"] for error in validation["errors"]] == ["interpretation_review_pending"]
        assert shown in _facts(reopened)
        assert reopened["id"] != original["id"]
        edited = await session.edit(work, "set_metadata", {"patch": {"name": "New name"}})
        assert edited.metadata.name == "New name"
        _, [current] = await session.load_page()
        assert _facts(current) == _facts(reopened)

        if change == "rename":
            await _revert(session, fitting.id)
            assert await session.open_cards() == []
            assert (await session.load_page())[0]["is_valid"] is True
            await _revert(session, mismatched)
            [current] = await session.open_cards()
            assert _facts(current) == _facts(reopened)

        status, blocked = await session.request("POST", "/execute")
        assert status == 422, blocked
        assert blocked["detail"]["error_type"] == "interpretation_placeholder_unresolved"
        await session.approve(current)
        validation, remaining = await session.load_page()
        assert validation["is_valid"] is True, validation
        assert remaining == []
        status, started = await session.request("POST", "/execute")
        # The launch acknowledgements are independent of this decision.
        if change in ("order", "option"):
            assert status == 428, started
            guard = "fanout" if change == "order" else "secret"
            token = started["detail"][f"{guard}_guard"]["ack_token"]
            status, started = await session.request("POST", "/execute", json={f"{guard}_ack_token": token})
        assert status == 202, started
        assert await session.open_cards() == []
