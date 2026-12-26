"""Current stored nodes are admitted without reauthoring a graph draft."""

from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType
from typing import Any, assert_type

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.config import CoalesceSettings
from elspeth.web.composer.pipeline_proposal import owned_composition_state_authority, restore_owned_composition_state_authority
from elspeth.web.composer.state import CompositionState, NodeSpec, NodeType, PipelineMetadata


def _node(**fields: object) -> dict[str, object]:
    return {
        "id": "gate",
        "node_type": "gate",
        "plugin": None,
        "input": "incoming",
        "on_success": None,
        "on_error": "discard",
        "options": {},
        **fields,
    }


def _state(node: NodeSpec) -> CompositionState:
    return CompositionState(nodes=(node,), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


@pytest.mark.parametrize("field", list(_node()))
def test_node_requires_all_current_writer_fields(field: str) -> None:
    payload = _node()
    del payload[field]
    with pytest.raises(KeyError) as missing:
        NodeSpec.from_dict(payload)
    assert missing.value.args == (field,)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("id", 17, r"node\.id must be text"),
        ("node_type", "unknown-kind", r"node\.node_type must be a known composer node kind"),
        ("plugin", 17, r"node\.plugin must be text"),
        ("input", None, r"node\.input must be text"),
        ("on_success", 17, r"node\.on_success must be text"),
        ("on_error", 17, r"node\.on_error must be text"),
        ("options", [17], r"node\.options must be an object"),
        ("condition", False, r"node\.condition must be text"),
        ("routes", {"true": False}, r"node\.routes must have text values"),
        ("fork_to", "not-an-array", r"node\.fork_to must be an array"),
        ("fork_to", [False], r"node\.fork_to entry must be text"),
        ("branches", [False], r"node\.branches entry must be text"),
        ("branches", {"left": 17}, r"node\.branches must have text values"),
        ("policy", None, r"node\.policy must be omitted"),
        ("merge", 17, r"node\.merge must be text"),
        ("trigger", {"outside": object()}, r"node\.trigger must contain only finite JSON values"),
        ("trigger", None, r"node\.trigger must be omitted"),
        ("output_mode", False, r"node\.output_mode must be text"),
        ("expected_output_count", 1.5, r"node\.expected_output_count must be an integer"),
        ("timeout_seconds", True, r"node\.timeout_seconds must be a finite number"),
        ("timeout_seconds", float("inf"), r"node\.timeout_seconds must be a finite number"),
        ("scope_policy", False, r"node\.scope_policy must be text"),
        ("unknown", 17, r"node contains undeclared fields"),
    ],
)
def test_node_refuses_malformed_fields_before_constructing(field: str, value: object, message: str) -> None:
    class NeverConstructed(NodeSpec):
        def __post_init__(self) -> None:
            pytest.fail("gross wire type violation reached owned node construction")

    with pytest.raises(ValueError, match=message):
        NeverConstructed.from_dict(_node(**{field: value}))


def test_node_restore_keeps_falsey_values_nullable_slots_and_integer_representation() -> None:
    raw = _node(
        condition="",
        routes={},
        fork_to=[],
        branches=[],
        policy="",
        merge="",
        trigger={},
        output_mode="",
        expected_output_count=0,
        timeout_seconds=0,
        description="",
        scope_name="",
        scope_opener="",
        scope_policy="",
    )

    class DerivedNode(NodeSpec):
        pass

    restored = DerivedNode.from_dict(raw)
    assert type(restored) is DerivedNode
    assert_type(restored.id, str)
    assert_type(restored.plugin, str | None)
    assert type(restored.routes) is MappingProxyType
    assert type(restored.timeout_seconds) is int
    assert _state(restored).to_dict()["nodes"] == [raw]
    assert type(_state(restored).to_dict()["nodes"][0]["timeout_seconds"]) is int


def test_current_row_union_branches_preserve_order_and_invalid_duplicate_draft() -> None:
    base = NodeSpec.from_dict(_node())
    authored = replace(base, node_type="row_union", branches=("right", "left"))
    canonical = _state(authored).to_dict()["nodes"][0]
    assert canonical["branches"] == {"right": "right", "left": "left"}
    restored = NodeSpec.from_dict(canonical)
    assert list(restored.branches or ()) == ["right", "left"]
    with pytest.raises(ValueError, match="stored distinct row-union branches must be an object"):
        NodeSpec.from_dict({**canonical, "branches": ["right", "left"]})
    duplicate = NodeSpec.from_dict({**canonical, "branches": ["right", "right"]})
    assert duplicate.branches == ("right", "right")
    assert _state(duplicate).to_dict()["nodes"][0]["branches"] == ["right", "right"]


@pytest.mark.parametrize("branches", ["ab", {"z", "a"}, ("valid", 17)], ids=["string", "set", "non-text-entry"])
def test_direct_row_union_refuses_non_array_or_non_text_before_normalization(branches: Any) -> None:
    base = NodeSpec.from_dict(_node())
    with pytest.raises(ValueError, match=r"node\.branches (must be an array or object|entries must be text)"):
        replace(base, node_type="row_union", branches=branches)


def test_direct_row_union_preserves_array_order_and_duplicate_tuple_identity() -> None:
    base = NodeSpec.from_dict(_node())
    repeated = ("z", "z", "a")
    duplicate = replace(base, node_type="row_union", branches=repeated)
    assert duplicate.branches is repeated
    authored: Any = ["z", "a"]
    ordered = replace(base, node_type="row_union", branches=authored)
    assert list(ordered.branches or ()) == ["z", "a"]


def _construct_authored_node(
    construction: str, node_type: NodeType, branches: tuple[str, ...], *, policy: str | None = None, merge: str | None = None
) -> NodeSpec:
    if construction == "replace":
        return replace(NodeSpec.from_dict(_node()), node_type=node_type, branches=branches, policy=policy, merge=merge)
    assert construction == "direct"
    return NodeSpec("joiner", node_type, None, "right", None, None, {}, None, None, None, branches, policy, merge)


@pytest.mark.parametrize("construction", ["direct", "replace"])
@pytest.mark.parametrize(("policy", "merge"), [(None, None), ("first", None), (None, "nested"), ("first", "nested")])
def test_coalesce_constructor_records_only_omitted_defaults(construction: str, policy: str | None, merge: str | None) -> None:
    node = _construct_authored_node(construction, "coalesce", ("right", "left"), policy=policy, merge=merge)
    assert node.policy == (CoalesceSettings.model_fields["policy"].default if policy is None else policy)
    assert node.merge == (CoalesceSettings.model_fields["merge"].default if merge is None else merge)
    assert NodeSpec.from_dict(_state(node).to_dict()["nodes"][0]) == node


@pytest.mark.parametrize("construction", ["direct", "replace"])
@pytest.mark.parametrize("branches", [("right", "left"), (), ("right", "right", "left")], ids=["ordered", "empty", "duplicates"])
def test_row_union_constructor_normalizes_only_distinct_sequences(construction: str, branches: tuple[str, ...]) -> None:
    node = _construct_authored_node(construction, "row_union", branches)
    if branches == ("right", "right", "left"):
        assert node.branches == branches
    else:
        assert type(node.branches) is MappingProxyType
        assert tuple(node.branches.items()) == tuple((branch, branch) for branch in branches)
    assert NodeSpec.from_dict(_state(node).to_dict()["nodes"][0]) == node


def test_authored_coalesce_defaults_are_written_and_stale_authority_is_refused() -> None:
    authored = replace(NodeSpec.from_dict(_node()), node_type="coalesce", branches=("left", "right"))
    state = _state(authored)
    canonical = state.to_dict()["nodes"][0]
    assert canonical["merge"] == CoalesceSettings.model_fields["merge"].default
    assert canonical["policy"] == CoalesceSettings.model_fields["policy"].default
    assert NodeSpec.from_dict(canonical) == authored
    incomplete = dict(canonical)
    del incomplete["merge"]
    with pytest.raises(ValueError, match="must carry its explicit policy and merge"):
        NodeSpec.from_dict(incomplete)
    authority = {**owned_composition_state_authority(state), "nodes": [incomplete]}
    with pytest.raises(AuditIntegrityError, match="does not round-trip under the current composer state normalisation"):
        restore_owned_composition_state_authority(authority, version=1)
