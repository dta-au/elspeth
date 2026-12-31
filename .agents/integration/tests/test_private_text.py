"""Tracked text under .agents/integration and docs/maintainer names no private path.

It flags a user-home path, the runtime $HOME and a concrete lane or worktree folder. The placeholder forms
(.claude/lanes/<run>/, .claude/worktrees/<name>) pass. The file list is `git ls-files` (tracked and staged paths),
but what it reads is each path's working-tree copy, not the staged or committed content: a private path that is
staged and then removed from the working copy is not seen. The patterns are assembled at runtime so this file does
not match itself.

Run with: python -m pytest .agents/integration/tests -n 0"""

import os
import re
import shutil
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
SCOPE = (".agents/integration", "docs/maintainer")
_C = "." + "claude"
PATTERNS = {
    "home path": re.compile("/" + "(?:home|Users)" + "/[A-Za-z0-9._-]"),
    "lane or worktree path": re.compile(re.escape(_C) + "/" + "(?:lanes|worktrees)" + "/[A-Za-z0-9_]"),
}
RUNTIME_HOME = os.path.expanduser("~")
if RUNTIME_HOME not in ("", "/", "~"):
    PATTERNS["runtime $HOME"] = re.compile(re.escape(RUNTIME_HOME.rstrip("/")) + "(?![A-Za-z0-9._-])")


def repo_root():
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=HERE, capture_output=True, text=True, check=True)
    return r.stdout.strip()


def tracked(root):
    r = subprocess.run(["git", "ls-files", "-z", "--", *SCOPE], cwd=root, capture_output=True, text=True, check=True)
    return [p for p in r.stdout.split("\0") if p]


def scan(root, paths):
    """Every (path, line number, kind) where a pattern matches."""
    hits = []
    for rel in paths:
        with open(os.path.join(root, rel), "rb") as f:
            text = f.read().decode("utf-8", errors="replace")
        for n, line in enumerate(text.splitlines(), 1):
            hits.extend((rel, n, kind) for kind, rx in PATTERNS.items() if rx.search(line))
    return hits


def test_tracked_text_names_no_private_path():
    root = repo_root()
    paths = tracked(root)
    own = os.path.relpath(os.path.abspath(__file__), root)
    assert own in paths, f"the scope did not list this file ({own}); is it tracked or staged?"
    assert any(p.startswith("docs/maintainer/") for p in paths), "the scope listed nothing under docs/maintainer"
    hits = scan(root, paths)
    assert not hits, "private paths in tracked text:\n" + "\n".join(f"{p}:{n}: {k}" for p, n, k in hits)


def test_seeded_private_paths_turn_it_red(tmp_path):
    """The mutation control: copies of the tracked files with seeded lines go red, one hit per seed, and the
    placeholder forms stay green."""
    root = repo_root()
    paths = tracked(root)
    for rel in paths:
        os.makedirs(tmp_path / os.path.dirname(rel), exist_ok=True)
        shutil.copyfile(os.path.join(root, rel), tmp_path / rel)
    assert not scan(str(tmp_path), paths), "the unseeded copies are already red"
    seeds = {
        "home path": "/" + "home" + "/someone/work/file.txt",
        "lane or worktree path": _C + "/" + "lanes" + "/some-lane/NOTES.md",
    }
    if "runtime $HOME" in PATTERNS:
        seeds["runtime $HOME"] = RUNTIME_HOME + "/notes.txt"
    placeholders = [_C + "/lanes/<run>/STATUS.md", _C + "/worktrees/<name>", _C + "/worktrees/"]
    doc = next(p for p in paths if p.startswith("docs/maintainer/"))
    tool = next(p for p in paths if p.startswith(".agents/integration/"))
    for i, seed in enumerate(seeds.values()):
        target = (doc, tool)[i % 2]
        with open(tmp_path / target, "a") as f:
            f.write(f"\nseeded: {seed}\n")
    with open(tmp_path / doc, "a") as f:
        f.write("".join(f"\nplaceholder: {p}\n" for p in placeholders))
    kinds = sorted(k for _p, _n, k in scan(str(tmp_path), paths))
    # each seed must be found by its own kind; a seed may also match another pattern (a runtime $HOME under /home)
    expected = sorted(k for seed in seeds.values() for k, rx in PATTERNS.items() if rx.search(seed))
    assert set(seeds) <= set(kinds), f"seeded {sorted(seeds)}, found {kinds}"
    assert kinds == expected, f"seeded {sorted(seeds)}, expected {expected}, found {kinds}"
