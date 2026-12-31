"""A deadline completion refusal propagates without replaying adapter effects."""

from __future__ import annotations

from datetime import UTC, timedelta
from threading import Event
from unittest.mock import patch

import pytest

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.sink_effects import SinkEffectAttemptAction, SinkEffectAttemptState, SinkEffectLease
from elspeth.core.landscape.database import SQLiteBeginBusy
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.lease_deadlines import LeaseDeadlineExpiredError
from elspeth.engine.clock import MockClock
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, _SinkEffectLeaseHeartbeat
from tests.fixtures.landscape import expire_sink_effect_lease, leader_coordination_token, make_factory, make_landscape_db
from tests.unit.core.landscape.test_sink_effect_lifecycle import _claim, _reserved
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_members
from tests.unit.engine.test_sink_effect_executor import _CumulativeObservableSink, _CumulativeTarget, _execution_request


@pytest.mark.parametrize("outcome", ["live", "background", "final_refresh", "expired", "expires_under_lock"])
def test_unanswered_renewal_requires_a_live_lease_to_retry(outcome: str) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        effect = _reserved(factory)
        claim = _claim(factory, effect.effect_id, run_id=effect.run_id)
        token = leader_coordination_token(factory, effect.run_id)
        repo = factory.execution.sink_effects
        renewed = Event()
        heartbeat = _SinkEffectLeaseHeartbeat(effects=repo, claim=claim, ttl=timedelta(minutes=5), coordination_token=token)
        renew = repo.heartbeat_lease
        unanswered = SQLiteBeginBusy("no answer")

        def beat(
            effect_id: str, *, owner: str, generation: int, ttl: timedelta, coordination_token: CoordinationToken, retry: bool = False
        ) -> SinkEffectLease:
            if not retry:
                if outcome == "expired":
                    expire_sink_effect_lease(db.engine, effect_id)
                raise unanswered
            if outcome == "expires_under_lock":
                expire_sink_effect_lease(db.engine, effect_id)
            result = renew(effect_id, owner=owner, generation=generation, ttl=ttl, coordination_token=coordination_token, retry=retry)
            renewed.set()
            return result

        with patch.object(repo, "heartbeat_lease", side_effect=beat) as calls:
            if outcome in {"live", "final_refresh", "background"}:
                if outcome == "final_refresh":
                    heartbeat.start()
                    heartbeat.stop()
                if outcome == "background":
                    heartbeat._interval_seconds = 0.01
                    heartbeat.start()
                    try:
                        assert renewed.wait(60)
                    finally:
                        heartbeat.stop()
                    heartbeat.check_and_raise()
                else:
                    heartbeat.refresh_and_check(coordination_token=token)
                stored = repo.get_effect(effect.effect_id)
                assert stored is not None and stored.lease_expires_at is not None
                assert stored.lease_expires_at.replace(tzinfo=UTC) > claim.expires_at
                assert calls.call_count >= 2
            elif outcome == "expires_under_lock":
                with pytest.raises(LandscapeRecordError, match="stale owner or generation"):
                    heartbeat.refresh_and_check(coordination_token=token)
            else:
                with pytest.raises(SQLiteBeginBusy) as caught:
                    heartbeat.refresh_and_check(coordination_token=token)
                assert caught.value is unanswered and calls.call_count == 1
    finally:
        db.close()


@pytest.mark.parametrize("outcome", ["recovers", "expires", "read_overruns", "read_refused"])
def test_unanswered_lease_read_uses_only_time_left_since_last_confirmed_renewal(outcome: str) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        effect = _reserved(factory)
        claim = _claim(factory, effect.effect_id, run_id=effect.run_id)
        token = leader_coordination_token(factory, effect.run_id)
        repo = factory.execution.sink_effects
        clock = MockClock()
        with patch("elspeth.engine.executors.sink_effects.time", clock):
            heartbeat = _SinkEffectLeaseHeartbeat(effects=repo, claim=claim, ttl=timedelta(seconds=30), coordination_token=token)
            clock.advance(20)
            heartbeat.refresh_and_check(coordination_token=token)
            clock.advance(29.88)

            def read(_effect_id: str) -> float:
                if outcome == "read_refused":
                    raise LandscapeRecordError("damaged lease")
                if outcome == "read_overruns":
                    clock.advance(1)
                raise SQLiteBeginBusy("read unanswered")

            def wait(delay: float) -> None:
                clock.advance(delay)
                assert clock.monotonic() <= 50

            with (
                patch.object(heartbeat.failure_event, "wait", side_effect=wait),
                patch.object(repo, "lease_validity_seconds", side_effect=read),
                patch.object(repo, "heartbeat_lease", side_effect=SQLiteBeginBusy("renewal unanswered")) as renew,
            ):
                if outcome == "recovers":
                    renew.side_effect = [SQLiteBeginBusy("renewal unanswered"), claim]
                    heartbeat.refresh_and_check(coordination_token=token)
                    assert [call.kwargs["retry"] for call in renew.call_args_list] == [False, True]
                elif outcome == "read_refused":
                    with pytest.raises(LandscapeRecordError, match="damaged lease"):
                        heartbeat.refresh_and_check(coordination_token=token)
                    renew.assert_called_once()
                else:
                    with pytest.raises(SQLiteBeginBusy):
                        heartbeat.refresh_and_check(coordination_token=token)
                    assert renew.call_count == (1 if outcome == "read_overruns" else 3)
                    if outcome == "expires":
                        assert clock.monotonic() == 50
    finally:
        db.close()


def test_background_heartbeat_latches_original_completion_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        effect = _reserved(factory)
        claim = _claim(factory, effect.effect_id, run_id=effect.run_id)
        token = leader_coordination_token(factory, effect.run_id)
        failure = LeaseDeadlineExpiredError("effect renewal reserve consumed")
        beats = 0

        def refuse(
            effect_id: str, *, owner: str, generation: int, ttl: timedelta, coordination_token: CoordinationToken, retry: bool
        ) -> SinkEffectLease:
            nonlocal beats
            assert not retry
            assert (effect_id, owner, generation, coordination_token) == (claim.effect_id, claim.owner, claim.generation, token)
            beats += 1
            raise failure

        monkeypatch.setattr(factory.execution.sink_effects, "heartbeat_lease", refuse)
        heartbeat = _SinkEffectLeaseHeartbeat(
            effects=factory.execution.sink_effects, claim=claim, ttl=timedelta(milliseconds=30), coordination_token=token
        )
        heartbeat.start()
        try:
            assert heartbeat._failed_event.wait(60)
            with pytest.raises(LeaseDeadlineExpiredError) as caught:
                heartbeat.refresh_and_check(coordination_token=token)
            assert caught.value is failure
        finally:
            heartbeat.stop()
        assert beats == 1
    finally:
        db.close()


@pytest.mark.parametrize("wait_for_lease", (False, True))
def test_timeout_after_publication_is_preserved_without_retry(monkeypatch: pytest.MonkeyPatch, wait_for_lease: bool) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        request = _execution_request(run_id, sink_id, members)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        failure = LeaseDeadlineExpiredError("post-publication renewal reserve consumed")
        original_heartbeat = factory.execution.sink_effects.heartbeat_lease

        def heartbeat(
            effect_id: str, *, owner: str, generation: int, ttl: timedelta, coordination_token: CoordinationToken, retry: bool
        ) -> SinkEffectLease:
            if target.published_rows:
                raise failure
            return original_heartbeat(
                effect_id, owner=owner, generation=generation, ttl=ttl, coordination_token=coordination_token, retry=retry
            )

        monkeypatch.setattr(factory.execution.sink_effects, "heartbeat_lease", heartbeat)
        coordinator = SinkEffectCoordinator(
            factory=factory,
            worker_id="worker-a",
            lease_ttl=timedelta(seconds=30),
            coordination_token=leader_coordination_token(factory, run_id),
        )
        with pytest.raises(LeaseDeadlineExpiredError) as caught:
            if wait_for_lease:
                coordinator.execute_with_lease_wait(request, sink)
            else:
                coordinator.execute(request, sink)
        assert caught.value is failure
        assert sink.commit_calls == 1
        assert target.published_rows == [[{"ordinal": 0}]]
        assert target.effect_id is not None
        commits = tuple(
            attempt
            for attempt in factory.execution.sink_effects.get_attempts(target.effect_id)
            if attempt.action is SinkEffectAttemptAction.COMMIT
        )
        assert len(commits) == 1
        assert commits[0].state is SinkEffectAttemptState.RESPONSE_LOST
    finally:
        db.close()
