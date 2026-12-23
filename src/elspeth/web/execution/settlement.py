"""Typed decisions of a recovery pass: a final user outcome, or no decision yet."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Literal

from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.web.coordination.contracts import RecoveryRequiredReason
from elspeth.web.execution.envelope import EnvelopeRecoveryReason


class RecoveryDeferralCause(StrEnum):
    """Why a recovery pass could not decide a run. Logged only; never stored."""

    AUDIT_STORE_UNANSWERED = "audit_store_unanswered"


class RunRecoveryDeferred(Exception):
    """This run cannot be decided now: the next pass looks at it again.

    The one outcome of a recovery pass that decides nothing. Raise it from the
    pass's own call stack for a run whose evidence cannot be read at this
    moment; the pass releases the run, carries on with the other runs and does
    not count the run as a failure of the pass. What the pass had already
    written for that run stands, an abandon in the audit record included: the
    next pass starts from there. Never raise it from a task the lease owns:
    the lease records such an error as a failure of its own. A condition that
    the next pass cannot outlive is not this outcome: it needs a settlement or
    its own error.
    """

    def __init__(self, cause: RecoveryDeferralCause) -> None:
        self.cause = cause
        super().__init__(f"Run recovery deferred to the next pass: {cause.value}")


class RecoverySettlementKind(StrEnum):
    INTERRUPTED_MID_READ = "interrupted_mid_read"
    BUILD_CHANGED = "build_changed"
    RUNTIME_CHANGED = "runtime_changed"
    ENGINE_CANNOT_CONTINUE = "engine_cannot_continue"
    CONTINUATIONS_USED_UP = "continuations_used_up"


WRITTEN_AGAIN = "Rows that were already written stay in the output, and a new run writes them again."
NOTHING_WRITTEN = "No rows were written to the output."


@dataclass(frozen=True)
class RecoverySettlement:
    kind: RecoverySettlementKind
    reason: RecoveryRequiredReason
    message: str
    abandon_running: bool

    def told_with(self, *, rows_written: bool) -> RecoverySettlement:
        """This settlement with what its user finds in the output; every message asks for a new run, which starts from the beginning."""
        return replace(self, message=f"{self.message} {WRITTEN_AGAIN if rows_written else NOTHING_WRITTEN}")


MID_READ = RecoverySettlement(
    kind=RecoverySettlementKind.INTERRUPTED_MID_READ,
    reason=RecoveryRequiredReason.INCOMPLETE_SOURCE,
    message="This run was interrupted while reading its input. Its output is missing or incomplete. Run it again.",
    abandon_running=True,
)
BUILD_CHANGED_IMPLEMENTATION = RecoverySettlement(
    kind=RecoverySettlementKind.BUILD_CHANGED,
    reason=RecoveryRequiredReason.IMPLEMENTATION_DRIFT,
    message="ELSPETH was updated while this run was in progress, and the run cannot continue on the new version; run it again.",
    abandon_running=True,
)
# Schema, protocol and deployment generations change only with an ELSPETH
# upgrade, so they say "ELSPETH was updated" like an implementation change.
BUILD_CHANGED_GENERATION = RecoverySettlement(
    kind=RecoverySettlementKind.BUILD_CHANGED,
    reason=RecoveryRequiredReason.GENERATION_DRIFT,
    message=BUILD_CHANGED_IMPLEMENTATION.message,
    abandon_running=True,
)
# The interpreter or host platform changed (``current_runtime_fingerprint``),
# which need not be an ELSPETH upgrade: cause-neutral text, and the stored
# reason base already wrote for this refusal.
RUNTIME_CHANGED = RecoverySettlement(
    kind=RecoverySettlementKind.RUNTIME_CHANGED,
    reason=RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
    message="The runtime environment changed while this run was in progress, and the run cannot continue; run it again.",
    abandon_running=True,
)

# The engine refused to resume although the envelope's build check had just
# passed (its checkpoint, topology, canonical version or a plugin no longer
# matches). That need not be an ELSPETH update, so the text names only what is
# known, with the stored reason base already wrote for this refusal.
ENGINE_CANNOT_CONTINUE = RecoverySettlement(
    kind=RecoverySettlementKind.ENGINE_CANNOT_CONTINUE,
    reason=RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
    message=(
        "This run cannot continue from where it stopped, because its saved progress no longer matches the pipeline as it "
        "would now run; run it again."
    ),
    abandon_running=True,
)

# Recovery continued the run as often as it may and it still did not end. What
# stopped it each time is in the operator log, not known here, so the stored
# reason is the existing ``unknown`` and the text names only what is known.
CONTINUATIONS_USED_UP = RecoverySettlement(
    kind=RecoverySettlementKind.CONTINUATIONS_USED_UP,
    reason=RecoveryRequiredReason.UNKNOWN,
    message="This run was continued several times but could not finish, so it was stopped; run it again.",
    abandon_running=True,
)

DriftCause = EnvelopeRecoveryReason | ResumeRefusalCause

_DRIFT_SETTLEMENTS: dict[DriftCause, RecoverySettlement] = {
    EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED: BUILD_CHANGED_IMPLEMENTATION,
    EnvelopeRecoveryReason.RUNTIME_CHANGED: RUNTIME_CHANGED,
    ResumeRefusalCause.ENGINE_VERSION_CHANGED: BUILD_CHANGED_IMPLEMENTATION,
    ResumeRefusalCause.RUNTIME_VAL_MANIFEST_CHANGED: ENGINE_CANNOT_CONTINUE,
    ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED: ENGINE_CANNOT_CONTINUE,
    ResumeRefusalCause.CANONICAL_VERSION_CHANGED: ENGINE_CANNOT_CONTINUE,
    ResumeRefusalCause.CHECKPOINT_FORMAT_INCOMPATIBLE: ENGINE_CANNOT_CONTINUE,
    ResumeRefusalCause.CHECKPOINT_TOPOLOGY_CHANGED: ENGINE_CANNOT_CONTINUE,
    EnvelopeRecoveryReason.DEPLOYMENT_CHANGED: BUILD_CHANGED_GENERATION,
    EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE: BUILD_CHANGED_GENERATION,
    EnvelopeRecoveryReason.PROTOCOL_INCOMPATIBLE: BUILD_CHANGED_GENERATION,
}


def select_recovery_settlement(*, sources_complete: bool | None, cause: DriftCause | None, user_intent: bool) -> RecoverySettlement | None:
    """Apply mid-read precedence; an unknown cause never means build drift."""
    if user_intent:
        return None
    if sources_complete is False:
        return MID_READ
    if cause is None:
        return None
    return _DRIFT_SETTLEMENTS.get(cause)


SettlementGate = Literal["stopped_by_system"]
STOPPED_BY_SYSTEM: SettlementGate = "stopped_by_system"


def stored_recovery_settlement(*, status: str, cancellation_source: str | None) -> SettlementGate | None:
    """Whether recovery settled this run; its stored ``error`` says why.

    One gate value, not a per-reason type: ``recovery_required_reason`` cannot
    tell a mid-read interruption from an unavailable retained input (both store
    ``incomplete_source``), so a typed value derived from it could contradict
    the message. Typed per-reason values need their own column (deferred).
    Only the settlement writer stores ``cancellation_source='reconciler'``.
    """
    if status == "cancelled" and cancellation_source == "reconciler":
        return STOPPED_BY_SYSTEM
    return None
