"""A timeline a test records as it runs and prints only when it fails.

A short wait that misses its budget fails with a bare ``TimeoutError`` or ``assert False``, which says
nothing about where the time went. A test that records a :class:`Timeline` marks each step it can see,
from any thread, against one monotonic clock. It can also record garbage-collection pauses and
event-loop lag over the same span. On failure, :meth:`Timeline.capture` adds the whole timeline to the
exception as a note, so the CI log shows which step the time went to.

The recorder is best-effort and changes nothing it observes:

- it never awaits: the lag sensor is a timer callback, not a task, so stopping it is a synchronous cancel;
- it never raises into the test: a recorder error is kept and, if the test fails, added as a note;
- a mark is one ``list.append`` and takes no lock, so a GC callback that marks part-way through another
  mark on the same thread cannot deadlock. Reports sort marks by time.

A mark records when the recorder *saw* a step. While the event loop is stalled, marks made on it (and a
task's completion callback) are late by the stall; the lag marks say how long the stall was.
"""

from __future__ import annotations

import asyncio
import contextlib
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

    def __init__(self, clock: Callable[[], float], mark: Callable[[str], None], errors: list[Exception]) -> None:
        self._clock = clock
        self._mark = mark
        self._errors = errors
        self._started: dict[int, float] = {}

    def _on_gc(self, phase: str, info: dict[str, int]) -> None:
        try:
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
        except Exception as error:  # a GC callback that raises is reported as unraisable; keep it instead
            self._errors.append(error)

    def start(self) -> None:
        gc.callbacks.append(self._on_gc)

    def stop(self) -> None:
        gc.callbacks.remove(self._on_gc)


class _LoopLag:
    """Marks every stretch of at least 50 ms in which the running event loop could not run a 10 ms timer.

    The sensor is a timer callback that re-arms itself, so stopping it is a synchronous cancel: no task,
    nothing to join. The first interval runs from :meth:`start`, so a block before the timer first fires is
    counted, and :meth:`stop` counts the interval still open, so a block that runs into the end is too.
    """

    def __init__(self, clock: Callable[[], float], mark: Callable[[str], None], errors: list[Exception]) -> None:
        self._clock = clock
        self._mark = mark
        self._errors = errors
        self._last = 0.0
        self._worst = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._handle: asyncio.TimerHandle | None = None
        self._failed = False

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._last = self._clock()
        self._handle = self._loop.call_later(_LAG_INTERVAL_SECONDS, self._tick)

    def _tick(self) -> None:
        try:
            self._observe("")
        except Exception as error:
            self._failed = True
            self._errors.append(error)
            return
        assert self._loop is not None
        self._handle = self._loop.call_later(_LAG_INTERVAL_SECONDS, self._tick)

    def _observe(self, suffix: str) -> None:
        now = self._clock()
        lag = now - self._last - _LAG_INTERVAL_SECONDS
        self._last = now
        self._worst = max(self._worst, lag)
        if lag >= _LAG_FLOOR_SECONDS:
            self._mark(f"event loop lagged {lag * 1000:.0f} ms{suffix}")

    def stop(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
        if self._failed:
            self._mark("event-loop lag sensor failed; later lag unrecorded")
        elif self._handle is not None:
            self._observe(" (still open when the recorded block ended)")
        self._mark(f"event loop worst lag {self._worst * 1000:.0f} ms")


class Timeline:
    """Marks from any thread against one monotonic clock, measured from when the timeline was made."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._start = clock()
        self._events: list[tuple[float, str, str]] = []
        self._errors: list[Exception] = []
        self._followed: list[tuple[asyncio.Task[Any], str]] = []
        self._ended: set[str] = set()

    def mark(self, label: str) -> None:
        """Record ``label`` now; never raises into the caller."""
        try:
            # One append and no lock: a GC callback can mark while this thread is part-way through a mark.
            self._events.append((self._clock() - self._start, threading.current_thread().name, label))
        except Exception as error:
            self._errors.append(error)

    def _in_order(self) -> list[tuple[float, str, str]]:
        return sorted(self._events, key=lambda event: event[0])  # sorted() copies first, so appends during it are safe

    def labels(self) -> list[str]:
        return [label for _, _, label in self._in_order()]

    def report(self) -> str:
        lines = [f"  +{at:8.3f} s  [{thread}]  {label}" for at, thread, label in self._in_order()]
        return "timeline (seconds since the test began; each mark is when the recorder saw the step):\n" + "\n".join(lines)

    def attach_to(self, failure: BaseException) -> None:
        """Add the timeline, and any recorder errors, to the failure as notes; the failure itself is unchanged."""
        failure.add_note(self.report())
        for error in self._errors:
            failure.add_note(f"timeline recorder error (the failure above is the test's own): {type(error).__name__}: {error}")

    def follow(self, task: asyncio.Task[Any], name: str) -> None:
        """Mark how ``task`` ended when its completion callback runs, without waiting for it.

        The callback runs on the event loop after the task ends, so during a loop stall the mark is late.
        A failure leaving :meth:`capture` before the task ends is noted as leaving it still pending.
        """

        def ended(done: asyncio.Task[Any]) -> None:
            self._ended.add(name)
            self.mark(f"{name}: {self._describe(done)} (seen by its completion callback)")

        self._followed.append((task, name))
        task.add_done_callback(ended)

    def _describe(self, task: asyncio.Task[Any]) -> str:
        try:
            return _outcome(task)
        except Exception as error:
            self._errors.append(error)
            return "ended (its outcome could not be read)"

    def _mark_followed_at_failure(self) -> None:
        for task, name in self._followed:
            if not task.done():
                self.mark(f"{name}: still pending when the failure left the recorded block")
            elif name not in self._ended:
                self.mark(f"{name}: {self._describe(task)} (seen at the failure, before its completion callback ran)")

    def _best_effort(self, step: Callable[[], None]) -> None:
        try:
            step()
        except Exception as error:
            self._errors.append(error)

    @asynccontextmanager
    async def capture(self) -> AsyncIterator[None]:
        """Record GC pauses and event-loop lag over the block; a failure leaving it carries the timeline as a note.

        Nothing is awaited on entry or exit, and nothing the recorder does is raised: a passing block passes,
        and a failure is re-raised as the same object, with the timeline (and any recorder errors) as notes.
        """
        lag = _LoopLag(self._clock, self.mark, self._errors)
        pauses = _GcPauses(self._clock, self.mark, self._errors)
        self._best_effort(lag.start)
        self._best_effort(pauses.start)
        try:
            yield
        except BaseException as failure:
            self._best_effort(pauses.stop)
            self._best_effort(lag.stop)
            self._best_effort(self._mark_followed_at_failure)
            self.mark(f"{type(failure).__name__} left the recorded block")
            with contextlib.suppress(Exception):
                self.attach_to(failure)
            raise
        self._best_effort(pauses.stop)
        self._best_effort(lag.stop)

    @contextmanager
    def gc_pauses(self) -> Iterator[None]:
        """Mark every garbage collection that pauses its thread for at least a millisecond."""
        pauses = _GcPauses(self._clock, self.mark, self._errors)
        pauses.start()
        try:
            yield
        finally:
            pauses.stop()

    @asynccontextmanager
    async def loop_lag(self) -> AsyncIterator[None]:
        """Mark every stretch of at least 50 ms in which the running event loop could not run a 10 ms timer."""
        lag = _LoopLag(self._clock, self.mark, self._errors)
        lag.start()
        try:
            yield
        finally:
            lag.stop()
