"""Connection examples are refused at each runtime admission path."""

from __future__ import annotations

from pathlib import Path

import pytest

from elspeth.cli import _instantiate_plugins_for_runtime_preflight
from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.engine.orchestrator.preflight import SinkEffectExecutionPurpose
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.catalog.service import CatalogServiceImpl
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.execution.preflight import build_validated_runtime_graph
from elspeth.web.execution.validation import validate_pipeline_for_trained_operator
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.fixtures.deployment_options import AZURE_SAFETY_OPTIONS
from tests.unit.web.execution.test_validation import _make_settings


def _document(tmp_path: Path, endpoint: str) -> str:
    input_path = tmp_path / "blobs" / "offline-test" / "input.txt"
    input_path.parent.mkdir(parents=True, exist_ok=True)
    input_path.write_text("record\n")
    (tmp_path / "outputs" / "offline-test").mkdir(parents=True, exist_ok=True)
    return f"""sources:
  source:
    plugin: text
    on_success: rows
    options:
      path: {input_path}
      column: text
      schema: {{mode: observed}}
      on_validation_failure: discard
transforms:
  - name: shield
    plugin: azure_prompt_shield
    input: rows
    on_success: output
    on_error: discard
    options:
      endpoint: {endpoint}
      api_key: offline-token
      fields: [text]
      schema: {{mode: observed}}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: {tmp_path / "outputs" / "offline-test" / "output.json"}
      schema: {{mode: observed}}
"""


def _sample_endpoint() -> str:
    catalog = CatalogServiceImpl(get_shared_plugin_manager())
    import yaml

    entry = next(item for item in catalog.list_transforms() if item.name == "azure_prompt_shield")
    return yaml.safe_load(entry.example_use)["transform"]["options"]["endpoint"]


def test_settings_runtime_graph_refuses_sample_option(tmp_path: Path) -> None:
    catalog = CatalogServiceImpl(get_shared_plugin_manager())
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    sample = load_settings_from_yaml_string(_document(tmp_path, _sample_endpoint()), expand_env_vars=False)
    with pytest.raises(PluginConfigError, match=r"endpoint.*deployment value"):
        build_validated_runtime_graph(sample, plugin_snapshot=snapshot)
    deployment = load_settings_from_yaml_string(_document(tmp_path, AZURE_SAFETY_OPTIONS["endpoint"]), expand_env_vars=False)
    build_validated_runtime_graph(deployment, plugin_snapshot=snapshot)


def test_import_run_preflight_refuses_sample_option(tmp_path: Path) -> None:
    state = composition_state_from_runtime_yaml(_document(tmp_path, _sample_endpoint()))
    result = validate_pipeline_for_trained_operator(state, _make_settings(str(tmp_path)), yaml_generator, session_id="offline-test")
    assert result.is_valid is False
    assert any("endpoint" in error.message and "deployment value" in error.message for error in result.errors), [
        (error.component_id, error.message) for error in result.errors
    ]


def test_resume_config_phase_refuses_sample_option(tmp_path: Path) -> None:
    sample = load_settings_from_yaml_string(_document(tmp_path, _sample_endpoint()), expand_env_vars=False)
    with pytest.raises(PluginConfigError, match=r"endpoint.*deployment value"):
        _instantiate_plugins_for_runtime_preflight(sample, purpose=SinkEffectExecutionPurpose.RESUME)
