"""The command line refuses two names that a run would read as one, before a row is read or a file is written."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app

pytestmark = pytest.mark.integration

SCHEMA = {"mode": "observed"}


def _source(path: str) -> dict[str, Any]:
    return {"plugin": "csv", "on_success": "rows", "options": {"path": path, "schema": SCHEMA, "on_validation_failure": "discard"}}


def _output(path: str) -> dict[str, Any]:
    return {"plugin": "json", "on_write_failure": "discard", "options": {"path": path, "schema": SCHEMA}}


@pytest.mark.parametrize("command", [("run", "--execute"), ("validate",)], ids=["run", "validate"])
@pytest.mark.parametrize(
    ("names", "sentence"),
    [
        pytest.param(
            {"sources": {"Orders": _source("one.csv"), "orders": _source("two.csv")}},
            "sources: 'Orders' and 'orders' differ only in capitals",
            id="sources",
        ),
        pytest.param(
            {"sinks": {"main": _output("main.jsonl"), "MAIN": _output("other.jsonl")}},
            "sinks: 'main' and 'MAIN' differ only in capitals",
            id="outputs",
        ),
    ],
)
def test_two_names_that_differ_only_in_capitals(
    names: dict[str, Any], sentence: str, command: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "one.csv").write_text("text\na\nb\n")
    (tmp_path / "two.csv").write_text("text\nc\n")
    (tmp_path / "payloads").mkdir(mode=0o700)
    step = {"name": "step", "plugin": "passthrough", "input": "rows", "on_success": "main", "on_error": "discard"}
    settings = {
        "sources": {"orders": _source("one.csv")},
        "queues": {"rows": {}},
        "transforms": [{**step, "options": {"schema": SCHEMA}}],
        "sinks": {"main": _output("main.jsonl")},
        "landscape": {"url": f"sqlite:///{tmp_path / 'audit.db'}"},
        "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / "payloads")},
        **names,
    }
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(settings, sort_keys=False))

    ended = CliRunner().invoke(app, [command[0], "--settings", str(path), *command[1:]])

    assert (ended.exit_code, [file.name for file in tmp_path.glob("*.jsonl")]) == (1, []), ended.output
    assert sentence in " ".join(ended.output.split())
