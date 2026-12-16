"""Resource ownership for iterators returned by source plugins."""

from collections.abc import Iterator
from contextlib import contextmanager

from elspeth.contracts import SourceRow
from elspeth.engine._best_effort import best_effort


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
