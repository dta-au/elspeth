"""Closed reference selection and exact multi-surface capture across scratch roots."""

from __future__ import annotations

from pathlib import Path

import pytest

from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from tests.unit.web.composer.tool_dictionary.observations import assert_observed, case_bytes
from tests.unit.web.composer.tool_dictionary.reference_suite import REFERENCE_CASES, observe_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars


def test_reference_cases_are_closed_and_unique() -> None:
    cases = {
        "set_metadata": ("rename", "extra", "root-repair", "approval-accept", "approval-reject", "approval-stale", "approval-equal"),
        "inspect_prompt_targets": ("multipart", "missing", "extra", "root-repair", "empty", "malformed"),
        "get_expression_grammar": ("read", "extra", "root-repair", "false-marker", "repeat", "omitted"),
    }
    assert tuple((ToolId(name), case) for name, ids in cases.items() for case in ids) == REFERENCE_CASES
    assert len(set(REFERENCE_CASES)) == len(REFERENCE_CASES)


@pytest.mark.asyncio
async def test_composite_reference_order_and_repeatability(tmp_path: Path) -> None:
    snapshot = snapshot_live_registrars()
    tool = ToolId("get_expression_grammar")
    variants = await observe_case(snapshot, tmp_path / "first", tool, "extra")
    expected = (
        "direct.default",
        "direct.schema-raising",
        "direct.schema-returning",
        "discovery",
        "web.none",
        "web.openai_strict",
        "planner.none",
        "planner.openai_strict",
        "mcp",
    )
    assert tuple(item.ref for item in variants) == tuple(ObservationRef(tool, "extra", variant) for variant in expected)
    baseline = case_bytes(tool, "extra", "test", variants)
    repeated = await observe_case(snapshot, tmp_path / "different-directory", tool, "extra")
    assert_observed(baseline, tool, "extra", "test", repeated)
    with pytest.raises(AssertionError, match="observation differs"):
        assert_observed(baseline, tool, "extra", "test", repeated[::-1])


@pytest.mark.asyncio
async def test_wrong_tool_case_fails_before_dispatch(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown reference case"):
        await observe_case(snapshot_live_registrars(), tmp_path, ToolId("inspect_prompt_targets"), "approval-accept")
    assert not list(tmp_path.iterdir())
