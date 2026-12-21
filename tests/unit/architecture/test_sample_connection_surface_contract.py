"""Shipped connection examples stay aligned with plugin admission."""

from __future__ import annotations

import importlib
import re
import sys
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError

from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.plugins.infrastructure.azure_auth import AzureAuthConfig
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.validation import get_sink_config_model, get_source_config_model, get_transform_config_model
from elspeth.plugins.sinks.database_sink import DatabaseSink, DatabaseSinkConfig
from elspeth.web.catalog.service import CatalogServiceImpl
from tests.fixtures.deployment_options import (
    AWS_S3_OPTIONS,
    AZURE_BLOB_OPTIONS,
    AZURE_DOCUMENT_OPTIONS,
    AZURE_SAFETY_OPTIONS,
    AZURE_SEARCH_OPTIONS,
    AZURE_UNDERSTANDING_OPTIONS,
    DATABASE_OPTIONS,
    DATAVERSE_OPTIONS,
    POWER_AUTOMATE_OPTIONS,
)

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
    ("sink", "database"): ("table",),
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
    ("sink", "database"): DATABASE_OPTIONS,
}
_MISSING_TARGET_ERROR_PLUGINS = frozenset({"azure_blob", "dataverse", "power_automate", "aws_s3"})
# Only the bucket guidance is pinned. Plain bucket names have no URL syntax.
_BUCKET_HINTS = {
    "source": "Reference a real pre-existing S3 bucket and object key; this source does not create source data.",
    "sink": "Use the default AWS credential chain and provide a real bucket plus key template.",
}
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
        samples: frozenset[str] = module.SAMPLE_CONNECTION_VALUES
        options = _example_options(kind, entry.example_use)
        for field in _TARGET_FIELDS[key]:
            assert options[field] in samples, (key, field, options[field])
            assert _DEPLOYMENT_VALUES[key][field] not in samples, (key, field)
        plugin_cls = plugin_getters[kind](entry.name)
        assistance = plugin_cls.get_agent_assistance(issue_code=None)
        descriptions = [model.__doc__ or "", plugin_cls.__doc__ or ""]
        properties = model.model_json_schema()["properties"]
        descriptions.extend(str(item.get("description", "")) for item in properties.values())
        if entry.name == "aws_s3":
            assert properties["bucket"]["description"] == "S3 bucket name or access-point identifier"
            assert assistance is not None
            bucket_hints = [hint.text for hint in assistance.composer_hints if "bucket" in hint.text.casefold()]
            assert bucket_hints == [_BUCKET_HINTS[kind]], bucket_hints
        if assistance is not None:
            descriptions.append(assistance.summary)
            descriptions.extend(hint.text for hint in assistance.composer_hints)
        for description in descriptions:
            assert not _URL.search(description), key
            assert all(sample not in description for sample in samples), key

        if entry.name in _MISSING_TARGET_ERROR_PLUGINS:
            missing_target = {field: value for field, value in options.items() if field not in _TARGET_FIELDS[key]}
            with pytest.raises(PluginConfigError) as raised:
                model.from_dict(missing_target, plugin_name=entry.name)
            assert not _URL.search(str(raised.value)), key
            assert all(sample not in str(raised.value) for sample in samples), key
    assert seen == set(_TARGET_FIELDS)


def _yaml_blocks(markdown: str) -> list[str]:
    return re.findall(r"^```yaml\n(.*?)^```$", markdown, flags=re.MULTILINE | re.DOTALL)


def test_blob_example_requests_deployment_values() -> None:
    env_text = (_ROOT / "examples/azure_blob_sentiment/.env.example").read_text()
    env_values = dict(line.split("=", 1) for line in env_text.splitlines() if line and not line.startswith("#") and "=" in line)
    for variable in ("AZURE_STORAGE_ACCOUNT", "AZURE_STORAGE_ACCOUNT_URL", "AZURE_CONTENT_SAFETY_ENDPOINT"):
        assert env_values[variable] == ""
    readme = (_ROOT / "examples/azure_blob_sentiment/README.md").read_text()
    account_names = re.findall(r"--account-name (\S+)", readme)
    assert account_names and set(account_names) == {'"$AZURE_STORAGE_ACCOUNT"'}
    methods = set()
    controls = set()
    for block in _yaml_blocks(readme):
        example = yaml.safe_load(block)
        if isinstance(example, list):
            for node in example:
                if node["plugin"] in {"azure_prompt_shield", "azure_content_safety"}:
                    assert node["options"]["endpoint"] == "${AZURE_CONTENT_SAFETY_ENDPOINT}"
                    controls.add(node["plugin"])
        elif "source" in example and example["source"]["plugin"] == "azure_blob":
            options = example["source"]["options"]
            if "account_url" in options or "connection_string" not in options:
                assert options["account_url"] == "${AZURE_STORAGE_ACCOUNT_URL}"
                methods.update(options.keys() & {"sas_token", "use_managed_identity", "client_secret"})
    assert methods == {"sas_token", "use_managed_identity", "client_secret"}
    assert controls == {"azure_prompt_shield", "azure_content_safety"}


def test_s3_reference_requests_a_deployment_bucket() -> None:
    blocks = _yaml_blocks((_ROOT / "docs/reference/configuration.md").read_text())
    sinks = [
        sink
        for block in blocks
        if "aws_s3" in block
        for sink in yaml.safe_load(block).get("sinks", {}).values()
        if sink["plugin"] == "aws_s3"
    ]
    assert sinks
    for sink in sinks:
        assert sink["options"]["bucket"] == "${AWS_S3_RESULTS_BUCKET}"


def test_power_automate_oauth_examples_request_deployment_values() -> None:
    methods = set()
    for block in _yaml_blocks((_ROOT / "docs/reference/power-automate.md").read_text()):
        example = yaml.safe_load(block)
        if "auth" not in example:
            continue
        method = example["auth"]["method"]
        if method in {"service_principal", "managed_identity"}:
            assert example["trigger_url"] == "${POWER_AUTOMATE_OAUTH_TRIGGER_URL}"
            assert example["allowed_origin"] == "${POWER_AUTOMATE_ALLOWED_ORIGIN}"
            methods.add(method)
    assert methods == {"service_principal", "managed_identity"}


@pytest.mark.parametrize(
    "options",
    ({"sas_token": "token"}, {"use_managed_identity": True}, {"tenant_id": "tenant", "client_id": "id", "client_secret": "secret"}),
)
def test_storage_auth_requests_deployment_url_without_an_example(options: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="requires account_url") as raised:
        AzureAuthConfig.model_validate(options)
    (error,) = raised.value.errors()
    assert "deployment" in error["msg"]
    assert not _URL.search(error["msg"])
    assert not _URL.search(AzureAuthConfig.__doc__ or "")


def test_shipped_connection_samples_belong_to_plugin_sets() -> None:
    _assert_sample_surfaces()


def test_database_example_requires_a_destination_and_keeps_the_provisioned_ledger() -> None:
    options = _example_options("sink", DatabaseSink.example_use)
    assert options["table"] == "REPLACE_WITH_DEPLOYMENT_TABLE"
    options["url"] = "sqlite:///deployment.db"
    with pytest.raises(PluginConfigError, match="table requires a deployment value"):
        DatabaseSinkConfig.from_dict(options, plugin_name=DatabaseSink.name)

    config = DatabaseSinkConfig.from_dict({**options, "table": "processed_records"}, plugin_name=DatabaseSink.name)
    assert config.table == "processed_records"
    assert config.effect_ledger is not None
    assert config.effect_ledger.table == "_elspeth_sink_effects"


def test_database_destination_marker_is_rejected_before_opening_a_connection() -> None:
    options = {"table": "REPLACE_WITH_DEPLOYMENT_TABLE", "url": "sqlite:///deployment.db", "schema": {"mode": "observed"}}
    with pytest.raises(ValidationError) as raised:
        DatabaseSinkConfig.model_validate(options)
    (error,) = raised.value.errors()
    assert error["loc"] == ("table",)
    assert error["type"] == "unfilled_placeholder_option"


def test_unrelated_catalogue_entry_has_no_target_options() -> None:
    entry = next(entry for kind, entry in _entries() if kind == "transform" and entry.name == "passthrough")
    assert ("transform", entry.name) not in _TARGET_FIELDS
    assert "endpoint" not in _example_options("transform", entry.example_use)


def test_catalogue_sample_in_config_guidance_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    model = get_transform_config_model("azure_prompt_shield")
    assert model is not None
    entry = next(item for kind, item in _entries() if kind == "transform" and item.name == "azure_prompt_shield")
    sample = _example_options("transform", entry.example_use)["endpoint"]
    monkeypatch.setattr(model, "__doc__", f"Set endpoint to {sample}")
    with pytest.raises(AssertionError, match="azure_prompt_shield"):
        _assert_sample_surfaces()


def test_bucket_example_in_source_description_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    model = get_source_config_model("aws_s3")
    assert model is not None
    schema = model.model_json_schema()
    schema["properties"]["bucket"]["description"] += " (e.g. other-sample-bucket)"
    monkeypatch.setattr(model, "model_json_schema", staticmethod(lambda **kwargs: schema))
    with pytest.raises(AssertionError, match="other-sample-bucket"):
        _assert_sample_surfaces()


def test_bucket_example_in_sink_hint_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = get_shared_plugin_manager().get_sink_by_name("aws_s3")
    assistance = sink.get_agent_assistance(issue_code=None)
    assert assistance is not None
    altered = replace(assistance, composer_hints=(*assistance.composer_hints, ComposerHint("Set bucket to other-sample-bucket.")))
    monkeypatch.setattr(sink, "get_agent_assistance", staticmethod(lambda *, issue_code: altered))
    with pytest.raises(AssertionError, match="other-sample-bucket"):
        _assert_sample_surfaces()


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
