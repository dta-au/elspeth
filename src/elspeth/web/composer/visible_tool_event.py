"""Ordinary visible tool evidence, distinct from private provider diagnostics.

The display projection stays unchanged. This owned companion retains received
and effective argument strings and the actual selected result for later Advisor
review. All authored strings are centrally secret-redacted before persistence.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Final, Literal, TypedDict, cast, final

from pydantic import JsonValue

from elspeth.contracts.composer_llm_audit import ComposerLLMCall, ComposerLLMCallStatus, LLMCallAuditEnvelope
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.json_parser import parse_json_strict
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.web.composer.bounded_json import bounded_json_loads
from elspeth.web.composer.inline_content import INLINE_CONTENT_MARKER
from elspeth.web.composer.recorded_call import recorded_call_text
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation, read_recorded_variant
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material
from elspeth.web.validation import _redact_sensitive_content

VISIBLE_TOOL_EVENT_KIND: Final = "composer_visible_tool_event"
VISIBLE_TOOL_EVENT_SCHEMA: Final = "composer.visible-tool-event.v1"
VISIBLE_RESPONSE_GAP_KIND: Final = "composer_visible_response_gap"
_RESPONSE_GAP_REASON: Final = (
    "This public call metadata record contains no response bytes. "
    "Ordinary visible tool/reply records remain separate; unrecorded response fields are unavailable."
)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _unique_json_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ValueError("Visible tool evidence contains duplicate JSON keys")
    return document


def _inline_custody_safe_text(value: str) -> tuple[str | None, str | None]:
    """Project private inline values before retaining ordinary pipeline evidence."""
    changed = False

    def project_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
        nonlocal changed
        document = _unique_json_object(pairs)
        if "inline_blob" not in document:
            return document
        # The decoder calls this hook for the inner objects first, so only this level is left.
        projected: dict[str, JsonValue] = {**document, "inline_blob": INLINE_CONTENT_MARKER}
        changed = changed or projected != document
        return projected

    try:
        # The hook removes private values before the decoded UTF-8 check. Even
        # an invalid surrogate inside an inline draft cannot escape in public
        # evidence, while ordinary sibling fields remain available.
        projected = bounded_json_loads(value, label="visible pipeline evidence", object_pairs_hook=project_object)
    except ValueError:
        return None, "inline_custody_projection_unavailable"
    if type(projected) is not dict:
        return None, "inline_custody_projection_unavailable"
    return (json.dumps(projected, ensure_ascii=False) if changed else value), None


def _retained_text(tool_name: str, name: str, value: str | None, gaps: list[str]) -> str | None:
    """Return one text as it may be stored, or add to ``gaps`` why it is left out."""
    if value is None:
        gaps.append(name + "_unavailable")
        return None
    if type(value) is not str:
        raise AuditIntegrityError("Visible tool evidence requires exact serialized strings")
    holds_pipeline = tool_name in {"set_pipeline", "emit_pipeline_proposal"}
    if holds_pipeline and name == "selected_result":
        value, gap = _inline_custody_safe_text(value)
        if gap is not None:
            gaps.append(name + "_" + gap)
            return None
        assert value is not None
    if name != "selected_result":
        recorded = recorded_call_text(tool_name, value)
        if recorded.text is None:
            gaps.append(name + "_" + cast(str, recorded.gap))
            return None
        value = recorded.text
        if holds_pipeline:
            value, gap = _inline_custody_safe_text(value)
            if gap is not None:
                gaps.append(name + "_" + gap)
                return None
            assert value is not None
    redacted = _redact_sensitive_content(value)
    if holds_pipeline:
        projected_redacted, gap = _inline_custody_safe_text(redacted)
        if gap is not None:
            gaps.append(name + "_credential_redaction_invalid_json")
            return None
        assert projected_redacted is not None
        redacted = projected_redacted
    try:
        require_no_credential_material(
            redacted,
            (),
            surface="composer_visible_tool_persistence",
            max_string_bytes=max(DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_string_bytes, len(redacted.encode("utf-8"))),
        )
    except CredentialMaterialRefused:
        gaps.append(name + "_credential_disclosure_refused")
        return None
    return redacted


type ReceivedArgumentsGap = Literal[
    "received_arguments_credential_disclosure_refused",
    "received_arguments_credential_redaction_invalid_json",
    "received_arguments_duplicate_keys",
    "received_arguments_inline_custody_projection_unavailable",
    "received_arguments_malformed_json",
]


def retained_received_arguments(tool_name: str, value: str) -> tuple[str | None, ReceivedArgumentsGap | None]:
    """Return one model-received call projection and its value-free gap, if any."""
    gaps: list[str] = []
    retained = _retained_text(tool_name, "received_arguments", value, gaps)
    return retained, cast(ReceivedArgumentsGap, gaps[0]) if gaps else None


class VisibleToolEventContent(TypedDict):
    """The stored payload of a visible tool event; the event binds its exact text."""

    received_arguments: str | None
    effective_arguments: str | None
    selected_result: str | None
    result_variant: str
    display_result_variant: str
    availability_gaps: list[str]


class _VisibleToolEventFields(TypedDict):
    """Fields shared by the storage envelope and detached listing."""

    _kind: Literal["composer_visible_tool_event"]
    schema: Literal["composer.visible-tool-event.v1"]
    session_id: str
    operation_id: str
    operation_epoch: int
    producer_declared_request_id: str | None
    tool_call_id: str
    tool_name: str
    payload_json: str
    parent_assistant_id: str | None


class VisibleToolEventEnvelope(_VisibleToolEventFields):
    """The stored ``tool_calls`` envelope of a visible tool event."""

    display_arguments_hash: str
    display_result_hash: str
    payload_hash: str


class ListedVisibleToolEvent(_VisibleToolEventFields):
    """References to stored hashes remain distinct from the rendered payload."""

    stored_payload_hash: str
    stored_display_arguments_hash: str
    stored_display_result_hash: str


class VisibleResponseGapEnvelope(TypedDict):
    """The stored ``tool_calls`` envelope that says a call record holds no response bytes."""

    _kind: Literal["composer_visible_response_gap"]
    schema: Literal["composer.visible-response-gap.v1"]
    session_id: str
    operation_id: str
    operation_epoch: int
    provider_call_id: str | None
    status: str
    public_call_hash: str
    reason: str


@final
@dataclass(frozen=True, slots=True)
class VisibleToolEvent:
    session_id: str
    operation_id: str
    operation_epoch: int
    # Producer-declared correlation only. Historical ingress authentication is
    # separate; this value grants no access, authority or deduplication.
    producer_declared_request_id: str | None
    tool_call_id: str
    tool_name: str
    display_arguments_hash: str
    display_result_hash: str
    payload_json: str = field(repr=False)
    payload_hash: str
    parent_assistant_id: str | None = None

    @classmethod
    def capture(
        cls,
        *,
        context: SessionOperationContext,
        request_id: str | None,
        tool_call_id: str,
        tool_name: str,
        received_arguments: str | None,
        effective_arguments: str | None,
        selected_result: str | None,
        result_variant: ToolResultVariant,
        display_arguments: str,
        display_result: str,
        display_result_variant: ToolResultVariant | None = None,
    ) -> VisibleToolEvent:
        if type(context) is not SessionOperationContext or context.operation_kind is not SessionOperationKind.COMPOSE:
            raise AuditIntegrityError("Visible tool evidence requires exact COMPOSE custody")
        gaps: list[str] = []
        received = _retained_text(tool_name, "received_arguments", received_arguments, gaps)
        effective = _retained_text(tool_name, "effective_arguments", effective_arguments, gaps)
        selected = _retained_text(tool_name, "selected_result", selected_result, gaps)
        display_variant = result_variant if display_result_variant is None else display_result_variant
        ToolResultOrigin(tool_name, result_variant)
        ToolResultOrigin(tool_name, display_variant)
        content: VisibleToolEventContent = {
            "received_arguments": received,
            "effective_arguments": effective,
            "selected_result": selected,
            "result_variant": result_variant.value,
            "display_result_variant": display_variant.value,
            "availability_gaps": gaps,
        }
        payload = json.dumps(content, ensure_ascii=False)
        return cls(
            context.fence.session_id,
            context.fence.operation_id,
            context.fence.operation_epoch,
            request_id,
            tool_call_id,
            tool_name,
            _hash(display_arguments),
            _hash(display_result),
            payload,
            _hash(payload),
        )

    def validate(
        self,
        *,
        context: SessionOperationContext,
        session_id: str,
        tool_call_id: str,
        tool_name: str,
        display_arguments: str,
        display_result: str,
    ) -> None:
        if (
            type(self) is not VisibleToolEvent
            or type(context) is not SessionOperationContext
            or context.operation_kind is not SessionOperationKind.COMPOSE
            or context.fence.session_id != session_id
            or self.operation_id != context.fence.operation_id
            or self.operation_epoch != context.fence.operation_epoch
        ):
            raise AuditIntegrityError("Visible tool event differs from its actual fenced display row")
        self.validate_recorded_link(
            session_id=session_id,
            operation_id=context.fence.operation_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            display_arguments=display_arguments,
            display_result=display_result,
        )

    def validate_recorded_link(
        self,
        *,
        session_id: str,
        operation_id: str | None,
        tool_call_id: str,
        tool_name: str,
        display_arguments: str,
        display_result: str,
        parent_assistant_id: str | None = None,
    ) -> None:
        """Verify historical row linkage without minting a live operation fence."""
        if (
            self.session_id != session_id
            or (operation_id is not None and self.operation_id != operation_id)
            or self.parent_assistant_id != parent_assistant_id
            or self.tool_call_id != tool_call_id
            or self.tool_name != tool_name
            or self.display_arguments_hash != _hash(display_arguments)
            or self.display_result_hash != _hash(display_result)
            or self.payload_hash != _hash(self.payload_json)
        ):
            raise AuditIntegrityError("Visible tool event differs from its recorded display row")

    def with_parent(self, assistant_id: str) -> VisibleToolEvent:
        if self.parent_assistant_id is not None or type(assistant_id) is not str or not assistant_id:
            raise AuditIntegrityError("Visible tool event parent can be assigned only by its new P4 row")
        return replace(self, parent_assistant_id=assistant_id)

    def to_envelope(self) -> VisibleToolEventEnvelope:
        return {
            "_kind": VISIBLE_TOOL_EVENT_KIND,
            "schema": VISIBLE_TOOL_EVENT_SCHEMA,
            "session_id": self.session_id,
            "operation_id": self.operation_id,
            "operation_epoch": self.operation_epoch,
            "producer_declared_request_id": self.producer_declared_request_id,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "display_arguments_hash": self.display_arguments_hash,
            "display_result_hash": self.display_result_hash,
            "payload_json": self.payload_json,
            "payload_hash": self.payload_hash,
            "parent_assistant_id": self.parent_assistant_id,
        }

    @classmethod
    def from_envelope(cls, envelope: Mapping[str, Any]) -> VisibleToolEvent:
        expected = {"_kind", "schema", *cls.__dataclass_fields__}
        if (
            set(envelope) != expected
            or envelope.get("_kind") != VISIBLE_TOOL_EVENT_KIND
            or envelope.get("schema") != VISIBLE_TOOL_EVENT_SCHEMA
        ):
            raise AuditIntegrityError("Visible tool event has an unknown stored shape")
        values = {name: envelope[name] for name in cls.__dataclass_fields__}
        if (
            any(
                type(value) is not str
                for name, value in values.items()
                if name not in {"producer_declared_request_id", "parent_assistant_id", "operation_epoch"}
            )
            or any(
                values[name] is not None and type(values[name]) is not str
                for name in ("producer_declared_request_id", "parent_assistant_id")
            )
            or type(values["operation_epoch"]) is not int
            or values["operation_epoch"] < 1
        ):
            raise AuditIntegrityError("Visible tool event has invalid stored field types")
        result = cls(**values)
        try:
            payload_hash = _hash(result.payload_json)
        except UnicodeEncodeError as exc:
            raise AuditIntegrityError("Visible tool event stored payload is not valid UTF-8") from exc
        if result.payload_hash != payload_hash:
            raise AuditIntegrityError("Visible tool event lost its exact body binding")
        payload, parse_error = parse_json_strict(result.payload_json)
        if parse_error is not None:
            raise AuditIntegrityError("Visible tool event stored payload is not strict JSON")
        if type(payload) is not dict:
            raise AuditIntegrityError("Visible tool event has invalid stored content fields")
        if "display_result_variant" not in payload:
            raise AuditIntegrityError("Visible tool event is missing display_result_variant")
        fields = {
            "received_arguments",
            "effective_arguments",
            "selected_result",
            "availability_gaps",
            "result_variant",
            "display_result_variant",
        }
        if (
            set(payload) != fields
            or any(
                payload[key] is not None and type(payload[key]) is not str
                for key in ("received_arguments", "effective_arguments", "selected_result")
            )
            or type(payload["availability_gaps"]) is not list
            or any(type(item) is not str for item in payload["availability_gaps"])
        ):
            raise AuditIntegrityError("Visible tool event has invalid stored content fields")
        for key in ("result_variant", "display_result_variant"):
            read_recorded_variant(payload, key, result.tool_name)
        try:
            for name in ("received_arguments", "effective_arguments", "selected_result"):
                if payload[name] is not None:
                    payload[name].encode("utf-8")
            for gap in payload["availability_gaps"]:
                gap.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise AuditIntegrityError("Visible tool event stored payload contains text that is not valid UTF-8") from exc
        if result.tool_name in {"set_pipeline", "emit_pipeline_proposal"}:
            for name in ("received_arguments", "effective_arguments", "selected_result"):
                original = payload[name]
                if original is not None:
                    projected, gap = _inline_custody_safe_text(original)
                    if gap is not None or projected != original:
                        raise AuditIntegrityError(
                            "Historical visible tool evidence contains unsafe or unparseable inline custody data; "
                            "public replay is refused while the original audit record is retained"
                        )
        return result


def visible_response_gap(
    call: ComposerLLMCall,
    context: SessionOperationContext,
    public_call: LLMCallAuditEnvelope,
) -> VisibleResponseGapEnvelope:
    """Persist record-scoped missing bytes without claiming operation coverage."""
    if (
        type(call) is not ComposerLLMCall
        or type(context) is not SessionOperationContext
        or context.operation_kind is not SessionOperationKind.COMPOSE
    ):
        raise AuditIntegrityError("Visible response coverage requires actual COMPOSE call custody")
    return {
        "_kind": VISIBLE_RESPONSE_GAP_KIND,
        "schema": "composer.visible-response-gap.v1",
        "session_id": context.fence.session_id,
        "operation_id": context.fence.operation_id,
        "operation_epoch": context.fence.operation_epoch,
        "provider_call_id": call.call_id,
        "status": call.status.value,
        "public_call_hash": _hash(json.dumps(deep_thaw(public_call), ensure_ascii=False, sort_keys=True)),
        "reason": _RESPONSE_GAP_REASON,
    }


@dataclass(frozen=True, slots=True)
class RecordedResponseGap:
    session_id: str
    operation_id: str
    operation_epoch: int
    provider_call_id: str | None
    status: ComposerLLMCallStatus
    reason: str


def recorded_call_status(value: object) -> ComposerLLMCallStatus:
    """Read the exact string the public model call writer emits."""
    if type(value) is not str or value not in ComposerLLMCallStatus:
        raise AuditIntegrityError("Stored public call status is invalid")
    return ComposerLLMCallStatus(value)


def validate_visible_response_gap(gap: object, public_call: object) -> RecordedResponseGap:
    """Admit the stored row and its public binding together, including frozen chat records."""
    if (
        (type(gap) is not dict and type(gap) is not MappingProxyType)
        or (type(public_call) is not dict and type(public_call) is not MappingProxyType)
        or gap.keys() != VisibleResponseGapEnvelope.__annotations__.keys()
        or public_call.keys() != LLMCallAuditEnvelope.__annotations__.keys()
        or public_call["_kind"] != "llm_call_audit"
    ):
        raise AuditIntegrityError("Stored visible-response gap lost its exact public call binding")
    call = public_call["call"]
    if (type(call) is not dict and type(call) is not MappingProxyType) or "call_id" not in call or "status" not in call:
        raise AuditIntegrityError("Stored visible-response gap lost its exact public call binding")
    status = recorded_call_status(call["status"])
    call_id = call["call_id"]
    if (
        gap["_kind"] != VISIBLE_RESPONSE_GAP_KIND
        or gap["schema"] != "composer.visible-response-gap.v1"
        or (call_id is not None and (type(call_id) is not str or not call_id.strip()))
        or gap["provider_call_id"] != call_id
        or type(gap["status"]) is not str
        or gap["status"] != status.value
        or gap["reason"] != _RESPONSE_GAP_REASON
        or type(gap["session_id"]) is not str
        or type(gap["operation_id"]) is not str
        or type(gap["operation_epoch"]) is not int
        or gap["operation_epoch"] < 1
    ):
        raise AuditIntegrityError("Stored visible-response gap lost its exact public call binding")
    try:
        public_hash = _hash(json.dumps(deep_thaw(public_call), ensure_ascii=False, sort_keys=True))
    except (ValueError, TypeError, RecursionError) as exc:
        raise AuditIntegrityError("Stored public call cannot be serialized") from exc
    if gap["public_call_hash"] != public_hash:
        raise AuditIntegrityError("Stored visible-response gap lost its exact public call binding")
    return RecordedResponseGap(gap["session_id"], gap["operation_id"], gap["operation_epoch"], call_id, status, _RESPONSE_GAP_REASON)


def validate_visible_audit_row(
    *,
    envelopes: tuple[Mapping[str, Any], ...],
    content: str,
    role: str,
    writer_principal: str,
    session_id: str,
    context: SessionOperationContext,
) -> None:
    """Admit the two ordinary companions only at an actual COMPOSE write.

    Other audit writers also accept PROPOSAL authority. Neither a copied kind
    string nor an envelope's own operation id can widen that authority.
    """
    companions = [item for item in envelopes if item.get("_kind") in {VISIBLE_TOOL_EVENT_KIND, VISIBLE_RESPONSE_GAP_KIND}]
    if not companions:
        return
    if (
        len(companions) != 1
        or len(envelopes) != 2
        or role != "audit"
        or writer_principal != "compose_loop"
        or type(context) is not SessionOperationContext
        or context.operation_kind is not SessionOperationKind.COMPOSE
        or context.fence.session_id != session_id
    ):
        raise AuditIntegrityError("Ordinary visible audit evidence lacks actual COMPOSE producer custody")
    companion = companions[0]
    public = next(item for item in envelopes if item is not companion)
    if companion["_kind"] == VISIBLE_RESPONSE_GAP_KIND:
        gap = validate_visible_response_gap(companion, public)
        if (
            gap.session_id != session_id
            or gap.operation_id != context.fence.operation_id
            or gap.operation_epoch != context.fence.operation_epoch
        ):
            raise AuditIntegrityError("Visible response coverage belongs to another operation")
    else:
        invocation = StoredToolInvocation.from_envelope(public)
        visible = VisibleToolEvent.from_envelope(companion)
        visible.validate(
            context=context,
            session_id=session_id,
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            display_arguments=invocation.arguments_canonical,
            display_result=content,
        )
