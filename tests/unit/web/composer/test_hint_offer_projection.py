"""Composer hint requirements are declared and projected by the receiving offer."""

from __future__ import annotations

import json
from importlib import import_module, util
from inspect import signature

import pytest

from elspeth.contracts.composer_admission import AdmissionScope, AdmittedOperation
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_messages import ToolResultMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.catalog.protocol import PluginKind
from elspeth.web.composer.discovery_cache import make_cache_key
from elspeth.web.composer.hint_requirements import COMPOSER_TOOL_NAMES, validate_hint_requirements
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.prompt_guard_rendering import json_content_parts
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.tools._dispatch import get_tool_definitions
from elspeth.web.composer.tools._generation_schema_response import PLUGIN_SCHEMA_RESPONSE_CONTRACT
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer._hint_selection import one_hint


def test_csv_source_hints_declare_tool_requirements() -> None:
    csv = get_shared_plugin_manager().get_source_by_name("csv")
    assistance = csv.get_agent_assistance(issue_code=None)
    assert assistance is not None
    assert type(one_hint(assistance.composer_hints, "Call inspect_source before declaring")) is not str
    assert one_hint(assistance.composer_hints, "Call inspect_source before declaring").requires_tools == frozenset({"inspect_source"})
    assert one_hint(assistance.composer_hints, "inspect_source returns raw observed_headers").requires_tools == frozenset(
        {"inspect_source"}
    )
    assert one_hint(assistance.composer_hints, "Declare the runtime (normalized) header name").requires_tools == frozenset()


@pytest.mark.parametrize(
    ("kind", "name", "phrase", "required"),
    [
        ("sink", "database", "composer preview", "preview_pipeline"),
        ("transform", "llm", "when discovery lists it", "list_transforms"),
    ],
)
def test_catalog_guidance_declares_its_discovery_tool(kind: PluginKind, name: str, phrase: str, required: str) -> None:
    card = create_catalog_service().get_schema(kind, name)
    [hint] = [hint for hint in card.composer_hints if phrase in hint.text]
    assert hint.requires_tools == frozenset({required})


def test_llm_shield_guidance_keeps_the_general_instruction_without_transform_discovery() -> None:
    from elspeth.web.composer.hint_projection import project_wire_result

    card = create_catalog_service().get_schema("transform", "llm")
    first = "Whenever you add or feed an LLM, put the selected prompt shield directly before it without asking, even for uploads."
    second = "Use azure_prompt_shield only when discovery lists it."
    assert one_hint(card.composer_hints, first).requires_tools == frozenset()
    for offer in (frozenset(), frozenset({"list_transforms"})):
        projected = project_wire_result(
            {
                "success": True,
                "validation": {},
                "affected_nodes": [],
                "version": 0,
                "data": PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(card).to_wire(),
            },
            offer,
            "get_plugin_schema",
            ToolResultVariant.COMPLETED,
        )
        data = projected["data"]
        assert isinstance(data, dict)
        hints = data["composer_hints"]
        assert isinstance(hints, list)
        assert first in hints
        assert (second in hints) is ("list_transforms" in offer)


def test_unknown_required_tool_fails_closed() -> None:
    with pytest.raises(ValueError, match="unknown composer tool"):
        validate_hint_requirements((ComposerHint("Try a tool", frozenset({"tool_that_does_not_exist"})),))


def test_hint_requirement_tool_names_match_live_registries() -> None:
    from elspeth.composer_mcp.server import _build_tool_defs

    web = {definition["name"] for definition in get_tool_definitions()}
    web_loop = {definition["function"]["name"] for definition in composer_loop_tool_definitions(ToolContractDialect.NONE)}
    planner = {definition["function"]["name"] for definition in planner_tool_definitions(dialect=ToolContractDialect.NONE)}
    mcp = {definition["name"] for definition in _build_tool_defs()}
    assert web | web_loop | planner | mcp == COMPOSER_TOOL_NAMES


@pytest.mark.parametrize("name", ["handoff_to_user", "restore_parked_graph"])
def test_recovery_tools_are_eligible_hint_requirements(name: str) -> None:
    validate_hint_requirements((ComposerHint("Use the recovery control.", frozenset({name})),))


def test_catalog_startup_rejects_unknown_required_tool() -> None:
    assert util.find_spec("elspeth.web.composer.hint_projection") is not None
    from elspeth.contracts.plugin_assistance import PluginAssistance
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
    operation = AdmittedOperation("list_sources", "1" * 64, AdmissionScope("2" * 64, 1, "3" * 64, "4" * 64, None))
    assert make_cache_key(operation, frozenset({"inspect_source"})) != make_cache_key(operation, frozenset({"list_sources"}))
    assert make_cache_key(operation, frozenset({"inspect_source", "list_sources"})) == make_cache_key(
        operation, frozenset({"list_sources", "inspect_source"})
    )


def test_catalog_keeps_full_hints_with_annotations() -> None:
    card = create_catalog_service().get_schema("source", "csv")
    assert len(card.composer_hints) >= 21
    assert type(one_hint(card.composer_hints, "Call inspect_source before declaring")) is not str
    assert one_hint(card.composer_hints, "Call inspect_source before declaring").requires_tools == frozenset({"inspect_source"})
    assert one_hint(card.composer_hints, "In observed mode, call request_interpretation_review").requires_tools == frozenset(
        {"request_interpretation_review"}
    )


def test_request_projection_drops_unoffered_hint_and_preserves_stored_bytes() -> None:
    assert util.find_spec("elspeth.web.composer.hint_projection") is not None
    module = import_module("elspeth.web.composer.hint_projection")
    card = create_catalog_service().get_schema("source", "csv")
    stored_bytes = json.dumps(
        {
            "success": True,
            "validation": {},
            "affected_nodes": [],
            "version": 0,
            "data": PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(card).to_wire(),
        }
    ).encode()
    content = stored_bytes.decode()
    original = ToolResultMessage(
        "call_1", content, json_content_parts(content), ToolResultOrigin("get_plugin_schema", ToolResultVariant.COMPLETED)
    )
    messages = [original]
    projected = module.project_request_messages(messages, frozenset({"inspect_source"}))
    hints = json.loads(projected[0].content)["data"]["composer_hints"]
    assert one_hint(card.composer_hints, "Call inspect_source before declaring").text in hints
    omitted = one_hint(card.composer_hints, "In observed mode, call request_interpretation_review")
    assert omitted.requires_tools == frozenset({"request_interpretation_review"})
    assert omitted.to_wire() in json.loads(stored_bytes)["data"]["composer_hints"]
    assert omitted.text not in hints
    assert one_hint(card.composer_hints, "inspect_source returns raw observed_headers").text in hints
    assert messages[0].content.encode() == stored_bytes


def test_recovery_reply_quotes_projected_copy_and_preserves_stored_event() -> None:
    assert util.find_spec("elspeth.web.composer.hint_projection") is not None
    module = import_module("elspeth.web.composer.hint_projection")
    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer.recovery_controls import recovery_tool_definitions
    from elspeth.web.composer.service import _reply_only_protocol_records, _reply_stage_messages

    card = create_catalog_service().get_schema("source", "csv")
    event_bytes = json.dumps(
        {
            "success": True,
            "validation": {},
            "affected_nodes": [],
            "version": 0,
            "data": PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(card).to_wire(),
        }
    )
    content = event_bytes
    stored_event = ToolResultMessage(
        "call_1", content, json_content_parts(content), ToolResultOrigin("get_plugin_schema", ToolResultVariant.COMPLETED)
    )
    offer = frozenset(tool["function"]["name"] for tool in recovery_tool_definitions(ToolContractDialect.NONE))
    request_copy = module.project_request_messages([stored_event], offer)
    reply = _reply_stage_messages(request_copy)
    quoted_records = [record for message in reply for record in _reply_only_protocol_records(message.content)]
    [quoted_tool] = [record for record in quoted_records if record["role"] == "tool"]
    hints = json.loads(quoted_tool["content"])["data"]["composer_hints"]
    assert one_hint(card.composer_hints, "Declare the runtime (normalized) header name").text in hints
    assert one_hint(card.composer_hints, "inspect_source returns raw observed_headers").text not in hints
    assert one_hint(card.composer_hints, "Call inspect_source before declaring").text not in hints
    assert stored_event.content == event_bytes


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
    result = execute_tool("get_plugin_schema", {"plugin_type": "source", "name": "csv"}, _empty_state(), catalog)
    original_wire = serialize_admitted_discovery_result(admit_discovery_result("get_plugin_schema", result))
    payload = json.loads(original_wire)
    csv_card = payload["data"]
    # A planner-only direction exercises absence on the broad Web palette.
    canary = {"text": "Use the proposal tool for this canary.", "requires_tools": ["emit_pipeline_proposal"]}
    csv_card["composer_hints"].append(canary)
    original_snapshot = json.dumps(payload, sort_keys=True)
    if path == "web_loop":
        offered = frozenset(tool["function"]["name"] for tool in composer_loop_tool_definitions(ToolContractDialect.NONE))
    elif path in {"planner", "planner_retry"}:
        offered = frozenset(tool["function"]["name"] for tool in planner_tool_definitions(dialect=ToolContractDialect.NONE))
    elif path == "escape_hatch":
        offered = frozenset(tool["function"]["name"] for tool in planner_tool_definitions(dialect=ToolContractDialect.OPENAI_STRICT))
    elif path in {"last_chance", "recovery_reply", "recovery_size_retry"}:
        offered = frozenset(tool["function"]["name"] for tool in recovery_tool_definitions(ToolContractDialect.NONE))
        assert offered == {"handoff_to_user", "restore_parked_graph"}
    else:
        offered = frozenset(tool["name"] for tool in _build_tool_defs())
    content = json.dumps(payload)
    original = ToolResultMessage(
        "call_1", content, json_content_parts(content), ToolResultOrigin("get_plugin_schema", ToolResultVariant.COMPLETED)
    )
    if path == "mcp":
        projected = module.project_wire_result(payload, offered, "get_plugin_schema", ToolResultVariant.COMPLETED)
    else:
        message = module.project_request_messages([original], offered)[0]
        projected = json.loads(message.content)
    hints = projected["data"]["composer_hints"]
    expected = [hint["text"] for hint in csv_card["composer_hints"] if set(hint["requires_tools"]) <= offered]
    assert hints == expected
    assert any(not hint["requires_tools"] and hint["text"] in hints for hint in csv_card["composer_hints"])
    assert any(hint["text"] not in hints for hint in csv_card["composer_hints"])
    assert json.dumps(payload, sort_keys=True) == original_snapshot
    assert canary in csv_card["composer_hints"]


def test_catalog_json_keeps_hint_requirements_and_cli_json_lists_hint_text() -> None:
    from elspeth.cli_plugins import inspect_plugin_payload, list_plugins_payload

    catalog = create_catalog_service()
    summary = next(card for card in catalog.list_sources() if card.name == "csv")
    detail = catalog.get_schema("source", "csv")
    listed = next(card for card in list_plugins_payload("source")["source"] if card["name"] == "csv")
    inspected = inspect_plugin_payload("source", "csv")
    assert type(one_hint(summary.composer_hints, "Call inspect_source before declaring")) is not str
    assert one_hint(detail.composer_hints, "Call inspect_source before declaring").requires_tools == frozenset({"inspect_source"})
    hints = [hint.to_wire() for hint in detail.composer_hints]
    assert summary.model_dump(mode="json")["composer_hints"] == detail.model_dump(mode="json")["composer_hints"] == hints
    assert listed["composer_hints"] == inspected["composer_hints"] == [hint.text for hint in detail.composer_hints]
