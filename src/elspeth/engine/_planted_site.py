"""Temporary planted site for the admission gate check (reverted next)."""

from __future__ import annotations

from typing import Any

from elspeth.engine.admission import AdmissionPermit as Ticket


def planted() -> Any:
    return Ticket()
