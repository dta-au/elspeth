"""Fallback outputs keep each refused row's fields alongside the generated values."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

import elspeth
from elspeth.cli import app
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import runs_table, token_outcomes_table
from tests.fixtures.landscape import make_factory
from tests.integration.pipeline.quarantine_resume_matrix import lapse_crashed_leases

REASON, FROM, WHEN = "__diversion_reason", "__diverted_from", "__diversion_timestamp"
NAMES = (REASON, FROM, WHEN)
OWN = "THE USER'S OWN WORDS"
SUFFIX = "__fallback"
type Row = dict[str, Any]


@pytest.fixture(autouse=True)
def _isolate_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path / "spool"))


def _settings(cfg: dict[str, Any]) -> Path:
    path = Path.cwd() / "settings.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


def _run(cfg: dict[str, Any], *, resume: str | None = None, expected_exit: int = 0) -> str:
    args = ["resume", resume] if resume else ["run", "--format", "json"]
    result = CliRunner().invoke(app, ["--no-dotenv", *args, "--execute", "--settings", str(_settings(cfg))])
    assert result.exit_code == expected_exit, f"{result.output}\n{result.exception!r}"
    return result.stdout


def _config(
    root: Path, fmt: str, how: str, mapping: dict[str, str], rows: list[Row], *, append: bool = False, snapshot: bool = False
) -> dict[str, Any]:
    source = root / "in.jsonl"
    source.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    src: dict[str, Any] = {"path": str(source), "format": "jsonl", "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    if snapshot:
        src["snapshot_for_resume"] = True
    aux: dict[str, Any] = {"path": str(root / f"aux.{fmt}"), "schema": {"mode": "observed"}}
    if fmt != "csv":
        aux["format"] = fmt
    if append:
        aux.update(mode="append", collision_policy="append_or_create")
    cfg: dict[str, Any] = {
        "sources": {"rows": {"plugin": "json", "on_success": "out" if how == "source" else "m", "options": src}},
        "sinks": {
            "out": {
                "plugin": "csv",
                "on_write_failure": "aux",
                "options": {"path": str(root / "out.csv"), "encoding": "ascii", "schema": {"mode": "observed"}},
            },
            "aux": {"plugin": "csv" if fmt == "csv" else "json", "options": aux, "on_write_failure": "discard"},
        },
        "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
        "payload_store": {"base_path": str(root / "payloads")},
    }
    if how == "source":
        src["field_mapping"] = mapping
    else:
        cfg["transforms"] = [
            {
                "name": "mv",
                "plugin": "field_mapper",
                "input": "m",
                "on_success": "out",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}, "mapping": mapping},
            }
        ]
    return cfg


def _unique(pairs: list[tuple[str, Any]]) -> Row:
    assert len(dict(pairs)) == len(pairs), "duplicate JSON name"
    return dict(pairs)


def _read(path: Path) -> list[Row]:
    if path.suffix == ".csv":
        with path.open(encoding="utf-8", newline="") as stream:
            header, *body = csv.reader(stream, strict=True)
        assert len(header) == len(set(header)), header
        return [dict(zip(header, row, strict=True)) for row in body]
    if path.suffix == ".json":
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    return [json.loads(line, object_pairs_hook=_unique) for line in path.read_text(encoding="utf-8").splitlines()]


def _pair() -> list[Row]:
    return [{"id": i, "name": name, "why": OWN + str(i)} for i, name in ((1, "ok"), (2, "é"))]


def _summary(output: str) -> dict[str, Any]:
    events = [json.loads(line) for line in output.splitlines()]
    (summary,) = [event for event in events if event["event"] == "run_completed"]
    assert events[-1]["event"] == "execution_result"
    assert events[-1]["run_id"] == summary["run_id"]
    return summary


def _assert_fallback(row: Row, expected: Row, *, generated: tuple[str, ...] = NAMES, padding: tuple[str, ...] = ()) -> None:
    for key, value in expected.items():
        if key == "id":
            assert str(row[key]) == str(value)
        else:
            assert row[key] == value
    assert set(expected).isdisjoint(generated)
    assert set(row) == set(expected) | set(generated) | set(padding)
    assert all(row[k] == "" for k in padding)
    why, origin, timestamp = (row[key] for key in generated)
    assert origin == "out" and datetime.fromisoformat(timestamp).tzinfo is not None
    assert why.startswith("effect-diversion:") and len(bytes.fromhex(why.removeprefix("effect-diversion:"))) == 32


def _single(root: Path, fmt: str, field: str) -> Row:
    (direct,) = _read(root / "out.csv")
    assert direct == {"id": "1", "name": "ok", field: OWN + "1"}
    (row,) = _read(root / f"aux.{fmt}")
    generated = tuple(k + SUFFIX if k == field else k for k in NAMES)
    _assert_fallback(row, {"id": 2, "name": "é", field: OWN + "2"}, generated=generated)
    return row


@pytest.mark.parametrize("fmt", ["jsonl", "csv", "json"])
@pytest.mark.parametrize("how", ["source", "step"])
@pytest.mark.parametrize("field", ["remark", *NAMES])
def test_handoff(tmp_path: Path, field: str, how: str, fmt: str) -> None:
    _run(_config(tmp_path, fmt, how, {"why": field}, _pair()))
    row = _single(tmp_path, fmt, field)
    if field == "remark":
        # Only the checksum and run time vary in this ordinary handoff.
        expected = {"id": 2, "name": "é", "remark": OWN + "2", REASON: row[REASON], FROM: "out", WHEN: row[WHEN]}
        if fmt == "csv":
            text = ",".join(expected) + "\r\n" + ",".join(map(str, expected.values())) + "\r\n"
        else:
            text = json.dumps([expected]) if fmt == "json" else json.dumps(expected) + "\n"
        assert (tmp_path / f"aux.{fmt}").read_bytes() == text.encode("utf-8")


@pytest.mark.parametrize("value", ["", None])
def test_empty_or_null_field_occupies_its_name(tmp_path: Path, value: str | None) -> None:
    rows = [{"id": 1, "name": "ok"}, {"id": 2, "name": "é", "why": value}]
    _run(_config(tmp_path, "jsonl", "source", {"why": REASON}, rows))
    (row,) = _read(tmp_path / "aux.jsonl")
    _assert_fallback(row, {"id": 2, "name": "é", REASON: value}, generated=(REASON + SUFFIX, FROM, WHEN))


@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
@pytest.mark.parametrize("field", ["remark", REASON])
def test_only_fallback(tmp_path: Path, fmt: str, field: str) -> None:
    # No primary success. Pin both the terminal status and the two actual deliveries.
    plain = {"id": 1, "name": "é"}
    rich = {"id": 2, "name": "é", "why": OWN, "note": "second user value"}
    extra = field + SUFFIX
    cfg = _config(tmp_path, fmt, "source", {"why": field, "note": extra}, [plain, rich])
    cfg["concurrency"] = {"max_workers": 1}
    output = _run(cfg, expected_exit=2)
    assert json.loads(output.splitlines()[-1])["status"] == "failed"
    assert _summary(output)["sent_to_fallback"] == 2
    first, last = _read(tmp_path / f"aux.{fmt}")
    added = (extra + SUFFIX, FROM, WHEN) if field == REASON else NAMES
    padding = (extra, extra + SUFFIX) if field == REASON else (field, extra)
    _assert_fallback(last, {"id": 2, "name": "é", field: OWN, extra: rich["note"]}, generated=added)
    _assert_fallback(first, plain, padding=padding if fmt == "csv" else ())


@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
@pytest.mark.parametrize("schema", ["observed", "fixed"])
@pytest.mark.parametrize("separate_runs", [False, True])
@pytest.mark.parametrize("collision_first", [False, True])
def test_mixed(tmp_path: Path, fmt: str, schema: str, separate_runs: bool, collision_first: bool) -> None:
    ordinary = {"id": 0, "name": "ok", "why": "control"}
    plain = {"id": 1, "name": "é"}
    rich = {"id": 2, "name": "é", "why": OWN}
    rows = [rich, plain] if collision_first else [plain, rich]
    path = tmp_path / f"aux.{fmt}"

    def deliver(batch: list[Row]) -> None:
        cfg = _config(tmp_path, fmt, "source", {"why": REASON}, [ordinary, *batch], append=separate_runs)
        cfg["concurrency"] = {"max_workers": 1}
        if schema == "fixed":
            cfg["sinks"]["aux"]["options"]["schema"] = {"mode": "fixed", "fields": ["id: int", "name: str"]}
        assert _summary(_run(cfg))["sent_to_fallback"] == len(batch)
        assert _read(tmp_path / "out.csv") == [{"id": "0", "name": "ok", REASON: "control"}]

    if separate_runs:
        deliver(rows[:1])
        (prior,) = _read(path)
        deliver(rows[1:])
    else:
        deliver(rows)
    actual = _read(path)
    assert [int(row["id"]) for row in actual] == [row["id"] for row in rows]
    by_id = {int(row["id"]): row for row in actual}
    _assert_fallback(by_id[2], {"id": 2, "name": "é", REASON: OWN}, generated=(REASON + SUFFIX, FROM, WHEN))
    _assert_fallback(by_id[1], plain, padding=(REASON + SUFFIX,) if fmt == "csv" else ())
    if separate_runs:
        assert {key: actual[0][key] for key in prior} == prior
        if fmt == "csv":
            assert list(actual[0])[: len(prior)] == list(prior)
            if not collision_first:
                assert list(actual[0])[len(prior) :] == [REASON + SUFFIX]


@pytest.mark.parametrize("fmt", ["csv", "jsonl", "json"])
def test_independent_names(tmp_path: Path, fmt: str) -> None:
    # Two occupied names for reason, one for origin, only the suffix for time.
    mapping = {"why": REASON, "note": REASON + SUFFIX, "origin": FROM, "extra": WHEN + SUFFIX}
    values = {"why": OWN, "note": "also mine", "origin": "home", "extra": "my clock"}
    rows = [{"id": i, "name": name, **values} for i, name in ((1, "ok"), (2, "é"))]
    _run(_config(tmp_path, fmt, "source", mapping, rows))
    (row,) = _read(tmp_path / f"aux.{fmt}")
    expected = {"id": 2, "name": "é", **{mapping[k]: v for k, v in values.items()}}
    _assert_fallback(row, expected, generated=(REASON + SUFFIX * 2, FROM + SUFFIX, WHEN))


@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
def test_suffix_alone_belongs_to_user(tmp_path: Path, fmt: str) -> None:
    field = REASON + SUFFIX
    cfg = _config(tmp_path, fmt, "source", {"why": field}, _pair())
    # Identity titles, even ones ending in the suffix, must stay literal.
    cfg["sinks"]["aux"]["options"]["headers"] = {"id": "id", "name": "name", field: field}
    _run(cfg)
    _single(tmp_path, fmt, field)


def test_custom_title_collision_refuses_only_the_affected_row(tmp_path: Path) -> None:
    rows = [*_pair(), {"id": 3, "name": "é"}]
    cfg = _config(tmp_path, "jsonl", "source", {"why": REASON}, rows)
    cfg["sinks"]["aux"]["options"]["headers"] = {"id": REASON, "name": "name"}
    result = _summary(_run(cfg, expected_exit=1))
    assert (result["failed"], result["sent_to_fallback"]) == (1, 1)
    (row,) = _read(tmp_path / "aux.jsonl")
    _assert_fallback(row, {REASON: 3, "name": "é"}, generated=(REASON + SUFFIX, FROM, WHEN))


@pytest.mark.parametrize("schema", ["observed", "fixed"])
def test_refused_addition_leaves_no_column(tmp_path: Path, schema: str) -> None:
    # An extra field sends the row to aux. ASCII there refuses just the accented row.
    direct = {"id": 0, "name": "ok"}
    plain = {"id": 1, "name": "plain", "other": "extra"}
    rejected = {"id": 2, "name": "é", "why": OWN}
    fields = {"mode": "fixed", "fields": ["id: int", "name: str"]}

    def send(rows: list[Row], expected_exit: int) -> dict[str, Any]:
        cfg = _config(tmp_path, "csv", "source", {"why": REASON}, [direct, *rows], append=True)
        cfg["sinks"]["out"]["options"]["schema"] = fields.copy()
        aux = cfg["sinks"]["aux"]["options"]
        aux["encoding"] = "ascii"
        if schema == "fixed":
            aux["schema"] = fields.copy()
        return _summary(_run(cfg, expected_exit=expected_exit))

    path = tmp_path / "aux.csv"
    send([plain], 0)
    (prior,) = _read(path)
    result = send([rejected, dict(plain, id=3)], 1)
    assert (result["failed"], result["sent_to_fallback"]) == (1, 1)
    first, last = _read(path)
    assert first == prior
    _assert_fallback(first, plain)
    _assert_fallback(last, dict(plain, id=3))


def _member_hashes(url: str, run: str) -> list[tuple[str, str, str | None]]:
    with LandscapeDB.from_url(url, create_tables=False) as db:
        members = make_factory(db).execution.sink_effects.get_members_for_run(run)
        return sorted((member.role.value, member.payload_hash, member.prepared_disposition) for member in members)


@pytest.mark.parametrize("field", ["remark", REASON])
@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_replay(tmp_path: Path, field: str, mode: str) -> None:
    cfg = _config(tmp_path, "jsonl", "source", {"why": field}, _pair())
    cfg["concurrency"] = {"max_workers": 1}
    run = _summary(_run(cfg))["run_id"]
    paths = [tmp_path / "out.csv", tmp_path / "aux.jsonl"]
    before = [p.read_bytes() for p in paths]
    live = _member_hashes(cfg["landscape"]["url"], run)
    assert ("primary", stable_hash({"id": 2, "name": "é", field: OWN + "2"}), "diverted") in live
    virtual = json.loads(_run(dict(cfg, run_mode=mode, replay_from=run)).splitlines()[-1])["run_id"]
    assert virtual != run and _member_hashes(cfg["landscape"]["url"], virtual) == live
    assert [p.read_bytes() for p in paths] == before
    row = _single(tmp_path, "jsonl", field)
    assert ("failsink", stable_hash(row), "accepted") in live


_STOP_AFTER_REPLACE = """
import os
import sys
from pathlib import Path
from elspeth.cli import app
from elspeth.plugins.sinks import _local_file_effects

remaining = int(sys.argv[3])

def after(path):
    global remaining
    if path == Path(sys.argv[2]):
        remaining -= 1
        if remaining == 0:
            os._exit(137)

_local_file_effects._after_replace = after
app(["--no-dotenv", "run", "--execute", "--settings", sys.argv[1]])
"""


def _interrupt_after_replace(tmp_path: Path, cfg: dict[str, Any], target: Path, *, publication: int = 1) -> str:
    root = Path(elspeth.__file__).resolve().parents[2]
    child = subprocess.run(
        [sys.executable, "-c", _STOP_AFTER_REPLACE, str(_settings(cfg)), str(target), str(publication)],
        cwd=tmp_path,
        env=dict(os.environ, PYTHONPATH=os.pathsep.join((str(root / "src"), str(root / "elspeth-lints/src"))), PYTHONDONTWRITEBYTECODE="1"),
        capture_output=True,
        text=True,
    )
    assert child.returncode == 137, (child.stdout, child.stderr)
    url = cfg["landscape"]["url"]
    with LandscapeDB.from_url(url, create_tables=False) as db:
        with db.connection() as conn:
            run = conn.execute(select(runs_table.c.run_id).where(runs_table.c.status == "running")).scalar_one()
        lapse_crashed_leases(db, run, seat=True)
    return run


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("field", ["remark", REASON])
def test_resume(tmp_path: Path, field: str) -> None:
    cfg = _config(tmp_path, "jsonl", "source", {"why": field}, _pair(), snapshot=True)
    paths = [tmp_path / "out.csv", tmp_path / "aux.jsonl"]
    run = _interrupt_after_replace(tmp_path, cfg, paths[1])
    before = [p.read_bytes() for p in paths]
    url = cfg["landscape"]["url"]
    reserved = _member_hashes(url, run)
    assert sum(role == "failsink" for role, _, _ in reserved) == 1
    _run(cfg, resume=run)
    assert _member_hashes(url, run) == reserved
    assert [p.read_bytes() for p in paths] == before
    row = _single(tmp_path, "jsonl", field)
    assert ("failsink", stable_hash(row), "accepted") in reserved


@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
def test_appending_beside_an_earlier_user_column(tmp_path: Path, fmt: str) -> None:
    # Produce the baseline through an ordinary sink. Its existing column belongs to the user.
    mapping = {"why": REASON}
    seed = _config(tmp_path, fmt, "source", mapping, [_pair()[0]])
    seed["sources"]["rows"]["on_success"] = "aux"
    del seed["sinks"]["out"]
    _run(seed)
    path = tmp_path / f"aux.{fmt}"
    (original,) = _read(path)
    assert original[REASON] == OWN + "1"
    _run(_config(tmp_path, fmt, "source", mapping, _pair(), append=True))
    earlier, later = _read(path)
    assert {k: earlier[k] for k in original} == original
    keys = (REASON + SUFFIX, FROM, WHEN)
    _assert_fallback(later, {"id": 2, "name": "é", REASON: OWN + "2"}, generated=keys)
    assert all(earlier.get(key, "") == "" for key in keys)


def _split_config(
    root: Path,
    *,
    rows: list[Row] | None = None,
    source: Path | None = None,
    fmt: str = "csv",
    append: bool = False,
    headers: str = "original",
) -> dict[str, Any]:
    root.mkdir(exist_ok=True)
    cfg = _config(root, fmt, "source", {}, rows or [], append=append, snapshot=True)
    src = cfg["sources"]["rows"]
    src["on_success"] = "g"
    del src["options"]["field_mapping"]
    if source is not None:
        src["plugin"] = "csv"
        del src["options"]["format"]
        src["options"]["path"] = str(source)
    cfg["gates"] = [
        {"name": "split", "input": "g", "condition": "row['dest']", "on_error": "discard", "routes": {"aux": "aux", "out": "out"}}
    ]
    cfg["sinks"]["aux"]["options"]["headers"] = headers
    cfg["sinks"] = {name: cfg["sinks"][name] for name in ("aux", "out")}
    cfg["concurrency"] = {"max_workers": 1}
    return cfg


def _seed(root: Path, *, five: bool = False) -> Path:
    rows: list[Row] = [{"id": 1, "dest": "aux", "name": "d"}, {"id": 2, "dest": "out", "name": "é"}]
    if five:
        rows.extend([{"id": 3, "dest": "aux", "name": "d3"}, {"id": 4, "dest": "out", "name": "ok"}, {"id": 5, "dest": "out", "name": "ü"}])
    else:
        rows[1]["colb"] = "B"
    cfg = _split_config(root, rows=rows, headers="normalized")
    if five:
        # Keep row 4 for the next pass, where the primary output will accept it.
        cfg["gates"][0].update(condition="row['id'] == 2 or row['id'] == 5", routes={"true": "out", "false": "aux"})
    _run(cfg)
    path = root / "aux.csv"
    records = _read(path)
    assert sorted(int(r["id"]) for r in records) == list(range(1, len(rows) + 1))
    if five:
        # Interleave the two routes without altering any of the writer's records.
        header, *lines = path.read_bytes().splitlines(keepends=True)
        ordered = sorted(zip([int(r["id"]) for r in records], lines, strict=True))
        path.write_bytes(header + b"".join(line for _, line in ordered))
    return path


def _check_reingestion(root: Path, source: Path, fmt: str, headers: str, *, copies: int = 1, depth: int = 1) -> None:
    original = {r["id"]: r for r in _read(source)}
    actual = _read(root / f"aux.{fmt}")
    prior = {} if headers == "original" else dict(zip(NAMES, ("diversion_reason", "diverted_from", "diversion_timestamp"), strict=True))
    new = tuple(key + SUFFIX * depth for key in NAMES) if headers == "original" else NAMES
    assert sorted(r["id"] for r in actual) == sorted([key for key in original if key != "4"] * copies)
    for record in actual:
        old = original[record["id"]]
        expected = {prior.get(key, key): value for key, value in old.items()}
        if old["dest"] == "out":
            _assert_fallback(record, expected, generated=new)
            assert record[new[2]] != old[WHEN]
        else:
            assert record == (expected | dict.fromkeys(new, "") if fmt == "csv" else expected)
    if "4" in original:
        assert [r["id"] for r in _read(root / "out.csv")] == ["4"]
    with LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False) as db, db.connection() as conn:
        runs = conn.execute(select(runs_table.c.run_id, runs_table.c.status)).all()
        assert len(runs) == copies
        for run_id, status in runs:
            assert status == "completed"
            outcomes = token_outcomes_table.c
            paths = conn.scalars(select(outcomes.path).where(outcomes.run_id == run_id, outcomes.completed == 1)).all()
            assert len(paths) == len(original)
            assert paths.count("sink_fallback_to_failsink") == sum(r["dest"] == "out" and key != "4" for key, r in original.items())


@pytest.mark.parametrize("headers", ["normalized", "original"])
@pytest.mark.parametrize(("fmt", "append"), [("csv", False), ("csv", True), ("jsonl", False), ("jsonl", True), ("json", False)])
def test_reingest_fallback_csv(tmp_path: Path, fmt: str, append: bool, headers: str) -> None:
    source = _seed(tmp_path / "seed")
    cfg = _split_config(tmp_path, source=source, fmt=fmt, append=append, headers=headers)
    for copy in range(1, 3 if append else 2):
        _run(cfg)
        _check_reingestion(tmp_path, source, fmt, headers, copies=copy)


@pytest.mark.parametrize("headers", ["normalized", "original"])
@pytest.mark.parametrize("append", [False, True])
def test_interleaved_refusals_reach_the_file_on_first_run(tmp_path: Path, append: bool, headers: str) -> None:
    source = _seed(tmp_path / "seed", five=True)
    _run(_split_config(tmp_path, source=source, append=append, headers=headers))
    _check_reingestion(tmp_path, source, "csv", headers)


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("headers", ["normalized", "original"])
@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
def test_resume_after_direct_delivery(tmp_path: Path, fmt: str, headers: str) -> None:
    source = _seed(tmp_path / "seed", five=True)
    cfg = _split_config(tmp_path, source=source, append=True, fmt=fmt, headers=headers)
    path = tmp_path / f"aux.{fmt}"
    run = _interrupt_after_replace(tmp_path, cfg, path)
    assert [r["id"] for r in _read(path)] == ["1", "3"]
    _run(cfg, resume=run)
    _check_reingestion(tmp_path, source, fmt, headers)


def test_three_generations_keep_each_refusal(tmp_path: Path) -> None:
    source = _seed(tmp_path / "seed")
    for depth in (1, 2):
        root = tmp_path / str(depth)
        _run(_split_config(root, source=source))
        _check_reingestion(root, source, "csv", "original", depth=depth)
        source = root / "aux.csv"


@pytest.mark.parametrize("route", ["source", "step"])
def test_other_failures_do_not_add_sink_metadata(tmp_path: Path, route: str) -> None:
    held = {"id": "bad" if route == "source" else 0, "dest": "aux", "name": "held"}
    cfg = _split_config(tmp_path, rows=[{"id": 4, "dest": "out", "name": "ok"}, held])
    src = cfg["sources"]["rows"]
    if route == "source":
        src["options"].update(schema={"mode": "fixed", "fields": ["id: int", "dest: str", "name: str"]}, on_validation_failure="aux")
    else:
        src["on_success"] = "first"
        cfg["transforms"] = [
            {
                "name": "divide",
                "plugin": "value_transform",
                "input": "first",
                "on_success": "g",
                "on_error": "aux",
                "options": {"schema": {"mode": "observed"}, "operations": [{"target": "inverse", "expression": "1 / row['id']"}]},
            }
        ]
    _run(cfg, expected_exit=1)
    assert _read(tmp_path / "aux.csv") == [dict(held, id=str(held["id"]))]
    assert [r["id"] for r in _read(tmp_path / "out.csv")] == ["4"]


@pytest.mark.parametrize("fmt", ["csv", "jsonl", "json"])
def test_normalized_refusal_bytes(tmp_path: Path, fmt: str) -> None:
    previous = next(row for row in _read(_seed(tmp_path / "seed")) if row["id"] == "2")
    rows = [{REASON: previous[REASON], "id": key, "name": name} for key, name in (("1", "ok"), ("2", "é"))]
    cfg = _config(tmp_path, fmt, "source", {}, rows)
    del cfg["sources"]["rows"]["options"]["field_mapping"]
    cfg["sinks"]["aux"]["options"]["headers"] = "normalized"
    _run(cfg)
    path = tmp_path / f"aux.{fmt}"
    (row,) = _read(path)
    earlier = {"diversion_reason": previous[REASON], "id": "2", "name": "é"}
    _assert_fallback(row, earlier)
    expected = {**earlier, REASON: row[REASON], FROM: "out", WHEN: row[WHEN]}
    if fmt == "csv":
        text = ",".join(expected) + "\r\n" + ",".join(expected.values()) + "\r\n"
    else:
        text = json.dumps([expected]) if fmt == "json" else json.dumps(expected) + "\n"
    assert path.read_bytes() == text.encode("utf-8")


def test_generated_internal_suffix_also_gets_a_free_original_title(tmp_path: Path) -> None:
    rows = [dict(row, **{REASON + SUFFIX: "earlier"}) for row in _pair()]
    cfg = _config(tmp_path, "jsonl", "source", {"why": REASON}, rows)
    cfg["sinks"]["aux"]["options"]["headers"] = "original"
    _run(cfg)
    (row,) = _read(tmp_path / "aux.jsonl")
    expected = {"id": 2, "name": "é", "why": OWN + "2", REASON + SUFFIX: "earlier"}
    _assert_fallback(row, expected, generated=(REASON + SUFFIX * 2, FROM, WHEN))


def test_declared_titles_precede_generated_titles_in_the_recorded_map(tmp_path: Path) -> None:
    from tests.fixtures.base_classes import create_observed_contract
    from tests.fixtures.landscape import leader_coordination_token
    from tests.integration.pipeline.test_builtin_sink_effect_recovery import _begin, _register_sink

    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        factory, run, _ = _begin(db)
        node = _register_sink(factory, run, name="aux", plugin_name="csv")
        factory.data_flow.update_node_output_contract(
            node,
            create_observed_contract({"id": 1}),
            member_token=leader_coordination_token(factory, run).membership,
            rendered_headers={"earlier": REASON, "later": REASON + SUFFIX},
            generated_keys=frozenset((REASON + SUFFIX, REASON)),
        )
        _, stored = factory.data_flow.get_node_contracts(run, node)
        assert stored is not None
        assert {field.normalized_name: field.original_name for field in stored.fields} == {
            "id": "id",
            "earlier": REASON,
            "later": REASON + SUFFIX,
            REASON: REASON + SUFFIX * 2,
            REASON + SUFFIX: REASON + SUFFIX * 3,
        }


def _history(root: Path, depth: int) -> Path:
    source = _seed(root / "seed", five=True)
    if depth == 1:
        return source
    second = root / "second"
    _run(_split_config(second, source=source))
    _check_reingestion(second, source, "csv", "original")
    return second / "aux.csv"


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("publication", [1, 2], ids=["direct", "fallback"])
def test_resume_reserves_titles_only_the_direct_producer_supplied(tmp_path: Path, depth: int, publication: int) -> None:
    source = _history(tmp_path, depth)
    cfg = _split_config(tmp_path, source=source, fmt="jsonl", append=True)
    cfg["gates"][0].update(condition="row['id'] == '5'", routes={"true": "project", "false": "aux"})
    keep = {"id": "id", "name": "name", "diversion_reason": "diversion_reason"}
    cfg["transforms"] = [
        {
            "name": "project_fields",
            "plugin": "field_mapper",
            "input": "project",
            "on_success": "out",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, "mapping": keep, "select_only": True},
        }
    ]
    path = tmp_path / "aux.jsonl"
    run = _interrupt_after_replace(tmp_path, cfg, path, publication=publication)
    prior = _read(source)
    direct = [row for row in prior if row["id"] != "5"]
    published = path.read_bytes()
    if publication == 1:
        assert _read(path) == direct
    else:
        *first, last = _read(path)
        assert first == direct and last["id"] == "5"
    _run(cfg, resume=run)
    if publication == 2:
        assert path.read_bytes() == published
    *unchanged, refused = _read(path)
    assert unchanged == direct
    old = next(row for row in prior if row["id"] == "5")
    _assert_fallback(refused, {key: old[key] for key in ("id", "name", REASON)}, generated=tuple(k + SUFFIX * depth for k in NAMES))


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("reverse", [False, True])
def test_fresh_writers_keep_the_same_titles_in_either_batch_order(tmp_path: Path, depth: int, reverse: bool) -> None:
    from elspeth.contracts import RoutingMode
    from elspeth.contracts.contract_propagation import narrow_contract_to_output
    from elspeth.contracts.plugin_context import PluginContext
    from elspeth.contracts.schema_contract import PipelineRow
    from elspeth.engine.executors.sink import SinkExecutor
    from elspeth.engine.spans import SpanFactory
    from elspeth.plugins.sinks.json_sink import JSONSink
    from elspeth.plugins.sources.csv_source import CSVSource
    from tests.fixtures.base_classes import inject_write_failure
    from tests.fixtures.factories import make_source_context
    from tests.fixtures.landscape import leader_coordination_token
    from tests.integration.pipeline.test_builtin_sink_effect_recovery import (
        _begin,
        _csv_sink,
        _pending_success,
        _register_sink,
        _tokens,
        _write,
    )

    path = _history(tmp_path, depth)
    source = CSVSource({"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": "discard"})
    loaded = {item.row["id"]: item for item in source.load(make_source_context())}
    # Only the direct producer sees the full set of previous titles.
    rows = [
        loaded["1"].row,
        {k: loaded["2"].row[k] for k in ("id", "name", "diversion_reason")},
        {"id": "5", "name": loaded["5"].row["name"]},
    ]
    output = tmp_path / "aux.jsonl"
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        factory, run, src = _begin(db)
        primary = _register_sink(factory, run, name="out", plugin_name="csv")
        aux = _register_sink(factory, run, name="aux", plugin_name="json")
        edge = factory.data_flow.register_edge(
            primary, aux, "__failsink__", RoutingMode.DIVERT, coordination_token=leader_coordination_token(factory, run)
        )
        tokens = _tokens(factory, run_id=run, source_id=src, rows=rows)
        for i, row in enumerate(rows):
            contract = loaded[row["id"]].contract
            assert contract is not None
            tokens[i] = replace(tokens[i], row_data=PipelineRow(row, narrow_contract_to_output(contract, row)))

        def writer() -> JSONSink:
            sink = inject_write_failure(
                JSONSink({"path": str(output), "format": "jsonl", "headers": "original", "schema": {"mode": "observed"}})
            )
            sink.node_id = aux
            return sink

        _write(factory=factory, run_id=run, sink=writer(), tokens=tokens[:1], sink_name="aux")
        generated = tuple(key + SUFFIX * depth for key in NAMES)
        for token in (tokens[2], tokens[1]) if reverse else (tokens[1], tokens[2]):
            cold = make_factory(db, payload_store=factory.payload_store)
            out = _csv_sink(tmp_path / "out.csv", encoding="ascii", on_write_failure="aux")
            out.node_id = primary
            executor = SinkExecutor(
                cold.execution, cold.data_flow, SpanFactory(), run, factory=cold, coordination_token=leader_coordination_token(cold, run)
            )
            _, counts = executor.write(
                out,
                [token],
                PluginContext(run_id=run, config={}, landscape=cold.plugin_audit_writer(), node_id=primary),
                1,
                sink_name="out",
                pending_outcome=_pending_success(),
                effect_mode="write",
                failsink=writer(),
                failsink_name="aux",
                failsink_effect_mode="write",
                failsink_edge_id=edge.edge_id,
                join_group_id_by_token={token.token_id: None},
                error_hash_by_token={token.token_id: None},
            )
            assert counts.failsink_mode == 1
            _, stored = cold.data_flow.get_node_contracts(run, aux)
            assert stored is not None
            for key, title in zip(NAMES, generated, strict=True):
                field = stored.get_field(key)
                assert (field.original_name, field.python_type, field.source, field.nullable) == (title, object, "inferred", True)
        direct, *delivered = _read(output)
        assert direct == next(row for row in _read(path) if row["id"] == "1")
        assert [row["id"] for row in delivered] == (["5", "2"] if reverse else ["2", "5"])
        for record in delivered:
            expected = {"id": record["id"], "name": loaded[record["id"]].row["name"]}
            if record["id"] == "2":
                expected[REASON] = loaded["2"].row["diversion_reason"]
            _assert_fallback(record, expected, generated=generated)
