# tests/plugins/llm/test_azure.py
"""Tests for Azure OpenAI LLM provider via unified LLMTransform."""

import json
import threading
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.contracts import Determinism, TransformResult
from elspeth.contracts.call_data import LLMCallResponse
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.identity import TokenInfo
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.engine.batch_adapter import ExceptionResult
from elspeth.plugins.infrastructure.batching.ports import CollectorOutputPort
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.transforms.llm.providers.azure import AzureOpenAIConfig
from elspeth.plugins.transforms.llm.transform import LLMTransform
from elspeth.testing import make_pipeline_row
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import make_factory
from tests.fixtures.mock_audit import mock_audit_authority

from .conftest import chaosllm_azure_openai_client

# Common schema config for dynamic field handling (accepts any fields)
DYNAMIC_SCHEMA = {"mode": "observed"}


@pytest.mark.parametrize("multi_query", [False, True])
@pytest.mark.parametrize("temperature", ["omitted", None, 0.0, 0.7])
@pytest.mark.parametrize("pricing_model", [None, "azure/gpt-4o"])
def test_missing_cost_with_dated_model_does_not_block_transform(
    multi_query: bool, temperature: str | float | None, pricing_model: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    import litellm
    import openai

    from elspeth.core.llm_profiles import LLM_PROFILE_PRIVATE_FIELDS, LLMProfileSettings, RuntimeLLMProfile, lower_llm_profile_options

    requests: list[dict[str, Any]] = []
    metadata_requests: list[str] = []

    def model_info(*, model: str) -> dict[str, object]:
        metadata_requests.append(model)
        assert model == (pricing_model or "private-production-deployment")
        if pricing_model is None:
            raise ValueError("Synthetic private deployment has no catalog price")
        return {"key": pricing_model}

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "azure-response",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-4o-2099-01-01",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"score":1}' if multi_query else "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            },
        )

    def forbidden(**kwargs: Any) -> None:
        pytest.fail("Azure transform must not require a LiteLLM price lookup")

    def calculate(**kwargs: Any) -> tuple[float, float]:
        assert pricing_model is not None
        assert kwargs["model"] == pricing_model
        assert kwargs["prompt_tokens"] == 100
        assert kwargs["completion_tokens"] == 20
        return 0.01, 0.02

    sdk = openai.AzureOpenAI(
        api_key="probe-key",
        azure_endpoint="https://probe.openai.azure.com",
        api_version="2024-10-21",
        http_client=httpx.Client(transport=httpx.MockTransport(reply)),
    )
    monkeypatch.setattr(openai, "AzureOpenAI", lambda **kwargs: sdk)
    # Isolate external metadata resolution as well as the calculator. An
    # unknown deployment still follows the actual unavailable-cost path;
    # known pricing must resolve to this explicit, bounded catalog entry.
    monkeypatch.setattr(litellm, "get_model_info", model_info)
    monkeypatch.setattr(
        litellm,
        "model_cost",
        {"azure/gpt-4o": {"input_cost_per_token": 0.000001, "output_cost_per_token": 0.000002}},
    )
    monkeypatch.setattr(litellm, "cost_per_token", calculate if pricing_model is not None else forbidden)
    monkeypatch.setattr(litellm, "completion_cost", forbidden)
    config = _make_azure_config(deployment_name="private-production-deployment", prompt_template="{{ row.text }}")
    if multi_query:
        config["queries"] = {
            name: {"input_fields": {"text": "text"}, "output_fields": [{"suffix": "score", "type": "integer"}]}
            for name in ("first", "second")
        }
    profile = RuntimeLLMProfile.from_settings(
        "production",
        LLMProfileSettings(
            provider="azure",
            model="private-production-deployment",
            pricing_model=pricing_model,
            deployment_name="private-production-deployment",
            endpoint="https://probe.openai.azure.com",
            credential_scope="server",
            credential_ref="AZURE_PROBE_KEY",
            **({"temperature": temperature} if temperature != "omitted" else {}),
        ),
    )
    config, _ = lower_llm_profile_options(
        "production", profile, {key: value for key, value in config.items() if key not in LLM_PROFILE_PRIVATE_FIELDS}
    )
    assert config["api_key"] == {"secret_ref": "AZURE_PROBE_KEY", "secret_scope": "server"}
    config["api_key"] = "probe-key"
    writer = _FakeAuditWriter()
    collector = CollectorOutputPort()
    transform = LLMTransform(config)
    try:
        transform.on_start(make_context(**mock_audit_authority("test"), run_id="test", landscape=writer))
        transform.connect_output(collector, max_pending=10)
        ctx = make_context(**mock_audit_authority("test-run"), state_id="test-state-id", token=make_token("row-1"), landscape=writer)
        transform.accept(make_pipeline_row({"text": "hello"}), ctx)
        transform.flush_batch_processing(timeout=10)
        assert len(collector.results) == 1
        result = collector.results[0][1]
        assert result.status == "success"
        assert result.row is not None
        expected_calls = 2 if multi_query else 1
        assert len(requests) == expected_calls
        assert metadata_requests == [(pricing_model or "private-production-deployment")] * expected_calls
        assert writer.record_call.call_count == expected_calls
        assert all(request["model"] == "private-production-deployment" for request in requests)
        assert all("pricing_model" not in request for request in requests)
        for call in writer.record_call.calls:
            response_payload = call["response_data"]
            assert isinstance(response_payload, LLMCallResponse)
            assert response_payload.model == "gpt-4o-2099-01-01"
            assert response_payload.pricing_model == (pricing_model or "private-production-deployment")
            assert response_payload.provider_cost == (0.03 if pricing_model is not None else None)
            assert response_payload.provider_cost_source == ("litellm.cost_per_token" if pricing_model is not None else "not_available")
        for request in requests:
            if temperature is None or temperature == "omitted":
                assert "temperature" not in request
            else:
                assert request["temperature"] == temperature
        for prefix in ("first_", "second_") if multi_query else ("",):
            assert result.row[f"{prefix}llm_response_model"] == "gpt-4o-2099-01-01"
            assert result.row[f"{prefix}llm_response_usage"] == {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
    finally:
        transform.close()


class _RecordCallSpy:
    """Callable fake that exposes the one interaction assertion these tests need."""

    def __init__(self) -> None:
        self.called = False
        self.call_count = 0
        self.calls: list[dict[str, object]] = []
        self._lock = threading.Lock()

    def __call__(self, *args: object, **kwargs: object) -> SimpleNamespace:
        with self._lock:
            self.called = True
            self.call_count += 1
            self.calls.append(kwargs)
        return SimpleNamespace(
            call_id=f"call-{self.call_count}",
            call_index=kwargs.get("call_index", self.call_count - 1),
            request_hash="request-hash",
            response_hash="response-hash",
        )


class _FakeAuditWriter:
    """Minimal PluginAuditWriter fake for audited LLM client tests."""

    begin_call = begin_recording

    def __init__(self) -> None:
        self.record_call = _RecordCallSpy()
        self.record_operation_call = _RecordCallSpy()
        self._call_indices: dict[str, int] = {}
        self._operation_call_indices: dict[str, int] = {}
        self._lock = threading.Lock()

    def allocate_call_index(self, state_id: str, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        return self._next_index(self._call_indices, state_id)

    def allocate_operation_call_index(self, operation_id: str, *, coordination_token: CoordinationToken) -> int:
        return self._next_index(self._operation_call_indices, operation_id)

    def get_node_state(self, _state_id: str) -> SimpleNamespace:
        return SimpleNamespace(token_id="token-row-1")

    def _next_index(self, indices: dict[str, int], parent_id: str) -> int:
        with self._lock:
            next_index = indices.get(parent_id, 0)
            indices[parent_id] = next_index + 1
            return next_index


def _make_azure_sdk_response(
    *,
    content: str = "Response",
    model: str = "my-gpt4o-deployment",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    raw_response: dict[str, object] | None = None,
) -> SimpleNamespace:
    """Create the Azure SDK response shape consumed by AuditedLLMClient."""

    response_data = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}], **(raw_response or {})}

    def model_dump(*_args: object, **_kwargs: object) -> dict[str, object]:
        return response_data

    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason="stop",
            )
        ],
        model=model,
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        ),
        model_dump=model_dump,
    )


def _make_azure_sdk_client(response: SimpleNamespace) -> SimpleNamespace:
    """Create the nested AzureOpenAI client surface used by the provider."""

    def create(**_kwargs: object) -> SimpleNamespace:
        return response

    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        close=lambda: None,
    )


def make_token(row_id: str = "row-1", token_id: str | None = None) -> TokenInfo:
    """Create a TokenInfo for testing."""
    return TokenInfo(
        row_id=row_id,
        token_id=token_id or f"token-{row_id}",
        row_data=make_pipeline_row({}),
    )


def _make_azure_config(**overrides: object) -> dict[str, object]:
    """Build a standard Azure LLMTransform config dict with overrides."""
    config: dict[str, object] = {
        "provider": "azure",
        "deployment_name": "my-gpt4o-deployment",
        "endpoint": "https://my-resource.openai.azure.com",
        "api_key": "azure-api-key",
        "prompt_template": "{{ row.text }}",
        "schema": DYNAMIC_SCHEMA,
        "required_input_fields": [],
    }
    config.update(overrides)
    return config


class TestAzureOpenAIConfig:
    """Tests for AzureOpenAIConfig validation."""

    def test_api_key_is_absent_from_config_representations(self) -> None:
        credential = "azure-runtime-repr-test-value"
        config = AzureOpenAIConfig.from_dict(_make_azure_config(api_key=credential))
        assert credential not in repr(config)
        assert credential not in str(config)
        assert config.api_key == credential
        assert config.model_dump()["api_key"] == credential

    def test_config_requires_deployment_name(self) -> None:
        """AzureOpenAIConfig requires deployment_name."""
        with pytest.raises(PluginConfigError):
            AzureOpenAIConfig.from_dict(
                {
                    "endpoint": "https://my-resource.openai.azure.com",
                    "api_key": "azure-api-key",
                    "model": "gpt-4",
                    "prompt_template": "Analyze: {{ row.text }}",
                    "schema": DYNAMIC_SCHEMA,
                    "required_input_fields": [],  # Explicit opt-out for this test
                }
            )  # Missing 'deployment_name'

    def test_config_requires_endpoint(self) -> None:
        """AzureOpenAIConfig requires endpoint."""
        with pytest.raises(PluginConfigError):
            AzureOpenAIConfig.from_dict(
                {
                    "deployment_name": "my-gpt4o-deployment",
                    "api_key": "azure-api-key",
                    "model": "gpt-4",
                    "prompt_template": "Analyze: {{ row.text }}",
                    "schema": DYNAMIC_SCHEMA,
                    "required_input_fields": [],  # Explicit opt-out for this test
                }
            )  # Missing 'endpoint'

    def test_config_requires_api_key(self) -> None:
        """AzureOpenAIConfig requires API key."""
        with pytest.raises(PluginConfigError):
            AzureOpenAIConfig.from_dict(
                {
                    "deployment_name": "my-gpt4o-deployment",
                    "endpoint": "https://my-resource.openai.azure.com",
                    "model": "gpt-4",
                    "prompt_template": "Analyze: {{ row.text }}",
                    "schema": DYNAMIC_SCHEMA,
                    "required_input_fields": [],  # Explicit opt-out for this test
                }
            )  # Missing 'api_key'

    def test_config_requires_template(self) -> None:
        """AzureOpenAIConfig requires template (from LLMConfig)."""
        with pytest.raises(PluginConfigError):
            AzureOpenAIConfig.from_dict(
                {
                    "deployment_name": "my-gpt4o-deployment",
                    "endpoint": "https://my-resource.openai.azure.com",
                    "api_key": "azure-api-key",
                    "model": "gpt-4",
                    "schema": DYNAMIC_SCHEMA,
                }
            )  # Missing 'template'

    def test_config_requires_schema(self) -> None:
        """AzureOpenAIConfig requires schema (from TransformDataConfig)."""
        with pytest.raises(PluginConfigError, match="schema"):
            AzureOpenAIConfig.from_dict(
                {
                    "deployment_name": "my-gpt4o-deployment",
                    "endpoint": "https://my-resource.openai.azure.com",
                    "api_key": "azure-api-key",
                    "model": "gpt-4",
                    "prompt_template": "Analyze: {{ row.text }}",
                }
            )  # Missing 'schema'

    def test_valid_config(self) -> None:
        """Valid config passes validation."""
        config = AzureOpenAIConfig.from_dict(
            {
                "deployment_name": "my-gpt4o-deployment",
                "endpoint": "https://my-resource.openai.azure.com",
                "api_key": "azure-api-key",
                "model": "gpt-4",
                "prompt_template": "Analyze: {{ row.text }}",
                "schema": DYNAMIC_SCHEMA,
                "required_input_fields": [],  # Explicit opt-out for this test
            }
        )
        assert config.deployment_name == "my-gpt4o-deployment"
        assert config.endpoint == "https://my-resource.openai.azure.com"
        assert config.api_key == "azure-api-key"
        assert config.prompt_template == "Analyze: {{ row.text }}"

    def test_http_loopback_endpoint_is_available_for_local_compatible_servers(self) -> None:
        config = AzureOpenAIConfig.from_dict(
            {
                "deployment_name": "local-compatible-server",
                "endpoint": "http://127.0.0.1:8001",
                "api_key": "local-test-key",
                "model": "gpt-4",
                "prompt_template": "{{ row.text }}",
                "schema": DYNAMIC_SCHEMA,
                "required_input_fields": [],
            }
        )

        assert config.endpoint == "http://127.0.0.1:8001"

    def test_default_api_version(self) -> None:
        """Config has default api_version of 2024-10-21."""
        config = AzureOpenAIConfig.from_dict(
            {
                "deployment_name": "my-gpt4o-deployment",
                "endpoint": "https://my-resource.openai.azure.com",
                "api_key": "azure-api-key",
                "model": "gpt-4",
                "prompt_template": "{{ row.text }}",
                "schema": DYNAMIC_SCHEMA,
                "required_input_fields": [],  # Explicit opt-out for this test
            }
        )
        assert config.api_version == "2024-10-21"

    def test_custom_api_version(self) -> None:
        """Config accepts custom api_version."""
        config = AzureOpenAIConfig.from_dict(
            {
                "deployment_name": "my-gpt4o-deployment",
                "endpoint": "https://my-resource.openai.azure.com",
                "api_key": "azure-api-key",
                "model": "gpt-4",
                "prompt_template": "{{ row.text }}",
                "schema": DYNAMIC_SCHEMA,
                "required_input_fields": [],  # Explicit opt-out for this test
                "api_version": "2025-01-01-preview",
            }
        )
        assert config.api_version == "2025-01-01-preview"

    @pytest.mark.parametrize("api_version", ["2024-02-01", "2023-12-01-preview", "2024-08-01-preview"])
    def test_api_version_older_than_max_completion_tokens_is_rejected(self, api_version: str) -> None:
        """Older API versions answer max_completion_tokens with an HTTP 400 the audit trail scrubs."""
        with pytest.raises(PluginConfigError, match="max_completion_tokens"):
            AzureOpenAIConfig.from_dict(_make_azure_config(api_version=api_version))

    @pytest.mark.parametrize("api_version", ["2024-09-01-preview", "2024-10-21", "2025-01-01-preview", "preview"])
    def test_api_version_at_or_after_the_floor_is_accepted(self, api_version: str) -> None:
        config = AzureOpenAIConfig.from_dict(_make_azure_config(api_version=api_version))
        assert config.api_version == api_version

    def test_temperature_null_is_accepted(self) -> None:
        config = AzureOpenAIConfig.from_dict(_make_azure_config(temperature=None))
        assert config.temperature is None

    def test_config_inherits_llm_config_defaults(self) -> None:
        """Config inherits defaults from LLMConfig."""
        config = AzureOpenAIConfig.from_dict(
            {
                "deployment_name": "my-gpt4o-deployment",
                "endpoint": "https://my-resource.openai.azure.com",
                "api_key": "azure-api-key",
                "model": "gpt-4",
                "prompt_template": "{{ row.text }}",
                "schema": DYNAMIC_SCHEMA,
                "required_input_fields": [],  # Explicit opt-out for this test
            }
        )
        # Inherited from LLMConfig
        assert config.temperature is None
        assert config.max_tokens is None
        assert config.system_prompt is None
        assert config.response_field == "llm_response"

    @pytest.mark.parametrize(
        "endpoint",
        [
            "http://my-resource.openai.azure.com",
            "https://user:pass@my-resource.openai.azure.com",
            "my-resource.openai.azure.com",
            "https:///missing-host",
        ],
    )
    def test_endpoint_rejects_credential_unsafe_urls(self, endpoint: str) -> None:
        """Azure OpenAI API-key endpoints must be HTTPS URLs with host and no userinfo."""
        with pytest.raises(PluginConfigError, match="endpoint"):
            AzureOpenAIConfig.from_dict(
                {
                    "deployment_name": "my-gpt4o-deployment",
                    "endpoint": endpoint,
                    "api_key": "azure-api-key",
                    "model": "gpt-4",
                    "prompt_template": "{{ row.text }}",
                    "schema": DYNAMIC_SCHEMA,
                    "required_input_fields": [],
                }
            )


class TestLLMTransformAzureInit:
    """Tests for LLMTransform initialization with Azure provider."""

    def test_transform_name(self) -> None:
        """Transform has correct name."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))
        assert transform.name == "llm"

    def test_transform_stores_azure_config(self) -> None:
        """Transform stores Azure-specific config accessible via _config."""
        transform = LLMTransform(
            _make_azure_config(
                prompt_template="{{ row.text }}",
                api_version="2025-01-01-preview",
            )
        )
        assert isinstance(transform._config, AzureOpenAIConfig)
        assert transform._config.endpoint == "https://my-resource.openai.azure.com"
        assert transform._config.api_key == "azure-api-key"
        assert transform._config.api_version == "2025-01-01-preview"
        assert transform._config.deployment_name == "my-gpt4o-deployment"

    def test_model_set_to_deployment_name(self) -> None:
        """Model is set to deployment_name for API calls."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))
        assert transform._model == "my-gpt4o-deployment"

    def test_determinism_is_non_deterministic(self) -> None:
        """Azure transforms are marked as non-deterministic."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))
        assert transform.determinism == Determinism.NON_DETERMINISTIC

    def test_config_validation_failure_deployment_name(self) -> None:
        """Missing deployment_name raises error via LLMTransform."""
        with pytest.raises((PluginConfigError, ValueError)):
            LLMTransform(
                {
                    "provider": "azure",
                    "endpoint": "https://my-resource.openai.azure.com",
                    "api_key": "azure-api-key",
                    "prompt_template": "{{ row.text }}",
                    "schema": DYNAMIC_SCHEMA,
                    "required_input_fields": [],
                }
            )

    def test_process_raises_not_implemented(self) -> None:
        """process() raises NotImplementedError directing to accept()."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))
        factory = make_factory()
        ctx = make_context(landscape=factory.plugin_audit_writer())

        with pytest.raises(NotImplementedError, match="row-level pipelining"):
            transform.process(make_pipeline_row({"text": "hello"}), ctx)

    def test_declared_output_fields_populated(self) -> None:
        """Regression: LLMTransform must declare output fields for collision detection.

        Before centralized collision enforcement, AzureLLMTransform had NO
        collision check. This test verifies declared_output_fields is populated
        so TransformExecutor can enforce collision detection.
        """
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))

        assert isinstance(transform.declared_output_fields, frozenset)
        assert len(transform.declared_output_fields) > 0
        assert "llm_response" in transform.declared_output_fields
        assert "llm_response_model" in transform.declared_output_fields


class TestLLMTransformAzurePipelining:
    """Tests for LLMTransform with Azure provider using row-level pipelining.

    These tests verify the accept() API that uses BatchTransformMixin
    for concurrent row processing with FIFO output ordering.
    """

    @pytest.fixture
    def audit_writer(self) -> _FakeAuditWriter:
        """Create fake audit writer."""
        return _FakeAuditWriter()

    @pytest.fixture
    def collector(self) -> CollectorOutputPort:
        """Create output collector for capturing results."""
        return CollectorOutputPort()

    @pytest.fixture
    def ctx(self, audit_writer: _FakeAuditWriter) -> PluginContext:
        """Create plugin context with landscape, state_id, and token."""
        token = make_token("row-1")
        return make_context(**mock_audit_authority("test-run"), state_id="test-state-id", token=token, landscape=audit_writer)

    @pytest.fixture
    def transform(self, collector: CollectorOutputPort, audit_writer: _FakeAuditWriter) -> Generator[LLMTransform, None, None]:
        """Create and initialize LLMTransform with Azure provider and pipelining."""
        t = LLMTransform(_make_azure_config(prompt_template="Analyze: {{ row.text }}"))
        # Initialize with factory reference
        init_ctx = make_context(**mock_audit_authority("test"), run_id="test", landscape=audit_writer)
        t.on_start(init_ctx)
        # Connect output port
        t.connect_output(collector, max_pending=10)
        yield t
        # Cleanup
        t.close()

    def test_successful_llm_call_emits_enriched_row(
        self,
        ctx: PluginContext,
        transform: LLMTransform,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """Successful LLM call emits row with response to output port."""
        with chaosllm_azure_openai_client(
            chaosllm_server,
            mode="template",
            template_override="The analysis is positive.",
            usage_override={"prompt_tokens": 10, "completion_tokens": 25},
        ):
            transform.accept(make_pipeline_row({"text": "hello world"}), ctx)
            transform.flush_batch_processing(timeout=10.0)

        assert len(collector.results) == 1
        _token, result, _state_id = collector.results[0]

        assert isinstance(result, TransformResult)
        assert result.status == "success"
        assert result.row is not None
        assert result.row["llm_response"] == "The analysis is positive."
        assert result.row["llm_response_usage"] == {
            "prompt_tokens": 10,
            "completion_tokens": 25,
        }
        assert result.success_reason is not None
        assert "llm_response_template_hash" in result.success_reason["metadata"]
        assert "llm_response_variables_hash" in result.success_reason["metadata"]
        assert result.row["llm_response_model"] == "my-gpt4o-deployment"
        # Original data preserved
        assert result.row["text"] == "hello world"

    def test_model_passed_to_azure_client_is_deployment_name(
        self,
        ctx: PluginContext,
        transform: LLMTransform,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """deployment_name is used as model in Azure client calls."""
        with chaosllm_azure_openai_client(chaosllm_server) as mock_client:
            transform.accept(make_pipeline_row({"text": "hello"}), ctx)
            transform.flush_batch_processing(timeout=10.0)

            call_args = mock_client.chat.completions.create.call_args
            assert call_args.kwargs["model"] == "my-gpt4o-deployment"

    def test_template_rendering_error_emits_error(
        self,
        ctx: PluginContext,
        transform: LLMTransform,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """Template rendering failure emits TransformResult.error()."""
        # Missing required 'text' field triggers template error
        with chaosllm_azure_openai_client(chaosllm_server):
            transform.accept(make_pipeline_row({"other_field": "value"}), ctx)
            transform.flush_batch_processing(timeout=10.0)

        assert len(collector.results) == 1
        _, result, _state_id = collector.results[0]

        assert isinstance(result, TransformResult)
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "template_rendering_failed"
        assert "template_hash" in result.reason

    def test_llm_client_error_emits_error(
        self,
        ctx: PluginContext,
        transform: LLMTransform,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """LLM client failure emits TransformResult.error()."""
        with chaosllm_azure_openai_client(chaosllm_server, side_effect=Exception("API Error")):
            transform.accept(make_pipeline_row({"text": "hello"}), ctx)
            transform.flush_batch_processing(timeout=10.0)

        assert len(collector.results) == 1
        _, result, _state_id = collector.results[0]

        assert isinstance(result, TransformResult)
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "llm_call_failed"
        # Persisted error text is the audit-safe constant — raw provider text
        # must not reach transform_errors.error_details_json (elspeth-5d17bcff15).
        assert result.reason["error"] == "LLM provider request failed"
        assert "API Error" not in result.reason["error"]
        assert result.retryable is False

    def test_a_rate_limit_is_tried_again_until_the_limit(
        self,
        ctx: PluginContext,
        audit_writer: _FakeAuditWriter,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """The step itself waits for the service, and the row keeps only the audit-safe text."""
        transform = LLMTransform(_make_azure_config(prompt_template="Analyze: {{ row.text }}", max_capacity_retry_seconds=1))
        transform.on_start(make_context(**mock_audit_authority("test"), run_id="test", landscape=audit_writer))
        transform.connect_output(collector, max_pending=10)
        try:
            with chaosllm_azure_openai_client(chaosllm_server, side_effect=Exception("Rate limit exceeded 429")):
                transform.accept(make_pipeline_row({"text": "hello"}), ctx)
                transform.flush_batch_processing(timeout=10.0)
        finally:
            transform.close()

        assert len(collector.results) == 1
        _, result, _state_id = collector.results[0]
        assert isinstance(result, TransformResult)
        assert result.status == "error" and result.retryable is False
        assert result.reason is not None
        assert result.reason["reason"] == "retry_timeout"
        assert result.reason["error_type"] == "RateLimitError"
        assert result.reason["error"] == "LLM provider request failed"

    def test_missing_state_id_propagates_exception(
        self, audit_writer: _FakeAuditWriter, transform: LLMTransform, collector: CollectorOutputPort
    ) -> None:
        """Missing state_id causes exception propagation, not error result.

        Per docs/guides/data-trust-and-error-handling.md §The Decision Test: a
        missing state_id is a bug in code we control (our internal code, not
        user data), so it should crash
        rather than be converted to an error result.

        BatchTransformMixin wraps such exceptions in ExceptionResult for
        propagation through the async pattern. In production, TransformExecutor
        would re-raise this exception. In tests using collector directly,
        we see the ExceptionResult wrapper.
        """
        token = make_token("row-1")
        ctx = PluginContext(
            **mock_audit_authority("test-run"),
            run_id="test-run",
            config={},
            landscape=audit_writer,
            state_id=None,  # Missing state_id - calling code bug
            token=token,
        )

        transform.accept(make_pipeline_row({"text": "hello"}), ctx)
        transform.flush_batch_processing(timeout=10.0)

        assert len(collector.results) == 1
        _output_token, result, _state_id = collector.results[0]

        # Exception propagates via ExceptionResult wrapper (not TransformResult)
        assert isinstance(result, ExceptionResult)
        assert isinstance(result.exception, RuntimeError)
        assert "state_id" in str(result.exception)

    def test_process_row_missing_token_raises_runtime_error(self, audit_writer: _FakeAuditWriter, transform: LLMTransform) -> None:
        """Direct _process_row call with missing token must crash explicitly."""
        ctx = PluginContext(
            **mock_audit_authority("test-run"),
            run_id="test-run",
            config={},
            landscape=audit_writer,
            state_id="test-state-id",
            token=None,
        )

        with pytest.raises(RuntimeError, match=r"ctx\.token"):
            transform._process_row(make_pipeline_row({"text": "hello"}), ctx)

    def test_system_prompt_included_in_messages(
        self,
        audit_writer: _FakeAuditWriter,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """System prompt is included when configured."""
        transform = LLMTransform(
            _make_azure_config(
                prompt_template="{{ row.text }}",
                system_prompt="You are a helpful assistant.",
            )
        )
        init_ctx = make_context(**mock_audit_authority("test"), run_id="test", landscape=audit_writer)
        transform.on_start(init_ctx)
        transform.connect_output(collector, max_pending=10)

        token = make_token("row-1")
        ctx = make_context(**mock_audit_authority("test-run"), state_id="test-state-id", token=token, landscape=audit_writer)

        try:
            with chaosllm_azure_openai_client(chaosllm_server) as mock_client:
                transform.accept(make_pipeline_row({"text": "hello"}), ctx)
                transform.flush_batch_processing(timeout=10.0)

                call_args = mock_client.chat.completions.create.call_args
                messages = call_args.kwargs["messages"]
                assert len(messages) == 2
                assert messages[0]["role"] == "system"
                assert messages[0]["content"] == "You are a helpful assistant."
                assert messages[1]["role"] == "user"
                assert messages[1]["content"] == "hello"
        finally:
            transform.close()

    def test_temperature_and_max_tokens_passed_to_client(
        self,
        audit_writer: _FakeAuditWriter,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """Temperature and max_tokens reach the Azure client, the budget as max_completion_tokens."""
        transform = LLMTransform(
            _make_azure_config(
                prompt_template="{{ row.text }}",
                temperature=0.7,
                max_tokens=500,
            )
        )
        init_ctx = make_context(**mock_audit_authority("test"), run_id="test", landscape=audit_writer)
        transform.on_start(init_ctx)
        transform.connect_output(collector, max_pending=10)

        token = make_token("row-1")
        ctx = make_context(**mock_audit_authority("test-run"), state_id="test-state-id", token=token, landscape=audit_writer)

        try:
            with chaosllm_azure_openai_client(chaosllm_server) as mock_client:
                transform.accept(make_pipeline_row({"text": "hello"}), ctx)
                transform.flush_batch_processing(timeout=10.0)

                call_args = mock_client.chat.completions.create.call_args
                assert call_args.kwargs["model"] == "my-gpt4o-deployment"
                assert call_args.kwargs["temperature"] == 0.7
                assert call_args.kwargs["max_completion_tokens"] == 500
                assert "max_tokens" not in call_args.kwargs
        finally:
            transform.close()

    def test_custom_response_field(
        self,
        audit_writer: _FakeAuditWriter,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """Custom response_field name is used."""
        transform = LLMTransform(
            _make_azure_config(
                prompt_template="{{ row.text }}",
                response_field="analysis",
            )
        )
        init_ctx = make_context(**mock_audit_authority("test"), run_id="test", landscape=audit_writer)
        transform.on_start(init_ctx)
        transform.connect_output(collector, max_pending=10)

        token = make_token("row-1")
        ctx = make_context(**mock_audit_authority("test-run"), state_id="test-state-id", token=token, landscape=audit_writer)

        try:
            with chaosllm_azure_openai_client(
                chaosllm_server,
                mode="template",
                template_override="Result",
            ):
                transform.accept(make_pipeline_row({"text": "hello"}), ctx)
                transform.flush_batch_processing(timeout=10.0)
        finally:
            transform.close()

        assert len(collector.results) == 1
        _, result, _state_id = collector.results[0]

        assert isinstance(result, TransformResult)
        assert result.status == "success"
        assert result.row is not None
        assert result.row["analysis"] == "Result"
        assert "analysis_usage" in result.row
        assert result.success_reason is not None
        assert "analysis_template_hash" in result.success_reason["metadata"]
        assert "analysis_variables_hash" in result.success_reason["metadata"]
        assert "analysis_model" in result.row

    def test_connect_output_required_before_accept(self) -> None:
        """accept() raises RuntimeError if connect_output() not called."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))

        token = make_token("row-1")
        factory = make_factory()
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            state_id="test-state-id",
            token=token,
        )

        with pytest.raises(RuntimeError, match="connect_output"):
            transform.accept(make_pipeline_row({"text": "hello"}), ctx)

    def test_connect_output_cannot_be_called_twice(self, collector: CollectorOutputPort, audit_writer: _FakeAuditWriter) -> None:
        """connect_output() raises if called more than once."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))
        init_ctx = make_context(**mock_audit_authority("test"), run_id="test", landscape=audit_writer)
        transform.on_start(init_ctx)
        transform.connect_output(collector, max_pending=10)

        try:
            with pytest.raises(RuntimeError, match="already called"):
                transform.connect_output(collector, max_pending=10)
        finally:
            transform.close()

    def test_azure_client_created_with_correct_credentials(
        self, ctx: PluginContext, transform: LLMTransform, collector: CollectorOutputPort
    ) -> None:
        """AzureOpenAI client is created with correct credentials."""
        import httpx
        from openai import DEFAULT_TIMEOUT

        from elspeth.plugins.infrastructure.clients.deadline import GuardedClient, deadline_bound_client

        paths: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            paths.append(request.url.path)
            status = 200 if request.url.path == "/final" else int(request.url.path.removeprefix("/"))
            return httpx.Response(status, headers={"location": "/final"})

        client = deadline_bound_client(
            timeout=DEFAULT_TIMEOUT,
            follow_redirects=False,
            transport=httpx.MockTransport(respond),
            scoped=False,
        )
        with (
            patch("elspeth.plugins.transforms.llm.providers.azure.deadline_bound_client", return_value=client) as client_factory,
            patch("openai.AzureOpenAI") as mock_azure_class,
        ):
            azure_client = _make_azure_sdk_client(_make_azure_sdk_response())
            mock_azure_class.return_value = azure_client

            transform.accept(make_pipeline_row({"text": "hello"}), ctx)
            transform.flush_batch_processing(timeout=10.0)

            http_client = mock_azure_class.call_args.kwargs["http_client"]
            assert isinstance(http_client, GuardedClient)
            assert http_client.timeout == DEFAULT_TIMEOUT
            assert not http_client.follow_redirects
            assert client_factory.call_count == 1
            assert client_factory.call_args.kwargs["timeout"] == DEFAULT_TIMEOUT
            assert client_factory.call_args.kwargs["follow_redirects"] is False
            assert client_factory.call_args.kwargs["scoped"] is False
            for status in (301, 307, 308):
                before = len(paths)
                assert http_client.get(f"https://configured.example/{status}").status_code == status
                assert len(paths) == before + 1
            assert http_client.get("https://configured.example/final").status_code == 200
            mock_azure_class.assert_called_once_with(
                http_client=http_client,
                azure_endpoint="https://my-resource.openai.azure.com",
                api_key="azure-api-key",
                api_version="2024-10-21",
                max_retries=0,
            )
        client.close()


class TestLLMTransformAzureIntegration:
    """Integration-style tests for Azure-specific edge cases via LLMTransform."""

    @pytest.fixture
    def audit_writer(self) -> _FakeAuditWriter:
        """Create fake audit writer."""
        return _FakeAuditWriter()

    @pytest.fixture
    def collector(self) -> CollectorOutputPort:
        """Create output collector for capturing results."""
        return CollectorOutputPort()

    def test_azure_config_with_default_api_version(self) -> None:
        """LLMTransform with Azure provider uses default api_version when not specified."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))
        assert isinstance(transform._config, AzureOpenAIConfig)
        assert transform._config.api_version == "2024-10-21"

    def test_complex_template_with_multiple_variables(
        self,
        audit_writer: _FakeAuditWriter,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """Complex template with multiple variables works correctly."""
        transform = LLMTransform(
            _make_azure_config(
                prompt_template="""
                    Analyze the following data:
                    Name: {{ row.name }}
                    Score: {{ row.score }}
                    Category: {{ row.category }}

                    Provide a summary.
                """,
            )
        )
        init_ctx = make_context(**mock_audit_authority("test"), run_id="test", landscape=audit_writer)
        transform.on_start(init_ctx)
        transform.connect_output(collector, max_pending=10)

        token = make_token("row-1")
        ctx = make_context(**mock_audit_authority("test-run"), state_id="test-state-id", token=token, landscape=audit_writer)

        try:
            with chaosllm_azure_openai_client(chaosllm_server) as mock_client:
                transform.accept(
                    make_pipeline_row({"name": "Test Item", "score": 95, "category": "A"}),
                    ctx,
                )
                transform.flush_batch_processing(timeout=10.0)

                assert len(collector.results) == 1
                _, result, _state_id = collector.results[0]
                assert isinstance(result, TransformResult)
                assert result.status == "success"

                # Check the prompt was rendered correctly
                call_args = mock_client.chat.completions.create.call_args
                messages = call_args.kwargs["messages"]
                user_message = messages[0]["content"]
                assert "Test Item" in user_message
                assert "95" in user_message
                assert "A" in user_message
        finally:
            transform.close()

    def test_calls_are_recorded_to_landscape(
        self,
        audit_writer: _FakeAuditWriter,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """LLM calls are recorded via AuditedLLMClient."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))
        init_ctx = make_context(**mock_audit_authority("test"), run_id="test", landscape=audit_writer)
        transform.on_start(init_ctx)
        transform.connect_output(collector, max_pending=10)

        token = make_token("row-1")
        ctx = make_context(**mock_audit_authority("test-run"), state_id="test-state-id", token=token, landscape=audit_writer)

        try:
            with chaosllm_azure_openai_client(chaosllm_server):
                transform.accept(make_pipeline_row({"text": "hello"}), ctx)
                transform.flush_batch_processing(timeout=10.0)
        finally:
            transform.close()

        # Verify record_call was called (by AuditedLLMClient)
        assert audit_writer.record_call.called


class TestLLMTransformAzureConcurrency:
    """Tests for concurrent row processing via BatchTransformMixin with Azure provider."""

    @pytest.fixture
    def audit_writer(self) -> _FakeAuditWriter:
        """Create fake audit writer."""
        return _FakeAuditWriter()

    @pytest.fixture
    def collector(self) -> CollectorOutputPort:
        """Create output collector for capturing results."""
        return CollectorOutputPort()

    def test_multiple_rows_processed_in_fifo_order(
        self,
        audit_writer: _FakeAuditWriter,
        collector: CollectorOutputPort,
        chaosllm_server,
    ) -> None:
        """Multiple rows are emitted in submission order (FIFO)."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))
        init_ctx = make_context(**mock_audit_authority("test"), run_id="test", landscape=audit_writer)
        transform.on_start(init_ctx)
        transform.connect_output(collector, max_pending=10)

        rows = [
            {"text": "first"},
            {"text": "second"},
            {"text": "third"},
        ]

        try:
            with chaosllm_azure_openai_client(chaosllm_server):
                for i, row in enumerate(rows):
                    token = make_token(f"row-{i}")
                    ctx = make_context(
                        **mock_audit_authority("test-run"),
                        run_id="test-run",
                        state_id=f"state-{i}",
                        token=token,
                        landscape=audit_writer,
                    )
                    transform.accept(make_pipeline_row(row), ctx)

                transform.flush_batch_processing(timeout=10.0)
        finally:
            transform.close()

        # Results should be in FIFO order
        assert len(collector.results) == 3
        for i, (_token, result, _state_id) in enumerate(collector.results):
            assert isinstance(result, TransformResult)
            assert result.status == "success"
            assert result.row is not None
            assert result.row["text"] == rows[i]["text"]

    def test_on_start_captures_recorder(self, audit_writer: _FakeAuditWriter) -> None:
        """on_start() captures factory reference for provider creation."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))

        # Verify _recorder starts as None
        assert transform._recorder is None

        ctx = make_context(**mock_audit_authority("test-run"), state_id="test-state-id", landscape=audit_writer)
        transform.on_start(ctx)

        # Verify factory was captured
        assert transform._recorder is audit_writer

    def test_close_clears_recorder(self, audit_writer: _FakeAuditWriter, collector: CollectorOutputPort) -> None:
        """close() clears factory reference."""
        transform = LLMTransform(_make_azure_config(prompt_template="{{ row.text }}"))
        init_ctx = make_context(**mock_audit_authority("test"), run_id="test", landscape=audit_writer)
        transform.on_start(init_ctx)
        transform.connect_output(collector, max_pending=10)

        assert transform._recorder is not None

        transform.close()

        assert transform._recorder is None
