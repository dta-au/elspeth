"""A writer that asks once for the write lock takes a refusal as contention, on plain SQLite and on SQLCipher.

On plain SQLite the refusal is a SQLAlchemy ``OperationalError``. On SQLCipher
it is the owned ``SQLiteBeginBusy``, which is no SQLAlchemy error.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, WorkerMembershipToken, mint_worker_id
from elspeth.core.landscape import database
from elspeth.core.landscape.auth_audit_repository import AuthAuditRepository
from elspeth.core.landscape.database import LandscapeDB, SQLiteBeginBusy
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.run_coordination_repository import (
    BestEffortEventOutcome,
    RunCoordinationRepository,
    _record_best_effort_event,
)
from elspeth.core.landscape.schema import run_coordination_events_table, run_workers_table
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from tests.helpers.run_coordination import register_run_leader
from tests.unit.core.landscape.test_run_coordination_liveness import RUN_ID, _seed_run

_PASSPHRASE = "fail-fast-writer"
# In place of the shipped 5 s, so that a refusal costs little.
_STANDING_MS = 50


@dataclass(frozen=True)
class Store:
    db: LandscapeDB
    path: Path
    driver: ModuleType
    sealed: bool

    @contextmanager
    def write_lock_held(self) -> Iterator[None]:
        """Another connection holds the write lock inside the block."""
        holder = self.driver.connect(str(self.path), isolation_level=None)
        try:
            if self.sealed:
                holder.execute(f"PRAGMA key='{_PASSPHRASE}'")
            holder.execute("BEGIN IMMEDIATE")
            yield
            holder.execute("COMMIT")
        finally:
            holder.close()

    @property
    def refusal(self) -> type[Exception]:
        """What a refused BEGIN of a fail-fast writer arrives as."""
        return SQLiteBeginBusy if self.sealed else OperationalError

    @property
    def storage_error(self) -> type[Exception]:
        """SQLCipher's own errors pass through the pysqlite dialect unwrapped."""
        return self.driver.OperationalError if self.sealed else OperationalError


@pytest.fixture(params=["plain", "sqlcipher"])
def store(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    sealed = request.param == "sqlcipher"
    driver = pytest.importorskip("sqlcipher3", reason="sqlcipher3 not installed") if sealed else sqlite3
    monkeypatch.setattr(database, "_SQLITE_STANDING_BUSY_MS", _STANDING_MS)
    path = tmp_path / "landscape.db"
    with LandscapeDB.from_url(f"sqlite:///{path}", passphrase=_PASSPHRASE if sealed else None) as db:
        yield Store(db, path, driver, sealed)


@pytest.fixture
def leader(store: Store) -> CoordinationToken:
    _seed_run(store.db.engine)
    return register_run_leader(
        RunCoordinationRepository(store.db.engine),
        run_id=RUN_ID,
        worker_id=mint_worker_id(RUN_ID),
        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    )


def _degraded_events(store: Store) -> int:
    events = run_coordination_events_table.c
    with store.db.engine.connect() as conn:
        return len(conn.execute(select(events.event_id).where(events.event_type == "heartbeat_degraded")).all())


def _expiry(store: Store) -> datetime:
    with store.db.engine.connect() as conn:
        expires: datetime = conn.execute(select(run_workers_table.c.heartbeat_expires_at)).scalar_one()
    return expires


def test_the_heartbeat_thread_outlives_a_held_write_lock(store: Store, leader: CoordinationToken) -> None:
    before = _expiry(store)
    thread = RunHeartbeatThread(
        RunCoordinationRepository(store.db.engine), member_token=leader.membership, heartbeat_seconds=0.01, answered_beats=AnsweredBeats()
    )
    with store.write_lock_held():
        thread.start()
        # Past the threshold, so the degraded event was asked for and lost as well.
        give_up = time.monotonic() + 20
        while thread._consecutive_busy < 5 and thread._fatal_exc is None and time.monotonic() < give_up:
            time.sleep(0.01)
        busy = thread._consecutive_busy
    thread.stop()
    thread.check_and_raise()
    assert busy >= 5
    assert not thread.coordination_lost
    assert thread._consecutive_busy == 0
    assert _expiry(store) > before


def test_busy_beats_are_recorded_as_degraded_at_the_threshold(store: Store, leader: CoordinationToken) -> None:
    held = ExitStack()

    class FreedBeforeTheEvent(RunCoordinationRepository):
        def record_heartbeat_degraded(self, *, member_token: WorkerMembershipToken, failures: int, now: datetime) -> None:
            held.close()
            super().record_heartbeat_degraded(member_token=member_token, failures=failures, now=now)

    thread = RunHeartbeatThread(
        FreedBeforeTheEvent(store.db.engine), member_token=leader.membership, degraded_threshold=3, answered_beats=AnsweredBeats()
    )
    counted = []
    with held:
        held.enter_context(store.write_lock_held())
        for _ in range(3):
            thread._step_beat()
            counted.append((thread._consecutive_busy, thread._fatal_exc))
    assert counted == [(1, None), (2, None), (3, None)]
    assert _degraded_events(store) == 1
    thread._step_beat()
    thread.check_and_raise()
    assert thread._consecutive_busy == 0


def test_a_storage_failure_still_ends_the_run(store: Store, leader: CoordinationToken) -> None:
    @event.listens_for(store.db.engine, "checkout")
    def refuse_writes(dbapi_connection: sqlite3.Connection, record: object, proxy: object) -> None:
        dbapi_connection.execute("PRAGMA query_only=ON")

    thread = RunHeartbeatThread(RunCoordinationRepository(store.db.engine), member_token=leader.membership, answered_beats=AnsweredBeats())
    thread._step_beat()
    assert thread._consecutive_busy == 0
    with pytest.raises(store.storage_error, match="readonly database"):
        thread.check_and_raise()


def test_a_best_effort_event_is_lost_and_never_raises(store: Store, leader: CoordinationToken, caplog: pytest.LogCaptureFixture) -> None:
    with store.write_lock_held():
        outcome = _record_best_effort_event(
            store.db.engine,
            run_id=RUN_ID,
            event_type="fence_refusal",
            worker_id=leader.worker_id,
            leader_epoch=leader.leader_epoch,
            recorded_at=datetime.now(UTC),
            context={"verb": "probe"},
        )
    assert outcome is BestEffortEventOutcome.LOST_TO_DB_FAULT
    (told,) = [record for record in caplog.records if "best-effort coordination event" in record.message]
    assert told.levelno == logging.WARNING
    assert told.message.endswith(store.refusal.__name__)


def test_a_sign_in_event_is_refused_with_the_audit_error(store: Store) -> None:
    with store.write_lock_held(), pytest.raises(LandscapeRecordError) as refused:
        AuthAuditRepository(store.db).record_login_outcome(
            outcome="failure",
            provider="local",
            user_id=None,
            username="someone",
            failure_category="invalid_credentials",
            request_id=None,
            client_host=None,
            user_agent=None,
            metadata={},
        )
    assert type(refused.value.__cause__) is store.refusal
