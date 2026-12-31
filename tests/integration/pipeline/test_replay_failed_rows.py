"""Replay and verify repeat a row which failed before it sent any request."""

from __future__ import annotations

import json
import socket
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import respx
import yaml
from click.testing import Result
from sqlalchemy import select, update
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import calls_table, node_states_table, rows_table, runs_table, tokens_table, transform_errors_table
from elspeth.plugins.sinks.json_sink import JSONSink

_IP = "104.18.27.120"
_PRIVATE = "10.0.0.5"
_HTML = {"content-type": "text/html"}

# One name resolves to an address, fails with an error, or gives each answer in turn.
type Answer = str | OSError
type Names = dict[str, Answer | list[Answer]]


def _dns(names: Names, *, database_host: str | None = None) -> AbstractContextManager[Any]:
    turns = {host: iter(answer) for host, answer in names.items() if isinstance(answer, list)}
    getaddrinfo = socket.getaddrinfo

    def resolve(host: str, port: int | None, *args: Any, **kwargs: Any) -> list[tuple[object, ...]]:
        if database_host is not None and host == database_host and host not in names:
            return list(getaddrinfo(host, port, *args, **kwargs))
        answer = next(turns[host]) if host in turns else names[host]
        if isinstance(answer, OSError):
            raise answer
        assert isinstance(answer, str)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answer, port or 0))]

    return patch("socket.getaddrinfo", side_effect=resolve)


def _unknown() -> OSError:
    return socket.gaierror(socket.EAI_NONAME, "Name or service not known")


class _Pipeline:
    """One source, one transform and a sink for each outcome, run through the CLI."""

    def __init__(self, tmp_path: Path, plugin: str, options: dict[str, object], rows: list[dict[str, object]]) -> None:
        self.db_url = f"sqlite:///{tmp_path / 'landscape.db'}"
        self.artifacts = (tmp_path / "output.json", tmp_path / "failed.json")
        self.live_exit_code: int | None = None
        self._settings_path = tmp_path / "settings.yaml"
        source = tmp_path / "input.json"
        source.write_text(json.dumps(rows))
        observed = {"mode": "observed"}
        self.settings: dict[str, Any] = {
            "sources": {
                "primary": {
                    "plugin": "json",
                    "on_success": "source_out",
                    "options": {"path": str(source), "on_validation_failure": "discard", "schema": observed},
                }
            },
            "transforms": [
                {
                    "name": "fetch",
                    "plugin": plugin,
                    "input": "source_out",
                    "on_success": "output",
                    "on_error": "failed",
                    "options": {"schema": observed, **options},
                }
            ],
            "sinks": {
                name: {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {"path": str(path), "schema": observed},
                }
                for name, path in zip(("output", "failed"), self.artifacts, strict=True)
            },
            "landscape": {"url": self.db_url},
            "concurrency": {"max_workers": 1},
            "payload_store": {"base_path": str(tmp_path / "payloads")},
            "retry": {"max_attempts": 2, "initial_delay_seconds": 0.01, "max_delay_seconds": 0.1},
        }

    def invoke(self) -> Result:
        self._settings_path.write_text(yaml.safe_dump(self.settings, sort_keys=False))
        return CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(self._settings_path), "--execute", "--format", "json"])

    def live(self, names: Names) -> str:
        with _dns(names):
            result = self.invoke()
        assert '"event": "fatal"' not in result.output, result.output
        run_id = _run_id(result)
        self.live_exit_code = result.exit_code
        self.settings["replay_from"] = run_id
        return run_id

    def replay(self) -> Result:
        self.settings["run_mode"] = "replay"
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("replay resolved a name")),
            patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("replay opened a client")),
            patch.object(JSONSink, "commit_effect", side_effect=AssertionError("replay published a sink")),
        ):
            return self.invoke()

    def verify(self, names: Names) -> Result:
        self.settings["run_mode"] = "verify"
        with _dns(names), patch.object(JSONSink, "commit_effect", side_effect=AssertionError("verify published a sink")):
            return self.invoke()

    def database(self) -> LandscapeDB:
        return LandscapeDB.from_url(self.db_url, create_tables=False)

    def last_run(self) -> str:
        with self.database() as db, db.engine.connect() as connection:
            return str(connection.execute(select(runs_table.c.run_id).order_by(runs_table.c.started_at.desc())).scalars().first())

    def failures(self, run_id: str) -> list[tuple[int, str, dict[str, Any]]]:
        """Each failed row with its destination and its complete recorded reason."""
        with self.database() as db, db.engine.connect() as connection:
            found = connection.execute(
                select(rows_table.c.source_row_index, transform_errors_table.c.destination, transform_errors_table.c.error_details_json)
                .join(tokens_table, transform_errors_table.c.token_id == tokens_table.c.token_id)
                .join(rows_table, tokens_table.c.row_id == rows_table.c.row_id)
                .where(transform_errors_table.c.run_id == run_id)
                .order_by(rows_table.c.source_row_index)
            ).all()
        return [(index, destination, json.loads(details)) for index, destination, details in found]

    def attempts(self, run_id: str) -> list[tuple[int, int, str, int]]:
        """Each visit to the transform: row, attempt, status and number of calls."""
        with self.database() as db, db.engine.connect() as connection:
            states = connection.execute(
                select(rows_table.c.source_row_index, node_states_table)
                .join(tokens_table, node_states_table.c.token_id == tokens_table.c.token_id)
                .join(rows_table, tokens_table.c.row_id == rows_table.c.row_id)
                .where(node_states_table.c.run_id == run_id, node_states_table.c.node_id.like("transform_fetch_%"))
                .order_by(rows_table.c.source_row_index, node_states_table.c.attempt)
            ).all()
            calls = connection.execute(select(calls_table.c.state_id)).scalars().all()
        return [(state.source_row_index, state.attempt, state.status, calls.count(state.state_id)) for state in states]


def _run_id(result: Result) -> str:
    shown = f"exit code {result.exit_code}, {result.exception!r}, output:\n{result.output}"
    lines = result.output.strip().splitlines()
    assert lines and lines[-1].startswith("{"), shown
    last = json.loads(lines[-1])
    assert "run_id" in last, shown
    return str(last["run_id"])


def _assert_mismatch(result: Result, *, rows: int) -> None:
    assert result.exit_code == 2, result.output
    assert '"event": "verification_mismatch"' in result.output
    assert f"Verify row outcomes differ from the source run: {rows} rows" in result.output


def _assert_same_run(pipeline: _Pipeline, live: str, result: Result) -> None:
    assert not any(event in result.output for event in ('"event": "fatal"', '"event": "verification_mismatch"')), result.output
    assert result.exit_code == pipeline.live_exit_code, result.output
    run_id = _run_id(result)
    assert run_id != live
    assert pipeline.failures(run_id) == pipeline.failures(live)
    assert pipeline.attempts(run_id) == pipeline.attempts(live)


_WEB_SCRAPE: dict[str, object] = {
    "url_field": "url",
    "content_field": "page_content",
    "fingerprint_field": "page_fingerprint",
    "format": "text",
    "http": {"abuse_contact": "audit@example.org", "scraping_reason": "Replay test"},
}
_BLOB_FETCH: dict[str, object] = {
    "url_field": "url",
    "allowed_content_types": ["text/html"],
    "http": {"abuse_contact": "audit@example.org", "fetch_reason": "Replay test"},
}
_URL_ROWS: list[dict[str, object]] = [
    {"url": "https://found.example/page"},
    {"url": "https://unknown.example/page"},
    {"url": "https://private.example/page"},
    {"url": "https://user:word@found.example/page"},
    {"url": "http://169.254.169.254/page"},
]
_URL_CAUSES = [(1, "dns_failed"), (2, "blocked_range"), (3, "credentials_in_url"), (4, "always_blocked_range")]


def _names() -> Names:
    return {"found.example": _IP, "unknown.example": _unknown(), "private.example": _PRIVATE, "169.254.169.254": "169.254.169.254"}


@pytest.fixture
def pages() -> Any:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(f"https://{_IP}:443/page").respond(200, text="<p>page</p>", headers=_HTML)
        yield router


@pytest.mark.parametrize(("plugin", "options"), [("web_scrape", _WEB_SCRAPE), ("blob_fetch", _BLOB_FETCH)], ids=["web", "blob"])
def test_refused_urls_replay_and_verify_as_the_same_failures(
    tmp_path: Path, pages: respx.MockRouter, plugin: str, options: dict[str, object]
) -> None:
    pipeline = _Pipeline(tmp_path, plugin, options, _URL_ROWS)
    live = pipeline.live(_names())
    failures = pipeline.failures(live)
    assert [(index, reason["cause"]) for index, _destination, reason in failures] == _URL_CAUSES
    assert {destination for _index, destination, _reason in failures} == {"failed"}
    artifacts = [path.read_bytes() for path in pipeline.artifacts]

    _assert_same_run(pipeline, live, pipeline.replay())
    sent = len(pages.calls)
    _assert_same_run(pipeline, live, pipeline.verify(_names()))
    assert len(pages.calls) == sent + 1
    assert [path.read_bytes() for path in pipeline.artifacts] == artifacts


@pytest.mark.parametrize(("plugin", "options"), [("web_scrape", _WEB_SCRAPE), ("blob_fetch", _BLOB_FETCH)], ids=["web", "blob"])
@pytest.mark.parametrize("now", [_IP, _PRIVATE], ids=["resolves", "other-refusal"])
def test_verify_reports_a_changed_url_refusal_without_a_request(
    tmp_path: Path, pages: respx.MockRouter, plugin: str, options: dict[str, object], now: str
) -> None:
    rows = [*_URL_ROWS, {"url": "https://found.example/page?last"}]
    pipeline = _Pipeline(tmp_path, plugin, options, rows)
    live = pipeline.live(_names())
    sent = len(pages.calls)

    result = pipeline.verify({**_names(), "unknown.example": now})

    _assert_mismatch(result, rows=1)
    assert len(pages.calls) == sent + 2  # the rows before and after it
    run_id = pipeline.last_run()
    assert pipeline.attempts(run_id) == pipeline.attempts(live)
    failures = pipeline.failures(run_id)
    assert failures[1:] == pipeline.failures(live)[1:]
    index, _destination, reason = failures[0]
    assert (index, reason["error_type"]) == (1, "VerificationMismatchError" if now == _IP else "SSRFBlockedError")


def test_verify_counts_each_changed_row(tmp_path: Path, pages: respx.MockRouter) -> None:
    pipeline = _Pipeline(tmp_path, "web_scrape", _WEB_SCRAPE, _URL_ROWS)
    pipeline.live(_names())
    _assert_mismatch(pipeline.verify({**_names(), "unknown.example": _IP, "private.example": _unknown()}), rows=2)


def test_verify_uses_the_allowed_ranges_for_a_refused_url(tmp_path: Path, pages: respx.MockRouter) -> None:
    http = {"abuse_contact": "audit@example.org", "scraping_reason": "Replay test", "allowed_hosts": [f"{_PRIVATE}/32"]}
    pipeline = _Pipeline(tmp_path, "web_scrape", {**_WEB_SCRAPE, "http": http}, _URL_ROWS[:2])
    pipeline.live(_names())

    result = pipeline.verify({**_names(), "unknown.example": _PRIVATE})

    _assert_mismatch(result, rows=1)
    ((_index, _destination, reason),) = pipeline.failures(pipeline.last_run())
    assert reason["error_type"] == "VerificationMismatchError"  # the address is allowed here


def test_page_refused_after_a_delivered_page_replays_and_verifies(tmp_path: Path) -> None:
    options = {
        **_WEB_SCRAPE,
        "format": "raw",
        "pagination": {"mode": "next_link_css", "next_link_selector": "a.next"},
        "http": {"abuse_contact": "audit@example.org", "scraping_reason": "Replay test", "allowed_origins": ["https://found.example"]},
    }
    pipeline = _Pipeline(tmp_path, "web_scrape", options, [{"url": f"https://found.example/{page}"} for page in ("last", "page")])

    def names() -> Names:
        return {"found.example": [_IP, _IP, _unknown()]}

    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"https://{_IP}:443/last").respond(200, text="<p>last</p>", headers=_HTML)
        router.get(f"https://{_IP}:443/page").respond(200, text='<a class="next" href="/two">next</a>', headers=_HTML)
        live = pipeline.live(names())
        ((_index, _destination, reason),) = pipeline.failures(live)
        assert reason["cause"] == "dns_failed"
        assert pipeline.attempts(live) == [(0, 0, "completed", 1), (1, 0, "failed", 1)]
        replay = pipeline.replay()
        verify = pipeline.verify(names())
        changed = pipeline.verify({"found.example": _IP})
    for result in (replay, verify):
        _assert_same_run(pipeline, live, result)
    _assert_mismatch(changed, rows=1)
    ((_index, _destination, now),) = pipeline.failures(pipeline.last_run())
    assert now["error_type"] == "VerificationMismatchError"
    assert now["response"]["pagination_pages"][-1]["stop"] == "not_followed"


_SEARCH = {"output_prefix": "kb", "query_field": "question", "endpoint": "https://kb.search.windows.net", "index": "docs"}
_SEARCH_HOST = "kb.search.windows.net"
_SEARCH_ROWS: list[dict[str, object]] = [{"question": name} for name in ("found", "retried", "unknown", "private", "last")]


def _search_names() -> Names:
    # The readiness check, then one lookup for each attempt.
    return {_SEARCH_HOST: [_IP, _IP, _unknown(), _IP, _unknown(), _unknown(), _PRIVATE, _IP]}


@pytest.fixture
def search(monkeypatch: pytest.MonkeyPatch) -> Any:
    # Development mode omits the credential header which a replay requires.
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(url__regex=r".*/\$count.*").respond(200, text="3")
        router.post(url__regex=r".*/search\?.*").respond(200, json={"value": [{"id": "doc", "content": "text", "@search.score": 5}]})
        yield router


class _Credential:
    """A managed identity which gives each token or failure in turn."""

    def __init__(self, *answers: str | Exception) -> None:
        self._answers = iter(answers)

    def get_token(self, *_scopes: str) -> SimpleNamespace:
        answer = next(self._answers)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(token=answer)

    def close(self) -> None:
        pass


def _identity(managed: bool, *answers: str | Exception) -> AbstractContextManager[Any]:
    return patch("azure.identity.ManagedIdentityCredential", return_value=_Credential(*answers)) if managed else nullcontext()


@pytest.mark.parametrize("managed", [False, True], ids=["api-key", "managed-identity"])
def test_refused_search_endpoint_replays_and_verifies_each_attempt(tmp_path: Path, search: respx.MockRouter, managed: bool) -> None:
    credential: dict[str, object] = {"use_managed_identity": True} if managed else {"api_key": "test-key"}
    pipeline = _Pipeline(tmp_path, "azure_ai_search", {**_SEARCH, **credential}, _SEARCH_ROWS)
    with _identity(managed, *["live-token"] * 4):
        live = pipeline.live(_search_names())
    assert pipeline.attempts(live) == [
        (0, 0, "completed", 1),
        (1, 0, "failed", 0),
        (1, 1, "completed", 1),
        (2, 0, "failed", 0),
        (2, 1, "failed", 0),
        (3, 0, "failed", 0),
        (4, 0, "completed", 1),
    ]
    assert [index for index, _destination, _reason in pipeline.failures(live)] == [2, 3]

    _assert_same_run(pipeline, live, pipeline.replay())
    sent = len(search.calls)
    with _identity(managed, *["verify-token"] * 4):
        _assert_same_run(pipeline, live, pipeline.verify(_search_names()))
    assert len(search.calls) == sent + 4


@pytest.mark.parametrize("managed", [False, True], ids=["api-key", "managed-identity"])
@pytest.mark.parametrize("now", [_IP, _PRIVATE], ids=["resolves", "other-refusal"])
def test_verify_reports_a_changed_search_refusal_without_a_request(
    tmp_path: Path, search: respx.MockRouter, now: str, managed: bool
) -> None:
    credential: dict[str, object] = {"use_managed_identity": True} if managed else {"api_key": "test-key"}
    pipeline = _Pipeline(tmp_path, "azure_ai_search", {**_SEARCH, **credential}, _SEARCH_ROWS[:3])
    with _identity(managed, "token", "token", "token"):
        live = pipeline.live({_SEARCH_HOST: [_IP, _IP, _unknown(), _unknown(), _IP]})
    sent = len(search.calls)

    # No fourth token: the row which failed before is not given one.
    with _identity(managed, "token", "token", "token"):
        result = pipeline.verify({_SEARCH_HOST: [_IP, _IP, now, _IP]})

    _assert_mismatch(result, rows=1)
    assert len(search.calls) == sent + 3  # the readiness check and the rows before and after it
    run_id = pipeline.last_run()
    assert pipeline.attempts(live) == [(0, 0, "completed", 1), (1, 0, "failed", 0), (1, 1, "failed", 0), (2, 0, "completed", 1)]
    assert pipeline.attempts(run_id) == [(0, 0, "completed", 1), (1, 0, "failed", 0), (2, 0, "completed", 1)]


@pytest.mark.parametrize("answer", ["error", "empty", "invalid"])
def test_search_without_a_token_replays_and_verifies(tmp_path: Path, search: respx.MockRouter, answer: str) -> None:
    from azure.core.exceptions import ClientAuthenticationError

    pipeline = _Pipeline(tmp_path, "azure_ai_search", {**_SEARCH, "use_managed_identity": True}, _SEARCH_ROWS[:2])
    answers: dict[str, str | Exception] = {
        "error": ClientAuthenticationError("identity endpoint is unavailable"),
        "empty": "",
        "invalid": "two\nlines",
    }
    refused = answers[answer]
    with _identity(True, "token", refused, "token"):
        live = pipeline.live({_SEARCH_HOST: _IP})
    assert pipeline.attempts(live) == [(0, 0, "failed", 0), (1, 0, "completed", 1)]

    _assert_same_run(pipeline, live, pipeline.replay())
    with _identity(True, "token", refused, "token"):
        _assert_same_run(pipeline, live, pipeline.verify({_SEARCH_HOST: _IP}))
    sent = len(search.calls)
    with _identity(True, "token", "token", "token"):
        changed = pipeline.verify({_SEARCH_HOST: _IP})
    _assert_mismatch(changed, rows=1)
    assert len(search.calls) == sent + 2  # the readiness check and the row after it
    # The lookup fails now, which a live run would retry. The source row has no second attempt.
    with _identity(True, "token", "token"):
        _assert_mismatch(pipeline.verify({_SEARCH_HOST: [_IP, _unknown(), _IP]}), rows=1)
    assert pipeline.attempts(pipeline.last_run()) == pipeline.attempts(live)


@pytest.mark.parametrize("damage", ["no-failure", "other-failure", "unknown-cause", "completed"])
@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_row_without_an_address_or_a_recorded_refusal_still_stops(tmp_path: Path, pages: respx.MockRouter, damage: str, mode: str) -> None:
    pipeline = _Pipeline(tmp_path, "web_scrape", _WEB_SCRAPE, _URL_ROWS[:2])
    live = pipeline.live(_names())
    ((_index, _destination, reason),) = pipeline.failures(live)
    values: dict[str, object] = {
        "no-failure": {"error_json": None},
        "other-failure": {"error_json": json.dumps({"reason": "api_error", "error": "HTTP 500"})},
        "unknown-cause": {"error_json": json.dumps({**reason, "cause": "invalid_port"}, sort_keys=True, separators=(",", ":"))},
        "completed": {"status": "completed", "error_json": None, "output_hash": "0" * 64},
    }[damage]
    with pipeline.database() as db, db.engine.begin() as connection:
        changed = connection.execute(
            update(node_states_table)
            .where(
                node_states_table.c.run_id == live,
                node_states_table.c.node_id.like("transform_fetch_%"),
                node_states_table.c.status == "failed",
            )
            .values(**values)
        )
        assert changed.rowcount == 1

    sent = len(pages.calls)
    result = pipeline.replay() if mode == "replay" else pipeline.verify(_names())

    assert result.exit_code == 4, result.output
    assert '"error_type": "AuditIntegrityError"' in result.output
    assert len(pages.calls) <= sent + 1  # at most the row before it
