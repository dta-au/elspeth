"""The local, Azure and S3 CSV sources agree on large logical records."""

import csv
import weakref
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.contracts import SourceRow
from elspeth.plugins.sources._csv_records import CSVRecordReader
from elspeth.plugins.sources.csv_source import CSVSource
from tests.fixtures.factories import make_operation_context, make_source_context
from tests.helpers.source_rows import rows_until_cut_short
from tests.unit.plugins.sources.test_aws_s3_source import _source_for
from tests.unit.plugins.sources.test_azure_blob_source import PATCH_AUTH, _base_config, _fake_blob_service, _make_source


def _load(tmp_path: Path, plugin: str, text: str) -> list[SourceRow]:
    return list(_stream(tmp_path, plugin, text))


def _stream(tmp_path: Path, plugin: str, text: str) -> Iterator[SourceRow]:
    if plugin == "aws_s3":
        s3, _, ctx = _source_for(text.encode("utf-8"))
        yield from s3.load(ctx)
        return
    if plugin == "azure_blob":
        blob = _make_source(_base_config())
        with patch(PATCH_AUTH, return_value=_fake_blob_service(text.encode("utf-8"))):
            yield from blob.load(make_operation_context(plugin_name=plugin))
        return
    path = tmp_path / "large.csv"
    path.write_bytes(text.encode("utf-8"))
    source = CSVSource({"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": "quarantine"})
    yield from source.load(make_source_context(plugin_name=plugin))


@pytest.mark.parametrize("plugin", ["csv", "azure_blob", "aws_s3"])
@pytest.mark.parametrize("case", ["first", "late", "multiline"])
def test_large_cell_preserves_following_row(tmp_path: Path, plugin: str, case: str) -> None:
    before = csv.field_size_limit()
    prefix = [] if case == "first" else [{"id": "0", "body": "earlier"}]
    body = "x" * 200_000
    encoded = body
    if case == "multiline":
        body += '\r\n9,still inside "one" field'
        encoded = '"' + body.replace('"', '""') + '"'
    text = "id,body\r\n" + ("0,earlier\r\n" if prefix else "") + f"1,{encoded}\r\n2,after\r\n"
    rows = _load(tmp_path, plugin, text)
    assert csv.field_size_limit() == before
    assert [row.source_row_index for row in rows] == list(range(len(prefix) + 2))
    assert not any(row.is_quarantined for row in rows)
    assert [row.row for row in rows] == [*prefix, {"id": "1", "body": body}, {"id": "2", "body": "after"}]


@pytest.mark.parametrize("ending", ["\r", "\n", "\r\n"])
def test_skip_consumes_one_complete_excluded_record_without_keeping_raw_text(ending: str) -> None:
    reader = CSVRecordReader(['"wide\n', "x" * 1_000_001, '"', *ending, "id,body\n"], delimiter=",")
    assert reader.skip_record()
    assert reader.line_num == 2
    assert reader.raw_record == ""
    assert next(reader) == ["id", "body"]
    assert reader.line_num == 3
    assert not reader.skip_record()


def test_skip_does_not_hide_invalid_csv_after_the_cell_limit() -> None:
    reader = CSVRecordReader(['"' + "x" * 1_000_001 + '"invalid\nnext\n'], delimiter=",")
    with pytest.raises(csv.Error, match="expected after"):
        reader.skip_record()


@pytest.mark.parametrize("preamble", ["multiline", "wide"])
def test_skipped_oversized_preamble_keeps_the_header_and_first_index(tmp_path: Path, preamble: str) -> None:
    metadata = '"prefix\n' + "x" * 1_000_001 + '"' if preamble == "multiline" else ("x" * 100_000 + ",") * 100
    path = tmp_path / "metadata.csv"
    path.write_text(metadata + "\nid,body\n1,after\n", encoding="utf-8")
    source = CSVSource({"path": str(path), "skip_rows": 1, "schema": {"mode": "observed"}, "on_validation_failure": "quarantine"})
    rows = list(source.load(make_source_context(plugin_name="csv")))
    assert [(row.source_row_index, row.is_quarantined, row.row) for row in rows] == [(0, False, {"id": "1", "body": "after"})]


def test_oversized_header_never_reinterprets_the_first_data_row_as_a_header(tmp_path: Path) -> None:
    rows = rows_until_cut_short(_stream(tmp_path, "csv", "x" * 1_000_001 + ",body\n1,after\n2,last\n"))
    assert len(rows) == 1
    assert rows[0].is_quarantined


@pytest.mark.parametrize("plugin", ["csv", "azure_blob"])
def test_bad_quotes_after_overflow_forbid_continuation(tmp_path: Path, plugin: str) -> None:
    rows = rows_until_cut_short(_stream(tmp_path, plugin, 'id,body\n1,"' + "x" * 1_000_001 + '"invalid\n2,after\n'))
    assert len(rows) == 1
    assert rows[0].is_quarantined
    assert rows[0].quarantine_error is not None
    assert "expected after" in rows[0].quarantine_error


def test_s3_record_budget_counts_embedded_crlf_but_excludes_framing() -> None:
    body = "é" * 150_000 + "\r\ninside"
    record = f'1,"{body}"'
    data = f"id,body\r\n{record}\r\n2,after\r\n".encode()
    source, _, ctx = _source_for(data, max_record_chars=len(record))
    rows = list(source.load(ctx))
    assert [row.is_quarantined for row in rows] == [False, False]
    assert [row.row for row in rows] == [{"id": "1", "body": body}, {"id": "2", "body": "after"}]

    limited, _, limited_ctx = _source_for(data, max_record_chars=len(record) - 1)
    rejected = list(limited.load(limited_ctx))
    assert [row.is_quarantined for row in rejected] == [True, False]
    assert rejected[0].quarantine_error == f"CSV record exceeds {len(record) - 1} characters"
    # The oversized record costs itself only: the reader finds its end.
    assert rejected[1].row == {"id": "2", "body": "after"}


@pytest.mark.parametrize("plugin", ["csv", "azure_blob", "aws_s3"])
def test_cell_budget_counts_decoded_quotes_and_resumes_after_complete_record(tmp_path: Path, plugin: str) -> None:
    suffix = '\r\n3,inside "quoted" cell'
    body = "é" * (1_000_000 - len(suffix)) + suffix
    encoded = body.replace('"', '""')
    text = f'id,body\r\n1,"{encoded}"\r\n2,"x{encoded}"\r\n4,after\r\n'
    if plugin == "aws_s3":
        source, _, ctx = _source_for(text.encode("utf-8"), max_record_chars=2_000_000)
        rows = list(source.load(ctx))
    else:
        rows = _load(tmp_path, plugin, text)
    assert [(row.source_row_index, row.is_quarantined) for row in rows] == [(0, False), (1, True), (2, False)]
    assert rows[0].row == {"id": "1", "body": body}
    assert rows[1].quarantine_error is not None
    assert "1000000" in rows[1].quarantine_error
    assert "inside" not in str(rows[1].row)
    if plugin != "aws_s3":
        assert int(rows[1].row["__line_number__"]) == 5
    assert rows[2].row == {"id": "4", "body": "after"}


@pytest.mark.parametrize("plugin", ["csv", "azure_blob"])
def test_record_budget_rejects_only_the_oversized_row(tmp_path: Path, plugin: str) -> None:
    header = ",".join(f"col{i}" for i in range(10))
    exact = ",".join(["x" * 999_999] * 9 + ["y" * 1_000_000])
    assert len(exact) == 10_000_000
    final = ",".join(["after"] * 10)
    rows = _load(tmp_path, plugin, f"{header}\r\n{exact}\r\nx{exact}\r\n{final}")
    assert [(row.source_row_index, row.is_quarantined) for row in rows] == [(0, False), (1, True), (2, False)]
    assert rows[1].quarantine_error is not None
    assert "10000000" in rows[1].quarantine_error
    assert rows[2].row["col9"] == "after"


@pytest.mark.parametrize("plugin", ["csv", "azure_blob", "aws_s3"])
def test_large_unterminated_quoted_field_stops_at_one_parse_error(tmp_path: Path, plugin: str) -> None:
    text = 'id,body\n0,earlier\n1,"' + "x" * 200_000 + "\n2,inside\n3,still inside\n"
    rows = rows_until_cut_short(_stream(tmp_path, plugin, text))
    assert [(row.source_row_index, row.is_quarantined) for row in rows] == [(0, False), (1, True)]
    assert rows[0].row == {"id": "0", "body": "earlier"}
    assert rows[1].quarantine_error == "CSV parse error: the quoted field in the record that starts at line 3 is never closed"
    if plugin != "aws_s3":
        # The line to look at is where the quote was opened, not the last line of the file.
        assert int(rows[1].row["__line_number__"]) == 3


def test_early_stop_releases_unread_chunks_without_cyclic_collection() -> None:
    pieces = (text for text in ("id,body\n", "1,unread\n"))
    reference = weakref.ref(pieces)
    reader = CSVRecordReader(pieces, delimiter=",")
    del pieces
    assert next(reader) == ["id", "body"]
    assert reference() is not None
    del reader
    assert reference() is None


def test_azure_preserves_undecodable_multiline_record_and_resumes() -> None:
    malformed = b'1,"' + b"x" * 150_000 + b'\r\n\xff"'
    data = b"id,body\r\n" + malformed + b"\r\n2,after\r\n"
    blob = _make_source(_base_config())
    with patch(PATCH_AUTH, return_value=_fake_blob_service(data)):
        rows = list(blob.load(make_operation_context(plugin_name="azure_blob")))
    assert [(row.source_row_index, row.is_quarantined) for row in rows] == [(0, True), (1, False)]
    assert rows[0].row["__raw_bytes_hex__"] == malformed.hex()
    assert rows[0].row["__line_number__"] == "3"
    assert rows[1].row == {"id": "2", "body": "after"}


def test_local_decode_failure_after_multiline_record_has_physical_line_number(tmp_path: Path) -> None:
    path = tmp_path / "malformed.csv"
    path.write_bytes(b'id,body\r\n1,"' + b"x" * 150_000 + b'\r\ninside"\r\n2,bad\xff\r\n3,after\r\n')
    source = CSVSource({"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": "quarantine"})
    rows = list(source.load(make_source_context(plugin_name="csv")))
    assert [(row.source_row_index, row.is_quarantined) for row in rows] == [(0, False), (1, True), (2, False)]
    assert rows[1].row["__line_number__"] == 4
    assert rows[2].row == {"id": "3", "body": "after"}


def test_discard_drains_oversized_multiline_record_without_emitting_its_contents(tmp_path: Path) -> None:
    path = tmp_path / "discard.csv"
    path.write_bytes(b'id,body\n1,"' + b"x" * 1_000_001 + b'\n2,inside"\n3,after\n')
    source = CSVSource({"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": "discard"})
    rows = list(source.load(make_source_context(plugin_name="csv")))
    assert [(row.source_row_index, row.row) for row in rows] == [(1, {"id": "3", "body": "after"})]
