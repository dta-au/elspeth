"""Bounded custody of published payloads on a caller's Landscape transaction.

A returned value describes a decision, never a credential. Use durable_transaction
with its exact readback before exposing a grant, making a copy or consuming an
import. Readback proves a commit, not permission to start another operation.
Closing a grant does not dispose of a pin or an accepted destination. The
retirement planner settles the exact published claims separately.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched, zip_longest
from typing import Any

from sqlalchemy import Connection, Row, Select, and_, func, or_, select

from elspeth.contracts.payload_admission import SealedAttempt
from elspeth.contracts.payload_identity import (
    _MAX_DURATION,
    HolderKey,
    ImportAcceptance,
    PayloadAssociation,
    PayloadAuthority,
    PayloadBinding,
    PayloadHolderKind,
    PayloadPinError,
    PayloadRunMode,
    PinMember,
    ShareGrant,
    UsePin,
    _check_digest,
    _check_members,
    _validate_id,
)
from elspeth.core.index_use import rows_in
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadClaimState, PayloadDigestState, PayloadHolderState
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_imports_table as imports
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_pin_members_table as pin_members
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger import bulk_rows
from elspeth.core.payload_ledger.attempts import require_seal_on
from elspeth.core.payload_ledger.authority import PREPARATION_RELEASED, _lock_holder, _require_writer, _utc
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.protection import frozen_claim, published_claim, require_unfrozen_on
from elspeth.core.payload_ledger.publication import PublicationReceipt, matches_publication_on, publish_on

_PAGE = 100


@dataclass(frozen=True, slots=True)
class GrantActivation:
    grant: ShareGrant
    opened_at: datetime
    publication: PublicationReceipt


def _lock_key(conn: Connection, binding: PayloadBinding, key: HolderKey) -> None:
    h = holders.c
    if (
        conn.scalar(
            select(h.generation)
            .where(h.namespace == binding.namespace, h.kind == key.kind, h.holder_id == key.holder_id, h.generation == key.generation)
            .with_for_update()
        )
        is None
    ):
        raise PayloadPinError("No matching pin holder")


def _lock_run(conn: Connection, source: HolderKey) -> None:
    if conn.scalar(select(runs.c.run_id).where(runs.c.run_id == source.holder_id).with_for_update()) is None:
        raise PayloadPinError("No source run")


def lock_pin_holder_on(conn: Connection, binding: PayloadBinding, holder: HolderKey) -> None:
    """Lock the run header (if any) and holder before taking namespace arbitration."""
    _require_writer(conn, binding)
    if not isinstance(holder, HolderKey):
        raise PayloadPinError("Expected an exact pin holder")
    if holder.kind is PayloadHolderKind.RUN:
        _lock_run(conn, holder)
    _lock_key(conn, binding, holder)


def lock_source_and_target_on(conn: Connection, binding: PayloadBinding, pin: UsePin, *, target: HolderKey) -> None:
    """Lock both generations in key order before the namespace in a copying RUN."""
    _require_writer(conn, binding)
    if (
        not isinstance(pin, UsePin)
        or pin.namespace != binding.namespace
        or pin.holder.kind is not PayloadHolderKind.RUN
        or not isinstance(target, HolderKey)
        or target.kind is not PayloadHolderKind.RUN
        or target.holder_id == pin.holder.holder_id
    ):
        raise PayloadPinError("Expected distinct source and target RUN holders")
    _lock_run(conn, pin.holder)
    for holder in sorted((pin.holder, target), key=lambda h: h.holder_id):
        _lock_key(conn, binding, holder)


def _grant_row(conn: Connection, grant: ShareGrant) -> Row[Any] | None:
    h, g = holders.c, grants.c
    return conn.execute(
        select(g.opened_at, g.closed_at, h.state, h.retirement_id, h.retired_at)
        .join_from(
            holders,
            grants,
            and_(
                h.kind == g.kind,
                h.holder_id == g.holder_id,
                h.generation == g.generation,
                h.namespace == g.namespace,
                h.expires_at == g.expires_at,
            ),
        )
        .where(
            g.kind == grant.holder.kind,
            g.holder_id == grant.holder.holder_id,
            g.generation == grant.holder.generation,
            g.namespace == grant.namespace,
            g.scope == grant.scope,
            g.grant_hash == grant.grant_hash,
            g.expires_at == grant.expires_at,
        )
    ).one_or_none()


def _lock_grant(conn: Connection, binding: PayloadBinding, grant: ShareGrant) -> Row[Any]:
    _require_writer(conn, binding)
    if not isinstance(grant, ShareGrant) or grant.namespace != binding.namespace:
        raise PayloadPinError("Expected a SHARE grant in this namespace")
    lock_pin_holder_on(conn, binding, grant.holder)
    recheck_payload_binding(conn, binding)
    row = _grant_row(conn, grant)
    if row is None:
        raise PayloadPinError("No matching SHARE grant")
    return row


def _require_open_grant(row: Row[Any], grant: ShareGrant, now: datetime) -> None:
    if row.state != PayloadHolderState.ACTIVE or row.closed_at is not None or not _utc(row.opened_at) <= now < grant.expires_at:
        raise PayloadPinError("Grant is closed, expired or not yet live")


def matches_activation_on(conn: Connection, activation: object) -> bool:
    """Confirm the exact active grant and its publication on a fresh connection."""
    if (
        not isinstance(activation, GrantActivation)
        or not isinstance(activation.grant, ShareGrant)
        or not isinstance(activation.publication, PublicationReceipt)
    ):
        return False
    grant = activation.grant
    row = _grant_row(conn, grant)
    return (
        row is not None
        and row.state == PayloadHolderState.ACTIVE
        and row.closed_at is None
        and _utc(row.opened_at) == activation.opened_at
        and activation.opened_at <= read_landscape_decision_time(conn) < grant.expires_at
        and activation.publication.namespace == grant.namespace
        and activation.publication.holder == grant.holder
        and matches_publication_on(conn, activation.publication)
    )


def _check_staged_share(conn: Connection, binding: PayloadBinding, authority: PayloadAuthority, seals: tuple[SealedAttempt, ...]) -> None:
    if (
        type(seals) is not tuple
        or not seals
        or any(not isinstance(s, SealedAttempt) or s.authority != authority for s in seals)
        or len({s.attempt_id for s in seals}) != len(seals)
    ):
        raise PayloadPinError("Expected distinct seals of this SHARE reservation")
    remaining = {s.attempt_id for s in seals}
    a = attempts.c
    statement = select(a.attempt_id, a.state).where(
        a.kind == authority.holder.kind,
        a.holder_id == authority.holder.holder_id,
        a.generation == authority.holder.generation,
        a.namespace == binding.namespace,
        a.state.in_((PayloadAttemptState.PENDING, PayloadAttemptState.SEALED)),
    )
    with conn.execute(statement.execution_options(yield_per=_PAGE)) as rows:
        for row in rows:
            if row.state != PayloadAttemptState.SEALED or row.attempt_id not in remaining:
                raise PayloadPinError("Unaccounted SHARE attempt")
            remaining.remove(row.attempt_id)
    if remaining:
        raise PayloadPinError("Missing SHARE attempt")
    # This checks both the current ACTIVE rows under lock and the freeze
    # gate for every incarnation before grant promotion.
    for seal in seals:
        require_seal_on(conn, binding, seal)


def activate_share_on(
    conn: Connection,
    binding: PayloadBinding,
    authority: PayloadAuthority,
    *,
    scope: str,
    grant_hash: str,
    expires_at: datetime,
    publication_id: str,
    operation_id: str,
    owner_table: str,
    owner_key: str,
    seals: tuple[SealedAttempt, ...],
    associations: tuple[PayloadAssociation, ...],
) -> GrantActivation:
    """Promote a sealed reservation and publish it atomically. No token is issued here."""
    holder = _lock_holder(conn, binding, authority)
    key = authority.holder
    grant = ShareGrant(binding.namespace, key, scope, grant_hash, expires_at)
    if holder.owner_id != authority.worker_id or expires_at > _utc(holder.reserved_until):
        raise PayloadPinError("Grant does not match this reservation or its deadline")
    _check_staged_share(conn, binding, authority, seals)
    now = read_landscape_decision_time(conn)
    if expires_at <= now:
        raise PayloadPinError("Grant deadline has passed")
    with conn.begin_nested():
        if holder.state == PayloadHolderState.STAGING:
            h = holders.c
            changed = conn.execute(
                holders.update()
                .where(
                    h.kind == key.kind,
                    h.holder_id == key.holder_id,
                    h.generation == key.generation,
                    h.reservation_id == authority.reservation_id,
                    h.namespace == binding.namespace,
                    h.state == PayloadHolderState.STAGING,
                    h.expires_at >= expires_at,
                )
                .values(state=PayloadHolderState.ACTIVE, expires_at=expires_at)
            )
            if changed.rowcount != 1:
                raise PayloadPinError("Expected exactly one SHARE promotion")
            written = (
                conn.execute(
                    grants.insert()
                    .values(
                        namespace=grant.namespace,
                        kind=key.kind,
                        holder_id=key.holder_id,
                        generation=key.generation,
                        scope=grant.scope,
                        grant_hash=grant.grant_hash,
                        opened_at=now,
                        expires_at=grant.expires_at,
                    )
                    .returning(grants.c.holder_id)
                )
                .scalars()
                .all()
            )
            opened_at = now
            row = _grant_row(conn, grant)
            if written != [key.holder_id] or row is None or _utc(row.opened_at) != now:
                raise PayloadPinError("Expected exactly one matching grant")
        else:
            row = _grant_row(conn, grant)
            p = publications.c
            if (
                row is None
                or conn.scalar(
                    select(p.publication_id).where(
                        p.kind == key.kind,
                        p.holder_id == key.holder_id,
                        p.generation == key.generation,
                        p.namespace == grant.namespace,
                        p.publication_id == publication_id,
                    )
                )
                is None
            ):
                raise PayloadPinError("No matching prior SHARE activation")
            opened_at = _utc(row.opened_at)
        _require_open_grant(row, grant, now)
        publication = publish_on(
            conn,
            binding,
            authority,
            publication_id=publication_id,
            operation_id=operation_id,
            owner_table=owner_table,
            owner_key=owner_key,
            seals=seals,
            associations=associations,
            source_load=None,
        )
        return GrantActivation(grant, opened_at, publication)


def published_members(binding: PayloadBinding, holder: HolderKey) -> Select[tuple[str, int, str, str]]:
    """Live claim and byte-receipt evidence. Callers still authorize and bound their reads."""
    c, a, d, t = claims.c, acquisitions.c, digests.c, attempts.c
    return (
        select(c.sha256, c.incarnation, c.attempt_id, a.byte_receipt)
        .join_from(claims, attempts, t.attempt_id == c.attempt_id)
        .join(
            acquisitions,
            and_(a.attempt_id == c.attempt_id, a.sha256 == c.sha256, a.incarnation == c.incarnation, a.namespace == c.namespace),
        )
        .join(
            digests,
            and_(d.namespace == a.namespace, d.sha256 == a.sha256, d.incarnation == a.incarnation, d.byte_receipt == a.byte_receipt),
        )
        .where(
            c.kind == holder.kind,
            c.holder_id == holder.holder_id,
            c.generation == holder.generation,
            c.namespace == binding.namespace,
            c.state == PayloadClaimState.SEALED,
            c.retirement_id.is_(None),
            c.protection_ended_by.is_(None),
            a.protection_ended_by.is_(None),
            t.state == PayloadAttemptState.SEALED,
            d.state == PayloadDigestState.ACTIVE,
            d.protection_hint == 1,
            published_claim(),
        )
    )


def _check_protection(conn: Connection, binding: PayloadBinding, holder: HolderKey, members: tuple[PinMember, ...]) -> None:
    """Require a current published SEALED claim for every exact selected incarnation."""
    _check_members(members)
    c = claims.c
    current = (
        published_members(binding, holder)
        .with_only_columns(c.sha256, c.incarnation, c.attempt_id)
        .order_by(c.sha256)
        .with_for_update(of=digests)
    )
    for page in batched(members, _PAGE, strict=False):
        expected = [(m.sha256, m.incarnation, m.attempt_id) for m in page]
        observed = [tuple(row) for row in conn.execute(current.where(rows_in((c.sha256, c.incarnation, c.attempt_id), expected)))]
        if observed != expected:
            raise PayloadPinError("Incomplete live publication for pin")
        require_unfrozen_on(conn, binding, ((member.sha256, member.incarnation) for member in page))


def _share_members(conn: Connection, binding: PayloadBinding, grant: ShareGrant) -> tuple[PinMember, ...]:
    key = grant.holder
    p, o = publications.c, obligations.c
    header = conn.execute(
        select(p.publication_id, p.member_count).where(
            p.kind == key.kind, p.holder_id == key.holder_id, p.generation == key.generation, p.namespace == grant.namespace
        )
    ).one_or_none()
    if header is None or header.member_count < 1:
        raise PayloadPinError("SHARE has no published members")
    statement = (
        select(o.sha256, o.incarnation, o.attempt_id)
        .where(o.publication_id == header.publication_id, o.retirement_id.is_(None))
        .order_by(o.sha256)
    )
    with conn.execute(statement.execution_options(yield_per=_PAGE)) as rows:
        members = tuple(PinMember(*row) for row in rows)
    if len(members) != header.member_count:
        raise PayloadPinError("Incomplete SHARE publication")
    _check_protection(conn, binding, key, members)
    return members


def require_grant_on(conn: Connection, binding: PayloadBinding, grant: ShareGrant) -> None:
    """Check current re-mint authority without extending the grant or issuing a token."""
    row = _lock_grant(conn, binding, grant)
    _share_members(conn, binding, grant)
    _require_open_grant(row, grant, read_landscape_decision_time(conn))


def _closed_under(row: Row[Any], retirement_id: str) -> bool:
    if (
        row.state != PayloadHolderState.RETIRED
        or row.retirement_id != retirement_id
        or row.closed_at is None
        or row.retired_at != row.closed_at
    ):
        return False
    return _utc(row.closed_at) >= _utc(row.opened_at)


def matches_close_on(conn: Connection, grant: object, *, retirement_id: str) -> bool:
    """Confirm this closure and its exact holder disposition together."""
    if not isinstance(grant, ShareGrant):
        return False
    _validate_id(retirement_id, 64)
    row = _grant_row(conn, grant)
    return row is not None and _closed_under(row, retirement_id)


def _close(conn: Connection, binding: PayloadBinding, grant: ShareGrant, retirement_id: str, *, expired: bool) -> None:
    _validate_id(retirement_id, 64)
    row = _lock_grant(conn, binding, grant)
    if row.closed_at is not None:
        if not _closed_under(row, retirement_id) or (expired and _utc(row.closed_at) < grant.expires_at):
            raise PayloadPinError("Grant closed under a different disposition")
        return
    now = read_landscape_decision_time(conn)
    if row.state != PayloadHolderState.ACTIVE or now < _utc(row.opened_at) or (expired and now < grant.expires_at):
        raise PayloadPinError("Grant cannot be settled under this disposition")
    h, g = holders.c, grants.c
    key = grant.holder
    with conn.begin_nested():
        closed = conn.execute(
            grants.update()
            .where(
                g.kind == key.kind,
                g.holder_id == key.holder_id,
                g.generation == key.generation,
                g.namespace == grant.namespace,
                g.closed_at.is_(None),
            )
            .values(closed_at=now)
        )
        if closed.rowcount != 1:
            raise PayloadPinError("Expected exactly one grant closure")
        retired = conn.execute(
            holders.update()
            .where(
                h.kind == key.kind,
                h.holder_id == key.holder_id,
                h.generation == key.generation,
                h.namespace == grant.namespace,
                h.state == PayloadHolderState.ACTIVE,
            )
            .values(state=PayloadHolderState.RETIRED, retirement_id=retirement_id, retired_at=now)
        )
        if retired.rowcount != 1:
            raise PayloadPinError("Expected exactly one SHARE disposition")


def close_grant_on(conn: Connection, binding: PayloadBinding, grant: ShareGrant, *, retirement_id: str) -> None:
    """Stop new work without disposing of readers, published holdings or independent imports."""
    _close(conn, binding, grant, retirement_id, expired=False)


def expire_grant_on(conn: Connection, binding: PayloadBinding, grant: ShareGrant, *, retirement_id: str) -> None:
    """Settle only after the database clock reaches the original grant deadline."""
    _close(conn, binding, grant, retirement_id, expired=True)


def _lock_source(conn: Connection, binding: PayloadBinding, source: HolderKey) -> None:
    if not isinstance(source, HolderKey) or source.kind is not PayloadHolderKind.RUN:
        raise PayloadPinError("Expected a RUN source")
    lock_pin_holder_on(conn, binding, source)
    recheck_payload_binding(conn, binding)
    r, h = runs.c, holders.c
    header = conn.scalar(
        select(r.run_id)
        .join_from(runs, holders, and_(h.holder_id == r.run_id, h.kind == r.payload_holder_kind, h.generation == r.payload_generation))
        .where(
            r.run_id == source.holder_id,
            r.payload_generation == source.generation,
            r.payload_mode == PayloadRunMode.RUNNABLE,
            r.payloads_purged_at.is_(None),
            h.namespace == binding.namespace,
            h.kind == source.kind,
            h.state == PayloadHolderState.ACTIVE,
        )
    )
    if header is None:
        raise PayloadPinError("Source must have a live, unmarked ledger generation")


def _check_source(conn: Connection, binding: PayloadBinding, source: HolderKey, members: tuple[PinMember, ...]) -> None:
    _lock_source(conn, binding, source)
    _check_protection(conn, binding, source, members)


def _recorded_header(pin: UsePin) -> Select[tuple[datetime | None, datetime]]:
    """Select the release and the present end of the stored pin with this identity, number of members and hash."""
    p, key = pins.c, pin.holder
    return select(p.released_at, p.expires_at).where(
        p.pin_id == pin.pin_id,
        p.namespace == pin.namespace,
        p.kind == key.kind,
        p.holder_id == key.holder_id,
        p.generation == key.generation,
        p.owner_id == pin.owner_id,
        p.issued_at == pin.issued_at,
        p.expires_at >= pin.expires_at,
        p.member_count == len(pin.members),
        p.manifest_hash == pin.manifest_hash,
    )


def _recorded(
    conn: Connection, pin: UsePin, *, require_unreleased: bool, page: tuple[PinMember, ...] | None = None, contiguous: bool = True
) -> datetime | None:
    """Return the present end of exactly this pin, or nothing.

    ``pin`` names the end it was issued with. Its owner may have moved the
    stored end later since then, and nothing moves it earlier.
    """
    p, m = pins.c, pin_members.c
    head = _recorded_header(pin)
    if require_unreleased:
        head = head.where(p.released_at.is_(None))
    header = conn.execute(head).one_or_none()
    if header is None:
        return None
    statement = (
        select(m.sha256, m.incarnation, m.attempt_id, m.released_at)
        .where(m.pin_id == pin.pin_id, m.namespace == pin.namespace)
        .order_by(m.sha256)
    )
    if page is not None and not contiguous:
        # Single uses in any order of the pin. Each must be recorded, which proves nothing about the rest.
        statement = statement.where(m.sha256.in_([member.sha256 for member in page])).limit(len(page) + 1)
    elif page is not None:
        start = bisect_left(pin.members, page[0].sha256, key=lambda member: member.sha256)
        end = start + len(page)
        if pin.members[start:end] != page:
            return None
        # Use the adjacent keys as exclusive bounds. Filtering to the
        # requested digests would hide unexpected members in gaps or at
        # either end. One extra row is enough to expose a discrepancy.
        if start:
            statement = statement.where(m.sha256 > pin.members[start - 1].sha256)
        if end < len(pin.members):
            statement = statement.where(m.sha256 < pin.members[end].sha256)
        statement = statement.limit(len(page) + 1)
    expected_members = pin.members if page is None else page
    with conn.execute(statement.execution_options(yield_per=_PAGE)) as rows:
        exact = all(
            row is not None and row.released_at == header.released_at and PinMember(row.sha256, row.incarnation, row.attempt_id) == expected
            for row, expected in zip_longest(rows, expected_members)
        )
    return _utc(header.expires_at) if exact else None


def matches_pin_on(conn: Connection, pin: object) -> bool:
    """Confirm committed protection. Elapsed time alone never releases a pin."""
    return isinstance(pin, UsePin) and _recorded(conn, pin, require_unreleased=True) is not None


def matches_release_on(conn: Connection, pin: object) -> bool:
    """Confirm affirmative settlement of exactly the held pin and its members."""
    if not isinstance(pin, UsePin) or _recorded(conn, pin, require_unreleased=False) is None:
        return False
    released = conn.scalar(select(pins.c.released_at).where(pins.c.pin_id == pin.pin_id))
    return released is not None and _utc(released) >= pin.issued_at


def load_pin_on(conn: Connection, binding: PayloadBinding, pin_id: str) -> UsePin:
    """Read a recorded pin back with its present end, for its settlement by somebody other than its owner."""
    p, m = pins.c, pin_members.c
    head = conn.execute(select(pins).where(p.pin_id == pin_id, p.namespace == binding.namespace)).one_or_none()
    if head is None:
        raise PayloadPinError("Expected the original payload pin")
    query = select(m.sha256, m.incarnation, m.attempt_id).where(m.pin_id == pin_id, m.namespace == binding.namespace).order_by(m.sha256)
    with conn.execute(query.execution_options(yield_per=_PAGE)) as rows:
        members = tuple(PinMember(*row) for row in rows)
    pin = UsePin(
        pin_id,
        binding.namespace,
        HolderKey(PayloadHolderKind(head.kind), head.holder_id, head.generation),
        head.owner_id,
        _utc(head.issued_at),
        _utc(head.expires_at),
        members,
    )
    if len(members) != head.member_count or pin.manifest_hash != head.manifest_hash:
        raise PayloadPinError("Pin manifest differs from its decision")
    return pin


@dataclass(frozen=True, slots=True)
class PinDraft:
    """A pin with its hash and the rows of its members, made before the writer opens. It protects nothing yet."""

    pin: UsePin
    rows: bulk_rows.PackedRows
    ranges: tuple[bulk_rows.DigestRange, ...]


def draft_source_pin(
    binding: PayloadBinding,
    *,
    source: HolderKey,
    members: tuple[PinMember, ...],
    pin_id: str,
    owner_id: str,
    drafted_at: datetime,
    duration: timedelta,
) -> PinDraft:
    """Build the pin of a source RUN. ``drafted_at`` is the database clock from before the writer opens."""
    if type(duration) is not timedelta or not timedelta(milliseconds=1) <= duration <= _MAX_DURATION:
        raise PayloadPinError("Invalid use pin duration")
    if not isinstance(source, HolderKey) or source.kind is not PayloadHolderKind.RUN:
        raise PayloadPinError("Expected a RUN source")
    pin = UsePin(pin_id, binding.namespace, source, owner_id, drafted_at, drafted_at + duration, members)
    rows = bulk_rows.pack_rows(
        (bulk_rows.SharedValue("pin_id", pin_id), bulk_rows.SharedValue("namespace", binding.namespace)),
        ("sha256", "incarnation", "attempt_id"),
        ((m.sha256, m.incarnation, m.attempt_id) for m in members),
    )
    ranges = tuple(
        bulk_rows.DigestRange(page[-1].sha256, len(page)) for page in batched(members, bulk_rows.ROWS_PER_STATEMENT, strict=False)
    )
    return PinDraft(pin, rows, ranges)


def _count_held_on(conn: Connection, binding: PayloadBinding, pin: UsePin, *, after: str | None, last: str) -> int:
    """Lock and count the members of a new pin in one range of digests that its source still holds and publishes."""
    c, m = claims.c, pin_members.c
    held = (
        published_members(binding, pin.holder)
        .with_only_columns(c.sha256)
        .join(pin_members, and_(m.sha256 == c.sha256, m.incarnation == c.incarnation, m.attempt_id == c.attempt_id))
        .where(m.pin_id == pin.pin_id, m.namespace == pin.namespace, m.sha256 <= last, ~frozen_claim())
        .order_by(c.sha256)
        .with_for_update(of=digests)
    )
    if after is not None:
        held = held.where(m.sha256 > after)
    return conn.scalar(select(func.count()).select_from(held.subquery())) or 0


def store_drafted_pin_on(conn: Connection, binding: PayloadBinding, draft: PinDraft) -> None:
    """Store the rows of a drafted pin before :func:`issue_drafted_pin_on` takes the lock that every payload writer needs.

    The source is locked first. PostgreSQL lets others write payloads until
    the namespace is locked, and nobody sees these rows before the commit.
    """
    pin = draft.pin
    _check_pin_identity(binding, pin)
    lock_pin_holder_on(conn, binding, pin.holder)
    now = read_landscape_decision_time(conn)
    if now < pin.issued_at:
        raise PayloadPinError("Pin was drafted after the present time")
    with conn.begin_nested():
        # The making of the draft took time. The interval of the hold starts now.
        _insert_pin_on(conn, pin, expires_at=now + (pin.expires_at - pin.issued_at))
        inserted = 0
        for rows in bulk_rows.unpack(conn.dialect, pin_members, draft.rows):
            statement = pin_members.insert().from_select(draft.rows.columns, rows)
            inserted += conn.execute(statement.execution_options(preserve_rowcount=True)).rowcount
        if inserted != draft.rows.count:
            raise PayloadPinError("Expected all pin members")


def issue_drafted_pin_on(conn: Connection, binding: PayloadBinding, draft: PinDraft) -> None:
    """Decide whether the stored pin may be committed: the source must still hold and publish each member.

    The caller rolls everything back on a refusal. The stored rows are
    compared with the draft page by page, before the owner copies from them.
    """
    pin = draft.pin
    _lock_source(conn, binding, pin.holder)
    after = None
    for expected in draft.ranges:
        if _count_held_on(conn, binding, pin, after=after, last=expected.last) != expected.members:
            raise PayloadPinError("Incomplete live publication for pin")
        after = expected.last


def _insert_pin_on(conn: Connection, pin: UsePin, *, expires_at: datetime) -> None:
    ids = (
        conn.execute(
            pins.insert()
            .values(
                pin_id=pin.pin_id,
                namespace=pin.namespace,
                kind=pin.holder.kind,
                holder_id=pin.holder.holder_id,
                generation=pin.holder.generation,
                owner_id=pin.owner_id,
                issued_at=pin.issued_at,
                expires_at=expires_at,
                member_count=len(pin.members),
                manifest_hash=pin.manifest_hash,
            )
            .returning(pins.c.pin_id)
        )
        .scalars()
        .all()
    )
    if ids != [pin.pin_id]:
        raise PayloadPinError("Expected exactly one pin")


def _issue(
    conn: Connection,
    binding: PayloadBinding,
    holder: HolderKey,
    members: tuple[PinMember, ...],
    *,
    pin_id: str,
    owner_id: str,
    duration: timedelta,
    grant: ShareGrant | None,
    grant_row: Row[Any] | None,
) -> UsePin:
    _validate_id(pin_id, 64)
    _validate_id(owner_id, 128)
    if type(duration) is not timedelta or not timedelta(milliseconds=1) <= duration <= _MAX_DURATION:
        raise PayloadPinError("Invalid use pin duration")
    previous = conn.scalar(select(pins.c.issued_at).where(pins.c.pin_id == pin_id).with_for_update())
    now = read_landscape_decision_time(conn)
    issued_at = now if previous is None else _utc(previous)
    deadline = issued_at + duration
    if grant is not None:
        if grant_row is None:
            raise PayloadPinError("Missing grant evidence")
        _require_open_grant(grant_row, grant, now)
        deadline = min(deadline, grant.expires_at)
    pin = UsePin(pin_id, binding.namespace, holder, owner_id, issued_at, deadline, members)
    if previous is not None:
        if _recorded(conn, pin, require_unreleased=True) is None or now < issued_at:
            raise PayloadPinError("Pin does not match the original live request")
        return pin
    with conn.begin_nested():
        _insert_pin_on(conn, pin, expires_at=deadline)
        for page in batched(members, _PAGE, strict=False):
            rows = (
                conn.execute(
                    pin_members.insert().returning(pin_members.c.sha256),
                    [
                        {
                            "pin_id": pin_id,
                            "namespace": pin.namespace,
                            "sha256": m.sha256,
                            "incarnation": m.incarnation,
                            "attempt_id": m.attempt_id,
                        }
                        for m in page
                    ],
                )
                .scalars()
                .all()
            )
            if sorted(rows) != [m.sha256 for m in page]:
                raise PayloadPinError("Expected all pin members")
        if not matches_pin_on(conn, pin):
            raise PayloadPinError("Pin evidence changed during admission")
        return pin


def issue_share_pin_on(
    conn: Connection, binding: PayloadBinding, grant: ShareGrant, *, pin_id: str, owner_id: str, duration: timedelta
) -> UsePin:
    row = _lock_grant(conn, binding, grant)
    members = _share_members(conn, binding, grant)
    return _issue(conn, binding, grant.holder, members, pin_id=pin_id, owner_id=owner_id, duration=duration, grant=grant, grant_row=row)


def _check_pin_identity(binding: PayloadBinding, pin: UsePin) -> None:
    if not isinstance(pin, UsePin) or pin.namespace != binding.namespace:
        raise PayloadPinError("Expected a use pin in this namespace")


def _renew_live_pin(
    conn: Connection, pin: UsePin, *, page: tuple[PinMember, ...] | None = None, contiguous: bool = True, latest: datetime | None = None
) -> datetime:
    """Recheck a pin, and start its time again in the transaction of its owner's progress.

    The end says from when a purge MAY release the hold, not when the owner
    must stop. Until then every unreleased pin protects its payloads, so the
    owner moves the end later also after it has passed. The purge reads the
    end again under the same lock of the source holder, which the caller has
    taken. A released pin stays released.
    """
    end = _recorded(conn, pin, require_unreleased=True, page=page, contiguous=contiguous)
    period = pin.expires_at - pin.issued_at
    now = read_landscape_decision_time(conn)
    if end is None:
        released = pin.holder.kind is PayloadHolderKind.RUN and matches_release_on(conn, pin)
        raise PayloadPinError(PREPARATION_RELEASED if released else "No matching unreleased pin")
    if now < pin.issued_at:
        raise PayloadPinError("Pin is outside its authorized interval")
    later = now + period if latest is None else min(now + period, latest)
    if later > end:
        p = pins.c
        renewed = conn.execute(
            pins.update()
            .where(
                p.pin_id == pin.pin_id,
                p.namespace == pin.namespace,
                p.owner_id == pin.owner_id,
                p.released_at.is_(None),
                p.expires_at < later,
            )
            .values(expires_at=later)
        )
        if renewed.rowcount != 1:
            raise PayloadPinError("Expected exactly one renewed pin")
    return now


def _require_source_owner(conn: Connection, binding: PayloadBinding, pin: UsePin, owner_id: str) -> None:
    _require_writer(conn, binding)
    _check_pin_identity(binding, pin)
    _validate_id(owner_id, 128)
    if pin.owner_id != owner_id:
        raise PayloadPinError("Source pin belongs to another request")


def require_source_pin_page_on(
    conn: Connection, binding: PayloadBinding, pin: UsePin, *, owner_id: str, page: tuple[PinMember, ...], contiguous: bool = True
) -> None:
    """Authorize one copy page under the original immutable manifest, and renew the pin.

    A page of a copy is contiguous, so that a member between two pages cannot
    be left out. A page of single uses is not, and says so.

    This proves no other member. Completion and RUN admission still require
    the entire pin, including all live claims and the exact member count.
    """
    _require_source_owner(conn, binding, pin, owner_id)
    if type(page) is not tuple or not 1 <= len(page) <= _PAGE:
        raise PayloadPinError("Expected one bounded source page")
    _check_source(conn, binding, pin.holder, page)
    _renew_live_pin(conn, pin, page=page, contiguous=contiguous)


def require_source_pin_on(conn: Connection, binding: PayloadBinding, pin: UsePin, *, owner_id: str) -> None:
    """Recheck every member before completing a copy or admitting the target RUN, and renew the pin."""
    _require_source_owner(conn, binding, pin, owner_id)
    _check_source(conn, binding, pin.holder, pin.members)
    _renew_live_pin(conn, pin)


def _require_share_use(conn: Connection, binding: PayloadBinding, grant: ShareGrant, row: Row[Any], pin: UsePin) -> datetime:
    if pin.holder != grant.holder or pin.expires_at > grant.expires_at or pin.members != _share_members(conn, binding, grant):
        raise PayloadPinError("Pin does not cover this SHARE grant")
    now = _renew_live_pin(conn, pin, latest=grant.expires_at)
    _require_open_grant(row, grant, now)
    return now


def require_share_pin_on(conn: Connection, binding: PayloadBinding, grant: ShareGrant, pin: UsePin, *, owner_id: str) -> None:
    """Recheck before using the held payloads on behalf of a reader."""
    row = _lock_grant(conn, binding, grant)
    _check_pin_identity(binding, pin)
    _validate_id(owner_id, 128)
    if pin.owner_id != owner_id:
        raise PayloadPinError("SHARE pin belongs to another request")
    _require_share_use(conn, binding, grant, row, pin)


def _release(conn: Connection, binding: PayloadBinding, pin: UsePin, *, expired: bool) -> None:
    _require_writer(conn, binding)
    _check_pin_identity(binding, pin)
    lock_pin_holder_on(conn, binding, pin.holder)
    p = pins.c
    header = conn.execute(_recorded_header(pin).with_for_update()).one_or_none()
    if header is None:
        raise PayloadPinError("No matching pin to release")
    end = _utc(header.expires_at)
    if header.released_at is not None:
        recheck_payload_binding(conn, binding)
        if not matches_release_on(conn, pin):
            raise PayloadPinError("Pin release is incomplete or predates issuance")
        if expired and _utc(header.released_at) < end:
            raise PayloadPinError("Pin was released before expiry")
        return
    now = read_landscape_decision_time(conn)
    if now < pin.issued_at or (expired and now < end):
        raise PayloadPinError("Pin cannot be settled yet")
    with conn.begin_nested():
        changed = conn.execute(
            pins.update()
            .where(p.pin_id == pin.pin_id, p.namespace == pin.namespace, p.owner_id == pin.owner_id, p.released_at.is_(None))
            .values(released_at=now)
        )
        if changed.rowcount != 1:
            raise PayloadPinError("Expected exactly one pin release")
        # The members of a pin never change, and its header names their number
        # and their hash. The caller's readback compares each of them.
        m = pin_members.c
        after = None
        for page in batched(pin.members, bulk_rows.ROWS_PER_STATEMENT, strict=False):
            # Nothing bounds the last range, so a member that the pin does not name shows in the count.
            last = page[-1].sha256
            bounds = [] if after is None else [m.sha256 > after]
            if last != pin.members[-1].sha256:
                bounds.append(m.sha256 <= last)
            released = conn.execute(
                pin_members.update()
                .where(m.pin_id == pin.pin_id, m.namespace == pin.namespace, m.released_at.is_(None), *bounds)
                .values(released_at=now)
            )
            if released.rowcount != len(page):
                raise PayloadPinError("Incomplete pin member release")
            after = last
        # Every payload writer needs the namespace, so it is locked last. Until
        # the commit all others still see the pin, and keep what it holds.
        recheck_payload_binding(conn, binding)


def release_pin_on(conn: Connection, binding: PayloadBinding, pin: UsePin) -> None:
    """End protection only for this exact pin, even after its origin has closed."""
    _release(conn, binding, pin, expired=False)


def expire_pin_on(conn: Connection, binding: PayloadBinding, pin: UsePin) -> None:
    """Commit authority loss before any deciding recount can discount this pin."""
    _release(conn, binding, pin, expired=True)


def matches_import_on(conn: Connection, receipt: object) -> bool:
    """Check the exact handoff inside its historical grant and pin intervals.

    Later closure and release do not undo acceptance. A subsequent decision
    on the same SQLite clock tick can have the very same timestamp.
    """
    if not isinstance(receipt, ImportAcceptance):
        return False
    i, p, g = imports.c, pins.c, grants.c
    proof = (
        select(i.import_id)
        .join_from(imports, pins, p.pin_id == i.pin_id)
        .join(grants, and_(p.kind == g.kind, p.holder_id == g.holder_id, p.generation == g.generation, p.namespace == g.namespace))
        .where(
            i.import_id == receipt.import_id,
            i.pin_id == receipt.pin_id,
            i.destination_id == receipt.destination_id,
            i.manifest_hash == receipt.manifest_hash,
            i.accepted_at == receipt.accepted_at,
            p.kind == PayloadHolderKind.SHARE,
            g.opened_at <= p.issued_at,
            p.issued_at <= i.accepted_at,
            i.accepted_at < p.expires_at,
            p.expires_at <= g.expires_at,
            or_(p.released_at.is_(None), i.accepted_at <= p.released_at),
            or_(g.closed_at.is_(None), i.accepted_at <= g.closed_at),
        )
    )
    return conn.scalar(proof) is not None


def accept_import_on(
    conn: Connection, binding: PayloadBinding, grant: ShareGrant, pin: UsePin, *, import_id: str, destination_id: str, manifest_hash: str
) -> ImportAcceptance:
    """Accept only a caller-verified durable destination still held in private custody.

    On a lost reply, resolve the identical receipt even after release or expiry.
    Neither this operation nor its receipt makes session metadata public.
    """
    _validate_id(import_id, 64)
    _validate_id(destination_id, 128)
    _check_digest(manifest_hash)
    row = _lock_grant(conn, binding, grant)
    _check_pin_identity(binding, pin)
    if pin.holder != grant.holder:
        raise PayloadPinError("Import and grant name different generations")
    i = imports.c
    previous = conn.execute(
        select(imports).where(or_(i.import_id == import_id, i.destination_id == destination_id)).limit(2).with_for_update()
    ).all()
    if previous:
        if (
            len(previous) != 1
            or previous[0].import_id != import_id
            or previous[0].pin_id != pin.pin_id
            or previous[0].destination_id != destination_id
            or previous[0].manifest_hash != manifest_hash
            or not _recorded(conn, pin, require_unreleased=False)
        ):
            raise PayloadPinError("Import does not match the existing handoff")
        receipt = ImportAcceptance(import_id, pin.pin_id, destination_id, manifest_hash, _utc(previous[0].accepted_at))
        if not matches_import_on(conn, receipt):
            raise PayloadPinError("Handoff is outside its held interval")
        return receipt
    now = _require_share_use(conn, binding, grant, row, pin)
    receipt = ImportAcceptance(import_id, pin.pin_id, destination_id, manifest_hash, now)
    with conn.begin_nested():
        written = (
            conn.execute(
                imports.insert()
                .values(import_id=import_id, pin_id=pin.pin_id, destination_id=destination_id, manifest_hash=manifest_hash, accepted_at=now)
                .returning(i.import_id)
            )
            .scalars()
            .all()
        )
        if written != [import_id] or not matches_import_on(conn, receipt):
            raise PayloadPinError("Expected exactly one import handoff")
    return receipt
