"""Cleanup distinguishes merged branch tips, first-parent tips, and detached worktrees."""

from __future__ import annotations

import shutil
import subprocess
import sys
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


def _commit(repo: Path, message: str) -> None:
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "--quiet", "--initial-branch=dev")
    for key, value in (("user.name", "Cleanup Test"), ("user.email", "c@example.invalid"), ("commit.gpgsign", "false")):
        _git(main, "config", key, value)
    _git(main, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    _commit(main, "base")
    return main


def _worktree(repo: Path, name: str, *, detached: bool = False) -> Path:
    tree = repo.parent / "wt" / name
    flags = ("--detach",) if detached else ("-b", name)
    _git(repo, "worktree", "add", "--quiet", *flags, str(tree))
    return tree


def _branch_only(repo: Path, name: str, *, merge: bool = True) -> str:
    _git(repo, "checkout", "--quiet", "-b", name)
    _commit(repo, name)
    _git(repo, "checkout", "--quiet", "dev")
    if merge:
        _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", name)
    return _git(repo, "rev-parse", name)


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(SCRIPT), "--base", "dev", *args], cwd=repo, capture_output=True, text=True, check=False, timeout=120)


def _row(output: str, tree: Path) -> list[str]:
    for line in output.splitlines():
        parts = line.split(maxsplit=4)
        if len(parts) == 5 and parts[-1] == str(tree):
            return parts[:2]
    pytest.fail(f"No worktree row for {tree}:\n{output}")


def _landed_refs(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.startswith("LANDED-REF ")]


def _branches(repo: Path) -> set[str]:
    return set(_git(repo, "branch", "--format=%(refname:short)").split())


def _verdict(repo: Path, branch: str) -> Path:
    path = repo.parent / "superseded.tsv"
    path.write_text(f"{branch}\treviewer\tverified on dev\n", encoding="utf-8")
    return path


def test_fresh_worktree_at_base_tip_survives_cleanup_and_branch_deletion(repo: Path) -> None:
    tree = _worktree(repo, "fresh")

    for args in ((), ("--delete-branches", "--branch", "fresh")):
        result = _run(repo, "--execute", *args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _row(result.stdout, tree) == ["FRESH", "0"]
        assert tree.is_dir() and "fresh" in _branches(repo)
        assert "RUN " not in result.stdout


def test_fresh_worktree_at_older_base_commit_is_kept(repo: Path) -> None:
    tree = _worktree(repo, "fresh")
    _commit(repo, "base advances")

    result = _run(repo, "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _row(result.stdout, tree) == ["FRESH", "0"]
    assert tree.is_dir() and "fresh" in _branches(repo)


def test_no_ff_merged_branch_worktree_is_removable(repo: Path) -> None:
    tree = _worktree(repo, "merged")
    _commit(tree, "merged work")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "merged")

    result = _run(repo, "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _row(result.stdout, tree) == ["REMOVABLE", "-"]
    assert f"RUN   git worktree remove {tree}" in result.stdout
    assert not tree.exists() and "merged" in _branches(repo)


@pytest.mark.parametrize("with_verdict", [False, True], ids=["no-verdict", "with-verdict"])
def test_fast_forward_merged_branch_worktree_requires_a_verdict(repo: Path, with_verdict: bool) -> None:
    tree = _worktree(repo, "forwarded")
    _commit(tree, "fast-forward work")
    _git(repo, "merge", "--quiet", "--ff-only", "forwarded")

    args = ("--superseded", str(_verdict(repo, "forwarded"))) if with_verdict else ()
    result = _run(repo, "--execute", "--delete-branches", "--branch", "forwarded", *args)

    assert result.returncode == 0, result.stdout + result.stderr
    if with_verdict:
        assert _row(result.stdout, tree) == ["SUPERSEDED", "0"]
        assert "superseded: verified-by reviewer; evidence verified on dev" in result.stdout
        assert not tree.exists() and "forwarded" not in _branches(repo)
    else:
        assert _row(result.stdout, tree) == ["FRESH", "0"]
        assert tree.is_dir() and "forwarded" in _branches(repo)


def test_detached_worktree_at_base_is_removable_but_unique_commit_is_kept(repo: Path) -> None:
    at_base = _worktree(repo, "at-base", detached=True)
    unique = _worktree(repo, "unique", detached=True)
    _commit(unique, "detached work")

    result = _run(repo, "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _row(result.stdout, at_base) == ["REMOVABLE", "-"]
    assert _row(result.stdout, unique) == ["UNMERGED", "1"]
    assert not at_base.exists() and unique.is_dir()


def test_landed_branch_only_refs_are_reported_in_order_after_the_table(repo: Path) -> None:
    zeta = _branch_only(repo, "zeta")
    alpha = _branch_only(repo, "alpha")

    result = _run(repo)

    assert result.returncode == 0, result.stderr
    assert _landed_refs(result.stdout) == [
        f"LANDED-REF alpha {alpha[:9]}   # merged into dev; no worktree",
        f"LANDED-REF zeta {zeta[:9]}   # merged into dev; no worktree",
    ]
    assert result.stdout.index("CLASS ") < result.stdout.index("LANDED-REF alpha") < result.stdout.index("summary:")
    assert {"alpha", "zeta"} <= _branches(repo)


def test_named_landed_ref_requires_delete_branches_and_execute(repo: Path) -> None:
    _branch_only(repo, "merged")
    args = ("--branch", "merged")

    report = _run(repo, *args, "--execute")
    assert report.returncode == 0, report.stdout + report.stderr
    assert "RUN " not in report.stdout
    assert "merged" in _branches(repo)

    dry = _run(repo, *args, "--delete-branches")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "WOULD git branch -D merged" in dry.stdout
    assert "merged" in _branches(repo)

    done = _run(repo, *args, "--delete-branches", "--execute")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "RUN   git branch -D merged" in done.stdout
    assert "merged" not in _branches(repo)


def test_path_filter_skips_landed_ref(repo: Path) -> None:
    _branch_only(repo, "merged")
    tree = _worktree(repo, "selected")

    result = _run(repo, "--path", str(tree), "--delete-branches", "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP  git branch -D merged   # landed, but --path filters worktrees; use --branch merged instead" in result.stdout
    assert "merged" in _branches(repo)


def test_path_filter_cannot_name_landed_ref_even_with_branch(repo: Path) -> None:
    _branch_only(repo, "merged")
    tree = _worktree(repo, "selected")

    result = _run(repo, "--path", str(tree), "--branch", "merged", "--delete-branches", "--execute")

    assert result.returncode == 2
    assert "a LANDED-REF with no worktree, which --path cannot name; drop --path" in result.stderr
    assert "RUN " not in result.stdout
    assert "merged" in _branches(repo)


def test_branch_filter_skips_unnamed_landed_ref(repo: Path) -> None:
    _branch_only(repo, "merged")
    _branch_only(repo, "other")

    result = _run(repo, "--branch", "other", "--delete-branches", "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP  git branch -D merged   # landed, but not named by --branch" in result.stdout
    assert "merged" in _branches(repo) and "other" not in _branches(repo)


@pytest.mark.parametrize("name", ["fresh", "unmerged", "integration/x"])
def test_unqualified_branch_only_ref_is_neither_reported_nor_deleted(repo: Path, name: str) -> None:
    if name == "fresh":
        _git(repo, "branch", name)
    else:
        _branch_only(repo, name, merge=name == "integration/x")

    report = _run(repo)
    assert report.returncode == 0, report.stderr
    assert _landed_refs(report.stdout) == []

    done = _run(repo, "--branch", name, "--delete-branches", "--execute")
    assert done.returncode == 2
    assert "nothing would act on it" in done.stderr
    assert "RUN " not in done.stdout
    assert name in _branches(repo)


def test_landed_ref_with_a_verdict_uses_the_superseded_path(repo: Path) -> None:
    _branch_only(repo, "merged")

    result = _run(repo, "--superseded", str(_verdict(repo, "merged")), "--branch", "merged", "--delete-branches", "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _landed_refs(result.stdout) == []
    assert "RUN   git branch -D merged   # superseded (no worktree): verified-by reviewer; evidence verified on dev" in result.stdout
    assert result.stdout.count("RUN   git branch -D merged") == 1
    assert "merged" not in _branches(repo)


def test_first_parent_failure_refuses_before_any_action(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = _worktree(repo, "merged")
    _commit(tree, "merged work")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "merged")
    real_git = shutil.which("git")
    assert real_git is not None
    monkeypatch.setenv("CLEANUP_TEST_REAL_GIT", real_git)
    wrapper = tmp_path / "git"
    wrapper.write_text(
        '#!/bin/sh\nprev=\nfor arg do\n  [ "$prev" = rev-list ] && [ "$arg" = --first-parent ] && exit 42\n'
        '  prev="$arg"\ndone\nexec "$CLEANUP_TEST_REAL_GIT" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")

    result = _run(repo, "--branch", "merged", "--delete-branches", "--execute")

    assert result.returncode == 3
    assert "cannot read the first-parent chain" in result.stderr
    assert "RUN " not in result.stdout
    assert tree.is_dir() and "merged" in _branches(repo)


def test_merged_worktree_branch_is_never_also_a_landed_ref(repo: Path) -> None:
    tree = _worktree(repo, "merged-wt")
    _commit(tree, "merged-wt work")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "merged-wt")
    only = _branch_only(repo, "branch-only")

    report = _run(repo)
    assert report.returncode == 0, report.stderr
    assert _row(report.stdout, tree) == ["REMOVABLE", "-"]
    assert _landed_refs(report.stdout) == [f"LANDED-REF branch-only {only[:9]}   # merged into dev; no worktree"]

    result = _run(repo, "--branch", "merged-wt", "--delete-branches", "--execute")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("git branch -D merged-wt") == 1
    assert not tree.exists() and "merged-wt" not in _branches(repo) and "branch-only" in _branches(repo)


def test_detached_removable_tree_never_triggers_a_branch_deletion(repo: Path) -> None:
    tree = _worktree(repo, "detached", detached=True)

    result = _run(repo, "--path", str(tree), "--delete-branches", "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _row(result.stdout, tree) == ["REMOVABLE", "-"]
    assert "git branch -D" not in result.stdout
    assert not tree.exists()


def test_landed_ref_that_moved_after_classification_is_skipped(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _branch_only(repo, "merged")
    real_git = shutil.which("git")
    assert real_git is not None
    monkeypatch.setenv("CLEANUP_TEST_REAL_GIT", real_git)
    wrapper = tmp_path / "git"
    wrapper.write_text(
        "#!/bin/sh\nshow=0 hash=0 ref=0\nfor arg do\n"
        '  [ "$arg" = show-ref ] && show=1\n  [ "$arg" = --hash ] && hash=1\n  [ "$arg" = refs/heads/merged ] && ref=1\ndone\n'
        'if [ "$show$hash$ref" = 111 ]; then echo 0000000000000000000000000000000000000000; exit 0; fi\n'
        'exec "$CLEANUP_TEST_REAL_GIT" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")

    result = _run(repo, "--branch", "merged", "--delete-branches", "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP  git branch -D merged   # ref changed since classification" in result.stdout
    assert "RUN   git branch -D merged" not in result.stdout
    assert "merged" in _branches(repo)


def _record_push(repo: Path, ref: str = "dev") -> None:
    """Point origin's tracking ref for dev at ``ref``: what a push of dev up to there leaves behind."""
    _git(repo, "update-ref", "refs/remotes/origin/dev", _git(repo, "rev-parse", ref))


def test_unpushed_merge_is_not_landed_while_the_local_line_is_ahead(repo: Path) -> None:
    _record_push(repo)
    tree = _worktree(repo, "unpushed")
    _commit(tree, "unpushed work")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "unpushed")

    result = _run(repo, "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _row(result.stdout, tree) == ["UNMERGED", "1"]
    assert "base (pushed) : origin/dev @ " in result.stdout
    assert tree.is_dir() and "unpushed" in _branches(repo)


def test_unpushed_merged_branch_only_ref_is_neither_reported_nor_deleted(repo: Path) -> None:
    _record_push(repo)
    _branch_only(repo, "unpushed")

    listing = _run(repo)
    deleting = _run(repo, "--delete-branches", "--branch", "unpushed", "--execute")

    assert listing.returncode == 0, listing.stdout + listing.stderr
    assert _landed_refs(listing.stdout) == []
    assert "unpushed" in _branches(repo), deleting.stdout + deleting.stderr


def test_merge_on_the_pushed_line_stays_landed(repo: Path) -> None:
    pushed = _branch_only(repo, "pushed")
    _record_push(repo)
    _branch_only(repo, "later")

    result = _run(repo)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _landed_refs(result.stdout) == [f"LANDED-REF pushed {pushed[:9]}   # merged into dev; no worktree"]
    assert "base (pushed) : origin/dev @ " in result.stdout


def test_line_level_with_origin_keeps_the_local_rule(repo: Path) -> None:
    tree = _worktree(repo, "merged")
    _commit(tree, "merged work")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "merged")
    _record_push(repo)

    result = _run(repo)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _row(result.stdout, tree) == ["REMOVABLE", "-"]
    assert "base (pushed)" not in result.stdout


@pytest.mark.parametrize("ending", ["same", "no-tree-there", "listed-twice", "short"])
def test_verdict_for_a_detached_worktree_names_its_full_head(repo: Path, ending: str) -> None:
    replaced = _worktree(repo, "replaced", detached=True)
    other = _worktree(repo, "other", detached=True)
    _commit(replaced, "replaced work")
    _commit(other, "other work")
    head = _git(replaced, "rev-parse", "HEAD")
    verdicts = _verdict(repo, head[:12] if ending == "short" else head)
    if ending == "listed-twice":
        verdicts.write_text(verdicts.read_text(encoding="utf-8") * 2, encoding="utf-8")
    if ending == "no-tree-there":
        _commit(replaced, "more work")

    result = _run(repo, "--superseded", str(verdicts), "--execute")

    assert other.is_dir()
    if ending == "same":
        assert result.returncode == 0, result.stdout + result.stderr
        assert _row(result.stdout, replaced) == ["SUPERSEDED", "1"]
        assert _row(result.stdout, other) == ["UNMERGED", "1"]
        assert f"superseded: verified-by reviewer; evidence verified on dev; HEAD was {head}" in result.stdout
        assert not replaced.exists() and "git branch -D" not in result.stdout
    else:
        assert result.returncode == 2 and replaced.is_dir()
        assert "RUN " not in result.stdout


@pytest.mark.parametrize("holds", ["dirty", "locked"])
def test_verdict_for_a_detached_worktree_yields_to_the_other_protections(repo: Path, holds: str) -> None:
    tree = _worktree(repo, "replaced", detached=True)
    _commit(tree, "replaced work")
    if holds == "dirty":
        (tree / "wip.txt").write_text("unsaved", encoding="utf-8")
    else:
        _git(repo, "worktree", "lock", str(tree))

    result = _run(repo, "--superseded", str(_verdict(repo, _git(tree, "rev-parse", "HEAD"))), "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _row(result.stdout, tree)[0] == holds.upper()
    assert tree.is_dir()


def test_detached_worktree_whose_head_moved_after_classification_is_skipped(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _worktree(repo, "replaced", detached=True)
    _commit(tree, "replaced work")
    verdicts = _verdict(repo, _git(tree, "rev-parse", "HEAD"))
    real_git = shutil.which("git")
    assert real_git is not None
    monkeypatch.setenv("CLEANUP_TEST_REAL_GIT", real_git)
    # The refs are read once, after every worktree is classified: commit then.
    wrapper = tmp_path / "git"
    wrapper.write_text(
        '#!/bin/sh\nfor arg do\n  if [ "$arg" = for-each-ref ]; then\n'
        f'    "$CLEANUP_TEST_REAL_GIT" -C "{tree}" commit --quiet --allow-empty -m late\n  fi\ndone\n'
        'exec "$CLEANUP_TEST_REAL_GIT" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")

    result = _run(repo, "--superseded", str(verdicts), "--execute")

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"SKIP  git worktree remove {tree}   # its HEAD changed since classification" in result.stdout
    assert tree.is_dir()


@pytest.mark.parametrize(
    ("argument", "variable", "expected"),
    [
        ("{tree}/tests/unit", None, "IN-USE"),
        ("--rootdir={tree}", None, "IN-USE"),
        ("cd {tree}; pytest", None, "IN-USE"),
        ("", ("PYTHONPATH", "/elsewhere:{tree}/src"), "IN-USE"),
        ("{tree}-2/tests", None, "REMOVABLE"),
        ("", ("PYTHONPATH", "{tree}-2/src"), "REMOVABLE"),
        ("", ("UNRELATED", "{tree}/src"), "REMOVABLE"),
    ],
)
def test_process_that_names_a_worktree_from_outside_holds_it(
    repo: Path, tmp_path: Path, argument: str, variable: tuple[str, str] | None, expected: str
) -> None:
    tree = _worktree(repo, "merged")
    _commit(tree, "merged work")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "merged")
    env = {} if variable is None else {variable[0]: variable[1].format(tree=tree)}
    command = [sys.executable, "-S", "-c", "import sys; sys.stdin.read()", argument.format(tree=tree)]
    with subprocess.Popen(command, cwd=tmp_path, env=env, stdin=subprocess.PIPE) as process:
        try:
            result = _run(repo, "--execute")
        finally:
            process.communicate()

    assert result.returncode == 0, result.stdout + result.stderr
    assert _row(result.stdout, tree)[0] == expected
    assert tree.is_dir() == (expected == "IN-USE")


def test_caller_that_names_the_worktree_does_not_hold_it(repo: Path) -> None:
    tree = _worktree(repo, "merged")
    _commit(tree, "merged work")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "merged")

    command = f"'{SCRIPT}' --base dev --path '{tree}'; exit $?"
    result = subprocess.run(["sh", "-c", command], cwd=repo, capture_output=True, text=True, check=False, timeout=120)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _row(result.stdout, tree) == ["REMOVABLE", "-"]
