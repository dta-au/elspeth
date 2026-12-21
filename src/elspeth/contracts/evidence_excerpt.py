"""Limits for ordinary diagnostics. Never apply the excerpts to data or routing identities."""

from __future__ import annotations

from decimal import Decimal
from types import MappingProxyType
from typing import Final, TypedDict

from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT, scrub_text_for_audit
from elspeth.contracts.type_normalization import CONTRACT_TYPE_MAP

# One ordinary diagnostic (a transform's success or error reason) and, separately,
# its context. Complete records have their own checks and do not count here.
MAX_EVIDENCE_BYTES: Final = 1 << 20
_MAX_CHARACTERS: Final = 200
# Each scalar takes at most six bytes (an escaped control) plus the enclosing quotes.
MAX_EXCERPT_BYTES: Final = 6 * _MAX_CHARACTERS + 2
_LABELS: Final = (
    *CONTRACT_TYPE_MAP.items(),
    ("list", list),
    ("dict", dict),
    ("tuple", tuple),
    ("bytes", bytes),
    ("mappingproxy", MappingProxyType),
    ("Decimal", Decimal),
)


class ValueDescription(TypedDict):
    """A diagnostic label and location, with no copy of the offending value."""

    field: str
    expected: str
    found_type: str
    row_index: int | None


class EvidenceFields(TypedDict):
    """An ordered diagnostic sample. Labels can repeat after scrubbing."""

    fields: list[str]
    fields_count: int
    fields_omitted: int


def _nonnegative_integer(value: int, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a nonnegative canonical integer")
    try:
        canonical_json(value)
    except ValueError:
        raise ValueError(f"{name} exceeds the canonical integer range") from None
    return value


def evidence_count(value: int) -> int:
    """Validate an internal count without coercion or saturation."""
    return _nonnegative_integer(value, "count")


def evidence_index(value: int) -> int:
    """Validate a zero-based diagnostic position."""
    return _nonnegative_integer(value, "row_index")


def evidence_field(field: str) -> str:
    """Return a diagnostic label only. Never use it to look up a field."""
    if type(field) is str and len(field) <= _MAX_CHARACTERS and field.isprintable() and field.strip():
        return scrub_text_for_audit(field)
    return "<invalid-field>"


def evidence_fields(fields: list[str] | tuple[str, ...]) -> EvidenceFields:
    """Keep the first labels that fit one scrubber width and one string byte budget.

    Charge the entire returned record, including both counts. Stop at the first
    omission to preserve positions even if a shorter later label would fit.
    """
    if type(fields) is not list and type(fields) is not tuple:
        raise TypeError("evidence_fields requires a plain list or tuple")
    policy = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
    count = evidence_count(len(fields))
    sample: EvidenceFields = {"fields": [], "fields_count": count, "fields_omitted": 0}
    # Exclude the placeholder zero. Charge the current omission count on each
    # step so a change in digit width cannot discard a label that fits exactly.
    size = len(canonical_json(sample).encode()) - 1
    for index, field in enumerate(fields[: policy.max_width]):
        label = evidence_field(field)
        size += len(canonical_json(label).encode()) + (1 if index else 0)
        if size + len(str(count - index - 1)) > policy.max_string_bytes:
            break
        sample["fields"].append(label)
    sample["fields_omitted"] = evidence_count(count - len(sample["fields"]))
    return sample


def excerpt_text(value: str) -> str:
    """Scrub before cutting so a credential crossing the cut cannot leave a prefix.

    Withhold unscannable text rather than classifying only the visible portion.
    Recheck a cut prefix because truncation can also create a new token boundary.
    """
    if type(value) is not str:
        raise TypeError("excerpt_text requires a plain str")
    limit = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_string_bytes
    if len(value) > limit:
        return REDACTED_SECRET_TEXT
    try:
        if len(value.encode("utf-8")) > limit:
            return REDACTED_SECRET_TEXT
    except UnicodeEncodeError:
        return "<invalid-text>"
    clean = scrub_text_for_audit(value)
    if len(clean) <= _MAX_CHARACTERS:
        return clean
    return scrub_text_for_audit(clean[:_MAX_CHARACTERS])


def _type_label(candidate: type) -> str:
    # Class lookups, hashing and equality can all invoke an external metaclass.
    for label, known in _LABELS:
        if candidate is known:
            return label
    return "other"


def evidence_type(value: object) -> str:
    """Name a known type without asking the value or metaclass to identify it."""
    return _type_label(type(value))


def evidence_type_name(name: str) -> str:
    """Restrict an already-rendered type diagnostic to the same vocabulary."""
    if type(name) is str and any(name == label for label, _ in _LABELS):
        return name
    return "other"


def describe_value(field: str, expected: type, value: object, row_index: int | None = None) -> ValueDescription:
    """Describe a type mismatch without inspecting the value or truncating a field name.

    The optional index belongs to the producer. Refuse unusable locations rather
    than losing the distinction between a bad index and an unindexed diagnostic.
    """
    return {
        "field": evidence_field(field),
        "expected": _type_label(expected),
        "found_type": evidence_type(value),
        "row_index": evidence_index(row_index) if row_index is not None else None,
    }
