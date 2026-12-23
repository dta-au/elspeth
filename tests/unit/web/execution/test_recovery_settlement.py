"""Recovery settlement decisions use typed refusal causes, not stored reason guesses."""

from dataclasses import replace

import pytest

from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.enums import RunStatus
from elspeth.web.coordination.contracts import RecoveryRequiredReason
from elspeth.web.execution.envelope import EnvelopeRecoveryReason
from elspeth.web.execution.recovery import RecoveryObservation, should_settle_mid_read
from elspeth.web.execution.settlement import (
    BUILD_CHANGED_GENERATION,
    BUILD_CHANGED_IMPLEMENTATION,
    CONTINUATIONS_USED_UP,
    ENGINE_CANNOT_CONTINUE,
    MID_READ,
    RUNTIME_CHANGED,
    RecoverySettlement,
    RecoverySettlementKind,
    select_recovery_settlement,
    stored_recovery_settlement,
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
    ],
)
def test_each_drift_cause_keeps_its_stored_reason(
    cause: EnvelopeRecoveryReason | ResumeRefusalCause, reason: RecoveryRequiredReason, kind: RecoverySettlementKind
) -> None:
    complete = select_recovery_settlement(sources_complete=True, cause=cause, user_intent=False)
    queued = select_recovery_settlement(sources_complete=None, cause=cause, user_intent=False)
    mid_read = select_recovery_settlement(sources_complete=False, cause=cause, user_intent=False)
    assert complete is not None and complete.kind is kind
    assert complete.reason is reason and complete.abandon_running
    assert queued is complete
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


def test_non_drift_and_user_intent_keep_mid_read_precedence() -> None:
    assert select_recovery_settlement(sources_complete=True, cause=ResumeRefusalCause.CHECKPOINT_MISSING, user_intent=False) is None
    assert select_recovery_settlement(sources_complete=False, cause=EnvelopeRecoveryReason.POLICY_CHANGED, user_intent=False) is MID_READ
    assert select_recovery_settlement(sources_complete=False, cause=EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED, user_intent=True) is None
    assert MID_READ.abandon_running
    assert select_recovery_settlement(sources_complete=False, cause=None, user_intent=False) is MID_READ


@pytest.mark.parametrize(
    ("status", "source", "expected"),
    [
        ("cancelled", "reconciler", "stopped_by_system"),
        ("cancelled", "user", None),
        ("cancelled", "operator", None),
        ("cancelled", "shutdown", None),
        ("cancelled", None, None),
        ("running", "reconciler", None),
        ("failed", "reconciler", None),
    ],
)
def test_response_settlement_is_one_gate_for_reconciler_cancellation(status: str, source: str | None, expected: str | None) -> None:
    assert stored_recovery_settlement(status=status, cancellation_source=source) == expected


def test_prepared_admission_restarts_but_executing_mid_read_settles() -> None:
    prepared = RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=False, admission_prepared=True)
    reading = RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=False, admission_prepared=False)
    assert not should_settle_mid_read(prepared)
    assert should_settle_mid_read(reading)


@pytest.mark.parametrize(
    "settlement",
    [MID_READ, BUILD_CHANGED_IMPLEMENTATION, BUILD_CHANGED_GENERATION, RUNTIME_CHANGED, ENGINE_CANNOT_CONTINUE, CONTINUATIONS_USED_UP],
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
