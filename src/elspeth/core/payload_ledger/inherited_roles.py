"""Validate inherited roles against source provenance and the target RUN header.

Source release retires the original protection. The target independently
protects the member through its own obligation. Historical field evidence
distinguishes source roles from local uses of identical bytes.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import ColumnElement, Connection, and_, select, tuple_

from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadAssociation,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadHolderKind,
    PinMember,
    UsePin,
)
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_associations_table as fields
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_pin_members_table as pin_members
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.admission import run_header_publication_keys
from elspeth.core.payload_ledger.inheritance import source_pin_id
from elspeth.core.payload_ledger.publication import _matching_claim


def _same_member() -> ColumnElement[bool]:
    f, o = fields.c, obligations.c
    return and_(f.publication_id == o.publication_id, f.namespace == o.namespace, f.sha256 == o.sha256, f.incarnation == o.incarnation)


def _owner(namespace: str, holder: HolderKey) -> ColumnElement[bool]:
    o = obligations.c
    return and_(o.namespace == namespace, o.kind == holder.kind, o.holder_id == holder.holder_id, o.generation == holder.generation)


def source_roles_on(conn: Connection, pin: UsePin, page: tuple[PinMember, ...]) -> tuple[PayloadAssociation, ...]:
    """Project every live role of a validated pin page, including repeated publications."""
    f, o = fields.c, obligations.c
    expected = {(m.sha256, m.incarnation) for m in page}
    query = (
        select(f.field_name, f.sha256, f.incarnation, f.critical)
        .join_from(fields, obligations, _same_member())
        .where(
            _owner(pin.namespace, pin.holder),
            o.retirement_id.is_(None),
            f.retirement_id.is_(None),
            tuple_(f.sha256, f.incarnation).in_(sorted(expected)),
        )
    )
    roles: dict[tuple[str, str], PayloadAssociation] = {}
    with conn.execute(query).yield_per(100) as rows:
        for row in rows:
            expected.discard((row.sha256, row.incarnation))
            key = row.field_name, row.sha256
            if key not in roles or row.critical:
                roles[key] = PayloadAssociation(row.field_name, row.sha256, row.critical)
    if expected:
        raise PayloadAuthorityError("Incomplete source associations for a pinned payload")
    return tuple(roles.values())


def _require_source_role(
    conn: Connection,
    namespace: str,
    holder: HolderKey,
    issued_at: datetime,
    ref: str,
    field_name: str,
    incarnation: int,
) -> None:
    # Retirement retains the historical association. Do not require the
    # source's claim, pin or RUN to remain active after transfer.
    f, p = fields.c, publications.c
    field = conn.scalar(
        select(f.field_name)
        .join_from(fields, obligations, _same_member())
        .join(publications, p.publication_id == f.publication_id)
        .where(
            _owner(namespace, holder),
            f.sha256 == ref,
            f.field_name == field_name,
            f.incarnation == incarnation,
            p.published_at <= issued_at,
        )
        .limit(1)
    )
    if field != field_name:
        raise PayloadAuthorityError("Role was not published by the pinned source")


def inherited_incarnation_on(
    conn: Connection,
    binding: PayloadBinding,
    authority: PayloadAuthority,
    *,
    ref: str,
    field_name: str,
    source_run_id: str,
) -> int:
    """Confirm a target's own live dependency and original handoff on the fenced connection."""
    r, h = runs.c, holders.c
    target = authority.holder
    row = conn.execute(
        select(r.run_mode, h.owner_id, h.request_id)
        .join_from(runs, holders, and_(h.kind == r.payload_holder_kind, h.holder_id == r.run_id, h.generation == r.payload_generation))
        .where(
            r.run_id == target.holder_id,
            r.replay_from_run_id == source_run_id,
            r.run_mode.in_((RunMode.REPLAY, RunMode.VERIFY)),
            h.namespace == binding.namespace,
            h.kind == target.kind,
            h.generation == target.generation,
            h.reservation_id == authority.reservation_id,
        )
    ).one_or_none()
    if row is None:
        raise PayloadAuthorityError("RUN does not inherit from this source")
    pin_id = source_pin_id(
        binding,
        holder=target,
        worker_id=row.owner_id,
        request_id=row.request_id,
        reservation_id=authority.reservation_id,
        mode=RunMode(row.run_mode),
    )
    publication_id, operation_id = run_header_publication_keys(authority.reservation_id)
    p, f, o, a = publications.c, fields.c, obligations.c, acquisitions.c
    pin, m = pins.c, pin_members.c
    transfer = conn.execute(
        select(f.incarnation, pin.generation, pin.issued_at)
        .join_from(fields, obligations, _same_member())
        .join(publications, p.publication_id == f.publication_id)
        .join(
            acquisitions,
            and_(a.attempt_id == o.attempt_id, a.namespace == o.namespace, a.sha256 == f.sha256, a.incarnation == f.incarnation),
        )
        .join(pin_members, and_(m.namespace == f.namespace, m.sha256 == f.sha256, m.incarnation == f.incarnation))
        .join(pins, and_(pin.pin_id == m.pin_id, pin.namespace == m.namespace))
        .where(
            _owner(binding.namespace, target),
            _matching_claim(),
            o.retirement_id.is_(None),
            p.publication_id == publication_id,
            p.operation_id == operation_id,
            p.owner_table == "runs",
            p.owner_key == target.holder_id,
            f.sha256 == ref,
            f.field_name == field_name,
            f.retirement_id.is_(None),
            a.supplied.is_(False),
            pin.pin_id == pin_id,
            pin.kind == PayloadHolderKind.RUN,
            pin.holder_id == source_run_id,
            pin.owner_id == authority.reservation_id,
        )
    ).one_or_none()
    if transfer is None:
        raise PayloadAuthorityError("No matching inherited role in the target RUN")
    incarnation = transfer.incarnation
    if type(incarnation) is not int or incarnation < 1:
        raise PayloadAuthorityError("Invalid inherited incarnation")
    source = HolderKey(PayloadHolderKind.RUN, source_run_id, transfer.generation)
    _require_source_role(conn, binding.namespace, source, transfer.issued_at, ref, field_name, incarnation)
    return incarnation
