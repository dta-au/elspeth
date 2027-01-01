"""What the planner learns from an edit."""

import json
from dataclasses import replace

import pytest

from elspeth.web.composer.advisor_context import summarize_pipeline_for_advisor
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.interpretation_state import validate_pipeline_decision_semantics
from tests.unit.web.composer import test_decision_rows_every_write as writes
from tests.unit.web.composer.test_applied_component_echo import _empty_state, _run
from tests.unit.web.composer.test_dependent_batch_refusal import _node
from tests.unit.web.composer.test_set_pipeline_candidate import _linear_args

file_context = writes.custody


def _apply(tool, args, state):
    result = _run(tool, args, state)
    assert result.success, result.validation.errors
    return result.updated_state


def test_reused_edge_names_gate_that_loses_a_branch(tmp_path):
    args = _linear_args(tmp_path)
    sink = args["outputs"][0]
    args["outputs"] = [
        sink | {"sink_name": name, "options": sink["options"] | {"path": f"outputs/{name}.jsonl"}} for name in ("a", "c", "err")
    ]
    args["nodes"] = [
        _node("t1", "rows", "gate_in"),
        {
            "id": "g",
            "node_type": "gate",
            "input": "gate_in",
            "condition": "True",
            "routes": {"true": "fork", "false": "discard"},
            "fork_to": ["a", "c"],
            "on_error": "discard",
        },
    ]
    args["edges"] = [{"id": "f2", "from_node": "g", "to_node": "c", "edge_type": "fork", "label": "c"}]
    state = _apply("set_pipeline", args, _empty_state())
    result = _run("upsert_edge", {"id": "f2", "from_node": "t1", "to_node": "err", "edge_type": "on_error"}, state)
    assert result.success and result.validation.is_valid, result.validation.errors
    assert result.updated_state.nodes[1].fork_to == ("a",)
    assert 'Node "g", fork_to: ["a", "c"] becomes ["a"].' in result.to_dict()["draft_changes"]


def test_metadata_reset_and_no_change(tmp_path):
    args = _linear_args(tmp_path)
    args["metadata"]["description"] = "Not built: totals"
    state = _apply("set_pipeline", args, _empty_state())
    del args["metadata"]
    result = _run("set_pipeline", args, state)
    assert result.success and result.updated_state.metadata.name == "Untitled Pipeline"
    assert result.to_dict()["draft_changes"] == ["The name or description of the pipeline changes (values not shown)."]
    assert _run("set_pipeline", args, result.updated_state).to_dict()["draft_changes"] == []


@pytest.mark.parametrize("kind", ["coalesce", "aggregation"])
def test_replacement_names_dropped_settings(kind):
    if kind == "coalesce":
        args = {
            "node_type": kind,
            "id": "merge_rows",
            "input": "left",
            "branches": {"left": "left", "right": "right"},
            "on_success": "main",
        }
        extra = {"policy": "best_effort", "merge": "nested", "timeout_seconds": 5}
        fields = ["policy", "merge", "timeout_seconds"]
    else:
        args = _node("agg", "rows") | {
            "node_type": kind,
            "plugin": "batch_stats",
            "options": {"schema": {"mode": "observed"}, "value_field": "price"},
        }
        extra = {"trigger": {"count": 10}}
        fields = ["trigger count"]
    state = _apply("upsert_node", args | extra | {"description": "earlier"}, _empty_state())
    result = _run("upsert_node", args, state)
    assert result.success, result.validation.errors
    lines = result.to_dict()["draft_changes"]
    for field in [*fields, "description"]:
        assert any(f", {field}:" in line for line in lines)


def test_large_replacement_has_bounded_field_names(tmp_path):
    args = _linear_args(tmp_path)
    args["edges"] = []
    args["nodes"] = [
        _node(f"step{i}", "rows" if not i else f"q{i}", "main" if i == 39 else f"q{i + 1}") | {"description": "長" * 100} for i in range(40)
    ]
    result = _run("set_pipeline", args, _empty_state())
    assert result.success, result.validation.errors
    lines = result.to_dict()["draft_changes"]
    assert len(json.dumps({"draft_changes": lines}).encode()) <= 2000
    assert "more" in lines[-1] and "step0" in str(lines) and "description" in str(lines) and "長" not in str(lines)


@pytest.mark.parametrize("tool", ["set_source", "set_output", "upsert_node"])
def test_incremental_clash_refuses_only_new_conflicts(tmp_path, tool):
    args = _linear_args(tmp_path)
    state = _apply("set_pipeline", args, _empty_state())
    change = {
        "set_source": args["source"] | {"source_name": "main"},
        "set_output": args["outputs"][0] | {"sink_name": "copy"},
        "upsert_node": _node("main", "rows"),
    }[tool]
    result = _run(tool, change, state)
    assert not result.success and result.updated_state is state
    assert ("copy" if tool == "set_output" else "main") in result.validation.errors[0].message
    damaged = state.with_node(replace(state.nodes[0], id="main"))
    edited = _apply("set_metadata", {"patch": {"name": "Work"}}, damaged)
    repaired = _apply("remove_node", {"id": "main"}, edited)
    assert repaired.nodes == state.nodes and repaired.metadata.name == "Work"


def test_null_fields_in_accepted_tool_call(tmp_path):
    args = _linear_args(tmp_path)
    args["nodes"][0]["options"]["required_input_fields"] = None
    state = _apply("set_pipeline", args, _empty_state())
    assert state.validate().is_valid
    assert "[requires: (none declared)]" in summarize_pipeline_for_advisor(state)


@pytest.mark.parametrize("tool", ["set_source_from_blob", "set_source_from_blobs"])
def test_a_source_bound_to_files_cannot_take_an_output_name(tmp_path, file_context, tool):
    state = _apply("set_pipeline", _linear_args(tmp_path), _empty_state())
    _, args = writes.WRITES[tool]
    result = writes._write(file_context, tool, args | {"source_name": "main"}, state)
    assert not result.success and result.updated_state is state
    assert "The name 'main' is used by a source and an output" in result.validation.errors[0].message


def test_a_third_owner_is_refused_but_a_three_way_clash_can_be_repaired_in_steps(tmp_path):
    args = _linear_args(tmp_path)
    state = _apply("set_pipeline", args, _empty_state())
    pair = state.with_node(replace(state.nodes[0], id="main"))
    source = args["source"] | {"source_name": "main"}
    refused = _run("set_source", source, pair)
    assert not refused.success and refused.updated_state is pair
    triple = pair.with_named_source("main", state.sources["source"])
    two = _apply("remove_node", {"id": "main"}, triple)
    assert two.sources == triple.sources and two.outputs == triple.outputs
    repaired = _apply("clear_source", {"source_name": "main"}, two)
    assert repaired.sources == state.sources and repaired.outputs == state.outputs


def test_option_change_shares_card_redaction_and_no_op_has_an_empty_list(tmp_path):
    state = _apply("set_pipeline", _linear_args(tmp_path), _empty_state())
    args = {"patch": {"path": "outputs/private-name.jsonl"}, "sink_name": "main"}
    result = _run("patch_output_options", args, state)
    assert result.success
    assert result.to_dict()["draft_changes"] == ['Output "main": other settings change. Their values are hidden.']
    again = _run("patch_output_options", args, result.updated_state)
    assert again.success and again.to_dict()["draft_changes"] == []


def test_unregistered_decision_repair(tmp_path):
    args = _linear_args(tmp_path)
    with pytest.raises(ValueError, match="registered decision") as exc:
        validate_pipeline_decision_semantics(
            node_id="copy",
            plugin="passthrough",
            node_type="transform",
            options={},
            condition=None,
            routes=None,
            user_term="novel",
            draft="why",
            context="copy",
            web_scrape_raw_fields=frozenset(),
        )
    args["metadata"]["description"] = "why"
    assert _apply("set_pipeline", args, _empty_state()).metadata.description == "why"
    for text in (str(exc.value), explain_validation_code("pipeline_decision_unregistered")[1]):
        assert "metadata.description" in text and "use an llm_prompt_template review" not in text
