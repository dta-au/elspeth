"""Wait for one condition without pattern-matching any process.

Usage (through the ``scripts/wait-for`` shim)::

    scripts/wait-for (--exit-file P | --pid N | --lock P | --file P)
                     [--stop-file P] [--interval S] [--max-wait D]

Conditions:
  --exit-file P  P exists and its content is one ``exit=<int>`` line (a runner's
                 ``.exit`` file). The waited exit code is printed, not returned.
  --file P       P exists (any content).
  --pid N        process N has gone. The process start time is recorded when the
                 wait begins, so a reused PID is reported as gone, not waited on.
  --lock P       the lock file P is free: a non-blocking ``flock`` succeeds and is
                 released at once. P must already exist; it is never created.

Exit codes: 0 condition met, 4 stop file present, 124 max-wait reached (the
waited work is NOT touched: this bounds the wait, it never kills anything),
2 usage error. One line on stdout says why the wait ended.

Why this exists: a hand-written ``pgrep -f <pattern>`` waiter matches its own
command line and never ends. This tool inspects only the named file, PID or
lock, so a process whose argv mentions the waited path cannot affect it.
Run it under the harness's background-task mode to be notified on exit.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path

EXIT_MET = 0
EXIT_USAGE = 2
EXIT_STOPPED = 4
EXIT_MAX_WAIT = 124

_EXIT_LINE = re.compile(r"exit=(-?\d+)")
_DURATION = re.compile(r"(\d+(?:\.\d+)?)([smhd]?)")
_UNIT_SECONDS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


class UsageError(Exception):
    """A request the tool refuses before waiting."""


def parse_duration(text: str) -> float:
    """Parse ``90``, ``90s``, ``30m``, ``8h`` or ``1d`` into seconds."""
    match = _DURATION.fullmatch(text.strip())
    if match is None:
        raise UsageError(f"bad duration {text!r}: use a number with an optional s/m/h/d suffix")
    seconds = float(match.group(1)) * _UNIT_SECONDS[match.group(2)]
    if seconds <= 0:
        raise UsageError(f"duration must be positive: {text!r}")
    return seconds


def proc_start_time(pid: int) -> int | None:
    """Return field 22 of ``/proc/<pid>/stat`` (start time in clock ticks), or None if gone."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    # comm (field 2) may contain spaces and parentheses; fields resume after the last ')'.
    fields = raw[raw.rindex(")") + 2 :].split()
    if fields[0] == "Z":  # a zombie has exited; only its parent's wait() remains
        return None
    return int(fields[19])


def exit_file_value(path: Path) -> int | None:
    """Return the exit code once ``path`` holds exactly one complete ``exit=<int>`` line."""
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    match = _EXIT_LINE.fullmatch(content.strip())
    return int(match.group(1)) if match else None


def lock_is_free(path: Path) -> bool:
    """Probe the lock without blocking and release it at once. Never creates the file."""
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wait-for",
        description=__doc__.split("\n\n", 1)[0],
        epilog="Exit: 0 met, 4 stop file, 124 max-wait reached (nothing is killed), 2 usage.",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--exit-file", type=Path, help="wait until this file holds one exit=<int> line")
    target.add_argument("--file", type=Path, help="wait until this file exists")
    target.add_argument("--pid", type=int, help="wait until this process has gone (PID reuse detected)")
    target.add_argument("--lock", type=Path, help="wait until this existing lock file is free")
    parser.add_argument("--stop-file", type=Path, help="end early (exit 4) when this file exists")
    parser.add_argument("--interval", default="5", help="seconds between checks (default 5)")
    parser.add_argument("--max-wait", default=None, help="give up after this long, e.g. 8h (default: no limit)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        interval = parse_duration(args.interval)
        max_wait = parse_duration(args.max_wait) if args.max_wait is not None else None
        check = _make_check(args)
    except UsageError as exc:
        print(f"wait-for: {exc}", file=sys.stderr)
        return EXIT_USAGE

    deadline = None if max_wait is None else time.monotonic() + max_wait
    while True:
        met = check()
        if met is not None:
            print(f"met: {met}", flush=True)
            return EXIT_MET
        if args.stop_file is not None and args.stop_file.exists():
            print(f"stopped: stop file {args.stop_file}", flush=True)
            return EXIT_STOPPED
        if deadline is not None and time.monotonic() >= deadline:
            print(f"stopped: max-wait {args.max_wait} reached; the waited work was not touched", flush=True)
            return EXIT_MAX_WAIT
        sleep_for = interval if deadline is None else max(0.0, min(interval, deadline - time.monotonic()))
        time.sleep(sleep_for)


def _make_check(args: argparse.Namespace) -> Callable[[], str | None]:
    """Return a zero-argument check yielding a description when met, else None."""
    if args.exit_file is not None:
        path: Path = args.exit_file

        def check_exit_file() -> str | None:
            value = exit_file_value(path)
            return None if value is None else f"exit-file {path} (exit={value})"

        return check_exit_file
    if args.file is not None:
        file_path: Path = args.file
        return lambda: f"file {file_path} exists" if file_path.exists() else None
    if args.pid is not None:
        pid: int = args.pid
        if pid <= 1:
            raise UsageError(f"refusing to wait on pid {pid}")
        if pid in (os.getpid(), os.getppid()):
            raise UsageError(f"refusing to wait on pid {pid}: it is this waiter or its parent, so it never ends")
        started = proc_start_time(pid)
        if started is None:
            return lambda: f"pid {pid} gone (already gone at start)"

        def check_pid() -> str | None:
            now = proc_start_time(pid)
            if now is None:
                return f"pid {pid} gone"
            if now != started:
                return f"pid {pid} gone (pid reused by a newer process)"
            return None

        return check_pid
    lock_path: Path = args.lock
    if not lock_path.is_file():
        raise UsageError(f"lock file {lock_path} does not exist (refusing to create it)")
    return lambda: f"lock {lock_path} free" if lock_is_free(lock_path) else None


if __name__ == "__main__":
    sys.exit(main())
