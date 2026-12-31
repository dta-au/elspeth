#!/usr/bin/env python3
"""Find runs of words from a private quote log in a committed tree, without printing their text.

verbatim_scan.py --log PATH [--exclude FILE] [--rev REV] [--repo DIR] [--fail-words N] [--warn-words N]
Exit 0 for no FAIL runs, 1 for any FAIL run and 2 for usage errors or an incomplete scan.
"""

import argparse
import os
import re
import subprocess
import sys
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

WORD = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)*")
APOSTROPHES = str.maketrans("\u2018\u2019", "''")  # left and right single quotation marks
DATE = re.compile(r"## +([0-9]{4}-[0-9]{2}-[0-9]{2}(?: [0-9]{2}:[0-9]{2}(?::[0-9]{2})?)?)(?![0-9])")
GIT_ENV = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")


class ScanError(Exception):
    """A diagnostic safe to print without quoting input or Git output."""


@dataclass(frozen=True)
class Source:
    line: int
    header: int | None
    date: str


@dataclass
class Run:
    line: int
    length: int
    source: Source


def windows(lines, n):
    """A fresh window per log block or tracked file. Keep the first word's physical line."""
    words = deque(maxlen=n)
    numbers = deque(maxlen=n)
    for number, line in lines:
        for match in WORD.finditer(line.lower().translate(APOSTROPHES)):
            words.append(match.group())
            numbers.append(number)
            if len(words) == n:
                yield tuple(words), numbers[0]


def exclusions(path, headers):
    """Group excluded header numbers by exact tree path or the global '*' marker."""
    excluded = {}
    if path is None:
        return excluded
    for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        # A comment starts at the beginning of a field. Keep embedded '#' characters in paths.
        parts = re.split(r"(?:^|\s)#", line, maxsplit=1)
        fields = parts[0].split(maxsplit=1)
        if not fields:
            continue
        if len(fields) != 2 or not re.fullmatch("[0-9]+", fields[0]):
            raise ScanError(f"malformed exclusion at line {number}")
        entry, target = int(fields[0]), fields[1].rstrip()
        reason = parts[1] if len(parts) == 2 else ""
        if entry not in headers:
            raise ScanError(f"exclusion at line {number} does not name a header")
        if target == "*" and not reason.strip():
            raise ScanError(f"global exclusion at line {number} requires a reason")
        entries = excluded.setdefault(target, set())
        if entry in entries:
            raise ScanError(f"duplicate exclusion at line {number}")
        entries.add(entry)
    return excluded


def read_log(path, exclude, n):
    lines = path.read_text(encoding="utf-8").split("\n")
    headers = {i for i, line in enumerate(lines, 1) if line.startswith("## ")}
    excluded = exclusions(exclude, headers)
    global_entries = excluded.get("*", set())
    index = {}
    header = None
    date = "undated"
    total = removed = 0
    block = []
    lines.append("")  # Flush even if the last line has no newline.
    for number, line in enumerate(lines, 1):
        if number in headers or not line.strip():
            for key, start in windows(block, n):
                index.setdefault(key, []).append(Source(start, header, date))
            block.clear()
            if number in headers:
                header = number
                stamp = DATE.match(line)
                date = stamp[1] if stamp else "undated"
            continue
        total += 1
        if header in global_entries:
            removed += 1
        block.append((number, line.removeprefix("> ")))
    if total == 0:
        raise ScanError("no body lines in quote log")
    return index, total, excluded, removed


def runs(data, index, n, excluded):
    # Only LF advances Git's line number. Other whitespace still separates words.
    lines = ((i, raw.decode("utf-8", errors="replace")) for i, raw in enumerate(BytesIO(data), 1))
    active = None
    for key, line in windows(lines, n):
        sources = index.get(key)
        source = next((s for s in sources if s.header not in excluded), None) if sources else None
        if source is None:
            if active is not None:
                yield active
                active = None
        elif active is None:
            active = Run(line, n, source)
        else:
            active.length += 1
    if active is not None:
        yield active


def git(repo, *args):
    result = subprocess.run(["git", *args], cwd=repo, env=GIT_ENV, capture_output=True, check=False)
    if result.returncode:
        raise ScanError(f"git {args[0]} failed")
    return result.stdout


def author_date(repo, rev, path, line):
    blame = git(repo, "blame", "--porcelain", "-w", "-M", "-C", "-L", f"{line},{line}", rev, "--", path)
    stamp = re.search(rb"^author-time (-?[0-9]+)\nauthor-tz ([+-])([0-9]{2})([0-9]{2})$", blame, re.MULTILINE)
    if not stamp:
        raise ScanError("missing blame author date")
    offset = timedelta(hours=int(stamp[3]), minutes=int(stamp[4]))
    zone = timezone(-offset if stamp[2] == b"-" else offset)
    return datetime.fromtimestamp(int(stamp[1]), zone).date().isoformat()


def read_blob(batch, oid, size):
    batch.stdin.write(oid + b"\n")
    batch.stdin.flush()
    # Compare with ls-tree -l before reading. Never trust a missing or mis-sized reply.
    if batch.stdout.readline() != oid + b" blob " + size + b"\n":
        raise ScanError("missing or invalid cat-file reply")
    data = batch.stdout.read(int(size))
    if len(data) != int(size) or batch.stdout.read(1) != b"\n":
        raise ScanError("truncated or mis-sized cat-file reply")
    return data


def report(repo, rev, path, run):
    changed = author_date(repo, rev, path, run.line)
    source = run.source
    display = path if path.isprintable() else repr(path)
    return (
        f"{display}:{run.line}: {run.length} words match the quote log at line {source.line}, "
        f"entry header at line {source.header or 'none'} (file line last changed {changed}; "
        f"log entry dated {source.date}; information only)"
    )


def scan(repo, rev, index, excluded, warn, fail):
    # Pin the tree and every blame to the same commit even if a branch moves.
    commit = git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode("ascii").strip()
    tree = git(repo, "ls-tree", "-r", "-z", "-l", commit)
    if tree and not tree.endswith(b"\0"):
        raise ScanError("truncated ls-tree output")
    blobs = {}
    nonblob = 0
    for record in tree.split(b"\0")[:-1]:
        meta, raw_path = record.split(b"\t", 1)
        _, kind, oid, size = meta.split()
        if kind != b"blob":
            nonblob += 1
            continue
        blobs[os.fsdecode(raw_path)] = (oid, size)
    if excluded.keys() - {"*"} - blobs.keys():
        raise ScanError("exclusion path is not a blob in the scanned tree")

    global_entries = excluded.get("*", set())
    scanned = binary = 0
    output = []
    with subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=repo,
        env=GIT_ENV,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as batch:
        for path, (oid, size) in blobs.items():
            data = read_blob(batch, oid, size)
            if b"\0" in data[:8000]:
                binary += 1
                continue
            scanned += 1
            blocked = global_entries | excluded.get(path, set())
            for run in runs(data, index, warn, blocked):
                tier = "FAIL" if run.length >= fail else "WARN"
                output.append((tier, report(repo, commit, path, run)))
        batch.stdin.close()
        if batch.stdout.read(1) or batch.wait():
            raise ScanError("git cat-file failed or returned extra data")
    return output, scanned, binary, nonblob


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument("--exclude", type=Path, help="file listing 'HEADER_LINE PATH' or 'HEADER_LINE * # reason'")
    parser.add_argument("--rev", default="HEAD")
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--fail-words", type=int, default=10, help="minimum run length for FAIL (default 10)")
    parser.add_argument("--warn-words", type=int, default=7, help="minimum reported run length (default 7)")
    args = parser.parse_args()
    warn, fail = args.warn_words, args.fail_words
    if warn < 5 or warn > fail:
        parser.error("--warn-words must be at least 5 and no greater than --fail-words")
    try:
        index, total, excluded, removed = read_log(args.log, args.exclude, warn)
        repo = os.fsdecode(git(args.repo, "rev-parse", "--show-toplevel").removesuffix(b"\n"))
        output, scanned, binary, nonblob = scan(repo, args.rev, index, excluded, warn, fail)
        pairs = sum(len(entries) for path, entries in excluded.items() if path != "*")
        stars = len(excluded.get("*", ()))
        entries = len(set().union(*excluded.values()))
        failures = sum(tier == "FAIL" for tier, _ in output)
        # Nothing is published until every blob and every reported date has been checked.
        for tier, result in output:
            print(tier, result)
        print(
            f"{scanned} files scanned, {binary} binary skipped, {nonblob} non-blob skipped, "
            f"{total} quote lines read, {entries} entries excluded ({pairs} pairs, {stars} * entries), "
            f"{removed} body lines removed globally, warn-words={warn}, fail-words={fail}, "
            f"{len(output)} runs found, {failures} FAIL, {len(output) - failures} WARN",
            file=sys.stderr,
        )
        return 1 if failures else 0
    except ScanError as exc:
        print(f"verbatim_scan: {exc}", file=sys.stderr)
    except (OSError, ValueError, OverflowError):
        print("verbatim_scan: unreadable or invalid input", file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # Exception messages can contain private text.
        print("verbatim_scan: tool error", file=sys.stderr)
        raise SystemExit(2) from exc
