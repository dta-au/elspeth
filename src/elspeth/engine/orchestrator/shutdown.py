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

import queue
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from types import FrameType

from elspeth.contracts.coordination import StopCause
from elspeth.contracts.errors import OrchestrationInvariantError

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


def stop_signal_context(
    shutdown_event: threading.Event | None, stop_cause: Callable[[], StopCause] | None
) -> AbstractContextManager[tuple[threading.Event, Callable[[], StopCause] | None]]:
    """The stop signal of one run, with whoever names the cause of a stop.

    A caller that passes its own signal names the cause, or names none: then
    every stop is a user's stop. Without a signal of the caller's the engine
    handles the process's signals for the time of the run, and a signal is
    always the host's stop.
    """
    refuse_cause_without_stop_signal(shutdown_event, stop_cause)
    if shutdown_event is not None:
        return nullcontext((shutdown_event, stop_cause))
    return shutdown_handler_context()


def _the_host_stops() -> StopCause:
    return StopCause.HOST


@contextmanager
def shutdown_handler_context() -> Iterator[tuple[threading.Event, Callable[[], StopCause]]]:
    """Install SIGINT/SIGTERM handlers that set a shutdown event, and name the cause of that stop.

    Either signal stops this process and not the run. SIGTERM is what a host
    sends a process it is about to end (a service manager, a container
    runtime, a machine going down). SIGINT is the person at the terminal, who
    pauses the run. The run is meant to go on after both, so the cause of
    either is ``StopCause.HOST``: a row in work goes back undecided, and
    whoever resumes the run finishes it.

    On first signal: the event is set, and the default SIGINT/SIGTERM handlers
    are restored (so a second signal force-kills instead of re-entering
    graceful handling).

    The handler does not set the event itself. A handler runs in the main
    thread between two of its instructions, and ``threading.Event`` guards its
    flag with a plain lock: where the main thread already holds that lock
    (inside its own wait on the event, or inside the handler of an earlier
    signal), a handler that asked for it would never return, and the process
    would answer no further signal. The handler hands the signal to a thread
    that lives for the time of the run and sets the event from there, and
    waits for it without taking a lock: the stop is in force when the handler
    returns. Only where the main thread holds the event's lock does the
    handler return first, after ``_HANDLER_WAITS_SECONDS``; the event follows
    as soon as the main thread lets go.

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

    original_sigint = signal.getsignal(signal.SIGINT)
    original_sigterm = signal.getsignal(signal.SIGTERM)
    # A signal's number, or None when the run ends without one.
    received: queue.SimpleQueue[int | None] = queue.SimpleQueue()

    the_event_is_set: list[bool] = []

    def _set_the_event_for_the_first_signal() -> None:
        if received.get() is not None:
            shutdown_event.set()
            the_event_is_set.append(True)

    relay = threading.Thread(target=_set_the_event_for_the_first_signal, name="elspeth-stop-signal", daemon=True)

    def _handler(signum: int, _frame: FrameType | None) -> None:
        # SimpleQueue.put may be entered again from the same thread, which a
        # second signal inside this handler does.
        received.put(signum)
        # Restore explicit second-signal policies so repeated SIGINT/SIGTERM
        # escalates instead of re-entering graceful handling while draining.
        signal.signal(signal.SIGINT, signal.default_int_handler)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        # No lock is taken here: the sleep lets the other thread run.
        give_up_at = time.monotonic() + _HANDLER_WAITS_SECONDS
        while not the_event_is_set and time.monotonic() < give_up_at:
            time.sleep(_HANDLER_LOOKS_EVERY_SECONDS)

    try:
        # Started inside the ``try``: an interrupt in any instant from here on
        # still ends the thread below.
        relay.start()
        signal.signal(signal.SIGINT, _handler)
        signal.signal(signal.SIGTERM, _handler)
        yield shutdown_event, _the_host_stops
    finally:
        try:
            signal.signal(signal.SIGINT, original_sigint)
            signal.signal(signal.SIGTERM, original_sigterm)
        finally:
            # The thread takes one entry and ends: a signal's, or this one.
            # It cannot end where a second signal interrupted the main thread
            # with the event's lock held: nothing releases that lock any more.
            # The run ends without it then, and it ends with the process.
            received.put(None)
            if relay.is_alive():
                relay.join(timeout=_HANDLER_WAITS_SECONDS)
