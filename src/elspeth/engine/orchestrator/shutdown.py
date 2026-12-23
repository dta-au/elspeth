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

import signal
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from types import FrameType

from elspeth.contracts.coordination import StopCause
from elspeth.contracts.errors import OrchestrationInvariantError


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
    handles the process's signals for the time of the run.
    """
    refuse_cause_without_stop_signal(shutdown_event, stop_cause)
    if shutdown_event is not None:
        return nullcontext((shutdown_event, stop_cause))
    return shutdown_handler_context()


@contextmanager
def shutdown_handler_context() -> Iterator[tuple[threading.Event, Callable[[], StopCause]]]:
    """Install SIGINT/SIGTERM handlers that set a shutdown event, and name the cause of that stop.

    SIGTERM is what a host sends a process it is about to end (a service
    manager, a container runtime, a machine going down): the run is meant to
    go on, so the cause is ``StopCause.HOST``. SIGINT is the person at the
    terminal: ``StopCause.USER``. The first signal decides, and it is kept
    before the event is set.

    On first signal: sets the event, restores default SIGINT/SIGTERM handlers
    (so a second signal force-kills instead of re-entering graceful handling).

    When called from a non-main thread (e.g., programmatic/embedded usage),
    signal registration is skipped — Python raises ValueError if
    signal.signal() is called outside the main thread.  The returned
    Event still works; it just won't be triggered by OS signals.

    Yields the Event for the processing loop to check, and the function
    that names the cause.
    Restores original handlers in finally block (main thread only).
    """
    shutdown_event = threading.Event()
    received: list[int] = []

    def cause() -> StopCause:
        return StopCause.HOST if received[:1] == [signal.SIGTERM] else StopCause.USER

    # signal.signal() can only be called from the main thread.
    # In embedded/programmatic usage the orchestrator may run on a
    # worker thread — fall back to a plain event without handlers.
    if threading.current_thread() is not threading.main_thread():
        yield shutdown_event, cause
        return

    original_sigint = signal.getsignal(signal.SIGINT)
    original_sigterm = signal.getsignal(signal.SIGTERM)

    def _handler(signum: int, _frame: FrameType | None) -> None:
        received.append(signum)
        shutdown_event.set()
        # Restore explicit second-signal policies so repeated SIGINT/SIGTERM
        # escalates instead of re-entering graceful handling while draining.
        signal.signal(signal.SIGINT, signal.default_int_handler)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)
    try:
        yield shutdown_event, cause
    finally:
        signal.signal(signal.SIGINT, original_sigint)
        signal.signal(signal.SIGTERM, original_sigterm)
