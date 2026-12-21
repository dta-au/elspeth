"""Independent observations and effect checks for the explicit metadata approval loop."""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.core.canonical import canonical_json
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tools._common import ToolResult
from tests.unit.web.composer.tool_dictionary.approval_cases import ApprovalRun, assert_approval_meaning, run_approval_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT))
@pytest.mark.parametrize("decision", ("accept", "reject", "stale", "equal"))
async def test_explicit_metadata_repair_and_decision(
    live: RegistrarSnapshot, tmp_path: Path, dialect: ToolContractDialect, decision: str
) -> None:
    run = await run_approval_case(live, tmp_path, dialect, decision)
    assert_approval_meaning(run)
    assert run.capture()


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT))
@pytest.mark.parametrize("decision", ("accept", "reject", "stale", "equal"))
async def test_approval_capture_repeats_across_fresh_stores(
    live: RegistrarSnapshot, tmp_path: Path, dialect: ToolContractDialect, decision: str
) -> None:
    first = await run_approval_case(live, tmp_path / "first", dialect, decision)
    second = await run_approval_case(live, tmp_path / "second", dialect, decision)
    assert_approval_meaning(first)
    assert_approval_meaning(second)
    assert first.capture() == second.capture()


@pytest.mark.asyncio
async def test_g10_approval_wait_text_is_exact(live: RegistrarSnapshot, tmp_path: Path) -> None:
    run = await run_approval_case(live, tmp_path, ToolContractDialect.OPENAI_STRICT, "accept")
    baseline = run.capture()
    block, *rest = run.corrected.wire.blocks
    wire = replace(run.corrected.wire, blocks=(replace(block, text=block.text + " "), *rest))
    altered = replace(run, corrected=replace(run.corrected, wire=wire))
    assert altered.capture() != baseline
    assert_approval_meaning(run)


@pytest.mark.asyncio
async def test_g11_approval_rebaseline_cannot_bless_missing_edit_or_wrong_actor(live: RegistrarSnapshot, tmp_path: Path) -> None:
    run = await run_approval_case(live, tmp_path, ToolContractDialect.NONE, "accept")
    assert_approval_meaning(run)
    for altered in (
        replace(run, settled=replace(run.settled, metadata=run.base.metadata)),
        replace(run, settled=replace(run.settled, version=run.base.version)),
        replace(run, settled=replace(run.settled, actor="someone-else")),
    ):
        rewritten = altered.capture()
        assert rewritten != run.capture() and rewritten == altered.capture()
        with pytest.raises(AssertionError):
            assert_approval_meaning(altered)


def _change_feedback(run: ApprovalRun, mutation: str) -> ApprovalRun:
    step = run.corrected
    assert type(step.actual) is ToolResult and step.actual.success
    first, *rest = step.wire.blocks
    feedback = json.loads(first.text)
    assert step.invocation.result_canonical is not None
    recorded = json.loads(step.invocation.result_canonical)
    actual = step.actual
    if mutation == "success":
        feedback["success"] = recorded["success"] = False
    elif mutation == "boolean-version":
        feedback["version"] = recorded["version"] = True
    else:
        assert mutation == "validation"
        message = "The proposal has not been applied. Validation covers the proposed change. Wait until the user accepts or rejects it."
        feedback["data"]["message"] = recorded["data"]["message"] = message
        actual = replace(actual, data=feedback["data"])
    canonical = canonical_json(recorded)
    digest = sha256(canonical.encode()).hexdigest()
    invocation = replace(step.invocation, result_canonical=canonical, result_hash=digest)
    stored = replace(step.stored, result=replace(step.stored.result, content=canonical, retained_sha256=digest))
    wire = replace(step.wire, blocks=(replace(first, text=json.dumps(feedback)), *rest))
    return replace(run, corrected=replace(step, actual=actual, invocation=invocation, stored=stored, wire=wire))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "mutation"),
    (
        ("accept", "success"),
        ("equal", "success"),
        ("accept", "boolean-version"),
        ("reject", "validation"),
        ("equal", "preview-content"),
        ("stale", "pending"),
        ("accept", "creator"),
    ),
)
async def test_g11_approval_rebaseline_cannot_redefine_staging(
    live: RegistrarSnapshot, tmp_path: Path, decision: str, mutation: str
) -> None:
    run = await run_approval_case(live, tmp_path, ToolContractDialect.OPENAI_STRICT, decision)
    assert_approval_meaning(run)
    if mutation == "preview-content":
        changed = replace(run.preview.updated_state, outputs=())
        altered = replace(run, preview=replace(run.preview, updated_state=changed))
    elif mutation == "pending":
        resources = replace(run.corrected.resources, pending_proposals=(0, 0))
        altered = replace(run, corrected=replace(run.corrected, resources=resources))
    elif mutation == "creator":
        altered = replace(run, waiting=replace(run.waiting, actor="someone-else"))
    else:
        altered = _change_feedback(run, mutation)
    rewritten = altered.capture()
    assert rewritten != run.capture() and rewritten == altered.capture()
    with pytest.raises(AssertionError):
        assert_approval_meaning(altered)
