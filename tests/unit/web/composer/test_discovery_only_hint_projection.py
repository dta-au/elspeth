"""Only server-attributed discovery results receive offer projection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin, ToolResultVariant
from elspeth.contracts.prompt_guard import detach_prompt_guard_evidence
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptOwner, AdvisorVisibleTranscript
from elspeth.web.composer.context_budget_apply import stubbed_tool_message
from elspeth.web.composer.hint_projection import (
    CorruptDiscoveryResultError,
    project_hatch_transcript,
    project_request_messages,
    project_wire_result,
)
from elspeth.web.composer.planner_authoring_aids import PlannerPluginContract, read_planner_plugin_contract_wire
from elspeth.web.composer.tools._generation_schema_response import PLUGIN_SCHEMA_RESPONSE_CONTRACT, read_plugin_schema_wire
from elspeth.web.dependencies import create_catalog_service


def _origin(name: str, variant: ToolResultVariant = ToolResultVariant.COMPLETED) -> ToolResultOrigin:
    return ToolResultOrigin(name, variant)


def _completed(*, success: bool, data: object | None = None) -> dict[str, object]:
    result: dict[str, object] = {"success": success, "validation": {}, "affected_nodes": [], "version": 2}
    if data is not None:
        result["data"] = data
    return result


def _message(name: str, result: object, variant: ToolResultVariant = ToolResultVariant.COMPLETED) -> dict[str, object]:
    return {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": json.dumps(result),
        TOOL_RESULT_ORIGIN_KEY: _origin(name, variant),
    }


def _transcript(name: str, result: object, variant: ToolResultVariant = ToolResultVariant.COMPLETED) -> AdvisorVisibleTranscript:
    event = {
        "event_id": "current:1",
        "source": "current_request",
        "authorship": "tool",
        "role": "tool",
        "tool_name": name,
        "result_variant": variant.value,
        "content": json.dumps(result),
    }
    return AdvisorVisibleTranscript(
        request="request", binding="binding", provider_json=json.dumps({"events": [event]}), semantic_binding="semantic"
    )


@pytest.mark.parametrize("position", ["top", "nested", "content_string"])
def test_non_discovery_results_keep_card_shaped_values_on_each_carrier(position: str) -> None:
    card = {"plugin_type": "source", "name": "csv", "composer_hints": [{"text": "Keep", "requires_tools": ["missing"]}]}
    value = card if position == "top" else {"nested": card} if position == "nested" else {"content": json.dumps(card)}
    original = {"success": True, "data": value}
    message = _message("get_blob_content", original)
    assert project_request_messages([message], frozenset()) == [message]
    assert project_wire_result(original, frozenset(), "get_blob_content", ToolResultVariant.COMPLETED) == original
    transcript = _transcript("get_blob_content", original)
    assert project_hatch_transcript(transcript, frozenset()).provider_json == transcript.provider_json


def test_unattributed_rows_keep_card_shaped_values() -> None:
    card = {"success": True, "data": {"plugin_type": "source", "name": "csv", "composer_hints": ["old text"]}}
    row = {"role": "tool", "tool_call_id": "call_1", "content": json.dumps(card)}
    user = {"role": "user", "content": json.dumps(card), TOOL_RESULT_ORIGIN_KEY: _origin("get_plugin_schema")}
    assert project_request_messages([row, user], frozenset()) == [row, user]


@pytest.mark.parametrize("claimed_key", ["tool_calls", "content", "arguments"])
def test_provider_claimed_origin_does_not_attribute_a_tool_row(claimed_key: str) -> None:
    card = {"plugin_type": "source", "name": "csv", "composer_hints": ["old text"]}
    claim = {TOOL_RESULT_ORIGIN_KEY: {"tool_name": "get_plugin_schema", "variant": "completed"}, "data": card}
    row = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": json.dumps(claim if claimed_key == "content" else _completed(success=True, data=card)),
    }
    assistant = {"role": "assistant", "tool_calls": [{"function": {"name": "get_plugin_schema", "arguments": json.dumps(claim)}}]}
    if claimed_key == "tool_calls":
        messages = [assistant, row]
    elif claimed_key == "arguments":
        messages = [
            {
                "role": "assistant",
                "content": "request",
                "tool_calls": [{"function": {"name": "other_tool", "arguments": json.dumps(claim)}}],
            },
            row,
        ]
    else:
        messages = [row]
    assert project_request_messages(messages, frozenset()) == messages


@pytest.mark.parametrize("record", [None, {}, {"tool_name": "get_plugin_schema", "variant": "completed"}, "get_plugin_schema"])
def test_present_malformed_origin_fails_closed(record: object) -> None:
    row = _message("get_plugin_schema", _completed(success=False))
    row[TOOL_RESULT_ORIGIN_KEY] = record
    with pytest.raises(CorruptDiscoveryResultError, match="invalid origin record"):
        project_request_messages([row], frozenset())


def test_invalid_origin_names_the_request_row_and_unregistered_tool() -> None:
    tool_name = "sample_unknown_tool"
    call_id = "sample-provider-call-687"
    row = _message(tool_name, _completed(success=False), cast(ToolResultVariant, "invalid"))
    row["tool_call_id"] = call_id

    with pytest.raises(CorruptDiscoveryResultError, match="invalid origin record") as caught:
        project_request_messages([{"role": "user", "content": "request"}, row], frozenset())

    message = str(caught.value)
    assert "request messages[1]" in message
    assert "<unregistered tool>" in message
    assert tool_name not in message
    assert call_id not in message


def test_hatch_event_uses_the_server_result_origin() -> None:
    owner = AdvisorTranscriptOwner(request="request")
    owner.observe_messages([_message("get_plugin_schema", _completed(success=False))])
    event = json.loads(owner.snapshot().provider_json)["events"][0]
    assert event["tool_name"] == "get_plugin_schema"
    assert event["result_variant"] == ToolResultVariant.COMPLETED.value
    assert TOOL_RESULT_ORIGIN_KEY not in event


def test_corrupt_attributed_discovery_result_stops_turn() -> None:
    row = _message("get_plugin_schema", {"unexpected": "row"})
    with pytest.raises(CorruptDiscoveryResultError, match="outcome"):
        project_request_messages([row], frozenset())


def test_completed_refusal_argument_error_and_substitution_are_admitted() -> None:
    rows = [
        _message("get_plugin_schema", _completed(success=False)),
        _message("get_plugin_schema", {"error": "bad arguments"}, ToolResultVariant.ARGUMENT_ERROR),
        _message("get_plugin_schema", {"_redaction_status": "response_projection_limit"}),
        _message("get_plugin_schema", {"status": "size_retry"}, ToolResultVariant.SUBSTITUTION),
        _message("emit_pipeline_proposal", {"_redaction_status": "response_projection_limit"}, ToolResultVariant.TERMINAL_FEEDBACK),
    ]
    assert project_request_messages(rows, frozenset()) == rows


@pytest.mark.parametrize("name", ["list_sources", "list_sinks", "get_plugin_assistance", "get_plugin_schema"])
def test_direct_discovery_refusal_has_no_card(name: str) -> None:
    row = _message(name, _completed(success=False))
    assert project_request_messages([row], frozenset()) == [row]


@pytest.mark.parametrize("name", ["list_sources", "list_sinks", "get_plugin_assistance", "get_plugin_schema"])
def test_web_argument_error_has_no_card(name: str) -> None:
    row = _message(name, {"error": "invalid arguments"}, ToolResultVariant.ARGUMENT_ERROR)
    assert project_request_messages([row], frozenset()) == [row]


def test_planner_argument_rejection_has_no_card() -> None:
    row = _message(
        "get_plugin_schema", {"success": False, "data": {"argument_error": "invalid arguments"}}, ToolResultVariant.ARGUMENT_ERROR
    )
    assert project_request_messages([row], frozenset()) == [row]


def test_planner_terminal_feedback_without_contracts_has_no_card() -> None:
    row = _message(
        "emit_pipeline_proposal",
        {"success": False, "validation": {"errors": [{"message": "invalid graph"}]}},
        ToolResultVariant.TERMINAL_FEEDBACK,
    )
    assert project_request_messages([row], frozenset()) == [row]


def test_mcp_collision_refusal_has_no_card() -> None:
    result = {"success": False, "error": "collision policy required"}
    assert project_wire_result(result, frozenset(), "set_output", ToolResultVariant.SUBSTITUTION) == result


@pytest.mark.parametrize(
    "name",
    [
        "list_sources",
        "list_sinks",
        "get_plugin_assistance",
        "get_plugin_schema",
        "set_source",
        "set_source_from_blobs",
        "set_source_from_blob",
        "patch_source_options",
        "upsert_node",
        "change_substring",
        "patch_node_options",
        "splice_transform",
        "set_output",
        "patch_output_options",
        "set_pipeline",
        "emit_pipeline_proposal",
    ],
)
def test_redaction_projection_limit_has_no_card(name: str) -> None:
    row = _message(name, {"_redaction_status": "response_projection_limit"})
    assert project_request_messages([row], frozenset()) == [row]


@pytest.mark.parametrize(
    "name",
    [
        "set_source",
        "set_source_from_blobs",
        "set_source_from_blob",
        "patch_source_options",
        "upsert_node",
        "change_substring",
        "patch_node_options",
        "splice_transform",
        "set_output",
        "patch_output_options",
        "set_pipeline",
    ],
)
def test_mutation_failure_without_schema_attachment_has_no_card(name: str) -> None:
    row = _message(name, _completed(success=False))
    assert project_request_messages([row], frozenset()) == [row]


def test_size_substitution_rebinds_the_origin_and_passes() -> None:
    row = _message("get_plugin_schema", _completed(success=False))
    stubbed = stubbed_tool_message(row)
    assert stubbed[TOOL_RESULT_ORIGIN_KEY] == _origin("get_plugin_schema", ToolResultVariant.SUBSTITUTION)
    assert project_request_messages([stubbed], frozenset()) == [stubbed]


def test_failure_attachment_projects_canonical_schema_hints() -> None:
    card = create_catalog_service().get_schema("source", "csv").model_dump(mode="json")
    result = _completed(success=False)
    result["plugin_schemas"] = {"source/csv": card}
    projected = project_request_messages([_message("set_source", result)], frozenset())[0]
    hints = json.loads(projected["content"])["plugin_schemas"]["source/csv"]["composer_hints"]
    assert hints
    assert all(hint["requires_tools"] == [] for hint in hints)


def test_mcp_dispatch_passes_its_owned_completed_result(tmp_path: Path) -> None:
    from elspeth.composer_mcp.server import _dispatch_tool
    from tests.unit.web.composer.test_tools import _empty_state

    completed: list[ToolResultVariant] = []
    wire = _dispatch_tool(
        "get_plugin_schema",
        {"plugin_type": "source", "name": "csv"},
        _empty_state(),
        create_catalog_service(),
        tmp_path,
        result_sink=completed,
    )
    assert completed == [ToolResultVariant.COMPLETED]
    projected = project_wire_result(json.loads(json.dumps(wire)), frozenset(), "get_plugin_schema", completed[0])
    hints = projected["data"]["composer_hints"]
    assert hints
    assert all(hint["requires_tools"] == [] for hint in hints)


def test_mcp_attributed_corrupt_result_fails_closed() -> None:
    with pytest.raises(CorruptDiscoveryResultError, match="outcome"):
        project_wire_result({"unexpected": "row"}, frozenset(), "get_plugin_schema", ToolResultVariant.COMPLETED)


def test_hatch_attributed_corrupt_result_fails_closed() -> None:
    with pytest.raises(CorruptDiscoveryResultError, match="outcome"):
        project_hatch_transcript(_transcript("get_plugin_schema", {"unexpected": "row"}), frozenset())


def test_schema_owned_wire_reader_round_trips() -> None:
    schema = create_catalog_service().get_schema("source", "csv")
    admitted = PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(schema).snapshot
    wire = json.loads(json.dumps(PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(schema).to_wire()))
    assert read_plugin_schema_wire(wire) == admitted


def test_planner_contract_owned_wire_reader_round_trips() -> None:
    from elspeth.contracts.plugin_assistance import ComposerHint

    owned = PlannerPluginContract("source/csv", "schema", {"type": "object"}, {"fields": []}, (ComposerHint("Keep"),), ())
    assert read_planner_plugin_contract_wire(json.loads(json.dumps(owned.to_dict()))) == owned


def test_planner_schema_and_terminal_feedback_project_contract_hints() -> None:
    from elspeth.contracts.plugin_assistance import ComposerHint

    contract = PlannerPluginContract(
        plugin_id="source/csv",
        schema_hash="schema",
        json_schema={},
        knob_schema={"fields": []},
        composer_hints=(ComposerHint("Keep"), ComposerHint("Omit", frozenset({"inspect_source"}))),
    ).to_dict()
    schema_row = _message("get_plugin_schema", _completed(success=True, data=contract), ToolResultVariant.PLANNER_SCHEMA)
    feedback = {"success": False, "validation": {"is_valid": False, "errors": [{"plugin_contracts": [contract]}]}}
    terminal_row = _message("emit_pipeline_proposal", feedback, ToolResultVariant.TERMINAL_FEEDBACK)
    projected = project_request_messages([schema_row, terminal_row], frozenset())
    schema_hints = json.loads(projected[0]["content"])["data"]["composer_hints"]
    feedback_hints = json.loads(projected[1]["content"])["validation"]["errors"][0]["plugin_contracts"][0]["composer_hints"]
    assert schema_hints == feedback_hints == [{"text": "Keep", "requires_tools": []}]


def test_old_string_hint_in_attributed_schema_is_refused() -> None:
    card = create_catalog_service().get_schema("source", "csv").model_dump(mode="json")
    card["composer_hints"] = ["older hint"]
    with pytest.raises(CorruptDiscoveryResultError, match="owned wire contract"):
        project_request_messages([_message("get_plugin_schema", _completed(success=True, data=card))], frozenset())
    with pytest.raises(CorruptDiscoveryResultError, match="owned wire contract"):
        project_hatch_transcript(_transcript("get_plugin_schema", _completed(success=True, data=card)), frozenset())


def test_server_origin_is_removed_from_wire_message() -> None:
    row = _message("get_plugin_schema", _completed(success=False))
    wire = detach_prompt_guard_evidence([row]).messages
    assert TOOL_RESULT_ORIGIN_KEY not in wire[0]
