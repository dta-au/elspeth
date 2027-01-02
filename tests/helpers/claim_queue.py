"""Waiting work items in bulk, for tests of the order and the cost of a claim."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from sqlalchemy import event, insert

from elspeth.contracts.enums import FrameKind, TerminalOutcome, TerminalPath
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.scheduler import GroupLossRepository
from elspeth.core.landscape.scheduler.events import SchedulerEventRecord, SchedulerEventStore
from elspeth.core.landscape.scheduler.work_items import ready_work_item_values
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import group_losses_table, group_records_table, rows_table, token_work_items_table, tokens_table
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import RecorderSetup, landscape_database_now, recorded_read_ordinal, register_test_node

CLAIM_INDEX = {TokenWorkStatus.READY: "ix_token_work_items_ready", TokenWorkStatus.PENDING_SINK: "ix_token_work_items_pending_sink"}

_NODE = "transform-claim-order"
_PENDING_SINK = {
    "status": TokenWorkStatus.PENDING_SINK.value,
    "pending_sink_name": "default",
    "pending_outcome": TerminalOutcome.SUCCESS.value,
    "pending_path": TerminalPath.DEFAULT_FLOW.value,
}


def _park_event(item: dict[str, Any], recorded_at: datetime) -> SchedulerEventRecord:
    return SchedulerEventRecord(
        event_type=SchedulerEventType.MARK_PENDING_SINK,
        run_id=item["run_id"],
        token_id=item["token_id"],
        work_item_id=item["work_item_id"],
        node_id=item["node_id"],
        from_status=None,
        to_status=TokenWorkStatus.PENDING_SINK,
        from_lease_owner=None,
        to_lease_owner=None,
        from_attempt=None,
        to_attempt=item["attempt"],
        recorded_at=recorded_at,
    )


def seed_waiting_items(
    setup: RecorderSetup, *, count: int, status: TokenWorkStatus, first_available_later: bool = False, adopted: int = 0, start: int = 0
) -> list[str]:
    """Insert ``count`` waiting items, last one first, and return their ids in claim order.

    BLOCKED items are held at one of two barriers and return in the order of
    the intake. Their first ``adopted`` are adopted by the present leader.
    ``start``, a multiple of 8, numbers them after items seeded before.

    Eight items share a row and four a step. The insertion below is
    last to first, so stable sorting keeps that order within each tie.
    """
    if start == 0:
        register_test_node(setup.data_flow, setup.run_id, _NODE)
    now = landscape_database_now(setup.db.engine)
    payload = TokenSchedulerRepository.serialize_row_payload(
        PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )
    rows, tokens, items = [], [], []
    for number in range(start, start + count):
        row, step, twin = number // 8, number % 8 // 4, number % 4 // 2
        created: datetime = now - timedelta(seconds=10 + number // 8 + twin)
        if number % 8 == 0:
            rows.append(
                {
                    "row_id": f"row-{row}",
                    "run_id": setup.run_id,
                    "source_node_id": setup.source_node_id,
                    "row_index": row,
                    "source_row_index": row,
                    "ingest_sequence": row,
                    "source_read_ordinal": recorded_read_ordinal(),
                    "source_data_hash": fake_sha256(f"row-{row}"),
                    "created_at": now,
                }
            )
        tokens.append({"token_id": f"token-{number}", "row_id": f"row-{row}", "run_id": setup.run_id, "created_at": now})
        values = ready_work_item_values(
            run_id=setup.run_id,
            token_id=f"token-{number}",
            row_id=f"row-{row}",
            node_id=_NODE,
            step_index=step + 1,
            ingest_sequence=row,
            row_payload_json=payload,
            available_at=created,
            attempt=1,
            queue_key=None,
            barrier_key=None,
            on_success_sink=None,
            join_group_id=None,
            lineage_path=(),
            coalesce_node_id=None,
            coalesce_name=None,
        )
        match status:
            case TokenWorkStatus.PENDING_SINK:
                values |= _PENDING_SINK
            case TokenWorkStatus.BLOCKED:
                held = {"status": status.value, "barrier_key": f"barrier-{number % 2}", "barrier_blocked_at": now}
                values |= held | {"barrier_adopted_epoch": None}
        items.append(values)
    insert_order = items[::-1]
    if status is TokenWorkStatus.BLOCKED:
        order = sorted(insert_order, key=lambda item: (item["barrier_key"], item["ingest_sequence"], item["step_index"]))
        for item in order[:adopted]:
            item["barrier_adopted_epoch"] = setup.coordination_token.leader_epoch
    else:
        order = sorted(insert_order, key=lambda item: (item["ingest_sequence"], item["step_index"]))
    if first_available_later:
        order[0]["available_at"] = now + timedelta(hours=1)
    with setup.db.engine.begin() as conn:
        conn.execute(insert(rows_table), rows)
        conn.execute(insert(tokens_table), tokens)
        conn.execute(insert(token_work_items_table), insert_order)
        if status is TokenWorkStatus.PENDING_SINK:
            SchedulerEventStore().record_many(conn, records=[_park_event(item, now) for item in items])
    return [str(item["work_item_id"]) for item in order]


def claimer(setup: RecorderSetup, status: TokenWorkStatus) -> Callable[[], TokenWorkItem | None]:
    """The claim that serves items of this status."""
    leader = setup.coordination_token
    scheduler = setup.factory.scheduler
    if status is TokenWorkStatus.PENDING_SINK:
        return lambda: scheduler.claim_pending_sink(coordination_token=leader, lease_owner=leader.worker_id, lease_seconds=300)
    return lambda: scheduler.claim_ready(member_token=leader.membership, lease_owner=leader.worker_id, lease_seconds=300)


def _plan(setup: RecorderSetup, call: Callable[[], object], part: str, explain: str, *, generic: bool) -> str:
    """Run ``call`` and return the database's plan for its one statement that contains ``part``.

    ``generic`` prepares the statement as the PostgreSQL driver does after some
    repeats and plans it without its values.
    """
    sent: list[tuple[str, Any]] = []

    def capture(_conn: object, _cursor: object, statement: str, parameters: object, _context: object, _many: bool) -> None:
        if part in statement:
            sent.append((statement, parameters))

    event.listen(setup.db.engine, "before_cursor_execute", capture)
    try:
        assert call()
    finally:
        event.remove(setup.db.engine, "before_cursor_execute", capture)
    [(statement, parameters)] = sent
    with setup.db.engine.connect() as conn:
        if not generic:
            return "\n".join(" ".join(map(str, row)) for row in conn.exec_driver_sql(f"{explain} {statement}", parameters))
        names = re.findall(r"%\((\w+)\)s", statement)
        for number, name in enumerate(names, start=1):
            statement = statement.replace(f"%({name})s", f"${number}", 1)
        values = ", ".join(f"'{parameters[name]}'" for name in names)
        conn.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
        conn.exec_driver_sql(f"PREPARE planned AS {statement}")
        plan = "\n".join(str(row[0]) for row in conn.exec_driver_sql(f"{explain} EXECUTE planned({values})"))
        conn.exec_driver_sql("DEALLOCATE planned")
    assert re.search(r"\$\d", plan), f"not a generic plan:\n{plan}"
    return plan


def candidate_plan(setup: RecorderSetup, status: TokenWorkStatus, explain: str, *, generic: bool = False) -> str:
    """The plan of the statement with which a claim chooses its item."""
    part = "ORDER BY token_work_items.ingest_sequence, token_work_items.step_index"
    return _plan(setup, claimer(setup, status), part, explain, generic=generic)


def seed_group_losses(setup: RecorderSetup, *, adopted: int, waiting: int) -> list[str]:
    """Insert losses of one-member groups; return the ids of the waiting ones in the order of their replay.

    The adopted ones come first and last in that order, the waiting ones in
    between, inserted last one first and in pairs recorded at one moment.
    """
    leader, now = setup.coordination_token, landscape_database_now(setup.db.engine)
    count = adopted + waiting
    row, _ = setup.data_flow.create_row_with_token(
        setup.source_node_id, 0, {"id": 0}, source_row_index=0, ingest_sequence=0, coordination_token=leader
    )
    losses = []
    for number in range(count):
        held = adopted // 2 <= number < adopted // 2 + waiting
        token_id = "token-adopted" if not held else f"token-{number}"
        if held or number == 0:
            frame = LineageFrame(kind=FrameKind.FORK, group_id=f"group-{number}", member_key="left")
            setup.data_flow.create_token(row_id=row.row_id, token_id=token_id, lineage_path=(frame,), coordination_token=leader)
        losses.append(
            {
                "loss_id": f"loss-{number:06d}",
                "run_id": setup.run_id,
                "closer_name": "join",
                "group_id": f"group-{number}",
                "member_key": "left",
                "token_id": token_id,
                "reason": "quarantined",
                "recorded_by": leader.worker_id,
                "recorded_at": now + timedelta(seconds=number // 2),
                "adopted_epoch": None if held else leader.leader_epoch,
            }
        )
    with setup.db.engine.begin() as conn:
        conn.execute(insert(group_losses_table), losses[::-1])
    return [str(loss["loss_id"]) for loss in losses if loss["adopted_epoch"] is None]


def replay_losses(setup: RecorderSetup) -> list[str]:
    """Read the losses that the leader still has to replay, checked as the leader checks them."""
    ledger = GroupLossRepository(setup.db.engine)
    found = ledger.list_group_losses(run_id=setup.run_id, verify_lineage=True, frame_kind=FrameKind.FORK, unadopted_only=True)
    return [loss.loss_id for loss in found]


def replay_plan(setup: RecorderSetup, explain: str, *, generic: bool = False) -> str:
    """The plan of the statement with which the leader finds the losses to replay."""
    return _plan(setup, partial(replay_losses, setup), "ORDER BY group_losses.recorded_at", explain, generic=generic)


def intake_plan(setup: RecorderSetup, explain: str, *, generic: bool = False) -> str:
    """The plan of the statement with which an intake pass finds the rows to adopt."""
    scan = partial(setup.factory.scheduler.list_pending_blocked_barrier_items, run_id=setup.run_id)
    return _plan(setup, scan, "ORDER BY token_work_items.barrier_key", explain, generic=generic)


def seed_expand_groups(setup: RecorderSetup, *, with_members: int, empty: int) -> list[str]:
    """Insert open groups, each with an opener of its own; return the ids of those without members.

    Only their openers have a node state, at the node ``_NODE``.
    """
    register_test_node(setup.data_flow, setup.run_id, _NODE)
    leader, now = setup.coordination_token, landscape_database_now(setup.db.engine)
    row, _ = setup.data_flow.create_row_with_token(
        setup.source_node_id, 0, {"id": 0}, source_row_index=0, ingest_sequence=0, coordination_token=leader
    )
    owner = {"run_id": setup.run_id, "created_at": now}
    tokens, groups = [], []
    for number in range(with_members + empty):
        tokens.append(owner | {"token_id": f"opener-{number}", "row_id": row.row_id})
        group = {"group_id": f"group-{number:06d}", "kind": FrameKind.EXPAND.value, "opener_token_id": f"opener-{number}"}
        groups.append(owner | group | {"member_count": 1 if number < with_members else 0})
    with setup.db.engine.begin() as conn:
        conn.execute(insert(tokens_table), tokens)
        conn.execute(insert(group_records_table), groups)
    for number in range(with_members, with_members + empty):
        setup.factory.execution.begin_node_state(f"opener-{number}", _NODE, 1, {"id": number}, member_token=leader.membership)
    return [str(group["group_id"]) for group in groups[with_members:]]


def empty_groups(setup: RecorderSetup) -> list[str]:
    """The empty groups that still owe a verdict, as the leader's intake pass finds them."""
    found = setup.factory.barrier_restore.pending_empty_expansion_groups(run_id=setup.run_id, opener_node_ids=[_NODE])
    return sorted(group_id for group_id, _opener in found)


def empty_groups_plan(setup: RecorderSetup, explain: str, *, generic: bool = False) -> str:
    """The plan of the statement with which an intake pass finds the empty groups."""
    return _plan(setup, partial(empty_groups, setup), "group_records.closes_group_id IS NULL", explain, generic=generic)
