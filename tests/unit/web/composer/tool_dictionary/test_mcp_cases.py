"""Registered SDK dispatch with independent state, transport and recorder checks."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.owners import ToolId
from tests.unit.web.composer.tool_dictionary.mcp_cases import McpDifference, assert_mcp_meaning, run_mcp_case
from tests.unit.web.composer.tool_dictionary.observations import assert_observed, case_bytes
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "case", "status", "difference"),
    (
        ("set_metadata", "rename", ComposerToolStatus.SUCCESS, None),
        ("set_metadata", "extra", ComposerToolStatus.ARG_ERROR, McpDifference.ARGUMENT_TEXT),
        ("inspect_prompt_targets", "multipart", ComposerToolStatus.SUCCESS, None),
        ("inspect_prompt_targets", "missing", ComposerToolStatus.FAILED, McpDifference.NESTED_REFUSAL),
        ("inspect_prompt_targets", "extra", ComposerToolStatus.ARG_ERROR, McpDifference.ARGUMENT_TEXT),
        ("get_expression_grammar", "read", ComposerToolStatus.SUCCESS, None),
        ("get_expression_grammar", "extra", ComposerToolStatus.ARG_ERROR, McpDifference.ARGUMENT_TEXT),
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
    baseline = case_bytes(tool, case, "test", (variant,))
    repeated = await run_mcp_case(live, tmp_path / "second", tool, case)
    assert_observed(baseline, tool, case, "test", (repeated.observation(),))


@pytest.mark.asyncio
async def test_g10_sdk_text_is_exact_even_when_json_values_match(tmp_path: Path, live: RegistrarSnapshot) -> None:
    tool = ToolId("get_expression_grammar")
    run = await run_mcp_case(live, tmp_path, tool, "read")
    baseline = case_bytes(tool, "read", "test", (run.observation(),))
    (block,) = run.wire.blocks
    altered = replace(block, text=block.text + "\n")
    assert json.loads(block.text) == json.loads(altered.text)
    changed = replace(run, wire=replace(run.wire, blocks=(altered,)))
    with pytest.raises(AssertionError, match="observation differs"):
        assert_observed(baseline, tool, "read", "test", (changed.observation(),))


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
    rewritten = case_bytes(tool, "missing", "test", variants)
    assert rewritten != case_bytes(tool, "missing", "test", (run.observation(),))
    assert_observed(rewritten, tool, "missing", "test", variants)
    with pytest.raises(AssertionError):
        assert_mcp_meaning(changed)
