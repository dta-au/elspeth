"""worktree-cleanup.sh filters: --branch limits every action, a filter never matches nothing silently,
an unchosen base is announced, and an empty runner-created .env does not hold a tree."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "worktree-cleanup.sh"


@pytest.fixture(autouse=True)
def isolated_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for scope in ("GLOBAL", "SYSTEM"):
        config = tmp_path / f"git-{scope.lower()}.config"
        config.write_text("", encoding="utf-8")
        monkeypatch.setenv(f"GIT_CONFIG_{scope}", str(config))


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str, text: str | None = None) -> None:
    (repo / name).write_text(text if text is not None else name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "--quiet", "-m", name)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Main checkout on `dev` (which ignores .env); landed worktrees `one` and `two`; unlanded `reimpl`;
    an unlanded branch `bare` and a landed branch `lonely`, neither with a worktree."""
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "--quiet", "--initial-branch=dev")
    for key, value in (("user.name", "Cleanup Test"), ("user.email", "c@example.invalid"), ("commit.gpgsign", "false")):
        _git(main, "config", key, value)
    _git(main, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    _commit(main, ".gitignore", ".env\n/scratch*\n")
    wts = tmp_path / "wt"
    for branch in ("one", "two", "reimpl"):
        _git(main, "worktree", "add", "--quiet", "-b", branch, str(wts / branch))
        _commit(wts / branch, f"{branch}.txt")
    _git(main, "merge", "--quiet", "--no-ff", "--no-edit", "one")
    _git(main, "merge", "--quiet", "--no-ff", "--no-edit", "two")
    _git(main, "checkout", "--quiet", "-b", "lonely")
    _commit(main, "lonely.txt")
    _git(main, "checkout", "--quiet", "dev")
    _git(main, "merge", "--quiet", "--no-ff", "--no-edit", "lonely")
    _git(main, "checkout", "--quiet", "-b", "bare")
    _commit(main, "bare.txt")
    _git(main, "checkout", "--quiet", "dev")
    return main


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(SCRIPT), *args], cwd=repo, capture_output=True, text=True, check=False, timeout=120)


def _rows(output: str) -> dict[str, str]:
    rows = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] in {
            "MAIN",
            "MISSING",
            "REMOVABLE",
            "SUPERSEDED",
            "UNMERGED",
            "DIRTY",
            "IGNORED",
            "IN-USE",
            "PROTECTED",
        }:
            rows[parts[3]] = parts[0]
    return rows


def _branches(repo: Path) -> set[str]:
    return set(_git(repo, "branch", "--format=%(refname:short)").split())


def _verdicts(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "superseded.tsv"
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


# --- branch deletion -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("with_verdicts", [False, True], ids=["no-verdicts", "superseded"])
def test_delete_branches_execute_requires_a_filter(repo: Path, tmp_path: Path, with_verdicts: bool) -> None:
    gone = tmp_path / "wt" / "gone"
    _git(repo, "worktree", "add", "--quiet", "-b", "gone", str(gone))
    shutil.rmtree(gone)
    listing = _git(repo, "worktree", "list", "--porcelain")
    branches = _branches(repo)
    args = ["--execute", "--delete-branches"]
    if with_verdicts:
        verdicts = _verdicts(tmp_path, "bare\tlead\tdropped", "reimpl\tlead\treimplemented")
        args.extend(("--superseded", str(verdicts)))

    result = _run(repo, *args)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "--branch" in result.stderr and "--path" in result.stderr
    assert "RUN " not in result.stdout
    assert (tmp_path / "wt" / "one").is_dir()
    assert (tmp_path / "wt" / "reimpl").is_dir()
    assert _branches(repo) == branches
    assert _git(repo, "worktree", "list", "--porcelain") == listing


def test_delete_branches_unfiltered_dry_run_previews_worktrees_only(repo: Path, tmp_path: Path) -> None:
    verdicts = _verdicts(tmp_path, "bare\tlead\tdropped", "reimpl\tlead\treimplemented")
    result = _run(repo, "--delete-branches", "--superseded", str(verdicts))
    assert result.returncode == 0, result.stderr
    for name in ("one", "two", "reimpl"):
        assert f"WOULD git worktree remove {tmp_path / 'wt' / name} " in result.stdout
    assert [line for line in result.stdout.splitlines() if line.startswith("NOTE  ")] == [
        "NOTE  branch deletion needs --branch or --path; add one to see and run it"
    ]
    assert "WOULD git branch -D" not in result.stdout


# --- --branch ---------------------------------------------------------------------------------------------------


def test_branch_filter_deletes_one_bare_superseded_branch_and_nothing_else(repo: Path, tmp_path: Path) -> None:
    verdicts = _verdicts(tmp_path, "bare\tlead\tdropped", "reimpl\tlead\treimplemented")
    unfiltered = _run(repo, "--superseded", str(verdicts))
    assert unfiltered.returncode == 0, unfiltered.stderr
    # control: without the filter, the same request would remove both landed worktrees and the listed one
    for name in ("one", "two", "reimpl"):
        assert f"WOULD git worktree remove {tmp_path / 'wt' / name} " in unfiltered.stdout

    done = _run(repo, "--superseded", str(verdicts), "--delete-branches", "--branch", "bare", "--execute")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "bare" not in _branches(repo)
    for name in ("one", "two", "reimpl"):
        assert (tmp_path / "wt" / name).is_dir(), f"unnamed worktree {name} was left alone"
        assert name in _branches(repo)
    assert "git worktree remove" not in done.stdout
    assert "filter        : --branch bare" in done.stdout


def test_branch_filter_limits_worktree_removal(repo: Path, tmp_path: Path) -> None:
    branches = _branches(repo)
    done = _run(repo, "--branch", "one", "--delete-branches", "--execute")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (tmp_path / "wt" / "one").exists()
    assert (tmp_path / "wt" / "two").is_dir(), "an unnamed REMOVABLE worktree is left alone"
    assert _branches(repo) == branches - {"one"}
    assert set(_rows(done.stdout)) == {"one"}


def test_branch_filter_is_repeatable(repo: Path, tmp_path: Path) -> None:
    verdicts = _verdicts(tmp_path, "reimpl\tlead\treimplemented")
    done = _run(repo, "--superseded", str(verdicts), "--branch", "one", "--branch", "two", "--delete-branches", "--execute")
    assert done.returncode == 0, done.stdout + done.stderr
    assert set(_rows(done.stdout)) == {"one", "two"}
    assert not (tmp_path / "wt" / "one").exists() and not (tmp_path / "wt" / "two").exists()
    assert (tmp_path / "wt" / "reimpl").is_dir(), "a listed but unnamed SUPERSEDED worktree is left alone"
    assert {"reimpl", "bare"} <= _branches(repo) and not {"one", "two"} & _branches(repo)


def test_filtered_rerun_after_success_refuses(repo: Path) -> None:
    assert _run(repo, "--branch", "one", "--delete-branches", "--execute").returncode == 0
    again = _run(repo, "--branch", "one", "--delete-branches", "--execute")
    assert again.returncode == 2, "a filter that now matches nothing is refused, not read as nothing to do"
    assert "no local branch one" in again.stderr


def test_branch_filter_leaves_unnamed_missing_registrations(repo: Path, tmp_path: Path) -> None:
    # both directories gone: the named one is dropped, the unnamed one must survive (a repo-wide prune would take it)
    shutil.rmtree(tmp_path / "wt" / "one")
    shutil.rmtree(tmp_path / "wt" / "two")
    done = _run(repo, "--branch", "one", "--execute")
    assert done.returncode == 0, done.stdout + done.stderr
    assert _rows(done.stdout) == {"one": "MISSING"}
    listing = _git(repo, "worktree", "list", "--porcelain")
    assert str(tmp_path / "wt" / "one") not in listing
    assert str(tmp_path / "wt" / "two") in listing, "an unnamed MISSING registration is left alone"


def test_branch_filter_skips_unnamed_superseded_branches(repo: Path, tmp_path: Path) -> None:
    verdicts = _verdicts(tmp_path, "bare\tlead\tdropped")
    done = _run(repo, "--superseded", str(verdicts), "--delete-branches", "--branch", "one", "--execute")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "SKIP  git branch -D bare   # superseded, but not named by --branch" in done.stdout
    assert "bare" in _branches(repo)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--branch", "nosuch"), "no local branch nosuch"),
        (("--branch", "bare"), "no worktree has it checked out and it is neither a LANDED-REF nor a --superseded branch"),
        (("--branch", "one", "--path", "*/two"), "its worktree is outside --path"),
    ],
)
def test_branch_filter_that_acts_on_nothing_refuses(repo: Path, tmp_path: Path, args: tuple[str, ...], message: str) -> None:
    result = _run(repo, *args, "--delete-branches", "--execute")
    assert result.returncode == 2
    assert message in result.stderr
    assert "RUN " not in result.stdout, "refused before any action"
    assert (tmp_path / "wt" / "one").is_dir() and (tmp_path / "wt" / "two").is_dir()


def test_bare_superseded_branch_under_path_refuses_when_named(repo: Path, tmp_path: Path) -> None:
    verdicts = _verdicts(tmp_path, "bare\tlead\tdropped")
    result = _run(repo, "--superseded", str(verdicts), "--branch", "bare", "--path", "*/one")
    assert result.returncode == 2
    assert "which --path cannot name; drop --path" in result.stderr


# --- --path -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("glob", ["wt/one", ".claude/worktrees/one", "one"])
def test_relative_path_glob_is_refused(repo: Path, glob: str) -> None:
    result = _run(repo, "--path", glob, "--execute")
    assert result.returncode == 2
    assert "is relative" in result.stderr
    assert "CLASS" not in result.stdout


def test_path_glob_matching_no_worktree_refuses(repo: Path) -> None:
    result = _run(repo, "--path", "*/no-such-tree", "--execute")
    assert result.returncode == 2
    assert "matches no registered worktree" in result.stderr


def test_absolute_and_star_globs_still_filter(repo: Path, tmp_path: Path) -> None:
    for glob in (str(tmp_path / "wt" / "one"), "*/one"):
        result = _run(repo, "--path", glob)
        assert result.returncode == 0, result.stderr
        assert set(_rows(result.stdout)) == {"one"}


def test_delete_branches_with_path_limits_removal(repo: Path, tmp_path: Path) -> None:
    branches = _branches(repo)
    result = _run(repo, "--path", "*/one", "--delete-branches", "--execute")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _rows(result.stdout) == {"one": "REMOVABLE"}
    assert not (tmp_path / "wt" / "one").exists()
    assert (tmp_path / "wt" / "two").is_dir()
    assert _branches(repo) == branches - {"one"}


# --- the base ---------------------------------------------------------------------------------------------------


def test_unchosen_base_is_announced(repo: Path) -> None:
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert "WARNING       : the base was not chosen" in result.stdout
    assert "the base was not chosen" in result.stderr


def test_unchosen_base_warning_keeps_a_single_log_file_whole(repo: Path, tmp_path: Path) -> None:
    # `> log 2>&1` into a regular file (a pipe would not show it): the warning must not rewind and overwrite the head
    log = tmp_path / "one.log"
    with log.open("w", encoding="utf-8") as handle:
        result = subprocess.run([str(SCRIPT)], cwd=repo, stdout=handle, stderr=subprocess.STDOUT, check=False, timeout=120)
    assert result.returncode == 0
    text = log.read_text(encoding="utf-8")
    assert text.startswith("main checkout : "), text[:200]
    assert "base (landed) : refs/heads/dev" in text
    assert text.count("the base was not chosen") == 2
    assert "\x00" not in text


@pytest.mark.parametrize("how", ["flag", "config"])
def test_chosen_base_is_not_warned_about(repo: Path, how: str) -> None:
    if how == "config":
        _git(repo, "config", "elspeth.integrationBranch", "dev")
        result = _run(repo)
    else:
        result = _run(repo, "--base", "dev")
    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stdout + result.stderr


# --- protected branches -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("branch", ["integration/line", "release/1.0", "main"])
@pytest.mark.parametrize("flags", [("--path", "{tree}"), ("--path", "{tree}", "--discard-ignored"), ("--branch", "{branch}")])
def test_worktree_on_a_protected_branch_is_never_removed(repo: Path, tmp_path: Path, branch: str, flags: tuple[str, ...]) -> None:
    # The branch has a merge landing, so only its protection and ignored content can hold it.
    tree = tmp_path / "wt" / branch.replace("/", "-")
    _git(repo, "worktree", "add", "--quiet", "-b", branch, str(tree), "dev")
    _commit(tree, "protected.txt")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", branch)
    (tree / ".env").write_text("SOME_SETTING=1\n", encoding="utf-8")  # ignored content, for --discard-ignored
    args = [flag.format(branch=branch, tree=tree) for flag in flags]
    done = _run(repo, *args, "--delete-branches", "--execute")
    assert done.returncode == 0, done.stdout + done.stderr
    assert _rows(done.stdout)[branch] == "PROTECTED"
    assert tree.is_dir() and (tree / ".env").is_file()
    assert branch in _branches(repo)
    assert f"git worktree remove {tree}" not in done.stdout


# --- the runner's empty .env ------------------------------------------------------------------------------------


def test_empty_env_file_does_not_hold_a_landed_tree(repo: Path, tmp_path: Path) -> None:
    (tmp_path / "wt" / "one" / ".env").write_text("", encoding="utf-8")
    assert _rows(_run(repo).stdout)["one"] == "REMOVABLE"


@pytest.mark.parametrize("kind", ["content", "newline", "symlink"])
def test_env_with_content_or_a_link_holds_the_tree(repo: Path, tmp_path: Path, kind: str) -> None:
    env = tmp_path / "wt" / "one" / ".env"
    if kind == "content":
        env.write_text("SOME_SETTING=1\n", encoding="utf-8")
    elif kind == "newline":
        env.write_text("\n", encoding="utf-8")
    else:
        (tmp_path / "empty-target").write_text("", encoding="utf-8")
        env.symlink_to(tmp_path / "empty-target")
    done = _run(repo, "--execute")
    assert done.returncode == 0, done.stdout + done.stderr
    assert _rows(done.stdout)["one"] == "IGNORED"
    assert env.is_symlink() or env.is_file(), "a .env that is not an empty regular file is never discarded unasked"
    assert not (tmp_path / "wt" / "two").exists(), "the other landed tree was removed (the run did act)"


def test_empty_env_beside_other_ignored_content_still_holds(repo: Path, tmp_path: Path) -> None:
    one = tmp_path / "wt" / "one"
    (one / ".gitignore").write_text(".env\nnode_modules/\n", encoding="utf-8")
    _git(one, "commit", "--quiet", "-am", "ignore node_modules")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "one")
    (one / ".env").write_text("", encoding="utf-8")
    (one / "node_modules").mkdir()
    (one / "node_modules" / "pkg.js").write_text("x", encoding="utf-8")
    assert _rows(_run(repo).stdout)["one"] == "IGNORED"


# --- ignored entries -------------------------------------------------------------------------------------------


def test_ignored_row_reports_ahead_and_held_item_count(repo: Path, tmp_path: Path) -> None:
    one = tmp_path / "wt" / "one"
    for name in ("scratch-a", "scratch-b", "scratch-c", "scratch-d"):
        (one / name).touch()

    result = _run(repo, "--branch", "one")

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    row = next(line.split(maxsplit=4) for line in lines if line.startswith("IGNORED"))
    assert row == ["IGNORED", "-", "NO-VENV", "one", str(one)]
    holds = next(line.split() for line in lines if line.lstrip().startswith("holds"))
    assert holds == ["holds", "4", "item(s):", "scratch-a", "scratch-b", "scratch-c"]


@pytest.mark.parametrize(
    ("contents", "expected"), [("empty", "REMOVABLE"), ("empty-subdirs", "REMOVABLE"), ("file", "IGNORED"), ("symlink", "IGNORED")]
)
def test_ignored_directory_classification(repo: Path, tmp_path: Path, contents: str, expected: str) -> None:
    one = tmp_path / "wt" / "one"
    scratch = one / "scratch"
    scratch.mkdir()
    if contents != "empty":
        nested = scratch / "nested" / "deeper"
        nested.mkdir(parents=True)
        if contents == "file":
            (nested / "work.txt").touch()
        elif contents == "symlink":
            (nested / "link").symlink_to(tmp_path / "absent-target")
    assert _git(one, "status", "--porcelain", "--ignored=matching") == "!! scratch/"

    result = _run(repo, "--branch", "one")

    assert result.returncode == 0, result.stderr
    assert _rows(result.stdout) == {"one": expected}, result.stdout


def test_ignored_symlink_to_empty_directory_holds_the_tree(repo: Path, tmp_path: Path) -> None:
    one = tmp_path / "wt" / "one"
    target = tmp_path / "empty-target"
    target.mkdir()
    (one / "scratch").symlink_to(target, target_is_directory=True)
    assert _git(one, "status", "--porcelain", "--ignored=matching") == "!! scratch"

    result = _run(repo, "--branch", "one")

    assert result.returncode == 0, result.stderr
    assert _rows(result.stdout) == {"one": "IGNORED"}, result.stdout


def test_failed_ignored_directory_probe_holds_the_tree(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "wt" / "one" / "scratch").mkdir()
    failing_find = tmp_path / "find"
    failing_find.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    failing_find.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")

    result = _run(repo, "--branch", "one")

    assert result.returncode == 0, result.stderr
    assert _rows(result.stdout) == {"one": "IGNORED"}, result.stdout
