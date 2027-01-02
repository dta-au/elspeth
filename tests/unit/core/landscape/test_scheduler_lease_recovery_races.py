"""Characterization tests for lease-recovery races and mid-sweep crash atomicity.

Ticket elspeth-0bae6d8a52, items (c) and (d). These tests pin the durable,
journal-level guarantees of ``TokenSchedulerRepository.recover_expired_leases``
and ``claim_ready`` under deterministic interleavings against a REAL
file-backed Tier-1 SQLite database (two engine handles on the same file —
``:memory:`` cannot be shared across engines):

(c) ``recover_expired_leases`` racing a concurrent ``claim_ready`` for the
    same item. The invariant under test is *exactly one effective owner and a
    consistent attempt count — never a lost item, never a double-bump*. Three
    deterministic interleavings are pinned:

    1. A claimant probing AFTER the sweep's batch UPDATE has executed but
       BEFORE the sweep transaction commits is excluded at its own ``BEGIN
       IMMEDIATE`` with the retryable "database is locked" error — the
       uncommitted READY row is unobservable by construction. After the
       sweep commits, the rotated attempt is claimable.
    2. A second connection using the same leader token attempting recovery inside that same
       window is likewise lock-excluded; the caller's sweep wins, and the
       peer's serialized retry returns 0 cleanly (records no event) — the
       attempt is bumped exactly once, never twice.
    3. The mirror-image window inside ``claim_ready``: a peer claim inside
       the caller claim's SELECT→CAS window is lock-excluded; the caller
       wins and the peer's retry returns ``None`` cleanly (no
       ``AuditIntegrityError``), leaving a single lease owner and an
       unchanged attempt.

    SQLite serialization note — UPDATED for the option-c slice-1 write-intent
    discipline (ADR-030 §D5): every scheduler write transaction now begins
    with ``BEGIN IMMEDIATE``, taking the single WAL write lock AT BEGIN. The
    old SELECT->UPDATE window — in which a second engine could COMMIT a
    competing claim/recovery before the caller's first batch UPDATE — no
    longer exists: a peer write transaction attempted inside that window is
    excluded at its own ``BEGIN IMMEDIATE`` with the retryable
    "database is locked" ``OperationalError`` (after its ``busy_timeout``
    poll). These tests therefore pin LOCK EXCLUSION inside the window plus
    the clean serialized loser path immediately after commit (recovery
    returns 0 / claim returns None — no ``AuditIntegrityError``, no double
    bump). The CAS predicate on the batch UPDATE remains as belt-and-braces
    and still serves same-connection interleavings; its
    ``lease_expires_at < now`` expiry leg is pinned directly by
    ``test_scheduler_recover_expired_leases_skips_pending_sink_row_with_fresh_lease``
    in tests/unit/core/test_multi_source_foundation.py.

(d) Crash mid-``recover_expired_leases`` with multiple expired items. The
    sweep runs in ONE fenced write transaction, so a crash after the item,
    scheduler-event or coordination-event batch must roll back atomically: NOTHING is
    recovered — no half-bumped item (attempt advanced but status still
    LEASED), no rotated ``work_item_id`` with stale status, no orphaned
    recovery event — and a repeated sweep then completes recovery for ALL
    items.

The interleavings are driven by SQLAlchemy ``before_cursor_execute`` /
``after_cursor_execute`` event listeners on the TEST harness side (the same
pattern as the elspeth-28aaa36a62
PENDING_SINK ABA regression test in test_multi_source_foundation.py); the
repository code under test is never monkeypatched. Every lease verb decides on
Landscape database time (ADR-047), so a test that needs an expired lease ages
the row through the database (``expire_lease``) instead of handing the verb a
clock; assertions go only through the durable scheduler journal
(``token_work_items`` columns) and the audit ``scheduler_events`` table, so
they survive the F1 durability unification that deletes the checkpoint-blob
layer.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, delete, event, insert, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from elspeth.contracts import NodeStateStatus, NodeType, RoutingMode, TerminalOutcome, TerminalPath
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import error_edge_label
from elspeth.contracts.error_hash import compute_error_hash
from elspeth.contracts.errors import (
    AuditIntegrityError,
    RunLeadershipLostError,
    RunMembershipLostError,
    SchedulerLeaseLostError,
)
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape import database
from elspeth.core.landscape.bind_budget import BIND_BUDGET_PER_STATEMENT
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler.work_items import work_item_id
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    metadata,
    nodes_table,
    rows_table,
    run_coordination_events_table,
    run_coordination_table,
    run_workers_table,
    runs_table,
    scheduler_events_table,
    token_outcomes_table,
    token_work_items_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import (
    assert_stamped_between,
    expire_lease,
    landscape_database_now,
    leader_token_for,
    lowered_sqlite_variable_limit,
    recorded_read_ordinal,
    register_test_node,
)

RUN_ID = "run-rc6-lease-races"
_RECOVERY_TOKEN = CoordinationToken(run_id=RUN_ID, worker_id="sweeper", leader_epoch=2)
# Forensic seed instant for rows/tokens/nodes. Never a lease decision input:
# every deadline a test needs is written relative to the database clock.
BASE = datetime(2026, 6, 10, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def engines(tmp_path: Path) -> Iterator[tuple[Tier1Engine, Tier1Engine]]:
    """Two independent Tier-1 engine handles onto ONE file-backed SQLite DB.

    Cross-engine interleavings need two real connections; ``:memory:``
    databases are per-engine, so the canonical in-memory helper cannot be
    shared. Both handles go through ``LandscapeDB._configure_sqlite`` +
    ``_verify_sqlite_pragmas`` so they satisfy the same Tier-1 PRAGMA
    invariants (WAL, foreign_keys=ON) as production engines.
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


def _row_payload_json() -> str:
    return TokenSchedulerRepository.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))


def _seed_run_rows_tokens(engine: Tier1Engine, token_ids: tuple[str, ...], *, leader_worker_id: str = "sweeper") -> None:
    """Insert the run, source/transform nodes, and one row per token."""
    with engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id=RUN_ID,
                started_at=BASE,
                config_hash=fake_sha256("config"),
                settings_json="{}",
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="v1",
                status="running",
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        for node_id, node_type, plugin in (
            ("source-a", NodeType.SOURCE, "csv"),
            ("normalize", NodeType.TRANSFORM, "identity"),
        ):
            conn.execute(
                insert(nodes_table).values(
                    run_id=RUN_ID,
                    node_id=node_id,
                    plugin_name=plugin,
                    node_type=node_type.value,
                    plugin_version="1.0",
                    determinism="deterministic",
                    config_hash=fake_sha256("config"),
                    config_json="{}",
                    registered_at=BASE,
                )
            )
        for worker_id in (
            "producer",
            "worker-dead",
            "dead-owner",
            "old-owner",
            "transform-owner",
            "claimant",
            "peer-claimant",
            "first-worker",
            "peer-worker",
            "sweeper",
            "redriver",
            "sink-owner",
            "leader",
        ):
            conn.execute(
                insert(run_workers_table).values(
                    worker_id=worker_id,
                    run_id=RUN_ID,
                    role="leader" if worker_id == leader_worker_id else "follower",
                    entry_point="run" if worker_id == leader_worker_id else "join",
                    status="active",
                    registered_at=BASE,
                    heartbeat_expires_at=landscape_database_now(engine) + timedelta(hours=1),
                )
            )
        conn.execute(
            insert(run_coordination_table).values(
                run_id=RUN_ID,
                leader_worker_id=leader_worker_id,
                leader_epoch=2 if leader_worker_id == "sweeper" else 1,
                leader_heartbeat_expires_at=landscape_database_now(engine) + timedelta(hours=1),
                updated_at=BASE,
            )
        )
        for ingest_sequence, token_id in enumerate(token_ids):
            row_id = f"row-{ingest_sequence}"
            conn.execute(
                insert(rows_table).values(
                    row_id=row_id,
                    run_id=RUN_ID,
                    source_node_id="source-a",
                    row_index=ingest_sequence,
                    source_row_index=ingest_sequence,
                    ingest_sequence=ingest_sequence,
                    source_read_ordinal=recorded_read_ordinal(),
                    source_data_hash=fake_sha256(f"hash-{row_id}"),
                    created_at=BASE,
                )
            )
            conn.execute(
                insert(tokens_table).values(
                    token_id=token_id,
                    row_id=row_id,
                    run_id=RUN_ID,
                    created_at=BASE,
                )
            )


def _handoff_to_recovery_leader(engine: Tier1Engine) -> None:
    """Model takeover after the former leader's redrive claim, before the tested sweep."""
    deadline = landscape_database_now(engine) + timedelta(hours=1)
    with engine.begin() as conn:
        conn.execute(
            update(run_workers_table)
            .where(run_workers_table.c.run_id == RUN_ID, run_workers_table.c.role == "leader")
            .values(role="follower")
        )
        conn.execute(
            update(run_workers_table)
            .where(run_workers_table.c.worker_id == _RECOVERY_TOKEN.worker_id)
            .values(role="leader", entry_point="resume", heartbeat_expires_at=deadline)
        )
        conn.execute(
            update(run_coordination_table)
            .where(run_coordination_table.c.run_id == RUN_ID)
            .values(
                leader_worker_id=_RECOVERY_TOKEN.worker_id,
                leader_epoch=_RECOVERY_TOKEN.leader_epoch,
                leader_heartbeat_expires_at=deadline,
            )
        )


def _enqueue_tokens(repo: TokenSchedulerRepository, token_ids: tuple[str, ...]) -> dict[str, TokenWorkItem]:
    payload = _row_payload_json()
    return {
        token_id: repo.enqueue_ready(
            member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"),
            token_id=token_id,
            row_id=f"row-{ingest_sequence}",
            node_id="normalize",
            step_index=1,
            ingest_sequence=ingest_sequence,
            row_payload_json=payload,
        )
        for ingest_sequence, token_id in enumerate(token_ids)
    }


def _expire_leases(
    engine: Tier1Engine, repo: TokenSchedulerRepository, token_ids: tuple[str, ...], *, lease_owner: str = "worker-dead"
) -> None:
    """Lease every enqueued token, then age each lease one second into the database's past."""
    for token_id in token_ids:
        claimed = repo.claim_ready(
            member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id=lease_owner), lease_owner=lease_owner, lease_seconds=30
        )
        assert claimed is not None
        assert claimed.token_id == token_id
        expire_lease(engine, claimed.work_item_id)


def _work_item_states(engine: Tier1Engine) -> dict[str, dict[str, object]]:
    with engine.connect() as conn:
        return {
            row["token_id"]: dict(row)
            for row in conn.execute(
                select(
                    token_work_items_table.c.token_id,
                    token_work_items_table.c.work_item_id,
                    token_work_items_table.c.status,
                    token_work_items_table.c.attempt,
                    token_work_items_table.c.lease_owner,
                ).where(token_work_items_table.c.run_id == RUN_ID)
            ).mappings()
        }


def _event_counts(engine: Tier1Engine) -> dict[str, int]:
    with engine.connect() as conn:
        rows = conn.execute(select(scheduler_events_table.c.event_type).where(scheduler_events_table.c.run_id == RUN_ID)).scalars()
        counts: dict[str, int] = {}
        for event_type in rows:
            counts[event_type] = counts.get(event_type, 0) + 1
    return counts


def _work_item_row(engine: Tier1Engine, token_id: str) -> dict[str, object]:
    with engine.connect() as conn:
        row = conn.execute(select(token_work_items_table).where(token_work_items_table.c.token_id == token_id)).mappings().one()
    return dict(row)


def _scheduler_events(engine: Tier1Engine, token_id: str) -> tuple[dict[str, object], ...]:
    with engine.connect() as conn:
        rows = (
            conn.execute(
                select(scheduler_events_table)
                .where(scheduler_events_table.c.run_id == RUN_ID, scheduler_events_table.c.token_id == token_id)
                .order_by(scheduler_events_table.c.seq)
            )
            .mappings()
            .all()
        )
    return tuple(dict(row) for row in rows)


def _insert_worker(engine: Tier1Engine, *, worker_id: str, status: str = "active") -> None:
    """Register a worker whose heartbeat is an hour into the DATABASE's future (registry-live)."""
    with engine.begin() as conn:
        conn.execute(
            insert(run_workers_table).values(
                worker_id=worker_id,
                run_id=RUN_ID,
                role="follower",
                status=status,
                registered_at=BASE,
                heartbeat_expires_at=landscape_database_now(engine) + timedelta(hours=1),
                departed_at=BASE if status == "departed" else None,
                evicted_at=BASE if status == "evicted" else None,
                evicted_by_worker_id="leader" if status == "evicted" else None,
            )
        )


_SINK_BUNDLE_COLUMNS = (
    "row_payload_json",
    "pending_sink_name",
    "pending_outcome",
    "pending_path",
    "pending_error_hash",
    "pending_error_message",
    "pending_decision_kind",
    "pending_decision_ref",
    "pending_decision_state_id",
    "join_group_id",
)


def _is_token_work_items_update(statement: str) -> bool:
    return statement.lstrip().upper().startswith("UPDATE TOKEN_WORK_ITEMS")


def _lower_busy_timeout(engine: Tier1Engine, monkeypatch: pytest.MonkeyPatch, ms: int = 100) -> None:
    """Shrink the pooled connection's busy_timeout, and the window for which a
    write asks again, so lock-exclusion paths fail fast in tests instead of
    waiting out the production 5000 ms and 80 s.

    The engine's QueuePool holds a single DBAPI connection under sequential
    single-threaded use, so adjusting it directly is deterministic.
    """
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", ms / 1000)
    raw = engine.raw_connection()
    try:
        driver = raw.driver_connection
        assert driver is not None
        driver.execute(f"PRAGMA busy_timeout={ms}")
    finally:
        raw.close()


def test_recovery_without_durable_leader_seat_refuses_without_item_mutation(
    engines: tuple[Tier1Engine, Tier1Engine],
) -> None:
    """A direct harness cannot recover work without a durable leader seat."""
    engine, _ = engines
    repo = TokenSchedulerRepository(engine)
    _seed_run_rows_tokens(engine, ("token-0",))
    original = _enqueue_tokens(repo, ("token-0",))["token-0"]
    _expire_leases(engine, repo, ("token-0",))
    with engine.begin() as conn:
        conn.execute(delete(run_coordination_table).where(run_coordination_table.c.run_id == RUN_ID))
        assert conn.execute(select(run_coordination_table.c.run_id)).first() is None
    before = (_work_item_states(engine), _event_counts(engine))
    with pytest.raises(RunLeadershipLostError):
        repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0)
    assert (_work_item_states(engine), _event_counts(engine)) == before
    state = _work_item_states(engine)["token-0"]
    assert state["status"] == TokenWorkStatus.LEASED.value
    assert state["attempt"] == 1
    assert state["lease_owner"] == "worker-dead"
    assert state["work_item_id"] == original.work_item_id


def test_heartbeat_membership_fence_observes_eviction_committed_immediately_before_begin(
    engines: tuple[Tier1Engine, Tier1Engine],
) -> None:
    """A peer eviction committed at heartbeat entry is part of the item CAS.

    The test hook runs before the heartbeat connection executes its
    ``BEGIN IMMEDIATE``. The peer can therefore commit the active-to-evicted
    transition first; the heartbeat then takes the writer lock and must refuse
    without extending the lease or appending scheduler events. The separate
    membership refusal event records why the operation was rejected.
    """

    heartbeat_engine, eviction_engine = engines
    repo = TokenSchedulerRepository(heartbeat_engine)
    _seed_run_rows_tokens(heartbeat_engine, ("token-0",))
    with heartbeat_engine.begin() as conn:
        conn.execute(
            insert(run_workers_table).values(
                worker_id="worker-a",
                run_id=RUN_ID,
                role="follower",
                status="active",
                registered_at=BASE,
                heartbeat_expires_at=landscape_database_now(heartbeat_engine) + timedelta(hours=1),
            )
        )
    item = _enqueue_tokens(repo, ("token-0",))["token-0"]
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="worker-a"), lease_owner="worker-a", lease_seconds=300
    )
    assert claimed is not None
    before_item = _work_item_states(heartbeat_engine)["token-0"]
    before_events = _event_counts(heartbeat_engine)
    with heartbeat_engine.connect() as conn:
        before_coordination_events = tuple(
            conn.execute(select(run_coordination_events_table.c.event_id).where(run_coordination_events_table.c.run_id == RUN_ID)).scalars()
        )

    evicted: list[bool] = []

    @event.listens_for(heartbeat_engine, "before_cursor_execute")
    def evict_before_heartbeat_begin(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        if evicted or statement.strip().upper() != "BEGIN IMMEDIATE":
            return
        with eviction_engine.begin() as peer_conn:
            result = peer_conn.execute(
                update(run_workers_table)
                .where(run_workers_table.c.worker_id == "worker-a", run_workers_table.c.status == "active")
                .values(status="evicted", evicted_at=BASE + timedelta(seconds=10), evicted_by_worker_id="worker-leader")
            )
        assert result.rowcount == 1
        evicted.append(True)

    try:
        with pytest.raises(RunMembershipLostError):
            repo.heartbeat_lease(
                member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="worker-a"),
                work_item_id=item.work_item_id,
                lease_owner="worker-a",
                lease_seconds=300,
            )
    finally:
        event.remove(heartbeat_engine, "before_cursor_execute", evict_before_heartbeat_begin)

    assert evicted == [True]
    assert _work_item_states(heartbeat_engine)["token-0"] == before_item
    assert _event_counts(heartbeat_engine) == before_events
    with heartbeat_engine.connect() as conn:
        assert conn.execute(select(run_workers_table.c.status).where(run_workers_table.c.worker_id == "worker-a")).scalar_one() == "evicted"
        coordination_events = (
            conn.execute(select(run_coordination_events_table).where(run_coordination_events_table.c.run_id == RUN_ID)).mappings().all()
        )
        assert len(coordination_events) == len(before_coordination_events) + 1
        assert tuple(row["event_id"] for row in coordination_events[:-1]) == before_coordination_events
        refusal = coordination_events[-1]
        assert (refusal["event_type"], refusal["worker_id"], refusal["leader_epoch"]) == ("fence_refusal", "worker-a", None)
        assert refusal["context_json"] == '{"fence":"membership","verb":"heartbeat_lease"}'


def test_ts03_and_aux01_claim_and_heartbeat_have_exact_durable_images(
    engines: tuple[Tier1Engine, Tier1Engine],
) -> None:
    engine, _ = engines
    repo = TokenSchedulerRepository(engine)
    _seed_run_rows_tokens(engine, ("token-0",))
    _insert_worker(engine, worker_id="worker-a")
    original = _enqueue_tokens(repo, ("token-0",))["token-0"]

    before_claim = landscape_database_now(engine)
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30
    )
    after_claim = landscape_database_now(engine)

    assert claimed is not None
    assert claimed.status is TokenWorkStatus.LEASED
    assert claimed.work_item_id == original.work_item_id
    assert claimed.attempt == original.attempt
    assert claimed.lease_owner == "worker-a"
    # The lease deadline is database time + lease_seconds (ADR-047).
    assert_stamped_between(claimed.lease_expires_at, start=before_claim, end=after_claim, offset=timedelta(seconds=30))
    claimed_row = _work_item_row(engine, "token-0")
    claim_events = [row for row in _scheduler_events(engine, "token-0") if row["event_type"] == SchedulerEventType.CLAIM_READY.value]
    assert len(claim_events) == 1
    claim_event = claim_events[0]
    assert {
        "work_item_id": claim_event["work_item_id"],
        "from_status": claim_event["from_status"],
        "to_status": claim_event["to_status"],
        "from_lease_owner": claim_event["from_lease_owner"],
        "to_lease_owner": claim_event["to_lease_owner"],
        "from_attempt": claim_event["from_attempt"],
        "to_attempt": claim_event["to_attempt"],
        "caller_owner": claim_event["caller_owner"],
    } == {
        "work_item_id": original.work_item_id,
        "from_status": TokenWorkStatus.READY.value,
        "to_status": TokenWorkStatus.LEASED.value,
        "from_lease_owner": None,
        "to_lease_owner": "worker-a",
        "from_attempt": original.attempt,
        "to_attempt": original.attempt,
        "caller_owner": "worker-a",
    }

    events_before_heartbeat = _scheduler_events(engine, "token-0")
    before_heartbeat = landscape_database_now(engine)
    expires_at = repo.heartbeat_lease(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="worker-a"),
        work_item_id=original.work_item_id,
        lease_owner="worker-a",
        lease_seconds=60,
    )
    after_heartbeat = landscape_database_now(engine)

    # The heartbeat's new deadline and its ``updated_at`` stamp are one
    # database instant + lease_seconds (ADR-047); every other column of the
    # durable image is unchanged from the claim.
    assert_stamped_between(expires_at, start=before_heartbeat, end=after_heartbeat, offset=timedelta(seconds=60))
    heartbeat_row = _work_item_row(engine, "token-0")
    assert_stamped_between(heartbeat_row["updated_at"], start=before_heartbeat, end=after_heartbeat)
    assert heartbeat_row["lease_expires_at"] == heartbeat_row["updated_at"] + timedelta(seconds=60)
    expected_row = dict(claimed_row)
    expected_row["lease_expires_at"] = expires_at.replace(tzinfo=None)
    expected_row["updated_at"] = heartbeat_row["updated_at"]
    assert heartbeat_row == expected_row
    assert _scheduler_events(engine, "token-0") == events_before_heartbeat


@pytest.fixture
def redrive_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'redrive.db'}") as db:
        yield db


def test_ts04_and_ts06_sink_redrive_claim_and_recovery_preserve_complete_bundle(redrive_db: LandscapeDB) -> None:
    engine = redrive_db.engine
    factory = RecorderFactory(redrive_db)
    repo = factory.scheduler
    _seed_run_rows_tokens(engine, ("token-0",), leader_worker_id="redriver")
    leader = leader_token_for(redrive_db, RUN_ID)
    producer = WorkerMembershipToken(run_id=RUN_ID, worker_id="producer")
    sink_id = register_test_node(factory.data_flow, RUN_ID, "sink-a", node_type=NodeType.SINK, plugin_name="csv")
    label = error_edge_label("normalize")
    edge = factory.data_flow.register_edge("normalize", sink_id, label, RoutingMode.DIVERT, coordination_token=leader)
    original = _enqueue_tokens(repo, ("token-0",))["token-0"]
    assert repo.claim_ready(member_token=producer, lease_owner="producer", lease_seconds=30) is not None
    # The transform completed before the engine refused its expansion.
    opener = factory.execution.begin_node_state("token-0", "normalize", 1, {"id": 1}, member_token=producer)
    factory.execution.complete_node_state(
        opener.state_id, NodeStateStatus.COMPLETED, member_token=producer, output_data=[{"id": 1}, {"id": 2}], duration_ms=1.0
    )
    decision = PendingDecisionRef(PendingDecisionKind.EXPANSION_REFUSAL, opener.state_id)
    message = "Expansion width exceeded"
    repo.mark_pending_sink(
        member_token=producer,
        work_item_id=original.work_item_id,
        row_payload_json=_row_payload_json(),
        sink_name="sink-a",
        outcome=TerminalOutcome.FAILURE.value,
        path=TerminalPath.ON_ERROR_ROUTED.value,
        error_hash=compute_error_hash(message),
        error_message=message,
        pending_decision=decision,
        expected_lease_owner="producer",
    )
    pending_row = _work_item_row(engine, "token-0")
    expected_bundle = {name: pending_row[name] for name in _SINK_BUNDLE_COLUMNS}

    claimed = repo.claim_pending_sink(
        coordination_token=leader,
        lease_owner="redriver",
        lease_seconds=30,
        sink_ids={"sink-a": sink_id},
        edge_ids={("normalize", label): edge.edge_id},
    )
    _handoff_to_recovery_leader(engine)

    assert claimed is not None
    assert claimed.pending_decision == decision
    assert claimed.status is TokenWorkStatus.LEASED
    assert claimed.work_item_id == original.work_item_id
    assert claimed.attempt == original.attempt
    assert claimed.lease_owner == "redriver"
    leased_row = _work_item_row(engine, "token-0")
    assert {name: leased_row[name] for name in _SINK_BUNDLE_COLUMNS} == expected_bundle
    claim_events = [row for row in _scheduler_events(engine, "token-0") if row["event_type"] == SchedulerEventType.CLAIM_PENDING_SINK.value]
    assert len(claim_events) == 1
    assert (claim_events[0]["from_status"], claim_events[0]["to_status"]) == (
        TokenWorkStatus.PENDING_SINK.value,
        TokenWorkStatus.LEASED.value,
    )
    assert (claim_events[0]["from_attempt"], claim_events[0]["to_attempt"]) == (original.attempt, original.attempt)

    expire_lease(engine, original.work_item_id)
    recovered = repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0)

    assert recovered == 1
    recovered_row = _work_item_row(engine, "token-0")
    assert recovered_row["status"] == TokenWorkStatus.PENDING_SINK.value
    assert recovered_row["work_item_id"] == original.work_item_id
    assert recovered_row["attempt"] == original.attempt
    assert recovered_row["lease_owner"] is None
    assert recovered_row["lease_expires_at"] is None
    assert {name: recovered_row[name] for name in _SINK_BUNDLE_COLUMNS} == expected_bundle
    recovery_events = [
        row for row in _scheduler_events(engine, "token-0") if row["event_type"] == SchedulerEventType.RECOVER_EXPIRED_LEASE.value
    ]
    assert len(recovery_events) == 1
    assert {
        "work_item_id": recovery_events[0]["work_item_id"],
        "from_status": recovery_events[0]["from_status"],
        "to_status": recovery_events[0]["to_status"],
        "from_lease_owner": recovery_events[0]["from_lease_owner"],
        "to_lease_owner": recovery_events[0]["to_lease_owner"],
        "from_attempt": recovery_events[0]["from_attempt"],
        "to_attempt": recovery_events[0]["to_attempt"],
        "caller_owner": recovery_events[0]["caller_owner"],
        "context_json": recovery_events[0]["context_json"],
    } == {
        "work_item_id": original.work_item_id,
        "from_status": TokenWorkStatus.LEASED.value,
        "to_status": TokenWorkStatus.PENDING_SINK.value,
        "from_lease_owner": "redriver",
        "to_lease_owner": None,
        "from_attempt": original.attempt,
        "to_attempt": original.attempt,
        "caller_owner": "sweeper",
        "context_json": "{}",
    }


def test_ts04_and_ts06_coalesced_sink_redrive_preserves_join_group_and_complete_bundle(
    engines: tuple[Tier1Engine, Tier1Engine],
) -> None:
    engine, _ = engines
    repo = TokenSchedulerRepository(engine)
    _seed_run_rows_tokens(engine, ("token-0",), leader_worker_id="redriver")
    original = _enqueue_tokens(repo, ("token-0",))["token-0"]
    join_group_id = "join-coalesced-1"
    with engine.begin() as conn:
        conn.execute(update(tokens_table).where(tokens_table.c.token_id == "token-0").values(join_group_id=join_group_id))
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.work_item_id == original.work_item_id)
            .values(join_group_id=join_group_id)
        )

    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"), lease_owner="producer", lease_seconds=30)
        is not None
    )
    repo.mark_pending_sink(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"),
        work_item_id=original.work_item_id,
        row_payload_json=_row_payload_json(),
        sink_name="sink-a",
        outcome=TerminalOutcome.SUCCESS.value,
        path=TerminalPath.COALESCED.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner="producer",
    )
    pending_row = _work_item_row(engine, "token-0")
    expected_bundle = {name: pending_row[name] for name in _SINK_BUNDLE_COLUMNS}
    assert expected_bundle["join_group_id"] == join_group_id

    claimed = repo.claim_pending_sink(
        coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="redriver", leader_epoch=1),
        lease_owner="redriver",
        lease_seconds=30,
    )
    _handoff_to_recovery_leader(engine)

    assert claimed is not None
    assert claimed.status is TokenWorkStatus.LEASED
    assert claimed.work_item_id == original.work_item_id
    assert claimed.attempt == original.attempt
    leased_row = _work_item_row(engine, "token-0")
    assert {name: leased_row[name] for name in _SINK_BUNDLE_COLUMNS} == expected_bundle

    # Exact-expiry arm: a lease whose deadline EQUALS database time is not
    # yet expired (``lease_expires_at < database_now`` is strict).
    events_before_equality = _scheduler_events(engine, "token-0")

    database_now = landscape_database_now(engine)
    with engine.begin() as conn:
        result = conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.work_item_id == original.work_item_id)
            .where(token_work_items_table.c.status == TokenWorkStatus.LEASED.value)
            .values(lease_expires_at=database_now)
        )
        assert result.rowcount == 1
    with patch("elspeth.core.landscape.scheduler.leases.read_landscape_decision_time", return_value=database_now):
        assert repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0) == 0
    equality_row = _work_item_row(engine, "token-0")
    assert {name: equality_row[name] for name in equality_row if name != "lease_expires_at"} == {
        name: leased_row[name] for name in leased_row if name != "lease_expires_at"
    }
    assert _scheduler_events(engine, "token-0") == events_before_equality

    expire_lease(engine, original.work_item_id, seconds_ago=1)
    assert (
        repo.recover_expired_leases(
            coordination_token=_RECOVERY_TOKEN,
            stall_budget_seconds=0,
        )
        == 1
    )
    recovered_row = _work_item_row(engine, "token-0")
    assert recovered_row["status"] == TokenWorkStatus.PENDING_SINK.value
    assert recovered_row["work_item_id"] == original.work_item_id
    assert recovered_row["attempt"] == original.attempt
    assert recovered_row["lease_owner"] is None
    assert recovered_row["lease_expires_at"] is None
    assert {name: recovered_row[name] for name in _SINK_BUNDLE_COLUMNS} == expected_bundle


def test_ts05_and_aux07_strict_transform_recovery_rotates_identity_under_exact_epoch(
    engines: tuple[Tier1Engine, Tier1Engine],
) -> None:
    engine, _ = engines
    scheduler = TokenSchedulerRepository(engine)
    _seed_run_rows_tokens(engine, ("token-0",), leader_worker_id="leader")
    original = _enqueue_tokens(scheduler, ("token-0",))["token-0"]
    claimed = scheduler.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="dead-owner"), lease_owner="dead-owner", lease_seconds=30
    )
    assert claimed is not None
    expire_lease(engine, claimed.work_item_id)
    token = CoordinationToken(run_id=RUN_ID, worker_id="leader", leader_epoch=1)

    database_before = landscape_database_now(engine)
    recovered = scheduler.recover_expired_leases(coordination_token=token, stall_budget_seconds=0)
    database_after = landscape_database_now(engine)

    assert recovered == 1
    row = _work_item_row(engine, "token-0")
    assert row["status"] == TokenWorkStatus.READY.value
    assert row["attempt"] == original.attempt + 1
    assert row["work_item_id"] == work_item_id(RUN_ID, "token-0", "normalize", original.attempt + 1)
    assert row["lease_owner"] is None
    assert row["lease_expires_at"] is None
    recovery_events = [
        event_row
        for event_row in _scheduler_events(engine, "token-0")
        if event_row["event_type"] == SchedulerEventType.RECOVER_EXPIRED_LEASE.value
    ]
    assert len(recovery_events) == 1
    recovery = recovery_events[0]
    assert (recovery["from_attempt"], recovery["to_attempt"]) == (original.attempt, original.attempt + 1)
    assert recovery["work_item_id"] == row["work_item_id"]
    assert recovery["context_json"] == f'{{"previous_work_item_id":"{original.work_item_id}"}}'
    with engine.connect() as conn:
        seat = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == RUN_ID)).mappings().one()
    assert seat["leader_worker_id"] == "leader"
    assert seat["leader_epoch"] == token.leader_epoch
    # The sweep's leader fence refreshed the seat from the DATABASE clock (ADR-047).
    assert_stamped_between(seat["leader_heartbeat_expires_at"], start=database_before, end=database_after, offset=timedelta(seconds=80))


def test_ts05_and_ts06_expiry_equality_is_not_recoverable_for_either_lease_subtype(
    engines: tuple[Tier1Engine, Tier1Engine],
) -> None:
    engine, _ = engines
    repo = TokenSchedulerRepository(engine)
    _seed_run_rows_tokens(engine, ("token-transform", "token-sink"), leader_worker_id="sink-owner")
    originals = _enqueue_tokens(repo, ("token-transform", "token-sink"))
    transform_claim = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="transform-owner"), lease_owner="transform-owner", lease_seconds=60
    )
    sink_producer_claim = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"), lease_owner="producer", lease_seconds=30
    )
    assert transform_claim is not None and transform_claim.token_id == "token-transform"
    assert sink_producer_claim is not None and sink_producer_claim.token_id == "token-sink"
    repo.mark_pending_sink(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"),
        work_item_id=originals["token-sink"].work_item_id,
        row_payload_json=_row_payload_json(),
        sink_name="sink-a",
        outcome=TerminalOutcome.SUCCESS.value,
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner="producer",
    )
    sink_claim = repo.claim_pending_sink(
        coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="sink-owner", leader_epoch=1),
        lease_owner="sink-owner",
        lease_seconds=30,
    )
    _handoff_to_recovery_leader(engine)
    assert sink_claim is not None
    before_events = {token_id: _scheduler_events(engine, token_id) for token_id in ("token-transform", "token-sink")}

    # One database-derived instant owns both stored deadlines and the decision
    # clock. A real second rollover between writes or after the sweep cannot
    # invalidate this strict-comparison test; no mutating action is retried.
    expiry = landscape_database_now(engine)
    with engine.begin() as conn:
        result = conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.work_item_id.in_((transform_claim.work_item_id, sink_claim.work_item_id)))
            .where(token_work_items_table.c.status == TokenWorkStatus.LEASED.value)
            .values(lease_expires_at=expiry)
        )
        assert result.rowcount == 2
    rows_before = {token_id: _work_item_row(engine, token_id) for token_id in ("token-transform", "token-sink")}
    # SQLAlchemy's SQLite DateTime projection returns naive UTC values.
    assert all(row["lease_expires_at"] == expiry.replace(tzinfo=None) for row in rows_before.values())
    for decision_time in (expiry - timedelta(seconds=1), expiry):
        with patch("elspeth.core.landscape.scheduler.leases.read_landscape_decision_time", return_value=decision_time) as clock:
            assert repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0) == 0
        assert clock.call_count > 0
    assert {token_id: _work_item_row(engine, token_id) for token_id in ("token-transform", "token-sink")} == rows_before
    assert {token_id: _scheduler_events(engine, token_id) for token_id in ("token-transform", "token-sink")} == before_events

    # Positive control: the same stored rows become eligible strictly after
    # expiry, with the ordinary distinct transform/sink rotation semantics.
    with patch("elspeth.core.landscape.scheduler.leases.read_landscape_decision_time", return_value=expiry + timedelta(seconds=1)):
        assert repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0) == 2
    transform_after = _work_item_row(engine, "token-transform")
    sink_after = _work_item_row(engine, "token-sink")
    assert transform_after["status"] == TokenWorkStatus.READY.value
    assert transform_after["attempt"] == rows_before["token-transform"]["attempt"] + 1
    assert transform_after["work_item_id"] != transform_claim.work_item_id
    assert sink_after["status"] == TokenWorkStatus.PENDING_SINK.value
    assert sink_after["attempt"] == rows_before["token-sink"]["attempt"]
    assert sink_after["work_item_id"] == sink_claim.work_item_id
    for token_id in ("token-transform", "token-sink"):
        assert _scheduler_events(engine, token_id)[-1]["event_type"] == SchedulerEventType.RECOVER_EXPIRED_LEASE.value


def test_ts05_stall_budget_equality_refuses_then_strictly_past_budget_recovers(
    engines: tuple[Tier1Engine, Tier1Engine],
) -> None:
    engine, _ = engines
    scheduler = TokenSchedulerRepository(engine)
    _seed_run_rows_tokens(engine, ("token-0",), leader_worker_id="leader")
    token = CoordinationToken(run_id=RUN_ID, worker_id="leader", leader_epoch=1)
    _insert_worker(engine, worker_id="live-owner")
    original = _enqueue_tokens(scheduler, ("token-0",))["token-0"]
    claimed = scheduler.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="live-owner"), lease_owner="live-owner", lease_seconds=30
    )
    assert claimed is not None
    before_scheduler_events = _scheduler_events(engine, "token-0")

    # The owner is registry-live, so only the stall arm can reap. A lease
    # expired EXACTLY stall_budget_seconds ago sits on the stall threshold
    # (``lease_expires_at < database_now - stall_budget`` is strict): refused.
    database_now = landscape_database_now(engine)
    with engine.begin() as conn:
        result = conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.work_item_id == claimed.work_item_id)
            .where(token_work_items_table.c.status == TokenWorkStatus.LEASED.value)
            .values(lease_expires_at=database_now - timedelta(seconds=30))
        )
        assert result.rowcount == 1
    before_row = _work_item_row(engine, "token-0")
    with patch("elspeth.core.landscape.scheduler.leases.read_landscape_decision_time", return_value=database_now):
        at_budget = scheduler.recover_expired_leases(coordination_token=token, grace_seconds=80, stall_budget_seconds=30)

    assert at_budget == 0
    assert _work_item_row(engine, "token-0") == before_row
    assert _scheduler_events(engine, "token-0") == before_scheduler_events
    with engine.connect() as conn:
        stalled_before = conn.execute(
            select(run_coordination_events_table.c.event_id).where(
                run_coordination_events_table.c.run_id == RUN_ID,
                run_coordination_events_table.c.event_type == "worker_stalled",
            )
        ).all()
    assert stalled_before == []

    # One second strictly past the stall budget: reaped, with worker_stalled evidence.
    with patch("elspeth.core.landscape.scheduler.leases.read_landscape_decision_time", return_value=database_now + timedelta(seconds=1)):
        after_budget = scheduler.recover_expired_leases(
            coordination_token=token,
            grace_seconds=80,
            stall_budget_seconds=30,
        )

    assert after_budget == 1
    recovered = _work_item_row(engine, "token-0")
    assert recovered["status"] == TokenWorkStatus.READY.value
    assert recovered["attempt"] == original.attempt + 1
    assert recovered["work_item_id"] == work_item_id(RUN_ID, "token-0", "normalize", original.attempt + 1)
    with engine.connect() as conn:
        stalled = (
            conn.execute(
                select(run_coordination_events_table)
                .where(
                    run_coordination_events_table.c.run_id == RUN_ID,
                    run_coordination_events_table.c.event_type == "worker_stalled",
                )
                .order_by(run_coordination_events_table.c.seq)
            )
            .mappings()
            .all()
        )
    assert len(stalled) == 1
    assert (stalled[0]["worker_id"], stalled[0]["leader_epoch"]) == ("live-owner", token.leader_epoch)


def test_aux02_heartbeat_loss_adds_only_lease_lost_evidence_after_recovery(
    engines: tuple[Tier1Engine, Tier1Engine],
) -> None:
    engine, _ = engines
    repo = TokenSchedulerRepository(engine)
    _seed_run_rows_tokens(engine, ("token-0",))
    original = _enqueue_tokens(repo, ("token-0",))["token-0"]
    assert (
        repo.claim_ready(
            member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="old-owner"), lease_owner="old-owner", lease_seconds=30
        )
        is not None
    )
    expire_lease(engine, original.work_item_id)
    assert repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0) == 1
    row_before = _work_item_row(engine, "token-0")
    events_before = _scheduler_events(engine, "token-0")

    with pytest.raises(SchedulerLeaseLostError):
        repo.heartbeat_lease(
            member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="old-owner"),
            work_item_id=original.work_item_id,
            lease_owner="old-owner",
            lease_seconds=30,
        )

    assert _work_item_row(engine, "token-0") == row_before
    events_after = _scheduler_events(engine, "token-0")
    assert len(events_after) == len(events_before) + 1
    lease_lost = [row for row in events_after if row["event_type"] == SchedulerEventType.LEASE_LOST.value]
    assert len(lease_lost) == 1
    assert lease_lost[0]["work_item_id"] == original.work_item_id
    assert lease_lost[0]["from_lease_owner"] == "old-owner"
    assert lease_lost[0]["to_lease_owner"] is None
    assert lease_lost[0]["from_attempt"] == original.attempt
    assert lease_lost[0]["to_attempt"] == original.attempt + 1


@pytest.mark.parametrize("status", ["departed", "evicted"])
def test_aux06_inactive_registered_workers_cannot_claim_either_lease_subtype(
    engines: tuple[Tier1Engine, Tier1Engine],
    status: str,
) -> None:
    engine, _ = engines
    repo = TokenSchedulerRepository(engine)
    _seed_run_rows_tokens(engine, ("token-producer", "token-sink", "token-ready"))
    originals = _enqueue_tokens(repo, ("token-producer", "token-sink", "token-ready"))
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"), lease_owner="producer", lease_seconds=30)
        is not None
    )
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"), lease_owner="producer", lease_seconds=30)
        is not None
    )
    repo.mark_pending_sink(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"),
        work_item_id=originals["token-sink"].work_item_id,
        row_payload_json=_row_payload_json(),
        sink_name="sink-a",
        outcome=TerminalOutcome.SUCCESS.value,
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner="producer",
    )
    repo.mark_terminal(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"),
        work_item_id=originals["token-producer"].work_item_id,
        expected_lease_owner="producer",
    )
    _insert_worker(engine, worker_id="inactive", status=status)
    before_ready = _work_item_row(engine, "token-ready")
    before_sink = _work_item_row(engine, "token-sink")
    before_events = (_scheduler_events(engine, "token-ready"), _scheduler_events(engine, "token-sink"))

    with pytest.raises(RunMembershipLostError):
        repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="inactive"), lease_owner="inactive", lease_seconds=30)
    with pytest.raises(RunLeadershipLostError):
        repo.claim_pending_sink(
            coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="inactive", leader_epoch=1),
            lease_owner="inactive",
            lease_seconds=30,
        )

    assert _work_item_row(engine, "token-ready") == before_ready
    assert _work_item_row(engine, "token-sink") == before_sink
    assert (_scheduler_events(engine, "token-ready"), _scheduler_events(engine, "token-sink")) == before_events
    assert before_ready["work_item_id"] == originals["token-ready"].work_item_id


def test_ts06_recovery_refuses_malformed_sink_redrive_bundle_without_mutation(
    engines: tuple[Tier1Engine, Tier1Engine],
) -> None:
    engine, _ = engines
    repo = TokenSchedulerRepository(engine)
    _seed_run_rows_tokens(engine, ("token-0",), leader_worker_id="redriver")
    original = _enqueue_tokens(repo, ("token-0",))["token-0"]
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"), lease_owner="producer", lease_seconds=30)
        is not None
    )
    repo.mark_pending_sink(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"),
        work_item_id=original.work_item_id,
        row_payload_json=_row_payload_json(),
        sink_name="sink-a",
        outcome=TerminalOutcome.SUCCESS.value,
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner="producer",
    )
    assert (
        repo.claim_pending_sink(
            coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="redriver", leader_epoch=1),
            lease_owner="redriver",
            lease_seconds=30,
        )
        is not None
    )
    _handoff_to_recovery_leader(engine)
    expire_lease(engine, original.work_item_id)
    with engine.begin() as conn:
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.work_item_id == original.work_item_id)
            .values(pending_sink_name="")
        )
    before = (_work_item_row(engine, "token-0"), _scheduler_events(engine, "token-0"))

    with pytest.raises(AuditIntegrityError, match="complete durable sink bundle"):
        repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0)

    assert (_work_item_row(engine, "token-0"), _scheduler_events(engine, "token-0")) == before


def test_ts06_recovery_cas_rechecks_bundle_and_rolls_back_same_transaction_corruption(
    engines: tuple[Tier1Engine, Tier1Engine],
) -> None:
    engine, _ = engines
    repo = TokenSchedulerRepository(engine)
    _seed_run_rows_tokens(engine, ("token-0",), leader_worker_id="redriver")
    original = _enqueue_tokens(repo, ("token-0",))["token-0"]
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"), lease_owner="producer", lease_seconds=30)
        is not None
    )
    repo.mark_pending_sink(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer"),
        work_item_id=original.work_item_id,
        row_payload_json=_row_payload_json(),
        sink_name="sink-a",
        outcome=TerminalOutcome.SUCCESS.value,
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner="producer",
    )
    assert (
        repo.claim_pending_sink(
            coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="redriver", leader_epoch=1),
            lease_owner="redriver",
            lease_seconds=30,
        )
        is not None
    )
    _handoff_to_recovery_leader(engine)
    expire_lease(engine, original.work_item_id)
    before = (_work_item_row(engine, "token-0"), _scheduler_events(engine, "token-0"))
    injected: list[bool] = []

    @event.listens_for(engine, "before_cursor_execute")
    def corrupt_bundle_between_select_and_update(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        if injected or not _is_token_work_items_update(statement):
            return
        injected.append(True)
        cursor.execute(
            "UPDATE token_work_items SET pending_sink_name = '' WHERE work_item_id = ?",
            (original.work_item_id,),
        )

    try:
        with pytest.raises(AuditIntegrityError, match="complete durable sink bundle"):
            repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0)
    finally:
        event.remove(engine, "before_cursor_execute", corrupt_bundle_between_select_and_update)

    assert injected == [True]
    assert (_work_item_row(engine, "token-0"), _scheduler_events(engine, "token-0")) == before


def test_claim_ready_probing_mid_sweep_is_lock_excluded_until_recovery_commits(
    engines: tuple[Tier1Engine, Tier1Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item (c), interleaving 1 — write-intent discipline: a concurrent
    claimant that probes AFTER the sweep's batch UPDATE has executed but
    BEFORE the sweep transaction commits cannot even BEGIN its own write
    transaction. The sweep holds the WAL write lock from its ``BEGIN
    IMMEDIATE``, so the claimant's ``BEGIN IMMEDIATE`` polls busy_timeout and
    raises the retryable "database is locked" ``OperationalError``. The
    uncommitted READY row (bumped attempt inside the sweep's open
    transaction) is therefore trivially unobservable — the old
    WAL-snapshot-invisibility pin is subsumed by lock exclusion, and the
    BUSY_SNAPSHOT mid-transaction abort the old shape risked is impossible
    by construction. After the sweep commits, the rotated attempt becomes
    claimable. No torn intermediate state is ever observable through the
    journal."""
    sweep_engine, claim_engine = engines
    sweep_repo = TokenSchedulerRepository(sweep_engine)
    claim_repo = TokenSchedulerRepository(claim_engine)
    _seed_run_rows_tokens(sweep_engine, ("token-0",))
    original = _enqueue_tokens(sweep_repo, ("token-0",))["token-0"]
    _expire_leases(sweep_engine, sweep_repo, ("token-0",))
    _lower_busy_timeout(claim_engine, monkeypatch)

    mid_sweep_outcomes: list[TokenWorkItem | OperationalError | None] = []

    @event.listens_for(sweep_engine, "after_cursor_execute")
    def claimant_probes_mid_sweep(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        if mid_sweep_outcomes or not _is_token_work_items_update(statement):
            return
        # The sweep's batch UPDATE has EXECUTED (the row is READY/attempt-2
        # in the sweep's uncommitted transaction) but nothing is committed: a
        # worker on a separate engine probes for claimable work right now.
        try:
            mid_sweep_outcomes.append(
                claim_repo.claim_ready(
                    member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="claimant"), lease_owner="claimant", lease_seconds=300
                )
            )
        except OperationalError as exc:
            mid_sweep_outcomes.append(exc)

    try:
        recovered = sweep_repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0)
    finally:
        event.remove(sweep_engine, "after_cursor_execute", claimant_probes_mid_sweep)

    assert len(mid_sweep_outcomes) == 1
    outcome = mid_sweep_outcomes[0]
    assert isinstance(outcome, OperationalError) and "database is locked" in str(outcome), (
        "Write-intent discipline: the mid-sweep probe is excluded at BEGIN IMMEDIATE (retryable), never fed a torn state"
    )
    assert recovered == 1

    # After commit, the recovered item is claimable at the bumped attempt.
    claimed = claim_repo.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="claimant"), lease_owner="claimant", lease_seconds=300
    )
    assert claimed is not None
    assert claimed.token_id == "token-0"
    assert claimed.attempt == 2, "Attempt bumped exactly once by the sweep"
    assert claimed.work_item_id != original.work_item_id

    states = _work_item_states(sweep_engine)
    assert len(states) == 1, "Never a lost or duplicated item"
    assert states["token-0"]["status"] == TokenWorkStatus.LEASED.value
    assert states["token-0"]["lease_owner"] == "claimant"
    assert states["token-0"]["attempt"] == 2

    counts = _event_counts(sweep_engine)
    assert counts[SchedulerEventType.RECOVER_EXPIRED_LEASE.value] == 1
    # Initial expired claim + the post-recovery claim; the mid-sweep probe
    # was excluded at BEGIN and recorded nothing.
    assert counts[SchedulerEventType.CLAIM_READY.value] == 2


def test_peer_recovery_in_select_update_window_is_lock_excluded_and_loses_cleanly_after_commit(
    engines: tuple[Tier1Engine, Tier1Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item (c), interleaving 2 — write-intent discipline: a second connection using the same leader token
    that tries to recover the same item inside the caller sweep's
    SELECT→UPDATE window is excluded at its own ``BEGIN IMMEDIATE`` (the
    caller holds the write lock from BEGIN), so the window in which a peer
    could COMMIT a competing recovery no longer exists: the caller's sweep
    always wins its own window. The peer's retry AFTER the commit takes the
    clean serialized loser path: ``recover_expired_leases`` finds nothing
    expired (returns 0, records no event — the rotated attempt is READY,
    unleased), and the peer's claim leases the bumped attempt. Exactly one
    attempt bump, exactly one effective owner, never a double-recovered
    item. (The per-row CAS predicate remains as belt-and-braces for
    same-connection interleavings; its ``lease_expires_at < now`` leg is
    pinned by the foundation ABA test — see the module docstring.)"""
    sweep_engine, peer_engine = engines
    sweep_repo = TokenSchedulerRepository(sweep_engine)
    peer_repo = TokenSchedulerRepository(peer_engine)
    _seed_run_rows_tokens(sweep_engine, ("token-0",))
    original = _enqueue_tokens(sweep_repo, ("token-0",))["token-0"]
    _expire_leases(sweep_engine, sweep_repo, ("token-0",))
    _lower_busy_timeout(peer_engine, monkeypatch)

    peer_outcomes: list[OperationalError] = []

    @event.listens_for(sweep_engine, "before_cursor_execute")
    def peer_recovers_mid_sweep(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        if peer_outcomes or not _is_token_work_items_update(statement):
            return
        # Peer sweep attempts a competing recovery on a separate engine while
        # the caller's sweep is between its SELECT and its batch UPDATE.
        with pytest.raises(OperationalError, match="database is locked") as excinfo:
            peer_repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0)
        peer_outcomes.append(excinfo.value)

    try:
        winner_recovered = sweep_repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0)
    finally:
        event.remove(sweep_engine, "before_cursor_execute", peer_recovers_mid_sweep)

    assert len(peer_outcomes) == 1, "The peer's mid-window recovery was excluded at BEGIN IMMEDIATE"
    assert winner_recovered == 1, "The caller's sweep always wins its own window under the write lock"

    # Serialized loser path after the commit: nothing left to recover (clean
    # 0, no event), and the rotated attempt is claimable by the peer.
    assert peer_repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0) == 0
    peer_claim = peer_repo.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="peer-claimant"), lease_owner="peer-claimant", lease_seconds=300
    )
    assert peer_claim is not None and peer_claim.attempt == 2

    states = _work_item_states(sweep_engine)
    assert len(states) == 1, "Never a lost or duplicated item"
    assert states["token-0"]["status"] == TokenWorkStatus.LEASED.value
    assert states["token-0"]["lease_owner"] == "peer-claimant", "Exactly one effective owner — the peer's fresh lease survives"
    assert states["token-0"]["attempt"] == 2, "Attempt bumped exactly once — never double-bumped"
    assert states["token-0"]["work_item_id"] != original.work_item_id

    counts = _event_counts(sweep_engine)
    assert counts[SchedulerEventType.RECOVER_EXPIRED_LEASE.value] == 1, "Only the winning sweep recorded a recovery event"


def test_peer_claim_in_select_update_window_is_lock_excluded_single_owner(
    engines: tuple[Tier1Engine, Tier1Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item (c), interleaving 3 (mirror window inside claim_ready) —
    write-intent discipline: a peer claim attempted between the caller
    claim's SELECT and its CAS UPDATE is excluded at the peer's own ``BEGIN
    IMMEDIATE`` — the caller has held the write lock since BEGIN, so the
    "peer commits in the window" interleaving the CAS rowcount-0 path used
    to absorb can no longer occur. The caller's claim wins; the peer's
    retry after the commit returns ``None`` cleanly (the row is LEASED) —
    single lease owner, unchanged attempt, exactly one CLAIM_READY event."""
    claim_engine, peer_engine = engines
    claim_repo = TokenSchedulerRepository(claim_engine)
    peer_repo = TokenSchedulerRepository(peer_engine)
    _seed_run_rows_tokens(claim_engine, ("token-0",))
    original = _enqueue_tokens(claim_repo, ("token-0",))["token-0"]
    _lower_busy_timeout(peer_engine, monkeypatch)

    peer_outcomes: list[OperationalError] = []

    @event.listens_for(claim_engine, "before_cursor_execute")
    def peer_claims_mid_claim(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        if peer_outcomes or not _is_token_work_items_update(statement):
            return
        with pytest.raises(OperationalError, match="database is locked") as excinfo:
            peer_repo.claim_ready(
                member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="peer-worker"), lease_owner="peer-worker", lease_seconds=300
            )
        peer_outcomes.append(excinfo.value)

    try:
        winner_claim = claim_repo.claim_ready(
            member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="first-worker"), lease_owner="first-worker", lease_seconds=300
        )
    finally:
        event.remove(claim_engine, "before_cursor_execute", peer_claims_mid_claim)

    assert len(peer_outcomes) == 1, "The peer's mid-window claim was excluded at BEGIN IMMEDIATE"
    assert winner_claim is not None and winner_claim.lease_owner == "first-worker"

    # Serialized loser path: the peer's retry sees the committed lease and
    # returns None cleanly — never an AuditIntegrityError, never a steal.
    assert (
        peer_repo.claim_ready(
            member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="peer-worker"), lease_owner="peer-worker", lease_seconds=300
        )
        is None
    )

    states = _work_item_states(claim_engine)
    assert len(states) == 1
    assert states["token-0"]["status"] == TokenWorkStatus.LEASED.value
    assert states["token-0"]["lease_owner"] == "first-worker", "Exactly one effective owner"
    assert states["token-0"]["attempt"] == 1, "Claim races never touch the attempt counter"
    assert states["token-0"]["work_item_id"] == original.work_item_id

    counts = _event_counts(claim_engine)
    assert counts[SchedulerEventType.CLAIM_READY.value] == 1, "Only the winning claim recorded an event"


@pytest.mark.parametrize(
    "crash_after_statement", ["UPDATE TOKEN_WORK_ITEMS", "INSERT INTO SCHEDULER_EVENTS", "INSERT INTO RUN_COORDINATION_EVENTS"]
)
def test_crash_mid_sweep_rolls_back_atomically_and_repeat_sweep_completes(
    engines: tuple[Tier1Engine, Tier1Engine],
    crash_after_statement: str,
) -> None:
    """Item (d): a crash partway through one ``recover_expired_leases`` sweep
    over 3 expired items (after the item, scheduler-event, or coordination-event batch executed, before
    commit) rolls back the WHOLE single transaction. The durable journal shows
    every item in exactly one coherent state — here, with full rollback, ALL
    items untouched (LEASED, original owner/attempt/work_item_id) and ZERO
    recovery events. There is NEVER a half-bumped item: an attempt advanced
    while status stayed LEASED, or a rotated work_item_id with stale status,
    or a recovery event for an unrecovered item. A repeated sweep then
    completes recovery for all items."""
    engine, _ = engines
    repo = TokenSchedulerRepository(engine)
    token_ids = ("token-0", "token-1", "token-2")
    _seed_run_rows_tokens(engine, token_ids)
    originals = _enqueue_tokens(repo, token_ids)
    _expire_leases(engine, repo, token_ids)

    with engine.connect() as conn:
        before_coordination_events = tuple(conn.execute(select(run_coordination_events_table)).all())
    injected = []

    @event.listens_for(engine, "after_cursor_execute")
    def crash_mid_sweep(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        if not statement.lstrip().upper().startswith(crash_after_statement):
            return
        injected.append(True)
        raise RuntimeError("simulated crash mid-recovery-sweep")

    try:
        with pytest.raises(RuntimeError, match="simulated crash mid-recovery-sweep"):
            repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0)
    finally:
        event.remove(engine, "after_cursor_execute", crash_mid_sweep)
    assert injected == [True], "Crash fired after the intended batch statement"
    with engine.connect() as conn:
        assert tuple(conn.execute(select(run_coordination_events_table)).all()) == before_coordination_events

    # Atomic-or-idempotent, durable check. Each item must be in exactly one
    # coherent state: UNTOUCHED (rollback) or FULLY RECOVERED (committed) —
    # never a half-bumped hybrid.
    states_after_crash = _work_item_states(engine)
    assert set(states_after_crash) == set(token_ids), "No item lost in the crash"
    untouched: list[str] = []
    fully_recovered: list[str] = []
    for token_id in token_ids:
        state = states_after_crash[token_id]
        if (
            state["status"] == TokenWorkStatus.LEASED.value
            and state["attempt"] == 1
            and state["lease_owner"] == "worker-dead"
            and state["work_item_id"] == originals[token_id].work_item_id
        ):
            untouched.append(token_id)
        elif (
            state["status"] == TokenWorkStatus.READY.value
            and state["attempt"] == 2
            and state["lease_owner"] is None
            and state["work_item_id"] != originals[token_id].work_item_id
        ):
            fully_recovered.append(token_id)
        else:
            pytest.fail(f"Half-bumped work item after mid-sweep crash: {token_id}={state!r}")

    # The sweep is ONE transaction, so the rollback is total: the UPDATEs that
    # executed before the crash (and their recovery events) are undone.
    assert untouched == list(token_ids), "Single-transaction sweep must roll back ALL batched item updates on crash"
    assert fully_recovered == []
    assert _event_counts(engine).get(SchedulerEventType.RECOVER_EXPIRED_LEASE.value, 0) == 0, (
        "No recovery event may survive for an unrecovered item"
    )

    # A repeated sweep completes recovery for every item.
    assert repo.recover_expired_leases(coordination_token=_RECOVERY_TOKEN, stall_budget_seconds=0) == 3
    final_states = _work_item_states(engine)
    for token_id in token_ids:
        assert final_states[token_id]["status"] == TokenWorkStatus.READY.value
        assert final_states[token_id]["attempt"] == 2, "Attempt bumped exactly once across crash + retry"
        assert final_states[token_id]["lease_owner"] is None
        assert final_states[token_id]["work_item_id"] != originals[token_id].work_item_id
    assert _event_counts(engine)[SchedulerEventType.RECOVER_EXPIRED_LEASE.value] == 3


# --- Bound-parameter budget (elspeth-5887 X2) ---------------------------------
# A lost owner can hold any number of leased items (a whole sink write's
# pending-sink items), and a resume re-drives every undecided FAILED item, so
# neither verb may bind a list that grows with the item count. These run on
# SQLite connections that refuse a statement over 99 binds, with the shared
# budget lowered to 60: 120 items bind at most 60 per chunked read and a fixed
# count per executemany row.

_BOUNDED_TOKENS = tuple(f"token-{index:03d}" for index in range(120))


@pytest.fixture
def bounded_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Tier1Engine]:
    from elspeth.core.landscape import bind_budget

    monkeypatch.setattr(bind_budget, "BIND_BUDGET_PER_STATEMENT", 60)
    with lowered_sqlite_variable_limit(monkeypatch, 99):
        url = f"sqlite:///{tmp_path / 'bounded.db'}"
        raw = create_engine(url, echo=False)
        LandscapeDB._configure_sqlite(raw)
        LandscapeDB._verify_sqlite_pragmas(raw, url)
        metadata.create_all(raw)
        engine = Tier1Engine(raw)
        # Control: this connection refuses a statement that binds one parameter per item.
        with engine.connect() as conn, pytest.raises(OperationalError, match="too many SQL variables"):
            conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.token_id.in_(_BOUNDED_TOKENS)))
        try:
            yield engine
        finally:
            raw.dispose()


def _assert_rotated_to_ready(engine: Tier1Engine, originals: dict[str, TokenWorkItem]) -> None:
    for token_id, original in originals.items():
        row = _work_item_row(engine, token_id)
        assert row["status"] == TokenWorkStatus.READY.value
        assert row["attempt"] == original.attempt + 1
        assert row["work_item_id"] == work_item_id(RUN_ID, token_id, "normalize", original.attempt + 1)
        assert row["lease_owner"] is None


def test_recovering_many_expired_leases_binds_a_bounded_count(bounded_engine: Tier1Engine) -> None:
    scheduler = TokenSchedulerRepository(bounded_engine)
    _seed_run_rows_tokens(bounded_engine, _BOUNDED_TOKENS, leader_worker_id="leader")
    originals = _enqueue_tokens(scheduler, _BOUNDED_TOKENS)
    _expire_leases(bounded_engine, scheduler, _BOUNDED_TOKENS)

    recovered = scheduler.recover_expired_leases(
        coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="leader", leader_epoch=1), stall_budget_seconds=0
    )

    assert recovered == len(_BOUNDED_TOKENS)
    _assert_rotated_to_ready(bounded_engine, originals)
    assert _event_counts(bounded_engine)[SchedulerEventType.RECOVER_EXPIRED_LEASE.value] == len(_BOUNDED_TOKENS)


def test_requeueing_many_undecided_failed_items_binds_a_bounded_count(bounded_engine: Tier1Engine) -> None:
    scheduler = TokenSchedulerRepository(bounded_engine)
    _seed_run_rows_tokens(bounded_engine, _BOUNDED_TOKENS, leader_worker_id="leader")
    originals = _enqueue_tokens(scheduler, _BOUNDED_TOKENS)
    # A claim that raised out of its traversal leaves its item FAILED with its
    # row payload kept; no token has an outcome, so every item is undecided.
    with bounded_engine.begin() as conn:
        conn.execute(
            update(token_work_items_table).where(token_work_items_table.c.run_id == RUN_ID).values(status=TokenWorkStatus.FAILED.value)
        )

    requeued = scheduler.leases.requeue_undecided_failed_work(
        coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="leader", leader_epoch=1)
    )

    assert requeued == len(_BOUNDED_TOKENS)
    _assert_rotated_to_ready(bounded_engine, originals)
    assert _event_counts(bounded_engine)[SchedulerEventType.RESUME_REQUEUE_FAILED.value] == len(_BOUNDED_TOKENS)


def scenario_owed_items_are_requeued_together_beside_finished_ones(engine: Tier1Engine, *, of_each: int) -> None:
    """Several workers can each leave a FAILED item. Also driven by the PostgreSQL suite."""
    scheduler = TokenSchedulerRepository(engine)
    undecided, parents, finished = (tuple(f"token-{kind}-{index:04d}" for index in range(of_each)) for kind in ("open", "parent", "done"))
    tokens = (*undecided, *parents, *finished)
    _seed_run_rows_tokens(engine, tokens, leader_worker_id="leader")
    originals = _enqueue_tokens(scheduler, tokens)
    recorded = [(token_id, TerminalOutcome.TRANSIENT, TerminalPath.EXPAND_PARENT, None) for token_id in parents]
    recorded += [(token_id, TerminalOutcome.FAILURE, TerminalPath.UNROUTED, "0" * 16) for token_id in finished]
    with engine.begin() as conn:
        conn.execute(update(token_work_items_table).where(token_work_items_table.c.run_id == RUN_ID).values(status="failed"))
        conn.execute(
            insert(token_outcomes_table),
            [
                {
                    "outcome_id": f"outcome-{token_id}",
                    "run_id": RUN_ID,
                    "token_id": token_id,
                    "outcome": outcome.value,
                    "path": path.value,
                    "completed": 1,
                    "recorded_at": BASE,
                    "error_hash": error_hash,
                }
                for token_id, outcome, path, error_hash in recorded
            ],
        )
    left_alone = [_work_item_row(engine, token_id) for token_id in finished]

    requeued = scheduler.leases.requeue_undecided_failed_work(
        coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="leader", leader_epoch=1)
    )

    assert requeued == 2 * of_each
    _assert_rotated_to_ready(engine, {token_id: originals[token_id] for token_id in (*undecided, *parents)})
    assert [_work_item_row(engine, token_id) for token_id in finished] == left_alone
    assert _event_counts(engine)[SchedulerEventType.RESUME_REQUEUE_FAILED.value] == 2 * of_each


@pytest.mark.parametrize("of_each", [1, 451], ids=["two-owed", "more-than-one-statement-binds"])
def test_owed_items_are_requeued_together_beside_finished_ones(engines: tuple[Tier1Engine, Tier1Engine], of_each: int) -> None:
    assert of_each == 1 or 2 * of_each > BIND_BUDGET_PER_STATEMENT
    scenario_owed_items_are_requeued_together_beside_finished_ones(engines[0], of_each=of_each)


def test_rechecking_many_raced_leases_binds_a_bounded_count(bounded_engine: Tier1Engine) -> None:
    """Every expired item a peer re-leases between the sweep's read and its UPDATE is a miss the sweep re-reads in chunks."""
    scheduler = TokenSchedulerRepository(bounded_engine)
    _seed_run_rows_tokens(bounded_engine, _BOUNDED_TOKENS, leader_worker_id="leader")
    originals = _enqueue_tokens(scheduler, _BOUNDED_TOKENS)
    _expire_leases(bounded_engine, scheduler, _BOUNDED_TOKENS)
    fresh_expires_at = landscape_database_now(bounded_engine) + timedelta(seconds=300)
    raced: list[bool] = []

    @event.listens_for(bounded_engine, "before_cursor_execute")
    def peer_re_leases_every_item_before_the_update(
        _conn: object, cursor: sqlite3.Cursor, statement: str, _parameters: object, _context: object, _executemany: bool
    ) -> None:
        if raced or not _is_token_work_items_update(statement):
            return
        raced.append(True)
        cursor.execute(
            "UPDATE token_work_items SET lease_owner = ?, lease_expires_at = ? WHERE run_id = ?",
            ("peer-claimant", fresh_expires_at.isoformat(sep=" "), RUN_ID),
        )

    try:
        recovered = scheduler.recover_expired_leases(
            coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="leader", leader_epoch=1), stall_budget_seconds=0
        )
    finally:
        event.remove(bounded_engine, "before_cursor_execute", peer_re_leases_every_item_before_the_update)

    assert raced == [True]
    assert recovered == 0
    for token_id, original in originals.items():
        row = _work_item_row(bounded_engine, token_id)
        assert row["status"] == TokenWorkStatus.LEASED.value
        assert row["work_item_id"] == original.work_item_id
        assert row["lease_owner"] == "peer-claimant"
    assert SchedulerEventType.RECOVER_EXPIRED_LEASE.value not in _event_counts(bounded_engine)
