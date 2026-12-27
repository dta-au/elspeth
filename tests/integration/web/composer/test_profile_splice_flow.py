"""Combined profile lowering, splice, review, audit, and YAML contract."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest
import yaml

from elspeth.config_loading import load_settings_from_config_dict
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.audit import finish_success
from elspeth.web.composer.call_arguments import RedactedToolArguments
from elspeth.web.composer.proposals import build_tool_proposal_summary
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.yaml_generator import generate_public_yaml
from elspeth.web.config import WebSettings
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_SHIELD_USER_TERM,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    pipeline_decision_artifact_hash,
    prompt_review_anchor_hash_from_options,
)
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from tests.helpers.composer_graphs import state_of
from tests.helpers.tool_calls import begin_dispatch, execute_tool
from tests.integration.web.composer.test_freeform_proposal_prevalidation import (
    _fake_llm_response,
    _harness,
    _incremental_base_state,
    _record_phase3_outcomes,
    _ScriptedLLM,
    _tool_turn,
    _valid_pipeline_args,
)
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.sessions.routes.composer.test_proposal_accept_terminal_refusal import _proposal
from tests.unit.web.sessions.test_routes import _make_app

_SHIELD = PluginId("transform", "aws_bedrock_prompt_shield")
_PRIVATE_BINDING = "privatespliceguardrailmarker"


@dataclass(frozen=True)
class _AllSecretsInventory:
    def has_server_ref(self, name: str) -> bool:
        del name
        return True

    def has_user_ref(self, principal: str, name: str) -> bool:
        del principal, name
        return True

    def has_ref(self, principal: str, name: str) -> bool:
        del principal, name
        return True

    def server_generation(self, name: str) -> str:
        del name
        return "generation"

    def user_generation(self, principal: str, name: str) -> str:
        del principal, name
        return "generation"


def _policy_context() -> tuple[PolicyCatalogView, PluginAvailabilitySnapshot]:
    settings = WebSettings.model_validate(
        {
            "composer_max_composition_turns": 4,
            "composer_context_max_prompt_tokens": 200_000,
            "composer_max_discovery_turns": 4,
            "composer_timeout_seconds": 60,
            "composer_rate_limit_per_minute": 20,
            "shareable_link_signing_key": b"0123456789abcdef0123456789abcdef",
            "plugin_allowlist": (str(_SHIELD),),
            "bedrock_guardrail_profiles": (
                {
                    "alias": "prompt-default",
                    "plugin": _SHIELD.name,
                    "guardrail_identifier": _PRIVATE_BINDING,
                    "guardrail_version": "91",
                    "region": "ap-southeast-1",
                },
            ),
            "llm_profiles": {
                "llm-default": {
                    "provider": "bedrock",
                    "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
                    "region_name": "ap-southeast-1",
                }
            },
            "default_llm_profile": "llm-default",
        }
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime)
    catalog = create_catalog_service()
    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=catalog,
        profiles=profiles,
        principal_scope="web:splice-test",
        secret_inventory=_AllSecretsInventory(),
        generation_key=b"profile-splice-flow-generation-key",
    )
    return PolicyCatalogView(catalog, snapshot, profiles), snapshot


def _resolved_requirement(
    *,
    requirement_id: str,
    kind: InterpretationKind,
    user_term: str,
    draft: str,
    accepted_hash: str,
    prompt_hash: bool = False,
) -> dict[str, object]:
    return {
        "id": requirement_id,
        "kind": kind.value,
        "user_term": user_term,
        "status": "resolved",
        "draft": draft,
        "event_id": f"event:{requirement_id}",
        "accepted_value": "approved",
        "accepted_artifact_hash": None if prompt_hash else accepted_hash,
        "resolved_prompt_template_hash": accepted_hash if prompt_hash else None,
    }


def _reviewed_state() -> CompositionState:
    scrape_options: dict[str, object] = {
        "url_field": "url",
        "content_field": "page_text",
        "fingerprint_field": "page_fingerprint",
        "format": "text",
        "http": {
            "abuse_contact": "profile-splice@example.gov.au",
            "scraping_reason": "profile splice integration contract",
        },
        "schema": {"mode": "observed"},
    }
    llm_options: dict[str, object] = {
        "profile": "llm-default",
        "system_prompt": "You summarise web pages. Reply with a short summary only.",
        "prompt_template": "Summarise {{ row['page_text'] }}",
        "required_input_fields": ["page_text"],
        "schema": {"mode": "observed", "fields": None},
    }
    scrape = NodeSpec(
        id="scrape",
        node_type="transform",
        plugin="web_scrape",
        input="scrape_in",
        on_success="llm_in",
        on_error="discard",
        options=scrape_options,
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )
    llm = NodeSpec(
        id="llm",
        node_type="transform",
        plugin="llm",
        input="llm_in",
        on_success="output",
        on_error="discard",
        options=llm_options,
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )
    http_review = _resolved_requirement(
        requirement_id="http-identity:scrape",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term=WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
        draft="Approve the web scrape HTTP identity.",
        accepted_hash=pipeline_decision_artifact_hash(scrape, state_of(scrape, llm), user_term=WEB_SCRAPE_HTTP_IDENTITY_USER_TERM),
    )
    shield_review = _resolved_requirement(
        requirement_id="prompt-shield:llm",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term=PROMPT_SHIELD_USER_TERM,
        draft="Insert a prompt shield.",
        accepted_hash=pipeline_decision_artifact_hash(llm, state_of(scrape, llm), user_term=PROMPT_SHIELD_USER_TERM),
    )
    # A node carrying both prompt roles anchors its review on the pair, not on
    # prompt_template alone.
    prompt_anchor = prompt_review_anchor_hash_from_options(llm_options)
    assert prompt_anchor is not None
    prompt_review = _resolved_requirement(
        requirement_id="prompt-template:llm",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        user_term="llm_prompt_template:llm",
        draft="Summarise the page text.",
        accepted_hash=prompt_anchor,
        prompt_hash=True,
    )
    scrape = replace(scrape, options={**scrape_options, INTERPRETATION_REQUIREMENTS_KEY: [http_review]})
    llm = replace(llm, options={**llm_options, INTERPRETATION_REQUIREMENTS_KEY: [shield_review, prompt_review]})
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="scrape_in",
            options={"path": "rows.csv", "schema": {"mode": "fixed", "fields": ["url: str"]}},
            on_validation_failure="discard",
        ),
        nodes=(scrape, llm),
        edges=(
            EdgeSpec(id="source-scrape", from_node="source", to_node="scrape", edge_type="on_success", label=None),
            EdgeSpec(id="scrape-llm", from_node="scrape", to_node="llm", edge_type="on_success", label=None),
            EdgeSpec(id="llm-output", from_node="llm", to_node="output", edge_type="on_success", label=None),
        ),
        outputs=(
            OutputSpec(
                name="output",
                plugin="json",
                options={
                    "path": "out.jsonl",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(name="profile splice"),
        version=8,
    )


@pytest.mark.parametrize("visual_edges", (True, False), ids=("visual-edges", "logical-only"))
def test_profile_splice_flow_is_valid_review_aware_and_private_binding_safe(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, visual_edges: bool
) -> None:
    view, snapshot = _policy_context()
    state = _reviewed_state()
    if not visual_edges:
        state = replace(state, edges=())
    arguments = {
        "predecessor_id": "scrape",
        "successor_id": "llm",
        "node": {
            "id": "prompt_shield",
            "plugin": _SHIELD.name,
            "options": {
                "profile": "prompt-default",
                "fields": ["page_text"],
                "schema": {"mode": "observed", "fields": None},
            },
            "on_error": "discard",
        },
    }

    result = execute_tool("splice_transform", arguments, state, view, plugin_snapshot=snapshot)

    assert result.success, result.data
    assert result.updated_state.version == state.version + 1
    assert [node.id for node in result.updated_state.nodes] == ["scrape", "prompt_shield", "llm"]
    assert [edge.id for edge in result.updated_state.edges] == (
        ["source-scrape", "scrape-llm", "scrape-llm__splice__prompt_shield", "llm-output"] if visual_edges else []
    )
    shield = result.updated_state.nodes[1]
    assert shield.options["profile"] == "prompt-default"
    assert "guardrail_identifier" not in shield.options
    llm_requirements = result.updated_state.nodes[2].options[INTERPRETATION_REQUIREMENTS_KEY]
    assert [row["kind"] for row in llm_requirements] == [InterpretationKind.LLM_PROMPT_TEMPLATE.value]
    assert llm_requirements[0]["status"] == "resolved"
    scrape_requirements = result.updated_state.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY]
    assert scrape_requirements[0]["status"] == "resolved"
    assert result.validation.is_valid, result.validation.errors
    shield_contract = next(contract for contract in result.validation.edge_contracts if contract.from_id == "prompt_shield")
    assert "page_text" in shield_contract.producer_guarantees
    assert shield_contract.consumer_requires == ("page_text",)
    assert shield_contract.satisfied

    preview = execute_tool(
        "preview_pipeline",
        {},
        result.updated_state,
        view,
        plugin_snapshot=snapshot,
    )
    assert preview.success, preview.data
    assert preview.validation.is_valid, preview.validation.errors

    redacted = RedactedToolArguments.of_call(
        "splice_transform",
        arguments,
        telemetry=NoopRedactionTelemetry(),
    )
    proposal = build_tool_proposal_summary(
        tool_name="splice_transform", arguments=ReceivedToolArguments(arguments), redacted_arguments=redacted
    )
    audit = finish_success(
        begin_dispatch("call-splice", "splice_transform", arguments, version_before=state.version, actor="composer"),
        result_payload=result.to_dict(),
        version_after=result.updated_state.version,
    )
    validation = view.validate_composition_state(result.updated_state)
    assert validation.executable_state.nodes[1].options["guardrail_identifier"] == _PRIVATE_BINDING
    surfaces = {
        "dispatcher": json.dumps(result.to_dict(), sort_keys=True),
        "tool_message": json.dumps(result.to_dict(), sort_keys=True),
        "proposal": json.dumps(proposal.redacted_arguments.to_wire(), sort_keys=True),
        "audit": json.dumps(audit.to_dict(), sort_keys=True),
        "yaml": generate_public_yaml(result.updated_state),
        "logs": caplog.text,
    }
    for surface, rendered in surfaces.items():
        assert _PRIVATE_BINDING not in rendered, surface

    # Round-trip contract (elspeth-b73666ac82): the sanctioned public export is
    # a re-runnable artifact. The AUTHORED state carries the server-written
    # approved_prompt_artifact_hash on the profile-selecting llm node; the
    # EXPORT must strip it (it is a private profile field the batch/CLI
    # loader rejects with ValueError('private_profile_option')), and the
    # exported document must load once the operator supplies the profile map.
    authored_llm = next(node for node in result.updated_state.nodes if node.plugin == "llm")
    assert "approved_prompt_artifact_hash" in authored_llm.options
    exported = yaml.safe_load(surfaces["yaml"])
    exported_llm = next(t for t in exported["transforms"] if t["plugin"] == "llm")
    assert exported_llm["options"]["profile"] == "llm-default"
    assert "approved_prompt_artifact_hash" not in exported_llm["options"]
    exported["llm_profiles"] = {
        "llm-default": {
            "provider": "gateway",
            "model": "standard",
            "credential_scope": "server",
            "credential_ref": "LLM_GATEWAY_BEARER_TOKEN",
            "endpoint": "http://127.0.0.1:8787/v1",
            "contract_major": 1,
            "required_capabilities": ["text", "tools", "usage"],
        }
    }
    exported["default_llm_profile"] = "llm-default"
    # expand_env_vars=True is load-bearing: profile MATERIALIZATION (and with
    # it the private-fields guard at llm_profiles.lower_llm_profile_options)
    # only runs on that path — the un-materialized parse would pass even with
    # the hash still present.
    monkeypatch.setenv("LLM_GATEWAY_BEARER_TOKEN", "test-bearer-token")
    settings = load_settings_from_config_dict(exported, expand_env_vars=True)
    lowered_llm = next(t for t in settings.transforms if t.plugin == "llm")
    assert lowered_llm.options["provider"] == "gateway"


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_mode", ("auto_commit", "explicit_approve"))
async def test_freeform_splice_of_planner_shaped_pipeline_applies_or_stages(tmp_path: Path, trust_mode: str) -> None:
    harness = _harness(tmp_path)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode=trust_mode, density_default="high", actor="user:proposal-prevalidation-user"
    )
    arguments = _valid_pipeline_args(tmp_path)
    arguments["source"]["on_success"] = "rows"
    arguments["nodes"] = [
        {
            "id": node_id,
            "node_type": "transform",
            "plugin": "passthrough",
            "input": input_name,
            "on_success": output_name,
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}},
        }
        for node_id, input_name, output_name in (("before", "rows", "middle"), ("after", "middle", "main"))
    ]
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(harness.catalog)
    catalog = PolicyCatalogView.for_trained_operator(harness.catalog, snapshot)
    seeded = execute_tool("set_pipeline", arguments, _incremental_base_state(tmp_path), catalog, plugin_snapshot=catalog.snapshot)
    assert seeded.success, seeded.validation.errors
    state = seeded.updated_state
    assert state.edges == ()
    splice_arguments = {
        "predecessor_id": "before",
        "successor_id": "after",
        "node": {"id": "inserted", "plugin": "passthrough", "options": {"schema": {"mode": "observed"}}, "on_error": "discard"},
    }
    llm = _ScriptedLLM(
        _tool_turn("call_logical_splice", "splice_transform", splice_arguments), _fake_llm_response(content="The insertion is ready.")
    )
    with patch.object(harness.service._provider_gateway, "_call_llm", new=llm), _record_phase3_outcomes(harness.service) as batches:
        result = await harness.service.compose(
            "Insert one passthrough transform between before and after.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    assert batches[0][0].response.success
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    if trust_mode == "auto_commit":
        assert proposals == []
        assert [node.id for node in result.state.nodes] == ["before", "inserted", "after"]
        assert result.state.version == state.version + 1
    else:
        assert len(proposals) == 1
        assert proposals[0].tool_name == "splice_transform"
        assert proposals[0].status == "pending"
        assert result.state is state
    assert result.state.edges == ()


def test_approval_accepts_logical_splice_without_creating_visual_edges(tmp_path: Path) -> None:
    app, sessions = _make_app(tmp_path)
    client = SyncASGITestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Logical splice"}).json()["id"])
    source_path = tmp_path / "blobs" / str(session_id) / "rows.csv"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_text("value\n1\n", encoding="utf-8")
    arguments = {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {"path": str(source_path), "schema": {"mode": "observed"}},
        },
        "nodes": [
            {
                "id": "after",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "rows",
                "on_success": "main",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}},
            }
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": "main",
                "plugin": "json",
                "options": {
                    "path": str(tmp_path / "outputs" / str(session_id) / "result.jsonl"),
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
        ],
    }
    seed = _proposal(sessions, session_id, "set_pipeline", arguments)
    response = client.post(f"/api/sessions/{session_id}/proposals/{seed.id}/accept")
    assert response.status_code == 200, response.text
    before = asyncio.run(sessions.get_current_state(session_id))
    assert before is not None
    splice = _proposal(
        sessions,
        session_id,
        "splice_transform",
        {
            "predecessor_id": "source",
            "successor_id": "after",
            "node": {"id": "inserted", "plugin": "passthrough", "options": {"schema": {"mode": "observed"}}, "on_error": "discard"},
        },
        before.id,
    )
    response = client.post(f"/api/sessions/{session_id}/proposals/{splice.id}/accept")
    assert response.status_code == 200, response.text
    after = asyncio.run(sessions.get_current_state(session_id))
    assert after is not None
    assert after.version == before.version + 1
    assert after.edges == ()
    assert [node["id"] for node in after.nodes] == ["inserted", "after"]
