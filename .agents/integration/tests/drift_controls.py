#!/usr/bin/env python3
"""Controls for branch-drift.sh. Each case builds its own fixture repo and register under --work (never a real repo or
lane), runs the tool and checks its exit code and report sections.
  drift_controls.py --drift PATH --work DIR [--only CASE]
  drift_controls.py --list
Exit 0 only when every case run passes."""

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys

LINE = "integration/x"
ENV = dict(
    os.environ,
    LC_ALL="C",
    GIT_AUTHOR_NAME="fx",
    GIT_AUTHOR_EMAIL="fx@example.invalid",
    GIT_COMMITTER_NAME="fx",
    GIT_COMMITTER_EMAIL="fx@example.invalid",
    GIT_CONFIG_GLOBAL="/dev/null",  # hermetic: no user or system git config (elspeth.integrationBranch included)
    GIT_CONFIG_NOSYSTEM="1",
)
CASES = []
# Signs that branch-drift crashed rather than answered: a Python traceback, a compile error, or its own crash
# handler's line. Searched in the WHOLE output of every run in a case (the printed tail is for people only).
TOOL_CRASH = ("Traceback (most recent call last)", "SyntaxError", "tool error")
CRASHED = []  # TOOL_CRASH markers seen in the current case's runs; main() resets it per case


def saw(out, expect_crash=False):
    """Record the crash markers in one run's whole output, unless the case drives the tool into its crash handler on
    purpose (it must then check the crash it expects)."""
    if not expect_crash:
        CRASHED.extend(m for m in TOOL_CRASH if m in out and m not in CRASHED)


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn

    return deco


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def read(path):
    with open(path) as f:
        return f.read()


class Fx:
    """A fixture repo: main holds `base` then `line`; integration/x (the line) and release/1.0 sit at `line`;
    landed1, landed2, sup, rel/9.9 and orphanland at `base`; fly, appr, hold and fix/a-2 each one commit past the line."""

    def __init__(self, work, name, tool):
        self.dir = os.path.join(work, name)
        self.repo = os.path.join(self.dir, "repo")
        self.reg = os.path.join(self.dir, "reg", "BRANCH-REGISTER.md")
        self.wtreg = os.path.join(self.dir, "reg", "WORKTREE-REGISTER.md")
        self.auto_wtreg = True
        self.tool = tool
        os.makedirs(self.dir)
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True, env=ENV)
        self.c("base")
        for b in ("landed1", "landed2", "sup", "rel/9.9", "orphanland"):
            self.g("branch", b)
        self.c("line")
        self.g("branch", LINE)
        self.g("branch", "release/1.0")
        self.g("checkout", "-q", "-b", "fly")
        self.c("fly")
        for b in ("appr", "hold", "fix/a-2"):
            self.g("checkout", "-q", "-b", b, LINE)
            self.c(b)
        self.g("checkout", "-q", "main")
        self.out = self.err = ""

    def g(self, *a):
        r = subprocess.run(["git", "-C", self.repo, *a], capture_output=True, text=True, env=ENV)
        if r.returncode != 0:
            raise RuntimeError(f"fixture git {a} failed: {r.stderr}")
        return r.stdout.strip()

    def c(self, msg):
        write(os.path.join(self.repo, "f"), msg + "\n")
        self.g("add", "f")
        self.g("commit", "-qm", msg)

    def sha(self, ref):
        return self.g("rev-parse", "--short=10", ref)

    def detached(self, name, *, dirty=False):
        path = os.path.join(self.dir, name)
        self.g("worktree", "add", "-q", "--detach", path, LINE)
        if dirty:
            write(os.path.join(path, "untracked.txt"), "uncommitted\n")
        return path

    def register(self):
        s = self.sha
        return f"""# BRANCH REGISTER (fixture)

## 2. Active and planned branches (local)

| Branch | sha | State | WP | Owner | Next actions | Slot |
|---|---|---|---|---|---|---|
| fly | {s("fly")} | FLYING | WP-ONE | builder-1 | x | 1 |
| appr | {s("appr")} | APPROACH | WP-ONE | builder-1 | x | 2 |
| hold, fix/a-2 | {s("hold")}, {s("fix/a-2")} | HOLDING | WP-TWO | builder-2 | x | 3 |
| sup | {s("sup")} (old base) | superseded | WP-TWO | builder-2 | delete | — |
| gone | 1234567890 | DELETED earlier | WP-TWO | — | — | — |
| {LINE} | {s(LINE)} | PROTECTED (the line) | — | lead-x | — | — |
| release/1.0, main | {s("release/1.0")}, {s("main")} | PROTECTED | — | lead-x | — | — |
| rel/9.9.1 | 1234567890 | DELETED | — | — | — | — |

## 3. Orphans

| Branch | sha | Ahead of line | Proposed disposition | Owner |
|---|---|---|---|---|
| orphanland | {s("orphanland")} | 0 | LANDED: delete | lead-x |

## 4. Landed: cleanup only

By name: landed1, landed2, and the last one is rel/9.9.

## 6. Detached worktrees

"""

    def mkreg(self, edit=None):
        """Write the register as it stands now; edit(text) -> text changes it, and must change it."""
        text = self.register()
        if edit is not None:
            new = edit(text)
            if new == text:
                raise RuntimeError("register edit changed nothing")
            text = new
        write(self.reg, text)

    def worktree_register(self):
        rows = ["## Worktrees", "", "| Tree | Path | HEAD | Branch | Note |", "|---|---|---|---|---|"]
        for block in self.g("worktree", "list", "--porcelain", "-z").split("\0\0")[1:]:
            if not block:
                continue
            fields = dict(field.partition(" ")[::2] for field in block.split("\0"))
            path, sha = fields["worktree"], fields["HEAD"]
            branch, note = "DETACHED", "-"
            if "detached" in fields:
                count = int(self.g("rev-list", "--count", sha, "--not", "--branches", "--remotes", "--tags"))
                if count:
                    note = f"HOLDS {count} commit(s)"
            else:
                branch = fields["branch"].removeprefix("refs/heads/")
            rows.append(f"| {os.path.basename(path)} | {path} | {sha[:10]} | {branch} | {note} |")
        return "\n".join(rows) + "\n"

    def mkwtreg(self, edit=None):
        self.auto_wtreg = False
        text = self.worktree_register()
        if edit is not None:
            new = edit(text)
            if new == text:
                raise RuntimeError("worktree register edit changed nothing")
            text = new
        write(self.wtreg, text)

    def run(self, omit=(), over=None, cwd=None, env=None, tool=None, expect_crash=False):
        flags = {"--repo": self.repo, "--register": self.reg, "--line": LINE, **(over or {})}
        cmd = ["bash", tool or self.tool]
        for k, v in flags.items():
            if k not in omit:
                cmd += [k, v]
        if self.auto_wtreg:
            write(self.wtreg, self.worktree_register())
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd or self.dir, env=dict(ENV, **(env or {})))
        self.out, self.err = r.stdout, r.stderr
        saw(r.stdout + r.stderr, expect_crash)
        return r.returncode

    def report(self):
        p = os.path.join(os.path.dirname(self.reg), "BRANCH-DRIFT.md")
        return read(p) if os.path.isfile(p) else ""

    def sec(self, letter):
        """The '- ' entries of report section `letter` (empty when the section or the report is absent)."""
        out, inside = [], False
        for line in self.report().splitlines():
            if line.startswith("## "):
                inside = line.startswith(f"## {letter}. ")
                continue
            if inside and line.startswith("- "):
                out.append(line)
        return out

    def has(self, letter, needle):
        return any(needle in x for x in self.sec(letter))


def one_line(fx, rc, *needles):
    lines = (fx.out + fx.err).strip().splitlines()
    ok = rc == 2 and len(lines) == 1 and all(n in lines[0] for n in needles)
    return ok, f"rc={rc} out={(fx.out + fx.err).strip()[:240]!r}"


# ================================================================ cases converted from the shell controls
@case("D00a-clean-fixture-exit0")
def _(fx):
    fx.mkreg()
    rc = fx.run()
    return rc == 0, f"rc={rc}"


@case("D00b-clean-fixture-sections-empty")
def _(fx):
    fx.mkreg()
    fx.run()
    nones = fx.report().splitlines().count("- none")
    return nones >= 7, f"'- none' lines={nones}"


@case("D00c-names-before-punctuation-are-named")
def _(fx):
    fx.mkreg()
    fx.run()
    a = fx.sec("A")
    return not any(re.search(r"landed2|rel/9\.9", x) for x in a), f"A={a}"


@case("D00d-superseded-branch-on-the-line-chain-is-not-a-delete-candidate")
def _(fx):
    # sup sits at `base`, a commit on the line's first-parent chain: an ancestor, but not landed
    fx.mkreg()
    rc = fx.run()
    return rc == 0 and not fx.has("I", "`sup`"), f"rc={rc} I={fx.sec('I')}"


@case("D01-negative-control-the-old-matcher-misses-punctuated-names")
def _(fx):
    old = os.path.join(fx.dir, "old.sh")
    s = read(fx.tool)
    new_m, old_m = 'r"(?![A-Za-z0-9_/-])(?![.,][A-Za-z0-9_/-])"', 'r"(?![A-Za-z0-9._/-])"'
    if s.count(new_m) != 1:
        return False, f"matcher anchor found {s.count(new_m)} times"
    write(old, s.replace(new_m, old_m))
    fx.mkreg()
    rc = fx.run(tool=old)
    return rc == 1 and fx.has("A", "rel/9.9"), f"rc={rc} A={fx.sec('A')}"


@case("D02-unnamed-branch-and-near-miss-in-A")
def _(fx):
    fx.g("branch", "stray", LINE)
    fx.g("branch", "fix/a", LINE)
    fx.mkreg()
    rc = fx.run()
    return rc == 1 and fx.has("A", "`stray`") and fx.has("A", "`fix/a`"), f"rc={rc} A={fx.sec('A')}"


@case("D02b-branch-named-only-in-prose-with-commits-off-the-line-in-A")
def _(fx):
    # `prosey` holds a commit off the line and is named only in §4's prose; landed1 (an ancestor) stays out of A
    fx.g("branch", "prosey", "fly")
    fx.mkreg(lambda t: t.replace("By name: landed1,", "By name: prosey, landed1,"))
    rc = fx.run()
    ok = rc == 1 and fx.has("A", "`prosey`") and fx.has("A", "named only outside") and not fx.has("A", "landed1")
    return ok, f"rc={rc} A={fx.sec('A')}"


@case("D03-row-whose-branch-is-missing-in-B")
def _(fx):
    fx.mkreg(lambda t: t.replace("| gone |", "| ghost | 1234567890 | HOLDING | WP-THREE | builder-3 | x | 9 |\n| gone |", 1))
    rc = fx.run()
    return rc == 1 and fx.has("B", "`ghost`") and not fx.has("B", "`gone`"), f"rc={rc} B={fx.sec('B')}"


PRE_ROW = "| fix/pre | {sha} | PRE-REGISTERED (12:00:00, builder-3): NOT CREATED. Cut later | WP-THREE | builder-3 | x | — |\n"


@case("D03a-pre-registered-row-with-no-sha-and-no-branch-is-information")
def _(fx):
    fx.mkreg(lambda t: t.replace("| gone |", PRE_ROW.format(sha="—") + "| gone |", 1))
    rc = fx.run()
    b = fx.sec("B")
    ok = rc == 0 and b == ["- none"] and fx.has("I", "`fix/pre` is PRE-REGISTERED and not yet created")
    return ok, f"rc={rc} B={b} I={fx.sec('I')}"


@case("D03b-pre-registered-row-with-a-sha-and-no-branch-is-in-B")
def _(fx):
    fx.mkreg(lambda t: t.replace("| gone |", PRE_ROW.format(sha="1234567890") + "| gone |", 1))
    rc = fx.run()
    ok = rc == 1 and fx.has("B", "`fix/pre`") and not fx.has("I", "fix/pre")
    return ok, f"rc={rc} B={fx.sec('B')} I={fx.sec('I')}"


@case("D04a-flying-and-approach-moves-are-M-only")
def _(fx):
    fx.mkreg()
    for b in ("fly", "appr"):
        fx.g("checkout", "-q", b)
        fx.c(b + "2")
    fx.g("checkout", "-q", "main")
    rc = fx.run()
    return rc == 0 and fx.has("M", "`fly`") and fx.has("M", "`appr`"), f"rc={rc} M={fx.sec('M')}"


@case("D04b-holding-move-is-C")
def _(fx):
    fx.mkreg()
    fx.g("checkout", "-q", "hold")
    fx.c("hold2")
    fx.g("checkout", "-q", "main")
    rc = fx.run()
    return rc == 1 and fx.has("C", "`hold`"), f"rc={rc} C={fx.sec('C')}"


@case("D05-orphan-row-on-the-line-chain-is-information-not-drift")
def _(fx):
    # orphanland sits at `base`, on the line's first-parent chain: an ancestor, but not landed
    fx.mkreg(lambda t: t.replace("| 0 | LANDED: delete |", "| 0 | ORPHAN: check |"))
    rc = fx.run()
    ok = rc == 0 and not fx.has("D", "`orphanland`") and fx.has("I", "`orphanland` (ORPHAN) sits on")
    return ok, f"rc={rc} D={fx.sec('D')} I={fx.sec('I')}"


@case("D06-worktree-on-unnamed-branch-in-E")
def _(fx):
    wt = os.path.join(fx.dir, "wt")
    fx.g("worktree", "add", "-q", "-b", "wtstray", wt, LINE)
    fx.mkreg()
    rc = fx.run()
    return rc == 1 and any("wtstray" in x and wt in x for x in fx.sec("E")), f"rc={rc} E={fx.sec('E')}"


def _incomplete(fx, rc):
    lines = [x for x in fx.sec("P") if x.startswith("- line")]
    return rc == 3 and len(lines) >= 1 and "INCOMPLETE" in fx.err, f"rc={rc} P={fx.sec('P')}"


@case("D07a-two-branches-one-sha-exit3")
def _(fx):
    def edit(t):
        i = t.index("| hold, fix/a-2 |")
        j = t.index(" | HOLDING", i)
        return t[:i] + "| hold, fix/a-2 | 1234567890" + t[j:]

    fx.mkreg(edit)
    return _incomplete(fx, fx.run())


@case("D07b-extra-cells-exit3")
def _(fx):
    a = "| 0 | LANDED: delete |"
    fx.mkreg(lambda t: t.replace(a, a + " extra | cells |"))
    return _incomplete(fx, fx.run())


@case("D07c-prose-row-exit3")
def _(fx):
    fx.mkreg(lambda t: t.replace("| gone |", "| (3 other backups) | — | DELETED | — | — | — | — |\n| gone |", 1))
    return _incomplete(fx, fx.run())


@case("invalid-sha-cell-exit3-names-line")
def _(fx):
    row = "| fly |"
    tip = fx.sha("fly")
    fx.mkreg(lambda t: t.replace(f"{row} {tip} |", f"{row} not-a-sha |", 1))
    line = next(i for i, text in enumerate(read(fx.reg).splitlines(), 1) if text.startswith(row))
    rc = fx.run()
    expected = f"- line {line} (§2): invalid sha cell 'not-a-sha'"
    return rc == 3 and expected in fx.sec("P"), f"rc={rc} P={fx.sec('P')}"


@case("indented-register-row-exit3-names-line")
def _(fx):
    row = "| fly |"
    fx.mkreg(lambda t: t.replace(f"\n{row}", f"\n  {row}", 1))
    line = next(i for i, text in enumerate(read(fx.reg).splitlines(), 1) if text.startswith(f"  {row}"))
    rc = fx.run()
    expected = f"- line {line} (§2): indented table row"
    return rc == 3 and expected in fx.sec("P"), f"rc={rc} P={fx.sec('P')}"


@case("ancestry-git-error-exit3-names-sha")
def _(fx):
    fx.mkreg()
    sha = fx.g("rev-parse", "fly")
    real_git = shutil.which("git")
    assert real_git is not None
    bin_dir = os.path.join(fx.dir, "bin")
    stand_in = os.path.join(bin_dir, "git")
    write(
        stand_in,
        "#!/usr/bin/env bash\n"
        f'if [[ "$3" == merge-base && "$4" == --is-ancestor && "$5" == {sha} ]]; then exit 128; fi\n'
        f'exec {shlex.quote(real_git)} "$@"\n',
    )
    os.chmod(stand_in, 0o700)
    rc = fx.run(env={"PATH": bin_dir + os.pathsep + ENV["PATH"]})
    expected = f"git could not check ancestry of {sha}"
    ok = rc == 3 and expected in fx.err and any(expected in p and "exit 128" in p for p in fx.sec("P"))
    return ok, f"rc={rc} P={fx.sec('P')}"


@case("D08-register-missing-exit3")
def _(fx):
    os.makedirs(os.path.dirname(fx.reg))
    rc = fx.run()
    return rc == 3 and "register is missing" in fx.report(), f"rc={rc} {fx.report()[-200:]!r}"


@case("D10a-bad-line-exit3-and-no-stale-report")
def _(fx):
    fx.mkreg()
    write(os.path.join(os.path.dirname(fx.reg), "BRANCH-DRIFT.md"), "stale\n")
    rc = fx.run(over={"--line": "nosuchref"}, expect_crash=True)
    rep = fx.report()
    return rc == 3 and "tool failed" in rep and "stale" not in rep.splitlines(), f"rc={rc} {rep[-200:]!r}"


@case("D10b-repo-not-a-repository-exit3")
def _(fx):
    notrepo = os.path.join(fx.dir, "notrepo")
    os.makedirs(notrepo)
    fx.mkreg()
    rc = fx.run(over={"--repo": notrepo}, env={"GIT_CEILING_DIRECTORIES": fx.dir}, expect_crash=True)
    return rc == 3 and "tool failed" in fx.report(), f"rc={rc} {fx.report()[-200:]!r}"


@case("D11a-columns-found-by-header-name")
def _(fx):
    recorded, actual = fx.sha("fly"), fx.sha("hold")

    def edit(t):
        t = t.replace("| Branch | sha | State |", "| Branch | Kind | sha | State |", 1)
        t = t.replace("|---|---|---|---|---|---|---|", "|---|---|---|---|---|---|---|---|", 1)
        t = t.replace(f"| hold, fix/a-2 | {actual},", f"| hold, fix/a-2 | {recorded},", 1)
        out, sect = [], None
        for line in t.splitlines():
            if line.startswith("## "):
                sect = line[3]
            if sect == "2" and line.startswith("| ") and not line.startswith("| Branch"):
                cells = line.split("|")
                cells.insert(2, " fix ")
                line = "|".join(cells)
            out.append(line)
        return "\n".join(out) + "\n"

    fx.mkreg(edit)
    rc = fx.run()
    expected = f"`hold` recorded {recorded}, now {actual} (HOLDING)"
    return rc == 1 and fx.has("C", expected), f"rc={rc} C={fx.sec('C')}"


@case("D11b-no-sha-column-exit3")
def _(fx):
    fx.mkreg(lambda t: t.replace("| Branch | sha | State |", "| Branch | commit | State |", 1))
    rc = fx.run()
    return rc == 3 and fx.has("P", "no 'sha' column"), f"rc={rc} P={fx.sec('P')}"


@case("D11c-renumbered-section-exit3")
def _(fx):
    fx.mkreg(lambda t: t.replace("## 2. Active", "## 7. Active", 1))
    rc = fx.run()
    return rc == 3 and fx.has("P", "§2: no table found"), f"rc={rc} P={fx.sec('P')}"


@case("D12-row-state-contradicts-git-in-F")
def _(fx):
    fx.g("branch", "keeper", LINE)
    fx.g("checkout", "-q", "-b", "notlanded", LINE)
    fx.c("nl")
    fx.g("checkout", "-q", "main")
    rows = f"| keeper | {fx.sha('keeper')} | DELETED | WP-TWO | — | — | — |\n| notlanded | {fx.sha('notlanded')} | LANDED | WP-TWO | — | — | — |\n"
    fx.mkreg(lambda t: t.replace("| gone |", rows + "| gone |", 1))
    rc = fx.run()
    ok = rc == 1 and fx.has("F", "`keeper` is marked DELETED") and fx.has("F", "`notlanded` is marked LANDED")
    return ok, f"rc={rc} F={fx.sec('F')}"


@case("D13-first-parent-holding-is-info-merged-approach-is-drift")
def _(fx):
    fx.g("branch", "atline", LINE)
    fx.g("checkout", "-q", LINE)
    fx.g("merge", "-q", "--no-ff", "-m", "land appr", "appr")
    fx.g("checkout", "-q", "main")
    row = f"| atline | {fx.sha('atline')} | HOLDING | WP-TWO | builder-2 | x | 4 |\n"
    fx.mkreg(lambda t: t.replace("| gone |", row + "| gone |", 1))
    rc = fx.run()
    ok = (
        rc == 1 and fx.has("D", "`appr` is landed (merged into") and fx.has("I", "`atline` (HOLDING) sits on") and not fx.has("D", "atline")
    )
    return ok, f"rc={rc} D={fx.sec('D')} I={fx.sec('I')}"


@case("D14-line-advanced-and-its-protected-row-not-updated-is-C")
def _(fx):
    fx.mkreg()
    fx.g("checkout", "-q", LINE)
    fx.c("advance")
    fx.g("checkout", "-q", "main")
    rc = fx.run()
    return rc == 1 and fx.has("C", f"`{LINE}` recorded"), f"rc={rc} C={fx.sec('C')}"


@case("D09-read-only-no-ref-changes")
def _(fx):
    fx.mkreg()
    before = fx.g("for-each-ref")
    rc = fx.run()
    return rc == 0 and fx.g("for-each-ref") == before, f"rc={rc} refs unchanged={fx.g('for-each-ref') == before}"


# ================================================================ clean-slate flags: --register required; --repo and
# --line derived. The refusals assert their own one-line message, not just exit 2.
@case("D15-no-register-exit2")
def _(fx):
    fx.mkreg()
    rc = fx.run(omit=("--register",))
    return one_line(fx, rc, "--register FILE is required")


@case("D16-no-repo-outside-a-git-repository-exit2")
def _(fx):
    outside = os.path.join(fx.dir, "not-a-repo")
    os.makedirs(outside)
    fx.mkreg()
    rc = fx.run(omit=("--repo",), cwd=outside, env={"GIT_CEILING_DIRECTORIES": fx.dir})
    return one_line(fx, rc, "not inside a git repository")


@case("D17-no-line-and-no-git-config-exit2")
def _(fx):
    fx.mkreg()
    rc = fx.run(omit=("--line",))
    return one_line(fx, rc, "set --line or git config elspeth.integrationBranch")


@case("D18-line-from-git-config")
def _(fx):
    fx.g("config", "elspeth.integrationBranch", LINE)
    fx.mkreg()
    rc = fx.run(omit=("--line",))
    return rc == 0 and f"- line {LINE} = " in fx.report(), f"rc={rc} {fx.report()[:200]!r}"


@case("D19-repo-derived-from-a-linked-worktree")
def _(fx):
    linked = os.path.join(fx.dir, "linked")
    fx.g("worktree", "add", "-q", "--detach", linked, LINE)
    fx.mkreg()
    rc = fx.run(omit=("--repo",), cwd=linked)
    return rc == 0, f"rc={rc} {fx.err.strip()[:200]!r}"


# ================================================================ landed = an ancestor off the line's first-parent
# chain, or recorded LANDED; bare ancestry is not a landing (D00d and D05 above are the on-chain negatives)
def _merge_into_line(fx, branch):
    """branch gets one commit of its own, then lands on the line through a merge commit (off the first-parent chain)."""
    fx.g("checkout", "-q", "-b", branch, LINE)
    fx.c(branch)
    fx.g("checkout", "-q", LINE)
    fx.g("merge", "-q", "--no-ff", "-m", f"land {branch}", branch)
    fx.g("checkout", "-q", "main")


@case("D20-superseded-and-backup-merged-into-the-line-are-delete-candidates")
def _(fx):
    _merge_into_line(fx, "sup2")
    _merge_into_line(fx, "bak2")
    rows = f"| sup2 | {fx.sha('sup2')} | SUPERSEDED | WP-TWO | builder-2 | delete | — |\n| bak2 | {fx.sha('bak2')} | BACKUP | WP-TWO | builder-2 | keep | — |\n"
    fx.mkreg(lambda t: t.replace("| gone |", rows + "| gone |", 1))
    rc = fx.run()
    ok = rc == 0 and fx.has("I", "`sup2` (SUPERSEDED) is landed: a delete candidate") and fx.has("I", "`bak2` (BACKUP) is landed")
    return ok, f"rc={rc} I={fx.sec('I')}"


@case("D21-orphan-row-merged-into-the-line-is-drift")
def _(fx):
    _merge_into_line(fx, "orph2")
    row = f"| orph2 | {fx.sha('orph2')} | 0 | ORPHAN: check | lead-x |\n"
    anchor = "| 0 | LANDED: delete | lead-x |\n"
    fx.mkreg(lambda t: t.replace(anchor, anchor + row, 1))
    rc = fx.run()
    return rc == 1 and fx.has("D", "`orph2` is landed (an ancestor of"), f"rc={rc} D={fx.sec('D')}"


@case("D22-backup-at-a-line-commit-is-not-a-delete-candidate")
def _(fx):
    fx.g("branch", "bak", LINE)  # a restore point taken at the line's tip: on its first-parent chain
    fx.mkreg(lambda t: t.replace("| gone |", f"| bak | {fx.sha('bak')} | BACKUP | WP-TWO | builder-2 | keep | — |\n| gone |", 1))
    rc = fx.run()
    return rc == 0 and not fx.has("I", "`bak`"), f"rc={rc} I={fx.sec('I')}"


@case("D23-flag-with-no-value-or-an-empty-value-exit2")
def _(fx):
    # each flag in two forms: last on the line with no value, and given ""; both are usage (2), never drift (1)
    fx.mkreg()
    full = {"--repo": fx.repo, "--register": fx.reg, "--line": LINE}
    bad = []
    for flag in full:
        rest = [x for k, v in full.items() if k != flag for x in (k, v)]
        for form, tail in (("no value", [flag]), ("empty value", [flag, ""])):
            r = subprocess.run(["bash", fx.tool, *rest, *tail], capture_output=True, text=True, cwd=fx.dir, env=ENV)
            fx.out, fx.err = r.stdout, r.stderr
            saw(r.stdout + r.stderr)
            ok, why = one_line(fx, r.returncode, flag, "needs a non-empty value")
            if not ok:
                bad.append(f"{flag} {form}: {why}")
    return not bad, "; ".join(bad) or "all six refused with exit 2"


@case("D24-help-exits0-with-the-usage-line-on-stdout")
def _(fx):
    r = subprocess.run(["bash", fx.tool, "--help"], capture_output=True, text=True, cwd=fx.dir, env=ENV)
    fx.out, fx.err = r.stdout, r.stderr
    ok = r.returncode == 0 and r.stdout.startswith("usage: branch-drift.sh --register FILE")
    return ok, f"rc={r.returncode} stdout={r.stdout.strip()[:120]!r}"


@case("D25-dirty-detached-with-known-line-is-silent")
def _(fx):
    fx.detached("wt-x", dirty=True)
    fx.mkreg(lambda t: t + "Known: wt-x DETACHED, retained for later\n")
    rc = fx.run()
    g = fx.sec("G")
    return rc == 0 and g == ["- none"], f"rc={rc} G={g}"


@case("D26-dirty-detached-without-known-line-is-drift")
def _(fx):
    path = fx.detached("wt-x", dirty=True)
    write(os.path.join(path, "f"), "modified\n")
    fx.mkreg()
    rc = fx.run()
    g = fx.sec("G")
    expected = f"- `wt-x`: detached at {fx.sha(LINE)}, 2 uncommitted path(s), worktree {path}; no §6 Known: line"
    return rc == 1 and g == [expected], f"rc={rc} G={g}"


@case("D27-clean-detached-without-known-line-is-silent")
def _(fx):
    fx.detached("wt-x")
    fx.mkreg()
    rc = fx.run()
    g = fx.sec("G")
    return rc == 0 and g == ["- none"], f"rc={rc} G={g}"


@case("D28-dirty-detached-name-in-register-prose-is-drift")
def _(fx):
    fx.detached("wt-x", dirty=True)
    fx.mkreg(lambda t: t.replace("| HOLDING |", "| HOLDING (see wt-x) |", 1))
    rc = fx.run()
    return rc == 1 and fx.has("G", "`wt-x`:"), f"rc={rc} G={fx.sec('G')}"


@case("D29-malformed-known-line-exit3-names-line")
def _(fx):
    entry = "Known: something-not-matching"
    fx.mkreg(lambda t: t + entry + "\n")
    line = read(fx.reg).splitlines().index(entry) + 1
    rc = fx.run()
    p = fx.sec("P")
    expected = f'- line {line} (§6): a Known: line not of the form "Known: <worktree> DETACHED …": {entry!r}'
    return rc == 3 and p == [expected], f"rc={rc} P={p}"


@case("D30-missing-section6-exit3-names-section")
def _(fx):
    path = fx.detached("wt-x")
    shutil.rmtree(path)
    fx.mkreg(lambda t: t.partition("## 6.")[0])
    rc = fx.run()
    p = fx.sec("P")
    return rc == 3 and p == ['- §6: no "## 6." section found (sections renumbered or removed?)'], f"rc={rc} P={p}"


@case("D31-removed-detached-worktree-exit1-reports-prune")
def _(fx):
    path = fx.detached("wt-x")
    fx.mkreg(lambda t: t + "Known: wt-x DETACHED\n")
    before_rc = fx.run()
    before = {letter: fx.sec(letter) for letter in "ABCDEFMI"}
    shutil.rmtree(path)
    rc = fx.run()
    after = {letter: fx.sec(letter) for letter in before}
    p, g = fx.sec("P"), fx.sec("G")
    expected = (
        f"- `wt-x`: detached worktree registered at {path}, but its directory is gone; "
        f"prune the registration with scripts/worktree-cleanup.sh --path {path} (dry run, then --execute) or git worktree prune"
    )
    changed = [letter for letter in before if before[letter] != after[letter]]
    ok = before_rc == 0 and all(before.values()) and rc == 1 and not changed and p == ["- none"] and g == [expected]
    return ok, f"before_rc={before_rc} rc={rc} changed_sections={changed} P={p} G={g}"


@case("D32-known-line-without-a-worktree-is-silent")
def _(fx):
    fx.mkreg(lambda t: t + "Known: wt-x DETACHED retained for later\n")
    rc = fx.run()
    p, g = fx.sec("P"), fx.sec("G")
    return rc == 0 and p == g == ["- none"], f"rc={rc} P={p} G={g}"


@case("D33-known-name-prefix-does-not-cover-dirty-detached-worktree")
def _(fx):
    fx.detached("wt-ab", dirty=True)
    fx.mkreg(lambda t: t + "Known: wt-a DETACHED\n")
    rc = fx.run()
    return rc == 1 and fx.has("G", "`wt-ab`:"), f"rc={rc} G={fx.sec('G')}"


@case("D34-dirty-detached-main-checkout-is-silent")
def _(fx):
    fx.g("checkout", "-q", "--detach", LINE)
    write(os.path.join(fx.repo, "untracked.txt"), "uncommitted\n")
    fx.mkreg()
    rc = fx.run()
    g = fx.sec("G")
    return rc == 0 and g == ["- none"], f"rc={rc} G={g}"


@case("D35-untracked-file-counts-with-status-config-disabled")
def _(fx):
    fx.g("config", "status.showUntrackedFiles", "no")
    path = fx.detached("wt-x", dirty=True)
    fx.mkreg()
    rc = fx.run()
    g = fx.sec("G")
    expected = f"- `wt-x`: detached at {fx.sha(LINE)}, 1 uncommitted path(s), worktree {path}; no §6 Known: line"
    return rc == 1 and g == [expected], f"rc={rc} G={g}"


@case("D36-known-line-under-unnumbered-heading-does-not-cover-worktree")
def _(fx):
    fx.detached("wt-x", dirty=True)
    fx.mkreg(lambda t: t + "## Appendix\n\nKnown: wt-x DETACHED\n")
    rc = fx.run()
    return rc == 1 and fx.has("G", "`wt-x`:"), f"rc={rc} G={fx.sec('G')}"


@case("D37-known-line-under-later-numbered-heading-does-not-cover-worktree")
def _(fx):
    fx.detached("wt-x", dirty=True)
    fx.mkreg(lambda t: t + "## 7. Notes\n\nKnown: wt-x DETACHED\n")
    rc = fx.run()
    return rc == 1 and fx.has("G", "`wt-x`:"), f"rc={rc} G={fx.sec('G')}"


@case("D38-dirty-worktree-on-registered-branch-is-silent")
def _(fx):
    path = os.path.join(fx.dir, "wt-x")
    fx.g("worktree", "add", "-q", path, "hold")
    write(os.path.join(path, "f"), "modified\n")
    fx.mkreg()
    rc = fx.run()
    a, e, g = fx.sec("A"), fx.sec("E"), fx.sec("G")
    return rc == 0 and a == e == g == ["- none"], f"rc={rc} A={a} E={e} G={g}"


@case("D39-known-line-without-detached-terminator-exit3-names-line")
def _(fx):
    entry = "Known: wt-x DETACHEDx"
    fx.mkreg(lambda t: t + entry + "\n")
    line = read(fx.reg).splitlines().index(entry) + 1
    rc = fx.run()
    p = fx.sec("P")
    return rc == 3 and fx.has("P", f"line {line} (§6):") and fx.has("P", repr(entry)), f"rc={rc} P={p}"


@case("D40-known-line-with-invalid-name-exit3-names-line")
def _(fx):
    entry = "Known: -bad DETACHED"
    fx.mkreg(lambda t: t + entry + "\n")
    line = read(fx.reg).splitlines().index(entry) + 1
    rc = fx.run()
    p = fx.sec("P")
    return rc == 3 and fx.has("P", f"line {line} (§6):") and fx.has("P", repr(entry)), f"rc={rc} P={p}"


@case("D41-shared-detached-name-reports-both-dirty-worktrees")
def _(fx):
    paths = []
    for parent in ("left", "right"):
        os.makedirs(os.path.join(fx.dir, parent))
        paths.append(fx.detached(os.path.join(parent, "wt-x"), dirty=True))
    fx.mkreg(lambda t: t + "Known: wt-x DETACHED\n")
    rc = fx.run()
    g = fx.sec("G")
    head = fx.sha(LINE)
    expected = [
        f"- `wt-x`: detached at {head}, 1 uncommitted path(s), worktree {path}; "
        "2 detached worktrees share this name, so a §6 Known: line cannot identify it"
        for path in paths
    ]
    return rc == 1 and sorted(g) == sorted(expected), f"rc={rc} G={g}"


@case("D42-present-detached-worktree-status-failure-exit3-names-path")
def _(fx):
    path = fx.detached("wt-x")
    write(os.path.join(path, ".git"), "gitdir: /nonexistent\n")
    fx.mkreg()
    rc = fx.run()
    p, g = fx.sec("P"), fx.sec("G")
    ok = rc == 3 and fx.has("P", f"detached worktree {path}: git status failed (exit ") and g == ["- none"]
    return ok, f"rc={rc} P={p} G={g}"


@case("D43-corrupt-register-exits3-with-removed-worktree-in-g")
def _(fx):
    path = fx.detached("wt-x")
    shutil.rmtree(path)
    row = "| broken | invalid |"
    fx.mkreg(lambda t: t.replace("## 3.", f"{row}\n\n## 3.", 1))
    line = read(fx.reg).splitlines().index(row) + 1
    rc = fx.run()
    p, g = fx.sec("P"), fx.sec("G")
    ok = rc == 3 and p == [f"- line {line} (§2): 2 cells under a 7-column header: broken"]
    ok = ok and fx.has("G", f"detached worktree registered at {path}, but its directory is gone")
    return ok, f"rc={rc} P={p} G={g}"


def check_w(fx, expected, **kwargs):
    rc = fx.run(**kwargs)
    w = fx.sec("W")
    return rc == int(bool(expected)) and w == (expected or ["- none"]), f"rc={rc} W={w}"


@case("D50-clean-attached-and-detached")
def _(fx):
    fx.mkreg()
    fx.g("worktree", "add", "-q", os.path.join(fx.dir, "attached"), "hold")
    fx.detached("wt")
    return check_w(fx, [])


@case("D51-no-row")
def _(fx):
    fx.mkreg()
    path = fx.detached("wt")
    fx.mkwtreg(lambda t: t.partition("| wt |")[0])
    return check_w(fx, [f"- `wt`: worktree {path} has no WORKTREE-REGISTER row"])


@case("D52-no-tree")
def _(fx):
    fx.mkreg()
    fx.mkwtreg(lambda t: t + "| ghost | gone | - | hold | - |\n")
    return check_w(fx, [f"- line 5: `ghost` path {fx.repo}/gone is not a linked worktree"])


@case("D53-clean-detached-moved")
def _(fx):
    fx.mkreg()
    path = fx.detached("wt")
    fx.mkwtreg()
    fx.g("-C", path, "checkout", "--detach", "fly")
    return check_w(fx, [f"- line 5: `wt` recorded {fx.sha(LINE)}, now {fx.sha('fly')}"])


@case("D53b-detached-move-leaves-commit")
def _(fx):
    fx.mkreg()
    path = fx.detached("wt")
    fx.g("-C", path, "commit", "--allow-empty", "-qm", "detached")
    old = fx.g("-C", path, "rev-parse", "HEAD")[:10]
    fx.mkwtreg()
    fx.g("-C", path, "checkout", "--detach", LINE)
    return check_w(
        fx,
        [
            f"- line 5: `wt` recorded {old}, now {fx.sha(LINE)}; old HEAD {old} now holds 1 commit(s) "
            "on no branch, remote or tag (reflog only)",
            "- line 5: `wt`: stale HOLDS note (1 recorded, now 0)",
        ],
    )


@case("D54b-accurate-holds-zero-note-is-silent")
def _(fx):
    # a detached tree whose note says HOLDS 0 and which holds nothing: accurate, not stale
    fx.mkreg()
    fx.detached("wt")
    fx.mkwtreg(lambda t: t.replace("| DETACHED | - |", "| DETACHED | HOLDS 0 commit(s) on no ref |"))
    return check_w(fx, [])


@case("D53d-detached-tree-that-committed-on-still-holds-its-old-head")
def _(fx):
    # the tree commits on from its recorded HEAD: the old commit is still held by the tree, so it is not reflog-only
    fx.mkreg()
    path = fx.detached("wt")
    fx.g("-C", path, "commit", "--allow-empty", "-qm", "detached one")
    old = fx.g("-C", path, "rev-parse", "HEAD")[:10]
    fx.mkwtreg()
    fx.g("-C", path, "commit", "--allow-empty", "-qm", "detached two")
    new = fx.g("-C", path, "rev-parse", "HEAD")[:10]
    return check_w(
        fx,
        [
            f"- line 5: `wt` recorded {old}, now {new}",
            "- line 5: `wt`: 2 commit(s) on no ref, note says HOLDS 1 commits",
        ],
    )


@case("D53c-old-head-not-found")
def _(fx):
    fx.mkreg()
    fx.detached("wt")
    old = "0" * 40
    now = fx.sha(LINE)
    fx.mkwtreg(lambda t: t.replace(now, old))
    return check_w(fx, [f"- line 5: `wt` recorded {old}, now {now}; old HEAD {old} not found"])


@case("D54-unreferenced-commit")
def _(fx):
    fx.mkreg()
    path = fx.detached("wt")
    fx.g("-C", path, "commit", "--allow-empty", "-qm", "detached")
    entry = "- line 5: `wt`: 1 commit(s) on no ref"
    for note, expected in (
        ("-", [entry]),
        ("HOLDS 1 commit", []),
        ("HOLDS 2 commits", [entry + ", note says HOLDS 2 commits"]),
    ):
        fx.mkwtreg(lambda t, note=note: t.replace("HOLDS 1 commit(s)", note))
        ok, why = check_w(fx, expected)
        if not ok:
            return False, f"{note}: {why}"
    return True, "absent, matching and mismatched notes checked"


@case("D55-export-ignored")
def _(fx):
    fx.mkreg()
    fx.mkwtreg(lambda t: t + "| export:x | missing | - | EXPORT (git-free) | - |\n")
    return check_w(fx, [])


@case("D56-missing-worktree-register")
def _(fx):
    fx.mkreg()
    fx.auto_wtreg = False
    rc = fx.run()
    return rc == 3 and fx.has("P", "WORKTREE-REGISTER.md is missing"), f"rc={rc} P={fx.sec('P')}"


@case("D57-missing-path-column")
def _(fx):
    fx.mkreg()
    fx.mkwtreg(lambda t: t.replace("Path", "Location"))
    rc = fx.run()
    return rc == 3 and fx.has("P", "missing column(s) Path"), f"rc={rc} P={fx.sec('P')}"


@case("D58-home-path")
def _(fx):
    fx.mkreg()
    path = fx.detached("wt")
    fx.mkwtreg(lambda t: t.replace(path, "~/wt"))
    return check_w(fx, [], env={"HOME": fx.dir})


@case("D59-stale-holds")
def _(fx):
    fx.mkreg()
    fx.detached("wt")
    fx.mkwtreg(lambda t: t.replace("DETACHED | -", "(Detached) clean | HOLDS 1 commit"))
    return check_w(fx, ["- line 5: `wt`: stale HOLDS note (1 recorded, now 0)"])


@case("D60-owner-missing-on-flying-row")
def _(fx):
    fx.mkreg(lambda t: t.replace("| builder-1 |", "| - |", 1))
    line = next(i for i, row in enumerate(read(fx.reg).splitlines(), 1) if row.startswith("| fly |"))
    rc = fx.run()
    o = fx.sec("O")
    return rc == 1 and o == [f"- line {line}: `fly` (FLYING) has no owner"], f"rc={rc} O={o}"


@case("D61-owner-missing-on-deleted-row")
def _(fx):
    fx.mkreg()  # gone is DELETED with Owner — and has no branch
    rc = fx.run()
    o = fx.sec("O")
    return rc == 0 and o == ["- none"], f"rc={rc} O={o}"


@case("D62-no-owner-column")
def _(fx):
    fx.mkreg(lambda t: t.replace("| Owner |", "| Contact |", 1))
    rc = fx.run()
    ok = rc == 3 and fx.has("P", "(§2): the table header has no 'Owner' column")
    return ok, f"rc={rc} P={fx.sec('P')}"


def keep_row(fx):
    row = f"| refs/lane-x/keep | {fx.sha(LINE)} | KEPT | WP-TWO | builder-2 | keep | — |\n"
    fx.mkreg(lambda t: t.replace("| gone |", row + "| gone |", 1))
    return read(fx.reg).splitlines().index(row.strip()) + 1


@case("D63-full-ref-row-present")
def _(fx):
    fx.g("update-ref", "refs/lane-x/keep", LINE)
    keep_row(fx)
    rc = fx.run()
    sections = {letter: fx.sec(letter) for letter in "ABCD"}
    return rc == 0 and all(v == ["- none"] for v in sections.values()), f"rc={rc} sections={sections}"


@case("D64-full-ref-row-moved")
def _(fx):
    fx.g("update-ref", "refs/lane-x/keep", LINE)
    line = keep_row(fx)
    fx.g("update-ref", "refs/lane-x/keep", "fly")
    rc = fx.run()
    c = fx.sec("C")
    expected = f"- line {line}: `refs/lane-x/keep` recorded {fx.sha(LINE)}, now {fx.sha('fly')} (KEPT)"
    return rc == 1 and c == [expected], f"rc={rc} C={c}"


@case("D65-full-ref-row-missing")
def _(fx):
    line = keep_row(fx)
    rc = fx.run()
    b = fx.sec("B")
    expected = f"- line {line}: `refs/lane-x/keep` has a row (KEPT) but no such ref"
    return rc == 1 and b == [expected], f"rc={rc} B={b}"


@case("D66-origin-unnamed-info")
def _(fx):
    fx.g("update-ref", "refs/remotes/origin/x", LINE)
    fx.g("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/x")
    fx.mkreg(lambda t: t.replace("| x |", "| review |"))  # remove standalone x in Next actions
    rc = fx.run()
    info = fx.sec("I")
    if rc != 0 or info != ["- origin branches the register never names (1): x"]:
        return False, f"rc={rc} I={info}"
    write(fx.reg, read(fx.reg) + "Also tracked: x.\n")
    rc = fx.run()
    return rc == 0 and fx.sec("I") == ["- none"], f"named rc={rc} I={fx.sec('I')}"


@case("D67-other-ref-info")
def _(fx):
    fx.g("checkout", "-q", "--detach", LINE)
    fx.c("held by lane-y")
    fx.g("update-ref", "refs/lane-y/tmp", "HEAD")
    fx.g("checkout", "-q", "main")
    fx.g("update-ref", "refs/codex/a", LINE)
    fx.mkreg()
    rc = fx.run()
    info = fx.sec("I")
    expected = [
        "- ref `refs/lane-y/tmp` holds 1 commit(s) on no branch, remote or tag (not registered)",
        "- 1 other ref(s) outside refs/heads hold nothing off branches, remotes or tags (refs/codex 1)",
    ]
    return rc == 0 and info == expected, f"rc={rc} I={info}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--drift")
    ap.add_argument("--work")
    ap.add_argument("--only", default=None)
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        for name, _fn in CASES:
            print(name)
        return 0
    if not (a.drift and a.work):
        ap.error("--drift and --work are required unless --list")
    work = os.path.abspath(a.work)
    tool = os.path.abspath(a.drift)
    results = []
    for name, fn in CASES:
        if a.only and a.only != name:
            continue
        fx = None
        CRASHED.clear()
        try:
            fx = Fx(work, name, tool)
            ok, why = fn(fx)
        except Exception as e:
            ok, why = False, f"harness error {e!r}"
        results.append((name, ok))
        print(f"{'PASS' if ok else 'FAIL'} {name}: {why}")
        if not ok and CRASHED:
            print(f"   tool crashed: {CRASHED} in the whole output of this case's runs")
        if not ok and fx is not None:
            print("   output:", (fx.out + fx.err)[-600:].replace("\n", "\n   "))
    fails = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(fails)}/{len(results)} PASS" + (f"; FAIL: {', '.join(fails)}" if fails else ""))
    return 1 if fails or not results else 0


if __name__ == "__main__":
    sys.exit(main())
