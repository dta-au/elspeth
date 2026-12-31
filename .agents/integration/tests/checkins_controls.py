#!/usr/bin/env python3
"""Controls for checkins.py. Each case writes its own fixture under --work.
  checkins_controls.py --checkins PATH --work DIR [--only CASE]
  checkins_controls.py --list
Exit 0 only when every case run passes."""

import argparse
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

CASES = []
TOOL_CRASH = ("Traceback (most recent call last)", "SyntaxError", "tool error")
HEADER = "| agent | working on (WP and step) | registered at | next check-in by | last check-in |"
SEPARATOR = "|---|---|---|---|---|"
PAST = "2026-12-01 09:40 AEDT"
FUTURE = "2026-12-01 10:20 AEDT"
FIXED_NOW = "2026-12-01T10:00"
STAMP = r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} UTC"
OFFLINE_REASON = "maintenance (scheduled)"


def case(name):
    def decorate(fn):
        CASES.append((name, fn))
        return fn

    return decorate


def row(agent, due=FUTURE):
    return f"| {agent} | current work | 2026-12-01 09:00 AEDT | {due} | 2026-12-01 09:10 AEDT |"


def cells(line):
    return [cell.strip() for cell in line.strip()[1:-1].split("|")]


def parse_stamp(value):
    if not re.fullmatch(STAMP, value):
        return None
    return datetime.fromisoformat(value.removesuffix(" UTC")).replace(tzinfo=UTC)


class Fixture:
    def __init__(self, work, name, tool):
        self.dir = work / name
        self.dir.mkdir(parents=True)
        self.file = self.dir / "CHECKINS.md"
        self.lock = self.dir / "CHECKINS.md.lock"
        self.tool = tool
        self.env = {**os.environ, "TZ": "UTC"}
        self.env.pop("CHECKINS_TEST_HOLD", None)
        self.output = []

    def write(self, *rows, header=HEADER):
        text = "\n".join(("# Check-ins", "", header, SEPARATOR, *rows, "", "End of note", ""))
        before = text.encode("utf-8")
        self.file.write_bytes(before)
        return before

    def command(self, command, *args):
        return [sys.executable, "-I", str(self.tool), command, "--file", str(self.file), *args]

    def run(self, command, *args):
        result = subprocess.run(self.command(command, *args), env=self.env, capture_output=True, encoding="utf-8", timeout=30)
        self.output.append(result.stdout + result.stderr)
        return result

    def start_set(self, agent, doing, hold=None):
        env = self.env if hold is None else {**self.env, "CHECKINS_TEST_HOLD": str(hold)}
        return subprocess.Popen(
            self.command("set", "--agent", agent, "--doing", doing),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )

    def collect(self, child):
        out, err = child.communicate(timeout=30)
        self.output.append(out + err)
        return child.returncode


@case("C01-set-three-cells-and-clock")
def _(fx):
    original = "|   2026-12-01 09:10 AEDT  | B |   old work  |  2026-12-01 10:20 AEDT|  2026-12-01 09:00 AEDT |"
    before = [
        "# Check-ins\r\n",
        "\r\n",
        "| last check-in | agent | working on (WP and step) | next check-in by | registered at |\r\n",
        SEPARATOR + "\r\n",
        "| 2026-12-01 09:10 AEDT | A |   original work  | 2026-12-01 10:20 AEDT | 2026-12-01 09:00 AEDT |\r\n",
        original + "\r\n",
        "| 2026-12-01 09:10 AEDT | C | other work | 2026-12-01 10:20 AEDT | 2026-12-01 09:00 AEDT |\n",
        "\n",
        "End of note — no final newline",
    ]
    fx.file.write_bytes("".join(before).encode("utf-8"))
    result = fx.run("set", "--agent", "B", "--doing", "new work", "--every", "47")
    after = fx.file.read_bytes().decode("utf-8").splitlines(keepends=True)
    if result.returncode != 0 or len(after) != len(before) or len(cells(after[5])) != 5:
        return False, f"exit={result.returncode}, expected an updated row with five cells"
    last, agent, doing, next_due, registered = cells(after[5])
    last_time, next_time = parse_stamp(last), parse_stamp(next_due)
    expected = f"| {last} | B | new work | {next_due} | 2026-12-01 09:00 AEDT |"
    ok = (agent, doing, registered) == ("B", "new work", "2026-12-01 09:00 AEDT")
    ok = ok and after == [*before[:5], expected + "\r\n", *before[6:]]
    ok = ok and result.stdout.splitlines() == [original, expected]
    ok = ok and last_time is not None and abs(datetime.now(UTC) - last_time) <= timedelta(minutes=2)
    ok = ok and next_time is not None and next_time - last_time == timedelta(minutes=47)
    return ok, f"checked row bytes and clock: last={last!r}, next={next_due!r}"


def rejected_set(fx, before, code, *diagnostics, agent="A", flags=("--doing", "new work")):
    result = fx.run("set", "--agent", agent, *flags)
    unchanged = fx.file.read_bytes() == before
    ok = result.returncode == code and unchanged and all(part in result.stderr for part in diagnostics)
    return ok, f"exit={result.returncode}, unchanged={unchanged}, expected exit {code} and diagnostics {diagnostics!r}"


@case("C02-wrong-column-refused")
def _(fx):
    before = fx.write(row("A"), header=HEADER.replace("last check-in", "last checkin"))
    return rejected_set(fx, before, 3, "line 3:", "last check-in")


@case("C03-dropped-cell-refused")
def _(fx):
    short_row = "| B | current work | 2026-12-01 09:00 AEDT | 2026-12-01 10:20 AEDT |"
    before = fx.write(row("A"), short_row)
    return rejected_set(fx, before, 3, "line 6:", "5 cells")


@case("C04-unknown-agent-refused")
def _(fx):
    return rejected_set(fx, fx.write(row("A")), 3, "line 3:", "'a'", agent="a")


@case("C05-duplicate-agent-refused")
def _(fx):
    return rejected_set(fx, fx.write(row("A"), row("A", PAST)), 3, "line 6:", "duplicate agent 'A'")


@case("C06-pipe-in-doing-refused")
def _(fx):
    return rejected_set(fx, fx.write(row("A")), 2, flags=("--doing", "one | two"))


@case("C07-line-break-in-doing-refused")
def _(fx):
    before = fx.write(row("A"))
    for value in ("one\ntwo", "one\rtwo", ""):
        ok, why = rejected_set(fx, before, 2, flags=("--doing", value))
        if not ok:
            return False, f"{value!r}: {why}"
    return True, "newline, carriage return and empty work text each refused"


@case("C08-set-refuses-time-flags")
def _(fx):
    before = fx.write(row("A"))
    for flag in ("--last-check-in", "--now"):
        ok, why = rejected_set(fx, before, 2, flag, flags=("--doing", "new work", flag, FIXED_NOW))
        if not ok:
            return False, f"{flag}: {why}"
    return True, "both time flags refused"


@case("C09-stood-down-keeps-working-on")
def _(fx):
    fx.write(row("A"))
    result = fx.run("set", "--agent", "A", "--stood-down", "the lead's word")
    updated = cells(fx.file.read_text(encoding="utf-8").splitlines()[4])
    if result.returncode != 0 or len(updated) != 5:
        return False, f"exit={result.returncode}, row={updated!r}"
    agent, doing, registered, next_due, last = updated
    stamp = parse_stamp(last)
    ok = (agent, doing, registered) == ("A", "current work", "2026-12-01 09:00 AEDT")
    ok = ok and stamp is not None and abs(datetime.now(UTC) - stamp) <= timedelta(minutes=2)
    ok = ok and next_due == f"STOOD DOWN {last} (the lead's word)"
    return ok, f"next={next_due!r}, last={last!r}, work={doing!r}"


@case("C10-lock-preserves-both-writers")
def _(fx):
    fx.write(row("A"), row("B"))
    hold = fx.dir / "hold"
    held = fx.dir / "hold.held"
    first = second = None
    hold.touch()
    try:
        first = fx.start_set("A", "first update", hold=hold)
        deadline = time.monotonic() + 10
        while not held.exists():
            if first.poll() is not None:
                return False, f"first writer exited {fx.collect(first)} before reaching the hold"
            if time.monotonic() >= deadline:
                return False, "first writer did not reach the hold within 10 seconds"
            time.sleep(0.05)

        second = fx.start_set("B", "second update")
        try:
            second.wait(timeout=1)
        except subprocess.TimeoutExpired:
            blocked = True
        else:
            blocked = False

        hold.unlink()
        first_rc, second_rc = fx.collect(first), fx.collect(second)
        final = [cells(line)[:2] for line in fx.file.read_text(encoding="utf-8").splitlines()[4:6]]
        ok = blocked and first_rc == second_rc == 0 and final == [["A", "first update"], ["B", "second update"]]
        return ok, f"second writer blocked={blocked}, exits={first_rc}/{second_rc}, final rows={final!r}"
    finally:
        hold.unlink(missing_ok=True)
        for child in (first, second):
            if child is not None and not child.stdout.closed:
                if child.poll() is None:
                    child.kill()
                fx.collect(child)


@case("C11-overdue-future-and-stood-down")
def _(fx):
    fx.write(row("A", PAST), row("B"), row("C", f"STOOD DOWN {PAST} (the lead's word)"))
    result = fx.run("overdue", "--now", FIXED_NOW)
    expected = [
        f"OVERDUE A: next check-in by {PAST} (20 min late)",
        "1 overdue, 0 unreadable, 1 stood down, 0 offline, of 3 rows",
    ]
    return result.returncode == 1 and result.stdout.splitlines() == expected, f"exit={result.returncode}, output={result.stdout!r}"


@case("C12-no-overdue-rows")
def _(fx):
    fx.write(row("A"), row("B"))
    result = fx.run("overdue", "--now", FIXED_NOW)
    ok = result.returncode == 0 and result.stdout.splitlines() == ["0 overdue, 0 unreadable, 0 stood down, 0 offline, of 2 rows"]
    return ok, f"exit={result.returncode}, output={result.stdout!r}"


@case("C13-unreadable-deadline")
def _(fx):
    fx.write(row("A", "soon"))
    result = fx.run("overdue", "--now", FIXED_NOW)
    expected = ["UNREADABLE A: soon", "0 overdue, 1 unreadable, 0 stood down, 0 offline, of 1 rows"]
    ok = result.returncode == 3 and result.stdout.splitlines() == expected
    return ok, f"exit={result.returncode}, output={result.stdout!r}"


@case("C15-note-after-the-deadline-is-read")
def _(fx):
    fx.write(row("A", f"{PAST} (sweep at 09:30)"), row("B", f"{FUTURE} (after the run)"), row("C", f"about {PAST}"))
    result = fx.run("overdue", "--now", FIXED_NOW)
    expected = [
        f"OVERDUE A: next check-in by {PAST} (sweep at 09:30) (20 min late)",
        f"UNREADABLE C: about {PAST}",
        "1 overdue, 1 unreadable, 0 stood down, 0 offline, of 3 rows",
    ]
    ok = result.returncode == 3 and result.stdout.splitlines() == expected
    return ok, f"exit={result.returncode}, output={result.stdout!r}"


@case("C14-overdue-is-read-only")
def _(fx):
    before = fx.write(row("A", PAST))
    mtime = fx.file.stat().st_mtime_ns
    result = fx.run("overdue", "--now", FIXED_NOW)
    unchanged = fx.file.read_bytes() == before and fx.file.stat().st_mtime_ns == mtime
    locked = fx.lock.exists()
    return result.returncode == 1 and unchanged and not locked, f"exit={result.returncode}, unchanged={unchanged}, lock exists={locked}"


def set_offline(fx, until="2h"):
    return fx.run("set", "--agent", "A", "--offline", until, "--reason", OFFLINE_REASON)


def offline_stamp(value):
    prefix, suffix = "OFFLINE until ", f" ({OFFLINE_REASON})"
    if value.startswith(prefix) and value.endswith(suffix):
        return parse_stamp(value[len(prefix) : -len(suffix)])
    return None


@case("C16-offline-before-until")
def _(fx):
    original = row("A")
    fx.write(original)
    setting = set_offline(fx)
    updated = fx.file.read_text(encoding="utf-8").splitlines()[4]
    _, _, _, deadline, last = cells(updated)
    stamp = parse_stamp(last)
    if setting.returncode != 0 or stamp is None or abs(datetime.now(UTC) - stamp) > timedelta(minutes=2):
        return False, f"set exit={setting.returncode}, last={last!r}"
    until = offline_stamp(deadline)
    # Validation and the locked write can land on opposite sides of a minute boundary.
    if until is None or not timedelta(minutes=119) <= until - stamp <= timedelta(hours=2):
        return False, f"expected a two-hour declaration, last={last!r}, deadline={deadline!r}"
    expected = f"| A | current work | 2026-12-01 09:00 AEDT | {deadline} | {last} |"
    if updated != expected or setting.stdout.splitlines() != [original, expected]:
        return False, f"expected matching old and new rows, row={updated!r}"

    result = fx.run("overdue", "--now", (until - timedelta(hours=1)).isoformat())
    ok = result.returncode == 0 and result.stdout.splitlines() == ["0 overdue, 0 unreadable, 0 stood down, 1 offline, of 1 rows"]
    return ok, f"exit={result.returncode}, output={result.stdout!r}"


@case("C17-offline-at-and-after-until")
def _(fx):
    fx.write(row("A"))
    setting = set_offline(fx)
    deadline = cells(fx.file.read_text(encoding="utf-8").splitlines()[4])[3]
    until = offline_stamp(deadline)
    if setting.returncode != 0 or until is None:
        return False, f"set exit={setting.returncode}, deadline={deadline!r}"
    for minutes_late in (60, 0):
        result = fx.run("overdue", "--now", (until + timedelta(minutes=minutes_late)).isoformat())
        expected = [
            f"OVERDUE A: next check-in by {deadline} ({minutes_late} min late)",
            "1 overdue, 0 unreadable, 0 stood down, 0 offline, of 1 rows",
        ]
        if result.returncode != 1 or result.stdout.splitlines() != expected:
            return False, f"{minutes_late} min after expiry: exit={result.returncode}, output={result.stdout!r}"
    return True, "the offline row is overdue both at and after expiry"


@case("C18-invalid-offline-until-refused")
def _(fx):
    before = fx.write(row("A"))
    past = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    for until in ("abc", "0m", "25h", past):
        ok, why = rejected_set(fx, before, 2, "--offline UNTIL", flags=("--offline", until, "--reason", OFFLINE_REASON))
        if not ok or fx.lock.exists():
            return False, f"{until!r}: {why}, lock exists={fx.lock.exists()}"
    return True, "each invalid time was refused before locking and left the table byte-identical"


@case("C19-offline-reason-pairing")
def _(fx):
    before = fx.write(row("A"))
    cases = (
        (("--offline", "2h"), "--offline requires --reason"),
        (("--reason", OFFLINE_REASON), "--reason is only allowed with --offline"),
        (("--doing", "new work", "--reason", OFFLINE_REASON), "--reason is only allowed with --offline"),
        (("--stood-down", "paused", "--reason", OFFLINE_REASON), "--reason is only allowed with --offline"),
    )
    for flags, diagnostic in cases:
        ok, why = rejected_set(fx, before, 2, diagnostic, flags=flags)
        if not ok:
            return False, f"{flags!r}: {why}"
    return True, "--offline and --reason must be provided together"


@case("C20-delimiters-in-offline-reason-refused")
def _(fx):
    before = fx.write(row("A"))
    for reason in ("one | two", "one\ntwo", "one\rtwo"):
        ok, why = rejected_set(fx, before, 2, "--reason must", flags=("--offline", "2h", "--reason", reason))
        if not ok:
            return False, f"{reason!r}: {why}"
    return True, "pipe, newline and carriage return in --reason were refused and left the table byte-identical"


@case("C21-later-sets-clear-offline")
def _(fx):
    fx.write(row("A"))
    offline_set = set_offline(fx)
    doing_set = fx.run("set", "--agent", "A", "--doing", "X")
    _, work, _, deadline, last = cells(fx.file.read_text(encoding="utf-8").splitlines()[4])
    stamp, due = parse_stamp(last), parse_stamp(deadline)
    if offline_set.returncode != 0 or doing_set.returncode != 0 or work != "X" or stamp is None or due is None:
        return False, f"set exits={offline_set.returncode}/{doing_set.returncode}, work={work!r}, deadline={deadline!r}"
    if due - stamp != timedelta(minutes=30):
        return False, f"expected a normal 30-minute deadline, last={last!r}, deadline={deadline!r}"
    result = fx.run("overdue", "--now", (due + timedelta(minutes=1)).isoformat())
    expected = [
        f"OVERDUE A: next check-in by {deadline} (1 min late)",
        "1 overdue, 0 unreadable, 0 stood down, 0 offline, of 1 rows",
    ]
    if result.returncode != 1 or result.stdout.splitlines() != expected:
        return False, f"after --doing: exit={result.returncode}, output={result.stdout!r}"

    offline_set = set_offline(fx)
    stood_down_set = fx.run("set", "--agent", "A", "--stood-down", "paused")
    _, work, _, deadline, last = cells(fx.file.read_text(encoding="utf-8").splitlines()[4])
    result = fx.run("overdue", "--now", (due + timedelta(hours=3)).isoformat())
    ok = offline_set.returncode == stood_down_set.returncode == result.returncode == 0
    ok = ok and work == "X" and deadline == f"STOOD DOWN {last} (paused)"
    ok = ok and result.stdout.splitlines() == ["0 overdue, 0 unreadable, 1 stood down, 0 offline, of 1 rows"]
    return ok, f"after --stood-down: deadline={deadline!r}, exit={result.returncode}, output={result.stdout!r}"


@case("C22-unreadable-offline-until")
def _(fx):
    fx.write(row("A", "OFFLINE until garbage"))
    result = fx.run("overdue", "--now", FIXED_NOW)
    expected = ["UNREADABLE A: OFFLINE until garbage", "0 overdue, 1 unreadable, 0 stood down, 0 offline, of 1 rows"]
    return result.returncode == 3 and result.stdout.splitlines() == expected, f"exit={result.returncode}, output={result.stdout!r}"


@case("C23-local-offline-until-and-24-hour-cap")
def _(fx):
    fx.write(row("A"))
    until = (datetime.now(UTC) + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
    result = set_offline(fx, until)
    deadline = cells(fx.file.read_text(encoding="utf-8").splitlines()[4])[3]
    if result.returncode != 0 or deadline != f"OFFLINE until {until} UTC ({OFFLINE_REASON})":
        return False, f"local time: exit={result.returncode}, deadline={deadline!r}"

    result = set_offline(fx, "1440m")
    _, _, _, deadline, last = cells(fx.file.read_text(encoding="utf-8").splitlines()[4])
    stamp, due = parse_stamp(last), offline_stamp(deadline)
    if result.returncode != 0 or stamp is None or due is None:
        return False, f"24-hour duration: exit={result.returncode}, last={last!r}"
    ok = timedelta(minutes=1439) <= due - stamp <= timedelta(hours=24)
    return ok, f"24-hour duration: last={last!r}, deadline={deadline!r}"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--checkins", type=Path)
    parser.add_argument("--work", type=Path)
    parser.add_argument("--only")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    if args.list:
        for name, _fn in CASES:
            print(name)
        return 0
    if not (args.checkins and args.work):
        parser.error("--checkins and --work are required unless --list")

    work, tool = args.work.resolve(), args.checkins.resolve()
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
