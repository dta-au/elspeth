"""One FIFO per run and service, with admission outside the queue lock."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.contracts.limiter_wait import renew_claim_during_limiter_waits
from elspeth.contracts.rate_limit import RunCallDecision
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.core.rate_limit import registry as registry_module
from elspeth.engine.clock import MockClock


def test_shared_counter_uses_exact_name_waits_once_and_retains_policy(monkeypatch):
    calls = []
    clock = MockClock()

    def ask(service, rate):
        calls.append((service, rate, clock.monotonic()))
        return RunCallDecision(False, 0.5) if len(calls) == 1 else RunCallDecision(True, None)

    config = RuntimeRateLimitConfig(True, 37, None, {})
    registry = RateLimitRegistry(config, counter=ask)
    assert registry.policy() == RateLimitRegistry(config).policy()
    limiter = registry.get_limiter("A.b")
    assert limiter is registry.get_limiter("A.b")
    assert not limiter.try_acquire()
    with pytest.raises(TimeoutError):
        limiter.acquire(timeout=0)
    with pytest.raises(ValueError):
        limiter.acquire(2)
    assert not calls
    monkeypatch.setattr(registry_module.random, "uniform", lambda low, high: high)
    monkeypatch.setattr(limiter, "_clock", clock)
    monkeypatch.setattr(limiter, "_sleep", clock.sleep)
    ticks = []
    with renew_claim_during_limiter_waits(lambda: ticks.append(clock.monotonic())):
        limiter.acquire()
    assert calls == [("A.b", 37, 0), ("A.b", 37, 0.75)]
    assert ticks == [0, 0.25, 0.5, 0.75]
    registry.close()
    with pytest.raises(RuntimeError):
        limiter.acquire()
    RateLimitRegistry(RuntimeRateLimitConfig(False, 37, None, {}), counter=ask).get_limiter("disabled").acquire()
    assert len(calls) == 2


@pytest.mark.parametrize("stop", ["batch", "run", "none"])
def test_store_pause_includes_queued_workers_and_cancellation(monkeypatch, stop):
    clock = MockClock()
    entered, release, queued, run, batch = (Event() for _ in range(5))
    calls = []

    def ask(service, rate):
        calls.append(service)
        if len(calls) == 1:
            entered.set()
            assert release.wait(120)
        return RunCallDecision(True, None)

    from elspeth.contracts import limiter_wait

    monkeypatch.setattr(limiter_wait, "time", clock)
    registry = RateLimitRegistry(RuntimeRateLimitConfig(True, 10, None, {}, 1.0), counter=ask)
    limiter = registry.for_run(run).get_limiter("service")

    def behind():
        with renew_claim_during_limiter_waits(queued.set):
            limiter.acquire(shutdown_event=batch)

    with ThreadPoolExecutor(2) as pool:
        head = pool.submit(limiter.acquire)
        try:
            assert entered.wait(120)
            follower = pool.submit(behind)
            assert queued.wait(120)
            clock.advance(30)
            assert calls == ["service"]
            if stop != "none":
                (run if stop == "run" else batch).set()
                with pytest.raises(InterruptedError):
                    follower.result(120)
        finally:
            release.set()
        if stop == "run":
            with pytest.raises(InterruptedError):
                head.result(120)
        else:
            head.result(120)
        if stop == "none":
            follower.result(120)
            assert calls == ["service", "service"]
    registry.close()


def test_shared_counter_rejects_non_decisions_and_enforces_cap():
    config = RuntimeRateLimitConfig(True, 10, None, {}, 0.01)
    with pytest.raises(TypeError):
        RateLimitRegistry(config, counter=lambda *_: True).get_limiter("service").acquire()
    registry = RateLimitRegistry(config, counter=lambda *_: RunCallDecision(False, 60))
    with pytest.raises(LimiterWaitExceeded):
        registry.get_limiter("service").acquire()
