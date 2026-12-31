#!/usr/bin/env python3
"""checkins.py: update one check-in row or list overdue rows.

  checkins.py set --file PATH --agent NAME --doing TEXT [--every MIN]
  checkins.py set --file PATH --agent NAME --stood-down WORD
  checkins.py set --file PATH --agent NAME --offline UNTIL --reason TEXT
  checkins.py overdue --file PATH [--now ISO]

The file must contain one Markdown table. Columns are read by name and agent names must be unique.
Set prints the old and new row and stamps the last check-in from the local clock. With --doing, the
next check-in is due in 30 minutes by default (range 1-240). Stand-downs and offline declarations
record the reason and leave the work text alone. --offline takes a positive duration such as 90m or
2h, or a local time in "YYYY-MM-DD HH:MM" format, up to 24 hours in the future. --reason is required
with --offline and is only accepted with it. A later --doing or --stood-down clears the declaration.
Set takes an exclusive lock on PATH.lock before reading and holds it through the atomic replacement.
Overdue reads without a lock and reports overdue and unreadable rows. It counts and skips stand-downs
and counts agents as offline until their local deadline. At that deadline, it reports them as overdue.
Only overdue accepts an ISO reference time.

Exit 0 for success, 1 for overdue rows, 2 for invalid arguments, and 3 for an unreadable or invalid
file or deadline, or a tool error. When there are unreadable deadlines, exit 3 takes precedence over 1.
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
OFFLINE_PREFIX = "OFFLINE until "
LOCAL_TIME = r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}"
# the cell starts with the time and its zone word; a note may follow after a space ("... AEDT (sweep at 11:07)")
DEADLINE = re.compile(rf"({LOCAL_TIME}) (\S+)(?: .*)?")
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


def parse_offline_until(value, now):
    try:
        duration = re.fullmatch(r"([0-9]+)([mh])", value)
        if duration is not None:
            minutes = int(duration[1]) * (60 if duration[2] == "h" else 1)
            due = now + timedelta(minutes=minutes)
        elif re.fullmatch(LOCAL_TIME, value):
            local = datetime.fromisoformat(value)
            due = local.astimezone()
            if due.replace(tzinfo=None) != local:
                raise ValueError(value)
        else:
            raise ValueError(value)
    except (ValueError, OverflowError):
        raise ValueError('--offline UNTIL must be a duration like 2h or a valid local time "YYYY-MM-DD HH:MM"') from None
    if due <= now:
        raise ValueError("--offline UNTIL must be in the future")
    if due - now > timedelta(hours=24):
        raise ValueError("--offline UNTIL must be at most 24 hours ahead")
    return due.astimezone()


def set_row(path, agent, doing, stood_down, every, *, offline_until=None, reason=None):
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
        if offline_until is not None:
            cells[columns[NEXT]] = f"{OFFLINE_PREFIX}{offline_until.strftime(STAMP)} ({reason})"
        elif stood_down is not None:
            cells[columns[NEXT]] = f"STOOD DOWN {stamp} ({stood_down})"
        else:
            cells[columns[DOING]] = doing
            cells[columns[NEXT]] = (now + timedelta(minutes=every)).astimezone().strftime(STAMP)

        before = lines[index].rstrip("\r\n")
        after = "| " + " | ".join(cell.strip() for cell in cells) + " |"
        lines[index] = after + lines[index][len(before) :]
        replace_file(path, lines)
    print(before)
    print(after)
    return 0


def parse_deadline(value, *, offline=False):
    match = DEADLINE.fullmatch(value)
    if match is None:
        raise ValueError(value)
    local = datetime.fromisoformat(match[1])
    due = local.astimezone()
    if offline:
        if due.replace(tzinfo=None) != local:
            raise ValueError(value)
        # The zone word can distinguish the two occurrences of a repeated local hour.
        if due.tzname() != match[2]:
            later = local.replace(fold=1).astimezone()
            if later.tzname() == match[2]:
                return later
    return due


def list_overdue(path, now):
    _, _, columns, rows = read_table(path)
    # an aware now; a naive --now is read as local time
    now = datetime.now().astimezone() if now is None else now.astimezone()

    overdue = unreadable = stood_down = offline = 0
    for agent, (_, cells) in rows.items():
        value = cells[columns[NEXT]]
        if value.startswith("STOOD DOWN"):
            stood_down += 1
            continue
        is_offline = value.startswith(OFFLINE_PREFIX)
        try:
            due = parse_deadline(value.removeprefix(OFFLINE_PREFIX), offline=is_offline)
        except (ValueError, OverflowError):
            unreadable += 1
            print(f"UNREADABLE {agent}: {value}")
            continue
        if is_offline and due > now:
            offline += 1
            continue
        if is_offline or due < now:
            overdue += 1
            late = int((now - due).total_seconds() // 60)
            print(f"OVERDUE {agent}: next check-in by {value} ({late} min late)")
    print(f"{overdue} overdue, {unreadable} unreadable, {stood_down} stood down, {offline} offline, of {len(rows)} rows")
    if unreadable:
        return 3
    return int(bool(overdue))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    setter = commands.add_parser(
        "set",
        allow_abbrev=False,
        help="record a check-in, stand-down or offline declaration",
        usage=("%(prog)s --file PATH --agent NAME (--doing TEXT [--every MIN] | --stood-down WORD | --offline UNTIL --reason TEXT)"),
    )
    setter.add_argument("--file", type=Path, required=True)
    setter.add_argument("--agent", required=True)
    text = setter.add_mutually_exclusive_group()
    text.add_argument("--doing", metavar="TEXT", help="set the work text and schedule the next check-in")
    text.add_argument("--stood-down", metavar="WORD", help="stand down and record why")
    text.add_argument(
        "--offline",
        metavar="UNTIL",
        help='go offline for a positive duration like 90m or 2h, or until "YYYY-MM-DD HH:MM" (local, up to 24h)',
    )
    setter.add_argument("--reason", metavar="TEXT", help="required with --offline and only valid with it")
    setter.add_argument("--every", type=int, default=30, metavar="MIN", help="minutes until the next check-in with --doing (default 30)")
    overdue = commands.add_parser(
        "overdue",
        allow_abbrev=False,
        help="report overdue or unreadable deadlines",
        description="Report overdue or unreadable deadlines. Offline agents are counted as overdue at or after their deadline.",
    )
    overdue.add_argument("--file", type=Path, required=True)
    overdue.add_argument("--now", type=datetime.fromisoformat, metavar="ISO", help="reference time (defaults to the local clock)")
    args = parser.parse_args()
    if args.command == "overdue":
        return list_overdue(args.file, args.now)

    if args.offline is None and args.reason is not None:
        setter.error("--reason is only allowed with --offline")
    if args.offline is None and args.doing is None and args.stood_down is None:
        setter.error("one of --doing, --stood-down or --offline is required")
    if not 1 <= args.every <= 240:
        setter.error("--every must be between 1 and 240 minutes")
    offline_until = None
    if args.offline is not None:
        if args.reason is None:
            setter.error("--offline requires --reason")
        if not args.reason or any(char in args.reason for char in "|\n\r"):
            setter.error("--reason must be nonempty and contain no pipe, newline or carriage return")
        try:
            offline_until = parse_offline_until(args.offline, datetime.now().astimezone())
        except ValueError as exc:
            setter.error(str(exc))
    else:
        value = args.doing if args.stood_down is None else args.stood_down
        if not value or any(char in value for char in "|\n\r"):
            setter.error("--doing or --stood-down must be nonempty and contain no pipe, newline or carriage return")
    return set_row(args.file, args.agent, args.doing, args.stood_down, args.every, offline_until=offline_until, reason=args.reason)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (CheckinsError, OSError, UnicodeError) as exc:
        print(f"checkins: {exc}", file=sys.stderr)
        sys.exit(3)
    except Exception as exc:
        print(f"checkins: tool error: {exc!r}", file=sys.stderr)
        sys.exit(3)
