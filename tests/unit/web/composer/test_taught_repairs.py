"""Every taught repair, followed literally on the proposal surface, clears its error."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from elspeth.plugins.transforms.llm.base import LLMConfig
from elspeth.web.composer.pipeline_planner import _PLANNER_DECLARED_TOOL_NAMES, _allowlisted_candidate_feedback
from elspeth.web.composer.tools import build_set_pipeline_candidate, generation, get_tool_definitions
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.generation import explain_validation_code, validation_guidance_items
from elspeth.web.composer.tools.sessions import SetPipelineCandidate
from tests.unit.web.composer.repair_cases import CASES, PARTIAL_REPAIRS, UNPROVEN, Args, RepairCase
from tests.unit.web.composer.test_set_pipeline_candidate import _empty_state, _trained_context


def _propose(args: Args, tmp_path: Path) -> SetPipelineCandidate:
    return build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))


def _outcome(case: RepairCase, args: Args, accepted: Args, tmp_path: Path) -> ToolResult:
    """The proposal's own result, or for a ``stored`` case the same node options validated as saved state."""
    if not case.stored:
        return _propose(args, tmp_path).result
    candidate = _propose(accepted, tmp_path)
    assert candidate.acceptable, candidate.result.validation.errors
    saved = candidate.result.updated_state
    (node,) = saved.nodes
    (authored,) = args["nodes"]
    prompt = {name: authored["options"].get(name) for name in ("prompt_template", "queries")}
    state = replace(saved, nodes=(replace(node, options={**node.options, **prompt}),))
    validation = state.validate()
    return ToolResult(success=validation.is_valid, updated_state=state, validation=validation, affected_nodes=())


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_following_the_taught_repair_gives_an_acceptable_proposal(case: RepairCase, tmp_path: Path) -> None:
    accepted = case.repaired(tmp_path)
    rejected = _outcome(case, case.rejected(tmp_path), accepted, tmp_path)
    entries = _allowlisted_candidate_feedback(rejected)["validation"]["errors"]
    served = [entry for entry in entries if entry["error_code"] == case.code]
    assert served, [(entry["component"], entry["error_code"]) for entry in entries]
    assert (served[0]["explanation"], served[0]["suggested_fix"]) == explain_validation_code(case.code)

    repaired = _propose(accepted, tmp_path)
    assert repaired.acceptable, [(e.component, e.error_code, e.message) for e in repaired.result.validation.errors]

    for phrase in case.taught:
        assert phrase in served[0]["suggested_fix"]


@pytest.mark.parametrize("partial", PARTIAL_REPAIRS, ids=lambda case: case.id)
def test_a_repair_that_skips_one_taught_step_is_still_refused(partial: RepairCase, tmp_path: Path) -> None:
    """The step quoted in ``taught`` is needed: the same repair without it stays invalid."""
    guidance = explain_validation_code(partial.code)
    assert guidance is not None
    for phrase in partial.taught:
        assert phrase in guidance[1]
    assert not _propose(partial.rejected(tmp_path), tmp_path).acceptable
    assert _propose(partial.repaired(tmp_path), tmp_path).acceptable


def _unproven_guidance(live: Iterable[str], cases: Iterable[RepairCase], unproven: frozenset[str]) -> list[str]:
    """Every way the case table and the live catalogue can disagree."""
    live_codes = set(live)
    proven = {case.code for case in cases}
    return [
        *(f"no repair case: {code}" for code in sorted(live_codes - proven - unproven)),
        *(f"listed as unproven but has a case: {code}" for code in sorted(proven & unproven)),
        *(f"not a live code: {code}" for code in sorted((proven | unproven) - live_codes)),
    ]


def _live_codes() -> list[str]:
    return [code for code, _guidance in validation_guidance_items()]


def test_every_live_code_has_a_proven_repair_or_is_listed() -> None:
    assert len({case.id for case in CASES}) == len(CASES)
    assert not _unproven_guidance(_live_codes(), CASES, UNPROVEN)


def test_the_closure_reports_new_lost_and_stale_entries() -> None:
    live = _live_codes()
    assert _unproven_guidance([*live, "brand_new_code"], CASES, UNPROVEN) == ["no repair case: brand_new_code"]
    without = [case for case in CASES if case.code != "gate_missing_condition"]
    assert _unproven_guidance(live, without, UNPROVEN) == ["no repair case: gate_missing_condition"]
    assert _unproven_guidance(live, CASES, UNPROVEN | {"retired_code"}) == ["not a live code: retired_code"]
    assert _unproven_guidance(live, CASES, UNPROVEN | {"gate_missing_condition"}) == [
        "listed as unproven but has a case: gate_missing_condition"
    ]


# --- tools a repair may name ---------------------------------------------------------------------

# Only a tool the planner is not offered can produce these codes.
EDIT_TOOL_ONLY = frozenset(
    {
        "queries_patch_omits_existing",
        "node_not_found",
        "node_routing_patch_invalid",
        "routing_only_edit_invalid",
        "splice_topology_unsupported",
        "splice_validation_failed",
        "batch_dependency_refused",
        "output_not_found",
        "source_binding_locked",
        "source_blob_review_required",
    }
)


def _absent_tools(text: str) -> set[str]:
    """Tools the planner lacks, unless the text says "(where offered)" beside the name."""
    absent = {tool["name"] for tool in get_tool_definitions()} - _PLANNER_DECLARED_TOOL_NAMES - {"set_pipeline"}
    return {name for name in absent if re.search(rf"\b{re.escape(name)}\b(?! \(where offered\))", text, re.ASCII)}


def test_absent_tool_check_controls() -> None:
    assert _absent_tools("Call patch_node_options.") == {"patch_node_options"}
    assert not _absent_tools("Call patch_node_options (where offered) or set_pipeline.")


@pytest.mark.parametrize("code", [code for code in _live_codes() if code not in EDIT_TOOL_ONLY])
def test_guidance_a_proposal_can_receive_names_only_offered_tools(code: str) -> None:
    guidance = explain_validation_code(code)
    assert guidance is not None
    assert not _absent_tools(" ".join(guidance))


def test_message_matched_guidance_names_only_offered_tools() -> None:
    for pattern, explanation, fix in generation._VALIDATION_ERROR_PATTERNS:
        assert not _absent_tools(f"{explanation} {fix}"), pattern


@pytest.mark.parametrize(
    ("options", "refusal"),
    [
        ({"prompt_template": "Rate {{ row.text }}"}, "options.required_input_fields is not declared"),
        ({"prompt_template": "Rate this", "required_input_fields": ["text"]}, "never reads 'row'"),
        (
            {
                "prompt_template": "Rate the text",
                "required_input_fields": ["text"],
                "queries": {"tone": {"input_fields": {"body": "other"}, "template": "Rate {{ row.body }}"}},
            },
            "send the full list",
        ),
    ],
    ids=["undeclared", "unread", "query-column"],
)
def test_llm_option_refusals_name_only_offered_tools(options: dict[str, Any], refusal: str) -> None:
    with pytest.raises(ValidationError) as refused:
        LLMConfig.model_validate({"provider": "openrouter", "model": "m", "schema": {"mode": "observed"}, **options})
    assert refusal in str(refused.value)
    assert not _absent_tools(str(refused.value))
