"""When a file shows that the JSON format its source will use cannot read it, and when it does not.

``test_a_given_json_format_against_its_run.py`` runs the same files.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from elspeth.plugins.sources.json_source import JSONSourceConfig
from elspeth.web.composer.source_rebind_fit import DamagedDocument, json_format_misfit

_SAMPLE = 8 * 1024
_ROWS = [{"id": number, "name": f"row {number}"} for number in range(600)]
_LINES = "".join(json.dumps(row) + "\n" for row in _ROWS).encode()
_WRAPPED = ("[\n" + ",\n".join(json.dumps(row) for row in _ROWS) + "\n]\n").encode()
_PRETTY = json.dumps(_ROWS, indent=2).encode()
_ONE_LINE = json.dumps(_ROWS).encode()
_NESTED = ("[" + ",\n".join(f'{{"id": {number}, "parts": [\n{{"id": "part"}}\n]}}' for number in range(600)) + "]").encode()
_LONG_RECORD = json.dumps({"id": 0, "note": "x" * _SAMPLE}).encode()
_LONG_LIST = b"[" + _LONG_RECORD + b", " + _LONG_RECORD + b"]"
_OBJECT = b'{"rows": [{"id": 1}, {"id": 2}]}\n'
_DOCUMENT_OF_ONE_SAMPLE = b'[\n{"id": 1}\n]'.ljust(_SAMPLE)
_LINES_OF_ONE_SAMPLE = _LINES[: _LINES.rindex(b"\n", 0, _SAMPLE) + 1].ljust(_SAMPLE)
_OBJECT_WRAPPED = b'{"rows": [\n{"id": 1},\n{"id": 2}\n]}\n'


_FITTING = {None: None, "not_one_document": "jsonl", "one_document": "json"}


def _misfit(content: bytes, given: str | None, **options: Any) -> str | DamagedDocument | None:
    config = JSONSourceConfig.from_dict(
        {"path": "orders.json", "format": given, "schema": {"mode": "observed"}, "on_validation_failure": "discard", **options}
    )
    return json_format_misfit(config, content)


def _fitting(content: bytes, given: str | None, **options: Any) -> str | None:
    misfit = _misfit(content, given, **options)
    assert type(misfit) is not DamagedDocument
    return _FITTING[misfit]


@pytest.mark.parametrize(
    ("content", "given", "options", "fitting"),
    [
        pytest.param(_LINES, "json", {}, "jsonl", id="long-lines"),
        pytest.param(_LINES[:200].rsplit(b"\n", 1)[0], "json", {}, "jsonl", id="whole-lines"),
        pytest.param(b"\xef\xbb\xbf" + _LINES, "json", {}, "jsonl", id="lines-with-a-byte-order-mark"),
        pytest.param(_LINES.replace(b"\n", b"\r"), "json", {}, "jsonl", id="lines-with-carriage-returns"),
        pytest.param(b"\n \n" + _LINES, "json", {}, "jsonl", id="lines-after-blank-ones"),
        pytest.param(_LONG_RECORD + b"\n" + _LINES, "json", {}, "jsonl", id="first-record-longer-than-the-sample"),
        pytest.param(b'{"id": 1}\n{"id": 2}\nno json\n', "json", {}, "jsonl", id="two-lines-before-a-damaged-one"),
        pytest.param(b'{"id": 1\n' + _LINES, "json", {}, "jsonl", id="lines-after-a-damaged-one"),
        pytest.param(b"no json\n" * 19 + b'{"id": 1}\n', "json", {}, "jsonl", id="a-record-on-the-twentieth-line"),
        pytest.param(b"\n" * 40 + b'no json\n{"id": 1}\n', "json", {}, "jsonl", id="blank-lines-do-not-count"),
        pytest.param(b"null\n" + _LINES, "json", {}, "jsonl", id="lines-after-null"),
        pytest.param(b"7\n" + _LINES, "json", {}, "jsonl", id="lines-after-a-number"),
        pytest.param(b'[{"id": 0}]\n' + _LINES, "json", {}, "jsonl", id="lines-after-one-that-is-a-document"),
        pytest.param(b'{"id": 1}\n{"id": NaN}\n', "json", {}, "jsonl", id="one-valid-line-of-two"),
        pytest.param('{"id": "é"}\n{"id": "ü"}\n'.encode("latin-1"), "json", {"encoding": "latin-1"}, "jsonl", id="lines-in-latin-1"),
        pytest.param(b'{"id": "\xe9"}\n{"id": 2}\n', "json", {}, "jsonl", id="lines-with-a-byte-that-is-no-utf-8"),
        pytest.param(_OBJECT + _OBJECT, "json", {"data_key": "rows"}, "jsonl", id="lines-with-the-data-key"),
        pytest.param(_LINES.decode().encode("utf-16"), "json", {"encoding": "utf-16"}, "jsonl", id="lines-in-utf-16"),
        pytest.param(_WRAPPED, "jsonl", {}, "json", id="long-document-one-record-to-a-line"),
        pytest.param(b'[\n{"id": 1},\n{"id": 2}\n]\n', "jsonl", {}, "json", id="document-whose-last-record-reads-as-a-line"),
        pytest.param(b"[" + _WRAPPED[2:], "jsonl", {}, "json", id="long-document-with-its-first-record-after-the-bracket"),
        pytest.param(_ONE_LINE, "jsonl", {}, "json", id="long-document-on-one-line"),
        pytest.param(_PRETTY, "jsonl", {}, "json", id="long-document-over-many-lines"),
        pytest.param(_NESTED, "jsonl", {}, "json", id="long-document-with-objects-alone-on-their-lines"),
        pytest.param(b"\n \n" + _NESTED, "jsonl", {}, "json", id="long-document-after-blank-lines"),
        pytest.param(b"\xef\xbb\xbf" + _NESTED, "jsonl", {}, "json", id="long-document-with-a-byte-order-mark"),
        pytest.param(_NESTED.replace(b"\n", b"\r"), "jsonl", {}, "json", id="long-document-with-carriage-returns"),
        pytest.param(_NESTED.decode().encode("utf-16"), "jsonl", {"encoding": "utf-16"}, "json", id="long-document-in-utf-16"),
        pytest.param(b'[{"id": 1}, ' + _LONG_RECORD + b',\n{"id": 2}]', "jsonl", {}, "json", id="document-whose-first-line-is-long"),
        pytest.param('[\n{"id": "é"}\n]'.encode("cp1252"), "jsonl", {"encoding": "cp1252"}, "json", id="document-in-cp1252"),
        pytest.param(_DOCUMENT_OF_ONE_SAMPLE, "jsonl", {}, "json", id="document-as-long-as-the-sample"),
        pytest.param(b'\xef\xbb\xbf[{"id": 1}]', "jsonl", {}, "json", id="document-on-one-line-with-a-byte-order-mark"),
        pytest.param('\ufeff[{"id": 1}]'.encode("utf-16-be"), "jsonl", {"encoding": "utf-16-be"}, "json", id="marked-explicit-order"),
    ],
)
def test_the_other_format_is_named_when_the_given_one_cannot_read_the_file(
    content: bytes, given: str, options: dict[str, Any], fitting: str
) -> None:
    assert _fitting(content, given, **options) == fitting
    assert _fitting(content, fitting, **{key: value for key, value in options.items() if key != "data_key"}) is None


@pytest.mark.parametrize(
    ("content", "given", "options"),
    [
        pytest.param(b"", "json", {}, id="empty-json"),
        pytest.param(b"", "jsonl", {}, id="empty-jsonl"),
        pytest.param(b"\n \n", "jsonl", {}, id="blank"),
        pytest.param(b"no json\nat all\n", "json", {}, id="neither-json"),
        pytest.param(b"no json\nat all\n", "jsonl", {}, id="neither-jsonl"),
        pytest.param(_ONE_LINE, "json", {}, id="first-line-longer-than-the-sample-json"),
        pytest.param(b"no json\n" * 20 + b'{"id": 1}\n', "json", {}, id="a-record-after-the-twentieth-line"),
        pytest.param(b'{"id": 1\n', "json", {}, id="one-damaged-object"),
        pytest.param(b'{"id": 1}\n{"id": 2}\n', "json", {"encoding": "utf-16"}, id="lines-in-another-encoding"),
        pytest.param(b'[\n{"id": "\xe9"}\n]\n', "jsonl", {}, id="document-with-a-byte-that-is-no-utf-8"),
        pytest.param(b"1\n2\n3\n", "json", {}, id="lines-of-numbers"),
        pytest.param(b'"a"\n"b"\n', "json", {}, id="lines-of-strings"),
        pytest.param(b'[{"id": 1}]\n[{"id": 2}]\n', "json", {}, id="lines-of-lists"),
        pytest.param(_WRAPPED, "json", {}, id="document-one-record-to-a-line"),
        pytest.param(_NESTED, "json", {}, id="document-with-objects-alone-on-their-lines"),
        pytest.param(b'{"rows": [\n{"id": 1}\n]}\n', "json", {"data_key": "rows"}, id="document-with-its-data-key-and-an-object-alone"),
        pytest.param(b"[]\n", "json", {}, id="empty-list-json"),
        pytest.param(b"[]\n", "jsonl", {}, id="empty-list-jsonl"),
        pytest.param(b'[{"id": 1}, {"id": 2}\n' + _LINES, "jsonl", {}, id="lines-after-a-broken-list"),
        pytest.param(b'[{"id": 1},\n{"id": 2}\n{"id": 3}\n', "jsonl", {}, id="document-that-is-damaged"),
        pytest.param(b"[\n1,\n2\n]\n", "jsonl", {}, id="document-without-a-record"),
        pytest.param(b'[\n{"id": NaN}\n]\n', "jsonl", {}, id="document-that-json-does-not-read"),
        pytest.param(_OBJECT, "json", {"data_key": "rows"}, id="one-line-document-with-its-data-key"),
        pytest.param(_OBJECT, "jsonl", {}, id="one-line-object-as-a-line"),
        pytest.param(_OBJECT_WRAPPED, "json", {"data_key": "rows"}, id="document-with-its-data-key"),
        pytest.param(b'[1, 2]\n{"id": 1}\n', "jsonl", {}, id="lines-with-a-first-one-that-is-no-record"),
        pytest.param(b'[{"id": 0}]\n' + _LINES, "jsonl", {}, id="long-lines-after-one-that-is-a-document"),
        pytest.param(b'\n[{"id": 0}]\n' + _LINES, "jsonl", {}, id="long-lines-after-a-blank-one-and-one-that-is-a-document"),
        pytest.param(b'[{"id": 0}]\n' * 1000, "jsonl", {}, id="long-lines-that-are-each-a-document"),
        pytest.param(b'[{"id": 1}, ' + _LONG_LIST[1:] + b"\n" + _LINES, "jsonl", {}, id="lines-after-a-document-longer-than-the-sample"),
        pytest.param(_LINES_OF_ONE_SAMPLE, "jsonl", {}, id="lines-as-long-as-the-sample"),
        pytest.param(b'{"id": NaN}\n{"id": NaN}\n', "json", {}, id="lines-without-a-valid-record"),
    ],
)
def test_the_format_stands_when_the_file_does_not_prove_that_the_other_one_fits(
    content: bytes, given: str, options: dict[str, Any]
) -> None:
    assert _misfit(content, given, **options) is None


def _list_of(count: int, *, end: str = "\n]\n") -> str:
    return "[\n" + ",\n".join(json.dumps(row) for row in _ROWS[:count]) + end


@pytest.mark.parametrize(
    ("content", "fault"),
    [
        pytest.param(_list_of(50).replace('"row 9"},', '"row 9"}'), "has a mistake at line 12, column 1", id="missing-comma"),
        pytest.param(
            "[" + _list_of(50)[2:].replace('"row 9"},', '"row 9"}'),
            "has a mistake at line 11, column 1",
            id="missing-comma-no-line-for-the-bracket",
        ),
        pytest.param('{"rows": ' + _list_of(5), "has a mistake at line 8, column 1", id="wrapped-list-not-closed"),
        pytest.param(_list_of(5, end="\n"), "has a mistake at line 7, column 1", id="cut-after-a-record"),
        pytest.param(_list_of(5).replace('"id": 3', '"id": NaN'), "holds NaN or Infinity, which JSON does not allow", id="nan"),
        pytest.param(_list_of(5).replace("row 3", "row \u00e9"), "holds bytes that are not text in its encoding", id="wrong-encoding"),
        pytest.param(_list_of(5) + "\0", "has a mistake at line 8, column 1", id="something-behind-the-list"),
        # Python stops at the end of the C stack, whose size the machine decides.
        # 100,000 levels need about 8 MB and fit into the stack of a hosted runner.
        pytest.param(
            _list_of(5).replace('"row 3"', "[" * 1_000_000), "is nested too deeply or holds too long a number", id="nested-too-deeply"
        ),
    ],
)
def test_a_document_with_a_mistake_is_not_sent_to_json_lines(content: str, fault: str) -> None:
    assert _misfit(content.encode("latin-1"), "json") == DamagedDocument(fault)
    assert _misfit(content.encode("latin-1"), "json", data_key="rows") == DamagedDocument(fault)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(_list_of(50).replace('"id": 3,', '"id": NaN,'), id="nan"),
        pytest.param(_list_of(50, end="\n"), id="cut-after-a-record"),
        pytest.param(_list_of(50)[:-10], id="cut-inside-a-record"),
    ],
)
def test_a_damaged_document_without_a_record_alone_on_a_line_keeps_its_format(content: str) -> None:
    """Nothing in it looks like JSON Lines; the run says that the file is no JSON document."""
    assert _misfit(content.encode(), "json") is None


@pytest.mark.parametrize(
    "first",
    [
        "{",
        '{"id": 0',
        '{"id": 0,',
        '{"id":',
        '{"id": 0, "name": "ro',
        '{"id": NaN, "name": 1',
        '{"id": 0, "parts": [',
        '[{"id": 0}, {"id": 1}',
        "[",
    ],
)
def test_json_lines_behind_a_damaged_first_line_are_sent_to_json_lines(first: str) -> None:
    misfit = _misfit(first.encode() + b"\n" + _LINES, "json")
    assert misfit == ("not_one_document" if first != "[" else DamagedDocument("has a mistake at line 3, column 1"))


@pytest.mark.parametrize(
    ("content", "misfit"),
    [
        pytest.param(b'{"id": 1}\n', "one_object_line", id="one-record"),
        pytest.param(b'{"id": 1}', "one_object_line", id="one-record-without-a-line-end"),
        pytest.param(_OBJECT, "one_object_line", id="wrapped-list-on-one-line"),
        pytest.param(_OBJECT_WRAPPED, "one_object", id="wrapped-list"),
        pytest.param(b'{\n"rows": [\n{"id": 1}\n]}\n', "one_object", id="wrapped-list-with-a-record-alone-on-its-line"),
        pytest.param(_OBJECT_WRAPPED.replace(b"\n", b"\r"), "one_object", id="wrapped-list-with-carriage-returns"),
        pytest.param(json.dumps(_ROWS[0], indent=2).encode(), "one_object", id="one-record-over-many-lines"),
    ],
)
def test_one_object_gives_no_row_as_a_document_without_a_data_key(content: bytes, misfit: str) -> None:
    assert _misfit(content, "json") == misfit
    assert _misfit(content, "json", data_key="rows") is None


@pytest.mark.parametrize(
    ("content", "path", "fitting"),
    [
        (_LINES, "orders.json", "jsonl"),
        (_LINES, "orders.jsonl", None),
        (_WRAPPED, "orders.json", None),
        (_WRAPPED, "orders.jsonl", "json"),
    ],
)
def test_without_a_format_the_file_name_decides_what_is_checked(content: bytes, path: str, fitting: str | None) -> None:
    assert _fitting(content, None, path=path) == fitting
