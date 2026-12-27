from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer import tool_error_payloads
from tests.unit.web.composer.tool_dictionary.approval_cases import run_waiting_case
from tests.unit.web.composer.tool_dictionary.evidence import answer, same
from tests.unit.web.composer.tool_dictionary.instructions import instructed_arguments, instructed_decision
from tests.unit.web.composer.tool_dictionary.observations import VariantObservation
from tests.unit.web.composer.tool_dictionary.planner_cases import run_planner_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import (
    RegistrarSnapshot,
    ToolId,
)
from tests.unit.web.composer.tool_dictionary.web_cases import run_web_case

_GRAMMAR = ToolId("get_expression_grammar")
_METADATA = ToolId("set_metadata")


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


def _follow(run: VariantObservation) -> None:
    refused, following = run.steps
    assert refused.received_arguments_json is not None
    told = instructed_arguments(answer(refused), json.loads(refused.received_arguments_json))
    assert told is not None
    assert following.received_arguments_json is not None
    assert same(json.loads(following.received_arguments_json), told), "the next call is not the one that the refusal asks for"
    assert following.admitted_arguments_json is not None and answer(following)["success"] is True, (
        "the call that the refusal asks for was refused"
    )


async def _runs(live: RegistrarSnapshot, root: Path, tool: ToolId, path: str) -> tuple[VariantObservation, ...]:
    case = "root-repair"
    executions = await (run_web_case(live, tool, case) if path == "web" else run_planner_case(live, root, tool, case))
    return tuple(run.observation() for run in executions)


@pytest.mark.parametrize(
    ("answer", "sent", "told"),
    [
        ({"error": "x", "repair_instruction": "This tool takes no arguments. Call it with {}."}, {"extra": True}, {}),
        ({"error": "Tool 'a' takes no semantic arguments. Call it with {\"m\": true} exactly."}, {}, {"m": True}),
        (
            {"error": "x", "repair_instruction": "Remove unsupported root properties. Allowed properties: patch, name."},
            {"patch": {"name": "A"}, "extra": True},
            {"patch": {"name": "A"}},
        ),
        ({"error": "Tool 'set_metadata' requires a nonblank patch.name."}, {"patch": {"name": " "}}, None),
    ],
)
def test_an_instruction_is_read_from_the_refusal(answer: dict[str, Any], sent: Any, told: Any) -> None:
    assert instructed_arguments(answer, sent) == told


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "path"), [(_GRAMMAR, "web"), (_GRAMMAR, "planner"), (_METADATA, "web")])
async def test_the_call_that_a_refusal_asks_for_is_admitted(live: RegistrarSnapshot, tmp_path: Path, tool: ToolId, path: str) -> None:
    runs = await _runs(live, tmp_path, tool, path)
    stages = ("planner", "senior") if path == "planner" else (path,)
    assert {run.ref.variant_id for run in runs} == {f"{stage}.{wire}" for stage in stages for wire in ("none", "openai_strict")}
    for run in runs:
        _follow(run)
        refused, following = run.steps
        other = replace(run, steps=(refused, replace(following, received_arguments_json='{"other":1}')))
        with pytest.raises(AssertionError, match="not the one that the refusal asks for"):
            _follow(other)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["web", "planner"])
async def test_an_instruction_for_the_other_wire_does_not_pass(
    live: RegistrarSnapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    plain = "This tool takes no arguments. Call it with {}."
    monkeypatch.setattr(tool_error_payloads, "wire_argument_repair_message", lambda tool: plain)
    runs = [run for run in await _runs(live, tmp_path, _GRAMMAR, path) if run.surface.member.dialect is ToolContractDialect.OPENAI_STRICT]
    assert len(runs) == (2 if path == "planner" else 1)
    for strict in runs:
        assert strict.steps[1].received_arguments_json == "{}"
        with pytest.raises(AssertionError, match="the call that the refusal asks for was refused"):
            _follow(strict)


@pytest.mark.parametrize(
    ("message", "told"),
    [
        (
            f"Proposal {UUID(int=7)} (set_metadata) is still awaiting the user's decision. Do not retry or rephrase this change. "
            "Tell the user they must accept or reject the pending proposal first, then ask again.",
            (str(UUID(int=7)), "accept"),
        ),
        (
            f"Proposal {UUID(int=7)} (set_metadata) is still awaiting the user's decision (1 more are also pending). It can no longer be "
            "accepted because the saved pipeline changed after it was created: tell the user they must reject it first, then ask again.",
            (str(UUID(int=7)), "reject"),
        ),
        ("Try again later.", None),
    ],
)
def test_a_decision_is_read_from_the_refusal(message: str, told: tuple[str, str] | None) -> None:
    assert instructed_decision({"validation": {"errors": [{"message": message}]}}) == told


@pytest.mark.asyncio
@pytest.mark.parametrize(("moved", "verb"), [(False, "accept"), (True, "reject")])
async def test_the_edit_is_admitted_once_the_user_has_decided(live: RegistrarSnapshot, tmp_path: Path, moved: bool, verb: str) -> None:
    observed = await run_waiting_case(live, tmp_path, moved=moved)
    assert {run.ref.variant_id for run in observed} == {"staged.none", "staged.openai_strict"}

    def check(run: VariantObservation) -> None:
        waits, refused, asked = run.steps
        body = answer(refused)
        assert body["success"] is False
        assert [e["error_code"] for e in body["validation"]["errors"]] == ["approval_proposal_pending"]
        assert instructed_decision(body) == (answer(waits)["data"]["proposal_id"], verb)
        assert asked.received_arguments_json == refused.received_arguments_json
        assert asked.admitted_arguments_json is not None and answer(asked)["success"] is True, "the same call was refused again"

    for run in observed:
        check(run)
        waits, refused, asked = run.steps
        with pytest.raises(AssertionError, match="the same call was refused again"):
            check(replace(run, steps=(waits, refused, replace(asked, admitted_arguments_json=None))))
