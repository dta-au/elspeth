"""Every write of the LLM keeps the decisions the user still owes, and takes a decision row only under its exact name."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.blobs.service import content_hash
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec
from elspeth.web.composer.tools import _BLOB_MUTATION_TOOLS, _MUTATION_TOOLS, _SECRET_MUTATION_TOOLS, ToolResult
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_SHIELD_USER_TERM,
    RAW_HTML_CLEANUP_USER_TERM,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    UnregisteredStoredDecisionReviewError,
    interpretation_sites,
    refuse_unregistered_stored_decision_pipeline,
    refuse_unregistered_stored_decision_review,
    refuse_unregistered_stored_decision_reviews,
)
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy
from elspeth.web.sessions.models import blobs_table
from tests.fixtures.resource_identity import BLOB_UUID
from tests.unit.web.composer import test_tools as tools
from tests.unit.web.composer.test_decision_rows_stay_owed import (
    GATE,
    IDENTITY,
    LOWER,
    SCRAPE,
    _decided,
    _gate,
    _node,
    _rows,
    _scrape_options,
    _state,
    _whole_pipeline,
)
from tests.unit.web.composer.test_tools import execute_tool

SECRET = "OPENROUTER_API_KEY"
CSV = b"score,text\n1,hello\n"
PROMPT = "Summarise {{ row.text }}"


@pytest.fixture
def custody(tmp_path: Path) -> Iterator[dict[str, Any]]:
    """The services a write tool may ask for: one stored file, one secret, a held operation."""
    engine, session_id = tools._session_engine_with_session()
    stored = tmp_path / "blobs" / session_id / f"{BLOB_UUID}_rows.csv"
    stored.parent.mkdir(parents=True)
    stored.write_bytes(CSV)
    with engine.begin() as conn:
        conn.execute(
            blobs_table.insert().values(
                id=BLOB_UUID,
                session_id=session_id,
                filename="rows.csv",
                mime_type="text/csv",
                size_bytes=len(CSV),
                content_hash=content_hash(CSV),
                storage_path=str(stored),
                created_at=datetime.now(UTC),
                created_by="user",
                status="ready",
            )
        )
    with tools._blob_operation(engine, session_id) as (authority, operation):
        yield {
            "session_engine": engine,
            "session_id": session_id,
            "data_dir": str(tmp_path),
            "session_operation_authority": authority,
            "session_operation_context": operation,
            "secret_service": tools.TestSecretTools()._mock_secret_service(),
            "secret_wiring_policy": SecretWiringPolicy(
                rules=(
                    *tools._wiring_policy(SECRET, "transform", "llm", "api_key").rules,
                    *tools._wiring_policy(
                        SECRET,
                        "source",
                        "azure_blob",
                        "sas_token",
                        origin="https://decisions.blob.core.windows.net",
                    ).rules,
                    *tools._wiring_policy(
                        SECRET,
                        "sink",
                        "azure_blob",
                        "sas_token",
                        origin="https://decisions.blob.core.windows.net",
                    ).rules,
                )
            ),
            "user_id": "test-user",
            "current_state_id": "state-1",
        }
    engine.dispose()


def _write(custody: dict[str, Any], tool: str, arguments: dict[str, Any], state: CompositionState, **turn: Any) -> ToolResult:
    """One tool call; a tool that reads files or secrets gets the services for it."""
    services = custody if tool in {*_BLOB_MUTATION_TOOLS, *_SECRET_MUTATION_TOOLS} else {"current_state_id": custody["current_state_id"]}
    return execute_tool(tool, copy.deepcopy(arguments), state, create_catalog_service(), **turn, **services)


def _model(input_name: str) -> NodeSpec:
    options = {
        "provider": "openrouter",
        "api_key": {"secret_ref": SECRET},
        "model": "openai/gpt-4o",
        "system_prompt": "You summarise page text.",
        "prompt_template": PROMPT,
        "required_input_fields": [],
        "schema": {"mode": "observed"},
    }
    return _node("model", "llm", options, input_name=input_name, output="answered")


def _graph(gate: NodeSpec) -> CompositionState:
    """Rows pass a gate, an LLM step and one plain step."""
    first = replace(gate, routes={"true": "kept", "false": "discard"})
    last = _node("last", "passthrough", {"schema": {"mode": "observed"}}, input_name="answered")
    state = _state(first, _model("kept"), last)
    return replace(state, edges=(EdgeSpec(id="drawn", from_node="model", to_node="last", edge_type="on_success", label=None),))


LAST: dict[str, Any] = {
    "id": "last",
    "node_type": "transform",
    "plugin": "passthrough",
    "input": "answered",
    "on_success": "main",
    "on_error": "discard",
    "options": {"schema": {"mode": "observed"}},
}
CSV_SOURCE: dict[str, Any] = {"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard"}
FROM_FILE = {"on_success": "rows", "on_validation_failure": "discard"}

# One small write per tool that can change a step or a source.
WRITES: dict[str, tuple[str, dict[str, Any]]] = {
    "upsert_node": ("upsert_node", {**LAST, "description": "Pass the rows on."}),
    "upsert_node_routing_only": (
        "upsert_node",
        {"id": "last", "node_type": "transform", "routing_only": True, "input": "answered", "on_error": "main"},
    ),
    "patch_node_options": ("patch_node_options", {"node_id": "model", "patch": {"temperature": 0.5}}),
    "change_substring": (
        "change_substring",
        {
            "target": {"kind": "node_option", "node_id": "model", "option": "prompt_template"},
            "expected_sha256": sha256(PROMPT.encode()).hexdigest(),
            "expected_state_id": "state-1",
            "edits": [{"old": "Summarise", "replacement": "Shorten", "replace_all": False}],
        },
    ),
    "splice_transform": (
        "splice_transform",
        {
            "predecessor_id": "model",
            "successor_id": "last",
            "node": {"id": "between", "plugin": "passthrough", "on_error": "discard", "options": {"schema": {"mode": "observed"}}},
        },
    ),
    "upsert_edge": ("upsert_edge", {"id": "drawn", "from_node": "last", "to_node": "main", "edge_type": "on_success"}),
    "remove_edge": ("remove_edge", {"id": "drawn"}),
    "remove_node": ("remove_node", {"id": "last"}),
    "set_pipeline": _whole_pipeline({**GATE, "condition": LOWER}),
    "set_source": ("set_source", {**CSV_SOURCE, "options": {"path": "blobs/other.csv", "schema": {"mode": "observed"}}}),
    "patch_source_options": ("patch_source_options", {"patch": {"delimiter": ";"}}),
    "set_source_from_blob": ("set_source_from_blob", {"blob_id": BLOB_UUID, **FROM_FILE, "options": {"schema": {"mode": "observed"}}}),
    "set_source_from_blobs": ("set_source_from_blobs", {"blob_ids": [BLOB_UUID], **FROM_FILE}),
    "wire_blob_inline_ref": ("wire_blob_inline_ref", {"blob_id": BLOB_UUID, "field_path": "node:model.options.prompt_template"}),
    "wire_secret_ref": ("wire_secret_ref", {"name": SECRET, "target": "node", "target_id": "model", "option_key": "api_key"}),
    "wire_secret_ref_source": ("wire_secret_ref", {"name": SECRET, "target": "source", "option_key": "sas_token"}),
    "wire_secret_ref_output": (
        "wire_secret_ref",
        {"name": SECRET, "target": "output", "target_id": "main", "option_key": "sas_token"},
    ),
}
# These change no step and no source option, so they have no decision to keep.
WRITES_WITHOUT_A_DECISION = {
    "clear_source",
    "create_blob",
    "delete_blob",
    "patch_output_options",
    "remove_output",
    "report_composer_bug",
    "set_metadata",
    "set_output",
    "update_blob",
}


def test_every_write_tool_is_judged_here() -> None:
    registered = {*_MUTATION_TOOLS, *_BLOB_MUTATION_TOOLS, *_SECRET_MUTATION_TOOLS}

    assert registered == {name for name, _arguments in WRITES.values()} | WRITES_WITHOUT_A_DECISION


@pytest.mark.parametrize("way", WRITES)
def test_every_write_owes_the_decisions_the_turn_began_with(custody: dict[str, Any], way: str) -> None:
    """The decided gate was replaced earlier in the turn; whatever is written next, its decision is owed."""
    start = _decided(_graph(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)
    now = _graph(replace(_gate(), condition=LOWER))
    if way == "wire_secret_ref_source":
        start_source = start.sources["source"]
        now_source = now.sources["source"]
        start = replace(
            start,
            sources={"source": replace(start_source, plugin="azure_blob", options={"schema": {"mode": "observed"}})},
        )
        now = replace(
            now,
            sources={"source": replace(now_source, plugin="azure_blob", options={"schema": {"mode": "observed"}})},
        )
    elif way == "wire_secret_ref_output":
        start = replace(
            start,
            outputs=(replace(start.outputs[0], plugin="azure_blob", options={"schema": {"mode": "observed"}}),),
        )
        now = replace(
            now,
            outputs=(replace(now.outputs[0], plugin="azure_blob", options={"schema": {"mode": "observed"}}),),
        )
    name, arguments = WRITES[way]

    result = _write(custody, name, arguments, now, baseline=start, baseline_kind="request_start")

    assert result.success, result.to_dict()["validation"]["errors"]
    owed = {(site.component_id, site.user_term) for site in interpretation_sites(result.updated_state)}
    assert ("g", GATE_CONDITION_AUTHORED_USER_TERM) in owed


SPELLINGS = [
    pytest.param("{} ", id="blank_behind"),
    pytest.param(" {}", id="blank_before"),
    pytest.param("{}\u00a0", id="no_break_space"),
]
DECISIONS = [GATE_CONDITION_AUTHORED_USER_TERM, WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, PROMPT_SHIELD_USER_TERM]


def _row(user_term: str) -> dict[str, Any]:
    return {"kind": "pipeline_decision", "user_term": user_term, "draft": "The model's words."}


def _with_row(options: dict[str, Any], user_term: str) -> dict[str, Any]:
    return {**options, INTERPRETATION_REQUIREMENTS_KEY: [_row(user_term)]}


def _steps() -> CompositionState:
    """One step of each kind a decision can be about."""
    scrape = _node("scrape", "web_scrape", _scrape_options(IDENTITY), output="scraped")
    last = _node("last", "passthrough", {"schema": {"mode": "observed"}}, input_name="answered")
    return _state(scrape, _gate("g", "scraped"), _model("kept"), last)


STEP_ARGUMENTS: dict[str, dict[str, Any]] = {
    GATE_CONDITION_AUTHORED_USER_TERM: {**GATE, "input": "scraped", "options": {}},
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM: {**SCRAPE, "on_success": "scraped", "options": _scrape_options(IDENTITY)},
    PROMPT_SHIELD_USER_TERM: {**LAST, "id": "model", "plugin": "llm", "input": "kept", "options": deep_thaw(_model("kept").options)},
}


def _row_write(way: str, decision: str, user_term: str) -> tuple[str, dict[str, Any]]:
    """The arguments of one tool that bring in a row of ``decision`` under ``user_term``."""
    step = STEP_ARGUMENTS[decision]
    if way == "upsert_node":
        return way, {**step, "options": _with_row(step["options"], user_term)}
    if way == "set_pipeline":
        return _whole_pipeline({**step, "input": "rows", "options": _with_row(step["options"], user_term)})
    if way == "patch_node_options":
        return way, {"node_id": step["id"], "patch": _with_row({}, user_term)}
    if way == "splice_transform":
        node = {
            "id": "between",
            "plugin": "passthrough",
            "on_error": "discard",
            "options": _with_row({"schema": {"mode": "observed"}}, user_term),
        }
        return way, {"predecessor_id": "model", "successor_id": "last", "node": node}
    if way == "set_source":
        return way, {**CSV_SOURCE, "options": _with_row({"path": "blobs/other.csv", "schema": {"mode": "observed"}}, user_term)}
    if way == "patch_source_options":
        return way, {"patch": _with_row({}, user_term)}
    if way == "set_source_from_blob":
        return way, {"blob_id": BLOB_UUID, **FROM_FILE, "options": _with_row({"schema": {"mode": "observed"}}, user_term)}
    assert way == "set_source_from_blobs"
    return way, {"blob_ids": [BLOB_UUID], **FROM_FILE, "options": _with_row({}, user_term)}


STEP_WAYS = ["upsert_node", "set_pipeline", "patch_node_options", "splice_transform"]
SOURCE_WAYS = ["set_source", "patch_source_options", "set_source_from_blob", "set_source_from_blobs"]


def _write_row(custody: dict[str, Any], way: str, decision: str, user_term: str) -> tuple[CompositionState, ToolResult, str]:
    state = _steps()
    name, arguments = _row_write(way, decision, user_term)
    result = _write(custody, name, arguments, state)
    return state, result, " ".join(entry["message"] for entry in result.to_dict()["validation"]["errors"])


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("way", [*STEP_WAYS, *SOURCE_WAYS])
def test_decision_row_under_another_spelling_is_refused_and_the_name_is_given(
    custody: dict[str, Any], way: str, decision: str, spelling: str
) -> None:
    state, result, words = _write_row(custody, way, decision, spelling.format(decision))

    assert not result.success
    assert result.updated_state is state
    assert f"closest registered term: '{decision}'" in words


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("way", ["upsert_node", "set_pipeline", "patch_node_options"])
def test_decision_row_under_its_name_is_taken(custody: dict[str, Any], way: str, decision: str) -> None:
    _state_before, result, words = _write_row(custody, way, decision, decision)

    assert result.success, words
    rows = _rows(result.updated_state, STEP_ARGUMENTS[decision]["id"])
    assert decision in {row["user_term"] for row in rows}


@pytest.mark.parametrize("decision", [*DECISIONS, RAW_HTML_CLEANUP_USER_TERM])
@pytest.mark.parametrize("way", SOURCE_WAYS)
def test_decision_row_on_a_source_is_refused(custody: dict[str, Any], way: str, decision: str) -> None:
    step_decision = decision if decision in STEP_ARGUMENTS else GATE_CONDITION_AUTHORED_USER_TERM

    state, result, words = _write_row(custody, way, step_decision, decision)

    assert not result.success
    assert result.updated_state is state
    assert "is a source" in words


@pytest.mark.parametrize(
    ("node_id", "decision", "step"),
    [
        ("g", PROMPT_SHIELD_USER_TERM, "an LLM step"),
        ("scrape", PROMPT_SHIELD_USER_TERM, "an LLM step"),
        ("model", GATE_CONDITION_AUTHORED_USER_TERM, "a gate"),
        ("g", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, "a web_scrape step"),
    ],
)
@pytest.mark.parametrize("way", ["upsert_node", "set_pipeline", "patch_node_options"])
def test_decision_row_on_a_step_it_is_not_about_is_refused(
    custody: dict[str, Any], way: str, node_id: str, decision: str, step: str
) -> None:
    carrier = next(term for term, arguments in STEP_ARGUMENTS.items() if arguments["id"] == node_id)

    state, result, words = _write_row(custody, way, carrier, decision)

    assert not result.success
    assert result.updated_state is state
    assert f"'{decision}' is about {step}" in words


def test_misplaced_row_that_already_stood_does_not_stop_the_next_write(custody: dict[str, Any]) -> None:
    row = _rows(_decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=False), "g")
    state = _steps()
    model = next(node for node in state.nodes if node.id == "model")
    state = state.with_node(replace(model, options={**deep_thaw(model.options), INTERPRETATION_REQUIREMENTS_KEY: row}))

    result = _write(custody, "remove_node", {"id": "scrape"}, state)

    assert result.success, result.to_dict()["validation"]["errors"]


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("decision", DECISIONS)
def test_every_reader_of_stored_rows_refuses_another_spelling(decision: str, spelling: str) -> None:
    """Fork, copy, restore, import of a shared pipeline, acceptance and run all read stored rows through these."""
    from elspeth.contracts.composer_interpretation import InterpretationKind

    user_term = spelling.format(decision)
    step = STEP_ARGUMENTS[decision]
    state = _decided(_steps(), step["id"], decision, accepted=False)
    node = next(node for node in state.nodes if node.id == step["id"])
    [row] = _rows(state, step["id"])
    refuse_unregistered_stored_decision_reviews(state)
    stored = state.with_node(
        replace(node, options={**deep_thaw(node.options), INTERPRETATION_REQUIREMENTS_KEY: [{**row, "user_term": user_term}]})
    )

    with pytest.raises(UnregisteredStoredDecisionReviewError):
        refuse_unregistered_stored_decision_reviews(stored)
    with pytest.raises(UnregisteredStoredDecisionReviewError):
        refuse_unregistered_stored_decision_pipeline(stored.to_dict())
    with pytest.raises(UnregisteredStoredDecisionReviewError):
        refuse_unregistered_stored_decision_review(kind=InterpretationKind.PIPELINE_DECISION, user_term=user_term, component_id=step["id"])
    assert "pipeline_decision_unregistered" in {entry.error_code for entry in stored.validate().errors}
