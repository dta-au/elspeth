"""A stored workflow is checked for its required controls when it is started, not only when it is edited."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select

from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.web.app import create_app
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    model_choice_artifact_hash,
    prompt_review_anchor_hash_from_options,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.secrets.wiring_policy import SecretWiringRuleSettings
from elspeth.web.sessions.models import runs_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.integration.web.conftest import _save_composition_state_with_compose_authority

MODEL = "bedrock/anthropic.claude-3-haiku-20240307-v1:0"
PROMPT = "Rate {{ row.text }}"
ROWS = {"mode": "fixed", "fields": ["text: str"]}


def _accepted(kind: str, value: str, value_hash: str) -> dict[str, str | None]:
    return {
        "id": f"{kind}:model",
        "kind": kind,
        "user_term": f"{kind}:model",
        "status": "resolved",
        "draft": value,
        "event_id": f"event-{kind}",
        "accepted_value": value,
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": value_hash,
    }


def _workflow(data_dir: Path, session_id: str) -> CompositionState:
    """Two sources meet in a queue before the LLM step; only one of them passes the control."""

    def source(name: str, stream: str) -> SourceSpec:
        path = data_dir / "blobs" / session_id / f"{name}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("text\n", encoding="utf-8")
        return SourceSpec(plugin="csv", on_success=stream, options={"path": str(path), "schema": ROWS}, on_validation_failure="discard")

    shield = NodeSpec(
        id="shield",
        node_type="transform",
        plugin="azure_prompt_shield",
        input="rows",
        on_success="q",
        on_error="discard",
        options={
            "endpoint": "https://example.cognitiveservices.azure.com",
            "api_key": {"secret_ref": "EXAMPLE_SHIELD_KEY"},
            "fields": "all",
            "schema": {"mode": "observed"},
        },
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )
    queue = replace(shield, id="q", node_type="queue", plugin=None, input="q", on_success=None, on_error=None, options={})
    options = {
        "provider": "bedrock",
        "model": MODEL,
        "system_prompt": "Rate the text.",
        "prompt_template": PROMPT,
        "required_input_fields": [],
        "schema": {"mode": "observed"},
    }
    prompt_hash = prompt_review_anchor_hash_from_options(options)
    assert prompt_hash is not None
    reviews = [
        _accepted("llm_prompt_template", PROMPT, prompt_hash),
        _accepted("llm_model_choice", MODEL, model_choice_artifact_hash(MODEL)),
    ]
    model = replace(
        shield, id="model", plugin="llm", input="q", on_success="main", options={**options, INTERPRETATION_REQUIREMENTS_KEY: reviews}
    )
    return CompositionState(
        sources={"checked": source("checked", "rows"), "direct": source("direct", "q")},
        nodes=(shield, queue, model),
        edges=(),
        outputs=(
            OutputSpec(
                name="main",
                plugin="json",
                options={
                    "path": str(data_dir / "outputs" / session_id / "main.jsonl"),
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(name="Two sources, one queue"),
        version=1,
    )


def _workflow_with_an_output_in_capitals(data_dir: Path, session_id: str) -> CompositionState:
    """The gate route ``discard`` leads to an output the draft writes in capitals; a run writes its name in lower case."""
    base = _workflow(data_dir, session_id)
    shield, _, model = base.nodes
    source = replace(base.sources["checked"], on_success="rows")
    gate = replace(
        shield,
        id="gate",
        node_type="gate",
        plugin=None,
        input="answers",
        on_success=None,
        options={},
        condition="row['text'] == 'checked'",
        routes={"true": "safe_in", "false": "discard"},
    )
    safety = replace(
        shield,
        id="safety",
        plugin="azure_content_safety",
        input="safe_in",
        on_success="main",
        options={**shield.options, "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 0}},
    )
    main = base.outputs[0]
    second = replace(main, name="DISCARD", options={**main.options, "path": str(data_dir / "outputs" / session_id / "second.jsonl")})
    return replace(
        base,
        sources={"source": source},
        nodes=(replace(model, input="rows", on_success="answers"), gate, safety),
        outputs=(main, second),
    )


async def _start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workflow: Callable[[Path, str], CompositionState],
    required: PluginCapability,
) -> tuple[Response, int]:
    """Store the workflow, start it over the API, and count the runs."""
    from asgi_lifespan import LifespanManager

    for name in ("blobs", "outputs", "runs"):
        (tmp_path / name).mkdir()
    (tmp_path / "payloads").mkdir(mode=0o700)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-fingerprint-key")
    monkeypatch.setenv("EXAMPLE_SHIELD_KEY", "synthetic-value")
    settings = WebSettings(
        data_dir=tmp_path,
        landscape_url=f"sqlite:///{tmp_path}/runs/audit.db",
        payload_store_path=tmp_path / "payloads",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_boot_probe_enabled=False,
        composer_rate_limit_per_minute=10,
        secret_key="x" * 32,
        shareable_link_signing_key=b"\x00" * 32,
        server_secret_allowlist=("EXAMPLE_SHIELD_KEY",),
        secret_wiring_allowlist=(
            SecretWiringRuleSettings(
                secret="EXAMPLE_SHIELD_KEY", component_type="transform", plugin="azure_prompt_shield", option_key="api_key"
            ),
            SecretWiringRuleSettings(
                secret="EXAMPLE_SHIELD_KEY", component_type="transform", plugin="azure_content_safety", option_key="api_key"
            ),
        ),
    )
    app = create_app(settings=settings)
    app.state.auth_provider.create_user("runner", "testpass123", display_name="Runner")
    wire_test_pipeline_user_authority(app, identity_id="runner", engine=app.state.session_engine)
    base = PluginAvailabilitySnapshot.for_trained_operator(app.state.catalog_service)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=base.policy_hash,
        principal_scope=base.principal_scope,
        available=base.available,
        unavailable=base.unavailable,
        selected=base.selected,
        usable_profile_aliases=base.usable_profile_aliases,
        selected_profile_aliases=base.selected_profile_aliases,
        control_modes=((required, ControlMode.REQUIRED),),
        binding_generation_fingerprint=base.binding_generation_fingerprint,
        authority=base.authority,
    )
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        monkeypatch.setattr(app.state.execution_service, "_plugin_snapshot_factory", lambda _user_id: snapshot)
        login = await client.post("/api/auth/login", json={"username": "runner", "password": "testpass123"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        session_id = (await client.post("/api/sessions", headers=headers, json={"title": "Stored workflow"})).json()["id"]
        stored = workflow(tmp_path, session_id).to_dict()
        await _save_composition_state_with_compose_authority(
            app.state.session_service,
            UUID(session_id),
            CompositionStateData(
                sources=stored["sources"],
                nodes=stored["nodes"],
                edges=stored["edges"],
                outputs=stored["outputs"],
                metadata_=stored["metadata"],
                is_valid=True,
                validation_errors=None,
            ),
            provenance="session_seed",
        )

        response = await client.post(f"/api/sessions/{session_id}/execute", headers=headers)

        with app.state.session_engine.connect() as connection:
            runs = connection.execute(select(func.count()).select_from(runs_table)).scalar_one()
    return response, runs


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workflow", "required", "text"),
    [
        pytest.param(_workflow, PluginCapability.PROMPT_SHIELD, "source 'direct' into queue 'q'", id="source_into_a_queue"),
        pytest.param(_workflow_with_an_output_in_capitals, PluginCapability.CONTENT_SAFETY, "", id="output_in_capitals"),
    ],
)
async def test_a_stored_workflow_with_an_uncovered_way_is_refused_at_its_start(
    workflow: Callable[[Path, str], CompositionState],
    required: PluginCapability,
    text: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response, runs = await _start(tmp_path, monkeypatch, workflow, required)

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["kind"] == "pipeline_validation_failure"
    [error] = [error for error in detail["errors"] if error["error_code"] == "required_control_coverage"]
    assert error["component_id"] == "model"
    assert text in error["message"]
    assert runs == 0
