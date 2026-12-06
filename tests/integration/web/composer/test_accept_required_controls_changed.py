"""Accept commits only what the proposal showed when required controls changed.

A narrow (incremental) proposal is re-executed at accept. If the deployment's
safety-check settings changed after the proposal was made, wiring the
now-required controls into it would commit steps the user never saw. The
accept route refuses that instead (``proposal_required_controls_changed``),
rejects the proposal, and commits nothing.

Arms (same deployment; only ``plugin_control_modes`` differs):
- RECOMMEND at propose, REQUIRED at accept: refused, composition unchanged.
- REQUIRED at neither: accepted, no control nodes.
- REQUIRED at both: the proposal is already a whole-graph ``set_pipeline``
  that shows the controls; accept commits exactly that card.
"""

from __future__ import annotations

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
from elspeth.web.composer.required_controls import wire_required_controls_state
from elspeth.web.composer.tools import execute_tool
from elspeth.web.config import WebSettings
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from elspeth.web.sessions.converters import state_from_record
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.integration.web.composer.test_freeform_proposal_prevalidation import (
    _clean_advisor_checkpoint,
    _ScriptedLLM,
    _tool_turn,
)
from tests.integration.web.composer.test_freeform_required_controls import (
    _incremental_textract_state,
    _node_plugins,
    _ProfileInventory,
    _textract_llm_mapper_args,
)
from tests.unit.web.composer.test_planner_authoring_aids import (
    _catalog_with_llm_source,
    _compiler_manager_with_llm_source,
)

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


def _install(app: Any, view: PolicyCatalogView, snapshot: PluginAvailabilitySnapshot) -> None:
    app.state.catalog_service = view._full
    app.state.operator_profile_registry = view._profiles
    app.state.plugin_snapshot_factory = StaticPluginSnapshotFactory(snapshot)


async def _propose(tmp_path: Path, *, propose_required: bool, whole_graph: bool = False) -> SimpleNamespace:
    """Seed the incremental Textract graph and have the planner propose its output.

    ``whole_graph`` makes the planner propose the complete graph with
    ``set_pipeline`` instead of the single ``set_output`` change.
    """
    from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
    from elspeth.web.sessions.protocol import CompositionStateData, CompositionValidationError
    from tests.unit.web.composer.conftest import _make_settings
    from tests.unit.web.sessions.test_routes import _make_app

    app, sessions = _make_app(tmp_path)
    session = await sessions.create_session("alice", "Required controls changed", "local")
    await sessions.update_composer_preferences(session.id, trust_mode="explicit_approve", density_default="high", actor="user:alice")
    user_message = await sessions.add_message(session.id, "user", "Add the final JSON output.", writer_principal="route_user_message")
    view, snapshot = _policy(tmp_path, required=propose_required)
    _install(app, view, snapshot)
    harness = SimpleNamespace(engine=sessions._engine, session_id=str(session.id))
    initial_state, output = await _incremental_textract_state(tmp_path, harness=harness, view=view, snapshot=snapshot)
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
    pipeline = _textract_llm_mapper_args(tmp_path)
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
    with (
        patch.object(composer._policy_context, "build", return_value=(snapshot, view)),
        patch.object(
            composer._provider_gateway,
            "_call_llm",
            new=_ScriptedLLM(
                _tool_turn("call_set_pipeline", "set_pipeline", pipeline)
                if whole_graph
                else _tool_turn("call_set_output", "set_output", output)
            ),
        ),
        patch.object(composer._advisor_checkpoint, "_run_advisor_checkpoint", new=_clean_advisor_checkpoint),
    ):
        result = await composer.compose(
            "Add the final JSON output.",
            [],
            persisted_initial,
            session_id=str(session.id),
            current_state_id=str(initial_record.id),
            user_id="alice",
            user_message_id=str(user_message.id),
        )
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


async def _accept(seeded: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, accept_required: bool) -> Any:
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
    return SyncASGITestClient(seeded.app).post(f"/api/sessions/{seeded.session.id}/proposals/{proposal.id}/accept", json=body)


@pytest.mark.asyncio
async def test_static_snapshot_factory_keeps_required_control_modes(tmp_path: Path) -> None:
    """The shared web fixture serves the policy's control modes, so REQUIRED splices.

    Before 0.8.21 the fixture rebuilt the snapshot without ``control_modes``;
    every route test using it then ran as if no control were required.
    """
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
    wired = wire_required_controls_state(preview.updated_state, served, served_view)
    assert set(_node_plugins(wired.to_dict())) - set(BASE_PLUGINS) == CONTROL_PLUGINS


@pytest.mark.asyncio
async def test_accept_refuses_when_required_controls_changed_since_the_proposal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seeded = await _propose(tmp_path, propose_required=False)
    assert seeded.proposal.tool_name == "set_output"

    response = await _accept(seeded, tmp_path, monkeypatch, accept_required=True)

    current = await seeded.sessions.get_current_state(seeded.session.id)
    assert current is not None
    # One comparison, so a failure shows both what was answered and what was
    # committed (before the fix: 200, with the two controls spliced in).
    assert (response.status_code, _node_plugins(state_from_record(current).to_dict())) == (422, BASE_PLUGINS), response.text
    assert current.id == seeded.initial_record.id
    detail = response.json()["detail"]
    assert detail["error_type"] == "proposal_required_controls_changed"
    assert detail["tool_name"] == "set_output"
    assert "nothing was applied" in detail["detail"]
    assert len(await seeded.sessions.get_state_versions(seeded.session.id)) == 1
    (proposal,) = await seeded.sessions.list_composition_proposals(seeded.session.id)
    assert proposal.status == "rejected"


@pytest.mark.asyncio
async def test_accept_commits_the_narrow_change_when_no_control_is_required(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seeded = await _propose(tmp_path, propose_required=False)

    response = await _accept(seeded, tmp_path, monkeypatch, accept_required=False)

    assert response.status_code == 200, response.text
    current = await seeded.sessions.get_current_state(seeded.session.id)
    assert current is not None and current.id != seeded.initial_record.id
    assert _node_plugins(state_from_record(current).to_dict()) == BASE_PLUGINS


@pytest.mark.asyncio
@pytest.mark.parametrize("whole_graph", [False, True], ids=["sealed-single-change", "planner-set-pipeline"])
async def test_accept_commits_exactly_the_card_when_controls_were_required_at_propose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, whole_graph: bool
) -> None:
    # Either the single change was sealed as a whole pipeline with its
    # controls, or the planner's own set_pipeline was wired at proposal time.
    # Accept wires the saved state; both forms must agree, so nothing is added
    # and nothing is refused.
    seeded = await _propose(tmp_path, propose_required=True, whole_graph=whole_graph)
    assert seeded.proposal.tool_name == "set_pipeline"
    authority = await seeded.sessions.get_authoritative_composition_proposal(session_id=seeded.session.id, proposal_id=seeded.proposal.id)
    card_plugins = _node_plugins(deep_thaw(authority.pipeline.proposal.pipeline))
    assert set(card_plugins) >= CONTROL_PLUGINS

    from tests.unit.web.sessions.test_routes import _install_manual_proposal_handler

    _install_manual_proposal_handler(seeded.app, tmp_path)
    response = await _accept(seeded, tmp_path, monkeypatch, accept_required=True)

    assert response.status_code == 200, response.text
    current = await seeded.sessions.get_current_state(seeded.session.id)
    assert current is not None
    assert _node_plugins(state_from_record(current).to_dict()) == card_plugins


@pytest.mark.asyncio
async def test_accept_refuses_a_whole_graph_proposal_when_required_controls_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = await _propose(tmp_path, propose_required=False, whole_graph=True)
    assert seeded.proposal.tool_name == "set_pipeline"
    authority = await seeded.sessions.get_authoritative_composition_proposal(session_id=seeded.session.id, proposal_id=seeded.proposal.id)
    card_plugins = _node_plugins(deep_thaw(authority.pipeline.proposal.pipeline))
    assert not set(card_plugins) & CONTROL_PLUGINS

    from tests.unit.web.sessions.test_routes import _install_manual_proposal_handler

    # The whole-graph path reports its refusal through the production handler.
    _install_manual_proposal_handler(seeded.app, tmp_path)
    response = await _accept(seeded, tmp_path, monkeypatch, accept_required=True)

    current = await seeded.sessions.get_current_state(seeded.session.id)
    assert current is not None
    # Before the fix: 200, committing the card without the now-required controls.
    assert (response.status_code, _node_plugins(state_from_record(current).to_dict())) == (422, BASE_PLUGINS), response.text
    assert current.id == seeded.initial_record.id
    detail = response.json()["detail"]
    assert detail["error_type"] == "proposal_required_controls_changed"
    assert detail["tool_name"] == "set_pipeline"
    assert "nothing was applied" in detail["detail"]
    (proposal,) = await seeded.sessions.list_composition_proposals(seeded.session.id)
    assert proposal.status == "rejected"
