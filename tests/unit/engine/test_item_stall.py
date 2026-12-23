"""The time a living worker may keep a row covers the longest call that its transforms state."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from elspeth.contracts.batch_runtime import BatchTransformRuntime, TimeBoundedCall
from elspeth.contracts.coordination import DEFAULT_ITEM_STALL_BUDGET_SECONDS
from elspeth.contracts.errors import FrameworkBugError
from elspeth.engine.item_stall import item_stall_seconds
from elspeth.plugins.infrastructure.batching import BatchTransformMixin
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

# Transforms that work in memory on one row, or only on a batch at the leader.
_QUICK_LOCAL_WORK = {
    "batch_classifier_metrics",
    "batch_data_quality_report",
    "batch_distribution_profile",
    "batch_drift_compare",
    "batch_duplicate_annotator",
    "batch_effect_size",
    "batch_experiment_compare",
    "batch_outlier_annotator",
    "batch_paired_preference",
    "batch_rank",
    "batch_replicate",
    "batch_stats",
    "batch_threshold_summary",
    "batch_top_k",
    "field_mapper",
    "file_inject",
    "keyword_filter",
    "passthrough",
    "reference_join",
    "report_assemble",
    "truncate",
    "type_coerce",
    "value_transform",
}


class _Stated(TimeBoundedCall):
    def __init__(self, seconds: float) -> None:
        self.longest = seconds

    @property
    def longest_call_seconds(self) -> float:
        return self.longest


def test_the_limit_is_the_default_plus_the_longest_stated_call() -> None:
    assert item_stall_seconds([]) == item_stall_seconds([object()]) == DEFAULT_ITEM_STALL_BUDGET_SECONDS == 600.0
    assert item_stall_seconds([_Stated(30.0), object(), _Stated(3600.0), _Stated(90.0)]) == 4200.0


def test_every_shipped_transform_states_its_call_or_does_quick_local_work() -> None:
    transforms = get_shared_plugin_manager().get_transforms()
    silent = {transform.name for transform in transforms if not issubclass(transform, TimeBoundedCall)}
    assert silent == _QUICK_LOCAL_WORK


def _probed() -> list[Any]:
    return [
        pytest.param(transform, id=transform.name)
        for transform in get_shared_plugin_manager().get_transforms()
        if issubclass(transform, TimeBoundedCall)
    ]


@pytest.mark.parametrize("transform", _probed())
def test_a_shipped_transform_states_its_call_as_soon_as_it_is_built(transform: Any) -> None:
    built = transform(transform.probe_config())
    assert 0 < built.longest_call_seconds < 100_000
    if issubclass(transform, BatchTransformRuntime):
        built.connect_output(MagicMock(), max_pending=1)
        try:
            assert built.batch_wait_timeout == built.longest_call_seconds
        finally:
            built.shutdown_batch_processing()


def test_a_batch_transform_cannot_wait_longer_than_it_states() -> None:
    class _Unstated(BatchTransformMixin):
        name = "unstated"

    with pytest.raises(FrameworkBugError, match="waits 3601 s for a row but states a longest call of 3600 s"):
        _Unstated().init_batch_processing(max_pending=1, output=MagicMock(), batch_wait_timeout=3601.0)
