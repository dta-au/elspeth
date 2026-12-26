"""Prove open persisted options are JSON, not a plugin-specific schema."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any, assert_type

import pytest

from elspeth.contracts.composer_state import CompositionJsonObject
from elspeth.web.composer._state_json import admit_composition_json_object, project_composition_json_object
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec


def _state(options: Mapping[str, Any] | None = None) -> CompositionState:
    source = SourceSpec("not_registered", "rows", {}, "discard")
    node = NodeSpec.from_dict(
        {"id": "gate", "node_type": "gate", "plugin": None, "input": "rows", "on_success": None, "on_error": "discard", "options": {}}
    )
    output = OutputSpec("out", "json", {}, "discard")
    state = CompositionState(source=source, nodes=(node,), edges=(), outputs=(output,), metadata=PipelineMetadata(), version=1)
    if options is None:
        return state
    return replace(
        state,
        sources={"source": replace(source, options=options)},
        nodes=(replace(node, options=options, trigger=options),),
        outputs=(replace(output, options=options),),
    )


def test_all_open_objects_keep_the_exact_json_shape_and_order_and_are_detached() -> None:
    original = {"z": [1, 1.0, False, None, {"child": "not an installed plugin option"}], "a": {}}
    assert admit_composition_json_object(original, "options") is original
    state = _state(original)
    raw = state.to_dict()
    source_options = raw["sources"]["source"]["options"]
    assert_type(source_options, CompositionJsonObject)
    for observed in (source_options, raw["nodes"][0]["options"], raw["nodes"][0]["trigger"], raw["outputs"][0]["options"]):
        assert json.dumps(observed, separators=(",", ":")) == json.dumps(original, separators=(",", ":"))
    restored = CompositionState.from_dict(raw)
    assert restored == state
    assert json.dumps(restored.to_dict()) == json.dumps(raw)
    assert type(restored.sources["source"].options) is MappingProxyType
    assert type(restored.nodes[0].options["z"][1]) is float
    assert type(source_options["z"]) is list
    source_options["z"].append("changed")
    assert json.dumps(state.to_dict()["sources"]["source"]["options"]) == json.dumps(original)


@pytest.mark.parametrize("section", ["source", "node", "trigger", "output"])
@pytest.mark.parametrize("invalid", [object(), {16: "not text"}, (1, 2), [float("inf")]], ids=["opaque", "nested-key", "tuple", "infinity"])
def test_open_objects_reject_non_json_at_each_restore_boundary(section: str, invalid: object) -> None:
    raw = _state().to_dict()
    bad = {"arbitrary": invalid}
    if section == "source":
        raw["sources"]["source"]["options"] = bad
    elif section == "node":
        raw["nodes"][0]["options"] = bad
    elif section == "trigger":
        raw["nodes"][0]["trigger"] = bad
    else:
        raw["outputs"][0]["options"] = bad
    with pytest.raises(ValueError, match="must contain only finite JSON values and text object keys"):
        CompositionState.from_dict(raw)


@pytest.mark.parametrize("invalid", [object(), {16: "not text"}, {"a", "b"}, float("nan")], ids=["opaque", "nested-key", "set", "nan"])
def test_wire_projection_does_not_reinterpret_unchecked_python_option_values(invalid: object) -> None:
    state = _state({"bad": invalid})
    with pytest.raises(ValueError, match=r"source\.options must (contain only finite JSON values|be an object with text keys)"):
        state.to_dict()


def test_recursive_objects_fail_without_rejecting_ordinary_shared_values() -> None:
    raw: dict[str, Any] = {}
    raw["recursive"] = raw
    with pytest.raises(ValueError, match="must contain only finite JSON"):
        SourceSpec.from_dict({"plugin": "csv", "on_success": "rows", "options": raw, "on_validation_failure": "discard"})
    with pytest.raises(ValueError, match="contains a recursive JSON value"):
        project_composition_json_object(raw, "source.options")

    shared = {"ordered": [1.0]}
    acyclic = {"right": shared, "left": shared}
    assert admit_composition_json_object(acyclic, "source.options") is acyclic
    output = project_composition_json_object(acyclic, "source.options")
    assert json.dumps(output) == json.dumps(acyclic)
    assert output["right"] is not output["left"]


def test_deep_current_configuration_does_not_gain_a_recursion_limit() -> None:
    nested: dict[str, Any] = {"array": [1.0, 1.0, {"end": False}]}
    for _ in range(500):
        nested = {"next": nested}
    assert admit_composition_json_object(nested, "source.options") is nested
    authored = _state(nested)
    written = authored.to_dict()
    restored = CompositionState.from_dict(written)
    assert json.dumps(restored.to_dict()["sources"]["source"]["options"]) == json.dumps(nested)
