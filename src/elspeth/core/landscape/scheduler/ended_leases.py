"""When a scheduler item lease has ended: its time ran out, or its holder left the run."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import ColumnElement, Connection, or_, select

from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.schema import run_workers_table, token_work_items_table

# Named, not "any status but active": a holder whose registration is absent or
# in a state this code does not know keeps its lease until the time runs out.
_LEFT_THE_RUN = ("departed", "evicted")


def read_departed_holders(conn: Connection, *, run_id: str) -> tuple[str, ...]:
    """Return the workers that left the run and still hold leases, in identity order.

    A worker that left never becomes active again, and every write it could
    still make is fenced on active membership or on the seat, so its leases
    protect nothing. For the same reason the answer cannot go stale within the
    caller's transaction. The work items are read by one index seek per worker
    that left, never by a scan of the leased items.
    """
    held = (
        select(token_work_items_table.c.work_item_id)
        .where(
            token_work_items_table.c.run_id == run_id,
            token_work_items_table.c.status == TokenWorkStatus.LEASED.value,
            token_work_items_table.c.lease_owner == run_workers_table.c.worker_id,
        )
        .exists()
    )
    return tuple(
        conn.execute(
            select(run_workers_table.c.worker_id)
            .where(run_workers_table.c.run_id == run_id, run_workers_table.c.status.in_(_LEFT_THE_RUN), held)
            .order_by(run_workers_table.c.worker_id)
        ).scalars()
    )


def lease_ended_clause(instant: datetime, departed_holders: tuple[str, ...]) -> ColumnElement[bool]:
    """Select leases that ran out before ``instant`` or belong to a holder that left the run."""
    items = token_work_items_table.c
    ran_out = items.lease_expires_at < instant
    return or_(ran_out, items.lease_owner.in_(departed_holders)) if departed_holders else ran_out
