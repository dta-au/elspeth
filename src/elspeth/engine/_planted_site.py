"""Temporary planted site for the admission gate check (reverted next)."""

from __future__ import annotations

from typing import Any


def planted(plugin: Any, ctx: Any) -> None:
    plugin.runtime_preflight(ctx)
