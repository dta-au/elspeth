"""A timeline a test records as it runs and prints only when it fails.

A short wait that misses its budget fails with a bare ``TimeoutError`` or ``assert False``, which says
nothing about where the time went. A test that records a :class:`Timeline` marks each step it can see,
from any thread, against one monotonic clock. It can also record garbage-collection pauses and
event-loop lag over the same span. On failure, :meth:`Timeline.attach_to` adds the whole timeline to the
exception as a note, so the CI log shows which step the time went to.

Recording changes no wait, deadline or outcome. A mark is one ``list.append`` and takes no lock, so a
GC callback that marks part-way through another mark on the same thread cannot deadlock. When a failure
leaves :meth:`Timeline.capture`, the recorder finishes without awaiting or raising: the failure leaves
as it arrived, and an error in the recorder is added to it as a note, never raised in its place.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

_GC_PAUSE_FLOOR_SECONDS = 0.001
_LAG_INTERVAL_SECONDS = 0.01
_LAG_FLOOR_SECONDS = 0.05


def _outcome(task: asyncio.Task[Any]) -> str:
    if task.cancelled():
        return "cancelled"
    error = task.exception()
    if error is not None:
        return f"raised {type(error).__name__}: {error}"
    return f"returned {task.result()!r}"


class _GcPauses:
    """Marks every garbage collection that pauses its thread for at least a millisecond."""

    def __init__(self, clock: Callable[[], float], mark: Callable[[str], None]) -> None:
        self._clock = clock
        self._mark = mark
        self._started: dict[int, float] = {}

    def _on_gc(self, phase: str, info: dict[str, int]) -> None:
        ident = threading.get_ident()
        if phase == "start":
            self._started[ident] = self._clock()
            return
        began = self._started.pop(ident, None)
        if began is None:
            return
        pause = self._clock() - began
        if pause >= _GC_PAUSE_FLOOR_SECONDS:
            self._mark(f"gc generation {info['generation']} paused {pause * 1000:.1f} ms, collected {info['collected']}")

    def start(self) -> None:
        gc.callbacks.append(self._on_gc)

    def stop(self) -> None:
        gc.callbacks.remove(self._on_gc)


class _LoopLag:
    """Marks every stretch of at least 50 ms in which the running event loop could not run a 10 ms sleeper.

    The first interval runs from :meth:`start`, so a block before the sleeper first runs is counted, and
    :meth:`stop` counts the interval still open, so a block that runs into the end of the span is too.
    """

    def __init__(self, clock: Callable[[], float], mark: Callable[[str], None]) -> None:
        self._clock = clock
        self._mark = mark
        self._last = 0.0
        self._worst = 0.0
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._last = self._clock()
        self._task = asyncio.get_running_loop().create_task(self._watch(), name="timeline-loop-lag")

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(_LAG_INTERVAL_SECONDS)
            self._observe("")

    def _observe(self, suffix: str) -> None:
        now = self._clock()
        lag = now - self._last - _LAG_INTERVAL_SECONDS
        self._last = now
        self._worst = max(self._worst, lag)
        if lag >= _LAG_FLOOR_SECONDS:
            self._mark(f"event loop lagged {lag * 1000:.0f} ms{suffix}")

    def stop(self) -> BaseException | None:
        """Stop watching without awaiting; return the watcher's own failure, if it had one."""
        assert self._task is not None, "stop() before start()"
        failure: BaseException | None = None
        if self._task.done():
            failure = None if self._task.cancelled() else self._task.exception()
            if failure is not None:
                self._mark(f"event-loop lag watcher failed with {type(failure).__name__}: {failure}; later lag unrecorded")
        else:
            self._task.cancel()
            self._observe(" (still open when the recorded block ended)")
        self._mark(f"event loop worst lag {self._worst * 1000:.0f} ms")
        return failure

    async def stop_and_join(self) -> None:
        """Stop, wait for the watcher to finish, and raise its failure if it had one."""
        failure = self.stop()
        assert self._task is not None
        await asyncio.wait({self._task})
        if failure is not None:
            raise failure


class Timeline:
    """Marks from any thread against one monotonic clock, measured from when the timeline was made."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._start = clock()
        self._events: list[tuple[float, str, str]] = []
        self._followed: list[tuple[asyncio.Task[Any], str]] = []
        self._ended: set[str] = set()

    def mark(self, label: str) -> None:
        # One append and no lock: a GC callback can mark while this thread is part-way through a mark.
        self._events.append((self._clock() - self._start, threading.current_thread().name, label))

    def _in_order(self) -> list[tuple[float, str, str]]:
        return sorted(self._events, key=lambda event: event[0])  # sorted() copies first, so appends during it are safe

    def labels(self) -> list[str]:
        return [label for _, _, label in self._in_order()]

    def report(self) -> str:
        lines = [f"  +{at:8.3f} s  [{thread}]  {label}" for at, thread, label in self._in_order()]
        return "timeline (seconds since the test began):\n" + "\n".join(lines)

    def attach_to(self, failure: BaseException) -> None:
        """Add the timeline to the failure as a note; the failure itself is unchanged."""
        failure.add_note(self.report())

    def follow(self, task: asyncio.Task[Any], name: str) -> None:
        """Mark when and how ``task`` ends, without waiting for it.

        A failure leaving :meth:`capture` before the task ends is noted as leaving it still pending.
        """

        def ended(done: asyncio.Task[Any]) -> None:
            self._ended.add(name)
            self.mark(f"{name}: {_outcome(done)}")

        self._followed.append((task, name))
        task.add_done_callback(ended)

    def _mark_followed_at_failure(self) -> None:
        for task, name in self._followed:
            if not task.done():
                self.mark(f"{name}: still pending when the failure left the recorded block")
            elif name not in self._ended:
                self.mark(f"{name}: {_outcome(task)} (ended; its completion callback had not run yet)")

    @asynccontextmanager
    async def capture(self) -> AsyncIterator[None]:
        """Record GC pauses and event-loop lag over the block; a failure leaving it carries the timeline as a note.

        The failure is re-raised unchanged: same object, same type, same traceback. On that path nothing is
        awaited, so no cancellation can arrive in between, and a recorder error becomes a note on the failure.
        """
        lag = _LoopLag(self._clock, self.mark)
        lag.start()
        pauses = _GcPauses(self._clock, self.mark)
        pauses.start()
        try:
            yield
        except BaseException as failure:
            self._finish_after_failure(failure, pauses, lag)
            raise
        pauses.stop()
        await lag.stop_and_join()

    def _finish_after_failure(self, failure: BaseException, pauses: _GcPauses, lag: _LoopLag) -> None:
        recorder_errors: list[Exception] = []
        for step in (pauses.stop, lag.stop, self._mark_followed_at_failure):
            try:
                step()
            except Exception as error:
                recorder_errors.append(error)
        try:
            self.mark(f"{type(failure).__name__} left the recorded block")
            self.attach_to(failure)
        except Exception as error:
            recorder_errors.append(error)
        for recorder_error in recorder_errors:
            failure.add_note(
                f"timeline recorder error (the failure above is the test's own): {type(recorder_error).__name__}: {recorder_error}"
            )

    @contextmanager
    def gc_pauses(self) -> Iterator[None]:
        """Mark every garbage collection that pauses its thread for at least a millisecond."""
        pauses = _GcPauses(self._clock, self.mark)
        pauses.start()
        try:
            yield
        finally:
            pauses.stop()

    @asynccontextmanager
    async def loop_lag(self) -> AsyncIterator[None]:
        """Mark every stretch of at least 50 ms in which the running event loop could not run a 10 ms sleeper."""
        lag = _LoopLag(self._clock, self.mark)
        lag.start()
        try:
            yield
        except BaseException:
            lag.stop()
            raise
        await lag.stop_and_join()
