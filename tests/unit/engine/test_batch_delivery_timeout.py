"""Delivery deadlines apply to the waiting attempt, independently of worker completion."""

from __future__ import annotations

import threading

import pytest

from elspeth.contracts import ExceptionResult, TokenInfo, TransformResult
from elspeth.contracts.audit_evidence import AuditEvidenceBase
from elspeth.contracts.batch_runtime import BatchCompletionSink
from elspeth.contracts.errors import BatchDeliveryTimeout, OrchestrationInvariantError, PluginRetryableError
from elspeth.contracts.limiter_wait import LimiterWaitClock
from elspeth.engine.batch_adapter import SharedBatchAdapter
from elspeth.plugins.infrastructure.batching.row_reorder_buffer import RowReorderBuffer
from elspeth.testing import make_pipeline_row


def _deliver(adapter: SharedBatchAdapter, state_id: str) -> TransformResult:
    token = TokenInfo(token_id="token", row_id="row", row_data=make_pipeline_row({}))
    result = TransformResult.success(make_pipeline_row({"value": 42}), success_reason={"action": "test"})
    adapter.emit(token, result, state_id)
    return result


@pytest.mark.parametrize(("flight", "role"), [("attempt", "leader"), ("earlier", "follower")])
@pytest.mark.parametrize("replay", [False, True])
def test_completion_before_deadline_or_replayed_decision_carries_local_identity(flight: str, role: str, replay: bool) -> None:
    adapter = SharedBatchAdapter()
    assert isinstance(adapter, BatchCompletionSink)
    waiter = adapter.register("token", "attempt")
    adapter.record_completed_success(token_id="token", state_id="attempt", flight_id=flight, replay_timeout=replay)
    if replay:
        _deliver(adapter, "attempt")
    with pytest.raises(BatchDeliveryTimeout) as caught:
        waiter.wait(timeout=1 if replay else 0)
    assert isinstance(caught.value, TimeoutError)
    assert isinstance(caught.value, AuditEvidenceBase)
    assert str(caught.value) == "Batch result delivery timed out after worker completion"
    assert caught.value.to_audit_dict() == {
        "token_id": "token",
        "state_id": "attempt",
        "flight_id": flight,
        "role": role,
        "worker_status": "success",
        "decision": "batch_delivery_timeout",
    }
    assert not adapter._entries


def test_inflight_expiry_cannot_acquire_late_or_other_attempt_evidence() -> None:
    adapter = SharedBatchAdapter()
    first = adapter.register("token", "first")
    adapter.record_completed_success(token_id="another", state_id="first", flight_id="first", replay_timeout=True)
    with pytest.raises(TimeoutError) as caught:
        first.wait(timeout=0)
    assert type(caught.value) is TimeoutError
    retry = adapter.register("token", "retry")
    adapter.record_completed_success(token_id="token", state_id="first", flight_id="first", replay_timeout=True)
    _deliver(adapter, "first")
    adapter.record_completed_success(token_id="token", state_id="retry", flight_id="first", replay_timeout=False)
    result = _deliver(adapter, "retry")
    assert retry.wait(timeout=0) is result
    assert not adapter._entries


def test_duplicate_cannot_change_a_completed_flight_or_force_a_replay() -> None:
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    adapter.record_completed_success(token_id="token", state_id="attempt", flight_id="earlier", replay_timeout=False)
    with pytest.raises(OrchestrationInvariantError):
        adapter.record_completed_success(token_id="token", state_id="attempt", flight_id="attempt", replay_timeout=True)
    result = _deliver(adapter, "attempt")
    assert waiter.wait(timeout=0) is result


def test_invalid_completion_cannot_qualify_an_ordinary_expiry() -> None:
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    with pytest.raises(OrchestrationInvariantError):
        adapter.record_completed_success(token_id="token", state_id="attempt", flight_id="", replay_timeout=True)
    with pytest.raises(TimeoutError) as caught:
        waiter.wait(timeout=0)
    assert type(caught.value) is TimeoutError


def test_shutdown_set_before_pop_precedes_replayed_deadline() -> None:
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    adapter.record_completed_success(token_id="token", state_id="attempt", flight_id="attempt", replay_timeout=True)
    _deliver(adapter, "attempt")
    shutdown = threading.Event()
    shutdown.set()
    with pytest.raises(InterruptedError):
        waiter.wait(timeout=0, shutdown_event=shutdown)
    assert not adapter._entries


@pytest.mark.parametrize("completed", [False, True])
@pytest.mark.parametrize("error_type", [TimeoutError, RuntimeError])
def test_release_failure_between_event_check_and_expiry_wins(completed: bool, error_type: type[Exception]) -> None:
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    if completed:
        adapter.record_completed_success(token_id="token", state_id="attempt", flight_id="attempt", replay_timeout=True)
    failure = error_type("release failed")

    class ReleaseClock(LimiterWaitClock):
        reads = 0

        def monotonic(self) -> float:
            self.reads += 1
            if self.reads == 2:
                adapter.fail_pending(failure)
            return float(self.reads)

    with pytest.raises(error_type) as caught:
        waiter.wait(timeout=0, waits=ReleaseClock())
    assert caught.value is failure
    assert not adapter._entries


@pytest.mark.parametrize("decision", ["expire", "cancel", "drain"])
def test_unqualified_attempt_preserves_row_failure_only_on_drain(decision: str) -> None:
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    token = TokenInfo(token_id="token", row_id="row", row_data=make_pipeline_row({}))
    failure = PluginRetryableError("worker retry", retryable=True)
    shutdown = threading.Event()
    if decision != "expire":
        shutdown.set()

    class WorkerClock(LimiterWaitClock):
        reads = 0

        def monotonic(self) -> float:
            self.reads += 1
            if self.reads == 2:
                adapter.emit(token, ExceptionResult(exception=failure, traceback=""), "attempt")
            return float(self.reads)

        def needs_shutdown_drain(self) -> bool:
            adapter.emit(token, ExceptionResult(exception=failure, traceback=""), "attempt")
            return decision == "drain"

    expected = {"expire": TimeoutError, "cancel": InterruptedError, "drain": PluginRetryableError}[decision]
    with pytest.raises(expected) as caught:
        waiter.wait(timeout=0, shutdown_event=shutdown, waits=WorkerClock())
    assert type(caught.value) is expected
    assert not adapter._entries


def test_completed_ticket_behind_predecessor_expires_before_fifo_release() -> None:
    adapter = SharedBatchAdapter()
    buffer = RowReorderBuffer[TransformResult](max_pending=2)
    first = buffer.submit("first")
    second = buffer.submit("second")
    waiter = adapter.register("token", "second")
    result = TransformResult.success(make_pipeline_row({"value": 42}), success_reason={"action": "test"})
    adapter.record_completed_success(token_id="token", state_id="second", flight_id="first", replay_timeout=False)
    assert buffer.complete(second, result)
    with pytest.raises(TimeoutError):
        buffer.wait_for_next_release(timeout=0)
    with pytest.raises(BatchDeliveryTimeout) as caught:
        waiter.wait(timeout=0)
    assert caught.value.to_audit_dict()["flight_id"] == "first"
    assert not buffer.evict(second)
    assert buffer.complete(first, TransformResult.error({"reason": "poll_timeout"}))
    assert buffer.wait_for_next_release(timeout=0).row_id == "first"
    late = buffer.wait_for_next_release(timeout=0)
    assert late.row_id == "second" and late.result is result
    token = TokenInfo(token_id="token", row_id="second", row_data=make_pipeline_row({}))
    adapter.emit(token, late.result, "second")
    assert not adapter._entries


def test_replay_does_not_override_delivered_error() -> None:
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    adapter.record_completed_success(token_id="token", state_id="attempt", flight_id="attempt", replay_timeout=True)
    token = TokenInfo(token_id="token", row_id="row", row_data=make_pipeline_row({}))
    result = TransformResult.error({"reason": "poll_timeout"})
    adapter.emit(token, result, "attempt")
    assert waiter.wait(timeout=0) is result


@pytest.mark.parametrize("drain", [False, True])
def test_shutdown_precedes_delivery_timeout_even_when_draining(drain: bool) -> None:
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    adapter.record_completed_success(token_id="token", state_id="attempt", flight_id="attempt", replay_timeout=True)
    shutdown = threading.Event()
    shutdown.set()

    class ShutdownClock(LimiterWaitClock):
        def needs_shutdown_drain(self) -> bool:
            if drain:
                _deliver(adapter, "attempt")
            return drain

    with pytest.raises(InterruptedError):
        waiter.wait(timeout=0, shutdown_event=shutdown, waits=ShutdownClock())
    assert not adapter._entries
