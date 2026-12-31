"""A step that asks a model waits while the service is away, and one bad request does not hold the worker as long."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from itertools import chain, repeat
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from elspeth.contracts import TokenInfo, TransformResult
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import SchedulerLeaseLostError
from elspeth.contracts.generation import LLMClientError, MalformedGenerationError, ModelWaitNotice
from elspeth.contracts.limiter_wait import cancel_limiter_waits_on, renew_claim_during_limiter_waits
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core import service_waits
from elspeth.core.service_waits import model_wait_of_run
from elspeth.engine.admission import admit_work
from elspeth.engine.executors import TransformExecutor
from elspeth.plugins.infrastructure.clients.llm import ContentPolicyError, NetworkError, RateLimitError, ServerError
from elspeth.plugins.transforms.llm.provider import LLMQueryResult
from elspeth.plugins.transforms.llm.providers.gateway import _failure_without_gateway_code
from tests.fixtures.executors import _make_factory, _make_span_factory
from tests.fixtures.factories import make_context
from tests.unit.engine.conftest import make_test_step_resolver
from tests.unit.plugins.infrastructure.test_row_time_limit import _session
from tests.unit.plugins.llm.test_transform import _make_config, _make_ctx, _make_row, _make_transform_with_mock_provider

_QUERY = {"input_fields": {"text": "text"}}
_WAYS: dict[str, dict[str, Any]] = {"one-question": {}, "one-after-the-other": {"queries": {"target": _QUERY}}}
# The pause of the parallel way begins with one second here, as in the other two.
_EVERY_WAY = {**_WAYS, "parallel": {"queries": {"target": _QUERY}, "pool_size": 2, "recovery_step_ms": 1000}}

type Outcome = LLMClientError | str


def _away() -> LLMClientError:
    return RateLimitError("busy")


def _broken() -> LLMClientError:
    return ServerError("500")


class _Clock:
    """Time that passes only in a pause or in a request."""

    def __init__(self) -> None:
        self.now = 0.0
        self.pauses: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    found = _Clock()
    monkeypatch.setattr(time, "monotonic", lambda: found.now)
    monkeypatch.setattr(time, "sleep", found.sleep)
    return found


def _answers(provider: Mock, outcomes: Iterator[Outcome], *, before: Callable[[], None] = lambda: None) -> None:
    def reply(*_args: Any, **_kwargs: Any) -> LLMQueryResult:
        before()
        outcome = next(outcomes)
        if isinstance(outcome, LLMClientError):
            raise outcome
        return LLMQueryResult(content=outcome, model="test", usage=TokenUsage.unknown())

    provider.execute_query.side_effect = reply


def _row(outcomes: Iterator[Outcome], *, before: Callable[[], None] = lambda: None, **options: Any) -> tuple[TransformResult, int]:
    transform, provider = _make_transform_with_mock_provider(_make_config(**options))
    _answers(provider, outcomes, before=before)
    try:
        return transform._process_row(_make_row(), _make_ctx()), provider.execute_query.call_count
    finally:
        transform.close()


@pytest.mark.parametrize("way", _WAYS)
def test_a_row_waits_until_the_service_is_back(clock: _Clock, way: str) -> None:
    result, calls = _row(chain((_away() for _ in range(40)), ["ready"]), **_WAYS[way])
    assert (result.status, calls) == ("success", 41)
    assert clock.pauses == [1, 2, 4, 8, 16, *[30] * 35]


@pytest.mark.parametrize("way", _EVERY_WAY)
@pytest.mark.parametrize(("status", "reason"), [(401, "key_refused"), (402, "no_credit")])
def test_refusal_on_third_row_recovers_in_place(way: str, status: int, reason: str, request: pytest.FixtureRequest) -> None:
    options = dict(_EVERY_WAY[way])
    if "queries" in options:
        options["queries"] = {"sibling": {**_QUERY, "template": "Sibling: {{ row.text }}"}, "target": _QUERY}
    if way == "parallel":
        options["recovery_step_ms"] = 1
    else:
        request.getfixturevalue("clock")
    transform, provider = _make_transform_with_mock_provider(_make_config(**options))
    transform.node_id = "transform_score_1"
    transform.step_name = "score"
    transform.key_entry = "MODEL"
    seen: list[ModelWaitNotice | None] = []
    asked: list[str] = []

    def reply(messages: Sequence[ChatMessage], **_kwargs: Any) -> LLMQueryResult:
        prompt = messages[-1].content
        assert isinstance(prompt, str)
        if prompt.startswith("Sibling:"):
            asked.append(prompt)
        else:
            seen.append(model_wait_of_run("run-123"))
            if len(seen) in (3, 4):
                assert prompt == "Classify: 2"
                raise _failure_without_gateway_code(status)
        return LLMQueryResult(content="ok", model="test", usage=TokenUsage.unknown())

    provider.execute_query.side_effect = reply
    try:
        rows = [transform._process_row(_make_row({"text": str(i)}), _make_ctx()).status for i in range(6)]
    finally:
        transform.close()
    assert rows == ["success"] * 6
    assert asked == ([f"Sibling: {i}" for i in range(6)] if "queries" in options else [])
    assert len(seen) == 8 and seen[:3] == [None] * 3 and seen[5:] == [None] * 3
    first, second = seen[3:5]
    assert first is not None and second is not None
    assert (first.kind, first.step, first.key_entry) == (reason, "score", "MODEL")
    assert first.until is not None and first.until > first.since == second.since


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize("status", [401, 402])
def test_each_row_has_its_own_refusal_budget(clock: _Clock, way: str, status: int) -> None:
    transform, provider = _make_transform_with_mock_provider(_make_config(**_WAYS[way]))
    _answers(provider, chain((_failure_without_gateway_code(status) for _ in range(126)), ["ok"]))
    try:
        first = transform._process_row(_make_row(), _make_ctx())
        assert first.reason is not None and first.reason["reason"] == "retry_timeout"
        assert clock.now == 3600 and provider.execute_query.call_count == 125
        assert transform._process_row(_make_row(), _make_ctx()).status == "success"
        assert clock.now == 3601 and provider.execute_query.call_count == 127
    finally:
        transform.close()


@pytest.mark.parametrize("status", [401, 402])
def test_pool_waits_again_after_a_row_exhausts_its_budget(clock: _Clock, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    from elspeth.plugins.infrastructure.pooling import PooledExecutor

    def pause(_pool: PooledExecutor, seconds: float, *_events: Event | None) -> tuple[bool, float]:
        clock.sleep(seconds)
        return False, seconds * 1000

    monkeypatch.setattr(PooledExecutor, "_wait_interruptibly", pause)
    transform, provider = _make_transform_with_mock_provider(_make_config(**_EVERY_WAY["parallel"], max_capacity_retry_seconds=10))

    _answers(provider, chain((_failure_without_gateway_code(status) for _ in range(5)), ["ok"]))
    try:
        first = transform._process_row(_make_row(), _make_ctx())
        assert first.reason is not None and first.reason["reason"] == "retry_timeout"
        assert clock.now == 10 and provider.execute_query.call_count == 4
        assert transform._process_row(_make_row(), _make_ctx()).status == "success"
        assert clock.now > 10 and provider.execute_query.call_count == 6
    finally:
        transform.close()


@pytest.mark.parametrize("way", _EVERY_WAY)
@pytest.mark.parametrize("status", [400, 403])
def test_permanent_http_failure_after_key_refusal(way: str, status: int, request: pytest.FixtureRequest) -> None:
    if way != "parallel":
        request.getfixturevalue("clock")
    options = {**_EVERY_WAY[way], "recovery_step_ms": 1}
    result, calls = _row(iter([_failure_without_gateway_code(401), _failure_without_gateway_code(status), "too late"]), **options)
    assert (result.status, calls) == ("error", 2)


@pytest.mark.parametrize("status", [401, 402])
def test_replay_of_refused_calls_never_pauses(clock: _Clock, status: int) -> None:
    ctx = _make_ctx()
    ctx.run_mode, ctx.replay_from, ctx.call_mode_session = RunMode.REPLAY, "source", _session(RunMode.REPLAY, None)
    transform, provider = _make_transform_with_mock_provider()
    _answers(provider, iter([_failure_without_gateway_code(status), "ok"]))
    try:
        assert transform._process_row(_make_row(), ctx).status == "success"
    finally:
        transform.close()
    assert provider.execute_query.call_count == 2 and clock.pauses == []


@pytest.mark.parametrize("way", _WAYS)
def test_the_notice_tracks_the_actual_retry_limit(clock: _Clock, monkeypatch: pytest.MonkeyPatch, way: str) -> None:
    start = datetime(2026, 3, 4, 14, 3, tzinfo=UTC)
    monkeypatch.setattr(service_waits, "datetime", SimpleNamespace(now=lambda zone: start + timedelta(seconds=clock.now)))
    seen: list[ModelWaitNotice | None] = []
    result, _ = _row(
        iter([_broken(), _broken(), _broken(), _away(), _broken(), "ready"]),
        before=lambda: seen.append(model_wait_of_run("run-123")),
        **_WAYS[way],
    )
    long = start + timedelta(hours=1)
    first = ModelWaitNotice("one_request", start, long)
    short = ModelWaitNotice("one_request", start, start + timedelta(minutes=10))
    away = ModelWaitNotice("service_away", start, long)
    assert seen == [None, first, first, short, away, away]
    assert result.status == "success"
    assert model_wait_of_run("run-123") is None


def test_the_next_query_does_not_inherit_the_wait(clock: _Clock) -> None:
    seen: list[ModelWaitNotice | None] = []
    result, _ = _row(
        iter([_away(), "ok", "ready"]),
        before=lambda: seen.append(model_wait_of_run("run-123")),
        queries={"first": _QUERY, "second": _QUERY},
    )
    assert result.status == "success"
    assert seen[0] is None and seen[1] is not None and seen[2] is None


@pytest.mark.parametrize("way", _EVERY_WAY)
def test_the_wait_leaves_on_an_exception_even_in_the_pool(way: str) -> None:
    calls = 0

    def fail_on_retry() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            notice = model_wait_of_run("run-123")
            assert notice is not None and notice.kind == "service_away"
            assert notice.until is not None and notice.until > notice.since
            raise RuntimeError("interrupted request")

    with pytest.raises(RuntimeError, match="interrupted request"):
        _row(iter([_away(), "unused"]), before=fail_on_retry, **_EVERY_WAY[way])
    assert model_wait_of_run("run-123") is None


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize("status", [429, 503, 401, 402])
def test_run_stop_interrupts_the_pause_before_the_engine_leaves(clock: _Clock, way: str, status: int) -> None:
    """The worker can see shutdown while the engine still waits for this row."""

    class Signal(Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout is not None
            # Shutdown at 10 ms wakes only its own waiter. The engine stays attached.
            deadline = clock.now + timeout
            clock.now = min(deadline, 0.01) if self is shutdown else deadline
            if clock.now >= 0.01:
                shutdown.set()
            return self.is_set()

    shutdown, wait_ended = Signal(), Signal()
    ctx = _make_ctx()
    ctx.shutdown_event = shutdown
    transform, provider = _make_transform_with_mock_provider(_make_config(**_WAYS[way]))
    _answers(provider, iter([_away() if status == 429 else _failure_without_gateway_code(status), "too late"]))
    try:
        with cancel_limiter_waits_on(wait_ended):
            result = transform._process_row(_make_row(), ctx)
    finally:
        transform.close()
    assert shutdown.is_set() and not wait_ended.is_set()
    assert model_wait_of_run(ctx.run_id) is None
    assert clock.now <= 0.1
    assert result.status == "error" and not result.retryable and result.reason is not None
    assert result.reason["reason"] == "shutdown_requested"
    assert provider.execute_query.call_count == 1


def test_replay_ends_at_the_last_recorded_call_without_waiting(clock: _Clock) -> None:
    recorded = {
        "reason": "retry_timeout",
        "error": "busy",
        "error_type": "RateLimitError",
        "attempts": 2,
        "elapsed_seconds": 7,
        "max_seconds": 7,
    }
    session = _session(RunMode.REPLAY, recorded)
    ctx = _make_ctx()
    ctx.run_mode, ctx.replay_from, ctx.call_mode_session = RunMode.REPLAY, "source", session
    transform, provider = _make_transform_with_mock_provider(_make_config(max_capacity_retry_seconds=7))
    _answers(provider, iter([_away(), _away(), "too late"]))
    session.source_call_repeated.side_effect = lambda call_id: call_id == "first" or provider.execute_query.call_count == 2
    try:
        result = transform._process_row(_make_row(), ctx)
    finally:
        transform.close()
    assert result.status == "error" and not result.retryable and result.reason == recorded
    assert provider.execute_query.call_count == 2
    assert clock.pauses == []


def test_explicit_thirty_second_wait_ends_only_the_row(clock: _Clock) -> None:
    result, _calls = _row(repeat(_away()), queries={"target": _QUERY}, max_capacity_retry_seconds=30)
    assert clock.now == 30
    assert result.status == "error" and not result.retryable and result.reason is not None
    assert (result.reason["reason"], result.reason["elapsed_seconds"], result.reason["max_seconds"]) == ("retry_timeout", 30, 30)
    assert model_wait_of_run("run-123") is None


@pytest.mark.parametrize("way", _WAYS)
def test_the_limit_of_the_step_ends_the_wait_and_only_the_row(clock: _Clock, way: str) -> None:
    result, calls = _row((_away() for _ in repeat(None)), **_WAYS[way])
    assert result.status == "error" and not result.retryable and result.reason is not None
    assert (result.reason["reason"], result.reason["elapsed_seconds"], result.reason["max_seconds"]) == ("retry_timeout", 3600, 3600)
    # Six tries in the 31 seconds of the growing pauses, 118 more at every 30 seconds, and the last one at the limit.
    assert calls == 125


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize("failure", [ServerError("500"), NetworkError("no answer in time")], ids=["server-error", "no-answer"])
def test_a_failure_that_can_belong_to_the_request_has_a_short_limit(clock: _Clock, way: str, failure: LLMClientError) -> None:
    result, _calls = _row(repeat(failure), **_WAYS[way])
    assert result.reason is not None
    assert (result.reason["reason"], result.reason["elapsed_seconds"], result.reason["max_seconds"]) == ("retry_timeout", 600, 600)


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize(("limit", "calls_made"), [(3600, 3), (500, 2)], ids=["short-limit", "limit-of-the-step"])
def test_a_slow_request_has_three_tries_within_the_limit_of_the_step(clock: _Clock, way: str, limit: int, calls_made: int) -> None:
    def slow() -> None:
        clock.now += 400

    result, calls = _row(repeat(NetworkError("no answer in time")), before=slow, max_capacity_retry_seconds=limit, **_WAYS[way])
    assert result.reason is not None and result.reason["reason"] == "retry_timeout"
    assert calls == calls_made
    assert result.reason["max_seconds"] == (600 if limit == 3600 else limit)


@pytest.mark.parametrize("way", _WAYS)
def test_the_long_limit_holds_once_the_service_says_that_it_is_away(clock: _Clock, way: str) -> None:
    away = ServerError("503")
    away.service_away = True
    outcomes = chain([_broken(), _broken(), away], (_broken() for _ in repeat(None)))
    result, _calls = _row(outcomes, **_WAYS[way])
    assert result.reason is not None and result.reason["elapsed_seconds"] == 3600


def test_each_query_has_the_short_limit_for_itself(clock: _Clock) -> None:
    requests = iter(range(1000))

    def slow_first() -> None:
        if next(requests) == 0:
            clock.now += 700

    queries = {"first": _QUERY, "second": _QUERY}
    result, _calls = _row(chain(["ready"], (_broken() for _ in repeat(None))), before=slow_first, queries=queries)
    assert result.reason is not None and result.reason["failed_query_name"] == "second"
    assert (result.reason["elapsed_seconds"], result.reason["max_seconds"]) == (1300, 1300)


@pytest.mark.parametrize("way", _WAYS)
def test_a_refused_request_does_not_wait(clock: _Clock, way: str) -> None:
    result, calls = _row(iter([ContentPolicyError("refused")]), **_WAYS[way])
    assert (result.status, calls, clock.pauses) == ("error", 1, [])


def test_a_malformed_answer_after_a_wait_goes_to_the_engine(clock: _Clock) -> None:
    """The engine counts these. The wait before it is no attempt of the row."""
    with pytest.raises(MalformedGenerationError):
        _row(iter([_away(), "no JSON"]), output_fields=[{"suffix": "score", "type": "integer"}])
    assert clock.pauses == [1]


def test_a_later_failure_does_not_carry_the_earlier_one(clock: _Clock) -> None:
    """The kind of a failure is read from its chain, so the chain must hold nothing of the try before."""
    failures = [_away(), _away()]
    transform, provider = _make_transform_with_mock_provider(_make_config(max_capacity_retry_seconds=1))
    _answers(provider, iter(failures))
    try:
        transform._process_row(_make_row(), _make_ctx())
    finally:
        transform.close()
    assert provider.execute_query.call_count == 2
    assert [failure.__context__ for failure in failures] == [None, None]


class _Engine:
    """The part of the engine that gives a row to the step and waits for it."""

    def __init__(self, way: str, **options: int) -> None:
        factory = _make_factory()
        self._executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            make_test_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        self.transform, self.provider = _make_transform_with_mock_provider(_make_config(**(_EVERY_WAY[way] | options)))
        self.transform.node_id = "llm"
        self._executor._get_batch_adapter(self.transform)

    def invoke(self, *, shutdown: Event, renew: Callable[[], None]) -> TransformResult:
        token = TokenInfo(row_id="row", token_id="token", row_data=_make_row())
        ctx = make_context(token=token, state_id="attempt")
        ctx.shutdown_event = shutdown
        admitted = admit_work(shutdown)
        assert admitted is not None
        with renew_claim_during_limiter_waits(renew):
            return self._executor._invoke_transform(
                permit=admitted, transform=self.transform, batch_runtime=self.transform, token=token, ctx=ctx, state_id="attempt"
            )


@pytest.fixture
def engine(request: pytest.FixtureRequest) -> Iterator[_Engine]:
    found = _Engine(request.param)
    try:
        yield found
    finally:
        found.transform.close()


_THREE_WAYS = pytest.mark.parametrize("engine", _EVERY_WAY, indirect=True)


def _away_for(engine: _Engine, requests: int, *, before: Callable[[], None]) -> None:
    """The service always comes back, so a step that misses its signal ends the test red and not after an hour."""
    _answers(engine.provider, chain((_away() for _ in range(requests)), repeat("ready")), before=before)


@_THREE_WAYS
def test_the_claim_is_renewed_while_the_step_waits_for_the_service(engine: _Engine) -> None:
    asked = Event()
    renewals: list[str] = []
    _away_for(engine, 1, before=asked.set)
    result = engine.invoke(shutdown=Event(), renew=lambda: renewals.append("renewed") if asked.is_set() else None)
    assert result.status == "success"
    assert renewals, "The engine did not renew the claim in any pause"


@_THREE_WAYS
@pytest.mark.parametrize("status", [429, 401])
def test_a_claim_lost_in_the_wait_ends_the_tries_too(engine: _Engine, status: int) -> None:
    asked, asked_again = Event(), Event()

    def before() -> None:
        (asked_again if asked.is_set() else asked).set()

    def renew() -> None:
        raise SchedulerLeaseLostError(work_item_id="item", lease_owner="worker", run_id="run")

    if status == 429:
        _away_for(engine, 3, before=before)
    else:
        _answers(engine.provider, iter([_failure_without_gateway_code(status), "too late"]), before=before)
    with pytest.raises(SchedulerLeaseLostError):
        engine.invoke(shutdown=Event(), renew=renew)
    assert not asked_again.wait(2.5), "A step without its claim still asks the service"


@pytest.mark.parametrize("way", _EVERY_WAY)
@pytest.mark.parametrize("status", [429, 402])
def test_a_stop_ends_the_wait_at_once(way: str, status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine then decides by the cause of the stop. The step makes no further request."""
    # Hold the first retry well past the guard in both sequential and pooled execution.
    monkeypatch.setattr("elspeth.plugins.transforms.llm.service_wait._FIRST_PAUSE_SECONDS", 30.0)
    engine = _Engine(way, max_dispatch_delay_ms=30_000, recovery_step_ms=30_000)
    shutdown, asked_again = Event(), Event()
    signalled: list[float] = []

    def stop_run() -> None:
        # The engine renews the claim when the worker is in its service wait.
        if not shutdown.is_set():
            signalled.append(time.monotonic())
            shutdown.set()

    def before() -> None:
        if shutdown.is_set():
            asked_again.set()

    if status == 429:
        _away_for(engine, 3, before=before)
    else:
        _answers(engine.provider, iter([_failure_without_gateway_code(status), "too late"]), before=before)
    try:
        try:
            result = engine.invoke(shutdown=shutdown, renew=stop_run)
        except InterruptedError:
            pass
        else:
            assert result.reason is not None and result.reason["reason"] == "shutdown_requested"
        # The engine may return before the worker. Check both before closing the transform.
        assert signalled
        engine.transform.flush_batch_processing(timeout=5)
        assert time.monotonic() - signalled[0] < 5
        assert not asked_again.is_set(), "A stopped step still asks the service"
    finally:
        engine.transform.close()
