"""Resource ownership for iterators returned by source plugins."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from elspeth.contracts import SourceRow
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.engine._best_effort import best_effort


def rows_then_end(rows: Iterable[SourceRow], cut_short: str | None) -> Iterator[SourceRow]:
    """Give kept rows again, and end as the source ended when they were read."""
    yield from rows
    if cut_short is not None:
        raise SourceNotReadToEndError(cut_short)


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
