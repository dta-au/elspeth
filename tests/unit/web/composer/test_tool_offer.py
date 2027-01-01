"""A tool call runs only when its tool was in the list sent with its provider request."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_messages import UserMessage
from elspeth.contracts.composer_planner_audit import ComposerPlannerCode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer import pipeline_planner, tool_batch
from elspeth.web.composer import service as service_module
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_record
from elspeth.web.composer.capability_skill import PLANNER_DISCOVERY_TOOL_NAMES
from elspeth.web.composer.progress import (
    convergence_progress_event,
    tool_batch_progress_event,
    tool_completed_progress_event,
    tool_started_progress_event,
)
from elspeth.web.composer.protocol import ComposerConvergenceError
from elspeth.web.composer.provider_gateway import (
    _admit_composer_llm_completion,
    _MalformedLLMResponseError,
    composer_loop_tool_definitions,
)
from elspeth.web.composer.recovery_controls import recovery_tool_definitions
from elspeth.web.composer.tool_offer import ToolOffer
from elspeth.web.composer.tools import ToolContext
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer import _helpers as composer_helpers
from tests.unit.web.composer.test_compose_loop_persistence import _text_response, _tool_batch_response
from tests.unit.web.composer.test_pipeline_planner import _budget, _plan, _response, _response_with_call_id, _ScriptedCompletion
from tests.unit.web.composer.test_pipeline_planner import _text_response as _planner_text_response
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_dictionary.instructions import instructed_tools

_stub_advisor_end_gate_clean = composer_helpers._stub_advisor_end_gate_clean

_NONE = ToolContractDialect.NONE
_INVENTED = "this_tool_does_not_exist"
_REFUSED_ARGUMENTS = {"_redaction_status": "tool_not_offered"}


def _loop_tools(*, without: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    return [tool for tool in composer_loop_tool_definitions(_NONE) if tool["function"]["name"] not in without]


def _names(tools: list[dict[str, Any]]) -> tuple[str, ...]:
    return tuple(tool["function"]["name"] for tool in tools)


def _assert_stored_as_refused(invocation: Any) -> None:
    """The stored call has the one marker, and its result says what the row beside it says."""
    assert json.loads(invocation.arguments_canonical) == _REFUSED_ARGUMENTS
    content, stored = redacted_tool_invocation_content_and_record(invocation)
    assert json.loads(stored.arguments_canonical) == _REFUSED_ARGUMENTS
    assert stored.error_category == "tool_not_offered" and stored.result_canonical is not None
    assert json.loads(stored.result_canonical) == json.loads(content)
    assert json.loads(content)["error_category"] == "tool_not_offered"


def _refusal_of(offer: tuple[str, ...]) -> dict[str, object]:
    return {
        "success": False,
        # Written out: a model acts on these words, so that a change of them has to be meant.
        "error_code": "tool_not_offered",
        "error": "This tool was not offered in this request. Nothing ran and nothing changed.",
        "repair_instruction": "Call only a tool offered in this request: " + ", ".join(offer) + ".",
    }


# ---------------------------------------------------------------------------
# The offer itself
# ---------------------------------------------------------------------------


def test_offer_admits_exactly_the_names_that_were_sent() -> None:
    offer = ToolOffer.from_sent_tools(_loop_tools(without=frozenset({"list_sources"})))

    assert offer.admits("list_sinks")
    assert not offer.admits("list_sources")
    # Exact comparison: no trimming, re-casing or prefix handling.
    assert not offer.admits("List_Sinks") and not offer.admits(" list_sinks") and not offer.admits("functions.list_sinks")
    assert not offer.admits(_INVENTED)
    assert ToolOffer.from_sent_tools(None).names == () == ToolOffer.from_sent_tools([]).names


@pytest.mark.parametrize(
    "tools",
    [["list_sources"], [{"name": "list_sources"}], [{"function": "list_sources"}], [{"function": {"name": 7}}], [{"function": {}}]],
)
def test_a_sent_list_that_cannot_be_read_yields_no_offer(tools: list[object]) -> None:
    with pytest.raises(AuditIntegrityError, match="does not name its function"):
        ToolOffer.from_sent_tools(tools)


def test_refusal_names_the_offered_tools_and_never_the_name_received() -> None:
    offer = ToolOffer(("list_sinks", "handoff_to_user"))

    assert offer.refusal_payload() == _refusal_of(("list_sinks", "handoff_to_user"))
    assert offer.refusal().code == "tool_not_offered"
    assert offer.refusal().category is ToolArgumentErrorCategory.TOOL_NOT_OFFERED
    assert ToolOffer(()).refusal_payload()["repair_instruction"] == "No tools are offered in this request. Reply in text."


def test_refusal_size_does_not_depend_on_anything_but_the_offer() -> None:
    names = _names(_loop_tools())
    payload = ToolOffer(names).refusal_payload()

    assert set(payload) == {"success", "error_code", "error", "repair_instruction"}
    assert len(json.dumps(payload)) == len(json.dumps(_refusal_of(names))) < 2048


def test_offer_refuses_a_malformed_name_list() -> None:
    with pytest.raises(AuditIntegrityError):
        ToolOffer(("list_sinks", "list_sinks"))
    with pytest.raises(AuditIntegrityError):
        ToolOffer(("",))


# ---------------------------------------------------------------------------
# Freeform loop
# ---------------------------------------------------------------------------


async def _run_loop(
    calls: list[tuple[str, str, dict[str, Any]]],
    *,
    sent: list[dict[str, Any]] | None = None,
    then: tuple[str, str, dict[str, Any]] | None = None,
) -> tuple[Any, list[str], list[dict[str, Any]]]:
    service, session_id = composer_helpers._composer_service_with_session(create_catalog_service(), composer_helpers._make_settings())
    requests: list[dict[str, Any]] = []

    async def completion(messages: Any, tools: Any, **kwargs: Any) -> Any:
        requests.append({"messages": messages, "tools": tools})
        if len(requests) == 2 and then is not None:
            return _admit_composer_llm_completion(_tool_batch_response(then))
        if len(requests) > 1:
            return _text_response("Which data source should the pipeline use?")
        return _admit_composer_llm_completion(_tool_batch_response(*calls))

    with (
        patch.object(service._provider_gateway, "_call_llm", new=completion),
        patch.object(service_module, "composer_loop_tool_definitions", return_value=sent if sent is not None else _loop_tools()),
        patch.object(tool_batch, "execute_tool", wraps=tool_batch.execute_tool) as handlers,
        patch.object(tool_batch, "prepare_cacheable_discovery", wraps=tool_batch.prepare_cacheable_discovery) as cached,
    ):
        result = await service._run_one_turn_for_test(session_id=session_id, initial_state=_empty_state())
    ran = [call.args[0] for call in handlers.call_args_list] + [call.args[0] for call in cached.call_args_list]
    return result, ran, requests


def _tool_feedback(request: dict[str, Any], call_id: str) -> dict[str, object]:
    rows = [message for message in request["messages"] if message["role"] == "tool" and message["tool_call_id"] == call_id]
    assert len(rows) == 1
    content = rows[0]["content"]
    return json.loads(content if type(content) is str else "".join(part["text"] for part in content))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stub_advisor_end_gate_clean")
async def test_loop_refuses_a_registered_tool_that_its_request_did_not_offer() -> None:
    sent = _loop_tools(without=frozenset({"list_sources"}))
    result, ran, requests = await _run_loop(
        [("call_omitted", "list_sources", {}), ("call_offered", "get_pipeline_state", {})],
        sent=sent,
    )

    assert _names(requests[0]["tools"]) == _names(sent) and "list_sources" not in _names(sent)
    # Nothing of the refused call ran; the offered call beside it did.
    assert "list_sources" not in ran and "get_pipeline_state" in ran
    refused, offered = result.tool_outcomes_for_assertion
    assert refused.response is None and refused.error_class == "ToolArgumentError"
    assert refused.error_category is ToolArgumentErrorCategory.TOOL_NOT_OFFERED
    assert refused.pre_version == refused.post_version
    assert refused.strict_sent is None and refused.wire_conformant is None
    assert offered.response.success
    # The turn went on: the next request carries the answer, which names the offer.
    assert len(requests) == 2
    assert _tool_feedback(requests[1], "call_omitted") == _refusal_of(_names(sent))
    invocation = next(item for item in result.tool_invocations if item.tool_call_id == "call_omitted")
    assert invocation.status is ComposerToolStatus.ARG_ERROR
    assert invocation.error_category is ToolArgumentErrorCategory.TOOL_NOT_OFFERED
    assert invocation.version_before == 1 and invocation.version_after is None and invocation.admission is None
    _assert_stored_as_refused(invocation)
    assert json.loads(invocation.result_canonical) == _refusal_of(_names(sent))
    stored = json.loads(result.persisted_tool_row_content[0])
    assert stored["error_category"] == "tool_not_offered" and "list_sinks" not in json.dumps(stored)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stub_advisor_end_gate_clean")
async def test_loop_gives_a_name_that_does_not_exist_the_same_refusal() -> None:
    result, ran, requests = await _run_loop([("call_unknown", _INVENTED, {"note": "canary-value"})])

    assert ran == [] and len(requests) == 2
    (refused,) = result.tool_outcomes_for_assertion
    assert refused.error_category is ToolArgumentErrorCategory.TOOL_NOT_OFFERED
    feedback = _tool_feedback(requests[1], "call_unknown")
    assert feedback == _refusal_of(_names(_loop_tools()))
    assert _INVENTED not in json.dumps(feedback)
    (invocation,) = result.tool_invocations
    assert invocation.status is ComposerToolStatus.ARG_ERROR
    _assert_stored_as_refused(invocation)
    (assistant_call,) = result.persisted_assistant_tool_calls
    assert json.loads(assistant_call["function"]["arguments"]) == _REFUSED_ARGUMENTS
    assert "canary-value" not in repr(result.persisted_assistant_tool_calls) + "".join(result.persisted_tool_row_content)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stub_advisor_end_gate_clean")
async def test_loop_runs_a_tool_its_request_offered() -> None:
    """Control for the refusals above: the same call, offered, runs."""
    result, ran, requests = await _run_loop([("call_offered", "list_sources", {})])

    assert "list_sources" in ran and len(requests) == 2
    (outcome,) = result.tool_outcomes_for_assertion
    assert outcome.error_class is None and outcome.response.success


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stub_advisor_end_gate_clean")
async def test_loop_runs_a_tool_that_the_refusal_names() -> None:
    """The refusal is read in the next request, so that this one has to offer the tools that the refusal lists."""
    _, ran, requests = await _run_loop([("call_unknown", _INVENTED, {})], then=("call_told", "list_sources", {}))

    told = instructed_tools(_tool_feedback(requests[1], "call_unknown"))
    assert told == _names(requests[1]["tools"]) and "list_sources" in told
    # A read that can be cached is prepared once and then run once.
    assert ran == ["list_sources", "list_sources"] and _tool_feedback(requests[2], "call_told")["success"] is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stub_advisor_end_gate_clean")
async def test_loop_does_not_dispatch_a_completion_that_carries_no_offer() -> None:
    service, session_id = composer_helpers._composer_service_with_session(create_catalog_service(), composer_helpers._make_settings())

    async def without_offer(*args: Any, **kwargs: Any) -> Any:
        return _admit_composer_llm_completion(_tool_batch_response(("call_1", "list_sources", {})))

    with (
        patch.object(service._provider_gateway, "_call_llm_with_audit", new=without_offer),
        patch.object(tool_batch, "prepare_cacheable_discovery", wraps=tool_batch.prepare_cacheable_discovery) as cached,
        pytest.raises(AuditIntegrityError, match="without the offer of its provider request"),
    ):
        await service._run_one_turn_for_test(session_id=session_id, initial_state=_empty_state())
    assert cached.call_count == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stub_advisor_end_gate_clean")
@pytest.mark.parametrize("name", _names(_loop_tools()))
async def test_loop_refuses_every_tool_when_its_request_did_not_offer_it(name: str) -> None:
    sent = _loop_tools(without=frozenset({name}))
    result, ran, requests = await _run_loop([("call_omitted", name, {})], sent=sent)

    assert ran == [] and len(requests) == 2
    (invocation,) = result.tool_invocations
    assert invocation.error_category is ToolArgumentErrorCategory.TOOL_NOT_OFFERED
    assert _tool_feedback(requests[1], "call_omitted") == _refusal_of(_names(sent))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stub_advisor_end_gate_clean")
async def test_loop_progress_reports_no_work_for_a_refused_call() -> None:
    events: list[Any] = []

    async def record(progress: Any, event: Any) -> None:
        events.append(event)

    with patch.object(tool_batch, "emit_progress", new=record):
        await _run_loop([("call_unknown", _INVENTED, {})])
        assert events == []
        await _run_loop([("call_unknown", _INVENTED, {}), ("call_offered", "list_sources", {})])
    assert events[0] == tool_batch_progress_event(("list_sources",))
    assert tool_batch_progress_event((_INVENTED,)) not in events and tool_started_progress_event(_INVENTED) not in events


@pytest.mark.asyncio
async def test_loop_that_only_calls_tools_outside_the_offer_ends_at_the_request_deadline() -> None:
    """The deadline ends such a turn. Neither turn budget counts a refused call against a cap."""
    service, session_id = composer_helpers._composer_service_with_session(
        create_catalog_service(), composer_helpers._make_settings(composer_max_discovery_turns=2, composer_max_composition_turns=2)
    )
    loop = asyncio.get_running_loop()
    clock, passed = loop.time, 0.0
    requests: list[Any] = []

    async def completion(messages: Any, tools: Any, **kwargs: Any) -> Any:
        nonlocal passed
        requests.append(messages)
        if len(requests) == 12:
            passed = 1000.0
        return _admit_composer_llm_completion(_tool_batch_response((f"call_{len(requests)}", _INVENTED, {})))

    with (
        patch.object(loop, "time", new=lambda: clock() + passed),
        patch.object(service._provider_gateway, "_call_llm", new=completion),
        pytest.raises(ComposerConvergenceError) as ended,
    ):
        await service._run_one_turn_for_test(session_id=session_id, initial_state=_empty_state())

    assert len(requests) == 12
    assert ended.value.budget_exhausted == "timeout" and ended.value.partial_state is None
    assert "ran out of time" in str(ended.value) and _INVENTED not in str(ended.value)
    shown = convergence_progress_event(budget_exhausted=ended.value.budget_exhausted, reason=ended.value.reason)
    assert shown.headline == "The composer timed out before producing a final answer."
    # No system hint repeats the received name: each request adds the model's own call and the refusal.
    hints = [message for message in requests[-1] if message["role"] == "user" and "[ELSPETH-SYSTEM-HINT]" in str(message["content"])]
    assert hints == []


async def _gateway_completion(tools: list[dict[str, Any]], response: Any) -> Any:
    service, _session_id = composer_helpers._composer_service_with_session(create_catalog_service(), composer_helpers._make_settings())

    async def completion(messages: Any, sent_tools: Any, **kwargs: Any) -> Any:
        return _text_response("Done.") if response is None else _admit_composer_llm_completion(response)

    with patch.object(service._provider_gateway, "_call_llm", new=completion):
        return await service._provider_gateway._call_llm_with_audit(
            [UserMessage("Build a pipeline.")], tools, timeout=5.0, recorder=BufferingRecorder()
        )


@pytest.mark.asyncio
async def test_gateway_binds_each_completion_to_the_list_its_request_sent() -> None:
    narrowed = _loop_tools(without=frozenset({"list_sources", "handoff_to_user", "restore_parked_graph"}))

    full = await _gateway_completion(_loop_tools(), None)
    narrow = await _gateway_completion(narrowed, None)

    assert full.offer == ToolOffer(_names(_loop_tools()))
    assert narrow.offer == ToolOffer(_names(narrowed))


@pytest.mark.asyncio
async def test_gateway_does_not_honour_a_recovery_control_its_request_did_not_offer() -> None:
    narrowed = _loop_tools(without=frozenset({"handoff_to_user", "restore_parked_graph"}))
    handoff = _tool_batch_response(("call_handoff", "handoff_to_user", {"action": "park", "message": "Stopping here."}))

    withheld = await _gateway_completion(narrowed, handoff)

    # The call stays an ordinary call of the answer, which the dispatcher refuses by the same offer.
    assert withheld.recovery_intent is None and not withheld.offer.admits("handoff_to_user")
    assert [call.function.name for call in withheld.tool_batch.calls] == ["handoff_to_user"]


@pytest.mark.asyncio
async def test_reply_stage_offer_runs_no_other_tool() -> None:
    with pytest.raises(_MalformedLLMResponseError, match="Reply stage requires text or a terminal recovery control"):
        await _gateway_completion(recovery_tool_definitions(_NONE), _tool_batch_response(("call_1", "list_sources", {})))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_stub_advisor_end_gate_clean")
async def test_recovery_only_offer_before_the_last_chance_keeps_its_refusal() -> None:
    """Removing the last-chance condition would misreport this malformed batch as budget exhaustion."""
    with pytest.raises(_MalformedLLMResponseError, match="Reply stage requires text"):
        await _run_loop([("call_1", "list_sources", {})], sent=recovery_tool_definitions(_NONE))
    with pytest.raises(_MalformedLLMResponseError, match="Reply stage requires text"):
        await _run_loop([], sent=recovery_tool_definitions(_NONE))
    with pytest.raises(_MalformedLLMResponseError, match="Reply stage requires text") as refused:
        await _gateway_completion(recovery_tool_definitions(_NONE), composer_helpers._make_llm_response(content=""))
    assert refused.value.empty_reply is not None and refused.value.rejected_reply_calls == 0


# ---------------------------------------------------------------------------
# Planner (primary and senior turns share this dispatch)
# ---------------------------------------------------------------------------


def _narrowed_policy(without: str) -> pipeline_planner.PlannerDiscoveryPolicy:
    return pipeline_planner.PlannerDiscoveryPolicy(
        manifest=pipeline_planner.PlannerInformationManifest(supplied=frozenset()),
        discovery_tool_names=tuple(name for name in PLANNER_DISCOVERY_TOOL_NAMES if name != without),
        unresolved_classes=(),
    )


async def _run_planner(
    tmp_path: Path,
    tool_context: ToolContext,
    *responses: Any,
    without: str | None = None,
    max_tool_calls: int = 3,
) -> tuple[_ScriptedCompletion, BufferingRecorder, list[str], pipeline_planner.PipelinePlannerError]:
    completion = _ScriptedCompletion(*responses, _planner_text_response("I cannot propose a change."))
    recorder = BufferingRecorder()
    ran: list[str] = []
    execute = pipeline_planner.execute_discovery_tool_with_context

    def observe(tool_name: str, *args: Any, **kwargs: Any) -> Any:
        ran.append(tool_name)
        return execute(tool_name, *args, **kwargs)

    with (
        patch.object(pipeline_planner, "execute_discovery_tool_with_context", new=observe),
        patch.object(
            pipeline_planner.PlannerDiscoveryPolicy,
            "initial",
            return_value=_narrowed_policy(without) if without is not None else _narrowed_policy(""),
        ),
        pytest.raises(pipeline_planner.PipelinePlannerError) as terminal,
    ):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            information_aware=True,
            model_overrides={"max_tool_calls_per_turn": max_tool_calls},
        )
    return completion, recorder, ran, terminal.value


def _planner_feedback(request: dict[str, Any], call_id: str) -> dict[str, object]:
    rows = [message for message in request["messages"] if message["role"] == "tool" and message["tool_call_id"] == call_id]
    assert len(rows) == 1
    content = rows[0]["content"]
    return json.loads(content if type(content) is str else "".join(part["text"] for part in content))


@pytest.mark.asyncio
async def test_planner_refuses_a_discovery_tool_its_request_did_not_offer(tmp_path: Path, tool_context: ToolContext) -> None:
    completion, recorder, ran, terminal = await _run_planner(
        tmp_path, tool_context, _response(("list_sources", {}), ("list_sinks", {})), without="list_sources"
    )

    offered = _names(completion.requests[0]["tools"])
    assert "list_sources" not in offered and "list_sinks" in offered
    # The call outside the offer ran nothing; the offered call in the same answer ran.
    assert ran == ["list_sinks"]
    # Planning went on to a second request, which carries the refusal and ends by the model's own choice.
    assert len(completion.requests) == 2 and terminal.planner_code is ComposerPlannerCode.DECLINED
    assert _planner_feedback(completion.requests[1], "call-1") == _refusal_of(offered)
    assert _planner_feedback(completion.requests[1], "call-2")["success"] is True
    refused = next(item for item in recorder.invocations if item.tool_call_id == "call-1")
    assert refused.status is ComposerToolStatus.ARG_ERROR
    assert refused.error_category is ToolArgumentErrorCategory.TOOL_NOT_OFFERED
    assert refused.version_after is None and refused.admission is None
    assert refused.strict_sent is None and refused.wire_conformant is None
    assert json.loads(refused.result_canonical) == _refusal_of(offered)
    ran_record = next(item for item in recorder.invocations if item.tool_call_id == "call-2")
    assert ran_record.status is ComposerToolStatus.SUCCESS


@pytest.mark.asyncio
async def test_planner_runs_a_tool_that_the_refusal_names(tmp_path: Path, tool_context: ToolContext) -> None:
    """The refusal is read in the next request, so that this one has to offer the tools that the refusal lists."""
    completion, _, ran, terminal = await _run_planner(
        tmp_path,
        tool_context,
        _response_with_call_id("call-unknown", _INVENTED, {}),
        _response_with_call_id("call-told", "list_sinks", {}),
    )

    told = instructed_tools(_planner_feedback(completion.requests[1], "call-unknown"))
    assert told == _names(completion.requests[1]["tools"]) and "list_sinks" in told
    assert ran == ["list_sinks"] and _planner_feedback(completion.requests[2], "call-told")["success"] is True
    assert terminal.planner_code is ComposerPlannerCode.DECLINED


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [_INVENTED, "upsert_node"], ids=["nonexistent", "not_a_planner_tool"])
async def test_planner_refuses_any_other_name_and_planning_continues(tmp_path: Path, tool_context: ToolContext, name: str) -> None:
    completion, recorder, ran, terminal = await _run_planner(tmp_path, tool_context, _response((name, {"id": "node"})))

    offered = _names(completion.requests[0]["tools"])
    assert name not in offered and ran == []
    assert len(completion.requests) == 2 and terminal.planner_code is ComposerPlannerCode.DECLINED
    feedback = _planner_feedback(completion.requests[1], "call-1")
    assert feedback == _refusal_of(offered) and _INVENTED not in json.dumps(feedback)
    (refused,) = recorder.invocations
    assert refused.status is ComposerToolStatus.ARG_ERROR
    assert refused.error_category is ToolArgumentErrorCategory.TOOL_NOT_OFFERED
    _assert_stored_as_refused(refused)


@pytest.mark.asyncio
async def test_planner_does_not_send_a_list_without_its_proposal_or_recovery_tools(tmp_path: Path, tool_context: ToolContext) -> None:
    build = pipeline_planner.planner_tool_definitions
    for missing in ("emit_pipeline_proposal", "handoff_to_user", "restore_parked_graph"):

        def lacking(policy: Any = None, *, dialect: ToolContractDialect, missing: str = missing) -> list[dict[str, Any]]:
            return [tool for tool in build(policy, dialect=dialect) if tool["function"]["name"] != missing]

        completion = _ScriptedCompletion(_planner_text_response("I cannot propose a change."))
        with (
            patch.object(pipeline_planner, "planner_tool_definitions", new=lacking),
            pytest.raises(AuditIntegrityError, match="lacks its proposal or recovery tools"),
        ):
            await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion)
        assert completion.requests == []


async def _run_planner_out(tmp_path: Path, tool_context: ToolContext, *responses: Any) -> tuple[_ScriptedCompletion, str]:
    completion = _ScriptedCompletion(*responses)
    with pytest.raises(pipeline_planner.PipelinePlannerError) as terminal:
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            budget=_budget(max_total_provider_calls=20),
            model_overrides={"max_discovery_turns": 8, "escape_hatch_model": None},
        )
    return completion, terminal.value.code


def _hints(request: dict[str, Any]) -> list[str]:
    return [str(m["content"]) for m in request["messages"] if m["role"] == "user" and "[ELSPETH-SYSTEM-HINT]" in str(m["content"])]


@pytest.mark.asyncio
async def test_planner_ends_after_six_identical_calls_outside_the_offer(tmp_path: Path, tool_context: ToolContext) -> None:
    completion, code = await _run_planner_out(tmp_path, tool_context, *[_response((_INVENTED, {})) for _ in range(12)])

    assert code == ComposerPlannerCode.DISCOVERY_CYCLE.value and len(completion.requests) == 6
    # The repeat hint quotes a tool name, so a refused name earns none.
    assert [_hints(request) for request in completion.requests] == [[]] * 6


@pytest.mark.asyncio
async def test_planner_counts_identical_refused_calls_of_one_answer_once(tmp_path: Path, tool_context: ToolContext) -> None:
    six = _response(*[(_INVENTED, {})] * 6)
    completion, recorder, ran, terminal = await _run_planner(tmp_path, tool_context, six, max_tool_calls=6)

    # The model reads all six refusals and ends planning by its own choice.
    assert ran == [] and len(recorder.invocations) == 6
    assert len(completion.requests) == 2 and terminal.planner_code is ComposerPlannerCode.DECLINED
    offered = _names(completion.requests[0]["tools"])
    assert [_planner_feedback(completion.requests[1], f"call-{n}") for n in range(1, 7)] == [_refusal_of(offered)] * 6

    # Over several answers the limit stays: the sixth answer ends planning.
    repeated, code = await _run_planner_out(tmp_path, tool_context, *[_response(*[(_INVENTED, {})] * 3) for _ in range(12)])
    assert code == ComposerPlannerCode.DISCOVERY_CYCLE.value and len(repeated.requests) == 6


@pytest.mark.asyncio
async def test_planner_gives_an_offered_tool_the_repeat_hint(tmp_path: Path, tool_context: ToolContext) -> None:
    """Control for the missing hint above."""
    completion, code = await _run_planner_out(tmp_path, tool_context, *[_response(("list_sources", {"bad": 1})) for _ in range(12)])

    assert code == ComposerPlannerCode.DISCOVERY_CYCLE.value and len(completion.requests) == 6
    assert len(_hints(completion.requests[3])) == 1 and "`list_sources`" in _hints(completion.requests[3])[0]


@pytest.mark.asyncio
async def test_planner_ends_changing_calls_outside_the_offer_at_the_discovery_budget(tmp_path: Path, tool_context: ToolContext) -> None:
    completion, code = await _run_planner_out(tmp_path, tool_context, *[_response((f"{_INVENTED}_{n}", {})) for n in range(12)])

    assert code == ComposerPlannerCode.DISCOVERY_EXHAUSTED.value and len(completion.requests) == 9
    assert _hints(completion.requests[-1]) == []


@pytest.mark.asyncio
async def test_planner_progress_reports_no_work_for_a_refused_call(tmp_path: Path, tool_context: ToolContext) -> None:
    events: list[Any] = []

    async def record(progress: Any, event: Any) -> None:
        events.append(event)

    with patch.object(pipeline_planner, "emit_progress", new=record):
        await _run_planner(tmp_path, tool_context, _response((_INVENTED, {}), ("list_sources", {})))
    assert tool_batch_progress_event(("list_sources",)) in events and tool_started_progress_event("list_sources") in events
    assert tool_batch_progress_event((_INVENTED,)) not in events and tool_started_progress_event(_INVENTED) not in events
    assert tool_completed_progress_event("list_sources", True) in events
    assert tool_completed_progress_event(_INVENTED, False) not in events


@pytest.mark.asyncio
async def test_planner_runs_a_discovery_tool_its_request_offered(tmp_path: Path, tool_context: ToolContext) -> None:
    """Control for the refusals above."""
    completion, recorder, ran, _terminal = await _run_planner(tmp_path, tool_context, _response(("list_sources", {})))

    assert ran == ["list_sources"] and len(completion.requests) == 2
    assert recorder.invocations[0].status is ComposerToolStatus.SUCCESS


@pytest.mark.asyncio
async def test_planner_judges_each_answer_by_the_list_of_its_own_request(tmp_path: Path, tool_context: ToolContext) -> None:
    """The offer is rebuilt for every request; each answer is held to the one it was given."""
    policies = iter(("list_sources", "list_sinks"))
    build = pipeline_planner.planner_tool_definitions

    def changing(policy: Any = None, *, dialect: ToolContractDialect) -> list[dict[str, Any]]:
        return build(_narrowed_policy(next(policies, "")), dialect=dialect)

    with patch.object(pipeline_planner, "planner_tool_definitions", new=changing):
        completion, recorder, ran, _terminal = await _run_planner(
            tmp_path,
            tool_context,
            _response_with_call_id("first", "list_sinks", {}),
            _response(("list_sinks", {}), ("list_sources", {})),
        )

    first, second = _names(completion.requests[0]["tools"]), _names(completion.requests[1]["tools"])
    assert "list_sources" not in first and "list_sinks" in first
    assert "list_sinks" not in second and "list_sources" in second
    assert ran == ["list_sinks", "list_sources"]
    statuses = [(item.tool_name, item.status, item.error_category) for item in recorder.invocations]
    assert statuses == [
        ("list_sinks", ComposerToolStatus.SUCCESS, None),
        ("list_sinks", ComposerToolStatus.ARG_ERROR, ToolArgumentErrorCategory.TOOL_NOT_OFFERED),
        ("list_sources", ComposerToolStatus.SUCCESS, None),
    ]
    assert _planner_feedback(completion.requests[2], "call-1") == _refusal_of(second)


# ---------------------------------------------------------------------------
# Composer MCP: the advertised list and the names it runs
# ---------------------------------------------------------------------------


def test_mcp_runs_exactly_the_names_it_advertises() -> None:
    from elspeth.composer_mcp import server

    advertised = {definition["name"] for definition in server._build_tool_defs()}

    assert advertised == server._SESSION_TOOL_NAMES | server._COMPOSER_TOOL_NAMES
    assert "list_blobs" not in advertised and _INVENTED not in advertised
