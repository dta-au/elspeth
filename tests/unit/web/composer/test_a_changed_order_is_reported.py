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
from elspeth.web.composer.turn_effects import _changed_fields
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
        "sources": st.permutations(_NAMES) | st.sampled_from([("b", "a"), ("a", "c")]),
        "coalesce": st.permutations(_NAMES) | st.just(("a", "b")),
        "row_union": st.permutations(_NAMES),
        "nodes": st.permutations(("step", "merge", "union")),
        "outputs": st.permutations(("out", "rest")),
        "value": st.sampled_from([0, 1, False, True, "1", [1], [True], {"deep": 0}, {"deep": False}, None]),
    }
)


@given(old=_PARTS, new=_PARTS)
def test_a_change_is_reported_exactly_when_the_content_hash_differs(old: dict[str, Any], new: dict[str, Any]) -> None:
    before, after = _draft(**old), _draft(**new)
    differs = composition_content_hash(before) != composition_content_hash(after)
    diff = diff_states(before, after, baseline_validation=_NO_FINDINGS, current_validation=_NO_FINDINGS)
    assert (diff["total_changes"] > 0) == differs
    assert bool(pipeline_state_changes(before, after)["changes"]) == differs
    assert bool(_changed_fields(before, after)) == differs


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
