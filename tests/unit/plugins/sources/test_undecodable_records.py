"""An undecodable byte costs the CSV record that holds it, never the records after it.

The local, Azure and S3 sources share the reader and the byte evidence, so one
set of cases holds for all three.
"""

from __future__ import annotations

import codecs
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.contracts import SourceRow
from elspeth.plugins.infrastructure.text_decoding import contains_escaped_bytes
from elspeth.plugins.sources._csv_records import CSVRecordReader, CSVSizeError
from elspeth.plugins.sources.csv_source import CSVSource
from tests.fixtures.factories import make_operation_context, make_source_context
from tests.helpers.source_rows import rows_and_reason
from tests.unit.plugins.sources.test_aws_s3_source import _source_for
from tests.unit.plugins.sources.test_azure_blob_source import PATCH_AUTH, _base_config, _fake_blob_service, _make_source

PLUGINS = ["csv", "azure_blob", "aws_s3"]


def _load(tmp_path: Path, plugin: str, data: bytes, **options: Any) -> list[SourceRow]:
    return list(_stream(tmp_path, plugin, data, **options))


def _stream(
    tmp_path: Path, plugin: str, data: bytes, *, encoding: str = "utf-8", destination: str = "quarantine", **options: Any
) -> Iterator[SourceRow]:
    if plugin == "aws_s3":
        s3, _, ctx = _source_for(data, csv_options={"encoding": encoding}, on_validation_failure=destination, **options)
        yield from s3.load(ctx)
        return
    if plugin == "azure_blob":
        blob = _make_source({**_base_config(), "csv_options": {"encoding": encoding}, "on_validation_failure": destination, **options})
        with patch(PATCH_AUTH, return_value=_fake_blob_service(data)):
            yield from blob.load(make_operation_context(plugin_name=plugin))
        return
    path = tmp_path / "in.csv"
    path.write_bytes(data)
    source = CSVSource(
        {"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": destination, "encoding": encoding, **options}
    )
    yield from source.load(make_source_context(plugin_name="csv"))


def _file(encoding: str, bad_record: bytes, *, bom: bytes = b"") -> bytes:
    """A header, the bad record on line 3 and one good record on each side of it."""
    head = "id,name\r\n1,before\r\n".encode(encoding)
    return bom + head + bad_record + "\r\n3,after\r\n".encode(encoding)


BAD_RECORDS = [
    pytest.param("utf-8", b"", b"2,na\xffme", id="utf-8"),
    pytest.param("utf-8", codecs.BOM_UTF8, b"2,na\xffme", id="utf-8 with byte-order mark"),
    pytest.param("utf-8", b"", b"\xff2,\xfe\xffname\x80", id="several in one record"),
    pytest.param("utf-8", b"", b"2,\xe2\x82", id="cut character before the line end"),
    pytest.param("utf-16-le", b"", "2,na".encode("utf-16-le") + b"\x00\xd8" + "me".encode("utf-16-le"), id="utf-16-le"),
    pytest.param("utf-16-be", b"", "2,na".encode("utf-16-be") + b"\xdc\x00" + "me".encode("utf-16-be"), id="utf-16-be"),
    pytest.param("utf-32-le", b"", "2,na".encode("utf-32-le") + b"\x00\x00\x11\x00" + "me".encode("utf-32-le"), id="utf-32-le"),
    pytest.param("cp1252", b"", b"2,na\x81me", id="cp1252"),
    pytest.param("shift_jis", b"", b"2,na\x82", id="shift_jis lead byte before the line end"),
]


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize(("encoding", "bom", "bad"), BAD_RECORDS)
def test_only_the_record_with_the_bad_byte_is_refused(tmp_path: Path, plugin: str, encoding: str, bom: bytes, bad: bytes) -> None:
    rows = _load(tmp_path, plugin, _file(encoding, bad, bom=bom), encoding=encoding)

    assert [(row.source_row_index, row.is_quarantined) for row in rows] == [(0, False), (1, True), (2, False)]
    assert [rows[0].row, rows[2].row] == [{"id": "1", "name": "before"}, {"id": "3", "name": "after"}]
    refused = rows[1]
    assert refused.quarantine_error == f"CSV decode error at line 3: the record holds bytes that are not valid {encoding}"
    assert int(refused.row["__line_number__"]) == 3
    assert int(refused.row["__row_number__"]) == 2
    assert bytes.fromhex(refused.row["__raw_bytes_hex__"]) == bad


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize(("order", "bom"), [("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE)])
def test_a_byte_order_mark_decides_the_order_of_the_evidence(tmp_path: Path, plugin: str, order: str, bom: bytes) -> None:
    high = "\ud800".encode(order, errors="surrogatepass")
    bad = "2,na".encode(order) + high + "me".encode(order)
    rows = _load(tmp_path, plugin, _file(order, bad, bom=bom), encoding="utf-16")

    assert [row.is_quarantined for row in rows] == [False, True, False]
    assert bytes.fromhex(rows[1].row["__raw_bytes_hex__"]) == bad


@pytest.mark.parametrize("plugin", PLUGINS)
def test_a_multiline_record_is_refused_whole_and_names_its_lines(tmp_path: Path, plugin: str) -> None:
    bad = b'2,"one\ntwo \xff\nthree ""x"", 9"'
    rows = _load(tmp_path, plugin, _file("utf-8", bad))

    assert [row.is_quarantined for row in rows] == [False, True, False]
    assert rows[1].quarantine_error == "CSV decode error at lines 3-5: the record holds bytes that are not valid utf-8"
    assert bytes.fromhex(rows[1].row["__raw_bytes_hex__"]) == bad
    assert rows[2].row == {"id": "3", "name": "after"}


@pytest.mark.parametrize("plugin", PLUGINS)
def test_the_first_record_of_a_headerless_file_keeps_its_byte_order_mark_in_evidence(tmp_path: Path, plugin: str) -> None:
    data = codecs.BOM_UTF8 + b"1,\xff\n2,after\n"
    options: dict[str, Any] = {"columns": ["id", "name"]}
    if plugin == "csv":
        rows = _load(tmp_path, plugin, data, **options)
    elif plugin == "aws_s3":
        s3, _, ctx = _source_for(data, csv_options={"has_header": False}, **options)
        rows = list(s3.load(ctx))
    else:
        blob = _make_source({**_base_config(), "csv_options": {"has_header": False}, **options})
        with patch(PATCH_AUTH, return_value=_fake_blob_service(data)):
            rows = list(blob.load(make_operation_context(plugin_name=plugin)))

    assert [row.is_quarantined for row in rows] == [True, False]
    assert bytes.fromhex(rows[0].row["__raw_bytes_hex__"]) == codecs.BOM_UTF8 + b"1,\xff"
    assert rows[1].row == {"id": "2", "name": "after"}


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_a_bad_byte_on_a_decode_chunk_edge_costs_one_record(tmp_path: Path, plugin: str, offset: int) -> None:
    edge = 64 * 1024 + offset
    head = b"id,name\n1,"
    data = head + b"x" * (edge - len(head) - 3) + b"\n2,\xffbad\n3,after\n"
    assert data[edge] == 0xFF
    rows = _load(tmp_path, plugin, data)

    assert [row.is_quarantined for row in rows] == [False, True, False]
    assert bytes.fromhex(rows[1].row["__raw_bytes_hex__"]) == b"2,\xffbad"


@pytest.mark.parametrize("plugin", PLUGINS)
def test_discard_loses_only_the_records_with_bad_bytes(tmp_path: Path, plugin: str) -> None:
    records = [f"{i},name{i}".encode() for i in range(1, 1001)]
    records[10] = b"11,na\xffme"
    records[500] = b"501,\xfe"
    rows = _load(tmp_path, plugin, b"id,name\n" + b"\n".join(records) + b"\n", destination="discard")

    assert len(rows) == 998
    assert {row.row["id"] for row in rows} == {str(i) for i in range(1, 1001)} - {"11", "501"}
    assert not any(contains_escaped_bytes(value) for row in rows for value in row.row.values())


@pytest.mark.parametrize("plugin", PLUGINS)
def test_a_bad_byte_in_the_header_gives_no_rows_and_one_refusal(tmp_path: Path, plugin: str) -> None:
    rows, reason = rows_and_reason(_stream(tmp_path, plugin, b"id,na\xffme\n1,a\n2,b\n"))

    assert [row.is_quarantined for row in rows] == [True]
    assert rows[0].quarantine_error == reason == "CSV decode error at line 1: the header holds bytes that are not valid utf-8"


@pytest.mark.parametrize("record", ["1," + "x" * 1_000, '1,"' + "x" * 1_000_001 + '"'], ids=["record limit", "field limit"])
def test_nothing_of_an_oversized_record_is_kept(record: str) -> None:
    limit = 1_000 if len(record) < 2_000 else 2_000_000
    reader = CSVRecordReader([record, "\n2,after\n"], delimiter=",", max_record_chars=limit)

    with pytest.raises(CSVSizeError):
        next(reader)

    assert reader.raw_record == ""
    assert next(reader) == ["2", "after"]


def test_a_bad_byte_in_a_skipped_line_costs_nothing(tmp_path: Path) -> None:
    rows = _load(tmp_path, "csv", b"report \xff of today\nid,name\n1,a\n", skip_rows=1)

    assert [(row.is_quarantined, row.row) for row in rows] == [(False, {"id": "1", "name": "a"})]


def test_the_reason_names_no_value_of_the_record(tmp_path: Path) -> None:
    rows = _load(tmp_path, "csv", _file("utf-8", b"2,delicate\xff"))

    assert rows[1].quarantine_error is not None
    assert "delicate" not in rows[1].quarantine_error


def test_s3_drains_a_record_over_the_limit_in_bounded_reads() -> None:
    reads: list[int] = []
    data = b'id,name\n1,Ada\n2,"' + b"x" * 300_000 + b"\n5,inside" + b'"\n3,Grace\n4,Linus\n'
    source, _, ctx = _source_for(data, max_record_chars=1_000)
    original = source._load_csv

    def counted(handle: Any, context: Any) -> Any:
        read = handle.read

        class _Handle:
            def read(self, size: int = -1) -> bytes:
                reads.append(size)
                chunk: bytes = read(size)
                return chunk

        return original(_Handle(), context)

    source._load_csv = counted
    rows = list(source.load(ctx))

    assert [(row.source_row_index, row.is_quarantined) for row in rows] == [(0, False), (1, True), (2, False), (3, False)]
    assert rows[1].quarantine_error == "CSV record exceeds 1000 characters"
    assert rows[1].row == {"__row_number__": "2"}
    assert [rows[2].row, rows[3].row] == [{"id": "3", "name": "Grace"}, {"id": "4", "name": "Linus"}]
    assert reads
    assert all(0 < size <= 64 * 1024 for size in reads)


@pytest.mark.parametrize("content", ["y" * 1_001, '"' + "y" * 999 + '"'])
def test_s3_counts_the_record_as_written_against_its_limit(content: str) -> None:
    within = "x" * 998
    data = f"id,name\n1,{within}\n{content}\n3,after\n".encode()
    source, _, ctx = _source_for(data, max_record_chars=1_000)
    rows = list(source.load(ctx))

    assert [row.is_quarantined for row in rows] == [False, True, False]
    assert rows[0].row["name"] == within
