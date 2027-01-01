"""The shipped HTTP/1.1 transport rejects non-ASCII field names before audit filtering.

Check the constructed pools too, since a cleartext listener cannot negotiate HTTP/2.
"""

import socket
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from ipaddress import ip_network
from typing import Any
from unittest.mock import Mock, patch

import httpx
import pytest

from elspeth.contracts import CallStatus
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.http_policy import HTTPAuditPolicy
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.core.security.web import validate_url_for_ssrf
from elspeth.plugins.infrastructure.clients.deadline import DeadlineBoundTransport, DeadlineHTTPTransport
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, HTTPPolicyError
from tests.fixtures.factories import make_context
from tests.unit.plugins.transforms.test_blob_fetch import _call


def _serve_once(listener: socket.socket, name: bytes) -> None:
    connection, _ = listener.accept()
    with connection:
        connection.settimeout(60)
        with connection.makefile("rb") as request:
            for line in request:
                if line == b"\r\n":
                    break
            else:
                raise AssertionError("Client closed before sending complete request headers")
        connection.sendall(b"HTTP/1.1 200 OK\r\n" + name + b": ok\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")


@pytest.fixture
def response_url(name: bytes, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(key, "127.0.0.1")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, ThreadPoolExecutor(max_workers=1) as worker:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(60)
        served = worker.submit(_serve_once, listener, name)
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}/"
        finally:
            served.result()


@pytest.mark.parametrize("name", [b"x-t\xc3\xa9st", b"x-test"], ids=["non-ascii-name", "ascii-name"])
@pytest.mark.parametrize("path", ["pooled", "pinned", "power_automate"])
def test_response_header_name_transport(name: bytes, response_url: str, path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    constructed: list[httpx.Client] = []
    initialize = httpx.Client.__init__

    def observe(instance: httpx.Client, **kwargs: Any) -> None:
        initialize(instance, **kwargs)
        constructed.append(instance)

    monkeypatch.setattr(httpx.Client, "__init__", observe)
    policy = HTTPAuditPolicy.POWER_AUTOMATE_V1 if path == "power_automate" else HTTPAuditPolicy.GENERIC

    def fetch(client: AuditedHTTPClient) -> httpx.Response:
        if path == "pooled":
            return client.get(response_url, response_classifier=lambda _: None)
        ranges = (ip_network("127.0.0.1/32"),)
        request = validate_url_for_ssrf(response_url, allowed_ranges=ranges)
        response, _, _ = client.get_ssrf_safe(request, allowed_ranges=ranges, response_classifier=lambda _: None)
        return response

    ctx = make_context()
    recorder = ctx.landscape
    assert isinstance(recorder, Mock)
    recorder.allocate_call_index.return_value = 0
    recorder.record_call.return_value = _call()
    with (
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
        patch.object(client, "_filter_response_headers", wraps=client._filter_response_headers) as filter_headers,
    ):
        if name.isascii():
            response = fetch(client)
            assert response.status_code == 200 and response.content == b"ok"
            filter_headers.assert_called()
            recorder.record_call.assert_called_once()
            recorded = recorder.record_call.call_args.kwargs
            assert recorded["status"] is CallStatus.SUCCESS
            assert recorded["response_data"].headers["x-test"] == "ok"
        else:
            expected = HTTPPolicyError if path == "power_automate" else httpx.RemoteProtocolError
            with pytest.raises(expected) as exc:
                fetch(client)
            if isinstance(exc.value, HTTPPolicyError):
                assert exc.value.code == "transport_failed"
            filter_headers.assert_not_called()
            recorder.record_call.assert_called_once()
            recorded = recorder.record_call.call_args.kwargs
            assert recorded["status"] is CallStatus.ERROR
            assert recorded["error"].type == expected.__name__
            assert recorded["response_data"] is None

    expected = {
        "pooled": [DeadlineBoundTransport],
        "pinned": [DeadlineBoundTransport, DeadlineBoundTransport],
        "power_automate": [DeadlineBoundTransport, DeadlineHTTPTransport],
    }
    for instance, kind in zip(constructed, expected[path], strict=True):
        _assert_http1(instance, kind)


def _assert_http1(instance: httpx.Client, kind: type[httpx.BaseTransport]) -> None:
    assert type(instance._transport) is kind
    for transport in (instance._transport, *instance._mounts.values()):
        if transport is None:
            continue
        assert type(transport) is kind
        assert transport._pool._http1 is True
        assert transport._pool._http2 is False


def test_pinned_and_redirect_transports(monkeypatch: pytest.MonkeyPatch) -> None:
    constructed: list[httpx.Client] = []
    initialize = httpx.Client.__init__

    def observe(instance: httpx.Client, **kwargs: Any) -> None:
        initialize(instance, **kwargs)
        constructed.append(instance)

    def respond(instance: httpx.Client, request: httpx.Request) -> httpx.Response:
        assert instance is constructed[-1]
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "/end"}, request=request)
        assert request.url.path == "/end"
        return httpx.Response(200, content=b"ok", request=request)

    monkeypatch.setattr(httpx.Client, "__init__", observe)
    monkeypatch.setattr(httpx.Client, "_send_single_request", respond)
    monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", lambda _: ["93.184.216.34"])
    monkeypatch.setattr(
        "elspeth.plugins.infrastructure.clients.deadline.get_environment_proxies", lambda: {"https://": "http://proxy.example:8080"}
    )
    ctx = make_context()
    recorder = ctx.landscape
    assert isinstance(recorder, Mock)
    recorder.allocate_call_index.side_effect = [0, 1]
    recorder.record_call.return_value = _call()
    with closing(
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
    ) as client:
        request = validate_url_for_ssrf("https://93.184.216.34/start")
        response, _, _ = client.get_ssrf_safe(request, follow_redirects=True, response_classifier=lambda _: None)
        assert response.content == b"ok"
    pooled, pinned, hop = constructed
    for instance in (pooled, pinned, hop):
        _assert_http1(instance, DeadlineBoundTransport)
        assert [type(mount) for mount in instance._mounts.values() if mount is not None] == [DeadlineBoundTransport]
