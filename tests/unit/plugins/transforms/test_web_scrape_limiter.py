"""Row-level behavior at HTTP rate-limiter admission."""

import time
from contextlib import closing
from unittest.mock import Mock, patch

import httpx
import pytest
import respx

from elspeth.contracts import CallStatus
from elspeth.contracts.contexts import LimiterProtocol
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.rate_limit.registry import RateLimitRegistry
from elspeth.plugins.transforms.blob_fetch import BlobFetch
from elspeth.plugins.transforms.web_scrape import WebScrapeTransform
from elspeth.plugins.transforms.web_scrape_errors import NetworkError, RateLimitError
from elspeth.testing import make_pipeline_row
from tests.fixtures.landscape import make_recorder_with_run
from tests.unit.plugins.transforms import test_blob_fetch as blob
from tests.unit.plugins.transforms import test_web_scrape_pagination as web

context = web.context


def _install_limiter(ctx: PluginContext) -> Mock:
    registry = Mock(spec=RateLimitRegistry)
    limiter = Mock(spec=LimiterProtocol)
    registry.get_limiter.return_value = limiter
    ctx.rate_limit_registry = registry
    return limiter


@pytest.mark.parametrize(
    ("service", "page", "method"),
    [("web_scrape", 1, "GET"), ("web_scrape", 2, "GET"), ("web_scrape", 1, "POST"), ("blob_fetch", 1, "GET")],
)
@respx.mock
def test_limiter_refusal_is_terminal_and_keeps_only_delivered_pages(context: PluginContext, service: str, page: int, method: str) -> None:
    limiter = _install_limiter(context)
    limiter.acquire.side_effect = [None] * (page - 1) + [LimiterWaitExceeded(service, 1.25)]
    store = blob._PayloadStoreFake()
    context.payload_store = store
    data: dict[str, object] = {"url": "https://example.com/first"}
    transform: BlobFetch | WebScrapeTransform
    if method == "POST":
        transform = web._record_transform("css", post=True)
        data["body"] = {}
    elif service == "blob_fetch":
        transform = BlobFetch(blob._config())
    else:
        transform = web._transform("link_header")
    if page == 2:
        respx.get().respond(200, headers={"content-type": "text/html", "link": "</next>; rel=next"}, text="first")
    with closing(transform), patch("socket.getaddrinfo", web._dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row(data), context)
    assert result.status == "error" and not result.retryable
    reason = result.reason
    assert reason["reason"] == "limiter_wait_exceeded"
    assert reason["service"] == service and reason["wait_budget_seconds"] == 1.25
    assert reason["request_sent"] is False and reason["refusal_category"] == "rate_limiter"
    assert "limiter_wait_ms" not in reason
    assert len(respx.calls) == page - 1 and store.stored_payloads == []
    if page == 1:
        assert "response" not in reason
    else:
        [first] = reason["response"]["pagination_pages"]
        assert first["stop"] == "followed" and first["response_ref"] == "response-ref-1"
    assert isinstance(context.landscape, web._Recorder)
    assert [call["status"] for call in context.landscape.recorded] == [CallStatus.SUCCESS] * (page - 1) + [CallStatus.ERROR]
    refused = context.landscape.recorded[-1]
    assert refused["latency_ms"] is None and refused["limiter_wait_ms"] >= 0


@pytest.mark.parametrize("page", [1, 2])
def test_refused_page_replays_archived_wait_and_verifies_live(page: int) -> None:
    source = make_recorder_with_run(run_id="live")
    data = {"url": "https://example.com/first"}
    limiter = Mock(spec=LimiterProtocol)
    with closing(source.db), patch.object(web._LimiterRegistry, "get_limiter", return_value=limiter):
        for mode in (RunMode.LIVE, RunMode.REPLAY, RunMode.VERIFY):
            limiter.acquire.reset_mock()
            if mode is RunMode.REPLAY:
                limiter.acquire.side_effect = AssertionError("replay attempted acquisition")
            else:
                limiter.acquire.side_effect = [None] * (page - 1) + [LimiterWaitExceeded("web_scrape", 1.25)]
            with respx.mock as router, patch("socket.getaddrinfo", side_effect=web._dns) as dns:
                if page == 2 and mode is not RunMode.REPLAY:
                    router.get().respond(200, headers={"content-type": "text/html", "link": "</next>; rel=next"}, text="first")
                result, calls = web._scrape_run(source, mode, data=data, transform=web._transform("link_header"))
            assert result.status == "error" and result.reason["reason"] == "limiter_wait_exceeded"
            assert len(calls) == page and calls[-1].status is CallStatus.ERROR
            assert calls[-1].latency_ms is None and calls[-1].limiter_wait_ms is not None
            if mode is RunMode.LIVE:
                reason, archived = result.reason, calls
            else:
                assert result.reason == reason
            if mode is RunMode.REPLAY:
                dns.assert_not_called()
                assert [call.source_call_id for call in calls] == [call.call_id for call in archived]
                assert [call.limiter_wait_ms for call in calls] == [call.limiter_wait_ms for call in archived]
            else:
                assert limiter.acquire.call_count == page


@pytest.mark.parametrize(("processing", "last"), [(1.0, "ok"), (6.0, "ok"), (1.0, "429"), (1.0, "connection")])
@respx.mock
def test_only_non_queue_time_consumes_pagination_budget(context: PluginContext, processing: float, last: str) -> None:
    now = 0.0

    def acquire() -> None:
        nonlocal now
        now += 90.0

    def serve(request: httpx.Request) -> httpx.Response:
        nonlocal now
        now += processing
        headers = {"content-type": "text/html"}
        if request.url.path == "/first":
            headers["link"] = "</next>; rel=next"
        elif last == "429":
            return httpx.Response(429)
        elif last == "connection":
            raise httpx.ConnectError("connection failed")
        return httpx.Response(200, headers=headers, text="ok")

    limiter = _install_limiter(context)
    limiter.acquire.side_effect = acquire
    route = respx.get().mock(side_effect=serve)
    with (
        closing(web._transform("link_header", max_elapsed_seconds=10.0)) as transform,
        patch("socket.getaddrinfo", web._dns),
        patch.object(time, "monotonic", lambda: now),
    ):
        transform.on_start(context)
        row = make_pipeline_row({"url": "https://example.com/first"})
        if last != "ok":
            with pytest.raises(RateLimitError if last == "429" else NetworkError) as retry:
                transform.process(row, context)
            assert retry.value.retryable and route.call_count == 2
            return
        result = transform.process(row, context)
    assert route.call_count == 2
    if processing == 1.0:
        assert result.status == "success"
        assert result.row["content"] == "ok ok"
    else:
        assert result.status == "error" and result.reason["reason"] == "pagination_limit_exceeded"
