"""S-gate rejections carry a closed repair signal on the compose loop (S1 T9).

The closed-root S gate (``tools/_dispatch.py``) builds one
:class:`SchemaViolation` per jsonschema error and carries them on the raised
:class:`ToolArgumentError` on every path. Only the compose loop renders them:
``arg_error_payload`` emits them as ``validation_errors`` (loc + closed code +
fixed message), the same shape the pydantic canonicaliser emits. A loc names
only schema-declared properties (or the generic ``field``/``item``/``index``
tokens), so the model-authored key of an ``additionalProperties`` failure is
never echoed (plan C10). MCP text and the planner's discovery
``argument_error`` body stay byte-equal to the base (D19, ruling 9).

Plan: ``docs/plans/2026-09-23-composer-strict-tool-contracts-s1.md`` T9.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, cast, get_type_hints
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from jsonschema import Draft202012Validator

from elspeth.composer_mcp.server import create_server
from elspeth.contracts.composer_audit import (
    CanonicalValidationCode,
    CanonicalValidationDiagnostic,
    ComposerToolInvocation,
    ComposerToolStatus,
    ToolArgumentErrorCategory,
)
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.literal_values import literal_values
from elspeth.contracts.prompt_guard import PromptGuardContentPart, PromptGuardToolArgumentParts
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointVerdict
from elspeth.web.composer.advisor_decision import AdvisorBlockCause, AdvisorGateBlocked
from elspeth.web.composer.audit import VALIDATION_ERROR_MESSAGES, canonicalize_schema_violations
from elspeth.web.composer.protocol import SchemaViolation, SchemaViolationCode, ToolArgumentError
from elspeth.web.composer.provider_discovery_response import argument_error_response
from elspeth.web.composer.service import ComposeLoopTestResult, ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tool_error_payloads import arg_error_payload
from elspeth.web.composer.tools._dispatch import require_arguments_conform_to_schema, require_schema_valid_arguments
from elspeth.web.composer.turn_effects import AdvisorPublicationReview
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.sessions.protocol import CompositionStateData

from .conftest import (
    _fake_llm_response,
    _FakeChoice,
    _FakeComposeLLM,
    _FakeFunction,
    _FakeLLMResponse,
    _FakeMessage,
    _FakeToolCall,
)


@pytest.mark.parametrize("draft", ["", "LEGITIMATE_DOCUMENT_TEXT " * 400])
def test_review_draft_bounds_have_owned_safe_recovery(draft):
    with pytest.raises(ToolArgumentError) as caught:
        require_schema_valid_arguments(
            "request_interpretation_review",
            {
                "affected_node_id": "review_node",
                "kind": "pipeline_decision",
                "user_term": "drop_raw_html_fields",
                "llm_draft": draft,
            },
        )
    payload = arg_error_payload(caught.value, "request_interpretation_review")
    assert "1 to 8192" in payload["repair_instruction"]
    assert "Omit llm_draft to use the exact staged draft" in payload["repair_instruction"]
    assert "nonempty review draft within these bounds" in payload["repair_instruction"]
    assert "shorter" not in payload["repair_instruction"]
    assert "LEGITIMATE_DOCUMENT_TEXT" not in json.dumps(payload)


def test_other_review_field_bounds_do_not_suggest_draft_omission():
    with pytest.raises(ToolArgumentError) as caught:
        require_schema_valid_arguments(
            "request_interpretation_review",
            {
                "affected_node_id": "review_node",
                "kind": "pipeline_decision",
                "user_term": "x" * 8193,
            },
        )
    assert "repair_instruction" not in arg_error_payload(caught.value, "request_interpretation_review")


def test_review_repair_payload_retains_arbitrary_text_privacy():
    error = ToolArgumentError(argument="llm_draft", expected="PRIVATE_EXPECTATION", actual_type="PRIVATE_ARGUMENT")
    error.__cause__ = ValueError("PRIVATE_DOCUMENT_CAUSE")
    encoded = json.dumps(arg_error_payload(error, "request_interpretation_review"))
    assert "PRIVATE_" not in encoded
    assert "repair_instruction" not in encoded


_KEY_CANARY = "stray_key_canary_sk_live_9Zx4"

_MSG_BOUNDS = "Value is outside allowed bounds"
_MSG_UNEXPECTED = "Unexpected value"
_MSG_MISSING = "Required value is missing"
_MSG_TYPE = "Value has invalid type"
_MSG_CHOICE = "Value is not an allowed choice"
_MSG_INVALID = "Validation failed"


class _RecordingComposeLLM(_FakeComposeLLM):
    """Fake compose LLM that keeps every tool-role message it is sent."""

    def __init__(self, responses: tuple[_FakeLLMResponse, ...]) -> None:
        super().__init__(responses)
        self.tool_messages: list[dict[str, Any]] = []

    async def __call__(
        self,
        _messages: Any,
        _tools: Any,
        *,
        provider_custody: object | None = None,
        credential_state: object | None = None,
        prompt_guard_trusted_message_indexes: frozenset[int] = frozenset(),
        prompt_guard_content_parts: tuple[tuple[PromptGuardContentPart, ...] | None, ...] | None = None,
        prompt_guard_tool_argument_parts: tuple[tuple[PromptGuardToolArgumentParts, ...] | None, ...] | None = None,
    ) -> Any:
        for message in _messages:
            if type(message) is dict and message["role"] == "tool":
                self.tool_messages.append(dict(message))
        return await super().__call__(_messages, _tools)


def _raw_call_llm(*, name: str, raw_arguments: str) -> _RecordingComposeLLM:
    first = _FakeLLMResponse(
        choices=[
            _FakeChoice(
                message=_FakeMessage(
                    content=None,
                    tool_calls=[_FakeToolCall(id="call_repair", function=_FakeFunction(name=name, arguments=raw_arguments))],
                )
            )
        ]
    )
    return _RecordingComposeLLM((first, _fake_llm_response(content="Done.")))


async def _run_schema_turn(
    service: ComposerServiceImpl,
    session_id: str,
    llm: _RecordingComposeLLM,
    *,
    current_state_id: str | None = None,
) -> ComposeLoopTestResult:
    """Isolate the advisor dependency while preserving real END withholding."""
    checkpoint = AsyncMock(
        spec=service._advisor_checkpoint._run_advisor_checkpoint,
        return_value=AdvisorCheckpointVerdict(
            ok=False,
            blocking=False,
            findings_text="Advisor unavailable in this schema-dispatch unit fixture.",
            failure_class="unavailable",
            retryable=False,
        ),
    )
    with patch.object(service._advisor_checkpoint, "_run_advisor_checkpoint", new=checkpoint):
        result = await service._run_one_turn_for_test(llm=llm, session_id=session_id, current_state_id=current_state_id)
    checkpoint.assert_awaited_once()
    call = checkpoint.await_args
    assert call is not None
    assert call.kwargs["phase"] == "end"
    assert call.kwargs["user_message"] == "one-turn compose-loop test driver"
    assert type(call.kwargs["publication_review"]) is AdvisorPublicationReview
    assert type(result.advisor_gate_decision) is AdvisorGateBlocked
    assert result.advisor_gate_decision.fact.cause is AdvisorBlockCause.UNAVAILABLE
    assert result.raw_assistant_content != "Done."
    return result


async def _compose_arg_error(
    service: ComposerServiceImpl, session_id: str, *, name: str, arguments: object, current_state_id: str | None = None
) -> tuple[dict[str, Any], str, ComposerToolInvocation]:
    """Run one compose-loop turn with one bad call and return both wire outputs and the invocation."""
    llm = _raw_call_llm(name=name, raw_arguments=json.dumps(arguments))
    result = await _run_schema_turn(service, session_id, llm, current_state_id=current_state_id)
    assert len(result.tool_invocations) == 1
    invocation: ComposerToolInvocation = result.tool_invocations[0]
    assert invocation.status is ComposerToolStatus.ARG_ERROR
    assert invocation.error_class == "ToolArgumentError"
    assert invocation.result_canonical is not None
    audited = cast(dict[str, Any], json.loads(invocation.result_canonical))
    sent = [message for message in llm.tool_messages if message["tool_call_id"] == "call_repair"]
    assert len(sent) == 1
    content = sent[0]["content"]
    assert type(content) is str
    # The model reads exactly what the audit row records.
    assert json.loads(content) == audited
    return audited, content, invocation


# ---------------------------------------------------------------------------
# Compose loop: an ordinary tool through tool_batch's arg_error_payload.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_out_of_bounds_limit_names_the_declared_field(fake_composer_service: ComposerServiceImpl, result_session_id: str) -> None:
    """RED premise (measured, ``t9-baseline-texts.log``): today the payload is the error text alone."""
    audited, _, _ = await _compose_arg_error(fake_composer_service, result_session_id, name="list_models", arguments={"limit": 0})

    assert audited["validation_errors"] == [{"loc": ["limit"], "msg": _MSG_BOUNDS, "type": "out_of_bounds"}]
    assert "repair_instruction" not in audited
    # The existing error text is unchanged; the signal is additive.
    assert audited["error"] == (
        "Tool 'list_models' failed: 'tool arguments' must be an object conforming to the declared argument schema, got invalid_schema"
    )


@pytest.mark.asyncio
async def test_extra_key_is_unexpected_at_its_parent_and_never_echoed(
    fake_composer_service: ComposerServiceImpl, result_session_id: str
) -> None:
    audited, content, _ = await _compose_arg_error(
        fake_composer_service, result_session_id, name="list_models", arguments={"limit": 5, _KEY_CANARY: 1}
    )

    assert audited["validation_errors"] == [{"loc": [], "msg": _MSG_UNEXPECTED, "type": "unexpected"}]
    assert _KEY_CANARY not in content
    assert "stray_key_canary" not in json.dumps(audited)


@pytest.mark.asyncio
@pytest.mark.parametrize("unexpected_key", ["x", _KEY_CANARY])
async def test_zero_argument_tool_rejection_tells_planner_to_send_empty_object(
    fake_composer_service: ComposerServiceImpl, result_session_id: str, unexpected_key: str
) -> None:
    audited, content, _ = await _compose_arg_error(
        fake_composer_service, result_session_id, name="preview_pipeline", arguments={unexpected_key: 1}
    )

    assert audited["validation_errors"] == [{"loc": [], "msg": _MSG_UNEXPECTED, "type": "unexpected"}]
    assert audited["repair_instruction"] == "This tool takes no arguments. Call it with {}."
    assert json.dumps(unexpected_key) not in content


@pytest.mark.asyncio
async def test_root_extra_property_repair_names_only_declared_properties(
    fake_composer_service: ComposerServiceImpl, result_session_id: str
) -> None:
    audited, content, invocation = await _compose_arg_error(
        fake_composer_service, result_session_id, name="list_models", arguments={"limit": 5, _KEY_CANARY: "rejected-schema-value"}
    )

    assert audited["repair_instruction"] == "Remove unsupported root properties. Allowed properties: limit, provider."
    # The release writes repair guidance last to the model and sorts keys for audit.
    assert content == (
        """{"error": "Tool 'list_models' failed: 'tool arguments' must be an object conforming to the declared argument schema, """
        """got invalid_schema", "validation_errors": [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}], """
        """"repair_instruction": "Remove unsupported root properties. Allowed properties: limit, provider."}"""
    )
    assert invocation.result_canonical == (
        """{"error":"Tool 'list_models' failed: 'tool arguments' must be an object conforming to the declared argument schema, """
        """got invalid_schema","repair_instruction":"Remove unsupported root properties. Allowed properties: limit, provider.","""
        """"validation_errors":[{"loc":[],"msg":"Unexpected value","type":"unexpected"}]}"""
    )
    assert invocation.result_hash == "8a114c148d85418879cdeeccdf5ba4840aa6c982d1164649addb714f2adc481c"
    assert invocation.error_category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    assert invocation.version_after is None
    for rejected in (_KEY_CANARY, "rejected-schema-value"):
        assert rejected not in content
        assert rejected not in invocation.result_canonical


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"_elspeth_no_arguments": False},
        {"_elspeth_no_arguments": "true"},
        {"_elspeth_no_arguments": True, _KEY_CANARY: 1},
        {_KEY_CANARY: 1},
    ],
    ids=["missing", "false", "string", "extra", "unknown"],
)
async def test_strict_zero_argument_rejection_names_wire_marker(
    fake_composer_service: ComposerServiceImpl, result_session_id: str, arguments: dict[str, Any]
) -> None:
    fake_composer_service._planner_dialect = ToolContractDialect.OPENAI_STRICT
    audited, content, _ = await _compose_arg_error(fake_composer_service, result_session_id, name="preview_pipeline", arguments=arguments)

    assert audited["error"] == (
        "Tool 'preview_pipeline' takes no semantic arguments. Call it with {\"_elspeth_no_arguments\": true} exactly."
    )
    assert "{}" not in content
    assert "set_pipeline" not in content
    assert _KEY_CANARY not in content


@pytest.mark.asyncio
async def test_strict_marker_rejection_allows_repaired_tool_call_with_composition_budget_one(
    fake_composer_service: ComposerServiceImpl, result_session_id: str
) -> None:
    fake_composer_service._planner_dialect = ToolContractDialect.OPENAI_STRICT
    fake_composer_service._max_composition_turns = 1
    fake_composer_service._max_discovery_turns = 3
    llm = _RecordingComposeLLM(
        (
            _fake_llm_response(tool_calls=({"id": "bad", "name": "preview_pipeline", "arguments": {}},)),
            _fake_llm_response(tool_calls=({"id": "repaired", "name": "preview_pipeline", "arguments": {"_elspeth_no_arguments": True}},)),
            _fake_llm_response(content="Done."),
        )
    )

    result = await _run_schema_turn(fake_composer_service, result_session_id, llm)

    assert [(call.tool_call_id, call.status) for call in result.tool_invocations] == [
        ("bad", ComposerToolStatus.ARG_ERROR),
        ("repaired", ComposerToolStatus.SUCCESS),
    ]


# A nested ``required`` failure cannot reach the S gate through the compose
# loop (measured, t9-red2.log): ``splice_transform.node.*`` is stopped first
# by the required-paths pre-check (MISSING_REQUIRED_PATH), and set_pipeline's
# ``sources.<name>.*`` by the set_pipeline candidate's pydantic model, whose
# own canonicaliser renders it. So the next two tests drive the gate directly
# and render through the same ``arg_error_payload`` the loop calls.


def _rendered(tool_name: str, arguments: dict[str, Any]) -> str:
    with pytest.raises(ToolArgumentError) as caught:
        require_schema_valid_arguments(tool_name, arguments)
    assert caught.value.__cause__ is None  # the S gate itself, not a pydantic wrap
    return json.dumps(arg_error_payload(caught.value, tool_name))


def test_missing_nested_required_names_the_declared_property() -> None:
    arguments = {"predecessor_id": "source", "successor_id": "sink", "node": {"plugin": "passthrough", "options": {}}}

    assert json.loads(_rendered("splice_transform", arguments))["validation_errors"] == [
        {"loc": ["node", "id"], "msg": _MSG_MISSING, "type": "missing"}
    ]


def test_nested_extra_property_does_not_receive_root_repair_guidance() -> None:
    arguments = {
        "predecessor_id": "source",
        "successor_id": "sink",
        "node": {"id": "map", "plugin": "passthrough", "options": {}, _KEY_CANARY: 1},
    }
    rendered = _rendered("splice_transform", arguments)
    payload = json.loads(rendered)

    assert payload["validation_errors"] == [{"loc": ["node"], "msg": _MSG_UNEXPECTED, "type": "unexpected"}]
    assert "repair_instruction" not in payload
    assert _KEY_CANARY not in rendered


@pytest.mark.parametrize(
    "source_key",
    [
        pytest.param("my key!", id="non-identifier"),
        # ``plugin`` is a declared name one level down, not at ``sources``,
        # whose members are model-named: it is still generic there.
        pytest.param("plugin", id="undeclared-identifier"),
    ],
)
def test_undeclared_path_segment_becomes_generic(source_key: str) -> None:
    rendered = _rendered("set_pipeline", {"sources": {source_key: {}}, "nodes": [], "edges": [], "outputs": []})

    assert json.loads(rendered)["validation_errors"] == [
        {"loc": ["sources", "item", "plugin"], "msg": _MSG_MISSING, "type": "missing"},
        {"loc": ["sources", "item", "on_success"], "msg": _MSG_MISSING, "type": "missing"},
        {"loc": ["sources", "item", "on_validation_failure"], "msg": _MSG_MISSING, "type": "missing"},
    ]
    if source_key == "my key!":
        assert source_key not in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [8, 9])
async def test_diagnostic_cap_preserves_eight_violations_and_truncates_nine(
    fake_composer_service: ComposerServiceImpl, result_session_id: str, count: int
) -> None:
    canary = "rejected-blob-id-value"
    arguments = {"blob_ids": [{"value": canary}] * count, "on_success": "rows"}

    audited, content, invocation = await _compose_arg_error(
        fake_composer_service, result_session_id, name="set_source_from_blobs", arguments=arguments
    )

    release_error = (
        "Tool 'set_source_from_blobs' failed: 'tool arguments' must be an object conforming to the declared argument schema. "
        "Match the tool's declared JSON types. Supply object and array fields as actual JSON objects and arrays, not strings "
        "containing JSON., got invalid_schema"
    )
    if count == 8:
        assert audited["validation_errors"] == [{"loc": ["blob_ids", "index"], "msg": _MSG_TYPE, "type": "invalid_type"}] * 8
        feedback_diagnostics = ", ".join(['{"loc": ["blob_ids", "index"], "msg": "Value has invalid type", "type": "invalid_type"}'] * 8)
        audit_diagnostics = ",".join(['{"loc":["blob_ids","index"],"msg":"Value has invalid type","type":"invalid_type"}'] * 8)
        result_hash = "103c16e51e0fd4ecc578d69464daac61271e31aadf4244cc5fc492293c7c44c5"
    else:
        assert audited["validation_errors"] == [{"loc": [], "msg": "Validation produced more than 8 errors", "type": "truncated"}]
        feedback_diagnostics = '{"loc": [], "msg": "Validation produced more than 8 errors", "type": "truncated"}'
        audit_diagnostics = '{"loc":[],"msg":"Validation produced more than 8 errors","type":"truncated"}'
        result_hash = "e61a61a762326f59d21b4b8726f326368dc7f74144854ee997443f811e97516c"
    assert content == f'{{"error": "{release_error}", "validation_errors": [{feedback_diagnostics}]}}'
    assert invocation.result_canonical == f'{{"error":"{release_error}","validation_errors":[{audit_diagnostics}]}}'
    assert invocation.result_hash == result_hash
    assert invocation.error_category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    assert invocation.version_after is None
    assert canary not in invocation.result_canonical
    assert canary not in content


# ---------------------------------------------------------------------------
# Compose loop: the session-aware carve-out through service.py's
# arg_error_payload site. (The advisor carve-out renders its own fixed
# AdvisorArgumentRejection text, not arg_error_payload, so it is unchanged.)
# ---------------------------------------------------------------------------


async def _seed_state(service: ComposerServiceImpl, session_id: str) -> str:
    sessions = service._sessions_service
    assert sessions is not None
    state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1).to_dict()
    record = await sessions.save_composition_state(
        UUID(session_id),
        CompositionStateData(nodes=state["nodes"], sources=state["sources"], metadata_=state["metadata"], is_valid=True),
        provenance="tool_call",
    )
    return str(record.id)


@pytest.mark.asyncio
async def test_interpretation_review_extra_key_is_unexpected_and_not_echoed(
    fake_composer_service: ComposerServiceImpl, result_session_id: str
) -> None:
    state_id = await _seed_state(fake_composer_service, result_session_id)
    arguments = {"affected_node_id": "n1", "kind": "vague_term", "user_term": "term", _KEY_CANARY: True}

    audited, content, _ = await _compose_arg_error(
        fake_composer_service, result_session_id, name="request_interpretation_review", arguments=arguments, current_state_id=state_id
    )

    assert audited["validation_errors"] == [{"loc": [], "msg": _MSG_UNEXPECTED, "type": "unexpected"}]
    assert _KEY_CANARY not in content


@pytest.mark.asyncio
async def test_session_tool_argument_error_without_diagnostics_preserves_parent_outputs(
    fake_composer_service: ComposerServiceImpl, result_session_id: str
) -> None:
    """A review request on a fresh session produces a plain ARG_ERROR."""
    arguments = {"affected_node_id": "n1", "kind": "vague_term", "user_term": "private-review-term"}
    audited, content, invocation = await _compose_arg_error(
        fake_composer_service, result_session_id, name="request_interpretation_review", arguments=arguments
    )

    assert set(audited) == {"error"}
    release_error = (
        "Tool 'request_interpretation_review' failed: 'composition_state_id' must be a persisted composition state; "
        "call set_pipeline or another state-staging tool successfully, wait for its tool result, "
        "then call request_interpretation_review, got missing current_state_id"
    )
    assert content == f'{{"error": "{release_error}"}}'
    assert invocation.result_canonical == f'{{"error":"{release_error}"}}'
    assert invocation.result_hash == "30a86007825771a4d369e8f2a3d0f6000f513311939256206997acaa1f62dc2e"
    assert invocation.error_category is ToolArgumentErrorCategory.SEMANTIC_RULE
    assert invocation.version_after is None
    assert "private-review-term" not in content
    assert "private-review-term" not in invocation.result_canonical


# ---------------------------------------------------------------------------
# The gate itself: code mapping, loc walk and truncation input.
# ---------------------------------------------------------------------------


def _gate_violations(tool_name: str, arguments: dict[str, Any]) -> tuple[SchemaViolation, ...]:
    with pytest.raises(ToolArgumentError) as caught:
        require_schema_valid_arguments(tool_name, arguments)
    return caught.value.schema_violations


@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected"),
    [
        pytest.param("list_models", {"limit": "5"}, (("limit",), SchemaViolationCode.INVALID_TYPE), id="type"),
        pytest.param(
            "request_advisor_hint",
            {"trigger": "nope", "problem_summary": "s", "recent_errors": [], "attempted_actions": []},
            (("trigger",), SchemaViolationCode.INVALID_CHOICE),
            id="enum",
        ),
        pytest.param("clear_source", {"source_name": ""}, (("source_name",), SchemaViolationCode.OUT_OF_BOUNDS), id="minLength"),
        pytest.param(
            "splice_transform",
            {"predecessor_id": "source", "successor_id": "sink", "node": {"id": "fork", "plugin": "passthrough", "options": {}}},
            (("node", "id"), SchemaViolationCode.INVALID),
            id="not",
        ),
        pytest.param(
            "request_advisor_hint",
            {"trigger": "proactive_security_safety", "problem_summary": "s", "recent_errors": [7], "attempted_actions": []},
            (("recent_errors", "index"), SchemaViolationCode.INVALID_TYPE),
            id="array-index",
        ),
    ],
)
def test_validator_keyword_maps_to_a_closed_code(
    tool_name: str, arguments: dict[str, Any], expected: tuple[tuple[str, ...], SchemaViolationCode]
) -> None:
    loc, code = expected
    assert _gate_violations(tool_name, arguments) == (SchemaViolation(loc=loc, code=code),)


def test_gate_keeps_every_error_for_the_renderer_to_truncate() -> None:
    violations = _gate_violations(
        "request_advisor_hint",
        {"trigger": "proactive_security_safety", "problem_summary": "s", "recent_errors": list(range(9)), "attempted_actions": []},
    )
    # One maxItems bound plus one type fault per item: ten, one per jsonschema error.
    assert violations == (
        SchemaViolation(loc=("recent_errors",), code=SchemaViolationCode.OUT_OF_BOUNDS),
        *(SchemaViolation(loc=("recent_errors", "index"), code=SchemaViolationCode.INVALID_TYPE) for _ in range(9)),
    )


def test_caller_owned_schema_is_walked_the_same_way() -> None:
    """MCP session tools admit through a caller-owned schema; the exception carries violations there too.

    A root-level model-named key is ``field``; the loc is capped at four segments.
    """
    schema = {
        "type": "object",
        "properties": {
            "a": {
                "type": "object",
                "properties": {
                    "b": {
                        "type": "object",
                        "properties": {
                            "c": {"type": "object", "properties": {"d": {"type": "object", "properties": {"e": {"type": "integer"}}}}}
                        },
                    }
                },
            }
        },
        "additionalProperties": {"type": "integer"},
    }
    validator = Draft202012Validator(schema)
    with pytest.raises(ToolArgumentError) as caught:
        require_arguments_conform_to_schema("synthetic_tool", validator, {"a": {"b": {"c": {"d": {"e": "x"}}}}, "model named": "x"})

    assert caught.value.schema_violations == (
        SchemaViolation(loc=("a", "b", "c", "d"), code=SchemaViolationCode.INVALID_TYPE),
        SchemaViolation(loc=("field",), code=SchemaViolationCode.INVALID_TYPE),
    )


# ---------------------------------------------------------------------------
# The carrier: ToolArgumentError.schema_violations is closed and frozen.
# ---------------------------------------------------------------------------


def _carrier(violations: tuple[SchemaViolation, ...] = ()) -> ToolArgumentError:
    return ToolArgumentError(argument="limit", expected="a valid value", actual_type="int", schema_violations=violations)


def test_violations_default_to_none_and_render_nothing() -> None:
    exc = ToolArgumentError(argument="limit", expected="a valid value", actual_type="int")
    assert exc.schema_violations == ()
    assert "validation_errors" not in arg_error_payload(exc, "list_models")


def test_violations_are_frozen_after_construction() -> None:
    exc = _carrier((SchemaViolation(loc=("limit",), code=SchemaViolationCode.OUT_OF_BOUNDS),))
    with pytest.raises(AttributeError, match="frozen after construction"):
        exc.schema_violations = ()
    with pytest.raises(AttributeError, match="frozen after construction"):
        exc._safe_schema_violations = ()


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param([SchemaViolation(loc=("limit",), code=SchemaViolationCode.OUT_OF_BOUNDS)], id="list-not-tuple"),
        pytest.param(({"loc": ["limit"], "type": "out_of_bounds"},), id="dict-item"),
    ],
)
def test_carrier_rejects_anything_but_a_tuple_of_owned_violations(bad: object) -> None:
    with pytest.raises(ValueError, match="schema_violations"):
        ToolArgumentError(argument="limit", expected="a valid value", actual_type="int", schema_violations=cast(Any, bad))


@pytest.mark.parametrize(
    ("loc", "code"),
    [
        pytest.param(["limit"], SchemaViolationCode.OUT_OF_BOUNDS, id="list-loc"),
        pytest.param(("a", "b", "c", "d", "e"), SchemaViolationCode.OUT_OF_BOUNDS, id="too-deep"),
        pytest.param(("",), SchemaViolationCode.OUT_OF_BOUNDS, id="empty-segment"),
        pytest.param((7,), SchemaViolationCode.OUT_OF_BOUNDS, id="int-segment"),
        pytest.param(("limit",), "out_of_bounds", id="str-code"),
        pytest.param(("limit",), "truncated", id="truncated-is-not-a-violation"),
    ],
)
def test_violation_is_closed_at_construction(loc: object, code: object) -> None:
    with pytest.raises(ValueError, match="SchemaViolation"):
        SchemaViolation(loc=cast(Any, loc), code=cast(Any, code))


@pytest.mark.parametrize("replacement", ("VIOLATION_CANARY_sk_live_3Rt8", ("VIOLATION_CANARY_sk_live_3Rt8",), 7))
def test_corrupt_private_violations_fall_back_to_nothing(replacement: object) -> None:
    exc = _carrier((SchemaViolation(loc=("limit",), code=SchemaViolationCode.OUT_OF_BOUNDS),))
    BaseException.__setattr__(exc, "_safe_schema_violations", replacement)
    BaseException.__setattr__(exc, "schema_violations", ("VIOLATION_CANARY_sk_live_3Rt8",))

    assert exc.schema_violations == ()
    payload = arg_error_payload(exc, "list_models")
    assert "validation_errors" not in payload
    assert "VIOLATION_CANARY" not in json.dumps(payload)


def test_a_missing_private_violations_slot_is_a_framework_bug() -> None:
    """The constructor always binds the slot; only reflection can remove it."""
    exc = _carrier((SchemaViolation(loc=("limit",), code=SchemaViolationCode.OUT_OF_BOUNDS),))
    BaseException.__delattr__(exc, "_safe_schema_violations")
    with pytest.raises(FrameworkBugError, match="schema violations are missing"):
        _ = exc.schema_violations


def test_a_pydantic_cause_still_takes_precedence() -> None:
    """The existing pydantic canonicaliser path is unchanged: a cause wins over carried violations."""
    from pydantic import BaseModel, ConfigDict
    from pydantic import ValidationError as PydanticValidationError

    class _Probe(BaseModel):
        model_config = ConfigDict(strict=True)
        count: int

    try:
        _Probe.model_validate({"count": "x"})
    except PydanticValidationError as cause:
        exc = _carrier((SchemaViolation(loc=("limit",), code=SchemaViolationCode.OUT_OF_BOUNDS),))
        exc.__cause__ = cause
    payload = arg_error_payload(exc, "list_models")
    assert payload["validation_errors"] == [{"loc": ["count"], "msg": _MSG_TYPE, "type": "invalid_type"}]


def test_every_violation_code_has_a_fixed_message_shared_with_the_canonicaliser() -> None:
    # Value errors belong to the model validator. Truncation describes the rendered batch.
    assert {code.value for code in SchemaViolationCode} == set(literal_values(CanonicalValidationCode)) - {"invalid_value", "truncated"}
    assert VALIDATION_ERROR_MESSAGES["out_of_bounds"] == _MSG_BOUNDS
    assert VALIDATION_ERROR_MESSAGES["unexpected"] == _MSG_UNEXPECTED
    assert VALIDATION_ERROR_MESSAGES["missing"] == _MSG_MISSING
    assert VALIDATION_ERROR_MESSAGES["invalid_type"] == _MSG_TYPE
    assert VALIDATION_ERROR_MESSAGES["invalid_choice"] == _MSG_CHOICE
    assert VALIDATION_ERROR_MESSAGES["invalid"] == _MSG_INVALID


def test_canonical_validation_code_annotation_and_message_table_cover_the_same_closed_domain() -> None:
    assert get_type_hints(CanonicalValidationDiagnostic) == {
        "loc": list[str],
        "msg": str,
        "type": CanonicalValidationCode,
    }
    assert set(VALIDATION_ERROR_MESSAGES) == set(literal_values(CanonicalValidationCode))


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (SchemaViolationCode.MISSING, _MSG_MISSING),
        (SchemaViolationCode.UNEXPECTED, _MSG_UNEXPECTED),
        (SchemaViolationCode.INVALID_CHOICE, _MSG_CHOICE),
        (SchemaViolationCode.INVALID_TYPE, _MSG_TYPE),
        (SchemaViolationCode.OUT_OF_BOUNDS, _MSG_BOUNDS),
        (SchemaViolationCode.INVALID, _MSG_INVALID),
    ],
)
def test_schema_diagnostic_renders_owned_code(code: SchemaViolationCode, message: str) -> None:
    diagnostics = canonicalize_schema_violations((SchemaViolation(loc=("name",), code=code),))
    assert diagnostics is not None
    assert diagnostics == [{"loc": ["name"], "msg": message, "type": code.value}]
    diagnostic = diagnostics[0]
    assert list(diagnostic) == ["loc", "msg", "type"]
    assert type(diagnostic["type"]) is str


def test_schema_diagnostics_return_none_for_no_violations() -> None:
    assert canonicalize_schema_violations(()) is None


def test_schema_diagnostics_remain_independent_at_the_cap() -> None:
    violation = SchemaViolation(loc=("name",), code=SchemaViolationCode.INVALID_TYPE)
    diagnostics = canonicalize_schema_violations((violation,) * 8)
    assert diagnostics is not None
    expected = {"loc": ["name"], "msg": _MSG_TYPE, "type": "invalid_type"}
    assert diagnostics == [expected] * 8
    assert diagnostics[0] is not diagnostics[1]
    diagnostics[0]["loc"].clear()
    assert diagnostics[1:] == [expected] * 7
    assert violation.loc == ("name",)


def test_schema_diagnostics_truncate_nine_violations() -> None:
    violation = SchemaViolation(loc=("name",), code=SchemaViolationCode.INVALID_TYPE)
    assert canonicalize_schema_violations((violation,) * 9) == [
        {"loc": [], "msg": "Validation produced more than 8 errors", "type": "truncated"},
    ]


# ---------------------------------------------------------------------------
# Unchanged surfaces (characterization; D19, ruling 9). Literals measured on
# the base in ``t9-baseline-texts.log``.
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.invocations: list[ComposerToolInvocation] = []

    def record(self, invocation: ComposerToolInvocation) -> None:
        self.invocations.append(invocation)

    def resolve_session(self, session_id: str) -> None:
        return


async def _mcp_error_text(name: str, arguments: dict[str, Any]) -> str:
    from mcp.types import CallToolRequest, CallToolRequestParams

    with tempfile.TemporaryDirectory() as td:
        server = create_server(
            create_catalog_service(), Path(td), recorder=_Recorder(), runtime_preflight=None, runtime_preflight_settings_hash=None
        )
        request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
        response = await server.request_handlers[CallToolRequest](request)
    assert response.root.isError is True
    text = response.root.content[0].text
    assert type(text) is str
    return text


_MCP_TYPE_TEXT = (
    "Tool error: 'tool arguments' must be an object conforming to the declared argument schema. Match the tool's declared "
    "JSON types. Supply object and array fields as actual JSON objects and arrays, not strings containing JSON., got invalid_schema"
)
_MCP_PLAIN_TEXT = "Tool error: 'tool arguments' must be an object conforming to the declared argument schema, got invalid_schema"


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        pytest.param("new_session", {"name": 123}, _MCP_TYPE_TEXT, id="session-tool-type"),
        pytest.param("new_session", {"name": "x", _KEY_CANARY: 1}, _MCP_PLAIN_TEXT, id="session-tool-extra-key"),
        pytest.param("list_models", {"limit": 0}, _MCP_PLAIN_TEXT, id="composer-tool-bound"),
    ],
)
@pytest.mark.asyncio
async def test_mcp_error_text_is_unchanged(name: str, arguments: dict[str, Any], expected: str) -> None:
    """Characterization: MCP builds its own text and does not render violations."""
    assert await _mcp_error_text(name, arguments) == expected


def test_planner_discovery_argument_error_preserves_closed_schema_facts() -> None:
    """Discovery preserves bounded schema facts without the raw input or message."""
    with pytest.raises(ToolArgumentError) as caught:
        require_schema_valid_arguments("list_models", {"limit": 0})
    assert caught.value.schema_violations  # the exception does carry them
    assert json.dumps(argument_error_response(caught.value).to_wire()) == (
        '{"argument_error": {"component": "tool arguments", "severity": "high", '
        '"error_code": "SCHEMA_VALIDATION", "error_class": "ToolArgumentError", '
        '"error_category": "schema_shape", "validation_errors": [{"loc": ["limit"], '
        '"msg": "Value is outside allowed bounds", "type": "out_of_bounds"}]}}'
    )
