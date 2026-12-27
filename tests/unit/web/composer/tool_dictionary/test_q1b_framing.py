"""Q1b(i) compares identifiable raw frames at the Web and planner response boundaries."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from uuid import UUID

import pytest

from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus, ToolContractDialect
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttemptLedTo, ComposerPlannerAttemptOutcome, ComposerPlannerCode
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.web.composer import pipeline_planner, tool_batch
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.pipeline_planner import PipelinePlannerError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, OfferProfile, SurfaceCapability, eligibility_for
from elspeth.web.composer.tool_dictionary.floor import assess_floor, partition_floor
from elspeth.web.composer.tool_dictionary.owners import resolve_owner
from elspeth.web.composer.tool_dictionary.records import (
    Binding,
    CaseRef,
    ClaimRef,
    DivergenceWitness,
    ObservationRef,
    ProofOutcome,
    Requirement,
    RequirementAssessment,
    RequirementKind,
    Scenario,
    WitnessAssessment,
)
from elspeth.web.composer.tool_dictionary.yaml_contracts import ClaimSelector, SharedBasis, parse_shared
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.session_fences import acquire_compose_context, seed_session_operation_fence
from tests.unit.web.composer._helpers import (
    _clean_advisor_checkpoint,
    _composer_service_with_session,
    _make_llm_response,
    _mock_catalog,
    _persisted_tool_responses,
)
from tests.unit.web.composer.test_compose_loop_persistence import _patch_auto_commit_preferences, _tool_batch_response
from tests.unit.web.composer.test_compose_loop_wire_decode import _settings_for
from tests.unit.web.composer.test_pipeline_planner import (
    _Choice,
    _Function,
    _Message,
    _plan,
    _planner_usage,
    _Response,
    _response_with_call_id,
    _ScriptedCompletion,
    _text_response,
    _ToolCall,
)
from tests.unit.web.composer.test_pipeline_planner_protocol_rejections import _MALFORMED_NOTICE
from tests.unit.web.composer.test_planner_strict_dialect import _PLANNER_MODEL
from tests.unit.web.composer.test_tools import _stage1_valid_preview_state
from tests.unit.web.composer.tool_dictionary.facts import surface_facts
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.test_facts import _record
from tests.unit.web.composer.tool_dictionary.test_step1a import ENTRIES, ROOT
from tests.unit.web.composer.tool_dictionary.web_cases import _feedback

_GRAMMAR = "get_expression_grammar"
_STRICT = ToolContractDialect.OPENAI_STRICT


def _valid(name: str, dialect: ToolContractDialect) -> dict[str, object]:
    if dialect is ToolContractDialect.NONE:
        return {}
    if name == _GRAMMAR:
        return {"_elspeth_no_arguments": True}
    return {"component": None, "since_start": None, "field_path": None, "offset_chars": None, "expected_sha256": None}


def _check_repair(invocation: ComposerToolInvocation, messages: list[dict[str, Any]], name: str, dialect: ToolContractDialect) -> None:
    assert invocation.tool_call_id == "fixed" and invocation.tool_name == name
    assert invocation.status is ComposerToolStatus.SUCCESS
    assert invocation.arguments_canonical == "{}"
    assert invocation.strict_sent is (True if dialect is _STRICT else None)
    assert invocation.wire_conformant is True and invocation.version_after == invocation.version_before
    assert json.loads(_feedback(messages, "fixed")[0].text)["success"] is True


def _check_offer(request: dict[str, Any], name: str, dialect: ToolContractDialect) -> None:
    (function,) = [tool["function"] for tool in request["tools"] if tool["function"]["name"] == name]
    assert function.get("strict") is (True if dialect is _STRICT else None)


async def _web(name: str, raw: str, dialect: ToolContractDialect) -> dict[str, Any]:
    composer, sid = _composer_service_with_session(catalog=_mock_catalog(), settings=_settings_for(dialect))
    sessions = composer._sessions_service
    assert isinstance(sessions, SessionServiceImpl)
    with sessions._engine.begin() as connection:
        seed_session_operation_fence(connection, sid, owner_instance_id=sessions.session_operation_owner_instance_id)
    before = _stage1_valid_preview_state()
    bad = _tool_batch_response(("bad", name, {}))
    bad.choices[0].message.tool_calls[0].function.arguments = raw
    replies = (bad, _tool_batch_response(("fixed", name, _valid(name, dialect))), _make_llm_response(content="Done."))
    requests: list[dict[str, Any]] = []
    dispatch = Mock(wraps=tool_batch.execute_tool)

    async def completion(**kwargs: Any) -> Any:
        assert dispatch.call_count == int(len(requests) == 2)
        requests.append(deepcopy({"messages": kwargs["messages"], "tools": kwargs["tools"]}))
        return replies[len(requests) - 1]

    with pytest.MonkeyPatch.context() as mp:
        _patch_auto_commit_preferences(mp, sessions)
        mp.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
        mp.setattr("litellm.acompletion", completion)
        mp.setattr(tool_batch, "execute_tool", dispatch)
        async with acquire_compose_context(sessions, UUID(sid)) as context:
            message = await sessions.add_message(
                UUID(sid), "user", "Inspect this draft.", writer_principal="route_user_message", session_operation_context=context
            )
            result = await composer.compose(
                message.content, [], before, session_id=sid, user_message_id=str(message.id), session_operation_context=context
            )

    initial, retry, final = requests
    dispatch.assert_called_once()
    assert dispatch.call_args.args[:2] == (name, ReceivedToolArguments({}))
    assert result.state == before
    for request, call in zip(requests, result.llm_calls, strict=True):
        assert call.status is ComposerLLMCallStatus.SUCCESS
        assert call.messages_hash == stable_hash(request["messages"])
    for request in (initial, retry):
        _check_offer(request, name, dialect)
    refused, fixed = result.tool_invocations
    assert refused.tool_call_id == "bad" and refused.tool_name == name
    assert refused.status is ComposerToolStatus.ARG_ERROR and not refused.cache_hit
    assert refused.version_after is None and refused.version_before == fixed.version_before
    assert refused.strict_sent is fixed.strict_sent
    assert refused.wire_conformant is (False if raw == "[]" else None)
    arguments: dict[str, object]
    if raw == "[]":
        category = ToolArgumentErrorCategory.WIRE_NOT_OBJECT
        error_class = "ToolArgumentError"
        error = f"Tool '{name}' arguments must be a JSON object, got list."
        arguments = {"_decoded_non_object": []}
    elif raw in ("{", ""):
        category = ToolArgumentErrorCategory.WIRE_JSON_INVALID
        error_class = "JSONDecodeError"
        place = (
            "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
            if raw
            else "Expecting value: line 1 column 1 (char 0)"
        )
        error = f"Invalid JSON in arguments: {place}"
        arguments = {"_unparseable_arguments": raw, "_truncated": False}
    else:
        category = ToolArgumentErrorCategory.WIRE_JSON_BOUNDS
        error_class = "JsonBoundaryError"
        error = f"Invalid JSON in arguments: {name} arguments exceeds the 64-level JSON depth limit"
        arguments = {"_redaction_status": "invalid_tool_arguments", "error_class": error_class}
    assert refused.error_category is category and refused.error_class == error_class
    assert refused.arguments_canonical == canonical_json(arguments)
    body = {"success": False, "error_code": category.value, "error": error}
    assert refused.result_canonical == canonical_json(body)
    (assistant,) = [message for message in retry["messages"] if message["role"] == "assistant"]
    (replay,) = assistant["tool_calls"]
    assert replay["id"] == "bad" and replay["function"]["name"] == name
    expected_replay = [] if raw == "[]" else {"_redaction_status": "invalid_tool_arguments", "error_class": error_class}
    assert json.loads(replay["function"]["arguments"]) == expected_replay
    (feedback,) = [message for message in retry["messages"] if message["role"] == "tool"]
    assert feedback == {"role": "tool", "tool_call_id": "bad", "content": json.dumps(body)}
    first, second = _persisted_tool_responses(composer, sid)
    assert (first["tool_call_id"], second["tool_call_id"]) == ("bad", "fixed")
    visible = json.loads(first["result_canonical"])
    assert visible["_redaction_status"] == "arg_error"
    assert visible["error_class"] == error_class and visible["error_category"] == category.value
    _check_repair(fixed, final["messages"], name, dialect)
    return feedback


async def _planner(
    tmp_path: Path, tool_context: ToolContext, name: str, raw: str, dialect: ToolContractDialect, *, exhaust: bool
) -> dict[str, Any]:
    def malformed(call_id: str) -> _Response:
        call = _ToolCall(call_id, _Function(name, raw))
        return _Response(choices=[_Choice(message=_Message(content=None, tool_calls=[call]))], usage=_planner_usage())

    rest = (
        (malformed("second"), malformed("third"))
        if exhaust
        else (
            _response_with_call_id("fixed", name, _valid(name, dialect)),
            _text_response("I cannot propose a change."),
        )
    )
    completion = _ScriptedCompletion(malformed("bad"), *rest)
    recorder = BufferingRecorder()
    with (
        patch.object(
            pipeline_planner, "execute_discovery_tool_with_context", wraps=pipeline_planner.execute_discovery_tool_with_context
        ) as dispatch,
        pytest.raises(PipelinePlannerError) as caught,
    ):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            information_aware=True,
            model_overrides={"tool_contract_dialect": dialect, "model_identifier": _PLANNER_MODEL},
        )
    assert caught.value.planner_code is (ComposerPlannerCode.MALFORMED_RESPONSE if exhaust else ComposerPlannerCode.DECLINED)
    assert len(completion.requests) == 3
    for index, (request, call, attempt) in enumerate(zip(completion.requests, recorder.llm_calls, recorder.planner_attempts, strict=True)):
        assert call.planner_call_ordinal == attempt.planner_call_ordinal == index + 1
        assert call.messages_hash == stable_hash(request["messages"])
        if exhaust or index < 2:
            _check_offer(request, name, dialect)
            assert all(message["role"] not in {"assistant", "tool"} for message in request["messages"])
            if index:
                assert request["messages"][-1] == {"role": "user", "content": _MALFORMED_NOTICE}
        if exhaust or index == 0:
            assert call.status is ComposerLLMCallStatus.MALFORMED_RESPONSE
            assert attempt.outcome is ComposerPlannerAttemptOutcome.MALFORMED_RESPONSE
            assert attempt.planner_code is ComposerPlannerCode.MALFORMED_RESPONSE
            assert attempt.led_to is (ComposerPlannerAttemptLedTo.TERMINAL if index == 2 else ComposerPlannerAttemptLedTo.CONTINUE)
            assert not attempt.selected_tools and not attempt.new_information and not attempt.requested_information
        else:
            assert call.status is ComposerLLMCallStatus.SUCCESS
    assert not recorder.private_candidates
    if exhaust:
        dispatch.assert_not_called()
        assert not recorder.invocations
    else:
        dispatch.assert_called_once()
        assert dispatch.call_args.args[:2] == (name, ReceivedToolArguments({}))
        _, corrected, terminal = recorder.planner_attempts
        assert corrected.selected_tools == (name,) and corrected.outcome is ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED
        assert corrected.to_dict()["requested_information"] == ["expression.grammar" if name == _GRAMMAR else "pipeline.full"]
        assert terminal.outcome is ComposerPlannerAttemptOutcome.DECLINED
        (fixed,) = recorder.invocations
        _check_repair(fixed, completion.requests[2]["messages"], name, dialect)
    notice: dict[str, Any] = completion.requests[1]["messages"][-1]
    return notice


def _assess(case_id: str, dialect: ToolContractDialect, web: dict[str, Any], planner: dict[str, Any]) -> None:
    document = parse_shared(ENTRIES / "shared.yaml")
    (claim,) = (claim for claim in document.claims if claim.applies is ClaimSelector.WEB_PLANNER_FRAMING)
    assert claim.id == "framing.q1b_i"
    assert claim.kind is RequirementKind.EVIDENCE and claim.basis == SharedBasis("reviewed")
    assert claim.assertion_id == test_identifiable_framing.__name__
    (owner,) = claim.owners
    assert resolve_owner(owner.ref, ROOT / "src") is pipeline_planner._plan_pipeline_inner
    snapshot = snapshot_live_registrars()
    record = _record(snapshot, _GRAMMAR)
    eligibility = eligibility_for(snapshot, _GRAMMAR)
    facts = surface_facts(snapshot, record)
    partition = partition_floor(record, eligibility, facts)
    floor = partition[0]
    reference = ClaimRef(document.namespace, claim.id)
    case = CaseRef(reference, case_id)
    refs = tuple(ObservationRef(record.tool, case_id, f"{path.value}.{dialect.value}") for path in (EntryPath.WEB, EntryPath.PLANNER))
    witness = DivergenceWitness(reference, case, refs, "web_feedback_planner_retry", "both_send_correlated_feedback", owner.ref)
    reproduced = web["tool_call_id"] == "bad" and planner == {"role": "user", "content": _MALFORMED_NOTICE}
    converged = planner["role"] == web["role"] == "tool" and planner["tool_call_id"] == web["tool_call_id"]
    observed = WitnessAssessment(witness, reproduced, converged)
    mismatch = replace(observed, witness=replace(witness, case=CaseRef(reference, "other")))
    for path in (EntryPath.WEB, EntryPath.PLANNER):
        (surface,) = [
            fact.surface
            for fact in facts
            if fact.surface.member.path is path
            and fact.surface.member.dialect is dialect
            and fact.surface.offer_profile is OfferProfile.FULL
        ]
        basis = next(cell for cell in floor if cell.surface == surface and cell.capability is SurfaceCapability.CALLABLE)
        cell = replace(basis, kind=claim.kind, scenario=Scenario.REVIEWED, subject=(claim.id, case_id))
        requirement = Requirement(reference, claim.kind, surface, case, claim.assertion_id, refs)
        bindings = (Binding(cell, requirement),)
        proofs = (RequirementAssessment(requirement, ProofOutcome.CONTRADICTS, refs),)
        for invalid in ((), (mismatch,)):
            with pytest.raises(ValueError, match="matching witness"):
                assess_floor(record, partition, bindings, proofs, invalid, reviewed=(cell,), shared_claims=(reference,))
        result = assess_floor(record, partition, bindings, proofs, (observed,), reviewed=(cell,), shared_claims=(reference,))
        assert result.shared_framing and not result.divergent and not result.complete
        assert result.missing == floor


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", [ToolContractDialect.NONE, _STRICT])
@pytest.mark.parametrize("name", [_GRAMMAR, "get_pipeline_state"])
@pytest.mark.parametrize(
    ("case_id", "raw"),
    # No text at all is the likeliest wrong call of a tool without arguments. It is not read as an empty object.
    [("brace", "{"), ("empty", ""), ("array", "[]"), ("depth", '{"x":' + "[" * 64 + "0" + "]" * 64 + "}")],
    ids=["brace", "empty", "array", "depth"],
)
async def test_identifiable_framing(
    tmp_path: Path, tool_context: ToolContext, name: str, dialect: ToolContractDialect, case_id: str, raw: str
) -> None:
    web = await _web(name, raw, dialect)
    planner = await _planner(tmp_path, tool_context, name, raw, dialect, exhaust=False)
    assert planner == await _planner(tmp_path, tool_context, name, raw, dialect, exhaust=True)
    # Only grammar has a reviewed facts provider. State remains a backlog control.
    if name == _GRAMMAR:
        _assess(case_id, dialect, web, planner)
