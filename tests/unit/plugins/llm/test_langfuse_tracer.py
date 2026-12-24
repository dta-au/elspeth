# tests/unit/plugins/llm/test_langfuse_tracer.py
"""Tests for LangfuseTracer extraction.

Verifies the extracted Langfuse tracing utilities work correctly:
- Factory returns correct tracer type based on config
- Active tracer records success/error with correct metadata
- No-op tracer is silent
- Failures are logged via structlog (No Silent Failures)
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace, TracebackType
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest

import elspeth.contracts.errors as contract_errors
from elspeth.contracts.token_usage import TokenUsage
from elspeth.plugins.transforms.llm.langfuse import (
    ActiveLangfuseTracer,
    LangfuseTracer,
    NoOpLangfuseTracer,
    create_langfuse_tracer,
)
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig, LangfuseTracingConfig
from tests.fixtures.mock_audit import mock_audit_authority, mock_item_audit_authority

_ROW_PARENT = LLMAuditParent.for_row(**mock_item_audit_authority(), state_id="state-1", token_id="tok-1")
_OPERATION_PARENT = LLMAuditParent.for_operation(
    coordination_token=mock_audit_authority()["coordination_token"], operation_id="operation-1"
)


@dataclass
class FakeGeneration:
    update_calls: list[dict[str, Any]] = field(default_factory=list)
    update_error: Exception | None = None

    def update(self, **kwargs: Any) -> None:
        if self.update_error is not None:
            raise self.update_error
        self.update_calls.append(kwargs)


@dataclass
class RecordingObservation:
    value: Any
    enter_calls: int = 0
    exit_calls: int = 0

    def __enter__(self) -> Any:
        self.enter_calls += 1
        return self.value

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        self.exit_calls += 1
        return False


@dataclass
class FakeLangfuseClient:
    generation: FakeGeneration = field(default_factory=FakeGeneration)
    observation_calls: list[dict[str, Any]] = field(default_factory=list)
    start_error: Exception | None = None
    flush_error: Exception | None = None
    flush_calls: int = 0

    def start_as_current_observation(self, **kwargs: Any) -> RecordingObservation:
        if self.start_error is not None:
            raise self.start_error
        self.observation_calls.append(kwargs)
        value = self.generation if kwargs.get("as_type") == "generation" else object()
        return RecordingObservation(value=value)

    def flush(self) -> None:
        self.flush_calls += 1
        if self.flush_error is not None:
            raise self.flush_error


@dataclass
class FakeLangfuseSDK:
    public_key: str
    secret_key: str
    host: str
    tracing_enabled: bool
    # Models the SDK's per-public_key resource manager: a fresh key binds the
    # exporter to exactly this client's host and secret_key.
    _resources: SimpleNamespace = field(init=False)

    def __post_init__(self) -> None:
        self._resources = SimpleNamespace(base_url=self.host, secret_key=self.secret_key)


# ── Factory tests ──────────────────────────────────────────────────


class TestCreateLangfuseTracer:
    """Tests for the create_langfuse_tracer factory."""

    def test_create_with_none_config_returns_noop(self) -> None:
        tracer = create_langfuse_tracer(
            transform_name="test_transform",
            tracing_config=None,
        )
        assert isinstance(tracer, NoOpLangfuseTracer)

    def test_create_with_non_langfuse_config_returns_noop(self) -> None:
        config = AzureAITracingConfig(connection_string="test")
        tracer = create_langfuse_tracer(
            transform_name="test_transform",
            tracing_config=config,
        )
        assert isinstance(tracer, NoOpLangfuseTracer)

    @patch.dict("sys.modules", {"langfuse": SimpleNamespace(Langfuse=FakeLangfuseSDK)})
    def test_create_with_langfuse_config_returns_active_tracer(self) -> None:
        # Must import inside patched context so the langfuse import resolves
        from elspeth.plugins.transforms.llm.langfuse import (
            ActiveLangfuseTracer as PatchedActiveTracer,
        )
        from elspeth.plugins.transforms.llm.langfuse import (
            create_langfuse_tracer as patched_create,
        )

        config = LangfuseTracingConfig(
            public_key="pk-test",
            secret_key="sk-test",
            host="https://test.langfuse.com",
        )
        with patch("elspeth.plugins.transforms.llm.langfuse.logger") as mock_logger:
            tracer = patched_create(
                transform_name="test_transform",
                tracing_config=config,
            )
        assert isinstance(tracer, PatchedActiveTracer)
        assert tracer.transform_name == "test_transform"
        mock_logger.info.assert_not_called()

    def test_create_langfuse_not_installed_raises_runtime_error(self) -> None:
        import builtins

        config = LangfuseTracingConfig(
            public_key="pk-test",
            secret_key="sk-test",
            host="https://test.langfuse.com",
        )

        real_import = builtins.__import__

        def mock_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "langfuse":
                raise ImportError("No module named 'langfuse'")
            return real_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", new=mock_import),
            pytest.raises(RuntimeError, match=r"langfuse.*not installed"),
        ):
            create_langfuse_tracer(
                transform_name="test_transform",
                tracing_config=config,
            )


# ── NoOp tracer tests ─────────────────────────────────────────────


class TestNoOpLangfuseTracer:
    """Tests for the no-op tracer implementation."""

    def test_noop_tracer_record_success_is_silent(self) -> None:
        tracer = NoOpLangfuseTracer()
        # Should not raise
        tracer.record_success(
            parent=_ROW_PARENT,
            query_name="test",
            prompt="hello",
            response_content="world",
            model="gpt-4",
            usage=TokenUsage.known(10, 20),
        )

    def test_noop_tracer_record_error_is_silent(self) -> None:
        tracer = NoOpLangfuseTracer()
        # Should not raise
        tracer.record_error(
            parent=_ROW_PARENT,
            query_name="test",
            prompt="hello",
            error_message="something failed",
            model="gpt-4",
        )

    def test_flush_when_noop_is_silent(self) -> None:
        tracer = NoOpLangfuseTracer()
        # Should not raise
        tracer.flush()

    def test_noop_tracer_matches_protocol_signature(self) -> None:
        """Verify NoOpLangfuseTracer has explicit parameter signatures.

        This ensures mypy can catch signature drift between Protocol and
        implementations — no *args/**kwargs escape hatches.
        """
        import inspect

        method_pairs = (
            ("record_success", LangfuseTracer.record_success, NoOpLangfuseTracer.record_success),
            ("record_error", LangfuseTracer.record_error, NoOpLangfuseTracer.record_error),
            ("flush", LangfuseTracer.flush, NoOpLangfuseTracer.flush),
        )
        for method_name, protocol_method, impl_method in method_pairs:
            protocol_sig = inspect.signature(protocol_method)
            impl_sig = inspect.signature(impl_method)

            # Parameter names and kinds must match (ignoring self)
            protocol_params = [(name, p.kind, p.default) for name, p in protocol_sig.parameters.items() if name != "self"]
            impl_params = [(name, p.kind, p.default) for name, p in impl_sig.parameters.items() if name != "self"]

            assert protocol_params == impl_params, (
                f"NoOpLangfuseTracer.{method_name} signature drifted from Protocol: Protocol={protocol_params}, Impl={impl_params}"
            )


# ── Active tracer tests ───────────────────────────────────────────


class TestActiveLangfuseTracer:
    """Tests for the active Langfuse tracer."""

    def _make_tracer(self) -> tuple[ActiveLangfuseTracer, FakeLangfuseClient]:
        """Create an ActiveLangfuseTracer with a recording Langfuse client."""
        client = FakeLangfuseClient()
        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)
        return tracer, client

    def test_record_success_creates_span_and_generation(self) -> None:
        tracer, client = self._make_tracer()

        tracer.record_success(
            parent=_ROW_PARENT,
            query_name="classify",
            prompt="Classify this",
            response_content="positive",
            model="gpt-4",
        )

        assert [call["as_type"] for call in client.observation_calls] == ["span", "generation"]
        assert len(client.generation.update_calls) == 1
        call_kwargs = client.generation.update_calls[0]
        assert call_kwargs["output"] == "positive"

    def test_record_success_with_usage_updates_generation(self) -> None:
        tracer, client = self._make_tracer()

        tracer.record_success(
            parent=_ROW_PARENT,
            query_name="classify",
            prompt="Classify this",
            response_content="positive",
            model="gpt-4",
            usage=TokenUsage.known(10, 20),
        )

        call_kwargs = client.generation.update_calls[0]
        assert call_kwargs["usage_details"] == {"input": 10, "output": 20}

    def test_record_success_without_usage_skips_usage_details(self) -> None:
        tracer, client = self._make_tracer()

        tracer.record_success(
            parent=_ROW_PARENT,
            query_name="classify",
            prompt="Classify this",
            response_content="positive",
            model="gpt-4",
            usage=None,
        )

        call_kwargs = client.generation.update_calls[0]
        assert "usage_details" not in call_kwargs
        assert "metadata" not in call_kwargs

    def test_record_success_with_latency_includes_metadata(self) -> None:
        tracer, client = self._make_tracer()

        tracer.record_success(
            parent=_ROW_PARENT,
            query_name="classify",
            prompt="Classify this",
            response_content="positive",
            model="gpt-4",
            latency_ms=42.5,
            limiter_wait_ms=0.0,
        )

        call_kwargs = client.generation.update_calls[0]
        assert call_kwargs["metadata"] == {"latency_ms": 42.5, "limiter_wait_ms": 0.0}

    def test_record_success_with_extra_metadata_merges(self) -> None:
        """Verify extra_metadata is merged into span metadata."""
        client = FakeLangfuseClient()
        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)

        tracer.record_success(
            parent=_ROW_PARENT,
            query_name="classify",
            prompt="test",
            response_content="result",
            model="gpt-4",
            extra_metadata={"deployment": "prod-east"},
        )

        # The first call to start_as_current_observation creates the span
        span_call_kwargs = client.observation_calls[0]
        assert span_call_kwargs["metadata"]["deployment"] == "prod-east"
        assert span_call_kwargs["metadata"]["token_id"] == "tok-1"
        assert span_call_kwargs["metadata"]["state_id"] == "state-1"

    def test_operation_parent_uses_operation_metadata_without_fake_token(self) -> None:
        tracer, client = self._make_tracer()

        tracer.record_success(
            parent=_OPERATION_PARENT,
            query_name="source",
            prompt="Generate one row",
            response_content="result",
            model="served-model",
        )

        metadata = client.observation_calls[0]["metadata"]
        assert metadata["operation_id"] == "operation-1"
        assert "state_id" not in metadata
        assert "token_id" not in metadata

    def test_record_error_sets_error_level(self) -> None:
        tracer, client = self._make_tracer()

        tracer.record_error(
            parent=_ROW_PARENT,
            query_name="classify",
            prompt="Classify this",
            error_message="rate limited",
            model="gpt-4",
        )

        call_kwargs = client.generation.update_calls[0]
        assert call_kwargs["level"] == "ERROR"
        assert call_kwargs["status_message"] == "rate limited"

    def test_record_error_with_latency_includes_metadata(self) -> None:
        tracer, client = self._make_tracer()

        tracer.record_error(
            parent=_ROW_PARENT,
            query_name="classify",
            prompt="Classify this",
            error_message="timeout",
            model="gpt-4",
            latency_ms=5000.0,
        )

        call_kwargs = client.generation.update_calls[0]
        assert call_kwargs["metadata"] == {"latency_ms": 5000.0}

    def test_record_error_without_dispatch_reports_only_measured_wait(self) -> None:
        tracer, client = self._make_tracer()
        tracer.record_error(
            parent=_ROW_PARENT,
            query_name="classify",
            prompt="Classify this",
            error_message="wait cap exceeded",
            model="gpt-4",
            limiter_wait_ms=5000.0,
        )
        assert client.generation.update_calls[0]["metadata"] == {"limiter_wait_ms": 5000.0}

    def test_record_exception_logs_warning(self) -> None:
        """Tracing failures go to structlog only — No Silent Failures."""
        client = FakeLangfuseClient(start_error=RuntimeError("Langfuse down"))

        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)

        with patch("elspeth.plugins.transforms.llm.langfuse._handle_trace_failure", autospec=True) as mock_handler:
            tracer.record_success(
                parent=_ROW_PARENT,
                query_name="classify",
                prompt="test",
                response_content="result",
                model="gpt-4",
            )
            mock_handler.assert_called_once()
            assert mock_handler.call_args[0][0] == "langfuse_trace_failed"
            assert mock_handler.call_args[0][1] == "test_transform"
            assert isinstance(mock_handler.call_args[0][2], RuntimeError)

    def test_flush_calls_client_flush(self) -> None:
        client = FakeLangfuseClient()
        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)

        tracer.flush()
        assert client.flush_calls == 1

    def test_flush_failure_logs_warning(self) -> None:
        """Flush failures should be logged, not raised — No Silent Failures."""
        client = FakeLangfuseClient(flush_error=RuntimeError("Flush failed"))

        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)

        with patch("elspeth.plugins.transforms.llm.langfuse._handle_trace_failure", autospec=True) as mock_handler:
            tracer.flush()
            mock_handler.assert_called_once()
            assert mock_handler.call_args[0][0] == "langfuse_flush_failed"
            assert isinstance(mock_handler.call_args[0][2], RuntimeError)


# ── Containment policy: only TIER_1_ERRORS escape the SDK boundary ─────────


_SDK_DRIFT_ERRORS = (
    TypeError("update() got an unexpected keyword argument 'usage_details'"),
    AttributeError("'Langfuse' object has no attribute 'start_as_current_observation'"),
    KeyError("trace_id"),
    NameError("name 'otel' is not defined"),
)


class TestSdkBoundaryContainment:
    """An exception raised INSIDE the Langfuse SDK is a Tier-3 provider failure
    whatever its Python class; only ELSPETH's own TIER_1_ERRORS propagate
    (elspeth-a1ab69607a).
    """

    @pytest.mark.parametrize("sdk_error", _SDK_DRIFT_ERRORS, ids=lambda e: type(e).__name__)
    def test_sdk_error_inside_generation_update_is_contained_and_recorded(self, sdk_error: Exception) -> None:
        client = FakeLangfuseClient(generation=FakeGeneration(update_error=sdk_error))
        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)

        with patch("elspeth.plugins.transforms.llm.langfuse.logger") as mock_logger:
            tracer.record_success(
                parent=_ROW_PARENT,
                query_name="classify",
                prompt="test",
                response_content="result",
                model="gpt-4",
                usage=TokenUsage.known(10, 20),
            )

        # The row proceeds (no raise) AND the loss is recorded with the traceback.
        mock_logger.warning.assert_called_once()
        args, kwargs = mock_logger.warning.call_args
        assert args == ("langfuse_trace_failed",)
        assert kwargs["plugin"] == "test_transform"
        assert kwargs["error_type"] == type(sdk_error).__name__
        assert kwargs["exc_info"] is True

    def test_sdk_type_error_inside_error_trace_is_contained_and_recorded(self) -> None:
        client = FakeLangfuseClient(generation=FakeGeneration(update_error=TypeError("unexpected keyword argument 'level'")))
        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)

        with patch("elspeth.plugins.transforms.llm.langfuse.logger") as mock_logger:
            tracer.record_error(
                parent=_ROW_PARENT,
                query_name="classify",
                prompt="test",
                error_message="rate limited",
                model="gpt-4",
            )

        mock_logger.warning.assert_called_once()
        args, kwargs = mock_logger.warning.call_args
        assert args == ("langfuse_error_trace_failed",)
        assert kwargs["error_type"] == "TypeError"
        assert kwargs["exc_info"] is True

    def test_sdk_attribute_error_inside_flush_is_contained_and_recorded(self) -> None:
        client = FakeLangfuseClient(flush_error=AttributeError("'Langfuse' object has no attribute 'flush'"))
        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)

        with patch("elspeth.plugins.transforms.llm.langfuse.logger") as mock_logger:
            tracer.flush()

        mock_logger.warning.assert_called_once()
        args, kwargs = mock_logger.warning.call_args
        assert args == ("langfuse_flush_failed",)
        assert kwargs["error_type"] == "AttributeError"
        assert kwargs["exc_info"] is True

    def test_tier_1_error_inside_record_success_propagates(self) -> None:
        assert issubclass(contract_errors.FrameworkBugError, contract_errors.TIER_1_ERRORS)
        client = FakeLangfuseClient(start_error=contract_errors.FrameworkBugError("invariant broken"))
        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)

        with (
            patch("elspeth.plugins.transforms.llm.langfuse.logger") as mock_logger,
            pytest.raises(contract_errors.FrameworkBugError, match="invariant broken"),
        ):
            tracer.record_success(
                parent=_ROW_PARENT,
                query_name="classify",
                prompt="test",
                response_content="result",
                model="gpt-4",
            )
        mock_logger.warning.assert_not_called()

    def test_tier_1_error_inside_record_error_propagates(self) -> None:
        client = FakeLangfuseClient(generation=FakeGeneration(update_error=contract_errors.AuditIntegrityError("audit broken")))
        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)

        with pytest.raises(contract_errors.AuditIntegrityError, match="audit broken"):
            tracer.record_error(
                parent=_ROW_PARENT,
                query_name="classify",
                prompt="test",
                error_message="rate limited",
                model="gpt-4",
            )

    def test_tier_1_error_inside_flush_propagates(self) -> None:
        client = FakeLangfuseClient(flush_error=contract_errors.FrameworkBugError("invariant broken"))
        tracer = ActiveLangfuseTracer(transform_name="test_transform", client=client)

        with pytest.raises(contract_errors.FrameworkBugError, match="invariant broken"):
            tracer.flush()


def test_real_langfuse_sdk_exports_success_and_error_generations(monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK signature drift must fail through missing spans or attributes.

    Keep the real client, observations, updates, and batch span processor. Only
    replace the exporter and HTTP transport so the test cannot send telemetry.
    An isolated provider avoids changing the process-global tracing provider.
    """
    import langfuse
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    existing_threads = set(threading.enumerate())
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    http_client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    real_client_type = langfuse.Langfuse
    monkeypatch.setattr(
        langfuse,
        "Langfuse",
        partial(real_client_type, tracer_provider=provider, httpx_client=http_client, span_exporter=exporter),
    )
    # A separate resource-manager key prevents sharing SDK state with other
    # tracing tests; shutdown below joins this client's background workers.
    config = LangfuseTracingConfig(
        public_key=f"pk-test-{uuid4().hex}",
        secret_key="test-only",
        host="https://langfuse.example.invalid",
    )
    tracer = create_langfuse_tracer("test_transform", config)
    assert isinstance(tracer, ActiveLangfuseTracer)
    assert isinstance(tracer.client, real_client_type)
    try:
        with patch("elspeth.plugins.transforms.llm.langfuse._handle_trace_failure", autospec=True) as trace_failure:
            tracer.record_success(
                parent=_ROW_PARENT,
                query_name="classify",
                prompt="Classify this",
                system_prompt="Return one label",
                response_content="positive",
                model="test-model",
                usage=TokenUsage.known(10, 20),
                latency_ms=42.5,
                extra_metadata={"deployment": "test-deployment"},
            )
            tracer.record_error(
                parent=_OPERATION_PARENT,
                query_name="source",
                prompt="Generate one row",
                error_message="rate limited",
                model="test-model",
                latency_ms=5000.0,
            )
            tracer.flush()
        trace_failure.assert_not_called()

        spans = exporter.get_finished_spans()
        assert len(spans) == 4
        generations = [span for span in spans if span.name == "llm_call"]
        parents = {span.context.span_id: span for span in spans if span.name == "elspeth.test_transform"}
        assert len(generations) == len(parents) == 2
        for generation in generations:
            assert generation.parent is not None
            parent = parents[generation.parent.span_id]
            assert generation.context.trace_id == parent.context.trace_id
            assert parent.parent is None
            # SDK 5 uses ingestion-v4 JSON encoding for metadata values.
            assert json.loads(parent.attributes["langfuse.observation.metadata.plugin"]) == "test_transform"
            assert generation.attributes["langfuse.observation.type"] == "generation"
            assert generation.attributes["langfuse.observation.model.name"] == "test-model"
            if json.loads(parent.attributes["langfuse.observation.metadata.query"]) == "classify":
                assert json.loads(parent.attributes["langfuse.observation.metadata.state_id"]) == "state-1"
                assert json.loads(parent.attributes["langfuse.observation.metadata.token_id"]) == "tok-1"
                assert json.loads(parent.attributes["langfuse.observation.metadata.deployment"]) == "test-deployment"
                assert json.loads(generation.attributes["langfuse.observation.input"]) == [
                    {"role": "system", "content": "Return one label"},
                    {"role": "user", "content": "Classify this"},
                ]
                assert generation.attributes["langfuse.observation.output"] == "positive"
                assert json.loads(generation.attributes["langfuse.observation.usage_details"]) == {"input": 10, "output": 20}
                assert generation.attributes["langfuse.observation.metadata.latency_ms"] == "42.5"
            else:
                assert json.loads(parent.attributes["langfuse.observation.metadata.query"]) == "source"
                assert json.loads(parent.attributes["langfuse.observation.metadata.operation_id"]) == "operation-1"
                assert "langfuse.observation.metadata.state_id" not in parent.attributes
                assert "langfuse.observation.metadata.token_id" not in parent.attributes
                assert json.loads(generation.attributes["langfuse.observation.input"]) == [
                    {"role": "user", "content": "Generate one row"},
                ]
                assert generation.attributes["langfuse.observation.level"] == "ERROR"
                assert generation.attributes["langfuse.observation.status_message"] == "rate limited"
                assert generation.attributes["langfuse.observation.metadata.latency_ms"] == "5000.0"
    finally:
        tracer.client.shutdown()
        # SDK shutdown leaves its separate prompt-refresh manager until atexit.
        # Join it here so this real-client test leaves no worker in pytest.
        tracer.client._resources.prompt_cache._task_manager.shutdown()
        provider.shutdown()
        http_client.close()
        assert not [thread.name for thread in threading.enumerate() if thread not in existing_threads]
