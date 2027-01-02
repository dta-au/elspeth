"""Waits inside a plugin call: which count towards elapsed-time budgets, and which renew the claim."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Lock


class LimiterWaitClock:
    """Wall time spent in at least one acquire within a single budget.

    A row may dispatch concurrent queries. Only the first entrance and last
    exit change its clock, so overlapping waits pause the budget just once.
    Each query can also open its own scope, independent of sibling waits.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._active = 0
        self._started = 0.0
        self._total = 0.0
        self._observed = False
        self._failed = False
        self._service_waits = 0

    def _enter(self) -> None:
        with self._lock:
            if self._active == 0:
                self._started = time.monotonic()
                self._observed = True
            self._active += 1

    def _leave(self, *, granted: bool) -> None:
        with self._lock:
            self._active -= 1
            if not granted:
                self._failed = True
            if self._active == 0:
                self._total += time.monotonic() - self._started

    def needs_shutdown_drain(self) -> bool:
        """An active or failed acquire may still owe no-send audit records.

        A failure stays visible after the last wait ends. Workers record the
        transport and semantic calls after leaving the timed acquire.
        """
        with self._lock:
            return self._active > 0 or self._failed

    def _waited_locked(self) -> float:
        return self._total + (time.monotonic() - self._started if self._active else 0.0)

    def _hold(self, change: int) -> None:
        with self._lock:
            self._service_waits += change

    def holds_claim(self) -> bool:
        """Whether a worker of this budget is in a wait during which the claim is renewed."""
        with self._lock:
            return self._active > 0 or self._service_waits > 0

    def waited_seconds(self) -> float:
        """Include the elapsed portion of any waits still in progress."""
        with self._lock:
            return self._waited_locked()

    def waited_ms_or_none(self) -> float | None:
        """Distinguish an immediate grant from a scope that never acquired."""
        with self._lock:
            return self._waited_locked() * 1000 if self._observed else None

    def monotonic(self) -> float:
        """Read a deadline clock that stops while workers wait for admission."""
        with self._lock:
            return (self._started if self._active else time.monotonic()) - self._total

    @contextmanager
    def pause(self) -> Iterator[None]:
        """Exclude an unanswered counter request for every waiter on this clock."""
        self._enter()
        try:
            yield
        finally:
            self._leave(granted=True)


_budgets: ContextVar[tuple[LimiterWaitClock, ...]] = ContextVar("limiter_wait_budgets", default=())
_cancellations: ContextVar[tuple[Event, ...]] = ContextVar("limiter_wait_cancellations", default=())
uncapped_run_calls: ContextVar[bool] = ContextVar("uncapped_run_calls", default=False)

# Not carried to other threads by bind_limiter_waits: only the thread that
# holds the row's claim may renew its lease.
_renewal: ContextVar[Callable[[], None] | None] = ContextVar("limiter_wait_renewal", default=None)


@contextmanager
def renew_claim_during_limiter_waits(renew: Callable[[], None] | None) -> Iterator[None]:
    """Let limiter waits of this thread, and waits for a service that is away, renew the claim."""
    token = _renewal.set(renew)
    try:
        yield
    finally:
        _renewal.reset(token)


def limiter_wait_renewal() -> Callable[[], None] | None:
    """Return the claim renewal of this thread's current plugin call, if any."""
    return _renewal.get()


@contextmanager
def exclude_limiter_waits() -> Iterator[LimiterWaitClock]:
    """Track limiter waits for this budget and all enclosing budgets."""
    waits = LimiterWaitClock()
    token = _budgets.set((*_budgets.get(), waits))
    try:
        yield waits
    finally:
        _budgets.reset(token)


@contextmanager
def measuring_limiter_wait() -> Iterator[None]:
    """Bracket an acquire, including exceptional and interrupted exits."""
    budgets = _budgets.get()
    for budget in budgets:
        budget._enter()
    granted = False
    try:
        yield
        granted = True
    finally:
        for budget in reversed(budgets):
            budget._leave(granted=granted)


@contextmanager
def waiting_for_service() -> Iterator[None]:
    """Bracket the pause before a service that gave no answer is asked again.

    The claim is renewed as in a limiter wait. The clocks go on: this wait has
    a limit of its own, and it owes no audit record when the run stops.
    """
    budgets = _budgets.get()
    for budget in budgets:
        budget._hold(1)
    try:
        yield
    finally:
        for budget in budgets:
            budget._hold(-1)


def limiter_cancellations() -> tuple[Event, ...]:
    """Return cancellation signals from every enclosing pool and lease."""
    return _cancellations.get()


@contextmanager
def cancel_limiter_waits_on(event: Event) -> Iterator[None]:
    """Interrupt acquisitions in this scope if the caller loses authority."""
    token = _cancellations.set((*limiter_cancellations(), event))
    try:
        yield
    finally:
        _cancellations.reset(token)


def bind_limiter_waits[**P, R](worker: Callable[P, R], *, cancellations: tuple[Event, ...] = ()) -> Callable[P, R]:
    """Carry only limiter budgets and cancellation signals across a worker handoff."""
    budgets = _budgets.get()
    signals = (*_cancellations.get(), *cancellations)
    uncapped = uncapped_run_calls.get()

    def bound(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _budgets.set(budgets)
        signal_token = _cancellations.set(signals)
        cap_token = uncapped_run_calls.set(uncapped)
        try:
            return worker(*args, **kwargs)
        finally:
            uncapped_run_calls.reset(cap_token)
            _cancellations.reset(signal_token)
            _budgets.reset(token)

    return bound
