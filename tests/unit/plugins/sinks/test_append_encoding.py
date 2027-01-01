"""A new record must decode the same way at the end of the existing output."""

import codecs
import json
from pathlib import Path

import pytest

from elspeth.plugins.infrastructure.text_decoding import AppendBoundaryError
from elspeth.plugins.sinks.csv_sink import CSVSink, _widened_records
from elspeth.plugins.sinks.json_sink import JSONSink
from tests.fixtures.base_classes import inject_write_failure
from tests.unit.plugins.sinks.test_csv_sink_fallback_columns import _fallback
from tests.unit.plugins.sinks.test_local_file_sink_effects import _CTX, _prepare

_WIDE = [
    ("utf-16-le", b""),
    ("utf-16-be", b""),
    ("utf-16", codecs.BOM_UTF16_LE),
    ("utf-16", codecs.BOM_UTF16_BE),
    ("utf-32-le", b""),
    ("utf-32-be", b""),
    ("utf-32", codecs.BOM_UTF32_LE),
    ("utf-32", codecs.BOM_UTF32_BE),
]


def _write_original(path: Path, encoding: str, mark: bytes, name: str) -> tuple[CSVSink | JSONSink, bytes]:
    # A mark-only target lets the sink write either byte order on any host.
    if mark:
        path.write_bytes(mark)
    config = {"path": str(path), "mode": "append", "schema": {"mode": "observed"}, "encoding": encoding}
    sink = inject_write_failure(JSONSink(config) if path.suffix == ".jsonl" else CSVSink(config))
    sink.commit_effect(_prepare(sink, effect_id="1" * 64, rows=[{"id": 0, "name": name}]), _CTX)
    original = path.read_bytes()
    assert original.startswith(mark)
    return sink, original


def _refuse_cut(sink: CSVSink | JSONSink, path: Path, cut: bytes, *, widen: bool) -> None:
    path.write_bytes(cut)
    before = set(path.parent.iterdir())
    with pytest.raises(ValueError) as exc:
        _prepare(sink, effect_id="2" * 64, rows=[_fallback(id=1, name="new") if widen else {"id": 1, "name": "new"}], fallback=widen)
    kind = "JSONL" if path.suffix == ".jsonl" else "CSV"
    assert str(exc.value) == (
        f"Existing {kind} output {_CTX.sink_node_id} is incompatible: the file ends in the middle of a character. "
        "Restore the complete file and resume the same run with unchanged settings."
    )
    assert path.read_bytes() == cut
    assert set(path.parent.iterdir()) == before


@pytest.mark.parametrize("widen", [False, True], ids=["copy", "widen"])
@pytest.mark.parametrize(
    "encoding,mark,remove",
    [
        *((encoding, mark, 1) for encoding, mark in _WIDE),
        ("utf-8", b"", 3),  # inside 雪
        ("utf-7", b"", 3),  # inside the shifted text
        ("hz", b"", 4),  # complete character, still shifted
        ("iso2022_jp", b"", 6),  # first byte of a two-byte character
        ("latin-1", b"", 0),
    ],
)
def test_csv_append_at_character_boundary(tmp_path: Path, encoding: str, mark: bytes, remove: int, widen: bool) -> None:
    path = tmp_path / "out.csv"
    name = "é" if encoding == "latin-1" else "雪"
    sink, original = _write_original(path, encoding, mark, name)
    assert original.decode(encoding) == f"id,name\r\n0,{name}\r\n"
    if remove:
        _refuse_cut(sink, path, original[:-remove], widen=widen)
        path.write_bytes(original)
    row: dict[str, object] = _fallback(id=1, name="new") if widen else {"id": 1, "name": "new"}
    sink.commit_effect(_prepare(sink, effect_id="2" * 64, rows=[row], fallback=widen), _CTX)
    if widen:
        assert path.read_bytes().decode(encoding) == (
            f"id,name,__diversion_reason,__diverted_from,__diversion_timestamp\r\n0,{name},,,\r\n1,new,r,out,t\r\n"
        )
    else:
        assert path.read_bytes().startswith(original)
        assert path.read_bytes().decode(encoding) == f"id,name\r\n0,{name}\r\n1,new\r\n"


@pytest.mark.parametrize("encoding,mark", [*_WIDE, *((codec, b"") for codec in ("utf-8", "utf-7", "hz", "iso2022_jp", "latin-1"))])
def test_jsonl_append_at_character_boundary(tmp_path: Path, encoding: str, mark: bytes) -> None:
    path = tmp_path / "out.jsonl"
    sink, original = _write_original(path, encoding, mark, "雪~")
    # JSON escapes non-ASCII characters. The backslash shifts UTF-7 and the tilde doubles in HZ.
    if (encoding, mark) in _WIDE:
        _refuse_cut(sink, path, original[:-1], widen=False)
    elif encoding == "utf-7":
        _refuse_cut(sink, path, original[: original.index(b"+AFw") + 2], widen=False)
    elif encoding == "hz":
        _refuse_cut(sink, path, original[: original.index(b"~~") + 1], widen=False)
    else:
        path.write_bytes(original[:-1])
        with pytest.raises(ValueError, match="LF record boundary"):
            _prepare(sink, effect_id="2" * 64, rows=[{"id": 1}])
        assert path.read_bytes() == original[:-1]
    path.write_bytes(original)
    sink.commit_effect(_prepare(sink, effect_id="2" * 64, rows=[{"id": 1}]), _CTX)
    assert path.read_bytes().startswith(original)
    assert [json.loads(line) for line in path.read_bytes().decode(encoding).splitlines()] == [{"id": 0, "name": "雪~"}, {"id": 1}]


@pytest.mark.parametrize("before", [0, 65536])
def test_csv_append_preserves_damage_in_middle(tmp_path: Path, before: int) -> None:
    path = tmp_path / "out.csv"
    sink, original = _write_original(path, "utf-8", b"", "a" * before + "雪z")
    damaged = original.replace("雪".encode(), b"\xff")
    assert damaged != original
    path.write_bytes(damaged)
    sink.commit_effect(_prepare(sink, effect_id="2" * 64, rows=[{"id": 1, "name": "new"}]), _CTX)
    assert path.read_bytes() == damaged + b"1,new\r\n"


@pytest.mark.parametrize("encoding,damage", [("gb18030", b"\x81\x30"), ("euc_jp", b"\x8f"), ("cp932", b"\x81")])
def test_widen_keeps_damage_before_last_byte_of_block(tmp_path: Path, encoding: str, damage: bytes) -> None:
    path = tmp_path / "out.csv"
    sink, original = _write_original(path, encoding, b"", "雪")
    assert isinstance(sink, CSVSink)
    header, body = original.split(b"\r\n", 1)
    prefix = original.removesuffix(b"\r\n")
    damaged = prefix.ljust(65535 - len(damage), b"x") + damage + b"\n"
    assert len(damaged) == 65536
    with pytest.raises(UnicodeDecodeError):
        damaged.decode(encoding)
    path.write_bytes(damaged + body)
    sink.route_can_widen = True
    assert sink.validate_output_target(fresh=True).valid
    sink.commit_effect(_prepare(sink, effect_id="2" * 64, rows=[_fallback(id=1, name="new")], fallback=True), _CTX)
    assert path.read_bytes() == (
        header
        + b",__diversion_reason,__diverted_from,__diversion_timestamp\r\n"
        + damaged[len(header) + 2 : -1]
        + b",,,\n"
        + body[:-2]
        + b",,,\r\n1,new,r,out,t\r\n"
    )


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "cp1252"])
def test_widen_keeps_quoted_cell_bytes(tmp_path: Path, encoding: str) -> None:
    path = tmp_path / "out.csv"
    sink, original = _write_original(path, encoding, b"", 'café,\n"€"')
    assert original == 'id,name\r\n0,"café,\n""€"""\r\n'.encode(encoding)
    sink.commit_effect(_prepare(sink, effect_id="2" * 64, rows=[_fallback(id=1, name="new")], fallback=True), _CTX)
    assert path.read_bytes() == (
        'id,name,__diversion_reason,__diverted_from,__diversion_timestamp\r\n0,"café,\n""€""",,,\r\n1,new,r,out,t\r\n'
    ).encode(encoding)


def test_widen_reports_a_codec_error_on_the_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    _, original = _write_original(path, "utf-16", codecs.BOM_UTF16_BE, "雪")
    path.write_bytes(original.removeprefix(codecs.BOM_UTF16_BE))
    with pytest.raises(AppendBoundaryError) as exc:
        list(_widened_records(path, encoding="utf-16", delimiter=",", added=("extra",), sink_node_id=_CTX.sink_node_id))
    assert exc.value.reason == "the file holds damaged characters and cannot get further columns"
    assert str(exc.value) == (
        f"Existing CSV output {_CTX.sink_node_id} ({path}) is incompatible: {exc.value.reason}. "
        "Restore the complete file and resume the same run with unchanged settings."
    )


def test_csv_append_refuses_a_damaged_header(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    sink, original = _write_original(path, "utf-8", b"", "x")
    damaged = original.replace(b"name", b"na\xffe")
    path.write_bytes(damaged)
    with pytest.raises(ValueError, match=r"its header is not valid utf-8\. Restore the complete file and resume the same run"):
        _prepare(sink, effect_id="2" * 64, rows=[{"id": 1, "name": "new"}])
    assert path.read_bytes() == damaged


def test_csv_append_keeps_a_shifted_file_without_final_line_ending(tmp_path: Path) -> None:
    """In this encoding a line ending takes back the shift, and the output writes one before the new record."""
    path = tmp_path / "out.csv"
    sink, original = _write_original(path, "iso2022_kr", b"", "한")
    assert original.endswith(b"\x0f\r\n")
    path.write_bytes(original.removesuffix(b"\x0f\r\n"))
    sink.commit_effect(_prepare(sink, effect_id="2" * 64, rows=[{"id": 1, "name": "new"}]), _CTX)
    assert path.read_bytes().decode("iso2022_kr").splitlines()[1:] == ["0,한", "1,new"]
