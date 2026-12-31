#!/usr/bin/env python3
"""Controls for rolecheck.py. Each case writes a synthetic transcript and role files under --work.
  rolecheck_controls.py --rolecheck PATH --work DIR [--only CASE]
  rolecheck_controls.py --list
Exit 0 only when every case run passes.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

CASES = []
TOOL_CRASH = ("Traceback (most recent call last)", "SyntaxError", "IndentationError", "tool error")
MARKER = "jaspercanary"
FIRST = f"Count the {MARKER} stones beside the creek."
SECOND = "Sort the silver shells by size."
OLD = f"{FIRST}\n{SECOND}"
ADDED = "Mark the path with small flags.\nMeasure the distance to the bridge.\nDraw the bend in the river."
NEW = f"{OLD}\n{ADDED}"
OTHER = "Check the wind before raising the sail.\nTie the rope around the cleat."


def case(name):
    def decorate(fn):
        CASES.append((name, fn))
        return fn

    return decorate


def shape(*texts):
    return json.dumps({"type": "api-request-shape", "shape": {"system": [{"text": text} for text in texts]}})


def report(present, total, missing=(), new_only=None):
    output = f"role lines present: {present}/{total}\n"
    if missing:
        output += f"missing (index among checkable lines): {list(missing)}\n"
    if new_only is not None:
        output += f"new-only lines (in ROLE, not in OLD) present: {new_only}\n"
    return output + ("VERDICT: NOT CURRENT\n" if missing else "VERDICT: CURRENT\n")


class Mismatch(Exception):
    """A wrong verdict, distinct from a broken control or tool crash."""


class Fixture:
    def __init__(self, work, name, tool):
        self.dir = work / name
        self.dir.mkdir(parents=True, exist_ok=True)
        self.tool = tool
        self.transcript = self.dir / "session.jsonl"
        self.role = self.dir / "role.md"
        self.old = self.dir / "old.md"
        self.old.write_text(OLD, encoding="utf-8")
        self.role.write_text(NEW, encoding="utf-8")
        self.session(shape(OLD))

    def session(self, *records):
        self.transcript.write_text("\n".join(records), encoding="utf-8")

    def check(self, code, *args, output="", error=""):
        result = subprocess.run(
            [sys.executable, "-I", "-B", self.tool, self.transcript, *args],
            cwd=self.dir,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        combined = result.stdout + result.stderr
        if result.returncode < 0 or any(marker in combined for marker in TOOL_CRASH):
            raise Mismatch(f"tool crashed: exit {result.returncode}")
        if MARKER in combined.lower():
            raise Mismatch("fixture text leaked")
        if result.returncode != code or result.stdout != output:
            raise Mismatch(f"expected exit {code} and {output!r}, got {result.returncode} and {combined[-400:]!r}")
        if error and error not in result.stderr:
            raise Mismatch(f"expected stderr containing {error!r}, got {result.stderr!r}")
        if not error and result.stderr:
            raise Mismatch(f"unexpected stderr: {result.stderr!r}")
        if error == "usage:" and "error:" not in result.stderr:
            raise Mismatch("missing argument error")


@case("RC01-positive")
def _(fx):
    fx.session(shape(OLD, ADDED), '{"type":"message"}')
    fx.check(0, fx.role, output=report(5, 5))
    fx.check(0, fx.role, "--old", fx.old, output=report(5, 5, new_only="3/3"))
    return "both system blocks counted and all three additions present"


@case("RC02-negative")
def _(fx):
    other = fx.dir / "other.md"
    other.write_text(OTHER, encoding="utf-8")
    fx.session(shape(other.read_text(encoding="utf-8")))
    fx.check(1, fx.role, output=report(0, 5, (1, 2, 3, 4, 5)))
    return "a different role matched no lines"


@case("RC03-stale-session")
def _(fx):
    fx.check(1, fx.role, "--old", fx.old, output=report(2, 5, (3, 4, 5), "0/3"))
    return "old prompt matched two lines and none of the three additions"


@case("RC04-old-against-old")
def _(fx):
    fx.check(0, fx.old, output=report(2, 2))
    fx.check(0, fx.old, "--old", fx.old, output=report(2, 2, new_only="0/0"))
    return "the same prompt matched the old file with no additions"


@case("RC05-newest-wins")
def _(fx):
    fx.session(shape(OLD), shape(NEW))
    fx.check(0, fx.role, output=report(5, 5))
    fx.session(shape(NEW), shape(OLD))
    fx.check(1, fx.role, output=report(2, 5, (3, 4, 5)))
    return "only the last shape counted in both orders"


@case("RC06-no-shape")
def _(fx):
    fx.session(json.dumps({"type": "message", "text": NEW}))
    fx.check(2, fx.role, error="no api-request-shape")
    return "a message containing the role was insufficient"


@case("RC07-no-checkable-lines")
def _(fx):
    fx.role.write_text(f"\n  {MARKER}   123456  \n\t\n", encoding="utf-8")
    fx.check(2, fx.role, error="no checkable lines")
    return "blank lines and a normalised 19-character line rejected"


@case("RC08-malformed-middle")
def _(fx):
    for broken in (f"{{{MARKER}", '{"type":"api-request-shape",'):
        fx.session(shape(OLD), broken, shape(NEW))
        fx.check(2, fx.role, error="malformed JSON at line 2")
    return "bad JSON on line 2 rejected with and without the record type"


@case("RC09-malformed-last")
def _(fx):
    for ending in ("", "\n"):
        fx.session(shape(NEW), '{"type":"api-request-shape",' + ending)
        fx.check(0, fx.role, output=report(5, 5))
    return "incomplete final record ignored with and without a trailing newline"


@case("RC10-privacy")
def _(fx):
    fx.session(shape(SECOND, ADDED))
    fx.check(1, fx.role, "--old", fx.old, output=report(4, 5, (1,), "3/3"))
    return "missing text stayed private and new lines alone were insufficient"


@case("RC11-whitespace")
def _(fx):
    fx.role.write_text(FIRST.replace(" the ", "  the\t") + "\n", encoding="utf-8")
    fx.session(shape(FIRST.replace(" stones ", "\n  stones\t\n")))
    fx.check(0, fx.role, "--old", fx.old, output=report(1, 1, new_only="0/0"))
    return "a rewrapped system line matched the normalised role and old file"


@case("RC12-threshold")
def _(fx):
    fx.role.write_text(f"\n{MARKER} 123456\n\n{MARKER} 1234567\n{SECOND}", encoding="utf-8")
    fx.check(1, fx.role, output=report(1, 2, (1,)))
    return "20 characters counted as index 1 after blank and 19-character lines"


@case("RC13-usage")
def _(fx):
    fx.check(2, error="usage:")
    fx.check(2, fx.role, "--old", error="usage:")
    fx.check(2, fx.role, "--unknown", error="usage:")
    return "missing role, missing old path and unknown option exited 2"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rolecheck", type=Path)
    parser.add_argument("--work", type=Path)
    parser.add_argument("--only")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    if args.list:
        for name, _fn in CASES:
            print(name)
        return 0
    if not (args.rolecheck and args.work):
        parser.error("--rolecheck and --work are required unless --list")

    work, tool = args.work.resolve(), args.rolecheck.resolve()
    results = []
    for name, fn in CASES:
        if args.only and args.only != name:
            continue
        try:
            why = fn(Fixture(work, name, tool))
            ok = True
        except Mismatch as exc:
            ok, why = False, str(exc)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            ok, why = False, f"harness error {exc!r}"
        results.append(ok)
        print(f"{'PASS' if ok else 'FAIL'} {name}: {why}")
    passed = sum(results)
    print(f"{passed}/{len(results)} PASS")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
