"""The sample of a CSV source holds the rows its run reads, and never a record the byte cut truncated.

``sample_csv_source`` receives the proof prefix (at most 8 KiB of a possibly
larger blob) and reads it with the source plugin itself. A record the cut
landed in is incomplete: it lacks trailing fields the file does carry, so a
correct gate condition would fail on it. Exactly that record is left out, and
only when the blob was actually cut.
"""

from __future__ import annotations

from contextlib import suppress
from encodings.aliases import aliases
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.web.composer.csv_source_sample import CSVSourceSample, sample_csv_source
from elspeth.web.composer.state import SourceSpec
from tests.fixtures.factories import make_context

_HEADER = "order_id,customer,price\n"
_KEYS = ("order_id", "customer", "price")


def _source(options: dict[str, Any] | None = None, *, on_validation_failure: str = "discard") -> SourceSpec:
    return SourceSpec(
        plugin="csv",
        on_success="rows",
        options={
            "path": "blobs/orders.csv",
            "blob_ref": "11111111-1111-4111-8111-111111111111",
            "schema": {"mode": "observed"},
            **(options or {}),
        },
        on_validation_failure=on_validation_failure,
    )


def _read(
    prefix: bytes,
    *,
    total: int | None = None,
    options: dict[str, Any] | None = None,
    on_validation_failure: str = "discard",
    max_rows: int = 100,
) -> CSVSourceSample:
    return sample_csv_source(
        _source(options, on_validation_failure=on_validation_failure),
        content=prefix,
        total_size_bytes=len(prefix) if total is None else total,
        max_rows=max_rows,
    )


def _sample(prefix: bytes, **kwargs: Any) -> list[dict[str, Any]]:
    return [row.to_dict() for row in _read(prefix, **kwargs).rows]


def _ids(rows: list[dict[str, Any]]) -> list[str]:
    return [row["order_id"] for row in rows]


def _full_rows(rows: list[dict[str, Any]]) -> bool:
    return all(tuple(row) == _KEYS for row in rows)


def test_uncut_blob_keeps_a_final_row_without_a_terminator() -> None:
    sample = _read(b"order_id,customer,price\nO-1,ann,9\nO-2,bob,7")
    assert [row["order_id"] for row in sample.rows] == ["O-1", "O-2"]
    assert sample.is_every_row


def test_cut_blob_drops_the_row_the_cut_landed_in() -> None:
    full = (_HEADER + "O-1,ann,9\nO-2,bob,7\nO-3,cyd,5\n").encode()
    cut = full.index(b"O-3,cyd") + len(b"O-3,c")  # inside the third data row
    sample = _read(full[:cut], total=len(full))
    assert [row["order_id"] for row in sample.rows] == ["O-1", "O-2"]
    assert not sample.is_every_row


def test_a_cut_in_the_last_field_drops_the_row_although_its_width_is_right() -> None:
    full = (_HEADER + "O-1,ann,9\nO-2,bob,750\n").encode()
    rows = _sample(full[: full.index(b"750") + 1], total=len(full))
    assert _ids(rows) == ["O-1"]


def test_cut_on_a_record_boundary_keeps_every_complete_row() -> None:
    full = (_HEADER + "O-1,ann,9\nO-2,bob,7\nO-3,cyd,5\n").encode()
    sample = _read(full[: full.index(b"O-3,cyd")], total=len(full))  # exactly after the second row's terminator
    assert [row["order_id"] for row in sample.rows] == ["O-1", "O-2"]
    assert not sample.is_every_row


def test_cut_blob_whose_only_data_row_is_cut_yields_no_rows() -> None:
    full = (_HEADER + "O-1,ann,9\n").encode()
    assert _sample(full[: full.index(b"O-1") + 2], total=len(full)) == []


def test_header_longer_than_the_cut_yields_no_rows() -> None:
    full = ("a" * 40 + "," + "b" * 40 + "\nx,y\n").encode()
    assert _sample(full[:30], total=len(full)) == []


def test_cut_inside_a_quoted_field_holding_a_newline_drops_that_record() -> None:
    full = (_HEADER + 'O-1,ann,9\nO-2,"bob\nsmith",7\n').encode()
    # The cut lands right after the newline INSIDE the quoted field: the text
    # ends with a newline, yet the record is still open.
    cut = full.index(b"smith")
    assert full[cut - 1 : cut] == b"\n"
    assert _ids(_sample(full[:cut], total=len(full))) == ["O-1"]


def test_quoted_newline_record_that_is_complete_is_kept() -> None:
    full = (_HEADER + 'O-1,ann,9\nO-2,"bob\nsmith",7\nO-3,cyd,5\n').encode()
    rows = _sample(full[: full.index(b"O-3") + 2], total=len(full))
    assert _ids(rows) == ["O-1", "O-2"]
    assert rows[1]["customer"] == "bob\nsmith"


def test_crlf_cut_between_cr_and_lf_keeps_the_terminated_record() -> None:
    full = (_HEADER.replace("\n", "\r\n") + "O-1,ann,9\r\nO-2,bob,7\r\nO-3,cyd,5\r\n").encode()
    cut = full.index(b"O-2,bob,7") + len(b"O-2,bob,7\r")
    assert _ids(_sample(full[:cut], total=len(full))) == ["O-1", "O-2"]


def test_cut_inside_a_multibyte_character_leaves_no_replacement_character() -> None:
    full = (_HEADER + "O-1,ann,9\nO-2,Zoë,7\n").encode()
    cut = full.index("ë".encode()) + 1  # one byte of a two-byte character
    rows = _sample(full[:cut], total=len(full))
    assert _ids(rows) == ["O-1"]


def test_a_cut_file_with_another_delimiter_keeps_its_complete_rows() -> None:
    full = b"order_id\tcustomer\tprice\nO-1\tann\t9\nO-2\tbob\t7\n"
    rows = _sample(full[: full.index(b"bob") + 1], total=len(full), options={"delimiter": "\t"})
    assert rows == [{"order_id": "O-1", "customer": "ann", "price": "9"}]


def test_a_cut_file_whose_end_decides_its_first_characters_gives_no_rows() -> None:
    # Without its last five bytes this file reads as one with an empty status in the first row.
    full = ("id,status\n1,é\n2," + "a" * 8176).encode("punycode")
    options = {"encoding": "punycode"}
    assert len(full) == 8 * 1024 + 5
    assert _sample(full, options=options) == []
    assert _sample("id,status\n1,é\n".encode("punycode"), options=options) == [{"id": "1", "status": "é"}]


def test_no_other_encoding_reads_a_cut_file_differently() -> None:
    """The rows before the cut are those of the whole file, in every text encoding Python has."""
    tried = 0
    for encoding in sorted({*aliases.values(), "idna", "utf_8_sig"} - {"punycode"}):
        carried = "".join(character for character in "éЖ日€+-~" if _can_encode(character, encoding))
        try:
            full = f"order_id,customer,price\nO-1,a{carried},9\nO-2,b{carried},7\n".encode(encoding)
            whole = _read(full, options={"encoding": encoding})
        except (LookupError, UnicodeError):
            continue
        if len(whole.rows) != 2:
            continue
        tried += 1
        for cut in range(1, len(full)):
            rows = _read(full[:cut], total=len(full), options={"encoding": encoding}).rows
            assert [row.to_dict() for row in rows] == [row.to_dict() for row in whole.rows][: len(rows)], (encoding, cut)
        # The last cut takes only the end of the second row: the first one is complete and has to be there.
        assert len(rows) == 1, encoding
    assert tried > 80


def _can_encode(character: str, encoding: str) -> bool:
    try:
        character.encode(encoding)
    except (LookupError, UnicodeError):
        return False
    return True


def test_a_row_with_too_few_or_too_many_cells_is_dropped_as_in_the_run() -> None:
    sample = _read(b"order_id,customer,price\nO-1,ann\nO-2,bob,7\nO-3,cyd,5,x\n")
    assert [row["order_id"] for row in sample.rows] == ["O-2"]
    assert sample.is_every_row


def test_a_rejected_row_that_goes_to_an_output_is_a_row_beyond_the_sample() -> None:
    sample = _read(b"order_id,customer,price\nO-1,ann\nO-2,bob,7\n", on_validation_failure="rejected")
    assert [row["order_id"] for row in sample.rows] == ["O-2"]
    assert not sample.is_every_row


def test_a_stop_that_sends_its_last_row_to_an_output_is_beyond_the_sample() -> None:
    sample = _read(b'id,status\n1,ok\n2,"open\n3,late\n', on_validation_failure="rejected")
    assert [row["id"] for row in sample.rows] == ["1"]
    assert not sample.is_every_row


def test_max_rows_bound_still_holds() -> None:
    body = "".join(f"O-{i},n,9\n" for i in range(300))
    sample = _read((_HEADER + body).encode(), max_rows=100)
    assert len(sample.rows) == 100
    assert not sample.is_every_row


def test_a_file_of_exactly_the_row_bound_is_read_to_its_end() -> None:
    body = "".join(f"O-{i},n,9\n" for i in range(100))
    sample = _read((_HEADER + body).encode(), max_rows=100)
    assert len(sample.rows) == 100
    assert sample.is_every_row


def test_no_more_than_the_byte_bound_is_read_of_longer_content() -> None:
    # Fewer than 100 rows fit in the first 8 KiB, so the bound that ends this
    # sample is the one on bytes.
    full = (_HEADER + "".join(f"O-{i},{'n' * 150},9\n" for i in range(400))).encode()
    rows = _sample(full)
    assert 0 < len(rows) < 100
    assert _full_rows(rows)


@pytest.mark.parametrize("cut", range(len(_HEADER) + 1, len(_HEADER) + 60))
def test_no_cut_offset_ever_yields_a_partial_row(cut: int) -> None:
    full = (_HEADER + "".join(f"O-{i},cust{i},9{i}\n" for i in range(6))).encode()
    rows = _sample(full[:cut], total=len(full))
    assert _full_rows(rows)
    assert all(row["price"] == f"9{row['order_id'][2:]}" for row in rows)


def test_rows_answer_to_the_runtime_name_and_to_the_header() -> None:
    (row,) = _read(b"id,Order Status\n1,ok\n").rows
    assert type(row) is PipelineRow
    assert row["order_status"] == row["Order Status"] == "ok"


@pytest.mark.parametrize(
    ("content", "options"),
    [
        pytest.param(b"id;status\n1;ok\n2;late\n", {"delimiter": ";"}, id="delimiter"),
        pytest.param(b"Report\nid,status\n1,ok\n", {"skip_rows": 1}, id="skip_rows"),
        pytest.param(b"1,ok\n2,late\n", {"columns": ["id", "status"]}, id="columns"),
        pytest.param("\ufeffstatus,id\nok,1\n".encode(), {}, id="byte order mark"),
        pytest.param("id,status\n1,ok\n".encode("utf-16"), {"encoding": "utf-16"}, id="utf-16"),
        pytest.param("id,status\n1,café\n".encode("latin-1"), {"encoding": "latin-1"}, id="latin-1"),
        pytest.param(b"id,Order Status\n1,ok\n", {"field_mapping": {"order_status": "state"}}, id="field_mapping"),
        pytest.param(b"id,status\n1,ok\n2,\xff\n3,late\n", {}, id="undecodable byte costs its row"),
        pytest.param(b'id,status\n1,ok\n2,"open\n3,late\n', {}, id="unclosed quote ends the file"),
        pytest.param(b"\n\nid,status\n\n1,ok\n\n", {}, id="blank lines"),
        pytest.param(b"", {}, id="empty file"),
        pytest.param(b"id,status\n", {}, id="header only"),
    ],
)
def test_the_sample_of_a_whole_file_is_what_the_source_loads(tmp_path: Path, content: bytes, options: dict[str, Any]) -> None:
    path = tmp_path / "orders.csv"
    path.write_bytes(content)
    source = CSVSource({"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": "discard", **options})
    context = make_context(node_id="source")

    loaded: list[PipelineRow] = []
    with suppress(SourceNotReadToEndError):
        for row in source.load(context):
            if not row.is_quarantined:
                loaded.append(row.to_pipeline_row())

    sample = _read(content, options=options)
    assert [(row.to_dict(), row.contract) for row in sample.rows] == [(row.to_dict(), row.contract) for row in loaded]
    assert sample.is_every_row


def test_a_codec_that_refuses_the_file_gives_no_sample(tmp_path: Path) -> None:
    path = tmp_path / "orders.csv"
    content = "id,status\n1,ok\n".encode("utf-16-le")
    path.write_bytes(content)
    options = {"encoding": "utf-16"}
    source = CSVSource({"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": "discard", **options})
    with pytest.raises(SourceNotReadToEndError) as stop:
        next(source.load(make_context(node_id="source")))
    assert stop.value.last_row is None
    assert _read(content, options=options) == CSVSourceSample(rows=(), is_every_row=False)


@pytest.mark.parametrize(
    ("content", "options"),
    [
        pytest.param(b"id,status\n1,ok\n", {"delimiter": "||"}, id="refused option"),
        pytest.param(b"id,status\n1,ok\n", {"field_mapping": {"absent": "x"}}, id="mapping of an absent header"),
        pytest.param(b"id,status\n1,ok\n", {"no_such_option": 1}, id="unknown option"),
        pytest.param(b"id,st\xfftus\n1,ok\n", {}, id="undecodable byte in the header"),
    ],
)
def test_a_source_that_cannot_read_the_file_gives_no_rows(content: bytes, options: dict[str, Any]) -> None:
    assert _read(content, options=options) == CSVSourceSample(rows=(), is_every_row=False)
