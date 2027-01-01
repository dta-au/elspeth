"""An append keeps the existing CSV records separate from the new rows."""

from __future__ import annotations

import codecs
import csv
import io
import random
import weakref
from collections.abc import Iterable, Iterator
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Never

import pytest

from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    RestrictedSinkEffectContext,
    SinkEffectDescriptorMode,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileKind,
)
from elspeth.plugins.sinks import _local_file_effects, csv_sink
from elspeth.plugins.sinks.csv_sink import CSVSink
from tests.fixtures.base_classes import inject_write_failure
from tests.unit.plugins.sinks.test_csv_sink_fallback_columns import _fallback
from tests.unit.plugins.sinks.test_local_file_sink_effects import _CTX, _member

_BEFORE = b"id,name\n0,z"
_AFTER = b"id,name\n0,z\r\n1,a\r\n"
_FIRST = _member(0, {"id": 1, "name": "a"})
_SECOND = _member(0, {"id": 2, "name": "b"}, generation="second")


def _append_sink(path: Path, *, encoding: str = "utf-8", delimiter: str = ",") -> CSVSink:
    return inject_write_failure(
        CSVSink({"path": str(path), "mode": "append", "schema": {"mode": "observed"}, "encoding": encoding, "delimiter": delimiter})
    )


def _append_plan(
    sink: CSVSink,
    member: SinkEffectMember = _FIRST,
    *,
    predecessor: ArtifactDescriptor | None = None,
    first_publication: SinkEffectPlan | None = None,
    diverted: int = 0,
    ctx: RestrictedSinkEffectContext = _CTX,
) -> SinkEffectPlan:
    effect_id = member.member_effect_id
    assert effect_id is not None
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id=effect_id, target="{}", predecessor_descriptor=predecessor), ctx)
    snapshot = (member,) if predecessor is None else (_FIRST, replace(member, ordinal=1))
    return sink.prepare_effect(
        SinkEffectPrepareRequest(
            effect_id=effect_id,
            inspection=inspection,
            first_publication=first_publication,
            effect_input=SinkEffectPipelineMembersInput(
                members=(member,), target_snapshot_members=snapshot, target_delivered_member_count=len(snapshot) + diverted
            ),
        ),
        ctx,
    )


def _assert_published_csv(path: Path, plan: SinkEffectPlan, expected: bytes) -> None:
    data = path.read_bytes()
    assert data == expected
    assert plan.expected_descriptor is not None
    assert plan.expected_descriptor.size_bytes == len(data)
    assert plan.payload_hash == plan.expected_descriptor.content_hash == sha256(data).hexdigest()


def _reader_ends_in_quote(text: str, delimiter: str) -> bool:
    exhausted = False

    def lines() -> Iterator[str]:
        nonlocal exhausted
        yield from io.StringIO(text, newline="")
        exhausted = True

    # Only EOF reached while building a record counts.
    return any(exhausted for _record in csv.reader(lines(), delimiter=delimiter))


def _scan_end(chunks: Iterable[str], delimiter: str) -> tuple[bool, str]:
    scan = csv_sink._CSVScan(delimiter)
    for chunk in chunks:
        list(scan.feed(chunk))
        del chunk
    return scan.state == "quoted", scan.last


def test_scan_csv_end_matches_reader() -> None:
    rng = random.Random(306)
    open_cells = 0
    for _ in range(4000):
        delimiter = rng.choice(",;\t|")
        alphabet = '"""\r\n' + delimiter * 2 + "ab \0é"
        text = "".join(rng.choices(alphabet, k=rng.randint(1, 24)))
        size = rng.randint(1, 6)
        chunks = (text[start : start + size] for start in range(0, len(text), size))
        expected = _reader_ends_in_quote(text, delimiter)
        open_cells += expected
        assert _scan_end(chunks, delimiter) == (expected, text[-1]), (text, delimiter, size)
    assert open_cells >= 500
    assert 4000 - open_cells >= 500


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        pytest.param(['"a"', '"b'], (True, "b"), id="escaped"),
        pytest.param(['"a', '"', ",", '"b'], (True, "b"), id="closing-delimiter"),
        pytest.param(['"a"', "b", '"'], (False, '"'), id="closing-letter"),
        pytest.param(['ab"c'], (False, "c"), id="plain-quote"),
        pytest.param(["a,", '"b'], (True, "b"), id="separator"),
        pytest.param(['a,"b', "c\n"], (True, "\n"), id="open"),
        pytest.param(['"a', '"'], (False, '"'), id="closed"),
        pytest.param(["a", '"b'], (False, "b"), id="plain-boundary"),
    ],
)
def test_scan_csv_end_transitions(chunks: list[str], expected: tuple[bool, str]) -> None:
    assert _scan_end(chunks, ",") == expected


def test_scan_csv_end_releases_each_chunk() -> None:
    class Chunk(str):
        pass

    def chunks() -> Iterator[str]:
        for prefix in ('a,"', "b", "c"):
            chunk = Chunk(prefix + "x" * 65536)
            reference = weakref.ref(chunk)
            yield chunk
            del chunk
            assert reference() is None

    assert _scan_end(chunks(), ",") == (True, "x")


def test_append_preserves_cell_limit_during_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(b'id,name\n0,"' + b"x" * 65536 + b'"')
    limit = csv.field_size_limit()
    sizes: list[int] = []
    feed = csv_sink._CSVScan.feed

    def check_scan(scan: csv_sink._CSVScan, chunk: str) -> Iterator[tuple[int, int]]:
        assert csv.field_size_limit() == limit
        sizes.append(len(chunk))
        yield from feed(scan, chunk)

    monkeypatch.setattr(csv_sink._CSVScan, "feed", check_scan)
    assert csv_sink._append_needs_ending(path, encoding="utf-8", delimiter=",", widening=False, sink_node_id=_CTX.sink_node_id)
    assert sizes == [65536, 12]


@pytest.mark.parametrize(
    ("before", "expected"),
    [
        pytest.param(b"id,name\n0,z\n", b"id,name\n0,z\n1,a\r\n", id="lf"),
        pytest.param(b"id,name\n0,z\r\n", b"id,name\n0,z\r\n1,a\r\n", id="crlf"),
        pytest.param(b"id,name\n0,z\r", b"id,name\n0,z\r1,a\r\n", id="cr"),
        pytest.param(_BEFORE, _AFTER, id="missing"),
        pytest.param(b"id,name", b"id,name\r\n1,a\r\n", id="header"),
        pytest.param(b"id,name\n0,z\n\n\n", b"id,name\n0,z\n\n\n1,a\r\n", id="trailing-blanks"),
        pytest.param(b"\n\r\n", b"id,name\r\n1,a\r\n", id="blank-only"),
        pytest.param(b"", b"id,name\r\n1,a\r\n", id="empty"),
        pytest.param(b'id,name\n0,"z"', b'id,name\n0,"z"\r\n1,a\r\n', id="closed"),
        pytest.param(b'id,name\n0,"z"""', b'id,name\n0,"z"""\r\n1,a\r\n', id="escaped-quote"),
        pytest.param(b"id,name\n0,", b"id,name\n0,\r\n1,a\r\n", id="delimiter"),
        pytest.param(b'id,name\n0,"x\r\ny\nz"', b'id,name\n0,"x\r\ny\nz"\r\n1,a\r\n', id="multiline"),
        pytest.param("id,name\n0,z\u2028".encode(), "id,name\n0,z\u2028\r\n1,a\r\n".encode(), id="unicode-line-separator"),
        pytest.param("id,name\n0,z\u0085".encode(), "id,name\n0,z\u0085\r\n1,a\r\n".encode(), id="unicode-next-line"),
    ],
)
def test_append_record_boundary(tmp_path: Path, before: bytes, expected: bytes) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(before)
    sink = _append_sink(path)
    plan = _append_plan(sink)
    sink.commit_effect(plan, _CTX)

    _assert_published_csv(path, plan, expected)
    old = list(csv.reader(io.StringIO(before.decode(), newline=""), strict=True))
    with path.open(encoding="utf-8", newline="") as stream:
        assert list(csv.reader(stream, strict=True)) == [*(old if any(old) else [["id", "name"]]), ["1", "a"]]


@pytest.mark.parametrize(
    ("encoding", "name"),
    [("utf-8", "é"), ("utf-8-sig", "é"), ("utf-16", "é"), ("utf-16-le", "\u0a15"), ("utf-32", "é"), ("latin-1", "é"), ("utf-7", "雪a")],
    ids=["utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-32", "latin-1", "utf-7"],
)
def test_append_encoded_boundary(tmp_path: Path, encoding: str, name: str) -> None:
    path = tmp_path / "out.csv"
    before = f"id,name\n0,{name}"
    path.write_bytes(before.encode(encoding))
    sink = _append_sink(path, encoding=encoding)
    plan = _append_plan(sink)
    sink.commit_effect(plan, _CTX)

    _assert_published_csv(path, plan, (before + "\r\n1,a\r\n").encode(encoding))
    with path.open(encoding=encoding, newline="") as stream:
        assert list(csv.reader(stream, strict=True)) == [["id", "name"], ["0", name], ["1", "a"]]


@pytest.mark.parametrize("ending", ["", "\r\n"], ids=["missing", "crlf"])
@pytest.mark.parametrize(
    ("encoding", "byte_codec", "mark"),
    [
        pytest.param("utf-16", "utf-16-be", codecs.BOM_UTF16_BE, id="utf-16-be"),
        pytest.param("u16", "utf-16-be", codecs.BOM_UTF16_BE, id="u16-be"),
        pytest.param("utf-16", "utf-16-le", codecs.BOM_UTF16_LE, id="utf-16-le"),
        pytest.param("utf-32", "utf-32-be", codecs.BOM_UTF32_BE, id="utf-32-be"),
        pytest.param("u32", "utf-32-be", codecs.BOM_UTF32_BE, id="u32-be"),
        pytest.param("utf-32", "utf-32-le", codecs.BOM_UTF32_LE, id="utf-32-le"),
    ],
)
def test_append_keeps_byte_order_twice(tmp_path: Path, encoding: str, byte_codec: str, mark: bytes, ending: str) -> None:
    path = tmp_path / "out.csv"
    before = mark + ("id,name\n0,z" + ending).encode(byte_codec)
    path.write_bytes(before)
    sink = _append_sink(path, encoding=encoding)
    first = _append_plan(sink)
    result = sink.commit_effect(first, _CTX)
    after_first = mark + "id,name\n0,z\r\n1,a\r\n".encode(byte_codec)
    _assert_published_csv(path, first, after_first)

    second = _append_plan(sink, _SECOND, predecessor=result.descriptor, first_publication=first)
    sink.commit_effect(second, _CTX)
    _assert_published_csv(path, second, after_first + "2,b\r\n".encode(byte_codec))
    with path.open(encoding=encoding, newline="") as stream:
        assert list(csv.reader(stream, strict=True)) == [["id", "name"], ["0", "z"], ["1", "a"], ["2", "b"]]


def test_append_uses_the_mark_in_the_copied_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "out.csv"
    before = "\ufeffid,name\n0,z".encode("utf-16-le")
    temporary = "\ufeffid,name\n0,z".encode("utf-16-be")
    path.write_bytes(before)
    sink = _append_sink(path, encoding="utf-16")
    copy = csv_sink.iter_path_chunks

    def change_after_copy(target: Path) -> Iterator[bytes]:
        yield from copy(target)
        target.write_bytes(temporary)

    monkeypatch.setattr(csv_sink, "iter_path_chunks", change_after_copy)
    plan = _append_plan(sink)
    assert path.read_bytes() == temporary
    path.write_bytes(before)
    assert sink.reconcile_effect(plan, _CTX).kind is SinkEffectReconcileKind.NOT_APPLIED
    sink.commit_effect(plan, _CTX)
    _assert_published_csv(path, plan, before + "\r\n1,a\r\n".encode("utf-16-le"))


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
@pytest.mark.parametrize("widen", [False, True], ids=["mark-only", "widen"])
def test_append_keeps_byte_order_when_writing_header(tmp_path: Path, encoding: str, widen: bool) -> None:
    path = tmp_path / "out.csv"
    byte_codec = encoding + "-be"
    before = "\ufeffid,name\n0,z" if widen else "\ufeff"
    path.write_bytes(before.encode(byte_codec))
    sink = _append_sink(path, encoding=encoding)
    member = replace(_member(0, _fallback(id="1", name="a")), primary_effect_id="e" * 64) if widen else _FIRST
    plan = _append_plan(sink, member)
    sink.commit_effect(plan, _CTX)
    expected = (
        "\ufeffid,name,__diversion_reason,__diverted_from,__diversion_timestamp\n0,z,,,\r\n1,a,r,out,t\r\n"
        if widen
        else "\ufeffid,name\r\n1,a\r\n"
    )
    _assert_published_csv(path, plan, expected.encode(byte_codec))


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
@pytest.mark.parametrize("widen", [False, True], ids=["append", "widen"])
def test_append_with_explicit_byte_order_reads_and_keeps_one_mark(tmp_path: Path, encoding: str, widen: bool) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes('\ufeff"id",name\n0,z'.encode(encoding))
    sink = _append_sink(path, encoding=encoding)
    member = replace(_member(0, _fallback(id="1", name="a")), primary_effect_id="e" * 64) if widen else _FIRST
    plan = _append_plan(sink, member)
    sink.commit_effect(plan, _CTX)

    text = path.read_bytes().decode(encoding)
    assert text.startswith("\ufeff")
    rows = list(csv.reader(io.StringIO(text.removeprefix("\ufeff"), newline=""), strict=True))
    if widen:
        assert rows == [
            ["id", "name", "__diversion_reason", "__diverted_from", "__diversion_timestamp"],
            ["0", "z", "", "", ""],
            ["1", "a", "r", "out", "t"],
        ]
    else:
        assert rows == [["id", "name"], ["0", "z"], ["1", "a"]]


def test_append_after_shifted_iso2022_jp_cell(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    # The last cell ends in Japanese mode without switching back to ASCII.
    before = b"id,name\n0,\x1b$B@c"
    path.write_bytes(before)
    sink = _append_sink(path, encoding="iso2022_jp")
    plan = _append_plan(sink)
    sink.commit_effect(plan, _CTX)
    assert path.read_bytes().startswith(before)
    with path.open(encoding="iso2022_jp", newline="") as stream:
        assert list(csv.reader(stream, strict=True)) == [["id", "name"], ["0", "雪"], ["1", "a"]]


@pytest.mark.parametrize(
    ("before", "member", "suffix"),
    [
        pytest.param(b'"id,name\n0,",name\nfoo,z\n', _member(0, {"name": "a"}), b",a\r\n", id="quoted-header"),
        pytest.param(_BEFORE, _FIRST, b"\r\n1,a\r\n", id="missing"),
        pytest.param(b"", _FIRST, b"id,name\r\n1,a\r\n", id="mark-only"),
    ],
)
def test_append_preserves_utf8_mark(tmp_path: Path, before: bytes, member: SinkEffectMember, suffix: bytes) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(codecs.BOM_UTF8 + before)
    sink = _append_sink(path)
    plan = _append_plan(sink, member)
    sink.commit_effect(plan, _CTX)
    _assert_published_csv(path, plan, codecs.BOM_UTF8 + before + suffix)


def test_write_replaces_file_without_inheriting_utf8_mark(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(codecs.BOM_UTF8 + _BEFORE)
    sink = inject_write_failure(CSVSink({"path": str(path), "mode": "write", "schema": {"mode": "observed"}}))
    plan = _append_plan(sink)
    sink.commit_effect(plan, _CTX)
    _assert_published_csv(path, plan, b"id,name\r\n1,a\r\n")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_append_refuses_open_header_after_mark(tmp_path: Path, encoding: str) -> None:
    path = tmp_path / "out.csv"
    before = '\ufeff"id,name\n0,z\n'.encode(encoding)
    path.write_bytes(before)
    with pytest.raises(ValueError, match="the file ends inside a quoted cell"):
        _append_plan(_append_sink(path, encoding=encoding))
    assert path.read_bytes() == before


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp65001"])
def test_append_widens_marked_header(tmp_path: Path, encoding: str) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(codecs.BOM_UTF8 + b'"a,b",name\n0,z\n')
    sink = _append_sink(path, encoding=encoding)
    member = replace(_member(0, _fallback(name="a")), primary_effect_id="e" * 64)
    plan = _append_plan(sink, member)
    sink.commit_effect(plan, _CTX)
    expected = codecs.BOM_UTF8 + b'"a,b",name,__diversion_reason,__diverted_from,__diversion_timestamp\n0,z,,,\n,a,r,out,t\r\n'
    _assert_published_csv(path, plan, expected)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.reader(stream, strict=True)) == [
            ["a,b", "name", "__diversion_reason", "__diverted_from", "__diversion_timestamp"],
            ["0", "z", "", "", ""],
            ["", "a", "r", "out", "t"],
        ]


@pytest.mark.parametrize("delimiter", ["\t", ";"], ids=["tab", "semicolon"])
def test_append_uses_configured_delimiter(tmp_path: Path, delimiter: str) -> None:
    path = tmp_path / "out.csv"
    # Reading with a comma would treat the final quote as an opening quote.
    before = f'id{delimiter}name\n0{delimiter}"z,"'
    path.write_bytes(before.encode())
    sink = _append_sink(path, delimiter=delimiter)
    plan = _append_plan(sink)
    sink.commit_effect(plan, _CTX)
    _assert_published_csv(path, plan, (before + f"\r\n1{delimiter}a\r\n").encode())


@pytest.mark.parametrize("ending", [b"", b"\r\n"], ids=["at-eof", "after-crlf"])
@pytest.mark.parametrize("widen", [False, True], ids=["copy", "widen"])
def test_append_refuses_open_cell_before_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: bytes, widen: bool) -> None:
    path = tmp_path / "out.csv"
    before = b'id,name\n0,"unfinished' + ending
    path.write_bytes(before)

    def unexpected_staging(**kwargs: object) -> Never:
        pytest.fail("An incomplete CSV reached staging")

    monkeypatch.setattr(csv_sink, "prepare_local_effect", unexpected_staging)
    member = replace(_member(0, _fallback(id="1", name="a")), primary_effect_id="e" * 64) if widen else _FIRST
    with pytest.raises(ValueError) as exc:
        _append_plan(_append_sink(path), member)
    message = f"Existing CSV output {_CTX.sink_node_id} is incompatible: the file ends inside a quoted cell and no row can follow it."
    if widen:
        message += " It cannot get further columns."
    assert str(exc.value) == message + " Close the quoted cell in the file and resume the same run with unchanged settings."
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "before,reason",
    [(b'id,name\n0,"unfinished', "quoted cell"), (b"id,name\n0,z,extra\n", "more cells")],
)
def test_widening_refusal_names_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: bytes, reason: str) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(before)
    # Exercise the widening reader's own refusal even for a quote the earlier scan would catch.
    monkeypatch.setattr(csv_sink, "_append_needs_ending", lambda *args, **kwargs: False)
    member = replace(_member(0, _fallback(id="1", name="a")), primary_effect_id="e" * 64)
    with pytest.raises(ValueError, match=rf"{_CTX.sink_node_id}.*{reason}"):
        _append_plan(_append_sink(path), member)


def test_header_refusal_names_output(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(b"id,wrong\n0,z\n")
    sink = CSVSink({"path": str(path), "mode": "append", "schema": {"mode": "fixed", "fields": ["id: int", "name: str"]}})
    with pytest.raises(ValueError, match=rf"{_CTX.sink_node_id}.*headers"):
        _append_plan(sink)


def test_append_after_diverted_batch(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(_BEFORE)
    sink = _append_sink(path)
    refused = _append_plan(sink, _member(0, {"id": 0, "extra": "x"}, generation="refused"))
    assert refused.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert refused.safe_evidence["publication_kind"] == "virtual"
    assert refused.safe_evidence["diverted_ordinals"] == (0,)
    assert path.read_bytes() == _BEFORE
    assert list(tmp_path.iterdir()) == [path]

    # The coordinator counts the delivery but skips a virtual effect when finding the last publication.
    plan = _append_plan(sink, diverted=1)
    assert plan.safe_evidence["predecessor_declared"] is False
    sink.commit_effect(plan, _CTX)
    _assert_published_csv(path, plan, _AFTER)


@pytest.mark.parametrize("new_run", [False, True], ids=["two-batches", "two-runs"])
def test_append_twice(tmp_path: Path, new_run: bool) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(_BEFORE)
    sink = _append_sink(path)
    first = _append_plan(sink)
    result = sink.commit_effect(first, _CTX)
    _assert_published_csv(path, first, _AFTER)

    ctx = replace(_CTX, run_id="run-2") if new_run else _CTX
    second_sink = _append_sink(path) if new_run else sink
    second = _append_plan(
        second_sink, _SECOND, predecessor=None if new_run else result.descriptor, first_publication=None if new_run else first, ctx=ctx
    )
    second_sink.commit_effect(second, ctx)
    _assert_published_csv(path, second, _AFTER + b"2,b\r\n")


def test_resume_prepared_append(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(_BEFORE)
    plan = _append_plan(_append_sink(path))
    assert path.read_bytes() == _BEFORE
    resumed = _append_sink(path)
    assert resumed.reconcile_effect(plan, _CTX).kind is SinkEffectReconcileKind.NOT_APPLIED
    resumed.commit_effect(plan, _CTX)
    _assert_published_csv(path, plan, _AFTER)


def test_resume_append_after_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(_BEFORE)
    sink = _append_sink(path)
    plan = _append_plan(sink)

    def lose_response(_target: Path) -> None:
        raise RuntimeError("lost response")

    with monkeypatch.context() as patch:
        patch.setattr(_local_file_effects, "_after_replace", lose_response)
        with pytest.raises(RuntimeError, match="lost response"):
            sink.commit_effect(plan, _CTX)
    resumed = _append_sink(path)
    recovered = resumed.reconcile_effect(plan, _CTX)
    assert recovered.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    _assert_published_csv(path, plan, _AFTER)
    assert recovered.descriptor == plan.expected_descriptor
    second = _append_plan(resumed, _SECOND, predecessor=recovered.descriptor, first_publication=plan)
    resumed.commit_effect(second, _CTX)
    _assert_published_csv(path, second, _AFTER + b"2,b\r\n")


def test_append_widens_unterminated_record(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(_BEFORE)
    sink = _append_sink(path)
    member = replace(_member(0, _fallback(id="1", name="a")), primary_effect_id="e" * 64)
    plan = _append_plan(sink, member)
    sink.commit_effect(plan, _CTX)
    _assert_published_csv(path, plan, b"id,name,__diversion_reason,__diverted_from,__diversion_timestamp\n0,z,,,\r\n1,a,r,out,t\r\n")


@pytest.mark.parametrize("split", [b'""', b"\r\n", "雪".encode()])
def test_widen_keeps_raw_spans_across_blocks(tmp_path: Path, split: bytes) -> None:
    path = tmp_path / "out.csv"
    sink = _append_sink(path)
    start = b'\r\nid,name\n0,"'
    first = start + b"x" * (65535 - len(start)) + split + b'\xff,tail"'
    path.write_bytes(first + b"\r\n\n2\r3,last")
    member = replace(_member(0, _fallback(id="1", name="a")), primary_effect_id="e" * 64)
    plan = _append_plan(sink, member)
    sink.commit_effect(plan, _CTX)
    widened = first.replace(b"name\n", b"name,__diversion_reason,__diverted_from,__diversion_timestamp\n")
    _assert_published_csv(path, plan, widened + b",,,\r\n\n2,,,,\r3,last,,,\r\n1,a,r,out,t\r\n")


@pytest.mark.parametrize("can_widen", [False, True])
def test_first_append_checks_logical_width_before_publication(tmp_path: Path, can_widen: bool) -> None:
    path = tmp_path / "out.csv"
    sink = _append_sink(path)
    sink.route_can_widen = can_widen
    text = sink._row_text({"id": 0, "name": "one\ntwo"}, ("id", "name"), ("id", "name"))
    before = text.encode() + b"2,x,extra"
    path.write_bytes(before)
    if not can_widen:
        plan = _append_plan(sink)
        sink.commit_effect(plan, _CTX)
        _assert_published_csv(path, plan, before + b"\r\n1,a\r\n")
        return
    with pytest.raises(ValueError, match=r"out\.csv.*record 3.*more cells.*[Rr]epair"):
        _append_plan(sink)
    assert path.read_bytes() == before


@pytest.mark.parametrize("encoding", ["utf-7", "hz", "iso2022_jp"])
def test_shifted_target_accepts_an_append_with_or_without_new_columns(tmp_path: Path, encoding: str) -> None:
    path = tmp_path / "out.csv"
    sink = _append_sink(path, encoding=encoding)
    sink.route_can_widen = True
    assert sink.validate_output_target(fresh=True).valid
    path.touch()
    assert sink.validate_output_target(fresh=True).valid
    sink.commit_effect(_append_plan(sink), _CTX)
    sink.route_can_widen = False
    assert sink.validate_output_target(fresh=True).valid
    sink.route_can_widen = True
    assert sink.validate_output_target(fresh=True).valid
    assert path.read_bytes().decode(encoding) == "id,name\r\n1,a\r\n"
    member = replace(_member(0, {**_fallback(id=2, name="雪"), "名": "新"}), primary_effect_id="e" * 64)
    plan = _append_plan(sink, member)
    sink.commit_effect(plan, _CTX)
    assert path.read_bytes().decode(encoding) == (
        "id,name,__diversion_reason,__diverted_from,__diversion_timestamp,名\r\n1,a,,,,\r\n2,雪,r,out,t,新\r\n"
    )


def test_widen_preserves_a_split_crlf_and_an_unaligned_utf16_line_feed(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    sink = _append_sink(path, encoding="utf-16-le")
    start = "id,name\n0,\u0a15\u0100"
    before = start + "x" * (32767 - len(start)) + "\r\n"
    path.write_bytes(before.encode("utf-16-le"))
    member = replace(_member(0, _fallback(id="1", name="a")), primary_effect_id="e" * 64)
    plan = _append_plan(sink, member)
    sink.commit_effect(plan, _CTX)
    expected = before[:-2].replace("name\n", "name,__diversion_reason,__diverted_from,__diversion_timestamp\n")
    _assert_published_csv(path, plan, (expected + ",,,\r\n1,a,r,out,t\r\n").encode("utf-16-le"))


@pytest.mark.parametrize(
    "cell",
    [b"x" * 200_000, b"x" * 20_000 + b"\xff", b"x" * 20_000 + b"\n\xff"],
    ids=["large", "undecodable", "undecodable-after-lf"],
)
def test_append_preserves_cell_bytes(tmp_path: Path, cell: bytes) -> None:
    path = tmp_path / "out.csv"
    before = b"id,name\n0," + cell
    path.write_bytes(before)
    sink = _append_sink(path)
    limit = csv.field_size_limit()
    plan = _append_plan(sink)
    assert csv.field_size_limit() == limit
    sink.commit_effect(plan, _CTX)
    _assert_published_csv(path, plan, before + b"\r\n1,a\r\n")


def test_append_scans_only_before_first_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(_BEFORE)
    reads: list[Path] = []
    read = csv_sink._append_needs_ending

    def record_reads(target: Path, *, encoding: str, delimiter: str, widening: bool, sink_node_id: str) -> bool:
        reads.append(target)
        return read(target, encoding=encoding, delimiter=delimiter, widening=widening, sink_node_id=sink_node_id)

    monkeypatch.setattr(csv_sink, "_append_needs_ending", record_reads)
    sink = _append_sink(path)
    first = _append_plan(sink)
    result = sink.commit_effect(first, _CTX)
    assert reads == [path]
    second = _append_plan(sink, _SECOND, predecessor=result.descriptor, first_publication=first)
    sink.commit_effect(second, _CTX)
    assert reads == [path]
    _assert_published_csv(path, second, _AFTER + b"2,b\r\n")
