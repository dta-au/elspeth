"""Policy-owned discovery response contracts."""

import json

import pytest
from jsonschema import Draft202012Validator

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.web.composer.planner_authoring_aids import PlannerPluginContract
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.provider_discovery_response import argument_error_response
from elspeth.web.composer.response_contracts import AdmittedResponse


def test_planner_plugin_contract_preserves_owned_encoding_bytes() -> None:
    contract = PlannerPluginContract(
        "transform/example", "known-hash", {"type": "object", "properties": {}}, {"fields": []}, (ComposerHint("hint é"),)
    )
    expected = {
        "plugin_id": "transform/example",
        "schema_hash": "known-hash",
        "json_schema": {"type": "object", "properties": {}},
        "knob_schema": {"fields": []},
        "composer_hints": [{"text": "hint é", "requires_tools": []}],
        "aggregation_output_modes": [],
        "usage_when_not_to_use": None,
        "web_config_authority": "user_configurable",
        "secret_requirements": [],
    }
    payload = contract.to_dict()
    assert json.dumps(payload) == json.dumps(expected)
    schema = payload["json_schema"]
    assert isinstance(schema, dict)
    schema["properties"]["extra"] = {"type": "string"}
    assert json.dumps(contract.to_dict()) == json.dumps(expected)


def test_planner_plugin_contract_rejects_string_hints_at_construction() -> None:
    with pytest.raises(TypeError, match="composer_hints must contain ComposerHint instances"):
        PlannerPluginContract("transform/example", "known-hash", {"type": "object", "properties": {}}, {"fields": []}, ("hint é",))


@pytest.mark.parametrize(
    ("code", "category"),
    [("semantic_rule", ToolArgumentErrorCategory.SEMANTIC_RULE), ("schema_validation", ToolArgumentErrorCategory.SCHEMA_SHAPE)],
)
def test_argument_error_projection_preserves_exact_bytes(code, category):
    error = ToolArgumentError(argument="content", expected="a string", actual_type="int", code=code, category=category)
    response = argument_error_response(error, "get_plugin_schema")
    assert error.category is category
    expected = {
        "success": False,
        "error_code": code,
        "error": (
            "Tool 'get_plugin_schema' arguments do not match the declared schema."
            if code == "schema_validation"
            else f"Tool 'get_plugin_schema' failed: {error.safe_message}"
        ),
    }
    assert not isinstance(response, AdmittedResponse)
    first = response.to_wire()
    second = response.to_wire()
    assert type(first) is type(second) is dict
    assert first == second and first is not second
    assert json.dumps(first) == json.dumps(expected)


@pytest.mark.parametrize(
    ("arguments", "loc", "code", "message", "category"),
    [
        (
            {"plugin_type": "node", "name": "ok"},
            ["plugin_type"],
            "invalid_choice",
            "Value is not an allowed choice",
            ToolArgumentErrorCategory.SCHEMA_SHAPE,
        ),
        (
            {"plugin_type": "source", "name": 19},
            ["name"],
            "invalid_type",
            "Value has invalid type",
            ToolArgumentErrorCategory.SCHEMA_SHAPE,
        ),
        (
            {"plugin_type": "source", "name": "PRIVATE_REJECTED_VALUE"},
            ["name"],
            "out_of_bounds",
            "Value is outside allowed bounds",
            ToolArgumentErrorCategory.SCHEMA_BOUND,
        ),
        (
            {"plugin_type": "source", "name": "ok", "PRIVATE_API_KEY_CANARY": "PRIVATE_REJECTED_VALUE"},
            [],
            "unexpected",
            "Unexpected value",
            ToolArgumentErrorCategory.SCHEMA_SHAPE,
        ),
        (
            {"plugin_type": "source", "name": "ok", "options": {"PRIVATE_API_KEY_CANARY": "PRIVATE_REJECTED_VALUE"}},
            ["options", "item"],
            "invalid_type",
            "Value has invalid type",
            ToolArgumentErrorCategory.SCHEMA_SHAPE,
        ),
        ([], [], "invalid_type", "Value has invalid type", ToolArgumentErrorCategory.SCHEMA_SHAPE),
    ],
    ids=["choice", "type", "bound", "unknown-root", "unknown-mapping-key", "malformed-root"],
)
def test_argument_error_projection_keeps_closed_repair_facts_without_private_input(arguments, loc, code, message, category):
    from elspeth.web.composer.tools._dispatch import require_arguments_conform_to_schema

    schema = {
        "type": "object",
        "properties": {
            "plugin_type": {"type": "string", "enum": ["source", "transform", "sink"]},
            "name": {"type": "string", "maxLength": 4},
            "options": {"type": "object", "additionalProperties": {"type": "integer"}},
        },
        "required": ["plugin_type", "name"],
        "additionalProperties": False,
    }
    with pytest.raises(ToolArgumentError) as caught:
        require_arguments_conform_to_schema("get_plugin_schema", Draft202012Validator(schema), arguments)
    error = caught.value
    error.__cause__ = RuntimeError("PRIVATE_CAUSE_CANARY")

    response = argument_error_response(error, "get_plugin_schema")
    entry = response.to_wire()
    assert error.category is category and "error_category" not in entry
    assert entry["error_code"] == "schema_validation"
    assert entry["validation_errors"] == [{"loc": loc, "msg": message, "type": code}]
    encoded = json.dumps(response.to_wire())
    assert "PRIVATE_" not in encoded
    entry["validation_errors"][0]["loc"].append("MUTATED_WIRE")
    assert "MUTATED_WIRE" not in json.dumps(response.to_wire())


def test_argument_error_projection_marks_over_budget_without_leaking_values():
    from elspeth.web.composer.tools._dispatch import require_arguments_conform_to_schema

    with pytest.raises(ToolArgumentError) as caught:
        require_arguments_conform_to_schema(
            "get_plugin_schema",
            Draft202012Validator({"type": "array", "items": {"type": "integer"}}),
            ["PRIVATE_REJECTED_VALUE"] * 9,
        )
    entry = argument_error_response(caught.value, "get_plugin_schema").to_wire()
    assert entry["validation_errors"] == [{"loc": [], "msg": "Validation produced more than 8 errors", "type": "truncated"}]
    assert "PRIVATE_" not in json.dumps(entry)
