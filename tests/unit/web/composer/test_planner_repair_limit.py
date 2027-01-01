"""The repair limit is exact: a budget of N allows N repairs, then the turn ends.

The planner counts a repair in four places, one per kind of refused reply, and
each compares the count with the budget itself. Every kind is run at each limit
with replies to spare, so a planner that asked once more would show it.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.composer_planner_audit import ComposerPlannerAttemptLedTo, ComposerPlannerAttemptOutcome, ComposerPlannerCode
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.pipeline_planner import PipelinePlannerError, PlannerCustodyConfig
from elspeth.web.composer.tools._common import ToolContext
from tests.unit.web.composer.test_pipeline_planner import (
    _budget,
    _inline_pipeline,
    _pipeline,
    _pipeline_with_bogus_source_option,
    _plan,
    _response,
    _ScriptedCompletion,
    _session_context,
    _truncated_response,
)

_Reply = Callable[[Path], Any]


def _cut_off(_tmp_path: Path) -> Any:
    return _truncated_response(completion_tokens=800)


def _proposal_beside_a_read(tmp_path: Path) -> Any:
    return _response(("list_sources", {}), ("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)}))


def _no_source(tmp_path: Path) -> Any:
    pipeline = _pipeline(tmp_path)
    del pipeline["source"]
    return _response(("emit_pipeline_proposal", {"pipeline": pipeline}))


def _bad_argument(tmp_path: Path) -> Any:
    pipeline = _inline_pipeline(tmp_path)
    pipeline["source"]["inline_blob"]["filename"] = ""
    return _response(("emit_pipeline_proposal", {"pipeline": pipeline}))


def _bad_option(tmp_path: Path) -> Any:
    return _response(("emit_pipeline_proposal", {"pipeline": _pipeline_with_bogus_source_option(tmp_path)}))


_REFUSED = [
    pytest.param(_proposal_beside_a_read, ComposerPlannerAttemptOutcome.GUARD_FIRED, id="not-alone"),
    pytest.param(_no_source, ComposerPlannerAttemptOutcome.CANDIDATE_REJECTED, id="before-the-build"),
    pytest.param(_bad_argument, ComposerPlannerAttemptOutcome.ARG_ERROR, id="argument"),
    pytest.param(_bad_option, ComposerPlannerAttemptOutcome.CANDIDATE_REJECTED, id="candidate"),
]


async def _run(
    refusals: list[Any], *, limit: int, then_accept: bool, tmp_path: Path, tool_context: ToolContext, request: pytest.FixtureRequest
) -> tuple[Any, _ScriptedCompletion, BufferingRecorder]:
    engine, origin = await _session_context()
    request.addfinalizer(engine.dispose)
    accepted = _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path, session_id=origin.session_id)}))
    replies = [*refusals, accepted] if then_accept else refusals
    completion, recorder = _ScriptedCompletion(*replies), BufferingRecorder()
    outcome: Any
    try:
        outcome = await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            recorder=recorder,
            repair_budget=limit,
            budget=_budget(max_total_provider_calls=len(replies)),
            originating_message=origin,
            custody_config=PlannerCustodyConfig(
                data_dir=str(tmp_path),
                session_engine=engine,
                max_storage_per_session=1_000_000,
                secret_service=None,
                runtime_preflight=None,
            ),
            model_overrides={"timeout_seconds": 300.0, "max_composition_turns": len(replies)},
        )
    except PipelinePlannerError as error:
        outcome = error
    return outcome, completion, recorder


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 2])
@pytest.mark.parametrize("one_too_many", [False, True])
async def test_cut_answers_have_the_same_exact_limit_but_spend_no_repairs(
    limit: int, one_too_many: bool, tmp_path: Path, tool_context: ToolContext, request: pytest.FixtureRequest
) -> None:
    cut = limit + one_too_many
    outcome, completion, recorder = await _run(
        [_cut_off(tmp_path)] * cut, limit=limit, then_accept=True, tmp_path=tmp_path, tool_context=tool_context, request=request
    )

    ends = [attempt.outcome for attempt in recorder.planner_attempts]
    if one_too_many:
        assert type(outcome) is PipelinePlannerError
        assert outcome.code == ComposerPlannerCode.RESPONSE_TRUNCATED
        assert len(completion.requests) == cut
        assert ends == [ComposerPlannerAttemptOutcome.TRUNCATED] * cut
        assert recorder.planner_attempts[-1].led_to is ComposerPlannerAttemptLedTo.TERMINAL
    else:
        assert type(outcome) is not PipelinePlannerError, outcome
        assert outcome.proposal.repair_count == 0
        assert len(completion.requests) == cut + 1
        assert ends == [*[ComposerPlannerAttemptOutcome.TRUNCATED] * cut, ComposerPlannerAttemptOutcome.ACCEPTED]


@pytest.mark.asyncio
async def test_five_real_refusals_still_exhaust_repairs(tmp_path: Path, tool_context: ToolContext, request: pytest.FixtureRequest) -> None:
    outcome, completion, recorder = await _run(
        [_bad_option(tmp_path)] * 5,
        limit=4,
        then_accept=False,
        tmp_path=tmp_path,
        tool_context=tool_context,
        request=request,
    )

    assert type(outcome) is PipelinePlannerError
    assert outcome.code == ComposerPlannerCode.REPAIR_EXHAUSTED
    assert len(completion.requests) == 5
    assert [attempt.outcome for attempt in recorder.planner_attempts] == [ComposerPlannerAttemptOutcome.CANDIDATE_REJECTED] * 5


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 2])
@pytest.mark.parametrize(("refused", "kind"), _REFUSED)
async def test_the_turn_ends_when_the_last_allowed_repair_is_refused(
    refused: _Reply,
    kind: ComposerPlannerAttemptOutcome,
    limit: int,
    tmp_path: Path,
    tool_context: ToolContext,
    request: pytest.FixtureRequest,
) -> None:
    replies = [refused(tmp_path) for _ in range(limit + 3)]

    outcome, completion, recorder = await _run(
        replies, limit=limit, then_accept=False, tmp_path=tmp_path, tool_context=tool_context, request=request
    )

    assert type(outcome) is PipelinePlannerError
    assert outcome.code == ComposerPlannerCode.REPAIR_EXHAUSTED
    assert len(completion.requests) == limit + 1
    assert [attempt.outcome for attempt in recorder.planner_attempts] == [kind] * (limit + 1)
    assert [attempt.led_to for attempt in recorder.planner_attempts] == [
        *[ComposerPlannerAttemptLedTo.REPAIR] * limit,
        ComposerPlannerAttemptLedTo.TERMINAL,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("refused", "kind"), _REFUSED)
async def test_the_last_allowed_repair_can_still_succeed(
    refused: _Reply, kind: ComposerPlannerAttemptOutcome, tmp_path: Path, tool_context: ToolContext, request: pytest.FixtureRequest
) -> None:
    outcome, completion, recorder = await _run(
        [refused(tmp_path), refused(tmp_path)], limit=2, then_accept=True, tmp_path=tmp_path, tool_context=tool_context, request=request
    )

    assert type(outcome) is not PipelinePlannerError, outcome
    assert outcome.proposal.repair_count == 2
    assert len(completion.requests) == 3
    assert [attempt.outcome for attempt in recorder.planner_attempts] == [kind, kind, ComposerPlannerAttemptOutcome.ACCEPTED]
