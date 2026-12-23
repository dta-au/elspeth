"""Waiting for a Landscape lock that somebody else holds, for as long as they hold it.

While a run works, a lock that is held is a reason to wait and not to end the
run. The run registers itself for its engine, and each wait then goes on until
the lock is given back, the run loses its authority, or somebody asks it to
stop. An engine without a registered run keeps each caller's own limit: a
command that has not started its run yet, a web request, a purge.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from time import monotonic
from weakref import WeakKeyDictionary

from sqlalchemy.engine import Engine

__all__ = ["HeldLockWait", "LockWaitStopped", "RunLockWaits"]

logger = logging.getLogger(__name__)

# How often a wait that goes on is reported again.
_REPORT_SECONDS = 60.0


class LockWaitStopped(BaseException):
    """A stop request ended the wait for a held lock before the waiting transaction ran.

    A control-flow signal, as :class:`KeyboardInterrupt` is: no handler may
    record it as the failure of a row, a plugin or an output.
    """


class RunLockWaits:
    """The wait policy of one run on its own engine, from :meth:`start` to :meth:`end`."""

    def __init__(self, engine: Engine, *, stop: threading.Event | None, check_authority: Callable[[], None] | None = None) -> None:
        self._engine = engine
        self._stop = stop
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
    def stopped_by(self, stop: threading.Event) -> Iterator[None]:
        """Let ``stop`` end the waits inside this block."""
        previous, self._stop = self._stop, stop
        try:
            yield
        finally:
            self._stop = previous

    @property
    def limited(self) -> bool:
        return self._limited.is_set()

    @property
    def stopping(self) -> bool:
        return self._stop is not None and self._stop.is_set()

    def check_authority(self) -> None:
        if self._check_authority is not None:
            self._check_authority()


_REGISTERED: WeakKeyDictionary[Engine, RunLockWaits] = WeakKeyDictionary()
_REGISTERED_GUARD = threading.Lock()


class HeldLockWait:
    """One transaction's wait for a lock. Create it before the lock is first asked for.

    A transaction that starts after the stop request belongs to the orderly
    end of the run and keeps its caller's own limit.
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
                "A stop request ends the wait.",
                self._lock,
                waited,
            )
        return True
