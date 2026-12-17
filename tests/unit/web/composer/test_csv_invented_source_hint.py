"""The CSV card's invented-source guidance agrees with who stages that row.

The server stages invented_source, llm_prompt_template, llm_model_choice and
source_data_contract requirements; the author must never write those rows.
This checks our own hint text as the proposal planner receives it. It is not
evidence of what a live model does with it.
"""

from __future__ import annotations

import json
import re

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin, ToolResultVariant
from elspeth.web.composer.discovery_response import admit_discovery_result
from elspeth.web.composer.hint_projection import project_request_messages
from elspeth.web.composer.pipeline_planner import _ParsedToolCall, _serialize_provider_discovery_result, planner_tool_definitions
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_tools import _empty_state, execute_tool

_TOOL = "get_plugin_schema"
_PREFIX = "If you authored CSV rows or chose source values for this CSV"
_AUTHOR_A_SERVER_STAGED_ROW = re.compile(
    r"\b(?:stage|author|add|write)\s+(?:an?\s+|the\s+)?(?:invented_source|llm_prompt_template|llm_model_choice|source_data_contract)\b"
)


def test_author_a_server_staged_row_pattern_controls() -> None:
    assert _AUTHOR_A_SERVER_STAGED_ROW.search("bind the artifact, stage invented_source on source.options")
    assert not _AUTHOR_A_SERVER_STAGED_ROW.search("keep the invented_source requirement the server stages")
    assert not _AUTHOR_A_SERVER_STAGED_ROW.search("do not author or request that review")


def test_planner_receives_csv_guidance_that_leaves_invented_source_to_the_server() -> None:
    arguments = {"plugin_type": "source", "name": "csv"}
    result = execute_tool(_TOOL, arguments, _empty_state(), create_catalog_service())
    sink: list[ToolResultVariant] = []
    call = _ParsedToolCall(call_id="call_1", name=_TOOL, raw_arguments=json.dumps(arguments), arguments=arguments)
    content = _serialize_provider_discovery_result(call=call, result=admit_discovery_result(_TOOL, result), variant_sink=sink)
    assert sink == [ToolResultVariant.PLANNER_SCHEMA]

    offer = frozenset(definition["function"]["name"] for definition in planner_tool_definitions(dialect=ToolContractDialect.NONE))
    [message] = project_request_messages(
        [
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": content,
                TOOL_RESULT_ORIGIN_KEY: ToolResultOrigin(_TOOL, ToolResultVariant.PLANNER_SCHEMA),
            }
        ],
        offer,
    )
    [guidance] = [hint for hint in json.loads(message["content"])["data"]["composer_hints"] if hint.startswith(_PREFIX)]

    assert not _AUTHOR_A_SERVER_STAGED_ROW.search(guidance), guidance
    assert "the server stages" in guidance
