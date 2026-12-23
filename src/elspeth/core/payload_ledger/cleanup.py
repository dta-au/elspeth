"""Bounded ledger cleanup under an exclusive maintenance scope.

Retirement decides which pending work can no longer seal. Reaping observes
that committed decision in another transaction and retains both witnesses.
Neither operation touches canonical bytes, temporary files or share grants.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from functools import partial

from sqlalchemy import ColumnElement, Connection, func, select

from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
)
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadHolderState
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import run_start_admissions_table as admissions
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.arbitration import ArbitrationScope
from elspeth.core.payload_ledger.attempts import (
    _PAGE,
    attempt_disposition_complete,
    reap_on,
    require_holder_attempt_dispositions_on,
)
from elspeth.core.payload_ledger.authority import _utc, lock_run_admission_on, retire_staging_on
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.pins import expire_pin_on, load_pin_on, lock_pin_holder_on, matches_release_on
from elspeth.core.payload_ledger.runtime import _registered_on


def _limit(scope: ArbitrationScope, limit: int) -> int:
    if type(scope) is not ArbitrationScope or type(limit) is not int or not 1 <= limit <= scope.batch_limit:
        raise PayloadLedgerError("Expected a positive cleanup page within the arbitration budget")
    return min(limit, _PAGE)


def reap_invalidated(scope: ArbitrationScope, *, limit: int) -> int:
    """Reap one page of committed invalidations, including prior seat handoffs.

    The state change preserves the original disposition and all member links.
    No seat, process or wall-clock observation can nominate an attempt.
    """
    size = _limit(scope, limit)
    t = attempts.c
    identity = (
        select(
            t.attempt_id,
            t.kind,
            t.holder_id,
            t.generation,
            t.worker_id,
            t.seat_epoch,
            t.manifest_hash,
            t.member_count,
            t.invalidated_at,
            t.disposition_id,
        )
        .where(t.namespace == scope.binding.namespace)
        .order_by(t.attempt_id)
    )
    with scope.coordination_transaction(scope.db.engine, read_only=True) as conn:
        page = conn.execute(identity.where(t.state == PayloadAttemptState.INVALIDATED).limit(size)).all()
    if not page:
        return 0
    ids = tuple(row.attempt_id for row in page)
    receipt = identity.where(t.attempt_id.in_(ids), t.state == PayloadAttemptState.REAPED, attempt_disposition_complete())

    def confirmed(conn: Connection) -> bool:
        return _registered_on(conn, scope.binding) and conn.execute(receipt).all() == page

    # Another executor may have processed some of these same invalidations.
    # Only count transitions we actually perform under namespace arbitration.
    with durable_transaction(scope.db, transaction=scope.transaction, confirm=confirmed) as conn:
        remaining = tuple(
            conn.scalars(
                select(t.attempt_id)
                .where(t.namespace == scope.binding.namespace, t.attempt_id.in_(ids), t.state == PayloadAttemptState.INVALIDATED)
                .order_by(t.attempt_id)
            )
        )
        for attempt_id in remaining:
            reap_on(conn, scope.binding, attempt_id=attempt_id)
        if not confirmed(conn):
            raise PayloadAuthorityError("Reaped attempts no longer match their committed invalidations")
    return len(remaining)


@dataclass(frozen=True, slots=True)
class _Stage:
    authority: PayloadAuthority
    request_id: str
    reserved_until: datetime
    expires_at: datetime

    def identity(self, binding: PayloadBinding) -> tuple[ColumnElement[bool], ...]:
        h, stage = holders.c, self.authority
        return (
            h.namespace == binding.namespace,
            h.kind == PayloadHolderKind.RUN,
            h.holder_id == stage.holder.holder_id,
            h.generation == stage.holder.generation,
            h.owner_id == stage.worker_id,
            h.reservation_id == stage.reservation_id,
            h.request_id == self.request_id,
            h.expire_unadmitted.is_(True),
            h.reserved_until == self.reserved_until,
            h.expires_at == self.expires_at,
        )

    def lock_on(self, conn: Connection, *, binding: PayloadBinding) -> None:
        # Same order as initial reservation. Admission and cancellation
        # must lock this holder before creating a header or consuming a permit.
        lock_run_admission_on(conn, self.authority.holder.holder_id)
        h = holders.c
        current = conn.scalar(select(h.state).where(*self.identity(binding)).with_for_update())
        if current != PayloadHolderState.STAGING:
            raise _ChangedStage

    def confirmed_on(self, conn: Connection, *, binding: PayloadBinding) -> bool:
        h = holders.c
        retired = conn.scalar(
            select(h.retirement_id).where(*self.identity(binding), h.state == PayloadHolderState.RETIRED, h.retired_at >= self.expires_at)
        )
        if retired != self.authority.reservation_id or not _registered_on(conn, binding):
            return False
        require_holder_attempt_dispositions_on(conn, binding, holder=self.authority.holder)
        return True


class _ChangedPin(Exception):
    """The owner renewed or released its pin after the nomination."""


class _ChangedStage(Exception):
    """The original nomination no longer describes an expirable reservation."""


def _unadmitted() -> tuple[ColumnElement[bool], ...]:
    h = holders.c
    return (
        ~select(runs.c.run_id).where(runs.c.run_id == h.holder_id).exists(),
        ~select(admissions.c.run_id).where(admissions.c.run_id == h.holder_id).exists(),
    )


def _expired(conn: Connection, binding: PayloadBinding) -> tuple[ColumnElement[bool], ...]:
    h = holders.c
    return (
        h.namespace == binding.namespace,
        h.kind == PayloadHolderKind.RUN,
        h.expire_unadmitted.is_(True),
        h.state == PayloadHolderState.STAGING,
        h.expires_at <= read_landscape_decision_time(conn),
        *_unadmitted(),
    )


def _expired_source_pins(conn: Connection, binding: PayloadBinding) -> tuple[ColumnElement[bool], ...]:
    p = pins.c
    return (
        p.namespace == binding.namespace,
        p.kind == PayloadHolderKind.RUN,
        p.released_at.is_(None),
        p.expires_at <= read_landscape_decision_time(conn),
    )


def source_pins_due_on(conn: Connection, binding: PayloadBinding) -> int:
    """How many pins a purge would release now."""
    return conn.scalar(select(func.count()).select_from(pins).where(*_expired_source_pins(conn, binding))) or 0


def expire_source_pins(scope: ArbitrationScope, *, limit: int) -> int:
    """Release the pins that a replay or verification kept on its source run when its process ended.

    The end says from when a purge MAY release the hold, not when the owner
    must stop. An owner that goes on moves the end later. The end is read
    again here under the lock of the holder, so such a pin is left alone.
    """
    size = _limit(scope, limit)
    p = pins.c
    with scope.coordination_transaction(scope.db.engine, read_only=True) as conn:
        due = conn.scalars(
            select(p.pin_id).where(*_expired_source_pins(conn, scope.binding)).order_by(p.expires_at, p.pin_id).limit(size)
        ).all()
        expired = tuple(load_pin_on(conn, scope.binding, pin_id) for pin_id in due)
    released = 0
    for pin in expired:
        lock = partial(lock_pin_holder_on, binding=scope.binding, holder=pin.holder)
        try:
            with durable_transaction(
                scope.db, transaction=partial(scope.transaction, before_binding=lock), confirm=partial(matches_release_on, pin=pin)
            ) as conn:
                if conn.scalar(select(p.pin_id).where(p.pin_id == pin.pin_id, *_expired_source_pins(conn, scope.binding))) is None:
                    raise _ChangedPin
                expire_pin_on(conn, scope.binding, pin)
        except _ChangedPin:
            continue
        released += 1
    return released


def staging_due_on(conn: Connection, binding: PayloadBinding) -> bool:
    return bool(conn.scalar(select(select(holders.c.holder_id).where(*_expired(conn, binding)).exists())))


def invalidations_due_on(conn: Connection, binding: PayloadBinding) -> bool:
    t = attempts.c
    pending = select(t.attempt_id).where(t.namespace == binding.namespace, t.state == PayloadAttemptState.INVALIDATED)
    return bool(conn.scalar(select(pending.exists())))


def expire_staging(scope: ArbitrationScope, *, limit: int) -> int:
    """Retire only expired direct RUN reservations with no admission evidence."""
    size = _limit(scope, limit)
    h = holders.c
    with scope.coordination_transaction(scope.db.engine, read_only=True) as conn:
        rows = conn.execute(
            select(h.holder_id, h.generation, h.owner_id, h.reservation_id, h.request_id, h.reserved_until, h.expires_at)
            .where(*_expired(conn, scope.binding))
            .order_by(h.expires_at, h.holder_id, h.generation)
            .limit(size)
        ).all()
    retired = 0
    for row in rows:
        key = HolderKey(PayloadHolderKind.RUN, row.holder_id, row.generation)
        authority = PayloadAuthority(key, row.owner_id, None, reservation_id=row.reservation_id)
        stage = _Stage(authority, row.request_id, _utc(row.reserved_until), _utc(row.expires_at))
        lock = partial(stage.lock_on, binding=scope.binding)
        confirm = partial(stage.confirmed_on, binding=scope.binding)
        try:
            with durable_transaction(scope.db, transaction=partial(scope.transaction, before_binding=lock), confirm=confirm) as conn:
                if conn.scalar(select(h.generation).where(*stage.identity(scope.binding), *_unadmitted())) is None:
                    raise _ChangedStage
                retire_staging_on(conn, scope.binding, authority, retirement_id=authority.reservation_id, require_expired=True)
        except _ChangedStage:
            continue
        retired += 1
    return retired
