"""Purge refusal before and during a second run that stores the same content."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text

from tests.unit.cli.test_reconcile_payloads_run import (
    REFUSAL,
    ROWS,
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
    assert purge.returncode == 2 and _output(base, "purge") == REFUSAL
    assert live.returncode == 0, _output(base, "live")
    # Neither the current row nor the next one needs a new incarnation.
    kept = {str(digest): incarnation for digest, incarnation in _sql(url, "SELECT sha256, incarnation FROM payload_digests")}
    assert (kept[refs[3]], kept[refs[5]]) == (1, 1)
    assert len((base / "output.jsonl").read_text().splitlines()) == ROWS
    assert [status for (status,) in _sql(url, "SELECT status FROM runs ORDER BY started_at")] == ["completed", "completed"]
    files = _files(base / "payloads")
    active = {str(digest) for (digest,) in _sql(url, "SELECT sha256 FROM payload_digests WHERE state = 'ACTIVE'")}
    assert active <= set(files) and set(refs) <= active


PURGE_CASES = ("--dry-run", "--yes")


def assert_run_after_refused_purge(tmp_path: Path, url: str, case: str) -> None:
    """Both runs share all their content, including the source input."""
    base = tmp_path / "store"
    settings, env = _deploy(base, url)
    (base / "data.csv").write_text("id,name\n" + "".join(f"{index},name {index}\n" for index in range(ROWS)))
    run = ("--managed", "run", "--execute", "--settings", str(settings))
    assert _cli(base, env, "expired", *run).returncode == 0, _output(base, "expired")
    output = base / "output.jsonl"
    output.unlink()
    _expire_all_runs(url)
    before = _files(base / "payloads")
    purge = ("--managed", "purge", "--settings", str(settings), "--retention-days", "30", case)
    for name in ("purge", "purge-again"):
        first = _cli(base, env, name, *purge)
        assert first.returncode == 2 and _output(base, name) == REFUSAL
        assert _files(base / "payloads") == before
    assert _sql(url, "SELECT count(*) FROM payload_reservations") == [(0,)]
    assert _cli(base, env, "live", *run).returncode == 0, _output(base, "live")
    assert len(output.read_text().splitlines()) == ROWS
    files = _files(base / "payloads")
    active = {str(digest) for (digest,) in _sql(url, "SELECT sha256 FROM payload_digests WHERE state = 'ACTIVE'")}
    assert active <= set(files)


@pytest.mark.parametrize("case", PURGE_CASES)
def test_run_after_refused_purge_sqlite(tmp_path: Path, case: str) -> None:
    assert_run_after_refused_purge(tmp_path, f"sqlite:///{tmp_path / 'store' / 'landscape.db'}", case)
