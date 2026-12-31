"""RunCoordinationRepository unit tests (epoch 21, ADR-030 slice 2).

Dedicated tests for the seat lifecycle and the shared leader epoch fence
(design §B.4/§C.4/§G — one definition, one dedicated unit test each):

- seat mint (``register_run_leader``: epoch 1, leader registered, evented);
- the takeover CAS — winner bumps the epoch and flips run status in ONE
  transaction; the loser is refused with ``NonResumableRunError`` and ZERO
  durable mutation (the pinned refusal-before-mutation discipline);
- identity-eviction: the deposed leader is evicted BY IDENTITY even when its
  worker-row heartbeat is FRESH; followers are never bulk-evicted;
- ``verify_and_extend_leader_fence`` hit (extends the seat as a side effect;
  identity+epoch only — NEVER expiry) and miss (``RunLeadershipLostError``);
- ``fence_refusal`` eventing on a FRESH connection even though the refused
  payload transaction rolled back (and best-effort: never raises);
- BUSY-vs-CAS-loss discrimination: a held write lock surfaces as the
  operator-actionable ``WriteLockHeldError`` carrying structured registered
  worker forensics — never as "leadership held".

Real file-backed Tier-1 SQLite (two engine handles where a second
lock-holding connection is needed — the races-test pattern). Every
clock-sensitive decision and stamp is the Landscape database's own time
(ADR-047): tests lapse a seat or a heartbeat by writing its deadline into the
database's past and assert stamps against a bracketing pair of database-clock
reads, never against a caller-supplied ``now``.
"""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Iterator, MutableMapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast, get_args

import pytest
from sqlalchemy import create_engine, delete, event, insert, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError

from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.coordination import CoordinationToken, LiveLeader, WorkerMembershipLost, WorkerMembershipToken, mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import (
    AuditIntegrityError,
    JoinRefusedError,
    RunLeadershipLostError,
    WriteLockHeldError,
)
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.landscape import database
from elspeth.core.landscape import run_coordination_repository as coordination_module
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine, begin_write
from elspeth.core.landscape.database_clock import read_landscape_decision_time, read_landscape_transaction_time
from elspeth.core.landscape.run_coordination_repository import (
    CoordinationEventRow,
    RunCoordinationRepository,
    SeatReleaseOutcome,
    TakeoverEntryPoint,
    fenced_leader_transaction,
    record_coordination_events,
    verify_and_extend_leader_fence,
)
from elspeth.core.landscape.schema import metadata, run_coordination_events_table, run_coordination_table, run_workers_table, runs_table
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import (
    assert_deadline_within,
    assert_stamped_between,
    landscape_database_now,
)
from tests.helpers.run_coordination import register_run_leader

RUN_ID = "run-coord-1"
# Forensic seed value for rows the tests insert directly (``runs.started_at``,
# ``run_workers.registered_at``); never a deadline the repository compares.
NOW = datetime(2026, 6, 12, 12, 0, 0, tzinfo=UTC)
WINDOW = 80.0
# The takeover matrix is read from the live entry-point type, so a new entry
# point lands on the finalizing side unless it is added to _REVIVING here.
_REVIVING: tuple[TakeoverEntryPoint, ...] = ("resume", "prepared-restart")
_FINALIZING_ENTRY_POINTS = tuple(entry for entry in get_args(TakeoverEntryPoint) if entry not in _REVIVING)
_ENDED_STATUSES = tuple(status.value for status in RunStatus if status is not RunStatus.RUNNING)


class _PostgresEngineWithoutPragmas:
    dialect = type("_Dialect", (), {"name": "postgresql"})()

    def connect(self) -> None:
        raise AssertionError("SQLite PRAGMA probe should not run for PostgreSQL engines")


@pytest.fixture
def engines(tmp_path: Path) -> Iterator[tuple[Tier1Engine, Tier1Engine]]:
    """Two independent Tier-1 engine handles onto ONE file-backed SQLite DB.

    The WriteLockHeldError test needs a second real connection holding
    ``BEGIN IMMEDIATE``; ``:memory:`` databases are per-engine, so the
    canonical in-memory helper cannot be shared. Both handles go through
    ``LandscapeDB._configure_sqlite`` + ``_verify_sqlite_pragmas`` so they
    satisfy the same Tier-1 PRAGMA invariants as production engines.
    """
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    raw_engines: list[Engine] = []
    for _ in range(2):
        raw = create_engine(url, echo=False)
        LandscapeDB._configure_sqlite(raw)
        LandscapeDB._verify_sqlite_pragmas(raw, url)
        raw_engines.append(raw)
    metadata.create_all(raw_engines[0])
    yield Tier1Engine(raw_engines[0]), Tier1Engine(raw_engines[1])
    for raw in raw_engines:
        raw.dispose()


@pytest.fixture
def engine(engines: tuple[Tier1Engine, Tier1Engine]) -> Tier1Engine:
    return engines[0]


@pytest.fixture
def repo(engine: Tier1Engine) -> RunCoordinationRepository:
    return RunCoordinationRepository(engine)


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


def test_batched_coordination_event_preserves_context_at_construction(engine: Tier1Engine) -> None:
    _seed_run(engine)
    labels = {"reason": "run_finalized"}
    event_row = CoordinationEventRow(
        event_type="worker_depart", worker_id="worker:batch:0", leader_epoch=None, recorded_at=NOW, context=labels
    )
    labels["reason"] = "changed_after_construction"
    with begin_write(engine) as conn:
        record_coordination_events(conn, run_id=RUN_ID, events=(event_row,))
    with engine.connect() as conn:
        context_json = conn.execute(
            select(run_coordination_events_table.c.context_json).where(run_coordination_events_table.c.run_id == RUN_ID)
        ).scalar_one()
    assert json.loads(context_json) == {"reason": "run_finalized"}


def test_batched_coordination_event_context_rejects_mutation() -> None:
    event_row = CoordinationEventRow(
        event_type="worker_depart", worker_id="worker:batch:0", leader_epoch=None, recorded_at=NOW, context={"reason": "run_finalized"}
    )
    with pytest.raises(TypeError):
        cast(MutableMapping[str, str], event_row.context)["reason"] = "changed_after_construction"


@pytest.mark.parametrize("role", ["leader", "follower"])
def test_worker_heartbeat_missing_seat_refuses_without_liveness_write(
    engine: Tier1Engine, repo: RunCoordinationRepository, role: str
) -> None:
    _seed_run(engine)
    leader_id = mint_worker_id(RUN_ID)
    register_run_leader(repo, run_id=RUN_ID, worker_id=leader_id, window_seconds=WINDOW)
    worker_id = leader_id
    if role == "follower":
        worker_id = mint_worker_id(RUN_ID)
        repo.admit_follower(run_id=RUN_ID, worker_id=worker_id, config_hash=fake_sha256("config"), window_seconds=WINDOW)
    with engine.begin() as conn:
        conn.execute(delete(run_coordination_table).where(run_coordination_table.c.run_id == RUN_ID))
        conn.execute(update(run_workers_table).where(run_workers_table.c.worker_id == worker_id).values(heartbeat_expires_at=NOW))
    before = _coordination_image(engine)
    with pytest.raises(AuditIntegrityError, match="registered membership but no coordination seat"):
        repo.worker_heartbeat(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=worker_id), window_seconds=WINDOW)
    assert _coordination_image(engine) == before


def _seat_row(engine: Tier1Engine, run_id: str = RUN_ID) -> dict[str, object]:
    with engine.connect() as conn:
        row = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == run_id)).mappings().one()
    return dict(row)


def _worker_row(engine: Tier1Engine, worker_id: str) -> dict[str, object]:
    with engine.connect() as conn:
        row = conn.execute(select(run_workers_table).where(run_workers_table.c.worker_id == worker_id)).mappings().one()
    return dict(row)


def _events(engine: Tier1Engine, run_id: str = RUN_ID) -> list[dict[str, object]]:
    with engine.connect() as conn:
        rows = (
            conn.execute(
                select(run_coordination_events_table)
                .where(run_coordination_events_table.c.run_id == run_id)
                .order_by(run_coordination_events_table.c.seq)
            )
            .mappings()
            .all()
        )
    return [dict(r) for r in rows]


def _coordination_image(engine: Tier1Engine, run_id: str = RUN_ID) -> dict[str, tuple[dict[str, object], ...]]:
    with engine.connect() as conn:
        run_rows = conn.execute(select(runs_table).where(runs_table.c.run_id == run_id)).mappings().all()
        seat_rows = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == run_id)).mappings().all()
        worker_rows = (
            conn.execute(select(run_workers_table).where(run_workers_table.c.run_id == run_id).order_by(run_workers_table.c.worker_id))
            .mappings()
            .all()
        )
        event_rows = (
            conn.execute(
                select(run_coordination_events_table)
                .where(run_coordination_events_table.c.run_id == run_id)
                .order_by(run_coordination_events_table.c.seq)
            )
            .mappings()
            .all()
        )
    return {
        "runs": tuple(dict(row) for row in run_rows),
        "run_coordination": tuple(dict(row) for row in seat_rows),
        "run_workers": tuple(dict(row) for row in worker_rows),
        "run_coordination_events": tuple(dict(row) for row in event_rows),
    }


def _expire_seat(engine: Tier1Engine, *, run_id: str = RUN_ID) -> None:
    """Lapse the seat into the database clock's past WITHOUT touching worker-row heartbeats."""
    with engine.begin() as conn:
        lapsed = read_landscape_transaction_time(conn) - timedelta(seconds=1)
        conn.execute(
            update(run_coordination_table).where(run_coordination_table.c.run_id == run_id).values(leader_heartbeat_expires_at=lapsed)
        )


def _seed_follower(engine: Tier1Engine, worker_id: str, *, heartbeat_expires_at: datetime, run_id: str = RUN_ID) -> None:
    """Insert an active follower row directly (no ``admit_follower`` — that needs a live seat)."""
    with engine.begin() as conn:
        conn.execute(
            insert(run_workers_table).values(
                worker_id=worker_id,
                run_id=run_id,
                role="follower",
                status="active",
                registered_at=NOW,
                heartbeat_expires_at=heartbeat_expires_at,
            )
        )


class TestWorkerIdentity:
    def test_mint_worker_id_shape_and_uniqueness(self) -> None:
        wid = mint_worker_id(RUN_ID)
        assert wid.startswith(f"worker:{RUN_ID}:")
        assert len(wid.rsplit(":", 1)[1]) == 32  # uuid4().hex
        assert mint_worker_id(RUN_ID) != mint_worker_id(RUN_ID)  # single-use mint


class TestSeatMint:
    """register_run_leader: begin_run's uniformity-rule substrate (epoch 1)."""

    def test_register_mints_epoch_one_token(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        wid = mint_worker_id(RUN_ID)
        before = landscape_database_now(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=wid, window_seconds=WINDOW)
        after = landscape_database_now(engine)
        assert token == CoordinationToken(run_id=RUN_ID, worker_id=wid, leader_epoch=1)

        seat = _seat_row(engine)
        assert seat["leader_worker_id"] == wid
        assert seat["leader_epoch"] == 1
        # The deadline is database time + window (ADR-047), bracketed by two
        # database-clock reads; SQLite stamps whole seconds.
        window = timedelta(seconds=WINDOW)
        assert_stamped_between(cast(datetime, seat["leader_heartbeat_expires_at"]), start=before, end=after, offset=window)
        assert_stamped_between(cast(datetime, seat["updated_at"]), start=before, end=after)
        assert_stamped_between(cast(datetime, _worker_row(engine, wid)["heartbeat_expires_at"]), start=before, end=after, offset=window)

    def test_register_creates_leader_registry_row_with_forensics(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        wid = mint_worker_id(RUN_ID)
        register_run_leader(repo, run_id=RUN_ID, worker_id=wid, window_seconds=WINDOW)

        worker = _worker_row(engine, wid)
        assert worker["role"] == "leader"
        assert worker["status"] == "active"
        assert worker["entry_point"] == "run"
        assert worker["pid"] == os.getpid()
        assert worker["hostname"] == socket.gethostname()
        assert worker["evicted_at"] is None

    def test_register_events_worker_register_then_leader_acquire(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        wid = mint_worker_id(RUN_ID)
        register_run_leader(repo, run_id=RUN_ID, worker_id=wid, window_seconds=WINDOW)

        events = _events(engine)
        assert [e["event_type"] for e in events] == ["worker_register", "leader_acquire"]
        assert all(e["worker_id"] == wid for e in events)
        assert all(e["leader_epoch"] == 1 for e in events)

    def test_register_on_connection_is_public_composition_surface(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, run_id="run-coord-on-conn")
        wid = mint_worker_id("run-coord-on-conn")

        with begin_write(engine) as conn:
            token = repo.register_run_leader_on(
                conn,
                run_id="run-coord-on-conn",
                worker_id=wid,
                window_seconds=WINDOW,
            )

        assert token == CoordinationToken(run_id="run-coord-on-conn", worker_id=wid, leader_epoch=1)
        assert _seat_row(engine, "run-coord-on-conn")["leader_worker_id"] == wid


class TestAcquireRunLeadershipCAS:
    """§B.4: exactly one of two racers wins; the loser is side-effect-free."""

    @pytest.mark.parametrize("status", ["failed", "interrupted", "running"])
    def test_takeover_clears_prior_attempt_reproducibility_grade(
        self, engine: Tier1Engine, repo: RunCoordinationRepository, status: str
    ) -> None:
        _seed_run(engine, status=status)
        register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        with begin_write(engine) as conn:
            conn.execute(update(runs_table).where(runs_table.c.run_id == RUN_ID).values(reproducibility_grade="full_reproducible"))
        _expire_seat(engine)

        repo.acquire_run_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point="resume")

        with engine.connect() as conn:
            run = conn.execute(select(runs_table.c.status, runs_table.c.reproducibility_grade).where(runs_table.c.run_id == RUN_ID)).one()
        assert run.status == "running"
        assert run.reproducibility_grade is None

    def test_takeover_of_expired_seat_bumps_epoch_and_flips_run_status(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="failed")
        leader_a = mint_worker_id(RUN_ID)
        register_run_leader(repo, run_id=RUN_ID, worker_id=leader_a, window_seconds=WINDOW)
        _expire_seat(engine)

        leader_b = mint_worker_id(RUN_ID)
        before = landscape_database_now(engine)
        token = repo.acquire_run_leadership(run_id=RUN_ID, worker_id=leader_b, window_seconds=WINDOW, entry_point="resume")
        after = landscape_database_now(engine)

        assert token == CoordinationToken(run_id=RUN_ID, worker_id=leader_b, leader_epoch=2)
        seat = _seat_row(engine)
        assert seat["leader_worker_id"] == leader_b
        assert seat["leader_epoch"] == 2
        assert_stamped_between(
            cast(datetime, seat["leader_heartbeat_expires_at"]), start=before, end=after, offset=timedelta(seconds=WINDOW)
        )
        # The winner's run-status flip rides the SAME transaction (the old
        # resume.py:591 first-durable-write, subsumed).
        with engine.connect() as conn:
            run = conn.execute(select(runs_table.c.status, runs_table.c.completed_at).where(runs_table.c.run_id == RUN_ID)).one()
        assert run.status == "running"
        assert run.completed_at is None

    def test_dead_leader_running_takeover_preserves_running_status(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        """RUNNING + expired seat: admissible takeover retains its run status."""
        _seed_run(engine, status="running")
        register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        _expire_seat(engine)

        token = repo.acquire_run_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point="resume")
        assert token.leader_epoch == 2
        with engine.connect() as conn:
            assert conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == RUN_ID)).scalar_one() == "running"

    def test_loser_against_live_seat_is_refused_with_zero_mutation(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        """Two racers: B wins the expired seat; C's CAS rowcount-0 is side-effect-free."""
        _seed_run(engine, status="failed")
        register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        _expire_seat(engine)
        leader_b = mint_worker_id(RUN_ID)
        repo.acquire_run_leadership(run_id=RUN_ID, worker_id=leader_b, window_seconds=WINDOW, entry_point="resume")
        events_before = _events(engine)

        loser_c = mint_worker_id(RUN_ID)
        with pytest.raises(NonResumableRunError) as excinfo:
            repo.acquire_run_leadership(run_id=RUN_ID, worker_id=loser_c, window_seconds=WINDOW, entry_point="resume")

        assert "run leadership is held by" in str(excinfo.value)
        assert leader_b in str(excinfo.value)
        assert excinfo.value.cause is ResumeRefusalCause.LEADER_LIVE
        # Zero mutation: seat, registry, ledger, and runs row all untouched.
        seat = _seat_row(engine)
        assert seat["leader_worker_id"] == leader_b
        assert seat["leader_epoch"] == 2
        with engine.connect() as conn:
            assert conn.execute(select(run_workers_table.c.worker_id).where(run_workers_table.c.worker_id == loser_c)).one_or_none() is None
            assert conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == RUN_ID)).scalar_one() == "running"
        assert _events(engine) == events_before

    def test_acquire_on_run_without_seat_row_is_audit_corruption(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        """Epoch-21 invariant: begin_run mints the seat; a missing row is Tier-1."""
        _seed_run(engine, status="failed")
        with pytest.raises(AuditIntegrityError, match="no run_coordination seat row"):
            repo.acquire_run_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point="resume")

    @pytest.mark.parametrize("terminal_status", ["completed", "completed_with_failures", "empty"])
    def test_immutable_success_backstop_refuses_takeover_with_zero_mutation(
        self, engine: Tier1Engine, repo: RunCoordinationRepository, terminal_status: str
    ) -> None:
        """§B.4 durable backstop: a terminally-successful run is never a takeover target.

        The takeover CAS subsumed update_run_status(RUNNING) — whose
        conditional UPDATE was the pinned loser-after-winner refusal — so the
        immutability refusal now lives INSIDE the arbiter transaction: even a
        VACANT seat on a COMPLETED run is refused (AuditIntegrityError, same
        "Successful terminal runs are immutable" register), with zero
        mutation. This is what test #1's loser-after-COMPLETED arm pins e2e
        (tests/e2e/recovery/test_concurrent_resume.py).
        """
        _seed_run(engine, status=terminal_status)
        leader_a = mint_worker_id(RUN_ID)
        token_a = register_run_leader(repo, run_id=RUN_ID, worker_id=leader_a, window_seconds=WINDOW)
        # The completed winner released its seat on the way out — the seat is
        # VACANT, so without the backstop the CAS would happily seize it.
        repo.release_seat(token=token_a)
        events_before = _events(engine)

        loser = mint_worker_id(RUN_ID)
        with pytest.raises(AuditIntegrityError, match=r"from COMPLETED .*immutable|Successful terminal runs are immutable"):
            repo.acquire_run_leadership(run_id=RUN_ID, worker_id=loser, window_seconds=WINDOW, entry_point="resume")

        # Zero mutation: seat still vacant at epoch 1, run status untouched,
        # no loser registry row, no new ledger rows.
        seat = _seat_row(engine)
        assert seat["leader_worker_id"] is None
        assert seat["leader_epoch"] == 1
        with engine.connect() as conn:
            assert conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == RUN_ID)).scalar_one() == terminal_status
            assert conn.execute(select(run_workers_table.c.worker_id).where(run_workers_table.c.worker_id == loser)).one_or_none() is None
        assert _events(engine) == events_before

    @pytest.mark.parametrize("entry_point", _FINALIZING_ENTRY_POINTS)
    @pytest.mark.parametrize("ended_status", _ENDED_STATUSES)
    def test_finalizing_takeover_refuses_a_run_that_is_no_longer_running(
        self, engine: Tier1Engine, repo: RunCoordinationRepository, entry_point: TakeoverEntryPoint, ended_status: str
    ) -> None:
        """Every takeover that is not a resume or a prepared restart finalizes only a running run.

        A vacant seat on an ended run is refused with zero mutation. A
        succeeded run gets the same plain refusal, not the immutable-success
        AuditIntegrityError.
        """
        _seed_run(engine, status=ended_status)
        token_a = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        repo.release_seat(token=token_a)
        before = _coordination_image(engine)

        with pytest.raises(NonResumableRunError) as exc_info:
            repo.acquire_run_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point=entry_point)

        assert exc_info.value.cause is ResumeRefusalCause.RUN_NOT_RUNNING
        assert _coordination_image(engine) == before

    @pytest.mark.parametrize("entry_point", get_args(TakeoverEntryPoint))
    def test_every_takeover_of_a_running_run_with_a_lapsed_seat_is_admitted(
        self, engine: Tier1Engine, repo: RunCoordinationRepository, entry_point: TakeoverEntryPoint
    ) -> None:
        _seed_run(engine, status="running")
        register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        _expire_seat(engine)

        token = repo.acquire_run_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point=entry_point)

        assert token.leader_epoch == 2
        with engine.connect() as conn:
            assert conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == RUN_ID)).scalar_one() == "running"

    @pytest.mark.parametrize("entry_point", _REVIVING)
    @pytest.mark.parametrize("ended_status", ["failed", "interrupted"])
    def test_resuming_takeovers_still_flip_an_ended_run_to_running(
        self, engine: Tier1Engine, repo: RunCoordinationRepository, entry_point: TakeoverEntryPoint, ended_status: str
    ) -> None:
        """Only a resume or a prepared restart takes over an ended run, flipping it to running."""
        _seed_run(engine, status=ended_status)
        token_a = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        repo.release_seat(token=token_a)

        token = repo.acquire_run_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point=entry_point)

        assert token.leader_epoch == 2
        with engine.connect() as conn:
            assert conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == RUN_ID)).scalar_one() == "running"

    @pytest.mark.parametrize("entry_point", _REVIVING)
    @pytest.mark.parametrize("terminal_status", ["completed", "completed_with_failures", "empty"])
    def test_resuming_takeovers_of_a_succeeded_run_hit_the_immutable_success_backstop(
        self, engine: Tier1Engine, repo: RunCoordinationRepository, entry_point: TakeoverEntryPoint, terminal_status: str
    ) -> None:
        _seed_run(engine, status=terminal_status)
        token_a = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        repo.release_seat(token=token_a)
        before = _coordination_image(engine)

        with pytest.raises(AuditIntegrityError, match="Successful terminal runs are immutable"):
            repo.acquire_run_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point=entry_point)

        assert _coordination_image(engine) == before

    @pytest.mark.parametrize("status", ["running", "failed", "interrupted"])
    def test_unknown_entry_point_is_refused_before_any_read_or_write(
        self, engine: Tier1Engine, repo: RunCoordinationRepository, status: str
    ) -> None:
        """The entry point is recorded verbatim, so a label outside the closed set never takes a seat."""
        _seed_run(engine, status=status)
        register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        _expire_seat(engine)
        before = _coordination_image(engine)

        with pytest.raises(AuditIntegrityError, match="Unknown run-leadership takeover entry point 'cli-resume-test'"):
            repo.acquire_run_leadership(
                run_id=RUN_ID,
                worker_id=mint_worker_id(RUN_ID),
                window_seconds=WINDOW,
                entry_point=cast(TakeoverEntryPoint, "cli-resume-test"),
            )

        assert _coordination_image(engine) == before


class TestAcquireExportLeadership:
    """ADR-048 §4: re-driving a finalized run's audit export takes the seat first — a separate arm from the resume takeover."""

    def test_reconciliation_status_race_refuses_without_mutation(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="interrupted")
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        repo.release_seat(token=token)
        before = _coordination_image(engine)
        with pytest.raises(NonResumableRunError) as exc_info:
            repo.acquire_reconciliation_leadership(
                run_id=RUN_ID,
                worker_id=mint_worker_id(RUN_ID),
                window_seconds=WINDOW,
                expected_status=RunStatus.FAILED,
            )
        assert exc_info.value.cause is ResumeRefusalCause.TERMINAL_STATUS_CHANGED
        assert _coordination_image(engine) == before

    @pytest.mark.parametrize("terminal_status", ["completed", "completed_with_failures", "empty", "failed", "interrupted"])
    def test_vacant_seat_on_terminal_run_is_taken_without_a_status_flip(
        self, engine: Tier1Engine, repo: RunCoordinationRepository, terminal_status: str
    ) -> None:
        _seed_run(engine, status=terminal_status)
        leader_a = mint_worker_id(RUN_ID)
        token_a = register_run_leader(repo, run_id=RUN_ID, worker_id=leader_a, window_seconds=WINDOW)
        repo.release_seat(token=token_a)
        events_before = _events(engine)

        exporter = mint_worker_id(RUN_ID)
        before = landscape_database_now(engine)
        token = repo.acquire_export_leadership(run_id=RUN_ID, worker_id=exporter, window_seconds=WINDOW)
        after = landscape_database_now(engine)

        assert token == CoordinationToken(run_id=RUN_ID, worker_id=exporter, leader_epoch=2)
        seat = _seat_row(engine)
        assert seat["leader_worker_id"] == exporter
        assert seat["leader_epoch"] == 2
        assert_stamped_between(
            cast(datetime, seat["leader_heartbeat_expires_at"]), start=before, end=after, offset=timedelta(seconds=WINDOW)
        )
        worker = _worker_row(engine, exporter)
        assert worker["role"] == "leader"
        assert worker["status"] == "active"
        assert worker["entry_point"] == "export"
        new_events = _events(engine)[len(events_before) :]
        assert [event["event_type"] for event in new_events] == ["worker_register", "leader_acquire"]
        assert all(event["worker_id"] == exporter and event["leader_epoch"] == 2 for event in new_events)
        with engine.connect() as conn:
            run = conn.execute(select(runs_table.c.status, runs_table.c.completed_at).where(runs_table.c.run_id == RUN_ID)).one()
        assert run.status == terminal_status, "the export seat NEVER touches runs.status"

    def test_running_run_is_refused_with_zero_mutation(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        """A RUNNING run belongs to its leader; an export re-drive is not a takeover instrument."""
        _seed_run(engine, status="running")
        token_a = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        repo.release_seat(token=token_a)
        image_before = _coordination_image(engine)

        with pytest.raises(NonResumableRunError, match="not terminal") as excinfo:
            repo.acquire_export_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)

        assert excinfo.value.cause is ResumeRefusalCause.RUN_NOT_FINALIZED
        assert _coordination_image(engine) == image_before

    def test_live_seat_is_refused_with_zero_mutation(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="completed")
        holder = mint_worker_id(RUN_ID)
        register_run_leader(repo, run_id=RUN_ID, worker_id=holder, window_seconds=WINDOW)
        image_before = _coordination_image(engine)

        with pytest.raises(NonResumableRunError) as excinfo:
            repo.acquire_export_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)

        assert "run leadership is held by" in str(excinfo.value)
        assert holder in str(excinfo.value)
        assert excinfo.value.cause is ResumeRefusalCause.LEADER_LIVE
        assert _coordination_image(engine) == image_before

    def test_expired_dead_leader_is_evicted_by_the_export_seat(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="failed")
        dead = mint_worker_id(RUN_ID)
        register_run_leader(repo, run_id=RUN_ID, worker_id=dead, window_seconds=WINDOW)
        _expire_seat(engine)
        events_before = _events(engine)

        exporter = mint_worker_id(RUN_ID)
        token = repo.acquire_export_leadership(run_id=RUN_ID, worker_id=exporter, window_seconds=WINDOW)

        assert token.leader_epoch == 2
        assert _worker_row(engine, dead)["status"] == "evicted"
        new_events = _events(engine)[len(events_before) :]
        assert [event["event_type"] for event in new_events] == ["worker_evict", "worker_register", "leader_acquire"]
        with engine.connect() as conn:
            assert conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == RUN_ID)).scalar_one() == "failed"

    def test_missing_seat_row_is_audit_corruption(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="completed")
        with pytest.raises(AuditIntegrityError, match="no run_coordination seat row"):
            repo.acquire_export_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)

    def test_export_seat_is_vacated_by_release_seat(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="completed")
        token_a = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        repo.release_seat(token=token_a)
        exporter = mint_worker_id(RUN_ID)
        token = repo.acquire_export_leadership(run_id=RUN_ID, worker_id=exporter, window_seconds=WINDOW)

        repo.release_seat(token=token)

        seat = _seat_row(engine)
        assert seat["leader_worker_id"] is None
        assert seat["leader_epoch"] == 2
        assert _worker_row(engine, exporter)["status"] == "departed"


class TestIdentityEviction:
    """§B.4 correction 1: the incumbent is evicted by identity, never by liveness."""

    def test_deposed_leader_evicted_even_with_fresh_worker_heartbeat(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="failed")
        leader_a = mint_worker_id(RUN_ID)
        register_run_leader(repo, run_id=RUN_ID, worker_id=leader_a, window_seconds=WINDOW)
        # The dangerous skew: seat clock expired, worker-row clock FRESH.
        _expire_seat(engine)
        with engine.begin() as conn:
            conn.execute(
                update(run_workers_table)
                .where(run_workers_table.c.worker_id == leader_a)
                .values(heartbeat_expires_at=read_landscape_transaction_time(conn) + timedelta(seconds=3600))
            )

        leader_b = mint_worker_id(RUN_ID)
        before = landscape_database_now(engine)
        repo.acquire_run_leadership(run_id=RUN_ID, worker_id=leader_b, window_seconds=WINDOW, entry_point="resume")
        after = landscape_database_now(engine)

        deposed = _worker_row(engine, leader_a)
        assert deposed["status"] == "evicted"
        assert_stamped_between(cast(datetime, deposed["evicted_at"]), start=before, end=after)
        assert deposed["evicted_by_worker_id"] == leader_b
        evict_events = [e for e in _events(engine) if e["event_type"] == "worker_evict"]
        assert len(evict_events) == 1
        assert evict_events[0]["worker_id"] == leader_a

    def test_takeover_never_bulk_evicts_followers(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        """§B.4 correction 2: a stale-heartbeat follower survives the takeover."""
        _seed_run(engine, status="failed")
        register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        _expire_seat(engine)
        stale_follower = mint_worker_id(RUN_ID)
        _seed_follower(engine, stale_follower, heartbeat_expires_at=landscape_database_now(engine) - timedelta(seconds=3600))  # long dead

        repo.acquire_run_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point="resume")

        follower = _worker_row(engine, stale_follower)
        assert follower["status"] == "active"  # housekeeping eviction is slice 4, under the full §C.2 predicate


class TestVerifyAndExtendLeaderFence:
    """§C.4: the verify-and-extend UPDATE CAS — identity+epoch only, never expiry."""

    def test_fence_hit_extends_seat_as_side_effect(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)

        with begin_write(engine) as conn:
            database_now = read_landscape_transaction_time(conn)
            verify_and_extend_leader_fence(conn, token=token, window_seconds=WINDOW, verb="test_verb")

        seat = _seat_row(engine)
        # The deadline and the stamp come from the database's own clock, never
        # from a caller's ``now`` (ADR-047); SQLite stamps whole seconds.
        assert_deadline_within(cast(datetime, seat["leader_heartbeat_expires_at"]), database_now + timedelta(seconds=WINDOW))
        assert_deadline_within(cast(datetime, seat["updated_at"]), database_now)

    def test_fence_passes_for_lapsed_but_uncontested_seat(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        """An idle N=1 leader whose seat lapsed mid-run still passes its own fence.

        The predicate is identity+epoch only — there is no heartbeat thread
        until slice 4, so expiry must NOT be part of the fence; every fenced
        verb doubles as the seat heartbeat instead.
        """
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        _expire_seat(engine)

        with begin_write(engine) as conn:
            database_now = read_landscape_transaction_time(conn)
            verify_and_extend_leader_fence(conn, token=token, window_seconds=WINDOW, verb="test_verb")

        seat = _seat_row(engine)  # revived: the fenced verb re-heartbeated the seat
        assert_deadline_within(cast(datetime, seat["leader_heartbeat_expires_at"]), database_now + timedelta(seconds=WINDOW))

    def test_fence_miss_on_stale_epoch_raises_leadership_lost(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="failed")
        stale = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        # The in-DB image of a takeover: bump the epoch directly (§H doctrine).
        with engine.begin() as conn:
            conn.execute(
                update(run_coordination_table).where(run_coordination_table.c.run_id == RUN_ID).values(leader_epoch=stale.leader_epoch + 1)
            )

        with begin_write(engine) as conn, pytest.raises(RunLeadershipLostError) as excinfo:
            verify_and_extend_leader_fence(conn, token=stale, window_seconds=WINDOW, verb="complete_run")
        err = excinfo.value
        assert err.run_id == RUN_ID
        assert err.worker_id == stale.worker_id
        assert err.leader_epoch == stale.leader_epoch
        assert err.verb == "complete_run"

    def test_fence_miss_on_foreign_worker_identity(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        foreign = CoordinationToken(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), leader_epoch=1)

        with begin_write(engine) as conn, pytest.raises(RunLeadershipLostError):
            verify_and_extend_leader_fence(conn, token=foreign, window_seconds=WINDOW, verb="save_checkpoint")


class TestFencedLeaderTransaction:
    """fenced_leader_transaction: rollback + fresh-connection fence_refusal event."""

    def test_fence_hit_commits_payload(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)

        probe = mint_worker_id(RUN_ID)
        with fenced_leader_transaction(engine, token=token, window_seconds=WINDOW, verb="test_verb") as conn:
            conn.execute(
                insert(run_workers_table).values(
                    worker_id=probe,
                    run_id=RUN_ID,
                    role="follower",
                    status="active",
                    registered_at=NOW,
                    heartbeat_expires_at=NOW,
                )
            )
        assert _worker_row(engine, probe)["status"] == "active"

    def test_fence_miss_rolls_back_and_events_refusal_on_fresh_connection(
        self, engine: Tier1Engine, repo: RunCoordinationRepository
    ) -> None:
        """The refused payload txn rolls back; the fence_refusal event survives it."""
        _seed_run(engine)
        stale = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        with engine.begin() as conn:
            conn.execute(update(run_coordination_table).where(run_coordination_table.c.run_id == RUN_ID).values(leader_epoch=99))
        probe = mint_worker_id(RUN_ID)

        with (
            pytest.raises(RunLeadershipLostError),
            fenced_leader_transaction(engine, token=stale, window_seconds=WINDOW, verb="ingest_source_row") as conn,
        ):
            conn.execute(  # pragma: no cover — the fence refuses before the body runs
                insert(run_workers_table).values(
                    worker_id=probe,
                    run_id=RUN_ID,
                    role="follower",
                    status="active",
                    registered_at=NOW,
                    heartbeat_expires_at=NOW,
                )
            )

        # Zero payload mutation...
        with engine.connect() as conn:
            assert conn.execute(select(run_workers_table.c.worker_id).where(run_workers_table.c.worker_id == probe)).one_or_none() is None
        # ...but the refusal IS attributed, durably, despite the rollback.
        refusals = [e for e in _events(engine) if e["event_type"] == "fence_refusal"]
        assert len(refusals) == 1
        assert refusals[0]["worker_id"] == stale.worker_id
        assert refusals[0]["leader_epoch"] == stale.leader_epoch
        assert "ingest_source_row" in str(refusals[0]["context_json"])
        # The seat itself is untouched by the refused fence.
        assert _seat_row(engine)["leader_epoch"] == 99

    def test_record_fence_refusal_is_best_effort_never_raises(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        """A failing ledger insert (FK: run does not exist) is swallowed and logged."""
        repo.record_fence_refusal(run_id="run-that-does-not-exist", worker_id="worker:x:0", leader_epoch=1, verb="v", now=NOW)
        with engine.connect() as conn:
            count = conn.execute(select(run_coordination_events_table.c.seq)).all()
        assert count == []


class TestWriteLockHeld:
    """§B.4 BUSY discrimination: a held write lock is NOT 'leadership held'."""

    def test_unreadable_worker_roster_emits_diagnostic(
        self, engine: Tier1Engine, repo: RunCoordinationRepository, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        failure = OperationalError("worker roster query", None, OSError("registry unavailable"))

        def fail_connect() -> None:
            raise failure

        monkeypatch.setattr(engine, "connect", fail_connect)
        assert repo._read_registered_workers(RUN_ID) == ()
        record = next(record for record in caplog.records if "could not read run_workers roster" in record.message)
        assert record.exc_info is not None
        assert record.exc_info[1] is failure

    def test_worker_roster_programmer_failure_propagates(
        self, engine: Tier1Engine, repo: RunCoordinationRepository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failure = ValueError("broken connection adapter")

        def fail_connect() -> None:
            raise failure

        monkeypatch.setattr(engine, "connect", fail_connect)
        with pytest.raises(ValueError, match="broken connection adapter") as caught:
            repo._read_registered_workers(RUN_ID)
        assert caught.value is failure

    def test_acquire_raises_write_lock_held_with_structured_worker_forensics(
        self, engines: tuple[Tier1Engine, Tier1Engine], repo: RunCoordinationRepository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine, holder_engine = engines
        _seed_run(engine, status="failed")
        leader_a = mint_worker_id(RUN_ID)
        register_run_leader(repo, run_id=RUN_ID, worker_id=leader_a, window_seconds=WINDOW)

        # Shrink busy_timeout for the repo engine's FUTURE connections so the
        # BEGIN IMMEDIATE poll fails fast instead of taking the full 5000 ms,
        # and the window for which the takeover asks again.
        monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 0.2)

        @event.listens_for(engine, "connect")
        def _shrink_busy_timeout(dbapi_connection: object, _record: object) -> None:
            cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
            cursor.execute("PRAGMA busy_timeout=200")
            cursor.close()

        engine.dispose()  # recycle pooled connections so the listener applies
        try:
            # A live-or-frozen peer holds the WAL write lock (BEGIN IMMEDIATE
            # taken at BEGIN by the slice-1 write-intent discipline).
            with begin_write(holder_engine), pytest.raises(WriteLockHeldError) as excinfo:
                repo.acquire_run_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point="resume")
        finally:
            event.remove(engine, "connect", _shrink_busy_timeout)

        err = excinfo.value
        assert err.run_id == RUN_ID
        roster = {w.worker_id: w for w in err.workers}
        assert leader_a in roster
        assert roster[leader_a].pid == os.getpid()
        assert roster[leader_a].role == "leader"
        assert str(os.getpid()) not in str(err)
        assert leader_a not in str(err)
        # Distinct failure mode: NOT NonResumableRunError, and zero mutation.
        assert _seat_row(engine)["leader_epoch"] == 1


class TestReleaseSeatAndSeatHolder:
    def test_release_vacates_seat_departs_worker_and_events(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)

        before = landscape_database_now(engine)
        assert repo.release_seat(token=token) is SeatReleaseOutcome.RELEASED
        after = landscape_database_now(engine)

        seat = _seat_row(engine)
        assert seat["leader_worker_id"] is None
        assert seat["leader_heartbeat_expires_at"] is None
        worker = _worker_row(engine, token.worker_id)
        assert worker["status"] == "departed"
        assert_stamped_between(cast(datetime, worker["departed_at"]), start=before, end=after)
        assert [e["event_type"] for e in _events(engine)][-1] == "leader_release"

    def test_release_is_idempotent(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        repo.release_seat(token=token)
        events_after_first = _events(engine)
        seat_after_first = _seat_row(engine)
        worker_after_first = _worker_row(engine, token.worker_id)

        assert repo.release_seat(token=token) is SeatReleaseOutcome.FENCE_REFUSED  # the fence refuses the vacated seat

        # Zero mutation; the only new row is the fence's own refusal evidence.
        assert _seat_row(engine) == seat_after_first
        assert _worker_row(engine, token.worker_id) == worker_after_first
        new_events = _events(engine)[len(events_after_first) :]
        assert [(e["event_type"], e["worker_id"], e["leader_epoch"]) for e in new_events] == [
            ("fence_refusal", token.worker_id, token.leader_epoch)
        ]
        assert json.loads(str(new_events[0]["context_json"])) == {"verb": "release_seat"}

    def test_release_with_stale_epoch_is_zero_mutation(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        seat_before = _seat_row(engine)
        worker_before = _worker_row(engine, token.worker_id)
        events_before = _events(engine)

        repo.release_seat(
            token=CoordinationToken(run_id=RUN_ID, worker_id=token.worker_id, leader_epoch=token.leader_epoch + 1),
        )

        assert _seat_row(engine) == seat_before
        assert _worker_row(engine, token.worker_id) == worker_before
        # The stale epoch is refused by the leader fence: zero mutation plus
        # exactly one fence_refusal row carrying the stale epoch.
        new_events = _events(engine)[len(events_before) :]
        assert [(e["event_type"], e["worker_id"], e["leader_epoch"]) for e in new_events] == [
            ("fence_refusal", token.worker_id, token.leader_epoch + 1)
        ]
        assert json.loads(str(new_events[0]["context_json"])) == {"verb": "release_seat"}

    def test_release_with_foreign_worker_is_zero_mutation(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        foreign_run_id = "run-coord-foreign"
        _seed_run(engine)
        _seed_run(engine, run_id=foreign_run_id)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        foreign = register_run_leader(
            repo,
            run_id=foreign_run_id,
            worker_id=mint_worker_id(foreign_run_id),
            window_seconds=WINDOW,
        )
        seat_before = {RUN_ID: _seat_row(engine), foreign_run_id: _seat_row(engine, foreign_run_id)}
        workers_before = {
            token.worker_id: _worker_row(engine, token.worker_id),
            foreign.worker_id: _worker_row(engine, foreign.worker_id),
        }
        events_before = {RUN_ID: _events(engine), foreign_run_id: _events(engine, foreign_run_id)}

        repo.release_seat(
            token=CoordinationToken(run_id=RUN_ID, worker_id=foreign.worker_id, leader_epoch=token.leader_epoch),
        )

        assert {RUN_ID: _seat_row(engine), foreign_run_id: _seat_row(engine, foreign_run_id)} == seat_before
        assert {
            token.worker_id: _worker_row(engine, token.worker_id),
            foreign.worker_id: _worker_row(engine, foreign.worker_id),
        } == workers_before
        # The foreign identity is refused by RUN_ID's leader fence: the refusal
        # is evidenced under RUN_ID (the run it claimed), the foreign run is
        # untouched.
        assert _events(engine, foreign_run_id) == events_before[foreign_run_id]
        new_events = _events(engine)[len(events_before[RUN_ID]) :]
        assert [(e["event_type"], e["worker_id"], e["leader_epoch"]) for e in new_events] == [
            ("fence_refusal", foreign.worker_id, token.leader_epoch)
        ]

    def test_release_requires_active_membership_in_token_run(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        """A seat identity cannot authorize departure of membership owned by another run.

        The seat passes its own epoch fence, so the missing run-scoped active
        membership is a durable-image contradiction rather than a race: nothing
        departs or evicts a leader's own row while it holds the seat. It must
        fail closed with ``AuditIntegrityError`` — never return quietly — while
        still leaving zero durable mutation behind.
        """
        foreign_run_id = "run-coord-foreign-membership"
        _seed_run(engine)
        _seed_run(engine, run_id=foreign_run_id)
        original = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        foreign = register_run_leader(
            repo,
            run_id=foreign_run_id,
            worker_id=mint_worker_id(foreign_run_id),
            window_seconds=WINDOW,
        )
        # Construct the inconsistent durable image the repository predicate
        # must fail closed against: RUN_ID's seat names another run's worker.
        with engine.begin() as conn:
            conn.execute(
                update(run_coordination_table).where(run_coordination_table.c.run_id == RUN_ID).values(leader_worker_id=foreign.worker_id)
            )
        seat_before = {RUN_ID: _seat_row(engine), foreign_run_id: _seat_row(engine, foreign_run_id)}
        workers_before = {
            original.worker_id: _worker_row(engine, original.worker_id),
            foreign.worker_id: _worker_row(engine, foreign.worker_id),
        }
        events_before = {RUN_ID: _events(engine), foreign_run_id: _events(engine, foreign_run_id)}

        with pytest.raises(AuditIntegrityError, match="no active run_workers row"):
            repo.release_seat(
                token=CoordinationToken(run_id=RUN_ID, worker_id=foreign.worker_id, leader_epoch=original.leader_epoch),
            )

        assert {RUN_ID: _seat_row(engine), foreign_run_id: _seat_row(engine, foreign_run_id)} == seat_before
        assert {
            original.worker_id: _worker_row(engine, original.worker_id),
            foreign.worker_id: _worker_row(engine, foreign.worker_id),
        } == workers_before
        assert {RUN_ID: _events(engine), foreign_run_id: _events(engine, foreign_run_id)} == events_before

    def test_vacant_seat_is_acquirable_at_next_epoch(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        """The CAS's vacant-seat arm: release then re-acquire without waiting for expiry."""
        _seed_run(engine, status="failed")
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        repo.release_seat(token=token)

        new_token = repo.acquire_run_leadership(
            run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point="resume"
        )
        assert new_token.leader_epoch == 2
        # No incumbent to evict on the vacant-seat arm.
        assert [e for e in _events(engine) if e["event_type"] == "worker_evict"] == []

    def test_seat_holder_views(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        assert repo.seat_holder(run_id=RUN_ID) is None  # no seat row yet

        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        live = repo.seat_holder(run_id=RUN_ID)
        assert live is not None
        assert live.leader_worker_id == token.worker_id
        assert live.leader_epoch == 1
        assert live.seat_live is True

        _expire_seat(engine)
        lapsed = repo.seat_holder(run_id=RUN_ID)
        assert lapsed is not None
        assert lapsed.seat_live is False  # dead seat: the slice-4 admissible-takeover signal

        repo.release_seat(token=token)
        assert repo.seat_holder(run_id=RUN_ID) is None  # vacant

    def test_require_seat_refuses_only_a_run_without_a_seat(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        with pytest.raises(AuditIntegrityError, match="no coordination seat"):
            repo.require_seat(run_id=RUN_ID)

        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        repo.require_seat(run_id=RUN_ID)
        _expire_seat(engine)
        repo.require_seat(run_id=RUN_ID)
        repo.release_seat(token=token)
        repo.require_seat(run_id=RUN_ID)  # a vacant seat is still the run's seat

    def test_live_leader_returns_only_a_live_seat(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        # live_leader is the liveness read: a lapsed seat's incumbent is not a live leader.
        _seed_run(engine)
        assert repo.live_leader(run_id=RUN_ID) is None  # no seat row yet

        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        holder = repo.seat_holder(run_id=RUN_ID)
        live = repo.live_leader(run_id=RUN_ID)
        assert holder is not None
        assert type(live) is LiveLeader
        assert (live.run_id, live.leader_worker_id, live.leader_epoch, live.leader_heartbeat_expires_at) == (
            holder.run_id,
            holder.leader_worker_id,
            holder.leader_epoch,
            holder.leader_heartbeat_expires_at,
        )

        _expire_seat(engine)
        lapsed = repo.seat_holder(run_id=RUN_ID)
        assert lapsed is not None
        assert lapsed.seat_live is False  # the incumbent is still seated
        assert repo.live_leader(run_id=RUN_ID) is None

        repo.release_seat(token=token)
        assert repo.live_leader(run_id=RUN_ID) is None  # vacant


class TestRegistryVerbs:
    """Minimal correctness for the slice-4/5-consumed registry surfaces."""

    def test_worker_heartbeat_leader_beats_both_rows(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        # Age both deadlines so the beat's database-time refresh is observable.
        with engine.begin() as conn:
            aged = read_landscape_transaction_time(conn) + timedelta(seconds=WINDOW / 2)
            conn.execute(
                update(run_workers_table).where(run_workers_table.c.worker_id == token.worker_id).values(heartbeat_expires_at=aged)
            )
            conn.execute(
                update(run_coordination_table).where(run_coordination_table.c.run_id == RUN_ID).values(leader_heartbeat_expires_at=aged)
            )

        before = landscape_database_now(engine)
        snapshot = repo.worker_heartbeat(member_token=token.membership, window_seconds=WINDOW)
        after = landscape_database_now(engine)

        assert snapshot.worker_active is True
        assert snapshot.leader_worker_id == token.worker_id
        assert snapshot.leader_epoch == 1
        assert snapshot.seat_live is True
        window = timedelta(seconds=WINDOW)
        assert_stamped_between(
            cast(datetime, _worker_row(engine, token.worker_id)["heartbeat_expires_at"]), start=before, end=after, offset=window
        )
        seat = _seat_row(engine)
        assert_stamped_between(cast(datetime, seat["leader_heartbeat_expires_at"]), start=before, end=after, offset=window)
        assert_stamped_between(cast(datetime, seat["updated_at"]), start=before, end=after)

    def test_worker_heartbeat_cas_miss_after_eviction(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="failed")
        deposed = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        _expire_seat(engine)
        usurper = mint_worker_id(RUN_ID)
        repo.acquire_run_leadership(run_id=RUN_ID, worker_id=usurper, window_seconds=WINDOW, entry_point="resume")

        events_before = _events(engine)
        snapshot = repo.worker_heartbeat(member_token=deposed.membership, window_seconds=WINDOW)

        assert snapshot == WorkerMembershipLost(member_token=deposed.membership)
        # The takeover evicted the deposed leader's row, so its beat is a
        # membership-fence refusal: one evidence row, leader_epoch NULL.
        refusals = _events(engine)[len(events_before) :]
        assert [(e["event_type"], e["worker_id"], e["leader_epoch"]) for e in refusals] == [("fence_refusal", deposed.worker_id, None)]
        assert json.loads(str(refusals[0]["context_json"])) == {"fence": "membership", "verb": "worker_heartbeat"}

    def test_admit_follower_happy_path_and_refusals(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="running")
        register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)

        follower = mint_worker_id(RUN_ID)
        member = repo.admit_follower(run_id=RUN_ID, worker_id=follower, config_hash=fake_sha256("config"), window_seconds=WINDOW)
        assert member == WorkerMembershipToken(run_id=RUN_ID, worker_id=follower)
        worker = _worker_row(engine, follower)
        assert worker["role"] == "follower"
        assert worker["status"] == "active"
        assert worker["entry_point"] == "join"

        with pytest.raises(JoinRefusedError, match="does not match"):
            repo.admit_follower(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), config_hash=fake_sha256("other"), window_seconds=WINDOW)
        _expire_seat(engine)  # seat liveness is judged against the database clock
        with pytest.raises(JoinRefusedError, match="no live leader"):
            repo.admit_follower(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), config_hash=fake_sha256("config"), window_seconds=WINDOW)
        _seed_run(engine, run_id="run-terminal", status="completed")
        with pytest.raises(JoinRefusedError, match="terminal"):
            repo.admit_follower(
                run_id="run-terminal", worker_id=mint_worker_id("run-terminal"), config_hash=fake_sha256("config"), window_seconds=WINDOW
            )

    def test_depart_worker_idempotent_cas(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="running")
        register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        follower = mint_worker_id(RUN_ID)
        member = repo.admit_follower(run_id=RUN_ID, worker_id=follower, config_hash=fake_sha256("config"), window_seconds=WINDOW)

        repo.depart_worker(member_token=member)
        assert _worker_row(engine, follower)["status"] == "departed"
        departs = [e for e in _events(engine) if e["event_type"] == "worker_depart"]
        assert len(departs) == 1
        departed_row = _worker_row(engine, follower)

        # A repeat departure is refused without another transition; an unknown
        # identity is corruption because membership tokens require registration.
        repo.depart_worker(member_token=member)
        with pytest.raises(AuditIntegrityError, match="unregistered"):
            repo.depart_worker(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="worker:ghost:0"))
        assert _worker_row(engine, follower) == departed_row
        assert len([e for e in _events(engine) if e["event_type"] == "worker_depart"]) == 1
        refusals = [e for e in _events(engine) if e["event_type"] == "fence_refusal"]
        assert [(e["worker_id"], e["leader_epoch"]) for e in refusals] == [(follower, None)]
        assert {json.loads(str(e["context_json"]))["verb"] for e in refusals} == {"depart_worker"}

    def test_evict_worker_grace_predicate_and_fence(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine, status="running")
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        fresh = mint_worker_id(RUN_ID)
        stale = mint_worker_id(RUN_ID)
        database_now = landscape_database_now(engine)
        _seed_follower(engine, fresh, heartbeat_expires_at=database_now + timedelta(seconds=3600))
        _seed_follower(engine, stale, heartbeat_expires_at=database_now - timedelta(seconds=3600))

        assert repo.evict_worker(token=token, target_worker_id=fresh, grace_seconds=10, window_seconds=WINDOW) is False
        assert _worker_row(engine, fresh)["status"] == "active"

        assert repo.evict_worker(token=token, target_worker_id=stale, grace_seconds=10, window_seconds=WINDOW) is True
        evicted = _worker_row(engine, stale)
        assert evicted["status"] == "evicted"
        assert evicted["evicted_by_worker_id"] == token.worker_id

        # A deposed leader's housekeeping is fence-refused (stale epoch).
        stale_token = CoordinationToken(run_id=RUN_ID, worker_id=token.worker_id, leader_epoch=token.leader_epoch - 1)
        with pytest.raises(RunLeadershipLostError):
            repo.evict_worker(token=stale_token, target_worker_id=fresh, grace_seconds=10, window_seconds=WINDOW)


class TestRunCoordinationTruthTables:
    """Exact RC-01..07 durable images and equality/refusal boundaries."""

    def test_rc01_registration_rolls_back_seat_membership_and_first_event_when_second_event_fails(
        self,
        engine: Tier1Engine,
        repo: RunCoordinationRepository,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from elspeth.core.landscape import run_coordination_repository as coordination_module

        _seed_run(engine)
        before = _coordination_image(engine)
        real_record = coordination_module.record_coordination_event

        def fail_leader_acquire(conn, *, event_type: str, **kwargs: object) -> None:
            if event_type == "leader_acquire":
                raise RuntimeError("forced leader-acquire event failure")
            real_record(conn, event_type=event_type, **kwargs)

        monkeypatch.setattr(coordination_module, "record_coordination_event", fail_leader_acquire)

        with pytest.raises(RuntimeError, match="forced leader-acquire event failure"):
            register_run_leader(repo, run_id=RUN_ID, worker_id="leader", window_seconds=WINDOW)

        assert _coordination_image(engine) == before

    def test_rc02_takeover_expiry_equality_is_a_zero_mutation_cas_loss(
        self,
        engine: Tier1Engine,
        repo: RunCoordinationRepository,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A seat whose deadline EQUALS database time is not yet expired: the CAS predicate is strict ``<``.

        Pin the decision helper to an actual database sample so wall-clock
        advancement cannot turn equality into a different boundary case.
        PostgreSQL contention proofs separately exercise unmodified fresh reads.
        """
        _seed_run(engine, status="failed")
        incumbent = register_run_leader(repo, run_id=RUN_ID, worker_id="leader-a", window_seconds=WINDOW)
        with engine.begin() as conn:
            database_now = read_landscape_decision_time(conn)
            conn.execute(
                update(run_coordination_table)
                .where(run_coordination_table.c.run_id == RUN_ID)
                .values(leader_heartbeat_expires_at=database_now)
            )
        before = _coordination_image(engine)
        monkeypatch.setattr(coordination_module, "read_landscape_decision_time", lambda _conn: database_now)
        with pytest.raises(NonResumableRunError, match="run leadership is held by"):
            repo.acquire_run_leadership(run_id=RUN_ID, worker_id="leader-b", window_seconds=WINDOW, entry_point="resume")
        assert incumbent.leader_epoch == 1
        assert _coordination_image(engine) == before

    def test_rc02_takeover_exactly_rotates_seat_evicts_incumbent_and_records_winner(
        self,
        engine: Tier1Engine,
        repo: RunCoordinationRepository,
    ) -> None:
        _seed_run(engine, status="failed")
        incumbent = register_run_leader(repo, run_id=RUN_ID, worker_id="leader-a", window_seconds=WINDOW)
        _expire_seat(engine)

        before = landscape_database_now(engine)
        winner = repo.acquire_run_leadership(
            run_id=RUN_ID,
            worker_id="leader-b",
            window_seconds=WINDOW,
            entry_point="resume",
        )
        after = landscape_database_now(engine)

        assert winner == CoordinationToken(run_id=RUN_ID, worker_id="leader-b", leader_epoch=incumbent.leader_epoch + 1)
        seat = _seat_row(engine)
        assert seat["leader_worker_id"] == "leader-b"
        assert seat["leader_epoch"] == 2
        assert_stamped_between(
            cast(datetime, seat["leader_heartbeat_expires_at"]), start=before, end=after, offset=timedelta(seconds=WINDOW)
        )
        assert_stamped_between(cast(datetime, seat["updated_at"]), start=before, end=after)
        deposed = _worker_row(engine, "leader-a")
        assert deposed["status"] == "evicted"
        assert_stamped_between(cast(datetime, deposed["evicted_at"]), start=before, end=after)
        new_worker = _worker_row(engine, "leader-b")
        assert (new_worker["run_id"], new_worker["role"], new_worker["status"], new_worker["entry_point"]) == (
            RUN_ID,
            "leader",
            "active",
            "resume",
        )
        tail = _events(engine)[-3:]
        assert [row["event_type"] for row in tail] == ["worker_evict", "worker_register", "leader_acquire"]
        assert [row["leader_epoch"] for row in tail] == [2, 2, 2]
        assert json.loads(str(tail[0]["context_json"])) == {
            "evicted_by_worker_id": "leader-b",
            "reason": "deposed_leader_takeover",
        }
        assert json.loads(str(tail[2]["context_json"])) == {
            "deposed_leader_worker_id": "leader-a",
            "entry_point": "resume",
        }

    def test_rc03_follower_heartbeat_changes_only_its_membership_window(
        self,
        engine: Tier1Engine,
        repo: RunCoordinationRepository,
    ) -> None:
        _seed_run(engine)
        leader = register_run_leader(repo, run_id=RUN_ID, worker_id="leader", window_seconds=WINDOW)
        follower = repo.admit_follower(
            run_id=RUN_ID,
            worker_id="follower",
            config_hash=fake_sha256("config"),
            window_seconds=WINDOW,
        )
        # Age the follower's deadline so the beat's database-time refresh is observable.
        with engine.begin() as conn:
            aged = read_landscape_transaction_time(conn) + timedelta(seconds=WINDOW / 2)
            conn.execute(update(run_workers_table).where(run_workers_table.c.worker_id == "follower").values(heartbeat_expires_at=aged))
        seat_before = _seat_row(engine)
        events_before = _events(engine)
        follower_before = _worker_row(engine, "follower")

        before = landscape_database_now(engine)
        snapshot = repo.worker_heartbeat(member_token=follower, window_seconds=WINDOW)
        after = landscape_database_now(engine)

        follower_after = _worker_row(engine, "follower")
        assert_stamped_between(
            cast(datetime, follower_after.pop("heartbeat_expires_at")), start=before, end=after, offset=timedelta(seconds=WINDOW)
        )
        expected_follower = dict(follower_before)
        del expected_follower["heartbeat_expires_at"]
        assert follower_after == expected_follower
        assert _seat_row(engine) == seat_before
        assert _events(engine) == events_before
        assert snapshot.worker_active is True
        assert snapshot.worker_role == "follower"
        assert snapshot.leader_worker_id == leader.worker_id
        assert snapshot.leader_epoch == leader.leader_epoch

    def test_rc03_and_rc06_departed_member_cannot_regain_authority_by_heartbeat(
        self,
        engine: Tier1Engine,
        repo: RunCoordinationRepository,
    ) -> None:
        _seed_run(engine)
        register_run_leader(repo, run_id=RUN_ID, worker_id="leader", window_seconds=WINDOW)
        follower = repo.admit_follower(
            run_id=RUN_ID,
            worker_id="follower",
            config_hash=fake_sha256("config"),
            window_seconds=WINDOW,
        )
        departed_from = landscape_database_now(engine)
        repo.depart_worker(member_token=follower)
        departed_until = landscape_database_now(engine)
        before = _coordination_image(engine)

        snapshot = repo.worker_heartbeat(
            member_token=follower,
            window_seconds=WINDOW,
        )

        assert snapshot == WorkerMembershipLost(member_token=follower)
        # Zero mutation: the only delta is the membership fence's own refusal
        # evidence (one fence_refusal row, leader_epoch NULL, fence named).
        after = _coordination_image(engine)
        refusal = after["run_coordination_events"][-1]
        assert {**after, "run_coordination_events": after["run_coordination_events"][:-1]} == before
        assert (refusal["event_type"], refusal["worker_id"], refusal["leader_epoch"]) == ("fence_refusal", "follower", None)
        assert json.loads(str(refusal["context_json"])) == {"fence": "membership", "verb": "worker_heartbeat"}
        departed = _worker_row(engine, "follower")
        assert departed["status"] == "departed"
        assert_stamped_between(cast(datetime, departed["departed_at"]), start=departed_from, end=departed_until)
        depart_events = [row for row in _events(engine) if row["event_type"] == "worker_depart"]
        assert len(depart_events) == 1
        assert json.loads(str(depart_events[0]["context_json"])) == {}

    def test_rc04_exact_release_changes_only_current_seat_member_and_one_event(
        self,
        engine: Tier1Engine,
        repo: RunCoordinationRepository,
    ) -> None:
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id="leader", window_seconds=WINDOW)

        before = landscape_database_now(engine)
        repo.release_seat(token=token)
        after = landscape_database_now(engine)

        seat = _seat_row(engine)
        assert seat["leader_worker_id"] is None
        assert seat["leader_epoch"] == token.leader_epoch
        assert seat["leader_heartbeat_expires_at"] is None
        assert_stamped_between(cast(datetime, seat["updated_at"]), start=before, end=after)
        worker = _worker_row(engine, token.worker_id)
        assert worker["status"] == "departed"
        assert_stamped_between(cast(datetime, worker["departed_at"]), start=before, end=after)
        releases = [row for row in _events(engine) if row["event_type"] == "leader_release"]
        assert len(releases) == 1
        assert (releases[0]["worker_id"], releases[0]["leader_epoch"]) == (token.worker_id, token.leader_epoch)
        assert json.loads(str(releases[0]["context_json"])) == {"worker_row_departed": True}

    def test_rc05_follower_admission_is_exact_and_refusal_is_zero_mutation(
        self,
        engine: Tier1Engine,
        repo: RunCoordinationRepository,
    ) -> None:
        _seed_run(engine)
        leader = register_run_leader(repo, run_id=RUN_ID, worker_id="leader", window_seconds=WINDOW)

        before = landscape_database_now(engine)
        repo.admit_follower(
            run_id=RUN_ID,
            worker_id="follower",
            config_hash=fake_sha256("config"),
            window_seconds=WINDOW,
        )
        after = landscape_database_now(engine)

        follower = _worker_row(engine, "follower")
        assert (follower["run_id"], follower["role"], follower["status"], follower["entry_point"]) == (
            RUN_ID,
            "follower",
            "active",
            "join",
        )
        assert_stamped_between(cast(datetime, follower["heartbeat_expires_at"]), start=before, end=after, offset=timedelta(seconds=WINDOW))
        assert_stamped_between(cast(datetime, follower["registered_at"]), start=before, end=after)
        follower_events = [row for row in _events(engine) if row["worker_id"] == "follower"]
        assert len(follower_events) == 1
        assert follower_events[0]["event_type"] == "worker_register"
        assert follower_events[0]["leader_epoch"] is None
        assert json.loads(str(follower_events[0]["context_json"])) == {"entry_point": "join", "role": "follower"}
        assert _seat_row(engine)["leader_worker_id"] == leader.worker_id
        before_refusal = _coordination_image(engine)

        with pytest.raises(JoinRefusedError, match="does not match"):
            repo.admit_follower(
                run_id=RUN_ID,
                worker_id="rejected",
                config_hash=fake_sha256("wrong"),
                window_seconds=WINDOW,
            )

        assert _coordination_image(engine) == before_refusal

    def test_rc07_evicts_only_strictly_expired_same_run_non_leader_and_records_exact_event(
        self,
        engine: Tier1Engine,
        repo: RunCoordinationRepository,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id="leader", window_seconds=WINDOW)
        grace = 10.0
        seeded_at = landscape_database_now(engine)
        # "eligible" lapsed a minute beyond the grace threshold; "fresh" has a
        # minute of slack before database time - grace could reach it.
        _seed_follower(engine, "eligible", heartbeat_expires_at=seeded_at - timedelta(seconds=grace + 60))
        _seed_follower(engine, "fresh", heartbeat_expires_at=seeded_at - timedelta(seconds=grace - 60))

        # Keep exact equality independent of elapsed milliseconds. Only this
        # boundary arm pins the repository helper to the observed DB instant.
        with engine.connect() as conn:
            database_now = read_landscape_decision_time(conn)
        _seed_follower(engine, "equal", heartbeat_expires_at=database_now - timedelta(seconds=grace))
        with monkeypatch.context() as boundary:
            boundary.setattr(coordination_module, "read_landscape_decision_time", lambda _conn: database_now)
            assert repo.evict_worker(token=token, target_worker_id="equal", grace_seconds=grace, window_seconds=WINDOW) is False
        assert repo.evict_worker(token=token, target_worker_id="fresh", grace_seconds=grace, window_seconds=WINDOW) is False
        assert repo.evict_worker(token=token, target_worker_id=token.worker_id, grace_seconds=grace, window_seconds=WINDOW) is False
        before = landscape_database_now(engine)
        assert repo.evict_worker(token=token, target_worker_id="eligible", grace_seconds=grace, window_seconds=WINDOW) is True
        after = landscape_database_now(engine)

        assert _worker_row(engine, "equal")["status"] == "active"
        assert _worker_row(engine, "fresh")["status"] == "active"
        eligible = _worker_row(engine, "eligible")
        assert eligible["status"] == "evicted"
        assert_stamped_between(cast(datetime, eligible["evicted_at"]), start=before, end=after)
        assert eligible["evicted_by_worker_id"] == token.worker_id
        evictions = [row for row in _events(engine) if row["event_type"] == "worker_evict" and row["worker_id"] == "eligible"]
        assert len(evictions) == 1
        assert evictions[0]["leader_epoch"] == token.leader_epoch
        assert json.loads(str(evictions[0]["context_json"])) == {
            "evicted_by_worker_id": token.worker_id,
            "reason": "liveness_expired",
        }


class TestPragmaProbe:
    def test_constructor_refuses_unprobed_engine(self, tmp_path: Path) -> None:
        bare = create_engine(f"sqlite:///{tmp_path / 'bare.db'}")  # no PRAGMA configuration
        metadata.create_all(bare)
        with pytest.raises(AuditIntegrityError, match="not opened through LandscapeDB"):
            RunCoordinationRepository(Tier1Engine(bare))
        bare.dispose()

    def test_postgresql_engine_does_not_run_sqlite_pragma_probe(self) -> None:
        engine = Tier1Engine(cast(Engine, _PostgresEngineWithoutPragmas()))

        repo = RunCoordinationRepository(engine)

        assert isinstance(repo, RunCoordinationRepository)


class TestEventLedgerDiscipline:
    def test_same_transaction_eventing_rolls_back_with_state_change(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        """Loser CAS leaves NO leader_acquire/worker_register ghost events."""
        _seed_run(engine, status="failed")
        register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        before = [e["event_id"] for e in _events(engine)]

        with pytest.raises(NonResumableRunError):
            repo.acquire_run_leadership(run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW, entry_point="resume")

        assert [e["event_id"] for e in _events(engine)] == before

    def test_event_id_dedup_is_enforced_by_unique_index(self, engine: Tier1Engine, repo: RunCoordinationRepository) -> None:
        _seed_run(engine)
        token = register_run_leader(repo, run_id=RUN_ID, worker_id=mint_worker_id(RUN_ID), window_seconds=WINDOW)
        existing = _events(engine)[0]
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(
                insert(run_coordination_events_table).values(
                    event_id=existing["event_id"],
                    run_id=RUN_ID,
                    event_type="worker_register",
                    worker_id=token.worker_id,
                    leader_epoch=1,
                    recorded_at=NOW,
                    context_json="{}",
                )
            )
