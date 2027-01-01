"""Tests for redirect URL resolution and audit recording in _follow_redirects_safe().

Verifies that:
1. Relative redirects resolve against the original hostname URL, not the
   IP-based connection URL.
2. Each redirect hop is individually recorded in the audit trail as
   CallType.HTTP_REDIRECT with correct lineage data.
"""

import base64
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import respx

from elspeth.contracts import CallStatus, CallType, NodeType
from elspeth.contracts.audit import decode_call_error
from elspeth.contracts.call_data import HTTPCallError, HTTPCallRequest, HTTPCallResponse, HTTPRedirectReplayHop
from elspeth.contracts.call_mode import ReplayCallEvidence
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import CallEffect, RunMode
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, LimiterWaitInterrupted
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.contracts.malformed_response import MalformedResponseReason, ResponseRefusedReason
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.security import web as web_security
from elspeth.core.security.web import NetworkError, SSRFBlockedError, SSRFSafeRequest
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.plugins.infrastructure.clients import http as http_client_module
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, HTTPResponseBodyRefused
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import accept_http_response
from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run, register_test_node
from tests.fixtures.mock_audit import mock_audit_authority
from tests.helpers.deadline_waits import blocked_dns
from tests.unit.plugins.transforms import test_web_scrape_pagination as web


@dataclass(frozen=True)
class RecordedGetCall:
    url: str
    kwargs: dict[str, Any]


@dataclass(frozen=True)
class ValidationCall:
    url: str
    allowed_ranges: tuple[Any, ...]


@dataclass
class FakeHTTPXClient:
    get_results: list[httpx.Response | BaseException] = field(default_factory=list)
    get_calls: list[RecordedGetCall] = field(default_factory=list)

    def queue_get(self, *results: httpx.Response | BaseException) -> None:
        self.get_results.extend(results)

    @contextmanager
    def stream(self, method: str, url: str, **kwargs: Any) -> Iterator[httpx.Response]:
        assert method == "GET"
        self.get_calls.append(RecordedGetCall(url=url, kwargs=kwargs))
        if not self.get_results:
            raise AssertionError(f"No queued fake HTTP GET result for {url}")

        result = self.get_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        try:
            yield result
        finally:
            result.close()

    def __enter__(self) -> "FakeHTTPXClient":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        return False

    def close(self) -> None:
        pass


@dataclass
class FakeHTTPXClientFactory:
    shared_client: FakeHTTPXClient
    ephemeral_client: FakeHTTPXClient
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, **kwargs: Any) -> FakeHTTPXClient:
        self.calls.append(kwargs)
        if len(self.calls) == 1:
            return self.shared_client
        return self.ephemeral_client


@dataclass
class FakeSSRFValidator:
    results: list[SSRFSafeRequest | BaseException] = field(default_factory=list)
    calls: list[ValidationCall] = field(default_factory=list)

    def queue(self, *results: SSRFSafeRequest | BaseException) -> None:
        self.results.extend(results)

    def __call__(self, url: str, *, allowed_ranges: Sequence[Any] = (), timeout: float = 5.0) -> SSRFSafeRequest:
        self.calls.append(ValidationCall(url=url, allowed_ranges=tuple(allowed_ranges)))
        if not self.results:
            raise AssertionError(f"No queued fake SSRF validation result for {url}")

        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


@dataclass
class FakeCallRecorder:
    calls: list[dict[str, Any]] = field(default_factory=list)
    next_call_index: int = 0

    def allocate_call_index(self, state_id: str, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        assert state_id == "test-state-001"
        self.next_call_index += 1
        return self.next_call_index

    def allocate_operation_call_index(self, operation_id: str, *, coordination_token: CoordinationToken) -> int:
        raise AssertionError(f"Unexpected operation call index allocation for {operation_id}")

    begin_call = begin_recording

    def record_call(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(**kwargs)


def _ignore_telemetry(_event: object) -> None:
    return None


@pytest.fixture
def ssrf_validator(monkeypatch):
    validator = FakeSSRFValidator()
    monkeypatch.setattr(http_client_module, "validate_url_for_ssrf", validator)
    return validator


@pytest.fixture
def http_client(monkeypatch):
    """Create AuditedHTTPClient with fake HTTP and audit dependencies."""
    shared_client = FakeHTTPXClient()
    ephemeral_client = FakeHTTPXClient()
    client_factory = FakeHTTPXClientFactory(shared_client=shared_client, ephemeral_client=ephemeral_client)
    monkeypatch.setattr("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", client_factory)

    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=FakeCallRecorder(),
        state_id="test-state-001",
        run_id="test-run-001",
        telemetry_emit=_ignore_telemetry,
        timeout=30.0,
    )
    client._test_ephemeral_client = ephemeral_client
    return client


def _make_redirect_response(location: str, status_code: int = 301, url: str = "https://93.184.216.34:443/old-path") -> httpx.Response:
    """Create a redirect response with an IP-based URL (as httpx would see it)."""
    request = httpx.Request("GET", url)
    return httpx.Response(
        status_code=status_code,
        headers={"location": location},
        request=request,
    )


def _make_final_response(url: str = "https://93.184.216.34:443/final") -> httpx.Response:
    """Create a 200 OK response."""
    request = httpx.Request("GET", url)
    return httpx.Response(200, text="OK", request=request)


def _make_ssrf_request(url: str, ip: str = "93.184.216.34") -> SSRFSafeRequest:
    """Create an SSRFSafeRequest for the given URL."""
    parsed = httpx.URL(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = str(parsed.raw_path, "ascii") if parsed.raw_path else "/"
    return SSRFSafeRequest(
        original_url=url,
        resolved_ip=ip,
        host_header=parsed.host,
        port=port,
        path=path,
        scheme=parsed.scheme,
        bare_hostname=parsed.host,
    )


@pytest.mark.parametrize("route", ["live", "replay", "hop"])
@pytest.mark.parametrize(
    ("raw", "exact"),
    [("<redacted-http-link>", False), ("<x>", False), ("garbage", False), ("</n>; rel=next", True), (None, True)],
)
def test_link_requires_exact_assessment_for_live_and_archived_transport(http_client, route, raw, exact):
    url = "https://example.com/page"
    headers = [("link", raw)] if raw is not None else []
    if route == "live":
        response = httpx.Response(200, request=httpx.Request("GET", url), headers=headers, content=b"ok")
        transport = http_client._build_replay_transport(response)
        assert (transport is not None) is exact
        if not exact:
            assert http_client._audit_headers(response)["link"] == "<redacted-http-link>"
        return
    hop = route == "hop"
    payload = {"status_code": 200, "transport": {"request_url": url, "headers": headers, "body_b64": "b2s="}}
    evidence = ReplayCallEvidence("source", CallStatus.SUCCESS, payload, None, 0.0)
    if exact:
        restored = http_client._restore_replay_response(evidence, method="GET", expected_url=url, request_headers={}, redirect_hop=hop)
        assert restored.headers.multi_items() == headers
    else:
        with pytest.raises(AuditIntegrityError, match="unsafe transport headers"):
            http_client._restore_replay_response(evidence, method="GET", expected_url=url, request_headers={}, redirect_hop=hop)


@pytest.mark.parametrize("link", ["<redacted-http-link>", "</n>; rel=next", None])
def test_intermediate_link_must_be_exact_for_chain_replay(ssrf_validator, http_client, link):
    initial = _make_ssrf_request("https://example.com/start")
    middle = _make_ssrf_request("https://example.com/middle")
    end = _make_ssrf_request("https://example.com/end")
    ssrf_validator.queue(middle)
    ssrf_validator.queue(end)
    intermediate = _make_redirect_response("/end", url=middle.connection_url)
    if link is not None:
        intermediate.headers["link"] = link
    http_client._test_ephemeral_client.queue_get(
        _make_redirect_response("/middle", url=initial.connection_url),
        intermediate,
        _make_final_response(url=end.connection_url),
    )
    http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True)
    first, last, parent = http_client._execution.calls
    assert last["response_data"].transport is not None
    assert (first["response_data"].transport is not None) is (link != "<redacted-http-link>")
    assert (parent["response_data"].transport is not None) is (link != "<redacted-http-link>")


def test_redirect_times_each_send_and_wait_separately(ssrf_validator, http_client, monkeypatch):
    now = 10.0
    waits = iter([2.0, 3.0])
    sends = iter([(0.125, _make_redirect_response("/end")), (0.25, _make_final_response())])
    http_client._timeout = 0.5

    def acquire() -> None:
        nonlocal now
        now += next(waits)

    def send(*_args, **kwargs):
        nonlocal now
        elapsed, response = next(sends)
        now += elapsed
        kwargs["deadline"].remaining()
        return response

    monkeypatch.setattr(time, "perf_counter", lambda: now)
    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(http_client, "_limiter", SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(http_client, "_request_with_optional_body_cap", send)
    ssrf_validator.queue(_make_ssrf_request("https://example.com/end"))
    http_client.get_ssrf_safe(
        _make_ssrf_request("https://example.com/start"), response_classifier=accept_http_response, follow_redirects=True
    )
    hop, parent = http_client._execution.calls
    assert (hop["latency_ms"], hop["limiter_wait_ms"]) == (250.0, 3000.0)
    assert (parent["latency_ms"], parent["limiter_wait_ms"]) == (375.0, 2000.0)


@pytest.mark.parametrize("malformed_final", [False, True], ids=["usable-final", "malformed-final"])
def test_successful_redirect_archives_complete_hop_for_replay(ssrf_validator, http_client, malformed_final):
    initial_request = _make_ssrf_request("https://example.com/start")
    redirect_response = _make_redirect_response("/end", url="https://93.184.216.34/start")
    final_response = httpx.Response(
        200,
        content=b"final bytes",
        headers={"content-type": "text/plain"},
        request=httpx.Request("GET", "https://93.184.216.34/end"),
    )
    ssrf_validator.queue(_make_ssrf_request("https://example.com/end"))
    http_client._test_ephemeral_client.queue_get(redirect_response, final_response)
    classified: list[httpx.Response] = []

    def classify(response: httpx.Response) -> MalformedResponseReason | None:
        classified.append(response)
        return MalformedResponseReason.INVALID_JSON if malformed_final else None

    response, final_url, _call = http_client.get_ssrf_safe(initial_request, response_classifier=classify, follow_redirects=True)

    assert response.content == b"final bytes"
    assert final_url == "https://example.com/end"
    assert len(classified) == 1 and classified[0] is response
    hop = next(item for item in http_client._execution.calls if item["call_type"] is CallType.HTTP_REDIRECT)
    assert hop["status"] is CallStatus.SUCCESS
    parent = next(item for item in http_client._execution.calls if item["call_type"] is CallType.HTTP)
    assert parent["status"] is (CallStatus.ERROR if malformed_final else CallStatus.SUCCESS)
    archive = parent["response_data"].to_dict()["transport"]
    assert archive["request_url"] == "https://93.184.216.34/end"
    assert archive["logical_url"] == "https://example.com/end"
    assert archive["body_b64"] == base64.b64encode(b"final bytes").decode("ascii")
    assert len(archive["redirect_hops"]) == 1
    assert archive["redirect_hops"][0]["request"]["url"] == "https://example.com/end"
    assert archive["redirect_hops"][0]["response"]["transport"]["body_b64"] == archive["body_b64"]


def test_redirect_limiter_wait_uses_service_cap_and_records_refusal(ssrf_validator, http_client, monkeypatch):
    http_client._timeout = 0.2
    monkeypatch.setattr(time, "monotonic", lambda: 10.0)
    ssrf_validator.queue(_make_ssrf_request("https://example.com/end"))
    http_client._test_ephemeral_client.queue_get(_make_final_response())
    waits = 0
    initial_dispatches: list[str] = []

    def refuse() -> None:
        nonlocal waits
        waits += 1
        if waits == 2:
            raise LimiterWaitExceeded("example", 0.5)

    def first_response(*_args: Any, **_kwargs: Any) -> httpx.Response:
        initial_dispatches.append("start")
        return _make_redirect_response("/end")

    monkeypatch.setattr(http_client, "_limiter", SimpleNamespace(acquire=refuse))
    monkeypatch.setattr(http_client, "_request_with_optional_body_cap", first_response)
    with pytest.raises(LimiterWaitExceeded) as caught:
        http_client.request_ssrf_safe(
            "GET", _make_ssrf_request("https://example.com/start"), response_classifier=accept_http_response, follow_redirects=True
        )
    assert caught.value.wait_budget_seconds == 0.5
    assert waits == 2
    assert initial_dispatches == ["start"]
    assert http_client._test_ephemeral_client.get_calls == []
    redirects = [call for call in http_client._execution.calls if call["call_type"] is CallType.HTTP_REDIRECT]
    assert len(redirects) == 1
    recorded = redirects[0]
    assert recorded["call_type"] is CallType.HTTP_REDIRECT
    assert recorded["status"] is CallStatus.ERROR
    assert recorded["error"].to_dict() == caught.value.to_audit_dict()
    assert recorded["latency_ms"] is None
    assert recorded["limiter_wait_ms"] >= 0
    parents = [call for call in http_client._execution.calls if call["call_type"] is CallType.HTTP]
    assert len(parents) == 1
    parent = parents[0]
    assert parent["status"] is CallStatus.ERROR
    assert parent["response_data"].status_code == 301
    assert parent["error"].status_code == 301
    assert parent["error"].to_dict()["request_sent"] is True
    assert parent["error"].type == "HTTPRedirectError"
    assert parent["latency_ms"] >= 0
    assert parent["limiter_wait_ms"] >= 0


def test_interrupted_redirect_wait_marks_only_the_unsent_hop(http_client, ssrf_validator, monkeypatch):
    initial = _make_ssrf_request("https://example.com/start")
    ssrf_validator.queue(_make_ssrf_request("https://example.com/end"))
    http_client._test_ephemeral_client.queue_get(_make_redirect_response("/end", url=initial.connection_url))
    interruption = InterruptedError("stop")

    def acquire():
        if http_client._test_ephemeral_client.get_calls:
            raise interruption

    monkeypatch.setattr(http_client, "_limiter", SimpleNamespace(acquire=acquire))
    with pytest.raises(LimiterWaitInterrupted) as caught:
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True)
    assert caught.value.__cause__ is interruption
    hop, parent = http_client._execution.calls
    assert hop["latency_ms"] is None and hop["limiter_wait_ms"] >= 0.0
    assert hop["error"].to_dict()["request_sent"] is False
    assert parent["error"].to_dict()["request_sent"] is True
    assert parent["response_data"].status_code == 301


@pytest.mark.parametrize("refusal_hop", [1, 2])
@pytest.mark.parametrize(
    "change",
    [None, "parent", "hop", "latency", "sent_int", "unsent_int", "missing_location", "changed_location", "status_200"],
)
def test_refused_redirect_replays_prior_sends_and_one_no_send(http_client, ssrf_validator, monkeypatch, refusal_hop, change):
    initial = _make_ssrf_request("https://example.com/start")
    target = _make_ssrf_request("https://example.com/end")
    sends = http_client._test_ephemeral_client
    if refusal_hop == 2:
        ssrf_validator.queue(_make_ssrf_request("https://example.com/middle"))
        sends.queue_get(
            _make_redirect_response("/middle", url=initial.connection_url),
            _make_redirect_response("/end", status_code=302, url="https://93.184.216.34/middle"),
        )
    else:
        sends.queue_get(_make_redirect_response("/end", url=initial.connection_url))
    ssrf_validator.queue(target)
    acquired = 0

    def acquire():
        nonlocal acquired
        acquired += 1
        if acquired == refusal_hop + 1:
            raise LimiterWaitExceeded("example", 0.5)

    monkeypatch.setattr(http_client, "_limiter", SimpleNamespace(acquire=acquire))
    with pytest.raises(LimiterWaitExceeded):
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True)
    assert len(sends.get_calls) == refusal_hop
    originals = http_client._execution.calls
    *prior, failed, parent = originals
    assert len(prior) == refusal_hop - 1
    archive = parent["response_data"].to_dict()
    assert archive["redirect_count"] == refusal_hop
    assert archive["transport"]["redirect_hops"][-1] == {
        "request": failed["request_data"].to_dict(),
        "error": failed["error"].to_dict(),
    }
    assert failed["response_data"] is None
    assert parent["error"].request_sent is True
    assert failed["error"].request_sent is False
    assert failed["latency_ms"] is None
    calls = {call["call_index"]: call for call in originals}

    def replay_call(*, current_call_index, call_type, **_kwargs):
        source = calls[current_call_index]
        assert source["call_type"] is call_type
        error = None if source["error"] is None else source["error"].to_dict()
        response = None if source["response_data"] is None else source["response_data"].to_dict()
        latency = source["latency_ms"]
        if change == "parent" and source is parent:
            error["request_sent"] = False
        if change == "sent_int" and source is parent:
            error["request_sent"] = 1
        if change == "unsent_int" and source is parent:
            response["transport"]["redirect_hops"][-1]["error"]["request_sent"] = 0
        if change in {"missing_location", "changed_location"} and source is not failed:
            headers = [] if change == "missing_location" else [["location", "/other"]]
            if source is parent and prior:
                response["transport"]["redirect_hops"][0]["response"]["transport"]["headers"] = headers
            else:
                response["transport"]["headers"] = headers
        if change == "status_200" and source is not failed:
            if source is parent and prior:
                response["transport"]["redirect_hops"][0]["response"]["status_code"] = 200
            else:
                response["status_code"] = 200
                if source is parent:
                    error["status_code"] = 200
        if change == "hop" and source is failed:
            error["service"] = "different"
        if change == "latency" and source is failed:
            latency = 0.0
        return ReplayCallEvidence(
            f"source-{current_call_index}",
            source["status"],
            response,
            error,
            latency,
            limiter_wait_ms=source["limiter_wait_ms"],
        )

    replay = FakeCallRecorder()
    monkeypatch.setattr(http_client, "_execution", replay)
    monkeypatch.setattr(http_client, "_call_mode_session", SimpleNamespace(mode=RunMode.REPLAY, replay_call=replay_call))
    timing = CallTiming()
    with pytest.raises(AuditIntegrityError if change else LimiterWaitExceeded) as caught:
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True, timing=timing)
    assert acquired == refusal_hop + 1
    assert len(sends.get_calls) == refusal_hop
    if change:
        assert replay.calls == []
    else:
        assert caught.value.to_audit_dict() == failed["error"].to_dict()
        assert timing.latency_ms == parent["latency_ms"]
        assert timing.limiter_wait_ms == parent["limiter_wait_ms"]
        for source, copy in zip(originals, replay.calls, strict=True):
            assert copy["latency_ms"] == source["latency_ms"]
            assert copy["limiter_wait_ms"] == source["limiter_wait_ms"]
            assert copy["status"] is source["status"]
            assert copy["source_call_id"] == f"source-{source['call_index']}"
            if source["error"] is not None:
                assert copy["error"].to_dict() == source["error"].to_dict()


def test_url_refusal_and_failed_hop_records_are_closed():
    request = HTTPCallRequest(method="GET", url="https://example.com/x", headers={}, hop_number=1, redirect_from="https://example.com/")
    refused = HTTPCallError(type="SSRFBlockedError", message="refused", url_refusal="blocked_range")
    assert HTTPRedirectReplayHop(request=request, error=refused).to_dict()["error"]["url_refusal"] == "blocked_range"
    with pytest.raises(ValueError, match="URL refusal"):
        HTTPCallError(type="SSRFBlockedError", message="refused", url_refusal="not_a_kind")
    with pytest.raises(ValueError, match="cannot describe a response"):
        HTTPRedirectReplayHop(request=request, error=HTTPCallError(type="HTTPError", message="HTTP 500", status_code=500))


def _replay_calls(http_client, monkeypatch, damage) -> FakeCallRecorder:
    """Replay the recorded calls after ``damage`` changed the hop's record, its copy in the parent and the parent's error."""
    recorded = {}
    for call in http_client._execution.calls:
        error = None if call["error"] is None else call["error"].to_dict()
        response = None if call["response_data"] is None else call["response_data"].to_dict()
        recorded[call["call_index"]] = (call, response, error)
    (_, _, hop_error), (_, archive, parent_error) = recorded.values()
    damage(hop_error, archive["transport"]["redirect_hops"][-1], parent_error)

    def replay_call(*, current_call_index, call_type, **_kwargs):
        source, response, error = recorded[current_call_index]
        assert source["call_type"] is call_type
        return ReplayCallEvidence(
            f"source-{current_call_index}",
            source["status"],
            response,
            error,
            source["latency_ms"],
            limiter_wait_ms=source["limiter_wait_ms"],
        )

    replay = FakeCallRecorder()
    monkeypatch.setattr(http_client, "_execution", replay)
    monkeypatch.setattr(http_client, "_call_mode_session", SimpleNamespace(mode=RunMode.REPLAY, replay_call=replay_call))
    return replay


def _undamaged(_hop_error, _copy, _parent_error) -> None:
    pass


def _changed(*places, **values):
    """Give the same wrong values to the named copies of the failure."""

    def damage(hop_error, copy, parent_error) -> None:
        for place, error in (("hop", hop_error), ("copy", copy["error"]), ("parent", parent_error)):
            if place in places:
                error.update(values)

    return damage


def _without_kind(hop_error, copy, parent_error) -> None:
    for error in (hop_error, copy["error"], parent_error):
        del error["url_refusal"]


def _limit_after_failed_hop(_hop_error, _copy, parent_error) -> None:
    parent_error.clear()
    parent_error.update(type="TooManyRedirects", message="Exceeded maximum redirects (1)")


_EVERYWHERE = ("hop", "copy", "parent")


@pytest.mark.parametrize(
    ("damage", "replays"),
    [
        (_undamaged, True),
        (_changed("hop", url_refusal="always_blocked_range"), False),
        (_changed("copy", url_refusal="always_blocked_range"), False),
        (_changed("parent", url_refusal="always_blocked_range"), False),
        (_changed(*_EVERYWHERE, url_refusal="not_a_kind"), False),
        (_changed(*_EVERYWHERE, url_refusal="dns_failed"), False),
        (_changed(*_EVERYWHERE, type="ConnectError"), False),
        (_changed(*_EVERYWHERE, extra="field"), False),
        (_without_kind, False),
        (_limit_after_failed_hop, False),
    ],
    ids=["same", "hop", "copy", "parent", "unknown-kind", "kind-of-other-type", "other-type", "extra-field", "no-kind", "limit"],
)
def test_refused_redirect_target_replays_only_from_a_consistent_record(http_client, ssrf_validator, monkeypatch, damage, replays):
    initial = _make_ssrf_request("https://example.com/start")
    http_client._test_ephemeral_client.queue_get(_make_redirect_response("https://inside.example/x", url=initial.connection_url))
    refused = SSRFBlockedError("Blocked IP range", kind="blocked_range")
    ssrf_validator.queue(refused)
    with pytest.raises(SSRFBlockedError):
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True, max_redirects=1)
    originals = http_client._execution.calls
    assert [call["error"].to_dict()["url_refusal"] for call in originals] == ["blocked_range", "blocked_range"]
    replay = _replay_calls(http_client, monkeypatch, damage)

    with pytest.raises(SSRFBlockedError if replays else AuditIntegrityError) as caught:
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True, max_redirects=1)

    assert len(ssrf_validator.calls) == 1
    if not replays:
        assert replay.calls == []
        return
    assert (str(caught.value), caught.value.kind) == (str(refused), refused.kind)
    assert [(call["status"], call["error"].to_dict()) for call in replay.calls] == [
        (call["status"], call["error"].to_dict()) for call in originals
    ]


def _refused_body() -> HTTPResponseBodyRefused:
    payload = HTTPCallResponse(status_code=200, headers={}, body_size=6, body={"_truncated": True, "_reason": "response.size_limit"})
    return HTTPResponseBodyRefused(reason=ResponseRefusedReason.SIZE_LIMIT, body_size=6, max_body_bytes=5, response_payload=payload)


def _without_sizes(*errors) -> None:
    for error in errors:
        del error["refused_body_size"], error["body_limit"]


@pytest.mark.parametrize(
    ("damage", "replays"),
    [
        (lambda error, response: None, True),
        (lambda error, response: _without_sizes(error), False),
        (lambda error, response: error.pop("refused_body_size"), False),
        (lambda error, response: error.pop("body_limit"), False),
        (lambda error, response: error.update(refused_body_size=7), False),
        (lambda error, response: error.update(refused_body_size=5), False),
        (lambda error, response: error.update(body_limit=6), False),
        (lambda error, response: error.update(reason="coding.invalid"), False),
        (lambda error, response: error.update(reason="not_a_reason"), False),
        (lambda error, response: error.update(status_code=404), False),
        (lambda error, response: error.update(message="other"), False),
        (lambda error, response: error.update(extra="field"), False),
        (lambda error, response: response.update(body_size=7), False),
        (lambda error, response: response.update(status_code=404), False),
        (lambda error, response: response.update(extra="field"), False),
        (lambda error, response: response.pop("body"), False),
    ],
    ids=[
        "same",
        "no-sizes",
        "no-size",
        "no-limit",
        "other-size",
        "size-in-limit",
        "limit-over-size",
        "other-reason",
        "unknown-reason",
        "error-status",
        "message",
        "extra-error",
        "response-size",
        "response-status",
        "extra-response",
        "no-body",
    ],
)
def test_refused_body_replays_only_from_a_consistent_record(http_client, monkeypatch, damage, replays):
    _replay_refused_body(http_client, monkeypatch, damage, replays=replays)


def test_a_refused_body_is_never_a_recorded_success(http_client, monkeypatch):
    _replay_refused_body(http_client, monkeypatch, lambda error, response: None, replays=False, status=CallStatus.SUCCESS)


def _replay_refused_body(http_client, monkeypatch, damage, *, replays, status=CallStatus.ERROR) -> None:
    initial = _make_ssrf_request("https://example.com/large")
    http_client._test_ephemeral_client.queue_get(_refused_body())
    with pytest.raises(HTTPResponseBodyRefused):
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response)
    (source,) = http_client._execution.calls
    error, response = source["error"].to_dict(), source["response_data"].to_dict()
    damage(error, response)
    assert source["status"] is CallStatus.ERROR
    evidence = ReplayCallEvidence("source-1", status, response, error, source["latency_ms"], limiter_wait_ms=source["limiter_wait_ms"])
    replay = FakeCallRecorder()
    monkeypatch.setattr(http_client, "_execution", replay)
    monkeypatch.setattr(http_client, "_call_mode_session", SimpleNamespace(mode=RunMode.REPLAY, replay_call=lambda **_kwargs: evidence))

    with pytest.raises(HTTPResponseBodyRefused if replays else AuditIntegrityError) as caught:
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response)

    assert len(http_client._test_ephemeral_client.get_calls) == 1
    if not replays:
        assert replay.calls == []
        return
    assert (caught.value.reason, caught.value.body_size, caught.value.max_body_bytes) == (ResponseRefusedReason.SIZE_LIMIT, 6, 5)
    (call,) = replay.calls
    assert (call["error"].to_dict(), call["response_data"].to_dict()) == (error, response)
    # The source run sent this request, so that the current headers must be sendable too.
    with pytest.raises(InvalidHTTPHeaderValue):
        http_client.get_ssrf_safe(initial, headers={"X-Key": "bad\nvalue"}, response_classifier=accept_http_response)
    assert len(replay.calls) == 1


@pytest.mark.parametrize("reason", ["dns_timeout", "connection"])
def test_redirect_without_a_connection_replays_its_transport_error(http_client, ssrf_validator, monkeypatch, reason):
    initial = _make_ssrf_request("https://example.com/start")
    sends = http_client._test_ephemeral_client
    sends.queue_get(_make_redirect_response("/end", url=initial.connection_url))
    if reason == "dns_timeout":
        ssrf_validator.queue(NetworkError("DNS timed out", kind="dns_timeout"))
        expected: type[Exception] = httpx.ConnectTimeout
    else:
        ssrf_validator.queue(_make_ssrf_request("https://example.com/end"))
        sends.queue_get(httpx.ConnectError("refused"))
        expected = httpx.ConnectError
    with pytest.raises(expected) as live:
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True)
    originals = http_client._execution.calls
    sent = len(sends.get_calls)
    replay = _replay_calls(http_client, monkeypatch, _undamaged)

    with pytest.raises(expected) as caught:
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True)

    assert type(caught.value) is type(live.value) and str(caught.value) == str(live.value)
    assert len(sends.get_calls) == sent
    assert [call["error"].to_dict() for call in replay.calls] == [call["error"].to_dict() for call in originals]


@pytest.mark.parametrize("change", [None, "limit", "last-hop", "parent-field"])
def test_redirect_limit_replays_only_from_a_full_chain(http_client, ssrf_validator, monkeypatch, change):
    initial = _make_ssrf_request("https://example.com/start")
    http_client._test_ephemeral_client.queue_get(
        _make_redirect_response("/middle", url=initial.connection_url),
        _make_redirect_response("/end", status_code=302, url="https://93.184.216.34:443/middle"),
    )
    ssrf_validator.queue(_make_ssrf_request("https://example.com/middle"))
    with pytest.raises(httpx.TooManyRedirects):
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True, max_redirects=1)

    def damage(_hop_error, copy, parent_error) -> None:
        if change == "last-hop":
            copy["response"]["status_code"] = 200
        if change == "parent-field":
            parent_error["status_code"] = 301

    replay = _replay_calls(http_client, monkeypatch, damage)
    if change == "last-hop":
        # The hop's own record agrees with its copy: the chain ended with an answer.
        source = http_client._call_mode_session.replay_call

        def answered(**kwargs):
            evidence = source(**kwargs)
            if kwargs["call_type"] is not CallType.HTTP_REDIRECT:
                return evidence
            return replace(evidence, response_data={**evidence.response_data, "status_code": 200})

        http_client._call_mode_session.replay_call = answered
    limit = 2 if change == "limit" else 1
    with pytest.raises(AuditIntegrityError if change else httpx.TooManyRedirects):
        http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True, max_redirects=limit)
    assert len(replay.calls) == (0 if change else 2)


@pytest.mark.parametrize("terminal", [200, 404, 503, "refused"])
def test_chain_replays_archived_waits_and_verifies_fresh_calls(ssrf_validator, monkeypatch, terminal):
    """Exercise both copies of each hop through the real operation recorder."""
    refuse = terminal == "refused"
    initial = _make_ssrf_request("https://example.com/start")
    middle = _make_ssrf_request("https://example.com/middle")
    end = _make_ssrf_request("https://example.com/end")
    source = make_recorder_with_run(run_id="live")
    execution = source.execution
    transport = FakeHTTPXClient()
    monkeypatch.setattr(http_client_module, "deadline_bound_client", lambda **options: transport)
    now = 1.0
    monkeypatch.setattr(time, "perf_counter", lambda: now)

    def acquire():
        nonlocal now, attempts
        assert mode is not RunMode.REPLAY
        now += 0.25 if mode is RunMode.LIVE else 0.5
        attempts += 1
        if attempts == 3 and refuse:
            raise LimiterWaitExceeded("example", 0.5)

    with closing(source.db):
        for mode in (RunMode.LIVE, RunMode.REPLAY, RunMode.VERIFY):
            attempts = 0
            if mode is not RunMode.LIVE:
                source.run_lifecycle.begin_run(
                    config={},
                    canonical_version=CANONICAL_VERSION,
                    run_id=mode.value,
                    run_mode=mode,
                    replay_from_run_id=source.run_id,
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                )
                register_test_node(source.data_flow, mode.value, source.source_node_id, node_type=NodeType.SOURCE, plugin_name="source")
            token = leader_coordination_token(source.factory, mode.value)
            operation = execution.begin_operation(source.source_node_id, "source_load", coordination_token=token)
            session = None
            if mode is not RunMode.LIVE:
                session = AuditedCallModeSession(
                    source.factory, current_run_id=mode.value, source_run_id=source.run_id, mode=mode, coordination_token=token
                )
            if mode is not RunMode.REPLAY:
                ssrf_validator.queue(middle, end)
                hop = _make_redirect_response("/end", url=middle.connection_url)
                hop.headers["date"] = "Wed, 21 Oct 2015 07:28:00 GMT" if mode is RunMode.LIVE else "Wed, 21 Oct 2015 07:28:01 GMT"
                transport.queue_get(_make_redirect_response("/middle", url=initial.connection_url), hop)
                if not refuse:
                    transport.queue_get(httpx.Response(terminal, content=b"terminal", request=httpx.Request("GET", end.connection_url)))
            with closing(
                AuditedHTTPClient(
                    known_sent_values=NO_KNOWN_SENT_VALUES,
                    post_effect=CallEffect.CHANGES,
                    execution=execution,
                    state_id=None,
                    operation_id=operation.operation_id,
                    run_id=mode.value,
                    coordination_token=token,
                    telemetry_emit=_ignore_telemetry,
                    call_mode_session=session,
                    limiter=SimpleNamespace(acquire=acquire),
                )
            ) as client:
                if refuse:
                    with pytest.raises(LimiterWaitExceeded):
                        client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True)
                else:
                    result, url, _call = client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True)
                    assert result.status_code == terminal and result.content == b"terminal" and url == end.original_url
            if session is not None:
                session.assert_complete()
            calls = sorted(execution.get_operation_calls(operation.operation_id), key=lambda call: call.call_index)
            assert [call.call_type for call in calls] == [CallType.HTTP, CallType.HTTP_REDIRECT, CallType.HTTP_REDIRECT]
            assert [call.limiter_wait_ms for call in calls] == [500.0 if mode is RunMode.VERIFY else 250.0] * 3
            assert [call.latency_ms for call in calls] == [0.0, 0.0, None if refuse else 0.0]
            assert attempts == (0 if mode is RunMode.REPLAY else 3)
            if mode is RunMode.LIVE:
                archived = calls
            elif mode is RunMode.REPLAY:
                assert [call.source_call_id for call in calls] == [call.call_id for call in archived]
            else:
                decisions = execution.get_verification_decisions_for_run(mode.value)
                assert len(decisions) == 3 and all(decision.is_match for decision in decisions)
        assert len(transport.get_calls) == (4 if refuse else 6)
        if terminal in (404, 503):
            expected = {"type": "HTTPError", "message": f"HTTP {terminal}", "status_code": terminal}
            for run in (archived, calls):
                assert [call.status for call in run] == [CallStatus.ERROR, CallStatus.SUCCESS, CallStatus.ERROR]
                assert [decode_call_error(call.error_json) for call in run] == [expected, None, expected]


@pytest.mark.parametrize("target", [RunMode.REPLAY, RunMode.VERIFY])
def test_redirect_404_keeps_the_row_error_and_complete_hop_evidence(target):
    source = make_recorder_with_run(run_id="live")
    with closing(source.db):
        for mode in (RunMode.LIVE, target):
            with respx.mock as router, patch("socket.getaddrinfo", side_effect=web._dns) as dns:
                if mode is not RunMode.REPLAY:
                    router.get(f"https://{web._IP}:443/start").respond(301, headers={"location": "/end"})
                    router.get(f"https://{web._IP}:443/end").respond(404, headers={"content-type": "text/html"}, text="missing")
                result, calls = web._scrape_run(
                    source, mode, data={"url": "https://example.com/start"}, transform=web._transform("link_header")
                )
                assert result.status == "error" and not result.retryable
                assert result.reason["reason"] == "api_error" and "404" in result.reason["error"]
                assert len(router.calls) == (0 if mode is RunMode.REPLAY else 2)
                if mode is RunMode.REPLAY:
                    dns.assert_not_called()
            if mode is RunMode.LIVE:
                archived = calls
        expected = {"type": "HTTPError", "message": "HTTP 404", "status_code": 404}
        for parent, hop in (archived, calls):
            assert (parent.call_type, hop.call_type) == (CallType.HTTP, CallType.HTTP_REDIRECT)
            assert parent.status is hop.status is CallStatus.ERROR
            assert decode_call_error(hop.error_json) == decode_call_error(parent.error_json) == expected
            assert parent.response_ref and hop.response_ref


@pytest.mark.parametrize("change", [None, "missing", "type", "message", "status_code", "extra", "success_with_error"])
def test_replay_checks_terminal_redirect_status_evidence(http_client, change):
    url = "https://93.184.216.34/end"
    code = 200 if change == "success_with_error" else 503
    payload = {"status_code": code, "transport": {"request_url": url, "headers": [], "body_b64": "b2s="}}
    error = {"type": "HTTPError", "message": "HTTP 503", "status_code": 503}
    if change == "missing":
        error = None
    elif change in {"type", "message", "status_code", "extra"}:
        error[change] = 404 if change == "status_code" else "altered"
    evidence = ReplayCallEvidence("source", CallStatus.SUCCESS if code == 200 else CallStatus.ERROR, payload, error, 0.0)
    if change is None:
        response = http_client._restore_replay_response(evidence, method="GET", expected_url=url, request_headers={}, redirect_hop=True)
        assert response.status_code == 503
    else:
        with pytest.raises(AuditIntegrityError):
            http_client._restore_replay_response(evidence, method="GET", expected_url=url, request_headers={}, redirect_hop=True)


@pytest.mark.parametrize("change", [None, "different_status", "parent_error", "hop_error"])
def test_terminal_redirect_agrees_with_parent_before_replay_writes(http_client, ssrf_validator, monkeypatch, change):
    initial = _make_ssrf_request("https://example.com/start")
    end = _make_ssrf_request("https://example.com/end")
    ssrf_validator.queue(end)
    http_client._test_ephemeral_client.queue_get(
        _make_redirect_response("/end", url=initial.connection_url),
        httpx.Response(404, request=httpx.Request("GET", end.connection_url), content=b"missing"),
    )
    http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True)
    hop, parent = http_client._execution.calls

    def replay_call(*, call_type, **_kwargs):
        source = parent if call_type is CallType.HTTP else hop
        error = source["error"].to_dict()
        response = source["response_data"].to_dict()
        if source is parent and change == "different_status":
            response["status_code"] = 503
            error.update(status_code=503, message="HTTP 503")
        elif (source is parent and change == "parent_error") or (source is hop and change == "hop_error"):
            error["message"] = "altered"
        return ReplayCallEvidence(call_type.value, CallStatus.ERROR, response, error, source["latency_ms"])

    replay = FakeCallRecorder()
    monkeypatch.setattr(http_client, "_execution", replay)
    monkeypatch.setattr(http_client, "_call_mode_session", SimpleNamespace(mode=RunMode.REPLAY, replay_call=replay_call))
    if change is not None:
        with pytest.raises(AuditIntegrityError):
            http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True)
        assert replay.calls == []
    else:
        result, _, _call = http_client.get_ssrf_safe(initial, response_classifier=accept_http_response, follow_redirects=True)
        assert result.status_code == 404 and result.content == b"missing"
        assert [call["error"].to_dict() for call in replay.calls] == [hop["error"].to_dict(), parent["error"].to_dict()]


@pytest.mark.timing_sensitive
def test_redirect_dns_uses_remaining_request_budget_and_records_one_refusal(http_client, monkeypatch):
    # The first answer and its record use the same budget; the lookup must still be reached.
    http_client._timeout = 1.0
    http_client._test_ephemeral_client.queue_get(_make_redirect_response("/end"), _make_final_response())
    monkeypatch.setattr(http_client_module, "validate_url_for_ssrf", web_security.validate_url_for_ssrf)

    with blocked_dns():
        started = time.monotonic()
        with pytest.raises(httpx.ConnectTimeout):
            http_client.request_ssrf_safe(
                "GET", _make_ssrf_request("https://example.com/start"), response_classifier=accept_http_response, follow_redirects=True
            )
        assert time.monotonic() - started < 5
    redirects = [call for call in http_client._execution.calls if call["call_type"] is CallType.HTTP_REDIRECT]
    assert len(redirects) == 1
    assert redirects[0]["status"] is CallStatus.ERROR


class TestRelativeRedirectResolution:
    """Relative redirects must resolve against hostname, not IP."""

    def test_relative_redirect_resolves_against_hostname(self, ssrf_validator, http_client):
        """Location: /new-path should produce https://example.com/new-path, not https://93.184.216.34/new-path."""
        redirect_response = _make_redirect_response("/new-path")
        final_response = _make_final_response()

        ssrf_validator.queue(_make_ssrf_request("https://example.com/new-path"))
        http_client._test_ephemeral_client.queue_get(final_response)

        result, count, _final_url = http_client._follow_redirects_safe(
            response=redirect_response,
            max_redirects=5,
            timeout=10.0,
            original_headers={"User-Agent": "test"},
            original_url="https://example.com/old-path",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        # validate_url_for_ssrf should receive hostname-based URL
        assert ssrf_validator.calls == [ValidationCall("https://example.com/new-path", ())]
        assert result.status_code == 200
        assert count == 1

    def test_relative_redirect_preserves_scheme_and_host(self, ssrf_validator, http_client):
        """Relative redirect should preserve scheme and host from original URL."""
        redirect_response = _make_redirect_response("/api/v2/resource")
        final_response = _make_final_response()

        ssrf_validator.queue(_make_ssrf_request("https://api.example.com/api/v2/resource"))
        http_client._test_ephemeral_client.queue_get(final_response)

        http_client._follow_redirects_safe(
            response=redirect_response,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://api.example.com/api/v1/resource",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        assert ssrf_validator.calls == [ValidationCall("https://api.example.com/api/v2/resource", ())]


class TestAbsoluteRedirectResolution:
    """Absolute redirects carry their own hostname — should work regardless."""

    def test_absolute_redirect_to_different_host(self, ssrf_validator, http_client):
        """Location: https://other.com/page should use other.com, not original host."""
        redirect_response = _make_redirect_response("https://other.com/page")
        final_response = _make_final_response()

        ssrf_validator.queue(_make_ssrf_request("https://other.com/page", ip="198.51.100.1"))
        http_client._test_ephemeral_client.queue_get(final_response)

        http_client._follow_redirects_safe(
            response=redirect_response,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://example.com/start",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        assert ssrf_validator.calls == [ValidationCall("https://other.com/page", ())]


class TestChainedRedirects:
    """Redirect chains must track hostname through each hop."""

    def test_chained_relative_redirects_track_hostname(self, ssrf_validator, http_client):
        """Relative -> relative should keep resolving against the logical hostname."""
        redirect1 = _make_redirect_response("/step2")
        redirect2 = _make_redirect_response("/step3", url="https://93.184.216.34:443/step2")
        final_response = _make_final_response()

        ssrf_validator.queue(
            _make_ssrf_request("https://example.com/step2"),
            _make_ssrf_request("https://example.com/step3"),
        )
        http_client._test_ephemeral_client.queue_get(redirect2, final_response)

        result, count, _final_url = http_client._follow_redirects_safe(
            response=redirect1,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://example.com/step1",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        assert ssrf_validator.calls == [
            ValidationCall("https://example.com/step2", ()),
            ValidationCall("https://example.com/step3", ()),
        ]
        assert result.status_code == 200
        assert count == 2

    def test_absolute_redirect_updates_hostname_for_subsequent_relative(self, ssrf_validator, http_client):
        """Absolute redirect to new.com, then relative /page, should resolve as https://new.com/page."""
        redirect1 = _make_redirect_response("https://new.com/")
        redirect2 = _make_redirect_response("/page", url="https://203.0.113.1:443/")
        final_response = _make_final_response()

        ssrf_validator.queue(
            _make_ssrf_request("https://new.com/", ip="203.0.113.1"),
            _make_ssrf_request("https://new.com/page", ip="203.0.113.1"),
        )
        http_client._test_ephemeral_client.queue_get(redirect2, final_response)

        result, count, _final_url = http_client._follow_redirects_safe(
            response=redirect1,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://example.com/start",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        assert ssrf_validator.calls == [
            ValidationCall("https://new.com/", ()),
            ValidationCall("https://new.com/page", ()),
        ]
        assert result.status_code == 200
        assert count == 2


class TestHostHeaderAndSNI:
    """Host header and SNI must use hostname from validate_url_for_ssrf, not IP."""

    def test_host_header_uses_hostname_not_ip(self, ssrf_validator, http_client):
        """Host header on redirect hop should be the hostname, not the resolved IP."""
        redirect_response = _make_redirect_response("/new-path")
        final_response = _make_final_response()

        ssrf_req = _make_ssrf_request("https://example.com/new-path")
        ssrf_validator.queue(ssrf_req)
        http_client._test_ephemeral_client.queue_get(final_response)

        http_client._follow_redirects_safe(
            response=redirect_response,
            max_redirects=5,
            timeout=10.0,
            original_headers={"User-Agent": "test", "Host": "should-be-overwritten"},
            original_url="https://example.com/old-path",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        # Check the headers passed to client.get()
        headers = http_client._test_ephemeral_client.get_calls[-1].kwargs["headers"]
        assert headers["Host"] == "example.com"

    def test_sni_hostname_set_for_https_redirect(self, ssrf_validator, http_client):
        """TLS SNI should use the hostname from the redirect target, not IP."""
        redirect_response = _make_redirect_response("/secure-path")
        final_response = _make_final_response()

        ssrf_req = _make_ssrf_request("https://secure.example.com/secure-path")
        ssrf_validator.queue(ssrf_req)
        http_client._test_ephemeral_client.queue_get(final_response)

        http_client._follow_redirects_safe(
            response=redirect_response,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://secure.example.com/old-path",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        extensions = http_client._test_ephemeral_client.get_calls[-1].kwargs["extensions"]
        assert extensions["sni_hostname"] == "secure.example.com"


class TestNonRedirectPassthrough:
    """Non-redirect responses should pass through unchanged."""

    def test_non_redirect_response_returned_as_is(self, http_client):
        """A 200 response should be returned without modification."""
        response = _make_final_response()

        result, count, _final_url = http_client._follow_redirects_safe(
            response=response,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://example.com/page",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        assert result is response
        assert result.status_code == 200
        assert count == 0


class TestRedirectAuditRecording:
    """Each redirect hop must be individually recorded in the audit trail."""

    def test_single_redirect_records_one_hop(self, ssrf_validator, http_client):
        """A single redirect should produce exactly one HTTP_REDIRECT record_call."""
        redirect_response = _make_redirect_response("/new-path")
        final_response = _make_final_response()

        ssrf_validator.queue(_make_ssrf_request("https://example.com/new-path"))
        http_client._test_ephemeral_client.queue_get(final_response)

        http_client._follow_redirects_safe(
            response=redirect_response,
            max_redirects=5,
            timeout=10.0,
            original_headers={"User-Agent": "test"},
            original_url="https://example.com/old-path",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        recorder = http_client._execution
        assert len(recorder.calls) == 1
        kw = recorder.calls[0]
        assert kw["call_type"] == CallType.HTTP_REDIRECT
        assert kw["status"] == CallStatus.SUCCESS
        assert kw["state_id"] == "test-state-001"
        assert kw["request_data"].to_dict()["url"] == "https://example.com/new-path"
        assert kw["request_data"].to_dict()["hop_number"] == 1
        assert kw["response_data"].to_dict()["status_code"] == 200

    def test_chained_redirects_record_multiple_hops(self, ssrf_validator, http_client):
        """Two redirects should produce two HTTP_REDIRECT record_call invocations."""
        redirect1 = _make_redirect_response("/step2")
        redirect2 = _make_redirect_response("/step3", url="https://93.184.216.34:443/step2")
        final_response = _make_final_response()

        ssrf_validator.queue(
            _make_ssrf_request("https://example.com/step2"),
            _make_ssrf_request("https://example.com/step3"),
        )
        http_client._test_ephemeral_client.queue_get(redirect2, final_response)

        http_client._follow_redirects_safe(
            response=redirect1,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://example.com/step1",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        recorder = http_client._execution
        assert len(recorder.calls) == 2

        # First hop
        kw1 = recorder.calls[0]
        assert kw1["call_type"] == CallType.HTTP_REDIRECT
        assert kw1["request_data"].to_dict()["hop_number"] == 1
        assert kw1["request_data"].to_dict()["url"] == "https://example.com/step2"

        # Second hop
        kw2 = recorder.calls[1]
        assert kw2["call_type"] == CallType.HTTP_REDIRECT
        assert kw2["request_data"].to_dict()["hop_number"] == 2
        assert kw2["request_data"].to_dict()["url"] == "https://example.com/step3"

    def test_hop_records_include_redirect_from(self, ssrf_validator, http_client):
        """redirect_from captures the URL we're redirecting FROM (lineage within chain)."""
        redirect_response = _make_redirect_response("https://other.com/page")
        final_response = _make_final_response()

        ssrf_validator.queue(_make_ssrf_request("https://other.com/page", ip="198.51.100.1"))
        http_client._test_ephemeral_client.queue_get(final_response)

        http_client._follow_redirects_safe(
            response=redirect_response,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://example.com/start",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        kw = http_client._execution.calls[0]
        assert kw["request_data"].to_dict()["redirect_from"] == "https://example.com/start"
        assert kw["request_data"].to_dict()["url"] == "https://other.com/page"

    def test_hop_records_include_resolved_ip(self, ssrf_validator, http_client):
        """Each hop record must include the resolved IP from SSRF validation."""
        redirect_response = _make_redirect_response("/new-path")
        final_response = _make_final_response()

        ssrf_validator.queue(_make_ssrf_request("https://example.com/new-path", ip="93.184.216.34"))
        http_client._test_ephemeral_client.queue_get(final_response)

        http_client._follow_redirects_safe(
            response=redirect_response,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://example.com/old-path",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        kw = http_client._execution.calls[0]
        assert kw["request_data"].to_dict()["resolved_ip"] == "93.184.216.34"

    def test_hop_records_have_latency(self, ssrf_validator, http_client):
        """Each hop record must include latency_ms."""
        redirect_response = _make_redirect_response("/new-path")
        final_response = _make_final_response()

        ssrf_validator.queue(_make_ssrf_request("https://example.com/new-path"))
        http_client._test_ephemeral_client.queue_get(final_response)

        http_client._follow_redirects_safe(
            response=redirect_response,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://example.com/old-path",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        kw = http_client._execution.calls[0]
        assert "latency_ms" in kw
        assert isinstance(kw["latency_ms"], float)
        assert kw["latency_ms"] >= 0

    def test_no_hop_recorded_when_no_redirects(self, http_client):
        """A non-redirect response should produce zero HTTP_REDIRECT records."""
        response = _make_final_response()

        http_client._follow_redirects_safe(
            response=response,
            max_redirects=5,
            timeout=10.0,
            original_headers={},
            original_url="https://example.com/page",
            known_sent_values=NO_KNOWN_SENT_VALUES,
        )

        assert http_client._execution.calls == []


class TestBug4_7_FailedHopRecordsAuditTrail:
    """Bug 4.7: Failed redirect hops are recorded in audit trail.

    Previously, if a redirect hop's HTTP request failed (e.g., connection
    error), the hop was never recorded in the audit trail because the
    recording happened after the request. Now the audit trail records
    the failed hop with CallStatus.ERROR before re-raising the exception.
    """

    def test_failed_hop_recorded_with_error_status(self, ssrf_validator, http_client):
        """Redirect hop that raises exception is still recorded in audit trail."""
        redirect_response = _make_redirect_response("/new-path")

        ssrf_validator.queue(_make_ssrf_request("https://example.com/new-path"))
        # Simulate a connection error during the hop request
        http_client._test_ephemeral_client.queue_get(httpx.ConnectError("Connection refused"))

        with pytest.raises(httpx.ConnectError):
            http_client._follow_redirects_safe(
                response=redirect_response,
                max_redirects=5,
                timeout=10.0,
                original_headers={},
                original_url="https://example.com/old-path",
                known_sent_values=NO_KNOWN_SENT_VALUES,
            )

        # The failed hop MUST still be recorded in the audit trail
        assert len(http_client._execution.calls) == 1
        call_kwargs = http_client._execution.calls[0]
        assert call_kwargs["call_type"] == CallType.HTTP_REDIRECT
        assert call_kwargs["status"] == CallStatus.ERROR
        assert "ConnectError" in call_kwargs["error"].type
        assert "Connection refused" in call_kwargs["error"].message
        assert isinstance(call_kwargs["latency_ms"], float)
        assert call_kwargs["latency_ms"] >= 0

    @pytest.mark.parametrize("size_limit", [False, True], ids=["connection", "size-limit"])
    def test_failed_hop_audit_sanitizes_connection_url_without_changing_raised_error(
        self,
        ssrf_validator: FakeSSRFValidator,
        http_client: AuditedHTTPClient,
        monkeypatch: pytest.MonkeyPatch,
        size_limit: bool,
    ) -> None:
        """IP-pinned redirect errors retain diagnostics without raw query credentials."""
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-http-error-audit")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
        redirect_response = _make_redirect_response("https://redirect.example.com/huge?token=HOP_SECRET&view=summary#HOP_FRAGMENT")
        redirect_request = _make_ssrf_request(
            "https://redirect.example.com/huge?token=HOP_SECRET&view=summary#HOP_FRAGMENT",
            ip="198.51.100.10",
        )
        ssrf_validator.queue(redirect_request)
        response_payload = HTTPCallResponse(
            status_code=200,
            headers={},
            body_size=6,
            body={"_truncated": True, "_reason": "response.size_limit"},
        )
        failure = (
            HTTPResponseBodyRefused(
                reason=ResponseRefusedReason.SIZE_LIMIT,
                body_size=6,
                max_body_bytes=5,
                response_payload=response_payload,
            )
            if size_limit
            else httpx.ConnectError(f"Connection failed for {redirect_request.connection_url}")
        )
        http_client._test_ephemeral_client.queue_get(failure)

        with pytest.raises(type(failure)) as exc_info:
            http_client._follow_redirects_safe(
                response=redirect_response,
                max_redirects=5,
                timeout=10.0,
                original_headers={},
                original_url="https://example.com/start",
                known_sent_values=NO_KNOWN_SENT_VALUES,
            )

        assert exc_info.value is failure
        assert len(http_client._execution.calls) == 1
        hop = http_client._execution.calls[0]
        recorded_message = hop["error"].message
        if size_limit:
            assert recorded_message == "response.size_limit"
            assert hop["error"].reason is ResponseRefusedReason.SIZE_LIMIT
            assert hop["response_data"] == response_payload
        else:
            assert "198.51.100.10:443/huge" in recorded_message
            assert "view=summary" in recorded_message
            assert "token=" in recorded_message
        assert "HOP_SECRET" not in recorded_message
        assert "HOP_FRAGMENT" not in recorded_message


class TestRedirectValidationFailuresPreserveEvidence:
    """Blocked redirect validation must retain both hop and triggering response evidence."""

    def test_blocked_redirect_records_hop_error_and_triggering_3xx_response(self, ssrf_validator, http_client):
        """Redirect validation failures must preserve both redirect target and 3xx response."""
        from elspeth.core.security.web import SSRFBlockedError

        redirect_url = "http://169.254.169.254/latest/meta-data/"
        initial_request = _make_ssrf_request("http://example.com/start")
        redirect_response = httpx.Response(
            301,
            headers={"location": redirect_url},
            request=httpx.Request("GET", "http://93.184.216.34:80/start"),
        )

        ssrf_validator.queue(SSRFBlockedError("blocked redirect", kind="blocked_range"))
        http_client._test_ephemeral_client.queue_get(redirect_response)

        with pytest.raises(SSRFBlockedError, match="blocked redirect"):
            http_client.get_ssrf_safe(initial_request, response_classifier=accept_http_response, follow_redirects=True)

        calls = http_client._execution.calls
        assert len(calls) == 2

        initial_call = next(call for call in calls if call["call_type"] == CallType.HTTP)
        redirect_call = next(call for call in calls if call["call_type"] == CallType.HTTP_REDIRECT)

        assert initial_call["status"] == CallStatus.ERROR
        assert initial_call["response_data"].to_dict()["status_code"] == 301
        assert initial_call["response_data"].to_dict()["headers"]["location"] == redirect_url

        assert redirect_call["status"] == CallStatus.ERROR
        assert redirect_call["request_data"].to_dict()["url"] == redirect_url
        assert redirect_call["request_data"].to_dict()["redirect_from"] == "http://example.com/start"
        assert redirect_call["error"].type == "SSRFBlockedError"
