"""A confirmed purge of an expired run while a live run stores the same content."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text

from tests.unit.cli.test_reconcile_payloads_run import ROWS, _cli, _deploy, _files, _output, _sql


@pytest.mark.parametrize("snapshot", [False, True], ids=["plain source", "source with a snapshot for resume"])
def test_a_purge_between_two_steps_of_a_row_does_not_end_the_run(tmp_path: Path, snapshot: bool) -> None:
    base = tmp_path / "store"
    url = f"sqlite:///{base / 'landscape.db'}"
    settings, env = _deploy(base, url)
    if snapshot:
        config = yaml.safe_load(settings.read_text())
        for source in config["sources"].values():
            source["options"]["snapshot_for_resume"] = True
        settings.write_text(yaml.safe_dump(config))
    (base / "data.csv").write_text("id,name\n" + "".join(f"{index},name {index}\n" for index in range(ROWS)))
    run = ("--managed", "run", "--execute", "--settings", str(settings))
    assert _cli(base, env, "expired", *run).returncode == 0, _output(base, "expired")
    (base / "output.jsonl").unlink()
    refs = [str(ref) for (ref,) in _sql(url, "SELECT source_data_ref FROM rows ORDER BY row_index")]
    assert len(set(refs)) == ROWS
    engine = create_engine(url)
    with engine.begin() as conn:
        for column, days in (("started_at", 100), ("completed_at", 99)):
            conn.execute(text(f"UPDATE runs SET {column} = strftime('%Y-%m-%d %H:%M:%f', 'now', '-{days} days') || '000'"))
    engine.dispose()

    flag, release = base / "flag", base / "release"
    live = _cli(base, env, "live", *run, wait=False, RECONCILE_STAGED=refs[3], RECONCILE_FLAG=str(flag), RECONCILE_RELEASE=str(release))
    try:
        limit = time.monotonic() + 120
        while not flag.exists() and live.poll() is None and time.monotonic() < limit:
            time.sleep(0.05)
        assert flag.exists(), _output(base, "live")
        purge = _cli(base, env, "purge", "--managed", "purge", "--settings", str(settings), "--retention-days", "30", "--yes")
    finally:
        release.write_text("go")
        live.wait()
    assert purge.returncode == 0, _output(base, "purge")
    assert live.returncode == 0, _output(base, "live")
    # The purge left the content that the live run was about to record. It did remove the next row's, which the run then stored again.
    kept = {str(digest): incarnation for digest, incarnation in _sql(url, "SELECT sha256, incarnation FROM payload_digests")}
    assert (kept[refs[3]], kept[refs[5]]) == (1, 2)
    assert len((base / "output.jsonl").read_text().splitlines()) == ROWS
    assert [status for (status,) in _sql(url, "SELECT status FROM runs ORDER BY started_at")] == ["completed", "completed"]
    files = _files(base / "payloads")
    active = {str(digest) for (digest,) in _sql(url, "SELECT sha256 FROM payload_digests WHERE state = 'ACTIVE'")}
    assert active <= set(files) and set(refs) <= active
