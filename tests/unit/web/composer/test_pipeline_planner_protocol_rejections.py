"""Planner response-protocol rejections that must stay classified and repairable.

Covers parser/loop classification seams in ``pipeline_planner``:

* over-cap tool batches report ``TOOL_CALLS_EXHAUSTED`` (not a provider fault);
* a terminal proposal batched with discovery calls is a repairable protocol
  rejection that closes the tool protocol and charges the repair budget;
* a tool call cut off by the provider's own output limit below the configured
  completion cap (``finish_reason='length'``) is repaired as a truncation;
* malformed responses are audited and re-requested within the budget shared
  with unusable prose replies.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch
from uuid import UUID

import pytest
from litellm import ModelResponse
from sqlalchemy import select

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus, ToolContractDialect
from elspeth.contracts.composer_messages import AssistantMessage, ToolCallRecord, lower_for_provider
from elspeth.contracts.composer_planner_audit import (
    ComposerPlannerAttemptLedTo,
    ComposerPlannerAttemptOutcome,
    ComposerPlannerAttemptPhase,
    ComposerPlannerCode,
)
from elspeth.contracts.errors import ComposerOwnedSettlementFailure
from elspeth.core.canonical import stable_hash
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer import pipeline_planner
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptOwner
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.discovery_response import CorruptDiscoveryResultError
from elspeth.web.composer.pipeline_planner import (
    PipelinePlannerError,
    PlannerCustodyConfig,
    PlannerOriginatingMessage,
    _parse_response_tool_calls,
)
from elspeth.web.composer.prompt_guard import PromptGuardMount, PromptGuardRefused
from elspeth.web.composer.protocol import ComposerAdmissionRefused
from elspeth.web.composer.tool_offer import ToolOffer
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.turn_effects import TurnEvidence
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material
from elspeth.web.credential_scan import CredentialScanSurface
from elspeth.web.interpretation_state import UnregisteredStoredDecisionReviewError
from elspeth.web.required_executor import RequiredGenerationUnavailable
from elspeth.web.sessions.models import chat_messages_table
from elspeth.web.sessions.routes._helpers import freeform_planner_progress_reason
from tests.helpers.prompt_guard_shield import _Shield
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.composer.test_pipeline_planner import (
    _budget,
    _Choice,
    _custody,
    _empty_state,
    _Function,
    _lifecycle,
    _Message,
    _pipeline,
    _plan,
    _planner_usage,
    _Response,
    _response,
    _response_with_call_id,
    _ScriptedCompletion,
    _session_context,
    _text_response,
    _ToolCall,
)

_HATCH_OVERRIDES = {
    "escape_hatch_model": "openrouter/advisor-under-test",
    "escape_hatch_provider": "openrouter",
}


@asynccontextmanager
async def _planner_evidence(tmp_path: Path) -> AsyncIterator[tuple[TurnEvidence, PlannerOriginatingMessage, PlannerCustodyConfig]]:
    engine, origin = await _session_context()
    try:
        with fenced_operation_context(engine, origin.session_id) as context:
            evidence = TurnEvidence(
                session_id=origin.session_id,
                session_operation_context=context,
                request_id=origin.message_id,
                request=origin.content,
                initial_state_id=None,
                initial_state=_empty_state(),
            )
            custody = replace(
                _custody(tmp_path),
                session_engine=engine,
                session_operation_context=context,
                session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
            )
            yield evidence, origin, custody
    finally:
        engine.dispose()


# --------------------------------------------------------------------------- #
# Over-cap tool batches                                                        #
# --------------------------------------------------------------------------- #


def _four_discovery_calls() -> _Response:
    return _response(("list_sources", {}), ("list_sinks", {}), ("list_models", {}), ("list_transforms", {}))


def test_parser_classifies_over_cap_batch_as_tool_calls_exhausted() -> None:
    response = _four_discovery_calls()

    with pytest.raises(PipelinePlannerError, match="per-turn tool call limit") as caught:
        _parse_response_tool_calls(
            response,
            max_tool_calls=3,
            dialect=ToolContractDialect.NONE,
            offer=ToolOffer(("list_sources", "list_sinks", "emit_pipeline_proposal")),
        )

    assert caught.value.code == "tool_calls_exhausted"


@pytest.mark.asyncio
@pytest.mark.parametrize("hatch", [False, True], ids=["no-hatch", "hatch-configured"])
async def test_over_cap_batch_reaches_the_tool_call_cap_disposition(
    tmp_path: Path,
    tool_context: ToolContext,
    hatch: bool,
) -> None:
    completion = _ScriptedCompletion(_four_discovery_calls())
    recorder = BufferingRecorder()
    overrides: dict[str, object] = {"max_tool_calls_per_turn": 3}
    if hatch:
        overrides.update(_HATCH_OVERRIDES)

    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            model_overrides=overrides,
        )

    assert caught.value.code == "tool_calls_exhausted"
    assert freeform_planner_progress_reason(caught.value.code) == "tool_call_cap_exceeded"
    assert len(completion.requests) == 1
    # The provider call is still audited even though the loop never runs.
    (llm_call,) = recorder.llm_calls
    assert llm_call.planner_call_ordinal == 1
    (attempt,) = recorder.planner_attempts
    assert attempt.outcome is ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED
    assert attempt.planner_code is ComposerPlannerCode.TOOL_CALLS_EXHAUSTED
    assert attempt.led_to is ComposerPlannerAttemptLedTo.TERMINAL
    assert recorder.invocations == ()


# --------------------------------------------------------------------------- #
# Terminal proposal batched with discovery                                     #
# --------------------------------------------------------------------------- #


def _terminal_with_sibling(tmp_path: Path) -> _Response:
    return _response(("list_sources", {}), ("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)}))


@pytest.mark.asyncio
async def test_terminal_batched_with_discovery_is_repaired_without_dispatch(
    tmp_path: Path,
    tool_context: ToolContext,
) -> None:
    completion = _ScriptedCompletion(
        _terminal_with_sibling(tmp_path),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)

    assert len(completion.requests) == 2
    assert [candidate.status for candidate in recorder.private_candidates] == ["received_not_dispatched", "accepted"]
    assert recorder.private_candidates[0].admission is None
    assert recorder.private_candidates[1].admission is not None
    assert all(type(candidate.status) is str and candidate.result_canonical is None for candidate in recorder.private_candidates)
    assert "pipeline" in json.loads(recorder.private_candidates[0].arguments_canonical)
    assert recorder.llm_calls[0].status is ComposerLLMCallStatus.SUCCESS
    # Neither the discovery sibling nor the batched proposal was executed.
    assert [invocation.tool_name for invocation in recorder.invocations if invocation.tool_name == "list_sources"] == []
    repair_messages = completion.requests[1]["messages"]
    assistant_index = max(
        index
        for index, message in enumerate(repair_messages)
        if message["role"] == "assistant" and len(message.get("tool_calls") or ()) == 2
    )
    replies = repair_messages[assistant_index + 1 : assistant_index + 3]
    assert [message["role"] for message in replies] == ["tool", "tool"]
    assert [message["tool_call_id"] for message in replies] == ["call-1", "call-2"]
    for reply in replies:
        content = json.loads(reply["content"])
        assert content["success"] is False
        assert content["error_code"] == "terminal_call_not_alone"
        assert "emit_pipeline_proposal must be the only tool call" in content["message"]
    first_attempt = recorder.planner_attempts[0]
    assert first_attempt.outcome is ComposerPlannerAttemptOutcome.GUARD_FIRED
    assert first_attempt.led_to is ComposerPlannerAttemptLedTo.REPAIR
    assert recorder.planner_attempts[-1].outcome is ComposerPlannerAttemptOutcome.ACCEPTED


@pytest.mark.asyncio
async def test_terminal_batched_with_discovery_spends_repair_budget_then_terminates(
    tmp_path: Path,
    tool_context: ToolContext,
) -> None:
    completion = _ScriptedCompletion(_terminal_with_sibling(tmp_path))
    recorder = BufferingRecorder()

    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            repair_budget=0,
        )

    assert caught.value.code == "repair_exhausted"
    assert len(completion.requests) == 1
    (candidate,) = recorder.private_candidates
    assert type(candidate.status) is str and candidate.status == "received_not_dispatched"
    assert candidate.result_canonical is None
    (attempt,) = recorder.planner_attempts
    assert attempt.outcome is ComposerPlannerAttemptOutcome.GUARD_FIRED
    assert attempt.planner_code is ComposerPlannerCode.REPAIR_EXHAUSTED
    assert attempt.led_to is ComposerPlannerAttemptLedTo.TERMINAL
    assert recorder.invocations == ()


@pytest.mark.asyncio
async def test_terminal_batched_with_discovery_goes_to_hatch_when_budget_spent(
    tmp_path: Path,
    tool_context: ToolContext,
) -> None:
    completion = _ScriptedCompletion(
        _terminal_with_sibling(tmp_path),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    await _plan(
        tmp_path=tmp_path,
        tool_context=tool_context,
        completion=completion,
        recorder=recorder,
        repair_budget=0,
        model_overrides=_HATCH_OVERRIDES,
    )

    assert len(completion.requests) == 2
    assert completion.requests[1]["model"] == "openrouter/advisor-under-test"
    first_attempt = recorder.planner_attempts[0]
    assert first_attempt.planner_code is ComposerPlannerCode.REPAIR_EXHAUSTED
    assert first_attempt.led_to is ComposerPlannerAttemptLedTo.HATCH
    # The hatch receives only retained protocol-complete turns. The rejected
    # mixed proposal/discovery turn executed neither call and is omitted.
    hatch_messages = completion.requests[1]["messages"]
    tool_replies = [message for message in hatch_messages if message["role"] == "tool"]
    assert tool_replies == []
    assert not any(message["role"] == "assistant" and message.get("tool_calls") for message in hatch_messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply_kind", ["terminal-with-discovery", "malformed-json", "mixed-recovery", "malformed-recovery", "unreplayable-thinking"]
)
async def test_unusable_hatch_turn_reraises_the_original_exhaustion(
    tmp_path: Path,
    tool_context: ToolContext,
    reply_kind: str,
) -> None:
    """The advisor gets one shot at the puzzle, even when its reply is malformed."""
    hatch_response = {
        "terminal-with-discovery": _terminal_with_sibling(tmp_path),
        "malformed-json": _cut_off_response(completion_tokens=640, finish_reason="tool_calls"),
        "mixed-recovery": _response(("list_sources", {}), ("handoff_to_user", {"action": "park", "message": "Please pause."})),
        "malformed-recovery": _malformed_recovery_response(),
        "unreplayable-thinking": _native_thinking_with_invalid_wire_arguments(),
    }[reply_kind]
    completion = _ScriptedCompletion(_terminal_with_sibling(tmp_path), hatch_response)
    model_overrides = dict(_HATCH_OVERRIDES)
    if reply_kind == "unreplayable-thinking":
        model_overrides["escape_hatch_tool_contract_dialect"] = ToolContractDialect.OPENAI_STRICT

    recorder = BufferingRecorder()

    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            repair_budget=0,
            model_overrides=model_overrides,
        )

    assert caught.value.code == "repair_exhausted"
    assert len(completion.requests) == 2
    assert completion.requests[1]["model"] == "openrouter/advisor-under-test"
    assert recorder.invocations == ()
    assert [attempt.led_to for attempt in recorder.planner_attempts] == [
        ComposerPlannerAttemptLedTo.HATCH,
        ComposerPlannerAttemptLedTo.TERMINAL,
    ]
    hatch_attempt = recorder.planner_attempts[-1]
    assert hatch_attempt.phase is ComposerPlannerAttemptPhase.HATCH
    assert hatch_attempt.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
    assert hatch_attempt.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE


@pytest.mark.asyncio
@pytest.mark.parametrize("hatch", [False, True], ids=["primary", "hatch"])
async def test_unexpected_recovery_parser_error_escapes_planner(tmp_path: Path, tool_context: ToolContext, hatch: bool) -> None:
    recovery = _response(("handoff_to_user", {"action": "park", "message": "Please pause."}))
    responses = (_terminal_with_sibling(tmp_path), recovery) if hatch else (recovery,)
    completion = _ScriptedCompletion(*responses)
    recorder = BufferingRecorder()
    failure = TypeError("unexpected recovery parser failure")

    async with _planner_evidence(tmp_path) as (evidence, origin, custody):
        with (
            patch.object(pipeline_planner, "parse_recovery_tool_call", side_effect=failure) as parse_recovery,
            pytest.raises(TypeError) as caught,
        ):
            await _plan(
                tmp_path=tmp_path,
                tool_context=tool_context,
                completion=completion,
                recorder=recorder,
                repair_budget=0,
                model_overrides=_HATCH_OVERRIDES if hatch else None,
                originating_message=origin,
                custody_config=custody,
                turn_evidence=evidence,
            )

        assert caught.type is TypeError
        assert caught.value is failure
        parse_recovery.assert_called_once()
        assert len(completion.requests) == (2 if hatch else 1)
        if hatch:
            assert completion.requests[-1]["model"] == _HATCH_OVERRIDES["escape_hatch_model"]

        call = recorder.llm_calls[-1]
        (receipt,) = call.private_diagnostics
        facts = json.loads(receipt.result_canonical)
        assert facts["physical_call_id"] == call.call_id
        assert facts["disposition"] == "admitted_receipt"
        assert evidence.current_call_id("planner") == call.call_id
        events = json.loads(evidence.transcript.snapshot().provider_json)["events"]
        (reply,) = (event for event in events if event.get("provider_call_id") == call.call_id)
        assert reply["admission"] == "admitted"


@pytest.mark.asyncio
async def test_unexpected_recovery_parser_error_still_marks_delivered_schema(tmp_path: Path, tool_context: ToolContext) -> None:
    recovery_arguments = {"action": "park", "message": "Please pause."}
    completion = _ScriptedCompletion(
        _response_with_call_id("discover-schema", "get_plugin_schema", {"plugin_type": "source", "name": "csv"}),
        _response_with_call_id("recovery-after-schema", "handoff_to_user", recovery_arguments),
    )
    failure = TypeError("unexpected recovery parser failure")
    marks: list[tuple[str, str]] = []
    mark_rounds: list[int] = []

    def mark_schema_loaded(plugin_type: str, name: str) -> None:
        marks.append((plugin_type, name))
        mark_rounds.append(len(completion.requests))

    with (
        patch.object(pipeline_planner, "parse_recovery_tool_call", autospec=True, side_effect=failure) as parse_recovery,
        pytest.raises(TypeError) as caught,
    ):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            mark_schema_loaded=mark_schema_loaded,
            turn_evidence_initial_state=_empty_state(),
        )

    assert caught.value is failure
    parse_recovery.assert_called_once_with("handoff_to_user", recovery_arguments, "recovery-after-schema")
    assert len(completion.requests) == 2
    assert marks == [("source", "csv")]
    assert mark_rounds == [2]


_SYNTHETIC_CREDENTIAL = "ghp_" + "a" * 36


def _credential_refusal(surface: CredentialScanSurface) -> CredentialMaterialRefused:
    with pytest.raises(CredentialMaterialRefused) as caught:
        require_no_credential_material(_SYNTHETIC_CREDENTIAL, (), surface=surface)
    return caught.value


def _credential_bearing_recovery_reply() -> _Response:
    return _response(("handoff_to_user", {"action": "park", "message": "Please pause. " + _SYNTHETIC_CREDENTIAL}))


@pytest.mark.asyncio
@pytest.mark.parametrize("hatch", [False, True], ids=["primary", "hatch"])
async def test_recovery_parser_credential_refusal_escapes_planner(tmp_path: Path, tool_context: ToolContext, hatch: bool) -> None:
    recovery = _response(("handoff_to_user", {"action": "park", "message": "Please pause."}))
    responses = (_terminal_with_sibling(tmp_path), recovery) if hatch else (recovery,)
    completion = _ScriptedCompletion(*responses)
    recorder = BufferingRecorder()
    refusal = _credential_refusal("composer_recovery_reply")

    with (
        patch.object(pipeline_planner, "parse_recovery_tool_call", autospec=True, side_effect=refusal) as parse_recovery,
        pytest.raises(CredentialMaterialRefused) as caught,
    ):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            repair_budget=0,
            model_overrides=_HATCH_OVERRIDES if hatch else None,
        )

    assert caught.value is refusal
    assert caught.type is CredentialMaterialRefused
    assert caught.value.surface == "composer_recovery_reply"
    parse_recovery.assert_called_once()
    assert len(completion.requests) == (2 if hatch else 1)
    assert recorder.invocations == ()


@pytest.mark.asyncio
async def test_credential_bearing_recovery_control_refused_as_planner_response(tmp_path: Path, tool_context: ToolContext) -> None:
    """The planner-response scan refuses the control before recovery parsing."""
    refused = _credential_bearing_recovery_reply()
    completion = _ScriptedCompletion(refused, refused)
    recorder = BufferingRecorder()

    with pytest.raises(CredentialMaterialRefused) as caught:
        await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)

    assert caught.type is CredentialMaterialRefused
    assert caught.value.surface == "composer_planner_response"
    assert caught.value.from_model_output is True
    assert len(completion.requests) == 2
    assert recorder.invocations == ()
    first_attempt, second_attempt = recorder.planner_attempts
    assert first_attempt.phase is ComposerPlannerAttemptPhase.RESPONSE
    assert first_attempt.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
    assert first_attempt.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE
    assert first_attempt.led_to is ComposerPlannerAttemptLedTo.CONTINUE
    assert second_attempt.phase is ComposerPlannerAttemptPhase.RESPONSE
    assert second_attempt.outcome is ComposerPlannerAttemptOutcome.INTERNAL_ERROR
    assert second_attempt.planner_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", [True, False], ids=["credential", "direct"])
async def test_hatch_admission_refusal_keeps_its_type(tmp_path: Path, tool_context: ToolContext, credential: bool) -> None:
    hatch_reply = (
        _credential_bearing_recovery_reply() if credential else _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)}))
    )
    completion = _ScriptedCompletion(_terminal_with_sibling(tmp_path), hatch_reply)
    recorder = BufferingRecorder()
    refusal = ComposerAdmissionRefused("Hatch reply admission refused")
    admit_provider_reply = AdvisorTranscriptOwner.admit_provider_reply

    def refuse_hatch_reply(owner: AdvisorTranscriptOwner, provider_call_id: str | None) -> None:
        # Transcript admission runs inside the model call after the attempt has begun.
        if completion.requests[-1]["model"] == _HATCH_OVERRIDES["escape_hatch_model"]:
            raise refusal
        admit_provider_reply(owner, provider_call_id)

    admission = (
        nullcontext()
        if credential
        else patch.object(AdvisorTranscriptOwner, "admit_provider_reply", autospec=True, side_effect=refuse_hatch_reply)
    )
    with admission, pytest.raises((ComposerAdmissionRefused, PipelinePlannerError)) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            repair_budget=0,
            model_overrides=_HATCH_OVERRIDES,
        )

    if credential:
        assert caught.type is CredentialMaterialRefused
        assert cast(CredentialMaterialRefused, caught.value).surface == "composer_planner_response"
    else:
        assert caught.value is refusal
    assert len(completion.requests) == 2
    assert completion.requests[-1]["model"] == _HATCH_OVERRIDES["escape_hatch_model"]
    attempt = recorder.planner_attempts[-1]
    assert attempt.phase is ComposerPlannerAttemptPhase.HATCH
    assert attempt.outcome is ComposerPlannerAttemptOutcome.INTERNAL_ERROR
    assert attempt.planner_code is None


@pytest.mark.asyncio
async def test_hatch_exception_group_with_admission_leaf_keeps_its_type(tmp_path: Path, tool_context: ToolContext) -> None:
    await _assert_hatch_group_propagates(tmp_path, tool_context, ComposerAdmissionRefused("Hatch reply admission refused"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        CorruptDiscoveryResultError("Invalid planner card"),
        UnregisteredStoredDecisionReviewError(component_id="step", user_term="undeclared"),
    ],
)
async def test_hatch_exception_group_with_stored_data_leaf_propagates(tmp_path: Path, tool_context: ToolContext, error: Exception) -> None:
    await _assert_hatch_group_propagates(tmp_path, tool_context, error)


async def _assert_hatch_group_propagates(tmp_path: Path, tool_context: ToolContext, refusal: Exception) -> None:
    completion = _ScriptedCompletion(
        _terminal_with_sibling(tmp_path),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    settlement = ComposerOwnedSettlementFailure()
    settlement.__cause__ = RequiredGenerationUnavailable("Required executor generation unavailable")
    group = ExceptionGroup("Provider body and required settlement outcomes", [refusal, settlement])
    admit_provider_reply = AdvisorTranscriptOwner.admit_provider_reply

    def refuse_hatch_reply(owner: AdvisorTranscriptOwner, provider_call_id: str | None) -> None:
        if completion.requests[-1]["model"] == _HATCH_OVERRIDES["escape_hatch_model"]:
            raise group
        admit_provider_reply(owner, provider_call_id)

    with (
        patch.object(AdvisorTranscriptOwner, "admit_provider_reply", autospec=True, side_effect=refuse_hatch_reply),
        pytest.raises((BaseExceptionGroup, PipelinePlannerError)) as caught,
    ):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            repair_budget=0,
            model_overrides=_HATCH_OVERRIDES,
        )

    assert caught.value is group
    assert group.exceptions[0] is refusal
    assert len(completion.requests) == 2
    assert completion.requests[-1]["model"] == _HATCH_OVERRIDES["escape_hatch_model"]


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", [True, False], ids=["credential", "direct"])
async def test_hatch_candidate_admission_refusal_keeps_its_type(tmp_path: Path, tool_context: ToolContext, credential: bool) -> None:
    refusal = (
        _credential_refusal("composer_planner_response") if credential else ComposerAdmissionRefused("Hatch candidate admission refused")
    )
    await _assert_hatch_candidate_failure_propagates(tmp_path, tool_context, refusal)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        CorruptDiscoveryResultError("Invalid planner card"),
        UnregisteredStoredDecisionReviewError(component_id="step", user_term="undeclared"),
    ],
)
async def test_hatch_candidate_stored_data_error_propagates(tmp_path: Path, tool_context: ToolContext, error: Exception) -> None:
    await _assert_hatch_candidate_failure_propagates(tmp_path, tool_context, error)


async def _assert_hatch_candidate_failure_propagates(tmp_path: Path, tool_context: ToolContext, refusal: Exception) -> None:
    completion = _ScriptedCompletion(
        _terminal_with_sibling(tmp_path),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    with (
        patch.object(pipeline_planner, "_build_valid_pipeline_plan", autospec=True, side_effect=refusal) as build_plan,
        pytest.raises((type(refusal), PipelinePlannerError)) as caught,
    ):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            repair_budget=0,
            model_overrides=_HATCH_OVERRIDES,
        )

    assert caught.type is type(refusal)
    assert caught.value is refusal
    assert len(completion.requests) == 2
    assert completion.requests[-1]["model"] == _HATCH_OVERRIDES["escape_hatch_model"]
    build_plan.assert_awaited_once()
    await_args = build_plan.await_args
    assert await_args is not None
    assert await_args.kwargs["model_identifier"] == _HATCH_OVERRIDES["escape_hatch_model"]


# --------------------------------------------------------------------------- #
# Parse-time malformed replies                                                 #
# --------------------------------------------------------------------------- #


_UNADMITTED_MODEL_TEXT = "Unadmitted reply marker"
_UNADMITTED_ARGUMENT_TEXT = "Unadmitted argument marker"
_MALFORMED_NOTICE = (
    "Your previous response was malformed and has been discarded. Send one message with the intended tool calls again. "
    "Each call needs a unique ID, a declared tool name, and one strict JSON object of arguments that matches that tool's declared parameters. "
    "If one of them is emit_pipeline_proposal, send it alone."
)


def _malformed_response(*calls: _ToolCall) -> _Response:
    return _Response(choices=[_Choice(message=_Message(content=_UNADMITTED_MODEL_TEXT, tool_calls=list(calls)))], usage=_planner_usage())


def _malformed_recovery_response() -> _Response:
    return _malformed_response(
        _ToolCall(
            "discarded-recovery-call",
            _Function("handoff_to_user", json.dumps({"action": _UNADMITTED_ARGUMENT_TEXT, "message": "Please pause."})),
        ),
    )


def _native_thinking_with_invalid_wire_arguments(*, valid_sibling: bool = False, empty_thinking: bool = False) -> ModelResponse:
    calls = [
        {
            "id": "discarded-native-call",
            "type": "function",
            "function": {"name": "list_sources", "arguments": json.dumps({"unexpected": _UNADMITTED_ARGUMENT_TEXT})},
        }
    ]
    if valid_sibling:
        calls.append(
            {
                "id": "valid-native-sibling",
                "type": "function",
                "function": {"name": "list_sinks", "arguments": '{"_elspeth_no_arguments": true}'},
            }
        )
    return ModelResponse(
        choices=[
            {
                "message": {
                    "role": "assistant",
                    "content": _UNADMITTED_MODEL_TEXT,
                    "thinking_blocks": []
                    if empty_thinking
                    else [{"type": "thinking", "thinking": "Discarded native thinking", "signature": "DISCARDED_NATIVE_SIGNATURE"}],
                    "tool_calls": calls,
                },
                "finish_reason": "tool_calls",
            }
        ],
        usage=_planner_usage(),
    )


def _tool_turn_with_content(content: object) -> _Response:
    response = _response(("list_sources", {}))
    response.choices[0].message.content = cast(str | None, content)
    return response


@pytest.mark.parametrize("content", [None, "Inspect inputs.", ("Inspect inputs.", "Then inspect outputs.")])
def test_planner_accepts_replayable_tool_turn_content(content: str | tuple[str, ...] | None) -> None:
    message, calls = _parse_response_tool_calls(
        _tool_turn_with_content(content),
        max_tool_calls=1,
        dialect=ToolContractDialect.NONE,
        offer=ToolOffer(("list_sources", "list_sinks", "emit_pipeline_proposal")),
    )
    replay = pipeline_planner._assistant_tool_calls_message(message, calls)
    assert lower_for_provider([replay]).messages[0]["content"] == content


_text_block_cases = pytest.mark.parametrize(
    "content",
    [
        pytest.param([{"type": "text", "text": "EVT-011 inspect"}], id="list"),
        pytest.param(
            (
                {"type": "text", "text": "EVT-011 inspect", "cache_control": None},
                {"type": "text", "text": "EVT-012 continue", "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": "EVT-013 next", "cache_control": {"type": "ephemeral", "ttl": "5m"}},
                {"type": "text", "text": "EVT-014 done", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
            ),
            id="tuple-with-cache",
        ),
        pytest.param([], id="empty"),
    ],
)


@pytest.mark.asyncio
@_text_block_cases
async def test_terminal_text_blocks_accept_the_first_proposal_without_retry(
    tmp_path: Path, tool_context: ToolContext, content: list[dict[str, Any]] | tuple[dict[str, Any], ...]
) -> None:
    pipeline = _pipeline(tmp_path)
    response = _response(("emit_pipeline_proposal", {"pipeline": pipeline}))
    response.choices[0].message.content = cast(str | None, content)
    completion = _ScriptedCompletion(response)
    recorder = BufferingRecorder()

    result = await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)

    (request,) = completion.requests
    (call,) = recorder.llm_calls
    assert call.status is ComposerLLMCallStatus.SUCCESS
    assert call.messages_hash == stable_hash(request["messages"])
    assert call.tools_spec_hash == stable_hash(request["tools"])
    (attempt,) = recorder.planner_attempts
    assert attempt.outcome is ComposerPlannerAttemptOutcome.ACCEPTED
    assert attempt.led_to is ComposerPlannerAttemptLedTo.DONE
    assert result.proposal.repair_count == 0
    assert recorder.invocations == ()
    (candidate,) = recorder.private_candidates
    assert candidate.status == "accepted"
    assert json.loads(candidate.arguments_canonical)["pipeline"] == pipeline


@pytest.mark.asyncio
async def test_terminal_text_block_with_extra_metadata_requests_a_fresh_proposal(tmp_path: Path, tool_context: ToolContext) -> None:
    pipeline = _pipeline(tmp_path)
    first = _response_with_call_id("first", "emit_pipeline_proposal", {"pipeline": pipeline})
    first.choices[0].message.content = cast(str | None, [{"type": "text", "text": "inspect", "other": _UNADMITTED_MODEL_TEXT}])
    retry = _response_with_call_id("retry", "emit_pipeline_proposal", {"pipeline": pipeline})
    completion = _ScriptedCompletion(first, retry)
    recorder = BufferingRecorder()

    result = await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)

    initial, retried = completion.requests
    assert retried["messages"] == [*initial["messages"], {"role": "user", "content": _MALFORMED_NOTICE}]
    refused_call, accepted_call = recorder.llm_calls
    assert refused_call.status is ComposerLLMCallStatus.MALFORMED_RESPONSE
    assert refused_call.error_message == "malformed_response"
    refused, accepted = recorder.planner_attempts
    assert refused.phase is ComposerPlannerAttemptPhase.RESPONSE
    assert refused.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
    assert refused.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE
    assert refused.led_to is ComposerPlannerAttemptLedTo.CONTINUE
    for ordinal, (request, call, attempt) in enumerate(
        zip(completion.requests, recorder.llm_calls, recorder.planner_attempts, strict=True), start=1
    ):
        assert call.planner_call_ordinal == attempt.planner_call_ordinal == ordinal
        assert call.messages_hash == stable_hash(request["messages"])
        assert call.tools_spec_hash == stable_hash(request["tools"])
    assert accepted_call.status is ComposerLLMCallStatus.SUCCESS
    assert accepted.phase is ComposerPlannerAttemptPhase.CANDIDATE
    assert accepted.outcome is ComposerPlannerAttemptOutcome.ACCEPTED
    assert accepted.led_to is ComposerPlannerAttemptLedTo.DONE
    assert result.proposal.repair_count == 0
    assert recorder.invocations == ()
    (candidate,) = recorder.private_candidates
    assert candidate.tool_call_id == "retry"
    assert candidate.status == "accepted"
    assert json.loads(candidate.arguments_canonical)["pipeline"] == pipeline


@pytest.mark.asyncio
@_text_block_cases
async def test_planner_replays_text_blocks_through_guard_and_private_receipt(
    tmp_path: Path, tool_context: ToolContext, content: list[dict[str, Any]] | tuple[dict[str, Any], ...]
) -> None:
    shield = _Shield()
    recorder = BufferingRecorder()
    completion = _ScriptedCompletion(
        _tool_turn_with_content(content),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    await _plan(
        tmp_path=tmp_path,
        tool_context=tool_context,
        completion=completion,
        recorder=recorder,
        model_overrides={"prompt_guard_mount": PromptGuardMount(shield.client()), "prompt_guard_mode": "required"},
    )
    assert [attempt.outcome for attempt in recorder.planner_attempts] == [
        ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED,
        ComposerPlannerAttemptOutcome.ACCEPTED,
    ]
    assert [item.tool_name for item in recorder.invocations] == ["list_sources"]
    assert len(completion.requests) == len(recorder.llm_calls) == 2
    messages = completion.requests[1]["messages"]
    (assistant,) = [row for row in messages if row["role"] == "assistant"]
    (result,) = [row for row in messages if row["role"] == "tool"]
    assert assistant["content"] == list(content)
    assert assistant["tool_calls"][0]["id"] == result["tool_call_id"] == "call-1"
    documents = [document for payload in shield.payloads for document in payload["documents"]]
    for block in content:
        assert any(block["text"] in document for document in documents)
    call = recorder.llm_calls[1]
    assert call.messages_hash == stable_hash(messages)
    assert call.private_request is not None and call.private_request.canonical is not None
    assert json.loads(call.private_request.canonical)["messages"] == messages


@pytest.mark.asyncio
async def test_planner_tuple_of_strings_still_refused_by_replay_guard(tmp_path: Path, tool_context: ToolContext) -> None:
    shield = _Shield()
    recorder = BufferingRecorder()
    completion = _ScriptedCompletion(_tool_turn_with_content(("inspect",)))
    async with _planner_evidence(tmp_path) as (evidence, origin, custody):
        with pytest.raises(PromptGuardRefused) as refused:
            await _plan(
                tmp_path=tmp_path,
                tool_context=tool_context,
                completion=completion,
                recorder=recorder,
                originating_message=origin,
                custody_config=custody,
                turn_evidence=evidence,
                model_overrides={"prompt_guard_mount": PromptGuardMount(shield.client()), "prompt_guard_mode": "required"},
            )
        assert custody.session_engine is not None
        with custody.session_engine.connect() as connection:
            rows = connection.execute(select(chat_messages_table.c.tool_calls).order_by(chat_messages_table.c.sequence_no))
            checks = [item["check"] for row in rows for item in row.tool_calls or () if item["_kind"] == "prompt_guard_audit"]
    assert [check["reason"] for check in checks] == ["clean", "unsupported_input"]
    assert checks[1]["audit_id"] == refused.value.audit_id
    assert checks[1]["calls_sent"] == 0
    assert [item.tool_name for item in recorder.invocations] == ["list_sources"]
    assert len(completion.requests) == len(recorder.llm_calls) == 1


def test_malformed_tool_turn_content_is_rejected_at_parse_time() -> None:
    with pytest.raises(PipelinePlannerError) as caught:
        _parse_response_tool_calls(
            _tool_turn_with_content((_UNADMITTED_MODEL_TEXT, 1)),
            max_tool_calls=1,
            dialect=ToolContractDialect.NONE,
            offer=ToolOffer(("list_sources", "list_sinks", "emit_pipeline_proposal")),
        )
    assert caught.value.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE


def test_planner_replay_snapshots_native_thinking_in_provider_order() -> None:
    message, calls = _parse_response_tool_calls(
        _response(("list_sources", {})),
        max_tool_calls=1,
        dialect=ToolContractDialect.NONE,
        offer=ToolOffer(("list_sources", "list_sinks", "emit_pipeline_proposal")),
    )
    blocks = [
        {"signature": "opaque-signature", "type": "thinking", "thinking": "First check inputs."},
        {"data": "opaque-data", "type": "redacted_thinking"},
    ]
    expected = json.dumps(blocks)
    replay = pipeline_planner._assistant_tool_calls_message(message, calls, thinking_blocks=blocks)
    blocks[0]["thinking"] = "changed after admission"
    projection = lower_for_provider([replay])
    assert replay.thinking is not None
    assert projection.evidence.thinking_parts == (replay.thinking.parts,)
    assert projection.messages[0]["content"] is None
    assert json.dumps(projection.messages[0]["thinking_blocks"]) == expected


def test_planner_replay_keeps_valid_sibling_arguments_at_original_index() -> None:
    response = _native_thinking_with_invalid_wire_arguments(valid_sibling=True, empty_thinking=True)
    message, calls = _parse_response_tool_calls(
        response,
        max_tool_calls=2,
        dialect=ToolContractDialect.OPENAI_STRICT,
        offer=ToolOffer(("list_sources", "list_sinks")),
    )
    replay = pipeline_planner._assistant_tool_calls_message(message, calls, thinking_blocks=[])

    assert isinstance(replay, AssistantMessage)
    assert replay.thinking is None
    assert replay.tool_calls is not None
    assert replay.tool_calls[1] == ToolCallRecord("valid-native-sibling", "list_sinks", '{"_elspeth_no_arguments": true}')
    assert replay.tool_argument_parts is not None
    assert [part.tool_call_index for part in replay.tool_argument_parts] == [1]
    wire = lower_for_provider([replay]).messages[0]
    assert _UNADMITTED_ARGUMENT_TEXT not in wire["tool_calls"][0]["function"]["arguments"]
    assert wire["tool_calls"][1]["function"]["arguments"] == '{"_elspeth_no_arguments": true}'
    assert "thinking_blocks" not in wire


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_sibling", [False, True], ids=["single-call", "valid-sibling"])
async def test_unreplayable_native_thinking_is_discarded_and_rerequested(
    tmp_path: Path, tool_context: ToolContext, valid_sibling: bool
) -> None:
    completion = _ScriptedCompletion(
        _native_thinking_with_invalid_wire_arguments(valid_sibling=valid_sibling),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    await _plan(
        tmp_path=tmp_path,
        tool_context=tool_context,
        completion=completion,
        recorder=recorder,
        model_overrides={"tool_contract_dialect": ToolContractDialect.OPENAI_STRICT},
    )

    assert len(completion.requests) == 2
    initial, retried = completion.requests
    assert retried["messages"] == [*initial["messages"], {"role": "user", "content": _MALFORMED_NOTICE}]
    first_call, second_call = recorder.llm_calls
    assert first_call.status is ComposerLLMCallStatus.SUCCESS
    assert first_call.call_id != second_call.call_id
    assert first_call.planner_call_ordinal == 1
    first_attempt, second_attempt = recorder.planner_attempts
    assert first_attempt.planner_call_ordinal == first_call.planner_call_ordinal
    assert first_attempt.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
    assert first_attempt.led_to is ComposerPlannerAttemptLedTo.CONTINUE
    assert second_attempt.outcome is ComposerPlannerAttemptOutcome.ACCEPTED
    assert second_attempt.led_to is ComposerPlannerAttemptLedTo.DONE
    assert all(invocation.tool_name not in {"list_sources", "list_sinks"} for invocation in recorder.invocations)


@pytest.mark.asyncio
async def test_empty_native_thinking_uses_discovery_wire_repair(tmp_path: Path, tool_context: ToolContext) -> None:
    completion = _ScriptedCompletion(
        _native_thinking_with_invalid_wire_arguments(empty_thinking=True),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    await _plan(
        tmp_path=tmp_path,
        tool_context=tool_context,
        completion=completion,
        recorder=recorder,
        model_overrides={"tool_contract_dialect": ToolContractDialect.OPENAI_STRICT},
    )

    assert len(completion.requests) == 2
    assert recorder.llm_calls[0].thinking_blocks == ()
    (tool_reply,) = [message for message in completion.requests[1]["messages"] if message["role"] == "tool"]
    assert tool_reply["tool_call_id"] == "discarded-native-call"
    feedback = json.loads(tool_reply["content"])
    assert feedback["success"] is False
    assert feedback["error_code"] == "invalid_wire_envelope"
    assert recorder.invocations[0].status.value == "arg_error"
    assert recorder.invocations[0].error_category == "wire_envelope"
    assert recorder.invocations[0].admission is None


@pytest.mark.asyncio
async def test_malformed_recovery_arguments_are_rerequested_without_echo(tmp_path: Path, tool_context: ToolContext) -> None:
    completion = _ScriptedCompletion(
        _malformed_recovery_response(),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)

    assert len(completion.requests) == 2
    initial, retried = completion.requests
    assert retried["messages"] == [*initial["messages"], {"role": "user", "content": _MALFORMED_NOTICE}]
    first_attempt, second_attempt = recorder.planner_attempts
    assert first_attempt.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
    assert first_attempt.led_to is ComposerPlannerAttemptLedTo.CONTINUE
    assert second_attempt.outcome is ComposerPlannerAttemptOutcome.ACCEPTED
    assert second_attempt.led_to is ComposerPlannerAttemptLedTo.DONE


@pytest.mark.asyncio
async def test_protocol_refusal_confirms_delivery_without_admitting_reply(tmp_path: Path, tool_context: ToolContext) -> None:
    recorder = BufferingRecorder()
    async with _planner_evidence(tmp_path) as (evidence, origin, custody):
        assert custody.session_engine is not None
        assert custody.session_operation_context is not None
        blob = await BlobServiceImpl(custody.session_engine, tmp_path).create_blob(
            UUID(origin.session_id),
            "delivery.csv",
            b"name,score\nada,42\n",
            "text/csv",
            session_operation_context=custody.session_operation_context,
            origin=UserRequest(),
        )
        completion = _ScriptedCompletion(
            _response_with_call_id("read-page", "get_blob_content", {"blob_id": str(blob.id)}),
            _response_with_call_id("discover", "list_sources", {}),
            _malformed_recovery_response(),
        )

        # Prevent a later successful reply from overwriting this delivery stamp.
        with pytest.raises(PipelinePlannerError) as caught:
            await _plan(
                tmp_path=tmp_path,
                tool_context=tool_context,
                completion=completion,
                recorder=recorder,
                originating_message=origin,
                custody_config=custody,
                turn_evidence=evidence,
                budget=_budget(max_total_provider_calls=3),
            )

        assert caught.value.planner_code is ComposerPlannerCode.PROVIDER_CALLS_EXHAUSTED
        assert len(completion.requests) == 3
        for request in completion.requests[1:]:
            assert any(message["role"] == "tool" and message["tool_call_id"] == "read-page" for message in request["messages"])
        refused_call = recorder.llm_calls[-1]
        assert refused_call.status is ComposerLLMCallStatus.SUCCESS
        refusal = recorder.planner_attempts[-1]
        assert refusal.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
        assert refusal.led_to is ComposerPlannerAttemptLedTo.CONTINUE
        events = json.loads(evidence.transcript.snapshot().provider_json)["events"]
        (page,) = (event for event in events if event["role"] == "tool" and event["tool_call_id"] == "read-page")
        assert page["primary_delivery"] == {
            "status": "confirmed_in_successful_prepared_request",
            "provider_call_id": refused_call.call_id,
        }
        assert all(event.get("provider_call_id") != refused_call.call_id for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        pytest.param(_Response(choices=[], usage=_planner_usage()), id="no-choice"),
        pytest.param(_Response(choices=_malformed_response().choices * 2, usage=_planner_usage()), id="multiple-choices"),
        pytest.param(_Response(choices=[_Choice(message=cast(_Message, None))], usage=_planner_usage()), id="missing-message"),
        pytest.param(_tool_turn_with_content({"text": _UNADMITTED_MODEL_TEXT}), id="invalid-tool-turn-content"),
        pytest.param(
            _tool_turn_with_content([{"type": "text", "text": "inspect", "other": _UNADMITTED_MODEL_TEXT}]),
            id="extra-block-member",
        ),
        pytest.param(
            _tool_turn_with_content([{"type": "text", "text": _UNADMITTED_MODEL_TEXT, "cache_control": {"type": "other"}}]),
            id="unrecognized-block-cache",
        ),
        pytest.param(_malformed_response(_ToolCall("call-1", None)), id="missing-function"),
        pytest.param(_malformed_response(_ToolCall("call-1", _Function("", "{}"))), id="blank-tool-name"),
        pytest.param(_malformed_response(_ToolCall("call-1", _Function("list_sources", 3))), id="non-string-arguments"),
        pytest.param(
            _malformed_response(_ToolCall("call-1", _Function("list_sources", f"{{{_UNADMITTED_ARGUMENT_TEXT}"))),
            id="non-json-arguments",
        ),
        pytest.param(
            _malformed_response(_ToolCall("call-1", _Function("list_sources", json.dumps([_UNADMITTED_ARGUMENT_TEXT])))),
            id="arguments-not-object",
        ),
        pytest.param(
            _malformed_response(
                _ToolCall("duplicate", _Function("list_sources", "{}")),
                _ToolCall("duplicate", _Function("list_sinks", "{}")),
            ),
            id="duplicate-call-ids",
        ),
        pytest.param(
            _malformed_response(
                _ToolCall("call-1", _Function("emit_pipeline_proposal", "{}")),
                _ToolCall("call-2", _Function("emit_pipeline_proposal", "{}")),
            ),
            id="two-terminal-proposals",
        ),
    ],
)
async def test_parse_time_malformed_response_is_audited_and_rerequested_without_dispatch(
    tmp_path: Path,
    tool_context: ToolContext,
    response: _Response,
) -> None:
    completion = _ScriptedCompletion(response, _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})))
    recorder = BufferingRecorder()

    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder, repair_budget=0)

    assert len(completion.requests) == 2
    first_request, second_request = completion.requests
    assert second_request["messages"][-1] == {"role": "user", "content": _MALFORMED_NOTICE}
    assert all(message["role"] not in {"assistant", "tool"} for message in second_request["messages"])
    retry_payload = json.dumps(second_request["messages"])
    assert _UNADMITTED_MODEL_TEXT not in retry_payload
    assert _UNADMITTED_ARGUMENT_TEXT not in retry_payload
    assert all(invocation.tool_name == "emit_pipeline_proposal" for invocation in recorder.invocations)
    assert [candidate.status for candidate in recorder.private_candidates] == ["accepted"]

    first_call, second_call = recorder.llm_calls
    assert first_call.status is ComposerLLMCallStatus.MALFORMED_RESPONSE
    assert first_call.messages_hash == stable_hash(first_request["messages"])
    assert first_call.tools_spec_hash == stable_hash(first_request["tools"])
    assert first_call.prompt_tokens == response.usage["prompt_tokens"]
    assert first_call.completion_tokens == response.usage["completion_tokens"]
    assert first_call.total_tokens == response.usage["total_tokens"]
    assert first_call.provider_cost == response.usage["cost"]
    assert first_call.max_completion_tokens_requested == 800
    assert first_call.planner_policy_hash == _budget().audit_hash
    assert first_call.planner_call_ordinal == 1
    assert first_call.error_class == "PipelinePlannerError"
    assert first_call.error_message == "malformed_response"
    assert second_call.planner_call_ordinal == 2
    assert second_call.status is ComposerLLMCallStatus.SUCCESS

    first_attempt, second_attempt = recorder.planner_attempts
    assert first_attempt.phase is ComposerPlannerAttemptPhase.RESPONSE
    assert first_attempt.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
    assert first_attempt.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE
    assert first_attempt.led_to is ComposerPlannerAttemptLedTo.CONTINUE
    assert second_attempt.outcome is ComposerPlannerAttemptOutcome.ACCEPTED
    assert second_attempt.led_to is ComposerPlannerAttemptLedTo.DONE


@pytest.mark.asyncio
async def test_rerequest_can_reuse_a_discarded_tool_call_id(tmp_path: Path, tool_context: ToolContext) -> None:
    malformed = _malformed_response(_ToolCall("call-1", _Function("list_sources", f"{{{_UNADMITTED_ARGUMENT_TEXT}")))
    completion = _ScriptedCompletion(
        malformed,
        _response(("list_sources", {})),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)

    assert len(completion.requests) == 3
    assert recorder.llm_calls[0].status is ComposerLLMCallStatus.MALFORMED_RESPONSE
    assert recorder.planner_attempts[1].outcome is ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED
    assert recorder.planner_attempts[2].led_to is ComposerPlannerAttemptLedTo.DONE
    (tool_result,) = [message for message in completion.requests[2]["messages"] if message["role"] == "tool"]
    assert tool_result["tool_call_id"] == "call-1"
    assert _UNADMITTED_MODEL_TEXT not in json.dumps(completion.requests[2]["messages"])
    assert _UNADMITTED_ARGUMENT_TEXT not in json.dumps(completion.requests[2]["messages"])


# --------------------------------------------------------------------------- #
# Truncation signalled by finish_reason below the completion cap              #
# --------------------------------------------------------------------------- #


@dataclass
class _ChoiceWithFinishReason:
    message: _Message
    finish_reason: str | None = None


_PARTIAL_PROPOSAL_ARGUMENTS = '{"pipeline": {"source": {"plugin": "csv", "opti'


def _cut_off_response(*, completion_tokens: int, finish_reason: str | None) -> _Response:
    call = _ToolCall(id="call-1", function=_Function(name="emit_pipeline_proposal", arguments=_PARTIAL_PROPOSAL_ARGUMENTS))
    usage = dict(_planner_usage())
    usage["completion_tokens"] = completion_tokens
    usage["total_tokens"] = 10 + completion_tokens
    choice = cast(Any, _ChoiceWithFinishReason(message=_Message(content=None, tool_calls=[call]), finish_reason=finish_reason))
    return _Response(choices=[choice], usage=usage)


@pytest.mark.asyncio
async def test_length_finish_below_cap_with_unparseable_arguments_is_repaired_as_truncation(
    tmp_path: Path,
    tool_context: ToolContext,
) -> None:
    completion = _ScriptedCompletion(
        _cut_off_response(completion_tokens=640, finish_reason="length"),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)

    assert len(completion.requests) == 2
    first_call = recorder.llm_calls[0]
    assert first_call.max_completion_tokens_requested == 800
    assert first_call.completion_tokens == 640
    assert first_call.finish_reason == "length"
    assert first_call.error_message == "response_truncated"
    notices = [message["content"] for message in completion.requests[1]["messages"] if message["role"] == "user"]
    assert any("cut off at the output token limit" in notice for notice in notices)
    assert recorder.planner_attempts[0].outcome is ComposerPlannerAttemptOutcome.TRUNCATED


@pytest.mark.asyncio
async def test_at_cap_tool_call_parse_failure_keeps_visible_reply_and_repairs(tmp_path: Path, tool_context: ToolContext) -> None:
    recorder = BufferingRecorder()

    async with _planner_evidence(tmp_path) as (evidence, origin, custody):
        completion = _ScriptedCompletion(
            _cut_off_response(completion_tokens=800, finish_reason="tool_calls"),
            _response_with_call_id(
                "repaired-proposal", "emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path, session_id=origin.session_id)}
            ),
        )
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            originating_message=origin,
            custody_config=custody,
            turn_evidence=evidence,
        )

        assert len(completion.requests) == 2
        first_call = recorder.llm_calls[0]
        assert first_call.completion_tokens == first_call.max_completion_tokens_requested == 800
        assert first_call.finish_reason == "tool_calls"
        assert first_call.error_message == "response_truncated"
        attempt = recorder.planner_attempts[0]
        assert attempt.phase is ComposerPlannerAttemptPhase.REPAIR
        assert attempt.outcome is ComposerPlannerAttemptOutcome.TRUNCATED
        assert attempt.led_to is ComposerPlannerAttemptLedTo.REPAIR
        assert "cut off at the output token limit" in completion.requests[1]["messages"][-1]["content"]
        events = json.loads(evidence.transcript.snapshot().provider_json)["events"]
        (reply,) = (event for event in events if event.get("provider_call_id") == first_call.call_id)
        assert reply["admission"] == "received_unadmitted"
        (tool_call,) = reply["tool_calls"]
        assert tool_call["received_arguments"] is None
        assert tool_call["received_arguments_gap"] == "received_arguments_malformed_json"


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", [None, "tool_calls", "stop"])
async def test_unparseable_arguments_below_cap_without_length_finish_are_rerequested_until_budget_expires(
    tmp_path: Path,
    tool_context: ToolContext,
    finish_reason: str | None,
) -> None:
    malformed = _cut_off_response(completion_tokens=640, finish_reason=finish_reason)
    completion = _ScriptedCompletion(malformed, malformed, malformed)
    recorder = BufferingRecorder()

    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)

    assert caught.value.code == "malformed_response"
    assert len(completion.requests) == 3
    assert len(completion.requests) == pipeline_planner._RESPONSE_REREQUEST_BUDGET + 1
    assert [call.error_message for call in recorder.llm_calls] == ["malformed_response"] * 3
    assert [attempt.led_to for attempt in recorder.planner_attempts] == [
        ComposerPlannerAttemptLedTo.CONTINUE,
        ComposerPlannerAttemptLedTo.CONTINUE,
        ComposerPlannerAttemptLedTo.TERMINAL,
    ]
    for request in completion.requests[1:]:
        assert request["messages"][-1] == {"role": "user", "content": _MALFORMED_NOTICE}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        pytest.param(_native_thinking_with_invalid_wire_arguments(), id="unreplayable-thinking"),
        pytest.param(
            _response(("list_sources", {}), ("handoff_to_user", {"action": "park", "message": "Please pause."})),
            id="mixed-recovery",
        ),
        pytest.param(_malformed_recovery_response(), id="malformed-recovery"),
        pytest.param(
            _response(("emit_pipeline_proposal", {}), ("emit_pipeline_proposal", {})),
            id="two-terminal-proposals",
        ),
    ],
)
async def test_repeated_protocol_refusals_exhaust_rerequests_without_dispatch(
    tmp_path: Path, tool_context: ToolContext, response: _Response | ModelResponse
) -> None:
    completion = _ScriptedCompletion(response, response, response)
    recorder = BufferingRecorder()

    with (
        patch.object(pipeline_planner, "execute_discovery_tool_with_context") as discovery,
        pytest.raises(PipelinePlannerError) as caught,
    ):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            model_overrides={"tool_contract_dialect": ToolContractDialect.OPENAI_STRICT},
        )

    assert caught.value.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE
    assert len(completion.requests) == pipeline_planner._RESPONSE_REREQUEST_BUDGET + 1
    assert [attempt.led_to for attempt in recorder.planner_attempts] == [
        ComposerPlannerAttemptLedTo.CONTINUE,
        ComposerPlannerAttemptLedTo.CONTINUE,
        ComposerPlannerAttemptLedTo.TERMINAL,
    ]
    assert all(attempt.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE for attempt in recorder.planner_attempts)
    discovery.assert_not_called()
    assert recorder.invocations == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("hatch", [False, True], ids=["terminal", "hatch"])
async def test_prose_and_malformed_responses_spend_one_rerequest_budget(tmp_path: Path, tool_context: ToolContext, hatch: bool) -> None:
    malformed = _malformed_response(_ToolCall("call-1", _Function("emit_pipeline_proposal", f"{{{_UNADMITTED_ARGUMENT_TEXT}")))
    completion = _ScriptedCompletion(
        _text_response(""),
        malformed,
        _malformed_recovery_response(),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    with nullcontext() if hatch else pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            repair_budget=0,
            model_overrides=_HATCH_OVERRIDES if hatch else None,
        )

    assert len(completion.requests) == (4 if hatch else 3)
    assert len(completion.requests) - int(hatch) == pipeline_planner._RESPONSE_REREQUEST_BUDGET + 1
    assert "contained no admissible text" in completion.requests[1]["messages"][-1]["content"]
    assert completion.requests[2]["messages"][-1] == {"role": "user", "content": _MALFORMED_NOTICE}
    assert [attempt.outcome for attempt in recorder.planner_attempts[:3]] == [
        ComposerPlannerAttemptOutcome.PROSE_NUDGED,
        ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE,
        ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE,
    ]
    assert [attempt.led_to for attempt in recorder.planner_attempts[:3]] == [
        ComposerPlannerAttemptLedTo.CONTINUE,
        ComposerPlannerAttemptLedTo.CONTINUE,
        ComposerPlannerAttemptLedTo.HATCH if hatch else ComposerPlannerAttemptLedTo.TERMINAL,
    ]
    assert recorder.planner_attempts[2].planner_code is ComposerPlannerCode.MALFORMED_RESPONSE
    if hatch:
        assert completion.requests[3]["model"] == _HATCH_OVERRIDES["escape_hatch_model"]
        assert recorder.planner_attempts[3].led_to is ComposerPlannerAttemptLedTo.DONE
        hatch_messages = json.dumps(completion.requests[3]["messages"])
        assert _UNADMITTED_MODEL_TEXT not in hatch_messages
        assert _UNADMITTED_ARGUMENT_TEXT not in hatch_messages
    else:
        assert caught is not None
        assert caught.value.code == "malformed_response"


@pytest.mark.asyncio
async def test_malformed_response_exhaustion_retains_terminal_code(tmp_path: Path, tool_context: ToolContext) -> None:
    """Keep the terminal code pinned on both the base and the rerequest path."""
    malformed = _cut_off_response(completion_tokens=640, finish_reason="tool_calls")
    completion = _ScriptedCompletion(malformed, malformed, malformed)

    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion)

    assert caught.value.code == "malformed_response"


def _length_stopped_tool_response(tmp_path: Path, *, discovery: bool = False) -> _Response:
    response = _response(("list_sources", {}) if discovery else ("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)}))
    choice = _ChoiceWithFinishReason(message=response.choices[0].message, finish_reason="length")
    response.choices[0] = cast(Any, choice)
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery", [False, True], ids=["parseable-proposal", "parseable-discovery"])
async def test_length_stopped_parseable_calls_are_discarded_before_dispatch(
    tmp_path: Path,
    tool_context: ToolContext,
    discovery: bool,
) -> None:
    completion = _ScriptedCompletion(
        _length_stopped_tool_response(tmp_path, discovery=discovery),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)

    assert len(completion.requests) == 2
    assert [call.planner_call_ordinal for call in recorder.llm_calls] == [1, 2]
    assert recorder.llm_calls[0].finish_reason == "length"
    assert recorder.llm_calls[0].status is ComposerLLMCallStatus.MALFORMED_RESPONSE
    assert recorder.llm_calls[0].error_message == "response_truncated"
    assert recorder.planner_attempts[0].outcome is ComposerPlannerAttemptOutcome.TRUNCATED
    assert recorder.planner_attempts[0].led_to is ComposerPlannerAttemptLedTo.REPAIR
    assert recorder.planner_attempts[-1].outcome is ComposerPlannerAttemptOutcome.ACCEPTED
    assert all(invocation.tool_name != "list_sources" for invocation in recorder.invocations)
    assert all(message["role"] != "assistant" for message in completion.requests[1]["messages"])


@pytest.mark.asyncio
async def test_length_stopped_parseable_proposal_never_reaches_the_finalizer_without_repair_budget(
    tmp_path: Path,
    tool_context: ToolContext,
) -> None:
    completion = _ScriptedCompletion(_length_stopped_tool_response(tmp_path))
    recorder = BufferingRecorder()
    finalized: list[object] = []

    def finalize(_before: object, candidate: object) -> None:
        finalized.append(candidate)

    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            repair_budget=0,
            candidate_finalizer=finalize,
        )

    assert caught.value.code == "response_truncated"
    assert finalized == []
    assert len(recorder.llm_calls) == 1
    assert recorder.invocations == ()
    assert all(attempt.outcome is not ComposerPlannerAttemptOutcome.ACCEPTED for attempt in recorder.planner_attempts)


@pytest.mark.asyncio
async def test_length_stopped_parseable_proposal_is_discarded_without_spending_repair_budget(
    tmp_path: Path,
    tool_context: ToolContext,
) -> None:
    completion = _ScriptedCompletion(
        _length_stopped_tool_response(tmp_path),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()
    finalized: list[object] = []

    def finalize(_before: object, candidate: object) -> None:
        finalized.append(candidate)

    result = await _plan(
        tmp_path=tmp_path,
        tool_context=tool_context,
        completion=completion,
        recorder=recorder,
        repair_budget=1,
        candidate_finalizer=finalize,
    )

    assert result.proposal.repair_count == 0
    assert len(finalized) == 1
    assert len(recorder.llm_calls) == 2
    assert recorder.llm_calls[0].error_message == "response_truncated"
    assert recorder.invocations == ()
    assert [attempt.outcome for attempt in recorder.planner_attempts] == [
        ComposerPlannerAttemptOutcome.TRUNCATED,
        ComposerPlannerAttemptOutcome.ACCEPTED,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("expired_on_reply", [False, True], ids=["repair-with-fourteen-seconds", "expired-before-repair"])
async def test_length_stop_repair_keeps_the_original_deadline_and_audits_every_attempt(
    tmp_path: Path,
    tool_context: ToolContext,
    expired_on_reply: bool,
) -> None:
    elapsed = 0.0
    calls = 0

    class DeadlineCompletion(_ScriptedCompletion):
        async def __call__(self, **kwargs: Any) -> _Response:
            nonlocal elapsed, calls
            calls += 1
            if calls == 1:
                elapsed = 300.0 if expired_on_reply else 286.0
                return await super().__call__(**kwargs)
            self.requests.append(deepcopy(kwargs))
            elapsed = 300.0
            raise TimeoutError("controlled remaining provider budget expired")

    completion = DeadlineCompletion(_length_stopped_tool_response(tmp_path))
    recorder = BufferingRecorder()
    events: list[str] = []
    with (
        patch.object(pipeline_planner, "_planner_deadline_time", side_effect=lambda: elapsed),
        pytest.raises(PipelinePlannerError) as caught,
    ):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            model_overrides={"timeout_seconds": 300.0},
            repair_budget=2,
            lifecycle=_lifecycle(events),
        )

    assert caught.value.code == "timeout"
    assert events[-1] == "settled:failed"
    assert calls == (1 if expired_on_reply else 2)
    assert len(recorder.llm_calls) == calls
    assert [call.planner_call_ordinal for call in recorder.llm_calls] == list(range(1, calls + 1))
    assert recorder.llm_calls[0].error_message == "response_truncated"
    if not expired_on_reply:
        assert recorder.llm_calls[1].status is ComposerLLMCallStatus.TIMEOUT
    assert recorder.invocations == ()
    assert all(attempt.outcome is not ComposerPlannerAttemptOutcome.ACCEPTED for attempt in recorder.planner_attempts)


@pytest.mark.asyncio
@pytest.mark.parametrize("response_elapsed_seconds", [0.0, 6.0], ids=["immediate", "beyond-fixture-deadline"])
async def test_reasoning_only_length_stop_does_not_spend_the_shared_repair_budget(
    tmp_path: Path,
    tool_context: ToolContext,
    response_elapsed_seconds: float,
) -> None:
    elapsed = 0.0

    class ReasoningCompletion(_ScriptedCompletion):
        async def __call__(self, **kwargs: Any) -> _Response | ModelResponse:
            nonlocal elapsed
            result = await super().__call__(**kwargs)
            elapsed += response_elapsed_seconds
            return result

    response = _cut_off_response(completion_tokens=800, finish_reason="length")
    response.choices[0].message.tool_calls = None
    response.usage = {**response.usage, "completion_tokens_details": {"reasoning_tokens": 800}}
    completion = ReasoningCompletion(
        response,
        response,
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    with patch.object(pipeline_planner, "_planner_deadline_time", side_effect=lambda: elapsed):
        # Keep room for both truncated replies; deadline exhaustion is covered
        # by the preceding test with the same explicit operation allowance.
        result = await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            repair_budget=2,
            model_overrides={"timeout_seconds": 300.0},
        )

    assert result.proposal.repair_count == 0
    assert len(completion.requests) == 3
    assert [call.planner_call_ordinal for call in recorder.llm_calls] == [1, 2, 3]
    assert all(call.completion_tokens == 800 for call in recorder.llm_calls[:2])
    assert all(call.reasoning_tokens == 800 for call in recorder.llm_calls[:2])
    assert all(call.error_message == "response_truncated" for call in recorder.llm_calls[:2])
    assert recorder.invocations == ()
