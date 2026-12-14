"""Read and write the public tool invocation retained in chat storage."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal, NotRequired, TypedDict, final
from uuid import UUID

from pydantic import JsonValue

from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.interpretation_state import EarlierReleaseStoredDataError

if TYPE_CHECKING:
    from elspeth.web.sessions.protocol import ChatMessageRecord

_DISPLAY_VARIANTS: Final = MappingProxyType(
    {
        (ComposerToolStatus.SUCCESS, True): ToolResultVariant.COMPLETED,
        (ComposerToolStatus.SUCCESS, False): ToolResultVariant.SUBSTITUTION,
        (ComposerToolStatus.FAILED, True): ToolResultVariant.COMPLETED,
        (ComposerToolStatus.ARG_ERROR, True): ToolResultVariant.ARGUMENT_ERROR,
        (ComposerToolStatus.ARG_ERROR, False): ToolResultVariant.ARGUMENT_ERROR,
        (ComposerToolStatus.CANCELLED, False): ToolResultVariant.SUBSTITUTION,
        (ComposerToolStatus.PLUGIN_CRASH, False): ToolResultVariant.SUBSTITUTION,
    }
)


class EarlierReleaseStoredToolInvocationError(EarlierReleaseStoredDataError):
    """A stored tool result predates required variant attribution."""


class _StoredToolInvocationWire(TypedDict):
    tool_call_id: str
    tool_name: str
    arguments_canonical: str
    arguments_hash: str
    result_canonical: str | None
    result_hash: str | None
    status: str
    error_class: str | None
    error_message: str | None
    version_before: int
    version_after: int | None
    started_at: str
    finished_at: str
    latency_ms: int
    actor: str
    cache_hit: bool
    authority_arguments_canonical: NotRequired[str]
    authority_arguments_hash: NotRequired[str]
    error_category: str | None
    strict_sent: bool | None
    wire_conformant: bool | None
    display_result_variant: str
    result_variant: NotRequired[str]


class StoredToolInvocationEnvelope(TypedDict):
    _kind: Literal["audit"]
    invocation: _StoredToolInvocationWire


@dataclass(frozen=True, slots=True)
class PublicResultVariants:
    canonical: ToolResultVariant | None
    display: ToolResultVariant


def display_variant_for(status: ComposerToolStatus, has_canonical: bool) -> ToolResultVariant:
    """Return the display form for a current public invocation."""
    try:
        return _DISPLAY_VARIANTS[status, has_canonical]
    except KeyError as exc:
        raise AuditIntegrityError("Historical tool audit has an invalid stored result variant combination") from exc


def read_recorded_variant(fields: Mapping[str, JsonValue], key: str, tool_name: JsonValue) -> ToolResultVariant:
    """Read the producing variant of a stored result or its delivery projection."""
    if key not in fields:
        raise EarlierReleaseStoredToolInvocationError
    value = fields[key]
    if type(value) is not str or value not in ToolResultVariant or not ToolResultVariant(value).matches_tool(tool_name):
        raise AuditIntegrityError("Tool evidence has an invalid stored result variant")
    return ToolResultVariant(value)


def _current_variants(status: ComposerToolStatus, has_canonical: bool) -> PublicResultVariants:
    display = display_variant_for(status, has_canonical)
    return PublicResultVariants(display if has_canonical else None, display)


def _hash(canonical: str) -> str:
    try:
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except UnicodeEncodeError as exc:
        raise AuditIntegrityError("Historical tool audit canonical payload is not valid UTF-8") from exc


def is_stored_tool_invocation_envelope(envelope: object) -> bool:
    """Identify the owned envelope before admitting its contents."""
    return (type(envelope) is dict or type(envelope) is MappingProxyType) and "_kind" in envelope and envelope["_kind"] == "audit"


def indexed_invocation_call_id(envelope: JsonValue) -> str | None:
    """Select a candidate for dispatch recovery before decoding the matching row.

    A same-call row still goes through the full decoder, including when its
    kind is malformed. Other rows do not participate in that call's custody.
    """
    if type(envelope) is dict:
        payload = envelope.get("invocation")
        if type(payload) is dict and type(call_id := payload.get("tool_call_id")) is str:
            return call_id
    return None


@dataclass(frozen=True, slots=True)
class StoredToolOutcome:
    status: ComposerToolStatus
    version_before: int
    version_after: int | None


def read_stored_tool_outcome(envelope: object) -> StoredToolOutcome:
    """Read listing metadata from a fully verified invocation.

    Stored bytes that no longer match their hashes are corruption, so the
    listing refuses them like any other unreadable row.
    """
    invocation = _decode_invocation(envelope)
    return StoredToolOutcome(invocation.status, invocation.version_before, invocation.version_after)


def require_readable_stored_tool_invocations(messages: Iterable[ChatMessageRecord], *, before: UUID | None = None) -> None:
    """Check audit invocations in ordered transcript rows, stopping at the fork target.

    The transcript read already admits ordinary visible companions. Audit
    invocations use the turn's decoder to verify both canonical hashes.
    """
    for row in messages:
        if row.id == before:
            break
        for envelope in row.tool_calls or ():
            if is_stored_tool_invocation_envelope(envelope):
                StoredToolInvocation.from_envelope(envelope)


@final
@dataclass(frozen=True, slots=True)
class StoredToolInvocation:
    """The typed, manifest-redacted tool invocation owned by chat storage."""

    tool_call_id: str
    tool_name: str
    arguments_canonical: str
    arguments_hash: str
    result_canonical: str | None
    result_hash: str | None
    status: ComposerToolStatus
    error_class: str | None
    error_message: str | None
    version_before: int
    version_after: int | None
    started_at: str
    finished_at: str
    latency_ms: int
    actor: str
    cache_hit: bool
    authority_arguments_canonical: str | None
    authority_arguments_hash: str | None
    error_category: str | None
    strict_sent: bool | None
    wire_conformant: bool | None
    session_id: str | None
    variants: PublicResultVariants

    @property
    def display_variant(self) -> ToolResultVariant:
        return self.variants.display

    @property
    def result_variant(self) -> ToolResultVariant | None:
        return self.variants.canonical

    @classmethod
    def for_write(
        cls,
        invocation: ComposerToolInvocation,
        *,
        arguments_canonical: str,
        authority_arguments_canonical: str | None,
        result_canonical: str | None,
        error_class: str | None,
        error_message: str | None,
    ) -> StoredToolInvocation:
        """Bind the writer's already-redacted fields to their exact bytes."""
        return cls(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            arguments_canonical=arguments_canonical,
            arguments_hash=_hash(arguments_canonical),
            result_canonical=result_canonical,
            result_hash=_hash(result_canonical) if result_canonical is not None else None,
            status=invocation.status,
            error_class=error_class,
            error_message=error_message,
            version_before=invocation.version_before,
            version_after=invocation.version_after,
            started_at=invocation.started_at.isoformat(),
            finished_at=invocation.finished_at.isoformat(),
            latency_ms=invocation.latency_ms,
            actor=invocation.actor,
            cache_hit=invocation.cache_hit,
            authority_arguments_canonical=authority_arguments_canonical,
            authority_arguments_hash=_hash(authority_arguments_canonical) if authority_arguments_canonical is not None else None,
            error_category=invocation.error_category.value if invocation.error_category is not None else None,
            strict_sent=invocation.strict_sent,
            wire_conformant=invocation.wire_conformant,
            session_id=None,
            variants=_current_variants(invocation.status, result_canonical is not None),
        )

    @classmethod
    def from_envelope(cls, envelope: object) -> StoredToolInvocation:
        """Decode the required fields, both canonical hash bindings and variant pair."""
        return _decode_invocation(envelope)

    def to_envelope(self) -> StoredToolInvocationEnvelope:
        """Serialize the current public wire shape for chat storage."""
        payload: _StoredToolInvocationWire = {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "arguments_canonical": self.arguments_canonical,
            "arguments_hash": self.arguments_hash,
            "result_canonical": self.result_canonical,
            "result_hash": self.result_hash,
            "status": self.status.value,
            "error_class": self.error_class,
            "error_message": self.error_message,
            "version_before": self.version_before,
            "version_after": self.version_after,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "latency_ms": self.latency_ms,
            "actor": self.actor,
            "cache_hit": self.cache_hit,
            "error_category": self.error_category,
            "strict_sent": self.strict_sent,
            "wire_conformant": self.wire_conformant,
            "display_result_variant": self.variants.display.value,
        }
        if (self.authority_arguments_canonical is None) != (self.authority_arguments_hash is None):
            raise AuditIntegrityError("Historical tool audit authority binding is incomplete")
        if self.authority_arguments_canonical is not None and self.authority_arguments_hash is not None:
            payload["authority_arguments_canonical"] = self.authority_arguments_canonical
            payload["authority_arguments_hash"] = self.authority_arguments_hash
        if self.variants.canonical is not None:
            payload["result_variant"] = self.variants.canonical.value
        return {"_kind": "audit", "invocation": payload}


def project_tool_invocation_listing(envelope: dict[str, JsonValue], rendered_result: str | None) -> None:
    """Serialize the listing's detached, admitted invocation with stored hash references."""
    payload = envelope["invocation"]
    assert type(payload) is dict
    payload["result_canonical"] = rendered_result
    payload["stored_arguments_hash"] = payload.pop("arguments_hash")
    payload["stored_result_hash"] = payload.pop("result_hash")
    if "authority_arguments_hash" in payload:
        payload["stored_authority_arguments_hash"] = payload.pop("authority_arguments_hash")


def _decode_invocation(envelope: object) -> StoredToolInvocation:
    if type(envelope) is not dict and type(envelope) is not MappingProxyType:
        raise AuditIntegrityError("Historical tool audit envelope is malformed")
    if not is_stored_tool_invocation_envelope(envelope):
        raise AuditIntegrityError("Historical tool audit envelope is malformed")
    payload = envelope.get("invocation")
    if type(payload) is not dict and type(payload) is not MappingProxyType:
        raise AuditIntegrityError("Historical tool audit invocation is malformed")
    if "display_result_variant" not in payload:
        raise EarlierReleaseStoredToolInvocationError

    def required[T](key: str, field_type: type[T]) -> T:
        value = payload.get(key)
        if type(value) is not field_type:
            raise AuditIntegrityError(f"Historical tool audit field {key} is malformed")
        return value

    def nullable[T](key: str, field_type: type[T]) -> T | None:
        if key not in payload:
            raise AuditIntegrityError(f"Historical tool audit field {key} is malformed")
        value = payload[key]
        if value is None:
            return None
        if type(value) is not field_type:
            raise AuditIntegrityError(f"Historical tool audit field {key} is malformed")
        return value

    try:
        status = ComposerToolStatus(required("status", str))
    except ValueError as exc:
        raise AuditIntegrityError("Historical tool audit status is malformed") from exc

    arguments = required("arguments_canonical", str)
    arguments_hash = required("arguments_hash", str)
    result = nullable("result_canonical", str)
    result_hash = nullable("result_hash", str)
    if (result is None) != (result_hash is None):
        raise AuditIntegrityError("Historical tool audit canonical binding is invalid")
    if arguments_hash != _hash(arguments) or result_hash != (_hash(result) if result is not None else None):
        raise AuditIntegrityError("Historical tool audit canonical binding is invalid")

    variants = _current_variants(status, result is not None)
    display_tag = payload["display_result_variant"]
    canonical_tag = payload.get("result_variant")
    canonical_matches = (
        "result_variant" not in payload
        if variants.canonical is None
        else type(canonical_tag) is str and canonical_tag == variants.canonical.value
    )
    if type(display_tag) is not str or display_tag != variants.display.value or not canonical_matches:
        raise AuditIntegrityError("Historical tool audit has an invalid stored result variant")

    has_authority = "authority_arguments_canonical" in payload
    if has_authority != ("authority_arguments_hash" in payload):
        raise AuditIntegrityError("Historical tool audit authority binding is incomplete")
    error_category = nullable("error_category", str)
    if error_category is not None and error_category not in ToolArgumentErrorCategory:
        raise AuditIntegrityError("Historical tool audit field error_category is malformed")
    return StoredToolInvocation(
        tool_call_id=required("tool_call_id", str),
        tool_name=required("tool_name", str),
        arguments_canonical=arguments,
        arguments_hash=arguments_hash,
        result_canonical=result,
        result_hash=result_hash,
        status=status,
        error_class=nullable("error_class", str),
        error_message=nullable("error_message", str),
        version_before=required("version_before", int),
        version_after=nullable("version_after", int),
        started_at=required("started_at", str),
        finished_at=required("finished_at", str),
        latency_ms=required("latency_ms", int),
        actor=required("actor", str),
        cache_hit=required("cache_hit", bool),
        authority_arguments_canonical=required("authority_arguments_canonical", str) if has_authority else None,
        authority_arguments_hash=required("authority_arguments_hash", str) if has_authority else None,
        error_category=error_category,
        strict_sent=nullable("strict_sent", bool),
        wire_conformant=nullable("wire_conformant", bool),
        session_id=nullable("session_id", str) if "session_id" in payload else None,
        variants=variants,
    )
