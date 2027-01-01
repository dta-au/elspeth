"""HTTP status decides whether the service can be tried again."""

from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from unittest.mock import patch

import httpx
import pytest
import respx

from elspeth.contracts.config.runtime import RuntimeRetryConfig
from elspeth.contracts.errors import MaxRetriesExceeded
from elspeth.engine.retry import RetryManager, is_transient_error
from elspeth.plugins.infrastructure.clients.retrieval.base import RetrievalError
from elspeth.plugins.transforms.azure.content_safety import AzureContentSafety
from elspeth.plugins.transforms.azure.prompt_shield import AzurePromptShield
from elspeth.plugins.transforms.blob_fetch import BlobFetch
from elspeth.plugins.transforms.web_scrape import WebScrapeTransform
from elspeth.plugins.transforms.web_scrape_errors import RateLimitError
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context
from tests.fixtures.mock_audit import mock_audit_authority, mock_item_audit_authority
from tests.unit.plugins.clients.test_http import recorded_row
from tests.unit.plugins.infrastructure.clients.retrieval.test_azure_search import _provider
from tests.unit.plugins.transforms.azure.test_document_intelligence import OP, _row, _t_for_lro
from tests.unit.plugins.transforms.test_blob_fetch import _config
from tests.unit.plugins.transforms.test_web_scrape import (
    _make_basic_transform_options,
    _make_post_transform,
    _mock_getaddrinfo,
    _PayloadStoreFake,
    _RateLimitRegistryFake,
)
from tests.unit.plugins.transforms.test_web_scrape_pagination import _transform


@dataclass(frozen=True)
class WireBytes(httpx.SyncByteStream):
    """Leave decoding to the audited client, including malformed gzip."""

    body: bytes

    def __iter__(self) -> Iterator[bytes]:
        yield self.body


@dataclass(frozen=True)
class Answer:
    status: int
    body: bytes
    media: str = "application/json"
    gzip: bool = False
    retry_after: str | None = None

    def response(self) -> httpx.Response:
        headers = {"content-type": self.media}
        if self.gzip:
            headers["content-encoding"] = "gzip"
        if self.retry_after is not None:
            headers["retry-after"] = self.retry_after
        return httpx.Response(self.status, headers=headers, stream=WireBytes(self.body))


BROKEN = Answer(429, b"not gzip", gzip=True)
FINAL = [
    Answer(400, b'{"error":{"code":"x"}}'),
    Answer(200, b"not gzip", gzip=True),
    Answer(503, b"not gzip", gzip=True),
]
ANSWERS = [
    Answer(429, b'{"error":{"code":"429","message":"Rate limit is exceeded"}}'),
    Answer(429, b'{"oops":"the hamster is tired"}'),
    Answer(429, b'{"error":{"code":"429"}}', retry_after="120"),
    Answer(429, b"<html>slow down</html>", "text/html"),
    Answer(429, b'{"error":'),
    BROKEN,
    Answer(429, b"not gzip", gzip=True, retry_after="120"),
    Answer(429, b""),
    *FINAL,
    None,
]


@pytest.fixture
def network() -> Iterator[respx.MockRouter]:
    with respx.mock() as router, patch("socket.getaddrinfo", _mock_getaddrinfo()):
        yield router


def _script(answer: Answer | None, success: httpx.Response) -> list[httpx.Response]:
    return ([] if answer is None else [answer.response() for _ in range(5)]) + [success]


def _retry[T](operation: Callable[[], T]) -> T:
    with patch("elspeth.engine.retry.time.sleep"):
        return RetryManager(RuntimeRetryConfig.default()).execute_with_retry(
            operation, is_retryable=is_transient_error, check_coordination_latch=None
        )


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("service", ["content_safety", "prompt_shield"])
def test_safety_retries_busy_field(network: respx.MockRouter, service: str, answer: Answer | None) -> None:
    options = {"endpoint": "https://test.cognitiveservices.azure.com", "api_key": "k", "fields": ["t"], "schema": {"mode": "observed"}}
    if service == "content_safety":
        transform = AzureContentSafety({**options, "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 0}})
        good = {"categoriesAnalysis": [{"category": name, "severity": 0} for name in ("Hate", "Violence", "Sexual", "SelfHarm")]}
    else:
        transform = AzurePromptShield(options)
        good = {"userPromptAnalysis": {"attackDetected": False}, "documentsAnalysis": [{"attackDetected": False}]}
    route = network.post().mock(side_effect=_script(answer, httpx.Response(200, json=good)))
    ctx = make_context()
    with closing(transform), patch.object(transform._capacity_retry_shutdown, "wait", return_value=False) as wait:
        transform.on_start(ctx)
        result = transform._process_single_with_state(make_pipeline_row({"t": "x", "id": 1}), "state-1", ctx=ctx)
    assert route.call_count == (6 if answer is not None and answer.status == 429 else 1)
    assert wait.call_count == route.call_count - 1
    assert result.status == ("error" if answer in FINAL else "success")
    if answer in FINAL:
        assert result.retryable is False


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("stage", ["submit", "poll"])
def test_document_retries_only_busy_stage(network: respx.MockRouter, stage: str, answer: Answer | None) -> None:
    accepted = httpx.Response(202, headers={"operation-location": OP})
    done = httpx.Response(200, json={"status": "succeeded", "analyzeResult": {"content": "ok"}})
    submit = network.post().mock(side_effect=_script(answer if stage == "submit" else None, accepted))
    poll = None
    if stage == "poll" or answer not in FINAL:
        poll = network.get().mock(side_effect=_script(answer if stage == "poll" else None, done))
    ctx = make_context()
    with closing(_t_for_lro()) as transform, patch.object(transform._shutdown, "wait", return_value=False) as wait:
        transform.on_start(ctx)
        result = transform._process_single_with_state(_row(), "state-1", ctx=ctx)
    retries = 5 if answer is not None and answer.status == 429 else 0
    assert submit.call_count == (1 + retries if stage == "submit" else 1)
    if poll is not None:
        assert poll.call_count == (1 + retries if stage == "poll" else 1)
    assert result.status == ("error" if answer in FINAL else "success")
    if answer in FINAL:
        assert result.retryable is False
    if answer is not None and answer.retry_after is not None:
        assert [call.kwargs["timeout"] for call in wait.call_args_list].count(120) == 5


@pytest.mark.parametrize(("hint", "reason"), [("301", "retry_timeout"), ("10", "shutdown_requested")])
def test_document_refused_429_respects_deadline_and_shutdown(network: respx.MockRouter, hint: str, reason: str) -> None:
    submit = network.post().mock(return_value=Answer(429, b"not gzip", gzip=True, retry_after=hint).response())
    ctx = make_context()
    with (
        closing(_t_for_lro(max_capacity_retry_seconds=300)) as transform,
        patch.object(transform._shutdown, "wait", return_value=True) as wait,
    ):
        transform.on_start(ctx)
        result = transform._process_single_with_state(_row(), "state-1", ctx=ctx)
    assert result.status == "error" and result.reason is not None and result.reason["reason"] == reason
    assert submit.call_count == 1
    if reason == "retry_timeout":
        wait.assert_not_called()
        assert result.reason["status_code"] == 429
    else:
        wait.assert_called_once_with(timeout=10)


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("service", ["GET", "POST", "blob_fetch"])
def test_web_retry_budget(network: respx.MockRouter, service: str, answer: Answer | None) -> None:
    if service == "blob_fetch":
        transform = BlobFetch(_config(allowed_content_types=["text/csv"]))
        good = httpx.Response(200, content=b"a,b\n", headers={"content-type": "text/csv"})
    else:
        transform = _make_post_transform() if service == "POST" else WebScrapeTransform(_make_basic_transform_options())
        good = httpx.Response(200, text="<html><body>hello</body></html>", headers={"content-type": "text/html"})
    route = network.route(method="POST" if service == "POST" else "GET").mock(side_effect=_script(answer, good))
    row = make_pipeline_row({"url": "https://example.com/file", "query_body": {"x": 1}})
    with recorded_row() as (ctx, _), closing(transform):
        ctx.rate_limit_registry = _RateLimitRegistryFake()
        ctx.payload_store = _PayloadStoreFake("h")
        transform.on_start(ctx)
        if answer is not None and answer.status == 429:
            with pytest.raises(MaxRetriesExceeded) as exhausted:
                _retry(lambda: transform.process(row, ctx))
            assert exhausted.value.attempts == route.call_count == 3
            error = exhausted.value.last_error
            assert isinstance(error, RateLimitError)
            assert error.to_transform_error_reason("retry_exhausted")["error"] == "HTTP 429"
        else:
            result = _retry(lambda: transform.process(row, ctx))
            assert route.call_count == 1
            assert result.status == ("success" if answer is None else "error")
            if answer is not None:
                assert result.retryable is False


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, 408, 500, 503])
def test_post_ambiguous_failure_is_final(network: respx.MockRouter, failure: type[httpx.ReadTimeout] | int) -> None:
    route = network.post()
    if isinstance(failure, int):
        route.respond(failure)
    else:
        route.mock(side_effect=failure)
    with recorded_row() as (ctx, _), closing(_make_post_transform()) as transform:
        ctx.rate_limit_registry = _RateLimitRegistryFake()
        ctx.payload_store = _PayloadStoreFake("h")
        transform.on_start(ctx)
        row = make_pipeline_row({"url": "https://example.com/file", "query_body": {"x": 1}})
        result = _retry(lambda: transform.process(row, ctx))
    assert result.status == "error" and result.retryable is False
    assert route.call_count == 1


@pytest.mark.parametrize("answer", [BROKEN, *FINAL])
def test_later_page_refusal_keeps_delivered_page(network: respx.MockRouter, answer: Answer) -> None:
    route = network.get().mock(
        side_effect=[
            httpx.Response(200, text="first", headers={"content-type": "text/html", "link": "</page-2>; rel=next"}),
            answer.response(),
        ]
    )
    with recorded_row() as (ctx, _), closing(_transform("link_header")) as transform:
        ctx.rate_limit_registry = _RateLimitRegistryFake()
        ctx.payload_store = _PayloadStoreFake("h")
        transform.on_start(ctx)
        row = make_pipeline_row({"url": "https://example.com/page-1"})
        if answer.status == 429:
            with pytest.raises(RateLimitError) as busy:
                transform.process(row, ctx)
            reason = busy.value.to_transform_error_reason("retry_exhausted")
        else:
            result = transform.process(row, ctx)
            assert result.status == "error" and result.retryable is False and result.reason is not None
            reason = result.reason
    assert route.call_count == 2
    pages = reason["response"]["pagination_pages"]
    assert pages[0]["stop"] == "followed" and pages[0]["selected_next_url"] == "https://example.com/page-2"
    assert pages[0]["request_ref"] and pages[0]["response_ref"]
    assert len(pages) == (1 if answer.gzip else 2)


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("readiness", [False, True])
def test_search_retry_budget(network: respx.MockRouter, answer: Answer | None, readiness: bool) -> None:
    good = httpx.Response(200, text="3") if readiness else httpx.Response(200, json={"value": []})
    route = network.route(method="GET" if readiness else "POST").mock(side_effect=_script(answer, good))
    with closing(_provider()) as provider:

        def call():
            if readiness:
                return provider.runtime_preflight(operation_id="op-1", coordination_token=mock_audit_authority()["coordination_token"])
            return provider.search("q", top_k=5, min_score=0.0, **mock_item_audit_authority(), state_id="s1", token_id=None)

        if answer is None:
            result = _retry(call)
            assert (result.count == 3) if readiness else (result == [])
            assert route.call_count == 1
        elif answer.status == 429:
            with pytest.raises(MaxRetriesExceeded) as exhausted:
                _retry(call)
            assert exhausted.value.attempts == route.call_count == 3
            error = exhausted.value.last_error
            assert isinstance(error, RetrievalError) and error.status_code == 429
            if answer.gzip:
                assert error.to_transform_error_reason("retry_exhausted")["error"] == "HTTP 429"
        else:
            with pytest.raises(RetrievalError) as failed:
                _retry(call)
            assert failed.value.status_code == answer.status and not failed.value.retryable
            assert route.call_count == 1
