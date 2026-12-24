"""scripts/wait-for: waits on a named file, PID or lock and never on a process pattern."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from scripts import wait_for

REPO = Path(__file__).resolve().parents[3]
SHIM = REPO / "scripts" / "wait-for"
# Generous bounds: these tests assert outcomes, never tight wall-clock deadlines.
SAFETY = "20s"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(SHIM), "--interval", "0.05", *args], capture_output=True, text=True, check=False, timeout=60)


def _write_later(path: Path, content: str, delay: float = 0.3) -> threading.Timer:
    timer = threading.Timer(delay, path.write_text, args=(content,), kwargs={"encoding": "utf-8"})
    timer.start()
    return timer


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    proc = subprocess.Popen(["sleep", "60"])
    yield proc
    proc.kill()
    proc.wait()


def test_exit_file_met_when_runner_writes_it(tmp_path: Path) -> None:
    exit_file = tmp_path / "run.log.exit"
    timer = _write_later(exit_file, "exit=3\n")
    result = _run("--exit-file", str(exit_file), "--max-wait", SAFETY)
    timer.join()
    assert result.returncode == wait_for.EXIT_MET, result.stdout + result.stderr
    assert result.stdout.strip() == f"met: exit-file {exit_file} (exit=3)"


def test_exit_file_ignores_incomplete_content(tmp_path: Path) -> None:
    exit_file = tmp_path / "run.log.exit"
    exit_file.write_text("exit=", encoding="utf-8")
    result = _run("--exit-file", str(exit_file), "--max-wait", "0.4")
    assert result.returncode == wait_for.EXIT_MAX_WAIT
    assert "the waited work was not touched" in result.stdout


def test_process_naming_the_waited_path_does_not_satisfy_or_block_the_wait(tmp_path: Path) -> None:
    """Negative control: the failure behind the pgrep ban was matching a command line.

    A live process whose argv contains the exit-file path must neither end the
    wait (file still absent) nor keep it waiting once the file is written.
    """
    exit_file = tmp_path / "run.log.exit"
    # A compound command: given a single command, bash execs it in place of itself, and the path leaves the argv
    # (bash 5.3 runs `bash -c "sleep 60" decoy PATH` as plain `sleep 60`). Here the list's last command is the
    # builtin `true`, which bash runs itself, so bash stays the process and keeps the path in its argv.
    decoy = subprocess.Popen(["bash", "-c", "sleep 60; true", "decoy", str(exit_file)])
    try:
        cmdline = Path(f"/proc/{decoy.pid}/cmdline")
        # Until bash has exec'd, the child's cmdline is not bash's (it can read empty); from then on the path stays
        # in it for good. So poll for the path itself, with a deadline: there is no window left to race.
        deadline = time.monotonic() + 10
        while str(exit_file) not in cmdline.read_bytes().decode().replace("\0", " ") and time.monotonic() < deadline:
            time.sleep(0.02)
        assert str(exit_file) in cmdline.read_bytes().decode().replace("\0", " "), "the decoy's argv must hold the path"
        absent = _run("--exit-file", str(exit_file), "--max-wait", "0.4")
        assert absent.returncode == wait_for.EXIT_MAX_WAIT, absent.stdout
        timer = _write_later(exit_file, "exit=0\n")
        present = _run("--exit-file", str(exit_file), "--max-wait", SAFETY)
        timer.join()
        assert present.returncode == wait_for.EXIT_MET, present.stdout
        assert decoy.poll() is None, "the waiter must not touch the decoy"
    finally:
        decoy.kill()
        decoy.wait()


def test_file_condition(tmp_path: Path) -> None:
    target = tmp_path / "done"
    timer = _write_later(target, "")
    result = _run("--file", str(target), "--max-wait", SAFETY)
    timer.join()
    assert result.returncode == wait_for.EXIT_MET
    assert result.stdout.strip() == f"met: file {target} exists"


def test_pid_condition_met_when_process_exits(sleeper: subprocess.Popen[bytes]) -> None:
    killer = threading.Timer(0.3, sleeper.kill)
    killer.start()
    reaper = threading.Thread(target=sleeper.wait)
    reaper.start()
    result = _run("--pid", str(sleeper.pid), "--max-wait", SAFETY)
    killer.join()
    reaper.join()
    assert result.returncode == wait_for.EXIT_MET, result.stdout + result.stderr
    assert result.stdout.strip() == f"met: pid {sleeper.pid} gone"


def test_pid_still_running_is_not_met(sleeper: subprocess.Popen[bytes]) -> None:
    result = _run("--pid", str(sleeper.pid), "--max-wait", "0.4")
    assert result.returncode == wait_for.EXIT_MAX_WAIT
    assert sleeper.poll() is None


def test_pid_reuse_is_reported_as_gone(monkeypatch: pytest.MonkeyPatch, sleeper: subprocess.Popen[bytes]) -> None:
    starts = iter([100, 200])
    monkeypatch.setattr(wait_for, "proc_start_time", lambda pid: next(starts))
    check = wait_for._make_check(wait_for.build_parser().parse_args(["--pid", str(sleeper.pid)]))
    assert check() == f"pid {sleeper.pid} gone (pid reused by a newer process)"


@pytest.mark.parametrize("which", ["self", "parent"])
def test_refuses_to_wait_on_itself_or_its_parent(which: str) -> None:
    # Measured inside the child: its own pid, and its parent (the shim's exec keeps the pid).
    code = (
        "import os, sys; from scripts import wait_for; "
        f"pid = os.getpid() if {which!r} == 'self' else os.getppid(); "
        "sys.exit(wait_for.main(['--pid', str(pid), '--max-wait', '1']))"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == wait_for.EXIT_USAGE, result.stdout + result.stderr
    assert "never ends" in result.stderr


def test_lock_condition(tmp_path: Path) -> None:
    lock = tmp_path / "box.lock"
    lock.touch()
    fd = os.open(lock, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        held = _run("--lock", str(lock), "--max-wait", "0.4")
        assert held.returncode == wait_for.EXIT_MAX_WAIT, held.stdout
        fcntl.flock(fd, fcntl.LOCK_UN)
        free = _run("--lock", str(lock), "--max-wait", SAFETY)
        assert free.returncode == wait_for.EXIT_MET
        assert free.stdout.strip() == f"met: lock {lock} free"
    finally:
        os.close(fd)


def test_missing_lock_is_refused_and_not_created(tmp_path: Path) -> None:
    lock = tmp_path / "absent.lock"
    result = _run("--lock", str(lock))
    assert result.returncode == wait_for.EXIT_USAGE
    assert not lock.exists()


def test_stop_file_ends_the_wait(tmp_path: Path) -> None:
    stop = tmp_path / "STOP"
    stop.touch()
    result = _run("--file", str(tmp_path / "never"), "--stop-file", str(stop), "--max-wait", SAFETY)
    assert result.returncode == wait_for.EXIT_STOPPED
    assert result.stdout.strip() == f"stopped: stop file {stop}"


def test_target_is_required() -> None:
    result = subprocess.run([str(SHIM)], capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == wait_for.EXIT_USAGE


@pytest.mark.parametrize(
    ("text", "seconds"), [("90", 90.0), ("90s", 90.0), ("30m", 1800.0), ("8h", 28800.0), ("0.5", 0.5), ("1d", 86400.0)]
)
def test_parse_duration(text: str, seconds: float) -> None:
    assert wait_for.parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "0", "-1", "5x", "h"])
def test_parse_duration_refuses(text: str) -> None:
    with pytest.raises(wait_for.UsageError):
        wait_for.parse_duration(text)
