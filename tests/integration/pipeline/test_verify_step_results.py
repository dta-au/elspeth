"""Verify diagnoses intermediate drift even when later work removes it."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from click.testing import Result
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.landscape import step_verification
from elspeth.engine import coalesce_executor
from elspeth.plugins.transforms.batch_stats import BatchStats
from elspeth.plugins.transforms.passthrough import PassThrough
from tests.integration.pipeline.test_collector_happy_path import _DOCUMENTS, _SETTINGS_YAML
from tests.integration.pipeline.test_run_mode_end_to_end import _settings


def _run(tmp_path: Path, settings: dict) -> Result:
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(settings))
    return CliRunner().invoke(app, ["--no-dotenv", "run", "-s", str(path), "--execute", "--format", "json"])


def _record(tmp_path: Path, settings: dict) -> None:
    live = _run(tmp_path, settings)
    assert live.exit_code == 0, live.output
    settings.update(run_mode="verify", replay_from=json.loads(live.output.strip().splitlines()[-1])["run_id"])


def _mismatch(result: Result, count: int) -> None:
    assert result.exit_code == 2, result.output
    verdict = json.loads(result.output.strip().splitlines()[-1])
    assert verdict["event"] == "verification_mismatch"
    unit = "difference" if count == 1 else "differences"
    assert f"Verify deterministic step results: {count} {unit}. First at step " in verdict["error"]
    assert "row 0" in verdict["error"]


@pytest.mark.parametrize("hidden", [True, False], ids=["restored-before-sink", "reaches-sink"])
def test_first_changed_step_is_reported_even_when_the_sink_agrees(tmp_path: Path, hidden: bool) -> None:
    settings = _settings(tmp_path)
    if hidden:
        (first,) = settings["transforms"]
        first["on_success"] = "middle"
        settings["transforms"].append({**first, "name": "again", "input": "middle", "on_success": "output"})
    _record(tmp_path, settings)
    original = PassThrough.process

    def toggle(self, row, ctx):
        # Involution: two changed computations return the original sink row.
        changed = PipelineRow({"value": {"7": "8", "8": "7"}[row["value"]]}, row.contract)
        return original(self, changed, ctx)

    with patch.object(PassThrough, "process", toggle):
        _mismatch(_run(tmp_path, settings), 2)
        if hidden:
            replay = _run(tmp_path, {**settings, "run_mode": "replay"})
            assert replay.exit_code == 0, replay.output


def _joined(tmp_path: Path) -> dict:
    settings = _settings(tmp_path)
    settings["gates"] = [
        {
            "name": "split",
            "input": "source_out",
            "condition": "True",
            "on_error": "discard",
            "routes": {"true": "fork", "false": "fork"},
            "fork_to": ["left", "right"],
        }
    ]
    settings["transforms"] = [
        {
            "name": f"copy_{branch}",
            "plugin": "passthrough",
            "input": branch,
            "on_success": f"{branch}_done",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}},
        }
        for branch in ("left", "right")
    ]
    settings["coalesce"] = [
        {
            "name": "join_values",
            "branches": {"left": "left_done", "right": "right_done"},
            "policy": "require_all",
            "merge": "union",
            "on_success": "output",
        }
    ]
    return settings


def test_coalesce_compares_canonical_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(step_verification, "_PAGE", 1)
    settings = _joined(tmp_path)
    source = tmp_path / "input.csv"
    source.write_text("value,other\n7,x\n8,y\n")
    _record(tmp_path, settings)
    with patch.object(step_verification, "_data_hash", wraps=step_verification._data_hash) as hashes:
        same = _run(tmp_path, settings)
        assert same.exit_code == 0, same.output
        hashes.assert_not_called()

        source.write_text("other,value\nx,7\ny,8\n")
        with patch.object(step_verification, "_results", wraps=step_verification._results) as queries:
            equal = _run(tmp_path, settings)
        assert hashes.call_count == 8
        assert queries.call_count == 1
    assert equal.exit_code == 0, equal.output
    # Force both a mid-row restart and a later source row. Only the first
    # result query may cover both entire runs.
    monkeypatch.setattr(step_verification, "_BUFFER", 1)
    with (
        patch.object(step_verification, "_results", wraps=step_verification._results) as queries,
        patch.object(step_verification, "_data_hash", wraps=step_verification._data_hash) as hashes,
    ):
        paged = _run(tmp_path, settings)
        assert paged.exit_code == 0, paged.output
        assert hashes.call_count == 8
        assert queries.call_count > 1
        assert sum(call.args[2] is None for call in queries.call_args_list) == 1
    # Lose the retained payload at the final comparison, after admission.
    with patch.object(step_verification, "_data_hash", side_effect=PayloadNotFoundError("missing")):
        unavailable = _run(tmp_path, settings)
    assert unavailable.exit_code == 4, unavailable.output
    verdict = json.loads(unavailable.output.strip().splitlines()[-1])
    assert verdict["error_type"] == "AuditIntegrityError"
    assert "Cannot verify deterministic step results" in verdict["error"]
    assert "unavailable or purged" in verdict["error"]


def test_coalesce_compares_joined_content_and_parent_order_across_new_token_ids(tmp_path: Path) -> None:
    settings = _joined(tmp_path)
    _record(tmp_path, settings)
    equal = _run(tmp_path, settings)
    assert equal.exit_code == 0, equal.output
    merge = coalesce_executor.build_coalesce_merge

    def reversed_parents(**kwargs):
        plan = merge(**kwargs)
        return replace(plan, consumed_tokens=tuple(reversed(plan.consumed_tokens)))

    with patch.object(coalesce_executor, "build_coalesce_merge", reversed_parents):
        _mismatch(_run(tmp_path, settings), 4)

    def changed_value(**kwargs):
        plan = merge(**kwargs)
        return replace(plan, merged_data=PipelineRow({"value": "changed"}, plan.merged_data.contract))

    with patch.object(coalesce_executor, "build_coalesce_merge", changed_value):
        _mismatch(_run(tmp_path, settings), 4)


def test_reordered_source_reaches_every_ranked_collector_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "docs.jsonl"
    # json_explode removes items. Two retained keys must trade places.
    documents = [{"title": "example", **doc} for doc in _DOCUMENTS]
    source.write_text("".join(json.dumps(doc) + "\n" for doc in documents))
    settings = yaml.safe_load(_SETTINGS_YAML.format(input_path=source, output_path=tmp_path / "out.jsonl"))
    settings.update(landscape={"url": f"sqlite:///{tmp_path / 'landscape.db'}"}, payload_store={"base_path": str(tmp_path / "payloads")})
    (rank,) = settings["collectors"]
    rank["plugin"] = "batch_rank"
    rank["options"]["output_prefix"] = "score"
    _record(tmp_path, settings)
    # Restart inside the three-child release, then cross to the next document.
    monkeypatch.setattr(step_verification, "_BUFFER", 2)
    with patch.object(step_verification, "_data_hash", wraps=step_verification._data_hash) as hashes:
        same = _run(tmp_path, settings)
        assert same.exit_code == 0, same.output
        hashes.assert_not_called()
        source.write_text("".join(json.dumps(dict(reversed(doc.items()))) + "\n" for doc in documents))
        reordered = _run(tmp_path, settings)
        assert reordered.exit_code == 0, reordered.output
        assert hashes.call_count == 2 * sum(len(doc["items"]) for doc in documents)


def test_count_batch_after_collectors_keeps_members_outside_its_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "docs.jsonl"
    source.write_text("".join(json.dumps({"id": i, "items": [i, i + 1]}) + "\n" for i in range(1, 7)))
    settings = yaml.safe_load(_SETTINGS_YAML.format(input_path=source, output_path=tmp_path / "out.jsonl"))
    settings.update(landscape={"url": f"sqlite:///{tmp_path / 'landscape.db'}"}, payload_store={"base_path": str(tmp_path / "payloads")})
    (collector,) = settings["collectors"]
    collector["on_success"] = "collected"
    settings["aggregations"] = [
        {
            "name": "tally",
            "plugin": "batch_stats",
            "input": "collected",
            "on_success": "out",
            "on_error": "discard",
            "trigger": {"count": 3},
            "output_mode": "transform",
            "options": {"value_field": "sum", "schema": {"mode": "observed"}},
        }
    ]
    _record(tmp_path, settings)
    original = BatchStats.process

    def reordered(self, rows, ctx):
        result = original(self, rows, ctx)
        return replace(result, row=PipelineRow(dict(reversed(result.row.to_dict().items())), result.row.contract))

    # Each collector result differs in field order only, so every source row opens a window.
    monkeypatch.setattr(step_verification, "_BUFFER", 1)
    with (
        patch.object(BatchStats, "process", reordered),
        patch.object(step_verification, "_results", wraps=step_verification._results) as queries,
    ):
        equal = _run(tmp_path, settings)
        assert equal.exit_code == 0, equal.output
        assert queries.call_count > 6
        # A window that forgets the members of a batch is refused, never compared as equal.
        whole = step_verification._token_paths
        with patch.object(step_verification, "_token_paths", lambda runs, window, batches: whole(runs, window, False)):
            refused = _run(tmp_path, settings)
        assert refused.exit_code != 0
        assert "member without token lineage" in refused.output


@pytest.mark.parametrize("case", ["collector", "aggregation", "split-count-batch"])
def test_verify_batch_result_across_new_child_ids(tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(step_verification, "_PAGE", 1)
    source = tmp_path / "docs.jsonl"
    collector = case == "collector"
    documents = _DOCUMENTS if collector else [{"id": i, "items": [i]} for i in range(1, 6)]
    if case == "split-count-batch":
        documents = [{"id": 1, "items": [5, 2, 1, 4, 3]}]
    source.write_text("".join(json.dumps(doc) + "\n" for doc in documents))
    settings = yaml.safe_load(_SETTINGS_YAML.format(input_path=source, output_path=tmp_path / "out.jsonl"))
    settings.update(landscape={"url": f"sqlite:///{tmp_path / 'landscape.db'}"}, payload_store={"base_path": str(tmp_path / "payloads")})
    if not collector:
        settings.pop("scopes")
        (batch,) = settings.pop("collectors")
        settings["aggregations"] = [{**batch, "on_error": "discard", "trigger": {"count": 5}, "output_mode": "transform"}]
    _record(tmp_path, settings)
    with patch.object(step_verification, "_data_hash", wraps=step_verification._data_hash) as hashes:
        equal = _run(tmp_path, settings)
        assert equal.exit_code == 0, equal.output
        hashes.assert_not_called()
    original = BatchStats.process

    def reordered(self, rows, ctx):
        result = original(self, rows, ctx)
        row = result.row
        return replace(result, row=PipelineRow(dict(reversed(row.to_dict().items())), row.contract))

    with (
        patch.object(BatchStats, "process", reordered),
        patch.object(step_verification, "_results", wraps=step_verification._results) as queries,
    ):
        equal = _run(tmp_path, settings)
        assert equal.exit_code == 0, equal.output
        assert queries.call_count == 1
        if collector:
            monkeypatch.setattr(step_verification, "_BUFFER", 1)
            paged = _run(tmp_path, settings)
            assert paged.exit_code == 0, paged.output
            assert queries.call_count > 2
            assert sum(call.args[2] is None for call in queries.call_args_list) == 2

    def changed(self, rows, ctx):
        return original(self, [PipelineRow({**row.to_dict(), "item": 0}, row.contract) for row in rows], ctx)

    with patch.object(BatchStats, "process", changed):
        _mismatch(_run(tmp_path, settings), 2 if collector else 1)
