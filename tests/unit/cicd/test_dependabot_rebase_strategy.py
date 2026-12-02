"""Dependabot must not rebase its pull requests on its own.

Each rebase of an update pull request starts a full CI run on the shared
self-hosted runners. With the default strategy, a merge to main that
conflicts with open update pull requests rebases all of them at once, so
their CI competes with the main branch's own post-merge CI. A maintainer
refreshes one pull request on demand by commenting "@dependabot rebase".
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPENDABOT = REPO_ROOT / ".github" / "dependabot.yml"


def _updates() -> list[dict[str, Any]]:
    config = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))
    assert isinstance(config, dict)
    updates = config["updates"]
    assert isinstance(updates, list)
    assert updates, "dependabot.yml declares no update entries"
    return updates


def test_every_dependabot_entry_disables_automatic_rebase() -> None:
    not_disabled = [
        (entry["package-ecosystem"], entry["directory"], entry.get("rebase-strategy"))
        for entry in _updates()
        if entry.get("rebase-strategy") != "disabled"
    ]
    assert not_disabled == []
