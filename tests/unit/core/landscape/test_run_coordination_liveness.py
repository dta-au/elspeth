"""Slice-4 liveness tests: heartbeat thread, snapshot latch, eviction (ADR-030 §A).

Focused on the INTERACTION between the repository verbs and the heartbeat
thread; the exhaustive thread-only unit coverage lives in
``tests/unit/engine/orchestrator/test_run_heartbeat_thread.py`` and the
repository-only coverage lives in
``tests/unit/core/landscape/test_run_coordination_repository.py``.

Tests:

2a. ``test_leader_heartbeat_beats_seat_and_worker_row_in_one_transaction`` —
    a leader beat advances BOTH rows (verify against the actual DB rows) and
    returns a snapshot with ``seat_live=True``, ``worker_active=True``,
    correct epoch.  Companion: follower beat advances only its own row.

2b. ``test_heartbeat_busy_is_liveness_unknown_never_evicts`` — the heartbeat
    thread receives a HeartbeatUnansweredError; the latch stays False; the
    thread is still alive; check_and_raise does NOT raise.

2c. ``test_heartbeat_degraded_event_after_k_consecutive_busy_failures`` —
    after k=3 consecutive unanswered ticks the thread calls
    ``record_heartbeat_degraded`` with consecutive_busy_failures=3 written
    to a FRESH connection into the real DB; the event is best-effort (an
    unwritable degraded event never raises).

2d. ``test_leader_observes_foreign_seat_latches_fatal`` — a snapshot whose
    ``leader_worker_id`` differs from our worker_id (seat taken) sets the
    coordination-lost latch independently of the per-verb fences;
    ``check_and_raise`` raises ``RunWorkerEvictedError`` with correct
    worker_id + run_id.
"""

from __future__ import annotations

import json
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from sqlalchemy import create_engine, event, insert, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

from elspeth.contracts.coordination import (
    DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    CoordinationSnapshot,
    WorkerMembershipLost,
    WorkerMembershipToken,
    mint_worker_id,
)
from elspeth.contracts.errors import AuditIntegrityError, HeartbeatUnansweredError, RunWorkerEvictedError
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import metadata, run_coordination_events_table, run_coordination_table, run_workers_table, runs_table
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import assert_stamped_between, landscape_database_now, member_token_for
from tests.helpers.run_coordination import register_run_leader

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RUN_ID = "run-liveness-unit"
NOW = datetime(2026, 6, 13, 10, 0, 0, tzinfo=UTC)
WINDOW = DEFAULT_RUN_LIVENESS_WINDOW_SECONDS  # 80 s


# ---------------------------------------------------------------------------
# Infrastructure
# ---------------------------------------------------------------------------


def _make_engine() -> Tier1Engine:
    engine = create_engine("sqlite:///:memory:", echo=False)
    LandscapeDB._configure_sqlite(engine)
    LandscapeDB._verify_sqlite_pragmas(engine, "sqlite:///:memory:")
    metadata.create_all(engine)
    return Tier1Engine(engine)


def _seed_run(engine: Tier1Engine, *, run_id: str = RUN_ID, status: str = "running") -> None:
    with engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id=run_id,
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                started_at=NOW,
                config_hash=fake_sha256("config"),
                settings_json="{}",
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="v1",
                status=status,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        )


def _seat_row(engine: Tier1Engine, run_id: str = RUN_ID) -> dict[str, object]:
    with engine.connect() as conn:
        row = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == run_id)).mappings().one()
    return dict(row)


def _worker_row(engine: Tier1Engine, worker_id: str) -> dict[str, object]:
    with engine.connect() as conn:
        row = conn.execute(select(run_workers_table).where(run_workers_table.c.worker_id == worker_id)).mappings().one()
    return dict(row)


def _coordination_events(engine: Tier1Engine, event_type: str, run_id: str = RUN_ID) -> list[dict[str, object]]:
    with engine.connect() as conn:
        rows = (
            conn.execute(
                select(run_coordination_events_table)
                .where(run_coordination_events_table.c.run_id == run_id)
                .where(run_coordination_events_table.c.event_type == event_type)
                .order_by(run_coordination_events_table.c.seq)
            )
            .mappings()
            .all()
        )
    return [dict(r) for r in rows]


def _age_deadlines(engine: Tier1Engine, leader_id: str, *, remaining: timedelta, run_id: str = RUN_ID) -> None:
    """Rewrite the seat's and the leader row's deadlines to database time + ``remaining``.

    Stands in for wall clock elapsing inside the liveness window: the next
    beat must move both deadlines back out to database time + WINDOW.
    """
    with engine.begin() as conn:
        aged = read_landscape_transaction_time(conn) + remaining
        conn.execute(
            update(run_coordination_table).where(run_coordination_table.c.run_id == run_id).values(leader_heartbeat_expires_at=aged)
        )
        conn.execute(update(run_workers_table).where(run_workers_table.c.worker_id == leader_id).values(heartbeat_expires_at=aged))


# ---------------------------------------------------------------------------
# Stub repo for thread tests that need controlled side-effects
# ---------------------------------------------------------------------------


class _StubRepo:
    """Minimal typed stub — avoids unspecced MagicMock to keep mock baseline clean."""

    def __init__(self) -> None:
        self.side_effects: list[CoordinationSnapshot | WorkerMembershipLost | Exception] = []
        self.worker_heartbeat_calls: list[dict[str, object]] = []
        self.degraded_calls: list[dict[str, object]] = []
        self.degraded_raise: Exception | None = None

    def worker_heartbeat(
        self, *, member_token: WorkerMembershipToken, window_seconds: float
    ) -> CoordinationSnapshot | WorkerMembershipLost:
        self.worker_heartbeat_calls.append({"worker_id": member_token.worker_id, "window_seconds": window_seconds})
        if not self.side_effects:
            raise AssertionError("_StubRepo: no more side_effects configured")
        result = self.side_effects.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def record_heartbeat_degraded(self, *, member_token: WorkerMembershipToken, failures: int, now: datetime) -> None:
        self.degraded_calls.append({"member_token": member_token, "failures": failures})
        if self.degraded_raise is not None:
            raise self.degraded_raise


# ---------------------------------------------------------------------------
# 2a — repository: leader beats BOTH rows; follower beats only its own
# ---------------------------------------------------------------------------


class TestLeaderHeartbeatBeatsBothRows:
    """§A.3 :126 — worker-fresher-than-seat impossibility pinned at the DB layer."""

    def test_leader_heartbeat_beats_seat_and_worker_row_in_one_transaction(self) -> None:
        """A leader beat advances both the run_coordination seat expiry AND the
        run_workers row expiry, and the returned snapshot carries seat_live=True,
        worker_active=True, correct epoch.

        Pins run_coordination_repository.py :739-747 (the leader-role BOTH-rows
        branch) and design §A.3:126.
        """
        engine = _make_engine()
        repo = RunCoordinationRepository(engine)
        _seed_run(engine)

        leader_id = mint_worker_id(RUN_ID)
        register_run_leader(repo, run_id=RUN_ID, worker_id=leader_id, window_seconds=WINDOW)
        # The registration stamped database time + WINDOW; age both deadlines
        # (as 15 s of wall clock would) so the beat's refresh is observable.
        _age_deadlines(engine, leader_id, remaining=timedelta(seconds=WINDOW - 15))

        seat_before = _seat_row(engine)
        worker_before = _worker_row(engine, leader_id)

        # The heartbeat thread's next tick: the beat carries no clock, the
        # deadline is the Landscape database clock + WINDOW (ADR-047).
        before = landscape_database_now(engine)
        snapshot = repo.worker_heartbeat(member_token=member_token_for(engine, worker_id=leader_id), window_seconds=WINDOW)
        after = landscape_database_now(engine)

        # Snapshot fields.
        assert snapshot.worker_active is True
        assert snapshot.seat_live is True
        assert snapshot.leader_worker_id == leader_id
        assert snapshot.leader_epoch == 1

        # Both rows advanced — neither can be fresher than the other.
        seat_after = _seat_row(engine)
        worker_after = _worker_row(engine, leader_id)

        seat_expiry = cast(datetime, seat_after["leader_heartbeat_expires_at"])
        worker_expiry = cast(datetime, worker_after["heartbeat_expires_at"])
        window = timedelta(seconds=WINDOW)
        assert_stamped_between(seat_expiry, start=before, end=after, offset=window)  # seat expiry advances on a leader beat
        assert_stamped_between(worker_expiry, start=before, end=after, offset=window)  # worker row expiry advances on a leader beat
        # Both advanced from the ONE database-time read of the beat's
        # transaction — worker-fresher-than-seat is impossible.
        assert seat_expiry == worker_expiry, "seat and worker expiries are identical: no skew possible"
        # Sanity: both actually moved from before values.
        assert seat_after["leader_heartbeat_expires_at"] != seat_before["leader_heartbeat_expires_at"]
        assert worker_after["heartbeat_expires_at"] != worker_before["heartbeat_expires_at"]

    def test_follower_heartbeat_beats_only_its_own_row(self) -> None:
        """A follower beat advances run_workers but NOT the seat row.

        Design §A.3: only the leader beats the seat.  A follower's beat
        is purely membership-maintenance.
        """
        engine = _make_engine()
        repo = RunCoordinationRepository(engine)
        _seed_run(engine, status="running")

        leader_id = mint_worker_id(RUN_ID)
        register_run_leader(repo, run_id=RUN_ID, worker_id=leader_id, window_seconds=WINDOW)

        follower_id = mint_worker_id(RUN_ID)
        # Seed follower via raw INSERT (no admit_follower — that needs a live
        # seat) with a deadline 15 s of wall clock into its window.
        with engine.begin() as conn:
            conn.execute(
                insert(run_workers_table).values(
                    worker_id=follower_id,
                    run_id=RUN_ID,
                    role="follower",
                    status="active",
                    registered_at=NOW,
                    heartbeat_expires_at=read_landscape_transaction_time(conn) + timedelta(seconds=WINDOW - 15),
                )
            )

        seat_before = _seat_row(engine)
        follower_before = _worker_row(engine, follower_id)
        before = landscape_database_now(engine)
        snapshot = repo.worker_heartbeat(member_token=member_token_for(engine, worker_id=follower_id), window_seconds=WINDOW)
        after = landscape_database_now(engine)

        # Snapshot reports the seat as viewed — leader_worker_id matches but
        # it's not this worker.
        assert snapshot.worker_active is True

        # The seat row is UNCHANGED by a follower beat.
        seat_after = _seat_row(engine)
        assert seat_after["leader_heartbeat_expires_at"] == seat_before["leader_heartbeat_expires_at"], (
            "follower beat must not advance the seat expiry"
        )

        # The follower's own row advanced to database time + WINDOW.
        follower_row = _worker_row(engine, follower_id)
        assert_stamped_between(
            cast(datetime, follower_row["heartbeat_expires_at"]), start=before, end=after, offset=timedelta(seconds=WINDOW)
        )
        assert follower_row["heartbeat_expires_at"] != follower_before["heartbeat_expires_at"]


# ---------------------------------------------------------------------------
# 2b — thread: BUSY = liveness-unknown, never sets latch
# ---------------------------------------------------------------------------


class TestBusyToleranceNeverEvicts:
    """§A.3 :128-129 — an unanswered worker_heartbeat is liveness-UNKNOWN."""

    def test_known_membership_loss_survives_post_refusal_read_failure(self) -> None:
        engine = _make_engine()
        repo = RunCoordinationRepository(engine)
        _seed_run(engine)
        leader = register_run_leader(repo, run_id=RUN_ID, worker_id="leader", window_seconds=WINDOW)
        member = repo.admit_follower(run_id=RUN_ID, worker_id="follower", config_hash=fake_sha256("config"), window_seconds=WINDOW)
        repo.depart_worker(member_token=member)
        refusal_written = False
        attempted_reads: list[str] = []

        def fail_read_after_refusal(
            conn: Connection, cursor: object, statement: str, parameters: object, context: object, executemany: bool
        ) -> None:
            nonlocal refusal_written
            if statement.startswith("INSERT INTO run_coordination_events"):
                refusal_written = True
            elif refusal_written and statement.lstrip().upper().startswith("SELECT"):
                attempted_reads.append(statement)
                raise OperationalError(statement, {}, Exception("post-refusal connection lost"))

        thread = RunHeartbeatThread(repo, member_token=member, answered_beats=AnsweredBeats())
        event.listen(engine, "before_cursor_execute", fail_read_after_refusal)
        try:
            thread._step_beat()
        finally:
            event.remove(engine, "before_cursor_execute", fail_read_after_refusal)

        assert refusal_written, "positive control: the membership fence refused and emitted evidence"
        assert thread.coordination_lost, "known membership loss must latch without a second read"
        with pytest.raises(RunWorkerEvictedError):
            thread.check_and_raise()
        assert attempted_reads == []
        assert _seat_row(engine)["leader_worker_id"] == leader.worker_id

    @pytest.mark.parametrize("verb", ["depart_worker", "worker_heartbeat"])
    def test_unregistered_identity_is_corruption(self, verb: str) -> None:
        engine = _make_engine()
        repo = RunCoordinationRepository(engine)
        _seed_run(engine)
        member = WorkerMembershipToken(run_id=RUN_ID, worker_id="never-registered")
        with pytest.raises(AuditIntegrityError, match="unregistered"):
            if verb == "depart_worker":
                repo.depart_worker(member_token=member)
            else:
                repo.worker_heartbeat(member_token=member, window_seconds=WINDOW)

    def test_refused_heartbeat_has_no_seat_snapshot_fields(self) -> None:
        engine = _make_engine()
        repo = RunCoordinationRepository(engine)
        _seed_run(engine)
        register_run_leader(repo, run_id=RUN_ID, worker_id="leader", window_seconds=WINDOW)
        member = repo.admit_follower(run_id=RUN_ID, worker_id="follower", config_hash=fake_sha256("config"), window_seconds=WINDOW)
        repo.depart_worker(member_token=member)

        result = repo.worker_heartbeat(member_token=member, window_seconds=WINDOW)

        assert isinstance(result, WorkerMembershipLost)
        assert result.member_token == member
        assert [field.name for field in fields(result)] == ["member_token"]

    def test_heartbeat_busy_is_liveness_unknown_never_evicts(self) -> None:
        """The thread catches HeartbeatUnansweredError at the tick
        boundary and does NOT set the coordination-lost latch.

        Contrast arm: a refused membership outcome DOES set the latch.
        """
        # Mock-only construction (D8.7): the repository is a stub, so there is
        # no run_workers row to read the membership back from.
        token = WorkerMembershipToken(run_id=RUN_ID, worker_id="worker-busy")
        repo = _StubRepo()

        # k-1 busy ticks then a success.
        busy = HeartbeatUnansweredError("lock")
        healthy = CoordinationSnapshot(leader_worker_id="worker-busy", leader_epoch=1, seat_live=True, worker_active=True)
        repo.side_effects = [busy, busy, healthy]

        thread = RunHeartbeatThread(
            repo,
            member_token=token,
            heartbeat_seconds=15.0,
            window_seconds=WINDOW,
            now_fn=lambda: NOW,
            wait_fn=lambda _: False,
            degraded_threshold=3,
            answered_beats=AnsweredBeats(),
        )

        # Drive two busy ticks — latch must NOT be set.
        thread._step_beat()
        assert not thread._coordination_lost_event.is_set(), "busy tick 1: latch must stay False"
        thread.check_and_raise()  # must not raise

        thread._step_beat()
        assert not thread._coordination_lost_event.is_set(), "busy tick 2: latch must stay False"
        thread.check_and_raise()  # must not raise

        # Third tick succeeds — latch still False.
        thread._step_beat()
        assert not thread._coordination_lost_event.is_set(), "success after busy: latch must stay False"
        thread.check_and_raise()  # must not raise

        # Contrast arm: a refused membership outcome DOES set the latch.
        token2 = WorkerMembershipToken(run_id=RUN_ID, worker_id="worker-evicted")
        evicted_snapshot = WorkerMembershipLost(member_token=token2)
        repo2 = _StubRepo()
        repo2.side_effects = [evicted_snapshot]
        thread2 = RunHeartbeatThread(
            repo2,
            member_token=token2,
            now_fn=lambda: NOW,
            wait_fn=lambda _: False,
            answered_beats=AnsweredBeats(),
        )
        thread2._step_beat()
        assert thread2._coordination_lost_event.is_set(), "membership refusal must set latch"
        with pytest.raises(RunWorkerEvictedError) as exc_info:
            thread2.check_and_raise()
        assert exc_info.value.worker_id == "worker-evicted"


# ---------------------------------------------------------------------------
# 2c — thread + repo: heartbeat_degraded event after k busy failures
# ---------------------------------------------------------------------------


class TestHeartbeatDegradedEvent:
    """§A.3 :130 + record_heartbeat_degraded (run_coordination_repository.py :684-706)."""

    def test_heartbeat_degraded_event_after_k_consecutive_busy_failures(self) -> None:
        """After k=3 consecutive busy failures the thread calls
        ``record_heartbeat_degraded`` with the correct failures count.

        Uses a real in-memory DB to verify the event is actually written to
        the ``run_coordination_events`` table on a FRESH connection.
        """
        engine = _make_engine()
        repo = RunCoordinationRepository(engine)
        _seed_run(engine)
        leader_id = mint_worker_id(RUN_ID)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=leader_id, window_seconds=WINDOW)

        # Replace the repo's worker_heartbeat with a stubbed busy side-effect
        # while letting record_heartbeat_degraded write to the real DB.
        class _BusyStubRepo:
            def worker_heartbeat(self, *, member_token: WorkerMembershipToken, window_seconds: float) -> CoordinationSnapshot:
                raise HeartbeatUnansweredError("lock")

            def record_heartbeat_degraded(self, *, member_token: WorkerMembershipToken, failures: int, now: datetime) -> None:
                repo.record_heartbeat_degraded(member_token=member_token, failures=failures, now=now)

        k = 3
        thread = RunHeartbeatThread(
            _BusyStubRepo(),
            member_token=token.membership,
            heartbeat_seconds=15.0,
            window_seconds=WINDOW,
            now_fn=lambda: NOW,
            wait_fn=lambda _: False,
            degraded_threshold=k,
            answered_beats=AnsweredBeats(),
        )

        # Drive k-1 ticks: event must NOT be written yet.
        for _ in range(k - 1):
            thread._step_beat()
        events_before = _coordination_events(engine, "heartbeat_degraded")
        assert events_before == [], "heartbeat_degraded must not fire before k failures"
        assert not thread._coordination_lost_event.is_set(), "k-1 busy ticks: latch must stay False"

        # k-th tick: fires the degraded event exactly once.
        thread._step_beat()
        events_after = _coordination_events(engine, "heartbeat_degraded")
        assert len(events_after) == 1, "exactly one heartbeat_degraded event at k consecutive failures"
        evt = events_after[0]
        ctx = json.loads(str(evt["context_json"]))
        assert ctx["consecutive_busy_failures"] == k
        # leader_epoch is None for degraded events (best-effort, no fence).
        assert evt["leader_epoch"] is None
        assert not thread._coordination_lost_event.is_set(), "k busy ticks: latch must still be False"

    def test_degraded_event_retains_departed_worker_identity_without_membership_fence(self) -> None:
        engine = _make_engine()
        repo = RunCoordinationRepository(engine)
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        repo.depart_worker(member_token=token.membership)

        repo.record_heartbeat_degraded(member_token=token.membership, failures=3, now=NOW)

        (event,) = _coordination_events(engine, "heartbeat_degraded")
        assert event["run_id"] == token.run_id
        assert event["worker_id"] == token.worker_id
        assert event["leader_epoch"] is None
        assert json.loads(str(event["context_json"])) == {"consecutive_busy_failures": 3}

    def test_degraded_event_error_does_not_propagate(self) -> None:
        """An unwritable degraded event (record_heartbeat_degraded raises) must
        NOT propagate out of the thread — degraded eventing is best-effort.
        """
        token = WorkerMembershipToken(run_id=RUN_ID, worker_id="worker-busy-2")
        repo = _StubRepo()
        busy = HeartbeatUnansweredError("lock")
        repo.side_effects = [busy, busy, busy]
        repo.degraded_raise = RuntimeError("degraded event write failed")

        thread = RunHeartbeatThread(
            repo,
            member_token=token,
            now_fn=lambda: NOW,
            wait_fn=lambda _: False,
            degraded_threshold=3,
            answered_beats=AnsweredBeats(),
        )
        # k ticks with degraded write failing: must not raise.
        for _ in range(3):
            thread._step_beat()  # no exception expected
        # Thread latch still not set (DB error, not eviction).
        assert not thread._coordination_lost_event.is_set()


# ---------------------------------------------------------------------------
# 2d — thread: foreign-leader snapshot sets FATAL latch
# ---------------------------------------------------------------------------


class TestForeignLeaderFatalLatch:
    """§A.3 :130 — foreign leader_worker_id is a SECOND independent latch.

    Design: even if A's own run_workers row is still 'active', observing a
    different leader_worker_id in the seat snapshot is fatal.  This latch is
    independent of the per-verb epoch fences.
    """

    def test_leader_observes_foreign_seat_latches_fatal(self) -> None:
        """worker_heartbeat returns a snapshot with leader_worker_id != our
        worker_id; the thread latches _coordination_lost_event; check_and_raise
        raises RunWorkerEvictedError naming our worker_id and run_id.

        The worker_active=True condition demonstrates the latch is based on the
        SEAT snapshot, not the row state — independent of the eviction fence.
        """
        our_id = "worker-A"
        token = WorkerMembershipToken(run_id=RUN_ID, worker_id=our_id)
        repo = _StubRepo()

        # Snapshot: our worker row is still active, BUT the seat shows worker-B.
        foreign_snapshot = CoordinationSnapshot(
            leader_worker_id="worker-B",
            leader_epoch=2,
            seat_live=True,
            worker_active=True,  # our row is active — yet the seat is foreign
        )
        repo.side_effects = [foreign_snapshot]

        thread = RunHeartbeatThread(
            repo,
            member_token=token,
            now_fn=lambda: NOW,
            wait_fn=lambda _: False,
            answered_beats=AnsweredBeats(),
        )
        thread._step_beat()

        assert thread._coordination_lost_event.is_set(), (
            "foreign leader_worker_id must set coordination-lost latch even when worker_active=True"
        )
        with pytest.raises(RunWorkerEvictedError) as exc_info:
            thread.check_and_raise()
        assert exc_info.value.worker_id == our_id
        assert exc_info.value.run_id == RUN_ID

    def test_foreign_seat_latch_uses_snapshot_not_row_state(self) -> None:
        """Even when the snapshot says the seat is foreign, the latch is set on
        the FIRST affected tick — subsequent ticks with the same snapshot do NOT
        re-emit (the flag is already set, re-setting an Event is idempotent).
        """
        our_id = "worker-A2"
        token = WorkerMembershipToken(run_id=RUN_ID, worker_id=our_id)
        repo = _StubRepo()

        foreign = CoordinationSnapshot(leader_worker_id="worker-C", leader_epoch=3, seat_live=True, worker_active=True)
        repo.side_effects = [foreign, foreign]

        thread = RunHeartbeatThread(
            repo,
            member_token=token,
            now_fn=lambda: NOW,
            wait_fn=lambda _: False,
            answered_beats=AnsweredBeats(),
        )
        thread._step_beat()
        assert thread._coordination_lost_event.is_set()

        # Second tick with same foreign snapshot — still latched, no double-error.
        thread._step_beat()
        assert thread._coordination_lost_event.is_set()
        with pytest.raises(RunWorkerEvictedError):
            thread.check_and_raise()

    def test_none_leader_does_not_set_latch(self) -> None:
        """A snapshot with leader_worker_id=None (vacant seat) does NOT set the
        latch — the vacant seat means the run finalized gracefully, and the
        heartbeat thread will be stopped by core.py's finally block before this
        matters.  The latch is only for a FOREIGN takeover.
        """
        our_id = "worker-A3"
        token = WorkerMembershipToken(run_id=RUN_ID, worker_id=our_id)
        repo = _StubRepo()
        # Vacant seat (our row still active).
        vacant = CoordinationSnapshot(leader_worker_id=None, leader_epoch=1, seat_live=False, worker_active=True)
        repo.side_effects = [vacant]

        thread = RunHeartbeatThread(
            repo,
            member_token=token,
            now_fn=lambda: NOW,
            wait_fn=lambda _: False,
            answered_beats=AnsweredBeats(),
        )
        thread._step_beat()
        # Vacant seat is not foreign: latch must NOT be set.
        assert not thread._coordination_lost_event.is_set()
        thread.check_and_raise()  # must not raise


# ---------------------------------------------------------------------------
# best-effort event writer: declared outcome result (never a silent swallow)
# ---------------------------------------------------------------------------


class TestBestEffortEventOutcome:
    """The best-effort writer records-and-surfaces its failure as a declared result."""

    def test_recorded_outcome_on_healthy_store(self) -> None:
        from elspeth.core.landscape.run_coordination_repository import (
            BestEffortEventOutcome,
            _record_best_effort_event,
        )

        engine = _make_engine()
        _seed_run(engine)
        outcome = _record_best_effort_event(
            engine,
            run_id=RUN_ID,
            event_type="fence_refusal",
            worker_id="worker-outcome-1",
            leader_epoch=1,
            recorded_at=NOW,
            context={"verb": "test"},
        )
        assert outcome is BestEffortEventOutcome.RECORDED
        assert len(_coordination_events(engine, "fence_refusal")) == 1

    def test_db_fault_returns_lost_outcome_without_raising(self) -> None:
        from elspeth.core.landscape.run_coordination_repository import (
            BestEffortEventOutcome,
            _record_best_effort_event,
        )

        engine = _make_engine()
        _seed_run(engine)
        run_coordination_events_table.drop(engine)
        outcome = _record_best_effort_event(
            engine,
            run_id=RUN_ID,
            event_type="fence_refusal",
            worker_id="worker-outcome-2",
            leader_epoch=1,
            recorded_at=NOW,
            context={"verb": "test"},
        )
        assert outcome is BestEffortEventOutcome.LOST_TO_DB_FAULT
