"""Token budgets must reject booleans before integer coercion."""

from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import ValidationError

from elspeth.contracts.hashing import CANONICAL_SAFE_INTEGER_MAX
from elspeth.core.llm_profiles import LLMProfileSettings
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.llm.config_validation import GATEWAY_MAX_TOKENS_LIMIT
from elspeth.plugins.sources.llm.config import GatewayLLMSourceConfig, LLMSourceConfig
from elspeth.plugins.transforms.llm.base import LLMConfig
from elspeth.plugins.transforms.llm.multi_query import QueryDefinition, resolve_queries
from elspeth.plugins.transforms.llm.providers.gateway import GatewayConfig


def _config_options(value: object, location: Literal["node", "mapping", "list"]) -> dict[str, Any]:
    options: dict[str, Any] = {
        "provider": "azure",
        "prompt_template": "Classify {{ row.text }}",
        "schema": {"mode": "observed"},
        "required_input_fields": ["text"],
    }
    if location == "node":
        options["max_tokens"] = value
    else:
        query = {"input_fields": {"text": "text"}, "max_tokens": value}
        options["queries"] = {"classify": query} if location == "mapping" else [{"name": "classify", **query}]
    return options


_GATEWAY = {"provider": "gateway", "endpoint": "https://gateway.example/v1", "model": "summariser", "api_key": "test-api-key"}


def test_operator_profile_rejects_true_as_a_token_budget() -> None:
    profile = {"provider": "openrouter", "model": "openai/gpt-4o", "credential_scope": "server", "credential_ref": "MODEL_KEY"}
    assert LLMProfileSettings.model_validate({**profile, "max_tokens": 1}).max_tokens == 1
    with pytest.raises(ValidationError, match="max_tokens"):
        LLMProfileSettings.model_validate({**profile, "max_tokens": True})


def test_gateway_query_schema_names_the_gateway_ceiling() -> None:
    description = GatewayConfig.model_json_schema()["$defs"]["QueryDefinition"]["properties"]["max_tokens"]["description"]
    assert "gateway" in description.lower() and "131072" in description


@pytest.mark.parametrize("location", ["mapping", "list"])
def test_gateway_query_obeys_node_ceiling(location: Literal["mapping", "list"]) -> None:
    config = GatewayConfig.from_dict({**_config_options(131072, location), **_GATEWAY})
    assert config.resolved_queries()[0].max_tokens == 131072
    with pytest.raises(PluginConfigError, match=r"classify.*max_tokens.*131072"):
        GatewayConfig.from_dict({**_config_options(131073, location), **_GATEWAY})


@pytest.mark.parametrize("source", [LLMSourceConfig, GatewayLLMSourceConfig])
def test_source_rejects_true_before_integer_coercion(source: type[LLMSourceConfig]) -> None:
    options = {"prompt_template": "Summarise", "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    provider = _GATEWAY if source is GatewayLLMSourceConfig else {"provider": "azure"}
    with pytest.raises(PluginConfigError, match="max_tokens must be an integer, not a boolean"):
        source.from_dict({**options, **provider, "max_tokens": True})


@pytest.mark.parametrize("location", ["mapping", "list"])
def test_query_budget_names_query_and_advertises_minimum(location: Literal["mapping", "list"]) -> None:
    with pytest.raises(PluginConfigError, match=r"classify.*max_tokens"):
        LLMConfig.from_dict(_config_options(0, location))
    choices = QueryDefinition.model_json_schema()["properties"]["max_tokens"]["anyOf"]
    assert next(item for item in choices if item["type"] == "integer")["exclusiveMinimum"] == 0


def test_configuration_reference_gives_node_and_query_token_limits() -> None:
    reference = Path("docs/reference/configuration.md").read_text(encoding="utf-8")
    rows = [line for line in reference.splitlines() if line.startswith("| `max_tokens` |")]
    assert len(rows) == 2
    for row in rows:
        assert str(CANONICAL_SAFE_INTEGER_MAX) in row
        assert "gateway" in row and str(GATEWAY_MAX_TOKENS_LIMIT) in row


@pytest.mark.parametrize("value", [True, False])
def test_query_definition_rejects_boolean_budget(value: bool) -> None:
    with pytest.raises(ValidationError, match="max_tokens must be an integer, not a boolean") as exc_info:
        QueryDefinition(input_fields={"text": "text"}, max_tokens=value)
    assert exc_info.value.errors()[0]["loc"] == ("max_tokens",)


@pytest.mark.parametrize("location", ["node", "mapping", "list"])
@pytest.mark.parametrize("value", [True, False])
def test_config_rejects_boolean_budget(value: bool, location: Literal["node", "mapping", "list"]) -> None:
    with pytest.raises(ValidationError, match="max_tokens must be an integer, not a boolean") as exc_info:
        LLMConfig.model_validate(_config_options(value, location))
    assert any(error["loc"][-1] == "max_tokens" and error["input"] is value for error in exc_info.value.errors())


@pytest.mark.parametrize("location", ["node", "mapping", "list"])
@pytest.mark.parametrize("value", [True, False])
def test_from_dict_reports_boolean_budget_as_config_error(value: bool, location: Literal["node", "mapping", "list"]) -> None:
    with pytest.raises(PluginConfigError, match="max_tokens must be an integer, not a boolean"):
        LLMConfig.from_dict(_config_options(value, location), plugin_name="llm")


@pytest.mark.parametrize("location", ["node", "mapping", "list"])
@pytest.mark.parametrize("value", [None, 1, 256, "256"])
def test_config_preserves_supported_budgets(value: object, location: Literal["node", "mapping", "list"]) -> None:
    config = LLMConfig.from_dict(_config_options(value, location), plugin_name="llm")
    if location == "node":
        actual = config.max_tokens
    else:
        assert config.queries is not None
        actual = resolve_queries(config.queries)[0].max_tokens
    expected = 256 if value == "256" else value
    assert actual == expected
    assert actual is None or type(actual) is int


@pytest.mark.parametrize("location", ["node", "mapping", "list"])
@pytest.mark.parametrize("value", [0, -1])
def test_config_still_rejects_nonpositive_budgets(value: int, location: Literal["node", "mapping", "list"]) -> None:
    with pytest.raises(PluginConfigError, match="max_tokens"):
        LLMConfig.from_dict(_config_options(value, location), plugin_name="llm")
