"""A response the compose loop cannot use is discarded and asked for again, within a bound."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest

from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.web.composer.protocol import ComposerServiceError
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.sessions.routes._helpers import _llm_calls_from_exception
from tests.unit.web.composer.test_compose_loop_persistence import _raw_text_response, _run_one_turn, _tool_batch_response
from tests.unit.web.composer.test_service import (
    _composer_service_with_session,
    _empty_state,
    _make_raw_llm_response,
    _make_settings,
    _mock_catalog,
)

_QUESTION = "Which report should we create?"
_PRIVATE = "value-the-model-sent"


def _raw_call(call_id: object, name: str, arguments: object) -> SimpleNamespace:
    return SimpleNamespace(id=call_id, type="function", function=SimpleNamespace(name=name, arguments=arguments))


_HANDOFF = '{"action": "park", "message": "Stop."}'
_RENAME = '{"patch": {"name": "must-not-apply"}}'
_UNUSABLE = [
    pytest.param(
        [_raw_call("a", "handoff_to_user", _HANDOFF), _raw_call("b", "set_metadata", _RENAME)], "handoff_to_user", id="control-first"
    ),
    pytest.param(
        [_raw_call("b", "set_metadata", _RENAME), _raw_call("a", "handoff_to_user", _HANDOFF)], "handoff_to_user", id="control-last"
    ),
    pytest.param([_raw_call("a", "handoff_to_user", '{"action": "' + _PRIVATE)], "handoff_to_user", id="control-not-json"),
    pytest.param([_raw_call("a", "handoff_to_user", "[" * 5000)], "handoff_to_user", id="control-too-deep"),
    pytest.param([_raw_call("a", "handoff_to_user", '["' + _PRIVATE + '"]')], "handoff_to_user", id="control-not-object"),
    pytest.param(
        [_raw_call("a", "handoff_to_user", '{"action": "' + _PRIVATE + '", "message": "Stop."}')],
        '"loc": ["action"]',
        id="control-wrong-choice",
    ),
    pytest.param(
        [_raw_call("a", "restore_parked_graph", '{"message": "' + _PRIVATE + '"}')],
        '"loc": ["park_id"]',
        id="control-missing-field",
    ),
    pytest.param([_raw_call("a", "handoff_to_user", '{"action": "park", "message": "  "}')], "message", id="control-blank-message"),
    pytest.param([_raw_call("a", "set_metadata", _RENAME), _raw_call("a", "set_metadata", _RENAME)], "duplicate", id="duplicate-id"),
    pytest.param([_raw_call(" ", "set_metadata", _RENAME)], "blank", id="blank-id"),
    pytest.param([_raw_call("x" * 257, "set_metadata", _RENAME)], "oversized", id="oversized-id"),
    pytest.param([_raw_call(7, "set_metadata", _RENAME)], "non-string", id="non-string-id"),
    pytest.param([_raw_call("a", "set_metadata", {"patch": {"name": _PRIVATE}})], "malformed", id="arguments-not-text"),
]


def _raw_response(calls: list[SimpleNamespace]) -> Any:
    response = _make_raw_llm_response(content=None)
    response.choices[0].message.tool_calls = calls
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize(("calls", "reason"), _UNUSABLE)
async def test_unusable_response_is_discarded_and_requested_again(calls: list[SimpleNamespace], reason: str) -> None:
    service, session_id = _composer_service_with_session(_mock_catalog(), _make_settings())
    requests: list[list[dict[str, Any]]] = []
    replies = iter(
        [
            _raw_response(calls),
            _make_raw_llm_response(
                tool_calls=[{"id": "again", "name": "handoff_to_user", "arguments": {"action": "park", "message": _QUESTION}}]
            ),
        ]
    )

    async def provider(messages: Any, **_kwargs: Any) -> Any:
        requests.append(list(messages))
        return next(replies)

    state = _empty_state()
    with (
        patch("litellm.acompletion", side_effect=provider),
        patch.object(service, "_dispatch_tool_batch", side_effect=AssertionError("An unusable response ran a tool")),
    ):
        result = await service.compose("Build the report.", [], state, session_id=session_id)

    assert result.graph_recovery_intent is not None
    assert result.graph_recovery_intent.message == _QUESTION
    assert result.state is state
    assert len(requests) == 2
    notice = requests[1][-1]
    assert notice["role"] == "user"
    assert "none of its tool calls ran" in notice["content"]
    assert reason in notice["content"]
    assert _PRIVATE not in notice["content"]
    assert requests[1][:-1] == requests[0]
    assert [call.status for call in result.llm_calls] == [ComposerLLMCallStatus.MALFORMED_RESPONSE, ComposerLLMCallStatus.SUCCESS]


@pytest.mark.asyncio
async def test_repeated_unusable_responses_end_the_turn_as_a_model_failure() -> None:
    service, session_id = _composer_service_with_session(_mock_catalog(), _make_settings())
    calls = [_raw_call("a", "handoff_to_user", _HANDOFF), _raw_call("b", "set_metadata", _RENAME)]
    with (
        patch("litellm.acompletion", side_effect=lambda **_kwargs: _raw_response(calls)) as provider,
        patch.object(service, "_dispatch_tool_batch", side_effect=AssertionError("An unusable response ran a tool")),
        pytest.raises(ComposerServiceError) as caught,
    ):
        await service.compose("Build the report.", [], _empty_state(), session_id=session_id)
    assert provider.call_count == 3
    assert [call.status for call in _llm_calls_from_exception(caught.value)] == [ComposerLLMCallStatus.MALFORMED_RESPONSE] * 3


@pytest.mark.asyncio
async def test_call_id_already_stored_in_the_session_is_requested_again(
    composer_service_with_real_sessions: ComposerServiceImpl,
    result_session_id: str,
) -> None:
    sessions = composer_service_with_real_sessions._sessions_service
    assert sessions is not None
    await sessions.create_composition_proposal(
        session_id=UUID(result_session_id),
        tool_call_id="call_stored",
        tool_name="set_metadata",
        summary="Earlier proposal.",
        rationale="Owns the ID.",
        affects=("metadata",),
        arguments_json={"patch": {"name": "prior"}},
        arguments_redacted_json={"patch": "<metadata-patch:name>"},
        base_state_id=None,
        actor="test",
    )
    replies = [
        _tool_batch_response(("call_stored", "set_metadata", {"patch": {"name": "reuse"}})),
        _tool_batch_response(("call_new", "get_pipeline_state", {})),
        _raw_text_response("Done."),
    ]
    requests: list[list[dict[str, Any]]] = []

    async def provider(**kwargs: Any) -> Any:
        requests.append(list(kwargs["messages"]))
        return replies.pop(0) if len(replies) > 1 else replies[0]

    with patch("elspeth.web.composer.provider_gateway._litellm_acompletion", new=provider):
        result = await _run_one_turn(composer_service_with_real_sessions, llm=None, session_id=result_session_id)

    assert [outcome.call.id for outcome in result.tool_outcomes] == ["call_new"]
    assert "already persisted in this session" in requests[1][-1]["content"]
