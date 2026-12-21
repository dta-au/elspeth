"""Batch threshold summary transform plugin."""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.errors import RowErrorEntry, TransformErrorReason
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms._batch_row_types import BatchRowTypeError

type ThresholdOperator = Literal["<", "<=", ">", ">=", "==", "!="]
type BatchThresholdSummaryRow = dict[str, object]

# Every output field with the type the plugin's code fixes (ADR-050): the
# labels are configured strings, ``threshold`` is ``ThresholdSpec.value`` (a
# pydantic ``float`` field, which holds a float even when the config wrote an
# int), the counts are ints and ``match_rate`` is the true division
# ``match_count / valid_count`` (a batch with no valid value is an error
# before any rate is computed).
_THRESHOLD_CREATED_FIELDS: tuple[FieldDefinition, ...] = (
    FieldDefinition("batch_size", "int"),
    FieldDefinition("match_count", "int"),
    FieldDefinition("match_rate", "float"),
    FieldDefinition("missing_count", "int"),
    FieldDefinition("non_finite_count", "int"),
    FieldDefinition("non_match_count", "int"),
    FieldDefinition("operator", "str"),
    FieldDefinition("threshold", "float"),
    FieldDefinition("threshold_name", "str"),
    FieldDefinition("valid_count", "int"),
    FieldDefinition("value_field", "str"),
)
_THRESHOLD_OUTPUT_FIELDS = frozenset(field.name for field in _THRESHOLD_CREATED_FIELDS)
_MAX_THRESHOLDS = 128


class ThresholdSpec(BaseModel):
    """One named threshold to evaluate against the configured value field."""

    model_config = {"extra": "forbid", "frozen": True}

    name: str = Field(description="Stable label for this threshold")
    operator: ThresholdOperator = Field(description="Comparison operator")
    # strict: an int or float only. Lax float admitted True as 1.0 and '0.5'
    # as 0.5, silently publishing an authoring mistake as a real threshold,
    # while this plugin's data path refuses bool as non-numeric.
    value: float = Field(strict=True, description="Finite numeric threshold value")

    @field_validator("name")
    @classmethod
    def _reject_empty_name(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("threshold name must not be empty")
        return v

    @field_validator("value")
    @classmethod
    def _reject_non_finite_value(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("threshold value must be finite")
        return v


class BatchThresholdSummaryConfig(TransformDataConfig):
    """Configuration for batch threshold summary transform."""

    value_field: str = Field(description="Name of the numeric field to evaluate")
    thresholds: list[ThresholdSpec] = Field(description="Named thresholds to evaluate")

    @field_validator("value_field")
    @classmethod
    def _reject_empty_value_field(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("value_field must not be empty")
        return v

    @field_validator("thresholds")
    @classmethod
    def _reject_empty_thresholds(cls, v: list[ThresholdSpec]) -> list[ThresholdSpec]:
        if not v:
            raise ValueError("thresholds must contain at least one threshold")
        if len(v) > _MAX_THRESHOLDS:
            raise ValueError(f"thresholds must contain at most {_MAX_THRESHOLDS} entries")
        return v

    @model_validator(mode="after")
    def _reject_duplicate_threshold_names(self) -> BatchThresholdSummaryConfig:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for threshold in self.thresholds:
            if threshold.name in seen:
                duplicates.add(threshold.name)
            seen.add(threshold.name)
        if duplicates:
            raise ValueError(f"Duplicate threshold names: {', '.join(sorted(duplicates))}")
        return self


class BatchThresholdSummary(BaseTransform):
    """Report threshold match counts and rates for finite numeric batch values."""

    name = "batch_threshold_summary"
    determinism = Determinism.DETERMINISTIC
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:b9b4a21cbca8f1de"
    config_model = BatchThresholdSummaryConfig
    is_batch_aware = True
    # Not passthrough-capable: a flush reduces the batch to summary rows, not one row per buffered row.
    flush_emits_one_row_per_buffered_row = False
    usage_when_to_use: str = (
        "Use to emit named threshold summary rows containing finite-value match counts and rates for each flushed window."
    )
    usage_when_not_to_use: str = (
        "Not for row filtering, routing, or annotation; it replaces the batch with summaries and does not preserve "
        "per-row threshold decisions."
    )
    example_use: str = """aggregations:
  - name: quality_thresholds
    plugin: batch_threshold_summary
    input: scored_rows
    on_success: output
    on_error: discard
    trigger:
      count: 100
    output_mode: transform
    options:
      value_field: quality_score
      thresholds:
        - name: production_ready
          operator: ">="
          value: 0.8
        - name: needs_review
          operator: "<"
          value: 0.7
      schema:
        mode: observed
"""
    capability_tags: tuple[str, ...] = ("batch", "threshold", "summary")

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Counts how many finite numeric batch values match named thresholds.",
                composer_hints=(
                    ComposerHint(
                        "Use output_mode: transform; passthrough requires one emitted row per buffered row. A failed batch applies on_error to every buffered input; discard records quarantine outcomes.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Use batch_threshold_summary under aggregations with a trigger; it emits one summary row per threshold.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "value_field must be numeric; missing and non-finite values are skipped and counted, "
                        "and a non-numeric value fails the whole batch.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Each threshold needs a unique name, an operator from < <= > >= == !=, and a finite numeric value.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint("Output is threshold summary rows, not pass-through source data.", requires_tools=frozenset()),
                ),
            )
        return None

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal config for the ADR-009 backward invariant."""
        return {
            "schema": {"mode": "observed"},
            "value_field": "batch_threshold_summary_probe_value",
            "thresholds": [{"name": "positive", "operator": ">=", "value": 0.0}],
        }

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = BatchThresholdSummaryConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        self._value_field = cfg.value_field
        self._thresholds = tuple(cfg.thresholds)
        self.flush_may_emit_multiple_rows = len(self._thresholds) > 1
        self.declared_output_fields = _THRESHOLD_OUTPUT_FIELDS

        base_required = set(cfg.schema_config.required_fields or ())
        base_required.add(cfg.value_field)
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
            "BatchThresholdSummary",
            adds_fields=True,
        )
        self._output_schema_config = self._build_output_schema_config(schema_config)

    def _build_output_schema_config(self, schema_config: SchemaConfig) -> SchemaConfig:
        """Describe threshold summary rows without propagating input fields."""
        return SchemaConfig(
            mode="observed",
            fields=None,
            guaranteed_fields=tuple(sorted(self.declared_output_fields)),
            required_fields=None,
            audit_fields=None,
        )

    def created_output_fields(self) -> tuple[FieldDefinition, ...]:
        """The typed table above: the same fields on every threshold row (ADR-050)."""
        return _THRESHOLD_CREATED_FIELDS

    def backward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        """Exercise the threshold output path for the backward invariant."""
        return [
            self._augment_invariant_probe_row(
                probe,
                field_name=self._value_field,
                value=1.0,
            )
        ]

    def _finite_values_for(self, rows: list[PipelineRow]) -> tuple[list[int | float], list[int], list[int]]:
        values: list[int | float] = []
        missing_indices: list[int] = []
        non_finite_indices: list[int] = []

        for row_index, row in enumerate(rows):
            value = row[self._value_field]
            if value is None:
                missing_indices.append(row_index)
                continue

            # A wrong TYPE fails the whole batch (elspeth-d5034647f0): no summary
            # is published over survivors the operator never specified. Raised
            # here and converted in `process`, because this helper returns values.
            if type(value) not in (int, float):
                raise BatchRowTypeError(
                    field=self._value_field,
                    row_index=row_index,
                    expected="numeric (int or float)",
                    found=type(value).__name__,
                )

            if type(value) is float and not math.isfinite(value):
                non_finite_indices.append(row_index)
                continue

            values.append(value)

        return values, missing_indices, non_finite_indices

    def _error_for_no_finite_values(
        self,
        *,
        batch_size: int,
        missing_indices: list[int],
        non_finite_indices: list[int],
    ) -> TransformResult:
        row_errors: list[RowErrorEntry] = []
        for row_index in missing_indices:
            row_errors.append({"row_index": row_index, "reason": "missing_value"})
        for row_index in non_finite_indices:
            row_errors.append({"row_index": row_index, "reason": "non_finite_value"})
        reason: TransformErrorReason = {
            "reason": "validation_failed",
            "cause": "no_finite_values",
            "batch_size": batch_size,
            "valid_count": 0,
            "skipped_count": len(missing_indices) + len(non_finite_indices),
            "row_errors": row_errors,
        }
        return TransformResult.error(reason, retryable=False)

    @staticmethod
    def _matches(value: int | float, threshold: ThresholdSpec) -> bool:
        match threshold.operator:
            case "<":
                return value < threshold.value
            case "<=":
                return value <= threshold.value
            case ">":
                return value > threshold.value
            case ">=":
                return value >= threshold.value
            case "==":
                return value == threshold.value
            case "!=":
                return value != threshold.value

    def _summary_rows_for(
        self,
        *,
        batch_size: int,
        values: list[int | float],
        missing_count: int,
        non_finite_count: int,
    ) -> list[BatchThresholdSummaryRow]:
        valid_count = len(values)
        results: list[BatchThresholdSummaryRow] = []
        for threshold in self._thresholds:
            match_count = sum(1 for value in values if self._matches(value, threshold))
            results.append(
                {
                    "value_field": self._value_field,
                    "threshold_name": threshold.name,
                    "operator": threshold.operator,
                    "threshold": threshold.value,
                    "batch_size": batch_size,
                    "valid_count": valid_count,
                    "missing_count": missing_count,
                    "non_finite_count": non_finite_count,
                    "match_count": match_count,
                    "non_match_count": valid_count - match_count,
                    "match_rate": match_count / valid_count,
                }
            )
        return results

    def process(  # type: ignore[override] # Batch signature: list[PipelineRow] instead of PipelineRow
        self, rows: list[PipelineRow], ctx: TransformContext
    ) -> TransformResult:
        """Compute threshold summaries over a batch."""
        if not rows:
            return TransformResult.error({"reason": "empty_batch"}, retryable=False)

        try:
            values, missing_indices, non_finite_indices = self._finite_values_for(rows)
        except BatchRowTypeError as exc:
            # The batch records that it failed and why (row, field, expected and
            # found type; never the value). The aggregation applies its declared
            # on_error to every buffered row; a collector fails the whole group.
            return TransformResult.error(exc.as_reason(), retryable=False)
        if not values:
            return self._error_for_no_finite_values(
                batch_size=len(rows),
                missing_indices=missing_indices,
                non_finite_indices=non_finite_indices,
            )

        results = self._summary_rows_for(
            batch_size=len(rows),
            values=values,
            missing_count=len(missing_indices),
            non_finite_count=len(non_finite_indices),
        )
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
