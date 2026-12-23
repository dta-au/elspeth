"""A confirmed purge of an expired run while a live run stores the same content."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text

from elspeth.contracts.payload_identity import PAYLOAD_REMOVAL_STOPPED
from tests.unit.cli.test_reconcile_payloads_run import (
    LONG_REMOVAL_SECONDS,
    ROWS,
    SHORT_BUDGET,
    WAITING,
    _cli,
    _deploy,
    _files,
    _output,
    _sql,
)


def _expire_all_runs(url: str) -> None:
    engine = create_engine(url)
    with engine.begin() as conn:
        for column, days in (("started_at", 100), ("completed_at", 99)):
            moment = (
                f"strftime('%Y-%m-%d %H:%M:%f', 'now', '-{days} days') || '000'"
                if engine.dialect.name == "sqlite"
                else f"now() - interval '{days} days'"
            )
            conn.execute(text(f"UPDATE runs SET {column} = {moment}"))
    engine.dispose()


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
    _expire_all_runs(url)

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


FROZEN_CASES = ("purge works for longer than an operation's budget", "purge killed")


def assert_run_meets_frozen_content(tmp_path: Path, url: str, case: str) -> None:
    """Two runs of one pipeline share all their content, the source's own input included. A purge has frozen part of it."""
    base = tmp_path / "store"
    settings, env = _deploy(base, url)
    (base / "data.csv").write_text("id,name\n" + "".join(f"{index},name {index}\n" for index in range(ROWS)))
    run = ("--managed", "run", "--execute", "--settings", str(settings))
    assert _cli(base, env, "expired", *run).returncode == 0, _output(base, "expired")
    output = base / "output.jsonl"
    output.unlink()
    _expire_all_runs(url)
    purge = ("--managed", "purge", "--settings", str(settings), "--retention-days", "30", "--yes")
    flag, release = base / "flag", base / "release"
    killed = case == "purge killed"
    mode = "kill frozen" if killed else "hold frozen"
    first = _cli(base, env, "purge", *purge, wait=killed, RECONCILE_MODE=mode, RECONCILE_FLAG=str(flag), RECONCILE_RELEASE=str(release))
    limit = time.monotonic() + 120
    while not flag.exists() and first.poll() is None and time.monotonic() < limit:
        time.sleep(0.05)
    assert flag.exists(), _output(base, "purge")
    # One payload is frozen, checked and approved, and nothing has been reserved.
    assert _sql(url, "SELECT state FROM payload_members") == [("VERIFIED",)]
    assert _sql(url, "SELECT count(*) FROM payload_reservations") == [(0,)]
    if killed:
        assert first.returncode == 137
        stopped = _cli(base, env, "live", *run, **SHORT_BUDGET)
        assert stopped.returncode == 1 and not output.exists()
        assert PAYLOAD_REMOVAL_STOPPED.format(command="`elspeth --managed purge`") in _output(base, "live"), _output(base, "live")
        # The command that the message names settles it, and the run is started again.
        again = _cli(base, env, "purge-again", *purge)
        assert again.returncode == 0, _output(base, "purge-again")
        assert _cli(base, env, "live-again", *run).returncode == 0, _output(base, "live-again")
    else:
        live = _cli(base, env, "live", *run, wait=False)
        while WAITING not in _output(base, "live") and live.poll() is None and time.monotonic() < limit:
            time.sleep(0.05)
        time.sleep(LONG_REMOVAL_SECONDS)
        assert live.poll() is None, _output(base, "live")
        release.write_text("go")
        first.wait()
        # The hold outlasted the purge's own window, so that it exits with partial progress and is repeated.
        assert first.returncode in (0, 1), _output(base, "purge")
        again = _cli(base, env, "purge-again", *purge)
        assert again.returncode == 0, _output(base, "purge-again")
        live.wait()
        assert live.returncode == 0, _output(base, "live")
    assert len(output.read_text().splitlines()) == ROWS
    files = _files(base / "payloads")
    active = {str(digest) for (digest,) in _sql(url, "SELECT sha256 FROM payload_digests WHERE state = 'ACTIVE'")}
    assert active <= set(files)


@pytest.mark.parametrize("case", FROZEN_CASES)
def test_run_meets_frozen_content_sqlite(tmp_path: Path, case: str) -> None:
    assert_run_meets_frozen_content(tmp_path, f"sqlite:///{tmp_path / 'store' / 'landscape.db'}", case)
