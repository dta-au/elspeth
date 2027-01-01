"""Admission binds nominal HTTP authority to its sink and execution mode."""

import json
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import cast

import httpx
import pytest
import respx
from sqlalchemy import select, update

from elspeth.contracts import limiter_wait
from elspeth.contracts.call_data import HTTPCallError
from elspeth.contracts.enums import CallEffect, CallStatus, CallType, RunMode
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError, LimiterWaitExceeded, LimiterWaitInterrupted
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.contracts.limiter_wait import bind_limiter_waits, limiter_cancellations, measuring_limiter_wait
from elspeth.contracts.sink_effect_http import (
    HTTPSinkEffectCapability,
    SinkEffectHTTPBindContext,
    SinkEffectHTTPEnvironment,
    SinkEffectHTTPPost,
    SinkEffectHTTPPostFactory,
    SinkEffectHTTPPostRequest,
    SinkEffectHTTPPostResponse,
)
from elspeth.contracts.sink_effect_timing import record_member_call_timing
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_COMMIT_RESULT_SCHEMA,
    SINK_EFFECT_RECONCILE_RESULT_SCHEMA_V1,
    MemberSinkEffectCapability,
    ResolvedSinkEffectMode,
    RestrictedSinkEffectContext,
    SinkEffectCommitResult,
    SinkEffectExecutionPurpose,
    SinkEffectInputKind,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileResult,
    SinkEffectRuntimeBinding,
)
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution import sink_effect_lifecycle
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import calls_table, sink_effects_table
from elspeth.core.security.web import SSRFSafeRequest
from elspeth.engine.executors import sink_effects as sink_effects_module
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.engine.orchestrator.preflight import (
    SinkEffectCapabilityError,
    require_sink_effect_admission,
    validate_pipeline_sink_effect_capabilities,
)
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, ResponseParse
from tests.fixtures.landscape import expire_sink_effect_lease, leader_token_for, make_factory, make_landscape_db
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_members
from tests.unit.engine.test_sink_effect_executor import _CumulativeObservableSink, _CumulativeTarget, _execution_request
from tests.unit.engine.test_sink_effect_post_return_failure import refusing_attempt_record
from tests.unit.engine.test_sink_effect_preflight import EffectCapableSink


class _HTTPTestSink(EffectCapableSink, HTTPSinkEffectCapability):
    pass


class _Factory(SinkEffectHTTPPostFactory):
    def __init__(self, fingerprint):
        self.fingerprint = fingerprint

    @property
    def safe_config_fingerprint(self):
        return self.fingerprint

    def bind(self, context):
        raise AssertionError("preflight cannot bind transport")


def _binding(sink, factory):
    return SinkEffectRuntimeBinding(
        sink_name="output",
        sink=sink,
        sink_type=type(sink),
        config_fingerprint=stable_hash(sink.config),
        purpose=SinkEffectExecutionPurpose.FRESH,
        effect_mode=ResolvedSinkEffectMode("write"),
        http_post_factory=factory,
    )


def test_http_sink_requires_factory_before_lifecycle():
    sink = _HTTPTestSink()
    with pytest.raises(SinkEffectCapabilityError, match=r"HTTP.*factory"):
        validate_pipeline_sink_effect_capabilities(
            {"output": sink},
            configured_modes={"output": "write"},
            required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
        )
    assert sink.on_start_calls == sink.write_calls == 0


def test_admission_refuses_factory_swap_and_safe_config_mutation():
    sink = _HTTPTestSink()
    factory = _Factory(stable_hash(sink.config))
    binding = _binding(sink, factory)
    bindings = {"output": binding}
    admission = validate_pipeline_sink_effect_capabilities(
        {"output": sink},
        configured_modes={"output": "write"},
        required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
        runtime_bindings=bindings,
    )
    assert (
        require_sink_effect_admission(
            {"output": sink},
            configured_modes={"output": "write"},
            required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            admission=admission,
            runtime_bindings=bindings,
        )
        is admission
    )
    with pytest.raises(SinkEffectCapabilityError):
        require_sink_effect_admission(
            {"output": sink},
            configured_modes={"output": "write"},
            required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            admission=admission,
            runtime_bindings={"output": replace(binding, http_post_factory=_Factory(stable_hash(sink.config)))},
        )
    sink.config["mode"] = "changed"
    with pytest.raises(SinkEffectCapabilityError):
        require_sink_effect_admission(
            {"output": sink},
            configured_modes={"output": "write"},
            required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            admission=admission,
            runtime_bindings=bindings,
        )


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_nonlive_requires_absent_transport_and_mode_bound_admission(mode):
    sink = _HTTPTestSink()
    binding = _binding(sink, None)
    bindings = {"output": binding}
    admission = validate_pipeline_sink_effect_capabilities(
        {"output": sink},
        configured_modes={"output": "write"},
        required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
        runtime_bindings=bindings,
        run_mode=mode,
    )
    with pytest.raises(SinkEffectCapabilityError):
        require_sink_effect_admission(
            {"output": sink},
            configured_modes={"output": "write"},
            required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            admission=admission,
            runtime_bindings=bindings,
            run_mode=RunMode.LIVE,
        )
    with pytest.raises(SinkEffectCapabilityError, match="nonlive"):
        validate_pipeline_sink_effect_capabilities(
            {"output": sink},
            configured_modes={"output": "write"},
            required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            runtime_bindings={"output": replace(binding, http_post_factory=_Factory(stable_hash(sink.config)))},
            run_mode=mode,
        )


class _GuardedPost(SinkEffectHTTPPost):
    """Controlled endpoint; the callback must authorize every observable send."""

    def __init__(self, context: SinkEffectHTTPBindContext, before_dispatch: Callable[[], None]) -> None:
        self.context = context
        self.before_dispatch = before_dispatch
        self.sends = 0

    def post_json(self, request: SinkEffectHTTPPostRequest) -> SinkEffectHTTPPostResponse:
        assert isinstance(request, SinkEffectHTTPPostRequest)
        self.context.before_send()
        self.before_dispatch()
        self.context.before_send()
        self.sends += 1
        return SinkEffectHTTPPostResponse(
            status_code=200,
            content_type="application/json",
            body=b"{}",
            parsed=request.parse_response(b"{}"),
            call_id="controlled-call",
            request_ref="a" * 64,
            response_ref="b" * 64,
        )


class _AttemptFactory(SinkEffectHTTPPostFactory):
    def __init__(self, recorder: RecorderFactory, before_dispatch: Callable[[], None] = lambda: None) -> None:
        self.recorder = recorder
        self.before_dispatch = before_dispatch
        self.posts: list[_GuardedPost] = []

    @property
    def safe_config_fingerprint(self) -> str:
        return "a" * 64

    def bind(self, context: SinkEffectHTTPBindContext) -> SinkEffectHTTPPost:
        attempts = self.recorder.execution.sink_effects.get_attempts_for_run(context.run_id)
        # Authority is composed only after a durable member intent exists.
        assert attempts[-1].member_ordinal is not None
        assert attempts[-1].state.value == "intent"
        assert context.recorder is self.recorder.execution
        post = _GuardedPost(context, self.before_dispatch)
        self.posts.append(post)
        return post


class _HTTPMemberSink(_CumulativeObservableSink, MemberSinkEffectCapability, HTTPSinkEffectCapability):
    effect_call_type = CallType.HTTP

    def __init__(self, fail_action: str | None = None) -> None:
        super().__init__(_CumulativeTarget())
        self.fail_action = fail_action
        self.posts: list[SinkEffectHTTPPost] = []
        self.revoked_during_next_callback = 0

    def prepare_effect(self, request: SinkEffectPrepareRequest, ctx: RestrictedSinkEffectContext) -> SinkEffectPlan:
        assert ctx.http_post is None
        return super().prepare_effect(request, ctx)

    def _send(self, ctx: RestrictedSinkEffectContext, action: str) -> None:
        assert ctx.http_post is not None
        if self.posts:
            # The same effect lease remains valid while a new member callback
            # runs; the earlier callback's authority must nevertheless be dead.
            with pytest.raises(FrameworkBugError, match="authority was revoked"):
                self.posts[-1].post_json(SinkEffectHTTPPostRequest({"retained": True}, parse_response=bytes))
            self.revoked_during_next_callback += 1
        self.posts.append(ctx.http_post)
        ctx.http_post.post_json(SinkEffectHTTPPostRequest({"action": action}, parse_response=bytes))
        if self.fail_action == action:
            raise RuntimeError("controlled callback failure")

    def reconcile_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectReconcileResult:
        self._send(ctx, "status")
        return SinkEffectReconcileResult.not_applied(evidence={"status": "not_applied"})

    def commit_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectCommitResult:
        self._send(ctx, "commit")
        assert plan.expected_descriptor is not None
        return SinkEffectCommitResult(
            descriptor=plan.expected_descriptor, evidence={}, accepted_ordinals=(member.ordinal,), diverted_ordinals=()
        )


def test_each_durable_member_attempt_gets_fresh_transport_and_revokes_previous_authority():
    db = make_landscape_db()
    try:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 2)
        http_factory = _AttemptFactory(recorder)
        sink = _HTTPMemberSink()
        result = SinkEffectCoordinator(
            factory=recorder,
            worker_id="worker-a",
            coordination_token=leader_token_for(db, run_id),
            http_post_factory=http_factory,
            http_environment=SinkEffectHTTPEnvironment(lambda event: None),
        ).execute(_execution_request(run_id, sink_id, members), sink)

        assert result.effect.state.value == "finalized"
        assert sink.prepare_calls == 1
        assert len(http_factory.posts) == len({id(post) for post in http_factory.posts}) == 4
        assert [post.sends for post in http_factory.posts] == [1, 1, 1, 1]
        assert sink.revoked_during_next_callback == 3
        attempts = recorder.execution.sink_effects.get_attempts_for_run(run_id)
        assert [(attempt.action.value, attempt.member_ordinal, attempt.state.value) for attempt in attempts] == [
            ("inspect", None, "returned"),
            ("reconcile", 0, "returned"),
            ("commit", 0, "returned"),
            ("reconcile", 1, "returned"),
            ("commit", 1, "returned"),
        ]
        for post in http_factory.posts:
            with pytest.raises(FrameworkBugError, match="authority was revoked"):
                post.post_json(SinkEffectHTTPPostRequest({"retained": True}, parse_response=bytes))
        assert [post.sends for post in http_factory.posts] == [1, 1, 1, 1]
    finally:
        db.close()


@pytest.mark.parametrize("bound_http", [True, False])
def test_each_member_gets_revocable_authority_and_scoped_lease_cancellation(bound_http: bool) -> None:
    outer = threading.Event()
    guards: list[Callable[[], None]] = []
    initial = limiter_cancellations()

    class MemberProbe(_HTTPMemberSink):
        def inspect_effect(self, request, ctx):
            with db.read_only_connection() as conn:
                assert conn.execute(select(calls_table)).first() is None
            return super().inspect_effect(request, ctx)

        def _send(self, ctx: RestrictedSinkEffectContext, action: str) -> None:
            assert ctx.before_send is not None
            if guards:
                with pytest.raises(FrameworkBugError, match="authority was revoked"):
                    guards[-1]()
            guards.append(ctx.before_send)
            *enclosing, heartbeat = limiter_cancellations()
            assert enclosing == [*initial, outer]
            assert not heartbeat.is_set()
            query = select(calls_table).where(calls_table.c.status == "sent")
            with db.read_only_connection() as conn:
                assert conn.execute(query).first() is None
            ctx.before_send()
            ctx.before_send()
            with db.read_only_connection() as conn:
                row = conn.execute(query).one_or_none()
            if bound_http:
                assert row is None
                super()._send(ctx, action)
            else:
                assert row is not None
                assert row.effect_class == ("changes" if action == "commit" else "reads")
                assert row.settled_at is None
                assert ctx.http_post is None

    with closing(make_landscape_db()) as db:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        coordinator = SinkEffectCoordinator(
            factory=recorder,
            worker_id="worker-a",
            coordination_token=leader_token_for(db, run_id),
            http_post_factory=_AttemptFactory(recorder) if bound_http else None,
            http_environment=SinkEffectHTTPEnvironment(lambda event: None) if bound_http else None,
        )
        execute = bind_limiter_waits(coordinator.execute, cancellations=(outer,))
        execute(_execution_request(run_id, sink_id, members), MemberProbe())
        assert len(guards) == 2
        with pytest.raises(FrameworkBugError, match="authority was revoked"):
            guards[-1]()
        assert limiter_cancellations() == initial


@pytest.mark.parametrize("refuse_on,action", [(1, "reconcile"), (2, "commit")])
def test_member_limiter_refusal_records_no_send_and_recovers(monkeypatch: pytest.MonkeyPatch, refuse_on: int, action: str) -> None:
    refusal = LimiterWaitExceeded("power_automate", 1.75)
    acquisitions = 0
    now = 0.0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(sink_effects_module, "time", clock)
    monkeypatch.setattr(limiter_wait, "time", clock)

    def acquire() -> None:
        nonlocal acquisitions, now
        with measuring_limiter_wait():
            acquisitions += 1
            if acquisitions == refuse_on:
                now += refusal.wait_budget_seconds
                record_member_call_timing(latency_ms=None, limiter_wait_ms=1750.0)
                raise refusal
            now += 1.25
        now += 0.5
        record_member_call_timing(latency_ms=125.0, limiter_wait_ms=1250.0, status_code=200)

    with closing(make_landscape_db()) as db:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        factory = _AttemptFactory(recorder, before_dispatch=acquire)
        coordinator = SinkEffectCoordinator(
            factory=recorder,
            worker_id="worker-a",
            coordination_token=leader_token_for(db, run_id),
            http_post_factory=factory,
            http_environment=SinkEffectHTTPEnvironment(lambda event: None),
        )
        request = _execution_request(run_id, sink_id, members)
        sink = _HTTPMemberSink()
        with pytest.raises(LimiterWaitExceeded) as caught:
            coordinator.execute(request, sink)
        assert caught.value is refusal
        attempt = recorder.execution.sink_effects.get_attempts_for_run(run_id)[-1]
        assert (attempt.action.value, attempt.state.value, attempt.latency_ms) == (action, "error", None)
        assert attempt.evidence_json is not None
        assert json.loads(attempt.evidence_json) == refusal.to_audit_dict()
        assert attempt.evidence_hash == stable_hash(refusal.to_audit_dict())
        with pytest.raises(AuditIntegrityError):
            replace(attempt, latency_ms=0.0)
        with pytest.raises(AuditIntegrityError):
            replace(attempt, evidence_json='{"classification":"response_lost"}')
        with pytest.raises(AuditIntegrityError):
            replace(attempt, evidence_json='{"type":')
        with pytest.raises(AuditIntegrityError):
            replace(attempt, evidence_hash="a" * 64)
        (operation,) = recorder.execution.get_operations_for_run(run_id)
        calls = recorder.execution.get_operation_calls(operation.operation_id)
        assert calls[0].limiter_wait_ms is None
        if refuse_on == 2:
            assert calls[1].status is CallStatus.SUCCESS
            assert (calls[1].latency_ms, calls[1].limiter_wait_ms) == (125.0, 1250.0)
        call = calls[-1]
        assert call.status is CallStatus.ERROR and call.error_json == attempt.evidence_json
        assert (call.latency_ms, call.limiter_wait_ms) == (None, 1750.0)
        assert call.response_hash is None and call.response_ref is None
        assert factory.posts[-1].sends == 0
        with pytest.raises(FrameworkBugError, match="authority was revoked"):
            factory.posts[-1].post_json(SinkEffectHTTPPostRequest({}, parse_response=bytes))
        assert coordinator.execute(request, sink).effect.state.value == "finalized"
        assert sum(post.sends for post in factory.posts) == 2
        attempts = recorder.execution.sink_effects.get_attempts_for_run(run_id)
        assert [item for item in attempts if item.state.value != "returned"] == [attempt]
        assert all(item.latency_ms == 500.0 for item in attempts if item.state.value == "returned" and item.member_ordinal == 0)


@pytest.mark.parametrize("admission", [True, False])
def test_member_only_records_known_no_send_for_admission_interrupt(admission: bool) -> None:
    def interrupt() -> None:
        if admission:
            with measuring_limiter_wait():
                record_member_call_timing(latency_ms=None, limiter_wait_ms=0.0)
                raise LimiterWaitInterrupted()

    class InterruptedSink(_HTTPMemberSink):
        def _send(self, ctx: RestrictedSinkEffectContext, action: str) -> None:
            super()._send(ctx, action)
            record_member_call_timing(latency_ms=50.0, limiter_wait_ms=0.0)
            raise InterruptedError("connection interrupted after dispatch")

    with closing(make_landscape_db()) as db:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        factory = _AttemptFactory(recorder, before_dispatch=interrupt)
        coordinator = SinkEffectCoordinator(
            factory=recorder,
            worker_id="worker-a",
            coordination_token=leader_token_for(db, run_id),
            http_post_factory=factory,
            http_environment=SinkEffectHTTPEnvironment(lambda event: None),
        )
        with pytest.raises(InterruptedError):
            coordinator.execute(_execution_request(run_id, sink_id, members), InterruptedSink())
        attempt = recorder.execution.sink_effects.get_attempts_for_run(run_id)[-1]
        (operation,) = recorder.execution.get_operations_for_run(run_id)
        call = recorder.execution.get_operation_calls(operation.operation_id)[-1]
        assert call.status is CallStatus.ERROR
        assert call.error_json is not None and attempt.evidence_json == call.error_json
        if admission:
            assert attempt.state.value == "error" and attempt.latency_ms is None
            assert call.limiter_wait_ms is not None and call.latency_ms is None
            assert json.loads(call.error_json) == HTTPCallError.interrupted_before_send().to_dict()
        else:
            assert factory.posts[-1].sends == 1
            assert call.latency_ms == 50.0
            assert attempt.state.value == "response_lost"
            assert json.loads(call.error_json) == {"classification": "response_lost"}


def test_recovered_member_intent_keeps_downtime_out_of_provider_latency(monkeypatch: pytest.MonkeyPatch) -> None:
    def abandon_commit(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
            raise SinkEffectInjectedFault(seam)

    with closing(make_landscape_db()) as db:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        request = _execution_request(run_id, sink_id, members)
        factory = _AttemptFactory(recorder)
        first = SinkEffectCoordinator(
            factory=recorder,
            worker_id="worker-a",
            coordination_token=leader_token_for(db, run_id),
            http_post_factory=factory,
            http_environment=SinkEffectHTTPEnvironment(lambda event: None),
            fault_hook=abandon_commit,
        )
        with pytest.raises(SinkEffectInjectedFault):
            first.execute(request, _HTTPMemberSink())
        abandoned = recorder.execution.sink_effects.get_attempts_for_run(run_id)[-1]
        assert (abandoned.action.value, abandoned.state.value, abandoned.member_ordinal) == ("commit", "intent", 0)
        # Advance the audit timestamp independently of the database's lease clock.
        now = sink_effect_lifecycle.now
        downtime = timedelta(hours=4)
        monkeypatch.setattr(sink_effect_lifecycle, "now", lambda: now() + downtime)
        expire_sink_effect_lease(db.engine, abandoned.effect_id)
        resumed = SinkEffectCoordinator(
            factory=recorder,
            worker_id="worker-b",
            coordination_token=leader_token_for(db, run_id),
            http_post_factory=factory,
            http_environment=SinkEffectHTTPEnvironment(lambda event: None),
        )
        assert resumed.execute(request, _HTTPMemberSink()).effect.state.value == "finalized"
        history = recorder.execution.sink_effects.get_attempts_for_run(run_id)
        recovered = next(item for item in history if item.attempt_id == abandoned.attempt_id)
        assert recovered.state.value == "response_lost"
        assert recovered.latency_ms is not None and recovered.latency_ms >= downtime.total_seconds() * 1000
        (operation,) = recorder.execution.get_operations_for_run(run_id)
        calls = recorder.execution.get_operation_calls(operation.operation_id)
        (lost,) = [call for call in calls if call.status is CallStatus.ERROR]
        assert lost.request_hash == abandoned.request_hash and lost.error_json == recovered.evidence_json
        assert (lost.latency_ms, lost.limiter_wait_ms) == (None, None)


@pytest.mark.parametrize("action", ["status", "commit"])
def test_callback_failure_revokes_capability_and_marks_durable_attempt_response_lost(action):
    db = make_landscape_db()
    try:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        http_factory = _AttemptFactory(recorder)
        with pytest.raises(RuntimeError, match="controlled callback failure"):
            SinkEffectCoordinator(
                factory=recorder,
                worker_id="worker-a",
                coordination_token=leader_token_for(db, run_id),
                http_post_factory=http_factory,
                http_environment=SinkEffectHTTPEnvironment(lambda event: None),
            ).execute(_execution_request(run_id, sink_id, members), _HTTPMemberSink(action))
        assert recorder.execution.sink_effects.get_attempts_for_run(run_id)[-1].state.value == "response_lost"
        post = http_factory.posts[-1]
        assert post.sends == 1
        with pytest.raises(FrameworkBugError, match="authority was revoked"):
            post.post_json(SinkEffectHTTPPostRequest({"retained": True}, parse_response=bytes))
        assert post.sends == 1
    finally:
        db.close()


@pytest.mark.parametrize(("action", "result_type"), [("reconcile", SinkEffectReconcileResult), ("commit", SinkEffectCommitResult)])
def test_member_result_construction_failure_marks_attempt_response_lost(monkeypatch: pytest.MonkeyPatch, action, result_type):
    encode_returned_result = sink_effects_module.encode_sink_effect_returned_result

    def record_timed_call() -> None:
        record_member_call_timing(latency_ms=8.0, limiter_wait_ms=1234.0, status_code=200)

    def fail_after_return(result):
        if type(result) is result_type:
            raise RuntimeError("injected member result construction failure")
        return encode_returned_result(result)

    db = make_landscape_db()
    try:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        http_factory = _AttemptFactory(recorder, before_dispatch=record_timed_call)
        monkeypatch.setattr(sink_effects_module, "encode_sink_effect_returned_result", fail_after_return, raising=True)

        with pytest.raises(RuntimeError, match="injected member result construction failure"):
            SinkEffectCoordinator(
                factory=recorder,
                worker_id="worker-a",
                coordination_token=leader_token_for(db, run_id),
                http_post_factory=http_factory,
                http_environment=SinkEffectHTTPEnvironment(lambda event: None),
            ).execute(_execution_request(run_id, sink_id, members), _HTTPMemberSink())

        matching = [
            attempt.state.value
            for attempt in recorder.execution.sink_effects.get_attempts_for_run(run_id)
            if attempt.action.value == action
        ]
        assert matching == ["response_lost"]
        assert len(http_factory.posts) == (1 if action == "reconcile" else 2)
        assert http_factory.posts[-1].sends == 1
        (operation,) = recorder.execution.get_operations_for_run(run_id)
        call = recorder.execution.get_operation_calls(operation.operation_id)[-1]
        assert (call.latency_ms, call.limiter_wait_ms) == (8.0, 1234.0)
    finally:
        db.close()


@pytest.mark.parametrize(
    ("action", "schema"),
    [
        pytest.param("reconcile", SINK_EFFECT_RECONCILE_RESULT_SCHEMA_V1, id="member-reconcile"),
        pytest.param("commit", SINK_EFFECT_COMMIT_RESULT_SCHEMA, id="member-commit"),
    ],
)
def test_a_refused_member_attempt_record_marks_the_attempt_response_lost(monkeypatch: pytest.MonkeyPatch, action, schema):
    """The member attempt record's own construction refuses, after the provider returned."""

    def record_timed_call() -> None:
        record_member_call_timing(latency_ms=12.0, limiter_wait_ms=4000.0, status_code=200)

    db = make_landscape_db()
    try:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        http_factory = _AttemptFactory(recorder, before_dispatch=record_timed_call)
        monkeypatch.setattr(
            sink_effects_module, "SinkEffectAttemptResult", refusing_attempt_record(member_scoped=True, schema=schema), raising=True
        )

        with pytest.raises(ValueError, match="injected attempt record refusal"):
            SinkEffectCoordinator(
                factory=recorder,
                worker_id="worker-a",
                coordination_token=leader_token_for(db, run_id),
                http_post_factory=http_factory,
                http_environment=SinkEffectHTTPEnvironment(lambda event: None),
            ).execute(_execution_request(run_id, sink_id, members), _HTTPMemberSink())

        refused = [attempt for attempt in recorder.execution.sink_effects.get_attempts_for_run(run_id) if attempt.action.value == action]
        assert [(attempt.member_ordinal, attempt.state.value) for attempt in refused] == [(0, "response_lost")]
        assert refused[0].evidence_json == '{"cause":"result_refused","classification":"response_lost","refusal_type":"ValueError"}'
        assert http_factory.posts[-1].sends == 1
        (operation,) = recorder.execution.get_operations_for_run(run_id)
        call = recorder.execution.get_operation_calls(operation.operation_id)[-1]
        assert (call.latency_ms, call.limiter_wait_ms) == (12.0, 4000.0)
    finally:
        db.close()


@pytest.mark.parametrize("diverted", [True, False], ids=["record-refused", "contradictory-acceptance"])
def test_member_record_failure_retains_only_a_valid_diversion_refusal(monkeypatch: pytest.MonkeyPatch, diverted: bool) -> None:
    refusal = LimiterWaitExceeded("dataverse_sink", 0.5)

    class RefusalSink(_HTTPMemberSink):
        def commit_member_effect(
            self,
            plan: SinkEffectPlan,
            member: SinkEffectMember,
            effect_input: SinkEffectPipelineMembersInput,
            ctx: RestrictedSinkEffectContext,
        ) -> SinkEffectCommitResult:
            assert plan.expected_descriptor is not None
            record_member_call_timing(latency_ms=None, limiter_wait_ms=500.0)
            return SinkEffectCommitResult(
                descriptor=plan.expected_descriptor,
                evidence={"limiter_refusal": refusal.to_audit_dict()},
                accepted_ordinals=() if diverted else (member.ordinal,),
                diverted_ordinals=(member.ordinal,) if diverted else (),
            )

    with closing(make_landscape_db()) as db:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        factory = _AttemptFactory(recorder)
        monkeypatch.setattr(
            sink_effects_module,
            "SinkEffectAttemptResult",
            refusing_attempt_record(member_scoped=True, schema=SINK_EFFECT_COMMIT_RESULT_SCHEMA),
        )
        coordinator = SinkEffectCoordinator(
            factory=recorder,
            worker_id="worker-a",
            coordination_token=leader_token_for(db, run_id),
            http_post_factory=factory,
            http_environment=SinkEffectHTTPEnvironment(lambda event: None),
        )
        with pytest.raises(ValueError, match="injected attempt record refusal" if diverted else "requires a diverted ordinal"):
            coordinator.execute(_execution_request(run_id, sink_id, members), RefusalSink())
        attempt = recorder.execution.sink_effects.get_attempts_for_run(run_id)[-1]
        assert attempt.action.value == "commit"
        assert attempt.state.value == ("error" if diverted else "response_lost")
        (operation,) = recorder.execution.get_operations_for_run(run_id)
        call = recorder.execution.get_operation_calls(operation.operation_id)[-1]
        assert (call.status, call.latency_ms, call.limiter_wait_ms) == (CallStatus.ERROR, None, 500.0)
        assert call.response_hash is None and call.response_ref is None
        assert call.error_json is not None and call.error_json == attempt.evidence_json
        assert json.loads(call.error_json) == (refusal.to_audit_dict() if diverted else {"classification": "response_lost"})


@pytest.mark.parametrize("interrupt", ["shutdown", "lease_takeover", "coordination_latch"])
def test_changed_authority_after_binding_suppresses_wire_and_preserves_uncertain_attempt(interrupt):
    db = make_landscape_db()
    try:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        shutdown = threading.Event()
        latch_lost = False

        def before_dispatch():
            nonlocal latch_lost
            if interrupt == "shutdown":
                shutdown.set()
            elif interrupt == "coordination_latch":
                latch_lost = True
            else:
                (effect,) = recorder.execution.sink_effects.get_effects_for_run(run_id)
                with db.engine.begin() as connection:
                    connection.execute(
                        update(sink_effects_table)
                        .where(sink_effects_table.c.effect_id == effect.effect_id)
                        .values(
                            generation=effect.generation + 1,
                            lease_owner="replacement-worker",
                        )
                    )

        def check_latch():
            if latch_lost:
                raise FrameworkBugError("controlled coordination loss")

        http_factory = _AttemptFactory(recorder, before_dispatch)
        expected_error = (
            InterruptedError
            if interrupt == "shutdown"
            else FrameworkBugError
            if interrupt == "coordination_latch"
            else LandscapeRecordError
        )
        expected_message = (
            "shutdown requested"
            if interrupt == "shutdown"
            else "controlled coordination loss"
            if interrupt == "coordination_latch"
            else "stale generation"
        )
        with pytest.raises(expected_error, match=expected_message):
            SinkEffectCoordinator(
                factory=recorder,
                worker_id="worker-a",
                coordination_token=leader_token_for(db, run_id),
                lease_ttl=timedelta(minutes=5),
                shutdown_event=shutdown,
                check_coordination_latch=check_latch,
                http_post_factory=http_factory,
                http_environment=SinkEffectHTTPEnvironment(lambda event: None),
            ).execute(_execution_request(run_id, sink_id, members), _HTTPMemberSink())
        assert len(http_factory.posts) == 1
        assert http_factory.posts[0].sends == 0
        # A deposed effect owner also loses classification authority. Its
        # intent stays unsettled for the next generation's recovery instead
        # of the stale callback writing an authoritative terminal result.
        expected_state = "intent" if interrupt == "lease_takeover" else "response_lost"
        assert recorder.execution.sink_effects.get_attempts_for_run(run_id)[-1].state.value == expected_state
    finally:
        db.close()


class _AuditedPost(SinkEffectHTTPPost):
    def __init__(self, context: SinkEffectHTTPBindContext) -> None:
        self.context = context

    def post_json(self, request: SinkEffectHTTPPostRequest) -> SinkEffectHTTPPostResponse:
        self.context.before_send()
        target = SSRFSafeRequest(
            original_url="https://flow.example.test/invoke",
            resolved_ip="93.184.216.34",
            host_header="flow.example.test",
            port=443,
            path="/invoke",
            scheme="https",
            bare_hostname="flow.example.test",
        )
        with closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                execution=self.context.recorder,
                state_id=None,
                run_id=self.context.run_id,
                operation_id=self.context.operation_id,
                coordination_token=self.context.coordination_token,
                telemetry_emit=self.context.telemetry_emit,
                max_response_body_bytes=1024,
            )
        ) as client:
            parse = ResponseParse(lambda candidate: request.parse_response(candidate.content))
            response, _, call = client.request_ssrf_safe(
                "POST",
                target,
                response_classifier=parse.classify,
                json=deep_thaw(request.json_body),
                before_send=self.context.before_send,
            )
        assert call.request_ref is not None
        assert call.response_ref is not None
        self.context.before_send()
        return SinkEffectHTTPPostResponse(
            status_code=response.status_code,
            content_type=response.headers["content-type"],
            body=response.content,
            parsed=parse(response),
            call_id=call.call_id,
            request_ref=call.request_ref,
            response_ref=call.response_ref,
        )


class _AuditedFactory(SinkEffectHTTPPostFactory):
    @property
    def safe_config_fingerprint(self) -> str:
        return "a" * 64

    def bind(self, context: SinkEffectHTTPBindContext) -> SinkEffectHTTPPost:
        return _AuditedPost(context)


class _FailingBindFactory(SinkEffectHTTPPostFactory):
    def __init__(self, return_impostor: bool = False) -> None:
        self.retained_context: SinkEffectHTTPBindContext | None = None
        self.return_impostor = return_impostor

    @property
    def safe_config_fingerprint(self) -> str:
        return "a" * 64

    def bind(self, context: SinkEffectHTTPBindContext) -> SinkEffectHTTPPost:
        self.retained_context = context
        if self.return_impostor:
            # Exercise runtime admission even when an annotated implementation
            # dishonestly claims its unrelated object implements the ABC.
            return cast(SinkEffectHTTPPost, object())
        raise RuntimeError("controlled binding failure")


@pytest.mark.parametrize("return_impostor", [False, True])
def test_failed_factory_binding_revokes_retained_attempt_guard(return_impostor):
    db = make_landscape_db()
    try:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        http_factory = _FailingBindFactory(return_impostor)
        expected_error = FrameworkBugError if return_impostor else RuntimeError
        expected_message = "non-nominal attempt capability" if return_impostor else "controlled binding failure"
        with pytest.raises(expected_error, match=expected_message):
            SinkEffectCoordinator(
                factory=recorder,
                worker_id="worker-a",
                coordination_token=leader_token_for(db, run_id),
                http_post_factory=http_factory,
                http_environment=SinkEffectHTTPEnvironment(lambda event: None),
            ).execute(_execution_request(run_id, sink_id, members), _HTTPMemberSink())
        assert http_factory.retained_context is not None
        assert recorder.execution.sink_effects.get_attempts_for_run(run_id)[-1].state.value == "response_lost"
        with pytest.raises(FrameworkBugError, match="authority was revoked"):
            http_factory.retained_context.before_send()
    finally:
        db.close()


@respx.mock
def test_actual_http_and_synthetic_member_results_have_distinct_operation_indices_and_payload_refs():
    db = make_landscape_db()
    try:
        recorder = make_factory(db)
        run_id, sink_id, members = _pipeline_members(recorder, 1)
        route = respx.post("https://93.184.216.34/invoke").mock(
            return_value=httpx.Response(200, json={"result": "controlled"}),
        )
        SinkEffectCoordinator(
            factory=recorder,
            worker_id="worker-a",
            coordination_token=leader_token_for(db, run_id),
            http_post_factory=_AuditedFactory(),
            http_environment=SinkEffectHTTPEnvironment(lambda event: None),
        ).execute(_execution_request(run_id, sink_id, members), _HTTPMemberSink())
        assert route.call_count == 2
        (operation,) = recorder.execution.get_operations_for_run(run_id)
        calls = recorder.execution.get_operation_calls(operation.operation_id)
        assert [call.call_index for call in calls] == [0, 1, 2, 3, 4]
        assert len({call.call_id for call in calls}) == 5
        assert all(call.operation_id == operation.operation_id and call.state_id is None for call in calls)
        actual_http_calls = [calls[1], calls[3]]
        synthetic_calls = [calls[0], calls[2], calls[4]]
        assert all(call.request_ref is not None and call.response_ref is not None for call in actual_http_calls)
        assert all(call.request_ref is None and call.response_ref is None for call in synthetic_calls)
        attempts = recorder.execution.sink_effects.get_attempts_for_run(run_id)
        assert [attempt.action.value for attempt in attempts] == ["inspect", "reconcile", "commit"]
        assert [attempt.request_hash for attempt in attempts] == [call.request_hash for call in synthetic_calls]
    finally:
        db.close()
