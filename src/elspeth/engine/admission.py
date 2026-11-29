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


def admit_work(shutdown_event: Event | None, *, check_coordination_latch: Callable[[], None] | None = None) -> AdmissionPermit | None:
    """Check authority before shutdown and admit one operation if still running.

    Admission is the start boundary. An operation admitted before a concurrent
    stop finishes its audit and disposition; subsequent work needs a new permit.
    """
    if check_coordination_latch is not None:
        check_coordination_latch()
    if shutdown_event is not None and shutdown_event.is_set():
        return None
    return AdmissionPermit()


def advance_source[T](permit: AdmissionPermit, rows: Iterator[T]) -> T:
    """Advance one source emission under its own admission."""
    permit.consume()
    return next(rows)
