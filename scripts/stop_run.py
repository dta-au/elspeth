"""Stop one runner-launched run: its own process group, nothing else.

Usage (through the ``scripts/stop-run`` shim)::

    scripts/stop-run --pidfile <run.pid> [--signal TERM|INT|KILL] [--grace S] [--dry-run]

A runner launches each run under ``setsid`` and writes a pidfile::

    pid=<leader pid>
    pgid=<process group id>
    starttime=<leader /proc stat field 22>
    cwd=<directory the run started in>

This tool reads that file, proves the group is still that run, signals the
group (``kill -<SIG> -<pgid>``), waits up to ``--grace`` seconds and reports
any survivor, naming the processes that ignore the signal sent.

The default is TERM. A run started in the background of a non-interactive
shell (``cmd &``, as runners launch pytest) ignores INT and QUIT, and so does
everything it starts, so INT would stop nothing there; INT stays available
for a run started in the foreground. It never matches process names or command lines, so it cannot
reach another session's processes: a group is accepted only if

  * pgid is greater than 1 and is not this tool's own group, and
  * the leader pid, if still present, has the recorded start time and
    process group (a reused pid is refused), and
  * every member it would signal started no earlier than the leader.

Exit codes: 0 the group is gone (stopped now, or already gone),
5 survivors remain after the grace period (listed), 2 refused (usage, a
malformed pidfile or an identity mismatch; nothing was signalled).
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path

EXIT_GONE = 0
EXIT_REFUSED = 2
EXIT_SURVIVORS = 5

_SIGNALS = {"INT": signal.SIGINT, "TERM": signal.SIGTERM, "KILL": signal.SIGKILL}
_REQUIRED_KEYS = ("pid", "pgid", "starttime", "cwd")


class Refused(Exception):
    """The run cannot be identified safely; nothing is signalled."""


@dataclass(frozen=True)
class RunRecord:
    pid: int
    pgid: int
    starttime: int
    cwd: str


@dataclass(frozen=True)
class ProcStat:
    pid: int
    state: str
    pgid: int
    starttime: int


def read_pidfile(path: Path) -> RunRecord:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        raise Refused(f"no pidfile at {path}") from exc
    values: dict[str, str] = {}
    for line in lines:
        if not line.strip():
            continue
        key, sep, value = line.partition("=")
        if not sep or key in values:
            raise Refused(f"malformed pidfile line {line!r}")
        values[key] = value
    missing = [key for key in _REQUIRED_KEYS if key not in values]
    if missing or set(values) != set(_REQUIRED_KEYS):
        raise Refused(f"pidfile must hold exactly {', '.join(_REQUIRED_KEYS)}; missing {missing}")
    try:
        return RunRecord(int(values["pid"]), int(values["pgid"]), int(values["starttime"]), values["cwd"])
    except ValueError as exc:
        raise Refused(f"pidfile numbers are not integers: {exc}") from exc


def read_stat(pid: int) -> ProcStat | None:
    """Parse ``/proc/<pid>/stat``; None when the process has gone."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    # comm (field 2) may hold spaces and parentheses; fields resume after the last ')'.
    fields = raw[raw.rindex(")") + 2 :].split()
    return ProcStat(pid=pid, state=fields[0], pgid=int(fields[2]), starttime=int(fields[19]))


def ignores(pid: int, signum: int) -> bool:
    """True when ``/proc/<pid>/status`` shows ``signum`` in the ignored set (SigIgn)."""
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return False
    for line in status.splitlines():
        if line.startswith("SigIgn:"):
            return bool(int(line.split()[1], 16) >> (signum - 1) & 1)
    return False


def group_members(pgid: int) -> list[ProcStat]:
    """Every live (non-zombie) process whose process group is ``pgid``."""
    members = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        stat = read_stat(int(entry.name))
        if stat is not None and stat.pgid == pgid and stat.state != "Z":
            members.append(stat)
    return members


def verify(record: RunRecord) -> list[ProcStat]:
    """Return the members to signal, or raise Refused if the group is not provably this run."""
    if record.pgid <= 1 or record.pid <= 1:
        raise Refused(f"refusing pid {record.pid} / pgid {record.pgid}")
    if record.pgid == os.getpgrp():
        raise Refused(f"pgid {record.pgid} is this tool's own process group")
    leader = read_stat(record.pid)
    if leader is not None and leader.state != "Z":
        if leader.starttime != record.starttime:
            raise Refused(f"pid {record.pid} was reused (start time {leader.starttime} != recorded {record.starttime})")
        if leader.pgid != record.pgid:
            raise Refused(f"pid {record.pid} is in group {leader.pgid}, not the recorded {record.pgid}")
    members = group_members(record.pgid)
    older = [m.pid for m in members if m.starttime < record.starttime]
    if older:
        raise Refused(f"group {record.pgid} holds processes older than the run ({older}); the group id was reused")
    return members


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stop-run", description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--pidfile", type=Path, required=True, help="the pidfile the runner wrote for this run")
    parser.add_argument("--signal", choices=sorted(_SIGNALS), default="TERM", help="signal to send (default TERM)")
    parser.add_argument("--grace", type=float, default=30.0, help="seconds to wait for the group to exit (default 30)")
    parser.add_argument("--dry-run", action="store_true", help="verify and list the members; signal nothing")
    args = parser.parse_args(argv)
    if args.grace < 0:
        print("stop-run: --grace must be >= 0", file=sys.stderr)
        return EXIT_REFUSED
    try:
        record = read_pidfile(args.pidfile)
        members = verify(record)
    except Refused as exc:
        print(f"refused: {exc}; nothing was signalled", flush=True)
        return EXIT_REFUSED
    if not members:
        print(f"gone: group {record.pgid} has no live process (already stopped)", flush=True)
        return EXIT_GONE
    listing = " ".join(str(m.pid) for m in members)
    if args.dry_run:
        print(f"dry-run: would send SIG{args.signal} to group {record.pgid} (members {listing})", flush=True)
        return EXIT_GONE
    try:
        os.killpg(record.pgid, _SIGNALS[args.signal])
    except ProcessLookupError:
        print(f"gone: group {record.pgid} exited before the signal", flush=True)
        return EXIT_GONE
    deadline = time.monotonic() + args.grace
    while True:
        survivors = group_members(record.pgid)
        if not survivors:
            print(f"stopped: SIG{args.signal} to group {record.pgid} (members {listing}); all exited", flush=True)
            return EXIT_GONE
        if time.monotonic() >= deadline:
            alive = " ".join(str(m.pid) for m in survivors)
            stronger = "KILL" if args.signal != "INT" else "TERM or KILL"
            deaf = [str(m.pid) for m in survivors if ignores(m.pid, _SIGNALS[args.signal])]
            why = f"; SIG{args.signal} is ignored by {' '.join(deaf)} (SigIgn)" if deaf else ""
            print(
                f"survivors: group {record.pgid} still has {alive} after {args.grace:g}s{why}; re-run with --signal {stronger}", flush=True
            )
            return EXIT_SURVIVORS
        time.sleep(0.2)


if __name__ == "__main__":
    sys.exit(main())
