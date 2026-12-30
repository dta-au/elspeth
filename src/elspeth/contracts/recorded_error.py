"""Shared grammar and immutable projection for recorded audit errors.

Landscape owns the evidence traversal and the stored bytes. Contracts and
readers validate those same bytes without re-scrubbing an already recorded
verdict or depending on a database.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, NotRequired, Self, TypedDict, TypeGuard, cast, get_args

import rfc8785
from pydantic import AfterValidator, Field, JsonValue, TypeAdapter, ValidationError, with_config

from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT, scrub_credential_material
from elspeth.contracts.errors import AuditIntegrityError, RecordedReason, TransformErrorCategory
from elspeth.contracts.freeze import deep_freeze
from elspeth.contracts.hashing import _parse_canonical_integer_literal, canonical_json, canonical_json_loads
from elspeth.contracts.json_parser import check_json_recursion_limit
from elspeth.contracts.secret_scrub import scrub_payload_for_audit

_MAX_MARKER_PATH_LENGTH = 1024


class EvidenceBudgetExceeded(ValueError):
    """A value passed the node limit, or the key names of a reason pass the byte limit alone."""


class EvidenceKeyCollision(ValueError):
    """Credential redaction merged distinct keys in an evidence mapping."""


@dataclass(frozen=True)
class EvidenceMarker:
    limit: str
    path: tuple[str | int | None, ...]

    def render(self) -> dict[str, str | None]:
        parts: list[str] = []
        for segment in self.path:
            if segment is None:
                # Set members have no stable index after redaction and sorting.
                break
            if isinstance(segment, str):
                # Use the same key classification as the evidence mapping.
                scrubbed = scrub_credential_material({segment: None})
                key = next(iter(scrubbed)) if type(scrubbed) is dict else REDACTED_CREDENTIAL_TEXT
                escaped = key.replace("~", "~0").replace("/", "~1")
                parts.append(f"/{escaped}")
            else:
                parts.append(f"/{segment}")
        pointer = "".join(parts)
        # Scrub the complete pointer as text outside the evidence limits.
        return scrub_payload_for_audit(
            {"__evidence_redacted__": self.limit, "path": pointer if len(pointer) <= _MAX_MARKER_PATH_LENGTH else None}
        )


EVIDENCE_DIAGNOSTICS = {
    EvidenceBudgetExceeded: "EvidenceBudgetExceeded: detail withheld",
    EvidenceKeyCollision: "EvidenceKeyCollision: detail withheld",
    rfc8785.IntegerDomainError: "IntegerDomainError: integer outside JSON range",
    rfc8785.FloatDomainError: "FloatDomainError: number outside JSON range",
    rfc8785.CanonicalizationError: "CanonicalizationError: unsupported JSON value",
    ValueError: "ValueError: value outside JSON range",
    TypeError: "TypeError: unsupported JSON type",
}
WITHHELD_DIAGNOSTIC = "SerializationError: detail withheld"
TRANSFORM_CATEGORIES = frozenset(get_args(TransformErrorCategory))
RESERVED_ENVELOPE_KEYS = frozenset({"__non_canonical__", "serialization_error", "representation", "repr"})
type _RecordedObject = dict[str, JsonValue]
type _FrozenValue = None | str | int | float | bool | tuple[_FrozenValue, ...] | Mapping[str, _FrozenValue]


def _known_category(value: object) -> bool:
    return type(value) is str and value in TRANSFORM_CATEGORIES


def envelope_diagnostic(details: object) -> str | None:
    """Validate a reserved transform envelope and return only engine-authored display text."""
    if not isinstance(details, dict) or RESERVED_ENVELOPE_KEYS.isdisjoint(details):
        return None
    invalid = AuditIntegrityError("Malformed non-canonical transform error envelope")
    if "__non_canonical__" not in details or details["__non_canonical__"] is not True or "serialization_error" not in details:
        raise invalid
    diagnostic = details["serialization_error"]
    if type(diagnostic) is not str or not diagnostic.strip():
        raise invalid
    if "reason" in details and not _known_category(details["reason"]):
        raise invalid
    fields = details.keys() - {"reason"}
    if fields != {"__non_canonical__", "representation", "serialization_error"} or details["representation"] != "unavailable":
        raise invalid
    if diagnostic != WITHHELD_DIAGNOSTIC and diagnostic not in EVIDENCE_DIAGNOSTICS.values():
        raise invalid
    return diagnostic


def _unique_fields(pairs: list[tuple[str, Any]]) -> Any:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise AuditIntegrityError("Duplicate recorded error field")
    return result


def _check_marker(value: _RecordedObject, path: tuple[str | int, ...]) -> None:
    fields = {"__evidence_redacted__", "path"}
    if not path:
        fields.add("reason")
    limit = value["__evidence_redacted__"]
    allowed = ("width", "depth", "budget") if path else ("width",)
    if value.keys() != fields or type(limit) is not str or limit not in allowed:
        raise AuditIntegrityError("Invalid transform evidence marker")
    # Arrays also encode sorted sets. The writer stops at the containing set
    # because its members had no stable index before redaction and ordering.
    if value["path"] == EvidenceMarker(limit, path).render()["path"]:
        return
    for index, segment in enumerate(path):
        if type(segment) is int and value["path"] == EvidenceMarker(limit, path[:index]).render()["path"]:
            return
    raise AuditIntegrityError("Invalid transform evidence marker path")


def _check_recorded_tree(value: Any, path: tuple[str | int, ...] | None) -> None:
    # JSON escapes can hide lone surrogates even in ASCII source text.
    if type(value) is str:
        value.encode("utf-8")
    elif type(value) is list:
        for index, item in enumerate(value):
            _check_recorded_tree(item, None if path is None else (*path, index))
    elif type(value) is dict:
        if path is not None and "__evidence_redacted__" in value:
            _check_marker(value, path)
        for key, item in value.items():
            key.encode("utf-8")
            _check_recorded_tree(item, None if path is None else (*path, key))


def _verdict_integer(literal: str) -> int | float:
    if literal == "-0":
        raise ValueError("Noncanonical transform integer")
    return _parse_canonical_integer_literal(literal)


def _verdict_float(literal: str) -> float:
    number = float(literal)
    if canonical_json(number) != literal:
        raise ValueError("Noncanonical transform number")
    return number


class InvalidRecordedSyntaxError(AuditIntegrityError):
    """Malformed JSON text, distinct from a rejected decoded verdict."""


# Success metadata and transform verdicts both come from the canonical writer.
# Reuse the decoder, including its duplicate-key and exact-number rules, across
# the many completions in a single diagnostics page.
_COMPLETION_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_fields,
    parse_int=_verdict_integer,
    parse_float=_verdict_float,
    parse_constant=_verdict_float,
)


def _decode_recorded_json(value: object, *, transform_verdict: bool, success: bool = False) -> _RecordedObject:
    """Decode one persisted object. Never chain a parser exception carrying its input."""
    refusal = AuditIntegrityError
    if type(value) is str:
        try:
            check_json_recursion_limit(value)
            if transform_verdict or success:
                # Check the spelling of numeric tokens before rounding loses
                # evidence. The fallback envelope has its own JSON layout.
                details = _COMPLETION_DECODER.decode(value)
            else:
                details = canonical_json_loads(value, object_pairs_hook=_unique_fields)
            if type(details) is dict:
                if transform_verdict:
                    _check_recorded_tree(details, ())
                elif "\\u" in value:
                    _check_recorded_tree(details, None)
                elif not value.isascii():
                    # With no Unicode escapes, lone surrogates can only be
                    # literal. Check the text once instead of walking the tree.
                    value.encode("utf-8")
                return details
        except json.JSONDecodeError:
            if not transform_verdict:
                refusal = InvalidRecordedSyntaxError
        except (ValueError, OverflowError, RecursionError):
            # Raise outside the handler so the parser's document is not retained.
            pass
    raise refusal("Invalid recorded error JSON")


def decode_recorded_json(value: object, *, success: bool = False) -> _RecordedObject:
    """Decode one stored object for admission by its record schema.

    The count's nonnegative domain is not expressed by its int annotation.
    """
    details = _decode_recorded_json(value, transform_verdict=False, success=success)
    if success and "queries_completed" in details:
        count = details["queries_completed"]
        if type(count) is int and count < 0:
            raise AuditIntegrityError("Recorded query count cannot be negative")
    return details


def read_node_error(value: object) -> _RecordedObject:
    """Read execution, barrier and transform failures from the shared column.

    Only transform writers use a top-level reason or reserved evidence keys.
    Re-read that original text with the verdict grammar, before numeric spelling
    is lost. An ExecutionError's nested context belongs to its own producer.
    """
    details = decode_recorded_json(value)
    if "reason" in details or "__evidence_redacted__" in details or not RESERVED_ENVELOPE_KEYS.isdisjoint(details):
        return read_transform_verdict(value)
    return details


def read_transform_verdict(value: object) -> _RecordedObject:
    """Require a current transform verdict with its closed discriminator."""
    details = _decode_recorded_json(value, transform_verdict=True)
    envelope_diagnostic(details)
    if "reason" not in details or not _known_category(details["reason"]):
        raise AuditIntegrityError("Invalid recorded transform verdict")
    return details


type _NonEmpty = Annotated[str, Field(min_length=1)]


def _context_object(value: JsonValue) -> JsonValue:
    # Only the producer knows these keys. Context cannot supply an exception.
    if type(value) is not dict:
        raise ValueError("Execution context must be a JSON object")
    return value


class RecordedExecutionError(TypedDict):
    """The serialized fields of ExecutionError, without re-scrubbing its text."""

    exception: _NonEmpty
    type: _NonEmpty
    traceback: NotRequired[str]
    phase: NotRequired[str]
    context: NotRequired[Annotated[JsonValue, AfterValidator(_context_object)]]


class RecordedRowUnionError(TypedDict):
    failure_reason: _NonEmpty
    expected_branches: Annotated[list[str], Field(min_length=1)]
    branches_arrived: list[str]
    timeout_ms: NotRequired[Annotated[int, Field(ge=0)]]


class RecordedCoalesceError(RecordedRowUnionError):
    merge_policy: _NonEmpty
    select_branch: NotRequired[str]
    member_disposition: NotRequired[_NonEmpty]


class RecordedOmission(TypedDict):
    __evidence_redacted__: str
    path: str | None


@with_config(extra="allow")
class RecordedTransformError(TypedDict):
    """Only the discriminator is universal. The recorded evidence can include
    structured omission markers in place of any plugin detail.
    """

    reason: TransformErrorCategory
    status_code: NotRequired[int | RecordedOmission]
    http_status: NotRequired[int | RecordedOmission]
    error_type: NotRequired[str | RecordedOmission]
    code: NotRequired[str | RecordedOmission]
    cause: NotRequired[str | RecordedOmission]


type RecordedNodeError = RecordedExecutionError | RecordedRowUnionError | RecordedCoalesceError | RecordedTransformError
_EXECUTION = TypeAdapter(RecordedExecutionError)
_UNION = TypeAdapter(RecordedRowUnionError)
_COALESCE = TypeAdapter(RecordedCoalesceError)
_TRANSFORM = TypeAdapter(RecordedTransformError)


def is_recorded_transform(details: RecordedNodeError) -> TypeGuard[RecordedTransformError]:
    return "reason" in details


def is_recorded_execution(details: RecordedNodeError) -> TypeGuard[RecordedExecutionError]:
    return "reason" not in details and "exception" in details


def node_error_variant(details: object) -> RecordedNodeError:
    """Complete the typed read of the object decoded by read_node_error."""
    if type(details) is not dict:
        raise AuditIntegrityError("Expected an object for a recorded node failure")
    try:
        if "reason" in details:
            # The verdict reader checked marker paths. Keep plugin-specific
            # evidence alongside the named fields for the operator.
            return _TRANSFORM.validate_python(details, strict=True)
        if "merge_policy" in details:
            return _COALESCE.validate_python(details, strict=True, extra="forbid")
        if "failure_reason" in details:
            return _UNION.validate_python(details, strict=True, extra="forbid")
        return _EXECUTION.validate_python(details, strict=True, extra="forbid")
    except ValidationError:
        raise AuditIntegrityError("Invalid recorded node failure") from None


def checked_verdict(recorded: RecordedReason) -> _RecordedObject:
    """Check the owner before touching a message or materializing its projection."""
    if type(recorded) is not RecordedReason:
        raise AuditIntegrityError("Expected an owned recorded transform reason")
    return read_transform_verdict(recorded.text)


class _ProjectionCache:
    """One slot for a projection derived from a view's text.

    It is not a field of the view, so a copy or pickle carries the text alone. It
    needs a slot, because an instance dictionary would let a caller replace it.
    """

    __slots__ = ("_projection",)
    _projection: Mapping[str, _FrozenValue] | None

    def __new__(cls, *_args: object, **_kwargs: object) -> Self:
        view = super().__new__(cls)
        object.__setattr__(view, "_projection", None)
        return view


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class ReasonView(_ProjectionCache, Mapping[str, _FrozenValue]):
    """Lazy, detached projection. Writers can bind the text without decoding twice."""

    text: str

    @property
    def _fields(self) -> Mapping[str, _FrozenValue]:
        fields = self._projection
        if fields is None:
            fields = cast(Mapping[str, _FrozenValue], deep_freeze(read_transform_verdict(self.text)))
            object.__setattr__(self, "_projection", fields)
        return fields

    def __getitem__(self, key: str) -> _FrozenValue:
        return self._fields[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._fields)

    def __len__(self) -> int:
        return len(self._fields)
