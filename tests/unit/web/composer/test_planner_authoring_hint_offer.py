"""The proposal planner receives the interpretation-staging rules it must follow.

The planner has no set_pipeline: it authors vague_term and pipeline_decision
rows inside its proposal. A staging rule bound to set_pipeline is withheld from
its offer, so the planner never learns when to stage those rows.
"""

from __future__ import annotations

import json

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin, ToolResultVariant
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.hint_projection import project_request_messages
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.tools import execute_tool
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_tools import _empty_state

_STAGING_RULES = (
    ("llm", "When you author LLM judgment semantics"),
    ("llm", "Prompt-template review is not enough for authored judgment semantics"),
    ("field_mapper", "When field_mapper implements a cleanup, retention, drop, or output-shaping choice"),
)


@pytest.mark.parametrize(("plugin", "prefix"), _STAGING_RULES)
def test_planner_offer_carries_the_interpretation_staging_rule(plugin: str, prefix: str) -> None:
    tool = "get_plugin_schema"
    result = execute_tool(tool, {"plugin_type": "transform", "name": plugin}, _empty_state(), create_catalog_service())
    original = serialize_admitted_discovery_result(admit_discovery_result(tool, result))
    [rule] = [hint["text"] for hint in json.loads(original)["data"]["composer_hints"] if hint["text"].startswith(prefix)]

    planner_offer = frozenset(definition["function"]["name"] for definition in planner_tool_definitions(dialect=ToolContractDialect.NONE))
    assert tool in planner_offer
    assert "set_pipeline" not in planner_offer
    [planner_message] = project_request_messages(
        [
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": original,
                TOOL_RESULT_ORIGIN_KEY: ToolResultOrigin(tool, ToolResultVariant.COMPLETED),
            }
        ],
        planner_offer,
    )
    carried = [hint["text"] for hint in json.loads(planner_message["content"])["data"]["composer_hints"]]
    assert rule in carried
