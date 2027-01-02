"""Complete values at settings, row and inspection boundaries."""

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.core.config import RateLimitSettings, load_bounded_pipeline_yaml
from elspeth.core.rate_limit.limiter import RateLimiter
from elspeth.core.rate_limit.registry import RateLimitRegistry
from elspeth.plugins.infrastructure.clients.dataverse import validate_additional_domain
from elspeth.plugins.infrastructure.clients.retrieval.azure_search import AzureSearchProviderConfig
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sinks.dataverse import DataverseSink, _RowRefusedError
from elspeth.plugins.transforms.azure.content_understanding import AzureContentUnderstanding, AzureContentUnderstandingConfig
from elspeth.plugins.transforms.azure.document_intelligence import AzureDocumentIntelligence, AzureDocumentIntelligenceConfig
from elspeth.web.composer.source_inspection import facts_to_dict, inspect_blob_content
from elspeth.web.sessions.titles import is_default_session_title, mint_default_session_title
from tests.fixtures.deployment_options import AZURE_SEARCH_OPTIONS, DATAVERSE_OPTIONS


def test_field_spec_preserves_padding_and_yaml_block_scalars() -> None:
    spec = "score: float?"
    field = FieldDefinition.parse(spec)
    assert FieldDefinition.parse(f"  {spec}\t\u00a0") == field
    raw = load_bounded_pipeline_yaml("mode: fixed\nfields:\n  - |\n    score: float?\n")
    assert raw["fields"] == [spec + "\n"]
    assert SchemaConfig.from_dict(raw).fields == (field,)
    with pytest.raises(ValueError):
        FieldDefinition.parse(spec + "\nextra")


def test_direct_limiter_requires_a_complete_name() -> None:
    with RateLimiter("Search_1", 1) as limiter:
        assert limiter.name == "Search_1"
    with pytest.raises(ValueError, match="Invalid rate limiter name"), RateLimiter("Search_1\n", 1):
        pass


def test_registry_rewrites_only_the_invalid_service_name(tmp_path: Path) -> None:
    settings = RateLimitSettings(enabled=True, persistence_path="limits.db", default_requests_per_minute=1)
    with closing(RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings, state_dir=tmp_path))) as registry:
        plain = registry.get_limiter("Search_1")
        rewritten = registry.get_limiter("Search_1\n")
        assert isinstance(plain, RateLimiter) and plain.name == "Search_1"
        assert isinstance(rewritten, RateLimiter) and rewritten.name.startswith("elspeth_rl_invalid_")
        assert registry.get_limiter("Search_1\n") is rewritten


def test_additional_dataverse_domain_requires_a_complete_hostname() -> None:
    domain = "*.crm15.dynamics.com"
    validate_additional_domain(domain)
    with pytest.raises(ValueError):
        validate_additional_domain(domain + "\n")


def test_dataverse_lookup_requires_a_complete_reference() -> None:
    config = {
        **DATAVERSE_OPTIONS,
        "auth": {"method": "managed_identity"},
        "entity": "contacts",
        "alternate_key": "emailaddress1",
        "field_mapping": {"email": "emailaddress1", "account": "parentcustomerid"},
        "lookups": {"account": {"target_entity": "accounts", "target_field": "parentcustomerid"}},
        "schema": {"mode": "observed"},
    }
    with closing(DataverseSink(config)) as sink:
        row = {"email": "user@example.org", "account": "acct-123"}
        assert sink._map_row(row)["parentcustomerid@odata.bind"] == "/accounts(acct-123)"
        with pytest.raises(_RowRefusedError):
            sink._map_row({**row, "account": "acct-123\n"})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("content_field", "body"),
        ("select", "extra"),
        ("index", "index-1"),
        ("api_version", "2024-07-01-preview"),
    ],
)
def test_azure_search_option_requires_a_complete_value(field: str, value: str) -> None:
    def parse(candidate: str) -> AzureSearchProviderConfig:
        option = ("id", "content", candidate) if field == "select" else candidate
        return AzureSearchProviderConfig.model_validate(
            {**AZURE_SEARCH_OPTIONS, "index": "docs", "use_managed_identity": True, field: option}
        )

    parse(value)
    with pytest.raises(ValidationError) as exc:
        parse(value + "\n")
    assert [error["loc"] for error in exc.value.errors()] == [(field,)]


def _assert_plugin_error_field(error: PluginConfigError, field: str) -> None:
    cause = error.__cause__
    assert isinstance(cause, ValidationError)
    assert [detail["loc"] for detail in cause.errors()] == [(field,)]


@pytest.mark.parametrize(
    ("option", "value"),
    [("analyzer_id", "prebuilt-invoice"), ("content_range", "1-3,5,9-"), ("mime_type", "application/pdf")],
)
def test_content_understanding_requires_a_complete_value(option: str, value: str) -> None:
    base = AzureContentUnderstanding.probe_config()
    AzureContentUnderstandingConfig.from_dict({**base, option: value})
    with pytest.raises(PluginConfigError) as exc:
        AzureContentUnderstandingConfig.from_dict({**base, option: value + "\n"})
    _assert_plugin_error_field(exc.value, option)


@pytest.mark.parametrize("invalid", [{"model\n": "deployment"}, {"model": "deployment\n"}], ids=["model", "deployment"])
def test_content_understanding_requires_both_deployment_names_to_be_complete(invalid: dict[str, str]) -> None:
    base = AzureContentUnderstanding.probe_config()
    AzureContentUnderstandingConfig.from_dict({**base, "model_deployments": {"model": "deployment"}})
    with pytest.raises(PluginConfigError) as exc:
        AzureContentUnderstandingConfig.from_dict({**base, "model_deployments": invalid})
    _assert_plugin_error_field(exc.value, "model_deployments")


@pytest.mark.parametrize(("option", "value"), [("model_id", "prebuilt-layout"), ("pages", "1-3, 5")])
def test_document_intelligence_requires_a_complete_value(option: str, value: str) -> None:
    base = AzureDocumentIntelligence.probe_config()
    AzureDocumentIntelligenceConfig.from_dict({**base, option: value})
    with pytest.raises(PluginConfigError) as exc:
        AzureDocumentIntelligenceConfig.from_dict({**base, option: value + "\n"})
    _assert_plugin_error_field(exc.value, option)


@pytest.mark.parametrize(("value", "kind"), [("42", "int"), ("3.5", "float"), ("2e5", "float")])
@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_csv_inspection_keeps_numeric_hints_and_advice_for_padded_cells(value: str, kind: str, ending: str) -> None:
    content = f'plain,padded,multiline\n{value}," {value} ","{value}{ending}"\n'.encode()
    padded = f'plain,padded,multiline\n{value}," {value} ","{value}{" " * len(ending)}"\n'.encode()
    facts = inspect_blob_content(content=content, filename="numbers.csv", mime_type="text/csv")
    control = inspect_blob_content(content=padded, filename="numbers.csv", mime_type="text/csv")
    assert facts_to_dict(facts)["inferred_types"] == {"plain": kind, "padded": kind, "multiline": kind}
    assert facts_to_dict(facts) == facts_to_dict(control)


def test_only_the_complete_minted_title_is_a_default() -> None:
    title = mint_default_session_title(datetime(2027, 1, 2, tzinfo=UTC), ())
    assert is_default_session_title(title)
    assert not is_default_session_title(title + "\n")


def test_json_inspection_preserves_numeric_and_boolean_hints_across_padding() -> None:
    content = b'[{"count":"42\\n","rate":"2e5\\r\\n","number":42,"flag":"yes\\n"}]'
    facts = inspect_blob_content(content=content, filename="numbers.json", mime_type="application/json")
    control = inspect_blob_content(
        content=content.replace(b"\\n", b"\\t").replace(b"\\r", b"\\t"), filename="numbers.json", mime_type="application/json"
    )
    assert facts_to_dict(facts)["inferred_types"] == {"count": "int", "rate": "float", "number": "int", "flag": "bool"}
    assert facts_to_dict(facts) == facts_to_dict(control)


def test_pydantic_string_pattern_requires_a_complete_format() -> None:
    base = AzureDocumentIntelligence.probe_config()
    AzureDocumentIntelligenceConfig.from_dict({**base, "output_content_format": "markdown"})
    with pytest.raises(PluginConfigError) as exc:
        AzureDocumentIntelligenceConfig.from_dict({**base, "output_content_format": "markdown\n"})
    _assert_plugin_error_field(exc.value, "output_content_format")
