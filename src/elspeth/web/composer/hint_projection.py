"""Project plugin-authored guidance for the receiving Composer tool offer."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import cache
from typing import cast, overload

from pydantic import JsonValue

from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.prompt_guard import PROMPT_GUARD_CONTENT_PARTS_KEY
from elspeth.web.catalog.schemas import PluginSchemaInfo, PluginSummary
from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript
from elspeth.web.composer.inventory_response_contracts import PLUGIN_INVENTORY_RESPONSE_CONTRACT, parse_plugin_inventory
from elspeth.web.composer.planner_authoring_aids import read_planner_plugin_contract_wire
from elspeth.web.composer.prompt_guard_rendering import json_content_parts
from elspeth.web.composer.tools._generation_responses import PLUGIN_ASSISTANCE_RESPONSE_CONTRACT
from elspeth.web.composer.tools._generation_schema_response import PLUGIN_SCHEMA_RESPONSE_CONTRACT, read_plugin_schema_wire
from elspeth.web.composer.tools._registry import response_contract_for, should_augment_with_plugin_schemas


@cache
def _composer_tool_names() -> frozenset[str]:
    """Names from the sync, async, MCP and planner registrars."""
    from elspeth.composer_mcp.server import _build_tool_defs
    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer.pipeline_planner import planner_terminal_tool_definition
    from elspeth.web.composer.tools._dispatch import get_tool_definitions

    return frozenset(
        [
            *(definition["name"] for definition in get_tool_definitions()),
            *(definition["name"] for definition in _build_tool_defs()),
            planner_terminal_tool_definition(dialect=ToolContractDialect.NONE)["function"]["name"],
        ]
    )


def validate_hint_requirements(hints: tuple[ComposerHint, ...]) -> None:
    """Fail catalog startup when a plugin declares an unavailable tool."""
    registered = _composer_tool_names()
    for hint in hints:
        unknown = hint.requires_tools - registered
        if unknown:
            raise ValueError(f"unknown composer tool in hint requirements: {sorted(unknown)}")


@overload
def project_source_card(card: PluginSummary, offered: frozenset[str]) -> PluginSummary: ...


@overload
def project_source_card(card: PluginSchemaInfo, offered: frozenset[str]) -> PluginSchemaInfo: ...


@overload
def project_source_card(card: PluginAssistance, offered: frozenset[str]) -> PluginAssistance: ...


@overload
def project_source_card(card: tuple[ComposerHint, ...], offered: frozenset[str]) -> tuple[ComposerHint, ...]: ...


def project_source_card(
    card: PluginSummary | PluginSchemaInfo | PluginAssistance | tuple[ComposerHint, ...],
    offered: frozenset[str],
) -> PluginSummary | PluginSchemaInfo | PluginAssistance | tuple[ComposerHint, ...]:
    """Keep only hints whose complete declared requirement is in the offer."""
    if type(offered) is not frozenset:
        raise TypeError("offered Composer tools must be a frozenset")
    if isinstance(card, tuple):
        return tuple(hint for hint in card if hint.requires_tools <= offered)
    if isinstance(card, PluginAssistance):
        hints = tuple(hint for hint in cast(tuple[ComposerHint, ...], card.composer_hints) if hint.requires_tools <= offered)
        return replace(card, composer_hints=hints)
    if isinstance(card, PluginSummary | PluginSchemaInfo):
        hints = tuple(hint for hint in card.composer_hints if hint.requires_tools <= offered)
        return card.model_copy(update={"composer_hints": hints})
    raise TypeError("unsupported Composer source card")


class CorruptDiscoveryResultError(AuditIntegrityError):
    """A server-attributed discovery result does not match its result contract."""


@dataclass(frozen=True, slots=True)
class _ProjectableToolMessage:
    """The owned portion of one provider tool-result message."""

    content: str
    origin: ToolResultOrigin
    record: str


def _record_tool_name(tool_name: object) -> str:
    if type(tool_name) is str and tool_name in _composer_tool_names():
        return repr(tool_name)
    return "<unregistered tool>"


def _admit_tool_message(value: object, index: int) -> _ProjectableToolMessage | None:
    if not isinstance(value, dict) or value.get("role") != "tool":
        return None
    if TOOL_RESULT_ORIGIN_KEY not in value:
        return None
    origin = value[TOOL_RESULT_ORIGIN_KEY]
    tool_name = origin.tool_name if type(origin) is ToolResultOrigin else None
    record = f"request messages[{index}] result for tool {_record_tool_name(tool_name)}"
    if type(origin) is not ToolResultOrigin or type(origin.tool_name) is not str or type(origin.variant) is not ToolResultVariant:
        raise CorruptDiscoveryResultError(f"{record} has an invalid origin record")
    content = value.get("content")
    if type(content) is not str:
        raise CorruptDiscoveryResultError(f"{record} lacks JSON content")
    return _ProjectableToolMessage(content, origin, record)


def _card_tool(tool_name: str) -> bool:
    if tool_name == "emit_pipeline_proposal":
        return True
    try:
        return response_contract_for(tool_name) in {
            PLUGIN_INVENTORY_RESPONSE_CONTRACT,
            PLUGIN_ASSISTANCE_RESPONSE_CONTRACT,
            PLUGIN_SCHEMA_RESPONSE_CONTRACT,
        } or should_augment_with_plugin_schemas(tool_name)
    except KeyError:
        return False


def _project_hints(card: dict[str, JsonValue], hints: tuple[ComposerHint, ...], offered: frozenset[str]) -> bool:
    selected = project_source_card(hints, offered)
    if len(selected) == len(hints):
        return False
    card["composer_hints"] = [cast(JsonValue, hint.to_wire()) for hint in selected]
    return True


def _project_schema_card(card: object, offered: frozenset[str], record: str) -> bool:
    if type(card) is not dict:
        raise CorruptDiscoveryResultError(f"{record} has an invalid plugin schema card")
    try:
        schema = read_plugin_schema_wire(card)
    except (TypeError, ValueError, FrameworkBugError):
        raise CorruptDiscoveryResultError(f"{record} has a plugin schema card outside its owned wire contract") from None
    return _project_hints(card, schema.composer_hints, offered)


def _project_planner_contract(card: object, offered: frozenset[str], record: str) -> bool:
    if type(card) is not dict:
        raise CorruptDiscoveryResultError(f"{record} has an invalid planner plugin contract card")
    try:
        contract = read_planner_plugin_contract_wire(card)
    except (TypeError, ValueError):
        raise CorruptDiscoveryResultError(f"{record} has a planner plugin contract card outside its owned wire contract") from None
    return _project_hints(card, contract.composer_hints, offered)


def _project_completed(
    result: dict[str, JsonValue], tool_name: str, variant: ToolResultVariant, offered: frozenset[str], record: str
) -> bool:
    success = result.get("success")
    if type(success) is not bool:
        raise CorruptDiscoveryResultError(f"{record} lacks its completed discovery outcome")
    affected = result.get("affected_nodes")
    if (
        type(result.get("validation")) is not dict
        or type(affected) is not list
        or any(type(node) is not str for node in affected)
        or type(result.get("version")) is not int
    ):
        raise CorruptDiscoveryResultError(f"{record} has an invalid completed discovery envelope")
    if tool_name in {"list_sources", "list_sinks", "get_plugin_assistance", "get_plugin_schema"}:
        if not success:
            if result.get("data") is not None:
                raise CorruptDiscoveryResultError(f"{record} carries data for a refused discovery")
            return False
        data = result.get("data")
        if data is None and "_unknown_response" in result:
            return False
        if data == "<redacted-response-projection-limit>":
            return False
        if type(data) is not dict:
            raise CorruptDiscoveryResultError(f"{record} lacks its successful discovery data contract")
        if tool_name in {"list_sources", "list_sinks"}:
            try:
                inventory = parse_plugin_inventory(data)
            except (TypeError, ValueError, FrameworkBugError):
                raise CorruptDiscoveryResultError(f"{record} has inventory outside its owned wire contract") from None
            available = data["available"]
            if type(available) is not list:
                raise CorruptDiscoveryResultError(f"{record} has no available inventory list")
            changed = False
            for index, plugin in enumerate(inventory.available):
                card = available[index]
                if type(card) is not dict:
                    raise CorruptDiscoveryResultError(f"{record} has an invalid inventory plugin card")
                changed = _project_hints(card, plugin.composer_hints, offered) or changed
            return changed
        if tool_name == "get_plugin_assistance":
            try:
                assistance = PLUGIN_ASSISTANCE_RESPONSE_CONTRACT.parse(data)
            except (TypeError, ValueError, FrameworkBugError):
                raise CorruptDiscoveryResultError(f"{record} has assistance outside its owned wire contract") from None
            return _project_hints(data, assistance.composer_hints, offered)
        if variant is ToolResultVariant.PLANNER_SCHEMA:
            return _project_planner_contract(data, offered, record)
        return _project_schema_card(data, offered, record)
    if should_augment_with_plugin_schemas(tool_name):
        attachments = result.get("plugin_schemas")
        if attachments is None or attachments == "<redacted-response-mapping>":
            return False
        if success or type(attachments) is not dict:
            raise CorruptDiscoveryResultError(f"{record} has invalid failure schema attachments")
        changed = False
        for card in attachments.values():
            changed = _project_schema_card(card, offered, record) or changed
        return changed
    return False


def _project_feedback(result: dict[str, JsonValue], offered: frozenset[str], record: str) -> bool:
    validation = result.get("validation")
    if result.get("success") is not False or type(validation) is not dict:
        raise CorruptDiscoveryResultError(f"{record} has an invalid planner terminal feedback envelope")
    errors = validation.get("errors")
    if type(errors) is not list:
        raise CorruptDiscoveryResultError(f"{record} has an invalid planner terminal feedback error list")
    changed = False
    for error in errors:
        if type(error) is not dict:
            raise CorruptDiscoveryResultError(f"{record} has an invalid planner terminal feedback error")
        contracts = error.get("plugin_contracts")
        if contracts is None:
            continue
        if type(contracts) is not list:
            raise CorruptDiscoveryResultError(f"{record} has invalid planner terminal feedback contracts")
        for contract in contracts:
            changed = _project_planner_contract(contract, offered, record) or changed
    return changed


def _project_result(
    result: object, tool_name: str, variant: ToolResultVariant, offered: frozenset[str], record: str
) -> tuple[object, bool]:
    if not _card_tool(tool_name):
        return result, False
    if type(result) is dict and result.get("_redaction_status") in (
        "arg_error",
        "plugin_crash",
        "cancelled",
        "failure",
        "response_projection_limit",
    ):
        return result, False
    if variant is ToolResultVariant.ARGUMENT_ERROR:
        if type(result) is not dict or not (
            type(result.get("error")) is str
            or result.get("status") == "ARG_ERROR"
            or result.get("_redaction_status") == "arg_error"
            or (result.get("success") is False and type(result.get("data")) is dict and "argument_error" in result["data"])
        ):
            raise CorruptDiscoveryResultError(f"{record} has an invalid discovery argument envelope")
        return result, False
    if variant is ToolResultVariant.SUBSTITUTION:
        return result, False
    if type(result) is str and result == "<redacted-response-projection-limit>":
        return result, False
    if type(result) is not dict:
        raise CorruptDiscoveryResultError(f"{record} requires a JSON object")
    if variant is ToolResultVariant.TERMINAL_FEEDBACK:
        if tool_name != "emit_pipeline_proposal":
            raise CorruptDiscoveryResultError(f"{record} has an invalid producing tool for terminal feedback")
        return result, _project_feedback(result, offered, record)
    return result, _project_completed(result, tool_name, variant, offered, record)


def project_request_messages[T](messages: list[T], offered: frozenset[str]) -> list[T]:
    """Project only server-attributed tool results in a provider request copy."""
    projected_messages = deepcopy(messages)
    for index, message in enumerate(projected_messages):
        owned = _admit_tool_message(message, index)
        if owned is None:
            continue
        if owned.origin.variant is ToolResultVariant.SUBSTITUTION:
            continue
        try:
            decoded = json.loads(owned.content)
        except json.JSONDecodeError:
            if _card_tool(owned.origin.tool_name):
                raise CorruptDiscoveryResultError(f"{owned.record} contains invalid JSON") from None
            continue
        projected, changed = _project_result(decoded, owned.origin.tool_name, owned.origin.variant, offered, owned.record)
        if changed:
            assert isinstance(message, dict)
            rendered = json.dumps(projected, ensure_ascii=False)
            message["content"] = rendered
            message[PROMPT_GUARD_CONTENT_PARTS_KEY] = json_content_parts(rendered, ensure_ascii=False)
    return projected_messages


def project_wire_result(
    result: dict[str, JsonValue], offered: frozenset[str], tool_name: str, variant: ToolResultVariant
) -> dict[str, JsonValue]:
    """Project an immediate result using the dispatched name and owned outcome."""
    copied = deepcopy(result)
    record = f"MCP result for tool {_record_tool_name(tool_name)}"
    projected, _ = _project_result(copied, tool_name, variant, offered, record)
    if type(projected) is not dict:
        raise CorruptDiscoveryResultError(f"{record} requires a JSON object")
    return projected


def project_hatch_transcript(transcript: AdvisorVisibleTranscript, offered: frozenset[str]) -> AdvisorVisibleTranscript:
    """Project only attributed tool-result events in a hatch request copy."""
    if type(transcript) is not AdvisorVisibleTranscript:
        raise TypeError("hatch transcript must be an owned visible transcript")
    payload = json.loads(transcript.provider_json)
    changed = False
    for index, event in enumerate(payload["events"]):
        if event.get("role") != "tool" or type(event.get("tool_name")) is not str:
            continue
        tool_name = event["tool_name"]
        record = f"hatch events[{index}] result for tool {_record_tool_name(tool_name)}"
        try:
            variant = ToolResultVariant(event["result_variant"])
        except (KeyError, ValueError):
            raise CorruptDiscoveryResultError(f"{record} has an invalid result variant") from None
        if variant is ToolResultVariant.SUBSTITUTION:
            continue
        if type(event.get("content")) is str:
            field = event
            key = "content"
        elif event.get("content_ref") == "legacy_invocations[0].result_canonical":
            invocations = event.get("legacy_invocations")
            if type(invocations) is not list or len(invocations) != 1 or type(invocations[0]) is not dict:
                raise CorruptDiscoveryResultError(f"{record} has invalid result provenance")
            field = invocations[0]
            key = "result_canonical"
        else:
            continue
        content = field.get(key)
        if type(content) is not str:
            continue
        try:
            decoded = json.loads(content)
        except json.JSONDecodeError:
            if _card_tool(tool_name):
                raise CorruptDiscoveryResultError(f"{record} contains invalid JSON") from None
            continue
        projected, row_changed = _project_result(decoded, tool_name, variant, offered, record)
        if row_changed:
            field[key] = json.dumps(projected, ensure_ascii=False)
            changed = True
    if not changed:
        return transcript
    return replace(
        transcript,
        binding=stable_hash({"transcript": transcript.binding, "offered": sorted(offered)}),
        provider_json=json.dumps(payload, ensure_ascii=False),
    )
