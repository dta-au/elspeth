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

from elspeth.plugins.infrastructure.text_decoding import contains_escaped_bytes, hides_line_end, holds_what_is_no_text

MAX_FIELD_CHARS = 1_000_000
MAX_RECORD_CHARS = 10_000_000


class CSVSizeError(csv.Error):
    """The entire record was drained to a known boundary and may be skipped."""


class CSVOpenQuoteError(csv.Error):
    """A quoted field runs to the end of the input, so no later record can be told from it."""


class _InputWatch:
    """Whether the input has held an undecodable byte so far."""

    def __init__(self) -> None:
        self.undecodable_seen = False

    def over(self, pieces: Iterable[str]) -> Iterator[str]:
        for piece in pieces:
            if contains_escaped_bytes(piece):
                self.undecodable_seen = True
            yield piece


class CSVRecordReader(Iterator[list[str]]):
    """Read strict CSV without escape characters or initial-space stripping.

    Azure historically reads StringIO with LF framing. Local and S3 streams use
    universal line boundaries with untranslated terminators. S3 sets its own
    smaller ``max_record_chars``. ``raw_record`` is the exact text of the
    record just read, the evidence for its undecodable bytes.
    """

    def __init__(
        self,
        pieces: Iterable[str],
        *,
        delimiter: str,
        lf_only: bool = False,
        max_record_chars: int = MAX_RECORD_CHARS,
    ) -> None:
        self.delimiter = delimiter
        self._lf_only = lf_only
        self._max_record_chars = max_record_chars
        self._skip_lf = False
        self.line_num = 0
        self.start_line = 1
        # Whether the record just read ended with the input, not with a line end.
        self.at_end = False
        # Whether the text that was dropped from a record over the limit hides a line end.
        self._dropped_line_end = False
        # Whether the skipped record holds what is no text.
        self._skipped_no_text = False
        # The tokens of the record just read. They are joined only on demand:
        # writing them to a second buffer cost a fifth of a wide file's load.
        self._raw: list[str] = []
        # The suspended iterator owns only its input, the watch and the pattern.
        # Keeping a bound generator here would retain an unread blob until cyclic GC.
        self._watch = _InputWatch()
        self._undecodable = False
        pattern = re.compile(rf'[^"\r\n{re.escape(delimiter)}]+|[\s\S]')
        self._tokens = (match.group() for piece in self._watch.over(pieces) for match in pattern.finditer(piece))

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

    @property
    def raw_record(self) -> str:
        """The exact text of the record just read, without its final line end; empty if it was skipped or too large."""
        return "".join(self._raw)

    @property
    def record_is_undecodable(self) -> bool:
        """Whether the record just read holds an undecodable byte, escaped by ``BYTE_ESCAPE_ERRORS``."""
        return self._undecodable

    @property
    def skipped_the_whole_file(self) -> bool:
        """Whether the skipped record ran to the end of the input because no line end was recognised."""
        return self.at_end and self._skipped_no_text

    @property
    def record_hides_line_end(self) -> bool:
        """Whether the record just read holds the byte of a line end that was not read as one."""
        return self._dropped_line_end or hides_line_end(self.raw_record)

    @property
    def record_lines(self) -> str:
        """The physical lines of the record just read: ``line 3`` or ``lines 3-5``."""
        if self.line_num == self.start_line:
            return f"line {self.line_num}"
        return f"lines {self.start_line}-{self.line_num}"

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
        self._undecodable = False
        self.at_end = False
        self._dropped_line_end = False
        self._skipped_no_text = False
        raw = self._raw = []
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
            # Keep this fact even when the record is skipped or exceeds the size limit.
            if self._watch.undecodable_seen and contains_escaped_bytes(token):
                self._undecodable = True
            if collecting and size > self._max_record_chars:
                collecting = False
                self._dropped_line_end = hides_line_end("".join(raw))
                raw.clear()
                fields.clear()
                field = io.StringIO()
            if collecting:
                raw.append(token)
            elif skip:
                self._skipped_no_text = self._skipped_no_text or holds_what_is_no_text(token, besides=self.delimiter)
            elif not self._dropped_line_end:
                self._dropped_line_end = hides_line_end(token)
            if state == "quoted":
                if token == '"':
                    state = "closing"
                    continue
            elif token == '"' and state in ("start", "closing"):
                escaped = state == "closing"
                state = "quoted"
                if not escaped:
                    continue
            elif token == self.delimiter:
                if collecting:
                    fields.append(field.getvalue())
                    field = io.StringIO()
                state = "start"
                continue
            elif state == "closing":
                raise csv.Error(f"'{self.delimiter}' expected after '\"'")
            else:
                state = "plain"

            if collecting:
                if field.tell() + len(token) > MAX_FIELD_CHARS:
                    collecting = False
                    self._dropped_line_end = hides_line_end("".join(raw))
                    raw.clear()
                    fields.clear()
                    field = io.StringIO()
                else:
                    field.write(token)
        else:
            self.at_end = True
            if state == "quoted":
                raise CSVOpenQuoteError(f"the quoted field in the record that starts at line {self.start_line} is never closed")
            if not size and state != "after_cr":
                return None

        if skip:
            return []
        if size > self._max_record_chars:
            raise CSVSizeError(f"CSV record exceeds {self._max_record_chars} characters")
        if not collecting:
            raise CSVSizeError(f"CSV field exceeds {MAX_FIELD_CHARS} characters")
        if size:
            fields.append(field.getvalue())
        return fields
