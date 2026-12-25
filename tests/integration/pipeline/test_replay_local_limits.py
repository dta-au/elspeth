"""Replay and verify repeat a row which a limit of its own process ended, never by the speed of their machine.

The search pattern and the prompt template of a row run in worker processes with
a time limit. They make no call, so only the reason of the row records the limit.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select, update

from elspeth.contracts.hashing import canonical_json
from elspeth.core.landscape.schema import calls_table, node_states_table
from elspeth.plugins.infrastructure import templates
from elspeth.plugins.infrastructure.templates import TemplateError, TemplateWorkerLostError
from elspeth.plugins.transforms.rag import query as rag_query
from tests.fixtures.generation import completion
from tests.integration.pipeline.test_replay_damaged_calls import _MODES, _assert_stops, _failed_state
from tests.integration.pipeline.test_replay_failed_rows import _IP, _SEARCH, _SEARCH_HOST, Names, _assert_same_run, _Pipeline

_NAMES: Names = {_SEARCH_HOST: _IP}
_TEXTS = ("one", "SLOW", "last")
_REASON: dict[str, object] = {"reason": "regex_timeout", "field": "question", "pattern": "find (.+)", "max_seconds": 5.0}


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")


class _Service:
    """Counts the requests of the rows. ``answer`` is what the search finds for the marked row."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.answer = "text"

    def search(self, request: httpx.Request) -> httpx.Response:
        text = json.loads(request.content)["search"]
        self.requests.append(text)
        found = {"id": "doc", "content": self.answer if text == "last" else "text", "@search.score": 5}
        return httpx.Response(200, json={"value": [found]})

    def generate(self, request: httpx.Request) -> httpx.Response:
        if b"smoke test" in request.content:
            return completion("ready")
        prompt = json.loads(request.content)["messages"][-1]["content"]
        self.requests.append(prompt)
        return self.generation(prompt)

    def generation(self, prompt: str) -> httpx.Response:
        """What the model answers to a prompt."""
        return completion('{"score": 1}')

    def restart(self) -> list[str]:
        sent, self.requests = self.requests, []
        return sent


@pytest.fixture
def service() -> Iterator[_Service]:
    found = _Service()
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(url__regex=r".*/\$count.*").respond(200, text="3")
        router.post(url__regex=r".*/search\?.*").mock(side_effect=found.search)
        router.post(url__regex=r".*/chat/completions.*").mock(side_effect=found.generate)
        yield found


class _Worker:
    """The regex worker. While ``slow``, the marked text takes longer than any limit."""

    def __init__(self) -> None:
        self.slow = True
        self.searched: list[str] = []
        self._processes: dict[int, object] = {}

    def submit(self, search: Callable[..., Any], pattern: object, text: str) -> Future[Any]:
        self.searched.append(text)
        worker = self

        class _Search(Future[Any]):
            def result(self, timeout: float | None = None) -> Any:
                if worker.slow and "SLOW" in text and timeout is not None:
                    raise FuturesTimeoutError
                return search(pattern, text)

        return _Search()

    def shutdown(self, *_args: object, **_options: object) -> None:
        pass


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> _Worker:
    found = _Worker()
    monkeypatch.setattr(rag_query, "ProcessPoolExecutor", lambda **_options: found)
    return found


def _pipeline(tmp_path: Path, plugin: str, options: dict[str, Any], rows: list[dict[str, object]]) -> _Pipeline:
    pipeline = _Pipeline(tmp_path, plugin, options, rows)
    pipeline.settings["rate_limit"] = {"enabled": False}
    return pipeline


def _searched(tmp_path: Path) -> _Pipeline:
    options = {**_SEARCH, "api_key": "test-key", "search_mode": "keyword", "query_pattern": _REASON["pattern"]}
    return _pipeline(tmp_path, "azure_ai_search", options, [{"question": f"find {text}"} for text in _TEXTS])


# --- Search pattern ---------------------------------------------------------


def test_row_with_a_slow_search_pattern_replays_and_verifies(tmp_path: Path, service: _Service, worker: _Worker) -> None:
    pipeline = _searched(tmp_path)
    live = pipeline.live(_NAMES)
    assert pipeline.failures(live) == [(1, "failed", _REASON)]
    assert service.restart() == ["one", "last"]

    worker.slow = False
    _assert_same_run(pipeline, live, pipeline.replay())
    assert service.restart() == []
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert service.restart() == ["one", "last"]


def test_a_slower_replay_or_verify_keeps_a_row_whose_search_pattern_was_in_time(tmp_path: Path, service: _Service, worker: _Worker) -> None:
    pipeline = _searched(tmp_path)
    worker.slow = False
    live = pipeline.live(_NAMES)
    assert pipeline.failures(live) == []
    worker.slow = True
    _assert_same_run(pipeline, live, pipeline.replay())
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))


def test_verify_still_reports_another_answer_in_a_run_with_a_slow_search_pattern(
    tmp_path: Path, service: _Service, worker: _Worker
) -> None:
    pipeline = _searched(tmp_path)
    live = pipeline.live(_NAMES)
    service.answer = "other text"
    result = pipeline.verify(_NAMES)
    assert result.exit_code == 2, result.output
    assert '"event": "verification_mismatch"' in result.output
    assert pipeline.failures(pipeline.last_run()) == pipeline.failures(live)


def _change_reason(pipeline: _Pipeline, live: str, change: dict[str, object]) -> None:
    with pipeline.database() as db, db.engine.begin() as connection:
        row = node_states_table.c.state_id == _failed_state(connection, live)
        reason = json.loads(connection.execute(select(node_states_table.c.error_json).where(row)).scalar_one())
        text = json.dumps({**reason, **change}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert connection.execute(update(node_states_table).where(row).values(error_json=text)).rowcount == 1


@_MODES
@pytest.mark.parametrize(
    "change",
    [{"reason": "no_regex_match"}, {"field": "other"}, {"pattern": ".+"}, {"max_seconds": 1}, {"more": 1}],
    ids=["no-limit", "field", "pattern", "max", "extra"],
)
def test_slow_search_pattern_must_agree_with_the_recorded_reason(
    tmp_path: Path, service: _Service, worker: _Worker, mode: str, change: dict[str, object]
) -> None:
    pipeline = _searched(tmp_path)
    _change_reason(pipeline, pipeline.live(_NAMES), change)
    worker.slow = False
    _assert_stops(pipeline, mode, _NAMES)


@_MODES
def test_slow_search_pattern_must_agree_with_the_recorded_calls(tmp_path: Path, service: _Service, worker: _Worker, mode: str) -> None:
    """The recorded reason says that the row sent nothing, but the row has a call."""
    pipeline = _searched(tmp_path)
    worker.slow = False
    pipeline.live(_NAMES)
    with pipeline.database() as db, db.engine.begin() as connection:
        states = select(calls_table.c.state_id).where(calls_table.c.state_id.is_not(None)).order_by(calls_table.c.created_at)
        state = connection.execute(states).scalars().all()[1]
        reason = canonical_json(_REASON)
        values = {"status": "failed", "error_json": reason, "output_hash": None, "success_reason_json": None}
        assert connection.execute(update(node_states_table).where(node_states_table.c.state_id == state).values(values)).rowcount == 1
    assert "The recorded time limit does not agree with the recorded calls" in _assert_stops(pipeline, mode, _NAMES)


# --- Template worker --------------------------------------------------------

_LOST = "Template worker was stopped by signal 9"
_ROWS: list[dict[str, object]] = [{"question": text, "a": text, "b": "two"} for text in _TEXTS]
_LATER_QUERY: list[dict[str, object]] = [{"a": "fine", "b": text} for text in _TEXTS]
_GENERATE = {"provider": "openrouter", "model": "openai/gpt-5", "api_key": "test-key", "required_input_fields": []}
_QUERIES = {
    **_GENERATE,
    "prompt_template": "Score {{ row.item }}",
    "pool_size": 1,
    "queries": {name: {"input_fields": {"item": name}, "output_fields": [{"suffix": "score", "type": "integer"}]} for name in ("a", "b")},
}
_PLUGINS: dict[str, tuple[str, dict[str, Any], list[dict[str, object]]]] = {
    "search": ("azure_ai_search", {**_SEARCH, "api_key": "test-key", "search_mode": "keyword", "query_template": "{{ query }}"}, _ROWS),
    "query": ("llm", {**_GENERATE, "prompt_template": "Score {{ row.a }}"}, _ROWS),
    "first-query": ("llm", _QUERIES, _ROWS),
    "later-query": ("llm", _QUERIES, _LATER_QUERY),
}


class _TemplateWorker:
    """Renders as always, but gives the marked row these failures first, one for each request (None: no failure)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.failures: list[Exception | None] = []
        render = templates._run_template_worker

        def run(source: str, payload: bytes, *, value_free: bool = True) -> str:
            failure = self.failures.pop(0) if b"SLOW" in payload and self.failures else None
            if failure is not None:
                raise failure
            return render(source, payload, value_free=value_free)

        monkeypatch.setattr(templates, "_run_template_worker", run)


@pytest.fixture
def renderer(monkeypatch: pytest.MonkeyPatch) -> _TemplateWorker:
    return _TemplateWorker(monkeypatch)


def _assert_repeats(pipeline: _Pipeline, live: str, service: _Service) -> None:
    sent = service.restart()
    _assert_same_run(pipeline, live, pipeline.replay())
    assert service.restart() == []
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert service.restart() == sent


@pytest.mark.parametrize("kind", _PLUGINS)
@pytest.mark.parametrize("text", ["Template exceeded the CPU limit", "Template exceeded the execution time limit"], ids=["cpu", "wall"])
def test_row_with_a_slow_template_replays_and_verifies(
    tmp_path: Path, service: _Service, renderer: _TemplateWorker, kind: str, text: str
) -> None:
    pipeline = _pipeline(tmp_path, *_PLUGINS[kind])
    renderer.failures = [TemplateError(text)]
    live = pipeline.live(_NAMES)
    ((index, _destination, reason),) = pipeline.failures(live)
    assert (index, reason["reason"], reason["error"]) == (1, "template_rendering_failed", text)
    assert renderer.failures == []
    _assert_repeats(pipeline, live, service)


def test_slow_template_after_a_rejected_answer_replays_and_verifies(
    tmp_path: Path, service: _Service, renderer: _TemplateWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine repeats the row after the rejected answer, and adds that answer to the reason."""
    plugin, options, rows = _PLUGINS["query"]
    fields = [{"suffix": "score", "type": "string"}]
    pipeline = _pipeline(tmp_path, plugin, {**options, "output_fields": fields}, rows)
    monkeypatch.setattr(service, "generation", lambda prompt: completion("no JSON" if "SLOW" in prompt else '{"score": "high"}'))
    renderer.failures = [None, TemplateError("Template exceeded the CPU limit")]
    live = pipeline.live(_NAMES)
    ((index, _destination, reason),) = pipeline.failures(live)
    assert (index, reason["reason"], len(reason["rejected_attempts"])) == (1, "template_rendering_failed", 1)
    assert [visit for visit in pipeline.attempts(live) if visit[0] == 1] == [(1, 0, "failed", 2), (1, 1, "failed", 0)]
    failures = pipeline.failures

    def without_call_ids(run_id: str) -> list[tuple[int, str, dict[str, Any]]]:
        found = failures(run_id)
        assert found[0][2]["rejected_attempts"][0].pop("call_id")
        return found

    monkeypatch.setattr(pipeline, "failures", without_call_ids)
    _assert_repeats(pipeline, live, service)


@pytest.mark.parametrize("kind", _PLUGINS)
@pytest.mark.parametrize("lost", [1, 2], ids=["once", "each-attempt"])
def test_row_which_lost_its_template_worker_replays_and_verifies(
    tmp_path: Path, service: _Service, renderer: _TemplateWorker, kind: str, lost: int
) -> None:
    pipeline = _pipeline(tmp_path, *_PLUGINS[kind])
    renderer.failures = [TemplateWorkerLostError(_LOST) for _attempt in range(lost)]
    live = pipeline.live(_NAMES)
    assert [index for index, _destination, _reason in pipeline.failures(live)] == ([] if lost == 1 else [1])
    assert renderer.failures == []
    # Several queries render again in the same attempt. Any other row has one attempt for each worker.
    attempts = 1 if kind.endswith("-query") else 2
    assert len([visit for visit in pipeline.attempts(live) if visit[0] == 1]) == attempts
    _assert_repeats(pipeline, live, service)


@_MODES
@pytest.mark.parametrize("kind", _PLUGINS)
def test_slow_template_must_agree_with_the_recorded_reason(
    tmp_path: Path, service: _Service, renderer: _TemplateWorker, kind: str, mode: str
) -> None:
    pipeline = _pipeline(tmp_path, *_PLUGINS[kind])
    renderer.failures = [TemplateError("Template exceeded the CPU limit")]
    _change_reason(pipeline, pipeline.live(_NAMES), {"more": 1})
    _assert_stops(pipeline, mode, _NAMES)
