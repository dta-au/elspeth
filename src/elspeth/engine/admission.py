"""Admission of new engine work at cooperative shutdown boundaries."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, Lock

from elspeth.contracts.coordination import StopCause
from elspeth.contracts.errors import GracefulShutdownError, LimiterWaitInterrupted, OrchestrationInvariantError
from elspeth.contracts.limiter_wait import uncapped_run_calls
from elspeth.contracts.source_cancellation import SourceShutdownRequested
from elspeth.engine._tier_1_chain import raise_keeping_own_links


class WorkAdmissionRefused(InterruptedError):
    """No operation was admitted because cooperative shutdown was requested."""


@dataclass(slots=True)
class AdmissionPermit:
    """One admitted operation; only admit_work constructs these permits."""

    _consumed: bool = False

    def consume(self) -> None:
        """Enter the operation exactly once after admission."""
        if self._consumed:
            raise OrchestrationInvariantError("An admission permit cannot start a second operation")
        self._consumed = True


class StartedWorkHandedBack(Exception):
    """A claim that had begun its work goes back undecided, because the run's host is stopping.

    Raised in place of a decision for the row. The run ends in order, and
    whoever continues it takes the claim up again from the first node of its
    stretch.
    """


class WorkPrevented:
    """Run-scoped record that a cooperative stop prevented work that was in hand.

    Recorded where a unit of work exists and the stop kept it from running: a
    claim handed back undecided, claimable work a drain left behind, a
    snapshot row left uningested, an end-of-input pass cut with work
    remaining. A stop that finds nothing left to do records nothing, and the
    run then ends with the status its audit record derives. A row that a
    user's stop failed mid-transform is already decided and records nothing
    here.
    """

    __slots__ = ("_recorded",)

    def __init__(self) -> None:
        self._recorded = False

    def record(self) -> None:
        self._recorded = True

    @property
    def recorded(self) -> bool:
        return self._recorded


@dataclass(frozen=True, slots=True)
class OwedWork:
    """Everything a run still owes at one instant, counted from durable state and barrier memory.

    One stock with seven kinds. A row-less kind (a group loss no closer has
    answered, a group with no members awaiting its verdict, a parked group
    failure whose enclosing member has no loss yet) is owed work just as a
    waiting row is, so every stop-time decision reads all seven together.
    """

    unquiesced_rows: int
    blocked_holds: int
    buffered_aggregation_rows: int
    unsettled_group_losses: int
    pending_empty_groups: int
    parked_group_failures: int
    # Other workers that failed a row without an outcome. The leader takes the
    # row back at the end of its input; a stop before that leaves it to a resume.
    workers_that_left_failed_rows: int

    @property
    def any(self) -> bool:
        return (
            self.unquiesced_rows > 0
            or self.blocked_holds > 0
            or self.buffered_aggregation_rows > 0
            or self.unsettled_group_losses > 0
            or self.pending_empty_groups > 0
            or self.parked_group_failures > 0
            or self.workers_that_left_failed_rows > 0
        )


def work_was_prevented(record: object) -> bool:
    """Read the run's work-prevented record for an end-of-run decision.

    Only the engine's own record type is accepted, so a stand-in object
    cannot read as an interruption.
    """
    if not isinstance(record, WorkPrevented):
        raise OrchestrationInvariantError(f"work-prevented record is {type(record).__name__}, not WorkPrevented")
    return record.recorded


def record_work_prevented(prevented: WorkPrevented) -> None:
    """Record prevented work for a caller that reaches the run's record through another object."""
    prevented.record()


def shutdown_requested(shutdown_event: Event | None) -> bool:
    """Read the cooperative shutdown signal for an admission or stop decision.

    The answer must be a real boolean. A stand-in whose ``is_set`` returns
    some other truthy object would otherwise read as a stop request and skip
    work silently, so it is refused instead.
    """
    if shutdown_event is None:
        return False
    requested: object = shutdown_event.is_set()
    if requested is True:
        return True
    if requested is False:
        return False
    raise OrchestrationInvariantError(
        f"shutdown signal answered {type(requested).__name__}, not bool; it must be a threading.Event or None"
    )


class CallerLatch:
    """The caller's authority check, which knows its own refusal again.

    The engine also asks the caller inside an attempt of an operation, where
    a refusal looks like an outcome of the operation. What the caller raises
    can be of any class, a timeout included, so the class cannot tell the two
    apart. Only identity can.

    A refusal is final: it is raised again and the caller is not asked again.
    The check raises only when the caller's authority is gone or cannot be
    shown, so every ``Exception`` it raises is one. An interrupt that arrives
    while the check runs is not the caller's answer and is not kept.

    Several threads may ask. The first refusal is the one that all of them
    raise, so each can recognise it.
    """

    __slots__ = ("_check", "_lock", "_refusal")

    def __init__(self, check: Callable[[], None]) -> None:
        self._check = check
        self._lock = Lock()
        self._refusal: Exception | None = None

    def __call__(self) -> None:
        if self._refusal is None:
            try:
                self._check()
                return
            except Exception as exc:
                with self._lock:
                    if self._refusal is None:
                        self._refusal = exc
        # Asked while a row's own interruption is handled, the refusal would
        # otherwise leave with that interruption in place of its own context.
        raise_keeping_own_links(self._refusal)

    def raised(self, error: BaseException) -> bool:
        """Whether ``error`` is the caller's refusal itself."""
        return self._refusal is not None and error is self._refusal


def caller_latch(check: Callable[[], None] | None) -> CallerLatch | None:
    """The caller's check as a ``CallerLatch``; ``None`` for a run that no caller holds."""
    return None if check is None else CallerLatch(check)


def confirm_user_stop(check_coordination_latch: Callable[[], None] | None) -> None:
    """With a stop in hand, ask the caller's latch before the stop is acted on.

    A caller that has lost its authority over the run raises the same signal
    as a user's stop, to make this worker stop. That is not a user's stop,
    and nothing may be decided for a row or for the run in its name. The
    latch raises when the caller's authority is gone, and that error leaves
    the run RUNNING for whoever holds it now. A stop that the latch lets
    through is a user's stop.
    """
    if check_coordination_latch is not None:
        check_coordination_latch()


@contextmanager
def uncapped_calls(run_id: str | None = None, latch: Callable[[], None] | None = None) -> Iterator[None]:
    """Hand an interrupted read back to the source loop, or stop startup before the first row."""
    with uncapped_run_calls.set(True):
        try:
            yield
        except LimiterWaitInterrupted as exc:
            if run_id is None and latch is not None:
                latch()
                raise
            if run_id is None:
                raise SourceShutdownRequested from exc
            confirm_user_stop(latch)
            raise GracefulShutdownError(rows_processed=0, run_id=run_id) from exc


def user_stop_requested(shutdown_event: Event | None, *, check_coordination_latch: Callable[[], None] | None) -> bool:
    """Read the stop signal, and count it as a user's stop only after the caller's latch.

    The latch is asked only when the signal is set (``confirm_user_stop``).
    With no stop in hand there is nothing to tell apart, and a latch can cost
    a write to the caller's own store.
    """
    if not shutdown_requested(shutdown_event):
        return False
    confirm_user_stop(check_coordination_latch)
    return True


def hand_back_on_host_stop(shutdown_event: Event | None, *, stop_cause: Callable[[], StopCause] | None) -> None:
    """With a stop in hand that the caller's latch let through, leave a row in work undecided if the host is stopping.

    A user's stop decides the row it finds in work. A host's stop does not:
    the run is meant to go on afterwards, so nothing of the row is recorded,
    neither the stop nor an error of its own that arrived with the stop. The
    cause is asked only once the signal is set, and after the latch: a caller
    without authority is refused before its cause counts.

    The answer must be a ``StopCause`` itself, so a stand-in cannot read as a
    host's stop.
    """
    if stop_cause is None or not shutdown_requested(shutdown_event):
        return
    cause: object = stop_cause()
    if cause is StopCause.HOST:
        raise StartedWorkHandedBack("the host of this run is stopping; the row goes back undecided")
    if cause is not StopCause.USER:
        raise OrchestrationInvariantError(f"stop cause answered {type(cause).__name__}, not StopCause")


def admit_work(shutdown_event: Event | None, *, check_coordination_latch: Callable[[], None] | None = None) -> AdmissionPermit | None:
    """Check authority before shutdown and admit one operation if still running.

    Admission is the start boundary. An operation admitted before a concurrent
    stop finishes its audit and disposition; subsequent work needs a new permit.
    """
    if check_coordination_latch is not None:
        check_coordination_latch()
    if shutdown_requested(shutdown_event):
        return None
    return AdmissionPermit()


def advance_source[T](permit: AdmissionPermit, rows: Iterator[T]) -> T:
    """Advance one source emission under its own admission."""
    permit.consume()
    return next(rows)
