"""What a refusal tells the caller to do is admitted if the caller does exactly that."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from elspeth.web.composer import tool_error_payloads
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import SurfaceCapability
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ProofCell, RequirementKind, Scenario
from tests.unit.web.composer.tool_dictionary.approval_cases import run_waiting_case
from tests.unit.web.composer.tool_dictionary.claim_rules import (
    DECIDED_FIRST,
    INSTRUCTED,
    Facet,
    Ground,
    decision_followed,
    instruction_followed,
)
from tests.unit.web.composer.tool_dictionary.claim_samples import altered
from tests.unit.web.composer.tool_dictionary.evidence import Run, decode_runs
from tests.unit.web.composer.tool_dictionary.instructions import instructed_arguments, instructed_decision
from tests.unit.web.composer.tool_dictionary.observations import REVISION, case_bytes
from tests.unit.web.composer.tool_dictionary.planner_cases import run_planner_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.web_cases import run_web_case

_GRAMMAR = ToolId("get_expression_grammar")
_METADATA = ToolId("set_metadata")


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


async def _runs(live: RegistrarSnapshot, root: Path, tool: ToolId, path: str) -> tuple[Run, ...]:
    case = "root-repair"
    executions = await (run_web_case(live, tool, case) if path == "web" else run_planner_case(live, root, tool, case))
    return decode_runs(case_bytes(tool, case, REVISION, tuple(run.observation() for run in executions)), tool, case)


def _follow(live: RegistrarSnapshot, run: Run) -> Any:
    tool = run.ref.tool
    cell = ProofCell(tool, run.surface, SurfaceCapability.CALLABLE, RequirementKind.REFUSAL, Scenario.REVIEWED, (INSTRUCTED,))
    return instruction_followed(run, cell, Ground(live, tool.value, None))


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
    assert all(_follow(live, run) is Facet.SHOWN for run in runs)
    # A run whose next call is another one contradicts the claim that the instruction is the way on.
    for run in runs:
        (other,) = altered((run,), run.ref.case_id, run.ref.variant_id, lambda step: step.update(received={"other": 1}), call=1)
        with pytest.raises(AssertionError, match="not the one that the refusal asks for"):
            _follow(live, other)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["web", "planner"])
async def test_an_instruction_for_the_other_wire_does_not_pass(
    live: RegistrarSnapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    plain = "This tool takes no arguments. Call it with {}."
    monkeypatch.setattr(tool_error_payloads, "wire_argument_repair_message", lambda tool: plain)
    runs = [run for run in await _runs(live, tmp_path, _GRAMMAR, path) if run.strict]
    assert len(runs) == (2 if path == "planner" else 1)
    for strict in runs:
        assert strict.steps[1].received == {}
        with pytest.raises(AssertionError, match="the call that the refusal asks for was refused"):
            _follow(live, strict)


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
    case = "waiting-moved" if moved else "waiting"
    observed = await run_waiting_case(live, tmp_path, moved=moved)
    runs = decode_runs(case_bytes(_METADATA, case, REVISION, observed), _METADATA, case)
    assert {run.ref.variant_id for run in runs} == {"staged.none", "staged.openai_strict"}

    def shown(run: Run) -> list[str]:
        cells = (
            ProofCell(_METADATA, run.surface, SurfaceCapability.STAGEABLE, RequirementKind.REFUSAL, Scenario.REVIEWED, (subject,))
            for subject in DECIDED_FIRST
        )
        return [cell.subject[0] for cell in cells if decision_followed(run, cell, Ground(live, _METADATA.value, None)) is Facet.SHOWN]

    for run in runs:
        assert shown(run) == [f"the user {verb}s first"]
        (again,) = altered((run,), case, run.ref.variant_id, lambda step: step.update(admitted=None), call=2)
        with pytest.raises(AssertionError, match="the same call was refused again"):
            shown(again)
