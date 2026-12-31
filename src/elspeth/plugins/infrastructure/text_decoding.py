"""One authority for how plugins decode external bytes with a configured codec.

Sources and blob transforms read text whose bytes they do not own (Tier 3).
Two rules must hold identically in every reader, so they live here:

* ``decoding_codec`` -- a configured UTF-8 codec decodes as ``utf-8-sig``, so a
  leading byte-order mark is consumed instead of entering row data (or making
  ``json.loads`` refuse the document). Only a BOM at the very start is
  stripped; a U+FEFF anywhere else is data and is kept.
* ``BYTE_ESCAPE_ERRORS`` -- an error handler that escapes every undecodable
  byte, so a bad code unit stays on the line that carried it for every codec,
  UTF-16/UTF-32 included (``surrogateescape`` cannot carry those and aborts the
  whole read-ahead chunk).
"""

from __future__ import annotations

import codecs
import io
import re
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from itertools import chain, groupby
from typing import BinaryIO
from unicodedata import category


def decoding_codec(encoding: str, head: bytes = b"") -> str:
    """Return the codec to decode external bytes configured as ``encoding``.

    UTF-8 decodes as ``utf-8-sig``. For an explicit byte order, let the
    generic decoder consume a mark only when it agrees with that order.
    """
    name = codecs.lookup(encoding).name
    if name == "utf-8":
        return "utf-8-sig"
    if name in _FIXED_ORDERS:
        mark, family = _FIXED_ORDERS[name]
        if head.startswith(mark):
            return family
    return encoding


BYTE_ESCAPE_ERRORS = "elspeth.source_byte_escape"
"""Codec error-handler name that escapes every undecodable byte (see below)."""


def _escape_undecodable_bytes(exc: UnicodeError) -> tuple[str, int]:
    """Decode error handler: replace each undecodable byte ``b`` with U+DC00+b.

    ``surrogateescape`` only escapes bytes >= 0x80 and re-raises otherwise, so
    for UTF-16/UTF-32 an illegal code unit such as a lone surrogate
    (``b"\\x00\\xd8"``) escapes nothing and TextIOWrapper raises for its whole
    read-ahead chunk, dropping valid lines on both sides of the bad bytes.
    Escaping every byte keeps the decode going, so the bad bytes stay on the
    line that carried them. A strict decode never yields U+DC00..U+DCFF
    (lone surrogates are invalid in every Unicode encoding), so these code
    points mark the escaped bytes unambiguously.
    """
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    undecodable = exc.object[exc.start : exc.end]
    return "".join(chr(0xDC00 + byte) for byte in undecodable), exc.end


codecs.register_error(BYTE_ESCAPE_ERRORS, _escape_undecodable_bytes)


_ESCAPED_BYTE = re.compile("[\udc00-\udcff]")


def contains_escaped_bytes(value: str) -> bool:
    """Return True when value carries bytes escaped by ``BYTE_ESCAPE_ERRORS``."""
    # Asked once per record. An ASCII text knows that it is one without a scan.
    return not value.isascii() and _ESCAPED_BYTE.search(value) is not None


@dataclass(frozen=True, slots=True)
class LineByteCodec:
    """Fixed byte order and the BOM consumed from a stream's first line."""

    codec: str
    first_line_prefix: bytes


_BOM_ORDERS: dict[str, tuple[tuple[bytes, str], ...]] = {
    "utf-16": ((codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")),
    "utf-32": ((codecs.BOM_UTF32_LE, "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32-be")),
    "utf-8-sig": ((codecs.BOM_UTF8, "utf-8"),),
}
_NO_BOM_FALLBACK = {"utf-16": "utf-16-le", "utf-32": "utf-32-le", "utf-8-sig": "utf-8"}
_FIXED_ORDERS = {fixed: (mark, family) for family, orders in _BOM_ORDERS.items() for mark, fixed in orders}


def line_byte_codec_from_head(head: bytes, read_encoding: str) -> LineByteCodec:
    """Derive a stream's reconstruction codec from only its leading bytes."""
    name = codecs.lookup(read_encoding).name
    if name not in _BOM_ORDERS:
        return LineByteCodec(codec=read_encoding, first_line_prefix=b"")
    for bom, fixed_codec in _BOM_ORDERS[name]:
        if head.startswith(bom):
            return LineByteCodec(codec=fixed_codec, first_line_prefix=bom)
    return LineByteCodec(codec=_NO_BOM_FALLBACK[name], first_line_prefix=b"")


def copy_for_append(baseline: Iterator[bytes], encoding: str) -> Generator[bytes, None, codecs.IncrementalEncoder]:
    """Copy the existing bytes and return an encoder in their byte order."""
    first = next(baseline, b"")
    if not first:
        return codecs.getincrementalencoder(encoding)()
    _, encoder = _append_codec(first, encoding)
    yield first
    yield from baseline
    return encoder


def _append_codec(first: bytes, encoding: str) -> tuple[LineByteCodec, codecs.IncrementalEncoder]:
    line_codec = line_byte_codec_from_head(first[:4], decoding_codec(encoding, first))
    encoder = codecs.getincrementalencoder(line_codec.codec)()
    # ISO-2022 may need to switch back to ASCII after the last cell.
    encoder.setstate(0)
    return line_codec, encoder


class AppendBoundaryError(ValueError):
    def __init__(self, reason: str, remedy: str, *, prefix: str = "") -> None:
        self.reason = reason
        super().__init__(f"{prefix}{reason}. {remedy}")


def checked_append_text(baseline: Iterator[bytes], encoding: str, output: str, *, start: str = "ab", ending: str = "") -> Iterator[str]:
    """Scan existing text without finalising the decoder until it sees the next record."""
    first = next(baseline, b"")
    line, encoder = _append_codec(first, encoding)
    decoder = codecs.getincrementaldecoder(line.codec)(errors="replace")
    last = ""
    for chunk in chain((first.removeprefix(line.first_line_prefix),), baseline):
        if text := decoder.decode(chunk):
            last = text[-1]
            yield text
    probe = start if last in ("\r", "\n") else ending + start
    if decoder.decode(encoder.encode(probe), final=True) != probe:
        message = f"Existing {output} is incompatible: the file ends in the middle of a character"
        raise AppendBoundaryError(message, "Restore the complete file and resume the same run with unchanged settings.")


def line_byte_codec(stream: io.TextIOWrapper, read_encoding: str) -> LineByteCodec:
    """Derive a reconstruction codec from the first bytes of a stream from which nothing was read yet.

    When a matching mark is present, switch the stream's decoder as needed to consume it.
    The bytes stay in the stream's own buffer. A second opening would take them
    away from a pipe, which gives its bytes only once.
    """
    buffer = stream.buffer
    assert isinstance(buffer, io.BufferedReader)
    head = buffer.peek(4)[:4]
    codec = decoding_codec(read_encoding, head)
    if codec != read_encoding:
        stream.reconfigure(encoding=codec, errors=stream.errors)
    return line_byte_codec_from_head(head, codec)


def escaped_line_to_bytes(value: str, line_codec: LineByteCodec, *, line_number: int) -> bytes:
    """Rebuild the raw bytes of a line decoded with ``BYTE_ESCAPE_ERRORS``.

    Escaped code points become their original byte; every other run is
    re-encoded with the stream's fixed byte order. Only line 1 regains the
    BOM consumed by the decoder.
    """
    encoder = codecs.getincrementalencoder(line_codec.codec)()
    raw = bytearray(line_codec.first_line_prefix if line_number == 1 else b"")
    for escaped, run in groupby(value, key=lambda char: 0xDC00 <= ord(char) <= 0xDCFF):
        if escaped:
            raw.extend(ord(char) - 0xDC00 for char in run)
        else:
            raw.extend(encoder.encode("".join(run)))
    raw.extend(encoder.encode("", final=True))
    return bytes(raw)


_CODE_UNIT_BYTES = {"utf-16": 2, "utf-16-le": 2, "utf-16-be": 2, "utf-32": 4, "utf-32-le": 4, "utf-32-be": 4}


def code_unit_bytes(codec: str) -> int:
    """How many bytes one code unit of ``codec`` has."""
    return _CODE_UNIT_BYTES.get(codecs.lookup(codec).name, 1)


def damage_hides_line_ends(codec: str) -> bool:
    """Whether a damaged shift sequence can change how later line ends are decoded."""
    name = codecs.lookup(codec).name
    return name in ("hz", "utf-7") or name.startswith("iso2022_")


def is_misread_to_the_end(last_record: bytes, codec: str) -> bool:
    """Whether text before the half character at the end of a file is misread as well.

    A UTF-16 or UTF-32 decoder reads whole code units, so only the last record
    of a file can hold half a one. If that record holds more than the half, a
    byte is missing or one too many somewhere in it: every character after that
    place is misread, line ends included, and the record has swallowed the rest
    of the file. The half alone is one bad character after the last line.
    """
    unit = code_unit_bytes(codec)
    return len(last_record) > unit and len(last_record) % unit != 0


# A 16-bit unit that holds the byte of a line feed or carriage return, except the
# two characters themselves. U+4E0A is one: an ordinary character that a misread
# line feed also gives. Escaped bytes (U+DC0A, U+DC0D) are in it, which covers
# 32-bit text: a misread line end there is no character at all.
_HIDDEN_LINE_END = re.compile(
    "[" + "".join(chr(high << 8 | low) for high in range(1, 256) for low in b"\n\r") + "\u0a00-\u0aff\u0d00-\u0dff]"
)


def hides_line_end(text: str) -> bool:
    """Whether 16- or 32-bit ``text`` holds the byte of a line end that was not read as one.

    In the last record of a file this means: the encoding does not fit, no line
    end was found, and the record is the rest of the file. An ordinary character
    can hold such a byte too, so ask only about a record that was refused.
    """
    return not text.isascii() and _HIDDEN_LINE_END.search(text) is not None


# Unicode categories of characters that no column name holds, but that misread
# text and foreign line ends give: controls, line separators and what is no
# character. Spaces of any kind and joiners belong to other categories, and a
# private-use character is one that somebody chose.
_NO_TEXT_CATEGORIES = frozenset({"Cc", "Zl", "Zp", "Cn", "Cs"})


def holds_what_is_no_text(text: str, *, besides: str) -> bool:
    """Whether ``text`` holds a character that shows a misread file or a foreign line end.

    Of the controls, a tab only shows another delimiter, and a line feed or
    carriage return stood in quotes: neither counts. Nor do the characters
    ``besides``, such as the configured delimiter.
    """
    return any(category(character) in _NO_TEXT_CATEGORIES for character in text if character not in "\t\r\n" and character not in besides)


DECODE_CHUNK_BYTES = 64 * 1024


class EscapedTextPieces(Iterator[str]):
    """The text of a byte stream in bounded pieces, with undecodable bytes escaped.

    Every undecodable byte stays in the record that holds it, so a reader can
    refuse that record alone and go on. ``line_codec`` turns such a record back
    into its bytes. It is known once the first piece was taken, and comes from
    the stream itself, which is read once and never rewound: a pipe has no
    second reading.

    A codec that refuses the whole stream, such as ``utf-16`` without a
    byte-order mark, still raises ``UnicodeDecodeError``.
    """

    def __init__(self, raw: BinaryIO, encoding: str) -> None:
        self._raw = raw
        self._encoding = encoding
        self._decoder: codecs.IncrementalDecoder | None = None
        self._finished = False
        self._size = 0
        self.line_codec = LineByteCodec(codec=encoding, first_line_prefix=b"")

    @property
    def ends_in_half_a_character(self) -> bool:
        """Whether the stream was read to its end, and the end is half a code unit."""
        return self._finished and self._size % code_unit_bytes(self.line_codec.codec) != 0

    def __next__(self) -> str:
        if self._finished:
            raise StopIteration
        chunk = self._raw.read(DECODE_CHUNK_BYTES)
        if self._decoder is None:
            read_encoding = decoding_codec(self._encoding, chunk)
            self._decoder = _escaping_decoder(read_encoding)
            self.line_codec = line_byte_codec_from_head(chunk, read_encoding)
        self._size += len(chunk)
        self._finished = chunk == b""
        text = self._decoder.decode(chunk, final=self._finished)
        if self._finished:
            # Half a byte-order mark: the utf-8-sig decoder keeps it and says nothing.
            text += "".join(chr(0xDC00 + byte) for byte in self._decoder.getstate()[0])
        return text


def _escaping_decoder(read_encoding: str) -> codecs.IncrementalDecoder:
    """The codec's decoder with ``BYTE_ESCAPE_ERRORS``, or strict if the codec takes no error handler."""
    factory = codecs.getincrementaldecoder(read_encoding)
    decoder = factory(errors=BYTE_ESCAPE_ERRORS)
    try:
        # A codec such as punycode looks at the handler's name before the bytes.
        decoder.decode(b"")
    except UnicodeError:
        return factory(errors="strict")
    return decoder
