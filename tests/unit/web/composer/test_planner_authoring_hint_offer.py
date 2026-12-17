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
from elspeth.web.composer.pipeline_planner import _ParsedToolCall, _serialize_provider_discovery_result, planner_tool_definitions
from elspeth.web.composer.tools import execute_tool
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_tools import _empty_state

_TOOL = "get_plugin_schema"
_STAGING_RULES = (
    ("llm", "When you author LLM judgment semantics"),
    ("llm", "Prompt-template review is not enough for authored judgment semantics"),
    ("field_mapper", "When field_mapper implements a cleanup, retention, drop, or output-shaping choice"),
)


def _planner_offer() -> frozenset[str]:
    offer = frozenset(definition["function"]["name"] for definition in planner_tool_definitions(dialect=ToolContractDialect.NONE))
    assert _TOOL in offer
    assert "set_pipeline" not in offer
    return offer


def _carried(content: str, variant: ToolResultVariant) -> list[str]:
    [message] = project_request_messages(
        [
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": content,
                TOOL_RESULT_ORIGIN_KEY: ToolResultOrigin(_TOOL, variant),
            }
        ],
        _planner_offer(),
    )
    return json.loads(message["content"])["data"]["composer_hints"]


@pytest.mark.parametrize(("plugin", "prefix"), _STAGING_RULES)
def test_planner_offer_carries_the_interpretation_staging_rule(plugin: str, prefix: str) -> None:
    arguments = {"plugin_type": "transform", "name": plugin}
    result = execute_tool(_TOOL, arguments, _empty_state(), create_catalog_service())
    admitted = admit_discovery_result(_TOOL, result)
    [rule] = [
        hint["text"]
        for hint in json.loads(serialize_admitted_discovery_result(admitted))["data"]["composer_hints"]
        if hint["text"].startswith(prefix)
    ]

    # The planner's own serialization of the schema read: its plugin contract.
    sink: list[ToolResultVariant] = []
    call = _ParsedToolCall(call_id="call_1", name=_TOOL, raw_arguments=json.dumps(arguments), arguments=arguments)
    planner_content = _serialize_provider_discovery_result(call=call, result=admitted, variant_sink=sink)
    assert sink == [ToolResultVariant.PLANNER_SCHEMA]
    assert rule in _carried(planner_content, ToolResultVariant.PLANNER_SCHEMA)

    # The planner's fallback when the contract does not fit: the admitted card.
    assert rule in _carried(serialize_admitted_discovery_result(admitted), ToolResultVariant.COMPLETED)
