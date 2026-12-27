"""How a file source stops before the end of its input.

A loader returns None when it read its input to the end, and otherwise the
error that says why it stopped. A bare ``return`` is a type error, so no path
can leave the rest of a file unread without saying so. ``load()`` raises what
the loader returned.
"""

import csv
import json
from collections.abc import Generator, Mapping, Sequence
from typing import Any

from elspeth.contracts import SourceRow
from elspeth.contracts.audit import ValidationErrorSchemaMode
from elspeth.contracts.contexts import SourceContext
from elspeth.contracts.contract_builder import ContractFieldLimitExceeded, ContractRowRejected
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.plugins.infrastructure.text_decoding import code_unit_bytes, damage_hides_line_ends, hides_line_end, holds_what_is_no_text
from elspeth.plugins.sources._csv_records import CSVOpenQuoteError, CSVRecordReader
from elspeth.plugins.sources.field_normalization import ExternalHeaderError

type LoadedRows = Generator[SourceRow, None, SourceNotReadToEndError | None]
"""The rows of one input, and why reading stopped if it stopped early."""

type StopEvidence = Mapping[str, str | int]
"""What helps to find the fault: places, bytes in hex, texts of the parser."""


def end_early(
    ctx: SourceContext,
    *,
    row: Any,
    reason: str,
    destination: str,
    source_row_index: int,
    schema_mode: ValidationErrorSchemaMode = "parse",
    header_contract: SchemaContract | None = None,
) -> SourceNotReadToEndError:
    """Record why the rest cannot be read, as the last refusal of the source.

    ``reason`` is shown to the user, so it names the place and the cause and no
    value from the input. What helps to find the fault goes into ``row``.
    """
    refusal = ctx.record_validation_error(row=row, error=reason, schema_mode=schema_mode, destination=destination)
    last_row = None
    if destination != "discard":
        last_row = SourceRow.quarantined(
            row=row, error=reason, destination=destination, source_row_index=source_row_index, header_contract=header_contract
        )
    return SourceNotReadToEndError(reason, error_id=refusal.error_id, last_row=last_row)


def refuse_record(
    ctx: SourceContext,
    *,
    row: Any,
    error: str,
    destination: str,
    source_row_index: int,
    rest: str | None,
    schema_mode: ValidationErrorSchemaMode = "parse",
    header_contract: SchemaContract | None = None,
) -> LoadedRows:
    """Refuse one record, and end the source with it if it may hold the rest of the input.

    ``rest`` says why it may (see ``rest_in_last_record``); None if it does
    not. One record gives one refusal, so the reason then names both faults,
    and ``error`` must name no value from the input.
    """
    if rest is not None:
        return end_early(
            ctx,
            row=row,
            reason=f"{rest}. That record was refused: {error}",
            destination=destination,
            source_row_index=source_row_index,
            schema_mode=schema_mode,
            header_contract=header_contract,
        )
    ctx.record_validation_error(row=row, error=error, schema_mode=schema_mode, destination=destination)
    if destination != "discard":
        yield SourceRow.quarantined(
            row=row, error=error, destination=destination, source_row_index=source_row_index, header_contract=header_contract
        )
    return None


def record_fault(error: ExternalHeaderError | ContractRowRejected | ContractFieldLimitExceeded, *, rest: str | None) -> str:
    """What to say of a record whose fault names fields of the input. The names stay out of the reason of a stop."""
    if rest is None:
        return str(error)
    if isinstance(error, ExternalHeaderError):
        return "it is no object with usable field names"
    return "its fields or their types do not fit the rows before it"


def json_document_fault(error: ValueError, encoding: str) -> str:
    """Say why a JSON document cannot be read, and where; the bytes themselves stay out."""
    if isinstance(error, UnicodeDecodeError):
        return f"JSON decode error at byte {error.start}: the document is not valid {encoding} ({error.reason})"
    if isinstance(error, json.JSONDecodeError):
        return f"JSON parse error at line {error.lineno} col {error.colno}: {error.msg}"
    return f"JSON parse error: {error}"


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
    return reader.at_end and any(holds_what_is_no_text(name, besides=reader.delimiter) for name in names)


def shift_damage_reason(encoding: str, line: int) -> str | None:
    """Check an undecodable record before trying to re-encode text read in an unknown shift state."""
    if damage_hides_line_ends(encoding):
        return f"Invalid {encoding} encoding at line {line}. A damaged shift sequence can hide line ends"
    return None


def rest_in_last_record(reader: CSVRecordReader, *, codec: str, encoding: str) -> str | None:
    """Why the record just read may hold the rest of the file, to be said if it is refused; else None.

    The reader remembers decode errors even after dropping oversized records.
    In 16- and 32-bit text a line end in the wrong byte order is a
    character. An ordinary character can hold that byte as well: then a
    refused last record without a line end is reported as an unread rest. That
    alarm is false, and loud.
    """
    if reader.record_is_undecodable and not reader.raw_record and (reason := shift_damage_reason(encoding, reader.start_line)):
        return reason
    if reader.at_end and code_unit_bytes(codec) > 1 and reader.record_hides_line_end:
        return no_line_end_reason(encoding, reader.start_line)
    return None


def rest_in_last_line(raw_line: str, line_number: int, *, codec: str, encoding: str) -> str | None:
    """The same for a line of JSON Lines: only the last one of a file has no line end."""
    if not raw_line.endswith(("\n", "\r")) and code_unit_bytes(codec) > 1 and hides_line_end(raw_line):
        return no_line_end_reason(encoding, line_number)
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
