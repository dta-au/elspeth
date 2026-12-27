"""A JSON format is refused only when a run with it loses records that a run with the other one delivers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from elspeth.contracts.literal_values import literal_values
from elspeth.plugins.sources.json_source import JSONSourceConfig
from elspeth.web.composer.source_rebind_fit import DamagedDocument, JsonFormatMisfit, json_format_misfit
from elspeth.web.composer.tools.sources import _JSON_MISFIT_TEXTS
from tests.helpers.source_check_run import validate_and_run

_LINES = b'{"id":1}\n{"id":2}\n'
_DOCUMENT = b'[{"id":1},\n{"id":2}]'
_WRAPPED = b'[\n{"id":1},\n{"id":2}\n]\n'
_ONE_LINE = b'[{"id":1},{"id":2}]'
_MISSING_COMMA = b'[\n{"id":1},\n{"id":2}\n{"id":3},\n{"id":4}\n]\n'
_SAMPLE = 8 * 1024
_IDS = [str(number) for number in range(1, 61)]
_RECORDS = [json.dumps({"id": number, "note": "x" * 320}).encode() for number in range(1, 61)]
_LONG = b",\n".join(_RECORDS)
_NESTED = b",\n".join(b'{"id":%d,"note":"%s","parts":[\n{"id":"part %d"}\n]}' % (number, b"x" * 320, number) for number in range(1, 61))
_PARTS = [f"part {number}" for number in range(1, 61)]
_LONG_RECORD = json.dumps({"id": 0, "note": "x" * _SAMPLE}).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "given", "delivered", "misfit"),
    [
        pytest.param(_LINES, "json", [], "not_one_document", id="lines-as-a-document"),
        pytest.param(_DOCUMENT, "jsonl", [], "one_document", id="document-as-lines"),
        pytest.param(_ONE_LINE, "jsonl", [], "one_document", id="one-line-document-as-lines"),
        pytest.param(_WRAPPED, "jsonl", ["2"], "one_document", id="document-of-which-lines-read-the-last-record"),
        pytest.param(b"[\n" + _LONG + b"\n]\n", "jsonl", ["60"], "one_document", id="long-document-one-record-to-a-line"),
        pytest.param(b"[" + _LONG + b"]", "jsonl", [], "one_document", id="long-document-with-its-first-record-after-the-bracket"),
        pytest.param(b"[" + b",".join(_RECORDS) + b"]", "jsonl", [], "one_document", id="long-document-on-one-line"),
        pytest.param(b"[" + _NESTED + b"]", "jsonl", _PARTS, "one_document", id="long-document-with-objects-alone-on-their-lines"),
        pytest.param(b"[" + _NESTED + b"]", "json", _IDS, None, id="long-document-with-objects-alone-on-their-lines-as-a-document"),
        pytest.param(b'[{"id":1},' + _LONG_RECORD + b',\n{"id":2}]', "jsonl", [], "one_document", id="document-whose-first-line-is-long"),
        pytest.param(b'[{"id":0},' + _LONG_RECORD + b"]\n" + _LINES, "jsonl", ["1", "2"], None, id="lines-after-a-long-document"),
        pytest.param(b'\n[{"id":0}]\n' + b"\n".join(_RECORDS), "jsonl", _IDS, None, id="long-lines-after-a-blank-one-and-a-document"),
        pytest.param(b'[{"id":0}, {"id":0}\n' + b"\n".join(_RECORDS), "jsonl", _IDS, None, id="long-lines-after-a-broken-list"),
        pytest.param(_LONG_RECORD + b"\n" + _LINES, "json", [], "not_one_document", id="lines-with-a-long-first-record-as-a-document"),
        pytest.param(b'{"id":1\n{"id":2}\n', "json", [], "not_one_document", id="lines-after-a-damaged-one-as-a-document"),
        pytest.param(b'{"id":1\n{"id":2}\n', "jsonl", ["2"], None, id="lines-after-a-damaged-one"),
        pytest.param(b"null\n" + _LINES, "json", [], "not_one_document", id="lines-after-null-as-a-document"),
        pytest.param(_MISSING_COMMA, "json", [], DamagedDocument("has a mistake at line 4, column 1"), id="document-without-one-comma"),
        pytest.param(_MISSING_COMMA, "jsonl", ["2", "4"], None, id="document-without-one-comma-as-lines"),
        pytest.param(b'{"id":1}\n', "json", [], "one_object_line", id="one-record-as-a-document"),
        pytest.param(b'{"id":1}\n', "jsonl", ["1"], None, id="one-record"),
        pytest.param(b'{"rows":[\n{"id":1}\n]}\n', "json", [], "one_object", id="wrapped-list-without-its-data-key"),
        pytest.param(b"[" + _LONG + b"]", "json", _IDS, None, id="long-document"),
        pytest.param(b"\n".join(_RECORDS), "jsonl", _IDS, None, id="long-lines"),
        pytest.param(_LINES, "jsonl", ["1", "2"], None, id="lines"),
        pytest.param(_DOCUMENT, "json", ["1", "2"], None, id="document"),
        pytest.param(b"\xef\xbb\xbf" + _LINES, "jsonl", ["1", "2"], None, id="lines-with-a-byte-order-mark"),
        pytest.param(b"\xef\xbb\xbf" + _LINES, "json", [], "not_one_document", id="lines-with-a-byte-order-mark-as-a-document"),
    ],
)
async def test_the_refused_format_loses_records_in_its_run(
    tmp_path: Path, content: bytes, given: str, delivered: list[str], misfit: str | DamagedDocument | None
) -> None:
    config = JSONSourceConfig.from_dict(
        {"path": "orders.json", "format": given, "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    )
    assert json_format_misfit(config, content) == misfit

    outcome = await validate_and_run(
        tmp_path, content, plugin="json", filename="orders.json", mime_type="application/json", options={"format": given}
    )
    assert outcome.validation["is_valid"] is True
    assert outcome.values("rows", "id") == delivered


def test_each_json_misfit_has_a_text() -> None:
    assert set(_JSON_MISFIT_TEXTS) == set(literal_values(JsonFormatMisfit))
