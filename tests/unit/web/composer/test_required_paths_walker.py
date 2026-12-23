"""Required fields at the Composer schema boundary and in registered dispatch."""

from __future__ import annotations

from dataclasses import replace

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.tools._dispatch import require_arguments_conform_to_schema, require_schema_valid_arguments
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tools import _empty_state


def _assert_missing(validator: Draft202012Validator, arguments: object, *locations: tuple[str, ...]) -> None:
    with pytest.raises(ToolArgumentError) as caught:
        require_arguments_conform_to_schema("example", validator, arguments)
    assert caught.value.code == "schema_validation"
    assert caught.value.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    assert caught.value.schema_violations == tuple(SchemaViolation(loc, SchemaViolationCode.MISSING) for loc in locations)


def test_required_ancestors_and_nullable_objects() -> None:
    validator = Draft202012Validator(
        {
            "type": ["object", "null"],
            "properties": {
                "source": {
                    "type": ["object", "null"],
                    "properties": {"plugin": {"type": "string"}},
                    "required": ["plugin"],
                }
            },
            "required": ["source"],
        }
    )
    require_arguments_conform_to_schema("example", validator, None)
    require_arguments_conform_to_schema("example", validator, {"source": None})
    require_arguments_conform_to_schema("example", validator, {"source": {"plugin": "csv"}})
    _assert_missing(validator, {}, ("source",))
    _assert_missing(validator, {"source": {}}, ("source", "plugin"))


def test_optional_objects_require_children_only_when_present() -> None:
    validator = Draft202012Validator(
        {
            "type": "object",
            "properties": {
                "outer": {
                    "type": "object",
                    "properties": {
                        "inner": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"],
                        }
                    },
                }
            },
        }
    )
    require_arguments_conform_to_schema("example", validator, {})
    require_arguments_conform_to_schema("example", validator, {"outer": {}})
    require_arguments_conform_to_schema("example", validator, {"outer": {"inner": {"name": "orders"}}})
    _assert_missing(validator, {"outer": {"inner": {}}}, ("outer", "inner", "name"))


def test_union_applies_only_the_requirements_for_the_supplied_shape() -> None:
    validator = Draft202012Validator(
        {
            "type": ["array", "object", "null"],
            "properties": {"label": {"type": "string"}},
            "required": ["label"],
            "items": {
                "type": ["object", "null"],
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
            },
        }
    )
    for value in (None, [], [None, {"id": "a"}], {"label": "orders"}):
        require_arguments_conform_to_schema("example", validator, value)
    _assert_missing(validator, {}, ("label",))
    _assert_missing(validator, [None, {}, {"id": "b"}, {}], ("index", "id"), ("index", "id"))


def test_optional_object_inside_required_array_is_checked_per_item() -> None:
    validator = Draft202012Validator(
        {
            "type": "object",
            "required": ["nodes"],
            "properties": {
                "nodes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "details": {
                                "type": "object",
                                "properties": {"name": {"type": "string"}},
                                "required": ["name"],
                            },
                        },
                        "required": ["id"],
                    },
                }
            },
        }
    )
    require_arguments_conform_to_schema("example", validator, {"nodes": []})
    require_arguments_conform_to_schema("example", validator, {"nodes": [{"id": "a"}, {"id": "b", "details": {"name": "B"}}]})
    _assert_missing(validator, {}, ("nodes",))
    # The public location masks numeric indices. Preserve multiplicity and item order.
    _assert_missing(
        validator,
        {"nodes": [{"id": "a"}, {}, {"id": "b", "details": {}}, {}]},
        ("nodes", "index", "id"),
        ("nodes", "index", "details", "name"),
        ("nodes", "index", "id"),
    )


@pytest.mark.parametrize("raw_type", [[], ["object", "object"], ["object", 3], {"object"}, "record"])
def test_invalid_type_metadata_is_refused_when_the_tool_is_declared(raw_type: object) -> None:
    schema = {"type": "object", "properties": {"source": {"type": raw_type}}, "additionalProperties": False}
    with pytest.raises(ValueError, match="not a valid JSON Schema") as caught:
        replace(_DECLARATIONS_BY_NAME["list_sources"], json_schema=schema)
    assert isinstance(caught.value.__cause__, SchemaError)


def test_set_pipeline_dispatch_checks_only_present_inline_blob_fields() -> None:
    source = {"plugin": "text", "on_success": "rows", "on_validation_failure": "discard"}
    arguments = {"source": source, "nodes": [], "edges": [], "outputs": []}
    require_schema_valid_arguments("set_pipeline", arguments)
    require_schema_valid_arguments("set_pipeline", {**arguments, "source": {**source, "inline_blob": None}})

    incomplete = {**source, "inline_blob": {"filename": "orders.txt"}}
    state, context = _empty_state(), _context()
    with pytest.raises(ToolArgumentError) as caught:
        execute_tool("set_pipeline", {**arguments, "source": incomplete}, state, context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert caught.value.code == "schema_validation"
    assert caught.value.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    assert caught.value.schema_violations == (
        SchemaViolation(("source", "inline_blob", "mime_type"), SchemaViolationCode.MISSING),
        SchemaViolation(("source", "inline_blob", "content"), SchemaViolationCode.MISSING),
    )
