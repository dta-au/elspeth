"""Limiter admission remains separate from generation retries and provider time."""

import json
from collections import Counter
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event, Lock, local
from unittest.mock import patch

import httpx
import pytest
import respx
from sqlalchemy import select

from elspeth.contracts import CallStatus, CallType, RunStatus
from elspeth.contracts.config import RuntimeRateLimitConfig
from elspeth.contracts.errors import GracefulShutdownError, LimiterWaitExceeded
from elspeth.contracts.payload_store import PayloadStore
from elspeth.contracts.rate_limit import RunCallDecision
from elspeth.core.config import RateLimitSettings, ServiceRateLimit, SinkSettings, SourceSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.execution.calls import CallAuditRepository
from elspeth.core.landscape.schema import calls_table, node_states_table, operations_table, runs_table, transform_errors_table
from elspeth.core.rate_limit import RateLimiter, RateLimitRegistry
from elspeth.engine.batch_adapter import RowWaiter
from elspeth.engine.orchestrator import Orchestrator
from tests.fixtures.generation import completion, generation_pipeline, generation_settings


@pytest.mark.parametrize("phase", ["runtime_preflight", "source_load", "sink_start"])
def test_stop_during_uncapped_permit_wait_interrupts_the_run(tmp_path, landscape_db, payload_store, phase, monkeypatch):
    from elspeth.plugins.infrastructure.clients.base import CallTiming, acquire_rate_limit
    from elspeth.plugins.sinks.json_sink import JSONSink

    settings = generation_settings(tmp_path)
    if phase == "source_load":
        source = SourceSettings(
            plugin="llm",
            on_success="output",
            options={
                "provider": "openrouter",
                "model": "openai/gpt-4o-mini",
                "api_key": "test-key",
                "prompt_template": "Summarise the topic.",
                "schema": {"mode": "observed"},
                "on_validation_failure": "discard",
            },
        )
        settings = settings.model_copy(update={"sources": {"primary": source}, "transforms": []})
    if phase == "sink_start":
        start = JSONSink.on_start

        def check_sink(sink, ctx):
            start(sink, ctx)
            acquire_rate_limit(ctx.rate_limit_registry.get_limiter("output_check"), timing=CallTiming())

        monkeypatch.setattr(JSONSink, "on_start", check_sink)
    graph, config = generation_pipeline(settings)
    requests = []
    waits = []

    def occupied(service, rate):
        requests.append(service)
        return RunCallDecision(False, 60)

    class StopAtWait(Event):
        def wait(self, timeout=None):
            if requests and not self.is_set():
                waits.append(timeout)
                self.set()
            return super().wait(timeout)

    shutdown = StopAtWait()
    policy = RuntimeRateLimitConfig(True, 1, None, {}, 0.1)
    with (
        closing(RateLimitRegistry(policy, counter=occupied)) as registry,
        respx.mock(assert_all_mocked=True) as router,
        pytest.raises(GracefulShutdownError) as stopped,
    ):
        Orchestrator(landscape_db, rate_limit_registry=registry).run(
            config, graph=graph, settings=settings, payload_store=payload_store, shutdown_event=shutdown
        )
    assert requests == ["output_check" if phase == "sink_start" else "openrouter"]
    assert waits == [0.25]
    assert not router.calls
    with landscape_db.engine.connect() as conn:
        run_id = stopped.value.run_id
        assert conn.scalar(select(runs_table.c.status).where(runs_table.c.run_id == run_id)) == RunStatus.INTERRUPTED
        if phase != "sink_start":
            calls = conn.execute(
                select(calls_table.c.call_type, calls_table.c.error_json)
                .join(operations_table, calls_table.c.operation_id == operations_table.c.operation_id)
                .where(operations_table.c.run_id == run_id, operations_table.c.operation_type == phase)
            ).all()
            assert Counter(call.call_type for call in calls) == {CallType.HTTP: 1, CallType.LLM: 1}
            assert all(json.loads(call.error_json)["request_sent"] is False for call in calls)


class _AttemptClock(local):
    """Make the next acquire on the rejected query's worker wait 30 seconds."""

    now = 0.0
    retry_pending = False

    def perf_counter(self) -> float:
        return self.now


@pytest.mark.parametrize("pool_size", [1, 10], ids=["sequential", "pooled"])
@pytest.mark.parametrize("cap", [None, 30.0], ids=["recover", "cap"])
def test_limiter_wait_after_rejection_preserves_siblings_and_next_row(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, pool_size: int, cap: float | None
) -> None:
    settings = generation_settings(tmp_path, queries=10, pool_size=pool_size)
    with (tmp_path / "input.csv").open("a") as source:
        source.write(",".join(f"next{i}" for i in range(10)) + "\n")
    rate_limit = RateLimitSettings(services={"openrouter": ServiceRateLimit(limiter_wait_seconds=cap)})
    quarantine = SinkSettings(
        plugin="json",
        on_write_failure="discard",
        options={"path": str(tmp_path / "quarantine.json"), "schema": {"mode": "observed"}},
    )
    settings = settings.model_copy(
        update={
            "rate_limit": rate_limit,
            "transforms": [settings.transforms[0].model_copy(update={"on_error": "quarantine"})],
            "sinks": {**settings.sinks, "quarantine": quarantine},
        }
    )
    graph, config = generation_pipeline(settings)
    clock = _AttemptClock()
    sends: Counter[str] = Counter()
    lock = Lock()

    def answer(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][-1]["content"].splitlines()[0]
        with lock:
            sends[prompt] += 1
            index = sends[prompt]
        clock.now += 0.125
        if prompt == "This is a pre-flight smoke test. Please reply with ok.":
            return completion("ready")
        if prompt == "Score item9" and index == 1:
            clock.retry_pending = True
            return completion("{")
        return completion(json.dumps({"score": int(prompt[-1])}))

    with closing(RateLimitRegistry(RuntimeRateLimitConfig.from_settings(rate_limit))) as registry:
        limiter = registry.get_limiter("openrouter")
        assert isinstance(limiter, RateLimiter)
        grant = limiter._limiter.try_acquire

        def acquire(name: str, weight: int) -> bool:
            if clock.retry_pending:
                clock.retry_pending = False
                clock.now += 30
                if cap is not None:
                    return False  # The real limiter must enforce its configured deadline.
            return grant(name, weight=weight)

        with (
            respx.mock(assert_all_mocked=True) as router,
            patch("elspeth.plugins.infrastructure.clients.base.time", clock),
            patch.object(limiter, "_monotonic", clock.perf_counter),
            patch.object(limiter._limiter, "try_acquire", acquire),
        ):
            router.post("https://openrouter.ai/api/v1/chat/completions").mock(side_effect=answer)
            result = Orchestrator(landscape_db, rate_limit_registry=registry).run(
                config, graph=graph, settings=settings, payload_store=payload_store
            )

    assert sends.pop("This is a pre-flight smoke test. Please reply with ok.") == 1
    expected = {f"Score {row}{i}": 1 for row in ("item", "next") for i in range(10)}
    if cap is None:
        expected["Score item9"] = 2
    assert sends == expected
    with landscape_db.engine.connect() as conn:
        calls = conn.execute(
            select(calls_table, node_states_table.c.attempt, node_states_table.c.success_reason_json)
            .join(node_states_table)
            .where(node_states_table.c.run_id == result.run_id)
        ).all()
        errors = conn.execute(select(transform_errors_table).where(transform_errors_table.c.run_id == result.run_id)).all()
    assert Counter(call.call_type for call in calls) == {CallType.HTTP: 21, CallType.LLM: 21}
    assert {call.attempt for call in calls} == {0}
    waited = [call for call in calls if call.limiter_wait_ms == 30000]
    assert Counter(call.call_type for call in waited) == {CallType.HTTP: 1, CallType.LLM: 1}
    assert all(call.latency_ms == 125 and call.limiter_wait_ms == 0 for call in calls if call not in waited)
    (rejected,) = [call for call in calls if call.call_type == CallType.LLM and call.status == CallStatus.ERROR and call not in waited]
    assert json.loads(rejected.error_json)["type"] == "MalformedGenerationError"
    assert all(call.state_id == rejected.state_id for call in waited)
    evidence = [{"call_id": rejected.call_id, "reason": "json_parse_failed"}]
    output = json.loads((tmp_path / "output.json").read_text())
    assert output[-1]["text9"] == "next9"
    assert all([row[f"q{i}_score"] for i in range(10)] == list(range(10)) for row in output)
    if cap is None:
        assert result.status is RunStatus.COMPLETED and len(output) == 2
        assert not errors
        assert all(call.status == CallStatus.SUCCESS and call.latency_ms == 125 for call in waited)
        assert json.loads(rejected.success_reason_json)["metadata"]["rejected_attempts"] == evidence
    else:
        assert result.status is RunStatus.COMPLETED_WITH_FAILURES and len(output) == 1
        assert all(call.status == CallStatus.ERROR and call.latency_ms is None and call.response_ref is None for call in waited)
        for call in waited:
            refusal = LimiterWaitExceeded.from_audit_dict(json.loads(call.error_json))
            assert refusal.service == "openrouter" and refusal.wait_budget_seconds == cap
        (error,) = errors
        details = json.loads(error.error_details_json)
        assert error.destination == "quarantine"
        assert details["reason"] == "limiter_wait_exceeded" and details["request_sent"] is False
        assert details["failed_query_index"] == 9 and details["discarded_successful_queries"] == 9
        assert details["rejected_attempts"] == evidence
        assert json.loads((tmp_path / "quarantine.json").read_text()) == [{f"text{i}": f"item{i}" for i in range(10)}]


@pytest.mark.parametrize(("queries", "pause_at"), [(1, CallType.HTTP), (8, CallType.LLM)])
def test_shutdown_finishes_interrupted_call_payloads_before_releasing_the_row(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, queries: int, pause_at: CallType
) -> None:
    """Every acquire has already stopped when the outer waiter observes shutdown."""
    settings = generation_settings(tmp_path, queries=queries, pool_size=queries)
    graph, config = generation_pipeline(settings)
    preflight, shutdown, staged, release = Event(), Event(), Event(), Event()
    in_acquire = Barrier(queries, action=shutdown.set)
    in_materialization = Barrier(queries, action=staged.set)
    materialize = CallAuditRepository._materialize_call_refs_after_insert
    wait = RowWaiter.wait

    def hold_payload(repository, call_id, prepared):
        if prepared.error_json is not None:
            error = json.loads(prepared.error_json)
            kind = CallType.LLM if "retryable" in error else CallType.HTTP
            if error["type"] == "InterruptedError" and kind == pause_at:
                in_materialization.wait(60)
                assert release.wait(90)
        return materialize(repository, call_id, prepared)

    drained = Event()

    def observe_shutdown(waiter, *args, **kwargs):
        assert staged.wait(60)
        delivered = waiter._event.wait

        def drain(timeout: float) -> bool:
            release.set()
            return delivered(timeout)

        try:
            with patch.object(waiter._event, "wait", drain):
                return wait(waiter, *args, **kwargs)
        finally:
            if waiter._event.is_set():
                drained.set()
            release.set()

    with closing(RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings.rate_limit))) as registry:
        limiter = registry.get_limiter("openrouter")
        assert isinstance(limiter, RateLimiter)
        acquire = limiter.acquire

        def stop_at_acquire(*args, **kwargs) -> None:
            if preflight.is_set():
                in_acquire.wait(60)
            else:
                preflight.set()
            acquire(*args, **kwargs)

        with (
            respx.mock(assert_all_mocked=True) as router,
            patch.object(limiter, "acquire", stop_at_acquire),
            patch.object(CallAuditRepository, "_materialize_call_refs_after_insert", hold_payload),
            patch.object(RowWaiter, "wait", observe_shutdown),
            pytest.raises(GracefulShutdownError) as stopped,
        ):
            sent = router.post("https://openrouter.ai/api/v1/chat/completions").mock(return_value=completion("ready"))
            Orchestrator(landscape_db, rate_limit_registry=registry).run(
                config, graph=graph, settings=settings, payload_store=payload_store, shutdown_event=shutdown
            )
    assert sent.call_count == 1  # Only preflight.
    assert drained.is_set(), "The row was released while its interrupted workers still owned audit writes"
    with landscape_db.engine.connect() as conn:
        calls = conn.execute(
            select(calls_table, node_states_table.c.completed_at)
            .join(node_states_table)
            .where(node_states_table.c.run_id == stopped.value.run_id)
        ).all()
        details = conn.execute(
            select(transform_errors_table.c.error_details_json).where(transform_errors_table.c.run_id == stopped.value.run_id)
        ).scalar_one()
    assert json.loads(details)["reason"] == "shutdown_requested"
    assert Counter(call.call_type for call in calls) == {CallType.HTTP: queries, CallType.LLM: queries}
    assert sorted(call.call_index for call in calls) == list(range(2 * queries))
    for call in calls:
        assert call.created_at <= call.completed_at
        assert call.status == CallStatus.ERROR and call.latency_ms is None and call.limiter_wait_ms is not None
        error = json.loads(call.error_json)
        assert error["type"] == "InterruptedError" and error["request_sent"] is False
        assert call.request_ref is not None and payload_store.retrieve(call.request_ref)
