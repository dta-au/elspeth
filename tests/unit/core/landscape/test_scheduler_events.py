"""Scheduler event audit trail regression coverage."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from sqlalchemy import RowMapping, event, insert, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

import elspeth.core.landscape.database as database_module
from elspeth.contracts import NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, WorkerMembershipToken
from elspeth.contracts.error_hash import compute_error_hash
from elspeth.contracts.errors import AuditIntegrityError, RunMembershipLostError, SchedulerLeaseLostError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.scheduler import GroupLossSpec, SchedulerEventType, TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.database import LandscapeDB, Tier1Engine
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.export_read_model import ConnectionBoundExportReadModel
from elspeth.core.landscape.schema import (
    group_losses_table,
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
from tests.fixtures.audit_hashing import fake_error_hash, fake_sha256
from tests.fixtures.landscape import (
    assert_stamped_between,
    expire_lease,
    landscape_database_now,
    leader_coordination_token,
    make_recorder_with_run,
    on_fresh_database_second,
    recorded_read_ordinal,
    register_test_node,
)

if TYPE_CHECKING:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

# Epoch-1 coordination seat token for the "run-1" test run.
# The ratcheted verbs (mark_pending_sink_terminal*, terminalize_pending_sinks*)
# require a non-None token; _insert_scheduler_prerequisites seeds the matching row.
_COORD_TOKEN = CoordinationToken(run_id="run-1", worker_id="worker-b", leader_epoch=1)

# Replay order of scheduler events: the epoch-38 AUTOINCREMENT ``seq`` the
# production readers order by. recorded_at is whole-second database time
# under ADR-047 and ties inside a second; it is evidence, not a key.
_RECORDING_ORDER = scheduler_events_table.c.seq

_TRANSFORM_DECISION = PendingDecisionRef(PendingDecisionKind.TRANSFORM_ERROR, "error-1", "state-1")

_DISPOSITION_CASES = (
    pytest.param("mark_blocked", TokenWorkStatus.BLOCKED, SchedulerEventType.MARK_BLOCKED, False, id="TS-07"),
    pytest.param("mark_terminal", TokenWorkStatus.TERMINAL, SchedulerEventType.MARK_TERMINAL, True, id="TS-08"),
    pytest.param("mark_failed", TokenWorkStatus.FAILED, SchedulerEventType.MARK_FAILED, True, id="TS-09"),
    pytest.param("mark_pending_sink", TokenWorkStatus.PENDING_SINK, SchedulerEventType.MARK_PENDING_SINK, True, id="TS-10"),
)


def test_scheduler_events_schema_is_required_run_scoped_contract() -> None:
    assert [column.name for column in scheduler_events_table.primary_key.columns] == ["seq"]
    assert scheduler_events_table.c.seq.autoincrement is True
    assert scheduler_events_table.kwargs["sqlite_autoincrement"] is True
    assert scheduler_events_table.c.event_id.primary_key is False
    assert scheduler_events_table.c.event_id.unique is None
    assert {
        "seq",
        "event_id",
        "run_id",
        "token_id",
        "work_item_id",
        "node_id",
        "event_type",
        "from_status",
        "to_status",
        "from_lease_owner",
        "to_lease_owner",
        "from_lease_expires_at",
        "to_lease_expires_at",
        "from_attempt",
        "to_attempt",
        "recorded_at",
        "caller_owner",
        "context_json",
    } <= set(scheduler_events_table.c.keys())

    required_columns = {column for table, column in database_module._REQUIRED_COLUMNS if table == "scheduler_events"}
    assert {
        "seq",
        "event_id",
        "run_id",
        "token_id",
        "work_item_id",
        "event_type",
        "to_status",
        "to_attempt",
        "recorded_at",
        "context_json",
        "from_lease_expires_at",
        "to_lease_expires_at",
    } <= required_columns
    required_constraints = {constraint for table, constraint in database_module._REQUIRED_CHECK_CONSTRAINTS if table == "scheduler_events"}
    assert {
        "ck_scheduler_events_event_type",
        "ck_scheduler_events_from_status",
        "ck_scheduler_events_to_status",
        "ck_scheduler_events_from_attempt_non_negative",
        "ck_scheduler_events_to_attempt_non_negative",
    } <= required_constraints
    assert ("scheduler_events", "run_id", "runs") in database_module._REQUIRED_FOREIGN_KEYS
    assert (
        "scheduler_events",
        ("token_id", "run_id"),
        "tokens",
        ("token_id", "run_id"),
    ) in database_module._REQUIRED_COMPOSITE_FOREIGN_KEYS
    assert ("scheduler_events", "ix_scheduler_events_run_token_seq") in database_module._REQUIRED_INDEXES
    assert ("scheduler_events", "ix_scheduler_events_work_item") in database_module._REQUIRED_INDEXES
    run_token_seq = next(index for index in scheduler_events_table.indexes if index.name == "ix_scheduler_events_run_token_seq")
    assert [column.name for column in run_token_seq.columns] == ["run_id", "token_id", "seq"]
    work_item = next(index for index in scheduler_events_table.indexes if index.name == "ix_scheduler_events_work_item")
    assert [column.name for column in work_item.columns] == ["run_id", "work_item_id", "seq"]
    assert all(fk.column.table.name != "token_work_items" for fk in scheduler_events_table.foreign_keys)


def assert_image_event(item: RowMapping, transition: RowMapping, roles: tuple[tuple[str, str], ...]) -> set[tuple[str, str]]:
    """Rebuild the image from persisted columns and independently expected roles."""
    from hashlib import sha256

    phase = "pending_sink" if item["pending_sink_name"] is not None else "blocked" if item["status"] == "blocked" else "ready"
    cursor = tuple(
        item[name]
        for name in (
            "ingest_sequence",
            "join_group_id",
            "lineage_path_json",
            "coalesce_node_id",
            "coalesce_name",
            "row_union_name",
            "collector_name",
        )
    )
    prefix = stable_hash(
        (
            f"token_work_items:{item['work_item_id']}:{phase}",
            item["run_id"],
            item["token_id"],
            item["row_id"],
            item["node_id"],
            item["step_index"],
            cursor,
            item["attempt"],
            item["on_success_sink"],
            item["pending_sink_name"],
            item["queue_key"] if phase == "blocked" else None,
            item["barrier_key"] if phase == "blocked" else None,
            sha256(item["row_payload_json"].encode()).hexdigest(),
        )
    )
    sites = {(prefix + stable_hash(role), digest) for role, digest in roles}
    fields = {key: value for key, value in transition.items() if key not in ("seq", "recorded_at", "event_id")}
    for key in ("from_lease_expires_at", "to_lease_expires_at"):
        if fields[key] is not None:
            fields[key] = fields[key].isoformat()
    assert (
        transition["run_id"],
        transition["token_id"],
        transition["work_item_id"],
        transition["node_id"],
        transition["to_attempt"],
    ) == tuple(item[key] for key in ("run_id", "token_id", "work_item_id", "node_id", "attempt"))
    assert transition["event_id"] == stable_hash((stable_hash(fields), stable_hash((prefix, sorted(sites))) if sites else prefix))
    return sites


def test_enqueue_ready_records_single_idempotent_scheduler_event() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)

    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    duplicate = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )

    events = _scheduler_events(engine)
    assert duplicate.work_item_id == item.work_item_id
    with engine.connect() as conn:
        assert assert_image_event(conn.execute(select(token_work_items_table)).mappings().one(), events[0], ()) == set()
    assert [(event.event_type, event.work_item_id) for event in events] == [(SchedulerEventType.ENQUEUE.value, item.work_item_id)]
    event = events[0]
    assert event.token_id == "token-1"
    assert event.node_id == "normalize"
    assert event.from_status is None
    assert event.to_status == TokenWorkStatus.READY.value
    assert event.from_attempt is None
    assert event.to_attempt == 1
    assert event.from_lease_owner is None
    assert event.to_lease_owner is None
    assert event.caller_owner is None
    assert json.loads(event.context_json) == {}


def test_enqueue_ready_mismatch_diagnostics_redact_row_payload_values() -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    secret = "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20
    alternate_payload = TokenSchedulerRepository.serialize_row_payload(
        PipelineRow({"id": 1, "api_key": secret}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )

    repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )

    with pytest.raises(LandscapeRecordError) as exc_info:
        repo.enqueue_ready(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
            token_id="token-1",
            row_id="row-1",
            node_id="normalize",
            step_index=1,
            ingest_sequence=0,
            row_payload_json=alternate_payload,
        )

    message = str(exc_info.value)
    assert "row_payload_json" in message
    assert "sha256=" in message
    assert "bytes=" in message
    assert secret not in message
    assert alternate_payload not in message


def test_enqueue_ready_claimed_records_enqueue_and_claim_events_in_one_operation() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)

    before_claim = landscape_database_now(engine)
    claimed = repo.enqueue_ready_claimed(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
        lease_owner="worker-a",
        lease_seconds=30,
    )
    after_claim = landscape_database_now(engine)

    assert claimed.status is TokenWorkStatus.LEASED
    assert claimed.lease_owner == "worker-a"
    assert_stamped_between(claimed.lease_expires_at, start=before_claim, end=after_claim, offset=timedelta(seconds=30))

    events = _scheduler_events(engine)
    assert [event.event_type for event in events] == [
        SchedulerEventType.ENQUEUE.value,
        SchedulerEventType.CLAIM_READY.value,
    ]
    enqueue_event, claim_event = events
    assert enqueue_event.work_item_id == claimed.work_item_id
    assert enqueue_event.from_status is None
    assert enqueue_event.to_status == TokenWorkStatus.READY.value
    assert enqueue_event.from_attempt is None
    assert enqueue_event.to_attempt == 1
    assert enqueue_event.caller_owner is None

    assert claim_event.work_item_id == claimed.work_item_id
    assert claim_event.from_status == TokenWorkStatus.READY.value
    assert claim_event.to_status == TokenWorkStatus.LEASED.value
    assert claim_event.from_lease_owner is None
    assert claim_event.to_lease_owner == "worker-a"
    assert claim_event.from_lease_expires_at is None
    assert claim_event.to_lease_expires_at == _stored_datetime(claimed.lease_expires_at)
    assert claim_event.from_attempt == 1
    assert claim_event.to_attempt == 1
    assert claim_event.caller_owner == "worker-a"


def test_claim_and_terminal_events_record_status_and_lease_ownership() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)

    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    before_claim = landscape_database_now(engine)
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30
    )
    after_claim = landscape_database_now(engine)
    assert claimed is not None
    assert_stamped_between(claimed.lease_expires_at, start=before_claim, end=after_claim, offset=timedelta(seconds=30))
    repo.mark_terminal(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        work_item_id=item.work_item_id,
        expected_lease_owner="worker-a",
    )

    events = _scheduler_events(engine)
    assert [event.event_type for event in events] == [
        SchedulerEventType.ENQUEUE.value,
        SchedulerEventType.CLAIM_READY.value,
        SchedulerEventType.MARK_TERMINAL.value,
    ]

    claim_event = events[1]
    assert claim_event.from_status == TokenWorkStatus.READY.value
    assert claim_event.to_status == TokenWorkStatus.LEASED.value
    assert claim_event.from_lease_owner is None
    assert claim_event.to_lease_owner == "worker-a"
    assert claim_event.from_lease_expires_at is None
    assert claim_event.to_lease_expires_at == _stored_datetime(claimed.lease_expires_at)
    assert claim_event.from_attempt == 1
    assert claim_event.to_attempt == 1
    assert claim_event.caller_owner == "worker-a"

    terminal_event = events[2]
    assert terminal_event.from_status == TokenWorkStatus.LEASED.value
    assert terminal_event.to_status == TokenWorkStatus.TERMINAL.value
    assert terminal_event.from_lease_owner == "worker-a"
    assert terminal_event.to_lease_owner is None
    assert terminal_event.from_lease_expires_at == _stored_datetime(claimed.lease_expires_at)
    assert terminal_event.to_lease_expires_at is None
    assert terminal_event.caller_owner == "worker-a"


def test_recover_expired_leases_records_attempt_bump_and_previous_work_item() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)

    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30
    )
    assert claimed is not None
    expired_at = expire_lease(engine, item.work_item_id)

    recovered = repo.recover_expired_leases(
        stall_budget_seconds=0,
        coordination_token=_COORD_TOKEN,
    )

    events = _scheduler_events(engine)
    recovery_event = events[-1]
    assert recovered == 1
    assert recovery_event.event_type == SchedulerEventType.RECOVER_EXPIRED_LEASE.value
    assert recovery_event.work_item_id != item.work_item_id
    assert recovery_event.token_id == "token-1"
    assert recovery_event.from_status == TokenWorkStatus.LEASED.value
    assert recovery_event.to_status == TokenWorkStatus.READY.value
    assert recovery_event.from_lease_owner == "worker-a"
    assert recovery_event.to_lease_owner is None
    assert recovery_event.from_lease_expires_at == _stored_datetime(expired_at)
    assert recovery_event.to_lease_expires_at is None
    assert recovery_event.from_attempt == claimed.attempt
    assert recovery_event.to_attempt == claimed.attempt + 1
    assert recovery_event.caller_owner == "worker-b"
    assert json.loads(recovery_event.context_json) == {"previous_work_item_id": item.work_item_id}


def test_heartbeat_lease_lost_records_event_when_current_row_is_peer_owned() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)

    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30
    )
    assert claimed is not None

    with engine.begin() as conn:
        conn.execute(
            token_work_items_table.update()
            .where(token_work_items_table.c.work_item_id == item.work_item_id)
            .values(
                lease_owner="worker-b",
                lease_expires_at=now + timedelta(seconds=30),
                updated_at=now + timedelta(seconds=1),
            )
        )

    with pytest.raises(SchedulerLeaseLostError):
        repo.heartbeat_lease(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
            work_item_id=item.work_item_id,
            lease_owner="worker-a",
            lease_seconds=30,
        )

    event = _scheduler_events(engine)[-1]
    assert event.event_type == SchedulerEventType.LEASE_LOST.value
    assert event.from_status == TokenWorkStatus.LEASED.value
    assert event.to_status == TokenWorkStatus.LEASED.value
    assert event.from_lease_owner == "worker-a"
    assert event.to_lease_owner == "worker-b"
    assert event.from_lease_expires_at is None
    assert event.to_lease_expires_at == _stored_datetime(now + timedelta(seconds=30))
    assert event.from_attempt == claimed.attempt
    assert event.to_attempt == claimed.attempt
    assert event.caller_owner == "worker-a"


def test_heartbeat_lease_lost_records_event_when_expired_lease_was_recovered() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)

    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30
    )
    assert claimed is not None
    expired_at = expire_lease(engine, item.work_item_id)
    recovered = repo.recover_expired_leases(
        stall_budget_seconds=0,
        coordination_token=_COORD_TOKEN,
    )
    assert recovered == 1

    with pytest.raises(SchedulerLeaseLostError):
        repo.heartbeat_lease(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
            work_item_id=item.work_item_id,
            lease_owner="worker-a",
            lease_seconds=30,
        )

    events = _scheduler_events(engine)
    recovery_event = events[-2]
    lease_lost_event = events[-1]
    assert recovery_event.event_type == SchedulerEventType.RECOVER_EXPIRED_LEASE.value
    assert lease_lost_event.event_type == SchedulerEventType.LEASE_LOST.value
    assert lease_lost_event.work_item_id == item.work_item_id
    assert lease_lost_event.from_status == TokenWorkStatus.LEASED.value
    assert lease_lost_event.to_status == TokenWorkStatus.READY.value
    assert lease_lost_event.from_lease_owner == "worker-a"
    assert lease_lost_event.to_lease_owner is None
    assert lease_lost_event.from_lease_expires_at == _stored_datetime(expired_at)
    assert lease_lost_event.to_lease_expires_at is None
    assert lease_lost_event.from_attempt == claimed.attempt
    assert lease_lost_event.to_attempt == claimed.attempt + 1
    assert lease_lost_event.caller_owner == "worker-a"
    assert json.loads(lease_lost_event.context_json) == {
        "reason": "heartbeat_cas_miss_after_recovery",
        "recovered_work_item_id": recovery_event.work_item_id,
        "recovery_event_id": recovery_event.event_id,
    }


def test_heartbeat_after_two_same_second_recoveries_attributes_each_loss_to_its_own_recovery_by_seq() -> None:
    """Epoch 38 control for the heartbeat's reader (elspeth-2d436dd6e8).

    ``heartbeat_lease`` is the one production caller of
    ``recovery_event_for_previous_work_item``, which walks recovery events
    newest-first by ``seq``. Two recoveries of one token with deliberately
    tied forensic ``recorded_at`` values must each leave the lapsed heartbeat
    attributed to the recovery that rotated ITS work item, and the newest
    recovery must be the first the reader yields.
    """
    from elspeth.contracts.scheduler import SchedulerEventType
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now, leader_worker_id="reaper")
    leader = CoordinationToken(run_id="run-1", worker_id="reaper", leader_epoch=1)
    first = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )

    def two_recoveries_inside_one_second(_database_now: datetime) -> tuple[str, str]:
        assert (
            repo.claim_ready(
                member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30
            )
            is not None
        )
        expire_lease(engine, first.work_item_id)
        assert (
            repo.recover_expired_leases(
                stall_budget_seconds=0,
                coordination_token=leader,
            )
            == 1
        )
        second_claim = repo.claim_ready(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-b"), lease_owner="worker-b", lease_seconds=30
        )
        assert second_claim is not None and second_claim.work_item_id != first.work_item_id
        expire_lease(engine, second_claim.work_item_id)
        assert (
            repo.recover_expired_leases(
                stall_budget_seconds=0,
                coordination_token=leader,
            )
            == 1
        )
        return first.work_item_id, second_claim.work_item_id

    first_item_id, second_item_id = on_fresh_database_second(engine, two_recoveries_inside_one_second)
    # Fresh decisions now carry milliseconds. Model a forensic timestamp tie
    # explicitly without freezing lease eligibility, issuance or deadlines.
    # recorded_at is excluded from the event's content identity.
    with engine.begin() as conn:
        conn.execute(
            update(scheduler_events_table)
            .where(scheduler_events_table.c.run_id == "run-1")
            .where(scheduler_events_table.c.event_type == SchedulerEventType.RECOVER_EXPIRED_LEASE.value)
            .values(recorded_at=now)
        )
    recoveries = [event for event in _scheduler_events(engine) if event.event_type == SchedulerEventType.RECOVER_EXPIRED_LEASE.value]
    assert len(recoveries) == 2
    assert recoveries[0].recorded_at == recoveries[1].recorded_at
    first_recovery, second_recovery = recoveries
    assert json.loads(first_recovery.context_json)["previous_work_item_id"] == first_item_id
    assert json.loads(second_recovery.context_json)["previous_work_item_id"] == second_item_id

    from elspeth.core.landscape.scheduler.events import SchedulerEventStore

    with engine.connect() as conn:
        newest_for_second = SchedulerEventStore.recovery_event_for_previous_work_item(
            conn, run_id="run-1", previous_work_item_id=second_item_id
        )
        newest_for_first = SchedulerEventStore.recovery_event_for_previous_work_item(
            conn, run_id="run-1", previous_work_item_id=first_item_id
        )
    assert newest_for_second is not None and newest_for_second["seq"] == second_recovery.seq
    assert newest_for_first is not None and newest_for_first["seq"] == first_recovery.seq
    assert second_recovery.seq > first_recovery.seq

    for owner, item_id, recovery in (("worker-a", first_item_id, first_recovery), ("worker-b", second_item_id, second_recovery)):
        with pytest.raises(SchedulerLeaseLostError):
            repo.heartbeat_lease(
                member_token=WorkerMembershipToken(run_id="run-1", worker_id=owner),
                work_item_id=item_id,
                lease_owner=owner,
                lease_seconds=30,
            )
        lease_lost = _scheduler_events(engine)[-1]
        assert lease_lost.event_type == SchedulerEventType.LEASE_LOST.value
        assert lease_lost.work_item_id == item_id
        assert lease_lost.from_lease_owner == owner
        assert json.loads(lease_lost.context_json) == {
            "reason": "heartbeat_cas_miss_after_recovery",
            "recovered_work_item_id": recovery.work_item_id,
            "recovery_event_id": recovery.event_id,
        }


def test_mark_blocked_and_mark_failed_record_transition_events() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30)
        is not None
    )

    blocked = repo.mark_blocked(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        work_item_id=item.work_item_id,
        row_payload_json=item.row_payload_json,
        queue_key="queue-a",
        barrier_key=None,
        expected_lease_owner="worker-a",
    )

    events = _scheduler_events(engine)
    assert blocked.status is TokenWorkStatus.BLOCKED
    assert [event.event_type for event in events] == [
        SchedulerEventType.ENQUEUE.value,
        SchedulerEventType.CLAIM_READY.value,
        SchedulerEventType.MARK_BLOCKED.value,
    ]
    assert events[-1].from_status == TokenWorkStatus.LEASED.value
    assert events[-1].to_status == TokenWorkStatus.BLOCKED.value

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30)
        is not None
    )
    failed = repo.mark_failed(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        work_item_id=item.work_item_id,
        expected_lease_owner="worker-a",
    )

    events = _scheduler_events(engine)
    assert failed.status is TokenWorkStatus.FAILED
    assert [event.event_type for event in events] == [
        SchedulerEventType.ENQUEUE.value,
        SchedulerEventType.CLAIM_READY.value,
        SchedulerEventType.MARK_FAILED.value,
    ]
    assert events[-1].from_status == TokenWorkStatus.LEASED.value
    assert events[-1].to_status == TokenWorkStatus.FAILED.value


def test_pending_sink_claim_and_terminalization_record_transition_events() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30)
        is not None
    )
    repo.mark_pending_sink(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        work_item_id=item.work_item_id,
        row_payload_json=payload,
        sink_name="sink-a",
        outcome="success",
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner="worker-a",
    )
    assert repo.claim_pending_sink(coordination_token=_COORD_TOKEN, lease_owner="worker-b", lease_seconds=30) is not None
    _insert_terminal_outcome(engine, token_id="token-1", now=now + timedelta(seconds=4))
    terminalized = repo.mark_pending_sink_terminal(
        token_id="token-1",
        expected_lease_owner="worker-b",
        coordination_token=_COORD_TOKEN,
    )

    events = _scheduler_events(engine)
    assert terminalized == 1
    assert [event.event_type for event in events] == [
        SchedulerEventType.ENQUEUE.value,
        SchedulerEventType.CLAIM_READY.value,
        SchedulerEventType.MARK_PENDING_SINK.value,
        SchedulerEventType.CLAIM_PENDING_SINK.value,
        SchedulerEventType.MARK_PENDING_SINK_TERMINAL.value,
    ]
    assert events[-1].from_status == TokenWorkStatus.LEASED.value
    assert events[-1].to_status == TokenWorkStatus.TERMINAL.value
    assert events[-1].caller_owner == "worker-b"


@pytest.mark.parametrize("verb", ["mark_terminal", "mark_failed", "mark_blocked", "mark_pending_sink"])
def test_normal_dispositions_refuse_reclaimed_sink_redrive_without_mutation(verb: str) -> None:
    """TS-07 through TS-10 are transform-lease-only dispositions.

    A reclaimed sink handoff is also LEASED, but ``pending_sink_name`` makes it
    the sink-redrive subtype.  Refusal must occur before any part of the
    transactional state/event/branch-loss image changes.
    """
    from elspeth.contracts.scheduler import GroupLossSpec, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    reclaimed = repo.claim_pending_sink(
        coordination_token=_COORD_TOKEN,
        lease_owner="worker-b",
        lease_seconds=30,
    )
    assert reclaimed is not None
    assert reclaimed.status is TokenWorkStatus.LEASED
    assert reclaimed.pending_sink_name == "sink-a"

    before = _disposition_state_snapshot(engine, work_item_id=item.work_item_id)
    group_loss = GroupLossSpec(
        closer_name="merge",
        group_id="fg-1",
        member_key="left",
        token_id="token-1",
        reason="refused-normal-disposition",
    )

    with pytest.raises(AuditIntegrityError, match="transform-lease row"):
        _invoke_normal_disposition(
            repo,
            verb=verb,
            work_item_id=item.work_item_id,
            payload=payload,
            group_loss=group_loss,
        )

    assert _disposition_state_snapshot(engine, work_item_id=item.work_item_id) == before


@pytest.mark.parametrize(("verb", "expected_status", "expected_event_type", "supports_branch_loss"), _DISPOSITION_CASES)
def test_transform_disposition_truth_table_commits_exact_row_event_and_branch_loss(
    verb: str,
    expected_status: TokenWorkStatus,
    expected_event_type: SchedulerEventType,
    supports_branch_loss: bool,
) -> None:
    """TS-07 through TS-10 each commit one complete, auditable image."""
    from elspeth.core.landscape.scheduler.payload_codec import scrubbed_row_payload_json
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_transform_lease(repo, payload=payload)
    replacement_payload = TokenSchedulerRepository.serialize_row_payload(
        PipelineRow({"id": 2}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )
    group_loss = (
        GroupLossSpec(
            closer_name="merge",
            group_id="fg-1",
            member_key="left",
            token_id="token-1",
            reason=verb,
        )
        if supports_branch_loss
        else None
    )
    leased_expires_at = _disposition_state_snapshot(engine, work_item_id=item.work_item_id)[0]["lease_expires_at"]
    assert leased_expires_at is not None

    # Every stamp the disposition writes is Landscape database time read
    # inside its transaction (ADR-047), so each is pinned to the database
    # window around the call rather than to a caller instant.
    disposition_from = landscape_database_now(engine)
    transitioned = _invoke_normal_disposition(
        repo,
        verb=verb,
        work_item_id=item.work_item_id,
        payload=replacement_payload,
        group_loss=group_loss,
    )
    disposition_until = landscape_database_now(engine)

    work_item, _, events, branch_losses = _disposition_state_snapshot(engine, work_item_id=item.work_item_id)
    assert transitioned.status is expected_status
    assert work_item["status"] == expected_status.value
    assert work_item["attempt"] == 1
    assert_stamped_between(work_item["updated_at"], start=disposition_from, end=disposition_until, tolerance=timedelta(0))
    assert work_item["lease_expires_at"] is None

    expected_context: dict[str, str] = {}
    if expected_status is TokenWorkStatus.BLOCKED:
        # The hold records the token as held, as a PENDING_SINK park does: a
        # claim may have run transforms since the READY enqueue.
        assert work_item["row_payload_json"] == replacement_payload
        assert work_item["queue_key"] == "queue-a"
        assert work_item["barrier_key"] is None
        assert work_item["barrier_blocked_at"] == work_item["updated_at"]
        assert work_item["lease_owner"] is None
    elif expected_status is TokenWorkStatus.TERMINAL:
        assert work_item["row_payload_json"] == scrubbed_row_payload_json(item.work_item_id)
        assert work_item["lease_owner"] is None
        assert work_item["pending_sink_name"] is None
    elif expected_status is TokenWorkStatus.FAILED:
        # No outcome is recorded for this token, so the row is undecided: the
        # FAILED image keeps the claim-start payload resume re-drives from.
        # A decided token's FAILED item is purged (test_resume_requeue_failed_work).
        assert work_item["row_payload_json"] == payload
        assert work_item["lease_owner"] is None
        assert work_item["pending_sink_name"] is None
    else:
        assert work_item["row_payload_json"] == replacement_payload
        assert work_item["pending_sink_name"] == "replacement-sink"
        assert work_item["pending_outcome"] == TerminalOutcome.FAILURE.value
        assert work_item["pending_path"] == TerminalPath.ON_ERROR_ROUTED.value
        assert work_item["pending_error_hash"] == compute_error_hash("replacement error")
        assert work_item["pending_error_message"] == "replacement error"
        assert transitioned.pending_decision == _TRANSFORM_DECISION
        assert work_item["pending_decision_kind"] == "transform_error"
        assert work_item["pending_decision_ref"] == "error-1"
        assert work_item["pending_decision_state_id"] == "state-1"
        expected_context["pending_decision_sha256"] = stable_hash(
            {
                "pending_decision_kind": work_item["pending_decision_kind"],
                "pending_decision_ref": work_item["pending_decision_ref"],
                "pending_decision_state_id": work_item["pending_decision_state_id"],
                "sink_name": work_item["pending_sink_name"],
                "outcome": work_item["pending_outcome"],
                "path": work_item["pending_path"],
                "error_hash": work_item["pending_error_hash"],
                "error_message": work_item["pending_error_message"],
            }
        )
        assert work_item["lease_owner"] == "worker-b"

    assert len(events) == 3
    event = events[-1]
    assert event["event_type"] == expected_event_type.value
    assert event["from_status"] == TokenWorkStatus.LEASED.value
    assert event["to_status"] == expected_status.value
    assert event["from_lease_owner"] == "worker-b"
    assert event["to_lease_owner"] == ("worker-b" if expected_status is TokenWorkStatus.PENDING_SINK else None)
    assert event["from_lease_expires_at"] == leased_expires_at
    assert event["to_lease_expires_at"] is None
    assert event["from_attempt"] == event["to_attempt"] == 1
    assert event["caller_owner"] == "worker-b"
    assert event["recorded_at"] == work_item["updated_at"]
    assert json.loads(cast(str, event["context_json"])) == expected_context

    assert len(branch_losses) == int(supports_branch_loss)
    if supports_branch_loss:
        loss = branch_losses[0]
        assert loss["run_id"] == "run-1"
        assert loss["token_id"] == "token-1"
        assert loss["group_id"] == "fg-1"
        assert loss["closer_name"] == "merge"
        assert loss["member_key"] == "left"
        assert loss["reason"] == verb
        assert loss["recorded_by"] == "worker-b"
        assert loss["recorded_at"] == work_item["updated_at"]


@pytest.mark.parametrize(("verb", "expected_status", "expected_event_type", "supports_branch_loss"), _DISPOSITION_CASES)
def test_transform_disposition_truth_table_refuses_stale_owner_without_mutation(
    verb: str,
    expected_status: TokenWorkStatus,
    expected_event_type: SchedulerEventType,
    supports_branch_loss: bool,
) -> None:
    """The owner CAS is part of every TS-07 through TS-10 admission cell."""
    del expected_status, expected_event_type
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_transform_lease(repo, payload=payload)
    before = _disposition_state_snapshot(engine, work_item_id=item.work_item_id)
    group_loss = _branch_loss_for(verb) if supports_branch_loss else None

    with pytest.raises(AuditIntegrityError, match="expected lease_owner 'stale-worker'"):
        _invoke_normal_disposition(
            repo,
            verb=verb,
            work_item_id=item.work_item_id,
            payload=payload,
            group_loss=group_loss,
            expected_lease_owner="stale-worker",
        )

    assert _disposition_state_snapshot(engine, work_item_id=item.work_item_id) == before


@pytest.mark.parametrize(("verb", "expected_status", "expected_event_type", "supports_branch_loss"), _DISPOSITION_CASES)
def test_transform_disposition_truth_table_refuses_departed_member_without_mutation(
    verb: str,
    expected_status: TokenWorkStatus,
    expected_event_type: SchedulerEventType,
    supports_branch_loss: bool,
) -> None:
    """The optional membership fence is transactionally inert on refusal."""
    del expected_status, expected_event_type
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_transform_lease(repo, payload=payload)
    with engine.begin() as conn:
        conn.execute(
            update(run_workers_table)
            .where(run_workers_table.c.worker_id == "worker-b")
            .values(
                status="departed",
                registered_at=now,
                heartbeat_expires_at=now + timedelta(hours=1),
                departed_at=now + timedelta(seconds=1),
            )
        )
    before = _disposition_state_snapshot(engine, work_item_id=item.work_item_id)
    group_loss = _branch_loss_for(verb) if supports_branch_loss else None

    with pytest.raises(RunMembershipLostError, match="worker-b"):
        _invoke_normal_disposition(
            repo,
            verb=verb,
            work_item_id=item.work_item_id,
            payload=payload,
            group_loss=group_loss,
            worker_id="worker-b",
        )

    assert _disposition_state_snapshot(engine, work_item_id=item.work_item_id) == before


@pytest.mark.parametrize(("verb", "expected_status", "expected_event_type", "supports_branch_loss"), _DISPOSITION_CASES)
def test_transform_disposition_truth_table_rolls_back_when_event_insert_fails(
    monkeypatch: pytest.MonkeyPatch,
    verb: str,
    expected_status: TokenWorkStatus,
    expected_event_type: SchedulerEventType,
    supports_branch_loss: bool,
) -> None:
    """Each disposition row and its exact event share one transaction."""
    del expected_status
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_transform_lease(repo, payload=payload)
    before = _disposition_state_snapshot(engine, work_item_id=item.work_item_id)
    original_record = repo.events.record

    def fail_target_event(conn, *, event_type, **kwargs):
        if event_type is expected_event_type:
            raise LandscapeRecordError(f"forced {verb} event failure")
        return original_record(conn, event_type=event_type, **kwargs)

    monkeypatch.setattr(repo.events, "record", fail_target_event)
    group_loss = _branch_loss_for(verb) if supports_branch_loss else None

    with pytest.raises(LandscapeRecordError, match=f"forced {verb} event failure"):
        _invoke_normal_disposition(
            repo,
            verb=verb,
            work_item_id=item.work_item_id,
            payload=payload,
            group_loss=group_loss,
        )

    assert _disposition_state_snapshot(engine, work_item_id=item.work_item_id) == before


@pytest.mark.parametrize("verb", ["mark_terminal", "mark_failed", "mark_pending_sink"])
def test_branch_loss_failure_rolls_back_disposition_row_and_event(monkeypatch: pytest.MonkeyPatch, verb: str) -> None:
    """The optional branch-loss append is atomic with its disposition event."""
    import elspeth.core.landscape.scheduler.dispositions as dispositions_module
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_transform_lease(repo, payload=payload)
    before = _disposition_state_snapshot(engine, work_item_id=item.work_item_id)

    def fail_branch_loss(*args, **kwargs):
        del args, kwargs
        raise LandscapeRecordError(f"forced {verb} branch-loss failure")

    monkeypatch.setattr(dispositions_module, "record_group_losses", fail_branch_loss)

    with pytest.raises(LandscapeRecordError, match=f"forced {verb} branch-loss failure"):
        _invoke_normal_disposition(
            repo,
            verb=verb,
            work_item_id=item.work_item_id,
            payload=payload,
            group_loss=_branch_loss_for(verb),
        )

    assert _disposition_state_snapshot(engine, work_item_id=item.work_item_id) == before


def test_mark_blocked_refuses_missing_release_key_without_mutation() -> None:
    """TS-07 cannot create a BLOCKED row that no release plane can see."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_transform_lease(repo, payload=payload)
    before = _disposition_state_snapshot(engine, work_item_id=item.work_item_id)

    with pytest.raises(AuditIntegrityError, match="without a queue_key or barrier_key"):
        repo.mark_blocked(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-b"),
            work_item_id=item.work_item_id,
            row_payload_json=item.row_payload_json,
            queue_key=None,
            barrier_key=None,
            expected_lease_owner="worker-b",
        )

    assert _disposition_state_snapshot(engine, work_item_id=item.work_item_id) == before


@pytest.mark.parametrize(
    ("bundle_overrides", "expected_reason"),
    [
        ({"row_payload_json": ""}, "row payload"),
        ({"sink_name": ""}, "sink name"),
        ({"outcome": "success", "path": "on_error_routed"}, "outcome/path"),
        (
            {
                "outcome": "failure",
                "path": "on_error_routed",
                "error_hash": None,
                "error_message": "boom",
                "pending_decision": _TRANSFORM_DECISION,
            },
            "error evidence",
        ),
        (
            {
                "outcome": "success",
                "path": "default_flow",
                "error_hash": fake_error_hash("unexpected-error-hash"),
                "error_message": None,
            },
            "error evidence",
        ),
        ({"outcome": "success", "path": "coalesced"}, "join group"),
    ],
    ids=[
        "empty-payload",
        "empty-sink-name",
        "illegal-outcome-path-pair",
        "missing-error-hash",
        "unexpected-error-hash",
        "coalesced-without-join-group",
    ],
)
def test_mark_pending_sink_rejects_incomplete_bundle_without_mutation(bundle_overrides: dict[str, object], expected_reason: str) -> None:
    """TS-10 must not manufacture work that TS-04 is required to refuse."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-b"), lease_owner="worker-b", lease_seconds=30)
        is not None
    )
    before = _disposition_state_snapshot(engine, work_item_id=item.work_item_id)
    bundle: dict[str, object] = {
        "row_payload_json": payload,
        "sink_name": "sink-a",
        "outcome": "success",
        "path": "default_flow",
        "error_hash": None,
        "error_message": None,
    }
    bundle.update(bundle_overrides)

    # Invalid evidence supplied by a stale owner cannot change the reason
    # that owner's transition was refused.
    with pytest.raises(AuditIntegrityError, match="expected lease_owner"):
        repo.mark_pending_sink(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
            work_item_id=item.work_item_id,
            expected_lease_owner="worker-a",
            **bundle,
        )
    assert _disposition_state_snapshot(engine, work_item_id=item.work_item_id) == before

    with pytest.raises(AuditIntegrityError, match=expected_reason):
        repo.mark_pending_sink(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-b"),
            work_item_id=item.work_item_id,
            expected_lease_owner="worker-b",
            **bundle,
        )

    assert _disposition_state_snapshot(engine, work_item_id=item.work_item_id) == before


@pytest.mark.parametrize("verb", ["mark_pending_sink_terminal", "mark_pending_sink_terminal_many"])
def test_dedicated_sink_redrive_terminalizers_still_accept_reclaimed_sink_leases(verb: str) -> None:
    """The normal-disposition gate must not block the dedicated redrive exit."""
    from elspeth.contracts.scheduler import TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    reclaimed = repo.claim_pending_sink(
        coordination_token=_COORD_TOKEN,
        lease_owner="worker-b",
        lease_seconds=30,
    )
    assert reclaimed is not None
    assert reclaimed.status is TokenWorkStatus.LEASED
    assert reclaimed.pending_sink_name == "sink-a"
    _insert_terminal_outcome(engine, token_id="token-1", now=now + timedelta(seconds=4))

    if verb == "mark_pending_sink_terminal":
        terminalized = repo.mark_pending_sink_terminal(
            token_id="token-1",
            expected_lease_owner="worker-b",
            coordination_token=_COORD_TOKEN,
        )
    else:
        terminalized = repo.mark_pending_sink_terminal_many(
            token_ids=("token-1",),
            expected_lease_owner="worker-b",
            coordination_token=_COORD_TOKEN,
        )

    assert terminalized == 1
    with engine.connect() as conn:
        status = conn.execute(
            select(token_work_items_table.c.status).where(token_work_items_table.c.work_item_id == item.work_item_id)
        ).scalar_one()
    assert status == TokenWorkStatus.TERMINAL.value


def test_normal_disposition_rolls_back_when_scheduler_event_insert_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared disposition transaction is atomic with its event and loss."""
    from elspeth.contracts.scheduler import GroupLossSpec, SchedulerEventType
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30)
        is not None
    )
    before = _disposition_state_snapshot(engine, work_item_id=item.work_item_id)
    original_record_scheduler_event = repo.events.record

    def fail_failed_event(conn, *, event_type, **kwargs):
        if event_type is SchedulerEventType.MARK_FAILED:
            raise LandscapeRecordError("forced disposition event failure")
        return original_record_scheduler_event(conn, event_type=event_type, **kwargs)

    monkeypatch.setattr(repo.events, "record", fail_failed_event)

    with pytest.raises(LandscapeRecordError, match="forced disposition event failure"):
        repo.mark_failed(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
            work_item_id=item.work_item_id,
            expected_lease_owner="worker-a",
            group_losses=(
                GroupLossSpec(
                    closer_name="merge",
                    group_id="fg-1",
                    member_key="left",
                    token_id="token-1",
                    reason="failed",
                ),
            ),
        )

    assert _disposition_state_snapshot(engine, work_item_id=item.work_item_id) == before


def test_ts11_pending_sink_terminal_rolls_back_when_scheduler_event_insert_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TS-11 keeps an attributed PENDING_SINK row atomic with its event."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    _insert_terminal_outcome(engine, token_id="token-1", now=now + timedelta(seconds=3))
    before = _scheduler_terminalization_state_snapshot(engine)
    _fail_scheduler_event(monkeypatch, repo=repo, event_type=SchedulerEventType.MARK_PENDING_SINK_TERMINAL)

    with pytest.raises(LandscapeRecordError, match="forced scheduler event failure"):
        repo.mark_pending_sink_terminal(
            token_id="token-1",
            expected_lease_owner="worker-a",
            coordination_token=_COORD_TOKEN,
        )

    assert _scheduler_terminalization_state_snapshot(engine) == before


def test_ts12_reclaimed_sink_lease_terminal_rolls_back_when_scheduler_event_insert_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TS-12 keeps a reclaimed LEASED sink row atomic with its event."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    reclaimed = repo.claim_pending_sink(
        coordination_token=_COORD_TOKEN,
        lease_owner="worker-b",
        lease_seconds=30,
    )
    assert reclaimed is not None
    assert reclaimed.status is TokenWorkStatus.LEASED
    _insert_terminal_outcome(engine, token_id="token-1", now=now + timedelta(seconds=4))
    before = _scheduler_terminalization_state_snapshot(engine)
    _fail_scheduler_event(monkeypatch, repo=repo, event_type=SchedulerEventType.MARK_PENDING_SINK_TERMINAL)

    with pytest.raises(LandscapeRecordError, match="forced scheduler event failure"):
        repo.mark_pending_sink_terminal(
            token_id="token-1",
            expected_lease_owner="worker-b",
            coordination_token=_COORD_TOKEN,
        )

    assert _scheduler_terminalization_state_snapshot(engine) == before


def test_ts13_mixed_pending_and_reclaimed_batch_rolls_back_on_second_event_insert_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TS-13 rolls back every row and event after a later batch event fails."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now, leader_worker_id="worker-a")
    leader = CoordinationToken(run_id="run-1", worker_id="worker-a", leader_epoch=1)
    _insert_second_scheduler_token(engine, now=now)
    _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    _make_pending_sink(
        repo,
        run_id="run-1",
        token_id="token-2",
        row_id="row-2",
        payload=payload,
        ingest_sequence=1,
    )
    reclaimed = repo.claim_pending_sink(
        coordination_token=leader,
        lease_owner="worker-a",
        lease_seconds=30,
    )
    assert reclaimed is not None
    assert reclaimed.token_id == "token-1"
    assert reclaimed.status is TokenWorkStatus.LEASED
    _insert_terminal_outcome(engine, token_id="token-1", now=now + timedelta(seconds=4))
    _insert_terminal_outcome(engine, token_id="token-2", now=now + timedelta(seconds=4))
    before = _scheduler_terminalization_state_snapshot(engine)
    _fail_scheduler_event(
        monkeypatch,
        repo=repo,
        event_type=SchedulerEventType.MARK_PENDING_SINK_TERMINAL,
        occurrence=2,
    )

    with pytest.raises(LandscapeRecordError, match="forced scheduler event failure"):
        repo.mark_pending_sink_terminal_many(
            token_ids=("token-1", "token-2"),
            expected_lease_owner="worker-a",
            coordination_token=leader,
        )

    assert _scheduler_terminalization_state_snapshot(engine) == before


def test_ts14_outcome_witness_repair_rolls_back_when_scheduler_event_insert_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TS-14 keeps witness-driven repair atomic with its scheduler event."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    _insert_terminal_outcome(engine, token_id="token-1", now=now + timedelta(seconds=3))
    before = _scheduler_terminalization_state_snapshot(engine)
    _fail_scheduler_event(monkeypatch, repo=repo, event_type=SchedulerEventType.MARK_PENDING_SINK_TERMINAL)

    with pytest.raises(LandscapeRecordError, match="forced scheduler event failure"):
        repo.terminalize_pending_sinks_with_terminal_outcomes(
            caller_owner="resume-repair",
            coordination_token=_COORD_TOKEN,
        )

    assert _scheduler_terminalization_state_snapshot(engine) == before


def test_pending_sink_batch_terminalization_records_per_token_events() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    with engine.begin() as conn:
        conn.execute(
            insert(rows_table).values(
                row_id="row-2",
                run_id="run-1",
                source_node_id="source-0",
                row_index=1,
                source_row_index=1,
                ingest_sequence=1,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256("hash-row-2"),
                created_at=now,
            )
        )
        conn.execute(
            insert(tokens_table).values(
                token_id="token-2",
                row_id="row-2",
                run_id="run-1",
                created_at=now,
            )
        )

    first = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    second = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-2",
        row_id="row-2",
        node_id="normalize",
        step_index=1,
        ingest_sequence=1,
        row_payload_json=payload,
    )
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30)
        is not None
    )
    repo.mark_pending_sink(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        work_item_id=first.work_item_id,
        row_payload_json=payload,
        sink_name="sink-a",
        outcome="success",
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner="worker-a",
    )
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30)
        is not None
    )
    repo.mark_pending_sink(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        work_item_id=second.work_item_id,
        row_payload_json=payload,
        sink_name="sink-a",
        outcome="success",
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner="worker-a",
    )
    _insert_terminal_outcome(engine, token_id="token-1", now=now + timedelta(seconds=5))
    _insert_terminal_outcome(engine, token_id="token-2", now=now + timedelta(seconds=5))

    terminalized = repo.mark_pending_sink_terminal_many(
        token_ids=("token-1", "token-2"),
        expected_lease_owner="worker-a",
        coordination_token=_COORD_TOKEN,
    )

    events = _scheduler_events(engine)
    terminal_events = [event for event in events if event.event_type == SchedulerEventType.MARK_PENDING_SINK_TERMINAL.value]
    assert terminalized == 2
    assert len(terminal_events) == 2
    assert {event.token_id for event in terminal_events} == {"token-1", "token-2"}
    assert {event.from_status for event in terminal_events} == {TokenWorkStatus.PENDING_SINK.value}
    assert {event.to_status for event in terminal_events} == {TokenWorkStatus.TERMINAL.value}
    assert {event.caller_owner for event in terminal_events} == {"worker-a"}


def test_pending_sink_batch_terminalization_rejects_duplicate_token_ids() -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    before = _scheduler_terminalization_state_snapshot(engine)

    with pytest.raises(AuditIntegrityError, match="duplicate token_id"):
        repo.mark_pending_sink_terminal_many(
            token_ids=(item.token_id, item.token_id),
            expected_lease_owner="worker-a",
            coordination_token=_COORD_TOKEN,
        )

    assert _scheduler_terminalization_state_snapshot(engine) == before


def test_pending_sink_batch_terminalization_requires_every_requested_token() -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    before = _scheduler_terminalization_state_snapshot(engine)

    with pytest.raises(AuditIntegrityError, match="missing token_id"):
        repo.mark_pending_sink_terminal_many(
            token_ids=(item.token_id, "token-missing"),
            expected_lease_owner="worker-a",
            coordination_token=_COORD_TOKEN,
        )

    assert _scheduler_terminalization_state_snapshot(engine) == before


def test_f08_pending_sink_batch_refuses_foreign_run_member_without_mutation() -> None:
    """A real member of another run cannot complete this run's partial batch."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    foreign_payload = _insert_foreign_scheduler_prerequisites(engine, now=now)
    local = _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    foreign = _make_pending_sink(
        repo,
        run_id="run-foreign",
        token_id="token-foreign",
        row_id="row-foreign",
        payload=foreign_payload,
    )
    _insert_terminal_outcome(engine, token_id=local.token_id, now=now + timedelta(seconds=3))
    _insert_terminal_outcome(
        engine,
        run_id="run-foreign",
        token_id=foreign.token_id,
        now=now + timedelta(seconds=3),
    )
    before = _scheduler_terminalization_state_snapshot(engine)

    with pytest.raises(AuditIntegrityError, match="missing token_id='token-foreign'"):
        repo.mark_pending_sink_terminal_many(
            token_ids=(local.token_id, foreign.token_id),
            expected_lease_owner="worker-a",
            coordination_token=_COORD_TOKEN,
        )

    assert _scheduler_terminalization_state_snapshot(engine) == before


def test_f08_pending_sink_batch_refuses_incomplete_member_without_mutating_valid_sibling() -> None:
    """One malformed durable sink bundle makes the complete batch refuse."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    _insert_second_scheduler_token(engine, now=now)
    valid = _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    incomplete = _make_pending_sink(
        repo,
        run_id="run-1",
        token_id="token-2",
        row_id="row-2",
        payload=payload,
        ingest_sequence=1,
    )
    _insert_terminal_outcome(engine, token_id=valid.token_id, now=now + timedelta(seconds=3))
    _insert_terminal_outcome(engine, token_id=incomplete.token_id, now=now + timedelta(seconds=3))
    with engine.begin() as conn:
        conn.execute(
            update(token_work_items_table).where(token_work_items_table.c.work_item_id == incomplete.work_item_id).values(pending_path=None)
        )
    before = _scheduler_terminalization_state_snapshot(engine)

    with pytest.raises(AuditIntegrityError, match="complete durable sink bundle"):
        repo.mark_pending_sink_terminal_many(
            token_ids=(valid.token_id, incomplete.token_id),
            expected_lease_owner="worker-a",
            coordination_token=_COORD_TOKEN,
        )

    assert _scheduler_terminalization_state_snapshot(engine) == before


def test_f08_pending_sink_batch_revalidates_completeness_before_batch_update() -> None:
    """A member invalidated after prevalidation aborts the full batch CAS."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    _insert_second_scheduler_token(engine, now=now)
    first = _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    second = _make_pending_sink(
        repo,
        run_id="run-1",
        token_id="token-2",
        row_id="row-2",
        payload=payload,
        ingest_sequence=1,
    )
    _insert_terminal_outcome(engine, token_id=first.token_id, now=now + timedelta(seconds=3))
    _insert_terminal_outcome(engine, token_id=second.token_id, now=now + timedelta(seconds=3))
    before = _scheduler_terminalization_state_snapshot(engine)
    invalidation_injected = False

    def invalidate_before_cas(conn, cursor, statement, parameters, context, executemany):
        nonlocal invalidation_injected
        if invalidation_injected or not statement.lstrip().upper().startswith("UPDATE TOKEN_WORK_ITEMS"):
            return
        invalidation_injected = True
        cursor.execute("UPDATE token_work_items SET pending_path=NULL WHERE work_item_id=?", (second.work_item_id,))

    event.listen(engine, "before_cursor_execute", invalidate_before_cas)
    with pytest.raises(AuditIntegrityError, match="CAS missed a complete owner-matched member"):
        repo.mark_pending_sink_terminal_many(
            token_ids=(first.token_id, second.token_id),
            expected_lease_owner="worker-a",
            coordination_token=_COORD_TOKEN,
        )

    event.remove(engine, "before_cursor_execute", invalidate_before_cas)
    assert invalidation_injected
    assert _scheduler_terminalization_state_snapshot(engine) == before


def test_f08_repeating_successful_sink_batch_refuses_without_duplicate_events() -> None:
    """A completed batch converges to terminal state and refuses replay."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    _insert_second_scheduler_token(engine, now=now)
    first = _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    second = _make_pending_sink(
        repo,
        run_id="run-1",
        token_id="token-2",
        row_id="row-2",
        payload=payload,
        ingest_sequence=1,
    )
    _insert_terminal_outcome(engine, token_id=first.token_id, now=now + timedelta(seconds=3))
    _insert_terminal_outcome(engine, token_id=second.token_id, now=now + timedelta(seconds=3))

    terminalized = repo.mark_pending_sink_terminal_many(
        token_ids=(first.token_id, second.token_id),
        expected_lease_owner="worker-a",
        coordination_token=_COORD_TOKEN,
    )
    before_repeat = _scheduler_terminalization_state_snapshot(engine)

    with pytest.raises(AuditIntegrityError, match="missing token_id='token-1'"):
        repo.mark_pending_sink_terminal_many(
            token_ids=(first.token_id, second.token_id),
            expected_lease_owner="worker-a",
            coordination_token=_COORD_TOKEN,
        )

    terminal_events = [
        event for event in _scheduler_events(engine) if event.event_type == SchedulerEventType.MARK_PENDING_SINK_TERMINAL.value
    ]
    assert terminalized == 2
    assert sorted(event.token_id for event in terminal_events) == [first.token_id, second.token_id]
    assert _scheduler_terminalization_state_snapshot(engine) == before_repeat


def test_pending_sink_batch_terminalization_rejects_wrong_lease_owner() -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    claimed = repo.claim_pending_sink(
        coordination_token=_COORD_TOKEN,
        lease_owner="worker-b",
        lease_seconds=30,
    )
    assert claimed is not None
    before = _scheduler_terminalization_state_snapshot(engine)

    with pytest.raises(AuditIntegrityError, match="lease_owner"):
        repo.mark_pending_sink_terminal_many(
            token_ids=("token-1",),
            expected_lease_owner="worker-a",
            coordination_token=_COORD_TOKEN,
        )

    assert _scheduler_terminalization_state_snapshot(engine) == before


def test_pending_sink_with_terminal_outcome_is_repaired_without_reclaiming_sink() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    with engine.begin() as conn:
        conn.execute(
            insert(token_outcomes_table).values(
                outcome_id="out-token-1",
                run_id="run-1",
                token_id="token-1",
                outcome=TerminalOutcome.SUCCESS.value,
                path=TerminalPath.DEFAULT_FLOW.value,
                completed=1,
                recorded_at=now + timedelta(seconds=3),
                sink_name="sink-a",
            )
        )

    terminalized = repo.terminalize_pending_sinks_with_terminal_outcomes(
        caller_owner="resume-repair",
        coordination_token=_COORD_TOKEN,
    )

    assert terminalized == 1
    assert repo.claim_pending_sink(coordination_token=_COORD_TOKEN, lease_owner="worker-b", lease_seconds=30) is None
    with engine.connect() as conn:
        status = conn.execute(
            select(token_work_items_table.c.status).where(token_work_items_table.c.work_item_id == item.work_item_id)
        ).scalar_one()
    assert status == TokenWorkStatus.TERMINAL.value
    terminal_events = [
        event for event in _scheduler_events(engine) if event.event_type == SchedulerEventType.MARK_PENDING_SINK_TERMINAL.value
    ]
    assert len(terminal_events) == 1
    assert terminal_events[0].from_status == TokenWorkStatus.PENDING_SINK.value
    assert terminal_events[0].caller_owner == "resume-repair"


def test_sink_repair_records_terminal_events_in_sibling_order() -> None:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    with engine.begin() as conn:
        conn.execute(insert(tokens_table).values(token_id="token-2", row_id="row-1", run_id="run-1", created_at=now))
    siblings = ["token-2", "token-1"]
    items = [_make_pending_sink(repo, run_id="run-1", token_id=token, row_id="row-1", payload=payload) for token in siblings]
    assert items[0].work_item_id > items[1].work_item_id
    with engine.begin() as conn:
        for token in reversed(siblings):
            conn.execute(
                insert(token_outcomes_table).values(
                    outcome_id=f"out-{token}",
                    run_id="run-1",
                    token_id=token,
                    outcome=TerminalOutcome.SUCCESS.value,
                    path=TerminalPath.DEFAULT_FLOW.value,
                    completed=1,
                    recorded_at=now,
                    sink_name="sink-a",
                )
            )

    assert repo.terminalize_pending_sinks_with_terminal_outcomes(caller_owner="resume-repair", coordination_token=_COORD_TOKEN) == 2
    events = [e for e in _scheduler_events(engine) if e.event_type == SchedulerEventType.MARK_PENDING_SINK_TERMINAL]
    assert [e.token_id for e in events] == siblings


def test_ts14_outcome_repair_without_witness_only_refreshes_the_leader_fence() -> None:
    """TS-14 leaves scheduler payload inert while refreshing current authority."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    before = _scheduler_terminalization_state_snapshot(engine)

    now + timedelta(seconds=3)
    database_before = landscape_database_now(engine)
    terminalized = repo.terminalize_pending_sinks_with_terminal_outcomes(
        caller_owner="resume-repair",
        coordination_token=_COORD_TOKEN,
    )
    database_after = landscape_database_now(engine)

    after = _scheduler_terminalization_state_snapshot(engine)
    assert terminalized == 0
    assert after["work_items"] == before["work_items"]
    assert after["outcomes"] == before["outcomes"]
    assert after["events"] == before["events"]
    # The leader fence refreshed the seat from the DATABASE clock (ADR-047):
    # the two stamps are bracketed by the reads around the verb, and nothing
    # else on the seat moved.
    [refreshed] = after["coordination"]
    refreshed = dict(refreshed)
    assert_stamped_between(
        refreshed.pop("leader_heartbeat_expires_at"),
        start=database_before,
        end=database_after,
        offset=timedelta(seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS),
    )
    assert_stamped_between(refreshed.pop("updated_at"), start=database_before, end=database_after)
    expected_coordination = dict(before["coordination"][0])
    expected_coordination.pop("leader_heartbeat_expires_at")
    expected_coordination.pop("updated_at")
    assert refreshed == expected_coordination


def test_blocked_barrier_terminalization_records_transition_event() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30)
        is not None
    )
    blocked = repo.mark_blocked(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        work_item_id=item.work_item_id,
        row_payload_json=item.row_payload_json,
        queue_key=None,
        barrier_key="join:1",
        expected_lease_owner="worker-a",
    )
    terminalized = repo.mark_blocked_barrier_terminal(
        barrier_key="join:1",
        token_ids=("token-1",),
        coordination_token=_COORD_TOKEN,
    )

    events = _scheduler_events(engine)
    assert blocked.status is TokenWorkStatus.BLOCKED
    assert terminalized == 1
    assert [event.event_type for event in events] == [
        SchedulerEventType.ENQUEUE.value,
        SchedulerEventType.CLAIM_READY.value,
        SchedulerEventType.MARK_BLOCKED.value,
        SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL.value,
    ]
    assert events[-1].from_status == TokenWorkStatus.BLOCKED.value
    assert events[-1].to_status == TokenWorkStatus.TERMINAL.value
    assert json.loads(events[-1].context_json) == {"barrier_key": "join:1"}


def test_blocked_barrier_pending_sink_handoff_records_state_and_event() -> None:
    from elspeth.contracts.scheduler import BlockedPendingSinkHandoff, SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    assert (
        repo.claim_ready(member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30)
        is not None
    )
    repo.mark_blocked(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        work_item_id=item.work_item_id,
        row_payload_json=item.row_payload_json,
        queue_key=None,
        barrier_key="agg-1",
        expected_lease_owner="worker-a",
    )
    sink_payload = TokenSchedulerRepository.serialize_row_payload(
        PipelineRow({"id": 2}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )

    transitioned = repo.mark_blocked_barrier_pending_sink_many(
        barrier_key="agg-1",
        handoffs={
            "token-1": BlockedPendingSinkHandoff(
                row_payload_json=sink_payload,
                sink_name="sink-a",
                outcome=TerminalOutcome.SUCCESS.value,
                path=TerminalPath.DEFAULT_FLOW.value,
                error_hash=None,
                error_message=None,
            )
        },
        coordination_token=_COORD_TOKEN,
    )

    with engine.connect() as conn:
        row = (
            conn.execute(
                select(
                    token_work_items_table.c.status,
                    token_work_items_table.c.row_payload_json,
                    token_work_items_table.c.pending_sink_name,
                    token_work_items_table.c.pending_outcome,
                    token_work_items_table.c.pending_path,
                ).where(token_work_items_table.c.work_item_id == item.work_item_id)
            )
            .mappings()
            .one()
        )

    events = _scheduler_events(engine)
    assert transitioned == 1
    assert row.status == TokenWorkStatus.PENDING_SINK.value
    assert row.row_payload_json == sink_payload
    assert row.pending_sink_name == "sink-a"
    assert row.pending_outcome == TerminalOutcome.SUCCESS.value
    assert row.pending_path == TerminalPath.DEFAULT_FLOW.value
    assert [event.event_type for event in events] == [
        SchedulerEventType.ENQUEUE.value,
        SchedulerEventType.CLAIM_READY.value,
        SchedulerEventType.MARK_BLOCKED.value,
        SchedulerEventType.MARK_PENDING_SINK.value,
    ]
    assert events[-1].from_status == TokenWorkStatus.BLOCKED.value
    assert events[-1].to_status == TokenWorkStatus.PENDING_SINK.value
    assert json.loads(events[-1].context_json) == {"barrier_key": "agg-1"}


def test_claim_ready_rolls_back_work_item_update_when_scheduler_event_insert_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    original_record_scheduler_event = repo.events.record

    def fail_claim_event(conn, *, event_type, **kwargs):
        if event_type is SchedulerEventType.CLAIM_READY:
            raise LandscapeRecordError("forced scheduler event failure")
        return original_record_scheduler_event(conn, event_type=event_type, **kwargs)

    # The shared SchedulerEventStore instance is the single event-plane seam:
    # every component records through it, so patching it intercepts the
    # lease repository's internal CLAIM_READY write.
    monkeypatch.setattr(repo.events, "record", fail_claim_event)

    with pytest.raises(LandscapeRecordError, match="forced scheduler event failure"):
        repo.claim_ready(member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30)

    with engine.connect() as conn:
        row = conn.execute(
            select(token_work_items_table.c.status, token_work_items_table.c.lease_owner).where(
                token_work_items_table.c.work_item_id == item.work_item_id
            )
        ).one()
    assert row == (TokenWorkStatus.READY.value, None)
    assert [event.event_type for event in _scheduler_events(engine)] == [SchedulerEventType.ENQUEUE.value]


def test_query_repository_lists_scheduler_events_by_token_history() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType
    from elspeth.core.landscape.lineage import explain

    setup = make_recorder_with_run(run_id="run-1", source_node_id="source-0", source_plugin_name="csv")
    db, factory = setup.db, setup.factory
    register_test_node(factory.data_flow, "run-1", "normalize", plugin_name="identity")
    factory.data_flow.create_row_with_token(
        "source-0",
        0,
        {"id": 1},
        row_id="row-1",
        source_row_index=0,
        ingest_sequence=0,
        token_id="token-1",
        coordination_token=leader_coordination_token(factory, "run-1"),
    )
    now = landscape_database_now(db.engine)
    payload = factory.scheduler.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))

    with db.engine.begin() as conn:
        conn.execute(
            insert(run_workers_table).values(
                worker_id="worker-a",
                run_id="run-1",
                role="follower",
                status="active",
                registered_at=now,
                heartbeat_expires_at=now + timedelta(hours=1),
            )
        )
    factory.scheduler.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    factory.scheduler.claim_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        lease_owner="worker-a",
        lease_seconds=30,
    )

    events = factory.query.get_scheduler_events(run_id="run-1", token_id="token-1")
    assert [event.event_type for event in events] == [SchedulerEventType.ENQUEUE, SchedulerEventType.CLAIM_READY]
    assert [event.run_id for event in events] == ["run-1", "run-1"]
    assert [event.token_id for event in events] == ["token-1", "token-1"]
    lineage = explain(factory.query, factory.data_flow, "run-1", token_id="token-1")
    assert lineage is not None
    assert [event.event_type for event in lineage.scheduler_events] == [SchedulerEventType.ENQUEUE, SchedulerEventType.CLAIM_READY]
    db.close()


def test_two_identical_same_second_transitions_are_two_rows_replayed_in_write_order() -> None:
    """Epoch 38 (elspeth-5d66fc5ed1): identity is ``seq``, not a content hash.

    Two content-identical transitions of one work item stamped inside one
    database second used to collide on the ``event_id`` primary key (the hash
    covered ``recorded_at``, whole-second under ADR-047). They are two facts
    and must be two rows, replayed in write order.
    """
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler.events import SchedulerEventStore

    engine = _make_scheduler_engine()
    now = landscape_database_now(engine)
    _insert_scheduler_prerequisites(engine, now=now)
    store = SchedulerEventStore()

    def record_identical_claim(conn: Connection, *, recorded_at: datetime) -> None:
        store.record(
            conn,
            event_type=SchedulerEventType.CLAIM_READY,
            run_id="run-1",
            token_id="token-1",
            work_item_id="work-1",
            node_id="normalize",
            from_status=TokenWorkStatus.READY,
            to_status=TokenWorkStatus.LEASED,
            from_lease_owner=None,
            to_lease_owner="worker-a",
            from_attempt=1,
            to_attempt=1,
            recorded_at=recorded_at,
            to_lease_expires_at=now + timedelta(seconds=30),
            caller_owner="worker-a",
        )

    with engine.begin() as conn:
        record_identical_claim(conn, recorded_at=now)
        record_identical_claim(conn, recorded_at=now)
        # event_id identifies WHAT happened, never when: the same transition a
        # second later is the same content id, distinguished only by seq.
        record_identical_claim(conn, recorded_at=now + timedelta(seconds=1))

    events = _scheduler_events(engine)
    assert len(events) == 3
    assert len({event["event_id"] for event in events}) == 1
    assert events[0]["seq"] < events[1]["seq"] < events[2]["seq"]
    assert [event["recorded_at"] for event in events] == [
        _stored_datetime(now),
        _stored_datetime(now),
        _stored_datetime(now + timedelta(seconds=1)),
    ]


def test_claim_written_after_mark_terminal_in_one_database_second_replays_after_it() -> None:
    """Epoch 38 (elspeth-2d436dd6e8): replay order is ``seq``, never ``recorded_at``.

    A caller-stamped ``mark_terminal`` at S.4 that precedes a database-stamped
    claim at S.000000 replays AFTER the claim under a ``(recorded_at,
    event_id)`` key. Every production reader orders by ``seq`` instead.
    """
    from elspeth.contracts.scheduler import SchedulerEventType

    setup = make_recorder_with_run(run_id="run-1", source_node_id="source-0", source_plugin_name="csv")
    db, factory = setup.db, setup.factory
    register_test_node(factory.data_flow, "run-1", "normalize", plugin_name="identity")
    for index in (1, 2):
        factory.data_flow.create_row_with_token(
            "source-0",
            index - 1,
            {"id": index},
            row_id=f"row-{index}",
            source_row_index=index - 1,
            ingest_sequence=index - 1,
            token_id=f"token-{index}",
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
    seeded_at = landscape_database_now(db.engine)
    with db.engine.begin() as conn:
        conn.execute(
            insert(run_workers_table).values(
                worker_id="worker-a",
                run_id="run-1",
                role="follower",
                status="active",
                registered_at=seeded_at,
                heartbeat_expires_at=seeded_at + timedelta(hours=1),
            )
        )
    payload = factory.scheduler.serialize_row_payload(PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True)))

    def enqueue(token_id: str, row_id: str, ingest_sequence: int) -> None:
        factory.scheduler.enqueue_ready(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
            token_id=token_id,
            row_id=row_id,
            node_id="normalize",
            step_index=1,
            ingest_sequence=ingest_sequence,
            row_payload_json=payload,
        )

    def transitions_inside_one_second(database_now: datetime) -> None:
        enqueue("token-1", "row-1", 0)
        first = factory.scheduler.claim_ready(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30
        )
        assert first is not None and first.token_id == "token-1"
        factory.scheduler.mark_terminal(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
            work_item_id=first.work_item_id,
            expected_lease_owner="worker-a",
        )
        enqueue("token-2", "row-2", 1)
        second = factory.scheduler.claim_ready(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"), lease_owner="worker-a", lease_seconds=30
        )
        assert second is not None and second.token_id == "token-2"

    on_fresh_database_second(db.engine, transitions_inside_one_second)

    expected_replay = [
        ("token-1", SchedulerEventType.ENQUEUE),
        ("token-1", SchedulerEventType.CLAIM_READY),
        ("token-1", SchedulerEventType.MARK_TERMINAL),
        ("token-2", SchedulerEventType.ENQUEUE),
        ("token-2", SchedulerEventType.CLAIM_READY),
    ]
    events = factory.query.get_scheduler_events(run_id="run-1")
    assert [(event.token_id, event.event_type) for event in events] == expected_replay
    assert [event.seq for event in events] == sorted(event.seq for event in events)
    # The same replay order through every production reader: the per-token
    # chunked query reader and the connection-bound export reader.
    by_token = factory.query.get_scheduler_events_for_tokens("run-1", ["token-1", "token-2"])
    assert [(event.token_id, event.event_type) for event in by_token] == expected_replay
    with db.read_only_connection() as conn:
        exported = ConnectionBoundExportReadModel(conn).get_scheduler_events_for_tokens("run-1", ["token-1", "token-2"])
    assert [(event.token_id, event.event_type) for event in exported] == expected_replay
    db.close()


def _invoke_normal_disposition(
    repo: TokenSchedulerRepository,
    *,
    verb: str,
    work_item_id: str,
    payload: str,
    group_loss: GroupLossSpec | None = None,
    expected_lease_owner: str = "worker-b",
    worker_id: str | None = None,
) -> TokenWorkItem:
    group_losses = () if group_loss is None else (group_loss,)
    if verb == "mark_terminal":
        return repo.mark_terminal(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id=expected_lease_owner),
            work_item_id=work_item_id,
            expected_lease_owner=expected_lease_owner,
            group_losses=group_losses,
        )
    if verb == "mark_failed":
        return repo.mark_failed(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id=expected_lease_owner),
            work_item_id=work_item_id,
            expected_lease_owner=expected_lease_owner,
            group_losses=group_losses,
        )
    if verb == "mark_blocked":
        return repo.mark_blocked(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id=expected_lease_owner),
            work_item_id=work_item_id,
            row_payload_json=payload,
            queue_key="queue-a",
            barrier_key=None,
            expected_lease_owner=expected_lease_owner,
        )
    if verb == "mark_pending_sink":
        return repo.mark_pending_sink(
            member_token=WorkerMembershipToken(run_id="run-1", worker_id=expected_lease_owner),
            work_item_id=work_item_id,
            row_payload_json=payload,
            sink_name="replacement-sink",
            outcome=TerminalOutcome.FAILURE.value,
            path=TerminalPath.ON_ERROR_ROUTED.value,
            error_hash=compute_error_hash("replacement error"),
            error_message="replacement error",
            pending_decision=_TRANSFORM_DECISION,
            expected_lease_owner=expected_lease_owner,
            group_losses=group_losses,
        )
    raise AssertionError(f"unknown normal disposition {verb!r}")


def _branch_loss_for(verb: str) -> GroupLossSpec:
    return GroupLossSpec(
        closer_name="merge",
        group_id="fg-1",
        member_key="left",
        token_id="token-1",
        reason=verb,
    )


def _disposition_state_snapshot(
    engine: Tier1Engine, *, work_item_id: str
) -> tuple[dict[str, object], dict[str, object], list[dict[str, object]], list[dict[str, object]]]:
    from elspeth.core.landscape.schema import scheduler_events_table

    with engine.connect() as conn:
        work_item = dict(
            conn.execute(select(token_work_items_table).where(token_work_items_table.c.work_item_id == work_item_id)).mappings().one()
        )
        coordination = dict(conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == "run-1")).mappings().one())
        events = [
            dict(row)
            for row in conn.execute(
                select(scheduler_events_table).where(scheduler_events_table.c.run_id == "run-1").order_by(_RECORDING_ORDER)
            )
            .mappings()
            .all()
        ]
        branch_losses = [
            dict(row) for row in conn.execute(select(group_losses_table).order_by(group_losses_table.c.loss_id)).mappings().all()
        ]
    return work_item, coordination, events, branch_losses


def _scheduler_terminalization_state_snapshot(
    engine: Tier1Engine,
) -> dict[str, list[dict[str, object]]]:
    """Capture the complete state that TS-11--14 and F-08 may mutate."""
    from elspeth.core.landscape.schema import scheduler_events_table

    with engine.connect() as conn:
        work_items = [
            dict(row)
            for row in conn.execute(select(token_work_items_table).order_by(token_work_items_table.c.work_item_id)).mappings().all()
        ]
        outcomes = [
            dict(row) for row in conn.execute(select(token_outcomes_table).order_by(token_outcomes_table.c.outcome_id)).mappings().all()
        ]
        events = [dict(row) for row in conn.execute(select(scheduler_events_table).order_by(_RECORDING_ORDER)).mappings().all()]
        coordination = [
            dict(row) for row in conn.execute(select(run_coordination_table).order_by(run_coordination_table.c.run_id)).mappings().all()
        ]
    return {
        "work_items": work_items,
        "outcomes": outcomes,
        "events": events,
        "coordination": coordination,
    }


def _fail_scheduler_event(
    monkeypatch: pytest.MonkeyPatch,
    *,
    repo: TokenSchedulerRepository,
    event_type: SchedulerEventType,
    occurrence: int = 1,
) -> None:
    """Fail at the shared scheduler-event insertion boundary."""
    original_record_scheduler_event = repo.events.record
    matching_calls = 0

    def fail_selected_event(conn, *, event_type: SchedulerEventType, **kwargs: object):
        nonlocal matching_calls
        if event_type is event_type_to_fail:
            matching_calls += 1
            if matching_calls == occurrence:
                raise LandscapeRecordError("forced scheduler event failure")
        return original_record_scheduler_event(conn, event_type=event_type, **kwargs)

    original_many = repo.events.record_many

    def fail_selected_batch(conn, *, records):
        nonlocal matching_calls
        prefix = []
        for record in records:
            if record.event_type is event_type_to_fail:
                matching_calls += 1
                if matching_calls == occurrence:
                    if prefix:
                        original_many(conn, records=prefix)
                    raise LandscapeRecordError("forced scheduler event failure")
            prefix.append(record)
        original_many(conn, records=records)

    monkeypatch.setattr(repo.events, "record_many", fail_selected_batch)
    event_type_to_fail = event_type
    monkeypatch.setattr(repo.events, "record", fail_selected_event)


def _make_scheduler_engine() -> Tier1Engine:
    from sqlalchemy import create_engine

    engine = create_engine("sqlite:///:memory:", echo=False)
    LandscapeDB._configure_sqlite(engine)
    LandscapeDB._verify_sqlite_pragmas(engine, "sqlite:///:memory:")
    metadata.create_all(engine)
    return Tier1Engine(engine)


def _insert_scheduler_prerequisites(engine: Tier1Engine, *, now: datetime, leader_worker_id: str = "worker-b") -> str:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    row_payload_json = TokenSchedulerRepository.serialize_row_payload(
        PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )
    with engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id="run-1",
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
                run_id="run-1",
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
                run_id="run-1",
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
        conn.execute(
            insert(rows_table).values(
                row_id="row-1",
                run_id="run-1",
                source_node_id="source-0",
                row_index=0,
                source_row_index=0,
                ingest_sequence=0,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256("hash-row-1"),
                created_at=now,
            )
        )
        conn.execute(
            insert(tokens_table).values(
                token_id="token-1",
                row_id="row-1",
                run_id="run-1",
                created_at=now,
            )
        )
        # Epoch-1 coordination seat for mark_pending_sink_terminal* and
        # terminalize_pending_sinks_with_terminal_outcomes (slice-4 REQUIRED).
        conn.execute(
            insert(run_coordination_table).values(
                run_id="run-1",
                leader_worker_id=leader_worker_id,
                leader_epoch=1,
                leader_heartbeat_expires_at=now + timedelta(hours=1),
                updated_at=now,
            )
        )
        for worker_id in ("worker-a", "worker-b", "stale-worker", "reaper"):
            conn.execute(
                insert(run_workers_table).values(
                    worker_id=worker_id,
                    run_id="run-1",
                    role="leader" if worker_id == leader_worker_id else "follower",
                    entry_point="run" if worker_id == leader_worker_id else "join",
                    status="active",
                    registered_at=now,
                    heartbeat_expires_at=now + timedelta(hours=1),
                )
            )
    return row_payload_json


def _insert_foreign_scheduler_prerequisites(engine: Tier1Engine, *, now: datetime) -> str:
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    row_payload_json = TokenSchedulerRepository.serialize_row_payload(
        PipelineRow({"id": 2}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )
    with engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id="run-foreign",
                started_at=now,
                config_hash=fake_sha256("config-foreign"),
                settings_json="{}",
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="v1",
                status="running",
                openrouter_catalog_sha256="1" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        for node_id, node_type, plugin_name in (
            ("source-0", NodeType.SOURCE, "csv"),
            ("normalize", NodeType.TRANSFORM, "identity"),
        ):
            conn.execute(
                insert(nodes_table).values(
                    run_id="run-foreign",
                    node_id=node_id,
                    plugin_name=plugin_name,
                    node_type=node_type.value,
                    plugin_version="1.0",
                    determinism="deterministic",
                    config_hash=fake_sha256("config-foreign"),
                    config_json="{}",
                    registered_at=now,
                )
            )
        conn.execute(
            insert(rows_table).values(
                row_id="row-foreign",
                run_id="run-foreign",
                source_node_id="source-0",
                row_index=0,
                source_row_index=0,
                ingest_sequence=0,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256("hash-row-foreign"),
                created_at=now,
            )
        )
        conn.execute(
            insert(tokens_table).values(
                token_id="token-foreign",
                row_id="row-foreign",
                run_id="run-foreign",
                created_at=now,
            )
        )
        conn.execute(
            insert(run_coordination_table).values(
                run_id="run-foreign",
                leader_worker_id="foreign-leader",
                leader_epoch=1,
                leader_heartbeat_expires_at=now + timedelta(hours=1),
                updated_at=now,
            )
        )
        conn.execute(
            insert(run_workers_table).values(
                worker_id="foreign-leader",
                run_id="run-foreign",
                role="leader",
                entry_point="run",
                status="active",
                registered_at=now,
                heartbeat_expires_at=now + timedelta(hours=1),
            )
        )
    return row_payload_json


def _insert_second_scheduler_token(engine: Tier1Engine, *, now: datetime) -> None:
    with engine.begin() as conn:
        conn.execute(
            insert(rows_table).values(
                row_id="row-2",
                run_id="run-1",
                source_node_id="source-0",
                row_index=1,
                source_row_index=1,
                ingest_sequence=1,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256("hash-row-2"),
                created_at=now,
            )
        )
        conn.execute(
            insert(tokens_table).values(
                token_id="token-2",
                row_id="row-2",
                run_id="run-1",
                created_at=now,
            )
        )


def _insert_terminal_outcome(
    engine: Tier1Engine,
    *,
    token_id: str,
    now: datetime,
    run_id: str = "run-1",
) -> None:
    with engine.begin() as conn:
        conn.execute(
            insert(token_outcomes_table).values(
                outcome_id=f"out-{token_id}",
                run_id=run_id,
                token_id=token_id,
                outcome=TerminalOutcome.SUCCESS.value,
                path=TerminalPath.DEFAULT_FLOW.value,
                completed=1,
                recorded_at=now,
                sink_name="sink-a",
            )
        )


def _make_pending_sink(
    repo,
    *,
    run_id: str,
    token_id: str,
    row_id: str,
    payload: str,
    ingest_sequence: int = 0,
):
    member = WorkerMembershipToken(run_id=run_id, worker_id="worker-a" if run_id == "run-1" else "foreign-leader")
    item = repo.enqueue_ready(
        member_token=member,
        token_id=token_id,
        row_id=row_id,
        node_id="normalize",
        step_index=1,
        ingest_sequence=ingest_sequence,
        row_payload_json=payload,
    )
    assert repo.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=30) is not None
    repo.mark_pending_sink(
        member_token=member,
        work_item_id=item.work_item_id,
        row_payload_json=payload,
        sink_name="sink-a",
        outcome="success",
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner=member.worker_id,
    )
    return item


def _make_transform_lease(repo, *, payload: str):
    item = repo.enqueue_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-a"),
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=payload,
    )
    claimed = repo.claim_ready(
        member_token=WorkerMembershipToken(run_id="run-1", worker_id="worker-b"),
        lease_owner="worker-b",
        lease_seconds=30,
    )
    assert claimed is not None
    assert claimed.pending_sink_name is None
    return item


def _scheduler_events(engine: Tier1Engine):
    from elspeth.core.landscape.schema import scheduler_events_table

    with engine.connect() as conn:
        return (
            conn.execute(select(scheduler_events_table).where(scheduler_events_table.c.run_id == "run-1").order_by(_RECORDING_ORDER))
            .mappings()
            .all()
        )


def _stored_datetime(value: datetime) -> datetime:
    """SQLite's DateTime adapter returns raw row-mapping timestamps without tzinfo."""
    return value.replace(tzinfo=None)


def _insert_raw_recovery_event(
    engine: Tier1Engine,
    *,
    event_id: str,
    work_item_id: str,
    context_json: str,
    now: datetime,
) -> None:
    """Insert a RECOVER_EXPIRED_LEASE audit row directly, bypassing the store's writer."""
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.schema import scheduler_events_table

    with engine.begin() as conn:
        conn.execute(
            insert(scheduler_events_table).values(
                event_id=event_id,
                run_id="run-1",
                token_id="token-1",
                work_item_id=work_item_id,
                node_id=None,
                event_type=SchedulerEventType.RECOVER_EXPIRED_LEASE.value,
                from_status=None,
                to_status=TokenWorkStatus.READY.value,
                from_lease_owner=None,
                to_lease_owner=None,
                from_lease_expires_at=None,
                to_lease_expires_at=None,
                from_attempt=None,
                to_attempt=1,
                recorded_at=now,
                caller_owner=None,
                context_json=context_json,
            )
        )


def test_scheduler_event_store_wraps_database_rejection_as_landscape_record_error() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler.events import SchedulerEventStore

    class _RejectingConn:
        def execute(self, statement: object) -> object:
            raise OperationalError("INSERT INTO scheduler_events", {}, Exception("disk I/O error"))

    store = SchedulerEventStore()
    with pytest.raises(LandscapeRecordError, match="database rejected audit write: OperationalError"):
        store.record(
            cast(Connection, _RejectingConn()),
            event_type=SchedulerEventType.RECOVER_EXPIRED_LEASE,
            image_hash="a" * 64,
            run_id="run-1",
            token_id="token-1",
            work_item_id="work-1",
            node_id=None,
            from_status=None,
            to_status=TokenWorkStatus.READY,
            from_lease_owner=None,
            to_lease_owner=None,
            from_attempt=None,
            to_attempt=0,
            recorded_at=datetime.now(UTC),
        )


def test_scheduler_event_store_rejects_unexpected_returned_identity() -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler.events import SchedulerEventStore

    class _WrongIdentityConn:
        def execute(self, statement: object) -> SimpleNamespace:
            # The writer RETURNs the epoch-38 ``seq``; a non-integer (or a
            # bool, which is an int subclass) is not a row identity.
            return SimpleNamespace(scalar_one=lambda: True)

    store = SchedulerEventStore()
    with pytest.raises(LandscapeRecordError, match="returned unexpected seq=True"):
        store.record(
            cast(Connection, _WrongIdentityConn()),
            event_type=SchedulerEventType.RECOVER_EXPIRED_LEASE,
            image_hash="a" * 64,
            run_id="run-1",
            token_id="token-1",
            work_item_id="work-1",
            node_id=None,
            from_status=None,
            to_status=TokenWorkStatus.READY,
            from_lease_owner=None,
            to_lease_owner=None,
            from_attempt=None,
            to_attempt=0,
            recorded_at=datetime.now(UTC),
        )


def test_recovery_event_reader_rejects_unparseable_context_json() -> None:
    from elspeth.core.landscape.scheduler.events import SchedulerEventStore

    engine = _make_scheduler_engine()
    now = landscape_database_now(engine)
    _insert_scheduler_prerequisites(engine, now=now)
    _insert_raw_recovery_event(engine, event_id="evt-corrupt-parse", work_item_id="w-old", context_json="{not json", now=now)

    with engine.connect() as conn, pytest.raises(AuditIntegrityError, match="Corrupt scheduler recovery event context_json"):
        SchedulerEventStore.recovery_event_for_previous_work_item(conn, run_id="run-1", previous_work_item_id="w-old")


def test_recovery_event_reader_rejects_non_object_context_json() -> None:
    from elspeth.core.landscape.scheduler.events import SchedulerEventStore

    engine = _make_scheduler_engine()
    now = landscape_database_now(engine)
    _insert_scheduler_prerequisites(engine, now=now)
    _insert_raw_recovery_event(
        engine, event_id="evt-corrupt-shape", work_item_id="w-old", context_json='["previous_work_item_id"]', now=now
    )

    with engine.connect() as conn, pytest.raises(AuditIntegrityError, match="expected object, got list"):
        SchedulerEventStore.recovery_event_for_previous_work_item(conn, run_id="run-1", previous_work_item_id="w-old")


def test_recovery_event_reader_rejects_non_string_previous_work_item_id() -> None:
    from elspeth.core.landscape.scheduler.events import SchedulerEventStore

    engine = _make_scheduler_engine()
    now = landscape_database_now(engine)
    _insert_scheduler_prerequisites(engine, now=now)
    _insert_raw_recovery_event(
        engine, event_id="evt-corrupt-type", work_item_id="w-old", context_json='{"previous_work_item_id": 42}', now=now
    )

    with engine.connect() as conn, pytest.raises(AuditIntegrityError, match="previous_work_item_id must be str, got int"):
        SchedulerEventStore.recovery_event_for_previous_work_item(conn, run_id="run-1", previous_work_item_id="w-old")


def test_recovery_event_reader_skips_unrelated_events_and_returns_none() -> None:
    from elspeth.core.landscape.scheduler.events import SchedulerEventStore

    engine = _make_scheduler_engine()
    now = landscape_database_now(engine)
    _insert_scheduler_prerequisites(engine, now=now)
    _insert_raw_recovery_event(engine, event_id="evt-no-context-key", work_item_id="w-old", context_json='{"unrelated": true}', now=now)
    _insert_raw_recovery_event(
        engine, event_id="evt-other-item", work_item_id="w-old", context_json='{"previous_work_item_id": "w-different"}', now=now
    )

    with engine.connect() as conn:
        result = SchedulerEventStore.recovery_event_for_previous_work_item(conn, run_id="run-1", previous_work_item_id="w-old")
    assert result is None
