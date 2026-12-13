"""worktree-cleanup.sh --link-venv repairs .venv links and removes nothing.

A freshly created worktree at the base tip has no commits of its own, so it
classifies as REMOVABLE. Repairing its venv must not delete it.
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
    """Main checkout with a .venv dir; `fresh`: a new worktree at the base tip, no .venv; one MISSING registration."""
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
    gone = tmp_path / "wt" / "gone"
    _git(main, "worktree", "add", "--quiet", "-b", "gone", str(gone))
    subprocess.run(["rm", "-rf", str(gone)], check=True)
    return {"main": main, "fresh": fresh, "gone": gone}


def _run(main: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(SCRIPT), *args], cwd=main, capture_output=True, text=True, check=False, timeout=120)


def _registered(main: Path) -> set[str]:
    out = _git(main, "worktree", "list", "--porcelain")
    return {line.split(" ", 1)[1] for line in out.splitlines() if line.startswith("worktree ")}


def test_fresh_worktree_is_removable_without_link_venv(repo: dict[str, Path]) -> None:
    """Control: the premise holds — plain --execute removes the fresh tree and prunes the missing one."""
    report = _run(repo["main"])
    assert report.returncode == 0, report.stderr
    assert any(line.startswith("REMOVABLE") and "fresh" in line for line in report.stdout.splitlines())
    result = _run(repo["main"], "--execute")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not repo["fresh"].exists()
    assert str(repo["gone"]) not in _registered(repo["main"])


def test_link_venv_execute_links_and_removes_nothing(repo: dict[str, Path]) -> None:
    result = _run(repo["main"], "--execute", "--link-venv")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "nothing is removed" in result.stdout
    assert repo["fresh"].is_dir()
    venv = repo["fresh"] / ".venv"
    assert venv.is_symlink()
    assert venv.resolve() == (repo["main"] / ".venv").resolve()
    # No prune either: the missing registration is still there.
    registered = _registered(repo["main"])
    assert str(repo["fresh"]) in registered
    assert str(repo["gone"]) in registered
    assert "worktree remove" not in result.stdout
    assert "prune" not in result.stdout


def test_link_venv_dry_run_changes_nothing(repo: dict[str, Path]) -> None:
    result = _run(repo["main"], "--link-venv")
    assert result.returncode == 0, result.stderr
    assert "WOULD ln -s" in result.stdout
    assert not (repo["fresh"] / ".venv").exists()
    assert repo["fresh"].is_dir()


@pytest.mark.parametrize("extra", [["--delete-branches"], ["--discard-ignored"], ["--superseded", "verdicts.tsv"]])
def test_link_venv_with_a_removal_option_is_refused(repo: dict[str, Path], extra: list[str]) -> None:
    result = _run(repo["main"], "--execute", "--link-venv", *extra)
    assert result.returncode == 2
    assert "repair links only: a repair run removes nothing" in result.stderr
    assert repo["fresh"].is_dir()
    assert not (repo["fresh"] / ".venv").exists()
