"""Typed decisions of a recovery pass: a final user outcome, or no decision yet."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType

from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.errors import AuditIntegrityError, WriteLockHeldError
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.binding import PayloadBindingError, PayloadIdentityCorruptError
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.files import PayloadUnavailableError
from elspeth.core.payload_ledger.provisioning import PayloadProvisioningError, PayloadRootPopulatedError, PayloadRootUnreadableError
from elspeth.web.coordination.contracts import CancellationSource, RecoveryRequiredReason, RunSagaState
from elspeth.web.execution.envelope import EnvelopeRecoveryReason
from elspeth.web.execution.retained_inputs import RetainedInputStoreAway
from elspeth.web.execution.schemas import RunHold as RunHold
from elspeth.web.execution.schemas import SettlementGate
from elspeth.web.sessions.protocol import SESSION_TERMINAL_RUN_STATUS_VALUES, RunRecord


def waits_for_its_repair(error: BaseException) -> bool:
    """Whether a continuation met what a person or a little time puts right.

    It does not use up the run's continuations, however long it lasts. Content
    that is truly gone (``MissingPayloadError``) is not here, and neither is
    any other refusal of the payload ledger: those are counted, so that the run
    ends. Any ``AuditIntegrityError`` waits, whatever it says: a run with a
    damaged record is set aside until its user cancels it or an administrator
    abandons it.
    """
    return isinstance(
        error,
        (
            # The run's own record is damaged, or the audit store's write lock is held.
            AuditIntegrityError,
            WriteLockHeldError,
            # The payload folder is away, cannot be used, or is not the one of this audit store.
            PayloadBindingError,
            PayloadIdentityCorruptError,
            PayloadProvisioningError,
            PayloadRootPopulatedError,
            PayloadRootUnreadableError,
            # The payload store is busy: a lock or a deadline.
            PayloadContentionError,
            PayloadDeadlineError,
            # The payload store gave no answer.
            PayloadCommitUnknown,
            PayloadUnavailableError,
            # The store of the kept inputs gave no answer.
            RetainedInputStoreAway,
        ),
    )


class RecoveryDeferralCause(StrEnum):
    """Why a recovery pass left a run undecided for the next one. Never stored."""

    AUDIT_STORE_UNANSWERED = "audit_store_unanswered"
    SESSION_STORE_UNANSWERED = "session_store_unanswered"
    POOL_UNANSWERED = "pool_unanswered"
    STORE_WRITE_REFUSED = "store_write_refused"
    # The run's kept input, its output or the payload folder could not be read at this moment.
    FILE_STORE_UNANSWERED = "file_store_unanswered"
    # The pass lost its session lease while it worked on the run.
    SESSION_LEASE_LOST = "session_lease_lost"
    # A credential or a key that the run was admitted with is missing now.
    SECRET_UNAVAILABLE = "secret_unavailable"
    # The visit itself failed. Never raised as a deferral: the pass records it for any other error of one run.
    VISIT_FAILED = "visit_failed"


class RecoveryPassOwner:
    """Marks the observations of one recovery pass; compared by identity only."""

    __slots__ = ()


DEFERRAL_HOLDS: Mapping[RecoveryDeferralCause, RunHold | None] = MappingProxyType(
    {
        RecoveryDeferralCause.AUDIT_STORE_UNANSWERED: "storage",
        RecoveryDeferralCause.SESSION_STORE_UNANSWERED: "storage",
        RecoveryDeferralCause.POOL_UNANSWERED: "storage",
        RecoveryDeferralCause.STORE_WRITE_REFUSED: "storage",
        RecoveryDeferralCause.FILE_STORE_UNANSWERED: "storage",
        RecoveryDeferralCause.SESSION_LEASE_LOST: None,
        RecoveryDeferralCause.SECRET_UNAVAILABLE: "access",
        RecoveryDeferralCause.VISIT_FAILED: "waiting",
    }
)


def hold_that_applies(run: RunRecord, observed: RunHold | None) -> RunHold | None:
    """Project a local observation only while it applies to the loaded run."""
    if run.status in SESSION_TERMINAL_RUN_STATUS_VALUES:
        return None
    if run.cancel_requested_at is not None:
        return "storage" if observed == "storage" else None
    if run.saga_state is RunSagaState.RECOVERY_REQUIRED:
        return "cannot_continue"
    return observed


class RunRecoveryDeferred(Exception):
    """This run cannot be decided now: the next pass looks at it again.

    The one outcome of a recovery pass that decides nothing. Raise it from the
    pass's own call stack for a run whose evidence cannot be read, or whose
    credential is missing, at this moment; the pass releases the run and
    carries on with the other runs. What the pass had already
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
    POLICY_CHANGED = "policy_changed"
    BINDING_CHANGED = "binding_changed"
    SECRET_CHANGED = "secret_changed"
    RATE_LIMITS_CHANGED = "rate_limits_changed"
    SETTINGS_CHANGED = "settings_changed"
    PROGRESS_UNUSABLE = "progress_unusable"
    ENDED_IN_AUDIT = "ended_in_audit"


WRITTEN_AGAIN = "Rows that were already written stay in the output, and a new run writes them again."
NOTHING_WRITTEN = "No rows were written to the output."
UPDATE_REASONS = (EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED, EnvelopeRecoveryReason.DEPLOYMENT_CHANGED)


@dataclass(frozen=True)
class RecoverySettlement:
    kind: RecoverySettlementKind
    reason: RecoveryRequiredReason
    message: str
    abandon_running: bool
    source: CancellationSource = CancellationSource.RECONCILER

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
# The interpreter, machine type or C library changed (``current_runtime_fingerprint``),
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
# The next six compare what the run was admitted with against what the server
# offers now, or find that the saved progress cannot be used. Nobody asks again
# with the old values, so each has an ending. The reasons are the ones the
# recovery-required mark stores for the same refusals. The first two compare all
# that the server offers, with every plugin's version and source, so an upgrade
# or a key that this run does not use differs too: their texts name no cause.
POLICY_CHANGED = RecoverySettlement(
    kind=RecoverySettlementKind.POLICY_CHANGED,
    reason=RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
    message=("The plugins or rules of this server are not the ones that this run began with, and the run cannot continue; run it again."),
    abandon_running=True,
)
BINDING_CHANGED = RecoverySettlement(
    kind=RecoverySettlementKind.BINDING_CHANGED,
    reason=RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
    message=(
        "The connections or credentials that are available to this run are not the same as when it began, and the run cannot "
        "continue; run it again."
    ),
    abandon_running=True,
)
SECRET_CHANGED = RecoverySettlement(
    kind=RecoverySettlementKind.SECRET_CHANGED,
    reason=RecoveryRequiredReason.SECRET_VERSION_UNAVAILABLE,
    message=(
        "A secret that this run uses was changed while the run was in progress, and a run keeps to the version it started "
        "with; run it again."
    ),
    abandon_running=True,
)
RATE_LIMITS_CHANGED = RecoverySettlement(
    kind=RecoverySettlementKind.RATE_LIMITS_CHANGED,
    reason=RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
    message=(
        "The rate limits for this run's external calls changed while it was in progress, and the run cannot continue under "
        "other limits; run it again."
    ),
    abandon_running=True,
)
SETTINGS_CHANGED = RecoverySettlement(
    kind=RecoverySettlementKind.SETTINGS_CHANGED,
    reason=RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
    message=(
        "The settings of this server that are recorded with a run are not the ones that this run began with, and the run "
        "cannot continue; run it again."
    ),
    abandon_running=True,
)
PROGRESS_UNUSABLE = RecoverySettlement(
    kind=RecoverySettlementKind.PROGRESS_UNUSABLE,
    reason=RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
    message="This run cannot continue from the progress that it saved before it was interrupted; run it again.",
    abandon_running=True,
)
# The audit record says that a recovery pass or the command line took the run
# over and ended it, and the session was not told. The cause is not recorded there.
ENDED_IN_AUDIT = RecoverySettlement(
    kind=RecoverySettlementKind.ENDED_IN_AUDIT,
    reason=RecoveryRequiredReason.UNKNOWN,
    message="This run was interrupted and then ended, and it cannot be continued here; run it again.",
    abandon_running=False,
)


class RecoveryWait(StrEnum):
    """Why a refusal has no ending of its own, and what ends the wait.

    A running or queued run refused for such a cause is marked
    recovery-required, except one that waits for a secret. No later pass visits
    a marked run, and only its user's cancel ends it.
    """

    # A credential or a key is missing now. Nothing is written for the run:
    # each pass looks again and continues it once the credential is back.
    FOR_THE_SECRET = "for_the_secret"
    # Ending the run could be wrong: a source that is away can come back, a
    # remote effect may have happened, a damaged record must be looked at, and
    # a run of another principal is not this one's to end.
    FOR_THE_USER = "for_the_user"
    # The run has ended, or another process owns or has moved it. Its observed
    # state decides it before this cause is asked. Met all the same, it leaves a
    # run whose leader is alive to the next pass, and marks any other running run.
    FOR_THE_RUNS_OWN_STATE = "for_the_runs_own_state"
    # Raised at admission, or by a command line resume, abandon or export,
    # never while the web recovers a run.
    NOT_MET_BY_RECOVERY = "not_met_by_recovery"


DriftCause = EnvelopeRecoveryReason | ResumeRefusalCause

# One decision for every cause. A new member of either enum has none until it
# is added here; the settlement tests compare the two.
_RECOVERY_DECISIONS: Mapping[DriftCause, RecoverySettlement | RecoveryWait] = MappingProxyType(
    {
        EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED: BUILD_CHANGED_IMPLEMENTATION,
        EnvelopeRecoveryReason.DEPLOYMENT_CHANGED: BUILD_CHANGED_GENERATION,
        EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE: BUILD_CHANGED_GENERATION,
        EnvelopeRecoveryReason.PROTOCOL_INCOMPATIBLE: BUILD_CHANGED_GENERATION,
        EnvelopeRecoveryReason.RUNTIME_CHANGED: RUNTIME_CHANGED,
        EnvelopeRecoveryReason.POLICY_CHANGED: POLICY_CHANGED,
        EnvelopeRecoveryReason.BINDING_CHANGED: BINDING_CHANGED,
        EnvelopeRecoveryReason.SECRET_VERSION_CHANGED: SECRET_CHANGED,
        EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE: RecoveryWait.FOR_THE_SECRET,
        EnvelopeRecoveryReason.SOURCE_UNAVAILABLE: RecoveryWait.FOR_THE_USER,
        EnvelopeRecoveryReason.PRINCIPAL_CHANGED: RecoveryWait.FOR_THE_USER,
        EnvelopeRecoveryReason.INVALID_ENVELOPE: RecoveryWait.FOR_THE_USER,
        EnvelopeRecoveryReason.LITERAL_CREDENTIAL: RecoveryWait.NOT_MET_BY_RECOVERY,
        EnvelopeRecoveryReason.ENVIRONMENT_REFERENCE: RecoveryWait.NOT_MET_BY_RECOVERY,
        # Every admission writes the run as eligible; no code path writes the opposite.
        EnvelopeRecoveryReason.AUTOMATIC_RECOVERY_INELIGIBLE: RecoveryWait.NOT_MET_BY_RECOVERY,
        ResumeRefusalCause.ENGINE_VERSION_CHANGED: BUILD_CHANGED_IMPLEMENTATION,
        ResumeRefusalCause.RUNTIME_VAL_MANIFEST_CHANGED: ENGINE_CANNOT_CONTINUE,
        ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED: ENGINE_CANNOT_CONTINUE,
        ResumeRefusalCause.CANONICAL_VERSION_CHANGED: ENGINE_CANNOT_CONTINUE,
        ResumeRefusalCause.CHECKPOINT_FORMAT_INCOMPATIBLE: ENGINE_CANNOT_CONTINUE,
        ResumeRefusalCause.CHECKPOINT_TOPOLOGY_CHANGED: ENGINE_CANNOT_CONTINUE,
        ResumeRefusalCause.RATE_LIMIT_POLICY_CHANGED: RATE_LIMITS_CHANGED,
        ResumeRefusalCause.RUN_SETTINGS_CHANGED: SETTINGS_CHANGED,
        ResumeRefusalCause.CHECKPOINT_MISSING: PROGRESS_UNUSABLE,
        ResumeRefusalCause.CHECKPOINT_FORMAT_MISSING: PROGRESS_UNUSABLE,
        ResumeRefusalCause.GROUP_UNSATISFIABLE: PROGRESS_UNUSABLE,
        ResumeRefusalCause.LEADER_LIVE: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
        ResumeRefusalCause.RUN_NOT_FOUND: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
        ResumeRefusalCause.RUN_TERMINAL: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
        ResumeRefusalCause.RUN_NOT_RUNNING: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
        ResumeRefusalCause.RUN_NOT_FINALIZED: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
        ResumeRefusalCause.NON_LIVE_RUN: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
        ResumeRefusalCause.TERMINAL_STATUS_CHANGED: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
        ResumeRefusalCause.CHECKPOINT_NOT_LATEST: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
        ResumeRefusalCause.FIRST_EFFECT_BOUNDARY_CROSSED: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
        # Recovery settles a run whose sources are not read to the end as an
        # interrupted read, before any cause is asked.
        ResumeRefusalCause.SOURCE_NOT_EXHAUSTED: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
        # Only another service or the command line is refused so; recovery resumes as the admitting service.
        ResumeRefusalCause.RUN_OWNED_BY_ADMITTING_SERVICE: RecoveryWait.NOT_MET_BY_RECOVERY,
        ResumeRefusalCause.NO_RECORDED_WORK: RecoveryWait.NOT_MET_BY_RECOVERY,
        ResumeRefusalCause.EXPORT_ALREADY_COMPLETED: RecoveryWait.NOT_MET_BY_RECOVERY,
        ResumeRefusalCause.RUN_RECORD_DAMAGED: RecoveryWait.NOT_MET_BY_RECOVERY,
    }
)


def select_recovery_settlement(
    *, sources_complete: bool | None, cause: DriftCause | None, user_intent: bool, before_start: bool = False
) -> RecoverySettlement | None:
    """Apply mid-read precedence; a cause without an ending selects none."""
    if user_intent:
        return None
    if sources_complete is False:
        return MID_READ
    if cause is None:
        return None
    decision = _RECOVERY_DECISIONS[cause]
    if before_start and cause in UPDATE_REASONS and isinstance(decision, RecoverySettlement):
        return replace(
            decision,
            message="Not started. ELSPETH was updated before this run began, and nothing was processed. Start it again.",
            source=CancellationSource.OPERATOR,
            abandon_running=False,
        )
    return decision if isinstance(decision, RecoverySettlement) else None


def waits_for_a_secret(cause: DriftCause) -> bool:
    """Whether recovery leaves a run refused for ``cause`` as it is and looks at it again in the next pass."""
    return _RECOVERY_DECISIONS[cause] is RecoveryWait.FOR_THE_SECRET


STOPPED_BY_SYSTEM: SettlementGate = "stopped_by_system"


def stored_recovery_settlement(*, status: str, cancellation_source: str | None) -> SettlementGate | None:
    """The stored source selects the presentation and the stored error explains it."""
    if status == "cancelled" and cancellation_source == CancellationSource.OPERATOR:
        return "not_started"
    if status == "cancelled" and cancellation_source == CancellationSource.RECONCILER:
        return STOPPED_BY_SYSTEM
    return None
