"""A valid address replays and verifies in each spelling that it can have."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import respx

from tests.integration.pipeline.test_replay_failed_redirects import _PLUGINS
from tests.integration.pipeline.test_replay_failed_rows import _HTML, _IP, _WEB_SCRAPE, Names, _assert_same_run, _Pipeline

_NAMES: Names = {"found.example": _IP}
_FORMS = {
    "plain": "https://found.example/p?a=1&b=2",
    "path-escape": "https://found.example/p%20q/%2f%C3%A9",
    "no-value": "https://found.example/p?last",
    "empty-value": "https://found.example/p?last=",
    "repeated": "https://found.example/p?a=1&a=2",
    "plus": "https://found.example/p?a=x+y",
    "percent-20": "https://found.example/p?a=x%20y",
    "lower-escape": "https://found.example/p?a=%c3%a9",
    "unescaped-marks": "https://found.example/p?at=10:30,11/12",
    "escaped-letter": "https://found.example/p?a=%41",
    "empty-pair": "https://found.example/p?a=1&&b=2",
    "semicolon": "https://found.example/p?a=1;b=2",
    "not-utf8": "https://found.example/p?a=%ff",
    "non-ascii": "https://found.example/p?a=\u00e9",
    "empty-query": "https://found.example/p?",
    "fragment": "https://found.example/p#part",
    "query-fragment": "https://found.example/p?a=1#part",
    "empty-fragment": "https://found.example/p#",
    "host-case": "https://FOUND.example/p",
    "scheme-case": "HTTPS://found.example/p",
    "default-port": "https://found.example:443/p",
    "no-path": "https://found.example",
    "dot-path": "https://found.example/a/../p",
    "host-case-query": "https://FOUND.example/p?a=1",
    "persian": "https://found.example/\u0645\u06cc\u062e\u0648\u0627\u0647\u0645",
    "persian-joiner": "https://found.example/\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",
    "zero-width-joiner": "https://found.example/caf\u200d",
    "no-break-space": "https://found.example/a\u00a0b",
    "zero-width-space": "https://found.example/p\u200b",
}


@pytest.fixture(autouse=True)
def server() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield router


def _pipeline(tmp_path: Path, plugin: str, options: dict[str, Any], url: str) -> _Pipeline:
    pipeline = _Pipeline(tmp_path, plugin, options, [{"url": address} for address in (url, "https://found.example/ok")])
    pipeline.settings["rate_limit"] = {"enabled": False}
    return pipeline


@_PLUGINS
@pytest.mark.parametrize("url", _FORMS.values(), ids=_FORMS)
def test_address_of_a_row(tmp_path: Path, server: respx.MockRouter, plugin: str, options: dict[str, Any], url: str) -> None:
    server.get(url__regex=r".*").respond(200, text="<p>text</p>", headers=_HTML)
    pipeline = _pipeline(tmp_path, plugin, options, url)
    live = pipeline.live(_NAMES)
    assert pipeline.failures(live) == []
    sent = len(server.calls)
    _assert_same_run(pipeline, live, pipeline.replay())
    assert len(server.calls) == sent
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))


@pytest.mark.parametrize("url", _FORMS.values(), ids=_FORMS)
def test_address_of_a_post(tmp_path: Path, server: respx.MockRouter, url: str) -> None:
    server.post(url__regex=r".*").respond(200, text="<p>text</p>", headers=_HTML)
    options = {**_WEB_SCRAPE, "method": "POST", "request_json_field": "body"}
    rows: list[dict[str, object]] = [{"url": address, "body": {"a": 1}} for address in (url, "https://found.example/ok")]
    pipeline = _Pipeline(tmp_path, "web_scrape", options, rows)
    pipeline.settings["rate_limit"] = {"enabled": False}
    live = pipeline.live(_NAMES)
    assert pipeline.failures(live) == []
    sent = len(server.calls)
    _assert_same_run(pipeline, live, pipeline.replay())
    assert len(server.calls) == sent
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))


@_PLUGINS
@pytest.mark.parametrize("url", _FORMS.values(), ids=_FORMS)
def test_address_in_a_redirect(tmp_path: Path, server: respx.MockRouter, plugin: str, options: dict[str, Any], url: str) -> None:
    if not url.isascii():
        pytest.skip("A Location header is ASCII")
    server.get(url__regex=r".*/away$").respond(302, headers={"location": url})
    server.get(url__regex=r".*").respond(200, text="<p>text</p>", headers=_HTML)
    pipeline = _pipeline(tmp_path, plugin, options, "https://found.example/away")
    live = pipeline.live(_NAMES)
    assert pipeline.failures(live) == []
    sent = len(server.calls)
    _assert_same_run(pipeline, live, pipeline.replay())
    assert len(server.calls) == sent
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
