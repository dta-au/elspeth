"""The CSV card's invented-source guidance agrees with who stages that row.

The server stages the invented_source requirement; the author must never write
it. This checks our own typed hint text as the proposal planner receives it. It
is not evidence of what a live model does with it.
"""

from __future__ import annotations

import json

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_messages import ToolResultMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.web.composer.discovery_response import admit_discovery_result
from elspeth.web.composer.hint_projection import project_request_messages
from elspeth.web.composer.pipeline_planner import _ParsedToolCall, _serialize_provider_discovery_result, planner_tool_definitions
from elspeth.web.composer.prompt_guard_rendering import json_content_parts
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_tools import _empty_state, execute_tool

_TOOL = "get_plugin_schema"
_PREFIX = "If you authored CSV rows or chose source values for this CSV"


def test_planner_receives_csv_guidance_that_leaves_invented_source_to_the_server() -> None:
    catalog = create_catalog_service()
    [hint] = [hint for hint in catalog.get_schema("source", "csv").composer_hints if hint.text.startswith(_PREFIX)]
    assert hint.requires_tools == frozenset()

    arguments = {"plugin_type": "source", "name": "csv"}
    result = execute_tool(_TOOL, arguments, _empty_state(), catalog)
    sink: list[ToolResultVariant] = []
    call = _ParsedToolCall(call_id="call_1", name=_TOOL, raw_arguments=json.dumps(arguments), arguments=ReceivedToolArguments(arguments))
    content = _serialize_provider_discovery_result(call=call, result=admit_discovery_result(_TOOL, result), variant_sink=sink)
    assert sink == [ToolResultVariant.PLANNER_SCHEMA]
    offer = frozenset(definition["function"]["name"] for definition in planner_tool_definitions(dialect=ToolContractDialect.NONE))
    [message] = project_request_messages(
        [ToolResultMessage("call_1", content, json_content_parts(content), ToolResultOrigin(_TOOL, ToolResultVariant.PLANNER_SCHEMA))],
        offer,
    )
    assert hint.text in json.loads(message.content)["data"]["composer_hints"]

    assert "stage invented_source" not in hint.text
    assert "the server stages" in hint.text
    assert "never author that row yourself" in hint.text
