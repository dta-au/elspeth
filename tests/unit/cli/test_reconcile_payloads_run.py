"""A real pipeline stages and registers bytes while maintenance is refused."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml
from sqlalchemy import create_engine, text

from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.enroll import enroll
from tests.fixtures.public_purge import _write_settings

DRIVER = Path(__file__).with_name("reconcile_fault_driver.py")
ROWS = 6
REFUSAL = "Payload cleanup is unavailable in this build, so no files were removed."
MODES = ("no removal", "report", "confirmed removal")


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


RUN = ("--managed", "run", "--execute", "--settings")


class _Leftover(NamedTuple):
    base: Path
    settings: Path
    env: dict[str, str]
    key: str
    target: Path


def _leftover_store(tmp_path: Path, url: str, donor_url: str) -> _Leftover:
    """Six rows with the same content are one payload. The store of the run under test holds an unrecorded copy of it."""
    same = "id,name\n" + "1,alice\n" * ROWS
    # What the run under test will store, taken from the same pipeline in a store of its own.
    donor_settings, donor_env = _deploy(tmp_path / "donor", donor_url)
    (tmp_path / "donor" / "data.csv").write_text(same)
    assert _cli(tmp_path / "donor", donor_env, "run", *RUN, str(donor_settings)).returncode == 0
    refs = {ref for (ref,) in _sql(donor_url, "SELECT source_data_ref FROM rows")}
    assert len(refs) == 1
    key = str(next(iter(refs)))
    donor = _files(tmp_path / "donor" / "payloads")

    base = tmp_path / "store"
    settings, env = _deploy(base, url)
    (base / "data.csv").write_text("id,name\n9,zed\n")
    assert _cli(base, env, "first", *RUN, str(settings)).returncode == 0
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
    return _Leftover(base, settings, env, key, target)


def _clean(settings: Path) -> tuple[str, ...]:
    return ("--managed", "reconcile-payloads", "--settings", str(settings), "--delete", "--yes")


def assert_run_meets_removal(tmp_path: Path, url: str, donor_url: str, mode: str) -> None:
    """An unrecorded copy remains available for the run to supply and register."""
    base, settings, env, key, target = _leftover_store(tmp_path, url, donor_url)
    if mode != "no removal":
        args = _clean(settings)
        if mode == "report":
            args = args[:-2]
        cleanup = _cli(base, env, "cleanup", *args)
        assert cleanup.returncode == 2 and _output(base, "cleanup") == REFUSAL
    digest = f"SELECT state, incarnation FROM payload_digests WHERE sha256 = '{key}'"
    assert _sql(url, digest) == [] and target.exists()
    assert _cli(base, env, "run", *RUN, str(settings)).returncode == 0, _output(base, "run")
    assert len((base / "output.jsonl").read_text().splitlines()) == ROWS
    assert _sql(url, digest) == [("ACTIVE", 1)]
    assert sha256(target.read_bytes()).hexdigest() == key


@pytest.mark.parametrize("mode", MODES)
def test_run_meets_a_removal_sqlite(tmp_path: Path, mode: str) -> None:
    assert_run_meets_removal(
        tmp_path, f"sqlite:///{tmp_path / 'store' / 'landscape.db'}", f"sqlite:///{tmp_path / 'donor' / 'landscape.db'}", mode
    )


ADOPTIONS = ("RECONCILE_STAGED", "RECONCILE_LOOKED_UP", "RECONCILE_VERIFIED")


def _reached(flag: Path, proc: subprocess.Popen[bytes]) -> bool:
    limit = time.time() + 180
    while not flag.exists() and proc.poll() is None and time.time() < limit:
        time.sleep(0.05)
    return flag.exists()


def assert_run_keeps_the_leftover_it_uses(tmp_path: Path, url: str, donor_url: str, order: str) -> None:
    """Refusal preserves used and unused files throughout adoption."""
    base, settings, env, key, target = _leftover_store(tmp_path, url, donor_url)
    unused = base / "payloads" / sha256(b"unused").hexdigest()[:2] / sha256(b"unused").hexdigest()
    unused.parent.mkdir(mode=0o700, exist_ok=True)
    unused.write_bytes(b"unused")
    flag, release = base / "run-flag", base / "run-release"
    proc = _cli(base, env, "run", *RUN, str(settings), wait=False, RECONCILE_FLAG=str(flag), RECONCILE_RELEASE=str(release), **{order: key})
    try:
        assert _reached(flag, proc), _output(base, "run")
        cleanup = _cli(base, env, "cleanup", *_clean(settings))
        assert cleanup.returncode == 2 and _output(base, "cleanup") == REFUSAL
        assert unused.read_bytes() == b"unused" and target.exists()
    finally:
        release.write_text("go")
        proc.wait()
    assert proc.returncode == 0, _output(base, "run")
    assert len((base / "output.jsonl").read_text().splitlines()) == ROWS
    rows = _sql(url, f"SELECT state, incarnation FROM payload_digests WHERE sha256 = '{key}'")
    assert rows == [("ACTIVE", 1)] and target.exists()
    assert sha256(target.read_bytes()).hexdigest() == key
    assert unused.read_bytes() == b"unused"


@pytest.mark.parametrize("order", ADOPTIONS)
def test_run_keeps_the_leftover_it_uses_sqlite(tmp_path: Path, order: str) -> None:
    assert_run_keeps_the_leftover_it_uses(
        tmp_path, f"sqlite:///{tmp_path / 'store' / 'landscape.db'}", f"sqlite:///{tmp_path / 'donor' / 'landscape.db'}", order
    )
