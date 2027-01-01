"""CSV append preserves rows across effects, outputs, runs and restarts."""

from __future__ import annotations

import csv
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.engine.executors.sink_effects import SinkEffectExecutionSeam
from tests.integration.cli.test_output_shared_with_fallback import _settings
from tests.integration.cli.test_resume_finishes_open_writes_first import (
    _AFTER_STOP,
    _BEFORE_STOP,
    _COMMITTED,
    _fallback_pipeline,
    _stop_and_die,
)

runner = CliRunner()
_FIELDS = '["id: int", "dest: str", "name: str"]'
_WIDENED = "id,dest,name,__diversion_reason,__diverted_from,__diversion_timestamp\n"


def _rows(root: Path) -> list[dict[str, str]]:
    with (root / "aux.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, strict=True))
    assert all(None not in row and None not in row.values() for row in rows)
    return rows


def _run(settings: Path, *, expected: int = 0) -> None:
    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == expected, result.output


@pytest.mark.parametrize("order", [("aux", "out"), ("out", "aux")])
@pytest.mark.parametrize("headers", ["normalized", "original"])
def test_same_settings_append_twice(tmp_path: Path, order: tuple[str, str], headers: str) -> None:
    settings = _settings(tmp_path, "csv", "append", "append_or_create", order=order, aux_options=f"headers: {headers}")
    _run(settings)
    first = _rows(tmp_path)
    _run(settings)
    rows = _rows(tmp_path)
    assert rows[:4] == first
    for batch in (first, rows[4:]):
        assert sorted((row["name"], row["__diverted_from"]) for row in batch) == [
            ("café", "out"),
            ("direct0", ""),
            ("direct1", ""),
            ("über", "out"),
        ]


@pytest.mark.parametrize("encoding", ["iso2022_jp", "hz", "utf-7"])
def test_shifted_heading_and_rows_across_runs(tmp_path: Path, encoding: str) -> None:
    from tests.integration.cli.test_append_targets import config, route_failure, row, run, seed_csv

    path = seed_csv(tmp_path, [row(0, "aux", "old")])
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\r"))
    headers = {"id": "id", "dest": "dest", "name": "name", "extra": "名"}
    for number in (1, 2):
        rows = [row(4, "out", "ok"), row("bad", "aux", "雪", extra=str(number))]
        cfg = config(tmp_path, rows, append=True, encoding=encoding, headers=headers)
        route_failure(cfg, "source")
        result = run(tmp_path, cfg)
        assert result.exit_code == 1, result.output
        assert path.read_bytes().decode(encoding) == "id,dest,name,名\r0,aux,old,\r" + "".join(
            f"bad,aux,雪,{i}\r\n" for i in range(1, number + 1)
        )


@pytest.mark.parametrize("mode", ["fixed", "flexible", "observed"])
def test_only_fallback_rows_in_both_runs(tmp_path: Path, mode: str) -> None:
    fields = "" if mode == "observed" else f", fields: {_FIELDS}"
    settings = _settings(
        tmp_path, "csv", "append", "append_or_create", order=("out", "aux"), aux_options=f"schema: {{mode: {mode}{fields}}}"
    )
    (tmp_path / "in.csv").write_text("id,dest,name\n1,out,café\n2,out,plain\n", encoding="utf-8")
    _run(settings)
    _run(settings)
    assert [(row["id"], row["name"], row["__diverted_from"]) for row in _rows(tmp_path)] == [("1", "café", "out")] * 2


def _quarantine_settings(root: Path, *, shared: bool = False, custom: bool = False, fallback: bool = True) -> Path:
    rows = [
        {"id": "1bad", "dest": "aux", "name": "raw"} if custom else {"id": 1, "dest": "aux"},
        {"id": 2, "dest": "aux", "name": "good2"},
        {"id": 3, "dest": "aux", "name": "good3"},
        {"id": 4, "dest": "out", "name": "café" if fallback else "cafe"},
    ]
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    headers = ", headers: {id: ID, dest: Destination}" if custom else ""
    options = f"{{path: {root}/aux.csv, mode: append, collision_policy: append_or_create, schema: {{mode: observed}}{headers}}}"
    direct = "good" if shared else "aux"
    good = f"  good: {{plugin: csv, on_write_failure: discard, options: {options}}}" if shared else ""
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: json
    on_success: gate_in
    options:
      path: {root}/in.jsonl
      format: jsonl
      schema: {{mode: fixed, fields: {_FIELDS}}}
      on_validation_failure: aux
gates:
  - name: split
    input: gate_in
    condition: "row['dest'] == 'aux'"
    on_error: discard
    routes: {{'true': {direct}, 'false': out}}
sinks:
  out: {{plugin: csv, on_write_failure: aux, options: {{path: {root}/out.csv, encoding: ascii, schema: {{mode: observed}}}}}}
  aux: {{plugin: csv, on_write_failure: discard, options: {options}}}
{good}
landscape: {{url: "sqlite:///{root}/audit.db"}}
payload_store: {{base_path: {root}/payloads}}
""",
        encoding="utf-8",
    )
    return settings


@pytest.mark.parametrize(("custom", "fallback"), [(False, False), (False, True), (True, True)])
def test_quarantine_and_good_rows_use_existing_columns(tmp_path: Path, custom: bool, fallback: bool) -> None:
    key, dest = ("ID", "Destination") if custom else ("id", "dest")
    # Under custom headers the file also has an unmapped column absent
    # from every incoming row. Its original value must stay in place.
    existing = f"{key},{dest},name,Extra\n0,aux,earlier,keep\n" if custom else "id,dest,name\n0,aux,earlier\n"
    (tmp_path / "aux.csv").write_text(existing, encoding="utf-8")
    _run(_quarantine_settings(tmp_path, custom=custom, fallback=fallback), expected=1)
    quarantine = ("1bad", "aux", "raw") if custom else ("1", "aux", "")
    expected = [("0", "aux", "earlier"), quarantine, ("2", "aux", "good2"), ("3", "aux", "good3")]
    if fallback:
        expected.append(("4", "out", "café"))
    rows = _rows(tmp_path)
    assert sorted((row[key], row[dest], row["name"]) for row in rows) == expected
    if custom:
        assert [row["Extra"] for row in rows] == ["keep", "", "", "", ""]


@pytest.mark.parametrize("quarantine_second", [False, True])
def test_a_row_that_cannot_be_written_opens_no_column_for_later_rows(tmp_path: Path, quarantine_second: bool) -> None:
    settings = _quarantine_settings(tmp_path)
    config = yaml.safe_load(settings.read_text())
    if not quarantine_second:
        # Let the row without a name arrive through the gate and set the ordinary columns.
        config["sources"]["rows"]["options"]["schema"] = {"mode": "flexible", "fields": ["id: int", "dest: str"]}
    config["sinks"]["aux"]["options"]["encoding"] = "ascii"
    config["sinks"]["out"]["on_write_failure"] = "discard"
    settings.write_text(yaml.safe_dump(config, sort_keys=False))
    rows = [
        {"id": "bad", "dest": "aux", "name": "café"},
        {"id": 5, "dest": "aux"},
        {"id": 2, "dest": "aux", "name": "good2"},
        {"id": 3, "dest": "aux", "name": "good3"},
    ]
    (tmp_path / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    _run(settings, expected=1)
    written = (tmp_path / "aux.csv").read_text(encoding="ascii")
    if quarantine_second:
        # The first ordinary row can still introduce name after a quarantine row.
        assert written == "dest,id,name\naux,5,\naux,2,good2\naux,3,good3\n"
    else:
        assert written == "dest,id\naux,5\n"
    with closing(sqlite3.connect(tmp_path / "audit.db")) as conn:
        assert conn.execute("SELECT count(*) FROM token_outcomes WHERE completed = 1").fetchone() == (len(rows),)
        errors = [text for (text,) in conn.execute("SELECT error_json FROM node_states WHERE error_json IS NOT NULL")]
    assert sum("CSV encoding (ascii) failed" in text for text in errors) == 1
    assert sum("fields outside the established columns: name" in text for text in errors) == (0 if quarantine_second else 2)


def test_two_outputs_share_a_new_file(tmp_path: Path) -> None:
    _run(_quarantine_settings(tmp_path, shared=True), expected=1)
    assert [(row["id"], row["name"], row["__diverted_from"]) for row in _rows(tmp_path)] == [
        ("4", "café", "out"),
        ("1", "", ""),
        ("2", "good2", ""),
        ("3", "good3", ""),
    ]


@pytest.mark.parametrize("existing", ["new", "plain", "widened"])
def test_resume_after_publishing_fallback_before_finalizing(tmp_path: Path, existing: str) -> None:
    root = tmp_path / "run"
    settings = _fallback_pipeline(
        root, _BEFORE_STOP + _AFTER_STOP, order=("out", "aux"), mode="append", collision_policy="append_or_create"
    )
    if existing == "plain":
        (root / "aux.csv").write_text("id,dest,name\n99,out,earlier\n", encoding="utf-8")
    if existing == "widened":
        (root / "aux.csv").write_text(_WIDENED + "99,out,earlier,r,out,t\n", encoding="utf-8")
    run_id, _ = _stop_and_die(root, settings, stop_after=len(_BEFORE_STOP), seam=_COMMITTED, nth=2)
    before = _rows(root)
    assert before[-1]["name"] == "café"
    result = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])
    assert result.exit_code == 0, result.output
    rows = _rows(root)
    assert rows[: len(before)] == before
    assert sorted(row["name"] for row in rows) == sorted(
        ["café", "über", "direct0", "direct1"] + (["earlier"] if existing != "new" else [])
    )


def test_two_empty_header_cells_keep_their_positions(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "csv", "append", "append_or_create", order=("aux", "out"))
    path = tmp_path / "aux.csv"
    path.write_text("id,dest,name,,\n9,aux,earlier,left,right\n", encoding="utf-8")
    _run(settings)
    with path.open(encoding="utf-8", newline="") as stream:
        header, earlier, *rows = csv.reader(stream, strict=True)
    assert header[:5] == ["id", "dest", "name", "", ""]
    assert earlier[:5] == ["9", "aux", "earlier", "left", "right"]
    assert [row[2] for row in rows] == ["direct0", "direct1", "café", "über"]
    assert all(len(row) == len(header) for row in (earlier, *rows))


def test_identity_mappings_preserve_fallback_names(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        "csv",
        "append",
        "append_or_create",
        order=("aux", "out"),
        aux_options="headers: {id: ID, name: Name, dest: Destination, x__fallback: x__fallback, __diverted_from: __diverted_from}",
    )
    _run(settings)
    assert [(row["Name"], row["__diverted_from"]) for row in _rows(tmp_path)] == [
        ("direct0", ""),
        ("direct1", ""),
        ("café", "out"),
        ("über", "out"),
    ]


@pytest.mark.parametrize("command", ["run", "validate", "resume", "join"])
def test_collision_names_output_and_column_before_start(tmp_path: Path, command: str) -> None:
    settings = _settings(
        tmp_path,
        "csv",
        "append",
        "append_or_create",
        order=("aux", "out"),
        aux_options="headers: {id: x__fallback, name: Name, dest: x}",
    )
    args = [command, "--settings", str(settings)]
    if command in {"resume", "join"}:
        args.append("a" * 32)
    if command in {"run", "resume"}:
        args.append("--execute")
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert all(part in result.output for part in ("aux", "id", "x__fallback", "reserved")), result.output
    assert not (tmp_path / "aux.csv").exists()
    assert not (tmp_path / "audit.db").exists()
    if command in {"run", "validate"}:
        assert "Change headers['id']" in result.output
        config = yaml.safe_load(settings.read_text())
        config["sinks"]["aux"]["options"]["headers"]["id"] = "ID"
        settings.write_text(yaml.safe_dump(config, sort_keys=False))
        corrected = runner.invoke(app, args)
        assert corrected.exit_code == 0, corrected.output


@pytest.mark.parametrize("shared", [False, True], ids=["own", "shared"])
@pytest.mark.parametrize(
    "seam",
    [
        SinkEffectExecutionSeam.AFTER_RESERVATION,
        SinkEffectExecutionSeam.AFTER_PREPARATION_CLAIM,
        SinkEffectExecutionSeam.AFTER_INSPECTION,
        SinkEffectExecutionSeam.AFTER_PLAN_CAS,
        SinkEffectExecutionSeam.BEFORE_EFFECT,
        SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN,
        SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE,
        SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE,
    ],
)
def test_resume_at_first_fallback_publication(tmp_path: Path, shared: bool, seam: SinkEffectExecutionSeam) -> None:
    root = tmp_path / "run"
    settings = _fallback_pipeline(
        root,
        [*_BEFORE_STOP, ("aux", "direct0"), ("aux", "direct1")],
        order=("out", "aux"),
        mode="append",
        collision_policy="append_or_create",
    )
    if shared:
        config = yaml.safe_load(settings.read_text())
        config["sinks"]["good"] = dict(config["sinks"]["aux"])
        config["gates"][0]["routes"]["true"] = "good"
        settings.write_text(yaml.safe_dump(config, sort_keys=False))
    run_id, _ = _stop_and_die(root, settings, stop_after=2, seam=seam, nth=2)
    result = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])
    assert result.exit_code == 0, result.output
    assert [(row["id"], row["name"], row["__diverted_from"]) for row in _rows(root)] == [
        ("1", "café", "out"),
        ("2", "direct0", ""),
        ("3", "direct1", ""),
    ]
