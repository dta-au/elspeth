"""Task 1.3 (F1 durability unification): ``barrier_blocked_at`` write + read verbs.

``mark_blocked`` stamps ``token_work_items.barrier_blocked_at`` (epoch 20
column, previously written by nothing), and ``list_blocked_barrier_items`` is
the resume-side read verb that sweeps barrier holds — and ONLY barrier holds —
back out of the journal.

D1 discrimination rule: BLOCKED rows are dual-use. Barrier holds carry a
non-NULL ``barrier_key``; ADR-028 queue-holds carry a ``queue_key`` with a
NULL ``barrier_key``. Every barrier query must filter ``barrier_key IS NOT
NULL``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import insert, select

from elspeth.contracts import NodeType
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine
from elspeth.core.landscape.schema import (
    metadata,
    nodes_table,
    rows_table,
    run_workers_table,
    runs_table,
    token_work_items_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import assert_stamped_between, landscape_database_now, recorded_read_ordinal


def _make_scheduler_engine() -> Tier1Engine:
    from sqlalchemy import create_engine

    engine = create_engine("sqlite:///:memory:", echo=False)
    LandscapeDB._configure_sqlite(engine)
    LandscapeDB._verify_sqlite_pragmas(engine, "sqlite:///:memory:")
    metadata.create_all(engine)
    return Tier1Engine(engine)


def _seed_run(engine: Tier1Engine, *, run_id: str, tokens: list[tuple[str, str, int]], now: datetime) -> str:
    """Insert run/node/row/token prerequisites; return a serialized row payload.

    ``tokens`` is a list of ``(row_id, token_id, ingest_sequence)`` triples.
    """
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    row_payload_json = TokenSchedulerRepository.serialize_row_payload(
        PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )
    with engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id=run_id,
                started_at=now,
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
        conn.execute(
            insert(nodes_table).values(
                run_id=run_id,
                node_id="source-0",
                plugin_name="csv",
                node_type=NodeType.SOURCE.value,
                plugin_version="1.0",
                determinism="deterministic",
                config_hash=fake_sha256("config"),
                config_json="{}",
                registered_at=now,
            )
        )
        conn.execute(
            insert(nodes_table).values(
                run_id=run_id,
                node_id="normalize",
                plugin_name="identity",
                node_type=NodeType.TRANSFORM.value,
                plugin_version="1.0",
                determinism="deterministic",
                config_hash=fake_sha256("config"),
                config_json="{}",
                registered_at=now,
            )
        )
        for index, (row_id, token_id, ingest_sequence) in enumerate(tokens):
            conn.execute(
                insert(rows_table).values(
                    row_id=row_id,
                    run_id=run_id,
                    source_node_id="source-0",
                    row_index=index,
                    source_row_index=index,
                    ingest_sequence=ingest_sequence,
                    source_read_ordinal=recorded_read_ordinal(),
                    source_data_hash=fake_sha256(f"hash-{row_id}"),
                    created_at=now,
                )
            )
            conn.execute(
                insert(tokens_table).values(
                    token_id=token_id,
                    row_id=row_id,
                    run_id=run_id,
                    created_at=now,
                )
            )
        for worker_id in (f"{run_id}:w1",):
            conn.execute(
                insert(run_workers_table).values(
                    run_id=run_id,
                    worker_id=worker_id,
                    role="follower",
                    status="active",
                    registered_at=now,
                    heartbeat_expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
            )
    return row_payload_json


def _enqueue_and_block(
    repo,
    *,
    run_id: str,
    token_id: str,
    row_id: str,
    ingest_sequence: int,
    payload: str,
    queue_key: str | None,
    barrier_key: str | None,
) -> TokenWorkItem:
    """Enqueue one READY item, claim it, and block it at a queue or barrier.

    Performed one item at a time so ``claim_ready`` cannot pick up an earlier
    seeded READY item.
    """
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id=run_id, worker_id=f"{run_id}:w1"),
        token_id=token_id,
        row_id=row_id,
        node_id="normalize",
        step_index=1,
        ingest_sequence=ingest_sequence,
        row_payload_json=payload,
    )
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id=run_id, worker_id=f"{run_id}:w1"), lease_owner=f"{run_id}:w1", lease_seconds=30
    )
    assert claimed is not None
    assert claimed.work_item_id == item.work_item_id
    return cast(
        TokenWorkItem,
        repo.mark_blocked(
            member_token=WorkerMembershipToken(run_id=item.run_id, worker_id=f"{item.run_id}:w1"),
            work_item_id=item.work_item_id,
            row_payload_json=item.row_payload_json,
            queue_key=queue_key,
            barrier_key=barrier_key,
            expected_lease_owner=f"{run_id}:w1",
        ),
    )


def test_mark_blocked_stamps_barrier_blocked_at() -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    run_id = "run-1"
    now = datetime(2026, 6, 11, 3, 0, tzinfo=UTC)
    payload = _seed_run(engine, run_id="run-1", tokens=[("row-1", "token-1", 0)], now=now)
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="run-1:w1"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    assert (
        repo.claim_ready(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="run-1:w1"), lease_owner=f"{run_id}:w1", lease_seconds=30
        )
        is not None
    )

    # The hold instant is Landscape database time read inside mark_blocked's
    # transaction (ADR-047): the seed instant above is a 2026-06 process
    # value and must not appear on the row.
    blocked_from = landscape_database_now(engine)
    blocked = repo.mark_blocked(
        member_token=WorkerMembershipToken(run_id=item.run_id, worker_id=f"{item.run_id}:w1"),
        work_item_id=item.work_item_id,
        row_payload_json=item.row_payload_json,
        queue_key=None,
        barrier_key="agg-1",
        expected_lease_owner=f"{run_id}:w1",
    )
    blocked_until = landscape_database_now(engine)

    assert blocked.status is TokenWorkStatus.BLOCKED
    assert blocked.barrier_blocked_at is not None
    assert_stamped_between(blocked.barrier_blocked_at, start=blocked_from, end=blocked_until, tolerance=timedelta(0))
    assert blocked.barrier_blocked_at != now
    # Raw row check: SQLite's DateTime adapter stores tz-aware values naive.
    with engine.connect() as conn:
        raw = (
            conn.execute(select(token_work_items_table).where(token_work_items_table.c.work_item_id == item.work_item_id)).mappings().one()
        )
    assert raw["status"] == "blocked"
    assert raw["barrier_blocked_at"] == blocked.barrier_blocked_at.replace(tzinfo=None)


def test_mark_blocked_queue_hold_is_stamped_but_never_swept_as_barrier() -> None:
    """Queue-holds get the stamp too (single UPDATE shape, nothing reads it on that arm)."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = datetime(2026, 6, 11, 3, 0, tzinfo=UTC)
    payload = _seed_run(engine, run_id="run-1", tokens=[("row-1", "token-1", 0)], now=now)
    blocked = _enqueue_and_block(
        repo,
        run_id="run-1",
        token_id="token-1",
        row_id="row-1",
        ingest_sequence=0,
        payload=payload,
        queue_key="queue-1",
        barrier_key=None,
    )
    assert blocked.status is TokenWorkStatus.BLOCKED
    assert blocked.barrier_blocked_at is not None
    assert repo.list_blocked_barrier_items(run_id="run-1") == []


def test_list_blocked_barrier_items_returns_only_barrier_blocked_for_run() -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = datetime(2026, 6, 11, 3, 0, tzinfo=UTC)
    payload_a = _seed_run(
        engine,
        run_id="run-A",
        tokens=[("row-a1", "token-a1", 0), ("row-a2", "token-a2", 1), ("row-a3", "token-a3", 2)],
        now=now,
    )
    payload_b = _seed_run(engine, run_id="run-B", tokens=[("row-b1", "token-b1", 0)], now=now)

    # run-A: one barrier-BLOCKED item.
    _enqueue_and_block(
        repo,
        run_id="run-A",
        token_id="token-a1",
        row_id="row-a1",
        ingest_sequence=0,
        payload=payload_a,
        queue_key=None,
        barrier_key="agg-1",
    )
    # run-A: one ADR-028 queue-hold (status=blocked, queue_key set, barrier_key NULL).
    _enqueue_and_block(
        repo,
        run_id="run-A",
        token_id="token-a3",
        row_id="row-a3",
        ingest_sequence=2,
        payload=payload_a,
        queue_key="queue-1",
        barrier_key=None,
    )
    # run-B: one barrier-BLOCKED item (must not bleed into run-A's sweep).
    _enqueue_and_block(
        repo,
        run_id="run-B",
        token_id="token-b1",
        row_id="row-b1",
        ingest_sequence=0,
        payload=payload_b,
        queue_key=None,
        barrier_key="agg-1",
    )
    # run-A: one READY item (enqueued last so the claims above stay deterministic).
    repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-A", worker_id="run-A:w1"),
        token_id="token-a2",
        row_id="row-a2",
        node_id="normalize",
        step_index=1,
        ingest_sequence=1,
        row_payload_json=payload_a,
    )

    items = repo.list_blocked_barrier_items(run_id="run-A")

    assert [item.status for item in items] == [TokenWorkStatus.BLOCKED]
    assert items[0].token_id == "token-a1"
    assert items[0].barrier_key is not None  # queue-hold NOT swept in
    assert items[0].barrier_blocked_at is not None
    assert repo.count_blocked_barrier_items(run_id="run-A") == 1
    assert repo.count_blocked_barrier_items(run_id="run-B") == 1
    assert repo.count_blocked_barrier_items(run_id="missing-run") == 0


def test_list_blocked_barrier_items_orders_by_barrier_key_then_ingest_sequence() -> None:
    """The two leading keys of the barrier sweep are barrier and ingest sequence.

    Buffer ORDER at restore comes from batch_members.ordinal (Task 2.1), not
    from this verb — this ordering is for deterministic sweeps only.
    """
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = datetime(2026, 6, 11, 3, 0, tzinfo=UTC)
    payload = _seed_run(
        engine,
        run_id="run-1",
        tokens=[("row-1", "token-1", 0), ("row-2", "token-2", 1), ("row-3", "token-3", 2)],
        now=now,
    )
    # Block out of order relative to the expected sweep order.
    _enqueue_and_block(
        repo,
        run_id="run-1",
        token_id="token-1",
        row_id="row-1",
        ingest_sequence=0,
        payload=payload,
        queue_key=None,
        barrier_key="barrier-b",
    )
    _enqueue_and_block(
        repo,
        run_id="run-1",
        token_id="token-3",
        row_id="row-3",
        ingest_sequence=2,
        payload=payload,
        queue_key=None,
        barrier_key="barrier-a",
    )
    _enqueue_and_block(
        repo,
        run_id="run-1",
        token_id="token-2",
        row_id="row-2",
        ingest_sequence=1,
        payload=payload,
        queue_key=None,
        barrier_key="barrier-a",
    )

    items = repo.list_blocked_barrier_items(run_id="run-1")

    assert [(item.barrier_key, item.ingest_sequence) for item in items] == [
        ("barrier-a", 1),
        ("barrier-a", 2),
        ("barrier-b", 0),
    ]
