"""Replay and verify stop when the calls of a failed row do not agree with what the row recorded."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import Connection, delete, insert, select, update

from elspeth.core.landscape.schema import calls_table, node_states_table
from tests.integration.pipeline.test_replay_failed_redirects import _OTHER_IP
from tests.integration.pipeline.test_replay_failed_rows import (
    _BLOB_FETCH,
    _HTML,
    _IP,
    _PRIVATE,
    _SEARCH,
    _SEARCH_HOST,
    _SEARCH_ROWS,
    _WEB_SCRAPE,
    Names,
    _Pipeline,
    _unknown,
)

_LIMIT = 100.0
_MODES = pytest.mark.parametrize("mode", ["replay", "verify"])


@pytest.fixture
def server() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(f"https://{_IP}:443/last").respond(200, text="<p>last</p>", headers=_HTML)
        for page, following in (("page", "two"), ("two", "three"), ("three", "four")):
            text = f'<p>{page}</p><a class="next" href="/{following}">next</a>'
            router.get(f"https://{_IP}:443/{page}", name=page).respond(200, text=text, headers=_HTML)
        router.get(f"https://{_IP}:443/away").respond(302, headers={"location": "https://hop.example/one"})
        router.get(f"https://{_OTHER_IP}:443/one").respond(302, headers={"location": "/two"})
        router.get(f"https://{_OTHER_IP}:443/two").respond(302, headers={"location": "https://other.example/x"})
        yield router


def _pipeline(tmp_path: Path, plugin: str, options: dict[str, object], *pages: str) -> _Pipeline:
    pipeline = _Pipeline(tmp_path, plugin, options, [{"url": f"https://found.example/{page}"} for page in pages])
    pipeline.settings["rate_limit"] = {"enabled": False}
    return pipeline


def _paginated(tmp_path: Path, *, max_pages: int = 5) -> _Pipeline:
    pagination = {
        "mode": "next_link_css",
        "next_link_selector": "a.next",
        "max_pages": max_pages,
        "max_elapsed_seconds": _LIMIT,
    }
    http = {"abuse_contact": "audit@example.org", "scraping_reason": "Replay test", "allowed_origins": ["https://found.example"]}
    return _pipeline(tmp_path, "web_scrape", {**_WEB_SCRAPE, "format": "raw", "pagination": pagination, "http": http}, "last", "page")


def _damage_calls(pipeline: _Pipeline, live: str, damage: str, *, expected: int) -> None:
    """Remove one call of the last failed row by its position, or record one twice."""
    with pipeline.database() as db, db.engine.begin() as connection:
        calls = connection.execute(
            select(calls_table).where(calls_table.c.state_id == _failed_state(connection, live)).order_by(calls_table.c.call_index)
        ).all()
        assert len(calls) == expected
        if damage == "duplicate":
            copy = {**calls[-1]._mapping, "call_id": "d" * 32, "call_index": calls[-1].call_index + 1}
            assert connection.execute(insert(calls_table).values(copy)).rowcount == 1
            return
        gone = calls[{"first": 0, "middle": 1, "last": -1}[damage]]
        assert connection.execute(delete(calls_table).where(calls_table.c.call_id == gone.call_id)).rowcount == 1


def _damage_pages(pipeline: _Pipeline, live: str, damage: str) -> None:
    """Change the delivered pages in the recorded reason of the failed row."""
    with pipeline.database() as db, db.engine.begin() as connection:
        state = _failed_state(connection, live)
        stored = connection.execute(select(node_states_table.c.error_json).where(node_states_table.c.state_id == state)).scalar_one()
        reason = json.loads(stored)
        pages = reason["response"]["pagination_pages"]
        if damage == "page-less":
            pages.pop()
        elif damage == "page-more":
            pages.append({**pages[-1], "number": len(pages) + 1})
        elif damage == "other-page":
            pages[-1]["response_ref"] = "0" * 64
        elif damage == "other-stop":
            pages[-1]["stop"] = "no_next"
        else:
            assert damage == "no-pages"
            del reason["response"]
        text = json.dumps(reason, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        changed = connection.execute(update(node_states_table).where(node_states_table.c.state_id == state).values(error_json=text))
        assert changed.rowcount == 1


def _failed_state(connection: Connection, run_id: str) -> str:
    """The last failed visit to the transform."""
    states = connection.execute(
        select(node_states_table.c.state_id)
        .where(
            node_states_table.c.run_id == run_id,
            node_states_table.c.node_id.like("transform_fetch_%"),
            node_states_table.c.status == "failed",
        )
        .order_by(node_states_table.c.started_at)
    )
    return str(states.scalars().all()[-1])


def _assert_stops(pipeline: _Pipeline, mode: str, names: Names) -> str:
    result = pipeline.replay() if mode == "replay" else pipeline.verify(names)
    assert result.exit_code == 4, result.output
    assert '"error_type": "AuditIntegrityError"' in result.output
    return result.output


_PAGES_THEN_REFUSED = [(1, "first"), (3, "first"), (3, "middle"), (3, "last"), (3, "duplicate")]


def _page_names(delivered: int) -> Names:
    # One lookup for the row before, one for each delivered page, then the refused one.
    return {"found.example": [_IP] * (1 + delivered) + [_unknown()] * 4}


@_MODES
@pytest.mark.parametrize(("delivered", "damage"), _PAGES_THEN_REFUSED)
def test_refused_page_needs_the_call_of_each_delivered_page(
    tmp_path: Path, server: respx.MockRouter, mode: str, delivered: int, damage: str
) -> None:
    pipeline = _paginated(tmp_path)
    live = pipeline.live(_page_names(delivered))
    _damage_calls(pipeline, live, damage, expected=delivered)
    # The name can fail at an earlier page now, so that verify meets the same refusal there.
    _assert_stops(pipeline, mode, _page_names(delivered - 1) if damage == "last" or delivered == 1 else _page_names(delivered))


@_MODES
@pytest.mark.parametrize("damage", ["page-less", "page-more", "no-pages"])
def test_refused_page_needs_the_recorded_number_of_pages(tmp_path: Path, server: respx.MockRouter, mode: str, damage: str) -> None:
    pipeline = _paginated(tmp_path)
    live = pipeline.live(_page_names(3))
    _damage_pages(pipeline, live, damage)
    _assert_stops(pipeline, mode, _page_names(3))


def test_replay_of_a_refused_page_needs_the_recorded_content(tmp_path: Path, server: respx.MockRouter) -> None:
    pipeline = _paginated(tmp_path)
    live = pipeline.live(_page_names(3))
    _damage_pages(pipeline, live, "other-page")
    _assert_stops(pipeline, "replay", {})


@_MODES
@pytest.mark.parametrize("damage", ["first", "middle", "last", "duplicate"])
@pytest.mark.parametrize(("plugin", "options"), [("web_scrape", _WEB_SCRAPE), ("blob_fetch", _BLOB_FETCH)], ids=["web", "blob"])
def test_refused_redirect_needs_each_recorded_request(
    tmp_path: Path, server: respx.MockRouter, mode: str, plugin: str, options: dict[str, object], damage: str
) -> None:
    pipeline = _pipeline(tmp_path, plugin, options, "last", "away")
    names: Names = {"found.example": _IP, "hop.example": _OTHER_IP, "other.example": _PRIVATE}
    live = pipeline.live(names)
    # Two sent redirects, the refused one, and the first request.
    _damage_calls(pipeline, live, damage, expected=4)
    _assert_stops(pipeline, mode, names)


@_MODES
@pytest.mark.parametrize("damage", ["last", "duplicate"])
@pytest.mark.parametrize(("plugin", "options"), [("web_scrape", _WEB_SCRAPE), ("blob_fetch", _BLOB_FETCH)], ids=["web", "blob"])
def test_failed_request_is_not_a_refused_url(
    tmp_path: Path, server: respx.MockRouter, mode: str, plugin: str, options: dict[str, object], damage: str
) -> None:
    server["page"].respond(404, headers=_HTML)
    pipeline = _pipeline(tmp_path, plugin, options, "last", "page")
    live = pipeline.live({"found.example": _IP})
    _damage_calls(pipeline, live, damage, expected=1)
    _assert_stops(pipeline, mode, {"found.example": [_IP, _unknown()] if damage == "last" else _IP})


@_MODES
@pytest.mark.parametrize(("plugin", "options"), [("web_scrape", _WEB_SCRAPE), ("blob_fetch", _BLOB_FETCH)], ids=["web", "blob"])
def test_refused_url_with_a_call_is_corrupt(
    tmp_path: Path, server: respx.MockRouter, mode: str, plugin: str, options: dict[str, object]
) -> None:
    pipeline = _pipeline(tmp_path, plugin, options, "last", "page")
    names: Names = {"found.example": [_IP, _unknown(), _unknown()]}
    live = pipeline.live(names)
    _give_failed_row_a_call(pipeline, live)
    _assert_stops(pipeline, mode, {"found.example": [_IP, _unknown(), _unknown()]})


def _give_failed_row_a_call(pipeline: _Pipeline, live: str) -> None:
    with pipeline.database() as db, db.engine.begin() as connection:
        state = _failed_state(connection, live)
        call = connection.execute(select(calls_table).where(calls_table.c.state_id.is_not(None))).first()
        assert call is not None and call.state_id != state
        copy = {**call._mapping, "call_id": "d" * 32, "state_id": state, "call_index": 0}
        assert connection.execute(insert(calls_table).values(copy)).rowcount == 1


@_MODES
@pytest.mark.parametrize("damage", ["last", "duplicate", "refused-with-call"])
def test_search_failure_must_agree_with_its_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, damage: str) -> None:
    # Development mode omits the credential header which a replay requires.
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    refused = damage == "refused-with-call"
    found = httpx.Response(200, json={"value": [{"id": "doc", "content": "text", "@search.score": 5}]})
    pipeline = _Pipeline(tmp_path, "azure_ai_search", {**_SEARCH, "api_key": "test-key"}, _SEARCH_ROWS[:2])

    def names(second: Any) -> Names:
        # The readiness check, the first row, then the second.
        return {_SEARCH_HOST: [_IP, _IP, second, second]}

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(url__regex=r".*/\$count.*").respond(200, text="3")
        router.post(url__regex=r".*/search\?.*").mock(side_effect=[found, httpx.Response(400), found, httpx.Response(400)])
        live = pipeline.live(names(_PRIVATE if refused else _IP))
        if refused:
            _give_failed_row_a_call(pipeline, live)
        else:
            _damage_calls(pipeline, live, damage, expected=1)
        _assert_stops(pipeline, mode, names(_IP if damage == "duplicate" else _PRIVATE))
