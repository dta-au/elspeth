"""Fail-closed admission tests for durable PENDING_SINK work."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, event, insert, select, update

from elspeth.contracts import NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    nodes_table,
    rows_table,
    run_coordination_table,
    run_workers_table,
    runs_table,
    scheduler_events_table,
    token_work_items_table,
    tokens_table,
)
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import assert_stamped_between, landscape_database_now, recorded_read_ordinal

RUN_ID = "run-pending-sink-admission"
NOW = datetime(2026, 7, 16, 9, 0, tzinfo=UTC)

# Explicit accessors for every column a legal PENDING_SINK bundle may carry. The
# parametrized bundles below are keyed by column name, so the readback resolves through this table rather than a
# reflective attribute lookup on the owned TokenWorkItem: an unlisted key raises
# KeyError here instead of silently reading nothing.
_BUNDLE_FIELD_READERS: dict[str, Callable[[TokenWorkItem], object]] = {
    "pending_outcome": lambda item: item.pending_outcome,
    "pending_path": lambda item: item.pending_path,
    "pending_error_hash": lambda item: item.pending_error_hash,
    "pending_error_message": lambda item: item.pending_error_message,
    "join_group_id": lambda item: item.join_group_id,
}


@pytest.fixture
def bundle_values() -> dict[str, object]:
    return {"pending_path": TerminalPath.DEFAULT_FLOW.value}


@pytest.fixture
def pending_sink(bundle_values: dict[str, object]) -> Iterator[tuple[Tier1Engine, TokenSchedulerRepository, str, str]]:
    db = LandscapeDB.in_memory()
    repo = TokenSchedulerRepository(db.engine)
    path = TerminalPath(bundle_values["pending_path"])
    join_group_id = "join-1" if path is TerminalPath.COALESCED else None
    payload = _seed_prerequisites(db.engine, join_group_id=join_group_id)
    work_item_id = _seed_pending_sink(repo, payload=payload, path=path, join_group_id=join_group_id)
    try:
        yield db.engine, repo, work_item_id, payload
    finally:
        db.close()


@pytest.mark.parametrize(
    "corrupt_values",
    [
        pytest.param({"row_payload_json": ""}, id="empty-row-payload"),
        pytest.param({"pending_sink_name": None}, id="missing-sink-name"),
        pytest.param({"pending_sink_name": ""}, id="empty-sink-name"),
        pytest.param({"pending_outcome": None}, id="missing-outcome"),
        pytest.param({"pending_outcome": "unknown"}, id="unknown-outcome"),
        pytest.param({"pending_path": None}, id="missing-path"),
        pytest.param({"pending_path": "unknown"}, id="unknown-path"),
        pytest.param(
            {
                "pending_outcome": TerminalOutcome.FAILURE.value,
                "pending_path": TerminalPath.DEFAULT_FLOW.value,
            },
            id="inconsistent-outcome-path",
        ),
        pytest.param(
            {
                "pending_outcome": TerminalOutcome.FAILURE.value,
                "pending_path": TerminalPath.ON_ERROR_ROUTED.value,
                "pending_error_hash": None,
                "pending_error_message": "boom",
                "pending_decision_kind": "batch",
                "pending_decision_ref": "batch-1",
            },
            id="on-error-missing-error-hash",
        ),
        pytest.param(
            {
                "pending_outcome": TerminalOutcome.FAILURE.value,
                "pending_path": TerminalPath.ON_ERROR_ROUTED.value,
                "pending_error_hash": "a" * 16,
                "pending_error_message": None,
                "pending_decision_kind": "batch",
                "pending_decision_ref": "batch-1",
            },
            id="on-error-missing-error-message",
        ),
        pytest.param(
            {
                "pending_error_hash": "a" * 16,
                "pending_error_message": "stale error",
            },
            id="success-with-error-evidence",
        ),
        pytest.param(
            {
                "pending_path": TerminalPath.COALESCED.value,
                "join_group_id": None,
            },
            id="coalesced-missing-join-identity",
        ),
    ],
)
def test_claim_pending_sink_rejects_incomplete_bundle_without_mutation(
    pending_sink: tuple[Tier1Engine, TokenSchedulerRepository, str, str],
    corrupt_values: dict[str, object],
) -> None:
    engine, repo, work_item_id, _payload = pending_sink
    with engine.begin() as conn:
        conn.execute(update(token_work_items_table).where(token_work_items_table.c.work_item_id == work_item_id).values(**corrupt_values))
    before = _durable_image(engine, work_item_id)

    with pytest.raises(AuditIntegrityError, match="complete durable sink bundle"):
        repo.claim_pending_sink(
            coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="redrive-worker", leader_epoch=1),
            lease_owner="redrive-worker",
            lease_seconds=30,
        )

    assert _durable_image(engine, work_item_id) == before


@pytest.mark.parametrize(
    "bundle_values",
    [
        pytest.param(
            {
                "pending_outcome": TerminalOutcome.SUCCESS.value,
                "pending_path": TerminalPath.DEFAULT_FLOW.value,
                "pending_error_hash": None,
                "pending_error_message": None,
            },
            id="default-flow",
        ),
        pytest.param(
            {
                "pending_outcome": TerminalOutcome.SUCCESS.value,
                "pending_path": TerminalPath.GATE_ROUTED.value,
                "pending_error_hash": None,
                "pending_error_message": None,
            },
            id="gate-routed",
        ),
        pytest.param(
            {
                "pending_outcome": TerminalOutcome.SUCCESS.value,
                "pending_path": TerminalPath.COALESCED.value,
                "pending_error_hash": None,
                "pending_error_message": None,
                "join_group_id": "join-1",
            },
            id="coalesced",
        ),
    ],
)
def test_claim_pending_sink_accepts_complete_legal_bundle(
    pending_sink: tuple[Tier1Engine, TokenSchedulerRepository, str, str],
    bundle_values: dict[str, object],
) -> None:
    engine, repo, work_item_id, payload = pending_sink

    before = landscape_database_now(engine)
    claimed = repo.claim_pending_sink(
        coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="redrive-worker", leader_epoch=1),
        lease_owner="redrive-worker",
        lease_seconds=30,
    )
    after = landscape_database_now(engine)

    assert claimed is not None
    assert claimed.status is TokenWorkStatus.LEASED
    assert claimed.lease_owner == "redrive-worker"
    assert_stamped_between(claimed.lease_expires_at, start=before, end=after, offset=timedelta(seconds=30))
    assert claimed.work_item_id == work_item_id
    assert claimed.attempt == 1
    assert claimed.row_payload_json == payload
    assert claimed.pending_sink_name == "sink-a"
    for field_name, expected in bundle_values.items():
        assert _BUNDLE_FIELD_READERS[field_name](claimed) == expected, field_name


@pytest.mark.parametrize("corruption", ["missing", "duplicate", "context", "identity"])
def test_claim_requires_one_intact_original_park(
    pending_sink: tuple[Tier1Engine, TokenSchedulerRepository, str, str], corruption: str
) -> None:
    engine, repo, work_item_id, _ = pending_sink
    events = scheduler_events_table
    original = (events.c.work_item_id == work_item_id) & (events.c.event_type == SchedulerEventType.MARK_PENDING_SINK.value)
    with engine.begin() as conn:
        row = dict(conn.execute(select(events).where(original)).mappings().one())
        if corruption == "missing":
            conn.execute(delete(events).where(original))
        elif corruption == "duplicate":
            del row["seq"]
            conn.execute(insert(events).values(**row))
        elif corruption == "context":
            conn.execute(update(events).where(original).values(context_json='{"pending_decision_sha256":"changed"}'))
        else:
            conn.execute(update(events).where(original).values(event_id="b" * 64))
    before = _durable_image(engine, work_item_id)
    with pytest.raises(AuditIntegrityError):
        repo.claim_pending_sink(
            coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="redrive-worker", leader_epoch=1),
            lease_owner="redrive-worker",
            lease_seconds=30,
        )
    assert _durable_image(engine, work_item_id) == before


@pytest.mark.parametrize("damage", ["incomplete", "failure-substitution"])
def test_claim_pending_sink_update_rechecks_bundle_atomically(
    pending_sink: tuple[Tier1Engine, TokenSchedulerRepository, str, str],
    damage: str,
) -> None:
    engine, repo, work_item_id, _payload = pending_sink
    before = _durable_image(engine, work_item_id)
    injected: list[bool] = []

    @event.listens_for(engine, "before_cursor_execute")
    def invalidate_bundle_between_select_and_update(conn, cursor, statement, parameters, context, executemany) -> None:
        if injected or not statement.lstrip().upper().startswith("UPDATE TOKEN_WORK_ITEMS"):
            return
        injected.append(True)
        if damage == "failure-substitution":
            cursor.execute(
                "UPDATE token_work_items SET pending_outcome='failure', pending_path='on_error_routed', "
                "pending_error_hash='aaaaaaaaaaaaaaaa', pending_error_message='boom', "
                "pending_decision_kind='batch', pending_decision_ref='batch-1' WHERE work_item_id = ?",
                (work_item_id,),
            )
            return
        cursor.execute(
            "UPDATE token_work_items SET pending_sink_name = NULL WHERE work_item_id = ?",
            (work_item_id,),
        )

    try:
        expected = "complete durable sink bundle" if damage == "incomplete" else "pending sink decision"
        with pytest.raises(AuditIntegrityError, match=expected):
            repo.claim_pending_sink(
                coordination_token=CoordinationToken(run_id=RUN_ID, worker_id="redrive-worker", leader_epoch=1),
                lease_owner="redrive-worker",
                lease_seconds=30,
            )
    finally:
        event.remove(engine, "before_cursor_execute", invalidate_bundle_between_select_and_update)

    assert injected == [True]
    # The competing mutation and the refused claim share the write transaction;
    # the invariant error must roll both back, including event evidence.
    assert _durable_image(engine, work_item_id) == before


def _seed_prerequisites(engine: Tier1Engine, *, join_group_id: str | None) -> str:
    payload = TokenSchedulerRepository.serialize_row_payload(
        PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )
    with engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id=RUN_ID,
                started_at=NOW,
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
        for node_id, node_type, plugin_name in (
            ("source-0", NodeType.SOURCE, "csv"),
            ("normalize", NodeType.TRANSFORM, "identity"),
        ):
            conn.execute(
                insert(nodes_table).values(
                    run_id=RUN_ID,
                    node_id=node_id,
                    plugin_name=plugin_name,
                    node_type=node_type.value,
                    plugin_version="1.0",
                    determinism="deterministic",
                    config_hash=fake_sha256("config"),
                    config_json="{}",
                    registered_at=NOW,
                )
            )
        conn.execute(
            insert(rows_table).values(
                row_id="row-1",
                run_id=RUN_ID,
                source_node_id="source-0",
                row_index=0,
                source_row_index=0,
                ingest_sequence=0,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256("row-hash"),
                created_at=NOW,
            )
        )
        conn.execute(
            insert(tokens_table).values(token_id="token-1", row_id="row-1", run_id=RUN_ID, created_at=NOW, join_group_id=join_group_id)
        )
        database_now = datetime.now(UTC)
        for worker_id, role in (("producer-worker", "follower"), ("redrive-worker", "leader")):
            conn.execute(
                insert(run_workers_table).values(
                    run_id=RUN_ID,
                    worker_id=worker_id,
                    role=role,
                    entry_point="run" if role == "leader" else "join",
                    status="active",
                    registered_at=database_now,
                    heartbeat_expires_at=database_now + timedelta(hours=1),
                )
            )
        conn.execute(
            insert(run_coordination_table).values(
                run_id=RUN_ID,
                leader_worker_id="redrive-worker",
                leader_epoch=1,
                leader_heartbeat_expires_at=database_now + timedelta(hours=1),
                updated_at=database_now,
            )
        )
    return payload


def _seed_pending_sink(repo: TokenSchedulerRepository, *, payload: str, path: TerminalPath, join_group_id: str | None) -> str:
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer-worker"),
        token_id="token-1",
        row_id="row-1",
        join_group_id=join_group_id,
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer-worker"), lease_owner="producer-worker", lease_seconds=30
    )
    assert claimed is not None
    repo.mark_pending_sink(
        member_token=WorkerMembershipToken(run_id=RUN_ID, worker_id="producer-worker"),
        work_item_id=item.work_item_id,
        row_payload_json=payload,
        sink_name="sink-a",
        outcome=TerminalOutcome.SUCCESS.value,
        path=path.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner="producer-worker",
    )
    return item.work_item_id


def _durable_image(engine: Tier1Engine, work_item_id: str) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    with engine.connect() as conn:
        row = dict(
            conn.execute(select(token_work_items_table).where(token_work_items_table.c.work_item_id == work_item_id)).mappings().one()
        )
        events = tuple(
            dict(event_row)
            for event_row in conn.execute(
                select(scheduler_events_table).where(scheduler_events_table.c.run_id == RUN_ID).order_by(scheduler_events_table.c.seq)
            ).mappings()
        )
    return row, events


@pytest.mark.parametrize("second_token", ("token-2", "missing-token"))
def test_terminal_batch_is_all_or_nothing(pending_sink: tuple[Tier1Engine, TokenSchedulerRepository, str, str], second_token: str) -> None:
    """The batch terminalizer never commits a prefix when one member is absent."""
    engine, repo, first_id, payload = pending_sink
    with engine.begin() as conn:
        conn.execute(insert(tokens_table).values(token_id="token-2", row_id="row-1", run_id=RUN_ID, created_at=NOW))
    member = WorkerMembershipToken(run_id=RUN_ID, worker_id="producer-worker")
    second = repo.enqueue_ready_claimed(
        member_token=member,
        token_id="token-2",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
        lease_owner=member.worker_id,
        lease_seconds=30,
    )
    repo.mark_pending_sink(
        member_token=member,
        work_item_id=second.work_item_id,
        expected_lease_owner=member.worker_id,
        row_payload_json=payload,
        sink_name="sink-a",
        outcome=TerminalOutcome.SUCCESS.value,
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
    )
    before = (_durable_image(engine, first_id), _durable_image(engine, second.work_item_id))
    leader = CoordinationToken(run_id=RUN_ID, worker_id="redrive-worker", leader_epoch=1)
    if second_token == "missing-token":
        with pytest.raises(AuditIntegrityError, match="missing token_id"):
            repo.mark_pending_sink_terminal_many(
                coordination_token=leader,
                token_ids=("token-1", second_token),
                expected_lease_owner=member.worker_id,
            )
        assert (_durable_image(engine, first_id), _durable_image(engine, second.work_item_id)) == before
    else:
        assert (
            repo.mark_pending_sink_terminal_many(
                coordination_token=leader,
                token_ids=("token-1", second_token),
                expected_lease_owner=member.worker_id,
            )
            == 2
        )
        assert _durable_image(engine, first_id)[0]["status"] == TokenWorkStatus.TERMINAL.value
        assert _durable_image(engine, second.work_item_id)[0]["status"] == TokenWorkStatus.TERMINAL.value
        events = _durable_image(engine, first_id)[1]
        terminal_events = [event for event in events if event["event_type"] == "mark_pending_sink_terminal"]
        assert {event["token_id"] for event in terminal_events} == {"token-1", "token-2"}
        assert [event["work_item_id"] for event in terminal_events] == [first_id, second.work_item_id]
