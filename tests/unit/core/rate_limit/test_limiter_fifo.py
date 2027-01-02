"""Contention on one service bucket, with arrival order fixed before release."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import pytest

from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.contracts.limiter_wait import renew_claim_during_limiter_waits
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


def test_single_call_queue_never_starts_a_blocking_attempt_for_an_immediate_request() -> None:
    from elspeth.core.rate_limit.limiter import _FifoLimiter

    attempts = []

    class BlockingCounter(_FifoLimiter):
        def _retry_after(self, weight: int, wait_slice: Callable[[], float]) -> float | None:
            attempts.append(weight)
            return None

    limiter = BlockingCounter("service", 3, None, None, None, None)
    assert not limiter.try_acquire()
    with pytest.raises(TimeoutError):
        limiter.acquire(timeout=0)
    for acquire in (limiter.acquire, limiter.try_acquire):
        with pytest.raises(ValueError):
            acquire(weight=2)
        with pytest.raises(TypeError):
            acquire(weight=True)
    assert not attempts
    limiter.acquire()
    assert attempts == [1]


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


@pytest.mark.parametrize("departure", ["cancel", "expire", "loss"])
def test_each_waiter_renews_its_own_claim_and_hands_off_on_failure(departure: str) -> None:
    clock = MockClock()
    blocked, release, queued, stop = (threading.Event() for _ in range(4))

    def lose_head() -> None:
        blocked.set()
        assert release.wait(120)
        raise ConnectionError("head lost claim")

    def renew_follower() -> None:
        if queued.is_set() and departure == "loss":
            raise ConnectionError("follower lost claim")
        queued.set()

    with RateLimiter("claims", 1, clock=clock, limiter_wait_seconds=1) as limiter, ThreadPoolExecutor(max_workers=2) as pool:

        def head() -> None:
            with renew_claim_during_limiter_waits(lose_head):
                limiter.acquire()

        def follower() -> None:
            with renew_claim_during_limiter_waits(renew_follower):
                limiter.acquire(shutdown_event=stop)

        first = pool.submit(head)
        try:
            assert blocked.wait(120)
            middle = pool.submit(follower)
            assert queued.wait(120)
            if departure == "cancel":
                stop.set()
            elif departure == "expire":
                clock.advance(1)
            expected = {"cancel": InterruptedError, "expire": LimiterWaitExceeded, "loss": ConnectionError}
            with pytest.raises(expected[departure]):
                middle.result(timeout=120)
            with limiter._fifo_ticket() as successor:
                assert not successor.is_set()
                release.set()
                with pytest.raises(ConnectionError):
                    first.result(timeout=120)
                assert successor.is_set()
        finally:
            stop.set()
            release.set()
        assert limiter.try_acquire()


@pytest.mark.parametrize("ending", ["grant", "cap", "caller", "shutdown", "loss"])
def test_retry_delay_renews_and_only_the_operator_clock_can_pause(ending: str) -> None:
    from elspeth.core.rate_limit.limiter import _FifoLimiter

    wall, capacity = MockClock(), MockClock()
    attempts, renewals = [], []

    class Counter(_FifoLimiter):
        def _retry_after(self, weight: int, wait_slice: Callable[[], float]) -> float | None:
            attempts.append(wall.monotonic())
            if len(attempts) == 1:
                wall.advance(30)
                return 0.625
            return None

    def renew() -> None:
        renewals.append(wall.monotonic())
        if ending == "loss" and len(renewals) == 2:
            raise ConnectionError

    class Stop(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout is not None and 0 < timeout <= 0.25
            wall.advance(timeout)
            capacity.advance(timeout)
            if ending == "shutdown":
                self.set()
            return self.is_set()

    cap = 0.375 if ending == "cap" else 1.0
    with Counter("svc", 1, None, cap, wall, None, cap_clock=capacity) as limiter, renew_claim_during_limiter_waits(renew):
        if ending == "grant":
            limiter.acquire(shutdown_event=Stop())
            assert attempts == [0, 30.625]
            assert renewals == [0, 30.25, 30.5, 30.625]
        else:
            expected = {"cap": LimiterWaitExceeded, "caller": TimeoutError, "shutdown": InterruptedError, "loss": ConnectionError}
            with pytest.raises(expected[ending]):
                limiter.acquire(timeout=2 if ending == "caller" else None, shutdown_event=Stop())
            assert attempts == [0]
            assert capacity.monotonic() == {"cap": 0.375, "caller": 0, "shutdown": 0.25, "loss": 0.25}[ending]
