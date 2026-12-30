"""The PostToolUse ruff hook runs the project venv's ruff and says so loudly when it cannot.

Before this, the hook called a bare ``ruff`` that is not on PATH in agent shells,
so every edit passed through unchecked and nothing said so.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from tests.helpers.child_environment import child_environment

REPO = Path(__file__).resolve().parents[3]
SETTINGS = REPO / ".claude" / "settings.json"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the hook reads its payload with jq")


def _ruff_hook_command() -> str:
    settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
    commands = [
        hook["command"]
        for group in settings["hooks"]["PostToolUse"]
        for hook in group["hooks"]
        if hook.get("type") == "command" and "ruff" in hook["command"]
    ]
    assert len(commands) == 1
    return commands[0]


def _run(file_path: Path, project_dir: Path) -> subprocess.CompletedProcess[str]:
    payload = json.dumps({"tool_input": {"file_path": str(file_path)}})
    # A PATH without the venv: the hook must not depend on a ruff found on PATH.
    env = child_environment(CLAUDE_PROJECT_DIR=str(project_dir), PATH="/usr/bin:/bin")
    return subprocess.run(
        ["bash", "-c", _ruff_hook_command()], input=payload, capture_output=True, text=True, env=env, check=False, timeout=60
    )


def test_uses_the_venv_ruff_by_full_path() -> None:
    command = _ruff_hook_command()
    assert "$CLAUDE_PROJECT_DIR/.venv/bin/ruff" in command
    assert "; ruff " not in command and "{ ruff " not in command  # no bare PATH lookup


def test_missing_venv_ruff_fails_loudly(tmp_path: Path) -> None:
    target = tmp_path / "edited.py"
    target.write_text("x = 1\n", encoding="utf-8")
    result = _run(target, tmp_path)  # tmp_path has no .venv
    assert result.returncode == 2
    assert "was NOT formatted or checked" in result.stderr


def test_syntax_error_is_reported(tmp_path: Path) -> None:
    target = tmp_path / "broken.py"
    target.write_text("def f(:\n", encoding="utf-8")
    result = _run(target, REPO)
    assert result.returncode != 0
    assert "broken.py" in result.stdout + result.stderr


def test_clean_file_passes(tmp_path: Path) -> None:
    target = tmp_path / "clean.py"
    target.write_text("x = 1\n", encoding="utf-8")
    assert _run(target, REPO).returncode == 0


def test_non_python_file_is_skipped_even_without_a_venv(tmp_path: Path) -> None:
    target = tmp_path / "notes.md"
    target.write_text("# notes\n", encoding="utf-8")
    assert _run(target, tmp_path).returncode == 0
