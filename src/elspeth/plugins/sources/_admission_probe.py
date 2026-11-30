"""Planted violations for the source schema publication invariant. Reverted in the next commit."""

import elspeth.contracts.contract_builder as builder_module
from elspeth.contracts import SourceRow
from elspeth.contracts.contract_builder import ContractBuilder, ValidatedRow
from elspeth.contracts.contract_builder import ValidatedRow as Permit
from elspeth.plugins.sources._schema_admission import SourceSchemaAdmission
from elspeth.plugins.sources.field_normalization import FieldResolution

PermitAlias = ValidatedRow


def permit_direct(builder: ContractBuilder) -> ValidatedRow:
    return ValidatedRow(builder, builder.contract, builder.contract, {}, True)


def permit_import_alias(builder: ContractBuilder) -> ValidatedRow:
    return Permit(builder, builder.contract, builder.contract, {}, True)


def permit_module_alias(builder: ContractBuilder) -> ValidatedRow:
    return builder_module.ValidatedRow(builder, builder.contract, builder.contract, {}, True)


def permit_callable_alias(builder: ContractBuilder) -> ValidatedRow:
    return PermitAlias(builder, builder.contract, builder.contract, {}, True)


def admission_direct(source_row: SourceRow, builder: ContractBuilder) -> SourceSchemaAdmission:
    return SourceSchemaAdmission(source_row, builder, builder.contract, None)


class ProbeSource:
    _field_resolution: FieldResolution | None = None

    def publish_plain(self, prospective_resolution: FieldResolution) -> None:
        self._field_resolution = prospective_resolution

    def publish_annotated(self, prospective_resolution: FieldResolution) -> None:
        self._field_resolution: FieldResolution | None = prospective_resolution
