"""Provider time and limiter time must stay separate across audit layers."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from elspeth.contracts import CallType
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.contexts import LimiterProtocol
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.core.rate_limit import NoOpLimiter, RateLimitRegistry
from elspeth.core.rate_limit.registry import RunRateLimitRegistry
from elspeth.plugins.infrastructure.clients.base import AuditedClientBase, CallTiming
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient
from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient, NetworkError
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.plugins.transforms.llm.providers.gateway import GatewayLLMProvider
from elspeth.plugins.transforms.llm.providers.openrouter import OpenRouterLLMProvider
from tests.fixtures.factories import accept_http_response
from tests.fixtures.landscape import make_recorder_with_run
from tests.fixtures.mock_audit import mock_audit_authority
from tests.unit.plugins.clients.test_audited_llm_client import FakeExecutionRepository, FakeOpenAIClient, provider_response
from tests.unit.plugins.llm.test_provider_gateway import _completion_body, _gateway_response
from tests.unit.plugins.transforms.aws import test_textract_client as asynchronous
from tests.unit.plugins.transforms.aws import test_textract_inline_client as inline


@dataclass
class Clock:
    now: float = 10.0
    acquisitions: int = 0

    def acquire(self, *, timeout: float | None = None) -> None:
        self.acquisitions += 1
        self.now += 2.0

    def send(self) -> None:
        self.now += 0.125

    def limiter(self) -> LimiterProtocol:
        limiter = Mock(spec=LimiterProtocol)
        limiter.acquire.side_effect = self.acquire
        return limiter


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(time, "perf_counter", lambda: clock.now)
    return clock


def test_run_shutdown_reaches_shared_client_without_cancelling_another_run() -> None:
    registry = RateLimitRegistry(RuntimeRateLimitConfig(enabled=True, default_requests_per_minute=1, persistence_path=None, services={}))
    shutdown = threading.Event()
    stopped = RunRateLimitRegistry(registry, shutdown)
    active = RunRateLimitRegistry(registry, threading.Event())
    client = AuditedClientBase(
        execution=FakeExecutionRepository(),
        state_id="state",
        run_id="run",
        telemetry_emit=lambda _: None,
        limiter=stopped.get_limiter("provider"),
    )
    try:
        shutdown.set()
        with pytest.raises(InterruptedError):
            client._acquire_rate_limit(timing=CallTiming())
        assert active.get_limiter("provider").try_acquire()
    finally:
        registry.close()


@pytest.mark.parametrize("limiting", ["enabled", "disabled", "absent", "timeout"])
def test_get_operation_round_trip(clock: Clock, monkeypatch: pytest.MonkeyPatch, limiting: str) -> None:
    setup = make_recorder_with_run()
    operation = setup.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
    limiter: LimiterProtocol | None = clock.limiter()
    if limiting == "absent":
        limiter = None
    elif limiting == "disabled":
        limiter = NoOpLimiter()
    elif limiting == "timeout":

        def refuse(*, timeout: float | None = None) -> None:
            clock.acquire(timeout=timeout)
            raise LimiterWaitExceeded("example", 2.0)

        monkeypatch.setattr(limiter, "acquire", refuse)

    def send(_client: httpx.Client, method: str, url: str, **_kwargs: Any) -> httpx.Response:
        clock.send()
        return httpx.Response(200, json={}, request=httpx.Request(method, url))

    monkeypatch.setattr(AuditedHTTPClient, "_request_with_optional_body_cap", staticmethod(send))
    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        execution=setup.factory.plugin_audit_writer(),
        state_id=None,
        operation_id=operation.operation_id,
        coordination_token=setup.coordination_token,
        run_id=setup.run_id,
        telemetry_emit=lambda _: None,
        limiter=limiter,
    )
    try:
        if limiting == "timeout":
            with pytest.raises(LimiterWaitExceeded):
                client.get("https://example.com/", response_classifier=accept_http_response)
        else:
            client.get("https://example.com/", response_classifier=accept_http_response)
    finally:
        client.close()
    [call] = setup.execution.get_operation_calls(operation.operation_id)
    assert call.latency_ms == (None if limiting == "timeout" else 125.0)
    assert call.limiter_wait_ms == (2000.0 if limiting in {"enabled", "timeout"} else None)
    assert call.error_json is None or "limiter_wait_ms" not in call.error_json


@pytest.mark.parametrize("provider_name", ["gateway", "openrouter"])
@pytest.mark.parametrize("failed", [False, True])
def test_logical_and_transport_calls_share_one_measurement(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, provider_name: str, failed: bool
) -> None:
    setup = make_recorder_with_run()
    operation = setup.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
    parent = LLMAuditParent.for_operation(operation_id=operation.operation_id, coordination_token=setup.coordination_token)

    def send(_client: httpx.Client, method: str, url: str, **_kwargs: Any) -> httpx.Response:
        clock.send()
        request = httpx.Request(method, url)
        if failed:
            raise httpx.ConnectError("offline", request=request)
        response = _gateway_response(_completion_body(usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}))
        response.request = request
        return response

    def emit(_event: object) -> None:
        clock.now += 0.5  # Local work must not inflate the logical provider duration.

    monkeypatch.setattr(AuditedHTTPClient, "_request_with_optional_body_cap", staticmethod(send))
    options: dict[str, Any] = {
        "api_key": "test-key",
        "recorder": setup.factory.plugin_audit_writer(),
        "run_id": setup.run_id,
        "telemetry_emit": emit,
        "limiter": clock.limiter(),
    }
    provider = (
        GatewayLLMProvider(endpoint="https://gateway.example.com/v1", contract_major=1, required_capabilities=(), **options)
        if provider_name == "gateway"
        else OpenRouterLLMProvider(**options)
    )

    def execute() -> None:
        provider.execute_query(
            [ChatMessage(role="user", content="hello")], model="standard", temperature=0.0, max_tokens=32, audit_parent=parent
        )

    try:
        if failed:
            with pytest.raises(NetworkError):
                execute()
        else:
            execute()
    finally:
        provider.close()
    physical, logical = setup.execution.get_operation_calls(operation.operation_id)
    assert (physical.call_type, logical.call_type) == (CallType.HTTP, CallType.LLM)
    assert clock.acquisitions == 1
    for call in (physical, logical):
        assert (call.latency_ms, call.limiter_wait_ms) == (125.0, 2000.0)


@pytest.mark.parametrize("operation", ["start", "poll", "analyze"])
def test_textract_times_only_sdk_dispatch(clock: Clock, operation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if operation == "analyze":
        sdk = inline.FakeSyncSDK()
        sync, recorder, _, limiter = inline._client(sdk)
        monkeypatch.setattr(limiter, "acquire", clock.acquire)

        def analyze(**_kwargs: Any) -> object:
            clock.send()
            return sdk.analyze_response

        monkeypatch.setattr(sdk, "analyze_document", analyze)
        inline._analyze(sync)
    else:
        jobs = asynchronous.FakeSDK()
        client, recorder, _, limiter = asynchronous._client(jobs)
        monkeypatch.setattr(limiter, "acquire", clock.acquire)

        def dispatch(**_kwargs: Any) -> object:
            clock.send()
            if operation == "start":
                return jobs.start_response
            return {
                "JobStatus": "IN_PROGRESS",
                "DocumentMetadata": {"Pages": 1},
                "Blocks": [],
                "ResponseMetadata": asynchronous._metadata(),
            }

        if operation == "start":
            monkeypatch.setattr(jobs, "start_document_analysis", dispatch)
            asynchronous._start(client)
        else:
            monkeypatch.setattr(jobs, "get_document_analysis", dispatch)
            client.get_document_analysis(job_id="job-1", next_token=None, poll=asynchronous.make_poll())
    [call] = recorder.calls
    assert (call["latency_ms"], call["limiter_wait_ms"]) == (125.0, 2000.0)


def test_sdk_records_wait_after_single_acquire(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    sdk = FakeOpenAIClient()
    recorder = FakeExecutionRepository()

    def create(**_kwargs: Any) -> object:
        clock.send()
        return provider_response()

    monkeypatch.setattr(sdk.chat.completions, "create", create)
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=recorder,
        state_id="state_123",
        run_id="run-1",
        telemetry_emit=lambda _: None,
        underlying_client=sdk,
        limiter=clock.limiter(),
    )
    client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])
    [call] = recorder.recorded_calls
    assert (call["latency_ms"], call["limiter_wait_ms"]) == (125.0, 2000.0)
