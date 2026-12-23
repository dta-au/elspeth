"""Limiter waits in nested LLM workers pause only their own row's deadline."""

from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from elspeth.contracts import ExceptionResult, TokenInfo, TransformResult
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError, SchedulerLeaseLostError
from elspeth.contracts.limiter_wait import exclude_limiter_waits, measuring_limiter_wait, renew_claim_during_limiter_waits
from elspeth.contracts.token_usage import TokenUsage
from elspeth.engine.admission import admit_work
from elspeth.engine.batch_adapter import SharedBatchAdapter
from elspeth.engine.executors import TransformExecutor
from elspeth.plugins.transforms.llm.provider import LLMQueryResult
from tests.fixtures.executors import _make_factory, _make_span_factory
from tests.fixtures.factories import make_context
from tests.unit.engine.conftest import make_test_step_resolver
from tests.unit.plugins.llm.test_transform import _make_config, _make_row, _make_transform_with_mock_provider


@pytest.mark.parametrize("pool_size", [1, 2], ids=["batch", "batch-and-query-pool"])
@pytest.mark.parametrize("stage", ["admission", "provider", "shutdown"])
def test_waiter_rechecks_an_in_progress_worker_acquire(pool_size: int, stage: str) -> None:
    factory = _make_factory()
    executor = TransformExecutor(
        factory.execution,
        _make_span_factory(),
        make_test_step_resolver(),
        data_flow=factory.data_flow,
        check_coordination_latch=None,
        stop_cause=None,
    )
    config = _make_config(queries={"target": {"input_fields": {"text": "text"}}}, pool_size=pool_size)
    transform, provider = _make_transform_with_mock_provider(config)
    transform.node_id = "llm"
    token = TokenInfo(row_id="row", token_id="token", row_data=_make_row())
    shutdown = Event()
    ctx = make_context(token=token, state_id="attempt")
    ctx.shutdown_event = shutdown
    admitted = admit_work(shutdown)
    assert admitted is not None
    waiter_started, advanced, release = Event(), Event(), Event()
    now = 0.0
    clock = SimpleNamespace(monotonic=lambda: now)

    def reply(*args, **kwargs):
        nonlocal now
        assert waiter_started.wait(5)
        with measuring_limiter_wait() if stage != "provider" else nullcontext():
            now = transform.batch_wait_timeout + 1
            if stage == "shutdown":
                shutdown.set()
            advanced.set()
            assert release.wait(5)
        return LLMQueryResult(content="ready", model="test", usage=TokenUsage.unknown())

    # Deterministically advance the clock during the first waiter poll.
    # The second poll must be reached while the acquire is still outstanding.
    def poll(timeout: float) -> bool:
        if not waiter_started.is_set():
            waiter_started.set()
            assert advanced.wait(5)
            return False
        release.set()
        return wait_for_delivery(timeout)

    provider.execute_query.side_effect = reply
    try:
        adapter = executor._get_batch_adapter(transform)
        waiter = adapter.register(token.token_id, "attempt")
        wait_for_delivery = waiter._event.wait
        with (
            patch.object(adapter, "register", return_value=waiter),
            patch.object(waiter._event, "wait", poll),
            patch("elspeth.engine.batch_adapter.time", clock),
            patch("elspeth.contracts.limiter_wait.time", clock),
            pytest.raises(InterruptedError)
            if stage == "shutdown"
            else pytest.raises(TimeoutError)
            if stage == "provider"
            else nullcontext(),
        ):
            result = executor._invoke_transform(
                permit=admitted, transform=transform, batch_runtime=transform, token=token, ctx=ctx, state_id="attempt"
            )
            assert stage == "admission" and result.status == "success"
        assert provider.execute_query.call_count == 1
    finally:
        release.set()
        transform.close()


def test_shutdown_does_not_wait_for_a_hung_provider_after_a_grant() -> None:
    shutdown = Event()
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    with exclude_limiter_waits() as waits:
        with measuring_limiter_wait():
            pass
        shutdown.set()
        with patch.object(waiter._event, "wait", side_effect=AssertionError("provider is still running")), pytest.raises(InterruptedError):
            waiter.wait(shutdown_event=shutdown, waits=waits)
    assert not adapter._entries


def test_shutdown_fails_closed_if_interrupted_worker_never_delivers() -> None:
    shutdown = Event()
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    with exclude_limiter_waits() as waits:
        with pytest.raises(InterruptedError), measuring_limiter_wait():
            raise InterruptedError
        shutdown.set()
        with patch.object(waiter._event, "wait", return_value=False) as poll, pytest.raises(OrchestrationInvariantError, match="drain"):
            waiter.wait(shutdown_event=shutdown, waits=waits)
    assert poll.call_count == 1 and 0 < poll.call_args.kwargs["timeout"] <= 5.0
    assert not adapter._entries


def test_shutdown_propagates_a_worker_audit_failure_during_drain() -> None:
    shutdown = Event()
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    token = TokenInfo(row_id="row", token_id="token", row_data=_make_row())

    def fail_payload(timeout: float) -> bool:
        adapter.emit(token, ExceptionResult(exception=AuditIntegrityError("payload failed"), traceback=""), "attempt")
        return True

    with exclude_limiter_waits() as waits, measuring_limiter_wait():
        shutdown.set()
        with patch.object(waiter._event, "wait", fail_payload), pytest.raises(AuditIntegrityError, match="payload failed"):
            waiter.wait(shutdown_event=shutdown, waits=waits)
    assert not adapter._entries


def test_the_engine_renews_the_claim_only_while_a_worker_waits_for_the_limiter() -> None:
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")
    token = TokenInfo(row_id="row", token_id="token", row_data=_make_row())
    seen: list[str] = []
    admission = measuring_limiter_wait()

    def poll(timeout: float) -> bool:
        seen.append("poll")
        if len(seen) == 1:
            admission.__enter__()
        elif seen.count("poll") == 3:
            admission.__exit__(None, None, None)
        elif seen.count("poll") == 5:
            adapter.emit(token, TransformResult.success(_make_row(), success_reason={"action": "done"}), "attempt")
        return False

    with (
        renew_claim_during_limiter_waits(lambda: seen.append("renew")),
        exclude_limiter_waits() as waits,
        patch.object(waiter._event, "wait", poll),
    ):
        assert waiter.wait(waits=waits).status == "success"
    assert seen == ["poll", "renew", "poll", "renew", "poll", "poll", "poll"]


def test_a_claim_lost_during_the_limiter_wait_leaves_no_waiter() -> None:
    adapter = SharedBatchAdapter()
    waiter = adapter.register("token", "attempt")

    def lost() -> None:
        raise SchedulerLeaseLostError(work_item_id="item", lease_owner="worker", run_id="run")

    with (
        renew_claim_during_limiter_waits(lost),
        exclude_limiter_waits() as waits,
        measuring_limiter_wait(),
        pytest.raises(SchedulerLeaseLostError),
    ):
        waiter.wait(waits=waits)
    assert not adapter._entries
