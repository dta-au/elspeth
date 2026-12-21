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
from typing import Any, cast

import elspeth.contracts.errors as contract_errors
from elspeth.contracts import NonCanonicalMetadata
from elspeth.contracts.errors import AuditIntegrityError, RecordedReason, TransformErrorCategory, TransformErrorReason
from elspeth.contracts.evidence_fields_complete import CompleteFields
from elspeth.contracts.hashing import repr_hash
from elspeth.contracts.recorded_error import (
    EVIDENCE_DIAGNOSTICS,
    RESERVED_ENVELOPE_KEYS,
    TRANSFORM_CATEGORIES,
    WITHHELD_DIAGNOSTIC,
    InvalidRecordedSyntaxError,
    ReasonView,
    decode_recorded_json,
    envelope_diagnostic,
    read_node_error,
    read_transform_verdict,
)
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.data_flow.transform_evidence import complete_error_json, has_base, scrub_transform_evidence

__all__ = [
    "InvalidRecordedSyntaxError",
    "canonical_or_recorded_error_details_json",
    "canonical_or_recorded_hash",
    "canonical_or_recorded_json",
    "canonical_or_recorded_repr_payload",
    "decode_recorded_json",
    "envelope_diagnostic",
    "read_node_error",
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
        if name in RESERVED_ENVELOPE_KEYS:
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
        diagnostic = next((message for kind, message in EVIDENCE_DIAGNOSTICS.items() if type(exc) is kind), WITHHELD_DIAGNOSTIC)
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
    if value not in TRANSFORM_CATEGORIES:
        raise AuditIntegrityError(f"Invalid TransformErrorCategory '{value}' at Tier 1 write boundary")


def record_transform_reason(reason: TransformErrorReason, *, complete_fields: CompleteFields | None = None) -> RecordedReason:
    """Validate, scrub and render once, before any part of the verdict is stored."""
    if complete_fields is not None:
        return RecordedReason(complete_error_json(reason, complete_fields))
    return RecordedReason(canonical_or_recorded_error_details_json(reason))


def restore_recorded_reason(text: str) -> RecordedReason:
    """Restore a durable verdict without passing it back through the recorder."""
    read_transform_verdict(text)
    return RecordedReason(text)


def recorded_text(recorded: RecordedReason, reason: object) -> str:
    """Reject independent inputs at a write boundary without inspecting row values."""
    if type(recorded) is not RecordedReason or type(reason) is not ReasonView:
        raise AuditIntegrityError("Recorded transform reason does not match the supplied reason")
    text = recorded.text
    read_transform_verdict(text)
    if type(reason.text) is not str or reason.text != text:
        raise AuditIntegrityError("Recorded transform reason does not match the supplied reason")
    return text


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
