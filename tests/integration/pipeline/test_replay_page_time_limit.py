"""Replay and verify take a paginated row's elapsed-time limit from the source run, never from their own clock."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from elspeth.plugins.transforms.web_scrape import WebScrapeTransform
from tests.integration.pipeline.test_replay_damaged_calls import _MODES, _assert_stops, _damage_calls, _damage_pages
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


def _pipeline(tmp_path: Path, **limits: int) -> _Pipeline:
    options = {
        **_WEB_SCRAPE,
        "format": "raw",
        "pagination": {"mode": "next_link_css", "next_link_selector": "a.next", "max_elapsed_seconds": _LIMIT, **limits},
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


@pytest.mark.parametrize(("limit", "cause"), [("max_total_body_bytes", "body_size"), ("max_total_content_chars", "output_size")])
def test_walk_stopped_by_a_size_limit_replays_and_verifies(tmp_path: Path, pages: respx.MockRouter, limit: str, cause: str) -> None:
    pipeline = _pipeline(tmp_path, **{limit: 50})
    live = pipeline.live(_NAMES)
    assert _sent(pages) == _ALL[:3]
    ((index, _destination, reason),) = pipeline.failures(live)
    assert (index, reason["reason"], reason["cause"]) == (1, "pagination_limit_exceeded", cause)

    _assert_same_run(pipeline, live, pipeline.replay())
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert _sent(pages) == _ALL[:3]


def _time_out(clock: _Clock) -> Callable[[httpx.Request], httpx.Response]:
    """Use up the time limit once, and answer with a read timeout each time."""
    waits = [2 * _LIMIT, 0.0]

    def time_out(_request: httpx.Request) -> httpx.Response:
        clock.added += waits.pop(0)
        raise httpx.ReadTimeout("read timed out")

    return time_out


def test_page_which_used_up_the_time_limit_replays_and_verifies(tmp_path: Path, clock: _Clock, pages: respx.MockRouter) -> None:
    pages["two"].mock(side_effect=_time_out(clock))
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


@_MODES
@pytest.mark.parametrize("status", [200, 503], ids=["walk", "failed-page"])
@pytest.mark.parametrize("damage", ["first", "last", "duplicate", "page-less", "page-more", "no-pages", "other-stop"])
def test_page_time_limit_must_agree_with_the_recorded_calls(
    tmp_path: Path, clock: _Clock, pages: respx.MockRouter, mode: str, status: int, damage: str
) -> None:
    if status != 200:
        pages["two"].respond(status, headers=_HTML)
    pipeline = _pipeline(tmp_path)
    with _slow_after(clock, "/two"):
        live = pipeline.live(_NAMES)
    if damage in ("first", "last", "duplicate"):
        _damage_calls(pipeline, live, damage, expected=2)
    else:
        _damage_pages(pipeline, live, damage)
    if mode == "verify" and damage in ("other-stop", "page-less"):
        # Verify cannot tell this record from a page which changed or arrives now: it reports the difference.
        result = pipeline.verify(_NAMES)
        assert result.exit_code == 2, result.output
        return
    _assert_stops(pipeline, mode, _NAMES)


@_MODES
@pytest.mark.parametrize("damage", ["first", "last", "duplicate", "page-less", "page-more"])
def test_page_which_used_up_the_time_limit_must_agree_with_the_recorded_calls(
    tmp_path: Path, clock: _Clock, pages: respx.MockRouter, mode: str, damage: str
) -> None:
    pages["two"].mock(side_effect=_time_out(clock))
    pipeline = _pipeline(tmp_path)
    live = pipeline.live(_NAMES)
    if damage in ("first", "last", "duplicate"):
        _damage_calls(pipeline, live, damage, expected=2)
    elif damage == "page-less":
        _damage_pages(pipeline, live, "no-pages")
    else:
        _damage_pages(pipeline, live, damage)
    _assert_stops(pipeline, mode, _NAMES)


@pytest.mark.parametrize("change", ["no-link", "page-arrives"])
def test_verify_reports_a_changed_page_at_the_time_limit(tmp_path: Path, clock: _Clock, pages: respx.MockRouter, change: str) -> None:
    pipeline = _pipeline(tmp_path)
    if change == "page-arrives":
        pages["two"].mock(side_effect=_time_out(clock))
        pipeline.live(_NAMES)
        pages["two"].mock(side_effect=None, return_value=httpx.Response(200, text='<a class="next" href="/three">next</a>', headers=_HTML))
    else:
        with _slow_after(clock, "/two"):
            pipeline.live(_NAMES)
        pages["two"].respond(200, text="<p>two</p>", headers=_HTML)
    _sent(pages)

    result = pipeline.verify(_NAMES)

    assert result.exit_code == 2, result.output
    assert _sent(pages) == _ALL[:3]
