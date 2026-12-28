"""Bind the explain tool's repair text to errors emitted by the deciding code."""

import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.plugins.transforms.batch_duplicate_annotator import BatchDuplicateAnnotator
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from elspeth.web.composer.pipeline_planner import _PLANNER_DECLARED_TOOL_NAMES
from elspeth.web.composer.state import CompositionState, EdgeSpec, ValidationSummary
from elspeth.web.composer.tools import generation, get_tool_definitions
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_deferred_contract_notice import FIXED_SOURCE, INT_TABLE, STR_TABLE, _coalesce, _join, _row_union
from tests.unit.web.composer.test_fork_relay_real_config import (
    _barrier_graph,
    _gate,
    _relay_call,
    _row_union_with_nested_fork,
    _separate_fork_gates,
    _two_barriers_args,
    _with_audit_reader,
)
from tests.unit.web.composer.test_fork_repair_suggestion_size import _aggregation
from tests.unit.web.composer.test_prompt_patch_reviews import _amended_approved_state
from tests.unit.web.composer.test_queue_scope_admission import _queue_name_collision, _queue_name_collision_args
from tests.unit.web.composer.test_read_drops_prompt_review_row import _read
from tests.unit.web.composer.test_set_pipeline_candidate import _trained_context
from tests.unit.web.composer.test_state_collectors import _line_collector, _scope_runtime_validation, _unscoped_expansion_args
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, _valid_pipeline_args, execute_tool
from tests.unit.web.composer.test_tools_mutations import (
    _duplicate_annotator_args,
    _duplicate_edge_args,
    _duplicate_node_args,
    _duplicate_output_args,
    _unreachable_input_args,
)
from tests.unit.web.composer.test_validation_error_codes import _make_output, _make_source, _make_transform


def _render(error_text: str, state: CompositionState, *, code: str | None) -> str:
    response = execute_tool("explain_validation_error", {"error_text": error_text}, state, _mock_catalog())
    assert response.success
    payload = response.to_dict()["data"]
    assert payload.get("error_code") == code
    if code == "edge_unknown_node":
        assert "does not exist" not in payload["explanation"]
        assert "direction" in payload["explanation"]
    if code == "row_union_schema_incompatible":
        assert "mutual structural compatibility" in payload["explanation"]
        assert "identical declarations suffice" in payload["explanation"]
    repair = payload["suggested_fix"]
    assert isinstance(repair, str)
    assert "complete set_pipeline proposal" in repair
    return repair


def _explain(validation: ValidationSummary, code: str, state: CompositionState, *, raw: bool = False) -> str:
    """Explain the entry by its code, or by its message, which names the same code."""
    entry = next(entry for entry in validation.errors if entry.error_code == code)
    assert entry.error_code is not None
    return _render(entry.message if raw else entry.error_code, state, code=code)


def test_shared_repair_guidance_names_only_tools_available_to_the_planner() -> None:
    keys = (
        "Duplicate node ID: '(.+)'",
        "Duplicate output name: '(.+)'",
        "Duplicate edge ID: '(.+)'",
        "duplicate_node_id",
        "duplicate_output_name",
        "duplicate_edge_id",
        "coalesce_config_invalid",
        "row_union_nested_fork_invalid",
        "row_union_schema_incompatible",
        "coalesce_union_type_incompatible",
        "fork_branch_multiple_barriers",
        "fork_multiple_closers_invalid",
        "bound_region_undeclared_expand",
        "node_input_not_reachable",
        "sink_contract_violation",
        "schema_contract_violation",
        "edge_unknown_node",
        "duplicate_connection_consumer",
        "connection_sink_name_overlap",
        "batch_transform_misplaced",
        "queue_name_collision",
        "aggregation_trigger_invalid",
    )
    # The planner maps set_pipeline to emit_pipeline_proposal.
    absent = {tool["name"] for tool in get_tool_definitions()} - _PLANNER_DECLARED_TOOL_NAMES - {"set_pipeline"}

    def unavailable_tools(text: str) -> set[str]:
        return {name for name in absent if re.search(rf"\b{re.escape(name)}\b", text, re.ASCII)}

    assert unavailable_tools("Use remove_node to drop it.") == {"remove_node"}
    assert not unavailable_tools("Resubmit the complete set_pipeline proposal.")
    assert len(set(keys)) == 22
    for key in keys:
        records = [row for row in generation._VALIDATION_ERROR_PATTERNS if row[0] == key or row[0].partition("|")[0] == key]
        assert len(records) == 1, key
        _, explanation, fix = records[0]
        assert not unavailable_tools(f"{explanation} {fix}"), key


@pytest.mark.parametrize("raw", [True, False], ids=["message", "code"])
@pytest.mark.parametrize(
    ("arguments", "code", "removal_effect"),
    [
        pytest.param(_duplicate_node_args, "duplicate_node_id", "removes every node with that id", id="C150"),
        pytest.param(_duplicate_output_args, "duplicate_output_name", "removes every output with that sink_name", id="C152"),
    ],
)
def test_duplicate_node_or_output_explains_removal(
    arguments: Callable[[], dict[str, Any]], code: str, removal_effect: str, raw: bool
) -> None:
    result = execute_tool("set_pipeline", arguments(), _empty_state(), _mock_catalog())
    fix = _explain(result.validation, code, result.updated_state, raw=raw)
    assert removal_effect in fix
    assert "saved" in fix
    if code == "duplicate_node_id":
        assert "pending" in fix and "plugin" in fix


@pytest.mark.parametrize("code", ["duplicate_node_id", "duplicate_output_name", "duplicate_edge_id"])
def test_duplicate_found_by_the_validator_gets_the_same_repair(code: str) -> None:
    """The validator's own message carries no code; its repair must match the code's repair."""
    saved = execute_tool("set_pipeline", _valid_pipeline_args(), _empty_state(), _mock_catalog()).updated_state
    duplicated = {
        "duplicate_node_id": replace(saved, nodes=saved.nodes * 2),
        "duplicate_output_name": replace(saved, outputs=saved.outputs * 2),
        "duplicate_edge_id": replace(saved, edges=saved.edges * 2),
    }[code]
    entry = next(entry for entry in duplicated.validate().errors if entry.error_code == code)
    assert code not in entry.message
    assert _render(entry.message, saved, code=None) == _render(code, saved, code=code)


@pytest.mark.parametrize("raw", [True, False], ids=["message", "code"])
def test_duplicate_opener_rename_updates_the_collectors_reference(tmp_path: Path, raw: bool) -> None:
    args = _unscoped_expansion_args(tmp_path)
    _, expand, _ = args["nodes"]
    downstream = _valid_pipeline_args()["nodes"][0] | {"id": "explode", "input": "stats"}
    catalog = create_catalog_service()

    def submit(name: str, opener: str) -> ToolResult:
        nodes = [
            expand | {"id": name, "input": "rows"},
            _line_collector("stats") | {"scope_opener": opener},
            downstream,
        ]
        return execute_tool("set_pipeline", args | {"nodes": nodes}, _empty_state(), catalog, data_dir=str(tmp_path))

    original = submit("explode", "explode")
    fix = _explain(original.validation, "duplicate_node_id", original.updated_state, raw=raw)
    assert "every reference" in fix and "scope_opener" in fix
    stale = submit("expand", "explode")
    assert [e.error_code for e in stale.validation.errors] == ["scope_opener_not_multi_row"]
    repaired = submit("expand", "expand")
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_duplicate_repair_preserves_the_reviewed_node_and_its_pending_review() -> None:
    saved = _amended_approved_state(pending_audience=True)
    args = _read(saved)
    (reviewed,) = args["nodes"]
    extra = _valid_pipeline_args()["nodes"][0] | {"id": reviewed["id"], "on_success": "middle"}
    downstream = reviewed | {"input": "middle"}
    catalog = _mock_catalog()
    duplicate = execute_tool("set_pipeline", args | {"nodes": [extra, downstream]}, saved, catalog)
    assert any(entry.error_code == "duplicate_node_id" for entry in duplicate.validation.errors)

    repaired = execute_tool("set_pipeline", args | {"nodes": [extra | {"id": "review_input"}, downstream]}, saved, catalog)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors
    retained = next(node for node in repaired.updated_state.nodes if node.id == reviewed["id"])
    assert retained.plugin == reviewed["plugin"]
    assert any(
        row["kind"] == "llm_prompt_template" and row["status"] == "pending" for row in retained.options["interpretation_requirements"]
    )


@pytest.mark.parametrize("raw", [True, False], ids=["message", "code"])
def test_duplicate_edge_explains_the_mirrored_sink_route(raw: bool) -> None:
    result = execute_tool("set_pipeline", _duplicate_edge_args(), _empty_state(), _mock_catalog())
    fix = _explain(result.validation, "duplicate_edge_id", result.updated_state, raw=raw)
    assert "mirrored sink route" in fix
    assert "removes every edge" in fix


@pytest.mark.parametrize(("field", "endpoint"), [("to_node", "missing"), ("to_node", "source"), ("from_node", "main")])
def test_unknown_endpoint_explains_removing_the_stale_edge(field: str, endpoint: str) -> None:
    args = _valid_pipeline_args()
    stale = args["edges"][0] | {field: endpoint}
    result = execute_tool("set_pipeline", args | {"edges": [stale]}, _empty_state(), _mock_catalog())
    fix = _explain(result.validation, "edge_unknown_node", result.updated_state)
    assert "UI-only" not in fix
    assert "runtime routing uses the connection fields" not in fix
    assert "sources only as origins" in fix and "sinks only as destinations" in fix
    assert "remove the edge by id" in fix and "correct the edge's from_node or to_node" in fix
    corrected = execute_tool("set_pipeline", args, _empty_state(), _mock_catalog())
    assert corrected.success
    assert corrected.validation.is_valid, corrected.validation.errors
    assert not result.success
    assert result.updated_state == _empty_state()
    dropped = execute_tool("set_pipeline", args | {"edges": []}, result.updated_state, _mock_catalog())
    assert dropped.success
    assert dropped.validation.is_valid, dropped.validation.errors

    # A draft may await a consumer. A sink cannot produce a new edge, but
    # removing a stale edge from that graph must still work.
    saved = execute_tool("upsert_edge", stale, dropped.updated_state, _mock_catalog())
    assert any(entry.error_code == "edge_unknown_node" for entry in saved.validation.errors)
    if field == "from_node":
        assert not saved.success and saved.updated_state == dropped.updated_state
        draft = dropped.updated_state.with_edge(EdgeSpec(**stale))
    else:
        assert saved.success
        draft = saved.updated_state
    repaired = execute_tool("remove_edge", {"id": "e1"}, draft, _mock_catalog())
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_renaming_an_overlapping_connection_requires_updating_the_old_sink_edge() -> None:
    args = _valid_pipeline_args()
    edge = args["edges"][0] | {"to_node": "main"}
    stale = args | {"edges": [edge]}
    overlap = stale | {"source": args["source"] | {"on_success": "main"}, "nodes": [args["nodes"][0] | {"input": "main"}]}
    catalog = create_catalog_service()
    original = execute_tool("set_pipeline", overlap, _empty_state(), catalog)
    assert any(e.error_code == "connection_sink_name_overlap" for e in original.validation.errors)
    renamed = execute_tool("set_pipeline", stale, _empty_state(), catalog)
    assert any(e.error_code == "edge_route_mismatch" for e in renamed.validation.errors)
    repaired = execute_tool("set_pipeline", args, _empty_state(), catalog)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_queue_collision_explains_the_producer_rewire(tmp_path: Path) -> None:
    result = _queue_name_collision(_queue_name_collision_args(tmp_path), _trained_context(data_dir=tmp_path))
    fix = _explain(result.validation, "queue_name_collision", result.updated_state)
    assert "own input" in fix
    assert "every producer" in fix
    assert "mapped branch value" in fix
    assert "first branch connection" in fix
    assert "affected edges" in fix and "sink references" in fix
    assert "{x: x}" in fix


def test_connection_overlap_explains_rewiring_aliases_and_queues() -> None:
    state = _barrier_graph("row_union").with_output(_make_output("control_branch"))
    fix = _explain(state.validate(), "connection_sink_name_overlap", state)
    assert "branch key" in fix
    assert "fork_to" in fix
    assert "queue" in fix
    assert "mapped branch value" in fix
    assert "affected edges" in fix and "sink references" in fix
    assert "{x: x}" in fix


def test_nested_coalesce_rename_updates_the_published_field() -> None:
    args = _valid_pipeline_args()
    catalog = create_catalog_service()

    def submit(alias: str, required: str) -> ToolResult:
        branches = [alias, "right"]
        gate = _gate("split", "source_out", branches)
        merge = {
            "id": "merge",
            "node_type": "coalesce",
            "input": alias,
            "branches": branches,
            "policy": "require_all",
            "merge": "nested",
            "on_success": "main",
        }
        args["outputs"][0]["options"]["schema"]["required_fields"] = [required]
        return execute_tool("set_pipeline", args | {"nodes": [gate, merge], "edges": []}, _empty_state(), catalog)

    original = submit("main", "main")
    fix = _explain(original.validation, "connection_sink_name_overlap", original.updated_state)
    assert "downstream field requirements" in fix
    stale = submit("left", "main")
    assert [e.error_code for e in stale.validation.errors] == ["sink_contract_violation"]
    repaired = submit("left", "left")
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_connection_sink_overlap_repair_renames_both_ends_of_a_chain() -> None:
    args = _valid_pipeline_args()
    (transform,) = args["nodes"]
    (output,) = args["outputs"]
    args["outputs"].append(output | {"sink_name": "other"})
    catalog = create_catalog_service()

    def submit(on_success: str, consumer_input: str) -> ToolResult:
        nodes = [
            transform | {"on_success": on_success},
            transform | {"id": "t2", "input": consumer_input, "on_success": "other"},
        ]
        return execute_tool("set_pipeline", args | {"nodes": nodes}, _empty_state(), catalog)

    code = "connection_sink_name_overlap"
    original = submit("main", "main")
    original_codes = {entry.error_code for entry in original.validation.errors}
    assert code in original_codes
    assert "pipeline_cycle" not in original_codes

    guidance = explain_validation_code(code)
    assert guidance is not None
    assert "For ordinary connections" in guidance[1]
    assert "producer's on_success or routes destination" in guidance[1]
    assert "every consumer's corresponding input" in guidance[1]

    partial = submit("mid", "main")
    assert any(entry.error_code == code for entry in partial.validation.errors)

    repaired = submit("mid", "mid")
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_pipeline_cycle_repair_names_where_to_route_rows() -> None:
    args = _valid_pipeline_args()
    args["nodes"][0]["on_success"] = "source_out"
    result = execute_tool("set_pipeline", args, _empty_state(), create_catalog_service())

    code = "pipeline_cycle"
    entry = next(entry for entry in result.validation.errors if entry.error_code == code)
    guidance = explain_validation_code(code)
    assert guidance is not None

    explained = execute_tool("explain_validation_error", {"error_text": code}, result.updated_state, _mock_catalog())
    assert explained.success
    assert explained.data["error_code"] == entry.error_code
    assert explained.data["suggested_fix"] == guidance[1]

    fix = guidance[1]
    assert "a node's on_success" in fix
    assert "on_error" in fix
    assert "routes destination" in fix
    assert "fork_to" in fix
    assert "publishes when it has no on_success" in fix
    assert "node id an aggregation or coalesce publishes when it has no on_success" in fix
    assert "rewire the consuming input" in fix
    assert "as that node type and field allow" in fix
    assert "further downstream" in fix
    assert "sink" in fix


def test_pipeline_cycle_is_reported_when_on_error_feeds_own_input() -> None:
    args = _valid_pipeline_args()
    args["nodes"][0]["on_error"] = "source_out"
    result = execute_tool("set_pipeline", args, _empty_state(), create_catalog_service())

    assert any(entry.error_code == "pipeline_cycle" for entry in result.validation.errors)


def test_pipeline_cycle_is_reported_when_aggregations_publish_implicitly() -> None:
    state = _empty_state().with_source(_make_source("main")).with_output(_make_output("main"))
    state = state.with_node(replace(_aggregation("batch_a"), input="batch_b", on_success=None))
    state = state.with_node(replace(_aggregation("batch_b"), input="batch_a", on_success=None))

    assert any(entry.error_code == "pipeline_cycle" for entry in state.validate().errors)


def test_duplicate_consumer_explanation_keeps_fanout_outside_the_bound_fork() -> None:
    state = _with_audit_reader(_barrier_graph("row_union"))
    fix = _explain(state.validate(), "duplicate_connection_consumer", state)
    assert "mapped branch" in fix
    assert "originating fork when one exists" in fix
    assert "outside all bound regions" in fix


def test_moving_fanout_preserves_the_computation_needed_by_each_reader() -> None:
    args = _valid_pipeline_args()
    args["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["text: str"]}
    args["outputs"].append(
        args["outputs"][0]
        | {"sink_name": "audit", "options": {"path": "/data/audit.csv", "schema": {"mode": "observed", "required_fields": ["made"]}}}
    )
    catalog = create_catalog_service()
    create = _relay_call("create", "left", "made_rows") | {
        "plugin": "value_transform",
        "options": {"schema": {"mode": "observed"}, "operations": [{"target": "made", "expression": "row['text']"}]},
    }
    fork = _gate("fork_rows", "source_out", ["left", "right"])
    split = _gate("copy_rows", "made_rows", ["extra", "keep"])
    side = _relay_call("side", "extra", "audit")

    def submit(first: str, *nodes: dict[str, Any]) -> ToolResult:
        union = {
            "id": "merge",
            "node_type": "row_union",
            "input": first,
            "branches": {"left": first, "right": "right"},
            "on_success": "merged",
        }
        candidate = args | {"nodes": [*nodes, create, union, _relay_call("after", "merged", "main")], "edges": []}
        return execute_tool("set_pipeline", candidate, _empty_state(), catalog)

    duplicate = submit("made_rows", fork, side | {"input": "made_rows"})
    nested = submit("relay_out", fork, split, _relay_call("relay", "keep", "relay_out"), side)
    live = next(e.message for e in nested.validation.errors if e.error_code == "row_union_nested_fork_invalid")
    for advice in (
        _explain(duplicate.validation, "duplicate_connection_consumer", duplicate.updated_state),
        _explain(nested.validation, "row_union_nested_fork_invalid", nested.updated_state),
        live,
    ):
        assert "required fields" in advice and "processing" in advice

    outside = [split | {"input": "source_out"}, fork | {"input": "keep"}]
    moved = submit("made_rows", *outside, side)
    assert [e.error_code for e in moved.validation.errors] == ["sink_contract_violation"]
    repaired = submit("made_rows", *outside, create | {"id": "side", "input": "extra", "on_success": "audit"})
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_fixed_union_accepts_compatible_fields_with_different_flags() -> None:
    args = _read(_barrier_graph("row_union"))
    _, left, right, _, _ = args["nodes"]
    catalog = create_catalog_service()

    def schema(*, required: bool, nullable: bool) -> dict[str, Any]:
        return {"mode": "fixed", "fields": [{"name": "x", "field_type": "str", "required": required, "nullable": nullable}]}

    left["options"]["schema"] = schema(required=False, nullable=False)
    right["options"]["schema"] = schema(required=True, nullable=False)
    conflict = execute_tool("set_pipeline", args, _empty_state(), catalog)
    fix = _explain(conflict.validation, "row_union_schema_incompatible", conflict.updated_state)
    assert "every branch pair" in fix
    for required, nullable in [(False, False), (False, True), (True, True)]:
        right["options"]["schema"] = schema(required=required, nullable=nullable)
        repaired = execute_tool("set_pipeline", args, _empty_state(), catalog)
        assert repaired.success
        assert repaired.validation.is_valid, repaired.validation.errors


@pytest.mark.parametrize(
    ("build", "code"),
    [(_row_union, "row_union_schema_incompatible"), (_coalesce, "coalesce_union_type_incompatible")],
)
def test_branch_schema_explanation_follows_live_rows(tmp_path: Path, build: Callable[[Path, str], CompositionState], code: str) -> None:
    state = build(tmp_path, INT_TABLE)
    fix = _explain(state.validate(), code, state)
    assert "on_error" not in fix
    assert "producing option or data" in fix
    assert "declaration wins" not in fix
    assert "convert" in fix

    def update(content: str, schema: dict[str, Any]) -> ToolResult:
        plugin, options = _join(content, schema=schema)
        node = _relay_call("control", "control_branch", "control_done") | {"plugin": plugin, "options": options}
        return execute_tool("upsert_node", node, state, create_catalog_service())

    override = update(INT_TABLE, {"mode": "fixed", "fields": ["id: str", "k: str", "added: str"]})
    assert not override.success
    assert any(e.error_code == "plugin_options_invalid" for e in override.validation.errors)
    undeclared = update(INT_TABLE, FIXED_SOURCE)
    assert any(e.error_code == code for e in undeclared.validation.errors)
    repaired = update(STR_TABLE, FIXED_SOURCE)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_coalesce_options_explanation_keeps_on_success() -> None:
    state = _barrier_graph("coalesce")
    args = _read(state)
    nodes = [node | {"options": {"schema": {"mode": "observed"}}} if node["id"] == "merge" else node for node in args["nodes"]]
    result = execute_tool("set_pipeline", args | {"nodes": nodes}, state, create_catalog_service())
    assert not result.success
    fix = _explain(result.validation, "coalesce_config_invalid", result.updated_state)
    assert "without coalesce options" in fix and "on_success" in fix


def test_nested_fork_message_keeps_every_row_union_branch_in_the_region() -> None:
    state = _row_union_with_nested_fork()
    message = next(entry.message for entry in state.validate().errors if entry.error_code == "row_union_nested_fork_invalid")
    assert "terminate that branch at a sink" not in message
    assert "Keep every branch" in message
    assert "outside all bound regions" in message


def test_nested_fork_explanation_keeps_every_row_union_branch_in_the_region() -> None:
    state = _row_union_with_nested_fork()
    fix = _explain(state.validate(), "row_union_nested_fork_invalid", state)
    assert "terminate the nested branch at a sink" not in fix
    assert "Keep every branch" in fix
    assert "outside all bound regions" in fix


def test_shared_branch_message_distinguishes_stray_claims_from_split_forks() -> None:
    args = _two_barriers_args()
    args["nodes"].append(args["nodes"][2] | {"id": "third_merge"})
    result = execute_tool("set_pipeline", args, _empty_state(), create_catalog_service())
    message = next(e.message for e in result.validation.errors if e.error_code == "fork_branch_multiple_barriers" and "left_a" in e.message)
    assert "merge_left" in message and "merge_right" in message
    assert "third_merge" not in message
    assert "unbound" in message
    assert "fork a distinct branch name per barrier" not in message
    assert "stray claim" in message
    assert "globally unique" in message
    assert "at least two" in message and "first branch connection" in message
    assert "outside all bound regions" in message


def test_shared_branch_explanation_gives_each_barrier_a_whole_fork() -> None:
    result = execute_tool("set_pipeline", _two_barriers_args(), _empty_state(), create_catalog_service())
    fix = _explain(result.validation, "fork_branch_multiple_barriers", result.updated_state)
    assert "stray claim" in fix
    assert "own fork gate" in fix
    assert "bound fork" in fix
    assert "at least two" in fix and "first branch connection" in fix
    assert "outside all bound regions" in fix
    assert "globally unique" in fix


def _shared_branch_message(extra_claimants: int) -> tuple[str, list[str]]:
    """Emit fork_branch_multiple_barriers for 'left_a' with 2 + extra_claimants barriers claiming it."""
    args = _two_barriers_args()
    template = next(node for node in args["nodes"] if node["id"] == "merge_left")
    args["nodes"] += [template | {"id": f"merge_extra_{index}"} for index in range(extra_claimants)]
    claimants = [node["id"] for node in args["nodes"] if node["node_type"] == "coalesce" and "left_a" in node["branches"]]
    result = execute_tool("set_pipeline", args, _empty_state(), create_catalog_service())
    (message,) = (
        entry.message
        for entry in result.validation.errors
        if entry.error_code == "fork_branch_multiple_barriers" and entry.message.startswith("Fork branch 'left_a'")
    )
    return message, claimants


@pytest.mark.parametrize(("extra", "named", "more"), [(0, 2, None), (3, 2, 3)], ids=["two-claimants", "five-claimants"])
def test_shared_branch_message_names_two_claimants_and_counts_the_rest(extra: int, named: int, more: int | None) -> None:
    message, claimants = _shared_branch_message(extra)
    assert len(claimants) == 2 + extra
    assert sum(f"'{claimant}'" in message for claimant in claimants) == named
    counted = re.search(r"and (\d+) more", message)
    assert (int(counted.group(1)) if counted else None) == more


def test_multiple_closers_explanation_requires_unique_names_across_gates() -> None:
    args = _two_barriers_args()
    catalog = create_catalog_service()
    shared = execute_tool("set_pipeline", args, _empty_state(), catalog)
    assert any(e.error_code == "fork_branch_multiple_barriers" for e in shared.validation.errors)
    args["nodes"][2]["branches"] = ["right_a", "right_b"]
    result = execute_tool("set_pipeline", args, _empty_state(), catalog)
    fix = _explain(result.validation, "fork_multiple_closers_invalid", result.updated_state)
    assert "each bound fork" in fix
    assert "globally unique" in fix
    assert "own fork gate" in fix
    assert "outside all bound regions" in fix
    _, left, right = args["nodes"]
    args["nodes"] = [*_separate_fork_gates(right["branches"]), left, right]
    repaired = execute_tool("set_pipeline", args, _empty_state(), catalog)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_unbound_fanout_must_move_outside_the_collectors_scope(tmp_path: Path) -> None:
    args = _unscoped_expansion_args(tmp_path)
    _, expand, _ = args["nodes"]
    collector = _line_collector("main")

    def fanout(connection: str) -> list[dict[str, Any]]:
        return [
            _gate("fanout", connection, ["left_arm", "right_arm"]),
            _relay_call("left_copy", "left_arm", "combined"),
            _relay_call("right_copy", "right_arm", "combined"),
            {"id": "combined", "node_type": "queue", "input": "combined"},
        ]

    def submit(nodes: list[dict[str, Any]]) -> CompositionState:
        result = execute_tool("set_pipeline", args | {"nodes": nodes}, _empty_state(), create_catalog_service(), data_dir=str(tmp_path))
        assert result.success
        assert result.validation.is_valid, result.validation.errors
        return result.updated_state

    inside = submit([expand | {"input": "rows"}, *fanout("lines"), collector | {"input": "combined"}])
    refusal = _scope_runtime_validation(inside, tmp_path)
    assert any("fanout" in e.message and "is unbound" in e.message for e in refusal.errors)
    outside = submit([*fanout("rows"), expand | {"input": "combined"}, collector])
    repaired = _scope_runtime_validation(outside, tmp_path)
    assert repaired.is_valid, repaired.errors


def test_unscoped_expansion_explanation_teaches_the_collector_fields(tmp_path: Path) -> None:
    args = _unscoped_expansion_args(tmp_path)
    catalog = create_catalog_service()
    result = execute_tool("set_pipeline", args, _empty_state(), catalog, data_dir=str(tmp_path))
    assert result.success, result.validation.errors
    preflight = _scope_runtime_validation(result.updated_state, tmp_path)
    assert not preflight.is_valid
    error = next(entry for entry in preflight.errors if "inside bound region" in entry.message)
    fix = _render(error.message, result.updated_state, code=None)
    assert "scope_opener" in fix
    assert "scope_policy" in fix
    assert "on_success" in fix and "first branch connection" in fix

    fork, expand, merge = args["nodes"]
    collector = _line_collector("collected")
    args["nodes"] = [fork, expand, collector, merge]
    stale = execute_tool("set_pipeline", args, _empty_state(), catalog, data_dir=str(tmp_path))
    assert {e.error_code for e in stale.validation.errors} == {"collector_on_success_dangling", "duplicate_connection_consumer"}
    merge["input"] = merge["branches"]["expand_arm"] = collector["on_success"]
    repaired = execute_tool("set_pipeline", args, _empty_state(), catalog, data_dir=str(tmp_path))
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors
    checked = _scope_runtime_validation(repaired.updated_state, tmp_path)
    assert checked.is_valid, checked.errors


def test_unreachable_input_explanation_uses_success_routes() -> None:
    args = _unreachable_input_args()
    args["edges"] = [{"id": "sink", "from_node": "t1", "to_node": "main", "edge_type": "on_success"}]
    catalog = create_catalog_service()
    result = execute_tool("set_pipeline", args, _empty_state(), catalog)
    fix = _explain(result.validation, "node_input_not_reachable", result.updated_state)
    assert "on_error" not in fix
    assert "source.on_success" in fix
    assert "coalesce" in fix
    assert "aggregation" in fix
    assert "transform or gate" in fix
    assert "terminate at a matching sink" in fix
    assert "affected edges" in fix

    upstream, downstream = args["nodes"]
    upstream["on_success"] = downstream["input"]
    stale = execute_tool("set_pipeline", args, _empty_state(), catalog)
    assert [e.error_code for e in stale.validation.errors] == ["edge_route_mismatch"]
    repaired = execute_tool("set_pipeline", args | {"edges": []}, _empty_state(), catalog)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_retaining_a_refused_collector_plugin_downstream_requires_an_error_route(tmp_path: Path) -> None:
    args = _unscoped_expansion_args(tmp_path)
    _, expand, _ = args["nodes"]
    catalog = create_catalog_service()

    def submit(*nodes: dict[str, Any]) -> ToolResult:
        candidate = args | {"nodes": [expand | {"input": "rows"}, *nodes]}
        return execute_tool("set_pipeline", candidate, _empty_state(), catalog, data_dir=str(tmp_path))

    plugin = {"plugin": BatchDuplicateAnnotator.name, "options": BatchDuplicateAnnotator.probe_config()}
    refused = submit(_line_collector("main") | plugin)
    fix = _explain(refused.validation, "batch_transform_misplaced", refused.updated_state)
    assert "explicit on_error" in fix and "downstream" in fix
    assert "list_transforms" in fix and "get_plugin_schema" in fix
    collector = _line_collector("stats")
    aggregation = plugin | {"id": "annotate", "node_type": "aggregation", "input": "stats", "on_success": "main"}
    incomplete = submit(collector, aggregation)
    assert [e.error_code for e in incomplete.validation.errors] == ["failure_route_required"]
    repaired = submit(collector, aggregation | {"on_error": "discard"})
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


@pytest.mark.parametrize("placement", [{}, {"node_type": "aggregation", "trigger": {"count": 2}}], ids=["transform", "aggregation"])
def test_batch_plugin_placement_explains_eof_only_triggers(placement: dict[str, Any]) -> None:
    args = _valid_pipeline_args()
    node = _duplicate_annotator_args()
    catalog = create_catalog_service()
    result = execute_tool("set_pipeline", args | {"nodes": [node | placement]}, _empty_state(), catalog)
    fix = _explain(result.validation, "batch_transform_misplaced", result.updated_state)
    assert "EOF-only plugins" in fix
    assert "composer_hints" in fix
    assert "count" in fix
    repaired = execute_tool("set_pipeline", args | {"nodes": [node | {"node_type": "aggregation", "trigger": {}}]}, _empty_state(), catalog)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_invalid_trigger_explanation_qualifies_count_by_plugin() -> None:
    args = _valid_pipeline_args()
    node = args["nodes"][0]
    node.update(node_type="aggregation", plugin="batch_stats", options={"schema": {"mode": "observed"}, "value_field": "n"})
    catalog = create_catalog_service()
    invalid = execute_tool("set_pipeline", args | {"nodes": [node | {"trigger": {"count": 0}}]}, _empty_state(), catalog)
    fix = _explain(invalid.validation, "aggregation_trigger_invalid", invalid.updated_state)
    assert "EOF-only plugins" in fix
    assert "composer_hints" in fix
    assert "count" in fix
    repaired = execute_tool("set_pipeline", args, _empty_state(), catalog)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


@pytest.mark.parametrize(
    ("consumer", "code"),
    [pytest.param("sink", "sink_contract_violation", id="C270"), pytest.param("node", "schema_contract_violation", id="C280")],
)
def test_contract_explanation_uses_candidate_guarantees(consumer: str, code: str) -> None:
    state = _empty_state()
    if consumer == "sink":
        state = state.with_source(_make_source(on_success="main", options={"schema": {"mode": "fixed", "fields": ["other: str"]}}))
        state = state.with_output(_make_output(options={"schema": {"mode": "observed", "required_fields": ["text"]}}))
    else:
        state = state.with_source(_make_source(options={"schema": {"mode": "observed"}}))
        state = state.with_node(_make_transform("t1", "t1", "main", options={"required_input_fields": ["text"]}))
        state = state.with_output(_make_output())

    fix = _explain(state.validate(), code, state)
    assert "get_pipeline_state" not in fix
    assert "candidate" in fix and "required in fields" in fix
    assert "Composer-authored CSV" in fix and "skip_rows" in fix and "field_mapping" in fix
    if consumer == "sink":
        assert "required=false" in fix
    else:
        assert "audit_fields" in fix


@pytest.mark.parametrize(("consumer", "code"), [("outputs", "sink_contract_violation"), ("nodes", "schema_contract_violation")])
@pytest.mark.parametrize("mode", ["fixed", "flexible"])
def test_required_source_field_repairs_the_candidate_without_explicit_guarantees(consumer: str, code: str, mode: str) -> None:
    args = _valid_pipeline_args()
    catalog = create_catalog_service()
    args[consumer][0]["options"]["schema"] = {"mode": "flexible", "fields": ["text: str"]}
    args["source"]["options"]["schema"] = {"mode": mode, "fields": ["text: str"]}
    saved = execute_tool("set_pipeline", args, _empty_state(), catalog)
    assert saved.success and saved.validation.is_valid

    # The saved pipeline already supplies text. Only the proposed source lacks it.
    args["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["other: str"]}
    candidate = execute_tool("set_pipeline", args, saved.updated_state, catalog)
    fix = _explain(candidate.validation, code, candidate.updated_state)
    assert "required in fields" in fix and "required_fields alone" in fix

    args["source"]["options"]["schema"] = {"mode": mode, "fields": ["other: str", "text: str?"], "required_fields": ["text"]}
    optional = execute_tool("set_pipeline", args, saved.updated_state, catalog)
    assert [e.error_code for e in optional.validation.errors] == [code]
    args["source"]["options"]["schema"]["fields"] = ["other: str", "text: str"]
    repaired = execute_tool("set_pipeline", args, saved.updated_state, catalog)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_optional_sink_shorthand_keeps_one_marker() -> None:
    args = _valid_pipeline_args()
    args["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["other: str"]}
    catalog = create_catalog_service()

    def submit(field: str, required: list[str]) -> ToolResult:
        args["outputs"][0]["options"]["schema"] = {"mode": "flexible", "fields": [field], "required_fields": required}
        return execute_tool("set_pipeline", args, _empty_state(), catalog)

    original = submit("text: str?", ["text"])
    fix = _explain(original.validation, "sink_contract_violation", original.updated_state)
    assert "'?' only if absent" in fix
    doubled = submit("text: str??", [])
    assert [e.error_code for e in doubled.validation.errors] == ["plugin_options_invalid"]
    repaired = submit("text: str?", [])
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_optional_structured_sink_field_needs_a_boolean_and_no_guarantee() -> None:
    args = _valid_pipeline_args()
    args["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["other: str"]}
    catalog = create_catalog_service()

    def submit(field_type: str, *, required: bool, guaranteed: bool) -> ToolResult:
        field = {"name": "text", "field_type": field_type, "required": required}
        schema: dict[str, Any] = {"mode": "flexible", "fields": [field]}
        if guaranteed:
            schema["guaranteed_fields"] = ["text"]
        args["outputs"][0]["options"]["schema"] = schema
        return execute_tool("set_pipeline", args, _empty_state(), catalog)

    original = submit("str", required=True, guaranteed=True)
    assert any(e.error_code == "sink_contract_violation" for e in original.validation.errors)
    shorthand = submit("str?", required=True, guaranteed=False)
    assert any(e.error_code == "plugin_options_invalid" and "str?" in e.message for e in shorthand.validation.errors)
    stale = submit("str", required=False, guaranteed=True)
    assert any(e.error_code == "plugin_options_invalid" and "guaranteed_fields" in e.message for e in stale.validation.errors)
    repaired = submit("str", required=False, guaranteed=False)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_copy_index_repair_keeps_a_nonempty_input_schema_and_updates_audit_fields() -> None:
    args = _valid_pipeline_args()
    args["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["copies: int"]}
    node = args["nodes"][0] | {"node_type": "aggregation", "plugin": "batch_replicate"}
    catalog = create_catalog_service()

    def submit(fields: list[str], audit: list[str]) -> ToolResult:
        schema = {"mode": "flexible", "fields": fields, "audit_fields": audit}
        options = BatchReplicate.probe_config() | {"schema": schema}
        return execute_tool("set_pipeline", args | {"nodes": [node | {"options": options}]}, _empty_state(), catalog)

    original = submit(["copy_index: int"], ["copy_index"])
    assert any(e.error_code == "schema_contract_violation" for e in original.validation.errors)
    empty = submit([], [])
    assert any(e.error_code == "plugin_options_invalid" and "at least one" in e.message for e in empty.validation.errors)
    stale = submit(["copies: int"], ["copy_index"])
    assert any(e.error_code == "plugin_options_invalid" and "audit_fields" in e.message for e in stale.validation.errors)
    repaired = submit(["copies: int"], ["copies"])
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors
