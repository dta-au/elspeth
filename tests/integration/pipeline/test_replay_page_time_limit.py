"""Replay and verify take a paginated row's elapsed-time limit from the source run, never from their own clock."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from elspeth.plugins.transforms.web_scrape import WebScrapeTransform
from tests.integration.pipeline.test_replay_failed_rows import _HTML, _IP, _WEB_SCRAPE, _assert_same_run, _Pipeline

_NAMES = {"found.example": _IP}
_LIMIT = 100.0
_ALL = ["/last", "/one", "/two", "/three"]


class _Clock:
    """Real time plus the seconds which slow pages add."""

    def __init__(self) -> None:
        self.added = 0.0
        self._real = time.monotonic

    def __call__(self) -> float:
        return self._real() + self.added


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    found = _Clock()
    monkeypatch.setattr(time, "monotonic", found)
    return found


@contextmanager
def _slow_after(clock: _Clock, *pages: str) -> Iterator[None]:
    """Let more than the limit pass after each of these pages has arrived."""
    fetch = WebScrapeTransform._fetch_url

    def fetch_then_wait(transform: WebScrapeTransform, request: Any, *args: Any, **kwargs: Any) -> Any:
        found = fetch(transform, request, *args, **kwargs)
        if request.path in pages:
            clock.added += 2 * _LIMIT
        return found

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(WebScrapeTransform, "_fetch_url", fetch_then_wait)
        yield


def _pipeline(tmp_path: Path) -> _Pipeline:
    options = {
        **_WEB_SCRAPE,
        "format": "raw",
        "pagination": {"mode": "next_link_css", "next_link_selector": "a.next", "max_elapsed_seconds": _LIMIT},
        "http": {"abuse_contact": "audit@example.org", "scraping_reason": "Replay test", "allowed_origins": ["https://found.example"]},
    }
    return _Pipeline(tmp_path, "web_scrape", options, [{"url": f"https://found.example{page}"} for page in ("/last", "/one")])


@pytest.fixture
def pages() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        for name, text in {
            "last": "<p>last</p>",
            "one": '<a class="next" href="/two">next</a>',
            "two": '<a class="next" href="/three">next</a>',
            "three": "<p>end</p>",
        }.items():
            router.get(f"https://{_IP}:443/{name}", name=name).respond(200, text=text, headers=_HTML)
        yield router


def _sent(pages: respx.MockRouter) -> list[str]:
    sent = [call.request.url.path for call in pages.calls]
    pages.calls.clear()
    return sent


@pytest.mark.parametrize(
    ("slow", "status", "stop", "sent"),
    [("/one", 200, "not_followed", 2), ("/two", 200, "not_followed", 3), ("/two", 503, "unaccepted_status", 3)],
    ids=["first-page", "later-page", "failed-page"],
)
def test_walk_stopped_by_the_clock_replays_and_verifies_at_the_same_page(
    tmp_path: Path, clock: _Clock, pages: respx.MockRouter, slow: str, status: int, stop: str, sent: int
) -> None:
    if status != 200:
        pages["two"].respond(status, headers=_HTML)
    pipeline = _pipeline(tmp_path)
    with _slow_after(clock, slow):
        live = pipeline.live(_NAMES)
    assert _sent(pages) == _ALL[:sent]
    ((index, _destination, reason),) = pipeline.failures(live)
    assert (index, reason["reason"]) == (1, "pagination_limit_exceeded")
    assert reason["response"]["pagination_pages"][-1]["stop"] == stop

    # Neither run is slow now.
    _assert_same_run(pipeline, live, pipeline.replay())
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert _sent(pages) == _ALL[:sent]
    assert reason["cause"] == "elapsed_time"


def test_page_which_used_up_the_time_limit_replays_and_verifies(tmp_path: Path, clock: _Clock, pages: respx.MockRouter) -> None:
    waits = [2 * _LIMIT, 0.0]

    def time_out(_request: httpx.Request) -> httpx.Response:
        clock.added += waits.pop(0)
        raise httpx.ReadTimeout("read timed out")

    pages["two"].mock(side_effect=time_out)
    pipeline = _pipeline(tmp_path)
    live = pipeline.live(_NAMES)
    ((_index, _destination, reason),) = pipeline.failures(live)
    assert (reason["reason"], reason["response"]["pagination_pages"][-1]["stop"]) == ("pagination_limit_exceeded", "followed")

    _assert_same_run(pipeline, live, pipeline.replay())
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))


@pytest.mark.parametrize("status", [200, 404], ids=["complete-walk", "failed-page"])
def test_a_slower_replay_or_verify_keeps_the_recorded_outcome(tmp_path: Path, clock: _Clock, pages: respx.MockRouter, status: int) -> None:
    if status != 200:
        pages["two"].respond(status, headers=_HTML)
    pipeline = _pipeline(tmp_path)
    live = pipeline.live(_NAMES)
    sent = _sent(pages)
    assert [reason["reason"] for _index, _destination, reason in pipeline.failures(live)] == ([] if status == 200 else ["api_error"])

    with _slow_after(clock, *_ALL):
        _assert_same_run(pipeline, live, pipeline.replay())
        assert clock.added > _LIMIT
        _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert _sent(pages) == sent
