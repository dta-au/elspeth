"""Payload holder generations and their authority on the caller's write connection."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import Connection, Row, select

from elspeth.contracts.coordination import CoordinationToken
from elspeth.core.landscape.database import WRITE_INTENT_OPTION
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import (
    PayloadHolderKind,
    PayloadHolderState,
    payload_holders_table,
    run_coordination_table,
    run_workers_table,
)
from elspeth.core.payload_ledger.binding import PayloadBinding, PayloadLedgerError, recheck_payload_binding


class PayloadAuthorityError(PayloadLedgerError):
    """The supplied identity cannot act for this holder generation."""


def _validate_id(value: str, limit: int) -> None:
    if type(value) is not str or not 1 <= len(value) <= limit or "\x00" in value:
        raise PayloadAuthorityError("Invalid payload holder identifier")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PayloadAuthorityError("Invalid payload holder identifier") from exc


@dataclass(frozen=True, slots=True)
class HolderKey:
    kind: PayloadHolderKind
    holder_id: str
    generation: int

    def __post_init__(self) -> None:
        _validate_id(self.holder_id, 64)
        if not isinstance(self.kind, PayloadHolderKind) or type(self.generation) is not int or not 1 <= self.generation < 2**63:
            raise PayloadAuthorityError("Invalid payload holder key")


@dataclass(frozen=True, slots=True)
class PayloadAuthority:
    """A claim on a holder. Every deciding transaction must recheck it."""

    holder: HolderKey
    worker_id: str
    seat_epoch: int | None
    # A rollback can free the same generation even for the same request.
    reservation_id: str = field(kw_only=True)
    token: CoordinationToken | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.holder, HolderKey):
            raise PayloadAuthorityError("Expected a payload holder key")
        _validate_id(self.worker_id, 128)
        if type(self.reservation_id) is not str or re.fullmatch(r"[0-9a-f]{32}", self.reservation_id) is None:
            raise PayloadAuthorityError("Invalid payload reservation identifier")
        if self.seat_epoch is None and self.token is None:
            return
        if (
            self.holder.kind is not PayloadHolderKind.RUN
            or type(self.seat_epoch) is not int
            or self.seat_epoch < 1
            or not isinstance(self.token, CoordinationToken)
            or type(self.token.run_id) is not str
            or type(self.token.worker_id) is not str
            or type(self.token.leader_epoch) is not int
            or self.token.run_id != self.holder.holder_id
            or self.token.worker_id != self.worker_id
            or self.token.leader_epoch != self.seat_epoch
        ):
            raise PayloadAuthorityError("Expected the exact run leader token")


def _require_writer(conn: Connection, binding: PayloadBinding) -> None:
    # Before any SELECT or SAVEPOINT could implicitly begin a new transaction.
    options = conn.get_execution_options()
    if not isinstance(binding, PayloadBinding):
        raise PayloadAuthorityError("Expected a payload binding")
    if not conn.in_transaction() or WRITE_INTENT_OPTION not in options or options[WRITE_INTENT_OPTION] is not True:
        raise PayloadAuthorityError("Payload authority requires the caller's write transaction")


def _utc(value: datetime) -> datetime:
    """SQLite returns stored UTC values without a timezone."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _staging_authority(row: Row[Any], key: HolderKey, *, owner_id: str, request_id: str, expires_at: datetime) -> PayloadAuthority:
    """Apply the same identity checks to a returned insert and a lost-reply recovery."""
    if (
        row.state != PayloadHolderState.STAGING
        or row.owner_id != owner_id
        or row.request_id != request_id
        or _utc(row.reserved_until) != expires_at
        or row.expires_at is None
        or _utc(row.expires_at) != expires_at
    ):
        raise PayloadAuthorityError("Payload reservation does not match the staging request")
    return PayloadAuthority(key, owner_id, None, reservation_id=row.reservation_id)


def reserve_holder_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    kind: PayloadHolderKind,
    holder_id: str,
    owner_id: str,
    request_id: str,
    expires_at: datetime,
) -> PayloadAuthority:
    """Reserve a new staging generation or recover the exact live reservation."""
    _require_writer(conn, binding)
    if not isinstance(kind, PayloadHolderKind):
        raise PayloadAuthorityError("Expected a payload holder kind")
    _validate_id(holder_id, 64)
    _validate_id(owner_id, 128)
    _validate_id(request_id, 128)
    if type(expires_at) is not datetime or expires_at.utcoffset() != timedelta(0):
        raise PayloadAuthorityError("Expected a UTC staging deadline")

    holders = payload_holders_table
    identity = (holders.c.kind == kind, holders.c.holder_id == holder_id)
    latest = select(holders).where(*identity).order_by(holders.c.generation.desc()).limit(1)
    for _ in range(2):
        with conn.begin_nested() as savepoint:
            previous = conn.execute(latest.with_for_update()).one_or_none()
            recheck_payload_binding(conn, binding)
            # PostgreSQL cannot lock a missing row. A creator may have committed
            # while we waited on the namespace. Drop its lock before starting
            # over in holder-first order, including for a simultaneous retry.
            generation = previous.generation if previous is not None else None
            if conn.scalar(latest.with_only_columns(holders.c.generation)) != generation:
                savepoint.rollback()
                continue
            now = read_landscape_decision_time(conn)
            if expires_at <= now:
                raise PayloadAuthorityError("Staging deadline has passed")
            if previous is not None:
                if previous.namespace != binding.namespace:
                    raise PayloadAuthorityError("Payload holder belongs to another namespace")
                if previous.state != PayloadHolderState.RETIRED:
                    key = HolderKey(kind, holder_id, previous.generation)
                    return _staging_authority(previous, key, owner_id=owner_id, request_id=request_id, expires_at=expires_at)
                if conn.scalar(select(holders.c.generation).where(*identity, holders.c.request_id == request_id)) is not None:
                    raise PayloadAuthorityError("Cannot reuse a retired payload reservation")
            key = HolderKey(kind, holder_id, 1 if previous is None else previous.generation + 1)
            reservation_id = uuid4().hex
            created = conn.execute(
                holders.insert()
                .values(
                    kind=kind,
                    holder_id=holder_id,
                    generation=key.generation,
                    namespace=binding.namespace,
                    state=PayloadHolderState.STAGING,
                    owner_id=owner_id,
                    expires_at=expires_at,
                    reserved_until=expires_at,
                    request_id=request_id,
                    reservation_id=reservation_id,
                    created_at=now,
                )
                .returning(holders)
            ).all()
            if len(created) != 1:
                raise PayloadAuthorityError("Expected exactly one payload reservation")
            row = created[0]
            if (
                (row.kind, row.holder_id, row.generation) != (kind, holder_id, key.generation)
                or row.reservation_id != reservation_id
                or row.namespace != binding.namespace
                or _utc(row.created_at) != now
            ):
                raise PayloadAuthorityError("Inserted payload holder identity changed")
            return _staging_authority(row, key, owner_id=owner_id, request_id=request_id, expires_at=expires_at)
    raise PayloadAuthorityError("Payload generation changed during reservation")


def _lock_leader(conn: Connection, token: CoordinationToken) -> None:
    # The caller fences first. A lapsed heartbeat alone does not revoke
    # the seat, only a change of identity, epoch or membership does.
    seat = run_coordination_table.c
    worker = run_workers_table.c
    epoch = conn.scalar(
        select(seat.leader_epoch)
        .where(seat.run_id == token.run_id, seat.leader_worker_id == token.worker_id, seat.leader_epoch == token.leader_epoch)
        .with_for_update()
    )
    if epoch is None:
        raise PayloadAuthorityError("Payload run leadership is no longer current")
    member = conn.scalar(
        select(worker.worker_id)
        .where(worker.run_id == token.run_id, worker.worker_id == token.worker_id, worker.role == "leader", worker.status == "active")
        .with_for_update()
    )
    if member is None:
        raise PayloadAuthorityError("Payload run leader lacks active membership")


def _lock_holder(conn: Connection, binding: PayloadBinding, authority: PayloadAuthority) -> Row[Any]:
    _require_writer(conn, binding)
    if not isinstance(authority, PayloadAuthority):
        raise PayloadAuthorityError("Expected payload authority")
    if authority.token is not None:
        _lock_leader(conn, authority.token)
    key = authority.holder
    holder = payload_holders_table.c
    row = conn.execute(
        select(payload_holders_table)
        .where(holder.kind == key.kind, holder.holder_id == key.holder_id, holder.generation == key.generation)
        .with_for_update()
    ).one_or_none()
    if row is None or row.namespace != binding.namespace or row.reservation_id != authority.reservation_id:
        raise PayloadAuthorityError("No matching payload holder")
    recheck_payload_binding(conn, binding)
    return row


def require_authority_on(conn: Connection, binding: PayloadBinding, authority: PayloadAuthority) -> datetime:
    """Recheck authority and return the locked clock sample for the decision's writes."""
    row = _lock_holder(conn, binding, authority)
    now = read_landscape_decision_time(conn)
    if row.state == PayloadHolderState.ACTIVE and authority.holder.kind is PayloadHolderKind.RUN:
        if authority.token is None or row.expires_at is not None:
            raise PayloadAuthorityError("Active run requires its current leader")
        return now
    if (
        row.state not in (PayloadHolderState.STAGING, PayloadHolderState.ACTIVE)
        or authority.token is not None
        or row.owner_id != authority.worker_id
        or row.expires_at is None
        or _utc(row.expires_at) <= now
    ):
        raise PayloadAuthorityError("Payload holder is expired, retired or owned by another worker")
    return now


def retire_staging_on(
    conn: Connection,
    binding: PayloadBinding,
    authority: PayloadAuthority,
    *,
    retirement_id: str,
) -> None:
    """Cancel or expire one staging generation and its attempts atomically.

    A deadline blocks publication but does not retire anything. Even an
    expired reservation needs this exact disposition before reuse.
    """
    from elspeth.core.payload_ledger.attempts import retire_holder_attempts_on

    _validate_id(retirement_id, 64)
    row = _lock_holder(conn, binding, authority)
    if authority.token is not None or row.owner_id != authority.worker_id:
        raise PayloadAuthorityError("Only the staging owner may retire this reservation")
    if row.state == PayloadHolderState.RETIRED and row.retirement_id == retirement_id:
        return
    if row.state != PayloadHolderState.STAGING:
        raise PayloadAuthorityError("Expected the current staging reservation")

    key = authority.holder
    holder = payload_holders_table.c
    now = read_landscape_decision_time(conn)
    with conn.begin_nested():
        result = conn.execute(
            payload_holders_table.update()
            .where(
                holder.kind == key.kind,
                holder.holder_id == key.holder_id,
                holder.generation == key.generation,
                holder.namespace == binding.namespace,
                holder.owner_id == authority.worker_id,
                holder.reservation_id == authority.reservation_id,
                holder.state == PayloadHolderState.STAGING,
            )
            .values(state=PayloadHolderState.RETIRED, retired_at=now, retirement_id=retirement_id)
        )
        if result.rowcount != 1:
            raise PayloadAuthorityError("Expected exactly one staging retirement")
        retire_holder_attempts_on(conn, binding, holder=key, disposition_id=retirement_id, retirement_at=now)
