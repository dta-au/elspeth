"""Temporary planted site for the admission gate check (reverted next)."""

from __future__ import annotations

from typing import Any


def planted(ctx: Any) -> bool:
    return ctx.shutdown_event is not None and ctx.shutdown_event.is_set()
