"""The proposal planner receives the interpretation-staging rules it must follow.

The planner has no set_pipeline: it authors vague_term and pipeline_decision
rows inside its proposal. A staging rule bound to set_pipeline is withheld from
its offer, so the planner never learns when to stage those rows.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_messages import ToolResultMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.web.catalog.schemas import PluginSchemaInfo
from elspeth.web.composer.discovery_response import admit_discovery_result
from elspeth.web.composer.hint_projection import project_request_messages
from elspeth.web.composer.pipeline_planner import _ParsedToolCall, _serialize_provider_discovery_result, planner_tool_definitions
from elspeth.web.composer.prompt_guard_rendering import json_content_parts
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_tools import _empty_state, execute_tool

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


def _carried(content: str, variant: ToolResultVariant, offer: frozenset[str]) -> list[str]:
    [message] = project_request_messages(
        [ToolResultMessage("call_1", content, json_content_parts(content), ToolResultOrigin(_TOOL, variant))],
        offer,
    )
    return json.loads(message.content)["data"]["composer_hints"]


@pytest.mark.parametrize(("plugin", "prefix"), _STAGING_RULES)
def test_planner_offer_carries_the_interpretation_staging_rule(plugin: str, prefix: str) -> None:
    arguments = {"plugin_type": "transform", "name": plugin}
    result = execute_tool(_TOOL, arguments, _empty_state(), create_catalog_service())
    schema = result.data
    assert type(schema) is PluginSchemaInfo
    offer = _planner_offer()
    [rule] = [hint.text for hint in schema.composer_hints if hint.text.startswith(prefix)]
    expected = [hint.text for hint in schema.composer_hints if hint.requires_tools <= offer]
    assert rule in expected
    assert len(expected) < len(schema.composer_hints)

    # A large description exceeds the planner's input bound before prose is
    # stripped. Keep the catalog entry intact and force full-card delivery.
    oversized = schema.model_copy(update={"json_schema": {**schema.json_schema, "description": "x" * (49 * 1024)}})
    call = _ParsedToolCall(call_id="call_1", name=_TOOL, raw_arguments=json.dumps(arguments), arguments=ReceivedToolArguments(arguments))
    for candidate, variant in (
        (result, ToolResultVariant.PLANNER_SCHEMA),
        (replace(result, data=oversized), ToolResultVariant.COMPLETED),
    ):
        admitted = admit_discovery_result(_TOOL, candidate)
        sink: list[ToolResultVariant] = []
        content = _serialize_provider_discovery_result(call=call, result=admitted, variant_sink=sink)
        assert sink == [variant]
        if variant is ToolResultVariant.COMPLETED:
            assert json.loads(content) == admitted.to_dict()
        assert _carried(content, sink[0], offer) == expected
