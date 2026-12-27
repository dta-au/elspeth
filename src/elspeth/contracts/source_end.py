"""How a source says that it stopped before the end of its input."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from elspeth.contracts.results import SourceRow


@dataclass(frozen=True, slots=True)
class SourceStop:
    """Why a source stopped before the end of its input, and the validation error that records it."""

    reason: str
    error_id: str

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("SourceStop requires a reason")
        if not self.error_id.strip():
            raise ValueError("SourceStop requires the ID of the validation error that records it")


@dataclass(frozen=True, slots=True)
class SourceReading:
    """Every row that one source gave, and the stop if it did not reach the end of its input.

    The row of the stop, if there is one, is the last row and names the same
    validation error.
    """

    rows: tuple[SourceRow, ...]
    stop: SourceStop | None


class SourceNotReadToEndError(Exception):
    """A source gave up before the end of its input; the rows it gave are good.

    A source raises this after its last row, in place of ending its iteration.
    First it records the refusal with ``ctx.record_validation_error`` and passes
    the ``error_id`` of the returned token: that record is where the reason is
    stored. The engine ends the source there, writes the rows it has, and does
    not call the run completed.

    ``reason`` names the place and the cause, and no value from the input.

    ``last_row`` is the quarantined row of that refusal, unless it is
    discarded. It is not yielded before: a stop of the run between the row and
    the end would lose the end, and a source without an end cannot be resumed.
    """

    def __init__(self, reason: str, *, error_id: str | None, last_row: SourceRow | None = None) -> None:
        if error_id is None:
            raise ValueError("SourceNotReadToEndError requires a refusal that was recorded in the audit trail")
        if last_row is not None and not last_row.is_quarantined:
            raise ValueError("SourceNotReadToEndError carries only the quarantined row of its refusal")
        self.stop = SourceStop(reason=reason, error_id=error_id)
        self.last_row = last_row
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class SourceCutShort:
    """One source of a run that was not read to its end, and why."""

    source_name: str
    reason: str

    def __post_init__(self) -> None:
        if not self.source_name or not self.reason:
            raise ValueError("SourceCutShort requires a source name and a reason")

    @property
    def sentence(self) -> str:
        """The one sentence for the closing line, the run page and the stored error."""
        return (
            f"source '{self.source_name}' was not read to its end: {self.reason.rstrip('.')}. Reading stopped there; the rest was not read."
        )
