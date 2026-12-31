"""Zero-tolerance gate for direct unspecced ``unittest.mock`` constructors.

Test doubles should be named fakes, real domain objects, or mocks with a
meaningful ``spec``/``spec_set``/``autospec``/``wraps`` boundary. Direct
unspecced mock constructors hide interface drift and are not allowed.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from elspeth_lints.core.ast_walker import ParsedPythonFile, PythonFileReadError, PythonSyntaxError, parse_python_file
from tests.helpers.tree_gate import iter_gate_files

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_ROOT = REPO_ROOT
MOCK_NAMES = frozenset(
    {
        "AsyncMock",
        "MagicMock",
        "Mock",
        "NonCallableMagicMock",
        "NonCallableMock",
        "PropertyMock",
    }
)
SPEC_KEYWORDS = frozenset({"autospec", "spec", "spec_set", "wraps"})


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _is_specced_mock_call(node: ast.Call) -> bool:
    return any(keyword.arg in SPEC_KEYWORDS for keyword in node.keywords)


def _display_path(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path.relative_to(SCAN_ROOT))


def _scan_mock_discipline() -> tuple[dict[str, list[str]], list[str]]:
    calls_by_file: dict[str, list[str]] = {}
    source_errors: list[str] = []
    # Use the shared scope and keep scanning after named per-file failures.
    for path in iter_gate_files(SCAN_ROOT):
        rel_path = _display_path(path)
        parsed = parse_python_file(path)
        if isinstance(parsed, PythonSyntaxError):
            source_errors.append(f"{rel_path}:{parsed.line}:{parsed.column}: could not parse Python source: {parsed.message}")
            continue
        if isinstance(parsed, PythonFileReadError):
            source_errors.append(f"{rel_path}: could not read Python source: {parsed.message}")
            continue
        assert isinstance(parsed, ParsedPythonFile), f"unhandled parse result for {rel_path}: {parsed!r}"
        for node in ast.walk(parsed.tree):
            if not isinstance(node, ast.Call):
                continue
            if _call_name(node) not in MOCK_NAMES:
                continue
            if _is_specced_mock_call(node):
                continue
            calls_by_file.setdefault(rel_path, []).append(f"{rel_path}:{node.lineno}:{node.col_offset}")
    return calls_by_file, source_errors


def _failure_lines(calls_by_file: dict[str, list[str]]) -> list[str]:
    lines: list[str] = []
    for rel_path, calls in sorted(calls_by_file.items()):
        examples = ", ".join(calls[:5])
        suffix = "" if len(calls) <= 5 else f", ... (+{len(calls) - 5} more)"
        lines.append(f"{rel_path}: {len(calls)} unspecced direct mock call(s); examples: {examples}{suffix}")
    return lines


def test_unspecced_mock_gate_rejects_new_file_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new unspecced mock must fail the zero-tolerance guard."""
    (tmp_path / "changed.py").write_text(
        "from unittest.mock import AsyncMock, MagicMock\n\nasync def test_changed() -> None:\n    AsyncMock()\n    MagicMock()\n",
        encoding="utf-8",
    )
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(module, "SCAN_ROOT", tmp_path)

    with pytest.raises(AssertionError, match=r"changed\.py"):
        test_no_unspecced_direct_mock_constructors()


def test_claude_code_is_scanned_but_nested_agent_state_is_pruned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tooling = tmp_path / ".claude" / "tooling.py"
    tooling.parent.mkdir()
    tooling.write_text("from unittest.mock import Mock\nMock()\n", encoding="utf-8")
    worktree = tmp_path / ".claude" / "worktrees" / "agent" / "ignored.py"
    worktree.parent.mkdir(parents=True)
    worktree.write_text("from unittest.mock import Mock\nMock()\n", encoding="utf-8")
    lane = tmp_path / ".claude" / "lanes" / "campaign" / "ignored.py"
    lane.parent.mkdir(parents=True)
    lane.write_text("from unittest.mock import Mock\nMock()\n", encoding="utf-8")
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(module, "SCAN_ROOT", tmp_path)

    calls, source_errors = _scan_mock_discipline()

    assert not source_errors
    assert set(calls) == {".claude/tooling.py"}


def test_mock_gate_does_not_parse_gitignored_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("/scratch.py\n", encoding="utf-8")
    (tmp_path / "scratch.py").write_text("def broken(:\n", encoding="utf-8")
    (tmp_path / "visible.py").write_text("x = 1\n", encoding="utf-8")
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(module, "SCAN_ROOT", tmp_path)

    test_no_unspecced_direct_mock_constructors()


def test_mock_gate_reports_invalid_sources_and_still_checks_other_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    (tmp_path / "undecodable.py").write_bytes(b"\xff")
    (tmp_path / "visible.py").write_text("from unittest.mock import Mock\nMock()\n", encoding="utf-8")
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(module, "SCAN_ROOT", tmp_path)

    with pytest.raises(AssertionError) as caught:
        test_no_unspecced_direct_mock_constructors()

    diagnostic = str(caught.value)
    assert "broken.py:1:" in diagnostic
    assert "undecodable.py:" in diagnostic
    assert "visible.py: 1 unspecced direct mock call" in diagnostic


def test_no_unspecced_direct_mock_constructors() -> None:
    calls_by_file, source_errors = _scan_mock_discipline()
    failures = [*source_errors, *_failure_lines(calls_by_file)]
    assert not failures, "mock discipline scan failed:\n" + "\n".join(failures)
