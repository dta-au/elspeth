"""Replay and verify repeat a run whose source declared some fields and let others through."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.freeze import deep_thaw
from elspeth.engine.executors.replay_sink_effect import VirtualReplaySinkEffect

_NESTED = '{"id":7,"extra":{"list":[1.5,null,{"deep":"x"}],"empty":{}},"ratio":1.0,"none":null}\n{"id":8}\n'


def _run(tmp_path: Path, plugin: str, options: dict[str, object], **more: object) -> dict[str, Any]:
    settings = {
        "sources": {
            "primary": {
                "plugin": plugin,
                "on_success": "out",
                "options": {"path": str(tmp_path / "input"), "on_validation_failure": "discard", **options},
            }
        },
        "sinks": {
            "out": {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {"path": str(tmp_path / "out.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}},
            }
        },
        "landscape": {"url": f"sqlite:///{tmp_path / 'audit.db'}"},
        "concurrency": {"max_workers": 1},
        "payload_store": {"base_path": str(tmp_path / "payloads")},
        **more,
    }
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    result = CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(path), "--execute", "--format", "json"])
    assert result.exit_code == 0, (result.output, result.exception)
    summary: dict[str, Any] = json.loads(result.output.strip().splitlines()[-1])
    assert summary["status"] == "completed"
    return summary


@pytest.mark.parametrize("mode", ["replay", "verify"])
@pytest.mark.parametrize(
    ("plugin", "text", "schema"),
    [
        ("csv", "id,note\n7,kept\n8,also\n", {"mode": "flexible", "fields": ["id: int"]}),
        ("json", _NESTED, {"mode": "flexible", "fields": ["id: int"]}),
        # No undeclared field in the data, or a schema that names none or all of them.
        ("csv", "id\n7\n8\n", {"mode": "flexible", "fields": ["id: int"]}),
        ("csv", "id,note\n7,kept\n8,also\n", {"mode": "observed"}),
        ("csv", "id,note\n7,kept\n8,also\n", {"mode": "fixed", "fields": ["id: int", "note: str"]}),
    ],
    ids=["csv-extra", "json-nested-extra", "declared-only", "observed", "fixed"],
)
def test_the_repeated_run_delivers_the_same_rows(tmp_path: Path, plugin: str, text: str, schema: dict[str, object], mode: str) -> None:
    (tmp_path / "input").write_text(text, encoding="utf-8")
    options: dict[str, object] = {"schema": schema, **({"format": "jsonl"} if plugin == "json" else {})}
    live = _run(tmp_path, plugin, options)
    written = (tmp_path / "out.jsonl").read_text(encoding="utf-8")
    assert len(written.splitlines()) == 2

    # A repeated run publishes nothing. Its rows are read where the output would take them.
    delivered: list[object] = []
    prepare = VirtualReplaySinkEffect.prepare_effect

    def record(self: VirtualReplaySinkEffect, request: Any, ctx: Any) -> Any:
        delivered.extend(deep_thaw(member.row) for member in request.effect_input.members)
        return prepare(self, request, ctx)

    with patch.object(VirtualReplaySinkEffect, "prepare_effect", record):
        _run(tmp_path, plugin, options, run_mode=mode, replay_from=live["run_id"])

    assert "".join(json.dumps(row) + "\n" for row in delivered) == written
