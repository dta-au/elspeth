"""Project plugin-authored guidance for Composer delivery and message listings."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import fields, replace
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError

from elspeth.contracts.composer_audit import ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_messages import AssistantMessage, ComposerMessage, SystemMessage, ToolResultMessage, UserMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.json_parser import parse_json_strict
from elspeth.contracts.plugin_assistance import ComposerHint, admit_composer_hint
from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript, _CurrentEvent, _StoredEvent, _TranscriptInvocation
from elspeth.web.composer.call_arguments import UNKNOWN_TOOL_REDACTION_STATUS
from elspeth.web.composer.context_budget import CONTEXT_BUDGET_TOOL_RESULT_STUB
from elspeth.web.composer.discovery_response import BOUNDED_READS_WITHOUT_VALIDATION, PLUGIN_DISCOVERY_RESPONSE_CONTRACTS
from elspeth.web.composer.discovery_response import CorruptDiscoveryResultError as CorruptDiscoveryResultError
from elspeth.web.composer.hint_requirements import COMPOSER_TOOL_NAMES, validate_hint_requirements
from elspeth.web.composer.inventory_response_contracts import parse_plugin_inventory
from elspeth.web.composer.planner_authoring_aids import read_planner_plugin_contract_wire
from elspeth.web.composer.prompt_guard_rendering import JsonPath, json_content_parts
from elspeth.web.composer.redaction import (
    REDACTED_UNKNOWN_RESPONSE_FIELD,
    REDACTED_UNKNOWN_RESPONSE_KEY,
    GetBlobContentValidationModel,
    hidden_response_field_names,
    is_projected_response_structure,
    is_response_projection_limit,
    is_withheld_response_mapping,
    is_withheld_response_sequence,
    projected_response_field_names,
)
from elspeth.web.composer.stored_result import require_invocation_display
from elspeth.web.composer.stored_tool_invocation import (
    StoredToolInvocation,
    is_stored_tool_invocation_envelope,
    parse_recorded_variant,
    project_tool_invocation_listing,
)
from elspeth.web.composer.tool_result_envelope import TOOL_RESULT_POST_DISPATCH_KEYS, tool_result_keys
from elspeth.web.composer.tools._generation_responses import PLUGIN_ASSISTANCE_RESPONSE_CONTRACT
from elspeth.web.composer.tools._generation_schema_response import PluginSchemaSnapshot, read_plugin_schema_wire
from elspeth.web.composer.tools._registry import response_contract_for, should_augment_with_plugin_schemas
from elspeth.web.composer.visible_tool_event import (
    VISIBLE_TOOL_EVENT_KIND,
    VISIBLE_TOOL_EVENT_SCHEMA,
    ListedVisibleToolEvent,
    VisibleToolEvent,
    VisibleToolEventContent,
)
from elspeth.web.sessions.protocol import ChatMessageRecord

# The field names a stored display copy carries in place of those of a plugin schema card.
_REDACTED_SCHEMA_CARD_FIELDS: Final = projected_response_field_names(frozenset(field.name for field in fields(PluginSchemaSnapshot)))


def _record_tool_name(tool_name: JsonValue) -> str:
    if type(tool_name) is str and tool_name in COMPOSER_TOOL_NAMES:
        return repr(tool_name)
    return "<unregistered tool>"


def _card_tool(tool_name: str) -> bool:
    if tool_name == "emit_pipeline_proposal":
        return True
    try:
        return response_contract_for(tool_name) in PLUGIN_DISCOVERY_RESPONSE_CONTRACTS or should_augment_with_plugin_schemas(tool_name)
    except KeyError:
        return False


type _SelectHints = Callable[[tuple[ComposerHint, ...]], Iterable[ComposerHint]]


def _project_hints(card: dict[str, JsonValue], hints: tuple[ComposerHint, ...], select_hints: _SelectHints, record: str) -> bool:
    """Render admitted hints into the consumer's copy of the card."""
    try:
        validated = validate_hint_requirements(hints)
    except (TypeError, ValueError):
        raise CorruptDiscoveryResultError(f"{record} has invalid composer hints") from None
    card["composer_hints"] = [hint.text for hint in select_hints(validated)]
    return True


def _project_schema_card(card: JsonValue, select_hints: _SelectHints, record: str) -> bool:
    if type(card) is not dict:
        raise CorruptDiscoveryResultError(f"{record} has an invalid plugin schema card")
    try:
        schema = read_plugin_schema_wire(card)
    except (TypeError, ValueError, FrameworkBugError):
        raise CorruptDiscoveryResultError(f"{record} has a plugin schema card outside its owned wire contract") from None
    return _project_hints(card, schema.composer_hints, select_hints, record)


def _are_redacted_schema_cards(attachments: dict[str, JsonValue]) -> bool:
    """Whether every attached card is the redacted copy of a plugin schema card, which has no hints to render."""
    return (
        attachments.keys() == hidden_response_field_names(len(attachments))
        and all(type(card) is dict and card.keys() == _REDACTED_SCHEMA_CARD_FIELDS for card in attachments.values())
        and is_projected_response_structure(attachments)
    )


def _project_planner_contract(card: JsonValue, select_hints: _SelectHints, record: str) -> bool:
    if type(card) is not dict:
        raise CorruptDiscoveryResultError(f"{record} has an invalid planner plugin contract card")
    try:
        contract = read_planner_plugin_contract_wire(card)
    except CorruptDiscoveryResultError:
        raise CorruptDiscoveryResultError(f"{record} has a planner plugin contract card outside its owned wire contract") from None
    return _project_hints(card, contract.composer_hints, select_hints, record)


class UnreadableToolDisplay(CorruptDiscoveryResultError):
    """One display row cannot be shown or used to infer an outcome."""


_FRAMING_KEYS: Final = frozenset(tool_result_keys(data=True)) | {REDACTED_UNKNOWN_RESPONSE_FIELD}


class _StoredArgumentFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    field_count: int
    validation_error_count: int | None = None
    error: str | None = None


class _StoredFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    error_class: str
    error_message: str | None
    error_category: str | None = None
    result: _StoredArgumentFailure | None = None


def _require_projected_modes(exc: ValidationError, record: str) -> None:
    """Admit only the exact projected variant of the nested branch mode."""
    # A branch mode is a literal at dispatch. The public scalar projector
    # replaces it with its fixed text token. All other validation errors
    # are damage, including that token anywhere else a literal is required.
    for error in exc.errors(include_url=False):
        loc = error["loc"]
        if not (
            error["type"] == "literal_error"
            and error["input"] == "<redacted-response-text>"
            and len(loc) == 6
            and loc[0] in {"errors", "warnings", "suggestions"}
            and loc[2:4] == ("row_union_schema", "branches")
            and loc[5] == "mode"
        ):
            raise CorruptDiscoveryResultError(f"{record} has an invalid completed discovery envelope") from None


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
    if is_withheld_response_sequence(raw):
        del result["post_call_hints"]
        return
    if type(raw) is not list or not raw:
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
    content: str,
    tool_name: str | None,
    variant: ToolResultVariant,
    select_hints: _SelectHints,
    record: str,
    *,
    stored: bool,
    display: bool = False,
    status: ComposerToolStatus | None = None,
) -> str | None:
    """Decode one body, returning new text only when rendering changed it.

    Stored display and selected bytes come from different writers. Only live
    substitutions can be arbitrary provider feedback without a result envelope.
    """
    if stored:
        if not display and variant is ToolResultVariant.SUBSTITUTION and content == CONTEXT_BUDGET_TOOL_RESULT_STUB:
            return None
        result, error = parse_json_strict(content)
        if error is not None:
            raise CorruptDiscoveryResultError(f"{record} contains invalid JSON")
    else:
        try:
            result = json.loads(content)
        except json.JSONDecodeError:
            if tool_name is not None and not _card_tool(tool_name):
                return None
            raise CorruptDiscoveryResultError(f"{record} contains invalid JSON") from None
    card = tool_name is not None and _card_tool(tool_name)
    if type(result) is not dict:
        if not stored and not card:
            return None
        raise CorruptDiscoveryResultError(f"{record} requires a JSON object")

    if stored and variant is ToolResultVariant.TERMINAL_FEEDBACK:
        raise CorruptDiscoveryResultError(f"{record} has a live-only terminal result")
    if (
        display
        and variant is not ToolResultVariant.COMPLETED
        and (
            variant is ToolResultVariant.PLANNER_SCHEMA
            or result.get("_redaction_status") not in ("arg_error", "plugin_crash", "cancelled", "failure")
        )
    ):
        raise CorruptDiscoveryResultError(f"{record} lacks its recorded disposition")

    if "_redaction_status" in result:
        disposition = result["_redaction_status"]
        if disposition == "response_projection_limit" and (
            len(result) == 1 or (tool_name == "set_pipeline" and result.keys() == {"_redaction_status", *TOOL_RESULT_POST_DISPATCH_KEYS})
        ):
            return None
        if (
            disposition == UNKNOWN_TOOL_REDACTION_STATUS
            and result.get("success") is False
            and result.get("data") == {"error": "Unknown tool"}
            and len(result) == 3
        ):
            return None
        if disposition in ("arg_error", "plugin_crash", "cancelled", "failure"):
            argument = disposition == "arg_error"
            if (
                stored
                and tool_name is not None
                and variant is not (ToolResultVariant.ARGUMENT_ERROR if argument else ToolResultVariant.SUBSTITUTION)
            ):
                raise CorruptDiscoveryResultError(f"{record} has an inconsistent disposition")
            del result["_redaction_status"]
            try:
                failure = _StoredFailure.model_validate(result)
            except ValidationError:
                raise CorruptDiscoveryResultError(f"{record} has an invalid tool failure") from None
            if argument:
                if "error_category" not in result or (
                    failure.error_category is not None and failure.error_category not in ToolArgumentErrorCategory
                ):
                    raise CorruptDiscoveryResultError(f"{record} has an invalid argument failure")
            elif len(result) != 2:
                raise CorruptDiscoveryResultError(f"{record} has an invalid failure envelope")
            return None
        raise CorruptDiscoveryResultError(f"{record} has an unrecognized redaction status")

    if variant is ToolResultVariant.ARGUMENT_ERROR:
        data = result.get("data")
        if not (
            type(result.get("error")) is str
            or result.get("status") == "ARG_ERROR"
            or (result.get("success") is False and type(data) is dict and "argument_error" in data)
        ):
            raise CorruptDiscoveryResultError(f"{record} has an invalid discovery argument envelope")
        return None
    if not stored and variant is ToolResultVariant.SUBSTITUTION:
        return None
    if variant is ToolResultVariant.TERMINAL_FEEDBACK:
        changed = _project_feedback(result, select_hints, record)
        return json.dumps(result, ensure_ascii=False) if changed else None

    if stored and (tool_name == "request_advisor_hint" or (tool_name is None and "status" in result)):
        if (
            result.get("status") not in ("ADVISOR_ERROR", "SUCCESS", "BUDGET_EXHAUSTED", "COMPOSE_TIMEOUT", "DEADLINE_TOO_CLOSE")
            or type(result.get("budget_used")) is not int
            or type(result.get("budget_remaining")) is not int
        ):
            raise CorruptDiscoveryResultError(f"{record} has an invalid advisor disposition")
        return None
    if card or stored:
        success = result.get("success")
        if type(success) is not bool or (status is not None and success != (status is ComposerToolStatus.SUCCESS)):
            raise CorruptDiscoveryResultError(f"{record} lacks its completed discovery outcome")
        validation = result.get("validation")
        affected = result.get("affected_nodes")
        invalid = f"{record} has an invalid completed discovery envelope"
        if (
            not ((type(affected) is list and all(type(node) is str for node in affected)) or is_response_projection_limit(affected))
            or type(result.get("version")) is not int
        ):
            raise CorruptDiscoveryResultError(invalid)
        if stored:
            keys = _FRAMING_KEYS | set(TOOL_RESULT_POST_DISPATCH_KEYS) if tool_name in ("set_pipeline", None) else _FRAMING_KEYS
            if not result.keys() <= keys or (
                REDACTED_UNKNOWN_RESPONSE_FIELD in result and result[REDACTED_UNKNOWN_RESPONSE_FIELD] != REDACTED_UNKNOWN_RESPONSE_KEY
            ):
                raise CorruptDiscoveryResultError(invalid)
            if "validation" not in result:
                if not success or (tool_name is not None and tool_name not in BOUNDED_READS_WITHOUT_VALIDATION) or "data" not in result:
                    raise CorruptDiscoveryResultError(invalid)
            elif not is_withheld_response_mapping(validation):
                try:
                    GetBlobContentValidationModel.model_validate(validation, strict=True)
                except ValidationError as exc:
                    _require_projected_modes(exc, record)
        elif type(validation) is not dict and not is_withheld_response_mapping(validation):
            raise CorruptDiscoveryResultError(invalid)

    def project_cards(tool_name: str, success: bool) -> bool:
        if tool_name in {"list_sources", "list_sinks", "get_plugin_assistance", "get_plugin_schema"}:
            if not success:
                if result.get("data") is not None:
                    raise CorruptDiscoveryResultError(f"{record} carries data for a refused discovery")
                return False
            data = result.get("data")
            if data is None and "_unknown_response" in result:
                return False
            if is_response_projection_limit(data):
                return False
            if type(data) is not dict:
                raise CorruptDiscoveryResultError(f"{record} lacks its successful discovery data contract")
            if tool_name in {"list_sources", "list_sinks"}:
                try:
                    parse_plugin_inventory(data)
                except (TypeError, ValueError, FrameworkBugError):
                    raise CorruptDiscoveryResultError(f"{record} has inventory outside its owned wire contract") from None
                available = data["available"]
                if type(available) is not list or any(type(card) is not dict for card in available):
                    raise CorruptDiscoveryResultError(f"{record} has an invalid inventory list")
                return False
            if tool_name == "get_plugin_assistance":
                try:
                    assistance = PLUGIN_ASSISTANCE_RESPONSE_CONTRACT.parse(data)
                except (TypeError, ValueError, FrameworkBugError):
                    raise CorruptDiscoveryResultError(f"{record} has assistance outside its owned wire contract") from None
                return _project_hints(data, assistance.composer_hints, select_hints, record)
            if variant is ToolResultVariant.PLANNER_SCHEMA:
                return _project_planner_contract(data, select_hints, record)
            return _project_schema_card(data, select_hints, record)
        if should_augment_with_plugin_schemas(tool_name):
            attachments = result.get("plugin_schemas")
            if attachments is None or is_withheld_response_mapping(attachments):
                return False
            if success or type(attachments) is not dict:
                raise CorruptDiscoveryResultError(f"{record} has invalid failure schema attachments")
            if _are_redacted_schema_cards(attachments):
                return False
            changed = False
            for card in attachments.values():
                changed = _project_schema_card(card, select_hints, record) or changed
            return changed
        return False

    changed = False
    if variant is ToolResultVariant.COMPLETED and tool_name in COMPOSER_TOOL_NAMES and "post_call_hints" in result:
        _project_post_call_hints(result, select_hints, record)
        changed = True
    if card and tool_name is not None:
        changed = project_cards(tool_name, result["success"]) or changed
    if not changed:
        return None
    return canonical_json(result) if select_hints is _select_all_stored_hints else json.dumps(result, ensure_ascii=False)


def _project_offered_result(
    content: str, tool_name: str, variant: ToolResultVariant, offered: frozenset[str], record: str, *, stored: bool, display: bool = False
) -> str | None:
    """Project a delivery using its concrete tool offer."""

    def select_offered_hints(hints: tuple[ComposerHint, ...]) -> Iterable[ComposerHint]:
        if type(offered) is not frozenset:
            raise TypeError("offered Composer tools must be a frozenset")
        return (hint for hint in hints if hint.requires_tools <= offered)

    return _project_result(content, tool_name, variant, select_offered_hints, record, stored=stored, display=display)


def project_request_messages(messages: Sequence[ComposerMessage], offered: frozenset[str]) -> list[ComposerMessage]:
    """Replace attributed results with offer-specific copies and matching guard partitions."""
    projected_messages = list(messages)
    for index, message in enumerate(projected_messages):
        if type(message) is not ToolResultMessage:
            if type(message) not in (SystemMessage, UserMessage, AssistantMessage):
                raise CorruptDiscoveryResultError(f"request messages[{index}] must be an owned Composer message")
            continue
        origin = message.origin
        if origin.variant is ToolResultVariant.SUBSTITUTION:
            continue
        record = f"request messages[{index}] result for tool {_record_tool_name(origin.tool_name)}"
        rendered = _project_offered_result(message.content, origin.tool_name, origin.variant, offered, record, stored=False)
        if rendered is not None:
            projected = json.loads(rendered)
            projected_messages[index] = ToolResultMessage(
                tool_call_id=message.tool_call_id,
                content=rendered,
                content_parts=json_content_parts(rendered, ensure_ascii=False, reference_paths=_reference_paths(projected, origin)),
                origin=origin,
                cache_control=message.cache_control,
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
    record = f"MCP result for tool {_record_tool_name(tool_name)}"
    wire = json.dumps(result, ensure_ascii=False)
    projected = _project_offered_result(wire, tool_name, variant, offered, record, stored=False)
    decoded = json.loads(projected if projected is not None else wire)
    if type(decoded) is not dict:
        raise CorruptDiscoveryResultError(f"{record} requires a JSON object")
    return decoded


def _select_all_stored_hints(hints: tuple[ComposerHint, ...]) -> tuple[ComposerHint, ...]:
    return hints


def _project_listed_content(content: str, tool_name: str, variant: ToolResultVariant) -> str:
    shown = _project_result(content, tool_name, variant, _select_all_stored_hints, "Listed tool result", stored=True)
    return content if shown is None else shown


def require_primary_tool_display(content: str) -> None:
    """A primary row without an operation companion has no tool attribution."""
    try:
        _project_result(content, None, ToolResultVariant.COMPLETED, _select_all_stored_hints, "Primary tool result", stored=True)
    except CorruptDiscoveryResultError as exc:
        raise UnreadableToolDisplay(str(exc)) from exc


def _bound_display(content: str, evidence: VisibleToolEvent | StoredToolInvocation, variant: ToolResultVariant) -> str:
    """Check linkage and render the original display only once."""
    try:
        if type(evidence) is VisibleToolEvent:
            if hashlib.sha256(content.encode("utf-8")).hexdigest() != evidence.display_result_hash:
                raise AuditIntegrityError("Tool display differs from its visible event")
            status = None
        else:
            require_invocation_display(content, evidence)
            status = evidence.status
        projected = _project_result(
            content, evidence.tool_name, variant, _select_all_stored_hints, "Listed tool result", stored=True, display=True, status=status
        )
        return content if projected is None else projected
    except (AuditIntegrityError, UnicodeEncodeError) as exc:
        raise UnreadableToolDisplay("The stored tool display is unreadable") from exc


def require_bound_tool_display(row: ChatMessageRecord) -> None:
    """Check a display for outcome classification without rendering selected evidence."""
    if not row.tool_calls or len(row.tool_calls) != 1:
        raise AuditIntegrityError("Tool display requires one stored envelope")
    envelope = row.tool_calls[0]
    if is_stored_tool_invocation_envelope(envelope):
        invocation = StoredToolInvocation.from_envelope(envelope)
        _bound_display(row.content, invocation, invocation.display_variant)
    else:
        visible = VisibleToolEvent.from_envelope(envelope)
        _bound_display(row.content, visible, ToolResultVariant(json.loads(visible.payload_json)["display_result_variant"]))


def project_listed_tool_result(content: str, envelope: object, visible: VisibleToolEvent | None) -> str:
    """Replace the detached storage object only after admitting the entire record."""
    if type(envelope) is not dict:
        raise AuditIntegrityError("A listing requires a detached tool envelope")
    if visible is not None:
        payload: VisibleToolEventContent = json.loads(visible.payload_json)
        rendered_content = _bound_display(content, visible, ToolResultVariant(payload["display_result_variant"]))
        selected = payload["selected_result"]
        if selected is not None:
            variant = ToolResultVariant(payload["result_variant"])
            payload["selected_result"] = _project_listed_content(selected, visible.tool_name, variant)
        listed: ListedVisibleToolEvent = {
            "_kind": VISIBLE_TOOL_EVENT_KIND,
            "schema": VISIBLE_TOOL_EVENT_SCHEMA,
            "session_id": visible.session_id,
            "operation_id": visible.operation_id,
            "operation_epoch": visible.operation_epoch,
            "producer_declared_request_id": visible.producer_declared_request_id,
            "tool_call_id": visible.tool_call_id,
            "tool_name": visible.tool_name,
            "payload_json": visible.payload_json if selected == payload["selected_result"] else json.dumps(payload, ensure_ascii=False),
            "parent_assistant_id": visible.parent_assistant_id,
            "stored_payload_hash": visible.payload_hash,
            "stored_display_arguments_hash": visible.display_arguments_hash,
            "stored_display_result_hash": visible.display_result_hash,
        }
        envelope.clear()
        envelope.update(listed)
        return rendered_content
    invocation = StoredToolInvocation.from_envelope(envelope)
    rendered_content = _bound_display(content, invocation, invocation.display_variant)
    listed_invocation = project_tool_invocation_listing(invocation, rendered_content if invocation.result_canonical is not None else None)
    envelope.clear()
    envelope.update(listed_invocation)
    return rendered_content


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
        rendered = _project_event_result(event, "content", content_variant_key, name, offered, location, persisted=persisted)
        if rendered is not None:
            event["content"] = rendered
            changed = True
        for invocation in invocations:
            canonical = _project_event_result(
                invocation, "result_canonical", "result_variant", invocation["tool_name"], offered, location, persisted=persisted
            )
            if canonical is not None:
                invocation["result_canonical"] = canonical
                changed = True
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


def _recorded_variant(
    fields: _StoredEvent | _CurrentEvent | _TranscriptInvocation, key: str, tool_name: JsonValue, location: str
) -> ToolResultVariant:
    try:
        if key not in fields:
            raise AuditIntegrityError(f"Stored tool result is missing {key}")
        raw = fields.get(key)
        if type(raw) is not str:
            raise AuditIntegrityError("Tool evidence has an invalid stored result variant")
        return parse_recorded_variant(raw, tool_name)
    except AuditIntegrityError as exc:
        raise CorruptDiscoveryResultError(f"{location} result for tool {_record_tool_name(tool_name)}: {exc}") from exc


def _project_event_result(
    field: _CurrentEvent | _StoredEvent | _TranscriptInvocation,
    key: Literal["content", "result_canonical"],
    variant_key: str,
    tool_name: JsonValue,
    offered: frozenset[str],
    location: str,
    *,
    persisted: bool,
) -> str | None:
    content = field.get(key)
    if content is None:
        if variant_key in field:
            _recorded_variant(field, variant_key, tool_name, location)
        return None
    record = f"{location} result for tool {_record_tool_name(tool_name)}"
    if not persisted and variant_key not in field:
        raise CorruptDiscoveryResultError(f"{record}: Live tool result lacks its result variant")
    variant = _recorded_variant(field, variant_key, tool_name, location)
    if type(content) is not str:
        raise CorruptDiscoveryResultError(f"{record} lacks serialized content")
    if type(tool_name) is not str:
        raise CorruptDiscoveryResultError(f"{record} lacks its tool name")
    if not persisted and (tool_name not in COMPOSER_TOOL_NAMES or variant is ToolResultVariant.SUBSTITUTION):
        return None
    # Selected text has its own producer variant, independent of the public copy.
    return _project_offered_result(
        content, tool_name, variant, offered, record, stored=persisted, display=persisted and variant_key != "selected_variant"
    )
