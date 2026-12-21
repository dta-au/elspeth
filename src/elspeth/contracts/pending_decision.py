"""Reference to the original error decision on a durable sink handoff."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import TypedDict

from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json


class PendingDecisionKind(StrEnum):
    TRANSFORM_ERROR = "transform_error"
    TRANSFORM_EXCEPTION = "transform_exception"
    BATCH = "batch"
    GATE_DIVERT = "gate_divert"
    SOURCE_QUARANTINE = "source_quarantine"
    EXPANSION_REFUSAL = "expansion_refusal"


@dataclass(frozen=True, slots=True)
class PendingDecisionRef:
    """Reference an error and its attempt, a batch, a route, or a successful opener.

    A batch member is identified by the work item's token. A row error needs
    both keys because its error record alone does not identify the attempt.
    """

    kind: PendingDecisionKind
    reference_id: str
    state_id: str | None = None

    def __post_init__(self) -> None:
        if type(self.kind) is not PendingDecisionKind or type(self.reference_id) is not str or not self.reference_id.strip():
            raise AuditIntegrityError("Invalid pending sink decision reference")
        if self.kind in (PendingDecisionKind.TRANSFORM_ERROR, PendingDecisionKind.TRANSFORM_EXCEPTION):
            if type(self.state_id) is not str or not self.state_id.strip():
                raise AuditIntegrityError("Missing transform decision state")
        elif self.state_id is not None:
            raise AuditIntegrityError("Unexpected state on pending sink decision")


class PendingDecisionColumns(TypedDict):
    pending_decision_kind: str | None
    pending_decision_ref: str | None
    pending_decision_state_id: str | None


def pending_decision_columns(decision: PendingDecisionRef | None) -> PendingDecisionColumns:
    if decision is None:
        return {"pending_decision_kind": None, "pending_decision_ref": None, "pending_decision_state_id": None}
    if type(decision) is not PendingDecisionRef:
        raise AuditIntegrityError("Invalid pending sink decision")
    return {
        "pending_decision_kind": decision.kind.value,
        "pending_decision_ref": decision.reference_id,
        "pending_decision_state_id": decision.state_id,
    }


def read_pending_decision(kind: str | None, reference_id: str | None, state_id: str | None) -> PendingDecisionRef | None:
    if kind is None and reference_id is None and state_id is None:
        return None
    if type(kind) is not str or type(reference_id) is not str or (state_id is not None and type(state_id) is not str):
        raise AuditIntegrityError("Incomplete pending sink decision")
    if kind not in PendingDecisionKind:
        raise AuditIntegrityError("Unknown pending sink decision")
    return PendingDecisionRef(PendingDecisionKind(kind), reference_id, state_id)


class PendingParkContext(TypedDict, total=False):
    """Original journal fields for a barrier, source, or individual sink park."""

    barrier_key: str
    consumed_count: int
    late_arrival_token_ids: list[str]
    reason: str
    source_reason_hash: str
    pending_decision_sha256: str


def pending_decision_context(
    context: PendingParkContext | None,
    *,
    pending_decision: PendingDecisionRef | None,
    sink_name: str | None,
    outcome: str | None,
    path: str | None,
    error_hash: str | None,
    error_message: str | None,
) -> PendingParkContext | None:
    """Bind the full parked failure to the original scheduler transition.

    Its event already binds the run, token, attempt and work item. Keep the
    diagnostic in one place. The event need only preserve a digest.
    """
    if context is not None and "pending_decision_sha256" in context:
        raise AuditIntegrityError("Duplicate pending sink decision evidence")
    if outcome == TerminalOutcome.SUCCESS:
        if path not in (TerminalPath.DEFAULT_FLOW, TerminalPath.GATE_ROUTED, TerminalPath.COALESCED):
            raise AuditIntegrityError("Invalid pending sink outcome/path pair")
        if any(value is not None for value in (pending_decision, error_message, error_hash)):
            raise AuditIntegrityError("Successful pending sink carries error evidence")
        return context
    if (
        outcome != TerminalOutcome.FAILURE
        or type(pending_decision) is not PendingDecisionRef
        or not sink_name
        or not error_hash
        or type(error_message) is not str
    ):
        raise AuditIntegrityError("Incomplete pending sink error evidence")
    expected = (
        TerminalPath.QUARANTINED_AT_SOURCE
        if pending_decision.kind is PendingDecisionKind.SOURCE_QUARANTINE
        else TerminalPath.ON_ERROR_ROUTED
    )
    if path != expected:
        raise AuditIntegrityError("Pending sink decision and outcome/path pair disagree")
    material = canonical_json(
        {
            **pending_decision_columns(pending_decision),
            "sink_name": sink_name,
            "outcome": outcome,
            "path": path,
            "error_hash": error_hash,
            "error_message": error_message,
        }
    )
    merged: PendingParkContext = {} if context is None else context.copy()
    merged["pending_decision_sha256"] = sha256(material.encode("utf-8")).hexdigest()
    return merged
