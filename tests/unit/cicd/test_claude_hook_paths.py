"""Gate self-test: every project file a tracked agent hook names is present, or explicitly optional.

A hook command that names a moved file fails open: the harness runs the
command, the file is not there, and nothing is checked. Each
``$CLAUDE_PROJECT_DIR/<path>`` in ``.claude/settings.json`` must be a tracked
file that exists, or the command must guard it with ``[ -f ... ]`` (a hook
file kept out of the repository, present only where it is installed).
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SETTINGS = REPO / ".claude" / "settings.json"
_PROJECT_PATH = re.compile(r"\$CLAUDE_PROJECT_DIR/([A-Za-z0-9_./-]+)")


def hook_commands(settings: dict[str, object]) -> list[str]:
    commands = []
    hooks = settings.get("hooks", {})
    assert isinstance(hooks, dict)
    for groups in hooks.values():
        for group in groups:
            for hook in group.get("hooks", []):
                if hook.get("type") == "command":
                    commands.append(hook["command"])
    return commands


def unbacked_paths(command: str, tracked: set[str], root: Path) -> list[str]:
    problems = []
    for rel in _PROJECT_PATH.findall(command):
        if rel in tracked and (root / rel).is_file():
            continue
        if "[ -f " in command:
            continue
        problems.append(rel)
    return problems


def _tracked() -> set[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True).stdout.decode("utf-8")
    return {p for p in out.split("\0") if p}


def test_hook_paths_are_tracked_or_guarded() -> None:
    tracked = _tracked()
    commands = hook_commands(json.loads(SETTINGS.read_text(encoding="utf-8")))
    assert commands, "positive control: the settings file has hook commands"
    problems = {command[:60]: p for command in commands if (p := unbacked_paths(command, tracked, REPO))}
    assert problems == {}


def test_the_bash_guard_is_a_tracked_file() -> None:
    """Known positive: the guard every Bash call goes through is in the repository."""
    commands = hook_commands(json.loads(SETTINGS.read_text(encoding="utf-8")))
    assert any("$CLAUDE_PROJECT_DIR/.claude/hooks/bash_guard.py" in c for c in commands)
    assert ".claude/hooks/bash_guard.py" in _tracked()


def test_a_moved_unguarded_path_is_reported() -> None:
    """Mutation control: an unguarded command naming a path that is not tracked is caught."""
    command = 'python3 -I "$CLAUDE_PROJECT_DIR/.claude/hooks/moved_guard.py"'
    assert unbacked_paths(command, _tracked(), REPO) == [".claude/hooks/moved_guard.py"]
    guarded = 'f="$CLAUDE_PROJECT_DIR/.claude/hooks/local_only.sh"; if [ -f "$f" ]; then sh "$f"; fi'
    assert unbacked_paths(guarded, _tracked(), REPO) == []
