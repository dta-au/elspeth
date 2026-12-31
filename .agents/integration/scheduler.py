#!/usr/bin/env python3
"""scheduler.py: landing scheduler (measurement and alerts). Read-only.

  scheduler.py --lane DIR [--repo PATH] [--line REF] [--drift PATH] [--landing-wt PATH] [--runs-glob GLOB]
               [--tmp DIR] [--now ISO] [--check]

FLAGS
  --lane DIR         required: the lane folder holding BRANCH-REGISTER.md, WP-REGISTER.md and scheduler/.
  --repo PATH        default: the main checkout (the first `git worktree list` entry) of the git repository that
                     holds the current directory. Outside a git repository: exit 2.
  --line REF         default: `git config elspeth.integrationBranch` read in --repo. Unset: exit 2.
  --drift PATH       the branch-drift script; default: branch-drift.sh beside this file.
  --landing-wt PATH  the worktree holding a landing merge in flight (the line-to-be). No default: absent, the report
                     says "landing worktree: not given" and nothing is measured against a line-to-be. Given but not a
                     directory, or not the top of a git worktree whose HEAD resolves: exit 2.
                     LANDING-BASE-STALE alerts when HEAD diverges from the line with a shared merge base. Unrelated
                     histories make the measurement incomplete (exit 3).
  --runs-glob GLOB   the landing runs' results.txt files. No default: absent, the report says the windows are not
                     measured. Given, the report states how many files matched.
  --tmp DIR          private scratch space (default ~/.pt/scheduler), created if absent. Each run works in its own
                     run-* child and removes it at the end; nothing else under --tmp is touched.
  --now ISO          the time to judge ages against (ISO-8601 with a UTC offset); default: now.
  --check            parse the lane files only (the registers and scheduler/*.tsv): the line is not resolved, drift
                     is not run and run results are not read. Writes nothing to the lane folder (it may create
                     --tmp, as above); exit 0 or 3.
  Any flag given an empty value: exit 2 (an empty value never stands for the default).

Never merges, pushes, fetches, writes a ref, edits a register or messages anyone. Trial merges and the synthetic
controls write objects ONLY into a private object store under --tmp (the repo's own store is a read-only alternate),
removed at the end of every run.

INPUTS (all fail-closed: a row that cannot be fully read is exit 3, naming the file, line and field; nothing defaults)
  <lane>/BRANCH-REGISTER.md  §1 (### 1a/1b/1c tables: WP, "Branch @ tip", Owner; optional "READY ETA" shown verbatim)
                             §2 table (Branch, sha, State, Owner); §3 table (Branch, sha, Proposed disposition).
                             §1a, §1b, §1c, §2 and §3 must each hold table rows. Columns are found by header name.
                             "Branch @ tip" = "NAME @ HEX ..." (any prose after) or "none ..." (no branch yet).
  <lane>/WP-REGISTER.md      the "## Register" table, at least one row, with a WP column (every row holds one or more
                             WP-* keys) and a State column.
  <lane>/scheduler/{edges,holds,bookings,acks}.tsv     written by the register keeper; exact headers (see HEADERS);
                             "-" = none/unknown.
                             Edge kinds are file, behaviour, and capacity. A capacity edge participates in cycle checks
                             and makes conflicts between its packages informational. It raises EDGE-VIOLATED when the
                             later package is landed or landing before its predecessor, unless both are in the same landing in flight.
                             Booking kinds: landing, run, evidence, external. Any other kind is exit 3. Only a landing
                             booking whose label is a branch counts as that branch's window; every booking is listed
                             in the report.
  <lane>/scheduler/STATUS-<lane>.tsv                   lane-written; one per lane; a lane may declare only branches
                             whose §2 Owner is that lane ("Lane A" -> STATUS-Lane-A.tsv). One row per branch.
                             Update the row on a new tip, a new ETA, or a stand-down or resume. No periodic refresh.
                             eta_ready must be an ISO-8601 time with a UTC offset, "unknown", or "stood-down".
                             Use "stood-down" when the lane pauses work on the branch.
                             Only "unknown" ETAs on unlanded branches are subject to STATUS-STALE.
  <lane>/scheduler/pins.tsv  pin classes; kinds: soft | broad | hard | info.
  --drift                    run on private copies of BRANCH-REGISTER.md and WORKTREE-REGISTER.md (drift reads the
                             latter beside the former; absent, drift reports it as incomplete). Sections A-G, W and O
                             fold in as DRIFT-* alerts. An exit 0 or
                             1 requires BRANCH-DRIFT.md with section headers P, A-G, M and I. A missing report or
                             section makes the measurement incomplete (exit 3).
OUTPUTS (<lane>/scheduler/): REPORT.md, ALERTS.tsv (current), TRANSITIONS.txt (append-only, created on the first
  transition; only new / changed / cleared), last-run.json. With --check: nothing (see the flag).
  A full run first replaces REPORT.md and last-run.json with a stub ("run <id> started at <time>: no result yet ...";
  last-run.json "exit": null), as soon as --lane is read; its normal end overwrites both. A run that stops early (a
  crash, or a usage refusal after --lane) leaves the stub, never the previous run's result. ALERTS.tsv is not touched
  at the start: the next run reads it as the transition baseline.
EXIT: 0 no open alert. 1 at least one open (unacked, severity "alert") alert. 3 incomplete: any input unreadable
  (including an invalid sha cell or an indented register table row), a git or tool failure, a failed runtime control,
  or inputs that moved during the run (after one retry). 2 usage.
  On an incomplete measurement (exit 3 with a full report) every alert whose input could not be read carries over as
  "unknown" and never transitions to cleared. After a tool crash (exit 3 from the crash handler) ALERTS.tsv is left
  as it was and REPORT.md is the stub.
LANDED: landed = an ancestor of the line that a merge brought in (its tip is not on the line's first-parent chain), or
  an ancestor recorded LANDED in §2; bare ancestry is not a landing.
"""

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
HEX = re.compile(r"^[0-9a-f]{7,40}$")
WPTOK = re.compile(r"\bWP-[A-Z0-9]+(?:-[A-Z0-9]+)*\b")
SEP = re.compile(r"^\|[\s:|-]*$")
ACTIVE = ("FLYING", "HOLDING", "APPROACH")
HEADERS = {
    "edges.tsv": ["before", "after", "kind", "source", "reason", "declared_at"],
    "holds.tsv": ["key", "wp", "blocks", "asked_whom", "asked_at", "last_put_at", "kind", "reason", "resolved_at", "resolution"],
    "bookings.tsv": ["slot", "kind", "label", "start", "expected_end", "state", "booked_by", "declared_at"],
    "acks.tsv": ["key", "until", "by", "reason"],
    "pins.tsv": ["class", "kind", "inputs", "artifacts", "source"],
    "STATUS": ["branch", "tip", "eta_ready", "eta_kind", "confidence", "remaining", "updated"],
}
LOCKFILE = "src/elspeth/web/frontend/package-lock.json"
STALE_MIN = 180  # minutes; STATUS rows are event-driven, so only an "unknown" ETA can go stale
HOLD_H = 2  # hours an open maintainer hold waits before it is re-raised, and the width of each band after that
HORIZON_MIN = 60  # minutes: a READY ETA this close with no landing booked is an alert
QUEUE_MIN = 30  # minutes: a READY branch whose booked window starts later than this is an alert


class Incomplete(Exception):
    pass


def read_text(path, **kw):
    with open(path, encoding="utf-8", **kw) as f:
        return f.read()


# ------------------------------------------------------------------------------------------------ time
def parse_time(v, where, P, allow_unknown=True):
    if v == "-" and allow_unknown:
        return None
    try:
        t = dt.datetime.fromisoformat(v)
    except ValueError:
        P.append(("parse", f"{where}: not an ISO-8601 time: {v!r}"))
        return "BAD"
    if t.tzinfo is None:
        P.append(("parse", f"{where}: time has no UTC offset (use date -Iseconds): {v!r}"))
        return "BAD"
    return t


# ------------------------------------------------------------------------------------------------ git
class Git:
    def __init__(self, repo, odb):
        self.repo = repo
        common = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True, text=True, check=True
        ).stdout.strip()
        self.env = dict(
            os.environ,
            GIT_OBJECT_DIRECTORY=odb,
            GIT_ALTERNATE_OBJECT_DIRECTORIES=common + "/objects",
            LC_ALL="C",
            GIT_AUTHOR_NAME="scheduler",
            GIT_AUTHOR_EMAIL="scheduler@invalid",
            GIT_COMMITTER_NAME="scheduler",
            GIT_COMMITTER_EMAIL="scheduler@invalid",
            GIT_AUTHOR_DATE="2000-01-01T00:00:00+00:00",
            GIT_COMMITTER_DATE="2000-01-01T00:00:00+00:00",
        )
        self.calls = 0

    def run(self, *a, ok=(0,), inp=None):
        self.calls += 1
        r = subprocess.run(["git", "-C", self.repo, *a], capture_output=True, text=True, env=self.env, input=inp)
        if r.returncode not in ok:
            raise Incomplete(f"git {' '.join(a[:3])}... exit {r.returncode}: {r.stderr.strip()[:200]}")
        return r

    def out(self, *a):
        return self.run(*a).stdout

    def is_anc(self, a, b):
        return self.run("merge-base", "--is-ancestor", a, b, ok=(0, 1)).returncode == 0

    def files(self, base, tip):
        """Files changed on tip since its merge-base with base; renames count at both paths."""
        return sorted(set(self.out("diff", "--name-only", "--no-renames", f"{base}...{tip}").split("\n")) - {""})

    def merge(self, a, b, base=None):
        """Trial merge: (clean, conflicted paths, result tree). Exit 0 clean, 1 conflict, else Incomplete.
        With base, a and b may be trees: used to merge two branches' trial results with the line as their base."""
        extra = [f"--merge-base={base}"] if base else []
        r = self.run("merge-tree", "--write-tree", "--name-only", "--no-messages", *extra, a, b, ok=(0, 1))
        lines = [x for x in r.stdout.split("\n") if x]
        if not lines or not HEX.match(lines[0]):
            raise Incomplete(f"merge-tree printed no result tree for {a[:10]} x {b[:10]}")
        return r.returncode == 0, sorted(set(lines[1:])), lines[0]

    def pair(self, line, x, y):
        """Conflict between two branches attributable to THEM, not to the line between their bases: each is merged
        onto the line first, then the two results are merged with the line as their base. Returns
        ("clean"|"conflict"|"unmeasurable", paths)."""
        cx, px, tx = self.merge(line, x)
        cy, py, ty = self.merge(line, y)
        if not (cx and cy):
            return "unmeasurable", sorted(set(px) | set(py))
        c, p, _ = self.merge(tx, ty, base=line)
        return ("clean" if c else "conflict"), p

    def count(self, a, b):
        return int(self.out("rev-list", "--count", f"{a}..{b}").strip())


def landed_on(g, tip, ref, chain, word=None):
    """landed = merged onto ref through a merge (not on its first-parent chain), or recorded LANDED in §2; bare
    ancestry is not a landing. chain is ref's first-parent set of full shas; word is the §2 State word (None = no row,
    and always None for the landing in flight: the record describes the line)."""
    return g.is_anc(tip, ref) and (tip not in chain or word == "LANDED")


def synthetic_controls(g):
    """Positive controls built in the private store every run (no refs). Returns (ok, detail)."""

    def blob(text):
        return g.run("hash-object", "-w", "--stdin", inp=text).stdout.strip()

    def tree(files):
        spec = "".join(f"100644 blob {blob(c)}\t{n}\n" for n, c in sorted(files.items()))
        return g.run("mktree", inp=spec).stdout.strip()

    def commit(t, parent=None):
        a = ["commit-tree", t, "-m", "control"] + (["-p", parent] if parent else [])
        return g.run(*a).stdout.strip()

    def ten(tag="", at=None):
        return "".join((f"{tag}\n" if (tag and i == at) else f"line {i}\n") for i in range(10))

    base_files = {n: ten() for n in "abcd"}
    base = commit(tree(base_files))
    p = commit(tree({**base_files, "a": ten("P", 0), "b": ten("P", 0), "c": ten("P", 0)}), base)
    q = commit(tree({**base_files, "b": ten("Q", 9), "c": ten("Q", 9), "d": ten("Q", 0)}), base)
    r = commit(tree({**base_files, "a": ten("R", 0)}), base)
    s = commit(tree({**base_files, "a": ten("S", 0)}), base)
    # the line moved on after the stale branch T was cut, in the same place T edits; U is cut from the moved line
    line2 = commit(tree({**base_files, "d": ten("L", 5)}), base)
    t = commit(tree({**base_files, "d": ten("T", 5)}), base)
    u = commit(tree({**base_files, "d": ten("L", 5), "c": ten("U", 3)}), line2)
    fp, fq = g.files(base, p), g.files(base, q)
    ov = sorted(set(fp) & set(fq))
    pq = g.pair(base, p, q)
    rs = g.pair(base, r, s)
    tu = g.pair(line2, t, u)
    checks = {
        "files(P)={a,b,c}": fp == ["a", "b", "c"],
        "files(Q)={b,c,d}": fq == ["b", "c", "d"],
        "overlap(P,Q)={b,c}": ov == ["b", "c"],
        "pair(P,Q) clean": pq == ("clean", []),
        "pair(R,S) conflicts on a": rs == ("conflict", ["a"]),
        "pair(stale T, fresh U) is unmeasurable, not a pair conflict": tu == ("unmeasurable", ["d"]),
    }
    return all(checks.values()), checks


# ------------------------------------------------------------------------------------------------ parsers
def md_tables(path, P, scope):
    """Yield (section, subsection, line_no, header, cells) for every markdown table row.
    A table is a header line immediately followed by a separator line and ends at the first non-table line.
    Indented rows are reported and skipped in the caller's scope. A "|" line outside a table is yielded with header
    None (an ORPHAN row): the parsers report it as exit 3, so a row appended after a table's closing blank line can
    never be silently ignored. Every "## " / "### " heading starts a new section; one that is not numbered (or
    "## Register") gets an "other:" name, so its tables are never read as another section's rows."""
    rows = []
    sect = sub = None
    head = None
    lines = read_text(path).splitlines()

    def split(text):
        return [c.strip() for c in text.strip().strip("|").split("|")]

    for idx, ln in enumerate(lines):
        i = idx + 1
        if ln.startswith("## "):
            m = re.match(r"^## (\d+)\.", ln)
            sect = m.group(1) if m else ("Register" if re.match(r"^## Register\b", ln) else "other:" + ln[3:].strip())
            sub = None
            head = None
            continue
        if ln.startswith("### "):
            m = re.match(r"^### (\d+[a-z])\.", ln)
            sub = m.group(1) if m else "other:" + ln[4:].strip()
            head = None
            continue
        if not ln.startswith("|"):
            if sect in scope and ln.lstrip().startswith("|"):
                P.append(("register", f"{os.path.basename(path)}:{i}: indented table row"))
            else:
                head = None  # any non-table line ends the table
            continue
        if head is None:
            nxt = lines[idx + 1] if idx + 1 < len(lines) else ""
            if not SEP.match(ln) and SEP.match(nxt):
                head = split(ln)
                continue
            rows.append((sect, sub, i, None, split(ln)))  # orphan: no header + separator above it
            continue
        if SEP.match(ln):
            continue
        rows.append((sect, sub, i, head, split(ln)))
    return rows


def col(head, cells, name, where, P):
    if name not in head:
        P.append(("register", f"{where}: the table header has no {name!r} column"))
        return None
    if len(cells) != len(head):
        msg = ("register", f"{where}: {len(cells)} cells under a {len(head)}-column header")
        if msg not in P:  # one report per row, not one per column read
            P.append(msg)
        return None
    return cells[head.index(name)]


def owner_of(cell):
    o = cell.split(" (")[0].strip()
    return None if o in ("—", "-", "", "unassigned") else o


def parse_branch_register(path, P):
    s1, s2, s3 = [], [], []
    if not os.path.isfile(path):
        P.append(("register", f"{path}: missing"))
        return s1, s2, s3
    seen = set()
    scope = {"1", "2", "3"}
    for sect, sub, i, head, cells in md_tables(path, P, scope):
        where = f"BRANCH-REGISTER.md:{i} (§{sub or sect})"
        if head is None:
            if sect in scope:
                P.append(("register", f"{where}: a table row outside a table (no header and separator line directly above it)"))
            continue
        if sect == "1" and sub in ("1a", "1b", "1c"):
            seen.add(sub)
            wp, br, own = (col(head, cells, n, where, P) for n in ("WP", "Branch @ tip", "Owner"))
            if None in (wp, br, own):
                continue
            eta = cells[head.index("READY ETA")] if "READY ETA" in head else "-"
            wps = WPTOK.findall(wp)
            if len(wps) != 1:
                P.append(("register", f"{where}: WP cell must hold exactly one WP-* key, found {wps or 'none'}: {wp[:50]!r}"))
                continue
            m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._/-]*) @ ([0-9a-f]{7,40})\b", br)
            if m:
                s1.append(
                    {"line": i, "sub": sub, "wp": wps[0], "branch": m.group(1), "sha": m.group(2), "owner": owner_of(own), "eta": eta}
                )
            elif re.match(r"^none\b", br):
                s1.append({"line": i, "sub": sub, "wp": wps[0], "branch": None, "sha": None, "owner": owner_of(own), "eta": eta})
            else:
                P.append(("register", f"{where}: 'Branch @ tip' is neither 'NAME @ SHA ...' nor 'none ...': {br[:60]!r}"))
        elif sect == "2":
            seen.add("2")
            b, sh, st, own = (col(head, cells, n, where, P) for n in ("Branch", "sha", "State", "Owner"))
            if None in (b, sh, st, own):
                continue
            names = [n.strip() for n in b.split(",")]
            bad = [n for n in names if not NAME.match(n)]
            if bad:
                P.append(("register", f"{where}: not a branch name: {bad}"))
                continue
            shas = re.findall(r"\b[0-9a-f]{7,40}\b", sh)
            if not shas and sh not in ("—", "-", ""):
                P.append(("register", f"{where}: invalid sha cell {sh[:40]!r}"))
                continue
            if shas and len(shas) != len(names):
                P.append(("register", f"{where}: {len(names)} branches but {len(shas)} shas"))
                continue
            word = (st.split() or [""])[0].strip("*:(").upper()
            for n, x in zip(names, shas or [None] * len(names), strict=True):
                s2.append({"line": i, "branch": n, "sha": x, "word": word, "owner": owner_of(own)})
        elif sect == "3":
            seen.add("3")
            b, sh, st = (col(head, cells, n, where, P) for n in ("Branch", "sha", "Proposed disposition"))
            if None in (b, sh, st):
                continue
            names = [n.strip() for n in b.split(",")]
            if [n for n in names if not NAME.match(n)]:
                P.append(("register", f"{where}: not a branch name: {names}"))
                continue
            shas = re.findall(r"\b[0-9a-f]{7,40}\b", sh)
            if not shas and sh not in ("—", "-", ""):
                P.append(("register", f"{where}: invalid sha cell {sh[:40]!r}"))
                continue
            if shas and len(shas) != len(names):
                P.append(("register", f"{where}: {len(names)} branches but {len(shas)} shas"))
                continue
            word = (st.split() or [""])[0].strip("*:(").upper()
            for n, x in zip(names, shas or [None] * len(names), strict=True):
                s3.append({"line": i, "branch": n, "sha": x, "word": word, "owner": None})
    for need in ("1a", "1b", "1c", "2", "3"):
        if need not in seen:
            P.append(("register", f"BRANCH-REGISTER.md: no table rows under §{need}"))
    return s1, s2, s3


def parse_wp_register(path, P):
    """Returns (WP keys, {key: first word of the State cell}, rows read)."""
    keys, states = set(), {}
    if not os.path.isfile(path):
        P.append(("register", f"{path}: missing"))
        return keys, states, 0
    n = 0
    for sect, _sub, i, head, cells in md_tables(path, P, {"Register"}):
        if sect != "Register":
            continue
        if head is None:
            P.append(("register", f"WP-REGISTER.md:{i}: a table row outside a table (no header and separator line directly above it)"))
            continue
        wp = col(head, cells, "WP", f"WP-REGISTER.md:{i}", P)
        st = col(head, cells, "State", f"WP-REGISTER.md:{i}", P)
        if wp is None or st is None:
            continue
        toks = WPTOK.findall(wp)
        if not toks:
            P.append(("register", f"WP-REGISTER.md:{i}: WP cell has no WP-* key: {wp[:50]!r}"))
            continue
        keys.update(toks)
        word = (st.split() or [""])[0].strip("*:(").upper()
        for t in toks:
            states[t] = word
        n += 1
    if n == 0:
        P.append(("register", "WP-REGISTER.md: no rows under '## Register'"))
    return keys, states, n


def parse_tsv(path, header, P, cls, required=True):
    name = os.path.basename(path)
    if not os.path.isfile(path):
        if required:
            P.append((cls, f"{name}: missing (seed it with its header line)"))
        return []
    lines = read_text(path).split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[0].split("\t") != header:
        P.append((cls, f"{name}:1: header must be exactly {chr(9).join(header)!r}"))
        return []
    rows = []
    for i, ln in enumerate(lines[1:], 2):
        c = ln.split("\t")
        if len(c) != len(header):
            P.append((cls, f"{name}:{i}: {len(c)} fields, header has {len(header)}"))
            continue
        if any(x.strip() == "" for x in c):
            P.append((cls, f"{name}:{i}: empty cell (use '-' for none)"))
            continue
        rows.append(dict(zip(header, c, strict=True), _line=i, _file=name))
    return rows


def check_side(rows_by_file, wpkeys, P):
    """Field-level validation of the side files. Returns parsed structures."""
    edges, holds, books, acks = [], [], [], []
    for r in rows_by_file["edges.tsv"]:
        w = f"edges.tsv:{r['_line']}"
        bad = [k for k in ("before", "after") if r[k] not in wpkeys]
        if bad:
            P.append(("side", f"{w}: {', '.join(r[k] for k in bad)} matches no WP-* key in WP-REGISTER"))
            continue
        if r["kind"] not in ("file", "behaviour", "capacity"):
            P.append(("side", f"{w}: kind must be file|behaviour|capacity"))
            continue
        if parse_time(r["declared_at"], w, P, allow_unknown=False) == "BAD":
            continue
        edges.append(r)
    for r in rows_by_file["holds.tsv"]:
        w = f"holds.tsv:{r['_line']}"
        # "-" = a decision that blocks no package (e.g. a process question); any other key must be a real WP key
        blocks = [] if r["blocks"] == "-" else [b.strip() for b in r["blocks"].split(",")]
        bad = [k for k in ([] if r["wp"] == "-" else [r["wp"]]) + blocks if k not in wpkeys]
        if bad:
            P.append(("side", f"{w}: {bad} match no WP-* key in WP-REGISTER"))
            continue
        if r["kind"] not in ("maintainer", "other"):
            P.append(("side", f"{w}: kind must be maintainer|other"))
            continue
        a = parse_time(r["asked_at"], w + " asked_at", P)
        lp = parse_time(r["last_put_at"], w + " last_put_at", P)  # a re-put never resets the ageing clock
        z = parse_time(r["resolved_at"], w + " resolved_at", P)
        if "BAD" in (a, z, lp):
            continue
        if (z is None) != (r["resolution"] == "-"):
            P.append(("side", f"{w}: resolved_at and resolution must both be '-' or both set"))
            continue
        holds.append(dict(r, asked=a, resolved=z, blocks_l=blocks))
    for r in rows_by_file["bookings.tsv"]:
        w = f"bookings.tsv:{r['_line']}"
        if r["slot"] not in ("1", "2"):
            P.append(("side", f"{w}: slot must be 1|2"))
            continue
        if r["kind"] not in ("landing", "run", "evidence", "external"):
            P.append(("side", f"{w}: kind must be landing|run|evidence|external"))
            continue
        if r["state"] not in ("booked", "active", "ended", "released"):
            P.append(("side", f"{w}: state must be booked|active|ended|released"))
            continue
        a = parse_time(r["start"], w + " start", P)
        e = parse_time(r["expected_end"], w + " expected_end", P)
        d = parse_time(r["declared_at"], w + " declared_at", P, allow_unknown=False)
        if "BAD" in (a, e, d):
            continue
        books.append(dict(r, start_t=a, end_t=e))
    for r in rows_by_file["acks.tsv"]:
        w = f"acks.tsv:{r['_line']}"
        u = parse_time(r["until"], w + " until", P, allow_unknown=False)
        if u == "BAD":
            continue
        acks.append(dict(r, until_t=u))
    return edges, holds, books, acks


def parse_statuses(sched, s2, P, check_owner=True):
    """STATUS-<lane>.tsv files. Returns ({lane: [rows]}, lanes_with_file)."""
    owner = {}
    for r in s2:
        owner.setdefault(r["branch"], r["owner"])
    out = {}
    seen = {}
    for path in sorted(glob.glob(os.path.join(sched, "STATUS-*.tsv"))):
        lane = os.path.basename(path)[len("STATUS-") : -len(".tsv")]
        rows = parse_tsv(path, HEADERS["STATUS"], P, "status")
        good = []
        for r in rows:
            w = f"{r['_file']}:{r['_line']}"
            branch = r["branch"]
            if not NAME.match(branch) or not HEX.match(r["tip"]):
                P.append(("status", f"{w}: branch or tip malformed"))
                continue
            first = seen.setdefault(branch, w)
            if first != w:
                P.append(("status", f"{w}: duplicate STATUS row for {branch}, first seen at {first}"))
            if r["eta_kind"] not in ("estimate", "measured"):
                P.append(("status", f"{w}: eta_kind must be estimate|measured"))
                continue
            e = (
                None
                if r["eta_ready"] in ("unknown", "stood-down")
                else parse_time(r["eta_ready"], w + " eta_ready", P, allow_unknown=False)
            )
            u = parse_time(r["updated"], w + " updated", P, allow_unknown=False)
            if "BAD" in (e, u):
                continue
            own = owner.get(branch)
            if check_owner and (own is None or own.replace(" ", "-") != lane):
                P.append(("status", f"{w}: FOREIGN-STATUS: {r['branch']} is owned by {own or 'no lane (no §2 row)'}, not {lane}"))
                continue
            if first == w:
                good.append(dict(r, eta_t=e, updated_t=u, lane=lane))
        out[lane] = good
    return out


def parse_pins(path, P):
    def split(v):
        return [] if v == "-" else [x.strip() for x in v.split(",")]

    rows = parse_tsv(path, HEADERS["pins.tsv"], P, "pins")
    pins = []
    for r in rows:
        if r["kind"] not in ("soft", "broad", "hard", "info"):
            P.append(("pins", f"pins.tsv:{r['_line']}: kind must be soft|broad|hard|info"))
            continue
        pins.append(dict(r, ins=[glob_re(x) for x in split(r["inputs"])], arts=[glob_re(x) for x in split(r["artifacts"])]))
    return pins


def glob_re(g):
    out = ""
    i = 0
    while i < len(g):
        if g.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif g.startswith("**", i):
            out += ".*"
            i += 2
        elif g[i] == "*":
            out += "[^/]*"
            i += 1
        elif g[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(g[i])
            i += 1
    if g.endswith("/"):
        out += ".*"
    return re.compile("^" + out + "$")


def hits(files, pats):
    return any(p.match(f) for f in files for p in pats)


# ------------------------------------------------------------------------------------------------ drift fold
def run_drift(drift, repo, line, tmp, reg):
    """(exit code, {section letter: entries}, fault). fault names why an exit 0 or 1 cannot be trusted: no
    BRANCH-DRIFT.md, or missing section headers."""
    d = tempfile.mkdtemp(dir=tmp, prefix="drift-")
    shutil.copyfile(reg, os.path.join(d, "BRANCH-REGISTER.md"))
    wreg = os.path.join(os.path.dirname(reg), "WORKTREE-REGISTER.md")
    if os.path.isfile(wreg):  # drift reads it beside --register; when it is absent, drift itself reports P (exit 3)
        shutil.copyfile(wreg, os.path.join(d, "WORKTREE-REGISTER.md"))
    r = subprocess.run(
        ["bash", drift, "--repo", repo, "--register", os.path.join(d, "BRANCH-REGISTER.md"), "--line", line],
        capture_output=True,
        text=True,
    )
    out = os.path.join(d, "BRANCH-DRIFT.md")
    sections = {}
    if os.path.isfile(out):
        cur = None
        for ln in read_text(out).splitlines():
            m = re.match(r"^## ([A-Z])\. ", ln)
            if m:
                cur = m.group(1)
                sections[cur] = []
                continue
            if cur and ln.startswith("- ") and ln != "- none":
                sections[cur].append(ln[2:])
    fault = None
    if r.returncode in (0, 1):
        missing = [s for s in "PABCDEFGMI" if s not in sections]
        if not os.path.isfile(out):
            fault = f"branch-drift.sh exit {r.returncode} but wrote no BRANCH-DRIFT.md"
        elif missing:
            prefix = f"branch-drift.sh exit {r.returncode} but its BRANCH-DRIFT.md"
            if sections:
                fault = f"{prefix} is missing sections: {', '.join(missing)}"
            else:
                fault = f'{prefix} has no "## X. " section header'
    return r.returncode, sections, fault


# ------------------------------------------------------------------------------------------------ main run
def measure(a, now):
    P = []  # (input class, message)
    alerts = {}  # key -> dict(cls, severity, detail)
    info = {}
    failed = set()  # input classes that failed: their alert classes carry over

    def alert(key, cls, detail, severity="alert", sig=None):
        """sig is what a transition compares: the stable part of the finding, never a clock-derived number."""
        alerts[key] = {"cls": cls, "severity": severity, "detail": detail, "sig": detail if sig is None else sig}

    lane, sched = a.lane, os.path.join(a.lane, "scheduler")
    reg = os.path.join(lane, "BRANCH-REGISTER.md")
    nP = len(P)
    s1, s2, s3 = parse_branch_register(reg, P)
    wpkeys, wpstate, wprows = parse_wp_register(os.path.join(lane, "WP-REGISTER.md"), P)
    if len(P) > nP:
        failed.add("register")
    nP = len(P)
    side_rows = {
        f: parse_tsv(os.path.join(sched, f), HEADERS[f], P, "side") for f in ("edges.tsv", "holds.tsv", "bookings.tsv", "acks.tsv")
    }
    edges, holds, books, acks = check_side(side_rows, wpkeys, P)
    if len(P) > nP:
        failed.add("side")
    nP = len(P)
    # ownership cannot be judged on an unreadable register: that row is already exit 3, not a second error
    statuses = parse_statuses(sched, s2, P, check_owner="register" not in failed)
    if len(P) > nP:
        failed.add("status")
    nP = len(P)
    pins = parse_pins(os.path.join(sched, "pins.tsv"), P)
    if len(P) > nP:
        failed.add("pins")
    info["rows"] = dict(
        [(f"§{x}", sum(1 for r in s1 if r["sub"] == x)) for x in ("1a", "1b", "1c")]
        + [
            ("§2", len({r["line"] for r in s2})),
            ("§3", len({r["line"] for r in s3})),
            ("WP", wprows),
            ("edges", len(side_rows["edges.tsv"])),
            ("holds", len(side_rows["holds.tsv"])),
            ("bookings", len(side_rows["bookings.tsv"])),
            ("acks", len(side_rows["acks.tsv"])),
            ("pins", len(pins)),
            ("STATUS", sum(len(v) for v in statuses.values())),
        ]
    )
    if a.check:
        return P, {}, info, failed, {}

    odb = tempfile.mkdtemp(dir=a.tmp, prefix="odb-")
    g = Git(a.repo, odb)
    ok, checks = synthetic_controls(g)
    info["controls"] = checks
    if not ok:
        P.append(("git", f"runtime positive control failed: {checks}"))
        failed.add("git")
        return P, alerts, info, failed, {}

    line = g.out("rev-parse", "--verify", a.line + "^{commit}").strip()
    info["line"] = line
    heads = {}
    for ref in g.out("for-each-ref", "--format=%(objectname) %(refname:short)", "refs/heads").splitlines():
        sha, n = ref.split(" ", 1)
        heads[n] = sha
    # full refs outside refs/heads (a register row may name one, e.g. refs/lane-x/keep): as branch-drift reads them
    other_refs = {}
    for ref in g.out("for-each-ref", "--format=%(objectname) %(refname)").splitlines():
        sha, n = ref.split(" ", 1)
        if not n.startswith("refs/heads/"):
            other_refs[n] = sha
    ltb = None
    if a.landing_wt and os.path.isdir(a.landing_wt):
        h = subprocess.run(["git", "-C", a.landing_wt, "rev-parse", "HEAD"], capture_output=True, text=True)
        landing = h.stdout.strip()
        if h.returncode == 0 and landing != line:
            if g.is_anc(line, landing):
                ltb = landing
            elif not g.is_anc(landing, line):
                info["landing_diverged"] = True
                tips = f"landing HEAD {landing[:10]} and line tip {line[:10]}"
                if g.run("merge-base", line, landing, ok=(0, 1)).returncode == 0:
                    alert("LANDING-BASE-STALE", "landing", f"{tips}: the landing was prepared on an older line tip")
                else:
                    P.append(("git", f"{tips} have no merge base"))
                    failed.add("git")
    info["line_to_be"] = ltb
    line_fp = set(g.out("rev-list", "--first-parent", line).split())  # once per run: landed_on's chain for the line
    ltb_fp = set(g.out("rev-list", "--first-parent", ltb).split()) if ltb else set()

    # ---- §1 tips and per-branch measurements ------------------------------------------------------------
    s2by = {}
    for r in s2:
        s2by.setdefault(r["branch"], r)
    per = {}
    if "register" not in failed:
        for r in s1:
            b = r["branch"]
            if b is None:
                continue
            if b not in heads:
                alert(f"ABSENT-1:{b}", "tips", f"§1 ({r['sub']}, line {r['line']}) names {b}, which does not exist")
                continue
            tip = heads[b]
            if not tip.startswith(r["sha"]):
                moving = s2by.get(b, {}).get("word") in ("FLYING", "APPROACH")  # as branch-drift: a move there is expected
                alert(
                    f"TIP-1:{b}",
                    "tips",
                    f"§1 line {r['line']} records {r['sha']}, git has {tip[:10]}",
                    severity="info" if moving else "alert",
                    sig=f"{r['sha']} -> {tip[:10]}",
                )
            m = {
                "wp": r["wp"],
                "sub": r["sub"],
                "tip": tip,
                "files": g.files(line, tip),
                "behind": g.count(tip, line),
                "ahead": g.count(line, tip),
                "landed": landed_on(g, tip, line, line_fp, s2by.get(b, {}).get("word")),
                "owner": r["owner"],
            }
            mb = g.out("merge-base", line, tip).strip()
            m["line_overlap"] = sorted(set(m["files"]) & set(g.files(mb, line)) if mb != line else set())
            m["conflict_line"] = g.merge(line, tip)
            if ltb:
                m["behind_ltb"] = g.count(tip, ltb)
                m["conflict_ltb"] = g.merge(ltb, tip)
                m["landed_ltb"] = landed_on(g, tip, ltb, ltb_fp)
            per[b] = m
            holding = r["sub"] == "1c"  # a holding package is known to need a re-carry: information, not an alert
            if not m["landed"] and not m["conflict_line"][0]:
                alert(
                    f"CONFLICT:{b}|line",
                    "conflict",
                    f"trial merge onto the line conflicts in {len(m['conflict_line'][1])}: {', '.join(m['conflict_line'][1][:6])}",
                    severity="info" if holding else "alert",
                )
            if ltb and not m["landed_ltb"] and not m["conflict_ltb"][0]:
                alert(
                    f"CONFLICT:{b}|line-to-be",
                    "conflict",
                    f"trial merge onto the landing in flight conflicts: {', '.join(m['conflict_ltb'][1][:6])}",
                    severity="info" if holding else "alert",
                )
            if LOCKFILE in m["files"] and not m["landed"]:
                alert(
                    f"LOCK-CHANGED:{b}",
                    "pins",
                    f"changes {LOCKFILE}: the frontend dependency link refuses a lock that differs from the linked node_modules",
                )

    # ---- edges: WP -> branch, order, violations, cycles -----------------------------------------------------
    wp_branch = {}
    for r in s1:
        if r["branch"]:
            wp_branch.setdefault(r["wp"], r["branch"])

    def wp_state(wp):
        b = wp_branch.get(wp)
        if not b or b not in per:
            return "landed" if wpstate.get(wp) == "LANDED" else "absent"
        if per[b]["landed"]:
            return "landed"
        if ltb and per[b].get("landed_ltb"):
            return "landing"
        return "open"

    ordered = set()
    if "side" not in failed and "register" not in failed:
        for e in edges:
            ordered.add(frozenset((e["before"], e["after"])))
            sb, sa = wp_state(e["before"]), wp_state(e["after"])
            if sa in ("landed", "landing") and sb not in ("landed",) and not (sa == "landing" and sb == "landing"):
                alert(
                    f"EDGE-VIOLATED:{e['before']}>{e['after']}",
                    "edges",
                    f"{e['after']} is {sa} but {e['before']} (must land before it, {e['kind']}, {e['source']}) is {sb}",
                )
        graph = {}
        for e in edges:
            graph.setdefault(e["before"], set()).add(e["after"])
        color = {}

        def dfs(n, stack):
            color[n] = 1
            for m in sorted(graph.get(n, ())):
                if color.get(m) == 1:
                    cyc = [*stack[stack.index(m) :], m]
                    alert(f"CYCLE:{'>'.join(cyc)}", "edges", "edges form a cycle; nothing past it can be ordered")
                elif not color.get(m):
                    dfs(m, [*stack, m])
            color[n] = 2

        for n in sorted(graph):
            if not color.get(n):
                dfs(n, [n])

    # ---- pairwise overlap, conflict, soft overlap ---------------------------------------------------------------
    names = sorted(b for b in per if not per[b]["landed"])
    pairs = []
    for i, x in enumerate(names):
        for y in names[i + 1 :]:
            fx, fy = per[x]["files"], per[y]["files"]
            ov = sorted(set(fx) & set(fy))
            # measured on what they will land onto: the landing in flight when there is one, else the line
            verdict, conf = g.pair(ltb or line, per[x]["tip"], per[y]["tip"])
            clean = verdict != "conflict"
            is_ord = frozenset((per[x]["wp"], per[y]["wp"])) in ordered or per[x]["wp"] == per[y]["wp"]
            soft = []
            if "pins" not in failed:
                for p in pins:
                    if p["kind"] not in ("soft", "broad"):
                        continue
                    xi, xa, yi, ya = hits(fx, p["ins"]), hits(fx, p["arts"]), hits(fy, p["ins"]), hits(fy, p["arts"])
                    if xa and ya:
                        continue  # already a file overlap
                    # broad classes ("all of src") fire only across inputs and artifact, never inputs with inputs
                    if (xi and ya) or (xa and yi) or (p["kind"] == "soft" and xi and yi):
                        soft.append(p["class"])
            pairs.append(
                {"a": x, "b": y, "overlap": ov, "clean": clean, "verdict": verdict, "conflicts": conf, "ordered": is_ord, "soft": soft}
            )
            k = f"{x}|{y}"
            if not clean:
                alert(
                    f"CONFLICT:{k}",
                    "conflict",
                    f"trial merge conflicts in {len(conf)}: {', '.join(conf[:6])}"
                    + (" (ordered by an edge)" if is_ord else " (NO edge orders these packages)"),
                    severity="info" if is_ord else "alert",
                )
            if ov:
                alert(f"OVERLAP:{k}", "overlap", f"{len(ov)} shared files: {', '.join(ov[:6])}", severity="info")
            if soft:
                alert(f"SOFT-OVERLAP:{k}", "pins", f"shared pin classes: {', '.join(soft)}", severity="info")

    # ---- branch-drift fold + independent cross-check ----------------------------------------------------------
    drift_rc, sect, drift_fault = run_drift(a.drift, a.repo, a.line, a.tmp, reg)
    info["drift_exit"] = drift_rc
    if drift_fault or drift_rc not in (0, 1) or sect.get("P"):
        failed.add("drift")
        # never an empty list: a failed drift with an empty (or "- none") P section still makes the run incomplete
        for x in [drift_fault] if drift_fault else (sect.get("P") or [f"branch-drift.sh failed (exit {drift_rc})"]):
            P.append(("drift", x))
    else:
        for s in "ABCDEFGWO":  # every section that makes drift exit 1
            for x in sect.get(s, []):
                nm = re.search(r"`([^`]+)`", x)
                k = f"DRIFT-{s}:{nm.group(1) if nm else hashlib.sha1(x.encode()).hexdigest()[:10]}"
                sg = re.sub(r"\bline \d+: ", "", x)
                if k in alerts:
                    alert(k, "drift", alerts[k]["detail"] + "; " + x, sig=alerts[k]["sig"] + "; " + sg)
                else:
                    alert(k, "drift", x, sig=sg)
        if "register" not in failed:
            mine = {"B": set(), "C": set(), "M": set(), "F": set()}
            for r in s2 + s3:
                n = r["branch"]
                full_ref = n.startswith("refs/") and not n.startswith("refs/heads/")
                cur = other_refs.get(n) if full_ref else heads.get(n)
                if cur is None:
                    # as branch-drift: a PRE-REGISTERED row with no sha is not yet created (I, not B)
                    if r["word"] != "DELETED" and not (r["word"] == "PRE-REGISTERED" and r["sha"] is None):
                        mine["B"].add(n)
                elif r["word"] == "DELETED" and not full_ref:  # as branch-drift: F is for branches only
                    mine["F"].add(n)
                elif r["sha"] and not cur.startswith(r["sha"]):
                    mine["M" if r["word"] in ("FLYING", "APPROACH") else "C"].add(n)
            for s, ms in mine.items():
                theirs = {m.group(1) for x in sect.get(s, []) for m in [re.search(r"`([^`]+)`", x)] if m}
                if s == "F":
                    theirs = {n for n in theirs if any(n == r["branch"] and r["word"] == "DELETED" for r in s2 + s3)}
                for n in sorted(ms ^ theirs):
                    alert(
                        f"DRIFT-DISAGREE:{s}:{n}",
                        "drift",
                        f"section {s}: {'scheduler' if n in ms else 'branch-drift'} reports {n}, the other does not",
                    )

    # ---- statuses ---------------------------------------------------------------------------------------------
    if "status" not in failed and "register" not in failed:
        # Required STATUS rows cover in-flight packages (the unlanded §1 branches).
        lanes_active = {}
        for b, m in per.items():
            own = s2by.get(b, {}).get("owner") or m["owner"]
            if not m["landed"] and own:
                lanes_active.setdefault(own.replace(" ", "-"), []).append(b)
        for ln, brs in sorted(lanes_active.items()):
            if ln not in statuses:
                alert(f"NO-STATUS:{ln}", "status", f"owns in-flight {', '.join(sorted(brs))} and has no STATUS-{ln}.tsv")
                continue
            rowed = {r["branch"] for r in statuses[ln]}
            for b in sorted(set(brs) - rowed):
                alert(f"STATUS-MISSING-ROW:{b}", "status", f"STATUS-{ln}.tsv has no row for in-flight {b}")
        for ln, rows in statuses.items():
            for r in rows:
                b = r["branch"]
                if r["eta_ready"] == "stood-down":
                    alert(
                        f"STOOD-DOWN:{b}",
                        "status",
                        f"Lane {ln} stood down (updated {r['updated']}, remaining {r['remaining']})",
                        severity="info",
                        sig="stood-down",
                    )
                if b not in heads:
                    continue
                landed = landed_on(g, heads[b], line, line_fp, s2by.get(b, {}).get("word"))
                if not heads[b].startswith(r["tip"]):
                    alert(
                        f"STALE-TIP:{b}",
                        "status",
                        f"STATUS-{ln} is about {r['tip'][:10]}; the branch is at {heads[b][:10]}",
                        sig=f"{r['tip'][:10]} vs {heads[b][:10]}",
                    )
                age = (now - r["updated_t"]).total_seconds() / 60
                if r["eta_ready"] == "unknown" and age > STALE_MIN and not landed:
                    alert(
                        f"STATUS-STALE:{b}",
                        "status",
                        f"STATUS-{ln} row updated {int(age)} min ago (threshold {STALE_MIN})",
                        sig=f"stale since {r['updated']}",
                    )
                st = s2by.get(b, {}).get("word")
                if r["eta_t"] and r["eta_t"] < now and st != "APPROACH" and not landed:
                    alert(f"ETA-PASSED:{b}", "status", f"READY ETA {r['eta_ready']} ({r['eta_kind']}) has passed; state {st}")

    # ---- holds ------------------------------------------------------------------------------------------------
    if "side" not in failed:
        for h in holds:
            if h["resolved"] is not None or h["kind"] != "maintainer":
                continue
            if h["asked"] is None:
                alert(f"HOLD-NO-TIME:{h['key']}", "holds", "open maintainer hold with asked_at unknown: ageing cannot be measured")
                continue
            age = (now - h["asked"]).total_seconds() / 3600
            if age >= HOLD_H:
                band = int((age - HOLD_H) // HOLD_H)
                alert(
                    f"HOLD-AGEING:{h['key']}",
                    "holds",
                    f"first asked {h['asked_whom']} {age:.1f} h ago (band {band}: re-raised once per {HOLD_H} h); "
                    f"last re-put {h['last_put_at']}; blocks {h['blocks']}",
                    sig=f"band {band}",
                )

    # ---- windows: measured durations, occupancy, READY-NO-WINDOW ----------------------------------------------
    runs = []
    run_files = sorted(glob.glob(a.runs_glob)) if a.runs_glob is not None else []
    for f in run_files:
        try:
            t = read_text(f, errors="replace")
            running = not os.path.exists(os.path.join(os.path.dirname(f), "chain.exit")) and (now.timestamp() - os.path.getmtime(f)) < 5400
        except OSError as exc:
            P.append(("runs", f"{f}: cannot read run results: {exc.strerror}"))
            failed.add("runs")
            continue
        st_ = re.search(r"start=(\d\d:\d\d:\d\d)", t)
        en = re.findall(r"end=(\d\d:\d\d:\d\d)", t)
        ex = re.search(r"final exit=(\d+)", t)
        mem = re.search(r"stack: (\d+) member", t)
        d = None
        if st_ and en:
            # bare clock times from one host's clock: only their difference is used, so any one zone serves
            s_ = dt.datetime.strptime(st_.group(1), "%H:%M:%S").replace(tzinfo=dt.UTC)
            e_ = dt.datetime.strptime(en[-1], "%H:%M:%S").replace(tzinfo=dt.UTC)
            d = round(((e_ - s_).total_seconds() % 86400) / 60, 1)
        runs.append(
            {
                "run": os.path.basename(os.path.dirname(f)),
                "minutes": d,
                "exit": ex and int(ex.group(1)),
                "members": mem and int(mem.group(1)),
                "running": running and not ex,
            }
        )
    green1 = [r["minutes"] for r in runs if r["exit"] == 0 and r["members"] == 1 and r["minutes"] is not None]
    info["windows"] = {
        "matched": len(run_files) if a.runs_glob is not None else None,
        "runs": runs,
        "green_single": {
            "n": len(green1),
            "min": min(green1, default=None),
            "median": statistics.median(green1) if green1 else None,
            "max": max(green1, default=None),
        }
        if a.runs_glob is not None
        else None,
        "bundle": "unmeasured (no multi-member run recorded)" if not any((r["members"] or 0) > 1 for r in runs) else "see runs",
    }
    if "side" not in failed and "register" not in failed:
        live = [b for b in books if b["state"] in ("booked", "active")]
        for b, m in per.items():
            if m["landed"]:
                continue
            st = s2by.get(b, {}).get("word")
            own = [x for x in live if x["kind"] == "landing" and x["label"] == b]
            eta = next((r["eta_t"] for rows in statuses.values() for r in rows if r["branch"] == b and r["eta_t"]), None)
            if st == "APPROACH" and not own:
                alert(f"READY-NO-WINDOW:{b}", "windows", "READY (APPROACH) and no landing booked")
            elif st == "APPROACH" and own and all(x["start_t"] and x["start_t"] > now + dt.timedelta(minutes=QUEUE_MIN) for x in own):
                alert(f"READY-NO-WINDOW:{b}", "windows", f"READY and its window starts more than {QUEUE_MIN} min from now")
            elif eta and now <= eta <= now + dt.timedelta(minutes=HORIZON_MIN) and not own:
                alert(
                    f"READY-NO-WINDOW:{b}", "windows", f"READY ETA {eta.isoformat()} is within {HORIZON_MIN} min and no landing is booked"
                )

    # ---- worktrees ----------------------------------------------------------------------------------------------
    cur = {}
    for wl in [*g.out("worktree", "list", "--porcelain").splitlines(), ""]:
        if wl == "":
            if (
                cur.get("locked")
                and cur.get("branch") in heads
                and landed_on(g, heads[cur["branch"]], line, line_fp, s2by.get(cur["branch"], {}).get("word"))
            ):
                alert(f"WT-LOCKED:{cur['wt']}", "worktrees", f"locked worktree on {cur['branch']}, which is landed (blocks cleanup)")
            cur = {}
            continue
        if wl.startswith("worktree "):
            cur["wt"] = wl[9:]
        elif wl.startswith("branch refs/heads/"):
            cur["branch"] = wl[18:]
        elif wl.startswith("locked"):
            cur["locked"] = True

    info.update(
        per=per,
        pairs=pairs,
        s1=s1,
        git_calls=g.calls,
        statuses={k: len(v) for k, v in statuses.items()},
        holds=holds,
        edges=edges,
        bookings=books,
        acks=acks,
    )
    shutil.rmtree(odb, ignore_errors=True)
    return P, alerts, info, failed, {"acks": acks}


CLASS_DEPS = {
    "tips": {"register", "git"},
    "conflict": {"register", "git"},
    "overlap": {"register", "git"},
    "pins": {"register", "git", "pins"},
    "edges": {"register", "side", "git"},
    "drift": {"drift", "register"},
    "status": {"status", "register", "git"},
    "holds": {"side"},
    "windows": {"register", "side", "status"},
    "worktrees": {"git", "register"},
}


def snapshot(a):
    h = hashlib.sha256()
    for args in (["for-each-ref", "--format=%(objectname) %(refname)"], ["worktree", "list", "--porcelain"]):
        h.update(subprocess.run(["git", "-C", a.repo, *args], capture_output=True).stdout)
    sched = os.path.join(a.lane, "scheduler")
    for f in [
        os.path.join(a.lane, "BRANCH-REGISTER.md"),
        os.path.join(a.lane, "WP-REGISTER.md"),
        *sorted(glob.glob(os.path.join(sched, "*.tsv"))),
    ]:
        h.update(f.encode())
        if os.path.isfile(f):
            with open(f, "rb") as fh:
                h.update(fh.read())
    if a.landing_wt and os.path.isdir(a.landing_wt):
        h.update(subprocess.run(["git", "-C", a.landing_wt, "rev-parse", "HEAD"], capture_output=True).stdout)
    return h.hexdigest()


def read_alerts(path):
    prev = {}
    if os.path.isfile(path):
        for row in read_text(path).splitlines()[1:]:
            c = row.split("\t")
            if len(c) == 6:
                prev[c[0]] = {"cls": c[1], "severity": c[2], "state": c[3], "sig": c[4], "detail": c[5]}
    return prev


def atomic_write(path, text):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".sched-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def main_checkout():
    """The main checkout of the git repository holding the current directory (the first `git worktree list` entry),
    or None outside a git repository."""
    r = subprocess.run(["git", "worktree", "list", "--porcelain"], capture_output=True, text=True)
    first = r.stdout.split("\n", 1)[0]
    if r.returncode != 0 or not first.startswith("worktree "):
        return None
    return first[len("worktree ") :]


def integration_branch(repo):
    """`git config elspeth.integrationBranch` read in repo, or None when it is unset."""
    r = subprocess.run(["git", "-C", repo, "config", "--get", "elspeth.integrationBranch"], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def worktree_top(path):
    """True when path is the top directory of a git worktree whose HEAD resolves. A plain directory, or one nested
    inside some other checkout, would otherwise be read as "no landing in flight" or as that checkout's HEAD."""
    top = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    head = subprocess.run(["git", "-C", path, "rev-parse", "--verify", "-q", "HEAD"], capture_output=True, text=True)
    if top.returncode != 0 or head.returncode != 0:
        return False
    return os.path.realpath(top.stdout.strip()) == os.path.realpath(path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--lane", default=None)
    ap.add_argument("--repo", default=None)
    ap.add_argument("--line", default=None)
    ap.add_argument("--drift", default=os.path.join(here, "branch-drift.sh"))
    ap.add_argument("--landing-wt", default=None)
    ap.add_argument("--runs-glob", default=None)
    ap.add_argument("--tmp", default=os.path.expanduser("~/.pt/scheduler"))
    ap.add_argument("--now", default=None)
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    for k, v in vars(a).items():
        if isinstance(v, str) and not v.strip():
            # an empty value is a usage error, never a request for the default (an empty --repo reads the cwd)
            print(f"scheduler: --{k.replace('_', '-')} was given an empty value; give a value or leave the flag out", file=sys.stderr)
            return 2
    try:
        now = dt.datetime.fromisoformat(a.now) if a.now else dt.datetime.now().astimezone()
        if now.tzinfo is None:
            raise ValueError
    except ValueError:
        print("scheduler: --now must be ISO-8601 with an offset", file=sys.stderr)
        return 2
    if a.lane is None or not os.path.isdir(a.lane):
        print(
            f"scheduler: --lane DIR is required and must be a directory (got {a.lane!r}): the lane folder holding "
            "BRANCH-REGISTER.md, WP-REGISTER.md and scheduler/",
            file=sys.stderr,
        )
        return 2
    run_id = now.strftime("%Y%m%dT%H%M%S") + "-" + hashlib.sha1(os.urandom(8)).hexdigest()[:6]
    sched = os.path.join(a.lane, "scheduler")
    if not a.check and os.path.isdir(sched):
        # The normal end overwrites both; a run that stops before it leaves this stub, never the last run's result.
        # ALERTS.tsv is left alone: the next run reads it as the transition baseline.
        started = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        stub = f"run {run_id} started at {started}: no result yet. If this remains, the run failed; read its exit code."
        atomic_write(os.path.join(sched, "REPORT.md"), stub + "\n")
        atomic_write(os.path.join(sched, "last-run.json"), json.dumps({"run_id": run_id, "exit": None, "status": stub}, indent=1) + "\n")
    if a.repo is None:
        a.repo = main_checkout()
        if a.repo is None:
            print("scheduler: not inside a git repository; run it from one or give --repo", file=sys.stderr)
            return 2
    if a.line is None:
        a.line = integration_branch(a.repo)
        if a.line is None:
            print("scheduler: set --line or git config elspeth.integrationBranch", file=sys.stderr)
            return 2
    if a.landing_wt is not None and not os.path.isdir(a.landing_wt):
        print(f"scheduler: --landing-wt {a.landing_wt!r} is not a directory", file=sys.stderr)
        return 2
    if a.landing_wt is not None and not worktree_top(a.landing_wt):
        print(
            f"scheduler: --landing-wt {a.landing_wt!r} is not the top of a git worktree with a HEAD; give the landing worktree itself",
            file=sys.stderr,
        )
        return 2
    os.makedirs(a.tmp, exist_ok=True)
    if not os.path.isdir(sched):
        print(f"scheduler: {sched} is missing", file=sys.stderr)
        return 3
    run_tmp = tempfile.mkdtemp(dir=a.tmp, prefix="run-")
    a.tmp = run_tmp
    try:
        for _attempt in (1, 2):
            before = snapshot(a)
            try:
                P, alerts, info, failed, extra = measure(a, now)
            except Incomplete as e:
                P, alerts, info, failed, extra = [("git", str(e))], {}, {}, {"git"}, {}
            moved = snapshot(a) != before
            if not moved or a.check:
                break
        if moved and not a.check:
            P.append(("git", "inputs (refs, worktrees, registers or scheduler files) moved during the run, twice"))
            failed.add("git")
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)
    if a.check:
        for c, m in P:
            print(f"scheduler: INCOMPLETE [{c}]: {m}", file=sys.stderr)
        rows = " ".join(f"{k}={v}" for k, v in info.get("rows", {}).items())
        print(f"scheduler --check: {'OK' if not P else f'{len(P)} problem(s)'}; rows read: {rows}")
        return 3 if P else 0

    # ---- acks, carry-over, transitions ----------------------------------------------------------------------
    acks = {x["key"]: x for x in extra.get("acks", [])}
    prev = read_alerts(os.path.join(sched, "ALERTS.tsv"))
    cur = {}
    for k, v in alerts.items():
        st = "open"
        if k in acks:
            st = "acked" if acks[k]["until_t"] > now else "open (ack expired)"
        cur[k] = dict(v, state=st)
    for k, v in prev.items():
        if k not in cur and (CLASS_DEPS.get(v["cls"], {"git"}) & failed or "git" in failed):
            cur[k] = dict(v, state="unknown")
    trans = []
    for k in sorted(set(prev) | set(cur)):
        p, c = prev.get(k), cur.get(k)
        if c and c["state"] == "unknown":
            continue
        if p is None:
            trans.append(("new", k, c))
        elif c is None:
            trans.append(("cleared", k, p))
        elif ((p["sig"], p["state"], p["severity"]) != (c["sig"], c["state"], c["severity"]) and p["state"] != "unknown") or (
            p["state"] == "unknown" and (p["sig"], p["severity"]) != (c["sig"], c["severity"])
        ):
            trans.append(("changed", k, c))
    code = 3 if P else (1 if any(v["severity"] == "alert" and v["state"].startswith("open") for v in cur.values()) else 0)

    atomic_write(
        os.path.join(sched, "ALERTS.tsv"),
        "key\tclass\tseverity\tstate\tsig\tdetail\n"
        + "".join(
            f"{k}\t{v['cls']}\t{v['severity']}\t{v['state']}\t{v['sig'].replace(chr(9), ' ')}\t{v['detail'].replace(chr(9), ' ')}\n"
            for k, v in sorted(cur.items())
        ),
    )
    if trans:
        with open(os.path.join(sched, "TRANSITIONS.txt"), "a", encoding="utf-8") as f:
            for kind, k, v in trans:
                f.write(
                    f"{run_id}\t{now.isoformat(timespec='seconds')}\t{kind}\t{k}\t{v['severity']}\t{v['detail'].replace(chr(9), ' ')}\n"
                )
    report(a, sched, now, run_id, code, P, cur, info, trans)
    lr = {
        "run_id": run_id,
        "now": now.isoformat(timespec="seconds"),
        "exit": code,
        "incomplete": [f"[{c}] {m}" for c, m in P],
        "failed_inputs": sorted(failed),
        "repo": a.repo,
        "line_ref": a.line,
        "line": info.get("line"),
        "line_to_be": info.get("line_to_be"),
        "drift_exit": info.get("drift_exit"),
        "controls": info.get("controls"),
        "git_calls": info.get("git_calls"),
        "alerts": len(cur),
        "transitions": len(trans),
        "windows": info.get("windows", {}).get("green_single"),
    }
    atomic_write(os.path.join(sched, "last-run.json"), json.dumps(lr, indent=1, default=str) + "\n")
    for c, m in P:
        print(f"scheduler: INCOMPLETE [{c}]: {m}", file=sys.stderr)
    print(
        f"scheduler: exit {code}; {sum(v['state'].startswith('open') and v['severity'] == 'alert' for v in cur.values())} open alerts, "
        f"{len(trans)} transitions; report {os.path.join(sched, 'REPORT.md')}"
    )
    return code


def report(a, sched, now, run_id, code, P, cur, info, trans):
    ltb = info.get("line_to_be")
    landing_label = ltb[:10] if ltb else ("none" if info.get("landing_diverged") else "none (no landing merge in flight)")
    L = [
        "# SCHEDULER REPORT (generated; do not edit)",
        "",
        f"- run {run_id} at {now.isoformat(timespec='seconds')}; exit {code}",
        f"- line {str(info.get('line'))[:10]}; line-to-be {landing_label}",
    ]
    if a.landing_wt is None:
        L.append("- landing worktree: not given (--landing-wt absent; nothing measured against a line-to-be)")
    if a.runs_glob is None:
        L.append("- windows: not measured (--runs-glob absent)")
    L += [
        f"- runtime controls: {info.get('controls')}",
        f"- branch-drift.sh exit {info.get('drift_exit')}",
        "",
    ]
    L += [f"## INCOMPLETE ({len(P)})"] + ([f"- [{c}] {m}" for c, m in P] or ["- none"]) + [""]
    for title, pred in (
        ("Open alerts", lambda v: v["severity"] == "alert" and v["state"].startswith("open")),
        ("Acked", lambda v: v["state"] == "acked"),
        ("Unknown (input unreadable; carried over)", lambda v: v["state"] == "unknown"),
        ("Information", lambda v: v["severity"] == "info" and v["state"] != "unknown"),
    ):
        items = [(k, v) for k, v in sorted(cur.items()) if pred(v)]
        L += [f"## {title} ({len(items)})"] + ([f"- `{k}`: {v['detail']}" for k, v in items] or ["- none"]) + [""]
    L += [f"## Transitions this run ({len(trans)})"] + ([f"- {t}: `{k}`" for t, k, _ in trans] or ["- none"]) + [""]
    per = info.get("per", {})
    if per:
        L += [
            "## In-flight branches (§1), measured",
            "",
            "| § | WP | branch | tip | ahead | behind line | behind line-to-be | files | line overlap | onto line | onto line-to-be |",
            "|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for b, m in per.items():
            cl = "landed" if m["landed"] else ("clean" if m["conflict_line"][0] else f"CONFLICT {len(m['conflict_line'][1])}")
            ct = (
                "-"
                if "conflict_ltb" not in m
                else ("landing" if m.get("landed_ltb") else ("clean" if m["conflict_ltb"][0] else f"CONFLICT {len(m['conflict_ltb'][1])}"))
            )
            L.append(
                f"| {m['sub']} | {m['wp']} | {b} | {m['tip'][:10]} | {m['ahead']} | {m['behind']} | {m.get('behind_ltb', '-')} | {len(m['files'])} | {len(m['line_overlap'])} | {cl} | {ct} |"
            )
        L.append("")
    pairs = info.get("pairs", [])
    if pairs:
        L += [
            "## Pairs (unlanded §1 branches)",
            "",
            "| a | b | shared files | trial merge | ordered by edge | soft pins |",
            "|---|---|---|---|---|---|",
        ]
        for p in pairs:
            L.append(
                f"| {p['a']} | {p['b']} | {len(p['overlap'])} | {'CONFLICT ' + str(len(p['conflicts'])) if p['verdict'] == 'conflict' else ('unmeasurable (re-carry first: conflicts with the base)' if p['verdict'] == 'unmeasurable' else 'clean')} | {'yes' if p['ordered'] else 'no'} | {', '.join(p['soft']) or '-'} |"
            )
        L.append("")
    w = info.get("windows")
    if w and w["matched"] is None:
        L += ["## Windows (measured from the lander's results.txt)", "", "- windows: not measured (--runs-glob absent)", ""]
    elif w:
        g1 = w["green_single"]
        L += [
            "## Windows (measured from the lander's results.txt)",
            "",
            f"- --runs-glob matched {w['matched']} file(s)",
            f"- green single-member windows: n={g1['n']} min={g1['min']} median={g1['median']} max={g1['max']} minutes; bundle duration: {w['bundle']}",
            "- running now: " + (", ".join(r["run"] for r in w["runs"] if r["running"]) or "none"),
            "",
        ]
    for b in info.get("bookings", []):
        L.append(
            f"- booking slot {b['slot']} {b['kind']} `{b['label']}` {b['start']} → {b['expected_end']} [{b['state']}] by {b['booked_by']}"
        )
    L += [
        "",
        "## Legend",
        "",
        "- A `capacity` edge participates in cycle checks and makes conflicts between its packages informational. "
        "It raises `EDGE-VIOLATED` when the later package is landed or landing before its predecessor, unless both are in the same landing in flight.",
        "- `LANDING-BASE-STALE` means the landing HEAD and the line tip diverged from a shared base.",
        "- `STOOD-DOWN` is informational. Tip checks and `APPROACH` window checks still apply while the lane is stood down.",
        f"- `STATUS-STALE` applies only to `unknown` ETAs on unlanded branches after {STALE_MIN} minutes.",
        "- landed = merged onto the line through a merge (not on its first-parent chain), or recorded LANDED in §2; bare ancestry is not a landing.",
    ]
    s1 = info.get("s1", [])
    if s1:
        L += ["", "## READY ETA as written in §1 (STATUS files win when present)", ""] + [
            f"- {r['wp']} ({r['branch'] or 'no branch'}): {r['eta']}" for r in s1 if r["eta"] != "-"
        ]
    atomic_write(os.path.join(sched, "REPORT.md"), "\n".join(L) + "\n")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # a tool failure is incomplete (exit 3), never a stale green
        import traceback

        traceback.print_exc()
        print(f"scheduler: INCOMPLETE: tool error: {exc!r}", file=sys.stderr)
        sys.exit(3)
