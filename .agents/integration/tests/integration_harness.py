"""Shared by the pytest wrappers: run a control harness or the mutants in a subprocess and check every verdict line.

The expected names come from the harness's own --list, never from a literal, so a case or mutant that errors, is
skipped, or is listed but not run fails the test as surely as one that fails. One deleted from the file is not
detected: --list reads the same file."""

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(HERE)
SCHEDULER = os.path.join(TOOLS, "scheduler.py")
DRIFT = os.path.join(TOOLS, "branch-drift.sh")
CHECKINS = os.path.join(TOOLS, "checkins.py")
REGISTER_EDIT = os.path.join(TOOLS, "register_edit.py")
VERBATIM_SCAN = os.path.join(TOOLS, "verbatim_scan.py")
ROLECHECK = os.path.join(TOOLS, "rolecheck.py")
VERDICTS = ("PASS", "FAIL", "KILLED", "SURVIVED", "BAD-MUTANT", "KILLED-BY-CRASH")


def _run(script, *args):
    return subprocess.run([sys.executable, "-I", os.path.join(HERE, script), *args], capture_output=True, text=True, check=False)


def check(script, tool_args, select_args, tmp_path, ok_word):
    """Run script with tool_args and select_args; every name its --list (with select_args) defines must report ok_word,
    and the script must exit 0."""
    listed = _run(script, *select_args, "--list")
    assert listed.returncode == 0, listed.stderr
    defined = listed.stdout.split()
    assert defined, f"{script} --list printed no names"
    r = _run(script, *tool_args, *select_args, "--work", str(tmp_path / "work"))
    seen = {}
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) > 1 and parts[0] in VERDICTS:
            seen[parts[1].rstrip(":")] = parts[0]
    wrong = {n: v for n, v in seen.items() if v != ok_word}
    not_run = sorted(set(defined) - set(seen))
    detail = r.stdout[-6000:] + r.stderr[-2000:]
    assert r.returncode == 0, f"{script} exit {r.returncode}\n{detail}"
    assert not wrong, f"not {ok_word}: {wrong}\n{detail}"
    assert not not_run, f"defined but not run ({len(not_run)} of {len(defined)}): {not_run}\n{detail}"
