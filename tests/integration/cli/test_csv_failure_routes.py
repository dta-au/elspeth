"""Read the published file, including rows that arrived on different routes."""

import csv
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.engine.executors.sink_effects import SinkEffectExecutionSeam
from tests.integration.cli.test_resume_finishes_open_writes_first import _stop_and_die


def _settings(
    root: Path, data: str, *, steps: str = "", mode: str = "write", fmt: str = "csv", headers: str = "", schema: str = "{mode: observed}"
) -> Path:
    (root / "in.csv").write_text("id,name\n" + data)
    path = root / "settings.yaml"
    path.write_text(f"""
sources:
  rows:
    plugin: csv
    on_success: {"first" if steps else "out"}
    options:
      path: {root / "in.csv"}
      schema: {{mode: fixed, fields: ["id: int", "name: str"]}}
      on_validation_failure: aux
      snapshot_for_resume: true
{steps}
sinks:
  out:
    plugin: csv
    on_write_failure: discard
    options: {{path: {root / "out.csv"}, schema: {{mode: observed}}}}
  aux:
    plugin: {"csv" if fmt == "csv" else "json"}
    on_write_failure: discard
    options:
      path: {root / f"aux.{fmt}"}
      mode: {mode}
      schema: {schema}
      {"format: jsonl" if fmt == "jsonl" else headers}
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
""")
    return path


def _read(root: Path) -> list[dict[str, str]]:
    with (root / "aux.csv").open(newline="") as stream:
        rows = list(csv.DictReader(stream, strict=True))
    assert all(None not in row and None not in row.values() for row in rows)
    return rows


@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
@pytest.mark.parametrize("data", ["bad,A\n2,B,X,Y\n3\nwrong,D\n", "2,B,X,Y\nbad,A\nwrong,D\n"])
def test_source_rejections_keep_each_input(tmp_path: Path, data: str, fmt: str) -> None:
    settings = _settings(tmp_path, data, fmt=fmt)
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 1, (result.output, result.exception)
    rows = _read(tmp_path) if fmt == "csv" else [json.loads(line) for line in (tmp_path / "aux.jsonl").read_text().splitlines()]
    assert [row.get("__raw_line__") or f"{row['id']},{row['name']}" for row in rows] == data.splitlines()


@pytest.mark.parametrize("mode", ["write", "append"])
def test_unmapped_source_rejection_keeps_its_field_name(tmp_path: Path, mode: str) -> None:
    settings = _settings(tmp_path, "bad,A\n", mode=mode, headers="headers: {id: ID}")
    expected = []
    if mode == "append":
        (tmp_path / "aux.csv").write_text("ID\nold\n")
        expected.append({"ID": "old", "name": ""})
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 1, (result.output, result.exception)
    assert _read(tmp_path) == [*expected, {"ID": "bad", "name": "A"}]


_STEPS = """
transforms:
  - name: add
    plugin: value_transform
    input: first
    on_success: second
    on_error: aux
    options:
      schema: {mode: observed}
      operations:
        - target: x__fallback
          expression: "10 / row['id']"
  - name: convert
    plugin: type_coerce
    input: second
    on_success: out
    on_error: aux
    options:
      schema: {mode: observed}
      conversions: [{field: name, to: int}]
"""


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("mode", ["write", "append"])
def test_step_failures_keep_added_fields(tmp_path: Path, reverse: bool, mode: str) -> None:
    lines = ["0,A\n", "2,B\n", "0,C\n", "4,D\n"]
    if reverse:
        lines.reverse()
    settings = _settings(tmp_path, "".join(lines), steps=_STEPS, mode=mode)
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 2, (result.output, result.exception)
    rows = _read(tmp_path)
    expected = [("A", ""), ("B", "5"), ("C", ""), ("D", "2.5")]
    if reverse:
        expected.reverse()
    assert [(row["name"], row["x__fallback"]) for row in rows] == expected


_TWO_COLUMNS = 'fields: ["id: int", "name: str"]'


def test_a_flexible_error_output_adds_the_columns_of_the_failed_rows(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "0,A\n2,B\n0,C\n", steps=_STEPS, schema=f"{{mode: flexible, {_TWO_COLUMNS}}}")
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 2, (result.output, result.exception)
    assert [(row["name"], row["x__fallback"]) for row in _read(tmp_path)] == [("A", ""), ("B", "5"), ("C", "")]


def test_a_fixed_error_output_is_refused_when_its_rows_carry_another_column(tmp_path: Path) -> None:
    """Every row that fails in the second step already has the column of the first one."""
    settings = _settings(tmp_path, "0,A\n2,B\n0,C\n", steps=_STEPS, schema=f"{{mode: fixed, {_TWO_COLUMNS}}}")
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 1, (result.output, result.exception)
    assert "on the error route from 'transform_convert_" in result.output
    assert "Extra fields forbidden by consumer: x__fallback" in result.output
    assert not (tmp_path / "aux.csv").exists()
    assert not (tmp_path / "out.csv").exists()


def test_a_fixed_error_output_takes_the_rows_that_fit(tmp_path: Path) -> None:
    """A row that fails in the first step arrives as it entered, without the column the step would add."""
    steps = _STEPS.replace("on_success: out\n    on_error: aux", "on_success: out\n    on_error: discard")
    assert steps.count("on_error: aux") == 1
    settings = _settings(tmp_path, "0,A\n2,7\n0,C\n", steps=steps, schema=f"{{mode: fixed, {_TWO_COLUMNS}}}")
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 1, (result.output, result.exception)
    assert _read(tmp_path) == [{"id": "0", "name": "A"}, {"id": "0", "name": "C"}]


def test_normal_rows_cannot_borrow_failure_columns(tmp_path: Path) -> None:
    steps = """
gates:
  - name: direct
    input: first
    condition: "row['id'] == 1"
    on_error: discard
    routes: {'true': aux, 'false': enrich}
  - name: send
    input: converted
    condition: "row['id'] == 3"
    on_error: discard
    routes: {'true': aux, 'false': out}
""" + _STEPS.replace("input: first", "input: enrich").replace("on_success: out", "on_success: converted")
    settings = _settings(tmp_path, "1,A\n2,B\n3,9\n4,8\n", steps=steps)
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 1, (result.output, result.exception)
    rows = _read(tmp_path)
    assert sorted((row["id"], row["x__fallback"]) for row in rows) == [("1", ""), ("2", "5")]


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize(
    ("headers", "heading"),
    [("headers: {id: ID, name: Name, x__fallback: Extra}", "Extra"), ("headers: {id: ID, name: Name}", "x__fallback")],
)
def test_resume_widens_mapped_failure_columns(tmp_path: Path, mode: str, headers: str, heading: str) -> None:
    settings = _settings(tmp_path, "0,A\n2,B\n0,C\n4,D\n", steps=_STEPS, mode=mode, headers=headers)
    run, _ = _stop_and_die(tmp_path, settings, stop_after=1, seam=SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE, nth=1)
    result = CliRunner().invoke(app, ["resume", run, "--settings", str(settings), "--execute"])
    assert result.exit_code == 2, (result.output, result.exception)
    rows = _read(tmp_path)
    assert list(rows[0]) == ["ID", "Name", heading]
    assert [(row["Name"], row[heading]) for row in rows] == [("A", ""), ("B", "5"), ("C", ""), ("D", "2.5")]
