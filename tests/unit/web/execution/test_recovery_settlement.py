"""Recovery settlement decisions use typed refusal causes, not stored reason guesses."""

from dataclasses import replace

import pytest

from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError, WriteLockHeldError
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.payload_ledger.files import MissingPayloadError
from elspeth.web.coordination.contracts import CancellationSource, RecoveryRequiredReason
from elspeth.web.execution.envelope import EnvelopeRecoveryReason
from elspeth.web.execution.recovery import RecoveryObservation, should_settle_mid_read
from elspeth.web.execution.retained_inputs import RetainedInputStoreAway
from elspeth.web.execution.settlement import (
    _RECOVERY_DECISIONS,
    BINDING_CHANGED,
    BUILD_CHANGED_GENERATION,
    BUILD_CHANGED_IMPLEMENTATION,
    CONTINUATIONS_USED_UP,
    ENDED_IN_AUDIT,
    ENGINE_CANNOT_CONTINUE,
    MID_READ,
    POLICY_CHANGED,
    PROGRESS_UNUSABLE,
    RATE_LIMITS_CHANGED,
    RUNTIME_CHANGED,
    SECRET_CHANGED,
    SETTINGS_CHANGED,
    RecoverySettlement,
    RecoverySettlementKind,
    RecoveryWait,
    select_recovery_settlement,
    stored_recovery_settlement,
    waits_for_its_repair,
)


@pytest.mark.parametrize(
    ("cause", "reason", "kind"),
    [
        (EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED, RecoveryRequiredReason.IMPLEMENTATION_DRIFT, RecoverySettlementKind.BUILD_CHANGED),
        (EnvelopeRecoveryReason.RUNTIME_CHANGED, RecoveryRequiredReason.COMPATIBILITY_MISMATCH, RecoverySettlementKind.RUNTIME_CHANGED),
        (
            ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED,
            RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
            RecoverySettlementKind.ENGINE_CANNOT_CONTINUE,
        ),
        (
            ResumeRefusalCause.CANONICAL_VERSION_CHANGED,
            RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
            RecoverySettlementKind.ENGINE_CANNOT_CONTINUE,
        ),
        (
            ResumeRefusalCause.CHECKPOINT_FORMAT_INCOMPATIBLE,
            RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
            RecoverySettlementKind.ENGINE_CANNOT_CONTINUE,
        ),
        (
            ResumeRefusalCause.CHECKPOINT_TOPOLOGY_CHANGED,
            RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
            RecoverySettlementKind.ENGINE_CANNOT_CONTINUE,
        ),
        (EnvelopeRecoveryReason.DEPLOYMENT_CHANGED, RecoveryRequiredReason.GENERATION_DRIFT, RecoverySettlementKind.BUILD_CHANGED),
        (EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE, RecoveryRequiredReason.GENERATION_DRIFT, RecoverySettlementKind.BUILD_CHANGED),
        (EnvelopeRecoveryReason.PROTOCOL_INCOMPATIBLE, RecoveryRequiredReason.GENERATION_DRIFT, RecoverySettlementKind.BUILD_CHANGED),
        (EnvelopeRecoveryReason.POLICY_CHANGED, RecoveryRequiredReason.COMPATIBILITY_MISMATCH, RecoverySettlementKind.POLICY_CHANGED),
        (EnvelopeRecoveryReason.BINDING_CHANGED, RecoveryRequiredReason.COMPATIBILITY_MISMATCH, RecoverySettlementKind.BINDING_CHANGED),
        (
            EnvelopeRecoveryReason.SECRET_VERSION_CHANGED,
            RecoveryRequiredReason.SECRET_VERSION_UNAVAILABLE,
            RecoverySettlementKind.SECRET_CHANGED,
        ),
        (
            ResumeRefusalCause.RATE_LIMIT_POLICY_CHANGED,
            RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
            RecoverySettlementKind.RATE_LIMITS_CHANGED,
        ),
        (ResumeRefusalCause.CHECKPOINT_MISSING, RecoveryRequiredReason.COMPATIBILITY_MISMATCH, RecoverySettlementKind.PROGRESS_UNUSABLE),
        (
            ResumeRefusalCause.CHECKPOINT_FORMAT_MISSING,
            RecoveryRequiredReason.COMPATIBILITY_MISMATCH,
            RecoverySettlementKind.PROGRESS_UNUSABLE,
        ),
        (ResumeRefusalCause.GROUP_UNSATISFIABLE, RecoveryRequiredReason.COMPATIBILITY_MISMATCH, RecoverySettlementKind.PROGRESS_UNUSABLE),
    ],
)
def test_each_drift_cause_keeps_its_stored_reason(
    cause: EnvelopeRecoveryReason | ResumeRefusalCause, reason: RecoveryRequiredReason, kind: RecoverySettlementKind
) -> None:
    complete = select_recovery_settlement(sources_complete=True, cause=cause, user_intent=False)
    prepared = select_recovery_settlement(sources_complete=None, cause=cause, user_intent=False)
    mid_read = select_recovery_settlement(sources_complete=False, cause=cause, user_intent=False)
    assert complete is not None and complete.kind is kind
    assert complete.reason is reason and complete.abandon_running
    assert prepared is complete
    assert mid_read is MID_READ
    assert mid_read.kind is RecoverySettlementKind.INTERRUPTED_MID_READ
    assert mid_read.reason is RecoveryRequiredReason.INCOMPLETE_SOURCE


def test_run_manifest_refusals_select_their_own_settlement() -> None:
    expected = {
        "engine_version_changed": BUILD_CHANGED_IMPLEMENTATION,
        "runtime_val_manifest_changed": ENGINE_CANNOT_CONTINUE,
    }
    selected = {
        cause.value: select_recovery_settlement(sources_complete=True, cause=cause, user_intent=False)
        for cause in ResumeRefusalCause
        if cause.value in expected
    }
    assert selected == expected
    for cause in (ResumeRefusalCause.ENGINE_VERSION_CHANGED, ResumeRefusalCause.RUNTIME_VAL_MANIFEST_CHANGED):
        assert select_recovery_settlement(sources_complete=None, cause=cause, user_intent=False) is expected[cause.value]
        assert select_recovery_settlement(sources_complete=False, cause=cause, user_intent=False) is MID_READ
        assert select_recovery_settlement(sources_complete=True, cause=cause, user_intent=True) is None


# The causes that keep a run waiting on purpose, each with what ends the wait.
_WAITS = {
    EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE: RecoveryWait.FOR_THE_SECRET,
    EnvelopeRecoveryReason.SOURCE_UNAVAILABLE: RecoveryWait.FOR_THE_USER,
    EnvelopeRecoveryReason.PRINCIPAL_CHANGED: RecoveryWait.FOR_THE_USER,
    EnvelopeRecoveryReason.INVALID_ENVELOPE: RecoveryWait.FOR_THE_USER,
    EnvelopeRecoveryReason.LITERAL_CREDENTIAL: RecoveryWait.NOT_MET_BY_RECOVERY,
    EnvelopeRecoveryReason.ENVIRONMENT_REFERENCE: RecoveryWait.NOT_MET_BY_RECOVERY,
    EnvelopeRecoveryReason.AUTOMATIC_RECOVERY_INELIGIBLE: RecoveryWait.NOT_MET_BY_RECOVERY,
    ResumeRefusalCause.RUN_OWNED_BY_ADMITTING_SERVICE: RecoveryWait.NOT_MET_BY_RECOVERY,
    ResumeRefusalCause.NO_RECORDED_WORK: RecoveryWait.NOT_MET_BY_RECOVERY,
    ResumeRefusalCause.EXPORT_ALREADY_COMPLETED: RecoveryWait.NOT_MET_BY_RECOVERY,
    ResumeRefusalCause.RUN_RECORD_DAMAGED: RecoveryWait.NOT_MET_BY_RECOVERY,
    ResumeRefusalCause.LEADER_LIVE: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
    ResumeRefusalCause.RUN_NOT_FOUND: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
    ResumeRefusalCause.RUN_TERMINAL: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
    ResumeRefusalCause.RUN_NOT_RUNNING: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
    ResumeRefusalCause.RUN_NOT_FINALIZED: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
    ResumeRefusalCause.NON_LIVE_RUN: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
    ResumeRefusalCause.TERMINAL_STATUS_CHANGED: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
    ResumeRefusalCause.CHECKPOINT_NOT_LATEST: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
    ResumeRefusalCause.FIRST_EFFECT_BOUNDARY_CROSSED: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
    ResumeRefusalCause.SOURCE_NOT_EXHAUSTED: RecoveryWait.FOR_THE_RUNS_OWN_STATE,
}


def test_every_refusal_cause_has_an_ending_or_a_deliberate_wait() -> None:
    """A run refused for a cause without a decision would stay "running" and block its session unseen.

    A new cause fails here until ``_RECOVERY_DECISIONS`` says how it ends or
    what it waits for. The two enums share the table by string value, so equal
    values would hide one of them; the size shows that.
    """
    causes: list[EnvelopeRecoveryReason | ResumeRefusalCause] = [*EnvelopeRecoveryReason, *ResumeRefusalCause]
    assert set(_RECOVERY_DECISIONS) == set(causes)
    assert len(_RECOVERY_DECISIONS) == len(causes)
    assert {cause: decision for cause, decision in _RECOVERY_DECISIONS.items() if isinstance(decision, RecoveryWait)} == _WAITS
    for cause in causes:
        selected = select_recovery_settlement(sources_complete=True, cause=cause, user_intent=False)
        assert (selected is None) is (cause in _WAITS), cause


def test_the_endings_of_changed_settings_and_unusable_progress_say_what_happened_and_what_to_do() -> None:
    messages = {
        POLICY_CHANGED: "The plugins or rules of this server are not the ones that this run began with, and the run cannot "
        "continue; run it again.",
        BINDING_CHANGED: "The connections or credentials that are available to this run are not the same as when it began, "
        "and the run cannot continue; run it again.",
        ENDED_IN_AUDIT: "This run was interrupted and then ended, and it cannot be continued here; run it again.",
        SETTINGS_CHANGED: "The settings of this server that are recorded with a run are not the ones that this run began "
        "with, and the run cannot continue; run it again.",
        SECRET_CHANGED: "A secret that this run uses was changed while the run was in progress, and a run keeps to the "
        "version it started with; run it again.",
        RATE_LIMITS_CHANGED: "The rate limits for this run's external calls changed while it was in progress, and the run "
        "cannot continue under other limits; run it again.",
        PROGRESS_UNUSABLE: "This run cannot continue from the progress that it saved before it was interrupted; run it again.",
    }
    for settlement, message in messages.items():
        assert settlement.message == message


def test_non_drift_and_user_intent_keep_mid_read_precedence() -> None:
    assert select_recovery_settlement(sources_complete=True, cause=EnvelopeRecoveryReason.SOURCE_UNAVAILABLE, user_intent=False) is None
    assert select_recovery_settlement(sources_complete=False, cause=EnvelopeRecoveryReason.POLICY_CHANGED, user_intent=False) is MID_READ
    assert select_recovery_settlement(sources_complete=False, cause=EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED, user_intent=True) is None
    assert MID_READ.abandon_running
    assert select_recovery_settlement(sources_complete=False, cause=None, user_intent=False) is MID_READ


@pytest.mark.parametrize("cause", list(EnvelopeRecoveryReason))
def test_only_an_update_before_start_changes_the_ending(cause: EnvelopeRecoveryReason) -> None:
    begun = select_recovery_settlement(sources_complete=None, cause=cause, user_intent=False)
    queued = select_recovery_settlement(sources_complete=None, cause=cause, user_intent=False, before_start=True)
    assert select_recovery_settlement(sources_complete=None, cause=cause, user_intent=True, before_start=True) is None
    if cause not in (EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED, EnvelopeRecoveryReason.DEPLOYMENT_CHANGED):
        assert queued is begun
        return
    assert begun is (BUILD_CHANGED_IMPLEMENTATION if cause is EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED else BUILD_CHANGED_GENERATION)
    assert begun.source is CancellationSource.RECONCILER
    assert queued is not None and queued.source is CancellationSource.OPERATOR
    assert queued.reason is begun.reason and not queued.abandon_running
    assert queued.message == "Not started. ELSPETH was updated before this run began, and nothing was processed. Start it again."


@pytest.mark.parametrize(
    ("status", "source", "expected"),
    [
        ("cancelled", "reconciler", "stopped_by_system"),
        ("cancelled", "user", None),
        ("cancelled", "operator", "not_started"),
        ("running", "operator", None),
        ("failed", "operator", None),
        ("cancelled", "shutdown", None),
        ("cancelled", None, None),
        ("running", "reconciler", None),
        ("failed", "reconciler", None),
    ],
)
def test_response_settlement_requires_the_right_terminal_status_and_source(status: str, source: str | None, expected: str | None) -> None:
    assert stored_recovery_settlement(status=status, cancellation_source=source) == expected


def test_prepared_admission_restarts_but_executing_mid_read_settles() -> None:
    prepared = RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=False, admission_prepared=True)
    reading = RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=False, admission_prepared=False)
    assert not should_settle_mid_read(prepared)
    assert should_settle_mid_read(reading)


@pytest.mark.parametrize(
    "settlement",
    [
        MID_READ,
        BUILD_CHANGED_IMPLEMENTATION,
        BUILD_CHANGED_GENERATION,
        RUNTIME_CHANGED,
        ENGINE_CANNOT_CONTINUE,
        CONTINUATIONS_USED_UP,
        POLICY_CHANGED,
        BINDING_CHANGED,
        SECRET_CHANGED,
        RATE_LIMITS_CHANGED,
        SETTINGS_CHANGED,
        PROGRESS_UNUSABLE,
        ENDED_IN_AUDIT,
    ],
    ids=lambda settlement: f"{settlement.kind.value}-{settlement.reason.value}",
)
def test_every_text_that_asks_for_a_new_run_says_what_is_in_the_output(settlement: RecoverySettlement) -> None:
    assert settlement.message.lower().endswith("run it again.")
    written = settlement.told_with(rows_written=True)
    assert written.message == (f"{settlement.message} Rows that were already written stay in the output, and a new run writes them again.")
    assert replace(written, message=settlement.message) == settlement
    unwritten = settlement.told_with(rows_written=False)
    assert unwritten.message == f"{settlement.message} No rows were written to the output."
    assert replace(unwritten, message=settlement.message) == settlement


_BUILD_CHANGED_MESSAGE = "ELSPETH was updated while this run was in progress, and the run cannot continue on the new version; run it again."


def test_runtime_change_has_cause_neutral_message() -> None:
    selected = select_recovery_settlement(sources_complete=True, cause=EnvelopeRecoveryReason.RUNTIME_CHANGED, user_intent=False)
    assert selected is RUNTIME_CHANGED
    assert selected.reason is RecoveryRequiredReason.COMPATIBILITY_MISMATCH
    assert selected.message == "The runtime environment changed while this run was in progress, and the run cannot continue; run it again."


@pytest.mark.parametrize(
    "cause",
    [
        EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED,
        EnvelopeRecoveryReason.DEPLOYMENT_CHANGED,
        EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE,
        EnvelopeRecoveryReason.PROTOCOL_INCOMPATIBLE,
    ],
)
def test_upgrade_causes_keep_the_build_changed_message(cause: EnvelopeRecoveryReason | ResumeRefusalCause) -> None:
    """Implementation and generation drift are reached only through an ELSPETH upgrade."""
    selected = select_recovery_settlement(sources_complete=True, cause=cause, user_intent=False)
    assert selected is not None and selected.message == _BUILD_CHANGED_MESSAGE


@pytest.mark.parametrize(
    "cause",
    [
        ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED,
        ResumeRefusalCause.CANONICAL_VERSION_CHANGED,
        ResumeRefusalCause.CHECKPOINT_FORMAT_INCOMPATIBLE,
        ResumeRefusalCause.CHECKPOINT_TOPOLOGY_CHANGED,
    ],
)
def test_engine_refusal_causes_do_not_claim_an_update(cause: ResumeRefusalCause) -> None:
    """The engine refuses after the envelope's build check passed, so the text never says ELSPETH was updated."""
    selected = select_recovery_settlement(sources_complete=True, cause=cause, user_intent=False)
    assert selected is ENGINE_CANNOT_CONTINUE
    assert selected.message == (
        "This run cannot continue from where it stopped, because its saved progress no longer matches the pipeline as it "
        "would now run; run it again."
    )
    assert selected.reason is RecoveryRequiredReason.COMPATIBILITY_MISMATCH


def _all_below(error: type[Exception]) -> set[type[Exception]]:
    return {error}.union(*(_all_below(below) for below in error.__subclasses__()))


def _waits(error: type[Exception]) -> bool:
    return waits_for_its_repair(error.__new__(error))


def test_only_a_busy_an_unanswering_and_an_unusable_payload_store_wait_for_their_repair() -> None:
    """Every other refusal of the ledger, content that is gone and a refusal added later use up the run's continuations."""
    waits = {error.__name__ for error in _all_below(PayloadLedgerError) if _waits(error)}
    assert waits == {
        "PayloadBindingError",
        "PayloadCommitUnknown",
        "PayloadContentionError",
        "PayloadDeadlineError",
        "PayloadIdentityCorruptError",
        "PayloadProvisioningError",
        "PayloadRootPopulatedError",
        "PayloadRootUnreadableError",
        "PayloadUnavailableError",
    }
    assert not _waits(MissingPayloadError)
    others = (AuditIntegrityError, WriteLockHeldError, RetainedInputStoreAway)
    assert all(_waits(error) for error in others)
    # None of them by a wider class.
    assert not any(_waits(wider) for error in others for wider in error.__mro__[1:-2] if wider not in others)
    assert not any(_waits(error) for error in (OSError, ValueError, RuntimeError))
