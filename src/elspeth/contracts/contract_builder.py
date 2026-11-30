"""Contract builder for first-row inference and locking.

Handles the "infer-and-lock" pattern for OBSERVED and FLEXIBLE modes:
1. First row arrives
2. Types are inferred from values
3. Contract is locked
4. Subsequent rows validate against locked contract
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from elspeth.contracts.errors import ContractViolation
from elspeth.contracts.freeze import deep_freeze
from elspeth.contracts.schema_contract import FieldContract, SchemaContract

_MAX_INFERRED_CONTRACT_FIELDS = 1024


class ContractFieldLimitExceeded(ValueError):
    """Raised when sparse external data would grow a contract beyond its cap."""


class ContractRowRejected(ValueError):
    """The candidate does not satisfy the established contract.

    The message is assembled only from each violation's own text, which names
    fields and types. A violation never renders the row value it inspected, so
    this text is safe to record beside a quarantined row.
    """

    def __init__(self, violations: Sequence[ContractViolation]) -> None:
        self.violations: tuple[ContractViolation, ...] = tuple(violations)
        super().__init__("; ".join(str(violation) for violation in self.violations))


@dataclass(frozen=True, slots=True)
class ValidatedRow:
    """An immutable schema proposal issued by ContractBuilder.validate_row."""

    owner: ContractBuilder
    previous: SchemaContract
    contract: SchemaContract
    field_resolution: Mapping[str, str]
    first: bool

    def __post_init__(self) -> None:
        # A detached read-only copy: the permit keeps the names it was issued
        # for even if the caller's mapping changes afterwards.
        object.__setattr__(self, "field_resolution", deep_freeze(self.field_resolution))


class ContractBuilder:
    """Manages contract state through first-row inference.

    For OBSERVED/FLEXIBLE modes, the first row determines field types.
    After processing the first row, established field types are locked.
    Sparse sources can admit additional fields through the same validation.

    Usage:
        builder = ContractBuilder(initial_contract)
        permit = builder.validate_row(first_row, resolution, first=True)
        locked_contract = builder.process_first_row(permit)
        # Use locked_contract.validate() for subsequent rows

    Attributes:
        contract: Current contract state (may be locked or unlocked)
    """

    def __init__(self, contract: SchemaContract) -> None:
        """Initialize with starting contract.

        Args:
            contract: Initial contract from config (may be locked or unlocked)
        """
        self._contract = contract

    @property
    def contract(self) -> SchemaContract:
        """Current contract state."""
        return self._contract

    @staticmethod
    def _normalized_to_original(field_resolution: Mapping[str, str]) -> dict[str, str]:
        """Build normalized->original mapping with collision detection."""
        normalized_to_original: dict[str, str] = {}
        for orig, norm in field_resolution.items():
            if norm in normalized_to_original:
                raise ValueError(
                    f"field_resolution collision: normalized name '{norm}' maps to "
                    f"both '{normalized_to_original[norm]}' and '{orig}'. "
                    f"Upstream normalization should prevent this — this is a source plugin bug."
                )
            normalized_to_original[norm] = orig
        return normalized_to_original

    def _infer_missing_fields(
        self,
        row: dict[str, Any],
        field_resolution: Mapping[str, str],
        *,
        enforce_field_cap: bool = False,
    ) -> SchemaContract:
        """Infer contract metadata for row fields not already in the contract."""
        normalized_to_original = self._normalized_to_original(field_resolution)

        updated = self._contract
        declared_names = {f.normalized_name for f in updated.fields}
        missing_names = tuple(normalized_name for normalized_name in row if normalized_name not in declared_names)

        if enforce_field_cap and len(declared_names) + len(missing_names) > _MAX_INFERRED_CONTRACT_FIELDS:
            if not missing_names:
                raise ContractFieldLimitExceeded(
                    f"contract already exceeds maximum inferred schema fields ({_MAX_INFERRED_CONTRACT_FIELDS}); "
                    f"{len(declared_names)} fields are declared"
                )
            first_excess_index = max(_MAX_INFERRED_CONTRACT_FIELDS - len(declared_names), 0)
            first_excess_name = missing_names[first_excess_index]
            raise ContractFieldLimitExceeded(
                f"row exceeds maximum inferred schema fields ({_MAX_INFERRED_CONTRACT_FIELDS}); field '{first_excess_name}' cannot be added"
            )

        for normalized_name, value in row.items():
            if normalized_name in declared_names:
                continue

            # No silent fallback - if field is in the row but not in
            # resolution, that's a bug in the source plugin, and plugins are
            # system code (see docs/guides/data-trust-and-error-handling.md
            # §Plugin Ownership). KeyError is correct.
            original_name = normalized_to_original[normalized_name]
            new_field = FieldContract.inferred(normalized_name, original_name, value)
            updated = SchemaContract(
                mode=updated.mode,
                fields=(*updated.fields, new_field),
                locked=updated.locked,
            )
            declared_names.add(normalized_name)

        return updated

    def validate_row(
        self,
        row: dict[str, Any],
        field_resolution: Mapping[str, str],
        *,
        first: bool,
    ) -> ValidatedRow:
        """Check a schema-normalized row and prepare its metadata without mutation.

        Sources perform their configured parsing/coercion before this check.
        Existing field types are checked before inference; the complete proposed
        contract is checked before a permit is issued. A permit binds the exact
        builder state and names used for this candidate.
        """
        previous = self._contract
        violations = previous.validate(row)
        if violations:
            raise ContractRowRejected(violations)
        candidate = previous
        if (first and not previous.locked) or (not first and previous.mode != "FIXED"):
            candidate = self._infer_missing_fields(row, field_resolution, enforce_field_cap=True)
        if first and not candidate.locked:
            candidate = candidate.with_locked()
        if candidate is not previous:
            # Only a grown or newly locked proposal needs its own check; an
            # unchanged contract already passed above.
            violations = candidate.validate(row)
            if violations:
                raise ContractRowRejected(violations)
        return ValidatedRow(self, previous, candidate, field_resolution, first)

    def _commit(self, row: ValidatedRow, *, first: bool) -> SchemaContract:
        if row.owner is not self or row.previous is not self._contract or row.first != first:
            raise ValueError("Validated row does not match the current contract operation")
        self._contract = row.contract
        return self._contract

    def refuse_uninferable_width(self, field_names: tuple[str, ...], *, subject: str) -> None:
        """Refuse, before any row is read, a record width inference cannot hold.

        A locked contract (``mode: fixed``) infers nothing and has no cap. An
        unlocked one (observed, flexible) infers every field of the first valid
        row, so a record shape wider than the cap would otherwise fail there,
        after earlier rows were already ingested. Only counts are named: the
        message carries no field name or value.

        Raises:
            ContractFieldLimitExceeded: The unlocked contract would infer more
                than the cap.
        """
        if self._contract.locked:
            return
        width = len({f.normalized_name for f in self._contract.fields} | set(field_names))
        if width > _MAX_INFERRED_CONTRACT_FIELDS:
            raise ContractFieldLimitExceeded(
                f"{subject} has {width} fields; observed and flexible schemas infer at most "
                f"{_MAX_INFERRED_CONTRACT_FIELDS}. Declare the schema with mode: fixed and list every one of "
                f"the {width} fields (a fixed schema rejects undeclared fields), or remove fields before ingest."
            )

    def process_first_row(
        self,
        row: ValidatedRow,
    ) -> SchemaContract:
        """Commit a validated first-row proposal.

        For unlocked contracts (OBSERVED/FLEXIBLE):
        - Infers types from row values
        - Adds any extra fields (FLEXIBLE/OBSERVED only)
        - Locks the contract

        For locked contracts (FIXED with declared fields):
        - Returns the contract unchanged

        Args:
            row: Permit issued for first-row validation by this builder

        Returns:
            Locked SchemaContract with all field types defined

        Raises:
            ValueError: If the permit belongs to another builder, state or operation.
        """
        return self._commit(row, first=True)

    def process_sparse_fields(
        self,
        row: ValidatedRow,
    ) -> SchemaContract:
        """Commit validated OBSERVED/FLEXIBLE fields that first appear after lock.

        JSON-like sources can emit sparse records where optional fields are not
        present in the first valid row. A valid emitted field still needs schema
        contract custody for audit/header restoration. The field's first
        observation locks its type exactly as first-row inference does.
        """
        return self._commit(row, first=False)
