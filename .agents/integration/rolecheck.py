#!/usr/bin/env python3
"""Check a role file against the newest request in a session transcript.

Read the system prompt from the last api-request-shape record. Check each role line
that has at least 20 characters after whitespace normalisation. With --old, also
report how many lines added since the old version appear in the prompt.

Print counts, missing line indexes and the verdict without showing input text.
Exit 0 when every checked line is present, 1 when any are missing and 2 for bad input.
"""

import argparse
import json
import re
import sys
from pathlib import Path


def lines(path):
    out = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        text = " ".join(raw.split())
        if len(text) >= 20:
            out.append(text)
    return out


def newest_system(transcript):
    system = None
    with open(transcript, encoding="utf-8") as stream:
        for number, raw in enumerate(stream, 1):
            try:
                record = json.loads(raw)
            except ValueError:
                # The writer may still be appending the last record.
                if next(stream, None) is not None:
                    raise ValueError(f"malformed JSON at line {number}") from None
                break
            if isinstance(record, dict) and record.get("type") == "api-request-shape":
                parts = record["shape"].get("system") or []
                system = " ".join(p.get("text", "") for p in parts if isinstance(p, dict))
    return system


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("transcript", metavar="TRANSCRIPT.jsonl")
    parser.add_argument("role", metavar="ROLE.md")
    parser.add_argument("--old", metavar="OLD_ROLE.md", help="compare against a previous role file")
    args = parser.parse_args(argv)
    try:
        system = newest_system(args.transcript)
        role = lines(args.role)
        old = set(lines(args.old)) if args.old is not None else None
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"rolecheck: {error}", file=sys.stderr)
        return 2
    if system is None or not role:
        print("rolecheck: no api-request-shape record in transcript, or no checkable lines in role file", file=sys.stderr)
        return 2
    flat = re.sub(r"\s+", " ", system)
    present = [line in flat for line in role]
    print(f"role lines present: {sum(present)}/{len(role)}")
    missing = [n for n, ok in enumerate(present, 1) if not ok]
    if missing:
        print(f"missing (index among checkable lines): {missing[:20]}{' ...' if len(missing) > 20 else ''}")
    ok = all(present)
    if old is not None:
        new_only = [line for line in role if line not in old]
        hits = sum(1 for line in new_only if line in flat)
        print(f"new-only lines (in ROLE, not in OLD) present: {hits}/{len(new_only)}")
        ok = ok and hits == len(new_only)
    print("VERDICT:", "CURRENT" if ok else "NOT CURRENT")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
