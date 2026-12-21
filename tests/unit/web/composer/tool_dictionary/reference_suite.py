"""Run the reviewed reference matrix without reading or changing any approved observations."""

from __future__ import annotations

from pathlib import Path

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from tests.unit.web.composer.tool_dictionary.approval_cases import assert_approval_meaning, run_approval_case
from tests.unit.web.composer.tool_dictionary.discovery_cases import assert_discovery_meaning, discovery_observation, run_discovery_case
from tests.unit.web.composer.tool_dictionary.mcp_cases import McpDifference, assert_mcp_meaning, run_mcp_case
from tests.unit.web.composer.tool_dictionary.observations import VariantObservation
from tests.unit.web.composer.tool_dictionary.planner_cases import assert_planner_meaning, run_planner_case
from tests.unit.web.composer.tool_dictionary.reference_cases import assert_direct_meaning, run_direct_case
from tests.unit.web.composer.tool_dictionary.web_cases import assert_web_meaning, run_web_case

_PYTHON = ("direct.default", "direct.schema-raising", "direct.schema-returning", "discovery")
_WEB = ("web.none", "web.openai_strict")
_PLANNER = ("planner.none", "planner.openai_strict")
_COMMON = (*_PYTHON, *_WEB, "mcp")
_FULL = (*_PYTHON, *_WEB, *_PLANNER, "mcp")
_DIALECTS = (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT)
_MATRIX: dict[ToolId, dict[str, tuple[str, ...]]] = {
    ToolId("set_metadata"): {
        "rename": _COMMON,
        "extra": _COMMON,
        "root-repair": _WEB,
        "approval-accept": _WEB,
        "approval-reject": _WEB,
        "approval-stale": _WEB,
        "approval-equal": _WEB,
    },
    ToolId("inspect_prompt_targets"): {
        "multipart": _COMMON,
        "missing": _COMMON,
        "extra": _COMMON,
        "root-repair": _WEB,
        "empty": ("discovery",),
        "malformed": ("discovery",),
    },
    ToolId("get_expression_grammar"): {
        "read": _FULL,
        "extra": _FULL,
        "root-repair": (*_WEB, *_PLANNER),
        "false-marker": _PLANNER,
        "repeat": _PLANNER,
        "omitted": _PLANNER,
    },
}
REFERENCE_CASES: tuple[tuple[ToolId, str], ...] = tuple((tool, case) for tool, cases in _MATRIX.items() for case in cases)


async def observe_case(snapshot: RegistrarSnapshot, root: Path, tool: ToolId, case_id: str) -> tuple[VariantObservation, ...]:
    """Assert meanings on live results before returning ordered observations for byte comparison."""
    if (tool, case_id) not in REFERENCE_CASES:
        raise ValueError(f"unknown reference case: {tool.value}/{case_id}")
    expected = _MATRIX[tool][case_id]
    variants: list[VariantObservation] = []

    def scratch(name: str) -> Path:
        path = root / tool.value / case_id / name
        path.mkdir(parents=True)
        return path

    if "direct.default" in expected:
        for direct in run_direct_case(snapshot, tool, case_id):
            assert_direct_meaning(direct)
            variants.append(direct.observation())
    if "discovery" in expected:
        discovery = run_discovery_case(snapshot, tool, case_id, scratch("discovery"))
        assert_discovery_meaning(discovery)
        variants.append(discovery_observation(discovery))
    if case_id.startswith("approval-"):
        decision = case_id.removeprefix("approval-")
        for dialect in _DIALECTS:
            approval = await run_approval_case(snapshot, scratch(dialect.value), dialect, decision)
            assert approval.decision == decision
            assert_approval_meaning(approval)
            variants.append(approval.observation())
    elif "web.none" in expected:
        for web in await run_web_case(snapshot, tool, case_id):
            assert_web_meaning(web)
            variants.append(web.observation())
    if case_id in ("rename", "multipart"):
        # The default planner terminates before dispatch. There is no invocation to serialize.
        excluded = await run_planner_case(snapshot, scratch("planner"), tool, "excluded")
        for run, dialect in zip(excluded, _DIALECTS, strict=True):
            assert run.ref == ObservationRef(tool, "excluded", f"planner.{dialect.value}")
            assert run.surface.member.dialect is dialect
            assert_planner_meaning(run)
    if "planner.none" in expected:
        for planner in await run_planner_case(snapshot, scratch("planner"), tool, case_id):
            # The omitted offer currently reaches execution without a strict stamp.
            assert_planner_meaning(planner)
            variants.append(planner.observation())
    if "mcp" in expected:
        mcp = await run_mcp_case(snapshot, scratch("mcp"), tool, case_id)
        difference = {"extra": McpDifference.ARGUMENT_TEXT, "missing": McpDifference.NESTED_REFUSAL}.get(case_id)
        assert assert_mcp_meaning(mcp) is difference
        variants.append(mcp.observation())
    assert tuple(variant.ref for variant in variants) == tuple(ObservationRef(tool, case_id, name) for name in expected)
    return tuple(variants)
