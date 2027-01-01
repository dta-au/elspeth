"""Tests for CatalogServiceImpl with real PluginManager."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from typing import Any

import pytest

from elspeth.contracts.plugin_capabilities import (
    CapabilityDeclaration,
    ControlRole,
    PluginCapability,
    WebConfigAuthority,
)
from elspeth.plugins.infrastructure.discovery import create_dynamic_hookimpl
from elspeth.plugins.infrastructure.manager import PluginManager, get_shared_plugin_manager
from elspeth.plugins.sources.llm import LLMSource
from elspeth.plugins.transforms.aws.textract_document_analysis import AWSTextractDocumentAnalysis
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.catalog.schemas import PluginSchemaInfo, PluginSecretRequirement, PluginSummary
from elspeth.web.catalog.service import CatalogServiceImpl


@pytest.fixture(scope="module")
def plugin_manager() -> PluginManager:
    """Shared PluginManager with builtins registered."""
    pm = PluginManager()
    pm.register_builtin_plugins()
    return pm


@pytest.fixture(scope="module")
def catalog(plugin_manager: PluginManager) -> CatalogServiceImpl:
    return CatalogServiceImpl(plugin_manager)


@pytest.fixture(scope="module")
def llm_source_catalog() -> CatalogServiceImpl:
    manager = PluginManager()
    manager.register_builtin_plugins()
    if all(source.name != "llm" for source in manager.get_sources()):
        manager.register(create_dynamic_hookimpl([LLMSource], "elspeth_get_source"))
    return CatalogServiceImpl(manager)


class TestCatalogService:
    """CatalogServiceImpl satisfies the CatalogService protocol."""

    def test_implements_protocol(self, catalog: CatalogServiceImpl) -> None:
        assert isinstance(catalog, CatalogService)

    def test_catalog_schema_omits_internal_secret_field_annotations(self, catalog: CatalogServiceImpl) -> None:
        schema = catalog.get_schema("sink", "database").json_schema

        assert "elspeth_secret_config" not in json.dumps(schema, sort_keys=True)

    def test_all_builtin_reference_content_is_serialized_unchanged(
        self,
        catalog: CatalogServiceImpl,
        plugin_manager: PluginManager,
    ) -> None:
        groups = (
            ("source", catalog.list_sources(), plugin_manager.get_sources()),
            ("transform", catalog.list_transforms(), plugin_manager.get_transforms()),
            ("sink", catalog.list_sinks(), plugin_manager.get_sinks()),
        )
        assert sum(len(summaries) for _, summaries, _ in groups) == 60

        for kind, summaries, plugin_classes in groups:
            classes_by_name = {plugin_cls.name: plugin_cls for plugin_cls in plugin_classes}
            assert {summary.name for summary in summaries} == set(classes_by_name), kind
            for summary in summaries:
                plugin_cls = classes_by_name[summary.name]
                assert summary.usage_when_to_use == plugin_cls.usage_when_to_use
                assert summary.usage_when_not_to_use == plugin_cls.usage_when_not_to_use
                assert summary.example_use == plugin_cls.example_use
                assert summary.capability_tags == plugin_cls.capability_tags

    def test_aggregation_modes_follow_batch_class_declarations(self, catalog: CatalogServiceImpl) -> None:
        summaries = {summary.name: summary for summary in catalog.list_transforms()}
        assert summaries["batch_rank"].aggregation_output_modes == ("transform", "passthrough")
        assert summaries["batch_outlier_annotator"].aggregation_output_modes == ("transform",)
        assert summaries["value_transform"].aggregation_output_modes == ()
        assert catalog.get_schema("transform", "batch_rank").aggregation_output_modes == ("transform", "passthrough")
        assert catalog.get_schema("transform", "batch_outlier_annotator").aggregation_output_modes == ("transform",)
        from elspeth.web.composer.planner_authoring_aids import planner_plugin_contract

        assert planner_plugin_contract(catalog.get_schema("transform", "batch_rank")).to_dict()["aggregation_output_modes"] == [
            "transform",
            "passthrough",
        ]


class TestListSources:
    """list_sources() returns all registered source plugins."""

    def test_returns_non_empty_list(self, catalog: CatalogServiceImpl) -> None:
        sources = catalog.list_sources()
        assert len(sources) > 0

    def test_csv_source_present(self, catalog: CatalogServiceImpl) -> None:
        sources = catalog.list_sources()
        names = [s.name for s in sources]
        assert "csv" in names

    def test_text_source_present(self, catalog: CatalogServiceImpl) -> None:
        sources = catalog.list_sources()
        names = [s.name for s in sources]
        assert "text" in names

    def test_llm_source_summary_is_source_native(self, llm_source_catalog: CatalogServiceImpl) -> None:
        source = next(item for item in llm_source_catalog.list_sources() if item.name == "llm")

        assert source.plugin_type == "source"
        assert source.web_config_authority is WebConfigAuthority.OPERATOR_PROFILED
        assert source.policy_capabilities == (CapabilityDeclaration(PluginCapability.LLM),)
        assert source.usage_when_to_use is not None and "one generated row" in source.usage_when_to_use
        assert source.usage_when_not_to_use is not None and "incoming rows" in source.usage_when_not_to_use
        assert source.example_use is not None and "profile: approved-generation" in source.example_use
        assert source.composer_hints

    def test_all_entries_are_plugin_summaries(self, catalog: CatalogServiceImpl) -> None:
        sources = catalog.list_sources()
        for s in sources:
            assert isinstance(s, PluginSummary)
            assert s.plugin_type == "source"
            assert s.name
            assert s.description

    def test_config_fields_populated_for_csv(self, catalog: CatalogServiceImpl) -> None:
        sources = catalog.list_sources()
        csv_source = next(s for s in sources if s.name == "csv")
        field_names = [f.name for f in csv_source.config_fields]
        assert "path" in field_names

    def test_config_field_has_type_and_required(self, catalog: CatalogServiceImpl) -> None:
        sources = catalog.list_sources()
        csv_source = next(s for s in sources if s.name == "csv")
        for field in csv_source.config_fields:
            assert field.type
            assert isinstance(field.required, bool)

    def test_matches_plugin_manager_count(self, catalog: CatalogServiceImpl, plugin_manager: PluginManager) -> None:
        sources = catalog.list_sources()
        assert len(sources) == len(plugin_manager.get_sources())


class TestListTransforms:
    """list_transforms() returns all registered transform plugins."""

    def test_returns_non_empty_list(self, catalog: CatalogServiceImpl) -> None:
        transforms = catalog.list_transforms()
        assert len(transforms) > 0

    def test_policy_metadata_is_closed_and_kind_qualified(self, catalog: CatalogServiceImpl) -> None:
        transforms = {item.name: item for item in catalog.list_transforms()}

        assert transforms["llm"].web_config_authority is WebConfigAuthority.OPERATOR_PROFILED
        assert transforms["llm"].policy_capabilities == (CapabilityDeclaration(PluginCapability.LLM),)
        assert transforms["azure_prompt_shield"].policy_capabilities == (
            CapabilityDeclaration(
                PluginCapability.PROMPT_SHIELD,
                ControlRole.INPUT,
                blocks_positive_detection=True,
            ),
        )
        assert transforms["azure_content_safety"].policy_capabilities == (
            CapabilityDeclaration(
                PluginCapability.CONTENT_SAFETY,
                ControlRole.OUTPUT,
                blocks_positive_detection=True,
            ),
        )

    def test_passthrough_present(self, catalog: CatalogServiceImpl) -> None:
        transforms = catalog.list_transforms()
        names = [t.name for t in transforms]
        assert "passthrough" in names

    def test_all_entries_have_transform_type(self, catalog: CatalogServiceImpl) -> None:
        transforms = catalog.list_transforms()
        assert len(transforms) > 0, "catalog returned no transforms; type assertion would be vacuously true"
        for t in transforms:
            assert t.plugin_type == "transform"

    def test_matches_plugin_manager_count(self, catalog: CatalogServiceImpl, plugin_manager: PluginManager) -> None:
        transforms = catalog.list_transforms()
        assert len(transforms) == len(plugin_manager.get_transforms())

    def test_no_gates_in_transforms(self, catalog: CatalogServiceImpl) -> None:
        """Gates are config-driven system operations, not plugins (AC6)."""
        transforms = catalog.list_transforms()
        names = {t.name for t in transforms}
        # Gates are not registered in PluginManager.get_transforms(), so they
        # should never appear here. Known gate names for a sanity check:
        gate_names = {"threshold_gate", "routing_gate", "classification_gate"}
        assert names.isdisjoint(gate_names), f"Gates found in transforms: {names & gate_names}"

    def test_batch_aware_transform_summary_hides_required_input_fields(self, catalog: CatalogServiceImpl) -> None:
        """ADR-013: batch-aware transforms cannot advertise declared input fields."""
        transforms = catalog.list_transforms()
        batch_stats = next(t for t in transforms if t.name == "batch_stats")

        field_names = {field.name for field in batch_stats.config_fields}

        assert "required_input_fields" not in field_names

    def test_azure_prompt_shield_declares_content_safety_secret_requirement(self, catalog: CatalogServiceImpl) -> None:
        """Composer discovery must not advertise Prompt Shield without its Azure key."""
        transforms = catalog.list_transforms()
        prompt_shield = next(t for t in transforms if t.name == "azure_prompt_shield")
        expected = (PluginSecretRequirement(field="api_key", candidates=("AZURE_CONTENT_SAFETY_KEY",)),)

        assert prompt_shield.secret_requirements == expected
        assert catalog.get_schema("transform", "azure_prompt_shield").secret_requirements == expected

    def test_textract_transform_is_discoverable_with_credentials_characteristic(
        self,
        catalog: CatalogServiceImpl,
    ) -> None:
        transforms = catalog.list_transforms()
        textract = next(item for item in transforms if item.name == "aws_textract_document_analysis")

        assert "credentials" in textract.audit_characteristics
        schema = catalog.get_schema("transform", "aws_textract_document_analysis")
        names = {field["name"] for field in schema.knob_schema["fields"]}
        assert {"auth_mode", "aws_access_key_id", "aws_secret_access_key", "aws_session_token"} <= names

    def test_textract_shared_discovery_and_assistance_describe_secure_async_s3_usage(self) -> None:
        transform_cls = get_shared_plugin_manager().get_transform_by_name("aws_textract_document_analysis")
        assistance = transform_cls.get_agent_assistance()

        assert transform_cls is AWSTextractDocumentAnalysis
        assert assistance is not None
        guidance = "\n".join((assistance.summary, *(hint.text for hint in assistance.composer_hints)))
        assert "S3" in guidance
        assert "asynchronous" in guidance
        assert "{secret_ref:" in guidance
        assert "inline" in guidance


class TestListSinks:
    """list_sinks() returns all registered sink plugins."""

    def test_returns_non_empty_list(self, catalog: CatalogServiceImpl) -> None:
        sinks = catalog.list_sinks()
        assert len(sinks) > 0

    def test_csv_sink_present(self, catalog: CatalogServiceImpl) -> None:
        sinks = catalog.list_sinks()
        names = [s.name for s in sinks]
        assert "csv" in names

    def test_text_sink_present(self, catalog: CatalogServiceImpl) -> None:
        sinks = catalog.list_sinks()
        names = [s.name for s in sinks]
        assert "text" in names

    def test_all_entries_have_sink_type(self, catalog: CatalogServiceImpl) -> None:
        sinks = catalog.list_sinks()
        for s in sinks:
            assert s.plugin_type == "sink"

    def test_matches_plugin_manager_count(self, catalog: CatalogServiceImpl, plugin_manager: PluginManager) -> None:
        sinks = catalog.list_sinks()
        assert len(sinks) == len(plugin_manager.get_sinks())

    def test_dataverse_alternate_key_not_a_secret_requirement(self, catalog: CatalogServiceImpl) -> None:
        """Regression (elspeth-61f2c0732e): ``alternate_key`` is a required
        *structural* field (the upsert routing column name) — the bare ``_key``
        suffix heuristic must not advertise it as a required wired secret."""
        sinks = catalog.list_sinks()
        dataverse = next(s for s in sinks if s.name == "dataverse")

        assert "alternate_key" not in {r.field for r in dataverse.secret_requirements}
        schema_requirements = catalog.get_schema("sink", "dataverse").secret_requirements
        assert "alternate_key" not in {r.field for r in schema_requirements}


class TestGetSchema:
    """get_schema() returns full JSON schema for a plugin's config."""

    def test_plugin_description_is_dedented_for_cross_python_stability(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        monkeypatch.setattr(
            LLMTransform,
            "__doc__",
            "Summary.\n\n        Detail line.\n        Final line.",
        )
        manager = PluginManager()
        manager.register_builtin_plugins()

        info = CatalogServiceImpl(manager).get_schema("transform", "llm")

        assert info.description == "Summary.\n\nDetail line.\nFinal line."

    def test_csv_source_schema(self, catalog: CatalogServiceImpl) -> None:
        info = catalog.get_schema("source", "csv")
        assert isinstance(info, PluginSchemaInfo)
        assert info.name == "csv"
        assert info.plugin_type == "source"
        assert info.description
        assert isinstance(info.json_schema, dict)
        assert "properties" in info.json_schema
        assert info.json_schema["type"] == "object"

    def test_csv_source_schema_matches_model_json_schema(self, catalog: CatalogServiceImpl) -> None:
        """AC2: json_schema output matches model_json_schema() directly."""
        from elspeth.plugins.sources.csv_source import CSVSourceConfig

        info = catalog.get_schema("source", "csv")
        assert info.json_schema == CSVSourceConfig.model_json_schema()

    def test_text_source_schema_matches_model_json_schema(self, catalog: CatalogServiceImpl) -> None:
        from elspeth.plugins.sources.text_source import TextSourceConfig

        info = catalog.get_schema("source", "text")
        assert info.json_schema == TextSourceConfig.model_json_schema()

    def test_passthrough_transform_schema(self, catalog: CatalogServiceImpl) -> None:
        info = catalog.get_schema("transform", "passthrough")
        assert info.name == "passthrough"
        assert info.plugin_type == "transform"
        assert isinstance(info.json_schema, dict)

    def test_batch_aware_transform_schema_hides_required_input_fields(self, catalog: CatalogServiceImpl) -> None:
        """Full schema must not offer fields the batch-aware runtime rejects."""
        info = catalog.get_schema("transform", "batch_stats")

        assert "required_input_fields" not in info.json_schema["properties"]

    def test_batch_stats_group_by_schema_describes_per_group_rollups(self, catalog: CatalogServiceImpl) -> None:
        """Composer-visible schema must describe group_by as a rollup partition."""
        info = catalog.get_schema("transform", "batch_stats")

        description = info.json_schema["properties"]["group_by"]["description"]
        assert "one aggregate row per distinct value" in description

    def test_csv_sink_schema(self, catalog: CatalogServiceImpl) -> None:
        info = catalog.get_schema("sink", "csv")
        assert info.name == "csv"
        assert info.plugin_type == "sink"
        assert isinstance(info.json_schema, dict)

    def test_text_sink_schema_matches_model_json_schema(self, catalog: CatalogServiceImpl) -> None:
        from elspeth.plugins.sinks.text_sink import TextSinkConfig

        info = catalog.get_schema("sink", "text")
        assert info.name == "text"
        assert info.plugin_type == "sink"
        assert info.json_schema == TextSinkConfig.model_json_schema()
        assert {field["name"] for field in info.knob_schema["fields"]} >= {
            "path",
            "schema",
            "field",
            "encoding",
            "mode",
            "collision_policy",
        }

    def test_null_source_returns_empty_schema(self, catalog: CatalogServiceImpl) -> None:
        info = catalog.get_schema("source", "null")
        assert info.name == "null"
        assert info.json_schema == {}

    def test_llm_transform_emits_discriminated_schema(self, catalog: CatalogServiceImpl) -> None:
        """Regression: bug elspeth-dcf12c061b.

        The LLM transform dispatches config on ``provider`` at runtime. The
        catalog must publish a Pydantic discriminated union with $defs per
        provider — not just the thin base LLMConfig whose required set is
        missing the Azure (deployment_name/endpoint/api_key), OpenRouter
        (model/api_key), and keyless Bedrock (model/region_name) fields.

        Skipped when the ``[llm]`` extra is not installed: ``PluginManager``
        discovery silently omits plugins whose module-level imports fail
        (see ``discover_plugins_in_directory``), so the ``llm`` transform
        will not be registered on a bare dev install. The test speaks to the
        discriminated-union contract, not to plugin availability, so gating
        on the extra is the correct scoping.
        """
        pytest.importorskip(
            "litellm",
            reason="LLM transform requires the [llm] extra; catalog discovery skips it otherwise.",
        )
        info = catalog.get_schema("transform", "llm")
        schema = info.json_schema
        assert "oneOf" in schema
        assert len(schema["oneOf"]) == 4
        assert schema["discriminator"]["propertyName"] == "provider"
        assert set(schema["discriminator"]["mapping"].keys()) == {"azure", "openrouter", "bedrock", "gateway"}
        defs = schema["$defs"]
        assert "AzureOpenAIConfig" in defs
        assert "OpenRouterConfig" in defs
        assert "BedrockConfig" in defs
        assert "GatewayConfig" in defs
        assert set(defs["AzureOpenAIConfig"]["required"]) >= {
            "deployment_name",
            "endpoint",
            "api_key",
        }
        assert set(defs["OpenRouterConfig"]["required"]) >= {"model", "api_key"}
        assert set(defs["BedrockConfig"]["required"]) >= {"model", "provider"}
        assert set(defs["GatewayConfig"]["required"]) >= {"model", "endpoint", "api_key"}
        for variant in ("AzureOpenAIConfig", "OpenRouterConfig", "BedrockConfig", "GatewayConfig"):
            assert "prompt_template" not in defs[variant]["required"]
        assert "region_name" in defs["BedrockConfig"]["properties"]
        # Bedrock credentials are optional alternatives to the default chain.
        bedrock_credentials = {"api_key", "aws_access_key_id", "aws_secret_access_key", "aws_session_token"}
        assert bedrock_credentials <= set(defs["BedrockConfig"]["properties"])
        assert bedrock_credentials.isdisjoint(defs["BedrockConfig"]["required"])

    def test_llm_source_emits_source_discriminated_schema(self, llm_source_catalog: CatalogServiceImpl) -> None:
        info = llm_source_catalog.get_schema("source", "llm")
        schema = info.json_schema

        assert schema["discriminator"]["propertyName"] == "provider"
        assert set(schema["discriminator"]["mapping"]) == {"azure", "openrouter", "bedrock", "gateway"}
        assert set(schema["$defs"]) >= {
            "AzureOpenAILLMSourceConfig",
            "OpenRouterLLMSourceConfig",
            "BedrockLLMSourceConfig",
            "GatewayLLMSourceConfig",
        }
        for definition_name in schema["discriminator"]["mapping"].values():
            definition = schema["$defs"][definition_name.removeprefix("#/$defs/")]
            assert {"provider", "schema", "prompt_template", "on_validation_failure"} <= set(definition["required"])

        knobs = {field["name"] for field in info.knob_schema["fields"]}
        assert {"prompt_template", "response_field", "on_validation_failure", "lookup"} <= knobs
        assert not knobs & {"queries", "required_input_fields", "interpretation_requirements"}

    def test_llm_transform_schema_defs_expose_typed_query_structure(self, catalog: CatalogServiceImpl) -> None:
        """Ruling B(1): json_schema $defs advertise the typed structured-query contract.

        Once ``LLMConfig.queries`` is a typed ``QueryDefinition`` union, the
        discriminated-union schema emits ``$defs`` for the query and output-field
        models automatically. Discovery must expose query ``name``,
        ``input_fields``, ``template``, ``response_format``, and ``output_fields``,
        plus the output field ``suffix`` and ``type`` — not an opaque object.
        """
        pytest.importorskip(
            "litellm",
            reason="LLM transform requires the [llm] extra; catalog discovery skips it otherwise.",
        )
        info = catalog.get_schema("transform", "llm")
        defs = info.json_schema["$defs"]
        assert "QueryDefinition" in defs
        assert "OutputFieldConfig" in defs
        query_props = defs["QueryDefinition"]["properties"]
        assert {"name", "input_fields", "template", "response_format", "output_fields"} <= set(query_props)
        output_field_props = defs["OutputFieldConfig"]["properties"]
        assert {"suffix", "type"} <= set(output_field_props)
        # response_format is a real enum, not an opaque json value.
        assert defs["ResponseFormat"]["enum"] == ["standard", "structured"]

    def test_llm_transform_knob_schema_exposes_typed_query_structure(self, catalog: CatalogServiceImpl) -> None:
        """Ruling B(2): the lowered knob_schema exposes the nested query structure.

        A generic ``json-value`` (or ``additionalProperties: true`` object) does
        NOT satisfy the gate: the ``queries`` knob must carry a nested
        ``item_schema`` whose fields advertise ``name``, ``input_fields``,
        ``template``, ``response_format``, and ``output_fields`` — and the
        ``output_fields`` knob must itself nest an ``item_schema`` exposing
        ``suffix`` and ``type``.
        """
        pytest.importorskip(
            "litellm",
            reason="LLM transform requires the [llm] extra; catalog discovery skips it otherwise.",
        )
        info = catalog.get_schema("transform", "llm")
        queries_knobs = [f for f in info.knob_schema["fields"] if f["name"] == "queries"]
        assert queries_knobs, "queries knob missing from lowered LLM schema"
        for queries in queries_knobs:
            assert queries["kind"] != "json-value", "queries must not fall through to a generic json-value"
            assert "item_schema" in queries, "queries knob must expose the nested query structure"
            nested = {field["name"]: field for field in queries["item_schema"]["fields"]}
            assert {"name", "input_fields", "template", "response_format", "output_fields"} <= set(nested)
            # response_format exposes its real enum choice set.
            assert nested["response_format"]["kind"] == "enum"
            assert set(nested["response_format"]["enum"]) == {"standard", "structured"}
            # output_fields recurses to expose the typed field suffix/type.
            output_fields = nested["output_fields"]
            assert "item_schema" in output_fields
            output_nested = {field["name"]: field for field in output_fields["item_schema"]["fields"]}
            assert {"suffix", "type"} <= set(output_nested)
            assert output_nested["type"]["kind"] == "enum"
            # OutputFieldConfig inherits PluginConfig.schema_config (JSON-Schema
            # alias "schema"). It is meaningless for a single output-field
            # descriptor and is marked composer_hidden so the lowered nested
            # knob set must NOT expose a spurious editable "schema" knob.
            assert "schema" not in output_nested

    def test_llm_transform_summary_includes_provider_fields(self, catalog: CatalogServiceImpl) -> None:
        """Regression: bug elspeth-dcf12c061b.

        list_transforms()[llm].config_fields must surface provider-specific
        fields (deployment_name, endpoint, api_key, base_url, timeout_seconds,
        model, region_name) — not just the base LLMConfig fields.
        Required-in-all-variants is the honest summary rule: provider appears
        in every variant's required set, while api_key does not because
        Bedrock uses the AWS default credential chain. The prompt fallback is
        optional when every query defines its own template. Provider-specific required
        fields are marked required=False because they are conditional on the
        discriminator value, and the full schema encodes that conditionality.

        Gated on the ``[llm]`` extra for the same reason as the schema test
        above — without litellm installed, the LLM transform module fails
        to import and PluginManager skips it.
        """
        pytest.importorskip(
            "litellm",
            reason="LLM transform requires the [llm] extra; catalog discovery skips it otherwise.",
        )
        transforms = catalog.list_transforms()
        llm = next(t for t in transforms if t.name == "llm")
        field_names = {f.name for f in llm.config_fields}
        assert field_names >= {
            "provider",
            "prompt_template",
            "api_key",
            "deployment_name",
            "endpoint",
            "model",
            "base_url",
            "timeout_seconds",
            "region_name",
        }
        required = {f.name for f in llm.config_fields if f.required}
        # Fields that are required in EVERY provider variant — honest intersection.
        assert "api_key" not in required
        assert "prompt_template" not in required
        # Fields required only for some providers must not claim universal requiredness.
        assert "deployment_name" not in required
        assert "endpoint" not in required
        assert "model" not in required

    def test_unknown_type_raises_value_error(self, catalog: CatalogServiceImpl) -> None:
        with pytest.raises(ValueError, match="Unknown plugin type"):
            catalog.get_schema("widgets", "csv")

    def test_unknown_name_raises_value_error(self, catalog: CatalogServiceImpl) -> None:
        with pytest.raises(ValueError, match="Unknown source plugin"):
            catalog.get_schema("source", "nonexistent_plugin_xyz")

    def test_unknown_name_includes_available(self, catalog: CatalogServiceImpl) -> None:
        with pytest.raises(ValueError, match="Available:"):
            catalog.get_schema("source", "nonexistent_plugin_xyz")


class TestTransformConfigVisibility:
    """Regression: transforms with config models must expose config fields.

    Prior bug: _resolve_config_model() caught UnknownPluginTypeError and
    returned None, silently downgrading transforms like type_coerce and
    value_transform to "no config" in the catalog.
    """

    def test_type_coerce_has_config_fields(self, catalog: CatalogServiceImpl) -> None:
        transforms = catalog.list_transforms()
        entry = next((t for t in transforms if t.name == "type_coerce"), None)
        assert entry is not None, "type_coerce not found in registered transforms"
        assert len(entry.config_fields) > 0

    def test_value_transform_has_config_fields(self, catalog: CatalogServiceImpl) -> None:
        transforms = catalog.list_transforms()
        entry = next((t for t in transforms if t.name == "value_transform"), None)
        assert entry is not None, "value_transform not found in registered transforms"
        assert len(entry.config_fields) > 0

    def test_type_coerce_schema_has_properties(self, catalog: CatalogServiceImpl) -> None:
        info = catalog.get_schema("transform", "type_coerce")
        assert "properties" in info.json_schema

    def test_value_transform_schema_has_properties(self, catalog: CatalogServiceImpl) -> None:
        info = catalog.get_schema("transform", "value_transform")
        assert "properties" in info.json_schema


class TestGetConfigSchemaDefault:
    """Single-model plugins inherit the default get_config_schema().

    Pins the default implementation so that single-model plugins continue
    to return exactly ``config_model.model_json_schema()`` — not some
    subset or wrapper — and NullSource (no config_model) returns ``{}``.

    The default is duplicated on BaseSource, BaseTransform, and BaseSink
    (three near-identical copies). Each copy is regression-pinned
    independently here so silent drift in any one of them fails the suite
    instead of hiding until a plugin of that kind is catalog-inspected.
    """

    def test_default_matches_model_json_schema_for_csv_source(self, catalog: CatalogServiceImpl) -> None:
        from elspeth.plugins.sources.csv_source import CSVSource, CSVSourceConfig

        assert CSVSource.get_config_schema() == CSVSourceConfig.model_json_schema()
        info = catalog.get_schema("source", "csv")
        assert info.json_schema == CSVSourceConfig.model_json_schema()

    def test_default_matches_model_json_schema_for_passthrough_transform(self, catalog: CatalogServiceImpl) -> None:
        """BaseTransform's default must return exactly the Pydantic schema."""
        from elspeth.plugins.transforms.passthrough import PassThrough, PassThroughConfig

        assert PassThrough.get_config_schema() == PassThroughConfig.model_json_schema()
        info = catalog.get_schema("transform", "passthrough")
        assert info.json_schema == PassThroughConfig.model_json_schema()

    def test_default_matches_model_json_schema_for_csv_sink(self, catalog: CatalogServiceImpl) -> None:
        """BaseSink's default must return exactly the Pydantic schema."""
        from elspeth.plugins.sinks.csv_sink import CSVSink, CSVSinkConfig

        assert CSVSink.get_config_schema() == CSVSinkConfig.model_json_schema()
        info = catalog.get_schema("sink", "csv")
        assert info.json_schema == CSVSinkConfig.model_json_schema()

    def test_null_source_returns_empty_schema_default(self, catalog: CatalogServiceImpl) -> None:
        """Plugins without a config model return ``{}`` — not an error."""
        info = catalog.get_schema("source", "null")
        assert info.json_schema == {}


class TestFieldsFromDiscriminatedMalformed:
    """Exercise the boundary branches allowlisted in enforce_tier_model/web.yaml.

    Each branch corresponds to one allowlist entry whose ``safety`` field
    asserts a specific behavior when the incoming JSON schema is structurally
    unusual. These tests pin those behaviors so the allowlist rationale and
    the code stay in lockstep — a future refactor that silently changes
    "returns empty field list" into "raises KeyError" fails here, not in
    production.
    """

    @staticmethod
    def _service() -> CatalogServiceImpl:
        """Build a CatalogServiceImpl with builtins for driving internals."""
        pm = PluginManager()
        pm.register_builtin_plugins()
        return CatalogServiceImpl(pm)

    def test_oneof_entry_without_ref_is_skipped(self) -> None:
        """Inline-schema oneOf entries (no ``$ref``) are skipped, not crashed on.

        JSON Schema permits oneOf entries to be either ``{"$ref": ...}`` or
        an inline object schema. Pydantic's discriminated-union emission uses
        ``$ref``, but a mixed shape from a custom override must degrade
        gracefully to "contribute no fields."
        """
        svc = self._service()
        schema = {
            "oneOf": [
                {"type": "object", "properties": {"inline_field": {"type": "string"}}},
                {"$ref": "#/$defs/RealVariant"},
            ],
            "$defs": {
                "RealVariant": {
                    "properties": {"real_field": {"type": "string"}},
                    "required": ["real_field"],
                }
            },
        }
        fields = svc._fields_from_discriminated(schema)
        assert [f.name for f in fields] == ["real_field"]

    def test_non_defs_ref_prefix_is_skipped(self) -> None:
        """``$ref`` that does not point into local ``$defs`` is skipped.

        e.g. ``#/components/schemas/X`` — a remote OpenAPI shape, not the
        local-$defs shape Pydantic emits. Skipped rather than raising so the
        flattener stays robust to schemas we don't fully own.
        """
        svc = self._service()
        schema = {
            "oneOf": [
                {"$ref": "#/components/schemas/External"},
                {"$ref": "#/$defs/Local"},
            ],
            "$defs": {
                "Local": {
                    "properties": {"local_field": {"type": "string"}},
                    "required": ["local_field"],
                }
            },
        }
        fields = svc._fields_from_discriminated(schema)
        assert [f.name for f in fields] == ["local_field"]

    def test_variant_without_properties_contributes_no_fields(self) -> None:
        """A variant declaring no ``properties`` contributes zero fields.

        Valid JSON Schema ("empty config is allowed") — not an error.
        """
        svc = self._service()
        schema = {
            "oneOf": [
                {"$ref": "#/$defs/Empty"},
                {"$ref": "#/$defs/WithField"},
            ],
            "$defs": {
                "Empty": {},  # no properties, no required
                "WithField": {
                    "properties": {"only_field": {"type": "string"}},
                    "required": ["only_field"],
                },
            },
        }
        fields = svc._fields_from_discriminated(schema)
        assert [f.name for f in fields] == ["only_field"]
        # Field appears in only one variant => not universally required.
        assert fields[0].required is False

    def test_variant_without_required_marks_field_not_required(self) -> None:
        """Universal requiredness requires presence in EVERY variant.

        A field present in two variants but required-listed in only one must
        come back ``required=False`` — the intersection rule for honest
        summary reporting.
        """
        svc = self._service()
        schema = {
            "oneOf": [
                {"$ref": "#/$defs/A"},
                {"$ref": "#/$defs/B"},
            ],
            "$defs": {
                "A": {
                    "properties": {"shared": {"type": "string"}},
                    "required": ["shared"],
                },
                "B": {
                    "properties": {"shared": {"type": "string"}},
                    # no "required" key at all
                },
            },
        }
        fields = svc._fields_from_discriminated(schema)
        shared = next(f for f in fields if f.name == "shared")
        assert shared.required is False

    def test_dangling_ref_raises(self) -> None:
        """Dangling ``$ref`` surfaces as KeyError — treated as a Pydantic bug.

        If Pydantic emits a ``$ref`` into ``$defs`` but the corresponding
        entry is missing, silently returning an empty summary would hide
        the schema-generation bug. Surfacing KeyError makes it an auditable
        failure rather than invisible data loss.
        """
        svc = self._service()
        schema = {
            "oneOf": [{"$ref": "#/$defs/Missing"}],
            "$defs": {},
        }
        with pytest.raises(KeyError):
            svc._fields_from_discriminated(schema)


class TestDiscriminatedFieldOrdering:
    """Field insertion order across discriminated-union variants is preserved.

    The flattener walks variants in ``oneOf`` order and appends each
    field name the first time it is seen. This test pins that invariant so
    a refactor replacing the ordered-dedup with ``set(...)`` (which would
    lose ordering) fails loudly.
    """

    def test_llm_fields_ordered_common_then_azure_then_openrouter_then_bedrock(self, catalog: CatalogServiceImpl) -> None:
        pytest.importorskip(
            "litellm",
            reason="LLM transform requires the [llm] extra; catalog discovery skips it otherwise.",
        )
        transforms = catalog.list_transforms()
        llm = next(t for t in transforms if t.name == "llm")
        field_order = [f.name for f in llm.config_fields]
        # Common fields precede provider-only fields; provider-only fields
        # preserve the registry order Azure, OpenRouter, then Bedrock.
        assert field_order.index("provider") < field_order.index("deployment_name")
        assert field_order.index("provider") < field_order.index("base_url")
        assert field_order.index("provider") < field_order.index("region_name")
        # Azure-specific fields must come before OpenRouter-only fields
        # because Azure is registered first in _PROVIDERS.
        assert field_order.index("deployment_name") < field_order.index("base_url")
        assert field_order.index("endpoint") < field_order.index("base_url")
        assert field_order.index("base_url") < field_order.index("region_name")


class TestOneOfRoutingPredicate:
    """``_extract_config_fields`` routes on BOTH ``oneOf`` and ``$defs``.

    The routing predicate requires both keys before delegating to
    ``_fields_from_discriminated``. A schema with just ``oneOf`` (and no
    ``$defs``) falls through to the flat-schema path rather than crashing.
    """

    @staticmethod
    def _service() -> CatalogServiceImpl:
        pm = PluginManager()
        pm.register_builtin_plugins()
        return CatalogServiceImpl(pm)

    def test_oneof_without_defs_treated_as_flat(self) -> None:
        svc = self._service()
        # No ``$defs`` => flat-schema path; returns whatever ``properties`` holds.
        schema = {
            "oneOf": [{"type": "object"}],
            "properties": {"top_field": {"type": "string"}},
            "required": ["top_field"],
        }
        fields = svc._extract_config_fields(schema)
        assert [f.name for f in fields] == ["top_field"]
        assert fields[0].required is True


class TestSummaryCache:
    """Listing reuses the summaries built at construction.

    ``build_plugin_snapshot`` lists every kind on every composer request, so
    a listing that regenerates plugin JSON schemas costs a full pydantic
    ``model_json_schema`` pass per plugin per request.
    """

    @staticmethod
    def _counting_catalog(monkeypatch: pytest.MonkeyPatch) -> tuple[CatalogServiceImpl, Counter[str], int]:
        """Build a catalog whose every registered plugin counts its schema calls.

        Each registered class gets its own patched classmethod, so a subclass
        registered alongside its parent is counted under its own name.
        """
        manager = PluginManager()
        manager.register_builtin_plugins()
        calls: Counter[str] = Counter()
        classes = [*manager.get_sources(), *manager.get_transforms(), *manager.get_sinks()]
        for plugin_cls in classes:
            original = plugin_cls.get_config_schema
            key = f"{plugin_cls.__module__}.{plugin_cls.__qualname__}"

            def counting(cls: type, _original: Callable[[], dict[str, Any]] = original, _key: str = key) -> dict[str, Any]:
                calls[_key] += 1
                return _original()

            monkeypatch.setattr(plugin_cls, "get_config_schema", classmethod(counting))
        return CatalogServiceImpl(manager), calls, len(classes)

    def test_construction_generates_each_schema_exactly_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Negative control for the listing test below: the counter does see
        # schema generation, once per registered plugin, during construction.
        _, calls, plugin_count = self._counting_catalog(monkeypatch)

        assert plugin_count == 60
        assert len(calls) == plugin_count
        assert set(calls.values()) == {1}

    def test_repeated_listing_generates_no_schemas(self, monkeypatch: pytest.MonkeyPatch) -> None:
        catalog, calls, plugin_count = self._counting_catalog(monkeypatch)
        after_construction = calls.copy()
        assert sum(after_construction.values()) == plugin_count

        for _ in range(3):
            catalog.list_sources()
            catalog.list_transforms()
            catalog.list_sinks()

        assert calls == after_construction

    def test_counter_detects_schema_regeneration(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Instrument control: the per-call path the listing used to take
        # registers on the counter, so the zero above is not a blind spot.
        from elspeth.plugins.sources.csv_source import CSVSource

        catalog, calls, _ = self._counting_catalog(monkeypatch)
        before = sum(calls.values())

        catalog._catalog_schema(CSVSource, "source")

        assert sum(calls.values()) == before + 1

    def test_listing_returns_fresh_list_with_equal_content(self, catalog: CatalogServiceImpl) -> None:
        for list_kind in (catalog.list_sources, catalog.list_transforms, catalog.list_sinks):
            first = list_kind()
            second = list_kind()
            assert first is not second
            assert first == second
            first.clear()
            assert list_kind() == second

    def test_summaries_match_freshly_generated_schemas(self, catalog: CatalogServiceImpl) -> None:
        # The cached summary must equal one rebuilt from a freshly generated
        # schema, so caching cannot drift from what the plugin would emit now.
        for kind, summaries, classes in (
            ("source", catalog.list_sources(), catalog._source_classes),
            ("transform", catalog.list_transforms(), catalog._transform_classes),
            ("sink", catalog.list_sinks(), catalog._sink_classes),
        ):
            by_name = {summary.name: summary for summary in summaries}
            for plugin_cls in classes:
                fresh_schema = catalog._catalog_schema(plugin_cls, kind)
                assert fresh_schema == catalog.get_schema(kind, plugin_cls.name).json_schema
                fresh_fields = catalog._extract_config_fields(fresh_schema)
                assert by_name[plugin_cls.name].config_fields == fresh_fields
