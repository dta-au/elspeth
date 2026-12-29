"""A sink call and its durable attempt share the same dispatch boundary."""

from contextlib import closing
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from elspeth.contracts import CallType
from elspeth.contracts.sink_effects import (
    RestrictedSinkEffectContext,
    SinkEffectAttemptAction,
    SinkEffectAttemptRequest,
    SinkEffectAttemptResult,
    SinkEffectCommitResult,
    SinkEffectPlan,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_attempt_results import encode_sink_effect_returned_result
from elspeth.core.landscape.schema import calls_table
from elspeth.core.payload_ledger.arbitration import NestedAcquisitionError
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator
from tests.fixtures.landscape import expire_sink_effect_lease, leader_coordination_token, make_factory, make_landscape_db
from tests.unit.core.landscape.test_sink_effect_finalization import _prepared
from tests.unit.core.landscape.test_sink_effect_lifecycle_integrity import _attempt, _commit_result, _return
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_members
from tests.unit.engine.test_sink_effect_executor import _CumulativeObservableSink, _CumulativeTarget, _execution_request


def assert_sink_dispatch(db: LandscapeDB, *, lost: bool) -> None:
    factory = make_factory(db)
    effect, _, lease = _prepared(factory, count=1)
    repo = factory.execution.sink_effects
    token = leader_coordination_token(factory, effect.run_id)
    attempt = _attempt(factory, effect, lease, member_ordinal=None)
    assert _attempt(factory, effect, lease, member_ordinal=None) == attempt
    (operation,) = factory.execution.get_operations_for_run(effect.run_id)
    query = select(calls_table).where(calls_table.c.operation_id == operation.operation_id)
    with db.read_only_connection() as conn:
        dispatched = conn.execute(query).one()
    assert (dispatched.status, dispatched.settled_at, dispatched.effect_class) == ("sent", None, "changes")
    assert dispatched.request_hash == attempt.request_hash
    if lost:
        repo.mark_response_lost(attempt.attempt_id, coordination_token=token)
    else:
        _return(factory, effect, attempt, _commit_result())
    with db.read_only_connection() as conn:
        returned = conn.execute(query).one()
    assert returned.status == ("error" if lost else "success")
    assert returned.settled_at is not None
    assert (returned.call_id, returned.call_index, returned.created_at) == (
        dispatched.call_id,
        dispatched.call_index,
        dispatched.created_at,
    )


@pytest.mark.parametrize("lost", [True, False])
def test_sink_dispatch(lost: bool) -> None:
    with closing(make_landscape_db()) as db:
        assert_sink_dispatch(db, lost=lost)


def test_sink_dispatch_requires_own_transaction() -> None:
    with closing(make_landscape_db()) as db:
        factory = make_factory(db)
        effect, _, lease = _prepared(factory, count=1)
        token = leader_coordination_token(factory, effect.run_id)
        request = SinkEffectAttemptRequest(
            effect.effect_id, None, lease.generation, SinkEffectAttemptAction.COMMIT, CallType.FILESYSTEM, "f" * 64
        )
        with db.engine.begin(), pytest.raises(NestedAcquisitionError):
            factory.execution.sink_effects.begin_attempt(request, coordination_token=token)


@pytest.mark.parametrize("damage", ["request_hash", "effect_class", "call_type", "settled"])
def test_only_a_matching_sent_call_can_settle(damage: str) -> None:
    with closing(make_landscape_db()) as db:
        factory = make_factory(db)
        effect, _, lease = _prepared(factory, count=1)
        attempt = _attempt(factory, effect, lease, member_ordinal=None)
        with db.engine.begin() as conn:
            changes = {
                "request_hash": {"request_hash": "1" * 64},
                "effect_class": {"effect_class": "reads"},
                "call_type": {"call_type": "http"},
                "settled": {"status": "error", "settled_at": calls_table.c.created_at},
            }
            conn.execute(update(calls_table).values(changes[damage]))
        with pytest.raises(LandscapeRecordError, match="call"):
            _return(factory, effect, attempt, _commit_result())
        assert factory.execution.sink_effects.get_attempts_for_run(effect.run_id) == (attempt,)


@pytest.mark.parametrize("takeover", [False, True])
def test_return_after_lease_loss_settles_only_the_holders_call(takeover: bool) -> None:
    with closing(make_landscape_db()) as db:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        token = leader_coordination_token(factory, run_id)
        repo = factory.execution.sink_effects

        class Takeover(_CumulativeObservableSink):
            def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
                answer = super().commit_effect(plan, ctx)
                expire_sink_effect_lease(db.engine, plan.effect_id)
                if takeover:
                    repo.takeover_expired(plan.effect_id, owner="peer", ttl=timedelta(seconds=30), coordination_token=token)
                return answer

        coordinator = SinkEffectCoordinator(factory=factory, worker_id="sender", coordination_token=token)
        with pytest.raises(LandscapeRecordError, match="stale"):
            coordinator.execute(_execution_request(run_id, sink_id, members), Takeover(_CumulativeTarget()))
        attempt = repo.get_attempts_for_run(run_id)[-1]
        assert attempt.state.value == "intent"
        assert repo.get_effect(attempt.effect_id).lease_owner == ("peer" if takeover else "sender")
        query = select(calls_table).where(calls_table.c.call_id == attempt.attempt_id)
        with db.read_only_connection() as conn:
            answer = conn.execute(query).one()
        assert answer.status == "success" and answer.settled_at is not None
        assert answer.response_hash is not None


def test_intent_reads_do_not_authorize_late_evidence() -> None:
    with closing(make_landscape_db()) as db:
        factory = make_factory(db)
        effect, _, lease = _prepared(factory, count=1)
        token = leader_coordination_token(factory, effect.run_id)
        repo = factory.execution.sink_effects
        original = _attempt(factory, effect, lease, member_ordinal=None)
        (copy,) = repo.get_attempts_for_run(effect.run_id)
        result = SinkEffectAttemptResult(
            attempt_id=original.attempt_id,
            evidence=encode_sink_effect_returned_result(_commit_result()),
            latency_ms=1.0,
            member_scoped=False,
            effect_member_ordinals=frozenset({0}),
        )
        expire_sink_effect_lease(db.engine, effect.effect_id)
        peer = repo.takeover_expired(effect.effect_id, owner="peer", ttl=timedelta(seconds=30), coordination_token=token)
        with pytest.raises(LandscapeRecordError, match="own dispatched"):
            repo.record_attempt_result(result, coordination_token=token, late_return=copy)
        with db.read_only_connection() as conn:
            assert conn.scalar(select(calls_table.c.status)) == "sent"
        repo.record_attempt_result(result, coordination_token=token, late_return=original)
        repo.mark_response_lost(original.attempt_id, coordination_token=token, recovery_lease=peer)
        with db.read_only_connection() as conn:
            assert conn.scalar(select(calls_table.c.status)) == "success"


@pytest.mark.parametrize("stage", ["send", "return"])
def test_expired_authority_refuses_member_send_or_attempt_return(stage):
    with closing(make_landscape_db()) as db:
        factory = make_factory(db)
        effect, _, lease = _prepared(factory, count=1)
        token = leader_coordination_token(factory, effect.run_id)
        repo = factory.execution.sink_effects
        if stage == "send":
            intent = repo.begin_attempt(
                SinkEffectAttemptRequest(effect.effect_id, 0, lease.generation, SinkEffectAttemptAction.COMMIT, CallType.HTTP, "f" * 64),
                coordination_token=token,
            )
        else:
            intent = _attempt(factory, effect, lease, member_ordinal=None)
        expire_sink_effect_lease(db.engine, effect.effect_id)
        if stage == "send":
            with pytest.raises(LandscapeRecordError, match="active HTTP intent"):
                repo.begin_attempt(intent, coordination_token=token)
        else:
            with pytest.raises(LandscapeRecordError, match="stale lease"):
                _return(factory, effect, intent, _commit_result())
        assert repo.get_attempts_for_run(effect.run_id) == (intent,)
