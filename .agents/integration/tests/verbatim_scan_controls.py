#!/usr/bin/env python3
"""Controls for verbatim_scan.py. Each case builds a Git repository and log under --work.
  verbatim_scan_controls.py --verbatim-scan PATH --work DIR [--only CASE]
  verbatim_scan_controls.py --list
Exit 0 only when every case run passes.
"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

CASES = []
TOOL_CRASH = ("Traceback (most recent call last)", "SyntaxError", "IndentationError", "tool error")
FIRST = "seven amber lanterns drift slowly beside twelve silver boats near cedar island"
SECOND = "bright copper bells ring above rolling hills while red kites circle westward"
LEFT, RIGHT = " ".join(FIRST.split()[:6]), " ".join(FIRST.split()[6:])
STAMP = "2026-01-18 16:23:47"
HEADER = f"## {STAMP} canarysummary"
LOG = f"{HEADER}\n\n> {FIRST}\n"
FILE = f"canarypreface\n{FIRST}\n"
AUTHOR = "2026-03-02T00:15:00+1100"


def case(name):
    def decorate(fn):
        CASES.append((name, fn))
        return fn

    return decorate


def hit(line=2, count=12, log=3, header=1, date=STAMP, changed=AUTHOR[:10], path="note.md", tier="FAIL"):
    return (
        f"{tier} {path}:{line}: {count} words match the quote log at line {log}, entry header at line {header} "
        f"(file line last changed {changed}; log entry dated {date}; information only)\n"
    )


class Mismatch(Exception):
    """A wrong verdict, distinct from a broken control or tool crash."""


class Fixture:
    def __init__(self, work, name, tool):
        self.dir = work / name
        self.repo = self.dir / "repo"
        self.repo.mkdir(parents=True)
        self.log = self.dir / "log.md"
        self.log.write_text(LOG, encoding="utf-8")
        self.exclude = self.dir / "exclude"
        self.tool = tool
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_AUTHOR_NAME="Writer",
            GIT_AUTHOR_EMAIL="writer@example.invalid",
            GIT_COMMITTER_NAME="Editor",
            GIT_COMMITTER_EMAIL="editor@example.invalid",
            GIT_COMMITTER_DATE="2026-04-01T12:00:00+0000",
        )
        self.git("init", "-q", "-b", "main")

    def git(self, *args, date=AUTHOR):
        result = subprocess.run(
            ["git", *args],
            cwd=self.repo,
            env=dict(self.env, GIT_AUTHOR_DATE=date),
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return result.stdout.strip()

    def commit(self, text=FILE, date=AUTHOR, path="note.md"):
        data = text if isinstance(text, bytes) else text.encode()
        (self.repo / path).write_bytes(data)
        self.git("add", "--", path)
        self.git("commit", "-qm", "fixture", date=date)

    def check(self, code, *args, output="", summary=(), cwd=None):
        cmd = [sys.executable, "-I", "-B", self.tool, "--log", self.log]
        if cwd is None:
            cmd.extend(["--repo", self.repo])
        result = subprocess.run(
            [*cmd, *args],
            cwd=cwd or self.dir,
            env=self.env,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        combined = result.stdout + result.stderr
        if result.returncode < 0 or any(marker in combined for marker in TOOL_CRASH):
            raise Mismatch(f"tool crashed: exit {result.returncode}, {combined[-300:]!r}")
        if result.returncode != code or result.stdout != output:
            raise Mismatch(f"expected exit {code} and {output!r}, got {result.returncode} and {combined[-400:]!r}")
        if code != 2:
            expected = (
                *summary,
                f"{len(output.splitlines())} runs found",
                f"{output.count('FAIL ')} FAIL",
                f"{output.count('WARN ')} WARN",
            )
            if len(result.stderr.splitlines()) != 1 or any(item not in result.stderr for item in expected):
                raise Mismatch(f"expected one summary with {expected!r}, got {result.stderr!r}")
        elif "runs found" in result.stderr:
            raise Mismatch("failure printed a scan summary")
        return combined


@case("VS01-planted-quote")
def _(fx):
    fx.commit()
    fx.check(1, output=hit(), summary=("1 files scanned", "1 quote lines read", "warn-words=7", "fail-words=10"))
    return "one 12-word run at note.md line 2 from log line 3"


@case("VS02-short-overlaps")
def _(fx):
    fx.commit("seven amber lanterns drift slowly under a bridge past silver boats near cedar island")
    fx.check(0)
    return "two five-word overlaps stayed below the threshold"


@case("VS03-header-is-not-a-quote")
def _(fx):
    fx.commit()
    fx.log.write_text(f"## {FIRST}\n> other words\n", encoding="utf-8")
    fx.check(0)
    return "header text ignored"


@case("VS04-wrapped-file")
def _(fx):
    fx.commit(f"prefix\n{LEFT}\n\n{RIGHT}\n")
    fx.check(1, output=hit())
    return "one run starts before the file line breaks"


@case("VS05-wrapped-log")
def _(fx):
    fx.commit()
    fx.log.write_text(f"{HEADER}\n\n> {LEFT}\n> {RIGHT}", encoding="utf-8")
    fx.check(1, output=hit(), summary=("2 quote lines read",))
    for boundary in ("", "  ", "## Next entry"):
        fx.log.write_text(f"{HEADER}\n> {LEFT}\n{boundary}\n> {RIGHT}\n", encoding="utf-8")
        fx.check(0)
    return "consecutive quote lines joined, blank lines and headers ended the block"


@case("VS05b-other-body-lines")
def _(fx):
    fx.commit()
    fx.log.write_text(f'## Earlier\nplain text\n{HEADER}\n\n- 2026-01-01, someone: "{FIRST}"\n', encoding="utf-8")
    fx.check(1, output=hit(log=5, header=3))
    return "a list item matched under the nearest header"


@case("VS06-normalisation")
def _(fx):
    fx.commit("A SAILOR'S compass won't turn until 7 small gears click twice tonight!")
    fx.log.write_text(f"{HEADER}\n> a sailor\u2019s compass\u2014won\u2018t turn, until 7 small gears...click twice tonight")
    fx.check(1, output=hit(line=1, log=2))
    return "case, punctuation, digits and both curly apostrophes matched"


@case("VS07-tiers")
def _(fx):
    for count, tier in ((10, "FAIL"), (9, "WARN"), (7, "WARN")):
        fx.commit(" ".join(FIRST.split()[:count]))
        fx.check(int(tier == "FAIL"), output=hit(line=1, count=count, tier=tier))
        if count == 9:
            fx.check(1, "--fail-words", "9", output=hit(line=1, count=9), summary=("fail-words=9",))
    fx.commit(LEFT)
    fx.check(0)
    fx.check(0, "--warn-words", "5", output=hit(line=1, count=6, tier="WARN"), summary=("warn-words=5",))
    fx.check(1, "--warn-words", "6", "--fail-words", "6", output=hit(line=1, count=6))
    fx.check(2, "--warn-words", "4")
    fx.check(2, "--warn-words", "11")
    fx.commit(f"{FIRST}\ngap\n{' '.join(FIRST.split()[:7])}")
    fx.check(1, output=hit(line=1) + hit(line=3, count=7, tier="WARN"))
    return "6, 7, 9 and 10 words, custom and invalid thresholds, and mixed tiers"


@case("VS08-revision")
def _(fx):
    fx.commit("short original\nsecond line\n")
    (fx.repo / "note.md").write_text(FILE)
    fx.check(0)
    fx.git("checkout", "-qb", "other")
    fx.commit()
    fx.git("checkout", "-q", "main")
    fx.check(1, "--rev", "other", output=hit())
    return "working edit ignored and the other branch scanned"


@case("VS09-merge-windows")
def _(fx):
    fx.commit(f"{FIRST}\nbreak\n{SECOND}")
    fx.log.write_text(f"{LOG}\n> {SECOND}\n")
    fx.check(1, output=hit(line=1) + hit(line=3, log=5))
    fx.commit(f"{FIRST} {SECOND}")
    fx.log.write_text(f"{LOG}> {SECOND}\n")
    fx.check(1, output=hit(line=1, count=24))
    return "two separated runs and one merged 24-word run"


@case("VS10-fail-closed")
def _(fx):
    fx.commit()
    fx.check(2, "--rev", "no-such-branch")
    fx.log.write_text(f"\n{HEADER}\n  \n")
    fx.check(2)
    fx.log.unlink()
    fx.check(2)
    return "bad revision, empty and missing log all exited 2 with no stdout"


@case("VS11-no-leak")
def _(fx):
    fx.commit()
    combined = fx.check(1, output=hit()).lower()
    if any(word in combined for word in [*FIRST.split(), "canarysummary", "canarypreface"]):
        raise Mismatch("fixture text leaked")
    return "neither stream disclosed any planted word"


@case("VS12-binary")
def _(fx):
    fx.commit(FILE.encode() + b"\0")
    fx.check(0, summary=("0 files scanned", "1 binary skipped"))
    return "binary skipped despite the matching text"


@case("VS13-informational-dates")
def _(fx):
    fx.commit()
    fx.check(1, output=hit())
    # Blame must distinguish lines from two commits even though their author dates run backwards.
    fx.commit(f"{FILE}gap\n{SECOND}", date="2025-12-31T23:45:00-0700")
    fx.log.write_text(f"{LOG}\n> {SECOND}\n")
    fx.check(1, output=hit() + hit(line=4, log=5, changed="2025-12-31"))
    return "both author-local dates reported, including one before the log entry"


def two_paths(fx):
    (fx.repo / "b.md").write_text(FILE)
    fx.git("add", "--", "b.md")
    fx.commit(path="a.md")
    fx.log.write_text(f"{LOG}\nextra line\n## 2026-02-09 11:05 later\n> {SECOND}\n")
    return hit(path="a.md", line=4, log=7, header=6, date="2026-02-09 11:05")


@case("VS14-path-exclusion")
def _(fx):
    other = two_paths(fx)
    fx.check(1, output=hit(path="a.md") + hit(path="b.md"))
    fx.exclude.write_text("# allowed\n\n 1 a.md # first entry\n")
    fx.check(1, "--exclude", fx.exclude, output=hit(path="b.md"), summary=("1 pairs", "0 * entries"))
    fx.commit(f"{FILE}gap\n{SECOND}", path="a.md")
    fx.check(1, "--exclude", fx.exclude, output=other + hit(path="b.md"))
    fx.exclude.write_text("1 a.md\n1 b.md\n6 a.md\n")
    fx.check(0, "--exclude", fx.exclude, summary=("2 entries excluded", "3 pairs", "0 * entries", "0 body lines removed"))
    return "a pair covered one entry in one path, and distinct pairs could share a path or header"


@case("VS14b-shared-window")
def _(fx):
    fx.commit(path="a.md")
    fx.log.write_text(f"{LOG}## 2026-02-09 later\n> {FIRST}\n## Repeated\n> {FIRST}\n")
    fx.exclude.write_text("1 a.md\n")
    fx.check(1, "--exclude", fx.exclude, output=hit(path="a.md", log=5, header=4, date="2026-02-09"))
    fx.exclude.write_text("1 * # copied\n4 a.md\n")
    fx.check(1, "--exclude", fx.exclude, output=hit(path="a.md", log=7, header=6, date="undated"))
    # Only the final seven words have a source outside the excluded entries.
    suffix = " ".join(FIRST.split()[-7:])
    fx.log.write_text(f"{LOG}## Second\n> {FIRST}\n## Third\n> {suffix}\n")
    fx.check(0, "--exclude", fx.exclude, output=hit(path="a.md", count=7, log=7, header=6, date="undated", tier="WARN"))
    return "the first eligible source supplied the line, header and date"


@case("VS14c-global-exclusion")
def _(fx):
    other = two_paths(fx)
    fx.exclude.write_text("1 *  # not the author's words\n")
    fx.check(0, "--exclude", fx.exclude, summary=("0 pairs", "1 * entries", "2 body lines removed"))
    fx.commit(f"{FILE}gap\n{SECOND}", path="a.md")
    fx.check(1, "--exclude", fx.exclude, output=other)
    fx.exclude.write_text("1 * # copied\n6 * # supplied\n")
    fx.check(0, "--exclude", fx.exclude, summary=("3 quote lines read", "2 * entries", "3 body lines removed"))
    return "a global exclusion covered both paths and left the second entry eligible"


@case("VS15-invalid-exclusions")
def _(fx):
    fx.commit()
    fx.check(2, "--exclude", fx.exclude)
    (fx.repo / "untracked.md").write_text(FILE)
    for value in (
        "3 note.md",
        "1",
        "1 # missing path",
        "one note.md",
        "1 note.md\n1 note.md # repeated",
        "1 untracked.md",
        "0 note.md",
        "-1 note.md",
        "999 note.md",
    ):
        fx.exclude.write_text(value)
        fx.check(2, "--exclude", fx.exclude)
    return "missing file, malformed, duplicate, untracked and non-header pairs refused"


@case("VS15b-invalid-global-exclusions")
def _(fx):
    fx.commit()
    for value in ("3 * # body", "1 *", "1 * #   ", "1 * # supplied\n1 * # again"):
        fx.exclude.write_text(value)
        fx.check(2, "--exclude", fx.exclude)
    return "global exclusions required a header, a reason and a unique pair"


@case("VS16-source-locations")
def _(fx):
    fx.commit()
    fx.log.write_text(f"{FIRST}\n\n{HEADER}\n{FIRST}\n")
    fx.check(1, output=hit(log=1, header="none", date="undated"))
    fx.log.write_text(f"## Introduction\n{FIRST}\n")
    fx.check(1, output=hit(log=2, date="undated"))
    fx.log.write_text(f"## 2026-02-01 title\n{FIRST}\n")
    fx.check(1, output=hit(log=2, date="2026-02-01"))
    return "first occurrence, absent header, undated header and date alone"


@case("VS17-tree-entries")
def _(fx):
    fx.commit(b"x" * 7999 + b"\0" + FIRST.encode())
    path = "page with spaces#2.md"
    (fx.repo / path).write_bytes(b"x" * 8000 + b"\0\n" + FIRST.encode())
    fx.git("add", "--", path)
    fx.git("update-index", "--add", "--cacheinfo", "160000", fx.git("rev-parse", "HEAD"), "nested")
    fx.git("commit", "-qm", "mixed tree")
    subdir = fx.repo / "below"
    subdir.mkdir()
    fx.check(1, cwd=subdir, output=hit(path=path), summary=("1 files scanned", "1 binary skipped", "1 non-blob skipped"))
    fx.exclude.write_text(f"1 {path} # allowed\n1 note.md\n")
    fx.check(0, "--exclude", fx.exclude)
    fx.exclude.write_text("1 nested\n")
    fx.check(2, "--exclude", fx.exclude)
    return "default root, gitlink, spaced path and the 8000-byte boundary"


@case("VS18-git-failures")
def _(fx):
    fx.commit(f"{FILE}gap\n{FIRST}\n")
    # Interpose only on the scanner's Git calls. Even plausible replies followed by a nonzero exit must fail.
    fx.env["REAL_GIT"] = shutil.which("git")
    fx.env["PATH"] = str(fx.dir) + os.pathsep + fx.env["PATH"]
    shim = fx.dir / "git"
    shim.write_text(
        r"""#!/usr/bin/env python3
import os, subprocess, sys

mode = os.environ["FAIL_AT"]
cmd = [os.environ["REAL_GIT"], *sys.argv[1:]]
if mode == sys.argv[1] and (mode != "blame" or "4,4" in cmd):
    subprocess.run(cmd, check=True)
    sys.exit(5)
if sys.argv[1] == "cat-file" and mode in ("missing", "size", "short"):
    oid = sys.stdin.buffer.readline().strip()
    reply = subprocess.check_output(cmd, input=oid + b"\n")
    if mode == "missing":
        reply = oid + b" missing\n"
    elif mode == "size":
        reply = oid + b" blob 1\nx\n"
    else:
        reply = reply[:-3]
    sys.stdout.buffer.write(reply)
    sys.exit(0)
os.execv(cmd[0], cmd)
"""
    )
    shim.chmod(0o755)
    for mode in ("missing", "size", "short", "cat-file", "ls-tree", "blame"):
        fx.env["FAIL_AT"] = mode
        fx.check(2)
    return "missing, mis-sized and truncated replies and failing Git processes all exited 2"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--verbatim-scan", type=Path)
    parser.add_argument("--work", type=Path)
    parser.add_argument("--only")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    if args.list:
        for name, _fn in CASES:
            print(name)
        return 0
    if not (args.verbatim_scan and args.work):
        parser.error("--verbatim-scan and --work are required unless --list")

    work, tool = args.work.resolve(), args.verbatim_scan.resolve()
    results = []
    for name, fn in CASES:
        if args.only and args.only != name:
            continue
        try:
            why = fn(Fixture(work, name, tool))
            ok = True
        except Mismatch as exc:
            ok, why = False, str(exc)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            ok, why = False, f"harness error {exc!r}"
        results.append(ok)
        print(f"{'PASS' if ok else 'FAIL'} {name}: {why}")
    passed = sum(results)
    print(f"{passed}/{len(results)} PASS")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
