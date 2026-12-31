"""Contention on one service bucket, with arrival order fixed before release."""

from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from elspeth.core.rate_limit import RateLimiter
from elspeth.engine.clock import MockClock


def _wait_for_queue(limiter: RateLimiter, size: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with limiter._queue_lock:
            if len(limiter._waiters) == size:
                return
        time.sleep(0.001)
    pytest.fail(f"expected {size} queued requests")


def _record_grants(limiter: RateLimiter, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    # Observe completion at the serialized token grant. Threads can be
    # rescheduled in any order once acquire returns to the caller.
    grants: list[int] = []
    original = limiter._limiter.try_acquire

    def record(name: str, *, weight: int) -> bool:
        granted = bool(original(name, weight=weight))
        if granted:
            grants.append(threading.get_ident())
        return granted

    monkeypatch.setattr(limiter._limiter, "try_acquire", record)
    return grants


@pytest.mark.timing_sensitive
@pytest.mark.parametrize(("capacity", "count"), [(4, 4), (2, 5)])
def test_fifo_wait_bound(monkeypatch: pytest.MonkeyPatch, capacity: int, count: int) -> None:
    window_ms = 300
    with (
        RateLimiter("bounded", requests_per_minute=capacity, window_ms=window_ms) as limiter,
        ThreadPoolExecutor(max_workers=count) as pool,
    ):
        limiter.acquire(weight=capacity)
        grants = _record_grants(limiter, monkeypatch)

        def wait() -> tuple[int, float]:
            started = time.monotonic()
            limiter.acquire(timeout=3)
            return threading.get_ident(), time.monotonic() - started

        requests = []
        with limiter._lock:
            for size in range(1, count + 1):
                requests.append(pool.submit(wait))
                _wait_for_queue(limiter, size)

        results = [request.result(timeout=4) for request in requests]
        tail = max(elapsed for _, elapsed in results)
        bound = math.ceil(count / capacity) * window_ms / 1000 + 0.2
        assert tail <= bound, f"slowest wait {tail:.3f}s exceeded {bound:.3f}s for {count} waiters at capacity {capacity}"
        assert grants == [ident for ident, _ in results], f"grant order differed from arrival order, tail {tail:.3f}s"


def test_late_arrivals_cannot_pass_the_head(monkeypatch: pytest.MonkeyPatch) -> None:
    paused = threading.Event()
    release = threading.Event()

    def hold_head(_delay: float) -> None:
        paused.set()
        assert release.wait(2)

    with RateLimiter("late", requests_per_minute=3, sleep=hold_head) as limiter, ThreadPoolExecutor(max_workers=3) as pool:
        limiter.acquire(weight=3)
        grants = _record_grants(limiter, monkeypatch)

        def wait() -> int:
            limiter.acquire(timeout=3)
            return threading.get_ident()

        head = pool.submit(wait)
        try:
            assert paused.wait(1)
            second = pool.submit(wait)
            _wait_for_queue(limiter, 2)
            # Free all three tokens while the head is between polls.
            limiter._bucket.flush()
            newcomer = pool.submit(wait)
            _wait_for_queue(limiter, 3)
            assert not limiter.try_acquire()
            with pytest.raises(TimeoutError):
                limiter.acquire(timeout=0)
            assert not grants
        finally:
            release.set()
        arrivals = [request.result(timeout=60) for request in (head, second, newcomer)]
        assert grants == arrivals


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("position", [0, 1], ids=["head", "middle"])
@pytest.mark.parametrize("error", [TimeoutError, InterruptedError])
def test_departure_unblocks_successors(position: int, error: type[Exception]) -> None:
    shutdown = threading.Event()
    clock = MockClock()
    with RateLimiter("departure", requests_per_minute=3, clock=clock) as limiter, ThreadPoolExecutor(max_workers=3) as pool:
        survivors = []
        with limiter._lock:
            if position == 1:
                survivors.append(pool.submit(limiter.acquire, timeout=3))
                _wait_for_queue(limiter, 1)
            timeout = 0.25 if error is TimeoutError else None
            departing = pool.submit(limiter.acquire, timeout=timeout, shutdown_event=shutdown)
            try:
                _wait_for_queue(limiter, position + 1)
                survivors.append(pool.submit(limiter.acquire, timeout=3))
                _wait_for_queue(limiter, position + 2)
                if error is InterruptedError:
                    shutdown.set()
                else:
                    # Only expire the ticket once its successor is actually queued.
                    clock.advance(0.25)
                with pytest.raises(error):
                    departing.result(timeout=5)
                assert type(departing.exception(timeout=0)) is error
                _wait_for_queue(limiter, len(survivors))
            finally:
                shutdown.set()
        for request in survivors:
            request.result(timeout=4)
        assert limiter.try_acquire()


def test_bucket_exception_hands_off_to_next_waiter(monkeypatch: pytest.MonkeyPatch) -> None:
    with RateLimiter("exception", requests_per_minute=1) as limiter, ThreadPoolExecutor(max_workers=2) as pool:
        original = limiter._limiter.try_acquire
        failed = False

        def fail_once(name: str, *, weight: int) -> bool:
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError("bucket failure")
            return bool(original(name, weight=weight))

        monkeypatch.setattr(limiter._limiter, "try_acquire", fail_once)
        with limiter._lock:
            first = pool.submit(limiter.acquire, timeout=3)
            _wait_for_queue(limiter, 1)
            second = pool.submit(limiter.acquire, timeout=3)
            _wait_for_queue(limiter, 2)
        with pytest.raises(RuntimeError, match="bucket failure"):
            first.result(timeout=60)
        second.result(timeout=60)


def test_impossible_unbounded_request_cannot_stall_queue() -> None:
    def unexpected_wait(_delay: float) -> None:
        pytest.fail("an oversized request can never become eligible")

    with RateLimiter("oversized", requests_per_minute=1, sleep=unexpected_wait) as limiter:
        with pytest.raises(ValueError, match="capacity"):
            limiter.acquire(weight=2)
        assert not limiter.try_acquire(weight=2)
        with pytest.raises(TimeoutError):
            limiter.acquire(weight=2, timeout=0)
        limiter.acquire(timeout=1)
