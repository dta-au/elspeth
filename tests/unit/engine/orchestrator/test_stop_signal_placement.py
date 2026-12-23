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


@pytest.mark.parametrize("first", ["SIGTERM", "SIGINT"])
def test_a_second_interrupt_while_the_event_is_being_set_interrupts_the_process(first: str) -> None:
    """The first signal has been taken, so the second has its ordinary effect: an interrupt."""
    ended = _in_a_process_of_its_own(_INSIDE_THE_SETTING_OF_THE_EVENT, first, "SIGINT")

    assert (ended.returncode, ended.stdout.strip()) == (0, "sent=True stopped=True interrupted=True"), ended.stderr[-3000:]


@pytest.mark.parametrize("first", ["SIGTERM", "SIGINT"])
def test_a_second_termination_signal_while_the_event_is_being_set_ends_the_process(first: str) -> None:
    """The first signal has been taken, so the second has its ordinary effect: the process ends at once."""
    ended = _in_a_process_of_its_own(_INSIDE_THE_SETTING_OF_THE_EVENT, first, "SIGTERM")

    assert ended.returncode == -signal.SIGTERM, (ended.returncode, ended.stdout, ended.stderr[-3000:])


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
