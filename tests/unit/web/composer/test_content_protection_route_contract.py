from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.pipeline_planner import PlannerDeclined
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.composer.tools.sessions import build_set_pipeline_candidate
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer.test_pipeline_planner import (
    _plan,
    _response,
    _ScriptedCompletion,
    _text_response,
)

_CODE = "content_protection_error_route_shares_output"
_SESSION_ID = "11111111-1111-4111-8111-111111111111"


def _context() -> ToolContext:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return ToolContext(
        catalog=PolicyCatalogView.for_trained_operator(catalog, snapshot),
        plugin_snapshot=snapshot,
    )


def _empty_state() -> CompositionState:
    return CompositionState(sources={}, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _pipeline(tmp_path: Path, *, on_error: str) -> dict[str, object]:
    return {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "options": {
                "path": str(tmp_path / "blobs" / _SESSION_ID / "input.csv"),
                "schema": {"mode": "observed"},
            },
            "on_validation_failure": "discard",
        },
        "nodes": [
            {
                "id": "protect",
                "node_type": "transform",
                "plugin": "azure_content_safety",
                "input": "rows",
                "on_success": "main",
                "on_error": on_error,
                "options": {
                    "endpoint": "https://job230.cognitiveservices.azure.com",
                    "api_key": {"secret_ref": "AZURE_CONTENT_SAFETY_KEY"},
                    "fields": "all",
                    "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2},
                    "schema": {"mode": "observed"},
                },
            }
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": "main",
                "plugin": "json",
                "options": {
                    "path": "outputs/main.jsonl",
                    "format": "jsonl",
                    "mode": "write",
                    "collision_policy": "auto_increment",
                    "schema": {"mode": "observed"},
                },
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": "protected"},
    }


def test_full_replacement_candidate_is_refused_without_replacing_state(tmp_path: Path) -> None:
    before = _empty_state()

    candidate = build_set_pipeline_candidate(_pipeline(tmp_path, on_error="main"), before, _context())

    assert not candidate.acceptable
    assert before == _empty_state()
    assert any(entry.error_code == _CODE for entry in candidate.result.validation.errors)


def test_full_replacement_tool_call_is_refused_and_keeps_the_pipeline(tmp_path: Path) -> None:
    before = _empty_state()
    context = _context()

    result = execute_tool(
        "set_pipeline",
        _pipeline(tmp_path, on_error="main"),
        before,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
    )

    assert not result.success
    assert result.updated_state is before
    assert result.validation.errors[0].error_code == _CODE


def _repair_feedback(completion: _ScriptedCompletion) -> dict[str, object]:
    return json.loads(completion.requests[1]["messages"][-1]["content"])


@pytest.mark.asyncio
async def test_scripted_model_asks_when_the_user_requested_the_shared_route(tmp_path: Path) -> None:
    completion = _ScriptedCompletion(
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path, on_error="main")})),
        _text_response("That route does not work. Should rejected rows be discarded or sent to a separate output?"),
    )

    with pytest.raises(PlannerDeclined) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=_context(),
            completion=completion,
            intent="Send rejected and successful rows to main.",
            repair_budget=1,
        )

    assert "discarded or sent to a separate output" in caught.value.decline_text
    feedback = _repair_feedback(completion)
    assert feedback["validation"]["errors"][0]["error_code"] == _CODE
    assert "ask which offered route they want" in feedback["validation"]["errors"][0]["suggested_fix"]


@pytest.mark.asyncio
async def test_scripted_model_repairs_the_shared_route_it_introduced(tmp_path: Path) -> None:
    completion = _ScriptedCompletion(
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path, on_error="main")})),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path, on_error="discard")})),
    )

    proposal = await _plan(
        tmp_path=tmp_path,
        tool_context=_context(),
        completion=completion,
        repair_budget=1,
    )

    assert proposal.candidate_state.nodes[0].on_error == "discard"
    feedback = _repair_feedback(completion)
    assert "If you introduced it, correct it" in feedback["validation"]["errors"][0]["suggested_fix"]
    explanation, suggested_fix = explain_validation_code(_CODE)
    assert "successful rows" in explanation
    assert "separate output or discard" in suggested_fix


def _two_controls(tmp_path: Path, *, first: str, second: str) -> CompositionState:
    """A stored draft of two controls, each with its own error route."""
    context = _context()
    pipeline = _pipeline(tmp_path, on_error="discard")
    (control,) = pipeline["nodes"]
    pipeline["nodes"] = [
        {**control, "id": "protect_a", "on_success": "checked"},
        {**control, "id": "protect_b", "input": "checked"},
    ]
    result = execute_tool("set_pipeline", pipeline, _empty_state(), context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert result.success, result.validation.errors
    routes = {"protect_a": first, "protect_b": second}
    draft = result.updated_state
    return replace(draft, nodes=tuple(replace(node, on_error=routes[node.id]) for node in draft.nodes))


def _route(state: CompositionState, node_id: str, on_error: str) -> ToolResult:
    context = _context()
    (node,) = [node for node in state.nodes if node.id == node_id]
    arguments = {
        "id": node.id,
        "node_type": node.node_type,
        "plugin": node.plugin,
        "input": node.input,
        "on_success": node.on_success,
        "on_error": on_error,
        "options": deep_thaw(node.options),
    }
    return execute_tool("upsert_node", arguments, state, context.catalog, plugin_snapshot=context.plugin_snapshot)


def test_a_draft_with_two_shared_routes_is_repaired_one_step_at_a_time(tmp_path: Path) -> None:
    draft = _two_controls(tmp_path, first="main", second="main")

    one = _route(draft, "protect_a", "discard")
    assert one.success, one.validation.errors
    two = _route(one.updated_state, "protect_b", "discard")
    assert two.success, two.validation.errors
    assert [node.on_error for node in two.updated_state.nodes] == ["discard", "discard"]


def test_a_draft_with_a_shared_route_refuses_another_one_by_its_name(tmp_path: Path) -> None:
    draft = _two_controls(tmp_path, first="main", second="discard")

    result = _route(draft, "protect_b", "main")

    assert not result.success
    assert result.updated_state is draft
    assert result.validation.errors[0].error_code == _CODE
    assert '"protect_b"' in result.validation.errors[0].message
