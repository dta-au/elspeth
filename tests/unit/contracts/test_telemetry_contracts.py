# tests/unit/contracts/test_telemetry_contracts.py
"""Contract tests for plugin telemetry emission.

These tests verify that external I/O plugins ACTUALLY emit required telemetry
events at runtime, not just that the code paths exist. Unlike keyword-based
tests that check for `self._run_id` in source code, these tests verify actual
telemetry emission through the production code path.

CRITICAL PRINCIPLE: Use production Orchestrator, not manual PluginContext wiring.
This catches wiring bugs that unit tests miss.

Tested plugins:
- AuditedLLMClient -> ExternalCallCompleted (call_type=LLM)
- AuditedHTTPClient -> ExternalCallCompleted (call_type=HTTP)
- LLMTransform with provider="azure" (via AuditedLLMClient)
- LLMTransform with provider="openrouter" (via AuditedHTTPClient)

Each test verifies:
1. Plugin is configured and run through production Orchestrator
2. External calls are made (mocked)
3. ExternalCallCompleted telemetry events are captured
4. Events have correct attributes (run_id, call_type, status, etc.)
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
from openai import OpenAI

from elspeth.contracts import (
    CallStatus,
    CallType,
    Determinism,
)
from elspeth.contracts.audit_protocols import CallRecorder
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.enums import CallEffect, RunStatus, TelemetryGranularity
from elspeth.contracts.events import ExternalCallCompleted, RateLimitSummary, RunStarted
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core.canonical import stable_hash
from elspeth.core.config import RateLimitSettings, ServiceRateLimit
from elspeth.core.events import EventBus
from elspeth.core.landscape import LandscapeDB
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient
from elspeth.telemetry import TelemetryManager
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import accept_http_response, make_streaming_response, mock_http_stream
from tests.fixtures.landscape import make_factory, make_landscape_db
from tests.fixtures.mock_audit import mock_item_audit_authority
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink, ListSource, PassTransform
from tests.fixtures.telemetry import MockTelemetryConfig, TelemetryTestExporter

# =============================================================================
# AuditedLLMClient Telemetry Contract Tests
# =============================================================================


@dataclass(frozen=True)
class _RecordedCall:
    call_id: str = "call-1"
    request_hash: str = "req_hash_123"
    response_hash: str = "resp_hash_456"


def _assert_audited_event(execution: Any, event: ExternalCallCompleted) -> None:
    """Telemetry must describe the exact request and response that reached Landscape."""
    execution.begin_call.assert_called_once()
    execution.record_call.assert_called_once()
    recorded = execution.record_call.call_args.kwargs
    assert event.call_type is recorded["call_type"]
    assert event.status is recorded["status"]
    assert event.latency_ms == recorded["latency_ms"]
    assert event.limiter_wait_ms == recorded["limiter_wait_ms"]
    assert event.request_payload == recorded["request_data"]
    assert event.response_payload == recorded["response_data"]
    assert event.request_hash == stable_hash(recorded["request_data"].to_dict())
    response = recorded["response_data"]
    assert event.response_hash == (None if response is None else stable_hash(response.to_dict()))
    usage = recorded["token_usage"]
    assert event.token_usage == (usage if usage.has_data else None)


def _make_execution_recorder(
    *,
    request_hash: str = "req_hash_123",
    response_hash: str = "resp_hash_456",
) -> Any:
    execution = create_autospec(CallRecorder, instance=True)
    execution.begin_call.side_effect = partial(begin_recording, execution)
    execution.allocate_call_index.return_value = 0
    execution.allocate_operation_call_index.return_value = 0
    execution.record_call.return_value = _RecordedCall(request_hash=request_hash, response_hash=response_hash)
    return execution


def _make_openai_client(*, reject: bool = False) -> OpenAI:
    """Use the installed SDK with a local HTTP transport and a single attempt."""

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-4"
        assert payload["messages"] == [{"role": "user", "content": "Hello"}]
        if reject:
            return httpx.Response(400, json={"error": {"message": "API error", "type": "invalid_request_error"}})
        return httpx.Response(
            200,
            json={
                "id": "resp_123",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-4",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello!"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    return OpenAI(
        api_key="test-key",
        base_url="https://sdk.invalid/v1",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
    )


@pytest.fixture
def openai_client() -> Iterator[OpenAI]:
    with _make_openai_client() as client:
        yield client


def _json_response(status_code: int, body: dict[str, Any]) -> httpx.Response:
    return make_streaming_response(status_code, body=json.dumps(body).encode(), headers={"content-type": "application/json"})


def _http_client(
    execution: CallRecorder, telemetry_emit: Callable[[ExternalCallCompleted], None], *, run_id: str = "run-1", state_id: str = "state-1"
) -> AuditedHTTPClient:
    return AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_item_audit_authority(run_id),
        execution=execution,
        state_id=state_id,
        base_url="https://api.example.com",
        run_id=run_id,
        telemetry_emit=telemetry_emit,
    )


class TestAuditedLLMClientTelemetryContract:
    """Verify AuditedLLMClient emits ExternalCallCompleted events.

    These tests verify the contract: AuditedLLMClient MUST emit
    ExternalCallCompleted with call_type=LLM on every call.
    """

    def _create_execution_recorder(self) -> Any:
        """Create an autospecced call recorder."""
        return _make_execution_recorder()

    def test_llm_client_emits_external_call_completed_on_success(self, openai_client: OpenAI) -> None:
        """AuditedLLMClient emits ExternalCallCompleted on successful call."""
        from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient

        execution = self._create_execution_recorder()

        emitted_events: list[ExternalCallCompleted] = []

        def telemetry_emit(event: ExternalCallCompleted) -> None:
            emitted_events.append(event)

        client = AuditedLLMClient(
            **mock_item_audit_authority("run_abc"),
            execution=execution,
            state_id="state_123",
            underlying_client=openai_client,
            provider="azure",
            run_id="run_abc",
            telemetry_emit=telemetry_emit,
        )

        result = client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )
        assert result.call_id == execution.record_call.return_value.call_id
        assert result.content == "Hello!"

        # CONTRACT: Must emit exactly one ExternalCallCompleted
        assert len(emitted_events) == 1
        event = emitted_events[0]
        _assert_audited_event(execution, event)
        assert event.token_usage == TokenUsage(prompt_tokens=10, completion_tokens=5, reported_total=15)

        # CONTRACT: Must have correct call_type
        assert event.call_type == CallType.LLM

        # CONTRACT: Must have correct status
        assert event.status == CallStatus.SUCCESS

        # CONTRACT: Must have run_id
        assert event.run_id == "run_abc"

        # CONTRACT: Must have state_id
        assert event.state_id == "state_123"

        # CONTRACT: Must have latency
        assert event.latency_ms is not None and event.latency_ms > 0

        # CONTRACT: Must have hashes
        assert event.request_hash is not None
        assert event.response_hash is not None

    def test_llm_client_emits_external_call_completed_on_error(self) -> None:
        """AuditedLLMClient emits ExternalCallCompleted on failed call."""
        from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient, LLMClientError

        execution = self._create_execution_recorder()

        emitted_events: list[ExternalCallCompleted] = []

        def telemetry_emit(event: ExternalCallCompleted) -> None:
            emitted_events.append(event)

        with _make_openai_client(reject=True) as sdk:
            client = AuditedLLMClient(
                **mock_item_audit_authority("run_abc"),
                execution=execution,
                state_id="state_123",
                underlying_client=sdk,
                provider="openai",
                run_id="run_abc",
                telemetry_emit=telemetry_emit,
            )
            with pytest.raises(LLMClientError) as caught:
                client.chat_completion(
                    model="gpt-4",
                    messages=[ChatMessage(role="user", content="Hello")],
                )
        assert caught.value.call_id == execution.record_call.return_value.call_id
        assert not caught.value.retryable
        assert execution.record_call.call_args.kwargs["error"].type == "BadRequestError"

        # CONTRACT: Must emit ExternalCallCompleted even on error
        assert len(emitted_events) == 1
        event = emitted_events[0]
        _assert_audited_event(execution, event)
        assert event.response_payload is None
        assert event.token_usage is None

        # CONTRACT: Must have ERROR status
        assert event.status == CallStatus.ERROR

        # CONTRACT: Must still have call_type=LLM
        assert event.call_type == CallType.LLM


# =============================================================================
# AuditedHTTPClient Telemetry Contract Tests
# =============================================================================


class TestAuditedHTTPClientTelemetryContract:
    """Verify AuditedHTTPClient emits ExternalCallCompleted events.

    These tests verify the contract: AuditedHTTPClient MUST emit
    ExternalCallCompleted with call_type=HTTP on every call.
    """

    def test_http_client_emits_external_call_completed_on_success(self) -> None:
        """AuditedHTTPClient emits ExternalCallCompleted on successful POST."""
        execution = _make_execution_recorder()
        events: list[ExternalCallCompleted] = []
        with (
            mock_http_stream(_json_response(200, {"result": "success"})) as requests,
            closing(_http_client(execution, events.append, run_id="run_abc", state_id="state_123")) as client,
        ):
            response = client.post("/endpoint", response_classifier=accept_http_response, json={"input": "test"})

        [request] = requests
        assert request.method == "POST"
        assert str(request.url) == "https://api.example.com/endpoint"
        assert json.loads(request.content) == {"input": "test"}
        assert response.json() == {"result": "success"}
        [event] = events
        _assert_audited_event(execution, event)
        assert event.call_type is CallType.HTTP
        assert event.status is CallStatus.SUCCESS
        assert event.run_id == "run_abc"
        assert event.state_id == "state_123"
        assert event.provider == "api.example.com"
        assert event.response_payload is not None
        assert event.response_payload.to_dict()["body"] == response.json()

    def test_http_client_emits_external_call_completed_on_error(self) -> None:
        """AuditedHTTPClient emits ExternalCallCompleted on network error."""
        execution = _make_execution_recorder()
        events: list[ExternalCallCompleted] = []
        with (
            mock_http_stream(httpx.ConnectError("Connection failed")) as requests,
            closing(_http_client(execution, events.append, run_id="run_abc", state_id="state_123")) as client,
            pytest.raises(httpx.ConnectError),
        ):
            client.post("/endpoint", response_classifier=accept_http_response, json={"input": "test"})

        [request] = requests
        assert request.method == "POST"
        [event] = events
        _assert_audited_event(execution, event)
        assert event.call_type is CallType.HTTP
        assert event.status is CallStatus.ERROR
        assert event.response_payload is None
        assert execution.record_call.call_args.kwargs["error"].type == "ConnectError"

    def test_http_client_emits_external_call_completed_on_get(self) -> None:
        """AuditedHTTPClient emits ExternalCallCompleted on GET request."""
        execution = _make_execution_recorder()
        events: list[ExternalCallCompleted] = []
        with (
            mock_http_stream(_json_response(200, {"data": "value"})) as requests,
            closing(_http_client(execution, events.append, run_id="run_abc", state_id="state_123")) as client,
        ):
            response = client.get("/endpoint", response_classifier=accept_http_response)

        [request] = requests
        assert request.method == "GET"
        assert response.json() == {"data": "value"}
        [event] = events
        _assert_audited_event(execution, event)
        assert event.call_type is CallType.HTTP
        assert event.status is CallStatus.SUCCESS
        assert event.response_payload is not None
        assert event.response_payload.to_dict()["body"] == response.json()


# =============================================================================
# Orchestrator Wiring Contract Tests
# =============================================================================


class TestOrchestratorTelemetryWiringContract:
    """Verify Orchestrator correctly wires telemetry to PluginContext.

    These tests verify the contract: When a TelemetryManager is provided,
    Orchestrator MUST wire the telemetry_emit callback to PluginContext
    so that plugins can emit telemetry.

    CRITICAL: Uses production Orchestrator, not manual PluginContext wiring.
    """

    @pytest.fixture
    def landscape_db(self) -> LandscapeDB:
        """Fresh in-memory database for each test."""
        return make_landscape_db()

    def test_orchestrator_wires_telemetry_emit_to_context(
        self,
        landscape_db: LandscapeDB,
        payload_store,
    ) -> None:
        """Orchestrator wires a working telemetry_emit callback into PluginContext.

        Distinct from ``test_orchestrator_emits_lifecycle_telemetry``: that test
        only verifies the orchestrator emits its own RunStarted/RunFinished
        events. This test verifies the contract that ``ctx.telemetry_emit`` —
        the callback exposed to plugins via PluginContext — is itself a working
        path to the configured exporters. A plugin reaching for
        ``ctx.telemetry_emit`` and emitting an event must reach the exporter.

        Oracle strategy: capture the callback that the orchestrator wires onto
        the context, invoke it after the run with a synthetic probe event, and
        assert the probe lands in the test exporter. A no-op ``def`` or a
        misconfigured ``partial`` would silently drop the probe and fail the
        oracle, where the previous lambda-name check would have passed.
        """
        from datetime import UTC, datetime

        exporter = TelemetryTestExporter()
        config = MockTelemetryConfig(granularity=TelemetryGranularity.FULL)
        telemetry_manager = TelemetryManager(config, exporters=[exporter])

        # Capture the telemetry_emit callback from inside a transform
        captured_callback = None

        class TelemetryCapturingTransform(PassTransform):
            """Transform that captures the telemetry_emit callback."""

            name = "telemetry_capturing"
            determinism = Determinism.DETERMINISTIC

            def on_start(self, ctx: Any) -> None:
                super().on_start(ctx)
                nonlocal captured_callback
                captured_callback = ctx.telemetry_emit

        source = ListSource([{"id": 1, "text": "test"}])
        sink = CollectSink()

        pipeline_config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(TelemetryCapturingTransform())],
            sinks={"output": as_sink(sink)},
        )

        orchestrator = Orchestrator(landscape_db, telemetry_manager=telemetry_manager)
        orchestrator.run(
            pipeline_config,
            graph=build_production_graph(pipeline_config),
            payload_store=payload_store,
        )

        # CONTRACT: telemetry_emit must be captured (not None)
        assert captured_callback is not None, "ctx.telemetry_emit was not set on PluginContext"

        # CONTRACT: invoking the captured callback must actually deliver an
        # event to the configured exporter. Use a sentinel run_id so the probe
        # is unambiguously distinguishable from any RunStarted/RunFinished
        # events the orchestrator itself emitted during the run above.
        probe_run_id = "probe-run-id-wiring-contract"
        probe_event = ExternalCallCompleted(
            timestamp=datetime.now(UTC),
            run_id=probe_run_id,
            call_type=CallType.HTTP,
            provider="probe-provider",
            status=CallStatus.SUCCESS,
            latency_ms=1.0,
            state_id="probe-state",
        )

        captured_callback(probe_event)

        # Drain the async export queue so the exporter has observed the probe.
        telemetry_manager.flush()

        probe_matches = [event for event in exporter.events if isinstance(event, ExternalCallCompleted) and event.run_id == probe_run_id]
        assert len(probe_matches) == 1, (
            "ctx.telemetry_emit did not deliver the probe event to the exporter. "
            f"Captured callback: {captured_callback!r}. "
            f"Exporter received {len(exporter.events)} events: "
            f"{[type(e).__name__ for e in exporter.events]}"
        )
        delivered = probe_matches[0]
        assert delivered.provider == "probe-provider"
        assert delivered.state_id == "probe-state"

    def test_orchestrator_emits_lifecycle_telemetry(
        self,
        landscape_db: LandscapeDB,
        payload_store,
    ) -> None:
        """Orchestrator emits RunStarted and RunFinished telemetry."""
        exporter = TelemetryTestExporter()
        config = MockTelemetryConfig(granularity=TelemetryGranularity.FULL)
        telemetry_manager = TelemetryManager(config, exporters=[exporter])

        source = ListSource([{"id": 1, "text": "test"}])
        sink = CollectSink()

        pipeline_config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(PassTransform())],
            sinks={"output": as_sink(sink)},
        )

        registry = RateLimitRegistry(
            RuntimeRateLimitConfig.from_settings(
                RateLimitSettings(default_requests_per_minute=177, services={"api": ServiceRateLimit(limiter_wait_seconds=2.75)})
            )
        )
        bus = EventBus()
        starts: list[RunStarted] = []

        def observe_start(event: RunStarted) -> None:
            stored = make_factory(landscape_db).run_lifecycle.get_run(event.run_id)
            assert stored is not None
            assert stored.rate_limit_policy_json == registry.policy().to_json()
            starts.append(event)

        bus.subscribe(RunStarted, observe_start)
        orchestrator = Orchestrator(landscape_db, telemetry_manager=telemetry_manager, rate_limit_registry=registry, event_bus=bus)
        result = orchestrator.run(
            pipeline_config,
            graph=build_production_graph(pipeline_config),
            payload_store=payload_store,
        )

        # CONTRACT: Pipeline must complete successfully
        assert result.status == RunStatus.COMPLETED

        # CONTRACT: Must emit RunStarted
        exporter.assert_event_emitted("RunStarted")

        # CONTRACT: Must emit RunFinished
        exporter.assert_event_emitted("RunFinished")

        # CONTRACT: Events must have matching run_id
        run_started = exporter.get_events_of_type("RunStarted")[0]
        assert isinstance(run_started, RunStarted)
        assert starts == [run_started]
        assert run_started.rate_limit_policy == RateLimitSummary.from_policy(registry.policy())
        assert run_started.rate_limit_policy.services[0].requests_per_minute == 177
        run_finished = exporter.get_events_of_type("RunFinished")[0]
        assert run_started.run_id == result.run_id
        assert run_finished.run_id == result.run_id


# =============================================================================
# Plugin Telemetry Integration Tests (via Audited Clients)
# =============================================================================


class TestPluginTelemetryThroughAuditedClients:
    """Verify plugins emit telemetry through their audited clients.

    These tests verify that when plugins use AuditedLLMClient or
    AuditedHTTPClient, the telemetry events are correctly emitted.

    Note: Full orchestrator integration tests for batch transforms (like
    LLMTransform with provider="azure") require more complex setup. These
    tests verify the underlying client contracts that those plugins depend on.
    """

    def test_audited_llm_client_telemetry_flows_through_callback(self, openai_client: OpenAI) -> None:
        """Telemetry emitted by AuditedLLMClient flows through the callback.

        This verifies that when a plugin creates an AuditedLLMClient with
        the telemetry_emit callback from PluginContext, events are emitted.
        """
        from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient

        execution = _make_execution_recorder(request_hash="hash1", response_hash="hash2")

        # Simulate the telemetry callback that would come from Orchestrator
        exporter = TelemetryTestExporter()

        def telemetry_emit(event: Any) -> None:
            exporter.export(event)

        client = AuditedLLMClient(
            **mock_item_audit_authority("run-1"),
            execution=execution,
            state_id="state-1",
            run_id="run-1",
            telemetry_emit=telemetry_emit,
            underlying_client=openai_client,
            provider="azure",
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        # CONTRACT: ExternalCallCompleted must be emitted
        exporter.assert_event_emitted(
            "ExternalCallCompleted",
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
        )

    def test_audited_http_client_telemetry_flows_through_callback(self) -> None:
        """Telemetry emitted by AuditedHTTPClient flows through the callback.

        This verifies that when a plugin creates an AuditedHTTPClient with
        the telemetry_emit callback from PluginContext, events are emitted.
        """
        execution = _make_execution_recorder(request_hash="hash1", response_hash="hash2")

        # Simulate the telemetry callback that would come from Orchestrator
        exporter = TelemetryTestExporter()

        def telemetry_emit(event: Any) -> None:
            exporter.export(event)

        http_response = _json_response(200, {"success": True})

        with mock_http_stream(http_response), closing(_http_client(execution, telemetry_emit)) as client:
            client.post("/endpoint", response_classifier=accept_http_response, json={"data": "test"})

        # CONTRACT: ExternalCallCompleted must be emitted
        exporter.assert_event_emitted(
            "ExternalCallCompleted",
            call_type=CallType.HTTP,
            status=CallStatus.SUCCESS,
        )


# =============================================================================
# Telemetry Emission Order Contract Tests
# =============================================================================


class TestTelemetryEmissionOrderContract:
    """Verify telemetry is emitted AFTER Landscape recording.

    This is a critical contract: Telemetry is operational visibility,
    but Landscape is the legal record. Telemetry must NOT be emitted
    if Landscape recording fails.
    """

    def test_llm_client_emits_telemetry_after_landscape(self, openai_client: OpenAI) -> None:
        """AuditedLLMClient emits telemetry AFTER Landscape recording."""
        from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient

        call_order: list[str] = []

        execution = _make_execution_recorder()

        def mock_record_call(**kwargs):
            call_order.append("landscape")
            return _RecordedCall(request_hash="hash1", response_hash="hash2")

        execution.record_call.side_effect = mock_record_call

        def telemetry_emit(event: Any) -> None:
            call_order.append("telemetry")

        client = AuditedLLMClient(
            **mock_item_audit_authority("run-1"),
            execution=execution,
            state_id="state-1",
            run_id="run-1",
            telemetry_emit=telemetry_emit,
            underlying_client=openai_client,
            provider="azure",
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        # CONTRACT: Landscape must be recorded BEFORE telemetry is emitted
        assert call_order == ["landscape", "telemetry"]

    def test_http_client_emits_telemetry_after_landscape(self) -> None:
        """AuditedHTTPClient emits telemetry AFTER Landscape recording."""
        call_order: list[str] = []

        execution = _make_execution_recorder()

        def mock_record_call(**kwargs):
            call_order.append("landscape")
            return _RecordedCall(request_hash="hash1", response_hash="hash2")

        execution.record_call.side_effect = mock_record_call

        def telemetry_emit(event: Any) -> None:
            call_order.append("telemetry")

        http_response = _json_response(200, {"success": True})

        with mock_http_stream(http_response), closing(_http_client(execution, telemetry_emit)) as client:
            client.post("/endpoint", response_classifier=accept_http_response, json={"data": "test"})

        # CONTRACT: Landscape must be recorded BEFORE telemetry is emitted
        assert call_order == ["landscape", "telemetry"]

    @pytest.mark.parametrize("phase", ["admission", "settlement"])
    def test_no_telemetry_when_landscape_recording_fails(self, openai_client: OpenAI, phase: str) -> None:
        """Telemetry is NOT emitted if Landscape recording fails.

        This is critical: If Landscape fails, the event wasn't properly
        recorded. Emitting telemetry would be misleading.
        """
        from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient

        execution = _make_execution_recorder()
        if phase == "admission":
            execution.begin_call.side_effect = Exception("Database error")
        else:
            execution.record_call.side_effect = Exception("Database error")

        emitted_events: list[Any] = []

        def telemetry_emit(event: Any) -> None:
            emitted_events.append(event)

        client = AuditedLLMClient(
            **mock_item_audit_authority("run-1"),
            execution=execution,
            state_id="state-1",
            run_id="run-1",
            telemetry_emit=telemetry_emit,
            underlying_client=openai_client,
            provider="azure",
        )

        with pytest.raises(Exception, match="Database error"):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        # CONTRACT: No telemetry should be emitted when Landscape fails
        assert len(emitted_events) == 0, "Telemetry was emitted before Landscape!"
        execution.begin_call.assert_called_once()
        if phase == "admission":
            execution.record_call.assert_not_called()
        else:
            execution.record_call.assert_called_once()


# =============================================================================
# Telemetry Failure Isolation Contract Tests
# =============================================================================


class TestTelemetryFailureIsolationContract:
    """Verify telemetry failures don't corrupt audit trail or cause retries.

    This is a critical contract: Telemetry is operational visibility.
    A telemetry failure must NOT:
    1. Cause a second audit record
    2. Change the call outcome
    3. Trigger retry logic
    """

    def test_llm_client_isolates_telemetry_failure(self, openai_client: OpenAI) -> None:
        """AuditedLLMClient isolates telemetry failure from call result."""
        from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient

        execution = _make_execution_recorder(request_hash="hash1", response_hash="hash2")

        def failing_telemetry_emit(event: Any) -> None:
            raise RuntimeError("Telemetry export failed!")

        client = AuditedLLMClient(
            **mock_item_audit_authority("run-1"),
            execution=execution,
            state_id="state-1",
            run_id="run-1",
            telemetry_emit=failing_telemetry_emit,
            underlying_client=openai_client,
            provider="azure",
        )

        # CONTRACT: Call should succeed despite telemetry failure
        response = client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        assert response.content == "Hello!"

        # CONTRACT: Only ONE audit record should exist
        assert execution.record_call.call_count == 1

        # CONTRACT: Audit record should show SUCCESS
        call_kwargs = execution.record_call.call_args.kwargs
        assert call_kwargs["status"] == CallStatus.SUCCESS

    def test_http_client_isolates_telemetry_failure(self) -> None:
        """AuditedHTTPClient isolates telemetry failure from call result."""
        execution = _make_execution_recorder(request_hash="hash1", response_hash="hash2")

        def failing_telemetry_emit(event: Any) -> None:
            raise RuntimeError("Telemetry export failed!")

        http_response = _json_response(200, {"success": True})

        with mock_http_stream(http_response), closing(_http_client(execution, failing_telemetry_emit)) as client:
            # CONTRACT: Call should succeed despite telemetry failure
            response = client.post("/endpoint", response_classifier=accept_http_response, json={"data": "test"})

        assert response.status_code == 200

        # CONTRACT: Only ONE audit record should exist
        assert execution.record_call.call_count == 1

        # CONTRACT: Audit record should show SUCCESS
        call_kwargs = execution.record_call.call_args.kwargs
        assert call_kwargs["status"] == CallStatus.SUCCESS
