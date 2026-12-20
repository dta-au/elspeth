"""Exercise the scheduler's payload and item fences together on PostgreSQL."""

from pathlib import Path

import pytest
from sqlalchemy import select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_scheduler_payload_publication import _REF, _ROLE, _child, _enqueue, _payload, _records, scheduler_run

from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.schema import token_work_items_table
from elspeth.core.payload_ledger.publication import PayloadPublicationDiscrepancy

pytestmark = pytest.mark.testcontainer


def test_postgresql_scheduler_retry_rotation_and_barrier_handoff(tmp_path: Path) -> None:
    with postgres_test_target(driver="psycopg") as url, scheduler_run(url, tmp_path) as run:
        leader, member = run.leader, run.member
        owner = member.worker_id
        item = _enqueue(run.scheduler, member, claimed=True)
        original = _records(run)
        assert len(original) == 1 and original[0][:4] == (item.work_item_id, _ROLE, _REF, True)
        assert _enqueue(run.cold_scheduler(), member, claimed=True) == item
        assert _records(run) == original
        run.scheduler.mark_failed(member_token=member, work_item_id=item.work_item_id, expected_lease_owner=owner)
        assert run.cold_scheduler().leases.requeue_undecided_failed_work(coordination_token=leader) == 1
        retry = run.cold_scheduler().claim_ready(member_token=member, lease_owner=owner, lease_seconds=60)
        assert retry is not None and retry.attempt == 2
        blocked = run.scheduler.mark_blocked(
            member_token=member,
            work_item_id=retry.work_item_id,
            expected_lease_owner=owner,
            queue_key=None,
            barrier_key="batch",
            row_payload_json=_payload(),
        )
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
        assert len(current) == 4 and original[0] in current
        assert sum(r[:4] == (retry.work_item_id, _ROLE, _REF, True) for r in current) == 2

        items = token_work_items_table
        with run.store.db.write_connection() as conn:
            conn.execute(items.update().where(items.c.token_id == "token-1").values(row_payload_json=_payload() + " "))
        with pytest.raises(PayloadPublicationDiscrepancy):
            run.cold_scheduler().claim_ready(member_token=member, lease_owner=owner, lease_seconds=60)
        with run.store.db.read_only_connection() as conn:
            assert conn.execute(select(items.c.status).where(items.c.token_id == "token-1")).scalar_one() == TokenWorkStatus.READY.value
        assert _records(run) == current
