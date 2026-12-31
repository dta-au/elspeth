"""worktree-cleanup.sh --link-venv repairs .venv links and removes nothing.

A merged worktree is eligible for removal during cleanup. Repair mode can
link its venv and keep the worktree.
"""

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


@pytest.fixture
def repo(tmp_path: Path) -> dict[str, Path]:
    """Main checkout with a .venv dir; `landed` and `fresh` with no .venv; one MISSING registration."""
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "--quiet", "--initial-branch=dev")
    for key, value in (("user.name", "Cleanup Test"), ("user.email", "c@example.invalid"), ("commit.gpgsign", "false")):
        _git(main, "config", key, value)
    _git(main, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    (main / ".gitignore").write_text(".venv\n", encoding="utf-8")
    _git(main, "add", ".gitignore")
    _git(main, "commit", "--quiet", "-m", "base")
    (main / ".venv").mkdir()
    fresh = tmp_path / "wt" / "fresh"
    _git(main, "worktree", "add", "--quiet", "-b", "fresh", str(fresh))
    landed = tmp_path / "wt" / "landed"
    _git(main, "worktree", "add", "--quiet", "-b", "landed", str(landed))
    _git(landed, "commit", "--quiet", "--allow-empty", "-m", "landed work")
    _git(main, "merge", "--quiet", "--no-ff", "--no-edit", "landed")
    gone = tmp_path / "wt" / "gone"
    _git(main, "worktree", "add", "--quiet", "-b", "gone", str(gone))
    subprocess.run(["rm", "-rf", str(gone)], check=True)
    return {"main": main, "fresh": fresh, "landed": landed, "gone": gone}


def _run(main: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(SCRIPT), *args], cwd=main, capture_output=True, text=True, check=False, timeout=120)


def _registered(main: Path) -> set[str]:
    out = _git(main, "worktree", "list", "--porcelain")
    return {line.split(" ", 1)[1] for line in out.splitlines() if line.startswith("worktree ")}


def test_merged_worktree_is_removable_without_link_venv(repo: dict[str, Path]) -> None:
    """Plain cleanup removes the merged tree, prunes the missing one and keeps the fresh one."""
    report = _run(repo["main"])
    assert report.returncode == 0, report.stderr
    rows = [line.split(maxsplit=4) for line in report.stdout.splitlines()]
    assert ["REMOVABLE", "-", "NO-VENV", "landed", str(repo["landed"])] in rows
    assert ["FRESH", "0", "NO-VENV", "fresh", str(repo["fresh"])] in rows
    result = _run(repo["main"], "--execute")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not repo["landed"].exists()
    assert repo["fresh"].is_dir()
    assert str(repo["gone"]) not in _registered(repo["main"])


def test_link_venv_execute_links_and_removes_nothing(repo: dict[str, Path]) -> None:
    result = _run(repo["main"], "--execute", "--link-venv")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "nothing is removed" in result.stdout
    for name in ("fresh", "landed"):
        venv = repo[name] / ".venv"
        assert venv.is_symlink()
        assert venv.resolve() == (repo["main"] / ".venv").resolve()
    # No prune either: the missing registration is still there.
    registered = _registered(repo["main"])
    assert str(repo["fresh"]) in registered
    assert str(repo["landed"]) in registered
    assert str(repo["gone"]) in registered
    assert "worktree remove" not in result.stdout
    assert "prune" not in result.stdout


def test_link_venv_dry_run_changes_nothing(repo: dict[str, Path]) -> None:
    result = _run(repo["main"], "--link-venv")
    assert result.returncode == 0, result.stderr
    assert "WOULD ln -s" in result.stdout
    for name in ("fresh", "landed"):
        assert not (repo[name] / ".venv").exists()
        assert repo[name].is_dir()


@pytest.mark.parametrize("extra", [["--delete-branches"], ["--discard-ignored"], ["--superseded", "verdicts.tsv"]])
def test_link_venv_with_a_removal_option_is_refused(repo: dict[str, Path], extra: list[str]) -> None:
    result = _run(repo["main"], "--execute", "--link-venv", *extra)
    assert result.returncode == 2
    assert "repair links only: a repair run removes nothing" in result.stderr
    for name in ("fresh", "landed"):
        assert repo[name].is_dir()
        assert not (repo[name] / ".venv").exists()
