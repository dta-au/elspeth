"""A decoded body must leave unrelated response header bytes intact."""

from contextlib import closing
from inspect import signature
from typing import Any
from unittest.mock import Mock, patch

import h11
import httpx
import pytest

import elspeth.plugins.infrastructure.clients.fingerprinting as fingerprinting
from elspeth.contracts import CallStatus
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.http_policy import HTTPAuditPolicy
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient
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
            execution=ctx.landscape,
            state_id=ctx.state_id,
            run_id=ctx.run_id,
            member_token=ctx.require_member_token(),
            work_item=ctx.require_work_item(),
            telemetry_emit=lambda _: None,
        )
    ) as client:
        with pytest.raises(FrameworkBugError) as error:
            client._filter_response_headers({"x-tést": "private-value"})
        assert "x-tést" not in str(error.value)
        assert "private-value" not in str(error.value)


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
        patch(
            "elspeth.plugins.infrastructure.clients.http.deadline_bound_client",
            side_effect=lambda **kwargs: httpx.Client(transport=transport, **kwargs),
        ),
        patch("elspeth.plugins.infrastructure.clients.http.DeadlineHTTPTransport", return_value=transport),
        closing(
            AuditedHTTPClient(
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
        # The pre-classifier regression baseline has no such keyword.
        options: dict[str, Any] = {}
        if "response_classifier" in signature(client.get).parameters:
            options["response_classifier"] = lambda _: None
        try:
            if method == "post":
                response = client.post(url, **options)
            elif method == "get":
                response = client.get(url, **options)
            else:
                response, _, _ = client.get_ssrf_safe(
                    _safe_request_for(url, resolved_ip="93.184.216.34"), follow_redirects=method == "redirect", **options
                )
        except Exception as exc:
            raise AssertionError(f"escaped: {type(exc).__name__}") from None

        assert response.status_code == 200 and response.content == b"ok"
        assert (b"x-test", value) in response.headers.raw
        calls = recorder.record_call.call_args_list
        assert [call.kwargs["status"] for call in calls] == [CallStatus.SUCCESS] * (2 if method == "redirect" else 1)
        payload = calls[-1].kwargs["response_data"]
        if value.isascii():
            assert payload.headers["x-test"] == value.decode("ascii")
        else:
            # Keep the pre-marker regression baseline collectable.
            assert "NOT_RETAINED_NON_ASCII_HEADER_VALUE" in vars(fingerprinting)
            assert payload.headers["x-test"] == fingerprinting.NOT_RETAINED_NON_ASCII_HEADER_VALUE
            assert payload.transport is None
