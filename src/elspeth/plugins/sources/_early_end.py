"""How a file source stops before the end of its input.

A loader returns None when it read its input to the end, and otherwise the
error that says why it stopped. A bare ``return`` is a type error, so no path
can leave the rest of a file unread without saying so. ``load()`` raises what
the loader returned.
"""

import csv
from collections.abc import Generator, Mapping

from elspeth.contracts import SourceRow
from elspeth.contracts.contexts import SourceContext
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.plugins.sources._csv_records import CSVOpenQuoteError, CSVRecordReader

type LoadedRows = Generator[SourceRow, None, SourceNotReadToEndError | None]
"""The rows of one input, and why reading stopped if it stopped early."""

type StopEvidence = Mapping[str, str | int]
"""What helps to find the fault: places, bytes in hex, texts of the parser."""


def end_early(
    ctx: SourceContext, *, row: StopEvidence, reason: str, destination: str, source_row_index: int
) -> Generator[SourceRow, None, SourceNotReadToEndError]:
    """Record why the rest cannot be read, as the last refusal of the source.

    ``reason`` is shown to the user, so it names the place and the cause and no
    value from the input. What helps to find the fault goes into ``row``.
    """
    ctx.record_validation_error(row=dict(row), error=reason, schema_mode="parse", destination=destination)
    if destination != "discard":
        yield SourceRow.quarantined(row=dict(row), error=reason, destination=destination, source_row_index=source_row_index)
    return SourceNotReadToEndError(reason)


def csv_stop_reason(reader: CSVRecordReader, error: csv.Error) -> str:
    """Name the place where the CSV structure broke, so that no later record can be told from it."""
    if isinstance(error, CSVOpenQuoteError):
        return f"CSV parse error: {error}"
    return f"CSV parse error at {reader.record_lines}: {error}"


def csv_header_names_reason(reader: CSVRecordReader) -> str:
    """The reason for a header whose names cannot be used; the names themselves are evidence, not text."""
    return f"the CSV header at {reader.record_lines} gives two columns the same name, or a column no usable name"


def misread_reason(encoding: str, line: int) -> str:
    """The reason for text that is misread from ``line`` on (see ``is_misread_to_the_end``)."""
    return f"the text from line {line} on cannot be read as {encoding}: the file ends in half a character, so a byte is missing or one too many"
