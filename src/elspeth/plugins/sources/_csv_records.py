"""Bounded records for the strict CSV dialect used by tabular sources.

The stdlib parser has one interpreter-wide field limit. A source must neither
change that limit for other consumers nor guess the next record boundary
after a parser error. Scan the configured delimiter, double quotes and line
endings in bounded pieces, carrying quote state across pieces and lines.
"""

import csv
import io
import re
from collections.abc import Iterable, Iterator

MAX_FIELD_CHARS = 1_000_000
MAX_RECORD_CHARS = 10_000_000


class CSVSizeError(csv.Error):
    """The entire record was drained to a known boundary and may be skipped."""


class CSVRecordReader(Iterator[list[str]]):
    """Read strict CSV without escape characters or initial-space stripping.

    Azure historically reads StringIO with LF framing and keeps the exact raw
    record for undecodable-byte evidence. Local and S3 streams use universal
    line boundaries with untranslated terminators. S3 also enforces its own
    smaller hard record limit in the upstream bounded line iterator.
    """

    def __init__(self, pieces: Iterable[str], *, delimiter: str, lf_only: bool = False) -> None:
        self._delimiter = delimiter
        self._lf_only = lf_only
        self._skip_lf = False
        self.line_num = 0
        self.start_line = 1
        self.raw_record = ""
        # The suspended iterator owns only its input and the pattern. Keeping
        # a bound generator here would retain an unread blob until cyclic GC.
        pattern = re.compile(rf'[^"\r\n{re.escape(delimiter)}]+|[\s\S]')
        self._tokens = (match.group() for piece in pieces for match in pattern.finditer(piece))

    def _scan(self) -> Iterator[str]:
        # Ordinary text is consumed a run at a time. A split CRLF is still
        # one physical newline, but contributes both characters inside quotes.
        new_line = True
        previous_cr = False
        try:
            for token in self._tokens:
                if self._skip_lf:
                    self._skip_lf = False
                    if token == "\n":
                        continue
                if new_line and not (previous_cr and token == "\n"):
                    self.line_num += 1
                previous_cr = token == "\r" and not self._lf_only
                new_line = previous_cr or token == "\n"
                yield token
        except UnicodeDecodeError:
            # The caller attributes this failure to the next incomplete line.
            if not new_line:
                self.line_num -= 1
            raise

    def __next__(self) -> list[str]:
        record = self._read_record(skip=False)
        if record is None:
            raise StopIteration
        return record

    def skip_record(self) -> bool:
        """Consume one excluded preamble record, still checking CSV structure."""
        return self._read_record(skip=True) is not None

    def _read_record(self, *, skip: bool) -> list[str] | None:
        self.start_line = self.line_num + 1
        self.raw_record = ""
        raw = io.StringIO() if self._lf_only and not skip else None
        fields: list[str] = []
        field = io.StringIO()
        size = 0
        collecting = not skip
        state = "start"
        for token in self._scan():
            if state == "after_cr":
                if token == "\r":
                    continue
                if token != "\n":
                    raise csv.Error("new-line character seen in unquoted field - do you need to open the file with newline=''?")
                break
            if state != "quoted" and token in ("\r", "\n"):
                if token == "\r" and self._lf_only:
                    state = "after_cr"
                    continue
                if token == "\r":
                    self._skip_lf = True
                break
            size += len(token)
            if collecting and size > MAX_RECORD_CHARS:
                collecting = False
                raw = None
                fields.clear()
                field = io.StringIO()
            if raw is not None:
                raw.write(token)
            if state == "quoted":
                if token == '"':
                    state = "closing"
                    continue
            elif token == '"' and state in ("start", "closing"):
                escaped = state == "closing"
                state = "quoted"
                if not escaped:
                    continue
            elif token == self._delimiter:
                if collecting:
                    fields.append(field.getvalue())
                    field = io.StringIO()
                state = "start"
                continue
            elif state == "closing":
                raise csv.Error(f"'{self._delimiter}' expected after '\"'")
            else:
                state = "plain"

            if collecting:
                if field.tell() + len(token) > MAX_FIELD_CHARS:
                    collecting = False
                    raw = None
                    fields.clear()
                    field = io.StringIO()
                else:
                    field.write(token)
        else:
            if state == "quoted":
                raise csv.Error("unexpected end of data")
            if not size and state != "after_cr":
                return None

        if skip:
            return []
        if size > MAX_RECORD_CHARS:
            raise CSVSizeError(f"CSV record exceeds {MAX_RECORD_CHARS} characters")
        if not collecting:
            raise CSVSizeError(f"CSV field exceeds {MAX_FIELD_CHARS} characters")
        if raw is not None:
            self.raw_record = raw.getvalue()
        if size:
            fields.append(field.getvalue())
        return fields
