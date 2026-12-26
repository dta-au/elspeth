"""Resource ownership for iterators returned by source plugins."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from elspeth.contracts import SourceRow
from elspeth.contracts.source_end import SourceNotReadToEndError, SourceReading, SourceStop
from elspeth.core.landscape.schema import RunSourceLifecycleState
from elspeth.engine._best_effort import best_effort


@dataclass(frozen=True, slots=True)
class SourceEnd:
    """How a source ended its iteration: at the end of its input, or at ``stop`` before it."""

    stop: SourceStop | None

    @property
    def lifecycle_state(self) -> RunSourceLifecycleState:
        return RunSourceLifecycleState.EXHAUSTED if self.stop is None else RunSourceLifecycleState.CUT_SHORT


def rows_then_end(reading: SourceReading) -> Iterator[SourceRow]:
    """Give kept rows again, and end as the source ended when they were read."""
    rows, stop = reading.rows, reading.stop
    if stop is None:
        yield from rows
        return
    last_row = rows[-1] if rows and rows[-1].validation_error_id == stop.error_id else None
    yield from rows if last_row is None else rows[:-1]
    raise SourceNotReadToEndError(stop.reason, error_id=stop.error_id, last_row=last_row)


@contextmanager
def managed_source_rows(rows: Iterator[SourceRow]) -> Iterator[Iterator[SourceRow]]:
    """Close an acquired iterator at scope exit when the plugin supplies close()."""
    close = getattr(rows, "close", None)
    if close is None:
        yield rows
        return
    if not callable(close):
        raise TypeError("source iterator close must be callable")
    try:
        yield rows
    except GeneratorExit:
        close()
        raise
    except BaseException:
        with best_effort("Close source iterator during unwinding"):
            close()
        raise
    else:
        close()
