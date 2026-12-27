"""Send one completely filled envelope down each path and compare what the caller receives."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tools import _dispatch
from elspeth.web.composer.tools._common import ToolResult
from tests.unit.web.composer.tool_dictionary import mcp_cases
from tests.unit.web.composer.tool_dictionary.carried_envelope import filled_paths, filled_result, shown_envelope
from tests.unit.web.composer.tool_dictionary.evidence import decode_runs
from tests.unit.web.composer.tool_dictionary.mcp_cases import run_mcp_case
from tests.unit.web.composer.tool_dictionary.observations import REVISION, VariantObservation, case_bytes
from tests.unit.web.composer.tool_dictionary.planner_cases import run_planner_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.web_cases import run_web_case

_TOOL = ToolId("get_expression_grammar")


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


def _fill(monkeypatch: pytest.MonkeyPatch, *, draft: bool) -> None:
    """Let dispatch return the filled envelope as its final result. Everything after dispatch is the real path."""
    finalize = _dispatch.finalize_tool_result

    def filled(result: ToolResult, **owned: Any) -> ToolResult:
        final, sample = finalize(result, **owned), filled_result()
        return replace(sample, data=final.data, updated_state=sample.updated_state if draft else final.updated_state)

    monkeypatch.setattr(_dispatch, "finalize_tool_result", filled)


def _answers(variants: tuple[VariantObservation, ...]) -> list[Mapping[str, Any]]:
    return [run.steps[0].answer() for run in decode_runs(case_bytes(_TOOL, "read", REVISION, variants), _TOOL, "read")]


def _assert_carried(answer: Mapping[str, Any], expected: Mapping[str, Any]) -> None:
    assert {key: value for key, value in answer.items() if key not in ("data", "version")} == {
        key: json.loads(json.dumps(value)) for key, value in expected.items() if key not in ("data", "version")
    }


@pytest.mark.asyncio
async def test_web_shows_the_filled_envelope_unchanged(live: RegistrarSnapshot, monkeypatch: pytest.MonkeyPatch) -> None:
    _fill(monkeypatch, draft=False)
    answers = _answers(tuple(run.observation() for run in await run_web_case(live, _TOOL, "read")))
    assert len(answers) == 2
    for answer in answers:
        _assert_carried(answer, shown_envelope("web"))


@pytest.mark.asyncio
async def test_planner_shows_the_filled_envelope_unchanged(
    live: RegistrarSnapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fill(monkeypatch, draft=False)
    answers = _answers(tuple(run.observation() for run in await run_planner_case(live, tmp_path, _TOOL, "read")))
    # Each wire at both stages.
    assert len(answers) == 4
    for answer in answers:
        _assert_carried(answer, shown_envelope("planner"))


@pytest.mark.asyncio
async def test_mcp_shows_the_filled_envelope_and_draft_unchanged(
    live: RegistrarSnapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fill(monkeypatch, draft=True)
    # The runner also holds each case to the meaning of the tool. This result is a sample and means nothing.
    monkeypatch.setattr(mcp_cases, "assert_direct_meaning", lambda run: None)
    # Its draft is part of the sample too, and no session holds it.
    monkeypatch.setattr(mcp_cases, "assert_saved_draft", lambda described, saved: None)
    (answer,) = _answers(((await run_mcp_case(live, tmp_path, _TOOL, "read")).observation(),))
    _assert_carried(answer, shown_envelope("mcp"))


def test_an_empty_value_does_not_count_as_filled() -> None:
    filled = filled_paths("result")
    assert ("validation", "errors", "*", "contract", "producer") in filled and ("runtime_preflight",) not in filled
    assert ("state", "nodes", "*", "trigger") in filled_paths("mcp") and ("state",) not in filled
    assert ("state", "metadata", "owed_decisions") in filled_paths("mcp")
