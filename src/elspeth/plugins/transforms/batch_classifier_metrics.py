"""Batch classifier metrics transform plugin."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Annotated, Any, Literal, cast

from pydantic import Field, StrictBool, StrictInt, StrictStr, field_validator, model_validator

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.emitted_option import EmittedToOutput
from elspeth.contracts.errors import TransformErrorReason
from elspeth.contracts.evidence_excerpt import evidence_count, evidence_field, evidence_type
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms._batch_row_types import BatchRowTypeError, attach_row_errors
from elspeth.plugins.transforms._scalar_buckets import (
    ScalarBucketKey,
    append_unique_bucket_value,
    same_scalar_bucket_value,
    scalar_bucket_contains,
    scalar_bucket_key,
)

type LabelValue = str | int | bool
type BatchClassifierMetricsRow = dict[str, object]

# Every output field with the type the plugin's code fixes (ADR-050). The field
# names are configured strings, the counts are ints, and every ratio metric is
# a float or None: ``_safe_ratio`` returns ``float(...)`` or None where the
# denominator is zero, and ``_mean_defined`` / ``_weighted_mean_defined``
# divide floats or return None when nothing is defined (an undefined metric is
# never fabricated as 0.0). ``labels``, ``confusion_matrix`` and ``per_label``
# are lists the schema DSL has no type for; ``missing_indices`` is written only
# when a row was skipped (optional).
_BASE_METRIC_CREATED_FIELDS: tuple[FieldDefinition, ...] = (
    FieldDefinition("accuracy", "float", nullable=True),
    FieldDefinition("actual_field", "str"),
    FieldDefinition("batch_size", "int"),
    FieldDefinition("confusion_matrix", "any"),
    FieldDefinition("count", "int"),
    FieldDefinition("labels", "any"),
    FieldDefinition("macro_f1", "float", nullable=True),
    FieldDefinition("macro_precision", "float", nullable=True),
    FieldDefinition("macro_recall", "float", nullable=True),
    FieldDefinition("micro_f1", "float", nullable=True),
    FieldDefinition("micro_precision", "float", nullable=True),
    FieldDefinition("micro_recall", "float", nullable=True),
    FieldDefinition("missing_count", "int"),
    FieldDefinition("per_label", "any"),
    FieldDefinition("predicted_field", "str"),
    FieldDefinition("summary", "str"),
    FieldDefinition("weighted_f1", "float", nullable=True),
    FieldDefinition("missing_indices", "any", required=False),
)
# The binary block, written only when ``positive_label`` is configured; the
# label's own declaration is the configured value's type (``_positive_label_definition``).
_BINARY_METRIC_CREATED_FIELDS: tuple[FieldDefinition, ...] = (
    FieldDefinition("binary_f1", "float", nullable=True),
    FieldDefinition("binary_fn", "int"),
    FieldDefinition("binary_fp", "int"),
    FieldDefinition("binary_precision", "float", nullable=True),
    FieldDefinition("binary_recall", "float", nullable=True),
    FieldDefinition("binary_tn", "int"),
    FieldDefinition("binary_tp", "int"),
)
_BASE_METRIC_FIELDS = frozenset(field.name for field in _BASE_METRIC_CREATED_FIELDS if field.required)
_BINARY_METRIC_FIELDS = frozenset({*(field.name for field in _BINARY_METRIC_CREATED_FIELDS), "positive_label"})
_LABEL_FIELD_TYPES: dict[type, Literal["str", "int", "bool"]] = {str: "str", int: "int", bool: "bool"}


@dataclass(frozen=True, slots=True)
class _LabelPair:
    actual: LabelValue
    predicted: LabelValue


@dataclass(frozen=True, slots=True)
class _PerLabelStats:
    label: LabelValue
    tp: int
    fp: int
    fn: int
    tn: int
    support: int
    # None marks a metric that is UNDEFINED for this label (a 0/0 ratio — e.g. a label
    # that was never predicted has undefined precision). None is honest absence, not a
    # fabricated 0.0: an auditor can distinguish "model predicted this label and was
    # always wrong" (0.0) from "model never predicted this label" (None).
    precision: float | None
    recall: float | None
    f1: float | None

    def to_row(self) -> dict[str, object]:
        return {
            "label": self.label,
            "tp": self.tp,
            "fp": self.fp,
            "fn": self.fn,
            "tn": self.tn,
            "support": self.support,
            "precision": self.precision,
            "recall": self.recall,
            "f1": self.f1,
        }


class BatchClassifierMetricsConfig(TransformDataConfig):
    """Configuration for batch classifier metrics transform."""

    actual_field: Annotated[
        str,
        EmittedToOutput("batch_classifier_metrics writes this configured input-field name into each metrics row and its summary text"),
    ] = Field(description="Name of the field containing ground-truth labels")
    predicted_field: Annotated[
        str,
        EmittedToOutput("batch_classifier_metrics writes this configured input-field name into each metrics row and its summary text"),
    ] = Field(description="Name of the field containing predicted labels")
    # Strict members: label identity is type-strict and data labels refuse
    # float, so 1.0 must be refused here rather than lax-coerced to int 1.
    positive_label: Annotated[
        StrictStr | StrictInt | StrictBool | None,
        EmittedToOutput(
            "batch_classifier_metrics writes this label back into the emitted metrics row, "
            "and it reaches the durable audit config snapshot unconditionally"
        ),
    ] = Field(
        default=None,
        description="Optional positive label for binary precision/recall/F1 metrics.",
    )

    @field_validator("actual_field")
    @classmethod
    def _reject_empty_actual_field(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("actual_field must not be empty")
        return v

    @field_validator("predicted_field")
    @classmethod
    def _reject_empty_predicted_field(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("predicted_field must not be empty")
        return v

    @field_validator("positive_label")
    @classmethod
    def _reject_empty_positive_label(cls, v: str | int | bool | None) -> str | int | bool | None:
        if type(v) is str and not v.strip():
            raise ValueError("positive_label must not be empty")
        return v

    @model_validator(mode="after")
    def _reject_field_collision(self) -> BatchClassifierMetricsConfig:
        if self.actual_field == self.predicted_field:
            raise ValueError("actual_field and predicted_field must differ")
        return self


class BatchClassifierMetrics(BaseTransform):
    """Compute classifier confusion matrix and F-score metrics over a batch.

    Phase 6A B6 — opts into Phase 6B's narrative-mode result rendering via
    ``capability_tags = ("narrative-summary",)``. The frontend reads this tag
    on the catalog response and, when set, renders the run result as a
    narrative panel (consuming any Phase 5b interpretation events as an
    overlay) rather than the default tabular preview. The wire contract for
    the tag is: the transform's output schema must include a ``summary`` field
    that the narrative renderer surfaces.
    """

    name = "batch_classifier_metrics"
    determinism = Determinism.DETERMINISTIC
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:d8e62a0a28cafe50"
    config_model = BatchClassifierMetricsConfig
    is_batch_aware = True
    # Not passthrough-capable: a flush reduces the batch to summary rows, not one row per buffered row.
    flush_emits_one_row_per_buffered_row = False
    usage_when_to_use: str = (
        "Use when rows carry actual and predicted scalar labels and each flushed window should emit confusion, "
        "accuracy, precision/recall, and F1 metrics; None pairs are excluded."
    )
    usage_when_not_to_use: str = (
        "Not for score-to-label conversion or per-row classification; convert model scores to labels upstream "
        "before computing these batch metrics."
    )
    example_use: str = """aggregations:
  - name: classifier_metrics
    plugin: batch_classifier_metrics
    input: labelled_rows
    on_success: output
    on_error: discard
    trigger:
      count: 100
    output_mode: transform
    options:
      actual_field: actual_label
      predicted_field: predicted_label
      positive_label: pass
      schema:
        mode: observed
"""
    capability_tags: tuple[str, ...] = ("batch", "classification", "narrative-summary")

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Computes classifier accuracy, confusion counts, and precision/recall/F1 metrics for a batch.",
                composer_hints=(
                    ComposerHint(
                        "Use output_mode: transform; passthrough requires one emitted row per buffered row. A failed batch applies on_error to every buffered input; discard records quarantine outcomes.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Use batch_classifier_metrics under aggregations with a trigger; it emits metric summary rows.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint("actual_field and predicted_field must be distinct scalar label fields.", requires_tools=frozenset()),
                    ComposerHint(
                        "Set positive_label only for binary metrics; macro, micro, and weighted metrics are always computed.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Output is classifier metrics, not per-row predictions; downstream fields should reference the metric keys.",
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
            "actual_field": "batch_classifier_metrics_probe_actual",
            "predicted_field": "batch_classifier_metrics_probe_predicted",
        }

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = BatchClassifierMetricsConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        self._actual_field = cfg.actual_field
        self._predicted_field = cfg.predicted_field
        self._positive_label = cfg.positive_label

        declared_output_fields = set(_BASE_METRIC_FIELDS)
        if cfg.positive_label is not None:
            declared_output_fields.update(_BINARY_METRIC_FIELDS)
        self.declared_output_fields = frozenset(declared_output_fields)

        base_required = set(cfg.schema_config.required_fields or ())
        base_required.update({cfg.actual_field, cfg.predicted_field})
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
            "BatchClassifierMetrics",
            adds_fields=True,
        )
        self._output_schema_config = self._build_output_schema_config(schema_config)

    def _build_output_schema_config(self, schema_config: SchemaConfig) -> SchemaConfig:
        """Describe metric output without propagating input fields."""
        return SchemaConfig(
            mode="observed",
            fields=None,
            guaranteed_fields=tuple(sorted(self.declared_output_fields)),
            required_fields=None,
            audit_fields=None,
        )

    def created_output_fields(self) -> tuple[FieldDefinition, ...]:
        """The typed tables above; the binary block only when ``positive_label`` is configured (ADR-050).

        ``positive_label`` is written back exactly as configured, so its type
        is the configured value's type (``str``, ``int`` or ``bool`` — the
        config model admits no other), fixed before the first row.
        """
        if self._positive_label is None:
            return _BASE_METRIC_CREATED_FIELDS
        return (
            *_BASE_METRIC_CREATED_FIELDS,
            *_BINARY_METRIC_CREATED_FIELDS,
            FieldDefinition("positive_label", _LABEL_FIELD_TYPES[type(self._positive_label)]),
        )

    def backward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        """Exercise the metric output path for the backward invariant."""
        row = self._augment_invariant_probe_row(
            probe,
            field_name=self._actual_field,
            value="yes",
        )
        row = self._augment_invariant_probe_row(
            row,
            field_name=self._predicted_field,
            value="yes",
        )
        return [row]

    @staticmethod
    def _validate_label(value: object, *, field_name: str, row_index: int) -> LabelValue:
        # A wrong-typed label fails the WHOLE batch (elspeth-d5034647f0): a
        # confusion matrix over the surviving pairs would publish metrics over a
        # set the operator never specified. A None label is a different fact — a
        # missing pair, skipped and reported by the caller before this check.
        # Raised here and converted once in `process` because this helper
        # returns a value, not a result. No coercion: a float label is rejected,
        # never rounded or stringified into one of the accepted types.
        if not any(type(value) is scalar for scalar in (str, int, bool)):
            raise BatchRowTypeError(
                field=field_name,
                row_index=row_index,
                expected="a scalar label (str, int, or bool)",
                found=evidence_type(value),
            )
        return cast(LabelValue, value)

    def _collect_pairs(self, rows: list[PipelineRow]) -> tuple[list[_LabelPair], list[int]]:
        pairs: list[_LabelPair] = []
        missing_indices: list[int] = []

        for row_index, row in enumerate(rows):
            actual_value = row[self._actual_field]
            predicted_value = row[self._predicted_field]
            if actual_value is None or predicted_value is None:
                missing_indices.append(row_index)
                continue

            actual = self._validate_label(actual_value, field_name=self._actual_field, row_index=row_index)
            predicted = self._validate_label(predicted_value, field_name=self._predicted_field, row_index=row_index)
            pairs.append(_LabelPair(actual=actual, predicted=predicted))

        return pairs, missing_indices

    @staticmethod
    def _labels_for(pairs: list[_LabelPair]) -> list[LabelValue]:
        labels: list[LabelValue] = []
        for pair in pairs:
            append_unique_bucket_value(labels, pair.actual)
            append_unique_bucket_value(labels, pair.predicted)
        return labels

    @staticmethod
    def _safe_ratio(numerator: int | float, denominator: int | float) -> float | None:
        # A 0/0 ratio is UNDEFINED, not zero. Returning None preserves that distinction
        # (fabrication test: a downstream consumer can tell "real 0" from "no data");
        # returning 0.0 would fabricate a value the data does not support.
        if denominator == 0:
            return None
        return float(numerator / denominator)

    @classmethod
    def _f1(cls, precision: float | None, recall: float | None) -> float | None:
        # F1 is undefined when either component is undefined, or when precision+recall
        # is 0 (both zero -> _safe_ratio returns None).
        if precision is None or recall is None:
            return None
        return cls._safe_ratio(2 * precision * recall, precision + recall)

    @staticmethod
    def _mean_defined(values: list[float | None]) -> float | None:
        """Unweighted mean over the DEFINED (non-None) values, or None if all undefined.

        Macro averages exclude labels whose per-label metric is undefined rather than
        treating them as 0.0 — averaging in a fabricated 0.0 would understate the metric
        and assert a value the data never supported.
        """
        defined = [v for v in values if v is not None]
        if not defined:
            return None
        return sum(defined) / len(defined)

    @staticmethod
    def _weighted_mean_defined(value_weight_pairs: list[tuple[float | None, int]]) -> float | None:
        """Support-weighted mean over DEFINED values, or None if no defined contributor.

        A label with an undefined metric contributes neither to the numerator nor the
        denominator, so the weighting stays honest for the labels that do have a value.
        """
        numerator = 0.0
        denominator = 0
        for value, weight in value_weight_pairs:
            if value is None:
                continue
            numerator += value * weight
            denominator += weight
        if denominator == 0:
            return None
        return numerator / denominator

    @staticmethod
    def _format_metric(value: float | None) -> str:
        if value is None:
            return "undefined"
        return f"{value:.3f}"

    def _per_label_metrics(
        self,
        *,
        labels: list[LabelValue],
        pairs: list[_LabelPair],
        confusion: Counter[tuple[ScalarBucketKey, ScalarBucketKey]],
    ) -> list[_PerLabelStats]:
        metrics: list[_PerLabelStats] = []
        total_count = len(pairs)
        for label in labels:
            label_key = scalar_bucket_key(label)
            tp = confusion[(label_key, label_key)]
            fp = sum(count for (actual, predicted), count in confusion.items() if actual != label_key and predicted == label_key)
            fn = sum(count for (actual, predicted), count in confusion.items() if actual == label_key and predicted != label_key)
            tn = total_count - tp - fp - fn
            precision = self._safe_ratio(tp, tp + fp)
            recall = self._safe_ratio(tp, tp + fn)
            metrics.append(
                _PerLabelStats(
                    label=label,
                    tp=tp,
                    fp=fp,
                    fn=fn,
                    tn=tn,
                    support=tp + fn,
                    precision=precision,
                    recall=recall,
                    f1=self._f1(precision, recall),
                )
            )
        return metrics

    @staticmethod
    def _confusion_matrix_rows(
        *,
        labels: list[LabelValue],
        confusion: Counter[tuple[ScalarBucketKey, ScalarBucketKey]],
    ) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for actual in labels:
            for predicted in labels:
                count = confusion[(scalar_bucket_key(actual), scalar_bucket_key(predicted))]
                if count:
                    rows.append({"actual": actual, "predicted": predicted, "count": count})
        return rows

    def _positive_label_type_mismatch_error(self, labels: list[LabelValue]) -> TransformResult | None:
        """Fail the batch when the positive label is present under another type.

        Label identity is type-strict (True is not 1), so a configured
        positive_label of '1' or True against int labels would be "absent" and
        every actual positive would be counted as a true negative: a plausible
        all-negative result that is wrong. A label equal by value or by text
        but of a different type is a misconfiguration, so the batch fails. The
        reason names the two TYPES only, never a label value.
        """
        positive = self._positive_label
        for label in labels:
            if label == positive or str(label) == str(positive):
                reason: TransformErrorReason = {
                    "reason": "validation_failed",
                    "cause": "positive_label_type_mismatch",
                    "field": evidence_field(self._actual_field),
                    "expected": evidence_type(positive),
                    "actual_type": evidence_type(label),
                    "error": (
                        f"positive_label is a {evidence_type(positive)} but the batch carries an equal "
                        f"{evidence_type(label)} label; labels match by exact type"
                    ),
                }
                return TransformResult.error(reason, retryable=False)
        return None

    def _build_result_row(
        self,
        *,
        batch_size: int,
        pairs: list[_LabelPair],
        missing_indices: list[int],
    ) -> tuple[BatchClassifierMetricsRow, TransformResult | None]:
        labels = self._labels_for(pairs)
        if self._positive_label is not None and not scalar_bucket_contains(labels, self._positive_label):
            mismatch_error = self._positive_label_type_mismatch_error(labels)
            if mismatch_error is not None:
                return {}, mismatch_error
            # A configured positive_label absent from the batch is legitimate data,
            # not a config fault: rare-positive monitoring (fraud/defects) expects
            # all-negative batches. Include it as a label so its binary metrics come
            # out honestly as tp=0/fn=0/tn=count with precision/recall=None, instead
            # of erroring (plugins review Batch 3 item 11). Macro/micro aggregates
            # exclude its None metrics, so they are unaffected.
            append_unique_bucket_value(labels, self._positive_label)

        confusion: Counter[tuple[ScalarBucketKey, ScalarBucketKey]] = Counter()
        for pair in pairs:
            key = (scalar_bucket_key(pair.actual), scalar_bucket_key(pair.predicted))
            confusion[key] += 1

        count = len(pairs)
        correct = sum(1 for pair in pairs if same_scalar_bucket_value(pair.actual, pair.predicted))
        accuracy = self._safe_ratio(correct, count)
        per_label = self._per_label_metrics(labels=labels, pairs=pairs, confusion=confusion)

        # Macro = unweighted mean over labels with DEFINED metrics; weighted = mean over
        # defined per-label f1 weighted by support. Undefined (None) per-label values are
        # excluded rather than counted as 0.0 (see _mean_defined / _weighted_mean_defined).
        macro_precision = self._mean_defined([entry.precision for entry in per_label])
        macro_recall = self._mean_defined([entry.recall for entry in per_label])
        macro_f1 = self._mean_defined([entry.f1 for entry in per_label])
        weighted_f1 = self._weighted_mean_defined([(entry.f1, entry.support) for entry in per_label])

        micro_tp = sum(entry.tp for entry in per_label)
        micro_fp = sum(entry.fp for entry in per_label)
        micro_fn = sum(entry.fn for entry in per_label)
        micro_precision = self._safe_ratio(micro_tp, micro_tp + micro_fp)
        micro_recall = self._safe_ratio(micro_tp, micro_tp + micro_fn)
        micro_f1 = self._f1(micro_precision, micro_recall)

        result: BatchClassifierMetricsRow = {
            "actual_field": self._actual_field,
            "predicted_field": self._predicted_field,
            "batch_size": batch_size,
            "count": count,
            "missing_count": len(missing_indices),
            "labels": labels,
            "confusion_matrix": self._confusion_matrix_rows(labels=labels, confusion=confusion),
            "per_label": [entry.to_row() for entry in per_label],
            "accuracy": accuracy,
            "macro_precision": macro_precision,
            "macro_recall": macro_recall,
            "macro_f1": macro_f1,
            "weighted_f1": weighted_f1,
            "micro_precision": micro_precision,
            "micro_recall": micro_recall,
            "micro_f1": micro_f1,
            "summary": (
                f"Classifier metrics for {self._actual_field} vs {self._predicted_field}: "
                f"{batch_size} rows, {count} valid label pairs, {correct} correct, "
                f"accuracy {self._format_metric(accuracy)}, macro F1 {self._format_metric(macro_f1)}, "
                f"micro F1 {self._format_metric(micro_f1)}."
            ),
        }

        if missing_indices:
            result["missing_indices"] = missing_indices

        if self._positive_label is not None:
            positive_metrics = next(entry for entry in per_label if same_scalar_bucket_value(entry.label, self._positive_label))
            result.update(
                {
                    "positive_label": self._positive_label,
                    "binary_tp": positive_metrics.tp,
                    "binary_fp": positive_metrics.fp,
                    "binary_fn": positive_metrics.fn,
                    "binary_tn": positive_metrics.tn,
                    "binary_precision": positive_metrics.precision,
                    "binary_recall": positive_metrics.recall,
                    "binary_f1": positive_metrics.f1,
                }
            )

        return result, None

    def process(  # type: ignore[override] # Batch signature: list[PipelineRow] instead of PipelineRow
        self, rows: list[PipelineRow], ctx: TransformContext
    ) -> TransformResult:
        """Compute classifier metrics over a batch."""
        if not rows:
            return TransformResult.error({"reason": "empty_batch"}, retryable=False)

        try:
            pairs, missing_indices = self._collect_pairs(rows)
        except BatchRowTypeError as exc:
            # The batch fails with a value-free reason naming the field, the
            # expected and found types and the batch row index. The structural
            # caller owns disposition: an aggregation applies its declared
            # on_error (AggregationExecutor._complete_error_flush records the
            # reason; RowProcessor.handle_timeout_flush sends every buffered row
            # to the on_error sink, or records it discarded), while a collector
            # turns this into a whole-group failure.
            return TransformResult.error(exc.as_reason(), retryable=False)
        if not pairs:
            reason: TransformErrorReason = {
                "reason": "validation_failed",
                "cause": "no_valid_label_pairs",
                "batch_size": evidence_count(len(rows)),
                "valid_count": 0,
                "skipped_count": evidence_count(len(missing_indices)),
            }
            attach_row_errors(reason, ("missing_label", missing_indices))
            return TransformResult.error(
                reason,
                retryable=False,
            )

        result, error = self._build_result_row(batch_size=len(rows), pairs=pairs, missing_indices=missing_indices)
        if error is not None:
            return error

        output_contract = self._batch_output_contract(result)
        fields_added = [field.normalized_name for field in output_contract.fields]
        return TransformResult.success(
            PipelineRow(result, output_contract),
            success_reason={"action": "processed", "fields_added": fields_added},
        )

    def close(self) -> None:
        """No resources to release."""
        pass
