"""How a file source stops before the end of its input.

A loader returns None when it read its input to the end, and otherwise the
error that says why it stopped. A bare ``return`` is a type error, so no path
can leave the rest of a file unread without saying so. ``load()`` raises what
the loader returned.
"""

import csv
from collections.abc import Generator, Mapping, Sequence

from elspeth.contracts import SourceRow
from elspeth.contracts.contexts import SourceContext
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.plugins.infrastructure.text_decoding import code_unit_bytes, holds_what_is_no_text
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
    refusal = ctx.record_validation_error(row=dict(row), error=reason, schema_mode="parse", destination=destination)
    if destination != "discard":
        yield SourceRow.quarantined(row=dict(row), error=reason, destination=destination, source_row_index=source_row_index)
    return SourceNotReadToEndError(reason, error_id=refusal.error_id)


def csv_stop_reason(reader: CSVRecordReader, error: csv.Error) -> str:
    """Name the place where the CSV structure broke, so that no later record can be told from it."""
    if isinstance(error, CSVOpenQuoteError):
        return f"CSV parse error: {error}"
    return f"CSV parse error at {reader.record_lines}: {error}"


def csv_header_names_reason(reader: CSVRecordReader) -> str:
    """The reason for a header whose names cannot be used; the names themselves are evidence, not text."""
    return f"the CSV header at {reader.record_lines} gives two columns the same name, or a column no usable name"


def header_is_the_whole_file(reader: CSVRecordReader, names: Sequence[str]) -> bool:
    """Whether the header ran to the end of the input because no line end was recognised.

    A file that holds only a header, without a final line end, is a good file.
    It is told apart by its names as they were read. Not seen: a misread header
    of ordinary characters only, and one that ends with a real line end.
    """
    return reader.at_end and any(map(holds_what_is_no_text, names))


def rest_in_last_record(reader: CSVRecordReader, *, codec: str, encoding: str) -> str | None:
    """The reason to give if the record just read is refused and holds the rest of the file; else None.

    Asked of 16- and 32-bit text only, where a line end in the wrong byte order
    is a character. An ordinary character can hold that byte as well: then a
    refused last record without a line end is reported as an unread rest. That
    alarm is false, and loud.
    """
    if reader.at_end and code_unit_bytes(codec) > 1 and reader.last_record_hides_line_end:
        return no_line_end_reason(encoding, reader.start_line)
    return None


def no_line_end_reason(encoding: str, line: int) -> str:
    """The reason for a record that ran to the end of the file because no line end was recognised."""
    return (
        f"no line end was found from line {line} to the end of the file, so all of it was read as one record; "
        f"the encoding setting ({encoding}) may not fit the file"
    )


def misread_reason(encoding: str, line: int) -> str:
    """The reason for text that is misread from ``line`` on (see ``is_misread_to_the_end``)."""
    return f"the text from line {line} on cannot be read as {encoding}: the file ends in half a character, so a byte is missing or one too many"
