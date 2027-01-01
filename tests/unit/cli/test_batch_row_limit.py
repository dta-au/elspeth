"""The row limit of a batch step: told before the run, and named as the reason after it."""

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

OBSERVED = {"schema": {"mode": "observed"}}
OPTIONS = {
    "batch_duplicate_annotator": {"rules": [{"name": "d", "cells": [{"field": "t"}]}]},
    "batch_rank": {"value_field": "v"},
    "batch_outlier_annotator": {"value_field": "v"},
    "batch_paired_preference": {"pair_field": "t", "variant_field": "a", "score_field": "v"},
    "batch_drift_compare": {"cohort_field": "a", "value_field": "v"},
    "batch_stats": {"value_field": "v"},
}
LIMITED = sorted(set(OPTIONS) - {"batch_stats"})


def _settings(folder: Path, plugin: str, trigger: dict[str, object], rows: int = 3) -> str:
    lines = [{"v": float(i), "t": f"x{i // 2}", "a": "ab"[i % 2]} for i in range(rows)]
    (folder / "in.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
    source = {"path": str(folder / "in.jsonl"), "format": "jsonl", "on_validation_failure": "discard", **OBSERVED}
    step = {
        "name": "cmp",
        "plugin": plugin,
        "input": "rows",
        "on_success": "out",
        "on_error": "discard",
        "output_mode": "transform",
        "trigger": trigger,
        "options": {**OBSERVED, **OPTIONS[plugin]},
    }
    output = {"path": str(folder / "out.jsonl"), "format": "jsonl", **OBSERVED}
    settings = {
        "sources": {"a": {"plugin": "json", "on_success": "rows", "options": source}},
        "aggregations": [step],
        "sinks": {"out": {"plugin": "json", "on_write_failure": "discard", "options": output}},
        "landscape": {"url": f"sqlite:///{folder}/audit.db"},
        "payload_store": {"base_path": str(folder / "payloads")},
    }
    path = folder / "settings.yaml"
    path.write_text(yaml.safe_dump(settings))
    return str(path)


def test_the_steps_with_a_row_limit_are_the_ones_tested_here() -> None:
    assert sorted(cls.name for cls in get_shared_plugin_manager().get_transforms() if cls.max_batch_rows is not None) == LIMITED


@pytest.mark.parametrize("plugin", sorted(OPTIONS))
@pytest.mark.parametrize(
    "trigger",
    [{}, {"count": 10}, {"timeout_seconds": 3600.0}, {"condition": "row['batch_count'] >= 5000"}, {"count": 4096, "timeout_seconds": 5.0}],
    ids=["end", "count", "timeout", "condition", "bounded"],
)
def test_validate_tells_the_limit_without_a_count(tmp_path: Path, plugin: str, trigger: dict[str, object]) -> None:
    told = CliRunner().invoke(app, ["validate", "--settings", _settings(tmp_path, plugin, trigger)])
    if plugin == "batch_duplicate_annotator" and trigger:
        assert told.exit_code == 1
        return
    assert told.exit_code == 0, told.output
    assert ("4096 rows" in " ".join(told.output.split())) is ("count" not in trigger and plugin in LIMITED), told.output


@pytest.mark.parametrize("plugin", LIMITED)
def test_a_batch_over_the_limit_names_the_row_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str) -> None:
    monkeypatch.setattr(get_shared_plugin_manager().get_transform_by_name(plugin), "max_batch_rows", 40)
    ended = CliRunner().invoke(app, ["run", "--settings", _settings(tmp_path, plugin, {}, 50), "--execute"])
    assert ended.exit_code == 1
    assert "The input exceeded the row limit." in ended.output
    assert "The row failed validation" not in ended.output
