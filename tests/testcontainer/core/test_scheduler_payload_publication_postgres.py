"""Exercise the scheduler's payload and item fences together on PostgreSQL."""

from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import RowMapping, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_scheduler_payload_publication import _child, _enqueue, _image, _payload, _records, scheduler_run

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
from elspeth.core.landscape.scheduler.payloads import PreparedImage, SchedulerPayloads
from elspeth.core.landscape.schema import scheduler_events_table, token_work_items_table

pytestmark = pytest.mark.testcontainer


def test_postgresql_scheduler_retry_rotation_and_barrier_handoff(tmp_path: Path) -> None:
    with postgres_test_target(driver="psycopg") as url, scheduler_run(url, tmp_path) as run:
        leader, member = run.leader, run.member
        owner = member.worker_id
        before = _records(run)
        item = _enqueue(run.scheduler, member, claimed=True)
        original = _records(run)
        assert original == before | _image(run, item.work_item_id, accepted=True)
        assert _enqueue(run.cold_scheduler(), member, claimed=True) == item
        assert _records(run) == original
        run.scheduler.mark_failed(member_token=member, work_item_id=item.work_item_id, expected_lease_owner=owner)
        assert run.cold_scheduler().leases.requeue_undecided_failed_work(coordination_token=leader) == 1
        retry = run.cold_scheduler().claim_ready(member_token=member, lease_owner=owner, lease_seconds=60)
        assert retry is not None and retry.attempt == 2
        expected = original | _image(run, retry.work_item_id, accepted=True)
        blocked = run.scheduler.mark_blocked(
            member_token=member,
            work_item_id=retry.work_item_id,
            expected_lease_owner=owner,
            queue_key=None,
            barrier_key="batch",
            row_payload_json=_payload(),
        )
        expected |= _image(run, blocked.work_item_id, accepted=True)
        assert run.cold_scheduler().list_pending_blocked_barrier_items(run_id=member.run_id) == [blocked]
        assert (
            run.scheduler.complete_barrier(
                coordination_token=leader,
                barrier_key="batch",
                consumed_token_ids=(blocked.token_id,),
                emitted_ready=(_child(),),
                emitted_pending_sink=(),
            )
            == 1
        )
        current = _records(run)
        with run.store.db.read_only_connection() as conn:
            child = conn.execute(
                select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.token_id == "token-1")
            ).scalar_one()
        assert current == expected | _image(run, child, accepted=True)

        items = token_work_items_table
        scheduler = run.cold_scheduler()
        prepare = scheduler.leases._prepare_candidate

        def change_after_prepare(
            payloads: SchedulerPayloads, *, run_id: str, status: TokenWorkStatus
        ) -> tuple[RowMapping | None, PreparedImage | None]:
            candidate, proof = prepare(payloads, run_id=run_id, status=status)
            assert candidate is not None and proof is not None
            with run.store.db.write_connection() as conn:
                conn.execute(items.update().where(items.c.token_id == "token-1").values(row_payload_json=_payload() + " "))
            return candidate, proof

        with (
            patch.object(scheduler.leases, "_prepare_candidate", side_effect=change_after_prepare),
            pytest.raises(AuditIntegrityError, match="Scheduler image differs from its recorded transition"),
        ):
            scheduler.claim_ready(member_token=member, lease_owner=owner, lease_seconds=60)
        with run.store.db.read_only_connection() as conn:
            assert conn.execute(select(items.c.status).where(items.c.token_id == "token-1")).scalar_one() == TokenWorkStatus.READY.value
            events = scheduler_events_table.c
            assert (
                conn.scalar(
                    select(events.seq).where(events.token_id == "token-1", events.event_type == SchedulerEventType.CLAIM_READY.value)
                )
                is None
            )
        assert _records(run) == current
