#!/usr/bin/env python3
r"""Edit one row in a Markdown register.

  register_edit.py set --file F [--section S] [--key-column NAME]
    (--key K | --key-token K) --column NAME (--value V [--keep-before] | --replace OLD --with NEW)
  register_edit.py add --file F [--section S] [--key-column NAME]
    (--after K | --after-token K) --cell COL=VAL ...
  register_edit.py rewrite --file F [--section S] [--key-column NAME]
    --line N --key K --cell COL=VAL ...

A table has a pipe header, a separator with cells matching :?-{3,}:?, and
consecutive rows starting with |. Split rows at pipes without a preceding
backslash. Require outer pipes, trim cells, and decode \| as a literal pipe.
A table belongs to the nearest heading above it. --section selects a unique
heading by its first token (with an optional trailing dot) and requires one
table before the next heading. Without --section the file must have one table.

Column names are unique. The key defaults to the first column. Exact keys
match the whole cell and token keys match a whitespace-separated token.
Only the header and the edited row are validated because the registers hold
malformed rows that must remain untouched and allow edits to other rows.
Rewrite uses the line number and a literal "| K |" prefix to repair a row.
--cell COL= writes an empty cell; --value must be nonempty.

Supplied text (--value, --replace, --with, --cell values and every key or
anchor) must not contain a pipe, a newline or a carriage return. Exit 2.
branch-drift.sh, scheduler.py and checkins.py read the same registers and
split cells on every pipe, so an escaped pipe written here would give them
an extra cell. A cell that already holds \| is decoded on read and written
back escaped, so editing another cell of its row leaves it intact.
Writes preserve the row's line ending.

--file must not be a symlink (exit 3, refused before the lock).
An exclusive lock on F.lock protects the read, edit and atomic replacement.
The old and new rows are printed only after the replacement has succeeded.
Exit 0 means success, 2 means usage error, and 3 means refusal or file/tool error.
TEST HOOK (controls only). REGISTER_EDIT_TEST_HOLD=H creates H.held after the
read under the lock, then waits up to 30 seconds for H to disappear.
"""

import argparse
import fcntl
import os
import re
import stat
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import NamedTuple

PIPE = re.compile(r"(?<!\\)\|")
SEPARATOR = re.compile(r":?-{3,}:?")
HEADING = re.compile(r"^#{1,6} (.*)")


class RegisterError(Exception):
    pass


class UsageError(Exception):
    pass


class Table(NamedTuple):
    header: list[str]
    rows: range


def row_cells(line):
    parts = PIPE.split(line.rstrip("\r\n"))
    if len(parts) < 3 or parts[0] or parts[-1]:
        return None
    return [cell.strip().replace(r"\|", "|") for cell in parts[1:-1]]


def find_tables(lines, start, stop):
    tables = []
    index = start
    while index + 1 < stop:
        separator = row_cells(lines[index + 1])
        if separator and all(SEPARATOR.fullmatch(cell) for cell in separator):
            header = row_cells(lines[index])
            if header is not None:
                end = index + 2
                while end < stop and lines[end].startswith("|"):
                    end += 1
                tables.append(Table(header, range(index + 2, end)))
                index = end
                continue
        index += 1
    return tables


def select_table(lines, section):
    if section is not None:
        headings = [(index, match[1].split(maxsplit=1)) for index, line in enumerate(lines) if (match := HEADING.match(line))]
        matches = [position for position, (_, words) in enumerate(headings) if words and words[0] in (section, f"{section}.")]
        if len(matches) != 1:
            raise RegisterError(f"section {section!r}: expected one heading, found {len(matches)}")
        position = matches[0]
        start = headings[position][0] + 1
        stop = headings[position + 1][0] if position + 1 < len(headings) else len(lines)
        tables = find_tables(lines, start, stop)
        if len(tables) != 1:
            raise RegisterError(f"section {section!r}: expected one table, found {len(tables)}")
    else:
        tables = find_tables(lines, 0, len(lines))
        if len(tables) != 1:
            raise RegisterError(f"{len(tables)} tables: give --section")
    return tables[0]


def column_index(header, name):
    if name not in header:
        raise RegisterError(f"unknown column {name!r}")
    return header.index(name)


def keyed_rows(lines, rows, key_column, *, skip=None):
    for index in rows:
        if index == skip:
            continue
        cells = row_cells(lines[index])
        if cells is not None and key_column < len(cells):
            yield index, cells[key_column], cells


def find_row(lines, rows, key_column, key, *, token):
    matches = [
        (index, cells) for index, cell, cells in keyed_rows(lines, rows, key_column) if (key in cell.split() if token else key == cell)
    ]
    if not matches:
        raise RegisterError(f"no row with key {key}")
    if len(matches) > 1:
        numbers = ", ".join(str(index + 1) for index, _ in matches)
        raise RegisterError(f"key {key}: matching lines {numbers}")
    return matches[0]


def cells_for_header(header, assignments):
    counts = Counter(name for name, _ in assignments)
    missing = [name for name in header if name not in counts]
    unknown = [name for name in counts if name not in header]
    repeated = [name for name, count in counts.items() if count > 1]
    problems = []
    for label, names in (("missing", missing), ("unknown", unknown), ("repeated", repeated)):
        if names:
            problems.append(f"{label} columns: " + ", ".join(repr(name) for name in names))
    if problems:
        raise RegisterError("; ".join(problems))
    values = dict(assignments)
    return [values[name] for name in header]


def require_new_key(lines, rows, key_column, key, *, skip=None):
    for index, existing, _ in keyed_rows(lines, rows, key_column, skip=skip):
        if existing == key:
            raise RegisterError(f"line {index + 1}: duplicate key {key!r}")


def format_row(cells):
    return "| " + " | ".join(cell.replace("|", r"\|") for cell in cells) + " |"


def line_ending(line):
    return line[len(line.rstrip("\r\n")) :]


def replace_row(lines, index, cells):
    before = lines[index].rstrip("\r\n")
    after = format_row(cells)
    lines[index] = after + line_ending(lines[index])
    return before, after


def set_row(args, lines, table, key_column):
    column = column_index(table.header, args.column)
    if column == key_column:
        raise UsageError("use rewrite to set the key column")
    token = args.key_token is not None
    key = args.key_token if token else args.key
    index, cells = find_row(lines, table.rows, key_column, key, token=token)
    if len(cells) != len(table.header):
        raise RegisterError(f"line {index + 1}: key {key}: expected {len(table.header)} cells, found {len(cells)}")

    old = cells[column]
    if args.replace is not None:
        count = sum(1 for _ in re.finditer(rf"(?={re.escape(args.replace)})", old))
        if count != 1:
            raise RegisterError(f"line {index + 1}: key {key}: --replace expected one occurrence, found {count}")
        cells[column] = old.replace(args.replace, args.replacement)
    elif args.keep_before and old:
        cells[column] = f"{args.value} Before: {old}"
    else:
        cells[column] = args.value
    return replace_row(lines, index, cells)


def add_row(args, lines, table, key_column):
    cells = cells_for_header(table.header, args.cell)
    token = args.after_token is not None
    key = args.after_token if token else args.after
    index, _ = find_row(lines, table.rows, key_column, key, token=token)
    require_new_key(lines, table.rows, key_column, cells[key_column].strip())
    after = format_row(cells)
    ending = line_ending(lines[index])
    if not ending:
        # Separate the rows while keeping the new last line unterminated.
        lines[index] += line_ending(lines[index - 1]) or "\n"
    lines.insert(index + 1, after + ending)
    return f"after line {index + 1}:", after


def rewrite_row(args, lines, table, key_column):
    index = args.line - 1
    if index not in table.rows:
        raise RegisterError(f"line {args.line}: expected a data row of the selected table")
    if not lines[index].startswith(f"| {args.key} |"):
        raise RegisterError(f"line {args.line}: expected prefix '| {args.key} |'")
    cells = cells_for_header(table.header, args.cell)
    key = cells[key_column].strip()
    if key_column == 0 and key != args.key:
        raise RegisterError(f"line {args.line}: first-column key must remain {args.key!r}")
    require_new_key(lines, table.rows, key_column, key, skip=index)
    return replace_row(lines, index, cells)


def hold_for_control():
    value = os.environ.get("REGISTER_EDIT_TEST_HOLD")
    if not value:
        return
    hold = Path(value)
    Path(f"{hold}.held").touch()
    deadline = time.monotonic() + 30
    while hold.exists():
        if time.monotonic() >= deadline:
            raise RegisterError(f"timed out waiting for {hold} to be removed")
        time.sleep(0.05)


def replace_file(path, lines, output):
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
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
    # printed only once the replace has happened, so a caller's log never shows a change that was not written
    print(*output, sep="\n")


def edit_register(args):
    path = args.file
    if path.is_symlink():
        raise RegisterError(f"{path}: is a symlink; give the register file itself")
    with Path(f"{path}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with path.open(encoding="utf-8", errors="surrogateescape", newline="") as source:
            lines = source.readlines()
        hold_for_control()
        table = select_table(lines, args.section)
        repeated = [name for name, count in Counter(table.header).items() if count > 1]
        if repeated:
            raise RegisterError("repeated header columns: " + ", ".join(repr(name) for name in repeated))
        key_column = 0 if args.key_column is None else column_index(table.header, args.key_column)
        output = args.operation(args, lines, table, key_column)
        replace_file(path, lines, output)
    return 0


def no_pipe(value):
    if "|" in value:
        raise argparse.ArgumentTypeError("text must contain no pipe: other register readers split cells on every pipe")
    return value


def text_argument(value, *, allow_empty=False):
    no_pipe(value)
    if "\r" in value or "\n" in value or (not value and not allow_empty):
        requirement = "contain no newline or carriage return"
        if not allow_empty:
            requirement = f"be nonempty and {requirement}"
        raise argparse.ArgumentTypeError(f"text must {requirement}")
    return value


def cell_argument(assignment):
    name, equals, value = assignment.partition("=")
    if not equals:
        raise argparse.ArgumentTypeError("use --cell COL=VAL")
    return name, text_argument(value, allow_empty=True)


def nonempty_replace(value):
    if not value:
        raise argparse.ArgumentTypeError("--replace must be nonempty")
    return no_pipe(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    setter = commands.add_parser("set", allow_abbrev=False)
    add = commands.add_parser("add", allow_abbrev=False)
    rewrite = commands.add_parser("rewrite", allow_abbrev=False)
    for command, operation in ((setter, set_row), (add, add_row), (rewrite, rewrite_row)):
        command.add_argument("--file", type=Path, required=True)
        command.add_argument("--section")
        command.add_argument("--key-column")
        command.set_defaults(operation=operation)

    key = setter.add_mutually_exclusive_group(required=True)
    key.add_argument("--key", type=no_pipe)
    key.add_argument("--key-token", type=no_pipe)
    setter.add_argument("--column", required=True)
    value = setter.add_mutually_exclusive_group(required=True)
    value.add_argument("--value", type=text_argument)
    value.add_argument("--replace", type=nonempty_replace)
    setter.add_argument("--keep-before", action="store_true")
    setter.add_argument("--with", dest="replacement", type=lambda text: text_argument(text, allow_empty=True))

    anchor = add.add_mutually_exclusive_group(required=True)
    anchor.add_argument("--after", type=no_pipe)
    anchor.add_argument("--after-token", type=no_pipe)
    add.add_argument("--cell", action="append", type=cell_argument, default=[])
    rewrite.add_argument("--line", type=int, required=True)
    rewrite.add_argument("--key", type=no_pipe, required=True)
    rewrite.add_argument("--cell", action="append", type=cell_argument, default=[])

    args = parser.parse_args()
    if args.command == "set":
        if (args.replace is None) != (args.replacement is None):
            setter.error("--replace and --with must be given together")
        if args.keep_before and args.value is None:
            setter.error("--keep-before requires --value")
    try:
        return edit_register(args)
    except UsageError as exc:
        setter.error(str(exc))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RegisterError, OSError, UnicodeError) as exc:
        print(f"register_edit: {exc}", file=sys.stderr)
        sys.exit(3)
    except Exception as exc:
        print(f"register_edit: tool error: {exc!r}", file=sys.stderr)
        sys.exit(3)
