"""A write that makes another kind of step out of a decided one cannot take the decision row along."""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import ToolResult
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_SHIELD_USER_TERM,
    RAW_HTML_CLEANUP_USER_TERM,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    InterpretationReviewPending,
    materialize_state_for_execution,
)
from tests.unit.web.composer.test_decision_rows_every_write import DECISIONS, LAST, _model, _with_row
from tests.unit.web.composer.test_decision_rows_stay_owed import (
    GATE,
    IDENTITY,
    LOWER,
    Write,
    _decided,
    _gate,
    _node,
    _owed,
    _rows,
    _scraping,
    _state,
    _whole_pipeline,
)
from tests.unit.web.composer.test_tools import execute_tool

OBSERVED = {"schema": {"mode": "observed"}}
DECIDED_STEPS = {
    GATE_CONDITION_AUTHORED_USER_TERM: (_gate(), "a gate"),
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM: (_scraping("g", IDENTITY), "a web_scrape step"),
    PROMPT_SHIELD_USER_TERM: (replace(_model("rows"), id="g", on_success="main"), "an LLM step"),
}
# The step ``g`` as a plain transform, and the same step with the row of a decision on it.
PLAIN: dict[str, Any] = {**LAST, "id": "g", "input": "rows"}


def _plain_with_row(decision: str) -> dict[str, Any]:
    return {**PLAIN, "options": _with_row(PLAIN["options"], decision)}


def _written(way: str, step: dict[str, Any]) -> Write:
    return _whole_pipeline(step) if way == "set_pipeline" else (way, step)


def _call(state: CompositionState, write: Write) -> tuple[ToolResult, str]:
    name, arguments = write
    result = execute_tool(name, copy.deepcopy(arguments), state, create_catalog_service())
    return result, " ".join(entry["message"] for entry in result.to_dict()["validation"]["errors"])


def _holding(decision: str) -> CompositionState:
    """A stored draft whose plain step already holds the open row of ``decision``."""
    return _decided(_state(_node("g", "passthrough", OBSERVED)), "g", decision, accepted=False)


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("way", ["upsert_node", "set_pipeline"])
def test_row_sent_along_to_another_kind_of_step_is_refused(way: str, decision: str, accepted: bool) -> None:
    step, kind = DECIDED_STEPS[decision]
    before = _decided(_state(step), "g", decision, accepted=accepted)

    result, words = _call(before, _written(way, _plain_with_row(decision)))

    assert not result.success
    assert result.updated_state is before
    assert f"the decision '{decision}' is about {kind}, and node 'g' is none; move the row to that step or remove it" in words


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("way", ["upsert_node", "set_pipeline"])
def test_row_on_a_new_step_of_another_kind_is_refused(way: str, decision: str) -> None:
    before = _state()
    assert "g" not in {node.id for node in before.nodes}

    result, words = _call(before, _written(way, _plain_with_row(decision)))

    assert not result.success
    assert result.updated_state is before
    assert f"the decision '{decision}' is about {DECIDED_STEPS[decision][1]}, and node 'g' is none" in words


@pytest.mark.parametrize("way", ["upsert_node", "set_pipeline"])
def test_row_sent_along_to_the_same_kind_of_step_is_taken(way: str) -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)
    gate = {**GATE, "condition": LOWER, "options": _with_row({}, GATE_CONDITION_AUTHORED_USER_TERM)}

    result, words = _call(before, _written(way, gate))

    assert result.success, words
    assert _owed(result.updated_state) == {("g", GATE_CONDITION_AUTHORED_USER_TERM)}


def test_cleanup_decision_is_bound_to_no_kind_of_step_here() -> None:
    options = {**OBSERVED, "mapping": {"text": "text"}, "select_only": True}
    write = ("upsert_node", {**PLAIN, "plugin": "field_mapper", "options": _with_row(options, RAW_HTML_CLEANUP_USER_TERM)})

    result, words = _call(_state(), write)

    assert result.success, words
    assert [row["user_term"] for row in _rows(result.updated_state, "g")] == [RAW_HTML_CLEANUP_USER_TERM]


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("way", ["upsert_node", "set_pipeline"])
def test_step_becomes_another_kind_when_the_row_is_left_out(way: str, decision: str, accepted: bool) -> None:
    """The refusal stops no replacement: the same write without the row goes through, and the decision goes with its step."""
    before = _decided(_state(DECIDED_STEPS[decision][0]), "g", decision, accepted=accepted)

    result, words = _call(before, _written(way, PLAIN))

    assert result.success, words
    assert _rows(result.updated_state, "g") == []
    assert type(materialize_state_for_execution(result.updated_state)) is CompositionState


def test_row_stays_with_the_gate_when_another_step_takes_the_name_of_the_gate() -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)
    gate = {**GATE, "id": "score_check", "routes": {"true": "kept", "false": "discard"}, "condition": LOWER}
    after_gate = {**PLAIN, "input": "kept"}

    refused, words = _call(before, _whole_pipeline(gate, {**_plain_with_row(GATE_CONDITION_AUTHORED_USER_TERM), "input": "kept"}))
    taken, taken_words = _call(before, _whole_pipeline(gate, after_gate))

    assert not refused.success
    assert "is about a gate, and node 'g' is none" in words
    assert taken.success, taken_words
    assert _owed(taken.updated_state) == {("score_check", GATE_CONDITION_AUTHORED_USER_TERM)}


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize(
    "way",
    ["upsert_node", "set_pipeline", "another_plugin", "another_step", "description_of_the_pipeline"],
)
def test_draft_that_already_holds_such_a_row_takes_other_changes(way: str, decision: str) -> None:
    before = _holding(decision)
    sent = _plain_with_row(decision)
    write: Write = {
        "upsert_node": ("upsert_node", {**sent, "description": "Pass the rows on."}),
        "set_pipeline": _whole_pipeline({**sent, "description": "Pass the rows on."}),
        "another_plugin": (
            "upsert_node",
            {**sent, "plugin": "truncate", "options": _with_row({**OBSERVED, "fields": {"text": 5}}, decision)},
        ),
        "another_step": ("upsert_node", {**PLAIN, "id": "second", "input": "kept"}),
        "description_of_the_pipeline": ("set_metadata", {"patch": {"description": "Pass the rows on."}}),
    }[way]

    result, words = _call(before, write)

    assert result.success, words
    assert _rows(result.updated_state, "g") == _rows(before, "g")
    assert type(materialize_state_for_execution(result.updated_state)) is InterpretationReviewPending


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize(
    "write",
    [
        pytest.param(("upsert_node", PLAIN), id="upsert_node"),
        pytest.param(_whole_pipeline(PLAIN), id="set_pipeline"),
        pytest.param(("patch_node_options", {"node_id": "g", "patch": {INTERPRETATION_REQUIREMENTS_KEY: []}}), id="patch_node_options"),
    ],
)
def test_draft_that_already_holds_such_a_row_runs_once_the_row_is_removed(write: Write, decision: str) -> None:
    result, words = _call(_holding(decision), write)

    assert result.success, words
    assert _rows(result.updated_state, "g") == []
    assert type(materialize_state_for_execution(result.updated_state)) is CompositionState


@pytest.mark.parametrize("decision", DECISIONS)
def test_second_row_that_does_not_fit_is_refused_beside_one_that_already_stood(decision: str) -> None:
    before = _holding(decision)
    other = next(term for term in DECISIONS if term != decision)
    options = deep_thaw(_with_row(PLAIN["options"], decision))
    options[INTERPRETATION_REQUIREMENTS_KEY] += _with_row({}, other)[INTERPRETATION_REQUIREMENTS_KEY]

    result, words = _call(before, ("upsert_node", {**PLAIN, "options": options}))

    assert not result.success
    assert f"the decision '{other}' is about" in words


def test_row_that_already_stood_fits_again_when_its_step_becomes_a_gate() -> None:
    gate = {**GATE, "options": _with_row({}, GATE_CONDITION_AUTHORED_USER_TERM)}

    result, words = _call(_holding(GATE_CONDITION_AUTHORED_USER_TERM), ("upsert_node", gate))

    assert result.success, words
    assert _owed(result.updated_state) == {("g", GATE_CONDITION_AUTHORED_USER_TERM)}
