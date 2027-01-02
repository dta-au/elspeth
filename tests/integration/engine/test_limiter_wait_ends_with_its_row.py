"""A plugin thread waits for the rate limiter only while the engine waits for its row.

An LLM transform waits for its turn on a thread of its own. The worker's
thread waits for the row and renews the claim meanwhile. When it stops
waiting, nobody takes the answer any more, so the plugin thread must not send.
Real workers, scheduler and transform; the provider counts what reaches it.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Event, Lock
from time import monotonic, sleep
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.config import RuntimeRateLimitConfig
from elspeth.contracts.enums import NodeStateStatus
from elspeth.contracts.payload_store import PayloadStore
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.rate_limit import RunCallDecision
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.config import RateLimitSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import calls_table, node_states_table
from elspeth.core.rate_limit import RateLimiter, RateLimitRegistry
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.follower import FollowerProcessor
from elspeth.plugins.transforms.llm.transform import LLMTransform
from tests.fixtures.generation import completion, generation_pipeline, generation_settings
from tests.fixtures.plugins import CollectSink, ListSource
from tests.integration.engine.test_follower_retry_and_reclaim import _begin_run, _Run
from tests.integration.engine.test_multi_source_chaos import _CLOCK_EPOCH, _build_two_source_pipeline

_URL = "https://openrouter.ai/api/v1/chat/completions"
_RENEWAL_INTERVAL = 61  # One second more than a worker lets pass between two renewals.
_PATIENCE = 20.0


def _llm(queries: int, pool_size: int) -> LLMTransform:
    options: dict[str, Any] = {
        "provider": "openrouter",
        "model": "openai/gpt-5",
        "api_key": "test-key",
        "required_input_fields": ["value"],
        "schema": {"mode": "observed"},
        "pool_size": pool_size,
        "prompt_template": "Score {{ row.value }}",
    }
    outputs = [{"suffix": "score", "type": "integer"}]
    if queries:
        options["queries"] = {
            f"q{i}": {"input_fields": {"value": "value"}, "output_fields": outputs, "template": f"Score q{i} {{{{ row.value }}}}"}
            for i in range(queries)
        }
    else:
        options["output_fields"] = outputs
    transform = LLMTransform(options)
    transform.input = "inbound"
    transform.on_success = "output"
    transform.on_error = "discard"
    return transform


@dataclass
class _HeldLimiter:
    """Grants the first ``free`` requests and every request after ``opened``."""

    registry: RateLimitRegistry
    free: int
    on_hold: Callable[[], None]
    opened: Event = field(default_factory=Event)
    held: Event = field(default_factory=Event)

    def __post_init__(self) -> None:
        limiter = self.registry.get_limiter("openrouter")
        assert isinstance(limiter, RateLimiter)
        self._bucket = limiter._limiter
        self._grant = self._bucket.try_acquire
        self._lock = Lock()

    def try_acquire(self, name: str, weight: int) -> bool:
        with self._lock:
            if self.free > 0 or self.opened.is_set():
                self.free -= 1
                return self._grant(name, weight=weight)
            first = not self.held.is_set()
            self.held.set()
        if first:
            self.on_hold()
        return False


@contextmanager
def _registry() -> Iterator[RateLimitRegistry]:
    with closing(RateLimitRegistry(RuntimeRateLimitConfig.from_settings(RateLimitSettings()))) as registry:
        yield registry


def _worker(run: _Run, transform: LLMTransform, name: str, registry: RateLimitRegistry) -> tuple[FollowerProcessor, PluginContext]:
    follower, ctx = replace(run, transforms=[]).follower(name)
    ctx.rate_limit_registry = registry
    transform.on_start(ctx)
    return follower, ctx


@dataclass(frozen=True)
class _Handover:
    """What two workers sent for one row whose claim passed from the first to the second."""

    first: list[str]
    second: list[str]
    run: _Run
    pending_at_handover: frozenset[str]

    def answered_calls_of_the_first(self) -> list[CallType]:
        with self.run.db.connection() as conn:
            rows = conn.execute(
                select(calls_table.c.call_type)
                .join(node_states_table, calls_table.c.state_id == node_states_table.c.state_id)
                .where(node_states_table.c.token_id == self.run.token_id, node_states_table.c.attempt == 0)
                .where(calls_table.c.status == CallStatus.SUCCESS)
            ).all()
        return [row.call_type for row in rows]


def _hand_over_during_a_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, queries: int, pool_size: int, in_flight: bool, shared: bool = False
) -> _Handover:
    """The first worker loses its claim during a limiter wait. The second takes the row and completes it."""
    ours = _llm(queries, pool_size)
    # Every source here yields these two fields, and the transform requires one of them.
    yields = SchemaConfig.from_dict({"mode": "observed", "guaranteed_fields": ["src", "value"]})
    monkeypatch.setattr(ListSource, "_output_schema_config", yields)
    run = _begin_run(tmp_path, lambda _bust, _clock: [ours])
    sent: list[str] = []
    asked, answer = Event(), Event()
    if not in_flight:
        answer.set()

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["messages"][-1]["content"].splitlines()[0])
        asked.set()
        assert answer.wait(_PATIENCE)
        return completion(json.dumps({"score": 1}))

    def renewal_is_due() -> None:
        """Runs on the waiting plugin thread, after the calls that were let through."""
        if queries and in_flight:
            assert asked.wait(_PATIENCE)
        elif pool_size > 1:
            # A query that loses the row while it still records its call ends the other one itself.
            assert ours._query_executor is not None
            deadline = monotonic() + _PATIENCE
            while ours._query_executor._active_workers > 1:
                assert monotonic() < deadline
                sleep(0.01)
        due.set()
        run.clock.advance(_RENEWAL_INTERVAL)

    renew = TokenSchedulerRepository.heartbeat_lease
    due, lost = Event(), Event()  # The claim is lost only after ``due``, whatever else renews it.

    def renew_too_late(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        if due.is_set() and not lost.is_set():
            lost.set()
            run.rotate(run.run_id)
        return renew(self, **kwargs)

    monkeypatch.setattr(TokenSchedulerRepository, "heartbeat_lease", renew_too_late)

    def ask(service: str, rate: int) -> RunCallDecision:
        assert service == "openrouter"
        return RunCallDecision(True, None) if held.try_acquire(service, weight=1) else RunCallDecision(False, 60)

    with (
        _registry() as local,
        closing(RateLimitRegistry(RuntimeRateLimitConfig.from_settings(RateLimitSettings()), counter=ask))
        if shared
        else nullcontext(local) as registry,
        _registry() as others_registry,
        respx.mock as router,
    ):
        router.post(_URL).mock(side_effect=reply)
        held = _HeldLimiter(local, free=1 if queries else 0, on_hold=renewal_is_due)
        if not shared:
            monkeypatch.setattr(held._bucket, "try_acquire", held.try_acquire)
        follower, ctx = _worker(run, ours, "worker:first", registry)
        try:
            assert follower._processor.drain_follower_ready_work(ctx) == []
            assert lost.is_set()
            assert run.work_items() == [(TokenWorkStatus.READY.value, 2, None, None)]
            with run.db.connection() as conn:
                pending = frozenset(conn.scalars(select(calls_table.c.call_id).where(calls_table.c.status == CallStatus.SENT)))
            answer.set()
            before = len(sent)

            theirs = _llm(queries, pool_size)
            config, graph = _build_two_source_pipeline(
                {"orders": ListSource([{"src": "orders", "value": 0}], name="orders_source", on_success="inbound")},
                [theirs],
                {"output": CollectSink("output"), "quarantine": CollectSink("quarantine")},
            )
            other, other_ctx = _worker(replace(run, config=config, graph=graph), theirs, "worker:second", others_registry)
            try:
                assert len(other._processor.drain_follower_ready_work(other_ctx)) == 1
            finally:
                theirs.close()
            after = len(sent)
        finally:
            answer.set()
            # The turn comes now, for a thread that still waits. Closing would end that wait,
            # so let every thread of the first worker finish before.
            held.opened.set()
            ours._batch_executor.shutdown(wait=True)
            ours.close()
    assert run.work_items() == [(TokenWorkStatus.PENDING_SINK.value, 2, "output", "success")]
    return _Handover(first=sent[:before] + sent[after:], second=sent[before:after], run=run, pending_at_handover=pending)


def test_a_worker_that_loses_the_row_while_it_waits_for_the_limiter_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handover = _hand_over_during_a_wait(tmp_path, monkeypatch, queries=0, pool_size=1, in_flight=False)

    assert handover.second == ["Score 0"]
    assert handover.first == []


_QUERIES = pytest.mark.parametrize(
    ("pool_size", "in_flight"), [(1, False), (2, False), (2, True)], ids=["sequential", "pooled", "pooled-call-in-flight"]
)


@_QUERIES
def test_shared_wait_ends_when_the_parent_loses_its_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pool_size: int, in_flight: bool
) -> None:
    handover = _hand_over_during_a_wait(tmp_path, monkeypatch, queries=2, pool_size=pool_size, in_flight=in_flight, shared=True)
    assert Counter(handover.second) == {"Score q0 0": 1, "Score q1 0": 1}
    assert len(handover.first) == 1


@_QUERIES
def test_the_queries_of_a_lost_row_that_still_wait_send_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pool_size: int, in_flight: bool
) -> None:
    handover = _hand_over_during_a_wait(tmp_path, monkeypatch, queries=2, pool_size=pool_size, in_flight=in_flight)

    assert Counter(handover.second) == {"Score q0 0": 1, "Score q1 0": 1}
    assert len(handover.first) == 1


@pytest.mark.parametrize("pool_size", [1, 2], ids=["sequential", "pooled"])
def test_a_call_that_was_answered_before_the_row_was_lost_keeps_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pool_size: int
) -> None:
    handover = _hand_over_during_a_wait(tmp_path, monkeypatch, queries=2, pool_size=pool_size, in_flight=False)

    assert Counter(handover.answered_calls_of_the_first()) == {CallType.HTTP: 1, CallType.LLM: 1}


def test_late_answer_settles_only_the_calls_open_at_handover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sender can settle its calls. Only the new holder can publish payloads and complete the row."""
    handover = _hand_over_during_a_wait(tmp_path, monkeypatch, queries=2, pool_size=2, in_flight=True)

    assert len(handover.first) == 1
    with handover.run.db.connection() as conn:
        calls = conn.execute(
            select(calls_table, node_states_table.c.attempt, node_states_table.c.status.label("node_status"))
            .join(node_states_table, calls_table.c.state_id == node_states_table.c.state_id)
            .where(node_states_table.c.token_id == handover.run.token_id)
        ).all()
    late = [call for call in calls if call.attempt == 0]
    assert {call.call_id for call in late} == handover.pending_at_handover
    assert Counter(call.call_type for call in late) == {CallType.HTTP: 1, CallType.LLM: 1}
    for call in late:
        assert call.status == CallStatus.SUCCESS and call.settled_at is not None
        assert call.response_hash and call.response_ref is None
        assert call.node_status == NodeStateStatus.OPEN
    current = [call for call in calls if call.attempt == 1]
    assert Counter(call.call_type for call in current) == {CallType.HTTP: 2, CallType.LLM: 2}
    assert all(call.node_status == NodeStateStatus.COMPLETED and call.response_ref for call in current)


@dataclass(frozen=True)
class _Outage:
    sends: int
    error: BaseException
    seconds_to_the_end: float


def _run_into_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: LandscapeDB, payload_store: PayloadStore, *, lasting: bool, granted_at_close: bool
) -> _Outage:
    """The audit store stops answering when the claim is renewed during the first row's limiter wait."""
    settings = generation_settings(tmp_path)
    clock = MockClock(start=_CLOCK_EPOCH)
    silent = Event()
    failed_at: list[float] = []
    ended_at: list[float] = []

    @event.listens_for(db.engine, "before_cursor_execute")
    def no_answer(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> None:
        if silent.is_set():
            raise OperationalError(statement, parameters, sqlite3.OperationalError("disk I/O error"))

    renew = TokenSchedulerRepository.heartbeat_lease

    def renew_without_an_answer(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        if not held.held.is_set() or failed_at:
            return renew(self, **kwargs)
        silent.set()
        try:
            return renew(self, **kwargs)
        finally:
            failed_at.append(monotonic())
            if not lasting:
                silent.clear()

    close = LLMTransform.close

    def close_when_the_turn_comes(self: LLMTransform) -> None:
        if granted_at_close:
            held.opened.set()
        close(self)

    monkeypatch.setattr(TokenSchedulerRepository, "heartbeat_lease", renew_without_an_answer)
    monkeypatch.setattr(LLMTransform, "close", close_when_the_turn_comes)
    with _registry() as registry, respx.mock as router, ThreadPoolExecutor(1) as thread:
        sent = router.post(_URL).mock(return_value=completion(json.dumps({"score": 1})))
        held = _HeldLimiter(registry, free=1, on_hold=lambda: clock.advance(_RENEWAL_INTERVAL))  # The preflight is let through.
        monkeypatch.setattr(held._bucket, "try_acquire", held.try_acquire)
        graph, config = generation_pipeline(settings)

        def run() -> None:
            try:
                Orchestrator(db, clock=clock, rate_limit_registry=registry).run(
                    config, graph=graph, settings=settings, payload_store=payload_store
                )
            finally:
                ended_at.append(monotonic())

        ended = thread.submit(run)
        try:
            error = ended.exception(timeout=_PATIENCE)
        finally:
            silent.clear()
            held.opened.set()
    assert error is not None
    assert failed_at
    return _Outage(sends=sent.call_count - 1, error=error, seconds_to_the_end=ended_at[0] - failed_at[0])


@pytest.mark.parametrize("lasting", [False, True], ids=["one-statement", "until-the-end"])
def test_a_row_that_waits_for_the_limiter_when_the_audit_store_stops_answering_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, landscape_db: LandscapeDB, payload_store: PayloadStore, lasting: bool
) -> None:
    outage = _run_into_an_outage(tmp_path, monkeypatch, landscape_db, payload_store, lasting=lasting, granted_at_close=True)

    assert outage.sends == 0, repr(outage.error)


def test_a_run_ends_although_the_limiter_never_grants_the_waiting_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, landscape_db: LandscapeDB, payload_store: PayloadStore
) -> None:
    outage = _run_into_an_outage(tmp_path, monkeypatch, landscape_db, payload_store, lasting=False, granted_at_close=False)

    print(f"from the failed renewal to the end of the run: {outage.seconds_to_the_end:.3f} s, {type(outage.error).__name__}")
    assert outage.sends == 0


class AwsRenewalCases:
    @pytest.mark.parametrize("worker", [False, True], ids=["guardrail", "textract"])
    @pytest.mark.parametrize("lose", [False, True], ids=["renew", "lose"])
    def test_retry_wait_renews_on_the_owner_thread(self, call_url, monkeypatch, worker, lose):
        from threading import get_ident

        from elspeth.contracts import TokenInfo, TransformResult
        from elspeth.contracts.errors import LimiterWaitInterrupted, SchedulerLeaseLostError
        from elspeth.contracts.limiter_wait import bind_limiter_waits, exclude_limiter_waits, renew_claim_during_limiter_waits
        from elspeth.core.landscape.database_clock import read_landscape_decision_time
        from elspeth.core.landscape.schema import token_work_items_table
        from elspeth.engine.batch_adapter import SharedBatchAdapter
        from tests.fixtures.factories import make_token_info
        from tests.fixtures.landscape import leader_coordination_token, member_token_for
        from tests.integration.plugins.transforms.aws.test_aws_dispatch import _prepare
        from tests.unit.core.landscape.test_call_recording import _setup
        from tests.unit.plugins.transforms.aws.test_guardrails_client import response
        from tests.unit.plugins.transforms.aws.test_sdk_attempts import aws_endpoint, build_sdk

        held, release, stop = Event(), Event(), Event()
        owner = get_ident()
        trace = []
        adapter = SharedBatchAdapter()
        token: TokenInfo = make_token_info(token_id="tok-1", row_id="row-1")
        waiter = adapter.register(token.token_id, "state-1")

        def grant(name, weight):
            if trace:
                held.set()
                return release.is_set()
            return True

        def renew():
            if not held.is_set() or release.is_set():
                return
            assert owner == get_ident()
            assert waits.holds_claim()
            (opened,) = factory.query.get_calls("state-1")
            assert opened.status is CallStatus.SENT
            if lose:
                expiry = factory.scheduler.heartbeat_lease(
                    member_token=member, work_item_id=item, lease_owner=member.worker_id, lease_seconds=1
                )
                deadline = monotonic() + _PATIENCE
                with db.read_only_connection() as conn:
                    while read_landscape_decision_time(conn) <= expiry:
                        assert monotonic() < deadline
                        sleep(0.01)
                assert factory.scheduler.recover_expired_leases(coordination_token=leader, stall_budget_seconds=0) == 1
            factory.scheduler.heartbeat_lease(member_token=member, work_item_id=item, lease_owner=member.worker_id, lease_seconds=600)
            with db.read_only_connection() as conn:
                assert conn.scalar(select(token_work_items_table.c.lease_expires_at)) > initial
            release.set()

        def deliver():
            send()
            adapter.emit(token, TransformResult.success(token.row_data, success_reason={"action": "done"}), "state-1")

        answer = {"JobId": "job-1"} if worker else response()
        answer.pop("ResponseMetadata", None)
        with (
            LandscapeDB.from_url(call_url) as db,
            aws_endpoint(["InternalServerError", answer], trace),
            closing(build_sdk("submit" if worker else "prompt")) as sdk,
            closing(RateLimiter("aws", requests_per_minute=2, limiter_wait_seconds=15)) as limiter,
            renew_claim_during_limiter_waits(renew),
            exclude_limiter_waits() as waits,
            ThreadPoolExecutor(1) as pool,
        ):
            monkeypatch.setattr(limiter._limiter, "try_acquire", grant)
            method = sdk.start_document_analysis if worker else sdk.apply_guardrail
            if lose:
                _setup(db=db)
            factory, send = _prepare(db, "start_document_analysis" if worker else "apply_guardrail", method, existing=lose, limiter=limiter)
            leader = leader_coordination_token(factory, "run-1")
            with db.read_only_connection() as conn:
                columns = token_work_items_table.c
                item, initial, holder = conn.execute(select(columns.work_item_id, columns.lease_expires_at, columns.lease_owner)).one()
            member = member_token_for(db.engine, run_id="run-1", worker_id=holder)
            assert (member.worker_id != leader.worker_id) is lose
            if worker:
                future = pool.submit(bind_limiter_waits(deliver, cancellations=(stop,)))
                try:
                    assert held.wait(10)
                    if lose:
                        with pytest.raises(SchedulerLeaseLostError):
                            waiter.wait(timeout=5, waits=waits)
                        stop.set()
                        with pytest.raises(LimiterWaitInterrupted):
                            future.result(timeout=10)
                    else:
                        assert waiter.wait(timeout=5, waits=waits).status == "success"
                        future.result(timeout=10)
                finally:
                    stop.set()
                    release.set()
            elif lose:
                with pytest.raises(SchedulerLeaseLostError):
                    send()
            else:
                send()
            (call,) = factory.query.get_calls("state-1")
            assert call.status is (CallStatus.ERROR if lose else CallStatus.SUCCESS)
            assert trace == ["arrival"] * (1 if lose else 2)
            assert held.is_set() and (lose or release.is_set())


@pytest.fixture
def call_url(tmp_path):
    return f"sqlite:///{tmp_path / 'audit.db'}"


class TestAwsRenewal(AwsRenewalCases):
    pass
