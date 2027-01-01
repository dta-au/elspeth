"""Azure row budgets exclude local admission while preserving provider deadlines."""

from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

import httpx
import pytest

from elspeth.contracts import CallStatus, TokenInfo, TransformResult, limiter_wait
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.contexts import LimiterProtocol, RateLimitRegistryProtocol
from elspeth.contracts.errors import LimiterWaitExceeded, LimiterWaitInterrupted, MaxRetriesExceeded
from elspeth.contracts.limiter_wait import LimiterWaitClock
from elspeth.engine.batch_adapter import SharedBatchAdapter
from elspeth.engine.retry import RetryManager
from elspeth.plugins.infrastructure.clients import base as client_base
from elspeth.plugins.infrastructure.clients.retrieval.base import RetrievalError
from elspeth.plugins.transforms.azure import analyze_lro, base
from elspeth.plugins.transforms.azure.ai_search import AzureAISearchTransform
from elspeth.plugins.transforms.azure.base import _AZURE_HTTP_TIMEOUT_SECONDS, _HTTP_TIMEOUT_HEADROOM_SECONDS
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context
from tests.unit.plugins.infrastructure.clients.retrieval.test_azure_search import _PUBLIC_ADDRINFO
from tests.unit.plugins.transforms.azure.test_ai_search import _BASE, _ctx, _ready
from tests.unit.plugins.transforms.azure.test_azure_response_admission import _POLL, _SAFETY, _safety_transform
from tests.unit.plugins.transforms.azure.test_document_intelligence import OP, _row, _t_for_lro


class _Clock:
    seconds = 0.0

    def monotonic(self) -> float:
        return self.seconds

    def wait(self, timeout: float) -> bool:
        self.seconds += timeout
        return False


class _Client:
    """Script provider work independently of the limiter wait for each attempt."""

    def __init__(self, clock: _Clock, script: list[int | Exception], *, service_seconds: float = 0.0, wait_seconds: float = 60.0) -> None:
        self.clock = clock
        self.script = iter(script)
        self.service_seconds = service_seconds
        self.wait_seconds = wait_seconds
        self.sent: list[str] = []

    def _request(self, method: str, url: str) -> httpx.Response:
        outcome = next(self.script)
        with limiter_wait.measuring_limiter_wait():
            self.clock.seconds += self.wait_seconds
            if isinstance(outcome, (LimiterWaitExceeded, InterruptedError)):
                raise outcome
        self.sent.append(method)
        self.clock.seconds += self.service_seconds
        if isinstance(outcome, Exception):
            raise outcome
        request = httpx.Request(method, url)
        if outcome == 202:
            return httpx.Response(outcome, request=request, headers={"operation-location": OP})
        return httpx.Response(outcome, request=request, content=_POLL if method == "GET" else _SAFETY)

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self._request("GET", url)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self._request("POST", url)

    def close(self) -> None:
        pass


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(limiter_wait, "time", clock)
    monkeypatch.setattr(analyze_lro, "time", clock)
    monkeypatch.setattr(base, "time", clock)
    return clock


@pytest.mark.parametrize(
    ("script", "sent"),
    [
        ([202, 200], ["POST", "GET"]),
        ([429, 202, 200], ["POST", "POST", "GET"]),
        ([202, 503, 200], ["POST", "GET", "GET"]),
        ([202, httpx.ReadTimeout("poll"), 200], ["POST", "GET", "GET"]),
    ],
)
def test_lro_waits_excluded_on_submit_poll_capacity_and_transport_retry(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch, script: list[int | Exception], sent: list[str]
) -> None:
    ctx = make_context()
    client = _Client(clock, script)
    with closing(_t_for_lro(max_capacity_retry_seconds=2, poll_timeout_seconds=5.0)) as transform:
        monkeypatch.setattr(transform._shutdown, "wait", clock.wait)
        transform._http_clients[ctx.state_id] = client
        result = transform._process_row(_row(), ctx)
    assert result.status == "success"
    assert client.sent == sent


def test_provider_elapsed_time_still_ends_poll(clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make_context()
    client = _Client(clock, [202, 200], service_seconds=2.0)
    with closing(_t_for_lro(poll_timeout_seconds=4.0)) as transform:
        monkeypatch.setattr(transform._shutdown, "wait", clock.wait)
        transform._http_clients[ctx.state_id] = client
        result = transform._process_row(_row(), ctx)
    assert result.reason == {"reason": "poll_timeout", "elapsed_seconds": 5.0}
    assert client.sent == ["POST", "GET"]


def test_poll_transport_backoff_cannot_send_after_deadline(clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make_context()
    client = _Client(clock, [202, httpx.ReadTimeout("poll"), 200], wait_seconds=0.0)
    with closing(_t_for_lro(poll_timeout_seconds=1.01)) as transform:
        monkeypatch.setattr(transform._shutdown, "wait", clock.wait)
        transform._http_clients[ctx.state_id] = client
        result = transform._process_row(_row(), ctx)
    assert result.reason == {"reason": "poll_timeout", "elapsed_seconds": pytest.approx(1.01)}
    assert client.sent == ["POST", "GET"]


def test_safety_batch_wait_has_one_provider_timeout() -> None:
    with closing(_safety_transform(batch_wait_timeout_seconds=1, max_capacity_retry_seconds=10)) as transform:
        assert transform._effective_batch_wait_timeout_seconds == (10 + _AZURE_HTTP_TIMEOUT_SECONDS + _HTTP_TIMEOUT_HEADROOM_SECONDS)


def test_safety_batch_wait_reserves_publication_after_exact_worker_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    retry_budget = 10.0
    worker_limit = retry_budget + _AZURE_HTTP_TIMEOUT_SECONDS
    with closing(_safety_transform(batch_wait_timeout_seconds=1, max_capacity_retry_seconds=int(retry_budget))) as transform:
        adapter = SharedBatchAdapter()
        waiter = adapter.register("token", "attempt")
        row = make_pipeline_row({"content": "clean"})
        token = TokenInfo(token_id="token", row_id="row", row_data=row)
        result = TransformResult.success(row, success_reason={"action": "validated"})

        class ExactWorkerLimitClock(LimiterWaitClock):
            reads = 0

            def monotonic(self) -> float:
                self.reads += 1
                # The waiting side reads first at the instant the final request
                # reaches its maximum duration; publication follows that read.
                return 0.0 if self.reads == 1 else worker_limit

        def publish_after_waiter_read(timeout: float | None = None) -> bool:
            assert timeout == pytest.approx(0.05)
            adapter.emit(token, result, "attempt")
            return True

        monkeypatch.setattr(waiter._event, "wait", publish_after_waiter_read)
        assert waiter.wait(timeout=transform._effective_batch_wait_timeout_seconds, waits=ExactWorkerLimitClock()) is result


@pytest.mark.parametrize(("delay", "expected"), [(0.0, "success"), (1.0, "error")])
def test_safety_fields_share_one_active_retry_budget(clock: _Clock, monkeypatch: pytest.MonkeyPatch, delay: float, expected: str) -> None:
    ctx = make_context()
    client = _Client(clock, [200, 429, 200], service_seconds=delay)
    with closing(_safety_transform(fields=["content", "other"], max_capacity_retry_seconds=2)) as transform:
        monkeypatch.setattr(transform._capacity_retry_shutdown, "wait", clock.wait)
        transform._http_clients[ctx.state_id] = client
        result = transform._process_row(make_pipeline_row({"content": "a", "other": "b"}), ctx)
    assert result.status == expected
    if expected == "success":
        assert client.sent == ["POST", "POST", "POST"]
    else:
        assert client.sent == ["POST", "POST"]
        assert result.reason["reason"] == "retry_timeout"
        assert result.reason["elapsed_seconds"] == 2.0


@pytest.mark.parametrize("stage", ["safety", "submit", "poll"])
def test_operator_refusal_routes_without_sending_the_refused_call(clock: _Clock, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    ctx = make_context()
    transform = _safety_transform() if stage == "safety" else _t_for_lro()
    refusal = LimiterWaitExceeded(transform.name, 60.0)
    client = _Client(clock, [202, refusal] if stage == "poll" else [refusal])
    with closing(transform):
        if stage != "safety":
            monkeypatch.setattr(transform._shutdown, "wait", clock.wait)
        transform._http_clients[ctx.state_id] = client
        result = transform._process_row(make_pipeline_row({"content": "text"}) if stage == "safety" else _row(), ctx)
    assert result.status == "error" and not result.retryable
    assert result.reason == refusal.to_transform_error_reason()
    assert client.sent == (["POST"] if stage == "poll" else [])


@pytest.mark.parametrize("stage", ["safety", "submit", "poll"])
def test_azure_cancellation_propagates_without_retry(clock: _Clock, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    ctx = make_context()
    transform = _safety_transform() if stage == "safety" else _t_for_lro()
    cancelled = LimiterWaitInterrupted()
    client = _Client(clock, [202, cancelled] if stage == "poll" else [cancelled])
    with closing(transform):
        if stage != "safety":
            monkeypatch.setattr(transform._shutdown, "wait", clock.wait)
        transform._http_clients[ctx.state_id] = client
        with pytest.raises(LimiterWaitInterrupted) as failure:
            transform._process_row(make_pipeline_row({"content": "text"}) if stage == "safety" else _row(), ctx)
    assert failure.value is cancelled
    assert client.sent == (["POST"] if stage == "poll" else [])


@pytest.mark.parametrize("stage", ["limiter", "send", "connection"])
def test_search_cancellation_preserves_one_attempt_shutdown(stage: str) -> None:
    ctx = make_context()
    recorder = cast(Mock, ctx.landscape)
    recorder.allocate_call_index.return_value = 0
    registry = Mock(spec=RateLimitRegistryProtocol)
    limiter = Mock(spec=LimiterProtocol)
    registry.get_limiter.return_value = limiter
    ctx.rate_limit_registry = registry
    manager = RetryManager(RuntimeRetryConfig(max_attempts=1, base_delay=1.0, max_delay=60.0, jitter=0.0, exponential_base=2.0))
    error = ConnectionError("connection lost") if stage == "connection" else InterruptedError("shutdown")
    if stage == "limiter":
        limiter.acquire.side_effect = error
    sent: list[str] = []

    def send(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        raise error

    with (
        closing(AzureAISearchTransform(_BASE)) as transform,
        patch("socket.getaddrinfo", return_value=_PUBLIC_ADDRINFO),
        closing(httpx.Client(transport=httpx.MockTransport(send), trust_env=False)) as client,
        patch("elspeth.plugins.infrastructure.clients.http.deadline_bound_client", autospec=True, return_value=client),
    ):
        transform.on_start(ctx)
        with pytest.raises(MaxRetriesExceeded if stage == "connection" else InterruptedError) as failure:
            manager.execute_with_retry(
                lambda: transform.process(make_pipeline_row({"question": "q"}), ctx),
                is_retryable=lambda exc: isinstance(exc, RetrievalError) and exc.retryable,
                check_coordination_latch=None,
            )
    limiter.acquire.assert_called_once()
    recorder.record_call.assert_called_once()
    if stage == "limiter":
        assert sent == []
        assert isinstance(failure.value, LimiterWaitInterrupted)
        assert failure.value.__cause__ is error
        assert recorder.record_call.call_args.kwargs["error"].request_sent is False
    else:
        assert sent == ["POST"]
        if stage == "connection":
            assert isinstance(failure.value, MaxRetriesExceeded)
            assert failure.value.attempts == 1
            assert isinstance(failure.value.last_error, RetrievalError)
            assert failure.value.last_error.__cause__ is error
        else:
            assert failure.value is error


def test_search_refusal_routes_row_but_stops_preflight() -> None:
    with closing(AzureAISearchTransform(_BASE)) as transform:
        refusal = LimiterWaitExceeded(transform.limiter_service_name, 2.0)
        searcher = _ready(transform, refusal)
        searcher.search.side_effect = refusal
        transform._on_start_called = True
        with pytest.raises(LimiterWaitExceeded) as failure:
            transform.runtime_preflight(_ctx())
        assert failure.value is refusal
        result = transform.process(make_pipeline_row({"question": "q"}), make_context())
        assert result.status == "error" and not result.retryable
        assert result.reason == refusal.to_transform_error_reason()
        assert transform._quarantine_count == 1
        searcher.search.assert_called_once()


@pytest.mark.parametrize("refuse_second", [False, True], ids=["admitted", "refused"])
def test_safety_limiter_wait_is_separate_in_http_audit(clock: _Clock, monkeypatch: pytest.MonkeyPatch, refuse_second: bool) -> None:
    """Keep the first field's measured receipt even on a later local refusal."""
    ctx = make_context()
    recorder = cast(Mock, ctx.landscape)
    recorder.allocate_call_index.side_effect = [0, 1]
    registry = Mock(spec=RateLimitRegistryProtocol)
    limiter = Mock(spec=LimiterProtocol)
    registry.get_limiter.return_value = limiter
    ctx.rate_limit_registry = registry
    monkeypatch.setattr(client_base, "time", SimpleNamespace(perf_counter=clock.monotonic))
    transform = _safety_transform(fields=["content", "other"], max_capacity_retry_seconds=1)
    refusal = LimiterWaitExceeded(transform.name, 90)
    sent = []

    def acquire() -> None:
        if refuse_second and sent:
            clock.seconds += 90
            raise refusal
        clock.seconds += 60

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        clock.seconds += 0.25
        return httpx.Response(200, content=_SAFETY)

    limiter.acquire.side_effect = acquire
    with (
        closing(transform),
        httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as client,
        patch("elspeth.plugins.infrastructure.clients.http.deadline_bound_client", autospec=True, return_value=client),
    ):
        transform.on_start(ctx)
        result = transform._process_row(make_pipeline_row({"content": "first", "other": "second"}), ctx)
    first, second = [call.kwargs for call in recorder.record_call.call_args_list]
    assert first["status"] is CallStatus.SUCCESS
    assert (first["limiter_wait_ms"], first["latency_ms"]) == (60000, 250)
    if refuse_second:
        assert sent == ["POST"]
        assert result.reason == refusal.to_transform_error_reason()
        assert second["status"] is CallStatus.ERROR
        assert second["error"].to_dict() == refusal.to_audit_dict()
        assert (second["limiter_wait_ms"], second["latency_ms"]) == (90000, None)
    else:
        assert sent == ["POST", "POST"]
        assert result.status == "success"
        assert second["status"] is CallStatus.SUCCESS
        assert (second["limiter_wait_ms"], second["latency_ms"]) == (60000, 250)
