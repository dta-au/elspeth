"""Terminal failure counts and their bounded sample of source positions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from elspeth.contracts.diversion import OutputRefusalKind
from elspeth.contracts.errors import TransformErrorCategory
from elspeth.contracts.freeze import freeze_fields


class RowFailure(StrEnum):
    """Terminal reasons outside the transform verdict vocabulary."""

    SOURCE = "source_validation_failed"
    STEP_OMITTED = "step_omitted_row"
    GATE = "gate_evaluation_failed"
    UNROUTED = "unrouted"
    OUTPUT_TYPE = OutputRefusalKind.WRONG_TYPE.value
    OUTPUT_MISSING = OutputRefusalKind.MISSING_FIELD.value
    OUTPUT_SCHEMA = OutputRefusalKind.SCHEMA.value
    OUTPUT_ENCODING = OutputRefusalKind.ENCODING.value
    OUTPUT_CONSTRAINT = OutputRefusalKind.CONSTRAINT.value
    OUTPUT_REJECTED = OutputRefusalKind.REJECTED.value


type CompletionReason = TransformErrorCategory | RowFailure


@dataclass(frozen=True, slots=True)
class TransformFailureRow[Reason: CompletionReason = TransformErrorCategory]:
    row_id: str
    source_row_index: int
    token_id: str
    node_id: str
    reason: Reason


@dataclass(frozen=True, slots=True)
class TransformFailureDetailsError:
    """Only fixed reader diagnostics may leave the audit boundary."""

    message: Literal[
        "Invalid transform failure details in the audit record.",
        "Missing or invalid source position in the audit record.",
        "Invalid output failure details in the audit record.",
    ]
    error_type: Literal["AuditIntegrityError"] = "AuditIntegrityError"


@dataclass(frozen=True, slots=True)
class TransformFailureSummary[Reason: CompletionReason = TransformErrorCategory]:
    total: int
    counts: Mapping[tuple[str, Reason], int]
    rows: tuple[TransformFailureRow[Reason], ...]
    error: TransformFailureDetailsError | None = None

    def __post_init__(self) -> None:
        freeze_fields(self, "counts")
        if self.error is not None:
            if self.counts or self.rows:
                raise ValueError("Unreadable failure details cannot carry partial reasons or rows")
        elif self.total != sum(self.counts.values()):
            raise ValueError("Reason counts must reconcile with the terminal token count")


type CompletionSummary = TransformFailureSummary[CompletionReason]
