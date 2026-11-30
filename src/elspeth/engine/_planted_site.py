"""Temporary planted site for the admission gate check (reverted next)."""

from __future__ import annotations

from typing import Any


def planted(scheduler: Any) -> Any:
    return scheduler.claim_ready()
