"""Complete missing or colliding field names, accounted outside ordinary diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Never

from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY, find_credential_material
from elspeth.contracts.errors import TransformEvidenceViolation


def _invalid_fields() -> Never:
    try:
        raise TransformEvidenceViolation("Invalid complete field evidence") from None
    except TransformEvidenceViolation as refusal:
        refusal.__context__ = None
        raise


def _recordable(name: str) -> bool:
    """Whether the name can be stored as itself. A redaction marker is not the field's identity."""
    if len(name) > DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_string_bytes:
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return find_credential_material(name, DEFAULT_CREDENTIAL_TRAVERSAL_POLICY) is None


@dataclass(frozen=True, slots=True)
class CompleteFields:
    """The exact ``fields`` list of a missing_field or field_collision reason.

    Build it with :meth:`missing` or :meth:`collisions` from the declaration
    and the record, before sampling anything. The recorder then keeps every
    name, outside the ordinary diagnostic limits. Both return None when nothing
    is missing or colliding, so callers can use the result as the check itself.
    Row transforms only: a batch or collector error keeps the ordinary limits.
    """

    category: Literal["missing_field", "field_collision"]
    names: tuple[str, ...]

    @classmethod
    def missing(cls, *, declared: tuple[str, ...], available: frozenset[str]) -> CompleteFields | None:
        """Report absent declared names in declaration order."""
        names = tuple(name for name in declared if name not in available)
        return cls("missing_field", names) if names else None

    @classmethod
    def collisions(cls, *, declared: frozenset[str], available: frozenset[str]) -> CompleteFields | None:
        """Report every declared output name already present on the input, sorted."""
        names = tuple(sorted(declared & available))
        return cls("field_collision", names) if names else None

    @property
    def recordable(self) -> bool:
        """False when a name would need redaction. The ordinary recorder then handles the list."""
        return all(_recordable(name) for name in self.names)


def require_complete_error_fields(reason: object, proof: object) -> CompleteFields:
    """Check the mutable reason against its proof, at construction and again before recording."""
    if (
        type(proof) is CompleteFields
        and type(reason) is dict
        and all(type(key) is str for key in reason)
        and "reason" in reason
        and "fields" in reason
    ):
        category, names = reason["reason"], reason["fields"]
        if (
            type(category) is str
            and category == proof.category
            and type(names) is list
            and all(type(name) is str for name in names)
            and tuple(names) == proof.names
        ):
            return proof
    _invalid_fields()
