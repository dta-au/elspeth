"""HTTP dispatch measurements, including refusals and retained evidence."""

import time
from collections.abc import Iterator
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from elspeth.contracts import CallStatus
from elspeth.contracts.call_mode import ReplayCallEvidence
from elspeth.contracts.enums import CallEffect, RunMode
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, LimiterWaitInterrupted
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.core.security.web import SSRFSafeRequest
from elspeth.plugins.infrastructure.clients import http as client_http
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient
from tests.fixtures.factories import accept_http_response
from tests.fixtures.mock_audit import mock_audit_authority
from tests.unit.plugins.clients.test_http import _CallRecorder, _ExecutionRepositoryFake

_TARGET = SSRFSafeRequest("https://example.test/page", "93.184.216.34", "example.test", 443, "/page", "https", "example.test")


@pytest.mark.parametrize("path", ["get", "post", "pinned"])
@pytest.mark.parametrize("outcome", ["success", "timeout", "refusal", "shutdown", "interrupted_read"])
@pytest.mark.parametrize("verify", [False, True])
def test_wait_and_dispatch_have_disjoint_measurements(path, outcome, verify, monkeypatch):
    now = 10.0
    events = []
    order = []
    recorder = _ExecutionRepositoryFake()
    admission = _CallRecorder()
    comparison = _CallRecorder()
    session = SimpleNamespace(mode=RunMode.VERIFY, admit_verify_call=admission, verify_call=comparison) if verify else None
    timing = CallTiming()
    shutdown = InterruptedError("shutdown")

    def acquire():
        nonlocal now
        order.append("acquire")
        now += 9
        if outcome == "refusal":
            raise LimiterWaitExceeded("search", 9)
        if outcome == "shutdown":
            raise shutdown

    def before_send():
        nonlocal now
        order.append("admit")
        now += 4

    class Body(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            nonlocal now
            order.append("read")
            now += 0.25
            if outcome == "timeout":
                raise httpx.ReadTimeout("read")
            if outcome == "interrupted_read":
                raise shutdown
            yield b"ok"

    def send(request: httpx.Request) -> httpx.Response:
        nonlocal now
        order.append("send")
        now += 0.125
        return httpx.Response(200, request=request, stream=Body())

    def classify(response):
        nonlocal now
        order.append("classify")
        now += 8
        assert response.content == b"ok"

    def dispatch(client):
        if path == "pinned":
            return client.request_ssrf_safe("GET", _TARGET, response_classifier=classify, before_send=before_send, timing=timing)[0]
        if path == "post":
            return client.post(_TARGET.original_url, response_classifier=classify, timing=timing)
        return client.get(_TARGET.original_url, response_classifier=classify, timing=timing)

    monkeypatch.setattr(time, "perf_counter", lambda: now)
    with (
        patch.object(
            client_http, "deadline_bound_client", side_effect=lambda **opts: httpx.Client(transport=httpx.MockTransport(send), **opts)
        ),
        closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=recorder,
                state_id="state",
                run_id="run",
                call_mode_session=session,
                telemetry_emit=events.append,
                limiter=SimpleNamespace(acquire=acquire),
                timeout=1,
            )
        ) as client,
    ):
        if outcome == "success":
            assert dispatch(client).content == b"ok"
        else:
            expected_error = {
                "timeout": httpx.ReadTimeout,
                "refusal": LimiterWaitExceeded,
                "shutdown": LimiterWaitInterrupted,
                "interrupted_read": InterruptedError,
            }
            with pytest.raises(expected_error[outcome]) as caught:
                dispatch(client)
            if outcome == "shutdown":
                assert isinstance(caught.value, LimiterWaitInterrupted)
                assert caught.value.__cause__ is shutdown
            elif outcome == "interrupted_read":
                assert caught.value is shutdown
    no_send = outcome in {"refusal", "shutdown"}
    expected = ["acquire"]
    if not no_send:
        if path == "pinned":
            expected.append("admit")
        expected.extend(["send", "read"])
        if outcome == "success":
            expected.append("classify")
    assert order == expected
    [record] = recorder.record_call.call_args_list
    [event] = events
    assert event.latency_ms == timing.latency_ms == record.kwargs["latency_ms"] == (None if no_send else 375.0)
    assert event.limiter_wait_ms == timing.limiter_wait_ms == record.kwargs["limiter_wait_ms"] == 9000.0
    assert record.kwargs["status"] is (CallStatus.SUCCESS if outcome == "success" else CallStatus.ERROR)
    if outcome == "refusal":
        assert record.kwargs["error"].to_dict() == LimiterWaitExceeded("search", 9).to_audit_dict()
    elif outcome == "shutdown":
        assert record.kwargs["response_data"] is None
        assert record.kwargs["error"].to_dict() == {
            "type": "InterruptedError",
            "message": "Limiter wait interrupted before dispatch",
            "request_sent": False,
        }
    elif outcome == "interrupted_read":
        assert "request_sent" not in record.kwargs["error"].to_dict()
    if verify:
        admission.assert_called_once()
        [checked] = comparison.call_args_list
        assert "limiter_wait_ms" not in checked.kwargs
        assert checked.kwargs["live_error_data"] == (None if outcome == "success" else record.kwargs["error"].to_dict())


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("second", ["disabled", "refused", "invalid"])
def test_reusing_timing_resets_both_measurements_before_admission(pinned, second, monkeypatch):
    now = 0.0
    recorder = _ExecutionRepositoryFake()
    timing = CallTiming()

    def acquire():
        nonlocal now
        now += 0.25
        if second == "refused" and recorder.record_call.call_args_list:
            raise LimiterWaitExceeded("search", 0.25)

    def send(request):
        nonlocal now
        now += 0.125
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"), request=request)

    def dispatch(classifier=accept_http_response):
        if pinned:
            return client.get_ssrf_safe(_TARGET, response_classifier=classifier, timing=timing)[0]
        return client.get(_TARGET.original_url, response_classifier=classifier, timing=timing)

    monkeypatch.setattr(time, "perf_counter", lambda: now)
    with (
        patch.object(
            client_http, "deadline_bound_client", side_effect=lambda **opts: httpx.Client(transport=httpx.MockTransport(send), **opts)
        ),
        closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=recorder,
                state_id="state",
                run_id="run",
                telemetry_emit=lambda event: None,
                limiter=SimpleNamespace(acquire=acquire),
            )
        ) as client,
    ):
        assert dispatch().content == b"ok"
        assert timing == CallTiming(125.0, 250.0)
        if second == "invalid":
            with pytest.raises(TypeError, match="response_classifier"):
                dispatch(None)
            assert timing == CallTiming()
            recorder.record_call.assert_called_once()
            return
        if second == "disabled":
            monkeypatch.setattr(client, "_limiter", None)
            assert dispatch().content == b"ok"
            assert timing == CallTiming(125.0, None)
        else:
            with pytest.raises(LimiterWaitExceeded):
                dispatch()
            assert timing == CallTiming(None, 250.0)
    first, last = recorder.record_call.call_args_list
    assert (first.kwargs["latency_ms"], first.kwargs["limiter_wait_ms"]) == (125.0, 250.0)
    assert (last.kwargs["latency_ms"], last.kwargs["limiter_wait_ms"]) == (timing.latency_ms, timing.limiter_wait_ms)


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize(
    ("outcome", "latency", "wait"),
    [
        *[(status, latency, wait) for status in ("success", "timeout") for latency, wait in ((None, None), (0.0, 0.0), (25.0, 500.0))],
        ("refusal", None, 0.0),
        ("refusal", None, 500.0),
    ],
)
def test_replay_copies_timing_without_acquiring(pinned, outcome, latency, wait):
    execution = _ExecutionRepositoryFake()
    events = []
    timing = CallTiming()
    url = str(httpx.URL(_TARGET.connection_url)) if pinned else _TARGET.original_url
    status = CallStatus.SUCCESS if outcome == "success" else CallStatus.ERROR
    payload = None
    error = None
    if outcome == "success":
        transport = {"body_b64": "b2s=", "headers": [], "request_url": url, "logical_url": _TARGET.original_url}
        payload = {"status_code": 200, "transport": transport}
    elif outcome == "refusal":
        error = LimiterWaitExceeded("search", 0.5).to_audit_dict()
    else:
        error = {"type": "ReadTimeout", "message": "read"}
    evidence = ReplayCallEvidence("source", status, payload, error, latency, limiter_wait_ms=wait)
    session = SimpleNamespace(mode=RunMode.REPLAY, replay_call=lambda **kwargs: evidence)
    with (
        patch.object(client_http, "deadline_bound_client", side_effect=AssertionError("unexpected network client")),
        closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=execution,
                state_id="state",
                run_id="run",
                limiter=SimpleNamespace(acquire=lambda: pytest.fail("replay acquired")),
                call_mode_session=session,
                telemetry_emit=events.append,
            )
        ) as client,
    ):

        def dispatch():
            if pinned:
                return client.get_ssrf_safe(_TARGET, response_classifier=accept_http_response, timing=timing)[0]
            return client.get(_TARGET.original_url, response_classifier=accept_http_response, timing=timing)

        if outcome == "success":
            assert dispatch().content == b"ok"
        else:
            with pytest.raises(LimiterWaitExceeded if outcome == "refusal" else httpx.ReadTimeout):
                dispatch()
    [record] = execution.record_call.call_args_list
    [event] = events
    assert timing.latency_ms == record.kwargs["latency_ms"] == event.latency_ms == latency
    assert timing.limiter_wait_ms == record.kwargs["limiter_wait_ms"] == event.limiter_wait_ms == wait
    assert record.kwargs["source_call_id"] == "source"


@pytest.mark.parametrize("change", ["send", "latency", "semantic", "message", "missing_wait"])
def test_replay_refuses_inconsistent_no_send(change):
    error = dict(LimiterWaitExceeded("search", 0.5).to_audit_dict())
    if change == "send":
        error["request_sent"] = True
    elif change == "semantic":
        error.update(retryable=False, pricing_model=None, provider_cost=None, provider_cost_source="not_available")
    elif change == "message":
        error["message"] = "altered"
    evidence = ReplayCallEvidence(
        "source",
        CallStatus.ERROR,
        None,
        error,
        42.0 if change == "latency" else None,
        limiter_wait_ms=None if change == "missing_wait" else 500.0,
    )
    with pytest.raises(AuditIntegrityError):
        client_http._recorded_transport_failure(evidence, request=httpx.Request("GET", _TARGET.original_url))
