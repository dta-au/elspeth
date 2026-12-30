# tests/unit/web/composer/test_runtime_preflight_pending_review_verification.py
"""The pending-review handoff must be a VERIFIED claim before it is announced (elspeth-5a372d3267).

``review_interpretations`` fails the strict validation ledger at canonical
index 10, stamping every later stage — including ``graph_structure`` at 21 —
``SKIPPED_AFTER_FAILURE``, while asserting ``completion_ready=True`` in its
readiness. Announcing "ready for the required review" from that truncated
result is unverified (battery-2026-08-04 g08: compose published ready, the
operator resolved the reviews, and only then did /validate fail
graph_structure on a queue edge).

The fix runs a second, authoring-masked preflight
(``allow_pending_interpretation_placeholders=True``) behind every handoff
announcement and qualifies the published message when that pass is red. The
STAGED-review handoff (the model's tool batch terminated on a successful
``request_interpretation_review``) still returns to the user without extra
model turns (see test_compose_loop_interpretation_review_dispatch's
no-extra-turns pin). The NO-TOOL completion claim is different
(elspeth-ac85b0ab0e, battery round 7 g03): when the model claims done over a
handoff-shaped strict preflight, ``_attempt_preflight_repair`` now verifies
the handoff via the same masked re-validation, and masked failures are
repaired like any other contract violation instead of riding the handoff
carve-out to a terminal that names only the review cards.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from elspeth.contracts.blobs import BlobNotFoundError
from elspeth.contracts.composer_messages import ComposerMessage, UserMessage
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence, SessionOperationKind
from elspeth.web.blobs.protocol import BlobServiceProtocol
from elspeth.web.composer import advisor_policy, no_tool_policy
from elspeth.web.composer import composer_preflight as preflight_module
from elspeth.web.composer.composition_completion import (
    _MAX_REPAIR_TURNS,
    _append_interpretation_review_handoff_message,
    _replace_advisor_repair_public_result,
)
from elspeth.web.composer.no_tool_policy import (
    _ADVISOR_SIGNOFF_PENDING_HANDOFF_NOTICE,
    _INTERPRETATION_REVIEW_HANDOFF_FINDINGS_FOOTER,
    _INTERPRETATION_REVIEW_HANDOFF_NOTICE,
    _PREFLIGHT_NOTICE_HEADER,
    AssistantTextSegment,
    TrustedSystemNoticeSegment,
    visible_message_segments,
)
from elspeth.web.composer.protocol import ComposerResult, ComposerRuntimePreflightError
from elspeth.web.composer.service import ComposerServiceImpl, _announce_staged_review_handoff
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.execution.schemas import (
    CHECK_ADVISOR_SIGNOFF,
    ValidationCheck,
    ValidationError,
    ValidationReadiness,
    ValidationReadinessBlocker,
    ValidationResult,
)
from elspeth.web.interpretation_state import INTERPRETATION_REVIEW_PENDING_CODE
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.unit.web.execution.test_validate_blob_inline import _state_with_inline_prompt

from ._helpers import _empty_state, _make_settings, _mock_catalog


def _handoff_result() -> ValidationResult:
    """The truncated-ledger shape review_interpretations produces at stage 10."""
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
                    component_id="llm_classify",
                    component_type="transform",
                    detail="vague_term review pending for transform 'llm_classify': cool",
                )
            ],
        ),
    )


def _structural_failure_result() -> ValidationResult:
    """A graph_structure-class failure the masked re-validation surfaces."""
    from elspeth.web.execution.schemas import ValidationError

    return ValidationResult(
        is_valid=False,
        checks=[],
        errors=[
            ValidationError(
                component_id="mapper",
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
                    component_id="mapper",
                    component_type="transform",
                    detail="consumer requires ['llm_response'], producer guarantees (none - dynamic schema)",
                )
            ],
        ),
    )


def _signoff_failed_handoff_result() -> ValidationResult:
    """The handoff shape after the END gate appended its failed advisor check.

    ``_advisor_signoff_pending_handoff_validation`` (elspeth-66717f0c99)
    preserves the handoff whole and appends only the failed
    ``advisor_signoff`` check — readiness untouched.
    """
    base = _handoff_result()
    return base.model_copy(
        update={
            "checks": [
                *base.checks,
                ValidationCheck(
                    name=CHECK_ADVISOR_SIGNOFF,
                    passed=False,
                    detail="Completion advisory review could not be obtained.",
                    affected_nodes=(),
                    outcome_code=None,
                ),
            ]
        }
    )


def _nonempty_state(version: int = 2) -> CompositionState:
    """A WIRED but Stage-1-invalid state (dangling source route).

    ``_attempt_preflight_repair`` short-circuits on structurally empty states.
    At the default ``version=2`` (> ``initial_version=1``) the gate computes
    this turn's strict preflight; at ``version=1`` the state is UNMUTATED this
    turn and only the cross-turn Stage-1 arm (elspeth-ac85b0ab0e) can trigger
    a preflight — which requires a wired pipeline (sources AND outputs
    present) whose own ``validate()`` is invalid. Here the source routes to a
    connection nothing consumes, so Stage 1 flags the dangling route while
    both structural populations exist.
    """
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={"path": "input.csv"},
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(
                name="main",
                plugin="csv",
                options={"path": "out.csv"},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=version,
    )


def _valid_result() -> ValidationResult:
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


class _RecordingValidatePipeline:
    """Fake validate_pipeline returning strict/tolerant results per call mode."""

    def __init__(self, *, strict: ValidationResult, tolerant: ValidationResult) -> None:
        self._strict = strict
        self._tolerant = tolerant
        self.calls: list[bool] = []

    def __call__(self, *args: Any, **kwargs: Any) -> ValidationResult:
        tolerant_mode = bool(kwargs.get("allow_pending_interpretation_placeholders", False))
        self.calls.append(tolerant_mode)
        return self._tolerant if tolerant_mode else self._strict


@pytest.fixture
def service(tmp_path) -> ComposerServiceImpl:
    return ComposerServiceImpl.for_trained_operator(
        catalog=_mock_catalog(),
        settings=_make_settings(data_dir=tmp_path),
    )


def test_missing_blob_metadata_rejects_composer_preflight_without_content_proof_or_state_commit(tmp_path) -> None:
    """The BlobNotFoundError adapter maps absence to validation refusal, not success."""
    session_id = uuid4()
    state = _state_with_inline_prompt(tmp_path, session_id=session_id)
    blob_service = MagicMock(spec=BlobServiceProtocol)
    blob_service.get_blob_sync.side_effect = BlobNotFoundError("missing")
    owner = ComposerServiceImpl.for_trained_operator(
        catalog=_mock_catalog(),
        settings=_make_settings(data_dir=tmp_path),
        blob_service=blob_service,
    )._preflight
    operation = SessionOperationContext(
        fence=SessionOperationFence(str(session_id), "operation-1", "lease-1", 1),
        operation_kind=SessionOperationKind.COMPOSE,
    )

    result = owner.runtime_preflight(state, user_id=None, session_id=str(session_id), session_operation_context=operation)

    assert result.is_valid is False
    assert result.readiness.completion_ready is False
    assert any(error.error_code == "missing_inline_blob_content" for error in result.errors)
    blob_service.get_blob_sync.assert_called_once()
    assert blob_service.get_blob_sync.call_args.args[1] is operation
    blob_service.read_blob_content_sync.assert_not_called()
    assert state.version == 1


def _handoff_composer_result() -> ComposerResult:
    return ComposerResult(
        message="Done — interpretation review is pending.",
        state=_empty_state(),
        runtime_preflight=_handoff_result(),
        raw_assistant_content=None,
    )


class TestAppendHandoffMessage:
    def test_bare_suffix_without_findings(self) -> None:
        result = _append_interpretation_review_handoff_message(_handoff_composer_result(), "Done — interpretation review is pending.")
        assert "Review the pending assumptions to continue." in result.message
        assert "must be fixed before this pipeline can run" not in result.message

    def test_qualified_suffix_with_findings(self) -> None:
        result = _append_interpretation_review_handoff_message(
            _handoff_composer_result(),
            "Done — interpretation review is pending.",
            outstanding_findings=_structural_failure_result(),
        )
        assert "must be fixed before this pipeline can run" in result.message
        assert "(none - dynamic schema)" in result.message

    def test_bare_suffix_renders_as_trusted_chrome(self) -> None:
        """elspeth-2ed41f0a4a R2: the disclosure is backend-authored, so it must render as chrome.

        The suffix used to be a hand-assembled f-string joined with a bare
        ``"\\n\\n"``, matching no arm of ``_canonical_trusted_suffix_segments``.
        ``visible_message_segments`` therefore failed closed to ONE
        ``AssistantTextSegment`` and the operator was shown ELSPETH's own
        statement that a review was staged as if the model had said it.
        """
        prose = "Done — interpretation review is pending."
        result = _append_interpretation_review_handoff_message(_handoff_composer_result(), prose)

        assert visible_message_segments(content=result.message, raw_content=result.raw_assistant_content) == (
            AssistantTextSegment(prose),
            TrustedSystemNoticeSegment(_INTERPRETATION_REVIEW_HANDOFF_NOTICE),
        )

    def test_qualified_suffix_keeps_validator_detail_untrusted(self) -> None:
        prose = "Done — interpretation review is pending."
        result = _append_interpretation_review_handoff_message(
            _handoff_composer_result(),
            prose,
            outstanding_findings=_structural_failure_result(),
        )

        segments = visible_message_segments(content=result.message, raw_content=result.raw_assistant_content)
        assert segments == (
            AssistantTextSegment(prose),
            TrustedSystemNoticeSegment(_INTERPRETATION_REVIEW_HANDOFF_NOTICE),
            AssistantTextSegment("Cause: consumer requires ['llm_response'], producer guarantees (none - dynamic schema)"),
            TrustedSystemNoticeSegment(_INTERPRETATION_REVIEW_HANDOFF_FINDINGS_FOOTER),
        )


class TestStagedReviewHandoffAnnouncement:
    """elspeth-2ed41f0a4a R1: the staged-handoff branch spends ONE suffix.

    ``_classify_and_budget_turn``'s staged-handoff branch announces a review
    the TOOL BATCH staged whenever the shared finalize tail did not. On the
    cross-turn arm (elspeth-ac85b0ab0e) the tail can meanwhile have appended a
    preflight-failure suffix of its own, and the announcement used to stack on
    top of it. Two concatenated canonical suffixes match no arm of
    ``_canonical_trusted_suffix_segments``, so the operator lost the trusted
    chrome on BOTH disclosures — and
    ``_enforce_augmentation_prefix_invariant`` could not see it, because a
    doubled suffix still leaves the prose a strict prefix.
    """

    def _prose(self) -> str:
        return "Done — interpretation review is pending."

    def _tail_augmented_red_result(self) -> ComposerResult:
        """What the tail returns on the cross-turn red arm: prose + preflight suffix."""
        runtime_result = _structural_failure_result()
        prose = self._prose()
        return ComposerResult(
            message=no_tool_policy.compose_preflight_failure_message(prose, runtime_result=runtime_result),
            state=_nonempty_state(),
            runtime_preflight=runtime_result,
            raw_assistant_content=prose,
        )

    def test_red_non_handoff_tail_yields_exactly_one_backend_suffix(self) -> None:
        announced = _announce_staged_review_handoff(self._tail_augmented_red_result(), self._prose())

        # One trusted separator means one backend suffix. Counting the notice
        # alone would miss a stacked preflight suffix entirely.
        assert announced.message.count(no_tool_policy._TRUSTED_NOTICE_SEPARATOR) == 1
        assert announced.message.count(_INTERPRETATION_REVIEW_HANDOFF_NOTICE) == 1
        assert _PREFLIGHT_NOTICE_HEADER not in announced.message

    def test_red_non_handoff_tail_preserves_both_disclosures_as_chrome(self) -> None:
        announced = _announce_staged_review_handoff(self._tail_augmented_red_result(), self._prose())

        # Both facts survive: the staged card in the trusted header, and the
        # validator's leading objection in the untrusted Cause: region.
        assert visible_message_segments(content=announced.message, raw_content=announced.raw_assistant_content) == (
            AssistantTextSegment(self._prose()),
            TrustedSystemNoticeSegment(_INTERPRETATION_REVIEW_HANDOFF_NOTICE),
            AssistantTextSegment("Cause: consumer requires ['llm_response'], producer guarantees (none - dynamic schema)"),
            TrustedSystemNoticeSegment(_INTERPRETATION_REVIEW_HANDOFF_FINDINGS_FOOTER),
        )

    def test_the_replaced_preflight_suffixes_suggestion_is_not_lost(self) -> None:
        """Replacing the preflight suffix must not drop its repair suggestion.

        ``_composer_persisted_validation`` projects preflight errors to
        owned message/code/component records, so ``ValidationError.suggestion`` reaches no
        structured surface — the prose suffix is the only place the operator
        can see it. Dropping the tail's suffix without carrying the suggestion
        across would therefore lose it outright.
        """
        runtime_result = _structural_failure_result().model_copy(
            update={
                "errors": [
                    ValidationError(
                        component_id="mapper",
                        component_type="transform",
                        message="consumer requires ['llm_response'], producer guarantees (none - dynamic schema)",
                        suggestion="declare an output schema on the llm transform",
                        error_code="graph_structure",
                    )
                ]
            }
        )
        prose = self._prose()
        tail_result = ComposerResult(
            message=no_tool_policy.compose_preflight_failure_message(prose, runtime_result=runtime_result),
            state=_nonempty_state(),
            runtime_preflight=runtime_result,
            raw_assistant_content=prose,
        )
        # Instrument guard: the suffix being replaced must actually have carried
        # the suggestion, or this test cannot observe its loss.
        assert "declare an output schema on the llm transform" in tail_result.message

        announced = _announce_staged_review_handoff(tail_result, prose)

        assert announced.message.count(no_tool_policy._TRUSTED_NOTICE_SEPARATOR) == 1
        assert visible_message_segments(content=announced.message, raw_content=announced.raw_assistant_content) == (
            AssistantTextSegment(prose),
            TrustedSystemNoticeSegment(_INTERPRETATION_REVIEW_HANDOFF_NOTICE),
            AssistantTextSegment(
                "Cause: consumer requires ['llm_response'], producer guarantees (none - dynamic schema)"
                "\n\nSuggested fix: declare an output schema on the llm transform"
            ),
            TrustedSystemNoticeSegment(_INTERPRETATION_REVIEW_HANDOFF_FINDINGS_FOOTER),
        )

    def test_unaugmented_tail_still_gets_exactly_one_bare_notice(self) -> None:
        """The complementary case: the tail appended nothing, so the notice rides the prose."""
        prose = self._prose()
        result = ComposerResult(
            message=prose,
            state=_nonempty_state(),
            runtime_preflight=None,
            raw_assistant_content=None,
        )

        announced = _announce_staged_review_handoff(result, prose)

        assert announced.message.count(no_tool_policy._TRUSTED_NOTICE_SEPARATOR) == 1
        assert visible_message_segments(content=announced.message, raw_content=announced.raw_assistant_content) == (
            AssistantTextSegment(prose),
            TrustedSystemNoticeSegment(_INTERPRETATION_REVIEW_HANDOFF_NOTICE),
        )

    def test_green_tail_gets_the_bare_notice_not_the_qualified_one(self) -> None:
        """A green recomputation carries no objection, so nothing may be interpolated."""
        prose = self._prose()
        result = ComposerResult(
            message=prose,
            state=_nonempty_state(),
            runtime_preflight=_valid_result(),
            raw_assistant_content=None,
        )

        announced = _announce_staged_review_handoff(result, prose)

        assert _INTERPRETATION_REVIEW_HANDOFF_FINDINGS_FOOTER not in announced.message
        assert visible_message_segments(content=announced.message, raw_content=announced.raw_assistant_content) == (
            AssistantTextSegment(prose),
            TrustedSystemNoticeSegment(_INTERPRETATION_REVIEW_HANDOFF_NOTICE),
        )


class TestAdvisorRepairPublicResult:
    def test_bare_review_message_without_findings(self) -> None:
        published = _replace_advisor_repair_public_result(_handoff_composer_result())
        assert published.message == no_tool_policy.ADVISOR_REPAIR_REVIEW_PUBLIC_MESSAGE

    def test_qualified_message_with_findings(self) -> None:
        published = _replace_advisor_repair_public_result(
            _handoff_composer_result(),
            outstanding_findings=_structural_failure_result(),
        )
        assert "ready for the required review" not in published.message
        assert "must be fixed before this pipeline can run" in published.message
        assert "(none - dynamic schema)" in published.message

    def _signoff_failed_composer_result(self) -> ComposerResult:
        return ComposerResult(
            message="internal repair-cohort prose",
            state=_empty_state(),
            runtime_preflight=_signoff_failed_handoff_result(),
            raw_assistant_content=None,
        )

    def test_signoff_failed_handoff_without_findings_keeps_bare_notice(self) -> None:
        published = _replace_advisor_repair_public_result(self._signoff_failed_composer_result())
        assert _ADVISOR_SIGNOFF_PENDING_HANDOFF_NOTICE in published.message
        assert "(none - dynamic schema)" not in published.message

    def test_signoff_failed_handoff_names_outstanding_findings(self) -> None:
        """elspeth-ac85b0ab0e: the signoff-failed sub-branch must not drop findings.

        Battery round 7 g03 terminated on the bare pending-handoff notice while
        the masked re-validation would have named an edge-contract violation —
        this branch short-circuited BEFORE the ``outstanding_findings`` branch,
        so the operator was told only to resolve review cards that could not
        make the pipeline runnable.
        """
        published = _replace_advisor_repair_public_result(
            self._signoff_failed_composer_result(),
            outstanding_findings=_structural_failure_result(),
        )
        assert _ADVISOR_SIGNOFF_PENDING_HANDOFF_NOTICE in published.message
        assert "(none - dynamic schema)" in published.message


class TestAttemptPreflightRepairHandoffVerification:
    """The repair gate must verify a handoff-shaped preflight before standing aside.

    elspeth-ac85b0ab0e (battery round 7, g03): the strict ledger halts at
    ``review_interpretations`` before the graph/schema stages, so a
    handoff-shaped result cannot support the claim "the review is all that
    remains". The gate previously honoured that claim unverified and returned
    False, letting the loop terminate over a composition whose persisted
    record it had been correctly told is invalid.
    """

    async def _attempt(
        self,
        service: ComposerServiceImpl,
        fake: _RecordingValidatePipeline,
        monkeypatch,
        *,
        repair_turns_used: int = 0,
    ) -> tuple[bool, list[ComposerMessage]]:
        monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
        llm_messages: list[ComposerMessage] = []
        fired = await service._completion._attempt_preflight_repair(
            state=_nonempty_state(),
            llm_messages=llm_messages,
            user_id="user-1",
            session_id=None,
            last_runtime_preflight=None,
            runtime_preflight_cache=service._preflight.new_cache(),
            initial_version=1,
            session_scope="session:test",
            recorder=SimpleNamespace(llm_calls=()),
            repair_turns_used=repair_turns_used,
            plugin_snapshot=MagicMock(spec=PluginAvailabilitySnapshot),
        )
        return fired, llm_messages

    @pytest.mark.anyio
    async def test_unverified_handoff_injects_repair_from_masked_findings(self, service, monkeypatch) -> None:
        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_structural_failure_result())
        fired, llm_messages = await self._attempt(service, fake, monkeypatch)
        assert fired is True
        assert fake.calls == [False, True]
        assert len(llm_messages) == 1
        assert isinstance(llm_messages[0], UserMessage)
        assert "Pre-finalisation runtime preflight" in llm_messages[0].content
        assert "(none - dynamic schema)" in llm_messages[0].content

    @pytest.mark.anyio
    async def test_verified_pure_handoff_stands_aside(self, service, monkeypatch) -> None:
        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_valid_result())
        fired, llm_messages = await self._attempt(service, fake, monkeypatch)
        assert fired is False
        assert fake.calls == [False, True]
        assert llm_messages == []

    @pytest.mark.anyio
    async def test_cross_turn_invalid_state_triggers_repair_on_unmutated_turn(self, service, monkeypatch) -> None:
        """elspeth-ac85b0ab0e cross-turn arm: prior-turn damage cannot finalize bare.

        A state made invalid on a PRIOR turn arrives here unmutated
        (``version == initial_version``) with no preview this turn, so the
        old gate saw ``runtime_result is None`` and stood aside — a
        prose-only "done" then finalized bare over a persisted
        ``is_valid=False`` record. The Stage-1 probe (``state.validate()``)
        now triggers the real preflight, and the repair gate fires.
        """
        fake = _RecordingValidatePipeline(strict=_structural_failure_result(), tolerant=_valid_result())
        monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
        llm_messages: list[ComposerMessage] = []
        fired = await service._completion._attempt_preflight_repair(
            state=_nonempty_state(version=1),
            llm_messages=llm_messages,
            user_id="user-1",
            session_id=None,
            last_runtime_preflight=None,
            runtime_preflight_cache=service._preflight.new_cache(),
            initial_version=1,
            session_scope="session:test",
            recorder=SimpleNamespace(llm_calls=()),
            repair_turns_used=0,
            plugin_snapshot=MagicMock(spec=PluginAvailabilitySnapshot),
        )
        assert fired is True
        assert fake.calls == [False]
        assert len(llm_messages) == 1
        assert isinstance(llm_messages[0], UserMessage)
        assert "(none - dynamic schema)" in llm_messages[0].content

    @pytest.mark.anyio
    async def test_cross_turn_probe_skips_preflight_when_stage_one_is_clean(self, service, monkeypatch) -> None:
        """The Stage-1 probe must be the ONLY cost on clean conversational turns.

        An unmutated state whose own ``validate()`` passes gets no runtime
        preflight at all — the cross-turn arm exists to catch prior-turn
        damage, not to tax every chat turn with a dry-run through the engine.
        """
        fake = _RecordingValidatePipeline(strict=_structural_failure_result(), tolerant=_valid_result())
        monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
        clean_state = MagicMock(spec=CompositionState)
        clean_state.version = 1
        clean_state.validate.return_value = SimpleNamespace(is_valid=True)
        clean_state.sources = {
            "source": SourceSpec(plugin="csv", on_success="rows", options={"path": "input.csv"}, on_validation_failure="discard")
        }
        clean_state.nodes = ()
        clean_state.edges = ()
        clean_state.outputs = (OutputSpec(name="main", plugin="csv", options={"path": "out.csv"}, on_write_failure="discard"),)
        result = await service._preflight.turn_runtime_preflight(
            state=clean_state,
            user_id="user-1",
            session_id=None,
            last_runtime_preflight=None,
            runtime_preflight_cache=service._preflight.new_cache(),
            initial_version=1,
            session_scope="session:test",
            recorder=SimpleNamespace(llm_calls=()),
            plugin_snapshot=MagicMock(spec=PluginAvailabilitySnapshot),
        )
        assert result is None
        assert fake.calls == []
        clean_state.validate.assert_called_once_with()

    @pytest.mark.anyio
    async def test_exhausted_budget_short_circuits_before_any_validation(self, service, monkeypatch) -> None:
        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_structural_failure_result())
        fired, llm_messages = await self._attempt(
            service,
            fake,
            monkeypatch,
            repair_turns_used=_MAX_REPAIR_TURNS,
        )
        assert fired is False
        assert fake.calls == []
        assert llm_messages == []


class TestPendingHandoffOutstandingFindings:
    @pytest.mark.anyio
    @pytest.mark.parametrize("same_operation", [False, True])
    @pytest.mark.parametrize("has_blob", [False, True])
    @pytest.mark.parametrize("abandon", ["cancel", "timeout"])
    async def test_cancelled_preflight_coalesces_only_compatible_blob_operation(
        self, service, monkeypatch, same_operation: bool, has_blob: bool, abandon: str
    ) -> None:
        state = _nonempty_state(version=1)
        if has_blob:
            state = replace(
                state,
                sources={
                    "source": replace(
                        state.sources["source"],
                        options={"path": {"blob_ref": "5b7a4e0e-9e4a-4f0b-8d3e-2c0e1f0d3a4b", "mode": "inline_content"}},
                    )
                },
            )
        first_context = SessionOperationContext(
            fence=SessionOperationFence("session:test", "operation-1", "lease-1", 1),
            operation_kind=SessionOperationKind.COMPOSE,
        )
        second_context = (
            first_context
            if same_operation
            else replace(first_context, fence=SessionOperationFence("session:test", "operation-2", "lease-2", 2))
        )
        started = asyncio.Event()
        release = asyncio.Event()
        contexts: list[SessionOperationContext | None] = []

        def preflight(*_args: Any, session_operation_context: SessionOperationContext | None = None) -> ValidationResult:
            contexts.append(session_operation_context)
            return _structural_failure_result() if session_operation_context == second_context and not same_operation else _valid_result()

        async def controlled_worker(func, *args):
            result = func(*args)
            started.set()
            await release.wait()
            return result

        monkeypatch.setattr(service._preflight, "runtime_preflight", preflight)
        monkeypatch.setattr(preflight_module, "run_sync_in_worker", controlled_worker)

        async def check(context: SessionOperationContext, *, deadline: float | None = None) -> ValidationResult:
            return await service._preflight.cached_runtime_preflight(
                state,
                user_id="user-1",
                session_id="session:test",
                cache=service._preflight.new_cache(),
                initial_version=1,
                session_scope="session:test",
                session_operation_context=context,
                deadline=deadline,
            )

        deadline = asyncio.get_running_loop().time() + 0.1 if abandon == "timeout" else None
        first = asyncio.create_task(check(first_context, deadline=deadline))
        await asyncio.wait_for(started.wait(), timeout=60)
        if abandon == "cancel":
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            with pytest.raises(ComposerRuntimePreflightError):
                await first
        second = asyncio.create_task(check(second_context))
        try:
            # Let the second caller join/start its worker before releasing the
            # first worker, whose lifetime survives its cancelled caller.
            await asyncio.sleep(0)
            release.set()
            result = await asyncio.wait_for(second, timeout=60)
        finally:
            release.set()
        if has_blob and not same_operation:
            assert not result.is_valid
            assert contexts == [first_context, second_context]
        else:
            assert result.is_valid
            assert contexts == [first_context if has_blob else None]

    async def _findings(self, service: ComposerServiceImpl, fake: _RecordingValidatePipeline, monkeypatch) -> ValidationResult | None:
        monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
        return await service._preflight.pending_handoff_outstanding_findings(
            _empty_state(),
            user_id="user-1",
            session_id=None,
            cache=service._preflight.new_cache(),
            initial_version=1,
            session_scope="session:test",
            plugin_snapshot=MagicMock(spec=PluginAvailabilitySnapshot),
        )

    @pytest.mark.anyio
    async def test_red_tolerant_pass_returns_findings(self, service, monkeypatch) -> None:
        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_structural_failure_result())
        findings = await self._findings(service, fake, monkeypatch)
        assert fake.calls == [True]
        assert findings is not None
        assert not findings.is_valid

    @pytest.mark.anyio
    async def test_green_tolerant_pass_returns_none(self, service, monkeypatch) -> None:
        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_valid_result())
        findings = await self._findings(service, fake, monkeypatch)
        assert fake.calls == [True]
        assert findings is None

    @pytest.mark.anyio
    async def test_tolerant_and_strict_cache_entries_do_not_collide(self, service, monkeypatch) -> None:
        """One state, one cache: the strict entry must not satisfy the tolerant lookup."""
        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_structural_failure_result())
        monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
        state = _empty_state()
        cache = service._preflight.new_cache()
        snapshot = MagicMock(spec=PluginAvailabilitySnapshot)
        strict = await service._preflight.cached_runtime_preflight(
            state,
            user_id="user-1",
            session_id=None,
            cache=cache,
            initial_version=1,
            session_scope="session:test",
            plugin_snapshot=snapshot,
        )
        tolerant = await service._preflight.cached_runtime_preflight(
            state,
            user_id="user-1",
            session_id=None,
            cache=cache,
            initial_version=1,
            session_scope="session:test",
            plugin_snapshot=snapshot,
            interpretation_tolerant=True,
        )
        assert fake.calls == [False, True]
        assert strict is not tolerant
        assert any(blocker.code == INTERPRETATION_REVIEW_PENDING_CODE for blocker in strict.readiness.blockers)
        assert all(blocker.code != INTERPRETATION_REVIEW_PENDING_CODE for blocker in tolerant.readiness.blockers)

    @pytest.mark.anyio
    async def test_blob_reference_preflight_rechecks_unchanged_state(self, service, monkeypatch) -> None:
        """A once-ready upload can become unavailable without a state version change."""
        state = _nonempty_state(version=1)
        state = replace(
            state,
            sources={
                "source": replace(
                    state.sources["source"],
                    options={
                        "path": {
                            "blob_ref": "5b7a4e0e-9e4a-4f0b-8d3e-2c0e1f0d3a4b",
                            "mode": "inline_content",
                            "sha256": "a" * 64,
                        }
                    },
                )
            },
        )
        calls = 0

        def changing_preflight(*_args: Any, **_kwargs: Any) -> ValidationResult:
            nonlocal calls
            calls += 1
            return _valid_result() if calls == 1 else _structural_failure_result()

        monkeypatch.setattr(preflight_module, "validate_pipeline", changing_preflight)
        cache = service._preflight.new_cache()
        snapshot = MagicMock(spec=PluginAvailabilitySnapshot)
        first = await service._preflight.reuse_or_recompute_runtime_preflight(
            state=state,
            user_id="user-1",
            session_id=None,
            last_runtime_preflight=None,
            runtime_preflight_cache=cache,
            initial_version=1,
            session_scope="session:test",
            llm_calls=(),
            plugin_snapshot=snapshot,
        )
        second = await service._preflight.reuse_or_recompute_runtime_preflight(
            state=state,
            user_id="user-1",
            session_id=None,
            last_runtime_preflight=first,
            runtime_preflight_cache=cache,
            initial_version=1,
            session_scope="session:test",
            llm_calls=(),
            plugin_snapshot=snapshot,
        )
        assert calls == 2
        assert first is not None and first.is_valid
        assert second is not None and not second.is_valid

    @pytest.mark.anyio
    async def test_preview_and_completion_tolerant_passes_share_one_engine_run(self, service, monkeypatch) -> None:
        """elspeth-229e9e8195: the preview-path tolerant entry (tool_batch wires
        it with the compose loop's shared cache and snapshot) must satisfy the
        completion path's ``_pending_handoff_outstanding_findings`` lookup —
        one engine run per state, not one per surface."""
        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_structural_failure_result())
        monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
        state = _empty_state()
        cache = service._preflight.new_cache()
        snapshot = MagicMock(spec=PluginAvailabilitySnapshot)
        # Preview path (tool_batch): strict, then — handoff-shaped — tolerant.
        await service._preflight.cached_runtime_preflight(
            state,
            user_id="user-1",
            session_id=None,
            cache=cache,
            initial_version=1,
            session_scope="session:test",
            plugin_snapshot=snapshot,
        )
        preview_tolerant = await service._preflight.cached_runtime_preflight(
            state,
            user_id="user-1",
            session_id=None,
            cache=cache,
            initial_version=1,
            session_scope="session:test",
            plugin_snapshot=snapshot,
            interpretation_tolerant=True,
        )
        assert fake.calls == [False, True]
        # Completion path: same cache, same snapshot — no third engine run.
        findings = await service._preflight.pending_handoff_outstanding_findings(
            state,
            user_id="user-1",
            session_id=None,
            cache=cache,
            initial_version=1,
            session_scope="session:test",
            plugin_snapshot=snapshot,
        )
        assert fake.calls == [False, True]
        assert findings is preview_tolerant


class TestPlannerPreviewPreflightStructuralCallback:
    """``_planner_preview_preflight`` wires the tolerant callback only for a
    handoff-shaped strict verdict (elspeth-229e9e8195)."""

    def _nonempty_state(self) -> CompositionState:
        return _empty_state().with_source(
            SourceSpec(
                plugin="csv",
                on_success="main",
                options={"path": "/data/in.csv", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            )
        )

    async def _callbacks(self, service: ComposerServiceImpl, fake: _RecordingValidatePipeline, monkeypatch):
        monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
        return await service._planning_application._planner_preview_preflight(
            self._nonempty_state(),
            user_id="user-1",
            session_id="session-1",
            plugin_snapshot=MagicMock(spec=PluginAvailabilitySnapshot),
        )

    @pytest.mark.anyio
    async def test_handoff_strict_wires_both_callbacks(self, service, monkeypatch) -> None:
        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_structural_failure_result())
        callbacks = await self._callbacks(service, fake, monkeypatch)
        assert fake.calls == [False, True]
        assert callbacks.runtime is not None
        assert callbacks.structural is not None
        state = self._nonempty_state()
        assert callbacks.runtime(state).readiness.completion_ready is True
        assert callbacks.structural(state).errors[0].error_code == "graph_structure"

    @pytest.mark.anyio
    async def test_non_handoff_strict_leaves_structural_unwired(self, service, monkeypatch) -> None:
        fake = _RecordingValidatePipeline(strict=_structural_failure_result(), tolerant=_valid_result())
        callbacks = await self._callbacks(service, fake, monkeypatch)
        assert fake.calls == [False]
        assert callbacks.runtime is not None
        assert callbacks.structural is None

    @pytest.mark.anyio
    async def test_tolerant_failure_degrades_to_strict_only(self, service, monkeypatch) -> None:
        """A tolerant-pass crash must not kill the planner request: the strict
        callback survives and the structural one is simply absent."""
        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_structural_failure_result())
        original_call = fake.__call__

        def crash_on_tolerant(*args: Any, **kwargs: Any) -> ValidationResult:
            if kwargs.get("allow_pending_interpretation_placeholders"):
                fake.calls.append(True)
                raise RuntimeError("synthetic tolerant preflight bug")
            return original_call(*args, **kwargs)

        monkeypatch.setattr(preflight_module, "validate_pipeline", crash_on_tolerant)
        callbacks = await service._planning_application._planner_preview_preflight(
            self._nonempty_state(),
            user_id="user-1",
            session_id="session-1",
            plugin_snapshot=MagicMock(spec=PluginAvailabilitySnapshot),
        )
        assert fake.calls == [False, True]
        assert callbacks.runtime is not None
        assert callbacks.structural is None


class TestOutstandingFindingsDetail:
    """The objection-or-fallback rule must gate on truthiness, not ``is not None``.

    Validator messages and check details are plain strings with no minimum
    length; an empty-string objection formatted into the wrapped notice
    produces ``Cause: \\n\\n`` — a shape ``_split_wrapped_diagnostic`` rejects,
    demoting the entire trusted suffix to one untrusted segment.
    """

    def test_none_findings_mean_pure_handoff(self) -> None:
        assert advisor_policy.outstanding_findings_detail(None) is None

    def test_leading_objection_passes_through(self) -> None:
        detail = advisor_policy.outstanding_findings_detail(_structural_failure_result())
        assert detail == "consumer requires ['llm_response'], producer guarantees (none - dynamic schema)"

    def test_empty_string_error_message_falls_back(self) -> None:
        from elspeth.web.execution.schemas import ValidationError

        result = _structural_failure_result().model_copy(
            update={
                "errors": [
                    ValidationError(
                        component_id="mapper",
                        component_type="transform",
                        message="",
                        suggestion=None,
                        error_code="graph_structure",
                    )
                ]
            }
        )
        assert advisor_policy.outstanding_findings_detail(result) == "run validation for details."

    def test_empty_string_check_detail_falls_back(self) -> None:
        result = _structural_failure_result().model_copy(
            update={
                "errors": [],
                "checks": [ValidationCheck(name="graph_structure", passed=False, detail="", affected_nodes=(), outcome_code=None)],
            }
        )
        assert advisor_policy.outstanding_findings_detail(result) == "run validation for details."


class TestTolerantHandoffShapeIsReported:
    """A handoff-shaped TOLERANT result is structurally impossible today and must stay noisy.

    Under ``allow_pending_placeholders=True`` the ``review_interpretations``
    stage materializes via ``materialize_state_for_authoring``, which never
    returns ``InterpretationReviewPending`` — so the
    ``INTERPRETATION_REVIEW_PENDING`` blocker cannot appear in a tolerant
    result, and a pure handoff is confirmed by ``tolerant.is_valid`` alone.
    If that invariant is ever broken upstream, the verification must REPORT
    the invalid tolerant result (fail-noisy) rather than silently confirm the
    handoff on shape alone, which would revive the g03 bare-notice defect for
    a population nobody verified.
    """

    @pytest.mark.anyio
    async def test_handoff_shaped_tolerant_result_is_reported_not_confirmed(self, service, monkeypatch) -> None:
        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_handoff_result())
        monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
        findings = await service._preflight.pending_handoff_outstanding_findings(
            _empty_state(),
            user_id="user-1",
            session_id=None,
            cache=service._preflight.new_cache(),
            initial_version=1,
            session_scope="session:test",
            plugin_snapshot=MagicMock(spec=PluginAvailabilitySnapshot),
        )
        assert findings is not None
        assert not findings.is_valid

    def test_tolerant_materialization_never_reports_pending(self) -> None:
        """Pin the upstream invariant the confirm rule rests on: the authoring
        materializer returns a state, never ``InterpretationReviewPending``."""
        import inspect

        from elspeth.web.interpretation_state import materialize_state_for_authoring

        signature = inspect.signature(materialize_state_for_authoring)
        assert signature.return_annotation == "CompositionState"


class TestCrossTurnRepairLedger:
    """One cross-turn repair campaign per broken-state identity (elspeth-ac85b0ab0e review).

    Without the ledger, EVERY later prose-only message over a persistently
    broken wired state re-injected a full hidden repair campaign — engine
    dry-run plus up to ``_MAX_REPAIR_TURNS`` model turns with mutation
    pressure the user never asked for, unbounded across turns.
    """

    async def _attempt_cross_turn(
        self,
        service: ComposerServiceImpl,
        fake: _RecordingValidatePipeline,
        monkeypatch,
        snapshot: PluginAvailabilitySnapshot,
        *,
        repair_turns_used: int = 0,
        cache=None,
        version: int = 1,
        state: CompositionState | None = None,
    ) -> tuple[bool, list[ComposerMessage]]:
        monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
        llm_messages: list[ComposerMessage] = []
        fired = await service._completion._attempt_preflight_repair(
            state=state if state is not None else _nonempty_state(version=version),
            llm_messages=llm_messages,
            user_id="user-1",
            session_id=None,
            last_runtime_preflight=None,
            runtime_preflight_cache=cache if cache is not None else service._preflight.new_cache(),
            initial_version=1,
            session_scope="session:test",
            recorder=SimpleNamespace(llm_calls=()),
            repair_turns_used=repair_turns_used,
            plugin_snapshot=snapshot,
        )
        return fired, llm_messages

    @pytest.mark.anyio
    async def test_second_compose_call_over_same_broken_state_is_suppressed(self, service, monkeypatch) -> None:
        fake = _RecordingValidatePipeline(strict=_structural_failure_result(), tolerant=_valid_result())
        snapshot = MagicMock(spec=PluginAvailabilitySnapshot)
        first_fired, first_messages = await self._attempt_cross_turn(service, fake, monkeypatch, snapshot)
        assert first_fired is True
        assert len(first_messages) == 1
        # A later compose call (fresh per-call cache, budget reset) over the
        # SAME unchanged broken state: the campaign already ran, so the gate
        # stands aside and the finalize path surfaces the red suffix instead.
        second_fired, second_messages = await self._attempt_cross_turn(service, fake, monkeypatch, snapshot)
        assert second_fired is False
        assert second_messages == []

    @pytest.mark.anyio
    async def test_in_call_second_repair_turn_still_fires(self, service, monkeypatch) -> None:
        """The ledger bounds campaigns across compose calls, not the in-call budget."""
        fake = _RecordingValidatePipeline(strict=_structural_failure_result(), tolerant=_valid_result())
        snapshot = MagicMock(spec=PluginAvailabilitySnapshot)
        cache = service._preflight.new_cache()
        first_fired, _ = await self._attempt_cross_turn(service, fake, monkeypatch, snapshot, cache=cache)
        assert first_fired is True
        second_fired, second_messages = await self._attempt_cross_turn(
            service, fake, monkeypatch, snapshot, repair_turns_used=1, cache=cache
        )
        assert second_fired is True
        assert len(second_messages) == 1

    @pytest.mark.anyio
    async def test_mutated_turn_repairs_are_not_ledgered(self, service, monkeypatch) -> None:
        """Model-caused breakage on a mutated turn keeps its repair chance every time."""
        fake = _RecordingValidatePipeline(strict=_structural_failure_result(), tolerant=_valid_result())
        snapshot = MagicMock(spec=PluginAvailabilitySnapshot)
        first_fired, _ = await self._attempt_cross_turn(service, fake, monkeypatch, snapshot, version=2)
        second_fired, second_messages = await self._attempt_cross_turn(service, fake, monkeypatch, snapshot, version=2)
        assert first_fired is True
        assert second_fired is True
        assert len(second_messages) == 1

    @pytest.mark.anyio
    async def test_changed_state_content_starts_a_fresh_campaign(self, service, monkeypatch) -> None:
        fake = _RecordingValidatePipeline(strict=_structural_failure_result(), tolerant=_valid_result())
        snapshot = MagicMock(spec=PluginAvailabilitySnapshot)
        first_fired, _ = await self._attempt_cross_turn(service, fake, monkeypatch, snapshot)
        assert first_fired is True
        renamed = _nonempty_state(version=1).with_metadata({"name": "renamed"})
        changed = CompositionState(
            source=renamed.sources["source"],
            nodes=renamed.nodes,
            edges=renamed.edges,
            outputs=renamed.outputs,
            metadata=renamed.metadata,
            version=1,
        )
        fired, llm_messages = await self._attempt_cross_turn(service, fake, monkeypatch, snapshot, state=changed)
        assert fired is True
        assert len(llm_messages) == 1


class TestPendingHandoffVerificationDeadline:
    """The masked re-validation must respect the compose deadline (elspeth-ac85b0ab0e review).

    The END-gate terminal awaits this verification on last-chance turns; an
    uncapped worker timeout could overrun the compose deadline by the full
    configured preflight timeout.
    """

    @pytest.mark.anyio
    async def test_expired_deadline_fails_the_verification_promptly(self, service, monkeypatch) -> None:
        import asyncio

        fake = _RecordingValidatePipeline(strict=_handoff_result(), tolerant=_structural_failure_result())
        monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
        expired = asyncio.get_running_loop().time() - 1.0
        with pytest.raises(ComposerRuntimePreflightError):
            await service._preflight.pending_handoff_outstanding_findings(
                _empty_state(),
                user_id="user-1",
                session_id=None,
                cache=service._preflight.new_cache(),
                initial_version=1,
                session_scope="session:test",
                plugin_snapshot=MagicMock(spec=PluginAvailabilitySnapshot),
                deadline=expired,
            )
