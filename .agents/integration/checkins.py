#!/usr/bin/env python3
"""checkins.py: update one check-in row or list overdue rows.

  checkins.py set --file PATH --agent NAME (--doing TEXT | --stood-down WORD) [--every MIN]
  checkins.py overdue --file PATH [--now ISO]

The file must contain one Markdown table. Columns are read by name and agent names must be unique.
Set prints the old and new row. It gets both times from the local clock, with the next check-in due in
30 minutes by default (range 1-240). A stand-down records the time and reason and leaves the work text alone.
Set takes an exclusive lock on PATH.lock before reading and holds it through the atomic replacement.
Overdue reads without a lock, skips stand-downs, and reports overdue and unreadable rows. It reads the
deadlines as local times. Only overdue accepts an ISO reference time for the controls.

EXIT: 0 ok. 1 overdue rows (overdue only). 2 usage. 3 unreadable or invalid file or deadline, or tool error.
TEST HOOK (controls only): set CHECKINS_TEST_HOLD to H to create H.held after reading under the lock.
Set then waits for H to disappear, up to 30 seconds. A timeout exits 3 without replacing the file.
"""

import argparse
import fcntl
import os
import re
import stat
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

AGENT = "agent"
DOING = "working on (WP and step)"
NEXT = "next check-in by"
LAST = "last check-in"
REQUIRED = (AGENT, DOING, NEXT, LAST)
STAMP = "%Y-%m-%d %H:%M %Z"
# the cell starts with the time and its zone word; a note may follow after a space ("... AEDT (sweep at 11:07)")
DEADLINE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}) \S+(?: .*)?")
SEPARATOR = re.compile(r":?-{3,}:?")


class CheckinsError(Exception):
    pass


def row_cells(line):
    row = line.strip()
    if not (row.startswith("|") and row.endswith("|") and len(row) >= 2):
        return None
    return [cell.strip() for cell in row[1:-1].split("|")]


def read_table(path):
    with path.open(encoding="utf-8", errors="surrogateescape", newline="") as source:
        lines = source.readlines()
    tables = []
    for index, line in enumerate(lines):
        separator = row_cells(line)
        if separator and all(SEPARATOR.fullmatch(cell) for cell in separator):
            header = row_cells(lines[index - 1]) if index else None
            if header is None:
                raise CheckinsError(f"{path}: line {index + 1}: table separator has no header")
            tables.append((index, header, separator))
    if not tables:
        raise CheckinsError(f"{path}: line 1: expected a table header followed by a separator")
    if len(tables) > 1:
        raise CheckinsError(f"{path}: line {tables[1][0]}: expected exactly one table")

    separator_index, header, separator = tables[0]
    if len(separator) != len(header):
        raise CheckinsError(f"{path}: line {separator_index + 1}: separator must have {len(header)} cells")
    columns = {name: header.index(name) if name in header else None for name in REQUIRED}
    missing = [name for name, index in columns.items() if index is None]
    if missing:
        raise CheckinsError(f"{path}: line {separator_index}: missing columns: {', '.join(missing)}")
    duplicates = [name for name in REQUIRED if header.count(name) > 1]
    if duplicates:
        raise CheckinsError(f"{path}: line {separator_index}: repeated columns: {', '.join(duplicates)}")

    rows = {}
    for index in range(separator_index + 1, len(lines)):
        if not lines[index].lstrip().startswith("|"):
            break
        cells = row_cells(lines[index])
        if cells is None:
            raise CheckinsError(f"{path}: line {index + 1}: expected a row ending with a pipe")
        if len(cells) != len(header):
            raise CheckinsError(f"{path}: line {index + 1}: expected {len(header)} cells, found {len(cells)}")
        agent = cells[columns[AGENT]]
        if agent in rows:
            raise CheckinsError(f"{path}: line {index + 1}: duplicate agent {agent!r}")
        rows.setdefault(agent, (index, cells))
    return lines, separator_index, columns, rows


def hold_for_control():
    value = os.environ.get("CHECKINS_TEST_HOLD")
    if not value:
        return
    hold = Path(value)
    Path(f"{hold}.held").touch()
    deadline = time.monotonic() + 30
    while hold.exists():
        if time.monotonic() >= deadline:
            raise CheckinsError(f"timed out waiting for {hold} to be removed")
        time.sleep(0.05)


def replace_file(path, lines):
    mode = stat.S_IMODE(path.stat().st_mode)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", errors="surrogateescape", newline="", dir=path.parent, delete=False
    ) as temp:
        temp_path = Path(temp.name)
        try:
            temp.writelines(lines)
            os.fchmod(temp.fileno(), mode)
            temp.close()
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


def set_row(path, agent, doing, stood_down, every):
    with Path(f"{path}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lines, header_line, columns, rows = read_table(path)
        if agent not in rows:
            raise CheckinsError(f"{path}: line {header_line}: no row for agent {agent!r}")
        index, cells = rows[agent]
        hold_for_control()
        now = datetime.now().astimezone()
        stamp = now.strftime(STAMP)
        cells[columns[LAST]] = stamp
        if stood_down is None:
            cells[columns[DOING]] = doing
            cells[columns[NEXT]] = (now + timedelta(minutes=every)).astimezone().strftime(STAMP)
        else:
            cells[columns[NEXT]] = f"STOOD DOWN {stamp} ({stood_down})"

        before = lines[index].rstrip("\r\n")
        after = "| " + " | ".join(cell.strip() for cell in cells) + " |"
        lines[index] = after + lines[index][len(before) :]
        replace_file(path, lines)
    print(before)
    print(after)
    return 0


def parse_deadline(value):
    match = DEADLINE.fullmatch(value)
    if match is None:
        raise ValueError(value)
    # the zone word is ignored: the deadline is read as local time, made zone-aware so it compares with an aware now
    return datetime.fromisoformat(match[1]).astimezone()


def list_overdue(path, now):
    _, _, columns, rows = read_table(path)
    # an aware now; a naive --now is read as local time
    now = datetime.now().astimezone() if now is None else now.astimezone()

    overdue = unreadable = stood_down = 0
    for agent, (_, cells) in rows.items():
        value = cells[columns[NEXT]]
        if value.startswith("STOOD DOWN"):
            stood_down += 1
            continue
        try:
            due = parse_deadline(value)
        except ValueError:
            unreadable += 1
            print(f"UNREADABLE {agent}: {value}")
            continue
        if due < now:
            overdue += 1
            late = int((now - due).total_seconds() // 60)
            print(f"OVERDUE {agent}: next check-in by {value} ({late} min late)")
    print(f"{overdue} overdue, {unreadable} unreadable, {stood_down} stood down, of {len(rows)} rows")
    if unreadable:
        return 3
    return int(bool(overdue))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    setter = commands.add_parser("set", allow_abbrev=False)
    setter.add_argument("--file", type=Path, required=True)
    setter.add_argument("--agent", required=True)
    text = setter.add_mutually_exclusive_group(required=True)
    text.add_argument("--doing")
    text.add_argument("--stood-down")
    setter.add_argument("--every", type=int, default=30)
    overdue = commands.add_parser("overdue", allow_abbrev=False)
    overdue.add_argument("--file", type=Path, required=True)
    overdue.add_argument("--now", type=datetime.fromisoformat)
    args = parser.parse_args()
    if args.command == "overdue":
        return list_overdue(args.file, args.now)

    if not 1 <= args.every <= 240:
        setter.error("--every must be between 1 and 240 minutes")
    value = args.doing if args.stood_down is None else args.stood_down
    if not value or any(char in value for char in "|\n\r"):
        setter.error("--doing or --stood-down must be nonempty and contain no pipe, newline or carriage return")
    return set_row(args.file, args.agent, args.doing, args.stood_down, args.every)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (CheckinsError, OSError, UnicodeError) as exc:
        print(f"checkins: {exc}", file=sys.stderr)
        sys.exit(3)
    except Exception as exc:
        print(f"checkins: tool error: {exc!r}", file=sys.stderr)
        sys.exit(3)
