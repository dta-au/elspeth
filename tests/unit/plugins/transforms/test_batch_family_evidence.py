"""Batch diagnostic counts survive both evidence writers, even above their width."""

from __future__ import annotations

import pytest

from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
from elspeth.contracts.errors import TransformErrorReason
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT, scrub_transform_error_reason
from elspeth.core.landscape.data_flow.transform_evidence import scrub_transform_evidence
from elspeth.plugins.transforms.batch_classifier_metrics import BatchClassifierMetrics
from elspeth.plugins.transforms.batch_distribution_profile import BatchDistributionProfile
from elspeth.plugins.transforms.batch_drift_compare import BatchDriftCompare
from elspeth.plugins.transforms.batch_effect_size import BatchEffectSize
from elspeth.plugins.transforms.batch_experiment_compare import BatchExperimentCompare
from elspeth.plugins.transforms.batch_outlier_annotator import BatchOutlierAnnotator
from elspeth.plugins.transforms.batch_paired_preference import BatchPairedPreference
from elspeth.plugins.transforms.batch_rank import BatchRank
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from elspeth.plugins.transforms.batch_stats import BatchStats
from elspeth.plugins.transforms.batch_threshold_summary import BatchThresholdSummary
from elspeth.plugins.transforms.batch_top_k import BatchTopK
from elspeth.testing import make_pipeline_row, make_row
from tests.fixtures.factories import make_context

_WIDTH = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_width
_COUNTS = (_WIDTH, _WIDTH + 1, 2048)


def _check(reason: TransformErrorReason, expected: list[tuple[int, str]]) -> None:
    assert reason["row_errors"] == [{"row_index": i, "reason": code} for i, code in expected[:_WIDTH]]
    if len(expected) > _WIDTH:
        assert reason["row_errors_omitted"] == len(expected) - _WIDTH
    else:
        assert "row_errors_omitted" not in reason
    assert scrub_transform_error_reason(reason) == reason
    assert scrub_transform_evidence(reason, reason["reason"]) == reason


@pytest.mark.parametrize("count", _COUNTS)
@pytest.mark.parametrize(
    "plugin",
    [
        BatchClassifierMetrics,
        BatchStats,
        BatchDistributionProfile,
        BatchThresholdSummary,
        BatchOutlierAnnotator,
        BatchDriftCompare,
        BatchEffectSize,
        BatchExperimentCompare,
    ],
)
def test_missing_values_and_non_finite_values_share_one_sample(plugin, count: int) -> None:
    cfg = plugin.probe_config()
    transform = plugin(cfg)
    if plugin is BatchClassifierMetrics:
        rows = [make_row({cfg["actual_field"]: None, cfg["predicted_field"]: 1})] * count
        expected = [(i, "missing_label") for i in range(count)]
    else:
        field = cfg["score_field"] if "score_field" in cfg else cfg["value_field"]
        group = {cfg[key]: "A" for key in ("cohort_field", "variant_field") if key in cfg}
        # The existing reason orders missing values before non-finite values,
        # independent of the order of the input rows.
        rows = [make_row({field: float("inf"), **group})] * (count - 1) + [make_row({field: None, **group})]
        if group:
            rows.append(make_row({field: 1, next(iter(group)): "B"}))
        expected = [(count - 1, "missing_value")] + [(i, "non_finite_value") for i in range(count - 1)]
    result = transform.process(rows, make_context())
    assert result.status == "error" and result.retryable is False
    assert result.reason["skipped_count"] == count
    _check(result.reason, expected)


@pytest.mark.parametrize("count", _COUNTS)
@pytest.mark.parametrize(
    "plugin",
    [BatchStats, BatchTopK, BatchDistributionProfile, BatchDriftCompare, BatchEffectSize, BatchExperimentCompare, BatchPairedPreference],
)
def test_non_finite_keys_retain_only_first_diagnostics(plugin, count: int) -> None:
    cfg = plugin.probe_config()
    if "variant_field" in cfg:
        key, cause = cfg["variant_field"], "non_finite_variant"
    elif "cohort_field" in cfg:
        key, cause = cfg["cohort_field"], "non_finite_group_key"
    else:
        cfg["group_by"] = "group"
        key, cause = "group", "non_finite_group_key"
    transform = plugin(cfg)
    fields = {name: 1 for name in cfg.values() if type(name) is str}
    rows = [make_row(fields)] + [make_row({**fields, key: float("inf")})] * count
    result = transform.process(rows, make_context())
    assert result.status == "error" and result.retryable is False
    assert result.reason["cause"] == cause
    _check(result.reason, [(i + 1, cause) for i in range(count)])


@pytest.mark.parametrize("count", _COUNTS)
def test_duplicate_variants_sample_in_global_row_order(count: int) -> None:
    cfg = BatchPairedPreference.probe_config()
    rows = [make_row({cfg["pair_field"]: i % 2, cfg["variant_field"]: "A", cfg["score_field"]: 1}) for i in range(count + 2)]
    result = BatchPairedPreference(cfg).process(rows, make_context())
    assert result.status == "error" and result.reason is not None
    _check(result.reason, [(i + 2, "duplicate_variant_in_pair") for i in range(count)])


@pytest.mark.parametrize("count", _COUNTS)
def test_all_non_finite_legacy_indices_are_diagnostics(count: int) -> None:
    cfg = BatchStats.probe_config()
    rows = [make_row({cfg["value_field"]: float("inf")})] * count
    result = BatchStats(cfg).process(rows, make_context())
    assert result.status == "error" and result.reason is not None
    reason = result.reason
    assert reason["reason"] == "all_non_finite"
    assert reason["skipped_non_finite"] == reason["batch_size"] == count
    assert reason["skipped_non_finite_indices"] == list(range(_WIDTH))
    if count > _WIDTH:
        assert reason["skipped_non_finite_indices_omitted"] == count - _WIDTH
    else:
        assert "skipped_non_finite_indices_omitted" not in reason
    assert scrub_transform_error_reason(reason) == reason
    assert scrub_transform_evidence(reason, reason["reason"]) == reason


def test_successful_statistics_keep_all_output_indices() -> None:
    cfg = BatchStats.probe_config()
    field = cfg["value_field"]
    rows = [make_row({field: 1})] + [make_row({field: float("inf")})] * (_WIDTH + 1)
    result = BatchStats(cfg).process(rows, make_context())
    assert result.status == "success" and result.row is not None
    assert list(result.row["skipped_non_finite_indices"]) == list(range(1, _WIDTH + 2))


@pytest.mark.parametrize(
    ("plugin", "key"),
    [
        (BatchClassifierMetrics, "actual_field"),
        (BatchStats, "value_field"),
        (BatchRank, "value_field"),
        (BatchDistributionProfile, "value_field"),
        (BatchDriftCompare, "value_field"),
        (BatchEffectSize, "score_field"),
        (BatchExperimentCompare, "score_field"),
        (BatchPairedPreference, "score_field"),
        (BatchReplicate, "copies_field"),
        (BatchThresholdSummary, "value_field"),
        (BatchOutlierAnnotator, "value_field"),
        (BatchTopK, "field"),
    ],
)
def test_wrong_type_name_cannot_impersonate_an_accepted_builtin(plugin, key: str) -> None:
    cfg = plugin.probe_config()
    field = cfg[key]
    # A user-defined type can have the same display name as an admitted type.
    wrong_value = type("int", (), {})()
    fields = {cfg[name]: "A" for name in ("variant_field", "cohort_field", "pair_field", "predicted_field") if name in cfg}
    row = make_pipeline_row({field: wrong_value, **fields})
    result = plugin(cfg).process([row], make_context())
    assert result.status == "error" and result.reason is not None
    assert result.reason["error_type"] == "wrong_type"
    assert result.reason["actual_type"] == "other"
    assert result.reason["field"] == field


@pytest.mark.parametrize("plugin", [BatchStats, BatchDistributionProfile, BatchEffectSize, BatchExperimentCompare, BatchDriftCompare])
def test_group_diagnostics_use_a_bounded_label_after_lookup(plugin) -> None:
    cfg = plugin.probe_config()
    field = cfg["score_field"] if "score_field" in cfg else cfg["value_field"]
    group = "group_" + "x" * 201
    key = next((name for name in ("variant_field", "cohort_field") if name in cfg), "group_by")
    cfg[key] = group
    rows = [make_row({field: None, group: "A"}), make_row({field: 1, group: "B"})]
    result = plugin(cfg).process(rows, make_context())
    assert result.status == "error" and result.reason is not None
    assert result.reason["group_by"] == "<invalid-field>"
    assert group not in str(result.reason)
    assert result.reason["row_errors"] == [{"row_index": 0, "reason": "missing_value"}]


def test_mixed_replicate_bounds_only_the_diagnostic_label() -> None:
    cfg = BatchReplicate.probe_config()
    field = "copies_" + "x" * 201
    cfg["copies_field"] = field
    rows = [make_row({field: copies}) for copies in (0, 2, 0)]
    result = BatchReplicate(cfg).process(rows, make_context())
    assert result.rows is not None and [row[field] for row in result.rows] == [2, 2]
    assert result.success_reason is not None
    metadata = result.success_reason["metadata"]
    assert list(metadata["quarantined_indices"]) == [0, 2]
    assert metadata["quarantined_count"] == 2
    assert [detail["field"] for detail in metadata["quarantined"]] == ["<invalid-field>", "<invalid-field>"]


@pytest.mark.parametrize("plugin", [BatchRank, BatchOutlierAnnotator, BatchDriftCompare, BatchPairedPreference])
def test_overflow_diagnostic_requires_canonical_batch_count(plugin) -> None:
    with pytest.raises(ValueError, match="count"):
        plugin._error_for_batch_too_large(batch_size=2**53, max_batch_rows=4096)


@pytest.mark.parametrize("plugin", [BatchEffectSize, BatchExperimentCompare, BatchDriftCompare, BatchPairedPreference])
@pytest.mark.parametrize(
    ("baseline", "expected"),
    [("x" * 201, "x" * 160 + "… (cut from 201 characters)"), ("x" * 191 + " sk-" + "a" * 32, REDACTED_SECRET_TEXT)],
    ids=["long", "redacted"],
)
def test_only_displayed_baseline_is_bounded(plugin, baseline: str, expected: str) -> None:
    cfg = plugin.probe_config()
    cohort = "cohort_field" in cfg
    cfg["baseline_cohort" if cohort else "baseline_variant"] = baseline
    variant = cfg["cohort_field" if cohort else "variant_field"]
    score = cfg["value_field" if cohort else "score_field"]
    pair = {cfg["pair_field"]: 1} if "pair_field" in cfg else {}
    transform = plugin(cfg)
    # A shared 200-character prefix is not a baseline match.
    rows = [make_row({variant: label, score: 1, **pair}) for label in (baseline[:200], "other")]
    result = transform.process(rows, make_context())
    assert result.status == "error" and result.reason is not None
    assert result.reason["cause"] == ("baseline_cohort_missing" if cohort else "baseline_variant_missing")
    assert result.reason["expected"] == expected
    assert expected not in [row[variant] for row in rows]
    if "message" in result.reason:
        assert len(result.reason["message"]) <= 200
        assert "sk-" not in result.reason["message"]
