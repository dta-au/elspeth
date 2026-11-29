"""Prepare accepted source schema and naming metadata together."""

from dataclasses import dataclass
from typing import Any

from elspeth.contracts.contract_builder import ContractBuilder
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.schema_contract_factory import create_contract_from_config
from elspeth.plugins.sources.field_normalization import FieldResolution


@dataclass(frozen=True, slots=True)
class SourceSchemaAdmission:
    """Metadata ready for publication after all row checks have succeeded."""

    builder: ContractBuilder
    contract: SchemaContract
    resolution: FieldResolution | None


def admit_source_row(
    row: dict[str, Any],
    *,
    schema_config: SchemaConfig,
    builder: ContractBuilder | None,
    contract: SchemaContract | None,
    resolution: FieldResolution | None,
    infer_sparse: bool,
) -> SourceSchemaAdmission:
    """Validate parsed values and publish their schema as one accepted proposal.

    Unlocked builders contain declarations only. Bind those declarations to
    the current candidate's names, preserving locked contracts across loads.
    Headerless sources use their configured row names as the identity mapping.
    """
    mapping = resolution.resolution_mapping if resolution is not None else {name: name for name in row}
    if builder is None:
        builder = ContractBuilder(contract if contract is not None else create_contract_from_config(schema_config, mapping))
    elif not builder.contract.locked:
        builder = ContractBuilder(create_contract_from_config(schema_config, mapping))
    first = not builder.contract.locked or not infer_sparse
    permit = builder.validate_row(row, mapping, first=first)
    accepted_resolution = resolution.for_validated_row(permit) if resolution is not None else None
    accepted_contract = builder.process_first_row(permit) if first else builder.process_sparse_fields(permit)
    return SourceSchemaAdmission(builder, accepted_contract, accepted_resolution)
