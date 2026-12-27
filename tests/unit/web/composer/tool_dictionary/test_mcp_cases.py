"""Registered SDK dispatch with independent state, transport and recorder checks."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.owners import ToolId
from tests.unit.web.composer.tool_dictionary.mcp_cases import (
    McpDifference,
    _recorded_tools,
    assert_mcp_frame_meaning,
    assert_mcp_meaning,
    run_mcp_calls,
    run_mcp_case,
    run_mcp_frame,
)
from tests.unit.web.composer.tool_dictionary.metadata_cases import EDITS, REFUSALS
from tests.unit.web.composer.tool_dictionary.observations import REVISION, assert_observed, case_bytes
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "case", "status", "difference"),
    (
        # The repeated edit is two calls and has its own test.
        *(("set_metadata", case, ComposerToolStatus.SUCCESS, None) for case in EDITS if case != "repeat"),
        # An array is refused by the protocol and has its own test.
        *(("set_metadata", case, ComposerToolStatus.ARG_ERROR, None) for case in REFUSALS if case != "array"),
        ("inspect_prompt_targets", "multipart", ComposerToolStatus.SUCCESS, None),
        ("inspect_prompt_targets", "missing", ComposerToolStatus.FAILED, McpDifference.NESTED_REFUSAL),
        ("inspect_prompt_targets", "extra", ComposerToolStatus.ARG_ERROR, None),
        ("get_expression_grammar", "read", ComposerToolStatus.SUCCESS, None),
        ("get_expression_grammar", "extra", ComposerToolStatus.ARG_ERROR, None),
    ),
)
async def test_registered_mcp_capture_and_reloaded_outcome(
    tmp_path: Path, live: RegistrarSnapshot, name: str, case: str, status: ComposerToolStatus, difference: McpDifference | None
) -> None:
    tool = ToolId(name)
    run = await run_mcp_case(live, tmp_path / "first", tool, case)
    assert run.invocation.status is status
    assert run.wire.sdk_is_error is (status is not ComposerToolStatus.SUCCESS)
    assert assert_mcp_meaning(run) is difference
    variant = run.observation()
    assert variant.ref.variant_id == "mcp"
    (step,) = variant.steps
    assert step.evidence.received.digest == run.invocation.arguments_hash
    assert step.evidence.settled.digest == run.invocation.result_hash
    assert step.evidence.settled.status is status
    baseline = case_bytes(tool, case, REVISION, (variant,))
    repeated = await run_mcp_case(live, tmp_path / "second", tool, case)
    assert_observed(baseline, tool, case, REVISION, (repeated.observation(),))


@pytest.mark.asyncio
async def test_a_repeated_mcp_edit_is_applied_and_recorded_again(tmp_path: Path, live: RegistrarSnapshot) -> None:
    first, second = await run_mcp_calls(live, tmp_path, ToolId("set_metadata"), "repeat")
    for run in (first, second):
        assert run.invocation.status is ComposerToolStatus.SUCCESS and run.wire.sdk_is_error is False
        assert assert_mcp_meaning(run) is None
    assert first.invocation.tool_call_id != second.invocation.tool_call_id and first.received == second.received
    assert second.before == first.after and second.after.metadata == first.after.metadata


@pytest.mark.asyncio
async def test_repeated_mcp_call_is_executed_and_recorded_again(tmp_path: Path, live: RegistrarSnapshot) -> None:
    first, second = await run_mcp_calls(live, tmp_path, ToolId("get_expression_grammar"), "repeat")
    for run in (first, second):
        assert assert_mcp_meaning(run) is None
    assert first.invocation.tool_call_id != second.invocation.tool_call_id
    assert first.admitted == second.admitted == "{}" and first.wire.blocks[0].text == second.wire.blocks[0].text
    with pytest.raises(AssertionError):
        assert_mcp_meaning(replace(second, invocation=replace(second.invocation, cache_hit=True)))


@pytest.mark.asyncio
async def test_mcp_request_with_a_list_for_arguments_is_refused_by_the_protocol(tmp_path: Path, live: RegistrarSnapshot) -> None:
    tool = ToolId("get_expression_grammar")
    variant = await run_mcp_frame(live, tmp_path, tool, "array", "[]")
    assert_mcp_frame_meaning(variant)
    # The recipe itself compares the session's file of records before and after. Only its control call is added.
    assert _recorded_tools(tmp_path) == ["load_session", "get_expression_grammar", "save_session"]
    (step,) = variant.steps
    changed = replace(variant, steps=(replace(step, actual=replace(step.actual, code="-32603")),))
    with pytest.raises(AssertionError):
        assert_mcp_frame_meaning(changed)


@pytest.mark.asyncio
async def test_g10_sdk_text_is_exact_even_when_json_values_match(tmp_path: Path, live: RegistrarSnapshot) -> None:
    tool = ToolId("get_expression_grammar")
    run = await run_mcp_case(live, tmp_path, tool, "read")
    baseline = case_bytes(tool, "read", REVISION, (run.observation(),))
    (block,) = run.wire.blocks
    altered = replace(block, text=block.text + "\n")
    assert json.loads(block.text) == json.loads(altered.text)
    changed = replace(run, wire=replace(run.wire, blocks=(altered,)))
    with pytest.raises(AssertionError, match="observation differs"):
        assert_observed(baseline, tool, "read", REVISION, (changed.observation(),))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ("flag", "status", "state"))
async def test_g11_rebaseline_cannot_change_mcp_meaning(tmp_path: Path, live: RegistrarSnapshot, failure: str) -> None:
    tool = ToolId("inspect_prompt_targets")
    run = await run_mcp_case(live, tmp_path, tool, "missing")
    assert assert_mcp_meaning(run) is McpDifference.NESTED_REFUSAL
    if failure == "flag":
        changed = replace(run, wire=replace(run.wire, sdk_is_error=False))
    elif failure == "status":
        changed = replace(run, invocation=replace(run.invocation, status=ComposerToolStatus.SUCCESS))
    else:
        changed = replace(run, after=run.before.with_metadata({"name": "Should not change"}))
    variants = (changed.observation(),)
    rewritten = case_bytes(tool, "missing", REVISION, variants)
    assert rewritten != case_bytes(tool, "missing", REVISION, (run.observation(),))
    assert_observed(rewritten, tool, "missing", REVISION, variants)
    with pytest.raises(AssertionError):
        assert_mcp_meaning(changed)
