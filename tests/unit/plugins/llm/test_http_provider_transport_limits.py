"""Provider wire bytes stay separate from persisted audit data and bounded replies."""

from __future__ import annotations

import base64
import gzip
import json
import sys
import threading
import zlib
from collections.abc import Iterator
from contextlib import closing, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

import httpcore
import httpx
import pytest
import respx
from sqlalchemy import select

from elspeth.contracts import Call, CallStatus, CallType, RunMode, RunStatus
from elspeth.contracts.audit_protocols import CallRecorder
from elspeth.contracts.call_data import HTTPCallResponse, LLMCallError
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.call_mode import CallModeSession, ReplayCallEvidence
from elspeth.contracts.chat_parts import ChatMessage, ImagePart, audit_messages, image_response_is_audit_safe, wire_messages
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.contexts import LimiterProtocol
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import (
    AuditIntegrityError,
    LimiterWaitExceeded,
    LimiterWaitInterrupted,
    TransformErrorReason,
    VerificationMismatchError,
)
from elspeth.contracts.events import ExternalCallCompleted, TelemetryEvent
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.schema import calls_table, metadata
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.core.rate_limit.registry import RunRateLimitRegistry
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.engine.retry import RetryManager
from elspeth.plugins.infrastructure.clients import base as client_base
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, HTTPResponseAuditRejectedError
from elspeth.plugins.infrastructure.clients.llm import (
    ContentPolicyError,
    ContextLengthError,
    EmptyCompletionError,
    LLMClientError,
    MalformedGenerationError,
    RateLimitError,
    ServerError,
)
from elspeth.plugins.transforms.llm.provider import LLMAuditParent, UnrecognizedFinishReason
from elspeth.plugins.transforms.llm.providers import gateway, openrouter
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import accept_http_response
from tests.fixtures.landscape import RecorderSetup
from tests.fixtures.mock_audit import mock_audit_authority
from tests.fixtures.provider_runs import make_comparison_run, make_provider_run


@dataclass
class _Harness:
    provider: openrouter.OpenRouterLLMProvider | gateway.GatewayLLMProvider
    setup: RecorderSetup
    parent: LLMAuditParent
    events: list[TelemetryEvent]
    url: str

    @property
    def store(self) -> RunPayloadStore:
        store = self.setup.factory.payload_store
        assert isinstance(store, RunPayloadStore)
        return store


@pytest.fixture(params=["openrouter", "gateway"])
def harness(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Harness]:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-provider-http-projection")
    setup = make_provider_run(tmp_path / "payloads")
    operation = setup.factory.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
    parent = LLMAuditParent.for_operation(operation_id=operation.operation_id, coordination_token=setup.coordination_token)
    events: list[TelemetryEvent] = []
    if request.param == "openrouter":
        provider = openrouter.OpenRouterLLMProvider(
            api_key="test-key-of-the-provider", recorder=setup.factory.execution, run_id=setup.run_id, telemetry_emit=events.append
        )
        url = "https://openrouter.ai/api/v1/chat/completions"
    else:
        provider = gateway.GatewayLLMProvider(
            endpoint="https://gateway.example/api/llm/v1",
            api_key="test-key-of-the-provider",
            contract_major=1,
            required_capabilities=(),
            timeout_seconds=30.0,
            recorder=setup.factory.execution,
            run_id=setup.run_id,
            telemetry_emit=events.append,
        )
        url = "https://gateway.example/api/llm/v1/chat/completions"
    yield _Harness(provider, setup, parent, events, url)
    provider.close()
    setup.db.close()


def _response(status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"X-ELSPETH-LLM-Gateway-Contract": "1"},
        json={
            "model": "test-model",
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0},
            **({} if status == 200 else {"error": {"code": "upstream_unavailable"}}),
        },
    )


def _query(harness: _Harness, messages: list[ChatMessage]) -> None:
    harness.provider.execute_query(messages, model="test-model", temperature=0.0, max_tokens=32, audit_parent=harness.parent)


@pytest.mark.parametrize("api_key", [" leading", "trailing ", "internal\ttab", "non-ascii-é"])
@pytest.mark.parametrize("provider", ["openrouter", "gateway"])
def test_http_provider_bearer_rejects_inadmissible_header_values(provider: str, api_key: str) -> None:
    recorder = Mock(spec=CallRecorder)
    recorder.begin_call.side_effect = partial(begin_recording, recorder)
    with pytest.raises(InvalidHTTPHeaderValue):
        if provider == "openrouter":
            openrouter.OpenRouterLLMProvider(api_key=api_key, recorder=recorder, run_id="run", telemetry_emit=lambda _: None)
        else:
            gateway.GatewayLLMProvider(
                endpoint="https://gateway.example/api/llm/v1",
                api_key=api_key,
                contract_major=1,
                recorder=recorder,
                run_id="run",
                telemetry_emit=lambda _: None,
            )
    assert not recorder.mock_calls


@pytest.mark.parametrize("status", [103, 204, 205, 304])
@respx.mock
def test_status_without_completion_has_no_usage_or_price(harness: _Harness, status: int) -> None:
    assert harness.parent.operation_id is not None
    respx.post(harness.url).respond(status, headers={"content-type": "application/json", "X-ELSPETH-LLM-Gateway-Contract": "1"})
    with pytest.raises(LLMClientError) as caught:
        _query(harness, [ChatMessage(role="user", content="hello")])
    http, llm = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert (http.call_type, llm.call_type) == (CallType.HTTP, CallType.LLM)
    assert llm.status is CallStatus.ERROR
    assert llm.error_json is not None
    assert (llm.prompt_tokens, llm.completion_tokens, json.loads(llm.error_json)["provider_cost"]) == (None, None, None)
    assert llm.call_id == caught.value.call_id
    assert http.status is CallStatus.ERROR
    assert http.error_json is not None and json.loads(http.error_json)["status_code"] == status
    assert caught.value.retryable == (status in {204, 205})
    assert isinstance(caught.value, MalformedGenerationError) == (status in {204, 205})


@respx.mock
def test_completion_price_is_observed_when_reported(harness: _Harness) -> None:
    assert harness.parent.operation_id is not None
    body = _response().json()
    body["usage"] = {"prompt_tokens": 3, "completion_tokens": 1, "cost": 0.125}
    respx.post(harness.url).respond(200, json=body, headers={"X-ELSPETH-LLM-Gateway-Contract": "1"})
    _query(harness, [ChatMessage(role="user", content="hello")])
    http, llm = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert http.status is llm.status is CallStatus.SUCCESS
    assert llm.response_ref is not None
    assert (llm.prompt_tokens, llm.completion_tokens) == (3, 1)
    assert json.loads(harness.store.retrieve(llm.response_ref))["provider_cost"] == 0.125


@pytest.mark.parametrize("harness", ["gateway"], indirect=True)
@pytest.mark.parametrize("status", [103, 204, 205, 304])
@respx.mock
def test_gateway_status_without_readiness_document(harness: _Harness, status: int) -> None:
    assert harness.parent.operation_id is not None
    assert isinstance(harness.provider, gateway.GatewayLLMProvider)
    respx.get("https://gateway.example/api/llm/readyz").respond(
        status, headers={"content-type": "application/json", "X-ELSPETH-LLM-Gateway-Contract": "1"}
    )
    with pytest.raises(LLMClientError) as caught:
        harness.provider._check_readyz(
            operation_id=harness.parent.operation_id, model="test-model", coordination_token=harness.setup.coordination_token
        )
    [http] = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert (http.call_type, http.status) == (CallType.HTTP, CallStatus.ERROR)
    assert http.error_json is not None and json.loads(http.error_json)["status_code"] == status
    assert caught.value.retryable == (status in {204, 205})
    assert isinstance(caught.value, MalformedGenerationError) == (status in {204, 205})


@pytest.mark.parametrize("harness", ["openrouter"], indirect=True)
@pytest.mark.parametrize("prefix", [b"", b"\xff"])
@respx.mock
def test_openrouter_context_error_requires_valid_error_text(harness: _Harness, prefix: bytes) -> None:
    assert harness.parent.operation_id is not None
    respx.post(harness.url).respond(400, content=prefix + b"maximum context length", headers={"content-type": "text/plain"})
    with pytest.raises(LLMClientError) as caught:
        _query(harness, [ChatMessage(role="user", content="hello")])
    http, llm = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert http.status is llm.status is CallStatus.ERROR
    assert http.error_json is not None and json.loads(http.error_json)["status_code"] == 400
    assert isinstance(caught.value, ContextLengthError) == (not prefix)
    assert "maximum context length" not in str(caught.value)
    assert llm.error_json is not None and "maximum context length" not in llm.error_json


@pytest.mark.parametrize(
    "finish", ["stop", "length", "content_filter", "tool_calls", "unknown-finish", "blank", "malformed-json", "malformed-choice"]
)
@respx.mock
def test_completion_transport_and_semantic_call_have_independent_verdicts(harness: _Harness, finish: str) -> None:
    assert harness.parent.operation_id is not None
    body = _response().json()
    malformed = finish.startswith("malformed-")
    if finish == "malformed-choice":
        body["choices"] = [{"message": []}]
    elif finish == "blank":
        body["choices"][0]["message"]["content"] = " "
    else:
        body["choices"][0]["finish_reason"] = finish
    respx.post(harness.url).respond(
        200,
        text="{" if finish == "malformed-json" else json.dumps(body),
        headers={"content-type": "application/json", "X-ELSPETH-LLM-Gateway-Contract": "1"},
    )
    messages = [ChatMessage(role="user", content="hello")]
    if malformed or finish in {"blank", "tool_calls"}:
        with pytest.raises(MalformedGenerationError) as caught:
            _query(harness, messages)
        assert caught.value.retryable
        assert caught.value.reason == (
            "malformed_response" if malformed else "empty_completion" if finish == "blank" else "unexpected_tool_calls"
        )
    else:
        result = harness.provider.execute_query(messages, model="test-model", temperature=0.0, max_tokens=32, audit_parent=harness.parent)
        assert result.content == "ok"
        expected_finish = UnrecognizedFinishReason(finish) if finish == "unknown-finish" else finish
        assert result.finish_reason == expected_finish
    http, llm = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert http.call_type is CallType.HTTP and llm.call_type is CallType.LLM
    assert http.status is (CallStatus.ERROR if malformed else CallStatus.SUCCESS)
    assert llm.status is (CallStatus.SUCCESS if finish == "stop" else CallStatus.ERROR)
    [event] = harness.events
    assert isinstance(event, ExternalCallCompleted)
    assert event.call_type is CallType.HTTP and event.status is http.status
    assert event.operation_id == harness.parent.operation_id
    if malformed or finish in {"blank", "tool_calls"}:
        assert caught.value.call_id == llm.call_id
        assert llm.error_json is not None and json.loads(llm.error_json)["retryable"] is True
    else:
        assert result.call_id == llm.call_id
    if malformed:
        assert http.error_json is not None
        error = json.loads(http.error_json)
        assert error["status_code"] == 200
        assert error["reason"] == ("json.invalid" if finish == "malformed-json" else "completion.invalid_envelope")
    if finish in {"length", "content_filter", "unknown-finish"}:
        assert llm.error_json is not None
        error = json.loads(llm.error_json)
        assert error["retryable"] is False
        expected_reason = f"llm.nonempty_{finish}" if finish in {"length", "content_filter"} else "llm.unexpected_finish_reason"
        assert error["message"] == expected_reason
        assert error["type"] == ("MalformedResponseError" if finish == "unknown-finish" else "UnusableCompletion")
        assert llm.response_ref is not None
        response = json.loads(harness.store.retrieve(llm.response_ref))
        assert response["content"] == "ok"
        assert response["usage"] == {"prompt_tokens": 1, "completion_tokens": 1}
        assert response["provider_cost"] == 0.0


@pytest.mark.parametrize("harness", ["gateway"], indirect=True)
@pytest.mark.parametrize("contract", [None, "2"], ids=["missing-contract", "wrong-contract"])
@respx.mock
def test_gateway_contract_header_is_recorded_on_both_calls(harness: _Harness, contract: str | None) -> None:
    assert harness.parent.operation_id is not None
    headers = {} if contract is None else {"X-ELSPETH-LLM-Gateway-Contract": contract}
    respx.post(harness.url).respond(200, json=_response().json(), headers=headers)
    with pytest.raises(MalformedGenerationError) as caught:
        _query(harness, [ChatMessage(role="user", content="hello")])
    assert caught.value.retryable
    http, llm = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
    assert caught.value.call_id == llm.call_id
    assert (http.call_type, http.status) == (CallType.HTTP, CallStatus.ERROR)
    assert http.error_json is not None and json.loads(http.error_json)["reason"] == "completion.contract_header"
    assert (llm.call_type, llm.status) == (CallType.LLM, CallStatus.ERROR)
    assert (llm.prompt_tokens, llm.completion_tokens) == (1, 1)
    assert llm.error_json is not None and json.loads(llm.error_json)["provider_cost"] == 0.0


@pytest.mark.parametrize(
    "harness,defect",
    [
        ("openrouter", "nonfinite"),
        ("openrouter", "missing_model"),
        ("openrouter", "malformed_message"),
        ("gateway", "nonfinite"),
        ("gateway", "contract"),
        ("gateway", "missing_model"),
        ("gateway", "malformed_message"),
    ],
    indirect=["harness"],
)
@pytest.mark.parametrize(
    ("signal", "expected"),
    [
        ("stop", MalformedGenerationError),
        ("refusal", ContentPolicyError),
        ("content_filter", ContentPolicyError),
        ("unfamiliar", LLMClientError),
        ("length", EmptyCompletionError),
    ],
)
@respx.mock
def test_declared_stop_precedes_wire_failure(harness: _Harness, defect: str, signal: str, expected: type[LLMClientError]) -> None:
    """A broken wire reply must not invite another attempt after a declared stop."""
    body = _response().json()
    choice = body["choices"][0]
    if signal == "refusal":
        choice["message"]["refusal"] = "declared"
    else:
        choice["finish_reason"] = signal
    if defect == "nonfinite":
        body["usage"]["cost"] = float("nan")
    elif defect == "missing_model":
        del body["model"]
    elif defect == "malformed_message":
        del choice["message"]["content"]
    headers = {"content-type": "application/json", "X-ELSPETH-LLM-Gateway-Contract": "2" if defect == "contract" else "1"}
    respx.post(harness.url).respond(200, content=json.dumps(body).encode(), headers=headers)
    with pytest.raises(expected) as caught:
        _query(harness, [ChatMessage(role="user", content="hello")])
    assert caught.value.retryable is (signal == "stop")
    http, llm = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
    assert http.status is (CallStatus.ERROR if defect in {"nonfinite", "contract"} else CallStatus.SUCCESS)
    assert llm.status is CallStatus.ERROR and caught.value.call_id == llm.call_id
    assert llm.error_json is not None and json.loads(llm.error_json)["retryable"] is caught.value.retryable
    assert (llm.prompt_tokens, llm.completion_tokens) == (1, 1)
    assert json.loads(llm.error_json)["provider_cost"] == (None if defect == "nonfinite" else 0.0)


@pytest.mark.parametrize("defect", ["blank", "missing_model", "nonfinite", "partial"])
@respx.mock
def test_structured_length_is_a_retryable_rejection_with_a_current_receipt(harness: _Harness, defect: str) -> None:
    body = _response().json()
    body["choices"][0]["finish_reason"] = "length"
    if defect == "blank":
        body["choices"][0]["message"]["content"] = ""
    elif defect == "missing_model":
        del body["model"]
    elif defect == "nonfinite":
        body["metadata"] = float("nan")
    headers = {"Content-Type": "application/json", "X-ELSPETH-LLM-Gateway-Contract": "1"}
    route = respx.post(harness.url).respond(200, content=json.dumps(body).encode(), headers=headers)

    def check(_content: str) -> TransformErrorReason | None:
        pytest.fail("A declared length stop must be classified before parsing the content")

    def dispatch() -> str | None:
        return harness.provider.execute_query(
            [ChatMessage(role="user", content="hello")],
            model="test-model",
            temperature=0.0,
            max_tokens=32,
            audit_parent=harness.parent,
            completion_check=check,
        ).call_id

    if defect == "partial":
        call_id = dispatch()
    else:
        with pytest.raises(MalformedGenerationError) as rejected:
            dispatch()
        assert rejected.value.reason == "response_truncated"
        call_id = rejected.value.call_id
    http, llm = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
    assert http.status is (CallStatus.ERROR if defect == "nonfinite" else CallStatus.SUCCESS)
    assert llm.status is CallStatus.ERROR and llm.call_id == call_id
    assert llm.error_json is not None
    error = json.loads(llm.error_json)
    assert error["retryable"] is True and error["message"] == "response_truncated"
    assert error["provider_cost"] == 0.0
    assert route.call_count == 1 and "completion_check" not in json.loads(route.calls[0].request.content)


@pytest.mark.parametrize("finish", ["stop", "length", "content_filter"])
@respx.mock
def test_local_charset_refusal_stays_terminal_for_structured_requests(harness: _Harness, finish: str) -> None:
    body = _response().json()
    body["choices"][0]["finish_reason"] = finish
    respx.post(harness.url).respond(
        200,
        content=json.dumps(body).encode(),
        headers={"Content-Type": "application/json; charset=latin1", "X-ELSPETH-LLM-Gateway-Contract": "1"},
    )
    with pytest.raises(LLMClientError) as caught:
        harness.provider.execute_query(
            [ChatMessage(role="user", content="hello")],
            model="test-model",
            temperature=0.0,
            max_tokens=32,
            audit_parent=harness.parent,
            completion_check=lambda _: None,
        )
    http, llm = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
    assert http.status is llm.status is CallStatus.ERROR
    assert http.error_json is not None and json.loads(http.error_json)["reason"] == "charset_not_allowed"
    assert not caught.value.retryable and caught.value.call_id == llm.call_id
    assert isinstance(caught.value, ContentPolicyError) is (finish == "content_filter")


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        *(
            (json.dumps({"error": {"message": "no", "code": code}}).encode(), {})
            for code in ("content_policy_rejected", "context_length_exceeded", "internal_error", "upstream_timeout", "a_later_code")
        ),
        (b'{"error":{"message":"See our content policy"}}', {}),
        (b'{"choices":[{"finish_reason":"content_filter"}]}', {}),
        (b"<html>slow down</html>", {"content-type": "text/html"}),
        (b'{"error": {"message": "x', {}),
        (b"{}", {"content-type": "application/json; charset=latin1"}),
        (b"slow down", {"content-encoding": "br"}),
    ],
)
@respx.mock
def test_a_429_is_asked_again_whatever_its_body_says(harness: _Harness, body: bytes, headers: dict[str, str]) -> None:
    answer = {"content-type": "application/json", "X-ELSPETH-LLM-Gateway-Contract": "1", **headers}
    respx.post(harness.url).mock(
        side_effect=lambda request: httpx.Response(429, stream=httpx.ByteStream(body), headers=answer, request=request)
    )
    with pytest.raises(LLMClientError) as caught:
        _query(harness, [ChatMessage(role="user", content="hello")])
    assert type(caught.value) is RateLimitError
    assert caught.value.retryable and caught.value.service_away


@pytest.mark.parametrize("finish", ["content_filter", "unfamiliar"])
@respx.mock
def test_http_service_failure_does_not_override_a_declared_stop(harness: _Harness, finish: str) -> None:
    body = _response(503).json()
    body["choices"][0]["finish_reason"] = finish
    respx.post(harness.url).respond(503, json=body, headers={"X-ELSPETH-LLM-Gateway-Contract": "1"})
    with pytest.raises(LLMClientError) as caught:
        _query(harness, [ChatMessage(role="user", content="hello")])
    http, llm = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
    assert not caught.value.retryable and caught.value.call_id == llm.call_id
    assert isinstance(caught.value, ContentPolicyError) is (finish == "content_filter")
    assert http.status is llm.status is CallStatus.ERROR
    assert llm.error_json is not None and json.loads(llm.error_json)["provider_cost"] == 0.0
    assert (llm.prompt_tokens, llm.completion_tokens) == (1, 1)


@pytest.mark.parametrize("missing_choices", [False, True], ids=["unrepresentable", "malformed"])
@respx.mock
def test_unrepresentable_usage_cannot_prevent_the_semantic_receipt(harness: _Harness, missing_choices: bool) -> None:
    body = _response().json()
    body["usage"]["prompt_tokens"] = 2**80
    if missing_choices:
        body["choices"] = []
    respx.post(harness.url).respond(200, json=body, headers={"X-ELSPETH-LLM-Gateway-Contract": "1"})
    with pytest.raises(LLMClientError) as caught:
        _query(harness, [ChatMessage(role="user", content="hello")])
    http, llm = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
    assert caught.value.retryable is missing_choices and caught.value.call_id == llm.call_id
    assert http.status is llm.status is CallStatus.ERROR
    expected_reason = "completion.invalid_envelope" if missing_choices else "json.canonical_limit"
    assert http.error_json is not None and json.loads(http.error_json)["reason"] == expected_reason
    assert (llm.prompt_tokens, llm.completion_tokens) == (None, 1)
    assert llm.error_json is not None and json.loads(llm.error_json)["provider_cost"] == 0.0


@pytest.mark.parametrize("harness", ["gateway"], indirect=True)
@pytest.mark.parametrize("status", [200, 400])
@respx.mock
def test_gateway_declared_policy_error_without_echoed_header_is_terminal(harness: _Harness, status: int) -> None:
    respx.post(harness.url).respond(status, json={"error": {"code": "content_policy_rejected"}})
    with pytest.raises(ContentPolicyError) as caught:
        _query(harness, [ChatMessage(role="user", content="hello")])
    http, llm = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
    assert http.status is llm.status is CallStatus.ERROR
    assert not caught.value.retryable and caught.value.call_id == llm.call_id


@pytest.mark.parametrize("signal", ["stop", "content_filter", "refusal", "unfamiliar"])
@respx.mock
def test_disallowed_tools_and_text_respect_terminal_signals(harness: _Harness, signal: str) -> None:
    body = _response().json()
    choice = body["choices"][0]
    choice["message"]["tool_calls"] = [{"type": "function", "function": {"name": "unexpected", "arguments": "{}"}}]
    if signal == "refusal":
        choice["message"]["refusal"] = "declared"
    else:
        choice["finish_reason"] = signal
    respx.post(harness.url).respond(200, json=body, headers={"X-ELSPETH-LLM-Gateway-Contract": "1"})
    if signal in {"stop", "refusal"}:
        with pytest.raises(LLMClientError) as caught:
            _query(harness, [ChatMessage(role="user", content="hello")])
        if signal == "stop":
            assert isinstance(caught.value, MalformedGenerationError)
            assert caught.value.reason == "unexpected_tool_calls"
        else:
            assert isinstance(caught.value, ContentPolicyError)
    else:
        _query(harness, [ChatMessage(role="user", content="hello")])
    http, llm = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
    assert http.status is CallStatus.SUCCESS
    assert llm.status is CallStatus.ERROR
    assert llm.error_json is not None and json.loads(llm.error_json)["retryable"] is (signal == "stop")


def _begin_comparison(harness: _Harness, mode: RunMode) -> AuditedCallModeSession:
    source = harness.setup
    assert harness.parent.operation_id is not None
    source.execution.complete_operation(
        harness.parent.operation_id, "completed", coordination_token=source.coordination_token, duration_ms=1.0
    )
    source.run_lifecycle.finalize_run(RunStatus.COMPLETED, coordination_token=source.coordination_token)
    source.factory.run_coordination.release_seat(token=source.coordination_token)
    current = make_comparison_run(source, mode)
    token = current.coordination_token
    current_op = current.execution.begin_operation(current.source_node_id, "source_load", coordination_token=token)
    harness.setup = current
    harness.parent = LLMAuditParent.for_operation(operation_id=current_op.operation_id, coordination_token=token)
    harness.provider._recorder = current.execution
    harness.provider._run_id = current.run_id
    return AuditedCallModeSession(
        current.factory,
        current_run_id=current.run_id,
        source_run_id=source.run_id,
        mode=mode,
        coordination_token=token,
    )


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@respx.mock
def test_final_header_refusal_settles_both_calls_and_replays_without_admission(harness: _Harness, mode: RunMode) -> None:
    governance = Mock(spec=LLMCallGovernance)
    governance.before_call.side_effect = ["first", "second"]
    governance.timestamp_for_outcome.return_value = None
    harness.provider._llm_call_governance = governance
    harness.provider._request_headers["Authorization"] = "Bearer "

    def invoke() -> list[Call]:
        assert harness.parent.operation_id is not None
        with pytest.raises(LLMClientError, match="Outbound HTTP header value rejected") as caught:
            _query(harness, [ChatMessage(role="user", content="hello")])
        calls = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
        http, llm = calls
        assert caught.value.call_id == llm.call_id and not caught.value.retryable
        assert (http.call_type, llm.call_type) == (CallType.HTTP, CallType.LLM)
        assert http.status is llm.status is CallStatus.ERROR
        assert http.response_ref is llm.response_ref is None
        assert http.latency_ms is llm.latency_ms is None
        assert http.limiter_wait_ms is llm.limiter_wait_ms is None
        assert llm.prompt_tokens is llm.completion_tokens is None
        assert http.error_json is not None and llm.error_json is not None
        assert json.loads(http.error_json) == {
            "type": InvalidHTTPHeaderValue.code,
            "message": InvalidHTTPHeaderValue.message,
            "request_sent": False,
        }
        assert json.loads(llm.error_json) == LLMCallError.invalid_header().to_dict()
        [event] = harness.events
        assert isinstance(event, ExternalCallCompleted) and event.status is CallStatus.ERROR and event.call_type is CallType.HTTP
        assert event.latency_ms is event.limiter_wait_ms is None
        harness.events.clear()
        return calls

    source = invoke()
    governance.before_call.assert_called_once_with()
    governance.after_call.assert_called_once_with("first", "first")
    session = _begin_comparison(harness, mode)
    harness.provider._call_mode_session = session
    current = invoke()
    if mode is RunMode.REPLAY:
        assert [call.source_call_id for call in current] == [call.call_id for call in source]
        governance.before_call.assert_called_once_with()
        governance.after_call.assert_called_once_with("first", "first")
    else:
        assert governance.before_call.call_count == governance.after_call.call_count == 2
        governance.after_call.assert_called_with("second", "second")
    assert not respx.calls.called
    session.assert_complete()


@respx.mock
def test_cancelled_acquire_settles_admitted_attempt_before_propagating_shutdown(harness: _Harness) -> None:
    """A real, occupied bucket sees shutdown at the first wait, after admission."""

    class ShutdownOnWait(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            self.set()
            return True

    assert harness.parent.operation_id is not None
    shutdown = ShutdownOnWait()
    registry = RateLimitRegistry(RuntimeRateLimitConfig(enabled=True, default_requests_per_minute=1, persistence_path=None, services={}))
    governance = Mock(spec=LLMCallGovernance)
    governance.before_call.return_value = "admitted"
    governance.timestamp_for_outcome.return_value = None
    harness.provider._llm_call_governance = governance
    try:
        limiter = RunRateLimitRegistry(registry, shutdown).get_limiter("chat")
        assert limiter.try_acquire()
        harness.provider._limiter = limiter
        with pytest.raises(InterruptedError) as interrupted:
            _query(harness, [ChatMessage(role="user", content="hello")])
    finally:
        registry.close()
    assert isinstance(interrupted.value, LimiterWaitInterrupted)
    assert isinstance(interrupted.value.__cause__, InterruptedError)
    assert shutdown.is_set() and not respx.calls.called
    governance.before_call.assert_called_once_with()
    governance.after_call.assert_called_once_with("admitted", "admitted")
    http, llm = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
    assert (http.call_type, llm.call_type, llm.call_id) == (CallType.HTTP, CallType.LLM, "admitted")
    assert http.status is llm.status is CallStatus.ERROR
    assert http.latency_ms is llm.latency_ms is None
    assert http.limiter_wait_ms is not None and http.limiter_wait_ms == llm.limiter_wait_ms
    assert http.response_ref is llm.response_ref is None
    assert llm.prompt_tokens is llm.completion_tokens is None
    assert http.error_json is not None and llm.error_json is not None
    transport = json.loads(http.error_json)
    semantic = json.loads(llm.error_json)
    assert transport == {
        "type": "InterruptedError",
        "message": "Limiter wait interrupted before dispatch",
        "request_sent": False,
    }
    assert semantic == {
        **transport,
        "retryable": False,
        "pricing_model": None,
        "provider_cost": None,
        "provider_cost_source": "not_available",
    }
    [event] = harness.events
    assert isinstance(event, ExternalCallCompleted) and event.call_type is CallType.HTTP and event.status is CallStatus.ERROR
    assert (event.latency_ms, event.limiter_wait_ms) == (None, http.limiter_wait_ms)


@dataclass
class _AttemptClock:
    """Advance only inside acquisition or dispatch, without sleeping."""

    now: float = 16.0
    wait: float = 2.0
    latency: float = 0.125
    refuse: bool = False

    def perf_counter(self) -> float:
        return self.now

    def acquire(self) -> None:
        self.now += self.wait
        if self.refuse:
            raise LimiterWaitExceeded("chat", 2.0)


@pytest.fixture
def attempt_clock(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> _AttemptClock:
    clock = _AttemptClock()
    monkeypatch.setattr(client_base, "time", clock)
    limiter = Mock(spec=LimiterProtocol)
    limiter.acquire.side_effect = clock.acquire
    harness.provider._limiter = limiter
    return clock


@pytest.mark.parametrize(
    "mode,source_refused,current_refused",
    [
        (RunMode.REPLAY, True, True),
        (RunMode.VERIFY, True, True),
        (RunMode.VERIFY, True, False),
        (RunMode.VERIFY, False, True),
    ],
)
@respx.mock
def test_limiter_refusal_settles_both_calls_and_replays_without_admission(
    harness: _Harness, attempt_clock: _AttemptClock, mode: RunMode, source_refused: bool, current_refused: bool
) -> None:
    admissions: list[str] = []
    settlements: list[tuple[str, str]] = []

    def admit() -> str:
        attempt = f"attempt-{len(admissions) + 1}"
        admissions.append(attempt)
        return attempt

    def settle(attempt: str, call_id: str) -> None:
        # The physical and semantic records must both be durable before settlement.
        assert harness.parent.operation_id is not None
        http, llm = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
        assert (http.call_type, llm.call_type, llm.call_id) == (CallType.HTTP, CallType.LLM, call_id)
        settlements.append((attempt, call_id))

    harness.provider._llm_call_governance = LLMCallGovernance(before_call=admit, after_call=settle)

    def dispatch(request: httpx.Request) -> httpx.Response:
        attempt_clock.now += attempt_clock.latency
        return _response()

    if not (source_refused and current_refused):
        respx.post(harness.url).mock(side_effect=dispatch)

    def invoke(refused: bool, expected_wait: float) -> list[Call]:
        assert harness.parent.operation_id is not None
        attempt_clock.refuse = refused
        timing = CallTiming()
        with pytest.raises(LimiterWaitExceeded) if refused else nullcontext():
            harness.provider.execute_query(
                [ChatMessage(role="user", content="hello")],
                model="test-model",
                temperature=0.0,
                max_tokens=32,
                audit_parent=harness.parent,
                timing=timing,
            )
        calls = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
        http, llm = calls
        assert (http.call_type, llm.call_type) == (CallType.HTTP, CallType.LLM)
        assert http.call_id != llm.call_id
        assert http.status is llm.status is (CallStatus.ERROR if refused else CallStatus.SUCCESS)
        assert timing.limiter_wait_ms == http.limiter_wait_ms == llm.limiter_wait_ms == expected_wait
        assert timing.latency_ms == http.latency_ms == llm.latency_ms == (None if refused else 125.0)
        [event] = harness.events
        assert isinstance(event, ExternalCallCompleted) and event.call_type is CallType.HTTP and event.status is http.status
        assert (event.latency_ms, event.limiter_wait_ms) == (timing.latency_ms, timing.limiter_wait_ms)
        harness.events.clear()
        if refused:
            assert http.response_ref is llm.response_ref is None
            assert llm.prompt_tokens is llm.completion_tokens is None
            assert http.error_json is not None and llm.error_json is not None
            expected = LimiterWaitExceeded("chat", 2.0).to_audit_dict()
            assert json.loads(http.error_json) == expected
            assert json.loads(llm.error_json) == {
                **expected,
                "retryable": False,
                "pricing_model": None,
                "provider_cost": None,
                "provider_cost_source": "not_available",
            }
        return calls

    source = invoke(source_refused, 2000.0)
    assert admissions == ["attempt-1"] and settlements == [("attempt-1", source[1].call_id)]
    assert source[1].call_id == "attempt-1"
    session = _begin_comparison(harness, mode)
    harness.provider._call_mode_session = session
    attempt_clock.wait = 3.0 if current_refused else 0.0
    replaying = mode is RunMode.REPLAY
    current = invoke(current_refused, 2000.0 if replaying else attempt_clock.wait * 1000)
    assert respx.calls.call_count == int(not source_refused) + int(not current_refused)
    assert attempt_clock.now == 16.0 + 2.0 + (0.0 if replaying else attempt_clock.wait) + 0.125 * respx.calls.call_count
    if replaying:
        assert admissions == ["attempt-1"] and settlements == [("attempt-1", source[1].call_id)]
        assert [call.source_call_id for call in current] == [call.call_id for call in source]
    else:
        assert admissions == ["attempt-1", "attempt-2"] and settlements == [(attempt, attempt) for attempt in admissions]
        assert current[1].call_id == "attempt-2"
        decisions = harness.setup.execution.get_verification_decisions_for_run(harness.provider._run_id)
        assert {decision.current_call_id: decision.is_match for decision in decisions} == {
            call.call_id: source_refused == current_refused for call in current
        }
    with pytest.raises(VerificationMismatchError, match="2 mismatches") if source_refused != current_refused else nullcontext():
        session.assert_complete()


@pytest.mark.parametrize("harness", ["gateway"], indirect=True)
@respx.mock
def test_gateway_readiness_refusal_stops_before_chat_admission(harness: _Harness, attempt_clock: _AttemptClock) -> None:
    assert harness.parent.operation_id is not None
    attempt_clock.refuse = True
    governance = Mock(spec=LLMCallGovernance)
    harness.provider._llm_call_governance = governance
    with pytest.raises(LimiterWaitExceeded):
        harness.provider.runtime_preflight(
            operation_id=harness.parent.operation_id,
            model="test-model",
            coordination_token=harness.setup.coordination_token,
            temperature=0.0,
        )
    assert not respx.calls.called
    governance.before_call.assert_not_called()
    governance.after_call.assert_not_called()
    [http] = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
    assert (http.call_type, http.status) == (CallType.HTTP, CallStatus.ERROR)
    assert (http.latency_ms, http.limiter_wait_ms) == (None, 2000.0)
    assert http.error_json is not None and json.loads(http.error_json) == LimiterWaitExceeded("chat", 2.0).to_audit_dict()


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@respx.mock
def test_recovered_http_envelope_keeps_each_semantic_receipt_and_reported_usage(
    harness: _Harness, mode: RunMode, attempt_clock: _AttemptClock
) -> None:
    """A malformed envelope makes both call rows errors. The next request is identical."""
    bad = _response().json()
    bad["choices"] = []
    bad["usage"] = {"prompt_tokens": 11, "completion_tokens": 4, "cost": 0.125}

    def malformed() -> httpx.Response:
        return httpx.Response(200, json=bad, headers={"X-ELSPETH-LLM-Gateway-Contract": "1"})

    responses = iter([malformed(), _response(), malformed(), _response()])

    def dispatch(request: httpx.Request) -> httpx.Response:
        attempt_clock.now += attempt_clock.latency
        attempt_clock.wait += 0.25
        attempt_clock.latency += 0.125
        return next(responses)

    route = respx.post(harness.url).mock(side_effect=dispatch)
    manager = RetryManager(RuntimeRetryConfig(max_attempts=2, base_delay=1.0, max_delay=2.0, jitter=0.0, exponential_base=2.0))

    def two_attempts() -> list[Call]:
        retried: list[BaseException] = []
        result = manager.execute_with_retry(
            lambda: harness.provider.execute_query(
                [ChatMessage(role="user", content="hello")], model="test-model", temperature=0.0, max_tokens=32, audit_parent=harness.parent
            ),
            is_retryable=lambda exc: isinstance(exc, LLMClientError) and exc.retryable,
            on_retry=lambda _index, error: retried.append(error),
            check_coordination_latch=None,
        )
        [rejection] = retried
        assert isinstance(rejection, MalformedGenerationError) and rejection.reason == "malformed_response"
        calls = harness.setup.execution.get_operation_calls(harness.parent.operation_id)
        first_http, first_llm, second_http, second_llm = calls
        assert first_http.status is first_llm.status is CallStatus.ERROR
        assert first_llm.call_id == rejection.call_id
        assert first_llm.response_ref is None
        assert (first_llm.prompt_tokens, first_llm.completion_tokens) == (11, 4)
        assert first_llm.error_json is not None and json.loads(first_llm.error_json)["provider_cost"] == 0.125
        assert second_http.status is second_llm.status is CallStatus.SUCCESS
        assert result.call_id == second_llm.call_id and result.content == "ok"
        return calls

    source = two_attempts()
    source_timings = [(125.0, 2000.0)] * 2 + [(250.0, 2250.0)] * 2
    assert [(call.latency_ms, call.limiter_wait_ms) for call in source] == source_timings
    session = _begin_comparison(harness, mode)
    harness.provider._call_mode_session = session
    current = two_attempts()
    expected_timings = source_timings if mode is RunMode.REPLAY else [(375.0, 2500.0)] * 2 + [(500.0, 2750.0)] * 2
    assert [(call.latency_ms, call.limiter_wait_ms) for call in current] == expected_timings
    session.assert_complete()
    assert {call.call_id for call in source}.isdisjoint(call.call_id for call in current)
    if mode is RunMode.REPLAY:
        assert [call.source_call_id for call in current] == [call.call_id for call in source]
        assert route.call_count == 2
    else:
        decisions = harness.setup.execution.get_verification_decisions_for_run(harness.provider._run_id)
        assert {decision.current_call_id: decision.is_match for decision in decisions} == {call.call_id: True for call in current}
        assert route.call_count == 4


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@pytest.mark.parametrize("change", [False, True], ids=["same-contract", "changed-contract"])
@respx.mock
def test_output_contract_classification_is_reproduced_before_semantic_append(harness: _Harness, mode: RunMode, change: bool) -> None:
    route = respx.post(harness.url).mock(return_value=_response())
    messages = [ChatMessage(role="user", content="hello")]

    def reject(content: str) -> TransformErrorReason:
        assert content == "ok"
        return {"reason": "json_parse_failed"}

    def dispatch(*, structured: bool) -> str | None:
        return harness.provider.execute_query(
            messages,
            model="test-model",
            temperature=0.0,
            max_tokens=32,
            audit_parent=harness.parent,
            completion_check=reject if structured else None,
        ).call_id

    source_id = dispatch(structured=True)
    execution = harness.setup.execution
    http, semantic = execution.get_operation_calls(harness.parent.operation_id)
    assert http.status is CallStatus.SUCCESS
    assert semantic.call_id == source_id and semantic.status is CallStatus.ERROR
    assert semantic.error_json is not None
    error = json.loads(semantic.error_json)
    assert error["message"] == "json_parse_failed" and error["retryable"] is True
    assert "completion_check" not in json.loads(route.calls[0].request.content)
    session = _begin_comparison(harness, mode)
    execution = harness.setup.execution
    harness.provider._call_mode_session = session
    if mode is RunMode.REPLAY and change:
        with pytest.raises(AuditIntegrityError, match="contradictory"):
            dispatch(structured=False)
        [replayed] = execution.get_operation_calls(harness.parent.operation_id)
        assert replayed.source_call_id == http.call_id
    else:
        current_id = dispatch(structured=not change)
        assert current_id is not None and current_id != source_id
        current_http, current_semantic = execution.get_operation_calls(harness.parent.operation_id)
        assert current_id == current_semantic.call_id
        assert current_http.status is CallStatus.SUCCESS
        assert current_semantic.status is (CallStatus.SUCCESS if change else CallStatus.ERROR)
        if mode is RunMode.REPLAY:
            assert current_semantic.source_call_id == source_id
        else:
            decisions = execution.get_verification_decisions_for_run(harness.provider._run_id)
            assert {decision.current_call_id: decision.is_match for decision in decisions} == {
                current_http.call_id: True,
                current_id: not change,
            }
        if change:
            with pytest.raises(VerificationMismatchError):
                session.assert_complete()
        else:
            session.assert_complete()
    assert route.call_count == (1 if mode is RunMode.REPLAY else 2)


@pytest.mark.parametrize(
    ("mode", "change"),
    [
        pytest.param(RunMode.REPLAY, None, id="replay-match"),
        pytest.param(RunMode.REPLAY, "status", id="replay-status"),
        pytest.param(RunMode.REPLAY, "retryable", id="replay-retryable-type"),
        pytest.param(RunMode.VERIFY, None, id="verify-forward-match"),
        pytest.param(RunMode.VERIFY, "status", id="verify-forward-status"),
    ],
)
@respx.mock
def test_nested_completion_reuses_each_source_call_once(harness: _Harness, mode: RunMode, change: str | None) -> None:
    assert harness.parent.operation_id is not None
    body = _response().json()
    body["choices"][0]["finish_reason"] = "length"
    route = respx.post(harness.url).respond(200, json=body, headers={"X-ELSPETH-LLM-Gateway-Contract": "1"})
    messages = [ChatMessage(role="user", content="hello")]
    _query(harness, messages)
    execution = harness.setup.factory.execution
    source_calls = {call.call_type: call for call in execution.get_operation_calls(harness.parent.operation_id)}
    _begin_comparison(harness, mode)

    session = Mock(spec=CallModeSession)
    session.mode = mode

    def evidence_for(call_type: CallType) -> ReplayCallEvidence:
        call = source_calls[call_type]
        assert call.response_ref is not None
        status = call.status
        error = None if call.error_json is None else json.loads(call.error_json)
        if call_type is CallType.LLM:
            if change == "status":
                status, error = CallStatus.SUCCESS, None
            elif change == "retryable":
                assert error is not None
                error["retryable"] = 0
        return ReplayCallEvidence(
            call.call_id,
            status,
            json.loads(harness.store.retrieve(call.response_ref)),
            error,
            call.latency_ms,
        )

    def verify(**kwargs: object) -> None:
        call_type = kwargs["call_type"]
        assert isinstance(call_type, CallType)
        evidence = evidence_for(call_type)
        if kwargs["live_status"] is not evidence.status:
            raise VerificationMismatchError("completion settlement differs")
        assert kwargs["live_response_data"] == deep_thaw(evidence.response_data)
        assert kwargs["live_error_data"] == deep_thaw(evidence.error_data)

    session.replay_call.side_effect = lambda **kwargs: evidence_for(kwargs["call_type"])
    session.verify_call.side_effect = verify
    harness.provider._call_mode_session = session
    if change is not None:
        error = AuditIntegrityError if mode is RunMode.REPLAY else VerificationMismatchError
        with pytest.raises(
            error, match=r"contradictory usable-response classification|completion settlement differs|response differs from its source call"
        ):
            _query(harness, messages)
    else:
        _query(harness, messages)
    settlement = session.replay_call if mode is RunMode.REPLAY else session.verify_call
    assert [call.kwargs["call_type"] for call in settlement.call_args_list] == [CallType.HTTP, CallType.LLM]
    assert route.call_count == (1 if mode is RunMode.REPLAY else 2)
    calls = execution.get_operation_calls(harness.parent.operation_id)
    if mode is RunMode.REPLAY:
        expected = [CallType.HTTP] if change is not None else [CallType.HTTP, CallType.LLM]
        assert [call.source_call_id for call in calls] == [source_calls[kind].call_id for kind in expected]


@pytest.mark.parametrize("finish", ["stop", "length", "content_filter"])
@respx.mock
def test_preflight_completion_keeps_transport_and_semantic_verdicts(harness: _Harness, finish: str) -> None:
    assert harness.parent.operation_id is not None
    headers = {"X-ELSPETH-LLM-Gateway-Contract": "1"}
    if isinstance(harness.provider, gateway.GatewayLLMProvider):
        respx.get(f"{harness.provider._readyz_base_url()}/readyz").respond(
            200,
            headers=headers,
            json={
                "ready": True,
                "contract_major": 1,
                "model_aliases": ["test-model"],
                "capabilities": ["text", "usage"],
                "adapter": {"name": "reference_v1_invoke", "version": "1.0.0", "adapter_api_major": 1, "fingerprint": "abc123"},
                "errors": [],
            },
        )
    body = _response().json()
    body["choices"][0]["finish_reason"] = finish
    route = respx.post(harness.url).respond(200, json=body, headers=headers)
    with nullcontext() if finish == "stop" else pytest.raises(LLMClientError):
        harness.provider.runtime_preflight(
            operation_id=harness.parent.operation_id,
            model="test-model",
            temperature=0.0,
            coordination_token=harness.setup.coordination_token,
        )
    assert route.call_count == 1
    http, llm = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)[-2:]
    assert (http.call_type, http.status) == (CallType.HTTP, CallStatus.SUCCESS)
    assert (llm.call_type, llm.status) == (CallType.LLM, CallStatus.SUCCESS if finish == "stop" else CallStatus.ERROR)


@pytest.mark.parametrize(
    ("status", "expected_type", "retryable", "service_away", "refusal"),
    [
        (200, LLMClientError, True, False, None),
        (401, LLMClientError, False, False, "key_refused"),
        (429, RateLimitError, True, True, None),
        (503, ServerError, True, True, None),
    ],
)
@respx.mock
def test_repeated_request_key_preserves_provider_verdict_and_stays_out_of_storage(
    harness: _Harness,
    status: int,
    expected_type: type[LLMClientError],
    retryable: bool,
    service_away: bool,
    refusal: str | None,
) -> None:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        sent.append(key)
        message = "ordinary provider error" if len(sent) == 1 else key
        return httpx.Response(
            status,
            headers={"content-type": "application/json", "X-ELSPETH-LLM-Gateway-Contract": "1"},
            json={"error": {"message": message}},
        )

    respx.post(harness.url).mock(side_effect=answer)

    def invoke() -> LLMClientError:
        with pytest.raises(expected_type) as caught:
            _query(harness, [ChatMessage(role="user", content="Summarise the text.")])
        error = caught.value
        assert (error.retryable, error.service_away, error.refusal) == (retryable, service_away, refusal)
        return error

    ordinary = invoke()
    repeated = invoke()
    assert type(repeated) is type(ordinary)
    [key] = set(sent)
    with harness.setup.db.engine.connect() as connection:
        rows = [row for table in metadata.tables.values() for row in connection.execute(select(table))]
        refs = connection.execute(select(calls_table.c.request_ref, calls_table.c.response_ref)).all()
    kept = [harness.store.retrieve(ref) for pair in refs for ref in pair if ref is not None]
    assert kept and rows and key not in repr((ordinary, repeated, rows, harness.events))
    assert not any(key.encode() in content for content in kept)


@respx.mock
def test_image_noncanonical_integer_records_bounded_refusal(harness: _Harness) -> None:
    image = ImagePart.from_bytes(format="png", data=b"\x89PNG\r\n\x1a\nprivate-image-marker", blob_ref=None)
    digits = sys.get_int_max_str_digits()
    assert digits > 0
    body = b'{"private-provider-marker":' + b"9" * (digits + 1) + b"}"
    headers = {"content-type": "application/json", "X-ELSPETH-LLM-Gateway-Contract": "1"}
    route = respx.post(harness.url).mock(return_value=httpx.Response(200, headers=headers, content=body))
    with pytest.raises(LLMClientError) as caught:
        _query(harness, [ChatMessage(role="user", content=(image,))])
    assert route.call_count == 1 and not caught.value.retryable
    assert isinstance(caught.value.__cause__, HTTPResponseAuditRejectedError)
    calls = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert len(calls) == 2 and {call.call_type for call in calls} == {CallType.HTTP, CallType.LLM}
    for call in calls:
        assert call.status is CallStatus.ERROR and call.error_json is not None
        assert "private-provider-marker" not in call.error_json
        if call.call_type is CallType.HTTP:
            assert json.loads(call.error_json)["type"] == "HTTPResponseAuditRejectedError"
            assert call.response_ref is not None
            assert json.loads(harness.store.retrieve(call.response_ref)) == {
                "status_code": 200,
                "headers": {},
                "body_size": len(body),
                "body": {"_redacted": True, "_reason": "audit_response_rejected"},
            }
        else:
            assert call.response_ref is None
    for event in harness.events:
        if isinstance(event, ExternalCallCompleted) and event.response_payload is not None:
            retained = json.dumps(event.response_payload.to_dict())
            assert "private-provider-marker" not in retained and "body_b64" not in retained


@pytest.mark.parametrize("outcome", ["success", "provider_error", "network_error"])
@respx.mock
def test_image_wire_is_preserved_but_every_retained_request_is_bytes_free(harness: _Harness, outcome: str) -> None:
    image = ImagePart.from_bytes(format="png", data=b"\x89PNG\r\n\x1a\nprivate-image-marker", blob_ref=None)
    messages = [ChatMessage(role="user", content=(image,))]
    route = respx.post(harness.url)
    if outcome == "network_error":
        route.mock(side_effect=httpx.ConnectError("connection refused"))
    else:
        route.mock(return_value=_response(200 if outcome == "success" else 503))
    if outcome == "success":
        _query(harness, messages)
    else:
        with pytest.raises(LLMClientError):
            _query(harness, messages)

    encoded_image = base64.b64encode(image.data).decode("ascii")
    assert encoded_image in route.calls[0].request.content.decode()
    calls = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert {call.call_type for call in calls} == {CallType.HTTP, CallType.LLM}
    for call in calls:
        assert call.request_ref is not None
        retained = harness.store.retrieve(call.request_ref)
        assert encoded_image.encode() not in retained
        assert b"data:image/" not in retained
        assert image.sha256.encode() in retained
        payload = json.loads(retained)
        recorded_messages = payload["json"]["messages"] if call.call_type is CallType.HTTP else payload["messages"]
        assert recorded_messages == audit_messages(messages)
    for event in harness.events:
        if isinstance(event, ExternalCallCompleted):
            assert event.request_payload is not None
            assert encoded_image not in json.dumps(event.request_payload.to_dict())


@respx.mock
def test_text_only_http_request_keeps_its_existing_shape(harness: _Harness) -> None:
    messages = [ChatMessage(role="user", content="hello")]
    route = respx.post(harness.url).mock(return_value=_response())
    _query(harness, messages)
    call = next(
        call for call in harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id) if call.call_type is CallType.HTTP
    )
    assert call.request_ref is not None
    retained = json.loads(harness.store.retrieve(call.request_ref))
    assert retained["json"] == json.loads(route.calls[0].request.content)


@respx.mock
def test_nullable_number_and_enum_schema_survive_the_http_request(harness: _Harness) -> None:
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
    # Snapshot before dispatch so an in-place adapter mutation cannot change
    # both the submitted object and the expected result.
    expected = json.dumps(response_format, sort_keys=True)
    route = respx.post(harness.url).mock(return_value=_response())

    harness.provider.execute_query(
        [ChatMessage(role="user", content="Assess the colour.")],
        model="test-model",
        temperature=0.0,
        max_tokens=32,
        audit_parent=harness.parent,
        response_format=response_format,
    )

    assert len(route.calls) == 1
    sent = json.loads(route.calls[0].request.content)
    assert json.dumps(sent["response_format"], sort_keys=True) == expected


@respx.mock
def test_image_identity_changes_both_transport_and_semantic_request_hashes(harness: _Harness) -> None:
    respx.post(harness.url).mock(return_value=_response())
    for marker in (b"first", b"second"):
        image = ImagePart.from_bytes(format="png", data=b"\x89PNG\r\n\x1a\n" + marker, blob_ref=None)
        _query(harness, [ChatMessage(role="user", content=(image,))])
    calls = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    for call_type in (CallType.HTTP, CallType.LLM):
        requests = [call.request_hash for call in calls if call.call_type is call_type]
        assert len(requests) == 2
        assert requests[0] != requests[1]


@pytest.mark.parametrize("status", [200, 503])
@pytest.mark.parametrize("encoding_variant", ["standard", "unpadded", "urlsafe_unpadded", "hex", "byte_array", "percent"])
@pytest.mark.parametrize(
    "echo_form",
    [
        "content",
        "metadata",
        "escaped_slashes",
        "unicode",
        "header",
        "late_duplicate",
        "late_duplicate_utf16",
        "late_duplicate_utf32",
        "malformed_prefix",
        "malformed_prefix_utf16",
        "malformed_prefix_utf32",
    ],
)
@pytest.mark.parametrize("separator", ["", " \n\t"])
@respx.mock
def test_submitted_image_echo_is_rejected_before_any_audit_or_telemetry_egress(
    harness: _Harness, status: int, echo_form: str, separator: str, encoding_variant: str
) -> None:
    image = ImagePart.from_bytes(format="png", data=b"\x89PNG\r\n\x1a\n" + b"\xff" * 8, blob_ref=None)
    encoded = base64.b64encode(image.data).decode("ascii")
    if encoding_variant == "unpadded":
        encoded = encoded.rstrip("=")
    elif encoding_variant == "urlsafe_unpadded":
        encoded = base64.urlsafe_b64encode(image.data).decode("ascii").rstrip("=")
    elif encoding_variant == "hex":
        encoded = image.data.hex().upper()
    elif encoding_variant == "byte_array":
        encoded = json.dumps(list(image.data), separators=(",", ":"))
    elif encoding_variant == "percent":
        encoded = "".join(f"%{ord(char):02x}" for char in encoded)
    echo = separator.join(encoded[index : index + 4] for index in range(0, len(encoded), 4))
    if encoding_variant == "byte_array":
        echo = encoded.replace(",", "," + separator)
    data_url = echo if encoding_variant in {"hex", "byte_array"} else f"data:image/png;base64,{echo}"
    payload = _response().json()
    headers = {"content-type": "application/json", "X-ELSPETH-LLM-Gateway-Contract": "1"}
    if echo_form == "content":
        payload["choices"][0]["message"]["content"] = data_url
    elif echo_form == "header":
        headers["X-Provider-Debug"] = echo
    else:
        payload["diagnostic"] = {"submitted_image": data_url}
    body = json.dumps(payload)
    if echo_form == "escaped_slashes":
        assert "/" in data_url or encoding_variant in {"hex", "byte_array"}
        body = body.replace("/", "\\/")
    elif echo_form == "unicode":
        body = body.replace(json.dumps(echo)[1:-1], "".join(f"\\u{ord(char):04x}" for char in echo))
    elif echo_form.startswith("malformed_prefix"):
        body = '"broken "' + "".join(f"\\u{ord(char):04x}" for char in echo) + '"'
    elif echo_form.startswith("late_duplicate"):
        # Sensitive headers suppress exact transport retention. The parsed last
        # duplicate key and first 10KB diagnostic cannot stand in for the wire.
        if echo_form == "late_duplicate":
            headers["set-cookie"] = "session=private"
        escaped = "".join(f"\\u{ord(char):04x}" for char in echo)
        body = '{"padding":"' + "x" * 11000 + '","echo":"' + escaped + '","echo":"safe"}'
    encoding = {
        "late_duplicate_utf16": "utf-16",
        "late_duplicate_utf32": "utf-32",
        "malformed_prefix_utf16": "utf-16",
        "malformed_prefix_utf32": "utf-32",
    }.get(echo_form, "utf-8")
    headers["content-type"] = f"application/json; charset={encoding}"
    respx.post(harness.url).mock(return_value=httpx.Response(status, headers=headers, content=body.encode(encoding)))
    with pytest.raises(LLMClientError) as caught:
        _query(harness, [ChatMessage(role="user", content=(image,))])
    assert not caught.value.retryable
    assert encoded not in str(caught.value)
    calls = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert {call.call_type for call in calls} == {CallType.HTTP, CallType.LLM}
    assert all(call.status is CallStatus.ERROR for call in calls)
    for call in calls:
        if echo_form.startswith("malformed_prefix") and call.call_type is CallType.HTTP:
            assert call.error_json is not None
            assert json.loads(call.error_json)["type"] == "HTTPResponseAuditRejectedError"
        for ref in (call.request_ref, call.response_ref):
            if ref is not None:
                retained = harness.store.retrieve(ref)
                assert encoded.encode() not in retained
                assert data_url.encode() not in retained
                assert b"body_b64" not in retained
                assert b"submitted_image" not in retained
                assert b"X-Provider-Debug" not in retained
    for event in harness.events:
        if isinstance(event, ExternalCallCompleted):
            for payload in (event.request_payload, event.response_payload):
                if payload is not None:
                    retained = json.dumps(payload.to_dict())
                    assert encoded not in retained
                    assert data_url not in retained


@pytest.mark.parametrize("separator", ["", " ", "\t", "\f", "\v"])
@pytest.mark.parametrize("error_source", ["literal", "h11_repr"])
@pytest.mark.parametrize("encoding_variant", ["standard", "urlsafe_unpadded", "hex", "byte_array", "percent"])
@respx.mock
def test_protocol_error_image_echo_is_refused_before_error_audit_and_tracing(
    harness: _Harness, separator: str, error_source: str, encoding_variant: str
) -> None:
    image = ImagePart.from_bytes(format="png", data=b"\x89PNG\r\n\x1a\n" + b"\xff" * 8, blob_ref=None)
    encoded = (
        base64.urlsafe_b64encode(image.data).decode().rstrip("=")
        if encoding_variant == "urlsafe_unpadded"
        else base64.b64encode(image.data).decode()
    )
    if encoding_variant == "hex":
        encoded = image.data.hex().upper()
    elif encoding_variant == "byte_array":
        encoded = json.dumps(list(image.data), separators=(",", ":"))
    elif encoding_variant == "percent":
        encoded = "".join(f"%{ord(char):02x}" for char in encoded)
    echo = separator.join(encoded[index : index + 4] for index in range(0, len(encoded), 4))
    if encoding_variant == "byte_array":
        echo = encoded.replace(",", "," + separator)
    error_message = "illegal status line: " + echo
    if error_source == "h11_repr":
        stream = httpcore.MockStream([echo.encode() + b"\r\n\r\n"])
        connection = httpcore.HTTP11Connection(httpcore.Origin(b"http", b"example.test", 80), stream)
        with pytest.raises(httpcore.RemoteProtocolError) as protocol_error:
            connection.request("GET", "http://example.test/")
        error_message = str(protocol_error.value)
        assert repr(bytearray(echo.encode())) in error_message
    respx.post(harness.url).mock(side_effect=httpx.RemoteProtocolError(error_message))
    with pytest.raises(LLMClientError) as caught:
        _query(harness, [ChatMessage(role="user", content=(image,))])
    assert not caught.value.retryable
    assert echo not in str(caught.value)
    calls = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert {call.call_type for call in calls} == {CallType.HTTP, CallType.LLM}
    for call in calls:
        assert call.status is CallStatus.ERROR
        assert call.error_json is not None
        assert echo not in json.loads(call.error_json)["message"]
        if call.response_ref is not None:
            assert encoded.encode() not in harness.store.retrieve(call.response_ref)
    assert echo not in str(harness.events)


def test_provider_sets_explicit_decoded_and_encoded_response_limits(harness: _Harness) -> None:
    client = harness.provider._get_http_client(harness.parent)
    try:
        assert client._max_response_body_bytes == 16 * 1024 * 1024
        assert client._max_encoded_response_bytes == 16 * 1024 * 1024
    finally:
        harness.provider._release_http_client(harness.parent.cache_key)


@pytest.mark.parametrize("separator", ["", " "])
@respx.mock
def test_response_limit_error_cannot_retain_image_echo_in_headers(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, separator: str
) -> None:
    monkeypatch.setattr(openrouter, "_MAX_RESPONSE_BODY_BYTES", 1024)
    monkeypatch.setattr(gateway, "_MAX_RESPONSE_BODY_BYTES", 1024)
    image = ImagePart.from_bytes(format="png", data=b"\x89PNG\r\n\x1a\nprivate-image", blob_ref=None)
    encoded = base64.b64encode(image.data).decode()
    echo = separator.join(encoded[index : index + 4] for index in range(0, len(encoded), 4))
    respx.post(harness.url).mock(return_value=httpx.Response(503, headers={"x-debug": echo}, content=b"x" * 1025))
    with pytest.raises(LLMClientError) as caught:
        _query(harness, [ChatMessage(role="user", content=(image,))])
    assert not caught.value.retryable
    calls = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert {call.call_type for call in calls} == {CallType.HTTP, CallType.LLM}
    for call in calls:
        assert call.status is CallStatus.ERROR
        if call.response_ref is not None:
            retained = harness.store.retrieve(call.response_ref)
            assert encoded.encode() not in retained
            assert b"x-debug" not in retained
    assert encoded not in str(harness.events)


@pytest.mark.parametrize("outcome", ["success", "provider_error", "cap_error"])
@respx.mock
def test_admission_programming_error_propagates_without_audit_or_telemetry(outcome: str) -> None:
    recorder = Mock(spec=CallRecorder)
    recorder.begin_call.side_effect = partial(begin_recording, recorder)
    recorder.allocate_operation_call_index.return_value = 0
    events: list[TelemetryEvent] = []
    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        execution=recorder,
        state_id=None,
        operation_id="operation-1",
        run_id="run-1",
        telemetry_emit=events.append,
        max_response_body_bytes=1024,
        **mock_audit_authority(),
    )
    body = b"x" * 1025 if outcome == "cap_error" else b'{"ok":true}'
    respx.post("https://provider.example/raw").mock(return_value=httpx.Response(503 if outcome == "provider_error" else 200, content=body))

    def broken_admission(response: HTTPCallResponse, body: bytes) -> bool:
        raise TypeError("admission programming bug")

    try:
        with pytest.raises(TypeError, match="admission programming bug"):
            client.post("https://provider.example/raw", response_classifier=accept_http_response, response_admission=broken_admission)
        recorder.record_operation_call.assert_not_called()
        assert not events
    finally:
        client.close()


class _Stream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.yielded: list[bytes] = []
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            self.yielded.append(chunk)
            yield chunk

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("status", [200, 503])
@pytest.mark.parametrize("encoding", ["identity", "gzip", "deflate"])
@pytest.mark.parametrize("length_headers", [{}, {"content-length": "1"}, {"transfer-encoding": "chunked"}])
@respx.mock
def test_oversized_response_stops_before_parse_and_keeps_only_bounded_error_evidence(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, status: int, encoding: str, length_headers: dict[str, str]
) -> None:
    monkeypatch.setattr(openrouter, "_MAX_RESPONSE_BODY_BYTES", 1024)
    monkeypatch.setattr(gateway, "_MAX_RESPONSE_BODY_BYTES", 1024)
    monkeypatch.setattr(openrouter, "_MAX_ENCODED_RESPONSE_BYTES", 4096)
    monkeypatch.setattr(gateway, "_MAX_ENCODED_RESPONSE_BYTES", 4096)
    settlements: list[tuple[str, str]] = []
    harness.provider._llm_call_governance = LLMCallGovernance(
        before_call=lambda: "attempt-1", after_call=lambda attempt, call_id: settlements.append((attempt, call_id))
    )
    body = b"private-provider-body" * 1024
    encoded = gzip.compress(body) if encoding == "gzip" else zlib.compress(body) if encoding == "deflate" else body
    stream = _Stream([encoded[:1025], encoded[1025:]])
    respx.post(harness.url).mock(
        return_value=httpx.Response(
            status,
            headers={"content-type": "application/octet-stream", "content-encoding": encoding, **length_headers},
            stream=stream,
        )
    )
    with pytest.raises(LLMClientError) as failure:
        _query(harness, [ChatMessage(role="user", content="hello")])
    assert failure.value.retryable is False
    assert "private-provider-body" not in str(failure.value)
    assert stream.closed
    if encoding == "identity":
        assert stream.yielded == [encoded[:1025]]
    calls = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert {call.call_type for call in calls} == {CallType.HTTP, CallType.LLM}
    assert all(call.status is CallStatus.ERROR for call in calls)
    transport_call = next(call for call in calls if call.call_type is CallType.HTTP)
    assert transport_call.response_ref is not None
    evidence = json.loads(harness.store.retrieve(transport_call.response_ref))
    assert evidence["body"]["_truncated"] is True
    assert evidence["body"]["_captured_body"] is False
    assert b"private-provider-body" not in harness.store.retrieve(transport_call.response_ref)
    assert harness.provider._http_clients == {}
    assert harness.provider._http_client_refs == {}
    semantic_call = next(call for call in calls if call.call_type is CallType.LLM)
    assert settlements == [("attempt-1", semantic_call.call_id)]


@pytest.mark.parametrize("encoding", ["identity", "gzip", "deflate"])
@respx.mock
def test_response_at_decoded_limit_succeeds(harness: _Harness, monkeypatch: pytest.MonkeyPatch, encoding: str) -> None:
    monkeypatch.setattr(openrouter, "_MAX_RESPONSE_BODY_BYTES", 1024)
    monkeypatch.setattr(gateway, "_MAX_RESPONSE_BODY_BYTES", 1024)
    body = _response().content
    body += b" " * (1024 - len(body))
    encoded = gzip.compress(body) if encoding == "gzip" else zlib.compress(body) if encoding == "deflate" else body
    respx.post(harness.url).mock(
        return_value=httpx.Response(
            200,
            headers={
                "content-type": "application/json",
                "content-encoding": encoding,
                "X-ELSPETH-LLM-Gateway-Contract": "1",
            },
            stream=_Stream([encoded]),
        )
    )
    _query(harness, [ChatMessage(role="user", content="hello")])


@pytest.mark.parametrize("failure", ["encoded_limit", "unsupported_encoding", "invalid_gzip"])
@respx.mock
def test_encoding_failures_distinguish_malformed_body_from_local_limits(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr(openrouter, "_MAX_ENCODED_RESPONSE_BYTES", 1024)
    monkeypatch.setattr(gateway, "_MAX_ENCODED_RESPONSE_BYTES", 1024)
    encoding = "br" if failure == "unsupported_encoding" else "gzip" if failure == "invalid_gzip" else "identity"
    body = b"private-provider-body" * 1024 if failure == "encoded_limit" else b"invalid compressed data"
    respx.post(harness.url).mock(return_value=httpx.Response(200, headers={"content-encoding": encoding}, stream=_Stream([body])))
    with pytest.raises(LLMClientError) as caught:
        _query(harness, [ChatMessage(role="user", content="hello")])
    assert caught.value.retryable is (failure == "invalid_gzip")
    if failure == "invalid_gzip":
        assert isinstance(caught.value, MalformedGenerationError)
        assert caught.value.reason == "malformed_response"
    calls = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert {call.call_type for call in calls} == {CallType.HTTP, CallType.LLM}
    assert all(call.status is CallStatus.ERROR for call in calls)
    http_call = next(call for call in calls if call.call_type is CallType.HTTP)
    assert http_call.response_ref is not None
    evidence = json.loads(harness.store.retrieve(http_call.response_ref))
    assert evidence["body"]["_truncated"] is True
    assert evidence["body"]["_captured_body"] is False


@respx.mock
def test_runtime_preflight_uses_bounded_transport(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(openrouter, "_MAX_RESPONSE_BODY_BYTES", 1024)
    monkeypatch.setattr(gateway, "_MAX_RESPONSE_BODY_BYTES", 1024)
    if isinstance(harness.provider, gateway.GatewayLLMProvider):
        route = respx.get(f"{harness.provider._readyz_base_url()}/readyz")
        expected_call_types = {CallType.HTTP}
    else:
        route = respx.post(harness.url)
        expected_call_types = {CallType.HTTP, CallType.LLM}
    route.mock(return_value=httpx.Response(200, stream=_Stream([b"x" * 1025, b"must-not-read"])))
    assert harness.parent.operation_id is not None
    with pytest.raises(LLMClientError) as caught:
        harness.provider.runtime_preflight(
            operation_id=harness.parent.operation_id,
            model="test-model",
            temperature=0.0,
            coordination_token=harness.setup.coordination_token,
        )
    assert not caught.value.retryable
    calls = harness.setup.factory.execution.get_operation_calls(harness.parent.operation_id)
    assert {call.call_type for call in calls} == expected_call_types
    assert all(call.status is CallStatus.ERROR for call in calls)


@pytest.mark.parametrize(
    ("mode", "echo_source"),
    [
        (RunMode.REPLAY, "wire"),
        (RunMode.VERIFY, "wire"),
        (RunMode.REPLAY, "archived_body"),
        (RunMode.REPLAY, "archived_header"),
        (RunMode.REPLAY, "archived_error"),
    ],
)
@pytest.mark.parametrize("echo", [False, True])
@pytest.mark.parametrize("separator", ["", "\n\t"])
@pytest.mark.parametrize("encoding_variant", ["standard", "urlsafe_unpadded", "hex", "byte_array", "percent"])
@respx.mock
def test_http_audit_projection_also_binds_replay_verify_and_telemetry(
    mode: RunMode, echo: bool, separator: str, echo_source: str, encoding_variant: str
) -> None:
    image = ImagePart.from_bytes(format="png", data=b"\x89PNG\r\n\x1a\nprivate-image-marker", blob_ref=None)
    messages = [ChatMessage(role="user", content=(image,))]
    wire = {"messages": wire_messages(messages)}
    audit = {"messages": audit_messages(messages)}
    encoded = base64.b64encode(image.data).decode()
    if encoding_variant == "urlsafe_unpadded":
        encoded = base64.urlsafe_b64encode(image.data).decode().rstrip("=")
    elif encoding_variant == "hex":
        encoded = image.data.hex()
    elif encoding_variant == "byte_array":
        encoded = json.dumps(list(image.data), separators=(",", ":"))
    elif encoding_variant == "percent":
        encoded = "".join(f"%{ord(char):02x}" for char in encoded)
    response_body = separator.join(encoded[index : index + 4] for index in range(0, len(encoded), 4)) if echo else "ok"
    if echo and encoding_variant == "byte_array":
        response_body = encoded.replace(",", "," + separator)
    wire_body = response_body if echo_source == "wire" else "ok"
    session = Mock(spec=CallModeSession)
    session.mode = mode
    session.admit_verify_call.return_value = "source-call"
    session.replay_call.return_value = ReplayCallEvidence(
        source_call_id="source-call",
        status=CallStatus.ERROR if echo_source == "archived_error" else CallStatus.SUCCESS,
        response_data={
            "status_code": 503 if echo_source == "archived_error" else 200,
            "headers": {"x-debug": response_body} if echo_source == "archived_header" else {},
            "body_size": len(wire_body),
            "body": response_body if echo_source in {"wire", "archived_body"} else "ok",
            "transport": {
                "body_b64": base64.b64encode(wire_body.encode()).decode(),
                "headers": [],
                "request_url": "https://example.com/raw",
            },
        },
        error_data={"type": "HTTPError", "message": response_body if echo else "HTTP 503", "status_code": 503}
        if echo_source == "archived_error"
        else None,
        latency_ms=0.1,
    )
    recorder = Mock(spec=CallRecorder)
    recorder.begin_call.side_effect = partial(begin_recording, recorder)
    recorder.allocate_operation_call_index.return_value = 0
    call = Mock(spec=Call)
    call.call_id = "current-call"
    recorder.record_operation_call.return_value = call
    events: list[TelemetryEvent] = []
    route = respx.post("https://example.com/raw").mock(return_value=httpx.Response(200, text=response_body))
    network_guard = (
        patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("unexpected network"))
        if mode is RunMode.REPLAY
        else nullcontext()
    )
    with (
        network_guard,
        closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                execution=recorder,
                state_id=None,
                operation_id="operation-1",
                run_id="run-1",
                telemetry_emit=events.append,
                call_mode_session=session,
                **mock_audit_authority(),
            )
        ) as client,
    ):
        if echo:
            error = AuditIntegrityError if mode is RunMode.REPLAY else HTTPResponseAuditRejectedError
            with pytest.raises(error):
                client.post(
                    "https://example.com/raw",
                    response_classifier=accept_http_response,
                    json=wire,
                    audit_json=audit,
                    response_admission=lambda response, body: image_response_is_audit_safe(messages, response, body=body),
                )
            assert response_body not in str(recorder.record_operation_call.call_args)
            assert response_body not in str(events)
            if mode is RunMode.REPLAY:
                assert not route.called
                recorder.record_operation_call.assert_not_called()
                assert not events
            else:
                verified = session.verify_call.call_args.kwargs
                assert verified["live_status"] is CallStatus.ERROR
                assert response_body not in json.dumps(verified["live_response_data"])
            return
        response = client.post("https://example.com/raw", response_classifier=accept_http_response, json=wire, audit_json=audit)
        if mode is RunMode.REPLAY:
            assert not route.called
            compared = session.replay_call.call_args.kwargs["request_data"]
        else:
            assert json.loads(route.calls[0].request.content) == wire
            compared = session.admit_verify_call.call_args.kwargs["request_data"]
            assert session.verify_call.call_args.kwargs["request_data"] == compared
        assert response.text == "ok"
        assert compared["json"] == audit
        retained = recorder.record_operation_call.call_args.kwargs["request_data"].to_dict()
        assert retained == compared
        assert len(events) == 1
        event = events[0]
        assert isinstance(event, ExternalCallCompleted)
        assert event.request_hash == stable_hash(compared)
        assert event.request_payload is not None
        assert event.request_payload.to_dict() == compared
        assert "data:image/" not in json.dumps(compared)
