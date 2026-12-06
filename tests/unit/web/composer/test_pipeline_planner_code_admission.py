"""Planner failure admission and settlement without a provider."""

from enum import StrEnum
from typing import Any

import pytest

from elspeth.contracts.composer_planner_audit import (
    ComposerPlannerAttemptLedTo,
    ComposerPlannerAttemptOutcome,
    ComposerPlannerAttemptPhase,
    ComposerPlannerCode,
)
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.pipeline_planner import PipelinePlannerError, _planner_error, _PlannerAttemptTrail

_EXPECTED_ATTEMPT_OUTCOMES: dict[ComposerPlannerCode, ComposerPlannerAttemptOutcome] = {
    ComposerPlannerCode.CANDIDATE_CONSTRUCTION_ERROR: ComposerPlannerAttemptOutcome.GUARD_FIRED,
    ComposerPlannerCode.COMPLETION_TOKENS_EXCEEDED: ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED,
    ComposerPlannerCode.COMPOSITION_EXHAUSTED: ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED,
    ComposerPlannerCode.CONTEXT_BUDGET_EXHAUSTED: ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED,
    ComposerPlannerCode.COST_CAP_EXCEEDED: ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED,
    ComposerPlannerCode.COST_UNAVAILABLE: ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED,
    ComposerPlannerCode.DECLINED: ComposerPlannerAttemptOutcome.DECLINED,
    ComposerPlannerCode.DISCOVERY_CYCLE: ComposerPlannerAttemptOutcome.GUARD_FIRED,
    ComposerPlannerCode.DISCOVERY_EXHAUSTED: ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED,
    ComposerPlannerCode.DISCOVERY_NO_GAIN: ComposerPlannerAttemptOutcome.GUARD_FIRED,
    ComposerPlannerCode.DISCOVERY_ONLY: ComposerPlannerAttemptOutcome.GUARD_FIRED,
    ComposerPlannerCode.MALFORMED_RESPONSE: ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE,
    ComposerPlannerCode.PROSE_REPLY: ComposerPlannerAttemptOutcome.GUARD_FIRED,
    ComposerPlannerCode.PROVIDER_CALLS_EXHAUSTED: ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED,
    ComposerPlannerCode.PROVIDER_ERROR: ComposerPlannerAttemptOutcome.GUARD_FIRED,
    ComposerPlannerCode.REPAIR_BLIND_REPEAT: ComposerPlannerAttemptOutcome.GUARD_FIRED,
    ComposerPlannerCode.REPAIR_EXHAUSTED: ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED,
    ComposerPlannerCode.REQUEST_BYTES_EXHAUSTED: ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED,
    ComposerPlannerCode.RESPONSE_TRUNCATED: ComposerPlannerAttemptOutcome.TRUNCATED,
    ComposerPlannerCode.TIMEOUT: ComposerPlannerAttemptOutcome.GUARD_FIRED,
    ComposerPlannerCode.TOOL_CALLS_EXHAUSTED: ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED,
    ComposerPlannerCode.VALIDATION_FAILED: ComposerPlannerAttemptOutcome.GUARD_FIRED,
}


class _OtherCode(StrEnum):
    MALFORMED = ComposerPlannerCode.MALFORMED_RESPONSE.value


@pytest.mark.parametrize(
    "raw_code",
    [
        pytest.param("UNKNOWN_PLANNER_CODE", id="unknown-string"),
        pytest.param(ComposerPlannerCode.MALFORMED_RESPONSE.value, id="known-string"),
        pytest.param(_OtherCode.MALFORMED, id="foreign-enum"),
    ],
)
def test_planner_error_refuses_non_members_at_construction(raw_code: Any) -> None:
    # There is no attempt or finalization hook in this test.
    refusal = None
    try:
        PipelinePlannerError("planner failed", code=raw_code)
    except TypeError as exc:
        refusal = exc

    assert refusal is not None, f"construction admitted a non-member: {raw_code!r}"
    assert "ComposerPlannerCode" in str(refusal)


@pytest.mark.parametrize("code", tuple(ComposerPlannerCode))
def test_planner_error_projects_an_exact_string(code: ComposerPlannerCode) -> None:
    error = _planner_error("planner failed", code=code)

    assert type(error.code) is str
    assert error.code == code.value


@pytest.mark.parametrize("code", tuple(ComposerPlannerCode))
def test_planner_error_settles_the_active_attempt(code: ComposerPlannerCode) -> None:
    assert code in _EXPECTED_ATTEMPT_OUTCOMES, f"classify the attempt outcome for {code}"
    recorder = BufferingRecorder()
    trail = _PlannerAttemptTrail(session_id="session", operation_id=None, surface="freeform", recorder=recorder)
    trail.begin_attempt(planner_call_ordinal=1, phase_hint=ComposerPlannerAttemptPhase.RESPONSE)
    error = _planner_error("planner failed", code=code)

    trail.finalize_active_exception(error)
    trail.finalize_active_exception(error)

    (attempt,) = recorder.planner_attempts
    assert attempt.phase is ComposerPlannerAttemptPhase.RESPONSE
    assert attempt.led_to is ComposerPlannerAttemptLedTo.TERMINAL
    assert attempt.planner_code is code
    assert attempt.outcome is _EXPECTED_ATTEMPT_OUTCOMES[code]
