"""Power Automate connection examples require deployment-owned values at admission."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.power_automate import PowerAutomateSinkConfig, PowerAutomateSourceConfig
from elspeth.plugins.sinks.power_automate import PowerAutomateSink
from elspeth.plugins.sources.power_automate import PowerAutomateSource
from elspeth.web.catalog.service import CatalogServiceImpl
from elspeth.web.execution.preflight import build_validated_runtime_graph
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.fixtures.deployment_options import POWER_AUTOMATE_OPTIONS

_FIELD = "trigger_url"
_PLUGINS = (
    pytest.param(PowerAutomateSource, PowerAutomateSourceConfig, "sources", id="source"),
    pytest.param(PowerAutomateSink, PowerAutomateSinkConfig, "sinks", id="sink"),
)


def _example_options(plugin: type[PowerAutomateSource] | type[PowerAutomateSink], section: str) -> dict[str, Any]:
    assert plugin.example_use is not None
    parsed = yaml.safe_load(plugin.example_use)
    return dict(next(iter(parsed[section].values()))["options"])


def _origin(url: str) -> str:
    return f"https://{urlsplit(url).hostname}"


def _assert_refused(config_model: Any, config: dict[str, Any], plugin_name: str) -> None:
    with pytest.raises(PluginConfigError, match=rf"{_FIELD}.*deployment value") as raised:
        config_model.from_dict(config, plugin_name=plugin_name)
    assert raised.value.__cause__ is not None
    assert raised.value.__cause__.errors()[0]["type"] == "unfilled_placeholder_option"


@pytest.mark.parametrize(("plugin", "config_model", "section"), _PLUGINS)
def test_example_trigger_url_requires_deployment_value(plugin: Any, config_model: Any, section: str) -> None:
    example = _example_options(plugin, section)
    _assert_refused(config_model, example, plugin.name)

    config = {**example, **POWER_AUTOMATE_OPTIONS}
    config_model.from_dict(config, plugin_name=plugin.name)

    samples = import_module(config_model.__module__).SAMPLE_CONNECTION_VALUES
    assert example[_FIELD] in samples
    assert POWER_AUTOMATE_OPTIONS[_FIELD] not in samples
    for sample in sorted(samples):
        _assert_refused(config_model, {**config, _FIELD: sample, "allowed_origin": _origin(sample)}, plugin.name)


@pytest.mark.parametrize(("plugin", "config_model", "section"), _PLUGINS)
def test_documented_default_option_is_not_refused(plugin: Any, config_model: Any, section: str) -> None:
    config = {**_example_options(plugin, section), **POWER_AUTOMATE_OPTIONS, "timeout_seconds": 90}
    parsed = config_model.from_dict(config, plugin_name=plugin.name)
    assert parsed.timeout_seconds == config_model.model_fields["timeout_seconds"].default


def _document(tmp_path: Path, trigger_url: str) -> str:
    options = {**_example_options(PowerAutomateSource, "sources"), _FIELD: trigger_url, "allowed_origin": _origin(trigger_url)}
    return yaml.safe_dump(
        {
            "sources": {"source": {"plugin": "power_automate", "on_success": "main", "options": options}},
            "sinks": {
                "main": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {"path": str(tmp_path / "output.json"), "schema": {"mode": "observed"}},
                }
            },
        }
    )


def test_settings_runtime_graph_refuses_example_trigger_url(tmp_path: Path) -> None:
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(CatalogServiceImpl(get_shared_plugin_manager()))
    example_url = _example_options(PowerAutomateSource, "sources")[_FIELD]
    sample = load_settings_from_yaml_string(_document(tmp_path, example_url), expand_env_vars=False)
    with pytest.raises(PluginConfigError, match=rf"{_FIELD}.*deployment value"):
        build_validated_runtime_graph(sample, plugin_snapshot=snapshot)
    deployment = load_settings_from_yaml_string(_document(tmp_path, POWER_AUTOMATE_OPTIONS[_FIELD]), expand_env_vars=False)
    build_validated_runtime_graph(deployment, plugin_snapshot=snapshot)
