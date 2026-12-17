"""Accept commits only what the proposal showed when required controls changed.

The server never adds a required control. When the deployment's safety-check
settings change between proposal and accept, accept answers as the proposal
step would under the accept-time policy: an edit that leaves an LLM step
without a required control it had before is refused whole
(``proposal_required_controls_changed``, naming the controls), and an edit
whose graph already lacked the control commits exactly as shown, with the gap
still in front of the composer as a required-control coverage finding.

Arms (same deployment; only ``plugin_control_modes`` differs):
- RECOMMEND at propose, REQUIRED at accept, over a graph that already holds the
  uncovered LLM step: accepted as shown (incremental and whole-graph), gap named.
- RECOMMEND at propose, REQUIRED at accept, whole graph into an empty session:
  every gap is new, so it is refused and nothing is committed.
- REQUIRED at neither: accepted, no control nodes.
"""

from __future__ import annotations

import json
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import SecretBytes

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.plugins.transforms.aws.guardrail_profiles import BedrockGuardrailProfileSettings
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import execute_tool
from elspeth.web.config import WebSettings
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.coverage import ControlCoverageFinding, control_coverage_findings
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from elspeth.web.sessions.converters import state_from_record
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.integration.web.composer.test_freeform_proposal_prevalidation import (
    _clean_advisor_checkpoint,
    _raw_tool_turn,
    _ScriptedProvider,
)
from tests.integration.web.composer.test_freeform_required_controls import (
    _incremental_textract_state,
    _node_plugins,
    _ProfileInventory,
    _textract_llm_mapper_args,
    _with_added_llm_step,
)
from tests.unit.web.composer.test_planner_authoring_aids import (
    _catalog_with_llm_source,
    _compiler_manager_with_llm_source,
)
from tests.unit.web.composer.test_required_control_autowire import CONTENT_SAFETY_ENTRY, PROMPT_SHIELD_ENTRY

CONTROL_PLUGINS = {"aws_bedrock_prompt_shield", "aws_bedrock_content_safety"}
BASE_PLUGINS = ["aws_textract_document_analysis", "llm", "field_mapper"]


def _policy(tmp_path: Path, *, required: bool) -> tuple[PolicyCatalogView, PluginAvailabilitySnapshot]:
    # Same deployment as test_freeform_required_controls._required_textract_policy;
    # only plugin_control_modes differs (absent = RECOMMEND).
    extra: dict[str, Any] = {}
    if required:
        extra["plugin_control_modes"] = {
            PluginCapability.PROMPT_SHIELD: ControlMode.REQUIRED,
            PluginCapability.CONTENT_SAFETY: ControlMode.REQUIRED,
        }
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=SecretBytes(b"0" * 32),
        deployment_aws_region="ap-southeast-2",
        aws_textract_profiles=({"alias": "acceptance-docs", "bucket": "operator-owned-docs", "key_prefix": "org/acme"},),
        llm_profiles={
            "sonnet": {
                "provider": "openrouter",
                "model": "anthropic/claude-sonnet-4.6",
                "credential_scope": "server",
                "credential_ref": "OPENROUTER_API_KEY",
            }
        },
        default_llm_profile="sonnet",
        plugin_allowlist=(
            "transform:aws_textract_document_analysis",
            "transform:aws_bedrock_prompt_shield",
            "transform:aws_bedrock_content_safety",
        ),
        plugin_preferences={
            PluginCapability.PROMPT_SHIELD: ("transform:aws_bedrock_prompt_shield",),
            PluginCapability.CONTENT_SAFETY: ("transform:aws_bedrock_content_safety",),
        },
        bedrock_guardrail_profiles=(
            BedrockGuardrailProfileSettings(
                alias="prompt-approved",
                plugin="aws_bedrock_prompt_shield",
                guardrail_identifier="operatorpromptguardrail",
                guardrail_version="1",
                region="ap-southeast-2",
            ),
            BedrockGuardrailProfileSettings(
                alias="content-approved",
                plugin="aws_bedrock_content_safety",
                guardrail_identifier="operatorcontentguardrail",
                guardrail_version="1",
                region="ap-southeast-2",
            ),
        ),
        bedrock_guardrail_default_profiles={
            "aws_bedrock_prompt_shield": "prompt-approved",
            "aws_bedrock_content_safety": "content-approved",
        },
        **extra,
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=_compiler_manager_with_llm_source(), settings=runtime)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime)
    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=_catalog_with_llm_source(),
        profiles=profiles,
        principal_scope="local:freeform-required-controls",
        secret_inventory=_ProfileInventory(),
        generation_key=b"freeform-required-controls-test-key",
    )
    return PolicyCatalogView(_catalog_with_llm_source(), snapshot, profiles), snapshot


# The (capability, role) pairs each refusal entry carries, as the server sends them.
PROMPT_SHIELD_PAIR = ("prompt_shield", "input")
CONTENT_SAFETY_PAIR = ("content_safety", "output")


def _coverage_gaps(state: CompositionState) -> list[ControlCoverageFinding]:
    """Every uncovered required-control site, from the coverage authority itself."""
    return [
        finding
        for capability in (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY)
        for finding in control_coverage_findings(state, capability)
    ]


def _gap_components(gaps: list[ControlCoverageFinding]) -> Counter[tuple[str, str]]:
    return Counter((gap.component_type, gap.component_id) for gap in gaps)


def _coverage_pushback(view: PolicyCatalogView, state: CompositionState) -> set[tuple[str, str]]:
    """The required-control gaps the composer is told about next, as (capability, role) pairs.

    Validation reports one ``required_control_coverage`` finding, and one entry, per coverage
    finding, attributed by component: the count per component must match the authority's.
    Those reports carry no typed capability, so the pairs come from the authority's findings.
    """
    result = view.validate_composition_state(state)
    reported = [f for f in result.policy_findings if f.error_code == "required_control_coverage"]
    gaps = _coverage_gaps(state)
    assert Counter((f.component_type, f.component_id) for f in reported) == _gap_components(gaps)
    entries = [e for e in (*result.validation.errors, *result.validation.warnings) if e.error_code == "required_control_coverage"]
    assert len(entries) == len(reported)
    return {(gap.capability.value, gap.role.value) for gap in gaps}


def _run_admission(tmp_path: Path, view: PolicyCatalogView, state: CompositionState) -> tuple[str, set[str], set[tuple[str, str]]]:
    """Ask the execute path's validation (``ExecutionService`` calls ``validate_pipeline``) whether this state may run.

    Returns (the failed check, its error codes, the (capability, role) pairs of the coverage
    findings). The errors carry no typed capability, so they are checked per component: one
    ``required_control_coverage`` error for each coverage finding of that component.
    """
    from unittest.mock import MagicMock

    from elspeth.web.execution.protocol import YamlGenerator
    from elspeth.web.execution.validation import validate_pipeline

    yaml_generator = MagicMock(spec=YamlGenerator)
    result = validate_pipeline(
        state,
        WebSettings(
            data_dir=tmp_path,
            composer_max_composition_turns=3,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=2,
            composer_timeout_seconds=20.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=SecretBytes(b"0" * 32),
        ),
        yaml_generator,
        plugin_snapshot=view.snapshot,
        profile_registry=view._profiles,
        catalog=view._full,
        session_id="run-admission",
    )
    assert result.is_valid is False
    yaml_generator.generate_yaml.assert_not_called()
    # Checks after the first failure are recorded unpassed as skipped; the blocker is the first one.
    failed = next(check.name for check in result.checks if not check.passed)
    refused = Counter(
        (error.component_type, error.component_id) for error in result.errors if error.error_code == "required_control_coverage"
    )
    gaps = _coverage_gaps(state)
    assert refused == _gap_components(gaps)
    named = {(gap.capability.value, gap.role.value) for gap in gaps}
    return failed, {error.error_code for error in result.errors}, named


def _install(app: Any, view: PolicyCatalogView, snapshot: PluginAvailabilitySnapshot) -> None:
    app.state.catalog_service = view._full
    app.state.operator_profile_registry = view._profiles
    app.state.plugin_snapshot_factory = StaticPluginSnapshotFactory(snapshot)


async def _propose(
    tmp_path: Path,
    *,
    propose_required: bool,
    whole_graph: bool = False,
    empty_session: bool = False,
    add_llm_step: bool = False,
) -> SimpleNamespace:
    """Seed the incremental Textract graph and have the planner propose its output.

    ``whole_graph`` makes the planner propose the complete graph with
    ``set_pipeline`` instead of the single ``set_output`` change.
    ``empty_session`` (whole graph only) proposes it into a session with no
    saved state, so no LLM step exists before it.
    ``add_llm_step`` (whole graph only) adds a second LLM step without controls.
    """
    from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
    from elspeth.web.sessions.protocol import CompositionStateData, CompositionValidationError
    from tests.unit.web.composer.conftest import _make_settings
    from tests.unit.web.composer.test_planner_authoring_aids import _empty_state
    from tests.unit.web.sessions.test_routes import _make_app
    from tests.unit.web.sessions.test_run_composer_turn import _running_job

    assert whole_graph or not empty_session
    app, sessions = _make_app(tmp_path)
    session = await sessions.create_session("alice", "Required controls changed", "local")
    await sessions.update_composer_preferences(session.id, trust_mode="explicit_approve", density_default="high", actor="user:alice")
    user_message = await sessions.add_message(session.id, "user", "Add the final JSON output.", writer_principal="route_user_message")
    view, snapshot = _policy(tmp_path, required=propose_required)
    _install(app, view, snapshot)
    harness = SimpleNamespace(engine=sessions._engine, session_id=str(session.id))
    initial_state, output = await _incremental_textract_state(tmp_path, harness=harness, view=view, snapshot=snapshot)
    initial_record = None
    persisted_initial = _empty_state()
    if not empty_session:
        payload = initial_state.to_dict()
        initial_record = await sessions.save_composition_state(
            session.id,
            CompositionStateData(
                sources=payload["sources"],
                nodes=payload["nodes"],
                edges=payload["edges"],
                outputs=payload["outputs"],
                metadata_=payload["metadata"],
                is_valid=False,
                validation_errors=[
                    CompositionValidationError(message=e.message, error_code=e.error_code, component=e.component)
                    for e in initial_state.validate().errors
                ],
            ),
            provenance="session_seed",
        )
        persisted_initial = state_from_record(initial_record)
    assert whole_graph or not add_llm_step
    pipeline = _textract_llm_mapper_args(tmp_path)
    if add_llm_step:
        pipeline = _with_added_llm_step(pipeline)
    # The canned arguments name a fixed session; write under this one's outputs.
    (pipeline_output,) = pipeline["outputs"]
    pipeline_output["options"]["path"] = str(tmp_path / "outputs" / str(session.id) / "summary.jsonl")
    with patch(
        "elspeth.web.composer.service.compute_availability",
        return_value=ComposerAvailability(available=True, model="test-model", provider="test"),
    ):
        composer = ComposerServiceImpl.for_trained_operator(
            catalog=view._full,
            settings=_make_settings(tmp_path),
            sessions_service=sessions,
            session_engine=sessions._engine,
        )
    app.state.composer_service = composer
    from tests.integration.web.composer.test_freeform_pipeline_planner import _Choice, _Function, _Message, _Response, _ToolCall

    planner_calls: list[dict[str, Any]] = []

    edits = _ScriptedProvider(
        _raw_tool_turn("call_set_pipeline", "set_pipeline", pipeline)
        if whole_graph
        else _raw_tool_turn("call_set_output", "set_output", output)
    )

    async def completion(**kwargs: Any) -> Any:
        if not any(tool["function"]["name"] == "emit_pipeline_proposal" for tool in kwargs["tools"]):
            return await edits.complete(**kwargs)
        planner_calls.append(kwargs)
        call = _ToolCall(
            id="call_emit_pipeline", function=_Function(name="emit_pipeline_proposal", arguments=json.dumps({"pipeline": pipeline}))
        )
        return _Response(
            choices=[_Choice(message=_Message(content=None, tool_calls=[call]))],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
        )

    # Replacing the saved graph takes custody of the inline source. Bind that
    # proposal to a running retry of the original message and saved revision.
    job_scope = (
        _running_job(app, sessions, session.id, kind="compose_recompose", expected_user_message_id=user_message.id)
        if whole_graph and initial_record is not None
        else nullcontext()
    )
    async with job_scope as job:
        with (
            patch("litellm.acompletion", new=completion),
            patch.object(composer._policy_context, "build", return_value=(snapshot, view)),
            patch.object(composer._advisor_checkpoint, "_run_advisor_checkpoint", new=_clean_advisor_checkpoint),
        ):
            result = await composer.compose(
                user_message.content,
                [],
                persisted_initial,
                session_id=str(session.id),
                current_state_id=str(initial_record.id) if initial_record is not None else None,
                user_id="alice",
                user_message_id=str(user_message.id),
                session_operation_context=job.running.session_operation_context if job is not None else None,
            )
    # The planner seam is reached exactly when the session is empty.
    assert bool(planner_calls) is empty_session
    proposals = await sessions.list_composition_proposals(session.id)
    assert len(proposals) == 1, [(i.tool_name, i.result_canonical) for i in result.tool_invocations]
    (proposal,) = proposals
    return SimpleNamespace(
        app=app,
        sessions=sessions,
        session=session,
        initial_record=initial_record,
        persisted_initial=persisted_initial,
        output=output,
        proposal=proposal,
    )


async def _accept(
    seeded: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, accept_required: bool
) -> tuple[Any, PolicyCatalogView]:
    """Accept under the accept-time policy; return (response, that policy's view)."""
    from elspeth.web.execution.schemas import ValidationResult
    from tests.unit.web._sync_asgi_client import SyncASGITestClient
    from tests.unit.web.sessions.test_routes import _async_return

    view, snapshot = _policy(tmp_path, required=accept_required)
    _install(seeded.app, view, snapshot)
    monkeypatch.setattr(
        "elspeth.web.sessions.routes._helpers._runtime_preflight_for_state",
        _async_return(
            ValidationResult(
                is_valid=True,
                checks=[],
                errors=[],
                readiness={"authoring_valid": True, "execution_ready": True, "completion_ready": True, "blockers": []},
            )
        ),
    )
    proposal = seeded.proposal
    body = {"draft_hash": proposal.pipeline_metadata.draft_hash} if proposal.pipeline_metadata is not None else None
    return SyncASGITestClient(seeded.app).post(f"/api/sessions/{seeded.session.id}/proposals/{proposal.id}/accept", json=body), view


@pytest.mark.asyncio
async def test_static_snapshot_factory_keeps_required_control_modes(tmp_path: Path) -> None:
    """The shared web fixture serves the policy's control modes, so REQUIRED reaches admission.

    Before 0.8.21 the fixture rebuilt the snapshot without ``control_modes``;
    every route test using it then ran as if no control were required.
    """
    from elspeth.web.composer.required_controls import required_control_refusal

    view, snapshot = _policy(tmp_path, required=True)
    served = StaticPluginSnapshotFactory(snapshot).for_user_id("alice")
    assert served.control_modes == snapshot.control_modes
    origin = "https://flows.example.test"
    with_origin = PluginAvailabilitySnapshot.create(
        policy_hash=snapshot.policy_hash,
        principal_scope=snapshot.principal_scope,
        available=snapshot.available,
        unavailable=snapshot.unavailable,
        selected=snapshot.selected,
        usable_profile_aliases=snapshot.usable_profile_aliases,
        selected_profile_aliases=snapshot.selected_profile_aliases,
        binding_generation_fingerprint=snapshot.binding_generation_fingerprint,
        control_modes=snapshot.control_modes,
        power_automate_allowed_origins=(origin,),
    )
    assert StaticPluginSnapshotFactory(with_origin).for_user_id("alice").power_automate_allowed_origins == (origin,)
    assert dict(served.control_modes) == {
        PluginCapability.PROMPT_SHIELD: ControlMode.REQUIRED,
        PluginCapability.CONTENT_SAFETY: ControlMode.REQUIRED,
    }

    from tests.unit.web.sessions.test_routes import _make_app

    _app, sessions = _make_app(tmp_path)
    session = await sessions.create_session("alice", "Fixture splices required controls", "local")
    harness = SimpleNamespace(engine=sessions._engine, session_id=str(session.id))
    state, output = await _incremental_textract_state(tmp_path, harness=harness, view=view, snapshot=snapshot)
    served_view = PolicyCatalogView(view._full, served, view._profiles)
    preview = execute_tool(
        "set_output",
        output,
        state,
        served_view,
        plugin_snapshot=served,
        data_dir=str(tmp_path),
        session_engine=sessions._engine,
        session_id=str(session.id),
        user_id="alice",
        validate_arguments=True,
        require_data_dir_for_paths=True,
        raise_schema_argument_errors=True,
    )
    assert preview.success and preview.validation.is_valid
    # The served snapshot carries REQUIRED into admission: a graph built from
    # nothing would leave its LLM step without both controls.
    refusal = required_control_refusal(None, preview.updated_state, served, served_view)
    assert refusal is not None
    assert {(control.capability.value, control.role.value) for control in refusal.missing_controls} == {
        PROMPT_SHIELD_PAIR,
        CONTENT_SAFETY_PAIR,
    }


@pytest.mark.asyncio
async def test_accept_commits_the_shown_change_over_a_gap_the_graph_already_had(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The seeded graph already holds the LLM step without either control, so
    # adding its output opens no new gap: the same answer the proposal step
    # gives under the accept-time policy. Nothing is spliced in, and the gap
    # stays named to the composer.
    seeded = await _propose(tmp_path, propose_required=False)
    assert seeded.proposal.tool_name == "set_output"

    response, view = await _accept(seeded, tmp_path, monkeypatch, accept_required=True)

    current = await seeded.sessions.get_current_state(seeded.session.id)
    assert current is not None
    committed = state_from_record(current)
    # One comparison, so a failure shows both what was answered and what was committed.
    assert (response.status_code, _node_plugins(committed.to_dict())) == (200, BASE_PLUGINS), response.text
    assert current.id != seeded.initial_record.id
    assert committed.nodes == seeded.persisted_initial.nodes
    assert [output.name for output in committed.outputs] == [seeded.output["sink_name"]]
    (proposal,) = await seeded.sessions.list_composition_proposals(seeded.session.id)
    assert proposal.status == "committed"
    assert _coverage_pushback(view, committed) == {("prompt_shield", "input"), ("content_safety", "output")}
    # The run is refused at admission with the typed blocker naming both controls.
    assert _run_admission(tmp_path, view, committed) == (
        "required_control_coverage",
        {"required_control_coverage"},
        {("prompt_shield", "input"), ("content_safety", "output")},
    )


@pytest.mark.asyncio
async def test_accept_commits_the_narrow_change_when_no_control_is_required(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seeded = await _propose(tmp_path, propose_required=False)

    response, _view = await _accept(seeded, tmp_path, monkeypatch, accept_required=False)

    assert response.status_code == 200, response.text
    current = await seeded.sessions.get_current_state(seeded.session.id)
    assert current is not None and current.id != seeded.initial_record.id
    assert _node_plugins(state_from_record(current).to_dict()) == BASE_PLUGINS


@pytest.mark.asyncio
async def test_accept_commits_a_whole_graph_card_over_a_gap_the_graph_already_had(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The card replaces a graph whose LLM step (same id) already lacked both
    # controls, so the commit path finds no new gap and commits exactly the card.
    seeded = await _propose(tmp_path, propose_required=False, whole_graph=True)
    assert seeded.proposal.tool_name == "set_pipeline"
    authority = await seeded.sessions.get_authoritative_composition_proposal(session_id=seeded.session.id, proposal_id=seeded.proposal.id)
    card_plugins = _node_plugins(deep_thaw(authority.pipeline.proposal.pipeline))
    assert not set(card_plugins) & CONTROL_PLUGINS

    from tests.unit.web.sessions.test_routes import _install_manual_proposal_handler

    _install_manual_proposal_handler(seeded.app, tmp_path)
    response, view = await _accept(seeded, tmp_path, monkeypatch, accept_required=True)

    current = await seeded.sessions.get_current_state(seeded.session.id)
    assert current is not None
    committed = state_from_record(current)
    assert (response.status_code, _node_plugins(committed.to_dict())) == (200, card_plugins), response.text
    assert current.id != seeded.initial_record.id
    (proposal,) = await seeded.sessions.list_composition_proposals(seeded.session.id)
    assert proposal.status == "committed"
    assert _coverage_pushback(view, committed) == {("prompt_shield", "input"), ("content_safety", "output")}
    # The run is refused at admission with the typed blocker naming both controls.
    assert _run_admission(tmp_path, view, committed) == (
        "required_control_coverage",
        {"required_control_coverage"},
        {("prompt_shield", "input"), ("content_safety", "output")},
    )


@pytest.mark.asyncio
async def test_accept_refuses_a_whole_graph_card_that_adds_an_llm_step_without_its_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The base already holds one uncovered LLM step; the card adds a second.
    # Only the added step is the edit's doing, so the commit path refuses the
    # card for that one step and commits nothing.
    seeded = await _propose(tmp_path, propose_required=False, whole_graph=True, add_llm_step=True)
    assert seeded.proposal.tool_name == "set_pipeline"

    from tests.unit.web.sessions.test_routes import _install_manual_proposal_handler

    _install_manual_proposal_handler(seeded.app, tmp_path)
    response, _view = await _accept(seeded, tmp_path, monkeypatch, accept_required=True)

    current = await seeded.sessions.get_current_state(seeded.session.id)
    assert current is not None
    assert (response.status_code, current.id) == (422, seeded.initial_record.id), response.text
    detail = response.json()["detail"]
    assert detail["error_type"] == "proposal_required_controls_changed"
    assert detail["tool_name"] == "set_pipeline"
    # Only the added step is the edit's doing: each control it lacks is named once, for one step.
    assert detail["missing_controls"] == [CONTENT_SAFETY_ENTRY, PROMPT_SHIELD_ENTRY]
    assert len(await seeded.sessions.get_state_versions(seeded.session.id)) == 1
    (proposal,) = await seeded.sessions.list_composition_proposals(seeded.session.id)
    assert proposal.status == "rejected"


@pytest.mark.asyncio
async def test_accept_refuses_a_whole_graph_card_that_opens_new_gaps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Into an empty session every gap in the card is new: the commit path
    # refuses it whole, names both controls, and commits nothing.
    seeded = await _propose(tmp_path, propose_required=False, whole_graph=True, empty_session=True)
    assert seeded.proposal.tool_name == "set_pipeline"

    from tests.unit.web.sessions.test_routes import _install_manual_proposal_handler

    # The whole-graph path reports its refusal through the production handler.
    _install_manual_proposal_handler(seeded.app, tmp_path)
    response, _view = await _accept(seeded, tmp_path, monkeypatch, accept_required=True)

    assert response.status_code == 422, response.text
    assert await seeded.sessions.get_current_state(seeded.session.id) is None
    detail = response.json()["detail"]
    assert detail["error_type"] == "proposal_required_controls_changed"
    assert detail["tool_name"] == "set_pipeline"
    assert detail["missing_controls"] == [CONTENT_SAFETY_ENTRY, PROMPT_SHIELD_ENTRY]
    (proposal,) = await seeded.sessions.list_composition_proposals(seeded.session.id)
    assert proposal.status == "rejected"
