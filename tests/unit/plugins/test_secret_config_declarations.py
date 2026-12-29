"""Every registered plugin classifies its credential-bearing config paths."""

from __future__ import annotations

from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.secret_declarations import declared_plugin_secret_config_paths

PluginId = tuple[str, str]
SecretPath = tuple[str, ...]

EXPECTED_PLUGIN_IDS: frozenset[PluginId] = frozenset(
    {
        ("sink", "aws_s3"),
        ("sink", "azure_blob"),
        ("sink", "csv"),
        ("sink", "database"),
        ("sink", "dataverse"),
        ("sink", "document"),
        ("sink", "json"),
        ("sink", "power_automate"),
        ("sink", "text"),
        ("source", "aws_s3"),
        ("source", "azure_blob"),
        ("source", "blob_rows"),
        ("source", "csv"),
        ("source", "dataverse"),
        ("source", "json"),
        ("source", "llm"),
        ("source", "null"),
        ("source", "power_automate"),
        ("source", "text"),
        ("transform", "aws_bedrock_content_safety"),
        ("transform", "aws_bedrock_prompt_shield"),
        ("transform", "aws_textract_document_analysis"),
        ("transform", "aws_textract_inline_analysis"),
        ("transform", "azure_ai_search"),
        ("transform", "azure_content_safety"),
        ("transform", "azure_content_understanding"),
        ("transform", "azure_document_intelligence"),
        ("transform", "azure_prompt_shield"),
        ("transform", "batch_classifier_metrics"),
        ("transform", "batch_data_quality_report"),
        ("transform", "batch_distribution_profile"),
        ("transform", "batch_drift_compare"),
        ("transform", "batch_duplicate_annotator"),
        ("transform", "batch_effect_size"),
        ("transform", "batch_experiment_compare"),
        ("transform", "batch_outlier_annotator"),
        ("transform", "batch_paired_preference"),
        ("transform", "batch_rank"),
        ("transform", "batch_replicate"),
        ("transform", "batch_stats"),
        ("transform", "batch_threshold_summary"),
        ("transform", "batch_top_k"),
        ("transform", "blob_csv_expand"),
        ("transform", "blob_fetch"),
        ("transform", "blob_json_expand"),
        ("transform", "blob_text_expand"),
        ("transform", "field_mapper"),
        ("transform", "file_inject"),
        ("transform", "json_explode"),
        ("transform", "keyword_filter"),
        ("transform", "line_explode"),
        ("transform", "llm"),
        ("transform", "passthrough"),
        ("transform", "pdf_rasterize"),
        ("transform", "reference_join"),
        ("transform", "report_assemble"),
        ("transform", "truncate"),
        ("transform", "type_coerce"),
        ("transform", "value_transform"),
        ("transform", "web_scrape"),
    }
)

EXPECTED_SECRET_PATHS: dict[PluginId, frozenset[SecretPath]] = {
    ("sink", "azure_blob"): frozenset({("connection_string",), ("sas_token",), ("client_secret",)}),
    ("sink", "database"): frozenset({("url",)}),
    ("sink", "dataverse"): frozenset({("auth", "client_secret")}),
    ("sink", "power_automate"): frozenset({("auth", "trigger_url_secret"), ("auth", "client_secret")}),
    ("source", "azure_blob"): frozenset({("connection_string",), ("sas_token",), ("client_secret",)}),
    ("source", "dataverse"): frozenset({("auth", "client_secret")}),
    ("source", "llm"): frozenset(
        {
            ("api_key",),
            ("aws_access_key_id",),
            ("aws_secret_access_key",),
            ("aws_session_token",),
            ("tracing", "connection_string"),
            ("tracing", "public_key"),
            ("tracing", "secret_key"),
        }
    ),
    ("source", "power_automate"): frozenset({("auth", "trigger_url_secret"), ("auth", "client_secret")}),
    ("transform", "aws_textract_document_analysis"): frozenset(
        {("aws_access_key_id",), ("aws_secret_access_key",), ("aws_session_token",)}
    ),
    ("transform", "aws_textract_inline_analysis"): frozenset({("aws_access_key_id",), ("aws_secret_access_key",), ("aws_session_token",)}),
    ("transform", "azure_ai_search"): frozenset({("api_key",)}),
    ("transform", "azure_content_safety"): frozenset({("api_key",)}),
    ("transform", "azure_content_understanding"): frozenset({("api_key",)}),
    ("transform", "azure_document_intelligence"): frozenset({("api_key",)}),
    ("transform", "azure_prompt_shield"): frozenset({("api_key",)}),
    ("transform", "llm"): frozenset(
        {
            ("api_key",),
            ("aws_access_key_id",),
            ("aws_secret_access_key",),
            ("aws_session_token",),
            ("tracing", "connection_string"),
            ("tracing", "public_key"),
            ("tracing", "secret_key"),
        }
    ),
    ("transform", "web_scrape"): frozenset({("auth", "credential")}),
}


def test_registered_plugins_have_exact_reviewed_secret_path_declarations() -> None:
    manager = get_shared_plugin_manager()
    groups = (
        ("source", manager.get_sources()),
        ("transform", manager.get_transforms()),
        ("sink", manager.get_sinks()),
    )
    registered = {(kind, plugin.name): plugin for kind, plugins in groups for plugin in plugins}

    assert frozenset(registered) == EXPECTED_PLUGIN_IDS
    for plugin_id, plugin in registered.items():
        assert "secret_config_paths" not in vars(plugin), plugin_id
        declared = declared_plugin_secret_config_paths(plugin)
        assert declared == EXPECTED_SECRET_PATHS.get(plugin_id, frozenset()), plugin_id
        model = plugin.get_config_model()
        if model is not None:
            config_fields = set(model.model_fields)
            schema = plugin.get_config_schema()
            for definition in schema.get("$defs", {}).values():
                config_fields.update(definition.get("properties", {}))
            assert all(path and path[0] in config_fields for path in declared), plugin_id


def test_web_discovery_requirements_are_backed_by_shared_secret_declarations() -> None:
    manager = get_shared_plugin_manager()
    plugins = (*manager.get_sources(), *manager.get_transforms(), *manager.get_sinks())

    for plugin in plugins:
        top_level_secret_fields = {path[0] for path in declared_plugin_secret_config_paths(plugin) if len(path) == 1}
        assert set(plugin.discovery_secret_requirements) <= top_level_secret_fields, plugin.name
