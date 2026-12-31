"""A stop signal that arrives at an awkward moment still stops the run.

A signal handler runs in the main thread, between two of its instructions.
``threading.Event`` guards its flag with a plain lock, so a handler that set
the stop event itself could not return when the main thread already held
that lock: inside its own wait on the event, or inside the same handler for
an earlier signal. The process then answered no signal at all.

Each case places the signal exactly, in a process of its own: a process that
cannot go on prints every stack after a while and ends with 1.

The handler returns with the stop in force wherever the event's lock is free
(``test_graceful_shutdown.py`` reads the event in the same instant); in the
placements here it returns first and the event follows.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import textwrap
import threading
import time
from typing import Any

import pytest

from elspeth.contracts.coordination import StopCause
from elspeth.engine.orchestrator.shutdown import shutdown_handler_context

_GIVE_UP_AFTER_SECONDS = 30

_PREAMBLE = f"""
import faulthandler, signal, sys, threading, time
from elspeth.engine.orchestrator.shutdown import shutdown_handler_context

faulthandler.dump_traceback_later({_GIVE_UP_AFTER_SECONDS}, exit=True)
sent = []
"""

_INSIDE_THE_WAIT = (
    _PREAMBLE
    + """
with shutdown_handler_context() as (event, cause):
    def at_call(frame, what, arg):
        # The main thread enters Condition.wait with the event's lock held.
        if what == "call" and frame.f_code is threading.Condition.wait.__code__ and frame.f_locals.get("self") is event._cond and not sent:
            sent.append(1)
            signal.raise_signal(signal.Signals[sys.argv[1]])
    sys.setprofile(at_call)
    try:
        stopped = event.wait(timeout=20)
    finally:
        sys.setprofile(None)
    print(f"sent={bool(sent)} stopped={stopped} cause={cause().name}", flush=True)
"""
)

_INSIDE_THE_SETTING_OF_THE_EVENT = (
    _PREAMBLE
    + """
first, second = (signal.Signals[name] for name in sys.argv[1:3])

def at_call(frame, what, arg):
    # Whoever sets the event has reached notify_all: the event's lock is held there.
    if what == "call" and frame.f_code is threading.Condition.notify_all.__code__ and not sent and frame.f_locals.get("self") is watched[0]._cond:
        sent.append(1)
        signal.raise_signal(second)

watched = []
threading.setprofile(at_call)
with shutdown_handler_context() as (event, cause):
    watched.append(event)
    sys.setprofile(at_call)
    interrupted = False
    raised = []
    while True:
        try:
            if not raised:
                raised.append(1)
                signal.raise_signal(first)
            stopped = event.wait(timeout=20)
            time.sleep(0.2)  # an interrupt that is still on its way arrives inside this block
            break
        except KeyboardInterrupt:
            interrupted = True
    sys.setprofile(None)
    print(f"sent={bool(sent)} stopped={stopped} interrupted={interrupted}", flush=True)
"""
)

_INTERRUPTED_WITH_THE_LOCK_OF_THE_EVENT_HELD = (
    _PREAMBLE
    + """
main = threading.main_thread().ident

def at_return(frame, what, arg):
    # The main thread has just taken the event's lock and has not entered the block that lets go of it.
    if what == "return" and frame.f_code is threading.Condition.__enter__.__code__ and frame.f_locals.get("self") is watched[0]._cond and not sent:
        sent.append(1)
        # The second signal arrives while the first one's handler waits for the event to be set.
        threading.Timer(0.2, signal.pthread_kill, (main, signal.SIGINT)).start()
        signal.raise_signal(signal.Signals[sys.argv[1]])

watched = []
interrupted = False
try:
    with shutdown_handler_context() as (event, cause):
        watched.append(event)
        # A worker of the run that pauses until the stop. The process does not end before it does.
        threading.Thread(target=event.wait).start()
        time.sleep(0.2)
        sys.setprofile(at_return)
        event.wait(timeout=20)
except KeyboardInterrupt:
    interrupted = True
sys.setprofile(None)
print(f"sent={bool(sent)} interrupted={interrupted}", flush=True)
"""
)

_INSIDE_THE_HANDLER = (
    _PREAMBLE
    + """
first, second = (signal.Signals[name] for name in sys.argv[1:3])
with shutdown_handler_context() as (event, cause):
    handler = signal.getsignal(first)
    def at_call(frame, what, arg):
        # The first signal's handler has just been entered and has reset nothing yet.
        if what == "call" and frame.f_code is handler.__code__ and not sent:
            sent.append(1)
            signal.raise_signal(second)
    sys.setprofile(at_call)
    try:
        signal.raise_signal(first)
        stopped = event.wait(timeout=20)
    finally:
        sys.setprofile(None)
    print(f"sent={bool(sent)} stopped={stopped} cause={cause().name}", flush=True)
"""
)


_WITH_MANY_FILES_OPEN = (
    _PREAMBLE
    + """
import os, resource

resource.setrlimit(resource.RLIMIT_NOFILE, (4096, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
kept = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
with shutdown_handler_context() as (event, cause):
    signal.raise_signal(signal.Signals[sys.argv[1]])
    print(f"highest={max(kept) > 1024} stopped={event.wait(timeout=20)} cause={cause().name}", flush=True)
"""
)


def _in_a_process_of_its_own(script: str, *names: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), *names],
        capture_output=True,
        text=True,
        timeout=4 * _GIVE_UP_AFTER_SECONDS,
        check=False,
    )


@pytest.mark.parametrize("received", ["SIGTERM", "SIGINT"])
def test_a_signal_that_arrives_inside_the_wait_on_the_stop_event_stops_the_run(received: str) -> None:
    ended = _in_a_process_of_its_own(_INSIDE_THE_WAIT, received)

    assert (ended.returncode, ended.stdout.strip()) == (0, "sent=True stopped=True cause=HOST"), ended.stderr[-3000:]


# On a busy host the second signal can fall into the exchange of the handlers, where the interpreter drops it.
@pytest.mark.timing_sensitive
@pytest.mark.parametrize("first", ["SIGTERM", "SIGINT"])
def test_a_second_interrupt_while_the_event_is_being_set_interrupts_the_process(first: str) -> None:
    """The first signal has been taken, so the second has its ordinary effect: an interrupt."""
    ended = _in_a_process_of_its_own(_INSIDE_THE_SETTING_OF_THE_EVENT, first, "SIGINT")

    assert (ended.returncode, ended.stdout.strip()) == (0, "sent=True stopped=True interrupted=True"), ended.stderr[-3000:]


@pytest.mark.parametrize("first", ["SIGTERM", "SIGINT"])
def test_a_second_interrupt_while_the_main_thread_takes_the_events_lock_still_ends_the_process(first: str) -> None:
    """It must not leave the lock taken: a worker that waits on the event would then never end, nor would the process."""
    ended = _in_a_process_of_its_own(_INTERRUPTED_WITH_THE_LOCK_OF_THE_EVENT_HELD, first)

    assert (ended.returncode, ended.stdout.strip()) == (0, "sent=True interrupted=True"), ended.stderr[-3000:]


# On a busy host the second signal can fall into the exchange of the handlers, where the interpreter drops it.
@pytest.mark.timing_sensitive
@pytest.mark.parametrize("first", ["SIGTERM", "SIGINT"])
def test_a_second_termination_signal_while_the_event_is_being_set_ends_the_process(first: str) -> None:
    """The first signal has been taken, so the second has its ordinary effect: the process ends at once."""
    ended = _in_a_process_of_its_own(_INSIDE_THE_SETTING_OF_THE_EVENT, first, "SIGTERM")

    assert ended.returncode == -signal.SIGTERM, (ended.returncode, ended.stdout, ended.stderr[-3000:])


@pytest.mark.parametrize("received", ["SIGTERM", "SIGINT"])
def test_a_signal_stops_a_run_with_more_than_a_thousand_open_files(received: str) -> None:
    ended = _in_a_process_of_its_own(_WITH_MANY_FILES_OPEN, received)

    assert (ended.returncode, ended.stdout.strip()) == (0, "highest=True stopped=True cause=HOST"), ended.stderr[-3000:]


@pytest.mark.parametrize(("first", "second"), [("SIGTERM", "SIGINT"), ("SIGINT", "SIGTERM"), ("SIGINT", "SIGINT"), ("SIGTERM", "SIGTERM")])
def test_a_second_signal_inside_the_first_signals_handler_is_taken_as_well(first: str, second: str) -> None:
    ended = _in_a_process_of_its_own(_INSIDE_THE_HANDLER, first, second)

    assert (ended.returncode, ended.stdout.strip()) == (0, "sent=True stopped=True cause=HOST"), ended.stderr[-3000:]


@pytest.mark.parametrize("received", [None, signal.SIGTERM, signal.SIGINT])
def test_nothing_of_the_handling_outlives_the_run(received: signal.Signals | None) -> None:
    """A second run in the same process starts with the threads the first one found."""
    before = set(threading.enumerate())

    with shutdown_handler_context() as (event, named):
        if received is not None:
            handler = signal.getsignal(received)
            assert callable(handler)
            handler(received, None)
            assert event.wait(timeout=_GIVE_UP_AFTER_SECONDS)
            assert named() is StopCause.HOST

    assert set(threading.enumerate()) == before


@pytest.mark.parametrize("interrupted_after", ["the_thread_has_started", "the_first_handler_is_restored", "both_handlers_are_restored"])
def test_an_interrupt_while_the_handling_is_set_up_or_taken_down_leaves_no_thread_behind(
    monkeypatch: pytest.MonkeyPatch, interrupted_after: str
) -> None:
    """Ctrl-C in the few instructions around the run's own handlers: the thread still ends with the run."""
    before = set(threading.enumerate())
    handlers_before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    start_the_thread = threading.Thread.start
    set_the_handler = signal.signal
    handlers_set: list[int] = []

    def start_and_interrupt(thread: threading.Thread) -> None:
        start_the_thread(thread)
        if interrupted_after == "the_thread_has_started":
            raise KeyboardInterrupt

    def set_and_interrupt(signum: int, handler: Any) -> Any:
        previous = set_the_handler(signum, handler)
        handlers_set.append(signum)
        # The run sets two handlers and restores two.
        restored = len(handlers_set) - 2
        if (interrupted_after, restored) in {("the_first_handler_is_restored", 1), ("both_handlers_are_restored", 2)}:
            raise KeyboardInterrupt
        return previous

    monkeypatch.setattr(threading.Thread, "start", start_and_interrupt)
    monkeypatch.setattr(signal, "signal", set_and_interrupt)
    try:
        with pytest.raises(KeyboardInterrupt), shutdown_handler_context():
            pass
    finally:
        monkeypatch.undo()
        set_the_handler(signal.SIGINT, handlers_before[0])
        set_the_handler(signal.SIGTERM, handlers_before[1])

    assert set(threading.enumerate()) == before


@pytest.mark.parametrize("received", [signal.SIGTERM, signal.SIGINT])
def test_the_stop_follows_the_signal_at_once(received: signal.Signals) -> None:
    """The event is set by another thread: a waiting main thread still sees it without a noticeable delay."""
    slowest = 0.0
    for _ in range(50):
        with shutdown_handler_context() as (event, _named):
            sent_at = time.perf_counter()
            try:
                signal.raise_signal(received)
                assert event.wait(timeout=_GIVE_UP_AFTER_SECONDS)
            finally:
                slowest = max(slowest, time.perf_counter() - sent_at)

    assert slowest < 0.5, f"the slowest of 50 stops came {slowest:.3f} s after its signal"
