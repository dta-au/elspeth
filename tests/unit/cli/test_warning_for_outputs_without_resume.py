"""A run says at its start that an interrupted run cannot be continued, if one of its outputs is of that kind."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app

_SCHEMA = {"mode": "fixed", "fields": ["id: int"]}


def _settings(tmp_path: Path, sinks: dict[str, dict[str, Any]], **more: Any) -> Path:
    source = tmp_path / "in.csv"
    source.write_text("id\n1\n2\n")
    settings = {
        "sources": {
            "primary": {
                "plugin": "csv",
                "on_success": "out",
                "options": {"path": str(source), "schema": _SCHEMA, "on_validation_failure": "discard"},
            }
        },
        "sinks": sinks,
        "landscape": {"url": f"sqlite:///{tmp_path / 'audit.db'}"},
        "payload_store": {"base_path": str(tmp_path / "payloads")},
        **more,
    }
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(settings))
    return path


def _file(path: Path, plugin: str, **options: Any) -> dict[str, Any]:
    fixed = {"path": str(path), "schema": _SCHEMA, "mode": "write", "collision_policy": "fail_if_exists"}
    return {"plugin": plugin, "on_write_failure": "discard", "options": fixed | options}


def _warnings(stderr: str) -> list[str]:
    return [line for line in stderr.splitlines() if line.startswith("Warning: elspeth resume")]


def test_a_json_array_is_named_before_the_run(tmp_path: Path) -> None:
    settings = _settings(tmp_path, {"out": _file(tmp_path / "out.json", "json", format="json")})
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute", "--format", "json"])

    assert result.exit_code == 0, result.output
    # In JSON mode the warning is a log record, so a reader of stderr still finds one JSON object in each line.
    records = [json.loads(line) for line in result.stderr.splitlines()]
    assert [(record["level"], record["event"]) for record in records if "cannot continue" in record["event"]] == [
        ("warning", "elspeth resume cannot continue a run with output 'out' (json). If this run is interrupted, start it again.")
    ]
    # The warning stays out of the event stream.
    assert all(json.loads(line) for line in result.stdout.splitlines())
    assert len(json.loads((tmp_path / "out.json").read_text())) == 2


def test_every_output_of_that_kind_is_named_once_in_one_line(tmp_path: Path) -> None:
    sinks = {
        "out": _file(tmp_path / "out.json", "json", format="json") | {"on_write_failure": "refused"},
        "refused": _file(tmp_path / "refused.json", "json", format="json"),
    }
    result = CliRunner().invoke(app, ["run", "--settings", str(_settings(tmp_path, sinks)), "--execute"])

    assert result.exit_code == 0, result.output
    (warning,) = _warnings(result.stderr)
    assert "outputs 'out' (json), 'refused' (json)." in warning


@pytest.mark.parametrize(("name", "plugin", "options"), [("out.csv", "csv", {}), ("out.jsonl", "json", {"format": "jsonl"})])
def test_an_output_that_can_be_continued_is_not_named(tmp_path: Path, name: str, plugin: str, options: dict[str, Any]) -> None:
    settings = _settings(tmp_path, {"out": _file(tmp_path / name, plugin, **options)})
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code == 0, result.output
    assert _warnings(result.stderr) == []


def test_a_check_of_the_settings_does_not_warn(tmp_path: Path) -> None:
    settings = _settings(tmp_path, {"out": _file(tmp_path / "out.json", "json", format="json")})
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--dry-run"])

    assert result.exit_code == 0, result.output
    assert _warnings(result.stderr) == []


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_a_replay_or_verify_run_does_not_warn(tmp_path: Path, mode: str) -> None:
    """These runs can never be resumed, whatever their outputs are."""
    sinks = {"out": _file(tmp_path / "out.json", "json", format="json")}
    live = CliRunner().invoke(app, ["run", "--settings", str(_settings(tmp_path, sinks)), "--execute"])
    assert live.exit_code == 0, live.output
    with sqlite3.connect(tmp_path / "audit.db") as conn:
        ((run_id,),) = conn.execute("SELECT run_id FROM runs").fetchall()

    settings = _settings(tmp_path, sinks, run_mode=mode, replay_from=run_id, concurrency={"max_workers": 1})
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code == 0, result.output
    assert _warnings(result.stderr) == []
