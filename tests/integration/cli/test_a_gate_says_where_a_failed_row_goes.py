"""A gate has to say where a row goes when no route can be chosen for it, and only that row goes there.

Through the real command line: settings without ``on_error`` are refused before
anything runs; with it, one row's failure never ends the run, wherever the row
stands and wherever the gate stands.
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
from elspeth.core.landscape.schema import node_states_table, nodes_table, token_outcomes_table
from tests.integration.cli.test_a_gate_asked_again_after_a_kill import _die

_FAILED = "gate expression evaluation failed"
#: What the condition does, its routes, a value it can judge, one it cannot, and the reason that the audit records.
_FAILURES = {
    "index": ("row['n'][0] == 'a'", ("true", "false"), "abc", "", f"{_FAILED}: index out of range"),
    "division": ("10 / row['n'] > 1", ("true", "false"), 2, 0, f"{_FAILED}: division by zero"),
    "types": ("row['n'] == 'ok' or row['n'] > 1", ("true", "false"), "ok", "late", f"{_FAILED}: incompatible runtime types"),
    "unknown_route": ("row['n']", ("a", "b"), "a", "zzz", f"{_FAILED}: the result is not one of the gate's routes"),
    "blank_cell": ("row['n']", ("a", "b"), "a", "", f"{_FAILED}: the result is not one of the gate's routes"),
    "blanks_around_a_route": ("row['n']", ("a", "b"), "a", " a ", f"{_FAILED}: the result is not one of the gate's routes"),
    "null_route": ("row['n']", ("a", "b"), "a", None, f"{_FAILED}: the result is neither a boolean nor a text"),
}


def _output(root: Path, name: str) -> dict[str, Any]:
    options = {"path": str(root / f"{name}.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}}
    return {"plugin": "json", "on_write_failure": "discard", "options": options}


def _settings(root: Path, rows: list[dict[str, Any]], pipeline: dict[str, Any], *outputs: str) -> Path:
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    source = {
        "path": str(root / "in.jsonl"),
        "format": "jsonl",
        "schema": {"mode": "observed"},
        "on_validation_failure": "discard",
        "snapshot_for_resume": True,
    }
    settings = {
        "sources": {"rows": {"plugin": "json", "on_success": "rows", "options": source}},
        **pipeline,
        "sinks": {name: _output(root, name) for name in outputs},
        "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
        "payload_store": {"base_path": str(root / "payloads")},
    }
    path = root / "settings.yaml"
    path.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")
    return path


def _run(settings: Path, *arguments: str) -> Result:
    return CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(settings), *(arguments or ("--execute",))])


def _ids(root: Path, output: str) -> list[int]:
    path = root / f"{output}.jsonl"
    return [json.loads(line)["id"] for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _audit(root: Path, gate: str) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """Return the errors of the failed states of ``gate``, and how the rows of these same states ended."""
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            failed = conn.execute(
                select(node_states_table.c.token_id, node_states_table.c.error_json)
                .join(nodes_table, nodes_table.c.node_id == node_states_table.c.node_id)
                .where(nodes_table.c.plugin_name == f"config_gate:{gate}", node_states_table.c.status == "failed")
            ).all()
            ends = conn.execute(
                select(token_outcomes_table.c.path, token_outcomes_table.c.sink_name).where(
                    token_outcomes_table.c.token_id.in_([state.token_id for state in failed]), token_outcomes_table.c.outcome == "failure"
                )
            )
            return [json.loads(state.error_json) for state in failed], [(end.path, end.sink_name) for end in ends]
    finally:
        db.close()


def _gate(kind: str, on_error: str) -> dict[str, Any]:
    condition, labels, *_ = _FAILURES[kind]
    return {"name": "check", "input": "rows", "condition": condition, "routes": dict.fromkeys(labels, "good"), "on_error": on_error}


@pytest.mark.parametrize("command", [(), ("--execute",), ("--dry-run",)], ids=["check", "execute", "dry_run"])
@pytest.mark.parametrize("written", [{}, {"on_error": None}, {"on_error": " "}], ids=["missing", "null", "blank"])
def test_a_gate_that_does_not_say_it_is_refused_before_anything_runs(
    tmp_path: Path, command: tuple[str, ...], written: dict[str, Any]
) -> None:
    gate = _gate("division", "discard")
    del gate["on_error"]
    settings = _settings(tmp_path, [{"id": 1, "n": 2}], {"gates": [gate | written]}, "good")

    refused = _run(settings, *command)

    assert refused.exit_code == 1, refused.output
    said = " ".join(refused.output.replace("│", " ").split())
    assert "on_error" in said, refused.output
    if written.get("on_error") is None:
        assert "Gate 'check'" in said, refused.output
    assert "sink name" in said and "'discard'" in said, refused.output
    assert not (tmp_path / "good.jsonl").exists()
    assert not (tmp_path / "audit.db").exists()


@pytest.mark.parametrize("on_error", ["discard", "bad"])
@pytest.mark.parametrize("position", ["first", "last"])
@pytest.mark.parametrize("kind", _FAILURES)
def test_only_the_row_that_fails_goes_where_on_error_says(tmp_path: Path, kind: str, position: str, on_error: str) -> None:
    _, _, good, bad, reason = _FAILURES[kind]
    failing = 1 if position == "first" else 3
    rows = [{"id": number, "n": bad if number == failing else good} for number in (1, 2, 3)]
    outputs = ("good", "bad") if on_error == "bad" else ("good",)

    result = _run(_settings(tmp_path, rows, {"gates": [_gate(kind, on_error)]}, *outputs))

    assert result.exit_code == 1, result.output
    assert "Run PARTIAL: 3 rows processed" in result.output
    assert _ids(tmp_path, "good") == [number for number in (1, 2, 3) if number != failing]
    assert _ids(tmp_path, "bad") == ([failing] if on_error == "bad" else [])
    errors, ends = _audit(tmp_path, "check")
    assert errors == [{"exception": reason, "type": "ExpressionEvaluationError"}]
    assert ends == [("on_error_routed", "bad") if on_error == "bad" else ("gate_error_discarded", None)]


def _behind_a_fork(join: dict[str, Any], on_error: str) -> dict[str, Any]:
    split = {
        "name": "split",
        "input": "rows",
        "condition": "True",
        "routes": {"true": "fork", "false": "good"},
        "fork_to": ["left", "right"],
        "on_error": "discard",
    }
    check = _gate("division", on_error) | {"input": "left", "routes": {"true": "checked", "false": "checked"}}
    return {"gates": [split, check], **join}


_JOINS = {
    "require_all": {
        "coalesce": [{"name": "joined", "branches": {"left": "checked", "right": "right"}, "policy": "require_all", "merge": "nested"}]
    },
    "best_effort": {
        "coalesce": [
            {
                "name": "joined",
                "branches": {"left": "checked", "right": "right"},
                "policy": "best_effort",
                "timeout_seconds": 3600,
                "merge": "nested",
            }
        ]
    },
    "row_union": {"row_unions": [{"name": "joined", "branches": {"left": "checked", "right": "right"}, "on_success": "united"}]},
}


@pytest.mark.parametrize("on_error", ["discard", "bad", "joined"])
@pytest.mark.parametrize("failing", [1, 3], ids=["first", "last"])
@pytest.mark.parametrize("join", _JOINS)
def test_a_failed_row_in_a_branch_settles_its_group(tmp_path: Path, join: str, failing: int, on_error: str) -> None:
    """The group of the failed row is closed at once, the other groups come out whole, and the run ends."""
    after = {
        "transforms": [
            {
                "name": "label",
                "plugin": "value_transform",
                "input": "united" if join == "row_union" else "joined",
                "on_success": "good",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}, "operations": [{"target": "seen", "expression": "'yes'"}]},
            }
        ]
    }
    rows = [{"id": number, "n": 0 if number == failing else 2} for number in (1, 2, 3)]
    outputs = ("good", "bad") if on_error == "bad" else ("good",)

    result = _run(_settings(tmp_path, rows, _behind_a_fork(_JOINS[join], on_error) | after, *outputs))

    assert result.exit_code == 1, result.output
    written = [json.loads(line) for line in (tmp_path / "good.jsonl").read_text(encoding="utf-8").splitlines()]
    came_out = sorted((row if join == "row_union" else row.get("left", row["right"]))["id"] for row in written)
    whole = [number for number in (1, 2, 3) if number != failing]
    if join == "require_all":
        assert came_out == whole
    elif join == "best_effort":
        assert came_out == [1, 2, 3]
        [alone] = [row for row in written if "left" not in row]
        assert alone["right"]["id"] == failing
    else:
        assert came_out == sorted(whole * 2)
    assert _ids(tmp_path, "bad") == ([failing] if on_error == "bad" else [])
    errors, ends = _audit(tmp_path, "check")
    assert errors == [{"exception": f"{_FAILED}: division by zero", "type": "ExpressionEvaluationError"}]
    assert ends == [("on_error_routed", "bad") if on_error == "bad" else ("gate_error_discarded", None)]


@pytest.mark.parametrize("kind", ["division", "unknown_route", "null_route"])
def test_a_row_that_was_being_handed_to_its_output_at_a_kill_arrives_there_after_a_resume(tmp_path: Path, kind: str) -> None:
    _, _, good, bad, reason = _FAILURES[kind]
    rows = [{"id": 1, "n": bad}, {"id": 2, "n": good}, {"id": 3, "n": bad}]
    settings = str(_settings(tmp_path, rows, {"gates": [_gate(kind, "bad")]}, "good", "bad"))
    # The child dies at its second hand-over: the first failed row is parked for its output, row 2 has its decision.
    run_id = _die(tmp_path, "2", "straight", args=("run", "--settings", settings, "--execute"))

    resumed = CliRunner().invoke(app, ["resume", run_id, "--settings", settings, "--execute"])

    assert resumed.exit_code == 1, resumed.output
    assert (_ids(tmp_path, "good"), sorted(_ids(tmp_path, "bad"))) == ([2], [1, 3])
    errors, ends = _audit(tmp_path, "check")
    assert [error["exception"] for error in errors] == [reason, reason]
    assert ends == [("on_error_routed", "bad")] * 2
