"""The failure timeline records steps, GC pauses and event-loop lag, and changes nothing it observes."""

from __future__ import annotations

import asyncio
import gc
import threading
import time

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


def test_marks_from_any_thread_are_reported_in_order_with_their_thread() -> None:
    timeline = Timeline()
    timeline.mark("first")
    worker = threading.Thread(target=timeline.mark, args=("from the worker",), name="probe-worker")
    worker.start()
    worker.join()
    timeline.mark("last")

    assert timeline.labels() == ["first", "from the worker", "last"]
    report = timeline.report()
    assert "[probe-worker]  from the worker" in report
    assert report.index("first") < report.index("from the worker") < report.index("last")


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


@pytest.mark.asyncio
async def test_capture_reraises_the_same_failure_with_the_timeline_attached() -> None:
    timeline = Timeline()
    planted = TimeoutError("budget missed")

    with pytest.raises(TimeoutError) as caught:
        async with timeline.capture():
            timeline.mark("the step before the failure")
            raise planted

    assert caught.value is planted
    assert len(planted.__notes__) == 1
    note = planted.__notes__[0]
    assert (
        note.index("the step before the failure") < note.index("event loop worst lag") < note.index("TimeoutError left the recorded block")
    )


@pytest.mark.asyncio
async def test_capture_adds_nothing_to_a_passing_block() -> None:
    timeline = Timeline()

    async with timeline.capture():
        timeline.mark("work")

    assert timeline.labels()[0] == "work"
    assert timeline.labels()[-1].startswith("event loop worst lag")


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
        time.sleep(0.12)  # a planted block before the lag watcher ever runs, lasting until the block ends

    assert max(_lags_ms(timeline), default=0) >= 100, timeline.report()


def test_a_mark_made_part_way_through_another_mark_on_the_same_thread_completes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A GC callback runs on whichever thread allocated, part-way through whatever it was doing, mark() included."""
    timeline = Timeline()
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
    assert sorted(timeline.labels()) == ["marked from inside another mark", "outer mark"]


@pytest.mark.asyncio
async def test_a_failure_leaves_capture_without_the_recorder_yielding_to_the_event_loop() -> None:
    """Nothing is awaited on the failure path, so no cancellation can arrive there and replace the failure."""
    timeline = Timeline()
    ran: list[bool] = []

    with pytest.raises(TimeoutError):
        async with timeline.capture():
            asyncio.get_running_loop().call_soon(ran.append, True)
            raise TimeoutError("budget missed")

    assert ran == [], "the recorder yielded to the event loop after the failure"


@pytest.mark.asyncio
async def test_a_recorder_error_is_noted_on_the_failure_and_never_replaces_it() -> None:
    broken = False

    def clock() -> float:
        if broken:
            raise RuntimeError("clock unavailable")
        return time.monotonic()

    timeline = Timeline(clock=clock)
    planted = TimeoutError("budget missed")

    with pytest.raises(TimeoutError) as caught:
        async with timeline.capture():
            broken = True
            raise planted

    assert caught.value is planted
    assert any("timeline recorder error" in note and "clock unavailable" in note for note in planted.__notes__)


@pytest.mark.asyncio
async def test_a_followed_task_is_marked_when_and_how_it_ended() -> None:
    timeline = Timeline()
    task = asyncio.create_task(asyncio.sleep(0, result="done"))
    timeline.follow(task, "request")

    await task
    await asyncio.sleep(0)  # a done callback runs on the loop iteration after the task ends

    assert "request: returned 'done'" in timeline.labels()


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


def _lags_ms(timeline: Timeline) -> list[int]:
    return [int(label.split()[3]) for label in timeline.labels() if label.startswith("event loop lagged")]
