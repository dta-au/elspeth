"""Prepare accepted source schema and naming metadata together."""

from dataclasses import dataclass

from elspeth.contracts import PluginSchema, SourceRow
from elspeth.contracts.contract_builder import ContractBuilder, ContractRowRejected
from elspeth.contracts.errors import MissingFieldViolation
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.schema_contract_factory import create_contract_from_config
from elspeth.plugins.sources.field_normalization import FieldResolution


@dataclass(frozen=True, slots=True)
class SourceSchemaAdmission:
    """An accepted row, bound to its contract, with the metadata to publish for it."""

    source_row: SourceRow
    builder: ContractBuilder
    contract: SchemaContract
    resolution: FieldResolution | None


def refuse_unmeetable_guarantees(schema_config: SchemaConfig, *, source_name: str, source_written_fields: frozenset[str]) -> None:
    """Refuse a guarantee for a field that no row of this source can have.

    For a source with a closed field list: it writes every field of its rows
    itself. A guarantee of any other field is a wrong configuration, not a
    property of the data, so it is refused before a pipeline is built. The
    message uses the author's word: a schema with ``fields`` can guarantee only
    the required ones among them, and one without has only ``guaranteed_fields``.
    """
    unmeetable = schema_config.get_effective_guaranteed_fields() - source_written_fields
    if unmeetable:
        word = "guaranteed" if schema_config.fields is None else "required"
        raise ValueError(
            f"The {source_name} source can never provide the {word} field(s) {', '.join(map(repr, sorted(unmeetable)))}; "
            f"every row has only {', '.join(map(repr, sorted(source_written_fields)))}. "
            "Remove these fields from the schema, or use a source whose data has them."
        )


def _missing_guarantees(missing: frozenset[str], contract: SchemaContract | None) -> ContractRowRejected:
    """Name each missing field, with its outside name where an earlier row made it known."""
    originals = {field.normalized_name: field.original_name for field in contract.fields} if contract is not None else {}
    return ContractRowRejected(
        [
            MissingFieldViolation(normalized_name=name, original_name=originals[name] if name in originals else name)
            for name in sorted(missing)
        ]
    )


def admit_source_row(
    validated: PluginSchema,
    *,
    schema_config: SchemaConfig,
    guaranteed_fields: frozenset[str],
    source_written_fields: frozenset[str],
    builder: ContractBuilder | None,
    contract: SchemaContract | None,
    resolution: FieldResolution | None,
    infer_sparse: bool,
    source_row_index: int,
) -> SourceSchemaAdmission:
    """Check a schema-validated row against the contract and return what to publish.

    The argument is the source's own validated schema instance, so the row
    checked here has already passed the source's schema parse. Every check
    runs before the builder commits, so a rejected row raises and leaves the
    builder it was given untouched. The caller stores the returned builder,
    contract and resolution only after this function returns, and emits the
    returned row, which carries exactly the contract that accepted it.

    A source that owns a builder keeps it, so its declarations stand as
    configured. A source without one gets a builder whose declared fields take
    their original names from this candidate, and keeps it only on acceptance.
    Headerless sources use their row names as the identity mapping.

    A row that lacks a guaranteed field is rejected here: whether outside data
    has a field is a property of that data, and costs its row (ADR-016).
    ``source_written_fields`` names the fields that the source writes itself.
    They are left out, because their absence is a fault in the plugin code; such
    a row reaches the engine's boundary check, which ends the run. The argument
    has no default, so that every source decides which of its fields are its own.
    """
    row = validated.to_row()
    missing = guaranteed_fields.difference(row, source_written_fields)
    if missing:
        raise _missing_guarantees(missing, contract if builder is None else builder.contract)
    mapping = resolution.resolution_mapping if resolution is not None else {name: name for name in row}
    if builder is None:
        builder = ContractBuilder(contract if contract is not None else create_contract_from_config(schema_config, mapping))
    first = not builder.contract.locked or not infer_sparse
    permit = builder.validate_row(row, mapping, first=first)
    accepted_resolution = resolution.for_validated_row(permit) if resolution is not None else None
    accepted_contract = builder.process_first_row(permit) if first else builder.process_sparse_fields(permit)
    source_row = SourceRow.valid(row, contract=accepted_contract, source_row_index=source_row_index)
    return SourceSchemaAdmission(source_row, builder, accepted_contract, accepted_resolution)
