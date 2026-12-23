"""A real pipeline run that stores the bytes of a file whose removal by reconcile-payloads has begun."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text

from elspeth.contracts.payload_identity import PAYLOAD_REMOVAL_STOPPED, PAYLOAD_REMOVAL_UNRESOLVED
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.enroll import enroll
from tests.fixtures.public_purge import _write_settings

DRIVER = Path(__file__).with_name("reconcile_fault_driver.py")
ROWS = 6
# What a run says when it stores content whose removal nobody works on any more: the whole text, as one line of words.
COMMAND = "`elspeth --managed reconcile-payloads --delete`"
REMOVAL_STOPPED = PAYLOAD_REMOVAL_STOPPED.format(command=COMMAND)
REMOVAL_UNRESOLVED = PAYLOAD_REMOVAL_UNRESOLVED.format(command=COMMAND)
WAITING = "It goes on waiting while that command works."
LONG_REMOVAL_SECONDS = 40
# For a run that must stop. The runs that outlast a removal keep the shipped budget.
SHORT_BUDGET = {"RECONCILE_BUDGET": "8"}
MODES = (
    "no removal",
    "removal held for 3 seconds",
    "removal held for longer than an operation's budget",
    "removal process killed before the request",
    "removal process killed",
)


def _deploy(base: Path, url: str) -> tuple[Path, dict[str, str]]:
    base.mkdir()
    control = base / "control"
    control.mkdir(mode=0o700)
    target = ActivationTarget(control / "record", "primary", 3)
    backend = "sqlite" if url.startswith("sqlite") else "postgresql"
    settings = _write_settings(base, backend, base / "payloads")
    config = yaml.safe_load(settings.read_text())
    config["landscape"]["url"] = url
    settings.write_text(yaml.safe_dump(config))
    enroll(settings, target)
    env = dict(os.environ)
    env.update(
        ELSPETH_ACTIVATION_RECORD=str(target.record_path),
        ELSPETH_ACTIVATION_DEPLOYMENT=target.deployment_id,
        ELSPETH_ACTIVATION_GENERATION=str(target.generation),
    )
    return settings, env


def _cli(base: Path, env: dict[str, str], name: str, *args: str, wait: bool = True, **extra: str) -> subprocess.Popen[bytes]:
    with (base / f"{name}.out").open("wb") as out:
        proc = subprocess.Popen(
            [sys.executable, str(DRIVER), *args], env={**env, **extra}, stdout=out, stderr=subprocess.STDOUT, cwd=str(base)
        )
    if wait:
        proc.wait()
    return proc


def _sql(url: str, query: str) -> list[tuple[object, ...]]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return [tuple(row) for row in conn.execute(text(query))]
    finally:
        engine.dispose()


def _files(root: Path) -> dict[str, Path]:
    return {path.name: path for path in root.glob("??/*") if len(path.name) == 64}


def _output(base: Path, name: str) -> str:
    return " ".join((base / f"{name}.out").read_text(errors="replace").split())


def assert_run_meets_removal(tmp_path: Path, url: str, donor_url: str, mode: str) -> None:
    """Six rows with the same content are one payload. An unrecorded copy of it is under removal when the run stores it."""
    same = "id,name\n" + "1,alice\n" * ROWS
    # What the run under test will store, taken from the same pipeline in a store of its own.
    donor_settings, donor_env = _deploy(tmp_path / "donor", donor_url)
    (tmp_path / "donor" / "data.csv").write_text(same)
    run_args = ("--managed", "run", "--execute", "--settings")
    assert _cli(tmp_path / "donor", donor_env, "run", *run_args, str(donor_settings)).returncode == 0
    refs = {ref for (ref,) in _sql(donor_url, "SELECT source_data_ref FROM rows")}
    assert len(refs) == 1
    key = str(next(iter(refs)))
    donor = _files(tmp_path / "donor" / "payloads")

    base = tmp_path / "store"
    settings, env = _deploy(base, url)
    (base / "data.csv").write_text("id,name\n9,zed\n")
    assert _cli(base, env, "first", *run_args, str(settings)).returncode == 0
    (base / "output.jsonl").unlink()
    root = base / "payloads"
    known = _files(root)
    for name, path in donor.items():
        if name not in known:
            (root / name[:2]).mkdir(mode=0o700, exist_ok=True)
            shutil.copyfile(path, root / name[:2] / name)
    target = root / key[:2] / key
    assert target.exists() and key not in known
    (base / "data.csv").write_text(same)
    clean = ("--managed", "reconcile-payloads", "--settings", str(settings), "--delete", "--yes")
    flag, release = base / "flag", base / "release"
    faults = {"RECONCILE_AGE_HOURS": "30", "RECONCILE_KEY": key, "RECONCILE_FLAG": str(flag), "RECONCILE_RELEASE": str(release)}

    def digest() -> list[tuple[object, ...]]:
        return _sql(url, f"SELECT state, incarnation FROM payload_digests WHERE sha256 = '{key}'")

    def run(name: str, **extra: str) -> tuple[int, int]:
        proc = _cli(base, env, name, *run_args, str(settings), **extra)
        output = base / "output.jsonl"
        written = len(output.read_text().splitlines()) if output.exists() else 0
        if output.exists():
            output.unlink()
        return proc.returncode, written

    if mode == "no removal":
        assert run("run") == (0, ROWS), _output(base, "run")
        assert digest() == [("ACTIVE", 1)] and target.exists()
        return
    if mode.startswith("removal process killed"):
        requested = mode == "removal process killed"
        cleanup = _cli(base, env, "cleanup", *clean, RECONCILE_MODE="kill" if requested else "kill before the request", **faults)
        assert cleanup.returncode == 137 and digest() == [("DELETING", 1)] and target.exists()
        # Nobody works on the removal. The run waits for one budget, stops, and names the command.
        code, written = run("run", **SHORT_BUDGET)
        assert (code, written) == (1, 0), _output(base, "run")
        assert (REMOVAL_UNRESOLVED if requested else REMOVAL_STOPPED) in _output(base, "run")
        again = _cli(base, env, "cleanup-again", *clean, RECONCILE_AGE_HOURS="30")
        said = _output(base, "cleanup-again")
        if requested:
            # The request is recorded and its result is not.
            assert again.returncode == 1 and "unresolved 1" in said and f"Files: {key}." in said, said
            return
        assert again.returncode == 0 and digest() == [("DELETED", 1)] and not target.exists(), said
        assert run("run-afterwards") == (0, ROWS), _output(base, "run-afterwards")
        assert digest() == [("ACTIVE", 2)] and target.exists()
        return
    held = 3 if mode == "removal held for 3 seconds" else LONG_REMOVAL_SECONDS
    assert held == 3 or held > RunPayloadPolicy().operation_seconds + 5
    cleanup = _cli(base, env, "cleanup", *clean, wait=False, RECONCILE_MODE="hold", **faults)
    limit = time.time() + 120
    while not flag.exists() and cleanup.poll() is None and time.time() < limit:
        time.sleep(0.05)
    assert flag.exists(), _output(base, "cleanup")
    assert digest() == [("DELETING", 1)]
    proc = _cli(base, env, "run", *run_args, str(settings), wait=False)
    while WAITING not in _output(base, "run") and proc.poll() is None and time.time() < limit:
        time.sleep(0.05)
    # The removal lasts this long after the run began to wait for it.
    time.sleep(held)
    assert proc.poll() is None and digest() == [("DELETING", 1)], _output(base, "run")
    release.write_text("go")
    proc.wait()
    cleanup.wait()
    output = base / "output.jsonl"
    written = len(output.read_text().splitlines()) if output.exists() else 0
    # The run waits for the removal, says so once, and then stores the bytes again.
    assert (proc.returncode, written) == (0, ROWS), _output(base, "run")
    assert _output(base, "run").count(WAITING) == 1
    # The held removal outlasted one attempt of the command, which finished it and says to run it again for the rest.
    said = _output(base, "cleanup")
    assert cleanup.returncode in (0, 1) and "Removed files 1" in said and "begun and is not finished" not in said, said
    assert digest() == [("ACTIVE", 2)] and target.exists()


@pytest.mark.parametrize("mode", MODES)
def test_run_meets_a_removal_sqlite(tmp_path: Path, mode: str) -> None:
    assert_run_meets_removal(
        tmp_path, f"sqlite:///{tmp_path / 'store' / 'landscape.db'}", f"sqlite:///{tmp_path / 'donor' / 'landscape.db'}", mode
    )
