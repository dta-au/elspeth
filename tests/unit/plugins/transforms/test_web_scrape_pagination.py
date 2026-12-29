"""Pagination keeps untrusted links bounded and uses audited SSRF-safe GETs."""

import ast
import inspect
import json
import socket
import textwrap
import time
from contextlib import closing
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from typing import Any
from unittest.mock import Mock, patch
from xml.etree import ElementTree

import httpx
import pytest
import respx
from hypothesis import example, given
from hypothesis import strategies as st

from elspeth.contracts import CallStatus, CallType, NodeType, TransformResult
from elspeth.contracts.audit import Call
from elspeth.contracts.audited_url import MAX_AUDIT_QUERY_CHARS, MAX_AUDIT_QUERY_FIELDS, fingerprint_url
from elspeth.contracts.enums import CallEffect, RunMode
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.http_policy import HTTPAuditPolicy
from elspeth.contracts.malformed_response import MalformedResponseReason, ResponseRefusedReason
from elspeth.contracts.payload_store import PayloadStore
from elspeth.contracts.plugin_context import PluginContext
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.plugins.infrastructure.clients import fingerprinting
from elspeth.plugins.infrastructure.clients.http import LOGICAL_URL_EXTENSION
from elspeth.plugins.infrastructure.clients.link_header import LINK_PARSE_CAP, LinkGrammarError, LinkParseLimit, parse_link_header
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.transforms import web_scrape_pagination
from elspeth.plugins.transforms.web_scrape import WebScrapeTransform, _ExtractedPage
from elspeth.plugins.transforms.web_scrape_errors import NetworkError, RateLimitError
from elspeth.plugins.transforms.web_scrape_pagination import (
    Follow,
    NoNext,
    PaginationConfig,
    Stop,
    discover_next_url,
)
from elspeth.plugins.transforms.web_scrape_response import AdmittedResponseContent
from elspeth.testing import make_pipeline_row
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import make_context, make_token_info
from tests.fixtures.landscape import (
    RecorderSetup,
    claim_test_work_item,
    leader_coordination_token,
    make_recorder_with_run,
    register_test_node,
)
from tests.fixtures.mock_audit import mock_item_audit_authority

_IP = "104.18.27.120"


class _Recorder:
    def __init__(self) -> None:
        self.count = 0
        self.recorded: list[dict[str, Any]] = []

    def allocate_call_index(self, *_args: Any, **_kwargs: Any) -> int:
        return self.count

    begin_call = begin_recording

    def record_call(self, *_args: Any, **_kwargs: Any) -> Call:
        self.count += 1
        self.recorded.append(_kwargs)
        return Call(
            effect_class=CallEffect.READS,
            settled_at=datetime.now(UTC),
            call_id=f"call-{self.count}",
            call_index=self.count - 1,
            call_type=CallType.HTTP,
            status=CallStatus.SUCCESS,
            request_hash=f"request-{self.count}",
            created_at=datetime.now(UTC),
            state_id="state-123",
            request_ref=f"request-ref-{self.count}",
            response_hash=f"response-{self.count}",
            response_ref=f"response-ref-{self.count}",
            latency_ms=1.0,
        )


class _PayloadStore:
    def store(self, _payload: bytes) -> str:
        return "processed-ref"


class _LimiterRegistry:
    def get_limiter(self, _name: str) -> None:
        return None


@pytest.fixture
def context() -> PluginContext:
    return PluginContext(
        run_id="run-123",
        **mock_item_audit_authority("run-123"),
        config={},
        landscape=_Recorder(),
        payload_store=_PayloadStore(),
        rate_limit_registry=_LimiterRegistry(),
        state_id="state-123",
    )


def _dns(host: str, _port: int, *_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
    assert host == "example.com"
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_IP, 0))]


def _assert_successful_calls(context: PluginContext, count: int) -> None:
    recorder: object = context.landscape
    assert isinstance(recorder, _Recorder)
    assert len(recorder.recorded) == count
    assert all(call["status"] is CallStatus.SUCCESS and call["error"] is None for call in recorder.recorded)


def _transform(
    mode: str, *, max_pages: int = 5, max_total_body_bytes: int = 10000, max_elapsed_seconds: float = 120.0, page_format: str = "text"
) -> WebScrapeTransform:
    pagination: dict[str, object] = {
        "mode": mode,
        "max_pages": max_pages,
        "max_total_body_bytes": max_total_body_bytes,
        "max_elapsed_seconds": max_elapsed_seconds,
    }
    if mode == "next_link_css":
        pagination["next_link_selector"] = "a.next"
    return WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "format": page_format,
            "pagination": pagination,
            "http": {
                "abuse_contact": "test@example.com",
                "scraping_reason": "Pagination unit test",
                "allowed_origins": ["https://example.com"],
            },
        }
    )


@pytest.mark.parametrize("mode", ["next_link_css", "link_header"])
@respx.mock
def test_two_pages_are_audited_and_aggregated(context: PluginContext, mode: str) -> None:
    first_headers = {"content-type": "text/html"}
    first_body = '<p>first</p><a class="next" href="/page-2">Next</a>'
    if mode == "link_header":
        first_headers["link"] = '</page-2>; rel="next"'
    route1 = respx.get(f"https://{_IP}:443/page-1").mock(return_value=httpx.Response(200, headers=first_headers, text=first_body))
    route2 = respx.get(f"https://{_IP}:443/page-2").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html"}, text="<p>second</p>")
    )
    transform = _transform(mode)
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)

    assert result.status == "success"
    assert route1.called and route2.called
    _assert_successful_calls(context, 2)
    assert result.row["content"] == "first Next second"
    assert result.row["fetch_url_final"] == "https://example.com/page-2"
    pages = result.success_reason["metadata"]["pagination_pages"]
    assert [page["number"] for page in pages] == [1, 2]
    assert [page["stop"] for page in pages] == ["followed", "no_next"]
    assert pages[0]["link_evidence"] == ([{"value": first_headers["link"]}] if mode == "link_header" else [])
    assert set(pages[0]) == {
        "number",
        "request_url",
        "final_url",
        "request_ref",
        "response_ref",
        "body_bytes",
        "next_source",
        "selected_next_url",
        "stop",
        "link_evidence",
    }
    assert [page["request_ref"] for page in pages] == ["request-ref-1", "request-ref-2"]
    assert result.success_reason["metadata"]["pagination_stop_reason"] == "no_next_link"


@respx.mock
def test_one_page_still_obeys_elapsed_limit(context: PluginContext) -> None:
    def slow_response(_request: httpx.Request) -> httpx.Response:
        time.sleep(0.02)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<p>only page</p>")

    respx.get(f"https://{_IP}:443/page-1").mock(side_effect=slow_response)
    transform = _transform("next_link_css", max_elapsed_seconds=0.001)
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)

    assert result.status == "error"
    assert result.reason["reason"] == "pagination_limit_exceeded"
    [page] = result.reason["response"]["pagination_pages"]
    assert page["stop"] == "no_next"
    _assert_successful_calls(context, 1)


@respx.mock
def test_records_and_structured_provenance_expand_together_across_pages(context: PluginContext) -> None:
    respx.get(f"https://{_IP}:443/page-1").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text='<main><li>Agency One</li><a class="next" href="/page-2">Next</a></main>',
        )
    )
    respx.get(f"https://{_IP}:443/page-2").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html"}, text="<main><li>Agency Two</li></main>")
    )
    transform = WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "format": "text",
            "records": {
                "field": "candidates",
                "provenance_field": "candidate_sources",
                "selector": "main li",
                "columns": [{"field": "name", "required": True}],
            },
            "pagination": {"mode": "next_link_css", "next_link_selector": "a.next"},
            "http": {
                "abuse_contact": "test@example.com",
                "scraping_reason": "Pagination provenance test",
                "allowed_origins": ["https://example.com"],
            },
        }
    )
    transform.on_start(context)
    pages: list[_ExtractedPage] = []
    admit = transform._admit_content

    def capture(response: httpx.Response) -> _ExtractedPage:
        page = admit(response)
        pages.append(page)
        return page

    with patch("socket.getaddrinfo", _dns), patch.object(transform, "_admit_content", capture):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "success"
    assert len(pages) == 2 and pages[0].provenance is not None and len(pages[0].provenance) == 1
    with pytest.raises(FrozenInstanceError):
        delattr(pages[0], "outcome")
    assert [entry["name"] for entry in result.row["candidates"]] == ["Agency One", "Agency Two"]
    assert [entry["name"]["source_url"] for entry in result.row["candidate_sources"]] == [
        "https://example.com/page-1",
        "https://example.com/page-2",
    ]


@pytest.mark.parametrize(
    ("initial", "next_href"),
    [
        ("/page-1", "/page-1"),
        ("/page-1#top", "/page-1"),
        ("/page-1", "https://EXAMPLE.COM:443/page-1"),
    ],
)
@respx.mock
def test_cycle_stops_without_refetch(context: PluginContext, initial: str, next_href: str) -> None:
    route = respx.get(f"https://{_IP}:443/page-1").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html", "link": f'<{next_href}>; rel="next"'}, text="first")
    )
    transform = _transform("link_header")
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com" + initial}), context)
    assert result.status == "success"
    assert route.call_count == 1
    assert result.row["content"] == "first"
    assert result.success_reason["metadata"]["pagination_stop_reason"] == "cycle"


@pytest.mark.parametrize(("first", "second"), [("?q=a+b", "?q=a%20b"), ("", "?")])
@respx.mock
def test_distinct_queries_do_not_cycle(context: PluginContext, first: str, second: str) -> None:
    headers = {"content-type": "text/html"}
    route = respx.get().mock(
        side_effect=[
            httpx.Response(200, headers=headers, text=f'<a class="next" href="/same{second}">go</a>'),
            httpx.Response(200, headers=headers, text="done"),
        ]
    )
    with closing(_transform("next_link_css")) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/same" + first}), context)
    assert result.status == "success"
    assert [entry.request.url.raw_path for entry in route.calls] == [b"/same" + query.encode() for query in (first, second)]
    _assert_successful_calls(context, 2)


@pytest.mark.parametrize("page", [1, 2])
@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("/café", "/caf%C3%A9"),
        ("/caf%C3%A9", "/caf%C3%A9"),
        ("/result?q=100%", "/result?q=100%"),
        ("next//part;a", "/base/next//part;a"),
        ("?", "/base/search?"),
        ("étage//2;v?text=海%20x#top", "/base/%C3%A9tage//2;v?text=%E6%B5%B7%20x"),
    ],
)
@respx.mock
def test_css_record_matches_wire_destination(context: PluginContext, page: int, href: str, expected: str) -> None:
    headers = {"content-type": "text/html; charset=utf-8"}
    start = "/base/search?page=1"
    responses = []
    if page == 2:
        responses.append(httpx.Response(200, headers=headers, text=f'<a class="next" href="{start}">go</a>'))
        start = "/first"
    responses.extend(
        [
            httpx.Response(200, headers=headers, text=f'<a class="next" href="{href}">go</a>'),
            httpx.Response(200, headers=headers, text="done"),
        ]
    )
    route = respx.get().mock(side_effect=responses)
    options = {
        "schema": {"mode": "observed"},
        "url_field": "url",
        "content_field": "content",
        "fingerprint_field": "fingerprint",
        "format": "text",
        "pagination": {"mode": "next_link_css", "next_link_selector": "a.next"},
        "records": {
            "field": "items",
            "selector": "a.next",
            "columns": [{"field": "destination", "attribute": "href", "resolve_url": True}],
        },
        "http": {"abuse_contact": "test@example.com", "scraping_reason": "HTML destinations", "allowed_origins": ["https://example.com"]},
    }
    with closing(WebScrapeTransform(options)) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com" + start}), context)
    assert result.status == "success"
    assert route.calls.last.request.url.raw_path == expected.encode()
    assert result.row["items"][-1]["destination"] == "https://example.com" + expected
    _assert_successful_calls(context, page + 1)


@pytest.mark.parametrize("page", [1, 2])
@respx.mock
def test_nonretryable_status_keeps_delivered_page(context: PluginContext, page: int) -> None:
    headers = {"content-type": "text/html"}
    if page == 2:
        respx.get(f"https://{_IP}:443/page-1").respond(200, headers={**headers, "link": "</page-2>; rel=next"}, text="first")
    respx.get(f"https://{_IP}:443/page-{page}").respond(404, headers={**headers, "link": "</p>; rel=prev"}, text="gone")
    with closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "error" and result.reason["error_type"] == "NotFoundError"
    assert isinstance(context.landscape, _Recorder)
    assert context.landscape.recorded[-1]["status"] is CallStatus.ERROR
    pages = result.reason["response"]["pagination_pages"]
    assert [entry["stop"] for entry in pages] == ["followed"] * (page - 1) + ["unaccepted_status"]
    assert pages[-1]["response_ref"] == f"response-ref-{page}"
    assert pages[-1]["body_bytes"] == 4
    assert pages[-1]["link_evidence"] == [{"value": "</p>; rel=prev"}]


@pytest.mark.parametrize("page", [1, 2])
@pytest.mark.parametrize("failure", ["retryable-status", "transport"])
@respx.mock
def test_get_retry_preserves_only_delivered_pages(context: PluginContext, failure: str, page: int) -> None:
    if page == 2:
        respx.get(f"https://{_IP}:443/page-1").respond(
            200, headers={"content-type": "text/html", "link": "</page-2>; rel=next"}, text="first"
        )
    last = respx.get(f"https://{_IP}:443/page-{page}")
    if failure == "retryable-status":
        last.respond(429, headers={"content-type": "text/plain", "link": "</p?cursor=opaque>; rel=prev"}, text="private body")
    else:
        last.mock(side_effect=httpx.ConnectError("private transport error"))
    with closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        with pytest.raises(RateLimitError if failure == "retryable-status" else NetworkError) as error:
            transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert error.value.retryable
    assert isinstance(context.landscape, _Recorder)
    assert [call["status"] for call in context.landscape.recorded] == [CallStatus.SUCCESS] * (page - 1) + [CallStatus.ERROR]
    reason = error.value.to_transform_error_reason("retry_exhausted")
    assert reason["reason"] == "retry_exhausted"
    assert reason["error"]
    assert "private" not in repr(reason) and "opaque" not in repr(reason)
    if failure == "transport" and page == 1:
        assert "response" not in reason
        return
    pages = reason["response"]["pagination_pages"]
    stops = ["followed"] * (page - 1) + (["unaccepted_status"] if failure == "retryable-status" else [])
    assert [entry["stop"] for entry in pages] == stops
    assert [entry["response_ref"] for entry in pages] == [f"response-ref-{n}" for n in range(1, len(stops) + 1)]
    if page == 2:
        assert pages[0]["selected_next_url"] == "https://example.com/page-2"
    if failure == "retryable-status":
        assert pages[-1]["body_bytes"] == 12
        assert pages[-1]["link_evidence"] == [{"reason": "not_retained.capability_query"}]


@respx.mock
def test_unpaginated_get_retry_has_no_page_evidence(context: PluginContext) -> None:
    respx.get(f"https://{_IP}:443/page-1").respond(429)
    with closing(_record_transform("css", post=False)) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        with pytest.raises(RateLimitError) as error:
            transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert "response" not in error.value.to_transform_error_reason("retry_exhausted")


@pytest.mark.parametrize(("url", "stop"), [("/page-1", "cycle"), ("/page-2", "max_pages")])
@respx.mock
def test_aggregate_limit_keeps_local_follow_decision(context: PluginContext, url: str, stop: str) -> None:
    respx.get(f"https://{_IP}:443/page-1").respond(200, headers={"content-type": "text/html", "link": f"<{url}>; rel=next"}, text="aa")
    with (
        closing(_transform("link_header", max_pages=1, max_total_body_bytes=1)) as transform,
        patch("socket.getaddrinfo", side_effect=_dns) as dns,
    ):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "error" and result.reason["reason"] == "pagination_limit_exceeded"
    [page] = result.reason["response"]["pagination_pages"]
    assert page["stop"] == stop and page["selected_next_url"] == "https://example.com" + url
    dns.assert_called_once()
    _assert_successful_calls(context, 1)


@respx.mock
def test_page_limit_stops_before_next_request(context: PluginContext) -> None:
    route = respx.get(f"https://{_IP}:443/page-1").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html", "link": '</page-2>; rel="next"'}, text="first")
    )
    transform = _transform("link_header", max_pages=1)
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "success"
    assert route.call_count == 1
    assert result.success_reason["metadata"]["pagination_stop_reason"] == "max_pages"
    _assert_successful_calls(context, 1)


@respx.mock
def test_cross_origin_next_link_is_refused_before_dns(context: PluginContext) -> None:
    respx.get(f"https://{_IP}:443/page-1").mock(
        return_value=httpx.Response(
            200, headers={"content-type": "text/html", "link": '<https://other.test/private>; rel="next"'}, text="first"
        )
    )
    transform = _transform("link_header")
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "error"
    assert result.reason["reason"] == "validation_failed"
    assert context.landscape.count == 1
    [page] = result.reason["response"]["pagination_pages"]
    assert page["stop"] == result.reason["code"] == "link.not_allowed"
    assert result.reason["cause"] == "origin_not_allowed"
    _assert_successful_calls(context, 1)


@respx.mock
def test_aggregate_body_limit_refuses_second_page(context: PluginContext) -> None:
    respx.get(f"https://{_IP}:443/page-1").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html", "link": '</page-2>; rel="next"'}, text="first")
    )
    respx.get(f"https://{_IP}:443/page-2").mock(return_value=httpx.Response(200, headers={"content-type": "text/html"}, text="second"))
    transform = _transform("link_header", max_total_body_bytes=10)
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "error"
    assert result.reason["reason"] == "pagination_limit_exceeded"
    first, last = result.reason["response"]["pagination_pages"]
    assert first["stop"] == "followed" and last["stop"] == "no_next"
    assert first["link_evidence"] == [{"value": '</page-2>; rel="next"'}]
    _assert_successful_calls(context, 2)


@pytest.mark.parametrize("page", [1, 2])
@respx.mock
def test_aggregate_limit_preserves_page_stop_and_evidence(context: PluginContext, page: int) -> None:
    headers = {"content-type": "text/html"}
    if page == 2:
        respx.get(f"https://{_IP}:443/page-1").respond(200, headers={**headers, "link": "</page-2>; rel=next"}, text="first")
    links = ["</a>; rel=next", "</b>; rel=next"]
    respx.get(f"https://{_IP}:443/page-{page}").respond(200, headers={**headers, "link": ", ".join(links)}, text="second")
    with closing(_transform("link_header", max_total_body_bytes=5)) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "error" and result.reason["reason"] == "pagination_limit_exceeded"
    pages = result.reason["response"]["pagination_pages"]
    assert [entry["stop"] for entry in pages] == ["followed"] * (page - 1) + ["not_followed.multiple_next_targets"]
    assert pages[-1]["link_evidence"] == [{"value": link} for link in links]
    _assert_successful_calls(context, page)


def test_page_loop_errors_preserve_the_walk() -> None:
    def bypasses_recorder(loop: ast.While) -> list[int]:
        return [
            node.lineno
            for node in ast.walk(loop)
            if isinstance(node, ast.Return)
            and not (
                isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "_page_error"
                and any(isinstance(arg, ast.Name) and arg.id == "pagination_pages" for arg in node.value.args)
            )
        ]

    source = ast.parse(textwrap.dedent(inspect.getsource(WebScrapeTransform._process_url)))
    [walk] = [node for node in ast.walk(source) if isinstance(node, ast.While)]
    assert not bypasses_recorder(walk)
    walk.body.extend(ast.parse("return TransformResult.error(reason)").body)
    assert bypasses_recorder(walk) == [1]


@pytest.mark.parametrize("mode", ["link_header", "next_link_css"])
@pytest.mark.parametrize("relative", ["next//part;a", "../index;v=2", "b;%2F/./c;"])
@respx.mock
def test_wire_target_preserves_path(context: PluginContext, mode: str, relative: str) -> None:
    expected = {"next//part;a": "/base/next//part;a", "../index;v=2": "/index;v=2", "b;%2F/./c;": "/base/b;%2F/c;"}[relative]
    headers = {"content-type": "text/html"}
    if mode == "link_header":
        headers["link"] = f"<{relative}>; rel=next"
    respx.get(f"https://{_IP}:443/base/search").respond(200, headers=headers, text=f'<a class="next" href="{relative}">go</a>')
    target = respx.get(f"https://{_IP}:443{expected}").respond(200, headers={"content-type": "text/html"}, text="done")
    with closing(_transform(mode)) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/base/search"}), context)
    assert result.status == "success"
    assert target.calls.last.request.url.raw_path == expected.encode()
    _assert_successful_calls(context, 2)


@pytest.mark.parametrize("query", ["?q=a%20b", "?x=%FF", "?", "?q=a+b"])
def test_css_query_spelling_live_and_replay(query: str) -> None:
    source = make_recorder_with_run(run_id="live")
    data = {"url": "https://example.com/start"}
    raw = "/next" + query
    with closing(source.db):
        with respx.mock, patch("socket.getaddrinfo", _dns):
            headers = {"content-type": "text/html"}
            respx.get(f"https://{_IP}:443/start").respond(200, headers=headers, text=f'<a class="next" href="{raw}#top">go</a>')
            target = respx.get(f"https://{_IP}:443{raw}").respond(200, headers=headers, text="done")
            live, recorded = _scrape_run(source, RunMode.LIVE, data=data, transform=_transform("next_link_css"))
            assert target.calls.last.request.url.raw_path == raw.encode()
        # The record keeps the spelling of the wire request.
        expected_audit = "https://example.com" + raw
        assert live.status == "success"
        first, last = live.success_reason["metadata"]["pagination_pages"]
        assert first["selected_next_url"] == last["request_url"] == expected_audit
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("replay DNS")),
            patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("replay HTTP")),
        ):
            replayed, restored = _scrape_run(source, RunMode.REPLAY, data=data, transform=_transform("next_link_css"))
    assert [call.source_call_id for call in restored] == [call.call_id for call in recorded]
    assert replayed.status == "success"
    first, last = replayed.success_reason["metadata"]["pagination_pages"]
    assert first["selected_next_url"] == last["request_url"] == expected_audit


@pytest.mark.parametrize("host", ["fe80::1%25eth0", "fe80::1%eth0", "v1.z"])
@pytest.mark.parametrize("development_mode", ["true", "false"])
@respx.mock
def test_unrelated_previous_host_does_not_hide_next(
    context: PluginContext, monkeypatch: pytest.MonkeyPatch, host: str, development_mode: str
) -> None:
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", development_mode)
    previous = f"<https://[{host}]/p>; rel=prev"
    current = "</n>; rel=next"
    link = f"{previous}, {current}"
    respx.get(f"https://{_IP}:443/start").respond(200, headers={"content-type": "text/html", "link": link}, text="first")
    respx.get(f"https://{_IP}:443/n").respond(200, headers={"content-type": "text/html"}, text="last")
    with closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
    assert result.status == "success"
    _assert_successful_calls(context, 2)
    first, last = result.success_reason["metadata"]["pagination_pages"]
    assert first["stop"] == "followed" and last["stop"] == "no_next"
    assert first["link_evidence"] == [
        {"value": previous} if host == "v1.z" else {"reason": "not_retained.replay_unsafe"},
        {"value": current},
    ]


@pytest.mark.parametrize("page", [1, 2])
@pytest.mark.parametrize("mode", ["link_header", "next_link_css"])
@respx.mock
def test_denied_next_preserves_all_delivered_pages(context: PluginContext, page: int, mode: str) -> None:
    for index in range(1, page + 1):
        target = "/page-2" if index < page else "https://other.test/refused"
        headers = {"content-type": "text/html"}
        if mode == "link_header":
            headers["link"] = f"<{target}>; rel=next"
        respx.get(f"https://{_IP}:443/page-{index}").respond(200, headers=headers, text=f'<a class="next" href="{target}">go</a>')
    with closing(_transform(mode)) as transform, patch("socket.getaddrinfo", side_effect=_dns) as dns:
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert dns.call_count == page
    assert result.status == "error" and result.reason["cause"] == "origin_not_allowed"
    pages = result.reason["response"]["pagination_pages"]
    assert [entry["stop"] for entry in pages] == ["followed"] * (page - 1) + ["link.not_allowed"]
    assert [entry["response_ref"] for entry in pages] == [f"response-ref-{i + 1}" for i in range(page)]
    _assert_successful_calls(context, page)


def test_pagination_requires_get_and_explicit_origin() -> None:
    base: dict[str, object] = {
        "schema": {"mode": "observed"},
        "url_field": "url",
        "content_field": "content",
        "fingerprint_field": "fingerprint",
        "pagination": {"mode": "link_header"},
        "http": {"abuse_contact": "test@example.com", "scraping_reason": "test"},
    }
    with pytest.raises(PluginConfigError, match="allowed_origins"):
        WebScrapeTransform(base)
    base["http"] = {"abuse_contact": "test@example.com", "scraping_reason": "test", "allowed_origins": ["https://example.com"]}
    base["method"] = "POST"
    base["request_json_field"] = "body"
    with pytest.raises(PluginConfigError, match=r"pagination.*GET"):
        WebScrapeTransform(base)


@pytest.mark.parametrize("end", ["", "</li>"], ids=["omitted", "closed"])
@pytest.mark.parametrize(
    ("selector", "target"),
    [("ul.pager > li.next > a", "/p3"), ("li.prev a", "/p1"), ("li.next a", "/p3"), ("li.end a", None)],
)
def test_discovery_respects_optional_list_end_tags(end: str, selector: str, target: str | None) -> None:
    html = f'<ul class="pager"><li class="prev"><a href="/p1">Back</a>{end}<li class="next"><a href="/p3">More</a>{end}</ul>'
    response = httpx.Response(200, headers={"content-type": "text/html"}, text=html)
    outcome = discover_next_url(
        response,
        "https://example.com/p2",
        PaginationConfig(mode="next_link_css", next_link_selector=selector),
        audit_policy=HTTPAuditPolicy.GENERIC,
        admitted=AdmittedResponseContent(response.text, "text/html", "utf-8"),
    )
    if target is None:
        assert isinstance(outcome, NoNext)
    else:
        assert isinstance(outcome, Follow) and outcome.url == f"https://example.com{target}"


@pytest.mark.parametrize("page_format", ["text", "raw"], ids=["extract_content", "discover_next_url"])
def test_html_work_limit_preserves_row_and_page_refusal(context: PluginContext, monkeypatch: pytest.MonkeyPatch, page_format: str) -> None:
    # Raw output skips parsing during extraction, so only pagination can hit the limit.
    transform = _transform("next_link_css", page_format=page_format)
    monkeypatch.setattr("elspeth.plugins.transforms.web_scrape_html.MAX_HTML_ELEMENTS", 4)
    with respx.mock, patch("socket.getaddrinfo", _dns):
        respx.get(f"https://{_IP}:443/page-1").respond(200, text="<p>Page</p>" * 5, headers={"content-type": "text/html"})
        transform.on_start(context)
        try:
            result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
        finally:
            transform.close()
    assert result.status == "error" and result.reason is not None
    assert result.reason["reason"] == "content_extraction_failed"
    assert result.reason["error_type"] == "ValueError"
    assert result.reason["error"] == "HTML element count exceeds limit of 4. Request a smaller page."
    assert result.reason["response"]["pagination_pages"][-1]["stop"] == "response.size_limit"
    recorder: object = context.landscape
    assert isinstance(recorder, _Recorder)
    (call,) = recorder.recorded
    assert call["status"] is CallStatus.ERROR
    assert (call["error"].type, call["error"].reason) == ("ResponseRefusedError", ResponseRefusedReason.SIZE_LIMIT)


def test_discovery_rejects_ambiguous_links_and_strips_fragments() -> None:
    config = PaginationConfig(mode="next_link_css", next_link_selector="a.next")
    response = httpx.Response(200, headers={"content-type": "text/html"}, text='<a class="next" href="../more#top">More</a>')
    outcome = discover_next_url(
        response,
        "https://example.com/search/page-1",
        config,
        audit_policy=HTTPAuditPolicy.GENERIC,
        admitted=AdmittedResponseContent(response.text, "text/html", "utf-8"),
    )
    assert isinstance(outcome, Follow) and outcome.url == "https://example.com/more"
    duplicate = httpx.Response(
        200, headers={"content-type": "text/html"}, text='<a class="next" href="/a"></a><a class="next" href="/b"></a>'
    )
    outcome = discover_next_url(
        duplicate,
        "https://example.com/",
        config,
        audit_policy=HTTPAuditPolicy.GENERIC,
        admitted=AdmittedResponseContent(duplicate.text, "text/html", "utf-8"),
    )
    assert isinstance(outcome, Stop) and outcome.reason is ResponseRefusedReason.NOT_FOLLOWED_MULTIPLE_NEXT_TARGETS
    link_config = PaginationConfig(mode="link_header")
    ambiguous = httpx.Response(200, headers={"link": '</a>; rel="next", </b>; rel="next"'})
    outcome = discover_next_url(ambiguous, "https://example.com/", link_config, audit_policy=HTTPAuditPolicy.GENERIC)
    assert isinstance(outcome, Stop) and outcome.reason is ResponseRefusedReason.NOT_FOLLOWED_MULTIPLE_NEXT_TARGETS


@pytest.mark.parametrize(
    ("href", "reason"),
    [
        ("/next?q=" + "a" * (MAX_AUDIT_QUERY_CHARS + 1), "not_retained.audit_bound"),
        ("/next?" + "&".join(["a=1"] * 257), "not_retained.query_fields"),
        ("/next?cursor=abc", "link.not_allowed"),
        ("/next?token=abc", "link.not_allowed"),
        ("https://user:word@example.com/next", "link.not_allowed"),
    ],
)
def test_link_target_policy_is_typed(href: str, reason: str) -> None:
    response = httpx.Response(200, headers={"link": f"<{href}>; rel=next"})
    outcome = discover_next_url(
        response, "https://example.com/", PaginationConfig(mode="link_header"), audit_policy=HTTPAuditPolicy.GENERIC
    )
    assert isinstance(outcome, Stop) and outcome.reason.value == reason
    assert outcome.request_side is (reason == "link.not_allowed")


@pytest.mark.parametrize("mode", ["next_link_css", "link_header"])
def test_resolved_url_limit_is_request_side(mode: str) -> None:
    response = httpx.Response(200, headers={"content-type": "text/html", "link": "<more>; rel=next"}, text='<a href="more">next</a>')
    config = (
        PaginationConfig(mode="next_link_css", next_link_selector="a") if mode == "next_link_css" else PaginationConfig(mode="link_header")
    )
    outcome = discover_next_url(
        response,
        "https://example.com/" + "a" * 8170 + "/x",
        config,
        audit_policy=HTTPAuditPolicy.GENERIC,
        admitted=AdmittedResponseContent(response.text, "text/html", "utf-8"),
    )
    assert isinstance(outcome, Stop) and outcome.request_side and "8192 bytes" in outcome.message


def test_logical_url_requires_a_string() -> None:
    response = httpx.Response(200, text="body", extensions={LOGICAL_URL_EXTENSION: b"https://example.com/"})
    with pytest.raises(FrameworkBugError, match="logical URL"):
        _transform("link_header")._admit_content(response)


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ('</page-2?token=secret>; rel="next"', "link.not_allowed"),
        ('</page-2?cursor=opaque>; rel="next"', "link.not_allowed"),
        ('<https://user:word@example.com/next>; rel="next"', "link.not_allowed"),
        ('</page-2>;\trel="next"; title="more"', "not_retained.link_whitespace"),
        ('</page-2?=1>; rel="foo-bar next"', "not_retained.empty_query_key"),
        ('<https://example.com/page-2>; rel="foo_1 next"', "content.invalid"),
    ],
)
def test_link_mode_refuses_headers_without_exact_replay_transport(value: str, reason: str) -> None:
    response = httpx.Response(200, headers={"link": value})
    config = PaginationConfig(mode="link_header")
    assert fingerprinting.filter_response_headers({"link": value}.items()) == {"link": "<redacted-http-link>"}
    if reason == "content.invalid":
        with pytest.raises(LinkGrammarError):
            discover_next_url(response, "https://example.com/page-1", config, audit_policy=HTTPAuditPolicy.GENERIC)
    else:
        outcome = discover_next_url(response, "https://example.com/page-1", config, audit_policy=HTTPAuditPolicy.GENERIC)
        assert isinstance(outcome, Stop) and outcome.reason.value == reason


def test_link_ipvfuture_prev_with_public_next() -> None:
    config = PaginationConfig(mode="link_header")
    raw = "<https://[v1.z]/p>; rel=prev, </n>; rel=next"
    assert fingerprinting.filter_response_headers({"Link": raw}.items()) == {"Link": raw}
    response = httpx.Response(200, headers={"Link": raw})
    outcome = discover_next_url(response, "https://example.com/", config, audit_policy=HTTPAuditPolicy.GENERIC)
    assert isinstance(outcome, Follow) and outcome.url == "https://example.com/n"

    malformed = "<https://[v1.]/p>; rel=prev, </n>; rel=next"
    assert fingerprinting.filter_response_headers({"Link": malformed}.items()) == {"Link": "<redacted-http-link>"}
    with pytest.raises(LinkGrammarError, match="cannot be retained as exact replay evidence"):
        discover_next_url(
            httpx.Response(200, headers={"Link": malformed}), "https://example.com/", config, audit_policy=HTTPAuditPolicy.GENERIC
        )


def test_link_retention_gate() -> None:
    config = PaginationConfig(mode="link_header")
    kept = httpx.Response(200, headers={"Link": "</n>; rel=next"})
    outcome = discover_next_url(kept, "https://example.com/", config, audit_policy=HTTPAuditPolicy.GENERIC)
    assert isinstance(outcome, Follow) and outcome.url == "https://example.com/n"
    refused = httpx.Response(200, headers={"Link": "</n%>; rel=next"})
    with pytest.raises(LinkGrammarError, match="cannot be retained as exact replay evidence"):
        discover_next_url(refused, "https://example.com/", config, audit_policy=HTTPAuditPolicy.GENERIC)


def test_link_mode_keeps_public_search_query_and_numeric_page() -> None:
    response = httpx.Response(200, headers={"link": '</page-2?SearchText=Acme+Co&page=2>; rel="next"'})
    outcome = discover_next_url(
        response, "https://example.com/page-1", PaginationConfig(mode="link_header"), audit_policy=HTTPAuditPolicy.GENERIC
    )
    assert isinstance(outcome, Follow) and outcome.url == "https://example.com/page-2?SearchText=Acme+Co&page=2"


@pytest.mark.parametrize(
    ("target", "mode"),
    [
        pytest.param("http://user:pass@example.com/page-2", "next_link_css", id="userinfo"),
        pytest.param("/page-2?api_key=secret", "next_link_css", id="credential"),
        pytest.param("/page-2?cursor=opaque", "next_link_css", id="cursor"),
        pytest.param("/page-2?cursor=opaque", "link_header", id="header-cursor"),
        pytest.param("/page-2?q=" + "x" * 4100, "next_link_css", id="query-length"),
        pytest.param("/page-2?" + "&amp;".join(["x=1"] * 257), "next_link_css", id="query-fields"),
        pytest.param("https://127.0.0.1/page-2", "next_link_css", id="blocked"),
    ],
)
@respx.mock
def test_unsafe_or_unauditable_next_url_is_refused_before_second_dns(context: PluginContext, target: str, mode: str) -> None:
    headers = {"content-type": "text/html"}
    if mode == "link_header":
        headers["link"] = f'<{target}>; rel="next"'
    respx.get(f"https://{_IP}:443/page-1").mock(
        return_value=httpx.Response(200, headers=headers, text=f'<a class="next" href="{target}">Next</a>')
    )
    transform = _transform(mode)
    transform.on_start(context)
    with patch("socket.getaddrinfo", side_effect=_dns) as dns:
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    dns.assert_called_once()
    assert result.status == "error"
    assert result.reason is not None and result.reason["reason"] == "validation_failed"
    _assert_successful_calls(context, 1)


@pytest.mark.parametrize("page", [1, 2], ids=["first", "later"])
@pytest.mark.parametrize("target", ["/next?cursor=abc", "https://user:word@example.com/next"], ids=["cursor", "userinfo"])
@respx.mock
def test_header_policy_refusal_keeps_delivering_call_successful(context: PluginContext, page: int, target: str) -> None:
    headers = {"content-type": "text/html"}
    if page == 2:
        respx.get(f"https://{_IP}:443/page-1").respond(200, headers={**headers, "link": "</page-2>; rel=next"}, text="first")
    respx.get(f"https://{_IP}:443/page-{page}").respond(200, headers={**headers, "link": f"<{target}>; rel=next"}, text="last")
    transform = _transform("link_header")
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "error"
    assert result.reason["code"] == "link.not_allowed"
    assert result.reason["error"] == "pagination Link header cannot be retained as exact replay evidence"
    stopped = result.reason["response"]["pagination_pages"][-1]
    assert stopped["stop"] == result.reason["code"]
    evidence = "not_retained.capability_query" if target == "/next?cursor=abc" else "not_retained.replay_unsafe"
    assert stopped["link_evidence"] == [{"reason": evidence}]
    _assert_successful_calls(context, page)


def _sized_link_header(target: str, size: int) -> str:
    suffix = f">; rel=prev, <{target}>; rel=next"
    return "</" + "p" * (size - len(suffix) - 2) + suffix


def _cursor_link_with_remainder(size: int) -> str:
    prefix = "</first>; rel=first, </"
    suffix = ">; rel=prev"
    remainder = prefix + "p" * (size - len(prefix) - len(suffix)) + suffix
    return f"</next?cursor=abc>; rel=next, {remainder}"


_LINK_AUDIT_BOUND_MESSAGE = f"pagination Link header not retained: over our audit bound of {MAX_AUDIT_QUERY_CHARS} characters"
_LINK_MESSAGES = {
    "not_retained.audit_bound": _LINK_AUDIT_BOUND_MESSAGE,
    "not_retained.link_whitespace": "pagination Link header not retained: our audit filter excludes horizontal tabs",
    "not_retained.capability_query": "pagination Link header not retained: credential or capability query field",
    "not_retained.query_fields": f"pagination Link header not retained: over our audit bound of {MAX_AUDIT_QUERY_FIELDS} query fields",
    "not_retained.empty_query_key": "pagination Link header not retained: our audit filter requires named query fields",
    "not_retained.replay_unsafe": "pagination Link header not retained: URL cannot be replayed exactly",
    "not_followed.multiple_next_targets": "pagination stopped: our paginator follows one next target; the page sent more than one",
}
_CURSOR = "</n?cursor=a>; rel=next"
_PREV = "</x>; rel=prev"
_PADDING = " " * 4106


@pytest.mark.parametrize("suffix", ["", "; title=x", ", </c>; rel=next"], ids=["exact", "limited", "three"])
def test_multiple_next_sends_no_target_request(context: PluginContext, suffix: str) -> None:
    headers = {"content-type": "text/html", "link": "</a>; rel=next, </b>; rel=next" + suffix}
    with respx.mock as router, closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        router.get(f"https://{_IP}:443/start").respond(200, headers=headers, text="first")
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
        assert [call.request.url.path for call in router.calls] == ["/start"]
    assert result.status == "error"
    assert result.reason["code"] == "not_followed.multiple_next_targets"
    assert result.reason["error"] == _LINK_MESSAGES[result.reason["code"]]
    [page] = result.reason["response"]["pagination_pages"]
    assert page["stop"] == result.reason["code"]
    expected = [
        {"value": "</a>; rel=next"},
        {"reason": "not_retained.link_parameters"} if suffix == "; title=x" else {"value": "</b>; rel=next"},
    ]
    if suffix.startswith(","):
        expected.append({"value": "</c>; rel=next"})
    assert page["link_evidence"] == expected
    _assert_successful_calls(context, 1)


@pytest.mark.parametrize("name", ["cursor", "page"])
def test_link_query_name_controls_following(context: PluginContext, name: str) -> None:
    target = f"/next?{name}=2"
    link = f"<{target}>; rel=next"
    headers = {"content-type": "text/html"}
    with respx.mock as router, closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        router.get(f"https://{_IP}:443/start").respond(200, headers={**headers, "link": link}, text="first")
        if name == "page":
            router.get(f"https://{_IP}:443{target}").respond(200, headers=headers, text="last")
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
        paths = [call.request.url.raw_path for call in router.calls]
    assert isinstance(context.landscape, _Recorder)
    recorded = context.landscape.recorded[0]["response_data"].headers["link"]
    if name == "cursor":
        assert paths == [b"/start"]
        assert recorded == "<redacted-http-link>"
        assert result.status == "error"
        assert result.reason["code"] == "link.not_allowed"
        [page] = result.reason["response"]["pagination_pages"]
        assert page["stop"] == "link.not_allowed"
        assert page["link_evidence"] == [{"reason": "not_retained.capability_query"}]
        _assert_successful_calls(context, 1)
    else:
        assert paths == [b"/start", b"/next?page=2"]
        assert recorded == link
        assert result.status == "success"
        _assert_successful_calls(context, 2)


@respx.mock
def test_link_query_bound_precedes_target_policy(context: PluginContext) -> None:
    link = "</next?q=" + "a" * (MAX_AUDIT_QUERY_CHARS + 1) + ">; rel=next"
    respx.get(f"https://{_IP}:443/start").respond(200, headers={"content-type": "text/html", "link": link}, text="first")
    with (
        closing(_transform("link_header")) as transform,
        patch("socket.getaddrinfo", _dns),
    ):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
    assert result.status == "error"
    [page] = result.reason["response"]["pagination_pages"]
    assert page["stop"] == result.reason["code"] == "not_retained.audit_bound"
    assert page["link_evidence"] == [{"reason": "not_retained.audit_bound"}]
    assert result.reason["error"] == _LINK_AUDIT_BOUND_MESSAGE
    _assert_successful_calls(context, 1)


@pytest.mark.parametrize("policy", list(HTTPAuditPolicy))
def test_link_discovery_uses_client_audit_policy(policy: HTTPAuditPolicy) -> None:
    for href, allowed in (("/next?page=2", True), ("/next?token=abc", False)):
        value = f"<{href}>; rel=next"
        response = httpx.Response(200, headers={"link": value})
        retained = fingerprinting.audited_response_headers(
            response.headers.multi_items(), response=response, honor_development_mode=policy is HTTPAuditPolicy.GENERIC
        ).joined()
        outcome = discover_next_url(response, "https://example.com/", PaginationConfig(mode="link_header"), audit_policy=policy)
        assert (retained["link"] == value) is allowed
        assert isinstance(outcome, Follow) is allowed
        if not allowed:
            assert isinstance(outcome, Stop)
            assert outcome.reason == ResponseRefusedReason.LINK_NOT_ALLOWED


_LINK_CHAR = st.one_of(st.just(""), st.sampled_from(["\u00a0", "\U00010000"]), st.characters(min_codepoint=128))
_LINK_ITEM = st.builds(
    lambda template, char: template.format(char),
    st.sampled_from(
        [
            '</page-2{}>; rel="next"',
            '</page-2>; rel="next{}"',
            '</page-2>; rel=next; title="more{}"',
            "</p>;{}rel=prev",
            "</p>; re{}l=prev",
            "</p>; rel=pr{}ev",
            "{}</p>; rel=prev",
            "</p>; rel=prev,{} </n>; rel=next",
        ]
    ),
    _LINK_CHAR,
)


@given(value=st.lists(_LINK_ITEM, min_size=1, max_size=3).map(", ".join))
@example(value='</page-2>; rel="next"')
@example(value='</page-2\u00a0>; rel="next"')
def test_link_retention_requires_ascii(value: str) -> None:
    assessed = fingerprinting.assess_links(value)
    if assessed.exact:
        assert assessed.audited.isascii()
    if value == '</page-2>; rel="next"':
        assert assessed.exact


def test_link_filter_and_discovery_share_parse() -> None:
    value = "</next>; rel=next"
    response = httpx.Response(200, headers={"link": value})
    with patch.object(fingerprinting, "parse_link_header", wraps=parse_link_header) as parse:
        assert fingerprinting.safe_link_header_for_audit(value, response=response) == value
        outcome = discover_next_url(
            response, "https://example.com/", PaginationConfig(mode="link_header"), audit_policy=HTTPAuditPolicy.GENERIC
        )
        assert isinstance(outcome, Follow) and outcome.url == "https://example.com/next"
        parse.assert_called_once_with(value)


@pytest.mark.parametrize(
    ("link", "target"),
    [
        pytest.param("", None, id="empty"),
        pytest.param(", </n>; rel=next,,", "/n", id="ignored-empty"),
        pytest.param("<>; rel=prev", None, id="empty-reference"),
        pytest.param("</a,b>; rel=prev, </n>; rel=next", "/n", id="comma-other"),
        pytest.param("</a,b>; rel=next", "/a,b", id="comma-path"),
        pytest.param(r'</n>; rel="ne\xt"', "/n", id="quoted-pair"),
        pytest.param("</n>; rel=next", "/n", id="plain"),
    ],
)
@respx.mock
def test_link_accepted(context: PluginContext, link: str, target: str | None) -> None:
    headers = {"content-type": "text/html"}
    respx.get(f"https://{_IP}:443/start").respond(200, headers={**headers, "link": link}, text="first")
    if target is not None:
        respx.get(f"https://{_IP}:443{target}").respond(200, headers=headers, text="last")
    with closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
    assert result.status == "success"
    _assert_successful_calls(context, 1 + int(target is not None))
    assert isinstance(context.landscape, _Recorder)
    assert context.landscape.recorded[0]["response_data"].headers["link"] == link


@pytest.mark.parametrize("suffix", ["", "</p>; rel=prev"])
@respx.mock
def test_link_field_lines(context: PluginContext, suffix: str) -> None:
    headers = [("content-type", "text/html"), ("link", "</n>; rel=next"), ("link", suffix)]
    respx.get(f"https://{_IP}:443/start").respond(200, headers=headers, text="first")
    target = respx.get(f"https://{_IP}:443/n").respond(200, headers={"content-type": "text/html"}, text="last")
    with closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
    assert result.status == "success" and target.call_count == 1
    _assert_successful_calls(context, 2)


@pytest.mark.parametrize("suffix", ["", '; rel="https://x/?cursor=TEST"', "; REL=prev"])
@respx.mock
def test_ignored_rel_never_retained(context: PluginContext, suffix: str) -> None:
    link = "</ok>; rel=next" + suffix
    respx.get(f"https://{_IP}:443/start").respond(200, headers={"content-type": "text/html", "link": link}, text="first")
    respx.get(f"https://{_IP}:443/ok").respond(200, headers={"content-type": "text/html"}, text="last")
    with closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
    _assert_successful_calls(context, 2)
    assert isinstance(context.landscape, _Recorder)
    payload = context.landscape.recorded[0]["response_data"]
    assert result.status == "success"
    evidence = result.success_reason["metadata"]["pagination_pages"][0]["link_evidence"]
    if suffix:
        assert evidence == [{"reason": "not_retained.link_parameters"}]
        recorded = '</ok>; rel="next"; not-retained'
    else:
        assert evidence == [{"value": link}]
        recorded = link
    assert payload.headers["link"] == recorded and payload.transport is not None
    assert dict(payload.transport.headers)["link"] == recorded
    assert "cursor=TEST" not in repr(payload.to_dict()) + repr(result.success_reason)


@pytest.mark.parametrize(
    ("parameters", "recorded"),
    [
        ('; rel="version-history next"', '; rel="not-retained next"'),
        ('; rel="https://example.com/rels/x next"', '; rel="not-retained next"'),
        ('; rel="next"; title="more"', '; rel="next"; not-retained'),
        ('; title="more"; rel=next', '; rel="next"; not-retained'),
        ('; rel=next; title="caf\xe9"', '; rel="next"; not-retained'),
        ('; rel=next; title="' + "x" * MAX_AUDIT_QUERY_CHARS + '"', '; rel="next"; not-retained'),
    ],
    ids=["relation", "relation-address", "title", "title-first", "title-non-ascii", "title-long"],
)
def test_ignored_part_of_a_link_is_left_out(context: PluginContext, parameters: str, recorded: str) -> None:
    headers = {"content-type": "text/html"}
    with respx.mock as router, closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        router.get(f"https://{_IP}:443/start").respond(
            200, headers=[(b"content-type", b"text/html"), (b"link", f"</ok>{parameters}".encode("latin-1"))], text="first"
        )
        router.get(f"https://{_IP}:443/ok").respond(200, headers=headers, text="last")
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
        assert [call.request.url.path for call in router.calls] == ["/start", "/ok"]
    assert result.status == "success"
    assert isinstance(context.landscape, _Recorder)
    payload = context.landscape.recorded[0]["response_data"]
    assert payload.headers["link"] == f"</ok>{recorded}" and payload.transport is not None


@pytest.mark.parametrize("anchor", ["a b", "a%20b", "", "/start"])
def test_link_of_another_page_is_not_followed(context: PluginContext, anchor: str) -> None:
    link = f'</ok>; rel=next; anchor="{anchor}"'
    with respx.mock as router, closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        router.get(f"https://{_IP}:443/start").respond(200, headers={"content-type": "text/html", "link": link}, text="first")
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
        assert len(router.calls) == 1
    assert result.status == "success"
    [page] = result.success_reason["metadata"]["pagination_pages"]
    assert (page["stop"], page["link_evidence"]) == ("no_next", [{"reason": "not_retained.link_parameters"}])
    assert isinstance(context.landscape, _Recorder)
    assert context.landscape.recorded[0]["response_data"].headers["link"] == '</ok>; rel="not-retained"; not-retained'


def test_empty_reference_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "a" * 64)
    final = "https://example.com/p?api_key=example"
    response = httpx.Response(200, headers={"link": "<>; rel=next"})
    protected = fingerprint_url(final, honor_development_mode=False)
    raw = fingerprint_url(final, honor_development_mode=True)
    assert protected != raw
    for policy, expected in [(HTTPAuditPolicy.POWER_AUTOMATE_V1, protected), (HTTPAuditPolicy.GENERIC, raw)]:
        outcome = discover_next_url(response, final, PaginationConfig(mode="link_header"), audit_policy=policy)
        assert isinstance(outcome, Follow) and outcome.url == final
        assert outcome.audit_url == expected


@pytest.mark.parametrize("page", [1, 2])
@pytest.mark.parametrize("relation", ["next ", " next", "prev  next", " "])
@respx.mock
def test_quoted_relation_spaces(context: PluginContext, page: int, relation: str) -> None:
    headers = {"content-type": "text/html"}
    if page == 2:
        respx.get(f"https://{_IP}:443/page-1").respond(200, headers={**headers, "link": "</page-2>; rel=next"}, text="first")
    link = f'</next>; rel="{relation}"'
    respx.get(f"https://{_IP}:443/page-{page}").respond(200, headers={**headers, "link": link}, text="middle")
    follow = relation == "prev  next"
    if follow:
        respx.get(f"https://{_IP}:443/next").respond(200, headers=headers, text="last")
    with closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    if not follow:
        assert result.status == "error" and result.row is None
        assert isinstance(context.landscape, _Recorder)
        assert len(context.landscape.recorded) == page
        last = context.landscape.recorded[-1]
        assert last["status"] is CallStatus.ERROR
        assert (last["error"].type, last["error"].reason.value) == ("MalformedResponseError", "content.invalid")
        return
    assert result.status == "success"
    _assert_successful_calls(context, page + int(follow))
    recorder: object = context.landscape
    assert isinstance(recorder, _Recorder)
    assert recorder.recorded[page - 1]["response_data"].headers["link"] == link


@pytest.mark.parametrize("page", [1, 2], ids=["first", "later"])
@respx.mock
def test_link_retained_at_join_bound(context: PluginContext, page: int) -> None:
    link = _sized_link_header("/next", MAX_AUDIT_QUERY_CHARS)
    assert len(link) == MAX_AUDIT_QUERY_CHARS
    headers = {"content-type": "text/html"}
    if page == 2:
        respx.get(f"https://{_IP}:443/page-1").respond(200, headers={**headers, "link": "</page-2>; rel=next"}, text="first")
    respx.get(f"https://{_IP}:443/page-{page}").respond(200, headers={**headers, "link": link}, text="middle")
    respx.get(f"https://{_IP}:443/next").respond(200, headers=headers, text="last")
    transform = _transform("link_header")
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "success" and result.reason is None
    assert result.row is not None and result.row["fetch_url_final"] == "https://example.com/next"
    _assert_successful_calls(context, page + 1)


@pytest.mark.parametrize("page", [1, 2], ids=["first", "later"])
@pytest.mark.parametrize(
    ("link", "reason"),
    [
        pytest.param(_sized_link_header("/next?cursor=abc", MAX_AUDIT_QUERY_CHARS), None, id="target-at-limit"),
        pytest.param("</prev?cursor=abc>; rel=prev, </next>; rel=next", "evidence.capability_query", id="other-cursor"),
        pytest.param("</next?cursor=abc>; rel=next, </prev?cursor=abc>; rel=prev", None, id="both-cursors"),
        pytest.param("</prev?api_key=abc>; rel=prev", "evidence.capability_query", id="other-credential"),
        pytest.param(_sized_link_header("/next", MAX_AUDIT_QUERY_CHARS + 1), "evidence.audit_bound", id="over-limit"),
        pytest.param(_sized_link_header("/next", MAX_AUDIT_QUERY_CHARS) + ", malformed", "content.invalid", id="malformed-over-limit"),
        pytest.param(_cursor_link_with_remainder(MAX_AUDIT_QUERY_CHARS), None, id="target-over-limit"),
        pytest.param(_cursor_link_with_remainder(MAX_AUDIT_QUERY_CHARS + 1), None, id="others-over-limit"),
        pytest.param('</a>; rel="foo_1 next"', "content.invalid", id="invalid-relation"),
        pytest.param("</a?=1>; rel=prev", "evidence.empty_query_key", id="other-empty-key"),
        pytest.param("</n?=1>; rel=next", "not_retained.empty_query_key", id="target-empty-key"),
        pytest.param(
            "</n?" + "&".join(["a=b"] * (MAX_AUDIT_QUERY_FIELDS + 1)) + ">; rel=next", "not_retained.query_fields", id="target-fields"
        ),
        pytest.param("</n?q=" + "a" * 5000 + '>; rel="next version-history"', "not_retained.audit_bound", id="long-relation"),
        pytest.param("</n?q=" + "a" * 5000 + ">; rel=next; title=x", "not_retained.audit_bound", id="long-parameters"),
        pytest.param("</n>;\xa0rel=next", "content.invalid", id="interior-nbsp"),
        pytest.param("</caf\xe9>; rel=next", "content.invalid", id="target-non-ascii"),
        pytest.param("</caf\xe9>; rel=prev, </n>; rel=next", "content.invalid", id="other-non-ascii"),
        pytest.param('</n>; rel="next \xe9"', "content.invalid", id="relation-non-ascii"),
        pytest.param("</n>;\trel=next", "not_retained.link_whitespace", id="tab-ows"),
        pytest.param("</n>; rel=next,\t</p>; rel=prev", "evidence.link_whitespace", id="tab-separator"),
        pytest.param("</n\tx>; rel=next", "content.invalid", id="tab-uri"),
        pytest.param("</n>; rel=ne\txt", "content.invalid", id="tab-token"),
        pytest.param('</n>; rel="next\tprev"', "content.invalid", id="tab-relation"),
        pytest.param('</n>; rel=" "; rel=next', "content.invalid", id="duplicate-after-spaces"),
        pytest.param("<https://user@example.com/a>; rel=prev", "evidence.replay_unsafe", id="other-userinfo"),
        pytest.param("</a?" + "&".join(["a=b"] * (MAX_AUDIT_QUERY_FIELDS + 1)) + ">; rel=prev", "evidence.query_fields", id="other-fields"),
        pytest.param("</a?cursor=x>; rel=prev, broken", "content.invalid", id="malformed-with-capability"),
        pytest.param("</a?cursor=x>; rel=prev, </n>; rel=next\xa0", "content.invalid", id="edge-with-capability"),
        pytest.param('</a?cursor=x>; rel="next version-history"', None, id="relation-with-cursor"),
        pytest.param("</a>; rel=version-history, " + _CURSOR, None, id="other-relation"),
        pytest.param("broken", "content.invalid", id="broken"),
        pytest.param("</n>; rel", "content.invalid", id="valueless"),
        pytest.param("</n>; title=x", "content.invalid", id="missing-rel"),
        pytest.param(" </n>; rel=next", "content.invalid", id="outer-space"),
        pytest.param("</n>; rel=next\x7f", "content.invalid", id="control"),
        pytest.param("<//[::1>; rel=next", "content.invalid", id="bad-host"),
        pytest.param("<//[V1.a]/>; rel=next", "not_retained.replay_unsafe", id="future-host"),
        pytest.param("<//[V1.a]/?cursor=x>; rel=next", "not_retained.replay_unsafe", id="future-host-with-query"),
        pytest.param('</n>; rel="https://[V1.a]/x"', "evidence.link_relation", id="future-relation"),
        pytest.param("</a>; rel=next, </b>; rel=next", "not_followed.multiple_next_targets", id="two-next"),
        pytest.param("</a>; rel=next, </b>; rel=next; title=x", "not_followed.multiple_next_targets", id="two-next-limited"),
        pytest.param("</a>; rel=next, </b>; rel=next, broken", "content.invalid", id="two-next-malformed"),
        pytest.param('</n>; rel=next; title="a\tb"', "not_retained.link_whitespace", id="title-tab"),
        pytest.param("\xa0</n>; rel=next", "content.invalid", id="leading-nbsp"),
        pytest.param("</n>; rel=next\xa0", "content.invalid", id="trailing-nbsp"),
        pytest.param(f"{_CURSOR},{_PADDING}{_PREV}", None, id="cut-whitespace"),
        pytest.param(f"{_CURSOR},{_PREV},{_PADDING}{_PREV}", None, id="interior-whitespace"),
        pytest.param(_CURSOR + "," + ",".join([_PREV] * 273), None, id="bare-commas"),
        pytest.param(f"{_CURSOR}, {_PREV}, {_PREV}", None, id="first-target"),
        pytest.param(f"{_PREV}, {_CURSOR}, {_PREV}", None, id="middle-target"),
        pytest.param(f"{_PREV}, {_PREV}, {_CURSOR}", None, id="last-target"),
    ],
)
@respx.mock
def test_link_retention_verdict(context: PluginContext, page: int, link: str, reason: str | None) -> None:
    headers = {"content-type": "text/html"}
    if page == 2:
        respx.get(f"https://{_IP}:443/page-1").respond(200, headers={**headers, "link": "</page-2>; rel=next"}, text="first")
    respx.get(f"https://{_IP}:443/page-{page}").respond(
        200, headers=[(b"content-type", b"text/html"), (b"link", link.encode("latin-1"))], text="last"
    )
    transform = _transform("link_header", max_pages=page)
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    if reason and reason.startswith("evidence."):
        assert result.status == "success"
        _assert_successful_calls(context, page)
        last_page = result.success_reason["metadata"]["pagination_pages"][-1]
        if reason == "evidence.audit_bound":
            assert all("value" in entry for entry in last_page["link_evidence"])
        else:
            assert {"reason": reason.replace("evidence.", "not_retained.")} in last_page["link_evidence"]
        return
    assert result.status == "error"
    message = "pagination Link header cannot be retained as exact replay evidence"
    if reason is not None and reason != "content.invalid":
        message = _LINK_MESSAGES[reason]
    assert result.reason["reason"] == "validation_failed" and result.reason["error"] == message
    if reason != "content.invalid":
        assert result.reason["code"] == (reason or "link.not_allowed")
        assert result.reason["response"]["pagination_pages"][-1]["stop"] == result.reason["code"]
    recorder: object = context.landscape
    assert isinstance(recorder, _Recorder)
    assert len(recorder.recorded) == page
    assert all(call["status"] is CallStatus.SUCCESS and call["error"] is None for call in recorder.recorded[:-1])
    last = recorder.recorded[-1]
    if reason == "not_followed.multiple_next_targets":
        assert last["response_data"].headers["link"] == link.replace("rel=next; title=x", 'rel="next"; not-retained')
    if not link.isascii():
        assert last["response_data"].headers["link"] == fingerprinting.NOT_RETAINED_NON_ASCII_HEADER_VALUE
        assert last["response_data"].transport is None
    if reason != "content.invalid":
        assert last["status"] is CallStatus.SUCCESS and last["error"] is None
    else:
        assert last["status"] is CallStatus.ERROR
        assert (last["error"].type, last["error"].reason.value) == ("MalformedResponseError", "content.invalid")


@pytest.mark.parametrize(
    ("case", "reason", "row_reason", "page"),
    [
        pytest.param(case, reason, row_reason, page, id=f"{case}-{position}")
        for case, reason, row_reason in [
            ("extract", "content.invalid", "content_extraction_failed"),
            ("record-extract", "content.invalid", "content_extraction_failed"),
            ("structure", "content.invalid", "content_extraction_failed"),
            ("records", "result.limit_exceeded", "content_extraction_failed"),
            ("json-size", "response.size_limit", "content_extraction_failed"),
            ("json-values", "result.limit_exceeded", "content_extraction_failed"),
            ("json-per-record", "result.limit_exceeded", "content_extraction_failed"),
            ("json-total", "result.limit_exceeded", "content_extraction_failed"),
            ("json-value-size", "response.size_limit", "content_extraction_failed"),
            ("json-output", "response.size_limit", "content_extraction_failed"),
            ("json-parse", "json.invalid", "content_extraction_failed"),
            ("json-duplicate-key", "json.local_limit", "content_extraction_failed"),
            ("css-records", "result.limit_exceeded", "content_extraction_failed"),
            ("css-size", "response.size_limit", "content_extraction_failed"),
            ("css-values", "result.limit_exceeded", "content_extraction_failed"),
            ("css-total", "result.limit_exceeded", "content_extraction_failed"),
            ("css-output", "response.size_limit", "content_extraction_failed"),
            ("css-serialized", "response.size_limit", "content_extraction_failed"),
            ("css-empty", "response.size_limit", "content_extraction_failed"),
            ("css-media", "content_type_not_allowed", "content_extraction_failed"),
            ("css-pagination", "content_type_not_allowed", "validation_failed"),
            ("next", "not_followed.multiple_next_targets", "validation_failed"),
            ("ambiguous-cursor", "not_followed.multiple_next_targets", "validation_failed"),
            ("unretained", "content.invalid", "validation_failed"),
            ("source-invalid-json", "json.invalid", "invalid_json"),
            ("source-invalid-link", "not_followed.multiple_next_targets", "validation_failed"),
            ("source-invalid-structure", "content.invalid", "content_extraction_failed"),
            ("source-invalid-count", "result.limit_exceeded", "content_extraction_failed"),
            ("source-invalid-css-media", "content_type_not_allowed", "content_extraction_failed"),
            ("css-link-first", "content.invalid", "content_extraction_failed"),
            ("css-link-last", "content.invalid", "content_extraction_failed"),
            ("css-link-invalid-header", "link.not_allowed", "content_extraction_failed"),
            ("missing-media", "content_type_not_allowed", "non_text_content_type"),
            ("empty-media", "media_type.invalid", "non_text_content_type"),
            ("good", None, None),
        ]
        for page, position in [(1, "first"), (2, "later")]
        # No first page can fit a one-character budget, even an empty list.
        if case != "css-empty" or page == 1
    ],
)
def test_page_call_verdict(page: int, case: str, reason: str | None, row_reason: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.plugins.clients.test_http import recorded_row

    css = case.startswith("css-") or case == "source-invalid-css-media"
    records: dict[str, object] = (
        {"selector": "li", "columns": [{"field": "name"}], "max_value_chars": 3}
        if css
        else {"records_path": ["items"], "columns": [{"field": "name", "path": ["name"]}], "max_json_chars": 64}
    )
    pagination = {"mode": "link_header"}
    if case == "css-link-invalid-header":
        records = {"selector": "a", "columns": [{"field": "url", "attribute": "href", "resolve_url": True}]}
    if case == "source-invalid-css-media":
        records["provenance_field"] = "sources"
    if case in {"css-link-first", "css-link-last"}:
        records = {
            "selector": "li",
            "max_records": 2,
            "columns": [
                {"field": "url", "selector": "a", "attribute": "href", "resolve_url": True},
                {"field": "name", "selector": "b", "required": True},
            ],
        }
    if case == "css-pagination":
        pagination = {"mode": "next_link_css", "next_link_selector": "a.next"}
    if case in {"css-values", "css-total", "json-values", "json-total", "json-per-record"}:
        selection = {"selector": "span"} if css else {"path": ["name"]}
        records["columns"] = [{"field": "name", **selection, "multiple": "all", "max_values": 1 if case.endswith("-values") else 2}]
        if case.endswith("-total"):
            records["max_total_values"] = 1
        if case == "json-per-record":
            records["max_values_per_record"] = 1
    if case == "json-value-size":
        records["max_value_chars"] = 2
    # CSS counts field + value, then JSON syntax, and even an empty list.
    output_limits = {"css-output": 6, "css-serialized": 10, "css-empty": 1, "json-output": 64}
    if case in output_limits:
        records["max_output_chars"] = output_limits[case]
    transform = WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "format": "raw",
            "response_mode": "page" if css else "json",
            "records": None if case == "css-pagination" else {"field": "items", "max_records": 1, **records},
            "pagination": pagination,
            "http": {"abuse_contact": "test@example.com", "scraping_reason": "Page verdict", "allowed_origins": ["https://example.com"]},
        }
    )
    good = b"<li>one</li>" if css else b'{"items":[{"name":"one"}]}'
    first = b"<p>first</p>" if css else b'{"items":[]}'
    if case == "css-pagination":
        first = b'<a class="next" href="/page-2">next</a>'
    elif case in {"extract", "record-extract"}:
        first = good
    refused = b'<li><a href="https://other.test/x">other</a><b>name</b></li>'
    missing = b'<li><a href="/ok">ok</a></li>'
    bodies = {
        "extract": b'{"items":[]}',
        "record-extract": b'{"items":[]}',
        "structure": b'{"items":{}}',
        "source-invalid-json": b"[",
        "source-invalid-structure": b'{"items":{}}',
        "source-invalid-count": b'{"items":[{},{}]}',
        "css-link-first": refused + missing,
        "css-link-last": missing + refused,
        "css-link-invalid-header": b'<a href="https://other.test/path">other</a>',
        "records": b'{"items":[{},{}]}',
        "json-size": json.dumps({"items": [{"name": "x" * 80}]}).encode(),
        "css-records": b"<li>one</li><li>two</li>",
        "css-size": b"<li>long</li>",
        "css-empty": b"<p>no records</p>",
    }
    if case in {"css-values", "css-total"}:
        bodies[case] = b"<li><span>a</span><span>b</span></li>"
    if case in {"json-values", "json-per-record", "json-total"}:
        bodies[case] = b'{"items":[{"name":["a","b"]}]}'
    media = {"content-type": "text/html" if css else "application/json"}
    headers = {} if case == "missing-media" else dict(media)
    if case in {"next", "source-invalid-link"}:
        headers["link"] = '</a>; rel="next", </b>; rel="next"'
    elif case == "ambiguous-cursor":
        headers["link"] = '</a?cursor=abc>; rel="next", </b>; rel="next"'
    elif case == "unretained":
        headers["link"] = '</a>; rel="foo_1 prev"'
    elif case == "css-link-invalid-header":
        headers["link"] = "</prev?cursor=abc>; rel=prev, </next>; rel=next"
    elif case in {"css-media", "css-pagination", "source-invalid-css-media"}:
        headers["content-type"] = "text/plain"
    elif case == "empty-media":
        headers["content-type"] = ";charset=utf-8"
    with recorded_row() as (ctx, factory), patch("socket.getaddrinfo", _dns), respx.mock:
        monkeypatch.setattr(ctx, "payload_store", _PayloadStore())
        monkeypatch.setattr(ctx, "rate_limit_registry", _LimiterRegistry())
        if case in {"extract", "record-extract"}:
            from elspeth.plugins.transforms.web_scrape_extraction import extract_content

            original = extract_content if case == "extract" else transform._extract_record_rows

            def fail_on_target(text: str, *args: Any, **kwargs: Any) -> object:
                if text == bodies[case].decode():
                    raise RuntimeError("extraction failed")
                return original(text, *args, **kwargs)

            if case == "extract":
                monkeypatch.setattr("elspeth.plugins.transforms.web_scrape.extract_content", fail_on_target)
            else:
                monkeypatch.setattr(transform, "_extract_record_rows", fail_on_target)
        if case in {"json-parse", "json-duplicate-key"}:
            # Admission already checks JSON. Isolate a parser failure during extraction.
            import elspeth.plugins.transforms.web_scrape_json_extraction as extractor

            original_extract = extractor._extract_json_records
            invalid = "[" if case == "json-parse" else '{"items":[],"items":[]}'

            def parse_target(document: str, config: extractor.JSONRecordsConfig, *, source_url: str) -> extractor.JSONRecordExtraction:
                return original_extract(invalid if document == good.decode() else document, config, source_url=source_url)

            monkeypatch.setattr("elspeth.plugins.transforms.web_scrape._extract_json_records", parse_target)
        if page == 2:
            respx.get(f"https://{_IP}:443/page-1").respond(200, content=first, headers={**media, "link": '</page-2>; rel="next"'})
        path = f"/page-{page}"
        if case.startswith("source-invalid-"):
            # The redirected URL is unsuitable for provenance. Page admission still takes precedence.
            long_path = "/" + "x" * 2050
            respx.get(f"https://{_IP}:443{path}").respond(302, headers={"location": long_path})
            path = long_path
        respx.get(f"https://{_IP}:443{path}").respond(200, content=bodies.get(case, good), headers=headers)
        transform.on_start(ctx)
        try:
            result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), ctx)
        finally:
            transform.close()
        calls = sorted(factory.execution.get_all_calls_for_run(ctx.run_id), key=lambda c: c.call_index)
    if case.startswith("source-invalid-"):
        # The client reserves the delivering call's index before following the redirect.
        redirect = calls.pop()
        assert redirect.call_type is CallType.HTTP_REDIRECT and redirect.status is CallStatus.SUCCESS and redirect.error_json is None
    assert len(calls) == page
    assert all(c.call_type is CallType.HTTP for c in calls)
    assert all(c.status is CallStatus.SUCCESS and c.error_json is None for c in calls[:-1])
    last = calls[-1]
    if case == "css-link-invalid-header":
        assert result.status == "error" and result.reason["refusal"] == reason
        assert last.status is CallStatus.SUCCESS and last.error_json is None
    elif case == "css-pagination" or reason == "not_followed.multiple_next_targets":
        assert result.status == "error" and result.reason is not None and result.reason["reason"] == row_reason
        assert result.reason["response"]["pagination_pages"][-1]["stop"] == result.reason["code"] == reason
        assert last.status is CallStatus.SUCCESS and last.error_json is None
    elif reason is None:
        assert result.status == "success"
        assert last.status is CallStatus.SUCCESS and last.error_json is None
    else:
        assert result.status == "error" and result.reason is not None and result.reason["reason"] == row_reason
        assert last.status is CallStatus.ERROR and last.error_json is not None
        error = json.loads(last.error_json)
        if case in {"css-link-first", "css-link-last"}:
            assert result.reason["error"] == "required record column 'name' is missing"
        if case == "json-duplicate-key":
            assert result.reason["error"] == "JSON duplicate key or parser limit"
        if reason in {"result.limit_exceeded", "response.size_limit"}:
            assert result.reason["error_type"] == "ValueError"
        family = "MalformedResponseError" if reason in {"content.invalid", "json.invalid", "media_type.invalid"} else "ResponseRefusedError"
        assert (error["type"], error["reason"]) == (family, reason)


def _record_transform(
    kind: str, *, post: bool, page: int = 1, multipart: bool = False, configured_origins: bool = True
) -> WebScrapeTransform:
    records = {"columns": [{"field": "name", "path": ["name"]}]} if kind == "json" else {"selector": "li", "columns": [{"field": "name"}]}
    return WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "format": "raw",
            "response_mode": "json" if kind == "json" else "page",
            "records": {"field": "items", "provenance_field": "sources", **records},
            "method": "POST" if post else "GET",
            "request_json_field": "body" if post and not multipart else None,
            "request_multipart_field": "parts" if multipart else None,
            "pagination": {"mode": "link_header"} if page == 2 else None,
            "http": {
                "abuse_contact": "test@example.com",
                "scraping_reason": "Record source URL",
                "allowed_origins": ["https://example.com"] if configured_origins else [],
            },
        }
    )


@pytest.mark.parametrize(
    ("url", "cause"),
    [
        ("https:///upload", "missing_hostname"),
        ("https://example.com:99999/upload", "invalid_port"),
        ("https://example.com:0/upload", "port_zero"),
        ("https://example.com/a b", "malformed_url"),
        (r"https://example.com/a\b", "malformed_url"),
        ("https://example.com/upload", None),
        ("https://example.com/" + "x" * 2050, "source"),
    ],
)
@pytest.mark.parametrize("configured_origins", [True, False])
def test_multipart_source_before_read(context: PluginContext, url: str, cause: str | None, configured_origins: bool) -> None:
    ref = "a" * 64
    part = {"name": "file", "blob_ref": ref, "filename": "data.bin", "content_type": "application/octet-stream"}
    store = Mock(spec=PayloadStore)
    store.retrieve_bounded.return_value = None
    with (
        closing(_record_transform("css", post=True, multipart=True, configured_origins=configured_origins)) as transform,
        patch("socket.getaddrinfo") as dns,
    ):
        transform.on_start(context)
        transform._payload_store = store
        result = transform.process(make_pipeline_row({"url": url, "parts": [part]}), context)
    dns.assert_not_called()
    assert result.status == "error" and result.reason is not None
    assert isinstance(context.landscape, _Recorder) and not context.landscape.recorded
    if cause is None:
        store.retrieve_bounded.assert_called_once()
        assert store.retrieve_bounded.call_args.args == (ref,)
        assert "max_request_body_bytes" in result.reason["error"]
    else:
        store.retrieve_bounded.assert_not_called()
        if cause != "source":
            assert result.reason["reason"] == "validation_failed" and result.reason["cause"] == cause
            return
        assert result.reason["reason"] == "content_extraction_failed"
        assert result.reason["error"] == "source_url must be nonempty and at most 2048 characters"


@pytest.mark.parametrize("page", [1, 2])
@pytest.mark.parametrize("case", ["long-final", "short-final"])
@pytest.mark.parametrize("kind", ["json", "css"])
@respx.mock
def test_record_source_url_refusal(context: PluginContext, page: int, case: str, kind: str) -> None:
    long_path = "/" + "x" * 2050
    request_path = "/start" if case == "long-final" else long_path
    final_path = long_path if case == "long-final" else "/results"
    media, body = ("application/json", '[{"name":"one"}]') if kind == "json" else ("text/html", "<li>one</li>")
    if page == 2:
        respx.get(f"https://{_IP}:443/first").respond(
            200, headers={"content-type": media, "link": f"<{request_path}>; rel=next"}, text=body
        )
    respx.get(f"https://{_IP}:443{request_path}").respond(302, headers={"location": final_path})
    respx.get(f"https://{_IP}:443{final_path}").respond(200, headers={"content-type": media}, text=body)
    transform = _record_transform(kind, post=False, page=page)
    transform.on_start(context)
    url = "https://example.com" + ("/first" if page == 2 else request_path)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": url, "body": {}}), context)
    _assert_successful_calls(context, page + 1)
    if case == "short-final":
        assert result.status == "success" and result.row is not None
        assert list(result.row["items"]) == [{"name": "one"}] * page
        assert result.row["sources"][-1]["name"]["source_url"] == "https://example.com/results"
        return
    assert result.status == "error"
    message = (
        "source_url must be a bounded persistence-safe HTTP URL"
        if kind == "json"
        else "source_url must be nonempty and at most 2048 characters"
    )
    expected: dict[str, object] = {"reason": "content_extraction_failed", "error_type": "ValueError", "error": message}
    if page == 2:
        pages = result.reason["response"]["pagination_pages"]
        assert [entry["stop"] for entry in pages] == ["followed", "no_next"]
        expected["response"] = {"pagination_pages": pages}
    assert result.reason == expected


@pytest.mark.parametrize("page", [1, 2], ids=["first", "later"])
@respx.mock
def test_off_origin_record_link_is_a_row_refusal(context: PluginContext, page: int) -> None:
    headers = {"content-type": "text/html"}
    if page == 2:
        respx.get(f"https://{_IP}:443/page-1").respond(200, headers={**headers, "link": "</page-2>; rel=next"}, text="first")
    respx.get(f"https://{_IP}:443/page-{page}").respond(200, headers=headers, text='<a href="https://other.test/path">other</a>')
    transform = WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "format": "text",
            "pagination": {"mode": "link_header"},
            "records": {"field": "items", "selector": "a", "columns": [{"field": "url", "attribute": "href", "resolve_url": True}]},
            "http": {"abuse_contact": "test@example.com", "scraping_reason": "Record links", "allowed_origins": ["https://example.com"]},
        }
    )
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "error"
    pages = result.reason["response"]["pagination_pages"]
    assert [entry["stop"] for entry in pages] == ["followed"] * (page - 1) + ["no_next"]
    assert result.reason == {
        "reason": "content_extraction_failed",
        "error_type": "ValueError",
        "error": "discovered link is not an approved HTTP target",
        "refusal": "link.not_allowed",
        "response": {"pagination_pages": pages},
    }
    _assert_successful_calls(context, page)


def _scrape_run(
    source: RecorderSetup, mode: RunMode, *, data: dict[str, Any], transform: WebScrapeTransform
) -> tuple[TransformResult, list[Call]]:
    run_id = source.run_id
    if mode is not RunMode.LIVE:
        run_id = source.run_lifecycle.begin_run(
            config={},
            canonical_version=CANONICAL_VERSION,
            run_id=mode.value,
            run_mode=mode,
            replay_from_run_id=source.run_id,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        ).run_id
        register_test_node(source.data_flow, run_id, source.source_node_id, node_type=NodeType.SOURCE, plugin_name="source")
    leader = leader_coordination_token(source.factory, run_id)
    session = (
        AuditedCallModeSession(
            source.factory,
            current_run_id=run_id,
            source_run_id=source.run_id,
            mode=mode,
            coordination_token=leader,
        )
        if mode is not RunMode.LIVE
        else None
    )
    register_test_node(source.data_flow, run_id, "scrape", plugin_name="web_scrape")
    _, token = source.data_flow.create_row_with_token(
        source.source_node_id,
        0,
        data,
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=leader,
    )
    state = source.execution.begin_node_state(token.token_id, "scrape", 0, data, member_token=leader.membership)
    item = claim_test_work_item(source.factory, member_token=leader.membership, token_id=state.token_id, node_id=state.node_id)
    ctx = make_context(
        run_id=run_id,
        state_id=state.state_id,
        node_id=state.node_id,
        token=make_token_info(token_id=item.token_id, row_id=item.row_id),
        coordination_token=leader,
        member_token=leader.membership,
        work_item=item,
        landscape=source.factory.plugin_audit_writer(),
    )
    ctx.call_mode_session = session
    ctx.run_mode = mode
    ctx.replay_from = source.run_id if session is not None else None
    with (
        patch.object(ctx, "payload_store", _PayloadStore()),
        patch.object(ctx, "rate_limit_registry", _LimiterRegistry()),
        closing(transform),
    ):
        transform.on_start(ctx)
        row = make_pipeline_row(data)
        result = transform.process(row, ctx)
    if session is not None:
        session.assert_complete()
    return result, sorted(source.execution.get_all_calls_for_run(run_id), key=lambda c: c.call_index)


@pytest.mark.parametrize("kind", ["json", "css"])
@pytest.mark.parametrize("case", ["post-long", "post-blocked", "post-allowed", "get-redirect"])
@pytest.mark.parametrize("target", [RunMode.LIVE, RunMode.REPLAY, RunMode.VERIFY])
def test_record_source_in_all_modes(kind: str, case: str, target: RunMode) -> None:
    post = case != "get-redirect"
    refused = case in {"post-long", "post-blocked"}
    path = "/start" if case == "post-allowed" else "/" + "x" * 2050
    data = {"url": "https://example.com" + path, "body": {}}
    ip = "127.0.0.1" if case == "post-blocked" else _IP
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]
    media, body = ("application/json", '[{"name":"one"}]') if kind == "json" else ("text/html", "<li>one</li>")
    source = make_recorder_with_run(run_id="live")
    with closing(source.db):
        for mode in (RunMode.LIVE,) if target is RunMode.LIVE else (RunMode.LIVE, target):
            with respx.mock as router, patch("socket.getaddrinfo", return_value=addresses) as dns:
                if not refused and mode is not RunMode.REPLAY:
                    if post:
                        router.post(f"https://{_IP}:443/start").respond(200, headers={"content-type": media}, text=body)
                    else:
                        router.get(f"https://{_IP}:443{path}").respond(302, headers={"location": "/results"})
                        router.get(f"https://{_IP}:443/results").respond(200, headers={"content-type": media}, text=body)
                result, calls = _scrape_run(source, mode, data=data, transform=_record_transform(kind, post=post))
                if refused and mode is not target:
                    # Seed an empty archive. The LIVE case checks the refusal independently.
                    assert not calls and not router.calls
                    continue
                if refused or mode is RunMode.REPLAY:
                    dns.assert_not_called()
                    assert not router.calls
                else:
                    assert dns.called
                    assert len(router.calls) == (1 if post else 2)
            if refused:
                assert calls == []
                assert result.status == "error"
                message = (
                    "source_url must be a bounded persistence-safe HTTP URL"
                    if kind == "json"
                    else "source_url must be nonempty and at most 2048 characters"
                )
                assert result.reason == {"reason": "content_extraction_failed", "error_type": "ValueError", "error": message}
                continue
            assert result.status == "success" and result.row is not None
            assert result.row["sources"][0]["name"]["source_url"] == (data["url"] if post else "https://example.com/results")
            assert [c.call_type for c in calls] == ([CallType.HTTP] if post else [CallType.HTTP, CallType.HTTP_REDIRECT])
            assert all(c.status is CallStatus.SUCCESS for c in calls)
            if mode is RunMode.LIVE:
                request = source.execution.get_call_request_data(calls[0].call_id)
                assert request.data is not None and request.data["resolved_ip"] == _IP


@pytest.mark.parametrize("port", ["", ":443"])
def test_post_logical_url_live_and_replay(port: str) -> None:
    data = {"url": f"https://example.com{port}/start", "body": {}}
    source = make_recorder_with_run(run_id="live")
    with closing(source.db):
        with respx.mock, patch("socket.getaddrinfo", _dns):
            respx.post(f"https://{_IP}:443/start").respond(200, headers={"content-type": "text/html"}, text="<li>one</li>")
            live, recorded = _scrape_run(source, RunMode.LIVE, data=data, transform=_record_transform("css", post=True))
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("replay DNS")),
            patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("replay HTTP")),
        ):
            replayed, restored = _scrape_run(source, RunMode.REPLAY, data=data, transform=_record_transform("css", post=True))
    assert [call.source_call_id for call in restored] == [call.call_id for call in recorded]
    for result in (live, replayed):
        assert result.status == "success" and result.row["sources"][0]["name"]["source_url"] == data["url"]


@pytest.mark.parametrize("page", [1, 2])
def test_css_non_html_is_a_successful_delivery_live_and_replayed(page: int) -> None:
    data = {"url": "https://example.com/page-1"}
    source = make_recorder_with_run(run_id="live")
    with closing(source.db):
        with respx.mock, patch("socket.getaddrinfo", _dns):
            if page == 2:
                respx.get(f"https://{_IP}:443/page-1").respond(
                    200, headers={"content-type": "text/html"}, text='<a class="next" href="/page-2">next</a>'
                )
            respx.get(f"https://{_IP}:443/page-{page}").respond(200, headers={"content-type": "text/plain"}, text="admitted")
            live, recorded = _scrape_run(source, RunMode.LIVE, data=data, transform=_transform("next_link_css"))
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("replay DNS")),
            patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("replay HTTP")),
        ):
            replayed, restored = _scrape_run(source, RunMode.REPLAY, data=data, transform=_transform("next_link_css"))
    assert [entry.source_call_id for entry in restored] == [entry.call_id for entry in recorded]
    for result, calls in ((live, recorded), (replayed, restored)):
        assert len(calls) == page
        assert all(entry.status is CallStatus.SUCCESS and entry.error_json is None for entry in calls)
        assert result.status == "error" and result.reason["code"] == "content_type_not_allowed"
        pages = result.reason["response"]["pagination_pages"]
        assert [entry["stop"] for entry in pages] == ["followed"] * (page - 1) + ["content_type_not_allowed"]


@pytest.mark.parametrize(
    ("link", "reason"),
    [("broken", "content.invalid"), ("a" * (LINK_PARSE_CAP + 1), "not_retained.audit_bound")],
    ids=["grammar", "limit"],
)
@respx.mock
def test_css_records_incidental_link_verdict(context: PluginContext, link: str, reason: str) -> None:
    respx.get(f"https://{_IP}:443/start").respond(200, headers={"content-type": "text/html", "link": link}, text="done")
    with closing(_transform("next_link_css")) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
    assert result.status == "success"
    [page] = result.success_reason["metadata"]["pagination_pages"]
    assert page["stop"] == "no_next" and page["link_evidence"] == [{"reason": reason}]
    _assert_successful_calls(context, 1)


@pytest.mark.parametrize("multiple_next", [False, True], ids=["redirect", "multiple-next"])
def test_replay_page_classification(multiple_next: bool) -> None:
    data = {"url": "https://example.com/start"}
    source = make_recorder_with_run(run_id="live")
    with closing(source.db):
        with respx.mock, patch("socket.getaddrinfo", _dns):
            headers = {"content-type": "text/html"}
            if multiple_next:
                respx.get(f"https://{_IP}:443/start").respond(
                    200, headers={**headers, "link": "</a>; rel=next, </b>; rel=next"}, text="ambiguous"
                )
            else:
                respx.get(f"https://{_IP}:443/start").respond(302, headers={"location": "/search/results"})
                respx.get(f"https://{_IP}:443/search/results").respond(200, headers={**headers, "link": "<more>; rel=next"}, text="first")
                respx.get(f"https://{_IP}:443/search/more").respond(200, headers=headers, text="second")
            live, recorded = _scrape_run(source, RunMode.LIVE, data=data, transform=_transform("link_header"))
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("replay DNS")),
            patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("replay HTTP")),
        ):
            replayed, restored = _scrape_run(source, RunMode.REPLAY, data=data, transform=_transform("link_header"))
    assert [c.source_call_id for c in restored] == [c.call_id for c in recorded]
    for result, calls in ((live, recorded), (replayed, restored)):
        if multiple_next:
            assert result.status == "error" and result.reason is not None and result.reason["reason"] == "validation_failed"
            [call] = calls
            assert call.status is CallStatus.SUCCESS and call.error_json is None
            [page] = result.reason["response"]["pagination_pages"]
            assert page["stop"] == result.reason["code"] == "not_followed.multiple_next_targets"
        else:
            assert [c.call_type for c in calls] == [CallType.HTTP, CallType.HTTP_REDIRECT, CallType.HTTP]
            assert all(c.status is CallStatus.SUCCESS for c in calls)
            assert result.status == "success" and result.row is not None and result.row["content"] == "first second"
            assert result.success_reason is not None
            pages = result.success_reason["metadata"]["pagination_pages"]
            assert [p["final_url"] for p in pages] == ["https://example.com/search/results", "https://example.com/search/more"]
            assert pages[0]["selected_next_url"] == pages[1]["request_url"]


@respx.mock
def test_discovery_uses_final_hostname_after_redirect(context: PluginContext) -> None:
    respx.get(f"https://{_IP}:443/start").respond(302, headers={"location": "/search/results"})
    respx.get(f"https://{_IP}:443/search/results").respond(
        200, headers={"content-type": "text/html", "link": '<more>; rel="next"'}, text="first"
    )
    respx.get(f"https://{_IP}:443/search/more").respond(200, headers={"content-type": "text/html"}, text="second")
    transform = _transform("link_header")
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
    assert result.status == "success" and result.row is not None
    assert result.row["fetch_url_final"] == "https://example.com/search/more"
    _assert_successful_calls(context, 3)


@pytest.mark.parametrize("limit", ["max_total_content_chars", "max_total_records"])
@respx.mock
def test_cumulative_output_limits_keep_calls_successful(context: PluginContext, limit: str) -> None:
    for number in (1, 2):
        headers = {"content-type": "text/html"}
        if number == 1:
            headers["link"] = '</page-2>; rel="next"'
        respx.get(f"https://{_IP}:443/page-{number}").respond(200, headers=headers, text="<li>X</li>")
    transform = WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "format": "text",
            "records": {"field": "items", "selector": "li", "columns": [{"field": "name"}]},
            "pagination": {"mode": "link_header", limit: 1},
            "http": {
                "abuse_contact": "test@example.com",
                "scraping_reason": "Aggregate limits",
                "allowed_origins": ["https://example.com"],
            },
        }
    )
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "error" and result.reason is not None and result.reason["reason"] == "pagination_limit_exceeded"
    assert [page["stop"] for page in result.reason["response"]["pagination_pages"]] == ["followed", "no_next"]
    _assert_successful_calls(context, 2)


@respx.mock
def test_json_records_are_extracted_with_aligned_provenance_across_pages(context: PluginContext) -> None:
    respx.get(f"https://{_IP}:443/page-1").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "application/json", "link": '</page-2>; rel="next"'},
            json={"results": [{"name": "Agency One"}]},
        )
    )
    respx.get(f"https://{_IP}:443/page-2").mock(
        return_value=httpx.Response(200, headers={"content-type": "application/json"}, json={"results": [{"name": "Agency Two"}]})
    )
    transform = WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "format": "raw",
            "response_mode": "json",
            "records": {
                "field": "candidates",
                "provenance_field": "candidate_sources",
                "records_path": ["results"],
                "columns": [{"field": "name", "path": ["name"], "required": True}],
            },
            "pagination": {"mode": "link_header"},
            "http": {"abuse_contact": "test@example.com", "scraping_reason": "JSON test", "allowed_origins": ["https://example.com"]},
        }
    )
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "success"
    assert [record["name"] for record in result.row["candidates"]] == ["Agency One", "Agency Two"]
    assert [source["name"]["source_url"] for source in result.row["candidate_sources"]] == [
        "https://example.com/page-1",
        "https://example.com/page-2",
    ]
    assert result.row.contract.get_field("candidates").required
    assert result.row.contract.get_field("candidate_sources").required
    assert context.landscape.count == 2
    assert json.loads(result.row["content"]) == [
        {"results": [{"name": "Agency One"}]},
        {"results": [{"name": "Agency Two"}]},
    ]


@pytest.mark.parametrize(
    ("headers", "content"),
    [({"content-type": "text/html; charset=utf-8"}, b"\xff"), ({"content-type": "text/plain"}, b"second")],
)
@respx.mock
def test_response_policy_admits_every_pagination_page(context: PluginContext, headers: dict[str, str], content: bytes) -> None:
    respx.get(f"https://{_IP}:443/page-1").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html", "link": '</page-2>; rel="next"'}, text="first")
    )
    respx.get(f"https://{_IP}:443/page-2").mock(return_value=httpx.Response(200, headers=headers, content=content))
    transform = WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "accepted_mime_types": ["text/html"],
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "pagination": {"mode": "link_header"},
            "http": {"abuse_contact": "test@example.com", "scraping_reason": "Response test", "allowed_origins": ["https://example.com"]},
        }
    )
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "error"
    recorder: object = context.landscape
    assert isinstance(recorder, _Recorder)
    first, second = recorder.recorded
    assert first["status"] is CallStatus.SUCCESS
    assert second["status"] is CallStatus.ERROR
    expected = ("MalformedResponseError", "content.invalid") if content == b"\xff" else ("ResponseRefusedError", "content_type_not_allowed")
    assert (second["error"].type, second["error"].reason.value) == expected
    first_page, last_page = result.reason["response"]["pagination_pages"]
    assert first_page["stop"] == "followed"
    assert last_page["stop"] == result.reason["code"] == expected[1]


@pytest.mark.parametrize("mode", ["json", "xml"])
@pytest.mark.parametrize("page_count", [1, 2])
@respx.mock
def test_strict_paginated_documents_keep_valid_envelope_and_semantics(context: PluginContext, mode: str, page_count: int) -> None:
    from elspeth.contracts.plugin_semantics import ContentKind, SemanticValueType, TextFraming

    documents = (
        ['{"name":"One"}', '{"name":"Two"}']
        if mode == "json"
        else [
            '<?xml version="1.0"?><entry>One &amp; Two</entry>',
            "<entry>Three</entry>",
        ]
    )
    for page in range(page_count):
        headers = {"content-type": f"application/{mode}"}
        if page + 1 < page_count:
            headers["link"] = f'</page-{page + 2}>; rel="next"'
        respx.get(f"https://{_IP}:443/page-{page + 1}").mock(return_value=httpx.Response(200, headers=headers, text=documents[page]))
    transform = WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "format": "raw",
            "response_mode": mode,
            "pagination": {"mode": "link_header"},
            "http": {
                "abuse_contact": "test@example.com",
                "scraping_reason": "Strict pagination",
                "allowed_origins": ["https://example.com"],
            },
        }
    )
    transform.on_start(context)
    with patch("socket.getaddrinfo", _dns):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "success"
    content = result.row["content"]
    if mode == "json":
        assert json.loads(content) == [json.loads(document) for document in documents[:page_count]]
    else:
        root = ElementTree.fromstring(content)
        assert root.tag == "pages"
        assert [page.text for page in root] == documents[:page_count]
    facts = transform.output_semantics().fields[0]
    assert facts.content_kind is ContentKind.UNKNOWN
    assert facts.value_type is SemanticValueType.STR
    assert facts.text_framing is TextFraming.UNCONSTRAINED


def test_link_header_merged_representation_must_fit_audit_budget() -> None:
    next_link = "<https://example.com/" + "a" * 2014 + '>; rel="next"'
    previous_link = "<https://example.com/" + "b" * 2014 + '>; rel="prev"'
    assert len(next_link) == len(previous_link) == 2048
    response = httpx.Response(200, headers=[("Link", next_link), ("Link", previous_link)])
    outcome = discover_next_url(
        response, "https://example.com/", PaginationConfig(mode="link_header"), audit_policy=HTTPAuditPolicy.GENERIC
    )
    assert isinstance(outcome, Follow)
    assert not web_scrape_pagination.response_links(response, HTTPAuditPolicy.GENERIC).exact
    assert web_scrape_pagination.response_links(response, HTTPAuditPolicy.GENERIC).evidence == (
        fingerprinting.Retained(next_link),
        fingerprinting.Retained(previous_link),
    )


@pytest.mark.parametrize(
    ("bad", "good"),
    [
        ("</%GG>; rel=next", "</%2F>; rel=next"),
        ("<//[V1.a^]/>; rel=next", "<//[V1.a]/>; rel=next"),
        ("<a b>; rel=next", "<a%20b>; rel=next"),
        ("</[x]>; rel=next", "</%5Bx%5D>; rel=next"),
        ('</n>; rel="https://x/[a]"', '</n>; rel="https://x/a"'),
        ('</n>; rel=" "', '</n>; rel="next"'),
        ('</n>; rel=" next "', '</n>; rel="prev  next"'),
        ('</n>; rel="next', '</n>; rel="next"'),
        ("</n>; title=x", "</n>; rel=prev; title=x"),
        ("</n>; rel=prev\x7f", "</n>; rel=prev"),
        (" </n>; rel=next", "</n>; rel=next"),
        ("<//host:x/>; rel=next", "<//host:80/>; rel=next"),
        ("<//[::x]/>; rel=next", "<//[::1]/>; rel=next"),
        ("</n>; rel=next junk", "</n>; rel=next"),
        ("</n; rel=next", "</n>; rel=next"),
        ("<1:a>; rel=next", "<a:b>; rel=next"),
        ('</n>; rel=next; anchor="a b', '</n>; rel=next; anchor="a%20b"'),
        ('</n>; rel=next; rev="bad_rel', '</n>; rel=next; rev="prev next"'),
        ('</n>; rel=next; media="screen', '</n>; rel=next; media="screen"'),
        ('</n>; rel=next; type="text/html;foo=x', '</n>; rel=next; type="text/html"'),
    ],
)
def test_link_grammar_w6(bad: str, good: str) -> None:
    from elspeth.plugins.infrastructure.clients.http import ResponseParse

    with pytest.raises(LinkGrammarError):
        parse_link_header(bad)
    assert len(parse_link_header(good).values) == 1
    with closing(_transform("link_header")) as transform:
        for value, expected in [(bad, MalformedResponseReason.CONTENT_INVALID), (good, None)]:
            response = httpx.Response(
                200,
                headers={"link": value, "content-type": "text/html"},
                text="body",
                extensions={LOGICAL_URL_EXTENSION: "https://example.com/"},
            )
            assert ResponseParse(transform._admit_content).classify(response) is expected


@pytest.mark.parametrize(
    "parameter",
    [
        pytest.param(r'media="screen \\61nd (color)"', id="escaped-media"),
        "hreflang=en-a-foo-a-bar",
        "hreflang=en_US",
        "title*=UTF-8'en'%GG",
        "title",
        'anchor="a b"',
        'rev="bad_rel"',
        'type="text/html;foo=x"',
        "title*",
        "media",
        "hreflang",
    ],
)
def test_opaque_link_parameter(parameter: str) -> None:
    link = f"</p>; rel=prev; {parameter}, </n>; rel=next"
    response = httpx.Response(
        200, headers={"link": link, "content-type": "text/plain"}, content=b"ok", extensions={LOGICAL_URL_EXTENSION: "https://example.com/"}
    )
    with closing(_transform("link_header")) as transform:
        page = transform._admit_content(response)
    assert isinstance(page.outcome, Follow) and page.outcome.url == "https://example.com/n"
    assert web_scrape_pagination.page_link_evidence(response, HTTPAuditPolicy.GENERIC) == (
        fingerprinting.NotRetained(fingerprinting.LinkRetention.LINK_PARAMETERS),
        fingerprinting.Retained("</n>; rel=next"),
    )


@pytest.mark.parametrize("code", [204, 205, 206, 200])
def test_complete_page_owner(code: int) -> None:
    from elspeth.plugins.infrastructure.clients.http import ResponseParse, _response_verdict
    from elspeth.plugins.infrastructure.clients.response_text import ResponseAdmissionError

    response = httpx.Response(
        code,
        headers={"content-type": "text/plain;charset=utf-8"},
        content=b"\xff" if code == 200 else b"",
        extensions={LOGICAL_URL_EXTENSION: "https://example.com/"},
    )
    with closing(_transform("link_header")) as transform:
        parse = ResponseParse(transform._admit_content)
        status, error, crash = _response_verdict(response, parse.classify, policy=HTTPAuditPolicy.GENERIC)
        assert status is CallStatus.ERROR and error is not None and crash is None
        assert error.status_code == code
        if code == 200:
            assert error.reason is MalformedResponseReason.CONTENT_INVALID
        else:
            assert error.reason is None and "reason" not in error.to_dict()
            with pytest.raises(ResponseAdmissionError, match="unaccepted_status"):
                parse(response)


def test_link_cpu_cap() -> None:
    assert parse_link_header("," * LINK_PARSE_CAP).values == ()
    with pytest.raises(LinkParseLimit):
        parse_link_header("!" * (LINK_PARSE_CAP + 1))
    response = httpx.Response(200, headers={"link": "!" * (LINK_PARSE_CAP + 1)})
    outcome = discover_next_url(
        response, "https://example.com/", PaginationConfig(mode="link_header"), audit_policy=HTTPAuditPolicy.GENERIC
    )
    assert isinstance(outcome, Stop) and outcome.reason is ResponseRefusedReason.NOT_RETAINED_AUDIT_BOUND


@pytest.mark.parametrize(
    ("limited", "control", "limit"),
    [
        ("</" + "x" * 4096 + ">; rel=next", "</x>; rel=next", "AUDIT_BOUND"),
        ("</x>; rel=version-history", "</x>; rel=prev", "LINK_RELATION"),
        ("</x>; rel=prev; title=x", "</x>; rel=prev", "LINK_PARAMETERS"),
        ("</x>;\trel=prev", "</x>; rel=prev", "LINK_WHITESPACE"),
        ("</x?cursor=x>; rel=prev", "</x?page=2>; rel=prev", "CAPABILITY_QUERY"),
        ("</x?" + "&".join(["x=1"] * 257) + ">; rel=prev", "</x?" + "&".join(["x=1"] * 256) + ">; rel=prev", "QUERY_FIELDS"),
        ("</x?=2>; rel=prev", "</x?a=2>; rel=prev", "EMPTY_QUERY_KEY"),
        ("<//user@example.com/x>; rel=prev", "</x?q=a%20b,c>; rel=prev", "REPLAY_UNSAFE"),
    ],
)
def test_per_value_retention(context: PluginContext, limited: str, control: str, limit: str) -> None:
    link = limited + ", " + control
    verdict, kept = fingerprinting.assess_links(link).evidence
    assert isinstance(verdict, fingerprinting.NotRetained) and verdict.limit.name == limit
    assert kept == fingerprinting.Retained(control)
    with respx.mock as router, closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        router.get(f"https://{_IP}:443/start").respond(200, headers={"content-type": "text/html", "link": link}, text="first")
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
    _assert_successful_calls(context, 1)
    if limit == "AUDIT_BOUND":
        # Both values are next targets. The traversal stop is distinct from the retention limit.
        assert result.status == "error"
        [page] = result.reason["response"]["pagination_pages"]
        assert page["stop"] == result.reason["code"] == "not_followed.multiple_next_targets"
    else:
        assert result.status == "success"
        [page] = result.success_reason["metadata"]["pagination_pages"]
        assert page["stop"] == "no_next"
    assert page["link_evidence"] == [{"reason": f"not_retained.{limit.lower()}"}, {"value": control}]


@pytest.mark.parametrize(
    ("media", "body", "limit", "reason"),
    [
        pytest.param("text/plain", b"", 10, ResponseRefusedReason.EMPTY_BODY_NOT_EXTRACTABLE, id="R108-empty"),
        pytest.param(None, b"x", 10, ResponseRefusedReason.CONTENT_TYPE_NOT_ALLOWED, id="R125-missing"),
        pytest.param("application/json", b'{"x":1,"x":2}', 100, ResponseRefusedReason.JSON_LIMIT, id="R151-duplicate"),
        pytest.param("application/json", b"1" * 5000, 6000, ResponseRefusedReason.JSON_LIMIT, id="R151-integer"),
        pytest.param("text/plain", b"\xff", 10, ResponseRefusedReason.DEFAULT_CHARSET, id="D61-default"),
        pytest.param("text/plain;charset=" + "x" * 41, b"x", 10, MalformedResponseReason.CHARSET_LABEL_INVALID, id="D46-long"),
        pytest.param(
            "text/plain;charset=shift" + "-" * 40 + "jis", b"x", 10, MalformedResponseReason.CHARSET_LABEL_INVALID, id="D48-normalized"
        ),
        pytest.param("application/json;charset=iso-8859-1", b'"\xe9"', 10, MalformedResponseReason.CONTENT_INVALID, id="D57-encoding"),
        pytest.param("text/plain", b"xx", 1, ResponseRefusedReason.SIZE_LIMIT, id="size-control"),
    ],
)
def test_admission_owner(media: str | None, body: bytes, limit: int, reason: ResponseRefusedReason | MalformedResponseReason) -> None:
    from elspeth.plugins.infrastructure.clients.http import ResponseParse, _response_verdict

    response = httpx.Response(
        200,
        headers={} if media is None else {"content-type": media},
        content=body,
        extensions={LOGICAL_URL_EXTENSION: "https://example.com/"},
    )
    with closing(
        WebScrapeTransform(
            {
                "schema": {"mode": "observed"},
                "url_field": "url",
                "content_field": "content",
                "fingerprint_field": "fingerprint",
                "format": "raw",
                "response_mode": "json" if media and media.startswith("application/json") else "page",
                "http": {"abuse_contact": "test@example.com", "scraping_reason": "Admission test", "max_decoded_body_bytes": limit},
            }
        )
    ) as transform:
        parse = ResponseParse(transform._admit_content)
        status, error, crash = _response_verdict(response, parse.classify, policy=HTTPAuditPolicy.GENERIC)
    assert status is CallStatus.ERROR and error is not None and crash is None
    assert error.status_code == 200 and error.reason is reason
    assert error.to_dict()["reason"] == reason.value


def test_future_host_with_query() -> None:
    future, plain = fingerprinting.assess_links("<//[V1.a]/?cursor=x>; rel=next, <//example.com/?cursor=x>; rel=prev").evidence
    assert future == fingerprinting.NotRetained(fingerprinting.LinkRetention.REPLAY_UNSAFE)
    assert plain == fingerprinting.NotRetained(fingerprinting.LinkRetention.CAPABILITY_QUERY)


def test_only_previous_link() -> None:
    response = httpx.Response(200, headers={"link": "</p>; rel=prev; rel=next"})
    assert (
        discover_next_url(response, "https://example.com/", PaginationConfig(mode="link_header"), audit_policy=HTTPAuditPolicy.GENERIC)
        == NoNext()
    )


@pytest.mark.parametrize(
    ("media", "body", "accepted"),
    [
        (b"text/html; x=\xe9; charset=iso-8859-1", b"caf\xe9", False),
        (b"text/html; charset=utf-8", b"caf\xe9", False),
        (b"text/html; charset=utf-8", "café".encode(), True),
        (b"text/html;charset=utf-8;", "café".encode(), True),
        (b'text/html; ; x="\xff";charset=utf-8', "café".encode(), True),
        (b"text/\xff", b"bad", False),
    ],
)
@respx.mock
def test_strict_page_text(context: PluginContext, media: bytes, body: bytes, accepted: bool) -> None:
    respx.get(f"https://{_IP}:443/start").mock(return_value=httpx.Response(200, headers=[(b"content-type", media)], content=body))
    with closing(_transform("link_header")) as transform, patch("socket.getaddrinfo", _dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/start"}), context)
    assert isinstance(context.landscape, _Recorder)
    [call] = context.landscape.recorded
    if accepted:
        assert result.status == "success" and result.row["content"] == "café"
        assert call["status"] is CallStatus.SUCCESS
    else:
        assert result.status == "error" and result.row is None
        expected = (
            MalformedResponseReason.CONTENT_INVALID if media == b"text/html; charset=utf-8" else MalformedResponseReason.MEDIA_TYPE_INVALID
        )
        assert call["status"] is CallStatus.ERROR and call["error"].reason is expected
