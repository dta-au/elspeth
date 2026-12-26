"""Stored review rows fail closed, and ordinary model review terms stay admissible."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools._common import _resolver_owned_interpretation_requirement_error, _server_staged_requirement_boundary
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    prompt_review_anchor_hash_from_options,
    prompt_review_draft_from_options,
    reconcile_authoritative_reviews,
)
from tests.unit.web.composer.test_planner_authoring_aids import _guardrail_profile_view
from tests.unit.web.composer.test_tools import execute_tool
from tests.unit.web.composer.test_transform_tools_review_and_guard_parity import _reviewed_gate_state

KEY = INTERPRETATION_REQUIREMENTS_KEY


@pytest.mark.parametrize("stored_rows", ["malformed", [None], [{"user_term": 1}]])
def test_stored_review_corruption_raises(stored_rows: Any) -> None:
    with pytest.raises(AuditIntegrityError):
        _server_staged_requirement_boundary({KEY: []}, stored_options={KEY: stored_rows}, node_id="guard")


def _node(node_id: str, **fields: Any) -> NodeSpec:
    defaults: dict[str, Any] = {
        "plugin": None,
        "input": "",
        "on_success": None,
        "on_error": None,
        "options": {},
        "condition": None,
        "routes": None,
        "fork_to": None,
        "branches": None,
        "policy": None,
        "merge": None,
    }
    return NodeSpec(id=node_id, node_type="transform", **{**defaults, **fields})


def _build(tmp_path: Path) -> tuple[CompositionState, Any, Any, str]:
    view, snapshot = _guardrail_profile_view(tmp_path)
    state = (
        CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(name="review"), version=1)
        .with_source(
            SourceSpec(
                plugin="csv",
                on_success="rows",
                on_validation_failure="discard",
                options={
                    "path": "/data/in.csv",
                    "schema": {"mode": "flexible", "fields": ["ticket_id: str", "body: str"], "guaranteed_fields": ["ticket_id", "body"]},
                },
            )
        )
        .with_node(
            _node(
                "assess",
                plugin="llm",
                input="rows",
                on_success="assessed",
                on_error="discard",
                options={
                    "profile": "sonnet",
                    "system_prompt": "Assess tickets.",
                    "prompt_template": "Assess {{ row.ticket_id }}: {{ row.body }}.",
                    "required_input_fields": ["ticket_id", "body"],
                    "response_field": "assessment",
                    "schema": {"mode": "observed"},
                },
            )
        )
        .with_output(
            OutputSpec(
                name="assessed",
                plugin="json",
                options={
                    "path": "outputs/a.json",
                    "format": "json",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                on_write_failure="discard",
            )
        )
    )
    llm = next(node for node in state.nodes if node.id == "assess")
    options = deep_thaw(llm.options)
    draft = prompt_review_draft_from_options(options)
    options[KEY] = [
        {
            "id": "prompt_template_review:assess",
            "kind": "llm_prompt_template",
            "user_term": "llm_prompt_template:assess",
            "status": "resolved",
            "draft": draft,
            "event_id": "prompt-accept",
            "accepted_value": draft,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": prompt_review_anchor_hash_from_options(options),
        }
    ]
    state = state.with_node(replace(llm, options=options))
    return state, view, snapshot, "assess"


def _view(state: CompositionState, view: Any, snapshot: Any) -> dict[str, Any]:
    result = execute_tool("get_pipeline_state", {"component": "set_pipeline_arguments"}, state, view, plugin_snapshot=snapshot)
    assert result.success
    return result.to_dict()["data"]


def _write(tool: str, args: dict[str, Any], state: CompositionState, view: Any, snapshot: Any) -> Any:
    return execute_tool(tool, args, state, view, plugin_snapshot=snapshot)


def _node_args(state: CompositionState, view: Any, snapshot: Any, node_id: str, *, omit: bool = False) -> dict[str, Any]:
    node = next(node for node in _view(state, view, snapshot)["nodes"] if node["id"] == node_id)
    if omit:
        node["options"].pop(KEY, None)
    return node


@pytest.mark.parametrize(
    "term",
    [
        "tone",
        "می‌روم",
        "👩‍💻",
        "क्‍ष",
        "required_control_auto_wired_notes",
        # Same skeleton length as the reserved term, in non-Latin scripts.
        "東京都の大規模な文書処理パイプラインの品質管理担当者様",
        "Сегодняшнийпогодныйпрогнозд",
        # Mixed scripts: the reserved prefix followed by an unrelated phrase.
        "required_control_データ品質管理検査用",
        "required_control_аудит_журнал",
    ],
)
def test_unrelated_model_review_terms_pass_reserved_term_admission(term: str) -> None:
    row = {"kind": "vague_term", "user_term": term, "draft": "Review wording"}
    assert _resolver_owned_interpretation_requirement_error({KEY: [row]}, tool_name="upsert_node", component_id="assess") is None


@pytest.mark.parametrize("term", ["می‌روم", "👩‍💻", "क्‍ष"])
def test_unrelated_unicode_review_terms_can_be_staged(tmp_path: Path, term: str) -> None:
    state, view, snapshot, _ = _build(tmp_path)
    args = _node_args(state, view, snapshot, "assess", omit=True)
    args["options"][KEY] = [{"kind": "vague_term", "user_term": term, "draft": "Review wording"}]
    # The step declares ticket_id and body, so its prompt must read them.
    args["options"]["prompt_template_parts"] = [
        {"kind": "text", "text": "Assess {{ row.ticket_id }}: {{ row.body }} "},
        {"kind": "interpretation_ref", "requirement_id": term + ":assess"},
    ]
    args["options"]["prompt_template"] = "Assess {{ row.ticket_id }}: {{ row.body }} pending interpretation"
    result = _write("upsert_node", args, state, view, snapshot)
    assert result.success, result.to_dict()
    staged = deep_thaw(next(node for node in result.updated_state.nodes if node.id == "assess").options)[KEY]
    assert any(row["user_term"] == term for row in staged)


def test_t12_prompt_review_is_derived_from_llm_options(tmp_path: Path) -> None:
    state, view, snapshot, _ = _build(tmp_path)
    args = _node_args(state, view, snapshot, "assess", omit=True)
    result = _write("upsert_node", args, state, view, snapshot)
    assert result.success, result.to_dict()
    node = next(node for node in result.updated_state.nodes if node.id == "assess")
    prompt_row = next(row for row in deep_thaw(node.options)[KEY] if row["kind"] == "llm_prompt_template")
    previous_prompt_row = next(
        row
        for row in deep_thaw(next(node for node in state.nodes if node.id == "assess").options)[KEY]
        if row["kind"] == "llm_prompt_template"
    )
    assert prompt_row == previous_prompt_row
    changed_args = _node_args(state, view, snapshot, "assess", omit=True)
    changed_args["options"]["prompt_template"] = "Reassess {{ row.ticket_id }}: {{ row.body }}."
    changed = _write("upsert_node", changed_args, state, view, snapshot)
    assert changed.success, changed.to_dict()
    changed_node = next(node for node in changed.updated_state.nodes if node.id == "assess")
    changed_prompt = next(row for row in deep_thaw(changed_node.options)[KEY] if row["kind"] == "llm_prompt_template")
    assert changed_prompt["status"] == "pending"
    gate_state = _reviewed_gate_state()
    gate = gate_state.nodes[0]
    gate_options = deep_thaw(gate.options)
    del gate_options[KEY]
    proposed = gate_state.with_node(replace(gate, options=gate_options))
    reconciled = reconcile_authoritative_reviews(gate_state, proposed, turn_start=None)
    assert deep_thaw(reconciled.nodes[0].options)[KEY] == deep_thaw(gate.options)[KEY]
