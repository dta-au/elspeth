"""Run the reviewed reference matrix without reading or changing any approved observations."""

from __future__ import annotations

from pathlib import Path

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from tests.unit.web.composer.tool_dictionary.approval_cases import (
    assert_approval_meaning,
    run_approval_case,
    run_staged_case,
    run_waiting_case,
)
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS, VARIANTS
from tests.unit.web.composer.tool_dictionary.discovery_cases import assert_discovery_meaning, discovery_observation, run_discovery_case
from tests.unit.web.composer.tool_dictionary.mcp_cases import (
    McpDifference,
    assert_mcp_frame_meaning,
    assert_mcp_meaning,
    run_mcp_calls,
    run_mcp_frame,
)
from tests.unit.web.composer.tool_dictionary.observations import VariantObservation
from tests.unit.web.composer.tool_dictionary.planner_cases import assert_planner_meaning, run_planner_case
from tests.unit.web.composer.tool_dictionary.reference_cases import assert_direct_meaning, direct_observations, run_direct_case
from tests.unit.web.composer.tool_dictionary.web_cases import assert_web_meaning, run_web_case

_DIALECTS = (ToolContractDialect.NONE, ToolContractDialect.OPENAI_STRICT)
REFERENCE_CASES: tuple[tuple[ToolId, str], ...] = tuple((ToolId(tool), case) for tool, case in VARIANTS)


async def observe_case(snapshot: RegistrarSnapshot, root: Path, tool: ToolId, case_id: str) -> tuple[VariantObservation, ...]:
    """Assert meanings on live results before returning ordered observations for byte comparison."""
    if (tool, case_id) not in REFERENCE_CASES:
        raise ValueError(f"unknown reference case: {tool.value}/{case_id}")
    expected = VARIANTS[tool.value, case_id]
    variants: list[VariantObservation] = []

    def scratch(name: str) -> Path:
        path = root / tool.value / case_id / name
        path.mkdir(parents=True)
        return path

    if "direct.default" in expected:
        rounds = tuple(
            run_direct_case(snapshot, tool, case_id, again=again) for again in ((False, True) if case_id == "repeat" else (False,))
        )
        for direct in (run for runs in rounds for run in runs):
            assert_direct_meaning(direct)
        variants.extend(direct_observations(rounds))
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
    elif any(name.startswith("web.") for name in expected):
        for web in await run_web_case(snapshot, tool, case_id):
            assert_web_meaning(web)
            variants.append(web.observation())
    if case_id in ("rename", "multipart"):
        # The default planner does not offer the tool. The refused call is checked, not serialized.
        excluded = await run_planner_case(snapshot, scratch("planner"), tool, "excluded")
        for run, dialect in zip(excluded, _DIALECTS, strict=True):
            assert run.ref == ObservationRef(tool, "excluded", f"planner.{dialect.value}")
            assert run.surface.member.dialect is dialect
            assert_planner_meaning(run)
    if any(name.startswith("planner.") for name in expected):
        for planner in await run_planner_case(snapshot, scratch("planner"), tool, case_id):
            # A call outside a narrowed offer is refused undecoded, so it has no strict stamp.
            assert_planner_meaning(planner)
            variants.append(planner.observation())
    if "mcp" in expected:
        if case_id == "array":
            frame = await run_mcp_frame(snapshot, scratch("mcp"), tool, INPUTS[tool.value, case_id])
            assert_mcp_frame_meaning(frame)
            variants.append(frame)
        else:
            calls = await run_mcp_calls(snapshot, scratch("mcp"), tool, case_id)
            difference = McpDifference.NESTED_REFUSAL if case_id == "missing" else None
            for call in calls:
                assert assert_mcp_meaning(call) is difference
            first = calls[0].observation()
            variants.append(VariantObservation(first.ref, first.surface, tuple(call.observation().steps[0] for call in calls)))
    if any(name.startswith("staged.") for name in expected):
        if case_id in ("waiting", "waiting-moved"):
            variants.extend(await run_waiting_case(snapshot, scratch("staged"), moved=case_id == "waiting-moved"))
        else:
            variants.extend(await run_staged_case(snapshot, scratch("staged"), case_id))
    assert tuple(variant.ref for variant in variants) == tuple(ObservationRef(tool, case_id, name) for name in expected)
    return tuple(variants)
