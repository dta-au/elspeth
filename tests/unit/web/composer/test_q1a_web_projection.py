"""Exercise the Web argument boundary through the next provider request."""

from __future__ import annotations

import ast
import json
import sys
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import update

from elspeth.contracts.composer_audit import (
    ComposerArgErrorPayload,
    ComposerToolInvocation,
    ComposerToolStatus,
    ToolArgumentErrorCategory,
)
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer import tool_batch
from elspeth.web.composer.error_codes import TOOL_ARGUMENT_ERROR_CODES
from elspeth.web.composer.service import ComposeLoopTestResult, ComposerServiceImpl
from elspeth.web.sessions.models import sessions_table
from elspeth.web.sessions.service import SessionServiceImpl
from tests.unit.web.composer._helpers import _persisted_tool_responses
from tests.unit.web.composer.conftest import (
    _fake_llm_response,
    _FakeChoice,
    _FakeFunction,
    _FakeLLMResponse,
    _FakeMessage,
    _FakeToolCall,
)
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
@pytest.mark.parametrize(
    ("raw", "error_class", "message"),
    [
        ("{", "JSONDecodeError", "Invalid JSON in arguments: "),
        (
            '{"PRIVATE": 1, "PRIVATE": 2}',
            "DuplicateJsonObjectNameError",
            "Invalid JSON in arguments: list_sources arguments repeat a member name in one object",
        ),
    ],
)
async def test_web_framing_still_returns_feedback_before_another_provider_call(
    fake_composer_service: ComposerServiceImpl,
    result_session_id: str,
    dialect: ToolContractDialect,
    raw: str,
    error_class: str,
    message: str,
) -> None:
    fake_composer_service._planner_dialect = dialect
    llm = _raw_call_llm(name="list_sources", raw_arguments=raw)
    turn = await _run_schema_turn(fake_composer_service, result_session_id, llm)
    (sent,) = llm.tool_messages
    body = json.loads(sent["content"])
    assert tuple(body) == ("success", "error_code", "error")
    assert body["success"] is False and body["error_code"] == "wire_json_invalid"
    assert body["error"].startswith(message)
    assert len(llm.requests) == 2 and "PRIVATE" not in "".join(llm.requests)
    category = ToolArgumentErrorCategory.WIRE_JSON_INVALID
    _check_refusal(fake_composer_service, result_session_id, turn, llm, body, category, error_class)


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


@dataclass(frozen=True, slots=True)
class _Refusal:
    """One call that an arm of the tool batch refuses. ``arm`` counts the arms in source order."""

    arm: int
    code: str
    calls: tuple[tuple[str, str], ...]
    dialect: ToolContractDialect = ToolContractDialect.NONE


def _advisor_call(trigger: str, *actions: str) -> tuple[str, str]:
    arguments = {"trigger": trigger, "problem_summary": "stuck", "recent_errors": [], "attempted_actions": list(actions)}
    return "request_advisor_hint", json.dumps(arguments)


_REFUSALS = (
    _Refusal(0, "tool_not_offered", (("no_such_tool", "{}"),)),
    _Refusal(1, "model_validation", (_advisor_call("cannot_complete"), ("list_sources", "{}"))),
    _Refusal(2, "wire_json_invalid", (("list_sources", "{"),)),
    _Refusal(2, "wire_json_bounds", (("list_sources", "[" * 2_000 + "0" + "]" * 2_000),)),
    _Refusal(3, "wire_not_object", (("list_sources", "[]"),)),
    _Refusal(3, "argument_canonicalization_failed", (("set_metadata", "9007199254740993"),)),
    _Refusal(4, "invalid_wire_envelope", (("list_sources", "{}"),), ToolContractDialect.OPENAI_STRICT),
    _Refusal(5, "argument_canonicalization_failed", (("set_metadata", '{"patch": {"name": 9007199254740993}}'),)),
    _Refusal(6, "schema_validation", (("set_metadata", "{}"),)),
    _Refusal(7, "prompt_budget", (_advisor_call("proactive_security_safety", *["x" * 2_000] * 8),)),
    _Refusal(8, "invalid_metadata_name", (("set_metadata", '{"patch": {"name": "   "}}'),)),
)


def _raw_calls_response(calls: tuple[tuple[str, str], ...]) -> _FakeLLMResponse:
    tool_calls = [
        _FakeToolCall(id=f"call_{index}", function=_FakeFunction(name=name, arguments=raw)) for index, (name, raw) in enumerate(calls)
    ]
    return _FakeLLMResponse(choices=[_FakeChoice(message=_FakeMessage(content=None, tool_calls=tool_calls))])


def _batch_calls(name: str) -> list[ast.Call]:
    """Every call of ``name`` inside ``run_tool_batch``, in source order."""
    tree = ast.parse(Path(tool_batch.__file__).read_text(encoding="utf-8"))
    (batch,) = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "run_tool_batch"]
    calls = [node for node in ast.walk(batch) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name]
    return sorted(calls, key=lambda call: call.lineno)


def _refusal_lines() -> list[int]:
    return [call.lineno for call in _batch_calls("ToolResultOrigin") if ast.unparse(call.args[1]) == "ToolResultVariant.ARGUMENT_ERROR"]


def test_every_refusal_arm_of_the_tool_batch_has_a_case() -> None:
    lines = _refusal_lines()
    assert {case.arm for case in _REFUSALS} == set(range(len(lines)))
    # The last arm answers a handler's refusal, which dispatch_with_audit has
    # recorded. Every other arm writes its own record, so an arm that records a
    # refusal but labels its message as something else changes this count.
    assert len(_batch_calls("dispatch_with_audit")) == 1
    assert len(_batch_calls("finish_arg_error")) == len(lines) - 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _REFUSALS, ids=lambda case: f"{case.arm}-{case.code}")
async def test_every_refusal_arm_answers_with_failure_and_a_closed_code(
    fake_composer_service: ComposerServiceImpl, result_session_id: str, monkeypatch: pytest.MonkeyPatch, case: _Refusal
) -> None:
    refused_at: list[int] = []

    def origin(tool_name: str, variant: ToolResultVariant) -> ToolResultOrigin:
        if variant is ToolResultVariant.ARGUMENT_ERROR:
            refused_at.append(sys._getframe(1).f_lineno)
        return ToolResultOrigin(tool_name, variant)

    monkeypatch.setattr(tool_batch, "ToolResultOrigin", origin)
    service = fake_composer_service
    service._planner_dialect = case.dialect
    base = await _seed_state(service, result_session_id)
    llm = _RecordingComposeLLM((_raw_calls_response(case.calls), _fake_llm_response(content="Done.")))
    turn = await _run_schema_turn(service, result_session_id, llm, current_state_id=base)

    assert refused_at == [_refusal_lines()[case.arm]] * len(case.calls)
    assert len(turn.tool_invocations) == len(llm.tool_messages) == len(case.calls)
    for invocation, sent in zip(turn.tool_invocations, llm.tool_messages, strict=True):
        body = json.loads(sent["content"])
        assert body["success"] is False
        assert body["error_code"] == case.code and case.code in TOOL_ARGUMENT_ERROR_CODES
        assert type(body["error"]) is str and body["error"].strip()
        assert set(body) <= set(ComposerArgErrorPayload.__annotations__)
        assert invocation.tool_call_id == sent["tool_call_id"]
        assert invocation.status is ComposerToolStatus.ARG_ERROR
        assert invocation.result_canonical == canonical_json(body)
