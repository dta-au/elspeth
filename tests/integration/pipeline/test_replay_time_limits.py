"""Replay and verify end a row at a time or capacity limit where the source run ended it, never by their own clock."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from botocore.exceptions import ClientError
from sqlalchemy import select, update

from elspeth.contracts.call_mode import ReplayCallEvidence
from elspeth.contracts.errors import PluginRetryableError, VerifiedDocumentRetryableError
from elspeth.core.landscape.schema import node_states_table
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.plugins.transforms.aws.bedrock_prompt_shield import AWSBedrockPromptShield
from tests.fixtures.generation import completion
from tests.integration.pipeline.payload_reference_harness import PayloadPipeline, SimulatedCrash
from tests.integration.pipeline.test_replay_damaged_calls import _MODES, _assert_stops, _damage_calls, _failed_state
from tests.integration.pipeline.test_replay_failed_rows import _IP, Names, _assert_same_run, _Pipeline
from tests.integration.plugins.transforms.aws.test_textract_document_analysis_pipeline import (
    _FakeS3SDK,
    _FakeTextractSDK,
    _page_one_blocks,
    _response_metadata,
)

_HOST = "test.cognitiveservices.azure.com"
_CU_HOST = "test.services.ai.azure.com"
_NAMES: Names = {_HOST: _IP, _CU_HOST: _IP}
# The tests move the clock past the limit of the row, but not past the 30 seconds which one request may take.
_LIMIT = 10
_PASSED = 15
_SAFE = {"categoriesAnalysis": [{"category": name, "severity": 0} for name in ("Hate", "Violence", "Sexual", "SelfHarm")]}

type Answer = Callable[[httpx.Request], httpx.Response]


class _Clock:
    """Real time plus the seconds which slow answers and pauses add."""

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


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as found:
        yield found


class _Service:
    """Answers the same in each run: the row marked ``SLOW`` uses up its time after some requests."""

    def __init__(self, clock: _Clock, accept: Answer, slow: Answer, *, expires_at: int | tuple[int, ...]) -> None:
        self._clock = clock
        self._accept = accept
        self._slow = slow
        self._expires_at = expires_at if isinstance(expires_at, tuple) else (expires_at,)
        self.measured = True
        self.requests = 0

    def start(self, *, measured: bool, expires_at: int | None = None) -> None:
        self.requests = 0
        self.measured = measured
        if expires_at is not None:
            self._expires_at = (expires_at,)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if b"SLOW" not in request.content and "slow" not in request.url.path:
            return self._accept(request)
        self.requests += 1
        if self.measured and self.requests in self._expires_at:
            self._clock.added += _PASSED
        return self._slow(request)


def _pipeline(tmp_path: Path, plugin: str, options: dict[str, Any], rows: list[dict[str, object]]) -> _Pipeline:
    pipeline = _Pipeline(tmp_path, plugin, options, rows)
    pipeline.settings["rate_limit"] = {"enabled": False}
    return pipeline


def _live(pipeline: _Pipeline, service: _Service) -> tuple[str, dict[str, Any]]:
    service.start(measured=True)
    live = pipeline.live(_NAMES)
    ((index, _destination, reason),) = pipeline.failures(live)
    assert index == 1
    return live, reason


def _stored_errors(pipeline: _Pipeline, run_id: str) -> list[str]:
    """The error class which each failed attempt of the run stores, in the order of the attempts."""
    failed = select(node_states_table.c.error_json).where(node_states_table.c.run_id == run_id, node_states_table.c.status == "failed")
    with pipeline.database() as db, db.engine.connect() as connection:
        reasons = [json.loads(text) for text in connection.execute(failed.order_by(node_states_table.c.attempt)).scalars()]
    return [reason["type"] for reason in reasons if "type" in reason]


def _assert_repeats(pipeline: _Pipeline, live: str, service: _Service) -> None:
    """Neither run is slow, and the row still ends where the source row ended."""
    requests = service.requests
    service.start(measured=False)
    _assert_same_run(pipeline, live, pipeline.replay())
    assert service.requests == 0
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert service.requests == requests


# --- Azure safety -----------------------------------------------------------

_ROWS: list[dict[str, object]] = [{"a": "one", "b": "one"}, {"a": "SLOW", "b": "two"}, {"a": "last", "b": "last"}]
_LATER_FIELD: list[dict[str, object]] = [_ROWS[0], {"a": "fine", "b": "SLOW"}, _ROWS[2]]
_AZURE = {"endpoint": f"https://{_HOST}", "api_key": "test-key", "fields": ["a", "b"], "max_capacity_retry_seconds": _LIMIT}
_THRESHOLDS = {"hate": 6, "violence": 6, "sexual": 6, "self_harm": 6}


def _capacity(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(429)


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route", request=request)


def _no_attack(request: httpx.Request) -> httpx.Response:
    documents = [{"attackDetected": False} for _document in json.loads(request.content)["documents"]]
    return httpx.Response(200, json={"userPromptAnalysis": {"attackDetected": False}, "documentsAnalysis": documents})


_SAFETY: dict[str, tuple[dict[str, Any], Answer]] = {
    "azure_content_safety": ({**_AZURE, "thresholds": _THRESHOLDS}, lambda _request: httpx.Response(200, json=_SAFE)),
    "azure_prompt_shield": (_AZURE, _no_attack),
}


def _safety(
    tmp_path: Path,
    router: respx.MockRouter,
    clock: _Clock,
    plugin: str,
    *,
    slow: Answer | None,
    rows: list[dict[str, object]],
    expires_at: int,
) -> tuple[_Pipeline, _Service]:
    options, accept = _SAFETY[plugin]
    service = _Service(clock, accept, slow or accept, expires_at=expires_at)
    router.post(url__regex=r".*").mock(side_effect=service)
    return _pipeline(tmp_path, plugin, options, rows), service


@pytest.mark.parametrize("plugin", _SAFETY)
@pytest.mark.parametrize("rows", [_ROWS, _LATER_FIELD], ids=["first-field", "later-field"])
def test_safety_row_out_of_capacity_replays_and_verifies(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, plugin: str, rows: list[dict[str, object]]
) -> None:
    pipeline, service = _safety(tmp_path, router, clock, plugin, slow=_capacity, rows=rows, expires_at=2)
    live, reason = _live(pipeline, service)
    assert (reason["reason"], reason["error_type"], service.requests) == ("retry_timeout", "CapacityError", 2)
    _assert_repeats(pipeline, live, service)


@pytest.mark.parametrize("plugin", _SAFETY)
@pytest.mark.parametrize("attempts_now", [1, 3], ids=["fewer", "more"])
def test_number_of_attempts_comes_from_the_record(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, monkeypatch: pytest.MonkeyPatch, plugin: str, attempts_now: int
) -> None:
    """The source row made two attempts. Today's clock would end it after one or three."""
    pipeline, service = _safety(tmp_path, router, clock, plugin, slow=_capacity, rows=_ROWS, expires_at=2)
    live, _reason = _live(pipeline, service)
    assert service.requests == 2
    replayed = 0
    replay_call = AuditedCallModeSession.replay_call

    def timed(session: AuditedCallModeSession, **request: Any) -> ReplayCallEvidence:
        nonlocal replayed
        replayed += 1
        # The row before made two calls.
        if replayed == 2 + attempts_now:
            clock.added += _PASSED
        return replay_call(session, **request)

    monkeypatch.setattr(AuditedCallModeSession, "replay_call", timed)
    _assert_same_run(pipeline, live, pipeline.replay())
    service.start(measured=True, expires_at=attempts_now)
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert service.requests == 2


@pytest.mark.parametrize("plugin", _SAFETY)
def test_safety_row_out_of_time_between_fields_replays_and_verifies(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, plugin: str
) -> None:
    pipeline, service = _safety(tmp_path, router, clock, plugin, slow=None, rows=_ROWS, expires_at=1)
    live, reason = _live(pipeline, service)
    assert (reason["reason"], reason["error_type"], reason["field"]) == ("retry_timeout", "row_deadline_exceeded", "b")
    _assert_repeats(pipeline, live, service)


@pytest.mark.parametrize("plugin", _SAFETY)
def test_long_safety_field_replays_and_verifies_every_part(
    tmp_path: Path,
    router: respx.MockRouter,
    clock: _Clock,
    plugin: str,
) -> None:
    pipeline, service = _safety(
        tmp_path,
        router,
        clock,
        plugin,
        slow=None,
        rows=[{"a": "x" * 19_001, "b": "tail"}],
        expires_at=99,
    )
    service.start(measured=False)

    live = pipeline.live(_NAMES)

    assert pipeline.attempts(live) == [(0, 0, "completed", 4)]
    sent = len(router.calls)
    _assert_same_run(pipeline, live, pipeline.replay())
    assert len(router.calls) == sent
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert len(router.calls) == sent + 4


def _long_deadline_rows(part_index: int) -> list[dict[str, object]]:
    if part_index == 1:
        limited = {"a": "SLOW", "b": "x" * 19_001}
    else:
        marker_start = 0 if part_index == 2 else 10_500
        limited = {"a": "x" * marker_start + "SLOW" + "x" * (19_001 - marker_start - 4), "b": "two"}
    return [{"a": "one", "b": "one"}, limited, {"a": "last", "b": "last"}]


def _long_capacity_rows(part_index: int) -> list[dict[str, object]]:
    marker_start = {1: 0, 2: 10_500, 3: 19_000}[part_index]
    length = max(19_001, marker_start + 4)
    limited = {"a": "x" * marker_start + "SLOW" + "x" * (length - marker_start - 4), "b": "two"}
    return [{"a": "one", "b": "one"}, limited, {"a": "last", "b": "last"}]


def _assert_all_rows_repeated(pipeline: _Pipeline, live: str, service: _Service) -> None:
    assert [attempt[0] for attempt in pipeline.attempts(live)] == [0, 1, 2]
    _assert_repeats(pipeline, live, service)


@pytest.mark.parametrize("plugin", _SAFETY)
@pytest.mark.parametrize("part_index", [1, 2, 3], ids=["first", "middle", "last"])
def test_long_safety_field_time_limit_replays_and_verifies(
    tmp_path: Path,
    router: respx.MockRouter,
    clock: _Clock,
    plugin: str,
    part_index: int,
) -> None:
    pipeline, service = _safety(tmp_path, router, clock, plugin, slow=None, rows=_long_deadline_rows(part_index), expires_at=1)
    live, reason = _live(pipeline, service)
    assert (reason["reason"], reason["part_index"], reason["part_count"]) == ("retry_timeout", part_index, 3)
    _assert_all_rows_repeated(pipeline, live, service)


@pytest.mark.parametrize("plugin", _SAFETY)
@pytest.mark.parametrize("part_index", [1, 2, 3], ids=["first", "middle", "last"])
def test_long_safety_field_capacity_limit_replays_and_verifies(
    tmp_path: Path,
    router: respx.MockRouter,
    clock: _Clock,
    plugin: str,
    part_index: int,
) -> None:
    pipeline, service = _safety(
        tmp_path,
        router,
        clock,
        plugin,
        slow=_capacity,
        rows=_long_capacity_rows(part_index),
        expires_at=2,
    )
    live, reason = _live(pipeline, service)
    assert (reason["reason"], reason["part_index"], reason["part_count"]) == ("retry_timeout", part_index, 3)
    _assert_all_rows_repeated(pipeline, live, service)


def test_a_slower_replay_or_verify_keeps_a_row_which_met_its_limit(tmp_path: Path, router: respx.MockRouter, clock: _Clock) -> None:
    pipeline, service = _safety(tmp_path, router, clock, "azure_content_safety", slow=None, rows=_ROWS, expires_at=1)
    service.start(measured=False)
    live = pipeline.live(_NAMES)
    assert pipeline.failures(live) == []
    service.start(measured=True)
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert clock.added > _LIMIT
    _assert_same_run(pipeline, live, pipeline.replay())


@pytest.mark.parametrize("rows", [_ROWS, _LATER_FIELD], ids=["field-left", "last-field"])
def test_verify_reports_a_row_which_has_capacity_now(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, rows: list[dict[str, object]]
) -> None:
    pipeline, service = _safety(tmp_path, router, clock, "azure_content_safety", slow=_capacity, rows=rows, expires_at=2)
    _live(pipeline, service)
    router.post(url__regex=r".*").mock(
        side_effect=lambda request: httpx.Response(429) if b"SLOW" in request.content and next(answers) else httpx.Response(200, json=_SAFE)
    )
    answers = iter([True, False])
    result = pipeline.verify(_NAMES)
    assert result.exit_code == 2, result.output
    assert '"event": "verification_mismatch"' in result.output
    assert [row for row, *_visit in pipeline.attempts(pipeline.last_run())] == [0, 1, 2]


# --- Azure analysis ---------------------------------------------------------

_DOCUMENTS: list[dict[str, object]] = [{"u": f"https://docs.example/{name}.pdf"} for name in ("one", "SLOW", "last")]
_ANALYSIS: dict[str, tuple[dict[str, Any], str, dict[str, Any], dict[str, Any]]] = {
    "azure_document_intelligence": (
        {"endpoint": f"https://{_HOST}", "model_id": "prebuilt-layout"},
        f"https://{_HOST}/documentintelligence/documentModels/prebuilt-layout/analyzeResults/",
        {"status": "running"},
        {
            "status": "succeeded",
            "analyzeResult": {"apiVersion": "2024-11-30", "modelId": "prebuilt-layout", "content": "text", "pages": [{"pageNumber": 1}]},
        },
    ),
    "azure_content_understanding": (
        {"endpoint": f"https://{_CU_HOST}", "analyzer_id": "prebuilt-documentSearch"},
        f"https://{_CU_HOST}/contentunderstanding/analyzerResults/",
        {"status": "Running"},
        {
            "status": "Succeeded",
            "result": {"analyzerId": "x", "contents": [{"kind": "document", "markdown": "text", "startPageNumber": 1, "endPageNumber": 1}]},
        },
    ),
}
_ENDINGS = {
    # The number of the request which uses up the time: the submission is the first.
    "running": (3, "poll_timeout"),
    "late-result": (2, "poll_timeout"),
    "submit-only": (1, "poll_timeout"),
    "submit-capacity": (2, "retry_timeout"),
    "submit-retry-after": (0, "retry_timeout"),
    "poll-capacity": (3, "retry_timeout"),
}


def _analysis(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, plugin: str, ending: str, *, expires_at: int | tuple[int, ...]
) -> tuple[_Pipeline, _Service]:
    endpoint, operations, running, done = _ANALYSIS[plugin]

    def submitted(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, headers={"operation-location": operations + ("slow" if b"SLOW" in request.content else "ok")})

    def accept(request: httpx.Request) -> httpx.Response:
        return submitted(request) if request.method == "POST" else httpx.Response(200, json=done)

    def slow(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            if ending == "submit-retry-after":
                return httpx.Response(429, headers={"retry-after": str(2 * _LIMIT)})
            return httpx.Response(429) if ending == "submit-capacity" else submitted(request)
        if ending == "network-then-running" and service.requests <= 3:
            raise httpx.ReadTimeout("read timed out")
        if ending == "poll-capacity":
            return httpx.Response(429)
        return httpx.Response(200, json=running if "running" in ending else done)

    service = _Service(clock, accept, slow, expires_at=expires_at)
    router.route().mock(side_effect=service)
    options = {
        **endpoint,
        "api_key": "test-key",
        "source_mode": "url",
        "source_field": "u",
        "content_field": "c",
        "poll_timeout_seconds": float(_LIMIT),
        "poll_interval_seconds": 0.05,
        "poll_max_interval_seconds": 0.05,
        "max_capacity_retry_seconds": _LIMIT,
    }
    return _pipeline(tmp_path, plugin, options, _DOCUMENTS), service


@pytest.mark.parametrize("plugin", _ANALYSIS)
@pytest.mark.parametrize("ending", _ENDINGS)
def test_analysis_out_of_time_replays_and_verifies(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, plugin: str, ending: str
) -> None:
    expires_at, expected = _ENDINGS[ending]
    pipeline, service = _analysis(tmp_path, router, clock, plugin, ending, expires_at=expires_at)
    live, reason = _live(pipeline, service)
    assert (reason["reason"], service.requests) == (expected, max(expires_at, 1))
    _assert_repeats(pipeline, live, service)


@pytest.mark.parametrize("plugin", _ANALYSIS)
def test_each_attempt_of_an_analysis_ends_at_its_own_limit(tmp_path: Path, router: respx.MockRouter, clock: _Clock, plugin: str) -> None:
    """The limit ends the first attempt with a lost connection, which the engine tries again, and the second with no result."""
    pipeline, service = _analysis(tmp_path, router, clock, plugin, "network-then-running", expires_at=(3, 6))
    live, reason = _live(pipeline, service)
    assert reason["reason"] == "poll_timeout"
    assert [visit for visit in pipeline.attempts(live) if visit[0] == 1] == [(1, 0, "failed", 3), (1, 1, "failed", 3)]
    assert _stored_errors(pipeline, live) == [PluginRetryableError.__name__]
    _assert_repeats(pipeline, live, service)


# --- Several queries --------------------------------------------------------


@pytest.mark.parametrize("provider", ["openrouter", "azure"])
@pytest.mark.parametrize("rows", [_ROWS, _LATER_FIELD], ids=["first-query", "later-query"])
def test_queries_out_of_capacity_replay_and_verify(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, rows: list[dict[str, object]], provider: str
) -> None:
    pipeline, service = _queries(tmp_path, router, clock, rows, provider)
    live, reason = _live(pipeline, service)
    assert (reason["reason"], service.requests) == ("retry_timeout", 2)
    _assert_repeats(pipeline, live, service)


@pytest.mark.parametrize("provider", ["openrouter", "azure"])
@pytest.mark.parametrize("back", [False, True], ids=["limit", "service-is-back"])
@pytest.mark.parametrize("away", [_capacity, _unreachable], ids=["busy", "unreachable"])
def test_one_question_that_waits_for_its_service_replays_and_verifies(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, away: Answer, back: bool, provider: str
) -> None:
    """All tries belong to one attempt of the row, although the engine allows two."""
    rows: list[dict[str, object]] = [{"a": "one"}, {"a": "SLOW"}, {"a": "last"}]

    def slow(request: httpx.Request) -> httpx.Response:
        return completion("back") if back and service.requests == 3 else away(request)

    pipeline, service = _queries(tmp_path, router, clock, rows, provider, slow=slow, expires_at=0 if back else 3)
    options = pipeline.settings["transforms"][0]["options"]
    del options["queries"]
    options["prompt_template"] = "Score {{ row.a }}"
    service.start(measured=True)
    live = pipeline.live(_NAMES)
    assert service.requests == 3
    assert [reason["reason"] for _index, _destination, reason in pipeline.failures(live)] == ([] if back else ["retry_timeout"])
    status = "completed" if back else "failed"
    records = 2 if provider == "openrouter" else 1
    assert pipeline.attempts(live) == [(0, 0, "completed", records), (1, 0, status, 3 * records), (2, 0, "completed", records)]
    _assert_repeats(pipeline, live, service)


# For each request ``openrouter`` records what was sent and the answer of the model, and ``azure`` only the latter.
_PROVIDERS: dict[str, dict[str, object]] = {
    "openrouter": {"model": "openai/gpt-5"},
    "azure": {"model": "gpt-5", "deployment_name": "gpt-5", "endpoint": "https://test.openai.azure.com"},
}


def _queries(
    tmp_path: Path,
    router: respx.MockRouter,
    clock: _Clock,
    rows: list[dict[str, object]],
    provider: str = "openrouter",
    *,
    slow: Answer = _capacity,
    expires_at: int = 2,
) -> tuple[_Pipeline, _Service]:
    def accept(request: httpx.Request) -> httpx.Response:
        smoke = b"smoke test" in request.content
        return completion("ready" if smoke else '{"score": 1}')

    service = _Service(clock, accept, slow, expires_at=expires_at)
    router.post(url__regex=r".*").mock(side_effect=service)
    fields = [{"suffix": "score", "type": "integer"}]
    options = {
        "provider": provider,
        **_PROVIDERS[provider],
        "api_key": "test-key",
        "required_input_fields": [],
        "max_capacity_retry_seconds": _LIMIT,
        "prompt_template": "Score {{ row.item }}",
        "pool_size": 1,
        "queries": {name: {"input_fields": {"item": name}, "output_fields": fields} for name in ("a", "b")},
    }
    return _pipeline(tmp_path, "llm", options, rows), service


# What the model answers to each request for the marked row, None if it has no capacity, and the recorded reason.
_REJECTED: dict[str, tuple[tuple[str | None, ...], str]] = {
    "no-json": (("no JSON",), "json_parse_failed"),
    "wrong-type": (('{"score": "high"}',), "field_type_mismatch"),
    "twice": (("no JSON", '{"score": "high"}'), "field_type_mismatch"),
    "then-capacity": (("no JSON", None), "json_parse_failed"),
    "capacity-first": ((None, "no JSON"), "json_parse_failed"),
}


def _rejecting(
    tmp_path: Path,
    router: respx.MockRouter,
    clock: _Clock,
    answers: tuple[str | None, ...],
    rows: list[dict[str, object]],
    provider: str = "openrouter",
) -> tuple[_Pipeline, _Service]:
    """The limit of the marked row ends with its last answer. The engine allows more attempts than it makes."""

    def slow(request: httpx.Request) -> httpx.Response:
        content = answers[service.requests - 1]
        return _capacity(request) if content is None else completion(content)

    pipeline, service = _queries(tmp_path, router, clock, rows, provider, slow=slow, expires_at=len(answers))
    pipeline.settings["retry"]["max_attempts"] = 5
    return pipeline, service


def _without_call_ids(pipeline: _Pipeline, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each run names the call of a rejected answer by an identity of its own."""
    failures = pipeline.failures

    def comparable(run_id: str) -> list[tuple[int, str, dict[str, Any]]]:
        found = failures(run_id)
        for _index, _destination, reason in found:
            for rejection in reason["rejected_attempts"]:
                assert rejection.pop("call_id")
        return found

    monkeypatch.setattr(pipeline, "failures", comparable)


@pytest.mark.parametrize("provider", ["openrouter", "azure"])
@pytest.mark.parametrize("rows", [_ROWS, _LATER_FIELD], ids=["first-query", "later-query"])
@pytest.mark.parametrize("case", _REJECTED)
def test_queries_out_of_time_after_a_rejected_answer_replay_and_verify(
    tmp_path: Path,
    router: respx.MockRouter,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, object]],
    provider: str,
    case: str,
) -> None:
    answers, expected = _REJECTED[case]
    pipeline, service = _rejecting(tmp_path, router, clock, answers, rows, provider)
    _without_call_ids(pipeline, monkeypatch)
    live, reason = _live(pipeline, service)
    assert (reason["reason"], reason["attempts"], service.requests) == (expected, len(answers), len(answers))
    assert len(reason["rejected_attempts"]) == len([answer for answer in answers if answer is not None])
    _assert_repeats(pipeline, live, service)


@_MODES
@pytest.mark.parametrize(
    "change",
    [{"attempts": 2}, {"reason": "no_results"}, {"failed_query_name": "b"}, {"more": 1}],
    ids=["attempts", "reason", "query", "extra"],
)
def test_time_limit_after_a_rejected_answer_must_agree_with_the_recorded_reason(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, mode: str, change: dict[str, object]
) -> None:
    pipeline, service = _rejecting(tmp_path, router, clock, ("no JSON",), _ROWS)
    live, _reason = _live(pipeline, service)
    _change_reason(pipeline, live, **change)
    service.start(measured=False)
    _assert_stops(pipeline, mode, _NAMES)


def test_queries_with_an_accepted_answer_after_a_rejected_one_go_on(tmp_path: Path, router: respx.MockRouter, clock: _Clock) -> None:
    """The source row met its limit. A slow replay or verify does not end it after the rejected answer."""
    pipeline, service = _rejecting(tmp_path, router, clock, ("no JSON", '{"score": 2}'), _LATER_FIELD)
    service.start(measured=False)
    live = pipeline.live(_NAMES)
    assert pipeline.failures(live) == []
    service.start(measured=True, expires_at=1)
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert clock.added > _LIMIT
    _assert_same_run(pipeline, live, pipeline.replay())


@pytest.mark.parametrize(
    "now",
    [completion("still no JSON"), completion('{"score": "high"}'), completion('{"score": 1}'), httpx.Response(429)],
    ids=["other-text", "other-reason", "accepted", "no-capacity"],
)
def test_verify_reports_another_answer_in_place_of_the_rejected_one(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, now: httpx.Response
) -> None:
    pipeline, service = _rejecting(tmp_path, router, clock, ("no JSON",), _LATER_FIELD)
    live, _reason = _live(pipeline, service)
    router.post(url__regex=r".*").mock(
        side_effect=lambda request: (
            now if b"SLOW" in request.content else completion("ready" if b"smoke test" in request.content else '{"score": 1}')
        )
    )
    result = pipeline.verify(_NAMES)
    assert result.exit_code == 2, result.output
    assert '"event": "verification_mismatch"' in result.output
    run_id = pipeline.last_run()
    assert [visit[0] for visit in pipeline.attempts(run_id)] == [visit[0] for visit in pipeline.attempts(live)]


# --- AWS --------------------------------------------------------------------

_UNITS = (
    "contextualGroundingPolicyUnits",
    "sensitiveInformationPolicyFreeUnits",
    "sensitiveInformationPolicyUnits",
    "topicPolicyUnits",
    "wordPolicyUnits",
)
_FILTERS = {
    "aws_bedrock_prompt_shield": ("PROMPT_ATTACK",),
    "aws_bedrock_content_safety": ("HATE", "INSULTS", "MISCONDUCT", "SEXUAL", "VIOLENCE"),
}


class _GuardrailSDK:
    """Accepts each text; the marked one uses up the time of its row."""

    def __init__(self, clock: _Clock, filters: tuple[str, ...]) -> None:
        self._clock = clock
        self._filters = filters
        self.measured = True
        self.requests = 0

    def apply_guardrail(self, **request: object) -> dict[str, object]:
        self.requests += 1
        if self.measured and "SLOW" in str(request["content"]):
            self._clock.added += _PASSED
        found = [{"type": name, "confidence": "NONE", "action": "NONE", "detected": False} for name in self._filters]
        return {
            "usage": {"contentPolicyUnits": 1, **dict.fromkeys(_UNITS, 0)},
            "action": "NONE",
            "outputs": [],
            "assessments": [{"contentPolicy": {"filters": found}}],
        }

    def close(self) -> None:
        pass


@pytest.mark.parametrize("plugin", _FILTERS)
def test_guardrail_row_out_of_time_replays_and_verifies(
    tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch, plugin: str
) -> None:
    sdk = _GuardrailSDK(clock, _FILTERS[plugin])
    monkeypatch.setattr("elspeth.plugins.transforms.aws._guardrail_transform.build_bedrock_runtime_client", lambda _region: sdk)
    options = {
        "guardrail_identifier": "testguardrail",
        "guardrail_version": "1",
        "region": "us-east-1",
        "fields": ["a", "b"],
        "row_deadline_seconds": _LIMIT,
    }
    pipeline = _pipeline(tmp_path, plugin, options, _ROWS)
    live = pipeline.live(_NAMES)
    ((index, _destination, reason),) = pipeline.failures(live)
    assert (index, reason["reason"], reason["field"], sdk.requests) == (1, "retry_timeout", "b", 5)
    sdk.measured = False

    _assert_same_run(pipeline, live, pipeline.replay())
    assert sdk.requests == 5
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert sdk.requests == 10


@pytest.mark.parametrize("plugin", _FILTERS)
def test_long_guardrail_field_replays_and_verifies_every_part(
    tmp_path: Path,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    plugin: str,
) -> None:
    sdk = _GuardrailSDK(clock, _FILTERS[plugin])
    sdk.measured = False
    monkeypatch.setattr("elspeth.plugins.transforms.aws._guardrail_transform.build_bedrock_runtime_client", lambda _region: sdk)
    options = {
        "guardrail_identifier": "testguardrail",
        "guardrail_version": "1",
        "region": "us-east-1",
        "fields": ["a", "b"],
    }
    pipeline = _pipeline(tmp_path, plugin, options, [{"a": "x" * 19_001, "b": "tail"}])

    live = pipeline.live(_NAMES)

    assert sdk.requests == 4
    assert pipeline.attempts(live) == [(0, 0, "completed", 4)]
    _assert_same_run(pipeline, live, pipeline.replay())
    assert sdk.requests == 4
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert sdk.requests == 8


@pytest.mark.parametrize("plugin", _FILTERS)
@pytest.mark.parametrize("part_index", [1, 2, 3], ids=["first", "middle", "last"])
def test_long_guardrail_field_time_limit_replays_and_verifies(
    tmp_path: Path,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    plugin: str,
    part_index: int,
) -> None:
    sdk = _GuardrailSDK(clock, _FILTERS[plugin])
    monkeypatch.setattr("elspeth.plugins.transforms.aws._guardrail_transform.build_bedrock_runtime_client", lambda _region: sdk)
    options = {
        "guardrail_identifier": "testguardrail",
        "guardrail_version": "1",
        "region": "us-east-1",
        "fields": ["a", "b"],
        "row_deadline_seconds": _LIMIT,
    }
    pipeline = _pipeline(tmp_path, plugin, options, _long_deadline_rows(part_index))
    live = pipeline.live(_NAMES)
    ((index, _destination, reason),) = pipeline.failures(live)
    assert (index, reason["reason"], reason["part_index"], reason["part_count"]) == (1, "retry_timeout", part_index, 3)
    assert [attempt[0] for attempt in pipeline.attempts(live)] == [0, 1, 2]
    sdk.measured = False
    _assert_same_run(pipeline, live, pipeline.replay())
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))


def test_long_guardrail_field_resumes_after_calls_completed(
    tmp_path: Path,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sdk = _GuardrailSDK(clock, _FILTERS["aws_bedrock_prompt_shield"])
    sdk.measured = False
    monkeypatch.setattr("elspeth.plugins.transforms.aws._guardrail_transform.build_bedrock_runtime_client", lambda _region: sdk)
    pipeline = PayloadPipeline.create(tmp_path)
    pipeline.source_rows({"text": "x" * 19_001})
    pipeline.transform(
        "shield",
        "aws_bedrock_prompt_shield",
        source="rows",
        on_success="out",
        guardrail_identifier="testguardrail",
        guardrail_version="1",
        region="us-east-1",
        fields=["text"],
    )
    process = AWSBedrockPromptShield.process

    def crash_after_calls(self: AWSBedrockPromptShield, row: Any, ctx: Any) -> Any:
        result = process(self, row, ctx)
        if "text" in row:
            raise SimulatedCrash
        return result

    with monkeypatch.context() as crash_patch, pytest.raises(SimulatedCrash):
        crash_patch.setattr(AWSBedrockPromptShield, "process", crash_after_calls)
        pipeline.run()
    run_id = pipeline.run_id()
    with pipeline.database() as database:
        pipeline._lapse(database, run_id)

    resumed = pipeline.resume(run_id)

    assert resumed.exit_code == 0, resumed.output
    assert sdk.requests == 6
    assert pipeline.rows() == [{"text": "x" * 19_001}]


class _TextractSDK(_FakeTextractSDK):
    """The job of the marked document runs, fails or arrives when its time is used up."""

    def __init__(self, clock: _Clock, ending: str) -> None:
        super().__init__()
        self._clock = clock
        self._ending = ending
        self.measured = True
        self.polls = 0

    def start_document_analysis(self, **request: Any) -> Mapping[str, object]:
        name = "job-slow" if "SLOW" in str(request["DocumentLocation"]) else "job-ok"
        return {"JobId": name, "ResponseMetadata": _response_metadata("start")}

    def get_document_analysis(self, **request: Any) -> Mapping[str, object]:
        if request["JobId"] == "job-slow":
            self.polls += 1
            if self.measured and self.polls == 2:
                self._clock.added += _PASSED
            if self._ending == "transient":
                error = {"Error": {"Code": "ThrottlingException", "Message": "later"}, "ResponseMetadata": {"HTTPStatusCode": 503}}
                raise ClientError(error, "GetDocumentAnalysis")
            if self._ending == "running" or self.polls == 1:
                return {"JobStatus": "IN_PROGRESS", "ResponseMetadata": _response_metadata("poll")}
        return {
            "JobStatus": "SUCCEEDED",
            "DocumentMetadata": {"Pages": 1},
            "AnalyzeDocumentModelVersion": "integration-model",
            "Blocks": _page_one_blocks(),
            "ResponseMetadata": _response_metadata("poll"),
        }


def _textract(tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch, ending: str) -> tuple[_Pipeline, _TextractSDK, str]:
    sdk = _TextractSDK(clock, ending)
    module = "elspeth.plugins.transforms.aws.textract_document_analysis"
    monkeypatch.setattr(f"{module}.build_textract_sdk_client", lambda **_options: sdk)
    monkeypatch.setattr(f"{module}.build_s3_head_bucket_sdk_client", lambda **_options: _FakeS3SDK())
    options = {
        "region": "ap-southeast-2",
        "auth_mode": "default_chain",
        "bucket_field": "bucket",
        "key_field": "key",
        "feature_types": ["TABLES"],
        "text_field": "text",
        "poll_interval_seconds": 0.1,
        "poll_max_interval_seconds": 0.1,
        "poll_timeout_seconds": float(_LIMIT),
        "batch_wait_timeout_seconds": 600.0,
    }
    pipeline = _pipeline(
        tmp_path,
        "aws_textract_document_analysis",
        options,
        [{"bucket": "documents", "key": f"{name}.pdf"} for name in ("one", "SLOW", "last")],
    )
    pipeline.settings["retry"]["max_attempts"] = 1
    live = pipeline.live(_NAMES)
    assert [index for index, _destination, _reason in pipeline.failures(live)] == [1]
    assert sdk.polls == 2
    sdk.measured = False
    sdk.polls = 0
    return pipeline, sdk, live


@pytest.mark.parametrize("ending", ["running", "late-result", "transient"])
def test_textract_row_out_of_time_replays_and_verifies(tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch, ending: str) -> None:
    pipeline, sdk, live = _textract(tmp_path, clock, monkeypatch, ending)
    assert _stored_errors(pipeline, live) == ([VerifiedDocumentRetryableError.__name__] if ending == "transient" else [])
    # Each run gives its check of the bucket an identity of its own.
    failures = pipeline.failures

    def same_check(run_id: str) -> list[tuple[int, str, dict[str, Any]]]:
        found = failures(run_id)
        for _index, _destination, reason in found:
            if ending != "transient":
                assert reason["bucket_region_verification"].pop("flight_id")
        return found

    monkeypatch.setattr(pipeline, "failures", same_check)
    _assert_same_run(pipeline, live, pipeline.replay())
    assert sdk.polls == 0
    _assert_same_run(pipeline, live, pipeline.verify(_NAMES))
    assert sdk.polls == 2


# --- Records which do not agree ---------------------------------------------


def _change_reason(pipeline: _Pipeline, live: str, **values: object) -> None:
    with pipeline.database() as db, db.engine.begin() as connection:
        row = node_states_table.c.state_id == _failed_state(connection, live)
        reason = json.loads(connection.execute(select(node_states_table.c.error_json).where(row)).scalar_one())
        text = json.dumps({**reason, **values}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert connection.execute(update(node_states_table).where(row).values(error_json=text)).rowcount == 1


@_MODES
@pytest.mark.parametrize("kind", ["safety", "analysis", "queries"])
def test_time_limit_must_agree_with_the_recorded_calls(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, mode: str, kind: str
) -> None:
    if kind == "safety":
        pipeline, service = _safety(tmp_path, router, clock, "azure_content_safety", slow=_capacity, rows=_ROWS, expires_at=2)
    elif kind == "analysis":
        pipeline, service = _analysis(tmp_path, router, clock, "azure_document_intelligence", "running", expires_at=3)
    else:
        pipeline, service = _queries(tmp_path, router, clock, _ROWS)
    live, _reason = _live(pipeline, service)
    # A request to the model has one call for what was sent and one for the answer of the model.
    _damage_calls(pipeline, live, "duplicate", expected=service.requests * (2 if kind == "queries" else 1))
    service.start(measured=False)
    _assert_stops(pipeline, mode, _NAMES)


@_MODES
@pytest.mark.parametrize(
    "change",
    [{"field": "a"}, {"reason": "api_error"}, {"reason": "poll_timeout"}, {"elapsed_seconds": "long"}, {"max_seconds": 1}, {"more": 1}],
    ids=["field", "no-limit", "other-limit", "elapsed", "max", "extra"],
)
def test_time_limit_must_agree_with_the_recorded_reason(
    tmp_path: Path, router: respx.MockRouter, clock: _Clock, mode: str, change: dict[str, object]
) -> None:
    pipeline, service = _safety(tmp_path, router, clock, "azure_content_safety", slow=None, rows=_ROWS, expires_at=1)
    live, _reason = _live(pipeline, service)
    _change_reason(pipeline, live, **change)
    service.start(measured=False)
    _assert_stops(pipeline, mode, _NAMES)
