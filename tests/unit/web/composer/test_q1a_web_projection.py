"""Exercise the Web argument boundary through the next provider request."""

from __future__ import annotations

import json
from hashlib import sha256
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import update

from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.service import ComposeLoopTestResult, ComposerServiceImpl
from elspeth.web.sessions.models import sessions_table
from elspeth.web.sessions.service import SessionServiceImpl
from tests.unit.web.composer._helpers import _persisted_tool_responses
from tests.unit.web.composer.conftest import _fake_llm_response
from tests.unit.web.composer.test_schema_gate_repair_signal import _raw_call_llm, _RecordingComposeLLM, _run_schema_turn, _seed_state

_MISSING = ("Required value is missing", "missing")
_UNEXPECTED = ("Unexpected value", "unexpected")
_TYPE = ("Value has invalid type", "invalid_type")
_METADATA_REPAIR = "Remove unsupported root properties. Allowed properties: patch."
_EMPTY_REPAIR = "This tool takes no arguments. Call it with {}."


def _schema(name: str, *issues: tuple[list[str], tuple[str, str]], repair: str | None = None) -> dict[str, object]:
    body: dict[str, object] = {
        "success": False,
        "error_code": "schema_validation",
        "error": f"Tool '{name}' arguments do not match the declared schema.",
        "validation_errors": [{"loc": path, "msg": message, "type": code} for path, (message, code) in issues],
    }
    if repair is not None:
        body["repair_instruction"] = repair
    return body


def _check_refusal(
    service: ComposerServiceImpl,
    session_id: str,
    turn: ComposeLoopTestResult,
    llm: _RecordingComposeLLM,
    body: dict[str, object],
    category: ToolArgumentErrorCategory,
    error_class: str = "ToolArgumentError",
) -> ComposerToolInvocation:
    # The first tool message appears in the very next model request. A later
    # repair can send that same conversation history a second time.
    sent = llm.tool_messages[0]
    assert sent["tool_call_id"] == "call_repair"
    assert sent["content"] == json.dumps(body)
    invocation = turn.tool_invocations[0]
    assert invocation.tool_call_id == sent["tool_call_id"]
    assert invocation.status is ComposerToolStatus.ARG_ERROR
    assert invocation.version_after is None and not invocation.cache_hit
    assert invocation.error_class == error_class and invocation.error_category is category
    canonical = canonical_json(body)
    assert invocation.result_canonical == canonical
    assert invocation.result_hash == sha256(canonical.encode()).hexdigest()
    # The diagnostic outcome covers the last batch. Read the first response
    # from the database even when a corrected call followed it.
    if len(turn.tool_invocations) == 1:
        (outcome,) = turn.tool_outcomes
        assert outcome.error_class == error_class and outcome.error_category is category
    first = _persisted_tool_responses(service, session_id)[0]
    assert first["tool_call_id"] == invocation.tool_call_id
    visible = json.loads(first["result_canonical"])
    assert visible["_redaction_status"] == "arg_error"
    assert visible["error_class"] == error_class and visible["error_category"] == category.value
    assert "PRIVATE" not in first["result_canonical"]
    return invocation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments", "issues"),
    [
        ("inspect_prompt_targets", {}, [(["node_id"], _MISSING)]),
        ("inspect_prompt_targets", {"node_id": 123}, [(["node_id"], _TYPE)]),
        ("inspect_prompt_targets", {"node_id": "absent", "PRIVATE": True}, [([], _UNEXPECTED)]),
        ("set_metadata", {}, [(["patch"], _MISSING)]),
        ("set_metadata", {"patch": {"description": ["PRIVATE"]}}, [(["patch", "description"], _TYPE)]),
        ("set_metadata", {"patch": {"description": None}}, [(["patch", "description"], _TYPE)]),
        ("set_metadata", {"patch": {"PRIVATE": "value"}}, [(["patch"], _UNEXPECTED)]),
        ("set_metadata", {"patch": {"name": "   "}, "PRIVATE": 1}, [([], _UNEXPECTED)]),
        ("set_output", {}, [(["sink_name"], _MISSING), (["plugin"], _MISSING), (["options"], _MISSING)]),
        ("set_output", {"sink_name": 7, "plugin": "csv", "options": {}}, [(["sink_name"], _TYPE)]),
        ("set_output", {"sink_name": "out", "plugin": "csv", "options": {}, "PRIVATE": True}, [([], _UNEXPECTED)]),
        (
            "splice_transform",
            {"predecessor_id": "source", "successor_id": "sink", "node": {"plugin": "passthrough", "options": {}}},
            [(["node", "id"], _MISSING)],
        ),
        (
            "request_interpretation_review",
            {"affected_node_id": "n1", "kind": "vague_term", "user_term": ["PRIVATE"]},
            [(["user_term"], _TYPE)],
        ),
        (
            "request_advisor_hint",
            {"trigger": "proactive_security_safety", "problem_summary": "stuck", "recent_errors": [], "attempted_actions": "PRIVATE"},
            [(["attempted_actions"], _TYPE)],
        ),
    ],
)
async def test_web_schema_refusal_precedes_handlers(
    fake_composer_service: ComposerServiceImpl,
    result_session_id: str,
    name: str,
    arguments: dict[str, object],
    issues: list[tuple[list[str], tuple[str, str]]],
) -> None:
    service = fake_composer_service
    sessions = service._require_sessions_service()
    sid = UUID(result_session_id)
    base = await _seed_state(service, result_session_id)
    llm = _raw_call_llm(name=name, raw_arguments=json.dumps(arguments))
    turn = await _run_schema_turn(service, result_session_id, llm, current_state_id=base)
    assert len(turn.tool_invocations) == len(llm.tool_messages) == 1
    _check_refusal(service, result_session_id, turn, llm, _schema(name, *issues), ToolArgumentErrorCategory.SCHEMA_SHAPE)
    current = await sessions.get_current_state(sid)
    assert current is not None and str(current.id) == base
    assert not await sessions.list_composition_proposals(sid)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["list_sources", "get_expression_grammar"])
@pytest.mark.parametrize("bad", [None, {}, {"_elspeth_no_arguments": False}, {"_elspeth_no_arguments": True, "PRIVATE": 1}])
async def test_empty_tool_refusal_and_actual_repair(
    fake_composer_service: ComposerServiceImpl, result_session_id: str, name: str, bad: dict[str, object] | None
) -> None:
    service = fake_composer_service
    if bad is None:
        service._planner_dialect = ToolContractDialect.NONE
        arguments = {"PRIVATE": 1}
        corrected = {}
        body = _schema(name, ([], _UNEXPECTED), repair=_EMPTY_REPAIR)
        category = ToolArgumentErrorCategory.SCHEMA_SHAPE
    else:
        service._planner_dialect = ToolContractDialect.OPENAI_STRICT
        arguments = bad
        corrected = {"_elspeth_no_arguments": True}
        body = {
            "success": False,
            "error_code": "invalid_wire_envelope",
            "error": f"Tool '{name}' takes no semantic arguments. Call it with {{\"_elspeth_no_arguments\": true}} exactly.",
        }
        category = ToolArgumentErrorCategory.WIRE_ENVELOPE
    llm = _RecordingComposeLLM(
        (
            _fake_llm_response(tool_calls=({"id": "call_repair", "name": name, "arguments": arguments},)),
            _fake_llm_response(tool_calls=({"id": "corrected", "name": name, "arguments": corrected},)),
            _fake_llm_response(content="Done."),
        )
    )
    turn = await _run_schema_turn(service, result_session_id, llm)
    invocation = _check_refusal(service, result_session_id, turn, llm, body, category)
    assert invocation.wire_conformant is False
    if bad is not None:
        assert invocation.strict_sent is True
        assert json.loads(invocation.arguments_canonical) == {
            "_redaction_status": "invalid_tool_arguments",
            "error_class": "ToolArgumentError",
        }
    _, repaired = turn.tool_invocations
    assert repaired.tool_call_id == "corrected" and repaired.status is ComposerToolStatus.SUCCESS
    assert repaired.version_before == repaired.version_after == invocation.version_before
    assert repaired.wire_conformant is True and not repaired.cache_hit


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", [False, True])
async def test_only_corrected_metadata_can_stage_under_explicit_approval(
    fake_composer_service: ComposerServiceImpl, result_session_id: str, blank: bool
) -> None:
    service = fake_composer_service
    sessions = service._require_sessions_service()
    assert isinstance(sessions, SessionServiceImpl)
    sid = UUID(result_session_id)
    base = await _seed_state(service, result_session_id)
    with sessions._engine.begin() as conn:
        conn.execute(update(sessions_table).where(sessions_table.c.id == result_session_id).values(trust_mode="explicit_approve"))
    assert (await sessions.get_composer_preferences(sid)).trust_mode == "explicit_approve"
    corrected = {"patch": {"name": "Dispatch"}}
    if blank:
        arguments = {"patch": {"name": "   "}}
        body = {
            "success": False,
            "error_code": "invalid_metadata_name",
            "error": "Tool 'set_metadata' requires a nonblank patch.name.",
            "validation_errors": [{"loc": ["patch", "name"], "msg": "Value is invalid", "type": "invalid_value"}],
        }
        category = ToolArgumentErrorCategory.MODEL_VALIDATION
    else:
        arguments = {**corrected, "PRIVATE": 1}
        body = _schema("set_metadata", ([], _UNEXPECTED), repair=_METADATA_REPAIR)
        category = ToolArgumentErrorCategory.SCHEMA_SHAPE
    llm = _RecordingComposeLLM(
        (
            _fake_llm_response(tool_calls=({"id": "call_repair", "name": "set_metadata", "arguments": arguments},)),
            _fake_llm_response(tool_calls=({"id": "corrected", "name": "set_metadata", "arguments": corrected},)),
            _fake_llm_response(content="Done."),
        )
    )
    with patch.object(sessions, "create_composition_proposal", wraps=sessions.create_composition_proposal) as stage:
        turn = await _run_schema_turn(service, result_session_id, llm, current_state_id=base)
    _check_refusal(service, result_session_id, turn, llm, body, category)
    stage.assert_awaited_once()
    assert stage.await_args is not None and stage.await_args.kwargs["tool_call_id"] == "corrected"
    _, staged = turn.tool_invocations
    assert staged.status is ComposerToolStatus.SUCCESS and staged.version_after == staged.version_before
    (proposal,) = await sessions.list_composition_proposals(sid)
    assert proposal.status == "pending" and proposal.tool_call_id == "corrected"
    assert json.loads(staged.result_canonical)["data"]["status"] == "APPROVAL_REQUIRED"
    current = await sessions.get_current_state(sid)
    assert current is not None and str(current.id) == base


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["9007199254740993", '{"patch": {"name": 9007199254740993}}'])
async def test_canonicalization_refusal_precedes_schema(
    fake_composer_service: ComposerServiceImpl, result_session_id: str, raw: str
) -> None:
    llm = _raw_call_llm(name="set_metadata", raw_arguments=raw)
    turn = await _run_schema_turn(fake_composer_service, result_session_id, llm)
    body = {
        "success": False,
        "error_code": "argument_canonicalization_failed",
        "error": "Tool 'set_metadata' arguments are not canonical JSON (IntegerDomainError).",
    }
    _check_refusal(
        fake_composer_service, result_session_id, turn, llm, body, ToolArgumentErrorCategory.CANONICALIZATION, "IntegerDomainError"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", list(ToolContractDialect))
async def test_web_framing_still_returns_feedback_before_another_provider_call(
    fake_composer_service: ComposerServiceImpl, result_session_id: str, dialect: ToolContractDialect
) -> None:
    fake_composer_service._planner_dialect = dialect
    llm = _raw_call_llm(name="list_sources", raw_arguments="{")
    turn = await _run_schema_turn(fake_composer_service, result_session_id, llm)
    (sent,) = llm.tool_messages
    body = json.loads(sent["content"])
    assert tuple(body) == ("success", "error_code", "error")
    assert body["success"] is False and body["error_code"] == "wire_json_invalid"
    assert body["error"].startswith("Invalid JSON in arguments: ")
    category = ToolArgumentErrorCategory.WIRE_JSON_INVALID
    _check_refusal(fake_composer_service, result_session_id, turn, llm, body, category, "JSONDecodeError")


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", list(ToolContractDialect))
@pytest.mark.parametrize("name", ["list_sources", "set_metadata"])
@pytest.mark.parametrize(("raw", "kind"), [("[]", "list"), ('"PRIVATE"', "str"), ("null", "NoneType")])
async def test_arguments_that_are_no_object_get_the_common_refusal(
    fake_composer_service: ComposerServiceImpl, result_session_id: str, dialect: ToolContractDialect, name: str, raw: str, kind: str
) -> None:
    fake_composer_service._planner_dialect = dialect
    llm = _raw_call_llm(name=name, raw_arguments=raw)
    turn = await _run_schema_turn(fake_composer_service, result_session_id, llm)
    body: dict[str, object] = {
        "success": False,
        "error_code": "wire_not_object",
        "error": f"Tool '{name}' arguments must be a JSON object, got {kind}.",
    }
    _check_refusal(fake_composer_service, result_session_id, turn, llm, body, ToolArgumentErrorCategory.WIRE_NOT_OBJECT)
