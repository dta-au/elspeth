"""Composer hint requirements are declared and projected by the receiving offer."""

from __future__ import annotations

import json
from importlib import import_module, util
from inspect import signature

import pytest

from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin, ToolResultVariant
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.composer.discovery_cache import make_cache_key
from elspeth.web.dependencies import create_catalog_service


def test_csv_source_hints_declare_tool_requirements() -> None:
    csv = get_shared_plugin_manager().get_source_by_name("csv")
    assistance = csv.get_agent_assistance(issue_code=None)
    assert assistance is not None
    assert type(assistance.composer_hints[2]) is not str
    assert assistance.composer_hints[2].requires_tools == frozenset({"inspect_source"})
    assert assistance.composer_hints[6].requires_tools == frozenset()


def test_source_card_projection_uses_offered_tool_set() -> None:
    assert util.find_spec("elspeth.web.composer.hint_projection") is not None
    module = import_module("elspeth.web.composer.hint_projection")
    card = create_catalog_service().get_schema("source", "csv")
    offered = frozenset({"inspect_source"})
    projected = module.project_source_card(card, offered)
    texts = tuple(hint.text for hint in projected.composer_hints)
    assert card.composer_hints[2].text in texts
    assert card.composer_hints[12].text not in texts
    assert card.composer_hints[6].text in texts
    assert len(card.composer_hints) > len(projected.composer_hints)


def test_unknown_required_tool_fails_closed() -> None:
    assert util.find_spec("elspeth.web.composer.hint_projection") is not None
    module = import_module("elspeth.web.composer.hint_projection")
    hint_module = import_module("elspeth.contracts.plugin_assistance")
    with pytest.raises(ValueError, match="unknown composer tool"):
        module.validate_hint_requirements((hint_module.ComposerHint("Try a tool", frozenset({"tool_that_does_not_exist"})),))


def test_catalog_startup_rejects_unknown_required_tool() -> None:
    assert util.find_spec("elspeth.web.composer.hint_projection") is not None
    from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
    from elspeth.web.catalog.service import CatalogServiceImpl
    from tests.unit.web.catalog.test_service_extended_summary import _FakePluginManager, _HintedTransform

    class UnknownToolTransform(_HintedTransform):
        @classmethod
        def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
            return PluginAssistance(
                plugin_name="hinted",
                issue_code=issue_code,
                summary="A transform with unavailable tool guidance.",
                composer_hints=(ComposerHint("Try unavailable tool.", frozenset({"tool_that_does_not_exist"})),),
            )

    manager = _FakePluginManager(sources=[], transforms=[UnknownToolTransform], sinks=[])
    with pytest.raises(ValueError, match="unknown composer tool"):
        CatalogServiceImpl(manager)


def test_discovery_cache_key_separates_offered_sets() -> None:
    assert "offered" in signature(make_cache_key).parameters
    assert make_cache_key("list_sources", {}, frozenset({"inspect_source"})) != make_cache_key(
        "list_sources", {}, frozenset({"list_sources"})
    )
    assert make_cache_key("list_sources", {}, frozenset({"inspect_source", "list_sources"})) == make_cache_key(
        "list_sources", {}, frozenset({"list_sources", "inspect_source"})
    )


def test_catalog_keeps_full_hints_with_annotations() -> None:
    card = create_catalog_service().get_schema("source", "csv")
    assert len(card.composer_hints) >= 21
    assert type(card.composer_hints[2]) is not str
    assert card.composer_hints[2].requires_tools == frozenset({"inspect_source"})
    assert card.composer_hints[12].requires_tools == frozenset({"request_interpretation_review"})


def test_request_projection_filters_tool_result_copy_and_keeps_plain_hint() -> None:
    assert util.find_spec("elspeth.web.composer.hint_projection") is not None
    module = import_module("elspeth.web.composer.hint_projection")
    card = create_catalog_service().get_schema("source", "csv")
    original = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": json.dumps(
            {"success": True, "validation": {}, "affected_nodes": [], "version": 0, "data": card.model_dump(mode="json")}
        ),
        TOOL_RESULT_ORIGIN_KEY: ToolResultOrigin("get_plugin_schema", ToolResultVariant.COMPLETED),
    }
    messages = [original]
    projected = module.project_request_messages(messages, frozenset({"inspect_source"}))
    hints = json.loads(projected[0]["content"])["data"]["composer_hints"]
    assert any(hint["text"] == card.composer_hints[2].text for hint in hints)
    assert not any(hint["text"] == card.composer_hints[12].text for hint in hints)
    assert any(hint["text"] == card.composer_hints[6].text for hint in hints)
    assert original == messages[0]


def test_recovery_reply_quotes_projected_copy_and_preserves_stored_event() -> None:
    assert util.find_spec("elspeth.web.composer.hint_projection") is not None
    module = import_module("elspeth.web.composer.hint_projection")
    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer.recovery_controls import recovery_tool_definitions
    from elspeth.web.composer.service import _reply_only_protocol_records, _reply_stage_messages

    card = create_catalog_service().get_schema("source", "csv")
    event_bytes = json.dumps({"success": True, "validation": {}, "affected_nodes": [], "version": 0, "data": card.model_dump(mode="json")})
    stored_event = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": event_bytes,
        TOOL_RESULT_ORIGIN_KEY: ToolResultOrigin("get_plugin_schema", ToolResultVariant.COMPLETED),
    }
    offer = frozenset(tool["function"]["name"] for tool in recovery_tool_definitions(ToolContractDialect.NONE))
    request_copy = module.project_request_messages([stored_event], offer)
    reply = _reply_stage_messages(request_copy)
    quoted_records = [record for message in reply for record in _reply_only_protocol_records(message["content"])]
    [quoted_tool] = [record for record in quoted_records if record["role"] == "tool"]
    hints = json.loads(quoted_tool["content"])["data"]["composer_hints"]
    assert any(hint["text"] == card.composer_hints[6].text for hint in hints)
    assert not any(hint["text"] == card.composer_hints[2].text for hint in hints)
    assert stored_event["content"] == event_bytes


def test_unrelated_json_field_named_composer_hints_is_not_a_card() -> None:
    assert util.find_spec("elspeth.web.composer.hint_projection") is not None
    module = import_module("elspeth.web.composer.hint_projection")
    unrelated = {"data": {"composer_hints": [{"text": "A value", "requires_tools": ["inspect_source"]}]}}
    assert module.project_wire_result(unrelated, frozenset(), "get_blob_content", ToolResultVariant.COMPLETED) == unrelated


@pytest.mark.parametrize(
    "path",
    (
        "web_loop",
        "last_chance",
        "planner",
        "planner_retry",
        "escape_hatch",
        "recovery_reply",
        "recovery_size_retry",
        "mcp",
    ),
)
def test_real_source_discovery_is_projected_for_each_receiving_offer(path: str) -> None:
    """Use the real discovery producer and each route's actual tool definition builder."""
    assert util.find_spec("elspeth.web.composer.hint_projection") is not None
    module = import_module("elspeth.web.composer.hint_projection")
    from elspeth.composer_mcp.server import _build_tool_defs
    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
    from elspeth.web.composer.pipeline_planner import planner_tool_definitions
    from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
    from elspeth.web.composer.recovery_controls import recovery_tool_definitions
    from tests.unit.web.composer.test_tools import _empty_state, execute_tool

    catalog = create_catalog_service()
    result = execute_tool("list_sources", {}, _empty_state(), catalog)
    original_wire = serialize_admitted_discovery_result(admit_discovery_result("list_sources", result))
    payload = json.loads(original_wire)
    csv_card = next(card for card in payload["data"]["available"] if card["name"] == "csv")
    # A planner-only direction exercises absence on the broad Web palette.
    canary = {"text": "Use the proposal tool for this canary.", "requires_tools": ["emit_pipeline_proposal"]}
    csv_card["composer_hints"].append(canary)
    original_snapshot = json.dumps(payload, sort_keys=True)
    if path in {"web_loop", "last_chance"}:
        offered = frozenset(tool["function"]["name"] for tool in composer_loop_tool_definitions(ToolContractDialect.NONE))
    elif path in {"planner", "planner_retry"}:
        offered = frozenset(tool["function"]["name"] for tool in planner_tool_definitions(dialect=ToolContractDialect.NONE))
    elif path == "escape_hatch":
        offered = frozenset(tool["function"]["name"] for tool in planner_tool_definitions(dialect=ToolContractDialect.OPENAI_STRICT))
    elif path in {"recovery_reply", "recovery_size_retry"}:
        offered = frozenset(tool["function"]["name"] for tool in recovery_tool_definitions(ToolContractDialect.NONE))
    else:
        offered = frozenset(tool["name"] for tool in _build_tool_defs())
    original = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": json.dumps(payload),
        TOOL_RESULT_ORIGIN_KEY: ToolResultOrigin("list_sources", ToolResultVariant.COMPLETED),
    }
    if path == "mcp":
        projected = module.project_wire_result(payload, offered, "list_sources", ToolResultVariant.COMPLETED)
    else:
        message = module.project_request_messages([original], offered)[0]
        projected = json.loads(message["content"])
    hints = next(card for card in projected["data"]["available"] if card["name"] == "csv")["composer_hints"]
    expected = [hint for hint in csv_card["composer_hints"] if set(hint["requires_tools"]) <= offered]
    assert hints == expected
    assert any(hint["requires_tools"] == [] for hint in hints)
    assert any(hint not in hints for hint in csv_card["composer_hints"])
    assert json.dumps(payload, sort_keys=True) == original_snapshot
    assert canary in csv_card["composer_hints"]


def test_cli_and_catalog_keep_full_annotated_source_card() -> None:
    from elspeth.cli_plugins import inspect_plugin_payload, list_plugins_payload

    catalog = create_catalog_service()
    summary = next(card for card in catalog.list_sources() if card.name == "csv")
    detail = catalog.get_schema("source", "csv")
    listed = next(card for card in list_plugins_payload("source")["source"] if card["name"] == "csv")
    inspected = inspect_plugin_payload("source", "csv")
    assert type(summary.composer_hints[2]) is not str
    assert detail.composer_hints[2].requires_tools == frozenset({"inspect_source"})
    assert listed["composer_hints"][2]["requires_tools"] == ["inspect_source"]
    assert inspected["composer_hints"][2]["requires_tools"] == ["inspect_source"]
    assert listed["composer_hints"][6]["requires_tools"] == []
