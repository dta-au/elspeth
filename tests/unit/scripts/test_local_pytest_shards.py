"""Scheduling and completion controls for the optional local pytest shards."""

from collections import Counter

import pytest
from scripts.ci_test_shards import LONG_RUN_CASES, DurationProfile
from scripts.local_pytest_shards import plan_shards, validate_reports

_A = "tests/unit/test_a.py::test_first"
_B = "tests/unit/test_a.py::test_second"
_C = "tests/unit/test_c.py::test_same"
_D = "tests/unit/test_d.py::test_same"
_SWEEP = "tests/integration/pipeline/test_stop_probe_sweep.py::test_a_stop_at_any_read_is_equal_resumable_or_declared"


def test_local_shards_cover_original_ids_preserve_file_order_and_balance_load() -> None:
    ids = [_B, _A, _C, _D]
    profile = DurationProfile(4, {_A: 6, _C: 9, _D: 1}, "fixture")
    shards = plan_shards(ids, 2, profile)
    assert sorted(shards) == sorted([[_B, _A], [_C, _D]])
    assert plan_shards(ids, 2, profile) == shards
    assert plan_shards([_A, _B], 10, profile) == [[_A, _B]]


def test_parallelize_the_expensive_pipeline_sweeps_without_scattering_the_other_files() -> None:
    probes = [f"{_SWEEP}[{number}]" for number in range(24)]
    items = [_A, _B, *probes]
    shards = plan_shards(items, 4, DurationProfile(1, dict.fromkeys(probes, 5), "fixture"))
    assert len(shards) == 4
    assert Counter(item for shard in shards for item in shard) == Counter(items)
    for shard in shards:
        assert len(set(shard) & set(probes)) == 6
        assert (_A in shard) == (_B in shard)
        assert shard == [nodeid for nodeid in items if nodeid in shard]


def test_slow_independent_cases_start_first_and_share_no_worker_when_room() -> None:
    sink = "tests/unit/engine/test_sink_effect_returned_record_bound.py::"
    cases = [
        *LONG_RUN_CASES.values(),
        sink + "test_database_effect_attempt_storage_grows_linearly",
        sink + "test_oversized_member_record_ends_response_lost",
    ]
    shards = plan_shards([_A, *cases], len(cases) + 1, DurationProfile(86, {}, "fixture"))
    assert shards[-1] == [_A]
    assert {tuple(group) for group in shards[:-1]} == {(node,) for node in cases}
    assert shards[0] == [LONG_RUN_CASES["protected-formal-recovery"]]


def test_long_cases_keep_their_peers_when_there_is_only_one_shard() -> None:
    proof = LONG_RUN_CASES["no-escape"]
    same_file = proof.split("::")[0] + "::test_related"
    items = [same_file, proof, _A, _B]
    assert plan_shards(items, 1, DurationProfile(86, {}, "fixture")) == [items]


@pytest.mark.parametrize("ids", [[], [_A, _A], ["::test_empty"], ["../test_x.py::bad"]])
def test_local_plan_rejects_invalid_collections(ids: list[str]) -> None:
    with pytest.raises(ValueError):
        plan_shards(ids, 3, DurationProfile(1, {}, "test"))


def test_completed_setup_skip_and_call_skip_are_both_legitimate() -> None:
    validate_reports([_A, _B, _C], {_A: ["setup", "call", "teardown"], _B: ["skipped", "teardown"], _C: ["setup", "call", "teardown"]})


@pytest.mark.parametrize(
    "reports",
    [
        {},
        {_B: ["setup", "call", "teardown"]},
        {_A: ["setup", "call"]},
        {_A: ["setup", "teardown"]},
        {_A: ["setup", "call", "call", "teardown"]},
        {_A: ["skipped", "call", "teardown"]},
        {_A: ["setup", "call", "teardown"], _B: ["skipped", "teardown"]},
    ],
)
def test_incomplete_or_unexpected_reports_cannot_qualify(reports: dict[str, list[str]]) -> None:
    with pytest.raises(ValueError):
        validate_reports([_A], reports)
