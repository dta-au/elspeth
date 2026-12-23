"""Admission of new engine work at cooperative shutdown boundaries."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from threading import Event

from elspeth.contracts.errors import OrchestrationInvariantError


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


class WorkPrevented:
    """Run-scoped record that a cooperative stop prevented work that was in hand.

    Recorded where a unit of work exists and the stop kept it from running: a
    claim handed back undecided, claimable work a drain left behind, a
    snapshot row left uningested, an end-of-input pass cut with work
    remaining. A stop that finds nothing left to do records nothing, and the
    run then ends with the status its audit record derives. A row the stop
    failed mid-transform is already decided and records nothing here.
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
