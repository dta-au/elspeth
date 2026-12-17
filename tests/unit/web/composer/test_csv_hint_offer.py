"""The CSV header-mapping hint needs source inspection in the receiving offer."""

from __future__ import annotations

import json

from elspeth.composer_mcp.server import _build_tool_defs
from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin, ToolResultVariant
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.hint_projection import project_request_messages, project_wire_result
from elspeth.web.composer.tools import execute_tool
from elspeth.web.composer.tools._dispatch import get_tool_definitions
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_tools import _empty_state


def test_csv_header_mapping_hint_requires_inspect_source_in_the_receiving_offer() -> None:
    tool = "get_plugin_schema"
    result = execute_tool(tool, {"plugin_type": "source", "name": "csv"}, _empty_state(), create_catalog_service())
    original = serialize_admitted_discovery_result(admit_discovery_result(tool, result))
    payload = json.loads(original)
    [header_hint] = [
        hint["text"] for hint in payload["data"]["composer_hints"] if hint["text"].startswith("inspect_source returns raw observed_headers")
    ]

    mcp_offer = frozenset(definition["name"] for definition in _build_tool_defs())
    assert tool in mcp_offer
    assert "inspect_source" not in mcp_offer
    mcp_result = project_wire_result(payload, mcp_offer, tool, ToolResultVariant.COMPLETED)
    assert header_hint not in mcp_result["data"]["composer_hints"]

    web_offer = frozenset(definition["name"] for definition in get_tool_definitions())
    assert "inspect_source" in web_offer
    [web_message] = project_request_messages(
        [
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": original,
                TOOL_RESULT_ORIGIN_KEY: ToolResultOrigin(tool, ToolResultVariant.COMPLETED),
            }
        ],
        web_offer,
    )
    assert header_hint in json.loads(web_message["content"])["data"]["composer_hints"]
