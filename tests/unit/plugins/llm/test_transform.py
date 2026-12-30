# tests/unit/plugins/llm/test_transform.py
"""Tests for unified LLMTransform (Task 9).

Tests strategy dispatch, provider dispatch, error classification,
contract propagation, truncation detection, fence stripping,
tracer wiring, and multi-query partial failure atomicity.
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest
from pydantic import ValidationError

from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.completion_verdict import CompletionCheck
from elspeth.contracts.configured_address import CONFIGURED_ADDRESS_ERROR
from elspeth.contracts.errors import RuntimePreflightFailedError
from elspeth.contracts.identity import TokenInfo
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.results import TransformResult
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.token_usage import TokenUsage
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.clients.llm import (
    ContentPolicyError,
    ContextLengthError,
    LLMClientError,
    NetworkError,
    RateLimitError,
    ServerError,
)
from elspeth.plugins.infrastructure.templates import ALL_FIELDS
from elspeth.plugins.transforms.llm.provider import (
    FinishReason,
    LLMAuditParent,
    LLMProvider,
    LLMQueryResult,
    UnrecognizedFinishReason,
)
from elspeth.testing import make_field, make_pipeline_row
from tests.fixtures.factories import make_context

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Common observed schema config
DYNAMIC_SCHEMA = {"mode": "observed"}

# Observed mode forbids explicit field definitions, so declared output field
# metadata reaches the emitted contract only under fixed/flexible mode.
DECLARED_SCHEMA = {"mode": "fixed", "fields": ["text: str", "cuisine: str"]}


class _CallRecorder:
    def __init__(self, return_value: Any = None, side_effect: Any = None) -> None:
        self.return_value = return_value
        self.side_effect = side_effect
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self.side_effect is not None:
            if callable(self.side_effect):
                return self.side_effect(*args, **kwargs)
            raise self.side_effect
        return self.return_value

    def assert_called_once_with(self, *args: Any, **kwargs: Any) -> None:
        assert self.calls == [(args, kwargs)]

    def assert_not_called(self) -> None:
        assert self.calls == []


def _pool_stats_double(pool_size: int) -> dict[str, Any]:
    """A PooledExecutor.get_stats() shaped reply for executor doubles.

    _execute_parallel records it in context_after (sweep finding #100).
    """
    return {
        "pool_config": {"pool_size": pool_size, "max_capacity_retry_seconds": 3600, "dispatch_delay_at_completion_ms": 0.0},
        "pool_stats": {
            "capacity_retries": 0,
            "successes": 0,
            "peak_delay_ms": 0.0,
            "current_delay_ms": 0.0,
            "total_throttle_time_ms": 0.0,
            "max_concurrent_reached": 0,
        },
    }


class _ExecutorDouble:
    pool_size = 4

    def __init__(self) -> None:
        self.execute_batch = _CallRecorder()

    def get_stats(self) -> dict[str, Any]:
        return _pool_stats_double(self.pool_size)

    def execute_batch_with_context(self, *args: Any, **kwargs: Any) -> Any:
        from elspeth.contracts.node_state_context import PoolExecutionContext
        from elspeth.plugins.infrastructure.pooling.executor import BatchExecutionResult

        entries = self.execute_batch(*args, **kwargs)
        return BatchExecutionResult(
            entries=tuple(entries),
            context=PoolExecutionContext.from_executor_stats(self.get_stats(), entries),
        )


class _RegistryDouble:
    def __init__(self) -> None:
        self.limiter = object()
        self.get_limiter = _CallRecorder(return_value=self.limiter)


class _LangfuseClientDouble:
    def __init__(self, *, host: str, secret_key: str, **_: Any) -> None:
        # Models the SDK's per-public_key resource manager bound to this config.
        self._resources = SimpleNamespace(base_url=host, secret_key=secret_key)


def _noop_tracer() -> Any:
    from elspeth.plugins.transforms.llm.langfuse import NoOpLangfuseTracer

    return NoOpLangfuseTracer()


def _make_row(data: dict[str, Any] | None = None) -> PipelineRow:
    """Create a test PipelineRow with OBSERVED contract."""
    return make_pipeline_row(data or {"text": "hello"})


def _make_ctx() -> PluginContext:
    """Create an explicitly authorized mock transform context."""
    return make_context(
        state_id="state-123",
        run_id="run-123",
        token=TokenInfo(row_id="row-1", token_id="token-1", row_data=make_pipeline_row({})),
    )


def _identity_contract(contract: SchemaContract) -> SchemaContract:
    """Mirror the transform's no-op contract alignment in focused strategy tests."""
    return contract


def _identity_row(row: PipelineRow) -> PipelineRow:
    """Mirror the transform's no-op row alignment in focused strategy tests."""
    return row


def _run_post_emission_check(transform: BaseTransform, emitted_row: PipelineRow) -> None:
    """Run the ADR-014 post-emission check that the transform executor runs on emission."""
    from elspeth.engine.executors.schema_config_mode import verify_schema_config_mode

    assert transform._output_schema_config is not None
    verify_schema_config_mode(
        output_schema_config=transform._output_schema_config,
        emitted_rows=(emitted_row,),
        plugin_name=transform.name,
        node_id="llm-1",
        run_id="run-1",
        row_id="row-1",
        token_id="token-1",
    )


def _declared_input_row() -> PipelineRow:
    """Input row whose declared 'cuisine' field arrived inferred from an upstream node."""
    return PipelineRow(
        {"text": "hello", "cuisine": "Malaysian"},
        SchemaContract(
            mode="FIXED",
            fields=(
                make_field("text", str, required=True, source="declared"),
                make_field("cuisine", str, required=False, source="inferred"),
            ),
            locked=True,
        ),
    )


@pytest.mark.parametrize("multi_query", [False, True], ids=["single", "multi"])
@pytest.mark.parametrize(
    ("output_type", "python_type", "value"),
    [("string", str, "green"), ("integer", int, 3), ("number", float, 0.5), ("boolean", bool, True), ("enum", str, "green")],
)
def test_successful_structured_fields_are_required_and_nonnullable(
    multi_query: bool, output_type: str, python_type: type, value: object
) -> None:
    output_field = {"suffix": "answer", "type": output_type}
    if output_type == "enum":
        output_field["values"] = ["green", "blue"]
    config = _make_config(schema={"mode": "flexible", "fields": ["text: str"]})
    if multi_query:
        config["queries"] = {"quality": {"input_fields": {"text": "text"}, "output_fields": [output_field]}}
    else:
        config["output_fields"] = [output_field]
    transform, provider = _make_transform_with_mock_provider(config)
    provider.execute_query.return_value = LLMQueryResult(
        content=json.dumps({"answer": value}), usage=TokenUsage.known(10, 5), model="gpt-4o", finish_reason=FinishReason.STOP
    )
    result = transform._process_row(_make_row(), _make_ctx())
    assert result.status == "success"
    assert result.row is not None
    _run_post_emission_check(transform, result.row)
    field_name = "quality_answer" if multi_query else "answer"
    prefix = "quality_llm_response" if multi_query else "llm_response"
    data = result.row.to_dict()
    transform.output_schema.model_validate(data, strict=True)
    assert transform._output_schema_config is not None
    declared = {field.name: field for field in transform._output_schema_config.fields}
    for name, expected_type in ((field_name, python_type), (prefix, str), (f"{prefix}_model", str)):
        model_field = transform.output_schema.model_fields[name]
        assert model_field.annotation is expected_type
        assert model_field.is_required()
        assert declared[name].required is True
        assert declared[name].nullable is False
        emitted = result.row.contract.get_field(name)
        assert emitted.python_type is expected_type
        assert emitted.required is True
        assert emitted.nullable is False
        for invalid in ({key: item for key, item in data.items() if key != name}, {**data, name: None}):
            with pytest.raises(ValidationError):
                transform.output_schema.model_validate(invalid, strict=True)
    usage_name = f"{prefix}_usage"
    assert transform.output_schema.model_fields[usage_name].is_required()
    assert declared[usage_name].field_type == "any"
    with pytest.raises(ValidationError):
        transform.output_schema.model_validate({key: item for key, item in data.items() if key != usage_name}, strict=True)


@pytest.mark.parametrize("multi_query", [False, True], ids=["single", "multi"])
def test_observed_success_preserves_dynamic_schema_and_upstream_contract(multi_query: bool) -> None:
    config = _make_config()
    output_fields = [{"suffix": "answer", "type": "string"}]
    if multi_query:
        config["queries"] = {"quality": {"input_fields": {"text": "text"}, "output_fields": output_fields}}
    else:
        config["output_fields"] = output_fields
    transform, provider = _make_transform_with_mock_provider(config)
    provider.execute_query.return_value = LLMQueryResult(
        content='{"answer": "green"}', usage=TokenUsage.known(10, 5), model="gpt-4o", finish_reason=FinishReason.STOP
    )
    row = _make_row({"text": "hello", "upstream": 7})
    result = transform._process_row(row, _make_ctx())
    assert result.status == "success"
    assert result.row is not None
    _run_post_emission_check(transform, result.row)
    assert not transform.output_schema.model_fields
    assert transform._output_schema_config is not None
    assert transform._output_schema_config.fields is None
    assert result.row["upstream"] == 7
    assert result.row.contract.get_field("upstream") == row.contract.get_field("upstream")


@pytest.mark.parametrize("response_field", ["llm_response", "custom_response"])
@pytest.mark.parametrize("collision_suffix", ["", "_model", "_usage"])
def test_multi_query_operational_collision_is_refused(response_field: str, collision_suffix: str) -> None:
    """A structured name the transform's own operational write would overwrite is a config error."""
    from elspeth.plugins.infrastructure.config_base import PluginConfigError
    from elspeth.plugins.transforms.llm.transform import LLMTransform

    suffix = f"{response_field}{collision_suffix}"
    config = _make_config(
        response_field=response_field,
        schema={"mode": "flexible", "fields": ["text: str"]},
        queries={
            "quality": {
                "input_fields": {"text": "text"},
                "output_fields": [{"suffix": suffix, "type": "integer"}, {"suffix": "answer", "type": "integer"}],
            }
        },
    )
    with pytest.raises(PluginConfigError, match="collides with the transform's own response/operational fields"):
        LLMTransform(config)


@pytest.mark.parametrize("operational_last", [False, True])
def test_multi_query_cross_query_operational_overlap_is_refused_in_either_order(operational_last: bool) -> None:
    """A structured name equal to another query's operational field is refused, whatever the query order."""
    from elspeth.plugins.infrastructure.config_base import PluginConfigError
    from elspeth.plugins.transforms.llm.transform import LLMTransform

    queries = {
        "quality": {"input_fields": {"text": "text"}, "output_fields": [{"suffix": "detail_llm_response", "type": "integer"}]},
        "quality_detail": {"input_fields": {"text": "text"}},
    }
    if not operational_last:
        queries = dict(reversed(tuple(queries.items())))
    with pytest.raises(PluginConfigError, match="quality_detail_llm_response"):
        LLMTransform(_make_config(schema={"mode": "flexible", "fields": ["text: str"]}, queries=queries))


def _make_config(*, provider: str = "azure", **overrides: Any) -> dict[str, Any]:
    """Build minimal valid LLMTransform config."""
    base: dict[str, Any] = {
        "provider": provider,
        "prompt_template": "Classify: {{ row.text }}",
        "schema": DYNAMIC_SCHEMA,
        "required_input_fields": ["text"],
    }
    if provider == "azure":
        base.update(
            deployment_name="gpt-4o",
            endpoint="https://test.openai.azure.com",
            api_key="test-key",
        )
    elif provider == "openrouter":
        base.update(
            model="openai/gpt-4o",
            api_key="test-key",
        )
    elif provider == "bedrock":
        base.update(model="bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0")
    base.update(overrides)
    return base


def _make_multi_query_config(*, provider: str = "azure", **overrides: Any) -> dict[str, Any]:
    """Build LLMTransform config with multi-query specs."""
    config = _make_config(provider=provider, **overrides)
    # Queries bind the template variable ``text_content`` (→ row column
    # ``text``), and queries without an override render the node-level
    # template — so it must interpolate ``row.text_content``, not ``row.text``
    # (the single-query default from _make_config).
    if "prompt_template" not in overrides:
        config["prompt_template"] = "Process this: {{ row.text_content }}"
    config["queries"] = {
        "quality": {
            "input_fields": {"text_content": "text"},
        },
        "relevance": {
            "input_fields": {"text_content": "text"},
        },
    }
    return config


def _make_transform_with_mock_provider(
    config: dict[str, Any] | None = None,
) -> tuple[Any, Mock]:
    """Create an LLMTransform with a mocked provider already set."""
    from elspeth.plugins.transforms.llm.transform import LLMTransform

    transform = LLMTransform(config or _make_config())
    mock_provider = Mock(spec=LLMProvider)
    transform._provider = mock_provider
    return transform, mock_provider


# ---------------------------------------------------------------------------
# Provider dispatch
# ---------------------------------------------------------------------------


def test_multi_query_row_wait_covers_requests_beyond_capacity_retry_budget() -> None:
    from elspeth.plugins.infrastructure.batching.ports import CollectorOutputPort
    from elspeth.plugins.transforms.llm.transform import LLMTransform

    config = _make_multi_query_config(
        provider="openrouter",
        timeout_seconds=90.0,
        max_capacity_retry_seconds=30.0,
        pool_size=1,
    )
    transform = LLMTransform(config)
    transform.connect_output(CollectorOutputPort(), max_pending=1)
    try:
        # Two ordinary sequential requests can outlast the retry-only budget.
        assert transform.batch_wait_timeout >= 2 * config["timeout_seconds"] + config["max_capacity_retry_seconds"]
    finally:
        transform.shutdown_batch_processing()


class TestProviderDispatch:
    """Verify correct provider creation based on provider field."""

    @pytest.mark.parametrize("provider_name", ["azure", "openrouter", "bedrock"])
    def test_pricing_identity_reaches_provider_without_changing_route(self, provider_name: str) -> None:
        from elspeth.plugins.transforms.llm.providers.azure import AzureLLMProvider
        from elspeth.plugins.transforms.llm.providers.bedrock import BedrockLLMProvider
        from elspeth.plugins.transforms.llm.providers.openrouter import OpenRouterLLMProvider
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(_make_config(provider=provider_name, pricing_model="azure/gpt-4o"))
        ctx = _make_ctx()
        ctx.landscape = object()
        transform.on_start(ctx)
        try:
            provider = transform._provider
            assert isinstance(provider, (AzureLLMProvider, OpenRouterLLMProvider, BedrockLLMProvider))
            assert provider._pricing_model == "azure/gpt-4o"
            if isinstance(provider, AzureLLMProvider):
                assert provider._deployment_name == "gpt-4o"
        finally:
            transform.close()

    def test_unknown_provider_raises_with_valid_options(self) -> None:
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        with pytest.raises(ValueError, match="Unknown LLM provider") as exc_info:
            LLMTransform(_make_config(provider="anthropic"))

        # Error message lists valid providers
        assert "azure" in str(exc_info.value)
        assert "openrouter" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Transform properties
# ---------------------------------------------------------------------------


class TestTransformProperties:
    """Verify LLMTransform class attributes and lifecycle."""

    def test_llm_transform_uses_process_row_not_process(self) -> None:
        """LLMTransform extends BatchTransformMixin — process() raises NotImplementedError."""
        from elspeth.plugins.infrastructure.batching import BatchTransformMixin
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        assert issubclass(LLMTransform, BatchTransformMixin)

        transform = LLMTransform(_make_config())
        with pytest.raises(NotImplementedError, match="accept"):
            transform.process(object(), object())  # type: ignore[arg-type]

    def test_llm_transform_requires_runtime_preflight(self) -> None:
        """LLM transforms must opt into engine-time provider checks."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        assert LLMTransform.requires_runtime_preflight is True

    def test_runtime_preflight_delegates_to_provider_with_operation_parent(self) -> None:
        transform, mock_provider = _make_transform_with_mock_provider()
        ctx = make_context()
        ctx.operation_id = "op-runtime-preflight"

        transform.runtime_preflight(ctx)

        mock_provider.runtime_preflight.assert_called_once_with(
            operation_id="op-runtime-preflight",
            model="gpt-4o",
            temperature=None,
            coordination_token=ctx.require_coordination_token(),
        )

    def test_runtime_preflight_wraps_provider_failure(self) -> None:
        transform, mock_provider = _make_transform_with_mock_provider()
        provider_failure = LLMClientError("401 unauthorized", retryable=False)
        mock_provider.runtime_preflight.side_effect = provider_failure
        ctx = make_context()
        ctx.operation_id = "op-runtime-preflight"

        with pytest.raises(RuntimePreflightFailedError, match=r"pre_flight_failed.*401 unauthorized") as exc_info:
            transform.runtime_preflight(ctx)

        assert exc_info.value.__cause__ is provider_failure


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------


class TestErrorClassification:
    """Verify LLM exception types map to correct TransformResult."""

    @pytest.fixture()
    def transform_with_mock_provider(self) -> Any:
        """Create LLMTransform with a mock provider for error testing."""
        transform, mock_provider = _make_transform_with_mock_provider()
        row = _make_row()
        ctx = _make_ctx()
        return transform, mock_provider, row, ctx

    @pytest.mark.parametrize("failure", [RateLimitError("429"), NetworkError("Connection refused"), ServerError("500")])
    def test_an_unanswered_request_ends_as_a_time_limit_of_the_row(self, failure: LLMClientError) -> None:
        """The step waits itself. ``test_service_wait.py`` holds how long."""
        transform, mock_provider = _make_transform_with_mock_provider(_make_config(max_capacity_retry_seconds=1))
        mock_provider.execute_query.side_effect = failure

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error" and result.retryable is False
        assert result.reason["reason"] == "retry_timeout"
        assert result.reason["error_type"] == type(failure).__name__

    def test_error_classification_content_policy_not_retryable(self, transform_with_mock_provider: Any) -> None:
        transform, mock_provider, row, ctx = transform_with_mock_provider
        mock_provider.execute_query.side_effect = ContentPolicyError("Content filtered")

        result = transform._process_row(row, ctx)
        assert result.status == "error"
        assert result.retryable is False

    def test_error_classification_context_length_error(self, transform_with_mock_provider: Any) -> None:
        transform, mock_provider, row, ctx = transform_with_mock_provider
        mock_provider.execute_query.side_effect = ContextLengthError("Context too long")

        result = transform._process_row(row, ctx)
        assert result.status == "error"
        assert result.retryable is False
        assert result.reason is not None
        assert result.reason["reason"] == "context_length_exceeded"

    def test_error_classification_llm_client_error_not_retryable(self, transform_with_mock_provider: Any) -> None:
        transform, mock_provider, row, ctx = transform_with_mock_provider
        mock_provider.execute_query.side_effect = LLMClientError("Bad request", retryable=False)

        result = transform._process_row(row, ctx)
        assert result.status == "error"
        assert result.retryable is False

    def test_configured_address_failure_ends_one_row_and_the_next_row_runs(self) -> None:
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.side_effect = [
            LLMClientError(CONFIGURED_ADDRESS_ERROR, retryable=False),
            LLMClientError("second row failure", retryable=False),
        ]

        first = transform._process_row(_make_row({"text": "first"}), _make_ctx())
        second = transform._process_row(_make_row({"text": "second"}), _make_ctx())

        assert first.status == "error" and first.retryable is False
        assert first.reason == {"reason": "llm_call_failed", "error": CONFIGURED_ADDRESS_ERROR}
        assert second.status == "error"
        assert mock_provider.execute_query.call_count == 2


# ---------------------------------------------------------------------------
# Single-query success path
# ---------------------------------------------------------------------------


class TestSingleQuerySuccess:
    """Verify single-query happy path."""

    def test_shutdown_event_prevents_provider_call(self) -> None:
        """Run cancellation must stop before dispatching a new provider call."""
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="classified as: positive",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        shutdown_event = threading.Event()
        shutdown_event.set()
        ctx = _make_ctx()
        ctx.shutdown_event = shutdown_event

        result = transform._process_row(_make_row(), ctx)

        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "shutdown_requested"
        mock_provider.execute_query.assert_not_called()

    def test_single_query_success_produces_output(self) -> None:
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="classified as: positive",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        assert result.row["llm_response"] == "classified as: positive"
        assert result.row["llm_response_model"] == "gpt-4o"

    def test_blank_required_input_field_fails_before_provider_call(self) -> None:
        """A declared required input field that renders blank is a row fault, not
        permission to ask the model to infer from weaker fields.
        """
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="fabricated answer",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row({"text": "   ", "url": "https://example.invalid"}), _make_ctx())

        assert result.status == "error"
        assert result.retryable is False
        assert result.reason is not None
        assert result.reason["reason"] == "required_input_field_blank"
        assert result.reason["field"] == "text"
        mock_provider.execute_query.assert_not_called()

    @pytest.mark.parametrize("query_mode", ["single", "multi", "ordered"])
    @pytest.mark.parametrize("text", ["", " \t\n"])
    def test_explicit_blank_input_permission_preserves_the_declared_value(self, query_mode: str, text: str) -> None:
        config = _make_config(allow_blank_input_fields=("text",) if query_mode == "ordered" else ["text"])
        if query_mode != "single":
            query = {"name": "review", "input_fields": {"text": "text"}, "template": "Review {{ row.text }}"}
            config["queries"] = [query]
            if query_mode == "ordered":
                config["query_input_mode"] = "ordered"
        else:
            config["prompt_template"] = "Review {{ row.text }}"
        transform, provider = _make_transform_with_mock_provider(config)
        provider.execute_query.return_value = LLMQueryResult(
            content="unavailable", usage=TokenUsage.known(10, 5), model="gpt-4o", finish_reason=FinishReason.STOP
        )
        result = transform._process_row(_make_row({"text": text}), _make_ctx())
        assert result.status == "success", result.reason
        assert result.row is not None and result.row["text"] == text
        provider.execute_query.assert_called_once()
        assert provider.execute_query.call_args.args[0] == [ChatMessage(role="user", content=f"Review {text}")]

    @pytest.mark.parametrize("value", [None, "blank-other"])
    def test_blank_permission_does_not_admit_null_or_another_blank_field(self, value: str | None) -> None:
        config = _make_config(
            prompt_template="Review {{ row.text }} {{ row.other }}",
            required_input_fields=["text", "other"],
            allow_blank_input_fields=["text"],
        )
        transform, provider = _make_transform_with_mock_provider(config)
        row = _make_row({"text": value if value is None else "", "other": "present" if value is None else " "})
        result = transform._process_row(row, _make_ctx())
        assert result.status == "error" and result.retryable is False
        assert result.reason is not None and result.reason["reason"] == "required_input_field_blank"
        assert result.reason["field"] == ("text" if value is None else "other")
        provider.execute_query.assert_not_called()

    @pytest.mark.parametrize("required", [None, [], ["text"]])
    def test_blank_permission_cannot_expand_template_visibility(self, required: list[str] | None) -> None:
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        with pytest.raises(PluginConfigError, match=r"allow_blank_input_fields.*required_input_fields"):
            LLMTransform(_make_config(required_input_fields=required, allow_blank_input_fields=["other"]))

    def test_blank_permission_keeps_field_presence_types_and_input_checks(self) -> None:
        transform, provider = _make_transform_with_mock_provider(
            _make_config(
                schema={"mode": "flexible", "fields": ["text: str"]},
                allow_blank_input_fields=["text"],
                input_checks=[{"name": "other_requirement", "expression": "False"}],
            )
        )
        for invalid in ({}, {"text": None}, {"text": 7}):
            with pytest.raises(ValidationError):
                transform.input_schema.model_validate(invalid, strict=True)
        transform.input_schema.model_validate({"text": " "}, strict=True)
        result = transform._process_row(_make_row({"text": " "}), _make_ctx())
        assert result.status == "error"
        assert result.reason == {"reason": "validation_failed", "operation": "other_requirement", "error_type": "input_check_false"}
        provider.execute_query.assert_not_called()

    def test_blank_permissions_are_snapshotted_before_processing(self) -> None:
        transform, provider = _make_transform_with_mock_provider()
        transform._config.allow_blank_input_fields.append("text")
        result = transform._process_row(_make_row({"text": " "}), _make_ctx())
        assert result.status == "error" and result.reason["reason"] == "required_input_field_blank"
        provider.execute_query.assert_not_called()

    @pytest.mark.parametrize("permission", ["text", {"text": True}, {"text"}, True, None, [1], [" text"], ["text", "text"]])
    def test_blank_permissions_reject_ambiguous_names_or_containers(self, permission: object) -> None:
        from elspeth.plugins.infrastructure.config_base import PluginConfigError

        with pytest.raises(PluginConfigError, match="allow_blank_input_fields"):
            _make_transform_with_mock_provider(_make_config(allow_blank_input_fields=permission))

    @pytest.mark.parametrize("image_field", ["image_ref", "image_format"])
    def test_blank_permission_cannot_be_granted_by_an_image_only_declaration(self, image_field: str) -> None:
        from elspeth.plugins.infrastructure.config_base import PluginConfigError

        with pytest.raises(PluginConfigError, match=r"allow_blank_input_fields.*required_input_fields"):
            _make_transform_with_mock_provider(
                _make_config(
                    image_inputs=[{"field": "image_ref", "format_field": "image_format"}],
                    allow_blank_input_fields=[image_field],
                )
            )

    @pytest.mark.parametrize(("multi_query", "template_name"), [(False, "score"), (True, "score"), (True, "RecordedScore")])
    def test_required_nullable_input_reaches_provider_as_null(self, template_name: str, multi_query: bool) -> None:
        # Declarations use canonical names; explicit query bindings may expose
        # a different template variable without changing the source field.
        config = _make_config(prompt_template=f"Review {{{{ row.{template_name} }}}}", required_input_fields=["score"])
        if multi_query:
            config["queries"] = {"review": {"input_fields": {template_name: "score"}, "template": f"Review {{{{ row.{template_name} }}}}"}}
        transform, provider = _make_transform_with_mock_provider(config)
        provider.execute_query.return_value = LLMQueryResult(
            content="reviewed", usage=TokenUsage.known(10, 5), model="gpt-4o", finish_reason=FinishReason.STOP
        )
        row = PipelineRow(
            {"score": None},
            SchemaContract(
                mode="FLEXIBLE",
                fields=(make_field("score", float, original_name="RecordedScore", required=True, source="declared", nullable=True),),
                locked=True,
            ),
        )
        result = transform._process_row(row, _make_ctx())
        assert result.status == "success", result.reason
        assert result.row is not None and result.row["score"] is None
        provider.execute_query.assert_called_once()
        assert provider.execute_query.call_args.args[0] == [ChatMessage(role="user", content="Review None")]

    def test_required_null_guard_resolves_original_name_through_the_owned_contract(self) -> None:
        from elspeth.plugins.transforms.llm.transform import _blank_required_input_result

        contract = SchemaContract(
            mode="FLEXIBLE",
            fields=(make_field("score", float, original_name="RecordedScore", required=True, nullable=True),),
            locked=True,
        )
        row = PipelineRow({"score": None}, contract)
        assert _blank_required_input_result(row, frozenset({"RecordedScore"})) is None
        nonnullable = PipelineRow({"score": None}, replace(contract, fields=(replace(contract.fields[0], nullable=False),)))
        refused = _blank_required_input_result(nonnullable, frozenset({"RecordedScore"}))
        assert refused is not None and refused.status == "error"

    @pytest.mark.parametrize("case", ["nonnullable", "extra", "nullable-blank"])
    def test_null_permission_requires_an_owned_nullable_field(self, case: str) -> None:
        transform, provider = _make_transform_with_mock_provider(
            _make_config(prompt_template="Review {{ row.score }}", required_input_fields=["score"])
        )
        provider.execute_query.return_value = LLMQueryResult(
            content="reviewed", usage=TokenUsage.known(10, 5), model="gpt-4o", finish_reason=FinishReason.STOP
        )
        fields = () if case == "extra" else (make_field("score", str, required=True, nullable=case == "nullable-blank"),)
        row = PipelineRow({"score": " " if case == "nullable-blank" else None}, SchemaContract(mode="FLEXIBLE", fields=fields, locked=True))
        result = transform._process_row(row, _make_ctx())
        assert result.status == "error" and result.retryable is False
        assert result.reason is not None and result.reason["reason"] == "required_input_field_blank"
        provider.execute_query.assert_not_called()

    def test_contract_propagation_single_query(self) -> None:
        """Single-query mode uses propagate_contract on input contract."""
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="result",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        row = _make_row()
        result = transform._process_row(row, _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        # Output row has a contract (propagated from input)
        assert result.row.contract is not None

    def test_contract_propagation_multi_query(self) -> None:
        """Multi-query mode propagates contract with OBSERVED fields from all queries."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        # Multi-query needs a template that works with build_template_context output.
        # input_fields maps {"text_content": "text"}, meaning row["text"] is accessed
        # as row.text_content in the template (PromptTemplate.render wraps context under "row").
        config = _make_config(
            prompt_template="Classify: {{ row.text_content }}",
            queries={
                "quality": {"input_fields": {"text_content": "text"}},
                "relevance": {"input_fields": {"text_content": "text"}},
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"result": "ok"}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        row = _make_row()
        result = transform._process_row(row, _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        # Output row has a contract (propagated from input, includes new fields)
        assert result.row.contract is not None
        # Multi-query adds query-prefixed fields
        assert any(k.startswith("quality_") or k.startswith("relevance_") for k in result.row.to_dict())

    def test_multi_query_success_preserves_original_input_fields(self) -> None:
        """Multi-query success must remain truthful for pass-through input fields."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_multi_query_config(
            provider="azure",
            prompt_template="Classify: {{ row.text_content }}",
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 1}',
            usage=TokenUsage.known(1, 1),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        row = _make_row({"text": "hello", "baseline": "kept"})
        result = transform._process_row(row, _make_ctx())

        assert result.status == "success"
        assert result.row is not None
        assert result.row["baseline"] == "kept"
        assert result.row["text"] == "hello"


class TestInvariantProbeExecution:
    """Focused regressions for the transform-owned invariant probe seam."""

    def test_forward_probe_restores_existing_provider_and_close_remains_safe(self) -> None:
        """The invariant probe must not clobber a provider already attached to the transform."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(LLMTransform.probe_config())
        original_provider = Mock(spec=LLMProvider)
        transform._provider = original_provider

        result = transform.execute_forward_invariant_probe(
            transform.forward_invariant_probe_rows(
                _make_row({"baseline": "kept"}),
            ),
            _make_ctx(),
        )

        assert result.status == "success"
        assert result.row is not None
        assert result.row["baseline"] == "kept"
        assert result.row["llm_probe_text"] == "probe request"
        assert result.row["llm_response"] == "probe response"
        assert transform._provider is original_provider
        original_provider.execute_query.assert_not_called()

        transform.close()
        original_provider.close.assert_called_once()


# ---------------------------------------------------------------------------
# Truncation detection
# ---------------------------------------------------------------------------


class TestTruncationDetection:
    """Verify truncated responses (finish_reason=LENGTH) are errors."""

    def test_truncated_response_returns_error(self) -> None:
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="partial response that got cut",
            usage=TokenUsage.known(10, 500),
            model="gpt-4o",
            finish_reason=FinishReason.LENGTH,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.reason is not None
        # The error reason should indicate truncation
        reason_str = str(result.reason).lower()
        assert "truncat" in reason_str or "length" in reason_str

    def test_content_filtered_single_query_returns_error(self) -> None:
        """Provider content filtering must not be recorded as success."""
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="provider fallback text",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.CONTENT_FILTER,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.row is None
        assert result.reason is not None
        assert result.reason["reason"] == "content_filtered"
        assert result.reason["finish_reason"] == "content_filter"

    def test_tool_calls_finish_reason_raises_for_retry(self) -> None:
        """TOOL_CALLS finish reason must not be treated as successful text output."""
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="some content alongside tool call",
            usage=TokenUsage.known(10, 20),
            model="gpt-4o",
            finish_reason=FinishReason.TOOL_CALLS,
        )

        from elspeth.contracts.generation import MalformedGenerationError

        with pytest.raises(MalformedGenerationError) as caught:
            transform._process_row(_make_row(), _make_ctx())
        assert caught.value.reason == "unexpected_tool_calls"
        assert caught.value.retryable

    def test_missing_finish_reason_accepted_as_success(self) -> None:
        """Absent finish_reason (None) is accepted — provider already validated content.

        The Azure provider legitimately returns finish_reason=None when the SDK
        omits raw_response or choices. Content was validated as non-empty by
        LLMQueryResult.__post_init__. The provider already logged a warning about
        "truncation undetectable". Rejecting every row makes the provider unusable.
        """
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="content with no finish_reason",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=None,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"

    def test_unrecognized_finish_reason_returns_error(self) -> None:
        """Unknown finish reasons must fail closed, not pass through as success."""
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="filtered by new safety system",
            usage=TokenUsage.known(10, 15),
            model="gpt-4o",
            finish_reason=UnrecognizedFinishReason("safety_filter"),
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "unexpected_finish_reason"
        assert result.reason["finish_reason"] == "safety_filter"
        assert result.retryable is False

    def test_multi_query_unrecognized_finish_reason_returns_error(self) -> None:
        """Unknown finish reasons in multi-query mode must also fail closed."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {"input_fields": {"text_content": "text"}},
                "q2": {"input_fields": {"text_content": "text"}},
            },
        )
        transform = LLMTransform(config)

        call_count = [0]

        def mock_execute_query(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            call_count[0] += 1
            if call_count[0] == 2:
                return LLMQueryResult(
                    content="blocked by moderation",
                    usage=TokenUsage.known(10, 15),
                    model="gpt-4o",
                    finish_reason=UnrecognizedFinishReason("moderation"),
                )
            return LLMQueryResult(
                content='{"result": "ok"}',
                usage=TokenUsage.known(10, 20),
                model="gpt-4o",
                finish_reason=FinishReason.STOP,
            )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = mock_execute_query
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "unexpected_finish_reason"  # type: ignore[comparison-overlap]
        assert result.reason["finish_reason"] == "moderation"  # type: ignore[unreachable]
        assert result.reason["query_name"] == "q2"
        assert result.reason["query_index"] == 1


# ---------------------------------------------------------------------------
# Fence stripping
# ---------------------------------------------------------------------------


class TestFenceStripping:
    """Verify markdown code fences are stripped in STANDARD response mode."""

    def test_markdown_json_fences_stripped(self) -> None:
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='```json\n{"result": "positive"}\n```',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        content = result.row["llm_response"]
        # Fences should be stripped — content should NOT start with ```
        assert not content.startswith("```")
        assert "```" not in content

    def test_plain_fences_stripped(self) -> None:
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='```\n{"result": "positive"}\n```',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        content = result.row["llm_response"]
        assert "```" not in content


# ---------------------------------------------------------------------------
# Tracer wiring
# ---------------------------------------------------------------------------


class TestTracerWiring:
    """Verify tracer selection based on config."""

    def test_tracer_is_noop_when_no_tracing_config(self) -> None:
        from elspeth.plugins.transforms.llm.langfuse import NoOpLangfuseTracer
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(_make_config())
        assert isinstance(transform._tracer, NoOpLangfuseTracer)

    def test_tracer_is_active_when_langfuse_configured(self) -> None:
        """When Langfuse is configured and importable, ActiveLangfuseTracer is used."""
        from elspeth.plugins.transforms.llm.langfuse import ActiveLangfuseTracer
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        langfuse_module = SimpleNamespace(Langfuse=_LangfuseClientDouble)

        with patch.dict("sys.modules", {"langfuse": langfuse_module}):
            config = _make_config(
                tracing={
                    "provider": "langfuse",
                    "public_key": "pk-test",
                    "secret_key": "sk-test",
                    "host": "https://langfuse.example.com",
                },
            )
            transform = LLMTransform(config)
            assert isinstance(transform._tracer, ActiveLangfuseTracer)


# ---------------------------------------------------------------------------
# Multi-query partial failure
# ---------------------------------------------------------------------------


class TestTemplateTierPolicy:
    """Template trust tier: structural errors at init, operational errors per-row."""

    def test_per_query_template_syntax_error_raises_at_construction(self) -> None:
        """A syntactically invalid per-query template must fail at construction,
        not be deferred to the first row (structural = Tier 2 init-time validation).

        Since the run-4 P4 compose-parity fix, the failure surfaces even
        earlier — at CONFIG parse (QueryDefinition.validate_template), the
        same gate that already covered options.prompt_template — rather than
        at QueryExecutor init.
        """
        from pydantic import ValidationError as PydanticValidationError

        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_multi_query_config()
        config["queries"]["quality"]["template"] = "{% if unclosed"

        with pytest.raises((PluginConfigError, PydanticValidationError), match="Invalid Jinja2 template in queries entry"):
            LLMTransform(config)

    def test_valid_per_query_template_override_compiles_at_init(self) -> None:
        """Valid per-query templates are pre-compiled — no re-parsing at render time."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_multi_query_config()
        config["queries"]["quality"]["template"] = "Custom: {{ row.text_content }}"
        # Should construct without error
        transform = LLMTransform(config)

        # Strategy should have pre-compiled template
        strategy = transform._strategy
        assert "_query_templates" in dir(strategy)
        assert "quality" in strategy._query_templates

    def test_pre_compiled_per_query_template_renders_correctly(self) -> None:
        """Pre-compiled per-query template must actually be used at execution time,
        producing different rendered output than the config-level template."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Default: {{ row.text_content }}",
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "template": "Custom: {{ row.text_content }}",
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="result",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"

        # Verify the custom per-query template was used, not the default
        call_messages = mock_provider.execute_query.call_args.args[0]
        assert call_messages == [ChatMessage(role="user", content="Custom: hello")]

    def test_render_undefined_variable_is_row_error_not_structural(self) -> None:
        """A render-time UndefinedError must produce TransformResult.error,
        not propagate as an exception (operational = per-row quarantine)."""
        config = _make_config(
            prompt_template="{{ row.nonexistent_field }}",
            required_input_fields=[],
        )
        transform, _mock_provider = _make_transform_with_mock_provider(config)
        row = _make_row({"text": "hello"})
        ctx = _make_ctx()

        result = transform._process_row(row, ctx)
        assert result.status == "error"
        assert result.reason["reason"] == "template_rendering_failed"

    def test_render_error_reason_names_no_row_value(self) -> None:
        """A lookup key computed from the row never reaches the reason (RAG-F1).

        Before the shared renderer the reason quoted Jinja: ``Undefined
        variable: '...PipelineRow object' has no attribute 'SENTINEL-llm-2b9d'``.
        """
        config = _make_config(prompt_template="{{ row[row.k] }}", required_input_fields=[])
        transform, mock_provider = _make_transform_with_mock_provider(config)

        result = transform._process_row(_make_row({"text": "hello", "k": "SENTINEL-llm-2b9d"}), _make_ctx())

        assert result.status == "error"
        assert result.reason == {
            "reason": "template_rendering_failed",
            "error": ("Undefined variable: the row has no field <a key the template does not spell out>"),
            "template_hash": transform._template.template_hash,
        }
        mock_provider.execute_query.assert_not_called()

    def test_multi_query_render_error_reason_names_no_row_value(self) -> None:
        """The per-query template path renders through the same value-free renderer."""
        config = _make_multi_query_config(required_input_fields=[])
        config["queries"] = {
            "quality": {"input_fields": {"text_content": "text", "key": "k"}, "template": "{{ row[row.key] }}"},
        }
        transform, mock_provider = _make_transform_with_mock_provider(config)

        result = transform._process_row(_make_row({"text": "hello", "k": "SENTINEL-llm-mq-6a0c"}), _make_ctx())

        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "template_rendering_failed"
        assert result.reason["error"] == "Undefined variable: 'dict object' has no attribute <a key the template does not spell out>"
        mock_provider.execute_query.assert_not_called()


class TestMultiQueryPartialFailure:
    """Verify multi-query atomicity — partial failure discards all results."""

    def test_multi_query_partial_failure_discards_successful_results(self) -> None:
        """4 queries, query 3 fails → ALL results discarded, error has details."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform, MultiQueryStrategy

        config = _make_config(prompt_template="Classify: {{ row.text_content }}")
        config["queries"] = {
            "q1": {"input_fields": {"text_content": "text"}},
            "q2": {"input_fields": {"text_content": "text"}},
            "q3": {"input_fields": {"text_content": "text"}},
            "q4": {"input_fields": {"text_content": "text"}},
        }
        transform = LLMTransform(config)
        assert isinstance(transform._strategy, MultiQueryStrategy)

        # Mock provider: queries 1,2 succeed, query 3 fails, query 4 would succeed
        call_count = [0]

        def mock_execute_query(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            call_count[0] += 1
            if call_count[0] == 3:
                raise LLMClientError("Bad response for query 3", retryable=False)
            return LLMQueryResult(
                content=f'{{"result": "success_{call_count[0]}"}}',
                usage=TokenUsage.known(10, 5),
                model="gpt-4o",
                finish_reason=FinishReason.STOP,
            )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = mock_execute_query
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"

        # Error reason must include: (a) which query failed (name + index),
        # (b) failure detail, (c) how many queries succeeded but were discarded
        assert result.reason is not None
        assert result.reason["failed_query_name"] == "q3"
        assert result.reason["failed_query_index"] == 2  # 0-indexed
        assert result.reason["discarded_successful_queries"] == 2
        assert "Bad response for query 3" in result.reason["error"]

        # No output data should exist
        assert result.row is None

    def test_multi_query_content_filter_discards_successful_results(self) -> None:
        """A content-filtered query must fail the whole multi-query row."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {"input_fields": {"text_content": "text"}},
                "q2": {"input_fields": {"text_content": "text"}},
            },
        )
        transform = LLMTransform(config)

        call_count = [0]

        def mock_execute_query(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            call_count[0] += 1
            if call_count[0] == 2:
                return LLMQueryResult(
                    content="provider fallback text",
                    usage=TokenUsage.known(10, 5),
                    model="gpt-4o",
                    finish_reason=FinishReason.CONTENT_FILTER,
                )
            return LLMQueryResult(
                content='{"result": "success_1"}',
                usage=TokenUsage.known(10, 5),
                model="gpt-4o",
                finish_reason=FinishReason.STOP,
            )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = mock_execute_query
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.row is None
        assert result.reason is not None
        assert result.reason["reason"] == "content_filtered"
        assert result.reason["query_name"] == "q2"
        assert result.reason["query_index"] == 1


# ---------------------------------------------------------------------------
# Multi-query JSON parsing and field extraction
# ---------------------------------------------------------------------------


class TestMultiQueryJSONExtraction:
    """Verify multi-query JSON parsing and field extraction when output_fields configured."""

    def test_per_query_template_override_inherits_lookup_context(self) -> None:
        """Per-query template overrides should retain shared lookup data."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        lookup = {"labels": {"base": "BASE", "q1": "OVERRIDE"}}
        config = _make_config(
            prompt_template="Base {{ lookup.labels.base }}: {{ row.text_content }}",
            lookup=lookup,
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "template": "Override {{ lookup.labels.q1 }}: {{ row.text_content }}",
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="override result",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        assert result.row["q1_llm_response"] == "override result"
        call_messages = mock_provider.execute_query.call_args.args[0]
        assert call_messages == [ChatMessage(role="user", content="Override OVERRIDE: hello")]

    def test_per_query_template_override_preserves_lookup_audit_metadata(self) -> None:
        """Per-query template overrides should keep lookup provenance fields."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Base {{ lookup.labels.base }}: {{ row.text_content }}",
            lookup={"labels": {"base": "BASE", "q1": "OVERRIDE"}},
            lookup_source="prompts/lookups.yaml",
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "template": "Override {{ lookup.labels.q1 }}: {{ row.text_content }}",
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="override result",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        # Audit metadata (lookup_hash, lookup_source) travels via success_reason, not output row
        assert result.success_reason is not None
        metadata = result.success_reason["metadata"]
        assert metadata["q1_llm_response_lookup_hash"] is not None
        assert metadata["q1_llm_response_lookup_source"] == "prompts/lookups.yaml"

    def test_output_fields_extracts_typed_fields_from_json(self) -> None:
        """When output_fields is configured, JSON is parsed and fields extracted."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "quality": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [
                        {"suffix": "score", "type": "integer"},
                        {"suffix": "label", "type": "string"},
                    ],
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 85, "label": "high quality"}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        output = result.row.to_dict()
        # Extracted typed fields
        assert output["quality_score"] == 85
        assert output["quality_label"] == "high quality"
        # Raw content also stored for audit
        assert output["quality_llm_response"] == '{"score": 85, "label": "high quality"}'

    def test_output_fields_missing_field_returns_error(self) -> None:
        """When a declared field is missing from LLM JSON response, return error."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [
                        {"suffix": "score", "type": "integer"},
                        {"suffix": "missing_field", "type": "string"},
                    ],
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            call_id="structured-call",
            content='{"score": 42}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "missing_output_field"
        assert result.reason["field"] == "missing_field"
        # The response's own keys are external content: never listed (C3).
        assert "available_fields" not in result.reason

    def test_output_fields_json_parse_failure_returns_error(self) -> None:
        """When LLM returns invalid JSON and output_fields expects JSON, return error."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [{"suffix": "score", "type": "integer"}],
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            call_id="structured-call",
            content="not valid json at all",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "json_parse_failed"
        assert result.reason["query_name"] == "q1"

    def test_output_fields_json_array_returns_error(self) -> None:
        """When LLM returns a JSON array instead of object, return structured error."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [{"suffix": "score", "type": "integer"}],
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            call_id="structured-call",
            content="[1, 2, 3]",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "invalid_json_type"
        assert result.reason["expected"] == "object"
        assert result.reason["actual"] == "list"

    def test_no_output_fields_stores_raw_content(self) -> None:
        """When output_fields is None, raw content stored (current behavior)."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Classify: {{ row.text_content }}",
            queries={
                "q1": {"input_fields": {"text_content": "text"}},
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="just plain text",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        assert result.row["q1_llm_response"] == "just plain text"


# ---------------------------------------------------------------------------
# Multi-query context length error
# ---------------------------------------------------------------------------


class TestMultiQueryContextLength:
    """Verify ContextLengthError in multi-query returns specific reason."""

    def test_context_length_error_returns_specific_reason(self) -> None:
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {"input_fields": {"text_content": "text"}},
                "q2": {"input_fields": {"text_content": "text"}},
            },
        )
        transform = LLMTransform(config)
        call_count = [0]

        def mock_execute(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            call_count[0] += 1
            if call_count[0] == 2:
                raise ContextLengthError("Context too long for q2")
            return LLMQueryResult(
                content="ok",
                usage=TokenUsage.known(10, 5),
                model="gpt-4o",
                finish_reason=FinishReason.STOP,
            )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = mock_execute
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.retryable is False
        assert result.reason is not None
        assert result.reason["reason"] == "context_length_exceeded"
        assert result.reason["failed_query_name"] == "q2"
        assert result.reason["discarded_successful_queries"] == 1


# ---------------------------------------------------------------------------
# Template rendering failure
# ---------------------------------------------------------------------------


class TestTemplateRendering:
    """Verify template rendering errors return error results."""

    def test_template_error_returns_error_result(self) -> None:
        transform, _ = _make_transform_with_mock_provider()

        # Row missing required 'text' field → template rendering fails
        row = _make_row({"other_field": "hello"})
        ctx = _make_ctx()

        result = transform._process_row(row, ctx)
        assert result.status == "error"
        assert result.reason is not None
        assert "template" in str(result.reason).lower()


# ---------------------------------------------------------------------------
# Bug fix: NaN/Infinity rejection in multi-query JSON parsing
# ---------------------------------------------------------------------------


class TestMultiQueryNonFiniteRejection:
    """Bug #5: json.loads() without parse_constant accepts NaN/Infinity.

    Multi-query JSON parsing at transform.py:413 uses bare json.loads(content),
    which accepts Python's non-standard NaN, Infinity, -Infinity. These values
    break RFC 8785 canonical JSON hashing downstream and violate audit integrity.

    The correct pattern (used in validation.py:78 and openrouter.py:203) passes
    parse_constant=reject_nonfinite_constant to reject non-finite values at the
    Tier 3 boundary.
    """

    def _make_structured_query_transform(self) -> tuple[Any, Mock]:
        """Create a multi-query transform with output_fields (JSON parsing path)."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [{"suffix": "score", "type": "number"}],
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        transform._provider = mock_provider
        return transform, mock_provider

    def test_nan_in_json_response_rejected(self) -> None:
        """LLM response containing NaN must be rejected, not silently accepted."""
        transform, mock_provider = self._make_structured_query_transform()
        mock_provider.execute_query.return_value = LLMQueryResult(
            call_id="structured-call",
            content='{"score": NaN}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "json_parse_failed"

    def test_infinity_in_json_response_rejected(self) -> None:
        """LLM response containing Infinity must be rejected."""
        transform, mock_provider = self._make_structured_query_transform()
        mock_provider.execute_query.return_value = LLMQueryResult(
            call_id="structured-call",
            content='{"score": Infinity}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "json_parse_failed"

    def test_negative_infinity_in_json_response_rejected(self) -> None:
        """LLM response containing -Infinity must be rejected."""
        transform, mock_provider = self._make_structured_query_transform()
        mock_provider.execute_query.return_value = LLMQueryResult(
            call_id="structured-call",
            content='{"score": -Infinity}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "json_parse_failed"

    def test_valid_json_still_accepted(self) -> None:
        """Finite values in JSON must still parse successfully (no regression)."""
        transform, mock_provider = self._make_structured_query_transform()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 3.14}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        assert result.row["q1_score"] == pytest.approx(3.14)


# ---------------------------------------------------------------------------
# Bug fix: Hardcoded limiter name
# ---------------------------------------------------------------------------


class TestLimiterDispatch:
    """Bug #1: on_start() always requests 'azure_openai' limiter.

    The consolidated transform hardcodes get_limiter("azure_openai") regardless
    of the configured provider. OpenRouter pipelines should get the 'openrouter'
    limiter with potentially different rate limit settings.
    """

    def test_azure_provider_gets_azure_openai_limiter(self) -> None:
        """Azure config should request the 'azure_openai' limiter."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(_make_config(provider="azure"))

        mock_registry = _RegistryDouble()

        ctx = _make_ctx()
        ctx.landscape = object()
        ctx.rate_limit_registry = mock_registry
        ctx.telemetry_emit = lambda event: None

        transform.on_start(ctx)

        mock_registry.get_limiter.assert_called_once_with("azure_openai")

    def test_openrouter_provider_gets_openrouter_limiter(self) -> None:
        """OpenRouter config should request the 'openrouter' limiter, not 'azure_openai'."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(_make_config(provider="openrouter"))

        mock_registry = _RegistryDouble()

        ctx = _make_ctx()
        ctx.landscape = object()
        ctx.rate_limit_registry = mock_registry
        ctx.telemetry_emit = lambda event: None

        transform.on_start(ctx)

        mock_registry.get_limiter.assert_called_once_with("openrouter")

    def test_bedrock_provider_gets_bedrock_limiter(self) -> None:
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(_make_config(provider="bedrock"))
        mock_registry = _RegistryDouble()
        ctx = _make_ctx()
        ctx.landscape = object()
        ctx.rate_limit_registry = mock_registry
        ctx.telemetry_emit = lambda event: None

        transform.on_start(ctx)

        mock_registry.get_limiter.assert_called_once_with("bedrock")


# ---------------------------------------------------------------------------
# Bug fix: Multi-query declared_output_fields missing prefixed fields
# ---------------------------------------------------------------------------


class TestMultiQueryDeclaredOutputFields:
    """Bug #4: declared_output_fields only declares unprefixed single-query fields.

    Multi-query mode emits prefixed fields like 'quality_llm_response',
    'quality_score', etc. but these aren't declared in declared_output_fields,
    so TransformExecutor can't detect input/output name collisions.
    """

    def test_single_query_declares_base_output_fields(self) -> None:
        """Baseline: single-query mode declares unprefixed fields correctly."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(_make_config())
        # Should include response field and metadata
        assert "llm_response" in transform.declared_output_fields
        assert "llm_response_usage" in transform.declared_output_fields
        assert "llm_response_model" in transform.declared_output_fields

    def test_multi_query_declares_prefixed_content_fields(self) -> None:
        """Multi-query mode must declare query-prefixed content fields."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Classify: {{ row.text_content }}",
            queries={
                "quality": {"input_fields": {"text_content": "text"}},
                "relevance": {"input_fields": {"text_content": "text"}},
            },
        )
        transform = LLMTransform(config)

        # Must include prefixed content fields
        assert "quality_llm_response" in transform.declared_output_fields
        assert "relevance_llm_response" in transform.declared_output_fields

    def test_multi_query_declares_prefixed_metadata_fields(self) -> None:
        """Multi-query mode must declare query-prefixed metadata fields."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Classify: {{ row.text_content }}",
            queries={
                "quality": {"input_fields": {"text_content": "text"}},
            },
        )
        transform = LLMTransform(config)

        # Must include prefixed operational metadata (usage, model)
        assert "quality_llm_response_usage" in transform.declared_output_fields
        assert "quality_llm_response_model" in transform.declared_output_fields
        # Audit fields (template_hash etc.) travel via success_reason, not output row
        assert "quality_llm_response_template_hash" not in transform.declared_output_fields

    def test_multi_query_declares_extracted_output_fields(self) -> None:
        """When output_fields are configured, their prefixed names must be declared."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "quality": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [
                        {"suffix": "score", "type": "integer"},
                        {"suffix": "label", "type": "string"},
                    ],
                },
            },
        )
        transform = LLMTransform(config)

        # Extracted fields must be declared
        assert "quality_score" in transform.declared_output_fields
        assert "quality_label" in transform.declared_output_fields

    def test_multi_query_does_not_declare_unprefixed_single_query_fields(self) -> None:
        """Multi-query mode should NOT declare unprefixed base fields that it doesn't emit."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Classify: {{ row.text_content }}",
            queries={
                "quality": {"input_fields": {"text_content": "text"}},
            },
        )
        transform = LLMTransform(config)

        # Multi-query does NOT emit base "llm_response" — only "quality_llm_response"
        assert "llm_response" not in transform.declared_output_fields


# ---------------------------------------------------------------------------
# Regression: Multi-query _output_schema_config must use prefixed fields
# ---------------------------------------------------------------------------


class TestMultiQueryOutputSchemaConfig:
    """Regression for commit 4c7ca1b9: _output_schema_config must match emission.

    Before the fix, _output_schema_config was built unconditionally with
    unprefixed single-query fields (llm_response, llm_response_model, etc.)
    even when multi-query mode emits only prefixed fields (quality_llm_response,
    relevance_llm_response, etc.). This caused DAG contract propagation to
    advertise wrong field names, leading to false missing-field validation
    failures or incorrect contract metadata for downstream transforms.
    """

    def test_multi_query_guaranteed_fields_are_prefixed(self) -> None:
        """_output_schema_config.guaranteed_fields must contain query-prefixed names."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(
            _make_config(
                prompt_template="Classify: {{ row.text_content }}",
                queries={
                    "quality": {"input_fields": {"text_content": "text"}},
                    "relevance": {"input_fields": {"text_content": "text"}},
                },
            )
        )

        assert transform._output_schema_config is not None
        assert transform._output_schema_config.guaranteed_fields is not None
        guaranteed = set(transform._output_schema_config.guaranteed_fields)
        assert "quality_llm_response" in guaranteed
        assert "quality_llm_response_usage" in guaranteed
        assert "quality_llm_response_model" in guaranteed
        assert "relevance_llm_response" in guaranteed
        assert "relevance_llm_response_usage" in guaranteed
        assert "relevance_llm_response_model" in guaranteed

    def test_multi_query_schema_config_has_no_audit_fields(self) -> None:
        """_output_schema_config.audit_fields is not set for multi-query.

        Audit fields now travel via success_reason["metadata"], not the output row.
        """
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(
            _make_config(
                prompt_template="Classify: {{ row.text_content }}",
                queries={
                    "quality": {"input_fields": {"text_content": "text"}},
                },
            )
        )

        # audit_fields should be None or empty — no audit fields in SchemaConfig
        assert transform._output_schema_config is not None
        audit_fields = transform._output_schema_config.audit_fields
        assert audit_fields is None or len(audit_fields) == 0

    def test_multi_query_schema_config_excludes_unprefixed_fields(self) -> None:
        """Multi-query _output_schema_config must NOT contain unprefixed single-query fields.

        This is the exact regression guard: the old code built _output_schema_config
        once with unprefixed fields and never updated it for multi-query.
        """
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(
            _make_config(
                prompt_template="Classify: {{ row.text_content }}",
                queries={
                    "quality": {"input_fields": {"text_content": "text"}},
                },
            )
        )

        assert transform._output_schema_config is not None
        assert transform._output_schema_config.guaranteed_fields is not None
        guaranteed = set(transform._output_schema_config.guaranteed_fields)

        # Unprefixed single-query fields must NOT appear
        assert "llm_response" not in guaranteed
        assert "llm_response_usage" not in guaranteed
        assert "llm_response_model" not in guaranteed
        assert "llm_response_template_hash" not in guaranteed

    def test_multi_query_output_schema_has_prefixed_model_fields(self) -> None:
        """Pydantic output_schema model must include prefixed fields for explicit schemas."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(
            _make_config(
                prompt_template="Classify: {{ row.text_content }}",
                schema={"mode": "flexible", "fields": ["text: str"]},
                queries={
                    "quality": {"input_fields": {"text_content": "text"}},
                },
            )
        )

        model_fields = set(transform.output_schema.model_fields)
        assert "quality_llm_response" in model_fields
        assert "quality_llm_response_usage" in model_fields
        # Unprefixed must NOT appear
        assert "llm_response" not in model_fields

    def test_single_query_schema_config_uses_unprefixed_fields(self) -> None:
        """Baseline: single-query _output_schema_config uses unprefixed field names."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(_make_config())

        assert transform._output_schema_config is not None
        assert transform._output_schema_config.guaranteed_fields is not None
        guaranteed = set(transform._output_schema_config.guaranteed_fields)
        assert "llm_response" in guaranteed
        assert "llm_response_usage" in guaranteed
        assert "llm_response_model" in guaranteed

    def test_schema_config_consistent_with_declared_output_fields(self) -> None:
        """All guaranteed fields in _output_schema_config must appear in declared_output_fields."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(
            _make_config(
                prompt_template="Classify: {{ row.text_content }}",
                queries={
                    "quality": {"input_fields": {"text_content": "text"}},
                    "relevance": {"input_fields": {"text_content": "text"}},
                },
            )
        )

        assert transform._output_schema_config is not None
        assert transform._output_schema_config.guaranteed_fields is not None
        # audit_fields no longer set for multi-query (audit goes to success_reason)
        schema_fields = set(transform._output_schema_config.guaranteed_fields)
        declared = transform.declared_output_fields

        # Every field advertised in schema config must be in declared_output_fields
        missing = schema_fields - declared
        assert not missing, f"Fields in _output_schema_config but not declared_output_fields: {missing}"

    def test_multi_query_with_output_fields_in_schema_config(self) -> None:
        """Extracted output_fields (e.g., score, label) must appear in guaranteed_fields."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(
            _make_config(
                prompt_template="Evaluate: {{ row.text_content }}",
                queries={
                    "quality": {
                        "input_fields": {"text_content": "text"},
                        "output_fields": [
                            {"suffix": "score", "type": "integer"},
                            {"suffix": "label", "type": "string"},
                        ],
                    },
                },
            )
        )

        assert transform._output_schema_config is not None
        assert transform._output_schema_config.guaranteed_fields is not None
        guaranteed = set(transform._output_schema_config.guaranteed_fields)
        assert "quality_score" in guaranteed
        assert "quality_label" in guaranteed

    def test_multi_query_output_schema_includes_extracted_output_fields(self) -> None:
        """Pydantic output_schema must include extracted output_fields for Phase 2 compatibility.

        Bug: _build_multi_query_output_schema only adds LLM metadata fields (usage,
        model, etc.) but omits structured output_fields (score, label). This means
        guaranteed_fields advertises fields the Pydantic schema doesn't have, causing
        Phase 2 type compatibility checks to fail for valid pipelines.
        """
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(
            _make_config(
                prompt_template="Evaluate: {{ row.text_content }}",
                schema={"mode": "flexible", "fields": ["text: str"]},
                queries={
                    "quality": {
                        "input_fields": {"text_content": "text"},
                        "output_fields": [
                            {"suffix": "score", "type": "integer"},
                            {"suffix": "label", "type": "string"},
                        ],
                    },
                },
            )
        )

        model_fields = set(transform.output_schema.model_fields)

        # Extracted output_fields must appear in the Pydantic model
        assert "quality_score" in model_fields, (
            f"Extracted field 'quality_score' missing from output_schema. Fields present: {sorted(model_fields)}"
        )
        assert "quality_label" in model_fields, (
            f"Extracted field 'quality_label' missing from output_schema. Fields present: {sorted(model_fields)}"
        )

        # LLM metadata fields must also still be present
        assert "quality_llm_response" in model_fields
        assert "quality_llm_response_usage" in model_fields


# ---------------------------------------------------------------------------
# Bug fix: response_format not passed to providers
# ---------------------------------------------------------------------------


class TestResponseFormatPassthrough:
    """Bug #3: Multi-query response_format not passed to provider.execute_query().

    QuerySpec supports response_format (STANDARD/STRUCTURED), but the provider
    call in MultiQueryStrategy doesn't pass it. This means the LLM is never
    asked to output JSON, making JSON parsing unreliable for structured queries.
    """

    def test_structured_response_format_passed_to_provider(self) -> None:
        """When response_format=structured, provider must receive response_format."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            system_prompt="",
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "response_format": "structured",
                    "output_fields": [
                        {"suffix": "score", "type": "integer"},
                    ],
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 42}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        transform._process_row(_make_row(), _make_ctx())

        # Verify response_format was passed to provider
        call_messages = mock_provider.execute_query.call_args.args[0]
        call_kwargs = mock_provider.execute_query.call_args.kwargs
        assert call_messages == [ChatMessage(role="user", content="Evaluate: hello")]
        assert call_kwargs["response_format"] == {
            "type": "json_schema",
            "json_schema": {
                "name": "q1_output",
                "schema": {
                    "type": "object",
                    "properties": {"score": {"type": "integer"}},
                    "required": ["score"],
                },
            },
        }

    @pytest.mark.parametrize("pool_size", [1, 4])
    @pytest.mark.parametrize("system_prompt", [None, "", "Follow the authored rubric exactly."])
    def test_standard_response_format_sends_declared_contract_and_traces_exact_messages(
        self,
        pool_size: int,
        system_prompt: str | None,
    ) -> None:
        """Standard JSON must send every required field/type/enum in both execution modes."""
        from elspeth.plugins.transforms.llm.langfuse import LangfuseTracer
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "quality": {
                    "input_fields": {"text_content": "text"},
                    "response_format": "standard",
                    "output_fields": [
                        {"suffix": "score", "type": "integer"},
                        {"suffix": "label", "type": "enum", "values": ["pass", "fail"]},
                    ],
                },
            },
            pool_size=pool_size,
            **({"system_prompt": system_prompt} if system_prompt is not None else {}),
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 42, "label": "pass"}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        mock_tracer = Mock(spec=LangfuseTracer)
        transform._provider = mock_provider
        transform._tracer = mock_tracer

        try:
            result = transform._process_row(_make_row(), _make_ctx())
        finally:
            if transform._query_executor is not None:
                transform._query_executor.shutdown(wait=True)

        contract_json = (
            '{"properties":{"label":{"enum":["pass","fail"],"type":"string"},'
            '"score":{"type":"integer"}},"required":["score","label"],"type":"object"}'
        )
        augmented_prompt = (
            f"Evaluate: hello\n\nReturn exactly one JSON object matching this required output contract (JSON Schema):\n{contract_json}"
        )
        expected_messages = []
        if system_prompt:
            expected_messages.append(ChatMessage(role="system", content=system_prompt))
        expected_messages.append(ChatMessage(role="user", content=augmented_prompt))

        assert result.status == "success"
        assert result.row is not None
        assert result.row["quality_score"] == 42
        assert result.row["quality_label"] == "pass"
        assert mock_provider.execute_query.call_args.args[0] == expected_messages
        assert mock_provider.execute_query.call_args.kwargs["response_format"] == {"type": "json_object"}

        trace_kwargs = mock_tracer.record_success.call_args.kwargs
        traced_messages = []
        if trace_kwargs["system_prompt"] is not None:
            traced_messages.append(ChatMessage(role="system", content=trace_kwargs["system_prompt"]))
        traced_messages.append(ChatMessage(role="user", content=trace_kwargs["prompt"]))
        assert traced_messages == expected_messages

    @pytest.mark.parametrize("system_prompt", ["", "Follow the authored rubric exactly."])
    @pytest.mark.parametrize(
        ("provider_outcome", "expected_reason"),
        [
            pytest.param(
                ContextLengthError("request exceeds provider context"),
                "context_length_exceeded",
                id="context-length-error",
            ),
            pytest.param(
                ContentPolicyError("provider rejected the request"),
                "multi_query_failed",
                id="llm-client-error",
            ),
            pytest.param(
                LLMQueryResult(
                    content="partial response",
                    usage=TokenUsage.known(10, 5),
                    model="gpt-4o",
                    finish_reason=FinishReason.LENGTH,
                ),
                "response_truncated",
                id="finish-reason-error",
            ),
        ],
    )
    def test_standard_response_format_error_trace_uses_augmented_prompt_without_leaking_it_to_result(
        self,
        system_prompt: str,
        provider_outcome: LLMQueryResult | Exception,
        expected_reason: str,
    ) -> None:
        """Provider failures trace the outbound contract, while row errors stay bounded."""
        from elspeth.plugins.transforms.llm.langfuse import LangfuseTracer
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            system_prompt=system_prompt,
            queries={
                "quality": {
                    "input_fields": {"text_content": "text"},
                    "response_format": "standard",
                    "output_fields": [
                        {"suffix": "score", "type": "integer"},
                        {"suffix": "label", "type": "enum", "values": ["pass", "fail"]},
                    ],
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        if isinstance(provider_outcome, Exception):
            mock_provider.execute_query.side_effect = provider_outcome
        else:
            mock_provider.execute_query.side_effect = [replace(provider_outcome, call_id=f"truncated-{i}") for i in (1, 2)]
        mock_tracer = Mock(spec=LangfuseTracer)
        transform._provider = mock_provider
        transform._tracer = mock_tracer

        ctx = _make_ctx()
        ctx.max_attempts = 2
        result = transform._process_row(_make_row(), ctx)

        assert mock_tracer.record_error.call_count == (2 if expected_reason == "response_truncated" else 1)
        provider_messages = mock_provider.execute_query.call_args.args[0]
        trace_kwargs = mock_tracer.record_error.call_args.kwargs
        traced_messages = []
        if trace_kwargs["system_prompt"] is not None:
            traced_messages.append(ChatMessage(role="system", content=trace_kwargs["system_prompt"]))
        traced_messages.append(ChatMessage(role="user", content=trace_kwargs["prompt"]))
        assert traced_messages == provider_messages
        assert "required output contract" in trace_kwargs["prompt"]
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == expected_reason
        assert "required output contract" not in str(result.reason)

    def test_standard_response_format_passes_json_object(self) -> None:
        """When response_format=standard with output_fields, use json_object mode."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "response_format": "standard",
                    "output_fields": [
                        {"suffix": "score", "type": "integer"},
                    ],
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 42}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        transform._process_row(_make_row(), _make_ctx())

        call_kwargs = mock_provider.execute_query.call_args.kwargs
        assert "response_format" in call_kwargs
        assert call_kwargs["response_format"]["type"] == "json_object"

    def test_no_output_fields_omits_response_format(self) -> None:
        """When no output_fields configured, response_format should not be forced."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Classify: {{ row.text_content }}",
            system_prompt="",
            queries={
                "q1": {"input_fields": {"text_content": "text"}},
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="just plain text",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        transform._process_row(_make_row(), _make_ctx())

        call_messages = mock_provider.execute_query.call_args.args[0]
        call_kwargs = mock_provider.execute_query.call_args.kwargs
        assert call_messages == [ChatMessage(role="user", content="Classify: hello")]
        # No response_format constraint when output_fields is None
        assert call_kwargs.get("response_format") is None


# ---------------------------------------------------------------------------
# Multi-query field type validation
# ---------------------------------------------------------------------------


class TestMultiQueryFieldTypeValidation:
    """Verify output field values are validated against declared types.

    LLM responses are Tier 3 (zero trust). In ResponseFormat.STANDARD mode,
    the API doesn't enforce schema — the LLM can return any JSON types.
    Field type validation is our defense-in-depth at the boundary.
    """

    def _make_typed_query_transform(self, output_fields: list[dict[str, Any]]) -> tuple[Any, Mock]:
        """Create a multi-query transform with specific output_fields config."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": output_fields,
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        transform._provider = mock_provider
        return transform, mock_provider

    def _execute_with_content(self, transform: Any, mock_provider: Mock, content: str) -> Any:
        """Execute _process_row with given LLM response content."""
        mock_provider.execute_query.return_value = LLMQueryResult(
            call_id="structured-call",
            content=content,
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        return transform._process_row(_make_row(), _make_ctx())

    # -- Integer type validation --

    def test_integer_field_rejects_string(self) -> None:
        """String value for integer field must be rejected."""
        transform, provider = self._make_typed_query_transform([{"suffix": "score", "type": "integer"}])
        result = self._execute_with_content(transform, provider, '{"score": "SENTINEL_HIGH"}')
        assert result.status == "error"
        assert result.reason["reason"] == "field_type_mismatch"
        assert result.reason["field"] == "score"
        assert "expected integer" in result.reason["error"]
        # The model's value is external content echoing row data: never in the reason (C3).
        assert "SENTINEL_HIGH" not in repr(result.reason)

    def test_integer_field_rejects_boolean(self) -> None:
        """Boolean value for integer field must be rejected (bool is subclass of int)."""
        transform, provider = self._make_typed_query_transform([{"suffix": "count", "type": "integer"}])
        result = self._execute_with_content(transform, provider, '{"count": true}')
        assert result.status == "error"
        assert result.reason["reason"] == "field_type_mismatch"
        assert "boolean" in result.reason["error"]

    def test_integer_field_accepts_int(self) -> None:
        """Valid integer value must be accepted."""
        transform, provider = self._make_typed_query_transform([{"suffix": "score", "type": "integer"}])
        result = self._execute_with_content(transform, provider, '{"score": 42}')
        assert result.status == "success"
        assert result.row["q1_score"] == 42

    def test_integer_field_accepts_float_with_integer_value(self) -> None:
        """Float with integer value (e.g. 42.0) should be accepted as integer."""
        transform, provider = self._make_typed_query_transform([{"suffix": "score", "type": "integer"}])
        result = self._execute_with_content(transform, provider, '{"score": 42.0}')
        assert result.status == "success"

    # -- Number type validation --

    def test_number_field_rejects_string(self) -> None:
        """String value for number field must be rejected."""
        transform, provider = self._make_typed_query_transform([{"suffix": "score", "type": "number"}])
        result = self._execute_with_content(transform, provider, '{"score": "3.14"}')
        assert result.status == "error"
        assert result.reason["reason"] == "field_type_mismatch"

    def test_number_field_rejects_boolean(self) -> None:
        """Boolean value for number field must be rejected."""
        transform, provider = self._make_typed_query_transform([{"suffix": "score", "type": "number"}])
        result = self._execute_with_content(transform, provider, '{"score": false}')
        assert result.status == "error"
        assert result.reason["reason"] == "field_type_mismatch"

    def test_number_field_accepts_float(self) -> None:
        """Valid float must be accepted for number field."""
        transform, provider = self._make_typed_query_transform([{"suffix": "score", "type": "number"}])
        result = self._execute_with_content(transform, provider, '{"score": 3.14}')
        assert result.status == "success"
        assert result.row["q1_score"] == pytest.approx(3.14)

    def test_number_field_accepts_int(self) -> None:
        """Integer is valid for number field."""
        transform, provider = self._make_typed_query_transform([{"suffix": "score", "type": "number"}])
        result = self._execute_with_content(transform, provider, '{"score": 42}')
        assert result.status == "success"

    # -- String type validation --

    def test_string_field_rejects_integer(self) -> None:
        """Integer value for string field must be rejected."""
        transform, provider = self._make_typed_query_transform([{"suffix": "label", "type": "string"}])
        result = self._execute_with_content(transform, provider, '{"label": 42}')
        assert result.status == "error"
        assert result.reason["reason"] == "field_type_mismatch"

    # -- Boolean type validation --

    def test_boolean_field_rejects_integer(self) -> None:
        """Integer value for boolean field must be rejected."""
        transform, provider = self._make_typed_query_transform([{"suffix": "flag", "type": "boolean"}])
        result = self._execute_with_content(transform, provider, '{"flag": 1}')
        assert result.status == "error"
        assert result.reason["reason"] == "field_type_mismatch"

    def test_boolean_field_accepts_true(self) -> None:
        """Boolean true must be accepted."""
        transform, provider = self._make_typed_query_transform([{"suffix": "flag", "type": "boolean"}])
        result = self._execute_with_content(transform, provider, '{"flag": true}')
        assert result.status == "success"
        assert result.row["q1_flag"] is True

    # -- Enum type validation --

    def test_enum_field_rejects_invalid_value(self) -> None:
        """Enum value not in allowed list must be rejected."""
        transform, provider = self._make_typed_query_transform([{"suffix": "grade", "type": "enum", "values": ["A", "B", "C"]}])
        result = self._execute_with_content(transform, provider, '{"grade": "D"}')
        assert result.status == "error"
        assert result.reason["reason"] == "field_type_mismatch"
        assert "not in allowed values" in result.reason["error"]

    def test_enum_field_rejects_non_string(self) -> None:
        """Non-string value for enum field must be rejected."""
        transform, provider = self._make_typed_query_transform([{"suffix": "grade", "type": "enum", "values": ["A", "B"]}])
        result = self._execute_with_content(transform, provider, '{"grade": 1}')
        assert result.status == "error"
        assert result.reason["reason"] == "field_type_mismatch"

    def test_enum_field_accepts_valid_value(self) -> None:
        """Valid enum value must be accepted."""
        transform, provider = self._make_typed_query_transform([{"suffix": "grade", "type": "enum", "values": ["A", "B", "C"]}])
        result = self._execute_with_content(transform, provider, '{"grade": "B"}')
        assert result.status == "success"
        assert result.row["q1_grade"] == "B"

    # -- Error metadata --

    def test_field_type_error_includes_query_metadata(self) -> None:
        """Type mismatch error must include query name, index, and discarded count."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "first": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [{"suffix": "ok", "type": "string"}],
                },
                "second": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [{"suffix": "score", "type": "integer"}],
                },
            },
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        call_count = [0]

        def mock_execute(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            call_count[0] += 1
            if call_count[0] == 1:
                return LLMQueryResult(
                    call_id="structured-call",
                    content='{"ok": "good"}',
                    usage=TokenUsage.known(10, 5),
                    model="gpt-4o",
                    finish_reason=FinishReason.STOP,
                )
            return LLMQueryResult(
                call_id="structured-call",
                content='{"score": "not_a_number"}',
                usage=TokenUsage.known(10, 5),
                model="gpt-4o",
                finish_reason=FinishReason.STOP,
            )

        mock_provider.execute_query.side_effect = mock_execute
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "field_type_mismatch"
        assert result.reason["query_name"] == "second"
        assert result.reason["query_index"] == 1
        assert result.reason["discarded_successful_queries"] == 1


# ---------------------------------------------------------------------------
# Multi-query execution mode: sequential vs parallel
# ---------------------------------------------------------------------------


class TestMultiQueryExecutionMode:
    """Verify multi-query strategy dispatches to sequential/parallel correctly."""

    def test_pool_size_1_uses_sequential(self) -> None:
        """pool_size=1 (default) runs queries sequentially — no parallel executor."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={"q1": {"input_fields": {"text_content": "text"}}},
            pool_size=1,
        )
        transform = LLMTransform(config)
        # Observable: no query executor created for sequential mode
        assert transform._query_executor is None

    def test_pool_size_gt_1_creates_executor(self) -> None:
        """pool_size > 1 creates a parallel executor for multi-query."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={"q1": {"input_fields": {"text_content": "text"}}},
            pool_size=4,
        )
        transform = LLMTransform(config)
        assert transform._query_executor is not None
        # Clean up
        transform._query_executor.shutdown(wait=True)

    def test_single_query_mode_still_creates_executor_for_batching(self) -> None:
        """Single-query mode with pool_size > 1 creates executor for BatchTransformMixin."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(pool_size=4)
        transform = LLMTransform(config)
        # pool_size > 1 creates executor even in single-query mode
        # (it's used by BatchTransformMixin, not query-level parallelism)
        assert transform._query_executor is not None
        transform._query_executor.shutdown(wait=True)


class TestMultiQuerySequentialRetryBehavior:
    """Verify sequential mode handles retryable errors correctly.

    Bug fix: retryable LLMClientErrors should be returned as error results
    (with retryable=True) instead of being re-raised as exceptions. Re-raising
    causes the engine to retry the entire row, wastefully re-executing
    successful queries.
    """

    def test_transient_retryable_error_absorbed_without_rerunning_successes(self) -> None:
        """A transient retryable error on a later query is absorbed by bounded local retry.

        B3.7: sequential mode no longer bubbles a retryable error back to the
        engine (which would re-run already-successful queries). Instead it
        retries the *failing* query locally with bounded backoff, leaving the
        earlier successful queries untouched. A transient error (one that clears
        on retry) is therefore fully absorbed and the row SUCCEEDS, while the
        successful q1 is executed exactly once — proving the no-wasteful-rerun
        property the engine-level retry could not offer.
        """
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {"input_fields": {"text_content": "text"}},
                "q2": {"input_fields": {"text_content": "text"}},
            },
            pool_size=1,
        )
        transform = LLMTransform(config)
        call_count = [0]
        # Record (query order) of calls: q1 then q2 then q2-retry.
        q2_attempts = [0]

        def mock_execute(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            call_count[0] += 1
            # Fail q2's first attempt only (call #2); its retry (call #3) succeeds.
            if call_count[0] == 2:
                q2_attempts[0] += 1
                raise RateLimitError("Rate limited on q2")
            return LLMQueryResult(
                content="ok",
                usage=TokenUsage.known(10, 5),
                model="gpt-4o",
                finish_reason=FinishReason.STOP,
            )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = mock_execute
        transform._provider = mock_provider

        # Should NOT raise and should NOT divert — the transient failure is
        # absorbed by the bounded local retry, so the row completes successfully.
        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success", f"Expected success after retry absorbed transient error, got {result.status} ({result.reason})"
        # q1 (call 1) + q2 fail (call 2) + q2 retry success (call 3) = 3 calls total;
        # crucially q1 is executed exactly once (no wasteful re-run on q2's retry).
        assert call_count[0] == 3, f"Expected 3 provider calls (q1 once, q2 twice), got {call_count[0]}"
        assert q2_attempts[0] == 1, "q2 should have failed exactly once before its retry succeeded"

    def test_non_retryable_error_returns_error_result(self) -> None:
        """Non-retryable errors still return error TransformResult(retryable=False)."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={"q1": {"input_fields": {"text_content": "text"}}},
            pool_size=1,
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = ContentPolicyError("Content blocked")
        transform._provider = mock_provider

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error"
        assert result.retryable is False


class TestMultiQuerySequentialReasonImmutability:
    """Sequential path must not mutate TransformResult.reason in-place.

    Bug: _execute_sequential line 707 mutates result.reason directly with
    result.reason["discarded_successful_queries"] = query_idx. If the reason
    dict is shared with an already-recorded audit entry, the audit trail
    contains post-hoc mutations — a data integrity violation.

    The parallel path correctly copies with dict(result.reason) first.
    """

    def test_sequential_returned_error_does_not_mutate_original_reason(self) -> None:
        """When _execute_one_query returns TransformResult (not raises), reason must not be mutated.

        Trigger: query 1 succeeds, query 2 returns non-JSON with output_fields configured,
        so _execute_one_query returns TransformResult.error({"reason": "json_parse_failed", ...}).
        Then _execute_sequential adds "discarded_successful_queries" — this must NOT mutate
        the original reason dict.

        We verify by holding a direct reference to the reason dict created inside
        _execute_one_query and checking whether it gets mutated.
        """
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Classify: {{ row.text_content }}",
            queries={
                "q1": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [{"suffix": "category", "type": "string"}],
                },
                "q2": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [{"suffix": "sentiment", "type": "string"}],
                },
            },
            pool_size=1,  # Forces sequential path
        )
        transform = LLMTransform(config)

        call_count = [0]

        def mock_execute(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            call_count[0] += 1
            if call_count[0] == 1:
                return LLMQueryResult(
                    content='{"category": "positive"}',
                    usage=TokenUsage.known(10, 5),
                    model="gpt-4o",
                    finish_reason=FinishReason.STOP,
                )
            # Query 2: non-JSON → json_parse_failed from _execute_one_query
            return LLMQueryResult(
                content="not valid json at all",
                call_id=f"call-{call_count[0]}",
                usage=TokenUsage.known(10, 5),
                model="gpt-4o",
                finish_reason=FinishReason.STOP,
            )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = mock_execute
        transform._provider = mock_provider

        # Capture direct references to reason dicts at TransformResult construction
        # (NOT copies — we want to detect in-place mutation)
        captured_reason_refs: list[dict[str, Any]] = []
        _original_error = TransformResult.error.__func__  # type: ignore[attr-defined]

        def tracking_error(cls, reason, *, retryable=False, context_after=None):
            captured_reason_refs.append(reason)  # Hold direct reference
            return _original_error(cls, reason, retryable=retryable, context_after=context_after)

        with patch.object(TransformResult, "error", classmethod(tracking_error)):
            result = transform._process_row(_make_row(), _make_ctx())

        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "json_parse_failed"
        assert "discarded_successful_queries" in result.reason

        # The KEY assertion: the FIRST reason dict (from _execute_one_query's
        # TransformResult.error call) should NOT have been mutated with
        # "discarded_successful_queries". If it was mutated, that means
        # _execute_sequential modified the original dict in-place instead
        # of making a copy first.
        first_reason_ref = captured_reason_refs[0]
        assert "discarded_successful_queries" not in first_reason_ref, (
            "Original TransformResult.reason was mutated in-place! "
            "Sequential path must copy the dict before adding discarded_successful_queries. "
            f"Original reason dict now contains: {first_reason_ref}"
        )


class TestMultiQueryParallelExecution:
    """Verify parallel execution via PooledExecutor."""

    def test_parallel_all_succeed(self) -> None:
        """All queries succeed in parallel — results merged correctly."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {"input_fields": {"text_content": "text"}},
                "q2": {"input_fields": {"text_content": "text"}},
                "q3": {"input_fields": {"text_content": "text"}},
            },
            pool_size=4,
        )
        transform = LLMTransform(config)
        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="response text",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        transform._provider = mock_provider

        try:
            result = transform._process_row(_make_row(), _make_ctx())
            assert result.status == "success"
            assert result.row is not None
            output = result.row.to_dict()
            assert output["q1_llm_response"] == "response text"
            assert output["q2_llm_response"] == "response text"
            assert output["q3_llm_response"] == "response text"
            assert mock_provider.execute_query.call_count == 3
        finally:
            assert transform._query_executor is not None
            transform._query_executor.shutdown(wait=True)

    def test_parallel_one_fails_non_retryable(self) -> None:
        """One query fails non-retryable in parallel — row fails atomically."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {"input_fields": {"text_content": "text"}},
                "q2": {"input_fields": {"text_content": "text"}},
            },
            pool_size=4,
        )
        transform = LLMTransform(config)
        call_count = [0]

        def mock_execute(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            call_count[0] += 1
            if call_count[0] == 2:
                raise ContentPolicyError("Content blocked for q2")
            return LLMQueryResult(
                content="ok",
                usage=TokenUsage.known(10, 5),
                model="gpt-4o",
                finish_reason=FinishReason.STOP,
            )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = mock_execute
        transform._provider = mock_provider

        try:
            result = transform._process_row(_make_row(), _make_ctx())
            assert result.status == "error"
            assert result.retryable is False
        finally:
            assert transform._query_executor is not None
            transform._query_executor.shutdown(wait=True)

    def test_parallel_with_structured_output(self) -> None:
        """Parallel execution with output_fields — JSON parsed and merged."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "quality": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [
                        {"suffix": "score", "type": "integer"},
                        {"suffix": "label", "type": "string"},
                    ],
                },
                "relevance": {
                    "input_fields": {"text_content": "text"},
                    "output_fields": [
                        {"suffix": "score", "type": "integer"},
                    ],
                },
            },
            pool_size=4,
        )
        transform = LLMTransform(config)

        def mock_execute(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            # Concurrent calls can arrive in either order. Match the response
            # to the output contract in the prompt sent for this query.
            prompt = messages[-1].content
            assert isinstance(prompt, str)
            if '"label"' in prompt:
                return LLMQueryResult(
                    content='{"score": 85, "label": "high"}',
                    usage=TokenUsage.known(10, 5),
                    model="gpt-4o",
                    finish_reason=FinishReason.STOP,
                )
            return LLMQueryResult(
                content='{"score": 72}',
                usage=TokenUsage.known(10, 5),
                model="gpt-4o",
                finish_reason=FinishReason.STOP,
            )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = mock_execute
        transform._provider = mock_provider

        try:
            result = transform._process_row(_make_row(), _make_ctx())
            assert result.status == "success"
            assert result.row is not None
            output = result.row.to_dict()
            assert output["quality_score"] == 85
            assert output["quality_label"] == "high"
            assert output["relevance_score"] == 72
        finally:
            assert transform._query_executor is not None
            transform._query_executor.shutdown(wait=True)

    def test_parallel_error_accumulation_fields(self) -> None:
        """Parallel failure includes failed_queries, discarded count, and total_count."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {"input_fields": {"text_content": "text"}},
                "q2": {"input_fields": {"text_content": "text"}},
                "q3": {"input_fields": {"text_content": "text"}},
            },
            pool_size=4,
        )
        transform = LLMTransform(config)
        call_count = [0]

        def mock_execute(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            call_count[0] += 1
            # q2 (2nd call) fails non-retryable; q1 and q3 succeed
            if call_count[0] == 2:
                raise ContentPolicyError("Blocked content in q2")
            return LLMQueryResult(
                content="ok",
                usage=TokenUsage.known(10, 5),
                model="gpt-4o",
                finish_reason=FinishReason.STOP,
            )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = mock_execute
        transform._provider = mock_provider

        try:
            result = transform._process_row(_make_row(), _make_ctx())
            assert result.status == "error"
            assert result.retryable is False
            assert result.reason is not None
            # Verify the accumulated error fields
            assert "failed_query_name" in result.reason
            assert "failed_query_index" in result.reason
            assert "discarded_successful_queries" in result.reason
            assert "total_count" in result.reason
            assert result.reason["total_count"] == 3
            # failed_queries should list the names of failed queries
            assert "failed_queries" in result.reason
            assert isinstance(result.reason["failed_queries"], list)
        finally:
            assert transform._query_executor is not None
            transform._query_executor.shutdown(wait=True)

    def test_parallel_multiple_queries_fail(self) -> None:
        """When multiple queries fail in parallel, first failure's reason is used."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "q1": {"input_fields": {"text_content": "text"}},
                "q2": {"input_fields": {"text_content": "text"}},
                "q3": {"input_fields": {"text_content": "text"}},
            },
            pool_size=4,
        )
        transform = LLMTransform(config)
        call_count = [0]

        def mock_execute(
            messages,
            *,
            model,
            temperature,
            max_tokens,
            audit_parent: LLMAuditParent,
            response_format=None,
            completion_check=None,
            timing=None,
        ):
            call_count[0] += 1
            # q1 succeeds, q2 and q3 both fail
            if call_count[0] == 1:
                return LLMQueryResult(
                    content="ok",
                    usage=TokenUsage.known(10, 5),
                    model="gpt-4o",
                    finish_reason=FinishReason.STOP,
                )
            raise ContentPolicyError(f"Blocked call {call_count[0]}")

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.side_effect = mock_execute
        transform._provider = mock_provider

        try:
            result = transform._process_row(_make_row(), _make_ctx())
            assert result.status == "error"
            assert result.retryable is False
            assert result.reason is not None
            # failed_queries should contain all failed query names
            assert "failed_queries" in result.reason
            assert len(result.reason["failed_queries"]) == 2
            # discarded_successful_queries = total - failed
            assert result.reason["discarded_successful_queries"] == 1
            assert result.reason["total_count"] == 3
        finally:
            assert transform._query_executor is not None
            transform._query_executor.shutdown(wait=True)

    def test_close_shuts_down_executor(self) -> None:
        """LLMTransform.close() shuts down the query executor."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={"q1": {"input_fields": {"text_content": "text"}}},
            pool_size=4,
        )
        transform = LLMTransform(config)
        assert transform._query_executor is not None

        # Mock provider to avoid on_start dependency
        transform._provider = Mock(spec=LLMProvider)
        transform.close()
        # After close, executor should be shut down (no error = success)


# ---------------------------------------------------------------------------
# _configure_azure_monitor hardening
# ---------------------------------------------------------------------------


class TestConfigureAzureMonitor:
    """Tests for _configure_azure_monitor hardening."""

    @pytest.fixture(autouse=True)
    def _reset_azure_monitor(self) -> Any:
        """Reset module-level idempotency guard before and after each test.

        Using autouse prevents test contamination if a test fails mid-execution —
        the teardown (after yield) always runs regardless of test outcome.
        """
        from elspeth.plugins.transforms.llm.providers.azure import _reset_azure_monitor_state

        _reset_azure_monitor_state()
        yield
        _reset_azure_monitor_state()

    @staticmethod
    def _fake_inference_tracing_module() -> Any:
        """Stand-in azure.ai.inference.tracing module for the instrumentor import."""
        from types import SimpleNamespace

        class _Instrumentor:
            def instrument(self, *, enable_content_recording: bool) -> None:
                del enable_content_recording

        return SimpleNamespace(AIInferenceInstrumentor=_Instrumentor)

    def test_raises_import_error_when_sdk_is_none(self) -> None:
        """_configure_azure_monitor raises ImportError when SDK is None (not installed)."""
        from elspeth.plugins.transforms.llm.providers.azure import _configure_azure_monitor
        from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig

        config = AzureAITracingConfig(connection_string="InstrumentationKey=test")
        with (
            patch(
                "elspeth.plugins.transforms.llm.providers.azure.configure_azure_monitor",
                None,  # Simulate missing SDK: configure_azure_monitor is None
            ),
            pytest.raises(ImportError, match="azure-monitor-opentelemetry is not installed"),
        ):
            _configure_azure_monitor(config)

    def test_real_sdk_typeerror_propagates(self) -> None:
        """Real TypeError from SDK (e.g., bad keyword arg) propagates as crash.

        After replacing the broad except TypeError with an explicit None check,
        a real TypeError from the SDK itself must NOT be caught — it indicates
        an incompatible SDK version or a bug in our call, both of which we
        need to know about immediately.
        """
        import sys

        from elspeth.plugins.transforms.llm.providers.azure import _configure_azure_monitor
        from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig

        config = AzureAITracingConfig(connection_string="InstrumentationKey=test")

        def broken_sdk(**kwargs: Any) -> None:
            raise TypeError("unexpected keyword argument 'enable_live_metrics'")

        # The instrumentor dependency is checked before configure_azure_monitor
        # runs, so it must be present for the SDK call to be reached at all.
        with (
            patch("elspeth.plugins.transforms.llm.providers.azure.configure_azure_monitor", broken_sdk),
            patch.dict(sys.modules, {"azure.ai.inference.tracing": self._fake_inference_tracing_module()}),
            pytest.raises(TypeError, match="unexpected keyword argument"),
        ):
            _configure_azure_monitor(config)

    def test_returns_false_for_non_azure_ai_config(self) -> None:
        """_configure_azure_monitor returns False for non-AzureAITracingConfig.

        Directly tests the isinstance guard at the top of the function,
        rather than relying on indirect coverage through on_start().
        """
        from elspeth.plugins.transforms.llm.providers.azure import _configure_azure_monitor
        from elspeth.plugins.transforms.llm.tracing import TracingConfig

        config = TracingConfig(provider="none")
        result = _configure_azure_monitor(config)
        assert result is False

    def test_idempotency_second_call_returns_true_without_reconfiguring(self) -> None:
        """Second call to _configure_azure_monitor returns True without calling SDK again."""
        import sys

        from elspeth.plugins.transforms.llm.providers.azure import _configure_azure_monitor
        from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig

        config = AzureAITracingConfig(connection_string="InstrumentationKey=test")
        with (
            patch(
                "elspeth.plugins.transforms.llm.providers.azure.configure_azure_monitor",
            ) as mock_sdk,
            patch.dict(sys.modules, {"azure.ai.inference.tracing": self._fake_inference_tracing_module()}),
        ):
            # First call — configures
            result1 = _configure_azure_monitor(config)
            assert result1 is True
            assert mock_sdk.call_count == 1

            # Second call — idempotent, skips SDK
            result2 = _configure_azure_monitor(config)
            assert result2 is True
            assert mock_sdk.call_count == 1  # NOT called again

    def test_idempotency_logs_warning_on_second_call(self) -> None:
        """Second call logs a warning about duplicate initialization."""
        import sys

        from elspeth.plugins.transforms.llm.providers.azure import _configure_azure_monitor
        from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig

        config = AzureAITracingConfig(connection_string="InstrumentationKey=test")
        with (
            patch("elspeth.plugins.transforms.llm.providers.azure.configure_azure_monitor"),
            patch("elspeth.plugins.transforms.llm.providers.azure.logger") as mock_logger,
            patch.dict(sys.modules, {"azure.ai.inference.tracing": self._fake_inference_tracing_module()}),
        ):
            _configure_azure_monitor(config)
            mock_logger.reset_mock()  # Isolate the second call's warning

            _configure_azure_monitor(config)
            # Assert warning was emitted — don't match exact message prose
            mock_logger.warning.assert_called_once()

    def test_failed_first_call_allows_retry(self) -> None:
        """Failed first call (None SDK) does NOT set idempotency flag, allowing recovery.

        If the first call raises ImportError because the SDK is not installed,
        a subsequent call with a working SDK should succeed. The idempotency
        guard must only be set on success.
        """
        from elspeth.plugins.transforms.llm.providers.azure import _configure_azure_monitor
        from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig

        config = AzureAITracingConfig(connection_string="InstrumentationKey=test")

        # First call with None SDK — should raise ImportError
        with (
            patch("elspeth.plugins.transforms.llm.providers.azure.configure_azure_monitor", None),
            pytest.raises(ImportError, match="azure-monitor-opentelemetry is not installed"),
        ):
            _configure_azure_monitor(config)

        # Second call with working SDK — should succeed (not blocked by idempotency)
        import sys

        with (
            patch("elspeth.plugins.transforms.llm.providers.azure.configure_azure_monitor") as mock_sdk,
            patch.dict(sys.modules, {"azure.ai.inference.tracing": self._fake_inference_tracing_module()}),
        ):
            result2 = _configure_azure_monitor(config)
            assert result2 is True
            mock_sdk.assert_called_once()


class TestAzureAITracingSetup:
    """Tests for Azure AI tracing integration in unified LLM transform."""

    def test_langfuse_factory_no_warning_for_azure_ai_config(self) -> None:
        """create_langfuse_tracer returns NoOp without warning for AzureAITracingConfig.

        Azure AI tracing is handled separately in on_start(), so the Langfuse
        factory should not warn about it being 'unrecognized'.
        """
        from elspeth.plugins.transforms.llm.langfuse import NoOpLangfuseTracer, create_langfuse_tracer
        from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig

        config = AzureAITracingConfig(connection_string="InstrumentationKey=test")
        with patch("elspeth.plugins.transforms.llm.langfuse.logger") as mock_logger:
            tracer = create_langfuse_tracer("test_transform", config)
            assert isinstance(tracer, NoOpLangfuseTracer)
            mock_logger.warning.assert_not_called()

    def test_langfuse_factory_returns_noop_for_provider_none(self) -> None:
        """create_langfuse_tracer returns NoOp for TracingConfig(provider='none').

        The documented 'tracing: {provider: none}' setting produces a base
        TracingConfig. The Langfuse factory must not crash on it — it's a
        valid no-op. Unknown providers are rejected by parse_tracing_config()
        at config parse time, so the factory only sees valid configs.
        """
        from elspeth.plugins.transforms.llm.langfuse import NoOpLangfuseTracer, create_langfuse_tracer
        from elspeth.plugins.transforms.llm.tracing import TracingConfig

        config = TracingConfig(provider="none")
        tracer = create_langfuse_tracer("test_transform", config)
        assert isinstance(tracer, NoOpLangfuseTracer)

    def test_azure_ai_tracing_rejected_for_openrouter_provider(self) -> None:
        """azure_ai tracing with openrouter provider raises ValueError at init.

        Azure Monitor auto-instruments the OpenAI SDK. OpenRouter uses httpx
        directly, so Azure AI tracing would silently do nothing.
        """
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            provider="openrouter",
            model="openai/gpt-4o",
            api_key="test-key",
            tracing={"provider": "azure_ai", "connection_string": "InstrumentationKey=test"},
        )
        with pytest.raises(ValueError, match=r"azure_ai tracing.*azure provider"):
            LLMTransform(config)

    def test_azure_ai_tracing_accepted_for_azure_provider(self) -> None:
        """azure_ai tracing with azure provider does not raise."""
        from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            provider="azure",
            tracing={"provider": "azure_ai", "connection_string": "InstrumentationKey=test"},
        )
        # Should not raise
        transform = LLMTransform(config)
        assert transform._tracing_config is not None
        assert isinstance(transform._tracing_config, AzureAITracingConfig)


def _make_lifecycle_ctx() -> SimpleNamespace:
    """Create a lifecycle context double for on_start() tests."""
    ctx = _make_ctx()
    ctx.landscape = object()
    ctx.rate_limit_registry = None
    ctx.telemetry_emit = _CallRecorder()
    ctx.node_id = "node-1"
    ctx.concurrency_config = None
    return ctx


class TestAzureAITracingOnStart:
    """Tests for _configure_azure_monitor() wiring in on_start()."""

    def test_on_start_calls_configure_azure_monitor(self) -> None:
        """on_start configures Azure tracing without duplicate lifecycle logging."""
        from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            provider="azure",
            tracing={
                "provider": "azure_ai",
                "connection_string": "InstrumentationKey=test",
                "enable_content_recording": True,
            },
        )
        transform = LLMTransform(config)
        ctx = _make_lifecycle_ctx()

        with (
            patch(
                "elspeth.plugins.transforms.llm.transform._configure_azure_monitor",
                return_value=True,
            ) as mock_configure,
            patch("elspeth.plugins.transforms.llm.transform.logger") as mock_logger,
        ):
            transform.on_start(ctx)

            mock_configure.assert_called_once()
            call_arg = mock_configure.call_args.args[0]
            assert isinstance(call_arg, AzureAITracingConfig)
            assert call_arg.connection_string == "InstrumentationKey=test"

            mock_logger.info.assert_not_called()

    def test_on_start_propagates_import_error_from_configure(self) -> None:
        """on_start() lets ImportError propagate when _configure_azure_monitor fails."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            provider="azure",
            tracing={"provider": "azure_ai", "connection_string": "InstrumentationKey=test"},
        )
        transform = LLMTransform(config)
        ctx = _make_lifecycle_ctx()

        with (
            patch(
                "elspeth.plugins.transforms.llm.transform._configure_azure_monitor",
                side_effect=ImportError("azure-monitor-opentelemetry is not installed"),
            ),
            pytest.raises(ImportError, match="azure-monitor-opentelemetry is not installed"),
        ):
            transform.on_start(ctx)

    def test_on_start_skips_azure_monitor_for_langfuse(self) -> None:
        """on_start() does NOT call _configure_azure_monitor for Langfuse tracing."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            provider="azure",
            tracing={"provider": "langfuse", "public_key": "pk", "secret_key": "sk", "host": "https://langfuse.example.com"},
        )
        # Langfuse client creation will fail (no real server), but we mock the tracer
        with patch("elspeth.plugins.transforms.llm.transform.create_langfuse_tracer"):
            transform = LLMTransform(config)

        ctx = _make_lifecycle_ctx()
        with patch(
            "elspeth.plugins.transforms.llm.transform._configure_azure_monitor",
        ) as mock_configure:
            transform.on_start(ctx)
            mock_configure.assert_not_called()

    def test_on_start_skips_azure_monitor_when_no_tracing(self) -> None:
        """on_start() does NOT call _configure_azure_monitor when tracing is None."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(provider="azure")
        transform = LLMTransform(config)
        ctx = _make_lifecycle_ctx()

        with patch(
            "elspeth.plugins.transforms.llm.transform._configure_azure_monitor",
        ) as mock_configure:
            transform.on_start(ctx)
            mock_configure.assert_not_called()


# ---------------------------------------------------------------------------
# Bug cluster: LLM transform parallel execution fixes
# ---------------------------------------------------------------------------


class TestFinishReasonAuditTrail:
    """Bug elspeth-393d2459aa: None finish_reason must be distinguishable from
    STOP in the audit trail's success_reason metadata."""

    def test_stop_finish_reason_recorded_in_success_metadata(self) -> None:
        """finish_reason=STOP must appear as 'stop' in success_reason.metadata."""
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="clean response",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"
        assert result.success_reason is not None
        metadata = result.success_reason["metadata"]
        assert metadata["finish_reason"] == "stop"

    def test_none_finish_reason_recorded_as_null_in_success_metadata(self) -> None:
        """finish_reason=None must appear as None in success_reason.metadata,
        making it distinguishable from finish_reason='stop'."""
        transform, mock_provider = _make_transform_with_mock_provider()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="content with absent finish_reason",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=None,
        )

        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "success"
        assert result.success_reason is not None
        metadata = result.success_reason["metadata"]
        assert "finish_reason" in metadata, (
            "success_reason.metadata must include 'finish_reason' so the audit "
            "trail can distinguish absent finish_reason from confirmed STOP"
        )
        assert metadata["finish_reason"] is None

    def test_unrecognized_finish_reason_recorded_as_raw_string(self) -> None:
        """UnrecognizedFinishReason must serialize to its raw string value."""
        from elspeth.plugins.transforms.llm.transform import _serialize_finish_reason

        result = _serialize_finish_reason(UnrecognizedFinishReason("end_turn"))
        assert result == "end_turn"


class TestParallelErrorReasonNotFabricated:
    """Bug elspeth-c00ff79303: parallel error path must not fabricate a reason
    dict when first_result.reason is None — that's a FrameworkBugError."""

    def test_none_reason_in_error_result_raises_framework_bug(self) -> None:
        """TransformResult(status='error', reason=None) from the pool must raise
        FrameworkBugError, not fabricate {'reason': 'multi_query_failed'}."""
        from collections.abc import Callable

        from elspeth.contracts.engine import BufferEntry
        from elspeth.contracts.errors import FrameworkBugError
        from elspeth.plugins.infrastructure.pooling.executor import RowContext
        from elspeth.plugins.transforms.llm.multi_query import QuerySpec
        from elspeth.plugins.transforms.llm.templates import PromptTemplate
        from elspeth.plugins.transforms.llm.transform import MultiQueryStrategy

        # Create a minimal strategy with a fake executor
        mock_executor = _ExecutorDouble()

        query_specs = [
            QuerySpec(name="quality", input_fields=MappingProxyType({"text_content": "text"})),
        ]
        template = PromptTemplate("{{ text_content }}")
        strategy = MultiQueryStrategy(
            query_specs=query_specs,
            template=template,
            row_projection=ALL_FIELDS,
            system_prompt=None,
            system_prompt_source=None,
            model="gpt-4o",
            temperature=0.0,
            max_tokens=100,
            response_field="llm_response",
            align_output_contract=_identity_contract,
            align_output_row_contract=_identity_row,
            apply_declared_output_field_contracts=_identity_contract,
            executor=mock_executor,
        )

        # TransformResult.__post_init__ validates that error results have a reason,
        # so we can't construct one directly with reason=None. Create a valid one
        # and then corrupt it to simulate a future regression or corruption.
        bogus_error_result = TransformResult.error(
            {"reason": "placeholder"},  # type: ignore[typeddict-item]  # throwaway; corrupted to None below
            retryable=False,
        )
        object.__setattr__(bogus_error_result, "reason", None)

        def _fake_execute_batch(
            contexts: list[RowContext],
            process_fn: Callable[[dict[str, Any], str], TransformResult],
        ) -> list[BufferEntry[TransformResult]]:
            return [
                BufferEntry(
                    submit_index=0,
                    complete_index=0,
                    result=bogus_error_result,
                    submit_timestamp=0.0,
                    complete_timestamp=0.001,
                    buffer_wait_ms=0.0,
                )
            ]

        mock_executor.execute_batch.side_effect = _fake_execute_batch

        from elspeth.testing import make_pipeline_row

        row = make_pipeline_row({"text": "hello"})
        ctx = _make_ctx()

        with pytest.raises(FrameworkBugError, match="reason=None"):
            strategy.execute(row, ctx, provider=object(), tracer=_noop_tracer())  # type: ignore[arg-type]


class TestParallelAuditMetadataThreadSafety:
    """Bug elspeth-d322dea78c: audit_metadata_by_index must be protected
    against concurrent writes from pool workers."""

    def test_parallel_audit_metadata_protected_by_lock(self) -> None:
        """Verify that _execute_parallel creates and uses a threading.Lock
        to protect writes to the audit_metadata_by_index side channel."""
        from collections.abc import Callable

        from elspeth.contracts.engine import BufferEntry
        from elspeth.plugins.infrastructure.pooling.executor import RowContext
        from elspeth.plugins.transforms.llm.multi_query import QuerySpec
        from elspeth.plugins.transforms.llm.templates import PromptTemplate
        from elspeth.plugins.transforms.llm.transform import MultiQueryStrategy

        lock_enter_count = 0

        class CountingLock:
            """Counts how many times the lock context is entered."""

            def __enter__(self) -> CountingLock:
                nonlocal lock_enter_count
                lock_enter_count += 1
                return self

            def __exit__(self, *args: Any) -> None:
                pass

        mock_executor = _ExecutorDouble()
        query_specs = [
            QuerySpec(name="sentiment", input_fields=MappingProxyType({"text": "text"})),
            QuerySpec(name="topic", input_fields=MappingProxyType({"text": "text"})),
        ]
        template = PromptTemplate("Analyze: {{ row.text }}")
        strategy = MultiQueryStrategy(
            query_specs=query_specs,
            template=template,
            row_projection=ALL_FIELDS,
            system_prompt=None,
            system_prompt_source=None,
            model="gpt-4o",
            temperature=0.0,
            max_tokens=100,
            response_field="llm_response",
            align_output_contract=_identity_contract,
            align_output_row_contract=_identity_row,
            apply_declared_output_field_contracts=_identity_contract,
            executor=mock_executor,
        )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="result",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        def _fake_execute_batch(
            contexts: list[RowContext],
            process_fn: Callable[[dict[str, Any], str], TransformResult],
        ) -> list[BufferEntry[TransformResult]]:
            entries: list[BufferEntry[TransformResult]] = []
            for i, ctx_item in enumerate(contexts):
                result = process_fn(ctx_item.row, ctx_item.state_id)
                entries.append(
                    BufferEntry(
                        submit_index=i,
                        complete_index=i,
                        result=result,
                        submit_timestamp=0.0,
                        complete_timestamp=0.001,
                        buffer_wait_ms=0.0,
                    )
                )
            return entries

        mock_executor.execute_batch.side_effect = _fake_execute_batch

        from elspeth.testing import make_pipeline_row

        row = make_pipeline_row({"text": "hello"})
        ctx = _make_ctx()

        # Patch threading.Lock to use our counting lock
        with patch("elspeth.plugins.transforms.llm.transform.threading.Lock", return_value=CountingLock()):
            result = strategy.execute(row, ctx, provider=mock_provider, tracer=_noop_tracer())

        assert result.status == "success"
        parents = [call.kwargs["audit_parent"] for call in mock_provider.execute_query.call_args_list]
        assert [(parent.state_id, parent.token_id) for parent in parents] == [("state-123", "token-1")] * 2
        # Each successful query writes to audit_metadata_by_index under the lock.
        # 2 queries → lock acquired 2 times.
        assert lock_enter_count == len(query_specs), (
            f"Expected lock to be acquired {len(query_specs)} times (once per successful query), but was acquired {lock_enter_count} times"
        )

    def test_concurrent_audit_metadata_writes_no_lost_entries(self) -> None:
        """Concurrent pool workers must not lose audit metadata entries.

        Uses a real ThreadPoolExecutor with a Barrier to force simultaneous
        writes, verifying that all entries survive under actual concurrency.
        """
        import threading
        from collections.abc import Callable
        from concurrent.futures import ThreadPoolExecutor

        from elspeth.contracts.engine import BufferEntry
        from elspeth.plugins.infrastructure.pooling.executor import RowContext
        from elspeth.plugins.transforms.llm.multi_query import QuerySpec
        from elspeth.plugins.transforms.llm.templates import PromptTemplate
        from elspeth.plugins.transforms.llm.transform import MultiQueryStrategy

        NUM_QUERIES = 8
        barrier = threading.Barrier(NUM_QUERIES)

        mock_executor = _ExecutorDouble()
        query_specs = [QuerySpec(name=f"q{i}", input_fields=MappingProxyType({"text": "text"})) for i in range(NUM_QUERIES)]
        template = PromptTemplate("Analyze: {{ row.text }}")
        strategy = MultiQueryStrategy(
            query_specs=query_specs,
            template=template,
            row_projection=ALL_FIELDS,
            system_prompt=None,
            system_prompt_source=None,
            model="gpt-4o",
            temperature=0.0,
            max_tokens=100,
            response_field="llm_response",
            align_output_contract=_identity_contract,
            align_output_row_contract=_identity_row,
            apply_declared_output_field_contracts=_identity_contract,
            executor=mock_executor,
        )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="result",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        def _concurrent_execute_batch(
            contexts: list[RowContext],
            process_fn: Callable[[dict[str, Any], str], TransformResult],
        ) -> list[BufferEntry[TransformResult]]:
            """Execute process_fn concurrently with barrier synchronization."""
            results: list[TransformResult | None] = [None] * len(contexts)

            def _worker(idx: int) -> None:
                barrier.wait()  # Force all workers to start simultaneously
                results[idx] = process_fn(contexts[idx].row, contexts[idx].state_id)

            with ThreadPoolExecutor(max_workers=NUM_QUERIES) as pool:
                futures = [pool.submit(_worker, i) for i in range(len(contexts))]
                for f in futures:
                    f.result()  # Raise any worker exceptions

            entries: list[BufferEntry[TransformResult]] = []
            for i, r in enumerate(results):
                assert r is not None
                entries.append(
                    BufferEntry(
                        submit_index=i,
                        complete_index=i,
                        result=r,
                        submit_timestamp=0.0,
                        complete_timestamp=0.001,
                        buffer_wait_ms=0.0,
                    )
                )
            return entries

        mock_executor.execute_batch.side_effect = _concurrent_execute_batch

        from elspeth.testing import make_pipeline_row

        row = make_pipeline_row({"text": "hello"})
        ctx = _make_ctx()

        result = strategy.execute(row, ctx, provider=mock_provider, tracer=_noop_tracer())

        assert result.status == "success", f"Expected success, got error: {result.reason}"
        parents = [call.kwargs["audit_parent"] for call in mock_provider.execute_query.call_args_list]
        assert [(parent.state_id, parent.token_id) for parent in parents] == [("state-123", "token-1")] * NUM_QUERIES
        # The key assertion: all 8 queries' audit metadata survived concurrent writes.
        # If the lock were missing, some entries could be lost under thread interleaving.
        assert result.success_reason is not None
        metadata = result.success_reason["metadata"]
        for i in range(NUM_QUERIES):
            assert f"q{i}_finish_reason" in metadata, f"Audit metadata for query q{i} is missing — concurrent write was lost"


class TestMultiQueryFinishReasonAudit:
    """Bug elspeth-393d2459aa: Multi-query path must also record finish_reason
    in audit metadata with per-query prefixed keys."""

    def test_sequential_multi_query_records_finish_reason_per_query(self) -> None:
        """Each query's finish_reason must appear in success_reason.metadata
        with the key '{spec.name}_finish_reason'."""
        from elspeth.plugins.transforms.llm.multi_query import QuerySpec
        from elspeth.plugins.transforms.llm.templates import PromptTemplate
        from elspeth.plugins.transforms.llm.transform import MultiQueryStrategy

        query_specs = [
            QuerySpec(name="sentiment", input_fields=MappingProxyType({"text": "text"})),
            QuerySpec(name="topic", input_fields=MappingProxyType({"text": "text"})),
        ]
        template = PromptTemplate("Analyze: {{ row.text }}")
        strategy = MultiQueryStrategy(
            query_specs=query_specs,
            template=template,
            row_projection=ALL_FIELDS,
            system_prompt=None,
            system_prompt_source=None,
            model="gpt-4o",
            temperature=0.0,
            max_tokens=100,
            response_field="llm_response",
            align_output_contract=_identity_contract,
            align_output_row_contract=_identity_row,
            apply_declared_output_field_contracts=_identity_contract,
            executor=None,  # Sequential mode
        )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="result",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        from elspeth.testing import make_pipeline_row

        row = make_pipeline_row({"text": "hello"})
        ctx = _make_ctx()

        result = strategy.execute(row, ctx, provider=mock_provider, tracer=_noop_tracer())
        assert result.status == "success"
        assert result.success_reason is not None
        metadata = result.success_reason["metadata"]

        assert metadata["sentiment_finish_reason"] == "stop"
        assert metadata["topic_finish_reason"] == "stop"

    def test_sequential_multi_query_records_none_finish_reason(self) -> None:
        """Absent finish_reason in multi-query mode must be distinguishable
        from confirmed STOP."""
        from elspeth.plugins.transforms.llm.multi_query import QuerySpec
        from elspeth.plugins.transforms.llm.templates import PromptTemplate
        from elspeth.plugins.transforms.llm.transform import MultiQueryStrategy

        query_specs = [
            QuerySpec(name="analysis", input_fields=MappingProxyType({"text": "text"})),
        ]
        template = PromptTemplate("Analyze: {{ row.text }}")
        strategy = MultiQueryStrategy(
            query_specs=query_specs,
            template=template,
            row_projection=ALL_FIELDS,
            system_prompt=None,
            system_prompt_source=None,
            model="gpt-4o",
            temperature=0.0,
            max_tokens=100,
            response_field="llm_response",
            align_output_contract=_identity_contract,
            align_output_row_contract=_identity_row,
            apply_declared_output_field_contracts=_identity_contract,
            executor=None,
        )

        mock_provider = Mock(spec=LLMProvider)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="result",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=None,  # Provider couldn't extract it
        )

        from elspeth.testing import make_pipeline_row

        row = make_pipeline_row({"text": "hello"})
        ctx = _make_ctx()

        result = strategy.execute(row, ctx, provider=mock_provider, tracer=_noop_tracer())
        assert result.status == "success"
        assert result.success_reason is not None
        metadata = result.success_reason["metadata"]

        assert "analysis_finish_reason" in metadata
        assert metadata["analysis_finish_reason"] is None


class TestSequentialErrorReasonNotFabricated:
    """Mirrors TestParallelErrorReasonNotFabricated for the sequential path."""

    def test_none_reason_in_sequential_error_raises_framework_bug(self) -> None:
        """Sequential _execute_sequential must also raise FrameworkBugError
        for reason=None, not silently return the broken result."""
        from elspeth.contracts.errors import FrameworkBugError
        from elspeth.plugins.transforms.llm.multi_query import QuerySpec
        from elspeth.plugins.transforms.llm.templates import PromptTemplate
        from elspeth.plugins.transforms.llm.transform import MultiQueryStrategy

        query_specs = [
            QuerySpec(name="quality", input_fields=MappingProxyType({"text": "text"})),
        ]
        template = PromptTemplate("Analyze: {{ row.text }}")
        strategy = MultiQueryStrategy(
            query_specs=query_specs,
            template=template,
            row_projection=ALL_FIELDS,
            system_prompt=None,
            system_prompt_source=None,
            model="gpt-4o",
            temperature=0.0,
            max_tokens=100,
            response_field="llm_response",
            align_output_contract=_identity_contract,
            align_output_row_contract=_identity_row,
            apply_declared_output_field_contracts=_identity_contract,
            executor=None,  # Sequential mode
        )

        # Patch _execute_one_query at the class level (frozen slots dataclass
        # prevents instance-level patching) to return a corrupted error result.
        bogus_error_result = TransformResult.error(
            {"reason": "placeholder"},  # type: ignore[typeddict-item]  # throwaway; corrupted to None below
            retryable=False,
        )
        object.__setattr__(bogus_error_result, "reason", None)

        from elspeth.testing import make_pipeline_row

        row = make_pipeline_row({"text": "hello"})
        ctx = _make_ctx()

        with (
            patch.object(MultiQueryStrategy, "_execute_one_query", return_value=bogus_error_result),
            pytest.raises(FrameworkBugError, match="reason=None"),
        ):
            strategy.execute(row, ctx, provider=object(), tracer=_noop_tracer())  # type: ignore[arg-type]


class TestQuerySuccessPostFreezeMutationGuards:
    """Exercise the ``freeze_fields`` post-init guard on
    ``MultiQueryStrategy._QuerySuccess``.

    The ``immutability.freeze_guards`` lint rule is a static scanner — a
    typo that omits a field name (``freeze_fields(self, "fields")`` without
    ``"audit_metadata"``) still parses as a valid call expression and would
    silently leave ``audit_metadata`` mutable.  These tests pin the runtime
    contract by mutating each container field after construction and asserting
    TypeError surfaces.
    """

    def test_query_success_fields_is_immutable_after_construction(self) -> None:
        """Mutating ``_QuerySuccess.fields`` after construction must raise TypeError."""
        from elspeth.plugins.transforms.llm.transform import MultiQueryStrategy

        result = MultiQueryStrategy._QuerySuccess(
            fields={"label": "positive", "confidence": 0.9},
            audit_metadata={"prompt_hash": "abc"},
        )

        with pytest.raises(TypeError):
            result.fields["label"] = "mutated"  # type: ignore[index]

        with pytest.raises(TypeError):
            result.fields["new_field"] = "x"  # type: ignore[index]

    def test_query_success_audit_metadata_is_immutable_after_construction(self) -> None:
        """Mutating ``_QuerySuccess.audit_metadata`` after construction must raise TypeError.

        This is the specific leak that a scanner-defeating typo would
        cause: if a future refactor drops ``"audit_metadata"`` from the
        freeze_fields call, audit metadata would become mutable and the
        caller that re-emits it to the Landscape would be writing a live
        reference — a prime Tier-1 audit-integrity hazard.
        """
        from elspeth.plugins.transforms.llm.transform import MultiQueryStrategy

        result = MultiQueryStrategy._QuerySuccess(
            fields={"label": "positive"},
            audit_metadata={"prompt_hash": "abc", "model_snapshot": "gpt-4o-mini-2024-07-18"},
        )

        with pytest.raises(TypeError):
            result.audit_metadata["prompt_hash"] = "def"  # type: ignore[index]

        with pytest.raises(TypeError):
            result.audit_metadata["injected"] = "x"  # type: ignore[index]

    def test_query_success_source_detachment(self) -> None:
        """Source mutations to fields / audit_metadata passed in must NOT affect the stored views."""
        from elspeth.plugins.transforms.llm.transform import MultiQueryStrategy

        fields_src = {"label": "positive"}
        meta_src = {"prompt_hash": "abc"}

        result = MultiQueryStrategy._QuerySuccess(
            fields=fields_src,
            audit_metadata=meta_src,
        )

        fields_src["label"] = "mutated"
        meta_src["prompt_hash"] = "def"

        assert result.fields["label"] == "positive"
        assert result.audit_metadata["prompt_hash"] == "abc"


class TestComposerInterpolationGuidance:
    """Discovery-time hints must teach per-row interpolation, and ship a worked
    web_scrape->llm scoring example whose prompt interpolates the fetched content.

    These assert on stable substrings rather than full hint text so wording can
    be refined without churning the test, while still pinning the load-bearing
    guidance (interpolate per-row fields; don't judge from an identifier alone;
    identical input means non-discriminating).
    """

    def test_composer_hints_teach_per_row_interpolation(self) -> None:
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        assistance = LLMTransform.get_agent_assistance(issue_code=None)
        assert assistance is not None
        joined = "\n".join(hint.text for hint in assistance.composer_hints)
        assert "{{ row." in joined
        assert "identifier alone" in joined
        assert "identical input" in joined

    def test_published_example_interpolates_per_row_content(self) -> None:
        from collections.abc import Mapping

        from elspeth.plugins.transforms.llm.transform import LLMTransform

        assistance = LLMTransform.get_agent_assistance(issue_code=None)
        assert assistance is not None
        assert assistance.examples, "llm plugin publishes no worked examples"

        def _prompt_templates(mapping: object) -> list[str]:
            found: list[str] = []
            if isinstance(mapping, Mapping):
                for key, value in mapping.items():
                    if key == "prompt_template" and isinstance(value, str):
                        found.append(value)
                    found.extend(_prompt_templates(value))
            return found

        templates: list[str] = []
        for example in assistance.examples:
            templates.extend(_prompt_templates(example.after))
            templates.extend(_prompt_templates(example.before))
        assert any("{{ row.content }}" in t for t in templates), (
            "no published example prompt_template interpolates the per-row fetched content field"
        )


class TestLLMDeclaredOutputFieldContracts:
    """Tests for declared output field metadata on emitted contracts (elspeth-d1f20e8385).

    ``_build_llm_output_schema_config`` passes the authored ``schema.fields``
    straight into the transform's output declaration, but every emit path builds
    its contract with ``propagate_contract``, which preserves whatever metadata
    an upstream node attached. A declared field that arrived inferred therefore
    reaches ADR-014's post-emission check as ``required=False`` against a
    declared ``required=True``, failing the run unless the declaration is
    restamped on emission.

    There is no output-side backstop: ``output_schema`` is built with
    ``adds_fields=True``, so it carries no model fields and ``extra="allow"``.
    These tests are the only guard.
    """

    def test_single_query_restamps_declared_metadata_over_inferred_upstream_field(self) -> None:
        """SingleQueryStrategy emits declared fields with their declared metadata."""
        transform, mock_provider = _make_transform_with_mock_provider(
            _make_config(schema=DECLARED_SCHEMA),
        )
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="a response",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_declared_input_row(), _make_ctx())

        assert result.status == "success"
        assert result.row is not None
        _run_post_emission_check(transform, result.row)
        assert result.row.contract.get_field("cuisine").required is True

    def test_multi_query_sequential_restamps_declared_metadata(self) -> None:
        """The sequential multi-query emit path restamps the declaration too."""
        transform, mock_provider = _make_transform_with_mock_provider(
            _make_multi_query_config(schema=DECLARED_SCHEMA, pool_size=1),
        )
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 1}',
            usage=TokenUsage.known(1, 1),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        assert transform._query_executor is None

        result = transform._process_row(_declared_input_row(), _make_ctx())

        assert result.status == "success"
        assert result.row is not None
        _run_post_emission_check(transform, result.row)
        assert result.row.contract.get_field("cuisine").required is True

    def test_multi_query_parallel_restamps_declared_metadata(self) -> None:
        """The parallel multi-query emit path restamps the declaration too."""
        transform, mock_provider = _make_transform_with_mock_provider(
            _make_multi_query_config(schema=DECLARED_SCHEMA, pool_size=4),
        )
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 1}',
            usage=TokenUsage.known(1, 1),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        assert transform._query_executor is not None

        try:
            result = transform._process_row(_declared_input_row(), _make_ctx())

            assert result.status == "success"
            assert result.row is not None
            _run_post_emission_check(transform, result.row)
            assert result.row.contract.get_field("cuisine").required is True
        finally:
            transform._query_executor.shutdown(wait=True)

    def test_provenance_side_fields_are_restamped_as_declared(self) -> None:
        """Auto-appended usage/model side fields carry DECLARED contracts.

        The output schema config declares every field it guarantees — a
        guaranteed-but-undeclared field is the invalid SchemaConfig state
        that made the output contract forbid the transform's own outputs
        (elspeth-97487736ca). Successful response and model fields are
        strings; usage retains its provider-dependent type. All three are
        required and restamped as declared fields.
        """
        transform, mock_provider = _make_transform_with_mock_provider(
            _make_config(schema=DECLARED_SCHEMA),
        )
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="a response",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_declared_input_row(), _make_ctx())

        assert result.status == "success"
        assert result.row is not None
        assert transform._output_schema_config is not None
        declared_by_name = {field.name: field for field in transform._output_schema_config.fields}
        for side_field, field_type in (("llm_response", "str"), ("llm_response_usage", "any"), ("llm_response_model", "str")):
            assert side_field in declared_by_name
            assert declared_by_name[side_field].field_type == field_type
            emitted = result.row.contract.get_field(side_field)
            assert emitted.source == "declared"
            assert emitted.required is True
        # Guarantees continue to admit them, and the declaration now matches.
        assert {"llm_response", "llm_response_usage", "llm_response_model"} <= set(transform._output_schema_config.guaranteed_fields)


@pytest.mark.parametrize("multi_query", [False, True])
def test_generated_output_contract_uses_successful_runtime_types(multi_query: bool) -> None:
    from elspeth.plugins.transforms.llm.transform import LLMTransform

    schema = {"mode": "flexible", "fields": ["text: str", "answer: any?"]}
    query = {"input_fields": {"text": "text"}, "template": "{{ row.text }}", "output_fields": [{"suffix": "answer", "type": "string"}]}
    config = (
        _make_config(schema=schema, queries={"quality": query})
        if multi_query
        else _make_config(schema=schema, output_fields=[{"suffix": "answer", "type": "string"}])
    )
    transform = LLMTransform(config)
    assert transform._output_schema_config is not None
    assert transform._output_schema_config.fields is not None
    generated = "quality_answer" if multi_query else "answer"
    fields = {field.name: field for field in transform._output_schema_config.fields}
    assert fields[generated].field_type == "str"
    assert fields[generated].required is True
    assert fields[generated].nullable is False
    assert transform.output_schema.model_fields[generated].annotation is str


# ---------------------------------------------------------------------------
# Single-query structured output (top-level output_fields / response_format)
# ---------------------------------------------------------------------------


class TestSingleQueryStructuredOutputConfig:
    """Config-time rules for top-level ``output_fields`` / ``response_format``.

    Single-prompt mode lifts the per-query structured-output surface to the
    config top level. The same Tier-3 parsing/validation applies; fields are
    written UNPREFIXED (no query name exists to prefix with).
    """

    def test_structured_config_accepted_in_single_mode(self) -> None:
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            response_format="structured",
            output_fields=[{"suffix": "score", "type": "integer"}],
        )
        transform = LLMTransform(config)
        assert transform is not None

    def test_output_fields_rejected_alongside_queries(self) -> None:
        """Multi-query mode owns per-query output_fields; top-level is ambiguous."""
        from pydantic import ValidationError as PydanticValidationError

        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_multi_query_config(
            output_fields=[{"suffix": "score", "type": "integer"}],
        )
        with pytest.raises((PluginConfigError, PydanticValidationError), match="output_fields"):
            LLMTransform(config)

    def test_structured_response_format_rejected_alongside_queries(self) -> None:
        from pydantic import ValidationError as PydanticValidationError

        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_multi_query_config(response_format="structured")
        with pytest.raises((PluginConfigError, PydanticValidationError), match="response_format"):
            LLMTransform(config)

    def test_structured_without_output_fields_rejected(self) -> None:
        """structured mode with nothing to enforce is an authoring mistake."""
        from pydantic import ValidationError as PydanticValidationError

        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(response_format="structured")
        with pytest.raises((PluginConfigError, PydanticValidationError), match="output_fields"):
            LLMTransform(config)

    def test_duplicate_suffixes_rejected(self) -> None:
        from pydantic import ValidationError as PydanticValidationError

        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            output_fields=[
                {"suffix": "score", "type": "integer"},
                {"suffix": "score", "type": "string"},
            ],
        )
        with pytest.raises((PluginConfigError, PydanticValidationError), match="score"):
            LLMTransform(config)

    def test_suffix_colliding_with_response_field_rejected(self) -> None:
        from pydantic import ValidationError as PydanticValidationError

        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            output_fields=[{"suffix": "llm_response", "type": "string"}],
        )
        with pytest.raises((PluginConfigError, PydanticValidationError), match="llm_response"):
            LLMTransform(config)

    def test_suffix_colliding_with_operational_field_rejected(self) -> None:
        """usage/model side fields are written by the transform — not claimable."""
        from pydantic import ValidationError as PydanticValidationError

        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            output_fields=[{"suffix": "llm_response_usage", "type": "string"}],
        )
        with pytest.raises((PluginConfigError, PydanticValidationError), match="llm_response_usage"):
            LLMTransform(config)


class TestSingleQueryStructuredOutputExecution:
    """Provider wire shape and Tier-3 extraction for single-mode output_fields."""

    def _make_structured_transform(self, **config_overrides: Any) -> tuple[Any, Mock]:
        base: dict[str, Any] = {
            "response_format": "structured",
            "output_fields": [
                {"suffix": "score", "type": "integer"},
                {"suffix": "label", "type": "enum", "values": ["pass", "fail"]},
            ],
        }
        base.update(config_overrides)
        return _make_transform_with_mock_provider(_make_config(**base))

    def test_structured_sends_json_schema_response_format(self) -> None:
        transform, mock_provider = self._make_structured_transform()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 42, "label": "pass"}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())

        assert result.status == "success"
        call_kwargs = mock_provider.execute_query.call_args.kwargs
        assert call_kwargs["response_format"] == {
            "type": "json_schema",
            "json_schema": {
                "name": "single_output",
                "schema": {
                    "type": "object",
                    "properties": {
                        "score": {"type": "integer"},
                        "label": {"type": "string", "enum": ["pass", "fail"]},
                    },
                    "required": ["score", "label"],
                },
            },
        }
        # The prompt is NOT suffixed in structured mode — the API enforces the schema
        call_messages = mock_provider.execute_query.call_args.args[0]
        assert call_messages == [ChatMessage(role="user", content="Classify: hello")]

    def test_standard_mode_sends_json_object_and_contract_suffix(self) -> None:
        transform, mock_provider = self._make_structured_transform(response_format="standard")
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 42, "label": "pass"}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())

        assert result.status == "success"
        call_kwargs = mock_provider.execute_query.call_args.kwargs
        assert call_kwargs["response_format"] == {"type": "json_object"}
        call_messages = mock_provider.execute_query.call_args.args[0]
        prompt = call_messages[-1].content
        assert prompt.startswith("Classify: hello\n\nReturn exactly one JSON object")
        assert '"score":{"type":"integer"}' in prompt

    def test_structured_fields_extracted_unprefixed_with_raw_content(self) -> None:
        transform, mock_provider = self._make_structured_transform()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 42, "label": "pass"}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        result = transform._process_row(_make_row(), _make_ctx())

        assert result.status == "success"
        assert result.row is not None
        assert result.row["score"] == 42
        assert result.row["label"] == "pass"
        # Raw content retained for audit traceability
        assert result.row["llm_response"] == '{"score": 42, "label": "pass"}'
        assert result.row["llm_response_model"] == "gpt-4o"
        assert {"score", "label"} <= transform.declared_output_fields

        plain_transform, plain_provider = _make_transform_with_mock_provider(_make_config())
        plain_provider.execute_query.return_value = mock_provider.execute_query.return_value
        plain_result = plain_transform._process_row(_make_row(), _make_ctx())
        assert plain_result.row is not None
        assert "score" not in plain_result.row
        assert "score" not in plain_transform.declared_output_fields
        assert plain_result.row["llm_response"] == result.row["llm_response"]

        assistance = transform.get_agent_assistance()
        assert assistance is not None
        hints = " ".join(hint.text for hint in assistance.composer_hints)
        assert "Prompt wording alone does not create separate JSON fields" in hints
        assert "output_fields" in hints
        assert "no downstream parser is needed" in hints
        assert "unless another transform parses them" not in hints

    def test_missing_output_field_raises_for_retry(self) -> None:
        transform, mock_provider = self._make_structured_transform()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 42}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        from elspeth.contracts.generation import MalformedGenerationError

        with pytest.raises(MalformedGenerationError) as caught:
            transform._process_row(_make_row(), _make_ctx())
        assert caught.value.retryable
        assert caught.value.details["reason"] == "missing_output_field"
        assert caught.value.details["field"] == "label"

    def test_field_type_mismatch_raises_for_retry(self) -> None:
        transform, mock_provider = self._make_structured_transform()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": "not-a-number", "label": "pass"}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        from elspeth.contracts.generation import MalformedGenerationError

        with pytest.raises(MalformedGenerationError) as caught:
            transform._process_row(_make_row(), _make_ctx())
        assert caught.value.retryable
        assert caught.value.details["reason"] == "field_type_mismatch"
        assert caught.value.details["field"] == "score"

    def test_json_parse_failure_raises_for_retry(self) -> None:
        transform, mock_provider = self._make_structured_transform()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content="not json at all",
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        from elspeth.contracts.generation import MalformedGenerationError

        with pytest.raises(MalformedGenerationError) as caught:
            transform._process_row(_make_row(), _make_ctx())
        assert caught.value.retryable
        assert caught.value.details["reason"] == "json_parse_failed"

    def test_json_array_raises_for_retry(self) -> None:
        transform, mock_provider = self._make_structured_transform()
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='[{"score": 42}]',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )

        from elspeth.contracts.generation import MalformedGenerationError

        with pytest.raises(MalformedGenerationError) as caught:
            transform._process_row(_make_row(), _make_ctx())
        assert caught.value.retryable
        assert caught.value.details["reason"] == "invalid_json_type"
        assert caught.value.details["expected"] == "object"

    def test_declared_output_fields_include_structured_suffixes(self) -> None:
        transform, _ = self._make_structured_transform()
        assert {"score", "label"} <= transform.declared_output_fields

    def test_output_schema_carries_typed_structured_fields(self) -> None:
        transform, _ = self._make_structured_transform(
            schema={"mode": "fixed", "fields": ["text: str"]},
        )
        model_fields = transform.output_schema.model_fields
        assert "score" in model_fields
        assert "label" in model_fields


@pytest.mark.parametrize("with_fallback", [False, True])
def test_effective_query_templates_execute_and_keep_their_own_audit_identity(with_fallback: bool) -> None:
    from hashlib import sha256

    from elspeth.plugins.transforms.llm.transform import LLMTransform

    config = _make_config(
        queries={
            "own": {"input_fields": {"text_content": "text"}, "template": "Own {{ row.text_content }}"},
            "second": {"input_fields": {"text_content": "text"}, "template": "Second {{ row.text_content }}"},
        },
    )
    if with_fallback:
        config["prompt_template"] = "Fallback {{ row.text_content }}"
        del config["queries"]["second"]["template"]
    else:
        del config["prompt_template"]
    transform = LLMTransform(config)
    provider = Mock(spec=LLMProvider)
    provider.execute_query.return_value = LLMQueryResult(
        content="answer", usage=TokenUsage.known(10, 5), model="gpt-4o", finish_reason=FinishReason.STOP
    )
    transform._provider = provider
    result = transform._process_row(_make_row(), _make_ctx())
    assert result.status == "success"
    assert [call.args[0] for call in provider.execute_query.call_args_list] == [
        [ChatMessage(role="user", content="Own hello")],
        [ChatMessage(role="user", content="Fallback hello" if with_fallback else "Second hello")],
    ]
    assert result.success_reason is not None
    metadata = result.success_reason["metadata"]
    assert metadata["own_llm_response_template_hash"] == sha256(b"Own {{ row.text_content }}").hexdigest()
    second_template = "Fallback {{ row.text_content }}" if with_fallback else "Second {{ row.text_content }}"
    assert metadata["second_llm_response_template_hash"] == sha256(second_template.encode()).hexdigest()


# ---------------------------------------------------------------------------
# ADR-050: every created field carries the type the PLUGIN's code fixes, and
# each structured ``output_fields`` entry is BOUND to the row type of its
# ``OutputFieldConfig.type``. The binding lands together with the Tier-3
# numeric parse INTO that type (operator ruling 2026-09-25): JSON has one
# number type, so ``5.0`` under ``integer`` reaches the row as the int 5 and
# ``7`` under ``number`` as the float 7.0; the engine's value check then
# enforces the declaration on every emitted value.
# ---------------------------------------------------------------------------


_STRUCTURED_FIELDS = [
    {"suffix": "score", "type": "integer"},
    {"suffix": "confidence", "type": "number"},
    {"suffix": "approved", "type": "boolean"},
    {"suffix": "label", "type": "enum", "values": ["pass", "fail"]},
    {"suffix": "rationale", "type": "string"},
]
_BOUND_TYPES = {"score": int, "confidence": float, "approved": bool, "label": str, "rationale": str}


def _structured_query_result(content: str) -> LLMQueryResult:
    return LLMQueryResult(content=content, usage=TokenUsage.known(10, 5), model="gpt-4o", finish_reason=FinishReason.STOP)


class TestStructuredOutputTypeBinding:
    """The declared type of every LLM-created field, and the parse that makes the emitted value satisfy it."""

    def test_single_query_declares_every_created_field_with_its_bound_type(self) -> None:
        from elspeth.contracts.schema import FieldDefinition
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(_make_config(output_fields=_STRUCTURED_FIELDS))

        assert set(transform.created_output_fields()) == {
            FieldDefinition("llm_response", "str"),
            FieldDefinition("llm_response_model", "str"),
            FieldDefinition("llm_response_usage", "any"),
            FieldDefinition("score", "int"),
            FieldDefinition("confidence", "float"),
            FieldDefinition("approved", "bool"),
            FieldDefinition("label", "str"),
            FieldDefinition("rationale", "str"),
        }
        assert {definition.name for definition in transform.created_output_fields()} == set(transform.declared_output_fields)

    def test_multi_query_declares_each_query_s_prefixed_fields_with_their_bound_types(self) -> None:
        from elspeth.contracts.schema import FieldDefinition
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={
                "quality": {"input_fields": {"text_content": "text"}, "output_fields": _STRUCTURED_FIELDS[:2]},
                "tone": {"input_fields": {"text_content": "text"}},
            },
        )
        transform = LLMTransform(config)

        assert set(transform.created_output_fields()) == {
            FieldDefinition("quality_llm_response", "str"),
            FieldDefinition("quality_llm_response_model", "str"),
            FieldDefinition("quality_llm_response_usage", "any"),
            FieldDefinition("quality_score", "int"),
            FieldDefinition("quality_confidence", "float"),
            FieldDefinition("tone_llm_response", "str"),
            FieldDefinition("tone_llm_response_model", "str"),
            FieldDefinition("tone_llm_response_usage", "any"),
        }
        assert {definition.name for definition in transform.created_output_fields()} == set(transform.declared_output_fields)

    @pytest.mark.parametrize(
        ("score", "confidence", "expected_score", "expected_confidence"),
        [
            ("5.0", "7", 5, 7.0),
            ("5", "7.0", 5, 7.0),
            ("-2.0", "0.25", -2, 0.25),
            ("4", "1", 4, 1.0),
        ],
        ids=["integral-float-and-int", "int-and-integral-float", "negative-integral-float-and-fraction", "int-and-int"],
    )
    def test_single_query_emits_the_bound_types_and_satisfies_its_declaration(
        self, score: str, confidence: str, expected_score: int, expected_confidence: float
    ) -> None:
        from elspeth.engine.executors.declared_output_types import verify_produced_output_types

        transform, provider = _make_transform_with_mock_provider(_make_config(output_fields=_STRUCTURED_FIELDS))
        provider.execute_query.return_value = _structured_query_result(
            f'{{"score": {score}, "confidence": {confidence}, "approved": true, "label": "pass", "rationale": "ok"}}'
        )
        input_row = _make_row()

        result = transform._process_row(input_row, _make_ctx())

        assert result.status == "success", result.reason
        assert result.row is not None
        emitted = result.row
        assert (emitted["score"], type(emitted["score"])) == (expected_score, int)
        assert (emitted["confidence"], type(emitted["confidence"])) == (expected_confidence, float)
        for name, python_type in _BOUND_TYPES.items():
            field = emitted.contract.get_field(name)
            assert field is not None
            assert (field.source, field.python_type) == ("declared", python_type), name
            assert type(emitted[name]) is python_type, name
        verify_produced_output_types(transform=transform, input_row=input_row, emitted_rows=[emitted])

    def test_multi_query_emits_the_bound_types(self) -> None:
        from elspeth.engine.executors.declared_output_types import verify_produced_output_types
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        config = _make_config(
            prompt_template="Evaluate: {{ row.text_content }}",
            queries={"quality": {"input_fields": {"text_content": "text"}, "output_fields": _STRUCTURED_FIELDS[:2]}},
        )
        transform = LLMTransform(config)
        provider = Mock(spec=LLMProvider)
        provider.execute_query.return_value = _structured_query_result('{"score": 9.0, "confidence": 3}')
        transform._provider = provider
        input_row = _make_row()

        result = transform._process_row(input_row, _make_ctx())

        assert result.status == "success", result.reason
        assert result.row is not None
        assert (result.row["quality_score"], type(result.row["quality_score"])) == (9, int)
        assert (result.row["quality_confidence"], type(result.row["quality_confidence"])) == (3.0, float)
        verify_produced_output_types(transform=transform, input_row=input_row, emitted_rows=[result.row])

    def test_a_non_integral_float_under_integer_is_a_row_error_not_a_conversion(self) -> None:
        transform, provider = _make_transform_with_mock_provider(_make_config(output_fields=_STRUCTURED_FIELDS[:2]))
        provider.execute_query.return_value = _structured_query_result('{"score": 3.5, "confidence": 1}')

        from elspeth.contracts.generation import MalformedGenerationError

        with pytest.raises(MalformedGenerationError) as caught:
            transform._process_row(_make_row(), _make_ctx())
        assert (caught.value.reason, caught.value.details["field"]) == ("field_type_mismatch", "score")

    def test_a_parse_that_stops_converting_is_caught_by_the_value_check_as_the_plugin_s_fault(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The binding without the parse routes a benign ``5.0`` under ``integer`` (why the ruling pairs them).

        The ``number`` side is not what the value check catches: an ``int``
        satisfies a ``float`` declaration (ADR-050 Decision 5), so the
        unconverted ``7`` passes; the ``integer`` side is, because ``5.0`` is
        not an int. ``declared_by`` is ``plugin`` although the operator wrote
        ``type: integer``: the declared row type is the plugin's promise about
        its own parser, so when the check fires the parser drifted and "fix
        the transform" is the right message. The reason names the field and
        both type names, never the value.
        """
        from elspeth.contracts.errors import DeclaredOutputTypeViolation
        from elspeth.engine.executors.declared_output_types import verify_produced_output_types
        from elspeth.plugins.transforms.llm import validation

        real_parse = validation.parse_field_value

        def parse_without_conversion(value: Any, field_config: Any) -> tuple[Any, str | None]:
            _parsed, error = real_parse(value, field_config)
            return (None, error) if error is not None else (value, None)

        monkeypatch.setattr(validation, "parse_field_value", parse_without_conversion)
        transform, provider = _make_transform_with_mock_provider(_make_config(output_fields=_STRUCTURED_FIELDS[:2]))
        provider.execute_query.return_value = _structured_query_result('{"score": 5.0, "confidence": 7}')
        input_row = _make_row()

        result = transform._process_row(input_row, _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        assert (type(result.row["score"]), type(result.row["confidence"])) == (float, int)
        with pytest.raises(DeclaredOutputTypeViolation) as excinfo:
            verify_produced_output_types(transform=transform, input_row=input_row, emitted_rows=[result.row])

        reason = excinfo.value.to_transform_error_reason()
        assert (reason["field"], reason["expected"], reason["actual"], reason["authorship"], reason["declared_by"]) == (
            "score",
            "int",
            "float",
            "computed",
            "plugin",
        )
        assert "5.0" not in json.dumps(reason)

    def test_an_unconverted_int_under_number_satisfies_the_float_declaration(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Control for the test above: with the parse's conversion removed, ``7`` under ``number`` alone routes nothing.

        The ``number`` conversion exists so the delivered value IS the bound
        row type (``float``), not because the engine would refuse an ``int``.
        """
        from elspeth.engine.executors.declared_output_types import verify_produced_output_types
        from elspeth.plugins.transforms.llm import validation

        real_parse = validation.parse_field_value

        def parse_without_conversion(value: Any, field_config: Any) -> tuple[Any, str | None]:
            _parsed, error = real_parse(value, field_config)
            return (None, error) if error is not None else (value, None)

        monkeypatch.setattr(validation, "parse_field_value", parse_without_conversion)
        transform, provider = _make_transform_with_mock_provider(_make_config(output_fields=_STRUCTURED_FIELDS[:2]))
        provider.execute_query.return_value = _structured_query_result('{"score": 5, "confidence": 7}')
        input_row = _make_row()

        result = transform._process_row(input_row, _make_ctx())
        assert result.status == "success"
        assert result.row is not None
        assert type(result.row["confidence"]) is int
        verify_produced_output_types(transform=transform, input_row=input_row, emitted_rows=[result.row])


# ---------------------------------------------------------------------------
# ADR-051: a template sees only its node's declared fields
# ---------------------------------------------------------------------------


class TestTemplateSeesOnlyDeclaredFields:
    """The LLM node projects every row to its ``required_input_fields`` before its templates render."""

    _SENTINEL = "SENTINEL-P2-LLM-51c"

    def _sent(self, config: dict[str, Any]) -> str:
        transform, mock_provider = _make_transform_with_mock_provider(config)
        mock_provider.execute_query.return_value = LLMQueryResult(
            content='{"score": 1}',
            usage=TokenUsage.known(10, 5),
            model="gpt-4o",
            finish_reason=FinishReason.STOP,
        )
        result = transform._process_row(_make_row({"text": "hello", "secret": self._SENTINEL}), _make_ctx())
        assert result.status == "success"
        return " ".join(str(call) for call in mock_provider.execute_query.call_args_list)

    def test_the_node_reads_its_declaration_as_the_projection(self) -> None:
        from elspeth.plugins.infrastructure.templates import ALL_FIELDS, DeclaredFields
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        assert LLMTransform(_make_config())._strategy.row_projection == DeclaredFields(frozenset({"text"}))
        assert LLMTransform(_make_config(required_input_fields=[]))._strategy.row_projection is ALL_FIELDS
        assert LLMTransform(_make_multi_query_config())._strategy.row_projection == DeclaredFields(frozenset({"text"}))

    def test_a_single_prompt_whole_row_form_sends_only_the_declared_fields(self) -> None:
        # A form the static analysis cannot follow (review-S0-sandbox-r3): only the projection stops it.
        sent = self._sent(
            _make_config(prompt_template="{% for a, b in [(1, [row])] %}Classify: {{ row.text }} {{ b[0] | dictsort }}{% endfor %}")
        )
        assert "('text', 'hello')" in sent
        assert self._SENTINEL not in sent

    def test_a_multi_query_source_row_sends_only_the_declared_fields(self) -> None:
        sent = self._sent(
            _make_multi_query_config(
                prompt_template="{% for a, b in [(1, [row.source_row])] %}Process {{ row.text_content }} {{ b[0] | dictsort }}{% endfor %}"
            )
        )
        assert "('text', 'hello')" in sent
        assert self._SENTINEL not in sent

    def test_the_opt_out_sends_the_whole_row(self) -> None:
        """Positive control: ``[]`` keeps the whole row, so the same template sends the undeclared column."""
        sent = self._sent(
            _make_config(
                prompt_template="{% for a, b in [(1, [row])] %}Classify: {{ row.text }} {{ b[0] | dictsort }}{% endfor %}",
                required_input_fields=[],
            )
        )
        assert self._SENTINEL in sent


def test_one_malformed_query_in_ten_keeps_siblings() -> None:
    """L-34. Only the rejected query repeats, preserving nine siblings and its call identity."""
    from dataclasses import dataclass

    from elspeth.plugins.transforms.llm.transform import LLMTransform

    @dataclass(frozen=True)
    class RecordedReply(LLMQueryResult):
        call_id: str = "rejected"

    queries = {
        f"q{i}": {"input_fields": {"item": f"text{i}"}, "output_fields": [{"suffix": "score", "type": "integer"}]} for i in range(10)
    }
    transform = LLMTransform(
        _make_config(prompt_template="{{ row.item }}", queries=queries, pool_size=10, required_input_fields=[f"text{i}" for i in range(10)])
    )
    counts = [0] * 10
    lock = threading.Lock()

    def reply(messages, **kwargs):
        i = int(messages[-1].content.splitlines()[0])
        with lock:
            counts[i] += 1
            malformed = i == 4 and counts[i] == 1
        return RecordedReply(content="{" if malformed else json.dumps({"score": i}), model="example", usage=TokenUsage.unknown())

    provider = Mock(spec=LLMProvider)
    provider.execute_query.side_effect = reply
    transform._provider = provider
    try:
        result = transform._process_row(_make_row({f"text{i}": str(i) for i in range(10)}), _make_ctx())
        assert result.status == "success"
        assert counts == [1, 1, 1, 1, 2, 1, 1, 1, 1, 1]
        assert [result.row.to_dict()[f"q{i}_score"] for i in range(10)] == list(range(10))
        assert result.success_reason["metadata"]["rejected_attempts"] == [{"call_id": "rejected", "reason": "json_parse_failed"}]
        assert result.context_after.pool_stats.capacity_retries == 0
    finally:
        transform.close()


@pytest.mark.parametrize("pool_size", [0, 1, 2], ids=["single", "sequential", "pooled"])
def test_limiter_refusal_is_terminal_and_preserves_rejected_attempts(pool_size: int) -> None:
    from elspeth.contracts.errors import LimiterWaitExceeded
    from elspeth.plugins.infrastructure.pooling.throttle import AIMDThrottle
    from elspeth.plugins.transforms.llm.langfuse import LangfuseTracer

    config = _make_config()
    if pool_size:
        config.update(
            queries={
                "kept": {"input_fields": {"text": "text"}},
                "target": {"input_fields": {"text": "text"}, "output_fields": [{"suffix": "score", "type": "integer"}]},
            },
            pool_size=pool_size,
        )
    transform, provider = _make_transform_with_mock_provider(config)
    tracer = Mock(spec=LangfuseTracer)
    transform._tracer = tracer
    refusal = LimiterWaitExceeded("azure_openai", 12.0)
    attempts = 0

    def reply(messages, **kwargs) -> LLMQueryResult:
        nonlocal attempts
        if pool_size and kwargs["response_format"] is None:
            return LLMQueryResult(content="kept", model="example", usage=TokenUsage.unknown(), call_id="kept")
        attempts += 1
        if pool_size and attempts == 1:
            return LLMQueryResult(content="{", model="example", usage=TokenUsage.unknown(), call_id="rejected")
        raise refusal

    provider.execute_query.side_effect = reply
    try:
        with patch.object(AIMDThrottle, "on_capacity_error", autospec=True) as capacity:
            result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error" and not result.retryable
        assert result.reason is not None
        assert refusal.to_transform_error_reason().items() <= result.reason.items()
        capacity.assert_not_called()
        assert provider.execute_query.call_count == (3 if pool_size else 1)
        assert tracer.record_error.call_args.kwargs["error_message"] == str(refusal)
        if pool_size:
            assert result.reason["discarded_successful_queries"] == 1
            assert result.reason["failed_query_name"] == "target"
            assert result.reason["failed_query_index"] == 1
            assert result.reason["rejected_attempts"] == [{"call_id": "rejected", "reason": "json_parse_failed"}]
        if pool_size > 1:
            assert result.context_after.pool_stats.successes == 1
    finally:
        transform.close()


@pytest.mark.parametrize("multi", [False, True], ids=["single", "multi"])
@pytest.mark.parametrize("outcome", ["ok", "length", "declined", "limiter"])
def test_tracer_reports_only_the_provider_measurement(multi: bool, outcome: str) -> None:
    from elspeth.contracts.errors import LimiterWaitExceeded
    from elspeth.plugins.infrastructure.clients.base import CallTiming
    from elspeth.plugins.transforms.llm.langfuse import LangfuseTracer

    config = _make_config(queries={"target": {"input_fields": {"text": "text"}}}) if multi else _make_config()
    transform, provider = _make_transform_with_mock_provider(config)
    tracer = Mock(spec=LangfuseTracer)
    transform._tracer = tracer

    def reply(messages, *, timing: CallTiming, **kwargs) -> LLMQueryResult:
        assert timing.latency_ms is timing.limiter_wait_ms is None
        timing.limiter_wait_ms = 2500.0
        if outcome == "limiter":
            raise LimiterWaitExceeded("azure_openai", 2.5)
        timing.latency_ms = 1.25
        if outcome == "length":
            raise ContextLengthError("too long")
        if outcome == "declined":
            raise ContentPolicyError("declined")
        return LLMQueryResult(content="ok", model="example", usage=TokenUsage.unknown(), call_id="ok")

    provider.execute_query.side_effect = reply
    try:
        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == ("success" if outcome == "ok" else "error")
        trace = tracer.record_success if outcome == "ok" else tracer.record_error
        trace.assert_called_once()
        assert trace.call_args.kwargs["latency_ms"] == (None if outcome == "limiter" else 1.25)
        assert trace.call_args.kwargs["limiter_wait_ms"] == 2500.0
    finally:
        transform.close()


@pytest.mark.parametrize("pool_size", [1, 2], ids=["sequential", "pooled"])
def test_capacity_timeout_counts_provider_time_and_backoff_after_a_long_limiter_wait(pool_size: int) -> None:
    from elspeth.contracts.limiter_wait import measuring_limiter_wait
    from elspeth.plugins.infrastructure.pooling import PooledExecutor

    config = _make_config(
        queries={"target": {"input_fields": {"text": "text"}}},
        pool_size=pool_size,
        max_capacity_retry_seconds=1,
    )
    transform, provider = _make_transform_with_mock_provider(config)
    now = 0.0
    backoff = []

    def sleep(seconds: float) -> None:
        nonlocal now
        backoff.append(seconds)
        now += seconds

    def pool_sleep(self, seconds, batch_cancel_event, shutdown_event):
        sleep(seconds)
        return False, seconds * 1000

    def busy(*args, **kwargs):
        nonlocal now
        with measuring_limiter_wait():
            now += 30
        now += 0.75
        raise RateLimitError("busy")

    provider.execute_query.side_effect = busy
    clock = SimpleNamespace(monotonic=lambda: now, sleep=sleep)
    try:
        with (
            patch("elspeth.contracts.limiter_wait.time", clock),
            patch("elspeth.plugins.transforms.llm.service_wait.time", clock),
            patch("elspeth.plugins.infrastructure.pooling.executor.time", clock),
            patch.object(PooledExecutor, "_wait_interruptibly", pool_sleep),
        ):
            result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error" and result.reason["reason"] == "retry_timeout"
        assert provider.execute_query.call_count == 2
        assert len(backoff) == 1 and backoff[0] > 0
        assert result.reason["elapsed_seconds"] == pytest.approx(1.5 + backoff[0])
        assert result.reason["max_seconds"] == 1
    finally:
        transform.close()


@pytest.mark.parametrize("pool_size", [1, 2], ids=["sequential", "pooled"])
@pytest.mark.parametrize("scenario", ["recover", "exhaust", "deadline", "queued"])
def test_query_retry_bounds(pool_size: int, scenario: str) -> None:
    """Retry only the query with malformed structured output, within both limits and without capacity backoff."""
    from elspeth.contracts.config import RuntimeRetryConfig
    from elspeth.contracts.limiter_wait import measuring_limiter_wait
    from elspeth.core.config import RetrySettings
    from elspeth.plugins.infrastructure.pooling.throttle import AIMDThrottle

    config = _make_config(
        queries={
            "first": {"input_fields": {"text": "text"}},
            "second": {"input_fields": {"text": "text"}, "output_fields": [{"suffix": "score", "type": "integer"}]},
        },
        pool_size=pool_size,
        max_capacity_retry_seconds=1 if scenario in {"deadline", "queued"} else 60,
    )
    transform, provider = _make_transform_with_mock_provider(config)
    ctx = _make_ctx()
    ctx.max_attempts = RuntimeRetryConfig.from_settings(RetrySettings(max_attempts=2)).max_attempts
    counts = [0, 0]
    elapsed = 0.0
    from time import monotonic

    clock = SimpleNamespace(monotonic=lambda: monotonic() + elapsed)

    def reply(messages, **kwargs):
        nonlocal elapsed
        query = int(kwargs["response_format"] is not None)
        counts[query] += 1
        if not query:
            content = "kept"
        else:
            if scenario == "deadline":
                elapsed = 2.0
            if scenario == "queued":
                with measuring_limiter_wait():
                    elapsed += 10
            content = "I decline." if counts[query] <= (1 if scenario in {"recover", "queued"} else 2) else '{"score":7}'
        return LLMQueryResult(content=content, model="example", usage=TokenUsage.unknown(), call_id=f"q{query}-{counts[query]}")

    provider.execute_query.side_effect = reply
    try:
        with (
            patch.object(AIMDThrottle, "on_capacity_error", autospec=True) as capacity,
            patch("elspeth.plugins.transforms.llm.service_wait.time", clock),
            patch("elspeth.plugins.infrastructure.pooling.executor.time", clock),
            patch("elspeth.contracts.limiter_wait.time", clock),
        ):
            result = transform._process_row(_make_row(), ctx)
        capacity.assert_not_called()
        attempts = 1 if scenario == "deadline" else 2
        assert counts == [1, attempts]
        recovered = scenario in {"recover", "queued"}
        rejected = [{"call_id": f"q1-{i + 1}", "reason": "json_parse_failed"} for i in range(1 if recovered else attempts)]
        if recovered:
            assert result.status == "success"
            assert result.row["second_score"] == 7
            assert result.success_reason["metadata"]["rejected_attempts"] == rejected
        else:
            assert result.status == "error" and not result.retryable
            assert result.reason["reason"] == "json_parse_failed"
            assert result.reason["attempts"] == attempts
            assert result.reason["rejected_attempts"] == rejected
            assert result.reason["discarded_successful_queries"] == 1
    finally:
        transform.close()


@pytest.mark.parametrize("pool_size", [1, 2], ids=["sequential", "pooled"])
@pytest.mark.parametrize(
    ("outcomes", "budget", "expected_calls", "failure_reason"),
    [
        pytest.param(("bad", "busy", "bad"), 2, 3, "json_parse_failed", id="bad-then-429-then-bad"),
        pytest.param(("busy", "bad", "valid"), 2, 3, None, id="429-then-bad"),
        pytest.param(("bad", "busy", "valid"), 2, 3, None, id="mixed-recovery"),
        pytest.param(("busy", "busy", "valid"), 2, 3, None, id="capacity-only"),
        pytest.param(("bad", "blocked", "valid"), 3, 2, "multi_query_failed", id="terminal-after-rejection"),
    ],
)
def test_query_retry_mixed_failures(
    pool_size: int, outcomes: tuple[str, ...], budget: int, expected_calls: int, failure_reason: str | None
) -> None:
    """Only rejected generations count against the attempts. Capacity keeps the time-based policy."""
    config = _make_config(
        queries={
            "sibling": {"input_fields": {"text": "text"}},
            "target": {"input_fields": {"text": "text"}, "output_fields": [{"suffix": "score", "type": "integer"}]},
        },
        pool_size=pool_size,
    )
    transform, provider = _make_transform_with_mock_provider(config)
    ctx = _make_ctx()
    ctx.max_attempts = budget
    counts = [0, 0]

    def reply(messages, **kwargs):
        query = int(kwargs["response_format"] is not None)
        counts[query] += 1
        index = counts[query] - 1
        if not query:
            assert kwargs["completion_check"] is None
            return LLMQueryResult(content="kept", model="example", usage=TokenUsage.unknown(), call_id="sibling")
        outcome = outcomes[index]
        if outcome == "busy":
            raise RateLimitError("429")
        if outcome == "blocked":
            raise ContentPolicyError("blocked")
        return LLMQueryResult(
            content="{" if outcome == "bad" else '{"score":7}', model="example", usage=TokenUsage.unknown(), call_id=f"target-{index}"
        )

    provider.execute_query.side_effect = reply
    try:
        result = transform._process_row(_make_row(), ctx)
        assert counts == [1, expected_calls]
        if failure_reason is None:
            assert result.status == "success"
            assert result.row["sibling_llm_response"] == "kept" and result.row["target_score"] == 7
            evidence = result.success_reason["metadata"]
        else:
            assert result.status == "error" and not result.retryable
            assert result.reason["reason"] == failure_reason
            assert result.reason["failed_query_name"] == "target"
            assert result.reason["discarded_successful_queries"] == 1
            if failure_reason == "json_parse_failed":
                assert result.reason["attempts"] == expected_calls
            evidence = result.reason
        if "bad" in outcomes:
            assert evidence["rejected_attempts"] == [
                {"call_id": f"target-{index}", "reason": "json_parse_failed"} for index, outcome in enumerate(outcomes) if outcome == "bad"
            ]
        else:
            assert "rejected_attempts" not in evidence
    finally:
        transform.close()


@pytest.mark.parametrize("pool_size", [1, 2], ids=["sequential", "pooled"])
@pytest.mark.parametrize("scenario", ["recover", "exhaust", "shutdown"])
def test_renderer_loss_has_an_independent_budget_and_reuses_prepared_image(pool_size: int, scenario: str) -> None:
    from elspeth.plugins.infrastructure.pooling.throttle import AIMDThrottle
    from elspeth.plugins.infrastructure.templates import TemplateWorkerLostError
    from elspeth.plugins.transforms.llm.templates import PromptTemplate
    from tests.unit.plugins.llm.test_image_binding_strategies import PNG_SHA256, FakePayloadStore

    config = _make_config(
        queries={"item": {"input_fields": {"text": "text"}, "output_fields": [{"suffix": "score", "type": "integer"}]}},
        pool_size=pool_size,
        image_inputs=[{"field": "pic", "format": "png"}],
    )
    transform, provider = _make_transform_with_mock_provider(config)
    store = FakePayloadStore()
    transform._payload_store = store
    ctx = _make_ctx()
    ctx.max_attempts = 2
    ctx.shutdown_event = threading.Event()
    render = PromptTemplate.render_with_metadata
    renders = 0

    def transient_loss(template, row, *, contract):
        nonlocal renders
        renders += 1
        if scenario == "shutdown":
            ctx.shutdown_event.set()
        if renders == 1 or scenario == "exhaust":
            raise TemplateWorkerLostError("worker unavailable")
        return render(template, row, contract=contract)

    provider.execute_query.side_effect = [
        LLMQueryResult(content=content, model="example", usage=TokenUsage.unknown(), call_id=f"call-{i}")
        for i, content in enumerate(["{", '{"score":7}'])
    ]
    try:
        with (
            patch.object(PromptTemplate, "render_with_metadata", transient_loss),
            patch.object(AIMDThrottle, "on_capacity_error", autospec=True) as capacity,
        ):
            result = transform._process_row(_make_row({"text": "hello", "pic": PNG_SHA256}), ctx)
        capacity.assert_not_called()
        assert renders == (1 if scenario == "shutdown" else 2)
        if scenario == "recover":
            assert result.status == "success" and result.row["item_score"] == 7
            assert store.retrieve_calls == [PNG_SHA256]
            assert provider.execute_query.call_count == 2
            assert provider.execute_query.call_args_list[0].args == provider.execute_query.call_args_list[1].args
            assert result.success_reason["metadata"]["rejected_attempts"] == [{"call_id": "call-0", "reason": "json_parse_failed"}]
        else:
            provider.execute_query.assert_not_called()
            assert store.retrieve_calls == []
            assert result.status == "error" and not result.retryable
            assert "rejected_attempts" not in result.reason
            if scenario == "exhaust":
                assert result.reason["reason"] == "retry_exhausted"
                assert result.reason["error_type"] == "TemplateWorkerLostError" and result.reason["attempts"] == 2
            else:
                assert result.reason["reason"] == "shutdown_requested"
    finally:
        transform.close()


@pytest.mark.parametrize("pool_size", [1, 2], ids=["sequential", "pooled"])
@pytest.mark.parametrize("outcome", ["recover", "exhaust", "result-check"])
def test_rejections_follow_query_order_through_row_disposition(pool_size: int, outcome: str) -> None:
    """Retain every rejected call across queries, including a recovered sibling discarded by row policy."""
    spec = {"input_fields": {"text": "text"}, "output_fields": [{"suffix": "score", "type": "integer"}]}
    config = _make_config(
        queries={"first": {**spec, "response_format": "standard"}, "second": {**spec, "response_format": "structured"}},
        pool_size=pool_size,
    )
    if outcome == "result-check":
        config["result_checks"] = [{"name": "accept", "expression": "row['second_score'] > 9"}]
    transform, provider = _make_transform_with_mock_provider(config)
    ctx = _make_ctx()
    ctx.max_attempts = 2
    counts = [0, 0]

    def reply(messages, **kwargs):
        query = int(kwargs["response_format"]["type"] == "json_schema")
        counts[query] += 1
        bad = counts[query] == 1 or (query == 1 and outcome == "exhaust")
        return LLMQueryResult(
            content="{}" if bad else '{"score":7}', model="example", usage=TokenUsage.unknown(), call_id=f"q{query}-{counts[query]}"
        )

    provider.execute_query.side_effect = reply
    try:
        result = transform._process_row(_make_row(), ctx)
        assert counts == [2, 2]
        rejected = [{"call_id": f"q{i}-1", "reason": "missing_output_field"} for i in (0, 1)]
        if outcome == "recover":
            assert result.status == "success"
            assert result.row["first_score"] == result.row["second_score"] == 7
            assert result.success_reason["metadata"]["rejected_attempts"] == rejected
            assert "rejected_attempts" not in result.row
        else:
            assert result.status == "error" and not result.retryable and result.row is None
            if outcome == "exhaust":
                assert result.reason["failed_query_name"] == "second"
                assert result.reason["discarded_successful_queries"] == 1
                rejected.append({"call_id": "q1-2", "reason": "missing_output_field"})
            else:
                assert result.reason["reason"] == "validation_failed"
            assert result.reason["rejected_attempts"] == rejected
    finally:
        transform.close()


@pytest.mark.parametrize("multi", [False, True], ids=["single", "query"])
@pytest.mark.parametrize("response_format", ["standard", "structured"])
@pytest.mark.parametrize("valid", [True, False], ids=["accepted", "rejected"])
def test_structured_completion_shares_one_parse_with_audit(multi: bool, response_format: str, valid: bool) -> None:
    """The provider and transform agree on fenced JSON before reporting success to either audit channel."""
    from elspeth.plugins.infrastructure.clients.llm import MalformedGenerationError
    from elspeth.plugins.transforms.llm.langfuse import LangfuseTracer
    from elspeth.plugins.transforms.llm.validation import extract_structured_fields

    contract = {"response_format": response_format, "output_fields": [{"suffix": "score", "type": "integer"}]}
    config = _make_config(queries={"item": {"input_fields": {"text": "text"}, **contract}}) if multi else _make_config(**contract)
    transform, provider = _make_transform_with_mock_provider(config)
    tracer = Mock(spec=LangfuseTracer)
    transform._tracer = tracer
    ctx = _make_ctx()
    ctx.max_attempts = 1
    payload = '{"score":7.0}' if valid else '{"score":false}'
    content = f"```json\n{payload}\n```"

    def reply(messages, *, completion_check: CompletionCheck, **kwargs) -> LLMQueryResult:
        failure = completion_check(content)
        if valid:
            assert failure is None
        else:
            assert failure is not None and failure["reason"] == "field_type_mismatch"
        return LLMQueryResult(content=content, model="example", usage=TokenUsage.unknown(), call_id="attempt")

    provider.execute_query.side_effect = reply
    try:
        with patch("elspeth.plugins.transforms.llm.transform.extract_structured_fields", wraps=extract_structured_fields) as extract:
            if valid:
                result = transform._process_row(_make_row(), ctx)
                assert result.status == "success"
                assert result.row["item_score" if multi else "score"] == 7
                assert result.row["item_llm_response" if multi else "llm_response"] == payload
            elif multi:
                result = transform._process_row(_make_row(), ctx)
                assert result.status == "error" and not result.retryable
                assert result.reason["reason"] == "field_type_mismatch"
            else:
                with pytest.raises(MalformedGenerationError) as caught:
                    transform._process_row(_make_row(), ctx)
                assert caught.value.rejection() == {"reason": "field_type_mismatch", "call_id": "attempt"}
            assert extract.call_count == 1
        assert tracer.record_success.call_count == int(valid)
        assert tracer.record_error.call_count == int(not valid)
    finally:
        transform.close()


@pytest.mark.parametrize("structured", [False, True], ids=["plain", "structured"])
@pytest.mark.parametrize("blank", [False, True], ids=["partial", "empty"])
def test_length_requires_structured_contract(structured: bool, blank: bool) -> None:
    """K1. Length is repeatable only with declared output fields, including a blank completion."""
    from elspeth.plugins.infrastructure.clients.llm import MalformedGenerationError, classify_empty_completion

    config = _make_config()
    if structured:
        config["output_fields"] = [{"suffix": "score", "type": "integer"}]
    transform, provider = _make_transform_with_mock_provider(config)
    if blank:
        error = classify_empty_completion("length", refused=False)
        error.call_id = "length"
        provider.execute_query.side_effect = error
    else:
        provider.execute_query.return_value = LLMQueryResult(
            content="{", model="example", usage=TokenUsage.unknown(), finish_reason=FinishReason.LENGTH, call_id="length"
        )
    if structured:
        with pytest.raises(MalformedGenerationError) as caught:
            transform._process_row(_make_row(), _make_ctx())
        assert caught.value.rejection() == {"call_id": "length", "reason": "response_truncated"}
    else:
        result = transform._process_row(_make_row(), _make_ctx())
        assert result.status == "error" and not result.retryable


@pytest.mark.parametrize("mode", ["single", "sequential", "pooled"])
@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("wire", "malformed_response"),
        ("empty", "empty_completion"),
        ("tools", "unexpected_tool_calls"),
        ("length", "response_truncated"),
        ("empty_length", "response_truncated"),
        ("plain_length", None),
        ("plain_empty_length", None),
        ("prose", "json_parse_failed"),
        ("array", "invalid_json_type"),
        ("missing", "missing_output_field"),
        ("wrong_type", "field_type_mismatch"),
        ("refusal", None),
        ("filter", None),
        ("unknown", None),
    ],
    ids=[
        "wire",
        "empty",
        "tools",
        "length",
        "empty_length",
        "plain_length",
        "plain_empty_length",
        "prose",
        "array",
        "missing",
        "wrong_type",
        "refusal",
        "filter",
        "unknown",
    ],
)
def test_generation_policy_by_path(mode: str, kind: str, reason: str | None) -> None:
    """Every strategy retries contract failures and stops on declared decisions and unstructured truncation."""
    from elspeth.plugins.infrastructure.clients.llm import MalformedGenerationError, classify_empty_completion

    fields = {} if kind.startswith("plain") or kind in ("empty", "tools") else {"output_fields": [{"suffix": "score", "type": "integer"}]}
    config = (
        _make_config(**fields)
        if mode == "single"
        else _make_config(queries={"item": {"input_fields": {"text": "text"}, **fields}}, pool_size=2 if mode == "pooled" else 1)
    )
    transform, provider = _make_transform_with_mock_provider(config)

    def reply(content, finish=FinishReason.STOP):
        return LLMQueryResult(content=content, model="example", usage=TokenUsage.unknown(), finish_reason=finish, call_id="initial")

    if kind == "wire":
        first = MalformedGenerationError("malformed_response", call_id="initial")
    elif kind in ("empty", "empty_length", "plain_empty_length", "refusal"):
        first = classify_empty_completion("length" if kind.endswith("length") else "stop", refused=kind == "refusal")
        first.call_id = "initial"
    else:
        finish = {
            "tools": FinishReason.TOOL_CALLS,
            "length": FinishReason.LENGTH,
            "plain_length": FinishReason.LENGTH,
            "filter": FinishReason.CONTENT_FILTER,
            "unknown": UnrecognizedFinishReason("unknown"),
        }.get(kind, FinishReason.STOP)
        first = reply({"array": "[]", "missing": "{}", "wrong_type": '{"score":false}'}.get(kind, "I decline."), finish)
    provider.execute_query.side_effect = [first, reply('{"score":7}')]
    try:
        if mode == "single" and reason is not None:
            with pytest.raises(MalformedGenerationError) as caught:
                transform._process_row(_make_row(), _make_ctx())
            assert caught.value.retryable and caught.value.rejection() == {"reason": reason, "call_id": "initial"}
            return
        result = transform._process_row(_make_row(), _make_ctx())
        if reason is None:
            assert provider.execute_query.call_count == 1
            assert result.status == "error" and not result.retryable
        else:
            assert provider.execute_query.call_count == 2
            assert result.status == "success"
            assert result.success_reason["metadata"]["rejected_attempts"] == [{"reason": reason, "call_id": "initial"}]
    finally:
        transform.close()
