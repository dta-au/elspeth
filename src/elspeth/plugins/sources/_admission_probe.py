"""A new, correct caller of source admission, planted as a green control. Reverted in the next commit."""

from elspeth.contracts import PluginSchema
from elspeth.contracts.contract_builder import ContractBuilder
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.plugins.sources._schema_admission import admit_source_row
from elspeth.plugins.sources.field_normalization import FieldResolution


class ProbeSource:
    _field_resolution: FieldResolution | None = None
    _contract_builder: ContractBuilder | None = None

    def publish(self, validated: PluginSchema, schema_config: SchemaConfig, prospective_resolution: FieldResolution) -> SchemaContract:
        accepted = admit_source_row(
            validated,
            schema_config=schema_config,
            builder=self._contract_builder,
            contract=None,
            resolution=prospective_resolution,
            infer_sparse=True,
            source_row_index=0,
        )
        self._contract_builder = accepted.builder
        self._field_resolution = accepted.resolution
        return accepted.contract
