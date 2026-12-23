"""Caller-owned purge decisions, with no filesystem or dispatch authority.

The namespace lock serializes admission, issuance, transfer and close.
An immutable receipt is a lookup key. Only the live issuer can use one,
after its deciding transaction has durably committed and been confirmed.
"""

from __future__ import annotations

import errno
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import InitVar, dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, TypedDict
from uuid import uuid4

from sqlalchemy import ColumnElement, Connection, RowMapping, Select, Table, and_, or_, select

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import WRITE_INTENT_OPTION
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import _utc
from elspeth.core.landscape.schema import (
    SQLITE_SCHEMA_EPOCH,
    PayloadAuditEventKind,
    PayloadDigestState,
    PayloadDueState,
    PayloadEpochState,
    PayloadMemberState,
    PayloadPermitState,
    PayloadProvisioningState,
    PayloadReservationOrigin,
    PayloadReservationState,
    PayloadWorkKind,
    PayloadWorkState,
)
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_epochs_table as epochs
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_reconciliation_table as nominations
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.landscape.schema import payload_store_identity_table as stores
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger.binding import recheck_payload_binding

if TYPE_CHECKING:
    from elspeth.core.payload_ledger.effects import CertifiedUnsent, DefinitiveOutcome, JoinedIssuer


class PayloadIssuanceError(PayloadLedgerError):
    """A reservation, permit or disposition did not match the locked ledger."""


def _identifier(value: str, limit: int = 64) -> None:
    if type(value) is not str or not 1 <= len(value) <= limit or "\x00" in value:
        raise PayloadIssuanceError("Invalid payload issuance identifier")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PayloadIssuanceError("Invalid payload issuance identifier") from exc


def _version(value: int) -> None:
    if type(value) is not int or not 1 <= value < 2**63:
        raise PayloadIssuanceError("Expected a positive payload version")


@dataclass(frozen=True, slots=True)
class PurgeEpoch:
    binding: PayloadBinding
    epoch_id: str
    executor_id: str
    storage: str

    def __post_init__(self) -> None:
        if not isinstance(self.binding, PayloadBinding) or type(self.storage) is not str or self.storage not in ("local", "shared"):
            raise PayloadIssuanceError("Expected a bound payload storage profile")
        _identifier(self.epoch_id)
        _identifier(self.executor_id, 128)


@dataclass(frozen=True, slots=True)
class PurgeMember:
    work_id: str
    sha256: str
    incarnation: int

    def __post_init__(self) -> None:
        _identifier(self.work_id)
        _version(self.incarnation)
        if type(self.sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", self.sha256) is None:
            raise PayloadIssuanceError("Invalid payload digest")


@dataclass(frozen=True, slots=True)
class Reservation:
    epoch: PurgeEpoch
    member: PurgeMember
    origin: PayloadReservationOrigin
    original_receipt: str | None
    original_hint: int

    def __post_init__(self) -> None:
        if not isinstance(self.epoch, PurgeEpoch) or not isinstance(self.member, PurgeMember):
            raise PayloadIssuanceError("Expected a bound payload reservation")
        if not isinstance(self.origin, PayloadReservationOrigin) or type(self.original_hint) is not int or self.original_hint not in (0, 1):
            raise PayloadIssuanceError("Invalid reservation origin")
        if self.original_receipt is not None:
            _identifier(self.original_receipt)
            if self.origin is not PayloadReservationOrigin.ACTIVE:
                raise PayloadIssuanceError("Only an active origin may carry a byte receipt")
        if self.origin is PayloadReservationOrigin.ABSENT and (self.member.incarnation != 1 or self.original_hint != 0):
            raise PayloadIssuanceError("Expected an initial absent reservation")


@dataclass(frozen=True, slots=True)
class Issuance:
    reservation: Reservation
    issuance_id: str
    issued_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.reservation, Reservation) or not isinstance(self.issued_at, datetime) or self.issued_at.utcoffset() is None:
            raise PayloadIssuanceError("Expected a timed payload permit")
        _identifier(self.issuance_id)


type _InsertValue = str | int | datetime | None


def _require_insert(rows: Sequence[RowMapping], expected: Mapping[str, _InsertValue]) -> None:
    # An INSERT can be silently skipped or rewritten. Check the complete
    # submitted identity and evidence, never driver-specific INSERT rowcount.
    if len(rows) != 1 or {key: _utc(value) if isinstance(value, datetime) else value for key, value in rows[0].items()} != expected:
        raise PayloadIssuanceError("Expected one exact payload insert")


def _require_change(rowcount: int) -> None:
    if rowcount != 1:
        raise PayloadIssuanceError("Expected one exact payload transition")


def _epoch_key(epoch: PurgeEpoch) -> ColumnElement[bool]:
    return and_(
        epochs.c.namespace == epoch.binding.namespace,
        epochs.c.epoch_id == epoch.epoch_id,
        epochs.c.executor_id == epoch.executor_id,
        epochs.c.storage == epoch.storage,
    )


def _require_epoch(conn: Connection, binding: PayloadBinding, epoch: PurgeEpoch, *, allow_closed: bool = False) -> None:
    if not isinstance(epoch, PurgeEpoch) or epoch.binding != binding:
        raise PayloadIssuanceError("Expected this payload epoch and binding")
    state = conn.scalar(select(epochs.c.state).where(_epoch_key(epoch)).with_for_update())
    if state != PayloadEpochState.OPEN and not (allow_closed and state == PayloadEpochState.CLOSED):
        raise PayloadIssuanceError("Expected the current payload executor and open epoch")


def open_epoch_on(conn: Connection, binding: PayloadBinding, *, epoch_id: str, executor_id: str, storage: str) -> PurgeEpoch:
    """Register the exact live issuer and profile before any reservation."""
    epoch = PurgeEpoch(binding, epoch_id, executor_id, storage)
    recheck_payload_binding(conn, binding)
    prior = select(epochs.c.epoch_id).where(
        or_(
            and_(epochs.c.namespace == binding.namespace, epochs.c.epoch_id == epoch_id),
            and_(epochs.c.executor_id == executor_id, epochs.c.state == PayloadEpochState.OPEN),
        )
    )
    if conn.scalar(prior.limit(1).with_for_update()) is not None:
        raise PayloadIssuanceError("Payload epoch or open executor already registered")
    with conn.begin_nested():
        values: dict[str, _InsertValue] = {
            "namespace": binding.namespace,
            "epoch_id": epoch_id,
            "executor_id": executor_id,
            "storage": storage,
            "state": PayloadEpochState.OPEN,
            "opened_at": read_landscape_decision_time(conn),
            "closed_at": None,
            "close_id": None,
        }
        _require_insert(conn.execute(epochs.insert().values(values).returning(epochs)).mappings().all(), values)
    return epoch


def _confirm_epoch(conn: Connection, epoch: PurgeEpoch, *, close_id: str | None, historical: bool = False) -> bool:
    """Readback is for a new transaction, never the writer's own uncommitted row."""
    if not isinstance(epoch, PurgeEpoch):
        raise PayloadIssuanceError("Expected a payload epoch")
    options = conn.get_execution_options()
    if WRITE_INTENT_OPTION in options and options[WRITE_INTENT_OPTION] is True:
        return False
    binding = epoch.binding
    statement = (
        select(epochs.c.epoch_id)
        .join(namespaces, namespaces.c.namespace == epochs.c.namespace)
        .join(stores, stores.c.store_id == namespaces.c.store_id)
        .where(
            _epoch_key(epoch),
            namespaces.c.state == PayloadProvisioningState.READY,
            namespaces.c.schema_epoch == SQLITE_SCHEMA_EPOCH,
            namespaces.c.root_id == binding.root_id,
            stores.c.store_id == binding.store_id,
            stores.c.singleton_id == 1,
        )
    )
    if not historical:
        statement = statement.where(
            epochs.c.state == (PayloadEpochState.OPEN if close_id is None else PayloadEpochState.CLOSED),
            epochs.c.close_id == close_id,
        )
    return conn.scalar(statement) == epoch.epoch_id


def confirm_epoch_on(conn: Connection, epoch: PurgeEpoch) -> bool:
    return _confirm_epoch(conn, epoch, close_id=None)


def confirm_close_on(conn: Connection, epoch: PurgeEpoch, *, close_id: str) -> bool:
    _identifier(close_id)
    return _confirm_epoch(conn, epoch, close_id=close_id)


def _member_key(table: Table, binding: PayloadBinding, member: PurgeMember) -> ColumnElement[bool]:
    return and_(
        table.c.namespace == binding.namespace,
        table.c.work_id == member.work_id,
        table.c.sha256 == member.sha256,
        table.c.incarnation == member.incarnation,
    )


def _digest_key(binding: PayloadBinding, member: PurgeMember) -> ColumnElement[bool]:
    return and_(digests.c.namespace == binding.namespace, digests.c.sha256 == member.sha256)


def _reserved_digest(reservation: Reservation) -> ColumnElement[bool]:
    return and_(
        _digest_key(reservation.epoch.binding, reservation.member),
        digests.c.incarnation == reservation.member.incarnation,
        digests.c.state == PayloadDigestState.DELETING,
        digests.c.purge_epoch == reservation.epoch.epoch_id,
        digests.c.byte_receipt == reservation.original_receipt,
        digests.c.protection_hint == reservation.original_hint,
    )


def _origin(reservation: Reservation) -> ColumnElement[bool]:
    return and_(
        _member_key(reservations, reservation.epoch.binding, reservation.member),
        reservations.c.origin == reservation.origin,
        reservations.c.original_receipt == reservation.original_receipt,
        reservations.c.original_hint == reservation.original_hint,
    )


def _held(reservation: Reservation) -> ColumnElement[bool]:
    return and_(
        _origin(reservation),
        reservations.c.epoch_id == reservation.epoch.epoch_id,
        reservations.c.state == PayloadReservationState.HELD,
    )


def _seed_due(binding: PayloadBinding, plan: RowMapping) -> ColumnElement[bool]:
    return and_(
        retirements.c.namespace == binding.namespace,
        retirements.c.sha256 == plan["seed_sha256"],
        retirements.c.incarnation == plan["seed_incarnation"],
        retirements.c.work_id == plan["work_id"],
        retirements.c.state == PayloadDueState.DUE,
    )


def _require_plan(
    conn: Connection, binding: PayloadBinding, key: PurgeMember, *, initial: bool = False, admitted: bool = False
) -> RowMapping:
    plan = (
        conn.execute(select(work).where(work.c.namespace == binding.namespace, work.c.work_id == key.work_id).with_for_update())
        .mappings()
        .one_or_none()
    )
    if plan is None or plan["state"] not in (PayloadWorkState.APPROVED, PayloadWorkState.ADMITTED):
        raise PayloadIssuanceError("Expected approved live work")
    if plan["verified_count"] != plan["member_count"] or (initial and plan["state"] != PayloadWorkState.APPROVED):
        raise PayloadIssuanceError("Expected complete approval before reservation")
    if admitted and plan["state"] != PayloadWorkState.ADMITTED:
        raise PayloadIssuanceError("Expected admitted work before issuance")
    if plan["kind"] == PayloadWorkKind.PURGE:
        from elspeth.core.payload_ledger.closure import require_seed_on

        require_seed_on(
            conn,
            binding,
            work_id=key.work_id,
            sha256=plan["seed_sha256"],
            incarnation=plan["seed_incarnation"],
            cutoff=_utc(plan["cutoff"]),
        )
    elif plan["kind"] != PayloadWorkKind.RECONCILE or plan["member_count"] != 1:
        raise PayloadIssuanceError("Reconciliation requires an exact singleton")
    member = conn.execute(select(members).where(_member_key(members, binding, key)).with_for_update()).mappings().one_or_none()
    expected = PayloadMemberState.VERIFIED if initial else PayloadMemberState.RESERVED
    if member is None or member["state"] != expected or member["discovery_ordinal"] >= plan["member_count"]:
        raise PayloadIssuanceError("Expected an exact current payload member")
    seed = (plan["seed_sha256"], plan["seed_incarnation"])
    if (member["discovery_ordinal"] == 0) != (seed == (key.sha256, key.incarnation)):
        raise PayloadIssuanceError("Unexpected work seed")
    if (
        admitted
        and conn.scalar(
            select(members.c.sha256)
            .where(
                members.c.work_id == key.work_id,
                members.c.state.not_in((PayloadMemberState.RESERVED, PayloadMemberState.SETTLED, PayloadMemberState.DISPOSED)),
            )
            .limit(1)
        )
        is not None
    ):
        raise PayloadIssuanceError("Incomplete admission of payload group")
    return plan


def _quarantined(conn: Connection, binding: PayloadBinding, key: PurgeMember) -> bool:
    # A discrepancy on any member blocks new effects throughout this work.
    return (
        conn.scalar(
            select(quarantine.c.original_event_id)
            .join(members, and_(members.c.namespace == quarantine.c.namespace, members.c.sha256 == quarantine.c.sha256))
            .where(members.c.namespace == binding.namespace, members.c.work_id == key.work_id, quarantine.c.clearance_event_id.is_(None))
            .limit(1)
        )
        is not None
    )


class _ReserveFields(TypedDict):
    revision: int
    planner_id: str


class _TransferFields(TypedDict):
    previous_epoch: str
    resolved_issuance: str | None


class _OutcomeFields(TypedDict):
    physical_removals: int
    removed_bytes: int | None
    errno: int | None


class _ResolvedFields(TypedDict):
    successor_epoch: str


def _decision(
    conn: Connection,
    reservation: Reservation,
    action: str,
    operation_id: str,
    recorded_at: datetime,
    *,
    issuance_id: str | None = None,
    details: _ReserveFields | _TransferFields | _OutcomeFields | _ResolvedFields | None = None,
) -> None:
    key, epoch = reservation.member, reservation.epoch
    body = {
        "action": action,
        "work_id": key.work_id,
        "incarnation": key.incarnation,
        "epoch_id": epoch.epoch_id,
        "storage": epoch.storage,
        "origin": reservation.origin.value,
        "original_receipt": reservation.original_receipt,
        "original_hint": reservation.original_hint,
    }
    if issuance_id is not None:
        body["issuance_id"] = issuance_id
    if details is not None:
        body.update(details)
    evidence: dict[str, _InsertValue] = {
        "event_id": uuid4().hex,
        "namespace": epoch.binding.namespace,
        "sha256": key.sha256,
        "event_kind": PayloadAuditEventKind.DECISION,
        "operation_id": operation_id,
        "actor_id": epoch.executor_id,
        "recorded_at": recorded_at,
        "evidence_json": json.dumps(body, sort_keys=True),
    }
    _require_insert(conn.execute(events.insert().values(evidence).returning(events)).mappings().all(), evidence)


def reserve_on(
    conn: Connection, binding: PayloadBinding, epoch: PurgeEpoch, member: PurgeMember, *, planner_id: str, revision: int
) -> Reservation:
    """Reserve one approved member under a fresh source recount and namespace lock."""
    from elspeth.core.payload_ledger.protection import require_unprotected_on

    if not isinstance(member, PurgeMember):
        raise PayloadIssuanceError("Expected a payload work member")
    _identifier(planner_id, 128)
    _version(revision)
    recheck_payload_binding(conn, binding)
    digest = conn.execute(select(digests).where(_digest_key(binding, member)).with_for_update()).mappings().one_or_none()
    _require_epoch(conn, binding, epoch)
    plan = _require_plan(conn, binding, member, initial=True)
    if plan["planner_id"] != planner_id or plan["revision"] != revision:
        raise PayloadIssuanceError("Stale payload planner")
    if digest is None:
        reservation = Reservation(epoch, member, PayloadReservationOrigin.ABSENT, None, 0)
    else:
        if digest["incarnation"] != member.incarnation or digest["state"] not in (PayloadDigestState.ACTIVE, PayloadDigestState.DELETED):
            raise PayloadIssuanceError("Conflicting digest incarnation or reservation")
        reservation = Reservation(
            epoch, member, PayloadReservationOrigin(digest["state"]), digest["byte_receipt"], digest["protection_hint"]
        )
    if plan["kind"] == PayloadWorkKind.PURGE and reservation.origin is not PayloadReservationOrigin.ACTIVE:
        raise PayloadIssuanceError("Only reconcile may reserve a missing or deleted digest")
    if _quarantined(conn, binding, member):
        raise PayloadIssuanceError("Payload group is quarantined")
    require_unprotected_on(conn, binding, sha256=member.sha256, incarnation=member.incarnation, work_id=member.work_id)
    now = read_landscape_decision_time(conn)
    with conn.begin_nested():
        if digest is None:
            initial: dict[str, _InsertValue] = {
                "namespace": binding.namespace,
                "sha256": member.sha256,
                "state": PayloadDigestState.DELETING,
                "incarnation": member.incarnation,
                "byte_receipt": None,
                "protection_hint": 0,
                "purge_epoch": epoch.epoch_id,
            }
            _require_insert(conn.execute(digests.insert().values(initial).returning(digests)).mappings().all(), initial)
        else:
            _require_change(
                conn.execute(
                    digests.update()
                    .where(
                        _digest_key(binding, member),
                        digests.c.incarnation == member.incarnation,
                        digests.c.state == digest["state"],
                        digests.c.purge_epoch.is_(None),
                    )
                    .values(state=PayloadDigestState.DELETING, purge_epoch=epoch.epoch_id)
                ).rowcount
            )
        held: dict[str, _InsertValue] = {
            "namespace": binding.namespace,
            "work_id": member.work_id,
            "sha256": member.sha256,
            "incarnation": member.incarnation,
            "epoch_id": epoch.epoch_id,
            "origin": reservation.origin,
            "original_hint": reservation.original_hint,
            "original_receipt": reservation.original_receipt,
            "state": PayloadReservationState.HELD,
            "reserved_at": now,
            "disposition_id": None,
            "disposed_at": None,
        }
        _require_insert(conn.execute(reservations.insert().values(held).returning(reservations)).mappings().all(), held)
        _require_change(
            conn.execute(
                members.update()
                .where(_member_key(members, binding, member), members.c.state == PayloadMemberState.VERIFIED)
                .values(state=PayloadMemberState.RESERVED)
            ).rowcount
        )
        _decision(conn, reservation, "reserve", member.work_id, now, details={"revision": revision, "planner_id": planner_id})
    return reservation


def _locked_reservation(
    conn: Connection, binding: PayloadBinding, reservation: Reservation, *, admitted: bool = False, allow_closed: bool = False
) -> RowMapping:
    if not isinstance(reservation, Reservation) or reservation.epoch.binding != binding:
        raise PayloadIssuanceError("Expected the bound payload reservation")
    if conn.scalar(select(digests.c.sha256).where(_reserved_digest(reservation)).with_for_update()) is None:
        raise PayloadIssuanceError("Stale digest or epoch")
    _require_epoch(conn, binding, reservation.epoch, allow_closed=allow_closed)
    plan = _require_plan(conn, binding, reservation.member, admitted=admitted)
    if conn.scalar(select(reservations.c.sha256).where(_held(reservation)).with_for_update()) is None:
        raise PayloadIssuanceError("Stale payload reservation or origin")
    return plan


def confirm_reservation_on(conn: Connection, reservation: Reservation) -> bool:
    if not isinstance(reservation, Reservation):
        raise PayloadIssuanceError("Expected a payload reservation")
    key, epoch = reservation.member, reservation.epoch
    return (
        confirm_epoch_on(conn, epoch)
        and conn.scalar(select(digests.c.sha256).where(_reserved_digest(reservation))) == key.sha256
        and conn.scalar(select(reservations.c.sha256).where(_held(reservation))) == key.sha256
        and conn.scalar(select(members.c.state).where(_member_key(members, epoch.binding, key))) == PayloadMemberState.RESERVED
    )


def _permit_key(permit: Issuance) -> ColumnElement[bool]:
    key, epoch = permit.reservation.member, permit.reservation.epoch
    return and_(
        _member_key(permits, epoch.binding, key),
        permits.c.issuance_id == permit.issuance_id,
        permits.c.epoch_id == epoch.epoch_id,
        permits.c.executor_id == epoch.executor_id,
        permits.c.issued_at == permit.issued_at,
    )


def _new_permit(conn: Connection, reservation: Reservation, issuance_id: str, *, retry: bool = False) -> Issuance:
    epoch, key = reservation.epoch, reservation.member
    if _quarantined(conn, epoch.binding, key):
        raise PayloadIssuanceError("Payload group is quarantined")
    conflicts = select(permits.c.issuance_id).where(
        permits.c.state == PayloadPermitState.ISSUING,
        or_(
            permits.c.executor_id == epoch.executor_id,
            and_(permits.c.namespace == epoch.binding.namespace, permits.c.sha256 == key.sha256),
            and_(permits.c.work_id == key.work_id, permits.c.sha256 == key.sha256),
        ),
    )
    previous = select(permits.c.issuance_id).where(_member_key(permits, epoch.binding, key), permits.c.epoch_id == epoch.epoch_id)
    if conn.scalar(conflicts.limit(1)) is not None or (not retry and conn.scalar(previous.limit(1)) is not None):
        raise PayloadIssuanceError("Outstanding permit or prior issuance in this epoch")
    if conn.scalar(select(permits.c.issuance_id).where(permits.c.issuance_id == issuance_id)) is not None:
        raise PayloadIssuanceError("Reused payload issuance ID")
    now = read_landscape_decision_time(conn)
    permit = Issuance(reservation, issuance_id, now)
    values: dict[str, _InsertValue] = {
        "issuance_id": issuance_id,
        "namespace": epoch.binding.namespace,
        "work_id": key.work_id,
        "sha256": key.sha256,
        "incarnation": key.incarnation,
        "epoch_id": epoch.epoch_id,
        "executor_id": epoch.executor_id,
        "issued_at": now,
        "state": PayloadPermitState.ISSUING,
        "disposition_id": None,
        "disposed_at": None,
        "proof_json": None,
    }
    _require_insert(conn.execute(permits.insert().values(values).returning(permits)).mappings().all(), values)
    _decision(conn, reservation, "issue", issuance_id, now)
    return permit


def issue_on(conn: Connection, binding: PayloadBinding, reservation: Reservation, *, issuance_id: str) -> Issuance:
    """Insert a single permit. The result still requires durable confirmation."""
    _identifier(issuance_id)
    recheck_payload_binding(conn, binding)
    _locked_reservation(conn, binding, reservation, admitted=True)
    with conn.begin_nested():
        return _new_permit(conn, reservation, issuance_id)


def confirm_pending_on(conn: Connection, issuance: Issuance) -> bool:
    """Confirm an outstanding request for disposition, including after quarantine."""
    if not isinstance(issuance, Issuance):
        raise PayloadIssuanceError("Expected a payload permit")
    reservation = issuance.reservation
    return (
        confirm_reservation_on(conn, reservation)
        and conn.scalar(select(permits.c.state).where(_permit_key(issuance))) == PayloadPermitState.ISSUING
        and conn.scalar(select(work.c.state).where(work.c.work_id == reservation.member.work_id)) == PayloadWorkState.ADMITTED
    )


def confirm_issuance_on(conn: Connection, issuance: Issuance) -> bool:
    """Dispatch requires both the exact commit and an unblocked work group."""
    return confirm_pending_on(conn, issuance) and not _quarantined(conn, issuance.reservation.epoch.binding, issuance.reservation.member)


_TERMINAL = (PayloadPermitState.REMOVED, PayloadPermitState.ABSENT, PayloadPermitState.LOGICAL)


def confirm_disposition_on(conn: Connection, issuance: Issuance, *, state: PayloadPermitState, disposition_id: str) -> bool:
    """Match the historical receipt even after transfer, close or a new incarnation."""
    _identifier(disposition_id)
    if not isinstance(issuance, Issuance) or not isinstance(state, PayloadPermitState) or state is PayloadPermitState.ISSUING:
        raise PayloadIssuanceError("Expected a disposed payload issuance")
    reservation = issuance.reservation
    epoch, member = reservation.epoch, reservation.member
    if not _confirm_epoch(conn, epoch, close_id=None, historical=True):
        return False
    statement = (
        select(permits.c.issuance_id)
        .join_from(permits, reservations)
        .where(_permit_key(issuance), _origin(reservation), permits.c.state == state, permits.c.disposition_id == disposition_id)
    )
    if state in _TERMINAL:
        statement = statement.join_from(reservations, members).where(
            reservations.c.epoch_id == epoch.epoch_id,
            reservations.c.state == PayloadReservationState.SETTLED,
            reservations.c.disposition_id == disposition_id,
            reservations.c.disposed_at == permits.c.disposed_at,
            members.c.state.in_((PayloadMemberState.SETTLED, PayloadMemberState.DISPOSED)),
            members.c.terminal_id == disposition_id,
            members.c.settled_at == permits.c.disposed_at,
        )
    if state is PayloadPermitState.LOGICAL:
        statement = statement.join_from(permits, nominations).where(
            nominations.c.namespace == epoch.binding.namespace,
            nominations.c.sha256 == member.sha256,
            nominations.c.incarnation == member.incarnation,
            nominations.c.nominated_at == permits.c.disposed_at,
        )
    return conn.scalar(statement) == issuance.issuance_id


def pending_issuance_on(conn: Connection, binding: PayloadBinding, reservation: Reservation) -> Issuance | None:
    """Read the locked request for recovery. A reconstructed permit may never dispatch."""
    recheck_payload_binding(conn, binding)
    plan = _locked_reservation(conn, binding, reservation, allow_closed=True)
    key, epoch = reservation.member, reservation.epoch
    active = (
        conn.execute(
            select(permits)
            .where(
                permits.c.namespace == binding.namespace,
                permits.c.sha256 == key.sha256,
                permits.c.state == PayloadPermitState.ISSUING,
            )
            .with_for_update()
        )
        .mappings()
        .one_or_none()
    )
    if active is None:
        return None
    _require_epoch(conn, binding, epoch)
    if (
        plan["state"] != PayloadWorkState.ADMITTED
        or active["work_id"] != key.work_id
        or active["incarnation"] != key.incarnation
        or active["epoch_id"] != epoch.epoch_id
        or active["executor_id"] != epoch.executor_id
    ):
        raise PayloadIssuanceError("Outstanding request does not match the current reservation")
    return Issuance(reservation, active["issuance_id"], _utc(active["issued_at"]))


def _require_issuing(conn: Connection, binding: PayloadBinding, permit: Issuance) -> None:
    if not isinstance(permit, Issuance):
        raise PayloadIssuanceError("Expected a payload permit")
    recheck_payload_binding(conn, binding)
    _locked_reservation(conn, binding, permit.reservation, admitted=True)
    if conn.scalar(select(permits.c.state).where(_permit_key(permit)).with_for_update()) != PayloadPermitState.ISSUING:
        raise PayloadIssuanceError("Expected the exact outstanding payload permit")


def _dispose(
    conn: Connection,
    permit: Issuance,
    state: PayloadPermitState,
    disposition_id: str,
    now: datetime,
    *,
    proof_json: str | None = None,
    details: _OutcomeFields | _ResolvedFields | None = None,
) -> None:
    _identifier(disposition_id)
    _require_change(
        conn.execute(
            permits.update()
            .where(_permit_key(permit), permits.c.state == PayloadPermitState.ISSUING)
            .values(state=state, disposition_id=disposition_id, disposed_at=now, proof_json=proof_json)
        ).rowcount
    )
    _decision(conn, permit.reservation, state.value, disposition_id, now, issuance_id=permit.issuance_id, details=details)


def certify_unsent_on(conn: Connection, binding: PayloadBinding, unsent: CertifiedUnsent, *, disposition_id: str) -> None:
    """Only the joined issuer can establish local non-dispatch."""
    from elspeth.core.payload_ledger.effects import CertifiedUnsent

    if not isinstance(unsent, CertifiedUnsent):
        raise PayloadIssuanceError("Expected a joined payload issuer's unsent certificate")
    unsent.require_unsent()
    _require_issuing(conn, binding, unsent.issuance)
    with conn.begin_nested():
        _dispose(conn, unsent.issuance, PayloadPermitState.UNSENT, disposition_id, read_landscape_decision_time(conn))


def _require_outcome(conn: Connection, binding: PayloadBinding, outcome: DefinitiveOutcome) -> None:
    from elspeth.core.payload_ledger.effects import DefinitiveOutcome, StorageProfile

    if not isinstance(outcome, DefinitiveOutcome) or not isinstance(outcome.storage, StorageProfile):
        raise PayloadIssuanceError("Expected the original payload issuer's definitive result")
    outcome.require_definitive()
    _require_issuing(conn, binding, outcome.issuance)
    state = outcome.state
    if not isinstance(state, PayloadPermitState) or type(outcome.physical_removals) is not int:
        raise PayloadIssuanceError("Expected exact payload outcome fields")
    if state is PayloadPermitState.REMOVED:
        if (
            outcome.physical_removals != 1
            or (outcome.removed_bytes is not None and (type(outcome.removed_bytes) is not int or outcome.removed_bytes < 0))
            or outcome.errno is not None
        ):
            raise PayloadIssuanceError("Invalid physical payload removal evidence")
        return
    if (
        outcome.physical_removals
        or type(outcome.removed_bytes) is not int
        or outcome.removed_bytes != 0
        or type(outcome.errno) is not int
        or outcome.errno <= 0
    ):
        raise PayloadIssuanceError("Invalid non-removal payload disposition")
    missing = PayloadPermitState.ABSENT if outcome.storage is StorageProfile.LOCAL else PayloadPermitState.LOGICAL
    if state is not (missing if outcome.errno == errno.ENOENT else PayloadPermitState.FAILED):
        raise PayloadIssuanceError("Payload outcome disagrees with storage disposition")


def _record_outcome(conn: Connection, outcome: DefinitiveOutcome, disposition_id: str) -> None:
    permit = outcome.issuance
    now = read_landscape_decision_time(conn)
    _dispose(
        conn,
        permit,
        outcome.state,
        disposition_id,
        now,
        details={"physical_removals": outcome.physical_removals, "removed_bytes": outcome.removed_bytes, "errno": outcome.errno},
    )
    if outcome.state is PayloadPermitState.FAILED:
        return
    reservation = permit.reservation
    key, binding = reservation.member, reservation.epoch.binding
    _require_change(
        conn.execute(
            digests.update()
            .where(_reserved_digest(reservation))
            .values(
                state=PayloadDigestState.DELETED,
                purge_epoch=None,
                byte_receipt=None,
                protection_hint=0,
            )
        ).rowcount
    )
    _require_change(
        conn.execute(
            reservations.update()
            .where(_held(reservation))
            .values(
                state=PayloadReservationState.SETTLED,
                disposition_id=disposition_id,
                disposed_at=now,
            )
        ).rowcount
    )
    _require_change(
        conn.execute(
            members.update()
            .where(_member_key(members, binding, key), members.c.state == PayloadMemberState.RESERVED)
            .values(state=PayloadMemberState.SETTLED, terminal_id=disposition_id, settled_at=now)
        ).rowcount
    )
    if outcome.state is PayloadPermitState.LOGICAL:
        nomination: dict[str, _InsertValue] = {
            "issuance_id": permit.issuance_id,
            "namespace": binding.namespace,
            "sha256": key.sha256,
            "incarnation": key.incarnation,
            "nominated_at": now,
            "reconciled_at": None,
            "reconciled_by": None,
        }
        _require_insert(conn.execute(nominations.insert().values(nomination).returning(nominations)).mappings().all(), nomination)


def settle_on(conn: Connection, binding: PayloadBinding, outcome: DefinitiveOutcome, *, disposition_id: str) -> None:
    """Record a definitive result even after quarantine. Failure retains the reservation."""
    _require_outcome(conn, binding, outcome)
    with conn.begin_nested():
        _record_outcome(conn, outcome, disposition_id)


def retry_on(conn: Connection, binding: PayloadBinding, outcome: DefinitiveOutcome, *, disposition_id: str, issuance_id: str) -> Issuance:
    """A definite failure and its replacement permit are one atomic decision."""
    _identifier(issuance_id)
    _require_outcome(conn, binding, outcome)
    if outcome.state is not PayloadPermitState.FAILED:
        raise PayloadIssuanceError("Only a definite unsuccessful request permits retry")
    with conn.begin_nested():
        _record_outcome(conn, outcome, disposition_id)
        return _new_permit(conn, outcome.issuance.reservation, issuance_id, retry=True)


def _reservation_from_row(epoch: PurgeEpoch, row: RowMapping) -> Reservation:
    member = PurgeMember(row["work_id"], row["sha256"], row["incarnation"])
    return Reservation(
        epoch,
        member,
        PayloadReservationOrigin(row["origin"]),
        row["original_receipt"],
        row["original_hint"],
    )


def held_reservations_on(
    conn: Connection, binding: PayloadBinding, *, work_id: str, limit: int, after_sha256: str | None = None
) -> tuple[Reservation, ...]:
    """Bounded recovery candidates. Every transfer or permit rechecks ownership."""
    _identifier(work_id)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise PayloadIssuanceError("Expected a payload reservation page size between 1 and 100")
    recheck_payload_binding(conn, binding)
    statement = (
        select(reservations, epochs.c.executor_id, epochs.c.storage)
        .join(epochs)
        .where(
            reservations.c.namespace == binding.namespace,
            reservations.c.work_id == work_id,
            reservations.c.state == PayloadReservationState.HELD,
        )
        .order_by(reservations.c.sha256)
        .limit(limit)
    )
    if after_sha256 is not None:
        if type(after_sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", after_sha256) is None:
            raise PayloadIssuanceError("Invalid payload reservation cursor")
        statement = statement.where(reservations.c.sha256 > after_sha256)
    return tuple(
        _reservation_from_row(PurgeEpoch(binding, row["epoch_id"], row["executor_id"], row["storage"]), row)
        for row in conn.execute(statement).mappings()
    )


def _return_member(conn: Connection, reservation: Reservation, disposition_id: str, now: datetime) -> None:
    """Give one held member back in the state it was reserved from."""
    key, binding = reservation.member, reservation.epoch.binding
    # DELETED records a removal, or an absence that was seen. Nothing was removed here, so only a digest that was
    # DELETED before says it again. A file without a record keeps a row with no receipt, no protection and no
    # acquisition, which a listing takes for no record (leftovers._unaccounted).
    state = PayloadDigestState.DELETED if reservation.origin is PayloadReservationOrigin.DELETED else PayloadDigestState.ACTIVE
    _require_change(conn.execute(digests.update().where(_reserved_digest(reservation)).values(state=state, purge_epoch=None)).rowcount)
    _require_change(
        conn.execute(
            reservations.update()
            .where(_held(reservation))
            .values(
                state=PayloadReservationState.RETURNED,
                disposition_id=disposition_id,
                disposed_at=now,
            )
        ).rowcount
    )
    _require_change(
        conn.execute(
            members.update()
            .where(_member_key(members, binding, key), members.c.state == PayloadMemberState.RESERVED)
            .values(state=PayloadMemberState.RELEASED)
        ).rowcount
    )
    _decision(conn, reservation, "return", disposition_id, now)


def _return_unissued(conn: Connection, reservation: Reservation, close_id: str, now: datetime) -> None:
    key, binding = reservation.member, reservation.epoch.binding
    plan = _locked_reservation(conn, binding, reservation)
    if (
        plan["member_count"] != 1
        or conn.scalar(select(permits.c.issuance_id).where(_member_key(permits, binding, key)).limit(1)) is not None
    ):
        raise PayloadIssuanceError("Only a never-issued singleton may be returned")
    _return_member(conn, reservation, close_id, now)
    if plan["kind"] == PayloadWorkKind.PURGE:
        _require_change(
            conn.execute(
                retirements.update().where(_seed_due(binding, plan)).values(work_id=None, revision=retirements.c.revision + 1)
            ).rowcount
        )
    _require_change(
        conn.execute(
            work.update()
            .where(
                work.c.namespace == binding.namespace,
                work.c.work_id == key.work_id,
                work.c.member_count == 1,
                work.c.state == plan["state"],
                work.c.revision == plan["revision"],
                work.c.planner_id == plan["planner_id"],
            )
            .values(state=PayloadWorkState.WITHDRAWN, completed_at=now)
        ).rowcount
    )


def _issued_before(work_id: str) -> Select[tuple[str]]:
    """Members with content of their own which ever had a permit, in any epoch and state.

    A file that no record names can stand as ACTIVE without a receipt after an earlier return. There is nothing
    to verify it against, and nothing relies on it.
    """
    p = and_(
        permits.c.work_id == reservations.c.work_id,
        permits.c.sha256 == reservations.c.sha256,
        permits.c.incarnation == reservations.c.incarnation,
    )
    return select(reservations.c.sha256).where(
        reservations.c.work_id == work_id,
        reservations.c.state == PayloadReservationState.HELD,
        reservations.c.origin == PayloadReservationOrigin.ACTIVE,
        reservations.c.original_receipt.is_not(None),
        select(permits.c.issuance_id).where(p).exists(),
    )


def _removal_begun(conn: Connection, work_id: str) -> bool:
    """An outstanding permit can still remove a file. A settled member already lost it."""
    outstanding = select(permits.c.issuance_id).where(permits.c.work_id == work_id, permits.c.state == PayloadPermitState.ISSUING)
    settled = select(members.c.sha256).where(
        members.c.work_id == work_id, members.c.state.in_((PayloadMemberState.SETTLED, PayloadMemberState.DISPOSED))
    )
    return conn.scalar(outstanding.limit(1)) is not None or conn.scalar(settled.limit(1)) is not None


def returnable_on(conn: Connection, binding: PayloadBinding, *, work_id: str) -> tuple[str, ...] | None:
    """Name the files to verify before a return, or None if the group must stay held."""
    _identifier(work_id)
    recheck_payload_binding(conn, binding)
    if _removal_begun(conn, work_id):
        return None
    return tuple(conn.scalars(_issued_before(work_id).order_by(reservations.c.sha256)))


def return_page_on(conn: Connection, binding: PayloadBinding, *, work_id: str, verified: frozenset[str], limit: int) -> None:
    """Give back one page of a group which removed nothing.

    The first released member bars every later permit of its group. The caller
    has verified the file of each member with an earlier permit, under the
    exclusive arbitration it still holds.
    """
    page = held_reservations_on(conn, binding, work_id=work_id, limit=limit)
    if _removal_begun(conn, work_id):
        raise PayloadIssuanceError("A group whose removal has begun cannot be returned")
    if not verified.issuperset(conn.scalars(_issued_before(work_id))):
        raise PayloadIssuanceError("Content with an earlier permit requires its verified file")
    now = read_landscape_decision_time(conn)
    for reservation in page:
        _return_member(conn, reservation, work_id, now)


def close_epoch_on(conn: Connection, binding: PayloadBinding, joined: JoinedIssuer, *, close_id: str) -> None:
    """Join first, then atomically close and return only never-issued singletons."""
    from elspeth.core.payload_ledger.effects import JoinedIssuer

    _identifier(close_id)
    if not isinstance(joined, JoinedIssuer):
        raise PayloadIssuanceError("Expected the joined payload executor")
    joined.require_joined()
    epoch = joined.epoch
    recheck_payload_binding(conn, binding)
    _require_epoch(conn, binding, epoch)
    outstanding = select(permits.c.issuance_id).where(
        permits.c.namespace == binding.namespace,
        permits.c.epoch_id == epoch.epoch_id,
        permits.c.state == PayloadPermitState.ISSUING,
    )
    if conn.scalar(outstanding.limit(1).with_for_update()) is not None:
        raise PayloadIssuanceError("Payload issuer has an unresolved request")
    # This is deliberately a history probe, with no state or epoch filter.
    ever_issued = (
        select(permits.c.issuance_id)
        .where(
            permits.c.work_id == reservations.c.work_id,
            permits.c.sha256 == reservations.c.sha256,
            permits.c.incarnation == reservations.c.incarnation,
        )
        .exists()
    )
    candidates = (
        select(reservations)
        .join(work, work.c.work_id == reservations.c.work_id)
        .where(
            reservations.c.namespace == binding.namespace,
            reservations.c.epoch_id == epoch.epoch_id,
            reservations.c.state == PayloadReservationState.HELD,
            work.c.member_count == 1,
            ~ever_issued,
        )
        .order_by(reservations.c.work_id, reservations.c.sha256)
        .limit(joined.batch_limit + 1)
        .with_for_update()
    )
    rows = conn.execute(candidates).mappings().all()
    if len(rows) > joined.batch_limit:
        raise PayloadIssuanceError("Too many payload returns for one atomic close")
    now = read_landscape_decision_time(conn)
    with conn.begin_nested():
        for row in rows:
            _return_unissued(conn, _reservation_from_row(epoch, row), close_id, now)
        _require_change(
            conn.execute(
                epochs.update()
                .where(_epoch_key(epoch), epochs.c.state == PayloadEpochState.OPEN)
                .values(state=PayloadEpochState.CLOSED, close_id=close_id, closed_at=now)
            ).rowcount
        )


@dataclass(frozen=True, slots=True)
class VerifiedExecutorExit:
    """An authenticated local verifier result, never an operator-supplied liveness hint."""

    epoch: PurgeEpoch
    verifier_id: str
    receipt_id: str
    machine_id: InitVar[str]
    boot_id: InitVar[str]
    pid_namespace: InitVar[int]
    pid: InitVar[int]
    start_ticks: InitVar[int]
    nonce: InitVar[str]

    def __post_init__(self, machine_id: str, boot_id: str, pid_namespace: int, pid: int, start_ticks: int, nonce: str) -> None:
        from elspeth.core.payload_ledger.effects import local_executor_id

        if not isinstance(self.epoch, PurgeEpoch) or self.epoch.storage != "local":
            raise PayloadIssuanceError("Executor death verification requires a qualified local profile")
        _identifier(self.verifier_id, 128)
        _identifier(self.receipt_id)
        identity = local_executor_id(
            machine_id=machine_id,
            boot_id=boot_id,
            pid_namespace=pid_namespace,
            pid=pid,
            start_ticks=start_ticks,
            nonce=nonce,
        )
        if identity != self.epoch.executor_id:
            raise PayloadIssuanceError("Exited executor does not match the registered process incarnation")


@dataclass(frozen=True, slots=True)
class VerifiedRequestDrain:
    """Independent verification that this request and its resends cannot arrive."""

    issuance: Issuance
    verifier_id: str
    exit_receipt_id: str
    receipt_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.issuance, Issuance):
            raise PayloadIssuanceError("Expected a specific verified request")
        _identifier(self.verifier_id, 128)
        _identifier(self.exit_receipt_id)
        _identifier(self.receipt_id)


@dataclass(frozen=True, slots=True)
class D17Proof:
    """Only upstream authenticated verifier results can attest exit and drain.

    Neither a timeout nor a reconstructed issuer is evidence. There is no
    shared-storage verifier in this implementation.
    """

    exit: VerifiedExecutorExit
    drain: VerifiedRequestDrain
    disposition_id: str

    def __post_init__(self) -> None:
        _identifier(self.disposition_id)
        if (
            not isinstance(self.exit, VerifiedExecutorExit)
            or not isinstance(self.drain, VerifiedRequestDrain)
            or self.exit.epoch != self.drain.issuance.reservation.epoch
            or self.drain.exit_receipt_id != self.exit.receipt_id
            or self.exit.receipt_id == self.drain.receipt_id
        ):
            raise PayloadIssuanceError("Expected matching executor death and request disposition evidence")

    def evidence(self, successor: PurgeEpoch) -> str:
        epoch = self.exit.epoch
        return json.dumps(
            {
                "storage": epoch.storage,
                "executor_id": epoch.executor_id,
                "epoch_id": epoch.epoch_id,
                "issuance_id": self.drain.issuance.issuance_id,
                "successor_epoch": successor.epoch_id,
                "successor_executor": successor.executor_id,
                "exit_verifier_id": self.exit.verifier_id,
                "exit_receipt_id": self.exit.receipt_id,
                "drain_verifier_id": self.drain.verifier_id,
                "drain_receipt_id": self.drain.receipt_id,
            },
            sort_keys=True,
        )


def transfer_on(
    conn: Connection,
    binding: PayloadBinding,
    reservation: Reservation,
    successor: PurgeEpoch,
    *,
    proof: D17Proof | None = None,
) -> Reservation:
    """Transfer one unfinished reservation. This never issues a successor permit."""
    outstanding = pending_issuance_on(conn, binding, reservation)
    _require_epoch(conn, binding, successor)
    previous, key = reservation.epoch, reservation.member
    if previous.epoch_id == successor.epoch_id or previous.executor_id == successor.executor_id or previous.storage != successor.storage:
        raise PayloadIssuanceError("Expected a distinct successor on the same storage")
    if _quarantined(conn, binding, key):
        raise PayloadIssuanceError("Payload group is quarantined")
    if outstanding is None:
        if proof is not None:
            raise PayloadIssuanceError("Unexpected request disposition evidence")
    elif not isinstance(proof, D17Proof) or proof.drain.issuance != outstanding:
        raise PayloadIssuanceError("Outstanding permit requires exact executor death and request disposition evidence")
    transferred = replace(reservation, epoch=successor)
    now = read_landscape_decision_time(conn)
    with conn.begin_nested():
        if proof is not None:
            _dispose(
                conn,
                proof.drain.issuance,
                PayloadPermitState.RESOLVED,
                proof.disposition_id,
                now,
                proof_json=proof.evidence(successor),
                details={"successor_epoch": successor.epoch_id},
            )
        _require_change(conn.execute(digests.update().where(_reserved_digest(reservation)).values(purge_epoch=successor.epoch_id)).rowcount)
        _require_change(conn.execute(reservations.update().where(_held(reservation)).values(epoch_id=successor.epoch_id)).rowcount)
        _decision(
            conn,
            transferred,
            "transfer",
            key.work_id,
            now,
            details={
                "previous_epoch": previous.epoch_id,
                "resolved_issuance": outstanding.issuance_id if outstanding is not None else None,
            },
        )
    return transferred


def confirm_transfer_on(conn: Connection, reservation: Reservation, *, proof: D17Proof) -> bool:
    """Read back both the proof-resolved old permit and its exact successor."""
    if not isinstance(proof, D17Proof) or not isinstance(reservation, Reservation):
        raise PayloadIssuanceError("Expected a payload transfer and its proof")
    permit = proof.drain.issuance
    return (
        replace(permit.reservation, epoch=reservation.epoch) == reservation
        and confirm_reservation_on(conn, reservation)
        and confirm_disposition_on(conn, permit, state=PayloadPermitState.RESOLVED, disposition_id=proof.disposition_id)
        and conn.scalar(select(permits.c.proof_json).where(_permit_key(permit))) == proof.evidence(reservation.epoch)
    )
