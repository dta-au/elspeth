"""Reserved audit workers remain available and bounded during auth overload."""

from __future__ import annotations

import asyncio
import gc
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future

import pytest

from elspeth.web import async_workers


async def _wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(60):
        while not predicate():
            await asyncio.sleep(0.01)


def _audit_outstanding() -> int:
    with async_workers._AUTH_AUDIT_WORKERS.lock:
        return async_workers._AUTH_AUDIT_WORKERS.outstanding


def test_auth_audit_progresses_when_general_pool_is_saturated() -> None:
    release = threading.Event()

    def held_work() -> None:
        assert release.wait(90)

    async def scenario() -> None:
        tasks = [asyncio.create_task(async_workers.run_sync_in_worker(held_work)) for _ in range(async_workers.ADMISSION_CAPACITY)]
        try:
            await _wait_until(lambda: async_workers.outstanding_admissions() == async_workers.ADMISSION_CAPACITY)
            with pytest.raises(async_workers.AsyncWorkerAdmissionTimeoutError):
                await async_workers.run_sync_in_worker(lambda: None)
            loop_thread = threading.get_ident()
            audit_thread = await asyncio.wait_for(async_workers.run_auth_audit_in_worker(threading.get_ident), timeout=60)
            assert audit_thread != loop_thread
            assert async_workers.outstanding_admissions() == async_workers.ADMISSION_CAPACITY
        finally:
            release.set()
            await asyncio.gather(*tasks)
            await asyncio.wait_for(async_workers.shutdown_async_workers(), timeout=60)

    asyncio.run(scenario())


def test_cancelled_audits_keep_capacity_and_queued_audits_still_run() -> None:
    release = threading.Event()
    started: list[int] = []
    completed: list[int] = []
    lock = threading.Lock()

    def record(index: int) -> None:
        with lock:
            started.append(index)
        assert release.wait(90)
        with lock:
            completed.append(index)

    def running_count() -> int:
        with lock:
            return len(started)

    async def scenario() -> None:
        tasks = [
            asyncio.create_task(async_workers.run_auth_audit_in_worker(record, index))
            for index in range(async_workers.AUTH_AUDIT_ADMISSION_CAPACITY)
        ]
        try:
            await _wait_until(lambda: _audit_outstanding() == async_workers.AUTH_AUDIT_ADMISSION_CAPACITY)
            await _wait_until(lambda: running_count() == async_workers.AUTH_AUDIT_MAX_WORKERS)
            for task in tasks:
                task.cancel()
            for task in tasks:
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert _audit_outstanding() == async_workers.AUTH_AUDIT_ADMISSION_CAPACITY
            refused_started = threading.Event()
            with pytest.raises(async_workers.AsyncWorkerAdmissionTimeoutError, match="auth audit worker pool saturated"):
                await async_workers.run_auth_audit_in_worker(refused_started.set)
            assert not refused_started.is_set()
            assert running_count() == async_workers.AUTH_AUDIT_MAX_WORKERS
            # Ordinary synchronous work and the event loop can still progress.
            assert await async_workers.run_sync_in_worker(lambda: "responsive") == "responsive"
            await asyncio.sleep(0)
            assert not release.is_set()
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.wait_for(async_workers.shutdown_async_workers(), timeout=60)
        assert sorted(completed) == list(range(async_workers.AUTH_AUDIT_ADMISSION_CAPACITY))
        assert _audit_outstanding() == 0

    asyncio.run(scenario())


def test_audit_wait_does_not_block_event_loop_and_shutdown_drains_it() -> None:
    started = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    def record() -> None:
        started.set()
        assert release.wait(90)
        completed.set()

    async def scenario() -> None:
        task = asyncio.create_task(async_workers.run_auth_audit_in_worker(record))
        try:
            await _wait_until(started.is_set)
            # This loop turn must happen while the synchronous audit is held.
            assert not completed.is_set()
            shutdown = asyncio.create_task(async_workers.shutdown_async_workers())
            await asyncio.sleep(0.05)
            assert not shutdown.done()
            release.set()
            await asyncio.wait_for(shutdown, timeout=60)
            await task
            assert completed.is_set()
            assert async_workers._AUTH_AUDIT_WORKERS.executor is None
            assert async_workers._SHARED_EXECUTOR is None
        finally:
            release.set()
            await task
            await asyncio.wait_for(async_workers.shutdown_async_workers(), timeout=60)

    asyncio.run(scenario())


def test_audit_is_refused_after_shutdown_starts_without_a_new_executor() -> None:
    started = threading.Event()
    release = threading.Event()
    late_calls = 0

    def record() -> str:
        started.set()
        assert release.wait(90)
        return "recorded"

    def late_record() -> str:
        nonlocal late_calls
        late_calls += 1
        return "late"

    async def scenario() -> None:
        task = asyncio.create_task(async_workers.run_auth_audit_in_worker(record))
        shutdown: asyncio.Task[None] | None = None
        try:
            await _wait_until(started.is_set)
            shutdown = asyncio.create_task(async_workers.shutdown_async_workers())
            await _wait_until(lambda: async_workers._SHARED_SHUTDOWN_STARTED)
            assert not shutdown.done()
            with pytest.raises(async_workers.RequiredGenerationUnavailable, match="Shared executor shutdown has started"):
                await asyncio.wait_for(async_workers.run_auth_audit_in_worker(late_record), timeout=60)
            assert async_workers._AUTH_AUDIT_WORKERS.executor is None
            assert _audit_outstanding() == 1
            release.set()
            await asyncio.wait_for(shutdown, timeout=60)
            assert await asyncio.wait_for(task, timeout=60) == "recorded"
            assert late_calls == 0
            await _wait_until(lambda: _audit_outstanding() == 0)
        finally:
            release.set()
            try:
                await asyncio.wait_for(task, timeout=60)
            finally:
                try:
                    if shutdown is not None:
                        await asyncio.wait_for(shutdown, timeout=60)
                finally:
                    await asyncio.wait_for(async_workers.shutdown_async_workers(), timeout=60)

    asyncio.run(scenario())


def test_audit_errors_propagate_and_capacity_recovers() -> None:
    def failed_audit() -> None:
        raise RuntimeError("audit persistence failed")

    def successful_audit(*, request_id: str) -> str:
        return request_id

    async def scenario() -> None:
        try:
            with pytest.raises(RuntimeError, match="audit persistence failed"):
                await async_workers.run_auth_audit_in_worker(failed_audit)
            assert await async_workers.run_auth_audit_in_worker(successful_audit, request_id="audit-request") == "audit-request"
            assert _audit_outstanding() == 0
        finally:
            await asyncio.wait_for(async_workers.shutdown_async_workers(), timeout=60)

    asyncio.run(scenario())


def test_abandoned_audit_failure_is_logged_once_with_original(caplog: pytest.LogCaptureFixture) -> None:
    started = threading.Event()
    release = threading.Event()
    original = RuntimeError("audit persistence failed")

    def failed_audit() -> None:
        started.set()
        assert release.wait(90)
        raise original

    async def scenario() -> None:
        task = asyncio.create_task(async_workers.run_auth_audit_in_worker(failed_audit))
        try:
            await _wait_until(started.is_set)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            await _wait_until(lambda: _audit_outstanding() == 0)
            await asyncio.sleep(0)
        finally:
            release.set()
            await asyncio.wait_for(async_workers.shutdown_async_workers(), timeout=60)

    with caplog.at_level(logging.ERROR, logger=async_workers.__name__):
        asyncio.run(scenario())
    records = [record for record in caplog.records if record.message == "Abandoned auth audit failed"]
    assert len(records) == 1
    assert records[0].exc_info is not None
    assert records[0].exc_info[1] is original


def test_successful_abandoned_audit_emits_no_error(caplog: pytest.LogCaptureFixture) -> None:
    started = threading.Event()
    release = threading.Event()

    def audit() -> None:
        started.set()
        assert release.wait(90)

    async def scenario() -> None:
        task = asyncio.create_task(async_workers.run_auth_audit_in_worker(audit))
        try:
            await _wait_until(started.is_set)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            await _wait_until(lambda: _audit_outstanding() == 0)
            await asyncio.sleep(0)
        finally:
            release.set()
            await asyncio.wait_for(async_workers.shutdown_async_workers(), timeout=60)

    with caplog.at_level(logging.ERROR, logger=async_workers.__name__):
        asyncio.run(scenario())
    assert not caplog.records


def test_abandoned_ordinary_failure_emits_no_error(caplog: pytest.LogCaptureFixture) -> None:
    concurrent_future: Future[None] = Future()
    assert concurrent_future.set_running_or_notify_cancel()

    async def scenario() -> None:
        task = asyncio.create_task(async_workers._await_worker_future(concurrent_future, cancel_queued=True))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        concurrent_future.set_exception(RuntimeError("ordinary work failed"))
        await asyncio.sleep(0)

    with caplog.at_level(logging.ERROR, logger=async_workers.__name__):
        asyncio.run(scenario())
    assert not caplog.records


def test_completed_failure_is_observed_when_cancellation_wins_waiter_race() -> None:
    messages: list[str] = []

    def record_loop_error(_loop: asyncio.AbstractEventLoop, context: dict[str, object]) -> None:
        messages.append(str(context["message"]))

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(record_loop_error)
        completed: Future[None] = Future()
        completed.set_exception(RuntimeError("audit failed just before disconnect"))
        task = asyncio.create_task(async_workers._await_worker_future(completed, cancel_queued=False))
        # The waiter starts first; cancellation is delivered after the bridge
        # has copied the completed concurrent future's exception.
        loop.call_soon(task.cancel)
        with pytest.raises(asyncio.CancelledError):
            await task
        del task
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(scenario())
    gc.collect()
    assert messages == []


def test_shutdown_does_not_create_a_default_executor() -> None:
    """Lifespan's Runner must not inherit a default executor to join at close."""

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        assert loop._default_executor is None
        assert await async_workers.run_sync_in_worker(lambda: "ready") == "ready"
        await async_workers.shutdown_async_workers()
        assert loop._default_executor is None

    asyncio.run(scenario())


def test_shutdown_propagates_worker_failure_without_default_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    class FailedExecutor:
        def shutdown(self, wait: bool, *, cancel_futures: bool = False) -> None:
            assert wait is True
            assert cancel_futures is False
            raise RuntimeError("shutdown failed")

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(async_workers, "_SHARED_EXECUTOR", FailedExecutor())
        with pytest.raises(RuntimeError, match="shutdown failed"):
            await async_workers.shutdown_async_workers()
        assert loop._default_executor is None

    asyncio.run(scenario())


def test_cancelled_shutdown_leaves_thread_draining(monkeypatch: pytest.MonkeyPatch) -> None:
    started = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    class HeldExecutor:
        def shutdown(self, wait: bool, *, cancel_futures: bool = False) -> None:
            assert wait is True
            assert cancel_futures is False
            started.set()
            assert release.wait(90)
            completed.set()

    async def scenario() -> None:
        monkeypatch.setattr(async_workers, "_SHARED_EXECUTOR", HeldExecutor())
        shutdown = asyncio.create_task(async_workers.shutdown_async_workers())
        try:
            await _wait_until(started.is_set)
            assert not shutdown.done()
            shutdown.cancel()
            await asyncio.sleep(0)
            assert not shutdown.done()
            assert not completed.is_set()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(shutdown, timeout=60)
        assert completed.is_set()
        assert asyncio.get_running_loop()._default_executor is None

    asyncio.run(scenario())
