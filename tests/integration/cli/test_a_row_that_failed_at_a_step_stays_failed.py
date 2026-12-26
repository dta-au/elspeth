"""A row that failed at a step counts as failed once, wherever it went.

``errors`` takes the rows that failed, and it cannot hold the text of the odd
one. That row goes to ``fallback`` or is discarded. The stored outcome names
that end; the counts of the run, of the web accounting and of the MCP report
still say that the row failed, and at which step.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import runs_table
from elspeth.mcp.analyzers.diagnostics import diagnose
from elspeth.mcp.analyzers.reports import get_run_summary
from elspeth.web.execution.accounting import load_run_accounting_from_db
from elspeth.web.execution.failure_samples import load_top_failure_categories
from tests.integration.cli.test_rejected_rows_that_do_not_fit_their_output import _errors_by_end, _status
from tests.integration.cli.test_replay_of_rejected_rows_an_output_refused import _ends, _files, _repeat
from tests.integration.cli.test_rows_no_output_can_hold import _die

runner = CliRunner()

_NOT_ASCII = "\u0142"
_GOOD = ({"id": 1, "n": 5}, {"id": 3, "n": 7})
_ODD = {"id": 2, "n": None, "name": _NOT_ASCII}
_END = {"fallback": "sink_fallback_to_failsink", "discard": "sink_discarded", "refused_there_too": "sink_discarded"}
_GOOD_ENDS = {
    "transform": {"default_flow": 2},
    "gate": {"gate_routed": 2},
    "batch": {"buffered": 3, "batch_consumed": 2, "default_flow": 2},
}


def _json(path: Path) -> dict[str, object]:
    return {"path": str(path), "format": "jsonl", "schema": {"mode": "observed"}}


def _step(failed_at: str) -> dict[str, object]:
    """The part that every row reaches, and that sends the rows it fails to ``errors``."""
    common: dict[str, object] = {"name": "work", "input": "numbers", "on_error": "errors"}
    if failed_at == "gate":
        return {"gates": [{**common, "condition": "row['n'] * 2 > 0", "routes": {"true": "out", "false": "out"}}]}
    if failed_at == "batch":
        options = {"schema": {"mode": "observed"}, "value_field": "n"}
        batch = {**common, "plugin": "batch_stats", "on_success": "out", "trigger": {"count": 1}, "output_mode": "transform"}
        return {"aggregations": [{**batch, "options": options}]}
    options = {"schema": {"mode": "observed"}, "operations": [{"target": "x", "expression": "row['n'] * 2"}]}
    return {"transforms": [{**common, "plugin": "value_transform", "on_success": "out", "options": options}]}


def _settings(root: Path, *, way: str, rows: tuple[dict[str, object], ...] | None = None, failed_at: str = "transform") -> Path:
    root.mkdir()
    rows = rows or (_GOOD[0], _ODD, _GOOD[1])
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    csv = {"path": str(root / "errors.csv"), "schema": {"mode": "observed"}, "encoding": "ascii"}
    sinks: dict[str, Any] = {
        "out": {"plugin": "json", "on_write_failure": "discard", "options": _json(root / "out.jsonl")},
        "errors": {"plugin": "csv", "on_write_failure": "discard" if way == "discard" else "fallback", "options": csv},
    }
    if way != "discard":
        sinks["fallback"] = {"plugin": "json", "on_write_failure": "discard", "options": _json(root / "fallback.jsonl")}
    if way == "refused_there_too":
        sinks["fallback"]["options"]["schema"] = {"mode": "observed", "required_fields": ["absent"]}
    source = {**_json(root / "in.jsonl"), "on_validation_failure": "discard", "snapshot_for_resume": True}
    config = {
        "sources": {"rows": {"plugin": "json", "on_success": "numbers", "options": source}},
        **_step(failed_at),
        "sinks": sinks,
        "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
        "payload_store": {"base_path": str(root / "payloads")},
    }
    settings = root / "settings.yaml"
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return settings


def _run(settings: Path) -> Result:
    return runner.invoke(app, ["run", "--settings", str(settings), "--execute", "--format", "json"])


def _event(result: Result, name: str) -> dict[str, Any]:
    [event] = [json.loads(line) for line in result.stdout.splitlines() if line.startswith(f'{{"event": "{name}"')]
    return dict(event)


def _end(result: Result) -> tuple[int, ...]:
    """Exit code, and the rows processed, succeeded, failed, quarantined and sent to a fallback that the command reports."""
    summary = _event(result, "run_completed")
    return (result.exit_code, *(summary[key] for key in ("total_rows", "succeeded", "failed", "quarantined", "sent_to_fallback")))


def _paths(root: Path) -> dict[str, int]:
    return {path: len(rows) for path, rows in _errors_by_end(root).items()}


def _assert_readers(root: Path, *, discarded: int, transform_failures: int = 1) -> None:
    """The web accounting and the MCP report read the same counts from the audit, and both name the step."""
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
        accounting = load_run_accounting_from_db(db, landscape_run_id=run_id)
        tokens, routing = accounting.tokens, accounting.routing
        assert (tokens.succeeded, tokens.failed, tokens.structural, tokens.pending) == (2, 1, 0, 0)
        assert tokens.terminal == tokens.emitted == 3
        # Its error output did not take it, so it is not among the rows routed there; no source rejected it.
        assert (routing.routed_failure, routing.quarantined, routing.discarded) == (0, 0, discarded)
        assert accounting.integrity.closure == "closed"
        factory = RecorderFactory.read_only(db)
        assert "quarantined_rows" not in {problem["type"] for problem in diagnose(db, factory)["problems"]}
        assert sum(category.count for category in load_top_failure_categories(db, run_id)) == transform_failures
        summary = get_run_summary(db, factory, run_id)
        assert "errors" in summary
        assert summary["errors"]["transform"] == transform_failures
    finally:
        db.close()


@pytest.mark.parametrize("way", ["fallback", "discard", "refused_there_too"])
@pytest.mark.parametrize("failed_at", _GOOD_ENDS)
def test_a_failed_row_that_its_error_output_refuses_counts_as_failed(tmp_path: Path, failed_at: str, way: str) -> None:
    root = tmp_path / "run"

    result = _run(_settings(root, way=way, failed_at=failed_at))

    assert (_end(result), _status(root)) == ((1, 3, 2, 1, 0, 0), "completed_with_failures"), result.output
    # The stored outcome still names the delivery.
    assert _paths(root) == {**_GOOD_ENDS[failed_at], _END[way]: 1}
    assert (root / "fallback.jsonl").exists() is (way == "fallback")


@pytest.mark.parametrize("way", ["fallback", "discard", "refused_there_too"])
def test_every_reader_counts_it_and_names_the_step(tmp_path: Path, way: str) -> None:
    root = tmp_path / "run"

    result = _run(_settings(root, way=way))

    completed = _event(result, "execution_result")
    [reason] = completed["rows_not_completed_by_reason"]
    assert (completed["rows_not_completed_total"], reason["count"]) == (1, 1)
    assert str(reason["node_id"]).startswith("transform_work_")
    _assert_readers(root, discarded=0 if way == "fallback" else 1)


def test_the_closing_line_counts_it_as_failed(tmp_path: Path) -> None:
    settings = _settings(tmp_path / "run", way="fallback")

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert "Run PARTIAL: 3 rows processed | \u27132 succeeded | \u27171 failed |" in result.stdout
    assert "sent to a fallback output" not in result.stdout
    assert "Rows not completed (showing 1 of 1 transform failure)" in result.stdout


def test_a_run_whose_every_row_failed_ends_alike_on_the_fallback_and_on_the_error_output(tmp_path: Path) -> None:
    ends = {}
    for name, text in (("taken", "plain"), ("refused", _NOT_ASCII)):
        root = tmp_path / name
        ends[name] = (_end(_run(_settings(root, way="fallback", rows=({**_ODD, "name": text},)))), _status(root))

    assert ends["refused"] == ends["taken"] == ((2, 1, 0, 1, 0, 0), "failed")


def test_a_row_that_no_step_failed_is_still_only_sent_to_the_fallback(tmp_path: Path) -> None:
    """The contrast: the same output refuses the same text, but the row got through the step."""
    root = tmp_path / "run"
    settings = _settings(root, way="fallback", rows=(_GOOD[0], {**_ODD, "n": 6}, _GOOD[1]))
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["transforms"][0]["on_success"] = "errors"
    config["transforms"][0]["on_error"] = "out"
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    result = _run(settings)

    assert (_end(result), _status(root)) == ((0, 3, 2, 0, 0, 1), "completed"), result.output


@pytest.mark.parametrize(
    ("way", "point", "nth"),
    [
        # Writes: out, the refusals of errors, fallback. With ``discard`` only the first.
        *(
            ("fallback", point, nth)
            for point in ("after_reservation", "after_plan_cas", "after_finalize_before_response")
            for nth in (1, 2)
        ),
        ("discard", "after_plan_cas", 1),
        ("discard", "after_finalize_before_response", 1),
    ],
)
def test_a_resumed_run_counts_it_like_the_uncut_one(tmp_path: Path, way: str, point: str, nth: int) -> None:
    root = tmp_path / "run"
    settings = _settings(root, way=way)
    run_id = _die(root, settings, point=point, nth=nth)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute", "--format", "json"])

    assert (_end(resumed), _status(root)) == ((1, 3, 2, 1, 0, 0), "completed_with_failures"), resumed.output
    assert _paths(root) == {"default_flow": 2, _END[way]: 1}
    _assert_readers(root, discarded=0 if way == "fallback" else 1)


@pytest.mark.parametrize("mode", ["replay", "verify"])
@pytest.mark.parametrize("way", ["fallback", "discard"])
def test_a_repeated_run_counts_it_like_the_first_and_writes_nothing(tmp_path: Path, way: str, mode: str) -> None:
    root = tmp_path / "run"
    settings = _settings(root, way=way)
    live = _run(settings)
    run_id = str(_event(live, "run_completed")["run_id"])
    written = _files(root)

    repeated = _repeat(settings, run_id, mode)

    assert (live.exit_code, repeated.exit_code) == (1, 1), repeated.output
    assert "\u27171 failed |" in repeated.output
    assert _files(root) == written
    ends = _ends(root)
    assert len(ends) == 2
    assert len({json.dumps(rows) for rows in ends.values()}) == 1
