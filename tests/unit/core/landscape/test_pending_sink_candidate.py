"""A prepared sink handoff keeps its identity through a competing claim."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import RowMapping

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkItem, TokenWorkStatus
from elspeth.core.landscape.scheduler.payloads import PreparedImage, SchedulerPayloads
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import scheduler_events_table, token_work_items_table
from tests.unit.core.landscape.test_scheduler_payload_publication import _payload, _Run, scheduler_run


def _park(run: _Run, index: int) -> str:
    item = run.scheduler.enqueue_ready_claimed(
        member_token=run.member,
        token_id=f"token-{index}",
        row_id=f"row-{index}",
        node_id="plain",
        step_index=1,
        ingest_sequence=index,
        row_payload_json=_payload(),
        lease_owner=run.member.worker_id,
        lease_seconds=60,
    )
    parked = run.scheduler.mark_pending_sink(
        member_token=run.member,
        work_item_id=item.work_item_id,
        expected_lease_owner=run.member.worker_id,
        row_payload_json=item.row_payload_json,
        sink_name="sink",
        outcome="success",
        path="default_flow",
        error_hash=None,
        error_message=None,
    )
    return parked.work_item_id


@pytest.mark.parametrize("change", ["competing", "missing", "pending_sink_name", "ingest_sequence", "step_index", "creation_seq", "event"])
def test_pending_sink_candidate_reread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    with scheduler_run(f"sqlite:///{tmp_path / 'scheduler.db'}", tmp_path) as run:
        first = _park(run, 0)
        second = _park(run, 1)
        cold = run.cold_scheduler()
        prepare = cold.leases._prepare_candidate
        items = token_work_items_table.c
        events = scheduler_events_table.c

        def claim(repo: TokenSchedulerRepository) -> TokenWorkItem | None:
            return repo.claim_pending_sink(coordination_token=run.leader, lease_owner=run.leader.worker_id, lease_seconds=60)

        def interleave(
            payloads: SchedulerPayloads, *, run_id: str, status: TokenWorkStatus
        ) -> tuple[RowMapping | None, PreparedImage | None]:
            candidate, proof = prepare(payloads, run_id=run_id, status=status)
            assert status is TokenWorkStatus.PENDING_SINK
            assert candidate is not None and candidate["work_item_id"] == first and proof is not None
            if change == "event":
                with run.store.db.write_connection() as conn:
                    result = conn.execute(
                        scheduler_events_table.update()
                        .where(events.work_item_id == first, events.event_type == SchedulerEventType.MARK_PENDING_SINK)
                        .values(event_id="a" * 64)
                    )
                    assert result.rowcount == 1
            elif change in ("pending_sink_name", "ingest_sequence", "step_index", "creation_seq"):
                with run.store.db.write_connection() as conn:
                    result = conn.execute(
                        token_work_items_table.update()
                        .where(items.work_item_id == first)
                        .values({change: "other" if change == "pending_sink_name" else 7})
                    )
                    assert result.rowcount == 1
            elif change == "missing":
                # A corruption injection. Neither claiming nor finishing a sink deletes its row.
                with run.store.db.write_connection() as conn:
                    removed = conn.execute(delete(token_work_items_table).where(items.work_item_id == first))
                    assert removed.rowcount == 1
            else:
                winner = claim(run.scheduler)
                assert winner is not None and winner.work_item_id == first
            return candidate, proof

        with monkeypatch.context() as patch:
            patch.setattr(cold.leases, "_prepare_candidate", interleave)
            if change == "missing":
                with pytest.raises(AuditIntegrityError, match=r"claim_pending_sink.*disappeared") as caught:
                    claim(cold)
                assert run.leader.run_id in str(caught.value) and first in str(caught.value)
            elif change == "competing":
                assert claim(cold) is None
            else:
                with pytest.raises(AuditIntegrityError):
                    claim(cold)

        with run.store.db.read_only_connection() as conn:
            assert conn.scalar(select(items.status).where(items.work_item_id == second)) == TokenWorkStatus.PENDING_SINK.value
            claims = select(events.work_item_id).where(events.event_type == SchedulerEventType.CLAIM_PENDING_SINK.value)
            claimed = conn.execute(claims).scalars().all()
        assert claimed == ([first] if change == "competing" else [])
        if change == "competing":
            remaining = claim(cold)
            assert remaining is not None and remaining.work_item_id == second
            assert claim(cold) is None
