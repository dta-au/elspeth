"""Exact field-change and declaration evidence, accounted outside ordinary diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Never, get_args

from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY, find_credential_material
from elspeth.contracts.errors import TransformEvidenceViolation
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract

FieldChangeKey = Literal["fields_added", "fields_modified", "fields_removed"]
type _ErrorKind = Literal["missing_field", "field_collision"]
type FieldAuthority = PipelineRow | SchemaContract | frozenset[str]


def _invalid_fields() -> Never:
    try:
        raise TransformEvidenceViolation("Invalid complete field evidence") from None
    except TransformEvidenceViolation as refusal:
        refusal.__context__ = None
        raise


def _require_names(values: tuple[str, ...] | frozenset[str], container: type) -> None:
    if type(values) is not container or any(type(value) is not str for value in values):
        _invalid_fields()


def _key_bytes(key: object) -> int:
    if type(key) is not str or key not in get_args(FieldChangeKey):
        raise ValueError
    return len(canonical_json(key).encode("utf-8"))


def _applicable_names(authority: FieldAuthority) -> frozenset[str]:
    if type(authority) is PipelineRow:
        # Row membership resolves original header aliases. Iteration gives
        # only the actual normalized keys, including observed extra fields.
        fields = tuple(authority)
    elif type(authority) is SchemaContract:
        if any(type(field) is not FieldContract for field in authority.fields):
            raise ValueError
        fields = tuple(field.normalized_name for field in authority.fields)
    elif type(authority) is frozenset:
        fields = tuple(authority)
    else:
        raise ValueError
    if any(type(name) is not str for name in fields):
        raise ValueError
    return frozenset(fields)


def _require_sequence(names: object, expected: tuple[str, ...]) -> None:
    if type(names) is not list or len(names) != len(expected):
        raise ValueError
    for name, target in zip(names, expected, strict=True):
        if type(name) is not str or type(target) is not str or name != target:
            raise ValueError


def _checked_array(expected: tuple[str, ...]) -> str:
    for name in expected:
        # Scan identifiers as values. A column named "password" is valid,
        # but substituting a redaction marker for a name would lose identity.
        if (
            len(name) > DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_string_bytes
            or find_credential_material(name, purpose="conservative") is not None
        ):
            raise ValueError
    return canonical_json(expected)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class CompleteFields:
    """Bind a field list to an independently derived change sequence and its field authority.

    Supply the producer's expected order and multiplicity from the actual
    operation, never from the submitted list. The authority is the applicable
    row, schema, or declared field set. A conversion can touch one name twice.

    The byte increment includes the key, colon, array and one comma when added
    to a nonempty verdict. For errors, derive the exact names with missing()
    or collisions() before creating the reason. The writer rechecks the
    category and every name before assembly.
    """

    key: FieldChangeKey | Literal["fields"]
    category: _ErrorKind | None
    names: tuple[str, ...]
    array_json: str
    additional_bytes: int

    def __init__(self, key: FieldChangeKey, names: object, *, expected: tuple[str, ...], authority: FieldAuthority) -> None:
        try:
            key_size = _key_bytes(key)
            if type(expected) is not tuple:
                raise ValueError
            _require_sequence(names, expected)
            if not _applicable_names(authority).issuperset(expected):
                raise ValueError
            text = _checked_array(expected)
            size = key_size + len(text.encode("utf-8")) + 2
        except Exception:
            _invalid_fields()
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "category", None)
        object.__setattr__(self, "names", expected)
        object.__setattr__(self, "array_json", text)
        object.__setattr__(self, "additional_bytes", size)

    @classmethod
    def missing(cls, *, declared: tuple[str, ...], available: frozenset[str]) -> CompleteFields | None:
        """Preserve declaration order, using the record's normalized keys before sampling."""
        return cls._error("missing_field", declared, available)

    @classmethod
    def collisions(cls, *, declared: frozenset[str], available: frozenset[str]) -> CompleteFields | None:
        """Report all declared output names already present on the input row."""
        return cls._error("field_collision", declared, available)

    @classmethod
    def _error(cls, category: _ErrorKind, declared: tuple[str, ...] | frozenset[str], available: frozenset[str]) -> CompleteFields | None:
        _require_names(available, frozenset)
        if category == "missing_field" and type(declared) is tuple:
            _require_names(declared, tuple)
            if len(frozenset(declared)) != len(declared):
                _invalid_fields()
            names = tuple(name for name in declared if name not in available)
        elif category == "field_collision" and type(declared) is frozenset:
            _require_names(declared, frozenset)
            names = tuple(sorted(declared & available))
        else:
            _invalid_fields()
        if not names:
            return None
        try:
            text = _checked_array(names)
            size = len(b',"fields":') + len(text.encode("utf-8"))
        except Exception:
            _invalid_fields()
        result = cls.__new__(cls)
        object.__setattr__(result, "key", "fields")
        object.__setattr__(result, "category", category)
        object.__setattr__(result, "names", names)
        object.__setattr__(result, "array_json", text)
        object.__setattr__(result, "additional_bytes", size)
        return result


def require_complete_error_fields(reason: object, proof: object) -> CompleteFields:
    """Recheck the mutable reason immediately before recording any part of it."""
    try:
        if (
            type(proof) is not CompleteFields
            or proof.key != "fields"
            or type(reason) is not dict
            or any(type(key) is not str for key in reason)
        ):
            raise ValueError
        category = reason["reason"]
        if type(category) is not str or category != proof.category:
            raise ValueError
        _require_sequence(reason["fields"], proof.names)
        return proof
    except Exception:
        _invalid_fields()
