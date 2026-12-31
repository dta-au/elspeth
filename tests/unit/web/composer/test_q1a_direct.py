"""Public argument admission is identical before every Python dispatch mode."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import SourceSpec
from elspeth.web.composer.tool_error_payloads import arg_error_payload
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tools import _empty_state


@pytest.mark.parametrize(
    ("tool", "arguments", "locations", "kind"),
    [
        ("inspect_prompt_targets", {}, [["node_id"]], "missing"),
        ("inspect_prompt_targets", {"node_id": 2}, [["node_id"]], "invalid_type"),
        ("inspect_prompt_targets", {"node_id": "absent", "extra": True}, [[]], "unexpected"),
        ("set_metadata", {"patch": {"description": 4}}, [["patch", "description"]], "invalid_type"),
        ("set_metadata", {"patch": {"description": None}}, [["patch", "description"]], "invalid_type"),
        ("set_metadata", {"patch": {"unknown": "discard"}}, [["patch"]], "unexpected"),
        ("set_output", {}, [["sink_name"], ["plugin"], ["options"]], "missing"),
        ("set_output", {"sink_name": 1, "plugin": "csv", "options": {}}, [["sink_name"]], "invalid_type"),
    ],
)
def test_refusal_retains_all_facts_across_python_modes(
    tool: str, arguments: dict[str, object], locations: list[list[str]], kind: str
) -> None:
    state, context = _empty_state(), _context()
    before = state.to_dict()
    message = f"Tool '{tool}' arguments do not match the declared schema."
    diagnostic = {"missing": "Required value is missing", "invalid_type": "Value has invalid type", "unexpected": "Unexpected value"}
    expected = {
        "success": False,
        "error_code": "schema_validation",
        "error": message,
        "validation_errors": [{"loc": loc, "msg": diagnostic[kind], "type": kind} for loc in locations],
    }
    for validate, raising in ((False, False), (True, True)):
        with pytest.raises(ToolArgumentError) as caught:
            execute_tool(
                tool,
                arguments,
                state,
                context.catalog,
                plugin_snapshot=context.plugin_snapshot,
                validate_arguments=validate,
                raise_schema_argument_errors=raising,
            )
        assert caught.value.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
        assert caught.value.code == "schema_validation"
        assert arg_error_payload(caught.value, tool) == expected
    returned = execute_tool(tool, arguments, state, context.catalog, plugin_snapshot=context.plugin_snapshot, validate_arguments=True)
    assert returned.success is False and returned.updated_state is state and returned.affected_nodes == ()
    assert returned.argument_error_category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    assert deep_thaw(returned.data) == expected
    (entry,) = returned.validation.errors
    assert (entry.error_code, entry.message) == ("schema_validation", message)
    assert state.to_dict() == before


@pytest.mark.parametrize(
    ("path", "advice", "next_paths"),
    [
        ("null", "field_path must start with '/', for example /options, or be empty for the whole component.", ["/options", ""]),
        ("/options/skip_rows", "An option that is not set has no path; read /options instead.", ["/options"]),
    ],
)
def test_a_refused_field_path_names_one_that_is_read(path: str, advice: str, next_paths: list[str]) -> None:
    context = _context()
    source = SourceSpec(plugin="csv", on_success="main", options={"path": "rows.csv"}, on_validation_failure="discard")
    state = replace(_empty_state(), sources={"rows": source})

    def read(field_path: str) -> Any:
        arguments = {"component": "source", "field_path": field_path}
        return execute_tool("get_pipeline_state", arguments, state, context.catalog, plugin_snapshot=context.plugin_snapshot)

    refused = read(path)
    assert refused.success is False
    assert refused.validation.errors[0].message.endswith(advice)
    assert all(read(next_path).success for next_path in next_paths)


@pytest.mark.parametrize(
    ("name", "remaining", "reason"),
    [
        ("get_pipeline_state", {"component": "source", "since_start": True}, "Use since_start=true without component"),
        ("get_pipeline_state", {"component": "missing"}, "Component 'missing' not found."),
        ("get_pipeline_state", {"component": "source", "offset_chars": 1}, "Inspection content changed or its hash is missing."),
        ("remove_output", {"sink_name": "missing"}, "Output 'missing' not found."),
    ],
)
def test_root_extra_repair_withheld_when_remaining_call_fails(name: str, remaining: dict[str, object], reason: str) -> None:
    state, context = _empty_state(), _context()
    with pytest.raises(ToolArgumentError) as caught:
        execute_tool(name, {**remaining, "extra": True}, state, context.catalog, plugin_snapshot=context.plugin_snapshot)

    # Follow exactly the proposed edit on the same graph before judging the instruction.
    retry = execute_tool(name, remaining, state, context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert retry.success is False and retry.updated_state is state and retry.affected_nodes == ()
    assert retry.validation.errors[0].message.startswith(reason)
    assert arg_error_payload(caught.value, name) == {
        "success": False,
        "error_code": "schema_validation",
        "error": f"Tool '{name}' arguments do not match the declared schema.",
        "validation_errors": [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}],
    }


def test_root_extra_repair_preserves_model_filter_and_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.composer.tools import generation

    monkeypatch.setattr(generation, "read_litellm_model_list", lambda: ["other/x", "example/a", "example/b"])
    state, context = _empty_state(), _context()
    remaining = {"provider": "example/", "limit": 1}
    with pytest.raises(ToolArgumentError) as caught:
        execute_tool("list_models", {**remaining, "extra": True}, state, context.catalog, plugin_snapshot=context.plugin_snapshot)
    payload = arg_error_payload(caught.value, "list_models")
    assert payload["repair_instruction"] == "Remove unsupported root properties. Allowed properties: limit, provider."
    retry = execute_tool("list_models", remaining, state, context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert retry.success is True and retry.updated_state is state
    assert deep_thaw(retry.data) == {"models": ["example/a"], "count": 2, "truncated": True}


def test_source_inspection_without_unknown_or_conflicting_fields_succeeds() -> None:
    state, context = _empty_state(), _context()
    result = execute_tool(
        "get_pipeline_state", {"component": "source", "since_start": False}, state, context.catalog, plugin_snapshot=context.plugin_snapshot
    )
    assert result.success is True and result.updated_state is state and result.affected_nodes == ()
    assert deep_thaw(result.data) == {"sources": {}}


@pytest.mark.parametrize(("validate", "raising"), [(False, False), (True, False), (True, True)])
def test_after_schema_admission_blank_name_remains_a_model_error(validate: bool, raising: bool) -> None:
    state, context = _empty_state(), _context()
    with pytest.raises(ToolArgumentError) as caught:
        execute_tool(
            "set_metadata",
            {"patch": {"name": "  "}},
            state,
            context.catalog,
            plugin_snapshot=context.plugin_snapshot,
            validate_arguments=validate,
            raise_schema_argument_errors=raising,
        )
    assert caught.value.category is ToolArgumentErrorCategory.MODEL_VALIDATION
    assert arg_error_payload(caught.value, "set_metadata") == {
        "success": False,
        "error_code": "invalid_metadata_name",
        "error": "Tool 'set_metadata' requires a nonblank patch.name.",
        "validation_errors": [{"loc": ["patch", "name"], "msg": "Value is invalid", "type": "invalid_value"}],
    }
