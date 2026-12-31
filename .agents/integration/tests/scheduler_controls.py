#!/usr/bin/env python3
"""Controls for scheduler.py. Builds a fixture repo and lane under --work (never the real repo or lane), runs the
scheduler once per case and checks exit code, alert keys and transitions.
  scheduler_controls.py --scheduler PATH --drift PATH --work DIR [--only CASE]
  scheduler_controls.py --list
--work must be a new or empty directory. Exit 0 only when every case run passes. Each alert has a positive case (it
fires) and a negative case (it does not)."""

import argparse
import json
import os
import shutil
import subprocess
import sys

NOW = "2026-12-14T12:00:00+11:00"
# Signs that the scheduler crashed rather than answered: a Python traceback, a compile error, or its own crash
# handler's line. Searched in the WHOLE output of every run in a case (the printed tail is for people only).
TOOL_CRASH = ("Traceback (most recent call last)", "SyntaxError", "tool error")
CRASHED = []  # TOOL_CRASH markers seen in the current case's runs (every Case it builds); main() resets it per case
A = None  # the parsed arguments; set by main()
W = None  # the work directory; set by main()
BASE = LINE0 = None  # the shared fixture repo and its line commit; set by build_base()
TIPS = {}
ENV = dict(
    os.environ,
    LC_ALL="C",
    GIT_AUTHOR_NAME="fx",
    GIT_AUTHOR_EMAIL="fx@invalid",
    GIT_COMMITTER_NAME="fx",
    GIT_COMMITTER_EMAIL="fx@invalid",
    GIT_AUTHOR_DATE="2026-12-01T00:00:00+00:00",
    GIT_COMMITTER_DATE="2026-12-01T00:00:00+00:00",
    GIT_CONFIG_GLOBAL="/dev/null",  # hermetic: no user or system git config (elspeth.integrationBranch included)
    GIT_CONFIG_NOSYSTEM="1",
)


def git(repo, *a, ok=(0,)):
    r = subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, env=ENV)
    if r.returncode not in ok:
        raise SystemExit(f"fixture git {a} failed: {r.stderr}")
    return r.stdout.strip()


def read(p):
    with open(p) as f:
        return f.read()


def write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def ten(tag="", at=None):
    return "".join((f"{tag}\n" if (tag and i == at) else f"line {i}\n") for i in range(10))


def commit_on(repo, branch, files, msg, new_from=None):
    if new_from:
        git(repo, "checkout", "-q", "-b", branch, new_from)
    else:
        git(repo, "checkout", "-q", branch)
    for p, c in files.items():
        write(os.path.join(repo, p), c)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------- base fixture repo
def build_base():
    """The fixture repo every case copies: the line (integration/test) and three branches cut from it."""
    global BASE, LINE0
    BASE = os.path.join(W, "base-repo")
    os.makedirs(BASE)
    git(BASE, "init", "-q", "-b", "integration/test")
    base_files = {
        "src/elspeth/a.py": ten(),
        "src/elspeth/web/composer/x.py": ten(),
        "f.txt": ten(),
        "g.txt": ten(),
        "src/elspeth/web/composer/y.py": ten(),
        "src/elspeth/b.py": ten(),
        "src/elspeth/web/frontend/package-lock.json": "{}\n",
        "config/cicd/soft-mapping-census.yaml": ten(),
    }
    for p, c in base_files.items():
        write(os.path.join(BASE, p), c)
    git(BASE, "add", "-A")
    git(BASE, "commit", "-q", "-m", "base")
    LINE0 = git(BASE, "rev-parse", "HEAD")
    TIPS["fix/alpha"] = commit_on(BASE, "fix/alpha", {"src/elspeth/a.py": ten("ALPHA", 1)}, "alpha", new_from=LINE0)
    TIPS["fix/beta"] = commit_on(BASE, "fix/beta", {"src/elspeth/a.py": ten("BETA", 1)}, "beta", new_from=LINE0)
    TIPS["fix/gamma"] = commit_on(BASE, "fix/gamma", {"f.txt": ten("GAMMA", 3)}, "gamma", new_from=LINE0)
    git(BASE, "checkout", "-q", "--detach", LINE0)


def short(s):
    return s[:10]


def branch_register(tips, extra_s1="", extra_s2="", s1_override=None):
    s1a = s1_override or (
        f"| 1 | WP-ALPHA | fix/alpha @ {short(tips['fix/alpha'])} (prose after) | A | 0 | e | r | READY now |\n"
        f"| 2 | WP-BETA | fix/beta @ {short(tips['fix/beta'])} | B | 0 | e | r | later |\n" + extra_s1
    )
    return (
        "# BRANCH REGISTER (fixture)\n\n## 1. Landing order\n\n### 1a. Sequenced\n\n"
        "| # | WP | Branch @ tip | Owner | Behind line | Edges | What remains | READY ETA |\n|---|---|---|---|---|---|---|---|\n"
        + s1a
        + "\n### 1b. Independent\n\n| WP | Branch @ tip | Owner | Behind line | Measured | What remains | READY ETA |\n|---|---|---|---|---|---|---|\n"
        f"| WP-GAMMA | fix/gamma @ {short(tips['fix/gamma'])} | A | 0 | m | r | - |\n"
        "\n### 1c. Holding\n\n| WP | Branch @ tip | Owner | Behind line | Measured overlap |\n|---|---|---|---|---|\n"
        "| WP-DELTA | none yet (design) | B | - | - |\n"
        "\n## 2. Active and planned branches (local)\n\n| Branch | sha | State | WP | Owner | Next actions | Slot |\n|---|---|---|---|---|---|---|\n"
        f"| fix/alpha | {short(tips['fix/alpha'])} | FLYING | WP-ALPHA | A | n | 1 |\n"
        f"| fix/beta | {short(tips['fix/beta'])} | FLYING | WP-BETA | B | n | 1 |\n"
        f"| fix/gamma | {short(tips['fix/gamma'])} | HOLDING | WP-GAMMA | A | n | 1 |\n"
        "| integration/test | - | PROTECTED | - | lead-x | - | - |\n"
        + extra_s2
        + "\n## 3. Orphans\n\n| Branch | sha | Ahead of line | Proposed disposition | Owner |\n|---|---|---|---|---|\n"
        "| fix/old | - | - | DELETED earlier | A |\n\n## 4. Landed\n\n- none\n"
        "\n## 6. Detached worktrees\n\n"
    )


WPREG = (
    "# WP REGISTER (fixture)\n\n## Register\n\n| WP | Name | Owner | State |\n|---|---|---|---|\n"
    "| E1 WP-ALPHA | a | A | FLYING (x) |\n| E2 WP-BETA (private) | b | B | FLYING |\n| E3 WP-GAMMA + WP-DELTA | g | A | HOLDING |\n"
)
H = {
    "edges.tsv": "before\tafter\tkind\tsource\treason\tdeclared_at\n",
    "holds.tsv": "key\twp\tblocks\tasked_whom\tasked_at\tlast_put_at\tkind\treason\tresolved_at\tresolution\n",
    "bookings.tsv": "slot\tkind\tlabel\tstart\texpected_end\tstate\tbooked_by\tdeclared_at\n",
    "acks.tsv": "key\tuntil\tby\treason\n",
}
EDGE_AB = "WP-ALPHA\tWP-BETA\tfile\tatc\tconflict in a.py\t2026-12-14T11:00:00+11:00\n"
STATUS_H = "branch\ttip\teta_ready\teta_kind\tconfidence\tremaining\tupdated\n"


def status_row(branch, tip, eta="unknown", updated="2026-12-14T11:30:00+11:00"):
    return f"{branch}\t{short(tip)}\t{eta}\testimate\tmedium\ttests\t{updated}\n"


PINS = (
    "class\tkind\tinputs\tartifacts\tsource\n"
    "census-pin\tbroad\tsrc/elspeth/**/*.py\tconfig/cicd/soft-mapping-census.yaml\tfx\n"
    "composer\tsoft\tsrc/elspeth/web/composer/**\t-\tfx\n"
    "frontend-lock\thard\t-\tsrc/elspeth/web/frontend/package-lock.json\tfx\n"
)


def worktree_register(repo):
    """The lane's WORKTREE-REGISTER.md as branch-drift reads it, generated from the repo's own linked worktrees so
    that it always matches them (drift's section W is then empty unless a case edits it)."""
    rows = ["## Worktrees", "", "| Tree | Path | HEAD | Branch | Note |", "|---|---|---|---|---|"]
    for block in git(repo, "worktree", "list", "--porcelain").split("\n\n")[1:]:
        fields = dict(f.partition(" ")[::2] for f in block.splitlines() if f)
        if "worktree" not in fields or "prunable" in fields:
            continue
        sha, note, branch = fields["HEAD"], "-", "DETACHED"
        if "detached" in fields:
            n = int(git(repo, "rev-list", "--count", sha, "--not", "--branches", "--remotes", "--tags"))
            note = f"HOLDS {n} commit(s)" if n else "-"
        else:
            branch = fields["branch"].removeprefix("refs/heads/")
        rows.append(f"| {os.path.basename(fields['worktree'])} | {fields['worktree']} | {sha[:10]} | {branch} | {note} |")
    return "\n".join(rows) + "\n"


class Case:
    def __init__(self, name):
        self.name = name
        self.dir = os.path.join(W, name)
        self.repo = os.path.join(self.dir, "repo")
        self.lane = os.path.join(self.dir, "lane")
        shutil.copytree(BASE, self.repo, symlinks=True)
        self.tips = dict(TIPS)
        self.land = os.path.join(self.dir, "land")
        git(self.repo, "worktree", "add", "-q", "--detach", self.land, LINE0)
        os.makedirs(os.path.join(self.lane, "scheduler"))
        self.drift = os.path.join(self.dir, "drift", "branch-drift.sh")  # a private copy: some cases rewrite it
        os.makedirs(os.path.dirname(self.drift))
        shutil.copy(A.drift, self.drift)
        self.reg_kw = {}
        self.side = dict(H)
        self.side["edges.tsv"] += EDGE_AB
        self.status = {
            "A": STATUS_H + status_row("fix/alpha", TIPS["fix/alpha"]) + status_row("fix/gamma", TIPS["fix/gamma"]),
            "B": STATUS_H + status_row("fix/beta", TIPS["fix/beta"]),
        }
        self.wpreg = WPREG
        self.pins = PINS
        self.reg_text = None
        self.wtreg_edit = None  # a function applied to the generated WORKTREE-REGISTER.md
        self.wtreg_omit = False  # True: the lane has no WORKTREE-REGISTER.md
        self.runs = os.path.join(self.dir, "runs")

    def materialise(self):
        write(os.path.join(self.lane, "BRANCH-REGISTER.md"), self.reg_text or branch_register(self.tips, **self.reg_kw))
        write(os.path.join(self.lane, "WP-REGISTER.md"), self.wpreg)
        wreg = os.path.join(self.lane, "WORKTREE-REGISTER.md")
        if self.wtreg_omit:
            if os.path.exists(wreg):
                os.remove(wreg)
        else:
            text = worktree_register(self.repo)
            write(wreg, self.wtreg_edit(text) if self.wtreg_edit else text)
        for f, t in self.side.items():
            p = os.path.join(self.lane, "scheduler", f)
            if t is None:
                if os.path.exists(p):
                    os.remove(p)
            else:
                write(p, t)
        for ln, t in self.status.items():
            write(os.path.join(self.lane, "scheduler", f"STATUS-{ln}.tsv"), t)
        write(os.path.join(self.lane, "scheduler", "pins.tsv"), self.pins)

    def run(self, now=NOW, check=False, scheduler=None, omit=(), over=None, cwd=None, env=None, expect_crash=False):
        """omit: flags left off the command line; over: flag values replaced; cwd/env: the scheduler's process.
        expect_crash: the case drives the scheduler into its crash handler on purpose, so this run's crash markers
        are not recorded (the case must check the crash it expects)."""
        self.materialise()
        flags = {
            "--repo": self.repo,
            "--lane": self.lane,
            "--line": "integration/test",
            "--drift": self.drift,
            "--landing-wt": self.land,
            "--runs-glob": os.path.join(self.runs, "*/results.txt"),
            "--tmp": os.path.join(self.dir, "tmp"),
            "--now": now,
            **(over or {}),
        }
        cmd = [sys.executable, "-I", scheduler or A.scheduler]
        for k, v in flags.items():
            if k not in omit:
                cmd += [k, v]
        cmd += ["--check"] if check else []
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, env=dict(ENV, **(env or {})))
        self.out = r.stdout + r.stderr
        self.err = r.stderr
        if not expect_crash:
            CRASHED.extend(m for m in TOOL_CRASH if m in self.out and m not in CRASHED)
        self.alerts = {}
        ap_ = os.path.join(self.lane, "scheduler", "ALERTS.tsv")
        if os.path.isfile(ap_):
            for row in read(ap_).splitlines()[1:]:
                c = row.split("\t")
                self.alerts[c[0]] = {"cls": c[1], "severity": c[2], "state": c[3], "sig": c[4], "detail": c[5]}
        tp = os.path.join(self.lane, "scheduler", "TRANSITIONS.txt")
        self.trans = [row.split("\t") for row in read(tp).splitlines()] if os.path.isfile(tp) else []
        return r.returncode

    def open_keys(self):
        return sorted(k for k, v in self.alerts.items() if v["severity"] == "alert" and v["state"].startswith("open"))


CASES = []  # (name, fn) in definition order; main() runs them


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn

    return deco


def has(c, prefix):
    return [k for k in c.open_keys() if k.startswith(prefix)]


# ================================================================ cases
@case("K01-clean-fixture-exit0")
def _(c):
    rc = c.run()
    return rc == 0 and c.open_keys() == [], f"rc={rc} open={c.open_keys()}"


@case("K02-ordered-conflict-is-info-not-alert")
def _(c):
    rc = c.run()
    k = "CONFLICT:fix/alpha|fix/beta"
    return rc == 0 and c.alerts.get(k, {}).get("severity") == "info", f"rc={rc} {k}={c.alerts.get(k)}"


@case("K03-unordered-conflict-alerts")
def _(c):
    c.side["edges.tsv"] = H["edges.tsv"]
    rc = c.run()
    return rc == 1 and "CONFLICT:fix/alpha|fix/beta" in c.open_keys(), f"rc={rc} open={c.open_keys()}"


@case("K04-damaged-s2-row-exit3-names-line")
def _(c):
    c.reg_text = (
        branch_register(c.tips)
        .replace("| fix/beta | ", "| fix/beta |", 1)
        .replace(" | FLYING | WP-BETA | B | n | 1 |", " | FLYING | WP-BETA | B | n |", 1)
    )
    rc = c.run(check=True)
    return (
        rc == 3 and "BRANCH-REGISTER.md:" in c.out and "cells under" in c.out and "1 problem(s)" in c.out,
        f"rc={rc} {c.out.strip()[:200]}",
    )


@case("invalid-sha-cell-exit3-names-line")
def _(c):
    row = "| fix/alpha |"
    tip = short(c.tips["fix/alpha"])
    c.reg_text = branch_register(c.tips).replace(f"{row} {tip} |", f"{row} not-a-sha |", 1)
    line = next(i for i, text in enumerate(c.reg_text.splitlines(), 1) if text.startswith(row))
    rc = c.run(check=True)
    expected = f"BRANCH-REGISTER.md:{line} (§2): invalid sha cell 'not-a-sha'"
    return rc == 3 and expected in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("invalid-sha-cell-in-dispositions-exit3-names-line")
def _(c):
    row = "| fix/old |"
    c.reg_text = branch_register(c.tips).replace(f"{row} - |", f"{row} not-a-sha |", 1)
    line = next(i for i, text in enumerate(c.reg_text.splitlines(), 1) if text.startswith(row))
    rc = c.run(check=True)
    expected = f"BRANCH-REGISTER.md:{line} (§3): invalid sha cell 'not-a-sha'"
    return rc == 3 and expected in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("indented-register-row-exit3-names-line")
def _(c):
    row = "| integration/test |"
    c.reg_text = branch_register(c.tips).replace(f"\n{row}", f"\n  {row}", 1)
    line = next(i for i, text in enumerate(c.reg_text.splitlines(), 1) if text.startswith(f"  {row}"))
    rc = c.run(check=True)
    expected = f"BRANCH-REGISTER.md:{line}: indented table row"
    return rc == 3 and expected in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("indented-line-outside-read-sections-is-not-refused")
def _(c):
    c.reg_text = branch_register(c.tips) + "\n## 9. Notes\n\n    | example |\n"
    rc = c.run(check=True)
    return rc == 0, f"rc={rc} {c.out.strip()[:200]}"


@case("K05-damaged-s1-branch-cell-exit3")
def _(c):
    c.reg_kw = {"s1_override": f"| 1 | WP-ALPHA | fix/alpha at {short(c.tips['fix/alpha'])} | A | 0 | e | r | x |\n"}
    rc = c.run(check=True)
    return rc == 3 and "neither 'NAME @ SHA" in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("K06-wp-register-row-without-key-exit3")
def _(c):
    c.wpreg = WPREG + "| E9 nothing here | z | C | PLANNED |\n"
    rc = c.run(check=True)
    return rc == 3 and "no WP-* key" in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("K07-damaged-status-row-exit3-names-file-line")
def _(c):
    c.status["B"] = STATUS_H + "fix/beta\tnothex\tunknown\testimate\tm\tr\t2026-12-14T11:30:00+11:00\n"
    rc = c.run(check=True)
    return rc == 3 and "STATUS-B.tsv:2" in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("K08-foreign-status-exit3")
def _(c):
    c.status["B"] += status_row("fix/alpha", c.tips["fix/alpha"])
    rc = c.run(check=True)
    return rc == 3 and "FOREIGN-STATUS" in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("duplicate-status-branch-exit3-names-both-rows")
def _(c):
    c.status["A"] += status_row("fix/alpha", c.tips["fix/alpha"])  # one owner's file: no FOREIGN-STATUS to hide behind
    line = c.status["A"].rstrip("\n").count("\n") + 1
    rc = c.run(check=True)
    expected = f"STATUS-A.tsv:{line}: duplicate STATUS row for fix/alpha, first seen at STATUS-A.tsv:2"
    return rc == 3 and expected in c.err, f"rc={rc} err={c.err.strip()!r}"


@case("K09-status-with-edge-column-exit3")
def _(c):
    c.status["B"] = "branch\ttip\teta_ready\teta_kind\tconfidence\tremaining\tupdated\tbefore\n"
    rc = c.run(check=True)
    return rc == 3 and "header must be exactly" in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("K10-edge-unknown-wp-exit3")
def _(c):
    c.side["edges.tsv"] += "WP-NOPE\tWP-BETA\tfile\tatc\tr\t2026-12-14T11:00:00+11:00\n"
    rc = c.run(check=True)
    return rc == 3 and "WP-NOPE matches no WP-* key" in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("K11-missing-side-file-exit3")
def _(c):
    c.side["acks.tsv"] = None
    rc = c.run(check=True)
    return rc == 3 and "acks.tsv: missing" in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("K12-tip1-drift")
def _(c):
    c.reg_kw = {
        "s1_override": f"| 1 | WP-ALPHA | fix/alpha @ {short(LINE0)} | A | 0 | e | r | x |\n"
        f"| 2 | WP-BETA | fix/beta @ {short(c.tips['fix/beta'])} | B | 0 | e | r | later |\n"
    }
    c.reg_text = branch_register(c.tips, **c.reg_kw).replace("| FLYING | WP-ALPHA", "| HOLDING | WP-ALPHA")
    rc = c.run()
    return rc == 1 and has(c, "TIP-1:fix/alpha"), f"rc={rc} open={c.open_keys()} (a HOLDING row that moved is an alert)"


@case("K13-absent1")
def _(c):
    c.reg_kw = {"extra_s1": "| 3 | WP-DELTA | fix/ghost @ abcdef1234 | B | 0 | e | r | x |\n"}
    rc = c.run()
    return rc == 1 and has(c, "ABSENT-1:fix/ghost"), f"rc={rc} open={c.open_keys()}"


@case("K14-conflict-with-line-and-line-to-be")
def _(c):
    # the line moves: it now edits a.py line 1 too; alpha conflicts with it. The landing in flight carries the same.
    git(c.repo, "checkout", "-q", "integration/test")
    write(os.path.join(c.repo, "src/elspeth/a.py"), ten("LINE", 1))
    git(c.repo, "commit", "-qam", "line moves")
    new = git(c.repo, "rev-parse", "HEAD")
    git(c.repo, "checkout", "-q", "--detach", new)
    git(c.land, "checkout", "-q", "--detach", new)
    write(os.path.join(c.land, "g.txt"), ten("LAND", 2))
    git(c.land, "commit", "-qam", "landing merge stand-in")
    rc = c.run()
    ks = c.open_keys()
    pair = c.alerts.get("CONFLICT:fix/alpha|fix/beta")
    return (
        rc == 1 and "CONFLICT:fix/alpha|line" in ks and "CONFLICT:fix/alpha|line-to-be" in ks and pair is None,
        f"rc={rc} open={ks} pair={pair} (a stale pair must be unmeasurable, never a pair conflict)",
    )


@case("K15-lock-changed")
def _(c):
    c.tips["fix/gamma"] = commit_on(c.repo, "fix/gamma", {"src/elspeth/web/frontend/package-lock.json": '{"x":1}\n'}, "lock")
    c.status["A"] = STATUS_H + status_row("fix/alpha", c.tips["fix/alpha"]) + status_row("fix/gamma", c.tips["fix/gamma"])
    rc = c.run()
    return rc == 1 and has(c, "LOCK-CHANGED:fix/gamma"), f"rc={rc} open={c.open_keys()}"


@case("K16-edge-violated-landed")
def _(c):
    git(c.repo, "checkout", "-q", "integration/test")
    git(c.repo, "merge", "-q", "--no-ff", "-m", "land beta", "fix/beta")
    git(c.repo, "checkout", "-q", "--detach", "HEAD")
    git(c.land, "checkout", "-q", "--detach", git(c.repo, "rev-parse", "integration/test"))
    rc = c.run()
    return rc == 1 and has(c, "EDGE-VIOLATED:WP-ALPHA>WP-BETA"), f"rc={rc} open={c.open_keys()}"


@case("K17-edge-violated-by-landing-in-flight")
def _(c):
    git(c.land, "merge", "-q", "--no-ff", "-m", "landing beta", "fix/beta")
    rc = c.run()
    return rc == 1 and has(c, "EDGE-VIOLATED:WP-ALPHA>WP-BETA"), f"rc={rc} open={c.open_keys()}"


@case("K18-edge-not-violated-negative")
def _(c):
    git(c.land, "merge", "-q", "--no-ff", "-m", "landing gamma", "fix/gamma")
    rc = c.run()
    return rc == 0 and not has(c, "EDGE-VIOLATED"), f"rc={rc} open={c.open_keys()}"


@case("K19-cycle")
def _(c):
    c.side["edges.tsv"] += "WP-BETA\tWP-ALPHA\tbehaviour\tarch\tr\t2026-12-14T11:00:00+11:00\n"
    rc = c.run()
    return rc == 1 and has(c, "CYCLE:"), f"rc={rc} open={c.open_keys()}"


@case("K20-no-status")
def _(c):
    del c.status["B"]
    rc = c.run()
    return rc == 1 and c.open_keys() == ["NO-STATUS:B"], f"rc={rc} open={c.open_keys()}"


@case("K21-stale-tip")
def _(c):
    c.tips["fix/beta"] = commit_on(c.repo, "fix/beta", {"g.txt": ten("B2", 8)}, "beta 2")
    rc = c.run()
    return rc == 1 and has(c, "STALE-TIP:fix/beta"), f"rc={rc} open={c.open_keys()}"


@case("K22-status-stale-positive-181min-unknown-eta")
def _(c):
    rc = c.run(now="2026-12-14T14:31:00+11:00")
    return rc == 1 and has(c, "STATUS-STALE:"), f"rc={rc} open={c.open_keys()}"


@case("K23-status-stale-negative-179min")
def _(c):
    rc = c.run(now="2026-12-14T14:29:00+11:00")
    return rc == 0 and not has(c, "STATUS-STALE:"), f"rc={rc} open={c.open_keys()}"


@case("K24-eta-passed")
def _(c):
    c.status["B"] = STATUS_H + status_row("fix/beta", c.tips["fix/beta"], eta="2026-12-14T11:45:00+11:00")
    rc = c.run()
    return rc == 1 and has(c, "ETA-PASSED:fix/beta"), f"rc={rc} open={c.open_keys()}"


@case("K25-hold-ageing-and-band-change")
def _(c):
    c.side["holds.tsv"] += "H-1\tWP-BETA\tWP-BETA\tmaintainer\t2026-12-14T09:30:00+11:00\t2026-12-14T11:00:00+11:00\tmaintainer\tq\t-\t-\n"
    rc1 = c.run(now="2026-12-14T11:29:00+11:00")  # 1h59 -> nothing
    neg = not has(c, "HOLD-AGEING")
    rc2 = c.run(now="2026-12-14T11:31:00+11:00")  # 2h01 -> band 0
    pos = has(c, "HOLD-AGEING:H-1")
    rc3 = c.run(now="2026-12-14T13:31:00+11:00")  # 4h01 -> band 1, a "changed" transition
    changed = any(t[2] == "changed" and t[3] == "HOLD-AGEING:H-1" for t in c.trans)
    return (rc1 == 0 and neg and rc2 == 1 and pos and rc3 == 1 and changed, f"rc={rc1},{rc2},{rc3} neg={neg} pos={pos} changed={changed}")


@case("K26-hold-no-time")
def _(c):
    c.side["holds.tsv"] += "H-2\tWP-BETA\tWP-BETA\tmaintainer\t-\t-\tmaintainer\tq\t-\t-\n"
    rc = c.run()
    return rc == 1 and has(c, "HOLD-NO-TIME:H-2"), f"rc={rc} open={c.open_keys()}"


@case("K27-ready-no-window-and-booked-negative")
def _(c):
    c.reg_text = branch_register(c.tips).replace(
        "| fix/alpha | " + short(c.tips["fix/alpha"]) + " | FLYING", "| fix/alpha | " + short(c.tips["fix/alpha"]) + " | APPROACH"
    )
    rc1 = c.run()
    pos = has(c, "READY-NO-WINDOW:fix/alpha")
    c.side["bookings.tsv"] += (
        "1\tlanding\tfix/alpha\t2026-12-14T12:10:00+11:00\t2026-12-14T12:40:00+11:00\tbooked\tatc\t2026-12-14T11:50:00+11:00\n"
    )
    rc2 = c.run()
    neg = not has(c, "READY-NO-WINDOW")
    return rc1 == 1 and pos and rc2 == 0 and neg, f"rc={rc1},{rc2} pos={pos} neg={neg}"


@case("K28-ready-eta-in-horizon")
def _(c):
    c.status["B"] = STATUS_H + status_row("fix/beta", c.tips["fix/beta"], eta="2026-12-14T12:45:00+11:00")
    rc = c.run()
    return rc == 1 and has(c, "READY-NO-WINDOW:fix/beta"), f"rc={rc} open={c.open_keys()}"


@case("K29-wt-locked-on-landed-branch")
def _(c):
    git(c.repo, "branch", "fix/done", LINE0)
    c.reg_kw = {"extra_s2": f"| fix/done | {short(LINE0)} | LANDED | WP-ALPHA | A | delete | - |\n"}
    p = os.path.join(c.dir, "done-wt")
    git(c.repo, "worktree", "add", "-q", p, "fix/done")
    git(c.repo, "worktree", "lock", p)
    rc = c.run()
    return rc == 1 and has(c, "WT-LOCKED:"), f"rc={rc} open={c.open_keys()}"


@case("K30-ack-hides-then-expires")
def _(c):
    del c.status["B"]
    c.side["acks.tsv"] += "NO-STATUS:B\t2026-12-14T13:00:00+11:00\tatc\tknown\n"
    rc1 = c.run()
    rc2 = c.run(now="2026-12-14T13:01:00+11:00")
    changed = any(t[2] == "changed" and t[3] == "NO-STATUS:B" for t in c.trans)
    return rc1 == 0 and rc2 == 1 and changed, f"rc={rc1},{rc2} changed={changed}"


@case("K31-transitions-only-on-change-and-cleared")
def _(c):
    del c.status["B"]
    c.run()
    n1 = len(c.trans)
    c.run()
    n2 = len(c.trans)
    c.status["B"] = STATUS_H + status_row("fix/beta", c.tips["fix/beta"])
    c.run()
    cleared = [t for t in c.trans if t[2] == "cleared" and t[3] == "NO-STATUS:B"]
    return n1 > 0 and n2 == n1 and len(cleared) == 1, f"n1={n1} n2={n2} cleared={len(cleared)}"


@case("K32-unknown-carry-over-never-cleared")
def _(c):
    del c.status["B"]
    rc1 = c.run()
    c.wpreg = WPREG + "| E9 nothing | z | C |\n"  # the register becomes unreadable
    rc2 = c.run()
    st = c.alerts.get("NO-STATUS:B", {}).get("state")
    cleared = [t for t in c.trans if t[2] == "cleared"]
    return rc1 == 1 and rc2 == 3 and st == "unknown" and not cleared, f"rc={rc1},{rc2} state={st} cleared={len(cleared)}"


@case("K33-drift-fold-and-disagree")
def _(c):
    git(c.repo, "branch", "fix/unnamed", LINE0)
    rc1 = c.run()
    folded = [k for k in c.open_keys() if k.startswith("DRIFT-A:")]
    # a branch-drift that silently drops section B: the scheduler's own measure must disagree with it
    d = read(c.drift)
    bad = d.replace(
        'sec("B. Rows whose branch or ref does not exist locally (state not DELETED)", B)',
        'sec("B. Rows whose branch or ref does not exist locally (state not DELETED)", [])',
    )
    assert bad != d
    git(c.repo, "branch", "-D", "fix/unnamed")
    c.reg_kw = {"extra_s2": "| fix/vanished | abcdef1234 | FLYING | WP-ALPHA | A | n | 1 |\n"}
    write(c.drift, bad)
    rc2 = c.run()
    dis = has(c, "DRIFT-DISAGREE:B:fix/vanished")
    return rc1 == 1 and folded and rc2 == 1 and dis, f"rc={rc1},{rc2} folded={folded} disagree={dis}"


@case("K34-inputs-moving-during-run-exit3")
def _(c):
    # branch-drift receives --repo as its 2nd argument; make a stand-in that moves a ref on every call
    stub = (
        '#!/usr/bin/env bash\nrepo="$2"\ngit -C "$repo" branch "zz/mover-$$-$RANDOM" >/dev/null 2>&1\n'
        'exec bash "$(dirname "$0")/branch-drift.real.sh" "$@"\n'
    )
    c.materialise()
    os.rename(c.drift, os.path.join(os.path.dirname(c.drift), "branch-drift.real.sh"))
    write(c.drift, stub)
    c.materialise = lambda: None
    rc = c.run()
    return rc == 3 and "moved during the run" in c.out, f"rc={rc} {c.out.strip()[-200:]}"


@case("K35-shared-object-store-untouched-and-check-writes-nothing")
def _(c):
    before = git(c.repo, "count-objects", "-v")
    c.side["edges.tsv"] = H["edges.tsv"]  # force a pair trial merge that conflicts
    rc = c.run()
    after = git(c.repo, "count-objects", "-v")
    c2 = Case("K35b")
    rcc = c2.run(check=True)
    wrote = [
        f for f in os.listdir(os.path.join(c2.lane, "scheduler")) if f in ("ALERTS.tsv", "REPORT.md", "TRANSITIONS.txt", "last-run.json")
    ]
    return before == after and rc == 1 and rcc == 0 and not wrote, f"objects same={before == after} rc={rc} check rc={rcc} wrote={wrote}"


@case("K37-no-churn-on-the-clock")
def _(c):
    c.side["holds.tsv"] += "H-1\tWP-BETA\tWP-BETA\tmaintainer\t2026-12-14T09:30:00+11:00\t2026-12-14T11:00:00+11:00\tmaintainer\tq\t-\t-\n"
    c.run(now="2026-12-14T14:31:00+11:00")  # stale unknown-ETA statuses (181 min) and a hold at 5.0 h (band 1)
    n1 = len(c.trans)
    stale = has(c, "STATUS-STALE:")
    c.run(now="2026-12-14T14:36:00+11:00")  # 5 minutes later: same findings, different numbers in their text
    return n1 > 0 and bool(stale) and len(c.trans) == n1, f"stale={stale} transitions {n1} -> {len(c.trans)} (must not grow)"


@case("K38-drift-key-stable-across-register-edits")
def _(c):
    key = "DRIFT-B:fix/missing"
    c.reg_text = branch_register(c.tips).replace("| fix/old | - | - | DELETED earlier |", "| fix/missing | - | - | ORPHAN |")
    rc1 = c.run()
    keys, transitions = c.open_keys(), c.trans
    before = c.alerts.get(key, {}).get("detail", "")
    c.reg_text = c.reg_text.replace("| integration/test |", "| fix/old2 | - | DELETED earlier | - | A | - | - |\n| integration/test |", 1)
    rc2 = c.run()
    after = c.alerts.get(key, {}).get("detail", "")
    moved = before.startswith("line ") and after.startswith("line ") and before != after
    ok = rc1 == rc2 == 1 and keys == c.open_keys() == [key] and moved and c.trans == transitions
    return ok, f"rc={rc1},{rc2} keys={keys},{c.open_keys()} detail={before!r} -> {after!r} transitions={len(transitions)},{len(c.trans)}"


def _land_beta_drop_alpha(c, alpha_state):
    git(c.repo, "checkout", "-q", "integration/test")
    git(c.repo, "merge", "-q", "--no-ff", "-m", "land beta", "fix/beta")
    git(c.repo, "checkout", "-q", "--detach", "HEAD")
    git(c.land, "checkout", "-q", "--detach", git(c.repo, "rev-parse", "integration/test"))
    git(c.repo, "branch", "-D", "fix/alpha")
    c.reg_kw = {"s1_override": f"| 2 | WP-BETA | fix/beta @ {short(c.tips['fix/beta'])} | B | 0 | e | r | later |\n"}
    c.reg_text = (
        branch_register(c.tips, **c.reg_kw)
        .replace(f"| fix/alpha | {short(c.tips['fix/alpha'])} | FLYING", f"| fix/alpha | {short(c.tips['fix/alpha'])} | DELETED")
        .replace(f"| fix/beta | {short(c.tips['fix/beta'])} | FLYING", f"| fix/beta | {short(c.tips['fix/beta'])} | LANDED")
    )
    c.wpreg = WPREG.replace("| E1 WP-ALPHA | a | A | FLYING (x) |", f"| E1 WP-ALPHA | a | A | {alpha_state} |")
    c.status = {"A": STATUS_H + status_row("fix/gamma", c.tips["fix/gamma"])}


@case("K39-edge-satisfied-by-landed-package-whose-branch-is-gone")
def _(c):
    _land_beta_drop_alpha(c, "LANDED abc (earlier)")
    rc = c.run()
    return rc == 0 and not has(c, "EDGE-VIOLATED"), f"rc={rc} open={c.open_keys()}"


@case("K39n-edge-violated-when-the-gone-package-is-not-landed")
def _(c):
    _land_beta_drop_alpha(c, "PLANNED")
    rc = c.run()
    return rc == 1 and has(c, "EDGE-VIOLATED:WP-ALPHA>WP-BETA"), f"rc={rc} open={c.open_keys()}"


@case("K40-no-false-disagree-on-section3-row")
def _(c):
    c.reg_text = branch_register(c.tips).replace("| fix/old | - | - | DELETED earlier |", "| fix/gone | abcdef1234 | - | ADOPT or delete |")
    rc = c.run()
    return (has(c, "DRIFT-B:fix/gone") and not has(c, "DRIFT-DISAGREE")), f"rc={rc} open={c.open_keys()}"


@case("K40a-pre-registered-row-with-no-sha-and-no-branch-is-not-drift")
def _(c):
    c.reg_kw = {"extra_s2": "| fix/pre | — | PRE-REGISTERED (12:00:00, A): NOT CREATED. Cut later | WP-ALPHA | A | n | - |\n"}
    rc = c.run()
    drift = sorted(k for k in c.alerts if k.startswith("DRIFT"))
    return rc == 0 and drift == [], f"rc={rc} drift={drift} open={c.open_keys()}"


@case("K40b-pre-registered-row-with-a-sha-and-no-branch-is-B-only")
def _(c):
    c.reg_kw = {"extra_s2": "| fix/pre | 1234567890 | PRE-REGISTERED (12:00:00, A): NOT CREATED. Cut later | WP-ALPHA | A | n | - |\n"}
    rc = c.run()
    drift = sorted(k for k in c.alerts if k.startswith("DRIFT"))
    return rc == 1 and drift == ["DRIFT-B:fix/pre"], f"rc={rc} drift={drift}"


@case("K41-tip-move-on-flying-row-is-info")
def _(c):
    c.reg_kw = {
        "s1_override": f"| 1 | WP-ALPHA | fix/alpha @ {short(LINE0)} | A | 0 | e | r | x |\n"
        f"| 2 | WP-BETA | fix/beta @ {short(c.tips['fix/beta'])} | B | 0 | e | r | later |\n"
    }
    rc = c.run()
    return rc == 0 and c.alerts.get("TIP-1:fix/alpha", {}).get("severity") == "info", f"rc={rc} {c.alerts.get('TIP-1:fix/alpha')}"


@case("K42-holding-row-line-conflict-is-info")
def _(c):
    c.tips["fix/delta"] = commit_on(c.repo, "fix/delta", {"g.txt": ten("DELTA", 7)}, "delta", new_from=LINE0)
    git(c.repo, "checkout", "-q", "integration/test")
    write(os.path.join(c.repo, "g.txt"), ten("LINE", 7))
    git(c.repo, "commit", "-qam", "line moves")
    git(c.repo, "checkout", "-q", "--detach", "HEAD")
    c.reg_text = (
        branch_register(c.tips)
        .replace("| WP-DELTA | none yet (design) | B | - | - |", f"| WP-DELTA | fix/delta @ {short(c.tips['fix/delta'])} | B | 5 | - |")
        .replace(
            "| integration/test | - | PROTECTED",
            f"| fix/delta | {short(c.tips['fix/delta'])} | HOLDING | WP-DELTA | B | n | 1 |\n| integration/test | - | PROTECTED",
        )
    )
    c.status["B"] += status_row("fix/delta", c.tips["fix/delta"])
    rc = c.run()
    a = c.alerts.get("CONFLICT:fix/delta|line", {})
    return rc == 0 and a.get("severity") == "info", f"rc={rc} open={c.open_keys()} delta={a}"


@case("K43-status-missing-row")
def _(c):
    c.status["A"] = STATUS_H + status_row("fix/alpha", c.tips["fix/alpha"])
    rc = c.run()
    return rc == 1 and c.open_keys() == ["STATUS-MISSING-ROW:fix/gamma"], f"rc={rc} open={c.open_keys()}"


def _pins_case(c, gamma_files, beta_files=None):
    c.tips["fix/gamma"] = commit_on(c.repo, "fix/gamma", gamma_files, "gamma pins")
    if beta_files:
        c.tips["fix/beta"] = commit_on(c.repo, "fix/beta", beta_files, "beta pins")
    c.status = {
        "A": STATUS_H + status_row("fix/alpha", c.tips["fix/alpha"]) + status_row("fix/gamma", c.tips["fix/gamma"]),
        "B": STATUS_H + status_row("fix/beta", c.tips["fix/beta"]),
    }
    return c.run()


@case("K44-pins-both-narrow-inputs-soft")
def _(c):
    _pins_case(c, {"src/elspeth/web/composer/x.py": ten("G", 9)}, {"src/elspeth/web/composer/y.py": ten("B", 9)})
    a = c.alerts.get("SOFT-OVERLAP:fix/beta|fix/gamma", {})
    return "composer" in a.get("detail", ""), f"{a}"


@case("K45-pins-broad-inputs-on-both-not-soft")
def _(c):
    _pins_case(c, {"src/elspeth/b.py": ten("G", 2)})  # alpha touches a.py: both only broad inputs
    a = c.alerts.get("SOFT-OVERLAP:fix/alpha|fix/gamma")
    return a is None, f"{a}"


@case("K46-pins-input-against-artifact-soft")
def _(c):
    _pins_case(c, {"config/cicd/soft-mapping-census.yaml": ten("G", 2)})
    a = c.alerts.get("SOFT-OVERLAP:fix/alpha|fix/gamma", {})
    return "census-pin" in a.get("detail", ""), f"{a}"


@case("K47-pins-both-artifact-is-a-file-overlap-not-soft")
def _(c):
    _pins_case(c, {"config/cicd/soft-mapping-census.yaml": ten("G", 2)}, {"config/cicd/soft-mapping-census.yaml": ten("B", 8)})
    soft = c.alerts.get("SOFT-OVERLAP:fix/beta|fix/gamma", {}).get("detail", "")
    ov = c.alerts.get("OVERLAP:fix/beta|fix/gamma")
    return ov is not None and "census-pin" not in soft, f"overlap={ov} soft={soft!r}"


@case("K48-windows-statistics-labels-and-running-by-now")
def _(c):
    import datetime as _dt

    # the case's now is 10 days after the moment it runs, so the wall clock and the injected clock always differ by days
    kn = (_dt.datetime.now(_dt.UTC) + _dt.timedelta(days=10)).replace(microsecond=0).astimezone()
    nowt = kn.timestamp()
    runs = [
        ("r1", "start=10:00:00", "end=10:24:00", 0, 1, True),
        ("r2", "start=10:30:00", "end=10:55:00", 0, 1, True),
        ("r3", "start=11:00:00", "end=11:38:00", 0, 1, True),
        ("r4", "start=09:00:00", "end=09:12:00", 6, 1, True),
        ("live", "start=11:50:00", None, None, 1, False),
        ("dead", "start=08:00:00", None, None, 1, False),
    ]
    for name, st, en, ex, mem, done in runs:
        d = os.path.join(c.runs, name)
        body = f"stack: {mem} member(s), x\nchain: expected=x start={st[6:]}\n" + (
            f"head-after=x {en}\nchain: final exit={ex} (x)\n" if en else ""
        )
        write(os.path.join(d, "results.txt"), body)
        if done:
            write(os.path.join(d, "chain.exit"), f"exit={ex}\n")
        mt = nowt - (600 if name == "live" else (3 * 3600 if name == "dead" else 7200))
        os.utime(os.path.join(d, "results.txt"), (mt, mt))
    c.run(now=kn.isoformat())
    lr = json.loads(read(os.path.join(c.lane, "scheduler", "last-run.json")))
    rep = read(os.path.join(c.lane, "scheduler", "REPORT.md"))
    w = lr["windows"]
    ok = w == {"n": 3, "min": 24.0, "median": 25.0, "max": 38.0} and "bundle duration: unmeasured" in rep and "running now: live\n" in rep
    return ok, f"windows={w} running line={[x for x in rep.splitlines() if x.startswith('- running')]}"


@case("K49-hold-with-no-package-parses-and-ages")
def _(c):
    c.side["holds.tsv"] += "H-P\t-\t-\tmaintainer\t2026-12-14T09:00:00+11:00\t-\tmaintainer\tprocess question\t-\t-\n"
    rc = c.run()
    return rc == 1 and has(c, "HOLD-AGEING:H-P"), f"rc={rc} open={c.open_keys()}"


@case("K50-hold-with-unknown-package-exit3")
def _(c):
    c.side["holds.tsv"] += "H-X\tWP-NOPE\t-\tmaintainer\t-\t-\tmaintainer\tq\t-\t-\n"
    rc = c.run(check=True)
    return rc == 3 and "WP-NOPE" in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("K51-orphan-row-after-table-exit3")
def _(c):
    # a row appended after the blank line that closes §1c becomes a headerless table
    c.reg_text = branch_register(c.tips).replace(
        "| WP-DELTA | none yet (design) | B | - | - |\n", "| WP-DELTA | none yet (design) | B | - | - |\n\n| WP-X | none | E | — | x |\n"
    )
    rc = c.run(check=True)
    return rc == 3 and "outside a table" in c.out and "(§1c)" in c.out, f"rc={rc} {c.out.strip()[:220]}"


@case("K52-orphan-row-in-wp-register-exit3")
def _(c):
    c.wpreg = WPREG + "\n| E7 WP-ZETA | z | C | PLANNED |\n"
    rc = c.run(check=True)
    return rc == 3 and "WP-REGISTER.md" in c.out and "outside a table" in c.out, f"rc={rc} {c.out.strip()[:220]}"


@case("K53-table-under-other-heading-not-read-as-register")
def _(c):
    c.wpreg = WPREG + "\n## Open decisions\n\n| WP | Name | Owner | State |\n|---|---|---|---|\n| E9 WP-OMEGA | o | C | PLANNED |\n"
    rc = c.run(check=True)
    return rc == 0 and "WP=3 " in c.out, f"rc={rc} {c.out.strip()[:220]}"


EDGE_AB_CAP = EDGE_AB.replace("\tfile\t", "\tcapacity\t")


@case("K54-capacity-edge-violated-when-after-lands-first")
def _(c):
    c.side["edges.tsv"] = H["edges.tsv"] + EDGE_AB_CAP
    git(c.repo, "checkout", "-q", "integration/test")
    git(c.repo, "merge", "-q", "--no-ff", "-m", "land beta", "fix/beta")
    git(c.repo, "checkout", "-q", "--detach", "HEAD")
    git(c.land, "checkout", "-q", "--detach", git(c.repo, "rev-parse", "integration/test"))
    rc = c.run()
    return EDGE_AB_CAP != EDGE_AB and rc == 1 and has(c, "EDGE-VIOLATED:WP-ALPHA>WP-BETA"), f"rc={rc} open={c.open_keys()}"


@case("K55-capacity-edge-orders-a-conflict-info")
def _(c):
    c.side["edges.tsv"] = H["edges.tsv"] + EDGE_AB_CAP
    rc = c.run()
    k = "CONFLICT:fix/alpha|fix/beta"
    return rc == 0 and c.alerts.get(k, {}).get("severity") == "info", f"rc={rc} {k}={c.alerts.get(k)}"


@case("K56-unknown-edge-kind-exit3-lists-kinds")
def _(c):
    c.side["edges.tsv"] = H["edges.tsv"] + EDGE_AB.replace("\tfile\t", "\towner\t")
    rc = c.run(check=True)
    return rc == 3 and "capacity" in c.out and "behaviour" in c.out, f"rc={rc} {c.out.strip()[:200]}"


@case("K57-stood-down-suppresses-stale-and-eta-and-records-info")
def _(c):
    c.status["B"] = STATUS_H + status_row("fix/beta", c.tips["fix/beta"], eta="stood-down")
    rc = c.run(now="2026-12-14T15:00:00+11:00")  # 210 min after the row's update
    a = c.alerts.get("STOOD-DOWN:fix/beta", {})
    # other lanes' unknown-ETA rows legitimately go stale at 15:00; only fix/beta is under test
    return (
        not has(c, "STATUS-STALE:fix/beta")
        and not has(c, "ETA-PASSED:fix/beta")
        and has(c, "STATUS-STALE:fix/alpha")
        and a.get("severity") == "info"
        and "B" in a.get("detail", "")
    ), f"rc={rc} open={c.open_keys()} sd={a}"


@case("K58-stood-down-still-checks-the-tip")
def _(c):
    c.status["B"] = STATUS_H + status_row("fix/beta", LINE0, eta="stood-down")
    rc = c.run()
    return rc == 1 and has(c, "STALE-TIP:fix/beta"), f"rc={rc} open={c.open_keys()}"


@case("K59-stood-down-transitions-only-at-start-and-end")
def _(c):
    c.status["B"] = STATUS_H + status_row("fix/beta", c.tips["fix/beta"], eta="stood-down")
    c.run()
    n1 = len([t for t in c.trans if t[3] == "STOOD-DOWN:fix/beta"])
    c.status["B"] = STATUS_H + status_row("fix/beta", c.tips["fix/beta"], eta="stood-down", updated="2026-12-14T11:50:00+11:00")
    c.run()
    n2 = len([t for t in c.trans if t[3] == "STOOD-DOWN:fix/beta"])
    c.status["B"] = STATUS_H + status_row("fix/beta", c.tips["fix/beta"])
    c.run()
    end = [t for t in c.trans if t[3] == "STOOD-DOWN:fix/beta" and t[2] == "cleared"]
    return n1 == 1 and n2 == 1 and len(end) == 1, f"n1={n1} n2={n2} cleared={len(end)}"


@case("K60-timed-eta-row-is-never-stale")
def _(c):
    c.status["B"] = STATUS_H + status_row("fix/beta", c.tips["fix/beta"], eta="2026-12-14T18:00:00+11:00")
    rc = c.run(now="2026-12-14T15:00:00+11:00")
    return not has(c, "STATUS-STALE:fix/beta") and has(c, "STATUS-STALE:fix/alpha"), f"rc={rc} open={c.open_keys()}"


@case("K61-status-eta-dash-is-refused-not-a-silent-no-eta")
def _(c):
    c.status["B"] = STATUS_H + status_row("fix/beta", c.tips["fix/beta"], eta="-")
    rc = c.run(check=True)
    return rc == 3 and "eta_ready" in c.out, f"rc={rc} {c.out.strip()[:200]}"


# ---- 'landed' means a recorded landing or a merge onto the line, never bare ancestry --------------------------
def _fresh_beta(c, at):
    """fix/beta becomes a branch with no commits of its own, created at `at` (a commit on the line's history)."""
    git(c.repo, "branch", "-f", "fix/beta", at)
    c.tips["fix/beta"] = at
    c.status["B"] = STATUS_H + status_row("fix/beta", at)


@case("K62-zero-commit-branch-at-the-line-is-not-landed")
def _(c):
    _fresh_beta(c, LINE0)
    rc = c.run()
    return rc == 0 and not has(c, "EDGE-VIOLATED"), f"rc={rc} open={c.open_keys()}"


@case("K63-zero-commit-branch-at-an-older-line-commit-is-not-landed")
def _(c):
    git(c.repo, "checkout", "-q", "integration/test")
    write(os.path.join(c.repo, "g.txt"), ten("LINE-MOVED", 5))
    git(c.repo, "commit", "-qam", "line moves on")
    git(c.repo, "checkout", "-q", "--detach", "HEAD")
    git(c.land, "checkout", "-q", "--detach", git(c.repo, "rev-parse", "integration/test"))
    _fresh_beta(c, LINE0)
    rc = c.run()
    return rc == 0 and not has(c, "EDGE-VIOLATED"), f"rc={rc} open={c.open_keys()}"


@case("K64-zero-commit-branch-stale-status-is-not-suppressed")
def _(c):
    _fresh_beta(c, LINE0)
    rc = c.run(now="2026-12-14T14:31:00+11:00")
    return rc == 1 and has(c, "STATUS-STALE:fix/beta"), f"rc={rc} open={c.open_keys()}"


@case("K65-zero-commit-approach-branch-gets-ready-no-window")
def _(c):
    _fresh_beta(c, LINE0)
    c.reg_text = branch_register(c.tips).replace(
        "| fix/beta | " + short(LINE0) + " | FLYING", "| fix/beta | " + short(LINE0) + " | APPROACH"
    )
    rc = c.run()
    return rc == 1 and has(c, "READY-NO-WINDOW:fix/beta"), f"rc={rc} open={c.open_keys()}"


@case("K66-zero-commit-branch-at-the-landing-in-flight-is-not-landing")
def _(c):
    git(c.land, "merge", "-q", "--no-ff", "-m", "landing gamma", "fix/gamma")
    _fresh_beta(c, git(c.land, "rev-parse", "HEAD"))
    rc = c.run()
    return not has(c, "EDGE-VIOLATED"), f"rc={rc} open={c.open_keys()}"


@case("K67-locked-worktree-on-a-zero-commit-branch-is-not-wt-locked")
def _(c):
    git(c.repo, "branch", "fix/fresh", LINE0)
    p = os.path.join(c.dir, "fresh-wt")
    git(c.repo, "worktree", "add", "-q", p, "fix/fresh")
    git(c.repo, "worktree", "lock", p)
    rc = c.run()
    return not has(c, "WT-LOCKED:"), f"rc={rc} open={c.open_keys()}"


@case("K68-locked-worktree-on-a-merged-branch-is-wt-locked-without-a-record")
def _(c):
    git(c.repo, "checkout", "-q", "integration/test")
    git(c.repo, "merge", "-q", "--no-ff", "-m", "land gamma", "fix/gamma")
    git(c.repo, "checkout", "-q", "--detach", "HEAD")
    git(c.land, "checkout", "-q", "--detach", git(c.repo, "rev-parse", "integration/test"))
    p = os.path.join(c.dir, "gamma-wt")
    git(c.repo, "worktree", "add", "-q", p, "fix/gamma")
    git(c.repo, "worktree", "lock", p)
    rc = c.run()
    return rc == 1 and has(c, "WT-LOCKED:"), f"rc={rc} open={c.open_keys()}"


@case("K69-merged-branch-still-suppresses-its-stale-status")
def _(c):
    git(c.repo, "checkout", "-q", "integration/test")
    git(c.repo, "merge", "-q", "--no-ff", "-m", "land beta", "fix/beta")
    git(c.repo, "checkout", "-q", "--detach", "HEAD")
    git(c.land, "checkout", "-q", "--detach", git(c.repo, "rev-parse", "integration/test"))
    c.run(now="2026-12-14T14:31:00+11:00")
    return not has(c, "STATUS-STALE:fix/beta") and has(c, "STATUS-STALE:fix/alpha"), f"open={c.open_keys()}"


@case("K70-fast-forward-landing-counts-only-when-recorded")
def _(c):
    git(c.repo, "branch", "-f", "integration/test", c.tips["fix/beta"])
    git(c.land, "checkout", "-q", "--detach", c.tips["fix/beta"])
    c.run()
    unrecorded = not has(c, "EDGE-VIOLATED")
    c.reg_text = branch_register(c.tips).replace(
        "| fix/beta | " + short(c.tips["fix/beta"]) + " | FLYING", "| fix/beta | " + short(c.tips["fix/beta"]) + " | LANDED"
    )
    rc = c.run()
    recorded = has(c, "EDGE-VIOLATED:WP-ALPHA>WP-BETA")
    return unrecorded and recorded and rc == 1, f"unrecorded-not-landed={unrecorded} recorded-landed={bool(recorded)} rc={rc}"


@case("K71-wt-locked-resting-on-the-record-carries-over-when-the-register-is-unreadable")
def _(c):
    git(c.repo, "branch", "fix/done", LINE0)
    row = f"| fix/done | {short(LINE0)} | LANDED | WP-ALPHA | A | delete | - |\n"
    c.reg_kw = {"extra_s2": row}
    p = os.path.join(c.dir, "done-wt")
    git(c.repo, "worktree", "add", "-q", p, "fix/done")
    git(c.repo, "worktree", "lock", p)
    rc1 = c.run()
    key = [k for k in c.open_keys() if k.startswith("WT-LOCKED:")]
    c.reg_kw = {"extra_s2": row.replace(" | delete | - |", " | delete |")}  # that row loses a cell: register unreadable
    rc2 = c.run()
    st = c.alerts.get(key[0], {}).get("state") if key else None
    cleared = [t for t in c.trans if t[2] == "cleared" and t[3].startswith("WT-LOCKED:")]
    return rc1 == 1 and bool(
        key
    ) and rc2 == 3 and st == "unknown" and not cleared, f"rc={rc1},{rc2} key={key} state={st} cleared={len(cleared)}"


@case("K72-a-landed-record-never-overrides-git-when-the-tip-is-not-on-the-line")
def _(c):
    c.reg_text = branch_register(c.tips).replace(
        "| fix/beta | " + short(c.tips["fix/beta"]) + " | FLYING", "| fix/beta | " + short(c.tips["fix/beta"]) + " | LANDED"
    )
    c.run(now="2026-12-14T14:31:00+11:00")
    return not has(c, "EDGE-VIOLATED") and bool(has(c, "STATUS-STALE:fix/beta")), f"open={c.open_keys()}"


# ---- clean-slate flags: --lane required; --repo and --line derived; no default landing worktree or runs glob ---------
# The usage refusals run with --check and without --drift, so a copy that predates these flags is judged on the flag
# under test, never refused for an unknown --drift. Each asserts its own one-line message, not just exit 2.
def _usage_refusal(c, rc, *needles):
    lines = c.out.strip().splitlines()
    ok = rc == 2 and len(lines) == 1 and all(n in lines[0] for n in needles)
    return ok, f"rc={rc} out={c.out.strip()[:240]!r}"


def _lane_file(c, name):
    with open(os.path.join(c.lane, "scheduler", name)) as f:
        return f.read()


@case("K73-no-lane-exit2-one-line-naming-the-files")
def _(c):
    rc = c.run(check=True, omit=("--lane", "--drift"))
    return _usage_refusal(c, rc, "--lane DIR is required", "BRANCH-REGISTER.md", "WP-REGISTER.md", "scheduler/")


@case("K74-lane-not-a-directory-exit2")
def _(c):
    rc = c.run(check=True, omit=("--drift",), over={"--lane": os.path.join(c.dir, "no-such-lane")})
    return _usage_refusal(c, rc, "--lane DIR is required and must be a directory", "no-such-lane")


@case("K75-no-repo-outside-a-git-repository-exit2")
def _(c):
    outside = os.path.join(c.dir, "not-a-repo")
    os.makedirs(outside)
    rc = c.run(check=True, omit=("--repo", "--drift"), cwd=outside, env={"GIT_CEILING_DIRECTORIES": c.dir})
    return _usage_refusal(c, rc, "not inside a git repository")


@case("K76-no-line-and-no-git-config-exit2")
def _(c):
    rc = c.run(check=True, omit=("--line", "--drift"))
    return _usage_refusal(c, rc, "set --line or git config elspeth.integrationBranch")


@case("K77-landing-wt-not-a-directory-exit2")
def _(c):
    rc = c.run(check=True, omit=("--drift",), over={"--landing-wt": os.path.join(c.dir, "no-such-landing")})
    return _usage_refusal(c, rc, "--landing-wt", "no-such-landing", "is not a directory")


@case("K83-landing-wt-plain-directory-exit2")
def _(c):
    plain = os.path.join(c.dir, "plain-dir")
    os.makedirs(plain)
    rc = c.run(check=True, omit=("--drift",), over={"--landing-wt": plain}, env={"GIT_CEILING_DIRECTORIES": c.dir})
    return _usage_refusal(c, rc, "--landing-wt", "plain-dir", "is not the top of a git worktree")


@case("K84-landing-wt-directory-inside-a-checkout-exit2")
def _(c):
    nested = os.path.join(c.land, "src")  # a real directory of the landing worktree, but not its top
    assert os.path.isdir(nested)
    rc = c.run(check=True, omit=("--drift",), over={"--landing-wt": nested})
    return _usage_refusal(c, rc, "--landing-wt", "is not the top of a git worktree")


@case("K78-line-from-git-config")
def _(c):
    git(c.repo, "config", "elspeth.integrationBranch", "integration/test")
    rc = c.run(omit=("--line",))
    lr = json.loads(_lane_file(c, "last-run.json"))
    return rc == 0 and c.open_keys() == [] and lr["line_ref"] == "integration/test", f"rc={rc} line_ref={lr['line_ref']}"


@case("K79-repo-defaults-to-the-main-checkout-not-the-current-worktree")
def _(c):
    rc = c.run(omit=("--repo",), cwd=c.land)  # c.land is a linked worktree of c.repo
    lr = json.loads(_lane_file(c, "last-run.json"))
    same = os.path.realpath(lr["repo"]) == os.path.realpath(c.repo)
    return rc == 0 and same, f"rc={rc} repo={lr['repo']} want={c.repo}"


@case("K80-landing-wt-absent-is-reported-not-given")
def _(c):
    tag = "- landing worktree: not given"
    rc1 = c.run(omit=("--landing-wt",))
    absent = _lane_file(c, "REPORT.md")
    rc2 = c.run()
    given = _lane_file(c, "REPORT.md")
    return rc1 == 0 and tag in absent and rc2 == 0 and tag not in given, f"rc={rc1},{rc2} absent-tagged={tag in absent}"


@case("stale-landing-base-exit1-names-both-tips")
def _(c):
    landing = git(c.repo, "commit-tree", f"{LINE0}^{{tree}}", "-p", LINE0, "-m", "landing from the old line")
    git(c.land, "checkout", "-q", "--detach", landing)
    line = commit_on(c.repo, "integration/test", {"line.txt": "line advances\n"}, "advance line")
    rc = c.run()
    detail = c.alerts.get("LANDING-BASE-STALE", {}).get("detail", "")
    expected = f"landing HEAD {short(landing)} and line tip {short(line)}: the landing was prepared on an older line tip"
    ok = rc == 1 and "LANDING-BASE-STALE" in c.open_keys() and detail == expected
    return ok, f"rc={rc} detail={detail!r}"


@case("unrelated-landing-history-exit3-names-both-tips")
def _(c):
    landing = git(c.repo, "commit-tree", f"{LINE0}^{{tree}}", "-m", "unrelated landing")
    git(c.land, "checkout", "-q", "--detach", landing)
    rc = c.run()
    expected = f"landing HEAD {short(landing)} and line tip {short(LINE0)} have no merge base"
    return rc == 3 and expected in c.err, f"rc={rc} err={c.err.strip()!r}"


@case("K81-runs-glob-absent-is-not-measured-and-given-counts-its-matches")
def _(c):
    rc1 = c.run(omit=("--runs-glob",))
    rep1, lr1 = _lane_file(c, "REPORT.md"), json.loads(_lane_file(c, "last-run.json"))
    for n in ("r1", "r2"):
        write(os.path.join(c.runs, n, "results.txt"), "stack: 1 member(s), x\n")
    rc2 = c.run()
    rep2, lr2 = _lane_file(c, "REPORT.md"), json.loads(_lane_file(c, "last-run.json"))
    ok = (
        rc1 == 0
        and "- windows: not measured (--runs-glob absent)" in rep1
        and lr1["windows"] is None
        and rc2 == 0
        and "- --runs-glob matched 2 file(s)" in rep2
        and "not measured" not in rep2
        and lr2["windows"]["n"] == 0
    )
    return ok, f"rc={rc1},{rc2} windows={lr1['windows']},{lr2['windows']}"


@case("unreadable-run-results-exit3-names-file")
def _(c):
    path = os.path.join(c.runs, "unreadable", "results.txt")
    os.makedirs(path)
    rc = c.run()
    expected = f"INCOMPLETE [runs]: {path}: cannot read run results"
    return rc == 3 and expected in c.err, f"rc={rc} err={c.err.strip()!r}"


@case("K82-drift-defaults-to-the-file-beside-the-scheduler")
def _(c):
    tool = os.path.join(c.dir, "tool")
    os.makedirs(tool)
    shutil.copy(A.scheduler, os.path.join(tool, "scheduler.py"))
    marker = os.path.join(c.dir, "beside-ran")
    write(os.path.join(tool, "branch-drift.sh"), f'#!/usr/bin/env bash\ntouch "{marker}"\nexec bash "{c.drift}" "$@"\n')
    rc = c.run(scheduler=os.path.join(tool, "scheduler.py"), omit=("--drift",))
    return rc == 0 and os.path.exists(marker), f"rc={rc} beside-ran={os.path.exists(marker)}"


def _failed_drift(c, script, why):
    """A real drift run folds in DRIFT-A; then the stand-in script must make the run exit 3, name why in a P line and
    carry DRIFT-A over as unknown, never clear it as if no drift was found."""
    git(c.repo, "branch", "fix/unnamed", LINE0)
    rc1 = c.run()
    folded = has(c, "DRIFT-A:fix/unnamed")
    write(c.drift, script)
    rc2 = c.run()
    st = c.alerts.get("DRIFT-A:fix/unnamed", {}).get("state")
    named = f"INCOMPLETE [drift]: {why}" in c.err
    ok = rc1 == 1 and folded and rc2 == 3 and named and st == "unknown"
    return ok, f"rc={rc1},{rc2} folded={folded} named={named} DRIFT-A state={st}"


@case("K85-drift-empty-script-exit0-no-report-is-exit3")
def _(c):
    return _failed_drift(c, "", "branch-drift.sh exit 0 but wrote no BRANCH-DRIFT.md")


@case("K86-drift-exit1-no-report-is-exit3")
def _(c):
    return _failed_drift(c, "exit 1\n", "branch-drift.sh exit 1 but wrote no BRANCH-DRIFT.md")


@case("K87-drift-report-without-a-section-header-is-exit3")
def _(c):
    # --register is the 4th argument; the report goes beside it, as the real tool writes it
    script = 'printf "# BRANCH-DRIFT\\n\\n- `fix/unnamed` looks fine\\n" > "$(dirname "$4")/BRANCH-DRIFT.md"\nexit 0\n'
    return _failed_drift(c, script, 'branch-drift.sh exit 0 but its BRANCH-DRIFT.md has no "## X. " section header')


@case("truncated-drift-report-exit3-names-missing-sections")
def _(c):
    script = 'printf \'## A. Local branches (0)\\n- none\\n\' > "$(dirname "$4")/BRANCH-DRIFT.md"\nexit 0\n'
    return _failed_drift(c, script, "branch-drift.sh exit 0 but its BRANCH-DRIFT.md is missing sections: P, B, C, D, E, F, G, M, I")


def _drift_report_script(sections, exit_code, entries=None):
    entries = entries or {}
    report = "".join(f"## {s}. Fixture section\n- {entries.get(s, 'none')}\n" for s in sections)
    return f'cat > "$(dirname "$4")/BRANCH-DRIFT.md" <<\'REPORT\'\n{report}REPORT\nexit {exit_code}\n'


@case("K93-drift-g-entry-folds-into-alert")
def _(c):
    write(c.drift, _drift_report_script("PABCDEFGMI", 1, {"G": "`wt-x`: dirty detached worktree"}))
    rc = c.run()
    keys = c.open_keys()
    return rc == 1 and keys == ["DRIFT-G:wt-x"], f"rc={rc} open={keys}"


@case("K94-drift-report-missing-only-g-exit3")
def _(c):
    script = _drift_report_script("PABCDEFMI", 0)
    return _failed_drift(c, script, "branch-drift.sh exit 0 but its BRANCH-DRIFT.md is missing sections: G")


def _empty_flags(c, flags):
    """Each flag given "" must be exit 2 with one line naming it; run from inside the fixture repo, so an empty --repo
    that fell back to the current directory would read the fixture, never a real checkout."""
    bad = []
    for flag in flags:
        rc = c.run(check=True, over={flag: ""}, cwd=c.repo)
        ok, why = _usage_refusal(c, rc, flag, "was given an empty value")
        if not ok:
            bad.append(f"{flag}: {why}")
    return not bad, "; ".join(bad) or f"all refused: {' '.join(flags)}"


@case("K92-drift-exit3-with-an-empty-p-section-is-exit3")
def _(c):
    # the drift tool says incomplete (exit 3) but lists nothing under P: the run must still be incomplete
    write(c.drift, 'printf \'## P. INCOMPLETE\\n- none\\n\' > "$(dirname "$4")/BRANCH-DRIFT.md"\nexit 3\n')
    rc = c.run()
    named = "INCOMPLETE [drift]: branch-drift.sh failed (exit 3)" in c.err
    return rc == 3 and named, f"rc={rc} named={named} err={c.err.strip()[-160:]!r}"


@case("K88-empty-flag-value-exit2")
def _(c):
    return _empty_flags(c, ("--repo", "--line", "--lane", "--drift", "--landing-wt", "--runs-glob", "--now"))


@case("K89-empty-tmp-exit2")
def _(c):
    return _empty_flags(c, ("--tmp",))


@case("K90-booking-kinds-in-the-header-are-accepted-and-others-exit3")
def _(c):
    # the kinds come from the scheduler's own header (--help), so the documented list is what is tested
    h = subprocess.run([sys.executable, "-I", A.scheduler, "--help"], capture_output=True, text=True, env=ENV)
    text = " ".join(h.stdout.split())
    i = text.find("Booking kinds: ")
    kinds = [k.strip() for k in text[i + len("Booking kinds: ") : text.find(".", i)].split(",")] if i >= 0 else []
    row = "1\t{}\tfix/alpha\t2026-12-14T12:10:00+11:00\t2026-12-14T12:40:00+11:00\tbooked\tatc\t2026-12-14T11:50:00+11:00\n"
    refused = []
    for k in [*kinds, "no-such-kind"]:
        c.side["bookings.tsv"] = H["bookings.tsv"] + row.format(k)
        rc = c.run(check=True)
        if rc != 0:
            refused.append(f"{k}: rc={rc} {c.err.strip()[-120:]!r}")
    ok = "external" in kinds and len(refused) == 1 and refused[0].startswith("no-such-kind: rc=3") and "kind must be" in refused[0]
    return ok, f"documented={kinds} refused={refused}"


@case("K91-a-run-that-crashes-leaves-the-stub-not-the-last-report")
def _(c):
    rc1 = c.run()  # a clean run: its normal end overwrites the stub with the full report
    rep1, alerts1 = _lane_file(c, "REPORT.md"), _lane_file(c, "ALERTS.tsv")
    orig = c.materialise

    def undecodable():
        orig()
        with open(os.path.join(c.lane, "WP-REGISTER.md"), "ab") as f:
            f.write(b"| E9 WP-ETA | caf\xe9 | A | PLANNED |\n")

    c.materialise = undecodable
    rc2 = c.run(expect_crash=True)  # the decode error reaches the crash handler on purpose; checked below
    crashed = "UnicodeDecodeError" in c.err and "tool error" in c.err
    rep2, lr2 = _lane_file(c, "REPORT.md"), json.loads(_lane_file(c, "last-run.json"))
    stub = rep2.startswith(f"run {lr2.get('run_id')} started at ") and rep2.rstrip().endswith(
        "no result yet. If this remains, the run failed; read its exit code."
    )
    kept = _lane_file(c, "ALERTS.tsv") == alerts1
    ok = rc1 == 0 and "no result yet" not in rep1 and rc2 == 3 and crashed and stub and lr2.get("exit", 0) is None and kept
    return ok, f"rc={rc1},{rc2} crashed={crashed} stub={stub} last-run exit={lr2.get('exit', 'absent')} alerts kept={kept}"


@case("K95-drift-W-entry-folds-as-an-alert")
def _(c):
    # the landing worktree has no WORKTREE-REGISTER row: drift's section W reports it; the scheduler must alert
    c.wtreg_edit = lambda t: "\n".join(row for row in t.split("\n") if not row.startswith("| land |"))
    rc = c.run()
    w = sorted(k for k in c.alerts if k.startswith("DRIFT-W"))
    return rc == 1 and w == ["DRIFT-W:land"], f"rc={rc} W={w} open={c.open_keys()}"


@case("K96-registered-worktrees-give-no-W-alert")
def _(c):
    rc = c.run()
    w = sorted(k for k in c.alerts if k.startswith("DRIFT-W"))
    return rc == 0 and w == [] and "INCOMPLETE" not in c.out, f"rc={rc} W={w} out={c.out[-200:]!r}"


@case("K97-no-worktree-register-is-incomplete")
def _(c):
    c.wtreg_omit = True
    rc = c.run()
    ok = rc == 3 and "INCOMPLETE [drift]" in c.out and "WORKTREE-REGISTER.md is missing" in c.out
    return ok, f"rc={rc} out={c.out[-300:]!r}"


@case("K98-full-ref-row-present-agrees-with-drift")
def _(c):
    # a §2 row naming a ref outside refs/heads that exists: neither drift nor the scheduler reports it in B
    git(c.repo, "update-ref", "refs/lane-x/keep", LINE0)
    c.reg_kw = {"extra_s2": f"| refs/lane-x/keep | {short(LINE0)} | KEPT | WP-ALPHA | A | n | 1 |\n"}
    rc = c.run()
    bad = sorted(k for k in c.alerts if k.startswith(("DRIFT-B", "DRIFT-DISAGREE")))
    return rc == 0 and bad == [], f"rc={rc} B/disagree={bad} open={c.open_keys()}"


@case("K99-full-ref-row-missing-is-B-on-both-sides")
def _(c):
    c.reg_kw = {"extra_s2": "| refs/lane-x/gone | abcdef1234 | KEPT | WP-ALPHA | A | n | 1 |\n"}
    rc = c.run()
    keys = sorted(k for k in c.alerts if k.startswith(("DRIFT-B", "DRIFT-DISAGREE")))
    return rc == 1 and keys == ["DRIFT-B:refs/lane-x/gone"], f"rc={rc} keys={keys}"


def main():
    global A, W
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scheduler")
    ap.add_argument("--drift")
    ap.add_argument("--work")
    ap.add_argument("--only", default=None)
    ap.add_argument("--list", action="store_true")
    A = ap.parse_args()
    if A.list:
        for name, _fn in CASES:
            print(name)
        return 0
    if not (A.scheduler and A.drift and A.work):
        ap.error("--scheduler, --drift and --work are required unless --list")
    W = os.path.abspath(A.work)
    if os.path.exists(W) and (not os.path.isdir(W) or os.listdir(W)):
        ap.error(f"--work {W} must be a new or empty directory")  # never delete what is already there
    os.makedirs(W, exist_ok=True)
    build_base()
    results = []
    for name, fn in CASES:
        if A.only and A.only != name:
            continue
        c = None
        CRASHED.clear()
        try:
            c = Case(name)
            ok, why = fn(c)
        except Exception as e:
            ok, why = False, f"harness error {e!r}"
        results.append((name, ok))
        print(f"{'PASS' if ok else 'FAIL'} {name}: {why}")
        if not ok and CRASHED:
            print(f"   tool crashed: {CRASHED} in the whole output of this case's runs")
        if not ok and c is not None:
            print("   output:", c.__dict__.get("out", "")[-600:].replace("\n", "\n   "))
    fails = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(fails)}/{len(results)} PASS" + (f"; FAIL: {', '.join(fails)}" if fails else ""))
    return 1 if fails or not results else 0


if __name__ == "__main__":
    sys.exit(main())
