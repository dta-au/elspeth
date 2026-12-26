"""Tests for detect_mime_type — content-based MIME sniffing.

Verifies the byte-prefix heuristics for data-oriented formats:
- JSON (object and array)
- JSONL (one object per line)
- CSV (comma and tab delimited)
- Plain text (valid UTF-8, no markers)
- Binary (null bytes or invalid UTF-8)
- Edge cases (empty, BOM, whitespace)
"""

from __future__ import annotations

import pytest

from elspeth.web.blobs.sniff import _SAMPLE_BYTES, detect_mime_type


class TestJsonDetection:
    """JSON starts with [ or { after optional whitespace."""

    def test_json_array(self) -> None:
        assert detect_mime_type(b'[{"id": 1}]') == "application/json"

    def test_json_object(self) -> None:
        assert detect_mime_type(b'{"key": "value"}') == "application/json"

    def test_json_with_leading_whitespace(self) -> None:
        assert detect_mime_type(b'  \n  {"key": "value"}') == "application/json"

    def test_json_array_with_bom(self) -> None:
        assert detect_mime_type(b"\xef\xbb\xbf" + b"[1, 2, 3]") == "application/json"


class TestJsonlDetection:
    """JSONL: one object per line."""

    def test_jsonl_two_lines(self) -> None:
        content = b'{"a": 1}\n{"b": 2}\n'
        assert detect_mime_type(content) == "application/x-jsonlines"

    def test_jsonl_three_lines(self) -> None:
        content = b'{"a": 1}\n{"b": 2}\n{"c": 3}\n'
        assert detect_mime_type(content) == "application/x-jsonlines"

    def test_single_json_object_not_jsonl(self) -> None:
        """One { line is JSON, not JSONL."""
        assert detect_mime_type(b'{"only": "one"}') == "application/json"

    @pytest.mark.parametrize("codec", ["utf-8", "utf-8-sig", "utf-16"])
    @pytest.mark.parametrize(
        ("text", "mime_type"),
        [
            pytest.param('{"rows":[\n{"id":1},\n{"id":2}\n]}', "application/json", id="wrapped-one-record-per-line"),
            pytest.param('{"rows":[\n{"id":1}\n]}', "application/json", id="wrapped-one-record"),
            pytest.param('{"id":1}\r{"id":2}\r', "application/x-jsonlines", id="lines-ended-by-carriage-return"),
            pytest.param('{"id":0},\n{"id":1}\n{"id":2}', "application/x-jsonlines", id="lines-first-with-a-comma"),
            pytest.param('{"id":0\n{"id":1}\n\n{"id":2}', "application/x-jsonlines", id="lines-first-damaged"),
            pytest.param('{"id":' + "9" * 4_400 + '}\n{"id":1}', "application/x-jsonlines", id="lines-first-number-refused"),
            pytest.param('{"id":' + "[" * 100_000 + '\n{"id":1}', "application/json", id="first-line-nested-without-end"),
        ],
    )
    def test_json_lines_are_told_from_a_wrapped_document(self, text: str, mime_type: str, codec: str) -> None:
        assert detect_mime_type(text.encode(codec)) == mime_type

    @pytest.mark.parametrize("mark", [b"", b"\xef\xbb\xbf"])
    @pytest.mark.parametrize("size", [100, 5_000, 9_000])
    def test_a_damaged_first_record_costs_no_other_at_any_size(self, size: int, mark: bytes) -> None:
        records = "\n".join(f'{{"id":{number},"text":"{"x" * size}"}}' for number in (1, 2))
        assert detect_mime_type(mark + f'{{"id":\n{records}'.encode()) == "application/x-jsonlines"

    @pytest.mark.parametrize("codec", ["utf-8", "utf-8-sig", "utf-16"])
    @pytest.mark.parametrize(
        ("template", "mime_type"),
        [
            ('{"text":"%s"}\n{"id":2}', "application/x-jsonlines"),
            ('{"rows":[{"text":"%s"},\n{"id":2}]}', "application/json"),
            ('{"text":"%s"}', "application/json"),
        ],
    )
    def test_a_first_line_longer_than_the_sample_is_read_to_its_end(self, template: str, mime_type: str, codec: str) -> None:
        assert detect_mime_type((template % ("x" * 9_000)).encode(codec)) == mime_type


class TestCsvDetection:
    """CSV: comma or tab in first line, no JSON markers."""

    def test_comma_delimited(self) -> None:
        assert detect_mime_type(b"name,age,city\nAlice,30,London") == "text/csv"

    def test_tab_delimited(self) -> None:
        assert detect_mime_type(b"name\tage\tcity\nAlice\t30\tLondon") == "text/csv"

    def test_csv_with_bom(self) -> None:
        assert detect_mime_type(b"\xef\xbb\xbf" + b"a,b,c\n1,2,3") == "text/csv"

    def test_three_column_multi_row_csv(self) -> None:
        """Multi-line content with consistent 3+ columns is CSV."""
        assert detect_mime_type(b"a,b,c\n1,2,3\n4,5,6") == "text/csv"

    def test_single_line_csv_header_is_ambiguous(self) -> None:
        """Single-line CSV (header only) is ambiguous — returns None so
        caller can fall back to browser-declared MIME.
        """
        assert detect_mime_type(b"name,age,city") is None

    def test_two_column_csv_is_ambiguous(self) -> None:
        """Two-column CSV (1 delimiter per line) below threshold — returns None.

        The browser's declared MIME (e.g. text/csv) is preserved by the caller.
        """
        assert detect_mime_type(b"name,age\nAlice,30") is None

    def test_csv_with_quoted_fields_containing_commas(self) -> None:
        """RFC 4180: commas inside quoted fields must not inflate field count.

        Without quote-aware parsing, '"Smith, John",30,Boston' has 3 raw
        commas vs 2 in the header — causing a false mismatch.
        """
        content = b'name,age,city\n"Smith, John",30,Boston'
        assert detect_mime_type(content) == "text/csv"


class TestPlainText:
    """Plain text: valid UTF-8 without JSON or CSV markers."""

    def test_single_line_with_comma_is_ambiguous(self) -> None:
        """Single-line content with commas is ambiguous — returns None."""
        assert detect_mime_type(b"Hello, world!") is None

    def test_multi_line_prose_with_commas_is_ambiguous(self) -> None:
        """Prose with commas below CSV threshold — returns None."""
        assert detect_mime_type(b"Hello, world!\nGoodbye, world!") is None

    def test_no_delimiters(self) -> None:
        assert detect_mime_type(b"Just some plain text") == "text/plain"

    def test_whitespace_only(self) -> None:
        assert detect_mime_type(b"   \n  \n  ") == "text/plain"


class TestBinaryDetection:
    """Binary: null bytes or invalid UTF-8."""

    def test_null_bytes(self) -> None:
        assert detect_mime_type(b"\x00\x01\x02\x03") == "application/octet-stream"

    def test_invalid_utf8(self) -> None:
        assert detect_mime_type(b"\x80\x81\x82") == "application/octet-stream"

    def test_mixed_text_with_null(self) -> None:
        assert detect_mime_type(b"header\x00binary") == "application/octet-stream"


class TestEdgeCases:
    """Empty content and other edge cases."""

    def test_empty_bytes(self) -> None:
        assert detect_mime_type(b"") is None

    def test_bom_only(self) -> None:
        """BOM with no content after stripping."""
        assert detect_mime_type(b"\xef\xbb\xbf") == "text/plain"

    def test_inconsistent_field_counts_not_csv(self) -> None:
        """Rows with different field counts are not treated as CSV.

        The consistency check requires all rows to have the same field count.
        A header with 3 fields and a data row with 2 means the file is not
        structured CSV — it should be ambiguous (None) so the browser MIME
        is preserved.
        """
        assert detect_mime_type(b"a,b,c\n1,2") is None

    def test_two_column_tab_delimited_is_ambiguous(self) -> None:
        """Two-column tab-delimited is below the 3-field threshold."""
        assert detect_mime_type(b"name\tage\nAlice\t30") is None


# ---------------------------------------------------------------------------
# UTF-16 / UTF-32 BOM detection (elspeth-3e6a7e0cdb)
# ---------------------------------------------------------------------------


class TestBomEncodings:
    """Non-UTF-8 text with BOMs decodes to the right data type rather than
    being misclassified as application/octet-stream because of its NUL bytes."""

    def test_utf16_le_csv(self) -> None:
        content = b"\xff\xfe" + "name,age,city\nAlice,30,London\n".encode("utf-16-le")
        assert detect_mime_type(content) == "text/csv"

    def test_utf16_be_csv(self) -> None:
        content = b"\xfe\xff" + "name,age,city\nAlice,30,London\n".encode("utf-16-be")
        assert detect_mime_type(content) == "text/csv"

    def test_utf16_le_plain_text(self) -> None:
        content = b"\xff\xfe" + "hello world\n".encode("utf-16-le")
        assert detect_mime_type(content) == "text/plain"

    def test_utf16_be_plain_text(self) -> None:
        content = b"\xfe\xff" + "hello world\n".encode("utf-16-be")
        assert detect_mime_type(content) == "text/plain"

    def test_utf16_le_json(self) -> None:
        content = b"\xff\xfe" + '{"key": "value"}'.encode("utf-16-le")
        assert detect_mime_type(content) == "application/json"

    def test_utf32_le_json(self) -> None:
        content = b"\xff\xfe\x00\x00" + '{"k": 1}'.encode("utf-32-le")
        assert detect_mime_type(content) == "application/json"

    def test_utf32_be_csv(self) -> None:
        # 3-column CSV so we clear the sniffer's CSV field floor
        content = b"\x00\x00\xfe\xff" + "a,b,c\n1,2,3\n".encode("utf-32-be")
        assert detect_mime_type(content) == "text/csv"

    def test_utf32_le_bom_not_misread_as_utf16_le(self) -> None:
        """UTF-32 LE BOM starts with the UTF-16 LE BOM.  If BOMs were
        checked shortest-first, a UTF-32 file would decode as garbage
        UTF-16 and return the wrong MIME.  Anchor the dispatch order.
        """
        content = b"\xff\xfe\x00\x00" + "hello\n".encode("utf-32-le")
        assert detect_mime_type(content) == "text/plain"

    def test_bom_with_corrupt_payload_returns_octet_stream(self) -> None:
        """A BOM followed by bytes that don't decode is a deceptive or
        corrupted upload.  The sniffer classifies it as binary so the
        route layer's allowlist check rejects it — a BOM and its
        following bytes are two Tier 3 signals, and disagreeing signals
        do not earn the upload a pass via browser-declared MIME.
        """
        # UTF-16 LE BOM followed by lone high surrogate (invalid)
        assert detect_mime_type(b"\xff\xfe" + b"\x00\xd8") == "application/octet-stream"

    def test_real_binary_still_detected_as_octet_stream(self) -> None:
        """PNG header has no recognised BOM and contains NUL bytes —
        must still hit the binary path, not slip through as None.
        """
        png_magic = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        assert detect_mime_type(png_magic) == "application/octet-stream"


def _text_with_character_at_the_cut(character: str, *, codec: str, mark: bytes, before_cut: int) -> bytes:
    """A sound text whose sample ends ``before_cut`` bytes into ``character``."""
    filling = "x".encode(codec)
    count, rest = divmod(_SAMPLE_BYTES - len(mark) - before_cut, len(filling))
    assert rest == 0
    content = mark + filling * count + (character + " goes on").encode(codec)
    assert content[len(mark) :].decode(codec)[count] == character
    return content


class TestCharacterAcrossTheEndOfTheSample:
    """The sample ends at a byte, which can lie inside a character of a sound file."""

    @pytest.mark.parametrize("mark", [b"", b"\xef\xbb\xbf"], ids=["plain", "byte-order-mark"])
    @pytest.mark.parametrize(
        ("character", "before_cut"),
        [(character, offset) for character in ("\u00e9", "\u20ac", "\U0001f600") for offset in range(len(character.encode()) + 1)],
    )
    def test_utf8_character_is_no_fault_of_the_file(self, character: str, before_cut: int, mark: bytes) -> None:
        content = _text_with_character_at_the_cut(character, codec="utf-8", mark=mark, before_cut=before_cut)
        assert detect_mime_type(content) == "text/plain"

    @pytest.mark.parametrize(
        ("codec", "mark", "before_cut"),
        [
            *(("utf-16-le", b"\xff\xfe", offset) for offset in (0, 2, 4)),
            *(("utf-16-be", b"\xfe\xff", offset) for offset in (0, 2, 4)),
            # Four bytes for the mark and for each character: the sample ends between two of them.
            *(("utf-32-le", b"\xff\xfe\x00\x00", offset) for offset in (0, 4)),
            *(("utf-32-be", b"\x00\x00\xfe\xff", offset) for offset in (0, 4)),
        ],
    )
    def test_character_behind_a_byte_order_mark_is_no_fault_of_the_file(self, codec: str, mark: bytes, before_cut: int) -> None:
        content = _text_with_character_at_the_cut("\U0001f600", codec=codec, mark=mark, before_cut=before_cut)
        assert detect_mime_type(content) == "text/plain"

    @pytest.mark.parametrize("place", [100, _SAMPLE_BYTES - 2])
    @pytest.mark.parametrize(
        ("codec", "mark", "wrong"),
        [
            ("utf-8", b"", b"\xff"),
            ("utf-8", b"\xef\xbb\xbf", b"\xff"),
            ("utf-16-le", b"\xff\xfe", b"\x00\xdc"),
            ("utf-16-be", b"\xfe\xff", b"\xdc\x00"),
        ],
    )
    def test_wrong_byte_inside_the_sample_of_a_longer_file_is_binary(self, codec: str, mark: bytes, wrong: bytes, place: int) -> None:
        content = mark + ("x" * 2 * _SAMPLE_BYTES).encode(codec)
        assert detect_mime_type(content) == "text/plain"
        assert detect_mime_type(content[:place] + wrong + content[place + len(wrong) :]) == "application/octet-stream"

    @pytest.mark.parametrize("size", [100, _SAMPLE_BYTES])
    @pytest.mark.parametrize(
        ("codec", "mark"),
        [("utf-8", b""), ("utf-8", b"\xef\xbb\xbf"), ("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")],
    )
    def test_incomplete_character_at_the_end_of_the_whole_file_is_binary(self, codec: str, mark: bytes, size: int) -> None:
        half = "\U0001f600".encode(codec)[:2]
        content = mark + ("x" * _SAMPLE_BYTES).encode(codec)[: size - len(mark) - len(half)] + half
        assert len(content) == size
        assert detect_mime_type(content) == "application/octet-stream"
