"""Invalidate only the pending work of the seat replaced by this transaction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from sqlalchemy import Connection, and_, func, select

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.payload_identity import HolderKey, PayloadBinding, PayloadHolderKind, PayloadLedgerError, PayloadRunMode
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadHolderState
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.attempts import attempt_disposition_complete, end_attempt_protection_on
from elspeth.core.payload_ledger.authority import _require_write_transaction
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.protection import refresh_hints_on

_PAGE = 100


@dataclass(frozen=True, slots=True)
class SeatInvalidation:
    """Checked displacement of an exact epoch, independent of later reaping."""

    run_id: str
    generation: int
    namespace: str
    epoch: int
    disposition_id: str
    at: datetime
    count: int

    def matches_on(self, conn: Connection) -> bool:
        a = attempts.c
        return (
            conn.scalar(
                select(func.count())
                .select_from(attempts)
                .where(
                    a.kind == PayloadHolderKind.RUN,
                    a.holder_id == self.run_id,
                    a.generation == self.generation,
                    a.namespace == self.namespace,
                    a.seat_epoch == self.epoch,
                    a.disposition_id == self.disposition_id,
                    a.invalidated_at == self.at,
                    a.state.in_((PayloadAttemptState.INVALIDATED, PayloadAttemptState.REAPED)),
                    attempt_disposition_complete(),
                )
            )
            == self.count
        )


def invalidate_displaced_on(conn: Connection, *, token: CoordinationToken, binding: PayloadBinding | None) -> SeatInvalidation | None:
    """The winner already holds seat and header. Refuse any unbound invalidation."""
    _require_write_transaction(conn)
    if type(token) is not CoordinationToken or token.leader_epoch < 2:
        raise PayloadLedgerError("Expected a replacement RUN seat")
    run, seat, h, a = runs.c, seats.c, holders.c, attempts.c
    header = conn.execute(
        select(run.payload_mode, run.payload_generation)
        .join(seats, seat.run_id == run.run_id)
        .where(run.run_id == token.run_id, seat.leader_worker_id == token.worker_id, seat.leader_epoch == token.leader_epoch)
        .with_for_update()
    ).one_or_none()
    if header is None:
        raise PayloadLedgerError("Missing replacement RUN seat")
    if header.payload_mode != PayloadRunMode.RUNNABLE:
        return None
    generation = header.payload_generation
    pending = and_(
        a.kind == PayloadHolderKind.RUN, a.holder_id == token.run_id, a.generation == generation, a.state == PayloadAttemptState.PENDING
    )
    # Followers lock the holder without locking the seat. Take that same
    # lock before checking for pending attempts, even on an unbound takeover.
    namespace = conn.scalar(
        select(h.namespace)
        .where(
            h.kind == PayloadHolderKind.RUN,
            h.holder_id == token.run_id,
            h.generation == generation,
            h.state == PayloadHolderState.ACTIVE,
        )
        .with_for_update()
    )
    if namespace is None:
        raise PayloadLedgerError("No matching active payload generation for takeover")
    if binding is None:
        if conn.scalar(select(a.attempt_id).where(pending).limit(1)) is not None:
            raise PayloadLedgerError("Pending RUN attempts require a verified payload binding")
        return None
    if not isinstance(binding, PayloadBinding):
        raise PayloadLedgerError("Expected a verified payload binding")
    if namespace != binding.namespace:
        raise PayloadLedgerError("No matching active payload generation for takeover")
    recheck_payload_binding(conn, binding)
    count = conn.execute(select(func.count()).select_from(attempts).where(pending)).scalar_one()
    if count == 0:
        return None
    holder = HolderKey(PayloadHolderKind.RUN, token.run_id, generation)
    receipt = SeatInvalidation(
        token.run_id, generation, binding.namespace, token.leader_epoch - 1, uuid4().hex, read_landscape_decision_time(conn), count
    )
    displaced = and_(pending, a.namespace == receipt.namespace, a.seat_epoch == receipt.epoch)
    candidates = select(a.attempt_id).where(displaced).order_by(a.attempt_id).limit(_PAGE).with_for_update()
    remaining = count
    with conn.begin_nested():
        while remaining:
            ids = tuple(conn.scalars(candidates))
            if len(ids) != min(remaining, _PAGE):
                raise PayloadLedgerError("Pending attempt outside the displaced RUN epoch")
            changed = conn.execute(
                attempts.update()
                .where(displaced, a.attempt_id.in_(ids))
                .values(state=PayloadAttemptState.INVALIDATED, invalidated_at=receipt.at, disposition_id=receipt.disposition_id)
            )
            if changed.rowcount != len(ids):
                raise PayloadLedgerError("Incomplete RUN seat invalidation")
            end_attempt_protection_on(conn, binding, holder=holder, attempt_ids=ids, disposition_id=receipt.disposition_id)
            remaining -= len(ids)
        acquired = acquisitions.c
        affected = (
            select(acquired.sha256)
            .join(attempts, a.attempt_id == acquired.attempt_id)
            .where(
                a.kind == PayloadHolderKind.RUN,
                a.holder_id == token.run_id,
                a.generation == generation,
                a.namespace == binding.namespace,
                a.state == PayloadAttemptState.INVALIDATED,
                a.seat_epoch == receipt.epoch,
                a.disposition_id == receipt.disposition_id,
            )
            .distinct()
            .order_by(acquired.sha256)
            .limit(_PAGE)
        )
        page = affected
        while keys := tuple(conn.scalars(page)):
            refresh_hints_on(conn, binding, keys, operation_id=receipt.disposition_id, actor_id=token.worker_id)
            if len(keys) < _PAGE:
                break
            page = affected.where(acquired.sha256 > keys[-1])
    return receipt
