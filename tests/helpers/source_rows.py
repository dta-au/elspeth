"""Read a source that stops before the end of its input."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from elspeth.contracts import SourceRow
from elspeth.contracts.source_end import SourceNotReadToEndError


def rows_until_cut_short(rows: Iterator[SourceRow]) -> list[SourceRow]:
    """Give the rows of a source that stops early, its last refused one included. One that reads to its end fails the test."""
    return rows_and_reason(rows)[0]


def rows_and_reason(rows: Iterator[SourceRow]) -> tuple[list[SourceRow], str]:
    """Give the rows of a source that stops early, its last refused one included, and the reason it gave."""
    read: list[SourceRow] = []
    with pytest.raises(SourceNotReadToEndError) as stopped:
        for row in rows:
            read.append(row)
    if stopped.value.last_row is not None:
        read.append(stopped.value.last_row)
    return read, stopped.value.stop.reason
