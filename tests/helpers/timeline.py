"""A timeline a test records as it runs and prints only when it fails.

A short wait that misses its budget fails with a bare ``TimeoutError`` or ``assert False``, which says
nothing about where the time went. A test that records a :class:`Timeline` marks each step it can see,
from any thread, against one monotonic clock. It can also record garbage-collection pauses and
event-loop lag over the same span. On failure, :meth:`Timeline.attach_to` adds the whole timeline to the
exception as a note, so the CI log shows which step the time went to.

Recording changes no wait, deadline or outcome: marks append to a list, the GC callback only reads
``gc`` callback info, and the lag monitor sleeps in its own task.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager

_GC_PAUSE_FLOOR_SECONDS = 0.001
_LAG_INTERVAL_SECONDS = 0.01
_LAG_FLOOR_SECONDS = 0.05


class Timeline:
    """Thread-safe marks against one monotonic clock, measured from when the timeline was made."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._start = clock()
        self._lock = threading.Lock()
        self._events: list[tuple[float, str, str]] = []

    def mark(self, label: str) -> None:
        now = self._clock() - self._start
        with self._lock:
            self._events.append((now, threading.current_thread().name, label))

    def labels(self) -> list[str]:
        with self._lock:
            return [label for _, _, label in self._events]

    def report(self) -> str:
        with self._lock:
            events = list(self._events)
        lines = [f"  +{at:8.3f} s  [{thread}]  {label}" for at, thread, label in events]
        return "timeline (seconds since the test began):\n" + "\n".join(lines)

    def attach_to(self, failure: BaseException) -> None:
        """Add the timeline to the failure as a note; the failure itself is unchanged."""
        failure.add_note(self.report())

    @asynccontextmanager
    async def capture(self) -> AsyncIterator[None]:
        """Record GC pauses and event-loop lag over the block; a failure leaving it carries the timeline as a note.

        The failure is re-raised unchanged: same object, same type, same traceback.
        """
        try:
            with self.gc_pauses():
                async with self.loop_lag():
                    yield
        except BaseException as failure:
            self.mark(f"{type(failure).__name__} left the recorded block")
            self.attach_to(failure)
            raise

    async def record_task_outcome(self, task: asyncio.Task[object], name: str, *, wait_seconds: float = 5.0) -> None:
        """Mark how ``task`` ended, giving it up to ``wait_seconds`` to finish; used only once a test has failed."""
        if not task.done():
            await asyncio.wait({task}, timeout=wait_seconds)
        if not task.done():
            self.mark(f"{name}: still pending {wait_seconds} s after the failure")
        elif task.cancelled():
            self.mark(f"{name}: cancelled")
        elif (error := task.exception()) is not None:
            self.mark(f"{name}: raised {type(error).__name__}: {error}")
        else:
            self.mark(f"{name}: returned {task.result()!r}")

    @contextmanager
    def gc_pauses(self) -> Iterator[None]:
        """Mark every garbage collection that pauses the process for at least a millisecond."""
        started: dict[int, float] = {}

        def on_gc(phase: str, info: dict[str, int]) -> None:
            ident = threading.get_ident()
            if phase == "start":
                started[ident] = self._clock()
                return
            began = started.pop(ident, None)
            if began is None:
                return
            pause = self._clock() - began
            if pause >= _GC_PAUSE_FLOOR_SECONDS:
                self.mark(f"gc generation {info['generation']} paused {pause * 1000:.1f} ms, collected {info['collected']}")

        gc.callbacks.append(on_gc)
        try:
            yield
        finally:
            gc.callbacks.remove(on_gc)

    @asynccontextmanager
    async def loop_lag(self) -> AsyncIterator[None]:
        """Mark every stretch of at least 50 ms in which the running event loop could not run a 10 ms sleeper."""
        worst = 0.0

        async def watch() -> None:
            nonlocal worst
            while True:
                before = self._clock()
                await asyncio.sleep(_LAG_INTERVAL_SECONDS)
                lag = self._clock() - before - _LAG_INTERVAL_SECONDS
                worst = max(worst, lag)
                if lag >= _LAG_FLOOR_SECONDS:
                    self.mark(f"event loop lagged {lag * 1000:.0f} ms")

        watcher = asyncio.create_task(watch(), name="timeline-loop-lag")
        try:
            yield
        finally:
            watcher.cancel()
            await asyncio.wait({watcher})
            self.mark(f"event loop worst lag {worst * 1000:.0f} ms")
