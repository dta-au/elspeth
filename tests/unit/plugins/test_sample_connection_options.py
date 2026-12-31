"""Shipped connection examples require deployment-owned values at admission."""

from __future__ import annotations

from importlib import import_module

import pytest
import yaml

from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sinks.azure_blob_sink import AzureBlobSink, AzureBlobSinkConfig
from elspeth.plugins.sources.azure_blob_source import AzureBlobSource, AzureBlobSourceConfig
from elspeth.plugins.transforms.azure.ai_search import AzureAISearchTransform
from elspeth.plugins.transforms.azure.content_safety import AzureContentSafety, AzureContentSafetyConfig
from elspeth.plugins.transforms.azure.content_understanding import AzureContentUnderstanding
from elspeth.plugins.transforms.azure.document_intelligence import AzureDocumentIntelligence
from elspeth.plugins.transforms.azure.prompt_shield import AzurePromptShield
from tests.fixtures.deployment_options import (
    AZURE_BLOB_OPTIONS,
    AZURE_DOCUMENT_OPTIONS,
    AZURE_SAFETY_OPTIONS,
    AZURE_SEARCH_OPTIONS,
    AZURE_UNDERSTANDING_OPTIONS,
)

_TRANSFORMS = (
    AzureAISearchTransform,
    AzureContentSafety,
    AzureContentUnderstanding,
    AzureDocumentIntelligence,
    AzurePromptShield,
)


@pytest.mark.parametrize("plugin", _TRANSFORMS, ids=lambda plugin: plugin.name)
def test_transform_example_service_options_require_deployment_values(plugin: type) -> None:
    example = yaml.safe_load(plugin.example_use)["transform"]["options"]
    deployment = {
        "azure_ai_search": AZURE_SEARCH_OPTIONS,
        "azure_content_safety": AZURE_SAFETY_OPTIONS,
        "azure_content_understanding": AZURE_UNDERSTANDING_OPTIONS,
        "azure_document_intelligence": AZURE_DOCUMENT_OPTIONS,
        "azure_prompt_shield": AZURE_SAFETY_OPTIONS,
    }[plugin.name]
    config = {**plugin.probe_config(), **deployment}
    plugin.config_model.from_dict(config, plugin_name=plugin.name)
    field = "endpoint"
    samples = import_module(plugin.config_model.__module__).SAMPLE_CONNECTION_VALUES
    assert example[field] in samples
    for sample in samples:
        config[field] = sample
        with pytest.raises(PluginConfigError, match=rf"{field}.*deployment value") as raised:
            plugin.config_model.from_dict(config, plugin_name=plugin.name)
        assert raised.value.__cause__ is not None
        assert raised.value.__cause__.errors()[0]["type"] == "unfilled_placeholder_option"
        config[field] = deployment[field]
        plugin.config_model.from_dict(config, plugin_name=plugin.name)


@pytest.mark.parametrize("plugin,config_model", ((AzureBlobSource, AzureBlobSourceConfig), (AzureBlobSink, AzureBlobSinkConfig)))
def test_blob_example_service_options_require_deployment_values(plugin: type, config_model: type) -> None:
    example = yaml.safe_load(plugin.example_use)
    options = (
        next(iter(example["sources"].values()))["options"]
        if plugin is AzureBlobSource
        else next(iter(example["sinks"].values()))["options"]
    )
    deployment = AZURE_BLOB_OPTIONS
    config = {**options, **deployment}
    if plugin is AzureBlobSource:
        config["on_validation_failure"] = "discard"
    config_model.from_dict(config, plugin_name=plugin.name)
    field = "account_url"
    samples = import_module(config_model.__module__).SAMPLE_CONNECTION_VALUES
    assert options[field] in samples
    for sample in samples:
        config[field] = sample
        with pytest.raises(PluginConfigError, match=rf"{field}.*deployment value") as raised:
            config_model.from_dict(config, plugin_name=plugin.name)
        assert raised.value.__cause__ is not None
        assert raised.value.__cause__.errors()[0]["type"] == "unfilled_placeholder_option"
        config[field] = deployment[field]
        config_model.from_dict(config, plugin_name=plugin.name)


def test_documented_control_posture_is_accepted() -> None:
    config = {**AzureContentSafety.probe_config(), **AZURE_SAFETY_OPTIONS}
    config["thresholds"] = {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2}
    AzureContentSafetyConfig.from_dict(config, plugin_name=AzureContentSafety.name)
