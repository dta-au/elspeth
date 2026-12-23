"""An address which HTTPX cannot use is a fault of the answer or of the row, with a type that callers expect."""

from __future__ import annotations

import socket
from functools import partial
from typing import Any

import httpx
import pytest

from elspeth.core.security.web import SSRFBlockedError, validate_url_for_ssrf
from elspeth.plugins.infrastructure.clients.deadline import (
    InvalidRedirectURL,
    deadline_bound_async_client,
    deadline_bound_client,
)
from elspeth.plugins.infrastructure.clients.http import _admit_raw_redirect_location, _refuse_invalid_redirect

_URL = "https://found.example/dir/page"
_INCOMPLETE = ["mailto:x", "https:x", "a:b/c", "https://xn--a/x"]
_MAX = 65_536


def _answer(location: str) -> httpx.MockTransport:
    return httpx.MockTransport(lambda _request: httpx.Response(302, headers={"location": location}))


@pytest.mark.parametrize("location", _INCOMPLETE)
@pytest.mark.parametrize("follow", [True, False])
def test_incomplete_redirect_is_a_protocol_error(location: str, follow: bool) -> None:
    with (
        deadline_bound_client(timeout=5, transport=_answer(location), follow_redirects=follow) as client,
        pytest.raises(httpx.RemoteProtocolError) as refused,
    ):
        client.get(_URL)
    assert type(refused.value) is InvalidRedirectURL
    assert str(refused.value.request.url) == _URL
    assert location not in str(refused.value)


@pytest.mark.asyncio
async def test_incomplete_redirect_is_a_protocol_error_of_the_async_client() -> None:
    async with deadline_bound_async_client(timeout=5, transport=_answer("mailto:x")) as client:
        with pytest.raises(InvalidRedirectURL):
            await client.get(_URL)


@pytest.mark.parametrize("location", ["/x", "https:/x", "https:///x", "//other.example/x", "?q", ""])
def test_usable_redirect_is_returned(location: str) -> None:
    with deadline_bound_client(timeout=5, transport=_answer(location)) as client:
        assert client.get(_URL).status_code == 302


def test_our_own_invalid_address_stays_an_error_of_our_code() -> None:
    with deadline_bound_client(timeout=5, transport=_answer("/x")) as client, pytest.raises(httpx.InvalidURL):
        client.get("https://found.example/" + "a" * _MAX)
    for error in (httpx.InvalidURL("ours"), UnicodeError("ours"), httpx.RemoteProtocolError("connection")):
        with pytest.raises(type(error)) as raised, _refuse_invalid_redirect():
            raise error
        assert raised.value is error


def _admit(location: str, *, logical_url: str = _URL, manual_follow: bool = True) -> None:
    hook = partial(_admit_raw_redirect_location, manual_follow=manual_follow, logical_url=logical_url)
    hook(httpx.Response(302, headers={"location": location}))


@pytest.mark.parametrize(
    ("logical_url", "location"),
    [
        # The host name is longer than the IP address against which HTTPX resolves the same header.
        ("https://" + "a" * 60 + ".example/", "/" + "a" * (_MAX - 40)),
        ("https://xn--a/", "/x"),
    ],
    ids=["length", "idna"],
)
def test_followed_redirect_is_resolved_against_the_host_name(logical_url: str, location: str) -> None:
    with pytest.raises(SSRFBlockedError) as refused:
        _admit(location, logical_url=logical_url)
    assert refused.value.kind == "malformed_url"
    _admit(location, logical_url=logical_url, manual_follow=False)
    _admit("/x")


def _found(*_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.27.120", 0))]


@pytest.mark.parametrize(
    "url",
    [
        "https://a.example/" + "a" * _MAX,
        # Only the address with the IP address and the port is too long.
        "https://a.example/" + "a" * (_MAX - len("https://a.example/")),
        "http://010.0.0.1/",
        "https://a.example/\ud800",
    ],
    ids=["length", "length-with-ip", "octal", "surrogate"],
)
def test_address_which_httpx_cannot_represent_is_refused(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _found)
    with pytest.raises(SSRFBlockedError) as refused:
        validate_url_for_ssrf(url)
    assert refused.value.kind == "malformed_url"
    assert len(str(refused.value)) < 200


def test_address_of_the_greatest_length_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _found)
    url = "https://a.example/" + "a" * (_MAX - len("https://104.18.27.120:443/"))
    assert validate_url_for_ssrf(url).original_url == url
