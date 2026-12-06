"""Composer refusals state facts without authoring a graph."""

from __future__ import annotations

import re

import pytest

from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_tools import _empty_state, execute_tool

_OLD_OUTPUT_RECIPE = (
    '{"sink_name": "main", "plugin": "text", "options": {"path": "outputs/main.txt", '
    '"schema": {"mode": "observed"}, "mode": "write", "collision_policy": "auto_increment", '
    '"field": "line_text"}, "on_write_failure": "discard"}'
)
_CONSTRUCTED_OUTPUT_TEXT = (
    '"sink_name": "main"',
    "outputs/main.txt",
    '"schema": {"mode": "observed"}',
    '"mode": "write"',
    "auto_increment",
    "line_text",
    '"on_write_failure": "discard"',
)


def _set_pipeline_with_output(output: dict[str, object], *, data_dir: str | None) -> ToolResult:
    return execute_tool(
        "set_pipeline",
        {
            "source": {
                "plugin": "csv",
                "on_success": "main",
                "options": {"path": "/data/blobs/test-session/in.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [output],
        },
        _empty_state(),
        create_catalog_service(),
        data_dir=data_dir,
        validate_arguments=True,
    )


def test_missing_output_options_refusal_names_facts_without_authoring_options() -> None:
    assert all(value in _OLD_OUTPUT_RECIPE for value in _CONSTRUCTED_OUTPUT_TEXT)
    result = _set_pipeline_with_output({"sink_name": "main", "plugin": "text", "on_write_failure": "discard"}, data_dir="/data")
    assert not result.success
    error = result.validation.errors[0]
    assert error.error_code == "plugin_options_invalid"
    assert error.rejected_component == "output:main"
    assert error.message.startswith("Output 'main': Missing options. Sink 'text' requires option keys: field, path, schema.")
    # The rejection this call received is stated as received (same text as an explicit {} output gets).
    assert "Empty options were rejected: Invalid options for sink 'text': schema: Field required." in error.message
    assert not [value for value in _CONSTRUCTED_OUTPUT_TEXT if value in error.message]
    # It names no tool: refusals reach receivers whose offer may not include one.
    assert "get_plugin_schema" not in error.message


def test_missing_output_options_refusal_claims_no_path_dependent_key() -> None:
    """Without a data directory (the MCP path) explicit write policy is not required; the refusal must not claim it."""
    result = _set_pipeline_with_output({"sink_name": "main", "plugin": "json", "on_write_failure": "discard"}, data_dir=None)
    error = result.validation.errors[0]
    assert error.error_code == "plugin_options_invalid"
    assert "requires option keys: path, schema." in error.message
    assert not re.search(r"\b(mode|collision_policy)\b(?!: Field)", error.message.split("Empty options were rejected:")[0])


@pytest.mark.parametrize("data_dir", [None, "/data"])
def test_following_the_missing_options_refusal_reaches_success(data_dir: str | None) -> None:
    """D11: the hint-following chain reaches SUCCESS on each path, every step true."""
    output: dict[str, object] = {"sink_name": "main", "plugin": "json", "on_write_failure": "discard"}
    refused = _set_pipeline_with_output(output, data_dir=data_dir)
    assert refused.validation.errors[0].error_code == "plugin_options_invalid"
    stated = re.search(r"requires option keys: ([a-z_, ]+)\.", refused.validation.errors[0].message)
    assert stated is not None
    values: dict[str, object] = {"path": "/data/outputs/test-session/main.json", "schema": {"mode": "observed"}}
    options = {key: values[key] for key in stated.group(1).split(", ")}
    step = _set_pipeline_with_output({**output, "options": options}, data_dir=data_dir)
    if data_dir is not None:
        # The Web path enforces explicit write policy; its own refusal names the key to supply.
        error = step.validation.errors[0]
        assert error.error_code == "file_sink_write_policy_invalid"
        assert "collision_policy" in error.message
        step = _set_pipeline_with_output(
            {**output, "options": {**options, "mode": "write", "collision_policy": "auto_increment"}}, data_dir=data_dir
        )
    assert step.success, step.to_dict()
