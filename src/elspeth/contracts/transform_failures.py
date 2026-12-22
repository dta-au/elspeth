"""Rows whose transform failed, as the command line and the web results report them."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from elspeth.contracts.errors import TransformErrorCategory
from elspeth.contracts.freeze import freeze_fields


@dataclass(frozen=True, slots=True)
class TransformFailureRow:
    row_id: str
    source_row_index: int
    token_id: str
    node_id: str
    reason: TransformErrorCategory


@dataclass(frozen=True, slots=True)
class TransformFailureDetailsError:
    """Only fixed reader diagnostics may leave the audit boundary."""

    message: Literal["Invalid transform failure details in the audit record.", "Missing or invalid source position in the audit record."]
    error_type: Literal["AuditIntegrityError"] = "AuditIntegrityError"


@dataclass(frozen=True, slots=True)
class TransformFailureSummary:
    total: int
    counts: Mapping[tuple[str, TransformErrorCategory], int]
    rows: tuple[TransformFailureRow, ...]
    error: TransformFailureDetailsError | None = None

    def __post_init__(self) -> None:
        freeze_fields(self, "counts")
        if self.error is not None:
            if self.counts or self.rows:
                raise ValueError("Unreadable failure details cannot carry partial reasons or rows")
        elif self.total != sum(self.counts.values()):
            raise ValueError("Transform reason counts must reconcile with the terminal token count")
