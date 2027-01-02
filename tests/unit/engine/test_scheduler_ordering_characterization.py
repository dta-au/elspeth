"""Characterization tests for durable token-scheduler admission, lease, and parking semantics.

These tests pin the CURRENT behavior of ``TokenSchedulerRepository`` (the
SQLite-backed work queue behind the durable token scheduler) at the repository
level, against a real Tier-1 SQLite engine:

1. Claim admission follows the documented deterministic ORDER BY policy
   ``(ingest_sequence, step_index, creation_seq)`` even across clock changes.
2. Lease semantics: a live lease cannot be re-claimed; an expired lease is
   recovered exactly once (with attempt bump + work_item_id rotation) and a
   recovery sweep never reaps the caller's own lease (self-steal guard, G1).
3. PENDING_SINK parking: a token parked at PENDING_SINK is non-terminal but
   does not block other tokens from being claimed and driven to terminal;
   the parked token is drained afterward via ``claim_pending_sink``. The
   durable scheduler_events timeline proves the overlapping lifecycles.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import create_engine, insert, select, update

from elspeth.contracts import NodeType
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    metadata,
    nodes_table,
    rows_table,
    run_coordination_table,
    runs_table,
    scheduler_events_table,
    token_work_items_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import expire_lease, landscape_database_now, member_token_for, recorded_read_ordinal

RUN_ID = "run-order"
LEADER_WORKER_ID = "worker-a"


def _make_scheduler_engine() -> Tier1Engine:
    engine = create_engine("sqlite:///:memory:", echo=False)
    LandscapeDB._configure_sqlite(engine)
    LandscapeDB._verify_sqlite_pragmas(engine, "sqlite:///:memory:")
    metadata.create_all(engine)
    return Tier1Engine(engine)


def _row_payload_json() -> str:
    return TokenSchedulerRepository.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))


def _insert_run_and_nodes(engine: Tier1Engine, *, now: datetime) -> CoordinationToken:
    """Insert the run plus two source nodes and one transform node."""
    coordination = RunCoordinationRepository(engine)
    with engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id=RUN_ID,
                started_at=now,
                config_hash=fake_sha256("config"),
                settings_json="{}",
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="v1",
                status="running",
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        for node_id, node_type, plugin in (
            ("source-a", NodeType.SOURCE, "csv"),
            ("source-b", NodeType.SOURCE, "csv"),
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
                    registered_at=now,
                )
            )
        authority = coordination.register_run_leader_on(conn, run_id=RUN_ID, worker_id=LEADER_WORKER_ID, window_seconds=3600)
    RunCoordinationRepository(engine).admit_follower(
        run_id=RUN_ID, worker_id="worker-b", config_hash=fake_sha256("config"), window_seconds=3600
    )
    return authority


def _insert_row_with_tokens(
    engine: Tier1Engine,
    *,
    row_id: str,
    source_node_id: str,
    source_row_index: int,
    ingest_sequence: int,
    token_ids: tuple[str, ...],
    now: datetime,
) -> None:
    with engine.begin() as conn:
        conn.execute(
            insert(rows_table).values(
                row_id=row_id,
                run_id=RUN_ID,
                source_node_id=source_node_id,
                row_index=ingest_sequence,
                source_row_index=source_row_index,
                ingest_sequence=ingest_sequence,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256(f"hash-{row_id}"),
                created_at=now,
            )
        )
        for token_id in token_ids:
            conn.execute(
                insert(tokens_table).values(
                    token_id=token_id,
                    row_id=row_id,
                    run_id=RUN_ID,
                    created_at=now,
                )
            )


def _claim_tokens_in_order(repo: TokenSchedulerRepository, *, member_token: WorkerMembershipToken) -> list[str]:
    """Claim every READY item without terminalizing; return token_ids in claim order."""
    claimed: list[str] = []
    while True:
        item = repo.claim_ready(member_token=member_token, lease_owner=member_token.worker_id, lease_seconds=300)
        if item is None:
            return claimed
        claimed.append(item.token_id)


def _events(engine: Tier1Engine) -> list[dict[str, object]]:
    with engine.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                select(scheduler_events_table).where(scheduler_events_table.c.run_id == RUN_ID).order_by(scheduler_events_table.c.seq)
            ).mappings()
        ]


def test_claim_ready_order_is_global_ingest_sequence_not_enqueue_order() -> None:
    """claim_ready admits work in global ingest_sequence order across sources, regardless of enqueue order."""
    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _row_payload_json()
    authority = _insert_run_and_nodes(engine, now=now)

    # Two sources, per-source row indices restarting at 0, global ingest_sequence 0..3.
    rows = (
        ("row-a0", "source-a", 0, 0, "token-a0"),
        ("row-a1", "source-a", 1, 1, "token-a1"),
        ("row-b0", "source-b", 0, 2, "token-b0"),
        ("row-b1", "source-b", 1, 3, "token-b1"),
    )
    for row_id, source_node_id, source_row_index, ingest_sequence, token_id in rows:
        _insert_row_with_tokens(
            engine,
            row_id=row_id,
            source_node_id=source_node_id,
            source_row_index=source_row_index,
            ingest_sequence=ingest_sequence,
            token_ids=(token_id,),
            now=now,
        )

    # Enqueue deliberately scrambled relative to ingest order.
    for row_id, ingest_sequence, token_id in (
        ("row-b1", 3, "token-b1"),
        ("row-a0", 0, "token-a0"),
        ("row-b0", 2, "token-b0"),
        ("row-a1", 1, "token-a1"),
    ):
        repo.enqueue_ready(
            member_token=authority.membership,
            token_id=token_id,
            row_id=row_id,
            node_id="normalize",
            step_index=1,
            ingest_sequence=ingest_sequence,
            row_payload_json=payload,
        )

    claimed = _claim_tokens_in_order(repo, member_token=authority.membership)

    assert claimed == ["token-a0", "token-a1", "token-b0", "token-b1"]


def test_two_workers_claim_by_step_then_emission_even_across_clock_changes() -> None:
    """A follower can claim the next sibling while its leader still holds the first."""
    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _row_payload_json()
    authority = _insert_run_and_nodes(engine, now=now)

    # Four sibling tokens on one row (fork-family shape): all share ingest_sequence 0.
    _insert_row_with_tokens(
        engine,
        row_id="row-0",
        source_node_id="source-a",
        source_row_index=0,
        ingest_sequence=0,
        token_ids=("token-w", "token-x", "token-y", "token-z"),
        now=now,
    )

    items = {}
    # token-w: later step_index, earliest created_at — must claim LAST.
    # token-x: first at step 1 despite a later timestamp.
    # token-y / token-z: exact (step_index, created_at) collision.
    # enqueue_ready stamps created_at (and available_at) from database time,
    # so all four rows are claimable at once and would tie on created_at;
    # the forensic created_at is then set directly so only the ORDER is
    # under test (ADR-047).
    t0 = now - timedelta(seconds=10)
    for token_id, step_index, created_at in (
        ("token-w", 2, t0),
        ("token-x", 1, t0 + timedelta(seconds=5)),
        ("token-y", 1, t0),
        ("token-z", 1, t0),
    ):
        items[token_id] = repo.enqueue_ready(
            member_token=authority.membership,
            token_id=token_id,
            row_id="row-0",
            node_id="normalize",
            step_index=step_index,
            ingest_sequence=0,
            row_payload_json=payload,
        )
        with engine.begin() as conn:
            conn.execute(
                update(token_work_items_table)
                .where(token_work_items_table.c.work_item_id == items[token_id].work_item_id)
                .values(created_at=created_at)
            )

    follower = member_token_for(engine, worker_id="worker-b")
    claimed = []
    for worker in (authority.membership, follower) * 2:
        item = repo.claim_ready(member_token=worker, lease_owner=worker.worker_id, lease_seconds=300)
        assert item is not None
        claimed.append(item.token_id)
    assert claimed == ["token-x", "token-y", "token-z", "token-w"]
    assert _claim_tokens_in_order(repo, member_token=follower) == []


def test_live_lease_is_not_reclaimable_and_expired_lease_recovers_exactly_once() -> None:
    """A live lease blocks claim and recovery; recovery never reaps the caller's own
    lease (G1 self-steal guard); an expired lease is recovered exactly once with an
    attempt bump and work_item_id rotation, then is claimable exactly once."""
    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _row_payload_json()
    authority = _insert_run_and_nodes(engine, now=now)
    _insert_row_with_tokens(
        engine,
        row_id="row-0",
        source_node_id="source-a",
        source_row_index=0,
        ingest_sequence=0,
        token_ids=("token-1",),
        now=now,
    )
    original = repo.enqueue_ready(
        member_token=authority.membership,
        token_id="token-1",
        row_id="row-0",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )

    claimed = repo.claim_ready(
        member_token=member_token_for(engine, worker_id="worker-a", run_id=RUN_ID), lease_owner="worker-a", lease_seconds=30
    )
    assert claimed is not None
    assert claimed.attempt == 1

    # Live lease: not claimable by a peer, not recoverable by anyone.
    assert (
        repo.claim_ready(
            member_token=member_token_for(engine, worker_id="worker-b", run_id=RUN_ID), lease_owner="worker-b", lease_seconds=30
        )
        is None
    )
    assert repo.recover_expired_leases(coordination_token=authority) == 0

    # Expired lease: the holder's own recovery sweep must NOT reap it (self-steal guard).
    expire_lease(engine, claimed.work_item_id)
    assert repo.recover_expired_leases(coordination_token=authority) == 0

    # Actual leadership takeover evicts the old leader, then recovers once.
    expired_seat = landscape_database_now(engine) - timedelta(seconds=1)
    with engine.begin() as conn:
        conn.execute(
            update(run_coordination_table).where(run_coordination_table.c.run_id == RUN_ID).values(leader_heartbeat_expires_at=expired_seat)
        )
    authority = RunCoordinationRepository(engine).acquire_run_leadership(
        run_id=RUN_ID, worker_id="replacement-leader", window_seconds=3600, entry_point="resume"
    )
    assert repo.recover_expired_leases(coordination_token=authority) == 1
    assert repo.recover_expired_leases(coordination_token=authority) == 0

    reclaimed = repo.claim_ready(
        member_token=member_token_for(engine, worker_id="worker-b", run_id=RUN_ID), lease_owner="worker-b", lease_seconds=30
    )
    assert reclaimed is not None
    assert reclaimed.token_id == "token-1"
    assert reclaimed.attempt == 2
    assert reclaimed.work_item_id != original.work_item_id
    # Exactly one recovered continuation exists.
    assert (
        repo.claim_ready(
            member_token=member_token_for(engine, worker_id="worker-b", run_id=RUN_ID), lease_owner="worker-b", lease_seconds=30
        )
        is None
    )

    recovery_events = [event for event in _events(engine) if event["event_type"] == SchedulerEventType.RECOVER_EXPIRED_LEASE.value]
    assert len(recovery_events) == 1
    assert recovery_events[0]["from_attempt"] == 1
    assert recovery_events[0]["to_attempt"] == 2
    assert recovery_events[0]["caller_owner"] == "replacement-leader"


def test_pending_sink_parked_token_does_not_block_later_tokens_and_drains_afterward() -> None:
    """A token parked at PENDING_SINK stays non-terminal while a later token is
    claimed and driven to TERMINAL past it; the parked token is then drained via
    claim_pending_sink. The scheduler_events timeline proves the overlap: token-2
    is admitted, advanced, and terminalized strictly between token-1's
    MARK_PENDING_SINK and token-1's MARK_PENDING_SINK_TERMINAL."""
    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _row_payload_json()
    authority = _insert_run_and_nodes(engine, now=now)
    for row_id, ingest_sequence, token_id in (("row-0", 0, "token-1"), ("row-1", 1, "token-2")):
        _insert_row_with_tokens(
            engine,
            row_id=row_id,
            source_node_id="source-a",
            source_row_index=ingest_sequence,
            ingest_sequence=ingest_sequence,
            token_ids=(token_id,),
            now=now,
        )
        repo.enqueue_ready(
            member_token=authority.membership,
            token_id=token_id,
            row_id=row_id,
            node_id="normalize",
            step_index=1,
            ingest_sequence=ingest_sequence,
            row_payload_json=payload,
        )

    first = repo.claim_ready(
        member_token=member_token_for(engine, worker_id="worker-a", run_id=RUN_ID), lease_owner="worker-a", lease_seconds=300
    )
    assert first is not None
    assert first.token_id == "token-1"
    repo.mark_pending_sink(
        member_token=authority.membership,
        work_item_id=first.work_item_id,
        row_payload_json=payload,
        sink_name="sink-a",
        outcome="success",
        path="default_flow",
        error_hash=None,
        error_message=None,
        expected_lease_owner="worker-a",
    )

    # token-1 is parked non-terminal; token-2 is still claimable past it.
    second = repo.claim_ready(
        member_token=member_token_for(engine, worker_id="worker-a", run_id=RUN_ID), lease_owner="worker-a", lease_seconds=300
    )
    assert second is not None
    assert second.token_id == "token-2"

    with engine.connect() as conn:
        parked_status = conn.execute(
            select(token_work_items_table.c.status).where(token_work_items_table.c.token_id == "token-1")
        ).scalar_one()
    assert parked_status == TokenWorkStatus.PENDING_SINK.value

    repo.mark_terminal(member_token=authority.membership, work_item_id=second.work_item_id, expected_lease_owner="worker-a")

    # The parked token drains afterward.
    drained = repo.claim_pending_sink(coordination_token=authority, lease_owner="worker-a", lease_seconds=300)
    assert drained is not None
    assert drained.token_id == "token-1"
    assert drained.work_item_id == first.work_item_id
    assert (
        repo.mark_pending_sink_terminal(
            token_id="token-1",
            expected_lease_owner="worker-a",
            coordination_token=authority,
        )
        == 1
    )

    timeline = [(event["event_type"], event["token_id"]) for event in _events(engine)]
    parked = timeline.index((SchedulerEventType.MARK_PENDING_SINK.value, "token-1"))
    overlap_claim = timeline.index((SchedulerEventType.CLAIM_READY.value, "token-2"))
    overlap_terminal = timeline.index((SchedulerEventType.MARK_TERMINAL.value, "token-2"))
    drained_terminal = timeline.index((SchedulerEventType.MARK_PENDING_SINK_TERMINAL.value, "token-1"))
    assert parked < overlap_claim < overlap_terminal < drained_terminal

    with engine.connect() as conn:
        final_statuses = dict(conn.execute(select(token_work_items_table.c.token_id, token_work_items_table.c.status)).all())
    assert final_statuses == {
        "token-1": TokenWorkStatus.TERMINAL.value,
        "token-2": TokenWorkStatus.TERMINAL.value,
    }
