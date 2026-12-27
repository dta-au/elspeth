"""Closed reference selection and exact multi-surface capture across scratch roots."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.web.composer.tool_dictionary.case_groups import GROUPS
from tests.unit.web.composer.tool_dictionary.case_groups.base import CaseGroup
from tests.unit.web.composer.tool_dictionary.observations import REVISION, assert_observed, case_bytes
from tests.unit.web.composer.tool_dictionary.reference_suite import REFERENCE_CASES, observe_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import ObservationRef, ToolId


def test_reference_cases_are_closed_and_unique() -> None:
    cases = {
        "get_expression_grammar": (
            "read",
            "extra",
            "root-repair",
            "false-marker",
            "true-marker",
            "repeat",
            "array",
            "unmarked",
            "text-marker",
            "marked-extra",
            "omitted",
            "explicit",
            "null-arguments",
            "left-out",
            "text-arguments",
            "number-arguments",
        ),
        "inspect_prompt_targets": ("multipart", "missing", "excluded", "extra", "root-repair", "empty", "malformed"),
        "set_metadata": (
            "rename",
            "extra",
            "repeat",
            "describe",
            "clear",
            "empty",
            "array",
            "no-patch",
            "patch-text",
            "patch-extra",
            "number-name",
            "number-description",
            "blank-name",
            "null-name",
            "null-description",
            "field-left-out",
            "name-left-out",
            "root-repair",
            "waiting",
            "waiting-moved",
            "excluded",
            "approval-accept",
            "approval-reject",
            "approval-stale",
            "approval-equal",
        ),
    }
    assert tuple((ToolId(name), case) for name, ids in cases.items() for case in ids) == REFERENCE_CASES
    assert len(set(REFERENCE_CASES)) == len(REFERENCE_CASES)


def test_each_reference_tool_is_in_exactly_one_live_group() -> None:
    grouped = [tool for group in GROUPS for tool in group.tools]
    assert len(grouped) == len(set(grouped))
    assert set(grouped) == {tool.value for tool, _ in REFERENCE_CASES}
    assert set(grouped) <= snapshot_live_registrars().universe
    assert all(group.inputs and group.variants for group in GROUPS)


def test_a_group_holds_cases_for_its_own_tools_only() -> None:
    with pytest.raises(ValueError, match="outside its group"):
        CaseGroup(("list_sources",), inputs={("set_metadata", "rename"): "{}"})
    with pytest.raises(ValueError, match="outside its group"):
        CaseGroup(("list_sources",), variants={("set_metadata", "rename"): ("mcp",)})


@pytest.mark.asyncio
async def test_composite_reference_order_and_repeatability(tmp_path: Path) -> None:
    snapshot = snapshot_live_registrars()
    tool = ToolId("get_expression_grammar")
    variants = await observe_case(snapshot, tmp_path / "first", tool, "extra")
    expected = (
        "direct.default",
        "direct.schema-raising",
        "direct.schema-returning",
        "direct.audited",
        "discovery",
        "web.none",
        "web.openai_strict",
        "planner.none",
        "planner.openai_strict",
        "senior.none",
        "senior.openai_strict",
        "mcp",
    )
    assert tuple(item.ref for item in variants) == tuple(ObservationRef(tool, "extra", variant) for variant in expected)
    baseline = case_bytes(tool, "extra", REVISION, variants)
    repeated = await observe_case(snapshot, tmp_path / "different-directory", tool, "extra")
    assert_observed(baseline, tool, "extra", REVISION, repeated)
    with pytest.raises(AssertionError, match="observation differs"):
        assert_observed(baseline, tool, "extra", REVISION, repeated[::-1])


@pytest.mark.asyncio
async def test_wrong_tool_case_fails_before_dispatch(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown reference case"):
        await observe_case(snapshot_live_registrars(), tmp_path, ToolId("inspect_prompt_targets"), "approval-accept")
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_every_named_variant_of_a_case_is_run(tmp_path: Path) -> None:
    """A case may name one dialect of a path alone."""
    tool = ToolId("get_expression_grammar")
    variants = await observe_case(snapshot_live_registrars(), tmp_path, tool, "true-marker")
    assert tuple(item.ref.variant_id for item in variants) == ("web.none", "planner.none", "senior.none")
