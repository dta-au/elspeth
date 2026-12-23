"""An ordinary next page from a Link header is followed, and replay and verify follow it as well."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import respx

from tests.integration.pipeline.test_replay_failed_rows import _HTML, _IP, _WEB_SCRAPE, Names, _assert_same_run, _Pipeline, _unknown

_NAMES: Names = {"found.example": _IP, "unknown.example": _unknown()}


@pytest.fixture
def server() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield router


def _pipeline(tmp_path: Path, router: respx.MockRouter, target: str, parameters: str = "; rel=next") -> _Pipeline:
    router.get(f"https://{_IP}:443/first").respond(200, text="<p>one</p>", headers={**_HTML, "link": f"<{target}>{parameters}"})
    router.get(url__regex=r".*").respond(200, text="<p>two</p>", headers=_HTML)
    options = {
        **_WEB_SCRAPE,
        "pagination": {"mode": "link_header"},
        "http": {
            "abuse_contact": "audit@example.org",
            "scraping_reason": "Replay test",
            "allowed_origins": ["https://found.example", "https://10.0.0.1", "https://unknown.example"],
        },
    }
    pipeline = _Pipeline(tmp_path, "web_scrape", options, [{"url": f"https://found.example/{page}"} for page in ("ok", "first", "last")])
    pipeline.settings["rate_limit"] = {"enabled": False}
    return pipeline


@pytest.mark.parametrize(
    ("target", "sent"),
    [
        ("/next?q=a%20b", "/next?q=a%20b"),
        ("/next?ids=1,2", "/next?ids=1,2"),
        ("/next?at=10:30", "/next?at=10:30"),
        ("/next?last", "/next?last"),
        ("/next?q=a+b", "/next?q=a+b"),
        ("/next#part", "/next"),
        ("/next?q=a%20b#part", "/next?q=a%20b"),
        ("HTTPS://found.example/next", "/next"),
    ],
)
def test_ordinary_next_page_is_followed(tmp_path: Path, server: respx.MockRouter, target: str, sent: str) -> None:
    pipeline = _pipeline(tmp_path, server, target)
    live = pipeline.live(_NAMES)
    assert pipeline.failures(live) == []
    assert [call.request.url.raw_path.decode().partition("#")[0] for call in server.calls] == ["/ok", "/first", sent, "/last"]
    _assert_same_run(pipeline, live, pipeline.replay())
    assert len(server.calls) == 4
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert len(server.calls) == 8


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("mailto:someone", {"cause": "forbidden_scheme"}),
        ("https:page", {"cause": "missing_hostname"}),
        ("https://10.0.0.1/", {"cause": "blocked_range"}),
        ("https://010.0.0.1/", {"cause": "malformed_url"}),
        ("https://unknown.example/", {"cause": "dns_failed"}),
        ("https://other.example/", {"cause": "origin_not_allowed"}),
    ],
)
def test_refused_next_page_fails_only_its_row(tmp_path: Path, server: respx.MockRouter, target: str, reason: dict[str, str]) -> None:
    pipeline = _pipeline(tmp_path, server, target)
    live = pipeline.live(_NAMES)
    ((index, _destination, found),) = pipeline.failures(live)
    assert index == 1
    assert reason.items() <= found.items()
    assert [call.request.url.path for call in server.calls] == ["/ok", "/first", "/last"]
    _assert_same_run(pipeline, live, pipeline.replay())
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))


@pytest.mark.parametrize(
    ("target", "parameters"),
    [
        ("/next#private-part", "; rel=next"),
        ("/next", '; rel="next"; title="private-part"'),
        ("/next", '; title="private-part"; rel=next'),
        ("/next", '; rel="next private-part"'),
        ("/next", '; rel="next https://a.example/private-part"'),
        ("/next", f'; rel=next; title="private-part{"x" * 5000}"'),
        ("/next", "; rel=next, </style.css>; rel=preload; as=private-part"),
    ],
    ids=["fragment", "title", "title-first", "relation", "relation-address", "long-title", "other-link"],
)
def test_what_a_reader_ignores_is_not_recorded(tmp_path: Path, server: respx.MockRouter, target: str, parameters: str) -> None:
    pipeline = _pipeline(tmp_path, server, target, parameters)
    live = pipeline.live(_NAMES)
    assert pipeline.failures(live) == []
    assert [call.request.url.path for call in server.calls] == ["/ok", "/first", "/next", "/last"]
    kept = [path.read_bytes() for path in (tmp_path / "payloads").rglob("*") if path.is_file()]
    assert any(b"not-retained" in content or b"rel=next" in content for content in kept)
    assert not any(b"private-part" in content for content in kept)
    assert b"private-part" not in (tmp_path / "landscape.db").read_bytes()
    _assert_same_run(pipeline, live, pipeline.replay())
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))


@pytest.mark.parametrize("parameters", ['; rel=next; anchor="/other"', '; anchor="#part"; rel="next"'])
def test_next_page_of_another_page_is_not_followed(tmp_path: Path, server: respx.MockRouter, parameters: str) -> None:
    pipeline = _pipeline(tmp_path, server, "/next", parameters)
    live = pipeline.live(_NAMES)
    assert pipeline.failures(live) == []
    assert [call.request.url.path for call in server.calls] == ["/ok", "/first", "/last"]
    _assert_same_run(pipeline, live, pipeline.replay())
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))


@pytest.mark.parametrize("target", ["https://user:word@found.example/next", "/next?token=word"])
def test_next_page_with_a_hidden_part_is_refused(tmp_path: Path, server: respx.MockRouter, target: str) -> None:
    pipeline = _pipeline(tmp_path, server, target)
    live = pipeline.live(_NAMES)
    ((index, _destination, found),) = pipeline.failures(live)
    assert (index, found["code"]) == (1, "link.not_allowed")
    assert "word" not in str(found)
    assert [call.request.url.path for call in server.calls] == ["/ok", "/first", "/last"]
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    # The record has no exact copy of this header.
    replay = pipeline.replay()
    assert replay.exit_code == 4, replay.output
    assert "lacks transport" in replay.output
