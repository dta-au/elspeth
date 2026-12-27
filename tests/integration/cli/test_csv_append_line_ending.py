"""CSV records stay separate across command-line runs."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape.database import LandscapeDB
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
    SinkEffectUnknownError,
)
from elspeth.plugins.sinks.csv_sink import CSVSink
from tests.fixtures.base_classes import inject_write_failure
from tests.integration.pipeline.test_builtin_sink_effect_recovery import _begin, _register_sink, _tokens, _write


def _csv_append_settings(root: Path) -> Path:
    (root / "in.csv").write_bytes(b"id,name\n1,a\n2,b\n")
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: out
    options:
      path: {root / "in.csv"}
      schema: {{mode: fixed, fields: ["id: int", "name: str"]}}
      on_validation_failure: discard
sinks:
  out:
    plugin: csv
    on_write_failure: discard
    options:
      path: {root / "out.csv"}
      mode: append
      collision_policy: append_or_create
      schema: {{mode: observed}}
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
""",
        encoding="utf-8",
    )
    return settings


@pytest.mark.parametrize(
    ("before", "existing", "runs"),
    [
        pytest.param(b"id,name\n0,z", [["0", "z"]], 1, id="record"),
        pytest.param(b"id,name", [], 1, id="header"),
        pytest.param(b"id,name\n0,z", [["0", "z"]], 2, id="repeat"),
    ],
)
def test_run_appends_csv_records(tmp_path: Path, before: bytes, existing: list[list[str]], runs: int) -> None:
    settings = _csv_append_settings(tmp_path)
    target = tmp_path / "out.csv"
    target.write_bytes(before)
    runner = CliRunner()
    expected = [["id", "name"], *existing]
    for _ in range(runs):
        result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])
        assert result.exit_code == 0, result.output
        expected.extend([["1", "a"], ["2", "b"]])
        with target.open(encoding="utf-8", newline="") as stream:
            assert list(csv.reader(stream, strict=True)) == expected


def test_run_refuses_append_inside_quoted_cell(tmp_path: Path) -> None:
    settings = _csv_append_settings(tmp_path)
    target = tmp_path / "out.csv"
    before = b'id,name\n0,"unfinished\r\n'
    target.write_bytes(before)

    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code != 0, result.output
    assert "the file ends inside a quoted cell" in result.stderr
    assert target.read_bytes() == before


def test_resume_append_with_lost_stage(tmp_path: Path) -> None:
    target = tmp_path / "out.csv"
    before = b"id,name\n0,z"
    target.write_bytes(before)
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        factory, run_id, source = _begin(db)
        node_id = _register_sink(factory, run_id, name="output", plugin_name="csv")
        tokens = _tokens(factory, run_id=run_id, source_id=source, rows=[{"id": 1, "name": "a"}])

        def sink() -> CSVSink:
            output = inject_write_failure(CSVSink({"path": str(target), "mode": "append", "schema": {"mode": "observed"}}))
            output.node_id = node_id
            return output

        def interrupt(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.AFTER_PLAN_CAS:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            _write(factory=factory, run_id=run_id, sink=sink(), tokens=tokens, fault_hook=interrupt)
        (effect,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        plan = SinkEffectCoordinator._load_plan(effect)
        stage = Path(str(plan.safe_evidence["staging_path"]))
        assert stage.read_bytes() == before + b"\r\n1,a\r\n"
        assert target.read_bytes() == before
        stage.unlink()

        with pytest.raises(SinkEffectUnknownError) as error:
            _write(factory=factory, run_id=run_id, sink=sink(), tokens=tokens)
        assert error.value.effect_id == effect.effect_id
        assert target.read_bytes() == before
