"""A pipe gives its bytes once. A file source reads all of them, also the first ones."""

import os
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts import SourceRow
from elspeth.plugins.infrastructure.base import BaseSource
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.sources.json_source import JSONSource
from elspeth.plugins.sources.text_source import TextSource
from tests.fixtures.factories import make_source_context

_ROWS = [{"id": 1}, {"id": 2}, {"id": 3}]
_CASES: dict[str, tuple[type[BaseSource], dict[str, Any], str, list[dict[str, Any]]]] = {
    "jsonl": (JSONSource, {"format": "jsonl"}, '{"id":1}\n{"id":2}\n{"id":3}\n', _ROWS),
    "json": (JSONSource, {"format": "json"}, '[{"id":1},{"id":2},{"id":3}]', _ROWS),
    "text": (TextSource, {"column": "line"}, "one\ntwo\nthree\n", [{"line": "one"}, {"line": "two"}, {"line": "three"}]),
    "csv": (CSVSource, {}, "id\n1\n2\n3\n", [{"id": "1"}, {"id": "2"}, {"id": "3"}]),
}


def _read(path: str, kind: str, encoding: str) -> list[SourceRow]:
    plugin, extra, _text, _rows = _CASES[kind]
    source = plugin({"path": path, "schema": {"mode": "observed"}, "on_validation_failure": "bad", "encoding": encoding, **extra})
    try:
        return list(source.load(make_source_context(plugin_name=source.name)))
    finally:
        source.close()


def _read_pipe(content: bytes, kind: str, encoding: str) -> list[SourceRow]:
    reader, writer = os.pipe()
    try:
        os.write(writer, content)
        os.close(writer)
        return _read(f"/dev/fd/{reader}", kind, encoding)
    finally:
        os.close(reader)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("kind", list(_CASES))
def test_every_row_of_a_pipe_is_read(kind: str, encoding: str) -> None:
    _plugin, _extra, text, expected = _CASES[kind]

    rows = _read_pipe(text.encode(encoding), kind, encoding)

    assert [row.row for row in rows] == expected
    assert not any(row.is_quarantined for row in rows)


@pytest.mark.parametrize("kind", ["jsonl", "text"])
def test_a_refused_first_line_is_kept_as_from_a_file(tmp_path: Path, kind: str) -> None:
    """The byte order mark belongs to the first line, and it decides the byte order of the kept bytes."""
    content = b"\xfe\xff" + "a".encode("utf-16-be") + b"\xd8\x00" + '\n"two"\n'.encode("utf-16-be")
    file = tmp_path / "in.dat"
    file.write_bytes(content)

    piped, filed = _read_pipe(content, kind, "utf-16"), _read(str(file), kind, "utf-16")

    assert piped[0].is_quarantined
    assert piped[0].row["__raw_bytes_hex__"] == filed[0].row["__raw_bytes_hex__"] == "feff0061d800000a"
