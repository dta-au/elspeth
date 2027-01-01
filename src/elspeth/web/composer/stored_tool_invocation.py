"""Read and write the public tool invocation retained in chat storage."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, final, overload
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import ColumnElement, case, exists, func, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import JSONB

from elspeth.contracts.composer_admission import require_admission_reference
from elspeth.contracts.composer_audit import (
    DATABASE_FAILURE,
    ComposerToolInvocation,
    ComposerToolStatus,
    PublicResultVariants,
    ToolArgumentErrorCategory,
    public_result_variants,
    require_staged_proposal,
)
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.web.sessions.models import chat_messages_table

if TYPE_CHECKING:
    from elspeth.web.sessions.protocol import ChatMessageRecord


class _ToolInvocationFields(TypedDict):
    tool_call_id: str
    tool_name: str
    arguments_canonical: str
    result_canonical: str | None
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
    error_category: str | None
    strict_sent: bool | None
    wire_conformant: bool | None
    display_result_variant: str
    result_variant: NotRequired[str]


class _StoredToolInvocationWire(_ToolInvocationFields):
    admission_reference: str | None
    arguments_hash: str
    result_hash: str | None
    authority_arguments_hash: NotRequired[str]
    staged_proposal_id: NotRequired[str]


class _ListedHashReferences(TypedDict):
    stored_arguments_hash: str
    stored_result_hash: str | None
    stored_authority_arguments_hash: NotRequired[str]


class _ListedToolInvocationWire(_ToolInvocationFields, _ListedHashReferences):
    """Rendered fields followed by the references to their stored originals."""


class ListedToolInvocationEnvelope(TypedDict):
    _kind: Literal["audit"]
    invocation: _ListedToolInvocationWire


class StoredToolInvocationEnvelope(TypedDict):
    _kind: Literal["audit"]
    invocation: _StoredToolInvocationWire


_STORED_FIELDS = frozenset(_StoredToolInvocationWire.__annotations__)
_LISTED_FIELDS = frozenset(_ListedToolInvocationWire.__annotations__)


class UnexpectedInvocationFields(AuditIntegrityError):
    """A stored or listed invocation includes fields outside its writer's vocabulary."""


def read_recorded_variant(fields: Mapping[str, JsonValue], key: str, tool_name: JsonValue) -> ToolResultVariant:
    """Read the producing variant of a stored result or its delivery projection."""
    if key not in fields:
        raise AuditIntegrityError(f"Stored tool result is missing {key}")
    return parse_recorded_variant(fields[key], tool_name)


def parse_recorded_variant(value: JsonValue, tool_name: JsonValue) -> ToolResultVariant:
    """Read one recorded variant that the caller has found present."""
    if type(value) is not str or value not in ToolResultVariant or not ToolResultVariant(value).matches_tool(tool_name):
        raise AuditIntegrityError("Tool evidence has an invalid stored result variant")
    return ToolResultVariant(value)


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


def invocation_call_id_predicate(dialect_name: str, call_id: str) -> ColumnElement[bool]:
    """Select chat rows that hold this call id in any slot, before their payload is read.

    The row still goes through ``indexed_invocation_call_id``, which decides
    the slots that count.
    """
    calls = chat_messages_table.c.tool_calls
    stored_id: ColumnElement[str | None]
    if dialect_name == "sqlite":
        slots = func.json_each(calls).table_valued("value", "type")
        stored_id = case((slots.c.type == "object", func.json_extract(slots.c.value, "$.invocation.tool_call_id")))
    elif dialect_name == "postgresql":
        document = sql_cast(calls, JSONB)
        array = case((func.jsonb_typeof(document) == "array", document), else_=func.jsonb_build_array())
        slots = func.jsonb_array_elements(array).table_valued("value")
        stored_id = func.jsonb_extract_path_text(slots.c.value, "invocation", "tool_call_id")
    else:
        raise AuditIntegrityError("Dispatch reads require SQLite or PostgreSQL")
    return exists(select(1).select_from(slots).where(stored_id == call_id))


def require_readable_stored_tool_invocations(messages: Iterable[ChatMessageRecord], *, before: UUID | None = None) -> None:
    """Check audit invocations in ordered transcript rows, stopping at the fork target.

    The transcript read already admits ordinary visible companions. Audit
    invocations must match both canonical hashes and their stored display.
    """
    from elspeth.web.composer.stored_result import require_invocation_display

    for row in messages:
        if row.id == before:
            break
        if row.role == "tool" and (not row.tool_calls or len(row.tool_calls) != 1):
            raise AuditIntegrityError("Tool display requires one stored envelope")
        for envelope in row.tool_calls or ():
            if is_stored_tool_invocation_envelope(envelope):
                require_invocation_display(row.content, StoredToolInvocation.from_envelope(envelope))


def _verified_reference(reference: str | None, status: ComposerToolStatus) -> str | None:
    """Require the name of the admitted operation on every call that was admitted.

    A call that succeeded was admitted. Only a call refused before its
    arguments were bound, or one that never completed, has no operation.
    The private evidence of the call describes the operation this names.
    """
    if reference is not None:
        return require_admission_reference(reference)
    if status is ComposerToolStatus.SUCCESS:
        raise AuditIntegrityError("A successful tool call has no admitted operation")
    return None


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
    variants: PublicResultVariants
    admission_reference: str | None
    staged_proposal_id: str | None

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
        operation = invocation.admission
        arguments_hash = _hash(arguments_canonical)
        authority_hash = _hash(authority_arguments_canonical) if authority_arguments_canonical is not None else None
        return cls(
            admission_reference=_verified_reference(operation.reference if operation is not None else None, invocation.status),
            staged_proposal_id=invocation.staged_proposal_id,
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            arguments_canonical=arguments_canonical,
            arguments_hash=arguments_hash,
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
            authority_arguments_hash=authority_hash,
            error_category=invocation.error_category.value if invocation.error_category is not None else None,
            strict_sent=invocation.strict_sent,
            wire_conformant=invocation.wire_conformant,
            variants=public_result_variants(invocation.status, result_canonical is not None),
        )

    @classmethod
    def from_envelope(cls, envelope: object) -> StoredToolInvocation:
        """Verify the receipt. A fork keeps the original session's receipts and the references in them."""
        return _parse_fields(_invocation_fields(envelope), source="stored")

    def to_envelope(self) -> StoredToolInvocationEnvelope:
        """Serialize the current public wire shape for chat storage."""
        payload: _StoredToolInvocationWire = {
            "admission_reference": self.admission_reference,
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
        if self.staged_proposal_id is not None:
            payload["staged_proposal_id"] = self.staged_proposal_id
        if self.variants.canonical is not None:
            payload["result_variant"] = self.variants.canonical.value
        return {"_kind": "audit", "invocation": payload}


def project_tool_invocation_listing(invocation: StoredToolInvocation, rendered_result: str | None) -> ListedToolInvocationEnvelope:
    """Emit only the public listing fields from the verified record."""
    if type(invocation) is not StoredToolInvocation or (rendered_result is None) != (invocation.result_canonical is None):
        raise AuditIntegrityError("Listed tool audit differs from its stored invocation")
    fields: _ToolInvocationFields = {
        "tool_call_id": invocation.tool_call_id,
        "tool_name": invocation.tool_name,
        "arguments_canonical": invocation.arguments_canonical,
        "result_canonical": rendered_result,
        "status": invocation.status.value,
        "error_class": invocation.error_class,
        "error_message": invocation.error_message,
        "version_before": invocation.version_before,
        "version_after": invocation.version_after,
        "started_at": invocation.started_at,
        "finished_at": invocation.finished_at,
        "latency_ms": invocation.latency_ms,
        "actor": invocation.actor,
        "cache_hit": invocation.cache_hit,
        "error_category": invocation.error_category,
        "strict_sent": invocation.strict_sent,
        "wire_conformant": invocation.wire_conformant,
        "display_result_variant": invocation.display_variant.value,
    }
    if invocation.authority_arguments_canonical is not None:
        fields["authority_arguments_canonical"] = invocation.authority_arguments_canonical
    if invocation.result_variant is not None:
        fields["result_variant"] = invocation.result_variant.value
    # The detached listing keeps the hash references after the rendered fields.
    references: _ListedHashReferences = {
        "stored_arguments_hash": invocation.arguments_hash,
        "stored_result_hash": invocation.result_hash,
    }
    if invocation.authority_arguments_hash is not None:
        references["stored_authority_arguments_hash"] = invocation.authority_arguments_hash
    return {"_kind": "audit", "invocation": {**fields, **references}}


@final
@dataclass(frozen=True, slots=True)
class ListedToolInvocation:
    """Metadata from a rendered listing. Only storage can attest to the original result bytes."""

    tool_call_id: str
    tool_name: str
    status: ComposerToolStatus
    version_before: int
    database_interrupted: bool
    version_after: int | None
    started_at: str
    finished_at: str
    latency_ms: int

    @classmethod
    def from_envelope(cls, envelope: Mapping[str, JsonValue]) -> ListedToolInvocation:
        return _parse_fields(_invocation_fields(envelope), source="listed")


def _invocation_fields(envelope: object) -> Mapping[str, JsonValue]:
    """Admit the JSON or frozen envelope before interpreting its storage or listing fields."""
    if type(envelope) is not dict and type(envelope) is not MappingProxyType:
        raise AuditIntegrityError("Historical tool audit envelope is malformed")
    if not is_stored_tool_invocation_envelope(envelope):
        raise AuditIntegrityError("Historical tool audit envelope is malformed")
    if envelope.keys() != {"_kind", "invocation"}:
        raise UnexpectedInvocationFields("Historical tool audit contains unknown envelope fields")
    payload = envelope.get("invocation")
    if type(payload) is not dict and type(payload) is not MappingProxyType:
        raise AuditIntegrityError("Historical tool audit invocation is malformed")
    if "display_result_variant" not in payload:
        raise AuditIntegrityError("Stored tool invocation is missing display_result_variant")
    return payload


@overload
def _parse_fields(payload: Mapping[str, JsonValue], *, source: Literal["stored"]) -> StoredToolInvocation: ...


@overload
def _parse_fields(payload: Mapping[str, JsonValue], *, source: Literal["listed"]) -> ListedToolInvocation: ...


def _parse_fields(payload: Mapping[str, JsonValue], *, source: Literal["stored", "listed"]) -> StoredToolInvocation | ListedToolInvocation:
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

    if source == "listed":
        arguments_key, result_key, authority_key = "stored_arguments_hash", "stored_result_hash", "stored_authority_arguments_hash"
        allowed = _LISTED_FIELDS
    else:
        arguments_key, result_key, authority_key = "arguments_hash", "result_hash", "authority_arguments_hash"
        allowed = _STORED_FIELDS

    arguments = required("arguments_canonical", str)
    arguments_hash = required(arguments_key, str)
    result = nullable("result_canonical", str)
    result_hash = nullable(result_key, str)
    if not payload.keys() <= allowed:
        raise UnexpectedInvocationFields("Historical tool audit contains unknown invocation fields")
    if arguments_hash != _hash(arguments) or (result is None) != (result_hash is None):
        raise AuditIntegrityError("Historical tool audit canonical binding is invalid")
    if result is not None:
        # The listing replaces retained hints with text. Its result hash
        # still refers to the stored bytes, which are unavailable here.
        if source == "listed":
            if not is_lower_sha256_hex(result_hash):
                raise AuditIntegrityError("Listed tool audit result reference is invalid")
        elif result_hash != _hash(result):
            raise AuditIntegrityError("Historical tool audit canonical binding is invalid")

    variants = public_result_variants(status, result is not None)
    variants.require_tags(payload)

    has_authority = "authority_arguments_canonical" in payload
    if has_authority != (authority_key in payload):
        raise AuditIntegrityError("Historical tool audit authority binding is incomplete")
    authority = required("authority_arguments_canonical", str) if has_authority else None
    authority_hash = required(authority_key, str) if has_authority else None
    if authority is not None and authority_hash != _hash(authority):
        raise AuditIntegrityError("Historical tool audit authority arguments hash is malformed")
    error_category = nullable("error_category", str)
    if error_category is not None and error_category not in ToolArgumentErrorCategory:
        raise AuditIntegrityError("Historical tool audit field error_category is malformed")
    error_class = nullable("error_class", str)
    error_message = nullable("error_message", str)
    interrupted = status is ComposerToolStatus.FAILED and result is None
    actor = required("actor", str)
    cache_hit = required("cache_hit", bool)
    if interrupted and (
        (error_class, error_message) != DATABASE_FAILURE
        or (cache_hit, error_category, nullable("version_after", int)) != (False, None, None)
    ):
        raise AuditIntegrityError("Historical tool audit has an invalid stored result variant for a database interruption")
    strict_sent = nullable("strict_sent", bool)
    wire_conformant = nullable("wire_conformant", bool)
    if source == "listed":
        return ListedToolInvocation(
            database_interrupted=interrupted,
            tool_call_id=required("tool_call_id", str),
            tool_name=required("tool_name", str),
            status=status,
            version_before=required("version_before", int),
            version_after=nullable("version_after", int),
            started_at=required("started_at", str),
            finished_at=required("finished_at", str),
            latency_ms=required("latency_ms", int),
        )
    admission_reference = _verified_reference(nullable("admission_reference", str), status)
    staged_proposal_id = required("staged_proposal_id", str) if "staged_proposal_id" in payload else None
    require_staged_proposal(staged_proposal_id, status)
    return StoredToolInvocation(
        admission_reference=admission_reference,
        staged_proposal_id=staged_proposal_id,
        tool_call_id=required("tool_call_id", str),
        tool_name=required("tool_name", str),
        arguments_canonical=arguments,
        arguments_hash=arguments_hash,
        result_canonical=result,
        result_hash=result_hash,
        status=status,
        error_class=error_class,
        error_message=error_message,
        version_before=required("version_before", int),
        version_after=nullable("version_after", int),
        started_at=required("started_at", str),
        finished_at=required("finished_at", str),
        latency_ms=required("latency_ms", int),
        actor=actor,
        cache_hit=cache_hit,
        authority_arguments_canonical=authority,
        authority_arguments_hash=authority_hash,
        error_category=error_category,
        strict_sent=strict_sent,
        wire_conformant=wire_conformant,
        variants=variants,
    )
