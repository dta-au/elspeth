# tests/unit/plugins/llm/test_provider_azure.py
"""Tests for AzureLLMProvider."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import httpx
import pytest
import respx

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.audit_protocols import PluginAuditWriter
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.completion_verdict import CompletionCheck
from elspeth.contracts.contexts import LimiterProtocol
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.token_usage import TokenUsage
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.infrastructure.clients.llm import (
    AuditedLLMClient,
    ContentPolicyError,
    ContextLengthError,
    EmptyCompletionError,
    FilteredCompletionError,
    LLMClientError,
    LLMResponse,
    MalformedGenerationError,
    NetworkError,
    RateLimitError,
    ServerError,
)
from elspeth.plugins.transforms.llm.provider import (
    FinishReason,
    LLMAuditParent,
    LLMProvider,
    LLMQueryResult,
    UnrecognizedFinishReason,
)
from elspeth.plugins.transforms.llm.providers.azure import AzureLLMProvider
from tests.fixtures.call_dispatch import begin_recording


def test_replay_client_does_not_construct_azure_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = AzureLLMProvider(
        endpoint="https://test.openai.azure.com/",
        api_key="test-key",
        api_version="2024-10-21",
        deployment_name="gpt-4o",
        recorder=FakeAuditRecorder(),
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
        call_mode_session=SimpleNamespace(mode=RunMode.REPLAY),
    )
    monkeypatch.setattr(provider, "_get_underlying_client", lambda: pytest.fail("Azure SDK constructed during replay"))

    client = provider._get_llm_client(LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN))

    assert client._client is None


@pytest.mark.parametrize("source_problem", ["missing", "ambiguous"])
@pytest.mark.parametrize("preflight", [False, True])
def test_verify_source_request_refusal_precedes_azure_sdk_construction(
    source_problem: str,
    preflight: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class VerifySession:
        mode = RunMode.VERIFY

        def preflight_verify_request(self, **kwargs: Any) -> str:
            assert kwargs["call_type"] is CallType.LLM
            assert kwargs["current_operation_id"] == "op-1"
            assert kwargs["request_data"]["provider"] == "azure"
            raise AuditIntegrityError(f"Source request is {source_problem}")

    provider = AzureLLMProvider(
        endpoint="https://test.openai.azure.com/",
        api_key="test-key",
        api_version="2024-10-21",
        deployment_name="gpt-4o",
        recorder=FakeAuditRecorder(),
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
        call_mode_session=VerifySession(),
    )
    monkeypatch.setattr(provider, "_get_underlying_client", lambda: pytest.fail("Azure SDK constructed before source admission"))

    with pytest.raises(AuditIntegrityError, match=source_problem):
        if preflight:
            provider.runtime_preflight(operation_id="op-1", temperature=None, model="gpt-4o", coordination_token=_LEADER_TOKEN)
        else:
            provider.execute_query(
                [ChatMessage(role="user", content="hello")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=32,
                audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN),
            )


# Mock-only authority: these providers use FakeAuditRecorder, never a database.
_LEADER_TOKEN = CoordinationToken(run_id="run-1", worker_id="leader-1", leader_epoch=1)
_MEMBER_TOKEN = _LEADER_TOKEN.membership
_WORK_ITEM = Mock(spec=TokenWorkItem)


@dataclass
class FakeAuditRecorder:
    allocated_state_ids: list[str | None] = field(default_factory=list)
    allocated_operation_ids: list[str] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    operation_calls: list[dict[str, Any]] = field(default_factory=list)

    def allocate_call_index(self, state_id: str | None, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        self.allocated_state_ids.append(state_id)
        return len(self.allocated_state_ids) - 1

    def allocate_operation_call_index(self, operation_id: str, *, coordination_token: CoordinationToken) -> int:
        self.allocated_operation_ids.append(operation_id)
        return len(self.allocated_operation_ids) - 1

    begin_call = begin_recording

    def record_call(self, **call: Any) -> SimpleNamespace:
        self.calls.append(call)
        return SimpleNamespace(
            call_id=call.get("call_id") or f"call-{len(self.calls)}",
            request_ref=f"request-{len(self.calls)}",
            response_ref=f"response-{len(self.calls)}",
        )

    def record_operation_call(self, **call: Any) -> SimpleNamespace:
        self.operation_calls.append(call)
        return SimpleNamespace(
            call_id=call.get("call_id") or f"operation-call-{len(self.operation_calls)}",
            request_ref=f"operation-request-{len(self.operation_calls)}",
            response_ref=f"operation-response-{len(self.operation_calls)}",
        )


@pytest.mark.parametrize("preflight", [False, True])
@pytest.mark.parametrize("refused", [False, True])
def test_governance_guards_sdk_and_settles_error_once(preflight: bool, refused: bool) -> None:
    recorder = FakeAuditRecorder()
    events: list[str] = []

    def before() -> str:
        events.append("before")
        if refused:
            raise RuntimeError("quota refused")
        return "attempt-azure"

    def after(attempt_id: str, call_id: str) -> None:
        assert attempt_id == "attempt-azure"
        assert call_id == attempt_id
        assert len(recorder.operation_calls) == 1
        events.append("after")

    def create(**kwargs: Any) -> None:
        events.append("sdk")
        raise ValueError("provider failed")

    provider = AzureLLMProvider(
        endpoint="https://test.openai.azure.com",
        api_key="test-key",
        api_version="2024-02-01",
        deployment_name="test-model",
        recorder=recorder,
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
        llm_call_governance=LLMCallGovernance(before_call=before, after_call=after),
    )
    provider._underlying_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    with pytest.raises(RuntimeError if refused else LLMClientError, match="quota refused" if refused else "LLM provider request failed"):
        if preflight:
            provider.runtime_preflight(operation_id="op-1", temperature=None, model="test-model", coordination_token=_LEADER_TOKEN)
        else:
            provider.execute_query(
                [ChatMessage(role="user", content="hello")],
                model="test-model",
                temperature=0.0,
                max_tokens=32,
                audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN),
            )
    assert events == (["before"] if refused else ["before", "sdk", "after"])


def test_azure_preflight_reports_local_refusal_before_governed_dispatch() -> None:
    recorder = FakeAuditRecorder()
    limiter = Mock(spec=LimiterProtocol)
    refusal = LimiterWaitExceeded("azure", 3.5)
    limiter.acquire.side_effect = refusal
    provider = AzureLLMProvider(
        endpoint="https://test.openai.azure.com/",
        api_key="test-key",
        api_version="2024-10-21",
        deployment_name="gpt-4o",
        recorder=recorder,
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
        limiter=limiter,
        llm_call_governance=LLMCallGovernance(
            before_call=lambda: pytest.fail("unexpected admission"),
            after_call=lambda *_: pytest.fail("unexpected settlement"),
        ),
    )

    def create(**kwargs: Any) -> None:
        pytest.fail("unexpected SDK dispatch")

    provider._underlying_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    with pytest.raises(LimiterWaitExceeded) as caught:
        provider.runtime_preflight(operation_id="op-1", temperature=None, model="gpt-4o", coordination_token=_LEADER_TOKEN)
    assert caught.value is refusal
    limiter.acquire.assert_called_once()
    [call] = recorder.operation_calls
    assert call["error"].request_sent is False
    assert call["latency_ms"] is None and call["limiter_wait_ms"] is not None


@pytest.mark.parametrize(
    ("content", "finish_reason", "error_type", "error_message"),
    [
        ("   ", "stop", MalformedGenerationError, "without an explicit refusal"),
        ("partial", "content_filter", LLMClientError, "unusable finish reason"),
    ],
)
def test_runtime_preflight_rejects_unusable_completion(
    content: str, finish_reason: str, error_type: type[LLMClientError], error_message: str
) -> None:
    recorder = FakeAuditRecorder()
    provider = AzureLLMProvider(
        endpoint="https://test.openai.azure.com/",
        api_key="test-key",
        api_version="2024-10-21",
        deployment_name="test-model",
        recorder=recorder,
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
        approved_prompt_artifact_hash="a" * 64,
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=finish_reason)],
        model="test-model",
        usage=None,
        model_dump=lambda: {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}], "model": "test-model"},
    )
    provider._underlying_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: response)))

    with pytest.raises(error_type, match=error_message):
        provider.runtime_preflight(operation_id="op-1", temperature=None, model="test-model", coordination_token=_LEADER_TOKEN)

    assert len(recorder.operation_calls) == 1
    assert recorder.operation_calls[0]["approved_prompt_artifact_hash"] is None
    assert provider._llm_clients == {}


@pytest.mark.parametrize("finish_reason", ["stop", "length", "content_filter"])
@pytest.mark.parametrize("preflight", [False, True], ids=["query", "preflight"])
def test_azure_audits_returned_completion_before_row_or_preflight_classification(finish_reason: str, preflight: bool) -> None:
    recorder = FakeAuditRecorder()
    provider = AzureLLMProvider(
        endpoint="https://test.openai.azure.com/",
        api_key="test-key",
        api_version="2024-10-21",
        deployment_name="test-model",
        recorder=cast(PluginAuditWriter, recorder),
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
    )
    content = "sample answer"
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=finish_reason)],
        model="test-model",
        usage=SimpleNamespace(prompt_tokens=9, completion_tokens=3, total_tokens=12),
        model_dump=lambda: {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}], "model": "test-model"},
    )
    create = Mock(spec=lambda **kwargs: response, return_value=response)
    provider._underlying_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    def smoke() -> None:
        provider.runtime_preflight(operation_id="op-1", temperature=None, model="test-model", coordination_token=_LEADER_TOKEN)

    if preflight and finish_reason != "stop":
        with pytest.raises(LLMClientError, match="unusable finish reason") as caught:
            smoke()
        assert caught.value.retryable is False
    elif preflight:
        smoke()
    else:
        result = provider.execute_query(
            [ChatMessage(role="user", content="hello")],
            model="test-model",
            temperature=None,
            max_tokens=32,
            audit_parent=LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="token-1"),
        )
        assert result.content == content and result.finish_reason == finish_reason
    create.assert_called_once()
    [record] = recorder.operation_calls if preflight else recorder.calls
    assert record["call_type"] is CallType.LLM
    assert record["status"] is (CallStatus.SUCCESS if finish_reason == "stop" else CallStatus.ERROR)
    assert record["response_data"].content == content
    assert record["token_usage"].completion_tokens == 3
    if finish_reason != "stop":
        assert record["error"].retryable is False


def _recording_azure_provider(create_calls: list[dict[str, Any]]) -> AzureLLMProvider:
    provider = AzureLLMProvider(
        endpoint="https://test.openai.azure.com/",
        api_key="test-key",
        api_version="2024-10-21",
        deployment_name="reasoning-deployment",
        recorder=FakeAuditRecorder(),
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")],
        model="reasoning-deployment",
        usage=None,
        model_dump=lambda: {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "model": "reasoning-deployment"},
    )

    def create(**kwargs: Any) -> SimpleNamespace:
        create_calls.append(kwargs)
        return response

    provider._underlying_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return provider


def test_runtime_preflight_wire_request_is_accepted_by_reasoning_deployments() -> None:
    """Reasoning deployments reject max_tokens and any explicit temperature.

    The preflight is the first Azure call of a run, so a rejected parameter
    here fails the run before any row is processed.
    """
    create_calls: list[dict[str, Any]] = []
    provider = _recording_azure_provider(create_calls)

    provider.runtime_preflight(operation_id="op-1", temperature=None, model="reasoning-deployment", coordination_token=_LEADER_TOKEN)

    assert len(create_calls) == 1
    assert "temperature" not in create_calls[0]
    assert "max_tokens" not in create_calls[0]
    # The budget covers reasoning tokens as well as the visible reply.
    assert create_calls[0]["max_completion_tokens"] >= 1024


@pytest.mark.parametrize("deployment_name", ["reasoning-deployment", "production-chat", "gpt-4o", "o3"])
def test_execute_query_sends_max_completion_tokens_and_omits_null_temperature(deployment_name: str) -> None:
    create_calls: list[dict[str, Any]] = []
    provider = _recording_azure_provider(create_calls)

    provider.execute_query(
        [ChatMessage(role="user", content="hello")],
        model=deployment_name,
        temperature=None,
        max_tokens=100,
        audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN),
    )

    assert len(create_calls) == 1
    assert create_calls[0]["model"] == deployment_name
    assert create_calls[0]["max_completion_tokens"] == 100
    assert "max_tokens" not in create_calls[0]
    assert "temperature" not in create_calls[0]


def test_execute_query_still_sends_an_explicit_temperature() -> None:
    create_calls: list[dict[str, Any]] = []
    provider = _recording_azure_provider(create_calls)

    provider.execute_query(
        [ChatMessage(role="user", content="hello")],
        model="reasoning-deployment",
        temperature=0.0,
        max_tokens=None,
        audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN),
    )

    assert create_calls[0]["temperature"] == 0.0
    assert "max_completion_tokens" not in create_calls[0]


@dataclass
class FakeTelemetryEmit:
    events: list[Any] = field(default_factory=list)

    def __call__(self, event: Any) -> None:
        self.events.append(event)


@dataclass
class FakeUnderlyingAzureClient:
    closed: bool = False

    def close(self) -> None:
        self.closed = True


@dataclass(frozen=True)
class ChatCompletionCall:
    model: str
    messages: Sequence[ChatMessage]
    temperature: float
    max_tokens: int | None
    response_format: dict[str, Any] | None
    approved_prompt_artifact_hash: str | None
    completion_check: CompletionCheck | None


@dataclass
class FakeLLMClient:
    response: LLMResponse | None = None
    error: Exception | None = None
    calls: list[ChatCompletionCall] = field(default_factory=list)

    def chat_completion(
        self,
        model: str,
        messages: Sequence[ChatMessage],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        approved_prompt_artifact_hash: str | None = None,
        completion_check: CompletionCheck | None = None,
        timing: CallTiming | None = None,
    ) -> LLMResponse:
        self.calls.append(
            ChatCompletionCall(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=response_format,
                approved_prompt_artifact_hash=approved_prompt_artifact_hash,
                completion_check=completion_check,
            )
        )
        if self.error is not None:
            raise self.error
        if self.response is None:
            raise AssertionError("FakeLLMClient.response must be set before chat_completion()")
        return self.response


def _make_provider(
    recorder: FakeAuditRecorder | None = None,
    telemetry_emit: FakeTelemetryEmit | None = None,
) -> AzureLLMProvider:
    return AzureLLMProvider(
        endpoint="https://test.openai.azure.com/",
        api_key="test-key",
        api_version="2024-10-21",
        deployment_name="gpt-4o",
        recorder=recorder if recorder is not None else FakeAuditRecorder(),
        run_id="run-1",
        telemetry_emit=telemetry_emit if telemetry_emit is not None else FakeTelemetryEmit(),
    )


@contextmanager
def _provider_llm_client(provider: AzureLLMProvider, client: FakeLLMClient) -> Iterator[None]:
    original_get = provider._get_llm_client

    def get_llm_client(audit_parent: LLMAuditParent) -> FakeLLMClient:
        _ = audit_parent
        return client

    provider._get_llm_client = get_llm_client  # type: ignore[method-assign]
    try:
        yield
    finally:
        provider._get_llm_client = original_get  # type: ignore[method-assign]


@pytest.fixture()
def audit_recorder() -> FakeAuditRecorder:
    return FakeAuditRecorder()


@pytest.fixture()
def telemetry_emit() -> FakeTelemetryEmit:
    return FakeTelemetryEmit()


@pytest.fixture()
def provider(audit_recorder: FakeAuditRecorder, telemetry_emit: FakeTelemetryEmit) -> AzureLLMProvider:
    return _make_provider(audit_recorder, telemetry_emit)


def _make_llm_response(
    content: str = "Hello",
    model: str = "gpt-4o",
    finish_reason: str | None = "stop",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
) -> LLMResponse:
    """Build a mock LLMResponse."""
    raw = {
        "choices": [
            {
                "message": {"content": content},
                "finish_reason": finish_reason,
            }
        ],
    }
    return LLMResponse(
        content=content,
        model=model,
        usage=TokenUsage.known(prompt_tokens, completion_tokens),
        latency_ms=50.0,
        raw_response=raw,
    )


class TestExecuteQuery:
    """Tests for execute_query method."""

    @respx.mock
    def test_native_sdk_unrepresentable_token_count_keeps_the_rejection_receipt(self) -> None:
        from tests.fixtures.landscape import make_recorder_with_run

        setup = make_recorder_with_run()
        with closing(setup.db):
            op = setup.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
            provider = AzureLLMProvider(
                endpoint="https://test.openai.azure.com/",
                api_key="test-key",
                api_version="2024-10-21",
                deployment_name="gpt-4o",
                recorder=setup.factory.plugin_audit_writer(),
                run_id=setup.run_id,
                telemetry_emit=FakeTelemetryEmit(),
            )
            route = respx.post(
                "https://test.openai.azure.com/openai/deployments/gpt-4o/chat/completions", params={"api-version": "2024-10-21"}
            ).respond(
                200,
                json={
                    "id": "token-usage",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gpt-4o",
                    "choices": [],
                    "usage": {"prompt_tokens": 2**63, "completion_tokens": 1, "total_tokens": 2**63 + 1, "cost": 0.125},
                },
            )
            with closing(provider), pytest.raises(MalformedGenerationError) as caught:
                provider.execute_query(
                    [ChatMessage(role="user", content="hello")],
                    model="gpt-4o",
                    temperature=None,
                    max_tokens=32,
                    audit_parent=LLMAuditParent.for_operation(operation_id=op.operation_id, coordination_token=setup.coordination_token),
                )
            assert route.call_count == 1
            [call] = setup.execution.get_operation_calls(op.operation_id)
            assert call.status is CallStatus.ERROR and call.call_id == caught.value.call_id
            assert caught.value.retryable and caught.value.reason == "malformed_response"
            assert (call.prompt_tokens, call.completion_tokens) == (None, 1)
            assert call.error_json is not None and json.loads(call.error_json)["provider_cost"] == 0.125

    @pytest.mark.parametrize("preflight", [False, True], ids=["query", "preflight"])
    @respx.mock
    def test_native_sdk_invalid_json_preserves_one_retryable_receipt(self, preflight: bool) -> None:
        recorder = FakeAuditRecorder()
        provider = _make_provider(recorder)
        timing = CallTiming()
        route = respx.post(
            "https://test.openai.azure.com/openai/deployments/gpt-4o/chat/completions", params={"api-version": "2024-10-21"}
        ).respond(200, headers={"content-type": "application/json"}, content=b"{")
        try:
            with pytest.raises(MalformedGenerationError) as caught:
                if preflight:
                    provider.runtime_preflight(operation_id="op-1", temperature=None, model="gpt-4o", coordination_token=_LEADER_TOKEN)
                else:
                    provider.execute_query(
                        [ChatMessage(role="user", content="hello")],
                        model="gpt-4o",
                        temperature=None,
                        max_tokens=32,
                        audit_parent=LLMAuditParent.for_row(
                            member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="tok-1"
                        ),
                        timing=timing,
                    )
            assert route.call_count == 1
            [record] = recorder.operation_calls if preflight else recorder.calls
            assert record["status"] is CallStatus.ERROR
            assert caught.value.reason == "malformed_response" and record["error"].retryable
            assert caught.value.call_id == ("operation-call-1" if preflight else "call-1")
            if not preflight:
                assert timing.latency_ms == record["latency_ms"] and timing.latency_ms is not None
                assert timing.limiter_wait_ms is record["limiter_wait_ms"] is None
        finally:
            provider.close()

    @respx.mock
    def test_nullable_number_and_enum_schema_survive_the_native_sdk_wire(self, provider: AzureLLMProvider) -> None:
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "NullableAnswer",
                "schema": {
                    "type": "object",
                    "properties": {
                        "score": {"type": ["number", "null"]},
                        "label": {"type": ["string", "null"], "enum": ["green", "blue", None]},
                    },
                    "required": ["score", "label"],
                },
            },
        }
        expected = json.dumps(response_format, sort_keys=True)
        route = respx.post(
            "https://test.openai.azure.com/openai/deployments/gpt-4o/chat/completions",
            params={"api-version": "2024-10-21"},
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "nullable-response",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gpt-4o",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": '{"score":null,"label":null}'},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                },
            )
        )
        try:
            provider.execute_query(
                [ChatMessage(role="user", content="Assess the colour.")],
                model="gpt-4o",
                temperature=None,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN),
                response_format=response_format,
            )

            assert len(route.calls) == 1
            sent = json.loads(route.calls[0].request.content)
            assert json.dumps(sent["response_format"], sort_keys=True) == expected
        finally:
            provider.close()

    def test_returns_llm_query_result(self, provider: AzureLLMProvider) -> None:
        client = FakeLLMClient(response=_make_llm_response())

        with _provider_llm_client(provider, client):
            result = provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

        assert isinstance(result, LLMQueryResult)
        assert result.content == "Hello"
        assert result.model == "gpt-4o"
        assert result.usage.is_known
        assert result.usage.prompt_tokens == 10
        assert result.usage.completion_tokens == 5

    def test_maps_finish_reason(self, provider: AzureLLMProvider) -> None:
        client = FakeLLMClient(response=_make_llm_response(finish_reason="stop"))

        with _provider_llm_client(provider, client):
            result = provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

        assert result.finish_reason is FinishReason.STOP

    def test_unknown_finish_reason_returns_unrecognized(self, provider: AzureLLMProvider) -> None:
        client = FakeLLMClient(response=_make_llm_response(finish_reason="end_turn"))

        with _provider_llm_client(provider, client):
            result = provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

        assert isinstance(result.finish_reason, UnrecognizedFinishReason)
        assert result.finish_reason.raw == "end_turn"

    def test_propagates_rate_limit_error(self, provider: AzureLLMProvider) -> None:
        client = FakeLLMClient(error=RateLimitError("429 rate limited"))

        with _provider_llm_client(provider, client), pytest.raises(RateLimitError, match="429 rate limited"):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    def test_propagates_content_policy_error(self, provider: AzureLLMProvider) -> None:
        client = FakeLLMClient(error=ContentPolicyError("content_policy_violation"))

        with _provider_llm_client(provider, client), pytest.raises(ContentPolicyError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    def test_propagates_server_error(self, provider: AzureLLMProvider) -> None:
        client = FakeLLMClient(error=ServerError("503 overloaded"))

        with _provider_llm_client(provider, client), pytest.raises(ServerError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    def test_propagates_network_error(self, provider: AzureLLMProvider) -> None:
        client = FakeLLMClient(error=NetworkError("connection refused"))

        with _provider_llm_client(provider, client), pytest.raises(NetworkError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    def test_propagates_llm_client_error(self, provider: AzureLLMProvider) -> None:
        client = FakeLLMClient(error=LLMClientError("bad request", retryable=False))

        with _provider_llm_client(provider, client), pytest.raises(LLMClientError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    def test_propagates_context_length_error(self, provider: AzureLLMProvider) -> None:
        client = FakeLLMClient(error=ContextLengthError("context_length_exceeded"))

        with _provider_llm_client(provider, client), pytest.raises(ContextLengthError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    def test_execute_query_timeout_propagates_as_network_error(self, provider: AzureLLMProvider) -> None:
        """Timeout errors from AuditedLLMClient propagate as NetworkError (retryable)."""
        client = FakeLLMClient(error=NetworkError("Request timed out"))

        with _provider_llm_client(provider, client), pytest.raises(NetworkError, match="timed out"):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    def test_no_raw_response_still_works(self, provider: AzureLLMProvider) -> None:
        """finish_reason gracefully handles missing raw_response."""
        resp = LLMResponse(
            content="hi",
            model="gpt-4o",
            usage=TokenUsage.unknown(),
            raw_response=None,
        )
        client = FakeLLMClient(response=resp)

        with _provider_llm_client(provider, client):
            result = provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=None,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

        assert result.finish_reason is None
        assert result.content == "hi"

    def test_empty_choices_returns_none_finish_reason(self, provider: AzureLLMProvider) -> None:
        """Empty choices list yields finish_reason=None without crashing."""
        resp = LLMResponse(
            content="hi",
            model="gpt-4o",
            usage=TokenUsage.unknown(),
            raw_response={"choices": []},
        )
        client = FakeLLMClient(response=resp)

        with _provider_llm_client(provider, client):
            result = provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=None,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

        assert result.finish_reason is None
        assert result.content == "hi"

    @pytest.mark.parametrize(
        ("content", "finish_reason", "error_type", "category", "diagnostic"),
        [
            ("", "content_filter", FilteredCompletionError, "content_policy", "filtered"),
            ("   ", "stop", MalformedGenerationError, "response_processing", "without an explicit refusal"),
            ("", "length", EmptyCompletionError, "client", "output token budget"),
            ("", "tool_calls", MalformedGenerationError, "response_processing", "tool_calls"),
        ],
    )
    def test_empty_content_is_recorded_and_raised_with_its_classification(
        self,
        audit_recorder: FakeAuditRecorder,
        provider: AzureLLMProvider,
        content: str,
        finish_reason: str,
        error_type: type[LLMClientError],
        category: str,
        diagnostic: str,
    ) -> None:
        """An empty completion fails with the classification its call row records (#123).

        AuditedLLMClient owns the classification; the provider never sees
        blank content, so this drives the real client through a fake SDK.
        """
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=finish_reason)],
            model="gpt-4o",
            usage=None,
            model_dump=lambda: {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}], "model": "gpt-4o"},
        )
        provider._underlying_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: response)))

        with pytest.raises(error_type, match=diagnostic) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN),
            )
        assert type(exc_info.value) is error_type
        assert exc_info.value.retryable is (error_type is MalformedGenerationError)
        assert len(audit_recorder.operation_calls) == 1
        recorded = audit_recorder.operation_calls[0]
        assert recorded["status"] is CallStatus.ERROR
        assert recorded["error"].category == category
        assert recorded["error"].type == error_type.__name__

    def test_operation_parent_constructs_audited_client_and_records_operation_call(
        self,
        provider: AzureLLMProvider,
        audit_recorder: FakeAuditRecorder,
    ) -> None:
        def fail_create(**kwargs: Any) -> None:
            del kwargs
            raise RuntimeError("provider failure")

        provider._underlying_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=fail_create)),
        )

        with pytest.raises(LLMClientError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_operation(coordination_token=_LEADER_TOKEN, operation_id="operation-1"),
            )

        assert audit_recorder.calls == []
        assert audit_recorder.allocated_state_ids == []
        assert audit_recorder.allocated_operation_ids == ["operation-1"]
        assert [call["operation_id"] for call in audit_recorder.operation_calls] == ["operation-1"]
        assert provider._llm_clients == {}


class TestClientCaching:
    """Tests for client creation and caching."""

    def test_failed_call_preserves_approved_prompt_artifact(self) -> None:
        recorder = FakeAuditRecorder()
        provider = AzureLLMProvider(
            endpoint="https://test.openai.azure.com/",
            api_key="test-key",
            api_version="2024-10-21",
            deployment_name="gpt-4o",
            recorder=recorder,
            run_id="run-1",
            telemetry_emit=FakeTelemetryEmit(),
            approved_prompt_artifact_hash="a" * 64,
        )

        def fail_create(**kwargs: Any) -> None:
            raise RuntimeError("provider failure")

        provider._underlying_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fail_create)))
        with pytest.raises(LLMClientError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="token-1"
                ),
            )
        assert len(recorder.calls) == 1
        assert recorder.calls[0]["approved_prompt_artifact_hash"] == "a" * 64

    def test_client_cached_per_state_id(
        self,
        audit_recorder: FakeAuditRecorder,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        provider = _make_provider(audit_recorder, telemetry_emit)
        provider._underlying_client = FakeUnderlyingAzureClient()

        client1 = provider._get_llm_client(
            LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-a", token_id="tok-1")
        )
        client2 = provider._get_llm_client(
            LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-a", token_id="tok-1")
        )
        client3 = provider._get_llm_client(
            LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-b", token_id="tok-2")
        )

        assert client1 is client2  # Same state_id → same client
        assert client1 is not client3  # Different state_id → different client

    def test_concurrent_client_creation_same_state_id(
        self,
        audit_recorder: FakeAuditRecorder,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        """50 threads racing to create a client for the same state_id.
        Verify exactly one client instance created.
        """
        provider = _make_provider(audit_recorder, telemetry_emit)
        provider._underlying_client = FakeUnderlyingAzureClient()

        clients: list[AuditedLLMClient] = []
        collect_lock = threading.Lock()
        barrier = threading.Barrier(50)

        def create_client() -> None:
            barrier.wait()
            c = provider._get_llm_client(
                LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-race", token_id="tok-1")
            )
            with collect_lock:
                clients.append(c)

        threads = [threading.Thread(target=create_client) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # All 50 threads should have gotten the same client instance
        assert len(clients) == 50
        assert all(c is clients[0] for c in clients)

    def test_close_clears_clients(
        self,
        audit_recorder: FakeAuditRecorder,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        provider = _make_provider(audit_recorder, telemetry_emit)
        underlying_client = FakeUnderlyingAzureClient()
        provider._underlying_client = underlying_client

        provider._get_llm_client(
            LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="tok-1")
        )

        assert len(provider._llm_clients) == 1
        provider.close()
        assert len(provider._llm_clients) == 0
        assert provider._underlying_client is None
        assert underlying_client.closed


class TestProtocolCompliance:
    """Verify AzureLLMProvider satisfies LLMProvider protocol."""

    def test_satisfies_llm_provider_protocol(self) -> None:
        # LLMProvider is runtime_checkable
        provider = _make_provider()
        assert isinstance(provider, LLMProvider)
