"""Limiter waits in nested LLM workers pause only their own row's deadline."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.contracts import ExceptionResult, TokenInfo, TransformResult
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError, SchedulerLeaseLostError
from elspeth.contracts.limiter_wait import (
    bind_limiter_waits,
    exclude_limiter_waits,
    measuring_limiter_wait,
    renew_claim_during_limiter_waits,
    waiting_for_service,
)
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core.rate_limit import RateLimiter
from elspeth.engine.admission import admit_work
from elspeth.engine.batch_adapter import SharedBatchAdapter
from elspeth.engine.executors import TransformExecutor
from elspeth.plugins.infrastructure.clients.base import CallTiming, acquire_rate_limit
from elspeth.plugins.transforms.llm.provider import LLMAuditParent, LLMQueryResult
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
        assert waiter_started.wait(60)
        with measuring_limiter_wait() if stage != "provider" else nullcontext():
            now = transform.batch_wait_timeout + 1
            if stage == "shutdown":
                shutdown.set()
            advanced.set()
            assert release.wait(90)
        return LLMQueryResult(content="ready", model="test", usage=TokenUsage.unknown())

    # Deterministically advance the clock during the first waiter poll.
    # The second poll must be reached while the acquire is still outstanding.
    def poll(timeout: float) -> bool:
        if not waiter_started.is_set():
            waiter_started.set()
            assert advanced.wait(60)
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


def test_a_wait_for_a_service_renews_the_claim_and_leaves_the_clocks_alone() -> None:
    now = 0.0
    with patch("elspeth.contracts.limiter_wait.time", SimpleNamespace(monotonic=lambda: now)), exclude_limiter_waits() as waits:
        assert not waits.holds_claim()
        with waiting_for_service():
            now = 40.0
            assert waits.holds_claim()
            # It has a limit of its own, and a stop finds no unfinished record.
            assert (waits.waited_seconds(), waits.monotonic(), waits.needs_shutdown_drain()) == (0, 40, False)
        assert not waits.holds_claim()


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


def test_only_the_row_that_lost_its_claim_ends_its_limiter_wait() -> None:
    """Two rows of one transform wait. One claim is lost, and the other row still gets its turn."""
    factory = _make_factory()
    executor = TransformExecutor(
        factory.execution,
        _make_span_factory(),
        make_test_step_resolver(),
        data_flow=factory.data_flow,
        check_coordination_latch=None,
        stop_cause=None,
    )
    # One query for each row. The queries of several rows share a pool that takes one row after the other.
    transform, provider = _make_transform_with_mock_provider(_make_config(pool_size=2))
    transform.node_id = "llm"
    executor._get_batch_adapter(transform)
    granted, lost_row_ended = Event(), Event()
    both_wait = Barrier(2)
    sent: list[str | None] = []

    def send(*args: Any, audit_parent: LLMAuditParent, **kwargs: Any) -> LLMQueryResult:
        state_id = audit_parent.state_id
        both_wait.wait(60)
        try:
            acquire_rate_limit(limiter, timing=CallTiming())
        finally:
            if state_id == "lost":
                lost_row_ended.set()
        sent.append(state_id)
        return LLMQueryResult(content="ready", model="test", usage=TokenUsage.unknown())

    def renew(state_id: str) -> None:
        if state_id == "lost":
            raise SchedulerLeaseLostError(work_item_id="item", lease_owner="worker", run_id="run")

    def process(state_id: str) -> TransformResult:
        token = TokenInfo(row_id=f"row-{state_id}", token_id=f"token-{state_id}", row_data=_make_row())
        ctx = make_context(token=token, state_id=state_id)
        admitted = admit_work(None)
        assert admitted is not None
        with renew_claim_during_limiter_waits(lambda: renew(state_id)):
            return executor._invoke_transform(
                permit=admitted, transform=transform, batch_runtime=transform, token=token, ctx=ctx, state_id=state_id
            )

    provider.execute_query.side_effect = send
    with closing(RateLimiter("test", requests_per_minute=60)) as limiter, ThreadPoolExecutor(2) as workers:
        grant = limiter._limiter.try_acquire
        with patch.object(limiter._limiter, "try_acquire", lambda name, weight: granted.is_set() and grant(name, weight=weight)):
            lost, kept = workers.submit(process, "lost"), workers.submit(process, "kept")
            try:
                with pytest.raises(SchedulerLeaseLostError):
                    lost.result(90)
                assert lost_row_ended.wait(60), "The lost row still waits for its turn"
                assert not kept.done()
                granted.set()
                assert kept.result(90).status == "success"
            finally:
                granted.set()
                transform.close()
    assert sent == ["kept"]


@pytest.mark.timing_sensitive
def test_cancelling_a_textract_retry_releases_the_worker_within_one_second():
    from elspeth.contracts.errors import LimiterWaitInterrupted
    from tests.unit.plugins.transforms.aws import test_textract_client as doc
    from tests.unit.plugins.transforms.aws.test_sdk_attempts import aws_endpoint, build_sdk

    held, cancel, release = Event(), Event(), Event()
    trace = []

    def grant(name, weight):
        if trace:
            held.set()
            return release.is_set()
        return True

    with (
        aws_endpoint(["InternalServerError"], trace),
        closing(build_sdk("submit")) as sdk,
        closing(RateLimiter("textract", requests_per_minute=2)) as limiter,
        patch.object(limiter._limiter, "try_acquire", grant),
        ThreadPoolExecutor(1) as pool,
    ):
        client, recorder, _, _ = doc._client(sdk)
        client._limiter = limiter
        result = pool.submit(bind_limiter_waits(doc._start, cancellations=(cancel,)), client)
        try:
            assert held.wait(10)
            cancel.set()
            with pytest.raises(LimiterWaitInterrupted):
                result.result(timeout=1)
        finally:
            release.set()
        assert trace == ["arrival"]
        (call,) = recorder.calls
        assert call["response_data"].data["attempts"] == 1
