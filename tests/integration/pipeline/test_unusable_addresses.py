"""An address which cannot be requested fails its own row, and the run goes on."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from httpx._client import BaseClient
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.plugins.infrastructure.clients.deadline import GuardedClient
from tests.integration.pipeline.test_replay_failed_redirects import _OTHER_IP, _PLUGINS
from tests.integration.pipeline.test_replay_failed_rows import (
    _HTML,
    _IP,
    _SEARCH,
    _SEARCH_HOST,
    _WEB_SCRAPE,
    Names,
    _assert_same_run,
    _dns,
    _Pipeline,
)

_NAMES: Names = {"found.example": _IP, "hop.example": _OTHER_IP}
_OK = "https://found.example/ok"
_LOCATIONS = {
    "mail": "mailto:someone",
    "no-host": "https:page",
    "idna": "https://xn--a/page",
    "port": "https://hop.example:port/page",
}


@pytest.fixture
def server() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(url__regex=rf"https://{_IP}(:443)?/ok.*").respond(200, text="<p>text</p>", headers=_HTML)
        router.get(f"https://{_IP}:443/away").respond(302, headers={"location": "https://hop.example/page"})
        yield router


def _pipeline(tmp_path: Path, plugin: str, options: dict[str, Any], page: str) -> _Pipeline:
    pipeline = _Pipeline(tmp_path, plugin, options, [{"url": f"https://found.example/{name}"} for name in ("ok", page, "ok?last")])
    pipeline.settings["rate_limit"] = {"enabled": False}
    return pipeline


def _assert_only_its_row_fails(pipeline: _Pipeline, names: Names, router: respx.MockRouter, *, calls: list[int]) -> dict[str, Any]:
    """The reason of the row, after a live run, its replay and its verify run."""
    live = pipeline.live(names)
    ((index, destination, reason),) = pipeline.failures(live)
    assert (index, destination) == (1, "failed")
    attempts = pipeline.attempts(live)
    assert [(row, status) for row, _attempt, status, _calls in attempts] == [
        (0, "completed"),
        *[(1, "failed")] * len(calls),
        (2, "completed"),
    ]
    assert [found for row, _attempt, _status, found in attempts if row == 1] == calls
    sent = len(router.calls)
    _assert_same_run(pipeline, live, pipeline.replay())
    assert len(router.calls) == sent
    _assert_same_run(pipeline, live, pipeline.verify(names))
    return reason


@_PLUGINS
@pytest.mark.parametrize("location", _LOCATIONS.values(), ids=_LOCATIONS)
@pytest.mark.parametrize(("page", "calls"), [("page", 1), ("away", 2)], ids=["first", "hop"])
def test_unusable_redirect_target_fails_only_its_row(
    tmp_path: Path, server: respx.MockRouter, plugin: str, options: dict[str, Any], location: str, page: str, calls: int
) -> None:
    for ip in (_IP, _OTHER_IP):
        server.get(f"https://{ip}:443/page").respond(302, headers={"location": location})
    reason = _assert_only_its_row_fails(_pipeline(tmp_path, plugin, options, page), _NAMES, server, calls=[calls])
    assert reason["error_type"] == "SSRFBlockedError"


@_PLUGINS
@pytest.mark.parametrize("url", ["http://010.0.0.1/", "https://found.example/" + "a" * 70_000], ids=["octal", "length"])
def test_unusable_address_of_a_row_fails_only_its_row(
    tmp_path: Path, server: respx.MockRouter, plugin: str, options: dict[str, Any], url: str
) -> None:
    pipeline = _Pipeline(tmp_path, plugin, options, [{"url": address} for address in (_OK, url, f"{_OK}?last")])
    pipeline.settings["rate_limit"] = {"enabled": False}
    # A resolver reads the first address as 8.0.0.1.
    _assert_only_its_row_fails(pipeline, {**_NAMES, "010.0.0.1": "8.0.0.1"}, server, calls=[0])


def _found(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"value": [{"id": "doc", "content": "text", "@search.score": 5}]})


def _safe(_request: httpx.Request) -> httpx.Response:
    categories = [{"category": name, "severity": 0} for name in ("Hate", "Violence", "Sexual", "SelfHarm")]
    return httpx.Response(200, json={"categoriesAnalysis": categories})


_SAFETY_HOST = "test.cognitiveservices.azure.com"
_SAFETY = {
    "endpoint": f"https://{_SAFETY_HOST}",
    "fields": ["question"],
    "thresholds": {"hate": 6, "violence": 6, "sexual": 6, "self_harm": 6},
}
_SERVICES = {
    "azure_ai_search": (_SEARCH, _SEARCH_HOST, _found, [1]),
    "azure_content_safety": (_SAFETY, _SAFETY_HOST, _safe, [1, 1]),
}


@pytest.mark.parametrize("plugin", _SERVICES)
def test_unusable_redirect_of_a_service_fails_only_its_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str) -> None:
    """These clients follow no redirect, but the answer has the same header."""
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    options, host, accept, calls = _SERVICES[plugin]

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "mailto:x"}) if b"moved" in request.content else accept(request)

    rows: list[dict[str, object]] = [{"question": name} for name in ("first", "moved", "last")]
    pipeline = _Pipeline(tmp_path, plugin, {**options, "api_key": "test-key"}, rows)
    pipeline.settings["rate_limit"] = {"enabled": False}
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(url__regex=r".*/\$count.*").mock(side_effect=lambda _request: httpx.Response(200, text="3"))
        router.post(url__regex=r".*").mock(side_effect=answer)
        _assert_only_its_row_fails(pipeline, {host: _IP}, router, calls=calls)


@pytest.mark.parametrize("operation", ["a\tb", "a" * 70_000], ids=["tab", "length"])
def test_unusable_address_of_an_operation_fails_only_its_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    options = {
        "endpoint": f"https://{_SAFETY_HOST}",
        "api_key": "test-key",
        "model_id": "prebuilt-layout",
        "source_mode": "url",
        "source_field": "document",
        "content_field": "text",
        "poll_interval_seconds": 0.01,
    }
    done = {
        "status": "succeeded",
        "analyzeResult": {"apiVersion": "2024-11-30", "modelId": "prebuilt-layout", "content": "text", "pages": [{"pageNumber": 1}]},
    }

    def submitted(request: httpx.Request) -> httpx.Response:
        name = operation if b"moved" in request.content else "ok"
        return httpx.Response(202, headers={"operation-location": f"https://{_SAFETY_HOST}/documentintelligence/analyzeResults/{name}"})

    rows: list[dict[str, object]] = [{"document": f"https://docs.example/{name}.pdf"} for name in ("first", "moved", "last")]
    pipeline = _Pipeline(tmp_path, "azure_document_intelligence", options, rows)
    pipeline.settings["rate_limit"] = {"enabled": False}
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.post(url__regex=r".*").mock(side_effect=submitted)
        router.get(url__regex=r".*").mock(side_effect=lambda _request: httpx.Response(200, json=done))
        _assert_only_its_row_fails(pipeline, {_SAFETY_HOST: _IP}, router, calls=[1])


def test_run_which_ended_at_such_an_address_can_be_resumed(
    tmp_path: Path, server: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.get(f"https://{_IP}:443/page").respond(302, headers={"location": "mailto:someone"})
    pipeline = _pipeline(tmp_path, "web_scrape", _WEB_SCRAPE, "page")
    with monkeypatch.context() as patched:
        # HTTPX on its own raises an error which ends the run.
        patched.setattr(GuardedClient, "_build_redirect_request", BaseClient._build_redirect_request)
        with pytest.raises(AssertionError, match="InvalidURL"):
            pipeline.live(_NAMES)
    ended = pipeline.last_run()
    assert [row for row, *_visit in pipeline.attempts(ended)] == [0, 1]

    with _dns(_NAMES):
        result = CliRunner().invoke(app, ["--no-dotenv", "resume", ended, "-s", str(tmp_path / "settings.yaml"), "--execute"])
    assert result.exit_code == 1, result.output

    assert [(row, status) for row, _attempt, status, _calls in pipeline.attempts(ended)] == [
        (0, "completed"),
        (1, "failed"),
        (1, "failed"),
        (2, "completed"),
    ]
    assert [index for index, _destination, _reason in pipeline.failures(ended)] == [1]
    assert len(json.loads(pipeline.artifacts[0].read_text())) == 2
