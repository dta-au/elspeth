"""Offline required-control admission and authored wiring fixtures."""

from __future__ import annotations

import json
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, get_args, get_type_hints

import pytest

from elspeth.contracts.plugin_capabilities import ControlMode, ControlRole, PluginCapability
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.planner_authoring_aids import build_planner_authoring_aids
from elspeth.web.composer.prompts import CATALOG_CONTEXT_PREFIX
from elspeth.web.composer.state import CompositionState, MissingRequiredControl, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.plugin_policy.coverage import ControlCoverageFinding, control_coverage_findings
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from tests.unit.web.composer.test_planner_authoring_aids import _guardrail_profile_view

_INLINE_CONTENT = "ticket_id,body\nT-1001,Cannot log in since the update\n"

# The two missing-control entries the guardrail fixture's refusals name, as the wire carries them.
PROMPT_SHIELD_ENTRY = {
    "control_capability": "prompt_shield",
    "control_role": "input",
    "control_plugin": "aws_bedrock_prompt_shield",
    "uncovered_llm_steps": 1,
}
CONTENT_SAFETY_ENTRY = {
    "control_capability": "content_safety",
    "control_role": "output",
    "control_plugin": "aws_bedrock_content_safety",
    "uncovered_llm_steps": 1,
}


# The two-capability, one-reason-each refusal measures 663 bytes after each
# reason gained its required first-step repair. Keep headroom bounded without
# making the message grow with the number of model steps.
REFUSAL_MESSAGE_CAP_BYTES = 768


def assert_bounded_refusal_naming(message: str, capabilities: Iterable[str]) -> None:
    """The refusal fits the cap and sends the planner to the aid for every control it names."""
    assert len(message.encode("utf-8")) <= REFUSAL_MESSAGE_CAP_BYTES
    for capability in capabilities:
        assert f"authoring_aids.{capability}" in message


# The planner sends its aids as one reference message holding exactly these keys.
_PLANNER_AIDS_MESSAGE_KEYS = frozenset({"authoring_aids", "schema_contract_evidence"})


def authoring_aids_sent(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """The ``authoring_aids`` one provider request carried, parsed from whichever owned envelope holds them.

    Freeform compose sends the catalog context (``CATALOG_CONTEXT_PREFIX`` then JSON); the
    planner and its escape hatch send a JSON object with exactly the planner's aid keys.
    Exactly one carrier must be present: none, or two, fails.
    """
    carried: list[Any] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, str):
            continue
        if content.startswith(CATALOG_CONTEXT_PREFIX + "\n"):
            carried.append(json.loads(content.removeprefix(CATALOG_CONTEXT_PREFIX + "\n"))["authoring_aids"])
            continue
        try:
            value = json.loads(content)
        except json.JSONDecodeError:
            continue
        if type(value) is dict and set(value) == _PLANNER_AIDS_MESSAGE_KEYS:
            carried.append(value["authoring_aids"])
    (aids,) = carried
    assert isinstance(aids, dict)
    return aids


def test_authoring_aids_instrument_reads_each_envelope_and_refuses_none_or_two() -> None:
    aids = {"content_safety": {"rules": []}}
    freeform = {"role": "user", "content": CATALOG_CONTEXT_PREFIX + "\n" + json.dumps({"authoring_aids": aids})}
    planner = {"role": "user", "content": json.dumps({"authoring_aids": aids, "schema_contract_evidence": {}})}
    unrelated = {"role": "user", "content": json.dumps({"authoring_aids": aids, "intent": "x"})}
    assert authoring_aids_sent([freeform]) == aids
    assert authoring_aids_sent([planner, unrelated]) == aids
    for messages in ([], [unrelated], [freeform, planner]):
        with pytest.raises(ValueError):
            authoring_aids_sent(messages)


def _bare_llm_candidate(**llm_option_overrides: Any) -> dict[str, Any]:
    """csv -> llm -> json with NO controls: both coverage findings fire."""
    options: dict[str, Any] = {
        "profile": "sonnet",
        "system_prompt": "You assess support tickets. Reply with a brief assessment only.",
        "prompt_template": "Assess support ticket {{ row.ticket_id }}: {{ row.body }}. Reply briefly.",
        "required_input_fields": ["ticket_id", "body"],
        "response_field": "assessment",
        "schema": {"mode": "observed"},
    }
    options.update(llm_option_overrides)
    return {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "options": {
                "schema": {
                    "mode": "flexible",
                    "fields": ["ticket_id: str", "body: str"],
                    "guaranteed_fields": ["ticket_id", "body"],
                }
            },
            "on_validation_failure": "discard",
            "inline_blob": {
                "filename": "support_tickets.csv",
                "mime_type": "text/csv",
                "content": _INLINE_CONTENT,
                "description": "Literal rows the user pasted into chat",
            },
        },
        "nodes": [
            {
                "id": "assess_ticket",
                "node_type": "transform",
                "plugin": "llm",
                "input": "rows",
                "on_success": "assessed",
                "on_error": "discard",
                "options": options,
            }
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": "assessed",
                "plugin": "json",
                "options": {
                    "path": "outputs/assessments.json",
                    "format": "json",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": "Assess tickets", "description": "One llm assessment per ticket."},
    }


def _with_authored_controls(arguments: dict[str, Any], *, llm_id: str) -> dict[str, Any]:
    drafted = deepcopy(arguments)
    original = next(node for node in drafted["nodes"] if node["id"] == llm_id)
    index = drafted["nodes"].index(original)
    input_fields = original["options"]["required_input_fields"]
    response_field = original["options"]["response_field"]
    shield = {
        "id": "screen_prompt",
        "node_type": "transform",
        "plugin": "aws_bedrock_prompt_shield",
        "input": original["input"],
        "on_success": "shielded_rows",
        "on_error": "discard",
        "options": {"profile": "prompt-approved", "fields": input_fields, "schema": {"mode": "observed"}},
    }
    safety = {
        "id": "screen_response",
        "node_type": "transform",
        "plugin": "aws_bedrock_content_safety",
        "input": "llm_response",
        "on_success": original["on_success"],
        "on_error": "discard",
        "options": {"profile": "content-approved", "fields": [response_field], "schema": {"mode": "observed"}, "source": "OUTPUT"},
    }
    original["input"] = shield["on_success"]
    original["on_success"] = safety["input"]
    drafted["nodes"][index : index + 1] = [shield, original, safety]
    return drafted


@pytest.mark.parametrize("count", [1, 3, 10])
def test_required_control_refusal_is_flat_and_does_not_publish_nodes(tmp_path: Path, count: int) -> None:
    from elspeth.web.composer.required_controls import required_control_refusal
    from elspeth.web.composer.state import MissingRequiredControl

    selected_view, selected_snapshot = _guardrail_profile_view(tmp_path)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=selected_snapshot.policy_hash,
        principal_scope=selected_snapshot.principal_scope,
        available=selected_snapshot.available,
        unavailable=selected_snapshot.unavailable,
        selected=selected_snapshot.selected,
        usable_profile_aliases=selected_snapshot.usable_profile_aliases,
        selected_profile_aliases=selected_snapshot.selected_profile_aliases,
        binding_generation_fingerprint=selected_snapshot.binding_generation_fingerprint,
        control_modes=((PluginCapability.PROMPT_SHIELD, ControlMode.REQUIRED),),
    )
    view = PolicyCatalogView(selected_view._full, snapshot, selected_view._profiles)
    authored = NodeSpec.from_dict(_bare_llm_candidate()["nodes"][0])
    source = SourceSpec(plugin="csv", on_success="rows", options={"schema": {"mode": "observed"}}, on_validation_failure="discard")
    before = CompositionState(sources={"source": source}, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    after = replace(before, nodes=tuple(replace(authored, id=f"protected_{index}") for index in range(count)), version=2)
    node_ids = {node.id for node in after.nodes}
    refusal = required_control_refusal(before, after, snapshot, view)
    assert refusal is not None
    assert refusal.missing_controls == (
        MissingRequiredControl(PluginCapability.PROMPT_SHIELD, ControlRole.INPUT, "aws_bedrock_prompt_shield", count),
    )
    # Bounded by the number of controls, never by the steps: the count rides in the typed entry.
    assert_bounded_refusal_naming(refusal.message, ["prompt_shield"])
    result = refusal.tool_result(before)
    (entry,) = result.validation.errors
    assert entry.missing_controls == refusal.missing_controls
    assert result.to_dict()["validation"]["errors"][0]["missing_controls"] == [{**PROMPT_SHIELD_ENTRY, "uncovered_llm_steps": count}]
    assert result.updated_state is before
    assert not result.updated_state.nodes
    assert {node.id for node in after.nodes} == node_ids
    assert not result.success
    assert result.validation.errors[0].error_code == "required_control_coverage"


def test_new_finding_kind_is_distinct_from_existing_finding(tmp_path: Path) -> None:
    from elspeth.web.composer.required_controls import added_required_control_findings

    view, snapshot = _guardrail_profile_view(tmp_path)
    authored = NodeSpec.from_dict(_bare_llm_candidate()["nodes"][0])
    before = CompositionState(sources={}, nodes=(authored,), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    after = replace(before, nodes=(replace(authored, options={"required_input_fields": [], "prompt_template": "{{ row[key] }}"}),))
    distinct = added_required_control_findings(before, after, snapshot, view)
    assert {(gap.finding.capability, gap.finding.reason, gap.finding.component_id) for gap in distinct} == {
        (PluginCapability.PROMPT_SHIELD, "input_fields_unprovable", authored.id),
    }


def test_required_shield_refuses_images_once_and_does_not_block_an_unrelated_edit(tmp_path: Path) -> None:
    from elspeth.web.composer.required_controls import added_required_control_findings, required_control_refusal

    selected_view, selected_snapshot = _guardrail_profile_view(tmp_path)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=selected_snapshot.policy_hash,
        principal_scope=selected_snapshot.principal_scope,
        available=selected_snapshot.available,
        unavailable=selected_snapshot.unavailable,
        selected=selected_snapshot.selected,
        usable_profile_aliases=selected_snapshot.usable_profile_aliases,
        selected_profile_aliases=selected_snapshot.selected_profile_aliases,
        binding_generation_fingerprint=selected_snapshot.binding_generation_fingerprint,
        control_modes=((PluginCapability.PROMPT_SHIELD, ControlMode.REQUIRED),),
    )
    view = PolicyCatalogView(selected_view._full, snapshot, selected_view._profiles)
    before = _guarded_llm_with_error_sink(response_control=True)
    shield, model, safety = before.nodes
    model = replace(model, options={**model.options, "image_inputs": [{"field": "page", "format": "png"}]})
    stored = replace(before, nodes=(shield, model, safety), version=before.version + 1)

    [gap] = added_required_control_findings(before, stored, snapshot, view)
    refusal = required_control_refusal(before, stored, snapshot, view)
    validation = view.validate_authored_state(stored)

    assert gap.finding.reason == "input_media_unsupported"
    assert refusal is not None
    assert refusal.message == (
        "Nothing changed; missing_controls counts every new or widened model step. Follow authoring_aids.prompt_shield. "
        "1 model step has input_media_unsupported; first 'assess_ticket': "
        'The step "assess_ticket" sends images to the model, and no prompt shield can read images. '
        "Read the text out of the document first, check it with the prompt shield, then give the text to the model."
    )
    assert refusal.missing_controls == (
        MissingRequiredControl(PluginCapability.PROMPT_SHIELD, ControlRole.INPUT, "aws_bedrock_prompt_shield", 1),
    )
    assert any(refusal.message.endswith(finding.message) for finding in validation.findings_for("required_control_coverage"))

    unrelated = replace(stored, metadata=replace(stored.metadata, description="Unrelated description edit"), version=stored.version + 1)
    assert required_control_refusal(stored, unrelated, snapshot, view) is None


def test_planner_shield_insertion_keeps_the_image_finding_without_repeating_the_refusal(tmp_path: Path) -> None:
    from elspeth.web.composer.required_controls import added_required_control_findings, required_control_refusal

    selected_view, selected_snapshot = _guardrail_profile_view(tmp_path)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=selected_snapshot.policy_hash,
        principal_scope=selected_snapshot.principal_scope,
        available=selected_snapshot.available,
        unavailable=selected_snapshot.unavailable,
        selected=selected_snapshot.selected,
        usable_profile_aliases=selected_snapshot.usable_profile_aliases,
        selected_profile_aliases=selected_snapshot.selected_profile_aliases,
        binding_generation_fingerprint=selected_snapshot.binding_generation_fingerprint,
        control_modes=((PluginCapability.PROMPT_SHIELD, ControlMode.REQUIRED),),
    )
    view = PolicyCatalogView(selected_view._full, snapshot, selected_view._profiles)
    shielded = _guarded_llm_with_error_sink(response_control=True)
    shield, model, safety = shielded.nodes
    model = replace(model, options={**model.options, "image_inputs": [{"field": "page", "format": "png"}]})
    before = replace(shielded, nodes=(replace(model, input="rows"), safety), version=1)
    after = replace(shielded, nodes=(shield, model, safety), version=2)

    assert [finding.reason for finding in control_coverage_findings(before, PluginCapability.PROMPT_SHIELD)] == ["input_media_unsupported"]
    assert [finding.reason for finding in control_coverage_findings(after, PluginCapability.PROMPT_SHIELD)] == ["input_media_unsupported"]
    assert added_required_control_findings(before, after, snapshot, view) == ()
    assert required_control_refusal(before, after, snapshot, view) is None
    assert [finding.error_code for finding in view.validate_authored_state(after).findings_for("required_control_coverage")] == [
        "required_control_coverage"
    ]


def _guarded_llm_with_error_sink(*, response_control: bool) -> CompositionState:
    """csv -> shield -> llm -> (content safety?) -> assessed, with the llm's on_error on its own sink."""
    drafted = _with_authored_controls(_bare_llm_candidate(), llm_id="assess_ticket")
    shield, llm, safety = (NodeSpec.from_dict(node) for node in drafted["nodes"])
    llm = replace(llm, on_error="errors")
    nodes = (shield, llm, safety) if response_control else (shield, replace(llm, on_success="assessed"))
    sink_options = {"format": "json", "schema": {"mode": "observed"}, "mode": "write", "collision_policy": "auto_increment"}
    outputs = (
        OutputSpec(name="assessed", plugin="json", options={"path": "outputs/assessed.json", **sink_options}, on_write_failure="discard"),
        OutputSpec(name="errors", plugin="json", options={"path": "outputs/errors.json", **sink_options}, on_write_failure="discard"),
    )
    source = SourceSpec(plugin="csv", on_success="rows", options={"schema": {"mode": "observed"}}, on_validation_failure="discard")
    return CompositionState(
        sources={"source": source},
        nodes=nodes,
        edges=(),
        outputs=outputs,
        metadata=PipelineMetadata(),
        version=2 if response_control else 1,
    )


def test_partial_repair_of_a_gap_the_graph_already_had_is_not_a_new_gap(tmp_path: Path) -> None:
    # The step already lacked content safety. The edit adds it on the success
    # path; the step's on_error sink cannot take a control, so the step keeps
    # a narrower gap. That is the repair the refusal teaches, not a new gap.
    from elspeth.web.composer.required_controls import added_required_control_findings, required_control_refusal

    view, snapshot = _guardrail_profile_view(tmp_path)
    before = _guarded_llm_with_error_sink(response_control=False)
    after = _guarded_llm_with_error_sink(response_control=True)
    assert [(f.reason, f.component_id) for f in control_coverage_findings(before, PluginCapability.CONTENT_SAFETY)] == [
        ("output_not_post_dominated", "assess_ticket"),
        ("output_error_route_not_post_dominated", "assess_ticket"),
    ]
    assert [(f.reason, f.uncovered_stream) for f in control_coverage_findings(after, PluginCapability.CONTENT_SAFETY)] == [
        ("output_error_route_not_post_dominated", "errors")
    ]

    assert added_required_control_findings(before, after, snapshot, view) == ()
    assert required_control_refusal(before, after, snapshot, view) is None


def test_widening_a_gap_the_graph_already_had_is_a_new_gap(tmp_path: Path) -> None:
    # The reverse edit: removing the response control turns the error-route-only
    # gap into a general one. The same step's gap got worse, so it is refused.
    from elspeth.web.composer.required_controls import added_required_control_findings

    view, snapshot = _guardrail_profile_view(tmp_path)
    narrow = _guarded_llm_with_error_sink(response_control=True)
    wide = replace(_guarded_llm_with_error_sink(response_control=False), version=3)
    worse = added_required_control_findings(narrow, wide, snapshot, view)
    assert [(gap.finding.capability, gap.finding.reason, gap.finding.component_id) for gap in worse] == [
        (PluginCapability.CONTENT_SAFETY, "output_not_post_dominated", "assess_ticket"),
        (PluginCapability.CONTENT_SAFETY, "output_error_route_not_post_dominated", "assess_ticket"),
    ]


def test_a_second_uncovered_step_under_an_existing_id_is_a_new_gap(tmp_path: Path) -> None:
    # A duplicated step id is a validation error, but a freeform draft is
    # checked for coverage before acceptability. A second uncovered LLM step
    # under the id of one that already lacked the control is a new gap, not
    # the old one.
    from elspeth.web.composer.required_controls import added_required_control_findings

    view, snapshot = _guardrail_profile_view(tmp_path)
    before = _guarded_llm_with_error_sink(response_control=False)
    shield, llm = before.nodes
    after = replace(before, nodes=(shield, llm, replace(llm, on_success="assessed", on_error=None)), version=5)
    assert [(f.reason, f.component_id) for f in control_coverage_findings(after, PluginCapability.CONTENT_SAFETY)] == [
        ("output_not_post_dominated", "assess_ticket"),
        ("output_error_route_not_post_dominated", "assess_ticket"),
        ("output_not_post_dominated", "assess_ticket"),
    ]

    added = added_required_control_findings(before, after, snapshot, view)
    assert [(gap.finding.capability, gap.finding.component_id) for gap in added] == [
        (PluginCapability.CONTENT_SAFETY, "assess_ticket"),
        (PluginCapability.CONTENT_SAFETY, "assess_ticket"),
        (PluginCapability.CONTENT_SAFETY, "assess_ticket"),
    ]


@pytest.mark.parametrize("edit", ["unrelated", "remove-narrow-copy"])
def test_a_duplicated_step_with_mixed_gaps_does_not_block_other_edits(tmp_path: Path, edit: str) -> None:
    # A saved draft already holds two steps under one id: one with a narrow
    # gap, one with a wide gap. Leaving them as they are, or deleting the
    # narrow copy, adds no uncovered step and makes no gap worse.
    from elspeth.web.composer.required_controls import added_required_control_findings

    view, snapshot = _guardrail_profile_view(tmp_path)
    narrow = _guarded_llm_with_error_sink(response_control=True)
    shield, llm, safety = narrow.nodes
    wide_copy = replace(llm, on_success="assessed", on_error=None)
    before = replace(narrow, nodes=(shield, llm, safety, wide_copy), version=6)
    assert sorted(f.reason for f in control_coverage_findings(before, PluginCapability.CONTENT_SAFETY)) == [
        "output_error_route_not_post_dominated",
        "output_not_post_dominated",
    ]
    after = replace(before, version=7) if edit == "unrelated" else replace(narrow, nodes=(shield, wide_copy), version=7)

    assert added_required_control_findings(before, after, snapshot, view) == ()


@pytest.mark.parametrize(
    ("before", "after", "worse"),
    [
        ((), ("output_not_post_dominated",), True),
        (("output_not_post_dominated",), ("output_not_post_dominated",), False),
        (("output_not_post_dominated",), ("output_not_post_dominated", "output_not_post_dominated"), True),
        (("output_error_route_not_post_dominated", "output_not_post_dominated"), ("output_not_post_dominated",), False),
        (("output_error_route_not_post_dominated",) * 2, ("output_error_route_not_post_dominated", "output_not_post_dominated"), True),
        (("output_not_post_dominated",), ("a_reason_this_release_does_not_rank",), True),
        (("a_reason_this_release_does_not_rank",), ("output_error_route_not_post_dominated",), True),
    ],
)
def test_site_gaps_compare_widest_first_and_fail_closed(before: tuple[str, ...], after: tuple[str, ...], worse: bool) -> None:
    from elspeth.web.composer.required_controls import site_gap_worsened

    assert site_gap_worsened(before, after) is worse


def test_every_coverage_reason_has_a_severity_rank() -> None:
    from elspeth.web.composer.required_controls import GAP_REASON_RANK

    reasons = set(get_args(get_type_hints(ControlCoverageFinding)["reason"]))
    assert reasons
    assert set(GAP_REASON_RANK) == reasons


@pytest.mark.parametrize(
    ("before", "after", "worse"),
    [
        ("output_not_post_dominated", "output_error_route_not_post_dominated", False),
        ("output_not_post_dominated", "output_validation_failure_route_not_post_dominated", False),
        ("output_error_route_not_post_dominated", "output_not_post_dominated", True),
        ("output_validation_failure_route_not_post_dominated", "output_not_post_dominated", True),
        ("input_fields_unprovable", "input_not_dominated", False),
        ("input_not_dominated", "input_fields_unprovable", True),
        ("output_not_post_dominated", "output_not_post_dominated", False),
        ("output_not_post_dominated", "no_such_reason", True),
        ("no_such_reason", "output_error_route_not_post_dominated", True),
    ],
)
def test_gap_reason_order_refuses_only_a_worse_or_unknown_reason(before: str, after: str, worse: bool) -> None:
    from elspeth.web.composer.required_controls import gap_reason_worsened

    assert gap_reason_worsened(before, after) is worse


def test_required_control_without_selection_is_not_an_authoring_refusal(tmp_path: Path) -> None:
    from elspeth.web.composer.required_controls import required_control_refusal

    selected_view, selected_snapshot = _guardrail_profile_view(tmp_path)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=selected_snapshot.policy_hash,
        principal_scope=selected_snapshot.principal_scope,
        available=selected_snapshot.available,
        unavailable=selected_snapshot.unavailable,
        selected=tuple((capability, None) for capability, _ in selected_snapshot.selected),
        usable_profile_aliases=selected_snapshot.usable_profile_aliases,
        selected_profile_aliases=selected_snapshot.selected_profile_aliases,
        binding_generation_fingerprint=selected_snapshot.binding_generation_fingerprint,
        control_modes=selected_snapshot.control_modes,
    )
    view = PolicyCatalogView(selected_view._full, snapshot, selected_view._profiles)
    node = NodeSpec.from_dict(_bare_llm_candidate()["nodes"][0])
    after = CompositionState(sources={}, nodes=(node,), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)

    assert required_control_refusal(None, after, snapshot, view) is None


def test_a_refusal_naming_both_controls_names_aids_the_planner_receives(tmp_path: Path) -> None:
    from elspeth.web.composer.required_controls import required_control_refusal

    view, snapshot = _guardrail_profile_view(tmp_path)
    authored = NodeSpec.from_dict(_bare_llm_candidate()["nodes"][0])
    source = SourceSpec(plugin="csv", on_success="rows", options={"schema": {"mode": "observed"}}, on_validation_failure="discard")
    before = CompositionState(sources={"source": source}, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    after = replace(before, nodes=(authored,), version=2)
    refusal = required_control_refusal(before, after, snapshot, view)
    assert refusal is not None
    assert [control.to_dict() for control in refusal.missing_controls] == [CONTENT_SAFETY_ENTRY, PROMPT_SHIELD_ENTRY]
    # Both capabilities exercise the measured one-reason-each message bound.
    assert_bounded_refusal_naming(refusal.message, ["content_safety", "prompt_shield"])
    # The message sends the planner to authoring_aids.<capability>: every one it names is built for this policy.
    aids = build_planner_authoring_aids(view)
    assert {control.capability.value for control in refusal.missing_controls} <= set(aids)
    assert "no_such_aid" not in aids


@pytest.mark.parametrize("content_plugin", ["aws_bedrock_content_safety", "azure_content_safety"])
def test_one_refusal_names_every_distinct_repair_reason(tmp_path: Path, content_plugin: str) -> None:
    from elspeth.web.composer.required_controls import required_control_refusal

    selected_view, selected_snapshot = _guardrail_profile_view(tmp_path)
    selected_id = PluginId("transform", content_plugin)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=selected_snapshot.policy_hash,
        principal_scope=selected_snapshot.principal_scope,
        available=selected_snapshot.available | {selected_id},
        unavailable=tuple(entry for entry in selected_snapshot.unavailable if entry.plugin_id != selected_id),
        selected=tuple(
            (capability, selected_id if capability is PluginCapability.CONTENT_SAFETY else plugin)
            for capability, plugin in selected_snapshot.selected
        ),
        usable_profile_aliases=selected_snapshot.usable_profile_aliases,
        selected_profile_aliases=selected_snapshot.selected_profile_aliases,
        binding_generation_fingerprint=selected_snapshot.binding_generation_fingerprint,
        control_modes=((PluginCapability.CONTENT_SAFETY, ControlMode.REQUIRED),),
    )
    view = PolicyCatalogView(selected_view._full, snapshot, selected_view._profiles)
    source = SourceSpec(plugin="csv", on_success="first_in", options={"schema": {"mode": "observed"}}, on_validation_failure="discard")
    move_control = NodeSpec.from_dict(
        {
            **_bare_llm_candidate()["nodes"][0],
            "id": "move_check",
            "input": "first_in",
            "on_success": "move_done",
        }
    )
    discard_control = replace(move_control, id="discard_error", input="second_in", on_success="checked", on_error="errors")
    safety_options: dict[str, object] = {
        "fields": ["assessment"],
        "schema": {"mode": "observed"},
    }
    if content_plugin == "aws_bedrock_content_safety":
        safety_options.update({"profile": "content-approved", "source": "OUTPUT"})
    else:
        safety_options.update(
            {
                "endpoint": "https://safety.example.test",
                "api_key": {"secret_ref": "AZURE_CONTENT_SAFETY_KEY"},
                "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 0},
            }
        )
    safety = NodeSpec.from_dict(
        {
            "id": "check_discard_error",
            "node_type": "transform",
            "plugin": content_plugin,
            "input": "checked",
            "on_success": "main",
            "on_error": "discard",
            "options": safety_options,
        }
    )
    second_source = replace(source, on_success="second_in")
    before = CompositionState(sources={}, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    after = CompositionState(
        sources={"first": source, "second": second_source},
        nodes=(move_control, discard_control, safety),
        edges=(),
        outputs=(
            OutputSpec(
                name="move_done", plugin="json", options={"path": "move.json", "schema": {"mode": "observed"}}, on_write_failure="discard"
            ),
            OutputSpec(
                name="main", plugin="json", options={"path": "main.json", "schema": {"mode": "observed"}}, on_write_failure="discard"
            ),
            OutputSpec(
                name="errors", plugin="json", options={"path": "errors.json", "schema": {"mode": "observed"}}, on_write_failure="discard"
            ),
        ),
        metadata=PipelineMetadata(),
        version=2,
    )

    refusal = required_control_refusal(before, after, snapshot, view)
    assert refusal is not None
    assert "1 model step has output_not_post_dominated; first 'move_check'" in refusal.message
    assert "1 model step has output_error_route_not_post_dominated; first 'discard_error'" in refusal.message
    assert "Put the content safety step directly after 'move_check', with fields [assessment]" in refusal.message
    assert "Set 'discard_error' on_error to 'discard'." in refusal.message

    repaired_move = replace(move_control, on_success="move_check_output")
    repaired_safety = replace(
        safety,
        id="check_move",
        input="move_check_output",
        on_success="move_done",
    )
    repaired_discard = replace(discard_control, on_error="discard")
    repaired = replace(after, nodes=(repaired_move, repaired_safety, repaired_discard, safety), version=3)
    assert required_control_refusal(before, repaired, snapshot, view) is None
