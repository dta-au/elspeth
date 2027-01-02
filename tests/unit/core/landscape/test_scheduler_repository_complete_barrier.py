"""Task 2.3 (F1 durability unification): ``complete_barrier`` — atomic consume+emit.

Barrier completion (consume the BLOCKED inputs + emit the outputs) is ONE
journal transaction. Out-of-claim flush outputs (timeout/EOF) previously
travelled in memory with no journal row until the sink write — the
unresumable crash window of elspeth-ae5183307b. ``complete_barrier`` closes
it: a single transaction validates the consumed set against the durable
BLOCKED set, terminalizes consumed rows, and inserts/transitions emissions.

``mark_blocked_barrier_terminal`` and ``mark_blocked_barrier_pending_sink_many``
remain public permanently as delegating wrappers (their own tests pin the
legacy partial-release semantics and event shapes; they MUST stay green
unmodified).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, insert, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts import NodeType
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import FrameKind, TerminalOutcome, TerminalPath
from elspeth.contracts.error_hash import compute_error_hash
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.scheduler import BarrierEmission, BarrierTerminalOutcomeSpec, SchedulerEventType, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.schema import (
    metadata,
    nodes_table,
    rows_table,
    run_coordination_table,
    run_workers_table,
    runs_table,
    scheduler_events_table,
    token_outcomes_table,
    token_work_items_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import recorded_read_ordinal


def test_complete_barrier_rolls_back_terminal_outcomes_with_journal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fault during empty-output outcomes exposes neither half of completion."""
    from elspeth.core.landscape.scheduler import barrier as barrier_module

    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)
    real_record = barrier_module.record_terminal_outcomes_guarded
    calls = 0

    def fail_during_second_outcome(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1
        real_record(*args, **kwargs)
        raise RuntimeError("injected terminal-outcome failure")

    monkeypatch.setattr(barrier_module, "record_terminal_outcomes_guarded", fail_during_second_outcome)
    terminal_outcomes = tuple(
        BarrierTerminalOutcomeSpec(
            token_id=token_id,
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.FILTER_DROPPED,
        )
        for token_id in ("t1", "t2", "t3")
    )

    with pytest.raises(RuntimeError, match="injected terminal-outcome failure"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2", "t3"],
            emitted_pending_sink=[],
            emitted_ready=[],
            intake_snapshot_token_ids=frozenset({"t1", "t2", "t3"}),
            coordination_token=COORD_TOKEN,
            terminal_outcomes=terminal_outcomes,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}
    with engine.connect() as conn:
        assert tuple(conn.execute(select(token_outcomes_table.c.token_id))) == ()


RUN_ID = "R"
BARRIER_KEY = "agg-1"
NOW = datetime(2026, 6, 11, 4, 0, tzinfo=UTC)
LEADER_WORKER_ID = "test-leader"
# Epoch-1 seat token — seeded into run_coordination_table by _seed_run_grouped
# so that complete_barrier's REQUIRED coordination_token is satisfied.
COORD_TOKEN = CoordinationToken(run_id=RUN_ID, worker_id=LEADER_WORKER_ID, leader_epoch=1)


def _make_scheduler_engine() -> Tier1Engine:
    from sqlalchemy import create_engine

    engine = create_engine("sqlite:///:memory:", echo=False)
    LandscapeDB._configure_sqlite(engine)
    LandscapeDB._verify_sqlite_pragmas(engine, "sqlite:///:memory:")
    metadata.create_all(engine)
    return Tier1Engine(engine)


def _seed_run(engine: Tier1Engine, *, run_id: str, tokens: list[tuple[str, str, int]], now: datetime) -> str:
    """Insert run/node/row/token prerequisites; return a serialized row payload.

    ``tokens`` is a list of ``(row_id, token_id, ingest_sequence)`` triples,
    one row per token.
    """
    return _seed_run_grouped(
        engine,
        run_id=run_id,
        rows=[(row_id, ingest_sequence) for row_id, _token_id, ingest_sequence in tokens],
        tokens=[(row_id, token_id) for row_id, token_id, _ingest_sequence in tokens],
        now=now,
    )


def _seed_run_grouped(
    engine: Tier1Engine,
    *,
    run_id: str,
    rows: list[tuple[str, int]],
    tokens: list[tuple[str, str]],
    now: datetime,
) -> str:
    """Insert run/node/row/token prerequisites; return a serialized row payload.

    ``rows`` is a list of ``(row_id, ingest_sequence)`` pairs; ``tokens`` is a
    list of ``(row_id, token_id)`` pairs — multiple tokens may share a row,
    the coalesce-group shape (fork/expand children inherit their parent's
    row_id).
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
        for index, (row_id, ingest_sequence) in enumerate(rows):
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
        for row_id, token_id in tokens:
            conn.execute(
                insert(tokens_table).values(
                    token_id=token_id,
                    row_id=row_id,
                    run_id=run_id,
                    created_at=now,
                )
            )
        # Epoch-1 coordination seat so complete_barrier's REQUIRED token fence passes.
        conn.execute(
            insert(run_coordination_table).values(
                run_id=run_id,
                leader_worker_id=LEADER_WORKER_ID,
                leader_epoch=1,
                leader_heartbeat_expires_at=now + timedelta(hours=1),
                updated_at=now,
            )
        )
        for worker_id in ("w1", "w-next", "w-ready", "w-merged", LEADER_WORKER_ID):
            conn.execute(
                insert(run_workers_table).values(
                    run_id=run_id,
                    worker_id=worker_id,
                    role="leader" if worker_id == LEADER_WORKER_ID else "follower",
                    entry_point="run" if worker_id == LEADER_WORKER_ID else "join",
                    status="active",
                    registered_at=now,
                    heartbeat_expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
            )
    return row_payload_json


def _enqueue_and_block(
    repo,
    *,
    token_id: str,
    row_id: str,
    ingest_sequence: int,
    payload: str,
    barrier_key: str = BARRIER_KEY,
) -> None:
    """Enqueue one READY item, claim it, and block it at the barrier."""
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="w1"),
        token_id=token_id,
        row_id=row_id,
        node_id="normalize",
        step_index=1,
        ingest_sequence=ingest_sequence,
        row_payload_json=payload,
    )
    claimed = repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="w1"), lease_owner="w1", lease_seconds=30)
    assert claimed is not None
    assert claimed.work_item_id == item.work_item_id
    repo.mark_blocked(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="w1"),
        work_item_id=item.work_item_id,
        row_payload_json=item.row_payload_json,
        queue_key=None,
        barrier_key=barrier_key,
        expected_lease_owner="w1",
    )


def _seed_three_blocked(engine: Tier1Engine, repo, *, extra_tokens: list[tuple[str, str, int]] | None = None) -> str:
    payload = _seed_run(
        engine,
        run_id=RUN_ID,
        tokens=[("r1", "t1", 0), ("r2", "t2", 1), ("r3", "t3", 2), *(extra_tokens or [])],
        now=NOW,
    )
    for ingest_sequence, (row_id, token_id) in enumerate([("r1", "t1"), ("r2", "t2"), ("r3", "t3")]):
        _enqueue_and_block(repo, token_id=token_id, row_id=row_id, ingest_sequence=ingest_sequence, payload=payload)
    return payload


def _statuses(engine: Tier1Engine, token_ids: list[str]) -> set[str]:
    with engine.connect() as conn:
        rows = (
            conn.execute(
                select(token_work_items_table.c.status)
                .where(token_work_items_table.c.run_id == RUN_ID)
                .where(token_work_items_table.c.token_id.in_(token_ids))
            )
            .scalars()
            .all()
        )
    assert len(rows) == len(token_ids)
    return set(rows)


def _row_for_token(engine: Tier1Engine, token_id: str):
    with engine.connect() as conn:
        return (
            conn.execute(
                select(token_work_items_table)
                .where(token_work_items_table.c.run_id == RUN_ID)
                .where(token_work_items_table.c.token_id == token_id)
            )
            .mappings()
            .one()
        )


def _events(engine: Tier1Engine) -> list[dict]:
    with engine.connect() as conn:
        events = select(scheduler_events_table).order_by(scheduler_events_table.c.seq)
        return [dict(row) for row in conn.execute(events).mappings().all()]


def _terminal_lane_work_item_id(token_id: str, attempt: int = 1) -> str:
    return hashlib.sha256(f"{RUN_ID}:{token_id}:<terminal>:{attempt}".encode()).hexdigest()


def _make_repo():
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    return engine, TokenSchedulerRepository(engine)


def test_complete_barrier_consumes_and_emits_atomically() -> None:
    engine, repo = _make_repo()
    payload = _seed_three_blocked(engine, repo, extra_tokens=[("r-agg", "t-agg-out", 3)])

    n = repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=["t1", "t2", "t3"],
        emitted_pending_sink=[
            BarrierEmission(
                token_id="t-agg-out",
                row_id="r-agg",
                row_payload_json=payload,
                sink_name="out",
                outcome="success",
                path=TerminalPath.DEFAULT_FLOW.value,
                step_index=4,
                ingest_sequence=3,
            )
        ],
        emitted_ready=[],
        coordination_token=COORD_TOKEN,
    )

    assert n == 3
    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.TERMINAL.value}
    # Consumed payloads are scrubbed.
    for token_id in ("t1", "t2", "t3"):
        scrubbed = json.loads(_row_for_token(engine, token_id)["row_payload_json"])
        assert scrubbed["row_payload"] == "purged"

    out = _row_for_token(engine, "t-agg-out")
    assert out["status"] == TokenWorkStatus.PENDING_SINK.value
    assert out["node_id"] is None  # terminal lane
    assert out["work_item_id"] == _terminal_lane_work_item_id("t-agg-out")
    assert out["attempt"] == 1
    assert out["pending_sink_name"] == "out"
    assert out["pending_outcome"] == "success"
    assert out["pending_path"] == TerminalPath.DEFAULT_FLOW.value
    assert out["row_payload_json"] == payload
    assert out["lease_owner"] is None

    events = _events(engine)
    terminal_events = [e for e in events if e["event_type"] == SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL.value]
    assert len(terminal_events) == 3
    # Consumed events keep the existing barrier event context shape.
    assert all(json.loads(e["context_json"]) == {"barrier_key": BARRIER_KEY} for e in terminal_events)
    emission_events = [e for e in events if e["event_type"] == SchedulerEventType.MARK_PENDING_SINK.value]
    assert len(emission_events) == 1
    assert emission_events[0]["token_id"] == "t-agg-out"
    assert emission_events[0]["from_status"] is None
    assert emission_events[0]["to_status"] == TokenWorkStatus.PENDING_SINK.value
    # Emission events carry the atomic-completion context.
    assert json.loads(emission_events[0]["context_json"]) == {"barrier_key": BARRIER_KEY, "consumed_count": 3}


def test_complete_barrier_refuses_partial_consumed_set() -> None:
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    with pytest.raises(AuditIntegrityError, match=r"uncovered token_ids.*t3"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2"],
            emitted_pending_sink=[],
            emitted_ready=[],
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_refuses_consumed_tokens_missing_from_blocked_set() -> None:
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    with pytest.raises(AuditIntegrityError, match=r"missing token_ids.*t4"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2", "t3", "t4"],
            emitted_pending_sink=[],
            emitted_ready=[],
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_crash_atomicity() -> None:
    """A natural failure INSIDE the txn rolls back the consumed transitions.

    The fresh PENDING_SINK insert uses the deterministic sha256 work_item_id
    (run_id:token_id:<terminal>:attempt). Seeding a terminal-lane row for the
    emitted token first makes the INSERT collide inside the transaction AFTER
    the consumed rows have been terminalized — everything must roll back.
    """
    engine, repo = _make_repo()
    payload = _seed_three_blocked(engine, repo, extra_tokens=[("r-dup", "t-dup", 3)])
    # Occupy the terminal lane identity for t-dup (attempt=1, node_id NULL).
    repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="w1"),
        token_id="t-dup",
        row_id="r-dup",
        node_id=None,
        step_index=4,
        ingest_sequence=3,
        row_payload_json=payload,
    )
    events_before = len(_events(engine))

    # The strict insert wraps the in-txn IntegrityError into LandscapeRecordError.
    with pytest.raises(LandscapeRecordError):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2", "t3"],
            emitted_pending_sink=[
                BarrierEmission(
                    token_id="t-dup",
                    row_id="r-dup",
                    row_payload_json=payload,
                    sink_name="out",
                    outcome="success",
                    path=TerminalPath.DEFAULT_FLOW.value,
                    step_index=4,
                    ingest_sequence=3,
                )
            ],
            emitted_ready=[],
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}
    assert _row_for_token(engine, "t-dup")["status"] == TokenWorkStatus.READY.value
    # No event from the failed completion survives the rollback.
    assert len(_events(engine)) == events_before


def test_complete_barrier_refuses_when_durable_rows_outnumber_the_consumed_set() -> None:
    """The repository is the ONE authority for a barrier's consumed-set count.

    0806d6506 deleted the engine's post-commit copies of this check, so the
    guard in ``_terminalize_consumed_barrier_rows`` is the only thing that
    notices a consumed token backed by more than one durable BLOCKED row
    (here: a second BLOCKED row for ``t1`` at the next attempt). Terminalizing
    both would record one live consumption as two durable ones. The whole
    completion must refuse and roll back: no status flips, no scheduler event,
    no terminal outcome. Without the guard the completion commits (mutant
    ``if False:`` at the count check -> this test goes red).
    """
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)
    with engine.begin() as conn:
        duplicate = dict(conn.execute(select(token_work_items_table).where(token_work_items_table.c.token_id == "t1")).mappings().one())
        duplicate["work_item_id"] = f"{duplicate['work_item_id']}-second"
        del duplicate["creation_seq"]
        duplicate["attempt"] = duplicate["attempt"] + 1
        conn.execute(insert(token_work_items_table).values(**duplicate))
    events_before = len(_events(engine))

    with pytest.raises(AuditIntegrityError, match=r"live consumed 3 token\(s\), but durable scheduler terminalized 4"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2", "t3"],
            emitted_pending_sink=[],
            emitted_ready=[],
            intake_snapshot_token_ids=frozenset({"t1", "t2", "t3"}),
            coordination_token=COORD_TOKEN,
            terminal_outcomes=tuple(
                BarrierTerminalOutcomeSpec(token_id=token_id, outcome=TerminalOutcome.SUCCESS, path=TerminalPath.FILTER_DROPPED)
                for token_id in ("t1", "t2", "t3")
            ),
        )

    with engine.connect() as conn:
        statuses = conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == RUN_ID)).scalars().all()
        assert tuple(conn.execute(select(token_outcomes_table.c.token_id))) == ()
    assert sorted(statuses) == [TokenWorkStatus.BLOCKED.value] * 4
    assert len(_events(engine)) == events_before


def test_complete_barrier_passthrough_handoff_counts_toward_blocked_coverage() -> None:
    """A buffered token handed off via emitted_pending_sink transitions its OWN BLOCKED row."""
    engine, repo = _make_repo()
    payload = _seed_three_blocked(engine, repo)
    blocked_row_before = dict(_row_for_token(engine, "t3"))

    n = repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=["t1", "t2"],
        emitted_pending_sink=[
            BarrierEmission(
                token_id="t3",
                row_payload_json=payload,
                sink_name="out",
                outcome="success",
                path="default_flow",
            )
        ],
        emitted_ready=[],
        coordination_token=COORD_TOKEN,
    )

    assert n == 2
    assert _statuses(engine, ["t1", "t2"]) == {TokenWorkStatus.TERMINAL.value}
    out = _row_for_token(engine, "t3")
    # Passthrough: same work_item_id and node cursor — BLOCKED -> PENDING_SINK in place.
    assert out["work_item_id"] == blocked_row_before["work_item_id"]
    assert out["node_id"] == blocked_row_before["node_id"]
    assert out["status"] == TokenWorkStatus.PENDING_SINK.value
    assert out["pending_sink_name"] == "out"
    assert out["row_payload_json"] == payload

    emission_events = [e for e in _events(engine) if e["event_type"] == SchedulerEventType.MARK_PENDING_SINK.value]
    assert len(emission_events) == 1
    assert emission_events[0]["from_status"] == TokenWorkStatus.BLOCKED.value
    assert json.loads(emission_events[0]["context_json"]) == {"barrier_key": BARRIER_KEY, "consumed_count": 2}


def test_passthrough_events_follow_blocked_siblings_in_emission_order() -> None:
    engine, repo = _make_repo()
    siblings = ["held-c", "held-a"]
    payload = _seed_run_grouped(engine, run_id=RUN_ID, rows=[("r1", 0)], tokens=[("r1", token) for token in siblings], now=NOW)
    for token in siblings:
        _enqueue_and_block(repo, token_id=token, row_id="r1", ingest_sequence=0, payload=payload)
    assert _row_for_token(engine, siblings[0])["work_item_id"] > _row_for_token(engine, siblings[1])["work_item_id"]

    repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=[],
        emitted_pending_sink=[
            BarrierEmission(token_id=token, row_payload_json=payload, sink_name="out", outcome="success", path="default_flow")
            for token in reversed(siblings)
        ],
        emitted_ready=[],
        coordination_token=COORD_TOKEN,
    )
    assert [e["token_id"] for e in _events(engine) if e["event_type"] == SchedulerEventType.MARK_PENDING_SINK] == siblings


def test_complete_barrier_snapshot_equal_to_durable_is_n1_parity() -> None:
    """§E.3 N=1 algebra: snapshot == durable behaves exactly like no snapshot."""
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    n = repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=["t1", "t2", "t3"],
        emitted_pending_sink=[],
        emitted_ready=[],
        intake_snapshot_token_ids=frozenset({"t1", "t2", "t3"}),
        coordination_token=COORD_TOKEN,
    )

    assert n == 3
    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.TERMINAL.value}
    terminal_events = [e for e in _events(engine) if e["event_type"] == SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL.value]
    assert len(terminal_events) == 3
    # Empty late set by construction: no late_arrival_token_ids key anywhere.
    assert all(json.loads(e["context_json"]) == {"barrier_key": BARRIER_KEY} for e in terminal_events)


def test_complete_barrier_late_arrival_outside_snapshot_stays_blocked() -> None:
    """§E.3: a durable BLOCKED row OUTSIDE the snapshot is a late arrival —
    it legitimately stays BLOCKED (no orphan Tier-1) and the completion's
    emission events record it as late_arrival_token_ids for forensics.

    Re-pins the protective intent of the deleted leased-exclusion coverage
    test: the snapshot is what now narrows the exhaustiveness universe.
    """
    engine, repo = _make_repo()
    payload = _seed_three_blocked(engine, repo, extra_tokens=[("r-next", "t-next", 3)])

    n = repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=["t1", "t2"],
        emitted_pending_sink=[],
        emitted_ready=[
            BarrierEmission(
                token_id="t-next",
                row_id="r-next",
                row_payload_json=payload,
                node_id="normalize",
                step_index=4,
                ingest_sequence=3,
            )
        ],
        intake_snapshot_token_ids=frozenset({"t1", "t2"}),
        coordination_token=COORD_TOKEN,
    )

    assert n == 2
    assert _statuses(engine, ["t1", "t2"]) == {TokenWorkStatus.TERMINAL.value}
    assert _row_for_token(engine, "t3")["status"] == TokenWorkStatus.BLOCKED.value, "late arrival stays BLOCKED"
    # Emission events carry the late set; consumed events keep the pinned legacy shape.
    enqueue_events = [e for e in _events(engine) if e["event_type"] == SchedulerEventType.ENQUEUE.value and e["token_id"] == "t-next"]
    assert len(enqueue_events) == 1
    assert json.loads(enqueue_events[0]["context_json"]) == {
        "barrier_key": BARRIER_KEY,
        "consumed_count": 2,
        "late_arrival_token_ids": ["t3"],
    }
    terminal_events = [e for e in _events(engine) if e["event_type"] == SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL.value]
    assert all(json.loads(e["context_json"]) == {"barrier_key": BARRIER_KEY} for e in terminal_events)


def test_complete_barrier_snapshot_minus_durable_is_tier1() -> None:
    """§E.3: the leader believes in a token the journal does not hold."""
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    with pytest.raises(AuditIntegrityError, match=r"no durable BLOCKED row.*t-ghost"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2", "t3"],
            emitted_pending_sink=[],
            emitted_ready=[],
            intake_snapshot_token_ids=frozenset({"t1", "t2", "t3", "t-ghost"}),
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_consumed_outside_snapshot_is_tier1() -> None:
    """§E.3: consuming a token outside the adopted firing group is a caller bug."""
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    with pytest.raises(AuditIntegrityError, match=r"outside its own intake snapshot.*t3"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2", "t3"],
            emitted_pending_sink=[],
            emitted_ready=[],
            intake_snapshot_token_ids=frozenset({"t1", "t2"}),
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_handed_off_outside_snapshot_is_tier1() -> None:
    """§E.3: a buffered passthrough handoff outside the snapshot is refused too."""
    engine, repo = _make_repo()
    payload = _seed_three_blocked(engine, repo)

    with pytest.raises(AuditIntegrityError, match=r"handed\s+off buffered token\(s\) outside its own intake snapshot.*t3"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2"],
            emitted_pending_sink=[
                BarrierEmission(
                    token_id="t3",
                    row_payload_json=payload,
                    sink_name="out",
                    outcome="success",
                    path="default_flow",
                )
            ],
            emitted_ready=[],
            intake_snapshot_token_ids=frozenset({"t1", "t2"}),
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_snapshot_orphan_within_snapshot_is_tier1() -> None:
    """§E.3 middle arm: ``(durable ∩ snapshot) - consumed - handed_off`` is the
    ORIGINAL orphaning invariant, preserved inside the snapshot universe — a
    token the leader adopted but neither consumed nor handed off still raises."""
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    with pytest.raises(AuditIntegrityError, match=r"uncovered token_ids.*t3"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2"],
            emitted_pending_sink=[],
            emitted_ready=[],
            intake_snapshot_token_ids=frozenset({"t1", "t2", "t3"}),
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_explicit_none_snapshot_is_durable_universe_exhaustiveness() -> None:
    """Explicit pin of the ``intake_snapshot_token_ids=None`` arm (§E.3).

    ``None`` means the exhaustiveness universe is the WHOLE durable BLOCKED
    set — the exact pre-§E.2 semantics every wrapper/N=1 caller relies on.
    This is the most dangerous silent inversion in the snapshot relaxation:
    if ``None`` ever started meaning "empty snapshot" (late-arrival
    everything), partial flushes would silently strand BLOCKED rows instead
    of raising. Pinned in both directions: partial set refused, full set
    accepted.
    """
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    with pytest.raises(AuditIntegrityError, match=r"uncovered token_ids.*t3"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2"],
            emitted_pending_sink=[],
            emitted_ready=[],
            intake_snapshot_token_ids=None,
            coordination_token=COORD_TOKEN,
        )
    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}

    n = repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=["t1", "t2", "t3"],
        emitted_pending_sink=[],
        emitted_ready=[],
        intake_snapshot_token_ids=None,
        coordination_token=COORD_TOKEN,
    )
    assert n == 3
    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.TERMINAL.value}


def test_complete_barrier_leased_exclusion_token_id_parameter_is_deleted() -> None:
    """§E.2 signature pin: the in-claim arm is removed, so the LEASED
    triggering-token exemption parameter no longer exists — passing it is a
    TypeError, not a silently ignored kwarg. (The four deleted
    leased-exclusion tests are replaced by the §E.3 snapshot tests above:
    the triggering token is now BLOCKED like any arrival and needs no
    exemption.)"""
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    with pytest.raises(TypeError, match="leased_exclusion_token_id"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2"],
            emitted_pending_sink=[],
            emitted_ready=[],
            leased_exclusion_token_id="t3",
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_emitted_ready_inserts_ready_rows_with_enqueue_events() -> None:
    engine, repo = _make_repo()
    payload = _seed_three_blocked(engine, repo, extra_tokens=[("r-next", "t-next", 3)])

    n = repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=["t1", "t2", "t3"],
        emitted_pending_sink=[],
        emitted_ready=[
            BarrierEmission(
                token_id="t-next",
                row_id="r-next",
                row_payload_json=payload,
                node_id="normalize",
                step_index=4,
                ingest_sequence=3,
            )
        ],
        coordination_token=COORD_TOKEN,
    )

    assert n == 3
    out = _row_for_token(engine, "t-next")
    assert out["status"] == TokenWorkStatus.READY.value
    assert out["node_id"] == "normalize"
    assert out["attempt"] == 1
    enqueue_events = [e for e in _events(engine) if e["event_type"] == SchedulerEventType.ENQUEUE.value]
    emission_enqueues = [e for e in enqueue_events if e["token_id"] == "t-next"]
    assert len(emission_enqueues) == 1
    assert json.loads(emission_enqueues[0]["context_json"]) == {"barrier_key": BARRIER_KEY, "consumed_count": 3}

    # The emitted READY continuation is claimable like any other.
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="w-next"), lease_owner="w-next", lease_seconds=30
    )
    assert claimed is not None
    assert claimed.token_id == "t-next"


def test_complete_barrier_ready_emissions_claim_in_declared_tuple_order() -> None:
    """Same-row row_union continuations must not fall through to token-hash order."""
    engine, repo = _make_repo()
    payload = _seed_run_grouped(
        engine,
        run_id=RUN_ID,
        rows=[("r1", 0)],
        tokens=[
            ("r1", "held-c"),
            ("r1", "held-a"),
            ("r1", "token-a"),
            ("r1", "token-b"),
        ],
        now=NOW,
    )
    _enqueue_and_block(
        repo,
        token_id="held-c",
        row_id="r1",
        ingest_sequence=0,
        payload=payload,
        barrier_key="variant_union",
    )
    _enqueue_and_block(
        repo,
        token_id="held-a",
        row_id="r1",
        ingest_sequence=0,
        payload=payload,
        barrier_key="variant_union",
    )

    repo.complete_barrier(
        barrier_key="variant_union",
        consumed_token_ids=["held-a", "held-c"],
        emitted_pending_sink=[],
        emitted_ready=[
            BarrierEmission(
                token_id="token-a",
                row_id="r1",
                row_payload_json=payload,
                node_id="normalize",
                step_index=2,
                ingest_sequence=0,
                lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-variant-union", member_key="control"),),
            ),
            BarrierEmission(
                token_id="token-b",
                row_id="r1",
                row_payload_json=payload,
                node_id="normalize",
                step_index=2,
                ingest_sequence=0,
                lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-variant-union", member_key="treatment"),),
            ),
        ],
        scope_row_id="r1",
        coordination_token=COORD_TOKEN,
    )

    first_row = _row_for_token(engine, "token-a")
    second_row = _row_for_token(engine, "token-b")
    assert first_row["created_at"] == first_row["available_at"]
    assert second_row["created_at"] == second_row["available_at"]
    assert first_row["creation_seq"] < second_row["creation_seq"]
    assert _row_for_token(engine, "held-c")["work_item_id"] > _row_for_token(engine, "held-a")["work_item_id"]
    assert [event["token_id"] for event in _events(engine) if event["event_type"] == SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL] == [
        "held-c",
        "held-a",
    ]
    assert first_row["work_item_id"] > second_row["work_item_id"], (
        "test tokens must collide against declared order under the hash tiebreaker"
    )

    claimed = [
        repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="w-ready"), lease_owner="w-ready", lease_seconds=30),
        repo.claim_ready(member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="w-ready"), lease_owner="w-ready", lease_seconds=30),
    ]
    assert [item.token_id if item is not None else None for item in claimed] == ["token-a", "token-b"]


def test_complete_barrier_rejects_duplicate_consumed_token_ids() -> None:
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    with pytest.raises(AuditIntegrityError, match="duplicate"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t1", "t2", "t3"],
            emitted_pending_sink=[],
            emitted_ready=[],
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_rejects_consumed_token_also_emitted() -> None:
    engine, repo = _make_repo()
    payload = _seed_three_blocked(engine, repo)

    with pytest.raises(AuditIntegrityError, match="both consumed and emitted"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2", "t3"],
            emitted_pending_sink=[
                BarrierEmission(
                    token_id="t3",
                    row_payload_json=payload,
                    sink_name="out",
                    outcome="success",
                    path="default_flow",
                )
            ],
            emitted_ready=[],
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


def test_wrappers_delegate_preserving_legacy_partial_release() -> None:
    """The two public wrappers keep their pinned semantics over complete_barrier.

    Partial release (blocked rows not named stay BLOCKED) is pinned by
    test_scheduler_barrier_completion_only_terminalizes_consumed_tokens and the
    lifecycle state machine; this is a delegation smoke test, not the pin.
    """
    from elspeth.contracts.scheduler import BlockedPendingSinkHandoff

    engine, repo = _make_repo()
    payload = _seed_three_blocked(engine, repo)

    transitioned = repo.mark_blocked_barrier_pending_sink_many(
        barrier_key=BARRIER_KEY,
        handoffs={
            "t1": BlockedPendingSinkHandoff(
                row_payload_json=payload,
                sink_name="out",
                outcome="success",
                path="default_flow",
                error_hash=None,
                error_message=None,
            )
        },
        coordination_token=COORD_TOKEN,
    )
    assert transitioned == 1
    # Legacy wrapper event context carries NO consumed_count.
    handoff_events = [e for e in _events(engine) if e["event_type"] == SchedulerEventType.MARK_PENDING_SINK.value]
    assert json.loads(handoff_events[0]["context_json"]) == {"barrier_key": BARRIER_KEY}

    terminalized = repo.mark_blocked_barrier_terminal(
        barrier_key=BARRIER_KEY,
        token_ids=("t2",),  # t3 left blocked: legacy partial release
        coordination_token=COORD_TOKEN,
    )
    assert terminalized == 1
    assert _row_for_token(engine, "t2")["status"] == TokenWorkStatus.TERMINAL.value
    assert _row_for_token(engine, "t3")["status"] == TokenWorkStatus.BLOCKED.value


COALESCE_KEY = "coalesce:merge"


def _seed_two_coalesce_groups(engine: Tier1Engine, repo, *, extra_tokens: list[tuple[str, str]] | None = None) -> str:
    """Two rows' branch groups BLOCKED under ONE shared coalesce barrier_key.

    Coalesce barriers key on coalesce_name, shared by ALL row_ids pending at
    the coalesce; fork children inherit their parent's row_id, so each pending
    group is (run_id, barrier_key, row_id). ``extra_tokens`` registers
    additional (row_id, token_id) pairs without blocking them (e.g. the merged
    output child of a coalesce fire).
    """
    payload = _seed_run_grouped(
        engine,
        run_id=RUN_ID,
        rows=[("r1", 0), ("r2", 1)],
        tokens=[("r1", "t1a"), ("r1", "t1b"), ("r2", "t2a"), ("r2", "t2b"), *(extra_tokens or [])],
        now=NOW,
    )
    for token_id, row_id, ingest_sequence in [("t1a", "r1", 0), ("t1b", "r1", 0), ("t2a", "r2", 1), ("t2b", "r2", 1)]:
        _enqueue_and_block(
            repo,
            token_id=token_id,
            row_id=row_id,
            ingest_sequence=ingest_sequence,
            payload=payload,
            barrier_key=COALESCE_KEY,
        )
    return payload


def test_complete_barrier_scope_row_id_isolates_coalesce_group() -> None:
    """A strict coalesce fire scoped to one row consumes ONLY that row's branches.

    Without scope_row_id the shared coalesce barrier_key would make r2's held
    branches look uncovered and spuriously trip the would-orphan check.
    """
    engine, repo = _make_repo()
    _seed_two_coalesce_groups(engine, repo)

    n = repo.complete_barrier(
        barrier_key=COALESCE_KEY,
        consumed_token_ids=["t1a", "t1b"],
        emitted_pending_sink=[],
        emitted_ready=[],
        scope_row_id="r1",
        coordination_token=COORD_TOKEN,
    )

    assert n == 2
    assert _statuses(engine, ["t1a", "t1b"]) == {TokenWorkStatus.TERMINAL.value}
    # The other row's pending group is untouched.
    assert _statuses(engine, ["t2a", "t2b"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_scoped_group_still_catches_cross_group_consumed_token() -> None:
    """scope_row_id narrows the missing-token cross-check too: another group's token is refused."""
    engine, repo = _make_repo()
    _seed_two_coalesce_groups(engine, repo)

    with pytest.raises(AuditIntegrityError, match=r"missing token_ids.*t2a.*scope_row_id='r1'"):
        repo.complete_barrier(
            barrier_key=COALESCE_KEY,
            consumed_token_ids=["t1a", "t1b", "t2a"],
            emitted_pending_sink=[],
            emitted_ready=[],
            scope_row_id="r1",
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1a", "t1b", "t2a", "t2b"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_scoped_group_still_catches_uncovered_blocked_row() -> None:
    """Exhaustiveness still holds WITHIN the scoped group: a held branch left behind raises."""
    engine, repo = _make_repo()
    _seed_two_coalesce_groups(engine, repo)

    with pytest.raises(AuditIntegrityError, match=r"uncovered token_ids.*t1b.*scope_row_id='r1'"):
        repo.complete_barrier(
            barrier_key=COALESCE_KEY,
            consumed_token_ids=["t1a"],
            emitted_pending_sink=[],
            emitted_ready=[],
            scope_row_id="r1",
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1a", "t1b", "t2a", "t2b"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_scope_row_id_requires_exhaustive_release() -> None:
    """scope_row_id is meaningless on the legacy partial-release arm and is refused."""
    engine, repo = _make_repo()
    _seed_two_coalesce_groups(engine, repo)

    with pytest.raises(AuditIntegrityError, match="meaningless on the legacy partial-release arm"):
        repo.complete_barrier(
            barrier_key=COALESCE_KEY,
            consumed_token_ids=["t1a", "t1b"],
            emitted_pending_sink=[],
            emitted_ready=[],
            scope_row_id="r1",
            require_exhaustive_release=False,
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1a", "t1b", "t2a", "t2b"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_combined_lanes_one_call() -> None:
    """Consumed + passthrough + fresh pending-sink + ready emissions in ONE atomic call.

    Pins the arm ordering (terminalizations, then passthrough transitions, then
    fresh inserts, then ready inserts) via the scheduler_events insertion order
    and the shared emission context on BOTH emission lanes.
    """
    engine, repo = _make_repo()
    payload = _seed_three_blocked(engine, repo, extra_tokens=[("r-agg", "t-agg-out", 3), ("r-next", "t-next", 4)])
    events_before = len(_events(engine))

    n = repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=["t1", "t2"],
        emitted_pending_sink=[
            # Passthrough: t3 holds a BLOCKED row under the barrier.
            BarrierEmission(token_id="t3", row_payload_json=payload, sink_name="out", outcome="success", path="default_flow"),
            # Fresh terminal-lane insert: t-agg-out has no BLOCKED row.
            BarrierEmission(
                token_id="t-agg-out",
                row_id="r-agg",
                row_payload_json=payload,
                sink_name="out",
                outcome="success",
                path=TerminalPath.DEFAULT_FLOW.value,
                step_index=4,
                ingest_sequence=3,
            ),
        ],
        emitted_ready=[
            BarrierEmission(
                token_id="t-next",
                row_id="r-next",
                row_payload_json=payload,
                node_id="normalize",
                step_index=4,
                ingest_sequence=4,
            )
        ],
        coordination_token=COORD_TOKEN,
    )

    assert n == 2
    assert _statuses(engine, ["t1", "t2"]) == {TokenWorkStatus.TERMINAL.value}
    assert _statuses(engine, ["t3", "t-agg-out"]) == {TokenWorkStatus.PENDING_SINK.value}
    assert _row_for_token(engine, "t-agg-out")["node_id"] is None
    assert _row_for_token(engine, "t-next")["status"] == TokenWorkStatus.READY.value

    new_events = _events(engine)[events_before:]
    assert [(event["event_type"], event["token_id"]) for event in new_events] == [
        (SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL.value, "t1"),
        (SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL.value, "t2"),
        (SchedulerEventType.MARK_PENDING_SINK.value, "t3"),
        (SchedulerEventType.MARK_PENDING_SINK.value, "t-agg-out"),
        (SchedulerEventType.ENQUEUE.value, "t-next"),
    ]
    # Consumed events keep the legacy context shape; ALL emission events on
    # BOTH lanes share the atomic-completion context.
    for event in new_events[:2]:
        assert json.loads(event["context_json"]) == {"barrier_key": BARRIER_KEY}
    for event in new_events[2:]:
        assert json.loads(event["context_json"]) == {"barrier_key": BARRIER_KEY, "consumed_count": 2}


def test_complete_barrier_scoped_coalesce_fire_emits_merged_ready_child() -> None:
    """The Task 3.4 coalesce shape end-to-end: scoped consume + merged READY child.

    The merged child's row_id is the inherited parent row_id (= scope_row_id);
    the other row's held branches are untouched.
    """
    engine, repo = _make_repo()
    payload = _seed_two_coalesce_groups(engine, repo, extra_tokens=[("r1", "t1-merged")])

    n = repo.complete_barrier(
        barrier_key=COALESCE_KEY,
        consumed_token_ids=["t1a", "t1b"],
        emitted_pending_sink=[],
        emitted_ready=[
            BarrierEmission(
                token_id="t1-merged",
                row_id="r1",  # fork children inherit the parent row_id
                row_payload_json=payload,
                node_id="normalize",
                step_index=2,
                ingest_sequence=0,
            )
        ],
        scope_row_id="r1",
        coordination_token=COORD_TOKEN,
    )

    assert n == 2
    assert _statuses(engine, ["t1a", "t1b"]) == {TokenWorkStatus.TERMINAL.value}
    assert _statuses(engine, ["t2a", "t2b"]) == {TokenWorkStatus.BLOCKED.value}
    merged = _row_for_token(engine, "t1-merged")
    assert merged["status"] == TokenWorkStatus.READY.value
    assert merged["row_id"] == "r1"
    enqueue_events = [
        event for event in _events(engine) if event["event_type"] == SchedulerEventType.ENQUEUE.value and event["token_id"] == "t1-merged"
    ]
    assert len(enqueue_events) == 1
    assert json.loads(enqueue_events[0]["context_json"]) == {"barrier_key": COALESCE_KEY, "consumed_count": 2}
    # The merged continuation is claimable like any other.
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="w-merged"), lease_owner="w-merged", lease_seconds=30
    )
    assert claimed is not None
    assert claimed.token_id == "t1-merged"


def test_complete_barrier_scoped_fire_rejects_emission_outside_scope_group() -> None:
    """A scoped completion must not emit into another row's pending group."""
    engine, repo = _make_repo()
    payload = _seed_two_coalesce_groups(engine, repo, extra_tokens=[("r1", "t1-merged")])

    with pytest.raises(AuditIntegrityError, match="outside the scoped pending group"):
        repo.complete_barrier(
            barrier_key=COALESCE_KEY,
            consumed_token_ids=["t1a", "t1b"],
            emitted_pending_sink=[],
            emitted_ready=[
                BarrierEmission(
                    token_id="t1-merged",
                    row_id="r2",  # confused caller: emitting into the OTHER row's group
                    row_payload_json=payload,
                    node_id="normalize",
                    step_index=2,
                    ingest_sequence=1,
                )
            ],
            scope_row_id="r1",
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1a", "t1b", "t2a", "t2b"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_snapshot_requires_exhaustive_release() -> None:
    """intake_snapshot_token_ids narrows the strict exhaustiveness universe; the legacy arm refuses it."""
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    with pytest.raises(AuditIntegrityError, match="meaningless on the legacy partial-release arm"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2"],
            emitted_pending_sink=[],
            emitted_ready=[],
            intake_snapshot_token_ids=frozenset({"t1", "t2"}),
            require_exhaustive_release=False,
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_cross_group_snapshot_token_is_tier1() -> None:
    """§E.3 scope validation: a snapshot token durably BLOCKED in ANOTHER row
    group under the shared coalesce barrier_key names the flush caller's bug
    precisely — never a silent intersection."""
    engine, repo = _make_repo()
    _seed_two_coalesce_groups(engine, repo)

    with pytest.raises(AuditIntegrityError, match=r"DIFFERENT row group.*t2a.*firing-group snapshot across row groups"):
        repo.complete_barrier(
            barrier_key=COALESCE_KEY,
            consumed_token_ids=["t1a", "t1b"],
            emitted_pending_sink=[],
            emitted_ready=[],
            scope_row_id="r1",
            intake_snapshot_token_ids=frozenset({"t1a", "t1b", "t2a"}),
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1a", "t1b", "t2a", "t2b"]) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_snapshot_isolates_sibling_coalesce_group() -> None:
    """§H pin (design :477): flushing group A with A's snapshot leaves group
    B's held branches untouched and fires no Tier-1 — the snapshot is the
    firing group, never whole executor memory. Sibling of
    test_complete_barrier_scope_row_id_isolates_coalesce_group."""
    engine, repo = _make_repo()
    _seed_two_coalesce_groups(engine, repo)

    n = repo.complete_barrier(
        barrier_key=COALESCE_KEY,
        consumed_token_ids=["t1a", "t1b"],
        emitted_pending_sink=[],
        emitted_ready=[],
        scope_row_id="r1",
        intake_snapshot_token_ids=frozenset({"t1a", "t1b"}),
        coordination_token=COORD_TOKEN,
    )

    assert n == 2
    assert _statuses(engine, ["t1a", "t1b"]) == {TokenWorkStatus.TERMINAL.value}
    assert _statuses(engine, ["t2a", "t2b"]) == {TokenWorkStatus.BLOCKED.value}

    # Group B then flushes with ITS snapshot, proving full two-group algebra.
    n2 = repo.complete_barrier(
        barrier_key=COALESCE_KEY,
        consumed_token_ids=["t2a", "t2b"],
        emitted_pending_sink=[],
        emitted_ready=[],
        scope_row_id="r2",
        intake_snapshot_token_ids=frozenset({"t2a", "t2b"}),
        coordination_token=COORD_TOKEN,
    )
    assert n2 == 2
    assert _statuses(engine, ["t2a", "t2b"]) == {TokenWorkStatus.TERMINAL.value}


def test_mark_blocked_barrier_terminal_release_context_merged_into_event() -> None:
    """§E.3a additive re-pin: release_context keys merge into each per-row
    MARK_BLOCKED_BARRIER_TERMINAL event context; without it the legacy
    {"barrier_key"}-only shape is pinned (see
    test_wrappers_delegate_preserving_legacy_partial_release)."""
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)

    released = repo.mark_blocked_barrier_terminal(
        barrier_key=BARRIER_KEY,
        token_ids=("t3",),
        coordination_token=COORD_TOKEN,
        release_context={
            "late_arrival": True,
            "reason": "late_arrival_after_merge",
            "released_by": "intake",
            "scope_row_id": "r3",
        },
    )

    assert released == 1
    assert _row_for_token(engine, "t3")["status"] == TokenWorkStatus.TERMINAL.value
    # Partial release: the unnamed rows stay BLOCKED.
    assert _statuses(engine, ["t1", "t2"]) == {TokenWorkStatus.BLOCKED.value}
    terminal_events = [
        e for e in _events(engine) if e["event_type"] == SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL.value and e["token_id"] == "t3"
    ]
    assert len(terminal_events) == 1
    assert json.loads(terminal_events[0]["context_json"]) == {
        "barrier_key": BARRIER_KEY,
        "late_arrival": True,
        "reason": "late_arrival_after_merge",
        "released_by": "intake",
        "scope_row_id": "r3",
    }


def test_complete_barrier_rejects_duplicate_ready_emissions() -> None:
    engine, repo = _make_repo()
    payload = _seed_three_blocked(engine, repo, extra_tokens=[("r-next", "t-next", 3)])

    with pytest.raises(AuditIntegrityError, match="duplicate ready emissions"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2", "t3"],
            emitted_pending_sink=[],
            emitted_ready=[
                BarrierEmission(
                    token_id="t-next",
                    row_id="r-next",
                    row_payload_json=payload,
                    node_id="normalize",
                    step_index=4,
                    ingest_sequence=3,
                ),
                BarrierEmission(
                    token_id="t-next",
                    row_id="r-next",
                    row_payload_json=payload,
                    node_id="normalize",
                    step_index=5,
                    ingest_sequence=3,
                ),
            ],
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1", "t2", "t3"]) == {TokenWorkStatus.BLOCKED.value}


# --- Bound-parameter budget (X1 fix round 2) ---------------------------------
# One barrier releases a whole batch, so no statement in complete_barrier may
# bind a list that grows with the batch: the per-token UPDATEs run as one
# executemany and the per-token IN reads run in budget-sized chunks. These tests
# run complete_barrier on a SQLite connection whose SQLITE_LIMIT_VARIABLE_NUMBER
# is lowered, so a statement whose binds grow with the batch is refused by the
# database itself. The engine's own multi-row INSERTs (scheduler events,
# outcomes) already page themselves; their page size is set small here so that
# only complete_barrier's statements are under test.


def _make_bounded_repo(*, variable_limit: int):
    """A scheduler repository whose SQLite connection refuses statements over ``variable_limit`` binds."""
    from sqlalchemy import event

    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    raw_engine = create_engine("sqlite:///:memory:", echo=False, insertmanyvalues_page_size=3)

    @event.listens_for(raw_engine, "connect")
    def _lower_variable_limit(dbapi_connection: sqlite3.Connection, _record: object) -> None:
        dbapi_connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, variable_limit)

    LandscapeDB._configure_sqlite(raw_engine)
    LandscapeDB._verify_sqlite_pragmas(raw_engine, "sqlite:///:memory:")
    metadata.create_all(raw_engine)
    engine = Tier1Engine(raw_engine)
    raw = raw_engine.raw_connection()
    try:
        assert raw.driver_connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) == variable_limit
    finally:
        raw.close()
    return engine, TokenSchedulerRepository(engine)


def _seed_blocked(engine: Tier1Engine, repo, *, count: int) -> tuple[list[str], str]:
    token_ids = [f"t{index:04d}" for index in range(count)]
    payload = _seed_run(
        engine,
        run_id=RUN_ID,
        tokens=[(f"r{index:04d}", token_id, index) for index, token_id in enumerate(token_ids)],
        now=NOW,
    )
    for index, token_id in enumerate(token_ids):
        _enqueue_and_block(repo, token_id=token_id, row_id=f"r{index:04d}", ingest_sequence=index, payload=payload)
    return token_ids, payload


def _handoff(token_id: str, index: int, payload: str) -> BarrierEmission:
    """Alternate the success arm and the on_error arm, whose handoff binds every pending_* column."""
    if index % 2:
        return BarrierEmission(
            token_id=token_id,
            row_payload_json=payload,
            sink_name=f"failed-{index}",
            outcome=TerminalOutcome.FAILURE.value,
            path=TerminalPath.ON_ERROR_ROUTED.value,
            error_hash=compute_error_hash(f"error {index}"),
            error_message=f"error {index}",
            pending_decision=PendingDecisionRef(PendingDecisionKind.TRANSFORM_ERROR, f"error-{index}", f"state-{index}"),
        )
    return BarrierEmission(
        token_id=token_id,
        row_payload_json=payload,
        sink_name=f"out-{index}",
        outcome=TerminalOutcome.SUCCESS.value,
        path=TerminalPath.DEFAULT_FLOW.value,
    )


def test_complete_barrier_passthrough_handoff_fits_the_historical_sqlite_variable_limit() -> None:
    """100 passthrough tokens: the pre-fix single CASE UPDATE bound ~1,500 parameters; the hand-off stays under 999."""
    engine, repo = _make_bounded_repo(variable_limit=999)
    token_ids, payload = _seed_blocked(engine, repo, count=100)
    before = {token_id: _row_for_token(engine, token_id)["work_item_id"] for token_id in token_ids}
    emissions = [_handoff(token_id, index, payload) for index, token_id in enumerate(token_ids)]

    n = repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=[],
        emitted_pending_sink=emissions,
        emitted_ready=[],
        coordination_token=COORD_TOKEN,
    )

    assert n == 0
    for emission in emissions:
        row = _row_for_token(engine, emission.token_id)
        # Every token keeps its own work item and receives exactly its own
        # hand-off bundle.
        assert row["work_item_id"] == before[emission.token_id]
        assert row["status"] == TokenWorkStatus.PENDING_SINK.value
        assert (
            row["row_payload_json"],
            row["pending_sink_name"],
            row["pending_outcome"],
            row["pending_path"],
            row["pending_error_hash"],
            row["pending_error_message"],
            row["pending_decision_kind"],
            row["pending_decision_ref"],
            row["pending_decision_state_id"],
        ) == (
            emission.row_payload_json,
            emission.sink_name,
            emission.outcome,
            emission.path,
            emission.error_hash,
            emission.error_message,
            emission.pending_decision.kind.value if emission.pending_decision else None,
            emission.pending_decision.reference_id if emission.pending_decision else None,
            emission.pending_decision.state_id if emission.pending_decision else None,
        )
    handoff_events = [e for e in _events(engine) if e["event_type"] == SchedulerEventType.MARK_PENDING_SINK.value]
    assert [e["token_id"] for e in handoff_events] == token_ids


def test_complete_barrier_consumed_batch_with_outcomes_is_chunked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lock read and the duplicate-outcome read run in budget-sized chunks; the terminalize UPDATE is one executemany."""
    from elspeth.core.landscape import bind_budget

    # Budget 60 under a 99-bind connection: 120 consumed tokens bind 120 (lock
    # read) and 120 (duplicate check) parameters unchunked, and the pre-fix
    # terminalize UPDATE bound 240.
    monkeypatch.setattr(bind_budget, "BIND_BUDGET_PER_STATEMENT", 60)
    engine, repo = _make_bounded_repo(variable_limit=99)
    token_ids, _payload = _seed_blocked(engine, repo, count=120)

    n = repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=token_ids,
        emitted_pending_sink=[],
        emitted_ready=[],
        intake_snapshot_token_ids=frozenset(token_ids),
        coordination_token=COORD_TOKEN,
        terminal_outcomes=tuple(
            BarrierTerminalOutcomeSpec(token_id=token_id, outcome=TerminalOutcome.SUCCESS, path=TerminalPath.FILTER_DROPPED)
            for token_id in token_ids
        ),
    )

    assert n == len(token_ids)
    with engine.connect() as conn:
        # Whole-run reads: an IN over 120 ids would itself exceed this connection's limit.
        statuses = conn.execute(select(token_work_items_table.c.token_id, token_work_items_table.c.status)).all()
        recorded = sorted(conn.execute(select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.completed == 1)).scalars())
    assert sorted(statuses) == [(token_id, TokenWorkStatus.TERMINAL.value) for token_id in token_ids]
    assert recorded == token_ids
    terminal_events = [e for e in _events(engine) if e["event_type"] == SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL.value]
    assert sorted(e["token_id"] for e in terminal_events) == token_ids


def test_complete_barrier_shipped_budget_fits_the_historical_sqlite_variable_limit() -> None:
    """With the shipped budget, 1,000 consumed tokens with outcomes release under a 999-bind connection.

    The lock read and the duplicate-outcome read each bind 1,000 token ids
    unchunked; the shipped budget splits them so each statement, fixed
    predicates included, stays under SQLite's historical default ceiling.
    """
    engine, repo = _make_bounded_repo(variable_limit=999)
    token_ids, _payload = _seed_blocked(engine, repo, count=1000)

    n = repo.complete_barrier(
        barrier_key=BARRIER_KEY,
        consumed_token_ids=token_ids,
        emitted_pending_sink=[],
        emitted_ready=[],
        intake_snapshot_token_ids=frozenset(token_ids),
        coordination_token=COORD_TOKEN,
        terminal_outcomes=tuple(
            BarrierTerminalOutcomeSpec(token_id=token_id, outcome=TerminalOutcome.SUCCESS, path=TerminalPath.FILTER_DROPPED)
            for token_id in token_ids
        ),
    )

    assert n == len(token_ids)
    with engine.connect() as conn:
        recorded = sorted(conn.execute(select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.completed == 1)).scalars())
    assert recorded == token_ids


def test_complete_barrier_refuses_a_consumed_token_with_two_blocked_rows() -> None:
    """One consumed token holding two BLOCKED rows at the barrier is refused, with nothing written.

    The terminalize UPDATE runs one statement per candidate row (X1 fix round 2),
    so both rows would change; the count is checked against the consumed tokens
    before any event is recorded, and the completion rolls back.
    """
    engine, repo = _make_repo()
    _seed_three_blocked(engine, repo)
    original = dict(_row_for_token(engine, "t1"))
    duplicate = {**original, "work_item_id": "f" * 64, "attempt": original["attempt"] + 1}
    del duplicate["creation_seq"]
    with engine.begin() as conn:
        conn.execute(insert(token_work_items_table).values(**duplicate))
    events_before = len(_events(engine))

    with pytest.raises(AuditIntegrityError, match="terminalization mismatch"):
        repo.complete_barrier(
            barrier_key=BARRIER_KEY,
            consumed_token_ids=["t1", "t2", "t3"],
            emitted_pending_sink=[],
            emitted_ready=[],
            coordination_token=COORD_TOKEN,
        )

    with engine.connect() as conn:
        statuses = conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == RUN_ID)).scalars().all()
    assert set(statuses) == {TokenWorkStatus.BLOCKED.value}
    assert len(statuses) == 4
    assert len(_events(engine)) == events_before


def test_complete_barrier_passthrough_handoff_failure_is_value_free() -> None:
    """A refused handoff statement raises LandscapeRecordError without the bound row payloads."""
    from sqlalchemy import event

    engine, repo = _make_bounded_repo(variable_limit=99)
    token_ids, payload = _seed_blocked(engine, repo, count=4)

    # The leader fence also needs more than six binds. Lower SQLite's
    # limit only for the handoff so that the intended write is refused.
    def limit_handoff(
        conn: Connection, cursor: sqlite3.Cursor, statement: str, parameters: object, context: object, executemany: bool
    ) -> None:
        if executemany and statement.startswith("UPDATE token_work_items "):
            cursor.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 6)

    event.listen(engine, "before_cursor_execute", limit_handoff)
    try:
        with pytest.raises(LandscapeRecordError, match="pending-sink handoff") as caught:
            repo.complete_barrier(
                barrier_key=BARRIER_KEY,
                consumed_token_ids=[],
                emitted_pending_sink=[_handoff(token_id, index, payload) for index, token_id in enumerate(token_ids)],
                emitted_ready=[],
                coordination_token=COORD_TOKEN,
            )
    finally:
        event.remove(engine, "before_cursor_execute", limit_handoff)
        raw = engine.raw_connection()
        try:
            raw.driver_connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 99)
        finally:
            raw.close()

    assert isinstance(caught.value.__cause__, SQLAlchemyError)
    assert "too many SQL variables" in str(caught.value.__cause__)
    assert payload not in str(caught.value)
    assert "error 1" not in str(caught.value)
    assert _statuses(engine, token_ids) == {TokenWorkStatus.BLOCKED.value}


def test_complete_barrier_cross_group_snapshot_read_is_chunked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The §E.3 cross-group read over a large unknown snapshot still names the mis-included token."""
    from elspeth.core.landscape import bind_budget

    monkeypatch.setattr(bind_budget, "BIND_BUDGET_PER_STATEMENT", 60)
    engine, repo = _make_bounded_repo(variable_limit=99)
    _seed_two_coalesce_groups(engine, repo)
    # 120 snapshot ids the journal does not hold, plus t2a from the sibling group:
    # 121 binds unchunked.
    unknown = frozenset(f"t-unknown-{index:03d}" for index in range(120))

    with pytest.raises(AuditIntegrityError, match=r"DIFFERENT row group.*t2a"):
        repo.complete_barrier(
            barrier_key=COALESCE_KEY,
            consumed_token_ids=["t1a", "t1b"],
            emitted_pending_sink=[],
            emitted_ready=[],
            scope_row_id="r1",
            intake_snapshot_token_ids=frozenset({"t1a", "t1b", "t2a"}) | unknown,
            coordination_token=COORD_TOKEN,
        )

    assert _statuses(engine, ["t1a", "t1b", "t2a", "t2b"]) == {TokenWorkStatus.BLOCKED.value}
