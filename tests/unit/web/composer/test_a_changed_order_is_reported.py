"""Every comparison of two drafts reports what their content hash tells apart, and nothing else.

The hash covers the order of the sources and of the branches of a merge. A
report that is silent about it tells the user that nothing changed, although
the next run can give other values.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.state import CompositionState, ValidationSummary
from elspeth.web.composer.tools._common import diff_states
from elspeth.web.composer.tools.state_responses import pipeline_state_changes
from elspeth.web.composer.turn_effects import _changed_fields, authored_state_hash
from tests.unit.web.composer.test_tools import _mock_catalog, execute_tool

_NAMES = ("b", "a", "c")
_NO_FINDINGS = ValidationSummary(is_valid=True, errors=())


def _node(node_id: str, node_type: str, branches: Sequence[str] | None, options: Mapping[str, Any]) -> dict[str, Any]:
    node = {
        "id": node_id,
        "node_type": node_type,
        "plugin": None if branches else "passthrough",
        "input": f"{node_id}_in",
        "on_success": "out",
        "on_error": "discard",
        "options": dict(options),
        "branches": {name: f"{name}_out" for name in branches} if branches else None,
        "policy": "require_all" if branches else None,
        "merge": "union" if node_type == "coalesce" else None,
    }
    return {key: value for key, value in node.items() if value is not None or key == "plugin"}


def _draft(
    *,
    sources: Sequence[str] = _NAMES,
    coalesce: Sequence[str] = _NAMES,
    row_union: Sequence[str] = _NAMES,
    nodes: Sequence[str] = ("step", "merge", "union"),
    outputs: Sequence[str] = ("out", "rest"),
    value: object = 1,
) -> CompositionState:
    made = {
        "step": _node("step", "transform", None, {"value": value}),
        "merge": _node("merge", "coalesce", coalesce, {}),
        "union": _node("union", "row_union", row_union, {}),
    }
    return CompositionState.from_dict(
        {
            "version": 1,
            "metadata": {"name": "Order", "description": ""},
            "sources": {
                name: {"plugin": "csv", "on_success": name, "options": {"path": f"{name}.csv"}, "on_validation_failure": "discard"}
                for name in sources
            },
            "nodes": [made[name] for name in nodes],
            "edges": [],
            "outputs": [{"name": name, "plugin": "csv", "options": {}, "on_write_failure": "discard"} for name in outputs],
        }
    )


_PARTS = st.fixed_dictionaries(
    {
        "sources": st.permutations(_NAMES) | st.sampled_from([("b", "a"), ("a", "c"), ("b", "e", "a", "d"), ("b", "a", "d", "e")]),
        "coalesce": st.permutations(_NAMES) | st.sampled_from([("a", "b"), ("b", "a", "c", "e", "d")]),
        "row_union": st.permutations(_NAMES),
        "nodes": st.permutations(("step", "merge", "union")),
        "outputs": st.permutations(("out", "rest")),
        "value": st.sampled_from([0, 1, 1.0, -0.0, False, True, "1", [1], [True], {"deep": 0}, {"deep": False}, None]),
    }
)


@given(old=_PARTS, new=_PARTS)
def test_a_change_is_reported_exactly_when_the_content_hash_differs(old: dict[str, Any], new: dict[str, Any]) -> None:
    # One part at a time as well, so that no other edit hides a missed one.
    for changed in ({part: new[part]} for part in new):
        _compare(_draft(**old), _draft(**{**old, **changed}))
    _compare(_draft(**old), _draft(**new))


def _compare(before: CompositionState, after: CompositionState) -> None:
    differs = composition_content_hash(before) != composition_content_hash(after)
    diff = diff_states(before, after, baseline_validation=_NO_FINDINGS, current_validation=_NO_FINDINGS)
    changes = pipeline_state_changes(before, after)["changes"]
    assert (diff["total_changes"] > 0) == differs
    assert bool(changes) == differs
    assert bool(_changed_fields(before, after)) == differs
    assert (authored_state_hash(before) != authored_state_hash(after)) == differs
    assert _names_after(list(before.sources), changes, ("sources",), "sources_order") == list(after.sources)
    for node_id in ("merge", "union"):
        branches = {node.id: list(node.branches or ()) for node in (*before.nodes, *after.nodes)}
        kept = next(list(node.branches or ()) for node in before.nodes if node.id == node_id)
        assert _names_after(kept, changes, ("nodes", node_id, "branches"), "branches_order") == branches[node_id]


def _names_after(names: list[str], changes: list[Any], parent: tuple[str, ...], order: str) -> list[str]:
    """The names a reader has who applies the changes in the order they stand in."""
    for change in changes:
        path = tuple(change["path"])
        if path == (*parent[:-1], order):
            names = change["value"]
        elif path[:-1] == parent and change["operation"] == "remove":
            names = [name for name in names if name != path[-1]]
        elif path[:-1] == parent and path[-1] not in names:
            names = [*names, path[-1]]
    return names


def _reported(before: CompositionState, after: CompositionState) -> tuple[dict[str, Any], list[Any], tuple[str, ...]]:
    diff = execute_tool("diff_pipeline", {}, after, _mock_catalog(), baseline=before, baseline_kind="request_start").to_dict()["data"]
    changes = execute_tool(
        "get_pipeline_state", {"since_start": True}, after, _mock_catalog(), baseline=before, baseline_kind="request_start"
    ).to_dict()["data"]["changes"]
    return diff, changes, _changed_fields(before, after)


def test_another_order_of_the_sources_is_named_in_the_declared_order() -> None:
    diff, changes, fields = _reported(_draft(), _draft(sources=("c", "b", "a")))
    assert (diff["order_changed"], diff["sources_changed"], diff["total_changes"]) == (["sources"], False, 1)
    assert changes == [{"operation": "set", "path": ["sources_order"], "value": ["c", "b", "a"]}]
    assert fields == ("sources_order",)


@pytest.mark.parametrize(("merge", "node_id"), [("coalesce", "merge"), ("row_union", "union")])
def test_another_order_of_the_branches_is_a_change_of_the_merge(merge: str, node_id: str) -> None:
    diff, changes, fields = _reported(_draft(), _draft(**{merge: ("c", "b", "a")}))
    assert (diff["nodes"]["modified"], diff["total_changes"], "order_changed" in diff) == ([node_id], 1, False)
    assert changes == [{"operation": "set", "path": ["nodes", node_id, "branches_order"], "value": ["c", "b", "a"]}]
    assert fields == (f"nodes.{node_id}.branches_order",)


@pytest.mark.parametrize(("before", "after"), [(1, True), (True, 1), (0, False), ([0], [False])])
def test_a_number_and_a_truth_value_are_two_values(before: object, after: object) -> None:
    diff, changes, fields = _reported(_draft(value=before), _draft(value=after))
    assert (diff["nodes"]["modified"], len(changes), fields) == (["step"], 1, ("nodes.step.options.value",))


@pytest.mark.parametrize("sources", [("b", "a", "c", "d"), ("b", "c")])
def test_a_source_added_at_the_end_or_removed_is_no_other_order(sources: tuple[str, ...]) -> None:
    diff, changes, fields = _reported(_draft(), _draft(sources=sources))
    assert "order_changed" not in diff
    assert "sources_order" not in json.dumps([changes, fields])


def test_the_place_of_a_source_added_before_others_is_reported_once() -> None:
    diff, changes, fields = _reported(_draft(), _draft(sources=("d", "b", "a", "c")))
    assert (diff["sources"]["added"], diff["total_changes"], "order_changed" in diff) == (["d"], 1, False)
    assert {"operation": "set", "path": ["sources_order"], "value": ["d", "b", "a", "c"]} in changes
    assert "sources_order" in fields


@pytest.mark.parametrize("part", ["sources", "coalesce", "row_union"])
@pytest.mark.parametrize(("names", "named"), [((*_NAMES, "e", "d"), True), ((*_NAMES, "d", "e"), False)])
def test_two_names_added_at_the_end_are_told_apart_by_their_order(part: str, names: tuple[str, ...], named: bool) -> None:
    before, after = _draft(), _draft(**{part: names})
    _compare(before, after)
    assert ("_order" in json.dumps(pipeline_state_changes(before, after))) == named


def test_the_branches_of_a_node_that_is_no_merge_have_no_order() -> None:
    def draft(branches: Sequence[str]) -> CompositionState:
        state = _draft().to_dict()
        state["nodes"][0]["branches"] = {name: name for name in branches}
        return CompositionState.from_dict(state)

    _compare(draft(("a", "b")), draft(("b", "a")))


def test_a_draft_with_one_name_twice_does_not_differ_from_itself() -> None:
    state = _draft().to_dict()
    state["nodes"].append({**state["nodes"][1], "branches": {"c": "c_out", "a": "a_out"}})
    draft = CompositionState.from_dict(state)
    diff = diff_states(draft, draft, baseline_validation=_NO_FINDINGS, current_validation=_NO_FINDINGS)
    assert (diff["total_changes"], _changed_fields(draft, draft)) == (0, ())


@pytest.mark.parametrize(
    ("place", "edit"),
    [
        (0, {"branches": {"b": "b_out", "a": "a_out"}}),
        (1, {"branches": {"b": "b_out", "a": "a_out"}}),
        (0, {"on_success": "rest"}),
        (1, {"on_success": "rest"}),
    ],
)
def test_an_edit_of_either_of_two_nodes_with_one_id_is_reported(place: int, edit: dict[str, Any]) -> None:
    merge = _node("merge", "coalesce", ("a", "b"), {})

    def draft(*merges: dict[str, Any]) -> CompositionState:
        return CompositionState.from_dict({**_draft().to_dict(), "nodes": list(merges)})

    before = draft(merge, merge)
    after = draft(*({**merge, **edit} if index == place else merge for index in range(2)))
    for old, new in ((before, after), (before, draft(merge)), (draft(merge), before)):
        diff = diff_states(old, new, baseline_validation=_NO_FINDINGS, current_validation=_NO_FINDINGS)
        assert (diff["nodes"]["modified"], diff["total_changes"]) == (["merge"], 1)


def test_an_empty_branch_map_that_is_filled_is_reported_once() -> None:
    def draft(branches: dict[str, str]) -> CompositionState:
        state = _draft().to_dict()
        state["nodes"][1]["branches"] = branches
        return CompositionState.from_dict(state)

    changes = pipeline_state_changes(draft({}), draft({"z": "z_out", "a": "a_out"}))["changes"]
    assert [(change["path"], list(change["value"])) for change in changes] == [(["nodes", "merge", "branches"], ["z", "a"])]


def test_a_step_added_between_others_does_not_reorder_them() -> None:
    diff, _, _ = _reported(_draft(nodes=("step", "union")), _draft())
    assert (diff["nodes"]["added"], diff["total_changes"], "order_changed" in diff) == (["merge"], 1, False)


def test_an_unchanged_order_adds_nothing_to_a_result() -> None:
    diff, changes, fields = _reported(_draft(), _draft(value=2))
    assert json.dumps(diff) == (
        '{"from_version": 1, "sources_changed": false, "metadata_changed": false, '
        '"nodes": {"added": [], "removed": [], "modified": ["step"]}, "edges": {"added": [], "removed": [], "modified": []}, '
        '"outputs": {"added": [], "removed": [], "modified": []}, "baseline_kind": "request_start", '
        '"warnings_introduced": [], "warnings_resolved": [], "total_changes": 1}'
    )
    assert json.dumps(changes) == '[{"operation": "set", "path": ["nodes", "step", "options", "value"], "value": 2}]'
    assert fields == ("nodes.step.options.value",)
