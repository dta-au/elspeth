"""What can be done with a pipeline run that stopped because the removal of the bytes it stores had stopped."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from tests.unit.cli.test_reconcile_payloads_run import (
    REMOVAL_STOPPED,
    REMOVAL_UNRESOLVED,
    ROWS,
    SHORT_BUDGET,
    _cli,
    _deploy,
    _files,
    _output,
    _sql,
)

CASES = ("stopped at the first row", "stopped after rows were written", "command killed at the unlink")


def assert_stopped_run_can_go_on(tmp_path: Path, url: str, donor_url: str, case: str, snapshot: bool = False) -> None:
    same = "1,alice\n" * ROWS
    # Rows whose content the store already holds come first in the second case, so the stop comes after written rows.
    stored = "9,zed\n" * 3 if case == "stopped after rows were written" else ""
    donor_settings, donor_env = _deploy(tmp_path / "donor", donor_url)
    (tmp_path / "donor" / "data.csv").write_text("id,name\n" + same)
    run_args = ("--managed", "run", "--execute", "--settings")
    assert _cli(tmp_path / "donor", donor_env, "run", *run_args, str(donor_settings)).returncode == 0
    (key,) = {str(ref) for (ref,) in _sql(donor_url, "SELECT source_data_ref FROM rows")}
    donor = _files(tmp_path / "donor" / "payloads")

    base = tmp_path / "store"
    settings, env = _deploy(base, url)
    if snapshot:
        config = yaml.safe_load(settings.read_text())
        for source in config["sources"].values():
            source["options"]["snapshot_for_resume"] = True
        settings.write_text(yaml.safe_dump(config))
    (base / "data.csv").write_text("id,name\n9,zed\n")
    assert _cli(base, env, "first", *run_args, str(settings)).returncode == 0
    (base / "output.jsonl").unlink()
    root = base / "payloads"
    known = _files(root)
    for name, path in donor.items():
        if name not in known:
            (root / name[:2]).mkdir(mode=0o700, exist_ok=True)
            shutil.copyfile(path, root / name[:2] / name)
    (base / "data.csv").write_text("id,name\n" + stored + same)
    total = ROWS + stored.count("\n")
    expected = ['{"id": "9", "name": "zed"}'] * stored.count("\n") + ['{"id": "1", "name": "alice"}'] * ROWS
    clean = ("--managed", "reconcile-payloads", "--settings", str(settings), "--delete", "--yes")
    faults = {"RECONCILE_AGE_HOURS": "30", "RECONCILE_KEY": key, "RECONCILE_FLAG": str(base / "flag")}
    # Killed at the unlink, the request is recorded and its result is not. Killed before it, running the command again finishes the removal.
    killed = case == "command killed at the unlink"
    text = REMOVAL_UNRESOLVED if killed else REMOVAL_STOPPED
    cleanup = _cli(base, env, "cleanup", *clean, RECONCILE_MODE="kill" if killed else "kill before the request", **faults)
    assert cleanup.returncode == 137, _output(base, "cleanup")
    stopped = _cli(base, env, "run", *run_args, str(settings), **SHORT_BUDGET)
    assert stopped.returncode == 1 and text in _output(base, "run"), _output(base, "run")
    settled = _cli(base, env, "cleanup-again", *clean, RECONCILE_AGE_HOURS="30")
    assert settled.returncode == (1 if killed else 0), _output(base, "cleanup-again")
    run_id = str(_sql(url, "SELECT run_id FROM runs ORDER BY started_at")[-1][0])
    output = base / "output.jsonl"

    def state() -> tuple[object, ...]:
        rows = _sql(url, f"SELECT count(*), count(DISTINCT row_index) FROM rows WHERE run_id = '{run_id}'")[0]
        done = _sql(url, f"SELECT count(*) FROM token_outcomes WHERE run_id = '{run_id}' AND outcome = 'success'")[0][0]
        status = _sql(url, f"SELECT status FROM runs WHERE run_id = '{run_id}'")[0][0]
        return (*rows, done, status, output.read_text() if output.exists() else "")

    before = state()
    assert before[2:] == (0, "failed", ""), before
    resume = ("--managed", "resume", run_id, "--execute", "--settings", str(settings))
    result = _cli(base, env, "resume", *resume, **(SHORT_BUDGET if killed else {}))
    said = _output(base, "resume")
    if not snapshot:
        # A source that was still being read is not resumable, whatever stopped the run: the run is started again.
        assert result.returncode == 1 and "source lifecycle is incomplete" in said and "start a fresh run" in said, said
        assert state() == before
        again = _cli(base, env, "again", *run_args, str(settings), **(SHORT_BUDGET if killed else {}))
        if killed:
            assert again.returncode == 1 and text in _output(base, "again")
            assert not output.exists()
        else:
            assert again.returncode == 0, _output(base, "again")
            assert sorted(output.read_text().splitlines()) == sorted(expected)
        return
    if killed:
        # The removal is still open: resume stops for the same reason, as often as it is tried, and loses nothing.
        for name in ("resume", "resume-2"):
            if name != "resume":
                result = _cli(base, env, name, *resume, **SHORT_BUDGET)
            assert result.returncode == 1 and text in _output(base, name), _output(base, name)
            assert state() == before
        return
    assert result.returncode == 0, said
    assert state() == (total, total, total, "completed", output.read_text())
    assert output.read_text().splitlines() == expected
    assert [status for (status,) in _sql(url, f"SELECT state FROM payload_digests WHERE sha256 = '{key}'")] == ["ACTIVE"]
    late = _cli(base, env, "resume-late", *resume)
    assert late.returncode != 0 and state()[:4] == (total, total, total, "completed"), _output(base, "resume-late")


@pytest.mark.parametrize("snapshot", [False, True], ids=["source still being read", "source sealed before the rows"])
@pytest.mark.parametrize("case", CASES)
def test_stopped_run_sqlite(tmp_path: Path, case: str, snapshot: bool) -> None:
    assert_stopped_run_can_go_on(
        tmp_path, f"sqlite:///{tmp_path / 'store' / 'landscape.db'}", f"sqlite:///{tmp_path / 'donor' / 'landscape.db'}", case, snapshot
    )
