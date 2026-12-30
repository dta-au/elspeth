"""A CSV output holds direct rows and rows another output refused in one file.

Direct rows decide the direct columns, as before. A fallback row has the
fields of the output that refused it and three that say why it is here; the
columns it needs are added at the right and are empty in every other record.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.sink_effects import (
    SinkEffectCommitResult,
    SinkEffectInspectionRequest,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
)
from elspeth.plugins.sinks.csv_sink import CSVSink, CSVSinkConfig
from tests.fixtures.base_classes import inject_write_failure
from tests.unit.plugins.sinks.test_local_file_sink_effects import _CTX, _member

type Row = dict[str, object]

_WHY: Row = {"__diversion_reason": "r", "__diverted_from": "out", "__diversion_timestamp": "t"}
_FIXED = {"mode": "fixed", "fields": ["id: str", "name: str"]}
_FLEXIBLE = {"mode": "flexible", "fields": ["id: str", "name: str"]}
_OBSERVED = {"mode": "observed"}


def _fallback(**fields: object) -> Row:
    return {**fields, **_WHY}


class _File:
    """One output written effect by effect, each time by a new sink, as after a cut."""

    def __init__(self, path: Path, *, resolution: dict[str, str] | None = None, **options: Any) -> None:
        self.path = path
        self.resolution = resolution
        self.options = {"path": str(path), "schema": _OBSERVED, **options}
        self._written: list[Any] = []
        self._last: SinkEffectCommitResult | None = None
        self._first: SinkEffectPlan | None = None
        self._effects = 0

    def plan(self, *rows: Row) -> tuple[CSVSink, Any, tuple[Any, ...]]:
        self._effects += 1
        members = tuple(
            replace(
                _member(ordinal, row, generation=f"write{self._effects}"),
                primary_effect_id="e" * 64 if "__diverted_from" in row else None,
            )
            for ordinal, row in enumerate(rows)
        )
        snapshot = tuple(replace(member, ordinal=ordinal) for ordinal, member in enumerate((*self._written, *members)))
        effect_id = f"{self._effects:064x}"
        sink = inject_write_failure(CSVSink(self.options))
        if self.resolution is not None:
            sink.set_resume_field_resolution(self.resolution)
        if self._last is not None:
            sink.configure_for_resume()
            assert sink.validate_output_target().valid
        inspection = sink.inspect_effect(
            SinkEffectInspectionRequest(
                effect_id=effect_id, target="{}", predecessor_descriptor=None if self._last is None else self._last.descriptor
            ),
            _CTX,
        )
        plan = sink.prepare_effect(
            SinkEffectPrepareRequest(
                effect_id=effect_id,
                effect_input=SinkEffectPipelineMembersInput(
                    members=members, target_snapshot_members=snapshot, target_delivered_member_count=len(snapshot)
                ),
                inspection=inspection,
                first_publication=self._first,
            ),
            _CTX,
        )
        return sink, plan, members

    def write(self, *rows: Row) -> list[int]:
        """Publish ``rows`` and return the ordinals the file refused."""
        sink, plan, members = self.plan(*rows)
        self._last = sink.commit_effect(plan, _CTX)
        if self._first is None:
            self._first = plan
        self._written += [members[ordinal] for ordinal in self._last.accepted_ordinals]
        return list(self._last.diverted_ordinals)

    def rows(self, *, delimiter: str = ",", encoding: str = "utf-8") -> list[dict[str, str]]:
        text = self.path.read_bytes().decode(encoding)
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        header = reader.fieldnames
        assert header is not None and len(header) == len(set(header))
        rows = list(reader)
        # No record has more or fewer cells than the header.
        assert all(None not in row and None not in row.values() for row in rows)
        return rows


def test_fallback_only_output_requires_all_declared_headers_in_settings(tmp_path: Path) -> None:
    output = _File(tmp_path / "out.csv", schema=_FLEXIBLE, headers={"id": "ID"})
    with pytest.raises(ValidationError, match="Map every declared CSV field in headers or use headers: normalized"):
        CSVSinkConfig.model_validate(output.options)
    assert not output.path.exists()
    for headers in ("normalized", {"id": "ID", "name": "Name"}):
        CSVSinkConfig.model_validate({**output.options, "headers": headers})


@pytest.mark.parametrize("mode", ["write", "append"])
def test_only_first_writable_direct_row_locks_columns(tmp_path: Path, mode: str) -> None:
    output = _File(tmp_path / "out.csv", mode=mode, encoding="ascii")
    assert output.write({"id": "1", "b": "é"}, {"id": "2"}, {"id": "3", "b": "x"}) == [0, 2]
    assert output.rows() == [{"id": "2"}]
    assert output.write({"id": "4"}, {"id": "5", "b": "later"}) == [1]
    assert output.rows() == [{"id": "2"}, {"id": "4"}]


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("bad", [_fallback(id="2", note="é"), _fallback(id="2", **{"é": "bad"}), {"id": "2", "é": "bad"}])
def test_unwritable_row_adds_no_heading(tmp_path: Path, mode: str, bad: Row) -> None:
    output = _File(tmp_path / "out.csv", mode=mode, encoding="ascii")
    sink, plan, _ = output.plan(bad, {"id": "3"})
    assert plan.safe_evidence["diverted_ordinals"] == (0,)
    assert sink._get_diversions()[0].reason == "CSV encoding (ascii) failed: UnicodeEncodeError"
    sink.commit_effect(plan, _CTX)
    assert output.rows() == [{"id": "3"}]


@pytest.mark.parametrize("mode", ["write", "append"])
def test_failed_fallback_cannot_widen_an_established_header(tmp_path: Path, mode: str) -> None:
    output = _File(tmp_path / "out.csv", mode=mode, encoding="ascii")
    assert output.write({"id": "1"}) == []
    assert output.write(_fallback(id="2", note="é"), {"id": "3"}) == [0]
    assert output.write({"id": "4", "note": "no"}, {"id": "5"}) == [0]
    assert output.rows() == [{"id": "1"}, {"id": "3"}, {"id": "5"}]


@pytest.mark.parametrize("headers", [{"id": "Café"}, {"id": "ID", "extra": "Café"}])
def test_configured_heading_is_not_a_row_error(tmp_path: Path, headers: dict[str, str]) -> None:
    output = _File(tmp_path / "out.csv", encoding="ascii", headers=headers)
    with pytest.raises(UnicodeEncodeError):
        output.write({"id": "1", "extra": "x"}, {"id": "2"})
    assert not output.path.exists()


def test_unencodable_declared_optional_heading_stops_publication(tmp_path: Path) -> None:
    schema = {"mode": "flexible", "fields": ["id: str", "café: str?"]}
    output = _File(tmp_path / "out.csv", encoding="ascii", schema=schema)
    with pytest.raises(UnicodeEncodeError):
        output.write({"id": "1"})
    assert not output.path.exists()


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("has_id", [True, False])
def test_original_heading_keeps_earlier_fallback_value(tmp_path: Path, mode: str, has_id: bool) -> None:
    output = _File(tmp_path / "out.csv", mode=mode, headers="original", resolution={"x": "id"})
    assert output.write(_fallback(id="1", x="keep") if has_id else _fallback(x="keep")) == []
    assert output.write({"id": "2", "x__fallback": "bad"}, {"x": "bad"}, {"id": "3", "x": "bad"}, {"id": "4"}) == [0, 1, 2]
    assert [(row["x"], row["x__fallback"]) for row in output.rows()] == [("1" if has_id else "", "keep"), ("4", "")]


def test_append_first_mapped_direct_row_after_fallback_sets_columns(tmp_path: Path) -> None:
    output = _File(tmp_path / "out.csv", mode="append", headers={"id": "ID", "name": "NAME"})
    assert output.write(_fallback(id="0")) == []
    assert output.write({"id": "1", "note": "private"}, {"id": "2", "name": "Ada"}) == [0]
    assert [(row["ID"], row["NAME"]) for row in output.rows()] == [("0", ""), ("2", "Ada")]


@pytest.mark.parametrize("schema", [_OBSERVED, _FLEXIBLE, _FIXED])
@pytest.mark.parametrize("mode", ["write", "append"])
def test_a_refused_first_row_leaves_the_columns_and_the_nested_cells(tmp_path: Path, mode: str, schema: dict[str, Any]) -> None:
    file = _File(tmp_path / "out.csv", mode=mode, schema=schema, headers={"id": "ID", "name": "NAME"})
    nested = {"city": "Z", "items": [1, None]}
    refused = {"id": "2", "name": "b", "note": {"private": True}}
    assert file.write(refused, {"id": "1", "name": nested}) == [0]
    assert file.write({**refused, "id": "4"}, _fallback(id="3", name="c", note=nested), {"id": "5", "name": [nested]}) == [0]
    rows = [(row["ID"], row["NAME"], row["note"]) for row in file.rows()]
    assert rows == [("1", json.dumps(nested), ""), ("3", "c", json.dumps(nested)), ("5", json.dumps([nested]), "")]
    # A later row may not use the column that a refusal elsewhere added.
    assert file.write({**refused, "id": "6"}, {"id": "7", "name": "d"}) == [0]
    assert [row["ID"] for row in file.rows()] == ["1", "3", "5", "7"]


def _full(**fields: str) -> dict[str, str]:
    return {"id": "", "name": "", **dict.fromkeys(_WHY, ""), **fields}


_WHY_TEXT = {name: str(value) for name, value in _WHY.items()}


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("guard", [False, True])
def test_nested_csv_cells_survive_direct_and_fallback_publication(tmp_path: Path, mode: str, guard: bool) -> None:
    file = _File(
        tmp_path / "nested.csv",
        mode=mode,
        encoding="ascii",
        neutralize_formulas=guard,
        headers={"id": "ID", "payload": "Data", "flag": "Flag", "empty": "Empty"},
    )
    values = [{"city": "Zürich", "items": [False, None, 2]}, ['a,"b"\n', {"x": True}]]
    for index, value in enumerate(values):
        row = {"id": "=1", "payload": value, "flag": True, "empty": None}
        assert file.write(_fallback(**row) if index else row) == []
    assert file._last is not None
    assert file._last.descriptor.content_hash == sha256(file.path.read_bytes()).hexdigest()
    for cells, value in zip(file.rows(encoding="ascii"), values, strict=True):
        assert list(cells)[:4] == ["ID", "Data", "Flag", "Empty"]
        assert (cells["ID"], cells["Flag"], cells["Empty"]) == ("'=1" if guard else "=1", "True", "")
        assert cells["Data"] == json.dumps(value, allow_nan=False)
        assert json.loads(cells["Data"]) == value


def test_csv_encoding_refusal_keeps_structured_row(tmp_path: Path) -> None:
    file = _File(tmp_path / "out.csv", encoding="ascii")
    bad = {"id": "é", "payload": {"a": [1]}}
    sink, plan, _ = file.plan(bad, {"id": "ok", "payload": []})
    assert plan.safe_evidence["diverted_ordinals"] == (0,)
    assert deep_thaw(sink._get_diversions()[0].row_data) == bad


@pytest.mark.parametrize("azure", [False, True])
def test_csv_json_refusal_keeps_the_other_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, azure: bool) -> None:
    from tests.unit.plugins.sinks.test_remote_object_sink_effects import _azure, _AzureStore

    bad = {"id": 1, "payload": {"x": "private"}, "note": "refused"}
    good = {"id": 2, "payload": ["ok"]}
    encode = json.JSONEncoder.encode

    def fail_one(encoder: json.JSONEncoder, value: object) -> str:
        if value == bad["payload"]:
            raise ValueError("private")
        return encode(encoder, value)

    monkeypatch.setattr(json.JSONEncoder, "encode", fail_one)
    if azure:
        cloud = _azure(_AzureStore(), format="csv")
        members = (_member(0, bad), _member(1, good))
        rows, accepted, diverted, _ = cloud._preflight_effect_members(SinkEffectPipelineMembersInput(members, members, 2))
        assert accepted == (1,) and diverted == (0,)
        data = cloud._serialize_rows(rows)
        rejected = cloud._get_diversions()
    else:
        sink, plan, _ = _File(tmp_path / "out.csv").plan(bad, good)
        assert plan.safe_evidence["diverted_ordinals"] == (0,)
        data = Path(plan.safe_evidence["staging_path"]).read_bytes()
        rejected = sink._get_diversions()
    assert list(csv.DictReader(io.StringIO(data.decode()))) == [{"id": "2", "payload": '["ok"]'}]
    assert len(rejected) == 1
    assert deep_thaw(rejected[0].row_data) == bad
    assert rejected[0].reason == "CSV cell cannot be written as JSON. Use a JSON object or list with finite numbers and string keys."


@pytest.mark.parametrize("reserved", ["other__fallback", "__diversion_reason", "__diverted_from", "__diversion_timestamp"])
@pytest.mark.parametrize("mode", ["write", "append"])
def test_settings_name_the_custom_header_to_change(tmp_path: Path, reserved: str, mode: str) -> None:
    path = tmp_path / "out.csv"
    options = {"path": str(path), "mode": mode, "schema": _FIXED, "headers": {"id": reserved, "name": "other"}}
    with pytest.raises(ValidationError) as error:
        CSVSinkConfig.model_validate(options)
    message = error.value.errors()[0]["msg"]
    assert "headers" in message and "'id'" in message and reserved in message and "reserved" in message
    assert not path.exists()


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("schema", [_OBSERVED, _FLEXIBLE], ids=["observed", "flexible"])
@pytest.mark.parametrize("direct_first", [True, False])
def test_resume_keeps_fallback_only_fields_out_of_direct_rows(
    tmp_path: Path, mode: str, schema: dict[str, Any], direct_first: bool
) -> None:
    file = _File(tmp_path / "out.csv", mode=mode, schema=schema)
    direct, fallback = {"id": "1", "name": ""}, _fallback(id="2", other="x")
    for row in [direct, fallback] if direct_first else [fallback, direct]:
        assert file.write(row) == []
    before = file.path.read_bytes()

    assert file.write({"id": "3", "name": "", "other": "no"}, {"id": "4", "name": "yes"}) == [0]
    assert file.path.read_bytes().startswith(before)
    assert file.rows()[-1] == _full(id="4", name="yes", other="")
    assert len(file.rows()) == 3


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("custom", [False, True])
def test_first_direct_row_after_fallback_sets_flexible_extras(tmp_path: Path, mode: str, custom: bool) -> None:
    headers = {"id": "ID", "name": "Name", "extra": "Extra"} if custom else None
    file = _File(tmp_path / "out.csv", mode=mode, schema=_FLEXIBLE, headers=headers)
    assert file.write(_fallback(id="1", other="x")) == []
    assert file.write(_fallback(id="2", more="y")) == []
    assert file.write({"id": "3", "name": "c", "extra": ""}, {"id": "4", "name": "d"}) == []
    assert file.write({"id": "5", "name": "e", "extra": "z"}, {"id": "6", "name": "f", "more": "no"}) == [1]
    assert [row["Extra" if custom else "extra"] for row in file.rows()] == ["", "", "", "", "z"]
    assert [row["other"] for row in file.rows()] == ["x", "", "", "", ""]


@pytest.mark.parametrize("schema", [_OBSERVED, _FLEXIBLE], ids=["observed", "flexible"])
@pytest.mark.parametrize("fallback", [None, "other", "extra"])
@pytest.mark.parametrize("custom", [False, True])
def test_sparse_after_encoding_refusal(tmp_path: Path, schema: dict[str, Any], fallback: str | None, custom: bool) -> None:
    headers = {"id": "ID", "name": "Name", "extra": "Extra"} if custom else None
    file = _File(tmp_path / "out.csv", mode="append", schema=schema, encoding="ascii", headers=headers)
    sparse = {"id": "2", "name": "b"}
    assert file.write({"id": "1", "name": "a", "extra": "é"}, sparse) == [0]
    if fallback:
        assert file.write(_fallback(id="9", **{fallback: "from fallback"})) == []
    before = file.path.read_bytes()
    refused = file.write({"id": "3", "name": "c", "extra": "kept"}, {"id": "4", "name": "d"})
    assert refused == [0]
    assert file.path.read_bytes().startswith(before)
    expected = [("2", "")]
    if fallback:
        expected.append(("9", "from fallback" if fallback == "extra" else ""))
    expected.append(("4", ""))
    extra = "Extra" if custom else "extra"
    rows = file.rows()
    assert (extra in rows[0]) == (fallback == "extra")
    assert [(row["ID" if custom else "id"], row.get(extra, "")) for row in rows] == expected


def test_only_a_writable_fallback_can_add_the_refused_column(tmp_path: Path) -> None:
    file = _File(tmp_path / "out.csv", mode="append", encoding="ascii")
    assert file.write({"id": "1", "extra": "é"}, {"id": "2"}) == [0]
    assert file.write(_fallback(id="3", other="first")) == []
    assert "extra" not in file.rows()[0]
    assert file.write(_fallback(id="4", extra="later")) == []
    assert file.write({"id": "5", "extra": "refused"}, {"id": "6"}) == [0]
    assert [(row["id"], row["extra"]) for row in file.rows()] == [("2", ""), ("3", ""), ("4", "later"), ("6", "")]


@pytest.mark.parametrize("header_exists", [False, True])
def test_unmapped_first_direct_extra(tmp_path: Path, header_exists: bool) -> None:
    file = _File(tmp_path / "out.csv", mode="append", schema=_FLEXIBLE, headers={"id": "ID", "name": "Name"})
    rows = [{"id": "2", "name": "b", "extra": "e"}, {"id": "3", "name": "c"}]
    if not header_exists:
        assert file.write(*rows) == [0]
        assert file.rows() == [{"ID": "3", "Name": "c"}]
        return
    assert file.write(_fallback(id="1", other="x")) == []
    assert file.write(*rows) == [0]
    assert [(row["ID"], row["Name"], row["other"]) for row in file.rows()] == [("1", "", "x"), ("3", "c", "")]


@pytest.mark.parametrize("custom", [False, True])
def test_a_real_field_ending_in_fallback_keeps_its_values(tmp_path: Path, custom: bool) -> None:
    headers = {"id": "x", "x__fallback": "Real"} if custom else None
    file = _File(tmp_path / "out.csv", mode="append", headers=headers)
    assert file.write({"id": "1", "x__fallback": "first"}) == []
    assert file.write(_fallback(id="2", x="diverted")) == []
    assert file.write({"id": "3", "x__fallback": "last"}) == []
    real, other = ("Real", "x__fallback") if custom else ("x__fallback", "x")
    assert [(row[real], row[other]) for row in file.rows()] == [("first", ""), ("", "diverted"), ("last", "")]


@pytest.mark.parametrize("mode", ["write", "append"])
def test_two_unmapped_fallback_fields_needing_the_same_label_cost_only_the_row(tmp_path: Path, mode: str) -> None:
    file = _File(tmp_path / "out.csv", mode=mode, schema=_FIXED, headers={"id": "ID", "name": "x"})
    assert file.write({"id": "1", "name": "a"}) == []
    assert file.write(_fallback(id="2", x="left", x__fallback="right", note="bad"), _fallback(id="3", x="good")) == [0]
    assert "note" not in file.rows()[0]
    assert [(row["ID"], row["x"], row["x__fallback"]) for row in file.rows()] == [("1", "a", ""), ("3", "", "good")]


def test_append_refuses_a_repeated_column_without_changing_the_file(tmp_path: Path) -> None:
    file = _File(tmp_path / "out.csv", mode="append")
    before = b"id,name,name\n1,a,b\n"
    file.path.write_bytes(before)
    assert not CSVSink(file.options).validate_output_target().valid
    with pytest.raises(ValueError, match="unique"):
        file.write({"id": "2", "name": "c"})
    assert file.path.read_bytes() == before


def test_append_keeps_an_existing_direct_prefix_when_a_fallback_arrives_first(tmp_path: Path) -> None:
    file = _File(tmp_path / "out.csv", mode="append")
    file.path.write_bytes(b"id,name\n0,\n")
    assert file.write(_fallback(id="1", other="x")) == []
    # This output found a file, so the whole current header stays open.
    # A field outside that header must still be refused.
    assert file.write({"id": "2", "name": "c"}, {"id": "3", "other": "yes"}, {"id": "4", "absent": "no"}) == [2]
    assert [(row["id"], row["name"], row["other"]) for row in file.rows()] == [
        ("0", "", ""),
        ("1", "", "x"),
        ("2", "c", ""),
        ("3", "", "yes"),
    ]


@pytest.mark.parametrize("fallback_first", [False, True])
def test_existing_flexible_header_limits_new_fields_in_either_order(tmp_path: Path, fallback_first: bool) -> None:
    file = _File(tmp_path / "out.csv", mode="append", schema=_FLEXIBLE)
    file.path.write_text("id,name,__diversion_reason,__diverted_from,__diversion_timestamp\n0,,r,out,t\n")
    fallback = _fallback(id="1")
    if fallback_first:
        assert file.write(fallback) == []
    assert file.write({"id": "2", "name": "a", "extra": "new"}, {"id": "3", "name": "b"}) == [0]
    if not fallback_first:
        assert file.write(fallback) == []
    assert sorted((row["id"], row["name"]) for row in file.rows()) == [("0", ""), ("1", ""), ("3", "b")]
    assert "extra" not in file.rows()[0]


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("schema", [_OBSERVED, _FLEXIBLE, _FIXED], ids=["observed", "flexible", "fixed"])
@pytest.mark.parametrize("direct_first", [True, False], ids=["direct_first", "fallback_first"])
def test_both_kinds_of_rows_are_in_the_file_in_every_mode(tmp_path: Path, mode: str, schema: dict[str, Any], direct_first: bool) -> None:
    file = _File(tmp_path / "out.csv", mode=mode, schema=schema)
    direct, fallback = {"id": "1", "name": "a"}, _fallback(id="2", other="x")

    refused = [file.write(*rows) for rows in ([[direct], [fallback]] if direct_first else [[fallback], [direct]])]
    refused.append(file.write({"id": "3", "name": "c"}))

    assert refused == [[], [], []]
    expected = [
        _full(id="1", name="a", other=""),
        _full(id="2", other="x", **_WHY_TEXT),
    ]
    assert file.rows() == [*(expected if direct_first else reversed(expected)), _full(id="3", name="c", other="")]
    if direct_first or mode == "write" or schema is not _OBSERVED:
        assert file.path.read_text().splitlines()[0].startswith("id,name,")


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("direct_first", [True, False], ids=["direct_first", "fallback_first"])
def test_a_direct_row_with_a_new_field_is_still_refused(tmp_path: Path, mode: str, direct_first: bool) -> None:
    file = _File(tmp_path / "out.csv", mode=mode)
    direct, fallback = {"id": "1", "name": "a"}, _fallback(id="2", other="x")
    for row in [direct, fallback] if direct_first else [fallback, direct]:
        assert file.write(row) == []

    assert file.write({"id": "3", "name": "c"}, {"id": "4", "extra": "no"}) == [1]

    assert [row["id"] for row in file.rows()] == (["1", "2", "3"] if direct_first else ["2", "1", "3"])
    assert "extra" not in file.rows()[0]


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("direct_first", [True, False], ids=["direct_first", "fallback_first"])
def test_a_later_write_that_starts_with_a_new_field_adds_no_column(tmp_path: Path, mode: str, direct_first: bool) -> None:
    file = _File(tmp_path / "out.csv", mode=mode)
    direct, fallback = {"id": "1", "name": "a"}, _fallback(id="2", other="x")
    for row in [direct, fallback] if direct_first else [fallback, direct]:
        assert file.write(row) == []
    header = file.path.read_text().splitlines()[0]

    # The earlier direct row has decided the direct columns, also when the new row is the first one of its write.
    assert file.write({"id": "3", "extra": "no"}, {"id": "4", "name": "d"}) == [0]

    assert file.path.read_text().splitlines()[0] == header
    assert [row["id"] for row in file.rows()] == (["1", "2", "4"] if direct_first else ["2", "1", "4"])


@pytest.mark.parametrize("mode", ["write", "append"])
def test_a_direct_row_of_a_fixed_schema_may_not_use_a_fallback_column(tmp_path: Path, mode: str) -> None:
    file = _File(tmp_path / "out.csv", mode=mode, schema=_FIXED)
    assert file.write({"id": "1", "name": "a"}) == []
    assert file.write(_fallback(id="2", other="x")) == []

    # The file has the column ``other``, but only for rows that another output refused.
    assert file.write({"id": "3", "name": "c", "other": "no"}, {"id": "4", "name": "d"}) == [0]

    assert file.rows() == [
        _full(id="1", name="a", other=""),
        _full(id="2", other="x", **_WHY_TEXT),
        _full(id="4", name="d", other=""),
    ]


@pytest.mark.parametrize("mode", ["write", "append"])
def test_fallback_rows_of_two_outputs_with_different_fields_fit_one_file(tmp_path: Path, mode: str) -> None:
    file = _File(tmp_path / "out.csv", mode=mode)

    assert file.write(_fallback(id="1", left="l")) == []
    assert file.write(_fallback(id="2", right="r"), _fallback(id="3", third="t")) == []

    assert [(row["id"], row["left"], row["right"], row["third"]) for row in file.rows()] == [
        ("1", "l", "", ""),
        ("2", "", "r", ""),
        ("3", "", "", "t"),
    ]


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("direct_first", [True, False], ids=["direct_first", "fallback_first"])
def test_mapped_headers_name_the_columns_they_map(tmp_path: Path, mode: str, direct_first: bool) -> None:
    headers = {"id": "ID", "name": "other", "__diverted_from": "Refused by"}
    file = _File(tmp_path / "out.csv", mode=mode, headers=headers, schema=_FIXED)
    direct, fallback = {"id": "1", "name": "a"}, _fallback(id="2", other="x")
    for row in [direct, fallback, direct] if direct_first else [fallback, direct, fallback]:
        assert file.write(row) == []

    header = file.path.read_text().splitlines()[0].split(",")
    # ``name`` is shown as "other", so the field ``other`` needs a name of its own.
    assert header[:2] == ["ID", "other"]
    assert sorted(header[2:]) == sorted(["other__fallback", "__diversion_reason", "Refused by", "__diversion_timestamp"])
    by_id = {row["ID"]: row for row in file.rows()}
    assert (by_id["1"]["other"], by_id["1"]["other__fallback"], by_id["1"]["Refused by"]) == ("a", "", "")
    assert (by_id["2"]["other"], by_id["2"]["other__fallback"], by_id["2"]["Refused by"]) == ("", "x", "out")


@pytest.mark.parametrize(
    ("text", "delimiter", "encoding", "earlier"),
    [
        pytest.param("id,name\n1,a\n2,b\n", ",", "utf-8", [("1", "a"), ("2", "b")], id="plain"),
        pytest.param('id,name\r\n1,"two\nlines"\r\n2,"a, ""b"""\r\n', ",", "utf-8", [("1", "two\nlines"), ("2", 'a, "b"')], id="quoted"),
        pytest.param("id,name\n1,a", ",", "utf-8", [("1", "a")], id="no_newline_at_the_end"),
        pytest.param('id,name\n1,"a\n', ",", "utf-8", None, id="open_quote_at_the_end"),
        pytest.param("id,name\n1,a,b\n", ",", "utf-8", None, id="more_cells_than_columns"),
        pytest.param("id,name\n1\n", ",", "utf-8", [("1", "")], id="fewer_cells_than_columns"),
        pytest.param("id,name\n\n1,a\n", ",", "utf-8", [("1", "a")], id="blank_line"),
        pytest.param("id;name\n1;a,b\n", ";", "utf-8", [("1", "a,b")], id="semicolon"),
        pytest.param("id\tname\n1\t\n", "\t", "utf-8", [("1", "")], id="tab_and_empty_last_cell"),
        pytest.param("id,name\n1,\u00e9\n", ",", "latin-1", [("1", "\u00e9")], id="latin-1"),
        pytest.param("id,name\n1,\u00e9\n", ",", "utf-8-sig", [("1", "\u00e9")], id="byte_order_mark"),
        pytest.param("id,name\n1,\u00e9\n", ",", "utf-16", [("1", "\u00e9")], id="utf-16"),
        pytest.param("id,name\n1," + "x" * 200_000 + "\n", ",", "utf-8", [("1", "x" * 200_000)], id="cell_over_the_reader_limit"),
    ],
)
def test_append_widens_an_earlier_file_and_keeps_its_records(
    tmp_path: Path, text: str, delimiter: str, encoding: str, earlier: list[tuple[str, str]] | None
) -> None:
    path = tmp_path / "out.csv"
    before = text.encode(encoding)
    path.write_bytes(before)
    limit = csv.field_size_limit()
    file = _File(path, mode="append", delimiter=delimiter, encoding=encoding)

    if earlier is None:
        with pytest.raises(ValueError, match="cannot get further columns"):
            file.write(_fallback(id="9", other="x"))
        assert path.read_bytes() == before
        assert sorted(tmp_path.iterdir()) == [path]
        return

    # Until the one replacement at the end the old file is the whole file.
    sink, plan, _members = file.plan(_fallback(id="9", other="x"))
    assert path.read_bytes() == before
    sink.commit_effect(plan, _CTX)

    assert csv.field_size_limit() == limit
    csv.field_size_limit(300_000)
    try:
        rows = file.rows(delimiter=delimiter, encoding=encoding)
    finally:
        csv.field_size_limit(limit)
    assert [(row["id"], row["name"]) for row in rows] == [*earlier, ("9", "")]
    assert rows[-1] == _full(id="9", other="x", **_WHY_TEXT)
    assert all(row[name] == "" for row in rows[:-1] for name in ("other", *_WHY))
    # One byte order mark, at the start.
    assert path.read_bytes().decode(encoding).count("\ufeff") == 0


@pytest.mark.parametrize("schema", [_OBSERVED, _FLEXIBLE, _FIXED], ids=["observed", "flexible", "fixed"])
@pytest.mark.parametrize(
    ("blank", "header"),
    [("\n", "id,name\n1,a\n"), ("\r\n\r\n", "id,name\r\n1,a\r\n"), ("\n\n", "")],
    ids=["one_blank_line", "two_blank_lines", "blank_lines_only"],
)
def test_append_finds_the_header_below_blank_lines(tmp_path: Path, schema: dict[str, Any], blank: str, header: str) -> None:
    """The CSV source reads such a file, so an output that appends to it reads its header the same way."""
    path = tmp_path / "out.csv"
    path.write_bytes((blank + header).encode())
    file = _File(path, mode="append", schema=schema)
    assert CSVSink(file.options).validate_output_target().valid

    assert file.write({"id": "2", "name": "b"}) == []
    # A file with a record keeps its text to the byte; blank lines alone are no record.
    assert path.read_bytes().decode() == (f"{blank}{header}2,b\r\n" if header else "id,name\r\n2,b\r\n")

    assert file.write(_fallback(id="3", other="x")) == []
    text = path.read_bytes().decode()
    assert text.startswith(blank) == bool(header)
    rows = list(csv.DictReader(io.StringIO(text.lstrip("\r\n"), newline=""), strict=True))
    earlier = [_full(id="1", name="a", other="")] if header else []
    assert rows == [*earlier, _full(id="2", name="b", other=""), _full(id="3", other="x", **_WHY_TEXT)]


def test_a_fixed_schema_refuses_another_header_below_a_blank_line(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    path.write_bytes(b"\nid,city\n1,a\n")

    assert not CSVSink({"path": str(path), "schema": _FIXED, "mode": "append"}).validate_output_target().valid


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_second_write_after_widening_a_marked_file(tmp_path: Path, encoding: str) -> None:
    file = _File(tmp_path / "out.csv", mode="append", encoding=encoding)
    file.path.write_bytes("\ufeffid,name\n0,z\n".encode(encoding))
    assert file.write(_fallback(id="1", name="a")) == []
    assert file.write({"id": "2", "name": "b"}) == []

    assert file.path.read_bytes().decode(encoding).startswith("\ufeff")
    assert file.rows(encoding="utf-8-sig" if encoding == "utf-8" else encoding.rsplit("-", 1)[0]) == [
        _full(id="0", name="z"),
        _full(id="1", name="a", **_WHY_TEXT),
        _full(id="2", name="b"),
    ]


@pytest.mark.parametrize("schema", [_OBSERVED, _FLEXIBLE, _FIXED], ids=["observed", "flexible", "fixed"])
def test_the_next_run_appends_direct_rows_to_a_widened_file(tmp_path: Path, schema: dict[str, Any]) -> None:
    path = tmp_path / "out.csv"
    first_run = _File(path, mode="append", schema=schema)
    first_run.write({"id": "1", "name": "a"})
    first_run.write(_fallback(id="2", other="x"))
    before = path.read_bytes()

    next_run = _File(path, mode="append", schema=schema)
    assert CSVSink(next_run.options).validate_output_target().valid
    assert next_run.write({"id": "3", "name": "c"}) == []

    assert path.read_bytes().startswith(before)
    assert next_run.rows()[-1] == _full(id="3", name="c", other="")


@pytest.mark.parametrize(
    "header",
    [
        "id,name,other",
        "id,name,other,__diverted_from",
        "name,id,__diversion_reason,__diverted_from,__diversion_timestamp",
        "__diversion_reason,__diverted_from,__diversion_timestamp,id,name",
    ],
)
def test_a_header_that_is_not_ours_is_still_refused(tmp_path: Path, header: str) -> None:
    path = tmp_path / "out.csv"
    path.write_text(header + "\n")
    file = _File(path, mode="append", schema=_FIXED)

    assert not CSVSink(file.options).validate_output_target().valid
    for row in ({"id": "3", "name": "c"}, _fallback(id="2", other="x")):
        with pytest.raises(ValueError, match="incompatible"):
            file.write(row)
    assert path.read_text() == header + "\n"
