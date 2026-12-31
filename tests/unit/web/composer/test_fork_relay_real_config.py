"""The fork constructions the composer skill teaches, against the REAL plugin catalog.

The facts-only duplicate-consumer entry names the consumers and nothing else;
the skill teaches the model how to build the fork. These tests execute each
construction the skill text names, with the real ``field_mapper`` and
``batch_stats`` config models (``create_catalog_service()``, not the mock
catalog), and pin the exact error codes the model sees after every call:

* the taught relay options ``{"schema": {"mode": "observed"}}`` and ``on_error: discard``;
* an aggregation reader and a coalesce reader, each behind one relay, in
  more than one call order, every in-between error cleared by the last call;
* a coalesce re-pointed with and without resetting its ``input``;
* a row_union reader of its own origin fork, with and without a relay.
"""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.transforms.field_mapper import FieldMapperConfig
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.yaml_generator import generate_yaml
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_tools import _empty_state, _valid_pipeline_args, execute_tool

RELAY_OPTIONS: dict[str, Any] = {"schema": {"mode": "observed"}}

_CATALOG = create_catalog_service()


def _node(node_id: str, node_type: str, **fields: Any) -> NodeSpec:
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
    return NodeSpec(id=node_id, node_type=node_type, **{**defaults, **fields})


def _field_mapper(node_id: str, input_connection: str, on_success: str) -> NodeSpec:
    return _node(
        node_id,
        "transform",
        plugin="field_mapper",
        input=input_connection,
        on_success=on_success,
        on_error="discard",
        options=RELAY_OPTIONS,
    )


def _sink(name: str) -> OutputSpec:
    return OutputSpec(
        name=name,
        plugin="json",
        options={
            "path": f"outputs/{name}.jsonl",
            "schema": {"mode": "observed"},
            "format": "jsonl",
            "mode": "write",
            "collision_policy": "auto_increment",
        },
        on_write_failure="discard",
    )


def _state(source_connection: str, nodes: list[NodeSpec], sinks: list[str]) -> CompositionState:
    state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1).with_source(
        SourceSpec(
            plugin="csv",
            on_success=source_connection,
            on_validation_failure="discard",
            options={"path": "/data/in.csv", "schema": {"mode": "observed"}},
        )
    )
    for node in nodes:
        state = state.with_node(node)
    for sink in sinks:
        state = state.with_output(_sink(sink))
    return state


def _codes(result: Any) -> list[str]:
    return sorted({entry.error_code for entry in result.validation.errors})


def _model_view(state: CompositionState) -> dict[str, dict[str, Any]]:
    """Each node as the model reads it before re-sending it whole."""
    data = execute_tool("get_pipeline_state", {"component": "set_pipeline_arguments"}, state, _CATALOG).to_dict()["data"]
    return {node["id"]: dict(node) for node in data["nodes"]}


def _run(state: CompositionState, calls: list[dict[str, Any]]) -> tuple[CompositionState, list[tuple[str, bool, list[str]]]]:
    """Apply each upsert_node in order; record (id, success, codes the model sees) after every call."""
    seen = []
    for arguments in calls:
        result = execute_tool("upsert_node", arguments, state, _CATALOG)
        seen.append((arguments["id"], result.success, _codes(result)))
        if result.success:
            state = result.updated_state
    return state, seen


def _gate(gate_id: str, connection: str, branches: list[str]) -> dict[str, Any]:
    return {
        "id": gate_id,
        "node_type": "gate",
        "on_error": "discard",
        "input": connection,
        "condition": "True",
        "routes": {"true": "fork", "false": "fork"},
        "fork_to": branches,
    }


def _relay_call(relay_id: str, branch: str, on_success: str) -> dict[str, Any]:
    return {
        "id": relay_id,
        "node_type": "transform",
        "plugin": "field_mapper",
        "input": branch,
        "on_success": on_success,
        "on_error": "discard",
        "options": RELAY_OPTIONS,
    }


# --- 1. The relay's options against the real field_mapper config model ------------------------------------------


@pytest.mark.parametrize(
    ("options", "accepted"),
    [
        ({"schema": {"mode": "observed"}, "mapping": {}}, True),
        ({"schema": {"mode": "observed"}}, True),
        ({"mapping": {}}, False),
    ],
    ids=["schema-and-empty-mapping", "schema-only", "mapping-only"],
)
def test_the_relay_options_against_the_real_field_mapper_config(options: dict[str, Any], accepted: bool) -> None:
    """``mapping`` defaults to empty and an explicit ``{}`` is accepted; ``schema`` is required."""
    if accepted:
        config = FieldMapperConfig.from_dict(options, plugin_name="field_mapper")
        assert config.mapping == {}
        assert config.select_only is False
    else:
        with pytest.raises(PluginConfigError):
            FieldMapperConfig.from_dict(options, plugin_name="field_mapper")

    state = _state("rows", [], ["relayed"])
    result = execute_tool(
        "upsert_node",
        {
            "id": "relay",
            "node_type": "transform",
            "plugin": "field_mapper",
            "input": "rows",
            "on_success": "relayed",
            "on_error": "discard",
            "options": options,
        },
        state,
        _CATALOG,
    )
    assert result.success is accepted, result.to_dict()


# --- 2. Aggregation reader: relay chain in several orders --------------------------------------------------------


def _aggregation_graph() -> CompositionState:
    step = _field_mapper("step_0", "shared", "step_0_out")
    batch = _node(
        "batch_1",
        "aggregation",
        plugin="batch_stats",
        input="shared",
        on_success="batch_1_out",
        on_error="discard",
        options={"schema": {"mode": "observed"}, "value_field": "score"},
        trigger={"count": 2},
    )
    return _state("shared", [step, batch], ["step_0_out", "batch_1_out"])


def _aggregation_calls(state: CompositionState) -> dict[str, dict[str, Any]]:
    nodes = _model_view(state)
    return {
        "gate": _gate("fan_out", "shared", ["shared_for_step_0", "shared_for_batch_1"]),
        "step": {**nodes["step_0"], "input": "shared_for_step_0"},
        "relay": _relay_call("relay_batch_1", "shared_for_batch_1", "batch_1_rows"),
        "reader": {**nodes["batch_1"], "input": "batch_1_rows"},
    }


_AGGREGATION_ORDERS: dict[str, list[str]] = {
    "gate_step_relay_reader": ["gate", "step", "relay", "reader"],
    "relay_reader_step_gate": ["relay", "reader", "step", "gate"],
    "gate_relay_reader_step": ["gate", "relay", "reader", "step"],
}
# Executed: the codes the model sees after each call. Every call is accepted; the last call clears every error.
# In between: the duplicate stays until the last reader moves; a fork branch nothing reads yet gives
# fork_branch_no_destination; a relay whose output nothing reads yet gives transform_on_success_dangling; a node re-pointed at a branch
# the gate has not created yet gives node_input_not_reachable (and the source output, read by nobody, source_on_success_dangling).
_AGGREGATION_SEEN: dict[str, list[tuple[str, bool, list[str]]]] = {
    "gate_relay_reader_step": [
        ("fan_out", True, ["duplicate_connection_consumer", "fork_branch_no_destination"]),
        ("relay_batch_1", True, ["duplicate_connection_consumer", "fork_branch_no_destination", "transform_on_success_dangling"]),
        ("batch_1", True, ["duplicate_connection_consumer", "fork_branch_no_destination"]),
        ("step_0", True, []),
    ],
    "gate_step_relay_reader": [
        ("fan_out", True, ["duplicate_connection_consumer", "fork_branch_no_destination"]),
        ("step_0", True, ["duplicate_connection_consumer", "fork_branch_no_destination"]),
        ("relay_batch_1", True, ["duplicate_connection_consumer", "transform_on_success_dangling"]),
        ("batch_1", True, []),
    ],
    "relay_reader_step_gate": [
        ("relay_batch_1", True, ["duplicate_connection_consumer", "node_input_not_reachable", "transform_on_success_dangling"]),
        ("batch_1", True, ["node_input_not_reachable"]),
        ("step_0", True, ["node_input_not_reachable", "source_on_success_dangling"]),
        ("fan_out", True, []),
    ],
}


@pytest.mark.parametrize("order", sorted(_AGGREGATION_ORDERS))
def test_an_aggregation_reader_behind_one_relay_in_any_order(order: str) -> None:
    state = _aggregation_graph()
    assert _codes(execute_tool("preview_pipeline", {}, state, _CATALOG)) == ["duplicate_connection_consumer"]
    calls = _aggregation_calls(state)

    repaired, seen = _run(state, [calls[name] for name in _AGGREGATION_ORDERS[order]])

    assert seen == _AGGREGATION_SEEN[order], seen
    assert seen[-1] == (seen[-1][0], True, [])
    assert repaired.validate().errors == ()


# --- 3. Coalesce reader: relay chain, with and without resetting its input ----------------------------------------


def _barrier_graph(barrier: str) -> CompositionState:
    """A valid fork → two arms → barrier graph, plus one transform that also reads the control arm's output."""
    gate = _node(
        "fork_rows",
        "gate",
        input="rows",
        on_error="discard",
        condition="True",
        routes={"true": "fork", "false": "fork"},
        fork_to=("control_branch", "treatment_branch"),
    )
    arms = [
        _field_mapper("control", "control_branch", "control_done"),
        _field_mapper("treatment", "treatment_branch", "treatment_done"),
    ]
    branches = {"control_branch": "control_done", "treatment_branch": "treatment_done"}
    if barrier == "coalesce":
        merge = _node(
            "merge",
            "coalesce",
            input="control_done",
            on_success="merged",
            branches=branches,
            policy="require_all",
            merge="union",
        )
        nodes = [gate, *arms, merge]
        sinks = ["merged", "audit_out"]
    else:
        union = _node("merge", "row_union", input="control_done", on_success="union_out", branches=branches)
        nodes = [gate, *arms, union, _field_mapper("after_union", "union_out", "merged")]
        sinks = ["merged", "audit_out"]
    return _state("rows", nodes, sinks)


def _with_audit_reader(state: CompositionState) -> CompositionState:
    return state.with_node(_field_mapper("audit", "control_done", "audit_out"))


def _barrier_calls(state: CompositionState, *, relay: bool, reset_input: bool) -> dict[str, dict[str, Any]]:
    nodes = _model_view(state)
    slot_value = "done_for_merge_rows" if relay else "done_for_merge"
    merge = {**nodes["merge"], "branches": {**nodes["merge"]["branches"], "control_branch": slot_value}}
    if reset_input:
        merge["input"] = slot_value
    calls = {
        "gate": _gate("split_done", "control_done", ["done_for_audit", "done_for_merge"]),
        "audit": {**nodes["audit"], "input": "done_for_audit"},
        "reader": merge,
    }
    if relay:
        calls["relay"] = _relay_call("relay_merge", "done_for_merge", "done_for_merge_rows")
    return calls


def test_the_barrier_graphs_are_valid_before_the_duplicate_reader() -> None:
    for barrier in ("coalesce", "row_union"):
        assert _barrier_graph(barrier).validate().errors == (), barrier
        duplicated = execute_tool("preview_pipeline", {}, _with_audit_reader(_barrier_graph(barrier)), _CATALOG)
        # A second reader inside the fork region that ends at a sink is itself refused (bound_region_sink_inside):
        # that error belongs to the fixture's shape and stands through every repair below.
        assert _codes(duplicated) == ["bound_region_sink_inside", "duplicate_connection_consumer"], barrier
        [entry] = duplicated.to_dict()["validation"]["graph_repair_suggestions"]
        assert set(entry) == {"code", "reason"}
        [error] = [item for item in duplicated.validation.errors if item.error_code == entry["code"]]
        assert error.component == "connection:control_done"
        assert f"node 'audit' (audit) and {barrier} 'merge' mapped branch (merge)" in error.message


_COALESCE_ORDERS: dict[str, list[str]] = {
    "gate_audit_relay_reader": ["gate", "audit", "relay", "reader"],
    "relay_reader_audit_gate": ["relay", "reader", "audit", "gate"],
}
_GATE_FIRST = [
    ("split_done", True, ["bound_region_sink_inside", "duplicate_connection_consumer", "fork_branch_no_destination"]),
    ("audit", True, ["bound_region_sink_inside", "duplicate_connection_consumer", "fork_branch_no_destination"]),
    ("relay_merge", True, ["bound_region_sink_inside", "duplicate_connection_consumer", "transform_on_success_dangling"]),
    ("merge", True, ["bound_region_sink_inside"]),
]
_RELAY_FIRST = [
    (
        "relay_merge",
        True,
        ["bound_region_sink_inside", "duplicate_connection_consumer", "node_input_not_reachable", "transform_on_success_dangling"],
    ),
    ("merge", True, ["bound_region_sink_inside", "node_input_not_reachable"]),
    ("audit", True, ["node_input_not_reachable", "transform_on_success_dangling"]),
    ("split_done", True, ["bound_region_sink_inside"]),
]
# Executed: resetting the coalesce's ``input`` to the re-pointed slot changes nothing (same codes either way).
_COALESCE_SEEN: dict[tuple[str, bool], list[tuple[str, bool, list[str]]]] = {
    ("gate_audit_relay_reader", True): _GATE_FIRST,
    ("gate_audit_relay_reader", False): _GATE_FIRST,
    ("relay_reader_audit_gate", True): _RELAY_FIRST,
    ("relay_reader_audit_gate", False): _RELAY_FIRST,
}


@pytest.mark.parametrize("reset_input", [True, False], ids=["input-reset", "input-kept"])
@pytest.mark.parametrize("order", sorted(_COALESCE_ORDERS))
def test_a_coalesce_reader_behind_one_relay_in_any_order(order: str, reset_input: bool) -> None:
    state = _with_audit_reader(_barrier_graph("coalesce"))
    calls = _barrier_calls(state, relay=True, reset_input=reset_input)

    repaired, seen = _run(state, [calls[name] for name in _COALESCE_ORDERS[order]])

    assert seen == _COALESCE_SEEN[(order, reset_input)], seen
    assert [entry.error_code for entry in repaired.validate().errors] == ["bound_region_sink_inside"]
    merge = next(node for node in repaired.nodes if node.id == "merge")
    assert dict(merge.branches or {}) == {"control_branch": "done_for_merge_rows", "treatment_branch": "treatment_done"}


# --- 4. Row union reader of its own origin fork ------------------------------------------------------------------

# Executed: with or without a relay, a fork inside a row_union's branch is refused (row_union_nested_fork_invalid).
_ROW_UNION_AFTER: dict[bool, list[str]] = {
    False: ["bound_region_sink_inside", "fork_branch_no_destination", "row_union_nested_fork_invalid"],
    True: ["bound_region_sink_inside", "row_union_nested_fork_invalid"],
}


@pytest.mark.parametrize("relay", [False, True], ids=["direct", "relay"])
def test_a_row_union_reader_takes_no_fork_in_front_of_it(relay: bool) -> None:
    """The union's branches come from its origin fork; a second fork inside a branch is refused."""
    state = _with_audit_reader(_barrier_graph("row_union"))
    calls = _barrier_calls(state, relay=relay, reset_input=True)
    order = ["gate", "audit", *(["relay"] if relay else []), "reader"]

    repaired, seen = _run(state, [calls[name] for name in order])

    assert all(success for _id, success, _codes in seen), seen
    assert sorted({entry.error_code for entry in repaired.validate().errors}) == _ROW_UNION_AFTER[relay]


def _row_union_with_nested_fork() -> CompositionState:
    state = _with_audit_reader(_barrier_graph("row_union"))
    calls = _barrier_calls(state, relay=True, reset_input=True)
    built, seen = _run(state, [calls[name] for name in ("gate", "audit", "relay", "reader")])
    assert all(success for _id, success, _codes in seen), seen
    return built


def test_moving_inner_fanout_before_the_row_union_fork_clears_its_region_errors() -> None:
    broken = _row_union_with_nested_fork()
    original_nodes = _model_view(_barrier_graph("row_union"))
    arguments = _valid_pipeline_args()
    arguments["source"]["on_success"] = "rows"
    arguments["nodes"] = [
        _gate("split_done", "rows", ["done_for_audit", "done_for_merge"]),
        _relay_call("audit", "done_for_audit", "audit_out"),
        original_nodes["fork_rows"] | {"input": "done_for_merge"},
        *(node for name, node in original_nodes.items() if name != "fork_rows"),
    ]
    arguments["edges"] = []
    main = arguments["outputs"][0]
    arguments["outputs"] = [
        main | {"sink_name": name, "options": {**main["options"], "path": f"outputs/{name}.csv"}} for name in ("merged", "audit_out")
    ]

    repaired = execute_tool("set_pipeline", arguments, broken, _CATALOG)

    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def _two_barriers_args() -> dict[str, Any]:
    args = _valid_pipeline_args()
    args["edges"] = []
    args["nodes"] = [
        _gate("split_rows", "source_out", ["left_a", "left_b", "right_a", "right_b"]),
        {
            "id": "merge_left",
            "node_type": "coalesce",
            "input": "left_a",
            "branches": ["left_a", "left_b"],
            "policy": "require_all",
            "merge": "union",
            "on_success": "main",
        },
        {
            "id": "merge_right",
            "node_type": "coalesce",
            "input": "right_a",
            "branches": ["right_a", "right_b", "left_a"],
            "policy": "require_all",
            "merge": "union",
            "on_success": "secondary",
        },
    ]
    main = args["outputs"][0]
    args["outputs"].append(main | {"sink_name": "secondary", "options": {**main["options"], "path": "/data/secondary.csv"}})
    return args


def _separate_fork_gates(right_branches: list[str]) -> list[dict[str, Any]]:
    return [
        _gate("split_rows", "source_out", ["left_arm", "right_arm"]),
        _gate("fork_left", "left_arm", ["left_a", "left_b"]),
        _gate("fork_right", "right_arm", right_branches),
    ]


def test_each_barrier_needs_its_own_fork_gate_and_complete_roster() -> None:
    args = _two_barriers_args()
    original = execute_tool("set_pipeline", args, _empty_state(), _CATALOG)
    assert any(entry.error_code == "fork_branch_multiple_barriers" for entry in original.validation.errors)
    gate, left, shared_right = args["nodes"]
    right = shared_right | {"branches": ["right_a", "right_b"]}

    one_fork = execute_tool("set_pipeline", args | {"nodes": [gate, left, right]}, original.updated_state, _CATALOG)
    assert "fork_multiple_closers_invalid" in _codes(one_fork)
    assert "fork_branch_multiple_barriers" not in _codes(one_fork)

    shared = [*_separate_fork_gates(shared_right["branches"]), left, shared_right]
    reused = execute_tool("set_pipeline", args | {"nodes": shared}, original.updated_state, _CATALOG)
    assert "fork_branch_declared_by_multiple_gates" in _codes(reused)

    separate = [*_separate_fork_gates(right["branches"]), left, right]
    repaired = execute_tool("set_pipeline", args | {"nodes": separate}, original.updated_state, _CATALOG)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_removing_only_the_stray_claim_restores_two_independent_forks() -> None:
    args = _two_barriers_args()
    _, left, right = args["nodes"]
    gates = _separate_fork_gates(["right_a", "right_b"])
    original = execute_tool("set_pipeline", args | {"nodes": [*gates, left, right]}, _empty_state(), _CATALOG)
    assert original.success
    assert "fork_branch_multiple_barriers" in _codes(original)

    repaired = execute_tool("upsert_node", right | {"branches": ["right_a", "right_b"]}, original.updated_state, _CATALOG)
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_first_stray_claim_needs_the_whole_union_roster_and_matching_input() -> None:
    args = _two_barriers_args()
    _, left, _ = args["nodes"]
    gates = _separate_fork_gates(["right_a", "right_b"])

    def submit(branches: list[str], first: str) -> Any:
        union = {"id": "merge_right", "node_type": "row_union", "input": first, "branches": branches, "on_success": "merged"}
        nodes = [*gates, left, union, _relay_call("after_union", "merged", "secondary")]
        return execute_tool("set_pipeline", args | {"nodes": nodes}, _empty_state(), _CATALOG)

    assert "fork_branch_multiple_barriers" in _codes(submit(["left_a", "right_a", "right_b"], "left_a"))
    assert "row_union_input_mismatch" in _codes(submit(["right_a", "right_b"], "left_a"))
    assert "row_union_branches_invalid" in _codes(submit(["right_a"], "right_a"))
    repaired = submit(["right_a", "right_b"], "right_a")
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_identity_branch_rename_changes_both_sides_and_preserves_the_sink() -> None:
    args = _valid_pipeline_args()

    def submit(alias: str, connection: str) -> Any:
        union = {
            "id": "merge",
            "node_type": "row_union",
            "input": connection,
            "branches": {alias: connection, "side": "side"},
            "on_success": "merged",
        }
        nodes = [_gate("split_rows", "source_out", [alias, "side"]), union, _relay_call("after_union", "merged", "main")]
        return execute_tool("set_pipeline", args | {"edges": [], "nodes": nodes}, _empty_state(), _CATALOG)

    assert "connection_sink_name_overlap" in _codes(submit("main", "main"))
    assert "row_union_branch_not_downstream" in _codes(submit("other", "main"))
    repaired = submit("other", "other")
    assert repaired.success
    assert repaired.validation.is_valid, repaired.validation.errors


def test_removing_coalesce_options_preserves_its_sink_route_only_if_resubmitted() -> None:
    state = _barrier_graph("coalesce")
    args = execute_tool("get_pipeline_state", {"component": "set_pipeline_arguments"}, state, _CATALOG).to_dict()["data"]
    merge = _model_view(state)["merge"]
    repaired_node = {key: value for key, value in merge.items() if key != "options"}
    old_keep_list = {key: value for key, value in repaired_node.items() if key != "on_success"}

    def propose(node: dict[str, Any]) -> ToolResult:
        nodes = [node if existing["id"] == node["id"] else existing for existing in args["nodes"]]
        return execute_tool("set_pipeline", args | {"nodes": nodes}, state, _CATALOG)

    dropped_sink = propose(old_keep_list)
    assert dropped_sink.success
    [dropped] = yaml.safe_load(generate_yaml(dropped_sink.updated_state))["coalesce"]
    assert "on_success" not in dropped

    kept_sink = propose(repaired_node)
    assert kept_sink.success
    assert kept_sink.validation.is_valid, kept_sink.validation.errors
    [kept] = yaml.safe_load(generate_yaml(kept_sink.updated_state))["coalesce"]
    assert kept["on_success"] == "merged"
    assert "options" not in kept
