"""Deterministic contracts for bounded sink-effect lease waiting."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import ClassVar

import pytest
from sqlalchemy import update

from elspeth.contracts.audit import SinkEffect
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import CallType
from elspeth.contracts.errors import AuditIntegrityError, GracefulShutdownError
from elspeth.contracts.sink_effects import (
    RestrictedSinkEffectContext,
    SinkEffectCommitResult,
    SinkEffectFinalizationResult,
    SinkEffectFinalizeRequest,
    SinkEffectInspection,
    SinkEffectInspectionRequest,
    SinkEffectLease,
    SinkEffectPlan,
    SinkEffectReconcileResult,
    SinkEffectState,
    check_publication_wait,
)
from elspeth.core.landscape.database import LandscapeDB, SQLiteBeginBusy
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution import sink_effect_lifecycle
from elspeth.core.landscape.execution.sink_effect_lifecycle import SinkEffectLifecycle
from elspeth.core.landscape.schema import sink_effects_table
from elspeth.engine.clock import MockClock
from elspeth.engine.executors.sink_effects import (
    _LANDSCAPE_CLOCK_RESOLUTION_SECONDS,
    SinkEffectCoordinator,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
    SinkEffectLeaseHeld,
    SinkEffectPredecessorPending,
)
from tests.fixtures.landscape import (
    expire_sink_effect_lease,
    landscape_database_now,
    leader_coordination_token,
    leader_token_for,
    on_fresh_database_second,
)
from tests.fixtures.sink_effects import DuplicateObservableSink, DuplicateObservableTarget
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_members, _pipeline_request
from tests.unit.engine.test_sink_effect_executor import _CumulativeObservableSink, _CumulativeTarget, _execution_request


class _AdvanceSleep:
    def __init__(
        self,
        clock: MockClock,
        *,
        after_sleep: Callable[[], None] | None = None,
    ) -> None:
        self.clock = clock
        self.after_sleep = after_sleep
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        assert seconds > 0.0, "lease polling must never busy-spin"
        self.calls.append(seconds)
        self.clock.advance(seconds)
        if self.after_sleep is not None:
            self.after_sleep()


def _shutdown_error() -> GracefulShutdownError:
    return GracefulShutdownError(
        rows_processed=0,
        run_id="run-shutdown",
        rows_succeeded=0,
        rows_failed=0,
        rows_quarantined=0,
        rows_routed_success=0,
        rows_routed_failure=0,
        routed_destinations={},
    )


class _ExpireLeaseOnceBudgetElapsed:
    """After-sleep hook: lapse the held lease on the Landscape database clock once a TTL of polling has elapsed.

    The repository decides expiry against database time (ADR-047), which a
    ``MockClock`` cannot move; the sleeps still advance the waiter's own
    clock, so its wait budget is exercised exactly as before and the lease
    lapses in the database at the moment it would have lapsed on that clock.
    Bind ``sleep`` after constructing the :class:`_AdvanceSleep` that calls it.
    """

    def __init__(self, db: LandscapeDB, effect_id: str, lease_ttl: timedelta) -> None:
        self._db = db
        self._effect_id = effect_id
        self._budget_seconds = lease_ttl.total_seconds()
        self.sleep: _AdvanceSleep | None = None
        self.expired = False

    def __call__(self) -> None:
        assert self.sleep is not None, "bind the _AdvanceSleep before polling starts"
        if not self.expired and sum(self.sleep.calls) >= self._budget_seconds:
            self.expired = True
            expire_sink_effect_lease(self._db.engine, self._effect_id)


def _held_effect(
    monkeypatch: pytest.MonkeyPatch,
    *,
    lease_ttl: timedelta,
) -> tuple[
    object,
    object,
    object,
    DuplicateObservableSink,
    DuplicateObservableTarget,
    MockClock,
]:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    request = _execution_request(run_id, sink_id, members)
    target = DuplicateObservableTarget()
    sink = DuplicateObservableSink(target)
    clock = MockClock(start=datetime.now(UTC).timestamp())
    monkeypatch.setattr(sink_effect_lifecycle, "now", clock.now_utc)

    def stop_before_publication(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
            raise SinkEffectInjectedFault(seam)

    with pytest.raises(SinkEffectInjectedFault):
        SinkEffectCoordinator(
            factory=factory,
            worker_id="lease-holder",
            lease_ttl=lease_ttl,
            fault_hook=stop_before_publication,
            clock=clock,
            coordination_token=leader_token_for(db, run_id),
        ).execute(request, sink)
    effect = factory.execution.sink_effects.get_effects_for_run(run_id)[0]
    assert effect.state is SinkEffectState.IN_FLIGHT
    assert effect.lease_owner == "lease-holder"
    assert target.publication_count == 0
    return db, factory, request, sink, target, clock


def test_foreign_lease_expires_then_waiter_reclaims_and_publishes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease_ttl = timedelta(seconds=2)
    db, factory, request, sink, target, clock = _held_effect(monkeypatch, lease_ttl=lease_ttl)
    (held,) = factory.execution.sink_effects.get_effects_for_run(request.reservation.run_id)
    expire = _ExpireLeaseOnceBudgetElapsed(db, held.effect_id, lease_ttl)
    sleep = _AdvanceSleep(clock, after_sleep=expire)
    expire.sleep = sleep
    try:
        result = SinkEffectCoordinator(
            factory=factory,
            worker_id="lease-waiter",
            lease_ttl=lease_ttl,
            clock=clock,
            sleep=sleep,
            poll_interval=0.5,
            coordination_token=leader_token_for(db, held.run_id),
        ).execute_with_lease_wait(request, sink)

        assert result.effect.state is SinkEffectState.FINALIZED
        assert result.effect.effect_id == target.effect_id
        assert target.publication_count == 1
        assert sleep.calls
        assert all(0.0 < seconds <= 0.5 for seconds in sleep.calls)
        assert sum(sleep.calls) <= lease_ttl.total_seconds() + 0.5
        assert len(factory.execution.sink_effects.get_effects_for_run(result.effect.run_id)) == 1
    finally:
        db.close()


def test_waiter_starting_inside_the_stamp_second_outlasts_the_lease_on_database_time() -> None:
    """A wait that begins in the same database second the foreign lease was stamped in still reaches the takeover.

    Real clocks throughout. The holder stamps just after a fresh database
    second and the waiter starts before that second ends. Fresh Landscape
    decisions now retain SQLite milliseconds, so takeover becomes legal
    strictly after the exact stored deadline. The wait budget must cover
    that boundary and its next poll, without publishing for the live holder.
    """
    from tests.fixtures.landscape import make_factory, make_landscape_db

    lease_ttl = timedelta(seconds=1)
    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    request = _execution_request(run_id, sink_id, members)
    target = DuplicateObservableTarget()
    sink = DuplicateObservableSink(target)

    def stop_before_publication(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
            raise SinkEffectInjectedFault(seam)

    def hold_lease(_database_now: datetime) -> None:
        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="lease-holder",
                lease_ttl=lease_ttl,
                fault_hook=stop_before_publication,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)

    try:
        on_fresh_database_second(db.engine, hold_lease)
        (held,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert held.state is SinkEffectState.IN_FLIGHT
        assert held.lease_owner == "lease-holder"
        assert held.lease_expires_at is not None
        held_deadline = held.lease_expires_at.replace(tzinfo=UTC)
        stamp_second = (held_deadline - lease_ttl).replace(microsecond=0)
        assert landscape_database_now(db.engine) == stamp_second, "the wait must begin inside the stamp's database second"
        with db.read_only_connection() as conn:
            assert read_landscape_decision_time(conn) < held_deadline, "the waiter must encounter a live holder"

        result = SinkEffectCoordinator(
            factory=factory,
            worker_id="lease-waiter",
            lease_ttl=lease_ttl,
            poll_interval=0.05,
            coordination_token=leader_token_for(db, run_id),
        ).execute_with_lease_wait(request, sink)

        assert result.effect.state is SinkEffectState.FINALIZED
        # The holder faulted before publishing, so the one publication is the waiter's.
        assert target.publication_count == 1
        # The observed completion follows the exact millisecond deadline;
        # no additional whole-second expiry quantum is part of ADR-047.
        with db.read_only_connection() as conn:
            assert read_landscape_decision_time(conn) > held_deadline
    finally:
        db.close()


def test_waiter_reuses_peer_finalized_effect_without_publishing_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease_ttl = timedelta(seconds=5)
    db, factory, request, sink, target, clock = _held_effect(monkeypatch, lease_ttl=lease_ttl)
    run_id = request.reservation.run_id
    peer_result: list[object] = []

    def finalize_from_peer() -> None:
        if peer_result:
            return
        peer_result.append(
            SinkEffectCoordinator(
                factory=factory,
                worker_id="lease-holder",
                lease_ttl=lease_ttl,
                clock=clock,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)
        )

    sleep = _AdvanceSleep(clock, after_sleep=finalize_from_peer)
    try:
        result = SinkEffectCoordinator(
            factory=factory,
            worker_id="lease-waiter",
            lease_ttl=lease_ttl,
            clock=clock,
            sleep=sleep,
            poll_interval=0.5,
            coordination_token=leader_token_for(db, run_id),
        ).execute_with_lease_wait(request, sink)

        assert len(peer_result) == 1
        peer = peer_result[0]
        assert result.effect.effect_id == peer.effect.effect_id  # type: ignore[attr-defined]
        assert result.artifact.artifact_id == peer.artifact.artifact_id  # type: ignore[attr-defined]
        assert target.publication_count == 1
    finally:
        db.close()


def test_successor_waits_for_peer_to_finalize_predecessor_then_advances_stream_once() -> None:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 2)
    predecessor_request = _execution_request(run_id, sink_id, members[:1])
    successor_request = _execution_request(run_id, sink_id, members[1:])
    target = _CumulativeTarget()
    sink = _CumulativeObservableSink(target)
    clock = MockClock(start=datetime.now(UTC).timestamp())

    predecessor = factory.execution.sink_effects.reserve(
        _pipeline_request(run_id, sink_id, members[:1], replacing_target=True),
        coordination_token=leader_coordination_token(factory, run_id),
    ).new_effect
    successor = factory.execution.sink_effects.reserve(
        _pipeline_request(run_id, sink_id, members[1:], replacing_target=True),
        coordination_token=leader_coordination_token(factory, run_id),
    ).new_effect
    assert predecessor is not None
    assert successor is not None
    assert successor.predecessor_effect_id == predecessor.effect_id

    peer_results: list[SinkEffectFinalizationResult] = []

    def finalize_predecessor_from_peer() -> None:
        if peer_results:
            return
        peer_results.append(
            SinkEffectCoordinator(
                factory=factory,
                worker_id="predecessor-peer",
                clock=clock,
                coordination_token=leader_token_for(db, run_id),
            ).execute(predecessor_request, sink)
        )

    sleep = _AdvanceSleep(clock, after_sleep=finalize_predecessor_from_peer)
    try:
        with pytest.raises(SinkEffectPredecessorPending, match="waiting for predecessor"):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="immediate-successor",
                clock=clock,
                coordination_token=leader_token_for(db, run_id),
            ).execute(successor_request, sink)
        assert target.published_rows == []

        result = SinkEffectCoordinator(
            factory=factory,
            worker_id="successor-waiter",
            lease_ttl=timedelta(seconds=2),
            clock=clock,
            sleep=sleep,
            poll_interval=0.5,
            coordination_token=leader_token_for(db, run_id),
        ).execute_with_lease_wait(successor_request, sink)

        assert len(peer_results) == 1
        assert result.effect.effect_id == successor.effect_id
        assert sleep.calls == [0.5]
        assert all(seconds > 0.0 for seconds in sleep.calls)
        assert sum(sleep.calls) <= 2.5
        assert sink.commit_calls == 2
        assert target.published_rows == [
            [{"ordinal": 0}],
            [{"ordinal": 0}, {"ordinal": 1}],
        ]
        effects = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert [(effect.stream_sequence, effect.state, effect.publication_performed) for effect in effects] == [
            (0, SinkEffectState.FINALIZED, True),
            (1, SinkEffectState.FINALIZED, True),
        ]
        artifacts = factory.execution.get_artifacts(run_id)
        assert len(artifacts) == 2
        assert {artifact.sink_effect_id for artifact in artifacts} == {predecessor.effect_id, successor.effect_id}
    finally:
        db.close()


def test_predecessor_then_foreign_lease_share_one_fixed_wait_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    lease_ttl = timedelta(seconds=2)
    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 2)
    predecessor_request = _execution_request(run_id, sink_id, members[:1])
    successor_request = _execution_request(run_id, sink_id, members[1:])
    target = _CumulativeTarget()
    sink = _CumulativeObservableSink(target)
    clock = MockClock(start=datetime.now(UTC).timestamp())
    monkeypatch.setattr(sink_effect_lifecycle, "now", clock.now_utc)

    predecessor = factory.execution.sink_effects.reserve(
        _pipeline_request(run_id, sink_id, members[:1], replacing_target=True),
        coordination_token=leader_coordination_token(factory, run_id),
    ).new_effect
    successor = factory.execution.sink_effects.reserve(
        _pipeline_request(run_id, sink_id, members[1:], replacing_target=True),
        coordination_token=leader_coordination_token(factory, run_id),
    ).new_effect
    assert predecessor is not None
    assert successor is not None

    peer_result: list[SinkEffectFinalizationResult] = []
    successor_claim: list[SinkEffectLease] = []

    def keep_successor_contended() -> None:
        if not peer_result:
            peer_result.append(
                SinkEffectCoordinator(
                    factory=factory,
                    worker_id="predecessor-peer",
                    lease_ttl=lease_ttl,
                    clock=clock,
                    coordination_token=leader_token_for(db, run_id),
                ).execute(predecessor_request, sink)
            )
            successor_claim.append(
                factory.execution.sink_effects.claim_preparation(
                    successor.effect_id,
                    owner="successor-holder",
                    ttl=lease_ttl,
                    coordination_token=leader_coordination_token(factory, run_id),
                )
            )
            return
        claim = successor_claim[0]
        factory.execution.sink_effects.heartbeat_lease(
            successor.effect_id,
            owner=claim.owner,
            generation=claim.generation,
            ttl=lease_ttl,
            coordination_token=leader_coordination_token(factory, run_id),
        )

    sleep = _AdvanceSleep(clock, after_sleep=keep_successor_contended)
    try:
        with pytest.raises(SinkEffectLeaseHeld, match="preparation"):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="successor-waiter",
                lease_ttl=lease_ttl,
                clock=clock,
                sleep=sleep,
                poll_interval=0.5,
                coordination_token=leader_token_for(db, run_id),
            ).execute_with_lease_wait(successor_request, sink)

        assert len(peer_result) == 1
        assert sleep.calls == [0.5] * 5
        assert sum(sleep.calls) == lease_ttl.total_seconds() + 0.5
        assert target.published_rows == [[{"ordinal": 0}]]
        current = factory.execution.sink_effects.get_effect(successor.effect_id)
        assert current is not None
        assert current.lease_owner == "successor-holder"
        assert current.state is SinkEffectState.RESERVED
    finally:
        db.close()


def test_shutdown_interrupts_predecessor_wait_before_peer_finalization() -> None:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 2)
    successor_request = _execution_request(run_id, sink_id, members[1:])
    predecessor = factory.execution.sink_effects.reserve(
        _pipeline_request(run_id, sink_id, members[:1], replacing_target=True),
        coordination_token=leader_coordination_token(factory, run_id),
    ).new_effect
    successor = factory.execution.sink_effects.reserve(
        _pipeline_request(run_id, sink_id, members[1:], replacing_target=True),
        coordination_token=leader_coordination_token(factory, run_id),
    ).new_effect
    assert predecessor is not None
    assert successor is not None
    target = _CumulativeTarget()
    shutdown = threading.Event()
    clock = MockClock(start=datetime.now(UTC).timestamp())
    sleep = _AdvanceSleep(clock, after_sleep=shutdown.set)
    try:
        with pytest.raises(GracefulShutdownError):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="successor-waiter",
                clock=clock,
                sleep=sleep,
                poll_interval=0.5,
                shutdown_event=shutdown,
                make_shutdown_error=_shutdown_error,
                coordination_token=leader_token_for(db, run_id),
            ).execute_with_lease_wait(successor_request, _CumulativeObservableSink(target))

        assert sleep.calls == [0.5]
        assert target.published_rows == []
        current_predecessor = factory.execution.sink_effects.get_effect(predecessor.effect_id)
        current_successor = factory.execution.sink_effects.get_effect(successor.effect_id)
        assert current_predecessor is not None
        assert current_successor is not None
        assert current_predecessor.state is SinkEffectState.RESERVED
        assert current_successor.state is SinkEffectState.RESERVED
    finally:
        db.close()


def test_coordination_latch_interrupts_predecessor_wait_before_peer_finalization() -> None:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 2)
    successor_request = _execution_request(run_id, sink_id, members[1:])
    predecessor = factory.execution.sink_effects.reserve(
        _pipeline_request(run_id, sink_id, members[:1], replacing_target=True),
        coordination_token=leader_coordination_token(factory, run_id),
    ).new_effect
    successor = factory.execution.sink_effects.reserve(
        _pipeline_request(run_id, sink_id, members[1:], replacing_target=True),
        coordination_token=leader_coordination_token(factory, run_id),
    ).new_effect
    assert predecessor is not None
    assert successor is not None
    target = _CumulativeTarget()
    clock = MockClock(start=datetime.now(UTC).timestamp())
    sleep = _AdvanceSleep(clock)
    latch_calls = 0

    class _Deposed(RuntimeError):
        pass

    # The latch is polled three times before the wait can be interrupted after
    # one poll interval, and each call proves one ordering fact:
    #   1. `_persist_pipeline_member_payloads` guards the payload-store write
    #      BEFORE the reservation, so caller authority is checked before any
    #      external effect (call 1, no sleep yet);
    #   2. `_wait_until_predecessor_finalized` checks the latch at the top of
    #      its loop BEFORE sleeping, so a deposed worker never sleeps on a
    #      predecessor it no longer has authority to wait for (call 2, still
    #      no sleep);
    #   3. after exactly one poll interval the loop re-checks the latch before
    #      re-reading the predecessor, so the interruption lands before any
    #      peer finalization is observed (call 3, `sleep.calls == [0.5]`).
    # Raising on the third call is therefore the first interruption that can
    # observe a completed poll interval.
    def latch() -> None:
        nonlocal latch_calls
        latch_calls += 1
        if latch_calls == 3:
            raise _Deposed("worker epoch was deposed")

    try:
        with pytest.raises(_Deposed, match="deposed"):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="successor-waiter",
                clock=clock,
                sleep=sleep,
                poll_interval=0.5,
                check_coordination_latch=latch,
                coordination_token=leader_token_for(db, run_id),
            ).execute_with_lease_wait(successor_request, _CumulativeObservableSink(target))

        assert latch_calls == 3
        assert sleep.calls == [0.5]
        assert target.published_rows == []
        current_predecessor = factory.execution.sink_effects.get_effect(predecessor.effect_id)
        current_successor = factory.execution.sink_effects.get_effect(successor.effect_id)
        assert current_predecessor is not None
        assert current_successor is not None
        assert current_predecessor.state is SinkEffectState.RESERVED
        assert current_successor.state is SinkEffectState.RESERVED
    finally:
        db.close()


def test_successor_wait_traverses_multi_hop_predecessor_chain() -> None:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 3)
    requests = tuple(_execution_request(run_id, sink_id, members[index : index + 1]) for index in range(3))
    effects = tuple(
        factory.execution.sink_effects.reserve(
            _pipeline_request(run_id, sink_id, members[index : index + 1], replacing_target=True),
            coordination_token=leader_coordination_token(factory, run_id),
        ).new_effect
        for index in range(3)
    )
    assert all(effect is not None for effect in effects)
    first, second, third = effects
    assert first is not None
    assert second is not None
    assert third is not None
    assert second.predecessor_effect_id == first.effect_id
    assert third.predecessor_effect_id == second.effect_id
    target = _CumulativeTarget()
    sink = _CumulativeObservableSink(target)
    clock = MockClock(start=datetime.now(UTC).timestamp())
    finalized_predecessors: list[SinkEffectFinalizationResult] = []

    def finalize_next_predecessor() -> None:
        index = len(finalized_predecessors)
        if index >= 2:
            raise AssertionError("successor wait polled after both predecessors finalized")
        finalized_predecessors.append(
            SinkEffectCoordinator(
                factory=factory,
                worker_id=f"predecessor-peer-{index}",
                clock=clock,
                coordination_token=leader_token_for(db, run_id),
            ).execute(requests[index], sink)
        )

    sleep = _AdvanceSleep(clock, after_sleep=finalize_next_predecessor)
    try:
        result = SinkEffectCoordinator(
            factory=factory,
            worker_id="successor-waiter",
            clock=clock,
            sleep=sleep,
            poll_interval=0.5,
            coordination_token=leader_token_for(db, run_id),
        ).execute_with_lease_wait(requests[2], sink)

        assert result.effect.effect_id == third.effect_id
        assert sleep.calls == [0.5, 0.5]
        assert sink.commit_calls == 3
        assert target.published_rows == [
            [{"ordinal": 0}],
            [{"ordinal": 0}, {"ordinal": 1}],
            [{"ordinal": 0}, {"ordinal": 1}, {"ordinal": 2}],
        ]
    finally:
        db.close()


def test_predecessor_disappearing_during_wait_fails_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 2)
    successor_request = _execution_request(run_id, sink_id, members[1:])
    predecessor = factory.execution.sink_effects.reserve(
        _pipeline_request(run_id, sink_id, members[:1], replacing_target=True),
        coordination_token=leader_coordination_token(factory, run_id),
    ).new_effect
    successor = factory.execution.sink_effects.reserve(
        _pipeline_request(run_id, sink_id, members[1:], replacing_target=True),
        coordination_token=leader_coordination_token(factory, run_id),
    ).new_effect
    assert predecessor is not None
    assert successor is not None

    def refuse_sleep(_seconds: float) -> None:
        raise AssertionError("missing predecessor must not be polled")

    coordinator = SinkEffectCoordinator(
        factory=factory,
        worker_id="successor-waiter",
        sleep=refuse_sleep,
        coordination_token=leader_token_for(db, run_id),
    )
    original_get_effect = coordinator._effects.get_effect
    predecessor_reads = 0

    def disappear_after_initial_read(effect_id: str) -> SinkEffect | None:
        nonlocal predecessor_reads
        if effect_id == predecessor.effect_id:
            predecessor_reads += 1
            if predecessor_reads > 1:
                return None
        return original_get_effect(effect_id)

    monkeypatch.setattr(coordinator._effects, "get_effect", disappear_after_initial_read)
    try:
        with pytest.raises(LandscapeRecordError, match="predecessor disappeared"):
            coordinator.execute_with_lease_wait(successor_request, _CumulativeObservableSink(_CumulativeTarget()))
    finally:
        db.close()


def test_live_lease_through_budget_reraises_original_exception_after_bounded_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease_ttl = timedelta(seconds=2)
    db, factory, request, sink, target, clock = _held_effect(monkeypatch, lease_ttl=lease_ttl)
    effect = factory.execution.sink_effects.get_effects_for_run(request.reservation.run_id)[0]

    def keep_peer_live() -> None:
        factory.execution.sink_effects.heartbeat_lease(
            effect.effect_id,
            owner="lease-holder",
            generation=effect.generation,
            ttl=lease_ttl,
            coordination_token=leader_coordination_token(factory, effect.run_id),
        )

    sleep = _AdvanceSleep(clock, after_sleep=keep_peer_live)
    try:
        with pytest.raises(SinkEffectLeaseHeld, match="live lease") as captured:
            SinkEffectCoordinator(
                factory=factory,
                worker_id="lease-waiter",
                lease_ttl=lease_ttl,
                clock=clock,
                sleep=sleep,
                poll_interval=0.5,
                coordination_token=leader_token_for(db, effect.run_id),
            ).execute_with_lease_wait(request, sink)

        assert type(captured.value) is SinkEffectLeaseHeld
        assert target.publication_count == 0
        assert sleep.calls
        assert all(0.0 < seconds <= 0.5 for seconds in sleep.calls)
        # Budget = capped validity + one database-clock resolution (the
        # takeover needs database time strictly past the deadline) + one
        # poll interval; the validity never exceeds the TTL.
        assert sum(sleep.calls) <= lease_ttl.total_seconds() + _LANDSCAPE_CLOCK_RESOLUTION_SECONDS + 0.5
        current = factory.execution.sink_effects.get_effect(effect.effect_id)
        assert current is not None
        assert (current.lease_owner, current.generation) == ("lease-holder", effect.generation)
    finally:
        db.close()


def test_shutdown_interrupts_wait_before_reclaim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease_ttl = timedelta(seconds=2)
    db, factory, request, sink, target, clock = _held_effect(monkeypatch, lease_ttl=lease_ttl)
    shutdown = threading.Event()
    effect = factory.execution.sink_effects.get_effects_for_run(request.reservation.run_id)[0]
    sleep = _AdvanceSleep(clock, after_sleep=shutdown.set)
    try:
        with pytest.raises(GracefulShutdownError):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="lease-waiter",
                lease_ttl=lease_ttl,
                clock=clock,
                sleep=sleep,
                poll_interval=0.5,
                shutdown_event=shutdown,
                make_shutdown_error=_shutdown_error,
                coordination_token=leader_token_for(db, effect.run_id),
            ).execute_with_lease_wait(request, sink)

        current = factory.execution.sink_effects.get_effect(effect.effect_id)
        assert current is not None
        assert (current.lease_owner, current.generation) == ("lease-holder", effect.generation)
        assert target.publication_count == 0
    finally:
        db.close()


def test_coordination_latch_interrupts_wait_before_reclaim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease_ttl = timedelta(seconds=2)
    db, factory, request, sink, target, clock = _held_effect(monkeypatch, lease_ttl=lease_ttl)
    effect = factory.execution.sink_effects.get_effects_for_run(request.reservation.run_id)[0]
    latch_calls = 0

    class _Deposed(RuntimeError):
        pass

    def latch() -> None:
        nonlocal latch_calls
        latch_calls += 1
        if latch_calls == 2:
            raise _Deposed("worker epoch was deposed")

    sleep = _AdvanceSleep(clock)
    try:
        with pytest.raises(_Deposed, match="deposed"):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="lease-waiter",
                lease_ttl=lease_ttl,
                clock=clock,
                sleep=sleep,
                poll_interval=0.5,
                check_coordination_latch=latch,
                coordination_token=leader_token_for(db, effect.run_id),
            ).execute_with_lease_wait(request, sink)

        current = factory.execution.sink_effects.get_effect(effect.effect_id)
        assert current is not None
        assert (current.lease_owner, current.generation) == ("lease-holder", effect.generation)
        assert target.publication_count == 0
    finally:
        db.close()


def test_a_caller_without_authority_is_refused_in_the_wait_before_its_stop_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller that lost the run sets the same signal as a stop. The wait asks for its authority first."""
    lease_ttl = timedelta(seconds=2)
    db, factory, request, sink, target, clock = _held_effect(monkeypatch, lease_ttl=lease_ttl)
    shutdown = threading.Event()
    effect = factory.execution.sink_effects.get_effects_for_run(request.reservation.run_id)[0]

    class _Deposed(RuntimeError):
        pass

    def latch() -> None:
        if shutdown.is_set():
            raise _Deposed("worker epoch was deposed")

    sleep = _AdvanceSleep(clock, after_sleep=shutdown.set)
    try:
        with pytest.raises(_Deposed, match="deposed"):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="lease-waiter",
                lease_ttl=lease_ttl,
                clock=clock,
                sleep=sleep,
                poll_interval=0.5,
                shutdown_event=shutdown,
                make_shutdown_error=_shutdown_error,
                check_coordination_latch=latch,
                coordination_token=leader_token_for(db, effect.run_id),
            ).execute_with_lease_wait(request, sink)

        current = factory.execution.sink_effects.get_effect(effect.effect_id)
        assert current is not None
        assert (current.lease_owner, current.generation) == ("lease-holder", effect.generation)
        assert target.publication_count == 0
    finally:
        db.close()


@pytest.mark.parametrize("outcome", ["stopped", "lost_while_waiting", "lost_on_acquisition", "published"])
def test_file_lock_wait_checks_ownership_once_a_second_until_acquisition(outcome: str) -> None:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    clock = MockClock()
    stop = threading.Event()
    checks: list[float] = []
    target = DuplicateObservableTarget()
    publisher = DuplicateObservableSink(target)
    lost = False

    class Deposed(RuntimeError):
        pass

    def guard() -> None:
        checks.append(clock.monotonic())
        if lost:
            raise Deposed

    class WaitingSink:
        effect_call_type: ClassVar[CallType] = publisher.effect_call_type

        def __init__(self) -> None:
            self.inspect_effect = publisher.inspect_effect
            self.prepare_effect = publisher.prepare_effect
            self.reconcile_effect = publisher.reconcile_effect

        def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
            nonlocal lost
            checks.clear()  # Count only checks inside the publication wait.
            check_publication_wait(acquired=False)
            assert checks == [0]
            lost = outcome == "lost_while_waiting"
            if outcome == "stopped":
                stop.set()
            for tick in range(1, 100):
                clock.set(tick / 100)
                check_publication_wait(acquired=False)
            assert checks == [0]
            clock.set(1)
            check_publication_wait(acquired=False)
            assert checks == [0, 1]
            if outcome == "stopped":  # Finished rows get five seconds after the stop.
                clock.set(5.02)
                check_publication_wait(acquired=False)
                raise AssertionError("the wait must end here")
            lost = outcome == "lost_on_acquisition"
            check_publication_wait(acquired=True)
            assert checks == [0, 1, 1, 1]  # Both sides of the lease refresh.
            return publisher.commit_effect(plan, ctx)

    with make_landscape_db() as db:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        request = _execution_request(run_id, sink_id, members)
        coordinator = SinkEffectCoordinator(
            factory=factory,
            worker_id="publisher",
            clock=clock,
            check_coordination_latch=guard,
            shutdown_event=stop,
            make_shutdown_error=_shutdown_error,
            coordination_token=leader_token_for(db, run_id),
        )
        if outcome == "published":
            coordinator.execute(request, WaitingSink())
            assert target.publication_count == 1
        elif outcome == "stopped":
            with pytest.raises(GracefulShutdownError):
                coordinator.execute(request, WaitingSink())
            assert clock.monotonic() == 5.02
            assert checks == [0, 1, 5.02, 5.02]
            assert target.publication_count == 0
        else:
            with pytest.raises(Deposed):
                coordinator.execute(request, WaitingSink())
            assert checks == ([0, 1] if outcome == "lost_while_waiting" else [0, 1, 1])
            assert target.publication_count == 0


def test_coordination_latch_is_rechecked_immediately_before_payload_and_adapter_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each new irreversible cohort needs a fresh proof, not one admission check."""
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    request = _execution_request(run_id, sink_id, members)
    target = DuplicateObservableTarget()
    sink = DuplicateObservableSink(target)
    guarded = False
    observed: list[str] = []

    def latch() -> None:
        nonlocal guarded
        guarded = True

    def consume_guard(name: str) -> None:
        nonlocal guarded
        assert guarded, f"{name} started without a fresh coordination-latch proof"
        guarded = False
        observed.append(name)

    store = factory.payload_store
    assert store is not None
    original_store = store.store
    original_inspect = sink.inspect_effect
    original_prepare = sink.prepare_effect
    original_commit = sink.commit_effect

    def guarded_store(content: bytes) -> str:
        consume_guard("payload_store.store")
        return original_store(content)

    def guarded_inspect(request, ctx):  # type: ignore[no-untyped-def]
        consume_guard("inspect_effect")
        return original_inspect(request, ctx)

    def guarded_prepare(request, ctx):  # type: ignore[no-untyped-def]
        consume_guard("prepare_effect")
        return original_prepare(request, ctx)

    def guarded_commit(plan, ctx):  # type: ignore[no-untyped-def]
        consume_guard("commit_effect")
        return original_commit(plan, ctx)

    monkeypatch.setattr(store, "store", guarded_store)
    monkeypatch.setattr(sink, "inspect_effect", guarded_inspect)
    monkeypatch.setattr(sink, "prepare_effect", guarded_prepare)
    monkeypatch.setattr(sink, "commit_effect", guarded_commit)
    try:
        result = SinkEffectCoordinator(
            factory=factory,
            worker_id="guarded-worker",
            check_coordination_latch=latch,
            coordination_token=leader_token_for(db, run_id),
        ).execute(request, sink)

        assert result.effect.state is SinkEffectState.FINALIZED
        assert observed == [
            "payload_store.store",
            "inspect_effect",
            "prepare_effect",
            "commit_effect",
        ]
        assert target.publication_count == 1
    finally:
        db.close()


def test_corrupt_effect_state_during_authoritative_poll_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease_ttl = timedelta(seconds=2)
    db, factory, request, sink, target, clock = _held_effect(monkeypatch, lease_ttl=lease_ttl)
    effect = factory.execution.sink_effects.get_effects_for_run(request.reservation.run_id)[0]
    corrupted = False

    def corrupt_after_first_poll() -> None:
        nonlocal corrupted
        if corrupted:
            return
        corrupted = True
        with db.engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
            connection.execute(
                update(sink_effects_table).where(sink_effects_table.c.effect_id == effect.effect_id).values(lease_expires_at=None)
            )

    sleep = _AdvanceSleep(clock, after_sleep=corrupt_after_first_poll)
    try:
        with pytest.raises(ValueError, match="in-flight effect lifecycle fields are incomplete"):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="lease-waiter",
                lease_ttl=lease_ttl,
                clock=clock,
                sleep=sleep,
                poll_interval=0.5,
                coordination_token=leader_token_for(db, effect.run_id),
            ).execute_with_lease_wait(request, sink)

        assert target.publication_count == 0
        assert sleep.calls == [0.5]
    finally:
        db.close()


def test_execution_heartbeat_prevents_takeover_during_blocked_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    request = _execution_request(run_id, sink_id, members)
    target = DuplicateObservableTarget()
    commit_entered = threading.Event()
    heartbeat_observed = threading.Event()
    release_commit = threading.Event()
    holder_errors: list[BaseException] = []
    lease_ttl = timedelta(seconds=1)

    original_heartbeat = factory.execution.sink_effects.heartbeat_lease

    def observe_execution_heartbeat(
        effect_id: str,
        *,
        owner: str,
        generation: int,
        ttl: timedelta,
        coordination_token: CoordinationToken,
        retry: bool,
    ) -> SinkEffectLease:
        lease = original_heartbeat(
            effect_id,
            owner=owner,
            generation=generation,
            ttl=ttl,
            coordination_token=coordination_token,
            retry=retry,
        )
        if commit_entered.is_set() and owner == "lease-holder":
            heartbeat_observed.set()
        return lease

    monkeypatch.setattr(factory.execution.sink_effects, "heartbeat_lease", observe_execution_heartbeat)

    class _BlockingSink(DuplicateObservableSink):
        def commit_effect(self, plan, ctx):  # type: ignore[no-untyped-def]
            if threading.current_thread().name == "lease-holder":
                commit_entered.set()
                if not release_commit.wait(timeout=90):
                    raise AssertionError("timed out waiting to release blocked commit")
            return super().commit_effect(plan, ctx)

    sink = _BlockingSink(target)

    def run_holder() -> None:
        try:
            SinkEffectCoordinator(
                factory=factory,
                worker_id="lease-holder",
                lease_ttl=lease_ttl,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)
        except BaseException as exc:
            holder_errors.append(exc)

    holder = threading.Thread(target=run_holder, name="lease-holder")
    holder.start()
    try:
        assert commit_entered.wait(timeout=60), "holder never reached external commit"
        assert heartbeat_observed.wait(timeout=60), "holder did not heartbeat its execution lease"
        with pytest.raises(SinkEffectLeaseHeld, match="live lease"):
            SinkEffectCoordinator(
                factory=make_factory(db),
                worker_id="lease-waiter",
                lease_ttl=lease_ttl,
                poll_interval=0.05,
                coordination_token=leader_token_for(db, run_id),
            ).execute_with_lease_wait(request, sink)
        assert target.publication_count == 0
    finally:
        release_commit.set()
        holder.join(timeout=60)
    try:
        assert not holder.is_alive()
        assert holder_errors == []
        assert target.publication_count == 1
        (effect,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert effect.state is SinkEffectState.FINALIZED
        assert effect.publication_performed is True
        assert effect.effect_id == target.effect_id
        (artifact,) = factory.execution.get_artifacts(run_id)
        assert artifact.artifact_id == effect.artifact_id
        assert artifact.sink_effect_id == effect.effect_id
    finally:
        db.close()


def test_concurrent_preparation_claim_loser_enters_shared_wait_and_reuses_winner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    request = _execution_request(run_id, sink_id, members)
    target = DuplicateObservableTarget()
    inspection_entered = threading.Event()
    release_inspection = threading.Event()
    claim_barrier = threading.Barrier(2)

    class _BlockingInspectionSink(DuplicateObservableSink):
        def inspect_effect(
            self,
            request: SinkEffectInspectionRequest,
            ctx: RestrictedSinkEffectContext,
        ) -> SinkEffectInspection:
            inspection_entered.set()
            if not release_inspection.wait(timeout=90):
                raise AssertionError("timed out waiting to release inspection")
            return super().inspect_effect(request, ctx)

    sink = _BlockingInspectionSink(target)
    original_claim = SinkEffectLifecycle.claim_preparation

    def synchronized_claim(
        lifecycle: SinkEffectLifecycle,
        effect_id: str,
        *,
        owner: str,
        ttl: timedelta,
        coordination_token: CoordinationToken,
    ) -> SinkEffectLease:
        claim_barrier.wait(timeout=60)
        return original_claim(lifecycle, effect_id, owner=owner, ttl=ttl, coordination_token=coordination_token)

    monkeypatch.setattr(SinkEffectLifecycle, "claim_preparation", synchronized_claim)
    results: list[SinkEffectFinalizationResult] = []
    errors: list[BaseException] = []
    # One seat read, bound before the workers start: both act for the same
    # leader (ADR-048 — the token is a parameter, not a per-thread mint), and
    # reading it inside the threads would race the repository's construction
    # pragma probe rather than the contention this test is about.
    coordination_token = leader_token_for(db, run_id)

    def execute(worker_id: str) -> None:
        try:
            results.append(
                SinkEffectCoordinator(
                    factory=make_factory(db),
                    worker_id=worker_id,
                    poll_interval=0.01,
                    coordination_token=coordination_token,
                ).execute_with_lease_wait(request, sink)
            )
        except BaseException as exc:
            errors.append(exc)

    workers = [
        threading.Thread(target=execute, args=("worker-a",)),
        threading.Thread(target=execute, args=("worker-b",)),
    ]
    for worker in workers:
        worker.start()
    try:
        assert inspection_entered.wait(timeout=60), "claim winner never reached inspection"
        release_inspection.set()
        for worker in workers:
            worker.join(timeout=60)

        assert all(not worker.is_alive() for worker in workers)
        assert errors == []
        assert len(results) == 2
        assert {result.effect.effect_id for result in results} == {results[0].effect.effect_id}
        assert {result.artifact.artifact_id for result in results} == {results[0].artifact.artifact_id}
        assert target.publication_count == 1
        (effect,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert effect.state is SinkEffectState.FINALIZED
        assert effect.effect_id == results[0].effect.effect_id
    finally:
        release_inspection.set()
        for worker in workers:
            worker.join(timeout=5)
        db.close()


def test_concurrent_execution_lease_acquire_loser_enters_shared_wait_and_reuses_winner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    request = _execution_request(run_id, sink_id, members)
    target = DuplicateObservableTarget()
    reconcile_entered = threading.Event()
    release_reconcile = threading.Event()
    acquire_barrier = threading.Barrier(2)

    class _BlockingReconcileSink(DuplicateObservableSink):
        def reconcile_effect(
            self,
            plan: SinkEffectPlan,
            ctx: RestrictedSinkEffectContext,
        ) -> SinkEffectReconcileResult:
            reconcile_entered.set()
            if not release_reconcile.wait(timeout=90):
                raise AssertionError("timed out waiting to release reconciliation")
            return super().reconcile_effect(plan, ctx)

    sink = _BlockingReconcileSink(target)
    setup = SinkEffectCoordinator(factory=factory, worker_id="setup-worker", coordination_token=leader_token_for(db, run_id))
    setup._persist_pipeline_member_payloads(request.effect_input)
    reserved = factory.execution.sink_effects.reserve(
        request.reservation, coordination_token=leader_coordination_token(factory, run_id)
    ).new_effect
    assert reserved is not None
    setup._prepare(reserved, request, sink, setup._context(reserved), coordination_token=leader_token_for(db, run_id))
    prepared = factory.execution.sink_effects.get_effect(reserved.effect_id)
    assert prepared is not None and prepared.state is SinkEffectState.PREPARED

    original_acquire = SinkEffectLifecycle.acquire_lease

    def synchronized_acquire(
        lifecycle: SinkEffectLifecycle,
        effect_id: str,
        *,
        owner: str,
        ttl: timedelta,
        coordination_token: CoordinationToken,
    ) -> SinkEffectLease:
        acquire_barrier.wait(timeout=60)
        return original_acquire(lifecycle, effect_id, owner=owner, ttl=ttl, coordination_token=coordination_token)

    monkeypatch.setattr(SinkEffectLifecycle, "acquire_lease", synchronized_acquire)
    results: list[SinkEffectFinalizationResult] = []
    errors: list[BaseException] = []
    # One seat read, bound before the workers start: both act for the same
    # leader (ADR-048 — the token is a parameter, not a per-thread mint), and
    # reading it inside the threads would race the repository's construction
    # pragma probe rather than the contention this test is about.
    coordination_token = leader_token_for(db, run_id)

    def execute(worker_id: str) -> None:
        try:
            results.append(
                SinkEffectCoordinator(
                    factory=make_factory(db),
                    worker_id=worker_id,
                    poll_interval=0.01,
                    coordination_token=coordination_token,
                ).execute_with_lease_wait(request, sink)
            )
        except BaseException as exc:
            errors.append(exc)

    workers = [
        threading.Thread(target=execute, args=("worker-a",)),
        threading.Thread(target=execute, args=("worker-b",)),
    ]
    for worker in workers:
        worker.start()
    try:
        assert reconcile_entered.wait(timeout=60), "lease winner never reached reconciliation"
        release_reconcile.set()
        for worker in workers:
            worker.join(timeout=60)

        assert all(not worker.is_alive() for worker in workers)
        assert errors == []
        assert len(results) == 2
        assert {result.effect.effect_id for result in results} == {results[0].effect.effect_id}
        assert {result.artifact.artifact_id for result in results} == {results[0].artifact.artifact_id}
        assert target.publication_count == 1
        (effect,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert effect.state is SinkEffectState.FINALIZED
        assert effect.effect_id == results[0].effect.effect_id
    finally:
        release_reconcile.set()
        for worker in workers:
            worker.join(timeout=5)
        db.close()


def test_concurrent_expired_takeover_loser_waits_for_single_reclaim_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two expired-lease waiters race; the loser adopts the reclaim winner."""
    from tests.fixtures.landscape import make_factory

    lease_ttl = timedelta(seconds=2)
    db, factory, request, _sink, target, clock = _held_effect(monkeypatch, lease_ttl=lease_ttl)
    clock.advance(lease_ttl.total_seconds() + 0.01)
    # The held lease lapses on the Landscape database clock (ADR-047), which
    # the mock clock cannot move.
    (held,) = factory.execution.sink_effects.get_effects_for_run(request.reservation.run_id)
    expire_sink_effect_lease(db.engine, held.effect_id)
    takeover_barrier = threading.Barrier(2)
    reconcile_entered = threading.Event()
    release_reconcile = threading.Event()

    class _BlockingReconcileSink(DuplicateObservableSink):
        def reconcile_effect(
            self,
            plan: SinkEffectPlan,
            ctx: RestrictedSinkEffectContext,
        ) -> SinkEffectReconcileResult:
            reconcile_entered.set()
            if not release_reconcile.wait(timeout=90):
                raise AssertionError("timed out waiting to release takeover reconciliation")
            return super().reconcile_effect(plan, ctx)

    sink = _BlockingReconcileSink(target)
    original_takeover = SinkEffectLifecycle.takeover_expired

    def synchronized_takeover(
        lifecycle: SinkEffectLifecycle,
        effect_id: str,
        *,
        owner: str,
        ttl: timedelta,
        coordination_token: CoordinationToken,
    ) -> SinkEffectLease:
        takeover_barrier.wait(timeout=60)
        return original_takeover(lifecycle, effect_id, owner=owner, ttl=ttl, coordination_token=coordination_token)

    monkeypatch.setattr(SinkEffectLifecycle, "takeover_expired", synchronized_takeover)
    results: list[SinkEffectFinalizationResult] = []
    errors: list[BaseException] = []
    # One seat read, bound before the workers start: both act for the same
    # leader (ADR-048 — the token is a parameter, not a per-thread mint), and
    # reading it inside the threads would race the repository's construction
    # pragma probe rather than the takeover this test is about.
    coordination_token = leader_token_for(db, held.run_id)

    def execute(worker_id: str) -> None:
        try:
            results.append(
                SinkEffectCoordinator(
                    factory=make_factory(db),
                    worker_id=worker_id,
                    lease_ttl=lease_ttl,
                    clock=clock,
                    poll_interval=0.01,
                    coordination_token=coordination_token,
                ).execute_with_lease_wait(request, sink)
            )
        except BaseException as exc:
            errors.append(exc)

    workers = [
        threading.Thread(target=execute, args=("takeover-a",)),
        threading.Thread(target=execute, args=("takeover-b",)),
    ]
    for worker in workers:
        worker.start()
    try:
        assert reconcile_entered.wait(timeout=60), "takeover winner never reached reconciliation"
        release_reconcile.set()
        for worker in workers:
            worker.join(timeout=60)

        assert all(not worker.is_alive() for worker in workers)
        assert errors == []
        assert len(results) == 2
        assert {result.effect.effect_id for result in results} == {results[0].effect.effect_id}
        assert {result.artifact.artifact_id for result in results} == {results[0].artifact.artifact_id}
        assert target.publication_count == 1
        (effect,) = factory.execution.sink_effects.get_effects_for_run(request.reservation.run_id)
        assert effect.state is SinkEffectState.FINALIZED
        assert effect.publication_performed is True
        assert effect.effect_id == results[0].effect.effect_id
        (artifact,) = factory.execution.get_artifacts(request.reservation.run_id)
        assert artifact.artifact_id == effect.artifact_id
        assert artifact.sink_effect_id == effect.effect_id
    finally:
        release_reconcile.set()
        for worker in workers:
            worker.join(timeout=5)
        db.close()


def test_heartbeat_failure_after_last_inflight_check_fails_the_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A heartbeat failure captured after the final refresh_and_check must
    surface from execute(), never ride out inside the stopped thread as a
    clean success: authority was in doubt during the finalize window."""
    from elspeth.engine.executors import sink_effects as sink_effects_module
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    request = _execution_request(run_id, sink_id, members)
    target = DuplicateObservableTarget()
    sink = DuplicateObservableSink(target)

    heartbeats: list[sink_effects_module._SinkEffectLeaseHeartbeat] = []
    original_init = sink_effects_module._SinkEffectLeaseHeartbeat.__init__

    def recording_init(self: sink_effects_module._SinkEffectLeaseHeartbeat, **kwargs: object) -> None:
        original_init(self, **kwargs)  # type: ignore[arg-type]
        heartbeats.append(self)

    monkeypatch.setattr(sink_effects_module._SinkEffectLeaseHeartbeat, "__init__", recording_init)

    def store_late_heartbeat_failure(seam: SinkEffectExecutionSeam) -> None:
        # AFTER_FINALIZE_BEFORE_RESPONSE is past the last foreground
        # refresh_and_check: simulate the background thread capturing a
        # failure in exactly that window.
        if seam is SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE and heartbeats:
            execution_heartbeat = heartbeats[-1]
            execution_heartbeat._error = LandscapeRecordError("execution lease heartbeat lost authority")
            execution_heartbeat._failed_event.set()

    try:
        with pytest.raises(LandscapeRecordError, match="execution lease heartbeat lost authority"):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="late-heartbeat-holder",
                lease_ttl=timedelta(seconds=30),
                fault_hook=store_late_heartbeat_failure,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)
    finally:
        db.close()


@pytest.mark.parametrize("seam", [SinkEffectExecutionSeam.AFTER_INSPECTION, SinkEffectExecutionSeam.BEFORE_EFFECT])
@pytest.mark.parametrize("stored", ["a_finding", "no_answer", "nothing"])
def test_a_finding_of_the_lease_renewal_leaves_in_place_of_the_error_that_ends_its_work(
    monkeypatch: pytest.MonkeyPatch, seam: SinkEffectExecutionSeam, stored: str
) -> None:
    """What the renewal thread stored is on no chain of the error that ends the work it covered."""
    from elspeth.engine.executors import sink_effects as sink_effects_module
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    request = _execution_request(run_id, sink_id, members)
    sink = DuplicateObservableSink(DuplicateObservableTarget())

    heartbeats: list[sink_effects_module._SinkEffectLeaseHeartbeat] = []
    start = sink_effects_module._SinkEffectLeaseHeartbeat.start

    def remember_and_start(heartbeat: sink_effects_module._SinkEffectLeaseHeartbeat) -> None:
        heartbeats.append(heartbeat)
        start(heartbeat)

    monkeypatch.setattr(sink_effects_module._SinkEffectLeaseHeartbeat, "start", remember_and_start)
    finding = LandscapeRecordError("the lease's record is damaged")
    ending = SQLiteBeginBusy("the next statement got no answer")

    def the_renewal_stores_and_the_work_ends(reached: SinkEffectExecutionSeam) -> None:
        if reached is not seam:
            return
        if stored != "nothing":
            heartbeats[-1]._error = finding if stored == "a_finding" else SQLiteBeginBusy("the renewal got no answer")
            heartbeats[-1]._failed_event.set()
        raise ending

    expected = finding if stored == "a_finding" else ending
    try:
        with pytest.raises(type(expected)) as raised:
            SinkEffectCoordinator(
                factory=factory,
                worker_id="holder",
                lease_ttl=timedelta(seconds=30),
                fault_hook=the_renewal_stores_and_the_work_ends,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)
    finally:
        db.close()

    assert raised.value is expected
    assert len(heartbeats) >= 1
    if stored == "a_finding":
        assert finding.__context__ is ending


def _a_sink_write_ends(
    monkeypatch: pytest.MonkeyPatch, *, its_renewal_stores: BaseException, its_work_ends_with: BaseException, leaves: BaseException
) -> None:
    """Run one sink write whose lease renewal stores a finding and whose work then ends with an error. One of them leaves."""
    from elspeth.engine.executors import sink_effects as sink_effects_module
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    heartbeats: list[sink_effects_module._SinkEffectLeaseHeartbeat] = []
    start = sink_effects_module._SinkEffectLeaseHeartbeat.start

    def remember_and_start(heartbeat: sink_effects_module._SinkEffectLeaseHeartbeat) -> None:
        heartbeats.append(heartbeat)
        start(heartbeat)

    monkeypatch.setattr(sink_effects_module._SinkEffectLeaseHeartbeat, "start", remember_and_start)

    def the_renewal_stores_and_the_work_ends(reached: SinkEffectExecutionSeam) -> None:
        if reached is SinkEffectExecutionSeam.BEFORE_EFFECT:
            heartbeats[-1]._error = its_renewal_stores
            heartbeats[-1]._failed_event.set()
            raise its_work_ends_with

    try:
        with pytest.raises(type(leaves)) as raised:
            SinkEffectCoordinator(
                factory=factory,
                worker_id="holder",
                lease_ttl=timedelta(seconds=30),
                fault_hook=the_renewal_stores_and_the_work_ends,
                coordination_token=leader_token_for(db, run_id),
            ).execute(_execution_request(run_id, sink_id, members), DuplicateObservableSink(DuplicateObservableTarget()))
    finally:
        db.close()
    assert raised.value is leaves


def test_a_tier_1_error_that_ends_the_work_is_not_replaced_by_the_renewals_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    finding = LandscapeRecordError("the lease's record is damaged")
    ending = AuditIntegrityError("the work found its own record damaged")

    _a_sink_write_ends(monkeypatch, its_renewal_stores=finding, its_work_ends_with=ending, leaves=ending)

    assert finding.__context__ is None


def test_a_finding_with_a_context_of_its_own_keeps_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The renewal's finding was raised while another error was handled. That error stays its context."""
    why_the_renewal_failed = OSError("the store did not answer the renewal")
    finding = LandscapeRecordError("the lease's record is damaged")
    finding.__context__ = why_the_renewal_failed
    ending = SQLiteBeginBusy("the next statement got no answer")

    _a_sink_write_ends(monkeypatch, its_renewal_stores=finding, its_work_ends_with=ending, leaves=finding)

    assert (finding.__cause__, finding.__context__) == (None, why_the_renewal_failed)
    assert finding.__notes__ == ["The work that this lease renewal covered had ended with SQLiteBeginBusy."]


def test_execution_heartbeat_retires_before_its_own_successful_finalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A beat scheduled behind the coordinator's own finalize is not stale authority."""
    from elspeth.core.landscape.execution.sink_effects import SinkEffectRepository
    from elspeth.engine.executors import sink_effects as sink_effects_module
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    request = _execution_request(run_id, sink_id, members)
    target = DuplicateObservableTarget()
    sink = DuplicateObservableSink(target)
    finalized = threading.Event()
    execution_heartbeat_ready = threading.Event()
    heartbeat_count = 0

    def heartbeat_only_after_finalize(
        self: sink_effects_module._SinkEffectLeaseHeartbeat,
        coordination_token: CoordinationToken,
    ) -> None:
        nonlocal heartbeat_count
        heartbeat_count += 1
        if heartbeat_count == 1:
            # Preparation has its own heartbeat and already retires before the
            # RESERVED -> PREPARED transition. Preserve that production shape.
            self._stop_event.wait(timeout=5)
            return

        execution_heartbeat_ready.set()
        while not finalized.is_set():
            if self._stop_event.wait(timeout=0.001) and not finalized.is_set():
                return
        try:
            self._effects.heartbeat_lease(
                self._claim.effect_id,
                owner=self._claim.owner,
                generation=self._claim.generation,
                ttl=self._ttl,
                coordination_token=coordination_token,
            )
        except BaseException as exc:
            self._error = exc
            self._failed_event.set()

    monkeypatch.setattr(
        sink_effects_module._SinkEffectLeaseHeartbeat,
        "_run",
        heartbeat_only_after_finalize,
    )
    original_finalize = SinkEffectRepository.finalize

    def finalize_then_release_heartbeat(
        repository: SinkEffectRepository,
        finalize_request: SinkEffectFinalizeRequest,
        *,
        coordination_token: CoordinationToken,
    ) -> SinkEffectFinalizationResult:
        assert execution_heartbeat_ready.wait(timeout=60), "execution heartbeat never started"
        result = original_finalize(repository, finalize_request, coordination_token=coordination_token)
        finalized.set()
        return result

    monkeypatch.setattr(SinkEffectRepository, "finalize", finalize_then_release_heartbeat)

    try:
        result = SinkEffectCoordinator(
            factory=factory,
            worker_id="self-finalizing-heartbeat-holder",
            lease_ttl=timedelta(seconds=30),
            coordination_token=leader_token_for(db, run_id),
        ).execute(request, sink)

        assert result.effect.state is SinkEffectState.FINALIZED
        assert target.publication_count == 1
    finally:
        finalized.set()
        db.close()


def test_peer_takeover_after_heartbeat_retirement_fences_finalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retiring the renewer never turns the terminal CAS into an authority gap."""
    from elspeth.core.landscape.execution import sink_effect_finalization
    from elspeth.engine.executors import sink_effects as sink_effects_module
    from tests.fixtures.landscape import make_factory, make_landscape_db

    db = make_landscape_db()
    factory = make_factory(db)
    run_id, sink_id, members = _pipeline_members(factory, 1)
    request = _execution_request(run_id, sink_id, members)
    target = DuplicateObservableTarget()
    sink = DuplicateObservableSink(target)
    lease_ttl = timedelta(seconds=2)
    clock = MockClock(start=datetime.now(UTC).timestamp())
    monkeypatch.setattr(sink_effect_lifecycle, "now", clock.now_utc)
    monkeypatch.setattr(sink_effect_finalization, "now", clock.now_utc)
    original_stop = sink_effects_module._SinkEffectLeaseHeartbeat.stop
    rival_claims: list[SinkEffectLease] = []
    # Read once here, not inside the retirement hook: the hook runs while the
    # heartbeat thread is being retired, and a seat read there would race the
    # repository's construction pragma probe.
    coordination_token = leader_token_for(db, run_id)

    def stop_then_install_rival(
        heartbeat: sink_effects_module._SinkEffectLeaseHeartbeat,
    ) -> None:
        original_stop(heartbeat)
        effect = heartbeat._effects.get_effect(heartbeat._claim.effect_id)
        if effect is None or effect.state is not SinkEffectState.IN_FLIGHT or rival_claims:
            return
        clock.advance(lease_ttl.total_seconds() + 0.01)
        # The retiring holder's lease lapses on the Landscape database clock
        # (ADR-047), which the mock clock cannot move.
        expire_sink_effect_lease(db.engine, heartbeat._claim.effect_id)
        rival_claims.append(
            heartbeat._effects.takeover_expired(
                heartbeat._claim.effect_id,
                owner="terminal-rival",
                ttl=lease_ttl,
                coordination_token=coordination_token,
            )
        )

    monkeypatch.setattr(
        sink_effects_module._SinkEffectLeaseHeartbeat,
        "stop",
        stop_then_install_rival,
    )

    try:
        with pytest.raises(LandscapeRecordError, match="stale owner or generation"):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="retiring-heartbeat-holder",
                lease_ttl=lease_ttl,
                clock=clock,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)

        assert len(rival_claims) == 1
        (effect,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert effect.state is SinkEffectState.IN_FLIGHT
        assert (effect.lease_owner, effect.generation) == (
            rival_claims[0].owner,
            rival_claims[0].generation,
        )
        assert target.publication_count == 1
        assert not factory.execution.get_artifacts(run_id)
    finally:
        db.close()
