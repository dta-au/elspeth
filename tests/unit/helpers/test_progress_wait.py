"""The progress-aware wait fails fast on a stall and never on slow, steady progress."""

from __future__ import annotations

import pytest
from tests.helpers.progress_wait import wait_while_progressing

_VIRTUAL_LIMIT_SECONDS = 100_000.0


class _FakeTime:
    """A clock that only moves when the wait sleeps.

    Past a virtual day the wait has evidently lost its exit, so the clock fails the
    test instead of letting a broken wait spin forever.
    """

    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.now > _VIRTUAL_LIMIT_SECONDS:
            raise AssertionError(f"the wait never returned within {_VIRTUAL_LIMIT_SECONDS} virtual seconds")


def test_returns_the_reached_value_without_waiting() -> None:
    fake = _FakeTime()

    value = wait_while_progressing(lambda: "done", lambda: 0, stall_seconds=60.0, describe=lambda: "", clock=fake.clock, sleep=fake.sleep)

    assert value == "done"
    assert fake.now == 0.0


def test_a_stall_fails_once_the_stall_limit_passes() -> None:
    fake = _FakeTime()

    with pytest.raises(pytest.fail.Exception, match=r"no progress for 60\.0 s.*state: stuck"):
        wait_while_progressing(
            lambda: None, lambda: "same", stall_seconds=60.0, describe=lambda: "state: stuck", clock=fake.clock, sleep=fake.sleep
        )

    assert 60.0 <= fake.now <= 60.0 + 0.25


def test_slow_steady_progress_passes_well_beyond_any_fixed_deadline() -> None:
    fake = _FakeTime()
    # One step of progress every 50 s for an hour, under a 60 s stall limit.
    steps = 72

    def progress() -> int:
        return int(fake.now // 50.0)

    def reached() -> str | None:
        return "terminal" if progress() >= steps else None

    value = wait_while_progressing(reached, progress, stall_seconds=60.0, describe=lambda: "", clock=fake.clock, sleep=fake.sleep)

    assert value == "terminal"
    assert fake.now >= steps * 50.0


def test_a_stall_after_progress_is_measured_from_the_last_change() -> None:
    fake = _FakeTime()

    def progress() -> int:
        return min(int(fake.now // 10.0), 30)  # moves every 10 s until 300 s, then stops

    with pytest.raises(pytest.fail.Exception, match="no progress"):
        wait_while_progressing(lambda: None, progress, stall_seconds=60.0, describe=lambda: "", clock=fake.clock, sleep=fake.sleep)

    assert 360.0 <= fake.now <= 360.0 + 0.25


def test_the_ceiling_bounds_endless_progress() -> None:
    fake = _FakeTime()

    with pytest.raises(pytest.fail.Exception, match=r"still progressing after 600\.0 s"):
        wait_while_progressing(
            lambda: None,
            fake.clock,
            stall_seconds=60.0,
            describe=lambda: "",
            clock=fake.clock,
            sleep=fake.sleep,
            ceiling_seconds=600.0,
        )

    assert 600.0 <= fake.now <= 600.0 + 0.25
