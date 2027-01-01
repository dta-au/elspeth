# tests/unit/plugins/llm/test_provider_openrouter.py
"""Tests for OpenRouterLLMProvider."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock, patch

import httpx
import pytest

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.call_mode import ReplayCallEvidence
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.plugins.infrastructure.clients.llm import (
    ContentPolicyError,
    ContextLengthError,
    EmptyCompletionError,
    FilteredCompletionError,
    LLMClientError,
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
from elspeth.plugins.transforms.llm.providers.openrouter import (
    OpenRouterLLMProvider,
    _validate_chat_completion_response,
)
from tests.fixtures.call_dispatch import begin_recording

if TYPE_CHECKING:
    from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient


# Mock-only authority: these providers use FakeAuditRecorder, never a database.
_LEADER_TOKEN = CoordinationToken(run_id="run-1", worker_id="leader-1", leader_epoch=1)
_MEMBER_TOKEN = _LEADER_TOKEN.membership
_WORK_ITEM = Mock(spec=TokenWorkItem)


def test_replay_mode_reaches_openrouter_http_transport() -> None:
    session = SimpleNamespace(mode=RunMode.REPLAY)
    api_key = "openrouter-replay-key-123456"
    provider = OpenRouterLLMProvider(
        api_key=api_key,
        recorder=FakeAuditRecorder(),
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
        call_mode_session=session,
    )
    with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient") as transport:
        provider._get_http_client(LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN))
    assert transport.call_args.kwargs["call_mode_session"] is session
    assert transport.call_args.kwargs["known_sent_values"].replaced_text(api_key) == REDACTED_CREDENTIAL_TEXT


@pytest.mark.parametrize("latency,wait", [(None, None), (0.0, 0.0), (125.0, 2500.0)])
def test_replay_semantic_llm_record_binds_source_call(latency: float | None, wait: float | None) -> None:
    response = RawCallPayload({"content": "answer"})

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            assert kwargs["call_type"] is CallType.LLM
            return ReplayCallEvidence(
                source_call_id="original-semantic-call",
                status=CallStatus.SUCCESS,
                response_data=response.to_dict(),
                error_data=None,
                latency_ms=latency,
                limiter_wait_ms=wait,
            )

    recorder = FakeAuditRecorder()
    parent = LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN)
    parent.record_call(
        recorder,
        call_index=0,
        call_type=CallType.LLM,
        status=CallStatus.SUCCESS,
        request_data=RawCallPayload({"model": "gpt-4"}),
        response_data=response,
        call_mode_session=ReplaySession(),
        latency_ms=42.0,
        limiter_wait_ms=3.0,
    )

    [recorded] = recorder.operation_calls
    assert recorded["source_call_id"] == "original-semantic-call"
    assert (recorded["latency_ms"], recorded["limiter_wait_ms"]) == (latency, wait)


def test_replay_semantic_llm_record_accepts_frozen_nested_response() -> None:
    response = RawCallPayload({"content": "answer", "raw_response": {"choices": [{"message": {"content": "answer"}}]}})

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source-call", CallStatus.SUCCESS, response.to_dict(), None, 1.0)

    recorder = FakeAuditRecorder()
    LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN).record_call(
        recorder,
        call_index=0,
        call_type=CallType.LLM,
        status=CallStatus.SUCCESS,
        request_data=RawCallPayload({"model": "gpt-4"}),
        response_data=response,
        call_mode_session=ReplaySession(),
    )

    assert recorder.operation_calls[0]["source_call_id"] == "source-call"


def test_replay_semantic_llm_row_record_keeps_claim_authority() -> None:
    response = RawCallPayload({"content": "answer"})

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            assert kwargs["current_state_id"] == "state-1"
            return ReplayCallEvidence(
                source_call_id="original-row-call",
                status=CallStatus.SUCCESS,
                response_data=response.to_dict(),
                error_data=None,
                latency_ms=12.5,
                limiter_wait_ms=25.0,
            )

    recorder = FakeAuditRecorder()
    parent = LLMAuditParent.for_row(state_id="state-1", token_id="token-1", member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM)
    parent.record_call(
        recorder,
        call_index=0,
        call_type=CallType.LLM,
        status=CallStatus.SUCCESS,
        request_data=RawCallPayload({"model": "gpt-4"}),
        response_data=response,
        call_mode_session=ReplaySession(),
    )

    recorded = recorder.calls[0]
    assert recorded["source_call_id"] == "original-row-call"
    assert (recorded["latency_ms"], recorded["limiter_wait_ms"]) == (12.5, 25.0)
    assert recorded["member_token"] is _MEMBER_TOKEN
    assert recorded["work_item"] is _WORK_ITEM


def test_verify_semantic_llm_record_is_admitted_before_audit_and_compared_after() -> None:
    recorder = FakeAuditRecorder()
    request = RawCallPayload({"model": "gpt-4"})
    response = RawCallPayload({"content": "answer"})
    events: list[str] = []

    class VerifySession:
        mode = RunMode.VERIFY

        def admit_verify_call(self, **kwargs: Any) -> str:
            assert kwargs["request_data"] == request.to_dict()
            assert recorder.operation_calls == []
            events.append("admit")
            return "source-call"

        def verify_call(self, **kwargs: Any) -> SimpleNamespace:
            assert len(recorder.operation_calls) == 1
            assert kwargs["live_response_data"] == response.to_dict()
            events.append("verify")
            return SimpleNamespace(is_match=True)

    parent = LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN)
    parent.record_call(
        recorder,
        call_index=0,
        call_type=CallType.LLM,
        status=CallStatus.SUCCESS,
        request_data=request,
        response_data=response,
        call_mode_session=VerifySession(),
    )

    assert events == ["admit", "verify"]


@pytest.mark.parametrize("source_problem", ["missing", "ambiguous"])
def test_verify_semantic_request_preflight_refuses_egress(source_problem: str) -> None:
    class VerifySession:
        mode = RunMode.VERIFY

        def preflight_verify_request(self, **kwargs: Any) -> str:
            assert kwargs["call_type"] is CallType.LLM
            assert kwargs["request_data"]["model"] == "gpt-4"
            raise AuditIntegrityError(f"Source request is {source_problem}")

    recorder = FakeAuditRecorder()
    provider = OpenRouterLLMProvider(
        api_key="test-key",
        recorder=recorder,
        run_id="run-1",
        telemetry_emit=FakeTelemetryEmit(),
        call_mode_session=VerifySession(),
    )
    with (
        patch.object(provider, "_get_http_client", side_effect=AssertionError("HTTP must not be constructed")) as transport,
        pytest.raises(AuditIntegrityError, match=source_problem),
    ):
        provider.execute_query(
            [ChatMessage(role="user", content="hello")],
            model="gpt-4",
            temperature=0.0,
            max_tokens=32,
            audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN),
        )

    transport.assert_not_called()
    assert recorder.operation_calls == []


@dataclass
class FakeAuditRecorder:
    call_indexes: list[int] = field(default_factory=list)
    allocated_state_ids: list[str | None] = field(default_factory=list)
    allocated_operation_ids: list[str] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    operation_calls: list[dict[str, Any]] = field(default_factory=list)

    def allocate_call_index(self, state_id: str | None, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        self.allocated_state_ids.append(state_id)
        if self.call_indexes:
            return self.call_indexes.pop(0)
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


@dataclass
class FakeTelemetryEmit:
    events: list[Any] = field(default_factory=list)

    def __call__(self, event: Any) -> None:
        self.events.append(event)


@dataclass(frozen=True)
class HTTPPostCall:
    url: str
    kwargs: dict[str, Any]


@dataclass
class FakeHTTPClient:
    response: httpx.Response | None = None
    error: BaseException | None = None
    post_calls: list[HTTPPostCall] = field(default_factory=list)
    closed: bool = False
    close_error: BaseException | None = None
    close_calls: int = 0

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        self.post_calls.append(HTTPPostCall(url=url, kwargs=dict(kwargs)))
        if self.error is not None:
            raise self.error
        if self.response is None:
            raise AssertionError("FakeHTTPClient.response must be set before post()")
        return self.response

    @contextmanager
    def stream(self, method: str, url: str, **kwargs: Any) -> Iterator[httpx.Response]:
        assert method == "POST"
        response = self.post(url, **kwargs)
        try:
            yield response
        finally:
            response.close()

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        if self.close_error is not None:
            raise self.close_error

    @property
    def last_post(self) -> HTTPPostCall:
        assert self.post_calls
        return self.post_calls[-1]


@contextmanager
def _provider_http_client(provider: OpenRouterLLMProvider, http_client: FakeHTTPClient) -> Iterator[None]:
    original_get = provider._get_http_client
    original_release = provider._release_http_client

    def get_http_client(audit_parent: LLMAuditParent) -> FakeHTTPClient:
        _ = audit_parent
        return http_client

    def release_http_client(
        cache_key: str,
        *,
        on_close_error: Any = None,
    ) -> None:
        _ = cache_key, on_close_error

    provider._get_http_client = get_http_client  # type: ignore[method-assign]
    provider._release_http_client = release_http_client  # type: ignore[method-assign]
    try:
        yield
    finally:
        provider._get_http_client = original_get  # type: ignore[method-assign]
        provider._release_http_client = original_release  # type: ignore[method-assign]


def _install_cached_http_client(
    provider: OpenRouterLLMProvider,
    audit_parent: LLMAuditParent,
    http_client: FakeHTTPClient,
) -> None:
    provider._http_clients[audit_parent.cache_key] = cast("AuditedHTTPClient", http_client)
    provider._http_client_refs[audit_parent.cache_key] = 0


@pytest.mark.parametrize("mode", ["success", "unknown", "malformed", "refused"])
@pytest.mark.parametrize("preflight", [False, True])
def test_governance_admits_before_dispatch_and_settles_recorded_outcomes(
    audit_recorder: FakeAuditRecorder, telemetry_emit: FakeTelemetryEmit, mode: str, preflight: bool
) -> None:
    events: list[str] = []

    def before() -> str:
        events.append("before")
        if mode == "refused":
            raise RuntimeError("quota refused")
        return "attempt-1"

    def after(attempt_id: str, call_id: str) -> None:
        assert attempt_id == "attempt-1"
        assert call_id == attempt_id
        assert audit_recorder.operation_calls[-1]["call_type"] is CallType.LLM
        events.append("after")

    provider = OpenRouterLLMProvider(
        api_key="test-key",
        recorder=audit_recorder,
        run_id="run-1",
        telemetry_emit=telemetry_emit,
        llm_call_governance=LLMCallGovernance(before_call=before, after_call=after),
    )
    response = _make_http_response()
    if mode == "unknown":
        body = response.json()
        del body["usage"]
        response = httpx.Response(200, json=body, request=response.request)
    elif mode == "malformed":
        response = httpx.Response(200, json={"usage": {"prompt_tokens": 10, "completion_tokens": 5}}, request=response.request)
    http_client = FakeHTTPClient(response=response)

    def invoke() -> None:
        if preflight:
            provider.runtime_preflight(operation_id="op-1", temperature=0.0, model="gpt-4o", coordination_token=_LEADER_TOKEN)
        else:
            provider.execute_query(
                [ChatMessage(role="user", content="hello")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=32,
                audit_parent=LLMAuditParent.for_operation(operation_id="op-1", coordination_token=_LEADER_TOKEN),
            )

    with _provider_http_client(provider, http_client):
        if mode == "refused":
            with pytest.raises(RuntimeError, match="quota refused"):
                invoke()
        elif mode == "malformed":
            with pytest.raises(LLMClientError):
                invoke()
        else:
            invoke()
    assert events == (["before"] if mode == "refused" else ["before", "after"])
    assert len(http_client.post_calls) == (0 if mode == "refused" else 1)
    assert len(audit_recorder.operation_calls) == (0 if mode == "refused" else 1)
    if mode == "unknown":
        assert audit_recorder.operation_calls[0]["token_usage"].prompt_tokens is None


@pytest.fixture()
def audit_recorder() -> FakeAuditRecorder:
    return FakeAuditRecorder()


@pytest.fixture()
def telemetry_emit() -> FakeTelemetryEmit:
    return FakeTelemetryEmit()


@pytest.fixture()
def provider(audit_recorder: FakeAuditRecorder, telemetry_emit: FakeTelemetryEmit) -> OpenRouterLLMProvider:
    return OpenRouterLLMProvider(
        api_key="test-key",
        base_url="https://openrouter.ai/api/v1",
        timeout_seconds=30.0,
        recorder=audit_recorder,
        run_id="run-1",
        telemetry_emit=telemetry_emit,
    )


def _make_http_response(
    content: str = "Hello",
    model: str = "gpt-4o",
    finish_reason: str | None = "stop",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    status_code: int = 200,
) -> httpx.Response:
    """Build a mock httpx.Response."""
    body = {
        "choices": [
            {
                "message": {"content": content},
                "finish_reason": finish_reason,
            }
        ],
        "model": model,
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    }
    return httpx.Response(
        status_code=status_code,
        content=json.dumps(body).encode(),
        headers={"content-type": "application/json"},
        request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
    )


def _make_error_response(
    status_code: int,
    body: str = '{"error": "test"}',
    *,
    content_type: str = "application/json",
) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        content=body.encode(),
        headers={"content-type": content_type},
        request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
    )


def test_completion_envelope_requires_a_choice_object() -> None:
    from elspeth.contracts.malformed_response import MalformedResponseError
    from elspeth.plugins.transforms.llm.provider import CompletionParser

    response = _make_error_response(200, body='{"choices":[false]}')
    with pytest.raises(MalformedResponseError, match=r"choices\[0\]"):
        CompletionParser().transport(response)


def _assert_provider_body_redacted(message: str, *forbidden_fragments: str) -> None:
    assert "provider error body redacted" in message
    assert "body_present=true" in message
    for fragment in forbidden_fragments:
        assert fragment not in message


def test_provider_accepts_loopback_http_base_url(
    audit_recorder: FakeAuditRecorder,
    telemetry_emit: FakeTelemetryEmit,
) -> None:
    # Loopback HTTP is permitted for local OpenAI-compatible dev servers (the
    # shipped ChaosLLM examples target http://127.0.0.1:8199/v1); the bearer
    # token never leaves the machine. Remote HTTP is still rejected.
    provider = OpenRouterLLMProvider(
        api_key="test-key",
        base_url="http://127.0.0.1:8199/v1",
        timeout_seconds=30.0,
        recorder=audit_recorder,
        run_id="run-1",
        telemetry_emit=telemetry_emit,
    )
    assert provider._base_url == "http://127.0.0.1:8199/v1"


def test_provider_rejects_remote_http_base_url(
    audit_recorder: FakeAuditRecorder,
    telemetry_emit: FakeTelemetryEmit,
) -> None:
    # The loopback exception must NOT widen to network-reachable hosts — a remote
    # HTTP base_url would send the bearer token over plaintext. Guards against the
    # allow_http_loopback exception being silently broadened.
    with pytest.raises(ValueError, match="base_url"):
        OpenRouterLLMProvider(
            api_key="test-key",
            base_url="http://api.example.com/v1",
            timeout_seconds=30.0,
            recorder=audit_recorder,
            run_id="run-1",
            telemetry_emit=telemetry_emit,
        )


class TestExecuteQuery:
    """Tests for execute_query method."""

    def test_parses_json_response(self, provider: OpenRouterLLMProvider) -> None:
        http_client = FakeHTTPClient(response=_make_http_response())
        with _provider_http_client(provider, http_client):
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

    def test_success_cleanup_failure_surfaces_and_emits_system_health(
        self,
        provider: OpenRouterLLMProvider,
        audit_recorder: FakeAuditRecorder,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        parent = LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="token-1")
        client = FakeHTTPClient(
            response=_make_http_response(),
            close_error=RuntimeError("close failed"),
        )
        _install_cached_http_client(provider, parent, client)

        with pytest.raises(RuntimeError, match="close failed"):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=parent,
            )

        assert any(call["status"] is CallStatus.SUCCESS for call in audit_recorder.calls)
        assert [type(event).__name__ for event in telemetry_emit.events] == ["ResourceCleanupFailed"]
        assert provider._http_clients == {}
        assert provider._http_client_refs == {}
        assert client.close_calls == 1

    def test_mapped_provider_error_remains_primary_when_cleanup_fails(
        self,
        provider: OpenRouterLLMProvider,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        parent = LLMAuditParent.for_operation(coordination_token=_LEADER_TOKEN, operation_id="operation-1")
        client = FakeHTTPClient(
            response=_make_error_response(503, body='{"error": "SENTINEL-provider-body"}'),
            close_error=RuntimeError("close failed"),
        )
        _install_cached_http_client(provider, parent, client)

        with pytest.raises(ServerError) as exc_info:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=parent,
            )

        assert "Server error (HTTP 503)" in str(exc_info.value)
        assert "SENTINEL-provider-body" not in str(exc_info.value)
        assert [type(event).__name__ for event in telemetry_emit.events] == ["ResourceCleanupFailed"]
        assert provider._http_clients == {}
        assert provider._http_client_refs == {}
        assert client.close_calls == 1

    def test_operation_parent_keeps_transport_and_logical_calls_together(
        self,
        provider: OpenRouterLLMProvider,
        audit_recorder: FakeAuditRecorder,
    ) -> None:
        http_client = FakeHTTPClient(response=_make_http_response())
        with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", autospec=True) as client_class:
            client_class.return_value = http_client

            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_operation(coordination_token=_LEADER_TOKEN, operation_id="operation-1"),
            )

        assert audit_recorder.calls == []
        assert len(audit_recorder.operation_calls) == 2
        assert {call["call_type"] for call in audit_recorder.operation_calls} == {CallType.HTTP, CallType.LLM}
        assert all(call["operation_id"] == "operation-1" for call in audit_recorder.operation_calls)

    def test_operation_parent_failure_records_only_operation_errors_and_releases_client(
        self,
        provider: OpenRouterLLMProvider,
        audit_recorder: FakeAuditRecorder,
    ) -> None:
        http_client = FakeHTTPClient(response=_make_error_response(500))
        with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", autospec=True) as client_class:
            client_class.return_value = http_client

            with pytest.raises(ServerError):
                provider.execute_query(
                    messages=[ChatMessage(role="user", content="hi")],
                    model="gpt-4o",
                    temperature=0.0,
                    max_tokens=100,
                    audit_parent=LLMAuditParent.for_operation(coordination_token=_LEADER_TOKEN, operation_id="operation-1"),
                )

        assert audit_recorder.calls == []
        assert audit_recorder.allocated_state_ids == []
        assert audit_recorder.allocated_operation_ids == ["operation-1", "operation-1"]
        assert len(audit_recorder.operation_calls) == 2
        assert {call["call_type"] for call in audit_recorder.operation_calls} == {CallType.HTTP, CallType.LLM}
        assert all(call["operation_id"] == "operation-1" for call in audit_recorder.operation_calls)
        assert all(call["status"] == CallStatus.ERROR for call in audit_recorder.operation_calls)
        assert provider._http_clients == {}
        assert provider._http_client_refs == {}
        assert http_client.closed

    def test_max_tokens_none_omitted_from_request_body(self, provider: OpenRouterLLMProvider) -> None:
        """When max_tokens=None, it should NOT appear in the request body."""
        http_client = FakeHTTPClient(response=_make_http_response())
        with _provider_http_client(provider, http_client):
            provider.execute_query(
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

            # Verify the POST body does NOT contain max_tokens
            request_body = http_client.last_post.kwargs["json"]
            assert "max_tokens" not in request_body

    def test_rejects_nan_in_response(self, provider: OpenRouterLLMProvider) -> None:
        # NaN in JSON
        resp = httpx.Response(
            status_code=200,
            content=b'{"choices": [{"message": {"content": "hi"}}], "value": NaN}',
            headers={"content-type": "application/json"},
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
        )
        http_client = FakeHTTPClient(response=resp)
        with _provider_http_client(provider, http_client), pytest.raises(LLMClientError, match="not valid JSON"):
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

    def test_rejects_null_content(self, provider: OpenRouterLLMProvider) -> None:
        body = json.dumps(
            {
                "choices": [{"message": {"content": None}, "finish_reason": "stop"}],
                "model": "gpt-4o",
            }
        )
        resp = httpx.Response(
            status_code=200,
            content=body.encode(),
            headers={"content-type": "application/json"},
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
        )
        http_client = FakeHTTPClient(response=resp)
        with _provider_http_client(provider, http_client), pytest.raises(MalformedGenerationError, match="without an explicit refusal"):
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

    def test_rejects_non_string_content(self, provider: OpenRouterLLMProvider) -> None:
        body = json.dumps(
            {
                "choices": [{"message": {"content": 42}, "finish_reason": "stop"}],
                "model": "gpt-4o",
            }
        )
        resp = httpx.Response(
            status_code=200,
            content=body.encode(),
            headers={"content-type": "application/json"},
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
        )
        http_client = FakeHTTPClient(response=resp)
        with _provider_http_client(provider, http_client), pytest.raises(LLMClientError, match="Expected string content"):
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

    def test_validates_usage_non_finite_via_json_parse(self, provider: OpenRouterLLMProvider) -> None:
        """Infinity in JSON is caught at the parse level by reject_nonfinite_constant."""
        # Infinity literal in JSON — caught by reject_nonfinite_constant during json.loads
        raw_json = b'{"choices": [{"message": {"content": "hi"}}], "usage": {"prompt_tokens": Infinity}}'
        resp = httpx.Response(
            status_code=200,
            content=raw_json,
            headers={"content-type": "application/json"},
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
        )
        http_client = FakeHTTPClient(response=resp)
        with _provider_http_client(provider, http_client), pytest.raises(LLMClientError, match="not valid JSON"):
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

    def test_validates_usage_non_finite_float(self, provider: OpenRouterLLMProvider) -> None:
        """An overflowing JSON number in reported usage rejects the completion."""
        response = _make_error_response(
            200, body='{"choices":[{"message":{"content":"hi"}}],"model":"gpt-4o","usage":{"prompt_tokens":1e309}}'
        )
        with (
            _provider_http_client(provider, FakeHTTPClient(response=response)),
            pytest.raises(MalformedGenerationError, match="Non-finite value in usage"),
        ):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="tok-1"),
            )

    def test_empty_string_content_raises_content_policy_error(
        self, provider: OpenRouterLLMProvider, audit_recorder: FakeAuditRecorder
    ) -> None:
        """Empty string content (not null) must raise ContentPolicyError,
        not ValueError from LLMQueryResult invariant."""
        body = json.dumps(
            {
                "choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}],
                "usage": {"completion_tokens_details": {"reasoning_tokens": 4}},
                "model": "gpt-4o",
            }
        )
        resp = httpx.Response(
            status_code=200,
            content=body.encode(),
            headers={"content-type": "application/json"},
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
        )
        http_client = FakeHTTPClient(response=resp)
        with _provider_http_client(provider, http_client), pytest.raises(ContentPolicyError, match="empty content"):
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

        assert audit_recorder.calls[-1]["token_usage"].reasoning_tokens == 4
        assert audit_recorder.calls[-1]["token_usage"].prompt_tokens is None

    def test_whitespace_only_content_without_refusal_raises_client_error(self, provider: OpenRouterLLMProvider) -> None:
        """Whitespace alone does not establish a provider policy refusal."""
        body = json.dumps(
            {
                "choices": [{"message": {"content": "   "}, "finish_reason": "stop"}],
                "model": "gpt-4o",
                "usage": {"prompt_tokens": 10, "completion_tokens": 1},
            }
        )
        resp = httpx.Response(
            status_code=200,
            content=body.encode(),
            headers={"content-type": "application/json"},
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
        )
        http_client = FakeHTTPClient(response=resp)
        with _provider_http_client(provider, http_client), pytest.raises(LLMClientError, match="empty content"):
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

    def test_unknown_finish_reason(self, provider: OpenRouterLLMProvider) -> None:
        http_client = FakeHTTPClient(response=_make_http_response(finish_reason="end_turn"))
        with _provider_http_client(provider, http_client):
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

    def test_maps_finish_reason_stop(self, provider: OpenRouterLLMProvider) -> None:
        http_client = FakeHTTPClient(response=_make_http_response(finish_reason="stop"))
        with _provider_http_client(provider, http_client):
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

    def test_sends_current_openrouter_app_attribution_headers(
        self,
        audit_recorder: FakeAuditRecorder,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        provider = OpenRouterLLMProvider(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            timeout_seconds=30.0,
            recorder=audit_recorder,
            run_id="run-1",
            telemetry_emit=telemetry_emit,
        )

        http_client = FakeHTTPClient(response=_make_http_response())
        with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", autospec=True) as client_class:
            client_class.return_value = http_client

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

        request_headers = http_client.last_post.kwargs["headers"]
        assert request_headers["HTTP-Referer"] == "https://github.com/dta-au/elspeth"
        assert request_headers["X-OpenRouter-Title"] == "Elspeth"
        assert "elspeth-rapid" not in set(request_headers.values())


class TestHTTPErrorMapping:
    """Tests for HTTP status code → exception mapping."""

    @pytest.mark.parametrize("valid", [True, False])
    def test_credit_code_requires_a_valid_document(self, provider: OpenRouterLLMProvider, valid: bool) -> None:
        # The parser observes the code even when a non-finite number invalidates the document.
        body = '{"error":{"code":"insufficient_quota"},"number":' + ("1" if valid else "NaN") + "}"
        response = _make_error_response(429, body)
        with _provider_http_client(provider, FakeHTTPClient(response=response)), pytest.raises(LLMClientError) as caught:
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="tok-1"),
            )
        assert caught.value.category == ("no_credit" if valid else "rate_limit")
        assert caught.value.retryable is not valid

    def test_429_raises_rate_limit_error(self, provider: OpenRouterLLMProvider) -> None:
        http_client = FakeHTTPClient(response=_make_error_response(429))
        with _provider_http_client(provider, http_client), pytest.raises(RateLimitError):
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

    def test_500_raises_server_error(self, provider: OpenRouterLLMProvider) -> None:
        http_client = FakeHTTPClient(response=_make_error_response(500))
        with _provider_http_client(provider, http_client), pytest.raises(ServerError):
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

    def test_502_raises_server_error(self, provider: OpenRouterLLMProvider) -> None:
        """Verify 502 Bad Gateway maps to ServerError (5xx range, not just 500)."""
        http_client = FakeHTTPClient(response=_make_error_response(502))
        with _provider_http_client(provider, http_client), pytest.raises(ServerError):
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

    def test_503_raises_server_error(self, provider: OpenRouterLLMProvider) -> None:
        """Verify 503 Service Unavailable maps to ServerError."""
        http_client = FakeHTTPClient(response=_make_error_response(503))
        with _provider_http_client(provider, http_client), pytest.raises(ServerError):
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

    @pytest.mark.parametrize(
        ("answer", "away"),
        [
            *((status, True) for status in (429, 502, 503, 521, 522, 523, 529)),
            *((status, False) for status in (408, 500, 504, 507, 520, 524)),
            (httpx.ConnectError("no route"), True),
            (httpx.ConnectTimeout("no route"), True),
            (httpx.ReadTimeout("no answer"), False),
            (httpx.RemoteProtocolError("broken answer"), False),
        ],
        ids=lambda value: type(value).__name__ if isinstance(value, Exception) else str(value),
    )
    def test_the_failure_says_whether_the_service_is_away(
        self, provider: OpenRouterLLMProvider, answer: int | httpx.HTTPError, away: bool
    ) -> None:
        http_client = FakeHTTPClient(response=_make_error_response(answer)) if isinstance(answer, int) else FakeHTTPClient(error=answer)
        with _provider_http_client(provider, http_client), pytest.raises(LLMClientError) as found:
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
        assert (found.value.retryable, found.value.service_away) == (True, away)

    def test_network_error_raises_network_error(self, provider: OpenRouterLLMProvider) -> None:
        http_client = FakeHTTPClient(error=httpx.ConnectError("connection refused"))
        with _provider_http_client(provider, http_client), pytest.raises(NetworkError, match="Network error"):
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

    def test_timeout_raises_network_error(self, provider: OpenRouterLLMProvider) -> None:
        http_client = FakeHTTPClient(error=httpx.ReadTimeout("timed out"))
        with _provider_http_client(provider, http_client), pytest.raises(NetworkError, match="Network error"):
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

    def test_4xx_raises_llm_client_error(self, provider: OpenRouterLLMProvider) -> None:
        http_client = FakeHTTPClient(response=_make_error_response(400))
        with _provider_http_client(provider, http_client), pytest.raises(LLMClientError):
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

    def test_400_context_length_raises_context_length_error(self, provider: OpenRouterLLMProvider) -> None:
        provider_body = (
            '{"error": {"message": "This model\'s maximum context length is 8192 tokens", "api_key": "sk-or-v1-context-secret"}}'
        )
        http_client = FakeHTTPClient(response=_make_error_response(400, body=provider_body))
        with _provider_http_client(provider, http_client):
            with pytest.raises(ContextLengthError) as exc_info:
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

            message = str(exc_info.value)
            assert "Context length exceeded" in message
            _assert_provider_body_redacted(
                message,
                "maximum context length",
                "api_key",
                "sk-or-v1-context-secret",
            )

    def test_400_context_length_exceeded_pattern(self, provider: OpenRouterLLMProvider) -> None:
        http_client = FakeHTTPClient(
            response=_make_error_response(
                400,
                body='{"error": {"code": "context_length_exceeded"}}',
            )
        )
        with _provider_http_client(provider, http_client), pytest.raises(ContextLengthError):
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

    def test_400_anthropic_prompt_too_long_pattern(self, provider: OpenRouterLLMProvider) -> None:
        # Anthropic via OpenRouter returns "prompt is too long: N tokens > M maximum"
        # (an envelope wrapping Anthropic's invalid_request_error). Previously
        # misclassified as a generic LLMClientError → audit reason llm_call_failed;
        # must classify as ContextLengthError → audit reason context_length_exceeded.
        anthropic_body = (
            '{"error":{"message":"Provider returned error","code":400,'
            '"metadata":{"raw":"{\\"type\\":\\"error\\",\\"error\\":{\\"type\\":'
            '\\"invalid_request_error\\",\\"message\\":\\"prompt is too long: '
            '202814 tokens > 200000 maximum\\"}}","provider_name":"Anthropic"}}}'
        )
        http_client = FakeHTTPClient(response=_make_error_response(400, body=anthropic_body))
        with _provider_http_client(provider, http_client), pytest.raises(ContextLengthError):
            provider.execute_query(
                messages=[ChatMessage(role="user", content="hi")],
                model="anthropic/claude-sonnet-4",
                temperature=0.0,
                max_tokens=100,
                audit_parent=LLMAuditParent.for_row(
                    member_token=_MEMBER_TOKEN,
                    work_item=_WORK_ITEM,
                    state_id="state-1",
                    token_id="tok-1",
                ),
            )

    def test_empty_choices_raises(self, provider: OpenRouterLLMProvider) -> None:
        body = json.dumps({"choices": [], "model": "gpt-4o"})
        resp = httpx.Response(
            status_code=200,
            content=body.encode(),
            headers={"content-type": "application/json"},
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
        )
        http_client = FakeHTTPClient(response=resp)
        with _provider_http_client(provider, http_client), pytest.raises(LLMClientError, match="Empty or missing choices"):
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


class TestClientCaching:
    """Tests for client creation and caching."""

    def test_client_cached_per_state_id(
        self,
        audit_recorder: FakeAuditRecorder,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        provider = OpenRouterLLMProvider(
            api_key="test-key",
            recorder=audit_recorder,
            run_id="run-1",
            telemetry_emit=telemetry_emit,
        )

        client1 = provider._get_http_client(
            LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-a", token_id="tok-1")
        )
        client2 = provider._get_http_client(
            LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-a", token_id="tok-1")
        )
        client3 = provider._get_http_client(
            LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-b", token_id="tok-2")
        )

        assert client1 is client2
        assert client1 is not client3

    def test_concurrent_client_creation_same_state_id(
        self,
        audit_recorder: FakeAuditRecorder,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        provider = OpenRouterLLMProvider(
            api_key="test-key",
            recorder=audit_recorder,
            run_id="run-1",
            telemetry_emit=telemetry_emit,
        )

        clients: list[AuditedHTTPClient] = []
        collect_lock = threading.Lock()
        barrier = threading.Barrier(50)

        def create_client() -> None:
            barrier.wait()
            c = provider._get_http_client(
                LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-race", token_id="tok-1")
            )
            with collect_lock:
                clients.append(c)

        threads = [threading.Thread(target=create_client) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(clients) == 50
        assert all(c is clients[0] for c in clients)

    def test_close_clears_clients(
        self,
        audit_recorder: FakeAuditRecorder,
        telemetry_emit: FakeTelemetryEmit,
    ) -> None:
        provider = OpenRouterLLMProvider(
            api_key="test-key",
            recorder=audit_recorder,
            run_id="run-1",
            telemetry_emit=telemetry_emit,
        )

        provider._get_http_client(
            LLMAuditParent.for_row(member_token=_MEMBER_TOKEN, work_item=_WORK_ITEM, state_id="state-1", token_id="tok-1")
        )
        assert len(provider._http_clients) == 1

        provider.close()
        assert len(provider._http_clients) == 0


class TestProtocolCompliance:
    """Verify OpenRouterLLMProvider satisfies LLMProvider protocol."""

    def test_satisfies_llm_provider_protocol(self) -> None:
        provider = OpenRouterLLMProvider(
            api_key="test-key",
            recorder=FakeAuditRecorder(),
            run_id="run-1",
            telemetry_emit=FakeTelemetryEmit(),
        )
        assert isinstance(provider, LLMProvider)


class TestRuntimePreflight:
    """Tests for runtime_preflight — provider warm-up probe before row processing.

    The preflight probe sends a minimal chat-completions request and asserts that
    the provider accepts it. Two contracts are pinned here because both have
    bitten us in production:

    1. max_tokens must clear the underlying-provider minimum. Azure-backed
       routes enforce max_output_tokens >= 16; values below floor 400 with
       "integer_below_min_value" and kill the entire pipeline before any
       row processing. Run 8294aab2 on 2026-05-13 failed this way.

    2. When the provider returns a 4xx/5xx, the wrapped exception's message
       must disclose that a provider error body existed without copying that
       remote body into persisted diagnostics. The full body remains in the
       audited HTTP payload, not web-visible exception text.
    """

    @pytest.mark.parametrize("content", [None, "", "   "])
    @pytest.mark.parametrize(
        ("finish_reason", "refusal", "expected_type", "diagnostic"),
        [
            ("length", None, EmptyCompletionError, "output token budget"),
            ("stop", None, MalformedGenerationError, "without an explicit refusal"),
            ("content_filter", None, FilteredCompletionError, "provider refused or filtered"),
            ("stop", "private refusal detail", FilteredCompletionError, "provider refused or filtered"),
        ],
    )
    def test_preflight_missing_content_classification(
        self,
        provider: OpenRouterLLMProvider,
        content: str | None,
        finish_reason: str,
        refusal: str | None,
        expected_type: type[LLMClientError],
        diagnostic: str,
    ) -> None:
        # Captured live failure shape: all 32 completion tokens were reasoning,
        # finish_reason=length, content=null, refusal=null. No text was emitted.
        response = httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content, "refusal": refusal}, "finish_reason": finish_reason}],
                "model": "test-reasoning-model",
                "usage": {
                    "prompt_tokens": 43,
                    "completion_tokens": 32,
                    "total_tokens": 75,
                    "completion_tokens_details": {"reasoning_tokens": 32},
                },
            },
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
        )
        http_client = FakeHTTPClient(response=response)
        with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient", autospec=True) as client_cls:
            client_cls.return_value = http_client
            with pytest.raises(expected_type, match=diagnostic) as exc_info:
                provider.runtime_preflight(
                    coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="test-reasoning-model"
                )
        assert type(exc_info.value) is expected_type
        assert exc_info.value.retryable is (expected_type is MalformedGenerationError)
        assert "private refusal detail" not in str(exc_info.value)

    def test_preflight_reserves_bounded_reasoning_allowance(self, provider: OpenRouterLLMProvider) -> None:
        # Captured successful control used 25 reasoning tokens plus two text
        # tokens. Success must still require visible provider-authored content.
        response = httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok", "refusal": None}, "finish_reason": "stop"}],
                "model": "test-reasoning-model",
                "usage": {
                    "prompt_tokens": 43,
                    "completion_tokens": 27,
                    "total_tokens": 70,
                    "completion_tokens_details": {"reasoning_tokens": 25},
                },
            },
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
        )
        http_client = FakeHTTPClient(response=response)
        with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient", autospec=True) as client_cls:
            client_cls.return_value = http_client
            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="test-reasoning-model")
        assert http_client.last_post.kwargs["json"]["max_tokens"] == 256

    def test_preflight_request_max_tokens_meets_azure_floor(self, provider: OpenRouterLLMProvider) -> None:
        """Preflight request body must include max_tokens >= 16 (Azure backend floor)."""
        http_client = FakeHTTPClient(response=_make_http_response(content="OK"))
        with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient", autospec=True) as client_cls:
            client_cls.return_value = http_client

            provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="gpt-4o")

            request_body = http_client.last_post.kwargs["json"]
            assert "max_tokens" in request_body, (
                "Preflight must send max_tokens; Azure-backed OpenRouter routes reject requests without it."
            )
            assert request_body["max_tokens"] >= 16, (
                f"Preflight max_tokens={request_body['max_tokens']} is below the "
                "Azure backend floor of 16; will 400 with integer_below_min_value."
            )

    def test_preflight_400_redacts_response_body_in_exception(self, provider: OpenRouterLLMProvider) -> None:
        """A 4xx from the provider must not surface raw response-body text."""
        provider_body = (
            '{"error":{"message":"Invalid \'max_output_tokens\': integer below minimum '
            'value. Expected a value >= 16, but got 4 instead.",'
            '"authorization":"Bearer sk-or-v1-secret","code":400}}'
        )
        http_client = FakeHTTPClient(response=_make_error_response(400, body=provider_body))
        with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient", autospec=True) as client_cls:
            client_cls.return_value = http_client

            with pytest.raises(LLMClientError) as exc_info:
                provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="gpt-4o")

            message = str(exc_info.value)
            assert "HTTP 400" in message
            assert f"chars={len(provider_body)}" in message
            _assert_provider_body_redacted(
                message,
                "max_output_tokens",
                "authorization",
                "sk-or-v1-secret",
            )

    def test_preflight_429_redacts_response_body_in_rate_limit_error(self, provider: OpenRouterLLMProvider) -> None:
        """A 429 from the provider must not surface raw response-body text."""
        provider_body = '{"error":{"message":"Rate limit exceeded: 60 RPM","api_key":"sk-or-v1-rate-secret","code":429}}'
        http_client = FakeHTTPClient(response=_make_error_response(429, body=provider_body))
        with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient", autospec=True) as client_cls:
            client_cls.return_value = http_client

            with pytest.raises(RateLimitError) as exc_info:
                provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="gpt-4o")

            message = str(exc_info.value)
            assert "Rate limited" in message
            _assert_provider_body_redacted(message, "60 RPM", "api_key", "sk-or-v1-rate-secret")

    def test_preflight_500_redacts_response_body_in_server_error(self, provider: OpenRouterLLMProvider) -> None:
        """A 5xx from the provider must not surface raw response-body text."""
        provider_body = (
            '{"error":{"message":"Upstream provider unavailable",'
            '"request_echo":"Authorization: Bearer sk-or-v1-upstream-secret","code":500}}'
        )
        http_client = FakeHTTPClient(response=_make_error_response(500, body=provider_body))
        with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient", autospec=True) as client_cls:
            client_cls.return_value = http_client

            with pytest.raises(ServerError) as exc_info:
                provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="gpt-4o")

            message = str(exc_info.value)
            assert "Server error (HTTP 500)" in message
            _assert_provider_body_redacted(
                message,
                "Upstream provider unavailable",
                "Authorization",
                "sk-or-v1-upstream-secret",
            )

    def test_execute_query_400_redacts_response_body(self, provider: OpenRouterLLMProvider) -> None:
        """The same redaction contract applies to per-row execute_query calls."""
        provider_body = '{"error":{"message":"Model openai/gpt-5-mini not found","token":"sk-or-v1-query-secret","code":400}}'
        http_client = FakeHTTPClient(response=_make_error_response(400, body=provider_body))
        with _provider_http_client(provider, http_client):
            with pytest.raises(LLMClientError) as exc_info:
                provider.execute_query(
                    messages=[ChatMessage(role="user", content="hi")],
                    model="gpt-5-mini",
                    temperature=0.0,
                    max_tokens=100,
                    audit_parent=LLMAuditParent.for_row(
                        member_token=_MEMBER_TOKEN,
                        work_item=_WORK_ITEM,
                        state_id="state-1",
                        token_id="tok-1",
                    ),
                )

            message = str(exc_info.value)
            assert "HTTP 400" in message
            _assert_provider_body_redacted(
                message,
                "openai/gpt-5-mini not found",
                "token",
                "sk-or-v1-query-secret",
            )

    def test_preflight_redacts_oversized_response_body(self, provider: OpenRouterLLMProvider) -> None:
        """Pathologically large response bodies are summarized without body text."""
        huge_body = '{"error":"' + ("x" * 10_000) + '"}'
        http_client = FakeHTTPClient(response=_make_error_response(400, body=huge_body))
        with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient", autospec=True) as client_cls:
            client_cls.return_value = http_client

            with pytest.raises(LLMClientError) as exc_info:
                provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="gpt-4o")

            message = str(exc_info.value)
            assert len(message) < 600, (
                f"Exception message length {len(message)} exceeds reasonable bound; "
                "_summarize_http_error_body must not copy oversized bodies."
            )
            assert "chars=10012" in message
            assert "x" * 100 not in message

    def test_preflight_redacts_malformed_content_type_metadata(self, provider: OpenRouterLLMProvider) -> None:
        """Provider-controlled content-type metadata must not become a second diagnostic leak."""
        provider_body = '{"error":{"message":"invalid","code":400}}'
        content_type = "application/json authorization=Bearer sk-or-v1-header-secret"
        http_client = FakeHTTPClient(response=_make_error_response(400, body=provider_body, content_type=content_type))
        with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient", autospec=True) as client_cls:
            client_cls.return_value = http_client

            with pytest.raises(LLMClientError) as exc_info:
                provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="gpt-4o")

            message = str(exc_info.value)
            _assert_provider_body_redacted(message, "authorization", "sk-or-v1-header-secret")
            assert "content_type" not in message

    def test_preflight_redacts_valid_secret_bearing_content_type_metadata(
        self,
        provider: OpenRouterLLMProvider,
    ) -> None:
        """Even syntactically valid media types are provider-controlled and not diagnostic text."""
        provider_body = '{"error":{"message":"invalid","code":400}}'
        content_type = "application/sk-or-v1-header-secret"
        http_client = FakeHTTPClient(response=_make_error_response(400, body=provider_body, content_type=content_type))
        with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient", autospec=True) as client_cls:
            client_cls.return_value = http_client

            with pytest.raises(LLMClientError) as exc_info:
                provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="gpt-4o")

            message = str(exc_info.value)
            _assert_provider_body_redacted(message, "application/sk-or-v1-header-secret", "sk-or-v1-header-secret")
            assert "content_type" not in message

    def test_preflight_error_message_omits_request_url(self, audit_recorder: FakeAuditRecorder) -> None:
        """Configurable base URLs can carry path text; exception text must not copy them.

        (Query strings and fragments are rejected at validation, so the
        secret-shaped segment rides in the path.)
        """
        provider = OpenRouterLLMProvider(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1/sk-or-v1-url-secret",
            timeout_seconds=30.0,
            recorder=audit_recorder,
            run_id="run-1",
            telemetry_emit=FakeTelemetryEmit(),
        )
        provider_body = '{"error":{"message":"invalid","code":400}}'
        http_client = FakeHTTPClient(response=_make_error_response(400, body=provider_body))
        with patch("elspeth.plugins.transforms.llm.providers.openrouter.AuditedHTTPClient", autospec=True) as client_cls:
            client_cls.return_value = http_client

            with pytest.raises(LLMClientError) as exc_info:
                provider.runtime_preflight(coordination_token=_LEADER_TOKEN, operation_id="op-1", temperature=0.0, model="gpt-4o")

            message = str(exc_info.value)
            assert "HTTP 400" in message
            _assert_provider_body_redacted(message, "sk-or-v1-url-secret", "openrouter.ai", "chat/completions")


@pytest.mark.parametrize(
    "body",
    [
        "[]",
        '{"choices": []}',
        '{"choices": "not a list", "model": "m"}',
        '{"choices": [7], "model": "m"}',
        '{"choices": [{"message": "not an object"}], "model": "m"}',
        '{"choices": [{"message": {}}], "model": "m"}',
        '{"choices": [{"message": {"content": 7}}], "model": "m"}',
        '{"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 1e999}, "model": "m"}',
        '{"choices": [{"message": {"content": "ok"}}], "model": ""}',
        '{"choices": [{"message": {"content": "ok"}}]}',
    ],
)
def test_validate_chat_completion_response_rejects_malformed_bodies(body: str) -> None:
    # ``@trust_boundary`` honesty proof for ``_validate_chat_completion_response``'s
    # ``response`` parameter: every malformed success body is refused with a
    # typed error, and the message never echoes body content.
    with pytest.raises(LLMClientError) as exc_info:
        _validate_chat_completion_response(_make_error_response(200, body=body))
    assert "not a list" not in str(exc_info.value)
    assert "not an object" not in str(exc_info.value)
