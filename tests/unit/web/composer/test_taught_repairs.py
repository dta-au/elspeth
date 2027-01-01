"""Every taught repair, followed literally on the proposal surface, clears its error.

What this file closes: every registered error code has a proven repair, or an
entry in ``repair_cases.py`` that gives the reason it has none. A case fails when
its repair stops working or when a phrase it quotes leaves the served text.

What it cannot close: a sentence that no case quotes can turn false unnoticed.
Prose has no check short of pinning each whole text, and a whole-text pin only
says that the text moved, not that it is wrong. So a case must quote the step it
follows. The name rules are the exception: their limits come from the validator's
constants, and ``test_name_repairs_state_the_rule_the_validator_applies`` probes
each stated rule.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any, get_args

import pytest
from pydantic import ValidationError

from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.core.config import (
    _MAX_CONNECTION_NAME_LENGTH,
    _MAX_NODE_NAME_LENGTH,
    _RESERVED_EDGE_LABELS,
    CoalesceSettings,
    ScopeSettings,
)
from elspeth.plugins.infrastructure.config_base import OutputCollisionPolicy
from elspeth.plugins.transforms.llm.base import LLMConfig
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.error_codes import REGISTERED_ERROR_CODES
from elspeth.web.composer.pipeline_planner import _PLANNER_DECLARED_TOOL_NAMES, _allowlisted_candidate_feedback
from elspeth.web.composer.state import COMPOSER_NODE_TYPES, CompositionState
from elspeth.web.composer.tools import build_set_pipeline_candidate, generation, get_tool_definitions
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.generation import explain_validation_code, validation_guidance_items
from elspeth.web.composer.tools.sessions import SetPipelineCandidate
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.repair_cases import (
    _AFTER,
    _ARMS,
    _FORK,
    CASES,
    PARTIAL_REPAIRS,
    UNPROVEN,
    WITHOUT_REPAIR,
    Args,
    RepairCase,
    _collector_graph,
    _edges,
    _edit,
    _gate,
    _graph,
    _merge_graph,
    _named_source,
    _output_options,
    _source,
    _step,
    _union,
)
from tests.unit.web.composer.test_set_pipeline_candidate import _empty_state, _trained_context
from tests.unit.web.composer.test_tools import _mock_catalog, execute_tool


def _propose(args: Args, tmp_path: Path, mode: ControlMode | None = None) -> SetPipelineCandidate:
    context = _trained_context(
        session_id=None,
        mcp_root_authority=McpConfiguredRootAuthority(root=tmp_path.resolve()),
    )
    if mode is not None:
        snapshot = replace(context.plugin_snapshot, control_modes=((PluginCapability.CONTENT_SAFETY, mode),))
        catalog = PolicyCatalogView.for_trained_operator(create_catalog_service(), snapshot)
        context = replace(context, plugin_snapshot=snapshot, catalog=catalog)
    return build_set_pipeline_candidate(args, _empty_state(), context)


def _outcome(case: RepairCase, args: Args, accepted: Args, tmp_path: Path) -> ToolResult:
    """The proposal's own result, or for a ``stored`` case the same node options validated as saved state."""
    if not case.stored:
        return _propose(args, tmp_path, case.content_safety_mode).result
    candidate = _propose(accepted, tmp_path)
    assert candidate.acceptable, candidate.result.validation.errors
    saved = candidate.result.updated_state
    (node,) = saved.nodes
    (authored,) = args["nodes"]
    if case.code == "gate_missing_on_error":
        draft = replace(saved, nodes=(replace(node, on_error=authored["on_error"]),))
        state = CompositionState.from_dict(draft.to_dict())
        assert state.to_dict() == draft.to_dict()
        assert state.nodes[0].on_error is None
        omitted = {key: value for key, value in authored.items() if key != "on_error"}
        refused = execute_tool("upsert_node", omitted, state, _mock_catalog())
        assert not refused.success and refused.updated_state == state
        assert refused.validation.errors[0].error_code == "failure_route_required"
        repaired = execute_tool("upsert_node", accepted["nodes"][0], state, _mock_catalog())
        assert repaired.success and repaired.validation.is_valid, repaired.validation.errors
        assert repaired.updated_state.nodes[0].on_error == accepted["nodes"][0]["on_error"]
    else:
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

    if case.content_safety_mode is not None:
        assert not rejected.validation.is_valid
        (refusal,) = [error.message for error in rejected.validation.errors if error.error_code == case.code]
        assert "send rejected rows to a separate output or discard them." in refusal.lower()
        assert ("Remove the step" in refusal) is (case.content_safety_mode is ControlMode.RECOMMEND)
    repaired = _propose(accepted, tmp_path, case.content_safety_mode)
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


def test_a_name_clash_names_its_component_and_teaches_a_repair_that_works(tmp_path: Path) -> None:
    """Two clashes in one proposal: each entry names its component, and its own repair clears it."""
    args = _edit(
        _graph(_step("main", "rows", "tidied"), _step("copy", "tidied", "main")),
        _edges(("link", "source", "main"), ("link", "main", "copy")),
    )(tmp_path)

    def rename_node() -> None:
        args["nodes"][0]["id"] = "tidy"
        args["edges"][0]["to_node"] = "tidy"
        args["edges"][1]["from_node"] = "tidy"

    def renumber_edge() -> None:
        args["edges"][1]["id"] = "link_2"

    # (code, component the entry names, what the refusal says about it, what the repair teaches, that repair)
    clashes = [
        ("duplicate_edge_id", "edge:link", "More than one edge has the ID 'link'", "with unique edge ids", renumber_edge),
        (
            "node_id_collides_with_source_or_sink",
            "node:main",
            "The name 'main' is used by a node of type transform and an output.",
            "Give the node an unused id. Update each input, branches value, edge and scope_opener that used the old id for the node",
            rename_node,
        ),
    ]
    while clashes:
        candidate = _propose(args, tmp_path)
        assert not candidate.acceptable
        served = _allowlisted_candidate_feedback(candidate.result)["validation"]["errors"]
        named = [(entry["error_code"], entry["component"]) for entry in served]
        assert named == [(code, component) for code, component, *_rest in clashes]
        for error, entry, (_code, _component, message, taught, _repair) in zip(
            candidate.result.validation.errors, served, clashes, strict=True
        ):
            assert message in error.message
            assert taught in entry["suggested_fix"]
        clashes.pop(0)[-1]()
    repaired = _propose(args, tmp_path)
    assert repaired.acceptable, [(error.component, error.error_code, error.message) for error in repaired.result.validation.errors]


def _unproven_guidance(
    registered: Iterable[str],
    served: Iterable[str],
    cases: Iterable[RepairCase] = CASES,
    unproven: frozenset[str] = UNPROVEN,
    without_repair: frozenset[str] = WITHOUT_REPAIR,
) -> list[str]:
    """Every way the case table can disagree with the registry and with the texts it serves."""
    registry, live = set(registered), set(served)
    proven = {case.code for case in cases}
    return [
        *(f"no repair case: {code}" for code in sorted(live - proven - unproven)),
        *(f"no repair and no reason: {code}" for code in sorted(registry - live - without_repair)),
        *(f"listed as unproven but has a case: {code}" for code in sorted(proven & unproven)),
        *(f"listed as without a repair but serves one: {code}" for code in sorted(live & without_repair)),
        *(f"serves no repair: {code}" for code in sorted((proven | unproven) - live)),
        *(f"not a registered code: {code}" for code in sorted((live | without_repair) - registry)),
    ]


def _live_codes() -> list[str]:
    return [code for code, _guidance in validation_guidance_items()]


def test_every_registered_code_has_a_proven_repair_or_a_reason() -> None:
    assert len({case.id for case in CASES}) == len(CASES)
    assert not _unproven_guidance(REGISTERED_ERROR_CODES, _live_codes())


def test_the_closure_reports_new_lost_and_stale_entries() -> None:
    live, registered = _live_codes(), REGISTERED_ERROR_CODES
    new = "brand_new_code"
    assert _unproven_guidance(registered | {new}, live) == [f"no repair and no reason: {new}"]
    assert _unproven_guidance(registered | {new}, [*live, new]) == [f"no repair case: {new}"]
    without = [case for case in CASES if case.code != "gate_missing_condition"]
    assert _unproven_guidance(registered, live, without) == ["no repair case: gate_missing_condition"]
    assert _unproven_guidance(registered, live, unproven=UNPROVEN | {"gate_missing_condition"}) == [
        "listed as unproven but has a case: gate_missing_condition"
    ]
    assert _unproven_guidance(registered, live, without_repair=WITHOUT_REPAIR | {"retired_code"}) == ["not a registered code: retired_code"]
    lost = [code for code in live if code != "gate_missing_condition"]
    assert _unproven_guidance(registered, lost) == [
        "no repair and no reason: gate_missing_condition",
        "serves no repair: gate_missing_condition",
    ]


def _name_proposal(code: str, name: str) -> Any:
    if code == "node_id_invalid":
        return _graph(_step(name, "rows", "main"))
    if code == "output_name_invalid":
        return _graph(_step("copy", "rows", name), outputs=(name,))
    if code == "scope_name_invalid":
        return _collector_graph(scope_name=name)
    if code == "connection_label_invalid":
        return _edit(_graph(_step("copy", name, "main")), _source(on_success=name))
    if code == "row_union_branch_invalid":
        arms = (_ARMS[0] | {"input": name}, _ARMS[1])
        return _graph(
            _gate("fork_rows", "rows", [name, "right"]), *arms, _union(branches={name: "left_done", "right": "right_done"}), _AFTER
        )
    if code == "row_union_on_success_invalid":
        return _graph(_FORK, *_ARMS, _union(on_success=name), _AFTER | {"input": name})
    return _edit(_graph(_step("copy", "rows", "main")), _named_source(name))


_LETTER = "starts with a letter and"
_WIDER = "starts with a letter, a digit or one underscore and"


@pytest.mark.parametrize(
    ("code", "limit", "first_characters", "good", "bad"),
    [
        ("source_name_invalid", _MAX_NODE_NAME_LENGTH, _LETTER, ("b", "a-b_9"), ("9a", "_a", "Orders", "a b", "a.b")),
        ("node_id_invalid", _MAX_NODE_NAME_LENGTH, _LETTER, ("b", "A-b_9"), ("9a", "_a", "a b", "a.b")),
        ("output_name_invalid", _MAX_NODE_NAME_LENGTH, _WIDER, ("b", "9a", "_a", "a-b_9"), ("__a", "-a", "Main", "a b", "a.b")),
        ("scope_name_invalid", _MAX_NODE_NAME_LENGTH, _LETTER, ("b", "A-b_9"), ("9a", "_a", "a b", "a.b")),
        ("connection_label_invalid", _MAX_CONNECTION_NAME_LENGTH, _WIDER, ("b", "9a", "_a", "A-b_9"), ("__a", "-a", "a b", "a.b")),
        ("row_union_branch_invalid", _MAX_CONNECTION_NAME_LENGTH, _WIDER, ("b", "9a", "_a", "A-b_9"), ("__a", "-a", "a b", "a.b")),
        ("row_union_on_success_invalid", _MAX_CONNECTION_NAME_LENGTH, _WIDER, ("b", "9a", "_a", "A-b_9"), ("__a", "-a", "a b", "a.b")),
    ],
    ids=["source", "node", "output", "scope", "connection", "union_branch", "union_release"],
)
def test_name_repairs_state_the_rule_the_validator_applies(
    code: str, limit: int, first_characters: str, good: tuple[str, ...], bad: tuple[str, ...], tmp_path: Path
) -> None:
    guidance = explain_validation_code(code)
    assert guidance is not None
    repair = guidance[1]
    assert f"of 1-{limit} characters that {first_characters} uses only letters, digits, underscores and hyphens" in repair
    # "lowercase" is a rule for sources and outputs; for nodes only a queue has it.
    assert ("Choose a lowercase" in repair) is (code in {"source_name_invalid", "output_name_invalid"})
    for label in _RESERVED_EDGE_LABELS:
        assert f"'{label}'" in repair

    def refused(name: str) -> bool:
        errors = _propose(_name_proposal(code, name)(tmp_path), tmp_path).result.validation.errors
        return code in {error.error_code for error in errors}

    longest = "a" * limit
    assert [name for name in (*good, longest) if refused(name)] == []
    assert [name for name in (*bad, longest + "a", *sorted(_RESERVED_EDGE_LABELS)) if not refused(name)] == []


def _policy(kind: str, value: str) -> Any:
    if kind == "node_type":
        return _graph(_step("copy", "rows", "main", node_type=value))
    if kind == "scope_policy":
        return _collector_graph(scope_policy=value)
    if kind == "collision_policy":
        return _edit(_graph(_step("copy", "rows", "main")), _output_options(mode="write", collision_policy=value))
    return _merge_graph(**{"timeout_seconds": 5, kind: value})


@pytest.mark.parametrize(
    ("kind", "vocabulary", "codes", "phrase"),
    [
        ("node_type", COMPOSER_NODE_TYPES, {"unknown_node_type"}, "node kinds: {}."),
        (
            "policy",
            get_args(CoalesceSettings.model_fields["policy"].annotation),
            {"coalesce_policy_invalid", "coalesce_policy_quorum_unsupported"},
            "Set policy to one of: {} — and merge",
        ),
        (
            "merge",
            get_args(CoalesceSettings.model_fields["merge"].annotation),
            {"coalesce_merge_invalid", "coalesce_merge_select_unsupported"},
            "merge to one of: {}.",
        ),
        (
            "scope_policy",
            get_args(ScopeSettings.model_fields["policy"].annotation),
            {"collector_scope_policy_invalid"},
            "Set scope_policy to {} There is no default",
        ),
        (
            "collision_policy",
            get_args(OutputCollisionPolicy),
            {"file_sink_write_policy_invalid"},
            "options.mode='write' with collision_policy {},",
        ),
    ],
    ids=["node_type", "coalesce_policy", "coalesce_merge", "scope_policy", "collision_policy"],
)
def test_repairs_name_exactly_the_values_the_validator_accepts(
    kind: str, vocabulary: Iterable[str], codes: set[str], phrase: str, tmp_path: Path
) -> None:
    def refused(value: str) -> bool:
        errors = _propose(_policy(kind, value)(tmp_path), tmp_path).result.validation.errors
        # The sink's own options model refuses some write policies before the shared check does.
        return bool((codes | {"plugin_options_invalid"}) & {error.error_code for error in errors})

    before, after = phrase.split("{}")
    accepted = {value for value in vocabulary if not refused(value)}
    assert accepted
    assert refused("no_such_value")
    for code in sorted(codes):
        guidance = explain_validation_code(code)
        assert guidance is not None
        text = " ".join(guidance)
        named = text[text.index(before) + len(before) :]
        named = named[: named.index(after)]
        assert {value for value in vocabulary if re.search(rf"\b{value}\b", named)} == accepted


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
