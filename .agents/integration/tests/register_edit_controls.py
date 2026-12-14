#!/usr/bin/env python3
"""Controls for register_edit.py. Each case writes its own fixture under --work.
  register_edit_controls.py --register-edit PATH --work DIR [--only CASE]
  register_edit_controls.py --list
Exit 0 only when every case run passes."""

import argparse
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

CASES = []
TOOL_CRASH = ("Traceback (most recent call last)", "SyntaxError", "tool error")
BUG_COLUMNS = ("id", "found by / when", "status", "where", "symptom + repro", "disposition")
BUG_HEADER = "| " + " | ".join(BUG_COLUMNS) + " |"
BUG_SEPARATOR = "|---|---|---|---|---|---|"
BUG_OPEN = "| B-47 | review | open | runner | missing result | investigate |"
BUG_CLOSED = "| R1 | review | closed | runner | stale result | fixed |"
BUG_SHORT = "| L-23 | review | open | parser | dropped cell |"
BUG_TINY = "| R2 | review | open |"
BUG_PIPE = "| R3 | review | queued | parser | literal `__required|optional__` | investigate |"
BUG_NEW = "| R4 | review | queued | parser | first or second | investigate |"
BUG_REPAIRED = "| R3 | review | queued | parser | literal __required or optional__ | fixed |"
BUG_ESCAPED = r"| B-47 | review | open | runner | a \| b | investigate |"
BRANCH_HEADER = "| Branch | Tip | Owner | Base | State | Files | Notes |"
BRANCH_ROW = "| tooling/example | 1234567890 | W | line | FLYING | 3 | note |"
BRANCH_REGISTER = (
    "# Branch register\n"
    "## 1. Landing order\n"
    "### 1a. Sequenced approach\n"
    "| # | WP | Branch @ tip | Owner | Behind line | Overlap | Measured | Next |\n"
    "|---|---|---|---|---|---|---|---|\n"
    "| 1 | WP-QW1B2 | fix/x @ abc1234567 | B | 3 | none | MEASURED 10:00 | land |\n"
    "### 1b. Independent\n"
    "| WP | Branch @ tip | Owner | Behind line | Measured | What remains | READY ETA |\n"
    "|---|---|---|---|---|---|---|\n"
    "| WP-B51 (private) | fix/y @ def | A | 0 | m | r | e |\n"
    "## 2. Active and planned branches (local)\r\n"
    f"{BRANCH_HEADER}\r\n"
    "|---|---|---|---|---|---|---|\r\n"
    f"{BRANCH_ROW}\r\n"
)
WP_HEADER = "| WP | State | Notes |"
WP_SEPARATOR = "|:---|---:|:---:|"
WP_FIRST = "| E2 WP-D20 | open | first |"
WP_SECOND = "| F3 WP-D20F | queued | second |"
WP_MULTI = "| E7 WP-QW1B2 + WP-DICT (+ N6 x) | open | combined |"


def case(name):
    def decorate(fn):
        CASES.append((name, fn))
        return fn

    return decorate


def cell_flags(*values):
    return tuple(flag for name, value in zip(BUG_COLUMNS, values, strict=False) for flag in ("--cell", f"{name}={value}"))


def new_bug(key="R4"):
    return cell_flags(key, "review", "queued", "parser", "first or second", "investigate")


def repaired_bug(key="R3", status="queued"):
    return cell_flags(key, "review", status, "parser", "literal __required or optional__", "fixed")


class Fixture:
    def __init__(self, work, name, tool):
        self.dir = work / name
        self.dir.mkdir(parents=True)
        self.file = self.dir / "REGISTER.md"
        self.tool = tool
        self.env = dict(os.environ)
        self.env.pop("REGISTER_EDIT_TEST_HOLD", None)
        self.output = []

    def write(self, text):
        before = text.encode("utf-8") if isinstance(text, str) else text
        self.file.write_bytes(before)
        return before

    def bugs(self, *rows):
        return self.write("\n".join(("# Bugs", "", BUG_HEADER, BUG_SEPARATOR, *rows, "", "End of note", "")))

    def packages(self, *rows):
        return self.write("\n".join(("## Register", WP_HEADER, WP_SEPARATOR, *rows, "")))

    def command(self, operation, *args):
        return [sys.executable, "-I", str(self.tool), operation, "--file", str(self.file), *args]

    def run(self, operation, *args):
        result = subprocess.run(self.command(operation, *args), env=self.env, capture_output=True, encoding="utf-8", timeout=30)
        self.output.append(result.stdout + result.stderr)
        return result

    def start_set(self, key, value, hold=None):
        env = self.env if hold is None else {**self.env, "REGISTER_EDIT_TEST_HOLD": str(hold)}
        return subprocess.Popen(
            self.command("set", "--key", key, "--column", "status", "--value", value),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )

    def collect(self, child):
        out, err = child.communicate(timeout=30)
        self.output.append(out + err)
        return child.returncode

    def updated(self, result, expected, *output):
        same = self.file.read_bytes() == expected
        printed = result.stdout.splitlines() == list(output)
        ok = result.returncode == 0 and same and printed
        return ok, f"exit={result.returncode}, expected file bytes={same}, expected output={printed}"

    def refused(self, before, code, operation, *args, diagnostics=()):
        result = self.run(operation, *args)
        unchanged = self.file.read_bytes() == before
        ok = result.returncode == code and unchanged and all(part in result.stderr for part in diagnostics)
        return ok, f"exit={result.returncode}, unchanged={unchanged}, expected exit {code} and diagnostics {diagnostics!r}"


@case("RE01-set-in-branch-section")
def _(fx):
    before = fx.write(BRANCH_REGISTER.encode() + b"\nEnd of note \xff")
    fx.file.chmod(0o640)
    result = fx.run("set", "--section", "2", "--key", "tooling/example", "--column", "State", "--value", "READY")
    expected = BRANCH_ROW.replace("FLYING", "READY")
    ok, why = fx.updated(result, before.replace(BRANCH_ROW.encode(), expected.encode()), BRANCH_ROW, expected)
    mode = stat.S_IMODE(fx.file.stat().st_mode)
    return ok and mode == 0o640, f"{why}, mode={mode:o}"


@case("RE02-keep-before")
def _(fx):
    empty = BUG_CLOSED.replace(" | fixed |", " |  |")
    before = fx.bugs(BUG_OPEN, empty)
    expected = BUG_OPEN.replace("investigate", "NEW Before: investigate")
    result = fx.run("set", "--key", "B-47", "--column", "disposition", "--value", "NEW", "--keep-before")
    updated = before.replace(BUG_OPEN.encode(), expected.encode())
    ok, why = fx.updated(result, updated, BUG_OPEN, expected)
    if not ok:
        return ok, why
    expected = empty.replace(" |  |", " | NEW |")
    result = fx.run("set", "--key", "R1", "--column", "disposition", "--value", "NEW", "--keep-before")
    return fx.updated(result, updated.replace(empty.encode(), expected.encode()), empty, expected)


@case("RE03-replace-occurrences")
def _(fx):
    row = BUG_OPEN.replace("missing result", "old result is old in aaa")
    before = fx.bugs(row)
    args = ("--key", "B-47", "--column", "symptom + repro")
    for needle, count in (("absent", 0), ("old", 2), ("aa", 2)):
        ok, why = fx.refused(before, 3, "set", *args, "--replace", needle, "--with", "new", diagnostics=(f"found {count}",))
        if not ok:
            return ok, why
    expected = row.replace("result", "output")
    result = fx.run("set", *args, "--replace", "result", "--with", "output")
    updated = before.replace(row.encode(), expected.encode())
    ok, why = fx.updated(result, updated, row, expected)
    if not ok:
        return ok, why
    empty_replacement = expected.replace("output ", "")
    result = fx.run("set", *args, "--replace", "output ", "--with", "")
    return fx.updated(result, updated.replace(expected.encode(), empty_replacement.encode()), expected, empty_replacement)


@case("RE04-named-key-column-and-section")
def _(fx):
    # Both sections have the same key and target column, so choosing the
    # wrong table can succeed while changing the wrong bytes.
    independent = BRANCH_REGISTER.replace("WP-B51 (private)", "WP-QW1B2").replace("What remains", "Next")
    # Put an unrelated table first, before the selected subsection.
    text = independent.replace("## 1. Landing order\n", "## 1. Landing order\n" + WP_HEADER + "\n" + WP_SEPARATOR + "\n")
    before = fx.write(text)
    old = "| 1 | WP-QW1B2 | fix/x @ abc1234567 | B | 3 | none | MEASURED 10:00 | land |"
    new = old.replace(" | land |", " | gate cleared |")
    result = fx.run("set", "--section", "1a", "--key-column", "WP", "--key", "WP-QW1B2", "--column", "Next", "--value", "gate cleared")
    return fx.updated(result, before.replace(old.encode(), new.encode()), old, new)


@case("RE05-token-boundaries-and-decorated-keys")
def _(fx):
    before = fx.packages(WP_FIRST, WP_SECOND, WP_MULTI)
    for key, old in (("WP-D20", WP_FIRST), ("WP-DICT", WP_MULTI)):
        new = old.replace(" | open |", " | done |")
        result = fx.run("set", "--section", "Register", "--key-token", key, "--column", "State", "--value", "done")
        before = before.replace(old.encode(), new.encode())
        ok, why = fx.updated(result, before, old, new)
        if not ok:
            return ok, why
    return True, "both token matches changed exactly the intended rows"


@case("RE06-ambiguous-token")
def _(fx):
    before = fx.packages(WP_FIRST, WP_SECOND, WP_MULTI.replace("WP-DICT", "WP-D20"))
    return fx.refused(
        before, 3, "set", "--key-token", "WP-D20", "--column", "State", "--value", "done", diagnostics=("matching lines 4, 6",)
    )


@case("RE07-table-and-heading-selection")
def _(fx):
    args = ("--key", "B-47", "--column", "status", "--value", "done")
    fixtures = (
        (BRANCH_REGISTER, (), "3 tables: give --section"),
        (BRANCH_REGISTER, ("--section", "missing"), "found 0"),
        (BRANCH_REGISTER, ("--section", "1"), "expected one table, found 0"),
        (BRANCH_REGISTER + "\n## 2. Duplicate\n", ("--section", "2"), "expected one heading, found 2"),
        (
            f"## Register\n{BUG_HEADER}\n{BUG_SEPARATOR}\n{BUG_OPEN}\n\n{BUG_HEADER}\n{BUG_SEPARATOR}\n{BUG_CLOSED}\n",
            ("--section", "Register"),
            "expected one table, found 2",
        ),
    )
    for content, flags, diagnostic in fixtures:
        ok, why = fx.refused(fx.write(content), 3, "set", *flags, *args, diagnostics=(diagnostic,))
        if not ok:
            return ok, why
    return True, "all ambiguous and missing tables or headings were refused"


@case("RE08-unknown-and-repeated-columns")
def _(fx):
    before = fx.bugs(BUG_OPEN)
    ok, why = fx.refused(before, 3, "set", "--key", "B-47", "--column", "missing", "--value", "done", diagnostics=("missing",))
    if not ok:
        return ok, why
    before = fx.write(f"{BUG_HEADER.replace('where', 'status')}\n{BUG_SEPARATOR}\n{BUG_OPEN}\n")
    return fx.refused(
        before, 3, "set", "--key", "B-47", "--column", "status", "--value", "done", diagnostics=("repeated header columns", "status")
    )


@case("RE09-dropped-cell")
def _(fx):
    before = fx.bugs(BUG_OPEN, BUG_SHORT, BUG_TINY, BUG_PIPE)
    for line, key, count in ((6, "L-23", 5), (7, "R2", 3), (8, "R3", 7)):
        ok, why = fx.refused(
            before,
            3,
            "set",
            "--key",
            key,
            "--column",
            "status",
            "--value",
            "done",
            diagnostics=(f"line {line}: key {key}: expected 6 cells, found {count}",),
        )
        if not ok:
            return ok, why
    return True, "all three malformed targets were refused"


@case("RE10-leave-other-bad-rows-alone")
def _(fx):
    short = BUG_SHORT.replace("| L-23 |", "|    L-23  |")
    tiny = BUG_TINY.replace("| review |", "| review|")
    pipe = BUG_PIPE.replace("| parser |", "|  parser   |")
    before = fx.bugs(short, BUG_OPEN, tiny, pipe)
    new = BUG_OPEN.replace("open", "done")
    result = fx.run("set", "--key", "B-47", "--column", "status", "--value", "done")
    return fx.updated(result, before.replace(BUG_OPEN.encode(), new.encode()), BUG_OPEN, new)


@case("RE11-escape-round-trip")
def _(fx):
    # An existing escaped pipe survives an edit to another cell and a --keep-before of its own cell.
    before = fx.bugs(BUG_ESCAPED, BUG_CLOSED)
    first = BUG_ESCAPED.replace(" | open |", " | closed |")
    result = fx.run("set", "--key", "B-47", "--column", "status", "--value", "closed")
    updated = before.replace(BUG_ESCAPED.encode(), first.encode())
    ok, why = fx.updated(result, updated, BUG_ESCAPED, first)
    if not ok:
        return ok, why

    second = first.replace(r" | a \| b |", r" | X Before: a \| b |")
    result = fx.run("set", "--key", "B-47", "--column", "symptom + repro", "--value", "X", "--keep-before")
    ok, why = fx.updated(result, updated.replace(first.encode(), second.encode()), first, second)
    if not ok:
        return ok, why
    row = fx.file.read_text(encoding="utf-8").splitlines()[4]
    parts = [cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", row)[1:-1]]
    return len(parts) == len(BUG_COLUMNS) and parts[4:] == ["X Before: a | b", "investigate"], f"decoded cells={parts!r}"


@case("RE12-invalid-text-and-key-edit")
def _(fx):
    before = fx.bugs(BUG_OPEN)
    target = ("--key", "B-47", "--column", "status")
    invalid_sets = (
        (*target, "--value", "new\nline"),
        (*target, "--value", "new\rline"),
        (*target, "--value", ""),
        (*target, "--replace", "", "--with", "new"),
        (*target, "--replace", "open", "--with", "new\nline"),
        ("--key", "B-47", "--column", "id", "--value", "changed"),
    )
    for flags in invalid_sets:
        ok, why = fx.refused(before, 2, "set", *flags)
        if not ok:
            return ok, why
    for value in ("new\nline", "new\rline"):
        ok, why = fx.refused(before, 2, "add", "--after", "B-47", "--cell", f"id={value}")
        if not ok:
            return ok, why
    return True, "invalid text and an edit to the key column were refused"


@case("RE13-add-directly-after-anchor")
def _(fx):
    before = fx.bugs(BUG_OPEN, BUG_CLOSED).replace((BUG_OPEN + "\n").encode(), (BUG_OPEN + "\r\n").encode())
    fx.write(before)
    result = fx.run("add", "--after", "B-47", *new_bug())
    expected = before.replace((BUG_OPEN + "\r\n").encode(), (BUG_OPEN + "\r\n" + BUG_NEW + "\r\n").encode())
    return fx.updated(result, expected, "after line 5:", BUG_NEW)


@case("RE14-add-refuses-columns-and-duplicate-key")
def _(fx):
    before = fx.bugs(BUG_OPEN, BUG_CLOSED)
    flags = (
        ((), ("missing columns", *BUG_COLUMNS)),
        (new_bug()[:-2], ("missing columns", "disposition")),
        ((*new_bug(), "--cell", "unknown=value"), ("unknown columns", "unknown")),
        ((*new_bug(), "--cell", "status=other"), ("repeated columns", "status")),
        (new_bug(" R1 "), ("duplicate key", "R1")),
    )
    for cells, diagnostics in flags:
        ok, why = fx.refused(before, 3, "add", "--after", "B-47", *cells, diagnostics=diagnostics)
        if not ok:
            return ok, why
    return True, "invalid columns and a duplicate key were refused"


@case("RE15-add-after-malformed-anchor")
def _(fx):
    before = fx.bugs(BUG_SHORT, BUG_OPEN)
    result = fx.run("add", "--after-token", "L-23", *new_bug())
    expected = before.replace(BUG_SHORT.encode(), (BUG_SHORT + "\n" + BUG_NEW).encode())
    ok, why = fx.updated(result, expected, "after line 5:", BUG_NEW)
    if not ok:
        return ok, why
    before = fx.write(f"{BUG_HEADER}\r\n{BUG_SEPARATOR}\r\n{BUG_SHORT}")
    result = fx.run("add", "--after", "L-23", *new_bug())
    return fx.updated(result, before + b"\r\n" + BUG_NEW.encode(), "after line 3:", BUG_NEW)


@case("RE16-rewrite-literal-pipe-row")
def _(fx):
    old = BUG_PIPE.replace(" | parser |", " |   parser   |")
    before = fx.bugs(BUG_OPEN, old, BUG_SHORT)
    result = fx.run("rewrite", "--line", "6", "--key", "R3", *repaired_bug())
    return fx.updated(result, before.replace(old.encode(), BUG_REPAIRED.encode()), old, BUG_REPAIRED)


@case("RE17-rewrite-refusals")
def _(fx):
    before = fx.bugs(BUG_OPEN, BUG_PIPE, BUG_CLOSED)
    flags = (
        (("--line", "6", "--key", "wrong", *repaired_bug("wrong")), ("expected prefix",)),
        (("--line", "3", "--key", "id", *repaired_bug("id")), ("expected a data row",)),
        (("--line", "4", "--key", "R3", *repaired_bug()), ("expected a data row",)),
        (("--line", "99", "--key", "R3", *repaired_bug()), ("expected a data row",)),
        (("--line", "6", "--key", "R3", *repaired_bug()[:-2]), ("missing columns", "disposition")),
        (("--line", "6", "--key", "R3"), ("missing columns", *BUG_COLUMNS)),
        (("--line", "6", "--key", "R3", *repaired_bug("different")), ("first-column key",)),
        (
            ("--line", "6", "--key", "R3", "--key-column", "status", *repaired_bug(status="closed")),
            ("duplicate key", "closed"),
        ),
    )
    for args, diagnostics in flags:
        ok, why = fx.refused(before, 3, "rewrite", *args, diagnostics=diagnostics)
        if not ok:
            return ok, why
    return True, "rewrite refused invalid guards, cells and duplicate keys"


@case("RE18-lock-preserves-both-writers")
def _(fx):
    before = fx.bugs(BUG_OPEN, BUG_CLOSED)
    hold = fx.dir / "hold"
    held = fx.dir / "hold.held"
    first = second = None
    hold.touch()
    try:
        first = fx.start_set("B-47", "first update", hold=hold)
        deadline = time.monotonic() + 10
        while not held.exists():
            if first.poll() is not None:
                return False, f"first writer exited {fx.collect(first)} before reaching the hold"
            if time.monotonic() >= deadline:
                return False, "first writer did not reach the hold within 10 seconds"
            time.sleep(0.05)

        second = fx.start_set("R1", "second update")
        try:
            second.wait(timeout=1)
        except subprocess.TimeoutExpired:
            blocked = True
        else:
            blocked = False

        hold.unlink()
        first_rc, second_rc = fx.collect(first), fx.collect(second)
        expected = before.replace(b" | open |", b" | first update |").replace(b" | closed |", b" | second update |")
        same = fx.file.read_bytes() == expected
        return (
            blocked and first_rc == second_rc == 0 and same,
            f"second writer blocked={blocked}, exits={first_rc}/{second_rc}, both updates={same}",
        )
    finally:
        hold.unlink(missing_ok=True)
        for child in (first, second):
            if child is not None and not child.stdout.closed:
                if child.poll() is None:
                    child.kill()
                fx.collect(child)


@case("RE19-stop-at-blank-line")
def _(fx):
    before = fx.write(f"{BUG_HEADER}\n{BUG_SEPARATOR}\n{BUG_OPEN}\n\n{BUG_CLOSED}\n")
    return fx.refused(before, 3, "set", "--key", "R1", "--column", "status", "--value", "done", diagnostics=("no row with key R1",))


@case("RE20-pipe-in-caller-text")
def _(fx):
    before = fx.bugs(BUG_OPEN, BUG_CLOSED)
    target = ("--key", "B-47", "--column", "status")
    new_row = cell_flags("R4", "review", "queued", "a|b", "first or second", "investigate")
    repaired_row = cell_flags("R1", "review", "closed", "a|b", "stale result", "fixed")
    # Each command is valid apart from the pipe, so exit 2 can only come from the pipe refusal.
    commands = (
        ("set", *target, "--value", "a|b"),
        ("set", *target, "--replace", "a|b", "--with", "x"),
        ("set", *target, "--replace", "open", "--with", "a|b"),
        ("add", "--after", "B-47", *new_row),
        ("rewrite", "--line", "6", "--key", "R1", *repaired_row),
        ("set", "--key", "a|b", "--column", "status", "--value", "x"),
        ("set", "--key-token", "a|b", "--column", "status", "--value", "x"),
        ("add", "--after", "a|b", *new_bug()),
        ("add", "--after-token", "a|b", *new_bug()),
        ("rewrite", "--line", "6", "--key", "a|b", *cell_flags("a|b", "review", "closed", "runner", "stale result", "fixed")),
    )
    for operation, *args in commands:
        ok, why = fx.refused(before, 2, operation, *args, diagnostics=("contain no pipe",))
        if not ok:
            return ok, f"{operation} {args}: {why}"
    return True, f"all {len(commands)} pipe-bearing arguments were refused with exit 2"


@case("RE21-symlink-file-refused")
def _(fx):
    target = fx.dir / "target.md"
    target.write_bytes(f"{BUG_HEADER}\n{BUG_SEPARATOR}\n{BUG_OPEN}\n".encode())
    before = target.read_bytes()
    fx.file.symlink_to(target.name)
    result = fx.run("set", "--key", "B-47", "--column", "status", "--value", "done")
    link = fx.file.is_symlink()
    same = target.read_bytes() == before
    lock = Path(f"{fx.file}.lock").exists()
    ok = result.returncode == 3 and link and same and not lock and "symlink" in result.stderr
    return ok, f"exit={result.returncode}, still a symlink={link}, target unchanged={same}, lock taken={lock}"


@case("RE22-empty-cell-allowed")
def _(fx):
    before = fx.bugs(BUG_OPEN, BUG_PIPE)
    blank = "| R4 | review | queued | parser | first or second |  |"
    result = fx.run("add", "--after", "B-47", *new_bug()[:-1], "disposition=")
    updated = before.replace((BUG_OPEN + "\n").encode(), (BUG_OPEN + "\n" + blank + "\n").encode())
    ok, why = fx.updated(result, updated, "after line 5:", blank)
    if not ok:
        return ok, why
    repaired = BUG_REPAIRED.replace(" | fixed |", " |  |")
    result = fx.run("rewrite", "--line", "7", "--key", "R3", *repaired_bug()[:-1], "disposition=")
    ok, why = fx.updated(result, updated.replace(BUG_PIPE.encode(), repaired.encode()), BUG_PIPE, repaired)
    counts = [len(re.split(r"(?<!\\)\|", row)) - 2 for row in (blank, repaired)]
    return ok and counts == [len(BUG_COLUMNS)] * 2, f"{why}, cell counts={counts}"


@case("RE23-row-without-closing-pipe")
def _(fx):
    # text after the last pipe: a parser that ignored the outer-pipe rule would see six cells and write the row
    before = fx.bugs(BUG_OPEN, "| R5 | review | open | x | y | z | trailing")
    return fx.refused(before, 3, "set", "--key", "R5", "--column", "status", "--value", "done", diagnostics=("no row with key R5",))


@case("RE24-short-separator-is-not-a-table")
def _(fx):
    before = fx.write("| key | value |\n|-|-|\n| k | 1 |\n")
    return fx.refused(before, 3, "set", "--key", "k", "--column", "value", "--value", "2", diagnostics=("0 tables",))


@case("RE25-rewrite-prefix-needs-closing-pipe")
def _(fx):
    # no row is keyed R3, so a prefix without its closing pipe would let rewrite re-key R30 as R3 and write it
    r30 = BUG_OPEN.replace("B-47", "R30")
    before = fx.bugs(BUG_OPEN, r30)
    return fx.refused(before, 3, "rewrite", "--line", "6", "--key", "R3", *repaired_bug(), diagnostics=("expected prefix",))


@case("RE26-no-output-when-replace-fails")
def _(fx):
    fx.bugs(BUG_OPEN, BUG_CLOSED)
    hold = fx.dir / "hold"
    held = fx.dir / "hold.held"
    child = None
    hold.touch()
    try:
        child = fx.start_set("B-47", "done", hold=hold)
        deadline = time.monotonic() + 10
        while not held.exists():
            if child.poll() is not None:
                return False, f"writer exited {child.returncode} before reaching the hold"
            if time.monotonic() >= deadline:
                return False, "writer did not reach the hold within 10 seconds"
            time.sleep(0.05)
        # The final os.replace fails because the register is now a non-empty directory.
        fx.file.unlink()
        fx.file.mkdir()
        (fx.file / "inner").write_text("kept\n")
        hold.unlink()
        out, err = child.communicate(timeout=30)
        fx.output.append(out + err)
        directory = fx.file.is_dir() and (fx.file / "inner").read_text() == "kept\n"
        ok = child.returncode == 3 and out == "" and directory
        return ok, f"exit={child.returncode}, stdout={out!r}, directory kept={directory}"
    finally:
        hold.unlink(missing_ok=True)
        if child is not None and not child.stdout.closed:
            if child.poll() is None:
                child.kill()
            fx.collect(child)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--register-edit", type=Path)
    parser.add_argument("--work", type=Path)
    parser.add_argument("--only")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    if args.list:
        for name, _fn in CASES:
            print(name)
        return 0
    if not (args.register_edit and args.work):
        parser.error("--register-edit and --work are required unless --list")

    work, tool = args.work.resolve(), args.register_edit.resolve()
    results = []
    for name, fn in CASES:
        if args.only and args.only != name:
            continue
        fx = None
        try:
            fx = Fixture(work, name, tool)
            ok, why = fn(fx)
        except Exception as exc:
            ok, why = False, f"harness error {exc!r}"
        results.append(ok)
        print(f"{'PASS' if ok else 'FAIL'} {name}: {why}")
        if not ok and fx is not None:
            output = "\n".join(fx.output)
            crashed = [marker for marker in TOOL_CRASH if marker in output]
            if crashed:
                print(f"   tool crashed: {crashed} in the whole output of this case's runs")
            print("   output:", output[-600:].replace("\n", "\n   "))
    passed = sum(results)
    print(f"\n{passed}/{len(results)} PASS")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
