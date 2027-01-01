"""Inspect the durable requests from inside each admitted dispatch."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import Mock, create_autospec, patch

import httpx
import pytest

from elspeth.contracts import Call, CallStatus, CallType
from elspeth.contracts.call_dispatch import InvalidCallRequest
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.contexts import LimiterProtocol
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.contracts.generation import LLMClientError
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.http_policy import HTTPAuditPolicy
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.contracts.limiter_wait import LimiterWaitClock
from elspeth.core.security.web import SSRFSafeRequest
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient
from elspeth.plugins.infrastructure.clients.llm import AuditedLLMClient
from elspeth.plugins.transforms.llm.provider import LLMAuditParent
from elspeth.plugins.transforms.llm.providers.gateway import GatewayLLMProvider
from elspeth.plugins.transforms.llm.providers.openrouter import OpenRouterLLMProvider
from tests.fixtures.factories import accept_http_response
from tests.fixtures.landscape import RecorderSetup
from tests.fixtures.provider_runs import make_provider_run
from tests.unit.plugins.clients.test_audited_llm_client import FakeOpenAIClient, provider_response
from tests.unit.plugins.llm.test_http_provider_transport_limits import _response

_REQUEST = SSRFSafeRequest(
    original_url="https://example.com/",
    resolved_ip="93.184.216.34",
    host_header="example.com",
    port=443,
    path="/",
    scheme="https",
    bare_hostname="example.com",
)


@dataclass
class _Dispatch:
    setup: RecorderSetup
    operation_id: str

    @property
    def calls(self) -> list[Call]:
        return self.setup.execution.get_operation_calls(self.operation_id)

    @property
    def options(self) -> dict[str, Any]:
        return {
            "execution": self.setup.factory.plugin_audit_writer(),
            "state_id": None,
            "operation_id": self.operation_id,
            "run_id": self.setup.run_id,
            "coordination_token": self.setup.coordination_token,
            "telemetry_emit": lambda _: None,
        }

    def complete(self, *, response_format: dict[str, Any] | None = None, gateway: bool = False) -> None:
        parent = LLMAuditParent.for_operation(operation_id=self.operation_id, coordination_token=self.setup.coordination_token)
        with closing(
            GatewayLLMProvider(
                endpoint="https://gateway.example/api/llm/v1",
                api_key="test-key",
                contract_major=1,
                required_capabilities=(),
                timeout_seconds=30,
                recorder=self.setup.factory.plugin_audit_writer(),
                run_id=self.setup.run_id,
                telemetry_emit=lambda _: None,
            )
            if gateway
            else OpenRouterLLMProvider(
                api_key="test-key",
                recorder=self.setup.factory.plugin_audit_writer(),
                run_id=self.setup.run_id,
                telemetry_emit=lambda _: None,
            )
        ) as provider:
            provider.execute_query(
                [ChatMessage(role="user", content="Hello")],
                model="test-model",
                temperature=0.0,
                max_tokens=32,
                audit_parent=parent,
                response_format=response_format,
            )


@pytest.fixture
def dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Dispatch]:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-provider-http-projection")
    setup = make_provider_run(tmp_path / "payloads")
    with closing(setup.db):
        operation = setup.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
        yield _Dispatch(setup, operation.operation_id)


@pytest.mark.parametrize(
    ("route", "effects"),
    [
        ("get", ["reads"]),
        ("pinned", ["changes"]),
        ("redirect", ["reads", "reads"]),
        ("write", ["changes"]),
        ("status", ["reads"]),
        ("sdk", ["paid"]),
        ("paired", ["paid", "paid"]),
        ("gateway", ["paid", "paid"]),
    ],
)
def test_call_at_dispatch(route: str, effects: list[str], dispatch: _Dispatch, monkeypatch: pytest.MonkeyPatch) -> None:
    observed: list[Call] = []

    def send(_client: httpx.Client, request: httpx.Request) -> httpx.Response:
        observed[:] = dispatch.calls
        if route == "redirect" and len(observed) == 1:
            return httpx.Response(302, headers={"location": "/target"}, request=request, stream=httpx.ByteStream(b""))
        response = _response()
        return httpx.Response(200, headers=response.headers, request=request, stream=httpx.ByteStream(response.content))

    def complete(**_kwargs: object) -> object:
        observed.extend(dispatch.calls)
        return provider_response()

    def admitted() -> None:
        assert not dispatch.calls

    def validate(url: str, **_kwargs: object) -> SSRFSafeRequest:
        assert len(dispatch.calls) == 1
        return replace(_REQUEST, original_url=url, path="/target")

    monkeypatch.setattr(httpx.Client, "_send_single_request", send)
    if route == "sdk":
        sdk = FakeOpenAIClient()
        monkeypatch.setattr(sdk.chat.completions, "create", complete)
        llm = AuditedLLMClient(**dispatch.options, underlying_client=sdk, provider_header_check=admitted)
        llm.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="Hello")])
    elif route in ("paired", "gateway"):
        dispatch.complete(gateway=route == "gateway")
        assert [c.call_type for c in observed] == [CallType.HTTP, CallType.LLM]
    else:
        policy = HTTPAuditPolicy.POWER_AUTOMATE_V1 if route in ("write", "status") else HTTPAuditPolicy.GENERIC
        with closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **dispatch.options,
                audit_policy=policy,
                max_response_body_bytes=4096,
            )
        ) as client:
            if route == "get":
                client.get("https://example.com/", response_classifier=accept_http_response)
            elif route == "redirect":
                monkeypatch.setattr("elspeth.plugins.infrastructure.clients.http.validate_url_for_ssrf", validate)
                client.request_ssrf_safe("GET", _REQUEST, response_classifier=accept_http_response, follow_redirects=True)
            else:
                client.request_ssrf_safe(
                    "POST", _REQUEST, json={"operation": route}, response_classifier=accept_http_response, before_send=admitted
                )
    assert [c.status.value for c in observed] == ["sent"] * len(effects)
    assert [c.effect_class.value for c in observed] == effects
    for sent, answer in zip(observed, dispatch.calls, strict=True):
        assert sent.request_ref and sent.request_ref == answer.request_ref
        assert sent.response_ref is sent.settled_at is None
        assert sent.call_id == answer.call_id and sent.call_index == answer.call_index
        assert answer.status is CallStatus.SUCCESS and answer.settled_at is not None


@pytest.mark.parametrize("route", ["header", "limiter", "serialization", "sdk", "paired"])
def test_refusal_settled_locally(route: str, dispatch: _Dispatch, monkeypatch: pytest.MonkeyPatch) -> None:
    send = create_autospec(
        AuditedHTTPClient._request_with_optional_body_cap, side_effect=AssertionError("locally refused request reached the provider")
    )
    monkeypatch.setattr(AuditedHTTPClient, "_request_with_optional_body_cap", send)
    invalid = {"value": float("nan")}
    if route == "sdk":
        sdk = FakeOpenAIClient(exception=AssertionError("locally refused request reached the SDK"))
        with pytest.raises(LLMClientError) as exc:
            AuditedLLMClient(**dispatch.options, underlying_client=sdk).chat_completion(
                model="gpt-4", messages=[ChatMessage(role="user", content="Hello")], response_format=invalid
            )
        assert not sdk.create_calls
        assert exc.value.call_id is not None and not exc.value.retryable
    elif route == "paired":
        with pytest.raises(LLMClientError) as exc:
            dispatch.complete(response_format=invalid)
        assert exc.value.call_id is not None and not exc.value.retryable
    else:
        limiter = Mock(spec=LimiterProtocol)
        if route == "limiter":
            limiter.acquire.side_effect = LimiterWaitExceeded("example", 2.0)
        with closing(
            AuditedHTTPClient(known_sent_values=NO_KNOWN_SENT_VALUES, post_effect=CallEffect.CHANGES, **dispatch.options, limiter=limiter)
        ) as client:
            if route == "serialization":
                with pytest.raises(InvalidCallRequest):
                    client.post("https://example.com/", json=invalid, response_classifier=accept_http_response)
            else:
                with patch.object(
                    type(dispatch.setup.factory.plugin_audit_writer()), "begin_call", side_effect=AssertionError("refused locally")
                ) as begin:
                    with pytest.raises(InvalidHTTPHeaderValue if route == "header" else LimiterWaitExceeded):
                        client.get("https://example.com/", headers={"X-Test": " invalid"}, response_classifier=accept_http_response)
                    begin.assert_not_called()
    send.assert_not_called()
    calls = dispatch.calls
    assert len(calls) == (2 if route == "paired" else 1)
    assert all(call.status is CallStatus.ERROR and call.settled_at is not None and call.latency_ms is None for call in calls)


def test_shared_provider_preserves_attempt_indexes_across_retry(dispatch: _Dispatch, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold one request in the transport while a pooled sibling and its retry settle."""
    sending = Event()
    release = Event()
    clients: list[httpx.Client] = []

    def send(client: httpx.Client, request: httpx.Request) -> httpx.Response:
        clients.append(client)
        if len(clients) == 1:
            sending.set()
            assert release.wait(30)
        elif len(clients) == 2:
            raise httpx.ConnectError("offline", request=request)
        response = _response()
        return httpx.Response(200, headers=response.headers, request=request, stream=httpx.ByteStream(response.content))

    monkeypatch.setattr(httpx.Client, "_send_single_request", send)
    parent = LLMAuditParent.for_operation(operation_id=dispatch.operation_id, coordination_token=dispatch.setup.coordination_token)
    provider = OpenRouterLLMProvider(
        api_key="test-key",
        recorder=dispatch.setup.factory.plugin_audit_writer(),
        run_id=dispatch.setup.run_id,
        telemetry_emit=lambda _: None,
    )

    def query(prompt: str) -> str | None:
        return provider.execute_query(
            [ChatMessage(role="user", content=prompt)], model="test-model", temperature=0.0, max_tokens=32, audit_parent=parent
        ).call_id

    with closing(provider), ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(query, "one")
        try:
            assert sending.wait(30)
            with pytest.raises(LLMClientError) as failed:
                workers.submit(query, "two").result()
            assert failed.value.retryable
            retried = workers.submit(query, "two").result()
            overlapping = dispatch.calls
            assert [c.status for c in overlapping] == [CallStatus.SENT] * 2 + [CallStatus.ERROR] * 2 + [CallStatus.SUCCESS] * 2
        finally:
            release.set()
        completed = first.result()
    assert clients[0] is clients[1] is clients[2]
    settled = dispatch.calls
    assert [c.call_index for c in settled] == list(range(6))
    assert [c.call_type for c in settled] == [CallType.HTTP, CallType.LLM] * 3
    assert [c.call_id for c in settled] == [c.call_id for c in overlapping]
    assert [c.call_id for c in settled[1::2]] == [completed, failed.value.call_id, retried]
    assert [c.status for c in settled] == [CallStatus.SUCCESS] * 2 + [CallStatus.ERROR] * 2 + [CallStatus.SUCCESS] * 2


def test_governed_sdk_checks_final_headers_before_publishing(dispatch: _Dispatch) -> None:
    admitted = False

    def admit() -> str:
        nonlocal admitted
        admitted = True
        return "attempt"

    def check() -> None:
        if admitted:
            raise InvalidHTTPHeaderValue()

    settled: list[tuple[str, str]] = []

    def settle(attempt_id: str, call_id: str) -> None:
        settled.append((attempt_id, call_id))

    governance = LLMCallGovernance(before_call=admit, after_call=settle)
    sdk = FakeOpenAIClient(exception=InvalidHTTPHeaderValue())
    llm = AuditedLLMClient(**dispatch.options, underlying_client=sdk, provider_header_check=check, llm_call_governance=governance)
    with (
        patch.object(type(dispatch.setup.factory.plugin_audit_writer()), "begin_call", side_effect=AssertionError("refused locally")),
        pytest.raises(LLMClientError),
    ):
        llm.chat_completion(model="gpt-4", messages=[ChatMessage(role="user", content="hello")])
    assert not sdk.create_calls
    [call] = dispatch.calls
    assert call.status is CallStatus.ERROR and call.call_id == "attempt"
    assert settled == [("attempt", "attempt")]


@pytest.mark.parametrize("redirect", [False, True])
def test_pinned_request_publication_precedes_provider_budget(dispatch: _Dispatch, monkeypatch: pytest.MonkeyPatch, redirect: bool) -> None:
    now = 1.0
    monkeypatch.setattr(LimiterWaitClock, "monotonic", lambda _: now)
    writer = dispatch.setup.factory.plugin_audit_writer()

    def publish(_writer: object, **admission: Any) -> object:
        nonlocal now
        now += 9.0
        return dispatch.setup.execution.begin_call(**admission)

    def send(_client: httpx.Client, request: httpx.Request) -> httpx.Response:
        if redirect and len(dispatch.calls) == 1:
            return httpx.Response(302, headers={"location": "/target"}, request=request, stream=httpx.ByteStream(b""))
        return httpx.Response(200, headers={"content-type": "application/json"}, request=request, stream=httpx.ByteStream(b"{}"))

    monkeypatch.setattr(type(writer), "begin_call", publish)
    monkeypatch.setattr(httpx.Client, "_send_single_request", send)
    monkeypatch.setattr(
        "elspeth.plugins.infrastructure.clients.http.validate_url_for_ssrf",
        lambda url, **kw: replace(_REQUEST, original_url=url, path="/target"),
    )
    with closing(
        AuditedHTTPClient(known_sent_values=NO_KNOWN_SENT_VALUES, post_effect=CallEffect.CHANGES, **dispatch.options, timeout=2.0)
    ) as client:
        client.request_ssrf_safe("GET", _REQUEST, response_classifier=accept_http_response, follow_redirects=redirect)
    assert [call.status for call in dispatch.calls] == [CallStatus.SUCCESS] * (2 if redirect else 1)


@pytest.mark.parametrize("hop", [0, 1])
def test_publication_failure_has_no_transport_outcome(dispatch: _Dispatch, monkeypatch: pytest.MonkeyPatch, hop: int) -> None:
    writer = dispatch.setup.factory.plugin_audit_writer()
    failure = OSError("publication")

    def publish(_writer, **admission):
        if admission["call_index"] == hop:
            raise failure
        return dispatch.setup.execution.begin_call(**admission)

    def send(_client, request):
        return httpx.Response(302, headers={"location": "/target"}, request=request, stream=httpx.ByteStream(b""))

    monkeypatch.setattr(type(writer), "begin_call", publish)
    monkeypatch.setattr(httpx.Client, "_send_single_request", send)
    monkeypatch.setattr(
        "elspeth.plugins.infrastructure.clients.http.validate_url_for_ssrf",
        lambda url, **kw: replace(_REQUEST, original_url=url, path="/target"),
    )
    with (
        closing(AuditedHTTPClient(known_sent_values=NO_KNOWN_SENT_VALUES, post_effect=CallEffect.CHANGES, **dispatch.options)) as client,
        pytest.raises(OSError) as caught,
    ):
        client.request_ssrf_safe("GET", _REQUEST, response_classifier=accept_http_response, follow_redirects=bool(hop))
    assert caught.value is failure
    assert not any(c.call_index == hop for c in dispatch.calls)
