"""Replay and verify repeat a row whose response body was refused while it was read."""

from __future__ import annotations

import gzip
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select, update

from elspeth.core.landscape.schema import call_verifications_table, calls_table
from tests.integration.pipeline.test_replay_damaged_calls import _MODES, _assert_stops, _damage_calls, _failed_state
from tests.integration.pipeline.test_replay_failed_redirects import _OTHER_IP, _PLUGINS
from tests.integration.pipeline.test_replay_failed_rows import (
    _BLOB_FETCH,
    _HTML,
    _IP,
    _SEARCH,
    _SEARCH_HOST,
    _WEB_SCRAPE,
    Names,
    _assert_same_run,
    _Pipeline,
)

_LIMIT = 100
_NAMES: Names = {"found.example": _IP, "hop.example": _OTHER_IP, "other.example": _OTHER_IP}


def _received(body: bytes, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    """Answer with exactly these bytes, as a connection delivers them."""
    # RESPX reads and decodes a ``ByteStream`` itself. It hands an iterator on unread.
    return lambda _request: httpx.Response(200, content=iter((body,)), headers={**_HTML, **headers})


_LARGE = _received(b"x" * (_LIMIT + 1))
_BODIES = {
    "too-large": (_LARGE, "body_too_large"),
    "bad-coding": (_received(b"plain", **{"content-encoding": "gzip"}), "malformed_response"),
    "other-coding": (_received(b"plain", **{"content-encoding": "br"}), "api_error"),
    "ratio": (_received(gzip.compress(b"x" * _LIMIT), **{"content-encoding": "gzip"}), "api_error"),
    "bad-length": (_received(b"plain", **{"content-length": "9"}), "malformed_response"),
}


@pytest.fixture
def server() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(f"https://{_IP}:443/last").respond(200, text="<p>last</p>", headers=_HTML)
        router.get(f"https://{_IP}:443/page").respond(200, text='<a class="next" href="/large">next</a>', headers=_HTML)
        router.get(f"https://{_IP}:443/large", name="large").mock(side_effect=_LARGE)
        router.get(f"https://{_IP}:443/away").respond(302, headers={"location": "https://hop.example/hop"})
        router.get(f"https://{_OTHER_IP}:443/hop").respond(302, headers={"location": "https://other.example/large"})
        router.get(f"https://{_OTHER_IP}:443/large", name="other-large").mock(side_effect=_LARGE)
        yield router


def _pipeline(tmp_path: Path, plugin: str, options: dict[str, Any], page: str) -> _Pipeline:
    ratio = {"max_decompression_ratio": 1} if plugin == "web_scrape" else {}
    options = {**options, "http": {**options["http"], "max_body_bytes": _LIMIT, **ratio}}
    pipeline = _Pipeline(tmp_path, plugin, options, [{"url": f"https://found.example/{name}"} for name in ("last", page, "last?2")])
    pipeline.settings["rate_limit"] = {"enabled": False}
    return pipeline


def _assert_replays_and_verifies(pipeline: _Pipeline, live: str, router: respx.MockRouter, names: Names) -> None:
    sent = len(router.calls)
    _assert_same_run(pipeline, live, pipeline.replay())
    assert len(router.calls) == sent
    _assert_same_run(pipeline, live, pipeline.verify(names))
    assert len(router.calls) == 2 * sent


@pytest.mark.parametrize(
    ("plugin", "options", "body"),
    [
        *(pytest.param("web_scrape", _WEB_SCRAPE, body, id=f"web-{body}") for body in _BODIES),
        # Only web_scrape has a limit for the decompression ratio.
        *(pytest.param("blob_fetch", _BLOB_FETCH, body, id=f"blob-{body}") for body in _BODIES if body != "ratio"),
    ],
)
@pytest.mark.parametrize(("page", "calls"), [("large", 1), ("away", 3)], ids=["page", "redirect"])
def test_refused_body_replays_and_verifies_as_the_same_failure(
    tmp_path: Path, server: respx.MockRouter, plugin: str, options: dict[str, Any], body: str, page: str, calls: int
) -> None:
    answer, expected = _BODIES[body]
    for route in ("large", "other-large"):
        server[route].mock(side_effect=answer)
    pipeline = _pipeline(tmp_path, plugin, options, page)
    live = pipeline.live(_NAMES)
    ((index, _destination, reason),) = pipeline.failures(live)
    assert (index, reason["reason"]) == (1, expected)
    if body == "too-large":
        assert (reason["body_size"], reason["max_body_bytes"]) == (_LIMIT + 1, _LIMIT)
    assert pipeline.attempts(live) == [(0, 0, "completed", 1), (1, 0, "failed", calls), (2, 0, "completed", 1)]
    _assert_replays_and_verifies(pipeline, live, server, _NAMES)


def _paginated(tmp_path: Path) -> _Pipeline:
    options = {**_WEB_SCRAPE, "format": "raw", "pagination": {"mode": "next_link_css", "next_link_selector": "a.next"}}
    http = {"abuse_contact": "audit@example.org", "scraping_reason": "Replay test", "allowed_origins": ["https://found.example"]}
    return _pipeline(tmp_path, "web_scrape", {**options, "http": http}, "page")


def test_refused_body_of_a_later_page_replays_and_verifies(tmp_path: Path, server: respx.MockRouter) -> None:
    pipeline = _paginated(tmp_path)
    live = pipeline.live(_NAMES)
    ((_index, _destination, reason),) = pipeline.failures(live)
    assert (reason["reason"], len(reason["response"]["pagination_pages"])) == ("body_too_large", 1)
    _assert_replays_and_verifies(pipeline, live, server, _NAMES)


def test_refused_search_body_replays_and_verifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    refused, _reason = _BODIES["bad-coding"]

    def search(request: httpx.Request) -> httpx.Response:
        if b"refused" in request.content:
            return refused(request)
        return httpx.Response(200, json={"value": [{"id": "doc", "content": "text", "@search.score": 5}]})

    rows: list[dict[str, object]] = [{"question": name} for name in ("found", "refused", "last")]
    pipeline = _Pipeline(tmp_path, "azure_ai_search", {**_SEARCH, "api_key": "test-key"}, rows)
    names: Names = {_SEARCH_HOST: _IP}
    with respx.mock(assert_all_mocked=True) as router:
        router.get(url__regex=r".*/\$count.*").mock(side_effect=lambda _request: httpx.Response(200, text="3"))
        router.post(url__regex=r".*/search\?.*").mock(side_effect=search)
        live = pipeline.live(names)
        ((index, _destination, reason),) = pipeline.failures(live)
        assert (index, reason["reason"]) == (1, "retrieval_failed")
        _assert_replays_and_verifies(pipeline, live, router, names)


@pytest.mark.parametrize("body", ["bad-coding", "other-coding"])
def test_refused_answer_of_a_service_replays_and_verifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    """This plugin sends with the client's plain request methods, which build their record in another place."""
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    refused, reason = _BODIES[body]
    host = "test.cognitiveservices.azure.com"
    names: Names = {host: _IP}
    thresholds = {"hate": 6, "violence": 6, "sexual": 6, "self_harm": 6}
    options = {"endpoint": f"https://{host}", "api_key": "test-key", "fields": ["text"], "thresholds": thresholds}
    accepted = {"categoriesAnalysis": [{"category": name, "severity": 0} for name in ("Hate", "Violence", "Sexual", "SelfHarm")]}
    pipeline = _Pipeline(tmp_path, "azure_content_safety", options, [{"text": name} for name in ("found", "refused", "last")])
    pipeline.settings["rate_limit"] = {"enabled": False}
    with respx.mock(assert_all_mocked=True) as router:
        router.post(url__regex=r".*").mock(
            side_effect=lambda request: refused(request) if b"refused" in request.content else httpx.Response(200, json=accepted)
        )
        live = pipeline.live(names)
        ((index, _destination, recorded),) = pipeline.failures(live)
        assert (index, recorded["reason"]) == (1, reason)
        _assert_replays_and_verifies(pipeline, live, router, names)


@_PLUGINS
# The other calls are those of the first and the last row and the first hop. A redirected request has a call for its result too.
@pytest.mark.parametrize(("page", "changed", "same"), [("large", 1, 2), ("away", 2, 3)], ids=["page", "redirect"])
def test_verify_reports_a_body_which_is_accepted_now(
    tmp_path: Path, server: respx.MockRouter, plugin: str, options: dict[str, Any], page: str, changed: int, same: int
) -> None:
    pipeline = _pipeline(tmp_path, plugin, options, page)
    pipeline.live(_NAMES)
    for route in ("large", "other-large"):
        server[route].mock(side_effect=_received(b"short"))
    result = pipeline.verify(_NAMES)
    assert result.exit_code == 2, result.output
    # The row now goes to the other sink, and the sinks are compared first. The record names the calls that differ.
    assert "Verify sink output differs" in result.output
    current = pipeline.last_run()
    assert [status for _row, _attempt, status, _calls in pipeline.attempts(current)] == ["completed"] * 3
    decisions = select(call_verifications_table.c.is_match).where(call_verifications_table.c.current_run_id == current)
    with pipeline.database() as db, db.engine.connect() as connection:
        assert sorted(connection.execute(decisions).scalars()) == [False] * changed + [True] * same


@_MODES
@_PLUGINS
@pytest.mark.parametrize(("page", "calls"), [("large", 1), ("away", 3)], ids=["page", "redirect"])
@pytest.mark.parametrize("damage", ["last", "duplicate"])
def test_refused_body_must_agree_with_the_recorded_calls(
    tmp_path: Path, server: respx.MockRouter, mode: str, plugin: str, options: dict[str, Any], page: str, calls: int, damage: str
) -> None:
    pipeline = _pipeline(tmp_path, plugin, options, page)
    live = pipeline.live(_NAMES)
    _damage_calls(pipeline, live, damage, expected=calls)
    _assert_stops(pipeline, mode, _NAMES)


@_PLUGINS
def test_replay_stops_without_the_recorded_size(tmp_path: Path, server: respx.MockRouter, plugin: str, options: dict[str, Any]) -> None:
    pipeline = _pipeline(tmp_path, plugin, options, "large")
    live = pipeline.live(_NAMES)
    with pipeline.database() as db, db.engine.begin() as connection:
        failed = calls_table.c.state_id == _failed_state(connection, live)
        error = json.loads(connection.execute(select(calls_table.c.error_json).where(failed)).scalar_one())
        del error["refused_body_size"]
        text = json.dumps(error, sort_keys=True, separators=(",", ":"))
        assert connection.execute(update(calls_table).where(failed).values(error_json=text)).rowcount == 1
    _assert_stops(pipeline, "replay", _NAMES)
