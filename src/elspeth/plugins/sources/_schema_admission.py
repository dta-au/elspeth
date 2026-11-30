"""Prepare accepted source schema and naming metadata together."""

from dataclasses import dataclass

from elspeth.contracts import PluginSchema, SourceRow
from elspeth.contracts.contract_builder import ContractBuilder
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


def admit_source_row(
    validated: PluginSchema,
    *,
    schema_config: SchemaConfig,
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
    """
    row = validated.to_row()
    mapping = resolution.resolution_mapping if resolution is not None else {name: name for name in row}
    if builder is None:
        builder = ContractBuilder(contract if contract is not None else create_contract_from_config(schema_config, mapping))
    elif not builder.contract.locked:
        builder = ContractBuilder(create_contract_from_config(schema_config, mapping))
    first = not builder.contract.locked or not infer_sparse
    permit = builder.validate_row(row, mapping, first=first)
    accepted_resolution = resolution.for_validated_row(permit) if resolution is not None else None
    accepted_contract = builder.process_first_row(permit) if first else builder.process_sparse_fields(permit)
    source_row = SourceRow.valid(row, contract=accepted_contract, source_row_index=source_row_index)
    return SourceSchemaAdmission(source_row, builder, accepted_contract, accepted_resolution)
