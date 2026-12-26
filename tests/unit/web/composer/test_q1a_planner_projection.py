"""Planner argument feedback on the physical request following a discovery call."""

from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus, ToolContractDialect
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttemptLedTo, ComposerPlannerAttemptOutcome, ComposerPlannerCode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.web.composer import pipeline_planner
from elspeth.web.composer.audit import BufferingRecorder, PrivateCandidateStatus, PrivateCandidateWithoutResult
from elspeth.web.composer.diagnostic_evidence import build_private_tool_evidence
from elspeth.web.composer.pipeline_planner import PipelinePlannerError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.tool_dictionary.eligibility import Carrier
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tools._common import ToolContext
from tests.unit.web.composer.test_pipeline_planner import (
    _Choice,
    _dangling_destination_state,
    _empty_state,
    _Function,
    _Message,
    _pipeline,
    _plan,
    _planner_usage,
    _Response,
    _response,
    _response_with_call_id,
    _ScriptedCompletion,
    _text_response,
    _ToolCall,
)
from tests.unit.web.composer.test_pipeline_planner_protocol_rejections import _MALFORMED_NOTICE, _malformed_response
from tests.unit.web.composer.test_planner_strict_dialect import _PLANNER_MODEL
from tests.unit.web.composer.tool_dictionary.planner_cases import run_planner_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.web_cases import _feedback, _instruction

_GRAMMAR = "get_expression_grammar"
_DIALECTS = (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT)


def _unexpected(name: str) -> dict[str, object]:
    return {
        "success": False,
        "error_code": "schema_validation",
        "error": f"Tool '{name}' arguments do not match the declared schema.",
        "validation_errors": [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}],
    }


@pytest.mark.asyncio
async def test_grammar_refusal_and_executed_repair_match_reloaded_evidence(tmp_path: Path) -> None:
    runs = await run_planner_case(snapshot_live_registrars(), tmp_path, ToolId(_GRAMMAR), "root-repair")
    # The planner, and the senior model that takes over from it: the same feedback and the same records.
    assert [(run.surface.carrier, run.surface.member.dialect) for run in runs] == [
        (Carrier.PLANNER_TURN, ToolContractDialect.NONE),
        (Carrier.PLANNER_TURN, ToolContractDialect.OPENAI_STRICT),
        (Carrier.SENIOR_HATCH, ToolContractDialect.NONE),
        (Carrier.SENIOR_HATCH, ToolContractDialect.OPENAI_STRICT),
    ]
    for run in runs:
        strict = run.surface.member.dialect is ToolContractDialect.OPENAI_STRICT
        refused, repaired = run.steps
        first, second, terminal = run.attempts
        assert terminal.outcome is ComposerPlannerAttemptOutcome.DECLINED
        for attempt in (first, second):
            assert attempt.outcome is ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED
            assert attempt.selected_tools == (_GRAMMAR,) and not attempt.new_information
        assert first.to_dict()["requested_information"] == ([] if strict else ["expression.grammar"])
        assert second.to_dict()["requested_information"] == ["expression.grammar"]
        inv = refused.invocation
        assert inv.status is ComposerToolStatus.ARG_ERROR and not inv.cache_hit
        assert inv.version_after is None and refused.admitted is None
        assert inv.wire_conformant is False and inv.strict_sent is (True if strict else None)
        assert refused.received == json.dumps({} if strict else {"extra": True})
        effective = {"_invalid_wire_arguments": True, "field_count": 0} if strict else {"extra": True}
        assert inv.arguments_canonical == canonical_json(effective)
        assert inv.error_category is (ToolArgumentErrorCategory.WIRE_ENVELOPE if strict else ToolArgumentErrorCategory.SCHEMA_SHAPE)
        expected = (
            {"success": False, "error_code": "invalid_wire_envelope", "error": _instruction(_GRAMMAR, True)}
            if strict
            else {**_unexpected(_GRAMMAR), "repair_instruction": _instruction(_GRAMMAR, False)}
        )
        (feedback,) = refused.wire.blocks
        assert feedback.role == "tool" and feedback.call_id == inv.tool_call_id == "call_0"
        assert feedback.text == json.dumps(expected)
        assert inv.result_canonical == canonical_json(expected)
        assert repaired.received == json.dumps({"_elspeth_no_arguments": True} if strict else {})
        assert repaired.admitted == repaired.invocation.arguments_canonical == "{}"
        assert repaired.invocation.status is ComposerToolStatus.SUCCESS and repaired.invocation.wire_conformant is True
        assert repaired.invocation.version_after == inv.version_before == repaired.invocation.version_before
        assert repaired.wire.blocks[0].call_id == "call_1"
        assert json.loads(repaired.wire.blocks[0].text)["success"] is True


@pytest.mark.asyncio
async def test_component_retry_succeeds_without_promising_target_exists(tmp_path: Path, tool_context: ToolContext) -> None:
    name = "get_pipeline_state"
    state = _dangling_destination_state()
    requested = {"component": "clean_rows"}
    invalid = {**requested, "extra": True}
    completion = _ScriptedCompletion(
        _response_with_call_id("state", name, invalid),
        _response_with_call_id("repaired", name, requested),
        _text_response("I cannot propose a change."),
    )
    recorder = BufferingRecorder()
    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            current_state=state,
            information_aware=True,
        )
    assert caught.value.planner_code is ComposerPlannerCode.DECLINED
    initial, receiving, after_repair = completion.requests
    for request in (initial, receiving):
        assert name in {tool["function"]["name"] for tool in request["tools"]}
    attempted, retry, terminal = recorder.planner_attempts
    for attempt in (attempted, retry):
        assert attempt.outcome is ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED
        assert attempt.selected_tools == (name,)
    assert not attempted.new_information and attempted.requested_information == retry.requested_information
    assert terminal.outcome is ComposerPlannerAttemptOutcome.DECLINED
    refused, repaired = recorder.invocations
    for inv in (refused, repaired):
        assert inv.tool_name == name and inv.version_before == state.version and not inv.cache_hit
    assert refused.tool_call_id == "state" and refused.arguments_canonical == canonical_json(invalid)
    assert refused.status is ComposerToolStatus.ARG_ERROR and refused.error_category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    assert refused.version_after is None and refused.wire_conformant is False
    expected = _unexpected(name)
    assert _feedback(receiving["messages"], refused.tool_call_id)[0].text == json.dumps(expected)
    assert refused.result_canonical == canonical_json(expected)
    assert repaired.tool_call_id == "repaired" and repaired.arguments_canonical == canonical_json(requested)
    assert repaired.status is ComposerToolStatus.SUCCESS and repaired.error_category is None
    assert repaired.version_after == state.version and repaired.wire_conformant is True
    body = json.loads(_feedback(after_repair["messages"], repaired.tool_call_id)[0].text)
    assert body["success"] is True and body["version"] == state.version
    assert body["data"]["node"]["id"] == requested["component"]
    assert body["data"]["node"]["plugin"] == "field_mapper"
    assert repaired.result_canonical == canonical_json(body)


@pytest.mark.asyncio
async def test_admitted_missing_component_keeps_domain_feedback(tmp_path: Path, tool_context: ToolContext) -> None:
    name = "get_pipeline_state"
    arguments = {"component": "missing"}
    completion = _ScriptedCompletion(_response_with_call_id("state", name, arguments), _text_response("I cannot propose a change."))
    recorder = BufferingRecorder()
    state = _empty_state()
    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            current_state=state,
            information_aware=True,
        )
    assert caught.value.planner_code is ComposerPlannerCode.DECLINED
    initial, receiving = completion.requests
    assert name in {tool["function"]["name"] for tool in initial["tools"]}
    attempted, terminal = recorder.planner_attempts
    assert attempted.outcome is ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED
    assert attempted.selected_tools == (name,) and not attempted.new_information
    assert terminal.outcome is ComposerPlannerAttemptOutcome.DECLINED
    (inv,) = recorder.invocations
    assert inv.arguments_canonical == canonical_json(arguments) and not inv.cache_hit
    assert inv.tool_name == name and inv.tool_call_id == "state" and inv.version_before == state.version
    feedback = _feedback(receiving["messages"], inv.tool_call_id)[0]
    assert inv.status is ComposerToolStatus.FAILED and inv.error_category is None
    assert inv.version_after == state.version and inv.wire_conformant is True
    body = json.loads(feedback.text)
    assert body["success"] is False and body["version"] == state.version
    assert body["validation"]["errors"][0]["message"].startswith("Component 'missing' not found.")
    assert inv.result_canonical == canonical_json(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize("name", [_GRAMMAR, "list_models"])
async def test_noncanonical_discovery_object_is_audited_then_repaired(
    tmp_path: Path, tool_context: ToolContext, dialect: ToolContractDialect, name: str
) -> None:
    """An unsafe JSON integer can fail before dispatch, during key selection or on rejection bookkeeping."""
    strict = dialect is ToolContractDialect.OPENAI_STRICT
    bad_marker = strict and name == _GRAMMAR
    corrected: dict[str, object]
    semantic: dict[str, object]
    if name == _GRAMMAR:
        raw = '{"_elspeth_no_arguments":true,"extra":9007199254740993}' if strict else '{"extra":9007199254740993}'
        corrected = {"_elspeth_no_arguments": True} if strict else {}
        semantic = {}
    else:
        # A provider filter selects the model-list information key, which includes the limit.
        raw = '{"provider":"openai/","limit":9007199254740993}'
        corrected = {"provider": "openai/", "limit": 1}
        semantic = corrected
    call = _ToolCall("bad", _Function(name, raw))
    completion = _ScriptedCompletion(
        _Response(choices=[_Choice(_Message(content=None, tool_calls=[call]))], usage=_planner_usage()),
        _response_with_call_id("fixed", name, corrected),
        _text_response("I cannot propose a change."),
    )
    recorder = BufferingRecorder()
    state = _empty_state()
    execute = pipeline_planner.execute_discovery_tool_with_context
    with (
        patch.object(pipeline_planner, "execute_discovery_tool_with_context", wraps=execute) as dispatch,
        pytest.raises(PipelinePlannerError) as caught,
    ):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            current_state=state,
            information_aware=True,
            model_overrides={"tool_contract_dialect": dialect, "model_identifier": _PLANNER_MODEL},
        )
    assert caught.value.planner_code is ComposerPlannerCode.DECLINED
    dispatch.assert_called_once()
    assert dispatch.call_args.args[:2] == (name, ReceivedToolArguments(semantic))
    initial, receiving, after_repair = completion.requests
    for request in (initial, receiving):
        assert name in {tool["function"]["name"] for tool in request["tools"]}
    rejected, retried, terminal = recorder.planner_attempts
    for attempt in (rejected, retried):
        assert attempt.outcome is ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED
        assert attempt.selected_tools == (name,)
    assert not rejected.new_information and rejected.led_to is ComposerPlannerAttemptLedTo.CONTINUE
    assert terminal.outcome is ComposerPlannerAttemptOutcome.DECLINED
    refused, repaired = recorder.invocations
    assert refused.tool_name == name and refused.tool_call_id == "bad"
    assert refused.status is ComposerToolStatus.ARG_ERROR and not refused.cache_hit
    assert refused.version_before == state.version and refused.version_after is None
    assert refused.strict_sent is (True if strict else None)
    assert refused.wire_conformant is (name == "list_models")
    sentinel: dict[str, object]
    if bad_marker:
        expected = {"success": False, "error_code": "invalid_wire_envelope", "error": _instruction(name, True)}
        sentinel = {"_invalid_wire_arguments": True, "field_count": 2}
        assert refused.error_category is ToolArgumentErrorCategory.WIRE_ENVELOPE
        assert refused.error_class == "ToolArgumentError"
    else:
        expected = {
            "success": False,
            "error_code": "argument_canonicalization_failed",
            "error": f"Tool '{name}' arguments are not canonical JSON (IntegerDomainError).",
        }
        sentinel = {"_canonicalization_error": "IntegerDomainError", "_payload_keys": sorted(json.loads(raw))}
        assert refused.error_category is ToolArgumentErrorCategory.CANONICALIZATION
        assert refused.error_class == refused.error_message == "IntegerDomainError"
    assert refused.arguments_canonical == canonical_json(sentinel) and refused.arguments_hash == stable_hash(sentinel)
    assert refused.result_canonical == canonical_json(expected) and refused.result_hash == stable_hash(expected)
    assert _feedback(receiving["messages"], "bad")[0].text == json.dumps(expected)
    assert repaired.tool_name == name and repaired.tool_call_id == "fixed"
    assert repaired.status is ComposerToolStatus.SUCCESS and repaired.wire_conformant is True
    assert repaired.version_before == repaired.version_after == state.version
    assert repaired.arguments_canonical == canonical_json(semantic)
    body = json.loads(_feedback(after_repair["messages"], "fixed")[0].text)
    assert body["success"] is True and repaired.result_canonical == canonical_json(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize("changed", [False, True], ids=["reordered", "different-value"])
async def test_noncanonical_retries_distinguish_payloads_with_the_same_sentinel(
    tmp_path: Path, tool_context: ToolContext, dialect: ToolContractDialect, changed: bool
) -> None:
    first = {"_elspeth_no_arguments": True, "extra": 9007199254740993}
    reordered = dict(reversed(first.items()))
    last = {**first, "extra": 9007199254740995} if changed else first
    completion = _ScriptedCompletion(
        *(_response_with_call_id(f"bad-{i}", _GRAMMAR, args) for i, args in enumerate((first, reordered, last))),
        _text_response("I cannot propose a change."),
    )
    recorder = BufferingRecorder()
    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            information_aware=True,
            model_overrides={"tool_contract_dialect": dialect, "model_identifier": _PLANNER_MODEL},
        )
    assert caught.value.planner_code is ComposerPlannerCode.DECLINED
    assert len(recorder.invocations) == 3 and len(completion.requests) == 4
    assert all(inv.status is ComposerToolStatus.ARG_ERROR for inv in recorder.invocations)
    assert len({inv.arguments_hash for inv in recorder.invocations}) == 1
    hints = [
        message["content"]
        for message in completion.requests[-1]["messages"]
        if message["role"] == "user" and "failed with identical effective arguments" in message["content"]
    ]
    assert len(hints) == (0 if changed else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize("repair_budget", [0, 1], ids=["exhausted", "repaired"])
async def test_noncanonical_terminal_cannot_authorize_a_proposal(
    tmp_path: Path, tool_context: ToolContext, dialect: ToolContractDialect, repair_budget: int
) -> None:
    name = "emit_pipeline_proposal"
    invalid = _pipeline(tmp_path)
    invalid["source"]["options"]["skip_rows"] = 9007199254740993
    corrected = _pipeline(tmp_path)
    completion = _ScriptedCompletion(
        _response_with_call_id("bad-proposal", name, {"pipeline": invalid}),
        _response_with_call_id("fixed-proposal", name, {"pipeline": corrected}),
    )
    recorder = BufferingRecorder()
    expected = {
        "success": False,
        "error_code": "argument_canonicalization_failed",
        "error": "Tool 'emit_pipeline_proposal' arguments are not canonical JSON (IntegerDomainError).",
    }
    with pytest.raises(PipelinePlannerError) if repair_budget == 0 else nullcontext() as caught:
        proposal = await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            repair_budget=repair_budget,
            model_overrides={"tool_contract_dialect": dialect, "model_identifier": _PLANNER_MODEL},
        )
    assert len(completion.requests) == len(recorder.llm_calls) == len(recorder.planner_attempts) == 1 + repair_budget
    assert not recorder.invocations
    for request, call, attempt in zip(completion.requests, recorder.llm_calls, recorder.planner_attempts, strict=True):
        assert name in {tool["function"]["name"] for tool in request["tools"]}
        assert call.status is ComposerLLMCallStatus.SUCCESS
        assert call.planner_call_ordinal == attempt.planner_call_ordinal
        assert attempt.selected_tools == (name,)
    rejected, *later = recorder.private_candidates
    assert rejected.tool_call_id == "bad-proposal" and rejected.status == "arg_error"
    assert rejected.raw_arguments == json.dumps({"pipeline": invalid})
    assert rejected.arguments_canonical == canonical_json({"_canonicalization_error": "IntegerDomainError", "_payload_keys": ["pipeline"]})
    assert rejected.authority_arguments_canonical is None
    assert rejected.canonicalization_error_class == "IntegerDomainError"
    assert rejected.result_canonical == canonical_json(expected)
    evidence = build_private_tool_evidence(
        session_id="session",
        operation_id="operation",
        operation_epoch=1,
        tool_call_id=rejected.tool_call_id,
        evidence_id=rejected.evidence_id,
        tool_name=rejected.tool_name,
        status=rejected.status,
        arguments_canonical=rejected.arguments_canonical,
        authority_arguments_canonical=rejected.authority_arguments_canonical,
        result_canonical=rejected.result_canonical,
        raw_arguments=rejected.raw_arguments,
    )
    assert evidence.authority_arguments is None
    assert evidence.arguments.reasons == ("canonical_sentinel",)
    assert evidence.wire_arguments.reasons == ("unsupported",)
    assert evidence.result.content == rejected.result_canonical
    with pytest.raises(AuditIntegrityError, match="noncanonical"):
        replace(rejected, disposition=PrivateCandidateWithoutResult(PrivateCandidateStatus.ACCEPTED))
    with pytest.raises(AuditIntegrityError, match="noncanonical"):
        replace(rejected, authority_arguments_canonical=rejected.arguments_canonical)
    refusal = recorder.planner_attempts[0]
    assert refusal.outcome is ComposerPlannerAttemptOutcome.ARG_ERROR
    assert refusal.rejection_codes == ("argument_canonicalization_failed",)
    if repair_budget == 0:
        assert not later and refusal.led_to is ComposerPlannerAttemptLedTo.TERMINAL
        assert caught is not None and caught.value.planner_code is ComposerPlannerCode.REPAIR_EXHAUSTED
        assert caught.value.detail_codes == refusal.rejection_codes
        return
    assert refusal.led_to is ComposerPlannerAttemptLedTo.REPAIR
    assert _feedback(completion.requests[1]["messages"], "bad-proposal")[0].text == json.dumps(expected)
    (accepted,) = later
    assert accepted.tool_call_id == "fixed-proposal" and accepted.status == "accepted"
    assert accepted.arguments_canonical == accepted.authority_arguments_canonical == canonical_json({"pipeline": corrected})
    with pytest.raises(AuditIntegrityError, match="requires canonical authority"):
        replace(accepted, authority_arguments_canonical=None)
    assert recorder.planner_attempts[1].outcome is ComposerPlannerAttemptOutcome.ACCEPTED
    assert proposal.proposal.repair_count == 1
    assert deep_thaw(proposal.proposal.pipeline) == corrected


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_first", [True, False], ids=["invalid-first", "invalid-last"])
@pytest.mark.parametrize("sibling", ["emit_pipeline_proposal", _GRAMMAR])
async def test_noncanonical_terminal_batch_preserves_rejection_and_retry_evidence(
    tmp_path: Path, tool_context: ToolContext, sibling: str, invalid_first: bool
) -> None:
    name = "emit_pipeline_proposal"
    invalid = _pipeline(tmp_path)
    invalid["source"]["options"]["skip_rows"] = 9007199254740993
    valid = _pipeline(tmp_path)
    bad = (name, {"pipeline": invalid})
    other = (sibling, {"pipeline": valid} if sibling == name else {})
    batch = (bad, other) if invalid_first else (other, bad)
    completion = _ScriptedCompletion(_response(*batch), _response_with_call_id("fixed-proposal", name, {"pipeline": valid}))
    recorder = BufferingRecorder()
    proposal = await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder, repair_budget=1)

    initial, retry = completion.requests
    first, second = recorder.llm_calls
    refused, accepted = recorder.planner_attempts
    *prior, fixed = recorder.private_candidates
    assert not recorder.invocations
    assert first.planner_call_ordinal == refused.planner_call_ordinal == 1
    assert second.planner_call_ordinal == accepted.planner_call_ordinal == 2
    assert first.messages_hash == stable_hash(initial["messages"])
    assert second.messages_hash == stable_hash(retry["messages"])
    assert second.status is ComposerLLMCallStatus.SUCCESS
    assert accepted.outcome is ComposerPlannerAttemptOutcome.ACCEPTED
    assert accepted.led_to is ComposerPlannerAttemptLedTo.DONE
    assert fixed.tool_call_id == "fixed-proposal" and fixed.status == "accepted"
    assert fixed.arguments_canonical == fixed.authority_arguments_canonical == canonical_json({"pipeline": valid})
    assert fixed.canonicalization_error_class is None
    assert deep_thaw(proposal.proposal.pipeline) == valid

    if sibling == name:
        # Two terminals invalidate the response before either can become a candidate.
        assert first.status is ComposerLLMCallStatus.MALFORMED_RESPONSE
        assert refused.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
        assert refused.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE
        assert refused.led_to is ComposerPlannerAttemptLedTo.CONTINUE
        assert not refused.selected_tools and not prior
        assert proposal.proposal.repair_count == 0
        assert retry["messages"][-1] == {"role": "user", "content": _MALFORMED_NOTICE}
        assert all(message["role"] not in {"assistant", "tool"} for message in retry["messages"])
        return

    assert first.status is ComposerLLMCallStatus.SUCCESS
    assert refused.outcome is ComposerPlannerAttemptOutcome.GUARD_FIRED
    assert refused.led_to is ComposerPlannerAttemptLedTo.REPAIR
    assert refused.selected_tools == tuple(tool for tool, _ in batch)
    assert proposal.proposal.repair_count == 1
    replies = [message for message in retry["messages"] if message["role"] == "tool"]
    assert [reply["tool_call_id"] for reply in replies] == ["call-1", "call-2"]
    for reply in replies:
        body = json.loads(reply["content"])
        assert body["success"] is False and body["error_code"] == "terminal_call_not_alone"
    (rejected,) = prior
    assert rejected.tool_call_id == ("call-1" if invalid_first else "call-2")
    assert rejected.status == "received_not_dispatched" and rejected.result_canonical is None
    assert rejected.raw_arguments == json.dumps({"pipeline": invalid})
    assert rejected.arguments_canonical == canonical_json({"_canonicalization_error": "IntegerDomainError", "_payload_keys": ["pipeline"]})
    assert rejected.authority_arguments_canonical is None
    assert rejected.canonicalization_error_class == "IntegerDomainError"


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize("raw", ["{", "[]"])
async def test_framing_exhausts_response_retries_without_tool_feedback(
    tmp_path: Path, tool_context: ToolContext, dialect: ToolContractDialect, raw: str
) -> None:
    malformed = _malformed_response(_ToolCall("bad", _Function(_GRAMMAR, raw)))
    completion = _ScriptedCompletion(malformed, malformed, malformed)
    recorder = BufferingRecorder()
    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            model_overrides={"tool_contract_dialect": dialect, "model_identifier": _PLANNER_MODEL},
        )
    assert caught.value.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE
    assert not recorder.invocations
    assert [attempt.led_to for attempt in recorder.planner_attempts] == [
        ComposerPlannerAttemptLedTo.CONTINUE,
        ComposerPlannerAttemptLedTo.CONTINUE,
        ComposerPlannerAttemptLedTo.TERMINAL,
    ]
    for request, call, attempt in zip(completion.requests, recorder.llm_calls, recorder.planner_attempts, strict=True):
        assert call.status is ComposerLLMCallStatus.MALFORMED_RESPONSE
        assert attempt.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
        assert attempt.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE
        assert all(message["role"] not in {"assistant", "tool"} for message in request["messages"])
    assert completion.requests[1]["messages"][-1] == {"role": "user", "content": _MALFORMED_NOTICE}
