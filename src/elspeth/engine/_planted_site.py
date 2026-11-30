"""Temporary planted site for the admission gate check (reverted next)."""

from __future__ import annotations

from typing import Any

from elspeth.engine.admission import AdmissionPermit


def _invoke_planted(permit: AdmissionPermit, plugin: Any, rows: Any, ctx: Any) -> Any:
    permit.consume()
    return plugin.process(rows, ctx)
