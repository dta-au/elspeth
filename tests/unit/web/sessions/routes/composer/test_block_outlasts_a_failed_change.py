"""The advisor's block goes along with every draft a message saves, however the message ends.

A change to the draft is no review. Each case saves one change and then ends
the turn in another way; where that way saves the draft once more, the case
also names the origin that save records.
"""

from __future__ import annotations

import ast
import asyncio
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from tests.helpers.tree_gate import iter_gate_sources
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import ASK, RENAME, VAGUE, _message, _stop_asking
from tests.unit.web.sessions.routes.composer.test_block_outlasts_an_automatic_decision import (
    CASES,
    CHECK,
    DESCRIBE,
    _ask_only,
    _block,
    _blocked_with_an_open_card,
)
from tests.unit.web.sessions.routes.composer.test_decisions_stay_known_to_the_session import _post
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import _Harness

import elspeth.web
from elspeth.web.execution.completion_gates import parse_completion_gates
from elspeth.web.sessions.composer_operation_errors import request_cancelled_error
from elspeth.web.sessions.composer_operations import COMPOSER_SHUTDOWN
from elspeth.web.sessions.models import composition_states_table


def _origins(harness: _Harness, *, after: int) -> list[str]:
    """What each draft saved after that version records as its origin, oldest first."""
    with harness.service._engine.connect() as conn:
        return list(
            conn.execute(
                select(composition_states_table.c.provenance)
                .where(composition_states_table.c.session_id == str(harness.session_id), composition_states_table.c.version > after)
                .order_by(composition_states_table.c.version)
            ).scalars()
        )


async def _provider_fails(harness: _Harness, _monkeypatch: pytest.MonkeyPatch) -> Any:
    return await _message(harness, RENAME, RuntimeError("provider down"))


async def _provider_fails_after_two_changes(harness: _Harness, _monkeypatch: pytest.MonkeyPatch) -> Any:
    return await _message(harness, (RENAME, DESCRIBE), RuntimeError("provider down"))


async def _time_runs_out(harness: _Harness, _monkeypatch: pytest.MonkeyPatch) -> Any:
    return await _message(harness, RENAME, TimeoutError())


async def _changes_run_out(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(harness.composer, "_max_composition_turns", 1)
    return await _message(harness, RENAME, RENAME)


async def _tool_crashes(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> Any:
    create = harness.service.create_pending_interpretation_event

    async def _crash_for_the_model(**kwargs: Any) -> Any:
        if kwargs["tool_call_id"].startswith("call-"):
            raise RuntimeError("no card can be written")
        return await create(**kwargs)

    monkeypatch.setattr(harness.service, "create_pending_interpretation_event", _crash_for_the_model)
    return await _message(harness, RENAME, VAGUE, ASK)


async def _preflight_crashes(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> Any:
    def _crash(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("no verdict")

    monkeypatch.setattr(harness.composer._preflight, "runtime_preflight", _crash)
    return await _message(harness, RENAME)


async def _ends_from_outside(harness: _Harness, monkeypatch: pytest.MonkeyPatch, end: Callable[[Any], None]) -> Any:
    """The turn is told to stop while the provider works on its second answer."""
    calls: list[None] = []

    async def _then_end(**kwargs: Any) -> Any:
        calls.append(None)
        if len(calls) == 2:
            end(harness.app.state.composer_async_worker)
            await asyncio.sleep(30)
        return await harness.provider(**kwargs)

    monkeypatch.setattr("litellm.acompletion", _then_end)
    return await _message(harness, RENAME)


async def _user_stops(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> Any:
    def _cancel(worker: Any) -> None:
        [(session_id, operation_id)] = worker._jobs
        worker._authority.request_cancel(session_id=session_id, operation_id=operation_id, cancelled_failure=request_cancelled_error)
        worker.signal_local_cancel(session_id=session_id, operation_id=operation_id)

    return await _ends_from_outside(harness, monkeypatch, _cancel)


async def _server_stops(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> Any:
    def _shut_down(worker: Any) -> None:
        for job in worker._jobs.values():
            job.cancel(COMPOSER_SHUTDOWN)

    return await _ends_from_outside(harness, monkeypatch, _shut_down)


# How a turn ends after its change was saved, and the origin of the last draft it leaves.
WAYS_TO_END = {
    "provider_fails": (_provider_fails, "tool_call"),
    "provider_fails_after_two_changes": (_provider_fails_after_two_changes, "tool_call"),
    "time_runs_out": (_time_runs_out, "convergence_persist"),
    "changes_run_out": (_changes_run_out, "convergence_persist"),
    "tool_crashes": (_tool_crashes, "plugin_crash_persist"),
    "preflight_crashes": (_preflight_crashes, "preflight_persist"),
    "user_stops": (_user_stops, "tool_call"),
    "server_stops": (_server_stops, "tool_call"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("way", WAYS_TO_END)
@pytest.mark.parametrize("reviews", ["off", "on"])
async def test_block_goes_along_however_the_turn_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str, reviews: str) -> None:
    harness, _advisor, block = await _blocked_with_an_open_card(tmp_path, monkeypatch, "flagged")
    if reviews == "off":
        await _stop_asking(harness)
    before = await harness.service.get_current_state(harness.session_id)
    end, last_origin = WAYS_TO_END[way]

    assert (await end(harness, monkeypatch)).status_code != 200

    assert _origins(harness, after=before.version)[-1] == last_origin
    versions = await harness.service.get_state_versions(harness.session_id)
    unfinished = [version for version in versions if version.version > before.version]
    assert unfinished[-1].metadata_["name"] == "Rated rows"
    for draft in unfinished:
        gates = parse_completion_gates(draft.composer_meta)
        assert gates is not None and gates.advisor_signoff == block
    assert (await harness.service.get_current_state(harness.session_id)).id == before.id
    assert await _block(harness) == block


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", CASES)
async def test_draft_with_a_carried_block_is_blocked_until_a_clean_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    harness, advisor, block = await _blocked_with_an_open_card(tmp_path, monkeypatch, answer)
    assert (await _provider_fails(harness, monkeypatch)).status_code != 200
    assert await _block(harness) == block

    advisor.answer = "unavailable"
    await _ask_only(harness)
    assert await _block(harness) is not None

    advisor.answer = "clean"
    assert (await _message(harness, CHECK)).status_code == 200
    assert await _block(harness) is None


@pytest.mark.asyncio
async def test_passed_review_is_not_turned_back_into_a_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stored row still holds the block that a later review of the same draft has lifted."""
    harness, _advisor, block = await _blocked_with_an_open_card(tmp_path, monkeypatch, "flagged")
    assert (await _provider_fails(harness, monkeypatch)).status_code != 200
    assert await _block(harness) == block
    # Only the unfinished version stores the inherited block. Open it before
    # reviewing that same version so the stored and effective verdicts differ.
    unfinished = (await harness.service.get_state_versions(harness.session_id))[-1]
    restored = await _post(harness, "/state/revert", {"operation_id": str(uuid4()), "state_id": str(unfinished.id)})
    assert restored["derived_from_state_id"] == str(unfinished.id)
    assert (await _message(harness, CHECK)).status_code == 200
    head = await harness.service.get_current_state(harness.session_id)
    assert head.review_projection is not None
    stored = parse_completion_gates(head.review_projection.stored.composer_meta)
    assert stored is not None and stored.advisor_signoff == block
    assert await _block(harness) is None

    assert (await _message(harness, DESCRIBE, RuntimeError("provider down"))).status_code != 200

    saved = (await harness.service.get_state_versions(harness.session_id))[-1]
    assert saved.version > head.version
    gates = parse_completion_gates(saved.composer_meta)
    assert gates is None or gates.advisor_signoff is None
    assert (await harness.service.get_current_state(harness.session_id)).id == head.id
    assert await _block(harness) is None


# Every place that saves a draft, and why it may. A new one has to be placed
# here by a person, who decides what happens to the advisor's block there.
CARRIES = "the new draft keeps the block of the draft before it"
CHOSEN = "the user picks another pipeline; the block of the old one is not about it"
PASSES_ON = "saves what its caller hands over"
WRITERS_OF_A_DRAFT = {
    ("blobs/prompt_text_routes.py", "create_prompt_text_router", "append_state"): (3, CARRIES),
    ("coordination/repository.py", "_create_pending", "insert"): (1, CARRIES),
    ("sessions/composer_turn.py", "_run_composer_turn", "save_composition_state"): (1, CARRIES),
    ("sessions/mutation_capabilities.py", "accept_pending_ordinary_proposal", "_insert_composition_checkpoint"): (1, CARRIES),
    ("sessions/routes/_helpers.py", "_handle_convergence_error", "save_composition_state"): (2, CARRIES),
    ("sessions/routes/_helpers.py", "_handle_plugin_crash", "save_composition_state"): (2, CARRIES),
    ("sessions/routes/_helpers.py", "_handle_runtime_preflight_failure", "save_composition_state"): (2, CARRIES),
    ("sessions/service.py", "persist_compose_turn", "_insert_composition_checkpoint"): (1, CARRIES),
    ("sessions/service.py", "_settle_pipeline_composition_proposal", "_insert_composition_state"): (1, CARRIES),
    ("sessions/service.py", "resolve_interpretation_event", "_insert_composition_state"): (1, CARRIES),
    ("sessions/routes/composer/state.py", "seed_state_from_runtime_yaml", "save_composition_state_with_interpretations"): (1, CHOSEN),
    ("sessions/routes/composer/state.py", "seed_state_for_e2e", "save_composition_state_with_interpretations"): (1, CHOSEN),
    ("sessions/service.py", "revert_state_for_operation_receipt", "_insert_composition_state"): (1, CHOSEN),
    ("sessions/service.py", "_settle_graph_recovery_on_connection", "_insert_composition_checkpoint"): (1, CHOSEN),
    ("sessions/service.py", "fork_session", "insert_child_state"): (1, CHOSEN),
    ("sessions/service.py", "settle_fork_operation_receipt", "_insert_composition_state"): (1, CHOSEN),
    ("coordination/repository.py", "append_state", "insert"): (1, PASSES_ON),
    ("coordination/repository.py", "insert_child_state", "insert"): (1, PASSES_ON),
    ("sessions/service.py", "_insert_composition_state", "insert"): (1, PASSES_ON),
    ("sessions/service.py", "_insert_composition_checkpoint", "_insert_composition_state"): (1, PASSES_ON),
    ("sessions/service.py", "save_composition_state", "append_state"): (2, PASSES_ON),
    ("sessions/service.py", "save_composition_state_with_interpretations", "_insert_composition_checkpoint"): (1, PASSES_ON),
    ("sessions/service.py", "commit_composition_response", "_insert_composition_checkpoint"): (1, PASSES_ON),
}
SAVES_A_DRAFT = {callee for _file, _function, callee in WRITERS_OF_A_DRAFT if callee != "insert"} | {"commit_composition_response"}


def _writers_of_a_draft() -> Counter[tuple[str, str, str]]:
    """Every call that saves a draft, by file and outermost function."""
    root = Path(elspeth.web.__file__).parent
    found: Counter[tuple[str, str, str]] = Counter()

    def _walk(node: ast.AST, file: str, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            inside = child.name if function == "" and isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else function
            if isinstance(child, ast.Call):
                callee = child.func
                name = callee.attr if isinstance(callee, ast.Attribute) else callee.id if isinstance(callee, ast.Name) else ""
                into_drafts = name == "insert" and any(ast.unparse(arg).endswith("composition_states_table") for arg in child.args)
                if name in SAVES_A_DRAFT or into_drafts:
                    found[(file, inside, name)] += 1
            _walk(child, file, inside)

    for parsed in iter_gate_sources(root):
        _walk(parsed.tree, parsed.path.relative_to(root).as_posix(), "")
    return found


def test_every_writer_of_a_draft_has_its_place() -> None:
    assert _writers_of_a_draft() == {writer: count for writer, (count, _why) in WRITERS_OF_A_DRAFT.items()}
