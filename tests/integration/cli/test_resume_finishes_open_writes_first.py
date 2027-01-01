"""A resumed run first finishes the output writes the cut left open, then writes new rows.

The writes to one output are a chain: the next one waits until the one before
it is finished. A run that is told to stop writes the rows it has, and it can
die in the middle of that. The resumed run then holds the rows of the open
write and new rows for the same output. When the new rows went first, their
write waited for one that only the same run could finish, and the resume
failed after the lease time, every time.

Each case runs the real command line in a child process that stops after some
rows and dies hard at one point of a later write, then resumes it.
"""

from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

import elspeth
from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import runs_table, sink_effects_table
from elspeth.engine.executors import sink_effects
from elspeth.engine.executors.sink_effects import SinkEffectExecutionSeam
from tests.fixtures.delivered_rows import assert_delivered_rows_are_in_the_files_once
from tests.fixtures.landscape import expire_leader_seat, expire_sink_effect_lease

runner = CliRunner()

# The child asks for a stop after ``stop_after`` rows, as Ctrl-C does, and dies
# at the ``nth`` time a sink write reaches ``seam``. ``os._exit`` is a hard
# death: no ``finally``, no seat release, no sink cleanup.
_CHILD = """
import os
import signal
import sys

stop_after, seam, nth, args = int(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4:]
from elspeth.engine.executors import sink_effects
from elspeth.engine.processor import RowProcessor

rows_seen = 0
seams_seen = 0
process_row = RowProcessor.process_row


def _process_row(self, *positional, **named):
    global rows_seen
    results = process_row(self, *positional, **named)
    rows_seen += 1
    if rows_seen == stop_after:
        os.kill(os.getpid(), signal.SIGINT)
    return results


def _fault(self, reached):
    global seams_seen
    if reached.value == seam:
        seams_seen += 1
        if seams_seen == nth:
            os._exit(137)


RowProcessor.process_row = _process_row
sink_effects.SinkEffectCoordinator._fault = _fault
from elspeth.cli import app

app(args)
"""

_PREPARED = SinkEffectExecutionSeam.AFTER_PLAN_CAS
_COMMITTED = SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE
_RESERVED = SinkEffectExecutionSeam.AFTER_RESERVATION


def _write(root: Path, rows: list[tuple[str, str]], body: str) -> Path:
    root.mkdir()
    (root / "in.csv").write_text(
        "id,dest,name\n" + "".join(f"{index},{dest},{name}\n" for index, (dest, name) in enumerate(rows)), encoding="utf-8"
    )
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: gate_in
    options:
      path: {root / "in.csv"}
      schema: {{mode: fixed, fields: ["id: int", "dest: str", "name: str"]}}
      on_validation_failure: discard
      snapshot_for_resume: true
{body}
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
"""
    )
    return settings


def _fallback_pipeline(
    root: Path, rows: list[tuple[str, str]], *, order: tuple[str, ...], mode: str, fmt: str = "csv", collision_policy: str | None = None
) -> Path:
    """``out`` is an ASCII file; rows it cannot hold go to ``aux``, which the gate also uses directly."""
    options = f"path: {root / f'aux.{fmt}'}, mode: {mode}, schema: {{mode: observed}}"
    if fmt != "csv":
        options += f", format: {fmt}"
    if collision_policy is not None:
        options += f", collision_policy: {collision_policy}"
    sinks = {
        "aux": f"""  aux:
    plugin: {"csv" if fmt == "csv" else "json"}
    on_write_failure: discard
    options: {{{options}}}
""",
        "out": f"""  out:
    plugin: csv
    on_write_failure: aux
    options: {{path: {root / "out.csv"}, encoding: ascii, schema: {{mode: observed}}}}
""",
    }
    return _write(
        root,
        rows,
        """gates:
  - name: split
    input: gate_in
    condition: "row['dest'] == 'aux'"
    on_error: discard
    routes: {'true': aux, 'false': out}
sinks:
"""
        + "".join(sinks[name] for name in order),
    )


def _two_group_pipeline(root: Path, rows: list[tuple[str, str]]) -> Path:
    """One output gets rows in two groups: those from the transform are written before those from the gate."""
    return _write(
        root,
        rows,
        f"""gates:
  - name: split
    input: gate_in
    condition: "row['dest'] == 'gate'"
    on_error: discard
    routes: {{'true': out, 'false': step}}
transforms:
  - name: pass
    plugin: passthrough
    input: step
    on_success: out
    on_error: discard
    options: {{schema: {{mode: observed}}}}
sinks:
  out:
    plugin: csv
    on_write_failure: discard
    options: {{path: {root / "out.csv"}, schema: {{mode: observed}}}}
""",
    )


def _names(path: Path) -> list[str]:
    with path.open(encoding="utf-8", newline="") as stream:
        return [row["name"] for row in csv.DictReader(stream)]


def _stop_and_die(
    root: Path, settings: Path, *, stop_after: int, seam: SinkEffectExecutionSeam, nth: int, lease_left: float = -1.0
) -> tuple[str, str]:
    """Return the run and the interrupted effect. A cut after finalization leaves no open lease."""
    child = root / "child.py"
    child.write_text(_CHILD)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(Path(elspeth.__file__).resolve().parents[1]), *filter(None, [env.get("PYTHONPATH")])])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    died = subprocess.run(
        [sys.executable, str(child), str(stop_after), seam.value, str(nth), "run", "--settings", str(settings), "--execute"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert died.returncode == 137, f"the child did not reach {seam.value} #{nth}:\n{died.stdout}\n{died.stderr}"
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            [run_id] = conn.execute(select(runs_table.c.run_id).where(runs_table.c.status == "running")).scalars().all()
            open_effects = conn.execute(
                select(sink_effects_table.c.effect_id, sink_effects_table.c.lease_owner).where(sink_effects_table.c.state != "finalized")
            ).all()
            if seam is SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE:
                assert open_effects == []
                effect_id = conn.execute(
                    select(sink_effects_table.c.effect_id).order_by(sink_effects_table.c.finalized_at.desc()).limit(1)
                ).scalar_one()
                lease_owner = None
            else:
                [(effect_id, lease_owner)] = open_effects
        expire_leader_seat(db, run_id)
        if lease_owner is not None:
            expire_sink_effect_lease(db.engine, effect_id, seconds_ago=-lease_left)
    finally:
        db.close()
    return run_id, effect_id


def _effects(root: Path, output: str, *, status: str = "completed") -> list[tuple[str, str]]:
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            assert conn.execute(select(runs_table.c.status)).scalars().all() == [status]
            return [
                (row.effect_id, row.state)
                for row in conn.execute(
                    select(sink_effects_table.c.effect_id, sink_effects_table.c.state)
                    .where(sink_effects_table.c.sink_node_id.like(f"%{output}%"))
                    .order_by(sink_effects_table.c.stream_sequence)
                )
            ]
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _no_wait_for_an_earlier_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one run that is left can only wait for itself, so any such wait fails the case at once instead of after 300 s."""

    def refuse(self: object, *, effect_id: str, deadline: float | None, original_error: Exception) -> float | None:
        raise original_error

    monkeypatch.setattr(sink_effects.SinkEffectCoordinator, "_wait_until_predecessor_finalized", refuse)


# ``out`` refuses the names with a letter ASCII does not have.
_BEFORE_STOP = [("out", "plain0"), ("out", "caf\u00e9")]
_AFTER_STOP = [("aux", "direct0"), ("out", "\u00fcber"), ("out", "plain1"), ("aux", "direct1")]


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("order", [("aux", "out"), ("out", "aux")], ids=["aux_first", "out_first"])
@pytest.mark.parametrize("seam", [_RESERVED, _PREPARED, _COMMITTED], ids=["reserved", "prepared", "committed"])
def test_an_open_fallback_write_is_finished_before_new_rows_of_that_output(
    tmp_path: Path, seam: SinkEffectExecutionSeam, order: tuple[str, ...], mode: str
) -> None:
    root = tmp_path / "run"
    settings = _fallback_pipeline(root, _BEFORE_STOP + _AFTER_STOP, order=order, mode=mode)
    # The first write is the one to ``out``, the second its fallback to ``aux``.
    run_id, open_effect = _stop_and_die(root, settings, stop_after=len(_BEFORE_STOP), seam=seam, nth=2)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert sorted(_names(root / "aux.csv")) == sorted(["direct0", "direct1", "caf\u00e9", "\u00fcber"])
    assert _names(root / "out.csv") == ["plain0", "plain1"]
    aux = _effects(root, "aux")
    assert aux[0] == (open_effect, "finalized")
    assert [state for _effect, state in aux] == ["finalized"] * 3
    _assert_delivered(root, _BEFORE_STOP + _AFTER_STOP)


def test_an_open_fallback_write_is_finished_when_its_output_gets_no_more_rows(tmp_path: Path) -> None:
    root = tmp_path / "run"
    settings = _fallback_pipeline(root, [*_BEFORE_STOP, ("out", "plain1")], order=("aux", "out"), mode="write")
    run_id, open_effect = _stop_and_die(root, settings, stop_after=len(_BEFORE_STOP), seam=_PREPARED, nth=2)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert _names(root / "aux.csv") == ["caf\u00e9"]
    assert _names(root / "out.csv") == ["plain0", "plain1"]
    assert _effects(root, "aux") == [(open_effect, "finalized")]


@pytest.mark.parametrize("seam", [_RESERVED, _PREPARED, _COMMITTED], ids=["reserved", "prepared", "committed"])
def test_an_open_write_is_finished_before_new_rows_of_another_group(tmp_path: Path, seam: SinkEffectExecutionSeam) -> None:
    root = tmp_path / "run"
    rows = [("step", "s0"), ("gate", "g0"), ("step", "s1"), ("gate", "g1")]
    settings = _two_group_pipeline(root, rows)
    run_id, open_effect = _stop_and_die(root, settings, stop_after=2, seam=seam, nth=2)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert sorted(_names(root / "out.csv")) == ["g0", "g1", "s0", "s1"]
    out = _effects(root, "out")
    assert out[1] == (open_effect, "finalized")
    assert [state for _effect, state in out] == ["finalized"] * 4


def test_the_new_leader_waits_for_the_dead_workers_lease_and_then_finishes_its_write(tmp_path: Path) -> None:
    """The open write still belongs to the dead worker when the resume starts; the new one takes it over when the lease ends."""
    root = tmp_path / "run"
    settings = _fallback_pipeline(root, _BEFORE_STOP + _AFTER_STOP, order=("aux", "out"), mode="write")
    run_id, open_effect = _stop_and_die(root, settings, stop_after=len(_BEFORE_STOP), seam=_COMMITTED, nth=2, lease_left=6.0)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert sorted(_names(root / "aux.csv")) == sorted(["direct0", "direct1", "caf\u00e9", "\u00fcber"])
    assert _effects(root, "aux")[0] == (open_effect, "finalized")


def _assert_delivered(root: Path, rows: list[tuple[str, str]], fmt: str = "csv") -> None:
    aux = root / f"aux.{fmt}"
    if fmt == "csv":
        held = _names(aux)
    else:
        text = aux.read_text(encoding="utf-8")
        held = [row["name"] for row in map(json.loads, text.splitlines())]
    assert_delivered_rows_are_in_the_files_once(
        root / "audit.db", row_names=[name for _dest, name in rows], held={"aux": held, "out": _names(root / "out.csv")}
    )


def _outputs(root: Path) -> dict[str, str]:
    """Every output file, without the one value that differs from run to run: the start time in each diverted row."""
    found = {path.name: path.read_text(encoding="utf-8") for path in sorted(root.glob("aux*")) + sorted(root.glob("out*"))}
    return {name: re.sub(r"\d{4}-\d\d-\d\dT[0-9:.]+\+00:00", "START", text) for name, text in found.items()}


_MODES: tuple[tuple[str, str | None], ...] = (
    ("write", None),
    ("write", "fail_if_exists"),
    ("write", "auto_increment"),
    ("append", "append_or_create"),
)


def _cut_cases() -> list[object]:
    # The last write is the second one to ``aux``: by then the file holds the
    # rows of the other role. These run by default, the full cross is slow.
    # The command line does not resume a run that writes a JSON array.
    return [
        pytest.param(
            fmt,
            mode,
            policy,
            order,
            seam,
            nth,
            id=f"{fmt}-{mode}-{policy or 'unset'}-{order[0]}_first-write_{nth}-{seam.value}",
            marks=() if (fmt, seam, nth) == ("csv", _COMMITTED, 3) else (pytest.mark.slow,),
        )
        for fmt in ("csv", "jsonl")
        for mode, policy in _MODES
        for order in (("aux", "out"), ("out", "aux"))
        for seam in (_PREPARED, _COMMITTED)
        for nth in (1, 2, 3)
    ]


@pytest.mark.parametrize(("fmt", "mode", "collision_policy", "order", "seam", "nth"), _cut_cases())
def test_a_shared_output_is_the_same_after_a_cut_in_any_of_its_writes(
    tmp_path: Path, fmt: str, mode: str, collision_policy: str | None, order: tuple[str, ...], seam: SinkEffectExecutionSeam, nth: int
) -> None:
    rows = _BEFORE_STOP + _AFTER_STOP
    uncut = tmp_path / "uncut"
    settings = _fallback_pipeline(uncut, rows, order=order, mode=mode, fmt=fmt, collision_policy=collision_policy)
    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])
    assert result.exit_code == 0, result.output

    root = tmp_path / "cut"
    settings = _fallback_pipeline(root, rows, order=order, mode=mode, fmt=fmt, collision_policy=collision_policy)
    run_id, _open_effect = _stop_and_die(root, settings, stop_after=0, seam=seam, nth=nth)
    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert _outputs(root) == _outputs(uncut)
    assert set(_outputs(root)) == {f"aux.{fmt}", "out.csv"}
    _assert_delivered(root, rows, fmt)


def test_a_cut_run_with_a_json_array_output_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    """The command line resumes JSON Lines, not a JSON array. The refusal names the way out and leaves all as it was."""
    root = tmp_path / "cut"
    settings = _fallback_pipeline(root, _BEFORE_STOP + _AFTER_STOP, order=("aux", "out"), mode="write", fmt="json")
    # Cut at the last write, so that both outputs hold rows already.
    run_id, _open_effect = _stop_and_die(root, settings, stop_after=0, seam=_PREPARED, nth=3)
    files, effects = _outputs(root), _effects(root, "aux", status="running")
    assert set(files) == {"aux.json", "out.csv"}

    refused = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert refused.exit_code == 1, refused.output
    assert "Cannot resume with sink 'aux'" in refused.output
    assert "Use a different sink type or start a new run" in refused.output
    assert _outputs(root) == files
    assert _effects(root, "aux", status="running") == effects
