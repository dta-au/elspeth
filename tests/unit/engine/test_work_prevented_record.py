"""The run's work-prevented record is set only where a stop kept work in hand from running."""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.engine.admission import OwedWork, WorkPrevented, work_was_prevented
from elspeth.engine.orchestrator.leader_drain import _record_cut_end_of_input_pass, drain_late_work_to_sinks
from elspeth.engine.orchestrator.types import ExecutionCounters
from tests.unit.engine.test_scheduler_drain_characterization import (
    LEADER_OWNER,
    _build,
    _ctx,
    _dropped_result,
    _enqueue_ready,
)


def _late_work_drain(boundary: str, *, ready_rows: int) -> tuple[bool, list[bool]]:
    """Run the late-work drain with the stop arriving at ``boundary``; return its result and each sink handoff's flag."""
    processor, scheduler, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    for sequence in range(ready_rows):
        _enqueue_ready(setup, scheduler, clock, sequence=sequence)
    ctx = _ctx(setup)
    ctx.shutdown_event = event = threading.Event()
    claim_ready = scheduler.claim_ready
    handoffs: list[bool] = []

    def claim_then_stop(**kwargs: Any) -> Any:
        claimed = claim_ready(**kwargs)
        if claimed is not None:
            event.set()
        return claimed

    def process(**kwargs: Any) -> Any:
        return _dropped_result(kwargs["token"]), []

    with (
        patch.object(processor, "_process_single_token", new=process),
        patch.object(scheduler, "claim_ready", new=claim_then_stop if boundary == "as-a-claim-is-handed-out" else claim_ready),
    ):
        did_something = drain_late_work_to_sinks(
            processor=processor,
            ctx=ctx,
            counters=ExecutionCounters(),
            pending_tokens={},
            flush_sinks=handoffs.append,
        )
    return did_something, handoffs


def test_late_work_drain_that_hands_a_claim_back_reaches_the_sink_handoff_as_interrupted() -> None:
    """The drain returns no results, yet the handoff runs and is told the stop prevented work."""
    assert _late_work_drain("as-a-claim-is-handed-out", ready_rows=1) == (True, [True])


def test_late_work_drain_that_finishes_its_rows_reaches_the_sink_handoff_uninterrupted() -> None:
    assert _late_work_drain("never", ready_rows=1) == (True, [False])


def test_late_work_drain_with_nothing_to_do_skips_the_sink_handoff() -> None:
    assert _late_work_drain("never", ready_rows=0) == (False, [])


def _drain(boundary: str, *, ready_rows: int) -> tuple[Any, list[Any]]:
    """Run one scheduler drain with the stop arriving at ``boundary``; return the processor and its results."""
    processor, scheduler, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    for sequence in range(ready_rows):
        _enqueue_ready(setup, scheduler, clock, sequence=sequence)
    ctx = _ctx(setup)
    ctx.shutdown_event = event = threading.Event()
    claim_ready = scheduler.claim_ready

    def process(**kwargs: Any) -> Any:
        if boundary == "after-the-last-row":
            event.set()
        return _dropped_result(kwargs["token"]), []

    def claim_then_stop(**kwargs: Any) -> Any:
        claimed = claim_ready(**kwargs)
        if claimed is not None:
            event.set()
        return claimed

    if boundary == "entry":
        event.set()
    with (
        patch.object(processor, "_process_single_token", new=process),
        patch.object(scheduler, "claim_ready", new=claim_then_stop if boundary == "as-a-claim-is-handed-out" else claim_ready),
    ):
        results = processor._drain_scheduler_claims(ctx=ctx, pending_items={}, recover_pending_sinks=True)
    return processor, results


def test_a_claim_handed_back_is_recorded_even_though_the_drain_returns_nothing() -> None:
    processor, results = _drain("as-a-claim-is-handed-out", ready_rows=1)

    assert results == []
    assert work_was_prevented(processor.work_prevented) is True


def test_claimable_work_left_behind_is_recorded() -> None:
    processor, results = _drain("entry", ready_rows=2)

    assert results == []
    assert work_was_prevented(processor.work_prevented) is True


def test_a_stop_with_no_work_waiting_records_nothing() -> None:
    processor, results = _drain("entry", ready_rows=0)

    assert results == []
    assert work_was_prevented(processor.work_prevented) is False


def test_a_stop_after_the_last_row_finished_records_nothing() -> None:
    processor, results = _drain("after-the-last-row", ready_rows=1)

    assert len(results) == 1
    assert work_was_prevented(processor.work_prevented) is False


def test_an_uninterrupted_drain_records_nothing() -> None:
    processor, results = _drain("never", ready_rows=2)

    assert len(results) == 2
    assert work_was_prevented(processor.work_prevented) is False


def test_the_record_starts_clear_and_stays_set() -> None:
    record = WorkPrevented()
    assert work_was_prevented(record) is False
    record.record()
    record.record()
    assert work_was_prevented(record) is True


def test_a_stand_in_record_is_refused_rather_than_read_as_an_interruption() -> None:
    with pytest.raises(OrchestrationInvariantError, match="WorkPrevented"):
        work_was_prevented(object())


class _CutPassProcessor:
    """The processor surface a cut end-of-input pass reads, with each kind of owed work settable."""

    def __init__(self, *, collector: object | None = None, **owed: int) -> None:
        self.work_prevented = WorkPrevented()
        self.collector_executor = collector
        self._owed = OwedWork(
            unquiesced_rows=owed.get("unquiesced_rows", 0),
            blocked_holds=owed.get("blocked_holds", 0),
            buffered_aggregation_rows=owed.get("buffered_aggregation_rows", 0),
            unsettled_group_losses=owed.get("unsettled_group_losses", 0),
            pending_empty_groups=owed.get("pending_empty_groups", 0),
            parked_group_failures=owed.get("parked_group_failures", 0),
            workers_that_left_failed_rows=owed.get("workers_that_left_failed_rows", 0),
        )

    def owed_barrier_work(self) -> OwedWork:
        return self._owed


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [
        ({}, False),
        ({"unquiesced_rows": 1}, True),
        ({"blocked_holds": 1}, True),
        ({"buffered_aggregation_rows": 2}, True),
        ({"unsettled_group_losses": 1}, True),
        ({"pending_empty_groups": 1}, True),
        ({"parked_group_failures": 1}, True),
        ({"workers_that_left_failed_rows": 1}, True),
        # A collector in the pipeline is not owed work by itself.
        ({"collector": object()}, False),
    ],
    ids=[
        "nothing-left",
        "claimable-rows",
        "blocked-holds",
        "buffered-rows",
        "group-loss",
        "empty-group",
        "parked-group-failure",
        "row-another-worker-failed",
        "collector-present",
    ],
)
def test_a_cut_end_of_input_pass_is_recorded_only_when_it_still_had_work(remaining: dict[str, Any], expected: bool) -> None:
    processor = _CutPassProcessor(**remaining)

    _record_cut_end_of_input_pass(processor)

    assert work_was_prevented(processor.work_prevented) is expected
