"""Where a source cannot read the rest of its input, it says so and names the place.

The local, S3 and Azure sources give the rows before the stop, record one
refusal after them and raise that refusal's text. Beside each stop stands a
fault that costs one record only, so that a source does not stop too early.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.contracts import SourceRow
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.plugins.infrastructure.text_decoding import is_misread_to_the_end
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.sources.json_source import JSONSource
from elspeth.plugins.sources.text_source import TextSource
from tests.fixtures.factories import make_operation_context, make_source_context
from tests.helpers.source_rows import rows_and_reason
from tests.unit.plugins.sources.test_aws_s3_source import _source_for
from tests.unit.plugins.sources.test_azure_blob_source import PATCH_AUTH, _base_config, _fake_blob_service, _make_source

PLUGINS = ["local", "azure_blob", "aws_s3"]
_CLOUD = ["azure_blob", "aws_s3"]


class _Read:
    """One source over given bytes, with the refusals it recorded."""

    def __init__(self, tmp_path: Path, plugin: str, data: bytes, file_format: str, options: dict[str, Any], destination: str) -> None:
        self.errors: list[str] = []
        self._data = data
        self._plugin = plugin
        encoding = options.pop("encoding", "utf-8")
        nested = "csv_options" if file_format == "csv" else "json_options"
        cloud = {"encoding": encoding}
        for nested_option in ("data_key", "delimiter"):
            if plugin != "local" and nested_option in options:
                cloud[nested_option] = options.pop(nested_option)
        if "columns" in options:
            cloud["has_header"] = False
        if plugin == "local":
            path = tmp_path / f"in.{file_format}"
            path.write_bytes(data)
            config = {
                "path": str(path),
                "schema": {"mode": "observed"},
                "on_validation_failure": destination,
                "encoding": encoding,
                **options,
            }
            if file_format == "text":
                self._source: Any = TextSource({**config, "column": "v"})
            else:
                self._source = CSVSource(config) if file_format == "csv" else JSONSource({**config, "format": file_format})
            self._ctx: Any = make_source_context(plugin_name="csv")
        elif plugin == "aws_s3":
            self._source, _, self._ctx = _source_for(
                data, format=file_format, on_validation_failure=destination, **{nested: cloud}, **options
            )
        else:
            self._source = _make_source(
                {**_base_config(), "format": file_format, "on_validation_failure": destination, nested: cloud, **options}
            )
            self._ctx = make_operation_context(plugin_name=plugin)

    def rows(self) -> Iterator[SourceRow]:
        record = self._ctx.record_validation_error

        def recording(*args: Any, **kwargs: Any) -> Any:
            self.errors.append(kwargs["error"])
            return record(*args, **kwargs)

        with patch.object(self._ctx, "record_validation_error", recording), patch(PATCH_AUTH, return_value=_fake_blob_service(self._data)):
            yield from self._source.load(self._ctx)


def _read(tmp_path: Path, plugin: str, data: bytes, file_format: str = "csv", *, destination: str = "quarantine", **options: Any) -> _Read:
    return _Read(tmp_path, plugin, data, file_format, options, destination)


_GOOD = "id,name\n1,a\n2,b\n"
_JSON_GOOD = '{"id":1}\n{"id":2}\n'
_STRAY = b"Z"

_NO_MARK = "CSV without a byte-order mark"


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
@pytest.mark.parametrize("plugin", PLUGINS)
def test_explicit_byte_order_consumes_one_leading_mark(tmp_path: Path, plugin: str, encoding: str) -> None:
    csv = _read(tmp_path, plugin, '\ufeff"first,name",id\nAda,1\n'.encode(encoding), encoding=encoding)
    assert [row.row for row in csv.rows()] == [{"first_name": "Ada", "id": "1"}]
    lines = _read(tmp_path, plugin, '\ufeff{"id":"\ufeff1"}\n'.encode(encoding), "jsonl", encoding=encoding)
    assert [row.row for row in lines.rows()] == [{"id": "\ufeff1"}]
    document = _read(tmp_path, plugin, '\ufeff[{"id":"\ufeff1"}]'.encode(encoding), "json", encoding=encoding)
    assert [row.row for row in document.rows()] == [{"id": "\ufeff1"}]
    if plugin == "local":
        text = _read(tmp_path, plugin, "\ufeff\ufeffone\n\ufefftwo\n".encode(encoding), "text", encoding=encoding)
        assert [row.row for row in text.rows()] == [{"v": "\ufeffone"}, {"v": "\ufefftwo"}]


def test_azure_csv_accepts_carriage_returns_between_records(tmp_path: Path) -> None:
    source = _read(tmp_path, "azure_blob", b'id,name\r1,"a\rb"\r2,c\r')
    assert [row.row for row in source.rows()] == [{"id": "1", "name": "a\rb"}, {"id": "2", "name": "c"}]
    assert source.errors == []


# name: (format, content, options, good rows before the stop, what the reason names)
_STOPS: dict[str, tuple[str, bytes, dict[str, Any], int, str]] = {
    "open quote": ("csv", (_GOOD + '3,"c\n4,d\n').encode(), {}, 2, "starts at line 4 is never closed"),
    "text after a quote": ("csv", (_GOOD + '3,"c"x\n4,d\n').encode(), {}, 2, "line 4"),
    "open quote in the header": ("csv", b'"id,name\n1,a\n', {}, 0, "starts at line 1 is never closed"),
    "bad byte in the header": ("csv", b"id,na\xffme\n1,a\n", {}, 0, "line 1: the header holds bytes"),
    "one name for two columns": ("csv", b"id,ID\n1,a\n", {}, 0, "header at line 1 gives two columns the same name"),
    _NO_MARK: ("csv", _GOOD.encode("utf-16-le"), {"encoding": "utf-16"}, 0, "utf-16"),
    "stray byte in UTF-16 CSV": (
        "csv",
        _GOOD.encode("utf-16-le") + _STRAY + "3,c\n4,d\n".encode("utf-16-le"),
        {"encoding": "utf-16-le"},
        2,
        "the text from line 4 on cannot be read as utf-16-le",
    ),
    "stray byte in UTF-32 CSV": (
        "csv",
        _GOOD.encode("utf-32-be") + _STRAY * 2 + "3,c\n4,d\n".encode("utf-32-be"),
        {"encoding": "utf-32-be"},
        2,
        "the text from line 4 on cannot be read as utf-32-be",
    ),
    "JSON lines without a byte-order mark": ("jsonl", _JSON_GOOD.encode("utf-16-le"), {"encoding": "utf-16"}, 0, "utf-16"),
    "stray byte in UTF-16 JSON lines": (
        "jsonl",
        _JSON_GOOD.encode("utf-16-le") + _STRAY + '{"id":3}\n{"id":4}\n'.encode("utf-16-le"),
        {"encoding": "utf-16-le"},
        2,
        "the text from line 3 on cannot be read as utf-16-le",
    ),
    "JSON without the data key": ("json", b'{"other":[{"id":1}]}', {"data_key": "rows"}, 0, "not found"),
    "bad byte in a JSON document": ("json", b'[{"id":"\xff"}]', {}, 0, "the document is not valid utf-8 (invalid start byte)"),
    "JSON that is no array": ("json", b'{"id":1}', {}, 0, "array"),
    "JSON that is cut off": ("json", b'[{"id":1', {}, 0, "JSON"),
    "a number that JSON does not have": ("json", b'[{"id":-Infinity}]', {}, 0, "JSON"),
}


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("destination", ["quarantine", "discard"])
@pytest.mark.parametrize("case", list(_STOPS))
def test_the_source_says_where_it_stopped(tmp_path: Path, plugin: str, destination: str, case: str) -> None:
    if (plugin, case) == ("azure_blob", _NO_MARK):
        pytest.skip("read whole: see test_azure_reads_a_csv_without_a_byte_order_mark")
    file_format, data, options, good, named = _STOPS[case]
    source = _read(tmp_path, plugin, data, file_format, destination=destination, **options)

    rows, reason = rows_and_reason(source.rows())

    assert [row.is_quarantined for row in rows] == [False] * good + [True] * (destination == "quarantine")
    assert named in reason
    assert source.errors[-1] == reason
    assert len(source.errors) == 1
    if destination == "quarantine":
        assert rows[-1].quarantine_error == reason
        indexes = [row.source_row_index for row in rows]
        assert len(set(indexes)) == len(indexes)


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("data", [b'[{"id":"\xff"}]', b'[{"id":-Infinity}]', b'{"id":"hidden"}', b'[{"id":"hidden"'])
def test_the_reason_holds_no_byte_and_no_value_of_a_json_document(tmp_path: Path, plugin: str, data: bytes) -> None:
    _, reason = rows_and_reason(_read(tmp_path, plugin, data, "json").rows())

    for value in ("0xff", "-Infinity", "hidden"):
        assert value not in reason


@pytest.mark.parametrize("plugin", ["local", "azure_blob"])
def test_the_reason_gives_the_place_of_a_bad_byte_in_a_json_document(tmp_path: Path, plugin: str) -> None:
    _, reason = rows_and_reason(_read(tmp_path, plugin, b'[{"id":"\xff"}]', "json").rows())

    assert reason.startswith("JSON decode error at byte 8: ")


_REPEATED_KEYS = [
    pytest.param(b'{"amount": 100, "amount": 5}', id="top"),
    pytest.param(rb'{"items":[{"amount":100,"\u0061mount":5}]}', id="nested"),
]


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("bad", _REPEATED_KEYS)
def test_duplicate_key_costs_only_its_json_line(tmp_path: Path, plugin: str, bad: bytes) -> None:
    source = _read(tmp_path, plugin, bad + b'\n{"amount":7}\n', "jsonl")
    refused, good = source.rows()
    assert refused.is_quarantined and refused.quarantine_destination == "quarantine"
    assert refused.row["__raw_line__"] == bad.decode()
    assert source.errors == [refused.quarantine_error]
    assert not good.is_quarantined and good.row == {"amount": 7}
    if plugin == "aws_s3":
        assert source.errors == ["JSON parse error at line 1"]
    else:
        assert "A JSON key appears twice in one object" in source.errors[0]


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("bad", _REPEATED_KEYS)
def test_duplicate_key_stops_json_document(tmp_path: Path, plugin: str, bad: bytes) -> None:
    source = _read(tmp_path, plugin, b"[" + bad + b',{"amount":7}]', "json")
    rows, reason = rows_and_reason(source.rows())
    assert len(rows) == 1 and rows[0].is_quarantined
    assert rows[0].quarantine_destination == "quarantine"
    assert source.errors == [reason]
    if plugin == "aws_s3":
        assert "amount" not in reason and "twice in one object" in reason
    else:
        assert "A JSON key appears twice in one object" in reason


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("file_format", ["json", "jsonl"])
def test_same_key_in_separate_objects_is_valid(tmp_path: Path, plugin: str, file_format: str) -> None:
    records = [{"amount": 7, "items": [{"amount": 8}, {"amount": 9}]}, {"amount": 10, "items": []}]
    text = json.dumps(records) if file_format == "json" else "\n".join(json.dumps(row) for row in records)
    source = _read(tmp_path, plugin, text.encode(), file_format)
    assert [row.row for row in source.rows()] == records
    assert source.errors == []


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("extra", [b'"x":1,"x":2', b'"meta":{"x":1,"x":2}'], ids=["wrapper", "skipped"])
def test_duplicate_key_outside_selected_array_stops_document(tmp_path: Path, plugin: str, extra: bytes) -> None:
    source = _read(tmp_path, plugin, b'{"rows":[{"id":1}],' + extra + b"}", "json", data_key="rows")
    rows, reason = rows_and_reason(source.rows())
    assert rows[-1].is_quarantined and "twice in one object" in reason
    assert [row.row for row in rows[:-1]] == ([{"id": 1}] if plugin == "aws_s3" else [])


# One stop for each kind of fault that the S3 source tells apart.
_S3_JSON: dict[str, tuple[bytes, dict[str, Any], str]] = {
    "no data key": (b'{"other":[]}', {"data_key": "rows"}, "JSON data_key was not found"),
    "no array": (b'{"id":1}', {}, "JSON root must be an array"),
    "a bad byte": (b'[{"id":"\xff"}]', {}, "JSON decode error: the document is not valid utf-8 (invalid start byte)"),
    "a broken structure": (b'[{"id":hidden}]', {}, "JSON parse error: the document is not valid JSON"),
    "an item over the limit": (b'[{"id":"' + b"x" * 100 + b'"}]', {"max_record_chars": 40}, "limit"),
}


@pytest.mark.parametrize("case", list(_S3_JSON))
def test_the_s3_source_names_the_fault_of_a_json_document(tmp_path: Path, case: str) -> None:
    data, options, named = _S3_JSON[case]

    _, reason = rows_and_reason(_read(tmp_path, "aws_s3", data, "json", **options).rows())

    assert named in reason
    assert "configured bounds" not in reason


@pytest.mark.parametrize("plugin", ["local", "aws_s3"])
@pytest.mark.parametrize("mark", [b"\xef", b"\xef\xbb"])
def test_half_a_byte_order_mark_is_no_empty_csv_file(tmp_path: Path, plugin: str, mark: bytes) -> None:
    _, reason = rows_and_reason(_read(tmp_path, plugin, mark).rows())

    assert "the header holds bytes that are not valid utf-8" in reason


def test_a_whole_byte_order_mark_alone_is_an_empty_csv_file(tmp_path: Path) -> None:
    assert list(_read(tmp_path, "local", b"\xef\xbb\xbf").rows()) == []


def test_azure_reads_a_csv_without_a_byte_order_mark(tmp_path: Path) -> None:
    """It decodes the whole blob at once, and that takes a missing mark as little-endian."""
    _, data, options, _, _ = _STOPS[_NO_MARK]

    rows = list(_read(tmp_path, "azure_blob", data, **options).rows())

    assert [(row.is_quarantined, row.row["name"]) for row in rows] == [(False, "a"), (False, "b")]


# The last bytes of these files are damaged, but everything before them was read.
_ONE_RECORD: dict[str, tuple[str, bytes, dict[str, Any], int]] = {
    "half a character after the last CSV line": ("csv", _GOOD.encode("utf-16-le") + _STRAY, {"encoding": "utf-16-le"}, 2),
    "half a character after the last JSON line": ("jsonl", _JSON_GOOD.encode("utf-16-le") + _STRAY, {"encoding": "utf-16-le"}, 2),
    "a cut character at the end in UTF-8": ("csv", (_GOOD + "3,é").encode()[:-1], {}, 2),
    "a code unit that is no character": (
        "csv",
        _GOOD.encode("utf-16-le") + b"\x00\xd8" + "3,c\n4,d\n".encode("utf-16-le"),
        {"encoding": "utf-16-le"},
        3,
    ),
}


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("case", list(_ONE_RECORD))
def test_a_fault_that_ends_with_its_record_is_no_stop(tmp_path: Path, plugin: str, case: str) -> None:
    file_format, data, options, good = _ONE_RECORD[case]

    rows = list(_read(tmp_path, plugin, data, file_format, **options).rows())

    assert [row.is_quarantined for row in rows].count(False) == good
    assert [row.is_quarantined for row in rows].count(True) == 1


def _oversized(line: str, tail: bytes) -> bytes:
    return ("id,name\n1,a\n" + line).encode("utf-16-le") + tail


@pytest.mark.parametrize("plugin", PLUGINS)
def test_a_stray_byte_in_an_oversized_last_record_is_a_stop(tmp_path: Path, plugin: str) -> None:
    """Nothing of an oversized record is kept, so the size of the file tells that its end was misread."""
    data = _oversized("2," + "x" * 1_000_001, _STRAY + "\n3,c\n4,d\n".encode("utf-16-le"))

    rows, reason = rows_and_reason(_read(tmp_path, plugin, data, encoding="utf-16-le").rows())

    assert [row.is_quarantined for row in rows] == [False, True]
    assert reason.startswith("the text from line 3 on cannot be read as utf-16-le")


@pytest.mark.parametrize("plugin", PLUGINS)
def test_an_oversized_record_before_a_damaged_end_costs_itself(tmp_path: Path, plugin: str) -> None:
    data = _oversized("2," + "x" * 1_000_001 + "\n3,c\n", _STRAY)

    rows = list(_read(tmp_path, plugin, data, encoding="utf-16-le").rows())

    assert [row.is_quarantined for row in rows] == [False, True, False, True]


@pytest.mark.parametrize("plugin", PLUGINS)
def test_an_oversized_last_record_of_a_whole_file_costs_itself(tmp_path: Path, plugin: str) -> None:
    rows = list(_read(tmp_path, plugin, _oversized("2," + "x" * 1_000_001, b""), encoding="utf-16-le").rows())

    assert [row.is_quarantined for row in rows] == [False, True]


@pytest.mark.parametrize("plugin", PLUGINS)
def test_an_open_quote_over_the_size_limit_is_named_as_an_open_quote(tmp_path: Path, plugin: str) -> None:
    """The size is not the fault: the quote took in the rest of the file."""
    data = ('id,name\n1,a\n2,"' + "x" * 1_000_001 + "\n3,c\n").encode()

    _, reason = rows_and_reason(_read(tmp_path, plugin, data).rows())

    assert reason == "CSV parse error: the quoted field in the record that starts at line 3 is never closed"


def test_an_s3_open_quote_over_the_record_limit_is_named_as_an_open_quote(tmp_path: Path) -> None:
    data = b'id,name\n1,a\n2,"' + b"x" * 100 + b"\n3,c\n"

    _, reason = rows_and_reason(_read(tmp_path, "aws_s3", data, max_record_chars=20).rows())

    assert "starts at line 3 is never closed" in reason


def test_an_s3_json_line_that_ends_with_the_object_costs_itself(tmp_path: Path) -> None:
    whole = json.dumps({"id": "x" * 100}).encode("utf-16-le")

    rows = list(_read(tmp_path, "aws_s3", whole, "jsonl", encoding="utf-16-le", max_record_chars=20).rows())

    assert [row.is_quarantined for row in rows] == [True]


def test_an_s3_oversized_line_before_a_damaged_end_costs_itself(tmp_path: Path) -> None:
    data = (json.dumps({"id": "x" * 100}) + '\n{"id":2}\n').encode("utf-16-le") + _STRAY

    rows = list(_read(tmp_path, "aws_s3", data, "jsonl", encoding="utf-16-le", max_record_chars=20).rows())

    assert [row.is_quarantined for row in rows] == [True, False, True]


@pytest.mark.parametrize("plugin", _CLOUD)
def test_an_empty_object_was_read_to_its_end(tmp_path: Path, plugin: str) -> None:
    assert [row.is_quarantined for row in _read(tmp_path, plugin, b"").rows()] == [True]


_LINE_SOURCES = [(plugin, fmt) for plugin in PLUGINS for fmt in ("csv", "jsonl")] + [("local", "text")]


@pytest.mark.parametrize(("plugin", "fmt"), _LINE_SOURCES)
@pytest.mark.parametrize("encoding", ["hz", "iso2022_jp", "utf-7"])
def test_a_damaged_shift_encoding_stops_at_the_first_undecodable_record(tmp_path: Path, plugin: str, fmt: str, encoding: str) -> None:
    values = ["a中", "b中", "c中"]
    header = b"v\n" if fmt == "csv" else b""
    records = [(('{"v":"' + value + '"}' if fmt == "jsonl" else value) + "\n").encode(encoding) for value in values]

    def read(data: bytes) -> Iterator[SourceRow]:
        return _read(tmp_path, plugin, header + data, fmt, encoding=encoding, destination="discard").rows()

    assert [row.row["v"] for row in read(b"".join(records))] == values
    for index, record in enumerate(records):
        damaged = [*records]
        damaged[index] = b"\xff" + record[1:]
        rows, reason = rows_and_reason(read(b"".join(damaged)))
        assert [row.row["v"] for row in rows] == values[:index]
        assert f"line {index + 1 + bool(header)}" in reason and encoding in reason

    if encoding == "hz":
        records[1] = records[1].replace(b"~}", b"")
        rows, reason = rows_and_reason(read(b"".join(records)))
        assert [row.row["v"] for row in rows] == values[:1]
        assert f"line {2 + bool(header)}" in reason and encoding in reason


@pytest.mark.parametrize("plugin", PLUGINS)
def test_an_invalid_iso2022_switch_stops_before_reencoding_the_line(tmp_path: Path, plugin: str) -> None:
    data = '{"v":"one"}\n{"v":"中"}\n{"v":"three"}\n'.encode("iso2022_jp").replace(b"\x1b(B", b"\x1b\xffB")
    rows, reason = rows_and_reason(_read(tmp_path, plugin, data, "jsonl", encoding="iso2022_jp").rows())

    assert [row.is_quarantined for row in rows] == [False, True]
    assert rows[0].row["v"] == "one"
    assert "line 2" in reason and "iso2022_jp" in reason


@pytest.mark.parametrize(("fmt", "prefix"), [("csv", b"v\none\n"), ("jsonl", b'{"v":"one"}\n')])
def test_s3_stops_even_if_the_damaged_record_is_too_large_to_keep(tmp_path: Path, fmt: str, prefix: bytes) -> None:
    data = prefix + b"x" * 50 + b"\xff\n"
    rows, reason = rows_and_reason(_read(tmp_path, "aws_s3", data, fmt, encoding="hz", max_record_chars=20).rows())
    assert [row.is_quarantined for row in rows] == [False, True]
    assert f"line {prefix.count(b'\n') + 1}" in reason and "hz" in reason


def test_a_damaged_shift_in_a_skipped_csv_record_still_stops_the_read(tmp_path: Path) -> None:
    source = _read(tmp_path, "local", b"report \xff\nv\none\n", encoding="hz", skip_rows=1)
    rows, reason = rows_and_reason(source.rows())
    assert [row.is_quarantined for row in rows] == [True]
    assert "line 1" in reason and "hz" in reason
    assert source._source.require_schema_contract().locked


def test_the_text_source_names_the_stop_after_its_skipped_blank_lines(tmp_path: Path) -> None:
    """The run shows the last refusal, so the count of blank lines is recorded before it."""
    path = tmp_path / "in.txt"
    path.write_bytes("one\n\ntwo\n".encode("utf-16-le") + _STRAY + "three\nfour\n".encode("utf-16-le"))
    source = TextSource(
        {
            "path": str(path),
            "column": "line",
            "encoding": "utf-16-le",
            "schema": {"mode": "observed"},
            "on_validation_failure": "discard",
        }
    )
    ctx = make_source_context(plugin_name="text")
    errors: list[str] = []
    record = ctx.record_validation_error

    def recording(*args: Any, **kwargs: Any) -> Any:
        errors.append(kwargs["error"] if "error" in kwargs else args[1])
        return record(*args, **kwargs)

    with patch.object(ctx, "record_validation_error", recording):
        rows, reason = rows_and_reason(source.load(ctx))

    assert [row.row["line"] for row in rows] == ["one", "two"]
    assert len(errors) == 2
    assert errors[-1] == reason
    assert "from line 4 on" in reason


@pytest.mark.parametrize("plugin", PLUGINS)
def test_the_contract_is_fixed_before_the_stop(tmp_path: Path, plugin: str) -> None:
    source = _read(tmp_path, plugin, (_GOOD + '3,"c\n').encode())

    with pytest.raises(SourceNotReadToEndError):
        list(source.rows())

    assert source._source.require_schema_contract().locked


@pytest.mark.parametrize(
    ("record", "codec", "misread"),
    [
        (b"a\x00b", "utf-16-le", True),
        (b"b", "utf-16-le", False),
        (b"a\x00b\x00", "utf-16-le", False),
        (b"a\x00\x00\x00b\x00", "utf-32-le", True),
        (b"b\x00\x00", "utf-32-le", False),
        (b"abc", "utf-8", False),
        (b"abc", "cp932", False),
    ],
)
def test_half_a_character_is_told_from_a_misread_text(record: bytes, codec: str, misread: bool) -> None:
    assert is_misread_to_the_end(record, codec) is misread
