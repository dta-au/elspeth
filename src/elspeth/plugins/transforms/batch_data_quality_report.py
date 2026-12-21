"""Batch data quality report transform plugin.

Summarizes completeness and scalar validity for configured fields over one
aggregation batch. The plugin is intentionally shape-changing: it emits one
quality row per inspected field rather than passing through source rows.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from pydantic import Field, field_validator, model_validator

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms._scalar_buckets import scalar_bucket_key

type BatchDataQualityReportRow = dict[str, object]

# Every output field with the type the plugin's code fixes (ADR-050): ``field``
# is the inspected column's configured name, the counts are ints, the rates are
# ``count / batch_size`` true divisions (floats; an empty batch is an error
# before any rate is computed), and ``observed_type_counts`` is a mapping the
# schema DSL has no type for.
_QUALITY_CREATED_FIELDS: tuple[FieldDefinition, ...] = (
    FieldDefinition("batch_size", "int"),
    FieldDefinition("blank_string_count", "int"),
    FieldDefinition("blank_string_rate", "float"),
    FieldDefinition("distinct_count", "int"),
    FieldDefinition("duplicate_count", "int"),
    FieldDefinition("field", "str"),
    FieldDefinition("missing_count", "int"),
    FieldDefinition("missing_rate", "float"),
    FieldDefinition("non_finite_count", "int"),
    FieldDefinition("non_scalar_count", "int"),
    FieldDefinition("observed_count", "int"),
    FieldDefinition("observed_type_counts", "any"),
    FieldDefinition("valid_count", "int"),
    FieldDefinition("valid_rate", "float"),
)
_QUALITY_OUTPUT_FIELDS = frozenset(field.name for field in _QUALITY_CREATED_FIELDS)
_MAX_INSPECT_FIELDS = 128


@dataclass(frozen=True, slots=True)
class _QualityStats:
    missing_count: int
    blank_string_count: int
    non_finite_count: int
    non_scalar_count: int
    observed_type_counts: Mapping[str, int]
    valid_values: tuple[object, ...]

    def __post_init__(self) -> None:
        # ``observed_type_counts`` is Mapping[str, int]; producers may
        # pass a mutable dict. ``valid_values`` is tuple[object, ...] —
        # the tuple itself is immutable, but the elements are
        # ``object`` (typically scalar bucket entries from
        # ``append_unique_bucket_value``); deep_freeze is identity-
        # preserving for already-immutable scalars and would crash
        # loudly if a future caller passed a nested mutable.
        freeze_fields(self, "observed_type_counts", "valid_values")

    @property
    def observed_count(self) -> int:
        return sum(self.observed_type_counts.values())

    @property
    def valid_count(self) -> int:
        return len(self.valid_values)


class BatchDataQualityReportConfig(TransformDataConfig):
    """Configuration for batch data quality report transform."""

    inspect_fields: list[str] = Field(description="Fields to profile for missing, invalid, and duplicate values")

    @field_validator("inspect_fields")
    @classmethod
    def _reject_empty_inspect_fields(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("inspect_fields must contain at least one field")
        if len(v) > _MAX_INSPECT_FIELDS:
            raise ValueError(f"inspect_fields must contain at most {_MAX_INSPECT_FIELDS} fields")
        for index, field_name in enumerate(v):
            if not field_name.strip():
                raise ValueError(f"inspect_fields[{index}] must not be empty")
        return v

    @model_validator(mode="after")
    def _reject_duplicate_inspect_fields(self) -> BatchDataQualityReportConfig:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for field_name in self.inspect_fields:
            if field_name in seen:
                duplicates.add(field_name)
            seen.add(field_name)
        if duplicates:
            raise ValueError(f"Duplicate inspect_fields values: {', '.join(sorted(duplicates))}")
        return self


class BatchDataQualityReport(BaseTransform):
    """Report field-level batch quality counts and rates."""

    name = "batch_data_quality_report"
    determinism = Determinism.DETERMINISTIC
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:11eb7c5a88548503"
    config_model = BatchDataQualityReportConfig
    is_batch_aware = True
    # Not passthrough-capable: a flush reduces the batch to summary rows, not one row per buffered row.
    flush_emits_one_row_per_buffered_row = False
    usage_when_to_use: str = (
        "Use to emit one quality row per configured existing field in a flushed batch; a present None is missing, "
        "while absent columns are errors rather than missing observations."
    )
    usage_when_not_to_use: str = (
        "Not for row repair, schema migration, or automatic imputation; route or transform invalid input before "
        "using this profiling report."
    )
    example_use: str = """aggregations:
  - name: quality_report
    plugin: batch_data_quality_report
    input: quality_rows
    on_success: output
    on_error: discard
    trigger:
      count: 100
    output_mode: transform
    options:
      inspect_fields:
        - source
        - score_text
        - label
      schema:
        mode: observed
"""
    capability_tags: tuple[str, ...] = ("batch", "data-quality", "profiling")

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Emits data-quality counts for configured fields across a batch.",
                composer_hints=(
                    ComposerHint(
                        "Use output_mode: transform; passthrough requires one emitted row per buffered row. A failed batch applies on_error to every buffered input; discard records quarantine outcomes.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Use batch_data_quality_report under aggregations with a trigger; it inspects a flushed batch.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "inspect_fields must name existing input fields and must not be empty or duplicated.", requires_tools=frozenset()
                    ),
                    ComposerHint(
                        "It emits one report row per inspected field with missing, blank, non-finite, non-scalar, and type counts.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Output rows replace the source row shape; downstream stages should consume fields like field, missing_count, valid_rate, and batch_size.",
                        requires_tools=frozenset(),
                    ),
                ),
            )
        return None

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal config for the ADR-009 backward invariant."""
        return {
            "schema": {"mode": "observed"},
            "inspect_fields": ["batch_data_quality_report_probe_value"],
        }

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = BatchDataQualityReportConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        self._inspect_fields = tuple(cfg.inspect_fields)
        self.flush_may_emit_multiple_rows = len(self._inspect_fields) > 1
        self.declared_output_fields = _QUALITY_OUTPUT_FIELDS

        base_required = set(cfg.schema_config.required_fields or ())
        base_required.update(cfg.inspect_fields)
        if base_required != set(cfg.schema_config.required_fields or ()):
            schema_config = SchemaConfig(
                mode=cfg.schema_config.mode,
                fields=cfg.schema_config.fields,
                guaranteed_fields=cfg.schema_config.guaranteed_fields,
                audit_fields=cfg.schema_config.audit_fields,
                required_fields=tuple(base_required),
            )
        else:
            schema_config = cfg.schema_config

        self._schema_config = schema_config
        self.input_schema, self.output_schema = self._create_schemas(
            schema_config,
            "BatchDataQualityReport",
            adds_fields=True,
        )
        self._output_schema_config = self._build_output_schema_config(schema_config)

    def _build_output_schema_config(self, schema_config: SchemaConfig) -> SchemaConfig:
        """Describe quality report rows without propagating input fields."""
        return SchemaConfig(
            mode="observed",
            fields=None,
            guaranteed_fields=tuple(sorted(self.declared_output_fields)),
            required_fields=None,
            audit_fields=None,
        )

    def created_output_fields(self) -> tuple[FieldDefinition, ...]:
        """The typed table above: the same fields on every quality row (ADR-050)."""
        return _QUALITY_CREATED_FIELDS

    def backward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        """Exercise the report output path for the backward invariant."""
        return [
            self._augment_invariant_probe_row(
                probe,
                field_name=self._inspect_fields[0],
                value=1.0,
            )
        ]

    @staticmethod
    def _is_valid_scalar(value: object) -> bool:
        if type(value) is str:
            return bool(value.strip())
        if type(value) is float:
            return math.isfinite(value)
        return type(value) in (int, bool)

    @staticmethod
    def _distinct_count(values: tuple[object, ...]) -> int:
        # Hash-based and type-aware (True, 1 and 1.0 stay separate): every
        # valid value is a hashable str/int/float/bool, so this is O(n), not
        # the pairwise list scan of append_unique_bucket_value.
        return len({scalar_bucket_key(value) for value in values})

    def _stats_for_field(self, rows: list[PipelineRow], field_name: str) -> _QualityStats:
        missing_count = 0
        blank_string_count = 0
        non_finite_count = 0
        non_scalar_count = 0
        observed_type_counts: dict[str, int] = {}
        valid_values: list[object] = []

        for row in rows:
            value = row[field_name]
            if value is None:
                missing_count += 1
                continue

            type_name = type(value).__name__
            if type_name in observed_type_counts:
                observed_type_counts[type_name] += 1
            else:
                observed_type_counts[type_name] = 1

            if type(value) is str and not value.strip():
                blank_string_count += 1
                continue

            if type(value) is float and not math.isfinite(value):
                non_finite_count += 1
                continue

            if type(value) not in (str, int, float, bool):
                non_scalar_count += 1
                continue

            if self._is_valid_scalar(value):
                valid_values.append(value)

        return _QualityStats(
            missing_count=missing_count,
            blank_string_count=blank_string_count,
            non_finite_count=non_finite_count,
            non_scalar_count=non_scalar_count,
            observed_type_counts=MappingProxyType(observed_type_counts.copy()),
            valid_values=tuple(valid_values),
        )

    def _quality_row_for(self, rows: list[PipelineRow], field_name: str) -> BatchDataQualityReportRow:
        stats = self._stats_for_field(rows, field_name)
        batch_size = len(rows)
        distinct_count = self._distinct_count(stats.valid_values)
        valid_count = stats.valid_count
        return {
            "field": field_name,
            "batch_size": batch_size,
            "missing_count": stats.missing_count,
            "missing_rate": stats.missing_count / batch_size,
            "observed_count": stats.observed_count,
            "blank_string_count": stats.blank_string_count,
            "blank_string_rate": stats.blank_string_count / batch_size,
            "non_finite_count": stats.non_finite_count,
            "non_scalar_count": stats.non_scalar_count,
            "valid_count": valid_count,
            "valid_rate": valid_count / batch_size,
            "distinct_count": distinct_count,
            "duplicate_count": valid_count - distinct_count,
            "observed_type_counts": dict(stats.observed_type_counts),
        }

    def process(  # type: ignore[override] # Batch signature: list[PipelineRow] instead of PipelineRow
        self, rows: list[PipelineRow], ctx: TransformContext
    ) -> TransformResult:
        """Compute quality report rows over a batch."""
        if not rows:
            return TransformResult.error({"reason": "empty_batch"}, retryable=False)

        results = [self._quality_row_for(rows, field_name) for field_name in self._inspect_fields]
        output_contract = self._batch_output_contract(key for result in results for key in result)
        fields_added = [field.normalized_name for field in output_contract.fields]
        pipeline_rows = [PipelineRow(result, output_contract) for result in results]

        if len(pipeline_rows) > 1:
            return TransformResult.success_multi(
                pipeline_rows,
                success_reason={"action": "processed", "fields_added": fields_added},
            )

        return TransformResult.success(
            pipeline_rows[0],
            success_reason={"action": "processed", "fields_added": fields_added},
        )

    def close(self) -> None:
        """No resources to release."""
        pass
