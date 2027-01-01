"""A response can have the same header field more than once; each one is an address of its own."""

import gzip
from collections.abc import Iterator
from contextlib import closing, contextmanager
from typing import Any
from unittest.mock import Mock, patch

import httpx
import pytest

from elspeth.contracts.call_data import HTTPCallError, HTTPCallRequest, HTTPCallResponse
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.http_policy import HTTPAuditPolicy
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core.security.web import SSRFBlockedError
from elspeth.plugins.infrastructure.clients.fingerprinting import audited_response_headers
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, HTTPResponseBodyRefused, _http_error_evidence
from tests.fixtures.factories import make_context
from tests.unit.plugins.transforms.test_blob_fetch import _call, _safe_request_for
from tests.unit.plugins.transforms.test_web_scrape import _mock_getaddrinfo

_CANARY = "canary-value"
_PLAIN = "https://b.example/x"
_USER = f"https://u:{_CANARY}@c.example/"
_TOKEN = f"https://c.example/?token={_CANARY}"
_HIDDEN = [
    (_PLAIN, _USER),
    (_PLAIN + "#part", _USER),
    (_PLAIN + "#part", _TOKEN),
    (_PLAIN, _TOKEN),
    (_USER, _PLAIN),
    (_PLAIN, _PLAIN, _USER),
    (_USER,),
]
_NAMES = ["location", "content-location", "operation-location", "azure-asyncoperation"]
_SURFACES = ["get", "post", "pinned", "hop", "gzip", "refused", "power_automate"]
# What the client gives to record_call that has a written form of its own.
_RECORDED = (HTTPCallRequest, HTTPCallResponse, HTTPCallError, TokenUsage)


class _Seen:
    def __init__(self, requested: list[str]) -> None:
        self.recorder: Any = None
        self.requested = requested
        self.telemetry: list[Any] = []

    def responses(self) -> list[Any]:
        return [call.kwargs["response_data"] for call in self.recorder.record_call.call_args_list]

    def texts(self) -> tuple[str, str]:
        """All that the audit received, and all that telemetry received."""
        calls = [
            {name: value.to_dict() if isinstance(value, _RECORDED) else value for name, value in call.kwargs.items()}
            for call in self.recorder.record_call.call_args_list
        ]
        events = [
            (event, *(None if part is None else part.to_dict() for part in (event.request_payload, event.response_payload)))
            for event in self.telemetry
        ]
        return repr(calls), repr(events)

    def everything(self) -> str:
        return "\n".join(self.texts())


@contextmanager
def _client(surface: str, fields: list[tuple[bytes, bytes]]) -> Iterator[tuple[AuditedHTTPClient, _Seen]]:
    requested: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if surface in ("twice", "twice-hop", "once"):
            requested.append(str(request.url))
            if surface == "once" and len(requested) == 2:
                return httpx.Response(200, stream=httpx.ByteStream(b"ok"))
            if surface == "twice-hop" and len(requested) == 1:
                return httpx.Response(302, headers={"location": "https://example.com/hop"})
            return httpx.Response(302 if len(requested) < 3 else 200, headers=fields, stream=httpx.ByteStream(b""))
        if surface == "hop":
            if request.url.path == "/start":
                return httpx.Response(302, headers={"location": "https://example.com/hop"})
            if request.url.path == "/hop":
                return httpx.Response(200, headers=fields, stream=httpx.ByteStream(b"ok"))
        if surface == "gzip":
            return httpx.Response(200, headers=[*fields, (b"content-encoding", b"gzip")], stream=httpx.ByteStream(gzip.compress(b"ok")))
        return httpx.Response(200, headers=fields, stream=httpx.ByteStream(b"ok" if surface != "refused" else b"x" * 2000))

    ctx = make_context()
    seen = _Seen(requested)
    seen.recorder = ctx.landscape
    assert isinstance(seen.recorder, Mock)
    seen.recorder.allocate_call_index.side_effect = iter(range(9))
    seen.recorder.record_call.return_value = _call()
    transport = httpx.MockTransport(respond)
    with (
        patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")),
        patch.object(httpx.HTTPTransport, "handle_request", new=transport.handle_request),
        patch("elspeth.plugins.infrastructure.clients.http.DeadlineHTTPTransport", return_value=transport),
        closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                execution=seen.recorder,
                state_id=ctx.state_id,
                run_id=ctx.run_id,
                member_token=ctx.require_member_token(),
                work_item=ctx.require_work_item(),
                telemetry_emit=seen.telemetry.append,
                max_response_body_bytes=1024,
                audit_policy=HTTPAuditPolicy.POWER_AUTOMATE_V1 if surface == "power_automate" else HTTPAuditPolicy.GENERIC,
            )
        ) as client,
    ):
        yield client, seen


def _fetch(surface: str, name: str, values: tuple[str, ...]) -> _Seen:
    url = "https://example.com/start"
    with _client(surface, [(name.encode(), value.encode()) for value in values]) as (client, seen):
        try:
            if surface in ("get", "gzip", "refused"):
                client.get(url, response_classifier=lambda _: None)
            elif surface == "post":
                client.post(url, response_classifier=lambda _: None)
            else:
                client.get_ssrf_safe(
                    _safe_request_for(url, resolved_ip="93.184.216.34"),
                    follow_redirects=surface == "hop",
                    response_classifier=lambda _: None,
                )
        except HTTPResponseBodyRefused:
            assert surface == "refused"
    assert seen.telemetry
    return seen


@pytest.mark.parametrize("values", _HIDDEN)
@pytest.mark.parametrize("name", _NAMES)
@pytest.mark.parametrize("surface", _SURFACES)
def test_each_field_is_judged_by_itself(surface: str, name: str, values: tuple[str, ...]) -> None:
    seen = _fetch(surface, name, values)
    assert _CANARY not in seen.everything()
    recorded = seen.responses()[-1]
    assert len(recorded.headers[name].split(", ")) == len(values)
    assert recorded.transport is None


@pytest.mark.parametrize(
    ("values", "kept"),
    [
        ((_PLAIN, "/other"), (_PLAIN, "/other")),
        ((_PLAIN + "#part", "/other#part"), (_PLAIN, "/other")),
        (("/a,b", "/c, d"), ("/a,b", "/c, d")),
        (("/a, b?x=1,2",), ("/a, b?x=1,2",)),
    ],
)
@pytest.mark.parametrize("name", _NAMES)
@pytest.mark.parametrize("surface", ["get", "post", "pinned", "hop", "gzip", "power_automate"])
def test_fields_with_nothing_hidden_are_kept_apart(surface: str, name: str, values: tuple[str, ...], kept: tuple[str, ...]) -> None:
    seen = _fetch(surface, name, values)
    recorded = seen.responses()[-1]
    assert recorded.headers[name] == ", ".join(kept)
    # The search for a hidden value reads the request and the response, in both texts.
    for text in seen.texts():
        assert ", ".join(kept) in text and "'method': " in text and "'status_code': " in text
    assert [value for field, value in recorded.transport.headers if field == name] == list(kept)


@pytest.mark.parametrize(
    "values",
    [
        ("</a>; rel=next", f"<{_USER}>; rel=prev"),
        ("</a>; rel=next", f"<{_TOKEN}>; rel=prev"),
        ('</a>; rel="next', f'<{_USER}>; rel=prev"'),
    ],
)
def test_each_link_field_is_judged_by_itself(values: tuple[str, ...]) -> None:
    seen = _fetch("get", "link", values)
    assert _CANARY not in seen.everything()
    assert seen.responses()[-1].transport is None


@pytest.mark.parametrize(
    "values",
    [
        *[values for values in _HIDDEN if len(values) > 1],
        (_PLAIN, _PLAIN),
        (f"/last {_USER}",),
        (f"/last, {_USER}",),
        (f"/last?a=1, {_TOKEN}",),
        (f"/last   and {_PLAIN}",),
        (f"/last https://u:{_CANARY}@[c/",),
    ],
)
@pytest.mark.parametrize("surface", ["twice", "twice-hop"])
def test_redirect_with_more_than_one_target_is_not_followed(surface: str, values: tuple[str, ...]) -> None:
    fields = [(b"location", value.encode()) for value in values]
    with _client(surface, fields) as (client, seen), pytest.raises(SSRFBlockedError) as error:
        client.get_ssrf_safe(
            _safe_request_for("https://example.com/start", resolved_ip="93.184.216.34"),
            follow_redirects=True,
            response_classifier=lambda _: None,
        )
    assert (error.value.kind, str(error.value)) == ("malformed_url", "Redirect names more than one target")
    assert len(seen.requested) == (1 if surface == "twice" else 2)
    assert _CANARY not in seen.everything() and "b.example" not in seen.everything()
    assert "Redirect names more than one target" in seen.texts()[0]


@pytest.mark.parametrize(
    ("location", "requested"),
    [
        ("/login?next=https://b.example/", "/login?next=https://b.example/"),
        ("/a,b", "/a,b"),
        ("/a,https://b.example/", "/a,https://b.example/"),
        ("https://example.com/a b", "/a%20b"),
        ("/a, b?x=1,2 3", "/a,%20b?x=1,2%203"),
        ("/a b:c", "/a%20b:c"),
        ("/a //b", "/a%20//b"),
    ],
)
def test_redirect_with_one_target_is_followed(location: str, requested: str) -> None:
    with _client("once", [(b"location", location.encode())]) as (client, seen):
        client.get_ssrf_safe(
            _safe_request_for("https://example.com/start", resolved_ip="93.184.216.34"),
            follow_redirects=True,
            response_classifier=lambda _: None,
        )
    assert [httpx.URL(url).raw_path.decode() for url in seen.requested] == ["/start", requested]


@pytest.mark.parametrize("name", ["operation-location", "azure-asyncoperation"])
@pytest.mark.parametrize(
    ("value", "exact"),
    [
        ("https://svc.example/op/1?api-version=2024-11-30", True),
        ("https://svc.example/op/a\tb?x=1", True),
        ("https://svc.example/op/1?a=b\x01", True),
        (f"https://svc.example/op/a\tb?to\tken={_CANARY}", False),
        (f"https://svc.example/op/1?token={_CANARY}&a=\x01", False),
        (f"https://u:{_CANARY}@svc.example/op/a\tb", False),
        (f"https://u:{_CANARY}@[svc.example/op", False),
    ],
)
def test_an_operation_address_is_kept_unless_a_part_is_hidden(name: str, value: str, exact: bool) -> None:
    found = audited_response_headers([(name, value)])
    assert found.exact is exact
    assert found.fields == ((name, value),) if exact else _CANARY not in repr(found.fields)


@pytest.mark.parametrize("name", ["operation-location", "azure-asyncoperation", "location", "content-location"])
@pytest.mark.parametrize("char", ["\x01", "\x7f", "\t", "\xad"])
@pytest.mark.parametrize(
    "form",
    [
        "https://svc.example/op/1{}#token=%s",
        "https://svc.example/op/1?a=b#{}token=%s",
        "https://svc.example/op/1?my{}key=%s",
        "https://svc.example/op/1?api_k{}ey=%s",
        "https://svc.example/op/1?%%6b%%{}65y=%s",
        "https://svc.example/op/1?a=b{}&api_key=%s",
        "https://svc.example/op/1?a=b&{}api_key=%s",
        "https://svc.example/op/1?api_key{}=%s",
        "https://svc.example/op/1?api_key={}%s",
        "https://svc.example/op/1?my{}key=x&api_k{}ey=%s",
        "https://svc.example/op/1?a=b;my{}key=%s",
        "https://svc.example/op/1?my\tkey=%s&my{}k\tey=x",
        "https://svc.example/op/1?a=b;my\tkey=%s;my{}k\tey=x",
        "https{}://u:%s@svc.example/op/1",
        "https:/{}/u:%s@svc.example/op/1?my{}key=x",
        "https://{}u:%s@svc.example/op/1",
        "https://u{}:%s@svc.example/op/1",
        "https://u:%s{}@svc.example/op/1",
        "https://u:%s@{}svc.example/op/1",
    ],
)
def test_an_address_is_judged_with_and_without_its_unprintable_characters(form: str, char: str, name: str) -> None:
    value = (form % _CANARY).replace("{}", char)
    assert _CANARY not in repr(audited_response_headers([(name, value)]))


@pytest.mark.parametrize("name", ["operation-location", "azure-asyncoperation", "location", "content-location"])
@pytest.mark.parametrize(
    "value",
    [
        "/last, https://u:%s@other.example/",
        "/last https://u:%s@other.example/",
        "/last,\thttps://u:%s@other.example/",
        "https://svc.example/op/1?a=1, https://other.example/?token=%s",
        "https://svc.example/op/1 https://other.example/?token=%s",
        "/last, ht\x01tps://u:%s@other.example/",
        "/last, https:\x1f//u:%s@other.example/",
        "/last\x1fhttps://u:%s@other.example/",
        "/last, https://u:%s@[other.example/",
    ],
)
def test_a_field_with_two_addresses_is_not_kept(name: str, value: str) -> None:
    found = audited_response_headers([(name, value % _CANARY)])
    assert not found.exact
    assert found.fields == ((name, "<redacted-http-url>"),)


@pytest.mark.parametrize("name", ["operation-location", "azure-asyncoperation"])
def test_an_unusable_operation_address_loses_only_its_fragment(name: str) -> None:
    found = audited_response_headers([(name, "https://svc.example/op/a\tb?x=1\x01#part")])
    assert found.exact
    assert found.fields == ((name, "https://svc.example/op/a\tb?x=1\x01"),)


def test_links_are_judged_as_one_list_too() -> None:
    values = tuple(f"</{name * 3000}>; rel=next" for name in "ab")
    assert all(audited_response_headers([("link", value)]).exact for value in values)
    assert _fetch("get", "link", values).responses()[-1].transport is None


def test_response_keeps_the_parse_of_the_whole_link_list() -> None:
    response = httpx.Response(200, headers=[("link", "</a>; rel=next"), ("link", "</b>; rel=prev")])
    assert audited_response_headers(response.headers.multi_items(), response=response).exact
    assert response.extensions["elspeth_link_assessment"].raw == response.headers["link"]


def test_received_and_observed_headers_are_both_judged() -> None:
    with _client("get", []) as (client, _seen):
        for received, observed, kept in ((_PLAIN, _PLAIN, True), (_PLAIN, _USER, False), (_USER, _PLAIN, False)):
            response = httpx.Response(200, headers={"location": observed}, request=httpx.Request("GET", "https://example.com/"))
            response.extensions["elspeth_received_headers"] = httpx.Headers({"location": received})
            assert (client._build_replay_transport(response) is not None) is kept


@pytest.mark.parametrize("values", [("/a", "/b"), ("/a https://b.example/",)], ids=["two-fields", "one-field"])
@pytest.mark.parametrize("pinned", [False, True], ids=["client", "pinned-address"])
def test_two_targets_are_no_error_if_none_is_followed(pinned: bool, values: tuple[str, ...]) -> None:
    url = "https://example.com/start"
    with _client("twice", [(b"location", value.encode()) for value in values]) as (client, seen):
        if pinned:
            safe = _safe_request_for(url, resolved_ip="93.184.216.34")
            response, _final_url, _recorded = client.get_ssrf_safe(safe, follow_redirects=False, response_classifier=lambda _: None)
        else:
            response = client.get(url, response_classifier=lambda _: None)
    assert (response.status_code, len(seen.requested)) == (302, 1)
    if len(values) == 2:
        assert seen.responses()[-1].headers["location"] == "/a, /b"


def test_evidence_of_a_hop_has_the_recorded_address() -> None:
    evidence = _http_error_evidence(httpx.ConnectError(f"cannot reach {_USER}"))
    assert evidence.message == "cannot reach https://c.example/"
