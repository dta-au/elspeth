"""The record of a planner attempt says why it names nothing for a call that the planner could not read."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from elspeth.contracts.composer_audit import ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttemptOutcome, ComposerPlannerInformationClass
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.pipeline_planner import PipelinePlannerError
from elspeth.web.composer.tools._common import ToolContext
from tests.unit.web.composer.test_pipeline_planner import _plan, _response, _ScriptedCompletion, _text_response

_NO_ARGUMENTS = {"_elspeth_no_arguments": True}
_READ = ("get_expression_grammar", _NO_ARGUMENTS)
_BROKEN = ("get_expression_grammar", {"extra": True})
_NOT_OFFERED = ("a_name_outside_the_offer", {"id": "node"})
_ENVELOPE, _OFFER = "invalid_wire_envelope", "tool_not_offered"


async def _first_turn(tmp_path: Path, tool_context: ToolContext, *calls: tuple[str, dict[str, Any]]) -> tuple[BufferingRecorder, list[Any]]:
    """Plan with a strict provider that makes ``calls`` in its first answer and then declines."""
    recorder = BufferingRecorder()
    with capture_logs() as logs, pytest.raises(PipelinePlannerError):
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=_ScriptedCompletion(_response(*calls), _text_response("I cannot propose a change.")),
            recorder=recorder,
            information_aware=True,
            model_overrides={
                "tool_contract_dialect": ToolContractDialect.OPENAI_STRICT,
                "model_identifier": "openrouter/deepseek/deepseek-v4.1-flash",
                "max_tool_calls_per_turn": 3,
            },
        )
    return recorder, logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "code", "category"),
    [
        (_BROKEN, _ENVELOPE, ToolArgumentErrorCategory.WIRE_ENVELOPE),
        (_NOT_OFFERED, _OFFER, ToolArgumentErrorCategory.TOOL_NOT_OFFERED),
    ],
    ids=["wire-form", "outside-the-offer"],
)
async def test_an_attempt_that_names_nothing_carries_the_code_of_the_refusal(
    tmp_path: Path, tool_context: ToolContext, call: tuple[str, dict[str, Any]], code: str, category: ToolArgumentErrorCategory
) -> None:
    recorder, logs = await _first_turn(tmp_path, tool_context, call)

    (invocation,) = recorder.invocations
    assert invocation.status is ComposerToolStatus.ARG_ERROR and invocation.error_category is category
    attempt, last = recorder.planner_attempts
    assert attempt.outcome is ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED
    assert attempt.requested_information == attempt.new_information == ()
    assert attempt.rejection_codes == (code,)
    assert last.rejection_codes == ()
    (summary,) = (entry for entry in logs if entry["event"] == "composer.planner_summary")
    assert summary["rejection_history"] == [{"attempt": 1, "outcome": "discovery_executed", "codes": [code]}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("calls", "codes"),
    [
        ((_READ,), ()),
        ((_READ, _BROKEN), (_ENVELOPE,)),
        ((_NOT_OFFERED, _BROKEN, _BROKEN), (_ENVELOPE, _OFFER)),
    ],
    ids=["read", "read-beside-a-refusal", "each-code-once"],
)
async def test_an_attempt_names_what_was_read_beside_the_codes_of_what_was_not(
    tmp_path: Path, tool_context: ToolContext, calls: tuple[tuple[str, dict[str, Any]], ...], codes: tuple[str, ...]
) -> None:
    recorder, _ = await _first_turn(tmp_path, tool_context, *calls)

    attempt = recorder.planner_attempts[0]
    asked = (ComposerPlannerInformationClass.EXPRESSION_GRAMMAR,) if _READ in calls else ()
    assert len(recorder.invocations) == len(calls)
    assert attempt.requested_information == asked and attempt.rejection_codes == codes
