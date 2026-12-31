"""CSV records stay separate across command-line runs."""

from __future__ import annotations

import csv
import sqlite3
from contextlib import closing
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
from tests.integration.cli.test_an_earlier_file_never_blocks_a_replacement import _release_leases
from tests.integration.cli.test_resume_finishes_open_writes_first import _write as write_settings
from tests.integration.pipeline.test_builtin_sink_effect_recovery import _begin, _register_sink, _tokens, _write
from tests.unit.plugins.sinks.test_local_file_sink_effects import _CTX, _prepare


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


def _damage_at_inspection(monkeypatch: pytest.MonkeyPatch, path: Path, damage: bytes) -> None:
    inspect = CSVSink.inspect_effect

    def change(sink, request, ctx):
        if sink.write_target().display == str(path):
            path.write_bytes(damage)
        return inspect(sink, request, ctx)

    monkeypatch.setattr(CSVSink, "inspect_effect", change)


@pytest.mark.parametrize("again", [False, True])
def test_repair_quoted_cell_and_resume_the_same_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, again: bool) -> None:
    root = tmp_path / "run"
    first, second = root / "first.csv", root / "second.csv"
    settings = write_settings(
        root,
        [("a", "ann"), ("b", "bob"), ("b", "cat")],
        f"""gates:
  - name: split
    input: gate_in
    condition: "row['dest'] == 'a'"
    on_error: discard
    routes: {{'true': first, 'false': second}}
sinks:
  first:
    plugin: csv
    on_write_failure: discard
    options: {{path: {first}, mode: append, collision_policy: append_or_create, schema: {{mode: observed}}}}
  second:
    plugin: csv
    on_write_failure: discard
    options: {{path: {second}, mode: append, collision_policy: append_or_create, schema: {{mode: observed}}}}
""",
    )
    before = b'dest,id,name\nb,9,"old'
    second.write_bytes(before + b'"\n')
    runner = CliRunner()
    args = ["--settings", str(settings), "--execute"]
    with monkeypatch.context() as patch:
        _damage_at_inspection(patch, second, before)
        refused = runner.invoke(app, ["run", *args])
    assert refused.exit_code != 0
    assert "Close the quoted cell in the file and resume the same run with unchanged settings." in refused.stderr
    assert second.read_bytes() == before
    original = first.stat()
    run_id = _release_leases(root)
    with second.open("ab") as stream:
        stream.write(b'"\n')
    resume = ["resume", run_id, *args]
    if again:
        reached = []

        def cut(self: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.AFTER_PLAN_CAS:
                reached.append(seam)
                raise SinkEffectInjectedFault(seam)

        with monkeypatch.context() as patch:
            patch.setattr(SinkEffectCoordinator, "_fault", cut)
            interrupted = runner.invoke(app, resume)
        assert interrupted.exit_code != 0 and reached == [SinkEffectExecutionSeam.AFTER_PLAN_CAS], interrupted.output
        assert _release_leases(root) == run_id
    result = runner.invoke(app, resume)
    assert result.exit_code == 0, result.output
    with closing(sqlite3.connect(root / "audit.db")) as conn:
        assert conn.execute("SELECT run_id, status FROM runs").fetchall() == [(run_id, "completed")]
        assert conn.execute("SELECT count(*) FROM sink_effect_attempts WHERE action='commit'").fetchone() == (2,)
    assert (first.stat().st_ino, first.stat().st_mtime_ns) == (original.st_ino, original.st_mtime_ns)
    assert first.read_text().splitlines() == ["dest,id,name", "a,0,ann"]
    assert second.read_text().splitlines() == ["dest,id,name", 'b,9,"old"', "b,1,bob", "b,2,cat"]


def test_restore_complete_file_and_resume_after_cut_character(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "run"
    target = root / "out.csv"
    settings = write_settings(
        root,
        [("a", "new")],
        f"""sinks:
  gate_in:
    plugin: csv
    on_write_failure: discard
    options: {{path: {target}, mode: append, collision_policy: append_or_create, schema: {{mode: observed}}}}
""",
    )
    sink = inject_write_failure(CSVSink({"path": str(target), "schema": {"mode": "observed"}}))
    sink.commit_effect(_prepare(sink, effect_id="1" * 64, rows=[{"id": 9, "dest": "a", "name": "雪"}]), _CTX)
    original = target.read_bytes()
    runner = CliRunner()
    args = ["--settings", str(settings), "--execute"]
    with monkeypatch.context() as patch:
        _damage_at_inspection(patch, target, original[:-3])
        refused = runner.invoke(app, ["run", *args])
    assert refused.exit_code != 0, refused.output
    assert "Restore the complete file and resume the same run with unchanged settings." in refused.stderr
    assert target.read_bytes() == original[:-3]

    run_id = _release_leases(root)
    target.write_bytes(original)
    result = runner.invoke(app, ["resume", run_id, *args])
    assert result.exit_code == 0, result.output
    assert target.read_bytes() == original + b"0,a,new\r\n"
    with closing(sqlite3.connect(root / "audit.db")) as conn:
        assert conn.execute("SELECT run_id, status FROM runs").fetchall() == [(run_id, "completed")]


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
