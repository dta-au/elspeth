"""`elspeth resume --execute` leaves the same output files as a run that was not cut.

A run is started through the real command line in a child process and dies
hard (``os._exit``: no cleanup, the leader seat stays held) at one sink-effect
seam. The seat is then lapsed in the Landscape database, the way the recovery
tests do it, so nothing waits out the 80 s liveness window. The run is resumed
through the real ``resume`` command and every output file is compared, byte for
byte, with the files a run that was never cut leaves from the same starting
directory.

The starting directory may hold a file an earlier run left at the output path.
A sink in the default ``write`` mode must not keep that file's rows, also when
the run was cut before its first write to the file.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

import elspeth
from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import runs_table, sink_effects_table
from elspeth.engine.executors.sink_effects import SinkEffectExecutionSeam
from tests.fixtures.landscape import expire_leader_seat, expire_sink_effect_lease

runner = CliRunner()

# The child patches only the test seam hook of the coordinator and then runs
# the unmodified command line. ``os._exit`` is a hard death: no ``finally``,
# no seat release, no sink cleanup.
_CUT_CHILD = """
import os
import sys

seam, nth, args = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
from elspeth.engine.executors import sink_effects

seen = 0


def _fault(self, reached):
    global seen
    if reached.value == seam:
        seen += 1
        if seen == nth:
            os._exit(137)


sink_effects.SinkEffectCoordinator._fault = _fault
from elspeth.cli import app

app(args)
"""


@dataclass(frozen=True)
class _Cut:
    """Where the run dies, and the sink-effect states that death must leave."""

    name: str
    seam: SinkEffectExecutionSeam
    nth: int
    states_at_death: tuple[str, ...]


# The pipeline sends two groups of rows to the one output (rows that pass the
# gate's default route, then rows the gate routes), so a run makes two effects.
_NOTHING_PUBLISHED = _Cut("nothing_published", SinkEffectExecutionSeam.BEFORE_RESERVATION, 1, ())
_PREPARED = _Cut("prepared_not_committed", SinkEffectExecutionSeam.AFTER_PLAN_CAS, 1, ("prepared",))
_COMMITTED = _Cut("committed_not_finalized", SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE, 1, ("in_flight",))
_ONE_FINALIZED = _Cut("one_finalized", SinkEffectExecutionSeam.BEFORE_RESERVATION, 2, ("finalized",))
_CUTS = (_NOTHING_PUBLISHED, _PREPARED, _COMMITTED, _ONE_FINALIZED)

_MODES: tuple[tuple[str, str | None], ...] = (
    ("write", None),
    ("write", "fail_if_exists"),
    ("write", "auto_increment"),
    ("append", "append_or_create"),
)

_SUFFIX = {"csv": "csv", "text": "txt", "jsonl": "jsonl"}
_EARLIER = {
    "csv": "id,name\n100,old0\n101,old1\n",
    "text": "old0\nold1\n",
    "jsonl": '{"id": 100, "name": "old0"}\n{"id": 101, "name": "old1"}\n',
}
_ROW_COUNT = 6


def _settings(
    root: Path,
    fmt: str,
    mode: str,
    collision_policy: str | None,
    *,
    sink_schema: str = "{mode: observed}",
    original_headers: bool = False,
) -> Path:
    options = [f"path: {root / ('out.' + _SUFFIX[fmt])}", f"mode: {mode}", f"schema: {sink_schema}"]
    if collision_policy is not None:
        options.append(f"collision_policy: {collision_policy}")
    if fmt == "text":
        options.append("field: name")
    if fmt == "jsonl":
        options.append("format: jsonl")
    if original_headers:
        options.append("headers: original")
    plugin = "json" if fmt == "jsonl" else fmt
    # Original headers differ from the field names, so a file that lost them shows it.
    (root / "in.csv").write_text(
        ("ID,Name\n" if original_headers else "id,name\n") + "".join(f"{index},new{index}\n" for index in range(_ROW_COUNT))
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
      schema: {{mode: fixed, fields: ["id: int", "name: str"]}}
      on_validation_failure: discard
      snapshot_for_resume: true
gates:
  - name: split
    input: gate_in
    condition: "row['id'] % 2 == 1"
    on_error: discard
    routes:
      'true': out
      'false': step
transforms:
  - name: pass
    plugin: passthrough
    input: step
    on_success: out
    on_error: discard
    options: {{schema: {{mode: observed}}}}
sinks:
  out:
    plugin: {plugin}
    on_write_failure: discard
    options:
"""
        + "".join(f"      {option}\n" for option in options)
        + f"""landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
"""
    )
    return settings


def _start_directory(
    root: Path,
    fmt: str,
    mode: str,
    collision_policy: str | None,
    earlier: str | None,
    *,
    sink_schema: str = "{mode: observed}",
    original_headers: bool = False,
) -> Path:
    root.mkdir()
    if earlier is not None:
        (root / ("out." + _SUFFIX[fmt])).write_text(earlier)
    return _settings(root, fmt, mode, collision_policy, sink_schema=sink_schema, original_headers=original_headers)


def _outputs(root: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(root.glob("out*"))}


def _cut_run(root: Path, settings: Path, cut: _Cut) -> str:
    """Run the pipeline in a child that dies at ``cut``; return the run id with its seat lapsed."""
    child = root / "cut_child.py"
    child.write_text(_CUT_CHILD)
    source_root = str(Path(elspeth.__file__).resolve().parents[1])
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([source_root, *filter(None, [env.get("PYTHONPATH")])])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    died = subprocess.run(
        [sys.executable, str(child), cut.seam.value, str(cut.nth), "run", "--settings", str(settings), "--execute"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert died.returncode == 137, f"the child did not reach {cut.seam.value} #{cut.nth}:\n{died.stdout}\n{died.stderr}"

    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            run_ids = list(conn.execute(select(runs_table.c.run_id).where(runs_table.c.status == "running")).scalars())
            assert len(run_ids) == 1, run_ids
            states = tuple(
                conn.execute(
                    select(sink_effects_table.c.state)
                    .where(sink_effects_table.c.run_id == run_ids[0])
                    .order_by(sink_effects_table.c.stream_sequence)
                ).scalars()
            )
            leased = list(
                conn.execute(
                    select(sink_effects_table.c.effect_id)
                    .where(sink_effects_table.c.run_id == run_ids[0])
                    .where(sink_effects_table.c.lease_expires_at.is_not(None))
                ).scalars()
            )
        # The cut must be the one the case names, or the case proves nothing.
        assert states == cut.states_at_death, states
        expire_leader_seat(db, run_ids[0])
        # The dead worker's claim on an open effect lasts five minutes; the
        # resume would wait it out. Lapse it in the database instead.
        for effect_id in leased:
            expire_sink_effect_lease(db.engine, effect_id)
    finally:
        db.close()
    return run_ids[0]


def _uncut_run(root: Path, settings: Path) -> tuple[int, dict[str, bytes]]:
    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])
    return result.exit_code, _outputs(root)


def _case_id(fmt: str, mode: str, collision_policy: str | None, cut: _Cut, earlier: bool) -> str:
    return f"{fmt}-{mode}-{collision_policy or 'unset'}-{cut.name}-{'earlier_file' if earlier else 'no_file'}"


# The cases the default selection runs: each costs three command-line runs,
# so the full cross of formats, modes, cuts and starting directories carries
# the ``slow`` marker except for these. Every mode and policy is cut before
# its first write with and without an earlier file; every cut is run in the
# default mode over an earlier file; and each policy is cut once after its own
# first write, where the file at the path is this run's and must not be
# treated as an earlier run's. Each format has its own sink, so each is also
# cut after its first write to a path of its own choice, which the resumed run
# must continue.
_CORE_CASES = frozenset(
    {
        *(("csv", mode, policy, _NOTHING_PUBLISHED.name, earlier) for mode, policy in _MODES for earlier in (True, False)),
        *(("csv", "write", None, cut.name, True) for cut in _CUTS),
        ("csv", "write", "fail_if_exists", _COMMITTED.name, False),
        ("csv", "write", "fail_if_exists", _ONE_FINALIZED.name, False),
        ("csv", "write", "auto_increment", _PREPARED.name, True),
        ("csv", "write", "auto_increment", _ONE_FINALIZED.name, True),
        ("csv", "append", "append_or_create", _PREPARED.name, True),
        ("csv", "append", "append_or_create", _ONE_FINALIZED.name, True),
        ("text", "write", None, _NOTHING_PUBLISHED.name, True),
        ("jsonl", "write", None, _NOTHING_PUBLISHED.name, True),
        ("text", "write", "auto_increment", _ONE_FINALIZED.name, True),
        ("jsonl", "write", "auto_increment", _ONE_FINALIZED.name, True),
    }
)


def _cases() -> list[object]:
    cases: list[object] = []
    core_seen = 0
    for fmt in ("csv", "text", "jsonl"):
        for mode, collision_policy in _MODES:
            for cut in _CUTS:
                for earlier in (True, False):
                    if collision_policy == "fail_if_exists" and earlier and cut is not _NOTHING_PUBLISHED:
                        # The run refuses at its first write, so it cannot die any later.
                        continue
                    core = (fmt, mode, collision_policy, cut.name, earlier) in _CORE_CASES
                    core_seen += core
                    cases.append(
                        pytest.param(
                            fmt,
                            mode,
                            collision_policy,
                            cut,
                            earlier,
                            id=_case_id(fmt, mode, collision_policy, cut, earlier),
                            marks=() if core else (pytest.mark.slow,),
                        )
                    )
    # A core case that names no generated case would silently run nothing.
    assert core_seen == len(_CORE_CASES)
    return cases


@pytest.mark.parametrize(("fmt", "mode", "collision_policy", "cut", "earlier"), _cases())
def test_resumed_run_leaves_the_files_of_a_run_that_was_not_cut(
    tmp_path: Path, fmt: str, mode: str, collision_policy: str | None, cut: _Cut, earlier: bool
) -> None:
    earlier_bytes = _EARLIER[fmt] if earlier else None
    name = "out." + _SUFFIX[fmt]

    control_exit, control = _uncut_run(
        tmp_path / "control", _start_directory(tmp_path / "control", fmt, mode, collision_policy, earlier_bytes)
    )

    root = tmp_path / "cut"
    settings = _start_directory(root, fmt, mode, collision_policy, earlier_bytes)
    run_id = _cut_run(root, settings, cut)
    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert _outputs(root) == control, resumed.output
    assert (resumed.exit_code == 0) == (control_exit == 0), resumed.output

    # The oracle above is a comparison with another run of the same code, so
    # state the content outright as well.
    new_rows = [f"new{index}" for index in range(_ROW_COUNT)]
    if collision_policy == "fail_if_exists" and earlier:
        # Refused, as an uncut run is: the earlier file is untouched.
        assert control_exit != 0
        assert control == {name: _EARLIER[fmt].encode()}
        return
    assert control_exit == 0
    written_name = "out-1." + _SUFFIX[fmt] if collision_policy == "auto_increment" and earlier else name
    written = control[written_name].decode()
    for row in new_rows:
        assert written.count(row) == 1, (row, written)
    if mode == "append" and earlier:
        # A sink the user set to append keeps the earlier content, once, in front.
        assert written.startswith(_EARLIER[fmt])
        assert written.count("old0") == 1
    else:
        assert "old" not in written
    if collision_policy == "auto_increment" and earlier:
        assert control[name] == _EARLIER[fmt].encode()
    assert set(control) == {name, written_name}


_FIXED = '{mode: fixed, fields: ["id: int", "name: str"]}'
_OTHER_COLUMNS = {"csv": "sku,price\nA1,3\n", "jsonl": '{"sku": "A1", "price": 3}\n'}


@pytest.mark.parametrize(
    ("fmt", "collision_policy", "original_headers", "cut"),
    [
        pytest.param("csv", None, False, _NOTHING_PUBLISHED, id="csv-replace"),
        pytest.param("csv", None, True, _NOTHING_PUBLISHED, id="csv-replace-original_headers"),
        pytest.param("csv", "auto_increment", True, _NOTHING_PUBLISHED, id="csv-auto_increment-original_headers"),
        pytest.param("jsonl", None, True, _NOTHING_PUBLISHED, id="jsonl-replace-original_headers"),
        pytest.param("csv", None, True, _ONE_FINALIZED, id="csv-replace-original_headers-one_finalized"),
    ],
)
def test_resume_does_not_check_a_file_that_a_write_mode_sink_replaces(
    tmp_path: Path, fmt: str, collision_policy: str | None, original_headers: bool, cut: _Cut
) -> None:
    """An earlier file with other columns is replaced or left alone, as in an uncut run; it is no reason to refuse."""
    other = _OTHER_COLUMNS[fmt]
    control_exit, control = _uncut_run(
        tmp_path / "control",
        _start_directory(
            tmp_path / "control", fmt, "write", collision_policy, other, sink_schema=_FIXED, original_headers=original_headers
        ),
    )
    root = tmp_path / "cut"
    settings = _start_directory(root, fmt, "write", collision_policy, other, sink_schema=_FIXED, original_headers=original_headers)
    run_id = _cut_run(root, settings, cut)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert control_exit == 0
    assert _outputs(root) == control
    name = "out." + _SUFFIX[fmt]
    written_name = "out-1." + _SUFFIX[fmt] if collision_policy == "auto_increment" else name
    assert set(control) == {name, written_name}
    if written_name != name:
        assert control[name] == other.encode()
    written = control[written_name].decode()
    assert "sku" not in written
    assert [written.count(f"new{index}") for index in range(_ROW_COUNT)] == [1] * _ROW_COUNT
    first_line = written.splitlines()[0]
    assert ("ID" in first_line and "Name" in first_line) is original_headers


@pytest.mark.parametrize("original_headers", [False, True], ids=["field_names", "original_headers"])
def test_resume_still_refuses_an_append_target_with_other_columns(tmp_path: Path, original_headers: bool) -> None:
    """A sink set to append keeps the file, so a file it cannot extend is refused before any write."""
    other = _OTHER_COLUMNS["csv"]
    root = tmp_path / "cut"
    header = "ID,Name\n" if original_headers else "id,name\n"
    settings = _start_directory(root, "csv", "append", "append_or_create", header, sink_schema=_FIXED, original_headers=original_headers)
    run_id = _cut_run(root, settings, _NOTHING_PUBLISHED)
    (root / "out.csv").write_text(other)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 1, resumed.output
    assert "Output target schema mismatch" in resumed.output
    assert _outputs(root) == {"out.csv": other.encode()}


@pytest.mark.parametrize("original_headers", [False, True], ids=["field_names", "original_headers"])
@pytest.mark.parametrize(
    ("left", "told"),
    [
        pytest.param(b"id,n\xe9\n1,a\n", "Existing CSV file is not valid utf-8", id="other_encoding"),
        pytest.param(b"id," + b"n" * 200_000 + b"\n", "Existing CSV header cannot be read", id="no_csv_header"),
        pytest.param(None, "cannot be read (IsADirectoryError)", id="not_a_file"),
    ],
)
def test_resume_says_that_an_append_target_cannot_be_read(tmp_path: Path, left: bytes | None, told: str, original_headers: bool) -> None:
    root = tmp_path / "cut"
    settings = _start_directory(root, "csv", "append", "append_or_create", None, sink_schema=_FIXED, original_headers=original_headers)
    run_id = _cut_run(root, settings, _NOTHING_PUBLISHED)
    target = root / "out.csv"
    if left is None:
        target.mkdir()
    else:
        target.write_bytes(left)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 1, resumed.output
    assert isinstance(resumed.exception, SystemExit)
    assert "Cannot resume with sink 'out'" in resumed.stderr
    assert told in resumed.stderr
