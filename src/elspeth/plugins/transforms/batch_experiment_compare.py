"""Batch experiment comparison transform plugin.

Compares prompt or treatment variants over buffered aggregation batches. The
plugin is intentionally domain-light: upstream rows provide a variant field
and a numeric score field, and this transform emits one comparison row for each
non-baseline variant.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import Field, field_validator, model_validator

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.errors import TransformErrorReason
from elspeth.contracts.evidence_excerpt import evidence_count, evidence_field, evidence_type, excerpt_text
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms._batch_row_types import BatchRowTypeError, attach_row_errors, batch_key_error, require_scalar_group_key
from elspeth.plugins.transforms._scalar_buckets import (
    ConfiguredScalarLabel,
    require_matchable_configured_label,
    same_scalar_bucket_value,
)

type BatchExperimentComparisonRow = dict[str, object]

# Every output field with the type the plugin's code fixes (ADR-050). The
# field names are configured strings and the counts are ints. The variant
# labels are the values as they appear in the rows, carried from the data, so
# they are ``any``. Only int and float scores reach the arithmetic
# (``_stats_for_group`` fails the batch on any other type), so the means and
# the delta are true-division floats. Each statistic that can be undefined is
# emitted None then, never a fabricated 0.0 (B4.5): a stdev at n=1, the
# relative lift over a zero baseline mean, and the standard error, z-score and
# confidence bounds when an arm's variance is undefined or the standard error
# is zero. The ``*_indices`` lists are written only when a row of that group
# was skipped (optional) and are lists the schema DSL has no type for.
_COMPARISON_CREATED_FIELDS: tuple[FieldDefinition, ...] = (
    FieldDefinition("baseline_count", "int"),
    FieldDefinition("baseline_mean", "float"),
    FieldDefinition("baseline_missing_count", "int"),
    FieldDefinition("baseline_non_finite_count", "int"),
    FieldDefinition("baseline_stdev", "float", nullable=True),
    FieldDefinition("baseline_total_count", "int"),
    FieldDefinition("baseline_variant", "any"),
    FieldDefinition("batch_size", "int"),
    FieldDefinition("confidence_95_high", "float", nullable=True),
    FieldDefinition("confidence_95_low", "float", nullable=True),
    FieldDefinition("mean_delta", "float"),
    FieldDefinition("relative_lift", "float", nullable=True),
    FieldDefinition("score_field", "str"),
    FieldDefinition("standard_error", "float", nullable=True),
    FieldDefinition("variant", "any"),
    FieldDefinition("variant_count", "int"),
    FieldDefinition("variant_field", "str"),
    FieldDefinition("variant_mean", "float"),
    FieldDefinition("variant_missing_count", "int"),
    FieldDefinition("variant_non_finite_count", "int"),
    FieldDefinition("variant_stdev", "float", nullable=True),
    FieldDefinition("variant_total_count", "int"),
    FieldDefinition("z_score", "float", nullable=True),
    FieldDefinition("baseline_missing_indices", "any", required=False),
    FieldDefinition("baseline_non_finite_indices", "any", required=False),
    FieldDefinition("variant_missing_indices", "any", required=False),
    FieldDefinition("variant_non_finite_indices", "any", required=False),
)
_COMPARISON_OUTPUT_FIELDS = frozenset(field.name for field in _COMPARISON_CREATED_FIELDS if field.required)


@dataclass(frozen=True, slots=True)
class _VariantStats:
    value: Any
    total_count: int
    values: tuple[int | float, ...]
    missing_indices: tuple[int, ...]
    non_finite_indices: tuple[int, ...]

    @property
    def count(self) -> int:
        return len(self.values)

    @property
    def missing_count(self) -> int:
        return len(self.missing_indices)

    @property
    def non_finite_count(self) -> int:
        return len(self.non_finite_indices)


class BatchExperimentCompareConfig(TransformDataConfig):
    """Configuration for batch experiment comparison transform."""

    variant_field: str = Field(description="Name of the field containing prompt/treatment variant labels")
    score_field: str = Field(description="Name of the numeric outcome field to compare")
    baseline_variant: ConfiguredScalarLabel | None = Field(
        default=None,
        description=(
            "Optional baseline variant label (string, integer, number or boolean), matched by exact type. "
            "When omitted, the first-seen variant is the baseline."
        ),
    )

    @field_validator("variant_field")
    @classmethod
    def _reject_empty_variant_field(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("variant_field must not be empty")
        return v

    @field_validator("score_field")
    @classmethod
    def _reject_empty_score_field(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("score_field must not be empty")
        return v

    @field_validator("baseline_variant")
    @classmethod
    def _reject_unmatchable_baseline_variant(cls, v: str | int | float | bool | None) -> str | int | float | bool | None:
        return require_matchable_configured_label(v, field_name="baseline_variant")

    @model_validator(mode="after")
    def _reject_field_collision(self) -> BatchExperimentCompareConfig:
        if self.variant_field == self.score_field:
            raise ValueError("variant_field and score_field must differ")
        return self


class BatchExperimentCompare(BaseTransform):
    """Compare experiment variants over a batch using mean deltas."""

    name = "batch_experiment_compare"
    determinism = Determinism.DETERMINISTIC
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:b5a990ae165a4839"
    config_model = BatchExperimentCompareConfig
    is_batch_aware = True
    # Not passthrough-capable: a flush reduces the batch to summary rows, not one row per buffered row.
    flush_emits_one_row_per_buffered_row = False
    flush_may_emit_multiple_rows = True
    usage_when_to_use: str = (
        "Use for an unpaired mean, lift, z-score, and normal-bound comparison of numeric experiment variants within one flushed batch."
    )
    usage_when_not_to_use: str = (
        "Not for inferential significance or paired designs: it does not compute a p-value and does not match observations across variants."
    )
    example_use: str = """aggregations:
  - name: prompt_experiment
    plugin: batch_experiment_compare
    input: variant_scores
    on_success: output
    on_error: discard
    trigger:
      count: 100
    output_mode: transform
    options:
      variant_field: prompt_variant
      score_field: score
      baseline_variant: control
      schema:
        mode: observed
"""
    capability_tags: tuple[str, ...] = ("batch", "experiment", "comparison")

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Compares treatment or prompt variants by mean score over an aggregation batch.",
                composer_hints=(
                    ComposerHint(
                        "Use output_mode: transform; passthrough requires one emitted row per buffered row. A failed batch applies on_error to every buffered input; discard records quarantine outcomes.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Use batch_experiment_compare under aggregations with a trigger; it emits one row per non-baseline variant.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "variant_field and score_field must differ; baseline_variant defaults to the first-seen variant.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "score_field must be numeric; rows with missing or non-finite scores are counted in the comparison metadata, "
                        "and a present non-numeric score fails the whole batch.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Output fields are experiment metrics such as mean_delta, relative_lift, and confidence bounds.",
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
            "variant_field": "batch_experiment_compare_probe_variant",
            "score_field": "batch_experiment_compare_probe_score",
        }

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = BatchExperimentCompareConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        self._variant_field = cfg.variant_field
        self._score_field = cfg.score_field
        self.declared_numeric_input_fields = frozenset({cfg.score_field})
        self._baseline_variant = cfg.baseline_variant
        self.declared_output_fields = _COMPARISON_OUTPUT_FIELDS

        base_required = set(cfg.schema_config.required_fields or ())
        base_required.update({cfg.variant_field, cfg.score_field})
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
            "BatchExperimentCompare",
            adds_fields=True,
        )
        self._output_schema_config = self._build_output_schema_config(schema_config)

    def _build_output_schema_config(self, schema_config: SchemaConfig) -> SchemaConfig:
        """Describe comparison rows without propagating input fields."""
        return SchemaConfig(
            mode="observed",
            fields=None,
            guaranteed_fields=tuple(sorted(self.declared_output_fields)),
            required_fields=None,
            audit_fields=None,
        )

    def created_output_fields(self) -> tuple[FieldDefinition, ...]:
        """The typed table above: the same fields on every comparison row (ADR-050)."""
        return _COMPARISON_CREATED_FIELDS

    def backward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        """Exercise the comparison output path for the backward invariant."""
        baseline = self._augment_invariant_probe_row(
            probe,
            field_name=self._variant_field,
            value="baseline",
        )
        baseline = self._augment_invariant_probe_row(
            baseline,
            field_name=self._score_field,
            value=1.0,
        )
        candidate = self._augment_invariant_probe_row(
            probe,
            field_name=self._variant_field,
            value="candidate",
        )
        candidate = self._augment_invariant_probe_row(
            candidate,
            field_name=self._score_field,
            value=2.0,
        )
        return [baseline, candidate]

    @staticmethod
    def _is_non_finite_variant(value: object) -> bool:
        if type(value) is float:
            return not math.isfinite(value)
        if type(value) is Decimal:
            return not value.is_finite()
        return False

    def _non_finite_variant_error(self, rows: list[PipelineRow]) -> TransformResult | None:
        """Return an error if any row carries a non-finite variant key (B4.5-d)."""
        field = self._variant_field
        return batch_key_error(
            field=field,
            cause="non_finite_variant",
            indices=(i for i, row in enumerate(rows) if self._is_non_finite_variant(row[field])),
        )

    def _group_rows(self, rows: list[PipelineRow]) -> list[tuple[Any, list[tuple[int, PipelineRow]]]]:
        """Partition rows by variant while preserving first-seen order."""
        groups: list[tuple[Any, list[tuple[int, PipelineRow]]]] = []
        for row_index, row in enumerate(rows):
            variant_value = row[self._variant_field]
            require_scalar_group_key(variant_value, field=self._variant_field, row_index=row_index)
            for existing_value, grouped_rows in groups:
                if same_scalar_bucket_value(variant_value, existing_value):
                    grouped_rows.append((row_index, row))
                    break
            else:
                groups.append((variant_value, [(row_index, row)]))
        return groups

    def _stats_for_group(self, variant_value: Any, grouped_rows: list[tuple[int, PipelineRow]]) -> _VariantStats:
        values: list[int | float] = []
        missing_indices: list[int] = []
        non_finite_indices: list[int] = []

        for row_index, row in grouped_rows:
            raw_value = row[self._score_field]

            if raw_value is None:
                missing_indices.append(row_index)
                continue

            # A present non-numeric score fails the WHOLE batch; it is neither
            # skipped nor coerced (a str that is not a number is not a number).
            # The None branch above and the non-finite branch below keep
            # skip-and-report (elspeth-d5034647f0). This helper returns values,
            # so it raises and `process` converts the error once. `row_index`
            # is the BATCH index (`_group_rows` carries it), not a group-local one.
            if type(raw_value) is not int and type(raw_value) is not float:
                raise BatchRowTypeError(
                    field=self._score_field,
                    row_index=row_index,
                    expected="numeric (int or float)",
                    found=evidence_type(raw_value),
                )

            if type(raw_value) is float and not math.isfinite(raw_value):
                non_finite_indices.append(row_index)
                continue

            values.append(raw_value)

        return _VariantStats(
            value=variant_value,
            total_count=len(grouped_rows),
            values=tuple(values),
            missing_indices=tuple(missing_indices),
            non_finite_indices=tuple(non_finite_indices),
        )

    def _no_finite_score_error(self, stats: _VariantStats, *, baseline: bool) -> TransformResult:
        # The variant label is row content, so the reason names the grouping
        # and score FIELDS; `row_errors` carries the batch indices that
        # identify the group.
        reason: TransformErrorReason = {
            "reason": "validation_failed",
            "cause": "baseline_has_no_finite_scores" if baseline else "variant_has_no_finite_scores",
            "group_by": evidence_field(self._variant_field),
            "field": evidence_field(self._score_field),
            "total_count": evidence_count(stats.total_count),
            "valid_count": 0,
            "skipped_count": evidence_count(stats.missing_count + stats.non_finite_count),
        }
        attach_row_errors(reason, ("missing_value", stats.missing_indices), ("non_finite_value", stats.non_finite_indices))
        return TransformResult.error(reason, retryable=False)

    @staticmethod
    def _mean(stats: _VariantStats) -> float:
        return sum(stats.values) / stats.count

    @staticmethod
    def _stdev(stats: _VariantStats) -> float | None:
        if stats.count == 1:
            # stdev is undefined at n=1 -- emit None, never 0.0 (B4.5-a)
            return None
        return statistics.stdev(stats.values)

    @staticmethod
    def _require_finite(value: float | None, *, operation: str) -> float | None:
        if value is not None and not math.isfinite(value):
            raise OverflowError(operation)
        return value

    def _comparison_row(
        self,
        *,
        batch_size: int,
        baseline: _VariantStats,
        variant: _VariantStats,
    ) -> tuple[BatchExperimentComparisonRow, TransformResult | None]:
        try:
            baseline_mean = self._require_finite(self._mean(baseline), operation="baseline_mean")
            variant_mean = self._require_finite(self._mean(variant), operation="variant_mean")
            # _stdev returns None at n=1 (undefined); _require_finite propagates None
            baseline_stdev = self._require_finite(self._stdev(baseline), operation="baseline_stdev")
            variant_stdev = self._require_finite(self._stdev(variant), operation="variant_stdev")
            assert baseline_mean is not None
            assert variant_mean is not None

            mean_delta = self._require_finite(variant_mean - baseline_mean, operation="mean_delta")
            assert mean_delta is not None
            relative_lift = None if baseline_mean == 0 else mean_delta / abs(baseline_mean)
            relative_lift = self._require_finite(relative_lift, operation="relative_lift")
            standard_error: float | None
            confidence_95_low: float | None
            confidence_95_high: float | None
            if baseline_stdev is None or variant_stdev is None:
                # At least one arm has n=1, so its variance is UNDEFINED -- the
                # two-sample standard error is undefined too. Emit None rather than
                # coercing the missing stdev to 0.0, which would fabricate a real
                # SE / z-score / CI from a zero-variance assumption (B4.5-b).
                standard_error = None
                z_score = None
                confidence_95_low = None
                confidence_95_high = None
            else:
                variance_term = (baseline_stdev**2 / baseline.count) + (variant_stdev**2 / variant.count)
                standard_error = self._require_finite(math.sqrt(variance_term), operation="standard_error")
                assert standard_error is not None
                z_score = None if standard_error == 0 else mean_delta / standard_error
                z_score = self._require_finite(z_score, operation="z_score")
                # When se==0 the CI is a degenerate point interval -- emit None (B4.5-a)
                if standard_error == 0:
                    confidence_95_low = None
                    confidence_95_high = None
                else:
                    confidence_95_low = self._require_finite(mean_delta - 1.96 * standard_error, operation="confidence_95_low")
                    confidence_95_high = self._require_finite(mean_delta + 1.96 * standard_error, operation="confidence_95_high")
        except OverflowError as exc:
            # Value-free: the variant labels are row content.
            reason: TransformErrorReason = {
                "reason": "float_overflow",
                "operation": str(exc) or "experiment_compare",
                "group_by": evidence_field(self._variant_field),
                "field": evidence_field(self._score_field),
            }
            return {}, TransformResult.error(reason, retryable=False)

        result: BatchExperimentComparisonRow = {
            "variant_field": self._variant_field,
            "score_field": self._score_field,
            "baseline_variant": baseline.value,
            "variant": variant.value,
            "batch_size": batch_size,
            "baseline_count": baseline.count,
            "variant_count": variant.count,
            "baseline_total_count": baseline.total_count,
            "variant_total_count": variant.total_count,
            "baseline_missing_count": baseline.missing_count,
            "variant_missing_count": variant.missing_count,
            "baseline_non_finite_count": baseline.non_finite_count,
            "variant_non_finite_count": variant.non_finite_count,
            "baseline_mean": baseline_mean,
            "variant_mean": variant_mean,
            "baseline_stdev": baseline_stdev,
            "variant_stdev": variant_stdev,
            "mean_delta": mean_delta,
            "relative_lift": relative_lift,
            "standard_error": standard_error,
            "z_score": z_score,
            "confidence_95_low": confidence_95_low,
            "confidence_95_high": confidence_95_high,
        }

        if baseline.missing_indices:
            result["baseline_missing_indices"] = list(baseline.missing_indices)
        if baseline.non_finite_indices:
            result["baseline_non_finite_indices"] = list(baseline.non_finite_indices)
        if variant.missing_indices:
            result["variant_missing_indices"] = list(variant.missing_indices)
        if variant.non_finite_indices:
            result["variant_non_finite_indices"] = list(variant.non_finite_indices)

        return result, None

    def process(  # type: ignore[override] # Batch signature: list[PipelineRow] instead of PipelineRow
        self, rows: list[PipelineRow], ctx: TransformContext
    ) -> TransformResult:
        """Compare experiment variants over a batch."""
        if not rows:
            return TransformResult.error({"reason": "empty_batch"}, retryable=False)

        non_finite_error = self._non_finite_variant_error(rows)
        if non_finite_error is not None:
            return non_finite_error

        try:
            grouped = self._group_rows(rows)
            stats_by_variant: list[_VariantStats] = [
                self._stats_for_group(variant_value, grouped_rows) for variant_value, grouped_rows in grouped
            ]
        except BatchRowTypeError as exc:
            # A wrongly-typed score fails the WHOLE batch with a value-free
            # reason naming the field, the expected and found types and the
            # batch row index. The structural caller owns disposition: an
            # aggregation applies its declared on_error
            # (AggregationExecutor._complete_error_flush records the reason and
            # the DIVERT; RowProcessor.handle_timeout_flush sends every buffered
            # row to the on_error sink, or records it discarded), while a
            # collector turns this into a whole-group failure.
            return TransformResult.error(exc.as_reason(), retryable=False)

        if self._baseline_variant is None:
            # The first-seen variant is the baseline.
            baseline = stats_by_variant[0]
        else:
            configured_baseline = next(
                (stats for stats in stats_by_variant if same_scalar_bucket_value(stats.value, self._baseline_variant)),
                None,
            )
            if configured_baseline is None:
                # `expected` is the CONFIGURED label; the labels the batch did
                # carry are row content and stay out of the reason.
                expected = excerpt_text(str(self._baseline_variant))
                label = repr(expected) if type(self._baseline_variant) is str else expected
                message = f"Baseline variant {label} was not present in the batch."
                if excerpt_text(message) != message:
                    message = "The configured baseline variant was not present in the batch."
                return TransformResult.error(
                    {
                        "reason": "validation_failed",
                        "cause": "baseline_variant_missing",
                        "group_by": evidence_field(self._variant_field),
                        "expected": expected,
                        "message": message,
                    },
                    retryable=False,
                )
            baseline = configured_baseline

        if len(grouped) < 2:
            return TransformResult.error(
                {
                    "reason": "validation_failed",
                    "cause": "insufficient_variants",
                    "count": evidence_count(len(grouped)),
                },
                retryable=False,
            )

        if baseline.count == 0:
            return self._no_finite_score_error(baseline, baseline=True)

        results: list[BatchExperimentComparisonRow] = []
        for variant in stats_by_variant:
            if same_scalar_bucket_value(variant.value, baseline.value):
                continue
            if variant.count == 0:
                return self._no_finite_score_error(variant, baseline=False)
            comparison, error = self._comparison_row(batch_size=len(rows), baseline=baseline, variant=variant)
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
