"""The progress-aware wait fails fast on a stall and never on slow, steady progress."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tests.helpers.progress_wait import wait_while_progressing

_VIRTUAL_LIMIT_SECONDS = 100_000.0
_CLOCK_READ_LIMIT = 1_000_000


class _FakeTime:
    """A clock that only moves when the wait sleeps.

    Past 100,000 virtual seconds, or a million clock reads, the wait has evidently lost its exit
    (or stopped sleeping), so the clock fails the test instead of letting a broken wait
    spin forever.
    """

    def __init__(self) -> None:
        self.now = 0.0
        self.reads = 0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        self.reads += 1
        if self.reads > _CLOCK_READ_LIMIT:
            raise AssertionError(f"the wait read the clock {_CLOCK_READ_LIMIT} times without returning")
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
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


def test_sleeps_the_requested_poll_interval() -> None:
    fake = _FakeTime()

    with pytest.raises(pytest.fail.Exception, match="no progress"):
        wait_while_progressing(
            lambda: None, lambda: "same", stall_seconds=10.0, describe=lambda: "", clock=fake.clock, sleep=fake.sleep, poll_seconds=1.0
        )

    assert fake.sleeps and set(fake.sleeps) == {1.0}
    assert 10.0 <= fake.now <= 11.0


def test_a_falsy_value_is_not_reached() -> None:
    fake = _FakeTime()
    answers = iter([0, "", None, "row"])

    value = wait_while_progressing(
        lambda: next(answers), lambda: "same", stall_seconds=60.0, describe=lambda: "", clock=fake.clock, sleep=fake.sleep
    )

    assert value == "row"
    assert len(fake.sleeps) == 3


def test_takes_the_first_snapshot_before_checking_the_condition() -> None:
    fake = _FakeTime()
    calls: list[str] = []

    def reached() -> str:
        calls.append("reached")
        return "done"

    def progress() -> int:
        calls.append("progress")
        return 0

    wait_while_progressing(reached, progress, stall_seconds=60.0, describe=lambda: "", clock=fake.clock, sleep=fake.sleep)

    assert calls == ["progress", "reached"]


@pytest.mark.parametrize(
    ("failing", "succeeds_first"),
    [("reached", 0), ("progress", 0), ("progress", 1)],
    ids=["reached", "baseline progress", "in-loop progress"],
)
def test_a_callback_error_propagates_unchanged(failing: str, succeeds_first: int) -> None:
    fake = _FakeTime()
    calls = {"reached": 0, "progress": 0}

    class _Broken(Exception):
        pass

    def callback(name: str, value: object) -> Callable[[], object]:
        def call() -> object:
            calls[name] += 1
            if name == failing and calls[name] > succeeds_first:
                raise _Broken("database went away")
            return value

        return call

    with pytest.raises(_Broken, match="database went away"):
        wait_while_progressing(
            callback("reached", None),
            callback("progress", "same"),
            stall_seconds=60.0,
            describe=lambda: "",
            clock=fake.clock,
            sleep=fake.sleep,
        )

    assert calls[failing] == succeeds_first + 1, "the error must come from the call the case names"


def test_describe_is_called_only_on_failure() -> None:
    fake = _FakeTime()
    described: list[int] = []

    def describe() -> str:
        described.append(1)
        return "state"

    answers = iter([None, None, "done"])
    wait_while_progressing(lambda: next(answers), lambda: "same", stall_seconds=60.0, describe=describe, clock=fake.clock, sleep=fake.sleep)
    assert described == []

    with pytest.raises(pytest.fail.Exception, match=r"no progress.*state"):
        wait_while_progressing(lambda: None, lambda: "same", stall_seconds=60.0, describe=describe, clock=fake.clock, sleep=fake.sleep)
    assert described == [1]


def test_the_ceiling_failure_says_what_state_the_work_reached() -> None:
    fake = _FakeTime()

    with pytest.raises(pytest.fail.Exception, match=r"still progressing after 600\.0 s.*left at step 2400"):
        wait_while_progressing(
            lambda: None,
            fake.clock,
            stall_seconds=60.0,
            describe=lambda: f"left at step {int(fake.now / 0.25)}",
            clock=fake.clock,
            sleep=fake.sleep,
            ceiling_seconds=600.0,
        )
