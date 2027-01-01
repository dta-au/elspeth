"""Private argument meaning at the registered handler boundary."""

import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

import pytest
from pydantic import BaseModel

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.core.canonical import canonical_json
from elspeth.web.composer._response_json import parse_frozen_response_json
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.admitted_arguments import project_admitted_arguments
from elspeth.web.composer.tools.binding import BoundToolCall
from elspeth.web.composer.tools.wire_projection import decode_wire_arguments
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tool_path_parity import FIXTURES
from tests.unit.web.composer.test_tools import _empty_state


def _bind(name: str, supplied: Mapping[str, Any]) -> BoundToolCall:
    declaration = _DECLARATIONS_BY_NAME[name]
    return declaration.binding.admit(
        name, ReceivedToolArguments(supplied), _empty_state(), _context(), default_effects=declaration.default_effects()
    )


def _project(name: str, supplied: Mapping[str, Any]) -> dict[str, Any]:
    arguments = _bind(name, supplied).admitted_arguments
    assert arguments is not None
    return arguments.to_dict()


def test_all_registered_models_have_a_canonical_projection() -> None:
    assert {fixture.tool_name for fixture in FIXTURES} == set(_DECLARATIONS_BY_NAME)
    for fixture in FIXTURES:
        declaration = _DECLARATIONS_BY_NAME[fixture.tool_name]
        model = declaration.binding.model.model_validate(fixture.valid_arguments)
        before = model.model_dump(exclude_unset=True)
        projection = project_admitted_arguments(model)
        assert parse_frozen_response_json(projection.values, label=fixture.tool_name) == projection.values
        document = projection.to_dict()
        assert document["supplied_paths"] == [list(path) for path in projection.supplied_paths]
        assert canonical_json(document)
        assert model.model_dump(exclude_unset=True) == before


def test_admitted_arguments_wire_text_and_fresh_containers() -> None:
    class Item(BaseModel):
        count: int

    class Arguments(BaseModel):
        sent: int = 1
        omitted: int = 2
        nested: list[Item]

    admitted = project_admitted_arguments(Arguments(sent=1, nested=[Item(count=3)]))
    first = admitted.to_dict()
    second = admitted.to_dict()
    assert json.dumps(first) == (
        '{"values": {"sent": 1, "omitted": 2, "nested": [{"count": 3}]}, "supplied_paths": [["sent"], ["nested"], ["nested", 0, "count"]]}'
    )
    assert first == second and first is not second
    assert first["values"] is not second["values"]
    left, right = first["values"]["nested"], second["values"]["nested"]
    assert isinstance(left, list) and isinstance(right, list)
    assert left is not right and left[0] is not right[0]
    assert first["supplied_paths"] is not second["supplied_paths"]
    for path, other in zip(first["supplied_paths"], second["supplied_paths"], strict=True):
        assert path is not other


def test_nested_option_arrays_and_maps_are_frozen_but_each_export_is_detached() -> None:
    patch = {"steps": [{"args": [None, False, 3, 1.25, "text"]}]}
    bound = _bind("patch_node_options", {"node_id": "step", "patch": patch})
    projection = bound.admitted_arguments
    assert projection is not None
    frozen = projection.values["patch"]
    assert isinstance(frozen, MappingProxyType)
    steps = frozen["steps"]
    assert isinstance(steps, tuple) and isinstance(steps[0], MappingProxyType)
    assert steps[0]["args"] == (None, False, 3, 1.25, "text")
    exported = projection.to_dict()["values"]
    assert isinstance(exported, dict)
    editable = exported["patch"]
    assert isinstance(editable, dict) and isinstance(editable["steps"], list)
    editable["steps"].clear()
    assert projection.to_dict() == {"values": {"node_id": "step", "patch": patch}, "supplied_paths": [["node_id"], ["patch"]]}


def test_named_selectors_bind_each_file_in_order_and_preserve_omission() -> None:
    selector = "2e9e41eb-e34d-4918-b334-3c1e9ee0f8ff"
    root = {"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard"}

    def project(**fields: object) -> dict[str, Any]:
        sources = {"left": root, "right": {**root, **fields}}
        return _project("set_pipeline", {"sources": sources, "nodes": [], "edges": [], "outputs": []})

    assert project(blob_id=selector.upper()) == project(blob_id=selector)
    assert project(blob_id=f" {selector}") != project(blob_id=selector)
    assert project(blob_id=None) != project()
    assert "blob_id" not in project()["values"]["sources"]["items"][0][1]
    assert ["sources", "right", "blob_id"] in project(blob_id=None)["supplied_paths"]


def test_model_defaults_and_wire_padding_share_one_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("elspeth.web.composer.tools.generation.read_litellm_model_list", lambda: ["example/a"])
    strict = decode_wire_arguments("list_models", ToolContractDialect.OPENAI_STRICT, {"provider": None, "limit": None})
    assert strict.wire_conformant
    default = _project("list_models", {})
    assert default == {"values": {"provider": None, "limit": 50}, "supplied_paths": []}
    assert default == _project("list_models", strict.semantic)
    assert _project("list_models", {"limit": 50.0}) == _project("list_models", {"limit": 50})
    # A default that was sent is a different spelling from one that was not.
    assert default != _project("list_models", {"limit": 50})
    assert default != _project("list_models", {"limit": 1})
    assert default != _project("list_models", {"provider": ""})
    with pytest.raises(ToolArgumentError):
        _bind("list_models", {"provider": None})


def test_refused_precondition_has_no_admission() -> None:
    refused = _bind("create_blob", {})
    assert refused.arguments is None
    assert refused.admitted_arguments is None


def test_patch_is_private_and_detached_before_the_handler_runs() -> None:
    supplied = {"patch": {"description": "private draft"}}
    bound = _bind("set_metadata", supplied)
    projected = bound.admitted_arguments
    assert projected is not None
    assert "private draft" not in repr(projected)
    assert "private draft" not in repr(bound)
    before = canonical_json(projected.to_dict())
    supplied["patch"].clear()
    copy = projected.to_dict()
    assert copy["supplied_paths"] == [["patch"], ["patch", "description"]]
    assert copy["values"]["patch"]["description"] == "private draft"
    copy.clear()
    result = bound.run(_empty_state(), _context())
    assert result.updated_state.metadata.description == "private draft"
    assert canonical_json(projected.to_dict()) == before
    assert _project("set_metadata", {"patch": {}}) != _project("set_metadata", {"patch": {"description": ""}})
    with pytest.raises(ToolArgumentError):
        _bind("set_metadata", {"patch": {"name": " "}})


def test_strict_metadata_padding_means_preserve_and_explicit_empty_means_clear() -> None:
    preserve = decode_wire_arguments("set_metadata", ToolContractDialect.OPENAI_STRICT, {"patch": {"name": None, "description": None}})
    clear = decode_wire_arguments("set_metadata", ToolContractDialect.OPENAI_STRICT, {"patch": {"name": None, "description": ""}})
    assert preserve.wire_conformant and clear.wire_conformant
    assert _project("set_metadata", preserve.semantic) == _project("set_metadata", {"patch": {}})
    assert _project("set_metadata", clear.semantic) == _project("set_metadata", {"patch": {"description": ""}})
    with pytest.raises(ToolArgumentError):
        _bind("set_metadata", {"patch": {"description": None}})


def test_splice_uses_validated_node_name_and_nested_failure_choice() -> None:
    node = {"id": " step ", "plugin": "passthrough", "options": {}}
    args = {"predecessor_id": "before", "successor_id": "after", "node": node}
    implicit = _project("splice_transform", args)
    assert implicit["values"]["node"]["id"] == "step"
    explicit = _project("splice_transform", {**args, "node": {**node, "id": "step", "on_error": None}})
    assert explicit["values"] == implicit["values"]
    assert [path for path in explicit["supplied_paths"] if path not in implicit["supplied_paths"]] == [["node", "on_error"]]


def test_merge_patch_keeps_null_as_data_and_ordinary_options_are_unordered() -> None:
    def patch(value: dict[str, Any]) -> str:
        return canonical_json(_project("patch_node_options", {"node_id": "step", "patch": value}))

    assert patch({}) != patch({"field": None})
    assert patch({"sources": {"a": 1, "b": 2}}) == patch({"sources": {"b": 2, "a": 1}})


@pytest.mark.parametrize(
    ("tool", "args", "field"),
    [
        ("set_source", {"plugin": "csv", "on_success": "rows", "options": {}}, "on_validation_failure"),
        ("set_output", {"sink_name": "dest", "plugin": "csv", "options": {}}, "on_write_failure"),
        ("upsert_node", {"node_type": "transform", "id": "step", "input": "rows"}, "on_error"),
    ],
)
def test_omitted_route_is_distinct_from_explicit_null(tool: str, args: dict[str, Any], field: str) -> None:
    omitted = _project(tool, args)
    explicit = _project(tool, {**args, field: None})
    assert omitted["values"] == explicit["values"]
    assert [path for path in explicit["supplied_paths"] if path not in omitted["supplied_paths"]] == [[field]]


def test_upsert_presence_is_part_of_the_operation() -> None:
    args = {"node_type": "transform", "id": "step", "input": "rows"}
    assert _project("upsert_node", args) != _project("upsert_node", {**args, "options": {}})
    routing = {**args, "routing_only": True}
    assert _project("upsert_node", routing) != _project("upsert_node", {**routing, "on_success": None})
    assert _project("upsert_node", routing) != _project("upsert_node", {**routing, "description": None})
    assert _project("upsert_node", {**args, "trigger": {}}) != _project("upsert_node", {**args, "trigger": {"count": None}})


def test_pipeline_order_and_nested_output_presence_survive_canonicalization() -> None:
    source = {"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard"}
    output = {"plugin": "csv", "sink_name": "out", "on_write_failure": "discard"}
    node = {"id": "join", "node_type": "row_union", "input": "a", "branches": {"a": "one", "b": "two"}}
    args = {"sources": {"left": source, "right": source}, "nodes": [node], "edges": [], "outputs": [output]}
    original = canonical_json(_project("set_pipeline", args))
    assert original != canonical_json(_project("set_pipeline", {**args, "sources": {"right": source, "left": source}}))
    explicit = _project("set_pipeline", {**args, "outputs": [{**output, "options": {}}]})
    assert ["outputs", 0, "options"] in explicit["supplied_paths"]
    assert canonical_json(explicit) != original
    reversed_node = {**node, "branches": {"b": "two", "a": "one"}}
    assert original != canonical_json(_project("set_pipeline", {**args, "nodes": [reversed_node]}))
    assert canonical_json(_project("upsert_node", node)) != canonical_json(_project("upsert_node", reversed_node))


def test_selector_aliases_share_identity_without_rewriting_the_received_model() -> None:
    selector = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    upper = _bind("get_blob_metadata", {"blob_id": selector.upper()})
    assert upper.arguments is not None and upper.arguments.model_dump() == {"blob_id": selector.upper()}
    assert upper.admitted_arguments == _bind("get_blob_metadata", {"blob_id": selector}).admitted_arguments
    assert upper.admitted_arguments != _bind("get_blob_metadata", {"blob_id": f" {selector}"}).admitted_arguments


def test_every_supplied_model_field_is_named_whatever_the_tool() -> None:
    """The presence record is generic, so a handler that starts reading presence needs no entry of its own."""

    def supplied(value: object, model: object, prefix: tuple[object, ...] = ()) -> set[tuple[object, ...]]:
        paths: set[tuple[object, ...]] = set()
        if isinstance(model, BaseModel):
            assert isinstance(value, dict)
            fields = dict(model)
            for name in value:
                paths |= {(*prefix, name)} | supplied(value[name], fields[name], (*prefix, name))
        elif isinstance(model, (list, tuple)) and isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                paths |= supplied(item, model[index], (*prefix, index))
        elif isinstance(model, dict) and isinstance(value, dict):
            for key, item in value.items():
                paths |= supplied(item, model[key], (*prefix, key))
        return paths

    nested = 0
    for fixture in FIXTURES:
        model = _DECLARATIONS_BY_NAME[fixture.tool_name].binding.model.model_validate(fixture.valid_arguments)
        expected = supplied(fixture.valid_arguments, model)
        assert set(project_admitted_arguments(model).supplied_paths) == expected, fixture.tool_name
        nested += any(len(path) > 1 for path in expected)
    assert nested
