"""Watch elapsed budgets while their workers queue for local admission."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from elspeth.contracts import limiter_wait


class _Clock:
    now = 0.0

    def monotonic(self) -> float:
        return self.now


def test_measurement_distinguishes_immediate_admission_from_no_acquire(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(limiter_wait, "time", clock)
    with limiter_wait.exclude_limiter_waits() as waits:
        assert waits.waited_ms_or_none() is None
        with limiter_wait.measuring_limiter_wait():
            assert waits.waited_ms_or_none() == 0.0
        assert waits.waited_ms_or_none() == 0.0
        clock.now = 5
        with limiter_wait.measuring_limiter_wait():
            clock.now = 7
            assert waits.monotonic() == 5
            assert waits.waited_ms_or_none() == 2000
    clock.now = 15
    assert waits.monotonic() == 13
    assert waits.waited_ms_or_none() == 2000


def test_nested_budgets_exclude_only_their_own_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(limiter_wait, "time", clock)
    with limiter_wait.exclude_limiter_waits() as outer:
        with limiter_wait.measuring_limiter_wait():
            clock.now = 4
            assert outer.waited_seconds() == 4
        clock.now = 5
        with limiter_wait.exclude_limiter_waits() as inner, pytest.raises(InterruptedError), limiter_wait.measuring_limiter_wait():
            clock.now = 10
            assert outer.waited_seconds() == 9
            assert inner.waited_seconds() == 5
            raise InterruptedError
        clock.now = 30
        assert outer.waited_seconds() == 9
        assert inner.waited_seconds() == 5
    with limiter_wait.measuring_limiter_wait():
        clock.now = 40
    assert outer.waited_seconds() == 9


def test_overlapping_workers_share_a_parent_without_charging_it_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(limiter_wait, "time", clock)
    entered = Event()
    resume = Event()

    def worker() -> float:
        with limiter_wait.exclude_limiter_waits() as child, limiter_wait.measuring_limiter_wait():
            entered.set()
            assert resume.wait(90)
            return child.waited_seconds()

    with ThreadPoolExecutor(max_workers=1) as pool, limiter_wait.exclude_limiter_waits() as parent:
        future = pool.submit(limiter_wait.bind_limiter_waits(worker))
        try:
            assert entered.wait(60)
            clock.now = 4
            assert parent.waited_seconds() == 4
            with limiter_wait.measuring_limiter_wait():
                clock.now = 10
                resume.set()
                assert future.result(timeout=60) == 10
                clock.now = 12
                assert parent.waited_seconds() == 12
        finally:
            resume.set()

        def unrelated() -> None:
            with limiter_wait.measuring_limiter_wait():
                clock.now = 30

        pool.submit(unrelated).result(timeout=60)
        assert parent.waited_seconds() == 12
