"""One-call, one-row lifecycle contract for the source-native LLM plugin."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Generator
from io import StringIO
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

from elspeth.contracts import CallType, Determinism, RunMode, SourceRow
from elspeth.contracts.call_mode import CallModeSession
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError, LimiterWaitExceeded, TelemetryExporterError
from elspeth.contracts.events import ResourceCleanupFailed
from elspeth.contracts.plugin_capabilities import CapabilityDeclaration, PluginCapability, WebConfigAuthority
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.plugin_semantics import ContentKind, TextFraming
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.contracts.token_usage import TokenUsage
from elspeth.engine.admission import WorkAdmissionRefused
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.infrastructure.clients.llm import LLMClientError, RateLimitError
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.sources.llm import LLMSource
from elspeth.plugins.transforms.llm import populate_llm_operational_fields
from elspeth.plugins.transforms.llm.langfuse import NoOpLangfuseTracer
from elspeth.plugins.transforms.llm.provider import FinishReason, LLMAuditParent, LLMQueryResult
from elspeth.plugins.transforms.llm.providers.azure import AzureLLMProvider
from elspeth.plugins.transforms.llm.providers.bedrock import BedrockLLMProvider
from elspeth.plugins.transforms.llm.providers.gateway import GatewayLLMProvider
from elspeth.plugins.transforms.llm.providers.openrouter import OPENROUTER_BASE_URL, OpenRouterLLMProvider
from elspeth.telemetry.exporters.console import ConsoleExporter
from tests.fixtures.factories import make_operation_context
from tests.unit.plugins.sources.llm.conftest import FakeProvider, RecordingTracer


def _install_provider(source: LLMSource, provider: FakeProvider) -> None:
    original = source._provider
    if original is not None:
        original.close()
    source._provider = provider


def _mode_context(source_context: PluginContext, *, mode: RunMode, session: Any) -> PluginContext:
    return PluginContext(
        run_id=source_context.run_id,
        node_id=source_context.node_id,
        config={},
        landscape=source_context.landscape,
        operation_id=source_context.operation_id,
        coordination_token=source_context.coordination_token,
        run_mode=mode,
        replay_from="source-run",
        call_mode_session=session,
    )


@pytest.mark.parametrize("provider_name", ["azure", "bedrock", "openrouter", "gateway"])
@pytest.mark.parametrize("source_problem", ["missing", "ambiguous"])
def test_verify_source_matches_request_before_provider_construction(
    provider_name: str,
    source_problem: str,
    provider_configs: dict[str, dict[str, Any]],
    source_context: PluginContext,
) -> None:
    class VerifySession:
        mode = RunMode.VERIFY

        def preflight_verify_request(self, **kwargs: Any) -> str:
            assert kwargs["call_type"] is CallType.LLM
            assert kwargs["current_operation_id"] == source_context.operation_id
            assert kwargs["current_state_id"] is None
            assert kwargs["request_data"]["model"]
            if provider_name == "azure":
                assert "max_tokens" not in kwargs["request_data"]
            raise AuditIntegrityError(f"Source request is {source_problem}")

    source = LLMSource(provider_configs[provider_name])
    ctx = _mode_context(source_context, mode=RunMode.VERIFY, session=VerifySession())
    with patch.object(source, "_create_provider", side_effect=AssertionError("provider construction is forbidden")) as construct:
        source.on_start(ctx)
        construct.assert_not_called()
        with pytest.raises(AuditIntegrityError, match=source_problem):
            list(source.load(ctx))
    construct.assert_not_called()


@pytest.mark.parametrize("provider_name", ["azure", "bedrock", "openrouter", "gateway"])
def test_replay_source_startup_does_not_construct_provider(
    provider_name: str,
    provider_configs: dict[str, dict[str, Any]],
    source_context: PluginContext,
) -> None:
    class ReplaySession:
        mode = RunMode.REPLAY

    source = LLMSource(provider_configs[provider_name])
    ctx = _mode_context(source_context, mode=RunMode.REPLAY, session=ReplaySession())
    with patch.object(source, "_create_provider", side_effect=AssertionError("provider construction is forbidden")) as construct:
        source.on_start(ctx)
        with pytest.raises(FrameworkBugError, match="archived source rows"):
            source.load(ctx)
    construct.assert_not_called()


def test_verify_source_constructs_provider_only_after_request_preflight(
    openrouter_config: Any,
    source_context: PluginContext,
) -> None:
    events: list[str] = []

    class VerifySession:
        mode = RunMode.VERIFY

        def preflight_verify_request(self, **kwargs: Any) -> str:
            assert kwargs["current_operation_id"] == source_context.operation_id
            events.append("preflight")
            return "source-call"

    source = LLMSource(openrouter_config())
    ctx = _mode_context(source_context, mode=RunMode.VERIFY, session=VerifySession())
    provider = FakeProvider()

    def construct(*args: Any, **kwargs: Any) -> FakeProvider:
        assert events == ["preflight"]
        events.append("construct")
        return provider

    with patch.object(source, "_create_provider", side_effect=construct):
        source.on_start(ctx)
        assert source._provider is None
        rows = list(source.load(ctx))

    assert len(rows) == 1
    assert events == ["preflight", "construct"]
    assert provider.calls == 1


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_replay_verify_source_rejects_tracing_before_provider_or_exporter_start(
    mode: RunMode,
    provider_configs: dict[str, dict[str, Any]],
    source_context: PluginContext,
) -> None:
    config = dict(provider_configs["azure"])
    config["tracing"] = {
        "provider": "azure_ai",
        "connection_string": "InstrumentationKey=00000000-0000-0000-0000-000000000000",
    }
    source = LLMSource(config)
    ctx = _mode_context(source_context, mode=mode, session=MagicMock(spec_set=CallModeSession, mode=mode))
    with (
        patch.object(source, "_create_provider", side_effect=AssertionError("provider construction is forbidden")) as construct,
        patch(
            "elspeth.plugins.sources.llm.source.create_langfuse_tracer", side_effect=AssertionError("tracing exporter started")
        ) as tracer,
        patch(
            "elspeth.plugins.sources.llm.source._configure_azure_monitor", side_effect=AssertionError("Azure monitor started")
        ) as monitor,
        pytest.raises(FrameworkBugError, match="tracing"),
    ):
        source.on_start(ctx)

    construct.assert_not_called()
    tracer.assert_not_called()
    monitor.assert_not_called()


def test_azure_source_config_hides_key_repr(provider_configs: dict[str, dict[str, Any]]) -> None:
    from elspeth.plugins.sources.llm.config import AzureOpenAILLMSourceConfig

    config = AzureOpenAILLMSourceConfig.from_dict(provider_configs["azure"])
    assert config.api_key not in repr(config)
    assert config.api_key not in str(config)
    assert config.api_key == provider_configs["azure"]["api_key"]


@pytest.mark.parametrize("temperature", ["omitted", None, 0.0, 0.7])
def test_azure_source_preserves_temperature_wire_contract(
    temperature: str | float | None,
    provider_configs: dict[str, dict[str, Any]],
    source_context: PluginContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    import openai

    requests: list[dict[str, Any]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "source-response",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-4o-2099-01-01",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
            },
        )

    sdk = openai.AzureOpenAI(
        api_key="source-probe",
        azure_endpoint="https://example.openai.azure.com",
        api_version="2024-10-21",
        http_client=httpx.Client(transport=httpx.MockTransport(reply)),
    )
    monkeypatch.setattr(AzureLLMProvider, "_get_underlying_client", lambda self: sdk)
    config = provider_configs["azure"]
    if temperature != "omitted":
        config["temperature"] = temperature
    source = LLMSource(config)
    try:
        source.on_start(source_context)
        rows = list(source.load(source_context))
        assert len(rows) == 1
        assert len(requests) == 1
        assert requests[0]["model"] == config["deployment_name"]
        if temperature is None or temperature == "omitted":
            assert "temperature" not in requests[0]
        else:
            assert requests[0]["temperature"] == temperature
    finally:
        source.close()
        sdk.close()


def _install_runtime_rejecting_schema(source: LLMSource) -> None:
    """Simulate a runtime schema mismatch without authoring an impossible source contract."""
    source._schema_class = create_schema_from_config(
        SchemaConfig(mode="fixed", fields=(FieldDefinition(name="request_id", field_type="str"),)),
        "RejectLLMSourceRuntimeRow",
        allow_coercion=False,
    )


def test_load_calls_provider_once_and_emits_one_transform_compatible_row(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider(
        LLMQueryResult(
            content="```text\nA careful answer\n```",
            usage=TokenUsage.known(prompt_tokens=7, completion_tokens=3),
            model="served-model",
            finish_reason=FinishReason.STOP,
        )
    )
    _install_provider(source, provider)

    rows = list(source.load(source_context))

    assert provider.calls == 1
    operation_id = source_context.operation_id
    assert operation_id is not None
    assert provider.audit_parents == [
        LLMAuditParent.for_operation(operation_id=operation_id, coordination_token=source_context.require_coordination_token())
    ]
    assert provider.messages == [[ChatMessage(role="user", content="Summarise the audit topic.")]]
    assert provider.runtime_preflight_calls == 0
    assert len(rows) == 1
    assert rows[0].source_row_index == 0
    assert rows[0].row == {
        "answer": "A careful answer",
        "answer_usage": {"prompt_tokens": 7, "completion_tokens": 3},
        "answer_model": "served-model",
    }


@pytest.mark.parametrize(
    "usage",
    [
        TokenUsage.unknown(),
        TokenUsage(prompt_tokens=4),
        TokenUsage.known(prompt_tokens=4, completion_tokens=2),
        TokenUsage(prompt_tokens=4, completion_tokens=2, reported_total=99),
    ],
    ids=["unknown", "partial", "known-without-reported-total", "inconsistent-reported-total"],
)
def test_usage_output_matches_transform_operational_helper_exactly(
    source: LLMSource,
    source_context: PluginContext,
    usage: TokenUsage,
) -> None:
    provider = FakeProvider(
        LLMQueryResult(
            content="A careful answer",
            usage=usage,
            model="served-model",
            finish_reason=FinishReason.STOP,
        )
    )
    _install_provider(source, provider)
    expected: dict[str, object] = {}
    populate_llm_operational_fields(expected, "answer", usage=usage, model="served-model")

    row = next(iter(source.load(source_context))).row

    assert row["answer_usage"] == expected["answer_usage"]
    assert row["answer_model"] == expected["answer_model"]


@pytest.mark.parametrize("operation_id", [None, "", "   "])
def test_load_requires_non_empty_operation_id(
    source: LLMSource,
    source_context: PluginContext,
    operation_id: str | None,
) -> None:
    provider = FakeProvider()
    _install_provider(source, provider)
    source_context.operation_id = operation_id

    with pytest.raises(FrameworkBugError, match="operation_id"):
        source.load(source_context)

    assert provider.calls == 0


def test_load_rejects_provider_not_started_before_request(
    openrouter_config: Callable[..., dict[str, Any]],
    source_context: PluginContext,
) -> None:
    source = LLMSource(openrouter_config())

    with pytest.raises(FrameworkBugError, match="on_start"):
        source.load(source_context)


def test_double_load_is_rejected_before_any_request(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider()
    _install_provider(source, provider)

    first = source.load(source_context)
    with pytest.raises(FrameworkBugError, match="only be loaded once"):
        source.load(source_context)

    assert provider.calls == 0
    cast(Generator[SourceRow, None, None], first).close()
    source.close()
    assert provider.close_calls == 1


def test_second_load_after_exhaustion_is_rejected_without_second_request(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider()
    _install_provider(source, provider)

    assert len(list(source.load(source_context))) == 1
    with pytest.raises(FrameworkBugError, match="only be loaded once"):
        source.load(source_context)

    assert provider.calls == 1


def test_provider_error_propagates_and_closes_provider(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider(LLMClientError("provider failed", retryable=False))
    _install_provider(source, provider)

    with pytest.raises(LLMClientError, match="provider failed"):
        list(source.load(source_context))

    assert provider.calls == 1
    assert provider.close_calls == 1
    assert source._provider is None


def test_provider_error_remains_primary_when_close_also_fails(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider(
        LLMClientError("provider failed", retryable=False),
        close_error=RuntimeError("cleanup failed"),
    )
    _install_provider(source, provider)

    with pytest.raises(LLMClientError, match="provider failed"):
        list(source.load(source_context))

    assert provider.close_calls == 1
    assert source._provider is None


def test_provider_error_records_operation_parented_trace(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider(LLMClientError("provider failed", retryable=False), latency_ms=65.5, limiter_wait_ms=0.0)
    tracer = RecordingTracer()
    _install_provider(source, provider)
    source._tracer = tracer

    with pytest.raises(LLMClientError, match="provider failed"):
        list(source.load(source_context))

    operation_id = source_context.operation_id
    assert operation_id is not None
    assert tracer.successes == []
    assert len(tracer.errors) == 1
    assert tracer.errors[0]["parent"] == LLMAuditParent.for_operation(
        operation_id=operation_id, coordination_token=source_context.require_coordination_token()
    )
    assert tracer.errors[0]["prompt"] == "Summarise the audit topic."
    assert tracer.errors[0]["model"] == "openai/gpt-4o-mini"
    assert tracer.errors[0]["latency_ms"] == 65.5
    assert tracer.errors[0]["limiter_wait_ms"] == 0.0


def test_limiter_refusal_traces_only_actual_wait_and_preserves_source_failure(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    refusal = LimiterWaitExceeded("llm", 1.0)
    provider = FakeProvider(refusal, limiter_wait_ms=1001.25)
    tracer = RecordingTracer()
    _install_provider(source, provider)
    source._tracer = tracer

    with pytest.raises(LimiterWaitExceeded) as error:
        list(source.load(source_context))
    assert error.value is refusal
    assert tracer.successes == []
    [trace] = tracer.errors
    assert trace["latency_ms"] is None
    assert trace["limiter_wait_ms"] == 1001.25


def test_bad_provider_result_remains_primary_when_close_also_fails(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider(
        LLMQueryResult(
            content="partial answer",
            usage=TokenUsage.unknown(),
            model="served-model",
            finish_reason=FinishReason.LENGTH,
        ),
        close_error=RuntimeError("cleanup failed"),
    )
    _install_provider(source, provider)

    with pytest.raises(LLMClientError, match="truncated"):
        list(source.load(source_context))

    assert provider.close_calls == 1
    assert source._provider is None


@pytest.mark.parametrize(
    "result",
    [
        LLMQueryResult(
            content="partial answer",
            usage=TokenUsage.unknown(),
            model="served-model",
            finish_reason=FinishReason.LENGTH,
        ),
        LLMQueryResult(
            content="```text\n   \n```",
            usage=TokenUsage.unknown(),
            model="served-model",
            finish_reason=FinishReason.STOP,
        ),
    ],
    ids=["finish-reason", "empty-after-fence-cleanup"],
)
def test_bad_provider_result_records_operation_parented_error_trace(
    source: LLMSource,
    source_context: PluginContext,
    result: LLMQueryResult,
) -> None:
    provider = FakeProvider(result)
    tracer = RecordingTracer()
    _install_provider(source, provider)
    source._tracer = tracer

    with pytest.raises(LLMClientError):
        list(source.load(source_context))

    operation_id = source_context.operation_id
    assert operation_id is not None
    assert tracer.successes == []
    assert len(tracer.errors) == 1
    assert tracer.errors[0]["parent"] == LLMAuditParent.for_operation(
        operation_id=operation_id, coordination_token=source_context.require_coordination_token()
    )
    assert tracer.errors[0]["prompt"] == "Summarise the audit topic."
    assert tracer.errors[0]["model"] == "served-model"
    assert tracer.errors[0]["latency_ms"] is None
    assert tracer.errors[0]["limiter_wait_ms"] is None


@pytest.mark.parametrize(
    "finish_reason",
    [FinishReason.LENGTH, FinishReason.CONTENT_FILTER, FinishReason.TOOL_CALLS],
)
def test_non_success_finish_reason_fails_closed(
    source: LLMSource,
    source_context: PluginContext,
    finish_reason: FinishReason,
) -> None:
    provider = FakeProvider(
        LLMQueryResult(
            content="partial answer",
            usage=TokenUsage.unknown(),
            model="served-model",
            finish_reason=finish_reason,
        )
    )
    _install_provider(source, provider)

    with pytest.raises(LLMClientError, match=r"finish reason|truncated|content filter"):
        list(source.load(source_context))

    assert provider.calls == 1


@pytest.mark.parametrize("content", ["```\n```", "```text\n   \n```"])
def test_fence_only_content_is_rejected_after_cleanup(
    source: LLMSource,
    source_context: PluginContext,
    content: str,
) -> None:
    provider = FakeProvider(
        LLMQueryResult(
            content=content,
            usage=TokenUsage.unknown(),
            model="served-model",
            finish_reason=FinishReason.STOP,
        )
    )
    _install_provider(source, provider)

    with pytest.raises(LLMClientError, match="empty content"):
        list(source.load(source_context))


def test_generator_close_releases_provider_once(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider()
    _install_provider(source, provider)

    rows = source.load(source_context)
    first = next(rows)
    assert first.source_row_index == 0
    assert provider.close_calls == 0

    cast(Generator[SourceRow, None, None], rows).close()
    source.close()
    source.close()

    assert provider.close_calls == 1
    assert source._provider is None


def test_never_started_iterator_close_releases_provider_once(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider()
    _install_provider(source, provider)

    rows = source.load(source_context)
    cast(Generator[SourceRow, None, None], rows).close()

    assert provider.calls == 0
    assert provider.close_calls == 1
    assert source._provider is None


def test_pre_set_shutdown_before_first_next_has_no_request_row_or_trace(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider()
    tracer = RecordingTracer()
    _install_provider(source, provider)
    source._tracer = tracer
    shutdown_event = threading.Event()
    shutdown_event.set()
    source_context.shutdown_event = shutdown_event

    rows = list(source.load(source_context))

    assert rows == []
    assert provider.calls == 0
    assert provider.close_calls == 1
    assert source._provider is None
    assert tracer.successes == []
    assert tracer.errors == []


def test_a_stop_ends_the_wait_before_a_retry(source: LLMSource, source_context: PluginContext) -> None:
    """The wait would last an hour; the stop cuts it and no second request is sent."""
    shutdown_event = threading.Event()

    class StoppedProvider(FakeProvider):
        def execute_query(self, *args: Any, **kwargs: Any) -> LLMQueryResult:
            threading.Timer(0.05, shutdown_event.set).start()
            return super().execute_query(*args, **kwargs)

    provider = StoppedProvider(RateLimitError("busy"))
    tracer = RecordingTracer()
    _install_provider(source, provider)
    source._tracer = tracer
    source_context.shutdown_event = shutdown_event
    source_context.retry_config = RuntimeRetryConfig(max_attempts=3, base_delay=3600.0, max_delay=3600.0, jitter=0.0, exponential_base=2.0)

    with pytest.raises(WorkAdmissionRefused, match="shutdown requested during retry wait"):
        list(source.load(source_context))

    assert provider.calls == 1
    assert provider.close_calls == 1
    assert [error["error_message"] for error in tracer.errors] == ["busy"]


@pytest.mark.parametrize(
    ("provider_close_fails", "tracer_flush_fails"),
    [(True, False), (False, True), (True, True)],
    ids=["provider", "tracer", "provider-and-tracer"],
)
def test_pre_set_shutdown_remains_primary_when_cleanup_fails(
    source: LLMSource,
    source_context: PluginContext,
    provider_close_fails: bool,
    tracer_flush_fails: bool,
) -> None:
    events: list[object] = []
    provider = FakeProvider(
        close_error=RuntimeError("provider cleanup failed") if provider_close_fails else None,
    )
    tracer = RecordingTracer()
    if tracer_flush_fails:

        def fail_tracer_flush() -> None:
            tracer.flush_calls += 1
            raise RuntimeError("tracer cleanup failed")

        tracer.flush = fail_tracer_flush  # type: ignore[method-assign]
    _install_provider(source, provider)
    source._tracer = tracer
    source._telemetry_emit = events.append
    shutdown_event = threading.Event()
    shutdown_event.set()
    source_context.shutdown_event = shutdown_event

    rows = list(source.load(source_context))

    assert rows == []
    assert provider.calls == 0
    assert provider.close_calls == 1
    assert tracer.successes == []
    assert tracer.errors == []
    assert tracer.flush_calls == 1
    assert source._provider is None
    assert source._tracer is None
    operation_id = source_context.operation_id
    assert operation_id is not None
    expected_resources = set()
    if provider_close_fails:
        expected_resources.add("provider")
    if tracer_flush_fails:
        expected_resources.add("tracer")
    assert {event.resource for event in events} == expected_resources  # type: ignore[attr-defined]
    assert all(event.run_id == source_context.run_id for event in events)  # type: ignore[attr-defined]
    assert all(event.operation_id == operation_id for event in events)  # type: ignore[attr-defined]
    assert all(event.state_id is None for event in events)  # type: ignore[attr-defined]
    assert all(event.token_id is None for event in events)  # type: ignore[attr-defined]
    assert all(event.suppressed is True for event in events)  # type: ignore[attr-defined]


@pytest.mark.parametrize("failing_resource", ["provider", "tracer"])
def test_shutdown_does_not_suppress_tier_one_resource_cleanup_failure(
    source: LLMSource,
    source_context: PluginContext,
    failing_resource: str,
) -> None:
    provider = FakeProvider(
        close_error=FrameworkBugError("provider cleanup invariant failed") if failing_resource == "provider" else None,
    )
    tracer = RecordingTracer()
    if failing_resource == "tracer":

        def fail_tracer_flush() -> None:
            tracer.flush_calls += 1
            raise FrameworkBugError("tracer cleanup invariant failed")

        tracer.flush = fail_tracer_flush  # type: ignore[method-assign]
    _install_provider(source, provider)
    source._tracer = tracer

    def probe_telemetry(event: object) -> None:
        del event

    source._telemetry_emit = probe_telemetry
    shutdown_event = threading.Event()
    shutdown_event.set()
    source_context.shutdown_event = shutdown_event

    with pytest.raises(FrameworkBugError, match="cleanup invariant failed"):
        list(source.load(source_context))

    assert provider.calls == 0
    assert provider.close_calls == 1
    assert tracer.successes == []
    assert tracer.errors == []
    assert tracer.flush_calls == 1
    assert source._provider is None
    assert source._tracer is None
    assert source._telemetry_emit is not probe_telemetry


def test_first_tier_one_cleanup_failure_wins_and_masked_failures_are_logged(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    """Cleanup primacy: when every detached resource fails Tier-1, the first
    (provider) invariant failure propagates, the tracer flush is still
    attempted, the telemetry callback is still reset, and the masked tracer
    failure is logged rather than silently discarded."""
    provider = FakeProvider(close_error=FrameworkBugError("provider cleanup invariant failed"))
    tracer = RecordingTracer()

    def fail_tracer_flush() -> None:
        tracer.flush_calls += 1
        raise FrameworkBugError("tracer cleanup invariant failed")

    tracer.flush = fail_tracer_flush  # type: ignore[method-assign]
    _install_provider(source, provider)
    source._tracer = tracer

    def probe_telemetry(event: object) -> None:
        del event

    source._telemetry_emit = probe_telemetry

    with capture_logs() as logs, pytest.raises(FrameworkBugError, match="provider cleanup invariant failed"):
        list(source.load(source_context))

    assert provider.calls == 1
    assert provider.close_calls == 1
    assert tracer.flush_calls == 1
    assert source._provider is None
    assert source._tracer is None
    assert source._telemetry_emit is not probe_telemetry
    masked = [entry for entry in logs if entry["event"] == "resource_cleanup_tier_one_failure_masked"]
    assert masked == [
        {
            "event": "resource_cleanup_tier_one_failure_masked",
            "log_level": "error",
            "component": "llm_source",
            "resource": "tracer",
            "error_type": "FrameworkBugError",
            "primary_resource": "provider",
            "primary_error_type": "FrameworkBugError",
        }
    ]


def test_tier_one_cleanup_reporting_failure_defers_until_tracer_flush(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    """elspeth-f5a9515d58: a Tier-1 raised while reporting a cleanup failure must not skip the tracer flush."""
    provider = FakeProvider(close_error=RuntimeError("provider cleanup failed"))
    tracer = RecordingTracer()
    _install_provider(source, provider)
    source._tracer = tracer

    def tier_one_telemetry(_event: object) -> None:
        raise FrameworkBugError("cleanup telemetry invariant failed")

    source._telemetry_emit = tier_one_telemetry

    with pytest.raises(FrameworkBugError, match="cleanup telemetry invariant failed"):
        list(source.load(source_context))

    assert provider.calls == 1
    assert provider.close_calls == 1
    assert tracer.flush_calls == 1
    assert source._provider is None
    assert source._tracer is None
    assert source._telemetry_emit is not tier_one_telemetry


def test_shutdown_tier_one_cleanup_reporting_failure_defers_until_tracer_flush(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    """elspeth-f5a9515d58: the deferral holds on the suppress-errors shutdown path too."""
    provider = FakeProvider(close_error=RuntimeError("provider cleanup failed"))
    tracer = RecordingTracer()
    _install_provider(source, provider)
    source._tracer = tracer

    def tier_one_telemetry(_event: object) -> None:
        raise FrameworkBugError("cleanup telemetry invariant failed")

    source._telemetry_emit = tier_one_telemetry
    shutdown_event = threading.Event()
    shutdown_event.set()
    source_context.shutdown_event = shutdown_event

    with pytest.raises(FrameworkBugError, match="cleanup telemetry invariant failed"):
        list(source.load(source_context))

    assert provider.calls == 0
    assert provider.close_calls == 1
    assert tracer.flush_calls == 1
    assert source._provider is None
    assert source._tracer is None
    assert source._telemetry_emit is not tier_one_telemetry


def test_shutdown_does_not_suppress_tier_one_generator_close_failure(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    rows = MagicMock(spec_set=Generator)
    rows.close.side_effect = FrameworkBugError("generator close invariant failed")
    shutdown_event = threading.Event()
    shutdown_event.set()
    source_context.shutdown_event = shutdown_event

    with (
        patch.object(source, "_load_once", return_value=cast("Generator[SourceRow, None, None]", rows)),
        pytest.raises(FrameworkBugError, match="generator close invariant failed"),
    ):
        list(source.load(source_context))

    rows.close.assert_called_once_with()


def test_shutdown_does_not_suppress_ordinary_generator_close_failure(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    """The load generator is first-party code: an ordinary failure escaping
    its teardown is a bug that propagates over the shutdown StopIteration —
    resources are still released exactly once."""
    provider = FakeProvider()
    _install_provider(source, provider)
    rows = MagicMock(spec_set=Generator)
    rows.close.side_effect = RuntimeError("generator close bug")
    shutdown_event = threading.Event()
    shutdown_event.set()
    source_context.shutdown_event = shutdown_event

    with (
        patch.object(source, "_load_once", return_value=cast("Generator[SourceRow, None, None]", rows)),
        pytest.raises(RuntimeError, match="generator close bug"),
    ):
        list(source.load(source_context))

    rows.close.assert_called_once_with()
    assert provider.close_calls == 1
    assert source._provider is None


def test_generator_close_does_not_surface_cleanup_failure(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider(close_error=RuntimeError("cleanup failed"))
    _install_provider(source, provider)

    rows = source.load(source_context)
    assert next(rows).source_row_index == 0
    cast(Generator[SourceRow, None, None], rows).close()

    assert provider.close_calls == 1
    assert source._provider is None


def test_standalone_close_surfaces_cleanup_failure_once(
    source: LLMSource,
) -> None:
    provider = FakeProvider(close_error=RuntimeError("cleanup failed"))
    _install_provider(source, provider)

    with pytest.raises(RuntimeError, match="cleanup failed"):
        source.close()
    source.close()

    assert provider.close_calls == 1
    assert source._provider is None


def test_real_lifecycle_order_correlates_post_load_cleanup_telemetry(
    openrouter_config: Callable[..., dict[str, Any]],
    source_context: PluginContext,
) -> None:
    operation_id = source_context.operation_id
    assert operation_id is not None
    source_context.operation_id = None
    source = LLMSource(openrouter_config(response_field="answer"))
    events: list[object] = []
    source_context.telemetry_emit = events.append
    source.on_start(source_context)
    assert source._load_operation_id is None  # type: ignore[attr-defined]

    provider = FakeProvider(close_error=RuntimeError("cleanup failed with secret material"))
    _install_provider(source, provider)
    source_context.operation_id = operation_id

    rows = source.load(source_context)
    assert source._load_operation_id == operation_id  # type: ignore[attr-defined]
    cast(Generator[SourceRow, None, None], rows).close()

    assert len(events) == 1
    event = events[0]
    assert type(event).__name__ == "ResourceCleanupFailed"
    assert event.run_id == "test-run"  # type: ignore[attr-defined]
    assert event.operation_id == operation_id  # type: ignore[attr-defined]
    assert event.state_id is None  # type: ignore[attr-defined]
    assert event.token_id is None  # type: ignore[attr-defined]
    assert event.component == "llm_source"  # type: ignore[attr-defined]
    assert event.resource == "provider"  # type: ignore[attr-defined]
    assert event.error_type == "RuntimeError"  # type: ignore[attr-defined]
    assert event.suppressed is True  # type: ignore[attr-defined]
    assert "secret" not in repr(event)


def test_cleanup_telemetry_and_fallback_logs_exclude_all_llm_source_payload_sentinels(
    openrouter_config: Callable[..., dict[str, Any]],
    source_context: PluginContext,
) -> None:
    prompt_sentinel = "TASK12_PROMPT_LITERAL_7f48d44a"
    secret_reference_sentinel = "${TASK12_LOOKUP_SECRET_REF_91b4c672}"
    credential_sentinel = "TASK12_RUNTIME_CREDENTIAL_2dd630ef"
    response_sentinel = "TASK12_PROVIDER_RESPONSE_884cb157"
    provider_body_sentinel = "TASK12_PROVIDER_ERROR_BODY_35a8e99c"
    sentinels = (
        prompt_sentinel,
        secret_reference_sentinel,
        credential_sentinel,
        response_sentinel,
        provider_body_sentinel,
    )
    assert len(set(sentinels)) == 5

    events: list[ResourceCleanupFailed] = []

    def capture_then_fail(event: object) -> None:
        assert isinstance(event, ResourceCleanupFailed)
        events.append(event)
        raise TelemetryExporterError("all", "telemetry callback unavailable")

    source_context.telemetry_emit = capture_then_fail
    source = LLMSource(
        openrouter_config(
            api_key=credential_sentinel,
            prompt_template=f"{prompt_sentinel}: {{{{ lookup.secret_reference }}}}",
            lookup={"secret_reference": secret_reference_sentinel},
            response_field="answer",
        )
    )
    source.on_start(source_context)
    runtime_provider = source._provider
    assert isinstance(runtime_provider, OpenRouterLLMProvider)
    assert runtime_provider._request_headers["Authorization"] == f"Bearer {credential_sentinel}"

    provider = FakeProvider(
        LLMQueryResult(
            content=response_sentinel,
            usage=TokenUsage.known(prompt_tokens=5, completion_tokens=2),
            model="served-model",
            finish_reason=FinishReason.STOP,
        ),
        close_error=RuntimeError("provider cleanup failed"),
    )
    _install_provider(source, provider)

    rows = source.load(source_context)
    row = next(rows)
    assert row.row["answer"] == response_sentinel
    assert provider.messages == [
        [
            ChatMessage(
                role="user",
                content=f"{prompt_sentinel}: {secret_reference_sentinel}",
            )
        ]
    ]

    provider_error_context = make_operation_context(
        run_id="test-run-provider-error",
        plugin_name="llm",
    )
    provider_error_context.telemetry_emit = capture_then_fail
    provider_error_source = LLMSource(
        openrouter_config(
            api_key=credential_sentinel,
            prompt_template=f"{prompt_sentinel}: {{{{ lookup.secret_reference }}}}",
            lookup={"secret_reference": secret_reference_sentinel},
            response_field="answer",
        )
    )
    provider_error_source.on_start(provider_error_context)
    provider_error = FakeProvider(
        LLMClientError(f"provider error body: {provider_body_sentinel}", retryable=False),
        close_error=RuntimeError("provider cleanup failed"),
    )
    _install_provider(provider_error_source, provider_error)

    with capture_logs() as logs, pytest.raises(LLMClientError) as exc_info:
        cast(Generator[SourceRow, None, None], rows).close()
        list(provider_error_source.load(provider_error_context))

    assert provider.close_calls == 1
    assert provider_error.calls == 1
    assert provider_error.close_calls == 1
    assert provider_body_sentinel in str(exc_info.value)
    assert len(events) == 2
    assert logs == [
        {
            "event": "resource_cleanup_telemetry_failed",
            "log_level": "warning",
            "component": "llm_source",
            "resource": "provider",
            "error_type": "TelemetryExporterError",
        },
        {
            "event": "resource_cleanup_telemetry_failed",
            "log_level": "warning",
            "component": "llm_source",
            "resource": "provider",
            "error_type": "TelemetryExporterError",
        },
    ]

    exporter = ConsoleExporter()
    exporter.configure({"format": "json", "output": "stdout"})
    console = StringIO()
    exporter._stream = console
    contexts = (source_context, provider_error_context)
    for event, context in zip(events, contexts, strict=True):
        operation_id = context.operation_id
        assert operation_id is not None
        recorder = context.landscape
        assert recorder is not None
        operation = cast(Any, recorder)._execution.get_operation(operation_id)
        assert operation is not None
        assert operation.operation_type == "source_load"
        assert operation.run_id == context.run_id
        assert operation.node_id == context.node_id
        assert event.to_dict() == {
            "timestamp": event.timestamp,
            "run_id": context.run_id,
            "component": "llm_source",
            "resource": "provider",
            "error_type": "RuntimeError",
            "suppressed": True,
            "state_id": None,
            "operation_id": operation_id,
            "token_id": None,
        }
        exporter.export(event)

    serialized_console = console.getvalue()
    console_events = [json.loads(line) for line in serialized_console.splitlines()]
    assert console_events == [
        {
            "timestamp": event.timestamp.isoformat(),
            "run_id": context.run_id,
            "component": "llm_source",
            "resource": "provider",
            "error_type": "RuntimeError",
            "suppressed": True,
            "state_id": None,
            "operation_id": context.operation_id,
            "token_id": None,
            "event_type": "ResourceCleanupFailed",
        }
        for event, context in zip(events, contexts, strict=True)
    ]

    captured_logs = json.dumps(logs, sort_keys=True)
    for sentinel in sentinels:
        assert all(sentinel not in repr(event) for event in events)
        assert sentinel not in serialized_console
        assert sentinel not in captured_logs


def test_initialization_cleanup_without_load_operation_emits_no_correlated_event(
    openrouter_config: Callable[..., dict[str, Any]],
    source_context: PluginContext,
) -> None:
    source_context.operation_id = None
    events: list[object] = []
    source_context.telemetry_emit = events.append
    provider = FakeProvider(close_error=RuntimeError("provider cleanup failed"))
    source = LLMSource(openrouter_config(response_field="answer"))

    with (
        patch.object(source, "_create_provider", return_value=provider),
        patch(
            "elspeth.plugins.sources.llm.source.create_langfuse_tracer",
            side_effect=RuntimeError("tracer initialization failed"),
        ),
        patch("elspeth.plugins.sources.llm.source.logger") as mock_logger,
        pytest.raises(RuntimeError, match="tracer initialization failed"),
    ):
        source.on_start(source_context)

    assert provider.close_calls == 1
    assert events == []
    mock_logger.warning.assert_called_once_with(
        "resource_cleanup_telemetry_failed",
        component="llm_source",
        resource="provider",
        cleanup_error_type="RuntimeError",
        failure_reason="missing_operation_parent",
        run_id="test-run",
    )


def test_cleanup_telemetry_failure_logs_last_resort_without_replacing_primary(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider(
        LLMClientError("provider failed", retryable=False),
        close_error=RuntimeError("cleanup failed"),
    )
    _install_provider(source, provider)

    def broken_telemetry(_event: object) -> None:
        raise TelemetryExporterError("all", "telemetry unavailable")

    source._telemetry_emit = broken_telemetry

    with (
        patch("elspeth.plugins.sources.llm.source.logger") as mock_logger,
        pytest.raises(LLMClientError, match="provider failed"),
    ):
        list(source.load(source_context))

    mock_logger.warning.assert_called_once_with(
        "resource_cleanup_telemetry_failed",
        component="llm_source",
        resource="provider",
        error_type="TelemetryExporterError",
    )


def test_azure_tracing_initialization_has_no_redundant_lifecycle_log(
    provider_configs: dict[str, dict[str, Any]],
    source_context: PluginContext,
) -> None:
    config = dict(provider_configs["azure"])
    config["tracing"] = {
        "provider": "azure_ai",
        "connection_string": "InstrumentationKey=00000000-0000-0000-0000-000000000000",
    }
    source = LLMSource(config)

    with (
        patch("elspeth.plugins.sources.llm.source._configure_azure_monitor", autospec=True),
        patch("elspeth.plugins.sources.llm.source.logger") as mock_logger,
    ):
        source.on_start(source_context)

    try:
        mock_logger.info.assert_not_called()
    finally:
        source.close()


def test_successful_exhaustion_surfaces_standalone_cleanup_failure(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider(close_error=RuntimeError("cleanup failed"))
    _install_provider(source, provider)

    with pytest.raises(RuntimeError, match="cleanup failed"):
        list(source.load(source_context))

    assert provider.calls == 1
    assert provider.close_calls == 1
    assert source._provider is None


def test_exhaustion_and_repeated_close_clear_provider_exactly_once(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    provider = FakeProvider()
    _install_provider(source, provider)

    assert len(list(source.load(source_context))) == 1
    source.close()
    source.close()

    assert provider.close_calls == 1
    assert source._provider is None


def test_fixed_schema_validation_success(
    openrouter_config: Callable[..., dict[str, Any]],
    source_context: PluginContext,
) -> None:
    source = LLMSource(
        openrouter_config(
            response_field="answer",
            schema={
                "mode": "fixed",
                "fields": ["answer: str", "answer_usage: any", "answer_model: str"],
            },
        )
    )
    source.on_start(source_context)
    provider = FakeProvider()
    _install_provider(source, provider)

    rows = list(source.load(source_context))

    assert len(rows) == 1
    assert rows[0].is_quarantined is False
    assert rows[0].contract is source.get_schema_contract()
    assert rows[0].contract is not None and rows[0].contract.locked


def test_success_records_operation_parented_trace_with_served_result_details(
    source: LLMSource,
    source_context: PluginContext,
) -> None:
    usage = TokenUsage(prompt_tokens=7, completion_tokens=3, reported_total=11)
    provider = FakeProvider(
        LLMQueryResult(
            content="```text\nA careful answer\n```",
            usage=usage,
            model="served-model",
            finish_reason=FinishReason.STOP,
        ),
        latency_ms=34.25,
        limiter_wait_ms=1200.0,
    )
    tracer = RecordingTracer()
    _install_provider(source, provider)
    source._tracer = tracer

    rows = list(source.load(source_context))

    operation_id = source_context.operation_id
    assert operation_id is not None
    assert len(rows) == 1
    assert tracer.errors == []
    assert len(tracer.successes) == 1
    trace = tracer.successes[0]
    assert trace["parent"] == LLMAuditParent.for_operation(
        operation_id=operation_id, coordination_token=source_context.require_coordination_token()
    )
    assert trace["prompt"] == "Summarise the audit topic."
    assert trace["response_content"] == "A careful answer"
    assert trace["model"] == "served-model"
    assert trace["usage"] is usage
    assert trace["latency_ms"] == 34.25
    assert trace["limiter_wait_ms"] == 1200.0


@pytest.mark.parametrize("record_method", ["record_success", "record_error"])
def test_source_does_not_re_guard_the_tracer_boundary(
    source: LLMSource,
    source_context: PluginContext,
    record_method: str,
) -> None:
    """The tracer owns its SDK boundary (ActiveLangfuseTracer logs and swallows
    transport failures itself, see test_langfuse_tracer.py); the source does not
    wrap that boundary a second time, so a tracer that violates its contract by
    raising escapes unchanged rather than being downgraded to a warning."""
    provider = FakeProvider() if record_method == "record_success" else FakeProvider(LLMClientError("provider failed", retryable=False))
    tracer = RecordingTracer()
    _install_provider(source, provider)
    source._tracer = tracer
    failure = RuntimeError("tracer contract violated")

    with (
        patch.object(tracer, record_method, side_effect=failure),
        patch("elspeth.plugins.sources.llm.source.logger") as mock_logger,
        pytest.raises(RuntimeError) as exc_info,
    ):
        list(source.load(source_context))

    assert exc_info.value is failure
    mock_logger.warning.assert_not_called()


@pytest.mark.parametrize("failure", [FrameworkBugError("trace invariant failed"), KeyboardInterrupt(), SystemExit(17)])
def test_success_trace_does_not_suppress_unsuppressible_failures(
    source: LLMSource,
    source_context: PluginContext,
    failure: BaseException,
) -> None:
    tracer = RecordingTracer()
    source._tracer = tracer

    with (
        patch.object(tracer, "record_success", side_effect=failure),
        pytest.raises(type(failure)),
    ):
        source._trace_success(
            parent=LLMAuditParent.for_operation(operation_id="operation-1", coordination_token=source_context.require_coordination_token()),
            prompt="prompt",
            response_content="response",
            model="served-model",
            usage=TokenUsage.unknown(),
            timing=CallTiming(latency_ms=1.0),
        )


@pytest.mark.parametrize("failure", [FrameworkBugError("trace invariant failed"), KeyboardInterrupt(), SystemExit(17)])
def test_error_trace_does_not_suppress_unsuppressible_failures(
    source: LLMSource,
    source_context: PluginContext,
    failure: BaseException,
) -> None:
    tracer = RecordingTracer()
    source._tracer = tracer

    with (
        patch.object(tracer, "record_error", side_effect=failure),
        pytest.raises(type(failure)),
    ):
        source._trace_error(
            parent=LLMAuditParent.for_operation(operation_id="operation-1", coordination_token=source_context.require_coordination_token()),
            prompt="prompt",
            error_message="provider failed",
            model="configured-model",
            timing=CallTiming(latency_ms=1.0),
        )


@pytest.mark.parametrize("destination", ["quarantine", "discard"])
def test_schema_validation_failure_applies_configured_policy(
    openrouter_config: Callable[..., dict[str, Any]],
    source_context: PluginContext,
    destination: str,
) -> None:
    source = LLMSource(
        openrouter_config(
            response_field="answer",
            schema={"mode": "observed"},
            on_validation_failure=destination,
        )
    )
    _install_runtime_rejecting_schema(source)
    source.on_start(source_context)
    provider = FakeProvider()
    _install_provider(source, provider)

    rows = list(source.load(source_context))

    assert provider.calls == 1
    if destination == "discard":
        assert rows == []
    else:
        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        assert rows[0].source_row_index == 0
        assert rows[0].quarantine_destination == destination
        assert source_context.pop_pending_quarantine_validation_error_id(rows[0].row) is not None
        # The declared field keeps its name; the undeclared response keys and every value never appear.
        assert rows[0].quarantine_error == (
            "4 validation errors: request_id: [missing]; [undeclared]: [extra_forbidden]; "
            "[undeclared]: [extra_forbidden]; [undeclared]: [extra_forbidden]"
        )


@pytest.mark.parametrize("destination", ["quarantine", "discard"])
def test_validation_failure_outcome_remains_primary_when_close_fails(
    openrouter_config: Callable[..., dict[str, Any]],
    source_context: PluginContext,
    destination: str,
) -> None:
    source = LLMSource(
        openrouter_config(
            response_field="answer",
            schema={"mode": "observed"},
            on_validation_failure=destination,
        )
    )
    _install_runtime_rejecting_schema(source)
    source.on_start(source_context)
    provider = FakeProvider(close_error=RuntimeError("cleanup failed"))
    _install_provider(source, provider)

    rows = list(source.load(source_context))

    assert provider.close_calls == 1
    assert source._provider is None
    if destination == "discard":
        assert rows == []
    else:
        assert len(rows) == 1
        assert rows[0].is_quarantined is True


@pytest.mark.parametrize(
    ("provider_name", "provider_type"),
    [
        ("azure", AzureLLMProvider),
        ("openrouter", OpenRouterLLMProvider),
        ("bedrock", BedrockLLMProvider),
        ("gateway", GatewayLLMProvider),
    ],
)
def test_on_start_constructs_real_provider_variant_without_preflight(
    provider_configs: dict[str, dict[str, Any]],
    source_context: PluginContext,
    provider_name: str,
    provider_type: type[AzureLLMProvider | OpenRouterLLMProvider | BedrockLLMProvider | GatewayLLMProvider],
) -> None:
    config = dict(provider_configs[provider_name])
    config["pricing_model"] = "azure/gpt-4o"
    if provider_name == "azure":
        config.update(api_version="2025-01-01-preview")
    elif provider_name == "openrouter":
        config.update(timeout_seconds=17.0)
    elif provider_name == "bedrock":
        config.update(region_name="ap-southeast-2")
    else:
        config.update(contract_major=1, required_capabilities=["json_schema"], timeout_seconds=19.0)
    source = LLMSource(config)

    with patch.object(provider_type, "runtime_preflight", autospec=True) as preflight:
        source.on_start(source_context)

    try:
        provider = source._provider
        assert type(provider) is provider_type
        assert isinstance(source._tracer, NoOpLangfuseTracer)
        assert source._tracing_config is None
        preflight.assert_not_called()
        assert provider._recorder is source_context.landscape
        assert provider._run_id == source_context.run_id
        assert provider._telemetry_emit is source_context.telemetry_emit
        assert provider._limiter is source._limiter
        assert provider._approved_prompt_artifact_hash is None
        assert provider._pricing_model == "azure/gpt-4o"
        if isinstance(provider, AzureLLMProvider):
            assert provider._endpoint == "https://example.openai.azure.com"
            assert provider._api_key == "test-api-key"
            assert provider._api_version == "2025-01-01-preview"
            assert provider._deployment_name == "gpt-4o-mini"
        elif isinstance(provider, OpenRouterLLMProvider):
            assert provider._base_url == OPENROUTER_BASE_URL
            assert provider._timeout == 17.0
            assert provider._request_headers["Authorization"] == "Bearer test-api-key"
        elif isinstance(provider, BedrockLLMProvider):
            assert provider._region_name == "ap-southeast-2"
        elif isinstance(provider, GatewayLLMProvider):
            assert provider._base_url == "https://gateway.example/v1"
            assert provider._contract_major == 1
            assert provider._required_capabilities == ("json_schema",)
            assert provider._timeout == 19.0
            assert provider._request_headers["Authorization"] == "Bearer test-api-key"
    finally:
        source.close()


def test_metadata_and_catalogue_hooks_are_source_native(
    source: LLMSource,
) -> None:
    assert source.name == "llm"
    assert source.determinism is Determinism.NON_DETERMINISTIC
    assert source.plugin_version == "1.0.0"
    assert source.web_config_authority is WebConfigAuthority.OPERATOR_PROFILED
    assert source.policy_capabilities == frozenset({CapabilityDeclaration(PluginCapability.LLM)})
    assert source.capability_tags == ("llm", "generation", "single-row")
    assert "runtime_preflight" not in dir(source)
    assert source.get_agent_assistance(issue_code=None) is not None
    assert source.output_semantics().fields[0].field_name == "answer"
    # ADR-039: a generative producer makes a POSITIVE claim about framing.
    # UNKNOWN would be an abstention, and compare_semantic can never CONFLICT
    # against an abstention. NOTE this declaration is not yet reachable from
    # the composer's semantic validator (BaseSource has no output_semantics()
    # hook), so it is pinned here at the plugin rather than through a pipeline.
    assert source.output_semantics().fields[0].text_framing is TextFraming.UNCONSTRAINED
    assert source.output_semantics().fields[0].content_kind is ContentKind.UNKNOWN
    discriminator, variants = source.discriminated_variants()
    assert discriminator == "provider"
    assert set(variants) == {"azure", "openrouter", "bedrock", "gateway"}
    assert source.get_config_schema()["discriminator"]["propertyName"] == "provider"
    assert source.probe_config()["provider"] == "openrouter"
    assert source.declared_guaranteed_fields == frozenset({"answer", "answer_usage", "answer_model"})


def test_source_does_not_inherit_or_delegate_to_transform(source: LLMSource) -> None:
    from elspeth.plugins.transforms.llm.transform import LLMTransform

    assert LLMTransform not in type(source).__mro__
    assert "_strategy" not in dir(source)
    assert "_query_executor" not in dir(source)


# ---------------------------------------------------------------------------
# Structured output (top-level output_fields / response_format)
# ---------------------------------------------------------------------------


def _structured_source(openrouter_config: Any, source_context: PluginContext, **overrides: Any) -> LLMSource:
    options: dict[str, Any] = {
        "response_field": "answer",
        "response_format": "structured",
        "output_fields": [
            {"suffix": "score", "type": "integer"},
            {"suffix": "label", "type": "enum", "values": ["pass", "fail"]},
        ],
    }
    options.update(overrides)
    config = openrouter_config(**options)
    instance = LLMSource(config)
    instance.on_start(source_context)
    return instance


def test_structured_source_sends_json_schema_and_extracts_fields(
    openrouter_config: Any,
    source_context: PluginContext,
) -> None:
    source = _structured_source(openrouter_config, source_context)
    provider = FakeProvider(
        LLMQueryResult(
            content='{"score": 42, "label": "pass"}',
            usage=TokenUsage.known(prompt_tokens=7, completion_tokens=3),
            model="served-model",
            finish_reason=FinishReason.STOP,
        )
    )
    _install_provider(source, provider)

    rows = list(source.load(source_context))

    assert provider.response_formats == [
        {
            "type": "json_schema",
            "json_schema": {
                "name": "source_output",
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
    ]
    # Structured mode never suffixes the prompt — the API enforces the schema
    assert provider.messages == [[ChatMessage(role="user", content="Summarise the audit topic.")]]
    assert len(rows) == 1
    assert rows[0].row["score"] == 42
    assert rows[0].row["label"] == "pass"
    assert rows[0].row["answer"] == '{"score": 42, "label": "pass"}'
    assert rows[0].row["answer_model"] == "served-model"


def test_standard_mode_source_sends_json_object_and_contract_suffix(
    openrouter_config: Any,
    source_context: PluginContext,
) -> None:
    source = _structured_source(openrouter_config, source_context, response_format="standard")
    provider = FakeProvider(
        LLMQueryResult(
            content='{"score": 1, "label": "fail"}',
            usage=TokenUsage.known(prompt_tokens=7, completion_tokens=3),
            model="served-model",
            finish_reason=FinishReason.STOP,
        )
    )
    _install_provider(source, provider)

    rows = list(source.load(source_context))

    assert provider.response_formats == [{"type": "json_object"}]
    sent_prompt = provider.messages[0][-1].content
    assert isinstance(sent_prompt, str)
    assert sent_prompt.startswith("Summarise the audit topic.\n\nReturn exactly one JSON object")
    assert len(rows) == 1
    assert rows[0].row["score"] == 1


def test_structured_extraction_failure_routes_to_validation_failure(
    openrouter_config: Any,
    source_context: PluginContext,
) -> None:
    """A response missing a declared field follows on_validation_failure, not a crash."""
    source = _structured_source(openrouter_config, source_context, on_validation_failure="quarantine")
    provider = FakeProvider(
        LLMQueryResult(
            content='{"score": 42}',
            usage=TokenUsage.known(prompt_tokens=7, completion_tokens=3),
            model="served-model",
            finish_reason=FinishReason.STOP,
        )
    )
    _install_provider(source, provider)

    rows = list(source.load(source_context))

    assert len(rows) == 1
    assert rows[0].is_quarantined is True
    assert rows[0].quarantine_error is not None
    assert "label" in rows[0].quarantine_error


def test_structured_extraction_failure_discard_emits_nothing(
    openrouter_config: Any,
    source_context: PluginContext,
) -> None:
    source = _structured_source(openrouter_config, source_context)
    provider = FakeProvider(
        LLMQueryResult(
            content="not json",
            usage=TokenUsage.known(prompt_tokens=7, completion_tokens=3),
            model="served-model",
            finish_reason=FinishReason.STOP,
        )
    )
    _install_provider(source, provider)

    rows = list(source.load(source_context))

    assert rows == []


# The LLM source shares the transform's Tier-3 structured-output parse
# (``extract_structured_fields``), so the binding of each ``OutputFieldConfig.type``
# to one row type and the numeric parse INTO that type hold here too: JSON has
# one number type, so ``5.0`` under ``integer`` is the int 5 and ``7`` under
# ``number`` the float 7.0 (operator ruling 2026-09-25: bound and parsed
# together). The source's schema already declares ``int`` / ``float`` for them
# (``build_llm_source_output_schema_config``); the row now carries exactly that.


@pytest.mark.parametrize(
    ("content", "expected_score", "expected_confidence"),
    [
        ('{"score": 5.0, "confidence": 7, "label": "pass"}', 5, 7.0),
        ('{"score": 5, "confidence": 0.25, "label": "pass"}', 5, 0.25),
        ('{"score": -3.0, "confidence": 1.0, "label": "fail"}', -3, 1.0),
    ],
    ids=["integral-float-under-integer-and-int-under-number", "int-and-float", "negative-integral-float-and-integral-float"],
)
def test_structured_source_parses_json_numbers_into_the_bound_row_types(
    openrouter_config: Any,
    source_context: PluginContext,
    content: str,
    expected_score: int,
    expected_confidence: float,
) -> None:
    source = _structured_source(
        openrouter_config,
        source_context,
        output_fields=[
            {"suffix": "score", "type": "integer"},
            {"suffix": "confidence", "type": "number"},
            {"suffix": "label", "type": "enum", "values": ["pass", "fail"]},
        ],
    )
    provider = FakeProvider(
        LLMQueryResult(
            content=content,
            usage=TokenUsage.known(prompt_tokens=7, completion_tokens=3),
            model="served-model",
            finish_reason=FinishReason.STOP,
        )
    )
    _install_provider(source, provider)

    rows = list(source.load(source_context))

    assert len(rows) == 1
    assert rows[0].is_quarantined is False
    score = rows[0].row["score"]
    confidence = rows[0].row["confidence"]
    assert (score, type(score)) == (expected_score, int)
    assert (confidence, type(confidence)) == (expected_confidence, float)


def test_structured_source_rejects_a_non_integral_float_under_integer(
    openrouter_config: Any,
    source_context: PluginContext,
) -> None:
    """The parse converts only a spelling of the same number; ``3.5`` is not an integer and follows on_validation_failure."""
    source = _structured_source(openrouter_config, source_context, on_validation_failure="quarantine")
    provider = FakeProvider(
        LLMQueryResult(
            content='{"score": 3.5, "label": "pass"}',
            usage=TokenUsage.known(prompt_tokens=7, completion_tokens=3),
            model="served-model",
            finish_reason=FinishReason.STOP,
        )
    )
    _install_provider(source, provider)

    rows = list(source.load(source_context))

    assert len(rows) == 1
    assert rows[0].is_quarantined is True
    assert rows[0].quarantine_error is not None
    assert "score" in rows[0].quarantine_error
