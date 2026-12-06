"""scripts/stop-run: signals only the process group named by a runner pidfile."""

from __future__ import annotations

import contextlib
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from scripts import stop_run

SHIM = Path(__file__).resolve().parents[3] / "scripts" / "stop-run"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(SHIM), *args], capture_output=True, text=True, check=False, timeout=60)


def _start_group(script: str, *, members: int = 2) -> subprocess.Popen[bytes]:
    """A runner-shaped run: its own session and process group, with children."""
    proc = subprocess.Popen(["bash", "-c", script], start_new_session=True)
    deadline = time.monotonic() + 10
    while len(stop_run.group_members(proc.pid)) < members and time.monotonic() < deadline:
        time.sleep(0.05)
    return proc


def _pidfile(tmp_path: Path, proc: subprocess.Popen[bytes], *, starttime: int | None = None, pgid: int | None = None) -> Path:
    stat = stop_run.read_stat(proc.pid)
    assert stat is not None
    path = tmp_path / "run.log.pid"
    path.write_text(
        f"pid={proc.pid}\npgid={pgid if pgid is not None else stat.pgid}\n"
        f"starttime={starttime if starttime is not None else stat.starttime}\ncwd={tmp_path}\n",
        encoding="utf-8",
    )
    return path


def _reap(proc: subprocess.Popen[bytes]) -> None:
    # Clear the whole group even when the leader has exited: its children may remain.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, 9)
    proc.wait()


@pytest.fixture
def run_group() -> Iterator[subprocess.Popen[bytes]]:
    # Runner-shaped: a non-interactive shell's `cmd &` children ignore SIGINT and
    # SIGQUIT (POSIX), as a runner's backgrounded pytest and everything it starts do.
    proc = _start_group("sleep 60 & sleep 60 & wait", members=3)
    yield proc
    _reap(proc)


def test_stops_the_whole_group(tmp_path: Path, run_group: subprocess.Popen[bytes]) -> None:
    members = {m.pid for m in stop_run.group_members(run_group.pid)}
    assert len(members) >= 3  # bash plus two sleeps
    result = _run("--pidfile", str(_pidfile(tmp_path, run_group)), "--grace", "10")
    assert result.returncode == stop_run.EXIT_GONE, result.stdout + result.stderr
    assert result.stdout.startswith(f"stopped: SIGTERM to group {run_group.pid}")
    assert stop_run.group_members(run_group.pid) == []


def test_process_outside_the_group_survives(tmp_path: Path, run_group: subprocess.Popen[bytes]) -> None:
    """Negative control: a same-looking process in another group is never signalled."""
    bystander = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        result = _run("--pidfile", str(_pidfile(tmp_path, run_group)), "--grace", "10")
        assert result.returncode == stop_run.EXIT_GONE, result.stdout
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()


def test_ignored_signal_is_named(tmp_path: Path, run_group: subprocess.Popen[bytes]) -> None:
    """Control: INT stops nothing in a runner-shaped group, and the report says why."""
    pidfile = _pidfile(tmp_path, run_group)
    result = _run("--pidfile", str(pidfile), "--signal", "INT", "--grace", "1")
    assert result.returncode == stop_run.EXIT_SURVIVORS, result.stdout
    assert "SIGINT is ignored by" in result.stdout
    assert "re-run with --signal TERM or KILL" in result.stdout
    result = _run("--pidfile", str(pidfile), "--grace", "10")
    assert result.returncode == stop_run.EXIT_GONE, result.stdout


def test_handled_signal_is_not_reported_as_ignored(tmp_path: Path) -> None:
    """Negative control: a survivor that handles the signal is not called deaf to it."""
    proc = _start_group("trap ':' TERM; sleep 60 & while :; do sleep 0.1; done")
    try:
        result = _run("--pidfile", str(_pidfile(tmp_path, proc)), "--grace", "1")
        assert result.returncode == stop_run.EXIT_SURVIVORS, result.stdout
        assert str(proc.pid) in result.stdout
        assert "ignored" not in result.stdout
        assert "re-run with --signal KILL" in result.stdout
    finally:
        _reap(proc)


def test_dry_run_signals_nothing(tmp_path: Path, run_group: subprocess.Popen[bytes]) -> None:
    result = _run("--pidfile", str(_pidfile(tmp_path, run_group)), "--dry-run")
    assert result.returncode == stop_run.EXIT_GONE
    assert result.stdout.startswith(f"dry-run: would send SIGTERM to group {run_group.pid}")
    assert run_group.poll() is None


def test_reused_pid_is_refused(tmp_path: Path, run_group: subprocess.Popen[bytes]) -> None:
    stat = stop_run.read_stat(run_group.pid)
    assert stat is not None
    result = _run("--pidfile", str(_pidfile(tmp_path, run_group, starttime=stat.starttime - 1)))
    assert result.returncode == stop_run.EXIT_REFUSED
    assert "was reused" in result.stdout
    assert run_group.poll() is None


def test_own_group_is_refused(tmp_path: Path, run_group: subprocess.Popen[bytes]) -> None:
    # The shim's process is in the test's group, so naming that group must refuse.
    result = _run("--pidfile", str(_pidfile(tmp_path, run_group, pgid=os.getpgrp())))
    assert result.returncode == stop_run.EXIT_REFUSED
    assert run_group.poll() is None


def test_group_with_older_members_is_refused(tmp_path: Path, run_group: subprocess.Popen[bytes]) -> None:
    stat = stop_run.read_stat(run_group.pid)
    assert stat is not None
    # A recorded start time later than every member means the group id cannot be this run's.
    path = tmp_path / "run.log.pid"
    path.write_text(f"pid=999999999\npgid={stat.pgid}\nstarttime={stat.starttime + 10**9}\ncwd={tmp_path}\n", encoding="utf-8")
    result = _run("--pidfile", str(path))
    assert result.returncode == stop_run.EXIT_REFUSED
    assert "older than the run" in result.stdout
    assert run_group.poll() is None


def test_already_gone(tmp_path: Path) -> None:
    proc = _start_group("sleep 0.1 & wait")
    path = _pidfile(tmp_path, proc)
    proc.wait()
    deadline = time.monotonic() + 10
    while stop_run.group_members(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    result = _run("--pidfile", str(path))
    assert result.returncode == stop_run.EXIT_GONE
    assert result.stdout.startswith("gone:")


def test_survivors_are_reported_then_kill_works(tmp_path: Path) -> None:
    proc = _start_group("trap '' INT; sleep 60 & wait")
    try:
        path = _pidfile(tmp_path, proc)
        first = _run("--pidfile", str(path), "--signal", "INT", "--grace", "0.5")
        assert first.returncode == stop_run.EXIT_SURVIVORS, first.stdout
        assert first.stdout.startswith("survivors:")
        assert "SIGINT is ignored by" in first.stdout
        second = _run("--pidfile", str(path), "--signal", "KILL", "--grace", "10")
        assert second.returncode == stop_run.EXIT_GONE, second.stdout
    finally:
        _reap(proc)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "pid=1\npgid=1\nstarttime=1\n",
        "pid=x\npgid=2\nstarttime=3\ncwd=/\n",
        "pid=5\npid=6\npgid=2\nstarttime=3\ncwd=/\n",
        "pid=5\npgid=2\nstarttime=3\ncwd=/\nextra=1\n",
        "garbage\n",
    ],
)
def test_malformed_pidfile_is_refused(tmp_path: Path, content: str) -> None:
    path = tmp_path / "run.log.pid"
    path.write_text(content, encoding="utf-8")
    result = _run("--pidfile", str(path))
    assert result.returncode == stop_run.EXIT_REFUSED
    assert result.stdout.startswith("refused:")


def test_low_pgid_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "run.log.pid"
    path.write_text("pid=1\npgid=1\nstarttime=1\ncwd=/\n", encoding="utf-8")
    assert _run("--pidfile", str(path)).returncode == stop_run.EXIT_REFUSED


def test_missing_pidfile_is_refused(tmp_path: Path) -> None:
    assert _run("--pidfile", str(tmp_path / "absent.pid")).returncode == stop_run.EXIT_REFUSED


def test_pidfile_flag_is_required(tmp_path: Path) -> None:
    path = tmp_path / "run.log.pid"
    path.write_text("pid=5\npgid=5\nstarttime=3\ncwd=/\n", encoding="utf-8")
    assert _run(str(path)).returncode == stop_run.EXIT_REFUSED  # positional form is not accepted
