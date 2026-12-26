"""Graceful-shutdown signal handling for the orchestrator run loop.

This module owns the context manager that installs SIGINT/SIGTERM handlers
for the duration of a pipeline run, surfacing an :class:`threading.Event`
that the processing loop polls to stop cleanly: an operation already
started finishes, and no further operation starts (a row in hand that has
started none is left undecided).

It is a pure delegation target for the Orchestrator (same pattern as
aggregation.py / outcomes.py / graph_wiring.py): it holds no orchestrator
state and operates only on the process-global signal handlers and a freshly
created event.
"""

from __future__ import annotations

import select
import signal
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from types import FrameType

from elspeth.contracts.coordination import StopCause
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.core.landscape.held_locks import LockWaitStopped

# How long a signal handler waits for the stop event to be set before it
# returns without it, and how often it looks. The wait ends at once in the
# ordinary case; the bound is a guess for a busy machine and matters only
# where the main thread holds the event's lock when the signal arrives.
_HANDLER_WAITS_SECONDS = 1.0
_HANDLER_LOOKS_EVERY_SECONDS = 0.0005


def refuse_cause_without_stop_signal(shutdown_event: threading.Event | None, stop_cause: Callable[[], StopCause] | None) -> None:
    """A caller names the cause of its own stop signal, and of no other.

    Without a signal of the caller's the process's signals stop the run, and
    they name their cause themselves.
    """
    if shutdown_event is None and stop_cause is not None:
        raise OrchestrationInvariantError("stop_cause names the cause of the caller's own stop signal: pass shutdown_event with it")


# What the thread that receives the signals reads besides their numbers.
_THE_HANDLER_RAN = 0
_THE_RUN_ENDED = 255


def _no_wait_ends() -> bool:
    return False


def stop_signal_context(
    shutdown_event: threading.Event | None, stop_cause: Callable[[], StopCause] | None, *, ends_waits: Callable[[], bool] = _no_wait_ends
) -> AbstractContextManager[tuple[threading.Event, Callable[[], StopCause] | None]]:
    """The stop signal of one run, with whoever names the cause of a stop.

    A caller that passes its own signal names the cause, or names none: then
    every stop is a user's stop. Without a signal of the caller's the engine
    handles the process's signals for the time of the run, and a signal is
    always the host's stop. ``ends_waits``: see :func:`shutdown_handler_context`.
    """
    refuse_cause_without_stop_signal(shutdown_event, stop_cause)
    if shutdown_event is not None:
        return nullcontext((shutdown_event, stop_cause))
    return shutdown_handler_context(ends_waits=ends_waits)


def _the_host_stops() -> StopCause:
    return StopCause.HOST


@contextmanager
def shutdown_handler_context(
    *, ends_waits: Callable[[], bool] = _no_wait_ends
) -> Iterator[tuple[threading.Event, Callable[[], StopCause]]]:
    """Install SIGINT/SIGTERM handlers that set a shutdown event, and name the cause of that stop.

    Either signal stops this process and not the run. SIGTERM is what a host
    sends a process it is about to end (a service manager, a container
    runtime, a machine going down). SIGINT is the person at the terminal, who
    pauses the run. The run is meant to go on after both, so the cause of
    either is ``StopCause.HOST``: a row in work goes back undecided, and
    whoever resumes the run finishes it.

    The first signal sets the event. ``ends_waits`` is then asked at the
    second one, once: if it says that the run waited for something and does
    not any more, the run ends in order and the signal has done its work.
    Otherwise, and from the third signal on, SIGINT interrupts the process.
    After the first signal SIGTERM ends the process at once.

    A handler of Python runs in the main thread, between two of its
    instructions. While that thread is inside a call of a driver no handler
    runs, and all signals of that time come as one. So a thread that lives for
    the time of the run receives each signal by itself, at the moment it
    arrives, through the file descriptor that the interpreter writes to. That
    thread sets the event, and it decides what a further signal does.

    The handler sets nothing itself. ``threading.Event`` guards its flag with
    a plain lock: where the main thread already holds that lock (inside its
    own wait on the event, or inside the handler of an earlier signal), a
    handler that asked for it would never return. The handler waits for the
    event without taking a lock: the stop is in force when it returns. Only
    where the main thread holds the event's lock does the handler return
    first, after ``_HANDLER_WAITS_SECONDS``; the event follows as soon as the
    main thread lets go. A further signal is taken after the event is set, so
    its interrupt cannot leave that lock taken.

    When called from a non-main thread (e.g., programmatic/embedded usage),
    signal registration is skipped — Python raises ValueError if
    signal.signal() is called outside the main thread.  The returned
    Event still works; it just won't be triggered by OS signals.

    Yields the Event for the processing loop to check, and the function
    that names the cause.
    Restores original handlers in finally block (main thread only).
    """
    shutdown_event = threading.Event()

    # signal.signal() can only be called from the main thread.
    # In embedded/programmatic usage the orchestrator may run on a
    # worker thread — fall back to a plain event without handlers.
    if threading.current_thread() is not threading.main_thread():
        yield shutdown_event, _the_host_stops
        return

    signals = _ReceivedSignals(shutdown_event, ends_waits)

    def _handler(signum: int, frame: FrameType | None) -> None:
        # A second signal inside this handler enters it again.
        signal.signal(signal.SIGINT, signals.interrupt)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signals.settle()
        if signals.arrived > 2:
            # All of them came during one call of a driver, and no other handler runs for them.
            signals.interrupt(signum, frame)

    with _handled(signals, {signal.SIGINT: _handler, signal.SIGTERM: _handler}):
        yield shutdown_event, _the_host_stops


@contextmanager
def interrupt_context(stop: threading.Event, *, end_waits: Callable[[], None]) -> Iterator[None]:
    """Let the first SIGINT interrupt the process, whatever waits for a lock.

    ``end_waits`` is called first: the main thread may be inside a call of a
    driver that only the end of its wait brings back.

    For work that a stop leaves as it is: a worker that has joined a run leaves
    its row to the run, and ``elspeth export-resume`` finishes an export. So the
    first Ctrl-C does here what the second one does to a run. A wait that it
    ends is a KeyboardInterrupt for the caller too. SIGTERM keeps its own
    effect. Outside the main thread nothing is installed.
    """

    def ends_them_and_interrupts() -> bool:
        end_waits()
        return False

    try:
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        signals = _ReceivedSignals(stop, ends_them_and_interrupts, stopped_already=True)
        with _handled(signals, {signal.SIGINT: signals.interrupt}):
            yield
    except LockWaitStopped as stopped:
        raise KeyboardInterrupt from stopped


type _Handler = Callable[[int, FrameType | None], None]


@contextmanager
def _handled(signals: _ReceivedSignals, handlers: dict[signal.Signals, _Handler]) -> Iterator[None]:
    """Receive the signals of the process inside this block, and leave its handlers as they were."""
    originals = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
    original_wakeup_fd = None
    try:
        # Started inside the ``try``: an interrupt in any instant from here on
        # still ends the thread below.
        signals.thread.start()
        original_wakeup_fd = signal.set_wakeup_fd(signals.arrivals.fileno(), warn_on_full_buffer=False)
        for number, handler in handlers.items():
            signal.signal(number, handler)
        yield
    finally:
        try:
            for number, original in originals.items():
                signal.signal(number, original)
        finally:
            if original_wakeup_fd is not None:
                signal.set_wakeup_fd(original_wakeup_fd)
            signals.end()


class _ReceivedSignals:
    """The signals of one run, each as it arrives, and what they do."""

    def __init__(self, stop: threading.Event, ends_waits: Callable[[], bool], *, stopped_already: bool = False) -> None:
        self._stop = stop
        self._ends_waits = ends_waits
        self._received, self.arrivals = socket.socketpair()
        # Not ``select.select``: it refuses a file number over 1,023.
        self._to_read = select.poll()
        self._to_read.register(self._received, select.POLLIN)
        # The interpreter writes to it from inside a signal.
        self.arrivals.setblocking(False)
        self._arrived = 1 if stopped_already else 0
        # One entry for each signal that has to interrupt the process and has not done so.
        self._interrupts: list[int] = []
        self._interrupt_was_called = False
        self._main_thread = threading.main_thread().ident
        self.thread = threading.Thread(target=self._receive, name="elspeth-stop-signal", daemon=True)

    @property
    def arrived(self) -> int:
        return self._arrived

    def settle(self) -> None:
        """Called by a handler: let the thread do what the signals until now ask for."""
        self.arrivals.send(bytes([_THE_HANDLER_RAN]))
        # No lock is taken here: the sleep lets the other thread run.
        give_up_at = time.monotonic() + _HANDLER_WAITS_SECONDS
        while self._to_read.poll(0) and time.monotonic() < give_up_at:
            time.sleep(_HANDLER_LOOKS_EVERY_SECONDS)

    def interrupt(self, _signum: int, _frame: FrameType | None) -> None:
        """The handler of a signal that may interrupt. If the thread decides only after this call, it calls it once more."""
        self._interrupt_was_called = True
        self.settle()
        if self._interrupts:
            self._interrupts.pop()
            raise KeyboardInterrupt

    def _receive(self) -> None:
        own = 0
        # What was read stays in the socket until it is done: ``settle`` looks for that.
        while (byte := self._received.recv(1, socket.MSG_PEEK)[0]) != _THE_RUN_ENDED:
            if byte == signal.SIGINT and own:
                own -= 1
            elif byte in (_THE_HANDLER_RAN, signal.SIGINT, signal.SIGTERM):
                if not self._stop.is_set():
                    self._stop.set()
                if byte != _THE_HANDLER_RAN and self._interrupts_the_process(byte):
                    self._interrupts.append(byte)
                    if self._interrupt_was_called and self._main_thread is not None:
                        own += 1
                        signal.pthread_kill(self._main_thread, signal.SIGINT)
            self._received.recv(1)

    def _interrupts_the_process(self, signum: int) -> bool:
        self._arrived += 1
        if self._arrived == 1 or (self._arrived == 2 and self._ends_waits()):
            return False
        return signum == signal.SIGINT

    def end(self) -> None:
        # The thread cannot end where the main thread was interrupted with the
        # event's lock held: nothing releases that lock any more. The run ends
        # without it then, and it ends with the process.
        self.arrivals.setblocking(True)
        self.arrivals.send(bytes([_THE_RUN_ENDED]))
        if self.thread.is_alive():
            self.thread.join(timeout=_HANDLER_WAITS_SECONDS)
        if not self.thread.is_alive():
            self._received.close()
            self.arrivals.close()
