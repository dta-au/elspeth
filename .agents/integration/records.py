#!/usr/bin/env python3
"""records.py: append to the lane records and check quotes, citing from the tool's output, never from memory.

  records.py ledger --file PATH --text TEXT
  records.py log --file PATH --head TEXT --quote LINE [--quote LINE ...]
  records.py quote --file PATH TEXT

ledger appends one line, "- [YYYY-MM-DD HH:MM:SS] TEXT", stamped from the local clock, and prints "<file>:<line>".
log appends a blank line, a "## YYYY-MM-DD HH:MM:SS <zone> [date call] — HEAD" header and one "> LINE" per --quote,
and prints "<file>:<first>-<last>" (the header to the last quote line). Each --quote is copied byte for byte.
Both take an exclusive lock on PATH.lock and append in place; neither creates the file. After the append they read
the file back and refuse (exit 3, printing no cite) unless the old content is an exact prefix of the new and the new
bytes follow it. When another writer appended in between without the lock, the cite is found by search and a NOTE says so.
ledger refuses (exit 2) a RULING line, one whose kind (the text before the first colon) contains "RULING", that
carries an embedded note, "RECORD (": a note belongs on its own RECORD line, never inside a ruling.
quote checks that TEXT occurs in PATH exactly (every byte, whitespace included) and prints each "<file>:<line>".
On a miss it retries with runs of whitespace collapsed, and when that matches it reports the exact line to copy and
still exits 1: a whitespace-normalised match is never a pass. TEXT is one line; check a longer quote line by line.

EXIT: 0 ok (quote: an exact match). 1 quote: no exact match. 2 usage or refused input. 3 unreadable file, a file that
does not end in a newline, or a failed prefix check.
"""

import argparse
import fcntl
import re
import sys
from datetime import datetime
from pathlib import Path

WS = re.compile(r"\s+")


class Unsafe(Exception):
    """The file is not safe to append to or the append did not verify: exit 3, no cite."""


def fail(code, message):
    print(f"REFUSED: {message}", file=sys.stderr)
    return code


def append(path, added):
    """Append bytes under the lock; return (first line number, note), or raise Unsafe."""
    with Path(f"{path}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = path.read_bytes()
        if old and not old.endswith(b"\n"):
            raise Unsafe(f"{path} does not end in a newline; appending would join two lines")
        with path.open("ab") as f:
            f.write(added)
        new = path.read_bytes()
    if new[: len(old)] != old:
        raise Unsafe(f"prefix check failed: {path} no longer starts with its content from before the append")
    at = new.find(added, len(old))
    if at < 0:
        raise Unsafe(f"prefix check failed: the appended bytes are not in {path} after its old content")
    note = None if at == len(old) else f"NOTE: {at - len(old)} bytes from another writer landed between the read and this append"
    return new.count(b"\n", 0, at) + 1, note


def one_line(name, value):
    if not value or any(c in value for c in "\n\r"):
        raise ValueError(f"{name} must be nonempty and one line")
    return value


def cmd_ledger(args):
    text = one_line("--text", args.text)
    if "RULING" in text.split(":", 1)[0] and "RECORD (" in text:
        raise ValueError('a RULING line may not carry an embedded "RECORD (" note; write the note as its own RECORD line')
    line = f"- [{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')}] {text}\n"
    first, note = append(args.file, line.encode())
    return [f"{args.file.name}:{first}"], note


def cmd_log(args):
    head = one_line("--head", args.head)
    quotes = [one_line("--quote", q) for q in args.quote]
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    block = f"\n## {stamp} [date call] — {head}\n" + "".join(f"> {q}\n" for q in quotes)
    first, note = append(args.file, block.encode())
    # the block starts with its blank separator line, so the header is the next line
    return [f"{args.file.name}:{first + 1}-{first + 1 + len(quotes)}"], note


def cmd_quote(args):
    text = one_line("TEXT", args.text)
    lines = args.file.read_text(encoding="utf-8").splitlines()
    exact = [i for i, line in enumerate(lines, 1) if text in line]
    if exact:
        return 0, [f"EXACT: {args.file.name}:{i}" for i in exact]
    want = WS.sub(" ", text).strip()
    near = [(i, line) for i, line in enumerate(lines, 1) if want in WS.sub(" ", line)]
    if near:
        return 1, [f"MATCHES ONLY WITH WHITESPACE NORMALISED (not a pass): {args.file.name}:{i} has {line!r}" for i, line in near]
    return 1, [f"NO MATCH in {args.file.name}"]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    led = sub.add_parser("ledger", allow_abbrev=False, help="append one stamped line to a ledger")
    led.add_argument("--file", type=Path, required=True)
    led.add_argument("--text", required=True)
    log = sub.add_parser("log", allow_abbrev=False, help="append one stamped verbatim entry to a log")
    log.add_argument("--file", type=Path, required=True)
    log.add_argument("--head", required=True, metavar="TEXT", help='the header after the stamp, e.g. "WHO — topic (first-hand)"')
    log.add_argument("--quote", action="append", required=True, metavar="LINE", help="one quoted line, copied byte for byte")
    quo = sub.add_parser("quote", allow_abbrev=False, help="check that a quote occurs exactly")
    quo.add_argument("--file", type=Path, required=True)
    quo.add_argument("text", metavar="TEXT")
    args = parser.parse_args()
    if not args.file.is_file():
        return fail(3, f"{args.file} is not a file (the tool never creates one)")
    try:
        if args.command == "quote":
            code, out = cmd_quote(args)
            print("\n".join(out))
            return code
        cites, note = cmd_ledger(args) if args.command == "ledger" else cmd_log(args)
    except ValueError as exc:
        return fail(2, str(exc))
    except Unsafe as exc:
        return fail(3, str(exc))
    except (OSError, UnicodeDecodeError) as exc:
        return fail(3, f"{args.file}: {exc}")
    print("\n".join(cites))
    if note:
        print(note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
