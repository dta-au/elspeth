"""Shipped connection examples stay aligned with plugin admission."""

from __future__ import annotations

import importlib
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from tests.fixtures.deployment_options import (
    AWS_S3_OPTIONS,
    AZURE_BLOB_OPTIONS,
    AZURE_DOCUMENT_OPTIONS,
    AZURE_SAFETY_OPTIONS,
    AZURE_SEARCH_OPTIONS,
    AZURE_UNDERSTANDING_OPTIONS,
    DATAVERSE_OPTIONS,
    POWER_AUTOMATE_OPTIONS,
)

from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.validation import get_sink_config_model, get_source_config_model, get_transform_config_model
from elspeth.web.catalog.service import CatalogServiceImpl

_TARGET_FIELDS = {
    ("source", "azure_blob"): ("account_url",),
    ("sink", "azure_blob"): ("account_url",),
    ("transform", "azure_ai_search"): ("endpoint",),
    ("transform", "azure_content_safety"): ("endpoint",),
    ("transform", "azure_content_understanding"): ("endpoint",),
    ("transform", "azure_document_intelligence"): ("endpoint",),
    ("transform", "azure_prompt_shield"): ("endpoint",),
    ("source", "dataverse"): ("environment_url",),
    ("sink", "dataverse"): ("environment_url",),
    ("source", "power_automate"): ("trigger_url",),
    ("sink", "power_automate"): ("trigger_url",),
    ("source", "aws_s3"): ("bucket",),
    ("sink", "aws_s3"): ("bucket",),
}
_DEPLOYMENT_VALUES = {
    ("source", "azure_blob"): AZURE_BLOB_OPTIONS,
    ("sink", "azure_blob"): AZURE_BLOB_OPTIONS,
    ("transform", "azure_ai_search"): AZURE_SEARCH_OPTIONS,
    ("transform", "azure_content_safety"): AZURE_SAFETY_OPTIONS,
    ("transform", "azure_content_understanding"): AZURE_UNDERSTANDING_OPTIONS,
    ("transform", "azure_document_intelligence"): AZURE_DOCUMENT_OPTIONS,
    ("transform", "azure_prompt_shield"): AZURE_SAFETY_OPTIONS,
    ("source", "dataverse"): DATAVERSE_OPTIONS,
    ("sink", "dataverse"): DATAVERSE_OPTIONS,
    ("source", "power_automate"): POWER_AUTOMATE_OPTIONS,
    ("sink", "power_automate"): POWER_AUTOMATE_OPTIONS,
    ("source", "aws_s3"): AWS_S3_OPTIONS,
    ("sink", "aws_s3"): AWS_S3_OPTIONS,
}
_MISSING_TARGET_ERROR_PLUGINS = frozenset({"azure_blob", "dataverse", "power_automate", "aws_s3"})
_URL = re.compile(r"https://[^\s\"'`,;)}]+")
_ROOT = Path(__file__).resolve().parents[3]


def _entries() -> Iterable[tuple[str, object]]:
    catalog = CatalogServiceImpl(get_shared_plugin_manager())
    for kind, entries in (("source", catalog.list_sources()), ("transform", catalog.list_transforms()), ("sink", catalog.list_sinks())):
        for entry in entries:
            yield kind, entry


def _example_options(kind: str, example_use: str) -> dict[str, object]:
    parsed = yaml.safe_load(example_use)
    if kind == "transform":
        return parsed["transform"]["options"]
    section = "sources" if kind == "source" else "sinks"
    return next(iter(parsed[section].values()))["options"]


def _assert_sample_surfaces() -> None:
    seen: set[tuple[str, str]] = set()
    manager = get_shared_plugin_manager()
    model_getters = {"source": get_source_config_model, "transform": get_transform_config_model, "sink": get_sink_config_model}
    plugin_getters = {"source": manager.get_source_by_name, "transform": manager.get_transform_by_name, "sink": manager.get_sink_by_name}
    for kind, entry in _entries():
        key = (kind, entry.name)
        if key not in _TARGET_FIELDS:
            continue
        seen.add(key)
        model = model_getters[kind](entry.name)
        assert model is not None
        module = importlib.import_module(model.__module__)
        samples: frozenset[str] = getattr(module, "SAMPLE_CONNECTION_VALUES", frozenset())
        options = _example_options(kind, entry.example_use)
        for field in _TARGET_FIELDS[key]:
            assert options[field] in samples, (key, field, options[field])
            assert _DEPLOYMENT_VALUES[key][field] not in samples, (key, field)
        plugin_cls = plugin_getters[kind](entry.name)
        assistance = plugin_cls.get_agent_assistance(issue_code=None)
        descriptions = [model.__doc__ or "", plugin_cls.__doc__ or ""]
        descriptions.extend(str(item.get("description", "")) for item in model.model_json_schema()["properties"].values())
        if assistance is not None:
            descriptions.extend((assistance.summary, *assistance.composer_hints))
        for description in descriptions:
            for sample in _URL.findall(description):
                assert sample.rstrip(".") in samples, (key, sample)

        if entry.name in _MISSING_TARGET_ERROR_PLUGINS:
            missing_target = {field: value for field, value in options.items() if field not in _TARGET_FIELDS[key]}
            with pytest.raises(PluginConfigError) as raised:
                model.from_dict(missing_target, plugin_name=entry.name)
            for sample in _URL.findall(str(raised.value)):
                assert sample.rstrip(".") in samples, (key, sample)
    assert seen == set(_TARGET_FIELDS)

    env_text = (_ROOT / "examples/azure_blob_sentiment/.env.example").read_text()
    env_values = dict(line.split("=", 1) for line in env_text.splitlines() if line and not line.startswith("#") and "=" in line)
    env_targets = {
        "AZURE_STORAGE_ACCOUNT_URL": ("source", "azure_blob"),
        "AZURE_CONTENT_SAFETY_ENDPOINT": ("transform", "azure_content_safety"),
    }
    for variable, key in env_targets.items():
        value = env_values[variable]
        if value:
            model = model_getters[key[0]](key[1])
            assert model is not None
            module = importlib.import_module(model.__module__)
            assert value in module.SAMPLE_CONNECTION_VALUES, (variable, value)


def test_shipped_connection_samples_belong_to_plugin_sets() -> None:
    _assert_sample_surfaces()


def test_unrelated_catalogue_entry_has_no_target_options() -> None:
    entry = next(entry for kind, entry in _entries() if kind == "transform" and entry.name == "passthrough")
    assert ("transform", entry.name) not in _TARGET_FIELDS
    assert "endpoint" not in _example_options("transform", entry.example_use)


def test_new_catalogue_sample_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = list(_entries())
    entry = next(item for kind, item in entries if kind == "transform" and item.name == "azure_prompt_shield")
    original = entry.example_use
    sample = _example_options("transform", original)["endpoint"]
    changed = original.replace(sample, "https://other-sample.cognitiveservices.azure.com")
    assert changed != original
    altered = [(kind, SimpleNamespace(name=item.name, example_use=changed) if item is entry else item) for kind, item in entries]
    monkeypatch.setattr(sys.modules[__name__], "_entries", lambda: iter(altered))
    with pytest.raises(AssertionError, match="other-sample"):
        _assert_sample_surfaces()


@pytest.mark.parametrize(
    ("kind", "name", "field", "variant"),
    (
        ("source", "dataverse", "environment_url", "https://other-sample.crm.dynamics.com"),
        ("sink", "power_automate", "trigger_url", "https://other-sample.example.org/workflows/example/triggers/manual/paths/invoke"),
        ("source", "aws_s3", "bucket", "other-sample-bucket"),
    ),
)
def test_new_connection_sample_is_detected(kind: str, name: str, field: str, variant: str, monkeypatch: pytest.MonkeyPatch) -> None:
    entries = list(_entries())
    entry = next(item for item_kind, item in entries if item_kind == kind and item.name == name)
    original = entry.example_use
    sample = _example_options(kind, original)[field]
    assert original.count(sample) == 1
    changed = original.replace(sample, variant)
    altered = [(item_kind, SimpleNamespace(name=item.name, example_use=changed) if item is entry else item) for item_kind, item in entries]
    monkeypatch.setattr(sys.modules[__name__], "_entries", lambda: iter(altered))
    with pytest.raises(AssertionError, match="other-sample"):
        _assert_sample_surfaces()
