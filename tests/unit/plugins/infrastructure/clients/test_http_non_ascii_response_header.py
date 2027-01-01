"""A decoded body must leave unrelated response header bytes intact."""

import gzip
from contextlib import closing
from unittest.mock import Mock, patch

import h11
import httpx
import pytest

import elspeth.plugins.infrastructure.clients.fingerprinting as fingerprinting
from elspeth.contracts import CallStatus
from elspeth.contracts.call_mode import ReplayCallEvidence
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.http_policy import HTTPAuditPolicy
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.core.security.web import SSRFBlockedError
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, HTTPPolicyError, HTTPResponseBodyRefused
from tests.fixtures.factories import make_context
from tests.unit.plugins.transforms.test_blob_fetch import _call, _safe_request_for
from tests.unit.plugins.transforms.test_web_scrape import _mock_getaddrinfo


@pytest.mark.parametrize("name", [b"x-t\xe9st", b"x-test"], ids=["non-ascii", "ascii"])
def test_h11_response_header_name(name: bytes) -> None:
    connection = h11.Connection(h11.CLIENT)
    connection.receive_data(b"HTTP/1.1 200 OK\r\n" + name + b": ok\r\n\r\n")
    if name.isascii():
        event = connection.next_event()
        assert isinstance(event, h11.Response)
        assert list(event.headers) == [(name, b"ok")]
    else:
        with pytest.raises(h11.RemoteProtocolError):
            connection.next_event()


def test_non_ascii_response_header_name_is_framework_bug() -> None:
    ctx = make_context()
    assert ctx.landscape is not None
    with closing(
        AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            execution=ctx.landscape,
            state_id=ctx.state_id,
            run_id=ctx.run_id,
            member_token=ctx.require_member_token(),
            work_item=ctx.require_work_item(),
            telemetry_emit=lambda _: None,
        )
    ) as client:
        with pytest.raises(FrameworkBugError) as error:
            client._filter_response_headers(httpx.Headers([("x-tést".encode(), b"private-value")]))
        assert "x-tést" not in str(error.value)
        assert "private-value" not in str(error.value)


@pytest.mark.parametrize("name", ["x-test", "x-tést"])
def test_archived_header_name(name: str) -> None:
    ctx = make_context()
    assert ctx.landscape is not None
    url = "https://example.com/start"
    transport = {"headers": [[name, "ok"]], "request_url": url, "body_b64": ""}
    evidence = ReplayCallEvidence("source", CallStatus.SUCCESS, {"status_code": 200, "transport": transport}, None, 0.0)
    with closing(
        AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            execution=ctx.landscape,
            state_id=ctx.state_id,
            run_id=ctx.run_id,
            member_token=ctx.require_member_token(),
            work_item=ctx.require_work_item(),
            telemetry_emit=lambda _: None,
        )
    ) as client:
        if name.isascii():
            restored = client._restore_replay_response(evidence, method="GET", expected_url=url, request_headers={})
            assert restored.headers[name] == "ok"
        else:
            with pytest.raises(AuditIntegrityError, match="unsafe transport headers"):
                client._restore_replay_response(evidence, method="GET", expected_url=url, request_headers={})


@pytest.mark.parametrize("cap", [None, 1024])
@pytest.mark.parametrize("ascii_value", [True, False])
@pytest.mark.parametrize("name", ["location", "content-location", "content-type", "content-encoding", "x-test"])
def test_client_header_policy(cap: int | None, ascii_value: bool, name: str) -> None:
    suffix = b"e" if ascii_value else b"\xe9"
    value = b"/p?a=" + suffix
    body = b"ok"
    if name == "content-type":
        value = b"text/plain; x=" + suffix + b"; charset=utf-16"
        body = "ok".encode("utf-16")
    elif name == "content-encoding":
        value = b" \tgzip\t " if ascii_value else b"gzip\xa0"
        body = gzip.compress(body)

    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=[(name.encode(), value)], stream=httpx.ByteStream(body))

    ctx = make_context()
    recorder = ctx.landscape
    assert isinstance(recorder, Mock)
    recorder.allocate_call_index.return_value = 0
    recorder.record_call.return_value = _call()
    with (
        patch.object(httpx.HTTPTransport, "handle_request", new=httpx.MockTransport(respond).handle_request),
        closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                execution=recorder,
                state_id=ctx.state_id,
                run_id=ctx.run_id,
                member_token=ctx.require_member_token(),
                work_item=ctx.require_work_item(),
                telemetry_emit=lambda _: None,
                max_response_body_bytes=cap,
            )
        ) as client,
    ):
        url = "https://example.com/start"
        refused = name == "content-encoding" and not ascii_value
        if refused:
            with pytest.raises(HTTPResponseBodyRefused, match=r"^coding\.invalid$"):
                client.get(url, response_classifier=lambda _: None)
        else:
            response = client.get(url, response_classifier=lambda _: None)
            if name == "content-type":
                control = httpx.Response(200, headers=[(b"content-type", value)], content=body)
                assert response.encoding == control.encoding == "utf-16"
                assert response.text == control.text == "ok"
            else:
                assert response.content == b"ok"
    recorder.record_call.assert_called_once()
    call = recorder.record_call.call_args.kwargs
    assert call["status"] is (CallStatus.ERROR if refused else CallStatus.SUCCESS)
    payload = call["response_data"]
    if not ascii_value:
        assert payload.headers[name] == fingerprinting.NOT_RETAINED_NON_ASCII_HEADER_VALUE
        assert payload.transport is None
        if name == "content-type":
            assert "_binary" in payload.body
    elif name != "content-encoding":
        assert payload.headers[name] == value.decode()


@pytest.mark.parametrize("value", [b"a\xa0b", b"a b"], ids=["non-ascii", "ascii"])
@pytest.mark.parametrize("method", ["get", "post", "get_ssrf_safe", "redirect", "power_automate"])
def test_capped_response_header(method: str, value: bytes) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if method == "redirect" and request.url.path == "/start":
            return httpx.Response(302, headers={"location": "https://example.com/end"})
        return httpx.Response(200, headers=[(b"x-test", value)], stream=httpx.ByteStream(b"ok"))

    ctx = make_context()
    recorder = ctx.landscape
    assert isinstance(recorder, Mock)
    recorder.allocate_call_index.side_effect = iter(range(2))
    recorder.record_call.return_value = _call()
    url = "https://example.com/start"
    policy = HTTPAuditPolicy.POWER_AUTOMATE_V1 if method == "power_automate" else HTTPAuditPolicy.GENERIC
    transport = httpx.MockTransport(respond)
    with (
        patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")),
        patch.object(httpx.HTTPTransport, "handle_request", new=transport.handle_request),
        patch("elspeth.plugins.infrastructure.clients.http.DeadlineHTTPTransport", return_value=transport),
        closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                execution=recorder,
                state_id=ctx.state_id,
                run_id=ctx.run_id,
                member_token=ctx.require_member_token(),
                work_item=ctx.require_work_item(),
                telemetry_emit=lambda _: None,
                max_response_body_bytes=1024,
                audit_policy=policy,
            )
        ) as client,
    ):
        if method == "post":
            response = client.post(url, response_classifier=lambda _: None)
        elif method == "get":
            response = client.get(url, response_classifier=lambda _: None)
        else:
            response, _, _ = client.get_ssrf_safe(
                _safe_request_for(url, resolved_ip="93.184.216.34"),
                follow_redirects=method == "redirect",
                response_classifier=lambda _: None,
            )

        assert response.status_code == 200 and response.content == b"ok"
        assert (b"x-test", value) in response.headers.raw
        calls = recorder.record_call.call_args_list
        assert [call.kwargs["status"] for call in calls] == [CallStatus.SUCCESS] * (2 if method == "redirect" else 1)
        payload = calls[-1].kwargs["response_data"]
        if value.isascii():
            assert payload.headers["x-test"] == value.decode("ascii")
        else:
            assert payload.headers["x-test"] == fingerprinting.NOT_RETAINED_NON_ASCII_HEADER_VALUE
            assert payload.transport is None


@pytest.mark.parametrize("suffix", [b"", b"\xa0"], ids=["ascii", "non-ascii"])
@pytest.mark.parametrize("policy", [HTTPAuditPolicy.GENERIC, HTTPAuditPolicy.POWER_AUTOMATE_V1])
@pytest.mark.parametrize("name", ["content-length", "content-encoding", "content-type"])
def test_parsed_response_headers(name: str, policy: HTTPAuditPolicy, suffix: bytes) -> None:
    compressed = gzip.compress(b"ok")
    value = {"content-length": str(len(compressed)).encode(), "content-encoding": b"identity", "content-type": b"application/json; name=x"}[
        name
    ]

    def respond(_: httpx.Request) -> httpx.Response:
        headers = [(name.encode(), value + suffix)]
        if name == "content-length":
            return httpx.Response(200, headers=[*headers, (b"content-encoding", b"gzip")], content=compressed)
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(b"{}"))

    ctx = make_context()
    recorder = ctx.landscape
    assert isinstance(recorder, Mock)
    recorder.allocate_call_index.return_value = 0
    recorder.record_call.return_value = _call()
    transport = httpx.MockTransport(respond)
    with (
        patch.object(httpx.HTTPTransport, "handle_request", new=transport.handle_request),
        patch("elspeth.plugins.infrastructure.clients.http.DeadlineHTTPTransport", return_value=transport),
        closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                execution=recorder,
                state_id=ctx.state_id,
                run_id=ctx.run_id,
                member_token=ctx.require_member_token(),
                work_item=ctx.require_work_item(),
                telemetry_emit=lambda _: None,
                max_response_body_bytes=1024,
                max_encoded_response_bytes=1024,
                audit_policy=policy,
            )
        ) as client,
    ):
        request = _safe_request_for("https://example.com/start", resolved_ip="93.184.216.34")
        if suffix and name != "content-type":
            with pytest.raises(HTTPPolicyError if policy is HTTPAuditPolicy.POWER_AUTOMATE_V1 else HTTPResponseBodyRefused):
                client.get_ssrf_safe(request, response_classifier=lambda _: None)
            assert recorder.record_call.call_args.kwargs["status"] is CallStatus.ERROR
        else:
            response, _, _ = client.get_ssrf_safe(request, response_classifier=lambda _: None)
            assert response.status_code == 200
            assert recorder.record_call.call_args.kwargs["status"] is CallStatus.SUCCESS
        payload = recorder.record_call.call_args.kwargs["response_data"]
        if suffix:
            assert payload.headers[name] == fingerprinting.NOT_RETAINED_NON_ASCII_HEADER_VALUE
        if name == "content-type":
            assert payload.body == ({"_binary": "e30="} if suffix else {})


@pytest.mark.parametrize("location", [b"/end", b"/end\xa0"])
def test_redirect_location(location: bytes) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers=[(b"location", location)])
        return httpx.Response(200, content=b"done")

    ctx = make_context()
    recorder = ctx.landscape
    assert isinstance(recorder, Mock)
    recorder.allocate_call_index.side_effect = iter(range(2))
    recorder.record_call.return_value = _call()
    with (
        patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")),
        patch.object(httpx.HTTPTransport, "handle_request", new=httpx.MockTransport(respond).handle_request),
        closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                execution=recorder,
                state_id=ctx.state_id,
                run_id=ctx.run_id,
                member_token=ctx.require_member_token(),
                work_item=ctx.require_work_item(),
                telemetry_emit=lambda _: None,
                max_response_body_bytes=1024,
            )
        ) as client,
    ):
        request = _safe_request_for("https://example.com/start", resolved_ip="93.184.216.34")
        if location.isascii():
            response, _, _ = client.get_ssrf_safe(request, follow_redirects=True, response_classifier=lambda _: None)
            assert response.content == b"done"
        else:
            with pytest.raises(SSRFBlockedError, match="Redirect Location is not ASCII"):
                client.get_ssrf_safe(request, follow_redirects=True, response_classifier=lambda _: None)
            recorder.record_call.assert_called_once()
            assert recorder.record_call.call_args.kwargs["status"] is CallStatus.ERROR
