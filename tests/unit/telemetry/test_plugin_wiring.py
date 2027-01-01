# tests/unit/telemetry/test_plugin_wiring.py
"""Verify all external-call plugins wire telemetry correctly.

Behavioral tests — each plugin is instantiated, started, and processes
a row. We verify that telemetry_emit is invoked with an
ExternalCallCompleted event, proving the full wiring chain works:

    on_start(ctx) → captures telemetry_emit → creates audited client → client emits telemetry

This is a regression guard: if a plugin bypasses audited clients or
forgets to pass telemetry_emit, these tests fail.
"""

from __future__ import annotations

import ast
import itertools
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from elspeth.contracts import Call, CallStatus, CallType
from elspeth.contracts.audit_protocols import PluginAuditWriter
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.events import ExternalCallCompleted
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage
from elspeth.core.canonical import stable_hash
from elspeth.core.rate_limit.registry import NoOpLimiter
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.testing import make_pipeline_row
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import make_context, make_streaming_response, make_token_info, mock_http_stream
from tests.fixtures.mock_audit import mock_audit_authority, mock_item_audit_authority
from tests.helpers.tree_gate import iter_gate_sources


class _ExecutionRepositoryDouble:
    def __init__(self) -> None:
        self._call_counter = itertools.count()
        self._operation_call_counter = itertools.count()
        self.recorded_calls: list[dict[str, Any]] = []

    def allocate_call_index(self, state_id: str, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        return next(self._call_counter)

    def allocate_operation_call_index(self, operation_id: str, *, coordination_token: CoordinationToken) -> int:
        return next(self._operation_call_counter)

    begin_call = begin_recording

    def record_call(
        self,
        state_id: str,
        call_index: int,
        call_type: CallType,
        status: CallStatus,
        request_data: Any,
        response_data: Any | None = None,
        error: Any | None = None,
        latency_ms: float | None = None,
        *,
        effect_class: object = None,
        limiter_wait_ms: float | None = None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        request_ref: str | None = None,
        response_ref: str | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        source_call_id: str | None = None,
        call_id: str | None = None,
        created_at: datetime | None = None,
    ) -> Call:
        call_kwargs = {
            "state_id": state_id,
            "call_index": call_index,
            "call_type": call_type,
            "status": status,
            "request_data": request_data,
            "response_data": response_data,
            "error": error,
            "latency_ms": latency_ms,
            "limiter_wait_ms": limiter_wait_ms,
            "request_ref": request_ref,
            "response_ref": response_ref,
            "approved_prompt_artifact_hash": approved_prompt_artifact_hash,
            "token_usage": token_usage,
            "source_call_id": source_call_id,
            "call_id": call_id,
            "created_at": created_at,
        }
        self.recorded_calls.append(call_kwargs)
        return self._recorded_call(call_kwargs)

    def record_operation_call(
        self,
        operation_id: str,
        call_type: CallType,
        status: CallStatus,
        request_data: Any,
        response_data: Any | None = None,
        error: Any | None = None,
        latency_ms: float | None = None,
        *,
        effect_class: object = None,
        limiter_wait_ms: float | None = None,
        coordination_token: CoordinationToken,
        call_index: int | None = None,
        request_ref: str | None = None,
        response_ref: str | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        source_call_id: str | None = None,
        call_id: str | None = None,
        created_at: datetime | None = None,
    ) -> Call:
        actual_call_index = (
            call_index
            if call_index is not None
            else self.allocate_operation_call_index(operation_id, coordination_token=coordination_token)
        )
        call_kwargs = {
            "operation_id": operation_id,
            "call_index": actual_call_index,
            "call_type": call_type,
            "status": status,
            "request_data": request_data,
            "response_data": response_data,
            "error": error,
            "latency_ms": latency_ms,
            "limiter_wait_ms": limiter_wait_ms,
            "request_ref": request_ref,
            "response_ref": response_ref,
            "approved_prompt_artifact_hash": approved_prompt_artifact_hash,
            "token_usage": token_usage,
            "source_call_id": source_call_id,
            "call_id": call_id,
            "created_at": created_at,
        }
        self.recorded_calls.append(call_kwargs)
        return self._recorded_call(call_kwargs)

    def _recorded_call(self, call_kwargs: dict[str, Any]) -> Call:
        return Call(
            effect_class=CallEffect.PAID,
            settled_at=call_kwargs["created_at"] if call_kwargs["created_at"] is not None else datetime.now(UTC),
            call_id=call_kwargs["call_id"] if call_kwargs["call_id"] is not None else f"call_{len(self.recorded_calls)}",
            call_index=call_kwargs["call_index"],
            call_type=call_kwargs["call_type"],
            status=call_kwargs["status"],
            request_hash="req_hash_123",
            response_hash="resp_hash_456" if call_kwargs["response_data"] is not None else None,
            created_at=call_kwargs["created_at"] if call_kwargs["created_at"] is not None else datetime.now(UTC),
            state_id=call_kwargs.get("state_id"),
            operation_id=call_kwargs.get("operation_id"),
            request_ref=call_kwargs["request_ref"] or stable_hash(call_kwargs["request_data"].to_dict()),
            response_ref=call_kwargs["response_ref"]
            or (stable_hash(call_kwargs["response_data"].to_dict()) if call_kwargs["response_data"] is not None else None),
            latency_ms=call_kwargs["latency_ms"],
            limiter_wait_ms=call_kwargs["limiter_wait_ms"],
            approved_prompt_artifact_hash=call_kwargs["approved_prompt_artifact_hash"],
            prompt_tokens=call_kwargs["token_usage"].prompt_tokens,
            completion_tokens=call_kwargs["token_usage"].completion_tokens,
            cached_prompt_tokens=call_kwargs["token_usage"].cached_prompt_tokens,
            reasoning_tokens=call_kwargs["token_usage"].reasoning_tokens,
            source_call_id=call_kwargs["source_call_id"],
        )


class _RateLimitRegistryDouble:
    def __init__(self) -> None:
        self.limiter = NoOpLimiter()

    def get_limiter(self, service_name: str) -> NoOpLimiter:
        return self.limiter


class _FakeOpenAICompletionCreator:
    def __init__(self) -> None:
        message = SimpleNamespace(content='{"score": 85}')
        choice = SimpleNamespace(message=message, finish_reason="stop")
        usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
        self.response = SimpleNamespace(
            choices=[choice],
            model="gpt-4o",
            usage=usage,
            model_dump=lambda: {"choices": [{"message": {"content": message.content}, "finish_reason": choice.finish_reason}]},
        )
        self.call_count = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.call_count += 1
        return self.response


class _FakeOpenAIClient:
    def __init__(self) -> None:
        self.create_completion = _FakeOpenAICompletionCreator()
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create_completion))
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _make_lifecycle_ctx(events: list[Any]) -> PluginContext:
    """Create a LifecycleContext double that captures telemetry events."""
    return PluginContext(
        **mock_audit_authority("test-run"),
        config={},
        run_id="test-run",
        node_id="node-001",
        landscape=_ExecutionRepositoryDouble(),
        rate_limit_registry=None,
        telemetry_emit=events.append,
        concurrency_config=None,
        payload_store=SimpleNamespace(store=lambda data: "payload_hash"),
        shutdown_event=None,
    )


def _make_transform_ctx(recorder: _ExecutionRepositoryDouble) -> PluginContext:
    """Create a TransformContext double for _process_row calls."""
    return make_context(
        **mock_audit_authority("test-run", token_id="token-001", node_id="node-001"),
        run_id="test-run",
        state_id="state-001",
        node_id="node-001",
        token=make_token_info(token_id="token-001"),
        landscape=recorder,
    )


# ---------------------------------------------------------------------------
# Behavioral tests: verify telemetry_emit is invoked after external calls
# ---------------------------------------------------------------------------


class TestLLMTransformTelemetryWiring:
    """LLMTransform (azure provider) wires telemetry_emit through to AuditedLLMClient.

    Chain: on_start → AzureLLMProvider → AuditedLLMClient → telemetry_emit
    """

    @pytest.fixture(autouse=True)
    def mock_azure_openai(self):
        with patch("openai.AzureOpenAI") as mock_cls:
            client = _FakeOpenAIClient()
            mock_cls.return_value = client
            yield client

    def test_telemetry_emitted_on_llm_call(self) -> None:
        """After on_start + _process_row, telemetry_emit receives ExternalCallCompleted."""
        from elspeth.plugins.transforms.llm.transform import LLMTransform

        transform = LLMTransform(
            {
                "provider": "azure",
                "deployment_name": "gpt-4o",
                "endpoint": "https://test.openai.azure.com",
                "api_key": "test-key",
                "prompt_template": "Analyze: {{ row.text }}",
                "schema": {"mode": "observed"},
                "required_input_fields": [],
            }
        )
        transform.on_error = "quarantine_sink"

        events: list[Any] = []
        lifecycle_ctx = _make_lifecycle_ctx(events)
        transform.on_start(lifecycle_ctx)

        row = make_pipeline_row({"text": "Test input"})
        process_ctx = _make_transform_ctx(lifecycle_ctx.landscape)
        transform._process_row(row, process_ctx)

        # telemetry_emit must have been invoked with an LLM call event
        llm_events = [e for e in events if isinstance(e, ExternalCallCompleted) and e.call_type == CallType.LLM]
        assert len(llm_events) >= 1, (
            f"Expected ExternalCallCompleted(LLM) event from telemetry_emit, got: {[type(e).__name__ for e in events]}"
        )

        transform.close()


class TestBedrockProviderTelemetryWiring:
    """BedrockLLMProvider emits through its AuditedLLMClient."""

    def test_telemetry_emitted_on_bedrock_llm_call(self) -> None:
        from litellm.types.utils import ModelResponse, Usage

        from elspeth.plugins.transforms.llm.providers.bedrock import BedrockCredentials, BedrockLLMProvider

        response = ModelResponse(
            choices=[
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "classified"},
                    "finish_reason": "stop",
                }
            ],
            model="bedrock/anthropic.test-model-v1:0",
            usage=Usage(prompt_tokens=3, completion_tokens=1, total_tokens=4),
        )
        events: list[Any] = []
        provider = BedrockLLMProvider(
            region_name=None,
            credentials=BedrockCredentials(),
            recorder=cast(PluginAuditWriter, _ExecutionRepositoryDouble()),
            run_id="test-run",
            telemetry_emit=events.append,
        )

        try:
            with patch("litellm.completion", return_value=response):
                result = provider.execute_query(
                    messages=[ChatMessage(role="user", content="classify")],
                    model="bedrock/anthropic.test-model-v1:0",
                    temperature=0.0,
                    max_tokens=16,
                    audit_parent=LLMAuditParent.for_row(
                        **mock_item_audit_authority("test-run", token_id="token-001"),
                        state_id="state-001",
                        token_id="token-001",
                    ),
                )
        finally:
            provider.close()

        assert result.content == "classified"
        llm_events = [event for event in events if isinstance(event, ExternalCallCompleted) and event.call_type == CallType.LLM]
        assert len(llm_events) == 1


class TestGatewayProviderTelemetryWiring:
    """GatewayLLMProvider emits through its AuditedHTTPClient.

    Chain: GatewayLLMProvider.execute_query → AuditedHTTPClient → telemetry_emit

    Unlike Azure/Bedrock, the gateway transport is raw HTTP (like OpenRouter),
    so the audited client records a CallType.HTTP transport row, not LLM.
    """

    def test_telemetry_emitted_on_gateway_llm_call(self) -> None:
        import respx

        from elspeth.plugins.transforms.llm.providers.gateway import GatewayLLMProvider

        endpoint = "https://gateway.example.com/v1"
        response_body = {
            "id": "gwcmpl-req-1",
            "object": "chat.completion",
            "created": 1_700_000_000,
            "model": "standard",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "classified"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1},
        }

        events: list[Any] = []
        provider = GatewayLLMProvider(
            endpoint=endpoint,
            api_key="test-bearer-token",
            contract_major=1,
            required_capabilities=(),
            timeout_seconds=30.0,
            recorder=cast(PluginAuditWriter, _ExecutionRepositoryDouble()),
            run_id="test-run",
            telemetry_emit=events.append,
        )

        try:
            with respx.mock:
                respx.post(f"{endpoint}/chat/completions").mock(
                    return_value=make_streaming_response(
                        200,
                        body=json.dumps(response_body).encode("utf-8"),
                        headers={
                            "content-type": "application/json",
                            "X-ELSPETH-LLM-Gateway-Contract": "1",
                        },
                    )
                )
                result = provider.execute_query(
                    messages=[ChatMessage(role="user", content="classify")],
                    model="standard",
                    temperature=0.0,
                    max_tokens=16,
                    audit_parent=LLMAuditParent.for_row(
                        **mock_item_audit_authority("test-run", token_id="token-001"),
                        state_id="state-001",
                        token_id="token-001",
                    ),
                )
        finally:
            provider.close()

        assert result.content == "classified"
        # The underlying transport is HTTP (AuditedHTTPClient), so telemetry
        # carries the HTTP transport row's completion event — mirroring the
        # OpenRouter wiring pattern this provider follows.
        http_events = [event for event in events if isinstance(event, ExternalCallCompleted) and event.call_type == CallType.HTTP]
        assert len(http_events) >= 1, (
            f"Expected ExternalCallCompleted(HTTP) event from telemetry_emit, got: {[type(e).__name__ for e in events]}"
        )


class TestAzureSafetyTelemetryWiring:
    """Azure safety transforms wire telemetry_emit through to AuditedHTTPClient.

    Chain: on_start → _get_http_client → AuditedHTTPClient → telemetry_emit
    Tested via AzureContentSafety (concrete subclass of BaseAzureSafetyTransform).
    """

    def test_telemetry_emitted_on_safety_api_call(self) -> None:
        """After on_start + _process_row, telemetry_emit receives ExternalCallCompleted."""
        from elspeth.plugins.transforms.azure.content_safety import AzureContentSafety

        transform = AzureContentSafety(
            {
                "endpoint": "https://test.cognitiveservices.azure.com",
                "api_key": "test-key",
                "fields": ["text"],
                "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 0},
                "schema": {"mode": "observed"},
                "required_input_fields": [],
            }
        )
        transform.on_error = "quarantine_sink"

        events: list[Any] = []
        lifecycle_ctx = _make_lifecycle_ctx(events)
        transform.on_start(lifecycle_ctx)

        row = make_pipeline_row({"text": "Safe content for analysis"})
        process_ctx = _make_transform_ctx(lifecycle_ctx.landscape)

        api_response = {
            "categoriesAnalysis": [
                {"category": "Hate", "severity": 0},
                {"category": "Violence", "severity": 0},
                {"category": "SelfHarm", "severity": 0},
                {"category": "Sexual", "severity": 0},
            ]
        }
        mock_response = make_streaming_response(
            200,
            headers={"content-type": "application/json"},
            body=json.dumps(api_response).encode("utf-8"),
        )

        with mock_http_stream(mock_response) as requests:
            result = transform._process_row(row, process_ctx)
        (request,) = requests
        assert request.method == "POST"
        assert result.status == "success"

        # telemetry_emit must have been invoked with an HTTP call event
        http_events = [e for e in events if isinstance(e, ExternalCallCompleted) and e.call_type == CallType.HTTP]
        assert len(http_events) >= 1, (
            f"Expected ExternalCallCompleted(HTTP) event from telemetry_emit, got: {[type(e).__name__ for e in events]}"
        )

        transform.close()


class TestWebScrapeTelemetryWiring:
    """WebScrapeTransform wires telemetry_emit through to AuditedHTTPClient.

    Chain: on_start → process → AuditedHTTPClient → telemetry_emit
    """

    def test_telemetry_emitted_on_web_scrape(self) -> None:
        """After on_start + process, telemetry_emit receives ExternalCallCompleted."""
        from elspeth.plugins.transforms.web_scrape import WebScrapeTransform

        transform = WebScrapeTransform(
            {
                "url_field": "url",
                "content_field": "page_content",
                "fingerprint_field": "page_fingerprint",
                "http": {
                    "abuse_contact": "test@example.com",
                    "scraping_reason": "unit test",
                    "timeout": 10,
                },
                "schema": {"mode": "observed"},
                "required_input_fields": ["url"],
            }
        )
        transform.on_error = "quarantine_sink"

        events: list[Any] = []
        lifecycle_ctx = _make_lifecycle_ctx(events)
        # WebScrapeTransform requires rate_limit_registry
        lifecycle_ctx.rate_limit_registry = _RateLimitRegistryDouble()

        transform.on_start(lifecycle_ctx)

        row = make_pipeline_row({"url": "https://example.com/page"})
        process_ctx = _make_transform_ctx(lifecycle_ctx.landscape)

        # Mock SSRF validation and HTTP response
        from elspeth.core.security.web import SSRFSafeRequest

        safe_request = SSRFSafeRequest(
            original_url="https://example.com/page",
            resolved_ip="93.184.216.34",
            host_header="example.com",
            port=443,
            path="/page",
            scheme="https",
            bare_hostname="example.com",
        )
        mock_response = make_streaming_response(
            200,
            body=b"<html><body><p>Test content</p></body></html>",
            headers={"content-type": "text/html"},
        )

        with (
            patch(
                "elspeth.plugins.transforms.web_scrape.validate_url_for_ssrf",
                return_value=safe_request,
            ),
            mock_http_stream(mock_response) as requests,
        ):
            result = transform.process(row, process_ctx)
        (request,) = requests
        assert request.method == "GET"
        assert str(request.url) == "https://93.184.216.34/page"
        assert request.headers["host"] == "example.com"
        assert result.status == "success"

        # telemetry_emit must have been invoked with an HTTP call event
        http_events = [e for e in events if isinstance(e, ExternalCallCompleted) and e.call_type == CallType.HTTP]
        assert len(http_events) >= 1, (
            f"Expected ExternalCallCompleted(HTTP) event from telemetry_emit, got: {[type(e).__name__ for e in events]}"
        )

        transform.close()


class TestBlobFetchTelemetryWiring:
    """BlobFetch wires telemetry_emit through to AuditedHTTPClient.

    Chain: on_start -> process -> AuditedHTTPClient -> telemetry_emit
    """

    def test_telemetry_emitted_on_blob_fetch(self) -> None:
        """After on_start + process, telemetry_emit receives ExternalCallCompleted."""
        from elspeth.core.security.web import SSRFSafeRequest
        from elspeth.plugins.transforms.blob_fetch import BlobFetch

        transform = BlobFetch(
            {
                "url_field": "url",
                "http": {
                    "abuse_contact": "test@example.com",
                    "fetch_reason": "unit test",
                    "timeout": 10,
                    "allowed_hosts": ["93.184.216.34/32"],
                },
                "schema": {"mode": "observed"},
                "required_input_fields": ["url"],
            }
        )

        events: list[Any] = []
        lifecycle_ctx = _make_lifecycle_ctx(events)
        lifecycle_ctx.rate_limit_registry = _RateLimitRegistryDouble()
        transform.on_start(lifecycle_ctx)

        row = make_pipeline_row({"url": "https://example.com/data.csv"})
        process_ctx = _make_transform_ctx(lifecycle_ctx.landscape)
        safe_request = SSRFSafeRequest(
            original_url="https://example.com/data.csv",
            resolved_ip="93.184.216.34",
            host_header="example.com",
            port=443,
            path="/data.csv",
            scheme="https",
            bare_hostname="example.com",
        )
        mock_response = make_streaming_response(
            200,
            body=b"id,name\n1,alice\n",
            headers={"content-type": "text/csv"},
        )

        with (
            patch(
                "elspeth.plugins.transforms.blob_fetch.validate_url_for_ssrf",
                return_value=safe_request,
            ),
            mock_http_stream(mock_response) as requests,
        ):
            result = transform.process(row, process_ctx)

        (request,) = requests
        assert request.method == "GET"
        assert str(request.url) == "https://93.184.216.34/data.csv"
        assert request.headers["host"] == "example.com"
        assert result.status == "success"
        http_events = [e for e in events if isinstance(e, ExternalCallCompleted) and e.call_type == CallType.HTTP]
        assert len(http_events) >= 1, (
            f"Expected ExternalCallCompleted(HTTP) event from telemetry_emit, got: {[type(e).__name__ for e in events]}"
        )

        transform.close()


# ---------------------------------------------------------------------------
# Behavioral wiring for the shared Power Automate transport
# ---------------------------------------------------------------------------


class TestPowerAutomateTelemetryWiring:
    """Source operations and bound sink HTTP capabilities emit audited HTTP events."""

    @pytest.mark.parametrize("component", ["source", "sink"])
    def test_telemetry_emitted_on_power_automate_call(self, monkeypatch: pytest.MonkeyPatch, component: str) -> None:
        import respx

        from elspeth.contracts.sink_effect_http import SinkEffectHTTPBindContext, SinkEffectHTTPPostRequest
        from elspeth.plugins.infrastructure.clients.power_automate import PowerAutomateHTTPPostFactory, PowerAutomateOperationClient
        from elspeth.plugins.infrastructure.power_automate import PowerAutomateSinkConfig, PowerAutomateSourceConfig

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fake-test-fingerprint-key")
        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", lambda *args, **kwargs: ["93.184.216.34"])
        options = {
            "auth": {"method": "sas_url", "trigger_url_secret": "https://flows.example.org/read?sig=fake-test-capability"},
            "allowed_origin": "https://flows.example.org",
            "schema": {"mode": "flexible", "fields": ["id: str"]},
        }
        events: list[Any] = []
        recorder = _ExecutionRepositoryDouble()
        token = CoordinationToken("test-run", "test-worker", 1)
        with respx.mock:
            route = respx.post("https://93.184.216.34:443/read?sig=fake-test-capability").mock(
                return_value=make_streaming_response(headers={"content-type": "application/json"}, body=b'{"ok":true}')
            )
            if component == "source":
                source_config = PowerAutomateSourceConfig.from_dict({**options, "on_validation_failure": "discard"})
                with PowerAutomateOperationClient(
                    source_config,
                    recorder=recorder,
                    run_id="test-run",
                    operation_id="source-load",
                    coordination_token=token,
                    telemetry_emit=events.append,
                    before_send=lambda: None,
                ) as client:
                    response = client.post_json({"operation": "read"}, parse_response=bytes)
            else:
                sink_config = PowerAutomateSinkConfig.from_dict({**options, "fields": ["id"]})
                capability = PowerAutomateHTTPPostFactory(sink_config, safe_config={"allowed_origin": "https://flows.example.org"}).bind(
                    SinkEffectHTTPBindContext(recorder, "test-run", "sink-write", token, events.append, lambda: None)
                )
                response = capability.post_json(SinkEffectHTTPPostRequest({"operation": "write", "id": "row-1"}, parse_response=bytes))
            assert route.call_count == 1

        http_events = [event for event in events if isinstance(event, ExternalCallCompleted) and event.call_type is CallType.HTTP]
        assert len(http_events) == 1
        assert http_events[0].status is CallStatus.SUCCESS
        assert http_events[0].run_id == "test-run"
        assert response.call_id == "call_1"
        assert recorder.recorded_calls[0]["operation_id"] == ("source-load" if component == "source" else "sink-write")


# ---------------------------------------------------------------------------
# Structural discovery: find unregistered plugins that use audited clients
# ---------------------------------------------------------------------------

# All known plugins that use audited clients (wired or exempt)
_KNOWN_AUDITED_CLIENT_USERS: set[str] = {
    # Wired — tested behaviorally above
    "src/elspeth/plugins/transforms/llm/transform.py",
    "src/elspeth/plugins/transforms/llm/providers/azure.py",
    "src/elspeth/plugins/transforms/llm/providers/bedrock.py",
    "src/elspeth/plugins/transforms/llm/providers/openrouter.py",
    "src/elspeth/plugins/transforms/llm/providers/gateway.py",
    "src/elspeth/plugins/transforms/azure/base.py",
    # Shared analyze/poll core for azure_document_intelligence and
    # azure_content_understanding; each plugin's respx test drives the real
    # AuditedHTTPClient and asserts the ExternalCallCompleted telemetry.
    "src/elspeth/plugins/transforms/azure/analyze_lro.py",
    "src/elspeth/plugins/transforms/web_scrape.py",
    "src/elspeth/plugins/transforms/blob_fetch.py",
    "src/elspeth/plugins/infrastructure/clients/power_automate.py",
    # Batch APIs — use file uploads, not per-row audited clients
    "src/elspeth/plugins/transforms/llm/azure_batch.py",
    "src/elspeth/plugins/transforms/llm/openrouter_batch.py",
    # Legacy transforms (pending deletion)
    "src/elspeth/plugins/transforms/llm/azure.py",
    "src/elspeth/plugins/transforms/llm/azure_multi_query.py",
    "src/elspeth/plugins/transforms/llm/openrouter.py",
    "src/elspeth/plugins/transforms/llm/openrouter_multi_query.py",
    # RAG retrieval — uses AuditedHTTPClient for Azure Search API
    "src/elspeth/plugins/infrastructure/clients/retrieval/azure_search.py",
    # Client definitions (define, not use)
    "src/elspeth/plugins/infrastructure/clients/llm.py",
    "src/elspeth/plugins/infrastructure/clients/http.py",
    "src/elspeth/plugins/transforms/llm/base.py",
}


class TestExternalCallPluginRegistry:
    """Ensure no plugin uses audited clients without being registered."""

    def test_all_audited_client_users_are_registered(self) -> None:
        """Find plugins that import and instantiate audited clients.

        Uses AST parsing to detect actual constructor calls (not just string
        matching). Fails if any unregistered plugin uses audited clients.
        """
        plugins_dir = Path("src/elspeth/plugins")
        audited_client_names = {"AuditedLLMClient", "AuditedHTTPClient"}
        found_plugins: set[str] = set()

        for parsed in iter_gate_sources(plugins_dir):
            py_file = parsed.path
            if py_file.name.startswith("_"):
                continue

            # Check for constructor calls: AuditedLLMClient(...) or AuditedHTTPClient(...)
            for node in ast.walk(parsed.tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in audited_client_names:
                    found_plugins.add(str(py_file))

        unknown = found_plugins - _KNOWN_AUDITED_CLIENT_USERS
        assert not unknown, (
            f"Found plugins using audited clients that are not registered in "
            f"_KNOWN_AUDITED_CLIENT_USERS: {unknown}. "
            f"Add them to the known set and create a behavioral telemetry test."
        )
