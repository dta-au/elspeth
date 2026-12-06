"""Planner-announce Stage-2 truthfulness (elspeth-2ed41f0a4a).

``_stage_pipeline_plan`` published ``"I prepared and validated the requested
pipeline"`` over a proposal whose runtime-equivalent preflight had NEVER RUN:
every ``runtime_preflight`` slot on the planner -> stage -> commit chain was
wired ``None``, so "validated" meant the Stage-1 authoring pass alone. On the
auto-commit arm that unverified claim also became canonical state without a
human ever reading it.

This is the ticket's "unswept parity class" on its highest-risk surface: a
readiness claim measured against the authoring validator rather than the
runtime preflight.

The contract these tests pin, per the Shape-14 report-don't-block posture:

* Stage 2 GREEN     -> "validated" wording, auto-commit intent preserved.
* Stage 2 FINDINGS  -> auto-commit DOWNGRADED to review, findings wording, no
  ``PipelineCommitIntent``. The proposal still stages — a human reviews it.
* Stage 2 PENDING   -> the interpretation handoff shape. Also ``is_valid=False``
  but NOT a validator objection, so it gets its own wording; still no
  auto-commit, because an unresolved review must not become canonical.
* Stage 2 NOT-RUN   -> (raised, timed out, or no candidate state) fail-closed
  not-run wording, no auto-commit. Never reads as validated.

In every arm the verdict rides the ``ComposerResult.runtime_preflight`` field
so the UI reads the findings structurally rather than from prose.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from elspeth.core.canonical import stable_hash
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.pipeline_planner import PipelinePlanResult
from elspeth.web.composer.pipeline_proposal import AbsentBase, PipelineProposal, owned_composition_state_execution_arguments_from_restored
from elspeth.web.composer.protocol import (
    PIPELINE_STAGED_AUTO_COMMIT_MESSAGE,
    PIPELINE_STAGED_REVIEW_FINDINGS_MESSAGE,
    PIPELINE_STAGED_REVIEW_MESSAGE,
    PIPELINE_STAGED_REVIEW_PENDING_INTERPRETATION_MESSAGE,
    PIPELINE_STAGED_REVIEW_PREFLIGHT_NOT_RUN_MESSAGE,
    ComposerRuntimePreflightError,
)
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState
from elspeth.web.execution.schemas import (
    ValidationError,
    ValidationReadiness,
    ValidationReadinessBlocker,
    ValidationResult,
)
from elspeth.web.interpretation_state import INTERPRETATION_REVIEW_PENDING_CODE
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry
from tests.helpers.session_fences import make_compose_context
from tests.unit.web.composer._helpers import _empty_state, _make_settings

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------------
# Stage-2 verdict shapes
# ---------------------------------------------------------------------------


def _green_result() -> ValidationResult:
    return ValidationResult(
        is_valid=True,
        checks=[],
        errors=[],
        readiness=ValidationReadiness(
            authoring_valid=True,
            execution_ready=True,
            completion_ready=True,
            blockers=[],
        ),
    )


def _red_result() -> ValidationResult:
    """A graph_structure objection — a genuine validator red."""
    return ValidationResult(
        is_valid=False,
        checks=[],
        errors=[
            ValidationError(
                component_id="map_node",
                component_type="transform",
                message="consumer requires ['llm_response'], producer guarantees (none - dynamic schema)",
                suggestion=None,
                error_code="graph_structure",
            )
        ],
        readiness=ValidationReadiness(
            authoring_valid=True,
            execution_ready=False,
            completion_ready=False,
            blockers=[
                ValidationReadinessBlocker(
                    suggestion=None,
                    note=None,
                    code="graph_structure",
                    component_id="map_node",
                    component_type="transform",
                    detail="consumer requires ['llm_response'], producer guarantees (none - dynamic schema)",
                )
            ],
        ),
    )


def _pending_review_result() -> ValidationResult:
    """The pending-interpretation handoff: is_valid=False but completion_ready.

    Not a validator objection — a user-action boundary. It must still block
    auto-commit (nothing unreviewed becomes canonical), which is why the
    predicate cannot be a bare ``is_valid`` test.
    """
    return ValidationResult(
        is_valid=False,
        checks=[],
        errors=[],
        readiness=ValidationReadiness(
            authoring_valid=True,
            execution_ready=False,
            completion_ready=True,
            blockers=[
                ValidationReadinessBlocker(
                    suggestion=None,
                    note=None,
                    code=INTERPRETATION_REVIEW_PENDING_CODE,
                    component_id="map_node",
                    component_type="transform",
                    detail="vague_term review pending for transform 'map_node': cool",
                )
            ],
        ),
    )


# ---------------------------------------------------------------------------
# Fakes — modelled on the real contracts (no getattr probing anywhere)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _FakePreferences:
    trust_mode: str


@dataclass(frozen=True, slots=True)
class _FakeProposalRow:
    id: UUID


class _FakeSessionsService:
    """Models only the methods ``_stage_pipeline_plan`` calls."""

    def __init__(self, trust_mode: str) -> None:
        self._trust_mode = trust_mode
        self.created_proposals: list[dict[str, Any]] = []

    async def get_composer_preferences(self, session_id: UUID) -> _FakePreferences:
        del session_id
        return _FakePreferences(trust_mode=self._trust_mode)

    async def list_composition_proposals(self, session_id: UUID, *, status: str | None = None) -> list[Any]:
        # No proposal is pending in these scenarios; the explicit-approval
        # one-outstanding guard reads this before publishing.
        del session_id
        assert status == "pending"
        return []

    async def create_pipeline_composition_proposal(self, **kwargs: Any) -> _FakeProposalRow:
        self.created_proposals.append(kwargs)
        return _FakeProposalRow(id=uuid4())


def _plan(candidate_state: CompositionState | None) -> PipelinePlanResult:
    proposal = PipelineProposal.create(
        pipeline=owned_composition_state_execution_arguments_from_restored(candidate_state)
        if candidate_state is not None
        else {"sources": {}, "nodes": [], "edges": [], "outputs": []},
        base=AbsentBase(),
        repair_count=0,
        skill_hash=stable_hash("planner-skill"),
    )
    return PipelinePlanResult(
        proposal=proposal,
        tool_call_id="call_pipeline",
        custody_result="not_required",
        model_identifier="planner-model",
        model_version="planner-model-v1",
        provider="test",
        candidate_state=candidate_state,
    )


def _service() -> ComposerServiceImpl:
    return ComposerServiceImpl(
        catalog=MagicMock(spec=CatalogService),
        settings=_make_settings(),
        plugin_snapshot_factory=MagicMock(spec=lambda _user_id: None),
        operator_profile_registry=MagicMock(spec=OperatorProfileRegistry),
    )


async def _stage(
    *,
    trust_mode: str,
    preflight: ValidationResult | BaseException | None,
    candidate_state: CompositionState | None,
    live_trust_mode: str | None = None,
    state: CompositionState | None = None,
) -> tuple[Any, _FakeSessionsService]:
    """Run ``_stage_pipeline_plan`` with a scripted Stage-2 outcome."""
    service = _service()
    sessions = _FakeSessionsService(live_trust_mode or trust_mode)
    state = state if state is not None else _empty_state()

    if isinstance(preflight, BaseException):
        preflight_mock = AsyncMock(spec=service._preflight.cached_runtime_preflight, side_effect=preflight)
    else:
        preflight_mock = AsyncMock(spec=service._preflight.cached_runtime_preflight, return_value=preflight)

    with (
        patch.object(service._planning_application, "_sessions_service_optional", sessions),
        patch.object(service._planning_application, "_persist_pipeline_planner_audit", new_callable=AsyncMock) as audit,
        patch.object(service._preflight, "cached_runtime_preflight", preflight_mock),
    ):
        staged_session_id = uuid4()
        result = await service._planning_application._stage_pipeline_plan(
            plan=_plan(candidate_state),
            state=state,
            session_id=staged_session_id,
            session_operation_context=make_compose_context(staged_session_id),
            current_state_id=None,
            user_message_id=uuid4(),
            user_id="user-1",
            preferences=_FakePreferences(trust_mode=trust_mode),
            recorder=MagicMock(spec=BufferingRecorder, llm_calls=(), invocations=()),
            planner_llm_calls=(),
            planner_private_candidates=(),
            planner_attempts=(),
            planner_invocations=(),
            planner_withheld_replies=(),
            plugin_snapshot=None,
        )
        audit.assert_awaited_once()
        if candidate_state is not None and candidate_state.metadata == state.metadata:
            preflight_mock.assert_not_awaited()
    return result, sessions


def _changed_state() -> CompositionState:
    state = _empty_state()
    return replace(state, metadata=replace(state.metadata, name="Changed pipeline"))


@pytest.mark.parametrize(
    "snapshot,live", [("explicit_approve", "explicit_approve"), ("auto_commit", "auto_commit"), ("auto_commit", "explicit_approve")]
)
async def test_equal_finalized_plan_persists_audit_then_returns_synthesized_unchanged(snapshot: str, live: str) -> None:
    state = replace(_empty_state(), version=7)
    result, sessions = await _stage(
        trust_mode=snapshot,
        live_trust_mode=live,
        preflight=AssertionError("no new runtime claim"),
        candidate_state=replace(state, version=8),
        state=state,
    )
    assert result.state is state
    assert result.state.version == 7
    assert sessions.created_proposals == []
    assert result.pipeline_commit_intent is None
    assert result.runtime_preflight is None
    assert result.raw_assistant_content == ""
    assert result.tool_invocations == () and result.llm_calls == ()
    assert "unchanged" in result.message.lower()


async def test_changed_plan_downgrade_retains_review_and_green_preflight() -> None:
    result, sessions = await _stage(
        trust_mode="auto_commit",
        live_trust_mode="explicit_approve",
        preflight=_green_result(),
        candidate_state=_changed_state(),
    )
    assert len(sessions.created_proposals) == 1
    assert result.pipeline_commit_intent is None
    assert result.message == PIPELINE_STAGED_REVIEW_MESSAGE
    assert result.runtime_preflight is not None and result.runtime_preflight.is_valid


# ---------------------------------------------------------------------------
# GREEN — the only arm allowed to say "validated"
# ---------------------------------------------------------------------------


async def test_green_preflight_keeps_auto_commit_and_validated_wording() -> None:
    result, _ = await _stage(
        trust_mode="auto_commit",
        preflight=_green_result(),
        candidate_state=_changed_state(),
    )

    assert result.message == PIPELINE_STAGED_AUTO_COMMIT_MESSAGE
    assert result.pipeline_commit_intent is not None
    # The verdict rides the envelope, not just the prose.
    assert result.runtime_preflight is not None
    assert result.runtime_preflight.is_valid is True


async def test_green_preflight_under_explicit_approve_uses_validated_review_wording() -> None:
    result, _ = await _stage(
        trust_mode="explicit_approve",
        preflight=_green_result(),
        candidate_state=_changed_state(),
    )

    assert result.message == PIPELINE_STAGED_REVIEW_MESSAGE
    assert result.pipeline_commit_intent is None
    assert result.runtime_preflight is not None
    assert result.runtime_preflight.is_valid is True


# ---------------------------------------------------------------------------
# FINDINGS — report, do not block; never auto-commit
# ---------------------------------------------------------------------------


async def test_red_preflight_downgrades_auto_commit_to_review() -> None:
    result, sessions = await _stage(
        trust_mode="auto_commit",
        preflight=_red_result(),
        candidate_state=_changed_state(),
    )

    # Downgraded, NOT hard-failed: the proposal still staged for a human.
    assert len(sessions.created_proposals) == 1
    assert result.pipeline_commit_intent is None
    assert result.message == PIPELINE_STAGED_REVIEW_FINDINGS_MESSAGE
    assert result.message != PIPELINE_STAGED_AUTO_COMMIT_MESSAGE
    assert "validated" not in result.message
    assert result.runtime_preflight is not None
    assert result.runtime_preflight.is_valid is False


async def test_red_preflight_on_review_arm_is_truthful() -> None:
    result, _ = await _stage(
        trust_mode="explicit_approve",
        preflight=_red_result(),
        candidate_state=_changed_state(),
    )

    assert result.message == PIPELINE_STAGED_REVIEW_FINDINGS_MESSAGE
    assert result.message != PIPELINE_STAGED_REVIEW_MESSAGE
    assert result.pipeline_commit_intent is None


async def test_pending_interpretation_review_blocks_auto_commit() -> None:
    """A pending review is not a validator objection, but is not runnable either.

    A bare ``completion_ready`` predicate would auto-commit it unreviewed, so
    it must downgrade like any other non-green verdict.
    """
    result, _ = await _stage(
        trust_mode="auto_commit",
        preflight=_pending_review_result(),
        candidate_state=_changed_state(),
    )

    assert result.pipeline_commit_intent is None
    assert "validated" not in result.message


async def test_pending_interpretation_review_is_not_reported_as_findings() -> None:
    """The pending handoff gets its OWN wording, not the validator-objection one.

    Both shapes are ``is_valid=False``, so a predicate that split on validity
    alone would tell the operator to fix "issues" when the only outstanding
    work is resolving a review card. That is the ticket's over-claim in mirror
    image: a truthful-sounding message pointing at a defect that is not there.
    """
    result, _ = await _stage(
        trust_mode="auto_commit",
        preflight=_pending_review_result(),
        candidate_state=_changed_state(),
    )

    assert result.message == PIPELINE_STAGED_REVIEW_PENDING_INTERPRETATION_MESSAGE
    assert result.message != PIPELINE_STAGED_REVIEW_FINDINGS_MESSAGE
    assert "must be fixed" not in result.message


# ---------------------------------------------------------------------------
# NOT-RUN — fail closed; must never read as validated
# ---------------------------------------------------------------------------


async def test_preflight_failure_is_not_run_and_blocks_auto_commit() -> None:
    """A raising preflight reports; it does not 500 an otherwise stageable plan."""
    result, sessions = await _stage(
        trust_mode="auto_commit",
        preflight=ComposerRuntimePreflightError(
            original_exc=RuntimeError("preflight exploded"),
            partial_state=None,
        ),
        candidate_state=_changed_state(),
    )

    assert len(sessions.created_proposals) == 1
    assert result.pipeline_commit_intent is None
    assert result.message == PIPELINE_STAGED_REVIEW_PREFLIGHT_NOT_RUN_MESSAGE
    assert "validated" not in result.message
    # Not-run is distinguishable from a red verdict: no ValidationResult exists.
    assert result.runtime_preflight is None


async def test_preflight_timeout_is_not_run() -> None:
    """A timeout reaches the caller as ComposerRuntimePreflightError, not TimeoutError.

    ``RuntimePreflightCoordinator`` converts every ``Exception`` — the worker's
    via ``_capture``, the caller's timeout via ``run`` — into a
    ``RuntimePreflightFailure``, which ``_cached_runtime_preflight`` re-raises
    in that single envelope. Scripting a bare ``TimeoutError`` here would test
    a path production cannot produce and would license a dead ``except`` arm.
    """
    result, _ = await _stage(
        trust_mode="auto_commit",
        preflight=ComposerRuntimePreflightError(
            original_exc=TimeoutError("deadline expired"),
            partial_state=None,
        ),
        candidate_state=_changed_state(),
    )

    assert result.pipeline_commit_intent is None
    assert result.message == PIPELINE_STAGED_REVIEW_PREFLIGHT_NOT_RUN_MESSAGE


async def test_cancellation_is_not_swallowed_into_a_staged_proposal() -> None:
    """CancelledError is a BaseException — it must abort, not stage.

    Broadening the ``except`` to ``Exception`` (or catching ``BaseException``
    defensively) would turn a cancelled request into a staged proposal carrying
    a verdict nobody waited for.
    """
    with pytest.raises(asyncio.CancelledError):
        await _stage(
            trust_mode="auto_commit",
            preflight=asyncio.CancelledError(),
            candidate_state=_changed_state(),
        )


async def test_absent_candidate_state_is_not_run_not_validated() -> None:
    """No candidate state means Stage 2 had nothing to measure — fail closed."""
    result, _ = await _stage(
        trust_mode="auto_commit",
        preflight=_green_result(),
        candidate_state=None,
    )

    assert result.pipeline_commit_intent is None
    assert result.message == PIPELINE_STAGED_REVIEW_PREFLIGHT_NOT_RUN_MESSAGE
    assert "validated" not in result.message


# ---------------------------------------------------------------------------
# The claim itself
# ---------------------------------------------------------------------------


def test_only_the_green_constants_claim_validation() -> None:
    """The word "validated" is reserved for a green Stage-2 verdict."""
    assert "validated" in PIPELINE_STAGED_AUTO_COMMIT_MESSAGE
    assert "validated" in PIPELINE_STAGED_REVIEW_MESSAGE
    assert "validated" not in PIPELINE_STAGED_REVIEW_FINDINGS_MESSAGE
    assert "validated" not in PIPELINE_STAGED_REVIEW_PREFLIGHT_NOT_RUN_MESSAGE
    assert "validated" not in PIPELINE_STAGED_REVIEW_PENDING_INTERPRETATION_MESSAGE


@pytest.mark.parametrize("trust_mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize(
    "preflight,expected_steps",
    [
        pytest.param(_green_result(), ("accept", "reject"), id="green-review"),
        pytest.param(_red_result(), ("not been applied", "inspect", "correction", "reject"), id="findings"),
        pytest.param(
            _pending_review_result(),
            ("accept it to open", "then resolve", "reject"),
            id="interpretation-handoff",
        ),
        pytest.param(None, ("not been applied", "not confirmed runnable", "retry", "reject"), id="unconfirmed"),
    ],
)
async def test_pending_proposal_messages_explain_next_action_in_each_trust_mode(
    trust_mode: str, preflight: ValidationResult | None, expected_steps: tuple[str, ...]
) -> None:
    result, sessions = await _stage(
        trust_mode=trust_mode,
        preflight=preflight,
        candidate_state=_changed_state(),
    )

    assert len(sessions.created_proposals) == 1
    if preflight is not None and preflight.is_valid and trust_mode == "auto_commit":
        assert result.pipeline_commit_intent is not None
        assert result.message == PIPELINE_STAGED_AUTO_COMMIT_MESSAGE
    else:
        assert result.pipeline_commit_intent is None
        for step in expected_steps:
            assert step in result.message.lower()
        assert "auto-commit" not in result.message.lower()


@pytest.mark.parametrize("custody_result", ["not_required", "ready"])
def test_plan_result_accepts_each_custody_result(custody_result) -> None:
    assert replace(_plan(None), custody_result=custody_result).custody_result == custody_result


class _CustodyString(str):
    pass


@pytest.mark.parametrize("custody_result", ["unknown", _CustodyString("ready")])
def test_plan_result_rejects_unknown_or_non_exact_custody_result(custody_result) -> None:
    with pytest.raises(ValueError, match="custody_result must be"):
        replace(_plan(None), custody_result=custody_result)
