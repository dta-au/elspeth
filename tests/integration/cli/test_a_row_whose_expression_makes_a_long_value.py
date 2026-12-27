"""A row for which an expression would make a value that is too long fails alone and goes to ``on_error``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import create_engine, select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core import expression_growth
from elspeth.core.landscape.schema import transform_errors_table


@pytest.fixture(autouse=True)
def _small_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(expression_growth, "MAX_GROWTH", 1_000)


def _sink(root: Path, name: str) -> dict[str, Any]:
    options = {"path": str(root / f"{name}.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}}
    return {"plugin": "json", "on_write_failure": "discard", "options": options}


def _run(root: Path, **pipeline: Any) -> Any:
    (root / "rows.jsonl").write_text("".join(json.dumps({"id": i, "n": n}) + "\n" for i, n in ((1, 2), (2, 5_000), (3, 3))))
    settings = {
        "sources": {
            "rows": {
                "plugin": "json",
                "on_success": "read",
                "options": {
                    "path": str(root / "rows.jsonl"),
                    "format": "jsonl",
                    "schema": {"mode": "observed"},
                    "on_validation_failure": "discard",
                },
            }
        },
        "sinks": {"good": _sink(root, "good"), "failed": _sink(root, "failed")},
        "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
        "payload_store": {"base_path": str(root / "payloads")},
        **pipeline,
    }
    (root / "settings.yaml").write_text(yaml.safe_dump(settings))
    return CliRunner().invoke(app, ["run", "--settings", str(root / "settings.yaml"), "--execute"])


def _ids(root: Path, name: str) -> list[int]:
    return [json.loads(line)["id"] for line in (root / f"{name}.jsonl").read_text().splitlines()]


def test_at_a_gate(tmp_path: Path) -> None:
    gate = {
        "name": "choose",
        "input": "read",
        "condition": "'ab' * row['n'] != ''",
        "routes": {"true": "good", "false": "good"},
        "on_error": "failed",
    }
    result = _run(tmp_path, gates=[gate])

    assert result.exit_code == 1, result.output
    assert (_ids(tmp_path, "good"), _ids(tmp_path, "failed")) == ([1, 3], [2])


def test_at_a_step_that_computes(tmp_path: Path) -> None:
    step = {
        "name": "compute",
        "plugin": "value_transform",
        "input": "read",
        "on_success": "good",
        "on_error": "failed",
        "options": {"schema": {"mode": "observed"}, "operations": [{"target": "x", "expression": "'ab' * row['n']"}]},
    }
    result = _run(tmp_path, transforms=[step])

    assert result.exit_code == 1, result.output
    assert (_ids(tmp_path, "good"), _ids(tmp_path, "failed")) == ([1, 3], [2])
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        with engine.connect() as connection:
            (details,) = connection.execute(select(transform_errors_table.c.error_details_json)).scalars()
    finally:
        engine.dispose()
    assert "result_too_large" in details
