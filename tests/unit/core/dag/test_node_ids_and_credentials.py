"""The id of each kind of step reads a credential in its options only through the fingerprint key."""

from __future__ import annotations

from pathlib import Path

import pytest

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.core.dag import ExecutionGraph, GraphValidationError
from elspeth.plugins.infrastructure.runtime_factory import instantiate_plugins_from_config

_KINDS = ("source", "transform", "aggregation", "collector", "sink")


def _settings(root: Path) -> str:
    schema = "schema: {mode: observed}"
    return f"""
sources:
  docs:
    plugin: json
    on_success: rows
    options: {{path: {root / "in.json"}, on_validation_failure: discard, {schema}}}
transforms:
  - name: explode
    plugin: json_explode
    input: rows
    on_success: pages
    on_error: discard
    options: {{array_field: pages, output_field: page, {schema}}}
collectors:
  - name: stitch
    plugin: batch_stats
    input: pages
    on_success: totals
    options: {{value_field: reading, {schema}}}
scopes:
  - {{name: document, opener: explode, closer: stitch, policy: require_all}}
aggregations:
  - name: total
    plugin: batch_stats
    input: totals
    on_success: out
    on_error: discard
    trigger: {{count: 2}}
    options: {{value_field: count, {schema}}}
sinks:
  out:
    plugin: json
    on_write_failure: discard
    options: {{path: {root / "out.json"}, {schema}}}
"""


def _ids(root: Path, added: dict[str, object]) -> dict[str, str]:
    """Build the graph of real plugins with ``added`` in the options of each step."""
    settings = load_settings_from_yaml_string(_settings(root))
    bundle = instantiate_plugins_from_config(settings)
    for plugin in (*bundle.sources.values(), *(wired.plugin for wired in bundle.transforms), *bundle.sinks.values()):
        plugin.config = {**plugin.config, **added}
    aggregations = {
        name: (plugin, entry.model_copy(update={"options": {**entry.options, **added}}))
        for name, (plugin, entry) in bundle.aggregations.items()
    }
    collectors = {
        name: (plugin, entry.model_copy(update={"options": {**entry.options, **added}}))
        for name, (plugin, entry) in bundle.collectors.items()
    }
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=aggregations,
        gates=[],
        collectors=collectors,
        scope_settings=list(settings.scopes),
    )
    return {str(node.node_id).partition("_")[0]: str(node.node_id) for node in graph.get_nodes()}


@pytest.mark.parametrize("kind", _KINDS)
def test_the_id_changes_with_the_credential_and_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    found, plain = set(), set()
    for key in ("one-key", "another-key"):
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        found |= {_ids(tmp_path, {"api_key": value})[kind] for value in ("first", "second")}
        plain.add(_ids(tmp_path, {})[kind])
    assert (len(found), len(plain)) == (4, 1)


@pytest.mark.parametrize("kind", _KINDS)
def test_without_a_key_the_id_reads_a_number_below_such_a_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    assert _ids(tmp_path, {"customer_key": 50})[kind] != _ids(tmp_path, {"customer_key": 2})[kind]


@pytest.mark.parametrize("kind", _KINDS)
def test_developer_mode_id_reads_text_below_a_credential_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    assert _ids(tmp_path, {"customer_key": "Title One"})[kind] != _ids(tmp_path, {"customer_key": "Title Two"})[kind]


def test_a_credential_beside_its_own_fingerprint_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "one-key")
    with pytest.raises(GraphValidationError, match="both 'api_key' and 'api_key_fingerprint'") as refused:
        _ids(tmp_path, {"api_key": "first", "api_key_fingerprint": "second"})
    assert "first" not in str(refused.value)
