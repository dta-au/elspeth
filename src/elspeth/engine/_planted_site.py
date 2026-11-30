"""Temporary planted site for the admission gate check (reverted next)."""

from __future__ import annotations

from typing import Any


def planted(plugin: Any, rows: Any, ctx: Any) -> Any:
    return plugin.process(rows, ctx)
