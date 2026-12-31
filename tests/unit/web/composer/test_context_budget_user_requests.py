"""Earlier user requests return as soon as they fit, even between the shed marks."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.composer_llm_audit import ComposerLLMCall
from elspeth.web.composer.audit import BufferingRecorder, llm_call_audit_envelope
from elspeth.web.composer.context_budget import ContextBudgetPolicy, SheddableKind, SheddableSegment, decide_context_budget
from elspeth.web.composer.context_budget_apply import detached_request_wire_bytes
from elspeth.web.composer.context_budget_history import ContextBudgetHistory
from elspeth.web.composer.tools import ToolContext
from tests.unit.web.composer.test_compose_loop_context_budget import (
    _GENEROUS_TOKENS,
    _assert_record_matches_request,
    _assistant,
    _compose,
    _RecordingProvider,
    _service,
    _state_context,
    _tool_turn,
    _user,
)
from tests.unit.web.composer.test_compose_loop_context_budget import _advisor_end_gate_clean as _clean_gate
from tests.unit.web.composer.test_compose_loop_llm_audit import _make_llm_response
from tests.unit.web.composer.test_context_budget import _policy
from tests.unit.web.composer.test_context_budget_history import _audit_row
from tests.unit.web.composer.test_gateway_capacity_rejection import _too_long
from tests.unit.web.composer.test_pipeline_planner import _context_policy, _plan
from tests.unit.web.composer.test_planner_context_budget import (
    _AWKWARD_EVENTS,
    _UNMARKED,
    _context,
    _decline,
    _discovery_then_emit,
    _earlier_call,
    _fit_hatch_request,
    _hatch_message,
    _payload,
    _sent_bytes,
)

_advisor_end_gate_clean = _clean_gate
_RULE = "Never rename the source columns."
_REPLY = "I will preserve their names."
_BUSY = "Inspect the schemas."
_DONE = "I checked them."
_USERS = tuple(SheddableSegment(SheddableKind.USER_REQUEST, f"history:{i}", 100) for i in (0, 2, 4))


@pytest.mark.parametrize(("size", "previous"), [(800, True), (1080, False)])
def test_only_prose_is_left_out_between_marks_or_above_high(size: int, previous: bool) -> None:
    segments = (*_USERS, SheddableSegment(SheddableKind.ASSISTANT_PROSE, "history:1", 100))
    result = decide_context_budget(
        policy=_policy(),
        request_bytes=size,
        segments=segments,
        previously_shed=frozenset(s.key for s in segments) if previous else frozenset(),
    )
    assert result.shed_keys == ("history:1",)


@pytest.mark.parametrize("policy", [_policy(), _policy(cap=1200, max_bytes=1000)], ids=["tokens", "bytes"])
@pytest.mark.parametrize(("size", "expected"), [(1000, ()), (1100, ("history:0",)), (1101, ("history:0", "history:2"))])
def test_keep_the_newest_corrections_up_to_either_limit(policy: ContextBudgetPolicy, size: int, expected: tuple[str, ...]) -> None:
    result = decide_context_budget(policy=policy, request_bytes=size, segments=_USERS, previously_shed=frozenset({"history:4"}))
    assert result.shed_keys == expected


def _stored(calls: Sequence[ComposerLLMCall]) -> ContextBudgetHistory:
    return ContextBudgetHistory.from_records([_audit_row(i, llm_call_audit_envelope(call)["call"]) for i, call in enumerate(calls)])


def _bytes(request: dict[str, Any]) -> int:
    return detached_request_wire_bytes(request["messages"], request["tools"])


async def _measure_loop() -> int:
    service, session = _service(_GENEROUS_TOKENS)
    provider = _RecordingProvider(_make_llm_response(content=_DONE))
    await _compose(service, session, [_user(0, _RULE), _assistant(_REPLY)], provider, message=_BUSY)
    assert _RULE in [m["content"] for m in provider.requests[0]["messages"]]
    return _bytes(provider.requests[0])


@pytest.mark.asyncio
async def test_compose_restores_rule_after_busy_turn(record_property: Any) -> None:
    base = await _measure_loop()
    cap = base * 5 // 4
    service, session = _service(cap)
    provider = _RecordingProvider(_tool_turn("schema"), _make_llm_response(content=_DONE), _make_llm_response(content="OK."))
    result = await _compose(
        service, session, [_user(0, _RULE), _assistant(_REPLY)], provider, message=_BUSY, tool_data={"schema": {"text": "x" * (base // 3)}}
    )
    first, busy = provider.requests
    assert _RULE in [m["content"] for m in first["messages"]]
    assert _RULE not in [m["content"] for m in busy["messages"]]
    assert _state_context(busy["messages"])["conversation_omissions"] == {
        "prior_user_requests_omitted": 1,
        "prior_assistant_messages_omitted": 1,
    }
    history = _stored(result.llm_calls)
    assert history.previously_shed_history == {"history:0", "history:1"}
    small = await _compose(
        service, session, [_user(0, _RULE), _assistant(_REPLY), _user(2, _BUSY), _assistant(_DONE)], provider, budget_history=history
    )
    sent = provider.requests[-1]
    record_property("compose_bytes", _bytes(sent))
    (call,) = small.llm_calls
    _assert_record_matches_request(call, sent)
    budget = call.context_budget
    assert budget is not None and budget.request_wire_bytes == _bytes(sent)
    assert 0.6 * cap < budget.estimated_tokens_before < 0.85 * cap
    assert [m["content"] for m in sent["messages"][2:5]] == [_RULE, _BUSY, _DONE]
    assert budget.shed_history_indices == (1,)
    assert _state_context(sent["messages"])["conversation_omissions"] == {
        "prior_user_requests_omitted": 0,
        "prior_assistant_messages_omitted": 1,
    }


@pytest.mark.asyncio
async def test_planner_restores_rule_after_busy_turn(tmp_path: Path, tool_context: ToolContext, record_property: Any) -> None:
    context = _context(users={0: _RULE}, assistants={1: _REPLY})
    measured, _ = await _decline(tmp_path, tool_context, context)
    cap = _sent_bytes(measured) * 6 // 5
    policy = _context_policy(max_prompt_tokens=cap)
    recorder = BufferingRecorder()
    completion = _discovery_then_emit(tmp_path)
    await _plan(
        tmp_path=tmp_path,
        tool_context=tool_context,
        completion=completion,
        recorder=recorder,
        conversation_context=context,
        context_policy=policy,
        model_overrides={"model_identifier": _UNMARKED, "max_discovery_turns": 5},
    )
    assert _payload(completion.requests[0])["conversation_context"]["prior_user_requests"] == context.to_dict()["prior_user_requests"]
    assert _payload(completion.requests[-1])["conversation_context"] == {
        "prior_user_requests": [],
        "additional_prior_user_requests_omitted": 1,
        "prior_assistant_messages_omitted": 1,
    }
    history = _stored(recorder.llm_calls)
    assert history.previously_shed_history == {"history:0", "history:1"}
    next_context = _context(users={0: _RULE, 2: "Build the requested pipeline."}, assistants={1: _REPLY, 3: _DONE})
    request, call = await _decline(tmp_path, tool_context, next_context, history=history, policy=policy)
    record_property("planner_bytes", _sent_bytes(request))
    budget = call.context_budget
    assert budget is not None and budget.request_wire_bytes == _sent_bytes(request)
    assert 0.6 * cap < budget.estimated_tokens_before < 0.85 * cap
    assert _payload(request)["conversation_context"] == {
        "prior_user_requests": [{"history_index": 0, "content": _RULE}, {"history_index": 2, "content": "Build the requested pipeline."}],
        "additional_prior_user_requests_omitted": 0,
        "prior_assistant_messages": [{"history_index": 3, "content": _DONE}],
        "prior_assistant_messages_omitted": 1,
    }
    assert budget.shed_history_indices == (1,)


@pytest.mark.asyncio
async def test_release_on_first_call_survives_crossing_low_on_second() -> None:
    base = await _measure_loop()
    tight, prior_session = _service(base - 1000)
    prior = await _compose(
        tight, prior_session, [_user(0, _RULE), _assistant(_REPLY)], _RecordingProvider(_make_llm_response(content=_DONE))
    )
    history = _stored(prior.llm_calls)
    assert "history:1" in history.previously_shed_history
    service, session = _service((base + 2000) * 5 // 3)
    provider = _RecordingProvider(_tool_turn("schema"), _make_llm_response(content=_DONE))
    result = await _compose(
        service,
        session,
        [_user(0, _RULE), _assistant(_REPLY)],
        provider,
        budget_history=history,
        message=_BUSY,
        tool_data={"schema": {"text": "x" * 6000}},
    )
    first, second = (call.context_budget for call in result.llm_calls)
    assert first.estimated_tokens_before <= 0.6 * first.max_prompt_tokens < second.estimated_tokens_before < 0.85 * second.max_prompt_tokens
    assert first.shed_history_indices == second.shed_history_indices == ()
    assert all(_REPLY in [m["content"] for m in r["messages"]] for r in provider.requests)


def test_released_hatch_events_stay_released_between_marks() -> None:
    transcript, _ = _hatch_message(_AWKWARD_EVENTS, [])
    shed = _earlier_call(("hatch:0",))
    _, released, _ = _fit_hatch_request(transcript, earlier_calls=(shed,), policy=_context_policy())
    assert released.shed_hatch_event_indices == ()
    _, later, _ = _fit_hatch_request(transcript, earlier_calls=(shed, replace(shed, context_budget=released)))
    assert later.shed_hatch_event_indices == ()


@pytest.mark.asyncio
async def test_new_model_recovers_user_request_after_fallback_overestimate() -> None:
    base = await _measure_loop()
    old, session = _service(_GENEROUS_TOKENS)
    provider = _RecordingProvider(*(_make_llm_response(content=_DONE, prompt_tokens=base // 4) for _ in range(3)))
    prior = await _compose(old, session, [_user(0, _RULE)], provider)
    history = _stored(prior.llm_calls)
    assert history.measured
    cap = base // 3 - 1000
    new, session = _service(cap, composer_model="openai/gpt-4o")
    new._context_budget_policy = replace(new._context_budget_policy, fallback_bytes_per_token=3.0)
    cold = await _compose(new, session, [_user(0, _RULE)], provider, budget_history=history)
    first = cold.llm_calls[0].context_budget
    assert first.density_source == "fallback" and first.shed_history_indices == (0,)
    warm = await _compose(new, session, [_user(0, _RULE)], provider, budget_history=_stored(cold.llm_calls))
    second = warm.llm_calls[0].context_budget
    assert second.density_source == "stored_call" and 0.6 * cap < second.estimated_tokens_before <= cap
    assert second.shed_history_indices == ()
    assert _RULE in [m["content"] for m in provider.requests[-1]["messages"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("still_too_small", [False, True])
async def test_rejection_holds_for_one_turn_and_can_recur_next_turn(still_too_small: bool, record_property: Any) -> None:
    base = await _measure_loop()
    service, session = _service(base * 5 // 4)
    rule = _RULE + " " + "x" * 8000

    class SmallerWindow(_RecordingProvider):
        limit = base + 4000

        async def complete(self, **kwargs: Any) -> Any:
            if _bytes(kwargs) > self.limit:
                self.requests.append(kwargs)
                raise _too_long()
            return await super().complete(**kwargs)

    provider = SmallerWindow(_tool_turn("schema"), _make_llm_response(content=_DONE), _make_llm_response(content="OK."))
    busy = await _compose(service, session, [_user(0, rule)], provider, message=_BUSY, tool_data={"schema": {"text": "ok"}})
    rejected, retry, later = busy.llm_calls
    assert rejected.context_budget.shed_history_indices == ()
    assert retry.context_budget.retry_after_provider_rejection is True
    assert retry.context_budget.shed_history_indices == later.context_budget.shed_history_indices == (0,)
    if not still_too_small:
        provider.limit = base + 16000
    small = await _compose(
        service, session, [_user(0, rule), _user(1, _BUSY), _assistant(_DONE)], provider, budget_history=_stored(busy.llm_calls)
    )
    record_property("second_turn_attempts", len(small.llm_calls))
    assert rule in [m["content"] for m in provider.requests[3]["messages"]]
    assert len(small.llm_calls) == (2 if still_too_small else 1)
    if still_too_small:
        assert small.llm_calls[-1].context_budget.retry_after_provider_rejection is True
        assert small.llm_calls[-1].context_budget.shed_history_indices == (0, 1, 2)
