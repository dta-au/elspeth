from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.required_controls import required_control_refusal
from elspeth.web.composer.tools import build_set_pipeline_candidate
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution import validation as validation_module
from elspeth.web.plugin_policy.coverage import control_coverage_findings
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.integration.web.test_plugin_policy_end_to_end import (
    _required_control_posture,
)
from tests.unit.web.composer.test_planner_authoring_aids import (
    _custody_context,
    _empty_state,
)
from tests.unit.web.composer.test_required_control_autowire import (
    _INLINE_CONTENT,
    _bare_llm_candidate,
    _with_authored_controls,
)

_REASON = "inter_query_control_required"
_CAPABILITIES = (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY)
_REPAIR = "Make two model steps and put the required control between them."


def _ordered_candidate() -> dict[str, Any]:
    queries = [
        {
            "name": "summary",
            "input_fields": {"text": "body"},
            "template": "Summarise {{ row.text }}.",
        },
        {
            "name": "verdict",
            "input_fields": {"summary": "summary_assessment"},
            "template": "Judge {{ row.summary }}.",
        },
    ]
    candidate = _bare_llm_candidate(
        queries=queries,
        query_input_mode="ordered",
        required_input_fields=["body"],
        prompt_template="Unused fallback for {{ row.body }}.",
    )
    candidate = _with_authored_controls(candidate, llm_id="assess_ticket")
    candidate["nodes"][-1]["options"]["fields"] = [
        "summary_assessment",
        "verdict_assessment",
    ]
    return candidate


def _controlled_model(
    node_id: str,
    input_stream: str,
    output_stream: str,
    *,
    input_field: str,
    response_field: str,
) -> list[dict[str, Any]]:
    shielded = f"{node_id}_shielded"
    answered = f"{node_id}_answered"
    return [
        {
            "id": f"{node_id}_prompt_control",
            "node_type": "transform",
            "plugin": "aws_bedrock_prompt_shield",
            "input": input_stream,
            "on_success": shielded,
            "on_error": "discard",
            "options": {
                "profile": "prompt-approved",
                "fields": [input_field],
                "schema": {"mode": "observed"},
            },
        },
        {
            "id": node_id,
            "node_type": "transform",
            "plugin": "llm",
            "input": shielded,
            "on_success": answered,
            "on_error": "discard",
            "options": {
                "profile": "sonnet",
                "system_prompt": "Assess the supplied text.",
                "prompt_template": f"Assess {{{{ row.{input_field} }}}}.",
                "required_input_fields": [input_field],
                "response_field": response_field,
                "schema": {"mode": "observed"},
            },
        },
        {
            "id": f"{node_id}_content_control",
            "node_type": "transform",
            "plugin": "aws_bedrock_content_safety",
            "input": answered,
            "on_success": output_stream,
            "on_error": "discard",
            "options": {
                "profile": "content-approved",
                "fields": [response_field],
                "schema": {"mode": "observed"},
                "source": "OUTPUT",
            },
        },
    ]


def _two_step_candidate() -> dict[str, Any]:
    candidate = deepcopy(_bare_llm_candidate())
    candidate["nodes"] = [
        *_controlled_model(
            "summarise",
            "rows",
            "summary_ready",
            input_field="body",
            response_field="summary",
        ),
        *_controlled_model(
            "judge",
            "summary_ready",
            "assessed",
            input_field="summary",
            response_field="verdict",
        ),
    ]
    return candidate


def _uncompilable_ordered_candidate() -> dict[str, Any]:
    candidate = _ordered_candidate()
    model = next(node for node in candidate["nodes"] if node["plugin"] == "llm")
    model["options"]["queries"][1]["input_fields"] = {"summary": "verdict_assessment"}
    return candidate


def _build(tmp_path: Path, candidate: dict[str, Any], *, view, snapshot):
    context = _custody_context(tmp_path, _INLINE_CONTENT, view=view, snapshot=snapshot)
    built = build_set_pipeline_candidate(candidate, _empty_state(), context)
    return built, context


def _validation_messages(built) -> str:
    errors = built.result.validation.errors
    if not errors:
        return "Candidate was accepted; validation errors: none."
    return "\n".join(f"{error.error_code or '<no error code>'}: {error.message}" for error in errors)


def _recommended_snapshot(
    snapshot: PluginAvailabilitySnapshot,
) -> PluginAvailabilitySnapshot:
    return PluginAvailabilitySnapshot.create(
        policy_hash=snapshot.policy_hash,
        principal_scope=snapshot.principal_scope,
        available=snapshot.available,
        unavailable=snapshot.unavailable,
        selected=snapshot.selected,
        usable_profile_aliases=snapshot.usable_profile_aliases,
        selected_profile_aliases=snapshot.selected_profile_aliases,
        binding_generation_fingerprint=snapshot.binding_generation_fingerprint,
        control_modes=tuple((capability, ControlMode.RECOMMEND) for capability in _CAPABILITIES),
        authority=snapshot.authority,
        power_automate_allowed_origins=snapshot.power_automate_allowed_origins,
    )


def test_ordered(tmp_path: Path) -> None:
    (tmp_path / "outputs").mkdir()
    _settings, snapshot, _profiles, view = _required_control_posture(tmp_path)
    built, _context = _build(tmp_path, _ordered_candidate(), view=view, snapshot=snapshot)
    assert built.acceptable, _validation_messages(built)

    # Required controls are decided where a change is admitted, not where it is built.
    refusal = required_control_refusal(_empty_state(), built.result.updated_state, snapshot, view)
    assert refusal is not None
    assert {control.capability for control in refusal.missing_controls} == set(_CAPABILITIES)
    assert _REASON in refusal.message, refusal.message
    assert _REPAIR in refusal.message, refusal.message


def test_each_required_capability_reports_the_new_reason(tmp_path: Path) -> None:
    (tmp_path / "outputs").mkdir()
    _settings, snapshot, _profiles, view = _required_control_posture(tmp_path)
    recommended = _recommended_snapshot(snapshot)
    recommended_view = PolicyCatalogView(view._full, recommended, view._profiles)
    built, _context = _build(tmp_path, _ordered_candidate(), view=recommended_view, snapshot=recommended)
    assert built.acceptable, _validation_messages(built)

    state = built.result.updated_state
    assert {
        capability: tuple(finding.reason for finding in control_coverage_findings(state, capability)) for capability in _CAPABILITIES
    } == dict.fromkeys(_CAPABILITIES, (_REASON,))


def test_recommended_controls_do_not_refuse_the_ordered_step(tmp_path: Path) -> None:
    (tmp_path / "outputs").mkdir()
    _settings, snapshot, _profiles, view = _required_control_posture(tmp_path)
    recommended = _recommended_snapshot(snapshot)
    recommended_view = PolicyCatalogView(view._full, recommended, view._profiles)
    built, _context = _build(tmp_path, _ordered_candidate(), view=recommended_view, snapshot=recommended)
    assert built.acceptable, _validation_messages(built)


def test_uncompilable_ordered_plan_uses_the_ordinary_option_error(
    tmp_path: Path,
) -> None:
    (tmp_path / "outputs").mkdir()
    _settings, snapshot, _profiles, view = _required_control_posture(tmp_path)
    built, _context = _build(tmp_path, _uncompilable_ordered_candidate(), view=view, snapshot=snapshot)

    assert not built.acceptable, _validation_messages(built)
    [error] = built.result.validation.errors
    assert error.error_code == "plugin_options_invalid", error.message
    assert _REASON not in error.message, error.message


def test_two_controlled_steps_clear_required_control_coverage(tmp_path: Path) -> None:
    (tmp_path / "outputs").mkdir()
    settings, snapshot, profiles, view = _required_control_posture(tmp_path)
    built, context = _build(tmp_path, _two_step_candidate(), view=view, snapshot=snapshot)
    assert built.acceptable, _validation_messages(built)

    result = validation_module.validate_pipeline(
        built.result.updated_state,
        settings,
        yaml_generator,
        plugin_snapshot=snapshot,
        profile_registry=profiles,
        catalog=create_catalog_service(),
        secret_service=None,
        user_id=None,
        session_id=context.session_id,
    )
    checks = {
        check.name: check.passed for check in result.checks if check.name in {"required_control_availability", "required_control_coverage"}
    }
    assert checks == {
        "required_control_availability": True,
        "required_control_coverage": True,
    }
