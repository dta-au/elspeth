"""A beat that could not be answered because a transaction held the seat proves nobody dead."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from typing import Any, NamedTuple

import pytest
from sqlalchemy import select, update

from elspeth.contracts.coordination import CoordinationSnapshot, CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import FollowerSeatDeadError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_leader_transaction
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import run_workers_table, token_work_items_table
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator.follower import FollowerProcessor
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from elspeth.engine.scheduler_drain import ProcessorMode, SchedulerDrainCoordinator
from tests.fixtures.landscape import expire_leader_seat, landscape_database_now
from tests.unit.core.landscape.test_evict_worker_housekeeping import RUN_ID, _seed_follower, _seed_leader, _seed_leased_item, _seed_run

_LEADER = "leader-w"
_FOLLOWER = "follower-w"
# In place of the shipped 80 s, for the liveness window and the grace after it.
# The SQLite clock counts whole seconds.
_WINDOW = 1


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


class _Members(NamedTuple):
    token: CoordinationToken
    leader: RunCoordinationRepository
    follower: RunCoordinationRepository
    answered_beats: AnsweredBeats

    def leader_beats(self) -> None:
        RunHeartbeatThread(
            self.leader, member_token=self.token.membership, answered_beats=self.answered_beats, window_seconds=_WINDOW
        )._beat_once()

    def follower_beats(self) -> None:
        member = WorkerMembershipToken(run_id=RUN_ID, worker_id=_FOLLOWER)
        assert isinstance(self.follower.worker_heartbeat(member_token=member, window_seconds=_WINDOW), CoordinationSnapshot)


def _members(db: LandscapeDB) -> _Members:
    """One repository per process, as the leader and the follower have."""
    _seed_run(db.engine)
    now = landscape_database_now(db.engine)
    token = _seed_leader(db.engine, leader_id=_LEADER, now=now)
    _seed_follower(db.engine, worker_id=_FOLLOWER, now=now, heartbeat_expires_at=now)
    members = _Members(token, RunCoordinationRepository(db.engine), RunCoordinationRepository(db.engine), AnsweredBeats())
    members.leader_beats()
    members.follower_beats()
    return members


@contextmanager
def _leader_transaction(db: LandscapeDB, token: CoordinationToken) -> Iterator[Callable[[], None]]:
    """Hold the seat in one of the leader's own transactions until the returned call."""
    held, release = Event(), Event()

    def hold() -> None:
        with fenced_leader_transaction(db.engine, token=token, window_seconds=_WINDOW, verb="test"):
            held.set()
            release.wait(30)

    holder = Thread(target=hold)
    holder.start()

    def commit() -> None:
        release.set()
        holder.join(30)
        assert not holder.is_alive()

    try:
        assert held.wait(20)
        yield commit
    finally:
        commit()


class _Run(NamedTuple):
    status: RunStatus


class _Runs:
    """The run's status, and the ``run_lifecycle`` of the factory that the follower reads it through."""

    def __init__(self) -> None:
        self.status = RunStatus.RUNNING
        self.payload_store = None

    @property
    def run_lifecycle(self) -> _Runs:
        return self

    def get_run(self, run_id: str) -> _Run:
        return _Run(self.status)


class _NoWork:
    def drain_follower_ready_work(self, ctx: Any, *, before_claim: Callable[[], None]) -> list[Any]:
        before_claim()
        return []


def _follow(db: LandscapeDB, idle: Callable[[int, _Runs], None]) -> RunStatus | None:
    runs, polls = _Runs(), []

    def wait(_seconds: float) -> None:
        polls.append(monotonic())
        assert len(polls) < 50
        idle(len(polls), runs)

    follower: Any = FollowerProcessor
    return follower(
        processor=_NoWork(),
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=_FOLLOWER),
        run_coordination=RunCoordinationRepository(db.engine),
        factory=runs,
        wait_fn=wait,
    ).run(PluginContext(run_id=RUN_ID, config={}, landscape=None))


def _sweep(db: LandscapeDB, members: _Members, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr("elspeth.contracts.coordination.DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", _WINDOW)
    drain: Any = object.__new__(SchedulerDrainCoordinator)
    drain._mode = ProcessorMode.LEADER
    drain._coordination_token = members.token
    drain._run_coordination = members.leader
    drain._answered_beats = members.answered_beats
    drain._scheduler = TokenSchedulerRepository(db.engine)
    drain._run_id = RUN_ID
    drain._item_stall_seconds = 600.0
    drain._scheduler_drains_since_maintenance = 0
    return int(drain.run_maintenance())


def _worker_status(db: LandscapeDB) -> str | None:
    with db.read_only_connection() as conn:
        return conn.scalar(select(run_workers_table.c.status).where(run_workers_table.c.worker_id == _FOLLOWER))


def _item_status(db: LandscapeDB) -> str | None:
    with db.read_only_connection() as conn:
        return conn.scalar(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == RUN_ID))


class HeldSeatCases:
    def test_a_follower_goes_on_while_the_leaders_transaction_holds_the_seat(self, ledger_db: LandscapeDB) -> None:
        members = _members(ledger_db)
        expire_leader_seat(ledger_db, RUN_ID)
        with _leader_transaction(ledger_db, members.token) as commit:

            def idle(polls: int, runs: _Runs) -> None:
                if polls == 3:
                    commit()
                    members.leader_beats()
                if polls == 5:
                    runs.status = RunStatus.COMPLETED

            assert _follow(ledger_db, idle) is RunStatus.COMPLETED

    def test_a_follower_ends_when_nothing_holds_a_lapsed_seat(self, ledger_db: LandscapeDB) -> None:
        _members(ledger_db)
        expire_leader_seat(ledger_db, RUN_ID)
        polls: list[int] = []
        with pytest.raises(FollowerSeatDeadError):
            _follow(ledger_db, lambda count, _runs: polls.append(count))
        assert polls == []

    def test_a_follower_ends_when_the_transaction_ends_without_renewing_the_seat(self, ledger_db: LandscapeDB) -> None:
        members = _members(ledger_db)
        with _leader_transaction(ledger_db, members.token) as commit:

            def idle(polls: int, runs: _Runs) -> None:
                if polls == 2:
                    commit()
                    # What a leader that died in its transaction leaves behind.
                    expire_leader_seat(ledger_db, RUN_ID)

            with pytest.raises(FollowerSeatDeadError):
                _follow(ledger_db, idle)

    def test_a_follower_is_not_evicted_for_beats_that_the_leaders_own_transaction_blocked(
        self, ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        members = _members(ledger_db)
        with _leader_transaction(ledger_db, members.token):
            sleep(2 * _WINDOW + 1.5)
        # The leader's sweep comes before anybody's next beat.
        _sweep(ledger_db, members, monkeypatch)
        assert _worker_status(ledger_db) == "active"
        members.leader_beats()
        _sweep(ledger_db, members, monkeypatch)
        assert _worker_status(ledger_db) == "active"
        members.follower_beats()
        _sweep(ledger_db, members, monkeypatch)
        assert _worker_status(ledger_db) == "active"

    def test_a_dead_follower_is_evicted_one_grace_period_later_and_its_row_comes_back(
        self, ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        members = _members(ledger_db)
        _seed_leased_item(
            ledger_db.engine, token_id="t-1", lease_owner=_FOLLOWER, now=landscape_database_now(ledger_db.engine), lease_seconds=1
        )
        with _leader_transaction(ledger_db, members.token):
            sleep(2 * _WINDOW + 1.5)
        # The grace period runs on this clock only, so a slow host cannot start it again.
        now = monotonic()
        monkeypatch.setattr("elspeth.engine.answered_beats.monotonic", lambda: now)
        recovered = 0
        # The leader's first answered beat, then nearly one grace period from it.
        for step in (0.0, 0.5 * _WINDOW, 0.4 * _WINDOW):
            now += step
            members.leader_beats()
            recovered += _sweep(ledger_db, members, monkeypatch)
            assert _worker_status(ledger_db) == "active"
            assert _item_status(ledger_db) == TokenWorkStatus.LEASED.value
        now += 0.2 * _WINDOW
        members.leader_beats()
        recovered += _sweep(ledger_db, members, monkeypatch)
        assert _worker_status(ledger_db) == "evicted"
        assert _item_status(ledger_db) == TokenWorkStatus.READY.value
        assert recovered == 1

    def test_a_dead_follower_is_evicted_at_once_while_the_leaders_beats_are_answered(
        self, ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        members = _members(ledger_db)
        with ledger_db.engine.begin() as conn:
            conn.execute(
                update(run_workers_table)
                .where(run_workers_table.c.worker_id == _FOLLOWER)
                .values(heartbeat_expires_at=landscape_database_now(ledger_db.engine).replace(year=2020))
            )
        _sweep(ledger_db, members, monkeypatch)
        assert _worker_status(ledger_db) == "evicted"


class TestSQLiteHeldSeat(HeldSeatCases):
    """Every writer holds the one write lock of the database."""
