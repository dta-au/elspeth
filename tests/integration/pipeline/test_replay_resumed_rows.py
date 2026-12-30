"""Replay and verify repeat a run in which rows were taken up again after a kill."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
from click.testing import Result
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.landscape.schema import (
    calls_table,
    node_states_table,
    operations_table,
    rows_table,
    run_workers_table,
    runs_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.batch_rank import BatchRank
from elspeth.plugins.transforms.field_mapper import FieldMapper
from elspeth.plugins.transforms.web_scrape import WebScrapeTransform
from tests.fixtures.generation import completion
from tests.fixtures.landscape import expire_leader_seat, expire_lease, expire_worker
from tests.integration.pipeline.test_replay_failed_rows import _BLOB_FETCH, _HTML, _IP, _WEB_SCRAPE, _dns, _Pipeline

_NAMES = {"found.example": _IP}
_LLM = {
    "provider": "openrouter",
    "model": "openai/gpt-5",
    "api_key": "test-key",
    "required_input_fields": [],
    "prompt_template": "Score {{ row.url }}",
}
_FETCH = {"web_scrape": _WEB_SCRAPE, "blob_fetch": _BLOB_FETCH, "llm": _LLM}
_ROWS: list[dict[str, object]] = [
    {"url": f"https://found.example/{name}", "next": f"https://found.example/{name}-next", "n": index}
    for index, name in enumerate(("one", "two", "three"))
]

# Row, attempt, first attempt of its claim, status, number of calls.
type Visit = tuple[int, int, int, str, int]

_WHOLE: list[Visit] = [(0, 0, 0, "completed", 1), (2, 0, 0, "completed", 1)]


def _asked(request: httpx.Request) -> str:
    """The path that is asked for, also when a prompt names it, or the prompt of the check before the first row."""
    if request.method == "GET":
        return request.url.path
    prompt = str(json.loads(request.content)["messages"][-1]["content"])
    return prompt.removeprefix("Score https://found.example")


def _is_check(request: httpx.Request) -> bool:
    return not _asked(request).startswith("/")


def _answer(request: httpx.Request) -> httpx.Response:
    return completion("7") if request.method == "POST" else httpx.Response(200, text=f"<p>{request.url.path}</p>", headers=_HTML)


def _kill() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def _answers(cut: str, asked: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    """The site as the killed process met it. It is killed while the second row is in work."""

    def answer(request: httpx.Request) -> httpx.Response:
        path = _asked(request)
        asked.append(path)
        times = asked.count(path)
        if (cut, path) in (("in-the-request", "/two"), ("in-the-next-node", "/two-next")):
            _kill()
        if path == "/two" and cut in ("in-the-retry", "in-the-retry-wait"):
            if times == 2:
                _kill()
            if cut == "in-the-retry-wait":
                threading.Timer(3, _kill).start()
            return httpx.Response(503)
        return _answer(request)

    return answer


def _pipeline(path: Path, plugin: str, cut: str) -> _Pipeline:
    pipeline = _Pipeline(path, plugin, _FETCH[plugin], _ROWS)
    for sink in pipeline.settings["sinks"].values():
        sink["options"]["format"] = "jsonl"
    observed = {"mode": "observed"}
    # The batch holds the rows until the source has ended. Only then can a killed run be resumed.
    pipeline.settings["aggregations"] = [
        {
            "name": "rank",
            "plugin": "batch_rank",
            "input": "source_out",
            "on_success": "ranked",
            "on_error": "discard",
            "trigger": {"count": 100},
            "output_mode": "passthrough",
            "options": {"schema": observed, "value_field": "n", "output_prefix": "n", "order": "descending", "ties": "competition"},
        }
    ]
    first = pipeline.settings["transforms"][0]
    first.update({"input": "ranked", "on_success": "fetched"})
    # The second visit adds fields of the same names, so only the ones the test needs go on.
    kept = {
        "name": "kept",
        "plugin": "field_mapper",
        "input": "fetched",
        "on_success": "first_done",
        "on_error": "failed",
        "options": {"schema": observed, "mapping": {"n": "n", "next": "next"}, "select_only": True},
    }
    second = {
        "name": "again",
        "plugin": "web_scrape",
        "input": "first_done",
        "on_success": "output",
        "on_error": "failed",
        "options": {
            "schema": observed,
            **_WEB_SCRAPE,
            "url_field": "next",
            "content_field": "next_content",
            "fingerprint_field": "next_fingerprint",
        },
    }
    pipeline.settings["transforms"].extend([kept, second])
    if cut == "in-the-retry-wait":
        pipeline.settings["retry"].update({"initial_delay_seconds": 60, "max_delay_seconds": 120})
    return pipeline


def _with_a_second_batch(path: Path) -> _Pipeline:
    """The rows wait at another batch between the two fetches, and each goes on behind it as new work."""
    pipeline = _pipeline(path, "web_scrape", "")
    (first,) = pipeline.settings["aggregations"]
    options = {**first["options"], "output_prefix": "again"}
    pipeline.settings["aggregations"].append(
        {**first, "name": "rank_again", "input": "first_done", "on_success": "ranked_again", "options": options}
    )
    pipeline.settings["transforms"][-1]["input"] = "ranked_again"
    return pipeline


def _run_two_batches_until_killed(path: str) -> None:
    """What the killed process runs."""
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=_answers("in-the-request", []))
        _with_a_second_batch(Path(path)).live(_NAMES)


def _with_two_routes(path: Path, extra_gate: bool = False) -> _Pipeline:
    """The answer of the model sends a row directly to the second fetch, or first to another batch."""
    pipeline = _pipeline(path, "llm", "")
    (first,) = pipeline.settings["aggregations"]
    options = {**first["options"], "output_prefix": "again"}
    pipeline.settings["aggregations"].append({**first, "name": "rank_again", "input": "held", "on_success": "merged", "options": options})
    pipeline.settings["gates"] = [
        {
            "name": "by_answer",
            "input": "fetched",
            "condition": "row['llm_response'] == '7'",
            "on_error": "discard",
            "routes": {"true": "merged", "false": "held"},
        }
    ]
    pipeline.settings["queues"] = {"merged": {}}
    if extra_gate:
        pipeline.settings["gates"][0]["routes"]["true"] = "direct"
        pipeline.settings["gates"].append(
            {
                "name": "second",
                "input": "direct",
                "condition": "row['n'] >= 0",
                "on_error": "discard",
                "routes": {"true": "merged", "false": "merged"},
            }
        )
    fetch, kept, again = pipeline.settings["transforms"]
    again.update({"input": "merged", "on_success": "second_done"})
    kept.update({"input": "second_done", "on_success": "output"})
    pipeline.settings["transforms"] = [fetch, again, kept]
    return pipeline


def _run_the_direct_route_until_killed(path: str, extra_gate: bool) -> None:
    """What the killed process runs. It ends behind the second fetch of the second row."""
    mapped = FieldMapper.process

    def process(self: FieldMapper, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        if row["n"] == 1:
            _kill()
        return mapped(self, row, ctx)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router, patch.object(FieldMapper, "process", process):
        router.route().mock(side_effect=_answer)
        _with_two_routes(Path(path), extra_gate).live(_NAMES)


def _run_until_killed(path: str, plugin: str, cut: str) -> None:
    """What the killed process runs."""
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=_answers(cut, []))
        if cut == "in-the-batch":
            with patch.object(BatchRank, "process", side_effect=lambda *_args: _kill()):
                _pipeline(Path(path), plugin, cut).live(_NAMES)
        else:
            _pipeline(Path(path), plugin, cut).live(_NAMES)


def _end_the_leases_of(pipeline: _Pipeline, run_id: str) -> None:
    with pipeline.database() as db:
        expire_leader_seat(db, run_id)
        with db.engine.connect() as connection:
            workers = connection.execute(select(run_workers_table.c.worker_id).where(run_workers_table.c.run_id == run_id)).scalars().all()
            leased = connection.execute(
                select(token_work_items_table.c.work_item_id).where(
                    token_work_items_table.c.run_id == run_id, token_work_items_table.c.status == "leased"
                )
            ).scalars()
            items = list(leased)
        for worker_id in workers:
            expire_worker(db.engine, worker_id, seconds_ago=3600)
        for item in items:
            expire_lease(db.engine, item)


def _checked(request: httpx.Request, start: int) -> httpx.Response:
    """Each start of the run gets another reply to its check, and each model names itself."""
    return completion(f"{json.loads(request.content)['model']} at start {start}")


def _two_models(path: Path) -> _Pipeline:
    pipeline = _pipeline(path, "llm", "")
    second = pipeline.settings["transforms"][-1]
    second["plugin"] = "llm"
    second["options"] = {"schema": {"mode": "observed"}, **_LLM, "model": "openai/gpt-5-mini", "prompt_template": "Score {{ row.next }}"}
    return pipeline


def _start_until_killed(path: str, start: int, run_id: str) -> None:
    """What a killed process runs: the first start is killed in the second row, a later one in the check of the second model."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(_asked(request))
        if asked[-1] == "/two-next" or (start > 1 and len(asked) == 2):
            _kill()
        return _checked(request, start) if _is_check(request) else _answer(request)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=answer)
        if start == 1:
            _two_models(Path(path)).live(_NAMES)
        else:
            _resume(Path(path), run_id)


def _killed(call: str) -> None:
    killed = subprocess.run(
        [sys.executable, "-c", f"import {__name__} as scenarios; scenarios.{call}"],
        cwd=Path(__file__).parents[3],
        capture_output=True,
        text=True,
    )
    assert killed.returncode == -signal.SIGKILL, killed.stderr


def _resume(tmp_path: Path, run_id: str) -> Result:
    with _dns(_NAMES):
        return CliRunner().invoke(
            app, ["--no-dotenv", "resume", run_id, "--settings", str(tmp_path / "settings.yaml"), "--execute", "--format", "json"]
        )


def _output_hashes_of_the_second_row(pipeline: _Pipeline, run_id: str) -> list[str | None]:
    """What each attempt at the first fetch gave."""
    with pipeline.database() as db, db.engine.connect() as connection:
        return list(
            connection.execute(
                select(node_states_table.c.output_hash)
                .join(tokens_table, node_states_table.c.token_id == tokens_table.c.token_id)
                .join(rows_table, tokens_table.c.row_id == rows_table.c.row_id)
                .where(
                    node_states_table.c.run_id == run_id,
                    rows_table.c.source_row_index == 1,
                    node_states_table.c.node_id.startswith("transform_fetch_"),
                )
                .order_by(node_states_table.c.attempt)
            ).scalars()
        )


def _visits(pipeline: _Pipeline, run_id: str, node: str) -> list[Visit]:
    with pipeline.database() as db, db.engine.connect() as connection:
        states = connection.execute(
            select(rows_table.c.source_row_index, node_states_table)
            .join(tokens_table, node_states_table.c.token_id == tokens_table.c.token_id)
            .join(rows_table, tokens_table.c.row_id == rows_table.c.row_id)
            .where(node_states_table.c.run_id == run_id, node_states_table.c.node_id.like(f"transform_{node}_%"))
            .order_by(rows_table.c.source_row_index, node_states_table.c.attempt)
        ).all()
        calls = connection.execute(select(calls_table.c.state_id)).scalars().all()
    return [
        (state.source_row_index, state.attempt, state.claim_first_attempt, state.status, calls.count(state.state_id)) for state in states
    ]


def _checks(pipeline: _Pipeline, run_id: str) -> list[str]:
    """How each check of a model ended, in the order of their starts."""
    with pipeline.database() as db, db.engine.connect() as connection:
        found = connection.execute(
            select(operations_table.c.status)
            .where(operations_table.c.run_id == run_id, operations_table.c.operation_type == "runtime_preflight")
            .order_by(operations_table.c.started_at)
        )
        return list(found.scalars())


def _completed(result: Result) -> None:
    assert result.exit_code == 0, result.output
    assert not any(event in result.output for event in ('"event": "fatal"', '"event": "verification_mismatch"')), result.output


@pytest.mark.parametrize(
    ("cut", "plugin", "after_the_kill", "first_node", "second_node"),
    [
        pytest.param("in-the-request", "web_scrape", 200, [(1, 0, 0, "open", 1), (1, 1, 1, "completed", 1)], None, id="request-web"),
        pytest.param("in-the-request", "blob_fetch", 200, [(1, 0, 0, "open", 1), (1, 1, 1, "completed", 1)], None, id="request-blob"),
        pytest.param("in-the-request", "web_scrape", 404, [(1, 0, 0, "open", 1), (1, 1, 1, "failed", 1)], None, id="then-the-row-fails"),
        pytest.param(
            "in-the-next-node",
            "web_scrape",
            200,
            [(1, 0, 0, "completed", 1), (1, 1, 1, "completed", 1)],
            [(1, 0, 0, "open", 1), (1, 1, 1, "completed", 1)],
            id="next-node",
        ),
        pytest.param(
            "in-the-next-node",
            "llm",
            200,
            [(1, 0, 0, "completed", 1), (1, 1, 1, "completed", 1)],
            [(1, 0, 0, "open", 1), (1, 1, 1, "completed", 1)],
            id="after-the-llm",
        ),
        pytest.param(
            "in-the-retry",
            "web_scrape",
            200,
            [(1, 0, 0, "failed", 1), (1, 1, 0, "open", 1), (1, 2, 2, "completed", 1)],
            None,
            id="retry",
        ),
        pytest.param(
            "in-the-retry-wait",
            "web_scrape",
            200,
            [(1, 0, 0, "failed", 1), (1, 1, 1, "completed", 1)],
            None,
            id="retry-wait",
        ),
        pytest.param("in-the-batch", "web_scrape", 200, [(1, 1, 1, "completed", 1)], None, id="batch"),
    ],
)
def test_a_run_that_was_killed_and_resumed_replays_and_verifies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cut: str,
    plugin: str,
    after_the_kill: int,
    first_node: list[Visit],
    second_node: list[Visit] | None,
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    _killed(f"_run_until_killed({str(tmp_path)!r}, {plugin!r}, {cut!r})")
    pipeline = _pipeline(tmp_path, plugin, cut)
    run_id = pipeline.last_run()
    _end_the_leases_of(pipeline, run_id)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/two" and after_the_kill != 200:
            return httpx.Response(after_the_kill)
        return _answer(request)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=answer)
        resumed = _resume(tmp_path, run_id)
        assert '"event": "fatal"' not in resumed.output, resumed.output
        if after_the_kill == 200:
            assert resumed.exit_code == 0, resumed.output
        # A restored batch gives all its rows new attempts, also the ones that no node had seen.
        others = [(0, 1, 1, "completed", 1), (2, 1, 1, "completed", 1)] if cut == "in-the-batch" else _WHOLE
        # The audit has two calls for one question to the model: its request and its answer.
        each = 2 if plugin == "llm" else 1
        assert _visits(pipeline, run_id, "fetch") == sorted((*visit, calls * each) for *visit, calls in [*others, *first_node])
        if second_node is not None:
            assert _visits(pipeline, run_id, "again") == sorted([*_WHOLE, *second_node])

        pipeline.settings["replay_from"] = run_id
        failures = pipeline.failures(run_id)
        assert [index for index, _destination, _reason in failures] == ([] if after_the_kill == 200 else [1])
        for repeat in (pipeline.replay, lambda: pipeline.verify(_NAMES)):
            result = repeat()
            if after_the_kill == 200:
                _completed(result)
            else:
                assert not any(event in result.output for event in ('"event": "fatal"', '"event": "verification_mismatch"')), result.output
            repeated = pipeline.last_run()
            assert repeated != run_id
            assert pipeline.failures(repeated) == failures


@pytest.mark.parametrize("plugin", ["web_scrape", "llm"])
def test_the_answer_of_the_last_claim_is_the_one_repeated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str) -> None:
    """The row was asked again after the kill and got another answer. Only that answer counts in replay and verify."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    _killed(f"_run_until_killed({str(tmp_path)!r}, {plugin!r}, 'in-the-next-node')")
    pipeline = _pipeline(tmp_path, plugin, "in-the-next-node")
    run_id = pipeline.last_run()
    _end_the_leases_of(pipeline, run_id)

    def another(request: httpx.Request) -> httpx.Response:
        if _asked(request) != "/two":
            return _answer(request)
        return completion("9") if plugin == "llm" else httpx.Response(200, text="<p>another page</p>", headers=_HTML)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=another)
        resumed = _resume(tmp_path, run_id)
        assert resumed.exit_code == 0, resumed.output
        lost, decided = _output_hashes_of_the_second_row(pipeline, run_id)
        assert lost != decided
        pipeline.settings["replay_from"] = run_id
        for repeat in (pipeline.replay, lambda: pipeline.verify(_NAMES)):
            _completed(repeat())
            assert _output_hashes_of_the_second_row(pipeline, pipeline.last_run()) == [decided]

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=_answer)
        differs = pipeline.verify(_NAMES)
    assert differs.exit_code == 2, differs.output
    assert '"event": "verification_mismatch"' in differs.output


def test_the_work_behind_a_batch_is_repeated_for_a_row_that_was_cut_before_it(tmp_path: Path) -> None:
    """The row was taken up again before the batch. A repeating run that leaves out its request behind the batch is refused."""
    _killed(f"_run_two_batches_until_killed({str(tmp_path)!r})")
    pipeline = _with_a_second_batch(tmp_path)
    run_id = pipeline.last_run()
    _end_the_leases_of(pipeline, run_id)
    fetch = WebScrapeTransform.process
    known: list[TransformResult] = []

    def remember(self: WebScrapeTransform, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        result = fetch(self, row, ctx)
        if self._url_field == "next" and row["n"] == 1:
            known.append(result)
        return result

    def leave_out(self: WebScrapeTransform, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        return known[-1] if self._url_field == "next" and row["n"] == 1 else fetch(self, row, ctx)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=_answer)
        resumed = _resume(tmp_path, run_id)
        assert resumed.exit_code == 0, resumed.output
        assert _visits(pipeline, run_id, "fetch") == sorted([*_WHOLE, (1, 0, 0, "open", 1), (1, 1, 1, "completed", 1)])
        # The first row was waiting at the second batch when the run was killed, so that batch gave it a new attempt.
        # The second row lost a claim, so all its later work begins above its recorded attempts.
        assert _visits(pipeline, run_id, "again") == [(0, 1, 1, "completed", 1), (1, 2, 2, "completed", 1), (2, 0, 0, "completed", 1)]
        pipeline.settings["replay_from"] = run_id
        for repeat in (pipeline.replay, lambda: pipeline.verify(_NAMES)):
            with patch.object(WebScrapeTransform, "process", remember):
                _completed(repeat())
            with patch.object(WebScrapeTransform, "process", leave_out):
                refused = repeat()
            assert refused.exit_code == 4, refused.output
            assert "call verification incomplete: 1 unconsumed source calls" in refused.output
        assert len(known) == 2


@pytest.mark.parametrize("extra_gate", [False, True])
def test_a_row_that_took_another_route_after_the_kill_is_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_gate: bool
) -> None:
    """The lost claim had fetched the second page directly. The next one got another answer and came there behind a batch."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    _killed(f"_run_the_direct_route_until_killed({str(tmp_path)!r}, {extra_gate})")
    pipeline = _with_two_routes(tmp_path, extra_gate)
    run_id = pipeline.last_run()
    _end_the_leases_of(pipeline, run_id)

    def another(request: httpx.Request) -> httpx.Response:
        return completion("9") if _asked(request) == "/two" else _answer(request)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=another)
        resumed = _resume(tmp_path, run_id)
        assert resumed.exit_code == 0, resumed.output
        assert _visits(pipeline, run_id, "again") == sorted([*_WHOLE, (1, 0, 0, "completed", 1), (1, 2, 2, "completed", 1)])
        pipeline.settings["replay_from"] = run_id
        for repeat in (pipeline.replay, lambda: pipeline.verify(_NAMES)):
            _completed(repeat())
            assert _visits(pipeline, pipeline.last_run(), "again") == sorted([*_WHOLE, (1, 0, 0, "completed", 1)])


@pytest.mark.parametrize("sink_changes", [False, True])
def test_verify_reports_changed_calls_before_their_consequences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sink_changes: bool
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    pipeline = _pipeline(tmp_path, "llm", "")
    fetch, kept, _ = pipeline.settings["transforms"]
    output = "output" if sink_changes else "go"
    pipeline.settings["gates"] = [
        {
            "name": "g",
            "input": "fetched",
            "condition": "row['n'] >= 0",
            "on_error": "discard",
            "routes": {"true": output, "false": output},
        }
    ]
    kept.update(input="go", on_success="output")
    pipeline.settings["transforms"] = [fetch] if sink_changes else [fetch, kept]
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=_answer)
        pipeline.live(_NAMES)
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=lambda request: completion("9") if _asked(request) == "/two" else _answer(request))
        result = pipeline.verify(_NAMES)
    assert result.exit_code == 2, result.output
    message = json.loads(result.output.splitlines()[-1])["error"]
    assert message.startswith("Verify call results differ from source run:"), message
    assert "Verify deterministic step results:" in message
    assert ("Verify sink output differs" in message) == sink_changes
    with pipeline.database() as db, db.engine.connect() as connection:
        assert connection.scalars(select(runs_table.c.status).order_by(runs_table.c.started_at)).all() == ["completed", "failed"]


def test_a_row_that_was_only_retried_is_repeated_with_its_retry(tmp_path: Path) -> None:
    """The control: nobody was killed, so both attempts belong to one claim and both are repeated."""
    pipeline = _pipeline(tmp_path, "web_scrape", "")
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        first = request.url.path == "/two" and asked.count("/two") % 2 == 1
        return httpx.Response(503) if first else httpx.Response(200, text="<p>page</p>", headers=_HTML)

    expected = sorted([*_WHOLE, (1, 0, 0, "failed", 1), (1, 1, 0, "completed", 1)])
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(url__regex=".*").mock(side_effect=answer)
        run_id = pipeline.live(_NAMES)
        assert _visits(pipeline, run_id, "fetch") == expected
        for repeat in (pipeline.replay, lambda: pipeline.verify(_NAMES)):
            _completed(repeat())
            assert _visits(pipeline, pipeline.last_run(), "fetch") == expected


def test_a_repeated_row_that_needs_one_more_attempt_names_the_attempts(tmp_path: Path) -> None:
    """The recorded run ended the row after one attempt, and the live answer now needs a retry. The text says so."""
    pipeline = _pipeline(tmp_path, "web_scrape", "")
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        again = request.url.path == "/two" and asked.count("/two") == 2
        return httpx.Response(503) if again else httpx.Response(200, text="<p>page</p>", headers=_HTML)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.get(url__regex=".*").mock(side_effect=answer)
        pipeline.live(_NAMES)
        result = pipeline.verify(_NAMES)
    assert result.exit_code == 4, result.output
    assert "This run started attempt 2 of row 1 at node transform_fetch_" in result.output
    assert "the audited run recorded only: 1" in result.output


@pytest.mark.parametrize("second_start", ["finishes", "fails-in-its-check", "is-killed-in-its-check", "second-model-refused"])
def test_the_checks_of_the_last_start_are_the_ones_repeated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_start: str) -> None:
    """Two steps ask two models. Every start checks both, and every start gets other replies."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    _killed(f"_start_until_killed({str(tmp_path)!r}, 1, '')")
    pipeline = _two_models(tmp_path)
    run_id = pipeline.last_run()
    _end_the_leases_of(pipeline, run_id)
    checks: list[str] = []

    if second_start == "is-killed-in-its-check":
        _killed(f"_start_until_killed({str(tmp_path)!r}, 2, {run_id!r})")
        _end_the_leases_of(pipeline, run_id)
    elif second_start == "fails-in-its-check":

        def refuse(request: httpx.Request) -> httpx.Response:
            checks.append(_asked(request))
            return httpx.Response(403) if len(checks) == 2 else _checked(request, 2)

        with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
            router.route().mock(side_effect=refuse)
            failed = _resume(tmp_path, run_id)
        assert failed.exit_code != 0, failed.output
        assert len(checks) == 2

    def answer(request: httpx.Request) -> httpx.Response:
        if second_start == "second-model-refused" and _is_check(request):
            checks.append(_asked(request))
            if len(checks) == 2:
                return httpx.Response(401)
            if len(checks) == 1:
                return _checked(request, 2)
        return _checked(request, 3) if _is_check(request) else _answer(request)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=answer)
        resumed = _resume(tmp_path, run_id)
        assert resumed.exit_code == 0, resumed.output
        assert (
            _checks(pipeline, run_id)
            == {
                "finishes": ["completed"] * 4,
                "second-model-refused": ["completed", "completed", "completed", "failed", "completed", "completed"],
                "fails-in-its-check": ["completed", "completed", "completed", "failed", "completed", "completed"],
                "is-killed-in-its-check": ["completed", "completed", "completed", "open", "completed", "completed"],
            }[second_start]
        )
        pipeline.settings["replay_from"] = run_id
        for repeat in (pipeline.replay, lambda: pipeline.verify(_NAMES)):
            _completed(repeat())
            assert _checks(pipeline, pipeline.last_run()) == ["completed", "completed"]


@pytest.mark.parametrize(
    ("plugin", "calls", "stop_at"),
    [
        pytest.param("web_scrape", 1, "/two", id="web-after-its-call"),
        pytest.param("llm", 2, "/two-next", id="llm-in-the-next-step"),
    ],
)
def test_a_row_that_a_hosts_stop_handed_back_is_repeated_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str, calls: int, stop_at: str
) -> None:
    """The row has two completed attempts at its first step. The claim after the stop did the step again, and only that one counts."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    pipeline = _pipeline(tmp_path, plugin, "")
    stops = [signal.SIGTERM]

    def answer(request: httpx.Request) -> httpx.Response:
        if stops and _asked(request).endswith(stop_at):
            sent = stops.pop()
            # Without the run's own handler the signal would end the test process.
            assert callable(signal.getsignal(sent))
            signal.raise_signal(sent)
            # The handler runs in the main thread; the answer comes after the stop.
            while signal.getsignal(sent) is not signal.SIG_DFL:
                time.sleep(0.01)
            if stop_at == "/two-next":
                # Without a failure here the row would be finished, and nothing would be handed back.
                return httpx.Response(503)
        return _answer(request)

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        router.route().mock(side_effect=answer)
        with _dns(_NAMES):
            stopped = pipeline.invoke()
        assert (stopped.exit_code, stops) == (3, []), stopped.output
        run_id = pipeline.last_run()
        resumed = _resume(tmp_path, run_id)
        assert resumed.exit_code == 0, resumed.output
        assert pipeline.attempts(run_id) == [
            (0, 0, "completed", calls),
            (1, 0, "completed", calls),
            (1, 1, "completed", calls),
            (2, 0, "completed", calls),
        ]
        pipeline.settings["replay_from"] = run_id
        for repeat in (pipeline.replay, lambda: pipeline.verify(_NAMES)):
            _completed(repeat())
            assert pipeline.attempts(pipeline.last_run()) == [(row, 0, "completed", calls) for row in range(3)]
