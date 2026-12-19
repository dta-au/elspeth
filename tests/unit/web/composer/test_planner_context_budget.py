"""The planner fits every provider request to the operator's context budget.

Each test drives the real planner against the scripted ``litellm.acompletion``
of ``test_pipeline_planner``, so what is asserted is the request that would have
been sent and the call record that describes it. Thresholds are derived from a
measuring run under a cap far above the request (the negative control), so the
tests do not pin the byte size of the skill, the reference block or the tools.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.contracts.composer_llm_audit import (
    ComposerContextBudgetRecord,
    ComposerLLMCall,
    ComposerLLMCallStatus,
    ComposerLLMRequestByteSplit,
)
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttemptOutcome, ComposerPlannerAttemptPhase, ComposerPlannerCode
from elspeth.contracts.composer_progress import ComposerProgressEvent, ComposerProgressSink
from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.prompt_guard import PROMPT_GUARD_CONTENT_PARTS_KEY, detach_prompt_guard_evidence
from elspeth.core.canonical import canonical_json
from elspeth.web.composer import context_budget_history, pipeline_planner
from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.context_budget import CONTEXT_BUDGET_TOOL_RESULT_STUB, ContextBudgetPolicy
from elspeth.web.composer.context_budget_apply import (
    CONTEXT_BUDGET_OMISSION_ALLOWANCE_BYTES,
    CONTEXT_BUDGET_TRANSCRIPT_GAP_ALLOWANCE_BYTES,
    largest_component,
    message_bytes,
    message_wire_split,
)
from elspeth.web.composer.context_budget_history import ContextBudgetHistory
from elspeth.web.composer.llm_response_parsing import _hash_and_measure_request, build_llm_call_record
from elspeth.web.composer.pipeline_planner import (
    _HATCH_TRANSCRIPT_HEADER,
    PipelinePlannerError,
    PlannerConversationContext,
    PlannerDeclined,
    PlannerPriorAssistantMessage,
    PlannerPriorUserRequest,
    _fit_planner_context_budget,
    _hatch_transcript_message,
    _planner_context_budget_components,
    _planner_request_message,
    _planner_request_size,
    _PlannerAttemptTrail,
)
from elspeth.web.composer.tools import ToolContext
from tests.unit.web.composer.test_advisor_transcript import legacy_history_transcript
from tests.unit.web.composer.test_pipeline_planner import (
    _budget,
    _context_policy,
    _empty_state,
    _lifecycle,
    _pipeline,
    _plan,
    _response_with_call_id,
    _ScriptedCompletion,
    _text_response,
)

_ANTHROPIC = "anthropic/claude-planner"
_UNMARKED = "openai/gpt-planner"
_FALLBACK_RATIO = 1.0
_ALLOWANCE = CONTEXT_BUDGET_OMISSION_ALLOWANCE_BYTES
_TRANSCRIPT_ALLOWANCE = CONTEXT_BUDGET_TRANSCRIPT_GAP_ALLOWANCE_BYTES


def _entry_saving(index: int, content: str) -> int:
    """Wire bytes an entry occupies inside the request message, plus its separator.

    The payload is the message's content, so the entry's canonical JSON is
    escaped once more on the wire; the outer string's quotes are not its own.
    """
    return len(canonical_json(canonical_json({"history_index": index, "content": content})).encode("utf-8")) - 2 + 1


def _sent_bytes(request: dict[str, Any]) -> int:
    """A sent request's wire bytes: the one measure the decision, both ceilings and the final byte check use."""
    return _planner_request_size(request["messages"], request["tools"])


def _content_bytes(request: dict[str, Any]) -> int:
    """A sent request's content split total, as its call record stores it; never what the budget is judged on."""
    return int(_hash_and_measure_request(request["messages"], request["tools"])[2].total_bytes)


def _payload(request: dict[str, Any]) -> dict[str, Any]:
    payload = json.loads(request["messages"][2]["content"])
    assert type(payload) is dict
    return payload


def _sent_matches_record(request: dict[str, Any], call: ComposerLLMCall) -> None:
    messages_hash, tools_hash, split = _hash_and_measure_request(request["messages"], request["tools"])
    assert call.messages_hash == messages_hash
    assert call.tools_spec_hash == tools_hash
    assert call.request_byte_split == split


async def _decline(
    tmp_path: Path,
    tool_context: ToolContext,
    context: PlannerConversationContext,
    *,
    policy: ContextBudgetPolicy | None = None,
    history: ContextBudgetHistory | None = None,
    model: str = _UNMARKED,
) -> tuple[dict[str, Any], ComposerLLMCall]:
    """Run one planner call that ends with a text reply; return the sent request and its record."""
    completion = _ScriptedCompletion(_text_response("Which output format do you want?"))
    recorder = BufferingRecorder()
    with pytest.raises(PlannerDeclined):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            conversation_context=context,
            context_policy=policy,
            context_budget_history=history,
            model_overrides={"model_identifier": model},
        )
    assert len(completion.requests) == 1 and len(recorder.llm_calls) == 1
    _sent_matches_record(completion.requests[0], recorder.llm_calls[0])
    return completion.requests[0], recorder.llm_calls[0]


def _policy_shedding_to(low_bytes: int, *, shed_above: float = 0.85, shed_to: float = 0.6) -> ContextBudgetPolicy:
    """A policy whose low-water mark, at the fallback ratio, admits at least ``low_bytes``."""
    return _context_policy(
        max_prompt_tokens=math.ceil(low_bytes / _FALLBACK_RATIO / shed_to),
        max_request_bytes=1_000_000,
        shed_above=shed_above,
        shed_to=shed_to,
    )


# --- PlannerConversationContext ---------------------------------------------------------------


def _context(*, users: dict[int, str], assistants: dict[int, str] | None = None) -> PlannerConversationContext:
    return PlannerConversationContext(
        prior_user_requests=tuple(PlannerPriorUserRequest(history_index=index, content=text) for index, text in users.items()),
        prior_assistant_messages=tuple(
            PlannerPriorAssistantMessage(history_index=index, content=text) for index, text in (assistants or {}).items()
        ),
    )


def test_without_removes_entries_and_counts_them_by_kind() -> None:
    context = _context(users={0: "u0", 2: "u2", 4: "u4"}, assistants={1: "a1", 3: "a3"})

    reduced = context.without(frozenset({0, 1, 3}))

    assert reduced.to_dict() == {
        "prior_user_requests": [{"history_index": 2, "content": "u2"}, {"history_index": 4, "content": "u4"}],
        "additional_prior_user_requests_omitted": 1,
        "prior_assistant_messages_omitted": 2,
    }
    # Counts accumulate across reductions.
    assert reduced.without(frozenset({2})).additional_prior_user_requests_omitted == 2


def test_context_may_retain_nothing_only_when_something_was_omitted() -> None:
    everything = _context(users={0: "u0"}, assistants={1: "a1"}).without(frozenset({0, 1}))
    assert everything.to_dict() == {
        "prior_user_requests": [],
        "additional_prior_user_requests_omitted": 1,
        "prior_assistant_messages_omitted": 1,
    }
    assert PlannerConversationContext(prior_user_requests=(), prior_assistant_messages_omitted=1).to_dict() == {
        "prior_user_requests": [],
        "additional_prior_user_requests_omitted": 0,
        "prior_assistant_messages_omitted": 1,
    }
    with pytest.raises(ValueError, match="must not be empty"):
        PlannerConversationContext(prior_user_requests=())


def test_omitted_requests_no_longer_require_two_retained_requests() -> None:
    one_retained = PlannerConversationContext(
        prior_user_requests=(PlannerPriorUserRequest(history_index=5, content="u5"),), additional_prior_user_requests_omitted=3
    )
    assert one_retained.to_dict()["additional_prior_user_requests_omitted"] == 3


def test_assistant_omitted_count_is_absent_when_zero() -> None:
    assert "prior_assistant_messages_omitted" not in _context(users={0: "u0"}, assistants={1: "a1"}).to_dict()


@pytest.mark.parametrize("count", [-1, True, 1.0])
def test_assistant_omitted_count_must_be_a_non_negative_exact_integer(count: Any) -> None:
    with pytest.raises(ValueError, match="prior_assistant_messages_omitted"):
        PlannerConversationContext(
            prior_user_requests=(PlannerPriorUserRequest(history_index=0, content="u0"),),
            prior_assistant_messages_omitted=count,
        )


@pytest.mark.parametrize("indices", [frozenset({7}), frozenset({0, 7})])
def test_without_refuses_indices_it_does_not_hold(indices: frozenset[int]) -> None:
    with pytest.raises(ValueError, match="history_indices"):
        _context(users={0: "u0"}).without(indices)


def test_the_largest_omission_counts_fit_the_context_budget_allowance() -> None:
    """Re-rendering after removing every entry adds no more than the allowance on the decision's measure."""
    largest = 2**53 - 1  # the largest integer canonical JSON encodes
    before = _context(users={0: "u" * 50}, assistants={1: "a" * 50})
    after = PlannerConversationContext(
        prior_user_requests=(), additional_prior_user_requests_omitted=largest, prior_assistant_messages_omitted=largest
    )
    savings = _entry_saving(0, "u" * 50) + _entry_saving(1, "a" * 50)

    def size(context: PlannerConversationContext) -> int:
        message = _planner_request_message({"intent": "Build it.", "conversation_context": context.to_dict()})
        return _planner_request_size([{"role": message["role"], "content": message["content"]}], [])

    assert size(after) - (size(before) - savings) <= _ALLOWANCE


# --- Conversation context at the call site ----------------------------------------------------


@pytest.mark.asyncio
async def test_a_very_high_cap_sends_the_full_context_and_records_that_nothing_was_shed(tmp_path: Path, tool_context: ToolContext) -> None:
    context = _context(users={0: "Build CSV to JSON.", 2: "Keep every row."}, assistants={1: "x" * 5_000, 3: "y" * 5_000})

    request, call = await _decline(tmp_path, tool_context, context)

    assert _payload(request)["conversation_context"] == context.to_dict()
    budget = call.context_budget
    assert budget is not None
    assert budget.shed_history_indices == () and budget.stubbed_tool_call_ids == () and budget.shed_hatch_event_indices == ()
    assert budget.bytes_per_token == repr(_FALLBACK_RATIO)
    assert budget.estimated_tokens_before == budget.estimated_tokens_after
    assert budget.policy_hash == _context_policy().audit_hash


@pytest.mark.asyncio
async def test_assistant_prose_is_shed_before_user_requests(tmp_path: Path, tool_context: ToolContext) -> None:
    users = {0: "Build CSV to JSON.", 2: "Keep every row."}
    assistants = {1: "a" * 40_000, 3: "b" * 40_000}
    users_only_request, _ = await _decline(tmp_path, tool_context, _context(users=users))
    full_context = _context(users=users, assistants=assistants)
    full_request, _ = await _decline(tmp_path, tool_context, full_context)
    users_only_bytes = _sent_bytes(users_only_request)
    # The decision's input: the request as sent plus the omission allowance.
    full_bytes = _sent_bytes(full_request) + _ALLOWANCE
    low_bytes = users_only_bytes + _ALLOWANCE + 500
    policy = _policy_shedding_to(low_bytes)
    assert full_bytes / _FALLBACK_RATIO > policy.shed_above * policy.max_prompt_tokens  # over the high mark
    assert full_bytes - _entry_saving(1, assistants[1]) > low_bytes  # one removal is not enough

    request, call = await _decline(tmp_path, tool_context, full_context, policy=policy)

    sent = _payload(request)["conversation_context"]
    assert "prior_assistant_messages" not in sent
    assert sent["prior_assistant_messages_omitted"] == 2
    assert sent["prior_user_requests"] == [{"history_index": 0, "content": users[0]}, {"history_index": 2, "content": users[2]}]
    assert sent["additional_prior_user_requests_omitted"] == 0
    # Only the conversation context changed; the rest of the request and the other messages are as measured.
    assert {key: value for key, value in _payload(request).items() if key != "conversation_context"} == {
        key: value for key, value in _payload(full_request).items() if key != "conversation_context"
    }
    assert [message for index, message in enumerate(request["messages"]) if index != 2] == [
        message for index, message in enumerate(full_request["messages"]) if index != 2
    ]
    budget = call.context_budget
    assert budget is not None
    assert budget.shed_history_indices == (1, 3)
    assert budget.stubbed_tool_call_ids == ()
    assert budget.estimated_tokens_before == math.ceil(full_bytes / _FALLBACK_RATIO)
    assert budget.estimated_tokens_after == math.ceil(
        (full_bytes - _entry_saving(1, assistants[1]) - _entry_saving(3, assistants[3])) / _FALLBACK_RATIO
    )
    assert budget.policy_hash == policy.audit_hash


# Content that grows when carried as a JSON string: quotes, backslashes, a JSON document nested as a string twice.
_ESCAPING_PROSE = ('"q" \\ ' + json.dumps(json.dumps({"k": 'v"\\'})) + " ") * 600


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [_ANTHROPIC, _UNMARKED], ids=["anthropic-marked", "unmarked"])
async def test_both_ceilings_and_the_recorded_size_are_on_the_wire_bytes_of_the_request_sent(
    tmp_path: Path, tool_context: ToolContext, model: str
) -> None:
    users = {0: "Build CSV to JSON."}
    assistants = {1: _ESCAPING_PROSE}
    context = _context(users=users, assistants=assistants)
    full_request, full_call = await _decline(tmp_path, tool_context, context, model=model)
    content, wire = _content_bytes(full_request), _sent_bytes(full_request)
    assert wire > content + len(_ESCAPING_PROSE) // 2
    # The estimate is the wire size over the ratio, and the record carries the exact wire size sent.
    assert full_call.context_budget is not None
    assert full_call.context_budget.estimated_tokens_before == math.ceil((wire + _ALLOWANCE) / _FALLBACK_RATIO)
    assert full_call.context_budget.request_wire_bytes == wire
    assert full_call.request_byte_split is not None and full_call.request_byte_split.total_bytes == content

    # A token ceiling the content split fits and the wire size does not: the reply is shed.
    token_policy = _context_policy(max_prompt_tokens=math.ceil((content + wire) / 2 / _FALLBACK_RATIO), max_request_bytes=1_000_000)
    request, call = await _decline(tmp_path, tool_context, context, policy=token_policy, model=model)
    assert call.context_budget is not None and 1 in call.context_budget.shed_history_indices
    assert call.context_budget.estimated_tokens_after <= token_policy.max_prompt_tokens
    assert call.context_budget.request_wire_bytes == _sent_bytes(request)

    # A byte ceiling between the two sizes: the same.
    cap_bytes = wire - 5_000
    assert content + _ALLOWANCE < cap_bytes < wire
    request, call = await _decline(tmp_path, tool_context, context, policy=_context_policy(max_request_bytes=cap_bytes), model=model)
    assert _sent_bytes(request) <= cap_bytes
    assert call.context_budget is not None and call.context_budget.shed_history_indices == (1,)
    assert call.context_budget.request_wire_bytes == _sent_bytes(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [_ANTHROPIC, _UNMARKED], ids=["anthropic-marked", "unmarked"])
async def test_escape_heavy_history_that_fits_once_shed_is_shed_not_refused(tmp_path: Path, tool_context: ToolContext, model: str) -> None:
    """An entry's saving is what it occupies on the wire, escapes included, not its content bytes.

    The payload rides inside the request message's content, so each quote in
    the reply is three bytes on the wire. Counted by content alone, those
    escapes stay in the size bound after the reply is shed, and a request
    that fits without it would be refused.
    """
    users = {0: "Build CSV to JSON."}
    reply = '"' * 40_000
    users_only_request, _ = await _decline(tmp_path, tool_context, _context(users=users), model=model)
    context = _context(users=users, assistants={1: reply})
    full_request, _ = await _decline(tmp_path, tool_context, context, model=model)
    cap_bytes = _sent_bytes(users_only_request) + _ALLOWANCE + 2_000
    content_saving = len(canonical_json({"history_index": 1, "content": reply}).encode("utf-8")) + 1
    assert _sent_bytes(full_request) + _ALLOWANCE - content_saving > cap_bytes

    request, call = await _decline(tmp_path, tool_context, context, policy=_context_policy(max_request_bytes=cap_bytes), model=model)

    assert _sent_bytes(request) <= cap_bytes
    assert call.context_budget is not None and call.context_budget.shed_history_indices == (1,)
    assert call.context_budget.request_wire_bytes == _sent_bytes(request)


@pytest.mark.asyncio
@pytest.mark.parametrize(("keep", "expected_retained"), [(1, [2]), (0, [])], ids=["newest-retained", "none-retained"])
async def test_oldest_user_requests_are_shed_last_and_counted(
    tmp_path: Path, tool_context: ToolContext, keep: int, expected_retained: list[int]
) -> None:
    users = {0: "r" * 40_000, 1: "s" * 40_000, 2: "t" * 40_000}
    context = _context(users=users)
    full_request, _ = await _decline(tmp_path, tool_context, context)
    full_bytes = _sent_bytes(full_request) + _ALLOWANCE
    shed_saving = sum(_entry_saving(index, text) for index, text in users.items() if index not in expected_retained)
    policy = _policy_shedding_to(full_bytes - shed_saving + 100)
    assert full_bytes / _FALLBACK_RATIO > policy.shed_above * policy.max_prompt_tokens

    request, call = await _decline(tmp_path, tool_context, context, policy=policy)

    sent = _payload(request)["conversation_context"]
    assert sent["prior_user_requests"] == [{"history_index": index, "content": users[index]} for index in expected_retained]
    assert sent["additional_prior_user_requests_omitted"] == 3 - keep
    assert "prior_assistant_messages_omitted" not in sent
    budget = call.context_budget
    assert budget is not None
    assert budget.shed_history_indices == tuple(index for index in users if index not in expected_retained)


@pytest.mark.asyncio
async def test_history_shed_on_an_earlier_turn_stays_shed_between_the_marks(tmp_path: Path, tool_context: ToolContext) -> None:
    context = _context(users={0: "Build CSV to JSON."}, assistants={1: "a" * 20_000})
    full_request, _ = await _decline(tmp_path, tool_context, context)
    full_bytes = _sent_bytes(full_request) + _ALLOWANCE
    # The full request sits at 70% of the cap: under the high mark, over the low mark.
    policy = _context_policy(max_prompt_tokens=math.ceil(full_bytes / _FALLBACK_RATIO / 0.7), max_request_bytes=1_000_000)

    fresh_request, fresh = await _decline(
        tmp_path,
        tool_context,
        context,
        policy=policy,
        history=ContextBudgetHistory(previously_shed_history=frozenset()),
    )
    sticky_request, sticky = await _decline(
        tmp_path,
        tool_context,
        context,
        policy=policy,
        history=ContextBudgetHistory(previously_shed_history=frozenset({"history:1"})),
    )

    assert _payload(fresh_request)["conversation_context"] == context.to_dict()
    assert fresh.context_budget is not None and fresh.context_budget.shed_history_indices == ()
    assert fresh.context_budget.bytes_per_token == repr(_FALLBACK_RATIO)
    sticky_context = _payload(sticky_request)["conversation_context"]
    assert "prior_assistant_messages" not in sticky_context and sticky_context["prior_assistant_messages_omitted"] == 1
    assert sticky.context_budget is not None and sticky.context_budget.shed_history_indices == (1,)


def _hatch_completion() -> _ScriptedCompletion:
    return _ScriptedCompletion(
        _response_with_call_id("state", "get_pipeline_state", {}),
        _response_with_call_id("sources", "list_sources", {}),
        _text_response("Please upload the input for JSON conversion."),
    )


async def _hatch_run(
    tmp_path: Path,
    tool_context: ToolContext,
    context: PlannerConversationContext,
    policy: ContextBudgetPolicy | None,
    *,
    progress: ComposerProgressSink | None = None,
    completion: _ScriptedCompletion | None = None,
) -> tuple[_ScriptedCompletion, BufferingRecorder]:
    if completion is None:
        completion = _hatch_completion()
    recorder = BufferingRecorder()
    with pytest.raises(PlannerDeclined):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            intent="The latter.",
            conversation_context=context,
            context_policy=policy,
            lifecycle=replace(_lifecycle(), progress=progress),
            model_overrides={
                "model_identifier": _UNMARKED,
                "max_discovery_turns": 1,
                "escape_hatch_model": "test/advisor",
                "escape_hatch_provider": "test-provider",
            },
        )
    assert len(completion.requests) == len(recorder.llm_calls) == 3
    assert completion.requests[2]["model"] == "test/advisor"  # the third call is the escape hatch
    return completion, recorder


@pytest.mark.asyncio
async def test_the_escape_hatch_request_sheds_its_conversation_context_and_keeps_the_transcript(
    tmp_path: Path, tool_context: ToolContext
) -> None:
    assistants = {1: "a" * 40_000}
    context = _context(users={0: "Convert the data."}, assistants=assistants)
    measured_completion, measured_recorder = await _hatch_run(tmp_path, tool_context, context, None)
    first_bytes, _, hatch_bytes = (_sent_bytes(request) + _ALLOWANCE for request in measured_completion.requests)
    hatch_bytes += _TRANSCRIPT_ALLOWANCE
    saving = _entry_saving(1, assistants[1])
    policy = _policy_shedding_to(hatch_bytes - saving + 200, shed_to=0.8)
    # Both requests are over the high mark and fit once the assistant message is shed.
    assert first_bytes / _FALLBACK_RATIO > policy.shed_above * policy.max_prompt_tokens
    assert hatch_bytes / _FALLBACK_RATIO > policy.shed_above * policy.max_prompt_tokens

    completion, recorder = await _hatch_run(tmp_path, tool_context, context, policy)

    hatch_request = completion.requests[2]
    measured_hatch = measured_completion.requests[2]
    _sent_matches_record(hatch_request, recorder.llm_calls[2])
    sent = _payload(hatch_request)["conversation_context"]
    assert "prior_assistant_messages" not in sent and sent["prior_assistant_messages_omitted"] == 1
    assert sent["prior_user_requests"] == [{"history_index": 0, "content": "Convert the data."}]
    assert "prior_assistant_messages" in _payload(measured_hatch)["conversation_context"]
    # Shedding the assistant message is enough: the hatch transcript and everything after it are sent as measured.
    assert len(hatch_request["messages"]) == len(measured_hatch["messages"])
    assert hatch_request["messages"][3]["role"] == "user"
    assert _normalised(hatch_request["messages"][3]["content"], recorder) == _normalised(
        measured_hatch["messages"][3]["content"], measured_recorder
    )
    assert hatch_request["messages"][4] == measured_hatch["messages"][4]
    for call in recorder.llm_calls:
        assert call.context_budget is not None and call.context_budget.shed_history_indices == (1,)
        assert call.context_budget.shed_hatch_event_indices == ()


def _hatch_context_limit() -> BaseException:
    from litellm.exceptions import ContextWindowExceededError

    return ContextWindowExceededError(message="prompt is too long", model="test/advisor", llm_provider="anthropic")


def _hatch_proxy_413() -> BaseException:
    from tests.unit.web.composer.test_request_too_large import mapped_provider_error

    return mapped_provider_error("openai", 413)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cause", "reason", "source"),
    [(_hatch_context_limit, "context_length_exceeded", "sdk_class"), (_hatch_proxy_413, "request_too_large", "http_status")],
    ids=["context-limit", "http-413"],
)
async def test_an_escape_hatch_size_rejection_is_resent_once_with_every_earlier_turn_left_out(
    tmp_path: Path, tool_context: ToolContext, cause: Callable[[], BaseException], reason: str, source: str
) -> None:
    context = _context(users={0: "Convert the data."}, assistants={1: "Which format do you want?"})
    completion = _ScriptedCompletion(
        _response_with_call_id("state", "get_pipeline_state", {}),
        _response_with_call_id("sources", "list_sources", {}),
        cause(),
        _text_response("Please upload the input for JSON conversion."),
    )
    recorder = BufferingRecorder()
    with pytest.raises(PlannerDeclined):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            intent="The latter.",
            conversation_context=context,
            model_overrides={
                "model_identifier": _UNMARKED,
                "max_discovery_turns": 1,
                "escape_hatch_model": "test/advisor",
                "escape_hatch_provider": "test-provider",
            },
        )

    assert [request["model"] for request in completion.requests] == [_UNMARKED, _UNMARKED, "test/advisor", "test/advisor"]
    rejected, resent = recorder.llm_calls[2], recorder.llm_calls[3]
    assert rejected.status is ComposerLLMCallStatus.BAD_REQUEST_ERROR
    assert (rejected.error_message, rejected.rejection_reason_source) == (reason, source)
    assert rejected.context_budget is not None and resent.context_budget is not None
    assert rejected.context_budget.surface == resent.context_budget.surface == "hatch"
    assert rejected.context_budget.shed_history_indices == ()
    # The resend leaves out every earlier turn; the rejected request is never sent unchanged.
    assert resent.context_budget.retry_after_provider_rejection is True
    assert resent.context_budget.shed_history_indices == (0, 1)
    assert "conversation_context" in _payload(completion.requests[2])
    sent = _payload(completion.requests[3])["conversation_context"]
    assert sent["prior_user_requests"] == [] and "prior_assistant_messages" not in sent
    assert (sent["additional_prior_user_requests_omitted"], sent["prior_assistant_messages_omitted"]) == (1, 1)


@pytest.mark.asyncio
async def test_each_planner_call_persists_its_conservative_rate(tmp_path: Path, tool_context: ToolContext) -> None:
    """Planner and hatch calls record the conservative rate used for admission."""
    history = ContextBudgetHistory.empty()
    completion = _hatch_completion()
    recorder = BufferingRecorder()
    with pytest.raises(PlannerDeclined):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            intent="The latter.",
            context_budget_history=history,
            model_overrides={
                "model_identifier": _UNMARKED,
                "max_discovery_turns": 1,
                "escape_hatch_model": "test/advisor",
                "escape_hatch_provider": "test-provider",
            },
        )

    assert [call.model_requested for call in recorder.llm_calls] == [_UNMARKED, _UNMARKED, "test/advisor"]
    ratios = [call.context_budget.bytes_per_token for call in recorder.llm_calls if call.context_budget is not None]
    assert ratios == [repr(1.0), repr(1.0), repr(1.0)]
    budgets = [call.context_budget for call in recorder.llm_calls]
    assert all(budget is not None for budget in budgets)
    assert [budget.surface for budget in budgets if budget is not None] == ["planner", "planner", "hatch"]
    # The first planner call has no earlier call to measure. The hatch's model has no call of
    # its own yet, so it falls back too: another model's tokens are not its own.
    first, _, hatch = (budget for budget in budgets if budget is not None)
    assert (first.density_source, hatch.density_source) == ("fallback", "fallback")


_CONTEXT_REDUCED_HEADLINE = "Earlier conversation is no longer visible to the composer."


@pytest.mark.asyncio
@pytest.mark.parametrize("sheds", [True, False], ids=["shedding", "negative-control"])
async def test_a_planner_turn_that_sheds_history_announces_it_once_before_the_first_shedding_call(
    tmp_path: Path, tool_context: ToolContext, sheds: bool
) -> None:
    assistants = {1: "a" * 40_000}
    context = _context(users={0: "Convert the data."}, assistants=assistants)
    measured_completion, _ = await _hatch_run(tmp_path, tool_context, context, None)
    hatch_bytes = _sent_bytes(measured_completion.requests[2]) + _ALLOWANCE + _TRANSCRIPT_ALLOWANCE
    policy = _policy_shedding_to(hatch_bytes - _entry_saving(1, assistants[1]) + 200, shed_to=0.8) if sheds else None
    completion = _hatch_completion()
    # Each notice, with the number of provider calls already made when it was sent.
    notices: list[tuple[ComposerProgressEvent, int]] = []
    events: list[ComposerProgressEvent] = []

    async def sink(event: ComposerProgressEvent) -> None:
        events.append(event)
        if event.reason == "context_reduced":
            notices.append((event, len(completion.requests)))

    _, recorder = await _hatch_run(tmp_path, tool_context, context, policy, progress=sink, completion=completion)

    assert events, "the turn emitted its ordinary progress events"
    shed = [call.context_budget.shed_history_indices for call in recorder.llm_calls if call.context_budget is not None]
    if not sheds:
        assert shed == [(), (), ()]
        assert notices == []
        return
    # All three calls, the escape hatch included, shed the assistant message; one notice, before the first call.
    assert shed == [(1,), (1,), (1,)]
    ((notice, calls_before),) = notices
    assert calls_before == 0
    assert notice.phase == "calling_model"
    assert notice.headline == _CONTEXT_REDUCED_HEADLINE


@pytest.mark.asyncio
async def test_a_re_rendered_request_keeps_the_state_it_was_first_sent_with(tmp_path: Path, tool_context: ToolContext) -> None:
    """Shedding re-renders the request as sent, never from the caller's live mappings."""
    context = _context(users={0: "Convert the data."}, assistants={1: "a" * 40_000})
    provider_state = _empty_state().to_dict()
    expected_state = deepcopy(provider_state)

    class MutatingCompletion(_ScriptedCompletion):
        async def __call__(self, **kwargs: Any) -> Any:
            if not self.requests:
                provider_state["version"] = 999
            return await super().__call__(**kwargs)

    def script(completion_type: type[_ScriptedCompletion]) -> _ScriptedCompletion:
        return completion_type(
            _response_with_call_id("state", "get_pipeline_state", {}),
            _text_response("Please upload the input for JSON conversion."),
        )

    async def run(completion: _ScriptedCompletion, policy: ContextBudgetPolicy | None) -> BufferingRecorder:
        recorder = BufferingRecorder()
        with pytest.raises(PlannerDeclined):
            await _plan(
                tmp_path=tmp_path,
                tool_context=tool_context,
                completion=completion,
                recorder=recorder,
                conversation_context=context,
                provider_current_state=provider_state,
                context_policy=policy,
                model_overrides={"model_identifier": _UNMARKED},
            )
        assert len(completion.requests) == len(recorder.llm_calls) == 2
        return recorder

    measured_completion = script(_ScriptedCompletion)
    await run(measured_completion, None)
    first_bytes, second_bytes = (_sent_bytes(request) + _ALLOWANCE for request in measured_completion.requests)
    policy = _policy_shedding_to(second_bytes - _entry_saving(1, "a" * 40_000) + 200, shed_to=0.8)
    assert first_bytes / _FALLBACK_RATIO > policy.shed_above * policy.max_prompt_tokens

    completion = script(MutatingCompletion)
    recorder = await run(completion, policy)

    assert provider_state["version"] == 999
    for call in recorder.llm_calls:
        assert call.context_budget is not None and call.context_budget.shed_history_indices == (1,)
    first, second = (request["messages"][2] for request in completion.requests)
    assert second == first
    assert _payload(completion.requests[1])["current_state"] == expected_state


# --- Tool results across calls ----------------------------------------------------------------


def _discovery_then_emit(tmp_path: Path, *, large_first: bool = True) -> _ScriptedCompletion:
    """Three schema lookups, then a proposal. The llm schema result is about twice the web_scrape one."""
    large = _response_with_call_id("schema-llm", "get_plugin_schema", {"plugin_type": "transform", "name": "llm"})
    small = _response_with_call_id("schema-scrape", "get_plugin_schema", {"plugin_type": "transform", "name": "web_scrape"})
    return _ScriptedCompletion(
        *((large, small) if large_first else (small, large)),
        _response_with_call_id("schema-csv", "get_plugin_schema", {"plugin_type": "source", "name": "csv"}),
        _response_with_call_id("emit", "emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)}),
    )


async def _discovery_run(
    tmp_path: Path,
    tool_context: ToolContext,
    *,
    model: str,
    policy: ContextBudgetPolicy | None,
    large_first: bool = True,
    progress: ComposerProgressSink | None = None,
) -> tuple[_ScriptedCompletion, BufferingRecorder]:
    completion = _discovery_then_emit(tmp_path, large_first=large_first)
    recorder = BufferingRecorder()
    await _plan(
        tmp_path=tmp_path,
        tool_context=tool_context,
        completion=completion,
        recorder=recorder,
        context_policy=policy,
        lifecycle=replace(_lifecycle(), progress=progress),
        model_overrides={"model_identifier": model, "max_discovery_turns": 5},
    )
    assert len(completion.requests) == len(recorder.llm_calls) == 4
    return completion, recorder


def _repriced_estimate(budget: ComposerContextBudgetRecord, previous: ComposerLLMCall) -> int:
    """The estimate the shared decision makes, recomputed from the records' own fields.

    Every byte costs the byte rate: 0.9 times the previous call's measured density (the wire
    bytes it sent over the provider's count, when that lies between 1 and 8 bytes per token),
    else 3.0 bytes per token; the anchor's density replaces it when denser. The anchored arm
    is the anchor's count plus one token per byte not shared with it. The smaller arm is the
    estimate.
    """
    assert budget.anchor_prompt_tokens is not None
    rate = 3.0
    assert previous.context_budget is not None and previous.prompt_tokens is not None
    measured = previous.context_budget.request_wire_bytes / previous.prompt_tokens
    if 1 <= measured <= 8:
        rate = measured * 0.9
    # The record names where its density came from and the density itself, before the margin.
    assert budget.surface == "planner"
    if previous.status is ComposerLLMCallStatus.SUCCESS and 1 <= measured <= 8:
        assert (budget.density_source, budget.measured_bytes_per_token) == ("live_call", repr(measured))
    else:
        assert (budget.density_source, budget.measured_bytes_per_token) == ("fallback", None)
    if budget.anchor_prompt_tokens <= budget.anchor_wire_bytes <= 8 * budget.anchor_prompt_tokens:
        rate = min(rate, budget.anchor_wire_bytes / budget.anchor_prompt_tokens)
    byte_arm = math.ceil(budget.decision_wire_bytes_after / rate)
    anchored_arm = budget.anchor_prompt_tokens + budget.decision_wire_bytes_after - budget.anchor_shared_bytes
    # The record names the rate the estimate applied: 1.0 for the anchored arm, the byte arm's rate otherwise.
    assert budget.bytes_per_token == repr(1.0 if anchored_arm < byte_arm else rate)
    assert budget.pricing_mode == ("anchored" if anchored_arm < byte_arm else "authored_prefix")
    return min(byte_arm, anchored_arm)


@pytest.mark.asyncio
async def test_six_producer_schema_results_fit_the_budget_and_labels_do_not_change_the_price(
    tmp_path: Path, tool_context: ToolContext
) -> None:
    schemas = (
        ("transform", "llm"),
        ("source", "llm"),
        ("transform", "web_scrape"),
        ("transform", "azure_document_intelligence"),
        ("transform", "azure_content_understanding"),
        ("transform", "aws_textract_document_analysis"),
    )
    lookup = _response_with_call_id("first", "get_plugin_schema", {"plugin_type": "transform", "name": "llm"})
    lookup.choices[0].message.tool_calls = [
        _response_with_call_id(f"schema-{index}", "get_plugin_schema", {"plugin_type": kind, "name": name}).choices[0].message.tool_calls[0]
        for index, (kind, name) in enumerate(schemas)
    ]
    lookup.usage = {"prompt_tokens": 63_201, "completion_tokens": 5, "total_tokens": 63_206, "cost": 0.01}
    completion = _ScriptedCompletion(lookup, _text_response("Which output format do you want?"))
    recorder = BufferingRecorder()
    policy = ContextBudgetPolicy(max_prompt_tokens=200_000, max_request_bytes=1_000_000, shed_above=0.85, shed_to=0.6)
    captured: list[dict[str, Any]] = []
    original_fit = pipeline_planner._fit_planner_context_budget

    def capture_fit(**kwargs: Any) -> tuple[list[dict[str, Any]], ComposerContextBudgetRecord]:
        captured.append(deepcopy(kwargs))
        return original_fit(**kwargs)

    with patch.object(pipeline_planner, "_fit_planner_context_budget", capture_fit):
        try:
            await _plan(
                tmp_path=tmp_path,
                tool_context=tool_context,
                completion=completion,
                recorder=recorder,
                context_policy=policy,
                model_overrides={"model_identifier": _UNMARKED, "max_tool_calls_per_turn": 16},
            )
        except PlannerDeclined:
            pass
        except PipelinePlannerError as error:
            raise AssertionError(f"protected producer schema batch was refused: {error}") from error
    assert len(completion.requests) == 2
    assert len(recorder.llm_calls) == 2
    budget = recorder.llm_calls[1].context_budget
    assert budget is not None
    # "authored_prefix" is the recorded name of the byte arm, which now prices every byte.
    assert budget.pricing_mode == "authored_prefix"
    # Was: unlabelled bytes at one token each and labelled bytes at 3.0 (the authored formula).
    assert budget.estimated_tokens_after == _repriced_estimate(budget, recorder.llm_calls[0])
    assert budget.estimated_tokens_after <= budget.anchor_prompt_tokens + budget.decision_wire_bytes_after - budget.anchor_shared_bytes
    assert budget.estimated_tokens_after <= policy.max_prompt_tokens
    # The lookup's count is plausible for its size, so this call was priced from it, and says so.
    assert budget.density_source == "live_call"

    # Was: removing provenance from the same protected results cost more and was refused.
    # Now the labels do not enter the price: the same estimate, and no refusal.
    assert len(captured) == 2
    foreign = deepcopy(captured[1])
    for message in foreign["messages"]:
        if message["role"] == "tool":
            message.pop(PROMPT_GUARD_CONTENT_PARTS_KEY, None)
    _messages, foreign_budget = original_fit(**foreign)
    assert foreign_budget.estimated_tokens_after == budget.estimated_tokens_after


@pytest.mark.asyncio
async def test_six_schema_batch_costs_the_same_with_and_without_producer_labels(tmp_path: Path, tool_context: ToolContext) -> None:
    """Producer labels do not change the price: this is the test that catches label-dependent pricing coming back.

    Was ``…costs_more_without_producer_labels``: the unlabelled batch was priced at one token
    per byte and refused. That was a size rule only (commit 5cf449179: text ELSPETH did not
    author might be denser than 3.0 bytes per token); the budget never made a trust decision.
    What replaces it: a provider count denser than 3.0 sets the rate for the next call.
    """
    schemas = (
        ("transform", "llm"),
        ("source", "llm"),
        ("transform", "web_scrape"),
        ("transform", "azure_document_intelligence"),
        ("transform", "azure_content_understanding"),
        ("transform", "aws_textract_document_analysis"),
    )
    lookup = _response_with_call_id("first", "get_plugin_schema", {"plugin_type": "transform", "name": "llm"})
    lookup.choices[0].message.tool_calls = [
        _response_with_call_id(f"schema-{index}", "get_plugin_schema", {"plugin_type": kind, "name": name}).choices[0].message.tool_calls[0]
        for index, (kind, name) in enumerate(schemas)
    ]
    lookup.usage = {"prompt_tokens": 63_201, "completion_tokens": 5, "total_tokens": 63_206, "cost": 0.01}
    completion = _ScriptedCompletion(lookup, _text_response("Which output format do you want?"))
    recorder = BufferingRecorder()
    policy = ContextBudgetPolicy(max_prompt_tokens=200_000, max_request_bytes=1_000_000, shed_above=0.85, shed_to=0.6)
    captured: list[dict[str, Any]] = []
    original_fit = pipeline_planner._fit_planner_context_budget

    def capture_fit(**kwargs: Any) -> tuple[list[dict[str, Any]], ComposerContextBudgetRecord]:
        captured.append(deepcopy(kwargs))
        return original_fit(**kwargs)

    with patch.object(pipeline_planner, "_fit_planner_context_budget", capture_fit):
        try:
            await _plan(
                tmp_path=tmp_path,
                tool_context=tool_context,
                completion=completion,
                recorder=recorder,
                context_policy=policy,
                model_overrides={"model_identifier": _UNMARKED, "max_tool_calls_per_turn": 16},
            )
        except PlannerDeclined:
            pass
        except PipelinePlannerError as error:
            raise AssertionError(f"protected producer schema batch was refused: {error}") from error
    assert len(completion.requests) == 2
    assert len(captured) == 2
    foreign = deepcopy(captured[1])
    for message in foreign["messages"]:
        if message["role"] == "tool":
            message.pop(PROMPT_GUARD_CONTENT_PARTS_KEY, None)
    _labelled_messages, labelled_budget = original_fit(**deepcopy(captured[1]))
    _foreign_messages, foreign_budget = original_fit(**foreign)
    assert foreign_budget.estimated_tokens_after == labelled_budget.estimated_tokens_after
    assert foreign_budget.estimated_tokens_after <= policy.max_prompt_tokens


@pytest.mark.asyncio
# 40,000: the byte arm at 3.0 is below the anchored arm (57,407 measured 2026-11-20: the 40,000 anchor tokens
# plus 17,407 unshared bytes, a difference that request growth leaves unchanged), so it is the estimate.
# P3 (2026-11-20): +23 tokens = the +69 B list_transforms/get_plugin_assistance description change / 3.0;
# +37 tokens = the +111 B get_plugin_schema description (usage_when_not_to_use) / 3.0.
# Combined tree (2026-11-20): 54,107 measured with the P1 and P2/P3 changes together, not summed.
# Re-measured on the combined tree with the inline prompt limit: 54,186 (+79 = +237 B set_pipeline description / 3.0).
# get_pipeline_state description names the wrapped document: 54,195 measured (+9 = +29 B / 3.0, rounded down).
# upsert_node routing_only (0.8.16): 54,396 measured on 9cdfacaa9 + the change (+201 tokens; the planner
# scaffold grew +601 B).
# get_pipeline_state says when the authoring document is refused (0.8.16): 54,455 measured (+59 = +178 B / 3.0,
# rounded down).
# get_pipeline_state says a page under large diagnostics carries a validation summary (0.8.16): 54,518 measured
# (+63 = +190 B / 3.0, rounded down).
# Bytes priced at 0.9 of the previous call's measured density instead of 3.0 (0.8.18): 49,730 measured. The
# previous call measured a density above 3.0, so the same request costs fewer tokens; still above the count.
# Credential-scan teaching and tool descriptions (0.8.18): 49,731 measured. Both requests are 38 B smaller
# (163,516 decision bytes), and the first call's lower density lowers the rate to 3.2880375, so the estimate
# rounds up one token higher.
# Chroma removal (0.8.18): 49,765 measured. A tool description no longer names RAG retrieval or Chroma sinks,
# so the request shrinks slightly and the repriced estimate rises 34 tokens; the parent commit measures 49,731.
# Required-control teaching (0.8.21): 49,777 measured. Both requests are 325 B smaller (the skill text 38 B and the
# authoring aids 290 B, less the removed auto-wired-control wording; 162,248 decision bytes), and the first call's
# lower density lowers the rate to 3.2595075, so the repriced estimate rises 12 tokens; the parent measures 49,765.
# Plain-text hint delivery (0.8.21): 49,775 measured. The tool descriptions match the parent, so the first call is
# unchanged (3.621675 B/token, rate 3.2595075). The offer projection writes the two em dashes in the web_scrape
# result as UTF-8, saving 8 wire B in the second call (162,240 decision bytes), so the estimate falls 2 tokens; the
# parent measures 49,777.
# Compact planner schema contract (0.8.21): 49,861 measured. The get_plugin_schema description lists the seven
# promised fields (+76 B), and the compact web_scrape result adds usage_when_not_to_use, web_config_authority and
# secret_requirements, so the repriced estimate rises 86 tokens; the parent measures 49,775.
@pytest.mark.parametrize(("anchor_tokens", "minimum"), [(100_000, 100_000), (40_000, 49_861)])
async def test_planner_estimate_is_never_below_the_providers_count_and_uses_the_cheaper_arm(
    tmp_path: Path, tool_context: ToolContext, anchor_tokens: int, minimum: int
) -> None:
    lookup = _response_with_call_id("schema", "get_plugin_schema", {"plugin_type": "transform", "name": "web_scrape"})
    lookup.usage = {"prompt_tokens": anchor_tokens, "completion_tokens": 5, "total_tokens": anchor_tokens + 5, "cost": 0.01}
    completion = _ScriptedCompletion(lookup, _text_response("Which output format do you want?"))
    recorder = BufferingRecorder()
    with pytest.raises(PlannerDeclined):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            context_policy=ContextBudgetPolicy(max_prompt_tokens=200_000, max_request_bytes=1_000_000, shed_above=0.85, shed_to=0.6),
            model_overrides={"model_identifier": _UNMARKED},
        )
    assert len(completion.requests) == 2
    budget = recorder.llm_calls[1].context_budget
    assert budget is not None
    if anchor_tokens == 100_000:
        assert budget.estimated_tokens_after >= minimum
    else:
        assert budget.estimated_tokens_after == minimum == _repriced_estimate(budget, recorder.llm_calls[0])
        assert budget.pricing_mode == "authored_prefix"


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", ["missing", "legacy", "oversize"])
async def test_planner_anchor_metadata_missing_is_priced_at_provider_density_and_inconsistent_is_refused(
    tmp_path: Path, tool_context: ToolContext, monkeypatch: pytest.MonkeyPatch, metadata: str
) -> None:
    def anchor_with_metadata(**kwargs: Any) -> Any:
        calls = []
        for call in kwargs["calls"]:
            if call.context_budget is not None:
                if metadata == "missing":
                    call = replace(call, context_budget=None)
                else:
                    value = None if metadata == "legacy" else 1_000_000
                    call = replace(call, context_budget=replace(call.context_budget, authored_bytes=value))
            calls.append(call)
        return context_budget_history.request_anchor(**{**kwargs, "calls": calls})

    monkeypatch.setattr(pipeline_planner, "request_anchor", anchor_with_metadata)
    lookup = _response_with_call_id("schema", "get_plugin_schema", {"plugin_type": "transform", "name": "web_scrape"})
    lookup.usage = {"prompt_tokens": 100_000, "completion_tokens": 5, "total_tokens": 100_005, "cost": 0.01}
    completion = _ScriptedCompletion(lookup, _text_response("Which output format do you want?"))
    recorder = BufferingRecorder()
    if metadata == "oversize":
        with pytest.raises(AuditIntegrityError, match="Anchor authored bytes"):
            await _plan(
                tmp_path=tmp_path,
                tool_context=tool_context,
                completion=completion,
                recorder=recorder,
                context_policy=ContextBudgetPolicy(max_prompt_tokens=200_000, max_request_bytes=1_000_000, shed_above=0.85, shed_to=0.6),
                model_overrides={"model_identifier": _UNMARKED},
            )
        return
    with pytest.raises(PlannerDeclined):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            context_policy=ContextBudgetPolicy(max_prompt_tokens=200_000, max_request_bytes=1_000_000, shed_above=0.85, shed_to=0.6),
            model_overrides={"model_identifier": _UNMARKED},
        )
    assert len(completion.requests) == 2
    budget = recorder.llm_calls[1].context_budget
    assert budget is not None
    assert budget.estimated_tokens_after >= 100_000
    assert budget.anchor_status == "authored_evidence_unavailable"
    # Was: missing authored evidence forced the anchored arm. Now the evidence does not select
    # the arm; what protects the estimate is the provider's own count, whose density replaces
    # the rate. ``authored_refuted`` records that it did; the cheaper arm is used, as the
    # recomputation below checks against the record.
    assert budget.authored_refuted is True
    assert budget.estimated_tokens_after == _repriced_estimate(budget, recorder.llm_calls[0])


@pytest.mark.asyncio
async def test_planner_anchored_arm_records_one_byte_growth_rate(tmp_path: Path, tool_context: ToolContext) -> None:
    lookup = _response_with_call_id("schema", "get_plugin_schema", {"plugin_type": "transform", "name": "web_scrape"})
    # 100,000 (was 30,000): bytes are priced at 0.9 of the previous call's measured density, so the
    # anchored arm (the count plus the growth) is the cheaper one only when the count is high for
    # the request's size; at 100,000 the density is low and the anchored arm is used.
    lookup.usage = {"prompt_tokens": 100_000, "completion_tokens": 5, "total_tokens": 100_005, "cost": 0.01}
    completion = _ScriptedCompletion(lookup, _text_response("Which output format do you want?"))
    recorder = BufferingRecorder()
    with pytest.raises(PlannerDeclined):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            context_policy=ContextBudgetPolicy(max_prompt_tokens=200_000, max_request_bytes=1_000_000, shed_above=0.85, shed_to=0.6),
            model_overrides={"model_identifier": _UNMARKED},
        )
    assert len(recorder.llm_calls) == 2
    budget = recorder.llm_calls[1].context_budget
    assert budget is not None
    assert budget.pricing_mode == "anchored"
    assert budget.bytes_per_token == repr(1.0)
    assert budget.estimated_tokens_after == budget.anchor_prompt_tokens + budget.decision_wire_bytes_after - budget.anchor_shared_bytes
    assert budget.estimated_tokens_after == _repriced_estimate(budget, recorder.llm_calls[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [_ANTHROPIC, _UNMARKED], ids=["anthropic-marked", "unmarked"])
async def test_every_tool_result_of_the_planner_turn_is_sent_whole_over_the_high_mark(
    tmp_path: Path, tool_context: ToolContext, model: str
) -> None:
    # Was: the earliest schema result was stubbed on the last call. Every tool round of the
    # turn in progress is protected, so with no earlier turn to leave out nothing is shed.
    measured_completion, _ = await _discovery_run(tmp_path, tool_context, model=model, policy=None)
    # No conversation context, so no omission allowance.
    totals = [_sent_bytes(request) for request in measured_completion.requests]
    first_result = measured_completion.requests[3]["messages"][4]
    assert first_result["role"] == "tool" and first_result["tool_call_id"] == "schema-llm"
    # High mark between the third and fourth request.
    shed_above, shed_to = 0.85, 0.8
    policy = _context_policy(
        max_prompt_tokens=math.floor((totals[2] + totals[3]) / 2 / _FALLBACK_RATIO / shed_above),
        max_request_bytes=1_000_000,
        shed_above=shed_above,
        shed_to=shed_to,
    )
    assert math.ceil(totals[2] / _FALLBACK_RATIO) <= shed_above * policy.max_prompt_tokens < math.ceil(totals[3] / _FALLBACK_RATIO)

    events: list[ComposerProgressEvent] = []

    async def sink(event: ComposerProgressEvent) -> None:
        events.append(event)

    completion, recorder = await _discovery_run(tmp_path, tool_context, model=model, policy=policy, progress=sink)

    # Nothing of the conversation was left out, so the turn sends no notice.
    assert events and [event for event in events if event.reason == "context_reduced"] == []
    for ordinal, (request, call) in enumerate(zip(completion.requests, recorder.llm_calls, strict=True)):
        _sent_matches_record(request, call)
        assert call.context_budget is not None, ordinal
        assert call.context_budget.stubbed_tool_call_ids == () and call.context_budget.shed_history_indices == (), ordinal
        assert request["messages"] == measured_completion.requests[ordinal]["messages"], ordinal
    last_budget = recorder.llm_calls[3].context_budget
    assert last_budget is not None
    assert last_budget.estimated_tokens_after > shed_above * policy.max_prompt_tokens

    sent = completion.requests[3]["messages"]
    assert [(sent[index]["role"], sent[index]["tool_call_id"]) for index in (4, 7, 10)] == [
        ("tool", "schema-llm"),
        ("tool", "schema-scrape"),
        ("tool", "schema-csv"),
    ]
    assert all(sent[index]["content"] != CONTEXT_BUDGET_TOOL_RESULT_STUB for index in (4, 7, 10))

    # The cached prefix (skill, reference block, tools) is byte-identical on every request of the shedding run.
    for request in completion.requests:
        assert canonical_json(request["messages"][:2]) == canonical_json(completion.requests[0]["messages"][:2])
        assert canonical_json(request["tools"]) == canonical_json(completion.requests[0]["tools"])
    if model == _ANTHROPIC:
        assert sent[0]["cache_control"] == {"type": "ephemeral"}
        assert completion.requests[3]["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    else:
        assert "cache_control" not in sent[0]


# --- Refusals ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_oversized_intent_is_refused_before_any_provider_call(tmp_path: Path, tool_context: ToolContext) -> None:
    # Was: parametrised over the token setting and the byte maximum, both refused. Now only the byte
    # maximum refuses: an intent over the token setting is sent with everything shed and recorded as
    # over (test_planner_fitting_request_goes.py).
    small_request, _ = await _decline(tmp_path, tool_context, _context(users={0: "Build CSV to JSON."}))
    base_bytes = _sent_bytes(small_request)
    cap_bytes = base_bytes + 10_000
    policy = _context_policy(max_request_bytes=cap_bytes)
    completion = _ScriptedCompletion(_text_response("Must not dispatch."))
    recorder = BufferingRecorder()

    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            intent="Build this: " + "z" * 150_000,
            conversation_context=_context(users={0: "Build CSV to JSON."}),
            context_policy=policy,
        )

    assert caught.value.code == ComposerPlannerCode.CONTEXT_BUDGET_EXHAUSTED.value
    assert caught.value.detail_codes == ("context_ceiling_bytes", "largest_component_request")
    assert completion.requests == []
    assert len(completion._responses) == 1  # no scripted response consumed
    assert recorder.llm_calls == ()


async def _decline_or_refusal(
    tmp_path: Path,
    tool_context: ToolContext,
    context: PlannerConversationContext,
    *,
    policy: ContextBudgetPolicy,
    model: str,
) -> tuple[_ScriptedCompletion, BufferingRecorder, PipelinePlannerError]:
    """One planner call under ``policy``; the planner's byte budget is the same ceiling, as in production."""
    completion = _ScriptedCompletion(_text_response("Which output format do you want?"))
    recorder = BufferingRecorder()
    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            conversation_context=context,
            context_policy=policy,
            budget=_budget(max_request_bytes=policy.max_request_bytes),
            model_overrides={"model_identifier": model},
        )
    return completion, recorder, caught.value


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [_ANTHROPIC, _UNMARKED], ids=["anthropic-marked", "unmarked"])
async def test_a_request_within_the_re_render_margin_of_the_ceiling_sheds_one_more_segment_and_is_sent(
    tmp_path: Path, tool_context: ToolContext, model: str
) -> None:
    """Shedding the first assistant message lands a few bytes under the ceiling before the re-render.

    The re-rendered omission count (and, for Anthropic, the cache markers the
    decision measured) would push it back over, so the decision sheds the
    next assistant message too and the request is sent at or under the
    ceiling. Nothing protected is anywhere near the ceiling.
    """
    assistants = {1: "a" * 20_000, 2: "b" * 5_000}
    context = _context(users={0: "Build CSV to JSON."}, assistants=assistants)
    full_request, _ = await _decline(tmp_path, tool_context, context, model=model)
    cap_bytes = _sent_bytes(full_request) - _entry_saving(1, assistants[1]) + 10
    policy = _context_policy(max_request_bytes=cap_bytes)

    completion, recorder, outcome = await _decline_or_refusal(tmp_path, tool_context, context, policy=policy, model=model)

    assert type(outcome) is PlannerDeclined
    (request,) = completion.requests
    (call,) = recorder.llm_calls
    _sent_matches_record(request, call)
    assert _sent_bytes(request) <= cap_bytes
    assert call.request_byte_split.total_bytes <= cap_bytes
    sent = _payload(request)["conversation_context"]
    assert "prior_assistant_messages" not in sent and sent["prior_assistant_messages_omitted"] == 2
    assert sent["prior_user_requests"] == [{"history_index": 0, "content": "Build CSV to JSON."}]
    assert call.context_budget is not None
    assert call.context_budget.shed_history_indices == (1, 2)
    assert call.context_budget.estimated_tokens_after <= policy.max_prompt_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [_ANTHROPIC, _UNMARKED], ids=["anthropic-marked", "unmarked"])
async def test_a_dispatched_request_never_exceeds_either_ceiling(tmp_path: Path, tool_context: ToolContext, model: str) -> None:
    """Over ceilings straddling the size after one shed: the byte maximum is never exceeded by a sent request,
    and a request over the token setting is sent only with everything shed and recorded as over."""
    assistants = {1: "a" * 20_000, 2: "b" * 5_000}
    context = _context(users={0: "Build CSV to JSON."}, assistants=assistants)
    full_request, _ = await _decline(tmp_path, tool_context, context, model=model)
    one_shed = _sent_bytes(full_request) - _entry_saving(1, assistants[1])
    policies = [_context_policy(max_request_bytes=one_shed + delta) for delta in (-6_000, -400, -10, 0, 10, 100, 400)]
    policies += [
        _context_policy(max_prompt_tokens=math.ceil((one_shed + delta) / _FALLBACK_RATIO), max_request_bytes=1_000_000)
        for delta in (-6_000, -400, -10, 0, 10, 100, 400)
    ]
    sent_count = overs = 0
    for policy in policies:
        completion, recorder, outcome = await _decline_or_refusal(tmp_path, tool_context, context, policy=policy, model=model)
        if type(outcome) is PlannerDeclined:
            sent_count += 1
            (request,) = completion.requests
            (call,) = recorder.llm_calls
            assert _sent_bytes(request) <= policy.max_request_bytes, policy
            assert call.request_byte_split.total_bytes <= policy.max_request_bytes, policy
            assert call.context_budget is not None
            # Was: estimated_tokens_after <= max_prompt_tokens for every sent request. Now a request over the
            # token setting is sent, recorded as over, with the whole earlier conversation left out.
            over = call.context_budget.estimated_tokens_after > policy.max_prompt_tokens
            assert call.context_budget.over_estimate is over, policy
            assert call.context_budget.max_prompt_tokens == policy.max_prompt_tokens
            if over:
                overs += 1
                assert call.context_budget.shed_history_indices == (0, 1, 2), policy
        else:
            # Only the byte maximum may refuse, and only before dispatch.
            assert outcome.code == "CONTEXT_BUDGET_EXHAUSTED", (policy, outcome.code)
            assert outcome.detail_codes[0] == "context_ceiling_bytes", (policy, outcome.detail_codes)
            assert completion.requests == [] and recorder.llm_calls == ()
    assert sent_count >= len(policies) - 2  # the two tightest byte ceilings may refuse; the rest are sent
    assert overs >= 1  # the tightest token setting is exceeded with everything shed, and still sent


@pytest.mark.asyncio
async def test_a_later_call_whose_protected_content_cannot_fit_is_refused(tmp_path: Path, tool_context: ToolContext) -> None:
    """Earlier calls are sent; the refused call is never dispatched and leaves no call record."""
    measured_completion, _ = await _discovery_run(tmp_path, tool_context, model=_UNMARKED, policy=None, large_first=False)
    # The second request is admitted; the third cannot fit even with the first result stubbed,
    # because its latest round (the larger result) is protected.
    totals = [_sent_bytes(request) for request in measured_completion.requests]
    protected_third = totals[2] - (
        len(measured_completion.requests[2]["messages"][4]["content"].encode("utf-8"))
        - len(CONTEXT_BUDGET_TOOL_RESULT_STUB.encode("utf-8"))
    )
    cap_bytes = (totals[1] + protected_third) // 2
    assert totals[1] <= cap_bytes < protected_third
    completion = _discovery_then_emit(tmp_path, large_first=False)
    recorder = BufferingRecorder()

    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            context_policy=_context_policy(max_request_bytes=cap_bytes),
            model_overrides={"model_identifier": _UNMARKED, "max_discovery_turns": 5},
        )

    assert caught.value.code == "CONTEXT_BUDGET_EXHAUSTED"
    assert caught.value.detail_codes == ("context_ceiling_bytes", "largest_component_reference")
    assert len(completion.requests) == len(recorder.llm_calls) == 2


def test_a_context_budget_refusal_settles_an_open_attempt_as_budget_exhaustion() -> None:
    recorder = BufferingRecorder()
    trail = _PlannerAttemptTrail(session_id="session", operation_id=None, surface="freeform", recorder=recorder)
    trail.begin_attempt(planner_call_ordinal=1, phase_hint=ComposerPlannerAttemptPhase.RESPONSE)

    trail.finalize_active_exception(
        PipelinePlannerError(
            "planner context budget exhausted",
            code=ComposerPlannerCode.CONTEXT_BUDGET_EXHAUSTED,
            detail_codes=("context_ceiling_tokens", "largest_component_request"),
        )
    )

    (attempt,) = recorder.planner_attempts
    assert attempt.outcome is ComposerPlannerAttemptOutcome.BUDGET_EXHAUSTED
    assert attempt.planner_code is ComposerPlannerCode.CONTEXT_BUDGET_EXHAUSTED


# --- The escape hatch's transcript ------------------------------------------------------------


def _normalised(content: str, recorder: BufferingRecorder) -> str:
    """A run's text with its physical call ids replaced, so two runs' transcripts compare by content."""
    for index, call in enumerate(recorder.llm_calls):
        content = content.replace(call.call_id, f"physical-call-{index}")
    return content


def _transcript_of(content: str) -> AdvisorVisibleTranscript:
    """The transcript a hatch message renders, rebuilt from the message content."""
    assert content.startswith(_HATCH_TRANSCRIPT_HEADER)
    return AdvisorVisibleTranscript("", "binding", content.removeprefix(_HATCH_TRANSCRIPT_HEADER), "semantic")


def _hatch_events(request: dict[str, Any]) -> list[dict[str, Any]]:
    events = json.loads(_transcript_of(request["messages"][3]["content"]).provider_json)["events"]
    assert type(events) is list
    return events


@pytest.mark.asyncio
async def test_the_escape_hatch_never_sheds_its_transcript_events_of_this_turn(tmp_path: Path, tool_context: ToolContext) -> None:
    # Was: under this pressure the hatch shed its two oldest transcript events, which are the
    # turn's own planner tool traffic. Only earlier turns go now: the assistant prose and then
    # the user request; the transcript of this turn is sent byte for byte.
    assistants = {1: "a" * 40_000}
    context = _context(users={0: "Convert the data."}, assistants=assistants)
    measured_completion, measured_recorder = await _hatch_run(tmp_path, tool_context, context, None)
    measured_hatch = measured_completion.requests[2]
    measured_transcript = _transcript_of(_normalised(measured_hatch["messages"][3]["content"], measured_recorder))
    events = json.loads(measured_transcript.provider_json)["events"]
    # No persisted history was supplied, so every event is this turn's: none is sheddable.
    assert len(events) >= 3 and all(event["source"] == "current_request" for event in events)
    assert measured_transcript.sheddable_event_indices() == ()
    event_sizes = measured_transcript.event_bytes()
    hatch_bytes = _sent_bytes(measured_hatch) + _ALLOWANCE
    # The same pressure under which the old rule shed the assistant message and two events.
    target = hatch_bytes - _entry_saving(1, assistants[1]) - event_sizes[0] - event_sizes[1]
    low_bytes = target + 30
    policy = _policy_shedding_to(low_bytes, shed_above=0.8 * (low_bytes + event_sizes[0]) / low_bytes, shed_to=0.8)
    assert (hatch_bytes - _entry_saving(1, assistants[1])) / _FALLBACK_RATIO > policy.shed_above * policy.max_prompt_tokens

    completion, recorder = await _hatch_run(tmp_path, tool_context, context, policy)

    hatch_request = completion.requests[2]
    hatch_call = recorder.llm_calls[2]
    _sent_matches_record(hatch_request, hatch_call)
    for earlier_call in recorder.llm_calls[:2]:
        assert earlier_call.context_budget is not None and earlier_call.context_budget.shed_history_indices == (1,)
    assert hatch_call.context_budget is not None
    assert hatch_call.context_budget.shed_hatch_event_indices == ()
    # Every earlier turn went, the user request too, before anything of this turn would.
    assert hatch_call.context_budget.shed_history_indices == (0, 1)
    # The sent transcript is the measured one, byte for byte.
    assert _normalised(hatch_request["messages"][3]["content"], recorder) == _HATCH_TRANSCRIPT_HEADER + measured_transcript.provider_json
    # Nothing else in the hatch request moved.
    assert len(hatch_request["messages"]) == len(measured_hatch["messages"])
    assert hatch_request["messages"][4] == measured_hatch["messages"][4]
    # The calls before the hatch carry no transcript.
    for call in recorder.llm_calls[:2]:
        assert call.context_budget is not None and call.context_budget.shed_hatch_event_indices == ()


def _hatch_message(events: list[Any], gaps: list[str]) -> tuple[AdvisorVisibleTranscript, dict[str, Any]]:
    payload = {"events": events, "availability_gaps": gaps, "current_request_ref": "initial_planner_request.intent", "scope": "s"}
    transcript = AdvisorVisibleTranscript("", "binding", json.dumps(payload, ensure_ascii=False), "semantic")
    return transcript, _hatch_transcript_message(transcript)


def _request_size(message: dict[str, Any]) -> int:
    return _planner_request_size(detach_prompt_guard_evidence([message]).messages, [])


_AWKWARD_EVENTS: list[Any] = [
    {"role": "user", "content": 'quotes " and \\ backslashes \\" and \n newlines \t tabs \u0001'},
    {"role": "tool", "content": "non-ASCII \u00e9\u4e2d\U0001f600 and line separators \u2028\u2029"},
    {"role": "assistant", "number": 1e20, "small": 1e-7, "nested": {"list": [1, 2.5, None, True]}},
    {"content_ref": "initial_planner_request.intent", "role": "user"},
    {"role": "tool", "content": '{"success": true}'},
    # A legacy tool row: its content is a reference into its own invocation's serialized JSON strings.
    {
        "role": "tool",
        "content_ref": "legacy_invocations[0].result_canonical",
        "legacy_invocations": [
            {
                "tool_call_id": "legacy-1",
                "arguments_canonical": '{"blob_id":"b","offset":1}',
                "result_canonical": '{"data":{"content":"\\"quoted\\" \\u00e9 \\\\ \\n"},"success":true}',
            }
        ],
    },
]


@pytest.mark.parametrize("gaps", [[], ["authenticated_persisted_history_not_supplied"]], ids=["no-gaps", "a-gap"])
@pytest.mark.parametrize(
    "events",
    # Only events before the current request's reference are sheddable, so each case places its
    # earlier events before one (was: a lone event, or a lone legacy event, with no reference).
    [
        _AWKWARD_EVENTS,
        [_AWKWARD_EVENTS[0], _AWKWARD_EVENTS[3]],
        [_AWKWARD_EVENTS[2], _AWKWARD_EVENTS[3]],
        [_AWKWARD_EVENTS[5], _AWKWARD_EVENTS[3]],
    ],
    ids=["mixed", "single-event", "reference-last", "lone-legacy-reference"],
)
def test_transcript_event_savings_with_the_gap_allowance_never_exceed_the_bytes_shedding_saves(events: list[Any], gaps: list[str]) -> None:
    """For every prefix the budget can shed, counted savings minus the allowance are at most the bytes actually saved."""
    transcript, _ = _hatch_message(events, gaps)
    _assert_savings_bounded(transcript)


@pytest.mark.parametrize("reference", [None, "initial_planner_request.intent"], ids=["original-section", "planner-intent"])
def test_legacy_history_event_savings_with_the_gap_allowance_never_exceed_the_bytes_shedding_saves(reference: str | None) -> None:
    """The same bound over a transcript built from legacy tool rows, whose events nest serialized JSON strings."""
    _assert_savings_bounded(legacy_history_transcript(reference=reference))


def _assert_savings_bounded(transcript: AdvisorVisibleTranscript) -> None:
    message = _hatch_transcript_message(transcript)
    full = _request_size(message)
    sheddable = transcript.sheddable_event_indices()
    sizes = transcript.event_bytes()
    assert sheddable
    for count in range(1, len(sheddable) + 1):
        shed = sheddable[:count]
        reduced = _request_size(_hatch_transcript_message(transcript.without_events(frozenset(shed))))
        counted = sum(sizes[index] for index in shed)
        assert counted <= full - reduced + _TRANSCRIPT_ALLOWANCE, (shed, counted, full - reduced)


def test_the_transcript_gap_allowance_is_needed() -> None:
    """Negative control: without the allowance, shedding a lone event over-counts its saving."""
    transcript, message = _hatch_message([_AWKWARD_EVENTS[0], _AWKWARD_EVENTS[3]], [])
    reduced = _request_size(_hatch_transcript_message(transcript.without_events(frozenset({0}))))

    assert transcript.event_bytes()[0] > _request_size(message) - reduced


def test_a_refusal_names_the_transcript_without_the_events_that_could_still_be_shed() -> None:
    transcript, message = _hatch_message(_AWKWARD_EVENTS, [])
    sizes = transcript.event_bytes()
    hatch_sheddable = sum(sizes[index] for index in transcript.sheddable_event_indices())
    content_bytes = len(message["content"].encode("utf-8"))
    split = ComposerLLMRequestByteSplit(message_bytes=(10, 20, 30, content_bytes), tools_bytes=5, total_bytes=65 + content_bytes)

    named = _planner_context_budget_components(
        split, latest_start=None, hatch_transcript_index=3, history_sheddable=0, hatch_sheddable=hatch_sheddable
    )

    assert named["transcript"] == content_bytes - hatch_sheddable
    assert named["other"] == 0
    assert largest_component(named) == "transcript"


def test_a_planner_refusal_names_the_tool_round_whose_arguments_dominate() -> None:
    """Components are sized on the wire, so tool-call arguments beside a few bytes of prose are not invisible."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "s" * 3_000},
        {"role": "user", "content": "r" * 2_000},
        _planner_request_message({"intent": "Convert the data."}),
        {
            "role": "assistant",
            "content": "ok",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": json.dumps({"pad": "a" * 20_000})}}],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "done",
            TOOL_RESULT_ORIGIN_KEY: ToolResultOrigin("t", ToolResultVariant.COMPLETED),
        },
    ]

    def named(split: ComposerLLMRequestByteSplit) -> str:
        return largest_component(
            _planner_context_budget_components(split, latest_start=3, hatch_transcript_index=None, history_sheddable=0, hatch_sheddable=0)
        )

    assert named(message_wire_split(messages, [])) == "latest_tool_round"
    # Control: the content split counts that assistant message as its two bytes of prose.
    assert named(message_bytes(messages, [])) == "system"


def _fit_hatch_request(
    transcript: AdvisorVisibleTranscript,
    *,
    earlier_calls: tuple[ComposerLLMCall, ...],
    policy: ContextBudgetPolicy | None = None,
    shed_all_history: bool = False,
) -> tuple[list[dict[str, Any]], ComposerContextBudgetRecord, ContextBudgetPolicy]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "skill"},
        {"role": "user", "content": "reference"},
        _planner_request_message({"intent": "Convert the data."}),
        _hatch_transcript_message(transcript),
        {"role": "user", "content": "notice"},
    ]
    if policy is None:
        # Between the marks: the request is not over the high mark, but above the low mark.
        size = _request_size_of(messages) + _TRANSCRIPT_ALLOWANCE
        policy = _context_policy(max_prompt_tokens=math.ceil(size / _FALLBACK_RATIO / 0.7), max_request_bytes=1_000_000)
        assert policy.shed_to * policy.max_prompt_tokens < size / _FALLBACK_RATIO <= policy.shed_above * policy.max_prompt_tokens
    before = deepcopy(messages)
    # Passed only when set, so the tests that do not set it also run against a base tree.
    resend: dict[str, bool] = {"shed_all_history": True} if shed_all_history else {}
    applied, record = _fit_planner_context_budget(
        messages=messages,
        tools=[],
        request_conversation_context=None,
        hatch_transcript_index=3,
        hatch_transcript=transcript,
        surface="hatch",
        policy=policy,
        history=ContextBudgetHistory.empty(),
        model="test/advisor",
        earlier_calls=earlier_calls,
        mark_for_cache=False,
        **resend,
    )
    assert messages == before  # the caller's messages are never shed in place
    return applied, record, policy


def _request_size_of(messages: list[dict[str, Any]]) -> int:
    return _planner_request_size(detach_prompt_guard_evidence(messages).messages, [])


def _earlier_call(shed_keys: tuple[str, ...]) -> ComposerLLMCall:
    return build_llm_call_record(
        model_requested="test/advisor",
        messages=[{"role": "system", "content": "skill"}],
        tools=None,
        status=ComposerLLMCallStatus.SUCCESS,
        started_at=datetime.now(UTC),
        started_ns=time.monotonic_ns(),
        temperature=None,
        seed=None,
        response=None,
        context_budget=ComposerContextBudgetRecord.from_shed_keys(
            policy_hash="a" * 64,
            bytes_per_token=3.0,
            estimated_tokens_before=2,
            estimated_tokens_after=1,
            request_wire_bytes=1200,
            shed_keys=shed_keys,
        ),
    )


def test_transcript_events_shed_on_an_earlier_call_of_the_request_stay_shed_between_the_marks() -> None:
    transcript, _ = _hatch_message(_AWKWARD_EVENTS, ["authenticated_persisted_history_not_supplied"])

    fresh, fresh_record, policy = _fit_hatch_request(transcript, earlier_calls=())
    sticky, sticky_record, _ = _fit_hatch_request(transcript, earlier_calls=(_earlier_call(("hatch:0", "hatch:1")),), policy=policy)

    assert fresh_record.shed_hatch_event_indices == ()
    assert fresh[3]["content"] == _HATCH_TRANSCRIPT_HEADER + transcript.provider_json
    assert sticky_record.shed_hatch_event_indices == (0, 1)
    assert sticky[3]["content"] == _HATCH_TRANSCRIPT_HEADER + transcript.without_events(frozenset({0, 1})).provider_json
    # The rebuilt message's prompt-guard parts describe the content it now carries.
    assert "".join(part.text for part in sticky[3][PROMPT_GUARD_CONTENT_PARTS_KEY]) == sticky[3]["content"]


def test_provider_rejection_refit_leaves_out_every_earlier_hatch_event() -> None:
    transcript, _ = _hatch_message(_AWKWARD_EVENTS, ["authenticated_persisted_history_not_supplied"])

    applied, record, _ = _fit_hatch_request(transcript, earlier_calls=(), shed_all_history=True)

    assert record.shed_hatch_event_indices == transcript.sheddable_event_indices()
    assert record.retry_after_provider_rejection is True
    assert (
        applied[3]["content"]
        == _HATCH_TRANSCRIPT_HEADER + transcript.without_events(frozenset(transcript.sheddable_event_indices())).provider_json
    )


@pytest.mark.parametrize("after_rejection", [True, False], ids=["held-after-provider-rejection", "control-released"])
def test_events_left_out_after_a_provider_rejection_stay_out_for_the_turn_even_when_the_request_fits(after_rejection: bool) -> None:
    # The provider judged the request with them too large. A later planner call
    # of the same turn keeps them out, as the compose loop does, even below the
    # low mark. Control: the same keys shed by an ordinary decision are released.
    transcript, _ = _hatch_message(_AWKWARD_EVENTS, ["authenticated_persisted_history_not_supplied"])
    earlier = _earlier_call(("hatch:0", "hatch:1"))
    assert earlier.context_budget is not None
    if after_rejection:
        earlier = replace(earlier, context_budget=replace(earlier.context_budget, retry_after_provider_rejection=True))
    roomy = _context_policy(max_prompt_tokens=10_000_000, max_request_bytes=1_000_000)

    _, record, _ = _fit_hatch_request(transcript, earlier_calls=(earlier,), policy=roomy)

    assert record.shed_hatch_event_indices == ((0, 1) if after_rejection else ())


def test_an_escape_heavy_hatch_event_that_fits_once_shed_is_shed_not_refused() -> None:
    """An event's saving is what it occupies on the wire, not its bytes in the transcript.

    The transcript rides inside the request message's content, so each quote
    in the event is three bytes on the wire; counted by transcript bytes, the
    escapes stay in the size bound after the event is shed.
    """
    # The heavy event is of an earlier turn: it sits before the current request's reference.
    transcript, _ = _hatch_message([{"role": "user", "content": '"' * 20_000}, _AWKWARD_EVENTS[3], {"role": "user", "content": "keep"}], [])
    full, _, _ = _fit_hatch_request(transcript, earlier_calls=(), policy=_context_policy(max_request_bytes=1_000_000))
    shed_size = _request_size_of(
        [
            message if index != 3 else _hatch_transcript_message(transcript.without_events(frozenset({0})))
            for index, message in enumerate(full)
        ]
    )
    policy = _context_policy(max_request_bytes=shed_size + _TRANSCRIPT_ALLOWANCE + 500)
    assert _request_size_of(full) + _TRANSCRIPT_ALLOWANCE - transcript.event_bytes()[0] > policy.max_request_bytes

    applied, record, _ = _fit_hatch_request(transcript, earlier_calls=(), policy=policy)

    assert record.shed_hatch_event_indices == (0,)
    assert _request_size_of(applied) <= policy.max_request_bytes


@pytest.mark.parametrize("gaps", [[], ["authenticated_persisted_history_not_supplied"]], ids=["no-gaps", "a-gap"])
def test_a_fitted_hatch_request_shedding_a_lone_event_never_exceeds_the_byte_ceiling(gaps: list[str]) -> None:
    """The worst case for the gap allowance: no escaping slack, and the transcript's only earlier event is shed."""
    transcript, _ = _hatch_message([{"role": "user", "content": "x" * 2_000}, _AWKWARD_EVENTS[3]], gaps)
    full, _, _ = _fit_hatch_request(transcript, earlier_calls=(), policy=_context_policy(max_request_bytes=1_000_000))
    full_bytes = _request_size_of(full)
    one_shed = full_bytes - transcript.event_bytes()[0]
    sent = 0
    for delta in range(-8, 72, 4):
        policy = _context_policy(max_request_bytes=one_shed + delta)
        try:
            applied, record, _ = _fit_hatch_request(transcript, earlier_calls=(), policy=policy)
        except PipelinePlannerError as refusal:
            assert refusal.code == "CONTEXT_BUDGET_EXHAUSTED"
            continue
        sent += 1
        assert record.shed_hatch_event_indices == (0,)
        assert _request_size_of(applied) <= policy.max_request_bytes, delta
    assert sent >= 2  # the ceilings past the allowance are fitted, not refused


def test_legacy_reference_events_are_shed_oldest_first_with_the_others() -> None:
    """Over tightening ceilings, a legacy history's shed events are always a prefix of its sheddable events."""
    transcript = legacy_history_transcript()
    sheddable = transcript.sheddable_event_indices()
    events = json.loads(transcript.provider_json)["events"]
    assert [index for index in sheddable if "content_ref" in events[index]] == [1, 3]
    full, _, _ = _fit_hatch_request(transcript, earlier_calls=(), policy=_context_policy(max_request_bytes=1_000_000))
    full_bytes = _request_size_of(full) + _TRANSCRIPT_ALLOWANCE
    sizes = transcript.event_bytes()
    seen: set[tuple[int, ...]] = set()
    for count in range(1, len(sheddable) + 1):
        ceiling = full_bytes - sum(sizes[index] for index in sheddable[:count])
        applied, record, policy = _fit_hatch_request(transcript, earlier_calls=(), policy=_context_policy(max_request_bytes=ceiling))
        assert record.shed_hatch_event_indices == sheddable[: len(record.shed_hatch_event_indices)]
        assert _request_size_of(applied) <= policy.max_request_bytes
        seen.add(record.shed_hatch_event_indices)
    assert sheddable in seen  # every event but the current request, legacy references included, was shed


def test_a_hatch_message_that_is_not_the_labelled_transcript_is_a_framework_bug() -> None:
    transcript, _ = _hatch_message(_AWKWARD_EVENTS, [])
    other, _ = _hatch_message(_AWKWARD_EVENTS[1:], [])
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "skill"},
        {"role": "user", "content": "reference"},
        _planner_request_message({"intent": "Convert the data."}),
        _hatch_transcript_message(other),
    ]

    with pytest.raises(FrameworkBugError, match="transcript"):
        _fit_planner_context_budget(
            messages=messages,
            tools=[],
            request_conversation_context=None,
            hatch_transcript_index=3,
            hatch_transcript=transcript,
            surface="hatch",
            policy=_context_policy(max_request_bytes=1_000_000),
            history=ContextBudgetHistory.empty(),
            model="test/advisor",
            earlier_calls=(),
            mark_for_cache=False,
        )


async def _hatch_run_or_refusal(
    tmp_path: Path, tool_context: ToolContext, policy: ContextBudgetPolicy
) -> tuple[_ScriptedCompletion, BufferingRecorder, PipelinePlannerError]:
    """A hatch run under ``policy``; the planner's byte budget is the same ceiling, as in production."""
    completion = _ScriptedCompletion(
        _response_with_call_id("state", "get_pipeline_state", {}),
        _response_with_call_id("sources", "list_sources", {}),
        _text_response("Please upload the input for JSON conversion."),
    )
    recorder = BufferingRecorder()
    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            intent="The latter.",
            context_policy=policy,
            budget=_budget(max_request_bytes=policy.max_request_bytes),
            model_overrides={
                "model_identifier": _UNMARKED,
                "max_discovery_turns": 1,
                "escape_hatch_model": "test/advisor",
                "escape_hatch_provider": "test-provider",
            },
        )
    return completion, recorder, caught.value


@pytest.mark.asyncio
async def test_a_dispatched_hatch_request_never_exceeds_either_ceiling(tmp_path: Path, tool_context: ToolContext) -> None:
    """Over ceilings straddling the whole hatch request: no sent request exceeds the byte maximum,
    and a request over the token setting is sent only recorded as over.

    Was: the ceilings straddled the request with one transcript event shed, and
    most were met by shedding events. Every event of this transcript is this
    turn's, so none is shed: a ceiling below the request refuses it on bytes and
    sends it over the estimate on tokens.
    """
    measured_completion, _ = await _hatch_run(tmp_path, tool_context, None, None)
    measured_hatch = measured_completion.requests[2]
    transcript = _transcript_of(measured_hatch["messages"][3]["content"])
    assert transcript.sheddable_event_indices() == ()
    whole = _sent_bytes(measured_hatch)
    deltas = (-2_000, -400, -10, 0, 10, 100, 400)
    byte_policies = [_context_policy(max_request_bytes=whole + delta) for delta in deltas]
    token_policies = [
        _context_policy(max_prompt_tokens=math.ceil((whole + delta) / _FALLBACK_RATIO), max_request_bytes=1_000_000) for delta in deltas
    ]
    policies = byte_policies + token_policies
    hatch_sent = 0
    for policy in policies:
        completion, recorder, outcome = await _hatch_run_or_refusal(tmp_path, tool_context, policy)
        # Every dispatched request is the recorded one and fits the byte maximum.
        assert len(completion.requests) == len(recorder.llm_calls)
        for request, call in zip(completion.requests, recorder.llm_calls, strict=True):
            _sent_matches_record(request, call)
            assert _sent_bytes(request) <= policy.max_request_bytes, policy
            assert call.context_budget is not None
            # Was: estimated_tokens_after <= max_prompt_tokens for every sent request. Now a request over
            # the token setting is sent and its record says so.
            over = call.context_budget.estimated_tokens_after > policy.max_prompt_tokens
            assert call.context_budget.over_estimate is over, policy
            assert call.context_budget.max_prompt_tokens == policy.max_prompt_tokens
        if type(outcome) is PlannerDeclined:
            hatch_sent += 1
            assert completion.requests[2]["model"] == "test/advisor"
            hatch_record = recorder.llm_calls[2].context_budget
            assert hatch_record is not None
            assert hatch_record.shed_hatch_event_indices == ()
            assert _sent_bytes(completion.requests[2]) == whole
        else:
            # Only the budget may refuse, only before dispatch, and only on bytes.
            assert outcome.code == "CONTEXT_BUDGET_EXHAUSTED", (policy, outcome.code)
            assert policy in byte_policies and policy.max_request_bytes < whole, policy
    # Every ceiling on tokens sends the hatch whole; every byte maximum at or above it does too.
    assert hatch_sent == len(token_policies) + sum(1 for policy in byte_policies if policy.max_request_bytes >= whole)


@pytest.mark.asyncio
async def test_a_hatch_request_whose_protected_content_cannot_fit_is_refused(tmp_path: Path, tool_context: ToolContext) -> None:
    """The calls before the hatch are sent; the hatch call cannot fit and is not dispatched.

    Was: refused after shedding every transcript event. Every event of this
    transcript is this turn's, so the whole transcript is protected and nothing
    is shed. The refusal names the largest protected component.
    """
    measured_completion, _ = await _hatch_run(tmp_path, tool_context, None, None)
    measured_hatch = measured_completion.requests[2]
    transcript = _transcript_of(measured_hatch["messages"][3]["content"])
    assert transcript.sheddable_event_indices() == ()
    protected_hatch = _sent_bytes(measured_hatch)
    earlier = max(_sent_bytes(request) for request in measured_completion.requests[:2])
    cap_bytes = (earlier + protected_hatch) // 2
    assert earlier <= cap_bytes < protected_hatch

    completion, recorder, outcome = await _hatch_run_or_refusal(tmp_path, tool_context, _context_policy(max_request_bytes=cap_bytes))

    # The refusal surfaces as itself, not as the exhaustion that engaged the hatch.
    assert outcome.code == "CONTEXT_BUDGET_EXHAUSTED"
    assert outcome.detail_codes == ("context_ceiling_bytes", "largest_component_reference")
    assert len(completion.requests) == len(recorder.llm_calls) == 2


@pytest.mark.asyncio
async def test_another_hatch_turn_failure_still_surfaces_as_the_exhaustion_that_engaged_the_hatch(
    tmp_path: Path, tool_context: ToolContext
) -> None:
    """Control: the hatch call is refused by the provider call budget, not the context budget."""
    completion = _ScriptedCompletion(
        _response_with_call_id("state", "get_pipeline_state", {}),
        _response_with_call_id("sources", "list_sources", {}),
        _text_response("Please upload the input for JSON conversion."),
    )
    recorder = BufferingRecorder()
    with pytest.raises(PipelinePlannerError) as caught:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            intent="The latter.",
            budget=_budget(max_total_provider_calls=2),
            model_overrides={
                "model_identifier": _UNMARKED,
                "max_discovery_turns": 1,
                "escape_hatch_model": "test/advisor",
                "escape_hatch_provider": "test-provider",
            },
        )

    assert caught.value.code == "DISCOVERY_EXHAUSTED"
    assert type(caught.value.__context__) is PipelinePlannerError
    assert caught.value.__context__.code == "PROVIDER_CALLS_EXHAUSTED"
    assert len(completion.requests) == len(recorder.llm_calls) == 2
