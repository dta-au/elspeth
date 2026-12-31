"""Waiting for a Landscape lock that somebody else holds, for as long as they hold it.

While a run works, a lock that is held is a reason to wait and not to end the
run. The run registers itself for its engine, and each wait then goes on until
the lock is given back, the run loses its authority, or somebody asks it to
stop. That includes the start of the run, before its record exists. Once rows
are read, a stop leaves the lock the time that an ordinary write has, so that
the finished rows are written if it is released by then. An engine without a
registered run keeps the caller's own limit, for example on a web request.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from queue import Empty, SimpleQueue
from time import monotonic
from types import TracebackType
from weakref import WeakKeyDictionary

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Connection, Engine, ExceptionContext
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.contracts.database_url import parse_database_url
from elspeth.core.landscape.connection_keepalive import keep_connections_alive
from elspeth.core.landscape.server_lock_waits import (
    end_waits,
    longest_wait_of_run,
    name_sessions,
    sessions_of_the_main_thread,
    waiting_sessions,
)

__all__ = [
    "START_STOPS",
    "HeldLockWait",
    "LockStillHeld",
    "LockWaitStopped",
    "RunLockWaits",
    "bound_server_waits",
    "limit_waits",
    "report_ended_waits_as_stops",
    "run_is_registered",
    "seconds_waited_in_this_process",
    "stop_is_asked",
    "wait_was_ended_in_server",
]

logger = logging.getLogger(__name__)

# How often a wait that goes on is reported again.
_REPORT_SECONDS = 60.0

# How long a stop leaves a held lock once rows are read: as long as a write waits that belongs to no run.
_AFTER_A_STOP_SECONDS = DEFAULT_RUN_LIVENESS_WINDOW_SECONDS

# One wait inside a PostgreSQL server, which sees no stop. Provisional until measured.
_SERVER_WAIT = "SET LOCAL lock_timeout = '5000ms'"

# How often a stopped run looks for its waits inside a PostgreSQL server, and
# how long each write that ends the run may wait there once the run gave up.
# Before the stop it asks nothing. Provisional until measured.
_LOOKS_EVERY_SECONDS = 0.5

# How often a run on the command line looks whether it waits inside a
# PostgreSQL server, and how long it waited before that is told. Provisional.
_TELLS_EVERY_SECONDS = 5.0

# How long the thread that receives the signals waits for the answer of the server.
_ANSWER_SECONDS = 2.0

_IN_THE_SERVER = "a lock in the Landscape database"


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

    def __init__(
        self, engine: Engine, *, run_id: str, stop: threading.Event | None, check_authority: Callable[[], None] | None = None
    ) -> None:
        self._engine = engine
        self._run_id = run_id
        self._server_name: str | None = None
        self._stop = stop
        self._stop_ends_waits: Callable[[], bool] | None = None
        self._check_authority = check_authority
        self._limited = threading.Event()
        self._reads_rows = False
        self._was_stopped = False
        self._interrupted = False
        self._gave_up = threading.Event()
        self._previous: RunLockWaits | None = None
        #: The transactions that have asked for a lock and do not have it yet. Each leaves the set however its wait ends.
        self.waiting: set[HeldLockWait] = set()
        self._server: _ServerWatch | None = None
        #: The write transactions of the run that are open now, and when the last one ended. On SQLite each has the write lock.
        self.writing: set[HeldLockWait] = set()
        self.wrote_until = 0.0
        #: When the log last said that the run waits.
        self.told: float | None = None

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def held_since(self) -> float | None:
        """Since when this run has been refused a lock that is not its own, or None. Only for waits in this process."""
        # A copy: other threads begin and end their waits meanwhile.
        refused = [wait.since for wait in tuple(self.waiting) if wait.refused]
        return None if self.writing or not refused else max(min(refused), self.wrote_until)

    def tell(self, lock: str, waited: float) -> None:
        self.told = monotonic()
        logger.warning(
            "The run is waiting for %s, which another writer holds (%d s so far). It goes on when the lock is released. "
            "Stopping this process ends the wait.",
            lock,
            waited,
        )

    def start(self) -> None:
        with _REGISTERED_GUARD:
            self._previous = _REGISTERED.get(self._engine)
            _REGISTERED[self._engine] = self
        self._server_name = name_sessions(self._engine, self._run_id)

    def limit(self) -> None:
        """Give every wait its caller's own limit again. The run is ending, and only its end is still written."""
        self._limited.set()

    def end(self) -> None:
        self.limit()
        if self._server is not None:
            self._server.end()
            self._server = None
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
    def stopped_by(self, stop: threading.Event, *, ends_waits: Callable[[], bool] | None = None, tells: bool = False) -> Iterator[None]:
        """Let ``stop`` end the waits inside this block, where the run reads its rows.

        A wait that the stop finds goes on for as long as an ordinary write
        waits for a lock. The end of the run needs the same lock, so this costs
        no time when it is released by then. And a run whose input was not kept
        is not resumed: its finished rows are written now or never.

        ``ends_waits`` is asked each time the signal is found set. While it
        says no, the run goes on waiting without that limit, so that it ends as
        it would have with the lock free.

        ``tells`` says that somebody reads the log of this process: a wait
        inside a PostgreSQL server is then told there as other waits are.
        """
        previous, self._stop, self._stop_ends_waits, self._reads_rows = self._stop, stop, ends_waits, True
        if self._server_name is not None and self._server is None:
            self._server = _ServerWatch(self, self._engine, self._server_name, tells=tells)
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

    @property
    def second_signal_is_spent(self) -> bool:
        """Whether a signal has ended the waits, so that the next one interrupts the process."""
        return self._interrupted

    def interrupted(self) -> bool:
        """Whether an interrupt only ends the waits. If not, it must reach the process."""
        if self._interrupted or not (self.stopping or self._was_stopped):
            return False
        self._interrupted = True
        self.give_up()
        return True

    def second_signal(self) -> bool:
        """End the waits of a stopped run, for whoever receives the signals of the process.

        False means that the main thread waits for no lock, or that this was
        done before: the signal then has its ordinary effect on the process. A
        wait of another thread, such as the heartbeat's, ends too, but it says
        nothing about the work that the signal is to interrupt.
        """
        if self._interrupted or not self.stopping:
            return False
        waits = tuple(self.waiting)
        if waits:
            self.give_up()
        self._interrupted = any(wait.of_main_thread for wait in waits) or (self._server is not None and self._server.ends_a_wait())
        return self._interrupted

    def interrupting_signal(self) -> None:
        """End the waits of a stopped run for a signal that interrupts the process whatever waits."""
        self.second_signal()
        self._interrupted = True

    @property
    def ended_in_server(self) -> bool:
        """Whether waits inside a PostgreSQL server were ended because the run is stopped."""
        return self._server is not None and self._server.ended_waits

    def check_authority(self) -> None:
        if self._check_authority is not None:
            self._check_authority()


class _ServerWatch:
    """Ends the waits of a stopped run inside a PostgreSQL server, which sees no stop itself.

    One stop leaves a held lock the same time as a wait in this process does.
    A second signal ends the wait at once. What ends the run is written after
    that: each of those writes gets one look's time.
    """

    def __init__(self, run: RunLockWaits, engine: Engine, name: str, *, tells: bool) -> None:
        self._run, self._engine, self._name, self._tells = run, engine, name, tells
        self.ended_waits = False
        # The waits of a run may use up all connections of its pool.
        self._looks = create_engine(
            parse_database_url(engine.url.render_as_string(hide_password=False)),
            pool_size=1,
            max_overflow=0,
            pool_pre_ping=True,
            hide_parameters=True,
            connect_args={"connect_timeout": int(_ANSWER_SECONDS)},
        )
        keep_connections_alive(self._looks)
        self._requests: SimpleQueue[SimpleQueue[bool] | None] = SimpleQueue()
        self._thread = threading.Thread(target=self._watch, name="elspeth-server-waits", daemon=True)
        self._thread.start()

    def end(self) -> None:
        self._requests.put(None)
        self._thread.join(timeout=_ANSWER_SECONDS)
        self._looks.dispose()

    def ends_a_wait(self) -> bool:
        """End the waits of the run in the server now. False: the main thread has none there, or the server does not answer."""
        answer: SimpleQueue[bool] = SimpleQueue()
        self._requests.put(answer)
        try:
            return answer.get(timeout=_ANSWER_SECONDS)
        except Empty:
            return False

    def _watch(self) -> None:
        seen_since: float | None = None
        looked = monotonic()
        while True:
            asked: SimpleQueue[bool] | None = None
            try:
                asked = self._requests.get(timeout=_LOOKS_EVERY_SECONDS)
                if asked is None:
                    return
            except Empty:
                if self._tells and monotonic() - looked >= _TELLS_EVERY_SECONDS:
                    self._tell_of_a_wait()
                    looked = monotonic()
                if not self._run.gave_up and not self._run.stopping:
                    continue
            waits: frozenset[int] = frozenset()
            of_main_thread = False
            try:
                with self._looks.connect() as conn:
                    waits = waiting_sessions(conn, self._name)
                    # Asked before the end of the wait: the main thread then gives its session back.
                    of_main_thread = not waits.isdisjoint(sessions_of_the_main_thread(self._engine))
                    now = monotonic()
                    seen_since = None if not waits else seen_since or now
                    if waits and (asked is not None or (seen_since is not None and now - seen_since >= _AFTER_A_STOP_SECONDS)):
                        self._run.give_up()
                    if waits and self._run.gave_up:
                        self.ended_waits = True
                        end_waits(conn, self._name, at_least=0.0 if asked is not None else _LOOKS_EVERY_SECONDS)
            except SQLAlchemyError as exc:
                # The run's own statement finds a database that is away.
                logger.debug("The lock waits of a stopped run could not be read: %s", type(exc).__name__)
            if asked is not None:
                asked.put(of_main_thread)

    def _tell_of_a_wait(self) -> None:
        """Say in the log what the run's own thread cannot say while it is inside the server."""
        try:
            with self._looks.connect() as conn:
                waited = longest_wait_of_run(conn, self._run.run_id)
        except SQLAlchemyError as exc:
            logger.debug("The lock waits of the run could not be read: %s", type(exc).__name__)
            return
        if waited is not None and waited >= _TELLS_EVERY_SECONDS:
            # A step that asks in pieces has perhaps said it itself.
            told = self._run.told
            if told is None or monotonic() - told >= _REPORT_SECONDS:
                self._run.tell(_IN_THE_SERVER, waited)


def _stopped(run: RunLockWaits, message: str) -> LockWaitStopped | KeyboardInterrupt:
    """What ends a wait of a stopped run.

    A third signal interrupts whatever the run does. The clean-up writes on its
    way out ask for the same lock, and their stops do not take its place.
    """
    stopped = LockWaitStopped(message)
    in_flight = sys.exception() if run.second_signal_is_spent else None
    while in_flight is not None and not isinstance(in_flight, KeyboardInterrupt):
        in_flight = in_flight.__context__
    if in_flight is None:
        return stopped
    interrupt = KeyboardInterrupt()
    interrupt.__cause__ = stopped
    return interrupt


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


def seconds_waited_in_this_process(run_id: str) -> float | None:
    """For how long this run has been refused a lock that is not its own, or None. For SQLite, whose runs this process works."""
    with _REGISTERED_GUARD:
        runs = [run for run in _REGISTERED.values() if run.run_id == run_id]
    now = monotonic()
    waits = [now - since for run in runs if (since := run.held_since) is not None]
    return max(waits, default=None)


def wait_was_ended_in_server(engine: Engine) -> bool:
    """Whether a cancelled PostgreSQL statement of this engine is a wait for a lock that a stopped run ended."""
    with _REGISTERED_GUARD:
        run = _REGISTERED.get(engine)
    return run is not None and run.ended_in_server


def report_ended_waits_as_stops(engine: Engine) -> None:
    """A PostgreSQL statement whose wait was ended for a stop raises :class:`LockWaitStopped`, as a wait in this process does.

    Not while the end of the run is written: each of those writes fails by
    itself, as one that asked for a held lock.
    """
    if engine.dialect.name != "postgresql":
        return
    cancelled = engine.dialect.loaded_dbapi.errors.QueryCanceled

    @event.listens_for(engine, "handle_error")
    def stopped(context: ExceptionContext) -> BaseException | None:
        if not isinstance(context.original_exception, cancelled):
            return None
        with _REGISTERED_GUARD:
            run = _REGISTERED.get(engine)
        if run is None or run.limited or not run.ended_in_server:
            return None
        return _stopped(run, "Stopped while waiting for a lock of the Landscape database. The waiting transaction saved nothing.")


class HeldLockWait:
    """One transaction's wait for a lock. Create it before the lock is first asked for.

    A stop just before the wait counts as one during it.

    The wait is over when the lock is granted, when a request ends with an
    error, or at the end of a ``with`` block. A caller that calls only
    :meth:`goes_on` or :meth:`may_repeat` needs such a block.
    """

    def __init__(self, engine: Engine, lock: str) -> None:
        with _REGISTERED_GUARD:
            self._run = _REGISTERED.get(engine)
        self._stopped_since: float | None = None
        self._lock = lock
        self.since = monotonic()
        #: Whether somebody else held the lock at a request.
        self.refused = False
        self.of_main_thread = threading.current_thread() is threading.main_thread()
        self._reported: float | None = None
        self._granted = False

    def __enter__(self) -> HeldLockWait:
        return self

    def __exit__(self, _type: type[BaseException] | None, _exc: BaseException | None, _traceback: TracebackType | None) -> None:
        self.over()

    def over(self) -> None:
        """The caller no longer waits. For a signal and for a reader of the run's state the run then waits for nothing here."""
        if self._run is not None:
            self._run.waiting.discard(self)

    @contextmanager
    def asking(self) -> Iterator[None]:
        """One request for the lock. An interrupt that only ends the waits ends here, and the caller asks once more."""
        if self._run is not None:
            self._run.waiting.add(self)
        try:
            yield
        except KeyboardInterrupt:
            if self._granted or not self.interrupted():
                self.over()
                raise
        except BaseException:
            self.over()
            raise

    def granted(self) -> None:
        """The caller has the lock. An interrupt from now on is one in its work."""
        self._granted = True
        self.over()

    @contextmanager
    def writing(self) -> Iterator[None]:
        """The caller has the lock in this block, so another write of the run that waits then waits for the run itself."""
        self.granted()
        if self._run is None:
            yield
            return
        self._run.writing.add(self)
        try:
            yield
        finally:
            self._run.writing.discard(self)
            self._run.wrote_until = monotonic()

    @property
    def asks_once(self) -> bool:
        """Whether this write no longer waits, because the run was stopped and a wait before it was long enough."""
        return self._run is not None and self._run.gave_up

    def give_up(self) -> None:
        """Let the writes that follow ask once each, if the run is stopped: this one has used up its time."""
        if self._run is not None:
            self._run.give_up()

    def interrupted(self) -> bool:
        """Whether a KeyboardInterrupt in this wait is the second signal of a stop.

        That one ends the waits, and the run still ends in order, as far as the
        lock lets it. Without a stop, and from the third signal on, the answer
        is no: the interrupt then ends the process.
        """
        return self._run is not None and self._run.interrupted()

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
                    run.waiting.add(self)
                    return True
                run.give_up()
            raise self._stopped(run)
        run.waiting.add(self)
        return True

    def _stopped(self, run: RunLockWaits) -> LockWaitStopped | KeyboardInterrupt:
        waited = monotonic() - self.since
        return _stopped(run, f"Stopped after {waited:.0f} s of waiting for {self._lock}. The waiting transaction did not run.")

    def goes_on(self) -> bool:
        """Whether the lock, which is held, may be asked for again without a limit.

        The caller holds no database lock when it calls this. False leaves
        the decision to the caller's own limit.
        """
        if not self.may_repeat() or (run := self._run) is None:
            return False
        self.refused = True
        waited = monotonic() - self.since
        if self._reported is None or waited - self._reported >= _REPORT_SECONDS:
            self._reported = waited
            run.tell(self._lock, waited)
        return True
