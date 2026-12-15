"""Project plugin-authored guidance for Composer delivery and message listings."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace

from pydantic import JsonValue

from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.plugin_assistance import ComposerHint, admit_composer_hint
from elspeth.contracts.prompt_guard import PROMPT_GUARD_CONTENT_PARTS_KEY
from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript
from elspeth.web.composer.discovery_response import HINT_DISCOVERY_RESPONSE_CONTRACTS
from elspeth.web.composer.hint_requirements import COMPOSER_TOOL_NAMES, validate_hint_requirements
from elspeth.web.composer.inventory_response_contracts import parse_plugin_inventory
from elspeth.web.composer.planner_authoring_aids import read_planner_plugin_contract_wire
from elspeth.web.composer.prompt_guard_rendering import JsonPath, json_content_parts
from elspeth.web.composer.stored_tool_invocation import (
    StoredToolInvocation,
    is_stored_tool_invocation_envelope,
    project_tool_invocation_listing,
    read_recorded_variant,
)
from elspeth.web.composer.tool_error_payloads import UNKNOWN_TOOL_REDACTION_STATUS
from elspeth.web.composer.tools._generation_responses import PLUGIN_ASSISTANCE_RESPONSE_CONTRACT
from elspeth.web.composer.tools._generation_schema_response import read_plugin_schema_wire
from elspeth.web.composer.tools._registry import response_contract_for, should_augment_with_plugin_schemas
from elspeth.web.composer.visible_tool_event import VisibleToolEvent


class CorruptDiscoveryResultError(AuditIntegrityError):
    """A server-attributed discovery result does not match its result contract."""


@dataclass(frozen=True, slots=True)
class _ProjectableToolMessage:
    """The owned portion of one provider tool-result message."""

    content: str
    origin: ToolResultOrigin
    record: str


def _record_tool_name(tool_name: JsonValue) -> str:
    if type(tool_name) is str and tool_name in COMPOSER_TOOL_NAMES:
        return repr(tool_name)
    return "<unregistered tool>"


def _admit_tool_message(value: object, index: int) -> _ProjectableToolMessage | None:
    if not isinstance(value, Mapping) or value.get("role") != "tool":
        return None
    if type(value) is not dict:
        raise CorruptDiscoveryResultError(f"request messages[{index}] tool result must be an exact dict")
    if TOOL_RESULT_ORIGIN_KEY not in value:
        raise CorruptDiscoveryResultError(f"request messages[{index}] result lacks its origin record")
    origin = value[TOOL_RESULT_ORIGIN_KEY]
    tool_name = origin.tool_name if type(origin) is ToolResultOrigin else None
    record = f"request messages[{index}] result for tool {_record_tool_name(tool_name)}"
    if type(origin) is not ToolResultOrigin:
        raise CorruptDiscoveryResultError(f"{record} has an invalid origin record")
    if "tool_call_id" not in value or type(value["tool_call_id"]) is not str:
        raise CorruptDiscoveryResultError(f"{record} requires an exact string tool_call_id")
    content = value.get("content")
    if type(content) is not str:
        raise CorruptDiscoveryResultError(f"{record} lacks JSON content")
    return _ProjectableToolMessage(content, origin, record)


def _card_tool(tool_name: str) -> bool:
    if tool_name == "emit_pipeline_proposal":
        return True
    try:
        return response_contract_for(tool_name) in HINT_DISCOVERY_RESPONSE_CONTRACTS or should_augment_with_plugin_schemas(tool_name)
    except KeyError:
        return False


type _SelectHints = Callable[[tuple[ComposerHint, ...]], Iterable[ComposerHint]]


def _project_hints(card: dict[str, JsonValue], hints: tuple[ComposerHint, ...], select_hints: _SelectHints) -> bool:
    """Render admitted hints into the consumer's copy of the card."""
    card["composer_hints"] = [hint.text for hint in select_hints(hints)]
    return True


def _project_schema_card(card: JsonValue, select_hints: _SelectHints, record: str) -> bool:
    if type(card) is not dict:
        raise CorruptDiscoveryResultError(f"{record} has an invalid plugin schema card")
    try:
        schema = read_plugin_schema_wire(card)
    except (TypeError, ValueError, FrameworkBugError):
        raise CorruptDiscoveryResultError(f"{record} has a plugin schema card outside its owned wire contract") from None
    return _project_hints(card, schema.composer_hints, select_hints)


def _project_planner_contract(card: JsonValue, select_hints: _SelectHints, record: str) -> bool:
    if type(card) is not dict:
        raise CorruptDiscoveryResultError(f"{record} has an invalid planner plugin contract card")
    try:
        contract = read_planner_plugin_contract_wire(card)
    except (TypeError, ValueError):
        raise CorruptDiscoveryResultError(f"{record} has a planner plugin contract card outside its owned wire contract") from None
    return _project_hints(card, contract.composer_hints, select_hints)


def _project_completed(
    result: dict[str, JsonValue], tool_name: str, variant: ToolResultVariant, select_hints: _SelectHints, record: str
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
                changed = _project_hints(card, plugin.composer_hints, select_hints) or changed
            return changed
        if tool_name == "get_plugin_assistance":
            try:
                assistance = PLUGIN_ASSISTANCE_RESPONSE_CONTRACT.parse(data)
            except (TypeError, ValueError, FrameworkBugError):
                raise CorruptDiscoveryResultError(f"{record} has assistance outside its owned wire contract") from None
            return _project_hints(data, assistance.composer_hints, select_hints)
        if variant is ToolResultVariant.PLANNER_SCHEMA:
            return _project_planner_contract(data, select_hints, record)
        return _project_schema_card(data, select_hints, record)
    if should_augment_with_plugin_schemas(tool_name):
        attachments = result.get("plugin_schemas")
        if attachments is None or attachments == "<redacted-response-mapping>":
            return False
        if success or type(attachments) is not dict:
            raise CorruptDiscoveryResultError(f"{record} has invalid failure schema attachments")
        changed = False
        for card in attachments.values():
            changed = _project_schema_card(card, select_hints, record) or changed
        return changed
    return False


def _project_feedback(result: dict[str, JsonValue], select_hints: _SelectHints, record: str) -> bool:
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
            changed = _project_planner_contract(contract, select_hints, record) or changed
    return changed


def _project_post_call_hints(result: dict[str, JsonValue], select_hints: _SelectHints, record: str) -> None:
    """Render only the envelope field. A tool's data may contain arbitrary user JSON."""
    raw = result["post_call_hints"]
    if raw in ("<redacted-response-sequence>", "<redacted-response-projection-limit>"):
        del result["post_call_hints"]
        return
    if type(raw) is not list:
        raise CorruptDiscoveryResultError(f"{record} has invalid post-call hints")
    try:
        hints = tuple(admit_composer_hint(item) for item in raw)
        validate_hint_requirements(hints)
    except (TypeError, ValueError):
        raise CorruptDiscoveryResultError(f"{record} has invalid post-call hints") from None
    visible: list[JsonValue] = [hint.text for hint in select_hints(hints)]
    if visible:
        result["post_call_hints"] = visible
    else:
        del result["post_call_hints"]


def _project_result(
    result: JsonValue, tool_name: str, variant: ToolResultVariant, select_hints: _SelectHints, record: str
) -> tuple[JsonValue, bool]:
    # Post-call guidance belongs to the shared envelope, including results
    # from tools without plugin cards (e.g. list_blobs and diff_pipeline).
    projected_hints = False
    if variant is ToolResultVariant.COMPLETED and tool_name in COMPOSER_TOOL_NAMES and type(result) is dict and "post_call_hints" in result:
        _project_post_call_hints(result, select_hints, record)
        projected_hints = True
    if not _card_tool(tool_name):
        return result, projected_hints
    if type(result) is dict and "_redaction_status" in result:
        if result["_redaction_status"] in (
            "arg_error",
            "plugin_crash",
            "cancelled",
            "failure",
            "response_projection_limit",
            UNKNOWN_TOOL_REDACTION_STATUS,
        ):
            return result, projected_hints
        raise CorruptDiscoveryResultError(f"{record} has an unrecognized redaction status")
    if variant is ToolResultVariant.ARGUMENT_ERROR:
        if type(result) is not dict:
            raise CorruptDiscoveryResultError(f"{record} has an invalid discovery argument envelope")
        data = result["data"] if "data" in result else None
        if not (
            type(result.get("error")) is str
            or result.get("status") == "ARG_ERROR"
            or ("success" in result and result["success"] is False and type(data) is dict and "argument_error" in data)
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
        return result, _project_feedback(result, select_hints, record)
    cards_changed = _project_completed(result, tool_name, variant, select_hints, record)
    return result, cards_changed or projected_hints


def _project_offered_result(
    result: JsonValue, tool_name: str, variant: ToolResultVariant, offered: frozenset[str], record: str
) -> tuple[JsonValue, bool]:
    """Project a delivery using its concrete tool offer."""

    def select_offered_hints(hints: tuple[ComposerHint, ...]) -> Iterable[ComposerHint]:
        if type(offered) is not frozenset:
            raise TypeError("offered Composer tools must be a frozenset")
        return (hint for hint in hints if hint.requires_tools <= offered)

    return _project_result(result, tool_name, variant, select_offered_hints, record)


def project_request_messages[T](messages: list[T], offered: frozenset[str]) -> list[T]:
    """Project only server-attributed tool results in a provider request copy."""
    admitted = [_admit_tool_message(message, index) for index, message in enumerate(messages)]
    projected_messages = deepcopy(messages)
    for message, owned in zip(projected_messages, admitted, strict=True):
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
        projected, changed = _project_offered_result(decoded, owned.origin.tool_name, owned.origin.variant, offered, owned.record)
        if changed:
            assert isinstance(message, dict)
            rendered = json.dumps(projected, ensure_ascii=False)
            message["content"] = rendered
            message[PROMPT_GUARD_CONTENT_PARTS_KEY] = json_content_parts(
                rendered, ensure_ascii=False, reference_paths=_reference_paths(projected, owned.origin)
            )
    return projected_messages


def _reference_paths(result: JsonValue, origin: ToolResultOrigin) -> frozenset[JsonPath]:
    """Rebuild the producer's reference partition after rendering the hints."""
    assert type(result) is dict
    if origin.variant is ToolResultVariant.TERMINAL_FEEDBACK:
        validation = result["validation"]
        assert type(validation) is dict
        errors = validation["errors"]
        assert type(errors) is list
        paths: set[JsonPath] = set()
        for index, entry in enumerate(errors):
            assert type(entry) is dict
            if "plugin_contracts" in entry:
                paths.add(("validation", "errors", index, "plugin_contracts"))
        return frozenset(paths)
    if origin.tool_name == "get_plugin_schema":
        return frozenset({("data",)})
    if should_augment_with_plugin_schemas(origin.tool_name):
        return frozenset({("plugin_schemas",)})
    return frozenset()


def project_wire_result(
    result: dict[str, JsonValue], offered: frozenset[str], tool_name: str, variant: ToolResultVariant
) -> dict[str, JsonValue]:
    """Project an immediate result using the dispatched name and owned outcome."""
    ToolResultOrigin(tool_name, variant)
    copied = deepcopy(result)
    record = f"MCP result for tool {_record_tool_name(tool_name)}"
    projected, _ = _project_offered_result(copied, tool_name, variant, offered, record)
    if type(projected) is not dict:
        raise CorruptDiscoveryResultError(f"{record} requires a JSON object")
    return projected


def _select_all_stored_hints(hints: tuple[ComposerHint, ...]) -> tuple[ComposerHint, ...]:
    return hints


def _project_listed_content(content: str, tool_name: str, variant: ToolResultVariant) -> str:
    if tool_name not in COMPOSER_TOOL_NAMES or variant is ToolResultVariant.SUBSTITUTION:
        return content
    try:
        result = json.loads(content)
    except json.JSONDecodeError:
        if not _card_tool(tool_name):
            return content
        raise CorruptDiscoveryResultError("Listed tool result contains invalid JSON") from None
    projected, changed = _project_result(result, tool_name, variant, _select_all_stored_hints, "Listed tool result")
    return canonical_json(projected) if changed else content


def project_listed_tool_result(content: str, envelope: dict[str, JsonValue], visible: VisibleToolEvent | None) -> str:
    """Render all stored hints as text in the listing's detached envelope and result.

    The hash fields in this view identify the corresponding stored evidence.
    """
    if visible is not None:
        if visible.tool_name in COMPOSER_TOOL_NAMES:
            payload = json.loads(visible.payload_json)
            display_variant = read_recorded_variant(payload, "display_result_variant", visible.tool_name)
            content = _project_listed_content(content, visible.tool_name, display_variant)
            selected = payload["selected_result"]
            if selected is not None:
                selected_variant = read_recorded_variant(payload, "result_variant", visible.tool_name)
                rendered = _project_listed_content(selected, visible.tool_name, selected_variant)
                if rendered != selected:
                    payload["selected_result"] = rendered
                    envelope["payload_json"] = json.dumps(payload, ensure_ascii=False)
        envelope["stored_payload_hash"] = envelope.pop("payload_hash")
        envelope["stored_display_arguments_hash"] = envelope.pop("display_arguments_hash")
        envelope["stored_display_result_hash"] = envelope.pop("display_result_hash")
        return content
    if is_stored_tool_invocation_envelope(envelope):
        invocation = StoredToolInvocation.from_envelope(envelope)
        canonical = invocation.result_canonical
        if canonical is not None:
            assert invocation.result_variant is not None
            canonical = _project_listed_content(canonical, invocation.tool_name, invocation.result_variant)
        project_tool_invocation_listing(envelope, canonical)
        return _project_listed_content(content, invocation.tool_name, invocation.display_variant)
    return content


def project_hatch_transcript(transcript: AdvisorVisibleTranscript, offered: frozenset[str]) -> AdvisorVisibleTranscript:
    """Project only attributed tool-result events in a hatch request copy."""
    return _project_transcript(transcript, offered, hatch=True)


def project_advisor_transcript(transcript: AdvisorVisibleTranscript) -> AdvisorVisibleTranscript:
    """Create the Advisor delivery text for its empty tool offer."""
    return _project_transcript(transcript, frozenset(), hatch=False)


def _project_transcript(transcript: AdvisorVisibleTranscript, offered: frozenset[str], *, hatch: bool) -> AdvisorVisibleTranscript:
    if type(transcript) is not AdvisorVisibleTranscript:
        raise TypeError("transcript must be an owned visible transcript")
    payload = json.loads(transcript.provider_json)
    changed = False
    for index, event in enumerate(payload["events"]):
        if event["role"] != "tool":
            continue
        location = f"{'hatch' if hatch else 'Advisor'} events[{index}]"
        persisted = event["source"] == "persisted_session"
        invocations = event["legacy_invocations"] if "legacy_invocations" in event else []
        if type(invocations) is not list or any(type(invocation) is not dict for invocation in invocations):
            raise CorruptDiscoveryResultError(f"{location} has invalid result provenance")
        name = event["tool_name"] if "tool_name" in event else invocations[0]["tool_name"] if len(invocations) == 1 else None
        content_variant_key = "result_variant"
        if persisted:
            selected = event.get("selected_result_retained") is True
            content_variant_key = "selected_variant" if selected else "display_variant"
            other_variant_key = "display_variant" if selected else "selected_variant"
            if other_variant_key in event:
                _recorded_variant(event, other_variant_key, name, location)
        content_changed = _project_event_result(event, "content", content_variant_key, name, offered, location, persisted=persisted)
        changed = content_changed or changed
        for invocation in invocations:
            canonical_changed = _project_event_result(
                invocation, "result_canonical", "result_variant", invocation["tool_name"], offered, location, persisted=persisted
            )
            changed = canonical_changed or changed
        if (
            "content_ref" in event
            and event["content_ref"] == "legacy_invocations[0].result_canonical"
            and (len(invocations) != 1 or "result_canonical" not in invocations[0])
        ):
            raise CorruptDiscoveryResultError(f"{location} has invalid result provenance")
    if not changed:
        return transcript
    return replace(
        transcript,
        binding=stable_hash({"transcript": transcript.binding, "offered": sorted(offered)}) if hatch else transcript.binding,
        provider_json=json.dumps(payload, ensure_ascii=False),
    )


def _recorded_variant(fields: Mapping[str, JsonValue], key: str, tool_name: JsonValue, location: str) -> ToolResultVariant:
    try:
        return read_recorded_variant(fields, key, tool_name)
    except AuditIntegrityError as exc:
        raise CorruptDiscoveryResultError(f"{location} result for tool {_record_tool_name(tool_name)}: {exc}") from exc


def _project_event_result(
    field: dict[str, JsonValue],
    key: str,
    variant_key: str,
    tool_name: JsonValue,
    offered: frozenset[str],
    location: str,
    *,
    persisted: bool,
) -> bool:
    content = field[key] if key in field else None
    if content is None:
        if variant_key in field:
            _recorded_variant(field, variant_key, tool_name, location)
        return False
    record = f"{location} result for tool {_record_tool_name(tool_name)}"
    if not persisted and variant_key not in field:
        raise CorruptDiscoveryResultError(f"{record}: Live tool result lacks its result variant")
    variant = _recorded_variant(field, variant_key, tool_name, location)
    if type(content) is not str:
        raise CorruptDiscoveryResultError(f"{record} lacks serialized content")
    if type(tool_name) is not str:
        raise CorruptDiscoveryResultError(f"{record} lacks its tool name")
    if tool_name not in COMPOSER_TOOL_NAMES or variant is ToolResultVariant.SUBSTITUTION:
        return False
    try:
        decoded = json.loads(content)
    except json.JSONDecodeError:
        if not _card_tool(tool_name):
            return False
        raise CorruptDiscoveryResultError(f"{record} contains invalid JSON") from None
    projected, changed = _project_offered_result(decoded, tool_name, variant, offered, record)
    if changed:
        field[key] = json.dumps(projected, ensure_ascii=False)
    return changed
