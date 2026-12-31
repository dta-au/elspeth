"""The time a living worker may keep a row covers the longest call that its transforms state."""

from __future__ import annotations

from typing import Any

import pytest

from elspeth.contracts.batch_runtime import BatchTransformRuntime, TimeBoundedCall
from elspeth.contracts.coordination import DEFAULT_ITEM_STALL_BUDGET_SECONDS
from elspeth.contracts.errors import FrameworkBugError
from elspeth.engine.item_stall import item_stall_seconds
from elspeth.plugins.infrastructure.batching import BatchTransformMixin
from elspeth.plugins.infrastructure.batching.ports import NullOutputPort
from elspeth.plugins.infrastructure.clients.retrieval.azure_search import LONGEST_TOKEN_REQUEST_SECONDS
from elspeth.plugins.infrastructure.local_work import ASSUMED_SLOWEST_BYTES_PER_SECOND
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
        built.connect_output(NullOutputPort(), max_pending=1)
        try:
            assert built.batch_wait_timeout == built.longest_call_seconds
        finally:
            built.shutdown_batch_processing()


def test_a_batch_transform_cannot_wait_longer_than_it_states() -> None:
    class _Unstated(BatchTransformMixin):
        name = "unstated"

    with pytest.raises(FrameworkBugError, match="waits 3601 s for a row but states a longest call of 3600 s"):
        batch = _Unstated()
        batch.init_batch_processing(max_pending=1, output=NullOutputPort(), batch_wait_timeout=3601.0)
        batch.shutdown_batch_processing()  # Only reached when it was accepted: its threads would keep the test process alive.


_TEN_MINUTES_OF_BYTES = 600 * ASSUMED_SLOWEST_BYTES_PER_SECOND
_PAGES: dict[str, Any] = {"http": {"allowed_origins": ["https://example.com"]}, "pagination": {"mode": "link_header"}}


def _with(config: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    merged = dict(config)
    for key, value in changes.items():
        merged[key] = _with(merged.get(key, {}), value) if isinstance(value, dict) else value
    return merged


@pytest.mark.parametrize(
    ("name", "base", "changes", "added"),
    [
        ("web_scrape", {}, {"http": {"timeout": 930}}, 900.0),
        ("web_scrape", {}, {"http": {"max_body_bytes": 10 * 1024 * 1024 + _TEN_MINUTES_OF_BYTES}}, 600.0),
        ("web_scrape", _PAGES, {"pagination": {"max_elapsed_seconds": 3600.0}}, 3480.0),
        ("web_scrape", _PAGES, {"pagination": {"max_total_records": 10_000}}, 90.0),
        ("web_scrape", _PAGES, {"pagination": {"max_total_body_bytes": 10 * 1024 * 1024 + _TEN_MINUTES_OF_BYTES}}, 600.0),
        ("blob_fetch", {}, {"http": {"timeout": 930}}, 900.0),
        ("blob_fetch", {}, {"http": {"max_body_bytes": 10 * 1024 * 1024 + _TEN_MINUTES_OF_BYTES}}, 600.0),
        ("pdf_rasterize", {"max_total_bytes": 1024}, {"max_total_bytes": 1024 + _TEN_MINUTES_OF_BYTES}, 600.0),
        ("azure_ai_search", {}, {"request_timeout": 930.0}, 900.0),
        ("azure_ai_search", {}, {"api_key": None, "use_managed_identity": True}, LONGEST_TOKEN_REQUEST_SECONDS),
    ],
)
def test_a_configured_value_that_allows_a_longer_call_raises_the_stated_time(
    name: str, base: dict[str, Any], changes: dict[str, Any], added: float
) -> None:
    [transform] = [each for each in get_shared_plugin_manager().get_transforms() if each.name == name]
    assert issubclass(transform, TimeBoundedCall)
    config = _with(transform.probe_config(), base)
    before, after = transform(config), transform(_with(config, changes))
    assert isinstance(before, TimeBoundedCall) and isinstance(after, TimeBoundedCall)
    assert after.longest_call_seconds - before.longest_call_seconds == pytest.approx(added)
