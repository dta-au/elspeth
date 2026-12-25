"""Contracts for the user-facing Composer tool reference."""

import itertools
import re
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.intercepted_tools import INTERCEPTED_TOOLS
from elspeth.web.composer.pipeline_planner import planner_terminal_tool_definition
from elspeth.web.composer.tools._dispatch import get_tool_definitions
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME

REPO_ROOT = Path(__file__).resolve().parents[3]
REFERENCE = REPO_ROOT / "docs/reference/composer-tools.md"


def _reference() -> str:
    return REFERENCE.read_text(encoding="utf-8")


def _table_row(section: str, first_cell: str) -> str:
    marker = f"| `{first_cell}` |"
    return next(line for line in section.splitlines() if line.startswith(marker))


def _list_item(section: str, code_name: str) -> str:
    marker = f"- A `{code_name}`"
    lines = section.splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith(marker))
    end = next((index for index in range(start + 1, len(lines)) if lines[index].startswith("- ")), len(lines))
    return " ".join(line.strip() for line in lines[start:end])


def _tool_schema(name: str) -> dict[str, Any]:
    return next(definition["parameters"] for definition in get_tool_definitions() if definition["name"] == name)


def test_reference_has_one_heading_for_each_tool() -> None:
    documented = re.findall(r"^### `([a-z_]+)`$", _reference(), flags=re.MULTILINE)

    assert sorted(documented) == sorted({*_DECLARATIONS_BY_NAME, *INTERCEPTED_TOOLS})


def _live_schemas() -> dict[str, dict[str, Any]]:
    declared = {definition["name"]: definition["parameters"] for definition in get_tool_definitions()}
    intercepted = {name: tool.model.model_json_schema() for name, tool in INTERCEPTED_TOOLS.items()}
    terminal = planner_terminal_tool_definition(dialect=ToolContractDialect.NONE)["function"]
    return {**intercepted, terminal["name"]: terminal["parameters"], **declared}


def _documented_parameters(section: str) -> dict[str, str]:
    """Parameter name to its "Required" cell, from the tool's parameter table."""
    lines = section.splitlines()
    if "| Parameter | Type | Required | Description |" not in lines:
        return {}
    start = lines.index("| Parameter | Type | Required | Description |") + 2
    rows = itertools.takewhile(lambda line: line.startswith("|"), lines[start:])
    cells = [[cell.strip() for cell in row.split("|")] for row in rows]
    return {cell[1].strip("`"): cell[3] for cell in cells}


@pytest.mark.parametrize(("tool", "schema"), sorted(_live_schemas().items()))
def test_reference_lists_the_parameters_of_the_live_schema(tool: str, schema: dict[str, Any]) -> None:
    section = _reference().split(f"\n### `{tool}`\n", maxsplit=1)[1].split("\n---\n", maxsplit=1)[0]
    documented = _documented_parameters(section)

    assert set(documented) == set(schema.get("properties", {}))
    assert {name for name, required in documented.items() if required == "**Yes**"} == set(schema.get("required", []))
    assert ("**Parameters:** None" in section) == (not documented)


def test_set_pipeline_reference_lists_the_fields_of_each_component() -> None:
    properties = _tool_schema("set_pipeline")["properties"]
    section = _reference().split("\n### `set_pipeline`\n", maxsplit=1)[1].split("\n---\n", maxsplit=1)[0]
    schemas = {
        "source": properties["source"],
        "sources": properties["sources"]["additionalProperties"],
        **{name: properties[name]["items"] for name in ("nodes", "edges", "outputs")},
    }

    for name, schema in schemas.items():
        fields = re.findall(r"\{([a-z_?, ]+)\}", _table_row(section, name))
        assert len(fields) == 1, name
        documented = [field.strip() for field in fields[0].split(",")]
        assert {field.rstrip("?") for field in documented} == set(schema["properties"]), name


def test_plugin_inventories_direct_readers_to_single_plugin_hints() -> None:
    reference = _reference()
    for tool in ("list_sources", "list_sinks"):
        section = reference.split(f"### `{tool}`", maxsplit=1)[1].split("\n### ", maxsplit=1)[0]
        returns, usage = section.split("**When to use:**", maxsplit=1)
        assert "`composer_hints`" not in returns, tool
        assert "`available`" in returns and "`prohibited`" in returns, tool
        assert "`get_plugin_schema`" in usage and "`get_plugin_assistance`" in usage, tool

    schema = reference.split("### `get_plugin_schema`", maxsplit=1)[1].split("\n### ", maxsplit=1)[0]
    assert "`composer_hints`" in schema


def test_upsert_node_reference_tracks_structural_node_schema() -> None:
    reference = _reference()
    upsert = reference.split("### `upsert_node`", maxsplit=1)[1].split("### `upsert_edge`", maxsplit=1)[0]
    node_types = _tool_schema("upsert_node")["properties"]["node_type"]["enum"]

    for node_type in node_types:
        assert f"`{node_type}`" in upsert

    for structural_field in ("branches", "timeout_seconds"):
        assert f"| `{structural_field}` |" in upsert


def test_upsert_node_reference_states_row_union_authoring_contract() -> None:
    reference = _reference()
    upsert = reference.split("### `upsert_node`", maxsplit=1)[1].split("### `upsert_edge`", maxsplit=1)[0]
    row_union_details = upsert.split("For `row_union`", maxsplit=1)[1].split("**Structural fan-in choices.**", maxsplit=1)[0]
    row_union_row = _table_row(upsert, "row_union")

    assert "| `row_union` | `branches`, `on_success` |" in row_union_row
    for contract_term in ("plugin-free", "`require_all`", "N-to-N", "declared branch order"):
        assert contract_term in row_union_row
    for routing_field in ("`input`", "`on_success`"):
        assert routing_field in row_union_details
    for excluded_field in ("`policy`", "`merge`", "`options`"):
        assert excluded_field in row_union_details


def test_reference_distinguishes_queue_row_union_and_coalesce() -> None:
    reference = _reference()

    fan_in = reference.split("**Structural fan-in choices.**", maxsplit=1)[1].split("---", maxsplit=1)[0]
    queue = _list_item(fan_in, "queue")
    row_union = _list_item(fan_in, "row_union")
    coalesce = _list_item(fan_in, "coalesce")

    assert "pass-through" in queue and "coordination" in queue
    assert "N-to-N" in row_union
    assert "N-to-1" in coalesce


def test_set_pipeline_reference_includes_current_node_inventory() -> None:
    reference = _reference()
    assert "guided" not in reference.lower()
    set_pipeline = reference.split("### `set_pipeline`", maxsplit=1)[1].split("### `clear_source`", maxsplit=1)[0]

    for node_type in _tool_schema("upsert_node")["properties"]["node_type"]["enum"]:
        assert f"`{node_type}`" in set_pipeline
    assert "timeout_seconds?" in set_pipeline
