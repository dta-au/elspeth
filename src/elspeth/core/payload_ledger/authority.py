"""Payload holder generations and their authority on the caller's write connection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import ColumnElement, Connection, Row, select

from elspeth.contracts.advisory_locks import ELSPETH_PAYLOAD_RUN_LOCK_CLASSID
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import SchedulerLeaseLostError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadHolderKind,
    PayloadRunMode,
    RunTakenOverError,
    _validate_id,
)
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus
from elspeth.core.landscape.database import WRITE_INTENT_OPTION
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import (
    PayloadHolderState,
    payload_holders_table,
    run_coordination_table,
    run_start_admissions_table,
    run_workers_table,
    runs_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger.binding import recheck_payload_binding


def permit_stage_identity(permit: RunStartPermitBinding) -> tuple[str, str]:
    """Return the request and owner committed for this exact Web permit."""
    request = stable_hash(("web-stage", permit.run_id, permit.permit_id, str(permit.permit_epoch), permit.subject_hash))
    return request, stable_hash(("web-owner", request))


def _require_write_transaction(conn: Connection) -> None:
    # Before any SELECT or SAVEPOINT could implicitly begin a new transaction.
    options = conn.get_execution_options()
    if not conn.in_transaction() or WRITE_INTENT_OPTION not in options or options[WRITE_INTENT_OPTION] is not True:
        raise PayloadAuthorityError("Payload authority requires the caller's write transaction")


def _require_writer(conn: Connection, binding: PayloadBinding) -> None:
    if not isinstance(binding, PayloadBinding):
        raise PayloadAuthorityError("Expected a payload binding")
    _require_write_transaction(conn)


def lock_run_admission_on(conn: Connection, run_id: str) -> None:
    """Serialize initial staging and audit-only admission before a RUN row exists."""
    _require_write_transaction(conn)
    _validate_id(run_id, 64)
    if conn.dialect.name == "sqlite":
        # BEGIN IMMEDIATE already excludes a competing first writer.
        return
    if conn.dialect.name != "postgresql":
        raise PayloadAuthorityError("Unsupported database for RUN admission")
    conn.exec_driver_sql(
        "SELECT pg_catalog.pg_advisory_xact_lock(%s, pg_catalog.hashtext(%s))",
        (ELSPETH_PAYLOAD_RUN_LOCK_CLASSID, run_id),
    )


def _utc(value: datetime) -> datetime:
    """SQLite returns stored UTC values without a timezone."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


# A purge only releases what a start of the command line holds. A Web start is cancelled by its permit.
PREPARATION_RELEASED = (
    "The run was not started: its preparation stood still, and a purge gave up the stored content that it held. "
    "No run was recorded. Repeat the same elspeth run command."
)


def _staging_authority(
    row: Row[Any], key: HolderKey, *, owner_id: str, request_id: str, expires_at: datetime, permit: RunStartPermitBinding | None
) -> PayloadAuthority:
    """Apply the same identity checks to a returned insert and a lost-reply recovery."""
    if (
        row.state != PayloadHolderState.STAGING
        or row.expire_unadmitted is not (key.kind is PayloadHolderKind.RUN and permit is None)
        or row.owner_id != owner_id
        or row.request_id != request_id
        or _utc(row.reserved_until) != expires_at
        or row.expires_at is None
        or _utc(row.expires_at) < expires_at
    ):
        raise PayloadAuthorityError("Payload reservation does not match the staging request")
    return PayloadAuthority(key, owner_id, None, reservation_id=row.reservation_id, staging_permit=permit)


def reserve_holder_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    kind: PayloadHolderKind,
    holder_id: str,
    owner_id: str,
    request_id: str,
    expires_at: datetime,
    permit: RunStartPermitBinding | None = None,
) -> PayloadAuthority:
    """Reserve a new staging generation or recover the exact live reservation."""
    _require_writer(conn, binding)
    if not isinstance(kind, PayloadHolderKind):
        raise PayloadAuthorityError("Expected a payload holder kind")
    _validate_id(holder_id, 64)
    _validate_id(owner_id, 128)
    _validate_id(request_id, 128)
    if permit is not None and (
        type(permit) is not RunStartPermitBinding
        or kind is not PayloadHolderKind.RUN
        or permit.run_id != holder_id
        or (request_id, owner_id) != permit_stage_identity(permit)
    ):
        raise PayloadAuthorityError("Staging requires the original RUN permit and reservation identity")
    if type(expires_at) is not datetime or expires_at.utcoffset() != timedelta(0):
        raise PayloadAuthorityError("Expected a UTC staging deadline")

    if kind is PayloadHolderKind.RUN:
        lock_run_admission_on(conn, holder_id)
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
            # A promotion or cancellation may have committed while we
            # waited on the holder. No header can acquire a new generation.
            if (
                kind is PayloadHolderKind.RUN
                and conn.scalar(select(runs_table.c.run_id).where(runs_table.c.run_id == holder_id)) is not None
            ):
                raise PayloadAuthorityError("A RUN with a header cannot reserve another generation")
            now = read_landscape_decision_time(conn)
            if previous is not None:
                if previous.namespace != binding.namespace:
                    raise PayloadAuthorityError("Payload holder belongs to another namespace")
                if previous.state != PayloadHolderState.RETIRED:
                    key = HolderKey(kind, holder_id, previous.generation)
                    return _staging_authority(previous, key, owner_id=owner_id, request_id=request_id, expires_at=expires_at, permit=permit)
                if conn.scalar(select(holders.c.generation).where(*identity, holders.c.request_id == request_id)) is not None:
                    raise PayloadAuthorityError("Cannot reuse a retired payload reservation")
            if expires_at <= now:
                raise PayloadAuthorityError("Staging deadline has passed")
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
                    expire_unadmitted=kind is PayloadHolderKind.RUN and permit is None,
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
            return _staging_authority(row, key, owner_id=owner_id, request_id=request_id, expires_at=expires_at, permit=permit)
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


def _executing(run_id: str) -> ColumnElement[bool]:
    from elspeth.core.landscape.run_start_admission import RunStartAdmissionState

    permit = run_start_admissions_table.c
    return ~select(permit.run_id).where(permit.run_id == run_id, permit.state != RunStartAdmissionState.EXECUTING).exists()


def require_joinable_run_on(conn: Connection, binding: PayloadBinding, *, run_id: str) -> None:
    """Check the executing generation while the admission transaction holds the run seat."""
    _require_writer(conn, binding)
    h, r = payload_holders_table.c, runs_table.c
    holder = conn.scalar(
        select(h.generation)
        .join(runs_table, (r.run_id == h.holder_id) & (r.payload_holder_kind == h.kind) & (r.payload_generation == h.generation))
        .where(
            h.kind == PayloadHolderKind.RUN,
            h.holder_id == run_id,
            h.namespace == binding.namespace,
            h.state == PayloadHolderState.ACTIVE,
            h.expires_at.is_(None),
            r.status == RunStatus.RUNNING,
            r.completed_at.is_(None),
            r.payloads_purged_at.is_(None),
            r.payload_mode == PayloadRunMode.RUNNABLE,
            r.payload_admission_hash.is_not(None),
            _executing(run_id),
        )
        .with_for_update(of=payload_holders_table)
    )
    if holder is None:
        raise PayloadAuthorityError("Expected an executing, unmarked RUN payload generation")
    recheck_payload_binding(conn, binding)


def _lock_active_run(conn: Connection, token: CoordinationToken, holder: HolderKey) -> None:
    # Seat ownership can outlive a terminal transition. Lock the run before
    # the holder and namespace, in the same order as the retirement decision.
    run = runs_table.c
    current = conn.scalar(
        select(run.payload_generation)
        .where(
            run.run_id == token.run_id,
            run.payload_holder_kind == holder.kind,
            run.payload_mode == PayloadRunMode.RUNNABLE,
            run.payload_admission_hash.is_not(None),
            run.status == RunStatus.RUNNING,
            run.completed_at.is_(None),
            run.payloads_purged_at.is_(None),
        )
        .with_for_update()
    )
    if current != holder.generation:
        raise PayloadAuthorityError("Expected the current unmarked RUN generation after leader arbitration")


def _item_claim(member: WorkerMembershipToken, item: TokenWorkItem) -> ColumnElement[bool]:
    work = token_work_items_table.c
    return (
        (work.run_id == member.run_id)
        & (work.work_item_id == item.work_item_id)
        & (work.attempt == item.attempt)
        & (work.row_id == item.row_id)
        & (work.token_id == item.token_id)
        & (work.lease_owner == member.worker_id)
        & (work.status == TokenWorkStatus.LEASED)
    )


def _lock_member(conn: Connection, member: WorkerMembershipToken, item: TokenWorkItem | None) -> None:
    worker = run_workers_table.c
    if (
        conn.scalar(
            select(worker.worker_id)
            .where(worker.run_id == member.run_id, worker.worker_id == member.worker_id, worker.status == "active")
            .with_for_update()
        )
        is None
    ):
        raise PayloadAuthorityError("Payload worker lacks active membership")
    if (
        item is not None
        and conn.scalar(select(token_work_items_table.c.work_item_id).where(_item_claim(member, item)).with_for_update()) is None
    ):
        raise SchedulerLeaseLostError(work_item_id=item.work_item_id, lease_owner=member.worker_id, run_id=member.run_id)


def member_current_on(conn: Connection, binding: PayloadBinding, authority: PayloadAuthority) -> bool:
    """Read all member witnesses in one snapshot, including an optional item CAS identity."""
    member = authority.member_token
    if member is None:
        raise PayloadAuthorityError("Expected membership")
    h, r, w, seat = payload_holders_table.c, runs_table.c, run_workers_table.c, run_coordination_table.c
    valid = (
        select(h.generation)
        .join(runs_table, (r.run_id == h.holder_id) & (r.payload_holder_kind == h.kind) & (r.payload_generation == h.generation))
        .join(run_coordination_table, seat.run_id == r.run_id)
        .join(run_workers_table, w.run_id == r.run_id)
        .where(
            h.namespace == binding.namespace,
            h.kind == PayloadHolderKind.RUN,
            h.holder_id == member.run_id,
            h.reservation_id == authority.reservation_id,
            h.state == PayloadHolderState.ACTIVE,
            h.expires_at.is_(None),
            r.payload_mode == PayloadRunMode.RUNNABLE,
            r.payload_admission_hash.is_not(None),
            r.status == RunStatus.RUNNING,
            r.completed_at.is_(None),
            r.payloads_purged_at.is_(None),
            _executing(member.run_id),
            seat.leader_epoch == authority.seat_epoch,
            w.worker_id == member.worker_id,
            w.status == "active",
            (w.role == "follower") | ((w.role == "leader") & (seat.leader_worker_id == w.worker_id)),
        )
    )
    if authority.item is not None:
        valid = valid.where(select(token_work_items_table.c.work_item_id).where(_item_claim(member, authority.item)).exists())
    return conn.scalar(valid) == authority.holder.generation


def _has_later_leader(conn: Connection, authority: PayloadAuthority) -> bool:
    """Whether a process took the seat after this member observed its epoch, while the run goes on."""
    seat, run = run_coordination_table.c, runs_table.c
    epoch = conn.scalar(
        select(seat.leader_epoch)
        .join(runs_table, run.run_id == seat.run_id)
        .where(seat.run_id == authority.holder.holder_id, seat.leader_worker_id.is_not(None), run.status == RunStatus.RUNNING)
    )
    return epoch is not None and authority.seat_epoch is not None and epoch > authority.seat_epoch


def _lock_holder(conn: Connection, binding: PayloadBinding, authority: PayloadAuthority) -> Row[Any]:
    _require_writer(conn, binding)
    if not isinstance(authority, PayloadAuthority):
        raise PayloadAuthorityError("Expected payload authority")
    if authority.token is not None:
        _lock_leader(conn, authority.token)
        _lock_active_run(conn, authority.token, authority.holder)
    elif authority.member_token is not None:
        _lock_member(conn, authority.member_token, authority.item)
    key = authority.holder
    holder = payload_holders_table.c
    row = conn.execute(
        select(payload_holders_table)
        .where(holder.kind == key.kind, holder.holder_id == key.holder_id, holder.generation == key.generation)
        .with_for_update()
    ).one_or_none()
    if row is None or row.namespace != binding.namespace or row.reservation_id != authority.reservation_id:
        raise PayloadAuthorityError("No matching payload holder")
    if not authority.active_run and (
        row.expire_unadmitted is not authority.expire_unadmitted
        or (authority.staging_permit is not None and (row.request_id, row.owner_id) != permit_stage_identity(authority.staging_permit))
    ):
        raise PayloadAuthorityError("Staging authority differs from the reserved admission path")
    # A member cannot take the seat lock after the worker lock. A takeover
    # locks this holder to invalidate the preceding epoch's pending attempts.
    # Read the observed epoch after that serialization point.
    if authority.member_token is not None and not member_current_on(conn, binding, authority):
        if _has_later_leader(conn, authority):
            raise RunTakenOverError
        raise PayloadAuthorityError("Payload membership no longer belongs to this executing RUN generation")
    recheck_payload_binding(conn, binding)
    return row


def require_authority_on(conn: Connection, binding: PayloadBinding, authority: PayloadAuthority) -> datetime:
    """Recheck authority and return the locked clock sample for the decision's writes."""
    return _require_current(conn, binding, authority)[1]


def preparation_released_on(conn: Connection, authority: PayloadAuthority) -> bool:
    """Say whether a start that never became a RUN has lost its reservation, so that the user reads the reason."""
    if not authority.expire_unadmitted:
        return False
    h, key = payload_holders_table.c, authority.holder
    return (
        conn.scalar(
            select(h.state).where(
                h.kind == key.kind,
                h.holder_id == key.holder_id,
                h.generation == key.generation,
                h.reservation_id == authority.reservation_id,
            )
        )
        == PayloadHolderState.RETIRED
    )


def renew_staging_on(conn: Connection, binding: PayloadBinding, authority: PayloadAuthority) -> None:
    """Recheck a reservation, and start the time of a staged RUN again in the transaction of its progress.

    The end says from when a purge MAY release the hold, not when the owner
    must stop. The owner moves the end later for as long as the reservation
    is staged, also after the end has passed. The purge reads the end again
    under the same lock of the holder, so the later of the two sees what the
    earlier one decided. ``reserved_until`` keeps the end that was requested.
    """
    row, now = _require_current(conn, binding, authority)
    key = authority.holder
    if row.state != PayloadHolderState.STAGING or key.kind is not PayloadHolderKind.RUN:
        return
    end = now + (_utc(row.reserved_until) - _utc(row.created_at))
    if end <= _utc(row.expires_at):
        return
    h = payload_holders_table.c
    renewed = conn.execute(
        payload_holders_table.update()
        .where(
            h.kind == key.kind,
            h.holder_id == key.holder_id,
            h.generation == key.generation,
            h.namespace == binding.namespace,
            h.reservation_id == authority.reservation_id,
            h.owner_id == authority.worker_id,
            h.state == PayloadHolderState.STAGING,
            h.expires_at == row.expires_at,
        )
        .values(expires_at=end)
    )
    if renewed.rowcount != 1:
        raise PayloadAuthorityError("Expected exactly one renewed RUN reservation")


def _require_current(conn: Connection, binding: PayloadBinding, authority: PayloadAuthority) -> tuple[Row[Any], datetime]:
    row = _lock_holder(conn, binding, authority)
    now = read_landscape_decision_time(conn)
    if row.state == PayloadHolderState.ACTIVE and authority.holder.kind is PayloadHolderKind.RUN:
        if not authority.active_run or row.expires_at is not None:
            raise PayloadAuthorityError("Active run requires its current leader or member")
        return row, now
    if authority.holder.kind is PayloadHolderKind.RUN and not authority.active_run and row.owner_id == authority.worker_id:
        if row.state == PayloadHolderState.STAGING:
            return row, now
        if authority.expire_unadmitted:
            raise PayloadAuthorityError(PREPARATION_RELEASED)
    if (
        row.state not in (PayloadHolderState.STAGING, PayloadHolderState.ACTIVE)
        or authority.active_run
        or row.owner_id != authority.worker_id
        or row.expires_at is None
        or _utc(row.expires_at) <= now
    ):
        raise PayloadAuthorityError("Payload holder is expired, retired or owned by another worker")
    return row, now


def retire_staging_on(
    conn: Connection,
    binding: PayloadBinding,
    authority: PayloadAuthority,
    *,
    retirement_id: str,
    cancellation_permit: RunStartPermitBinding | None = None,
    require_expired: bool = False,
) -> None:
    """Cancel or expire one staging generation and its attempts atomically.

    The end of a reservation retires nothing by itself. Even an expired
    reservation needs this exact disposition before reuse.
    """
    from elspeth.core.payload_ledger.attempts import require_holder_attempt_dispositions_on, retire_holder_attempts_on

    _validate_id(retirement_id, 64)
    row = _lock_holder(conn, binding, authority)
    if authority.active_run or row.owner_id != authority.worker_id:
        raise PayloadAuthorityError("Only the staging owner may retire this reservation")
    if cancellation_permit != authority.staging_permit:
        raise PayloadAuthorityError("A Web reservation requires its exact cancellation permit")
    if cancellation_permit is not None:
        from elspeth.core.landscape.run_start_admission import RunStartAdmissionState

        r, p = runs_table.c, run_start_admissions_table.c
        cancelled = conn.scalar(
            select(r.run_id)
            .join(run_start_admissions_table, p.run_id == r.run_id)
            .where(
                r.run_id == cancellation_permit.run_id,
                r.payload_mode == PayloadRunMode.CANCELLED,
                r.payload_generation == authority.holder.generation,
                p.permit_id == cancellation_permit.permit_id,
                p.permit_epoch == cancellation_permit.permit_epoch,
                p.subject_hash == cancellation_permit.subject_hash,
                p.state == RunStartAdmissionState.PREPARED,
            )
        )
        if cancelled is None:
            raise PayloadAuthorityError("Web staging retirement requires its cancellation header")
    if row.state == PayloadHolderState.RETIRED and row.retirement_id == retirement_id:
        require_holder_attempt_dispositions_on(conn, binding, holder=authority.holder)
        return
    if row.state != PayloadHolderState.STAGING:
        raise PayloadAuthorityError("Expected the current staging reservation")

    key = authority.holder
    holder = payload_holders_table.c
    now = read_landscape_decision_time(conn)
    if require_expired and (not authority.expire_unadmitted or row.expires_at is None or _utc(row.expires_at) > now):
        raise PayloadAuthorityError("Expected an expired direct RUN reservation")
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
                holder.expire_unadmitted.is_(authority.expire_unadmitted),
                holder.state == PayloadHolderState.STAGING,
            )
            .values(state=PayloadHolderState.RETIRED, retired_at=now, retirement_id=retirement_id)
        )
        if result.rowcount != 1:
            raise PayloadAuthorityError("Expected exactly one staging retirement")
        retire_holder_attempts_on(conn, binding, holder=key, disposition_id=retirement_id, retirement_at=now)
