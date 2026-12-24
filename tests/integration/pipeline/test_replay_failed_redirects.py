"""Replay and verify repeat a row which failed while it followed a redirect."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select, update

from elspeth.core.landscape.schema import calls_table, node_states_table
from tests.integration.pipeline.test_replay_failed_rows import (
    _BLOB_FETCH,
    _HTML,
    _IP,
    _PRIVATE,
    _WEB_SCRAPE,
    Names,
    _assert_same_run,
    _Pipeline,
    _unknown,
)

_OTHER_IP = "104.18.27.121"
_ROWS: list[dict[str, object]] = [{"url": f"https://found.example/{page}"} for page in ("last", "page")]
_PLUGINS = pytest.mark.parametrize(("plugin", "options"), [("web_scrape", _WEB_SCRAPE), ("blob_fetch", _BLOB_FETCH)], ids=["web", "blob"])

type Calls = list[tuple[int, str, str, dict[str, Any] | None]]


def _names(other: str | OSError = _OTHER_IP) -> Names:
    return {"found.example": _IP, "other.example": other, "hop.example": _OTHER_IP}


def _pipeline(tmp_path: Path, plugin: str, options: dict[str, object]) -> _Pipeline:
    pipeline = _Pipeline(tmp_path, plugin, options, _ROWS)
    pipeline.settings["rate_limit"] = {"enabled": False}
    return pipeline


def _calls(pipeline: _Pipeline, run_id: str) -> Calls:
    """Each call of the transform with its complete recorded error."""
    with pipeline.database() as db, db.engine.connect() as connection:
        found = connection.execute(
            select(calls_table.c.call_index, calls_table.c.call_type, calls_table.c.status, calls_table.c.error_json)
            .join(node_states_table, calls_table.c.state_id == node_states_table.c.state_id)
            .where(node_states_table.c.run_id == run_id, node_states_table.c.node_id.like("transform_fetch_%"))
            .order_by(node_states_table.c.started_at, calls_table.c.call_index)
        ).all()
    return [(index, kind, status, None if error is None else json.loads(error)) for index, kind, status, error in found]


def _parent_error(pipeline: _Pipeline, run_id: str) -> dict[str, Any]:
    """The error of the last request which was not itself a redirect."""
    error = [error for _index, kind, _status, error in _calls(pipeline, run_id) if kind == "http"][-1]
    assert error is not None
    return error


def _routes(router: respx.MockRouter, *, status: int = 302, location: str | bytes | tuple[str, ...]) -> None:
    fields = location if isinstance(location, tuple) else (location,)
    router.get(f"https://{_IP}:443/last").respond(200, text="<p>last</p>", headers=_HTML)
    router.get(f"https://{_IP}:443/page").mock(
        return_value=httpx.Response(status, headers=[(b"location", _raw(field)) for field in fields])
    )
    router.get(f"https://{_OTHER_IP}:443/hop").respond(301, headers={"location": "https://other.example/x"})
    router.get(f"https://{_OTHER_IP}:443/twice").mock(return_value=httpx.Response(302, headers=[("location", "/x"), ("location", "/y")]))
    router.get(f"https://{_OTHER_IP}:443/refuse").mock(side_effect=httpx.ConnectError("connection refused"))
    router.get(f"https://{_OTHER_IP}:443/bad").mock(return_value=httpx.Response(302, headers=[(b"location", b"/caf\xe9")]))


def _raw(location: str | bytes) -> bytes:
    return location if isinstance(location, bytes) else location.encode("ascii")


@pytest.fixture
def server() -> Any:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield router


@_PLUGINS
@pytest.mark.parametrize(
    ("location", "other", "error"),
    [
        ("https://other.example/x", _PRIVATE, {"type": "SSRFBlockedError", "url_refusal": "blocked_range"}),
        ("https://other.example/x", _unknown(), {"type": "NetworkError", "url_refusal": "dns_failed"}),
        ("https://hop.example/hop", _PRIVATE, {"type": "SSRFBlockedError", "url_refusal": "blocked_range"}),
        ("ftp://other.example/x", _OTHER_IP, {"type": "SSRFBlockedError", "url_refusal": "forbidden_scheme"}),
        (b"/caf\xe9", _OTHER_IP, {"type": "SSRFBlockedError", "url_refusal": "malformed_url"}),
        ("https://hop.example/bad", _OTHER_IP, {"type": "SSRFBlockedError", "url_refusal": "malformed_url"}),
        (("https://hop.example/x", "https://other.example/y"), _OTHER_IP, {"type": "SSRFBlockedError", "url_refusal": "malformed_url"}),
        ("https://hop.example/x, https://other.example/y", _OTHER_IP, {"type": "SSRFBlockedError", "url_refusal": "malformed_url"}),
        ("https://hop.example/twice", _OTHER_IP, {"type": "SSRFBlockedError", "url_refusal": "malformed_url"}),
        ("https://hop.example/refuse", _OTHER_IP, {"type": "ConnectError"}),
        ("/page", _OTHER_IP, {"type": "TooManyRedirects"}),
    ],
    ids=[
        "private",
        "unknown",
        "second-hop",
        "scheme",
        "malformed",
        "malformed-second",
        "two-targets",
        "two-targets-in-one-field",
        "two-targets-second",
        "no-connection",
        "too-many",
    ],
)
def test_failed_redirect_replays_and_verifies_as_the_same_failure(
    tmp_path: Path,
    server: respx.MockRouter,
    plugin: str,
    options: dict[str, object],
    location: str | bytes | tuple[str, ...],
    other: str | OSError,
    error: dict[str, str],
) -> None:
    _routes(server, location=location)
    pipeline = _pipeline(tmp_path, plugin, options)
    live = pipeline.live(_names(other))
    ((index, destination, _reason),) = pipeline.failures(live)
    assert (index, destination) == (1, "failed")
    artifacts = [path.read_bytes() for path in pipeline.artifacts]

    _same(pipeline, live, pipeline.replay)
    _same(pipeline, live, lambda: pipeline.verify(_names(other)))
    assert [path.read_bytes() for path in pipeline.artifacts] == artifacts
    parent = _parent_error(pipeline, live)
    assert {key: value for key, value in parent.items() if key != "message"} == error


def _same(pipeline: _Pipeline, live: str, run: Callable[[], Any]) -> None:
    result = run()
    _assert_same_run(pipeline, live, result)
    run_id = str(json.loads(result.output.strip().splitlines()[-1])["run_id"])
    assert _calls(pipeline, run_id) == _calls(pipeline, live)


@pytest.mark.parametrize(("plugin", "contact"), [("web_scrape", _WEB_SCRAPE), ("blob_fetch", _BLOB_FETCH)], ids=["web", "blob"])
def test_redirect_to_an_unlisted_origin_replays_and_verifies(
    tmp_path: Path, server: respx.MockRouter, plugin: str, contact: dict[str, Any]
) -> None:
    _routes(server, location="https://other.example/x")
    options = {**contact, "http": {**contact["http"], "allowed_origins": ["https://found.example"]}}
    pipeline = _pipeline(tmp_path, plugin, options)
    live = pipeline.live(_names())

    _same(pipeline, live, pipeline.replay)
    _same(pipeline, live, lambda: pipeline.verify(_names()))
    assert _parent_error(pipeline, live)["url_refusal"] == "origin_not_allowed"


@_PLUGINS
def test_verify_reports_a_redirect_refused_for_another_reason(
    tmp_path: Path, server: respx.MockRouter, plugin: str, options: dict[str, object]
) -> None:
    _routes(server, location="https://other.example/x")
    pipeline = _pipeline(tmp_path, plugin, options)
    pipeline.live(_names(_PRIVATE))

    result = pipeline.verify(_names("169.254.169.254"))

    assert result.exit_code == 2, result.output
    assert '"event": "verification_mismatch"' in result.output


@_PLUGINS
def test_redirect_record_without_the_kind_of_refusal_still_stops(
    tmp_path: Path, server: respx.MockRouter, plugin: str, options: dict[str, object]
) -> None:
    _routes(server, location="https://other.example/x")
    pipeline = _pipeline(tmp_path, plugin, options)
    live = pipeline.live(_names(_PRIVATE))
    with pipeline.database() as db, db.engine.begin() as connection:
        for call_id, stored in connection.execute(
            select(calls_table.c.call_id, calls_table.c.error_json).where(calls_table.c.error_json.is_not(None))
        ).all():
            error = json.loads(stored)
            error.pop("url_refusal", None)
            connection.execute(
                update(calls_table)
                .where(calls_table.c.call_id == call_id)
                .values(error_json=json.dumps(error, sort_keys=True, separators=(",", ":")))
            )
    assert "url_refusal" not in str(_calls(pipeline, live))

    result = pipeline.replay()

    assert result.exit_code == 4, result.output
    assert '"error_type": "AuditIntegrityError"' in result.output
