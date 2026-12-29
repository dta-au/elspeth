from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from pydantic import SecretBytes

from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.errors import PipelineValidationError
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.execution.validation import (
    validate_pipeline,
    validate_pipeline_for_trained_operator,
)
from elspeth.web.execution.validation import validate_pipeline as real_validate_pipeline
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.unit.web.execution import test_service as service_tests
from tests.unit.web.execution.test_service import _execute

broadcaster = service_tests.broadcaster
execution_fixture = service_tests.execution_fixture
isolate_raw_sink_effect_eligibility_gate = service_tests.isolate_raw_sink_effect_eligibility_gate
mock_loop = service_tests.mock_loop
mock_session_service = service_tests.mock_session_service
mock_settings = service_tests.mock_settings
real_loop = service_tests.real_loop
service = service_tests.service


def _state(tmp_path: Path, session_id: UUID) -> CompositionState:
    source_path = tmp_path / "blobs" / str(session_id) / "input.csv"
    source_path.parent.mkdir(parents=True)
    source_path.write_text("text\nhello\n", encoding="utf-8")
    return CompositionState(
        sources={
            "source": SourceSpec(
                plugin="csv",
                on_success="rows",
                options={"path": str(source_path), "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            )
        },
        nodes=(
            NodeSpec.from_dict(
                {
                    "id": "protect",
                    "node_type": "transform",
                    "plugin": "azure_content_safety",
                    "input": "rows",
                    "on_success": "main",
                    "on_error": "main",
                    "options": {
                        "endpoint": "https://job230.cognitiveservices.azure.com",
                        "api_key": "test-key",
                        "fields": "all",
                        "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2},
                        "schema": {"mode": "observed"},
                    },
                }
            ),
        ),
        edges=(),
        outputs=(
            OutputSpec(
                name="main",
                plugin="json",
                options={"path": "outputs/main.jsonl", "format": "jsonl", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _settings(tmp_path: Path) -> WebSettings:
    return WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=10,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=5,
        composer_timeout_seconds=30.0,
        composer_rate_limit_per_minute=60,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
    )


def _same_target_state(tmp_path: Path, session_id: UUID) -> CompositionState:
    state = _state(tmp_path, session_id)
    shared_options = {
        "path": "outputs/shared.jsonl",
        "format": "jsonl",
        "mode": "append",
        "collision_policy": "append_or_create",
        "schema": {"mode": "observed"},
    }
    return replace(
        state,
        nodes=(replace(state.nodes[0], on_success="main", on_error="errors"),),
        outputs=(
            OutputSpec(name="main", plugin="json", options=shared_options, on_write_failure="discard"),
            OutputSpec(name="errors", plugin="json", options=shared_options, on_write_failure="discard"),
        ),
    )


def test_validate_route_preflight_shows_the_shared_graph_refusal(tmp_path: Path) -> None:
    session_id = uuid4()

    result = validate_pipeline_for_trained_operator(
        _state(tmp_path, session_id),
        _settings(tmp_path),
        yaml_generator,
        session_id=str(session_id),
    )

    assert not result.is_valid
    assert [error.error_code for error in result.errors] == ["content_protection_error_route_shares_output"]


def test_required_validate_message_never_offers_to_remove_the_step_for_one_physical_target(tmp_path: Path) -> None:
    session_id = uuid4()
    catalog = create_catalog_service()
    trained = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash="required-protection-route-test",
        principal_scope="user:test",
        available=trained.available,
        unavailable=(),
        selected=trained.selected,
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        control_modes=((PluginCapability.CONTENT_SAFETY, ControlMode.REQUIRED),),
        binding_generation_fingerprint="required-protection-route-test",
    )

    result = validate_pipeline(
        _same_target_state(tmp_path, session_id),
        _settings(tmp_path),
        yaml_generator,
        plugin_snapshot=snapshot,
        profile_registry=None,
        catalog=catalog,
        session_id=str(session_id),
    )

    matches = [error for error in result.errors if error.error_code == "content_protection_error_route_shares_output"]
    assert len(matches) == 1
    assert "Remove the step" not in matches[0].message


@pytest.mark.asyncio
async def test_run_start_refuses_before_creating_a_run(
    service: ExecutionServiceImpl,
    mock_session_service: MagicMock,
    mock_settings: object,
    execution_fixture: ExecutionTestCustody,
    tmp_path: Path,
) -> None:
    session_id = uuid4()
    state = _state(tmp_path, session_id)
    state_data = state.to_dict()
    record = mock_session_service.get_current_state.return_value
    record.session_id = session_id
    record.sources = state_data["sources"]
    record.nodes = state_data["nodes"]
    record.edges = state_data["edges"]
    record.outputs = state_data["outputs"]
    mock_settings.data_dir = tmp_path
    service._settings = mock_settings
    service._yaml_generator = yaml_generator

    with (
        patch("elspeth.web.execution.validation.validate_pipeline", new=real_validate_pipeline),
        pytest.raises(PipelineValidationError) as caught,
    ):
        await _execute(service, session_id=session_id, execution_fixture=execution_fixture)

    assert [error.error_code for error in caught.value.errors] == ["content_protection_error_route_shares_output"]
    mock_session_service.create_run.assert_not_awaited()
