"""Owned visible conversation evidence for every Advisor entry path.

This is a review projection, not a second provider protocol. Native thinking,
private diagnostics and static authoring prompts never enter this module.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, TypedDict, cast, final, get_args
from uuid import UUID

from pydantic import JsonValue

from elspeth.contracts.composer_llm_audit import ComposerLLMCall, ComposerLLMCallStatus
from elspeth.contracts.composer_messages import OMITTED, AssistantMessage, ComposerMessage, SystemMessage, ToolResultMessage, UserMessage
from elspeth.contracts.composer_provider_request import ProviderAssistantMessage
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import is_lower_sha256_hex, stable_hash
from elspeth.contracts.literal_values import literal_values
from elspeth.contracts.prompt_guard import PromptGuardContentPart
from elspeth.web.blobs.sniff import DecodedTextEncoding, UnsupportedMarkedTextEncodingError, decode_marked_text
from elspeth.web.composer.context_budget import CONTEXT_BUDGET_FALLBACK_BYTES_PER_TOKEN, escaped_bytes
from elspeth.web.composer.context_budget_history import is_public_call
from elspeth.web.composer.control_messages import replay_composer_control_message
from elspeth.web.composer.prompt_guard_rendering import JsonPath, json_content_parts
from elspeth.web.composer.recorded_call import recorded_call_text
from elspeth.web.composer.stored_result import require_invocation_display
from elspeth.web.composer.stored_tool_invocation import (
    StoredToolInvocation,
    is_stored_tool_invocation_envelope,
    parse_recorded_variant,
)
from elspeth.web.composer.visible_tool_event import (
    VISIBLE_RESPONSE_GAP_KIND,
    VISIBLE_TOOL_EVENT_KIND,
    ReceivedArgumentsGap,
    VisibleToolEvent,
    recorded_call_status,
    retained_received_arguments,
    validate_visible_response_gap,
)
from elspeth.web.composer.withheld_replies import COMPOSER_WITHHELD_REPLY_KIND, COMPOSER_WITHHELD_REPLY_SCHEMA, WithheldReplyOrigin
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material
from elspeth.web.sessions.protocol import ChatMessageRecord, ChatMessageRole
from elspeth.web.validation import _redact_sensitive_content

if TYPE_CHECKING:
    from elspeth.web.composer.tools.blobs import BlobToolRecord

type TranscriptBlobReader = Callable[[str], tuple[BlobToolRecord, bytes] | None]


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return None
    return value if type(value) is dict else None


# Within JSON text a backslash stands only inside a string, so its escapes can be read in order.
_JSON_ESCAPE: Final = re.compile(r'(?:\\u[0-9a-fA-F]{4})+|\\["\\/bfnrt]')
_UNICODE_ESCAPE: Final = re.compile(r"(?:\\u[0-9a-fA-F]{4})+")
_LETTER_ESCAPES: Final = MappingProxyType(
    {'\\"': '"', "\\\\": "\\", "\\/": "/", "\\b": "\b", "\\f": "\f", "\\n": "\n", "\\r": "\r", "\\t": "\t"}
)


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _decoded_escape(escape: re.Match[str]) -> str:
    spelled = escape[0]
    if spelled in _LETTER_ESCAPES:
        return _LETTER_ESCAPES[spelled]
    # Half of a surrogate pair is no character and has no UTF-8 form: it keeps its escape.
    decoded: str = json.loads(f'"{spelled}"')
    return decoded.encode("utf-8", "backslashreplace").decode("utf-8")


def _sent_text_parts(sent: str) -> tuple[PromptGuardContentPart, ...]:
    """Cover the sent text and build, from that text alone, the copy the guard reads.

    JSON text is read with its escapes decoded, including Unicode-escaped
    authored instructions. In any other text, such as prose or JSON that is cut
    off, only Unicode escapes are decoded: there a backslash before a letter can
    be part of a word. Everything else is read as it is sent, and the sent text
    itself never changes. Decoding only shortens, so the copy is never longer.
    """
    copy = sent
    if "\\" in sent:
        copy = (_JSON_ESCAPE if _is_json(sent) else _UNICODE_ESCAPE).sub(_decoded_escape, sent)
    return tuple(PromptGuardContentPart(sent[i : i + 8_000], inspection_text=copy[i : i + 8_000]) for i in range(0, len(sent), 8_000))


def _redact_text(text: str) -> str:
    """Scan the complete authored scalar with the central contextual redactor.

    Token-by-token scans lose assignment context and miss secrets. Authored
    JSON keys grant no identity exemption; owned links live in typed event
    metadata outside this scalar.
    """
    return _redact_sensitive_content(text)


type _ArgumentProvenance = Literal[
    "provider_received",
    "persisted_effective_original_unavailable",
    "provider_received_then_backend_finalized",
    "ordinary_received_and_effective_event",
]


@final
class _VisibleCall(TypedDict):
    tool_call_id: str
    tool_name: str
    received_arguments: str | None
    argument_provenance: _ArgumentProvenance
    effective_arguments_ref: NotRequired[Literal["received_arguments"]]
    effective_arguments: NotRequired[str]
    received_arguments_gap: NotRequired[ReceivedArgumentsGap]


class _ConfirmedDelivery(TypedDict):
    status: Literal["confirmed_in_successful_prepared_request"]
    provider_call_id: str


type _CurrentRole = Literal["assistant", "user", "system", "tool"]
_CURRENT_ROLES: Final = literal_values(_CurrentRole)


@final
class _CurrentEvent(TypedDict):
    event_id: str
    source: Literal["current_request"]
    role: _CurrentRole
    authorship: Literal["composer", "tool", "backend_control"]
    content: str | None
    tool_calls: NotRequired[list[_VisibleCall]]
    tool_call_id: NotRequired[str]
    tool_name: NotRequired[str]
    result_variant: NotRequired[str]
    primary_delivery: NotRequired[Literal["not_yet_confirmed_by_a_successful_prepared_request"] | _ConfirmedDelivery]
    provider_call_id: NotRequired[str]
    admission: NotRequired[Literal["admitted", "received_unadmitted"]]
    unavailable_visible_fields: NotRequired[list[str]]


# Where the current request's full text lives; the event carrying one of these
# as its ``content_ref`` stands for the current request.
AdvisorRequestReference = Literal["complete_original_user_request_section", "initial_planner_request.intent"]
_REQUEST_REFERENCES: Final[frozenset[str]] = frozenset(get_args(AdvisorRequestReference))


@final
class _TranscriptInvocation(TypedDict):
    """A stored public invocation as its event shows it.

    The last three keys arrive with the ordinary visible event of the same
    call. Redaction writes ``None`` for a result or error text that is absent.
    """

    tool_call_id: str
    tool_name: str
    status: str
    arguments_canonical: str
    arguments_hash: str
    result_canonical: NotRequired[str | None]
    result_hash: NotRequired[str | None]
    result_variant: NotRequired[str]
    error_class: NotRequired[str]
    error_message: NotRequired[str | None]
    received_arguments: NotRequired[str | None]
    effective_arguments: NotRequired[str]
    argument_provenance: NotRequired[_ArgumentProvenance]


class _ResponseCoverageGap(TypedDict):
    provider_call_id: str | None
    physical_call_identity: Literal["recorded", "unavailable"]
    status: str
    reason: str
    operation_provenance: Literal[
        "historical_operation_binding_unavailable", "write_time_COMPOSE_attested", "copied_source_session_not_child_authority"
    ]


class _RecoveredRead(TypedDict):
    blob_id: str
    content_hash: str
    size_bytes: int
    total_chars: int
    start_char: int
    end_char: int
    content: str
    created_by: str
    creation_modality: str
    origin_provenance: Literal["recorded_origin_verified", "current_blob_origin_historical_origin_unavailable"]
    primary_delivery: Literal["historical_provider_delivery_not_reconstructed"]
    encoding: NotRequired[DecodedTextEncoding]


class _ShortenedRequest(TypedDict):
    kept_head_chars: int
    kept_tail_chars: int
    original_chars: int


@final
class _StoredEvent(TypedDict):
    """One event read from an authenticated stored row, as the Advisor sees it."""

    event_id: str
    source: Literal["persisted_session"]
    sequence_no: int | None
    role: ChatMessageRole
    writer_principal: str
    operation_id: str | None
    created_at: str
    authorship: Literal["human", "composer", "tool", "backend_control", "backend_public_call_metadata"]
    content_ref: NotRequired[AdvisorRequestReference | Literal["legacy_invocations[0].result_canonical"]]
    content: NotRequired[str]
    shortened: NotRequired[_ShortenedRequest]
    visible_response_coverage_gap: NotRequired[_ResponseCoverageGap]
    provider_visible_prose_char_range: NotRequired[list[int]]
    provider_visible_prose_before_backend_augmentation: NotRequired[str]
    tool_calls: NotRequired[list[_VisibleCall]]
    publication_status: NotRequired[Literal["withheld_visible_provider_reply"]]
    withheld_origin: NotRequired[str]
    tool_call_id: NotRequired[str | None]
    parent_assistant_id: NotRequired[str | None]
    history_availability: NotRequired[
        Literal["stored_projection_original_result_bytes_unavailable", "ordinary_visible_event_secret_redacted"]
    ]
    primary_delivery: NotRequired[Literal["historical_provider_delivery_not_reconstructed"]]
    tool_name: NotRequired[str]
    legacy_invocations: NotRequired[list[_TranscriptInvocation]]
    invocation_provenance: NotRequired[Literal["public_canonical_audit_without_parent_protocol"]]
    display_variant: NotRequired[str]
    creator_operation_id: NotRequired[str]
    # The recorded gaps of a visible event, or why it cannot be used.
    visible_event_availability: NotRequired[
        list[str] | Literal["unavailable_writer_custody", "unavailable_original_session_or_operation_binding"]
    ]
    selected_variant: NotRequired[str]
    selected_result_retained: NotRequired[bool]
    read_body_availability: NotRequired[str]
    recovered_read: NotRequired[_RecoveredRead]


# ``source`` tells the two apart.
type _TranscriptEvent = _StoredEvent | _CurrentEvent


type _EstimateSource = Literal["advisor_call", "composer_ratio", "fallback"]


class _RequestSize(TypedDict):
    estimated_prompt_tokens: int
    estimate_source: _EstimateSource
    declared_limit_tokens: int
    over_estimate: bool


class AdvisorHistoryAgeCounts(TypedDict):
    earlier_turns: int
    shown_whole_request_and_reply: int
    shown_request_only: int
    request_only_shortened: int
    not_shown: int
    request_size: NotRequired[_RequestSize]


class _TranscriptDocument(TypedDict):
    """What ``AdvisorVisibleTranscript.provider_json`` holds."""

    events: list[_TranscriptEvent]
    availability_gaps: list[str]
    current_request_ref: AdvisorRequestReference
    scope: str
    earlier_turns_shown_by_age: NotRequired[AdvisorHistoryAgeCounts]
    request_size: NotRequired[_RequestSize]


def _visible_call(call_id: str, name: str, arguments: str, *, received: bool) -> _VisibleCall:
    """Preserve the same visible field order for raw receipts and admitted replay."""
    projected: _VisibleCall = {
        "tool_call_id": call_id,
        "tool_name": name,
        "received_arguments": arguments if received else None,
        "argument_provenance": "provider_received" if received else "persisted_effective_original_unavailable",
    }
    if received:
        projected["effective_arguments_ref"] = "received_arguments"
    else:
        projected["effective_arguments"] = arguments
    return projected


def _visible_calls(calls: object, *, received: bool) -> list[_VisibleCall]:
    if calls is None:
        return []
    if not isinstance(calls, list | tuple):
        raise AuditIntegrityError("Visible assistant tool calls are not an owned sequence")
    selected: list[_VisibleCall] = []
    identities: set[str] = set()
    for call in calls:
        if not isinstance(call, Mapping) or "_kind" in call:
            raise AuditIntegrityError("Visible assistant request has an invalid call envelope")
        function = call.get("function")
        if (
            type(call.get("id")) is not str
            or call.get("type") != "function"
            or not isinstance(function, Mapping)
            or type(function.get("name")) is not str
            or type(function.get("arguments")) is not str
        ):
            raise AuditIntegrityError("Visible assistant request has invalid function fields")
        if call["id"] in identities:
            raise AuditIntegrityError("Visible assistant request repeats a tool identity")
        identities.add(call["id"])
        selected.append(_visible_call(call["id"], function["name"], function["arguments"], received=received))
    return selected


def _event(event_id: str, role: _CurrentRole, content: object) -> _CurrentEvent:
    if role not in _CURRENT_ROLES or (content is not None and type(content) is not str):
        raise AuditIntegrityError("Visible current message has unsupported role or content")
    event: _CurrentEvent = {
        "event_id": event_id,
        "source": "current_request",
        "role": role,
        "authorship": "composer" if role == "assistant" else "tool" if role == "tool" else "backend_control",
        "content": content,
    }
    return event


def _current_event(message: ComposerMessage, event_id: str) -> _CurrentEvent:
    event = _event(event_id, message.role, None if message.content is OMITTED else message.content)
    if isinstance(message, AssistantMessage):
        event["tool_calls"] = [_visible_call(call.id, call.name, call.arguments, received=True) for call in message.tool_calls or ()]
    if isinstance(message, ToolResultMessage):
        event["tool_call_id"] = message.tool_call_id
        event["tool_name"] = message.origin.tool_name
        event["result_variant"] = message.origin.variant.value
        event["primary_delivery"] = "not_yet_confirmed_by_a_successful_prepared_request"
    return event


def _transcript_invocation(invocation: StoredToolInvocation) -> _TranscriptInvocation:
    projected: _TranscriptInvocation = {
        "tool_call_id": invocation.tool_call_id,
        "tool_name": invocation.tool_name,
        "status": invocation.status.value,
        "arguments_canonical": invocation.arguments_canonical,
        "arguments_hash": invocation.arguments_hash,
    }
    if invocation.result_canonical is not None:
        projected["result_canonical"] = invocation.result_canonical
        projected["result_hash"] = invocation.result_hash
    if invocation.result_variant is not None:
        projected["result_variant"] = invocation.result_variant.value
    if invocation.error_class is not None:
        projected["error_class"] = invocation.error_class
    if invocation.error_message is not None:
        projected["error_message"] = invocation.error_message
    return projected


@final
@dataclass(frozen=True, slots=True)
class AdvisorAnchorCall:
    """What a size estimate needs from one earlier model call: identity, outcome, usage and request size.

    ``request_bytes`` is the call record's ``request_byte_split.total_bytes``:
    each sent message's content bytes plus the tool list's, without wire
    framing. An estimate measures the request it prices the same way.
    """

    model_requested: str
    succeeded: bool
    prompt_tokens: int | None
    request_bytes: int | None
    carries_tools: bool
    budgeted: bool

    @property
    def usable(self) -> bool:
        return self.succeeded and self.prompt_tokens is not None and self.prompt_tokens > 0 and bool(self.request_bytes)

    @classmethod
    def from_call(cls, call: ComposerLLMCall) -> AdvisorAnchorCall:
        """A live call of this turn, as the exchange recorder holds it."""
        return cls(
            model_requested=call.model_requested,
            succeeded=call.status is ComposerLLMCallStatus.SUCCESS,
            prompt_tokens=call.prompt_tokens,
            request_bytes=call.request_byte_split.total_bytes if call.request_byte_split is not None else None,
            carries_tools=call.tools_spec_hash is not None,
            budgeted=call.context_budget is not None,
        )

    @classmethod
    def from_public_fields(
        cls,
        *,
        model_requested: object,
        status: ComposerLLMCallStatus,
        prompt_tokens: object,
        request_bytes: object,
        carries_tools: bool,
        budgeted: bool,
    ) -> AdvisorAnchorCall:
        """A stored public call projection's fields (Tier 1): a malformed one is corruption and raises."""
        if (
            type(model_requested) is not str
            or (prompt_tokens is not None and type(prompt_tokens) is not int)
            or (request_bytes is not None and type(request_bytes) is not int)
        ):
            raise AuditIntegrityError("Stored composer call lacks a well-formed model, status, prompt token count or request size")
        return cls(
            model_requested=model_requested,
            succeeded=status is ComposerLLMCallStatus.SUCCESS,
            prompt_tokens=prompt_tokens,
            request_bytes=request_bytes,
            carries_tools=carries_tools,
            budgeted=budgeted,
        )


@final
@dataclass(frozen=True, slots=True)
class AdvisorTranscriptHistory:
    """A session/actor/request-bound snapshot of authenticated stored rows."""

    session_id: str
    actor_user_id: str
    request_id: str
    request_hash: str
    events_json: str = field(repr=False)
    # Earlier provider calls of this session, oldest first, from the public
    # call audit rows already loaded; they price the Advisor request, never
    # enter it.
    anchor_calls: tuple[AdvisorAnchorCall, ...] = field(default=(), repr=False)

    @classmethod
    def from_records(
        cls,
        *,
        session_id: str,
        actor_user_id: str,
        current_request_id: str,
        request: str,
        records: Sequence[ChatMessageRecord],
    ) -> AdvisorTranscriptHistory:
        """Read the stored history, refusing any row that cannot be accounted for.

        A refusal raised while a stored row is being read names that row: the
        same refusal recurs on every later turn until the row is repaired.
        """
        row_being_read: list[ChatMessageRecord] = []
        try:
            return cls._from_records(
                session_id=session_id,
                actor_user_id=actor_user_id,
                current_request_id=current_request_id,
                request=request,
                records=records,
                row_being_read=row_being_read,
            )
        except AuditIntegrityError as exc:
            if not row_being_read:
                raise
            row = row_being_read[0]
            raise AuditIntegrityError(f"{exc} (stored row id={row.id}, sequence_no={row.sequence_no}, role={row.role})") from exc

    @classmethod
    def _from_records(
        cls,
        *,
        session_id: str,
        actor_user_id: str,
        current_request_id: str,
        request: str,
        records: Sequence[ChatMessageRecord],
        row_being_read: list[ChatMessageRecord],
    ) -> AdvisorTranscriptHistory:
        events: list[_StoredEvent] = []
        # Only earlier assistant calls can be parents. Keep references to the
        # actual events so a tool's evidence still updates the transcript.
        assistants: dict[UUID, tuple[_StoredEvent, dict[str, _VisibleCall]]] = {}
        row_ids: set[str] = set()
        prior_sequence: int | None = None
        found_current = False
        # By physical call: the row whose only public call it is, and that row's event.
        public_call_ids: set[str] = set()
        anchor_calls: list[AdvisorAnchorCall] = []
        for row in records:
            if type(row) is ChatMessageRecord:
                row_being_read[:] = [row]
            if type(row) is not ChatMessageRecord or str(row.session_id) != session_id or str(row.id) in row_ids:
                raise AuditIntegrityError("Advisor history contains a foreign or duplicate session row")
            row_ids.add(str(row.id))
            if row.sequence_no is not None:
                if prior_sequence is not None and row.sequence_no <= prior_sequence:
                    raise AuditIntegrityError("Advisor history is not in persisted chronological order")
                prior_sequence = row.sequence_no
            current = str(row.id) == current_request_id
            if current:
                if row.role != "user" or row.writer_principal not in {"route_user_message", "session_fork"} or row.content != request:
                    raise AuditIntegrityError("Advisor current request lacks authenticated human provenance")
                found_current = True
            if any(type(envelope) not in (dict, MappingProxyType) for envelope in row.tool_calls or ()):
                # Every reader below inspects an entry's keys; one that is not
                # an object cannot be inspected, so it is refused here.
                raise AuditIntegrityError("Stored tool_calls entry is not an object")
            control = replay_composer_control_message(
                stored_role=row.role,
                writer_principal=row.writer_principal,
                content=row.content,
                tool_calls=row.tool_calls,
            )
            withheld = None
            response_gaps = [envelope for envelope in row.tool_calls or () if envelope.get("_kind") == VISIBLE_RESPONSE_GAP_KIND]
            public_calls = [envelope for envelope in row.tool_calls or () if envelope.get("_kind") == "llm_call_audit"]
            gap = None
            if response_gaps:
                # The checkpoint writer retains both on one row and drops the
                # entire duplicate pair during settlement.
                if (
                    row.role != "audit"
                    or row.writer_principal != "compose_loop"
                    or len(response_gaps) != 1
                    or len(public_calls) != 1
                    or len(row.tool_calls or ()) != 2
                ):
                    raise AuditIntegrityError("Visible response coverage lacks its exact public Composer audit")
                gap = validate_visible_response_gap(response_gaps[0], public_calls[0])
            visible_envelopes = [envelope for envelope in row.tool_calls or () if envelope.get("_kind") == VISIBLE_TOOL_EVENT_KIND]
            invocation_envelopes = [envelope for envelope in row.tool_calls or () if is_stored_tool_invocation_envelope(envelope)]
            stored_invocations = [StoredToolInvocation.from_envelope(envelope) for envelope in invocation_envelopes]
            public_invocations = bool(invocation_envelopes) and len(invocation_envelopes) + len(visible_envelopes) == len(
                row.tool_calls or ()
            )
            if row.role == "audit" and row.tool_calls is not None and len(row.tool_calls) == 1:
                envelope = row.tool_calls[0]
                if envelope.get("_kind") == COMPOSER_WITHHELD_REPLY_KIND:
                    origin = envelope.get("origin")
                    if (
                        row.writer_principal != "compose_loop"
                        or envelope.get("schema") != COMPOSER_WITHHELD_REPLY_SCHEMA
                        or not isinstance(origin, str)
                        or origin not in get_args(WithheldReplyOrigin)
                        or envelope.get("content_hash") != hashlib.sha256(row.content.encode()).hexdigest()
                    ):
                        raise AuditIntegrityError("Withheld visible reply lacks its stored content binding")
                    withheld = origin
            public_call_evidence = bool(public_calls) and row.role == "audit" and row.writer_principal == "compose_loop"
            if row.role == "audit" and control is None and withheld is None and not public_invocations and not public_call_evidence:
                # Private provider snapshots, native metadata and public call
                # diagnostics are not visible conversation events.
                continue
            event: _StoredEvent = {
                "event_id": str(row.id),
                "source": "persisted_session",
                "sequence_no": row.sequence_no,
                "role": (
                    control.role
                    if control is not None
                    else "assistant"
                    if withheld is not None
                    else "tool"
                    if row.role == "audit" and public_invocations
                    else row.role
                ),
                "writer_principal": row.writer_principal,
                "operation_id": str(row.operation_id) if row.operation_id is not None else None,
                "created_at": row.created_at.isoformat(),
                "authorship": (
                    "human"
                    if row.role == "user" and row.writer_principal in {"route_user_message", "session_fork"}
                    else "backend_control"
                    if control is not None or row.role in {"system", "user"}
                    else "composer"
                    if row.role == "assistant" or withheld is not None
                    else "tool"
                ),
            }
            if current:
                event["content_ref"] = "complete_original_user_request_section"
            else:
                event["content"] = control.content if control is not None else row.content
            if public_call_evidence:
                if len(public_calls) != 1 or not is_public_call(public_calls[0]):
                    raise AuditIntegrityError("Visible public call metadata lacks its physical identity")
                public_metadata = public_calls[0]["call"]
                if gap is None:
                    physical_id = public_metadata["call_id"]
                    if physical_id is not None and (type(physical_id) is not str or not physical_id):
                        raise AuditIntegrityError("Visible public call metadata lacks its physical identity")
                    status = recorded_call_status(public_metadata["status"])
                else:
                    physical_id = gap.provider_call_id
                    status = gap.status
                event["authorship"] = "backend_public_call_metadata"
                event["visible_response_coverage_gap"] = {
                    "provider_call_id": physical_id,
                    "physical_call_identity": "recorded" if physical_id is not None else "unavailable",
                    "status": status.value,
                    "reason": gap.reason
                    if gap is not None
                    else "Historical public call metadata contains no response bytes; unrecorded visible fields are unavailable.",
                    "operation_provenance": (
                        "historical_operation_binding_unavailable"
                        if gap is None
                        else "write_time_COMPOSE_attested"
                        if gap.session_id == session_id
                        else "copied_source_session_not_child_authority"
                    ),
                }
                if physical_id is not None:
                    if physical_id in public_call_ids:
                        raise AuditIntegrityError("Advisor public call history repeats a physical identity")
                    public_call_ids.add(physical_id)
                split = public_metadata["request_byte_split"]
                anchor_calls.append(
                    AdvisorAnchorCall.from_public_fields(
                        model_requested=public_metadata["model_requested"],
                        status=status,
                        prompt_tokens=public_metadata["prompt_tokens"],
                        request_bytes=None if split is None else split["total_bytes"],
                        carries_tools=public_metadata["tools_spec_hash"] is not None,
                        budgeted=public_metadata["context_budget"] is not None,
                    )
                )
            if row.raw_content is not None and row.raw_content != row.content:
                if row.content.startswith(row.raw_content):
                    event["provider_visible_prose_char_range"] = [0, len(row.raw_content)]
                else:
                    event["provider_visible_prose_before_backend_augmentation"] = row.raw_content
            if row.role == "assistant":
                event["tool_calls"] = _visible_calls(row.tool_calls, received=False)
                if row.writer_principal == "compose_loop" and event["tool_calls"]:
                    assistants[row.id] = (event, {call["tool_call_id"]: call for call in event["tool_calls"]})
            if withheld is not None:
                event["publication_status"] = "withheld_visible_provider_reply"
                event["withheld_origin"] = withheld
            if row.role == "tool" or (row.role == "audit" and public_invocations):
                event["tool_call_id"] = row.tool_call_id
                event["parent_assistant_id"] = str(row.parent_assistant_id) if row.parent_assistant_id is not None else None
                event["history_availability"] = "stored_projection_original_result_bytes_unavailable"
                event["primary_delivery"] = "historical_provider_delivery_not_reconstructed"
                parent: _StoredEvent | None = None
                match: _VisibleCall | None = None
                if row.parent_assistant_id is not None and row.parent_assistant_id in assistants:
                    parent, parent_calls = assistants[row.parent_assistant_id]
                    if row.tool_call_id is not None and row.tool_call_id in parent_calls:
                        match = parent_calls[row.tool_call_id]
                        event["tool_name"] = match["tool_name"]
                public_record = None
                if invocation_envelopes:
                    if len(stored_invocations) != 1:
                        raise AuditIntegrityError("Stored tool row repeats its invocation")
                    public_record = stored_invocations[0]
                    if row.tool_call_id is not None and public_record.tool_call_id != row.tool_call_id:
                        raise AuditIntegrityError("Historical tool audit belongs to a different call")
                    require_invocation_display(row.content, public_record)
                    invocations = [_transcript_invocation(invocation) for invocation in stored_invocations]
                    event["legacy_invocations"] = invocations
                    event["invocation_provenance"] = "public_canonical_audit_without_parent_protocol"
                    event["tool_name"] = public_record.tool_name
                    event["display_variant"] = public_record.display_variant.value
                    if public_record.result_canonical is not None:
                        del event["content"]
                        event["content_ref"] = "legacy_invocations[0].result_canonical"
                if visible_envelopes:
                    if len(visible_envelopes) != 1:
                        raise AuditIntegrityError("Stored tool row repeats visible evidence")
                    visible = VisibleToolEvent.from_envelope(visible_envelopes[0])
                    payload = json.loads(visible.payload_json)
                    if public_record is not None and public_record.display_variant.value != payload["display_result_variant"]:
                        raise AuditIntegrityError("Visible and public display result variants disagree")
                    writer_has_custody = row.writer_principal == "compose_loop"
                    has_original_binding = visible.session_id == session_id and (
                        row.role != "tool" or visible.parent_assistant_id == str(row.parent_assistant_id)
                    )
                    if (not writer_has_custody or not has_original_binding) and visible.display_result_hash != hashlib.sha256(
                        row.content.encode("utf-8")
                    ).hexdigest():
                        raise AuditIntegrityError("Visible tool event differs from its recorded display row")
                    # Display bytes can still be used when selected bytes lack custody.
                    event["display_variant"] = payload["display_result_variant"]
                    event["tool_name"] = visible.tool_name
                    if not writer_has_custody:
                        event["visible_event_availability"] = "unavailable_writer_custody"
                    elif not has_original_binding:
                        # Fork copies retain source envelopes. They are source
                        # provenance, never live child-session authority.
                        event["visible_event_availability"] = "unavailable_original_session_or_operation_binding"
                    else:
                        linked: _TranscriptInvocation | _VisibleCall
                        if public_record is not None:
                            linked = event["legacy_invocations"][0]
                            display_args = public_record.arguments_canonical
                            call_id, name = public_record.tool_call_id, public_record.tool_name
                        elif match is not None and row.tool_call_id is not None:
                            linked = match
                            display_args = match["effective_arguments"]
                            call_id, name = row.tool_call_id, linked["tool_name"]
                        else:
                            raise AuditIntegrityError("Visible tool evidence lacks its exact owned parent")
                        visible.validate_recorded_link(
                            session_id=session_id,
                            operation_id=None,
                            tool_call_id=call_id,
                            tool_name=name,
                            display_arguments=display_args,
                            display_result=row.content,
                            parent_assistant_id=str(row.parent_assistant_id) if row.parent_assistant_id is not None else None,
                        )
                        event["creator_operation_id"] = visible.operation_id
                        if parent is not None:
                            prior_operation = parent.get("creator_operation_id")
                            if prior_operation is not None and prior_operation != visible.operation_id:
                                raise AuditIntegrityError("One persisted assistant carries conflicting creator operations")
                            parent["creator_operation_id"] = visible.operation_id
                        linked["received_arguments"] = payload["received_arguments"]
                        linked["effective_arguments"] = (
                            payload["effective_arguments"] if payload["effective_arguments"] is not None else display_args
                        )
                        if "effective_arguments_ref" in linked:
                            del linked["effective_arguments_ref"]
                        linked["argument_provenance"] = "ordinary_received_and_effective_event"
                        if payload["selected_result"] is not None:
                            event["content"] = payload["selected_result"]
                            event.pop("content_ref", None)
                            event["selected_variant"] = payload["result_variant"]
                        event["selected_result_retained"] = payload["selected_result"] is not None
                        event["visible_event_availability"] = payload["availability_gaps"]
                        event["history_availability"] = "ordinary_visible_event_secret_redacted"
                elif not invocation_envelopes:
                    raise AuditIntegrityError("Historical tool row has unsupported provenance")
            events.append(event)
        row_being_read.clear()
        if not found_current:
            raise AuditIntegrityError("Advisor history is missing its exact current human request")
        return cls(
            session_id,
            actor_user_id,
            current_request_id,
            stable_hash(request),
            json.dumps(events, ensure_ascii=False),
            tuple(anchor_calls),
        )

    def validate_for(self, *, session_id: str | None, actor_user_id: str | None, request_id: str, request: str) -> None:
        if (self.session_id, self.actor_user_id, self.request_id, self.request_hash) != (
            session_id,
            actor_user_id,
            request_id,
            stable_hash(request),
        ):
            raise AuditIntegrityError("Advisor history belongs to another authenticated request")


def _redacted_events(events: Sequence[_TranscriptEvent]) -> list[_TranscriptEvent]:
    """Redact authored text only; preserve owned ordering and linkage metadata."""
    projected: list[_TranscriptEvent] = []
    for event in events:
        value = event.copy()
        content = value.get("content")
        if content is not None:
            value["content"] = _redact_text(content)
        if "tool_calls" in value:
            value["tool_calls"] = [_redacted_call(call, stored=value["source"] == "persisted_session") for call in value["tool_calls"]]
        if value["source"] == "persisted_session":
            if "provider_visible_prose_before_backend_augmentation" in value:
                value["provider_visible_prose_before_backend_augmentation"] = _redact_text(
                    value["provider_visible_prose_before_backend_augmentation"]
                )
            if "legacy_invocations" in value:
                value["legacy_invocations"] = [_redacted_invocation(call) for call in value["legacy_invocations"]]
            if "recovered_read" in value:
                recovered = value["recovered_read"].copy()
                recovered["content"] = _redact_sensitive_content(recovered["content"])
                value["recovered_read"] = recovered
        projected.append(value)
    return projected


def _redacted_call(call: _VisibleCall, *, stored: bool = False) -> _VisibleCall:
    """Judge a current call; a stored call was judged by its writer."""
    value = call.copy()
    if value["received_arguments"] is not None and stored:
        value["received_arguments"] = _redact_text(value["received_arguments"])
    elif value["received_arguments"] is not None:
        received, gap = retained_received_arguments(value["tool_name"], value["received_arguments"])
        value["received_arguments"] = received
        if gap is not None:
            value["received_arguments_gap"] = gap
            value.pop("effective_arguments_ref", None)
    if "effective_arguments" in value:
        effective = value["effective_arguments"] if stored else recorded_call_text(value["tool_name"], value["effective_arguments"]).text
        if effective is None:
            raise AuditIntegrityError("Advisor transcript finalized tool arguments are not strict JSON")
        value["effective_arguments"] = _redact_text(effective)
    return value


def _redacted_invocation(call: _TranscriptInvocation) -> _TranscriptInvocation:
    value = call.copy()
    result, message = call.get("result_canonical"), call.get("error_message")
    value["arguments_canonical"] = _redact_text(call["arguments_canonical"])
    value["result_canonical"] = None if result is None else _redact_text(result)
    value["error_message"] = None if message is None else _redact_text(message)
    return value


def _recover_read_bodies(events: list[_StoredEvent], reader: TranscriptBlobReader | None, session_id: str | None) -> None:
    """Recover only a recorded successful read, through current blob custody.

    Parent/request identity selects the blob. The stored result's hash and
    character range select the exact historical body; redacted filenames or
    result-side blob ids never supply access authority.
    """
    assistants = {event["event_id"]: event for event in events if event["role"] == "assistant"}
    cache: dict[str, tuple[BlobToolRecord, bytes] | None] = {}
    for event in events:
        if event["role"] != "tool" or event["source"] != "persisted_session":
            continue
        if event.get("writer_principal") != "compose_loop":
            event["read_body_availability"] = "unavailable_tool_writer_custody"
            continue
        # Tool name, arguments, result and the recorded variant of that result (``None``: not recorded).
        selections: list[tuple[str, str, str, str | None]] = []
        legacy = event.get("legacy_invocations")
        if legacy is not None:
            selections = [
                (
                    call["tool_name"],
                    call["arguments_canonical"],
                    call["result_canonical"],
                    call["result_variant"] if "result_variant" in call else None,
                )
                for call in legacy
                if call["status"] == "success" and "result_canonical" in call and call["result_canonical"] is not None
            ]
        else:
            parent_id = event.get("parent_assistant_id")
            parent = assistants.get(parent_id) if parent_id is not None else None
            if parent is not None and (
                parent.get("writer_principal") != "compose_loop"
                or parent.get("creator_operation_id", parent.get("operation_id")) is None
                or parent.get("creator_operation_id", parent.get("operation_id"))
                != event.get("creator_operation_id", event.get("operation_id"))
            ):
                event["read_body_availability"] = "unavailable_parent_writer_or_operation_binding"
                continue
            calls = (
                []
                if parent is None
                else [call for call in parent.get("tool_calls", []) if call["tool_call_id"] == event.get("tool_call_id")]
            )
            if len(calls) == 1 and type(event.get("content")) is str:
                selections = [
                    (
                        calls[0]["tool_name"],
                        calls[0]["effective_arguments"],
                        event["content"],
                        event["display_variant"] if "display_variant" in event else None,
                    )
                ]
            elif event.get("tool_call_id") is not None:
                event["read_body_availability"] = "unavailable_parent_request_binding"
        for name, arguments_text, result_text, variant in selections:
            if name not in {"get_blob_content", "read_attachment"}:
                continue
            if event.get("selected_result_retained") is True:
                event["read_body_availability"] = "ordinary_visible_result_secret_redacted_no_blob_reread"
                continue
            if variant is None:
                raise AuditIntegrityError("Stored read lacks its result variant")
            if parse_recorded_variant(variant, name) is not ToolResultVariant.COMPLETED:
                continue
            arguments, result = _json_object(arguments_text), _json_object(result_text)
            if arguments is None or result is None or result.get("success") is not True:
                event["read_body_availability"] = "unavailable_successful_result_binding"
                continue
            data = result.get("data")
            blob_id = arguments.get("blob_id")
            if type(data) is not dict or type(blob_id) is not str:
                event["read_body_availability"] = "unavailable_recorded_selector"
                continue
            try:
                UUID(blob_id)
            except ValueError:
                event["read_body_availability"] = "unavailable_recorded_selector"
                continue
            digest, total, start, end = (data.get(key) for key in ("content_hash", "total_chars", "start_char", "end_char"))
            if (
                not is_lower_sha256_hex(digest)
                or type(total) is not int
                or type(start) is not int
                or type(end) is not int
                or not 0 <= start <= end <= total
                or (arguments.get("expected_content_hash") is not None and arguments["expected_content_hash"] != digest)
                or (name == "get_blob_content" and arguments.get("offset_chars", 0) != start)
                or (name == "read_attachment" and (start != 0 or end != total or data.get("truncated") is not False))
            ):
                event["read_body_availability"] = "unavailable_recorded_range_or_hash"
                continue
            if reader is None:
                event["read_body_availability"] = "unavailable_current_blob_authority"
                continue
            if blob_id not in cache:
                cache[blob_id] = reader(blob_id)
            current = cache[blob_id]
            if current is None:
                event["read_body_availability"] = "unavailable_current_blob_access"
                continue
            metadata, raw = current
            if (
                metadata.get("id") != blob_id
                or metadata.get("status") != "ready"
                or metadata.get("session_id") != session_id
                or metadata.get("content_hash") != digest
                or hashlib.sha256(raw).hexdigest() != digest
                or metadata.get("size_bytes") != len(raw)
                or data.get("size_bytes") != len(raw)
            ):
                event["read_body_availability"] = "unavailable_stale_or_mismatched_blob"
                continue
            try:
                text, encoding = decode_marked_text(raw)
                # Full-file inspection precedes slicing, exactly as the
                # existing reader. No credential or traversal cap bypass.
                require_no_credential_material({"content": text}, (), surface="advisor_historical_read_recovery")
            except (UnicodeDecodeError, UnsupportedMarkedTextEncodingError, CredentialMaterialRefused):
                event["read_body_availability"] = "unavailable_blob_disclosure_refused"
                continue
            if (
                len(text) != total
                or (name == "read_attachment" and data.get("encoding") != encoding)
                or any(key in data and data[key] != metadata.get(key) for key in ("created_by", "creation_modality"))
            ):
                event["read_body_availability"] = "unavailable_recorded_origin_or_extent"
                continue
            event["read_body_availability"] = "recovered_exact_recorded_range_current_custody_verified"
            if data.get("content") == text[start:end]:
                event["read_body_availability"] = "stored_body_matches_recorded_range_current_custody_verified"
                continue
            recovered: _RecoveredRead = {
                "blob_id": blob_id,
                "content_hash": digest,
                "size_bytes": len(raw),
                "total_chars": total,
                "start_char": start,
                "end_char": end,
                "content": text[start:end],
                "created_by": metadata["created_by"],
                "creation_modality": metadata["creation_modality"],
                "origin_provenance": (
                    "recorded_origin_verified"
                    if "created_by" in data and "creation_modality" in data
                    else "current_blob_origin_historical_origin_unavailable"
                ),
                "primary_delivery": "historical_provider_delivery_not_reconstructed",
            }
            if name == "read_attachment":
                recovered["encoding"] = encoding
            event["recovered_read"] = recovered


# The availability gap a transcript reduced to fit the context budget carries.
CONTEXT_BUDGET_TRANSCRIPT_OMISSION_GAP: Final[str] = "oldest_events_omitted_for_context_budget"
# The Advisor's view of earlier turns, by age (the same on every request; never by size):
# the previous turns shown whole, as the user's request and the reply the user was shown;
ADVISOR_HISTORY_WHOLE_TURNS: Final[int] = 3
# older requests, newest first, as one unbroken run within this many tokens,
# priced at the context budget's fallback rate on each event's wire bytes;
ADVISOR_HISTORY_OLDER_REQUESTS_TOKENS: Final[int] = 8_000
# an older request up to this many characters whole, a longer one as its first
# and last characters with one fixed mark between.
ADVISOR_HISTORY_REQUEST_WHOLE_CHARS: Final[int] = 2_000
ADVISOR_HISTORY_REQUEST_HEAD_CHARS: Final[int] = 1_500
ADVISOR_HISTORY_REQUEST_TAIL_CHARS: Final[int] = 500
# The fixed mark between a shortened request's head and tail. The counts are
# in the event's server-written ``shortened`` field, which a user's own text
# cannot write; text that merely contains this mark carries no such field.
ADVISOR_HISTORY_SHORTENED_MARK: Final[str] = "\n[... ELSPETH left out the middle of this earlier request ...]\n"
# One availability gap per kind of earlier evidence the age rule leaves out.
# An earlier Advisor call anchors an estimate only when it is at least this
# fraction (1 / divisor) of the request being priced: the bytes added beyond
# it are priced at the 3.0 fallback rate, so a much smaller call (an
# auto-title call, an old small review) would make a cold-start price look
# anchored and could stop a request that fits.
ADVISOR_ANCHOR_MIN_SIZE_DIVISOR: Final[int] = 2

ADVISOR_HISTORY_TOOL_TRAFFIC_GAP: Final[str] = "earlier_turn_tool_calls_and_results_not_shown"
ADVISOR_HISTORY_REPLIES_GAP: Final[str] = "older_turn_replies_not_shown"
ADVISOR_HISTORY_SHORTENED_GAP: Final[str] = "older_requests_shortened_in_the_middle"
ADVISOR_HISTORY_TURNS_GAP: Final[str] = "oldest_turns_not_shown"


@final
@dataclass(frozen=True, slots=True)
class AdvisorHistoryByAge:
    """Exact counts of how an Advisor request shows the earlier turns of its session."""

    earlier_turns: int
    whole: int
    request_only: int
    shortened: int

    def __post_init__(self) -> None:
        counts = (self.earlier_turns, self.whole, self.request_only, self.shortened)
        if any(type(count) is not int for count in counts):
            raise TypeError("Advisor history counts must be exact integers")
        if min(counts) < 0 or self.earlier_turns == 0 or self.whole + self.request_only > self.earlier_turns:
            raise ValueError("Advisor history counts must describe at least one earlier turn")
        if self.shortened > self.request_only:
            raise ValueError("only a request-only turn can be shortened")

    @property
    def not_shown(self) -> int:
        return self.earlier_turns - self.whole - self.request_only

    def payload(self) -> AdvisorHistoryAgeCounts:
        return {
            "earlier_turns": self.earlier_turns,
            "shown_whole_request_and_reply": self.whole,
            "shown_request_only": self.request_only,
            "request_only_shortened": self.shortened,
            "not_shown": self.not_shown,
        }


@final
@dataclass(frozen=True, slots=True)
class AdvisorPromptEstimate:
    """An Advisor request's estimated prompt tokens and the anchor that priced it.

    ``source``: ``advisor_call`` (an earlier successful call of this session
    with the Advisor's model and no tools), ``composer_ratio`` (this turn's
    budgeted composer call's bytes per token) or ``fallback`` (the context
    budget's cold-start rate). Only the first two come from a real call.
    """

    tokens: int
    source: _EstimateSource
    request_bytes: int

    @property
    def anchored(self) -> bool:
        return self.source != "fallback"


def estimate_advisor_prompt_tokens(
    *, request_bytes: int, advisor_model: str, earlier: Sequence[AdvisorAnchorCall], this_turn: Sequence[AdvisorAnchorCall]
) -> AdvisorPromptEstimate:
    """Price an Advisor request of ``request_bytes`` (measured as a call record's ``request_byte_split``).

    1. The newest successful call, this turn or earlier in the session, with
       the Advisor's ``model_requested`` and no tools: its prompt tokens, plus
       bytes added since at the fallback rate, or scaled down by its own
       bytes when the request is smaller. A call with another model, a failed
       or cancelled call, one without usage, or one smaller than half the
       request (``ADVISOR_ANCHOR_MIN_SIZE_DIVISOR``) is passed over and older
       calls are tried. The added bytes are still priced at the fallback
       rate, so with a half-size anchor the estimate can be up to about a
       third over (all added bytes at 3.0 where the content runs nearer 5).
    2. Otherwise the newest successful budgeted composer call of this turn
       (it carries tools): the request's bytes at that call's bytes per token.
    3. Otherwise the fallback rate.
    """
    for call in reversed((*earlier, *this_turn)):
        if call.usable and call.model_requested == advisor_model and not call.carries_tools:
            tokens, size = cast(int, call.prompt_tokens), cast(int, call.request_bytes)
            if ADVISOR_ANCHOR_MIN_SIZE_DIVISOR * size < request_bytes:
                continue
            if request_bytes >= size:
                estimate = tokens + math.ceil((request_bytes - size) / CONTEXT_BUDGET_FALLBACK_BYTES_PER_TOKEN)
            else:
                estimate = math.ceil(tokens * request_bytes / size)
            return AdvisorPromptEstimate(tokens=estimate, source="advisor_call", request_bytes=request_bytes)
    for call in reversed(this_turn):
        if call.usable and call.carries_tools and call.budgeted:
            ratio = cast(int, call.request_bytes) / cast(int, call.prompt_tokens)
            return AdvisorPromptEstimate(tokens=math.ceil(request_bytes / ratio), source="composer_ratio", request_bytes=request_bytes)
    return AdvisorPromptEstimate(
        tokens=math.ceil(request_bytes / CONTEXT_BUDGET_FALLBACK_BYTES_PER_TOKEN), source="fallback", request_bytes=request_bytes
    )


def _earlier_event_limit(events: Sequence[_TranscriptEvent]) -> int:
    """Index of the current request's reference event: every event before it belongs to an earlier turn.

    The reference event, any persisted row after it (an interrupted prefix of
    this same request) and every event observed this turn are this turn's
    evidence. Without a reference event no event is known to be earlier.
    """
    return next(
        (index for index, event in enumerate(events) if "content_ref" in event and event["content_ref"] in _REQUEST_REFERENCES),
        0,
    )


def _event_wire_bytes(event: _TranscriptEvent) -> int:
    """An event's escaped share of the transcript inside a request message, plus its separator."""
    return escaped_bytes(json.dumps(event, ensure_ascii=False)) + 1


def _older_request_event(event: _StoredEvent) -> tuple[_StoredEvent, bool]:
    """An older human request as sent: whole up to the kept length, else head and tail with the fixed mark.

    The event's text is already redacted (``snapshot`` redacts before any
    cut), so a cut can never split a secret out of the redactor's reach. A
    shortened event carries the server-written ``shortened`` counts.
    """
    content = event["content"] if "content" in event else None
    if content is None or len(content) <= ADVISOR_HISTORY_REQUEST_WHOLE_CHARS:
        return event, False
    head, tail = content[:ADVISOR_HISTORY_REQUEST_HEAD_CHARS], content[-ADVISOR_HISTORY_REQUEST_TAIL_CHARS:]
    shown = event.copy()
    shown["content"] = head + ADVISOR_HISTORY_SHORTENED_MARK + tail
    shown["shortened"] = {
        "kept_head_chars": ADVISOR_HISTORY_REQUEST_HEAD_CHARS,
        "kept_tail_chars": ADVISOR_HISTORY_REQUEST_TAIL_CHARS,
        "original_chars": len(content),
    }
    return shown, True


def _shown_reply(event: _TranscriptEvent) -> _TranscriptEvent:
    """A reply the user was shown, as prose only: its tool-call arguments are tool traffic."""
    shown = event.copy()
    if "tool_calls" in shown:
        del shown["tool_calls"]
    return shown


def _is_shown_reply(event: _TranscriptEvent) -> bool:
    """A published composer reply: never a withheld candidate (``publication_status``) or a backend control event."""
    return (
        event["role"] == "assistant"
        and event["authorship"] == "composer"
        and event["source"] == "persisted_session"
        and "publication_status" not in event
    )


@final
@dataclass(frozen=True, slots=True)
class AdvisorVisibleTranscript:
    """Immutable available visible chronology, possibly shown by age or reduced (see ``availability_gaps``); all text is untrusted."""

    request: str = field(repr=False)
    binding: str
    provider_json: str = field(repr=False)
    semantic_binding: str
    # Set only on the transcript an Advisor request sends after the age rule
    # shaped its earlier turns; the header that introduces it states these counts.
    history_by_age: AdvisorHistoryByAge | None = None
    # Earlier calls that price the request (see ``estimate_advisor_prompt_tokens``); never rendered.
    anchor_calls: tuple[AdvisorAnchorCall, ...] = field(default=(), repr=False, compare=False)

    def _document(self) -> _TranscriptDocument:
        document: _TranscriptDocument = json.loads(self.provider_json)
        return document

    def with_request_reference(
        self,
        reference: AdvisorRequestReference,
    ) -> AdvisorVisibleTranscript:
        """Point to the existing full request in another owned entry path."""
        payload = self._document()
        payload["current_request_ref"] = reference
        for event in payload["events"]:
            if "content_ref" in event and event["content_ref"] == "complete_original_user_request_section":
                event["content_ref"] = reference
        return AdvisorVisibleTranscript(
            self.request,
            stable_hash({"transcript": self.binding, "request_reference": reference}),
            json.dumps(payload, ensure_ascii=False),
            self.semantic_binding,
            # Renaming the reference changes no event, so the age counts stay exact.
            self.history_by_age,
            self.anchor_calls,
        )

    def event_bytes(self) -> tuple[int, ...]:
        """UTF-8 bytes each event occupies in ``provider_json``, plus one for its separator.

        Measured on the event's own serialization inside ``provider_json``, not
        on canonical JSON, whose number rendering can be longer: removing
        events while one remains removes at least these bytes, because each
        separator is two. Removing a lone last event over-counts by one.
        """
        payload = self._document()
        return tuple(len(json.dumps(event, ensure_ascii=False).encode("utf-8")) + 1 for event in payload["events"])

    def event_wire_bytes(self) -> tuple[int, ...]:
        """Wire bytes each event occupies once the transcript is carried as a request message's content, plus one.

        The transcript travels inside a JSON string, so each event's
        serialization is escaped once more; escaping is per character, so an
        event's share is its own escaped length. The separator escapes to its
        own two bytes, and the plus-one carries :meth:`event_bytes`'s
        convention: a lower bound while one event remains, one over when the
        lone last event goes.
        """
        return tuple(_event_wire_bytes(event) for event in self._document()["events"])

    def sheddable_event_indices(self) -> tuple[int, ...]:
        """Indices of the events of earlier turns: every event before the current request's reference.

        The reference event and everything after it belong to the turn in
        progress and are never shed (see :func:`_earlier_event_limit`); without
        a reference event no event is known to be earlier, so none is
        sheddable. A legacy ``content_ref``
        (``legacy_invocations[0].result_canonical``) points inside its own
        event, so dropping that event leaves no reference dangling.
        """
        payload = self._document()
        return tuple(range(_earlier_event_limit(payload["events"])))

    def without_events(self, indices: frozenset[int]) -> AdvisorVisibleTranscript:
        """Drop sheddable events to fit a context budget; the gap is disclosed once.

        ``binding`` describes the reduced transcript; ``request`` and
        ``semantic_binding`` are unchanged. No indices returns this transcript.
        """
        if not indices:
            return self
        if self.history_by_age is not None:
            raise ValueError("a transcript already shaped for an Advisor request cannot be reduced again")
        if not indices <= frozenset(self.sheddable_event_indices()):
            raise ValueError("only sheddable transcript events can be omitted")
        payload = self._document()
        payload["events"] = [event for index, event in enumerate(payload["events"]) if index not in indices]
        if CONTEXT_BUDGET_TRANSCRIPT_OMISSION_GAP not in payload["availability_gaps"]:
            payload["availability_gaps"].append(CONTEXT_BUDGET_TRANSCRIPT_OMISSION_GAP)
        return AdvisorVisibleTranscript(
            self.request,
            stable_hash({"transcript": self.binding, "omitted_events": sorted(indices)}),
            json.dumps(payload, ensure_ascii=False),
            self.semantic_binding,
            anchor_calls=self.anchor_calls,
        )

    def earlier_turn_count(self) -> int:
        """How many earlier turns this transcript holds: one per human request before the current one."""
        events = self._document()["events"]
        return sum(1 for event in events[: _earlier_event_limit(events)] if event["authorship"] == "human")

    def by_age(self, *, older_left_out: int = 0, whole_left_out: int = 0) -> AdvisorVisibleTranscript:
        """The transcript an Advisor request sends: earlier turns shown by age, this turn whole.

        A turn starts at each human request. A recompose writes no new one,
        so its events stay in the original request's turn; rows written
        between turns (a revert notice, run diagnostics, a fork's notice) fall
        in the turn before them, and rows before the first request in none.

        - The previous :data:`ADVISOR_HISTORY_WHOLE_TURNS` turns: the request
          whole, and the reply the user was shown (the turn's last published
          composer reply, prose only).
        - Older turns, newest first, as one unbroken run within
          :data:`ADVISOR_HISTORY_OLDER_REQUESTS_TOKENS`: the request only,
          shortened in the middle above :data:`ADVISOR_HISTORY_REQUEST_WHOLE_CHARS`.
          The run stops at the first request that does not fit; none is
          skipped and none is pinned.
        - Nothing else from an earlier turn: no tool call, tool result,
          call metadata or backend event.

        Under size pressure the caller leaves out ``older_left_out`` of the
        oldest older requests that would otherwise go, and then
        ``whole_left_out`` of the oldest whole turns (only once every older
        request is out), so what goes is always a contiguous recent run.
        ``binding`` covers this transcript's binding plus exactly what was
        left out, shortened or cut to prose; ``request`` and
        ``semantic_binding`` are unchanged. With no earlier turn this
        transcript is returned unchanged.
        """
        if self.history_by_age is not None:
            raise ValueError("a transcript already shaped for an Advisor request cannot be shaped again")
        payload = self._document()
        events = payload["events"]
        limit = _earlier_event_limit(events)
        requests = {index: event for index, event in enumerate(events[:limit]) if event["authorship"] == "human"}
        starts = list(requests)
        turns = len(starts)
        if turns == 0:
            return self
        if min(older_left_out, whole_left_out) < 0:
            raise ValueError("left-out counts are never negative")
        whole_turns = max(0, min(ADVISOR_HISTORY_WHOLE_TURNS, turns) - whole_left_out)
        # Older requests, newest first, while the unbroken run fits its budget.
        budget_bytes = ADVISOR_HISTORY_OLDER_REQUESTS_TOKENS * CONTEXT_BUDGET_FALLBACK_BYTES_PER_TOKEN
        older: dict[int, tuple[_StoredEvent, bool]] = {}
        spent = 0
        for start in reversed(starts[: turns - min(ADVISOR_HISTORY_WHOLE_TURNS, turns)]):
            shortest, cut = _older_request_event(requests[start])
            spent += _event_wire_bytes(shortest)
            if spent > budget_bytes:
                break
            older[start] = (shortest, cut)
        if whole_left_out and older_left_out < len(older):
            raise ValueError("a whole earlier turn goes only after every older request")
        for start in sorted(older)[:older_left_out]:
            del older[start]
        whole_starts = starts[turns - whole_turns :] if whole_turns else []
        replies: set[int] = set()
        for position, start in enumerate(starts):
            if start not in whole_starts:
                continue
            end = starts[position + 1] if position + 1 < turns else limit
            reply = next((index for index in range(end - 1, start, -1) if _is_shown_reply(events[index])), None)
            if reply is not None:
                replies.add(reply)
        sent: list[_TranscriptEvent] = []
        left_out: list[int] = []
        shortened: list[int] = []
        prose_only: list[int] = []
        for index, event in enumerate(events):
            if index >= limit or index in whole_starts:
                sent.append(event)
            elif index in older:
                older_request, cut = older[index]
                sent.append(older_request)
                if cut:
                    shortened.append(index)
            elif index in replies:
                shown = _shown_reply(event)
                sent.append(shown)
                if shown != event:
                    prose_only.append(index)
            else:
                left_out.append(index)
        counts = AdvisorHistoryByAge(earlier_turns=turns, whole=whole_turns, request_only=len(older), shortened=len(shortened))
        payload["events"] = sent
        for gap, applies in (
            (ADVISOR_HISTORY_TOOL_TRAFFIC_GAP, True),
            (ADVISOR_HISTORY_REPLIES_GAP, counts.request_only > 0),
            (ADVISOR_HISTORY_SHORTENED_GAP, counts.shortened > 0),
            (ADVISOR_HISTORY_TURNS_GAP, counts.not_shown > 0),
        ):
            if applies and gap not in payload["availability_gaps"]:
                payload["availability_gaps"].append(gap)
        payload["earlier_turns_shown_by_age"] = counts.payload()
        return AdvisorVisibleTranscript(
            self.request,
            stable_hash(
                {
                    "transcript": self.binding,
                    "left_out_events": left_out,
                    "shortened_events": shortened,
                    "prose_only_events": prose_only,
                }
            ),
            json.dumps(payload, ensure_ascii=False),
            self.semantic_binding,
            counts,
            self.anchor_calls,
        )

    def with_prompt_estimate(self, estimate: AdvisorPromptEstimate, *, limit_tokens: int) -> AdvisorVisibleTranscript:
        """Record the estimate that priced the request, the limit it met, and whether it is over that limit.

        A transcript shaped by age keeps the record beside its counts. One
        with no earlier turn carries it only when the estimate is over the
        limit, at the top of its payload; under the limit it is sent
        unchanged. ``over_estimate`` names a request sent while estimated
        above the limit: the estimate decides what is left out, never whether
        the request goes. The estimate was taken on the request without this
        record (a few dozen bytes). ``binding`` is unchanged: the record
        states a price, not evidence.
        """
        over_estimate = estimate.tokens > limit_tokens
        if self.history_by_age is None and not over_estimate:
            raise ValueError("a transcript with no earlier turn carries a size record only when it is over its estimate")
        payload = self._document()
        record: _RequestSize = {
            "estimated_prompt_tokens": estimate.tokens,
            "estimate_source": estimate.source,
            "declared_limit_tokens": limit_tokens,
            "over_estimate": over_estimate,
        }
        if self.history_by_age is None:
            payload["request_size"] = record
        else:
            payload["earlier_turns_shown_by_age"]["request_size"] = record
        return AdvisorVisibleTranscript(
            self.request,
            self.binding,
            json.dumps(payload, ensure_ascii=False),
            self.semantic_binding,
            self.history_by_age,
            self.anchor_calls,
        )

    def untrusted_content_parts(self) -> tuple[PromptGuardContentPart, ...]:
        payload = json.loads(self.provider_json)
        partitions: dict[JsonPath, tuple[PromptGuardContentPart, ...]] = {}

        def walk(value: JsonValue, path: JsonPath = ()) -> None:
            if type(value) is str:
                partitions[path] = _sent_text_parts(value)
            elif isinstance(value, dict):
                for key, child in value.items():
                    walk(child, (*path, key))
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    walk(child, (*path, index))

        walk(payload)
        return json_content_parts(self.provider_json, ensure_ascii=False, string_parts=partitions)


@dataclass(slots=True)
class _ObservedMessage:
    message: ComposerMessage | None = field(repr=False)
    event: _CurrentEvent = field(repr=False)

    def adopt_assistant(self, message: AssistantMessage) -> None:
        """Prepare effective strings from the original receipt before committing the edit."""
        previous = self.event["tool_calls"]
        calls = message.tool_calls or ()
        if [(call.id, call.name) for call in calls] != [(call["tool_call_id"], call["tool_name"]) for call in previous]:
            raise AuditIntegrityError("Observed assistant tool identities changed after receipt")
        projected: list[_VisibleCall] = []
        for original, call in zip(previous, calls, strict=True):
            received = original["received_arguments"]
            if received is None:
                raise AuditIntegrityError("Current assistant tool edit lacks its received arguments")
            if call.arguments == received:
                effective = _visible_call(call.id, call.name, received, received=True)
            else:
                effective = _VisibleCall(
                    tool_call_id=call.id,
                    tool_name=call.name,
                    received_arguments=received,
                    argument_provenance="provider_received_then_backend_finalized",
                    effective_arguments=call.arguments,
                )
            projected.append(effective)
        self.event["tool_calls"] = projected
        self.message = message


@final
class AdvisorTranscriptOwner:
    """One request's append-only event ledger, separate from prompt retention."""

    def __init__(self, *, request: str, history: AdvisorTranscriptHistory | None = None, blob_reader: TranscriptBlobReader | None = None):
        self.request = request
        self._history = history
        self._blob_reader = blob_reader
        self._excluded: list[ComposerMessage] = []
        self._observed: list[_ObservedMessage] = []
        # The redaction of the stored history, keyed by the hash of the
        # recovered history it was taken from. Every snapshot still decodes
        # the history and re-checks blob access; only an identical recovered
        # history reuses its redaction (a turn takes several snapshots).
        self._history_redaction: tuple[str, list[_TranscriptEvent]] | None = None

    def prepare_history(self) -> None:
        """Take the history's redaction now; pure and blob-reading, so a worker thread may run it."""
        self._projected_history()

    def _projected_history(self) -> tuple[list[_StoredEvent], str, list[_TranscriptEvent]]:
        events: list[_StoredEvent] = json.loads(self._history.events_json) if self._history is not None else []
        _recover_read_bodies(events, self._blob_reader, self._history.session_id if self._history is not None else None)
        history_facts = stable_hash(events)
        cached = self._history_redaction
        if cached is not None and cached[0] == history_facts:
            return events, history_facts, cached[1]
        redacted = _redacted_events(events)
        self._history_redaction = (history_facts, redacted)
        return events, history_facts, redacted

    def begin_messages(self, messages: Sequence[ComposerMessage]) -> None:
        """Exclude already-owned history, current request and static setup once."""
        self._require_messages(messages)
        self._excluded.extend(messages)

    @staticmethod
    def _require_messages(messages: Sequence[ComposerMessage]) -> None:
        if any(type(message) not in (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage) for message in messages):
            raise AuditIntegrityError("Visible transcript requires an owned Composer message")

    def covers_prior_requests(self, contents: Sequence[str]) -> bool:
        """Verify distinct chronological human records before replacing a projection.

        This validates coverage only; repeated words remain separate events and
        never become a chronology deduplication key.
        """
        if self._history is None:
            return False
        humans = iter(
            event["content"] for event in json.loads(self._history.events_json) if event["authorship"] == "human" and "content" in event
        )
        return all(any(content == candidate for candidate in humans) for content in contents)

    def observe_messages(self, messages: Sequence[ComposerMessage]) -> None:
        self._require_messages(messages)
        for message in messages:
            if any(message is excluded for excluded in self._excluded):
                continue
            if any(entry.message is message for entry in self._observed):
                continue
            if isinstance(message, AssistantMessage) and message.tool_calls:
                identities = [(call.id, call.name) for call in message.tool_calls]
                matches = [
                    entry
                    for entry in self._observed
                    if entry.message is None
                    and [(call["tool_call_id"], call["tool_name"]) for call in entry.event["tool_calls"]] == identities
                ]
                if len(matches) > 1:
                    raise AuditIntegrityError("Current provider replies reused ambiguous tool-call identities")
                if matches:
                    matches[0].adopt_assistant(message)
                    continue
            event = _current_event(message, f"current:{len(self._observed) + 1}")
            self._observed.append(_ObservedMessage(message, event))

    def replace_observed_assistant(self, original: AssistantMessage, replacement: AssistantMessage, *, call_index: int) -> None:
        """Only the exact observed batch may update an admitted call."""
        if type(original) is not AssistantMessage or type(replacement) is not AssistantMessage:
            raise AuditIntegrityError("Argument edit requires owned assistant messages")
        matches = [entry for entry in self._observed if entry.message is original]
        if len(matches) != 1 or any(entry.message is replacement for entry in self._observed):
            raise AuditIntegrityError("Argument edit lacks a unique observed assistant")
        before = original.tool_calls or ()
        after = replacement.tool_calls or ()
        if (
            not 0 <= call_index < len(before)
            or len(before) != len(after)
            or original.cache_control != replacement.cache_control
            or original.content != replacement.content
            or not any(part.tool_call_index == call_index for part in replacement.tool_argument_parts or ())
            or original.content_parts != replacement.content_parts
            or original.thinking != replacement.thinking
            or any(call != after[i] for i, call in enumerate(before) if i != call_index)
            or tuple(p for p in original.tool_argument_parts or () if p.tool_call_index != call_index)
            != tuple(p for p in replacement.tool_argument_parts or () if p.tool_call_index != call_index)
        ):
            raise AuditIntegrityError("Argument edit changed unrelated assistant evidence")
        matches[0].adopt_assistant(replacement)

    def record_provider_reply(
        self,
        *,
        provider_call_id: str,
        message: ProviderAssistantMessage,
        admission: Literal["admitted", "received_unadmitted"] = "admitted",
        unavailable_fields: tuple[str, ...] = (),
    ) -> None:
        """Observe visible planner words independently of protocol replay."""
        if type(provider_call_id) is not str or not provider_call_id:
            raise AuditIntegrityError("Visible provider reply lacks its actual physical call identity")
        if any(entry.event.get("provider_call_id") == provider_call_id for entry in self._observed):
            raise AuditIntegrityError("Visible provider reply was registered twice")
        if "role" not in message or message["role"] != "assistant" or "content" not in message:
            raise AuditIntegrityError("Visible provider receipt requires assistant role and content")
        event = _event(f"provider:{provider_call_id}", "assistant", message["content"])
        event["tool_calls"] = _visible_calls(message.get("tool_calls"), received=True)
        event["provider_call_id"] = provider_call_id
        event["admission"] = admission
        if unavailable_fields:
            event["unavailable_visible_fields"] = list(unavailable_fields)
        self._observed.append(_ObservedMessage(None, event))

    def admit_provider_reply(self, provider_call_id: str | None) -> None:
        """Mark the already received event admitted after owned settlement."""
        matches = [entry for entry in self._observed if entry.event.get("provider_call_id") == provider_call_id]
        if provider_call_id is None or len(matches) != 1 or matches[0].event.get("admission") != "received_unadmitted":
            raise AuditIntegrityError("Admitted planner response differs from its received visible event")
        matches[0].event["admission"] = "admitted"

    def current_tool_strings(
        self, tool_call_id: str, tool_name: str
    ) -> tuple[str | None, str | None, str | None, ToolResultVariant | None]:
        """Return actual owned received/effective/selected strings for storage."""
        calls = [
            call
            for entry in self._observed
            if entry.event["role"] == "assistant"
            for call in entry.event.get("tool_calls", [])
            if call["tool_call_id"] == tool_call_id and call["tool_name"] == tool_name
        ]
        results = [
            entry.event for entry in self._observed if entry.event["role"] == "tool" and entry.event.get("tool_call_id") == tool_call_id
        ]
        if len(calls) > 1 or len(results) > 1:
            raise AuditIntegrityError("Visible tool storage has ambiguous current call identity")
        call = calls[0] if calls else None
        received = call["received_arguments"] if call is not None else None
        effective = call.get("effective_arguments", received) if call is not None else None
        if not results:
            return received, effective, None, None
        selected = results[0]
        if selected["tool_name"] != tool_name:
            raise AuditIntegrityError("Visible tool storage has a mismatched current tool origin")
        return received, effective, selected["content"], ToolResultVariant(selected["result_variant"])

    def candidate_event_id(self, *, provider_call_id: str | None, candidate: str) -> str | None:
        for entry in self._observed:
            if entry.event.get("provider_call_id") == provider_call_id and entry.event.get("content") == candidate:
                return entry.event["event_id"]
        return None

    def snapshot(self) -> AdvisorVisibleTranscript:
        history_events, history_facts, redacted_history = self._projected_history()
        current_events: list[_CurrentEvent] = [json.loads(json.dumps(entry.event, ensure_ascii=False)) for entry in self._observed]
        events: list[_TranscriptEvent] = [*history_events, *current_events]
        gaps: list[str] = [] if self._history is not None else ["authenticated_persisted_history_not_supplied"]
        payload: _TranscriptDocument = {
            # Redaction is per event, so the history's redaction is reused as is.
            "events": [*redacted_history, *_redacted_events(current_events)],
            "availability_gaps": gaps,
            "current_request_ref": "complete_original_user_request_section",
            "scope": "same_session_visible_events_only; native_thinking_and_static_internal_prompts_excluded",
        }
        # Exact publication binding covers every event above. The repair key
        # instead counts new successful evidence, not repeated calls, new
        # provider ids, apologies or replayed Advisor findings as progress.
        facts: set[str] = set()
        files: dict[tuple[str, str, int], list[tuple[int, int]]] = {}
        for event in current_events:
            if event["role"] != "tool" or event["content"] is None:
                continue
            result = _json_object(event["content"])
            if result is None or result.get("success") is not True or "data" not in result:
                continue
            data = result["data"]
            if (
                type(data) is dict
                and is_lower_sha256_hex(data.get("content_hash"))
                and all(type(data.get(key)) is int for key in ("total_chars", "start_char", "end_char"))
                and type(data.get("blob_id")) is str
            ):
                files.setdefault((data["blob_id"], data["content_hash"], data["total_chars"]), []).append(
                    (data["start_char"], data["end_char"])
                )
            else:
                facts.add(stable_hash(data))
        file_facts = []
        for identity, ranges in sorted(files.items()):
            merged: list[tuple[int, int]] = []
            for start, end in sorted(ranges):
                if merged and start <= merged[-1][1]:
                    merged[-1] = merged[-1][0], max(merged[-1][1], end)
                else:
                    merged.append((start, end))
            file_facts.append((identity, merged))
        return AdvisorVisibleTranscript(
            _redact_sensitive_content(self.request),
            stable_hash({"events": events, "gaps": gaps}),
            json.dumps(payload, ensure_ascii=False),
            stable_hash({"history": history_facts, "facts": sorted(facts), "files": file_facts, "gaps": gaps}),
            anchor_calls=self._history.anchor_calls if self._history is not None else (),
        )

    def use_blob_reader(self, reader: TranscriptBlobReader) -> None:
        """Attach the service-owned current-operation reader, never a tool argument."""
        self._blob_reader = reader

    def confirm_read_delivery(self, *, tool_call_id: str, provider_call_id: str) -> None:
        for entry in self._observed:
            if entry.event["role"] == "tool" and entry.event.get("tool_call_id") == tool_call_id:
                entry.event["primary_delivery"] = {
                    "status": "confirmed_in_successful_prepared_request",
                    "provider_call_id": provider_call_id,
                }
