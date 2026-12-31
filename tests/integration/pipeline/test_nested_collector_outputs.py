"""A collector inside a bound region must return one token for its enclosing member."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import PipelineRow
from elspeth.contracts.enums import CollectorGroupFailureReason
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.dag.models import GraphValidationError
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.batch_stats import BatchStats
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize(
    ("plugin", "options"),
    [
        ("batch_replicate", "copies_field: copies"),
        ("batch_stats", "value_field: n\n      group_by: item"),
        ("batch_top_k", "field: item\n      group_by: n"),
        ("batch_distribution_profile", "value_field: n\n      group_by: item"),
        ("batch_rank", "value_field: n\n      output_prefix: score"),
        ("batch_outlier_annotator", "value_field: n\n      output_prefix: score"),
        ("batch_data_quality_report", "inspect_fields: [item, n]"),
        (
            "batch_threshold_summary",
            'value_field: n\n      thresholds: [{{name: low, operator: "<", value: 1}}, {{name: high, operator: ">", value: 2}}]',
        ),
    ],
)
def test_multi_output_collector_rejected_before_either_sibling_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: bool, plugin: str, options: str
) -> None:
    # Release into an inner fork. Its coalesce still delivers one outer_a per
    # release, so the second release would duplicate the enclosing member.
    head = nested._HEAD.rstrip() + nested._INNER_FORK.replace("input: outer_a", "input: stitched").removesuffix("transforms:")
    marks = nested._mark("mark_a1", "inner_a1", "in_a1", "a1") + nested._mark("mark_a2", "inner_a2", "in_a2", "a2")
    body = nested._nested_scope(late_sibling=late, more_transforms=marks).removeprefix(nested._HEAD.rstrip())
    closer = nested._SCOPE_CLOSER.replace("batch_stats", plugin).replace("value_field: n", options)
    pipeline = (
        head.rstrip()
        + body.replace(nested._SCOPE_CLOSER, closer)
        + nested._INNER_COALESCE
        + nested._OUTER_COALESCE.replace("INNER", "merge_inner")
    )
    monkeypatch.setitem(nested._SHAPES, "nested-output", (pipeline, nested._both_collector_items))
    with pytest.raises(GraphValidationError, match=r"stitch.*merge_outer.*exactly one.*Move replication after the merge"):
        env = nested._build(tmp_path, "nested-output")
        env["db"].close()


@pytest.mark.parametrize(
    ("plugin", "options"),
    [
        ("batch_distribution_profile", "value_field: n"),
        ("batch_top_k", "field: n\n      k: 2"),
        ("batch_data_quality_report", "inspect_fields: [n]"),
        ("batch_threshold_summary", 'value_field: n\n      thresholds: [{{name: low, operator: "<", value: 1}}]'),
    ],
)
def test_single_summary_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str, options: str) -> None:
    pipeline = nested._nested_scope(late_sibling=False) + nested._OUTER_COALESCE_OVER_SCOPE
    pipeline = pipeline.replace("batch_stats", plugin).replace("value_field: n", options)
    monkeypatch.setitem(nested._SHAPES, "single-output", (pipeline, nested._both_collector_items))
    env = nested._build(tmp_path, "single-output")
    try:
        nested._run(env, threading.Event())
        assert nested._status(env) == "completed"
    finally:
        env["db"].close()


@pytest.mark.parametrize("count", [0, 1, 2])
def test_nested_flush_checks_actual_success_before_minting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    original = BatchStats.process

    def flush(self: BatchStats, rows: list[PipelineRow], ctx: PluginContext) -> TransformResult:
        result = original(self, rows, ctx)
        assert result.row is not None
        if count == 0:
            return TransformResult.success_empty(success_reason={"action": "processed"})
        return TransformResult.success_multi([result.row] * count, success_reason={"action": "processed"})

    monkeypatch.setattr(BatchStats, "process", flush)
    env = nested._build(tmp_path, "collector-in-coalesce-settled-at-once")
    try:
        nested._run(env, threading.Event())
        with env["db"].connection() as conn:
            groups = nested.group_records_table.c
            releases = conn.execute(select(groups.member_count).where(groups.closes_group_id.is_not(None))).scalars().all()
            failures = conn.execute(select(nested.collector_group_failures_table.c.failure_reason)).scalars().all()
        if count == 1:
            assert releases == [1]
            assert failures == []
            assert nested._status(env) == "completed"
            assert len((tmp_path / "out.jsonl").read_text().splitlines()) == 1
        else:
            assert releases == []
            assert failures == [CollectorGroupFailureReason.COLLECTOR_CONTRACT_VIOLATION.value]
            # The sole input failed the collector contract and had no successful output.
            assert nested._status(env) == "failed"
            assert nested._escalated_losses(env) == [1]
        assert not nested._undecided_tokens(env)
    finally:
        env["db"].close()
