"""Which holders of a payload store can still stage content. Reads only."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import Connection, and_, func, or_, select

from elspeth.contracts import RunStatus
from elspeth.contracts.payload_identity import PayloadHolderKind, PayloadLedgerError
from elspeth.core.landscape.schema import PayloadHolderState
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs

# A seat or worker whose heartbeat lapsed less than this long ago still counts as live. A time this close to
# the start of a live holder counts as not before it.
CLOCK_MARGIN_SECONDS = 300


def oldest_live_start_on(conn: Connection, namespace: str, now: datetime) -> datetime | None:
    """The earliest start among the holders of this store that can still stage a payload.

    A staging holder, a share or an unadmitted run is live until its expiry.
    An admitted run is live while it is running and its leader seat or one
    of its other workers has a current heartbeat: the rule a takeover uses
    for a seat whose holder stopped without releasing it.
    """
    h, r, seat, w = holders.c, runs.c, seats.c, workers.c
    recent = now - timedelta(seconds=CLOCK_MARGIN_SECONDS)
    led = select(seat.run_id).where(seat.run_id == r.run_id, seat.leader_worker_id.is_not(None), seat.leader_heartbeat_expires_at >= recent)
    joined = select(w.worker_id).where(w.run_id == r.run_id, w.role != "leader", w.status == "active", w.heartbeat_expires_at >= recent)
    executing = select(r.run_id).where(
        r.run_id == h.holder_id,
        r.payload_generation == h.generation,
        r.status == RunStatus.RUNNING,
        r.completed_at.is_(None),
        or_(led.exists(), joined.exists()),
    )
    admitted = and_(h.kind == PayloadHolderKind.RUN, h.state == PayloadHolderState.ACTIVE, h.expires_at.is_(None), executing.exists())
    reserved = and_(h.expires_at.is_not(None), h.expires_at > recent)
    start = conn.scalar(
        select(func.min(h.created_at)).where(h.namespace == namespace, h.state != PayloadHolderState.RETIRED, or_(admitted, reserved))
    )
    if start is None:
        return None
    if type(start) is not datetime:
        raise PayloadLedgerError("Expected a holder start time")
    return start if start.tzinfo is not None else start.replace(tzinfo=now.tzinfo)
