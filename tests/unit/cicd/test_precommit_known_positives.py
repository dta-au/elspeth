"""Gate self-test: every path-keyed pre-commit hook still points at files that exist.

A ``files:`` alternative that matches no tracked path is a silent trigger: the
hook prints ``Skipped`` forever and nobody notices (one trailer hook watched a
module for months after it was split). Likewise an ``entry`` naming a script
that moved fails only when its trigger fires. Each alternative of each
pattern must match at least one tracked file, and each repository path an
entry names must exist.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
CONFIG = REPO / ".pre-commit-config.yaml"

# Alternatives that watch for a path which is correctly absent today. Each one
# names why; an entry whose hook or alternative leaves the config goes stale and
# fails test_expected_absent_entries_are_live.
EXPECTED_ABSENT: dict[tuple[str, str], str] = {
    ("elspeth-lints-no-new-bespoke-enforcers", r"^(?:scripts/cicd/enforce_.*\.py)"): (
        "tripwire: a new bespoke scripts/cicd/enforce_*.py must trigger the rule that forbids it"
    ),
    ("elspeth-lints-session-engine-factory-policy", r"^(?:config/cicd/enforce_session_engine_factory/)"): (
        "optional allowlist: the rule reads it when present and treats absence as empty"
    ),
}


def _tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True).stdout
    return [p for p in out.decode("utf-8").split("\0") if p]


def _hooks(config: dict[str, Any]) -> list[dict[str, Any]]:
    return [hook for repo in config["repos"] if repo["repo"] == "local" for hook in repo["hooks"]]


def _split_top_level(body: str) -> list[str]:
    parts, depth, start, escaped = [], 0, 0, False
    for i, ch in enumerate(body):
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == "|" and depth == 0:
            parts.append(body[start:i])
            start = i + 1
    parts.append(body[start:])
    return parts


def alternatives(pattern: str) -> list[str]:
    """Split ``^(a|b|c)$`` (or ``a|b``) into anchored single-alternative patterns."""
    head = "^" if pattern.startswith("^") else ""
    tail = "$" if pattern.endswith("$") and not pattern.endswith("\\$") else ""
    body = pattern[len(head) : len(pattern) - len(tail)]
    if body.startswith("(") and body.endswith(")") and len(_split_top_level(body)) == 1:
        inner = body[1:-1]
        if len(_split_top_level(inner)) > 1:
            body = inner
    return [f"{head}(?:{alt}){tail}" for alt in _split_top_level(body)]


def dead_alternatives(pattern: str, tracked: list[str]) -> list[str]:
    return [alt for alt in alternatives(pattern) if not any(re.search(alt, path) for path in tracked)]


def missing_entry_paths(entry: str, root: Path) -> list[str]:
    """Repository paths named by an entry (scripts, ``-m scripts.x`` modules) that do not exist."""
    argv = shlex.split(entry)
    named: list[str] = []
    for i, token in enumerate(argv):
        if token.startswith((".venv/", "-")) or "=" in token or "*" in token:
            continue
        if i > 0 and argv[i - 1] == "--rules":  # rule selectors (composer/*, meta.x), not paths
            continue
        if i > 0 and argv[i - 1] == "-m":
            if token.startswith("scripts."):
                named.append(token.replace(".", "/") + ".py")
            continue
        if "/" in token and not token.startswith("/"):
            named.append(token.rstrip("/"))
    return [path for path in named if not (root / path).exists()]


@pytest.fixture(scope="module")
def tracked() -> list[str]:
    return _tracked()


@pytest.fixture(scope="module")
def hooks() -> list[dict[str, Any]]:
    return _hooks(yaml.safe_load(CONFIG.read_text(encoding="utf-8")))


def test_every_files_alternative_has_a_known_positive(hooks: list[dict[str, Any]], tracked: list[str]) -> None:
    dead = {
        hook["id"]: d
        for hook in hooks
        if "files" in hook and (d := [alt for alt in dead_alternatives(hook["files"], tracked) if (hook["id"], alt) not in EXPECTED_ABSENT])
    }
    assert dead == {}, f"files: alternatives matching no tracked path: {dead}"


def test_expected_absent_entries_are_live(hooks: list[dict[str, Any]]) -> None:
    live = {(hook["id"], alt) for hook in hooks if "files" in hook for alt in alternatives(hook["files"])}
    stale = sorted(set(EXPECTED_ABSENT) - live)
    assert stale == [], f"EXPECTED_ABSENT names alternatives no longer in the config: {stale}"


def test_every_entry_path_exists(hooks: list[dict[str, Any]]) -> None:
    missing = {hook["id"]: m for hook in hooks if (m := missing_entry_paths(hook["entry"], REPO))}
    assert missing == {}, f"entries naming paths that do not exist: {missing}"


def test_the_instrument_sees_the_hooks(hooks: list[dict[str, Any]], tracked: list[str]) -> None:
    """Positive control: the loops above iterate real hooks with real patterns."""
    assert len([h for h in hooks if "files" in h]) >= 10
    assert len(tracked) > 1000
    contracts = next(h for h in hooks if h["id"] == "check-contracts")
    assert len(alternatives(contracts["files"])) == 6


# --- mutation controls: each instrument must go red on the defect it exists for ---


def test_a_dead_alternative_is_reported(tracked: list[str]) -> None:
    pattern = r"^(src/elspeth/core/config\.py|src/elspeth/web/sessions/routes\.py)$"
    assert dead_alternatives(pattern, tracked) == [r"^(?:src/elspeth/web/sessions/routes\.py)$"]


def test_nested_groups_split_only_at_top_level(tracked: list[str]) -> None:
    pattern = r"^(src/elspeth/contracts/.*\.py|scripts/(check_contracts|nope_missing)\.py)$"
    assert alternatives(pattern) == [r"^(?:src/elspeth/contracts/.*\.py)$", r"^(?:scripts/(check_contracts|nope_missing)\.py)$"]
    assert dead_alternatives(pattern, tracked) == []


def test_a_moved_entry_script_is_reported() -> None:
    assert missing_entry_paths(".venv/bin/python scripts/cicd/no_such_gate.py --check", REPO) == ["scripts/cicd/no_such_gate.py"]
    assert missing_entry_paths(".venv/bin/python -m scripts.no_such_module", REPO) == ["scripts/no_such_module.py"]
    assert missing_entry_paths(".githooks/no-such-hook", REPO) == [".githooks/no-such-hook"]
    assert missing_entry_paths(".venv/bin/python -m scripts.check_contracts", REPO) == []
    # Rule selectors are not paths.
    assert (
        missing_entry_paths(
            "env PYTHONPATH=x .venv/bin/python -m elspeth_lints.core.cli check --rules 'composer/*' --root src/elspeth", REPO
        )
        == []
    )


def test_check_contracts_fires_on_contracts_and_not_on_ordinary_source(hooks: list[dict[str, Any]]) -> None:
    """The narrowed trigger: contract and settings changes, not every src edit."""
    pattern = next(h for h in hooks if h["id"] == "check-contracts")["files"]
    for path in ("src/elspeth/contracts/__init__.py", "src/elspeth/core/config.py", "config/cicd/contracts-whitelist.yaml"):
        assert re.search(pattern, path), path
    for path in ("src/elspeth/engine/orchestrator/core.py", "src/elspeth/web/app.py"):
        assert not re.search(pattern, path), path
