"""Waiting for a Landscape lock that somebody else holds, for as long as they hold it.

While a run works, a lock that is held is a reason to wait and not to end the
run. The run registers itself for its engine, and each wait then goes on until
the lock is given back, the run loses its authority, or somebody asks it to
stop. That includes the start of the run, before its record exists. Once rows
are read, a stop leaves the lock the time that an ordinary write has, so that
the finished rows are written if it is released by then. An engine without a
registered run keeps each caller's own limit: a web request, a purge.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from time import monotonic
from weakref import WeakKeyDictionary

from sqlalchemy.engine import Connection, Engine

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS

__all__ = [
    "START_STOPS",
    "HeldLockWait",
    "LockStillHeld",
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

# How long a stop leaves a held lock once rows are read: as long as a write waits that belongs to no run.
_AFTER_A_STOP_SECONDS = DEFAULT_RUN_LIVENESS_WINDOW_SECONDS

# One wait inside a PostgreSQL server, which sees no stop. Provisional until measured.
_SERVER_WAIT = "SET LOCAL lock_timeout = '5000ms'"


class LockWaitStopped(BaseException):
    """A stop request ended the wait for a held lock before the waiting transaction ran.

    A control-flow signal, as :class:`KeyboardInterrupt` is: no handler may
    record it as the failure of a row, a plugin or an output.
    """

    #: Set by the first write after the stop that found the lock still held.
    lock_still_held = False


class LockStillHeld(RuntimeError):
    """A write at a stop asked once for a lock that another session holds. Nothing of it was written."""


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
        self._reads_rows = False
        self._was_stopped = False
        self._interrupted = False
        self._gave_up = threading.Event()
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
        """Let ``stop`` end the waits inside this block, where the run reads its rows.

        A wait that the stop finds goes on for as long as an ordinary write
        waits for a lock. The end of the run needs the same lock, so this costs
        no time when it is released by then. And a run whose input was not kept
        is not resumed: its finished rows are written now or never.

        ``ends_waits`` is asked each time the signal is found set. While it
        says no, the run goes on waiting without that limit, so that it ends as
        it would have with the lock free.
        """
        previous, self._stop, self._stop_ends_waits, self._reads_rows = self._stop, stop, ends_waits, True
        try:
            yield
        finally:
            self._was_stopped = self.stopping
            self._stop, self._stop_ends_waits, self._reads_rows = previous, None, False

    @property
    def limited(self) -> bool:
        return self._limited.is_set()

    @property
    def stopping(self) -> bool:
        """Whether a stop that ends the waits of the run is in hand."""
        if self._stop is None or not self._stop.is_set():
            return False
        return self._stop_ends_waits is None or self._stop_ends_waits()

    @property
    def outlasts_a_stop(self) -> bool:
        """Whether a wait that a stop finds may go on for some time."""
        return self._reads_rows

    @property
    def gave_up(self) -> bool:
        """Whether a stopped run has waited long enough. The writes that end it then ask once each."""
        return self._gave_up.is_set()

    def give_up(self) -> None:
        """End the waits of a run that is stopped."""
        if self.stopping or self._was_stopped:
            self._gave_up.set()

    def interrupted(self) -> bool:
        """Whether an interrupt only ends the waits. If not, it must reach the process."""
        if self._interrupted or not (self.stopping or self._was_stopped):
            return False
        self._interrupted = True
        self.give_up()
        return True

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


def bound_server_waits(conn: Connection, *, one_try: bool = False) -> None:
    """End each lock wait of this PostgreSQL transaction after some seconds, in a run or for a write with ``one_try``.

    A caller in a run's start can then ask again.

    SQLite waits in the driver and needs nothing. Statements that work keep the server's own limit.
    """
    if conn.dialect.name == "postgresql" and (one_try or run_is_registered(conn.engine)):
        conn.exec_driver_sql(_SERVER_WAIT)


class HeldLockWait:
    """One transaction's wait for a lock. Create it before the lock is first asked for.

    A transaction that starts after a stop that ends the waits belongs to the
    orderly end of the run and keeps its caller's own limit.
    """

    def __init__(self, engine: Engine, lock: str) -> None:
        with _REGISTERED_GUARD:
            run = _REGISTERED.get(engine)
        self._registered = run
        self._run = None if run is None or run.limited or run.stopping else run
        self._stopped_since: float | None = None
        self._lock = lock
        self._since = monotonic()
        self._reported: float | None = None
        self._granted = False

    @contextmanager
    def asking(self) -> Iterator[None]:
        """One request for the lock. An interrupt that only ends the waits ends here, and the caller asks once more."""
        try:
            yield
        except KeyboardInterrupt:
            if self._granted or not self.interrupted():
                raise

    def granted(self) -> None:
        """The caller has the lock. An interrupt from now on is one in its work."""
        self._granted = True

    @property
    def asks_once(self) -> bool:
        """Whether this write no longer waits, because the run was stopped and a wait before it was long enough."""
        return self._registered is not None and self._registered.gave_up

    def give_up(self) -> None:
        """Let the writes that follow ask once each, if the run is stopped: this one has used up its time."""
        if self._registered is not None:
            self._registered.give_up()

    def interrupted(self) -> bool:
        """Whether a KeyboardInterrupt in this wait is the second signal of a stop.

        That one ends the waits, and the run still ends in order, as far as the
        lock lets it. Without a stop, and from the third signal on, the answer
        is no: the interrupt then ends the process.
        """
        return self._registered is not None and self._registered.interrupted()

    def may_repeat(self) -> bool:
        """Whether a run at work may start the transaction again. Raise when it lost its authority or a stop ends the wait."""
        run = self._run
        if run is None or run.limited:
            return False
        run.check_authority()
        if run.stopping:
            now = monotonic()
            if self._stopped_since is None:
                self._stopped_since = now
            if run.outlasts_a_stop:
                if now - self._stopped_since < _AFTER_A_STOP_SECONDS and not run.gave_up:
                    return True
                run.give_up()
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
