"""Waiting for a Landscape lock that somebody else holds, for as long as they hold it.

While a run works, a lock that is held is a reason to wait and not to end the
run. The run registers itself for its engine, and each wait then goes on until
the lock is given back, the run loses its authority, or somebody asks it to
stop. That includes the start of the run, before its record exists. An engine
without a registered run keeps each caller's own limit: a web request, a purge.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from time import monotonic
from weakref import WeakKeyDictionary

from sqlalchemy.engine import Connection, Engine

__all__ = [
    "START_STOPS",
    "HeldLockWait",
    "LockWaitStopped",
    "RunLockWaits",
    "bound_server_waits",
    "limit_waits",
    "run_is_registered",
    "stop_is_asked",
]

logger = logging.getLogger(__name__)

# How often a wait that goes on is reported again.
_REPORT_SECONDS = 60.0

# One wait inside a PostgreSQL server, which sees no stop. Provisional until measured.
_SERVER_WAIT = "SET LOCAL lock_timeout = '5000ms'"


class LockWaitStopped(BaseException):
    """A stop request ended the wait for a held lock before the waiting transaction ran.

    A control-flow signal, as :class:`KeyboardInterrupt` is: no handler may
    record it as the failure of a row, a plugin or an output.
    """


# What ends the start of a run on request. A command handles Ctrl-C itself only once rows are read.
START_STOPS = (LockWaitStopped, KeyboardInterrupt)


class RunLockWaits:
    """The wait policy of one run on its own engine, from :meth:`start` to :meth:`end`."""

    def __init__(self, engine: Engine, *, stop: threading.Event | None, check_authority: Callable[[], None] | None = None) -> None:
        self._engine = engine
        self._stop = stop
        self._stop_ends_waits: Callable[[], bool] | None = None
        self._check_authority = check_authority
        self._limited = threading.Event()
        self._previous: RunLockWaits | None = None

    def start(self) -> None:
        with _REGISTERED_GUARD:
            self._previous = _REGISTERED.get(self._engine)
            _REGISTERED[self._engine] = self

    def limit(self) -> None:
        """Give every wait its caller's own limit again. The run is ending, and only its end is still written."""
        self._limited.set()

    def end(self) -> None:
        self.limit()
        with _REGISTERED_GUARD:
            if _REGISTERED.get(self._engine) is not self:
                return
            if self._previous is None:
                del _REGISTERED[self._engine]
            else:
                _REGISTERED[self._engine] = self._previous

    @contextmanager
    def at_work(self) -> Iterator[None]:
        """Hold the policy for this block, however it ends."""
        self.start()
        try:
            yield
        finally:
            self.end()

    @contextmanager
    def stopped_by(self, stop: threading.Event, *, ends_waits: Callable[[], bool] | None = None) -> Iterator[None]:
        """Let ``stop`` end the waits inside this block.

        ``ends_waits`` is asked each time the signal is found set. While it
        says no, the run goes on waiting, so that it ends as it would have
        with the lock free.
        """
        previous, self._stop, self._stop_ends_waits = self._stop, stop, ends_waits
        try:
            yield
        finally:
            self._stop, self._stop_ends_waits = previous, None

    @property
    def limited(self) -> bool:
        return self._limited.is_set()

    @property
    def stopping(self) -> bool:
        """Whether a stop that ends the waits of the run is in hand."""
        if self._stop is None or not self._stop.is_set():
            return False
        return self._stop_ends_waits is None or self._stop_ends_waits()

    def check_authority(self) -> None:
        if self._check_authority is not None:
            self._check_authority()


_REGISTERED: WeakKeyDictionary[Engine, RunLockWaits] = WeakKeyDictionary()
_REGISTERED_GUARD = threading.Lock()


def run_is_registered(engine: Engine) -> bool:
    """Whether a run uses this engine now, also one that is stopping or ending."""
    with _REGISTERED_GUARD:
        return engine in _REGISTERED


def stop_is_asked(engine: Engine) -> bool:
    """Whether the run that uses this engine has a stop in hand that ends its waits."""
    with _REGISTERED_GUARD:
        run = _REGISTERED.get(engine)
    return run is not None and run.stopping


def limit_waits(engine: Engine) -> None:
    """Give the waits of the registered run their callers' own limits again, before the end of a failed start is written."""
    with _REGISTERED_GUARD:
        run = _REGISTERED.get(engine)
    if run is not None:
        run.limit()


def bound_server_waits(conn: Connection) -> None:
    """End each lock wait of this PostgreSQL transaction in a run's start after some seconds, so that its caller can ask again.

    SQLite waits in the driver and needs nothing. Statements that work keep the server's own limit.
    """
    if conn.dialect.name == "postgresql" and run_is_registered(conn.engine):
        conn.exec_driver_sql(_SERVER_WAIT)


class HeldLockWait:
    """One transaction's wait for a lock. Create it before the lock is first asked for.

    A transaction that starts after a stop that ends the waits belongs to the
    orderly end of the run and keeps its caller's own limit.
    """

    def __init__(self, engine: Engine, lock: str) -> None:
        with _REGISTERED_GUARD:
            run = _REGISTERED.get(engine)
        self._run = None if run is None or run.limited or run.stopping else run
        self._lock = lock
        self._since = monotonic()
        self._reported: float | None = None

    def may_repeat(self) -> bool:
        """Whether a run at work may start the transaction again. Raise when it lost its authority or is asked to stop."""
        run = self._run
        if run is None or run.limited:
            return False
        run.check_authority()
        if run.stopping:
            raise LockWaitStopped(
                f"Stopped after {monotonic() - self._since:.0f} s of waiting for {self._lock}. The waiting transaction did not run."
            )
        return True

    def goes_on(self) -> bool:
        """Whether the lock, which is held, may be asked for again without a limit.

        The caller holds no database lock when it calls this. False leaves
        the decision to the caller's own limit.
        """
        if not self.may_repeat():
            return False
        waited = monotonic() - self._since
        if self._reported is None or waited - self._reported >= _REPORT_SECONDS:
            self._reported = waited
            logger.warning(
                "The run is waiting for %s, which another writer holds (%d s so far). It goes on when the lock is released. "
                "Stopping this process ends the wait.",
                self._lock,
                waited,
            )
        return True
