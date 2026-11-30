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

    lagged = [label for label in timeline.labels() if label.startswith("event loop lagged")]
    assert lagged, timeline.report()
    assert int(lagged[0].split()[3]) >= 100, timeline.report()
    assert timeline.labels()[-1].startswith("event loop worst lag")
