"""Purge refusal before and during a second run that stores the same content."""

from __future__ import annotations

import time
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text

from tests.fixtures.public_purge import tree_listing
from tests.unit.cli.test_reconcile_payloads_run import (
    REFUSAL,
    ROWS,
    _assert_registered,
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
    live = _cli(
        base, env, "live", *run, wait=False, RECONCILE_BEFORE_VERIFY=refs[3], RECONCILE_FLAG=str(flag), RECONCILE_RELEASE=str(release)
    )
    try:
        limit = time.monotonic() + 120
        while not flag.exists() and live.poll() is None and time.monotonic() < limit:
            time.sleep(0.05)
        assert flag.exists(), _output(base, "live")
        files = tree_listing(base / "payloads")
        evidence = _sql(url, "SELECT * FROM payload_uses ORDER BY owner_id, site, digest")
        purge = _cli(base, env, "purge", "--managed", "purge", "--settings", str(settings), "--retention-days", "30", "--yes")
        assert tree_listing(base / "payloads") == files
        assert _sql(url, "SELECT * FROM payload_uses ORDER BY owner_id, site, digest") == evidence
    finally:
        release.write_text("go")
        live.wait()
    assert purge.returncode == 2 and _output(base, "purge") == REFUSAL
    assert live.returncode == 0, _output(base, "live")
    _check_both_runs(url, base, refs)


def _check_both_runs(url: str, base: Path, refs: list[str]) -> None:
    runs = _sql(url, "SELECT run_id, status FROM runs ORDER BY started_at")
    assert [status for _, status in runs] == ["completed", "completed"]
    assert (base / "output.jsonl").read_text().splitlines() == [f'{{"id": "{i}", "name": "name {i}"}}' for i in range(ROWS)]
    files = _files(base / "payloads")
    for run_id, _ in runs:
        for ref in refs:
            _assert_registered(url, str(run_id), ref, 1)
    for (key,) in _sql(url, "SELECT DISTINCT digest FROM payload_uses WHERE purpose = 'CONTENT'"):
        assert sha256(files[str(key)].read_bytes()).hexdigest() == key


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
    refs = [str(ref) for (ref,) in _sql(url, "SELECT source_data_ref FROM rows ORDER BY row_index")]
    assert len(set(refs)) == ROWS
    before = tree_listing(base / "payloads")
    evidence = _sql(url, "SELECT * FROM payload_uses ORDER BY owner_id, site, digest")
    purge = ("--managed", "purge", "--settings", str(settings), "--retention-days", "30", case)
    for name in ("purge", "purge-again"):
        first = _cli(base, env, name, *purge)
        assert first.returncode == 2 and _output(base, name) == REFUSAL
        assert tree_listing(base / "payloads") == before
        assert _sql(url, "SELECT * FROM payload_uses ORDER BY owner_id, site, digest") == evidence
    assert _cli(base, env, "live", *run).returncode == 0, _output(base, "live")
    _check_both_runs(url, base, refs)


@pytest.mark.parametrize("case", PURGE_CASES)
def test_run_after_refused_purge_sqlite(tmp_path: Path, case: str) -> None:
    assert_run_after_refused_purge(tmp_path, f"sqlite:///{tmp_path / 'store' / 'landscape.db'}", case)
