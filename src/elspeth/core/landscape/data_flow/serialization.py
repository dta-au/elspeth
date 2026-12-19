"""Tier-3 coerce-and-record audit serialization (split from ``DataFlowRepository``).

External-origin data (source/quarantined rows, transform payloads, transform
error details) may legitimately contain NaN/Infinity or otherwise
non-canonical values that the canonical serializers reject. These helpers are
the sanctioned coerce-and-record boundary: canonical output when possible, an
explicit recorded fallback otherwise — the absence of a canonical value is
recorded as a distinct representation, never fabricated and never silently
swallowed.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any, cast, get_args

import rfc8785
from pydantic import JsonValue

import elspeth.contracts.errors as contract_errors
from elspeth.contracts import NonCanonicalMetadata
from elspeth.contracts.errors import AuditIntegrityError, RecordedReason, TransformErrorCategory, TransformErrorReason
from elspeth.contracts.freeze import deep_freeze
from elspeth.contracts.hashing import canonical_json_loads, repr_hash
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.data_flow.transform_evidence import (
    EvidenceBudgetExceeded,
    EvidenceKeyCollision,
    has_base,
    scrub_transform_evidence,
)

__all__ = [
    "canonical_or_recorded_error_details_json",
    "canonical_or_recorded_hash",
    "canonical_or_recorded_json",
    "canonical_or_recorded_repr_payload",
    "decode_recorded_json",
    "envelope_diagnostic",
    "read_transform_verdict",
    "record_transform_reason",
    "recorded_text",
    "restore_recorded_reason",
]


def canonical_or_recorded_hash(data: Any) -> str:
    """Hash external row data, recording a non-canonical fallback on failure.

    Tier-3 boundary. ``data`` is external-origin (a source/quarantined row or
    transform-result payload) that may legitimately contain NaN/Infinity or
    otherwise non-canonical values which ``stable_hash`` rejects. This is the
    sanctioned coerce-and-record boundary: we return the canonical hash when
    possible, and otherwise return an explicit ``repr_hash`` fallback. The
    absence of a canonical hash is recorded as a distinct (repr-based) value,
    never fabricated and never silently swallowed.
    """
    try:
        return stable_hash(data)
    except (ValueError, TypeError):
        # Non-canonical external data: return the explicit repr-based fallback
        # so the audit row still records what we received.
        return repr_hash(data)


def canonical_or_recorded_json(data: Any) -> str:
    """Serialize external row data, recording a non-canonical fallback on failure.

    Tier-3 boundary companion to :func:`canonical_or_recorded_hash`. Returns
    canonical JSON when ``data`` is canonicalizable, otherwise returns an
    explicit :class:`NonCanonicalMetadata` envelope (repr + type + error)
    serialized as JSON. The failure is recorded as structured metadata in the
    audit trail, not discarded.
    """
    try:
        return canonical_json(data)
    except (ValueError, TypeError) as exc:
        # Non-canonical external data: return an explicit structured envelope
        # capturing what we saw (repr, type, serialization error).
        return json.dumps(NonCanonicalMetadata.from_error(data, exc).to_dict(), allow_nan=False)


_DIAGNOSTICS = {
    EvidenceBudgetExceeded: "EvidenceBudgetExceeded: detail withheld",
    EvidenceKeyCollision: "EvidenceKeyCollision: detail withheld",
    rfc8785.IntegerDomainError: "IntegerDomainError: integer outside JSON range",
    rfc8785.FloatDomainError: "FloatDomainError: number outside JSON range",
    rfc8785.CanonicalizationError: "CanonicalizationError: unsupported JSON value",
    ValueError: "ValueError: value outside JSON range",
    TypeError: "TypeError: unsupported JSON type",
}
_WITHHELD = "SerializationError: detail withheld"
_EARLIER_RELEASE_VERDICT_MESSAGE = (
    "The recorded transform verdict uses the fallback format of an earlier release (with 'repr'). "
    "This release cannot resume the run. Rerun the pipeline from its source."
)
_CATEGORIES = frozenset(get_args(TransformErrorCategory))
_ENVELOPE_KEYS = frozenset({"__non_canonical__", "serialization_error", "representation", "repr"})
type _RecordedObject = dict[str, JsonValue]
type _FrozenValue = None | str | int | float | bool | tuple[_FrozenValue, ...] | Mapping[str, _FrozenValue]


def _root_category(reason: Any) -> TransformErrorCategory:
    """Scan even over-wide roots before any lossy operation on evidence."""
    if not has_base(reason, dict):
        raise AuditIntegrityError("Invalid transform error root")
    found = False
    category = None
    for key, value in dict.items(reason):
        if not has_base(key, str):
            continue  # The owned traversal rejects non-string evidence keys.
        name = str.__str__(key)
        if name in _ENVELOPE_KEYS:
            raise AuditIntegrityError("Reserved transform envelope field")
        if name == "reason":
            if found:
                raise AuditIntegrityError("Ambiguous transform category")
            category = value
            found = True
    _require_category(category)
    return cast(TransformErrorCategory, category)


def canonical_or_recorded_error_details_json(error_details: TransformErrorReason) -> str:
    """Keep the category outside the scrubber and record value failures explicitly."""
    category = _root_category(error_details)
    try:
        evidence = scrub_transform_evidence(error_details)
        evidence["reason"] = category
        return canonical_json(evidence)
    except contract_errors.TIER_1_ERRORS:
        raise
    except Exception as exc:
        # Tier 3. Even building an exception message or repr can fail, and
        # either can contain row content. Only constants cross this boundary.
        diagnostic = next((message for kind, message in _DIAGNOSTICS.items() if type(exc) is kind), _WITHHELD)
        return json.dumps(
            {
                "__non_canonical__": True,
                "representation": "unavailable",
                "serialization_error": diagnostic,
                "reason": category,
            },
            allow_nan=False,
        )


def _require_category(value: object) -> None:
    if type(value) is not str:
        raise AuditIntegrityError("Invalid TransformErrorCategory at Tier 1 write boundary")
    if value not in _CATEGORIES:
        raise AuditIntegrityError(f"Invalid TransformErrorCategory '{value}' at Tier 1 write boundary")


@dataclass(frozen=True, eq=False, repr=False)
class _ReasonView(Mapping[str, _FrozenValue]):
    """A read-only projection detached from both the original and the carrier.

    The text also binds writer arguments without comparing plugin values.
    A writer can validate the single text without materializing a second tree.
    """

    text: str

    @cached_property
    def _fields(self) -> Mapping[str, _FrozenValue]:
        # Only the plugin-facing view needs to materialize this tree. Writers
        # compare the text and never trigger an additional decode here.
        return cast(Mapping[str, _FrozenValue], deep_freeze(read_transform_verdict(self.text)))

    def __getitem__(self, key: str) -> _FrozenValue:
        return self._fields[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._fields)

    def __len__(self) -> int:
        return len(self._fields)


class _RecordedReason(RecordedReason):
    __slots__ = ()

    @property
    def reason(self) -> TransformErrorReason:
        return cast(TransformErrorReason, _ReasonView(self.text))


def record_transform_reason(reason: TransformErrorReason) -> RecordedReason:
    """Validate, scrub and render once, before any part of the verdict is stored."""
    return _RecordedReason(canonical_or_recorded_error_details_json(reason))


def restore_recorded_reason(text: str) -> RecordedReason:
    """Restore a durable verdict without passing it back through the recorder."""
    read_transform_verdict(text)
    return _RecordedReason(text)


def _known_category(value: object) -> bool:
    return type(value) is str and value in _CATEGORIES


def recorded_text(recorded: RecordedReason, reason: object) -> str:
    """Reject independent inputs at a write boundary without inspecting row values."""
    if type(recorded) is not _RecordedReason or type(reason) is not _ReasonView:
        raise AuditIntegrityError("Recorded transform reason does not match the supplied reason")
    text = recorded.text
    read_transform_verdict(text)
    if type(reason.text) is not str or reason.text != text:
        raise AuditIntegrityError("Recorded transform reason does not match the supplied reason")
    return text


def envelope_diagnostic(details: object) -> str | None:
    """Validate a reserved transform envelope and return only engine-authored display text."""
    if not isinstance(details, dict) or _ENVELOPE_KEYS.isdisjoint(details):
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
    if diagnostic != _WITHHELD and diagnostic not in _DIAGNOSTICS.values():
        raise invalid
    return diagnostic


def _unique_fields(pairs: list[tuple[str, Any]]) -> Any:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise AuditIntegrityError("Duplicate recorded error field")
    return result


def _check_unicode(value: Any) -> None:
    # JSON escapes can hide lone surrogates even in ASCII source text.
    if type(value) is str:
        value.encode("utf-8")
    elif type(value) is list:
        for item in value:
            _check_unicode(item)
    elif type(value) is dict:
        for key, item in value.items():
            key.encode("utf-8")
            _check_unicode(item)


def decode_recorded_json(value: object) -> _RecordedObject:
    """Decode one persisted object. Never chain a parser exception carrying its input."""
    if type(value) is str:
        try:
            details = canonical_json_loads(value, object_pairs_hook=_unique_fields)
            if type(details) is dict:
                _check_unicode(details)
                return details
        except (ValueError, OverflowError, RecursionError):
            # Raise outside the handler so the parser's document is not retained.
            pass
    raise AuditIntegrityError("Invalid recorded error JSON")


def _check_verdict(details: _RecordedObject) -> None:
    if "repr" in details:
        raise contract_errors.EarlierReleaseTransformVerdictError(_EARLIER_RELEASE_VERDICT_MESSAGE)
    if "reason" not in details or not _known_category(details["reason"]):
        raise AuditIntegrityError("Invalid recorded transform verdict")
    # With the required category and no repr, only the current four-field
    # envelope or an ordinary verdict without reserved fields can pass.
    envelope_diagnostic(details)


def read_transform_verdict(value: object) -> _RecordedObject:
    """Require a current transform verdict with its closed discriminator."""
    details = decode_recorded_json(value)
    _check_verdict(details)
    return details


def canonical_or_recorded_repr_payload(data: Any) -> str:
    """Serialize a quarantined payload, recording a repr sentinel on failure.

    Tier-3 boundary for the payload store. ``data`` is quarantined external
    data that may contain non-canonical values. Returns canonical JSON when
    possible, otherwise an explicit ``{"_repr": repr(data)}`` sentinel that
    the query repository recognizes on read-back — the absence of a canonical
    payload is recorded, never fabricated or swallowed.
    """
    try:
        return canonical_json(data)
    except (ValueError, TypeError):
        return json.dumps({"_repr": repr(data)}, allow_nan=False)
