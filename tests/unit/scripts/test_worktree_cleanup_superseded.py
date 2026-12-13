"""worktree-cleanup.sh --superseded: a recorded verdict removes an unlanded branch; nothing else does."""

from __future__ import annotations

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


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "--quiet", "-m", name)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Main checkout on `dev`; worktrees: landed, reimplemented (listed), unlisted, dirty-listed; one bare listed branch."""
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "--quiet", "--initial-branch=dev")
    for key, value in (("user.name", "Cleanup Test"), ("user.email", "c@example.invalid"), ("commit.gpgsign", "false")):
        _git(main, "config", key, value)
    _git(main, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    _commit(main, "base")
    wts = tmp_path / "wt"
    for branch in ("landed", "reimpl", "unlisted", "dirty"):
        _git(main, "worktree", "add", "--quiet", "-b", branch, str(wts / branch))
        _commit(wts / branch, f"{branch}.txt")
    _git(main, "merge", "--quiet", "--no-ff", "--no-edit", "landed")
    (wts / "dirty" / "wip.txt").write_text("unsaved", encoding="utf-8")
    # `bare`: an unlanded branch with no worktree at all.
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
        if len(parts) >= 5 and parts[0] in {"MAIN", "REMOVABLE", "SUPERSEDED", "UNMERGED", "DIRTY", "IGNORED", "IN-USE"}:
            rows[parts[3]] = parts[0]
    return rows


def _verdicts(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "superseded.tsv"
    path.write_text("# branch\tverified-by\tevidence\n" + "".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def test_without_verdicts_unlanded_branches_stay(repo: Path) -> None:
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    rows = _rows(result.stdout)
    assert rows["landed"] == "REMOVABLE"
    assert rows["reimpl"] == "UNMERGED"
    assert rows["unlisted"] == "UNMERGED"
    assert rows["dirty"] == "DIRTY"


def test_listed_branch_is_superseded_and_removed(repo: Path, tmp_path: Path) -> None:
    verdicts = _verdicts(tmp_path, "reimpl\tlead\tdev@abc reimplements it", "dirty\tlead\tsame", "bare\tlead\tdropped")
    dry = _run(repo, "--superseded", str(verdicts))
    assert dry.returncode == 0, dry.stderr
    rows = _rows(dry.stdout)
    assert rows["reimpl"] == "SUPERSEDED"
    assert rows["unlisted"] == "UNMERGED", "an unlisted unlanded branch is never removed (negative control)"
    assert rows["dirty"] == "DIRTY", "a verdict does not override uncommitted work"
    assert "superseded: verified-by lead; evidence dev@abc reimplements it" in dry.stdout
    assert (tmp_path / "wt" / "reimpl").is_dir(), "the dry run changed nothing"

    done = _run(
        repo,
        "--superseded",
        str(verdicts),
        "--delete-branches",
        "--execute",
        "--branch",
        "landed",
        "--branch",
        "reimpl",
        "--branch",
        "dirty",
        "--branch",
        "bare",
    )
    assert done.returncode == 0, done.stdout + done.stderr
    branches = set(_git(repo, "branch", "--format=%(refname:short)").split())
    assert not (tmp_path / "wt" / "reimpl").exists()
    assert "reimpl" not in branches
    assert "bare" not in branches, "a listed branch without a worktree is deleted with --delete-branches"
    assert {"unlisted", "dirty", "dev"} <= branches
    assert (tmp_path / "wt" / "dirty" / "wip.txt").is_file()


def test_bare_listed_branch_needs_delete_branches(repo: Path, tmp_path: Path) -> None:
    result = _run(repo, "--superseded", str(_verdicts(tmp_path, "bare\tlead\tdropped")), "--execute")
    assert result.returncode == 0
    assert "NOTE  bare is superseded and has no worktree" in result.stdout
    assert "bare" in _git(repo, "branch", "--format=%(refname:short)").split()


def test_path_filter_never_deletes_a_bare_listed_branch(repo: Path, tmp_path: Path) -> None:
    verdicts = _verdicts(tmp_path, "bare\tlead\tdropped")
    result = _run(repo, "--superseded", str(verdicts), "--delete-branches", "--execute", "--path", "*/reimpl")
    assert result.returncode == 0
    assert "SKIP  git branch -D bare" in result.stdout
    assert "bare" in _git(repo, "branch", "--format=%(refname:short)").split()


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("reimpl\tlead", "need exactly"),
        ("reimpl lead evidence", "need exactly"),
        ("reimpl\tlead\tev\textra", "need exactly"),
        ("nosuch\tlead\tev", "no local branch nosuch"),
        ("dev\tlead\tev", None),  # accepted because dev is not protected by name; MAIN still keeps it
        ("release/0.1\tlead\tev", "protected branch"),
        ("integration/x\tlead\tev", "protected branch"),
        ("main\tlead\tev", "protected branch"),
    ],
)
def test_verdict_file_is_strict(repo: Path, tmp_path: Path, line: str, message: str | None) -> None:
    result = _run(repo, "--superseded", str(_verdicts(tmp_path, line)))
    if message is None:
        assert result.returncode == 0, result.stderr
        return
    assert result.returncode == 2
    assert message in result.stderr
    assert "CLASS" not in result.stdout, "a bad verdict file refuses before classifying"


def test_duplicate_verdict_is_refused(repo: Path, tmp_path: Path) -> None:
    result = _run(repo, "--superseded", str(_verdicts(tmp_path, "reimpl\ta\tb", "reimpl\tc\td")))
    assert result.returncode == 2
    assert "listed twice" in result.stderr


def test_integration_branch_config_sets_the_default_base(repo: Path) -> None:
    _git(repo, "checkout", "--quiet", "-b", "integ")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "reimpl")
    _git(repo, "checkout", "--quiet", "dev")
    _git(repo, "config", "elspeth.integrationBranch", "integ")
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert "refs/heads/integ" in result.stdout
    assert "(from git config elspeth.integrationBranch)" in result.stdout
    assert _rows(result.stdout)["reimpl"] == "REMOVABLE"  # landed in integ, not in dev


def test_integration_branch_config_naming_a_missing_branch_refuses(repo: Path) -> None:
    _git(repo, "config", "elspeth.integrationBranch", "gone")
    result = _run(repo)
    assert result.returncode == 2
    assert "not a local branch" in result.stderr


def test_benchmarks_cache_does_not_hold_a_tree(repo: Path, tmp_path: Path) -> None:
    landed = tmp_path / "wt" / "landed"
    (landed / ".gitignore").write_text(".benchmarks/\n", encoding="utf-8")
    _git(landed, "add", ".gitignore")
    _git(landed, "commit", "--quiet", "-m", "ignore")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "landed")
    (landed / ".benchmarks").mkdir()
    (landed / ".benchmarks" / "run.json").write_text("{}", encoding="utf-8")
    assert _rows(_run(repo).stdout)["landed"] == "REMOVABLE"
