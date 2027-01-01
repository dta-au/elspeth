"""#76: every Dataverse retry path honours the server's Retry-After.

DataverseClientError.retry_after (landed with #76's first half) carried the
parsed Retry-After delay, but nothing consumed it: a 429/503 was raised at
once and nothing in the engine retries a source load or a sink member commit,
so throttling either failed the run or retried on no schedule at all.

The client now waits (at least) the server's Retry-After before re-sending a
throttled (429/503) request, bounded by a throttle-wait budget, cancellable
through the run's shutdown event, and observable: the source records each
throttled call with the wait it chose, and the sink's member-commit evidence
names the waits behind a committed member.
"""

from __future__ import annotations

import dataclasses
import inspect
import threading
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import httpx
import pytest

from elspeth.contracts import CallStatus
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.contracts.sink_effects import (
    SinkEffectInspectionRequest,
    SinkEffectPipelineMembersInput,
    SinkEffectPrepareRequest,
)
from elspeth.contracts.source_cancellation import SourceShutdownRequested
from elspeth.plugins.infrastructure.clients.dataverse import (
    DataverseClient,
    DataverseClientError,
    DataversePageResponse,
)
from elspeth.plugins.infrastructure.clients.deadline import deadline_bound_client
from tests.fixtures.base_classes import inject_write_failure
from tests.unit.plugins.infrastructure.clients.test_dataverse_client import (
    ENV_URL,
    FakeCredential,
    MockTransport,
    _make_empty_response,
    _make_json_response,
    _make_ssrf_safe,
)
from tests.unit.plugins.sinks.test_dataverse_sink import (
    FakeDataverseRowSchema,
    _effect_member,
    _restricted_effect_context,
)
from tests.unit.plugins.sinks.test_dataverse_sink import _config as _sink_config
from tests.unit.plugins.sources.test_dataverse_source import (
    _base_config,
    _client_secret_credential_factory,
    _LifecycleContextFake,
    _SourceContextFake,
)

_URL = f"{ENV_URL}/api/data/v9.2/accounts"
_SSRF_PATCH = "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf"


class _RecordingShutdownEvent:
    """A never-set shutdown event that records each wait instead of sleeping."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> bool:
        assert timeout is not None
        self.waits.append(timeout)
        return False


class _StopOnThrottle(MockTransport):
    def __init__(self, responses: list[httpx.Response]) -> None:
        super().__init__(responses)
        self.stop = threading.Event()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = super().handle_request(request)
        if response.status_code in (429, 503):
            self.stop.set()
        return response


def _assert_throttle_api() -> None:
    params = inspect.signature(DataverseClient.__init__).parameters
    assert "throttle_wait_budget_seconds" in params, "DataverseClient has no throttle-wait budget"
    assert "shutdown_event" in params, "DataverseClient cannot be cancelled during a throttle wait"
    assert "on_throttle" in params, "DataverseClient exposes no throttle observer for audit"
    assert "throttle_waits" in {f.name for f in dataclasses.fields(DataversePageResponse)}


def _client(transport: MockTransport, event: _RecordingShutdownEvent | threading.Event, **kwargs: Any) -> DataverseClient:
    _assert_throttle_api()
    client = DataverseClient(
        environment_url=ENV_URL,
        credential=cast(Any, FakeCredential()),
        shutdown_event=cast(Any, event),
        **kwargs,
    )
    client._client.close()
    client._client = httpx.Client(transport=transport, timeout=30.0)
    return client


def _throttled(status: int, retry_after: str | None) -> httpx.Response:
    return httpx.Response(status_code=status, headers={} if retry_after is None else {"retry-after": retry_after}, text="")


@pytest.fixture(autouse=True)
def _bypass_ssrf_dns() -> Any:
    with patch(_SSRF_PATCH, side_effect=lambda url, **_kwargs: _make_ssrf_safe(url)):
        yield


class TestClientHonoursRetryAfter:
    @pytest.mark.parametrize("method", ["GET", "PATCH"])
    def test_throttle_status_precedes_body_decoding(self, method: str) -> None:
        event = _RecordingShutdownEvent()
        busy = [
            httpx.Response(429, headers={"retry-after": "3", "content-encoding": "gzip"}, stream=httpx.ByteStream(b"not gzip"))
            for _ in range(2)
        ]
        transport = MockTransport([*busy, _make_json_response({"value": [{"id": "1"}]})])
        client = _client(transport, event)
        page = client.get_page(_URL) if method == "GET" else client.upsert(_URL, {"fullname": "A"})
        assert [request.method for request in transport.requests] == [method] * 3
        assert page.throttle_waits == tuple(event.waits) == (3.0, 3.0)
        assert [dict(row) for row in page.rows] == [{"id": "1"}]
        assert all(response.is_closed for response in busy)

    def test_429_waits_retry_after_then_resends(self) -> None:
        event = _RecordingShutdownEvent()
        transport = MockTransport([_throttled(429, "7"), _make_json_response({"value": [{"id": "1"}]})])
        page = _client(transport, event).get_page(_URL)
        assert event.waits == [7.0]
        assert len(transport.requests) == 2
        assert [dict(row) for row in page.rows] == [{"id": "1"}]
        assert page.throttle_waits == (7.0,)

    def test_503_retry_after_is_parsed_and_honoured(self) -> None:
        event = _RecordingShutdownEvent()
        transport = MockTransport([_throttled(503, "3"), _make_json_response({"value": []})])
        page = _client(transport, event).get_page(_URL)
        assert event.waits == [3.0]
        assert page.throttle_waits == (3.0,)

    def test_503_classification_carries_retry_after(self) -> None:
        _assert_throttle_api()
        client = DataverseClient(environment_url=ENV_URL, credential=cast(Any, FakeCredential()))
        error = client._classify_error(503, {"retry-after": "5"}, 1.0)
        client.close()
        assert error.retryable is True
        assert error.retry_after == 5.0

    def test_429_without_retry_after_still_backs_off(self) -> None:
        event = _RecordingShutdownEvent()
        transport = MockTransport([_throttled(429, None), _make_json_response({"value": []})])
        _client(transport, event).get_page(_URL)
        assert len(event.waits) == 1
        assert event.waits[0] >= 1.0

    def test_retry_after_beyond_budget_fails_retryable_without_sleeping(self) -> None:
        event = _RecordingShutdownEvent()
        transport = MockTransport([_throttled(429, "30")])
        with pytest.raises(DataverseClientError) as exc_info:
            _client(transport, event, throttle_wait_budget_seconds=10.0).get_page(_URL)
        assert event.waits == []
        assert len(transport.requests) == 1
        assert exc_info.value.retryable is True
        assert exc_info.value.status_code == 429
        assert exc_info.value.retry_after == 30.0

    def test_budget_is_spent_across_waits(self) -> None:
        event = _RecordingShutdownEvent()
        transport = MockTransport([_throttled(429, "6"), _throttled(429, "6")])
        with pytest.raises(DataverseClientError) as exc_info:
            _client(transport, event, throttle_wait_budget_seconds=10.0).get_page(_URL)
        assert event.waits == [6.0]
        assert len(transport.requests) == 2
        assert exc_info.value.retryable is True
        assert exc_info.value.throttle_waits == (6.0,)
        assert "budget" in str(exc_info.value)

    def test_observer_sees_each_waited_response_before_the_resend(self) -> None:
        # Observed after the wait completes and before the re-send, so a wait
        # cut short by shutdown leaves the throttled call to the caller's
        # error path (recorded exactly once) instead of recording it twice.
        order: list[str] = []
        event = _RecordingShutdownEvent()
        seen: list[tuple[int | None, float | None, float]] = []
        transport = MockTransport([_throttled(429, "2"), _throttled(503, "4"), _make_json_response({"value": []})])

        def observe(error: DataverseClientError, wait: float) -> None:
            order.append(f"waits={len(event.waits)},sent={len(transport.requests)}")
            seen.append((error.status_code, error.retry_after, wait))

        page = _client(transport, event, on_throttle=observe).get_page(_URL)
        assert seen == [(429, 2.0, 2.0), (503, 4.0, 4.0)]
        assert order == ["waits=1,sent=1", "waits=2,sent=2"]
        assert event.waits == [2.0, 4.0]
        assert page.throttle_waits == (2.0, 4.0)

    def test_upsert_honours_retry_after(self) -> None:
        event = _RecordingShutdownEvent()
        transport = MockTransport([_throttled(429, "5"), _make_empty_response(204)])
        page = _client(transport, event).upsert(f"{ENV_URL}/api/data/v9.2/contacts(emailaddress1='a')", {"fullname": "A"})
        assert event.waits == [5.0]
        assert [request.method for request in transport.requests] == ["PATCH", "PATCH"]
        assert page.throttle_waits == (5.0,)

    def test_non_throttle_server_error_is_not_retried_in_client(self) -> None:
        event = _RecordingShutdownEvent()
        transport = MockTransport([_throttled(500, "5")])
        with pytest.raises(DataverseClientError) as exc_info:
            _client(transport, event).get_page(_URL)
        assert exc_info.value.status_code == 500
        assert event.waits == []
        assert len(transport.requests) == 1

    def test_shutdown_during_wait_stops_retrying(self) -> None:
        observed: list[float] = []
        transport = _StopOnThrottle([_throttled(429, "5")])
        event = transport.stop
        with patch.object(event, "wait", wraps=event.wait) as wait_for_stop, pytest.raises(DataverseClientError) as exc_info:
            _client(transport, event, on_throttle=lambda _error, wait: observed.append(wait)).get_page(_URL)
        wait_for_stop.assert_called_once_with(timeout=5.0)
        assert event.is_set()
        assert observed == []
        assert len(transport.requests) == 1
        assert exc_info.value.retryable is True
        assert "shutdown" in str(exc_info.value)


class TestSourceRecordsThrottledCalls:
    def test_shutdown_interrupts_the_source_during_limiter_wait(self) -> None:
        from elspeth.plugins.sources.dataverse import DataverseSource

        stop = threading.Event()

        def acquire(*, shutdown_event: threading.Event) -> None:
            assert shutdown_event is stop
            stop.set()
            raise InterruptedError

        registry = SimpleNamespace(get_limiter=lambda service: SimpleNamespace(acquire=acquire))
        source = DataverseSource(_base_config())
        with patch("azure.identity.ClientSecretCredential", new=_client_secret_credential_factory):
            source.on_start(cast(Any, _LifecycleContextFake(shutdown_event=stop, rate_limit_registry=registry)))
        ctx = _SourceContextFake()
        assert source._client is not None
        try:
            with patch.object(source._client, "_send_request") as send, pytest.raises(SourceShutdownRequested):
                next(source.load(cast(Any, ctx)))
            assert stop.is_set()
            assert source._load_state == "partial"
            send.assert_not_called()
            ctx.record_call.assert_not_called()
        finally:
            source.close()

    @pytest.mark.parametrize("page", [False, True], ids=["metadata", "page"])
    @pytest.mark.parametrize("status", [429, 503])
    def test_shutdown_interrupts_the_source_after_recording_the_call(self, page: bool, status: int) -> None:
        from elspeth.plugins.sources.dataverse import DataverseSource

        config = _base_config()
        responses = []
        if page:
            next_link = f"{config['environment_url']}/api/data/v9.2/contacts?$skiptoken=1"
            responses.append(_make_json_response({"LogicalName": "contact", "EntitySetName": "contacts"}))
            responses.append(_make_json_response({"value": [{"contactid": "1"}], "@odata.nextLink": next_link}))
        transport = _StopOnThrottle([*responses, _throttled(status, "3")])
        source = DataverseSource(config)
        with patch("azure.identity.ClientSecretCredential", new=_client_secret_credential_factory):
            source.on_start(cast(Any, _LifecycleContextFake(shutdown_event=transport.stop)))
        assert source._client is not None
        source._client._client.close()
        source._client._client = deadline_bound_client(transport=transport, timeout=30.0)
        ctx = _SourceContextFake()
        try:
            rows = source.load(cast(Any, ctx))
            if page:
                assert next(rows).row == {"contactid": "1"}
            with pytest.raises(SourceShutdownRequested):
                next(rows)
            assert source._load_state == "partial"
        finally:
            source.close()
        assert transport.stop.is_set()
        assert len(transport.requests) == ctx.record_call.call_count == (3 if page else 1)
        assert ctx.record_call.call_args.kwargs["error"]["error_type"] == "DataverseThrottleInterrupted"
        assert ctx.record_call.call_args.kwargs["error"]["status_code"] == status

    @pytest.mark.parametrize("status", [429, 503])
    def test_exhausted_throttle_budget_without_shutdown_fails_the_source(self, status: int) -> None:
        from elspeth.plugins.sources.dataverse import DataverseSource

        event = threading.Event()
        source = DataverseSource(_base_config())
        with patch("azure.identity.ClientSecretCredential", new=_client_secret_credential_factory):
            source.on_start(cast(Any, _LifecycleContextFake(shutdown_event=event)))
        transport = MockTransport([_throttled(status, "1"), _throttled(status, "1")])
        assert source._client is not None
        source._client._throttle_wait_budget = 1.0
        source._client._client.close()
        source._client._client = deadline_bound_client(transport=transport, timeout=30.0)
        ctx = _SourceContextFake()
        try:
            with pytest.raises(DataverseClientError, match="budget") as raised:
                list(source.load(cast(Any, ctx)))
            assert raised.value.throttle_waits == (1.0,)
            assert source._load_state == "failed"
        finally:
            source.close()
        assert not event.is_set()
        assert len(transport.requests) == ctx.record_call.call_count == 2
        assert ctx.record_call.call_args.kwargs["error"]["error_type"] == "DataverseClientError"
        assert ctx.record_call.call_args.kwargs["error"]["status_code"] == status

    @pytest.mark.parametrize("refuse_retry", [False, True])
    def test_throttled_metadata_call_is_recorded_with_its_wait(self, refuse_retry: bool) -> None:
        _assert_throttle_api()
        from elspeth.plugins.sources.dataverse import DataverseSource

        event = _RecordingShutdownEvent()
        refusal = LimiterWaitExceeded("dataverse_source", 0.5)

        def acquire(*, shutdown_event: _RecordingShutdownEvent) -> None:
            assert shutdown_event is event
            if event.waits and refuse_retry:
                raise refusal

        registry = SimpleNamespace(get_limiter=lambda service: SimpleNamespace(acquire=acquire))
        source = DataverseSource(_base_config())
        with patch("azure.identity.ClientSecretCredential", new=_client_secret_credential_factory):
            source.on_start(cast(Any, _LifecycleContextFake(shutdown_event=event, rate_limit_registry=registry)))
        transport = MockTransport(
            [
                _throttled(429, "3"),
                _make_json_response({"LogicalName": "contact", "EntitySetName": "contacts"}),
                _make_json_response({"value": [{"contactid": "1"}]}),
            ]
        )
        source._client._client.close()
        source._client._client = httpx.Client(transport=transport, timeout=30.0)
        ctx = _SourceContextFake()

        try:
            if refuse_retry:
                with pytest.raises(LimiterWaitExceeded) as raised:
                    list(source.load(cast(Any, ctx)))
                assert raised.value is refusal
            else:
                assert len(list(source.load(cast(Any, ctx)))) == 1
        finally:
            source.close()
        assert event.waits == [3.0]
        calls = [call.kwargs for call in ctx.record_call.call_args_list]
        assert calls[0]["status"] is CallStatus.ERROR and calls[0]["error"]["status_code"] == 429
        assert calls[0]["latency_ms"] is not None and calls[0]["error"]["retry_wait_ms"] == 3000
        assert all(call["limiter_wait_ms"] is not None for call in calls)
        if refuse_retry:
            assert len(transport.requests) == 1 and len(calls) == 2
            assert calls[1]["status"] is CallStatus.ERROR and calls[1]["error"] == refusal.to_audit_dict()
            assert calls[1]["latency_ms"] is None and "Authorization" not in calls[1]["request_data"]["headers"]
        else:
            assert [call["status"] for call in calls[1:]] == [CallStatus.SUCCESS, CallStatus.SUCCESS]


class TestSinkCommitEvidenceNamesThrottleWaits:
    @pytest.mark.parametrize("refuse_retry", [False, True])
    @patch("elspeth.plugins.sinks.dataverse.create_schema_from_config", return_value=FakeDataverseRowSchema)
    def test_committed_member_evidence_carries_waits(self, _mock_schema: Any, refuse_retry: bool) -> None:
        _assert_throttle_api()
        from elspeth.plugins.sinks.dataverse import DataverseSink

        event = _RecordingShutdownEvent()
        transport = MockTransport([_throttled(429, "2"), _make_empty_response(204)])

        def acquire(*, shutdown_event: _RecordingShutdownEvent) -> None:
            assert shutdown_event is event
            if event.waits and refuse_retry:
                raise LimiterWaitExceeded("dataverse_sink", 0.5)

        sink = inject_write_failure(DataverseSink(_sink_config()))
        sink._client = _client(transport, event, limiter=SimpleNamespace(acquire=acquire))
        member = _effect_member(0, {"email": "a", "name": "Alice"})
        effect_input = SinkEffectPipelineMembersInput((member,), (member,), 1)
        ctx = _restricted_effect_context()
        inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id="a" * 64, target="{}", predecessor_descriptor=None), ctx)
        plan = sink.prepare_effect(SinkEffectPrepareRequest(effect_id="a" * 64, effect_input=effect_input, inspection=inspection), ctx)

        try:
            result = sink.commit_member_effect(plan, member, effect_input, ctx)
        finally:
            sink.close()

        assert event.waits == [2.0]
        if refuse_retry:
            assert len(transport.requests) == 1
            assert result.evidence["classification"] == "diverted" and result.diverted_ordinals == (0,)
            refusal = LimiterWaitExceeded.from_audit_dict(result.evidence["limiter_refusal"])
            assert refusal.wait_budget_seconds == 0.5
        else:
            assert len(transport.requests) == 2
            assert result.evidence["classification"] == "committed"
        assert list(result.evidence["throttle_wait_ms"]) == [2000]

    def test_on_start_passes_the_run_shutdown_event(self) -> None:
        _assert_throttle_api()
        from elspeth.plugins.sinks.dataverse import DataverseSink

        captured: dict[str, Any] = {}

        def factory(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return object()

        event = _RecordingShutdownEvent()
        with (
            patch("elspeth.plugins.sinks.dataverse.create_schema_from_config", return_value=FakeDataverseRowSchema),
            patch("azure.identity.ClientSecretCredential", new=_client_secret_credential_factory),
            patch("elspeth.plugins.sinks.dataverse.DataverseClient", new=factory),
        ):
            sink = DataverseSink(_sink_config())
            sink.on_start(cast(Any, _LifecycleContextFake(shutdown_event=event)))
        assert captured["shutdown_event"] is event
