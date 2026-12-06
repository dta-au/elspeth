"""full-suite-gate.sh --execute on a minimal tree: temp placement, cleanup, quiet logs and the box lock."""

from __future__ import annotations

import fcntl
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "full-suite-gate.sh"


@pytest.fixture(autouse=True)
def isolated_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for scope in ("GLOBAL", "SYSTEM"):
        config = tmp_path / f"git-{scope.lower()}.config"
        config.write_text("", encoding="utf-8")
        monkeypatch.setenv(f"GIT_CONFIG_{scope}", str(config))
    monkeypatch.delenv("ELSPETH_GATE_LOG_DIR", raising=False)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _tree(tmp_path: Path, test_body: str) -> Path:
    """A committed tree the gate accepts: pyproject, both packages, a venv python and one test."""
    root = tmp_path / "tree"
    for source, package in (("src", "elspeth"), ("elspeth-lints/src", "elspeth_lints")):
        (root / source / package).mkdir(parents=True)
        (root / source / package / "__init__.py").write_text("", encoding="utf-8")
    # The venv registers a pytest11 entry point inside the elspeth package; the gate's
    # PYTHONPATH puts this stub first, so the stub must provide that module too.
    (root / "src" / "elspeth" / "testing").mkdir()
    (root / "src" / "elspeth" / "testing" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "elspeth" / "testing" / "pytest_xdist_auto.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_one.py").write_text(test_body, encoding="utf-8")
    # Link the whole venv, as worktrees do: a lone python symlink outside the venv
    # does not find pyvenv.cfg, so it runs without the venv's site-packages.
    (root / ".venv").symlink_to(Path(sys.prefix), target_is_directory=True)
    (root / ".gitignore").write_text(".venv\n.pytest_cache/\n__pycache__/\n", encoding="utf-8")
    _git(root, "init", "--quiet", "--initial-branch=task")
    _git(root, "config", "user.name", "Gate Test")
    _git(root, "config", "user.email", "gate@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    _git(root, "add", ".")
    _git(root, "commit", "--quiet", "-m", "tree")
    return root


def _gate(root: Path, log_dir: Path, *extra: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    env = {k: v for k, v in os.environ.items() if k not in ("ELSPETH_JUDGE_METADATA_HMAC_KEY", "PYTHONPATH")}
    result = subprocess.run(
        [str(SCRIPT), "--execute", "--stages", "pytest", "--workers", "0", "--root", str(root), "--log-dir", str(log_dir), *extra],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=300,
    )
    runs = sorted(log_dir.iterdir())
    assert len(runs) == 1, result.stdout + result.stderr
    return result, runs[0]


PASSING = "def test_ok(tmp_path):\n    (tmp_path / 'x').write_text('x')\n"
FAILING = "def test_bad(tmp_path):\n    (tmp_path / 'x').write_text('x')\n    assert False\n"


def test_passing_run_cleans_its_temp_and_writes_a_quiet_log(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    result, run = _gate(root, tmp_path / "logs")
    assert result.returncode == 0, result.stdout + result.stderr
    summary = (run / "summary.txt").read_text(encoding="utf-8")
    assert "RESULT=PASS" in summary
    assert "stage=pytest exit=0" in summary
    assert "1 passed in" in summary  # the -q summary line is still extracted
    assert not (run / "bt-pytest").exists(), "a green stage's basetemp is deleted"
    assert not (run / "tmp").exists(), "a passing run's TMPDIR is deleted"
    log = (run / "pytest.log").read_text(encoding="utf-8")
    assert "PASSED" not in log  # -v would print one PASSED line per test
    assert (run / "pytest-junit.xml").is_file()


def test_failing_run_keeps_its_basetemp(tmp_path: Path) -> None:
    root = _tree(tmp_path, FAILING)
    result, run = _gate(root, tmp_path / "logs")
    assert result.returncode == 1
    summary = (run / "summary.txt").read_text(encoding="utf-8")
    assert "RESULT=FAIL" in summary
    assert "1 failed in" in summary
    assert (run / "bt-pytest").is_dir(), "a red stage's basetemp is kept for diagnosis"
    assert (run / "tmp").is_dir()
    assert "FAILED tests/test_one.py::test_bad" in (run / "pytest.log").read_text(encoding="utf-8")  # -rfE


def test_default_log_dir_is_not_tmp() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert 'LOG_DIR="${LOG_DIR:-${ELSPETH_GATE_LOG_DIR:-$HOME/.pt/gates}}"' in source
    assert "/tmp/elspeth-gates" not in source


def _blocked_flock_waiters(lock: Path) -> set[int]:
    """PIDs the kernel lists in /proc/locks as blocked waiting for an exclusive flock on `lock`."""
    inode = lock.stat().st_ino
    return {
        int(match.group("pid"))
        for line in Path("/proc/locks").read_text(encoding="utf-8").splitlines()
        if (match := re.match(r"^\d+:\s+->\s+FLOCK\s+ADVISORY\s+WRITE\s+(?P<pid>\d+)\s+\S+:(?P<inode>\d+)\s+", line))
        and int(match.group("inode")) == inode
    }


def test_lock_queues_the_stage(tmp_path: Path) -> None:
    if not Path("/proc/locks").exists():
        pytest.skip("requires Linux /proc/locks waiter visibility")
    # The stage's own test records when the stage command actually ran.
    started = tmp_path / "stage-command.started"
    body = f"import time\n\n\ndef test_ok(tmp_path):\n    open({str(started)!r}, 'w', encoding='utf-8').write(repr(time.time()))\n"
    root = _tree(tmp_path, body)
    lock = tmp_path / "box.lock"
    lock.touch()
    fd = os.open(lock, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    gate_blocked = threading.Event()
    gate_done = threading.Event()
    released_at: list[float] = []

    def release_once_the_gate_waits() -> None:
        # Hold the lock until the kernel shows the gate blocked on it, so the stage has to queue.
        # A fixed delay raced the gate's own preflight, which can outlast it.
        deadline = time.monotonic() + 120
        try:
            while not gate_done.is_set() and time.monotonic() < deadline:
                if _blocked_flock_waiters(lock):
                    gate_blocked.set()
                    break
                gate_done.wait(0.02)
        finally:
            released_at.append(time.time())
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    releaser = threading.Thread(target=release_once_the_gate_waits)
    releaser.start()
    try:
        result, run = _gate(root, tmp_path / "logs", "--lock", str(lock), "--cores", "0")
    finally:
        gate_done.set()
        releaser.join()
    assert result.returncode == 0, result.stdout + result.stderr
    preflight = (run / "preflight.txt").read_text(encoding="utf-8")
    assert f"lock        : {lock}" in preflight
    assert "cores       : 0" in preflight
    # The gate blocked on the held lock, and its stage command ran only after the holder released it.
    assert gate_blocked.is_set(), "the gate never blocked on the held lock"
    assert float(started.read_text(encoding="utf-8")) >= released_at[0]


def test_no_lock_or_pinning_by_default(tmp_path: Path) -> None:
    root = _tree(tmp_path, PASSING)
    dry = subprocess.run(
        [str(SCRIPT), "--stages", "pytest", "--root", str(root), "--log-dir", str(tmp_path / "logs")],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "every stage runs under" not in dry.stdout
    assert "lock        :" not in dry.stdout


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [("--lock", "absent.lock", "does not exist"), ("--cores", "99999", "not a usable cpu list")],
)
def test_bad_lock_or_cores_is_refused(tmp_path: Path, flag: str, value: str, message: str) -> None:
    root = _tree(tmp_path, PASSING)
    log_dir = tmp_path / "logs"
    arg = str(tmp_path / value) if flag == "--lock" else value
    env = {k: v for k, v in os.environ.items() if k != "ELSPETH_JUDGE_METADATA_HMAC_KEY"}
    result = subprocess.run(
        [str(SCRIPT), "--execute", "--stages", "pytest", "--root", str(root), "--log-dir", str(log_dir), flag, arg],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=120,
    )
    assert result.returncode == 2
    assert message in result.stdout
    assert not log_dir.exists()
    assert not (tmp_path / "absent.lock").exists()
