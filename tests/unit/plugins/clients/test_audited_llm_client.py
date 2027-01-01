# tests/plugins/clients/test_audited_llm_client.py
"""Tests for AuditedLLMClient."""

import base64
import json
import time
from collections.abc import Mapping
from contextlib import closing, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
import litellm
import pytest
import respx
from litellm.types.utils import ModelResponse

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.call_data import LLMCallError
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.call_mode import CallModeSession, ReplayCallEvidence
from elspeth.contracts.chat_parts import ChatMessage, ImagePart
from elspeth.contracts.completion_verdict import CompletionCheck
from elspeth.contracts.contexts import LimiterProtocol
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.enums import RunMode, RunStatus
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, LimiterWaitInterrupted
from elspeth.contracts.events import ExternalCallCompleted
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.token_usage import TokenUsage
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.infrastructure.clients.llm import (
    AuditedLLMClient,
    ContentPolicyError,
    ContextLengthError,
    LLMClientError,
    LLMResponse,
    MalformedGenerationError,
    NetworkError,
    ProviderConversionError,
    RateLimitError,
    ServerError,
    completion_declares_error,
    public_llm_error_category,
)
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sources.llm.config import AzureOpenAILLMSourceConfig, BedrockLLMSourceConfig
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.plugins.transforms.llm.providers.azure import AzureLLMProvider, AzureOpenAIConfig
from elspeth.plugins.transforms.llm.providers.bedrock import BedrockConfig, BedrockCredentials, BedrockLLMProvider
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.mock_audit import mock_audit_authority, mock_item_audit_authority
from tests.fixtures.provider_runs import make_comparison_run, make_provider_run

_DEFAULT_USAGE = object()


@pytest.mark.parametrize(
    ("error", "category", "retryable"),
    [
        (RateLimitError("limit"), "rate_limit", True),
        (NetworkError("network"), "network", True),
        (ServerError("server"), "server", True),
        (ContentPolicyError("policy"), "content_policy", False),
        (ContextLengthError("context"), "context_length", False),
        (LLMClientError("client"), "client", False),
    ],
)
def test_public_llm_error_category_tracks_owned_retry_semantics(error: LLMClientError, category: str, retryable: bool) -> None:
    assert public_llm_error_category(error) == category
    assert error.retryable is retryable


@pytest.mark.parametrize(("latency", "wait"), [(12.5, None), (None, None), (0.0, 0.0), (12.5, 437.5)])
def test_replay_llm_call_returns_recorded_typed_response_without_sdk_dispatch(latency: float | None, wait: float | None) -> None:
    """Replay must intercept the SDK, preserve response fields, and audit lineage."""

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            assert kwargs["call_type"] is CallType.LLM
            assert kwargs["request_data"]["model"] == "gpt-4"
            assert "timing" not in kwargs["request_data"]
            return ReplayCallEvidence(
                source_call_id="source-call-1",
                status=CallStatus.SUCCESS,
                response_data={
                    "content": "recorded answer",
                    "model": "recorded-model",
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    "raw_response": {"choices": [{"message": {"content": "recorded answer"}, "finish_reason": "stop"}]},
                    "pricing_model": "gpt-4",
                    "provider_cost": None,
                    "provider_cost_source": "not_available",
                },
                error_data=None,
                latency_ms=latency,
                limiter_wait_ms=wait,
            )

    class ReplayLimiter:
        def acquire(self) -> None:
            raise AssertionError("Replay must not acquire")

    sdk = FakeOpenAIClient(exception=AssertionError("SDK must not be called in replay"))
    execution = FakeExecutionRepository()
    emitted: list[ExternalCallCompleted] = []
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_replay",
        telemetry_emit=emitted.append,
        underlying_client=sdk,
        limiter=ReplayLimiter(),
        call_mode_session=ReplaySession(),
        provider_header_check=lambda: pytest.fail("replay consulted current credentials"),
    )

    timing = CallTiming()
    response = client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")], timing=timing)

    assert sdk.create_calls == []
    assert response.content == "recorded answer"
    assert response.model == "recorded-model"
    assert response.usage == TokenUsage.known(10, 5)
    assert response.latency_ms == latency
    assert (timing.latency_ms, timing.limiter_wait_ms) == (latency, wait)
    assert execution.last_record_call_kwargs["latency_ms"] == latency
    assert execution.last_record_call_kwargs["limiter_wait_ms"] == wait
    assert response.raw_response is not None
    assert response.raw_response["choices"][0]["finish_reason"] == "stop"
    assert execution.last_record_call_kwargs["source_call_id"] == "source-call-1"
    assert execution.last_record_call_kwargs["status"] is CallStatus.SUCCESS
    assert len(emitted) == 1
    assert emitted[0].status is CallStatus.SUCCESS
    assert (emitted[0].latency_ms, emitted[0].limiter_wait_ms) == (latency, wait)


@pytest.mark.parametrize(
    ("failure", "error_type"),
    [
        (ConnectionError("connection refused"), NetworkError),
        (json.JSONDecodeError("bad JSON", "{", 1), MalformedGenerationError),
        (ProviderConversionError(None, usage=TokenUsage.known(2, 1)), MalformedGenerationError),
    ],
)
def test_sdk_retry_times_each_dispatch_and_acquire_once(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, error_type: type[LLMClientError]
) -> None:
    """A failed attempt and the retried request each own one pair of measurements."""
    now = 0.0
    monkeypatch.setattr(time, "perf_counter", lambda: now)
    waits = iter([2.0, 0.0])
    settlements: list[tuple[str, str]] = []
    sent: list[dict[str, Any]] = []
    execution = FakeExecutionRepository()
    emitted: list[ExternalCallCompleted] = []

    def acquire() -> None:
        nonlocal now
        now += next(waits)

    def admit() -> str:
        nonlocal now
        now += 1
        return f"attempt-{len(sent) + 1}"

    def create(**kwargs: Any) -> ProviderResponse:
        nonlocal now
        sent.append(kwargs)
        now += len(sent) * 0.125
        if len(sent) == 1:
            raise failure
        return provider_response()

    def check(content: str) -> None:
        nonlocal now
        now += 10

    sdk = FakeOpenAIClient()
    monkeypatch.setattr(sdk.chat.completions, "create", create)
    limiter = Mock(spec=LimiterProtocol)
    limiter.acquire.side_effect = acquire
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state",
        run_id="run",
        telemetry_emit=emitted.append,
        underlying_client=sdk,
        limiter=limiter,
        llm_call_governance=LLMCallGovernance(admit, lambda attempt, call_id: settlements.append((attempt, call_id))),
    )
    first, second = CallTiming(), CallTiming()
    messages = [ChatMessage(role="user", content="Hello")]
    with pytest.raises(error_type) as raised:
        client.chat_completion(model="gpt-4", messages=messages, timing=first, completion_check=check)
    response = client.chat_completion(model="gpt-4", messages=messages, timing=second, completion_check=check)

    assert raised.value.call_id == "attempt-1"
    assert response.call_id == "attempt-2"
    assert response.latency_ms == 250.0
    assert settlements == [("attempt-1", "attempt-1"), ("attempt-2", "attempt-2")]
    assert limiter.acquire.call_count == len(sent) == 2
    assert all("timing" not in kwargs for kwargs in sent)
    assert all("timing" not in call["request_data"].to_dict() for call in execution.recorded_calls)
    assert [call["status"] for call in execution.recorded_calls] == [CallStatus.ERROR, CallStatus.SUCCESS]
    assert [event.status for event in emitted] == [CallStatus.ERROR, CallStatus.SUCCESS]
    expected = [(125.0, 2000.0), (250.0, 0.0)]
    assert [(t.latency_ms, t.limiter_wait_ms) for t in (first, second)] == expected
    assert [(call["latency_ms"], call["limiter_wait_ms"]) for call in execution.recorded_calls] == expected
    assert [(event.latency_ms, event.limiter_wait_ms) for event in emitted] == expected


def test_sdk_shutdown_preserves_interruption_without_recording_a_refusal() -> None:
    limiter = Mock(spec=LimiterProtocol)
    interruption = InterruptedError("shutdown requested during rate-limit acquisition")
    limiter.acquire.side_effect = interruption
    execution = FakeExecutionRepository()
    sdk = FakeOpenAIClient(response=provider_response())
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state",
        run_id="run",
        telemetry_emit=lambda _: pytest.fail("shutdown emitted a completed call"),
        underlying_client=sdk,
        limiter=limiter,
    )
    timing = CallTiming()
    with pytest.raises(LimiterWaitInterrupted) as interrupted:
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")], timing=timing)
    assert interrupted.value.__cause__ is interruption
    assert timing.latency_ms is None and timing.limiter_wait_ms is not None
    assert execution.recorded_calls == [] and sdk.create_calls == []


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_sdk_limiter_refusal_is_audited_and_reproduced_without_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: RunMode
) -> None:
    """A refusal keeps its wait outside verification hashes and never settles quota."""
    source = make_provider_run(tmp_path / "payloads")
    now = 0.0
    monkeypatch.setattr(time, "perf_counter", lambda: now)
    emitted: list[ExternalCallCompleted] = []
    sdk = FakeOpenAIClient(response=provider_response())
    messages = [ChatMessage(role="user", content="Hello")]
    limiter = Mock(spec=LimiterProtocol)
    governance = LLMCallGovernance(
        before_call=lambda: pytest.fail("admission without dispatch"),
        after_call=lambda *_: pytest.fail("unadmitted settlement"),
        outcome_timestamp=lambda _: pytest.fail("unadmitted timestamp"),
    )

    def refuse() -> None:
        nonlocal now
        now += 1.25 * limiter.acquire.call_count
        raise LimiterWaitExceeded("azure", 1.0)

    limiter.acquire.side_effect = refuse
    with closing(source.db):
        source_op = source.execution.begin_operation(
            source.source_node_id, "runtime_preflight", coordination_token=source.coordination_token
        )
        live = AuditedLLMClient(
            execution=source.execution,
            state_id=None,
            operation_id=source_op.operation_id,
            run_id=source.run_id,
            coordination_token=source.coordination_token,
            telemetry_emit=emitted.append,
            underlying_client=sdk,
            limiter=limiter,
            llm_call_governance=governance,
        )
        with pytest.raises(LimiterWaitExceeded) as raised:
            live.chat_completion(model="gpt-4", messages=messages, approved_prompt_artifact_hash="a" * 64)
        [call] = source.execution.get_operation_calls(source_op.operation_id)
        assert call.status is CallStatus.ERROR
        assert call.response_ref is None and call.prompt_tokens is None and call.completion_tokens is None
        assert call.approved_prompt_artifact_hash == "a" * 64
        assert (call.latency_ms, call.limiter_wait_ms) == (None, 1250.0)
        assert call.error_json is not None
        error = json.loads(call.error_json)
        assert error == LLMCallError.from_limiter_refusal(raised.value).to_dict()
        assert error["request_sent"] is False and error["retryable"] is False
        assert error["wait_budget_seconds"] == 1.0
        assert "limiter_wait_ms" not in error

        source.execution.complete_operation(
            source_op.operation_id, "completed", coordination_token=source.coordination_token, duration_ms=1250.0
        )
        source.run_lifecycle.finalize_run(RunStatus.COMPLETED, coordination_token=source.coordination_token)
        source.factory.run_coordination.release_seat(token=source.coordination_token)
        current = make_comparison_run(source, mode)
        token = current.coordination_token
        execution = current.execution
        op = execution.begin_operation(current.source_node_id, "runtime_preflight", coordination_token=token)
        session = AuditedCallModeSession(
            current.factory,
            current_run_id=current.run_id,
            source_run_id=source.run_id,
            mode=mode,
            coordination_token=token,
        )
        client = AuditedLLMClient(
            execution=execution,
            state_id=None,
            operation_id=op.operation_id,
            run_id=current.run_id,
            coordination_token=token,
            telemetry_emit=emitted.append,
            underlying_client=sdk,
            limiter=limiter,
            llm_call_governance=governance,
            call_mode_session=session,
        )
        timing = CallTiming()
        with pytest.raises(LimiterWaitExceeded) as reproduced:
            client.chat_completion(model="gpt-4", messages=messages, timing=timing, approved_prompt_artifact_hash="a" * 64)
        assert reproduced.value.to_audit_dict() == raised.value.to_audit_dict()
        assert sdk.create_calls == []
        [record] = execution.get_operation_calls(op.operation_id)
        assert record.status is CallStatus.ERROR and record.response_ref is None
        assert record.request_hash == call.request_hash and record.error_json == call.error_json
        wait = 1250.0 if mode is RunMode.REPLAY else 2500.0
        assert (timing.latency_ms, timing.limiter_wait_ms) == (None, wait)
        assert (record.latency_ms, record.limiter_wait_ms) == (None, wait)
        if mode is RunMode.REPLAY:
            limiter.acquire.assert_called_once()
            assert record.source_call_id == call.call_id
        else:
            assert limiter.acquire.call_count == 2
            [decision] = execution.get_verification_decisions_for_run(current.run_id)
            assert decision.is_match is True
            assert (decision.source_call_id, decision.current_call_id) == (call.call_id, record.call_id)
        session.assert_complete()
    assert [event.limiter_wait_ms for event in emitted] == [1250.0, wait]
    for event in emitted:
        assert event.status is CallStatus.ERROR and event.latency_ms is None
        assert event.response_payload is None and event.token_usage is None


@pytest.mark.parametrize("change", ["response", "usage", "latency", "wait", "http", "retryable", "extra"])
def test_replay_sdk_refuses_contradictory_no_send_before_copy(change: str) -> None:
    execution = FakeExecutionRepository()
    refusal = LimiterWaitExceeded("azure", 1.0)
    error = LLMCallError.from_limiter_refusal(refusal).to_dict()
    if change == "http":
        error = dict(refusal.to_audit_dict())
    if change == "retryable":
        error["retryable"] = True
    if change == "extra":
        error["limiter_wait_ms"] = 0.0

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence(
                source_call_id="source-call",
                status=CallStatus.ERROR,
                response_data={} if change == "response" else None,
                error_data=error,
                latency_ms=0.0 if change == "latency" else None,
                limiter_wait_ms=None if change == "wait" else 0.0,
                token_usage=TokenUsage.known(0, 0) if change == "usage" else TokenUsage.unknown(),
            )

    replay = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state",
        run_id="run",
        telemetry_emit=lambda _: pytest.fail("corrupt evidence reached telemetry"),
        underlying_client=None,
        call_mode_session=ReplaySession(),
    )
    with pytest.raises(AuditIntegrityError):
        replay.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])
    assert execution.recorded_calls == []


def test_verify_llm_call_submits_audited_response_for_persisted_comparison() -> None:
    """Verify consumes the exact audited semantic response after live dispatch."""

    class VerifySession:
        mode = RunMode.VERIFY

        def __init__(self) -> None:
            self.admissions: list[dict[str, Any]] = []
            self.comparisons: list[dict[str, Any]] = []

        def admit_verify_call(self, **kwargs: Any) -> str:
            self.admissions.append(kwargs)
            assert sdk.create_calls == []
            return "source-call-1"

        def verify_call(self, **kwargs: Any) -> SimpleNamespace:
            self.comparisons.append(kwargs)
            return SimpleNamespace(is_match=False)

    session = VerifySession()
    execution = FakeExecutionRepository()
    sdk = FakeOpenAIClient(response=provider_response())
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_verify",
        telemetry_emit=lambda event: None,
        underlying_client=sdk,
        call_mode_session=session,
    )

    client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])

    assert len(sdk.create_calls) == 1
    assert len(session.admissions) == 1
    assert session.admissions[0]["request_data"] == execution.last_record_call_kwargs["request_data"].to_dict()
    assert len(session.comparisons) == 1
    comparison = session.comparisons[0]
    assert comparison["call_type"] is CallType.LLM
    assert comparison["current_call_id"] == "call-1"
    assert comparison["live_status"] is CallStatus.SUCCESS
    assert comparison["live_response_data"] == execution.last_record_call_kwargs["response_data"].to_dict()


@pytest.mark.parametrize("source_problem", ["missing", "ambiguous"])
def test_verify_llm_refuses_unmatched_source_request_before_sdk(source_problem: str) -> None:
    class VerifySession:
        mode = RunMode.VERIFY

        def admit_verify_call(self, **kwargs: Any) -> str:
            assert kwargs["call_type"] is CallType.LLM
            assert kwargs["request_data"]["model"] == "gpt-4"
            raise AuditIntegrityError(f"Source request is {source_problem}")

    sdk = FakeOpenAIClient(response=provider_response())
    execution = FakeExecutionRepository()
    limiter = Mock(spec=LimiterProtocol)
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_verify",
        telemetry_emit=lambda event: None,
        underlying_client=sdk,
        call_mode_session=VerifySession(),
        limiter=limiter,
    )

    with pytest.raises(AuditIntegrityError, match=source_problem):
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])

    limiter.acquire.assert_not_called()
    assert sdk.create_calls == []
    assert execution.recorded_calls == []


@pytest.mark.parametrize(
    ("category", "retryable", "error_class"),
    [
        ("rate_limit", True, RateLimitError),
        ("network", True, NetworkError),
    ],
)
def test_replay_llm_error_preserves_classification(category: str, retryable: bool, error_class: type[LLMClientError]) -> None:
    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence(
                source_call_id="source-error-call",
                status=CallStatus.ERROR,
                response_data=None,
                error_data={
                    "type": "ProviderError",
                    "message": "LLM provider request failed",
                    "retryable": retryable,
                    "pricing_model": "gpt-4",
                    "provider_cost": None,
                    "provider_cost_source": "not_available",
                    "category": category,
                },
                latency_ms=7.0,
            )

    sdk = FakeOpenAIClient(exception=AssertionError("SDK must not be called in replay"))
    execution = FakeExecutionRepository()
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_replay_error",
        telemetry_emit=lambda event: None,
        underlying_client=sdk,
        call_mode_session=ReplaySession(),
    )

    with pytest.raises(error_class, match="LLM provider request failed"):
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])

    assert sdk.create_calls == []
    assert execution.last_record_call_kwargs["source_call_id"] == "source-error-call"
    assert execution.last_record_call_kwargs["error"].to_dict()["category"] == category


def test_replay_llm_legacy_error_without_category_fails_before_sdk() -> None:
    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence(
                source_call_id="legacy-error-call",
                status=CallStatus.ERROR,
                response_data=None,
                error_data={
                    "type": "ProviderError",
                    "message": "LLM provider request failed",
                    "retryable": True,
                    "pricing_model": "gpt-4",
                    "provider_cost": None,
                    "provider_cost_source": "not_available",
                },
                latency_ms=7.0,
            )

    sdk = FakeOpenAIClient(exception=AssertionError("SDK must not be called in replay"))
    execution = FakeExecutionRepository()
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_replay_legacy_error",
        telemetry_emit=lambda event: None,
        underlying_client=sdk,
        call_mode_session=ReplaySession(),
    )

    with pytest.raises(ValueError, match="classification"):
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])

    assert sdk.create_calls == []
    assert execution.recorded_calls == []


@pytest.mark.parametrize("exc", [ConnectionError("connection refused"), json.JSONDecodeError("bad JSON", "{", 1)])
@pytest.mark.parametrize("change", ["tokens", "cost"])
def test_replay_refuses_usage_on_failure_before_observation(exc: Exception, change: str) -> None:
    execution = FakeExecutionRepository()
    messages = [ChatMessage(role="user", content="Hello")]
    live = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state-live",
        run_id="run-live",
        telemetry_emit=lambda _: None,
        underlying_client=FakeOpenAIClient(exception=exc),
    )
    with pytest.raises(LLMClientError):
        live.chat_completion(model="gpt-4", messages=messages)
    [source] = execution.recorded_calls
    assert source["response_data"] is None
    error = source["error"].to_dict()
    usage = TokenUsage(prompt_tokens=0) if change == "tokens" else TokenUsage.unknown()
    if change == "cost":
        error.update(provider_cost=0.0, provider_cost_source="response_usage.cost")

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source", CallStatus.ERROR, None, error, 1.0, token_usage=usage)

    replay = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state-replay",
        run_id="run-replay",
        telemetry_emit=lambda _: pytest.fail("contradictory evidence reached telemetry"),
        underlying_client=None,
        call_mode_session=ReplaySession(),
    )
    with pytest.raises(AuditIntegrityError, match="usage"):
        replay.chat_completion(model="gpt-4", messages=messages)
    assert execution.recorded_calls == [source]


@pytest.mark.parametrize(
    ("provider_error", "category", "error_class"),
    [
        (RuntimeError("HTTP 429"), "rate_limit", RateLimitError),
        (OSError("connection refused"), "network", NetworkError),
    ],
)
def test_live_llm_error_persists_public_classification(provider_error: Exception, category: str, error_class: type[LLMClientError]) -> None:
    execution = FakeExecutionRepository()
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_live_error",
        telemetry_emit=lambda event: None,
        underlying_client=FakeOpenAIClient(exception=provider_error),
    )

    with pytest.raises(error_class):
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])

    assert execution.last_record_call_kwargs["error"].to_dict()["category"] == category


@pytest.mark.parametrize("field", ["headers", "extra_headers", None], ids=["headers", "extra_headers", "environment"])
@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_header_refusal_records_one_client_error(field: str | None, mode: RunMode, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = uuid4().hex
    execution = FakeExecutionRepository()
    sdk = FakeOpenAIClient()
    events: list[ExternalCallCompleted] = []
    limiter = Mock(spec=LimiterProtocol)
    provider_checks = 0

    def provider_check() -> None:
        nonlocal provider_checks
        provider_checks += 1
        raise InvalidHTTPHeaderValue()

    clock = iter([0.0, 1.0, 2.0, 4.0])
    monkeypatch.setattr(time, "perf_counter", lambda: next(clock))
    governance = Mock(spec=LLMCallGovernance)
    timing = CallTiming(latency_ms=100.0, limiter_wait_ms=20.0)
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_header",
        telemetry_emit=events.append,
        underlying_client=sdk,
        limiter=limiter,
        llm_call_governance=governance,
        provider_header_check=provider_check,
    )
    messages = [ChatMessage(role="user", content="Hello")]
    options = {field: {"X-Test": marker + "é"}} if field else {}
    with pytest.raises(LLMClientError, match="Outbound HTTP header value rejected") as caught:
        client.chat_completion(model="gpt-4", messages=messages, timing=timing, **options)
    assert not caught.value.retryable and caught.value.__context__ is None
    assert caught.value.call_id == "call-1"
    wait = 1000.0 if field is None else None
    assert timing == CallTiming(limiter_wait_ms=wait)
    assert not sdk.create_calls
    (call,) = execution.recorded_calls
    assert call["call_index"] == 0 and call["status"] is CallStatus.ERROR
    assert call["latency_ms"] is call["response_data"] is None
    assert call["limiter_wait_ms"] == wait
    assert call["token_usage"] == TokenUsage.unknown()
    error = call["error"].to_dict()
    assert error["category"] == "client" and error["retryable"] is False
    assert error["type"] == "InvalidHTTPHeaderValue" and error["message"] == str(caught.value)
    assert error["request_sent"] is False and error["provider_cost"] is None
    assert len(events) == 1
    assert marker not in repr((call["request_data"].to_dict(), error, events, caught.value))
    session = Mock(spec=CallModeSession)
    session.mode = mode
    session.replay_call.return_value = ReplayCallEvidence("call-1", CallStatus.ERROR, None, error, None, limiter_wait_ms=wait)
    comparison = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_comparison",
        run_id="run_comparison",
        telemetry_emit=events.append,
        underlying_client=sdk,
        limiter=limiter,
        llm_call_governance=governance,
        call_mode_session=session,
        provider_header_check=provider_check,
    )
    with pytest.raises(LLMClientError) as reproduced:
        comparison.chat_completion(model="gpt-4", messages=messages, **options)
    assert str(reproduced.value) == str(caught.value) and reproduced.value.call_id == "call-2"
    first, second = execution.recorded_calls
    assert first["request_data"].to_dict() == second["request_data"].to_dict()
    assert second["error"].to_dict() == error
    second_wait = 2000.0 if mode is RunMode.VERIFY and field is None else wait
    assert second["response_data"] is second["latency_ms"] is None
    assert second["limiter_wait_ms"] == second_wait
    assert not sdk.create_calls and not governance.mock_calls
    checks = (1 if mode is RunMode.REPLAY else 2) if field is None else 0
    assert limiter.acquire.call_count == provider_checks == checks
    assert [(event.status, event.latency_ms, event.limiter_wait_ms) for event in events] == [
        (CallStatus.ERROR, None, wait),
        (CallStatus.ERROR, None, second_wait),
    ]
    if mode is RunMode.REPLAY:
        assert second["source_call_id"] == "call-1"
        session.verify_call.assert_not_called()
    else:
        session.admit_verify_call.assert_called_once()
        assert session.verify_call.call_args.kwargs["live_error_data"] == error


@pytest.mark.parametrize("provider", ["azure", "bedrock"])
@pytest.mark.parametrize("source", [False, True])
def test_configured_identity_rejects_competing_ambient_token(monkeypatch: pytest.MonkeyPatch, provider: str, source: bool) -> None:
    explicit = uuid4().hex
    ambient = uuid4().hex
    settings: dict[str, Any] = {"schema": {"mode": "observed"}}
    config: type[AzureOpenAILLMSourceConfig | AzureOpenAIConfig | BedrockLLMSourceConfig | BedrockConfig]
    if provider == "azure":
        name = "AZURE_OPENAI_AD_TOKEN"
        field_name = "api_key"
        settings.update(deployment_name="gpt-4o", endpoint="https://demo.openai.azure.com/", api_key=explicit)
        config = AzureOpenAILLMSourceConfig if source else AzureOpenAIConfig
    else:
        name = "AWS_BEARER_TOKEN_BEDROCK"
        field_name = "aws_access_key_id"
        settings.update(model="bedrock/anthropic.claude-3-haiku", aws_access_key_id=explicit, aws_secret_access_key=uuid4().hex)
        config = BedrockLLMSourceConfig if source else BedrockConfig
    if source:
        settings.update(prompt_template="List topics.", on_validation_failure="discard")
    else:
        settings.update(prompt_template="Classify {{ row.text }}", required_input_fields=["text"])
    monkeypatch.delenv(name, raising=False)
    assert config.from_dict(settings).provider == provider
    monkeypatch.setenv(name, ambient)
    with pytest.raises(PluginConfigError, match=name) as caught:
        config.from_dict(settings)
    assert caught.value.field == field_name
    assert field_name in str(caught.value) and "Unset" in str(caught.value)
    assert all(value not in repr(caught.value) and value not in str(caught.value) for value in (explicit, ambient))


def test_installed_bedrock_sdk_uses_effective_bearer_when_static_pair_is_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the credential precedence that the pipeline configuration must distinguish."""
    from botocore.credentials import Credentials
    from litellm.llms.bedrock.base_aws_llm import BaseAWSLLM

    ambient = uuid4().hex
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", ambient)
    request = BaseAWSLLM().get_request_headers(
        credentials=Credentials(uuid4().hex, uuid4().hex),
        aws_region_name="us-east-1",
        extra_headers=None,
        endpoint_url="https://example.invalid",
        data=b"{}",
        headers={},
    )
    assert request.headers["Authorization"] == f"Bearer {ambient}"


@pytest.mark.parametrize("source", [False, True])
@pytest.mark.parametrize("invalid_suffix", ["é", "\ttab"])
@pytest.mark.parametrize("name", ["AZURE_OPENAI_AD_TOKEN", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_CUSTOM_HEADERS"])
def test_azure_sdk_effective_environment_checked_at_configuration(
    monkeypatch: pytest.MonkeyPatch, name: str, invalid_suffix: str, source: bool
) -> None:
    marker = uuid4().hex
    prefix = "X-Test: " if name == "OPENAI_CUSTOM_HEADERS" else ""
    monkeypatch.setenv(name, prefix + marker + invalid_suffix)
    settings = {
        "deployment_name": "gpt-4o",
        "endpoint": "https://demo.openai.azure.com/",
        "api_key": uuid4().hex,
        "schema": {"mode": "observed"},
    }
    with pytest.raises(PluginConfigError, match=name) as caught:
        if source:
            AzureOpenAILLMSourceConfig.from_dict({**settings, "prompt_template": "List topics.", "on_validation_failure": "discard"})
        else:
            AzureOpenAIConfig.from_dict({**settings, "prompt_template": "Classify {{ row.text }}", "required_input_fields": ["text"]})
    assert caught.value.field == name and marker not in repr(caught.value) and marker not in str(caught.value)


@pytest.mark.parametrize(
    "name",
    ["AZURE_OPENAI_AD_TOKEN", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_CUSTOM_HEADERS", "valid_token"],
)
@respx.mock
def test_azure_sdk_effective_environment_refusal_during_construction(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    execution = FakeExecutionRepository()
    governance = Mock(spec=LLMCallGovernance)
    events: list[ExternalCallCompleted] = []
    provider = AzureLLMProvider(
        endpoint="https://demo.openai.azure.com/",
        api_key=uuid4().hex,
        api_version="2024-10-21",
        deployment_name="gpt-4o",
        recorder=execution,
        run_id="run",
        telemetry_emit=events.append,
        llm_call_governance=governance,
    )
    marker = uuid4().hex
    prefix = "X-Test: " if name == "OPENAI_CUSTOM_HEADERS" else ""
    if name == "valid_token":
        monkeypatch.setenv("AZURE_OPENAI_AD_TOKEN", marker)
    else:
        monkeypatch.setenv(name, prefix + marker + "é")
    with closing(provider), pytest.raises(LLMClientError, match="Outbound HTTP header value rejected") as caught:
        provider.execute_query(
            [ChatMessage(role="user", content="Hello")],
            model="gpt-4o",
            temperature=None,
            max_tokens=32,
            audit_parent=LLMAuditParent.for_row(state_id="state-1", token_id="token-1", **mock_item_audit_authority()),
        )
    assert not governance.mock_calls and not respx.calls.called
    assert caught.value.call_id == "call-1" and not caught.value.retryable
    [call] = execution.recorded_calls
    [event] = events
    assert marker not in repr((caught.value, call, event))
    assert event.status is call["status"] is CallStatus.ERROR
    assert call["error"] == LLMCallError.invalid_header()
    assert call["response_data"] is event.latency_ms is call["latency_ms"] is None


@pytest.mark.parametrize("use_ad_token", [True, False])
@respx.mock
def test_azure_sdk_effective_environment_skips_shadowed_values_and_keeps_snapshot(
    monkeypatch: pytest.MonkeyPatch, use_ad_token: bool
) -> None:
    monkeypatch.setenv("OPENAI_ORG_ID", "ignored-é")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "ignored-é")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "ignored-é")
    monkeypatch.setenv("OPENAI_ADMIN_KEY", "ignored-é")
    monkeypatch.setenv("OPENAI_BASE_URL", "ignored-é")
    key = uuid4().hex
    token = uuid4().hex
    if use_ad_token:
        monkeypatch.setenv("AZURE_OPENAI_AD_TOKEN", token)
    else:
        monkeypatch.delenv("AZURE_OPENAI_AD_TOKEN", raising=False)
    credential_header = "Authorization" if use_ad_token else "api-key"
    monkeypatch.setenv(
        "OPENAI_CUSTOM_HEADERS",
        f"OpenAI-Organization: org\nOpenAI-Project: project\n{credential_header}: ignored-é\nX-Tag: ignored-é\nX-Tag: checked",
    )
    config = AzureOpenAIConfig.from_dict(
        {
            "deployment_name": "gpt-4o",
            "endpoint": "https://demo.openai.azure.com/",
            "api_key": "" if use_ad_token else key,
            "schema": {"mode": "observed"},
            "prompt_template": "Classify {{ row.text }}",
            "required_input_fields": ["text"],
        }
    )
    route = respx.post().respond(
        200,
        json={
            "id": "unit",
            "model": "gpt-4o",
            "object": "chat.completion",
            "created": 1,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    )
    with closing(
        AzureLLMProvider(
            endpoint=config.endpoint,
            api_key=config.api_key,
            api_version=config.api_version,
            deployment_name=config.deployment_name,
            recorder=FakeExecutionRepository(),
            run_id="run",
            telemetry_emit=lambda _: None,
        )
    ) as provider:
        for state in ("first", "second"):
            result = provider.execute_query(
                [ChatMessage(role="user", content="Hello")],
                model="gpt-4o",
                temperature=None,
                max_tokens=32,
                audit_parent=LLMAuditParent.for_row(state_id=state, token_id="token", **mock_item_audit_authority()),
            )
            assert result.content == "ok"
            monkeypatch.setenv("AZURE_OPENAI_AD_TOKEN", "unused-after-construction-é")
    assert route.call_count == 2
    for dispatched in route.calls:
        headers = dispatched.request.headers
        assert headers[credential_header] == (f"Bearer {token}" if use_ad_token else key)
        assert headers["OpenAI-Organization"] == "org" and headers["OpenAI-Project"] == "project"
        assert headers["X-Tag"] == "checked"


def test_sdk_adapter_final_header_refusal_settles_admitted_call() -> None:
    execution = FakeExecutionRepository()
    governance = Mock(spec=LLMCallGovernance)
    governance.before_call.return_value = "attempt"
    governance.timestamp_for_outcome.return_value = None
    sdk = FakeOpenAIClient(exception=InvalidHTTPHeaderValue())
    events: list[ExternalCallCompleted] = []
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state",
        run_id="live",
        telemetry_emit=events.append,
        underlying_client=sdk,
        llm_call_governance=governance,
    )
    timing = CallTiming()
    with pytest.raises(LLMClientError, match="Outbound HTTP header value rejected") as caught:
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")], timing=timing)
    assert caught.value.call_id == "attempt" and not caught.value.retryable
    governance.before_call.assert_called_once_with()
    governance.after_call.assert_called_once_with("attempt", "attempt")
    assert len(sdk.create_calls) == 1
    [call] = execution.recorded_calls
    [event] = events
    assert event.status is call["status"] is CallStatus.ERROR
    assert call["error"] == LLMCallError.invalid_header()
    assert call["response_data"] is event.latency_ms is call["latency_ms"] is timing.latency_ms is None
    assert call["token_usage"] == TokenUsage.unknown()


@pytest.mark.parametrize("change", ["response", "usage", "latency", "wait", "retryable", "numeric_flag", "extra", "missing"])
def test_replay_sdk_refuses_contradictory_header_error_before_copy(change: str) -> None:
    execution = FakeExecutionRepository()
    error = LLMCallError.invalid_header().to_dict()
    if change == "retryable":
        error["retryable"] = True
    elif change == "numeric_flag":
        error["request_sent"] = 0
    elif change == "extra":
        error["extra"] = False
    elif change == "missing":
        del error["type"]
    session = Mock(spec=CallModeSession)
    session.mode = RunMode.REPLAY
    session.replay_call.return_value = ReplayCallEvidence(
        source_call_id="source-call",
        status=CallStatus.ERROR,
        response_data={} if change == "response" else None,
        error_data=error,
        latency_ms=0.0 if change == "latency" else None,
        limiter_wait_ms=0.0 if change == "wait" else None,
        token_usage=TokenUsage.known(0, 0) if change == "usage" else TokenUsage.unknown(),
    )
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state",
        run_id="replay",
        telemetry_emit=lambda _: pytest.fail("corrupt evidence reached telemetry"),
        underlying_client=None,
        call_mode_session=session,
    )
    with pytest.raises(AuditIntegrityError):
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")], extra_headers={"X-Test": "é"})
    assert not execution.recorded_calls


def test_bedrock_final_header_refusal_settles_when_environment_changes_during_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    marker = uuid4().hex
    execution = FakeExecutionRepository()
    governance = Mock(spec=LLMCallGovernance)

    def admit() -> str:
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", marker + "é")
        return "attempt"

    governance.before_call.side_effect = admit
    governance.timestamp_for_outcome.return_value = None
    provider = BedrockLLMProvider(
        region_name="us-east-1",
        credentials=BedrockCredentials(),
        recorder=execution,
        run_id="run",
        telemetry_emit=lambda _: None,
        llm_call_governance=governance,
    )
    with (
        closing(provider),
        patch.object(litellm, "completion", return_value=provider_response()) as dispatch,
        pytest.raises(LLMClientError) as caught,
    ):
        provider.execute_query(
            [ChatMessage(role="user", content="Hello")],
            model="bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0",
            temperature=None,
            max_tokens=32,
            audit_parent=LLMAuditParent.for_row(state_id="state", token_id="token", **mock_item_audit_authority()),
        )
    dispatch.assert_not_called()
    governance.before_call.assert_called_once_with()
    governance.after_call.assert_called_once_with("attempt", "attempt")
    assert caught.value.call_id == "attempt" and not caught.value.retryable
    [call] = execution.recorded_calls
    assert marker not in repr((call, caught.value))
    assert call["error"] == LLMCallError.invalid_header()
    assert call["latency_ms"] is call["response_data"] is None


@pytest.mark.parametrize("name", ["AWS_BEARER_TOKEN_BEDROCK", "AWS_SESSION_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_EXAMPLE"])
@pytest.mark.parametrize("source", [False, True])
def test_bedrock_default_chain_checks_environment_at_configuration(monkeypatch: pytest.MonkeyPatch, name: str, source: bool) -> None:
    marker = uuid4().hex
    monkeypatch.setenv(name, marker + "é")
    settings = {
        "model": "bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0",
        "schema": {"mode": "observed"},
    }
    with pytest.raises(PluginConfigError, match=name) as refused:
        if source:
            BedrockLLMSourceConfig.from_dict({**settings, "prompt_template": "List topics.", "on_validation_failure": "discard"})
        else:
            BedrockConfig.from_dict({**settings, "prompt_template": "Classify {{ row.text }}", "required_input_fields": ["text"]})
    assert refused.value.field == name and marker not in str(refused.value) and marker not in repr(refused.value)


@pytest.mark.parametrize(
    ("identity", "name", "refused"),
    [
        ("default", "AWS_BEARER_TOKEN_BEDROCK", True),
        ("default", "AWS_ACCESS_KEY_ID", True),
        ("default", "AWS_SESSION_TOKEN", True),
        ("default", "AWS_CONFIG_FILE", False),
        ("explicit", "AWS_BEARER_TOKEN_BEDROCK", False),
        ("explicit", "AWS_SESSION_TOKEN", False),
        ("static", "AWS_SESSION_TOKEN", False),
        ("static", "AWS_BEARER_TOKEN_BEDROCK", True),
        ("static", "valid_token", True),
        ("static", "empty_token", False),
        ("static", "AWS_EXAMPLE", True),
    ],
)
def test_bedrock_rechecks_consumed_environment_after_wait(monkeypatch: pytest.MonkeyPatch, identity: str, name: str, refused: bool) -> None:
    marker = uuid4().hex
    limiter = Mock(spec=LimiterProtocol)
    if name in {"valid_token", "empty_token"}:
        limiter.acquire.side_effect = lambda: monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", marker if name == "valid_token" else "")
    else:
        limiter.acquire.side_effect = lambda: monkeypatch.setenv(name, marker + "é")
    execution = FakeExecutionRepository()
    events: list[ExternalCallCompleted] = []
    credentials = BedrockCredentials()
    if identity == "explicit":
        credentials = BedrockCredentials(api_key=uuid4().hex)
    elif identity == "static":
        credentials = BedrockCredentials(aws_access_key_id=uuid4().hex, aws_secret_access_key=uuid4().hex)
    governance = Mock(spec=LLMCallGovernance)
    governance.before_call.return_value = "attempt"
    governance.timestamp_for_outcome.return_value = None
    provider = BedrockLLMProvider(
        region_name="us-east-1",
        credentials=credentials,
        recorder=execution,
        run_id="test-run",
        telemetry_emit=events.append,
        limiter=limiter,
        llm_call_governance=governance,
    )
    timing = CallTiming()
    parent = LLMAuditParent.for_row(state_id="state-1", token_id="token-1", **mock_item_audit_authority())
    with (
        closing(provider),
        patch.object(litellm, "completion", return_value=provider_response()) as dispatch,
        pytest.raises(LLMClientError) if refused else nullcontext(),
    ):
        provider.execute_query(
            [ChatMessage(role="user", content="Hello")],
            model="bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0",
            temperature=0.0,
            max_tokens=32,
            audit_parent=parent,
            timing=timing,
        )
    limiter.acquire.assert_called_once()
    [call] = execution.recorded_calls
    [event] = events
    assert marker not in repr((call, event))
    assert event.limiter_wait_ms == call["limiter_wait_ms"] == timing.limiter_wait_ms
    assert timing.limiter_wait_ms is not None
    if refused:
        dispatch.assert_not_called()
        assert not governance.mock_calls
        assert event.status is call["status"] is CallStatus.ERROR
        assert event.latency_ms is call["latency_ms"] is timing.latency_ms is None
        assert call["error"].to_dict()["type"] == "InvalidHTTPHeaderValue"
        assert call["error"].to_dict()["request_sent"] is False
    else:
        dispatch.assert_called_once()
        governance.after_call.assert_called_once_with("attempt", "attempt")
        assert event.status is call["status"] is CallStatus.SUCCESS
        assert timing.latency_ms is not None


@pytest.mark.parametrize("content", ["answer", None])
def test_execution_pricing_identity_does_not_change_routing_or_returned_model(content: str | None) -> None:
    response = ModelResponse(
        model="provider-concrete-model",
        choices=[{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    )
    response._hidden_params = {}
    sdk = FakeOpenAIClient(response=response)
    execution = FakeExecutionRepository()
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_abc",
        telemetry_emit=lambda event: None,
        underlying_client=sdk,
        pricing_model="azure/gpt-4o",
    )
    with patch.object(litellm, "cost_per_token", return_value=(0.01, 0.02)) as calculator:
        if content is None:
            # Null content with finish_reason=stop is an unexplained empty completion.
            with pytest.raises(MalformedGenerationError):
                client.chat_completion(model="operator-datazone-alias", messages=[ChatMessage(role="user", content="Hello")])
        else:
            result = client.chat_completion(model="operator-datazone-alias", messages=[ChatMessage(role="user", content="Hello")])
            assert result.model == "provider-concrete-model"
    assert calculator.call_args.kwargs["model"] == "azure/gpt-4o"
    assert sdk.single_create_kwargs()["model"] == "operator-datazone-alias"
    assert "pricing_model" not in sdk.single_create_kwargs()
    recorded = execution.last_record_call_kwargs
    assert recorded["request_data"].to_dict()["model"] == "operator-datazone-alias"
    payload = recorded["response_data"].to_dict()
    assert payload["model"] == "provider-concrete-model"
    assert payload["pricing_model"] == "azure/gpt-4o"
    assert payload["provider_cost"] == 0.03
    assert payload["provider_cost_source"] == "litellm.cost_per_token"


@pytest.mark.parametrize("cost", [0.0, 0.125, "bad"])
def test_execution_preserves_provider_cost_metadata(cost: object) -> None:
    response = ModelResponse(
        model="provider-model",
        choices=[{"message": {"role": "assistant", "content": "answer"}, "finish_reason": "stop"}],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "cost": cost},
    )
    response.usage = {"prompt_tokens": 10, "completion_tokens": 5, "cost": cost}
    sdk = FakeOpenAIClient(response=response)
    execution = FakeExecutionRepository()
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_abc",
        telemetry_emit=lambda event: None,
        underlying_client=sdk,
        pricing_model="azure/gpt-4o",
    )
    with patch.object(litellm, "cost_per_token") as calculator:
        client.chat_completion(model="operator-alias", messages=[ChatMessage(role="user", content="Hello")])
    calculator.assert_not_called()
    payload = execution.last_record_call_kwargs["response_data"].to_dict()
    assert payload["provider_cost"] == (cost if isinstance(cost, float) else None)
    assert payload["provider_cost_source"] == ("response_usage.cost" if isinstance(cost, float) else "not_available")


def test_execution_unknown_pricing_is_explicitly_unavailable_and_does_not_block() -> None:
    sdk = FakeOpenAIClient(response=provider_response())
    execution = FakeExecutionRepository()
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_abc",
        telemetry_emit=lambda event: None,
        underlying_client=sdk,
        pricing_model="elspeth-unknown-catalogue-model",
    )
    result = client.chat_completion(model="operator-alias", messages=[ChatMessage(role="user", content="Hello")])
    assert result.content == "Hello!"
    payload = execution.last_record_call_kwargs["response_data"].to_dict()
    assert payload["provider_cost"] is None
    assert payload["provider_cost_source"] == "not_available"


def test_execution_cost_uses_the_same_usage_snapshot_as_token_audit() -> None:
    class ChangingUsageResponse:
        model = "provider-model"

        def __init__(self) -> None:
            self.usage_reads = 0
            self.choices = [ProviderChoice(message=ProviderMessage("answer"))]

        @property
        def usage(self) -> dict[str, int]:
            self.usage_reads += 1
            return {"prompt_tokens": self.usage_reads * 10, "completion_tokens": 5}

        def model_dump(self) -> dict[str, object]:
            return {"model": self.model, "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}]}

    response = ChangingUsageResponse()
    execution = FakeExecutionRepository()
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_abc",
        telemetry_emit=lambda event: None,
        underlying_client=FakeOpenAIClient(response=response),
        pricing_model="azure/gpt-4o",
    )
    with patch.object(litellm, "cost_per_token", return_value=(0.01, 0.02)) as calculator:
        client.chat_completion(model="operator-alias", messages=[ChatMessage(role="user", content="Hello")])
    assert response.usage_reads == 1
    assert calculator.call_args.kwargs["prompt_tokens"] == 10
    assert execution.last_record_call_kwargs["token_usage"] == TokenUsage.known(10, 5)


def test_serialization_failure_preserves_already_observed_provider_cost() -> None:
    response = provider_response(
        usage={"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.125},
        model_dump_error=ValueError("cannot serialize"),
    )
    execution = FakeExecutionRepository()
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_abc",
        telemetry_emit=lambda event: None,
        underlying_client=FakeOpenAIClient(response=response),
        pricing_model="azure/gpt-4o",
    )
    with pytest.raises(LLMClientError, match="serialize"):
        client.chat_completion(model="operator-alias", messages=[ChatMessage(role="user", content="Hello")])
    error = execution.last_record_call_kwargs["error"].to_dict()
    assert error["provider_cost"] == 0.125
    assert error["provider_cost_source"] == "response_usage.cost"
    assert error["pricing_model"] == "azure/gpt-4o"


# Smallest valid 1x1 PNG (signature-correct real image) — same fixture as
# tests/unit/contracts/test_chat_parts.py.
PNG_BYTES = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


@dataclass
class ProviderMessage:
    content: object


class MessageWithoutContent:
    pass


@dataclass
class ProviderChoice:
    message: object
    finish_reason: str = "stop"


@dataclass
class ProviderUsage:
    prompt_tokens: object | None = None
    completion_tokens: object | None = None
    total_tokens: object | None = None


@dataclass
class ProviderResponse:
    choices: list[ProviderChoice]
    model: object = "gpt-4"
    usage: object | None = None
    raw_response: Mapping[str, Any] = field(default_factory=lambda: {"id": "resp_123"})
    model_dump_error: Exception | None = None

    def model_dump(self) -> Mapping[str, Any]:
        if self.model_dump_error is not None:
            raise self.model_dump_error
        choices = [
            {"message": {"content": choice.message.content}, "finish_reason": choice.finish_reason}
            for choice in self.choices
            if isinstance(choice.message, ProviderMessage)
        ]
        return {"choices": choices, **self.raw_response}


@dataclass
class ProviderResponseWithoutUsage:
    choices: list[ProviderChoice]
    model: object = "gpt-4"
    raw_response: Mapping[str, Any] = field(default_factory=lambda: {"id": "resp_123"})

    def model_dump(self) -> Mapping[str, Any]:
        return self.raw_response


class FakeOpenAICompletions:
    def __init__(self, *, response: object | None = None, exception: Exception | None = None) -> None:
        self._response = response
        self._exception = exception
        self.create_calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> object:
        self.create_calls.append(kwargs)
        if self._exception is not None:
            raise self._exception
        return self._response


class FakeOpenAIClient:
    def __init__(self, *, response: object | None = None, exception: Exception | None = None) -> None:
        self._completions = FakeOpenAICompletions(response=response, exception=exception)
        self.chat = SimpleNamespace(completions=self._completions)

    @property
    def create_calls(self) -> list[dict[str, Any]]:
        return self._completions.create_calls

    def single_create_kwargs(self) -> dict[str, Any]:
        assert len(self.create_calls) == 1
        return self.create_calls[0]


class FakeExecutionRepository:
    begin_call = begin_recording

    def __init__(self) -> None:
        self._next_index = 0
        self.recorded_calls: list[dict[str, Any]] = []

    def allocate_call_index(self, _state_id: str, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        call_index = self._next_index
        self._next_index += 1
        return call_index

    def record_call(self, **kwargs: Any) -> SimpleNamespace:
        self.recorded_calls.append(kwargs)
        return SimpleNamespace(**{**kwargs, "call_id": kwargs.get("call_id") or f"call-{len(self.recorded_calls)}"})

    def assert_recorded_once(self) -> None:
        assert len(self.recorded_calls) == 1

    @property
    def last_record_call_kwargs(self) -> dict[str, Any]:
        assert self.recorded_calls
        return self.recorded_calls[-1]


def provider_response(
    *,
    content: object = "Hello!",
    model: object = "gpt-4",
    prompt_tokens: object | None = 10,
    completion_tokens: object | None = 5,
    usage: object = _DEFAULT_USAGE,
    finish_reason: str = "stop",
    raw_response: Mapping[str, Any] | None = None,
    model_dump_error: Exception | None = None,
    message: object | None = None,
) -> ProviderResponse:
    response_message = ProviderMessage(content) if message is None else message
    response_usage = ProviderUsage(prompt_tokens, completion_tokens) if usage is _DEFAULT_USAGE else usage
    return ProviderResponse(
        choices=[ProviderChoice(message=response_message, finish_reason=finish_reason)],
        model=model,
        usage=response_usage,
        raw_response={"id": "resp_123"} if raw_response is None else raw_response,
        model_dump_error=model_dump_error,
    )


def empty_choices_response(
    *,
    model: object = "gpt-4",
    usage: object | None = None,
    raw_response: Mapping[str, Any] | None = None,
) -> ProviderResponse:
    return ProviderResponse(
        choices=[],
        model=model,
        usage=TokenUsage.unknown() if usage is None else usage,
        raw_response={"id": "resp_empty"} if raw_response is None else raw_response,
    )


def _round_trip_sdk_rejection(sdk: object, *, completion_check: CompletionCheck | None = None) -> LLMClientError:
    """Replay the writer's real evidence and require a fresh call identity."""
    execution = FakeExecutionRepository()
    events: list[ExternalCallCompleted] = []
    messages = [ChatMessage(role="user", content="hello")]
    live = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state-live",
        run_id="run-live",
        telemetry_emit=events.append,
        underlying_client=sdk,
    )
    with pytest.raises(LLMClientError) as thrown:
        live.chat_completion(model="gpt-4", messages=messages, completion_check=completion_check)
    assert thrown.value.call_id == "call-1"
    [call] = execution.recorded_calls
    assert call["status"] is CallStatus.ERROR
    error = call["error"].to_dict()
    assert error["retryable"] is thrown.value.retryable
    payload = call["response_data"]
    response = None if payload is None else payload.to_dict()

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("call-1", CallStatus.ERROR, response, error, 3.0, token_usage=call["token_usage"])

    replay = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state-replay",
        run_id="run-replay",
        telemetry_emit=events.append,
        underlying_client=None,
        call_mode_session=ReplaySession(),
    )
    with pytest.raises(type(thrown.value)) as reproduced:
        replay.chat_completion(model="gpt-4", messages=messages, completion_check=completion_check)
    assert reproduced.value.call_id == "call-2"
    assert str(reproduced.value) == str(thrown.value)
    if isinstance(thrown.value, MalformedGenerationError):
        assert isinstance(reproduced.value, MalformedGenerationError)
        assert reproduced.value.rejection() == {"call_id": "call-2", "reason": thrown.value.reason}
    _, copied = execution.recorded_calls
    assert copied["source_call_id"] == "call-1"
    assert copied["status"] is CallStatus.ERROR
    assert copied["error"].to_dict() == error
    assert copied["token_usage"] == call["token_usage"]
    assert (copied["response_data"].to_dict() if copied["response_data"] is not None else None) == response
    assert [event.status for event in events] == [CallStatus.ERROR, CallStatus.ERROR]
    return thrown.value


@pytest.mark.parametrize("body", [b'{"provider-private":', b'{"provider-private":"\xff"}'], ids=["json", "encoding"])
def test_sdk_invalid_json_from_http_200_is_a_replayable_generation_error(body: bytes) -> None:
    from openai import AzureOpenAI

    requests: list[httpx.Request] = []

    def malformed(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=body, headers={"Content-Type": "application/json"})

    with AzureOpenAI(
        api_key="test-key",
        azure_endpoint="https://unit.invalid",
        api_version="2024-10-21",
        http_client=httpx.Client(transport=httpx.MockTransport(malformed)),
        max_retries=0,
    ) as sdk:
        error = _round_trip_sdk_rejection(sdk)
    assert isinstance(error, MalformedGenerationError)
    assert error.reason == "malformed_response"
    assert "provider-private" not in str(error)
    assert len(requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(empty_choices_response(), id="empty-choices"),
        pytest.param(provider_response(model=None), id="model"),
        pytest.param(
            provider_response(
                model=None,
                usage={"prompt_tokens": 10, "total_tokens": 15, "cache_read_input_tokens": 3},
                raw_response={"usage": {"total_tokens": 15, "cache_read_input_tokens": 3}},
            ),
            id="raw-snapshot-has-only-aggregate-and-cache",
        ),
        pytest.param(provider_response(content=4), id="content"),
        pytest.param(provider_response(message=MessageWithoutContent()), id="message"),
        pytest.param(provider_response(model_dump_error=ValueError("private")), id="serialization"),
        pytest.param(provider_response(raw_response={"usage": {"cost": float("nan")}}), id="non-finite"),
    ],
)
def test_sdk_wire_error_replays_with_the_current_call_id(response: ProviderResponse) -> None:
    error = _round_trip_sdk_rejection(FakeOpenAIClient(response=response))
    assert isinstance(error, MalformedGenerationError)
    assert error.reason == "malformed_response"


@pytest.mark.parametrize(
    ("finish", "structured", "reason"),
    [
        (None, False, "malformed_response"),
        ("stop", True, "malformed_response"),
        ("length", True, "response_truncated"),
        ("length", False, None),
        ("content_filter", True, None),
        ("provider-private", True, None),
    ],
)
def test_sdk_conversion_failure_preserves_stop_before_retry(finish: str | None, structured: bool, reason: str | None) -> None:
    sdk = FakeOpenAIClient(exception=ProviderConversionError(finish))
    check: CompletionCheck | None = (lambda _: pytest.fail("unavailable text reached output parser")) if structured else None
    error = _round_trip_sdk_rejection(sdk, completion_check=check)
    assert "provider-private" not in str(error)
    if reason is not None:
        assert isinstance(error, MalformedGenerationError)
        assert error.reason == reason
    else:
        assert not error.retryable
        assert isinstance(error, ContentPolicyError) is (finish == "content_filter")


@pytest.mark.parametrize("exc", [ValueError("bad request configuration"), TypeError("invalid arguments")])
def test_sdk_request_errors_remain_terminal(exc: Exception) -> None:
    error = _round_trip_sdk_rejection(FakeOpenAIClient(exception=exc))
    assert type(error) is LLMClientError
    assert not error.retryable


@pytest.mark.parametrize("finish", ["stop", "tool_calls"])
@pytest.mark.parametrize("content", ["", "ordinary output"])
def test_sdk_tool_call_data_is_rejected_and_replayed(finish: str, content: str) -> None:
    message = {"content": content, "tool_calls": [{"id": "unexpected"}]}
    response = provider_response(
        content=content, finish_reason=finish, raw_response={"choices": [{"finish_reason": finish, "message": message}]}
    )
    error = _round_trip_sdk_rejection(FakeOpenAIClient(response=response))
    assert isinstance(error, MalformedGenerationError)
    assert error.reason == "unexpected_tool_calls"


@pytest.mark.parametrize(
    ("error", "reported"),
    [
        (None, False),
        ("", False),
        ({}, False),
        ({"message": "", "type": "", "param": None, "code": None}, False),
        (False, False),
        ({"message": "", "code": 0}, False),
        ("overloaded", True),
        ({"message": "overloaded"}, True),
        ({"message": "", "code": 503}, True),
        (["overloaded"], True),
        (True, True),
    ],
)
def test_only_an_error_that_says_something_counts(error: object, reported: bool) -> None:
    assert completion_declares_error({"error": error, "choices": [{}]}) is reported
    assert completion_declares_error({"choices": [{"error": error}]}) is reported


@pytest.mark.parametrize("on_top", [True, False])
@pytest.mark.parametrize(
    ("finish", "expected"),
    [("stop", MalformedGenerationError), ("content_filter", ContentPolicyError), ("provider-private", LLMClientError)],
)
def test_sdk_answer_beside_an_error_is_rejected_and_replayed(finish: str, expected: type[LLMClientError], on_top: bool) -> None:
    """The declared stop still decides first."""
    failure = {"error": {"code": 502, "message": "provider-private"}}
    choice = {"finish_reason": finish, "message": {"content": "ordinary output"}}
    raw_response = {"choices": [choice], **failure} if on_top else {"choices": [{**choice, **failure}]}
    response = provider_response(content="ordinary output", finish_reason=finish, raw_response=raw_response)
    error = _round_trip_sdk_rejection(FakeOpenAIClient(response=response))
    assert isinstance(error, expected)
    assert error.retryable is (finish == "stop")
    assert "provider-private" not in str(error)


@pytest.mark.parametrize(
    ("finish", "refusal", "content"),
    [("stop", "declined", "ordinary output"), ("provider-private", None, ""), ("content_filter", None, "")],
)
def test_sdk_terminal_rejection_precedes_tools_and_replays(finish: str, refusal: str | None, content: str) -> None:
    message = {"content": content, "refusal": refusal, "tool_calls": [{"id": "unexpected"}]}
    response = provider_response(
        content=content, finish_reason=finish, raw_response={"choices": [{"finish_reason": finish, "message": message}]}
    )
    error = _round_trip_sdk_rejection(FakeOpenAIClient(response=response))
    assert not error.retryable
    assert "provider-private" not in str(error)
    assert isinstance(error, ContentPolicyError) is (refusal is not None or finish == "content_filter")


@pytest.mark.parametrize("finish", ["content_filter", "provider-private", "length"])
@pytest.mark.parametrize("problem", ["bad-model", "nonfinite"])
def test_sdk_malformed_response_cannot_reverse_a_declared_finish(finish: str, problem: str) -> None:
    response = provider_response(finish_reason=finish, model=None if problem == "bad-model" else "gpt-4")
    if problem == "nonfinite":
        response.raw_response = {"usage": {"cost": float("nan")}}
    error = _round_trip_sdk_rejection(FakeOpenAIClient(response=response))
    assert not error.retryable
    assert "provider-private" not in str(error)


@pytest.mark.parametrize("finish", [{}, {"finish_reason": "length"}, {"finish_reason": "provider-private"}])
def test_sdk_unserializable_refusal_still_precedes_finish(finish: dict[str, str]) -> None:
    choice = SimpleNamespace(message=SimpleNamespace(refusal="declined"), **finish)
    response = SimpleNamespace(choices=[choice], usage=None)
    error = _round_trip_sdk_rejection(FakeOpenAIClient(response=response))
    assert isinstance(error, ContentPolicyError)
    assert not error.retryable
    assert "declined" not in str(error)


@pytest.mark.parametrize("finish,refusal", [("stop", "declined"), ("content_filter", None), ("provider-private", None), ("length", None)])
def test_sdk_snapshot_cannot_drop_a_declared_stop(finish: str, refusal: str | None) -> None:
    response = provider_response(
        finish_reason=finish,
        message=SimpleNamespace(content="ordinary", refusal=refusal),
        raw_response={"choices": [{"finish_reason": "stop", "message": {"content": "ordinary"}}]},
    )
    error = _round_trip_sdk_rejection(FakeOpenAIClient(response=response))
    assert not error.retryable
    assert isinstance(error, ContentPolicyError) is (refusal is not None or finish == "content_filter")


@pytest.mark.parametrize("echo_form", ["content", "metadata", "empty", "malformed", "dump_error"])
@pytest.mark.parametrize("separator", ["", " \n\t"])
@pytest.mark.parametrize("encoding_variant", ["standard", "unpadded", "urlsafe_unpadded", "hex", "byte_array", "unicode_malformed"])
def test_sdk_image_echo_refuses_every_response_branch_before_egress(echo_form: str, separator: str, encoding_variant: str) -> None:
    image = ImagePart.from_bytes(format="png", data=PNG_BYTES, blob_ref=None)
    encoded = base64.b64encode(image.data).decode()
    if encoding_variant == "unpadded":
        encoded = encoded.rstrip("=")
    elif encoding_variant == "urlsafe_unpadded":
        encoded = base64.urlsafe_b64encode(image.data).decode().rstrip("=")
    elif encoding_variant in {"hex", "unicode_malformed"}:
        encoded = image.data.hex().upper()
    elif encoding_variant == "byte_array":
        encoded = json.dumps(list(image.data), separators=(",", ":"))
    echo = separator.join(encoded[index : index + 4] for index in range(0, len(encoded), 4))
    if encoding_variant == "byte_array":
        echo = encoded.replace(",", "," + separator)
    elif encoding_variant == "unicode_malformed":
        echo = '"broken "' + "".join(f"\\u{ord(char):04x}" for char in echo) + '"'
    response = provider_response(content=echo if echo_form == "content" else "ordinary output")
    if echo_form in {"metadata", "empty", "malformed"}:
        response.raw_response = {"debug": {"image": json.loads(echo) if encoding_variant == "byte_array" else echo}}
    if echo_form == "empty":
        response.choices = []
    elif echo_form == "malformed":
        response.model = None
    elif echo_form == "dump_error":
        response.model_dump_error = ValueError(echo)
    execution = FakeExecutionRepository()
    events: list[ExternalCallCompleted] = []
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_abc",
        telemetry_emit=events.append,
        underlying_client=FakeOpenAIClient(response=response),
    )
    with pytest.raises(LLMClientError) as caught:
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content=(image,))])
    assert not caught.value.retryable
    assert encoded not in "".join(str(caught.value).split())
    execution.assert_recorded_once()
    call = execution.last_record_call_kwargs
    assert call["status"] is CallStatus.ERROR
    assert call.get("response_data") is None
    assert call["error"].to_dict()["type"] == "ImageResponsePolicyError"
    assert encoded not in "".join(json.dumps(call["error"].to_dict()).split())
    assert len(events) == 1
    assert events[0].status is CallStatus.ERROR
    assert events[0].response_payload is None


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@pytest.mark.parametrize("echo_location", ["content", "raw_response", "error"])
@pytest.mark.parametrize("encoding_variant", ["standard", "urlsafe_unpadded", "hex", "byte_array", "unicode_malformed"])
def test_sdk_image_echo_cannot_be_copied_by_replay_or_verify(mode: RunMode, echo_location: str, encoding_variant: str) -> None:
    image = ImagePart.from_bytes(format="png", data=PNG_BYTES, blob_ref=None)
    encoded = base64.b64encode(image.data).decode()
    if encoding_variant == "urlsafe_unpadded":
        encoded = base64.urlsafe_b64encode(image.data).decode().rstrip("=")
    elif encoding_variant in {"hex", "unicode_malformed"}:
        encoded = image.data.hex()
    elif encoding_variant == "byte_array":
        encoded = json.dumps(list(image.data), separators=(",", ":"))
    echo = "\n".join(encoded[index : index + 4] for index in range(0, len(encoded), 4))
    if encoding_variant == "byte_array":
        echo = encoded.replace(",", ",\n")
    elif encoding_variant == "unicode_malformed":
        echo = '"broken "' + "".join(f"\\u{ord(char):04x}" for char in echo) + '"'
    comparisons: list[dict[str, Any]] = []

    class Session:
        def __init__(self) -> None:
            self.mode = mode

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence(
                source_call_id="source",
                status=CallStatus.ERROR if echo_location == "error" else CallStatus.SUCCESS,
                response_data=None
                if echo_location == "error"
                else {
                    "content": echo if echo_location == "content" else "ok",
                    "model": "gpt-4",
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    "raw_response": {"debug": echo} if echo_location == "raw_response" else {},
                    "pricing_model": "gpt-4",
                    "provider_cost": None,
                    "provider_cost_source": "not_available",
                },
                error_data={
                    "type": "ClientError",
                    "message": echo,
                    "retryable": False,
                    "pricing_model": "gpt-4",
                    "provider_cost": None,
                    "provider_cost_source": "not_available",
                    "category": "client",
                }
                if echo_location == "error"
                else None,
                latency_ms=0.1,
            )

        def admit_verify_call(self, **kwargs: Any) -> str:
            return "source"

        def verify_call(self, **kwargs: Any) -> None:
            comparisons.append(kwargs)

    response = provider_response(
        content=echo if echo_location == "content" else "ok", raw_response={"debug": echo} if echo_location == "raw_response" else {}
    )
    if echo_location == "error":
        response.model_dump_error = ValueError(echo)
    sdk = FakeOpenAIClient(response=response)
    execution = FakeExecutionRepository()
    events: list[ExternalCallCompleted] = []
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_abc",
        telemetry_emit=events.append,
        underlying_client=sdk,
        call_mode_session=Session(),
    )
    with pytest.raises(AuditIntegrityError if mode is RunMode.REPLAY else LLMClientError):
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content=(image,))])
    if mode is RunMode.REPLAY:
        assert not sdk.create_calls
        assert not execution.recorded_calls
        assert not events
    else:
        execution.assert_recorded_once()
        assert comparisons[0]["live_status"] is CallStatus.ERROR
        assert comparisons[0]["live_response_data"] is None
        assert comparisons[0]["live_error_data"]["type"] == "ImageResponsePolicyError"
        assert encoded not in "".join(json.dumps(comparisons[0]["live_error_data"]).split())


def test_sdk_image_noncanonical_metadata_records_bounded_refusal() -> None:
    image = ImagePart.from_bytes(format="png", data=PNG_BYTES, blob_ref=None)
    # SDK Python dumps can include native bytes. The general recorder can encode
    # them, but the image policy must first admit the exact submitted evidence.
    response = ModelResponse(
        model="provider-model",
        choices=[
            {
                "message": {"role": "assistant", "content": "answer"},
                "finish_reason": "stop",
                "provider_specific_fields": {"signature": b"private-provider-marker"},
            }
        ],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.25},
    )
    assert response.model_dump()["choices"][0]["provider_specific_fields"]["signature"] == b"private-provider-marker"
    sdk = FakeOpenAIClient(response=response)
    execution = FakeExecutionRepository()
    events: list[ExternalCallCompleted] = []
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_abc",
        telemetry_emit=events.append,
        underlying_client=sdk,
        pricing_model="azure/gpt-4o",
    )
    with pytest.raises(LLMClientError) as caught:
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content=(image,))])
    assert len(sdk.create_calls) == 1 and caught.value.call_id == "call-1" and not caught.value.retryable
    (call,) = execution.recorded_calls
    assert call["status"] is CallStatus.ERROR and call.get("response_data") is None
    assert call["token_usage"] == TokenUsage(prompt_tokens=10, completion_tokens=5, reported_total=15)
    error = call["error"].to_dict()
    assert error["type"] == "ImageResponsePolicyError" and error["category"] == "response_processing"
    assert error["pricing_model"] == "azure/gpt-4o" and error["provider_cost"] == 0.25
    assert "private-provider-marker" not in json.dumps(error) + str(caught.value)
    (event,) = events
    assert event.status is CallStatus.ERROR and event.response_payload is None


@pytest.mark.parametrize("unsafe_pricing_model", [False, True])
def test_sdk_image_refusal_preserves_safe_pricing_evidence(unsafe_pricing_model: bool) -> None:
    image = ImagePart.from_bytes(format="png", data=PNG_BYTES, blob_ref=None)
    encoded = base64.b64encode(image.data).decode()
    execution = FakeExecutionRepository()
    response = provider_response(raw_response={"debug": encoded}, usage={"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.25})
    client = AuditedLLMClient(
        **mock_audit_authority(),
        execution=execution,
        state_id="state_123",
        run_id="run_abc",
        telemetry_emit=lambda event: None,
        underlying_client=FakeOpenAIClient(response=response),
        pricing_model=encoded if unsafe_pricing_model else "azure/gpt-4o",
    )
    with pytest.raises(LLMClientError):
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content=(image,))])
    error = execution.last_record_call_kwargs["error"].to_dict()
    assert error["pricing_model"] == (None if unsafe_pricing_model else "azure/gpt-4o")
    assert error["provider_cost"] == 0.25
    assert error["provider_cost_source"] == "response_usage.cost"
    assert execution.last_record_call_kwargs["token_usage"] == TokenUsage.known(10, 5)


@pytest.mark.parametrize("processing_error", [None, ValueError("unserializable response")])
@pytest.mark.parametrize("sdk_usage", [False, True])
def test_provider_usage_reaches_audit_even_when_response_processing_fails(processing_error: Exception | None, sdk_usage: bool) -> None:
    from openai.types import CompletionUsage

    execution = FakeExecutionRepository()
    raw_usage = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 4},
        "completion_tokens_details": {"reasoning_tokens": 2},
        "cache_creation_input_tokens": 3,
        "cache_read_input_tokens": 1,
    }
    client = AuditedLLMClient(
        execution=execution,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda event: None,
        underlying_client=FakeOpenAIClient(
            response=provider_response(
                usage=CompletionUsage.model_validate({**raw_usage, "total_tokens": 15}) if sdk_usage else raw_usage,
                model_dump_error=processing_error,
            )
        ),
        **mock_audit_authority(),
    )
    if processing_error is None:
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])
    else:
        with pytest.raises(LLMClientError, match="serialize"):
            client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])
    expected = {**raw_usage, "total_tokens": 15} if sdk_usage else raw_usage
    assert execution.last_record_call_kwargs["token_usage"] == TokenUsage.from_dict(expected)


def test_telemetry_failure_is_acknowledged_without_formatting_external_error() -> None:
    from structlog.testing import capture_logs

    class UnprintableTransportError(OSError):
        def __str__(self) -> str:
            raise AssertionError("diagnostics must not execute an uncontrolled formatter")

    execution = FakeExecutionRepository()

    def fail_delivery(event: ExternalCallCompleted) -> None:
        execution.assert_recorded_once()
        assert event.status == CallStatus.SUCCESS
        raise UnprintableTransportError("private provider payload")

    client = AuditedLLMClient(
        execution=execution,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=fail_delivery,
        underlying_client=FakeOpenAIClient(response=provider_response()),
        **mock_audit_authority(),
    )
    with capture_logs() as records:
        response = client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])

    assert response.content == "Hello!"
    assert execution.last_record_call_kwargs["status"] == CallStatus.SUCCESS
    assert records == [
        {
            "event": "telemetry_emit_failed",
            "log_level": "warning",
            "error_type": "UnprintableTransportError",
            "run_id": "run-1",
            "state_id": "state-1",
            "operation_id": None,
            "call_type": "llm",
        }
    ]


@pytest.mark.parametrize("failure", [TypeError("broken callback"), KeyError("missing field")])
def test_telemetry_programming_errors_propagate_after_audit(failure: Exception) -> None:
    execution = FakeExecutionRepository()

    def fail_delivery(event: ExternalCallCompleted) -> None:
        execution.assert_recorded_once()
        raise failure

    client = AuditedLLMClient(
        execution=execution,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=fail_delivery,
        underlying_client=FakeOpenAIClient(response=provider_response()),
        **mock_audit_authority(),
    )
    with pytest.raises(type(failure)) as raised:
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])
    assert raised.value is failure


class TestLLMResponse:
    """Tests for LLMResponse dataclass."""

    def test_response_creation(self) -> None:
        """LLMResponse holds response data."""
        response = LLMResponse(
            content="Hello, world!",
            model="gpt-4",
            usage=TokenUsage.known(10, 5),
            latency_ms=150.0,
        )

        assert response.content == "Hello, world!"
        assert response.model == "gpt-4"
        assert response.usage == TokenUsage.known(10, 5)
        assert response.latency_ms == 150.0

    def test_total_tokens_property(self) -> None:
        """total_tokens sums prompt and completion tokens."""
        response = LLMResponse(
            content="test",
            model="gpt-4",
            usage=TokenUsage.known(10, 5),
        )

        assert response.total_tokens == 15

    def test_total_tokens_with_unknown_usage(self) -> None:
        """total_tokens returns None when usage is unknown."""
        response = LLMResponse(
            content="test",
            model="gpt-4",
            usage=TokenUsage.unknown(),
        )

        assert response.total_tokens is None

    def test_default_values(self) -> None:
        """LLMResponse has sensible defaults."""
        response = LLMResponse(content="test", model="gpt-4")

        assert response.usage == TokenUsage.unknown()
        assert response.latency_ms is None
        assert response.raw_response is None


class TestLLMClientErrors:
    """Tests for LLM client exceptions."""

    def test_llm_client_error_default_not_retryable(self) -> None:
        """LLMClientError is not retryable by default."""
        error = LLMClientError("Something went wrong")

        assert str(error) == "Something went wrong"
        assert error.retryable is False

    def test_llm_client_error_retryable_flag(self) -> None:
        """LLMClientError can be marked retryable."""
        error = LLMClientError("Temporary issue", retryable=True)

        assert error.retryable is True

    def test_rate_limit_error_always_retryable(self) -> None:
        """RateLimitError is always retryable."""
        error = RateLimitError("Rate limit exceeded")

        assert str(error) == "Rate limit exceeded"
        assert error.retryable is True


class TestAuditedLLMClient:
    """Tests for AuditedLLMClient."""

    def _create_mock_execution(self) -> FakeExecutionRepository:
        """Create an execution recorder fake."""
        return FakeExecutionRepository()

    def _create_mock_openai_client(
        self,
        *,
        content: str = "Hello!",
        model: str = "gpt-4",
        prompt_tokens: int = 10,
        completion_tokens: int = 5,
    ) -> FakeOpenAIClient:
        """Create an OpenAI-compatible client fake."""
        return FakeOpenAIClient(
            response=provider_response(
                content=content,
                model=model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
            )
        )

    def test_successful_call_records_to_audit_trail(self) -> None:
        """Successful LLM call is recorded to audit trail."""
        execution = self._create_mock_execution()
        openai_client = self._create_mock_openai_client()

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
            provider="openai",
        )

        response = client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        # Verify response
        assert response.content == "Hello!"
        assert response.model == "gpt-4"
        assert response.usage == TokenUsage.known(10, 5)
        assert response.latency_ms is not None and response.latency_ms > 0

        # Verify audit record
        execution.assert_recorded_once()
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["state_id"] == "state_123"
        assert call_kwargs["call_index"] == 0
        assert call_kwargs["call_type"] == CallType.LLM
        assert call_kwargs["status"] == CallStatus.SUCCESS
        assert call_kwargs["request_data"].to_dict()["model"] == "gpt-4"
        assert call_kwargs["request_data"].to_dict()["messages"] == [{"role": "user", "content": "Hello"}]
        assert call_kwargs["response_data"].to_dict()["content"] == "Hello!"
        assert call_kwargs["latency_ms"] > 0

    def test_chat_completion_audits_bytes_free_and_wires_openai_dialect(self) -> None:
        """The SDK sees wire form; the recorded LLMCallRequest sees audit form;
        image bytes appear in neither the audit row nor its string form."""
        from elspeth.contracts.chat_parts import ImagePart, TextPart

        execution = self._create_mock_execution()
        ordinary_content = "OCR line one\nline two\twith spaces and other base64: b3RoZXI="
        openai_client = self._create_mock_openai_client(content=ordinary_content)
        part = ImagePart.from_bytes(format="png", data=PNG_BYTES, blob_ref="a" * 64)
        msgs = [ChatMessage(role="user", content=(TextPart(text="t"), part))]

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
            provider="openai",
        )

        result = client.chat_completion(model="gpt-4", messages=msgs)
        assert result.content == ordinary_content

        sdk_messages = openai_client.single_create_kwargs()["messages"]
        assert sdk_messages[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")

        execution.assert_recorded_once()
        recorded = execution.last_record_call_kwargs["request_data"].to_dict()
        audit_content = recorded["messages"][0]["content"]
        assert audit_content[1] == part.audit_view()
        assert "base64" not in str(recorded)

    def test_telemetry_emits_token_id_when_configured(self) -> None:
        """Telemetry event should carry token_id when provided."""
        execution = self._create_mock_execution()
        openai_client = self._create_mock_openai_client()
        emitted_events: list[ExternalCallCompleted] = []

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: emitted_events.append(event),
            underlying_client=openai_client,
            token_id="tok-123",
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        assert len(emitted_events) == 1
        assert emitted_events[0].token_id == "tok-123"

    def test_telemetry_uses_none_token_id_when_unset(self) -> None:
        """Telemetry event should allow token_id=None when not provided."""
        execution = self._create_mock_execution()
        openai_client = self._create_mock_openai_client()
        emitted_events: list[ExternalCallCompleted] = []

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: emitted_events.append(event),
            underlying_client=openai_client,
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        assert len(emitted_events) == 1
        assert emitted_events[0].token_id is None

    def test_call_index_increments(self) -> None:
        """Each call gets a unique, incrementing call index."""
        execution = self._create_mock_execution()
        openai_client = self._create_mock_openai_client()

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        # Make multiple calls
        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="First")],
        )
        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Second")],
        )

        # Check call indices
        calls = execution.recorded_calls
        assert len(calls) == 2
        assert calls[0]["call_index"] == 0
        assert calls[1]["call_index"] == 1

    def test_failed_call_records_error(self) -> None:
        """Raw provider detail never leaves the client — recorded AND raised text are static.

        Callers persist caught exception text into transform_errors.error_details_json
        (elspeth-5d17bcff15), so the raised message must be as audit-safe as the
        recorded one. The original exception stays reachable via __cause__ for
        in-process diagnostics.
        """
        execution = self._create_mock_execution()
        provider_detail = (
            "API connection failed at https://provider.invalid/v1 "
            "arn:aws:bedrock:ap-southeast-2:123456789012:model/private request-id=secret-request-marker"
        )
        openai_client = FakeOpenAIClient(exception=Exception(provider_detail))

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        with pytest.raises(LLMClientError) as exc_info:
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        assert str(exc_info.value) == "LLM provider request failed"
        assert isinstance(exc_info.value.__cause__, Exception)
        assert provider_detail in str(exc_info.value.__cause__)

        # Verify error was recorded
        execution.assert_recorded_once()
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["error"].type == "Exception"
        assert call_kwargs["error"].message == "LLM provider request failed"
        for marker in ("provider.invalid", "arn:aws:bedrock", "secret-request-marker"):
            assert marker not in call_kwargs["error"].message
            assert marker not in str(exc_info.value)
        assert call_kwargs["error"].retryable is False

    def test_missing_usage_attribute_still_records_call(self) -> None:
        """A success response lacking .usage records an ERROR call, never vanishes.

        An OpenAI-compatible provider whose response omits .usage would otherwise
        raise AttributeError on the success path BEFORE any guarded region, with no
        Landscape record despite tokens being consumed — a call-index gap that
        violates the file's own policy (plugins review Batch 4 item 1).
        """
        execution = self._create_mock_execution()
        response = ProviderResponseWithoutUsage(
            choices=[ProviderChoice(message=ProviderMessage("Hello!"))],
            model="gpt-4",
            raw_response={"id": "resp_123"},
        )
        openai_client = FakeOpenAIClient(response=response)

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        with pytest.raises(LLMClientError):
            client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hi")])

        execution.assert_recorded_once()
        assert execution.last_record_call_kwargs["status"] == CallStatus.ERROR

    def test_rate_limit_error_marked_retryable(self) -> None:
        """Rate limit errors are marked as retryable."""
        execution = self._create_mock_execution()
        openai_client = FakeOpenAIClient(exception=Exception("Rate limit exceeded (429)"))

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        with pytest.raises(RateLimitError):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        # Verify error was recorded with retryable=True
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["error"].retryable is True

    def test_rate_limit_detected_by_keyword(self) -> None:
        """Rate limit is detected by 'rate' keyword in error."""
        execution = self._create_mock_execution()
        openai_client = FakeOpenAIClient(exception=Exception("You have exceeded your rate limit"))

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        with pytest.raises(RateLimitError):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

    def test_non_rate_substring_does_not_raise_rate_limit_error(self) -> None:
        """Errors like 'enumerate' should not be misclassified as rate limit."""
        execution = self._create_mock_execution()
        openai_client = FakeOpenAIClient(exception=Exception("400 Bad Request: enumerate at least one item"))

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        with pytest.raises(LLMClientError) as exc_info:
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        assert type(exc_info.value) is LLMClientError
        assert exc_info.value.retryable is False
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["error"].retryable is False

    def test_temperature_and_max_tokens_recorded(self) -> None:
        """Temperature and max_tokens are recorded in request."""
        execution = self._create_mock_execution()
        openai_client = self._create_mock_openai_client()

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
            temperature=0.7,
            max_tokens=100,
        )

        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["request_data"].to_dict()["temperature"] == 0.7
        assert call_kwargs["request_data"].to_dict()["max_tokens"] == 100

    def test_max_tokens_param_renames_the_wire_and_audit_key(self) -> None:
        """A provider that requires max_completion_tokens sends and records that name."""
        execution = self._create_mock_execution()
        openai_client = self._create_mock_openai_client()

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
            provider="azure",
            max_tokens_param="max_completion_tokens",
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
            max_tokens=100,
        )

        sdk_kwargs = openai_client.single_create_kwargs()
        assert sdk_kwargs["max_completion_tokens"] == 100
        assert "max_tokens" not in sdk_kwargs
        recorded = execution.last_record_call_kwargs["request_data"].to_dict()
        assert recorded["max_completion_tokens"] == 100
        assert "max_tokens" not in recorded

    def test_temperature_none_is_omitted_from_wire_and_audit(self) -> None:
        """temperature=None means provider default: not sent, and not recorded as 0.0."""
        execution = self._create_mock_execution()
        openai_client = self._create_mock_openai_client()

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
            temperature=None,
        )

        assert "temperature" not in openai_client.single_create_kwargs()
        assert "temperature" not in execution.last_record_call_kwargs["request_data"].to_dict()

    def test_provider_recorded_in_request(self) -> None:
        """Provider name is recorded in request data."""
        execution = self._create_mock_execution()
        openai_client = self._create_mock_openai_client()

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
            provider="azure",
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["request_data"].to_dict()["provider"] == "azure"

    def test_extra_kwargs_passed_to_client(self) -> None:
        """Extra kwargs are passed to underlying client and recorded."""
        execution = self._create_mock_execution()
        openai_client = self._create_mock_openai_client()

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
            top_p=0.9,
            presence_penalty=0.5,
        )

        # Verify extra kwargs were passed to underlying client
        create_kwargs = openai_client.single_create_kwargs()
        assert create_kwargs["top_p"] == 0.9
        assert create_kwargs["presence_penalty"] == 0.5

        # Verify extra kwargs were recorded
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["request_data"].to_dict()["top_p"] == 0.9
        assert call_kwargs["request_data"].to_dict()["presence_penalty"] == 0.5

    # NOTE: test_response_without_model_dump was removed because we require
    # openai>=2.15 which guarantees model_dump() exists on all responses.
    # Per CONTRIBUTING.md §Code Standards - no backwards compatibility code.

    def test_null_content_raises_content_policy_error(self) -> None:
        """None content from LLM raises ContentPolicyError — not fabricated to "".

        The OpenAI API returns content=None when the model refuses (content
        filtering). Previously this was fabricated to "" via `or ""`, hiding
        the refusal from the audit trail.
        """
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content=None,
                completion_tokens=0,
                finish_reason="content_filter",
                raw_response={},
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        with pytest.raises(ContentPolicyError):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

    def test_full_raw_response_recorded_in_audit_trail(self) -> None:
        """Full raw_response from model_dump() is recorded in audit trail.

        This ensures audit completeness per docs/release/guarantees.md
        §4.1 Call Recording: request and response are both recorded in full.
        """
        execution = self._create_mock_execution()

        # Create a realistic OpenAI response with all fields
        full_response = {
            "id": "chatcmpl-abc123",
            "object": "chat.completion",
            "created": 1699500000,
            "model": "gpt-4-0613",
            "system_fingerprint": "fp_44709d6fcb",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "Hello!",
                        "tool_calls": None,
                    },
                    "logprobs": None,
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
            },
        }

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content="Hello!",
                model="gpt-4-0613",
                prompt_tokens=10,
                completion_tokens=5,
                raw_response=full_response,
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        # Verify raw_response is recorded in audit trail
        call_kwargs = execution.last_record_call_kwargs
        response_data = call_kwargs["response_data"].to_dict()

        # Summary fields still present for convenience
        assert response_data["content"] == "Hello!"
        assert response_data["model"] == "gpt-4-0613"
        assert response_data["usage"] == {"prompt_tokens": 10, "completion_tokens": 5}

        # Full raw_response now also recorded
        assert response_data["raw_response"] == full_response
        assert response_data["raw_response"]["id"] == "chatcmpl-abc123"
        assert response_data["raw_response"]["system_fingerprint"] == "fp_44709d6fcb"
        assert response_data["raw_response"]["choices"][0]["finish_reason"] == "stop"

    def test_multiple_choices_preserved_in_raw_response(self) -> None:
        """Multiple choices (n>1) are preserved in raw_response."""
        execution = self._create_mock_execution()

        # Response with multiple choices
        full_response = {
            "id": "chatcmpl-multi",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Option A"},
                    "finish_reason": "stop",
                },
                {
                    "index": 1,
                    "message": {"role": "assistant", "content": "Option B"},
                    "finish_reason": "stop",
                },
                {
                    "index": 2,
                    "message": {"role": "assistant", "content": "Option C"},
                    "finish_reason": "length",
                },
            ],
            "model": "gpt-4",
            "usage": {"prompt_tokens": 10, "completion_tokens": 30, "total_tokens": 40},
        }

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content="Option A",
                prompt_tokens=10,
                completion_tokens=30,
                raw_response=full_response,
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Give me options")],
        )

        # Verify all choices are preserved in raw_response
        call_kwargs = execution.last_record_call_kwargs
        raw_response = call_kwargs["response_data"].to_dict()["raw_response"]

        assert len(raw_response["choices"]) == 3
        assert raw_response["choices"][0]["message"]["content"] == "Option A"
        assert raw_response["choices"][1]["message"]["content"] == "Option B"
        assert raw_response["choices"][2]["message"]["content"] == "Option C"
        assert raw_response["choices"][2]["finish_reason"] == "length"

    def test_tool_calls_raises_error_and_records_audit(self) -> None:
        """Tool calls response raises LLMClientError and records ERROR in audit trail.

        ELSPETH does not support tool_calls — a provider returning tool_calls
        must be recorded as ERROR (not fabricated to SUCCESS with content="").
        The raw response is preserved so the audit trail shows what the provider
        actually returned.
        """
        execution = self._create_mock_execution()

        full_response = {
            "id": "chatcmpl-tools",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_abc123",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"location": "London"}',
                                },
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "model": "gpt-4",
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
        }

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content=None,
                prompt_tokens=50,
                completion_tokens=20,
                finish_reason="tool_calls",
                raw_response=full_response,
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        with pytest.raises(LLMClientError, match=r"tool_calls response.*not supported"):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="What's the weather?")],
            )

        # Verify ERROR call recorded in audit trail (not dropped)
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["error"].type == "MalformedGenerationError"

        # Verify raw response preserved for audit
        raw_response = call_kwargs["response_data"].to_dict()["raw_response"]
        assert raw_response["choices"][0]["finish_reason"] == "tool_calls"
        tool_calls = raw_response["choices"][0]["message"]["tool_calls"]
        assert len(tool_calls) == 1
        assert tool_calls[0]["function"]["name"] == "get_weather"

    # NOTE: test_raw_response_none_when_model_dump_unavailable was removed because
    # we require openai>=2.15 which guarantees model_dump() exists on all responses.
    # Per CONTRIBUTING.md §Code Standards - no backwards compatibility code.

    def test_successful_call_with_missing_usage(self) -> None:
        """LLM call succeeds when provider returns no usage data.

        Some LLM providers/modes (streaming, certain Azure configs) omit
        usage data entirely. The client should record this as SUCCESS
        with an empty usage dict, not crash with AttributeError.
        """
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content="Hello, I'm working!",
                usage=None,
                raw_response={"id": "resp_no_usage"},
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_123",
            run_id="run_abc",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        result = client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        # Call should succeed (not crash)
        assert result.content == "Hello, I'm working!"
        assert result.model == "gpt-4"
        assert result.usage == TokenUsage.unknown()  # Unknown, not crash

        # Audit trail should record SUCCESS with empty usage
        execution.assert_recorded_once()
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.SUCCESS
        assert call_kwargs["response_data"].to_dict()["content"] == "Hello, I'm working!"
        assert call_kwargs["response_data"].to_dict()["usage"] == {}

    def test_success_path_preserves_aggregate_only_usage(self) -> None:
        """Aggregate-only provider usage must not crash before audit recording."""
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content="Hello, aggregate usage!",
                usage=SimpleNamespace(total_tokens=15),
                raw_response={"id": "resp_total_only", "usage": {"total_tokens": 15}},
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_aggregate",
            run_id="run_aggregate",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        result = client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        assert result.content == "Hello, aggregate usage!"
        assert result.usage.prompt_tokens is None
        assert result.usage.completion_tokens is None
        assert result.usage.total_tokens == 15

        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.SUCCESS
        assert call_kwargs["response_data"].to_dict()["usage"] == {"total_tokens": 15}

    def test_empty_choices_preserves_aggregate_only_usage_in_error_record(self) -> None:
        """Malformed responses with total-only usage must still record the call."""
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=empty_choices_response(
                usage=SimpleNamespace(total_tokens=15),
                raw_response={"id": "resp_empty_total_only", "usage": {"total_tokens": 15}},
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_empty_choices",
            run_id="run_empty_choices",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        with pytest.raises(LLMClientError, match="empty choices"):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["response_data"].to_dict()["usage"] == {"total_tokens": 15}

    def test_invalid_provider_model_records_error_with_raw_response(self) -> None:
        """Missing provider model must be rejected before success is recorded."""
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content="Hello!",
                model=None,
                raw_response={"id": "resp_bad_model", "model": None},
            )
        )

        emitted_events: list[ExternalCallCompleted] = []
        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_bad_model",
            run_id="run_bad_model",
            telemetry_emit=lambda event: emitted_events.append(event),
            underlying_client=openai_client,
        )

        with pytest.raises(LLMClientError, match="model"):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["error"].type == "MalformedResponseError"
        assert "model" in call_kwargs["error"].message.lower()
        assert call_kwargs["response_data"].to_dict()["model"] is None

        assert len(emitted_events) == 1
        assert emitted_events[0].status == CallStatus.ERROR
        assert emitted_events[0].response_payload is not None

    def test_non_string_content_records_raw_response_payload(self) -> None:
        """Non-string content must preserve the provider payload for audit."""
        execution = self._create_mock_execution()

        raw_response = {
            "id": "resp_non_string_content",
            "choices": [{"message": {"content": ["part1", "part2"]}, "finish_reason": "stop"}],
        }

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content=["part1", "part2"],
                raw_response=raw_response,
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_non_string_content",
            run_id="run_non_string_content",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        with pytest.raises(LLMClientError, match="expected str"):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["response_data"] is not None
        assert call_kwargs["response_data"].to_dict()["choices"][0]["message"]["content"] == ["part1", "part2"]


class TestBug4_1_ContentExtractionRecordsBeforeReraising:
    """B4.1: content/finish_reason extraction must record the call before re-raising.

    Operator decision (2026-06-14): a missing .message/.content or
    .finish_reason on the success path is an audit gap -- the LLM call
    consumed a call_index and provider tokens, so it MUST appear in the
    audit trail. The call is recorded as ERROR (with the raw response
    captured) and then LLMClientError is re-raised, giving callers a typed
    boundary error consistent with every other failure branch in this method.

    This supersedes the prior Bug-4.6 doctrine (direct AttributeError crash,
    no record) which was tested in TestBug4_6_SuccessPathOutsideTryExcept.
    That class has been renamed here to reflect B4.1 (2026-06-14).
    """

    @staticmethod
    def _create_mock_execution() -> FakeExecutionRepository:
        return FakeExecutionRepository()

    @pytest.mark.parametrize("field_name,value", [("model", None), ("choices", 1), ("choices", {"unexpected": 1}), ("choices", "bad")])
    def test_malformed_sdk_envelope_is_audited(self, field_name: str, value: object) -> None:
        from openai.types.chat import ChatCompletion

        payload: dict[str, Any] = {
            "id": "azure-response",
            "model": "gpt-4o",
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop", "index": 0}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }
        if value is None:
            del payload[field_name]
        else:
            payload[field_name] = value
        response = ChatCompletion.model_construct(**payload)
        execution = self._create_mock_execution()
        events: list[ExternalCallCompleted] = []
        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_azure_malformed",
            run_id="run_azure_malformed",
            telemetry_emit=events.append,
            underlying_client=FakeOpenAIClient(response=response),
            provider="azure",
        )
        with pytest.raises(LLMClientError) as exc_info:
            client.chat_completion(model="deployment", messages=[ChatMessage(role="user", content="hello")])
        assert exc_info.value.retryable is True
        execution.assert_recorded_once()
        assert execution.last_record_call_kwargs["status"] == CallStatus.ERROR
        assert execution.last_record_call_kwargs["token_usage"].total_tokens == 4
        assert len(events) == 1
        assert events[0].status == CallStatus.ERROR

    def test_content_extraction_failure_records_call_before_raising(self) -> None:
        """Missing .content on success path: call recorded as ERROR, LLMClientError raised.

        B4.1 (supersedes Bug-4.6): if response.choices[0].message has no 'content'
        attribute (AttributeError at the Tier-3 boundary), the implementation must:
          1. Record the call as ERROR in the audit trail (record_call called once).
          2. Re-raise as LLMClientError (not AttributeError) so callers get a typed
             boundary error consistent with all other failure branches.
          3. Preserve raw_response in response_data so audit completeness is maintained.

        Prior doctrine (Bug-4.6): AttributeError propagated directly with NO record_call,
        creating an unexplained audit gap. Superseded by operator decision 2026-06-14.
        """
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                message=MessageWithoutContent(),
                raw_response={"id": "resp_test"},
            )
        )

        emitted_events: list[ExternalCallCompleted] = []
        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_b41",
            run_id="run_b41",
            telemetry_emit=lambda event: emitted_events.append(event),
            underlying_client=openai_client,
        )

        # B4.1: must raise LLMClientError (typed boundary error), NOT AttributeError
        with pytest.raises(LLMClientError):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        # The call MUST be recorded despite the AttributeError -- audit integrity
        execution.assert_recorded_once()
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["call_type"] == CallType.LLM
        assert call_kwargs["state_id"] == "state_b41"
        # Error must be present, retryable, and name the failure
        assert call_kwargs["error"] is not None
        assert call_kwargs["error"].retryable is True
        assert call_kwargs["error"].message  # non-empty description
        # Raw response must be captured so audit has evidence of what was returned
        assert call_kwargs["response_data"] is not None

    def test_content_extraction_failure_emits_telemetry_before_raising(self) -> None:
        """Missing .content must emit ExternalCallCompleted(ERROR) before re-raising.

        B4.1: telemetry dashboards need the ExternalCallCompleted event to avoid
        undercounting content-extraction failures alongside the other error branches
        (elspeth-a960d22540).
        """
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                message=MessageWithoutContent(),
                raw_response={"id": "resp_telemetry_b41"},
            )
        )

        emitted_events: list[ExternalCallCompleted] = []
        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_b41_tel",
            run_id="run_b41_tel",
            telemetry_emit=lambda event: emitted_events.append(event),
            underlying_client=openai_client,
        )

        with pytest.raises(LLMClientError):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        # Exactly one ExternalCallCompleted emitted with ERROR status
        assert len(emitted_events) == 1
        event = emitted_events[0]
        assert event.status == CallStatus.ERROR
        assert event.call_type == CallType.LLM
        assert event.state_id == "state_b41_tel"
        assert event.run_id == "run_b41_tel"


class TestContentFabrication:
    """Null content from LLM must raise, not fabricate empty string.

    The OpenAI API returns content=None when the model refuses to respond
    (content filtering). `content or ""` conflates None (refused) with ""
    (legitimately empty), fabricating data in the audit trail.
    """

    @staticmethod
    def _create_mock_execution() -> FakeExecutionRepository:
        return FakeExecutionRepository()

    @staticmethod
    def _create_client(execution: FakeExecutionRepository, openai_client: FakeOpenAIClient) -> AuditedLLMClient:
        return AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_fab",
            run_id="run_fab",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

    def test_null_content_raises_content_policy_error(self) -> None:
        """content=None from LLM must raise ContentPolicyError, not fabricate ""."""
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content=None,
                completion_tokens=0,
                finish_reason="content_filter",
                raw_response={"id": "resp_null"},
            )
        )

        client = self._create_client(execution, openai_client)

        with pytest.raises(ContentPolicyError):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

    def test_null_content_records_call_before_raising(self) -> None:
        """Null-content responses must be recorded in audit trail before raising.

        The LLM call actually happened — the provider responded with content=None
        (content-filtered). The audit trail must record this call so operators can
        see why the call failed and there are no unexplained call-index gaps.
        """
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content=None,
                completion_tokens=0,
                finish_reason="content_filter",
                raw_response={"id": "resp_null", "choices": [{"message": {"content": None}, "finish_reason": "content_filter"}]},
            )
        )

        client = self._create_client(execution, openai_client)

        with pytest.raises(ContentPolicyError):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        # The call MUST be recorded despite raising ContentPolicyError
        execution.assert_recorded_once()
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["state_id"] == "state_fab"
        assert call_kwargs["call_type"] == CallType.LLM
        # Error records the content-filter classification the call raised
        assert call_kwargs["error"] is not None
        assert call_kwargs["error"].type == "FilteredCompletionError"
        assert call_kwargs["error"].category == "content_policy"
        assert "filtered" in call_kwargs["error"].message
        assert call_kwargs["error"].retryable is False
        # Response data should still be recorded for audit completeness
        assert call_kwargs["response_data"] is not None

    def test_null_content_emits_telemetry_before_raising(self) -> None:
        """Null-content responses must emit ExternalCallCompleted telemetry.

        The audit trail records the call, but telemetry dashboards also need
        the event to avoid undercounting content-filtered failures.
        """
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content=None,
                completion_tokens=0,
                finish_reason="content_filter",
                raw_response={"id": "resp_null", "choices": [{"message": {"content": None}, "finish_reason": "content_filter"}]},
            )
        )

        emitted_events: list[ExternalCallCompleted] = []
        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_fab",
            run_id="run_fab",
            telemetry_emit=lambda event: emitted_events.append(event),
            underlying_client=openai_client,
        )

        with pytest.raises(ContentPolicyError):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        assert len(emitted_events) == 1
        event = emitted_events[0]
        assert event.status == CallStatus.ERROR
        assert event.call_type == CallType.LLM
        assert event.state_id == "state_fab"
        assert event.run_id == "run_fab"
        # Unlike SDK errors, null-content has response data (HTTP call succeeded)
        assert event.response_hash is not None
        assert event.response_payload is not None
        assert event.token_usage is not None

    def test_empty_choices_raises_error_and_records_audit(self) -> None:
        """Empty choices array must raise AND record ERROR in audit trail.

        The LLM call happened (consuming call_index and tokens), so the
        audit trail must reflect it — raising without recording creates
        an unexplained audit gap.
        """
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=empty_choices_response(
                usage=ProviderUsage(prompt_tokens=10, completion_tokens=0),
                raw_response={"id": "resp_empty"},
            )
        )

        client = self._create_client(execution, openai_client)

        with pytest.raises(LLMClientError, match="empty choices"):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        # Verify ERROR call recorded in audit trail (not dropped)
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["error"].type == "EmptyChoicesError"

    def test_empty_string_content_is_recorded_as_its_classified_error(self) -> None:
        """content="" is an empty completion: recorded ERROR with its classification, never SUCCESS (#123)."""
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content="",
                completion_tokens=0,
                raw_response={"id": "resp_empty_str"},
            )
        )

        client = self._create_client(execution, openai_client)

        with pytest.raises(MalformedGenerationError, match="without an explicit refusal"):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )
        execution.assert_recorded_once()
        call_kwargs = execution.last_record_call_kwargs
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["error"].type == "MalformedGenerationError"
        assert call_kwargs["error"].category == "response_processing"
        assert call_kwargs["response_data"].content == ""


class TestModelDumpFailureRecordsCall:
    """Regression: model_dump() failure must still record the LLM call.

    Bug: If response.model_dump() raises during success-path processing,
    record_call(SUCCESS) never fires and the audit trail has no evidence
    that tokens were consumed.
    """

    @staticmethod
    def _create_mock_execution() -> FakeExecutionRepository:
        return FakeExecutionRepository()

    def test_model_dump_failure_records_error_call(self) -> None:
        """When model_dump() raises, an ERROR call must be recorded."""
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content="Hello!",
                model_dump_error=TypeError("Unserializable field"),
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_dump_fail",
            run_id="run_dump_fail",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        with pytest.raises(LLMClientError, match="serialize"):
            client.chat_completion(
                model="gpt-4",
                messages=[ChatMessage(role="user", content="Hello")],
            )

        # The critical assertion: record_call was invoked despite the failure
        execution.assert_recorded_once()
        assert execution.last_record_call_kwargs["status"] == CallStatus.ERROR


class TestTier3UsageBoundary:
    """Bug: TokenUsage.known() used on Tier 3 response.usage fields.

    LLM providers return usage data as Tier 3 external data. Fields like
    prompt_tokens/completion_tokens may be floats, non-finite, or non-int.
    TokenUsage.known() trusts values implicitly — from_dict() must be used
    at the Tier 3 boundary instead.
    """

    @staticmethod
    def _create_mock_execution() -> FakeExecutionRepository:
        return FakeExecutionRepository()

    def test_float_usage_values_coerced_via_from_dict(self) -> None:
        """Float token counts from provider must be coerced to None, not crash."""
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content="Response text",
                prompt_tokens=10.5,
                completion_tokens=20.7,
                raw_response={"id": "resp_float_usage"},
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_float",
            run_id="run_float",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        result = client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        # Float values should be coerced to None (unknown), not passed through
        assert result.usage.prompt_tokens is None
        assert result.usage.completion_tokens is None

    def test_bool_usage_values_rejected_as_invalid_by_from_dict(self) -> None:
        """Bool token counts must be rejected as invalid (bool is subclass of int but not a valid count)."""
        execution = self._create_mock_execution()

        openai_client = FakeOpenAIClient(
            response=provider_response(
                content="Response text",
                prompt_tokens=True,
                completion_tokens=False,
                raw_response={"id": "resp_bool_usage"},
            )
        )

        client = AuditedLLMClient(
            **mock_audit_authority(),
            execution=execution,
            state_id="state_bool",
            run_id="run_bool",
            telemetry_emit=lambda event: None,
            underlying_client=openai_client,
        )

        result = client.chat_completion(
            model="gpt-4",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        # Bool values should be rejected by from_dict
        assert result.usage.prompt_tokens is None
        assert result.usage.completion_tokens is None


def test_quota_refusal_precedes_provider_dispatch() -> None:
    execution = FakeExecutionRepository()
    provider = FakeOpenAIClient(response=provider_response())
    completions: list[None] = []

    def refuse() -> str:
        raise RuntimeError("quota exhausted")

    client = AuditedLLMClient(
        execution=execution,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda event: None,
        underlying_client=provider,
        llm_call_governance=LLMCallGovernance(refuse, lambda attempt, call_id: completions.append(None)),
        **mock_audit_authority(),
    )
    with pytest.raises(RuntimeError, match="quota exhausted"):
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="hello")])
    assert provider.create_calls == []
    assert execution.recorded_calls == []
    assert completions == []


@pytest.mark.parametrize("provider_fails", [False, True])
def test_each_attempt_accounts_once_after_its_audit_outcome(provider_fails: bool) -> None:
    execution = FakeExecutionRepository()
    provider = (
        FakeOpenAIClient(exception=RuntimeError("network failure")) if provider_fails else FakeOpenAIClient(response=provider_response())
    )
    observed: list[tuple[str, int]] = []

    def admit() -> str:
        observed.append(("before", len(execution.recorded_calls)))
        return f"attempt-{len(execution.recorded_calls) + 1}"

    def settle(attempt: str, call_id: str) -> None:
        assert attempt == f"attempt-{len(execution.recorded_calls)}"
        assert call_id == attempt
        observed.append(("after", len(execution.recorded_calls)))

    governance = LLMCallGovernance(before_call=admit, after_call=settle)
    client = AuditedLLMClient(
        execution=execution,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda event: None,
        underlying_client=provider,
        llm_call_governance=governance,
        **mock_audit_authority(),
    )
    for _attempt in range(2):
        if provider_fails:
            with pytest.raises(LLMClientError):
                client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="hello")])
        else:
            client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="hello")])
    assert observed == [("before", 0), ("after", 1), ("before", 1), ("after", 2)]
    assert len(provider.create_calls) == 2
    assert [record["call_index"] for record in execution.recorded_calls] == [0, 1]
    assert [record["call_id"] for record in execution.recorded_calls] == ["attempt-1", "attempt-2"]
    assert execution.recorded_calls[-1]["token_usage"] == (TokenUsage.unknown() if provider_fails else TokenUsage.known(10, 5))


def test_accounting_hook_failure_propagates_after_successful_audit() -> None:
    execution = FakeExecutionRepository()
    provider = FakeOpenAIClient(response=provider_response())

    def fail_accounting(attempt: str, call_id: str) -> None:
        assert len(execution.recorded_calls) == 1
        raise RuntimeError("ledger unavailable")

    client = AuditedLLMClient(
        execution=execution,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda event: None,
        underlying_client=provider,
        llm_call_governance=LLMCallGovernance(lambda: "attempt", fail_accounting),
        **mock_audit_authority(),
    )
    with pytest.raises(RuntimeError, match="ledger unavailable"):
        client.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="hello")])
    assert len(provider.create_calls) == 1
    assert execution.recorded_calls[0]["status"] is CallStatus.SUCCESS
