"""The scheduler parks the producer's exact decision alongside the failure."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.hashing import canonical_json_loads
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef, pending_decision_context
from elspeth.contracts.scheduler import BlockedPendingSinkHandoff, SchedulerEventType
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.scheduler.work_items import _validate_replay, item_from_mapping
from elspeth.core.landscape.schema import scheduler_events_table, token_work_items_table
from tests.unit.core.landscape.test_scheduler_payload_publication import _block, _child, _enqueue, _pending, _Run, scheduler_run

_MESSAGE = '{"reason":"deliberate_failure"}'
_HASH = sha256(_MESSAGE.encode()).hexdigest()[:16]


def _check_park(run: _Run, token_id: str, decision: PendingDecisionRef, context: dict[str, object]) -> dict[str, object]:
    events = scheduler_events_table.c
    with run.store.db.read_only_connection() as conn:
        row = conn.execute(select(token_work_items_table).where(token_work_items_table.c.token_id == token_id)).mappings().one()
        item = item_from_mapping(row)
        assert item.pending_decision == decision
        assert (item.pending_error_message, item.pending_error_hash) == (_MESSAGE, _HASH)
        recorded = conn.execute(
            select(events.context_json).where(
                events.work_item_id == item.work_item_id,
                events.event_type == SchedulerEventType.MARK_PENDING_SINK.value,
            )
        ).scalar_one()
    expected = pending_decision_context(
        context,
        pending_decision=decision,
        sink_name="sink",
        outcome="failure",
        path="on_error_routed",
        error_hash=_HASH,
        error_message=_MESSAGE,
    )
    actual = canonical_json_loads(recorded)
    assert actual == expected
    assert set(actual) == {*context, "pending_decision_sha256"}
    return dict(row)


@pytest.mark.parametrize("children", [False, True])
def test_claimed_failure_retains_reference_and_rejects_replay_substitution(tmp_path: Path, children: bool) -> None:
    with scheduler_run(f"sqlite:///{tmp_path / 'scheduler.db'}", tmp_path) as run:
        claimed = _enqueue(run.scheduler, run.member, claimed=True)
        decision = PendingDecisionRef(PendingDecisionKind.TRANSFORM_ERROR, "1" * 32, "2" * 32)
        if children:
            parked, (child,) = run.scheduler.mark_pending_sink_with_ready_children(
                member_token=run.member,
                work_item_id=claimed.work_item_id,
                expected_lease_owner=run.member.worker_id,
                emitted_ready=(_child(),),
                row_payload_json=claimed.row_payload_json,
                sink_name="sink",
                outcome="failure",
                path="on_error_routed",
                error_hash=_HASH,
                error_message=_MESSAGE,
                pending_decision=decision,
            )
            assert child.pending_decision is None
        else:
            parked = run.scheduler.mark_pending_sink(
                member_token=run.member,
                work_item_id=claimed.work_item_id,
                expected_lease_owner=run.member.worker_id,
                row_payload_json=claimed.row_payload_json,
                sink_name="sink",
                outcome="failure",
                path="on_error_routed",
                error_hash=_HASH,
                error_message=_MESSAGE,
                pending_decision=decision,
            )
        assert parked.pending_decision == decision
        image = _check_park(run, claimed.token_id, decision, {})
        _validate_replay(image, image, operation="park")
        for field in ("pending_decision_kind", "pending_decision_ref", "pending_decision_state_id"):
            with pytest.raises(LandscapeRecordError, match=field):
                _validate_replay(image, {**image, field: None}, operation="park")


def test_barrier_parks_each_decision_without_sharing_event_context(tmp_path: Path) -> None:
    with scheduler_run(f"sqlite:///{tmp_path / 'scheduler.db'}", tmp_path) as run:
        _block(run)
        decisions = (
            PendingDecisionRef(PendingDecisionKind.BATCH, "batch-0"),
            PendingDecisionRef(PendingDecisionKind.BATCH, "batch-1"),
        )
        run.scheduler.complete_barrier(
            coordination_token=run.leader,
            barrier_key="batch",
            consumed_token_ids=(),
            emitted_pending_sink=tuple(
                replace(
                    _pending(index),
                    outcome="failure",
                    path="on_error_routed",
                    error_hash=_HASH,
                    error_message=_MESSAGE,
                    pending_decision=decision,
                )
                for index, decision in enumerate(decisions)
            ),
            emitted_ready=(),
            pending_sink_lease_owner=run.member.worker_id,
        )
        for index, decision in enumerate(decisions):
            _check_park(run, f"token-{index}", decision, {"barrier_key": "batch", "consumed_count": 0})


def test_blocked_handoff_forwards_decision(tmp_path: Path) -> None:
    with scheduler_run(f"sqlite:///{tmp_path / 'scheduler.db'}", tmp_path) as run:
        item = _block(run)
        decision = PendingDecisionRef(PendingDecisionKind.BATCH, "batch-0")
        handoff = BlockedPendingSinkHandoff(
            row_payload_json=_pending(0).row_payload_json,
            sink_name="sink",
            outcome="failure",
            path="on_error_routed",
            error_hash=_HASH,
            error_message=_MESSAGE,
            pending_decision=decision,
        )
        run.scheduler.mark_blocked_barrier_pending_sink_many(
            coordination_token=run.leader,
            barrier_key="batch",
            handoffs={item.token_id: handoff},
            pending_sink_lease_owner=run.member.worker_id,
        )
        _check_park(run, item.token_id, decision, {"barrier_key": "batch"})
