"""The failure timeline records steps, GC pauses and event-loop lag, and changes nothing it observes."""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from collections.abc import Iterator
from contextlib import nullcontext

import pytest
from tests.helpers.timeline import Timeline


class _SteppingClock:
    """Advances by a fixed step on every read, so any start/stop pair spans exactly one step."""

    def __init__(self, step: float) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


class _BreakableClock:
    """A monotonic clock that raises once broken, standing in for any error inside the recorder."""

    def __init__(self) -> None:
        self.broken = False

    def __call__(self) -> float:
        if self.broken:
            raise RuntimeError("clock unavailable")
        return time.monotonic()


def _recorder_error_noted(failure: BaseException) -> bool:
    return any("timeline recorder error" in note and "clock unavailable" in note for note in failure.__notes__)


def _lags_ms(timeline: Timeline) -> list[int]:
    return [int(label.split()[3]) for label in timeline.labels() if label.startswith("event loop lagged")]


def test_marks_from_any_thread_are_reported_with_their_thread() -> None:
    timeline = Timeline()
    timeline.mark("first")
    worker = threading.Thread(target=timeline.mark, args=("from the worker",), name="probe-worker")
    worker.start()
    worker.join()

    assert timeline.labels() == ["first", "from the worker"]
    assert "[probe-worker]  from the worker" in timeline.report()


def test_the_report_orders_marks_by_time_not_by_when_they_were_appended() -> None:
    readings: Iterator[float] = iter([0.0, 2.0, 1.0])
    timeline = Timeline(clock=lambda: next(readings))

    timeline.mark("read the clock later")  # 2.0
    timeline.mark("read the clock earlier")  # 1.0

    assert timeline.labels() == ["read the clock earlier", "read the clock later"]
    report = timeline.report()
    assert report.index("read the clock earlier") < report.index("read the clock later")


def test_a_mark_made_part_way_through_another_mark_on_the_same_thread_completes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A GC callback runs on whichever thread allocated, part-way through whatever it was doing, mark() included."""
    timeline = Timeline(clock=_SteppingClock(step=0.01))
    real_current_thread = threading.current_thread
    nested: list[str] = []

    def current_thread_with_a_nested_mark() -> threading.Thread:
        thread = real_current_thread()
        if thread.name == "probe-marker" and not nested:
            nested.append("done")
            timeline.mark("marked from inside another mark")
        return thread

    monkeypatch.setattr(threading, "current_thread", current_thread_with_a_nested_mark)
    marker = threading.Thread(target=timeline.mark, args=("outer mark",), name="probe-marker", daemon=True)
    marker.start()
    marker.join(10)

    assert not marker.is_alive(), "a mark made inside another mark on the same thread deadlocked"
    assert timeline.labels() == ["outer mark", "marked from inside another mark"], "the outer mark read the clock first"


def test_attach_to_adds_the_timeline_as_a_note_and_keeps_the_failure() -> None:
    timeline = Timeline()
    timeline.mark("the step that took the time")
    failure = TimeoutError("budget missed")

    timeline.attach_to(failure)

    assert type(failure) is TimeoutError
    assert failure.args == ("budget missed",)
    assert len(failure.__notes__) == 1
    assert "the step that took the time" in failure.__notes__[0]


def test_gc_pauses_marks_a_collection_and_stops_when_the_block_ends() -> None:
    timeline = Timeline(clock=_SteppingClock(step=0.01))

    with timeline.gc_pauses():
        gc.collect()
    during = [label for label in timeline.labels() if label.startswith("gc generation 2 paused")]
    gc.collect()

    assert during, "a full collection inside the block must be marked"
    assert [label for label in timeline.labels() if label.startswith("gc ")] == during, "no mark after the block"


def test_gc_pauses_ignores_pauses_under_a_millisecond() -> None:
    timeline = Timeline(clock=_SteppingClock(step=0.0001))

    with timeline.gc_pauses():
        gc.collect()

    assert not [label for label in timeline.labels() if label.startswith("gc ")]


def test_a_gc_callback_that_fails_is_kept_as_a_recorder_error() -> None:
    clock = _BreakableClock()
    timeline = Timeline(clock=clock)

    with timeline.gc_pauses():
        clock.broken = True
        gc.collect()
        clock.broken = False
    failure = TimeoutError("budget missed")
    timeline.attach_to(failure)

    assert _recorder_error_noted(failure)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_type", [TimeoutError, asyncio.CancelledError, GeneratorExit])
async def test_capture_reraises_the_same_failure_with_the_timeline_attached(failure_type: type[BaseException]) -> None:
    timeline = Timeline()
    planted = failure_type("planted")

    with pytest.raises(failure_type) as caught:
        async with timeline.capture():
            timeline.mark("the step before the failure")
            raise planted

    assert caught.value is planted
    assert len(planted.__notes__) == 1
    note = planted.__notes__[0]
    assert note.index("the step before the failure") < note.index("event loop worst lag") < note.index("left the recorded block")


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["passing block", "failing block"])
async def test_capture_never_yields_to_the_event_loop_on_exit(fails: bool) -> None:
    """Nothing is awaited on the way out, so no task advances and no cancellation can arrive there."""
    timeline = Timeline()
    ran: list[bool] = []

    with pytest.raises(TimeoutError) if fails else nullcontext():
        async with timeline.capture():
            asyncio.get_running_loop().call_soon(ran.append, True)
            if fails:
                raise TimeoutError("budget missed")

    assert ran == [], "the recorder yielded to the event loop on exit"
    assert any(label.startswith("event loop worst lag") for label in timeline.labels())


@pytest.mark.asyncio
async def test_a_recorder_error_is_noted_on_the_failure_and_never_replaces_it() -> None:
    clock = _BreakableClock()
    timeline = Timeline(clock=clock)
    planted = TimeoutError("budget missed")

    with pytest.raises(TimeoutError) as caught:
        async with timeline.capture():
            clock.broken = True
            raise planted

    assert caught.value is planted
    assert _recorder_error_noted(planted)


@pytest.mark.asyncio
async def test_a_recorder_broken_before_the_block_starts_never_fails_a_passing_block() -> None:
    clock = _BreakableClock()
    timeline = Timeline(clock=clock)
    clock.broken = True

    async with timeline.capture():
        await asyncio.sleep(0.03)  # start() could not read the clock, so the lag timer was never armed

    assert timeline.labels() == []


@pytest.mark.asyncio
async def test_a_lag_timer_that_cannot_read_the_clock_stops_and_keeps_one_error() -> None:
    """A failing tick must stop the timer: re-arming would add an error every 10 ms for as long as the block runs."""
    clock = _BreakableClock()
    timeline = Timeline(clock=clock)

    async with timeline.loop_lag():
        clock.broken = True
        await asyncio.sleep(0.2)  # about 20 timer periods against the broken clock
        clock.broken = False
    failure = TimeoutError("budget missed")
    timeline.attach_to(failure)

    recorder_errors = [note for note in failure.__notes__ if "timeline recorder error" in note]
    assert len(recorder_errors) == 1, recorder_errors
    assert "event-loop lag sensor failed; later lag unrecorded" in timeline.labels()


@pytest.mark.asyncio
async def test_loop_lag_marks_a_blocked_event_loop() -> None:
    timeline = Timeline()

    async with timeline.loop_lag():
        await asyncio.sleep(0.03)
        time.sleep(0.12)  # a planted block on the loop thread
        await asyncio.sleep(0.03)

    assert max(_lags_ms(timeline), default=0) >= 100, timeline.report()
    assert timeline.labels()[-1].startswith("event loop worst lag")


@pytest.mark.asyncio
async def test_loop_lag_counts_a_block_that_runs_into_the_end_of_the_span() -> None:
    timeline = Timeline()

    async with timeline.loop_lag():
        time.sleep(0.12)  # a planted block before the lag timer ever fires, lasting until the block ends

    assert max(_lags_ms(timeline), default=0) >= 100, timeline.report()


async def _raise_value_error() -> None:
    raise ValueError("refused")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make", "cancel", "expected"),
    [
        (lambda: asyncio.sleep(0, result="done"), False, "request: returned 'done' (seen by its completion callback)"),
        (_raise_value_error, False, "request: raised ValueError: refused (seen by its completion callback)"),
        (lambda: asyncio.Event().wait(), True, "request: cancelled (seen by its completion callback)"),
    ],
    ids=["returned", "raised", "cancelled"],
)
async def test_a_followed_task_is_marked_with_how_it_ended(make, cancel: bool, expected: str) -> None:
    timeline = Timeline()
    task = asyncio.create_task(make())
    timeline.follow(task, "request")
    if cancel:
        await asyncio.sleep(0)
        task.cancel()

    await asyncio.wait({task})
    await asyncio.sleep(0)  # a done callback runs on the loop iteration after the task ends

    assert expected in timeline.labels()


@pytest.mark.asyncio
async def test_a_followed_task_still_pending_at_the_failure_is_noted_as_pending() -> None:
    timeline = Timeline()
    task = asyncio.create_task(asyncio.Event().wait())
    timeline.follow(task, "request")

    with pytest.raises(TimeoutError) as caught:
        async with timeline.capture():
            raise TimeoutError("budget missed")

    assert "request: still pending when the failure left the recorded block" in caught.value.__notes__[0]
    task.cancel()
    await asyncio.wait({task})
