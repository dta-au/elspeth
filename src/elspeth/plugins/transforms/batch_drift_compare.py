"""Batch drift comparison transform plugin."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, cast

from pydantic import Field, field_validator, model_validator

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.errors import TransformErrorReason
from elspeth.contracts.evidence_excerpt import evidence_count, evidence_field, evidence_index, evidence_type, excerpt_text
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms._batch_row_types import (
    MAX_BATCH_ROWS,
    BatchRowTypeError,
    attach_row_errors,
    batch_key_error,
    require_scalar_group_key,
)
from elspeth.plugins.transforms._scalar_buckets import (
    ScalarBucketKey,
    same_scalar_bucket_value,
    scalar_bucket_key,
)

type BatchDriftCompareRow = dict[str, object]
type CategoricalValue = str | int | bool
ValueType = Literal["numeric", "categorical"]

# Every output field with the type the plugin's code fixes (ADR-050).
# ``cohort_field`` / ``value_field`` / ``value_type`` are configured strings and
# the counts are ints. ``baseline_cohort`` and ``cohort`` are the cohort values
# as they appear in the rows, carried from the data, so they are ``any``. The
# numeric statistics are floats whatever the input's numeric type (the means
# sum ``float(value)``; the KS distance and the categorical total variation and
# chi-square accumulate from float literals); ``category_shifts`` and
# ``new_categories`` are lists the schema DSL has no type for, and so are the
# ``*_missing_indices`` / ``*_non_finite_indices`` lists, which name each
# skipped row by its BATCH index (empty when nothing was skipped).
# ``chi_square_statistic`` is Pearson's chi-square test of homogeneity over the
# 2 x k table of every category seen in either cohort (``_categorical_shifts``).
_COMMON_CREATED_FIELDS: tuple[FieldDefinition, ...] = (
    FieldDefinition("baseline_cohort", "any"),
    FieldDefinition("baseline_count", "int"),
    FieldDefinition("baseline_missing_count", "int"),
    FieldDefinition("baseline_missing_indices", "any"),
    FieldDefinition("baseline_non_finite_count", "int"),
    FieldDefinition("baseline_non_finite_indices", "any"),
    FieldDefinition("baseline_total_count", "int"),
    FieldDefinition("batch_size", "int"),
    FieldDefinition("cohort", "any"),
    FieldDefinition("cohort_count", "int"),
    FieldDefinition("cohort_field", "str"),
    FieldDefinition("cohort_missing_count", "int"),
    FieldDefinition("cohort_missing_indices", "any"),
    FieldDefinition("cohort_non_finite_count", "int"),
    FieldDefinition("cohort_non_finite_indices", "any"),
    FieldDefinition("cohort_total_count", "int"),
    FieldDefinition("value_field", "str"),
    FieldDefinition("value_type", "str"),
)
_NUMERIC_CREATED_FIELDS: tuple[FieldDefinition, ...] = (
    *_COMMON_CREATED_FIELDS,
    FieldDefinition("baseline_mean", "float"),
    FieldDefinition("cohort_mean", "float"),
    FieldDefinition("ks_statistic", "float"),
    FieldDefinition("mean_delta", "float"),
)
_CATEGORICAL_CREATED_FIELDS: tuple[FieldDefinition, ...] = (
    *_COMMON_CREATED_FIELDS,
    FieldDefinition("category_shifts", "any"),
    FieldDefinition("chi_square_statistic", "float"),
    FieldDefinition("new_categories", "any"),
    FieldDefinition("new_category_count", "int"),
    FieldDefinition("total_variation", "float"),
)
_NUMERIC_OUTPUT_FIELDS = frozenset(field.name for field in _NUMERIC_CREATED_FIELDS)
_CATEGORICAL_OUTPUT_FIELDS = frozenset(field.name for field in _CATEGORICAL_CREATED_FIELDS)


@dataclass(frozen=True, slots=True)
class _CohortValues:
    """One cohort's usable values, with every skipped row named by its BATCH index.

    Indices are positions in the flushed batch, not in the cohort, so an audit
    reason built from them points at the row the operator will find in the batch.
    """

    cohort: Any
    first_row_index: int
    total_count: int
    values: tuple[object, ...]
    missing_indices: tuple[int, ...] = ()
    non_finite_indices: tuple[int, ...] = ()

    @property
    def count(self) -> int:
        return len(self.values)

    @property
    def missing_count(self) -> int:
        return len(self.missing_indices)

    @property
    def non_finite_count(self) -> int:
        return len(self.non_finite_indices)


class BatchDriftCompareConfig(TransformDataConfig):
    """Configuration for batch drift comparison transform."""

    cohort_field: str = Field(description="Field that partitions rows into baseline/current cohorts")
    value_field: str = Field(description="Field whose distribution should be compared")
    value_type: ValueType = Field(
        default="numeric",
        description="Distribution type to compare: numeric uses empirical CDF distance; categorical uses total variation.",
    )
    baseline_cohort: str | int | bool | None = Field(
        default=None,
        description="Optional baseline cohort. When omitted, the first-seen cohort is the baseline.",
    )

    @field_validator("cohort_field")
    @classmethod
    def _reject_empty_cohort_field(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("cohort_field must not be empty")
        return v

    @field_validator("value_field")
    @classmethod
    def _reject_empty_value_field(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("value_field must not be empty")
        return v

    @field_validator("baseline_cohort")
    @classmethod
    def _reject_empty_baseline_cohort(cls, v: str | int | bool | None) -> str | int | bool | None:
        if type(v) is str and not v.strip():
            raise ValueError("baseline_cohort must not be empty")
        return v

    @model_validator(mode="after")
    def _reject_field_collision(self) -> BatchDriftCompareConfig:
        if self.cohort_field == self.value_field:
            raise ValueError("cohort_field and value_field must differ")
        return self


class BatchDriftCompare(BaseTransform):
    """Compare baseline and current cohort distributions over a batch."""

    name = "batch_drift_compare"
    determinism = Determinism.DETERMINISTIC
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:a2388dcd96aaddae"
    config_model = BatchDriftCompareConfig
    is_batch_aware = True
    max_batch_rows: int = MAX_BATCH_ROWS
    # Not passthrough-capable: a flush reduces the batch to summary rows, not one row per buffered row.
    flush_emits_one_row_per_buffered_row = False
    flush_may_emit_multiple_rows = True
    usage_when_to_use: str = (
        "Use to compare baseline and comparison cohorts that coexist in the same flushed window, producing "
        "numeric or categorical distribution-difference summaries."
    )
    usage_when_not_to_use: str = (
        "Not for historical drift detection: it does not retain history, does not compute p-values, does not "
        "apply an alert threshold, and does not provide cross-run monitoring."
    )
    example_use: str = """aggregations:
  - name: score_drift
    plugin: batch_drift_compare
    input: cohort_rows
    on_success: output
    on_error: discard
    trigger:
      count: 100
    output_mode: transform
    options:
      cohort_field: cohort
      value_field: score
      value_type: numeric
      baseline_cohort: baseline
      schema:
        mode: observed
"""
    capability_tags: tuple[str, ...] = ("batch", "drift", "comparison")

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Compares baseline and current cohort distributions across a batch.",
                composer_hints=(
                    ComposerHint(
                        "Use output_mode: transform; passthrough requires one emitted row per buffered row. A failed batch applies on_error to every buffered input; discard records quarantine outcomes.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Use batch_drift_compare under aggregations with a trigger; it compares distributions after a batch flush.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        f"An aggregation trigger count above {MAX_BATCH_ROWS} is refused before the run; a flush over "
                        f"{MAX_BATCH_ROWS} buffered rows fails the whole batch (batch_too_large), so do not rely on an "
                        "end-of-source flush (omitted trigger) when the input can exceed it.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "cohort_field and value_field must differ; baseline_cohort defaults to the first-seen cohort.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Set value_type=numeric for mean and KS-style distance, or categorical for category shifts, total variation "
                        "and a chi-square homogeneity statistic over every category seen in either cohort.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Output is cohort comparison rows and does not preserve the original row shape.", requires_tools=frozenset()
                    ),
                ),
            )
        return None

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal config for the ADR-009 backward invariant."""
        return {
            "schema": {"mode": "observed"},
            "cohort_field": "batch_drift_compare_probe_cohort",
            "value_field": "batch_drift_compare_probe_value",
        }

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = BatchDriftCompareConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        self._cohort_field = cfg.cohort_field
        self._value_field = cfg.value_field
        self.declared_numeric_input_fields = frozenset({cfg.value_field}) if cfg.value_type == "numeric" else frozenset()
        self._value_type = cfg.value_type
        self._baseline_cohort = cfg.baseline_cohort
        self.declared_output_fields = _NUMERIC_OUTPUT_FIELDS if cfg.value_type == "numeric" else _CATEGORICAL_OUTPUT_FIELDS

        base_required = set(cfg.schema_config.required_fields or ())
        base_required.update({cfg.cohort_field, cfg.value_field})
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
            "BatchDriftCompare",
            adds_fields=True,
        )
        self._output_schema_config = self._build_output_schema_config(schema_config)

    def _build_output_schema_config(self, schema_config: SchemaConfig) -> SchemaConfig:
        """Describe drift comparison rows without propagating input fields."""
        return SchemaConfig(
            mode="observed",
            fields=None,
            guaranteed_fields=tuple(sorted(self.declared_output_fields)),
            required_fields=None,
            audit_fields=None,
        )

    def created_output_fields(self) -> tuple[FieldDefinition, ...]:
        """The typed table for the configured ``value_type`` (ADR-050)."""
        return _NUMERIC_CREATED_FIELDS if self._value_type == "numeric" else _CATEGORICAL_CREATED_FIELDS

    def backward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        """Exercise the drift output path for the backward invariant."""
        baseline = self._augment_invariant_probe_row(probe, field_name=self._cohort_field, value="baseline")
        baseline = self._augment_invariant_probe_row(baseline, field_name=self._value_field, value=1.0)
        current = self._augment_invariant_probe_row(probe, field_name=self._cohort_field, value="current")
        current = self._augment_invariant_probe_row(current, field_name=self._value_field, value=2.0)
        return [baseline, current]

    @staticmethod
    def _is_non_finite_group_key(value: object) -> bool:
        if type(value) is float:
            return not math.isfinite(value)
        if type(value) is Decimal:
            return not value.is_finite()
        return False

    def _non_finite_group_key_error(self, rows: list[PipelineRow]) -> TransformResult | None:
        """Return an error if any row carries a non-finite cohort key (B4.5-d)."""
        field = self._cohort_field
        return batch_key_error(
            field=field,
            cause="non_finite_group_key",
            indices=(i for i, row in enumerate(rows) if self._is_non_finite_group_key(row[field])),
        )

    def _collect_cohorts(self, rows: list[PipelineRow]) -> list[tuple[Any, list[tuple[int, PipelineRow]]]]:
        """Partition rows by cohort in first-seen order, keeping each row's BATCH index."""
        cohorts: list[tuple[Any, list[tuple[int, PipelineRow]]]] = []
        for row_index, row in enumerate(rows):
            cohort_value = row[self._cohort_field]
            require_scalar_group_key(cohort_value, field=self._cohort_field, row_index=row_index)
            for existing_cohort, cohort_rows in cohorts:
                if same_scalar_bucket_value(cohort_value, existing_cohort):
                    cohort_rows.append((row_index, row))
                    break
            else:
                cohorts.append((cohort_value, [(row_index, row)]))
        return cohorts

    def _numeric_values_for(self, cohort: Any, cohort_rows: list[tuple[int, PipelineRow]]) -> _CohortValues:
        values: list[int | float] = []
        missing_indices: list[int] = []
        non_finite_indices: list[int] = []

        for row_index, row in cohort_rows:
            raw_value = row[self._value_field]
            if raw_value is None:
                missing_indices.append(row_index)
                continue
            # type() rather than isinstance() so bool (an int subclass) is rejected.
            if type(raw_value) is not int and type(raw_value) is not float:
                # BATCH-level failure, not a skip: the whole batch fails with a
                # recorded reason (elspeth-d5034647f0) rather than publishing a
                # drift statistic over a set the operator never specified. The
                # missing and non-finite branches either side keep
                # skip-and-report. Raised here and converted once in `process`,
                # because this helper returns values, not results.
                raise BatchRowTypeError(
                    field=self._value_field,
                    row_index=row_index,
                    expected="numeric (int or float)",
                    found=evidence_type(raw_value),
                )
            if type(raw_value) is float and not math.isfinite(raw_value):
                non_finite_indices.append(row_index)
                continue
            values.append(raw_value)

        return _CohortValues(
            cohort=cohort,
            first_row_index=cohort_rows[0][0],
            total_count=len(cohort_rows),
            values=tuple(values),
            missing_indices=tuple(missing_indices),
            non_finite_indices=tuple(non_finite_indices),
        )

    def _categorical_values_for(self, cohort: Any, cohort_rows: list[tuple[int, PipelineRow]]) -> _CohortValues:
        values: list[CategoricalValue] = []
        missing_indices: list[int] = []

        for row_index, row in cohort_rows:
            raw_value = row[self._value_field]
            if raw_value is None:
                missing_indices.append(row_index)
                continue
            # type() rather than isinstance() so a bool is its own category,
            # never bucketed with the int 1.
            if not any(type(raw_value) is scalar for scalar in (str, int, bool)):
                # BATCH-level failure, not a skip — same disposition as the
                # numeric branch: the whole batch fails with a recorded reason
                # and a missing value keeps skip-and-report.
                raise BatchRowTypeError(
                    field=self._value_field,
                    row_index=row_index,
                    expected="a scalar category (str, int, or bool)",
                    found=evidence_type(raw_value),
                )
            values.append(raw_value)

        return _CohortValues(
            cohort=cohort,
            first_row_index=cohort_rows[0][0],
            total_count=len(cohort_rows),
            values=tuple(values),
            missing_indices=tuple(missing_indices),
        )

    def _values_for(self, cohort: Any, cohort_rows: list[tuple[int, PipelineRow]]) -> _CohortValues:
        if self._value_type == "numeric":
            return self._numeric_values_for(cohort, cohort_rows)
        return self._categorical_values_for(cohort, cohort_rows)

    def _error_for_no_values(self, stats: _CohortValues, *, batch_size: int) -> TransformResult:
        # The cohort is named by the batch rows that make it up, never by its
        # value: the cohort value is row content, and an audit reason records
        # WHICH rows, not what they contain.
        reason: TransformErrorReason = {
            "reason": "validation_failed",
            "cause": "no_valid_values",
            "field": evidence_field(self._value_field),
            "group_by": evidence_field(self._cohort_field),
            "batch_size": evidence_count(batch_size),
            "valid_count": 0,
            "skipped_count": evidence_count(stats.missing_count + stats.non_finite_count),
        }
        attach_row_errors(reason, ("missing_value", stats.missing_indices), ("non_finite_value", stats.non_finite_indices))
        return TransformResult.error(reason, retryable=False)

    @staticmethod
    def _error_for_batch_too_large(*, batch_size: int, max_batch_rows: int) -> TransformResult:
        reason: TransformErrorReason = {
            "reason": "too_many_rows",
            "cause": "batch_too_large",
            "batch_size": evidence_count(batch_size),
            "expected": f"at most {evidence_count(max_batch_rows)} rows",
        }
        return TransformResult.error(reason, retryable=False)

    @staticmethod
    def _require_finite(value: float, *, operation: str) -> float:
        if not math.isfinite(value):
            raise OverflowError(operation)
        return value

    @staticmethod
    def _ks_statistic(left: tuple[int | float, ...], right: tuple[int | float, ...]) -> float:
        left_values = sorted(float(value) for value in left)
        right_values = sorted(float(value) for value in right)
        thresholds = sorted(set(left_values + right_values))
        max_distance = 0.0
        left_index = 0
        right_index = 0
        left_count = len(left_values)
        right_count = len(right_values)
        for threshold in thresholds:
            while left_index < left_count and left_values[left_index] <= threshold:
                left_index += 1
            while right_index < right_count and right_values[right_index] <= threshold:
                right_index += 1
            left_cdf = left_index / left_count
            right_cdf = right_index / right_count
            max_distance = max(max_distance, abs(left_cdf - right_cdf))
        return max_distance

    @staticmethod
    def _categorical_shifts(baseline: _CohortValues, cohort: _CohortValues) -> tuple[list[dict[str, object]], float, float, list[object]]:
        baseline_counts: Counter[ScalarBucketKey] = Counter(scalar_bucket_key(value) for value in baseline.values)
        cohort_counts: Counter[ScalarBucketKey] = Counter(scalar_bucket_key(value) for value in cohort.values)
        values_by_key: dict[ScalarBucketKey, object] = {}
        for value in baseline.values + cohort.values:
            values_by_key.setdefault(scalar_bucket_key(value), value)
        values = list(values_by_key.values())

        shifts: list[dict[str, object]] = []
        total_variation_sum = 0.0
        chi_square = 0.0
        pooled_count = baseline.count + cohort.count
        new_categories: list[object] = []
        for value in values:
            value_key = scalar_bucket_key(value)
            baseline_count = baseline_counts[value_key]
            cohort_count = cohort_counts[value_key]
            baseline_prop = baseline_count / baseline.count
            cohort_prop = cohort_count / cohort.count
            total_variation_sum += abs(baseline_prop - cohort_prop)
            # Pearson's chi-square test of homogeneity over the 2 x k table of
            # every category seen in EITHER cohort. Each cell's expected count
            # is its cohort's size times the category's pooled share. Both
            # cohorts are non-empty and every category in the union was seen
            # at least once, so no expected count is zero: a category new in
            # the cohort (or one the cohort lost) contributes like any other.
            category_count = baseline_count + cohort_count
            for observed, cohort_size in ((baseline_count, baseline.count), (cohort_count, cohort.count)):
                expected = cohort_size * category_count / pooled_count
                chi_square += ((observed - expected) ** 2) / expected
            if baseline_count == 0 and cohort_count > 0:
                new_categories.append(value)
            shifts.append(
                {
                    "value": value,
                    "baseline_count": baseline_count,
                    "cohort_count": cohort_count,
                    "baseline_proportion": baseline_prop,
                    "cohort_proportion": cohort_prop,
                    "proportion_delta": cohort_prop - baseline_prop,
                }
            )

        return shifts, 0.5 * total_variation_sum, chi_square, new_categories

    def _base_result(self, *, baseline: _CohortValues, cohort: _CohortValues, batch_size: int) -> BatchDriftCompareRow:
        return {
            "cohort_field": self._cohort_field,
            "value_field": self._value_field,
            "value_type": self._value_type,
            "baseline_cohort": baseline.cohort,
            "cohort": cohort.cohort,
            "batch_size": batch_size,
            "baseline_total_count": baseline.total_count,
            "cohort_total_count": cohort.total_count,
            "baseline_count": baseline.count,
            "cohort_count": cohort.count,
            "baseline_missing_count": baseline.missing_count,
            "cohort_missing_count": cohort.missing_count,
            "baseline_non_finite_count": baseline.non_finite_count,
            "cohort_non_finite_count": cohort.non_finite_count,
            # The rows left out of the published statistic, by BATCH index
            # (row content stays out), as batch_stats records its skips.
            "baseline_missing_indices": list(baseline.missing_indices),
            "cohort_missing_indices": list(cohort.missing_indices),
            "baseline_non_finite_indices": list(baseline.non_finite_indices),
            "cohort_non_finite_indices": list(cohort.non_finite_indices),
        }

    def _numeric_result(self, *, baseline: _CohortValues, cohort: _CohortValues, batch_size: int) -> BatchDriftCompareRow:
        baseline_values = cast("tuple[int | float, ...]", baseline.values)
        cohort_values = cast("tuple[int | float, ...]", cohort.values)
        baseline_mean = self._require_finite(
            sum(float(value) for value in baseline_values) / baseline.count,
            operation="baseline_mean",
        )
        cohort_mean = self._require_finite(
            sum(float(value) for value in cohort_values) / cohort.count,
            operation="cohort_mean",
        )
        mean_delta = self._require_finite(cohort_mean - baseline_mean, operation="mean_delta")
        ks_statistic = self._require_finite(self._ks_statistic(baseline_values, cohort_values), operation="ks_statistic")
        result = self._base_result(baseline=baseline, cohort=cohort, batch_size=batch_size)
        result.update(
            {
                "baseline_mean": baseline_mean,
                "cohort_mean": cohort_mean,
                "mean_delta": mean_delta,
                "ks_statistic": ks_statistic,
            }
        )
        return result

    def _categorical_result(self, *, baseline: _CohortValues, cohort: _CohortValues, batch_size: int) -> BatchDriftCompareRow:
        shifts, total_variation, chi_square, new_categories = self._categorical_shifts(baseline, cohort)
        result = self._base_result(baseline=baseline, cohort=cohort, batch_size=batch_size)
        result.update(
            {
                "category_shifts": shifts,
                "total_variation": total_variation,
                "chi_square_statistic": chi_square,
                "new_category_count": len(new_categories),
                "new_categories": new_categories,
            }
        )
        return result

    def _comparison_for(
        self,
        *,
        baseline: _CohortValues,
        cohort: _CohortValues,
        batch_size: int,
    ) -> tuple[BatchDriftCompareRow, TransformResult | None]:
        if baseline.count == 0:
            return {}, self._error_for_no_values(baseline, batch_size=batch_size)
        if cohort.count == 0:
            return {}, self._error_for_no_values(cohort, batch_size=batch_size)
        if self._value_type == "numeric":
            try:
                return self._numeric_result(baseline=baseline, cohort=cohort, batch_size=batch_size), None
            except OverflowError as exc:
                operation = str(exc) or "numeric_drift"
                # Both cohorts are named by the batch row where each was first
                # seen, never by their values: a cohort value is row content.
                reason: TransformErrorReason = {
                    "reason": "float_overflow",
                    "operation": operation,
                    "field": evidence_field(self._value_field),
                    "group_by": evidence_field(self._cohort_field),
                    "batch_size": evidence_count(batch_size),
                    "error": (
                        f"{operation} overflowed comparing the cohort first seen in row {evidence_index(cohort.first_row_index)} "
                        f"against the baseline cohort first seen in row {evidence_index(baseline.first_row_index)}"
                    ),
                }
                return {}, TransformResult.error(reason, retryable=False)
        return self._categorical_result(baseline=baseline, cohort=cohort, batch_size=batch_size), None

    def process(  # type: ignore[override] # Batch signature: list[PipelineRow] instead of PipelineRow
        self, rows: list[PipelineRow], ctx: TransformContext
    ) -> TransformResult:
        """Compare baseline and current cohort distributions over a batch."""
        if not rows:
            return TransformResult.error({"reason": "empty_batch"}, retryable=False)
        if len(rows) > self.max_batch_rows:
            return self._error_for_batch_too_large(batch_size=len(rows), max_batch_rows=self.max_batch_rows)

        non_finite_error = self._non_finite_group_key_error(rows)
        if non_finite_error is not None:
            return non_finite_error

        try:
            grouped = self._collect_cohorts(rows)
            cohort_values = [(cohort, self._values_for(cohort, cohort_rows)) for cohort, cohort_rows in grouped]
        except BatchRowTypeError as exc:
            # A wrong-typed value fails the WHOLE batch with a recorded,
            # value-free reason (which row, which field, what was required,
            # what was found); the aggregation's on_error route then carries
            # every buffered row of the batch.
            return TransformResult.error(exc.as_reason(), retryable=False)
        # Only a CONFIGURED baseline can be absent: a first-seen default always
        # matches itself, because the NaN keys that would not were rejected above.
        baseline_cohort = self._baseline_cohort if self._baseline_cohort is not None else cohort_values[0][0]
        baseline = None
        for cohort, values in cohort_values:
            if same_scalar_bucket_value(cohort, baseline_cohort):
                baseline = values
                break
        if baseline is None:
            # `expected` is the configured baseline (operator config, not row
            # data); the cohorts actually seen are row content and are counted,
            # not listed.
            return TransformResult.error(
                {
                    "reason": "validation_failed",
                    "cause": "baseline_cohort_missing",
                    "group_by": evidence_field(self._cohort_field),
                    "expected": excerpt_text(str(baseline_cohort)),
                    "count": evidence_count(len(cohort_values)),
                },
                retryable=False,
            )

        candidates = [(cohort, values) for cohort, values in cohort_values if not same_scalar_bucket_value(cohort, baseline_cohort)]
        if not candidates:
            return TransformResult.error(
                {
                    "reason": "validation_failed",
                    "cause": "insufficient_cohorts",
                    "count": evidence_count(len(cohort_values)),
                },
                retryable=False,
            )

        results: list[BatchDriftCompareRow] = []
        for _cohort, values in candidates:
            comparison, error = self._comparison_for(baseline=baseline, cohort=values, batch_size=len(rows))
            if error is not None:
                return error
            results.append(comparison)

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
