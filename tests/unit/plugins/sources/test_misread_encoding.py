"""A file read with an encoding that does not fit it, or with other line ends, is not taken for an empty one.

No line end is found, so the header or the last record is the rest of the file.
Beside each such file stands a good one that looks alike and must stay good.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.helpers.source_rows import rows_and_reason
from tests.unit.plugins.sources.test_stops import PLUGINS, _read

_CSV = "id,name\n1,a\n2,b\n"
_JSON = '{"id":1}\n{"id":2}\n'
_NO_LINE_END = "no line end was found from line {line} to the end of the file"

# name: (content, encoding it is read with)
_MISREAD_HEADERS: dict[str, tuple[bytes, str]] = {
    "UTF-32 with CR read as UTF-16": ("id\rA\rB\r".encode("utf-32-le"), "utf-16-be"),
    "UTF-16 with CR in the other byte order": ("id,name\r2,Ā\r3,b\r".encode("utf-16-le"), "utf-16-be"),
    "UTF-16 in the other byte order": (_CSV.encode("utf-16-le"), "utf-16-be"),
    "UTF-16 in the other byte order, reversed": (_CSV.encode("utf-16-be"), "utf-16-le"),
    "UTF-8 as UTF-16": (b"id,name\n1,alpha\n2,beta\n3,gamma\n4,delta\n\n", "utf-16-le"),
    "ASCII as EBCDIC cp037": (_CSV.encode(), "cp037"),
    "ASCII as EBCDIC cp500": (_CSV.encode(), "cp500"),
    "EBCDIC as latin-1": (_CSV.encode("cp037"), "latin-1"),
    "next-line characters": (_CSV.replace("\n", "\x85").encode(), "utf-8"),
    "next-line characters in latin-1": (_CSV.replace("\n", "\x85").encode("latin-1"), "latin-1"),
    "line separators": (_CSV.replace("\n", "\u2028").encode(), "utf-8"),
    "record separators": (_CSV.replace("\n", "\x1e").encode(), "utf-8"),
}


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("destination", ["quarantine", "discard"])
@pytest.mark.parametrize("case", list(_MISREAD_HEADERS))
def test_a_header_that_took_in_the_file_is_a_stop(tmp_path: Path, plugin: str, destination: str, case: str) -> None:
    data, encoding = _MISREAD_HEADERS[case]
    source = _read(tmp_path, plugin, data, destination=destination, encoding=encoding)

    rows, reason = rows_and_reason(source.rows())

    assert [row.is_quarantined for row in rows] == [True] * (destination == "quarantine")
    assert reason.startswith(_NO_LINE_END.format(line=1))
    assert f"the encoding setting ({encoding}) may not fit the file" in reason
    assert source.errors == [reason]


_GOOD_HEADERS = {
    "a tab between the names": "id\tname",
    "a non-breaking space": "id,first\u00a0name",
    "an ideographic space": "id,first\u3000name",
    "a zero-width joiner": "id,na\u200dme",
    "a character that holds the byte of a line feed": "id,name\u4e0a",
    "a line break in a quoted name": 'id,"first\r\nname"',
    "a private-use character": "id,code\ue000",
}


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le"])
@pytest.mark.parametrize("case", list(_GOOD_HEADERS))
def test_a_file_with_only_a_header_has_no_rows(tmp_path: Path, plugin: str, encoding: str, case: str) -> None:
    source = _read(tmp_path, plugin, _GOOD_HEADERS[case].encode(encoding), encoding=encoding)

    assert list(source.rows()) == []
    assert source.errors == []


@pytest.mark.parametrize("plugin", PLUGINS)
def test_the_configured_delimiter_in_a_header_is_no_sign_of_a_misread_file(tmp_path: Path, plugin: str) -> None:
    assert list(_read(tmp_path, plugin, b'id\x1f"first\x1fname"', destination="discard", delimiter="\x1f").rows()) == []


@pytest.mark.parametrize("plugin", PLUGINS)
def test_a_strange_name_in_a_header_with_a_line_end_is_no_stop(tmp_path: Path, plugin: str) -> None:
    rows = list(_read(tmp_path, plugin, "id,na\u2028me\n1,a\n2,b\n".encode()).rows())

    assert [row.is_quarantined for row in rows] == [False, False]


@pytest.mark.parametrize("case", list(_MISREAD_HEADERS))
@pytest.mark.parametrize("skip_rows", [1, 3])
def test_a_skipped_line_that_took_in_the_file_is_a_stop(tmp_path: Path, case: str, skip_rows: int) -> None:
    data, encoding = _MISREAD_HEADERS[case]

    rows, reason = rows_and_reason(_read(tmp_path, "local", data, encoding=encoding, skip_rows=skip_rows).rows())

    assert [row.is_quarantined for row in rows] == [True]
    assert reason.startswith(_NO_LINE_END.format(line=1))


def test_a_strange_title_with_a_line_end_is_skipped(tmp_path: Path) -> None:
    rows = list(_read(tmp_path, "local", "ti\u2028tle\nid,name\n1,a\n".encode(), skip_rows=1).rows())

    assert [row.row for row in rows] == [{"id": "1", "name": "a"}]


def test_the_configured_delimiter_in_a_skipped_line_is_no_sign_of_a_misread_file(tmp_path: Path) -> None:
    assert list(_read(tmp_path, "local", b"a\x1fb", destination="discard", delimiter="\x1f", skip_rows=1).rows()) == []


@pytest.mark.parametrize("content", ["Report\tof May", 'title\n"two\r\nlines"', "one\ntwo\nthree\n", "one\ntwo\nthree"])
@pytest.mark.parametrize("skip_rows", [3, 5])
def test_a_file_with_no_more_lines_than_are_skipped_has_no_rows(tmp_path: Path, content: str, skip_rows: int) -> None:
    assert list(_read(tmp_path, "local", content.encode(), destination="discard", skip_rows=skip_rows).rows()) == []


# name: (format, content, options, good rows, line of the last record)
_LAST_RECORDS: dict[str, tuple[str, bytes, dict[str, Any], int, int]] = {
    "a later part of a CSV file in the other byte order": (
        "csv",
        _CSV.encode("utf-16-le") + "3,c\n4,d\n".encode("utf-16-be"),
        {"encoding": "utf-16-le"},
        2,
        4,
    ),
    "a later part of a CSV file in the other UTF-32 byte order": (
        "csv",
        _CSV.encode("utf-32-le") + "3,c\n4,d\n".encode("utf-32-be"),
        {"encoding": "utf-32-le"},
        2,
        4,
    ),
    "a CSV file without a header": (
        "csv",
        "1,a\n2,b\n".encode("utf-16-le"),
        {"encoding": "utf-16-be", "columns": ["id", "name"]},
        0,
        1,
    ),
    "a record over the size limit, before its limit": (
        "csv",
        _CSV.encode("utf-16-le") + ("3,c\n4," + "d" * 1_000_001).encode("utf-16-be"),
        {"encoding": "utf-16-le"},
        2,
        4,
    ),
    "a record over the size limit, after its limit": (
        "csv",
        _CSV.encode("utf-16-le") + ("3," + "c" * 1_000_001 + "\n4,d\n").encode("utf-16-be"),
        {"encoding": "utf-16-le"},
        2,
        4,
    ),
    "a later part of JSON lines in the other byte order, after a code unit that is no character": (
        "jsonl",
        _JSON.encode("utf-16-le") + b"\x00\xd8" + '{"id":3}\n{"id":4}\n'.encode("utf-16-be"),
        {"encoding": "utf-16-le"},
        2,
        3,
    ),
    "JSON lines in the other byte order": ("jsonl", _JSON.encode("utf-16-le"), {"encoding": "utf-16-be"}, 0, 1),
    "a later part of JSON lines in the other byte order": (
        "jsonl",
        _JSON.encode("utf-16-le") + '{"id":3}\n{"id":4}\n'.encode("utf-16-be"),
        {"encoding": "utf-16-le"},
        2,
        3,
    ),
}


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("destination", ["quarantine", "discard"])
@pytest.mark.parametrize("case", list(_LAST_RECORDS))
def test_a_refused_last_record_that_hides_a_line_end_is_a_stop(tmp_path: Path, plugin: str, destination: str, case: str) -> None:
    file_format, data, options, good, line = _LAST_RECORDS[case]
    source = _read(tmp_path, plugin, data, file_format, destination=destination, **options)

    rows, reason = rows_and_reason(source.rows())

    # One record gives one refusal, and that one says both why it was refused and why it was the last.
    assert [row.is_quarantined for row in rows] == [False] * good + [True] * (destination == "quarantine")
    assert reason.startswith(_NO_LINE_END.format(line=line))
    assert f"the encoding setting ({options['encoding']}) may not fit the file. That record was refused: " in reason
    assert source.errors == [reason]
    assert [row.source_row_index for row in rows] == list(range(len(rows)))


@pytest.mark.parametrize("plugin", PLUGINS)
def test_a_last_record_that_the_schema_refuses_and_hides_a_line_end_is_a_stop(tmp_path: Path, plugin: str) -> None:
    """One field fits one column, so only the schema tells that this is no record."""
    data = "id\n1\n".encode("utf-16-le") + "2\n3\n".encode("utf-16-be")
    schema = {"mode": "fixed", "fields": ["id: int"]}

    rows, reason = rows_and_reason(_read(tmp_path, plugin, data, encoding="utf-16-le", schema=schema).rows())

    assert [row.is_quarantined for row in rows] == [False, True]
    assert reason.startswith(_NO_LINE_END.format(line=3))
    assert rows[-1].quarantine_error == reason


@pytest.mark.parametrize("plugin", PLUGINS)
def test_a_last_json_line_that_the_schema_refuses_and_hides_a_line_end_is_a_stop(tmp_path: Path, plugin: str) -> None:
    """It is valid JSON: the misread part stands inside a text."""
    data = '{"id":1}\n{"id":"'.encode("utf-16-le") + "2\n3\n".encode("utf-16-be") + '"}'.encode("utf-16-le")
    schema = {"mode": "fixed", "fields": ["id: int"]}

    rows, reason = rows_and_reason(_read(tmp_path, plugin, data, "jsonl", encoding="utf-16-le", schema=schema).rows())

    assert [row.is_quarantined for row in rows] == [False, True]
    assert reason.startswith(_NO_LINE_END.format(line=2))


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize(
    ("lines", "fault"),
    [
        ('{"Secret Customer":1,"secret_customer":2,"\u4e0a":3}', "it is no object with usable field names"),
        ('{"secret_customer":1}\n{"secret_customer":"\u4e0a"}', "its fields or their types do not fit the rows before it"),
        (
            '{"id":"a"}\n{"id":"\u4e0a",' + ",".join(f'"secret_{number}":1' for number in range(1_024)) + "}",
            "its fields or their types do not fit the rows before it",
        ),
    ],
    ids=["two spellings of one name", "another type than before", "more fields than a contract can hold"],
)
def test_the_field_names_of_a_refused_last_json_line_stay_out_of_the_reason(tmp_path: Path, plugin: str, lines: str, fault: str) -> None:
    _, reason = rows_and_reason(_read(tmp_path, plugin, lines.encode("utf-16-le"), "jsonl", encoding="utf-16-le").rows())

    assert reason.endswith(fault)
    assert "secret" not in reason.lower()


@pytest.mark.parametrize("plugin", PLUGINS)
def test_a_last_record_that_the_contract_refuses_and_hides_a_line_end_is_a_stop(tmp_path: Path, plugin: str) -> None:
    schema = {"mode": "observed", "guaranteed_fields": ["other"]}

    rows, reason = rows_and_reason(
        _read(tmp_path, plugin, "id,name\n1,\u4e0a".encode("utf-16-le"), encoding="utf-16-le", schema=schema).rows()
    )

    assert [row.is_quarantined for row in rows] == [True]
    assert reason.startswith(_NO_LINE_END.format(line=2))
    assert reason.endswith("its fields or their types do not fit the rows before it")


@pytest.mark.parametrize("limit_first", [True, False])
def test_an_s3_json_line_over_the_limit_that_hides_a_line_end_is_a_stop(tmp_path: Path, limit_first: bool) -> None:
    line, padding = '{"id":1}\n{"id":2}', "x" * 100
    text = padding + line if limit_first else line + padding

    rows, reason = rows_and_reason(
        _read(tmp_path, "aws_s3", text.encode("utf-16-le"), "jsonl", encoding="utf-16-be", max_record_chars=40).rows()
    )

    assert [row.is_quarantined for row in rows] == [True]
    assert reason.startswith(_NO_LINE_END.format(line=1))


_WHOLE: dict[str, tuple[str, str, str]] = {
    "a refused last record without such a byte": ("csv", _CSV + "3,c,x", "utf-16-le"),
    "such a character with a line end after it": ("csv", _CSV + "3,\u4e0a,x\n", "utf-16-le"),
    "such a character in UTF-8": ("csv", _CSV + "3,\u4e0a,x", "utf-8"),
    "such a character in an earlier refused record": ("csv", "id,name\n3,\u4e0a,x\n1,a\n2,b", "utf-16-le"),
    "a refused last JSON line without such a byte": ("jsonl", _JSON + "{", "utf-16-le"),
    "such a character in a JSON line with a line end": ("jsonl", _JSON + "{\u4e0a\n", "utf-16-le"),
    "such a character in a JSON line in UTF-8": ("jsonl", _JSON + "{\u4e0a", "utf-8"),
}


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize("case", list(_WHOLE))
def test_a_refused_record_costs_itself(tmp_path: Path, plugin: str, case: str) -> None:
    file_format, content, encoding = _WHOLE[case]

    rows = list(_read(tmp_path, plugin, content.encode(encoding), file_format, encoding=encoding).rows())

    assert sorted(row.is_quarantined for row in rows) == [False, False, True]


@pytest.mark.parametrize("plugin", PLUGINS)
@pytest.mark.parametrize(("file_format", "last"), [("csv", "3,\u4e0a"), ("jsonl", '{"id":3,"name":"\u4e0a"}')])
def test_a_good_last_record_with_such_a_character_is_good(tmp_path: Path, plugin: str, file_format: str, last: str) -> None:
    content = (_CSV if file_format == "csv" else _JSON) + last

    rows = list(_read(tmp_path, plugin, content.encode("utf-16-le"), file_format, encoding="utf-16-le").rows())

    assert [row.is_quarantined for row in rows] == [False, False, False]
