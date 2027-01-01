"""CLI closing lines identify unused outputs by name, including on resume."""

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import runs_table
from tests.integration.cli.test_fallback_row_fields import _interrupt_after_replace, _read, _settings

type Row = dict[str, Any]
OLD = {"id": 0, "dest": "aux", "name": "yesterday"}
OUT = {"id": 4, "dest": "out", "name": "ok"}


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path / "spool"))


def _config(root: Path, rows: list[Row], fmt: str = "csv", *, append: bool = False) -> dict[str, Any]:
    source = root / "input.jsonl"
    source.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    inputs = {
        "path": str(source),
        "format": "jsonl",
        "schema": {"mode": "observed"},
        "on_validation_failure": "discard",
        "snapshot_for_resume": True,
    }
    aux: dict[str, Any] = {"path": str(root / f"aux.{fmt}"), "schema": {"mode": "observed"}}
    if fmt in ("json", "jsonl"):
        aux["format"] = fmt
    if fmt == "text":
        aux["field"] = "name"
    if append:
        aux.update(mode="append", collision_policy="append_or_create")
    return {
        "sources": {"rows": {"plugin": "json", "on_success": "g", "options": inputs}},
        "gates": [
            {"name": "split", "input": "g", "condition": "row['dest']", "on_error": "discard", "routes": {"aux": "aux", "out": "out"}}
        ],
        "sinks": {
            "aux": {"plugin": "json" if fmt == "jsonl" else fmt, "on_write_failure": "discard", "options": aux},
            "out": {
                "plugin": "csv",
                "on_write_failure": "discard" if fmt == "text" else "aux",
                "options": {"path": str(root / "out.csv"), "encoding": "ascii", "schema": {"mode": "observed"}},
            },
        },
        "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
        "payload_store": {"base_path": str(root / "payloads")},
        "concurrency": {"max_workers": 1},
    }


def _run(cfg: dict[str, Any], *, resume: str | None = None, machine: bool = False, expected_exit: int = 0) -> str:
    args = ["resume", resume] if resume else ["run"]
    if machine:
        args.extend(["--format", "json"])
    result = CliRunner().invoke(app, ["--no-dotenv", *args, "--execute", "--settings", str(_settings(cfg))])
    assert result.exit_code == expected_exit, f"{result.output}\n{result.exception!r}"
    return result.stdout


def _noticed(output: str) -> list[str]:
    labels = {repr(name): name for name in ("aux", "out")}
    notices = []
    for line in output.splitlines():
        label, _, message = line.partition(": ")
        if label in labels and message:
            notices.append(labels[label])
    return notices


def _seed(root: Path, fmt: str = "csv") -> Path:
    _run(_config(root, [OLD], fmt))
    path = root / f"aux.{fmt}"
    assert b"yesterday" in path.read_bytes()
    return path


@pytest.mark.parametrize("fmt", ["csv", "jsonl", "json", "text"])
@pytest.mark.parametrize("empty", [True, False])
def test_existing_unused(tmp_path: Path, fmt: str, empty: bool) -> None:
    path = _seed(tmp_path, fmt)
    before, content = path.stat(), path.read_bytes()
    output = _run(_config(tmp_path, [] if empty else [OUT], fmt))
    assert (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()) == (before.st_ino, before.st_mtime_ns, content)
    if empty:
        assert not (tmp_path / "out.csv").exists()
    else:
        assert [r["id"] for r in _read(tmp_path / "out.csv")] == ["4"]
    assert _noticed(output) == ["aux"], output


def test_partial_run_names_only_the_unused_file(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    prior = path.read_bytes()
    cfg = _config(tmp_path, [OUT, dict(OUT, id=5, name="é")])
    cfg["sinks"]["out"]["on_write_failure"] = "discard"
    output = _run(cfg, expected_exit=1)
    assert [r["id"] for r in _read(tmp_path / "out.csv")] == ["4"]
    assert path.read_bytes() == prior
    assert _noticed(output) == ["aux"], output


@pytest.mark.parametrize("append", [False, True])
def test_machine_close(tmp_path: Path, append: bool) -> None:
    path = _seed(tmp_path)
    prior = path.read_bytes()
    cfg = _config(tmp_path, [], append=append)
    output = _run(cfg, machine=True)
    events = [json.loads(line) for line in output.splitlines()]
    (closing,) = [e for e in events if e["event"] == "run_completed"]
    final = events[-1]
    assert closing["status"] == "completed" and closing["total_rows"] == 0
    assert final["event"] == "execution_result" and final["status"] == "empty" and final["exit_code"] == 0
    with LandscapeDB.from_url(cfg["landscape"]["url"], create_tables=False) as db, db.connection() as conn:
        assert conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == final["run_id"])).scalar_one() == "empty"
    assert path.read_bytes() == prior


@pytest.mark.parametrize("case", ["missing", "numbered", "append", "shared", "identical", "fallback", "all_refused"])
def test_no_unused_notice(tmp_path: Path, case: str) -> None:
    path = tmp_path / "aux.csv" if case == "missing" else _seed(tmp_path)
    rows = {"identical": [OLD], "fallback": [dict(OUT, name="é")], "all_refused": [dict(OLD, name="é")]}
    cfg = _config(tmp_path, rows.get(case, []), append=case in ("append", "shared"))
    aux = cfg["sinks"]["aux"]["options"]
    if case == "numbered":
        aux["collision_policy"] = "auto_increment"
    if case == "shared":
        cfg["sinks"]["out"].update(options=dict(aux), on_write_failure="discard")
    if case == "all_refused":
        aux["encoding"] = "ascii"
    prior = (path.stat().st_ino, path.read_bytes()) if path.exists() else None
    output = _run(cfg, expected_exit=2 if case in ("all_refused", "fallback") else 0)
    if case == "fallback":
        (record,) = _read(path)
        assert record["name"] == "é" and record["__diverted_from"] == "out"
    elif case == "missing":
        assert not path.exists()
    else:
        assert (path.stat().st_ino, path.read_bytes()) == prior
    assert _noticed(output) == [], output


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("delivered", [True, False])
def test_resume_checks_entire_run(tmp_path: Path, delivered: bool) -> None:
    path = _seed(tmp_path)
    cfg = _config(tmp_path, [dict(OLD, name="today"), OUT] if delivered else [OUT])
    run_id = _interrupt_after_replace(tmp_path, cfg, path if delivered else tmp_path / "out.csv")
    output = _run(cfg, resume=run_id)
    assert [r["name"] for r in _read(path)] == ["today" if delivered else "yesterday"]
    assert [r["id"] for r in _read(tmp_path / "out.csv")] == ["4"]
    assert _noticed(output) == ([] if delivered else ["aux"]), output
