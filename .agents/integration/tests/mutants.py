#!/usr/bin/env python3
"""Mutants of verbatim_scan.py, each with a control case.
  mutants.py --verbatim-scan PATH --work DIR [--only MUTANT]
  mutants.py --list
A mutant whose anchor is not found exactly once counts as NOT killed (BAD-MUTANT), and so does a kill where the tool
crashed (KILLED-BY-CRASH): only a wrong answer is a kill. A crash is read from the harness's "tool crashed:" line,
which the harness takes from the WHOLE output of every run in the case (a Python traceback, a compile error or the
tool's crash-handler line), never from the printed tail; a harness error is a crash too. Exit 0 only when every
mutant run is killed."""

import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CRASH = ("tool crashed:", "harness error")  # printed by the control harnesses; see the module docstring

# (name, control case in verbatim_scan_controls.py, anchor in verbatim_scan.py, replacement)
VERBATIM_SCAN_MUT = [
    (
        "VSM01 headers counted as quotes",
        "VS03-header-is-not-a-quote",
        'if line.startswith("## ")',
        "if False",
    ),
    (
        "VSM02 log windows reset at line breaks",
        "VS05-wrapped-log",
        "for key, start in windows(block, n):",
        "for key, start in (pair for row in block for pair in windows([row], n)):",
    ),
    (
        "VSM03 case folding dropped",
        "VS06-normalisation",
        "line.lower().translate(APOSTROPHES)",
        "line.translate(APOSTROPHES)",
    ),
    (
        "VSM04 apostrophes left unfolded",
        "VS06-normalisation",
        "line.lower().translate(APOSTROPHES)",
        "line.lower()",
    ),
    (
        "VSM05 fail threshold one word too low",
        "VS07-tiers",
        "type=int, default=10",
        "type=int, default=9",
    ),
    (
        "VSM06 working copy read in place of the committed blob",
        "VS08-revision",
        "data = read_blob(batch, oid, size)",
        "data = (Path(repo) / path).read_bytes()",
    ),
    (
        "VSM07 one run per window",
        "VS09-merge-windows",
        "active.length += 1",
        "yield active\n            active = Run(line, n, source)",
    ),
    (
        "VSM08 missing log passes",
        "VS10-fail-closed",
        "    args = parser.parse_args()",
        "    args = parser.parse_args()\n    if not args.log.exists():\n        return 0",
    ),
    (
        "VSM09 empty log passes",
        "VS10-fail-closed",
        'raise ScanError("no body lines in quote log")',
        "return {}, 0, {}, 0",
    ),
    (
        "VSM10 matches exit cleanly",
        "VS01-planted-quote",
        "return 1 if failures else 0",
        "return 0",
    ),
    (
        "VSM11 matching words echoed",
        "VS11-no-leak",
        "elif active is None:",
        'elif active is None:\n            print(*key, end=" ", file=sys.stderr)',
    ),
    (
        "VSM12 binary blobs scanned",
        "VS12-binary",
        r'if b"\0" in data[:8000]:',
        "if False:",
    ),
    (
        "VSM13 earlier file date suppresses a match",
        "VS13-informational-dates",
        "output.append((tier, report(repo, commit, path, run)))",
        (
            "if author_date(repo, commit, path, run.line) >= run.source.date[:10]:\n"
            "                    output.append((tier, report(repo, commit, path, run)))"
        ),
    ),
    (
        "VSM14 an excluded path loses every entry",
        "VS14-path-exclusion",
        "if s.header not in excluded",
        "if not excluded",
    ),
    (
        "VSM15 non-header exclusion accepted",
        "VS15-invalid-exclusions",
        "if entry not in headers:",
        'if entry not in headers and target == "*":',
    ),
    (
        "VSM16 blank lines join adjacent log blocks",
        "VS05-wrapped-log",
        "if number in headers or not line.strip():",
        "if number in headers or number == len(lines):",
    ),
    (
        "VSM17 unquoted body lines dropped",
        "VS05b-other-body-lines",
        "        total += 1",
        '        if not line.startswith("> "):\n            continue\n        total += 1',
    ),
    (
        "VSM18 file windows reset at line breaks",
        "VS04-wrapped-file",
        "for key, line in windows(lines, n):",
        "for key, line in (pair for row in lines for pair in windows([row], n)):",
    ),
    (
        "VSM19 duplicate pairs ignored",
        "VS15-invalid-exclusions",
        "if entry in entries:",
        "if False:",
    ),
    (
        "VSM20 batch exit status ignored",
        "VS18-git-failures",
        "if batch.stdout.read(1) or batch.wait():",
        "if batch.stdout.read(1):",
    ),
    (
        "VSM21 failing blame trusted",
        "VS18-git-failures",
        "if result.returncode:",
        'if result.returncode and args[0] != "blame":',
    ),
    (
        "VSM22 four-word warning threshold accepted",
        "VS07-tiers",
        "if warn < 5 or warn > fail:",
        "if warn < 4 or warn > fail:",
    ),
    (
        "VSM23 malformed exclusions ignored",
        "VS15-invalid-exclusions",
        'raise ScanError(f"malformed exclusion at line {number}")',
        "continue",
    ),
    (
        "VSM24 binary check extends past byte 8000",
        "VS17-tree-entries",
        "data[:8000]",
        "data[:8001]",
    ),
    (
        "VSM25 named exclusions applied to every path",
        "VS14-path-exclusion",
        "blocked = global_entries | excluded.get(path, set())",
        "blocked = set().union(*excluded.values())",
    ),
    (
        "VSM26 shared window lost when the first source is excluded",
        "VS14b-shared-window",
        "for s in sources if s.header not in excluded",
        "for s in sources[:1] if s.header not in excluded",
    ),
    (
        "VSM27 global exclusion ignored",
        "VS14c-global-exclusion",
        "blocked = global_entries | excluded.get(path, set())",
        "blocked = excluded.get(path, set())",
    ),
    (
        "VSM28 global exclusion accepted without a reason",
        "VS15b-invalid-global-exclusions",
        'if target == "*" and not reason.strip():',
        "if False:",
    ),
    (
        "VSM29 global exclusion accepted for a non-header",
        "VS15b-invalid-global-exclusions",
        "if entry not in headers:",
        'if entry not in headers and target != "*":',
    ),
    (
        "VSM30 tier decided by window count",
        "VS07-tiers",
        "run.length >= fail",
        "run.length - warn + 1 >= fail",
    ),
    (
        "VSM31 unknown exclusion path accepted",
        "VS15-invalid-exclusions",
        'if excluded.keys() - {"*"} - blobs.keys():',
        "if False:",
    ),
    (
        "VSM32 warning threshold above fail accepted",
        "VS07-tiers",
        "if warn < 5 or warn > fail:",
        "if warn < 5:",
    ),
    (
        "VSM33 warning alone exits one",
        "VS07-tiers",
        "return 1 if failures else 0",
        "return 1 if output else 0",
    ),
    (
        "VSM34 warning threshold one word too low",
        "VS07-tiers",
        "type=int, default=7",
        "type=int, default=6",
    ),
]


def run_one(name, case, anchor, repl, src, suffix, harness, tool_flag, other, work):
    """Mutate one copy of the tool, run its one control case, and report KILLED / SURVIVED / BAD-MUTANT."""
    tag = name.split()[0]
    n = src.count(anchor)
    if n != 1:
        return f"BAD-MUTANT {name}: pattern found {n} times", False
    mp = os.path.join(work, f"mut-{tag}{suffix}")
    with open(mp, "w") as f:
        f.write(src.replace(anchor, repl))
    cmd = [sys.executable, "-I", os.path.join(HERE, harness), tool_flag, mp, *other]
    r = subprocess.run([*cmd, "--work", os.path.join(work, f"w-{tag}"), "--only", case], capture_output=True, text=True)
    out = r.stdout + r.stderr
    if r.returncode == 0 or f"FAIL {case}" not in r.stdout:
        return f"SURVIVED {name} -> {case}", False
    crash = [c for c in CRASH if c in out]
    if crash:
        return f"KILLED-BY-CRASH {name} -> {case}: {crash} (a crash is not a wrong answer)", False
    return f"KILLED {name} -> {case}", True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--verbatim-scan")
    ap.add_argument("--work")
    ap.add_argument("--only", default=None)
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        for m in VERBATIM_SCAN_MUT:
            print(m[0].split()[0])
        return 0
    if not a.verbatim_scan or not a.work:
        ap.error("--verbatim-scan and --work are required unless --list")
    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    with open(a.verbatim_scan) as f:
        src = f.read()
    red = total = 0
    for name, case, anchor, repl in VERBATIM_SCAN_MUT:
        if a.only and a.only != name.split()[0]:
            continue
        total += 1
        line, killed = run_one(name, case, anchor, repl, src, ".py", "verbatim_scan_controls.py", "--verbatim-scan", [], work)
        red += killed
        print(line)
    print(f"{red}/{total} mutants killed")
    return 0 if total and red == total else 1


if __name__ == "__main__":
    sys.exit(main())
