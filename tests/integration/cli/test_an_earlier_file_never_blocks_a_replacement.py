"""In write mode a resumed run replaces the earlier file, whatever happened to it since the cut.

A write looks at its target, stages the new file and then swaps it in. When the
run dies in between, the earlier file can be removed, rewritten or copied back
before the resume. It is going to be replaced, so none of that is a reason to
refuse. A file that the run itself already swapped in is never written twice,
and an output that builds on what it finds (``append``) or that must not find
anything (``fail_if_exists``) still refuses a changed target.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

import elspeth
from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import (
    run_coordination_table,
    run_workers_table,
    runs_table,
    sink_effect_attempts_table,
    sink_effects_table,
    token_work_items_table,
)
from elspeth.engine.executors.sink_effects import SinkEffectExecutionSeam
from tests.fixtures.delivered_rows import assert_delivered_rows_are_in_the_files_once
from tests.fixtures.landscape import expire_leader_seat, expire_lease, expire_sink_effect_lease, expire_worker

runner = CliRunner()

_CHILD = """
import os
import sys

seam, args = sys.argv[1], sys.argv[2:]
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator


def _fault(self, reached):
    if reached.value == seam:
        os._exit(137)


SinkEffectCoordinator._fault = _fault
from elspeth.cli import app

app(args)
"""

_NAMES = ("new0", "new1")
_EARLIER = {"csv": "name\nold\n", "jsonl": '{"name": "old"}\n', "text": "old\n"}
_FILE = {"csv": "out.csv", "jsonl": "out.jsonl", "text": "out.txt"}


def _settings(
    root: Path,
    fmt: str,
    *,
    mode: str = "write",
    collision_policy: str | None = None,
    names: tuple[str, ...] = _NAMES,
    encoding: str = "utf-8",
) -> Path:
    root.mkdir()
    (root / "in.csv").write_text("name\n" + "".join(f"{name}\n" for name in names), encoding="utf-8")
    options = f"path: {root / _FILE[fmt]}, mode: {mode}, encoding: {encoding}, schema: {{mode: observed}}"
    options += {"csv": "", "jsonl": ", format: jsonl", "text": ", field: name"}[fmt]
    if collision_policy is not None:
        options += f", collision_policy: {collision_policy}"
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: out
    options:
      path: {root / "in.csv"}
      schema: {{mode: fixed, fields: ["name: str"]}}
      on_validation_failure: discard
      snapshot_for_resume: true
sinks:
  out:
    plugin: {"json" if fmt == "jsonl" else fmt}
    on_write_failure: discard
    options: {{{options}}}
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
"""
    )
    return settings


def _names(path: Path, fmt: str) -> list[str]:
    text = path.read_text(encoding="utf-8")
    if fmt == "csv":
        return [row["name"] for row in csv.DictReader(text.splitlines())]
    return [json.loads(line)["name"] for line in text.splitlines()] if fmt == "jsonl" else text.splitlines()


def _release_leases(root: Path) -> str:
    """Let all that the last worker of the run held run out, as time does."""
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            leased = (
                conn.execute(select(sink_effects_table.c.effect_id).where(sink_effects_table.c.lease_owner.is_not(None))).scalars().all()
            )
            seated = conn.execute(
                select(run_coordination_table.c.leader_heartbeat_expires_at).where(run_coordination_table.c.run_id == run_id)
            ).scalar_one()
            workers = conn.execute(select(run_workers_table.c.worker_id).where(run_workers_table.c.status == "active")).scalars().all()
            rows = (
                conn.execute(select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.status == "leased"))
                .scalars()
                .all()
            )
        # A resume that ended with an error gave its seat back, a worker that died did not.
        if seated is not None:
            expire_leader_seat(db, run_id)
        for worker_id in workers:
            expire_worker(db.engine, worker_id)
        for work_item_id in rows:
            expire_lease(db.engine, work_item_id)
        for effect_id in leased:
            expire_sink_effect_lease(db.engine, effect_id, seconds_ago=1.0)
    finally:
        db.close()
    return run_id


def _die(root: Path, settings: Path, seam: SinkEffectExecutionSeam) -> str:
    child = root / "child.py"
    child.write_text(_CHILD)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(Path(elspeth.__file__).resolve().parents[1]), *filter(None, [env.get("PYTHONPATH")])])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    died = subprocess.run(
        [sys.executable, str(child), seam.value, "run", "--settings", str(settings), "--execute"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert died.returncode == 137, f"the child did not reach {seam.value}:\n{died.stdout}\n{died.stderr}"
    return _release_leases(root)


def _attempts(root: Path) -> list[tuple[str, str]]:
    """What the audit records about the one write, in order."""
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            return [
                (row.action, row.state)
                for row in conn.execute(
                    select(sink_effect_attempts_table.c.action, sink_effect_attempts_table.c.state).order_by(
                        sink_effect_attempts_table.c.started_at
                    )
                )
            ]
    finally:
        db.close()


def _remove(path: Path) -> None:
    path.unlink()


def _rewrite(path: Path) -> None:
    path.write_text("name\nother\n", encoding="utf-8")


def _copy_back(path: Path) -> None:
    """The same bytes in another file, as a backup tool leaves them."""
    copy = path.with_name("copy")
    copy.write_bytes(path.read_bytes())
    copy.replace(path)


_BEFORE_THE_SWAP = (
    SinkEffectExecutionSeam.AFTER_INSPECTION,
    SinkEffectExecutionSeam.AFTER_PLAN_CAS,
    SinkEffectExecutionSeam.BEFORE_EFFECT,
)


@pytest.mark.parametrize("change", [_remove, _rewrite, _copy_back], ids=["removed", "rewritten", "copied_back"])
@pytest.mark.parametrize("seam", _BEFORE_THE_SWAP, ids=lambda seam: seam.value)
@pytest.mark.parametrize("fmt", ["csv", "jsonl", "text"])
def test_a_changed_earlier_file_is_replaced(
    tmp_path: Path, fmt: str, seam: SinkEffectExecutionSeam, change: Callable[[Path], None]
) -> None:
    root = tmp_path / "run"
    settings = _settings(root, fmt)
    target = root / _FILE[fmt]
    target.write_text(_EARLIER[fmt], encoding="utf-8")
    run_id = _die(root, settings, seam)
    change(target)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    held = _names(target, fmt)
    assert held == list(_NAMES)
    assert_delivered_rows_are_in_the_files_once(root / "audit.db", row_names=_NAMES, held={"out": held})
    assert sorted(path.name for path in root.glob(".out*")) == [f".{target.name}.elspeth.lock"]
    attempts = _attempts(root)
    # The first look at the file, what the resumed run found, and the second look all stay on record.
    assert attempts.count(("inspect", "returned")) == 2
    # A run that died with the commit begun had looked once more before it.
    assert attempts.count(("reconcile", "returned")) == 2 + (seam is SinkEffectExecutionSeam.BEFORE_EFFECT)
    assert attempts[-1] == ("commit", "returned")


@pytest.mark.parametrize("seam", _BEFORE_THE_SWAP, ids=lambda seam: seam.value)
def test_a_file_that_appeared_after_the_cut_is_replaced(tmp_path: Path, seam: SinkEffectExecutionSeam) -> None:
    root = tmp_path / "run"
    settings = _settings(root, "csv")
    run_id = _die(root, settings, seam)
    _rewrite(root / "out.csv")

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert _names(root / "out.csv", "csv") == list(_NAMES)


@pytest.mark.parametrize("change", [_remove, _rewrite], ids=["removed", "rewritten"])
def test_an_earlier_file_that_was_equal_to_the_new_one_is_looked_at_again(tmp_path: Path, change: Callable[[Path], None]) -> None:
    """The first look found the very bytes to be written, so nothing was staged; that no longer holds."""
    root = tmp_path / "run"
    settings = _settings(root, "csv")
    target = root / "out.csv"
    uncut = runner.invoke(app, ["run", "--settings", str(_settings(tmp_path / "uncut", "csv")), "--execute"])
    assert uncut.exit_code == 0, uncut.output
    target.write_bytes((tmp_path / "uncut" / "out.csv").read_bytes())
    run_id = _die(root, settings, SinkEffectExecutionSeam.AFTER_PLAN_CAS)
    change(target)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert _names(target, "csv") == list(_NAMES)


@pytest.mark.parametrize("change", [None, _copy_back], ids=["untouched", "copied_back"])
def test_a_file_the_run_already_swapped_in_is_not_written_again(tmp_path: Path, change: Callable[[Path], None] | None) -> None:
    root = tmp_path / "run"
    settings = _settings(root, "csv")
    target = root / "out.csv"
    target.write_text(_EARLIER["csv"], encoding="utf-8")
    run_id = _die(root, settings, SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN)
    if change is not None:
        change(target)
    before = target.stat()

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert (target.stat().st_ino, target.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert _names(target, "csv") == list(_NAMES)
    assert [action for action, _state in _attempts(root)].count("commit") == 1


@pytest.mark.parametrize("change", [_remove, _rewrite], ids=["removed", "rewritten"])
def test_a_file_changed_after_the_run_swapped_it_in_is_refused(tmp_path: Path, change: Callable[[Path], None]) -> None:
    root = tmp_path / "run"
    settings = _settings(root, "csv")
    target = root / "out.csv"
    run_id = _die(root, settings, SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN)
    change(target)
    found = target.read_bytes() if target.exists() else None

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code != 0
    assert (target.read_bytes() if target.exists() else None) == found


@pytest.mark.parametrize(("mode", "collision_policy"), [("append", "append_or_create"), ("write", "fail_if_exists")])
def test_an_output_that_depends_on_what_it_found_still_refuses_a_changed_target(tmp_path: Path, mode: str, collision_policy: str) -> None:
    root = tmp_path / "run"
    settings = _settings(root, "csv", mode=mode, collision_policy=collision_policy)
    target = root / "out.csv"
    if mode == "append":
        target.write_text(_EARLIER["csv"], encoding="utf-8")
    run_id = _die(root, settings, SinkEffectExecutionSeam.AFTER_PLAN_CAS)
    _rewrite(target)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code != 0
    assert target.read_text(encoding="utf-8") == "name\nother\n"


@pytest.mark.parametrize("seam", _BEFORE_THE_SWAP, ids=lambda seam: seam.value)
def test_a_row_the_output_refuses_is_refused_once_when_the_write_is_planned_again(tmp_path: Path, seam: SinkEffectExecutionSeam) -> None:
    root = tmp_path / "run"
    names = ("new0", "caf\u00e9", "new1")
    settings = _settings(root, "csv", names=names, encoding="ascii")
    target = root / "out.csv"
    target.write_text(_EARLIER["csv"], encoding="utf-8")
    run_id = _die(root, settings, seam)
    _rewrite(target)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert "\u27171 failed" in resumed.output
    held = _names(target, "csv")
    assert held == ["new0", "new1"]
    assert_delivered_rows_are_in_the_files_once(root / "audit.db", row_names=names, held={"out": held}, undelivered=1)


def test_an_auto_increment_output_takes_the_next_free_name(tmp_path: Path) -> None:
    root = tmp_path / "run"
    settings = _settings(root, "csv", collision_policy="auto_increment")
    run_id = _die(root, settings, SinkEffectExecutionSeam.AFTER_PLAN_CAS)
    _rewrite(root / "out.csv")

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert (root / "out.csv").read_text(encoding="utf-8") == "name\nother\n"
    [written] = [path for path in root.glob("out*") if path.name != "out.csv"]
    assert _names(written, "csv") == list(_NAMES)
    assert not list(root.glob(".*.stage"))


@pytest.mark.parametrize("mode", ["write", "append"])
def test_a_file_that_could_not_be_read_once_is_looked_at_again(tmp_path: Path, mode: str) -> None:
    """The first resume may not read the staged file and refuses; the file is right, so the next one goes on."""
    root = tmp_path / "run"
    settings = _settings(root, "csv", mode=mode)
    target = root / "out.csv"
    target.write_text(_EARLIER["csv"], encoding="utf-8")
    run_id = _die(root, settings, SinkEffectExecutionSeam.AFTER_PLAN_CAS)
    [staged] = root.glob(".out.csv.elspeth-*.stage")
    staged.chmod(0)
    if os.access(staged, os.R_OK):
        pytest.skip("this user reads files without permission")
    refused = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])
    assert refused.exit_code != 0
    assert target.read_text(encoding="utf-8") == _EARLIER["csv"]
    assert _attempts(root)[-1] == ("reconcile", "returned")
    staged.chmod(0o600)
    _release_leases(root)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 0, resumed.output
    assert _names(target, "csv") == [*(["old"] if mode == "append" else []), *_NAMES]
