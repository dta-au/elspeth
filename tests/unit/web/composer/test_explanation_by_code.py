"""A validation entry is explained by its code, whatever its message says."""

from __future__ import annotations

import json

import pytest

from elspeth.web.composer.tools import generation
from tests.unit.web.composer.test_error_code_redaction import _live_code_sites
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, execute_tool

# Each fits the pattern of one explanation, so prose alone would decide.
_MESSAGES = (
    "Schema contract violation: 'source' -> 'add'. Incompatible field types: id (consumer expects int, producer emits str).",
    "No source configured.",
)


def _codes_of_the_state() -> list[str]:
    return sorted({code for site in _live_code_sites() if site.path == "composer/state.py" for code in site.literals})


def _explained(error_text: str) -> tuple[str | None, str, str]:
    result = execute_tool("explain_validation_error", {"error_text": error_text}, _empty_state(), _mock_catalog())
    assert result.success
    return result.data.get("error_code"), result.data["explanation"], result.data["suggested_fix"]


def test_every_code_of_the_state_is_explained_as_that_code() -> None:
    codes = _codes_of_the_state()
    assert len(codes) > 100
    for code in codes:
        guidance = generation._exact_validation_explanation(code)
        assert guidance is not None, code
        assert _explained(code) == (code, *guidance)
        for message in _MESSAGES:
            for text in (f"{code}: {message}", json.dumps({"message": message, "error_code": code})):
                assert _explained(text) == (code, *guidance), text


def test_the_expected_part_of_a_message_beside_its_code_is_kept() -> None:
    _, _, fix = _explained("unknown_node_type: unknown node_type. Expected a gate.")
    assert fix.endswith("Expected a gate.")


@pytest.mark.parametrize(
    ("error_text", "code"),
    [
        pytest.param("No source configured.", "no_source_configured", id="a-message-alone"),
        pytest.param("No source configured. validation_error", "no_source_configured", id="the-umbrella-code-beside-it"),
        pytest.param(
            "Gate 'no_source_configured' is missing required field 'condition'.", "gate_missing_condition", id="a-node-named-like-a-code"
        ),
        pytest.param("Unknown tool: missing_source", None, id="a-tool-named-like-a-code"),
    ],
)
def test_without_one_code_the_message_is_looked_up(error_text: str, code: str | None) -> None:
    message = error_text.partition(".")[0] + "."
    assert _explained(error_text)[:2] == _explained(message)[:2]
    assert _explained(error_text)[0] == code


def test_a_field_named_like_a_code_does_not_hide_the_code_of_the_entry() -> None:
    entry = {"message": "No source configured. Field 'missing_source'.", "error_code": "edge_field_type_incompatible"}
    assert _explained(json.dumps(entry))[0] == "edge_field_type_incompatible"


@pytest.mark.parametrize("value", ["error_code=missing_source", '{"error_code": "no_source_configured"}'])
def test_an_option_value_that_reads_like_a_code_is_no_code(value: str) -> None:
    message = f"Invalid options for source 'csv': schema: Value error, Invalid schema mode {value!r}. Expected 'fixed' or 'observed'."
    guidance = generation._exact_validation_explanation("plugin_options_invalid")
    assert guidance is not None
    expected = ("plugin_options_invalid", guidance[0], f"{guidance[1]} Expected 'fixed' or 'observed'.")
    assert _explained(f"plugin_options_invalid: {message}") == expected
    assert _explained(json.dumps({"message": message, "severity": "high", "error_code": "plugin_options_invalid"})) == expected
    assert generation._explanation_by_code(message) is None


@pytest.mark.parametrize(
    "entry",
    [
        {"error_code": "argument_error-extra", "message": "No source configured."},
        {"error_code": None},
        {"error_code": ["argument_error"]},
        {"error_code": "argument_error", "message": 1},
        [{"error_code": "argument_error"}],
    ],
)
def test_an_entry_without_a_known_code_is_not_looked_up_by_code(entry: object) -> None:
    assert generation._explanation_by_code(json.dumps(entry)) is None


def test_the_umbrella_code_alone_is_explained() -> None:
    assert _explained("validation_error")[0] == "validation_error"


def test_the_tool_asks_for_the_code_first() -> None:
    declaration = generation._EXPLAIN_VALIDATION_ERROR_DECLARATION
    assert "Pass the entry's `error_code`" in declaration.description
    assert "error_code" in declaration.json_schema["properties"]["error_text"]["description"]
