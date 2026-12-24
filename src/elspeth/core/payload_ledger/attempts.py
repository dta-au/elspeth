"""Claim and seal independent payload attempts on the caller's write connection.

The caller commits admission before byte I/O. Verification runs outside this
module and outside the transaction. Neither a pending handle nor a previously
returned seal is current authority without the corresponding locked recheck.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from itertools import batched
from typing import Any, TypedDict
from uuid import uuid4

from sqlalchemy import ColumnElement, Connection, Row, RowMapping, Select, and_, case, func, literal, or_, select, tuple_

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import AcquiredMember, ClaimRequest, PendingAttempt, SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadAttemptError,
    PayloadAuthority,
    PayloadBinding,
    PayloadHolderKind,
    PayloadUnderRemovalError,
    PayloadUnregisteredError,
    _check_id,
    _check_text,
)
from elspeth.core.index_use import checked_only, rows_in
from elspeth.core.landscape.schema import (
    SQLITE_SCHEMA_EPOCH,
    PayloadAttemptState,
    PayloadClaimState,
    PayloadDigestState,
    PayloadHolderState,
    PayloadProvisioningState,
)
from elspeth.core.landscape.schema import payload_acquisition_quarantines_table as quarantine_links
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_manifest_members_table as manifest
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.payload_ledger.authority import _require_writer, require_authority_on
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.protection import frozen_claim, has_live_sources_on, refresh_hints_on, require_unfrozen_on
from elspeth.core.payload_ledger.transitions import DigestVersion, transition_digest

# The widest member insert has nine bind parameters per row.
_PAGE = 100


def _ordered[T: (ClaimRequest, VerifiedMember)](members: tuple[T, ...], expected: type[T]) -> tuple[T, ...]:
    if type(members) is not tuple or not members or any(not isinstance(member, expected) for member in members):
        raise PayloadAttemptError("Expected a nonempty payload manifest")
    if len({m.sha256 for m in members}) != len(members):
        raise PayloadAttemptError("Duplicate digest in payload manifest")
    return tuple(sorted(members, key=lambda m: m.sha256))


class _ManifestRow(TypedDict):
    attempt_id: str
    sha256: str
    supplied: bool


class _AcquisitionRow(_ManifestRow):
    namespace: str
    incarnation: int
    temp_id: str | None
    byte_receipt: str | None


class _QuarantineLinkRow(TypedDict):
    attempt_id: str
    namespace: str
    sha256: str
    original_event_id: str


class _ClaimRow(TypedDict):
    attempt_id: str
    namespace: str
    sha256: str
    incarnation: int
    kind: PayloadHolderKind
    holder_id: str
    generation: int
    state: PayloadClaimState
    retirement_id: None


def _require_returned_members(
    returned: Sequence[RowMapping],
    rows: Sequence[_ManifestRow | _AcquisitionRow | _QuarantineLinkRow | _ClaimRow],
    *,
    expect_open_marker: bool = False,
) -> None:
    # RETURNING has no portable ordering. Match every stored row, including
    # evidence and ownership. Check the initial NULL without binding another
    # parameter per claim or acquisition. Primary keys prevent duplicates.
    marker = frozenset({("protection_ended_by", None)}) if expect_open_marker else frozenset()
    if len(returned) != len(rows) or {frozenset(r.items()) for r in returned} != {frozenset(r.items()) | marker for r in rows}:
        raise PayloadAttemptError("Payload member insert did not preserve exact coverage")


def _link_quarantines(conn: Connection, binding: PayloadBinding, attempt_id: str, keys: tuple[str, ...]) -> dict[str, list[str]]:
    """Persist each page before fetching the next, retaining just the IDs the handle needs."""
    q = quarantine.c
    ordered = (
        select(q.sha256, q.original_event_id)
        .where(q.namespace == binding.namespace, q.sha256.in_(keys), q.clearance_event_id.is_(None))
        .order_by(q.sha256, q.original_event_id)
        .limit(_PAGE)
    )
    query = ordered
    quarantined: dict[str, list[str]] = {}
    while links := conn.execute(query).all():
        evidence: list[_QuarantineLinkRow] = [
            {"attempt_id": attempt_id, "namespace": binding.namespace, "sha256": key, "original_event_id": event_id}
            for key, event_id in links
        ]
        _require_returned_members(conn.execute(quarantine_links.insert().returning(quarantine_links), evidence).mappings().all(), evidence)
        for key, event_id in links:
            quarantined.setdefault(key, []).append(event_id)
        if len(links) < _PAGE:
            break
        # One digest can have several pages of open reports.
        last = links[-1]
        query = ordered.where(tuple_(q.sha256, q.original_event_id) > tuple_(literal(last.sha256), literal(last.original_event_id)))
    return quarantined


def _registered_on(conn: Connection, binding: PayloadBinding, row: Row[Any] | None) -> bool:
    """Whether a digest without supplied bytes can be adopted.

    A digest that no writer has sealed yet, or that cleanup is removing, has
    no registration to adopt. A sealed acquisition whose digest lost its
    receipt is a contradiction, which the caller reports as such.
    """
    if row is None or row.state in (PayloadDigestState.DELETED, PayloadDigestState.DELETING):
        return False
    if row.byte_receipt is not None:
        return True
    a = acquisitions.c
    sealed = select(a.attempt_id).where(
        a.namespace == binding.namespace, a.sha256 == row.sha256, a.incarnation == row.incarnation, a.byte_receipt.is_not(None)
    )
    return conn.scalar(sealed.limit(1)) is not None


def _acquire_page(
    conn: Connection,
    binding: PayloadBinding,
    authority: PayloadAuthority,
    attempt_id: str,
    page: tuple[ClaimRequest, ...],
) -> list[AcquiredMember]:
    keys = [m.sha256 for m in page]
    current = {
        row.sha256: row
        for row in conn.execute(
            select(digests)
            .where(digests.c.namespace == binding.namespace, digests.c.sha256.in_(keys))
            .order_by(digests.c.sha256)
            .with_for_update()
        )
    }
    require_unfrozen_on(conn, binding, ((key, current[key].incarnation if key in current else 1) for key in keys))
    # No incarnation may be created over a surviving source. Check the
    # complete protected union, including a partially retired publication.
    fresh = tuple(key for key in keys if key not in current or current[key].state == PayloadDigestState.DELETED)
    if has_live_sources_on(conn, binding, fresh):
        raise PayloadAttemptError("Cannot install or revive a payload with a live acquisition or outstanding obligation")
    if fresh and conn.scalar(
        select(
            select(quarantine.c.original_event_id)
            .where(quarantine.c.namespace == binding.namespace, quarantine.c.sha256.in_(fresh), quarantine.c.clearance_event_id.is_(None))
            .exists()
        )
    ):
        raise PayloadAttemptError("Cannot install or revive a quarantined payload")
    unregistered = tuple(m.sha256 for m in page if not m.supplied and not _registered_on(conn, binding, current.get(m.sha256)))
    if unregistered:
        raise PayloadUnregisteredError(unregistered)

    acquired: list[AcquiredMember] = []
    for member in page:
        key = member.sha256
        row = current.get(key)
        prior = DigestVersion(PayloadDigestState(row.state), row.incarnation) if row is not None else None
        if prior is not None and prior.state is PayloadDigestState.DELETING:
            raise PayloadUnderRemovalError("Payload is under removal")
        receipt = row.byte_receipt if row is not None else None
        if not member.supplied and receipt is None:
            raise PayloadAttemptError("Payload adoption requires a current receipt")
        if row is None or prior is None or prior.state is PayloadDigestState.DELETED or row.protection_hint == 0:
            prior = transition_digest(
                conn,
                binding,
                sha256=key,
                expected=prior,
                state=PayloadDigestState.ACTIVE,
                byte_receipt=receipt,
                protection_hint=1,
                operation_id=attempt_id,
                actor_id=authority.worker_id,
            )
        acquired.append(
            AcquiredMember(
                key,
                prior.incarnation,
                receipt,
                uuid4().hex if member.supplied else None,
                quarantine_ids=(),
            )
        )

    expected: list[_ManifestRow] = [{"attempt_id": attempt_id, "sha256": m.sha256, "supplied": m.supplied} for m in page]
    _require_returned_members(conn.execute(manifest.insert().returning(manifest), expected).mappings().all(), expected)
    admitted: list[_AcquisitionRow] = [
        {
            "attempt_id": attempt_id,
            "namespace": binding.namespace,
            "sha256": m.sha256,
            "incarnation": m.incarnation,
            "byte_receipt": m.byte_receipt,
            "temp_id": m.temp_id,
            "supplied": m.temp_id is not None,
        }
        for m in acquired
    ]
    _require_returned_members(
        conn.execute(acquisitions.insert().returning(acquisitions), admitted).mappings().all(), admitted, expect_open_marker=True
    )
    active = tuple(key for key in keys if key in current and current[key].state == PayloadDigestState.ACTIVE)
    if active:
        quarantined = _link_quarantines(conn, binding, attempt_id, active)
        for position, acquisition in enumerate(acquired):
            if acquisition.sha256 in quarantined:
                acquired[position] = replace(acquisition, quarantine_ids=tuple(sorted(quarantined.pop(acquisition.sha256))))
    holder = authority.holder
    protected: list[_ClaimRow] = [
        {
            "attempt_id": attempt_id,
            "namespace": binding.namespace,
            "sha256": m.sha256,
            "incarnation": m.incarnation,
            "kind": holder.kind,
            "holder_id": holder.holder_id,
            "generation": holder.generation,
            "state": PayloadClaimState.PENDING,
            "retirement_id": None,
        }
        for m in acquired
    ]
    _require_returned_members(
        conn.execute(claims.insert().returning(claims), protected).mappings().all(), protected, expect_open_marker=True
    )
    return acquired


def claim_on(
    conn: Connection,
    binding: PayloadBinding,
    authority: PayloadAuthority,
    *,
    attempt_id: str,
    members: tuple[ClaimRequest, ...],
) -> PendingAttempt:
    """Admit one fresh attempt, with a distinct temp for each supplied member."""
    _check_id(attempt_id)
    ordered = _ordered(members, ClaimRequest)
    fingerprint = stable_hash([(m.sha256, m.supplied) for m in ordered])
    now = require_authority_on(conn, binding, authority)
    holder = authority.holder
    if (
        holder.kind is PayloadHolderKind.SHARE
        and conn.scalar(
            select(holders.c.state).where(
                holders.c.kind == holder.kind,
                holders.c.holder_id == holder.holder_id,
                holders.c.generation == holder.generation,
                holders.c.reservation_id == authority.reservation_id,
            )
        )
        != PayloadHolderState.STAGING
    ):
        raise PayloadAttemptError("Only a staging SHARE may acquire members")
    with conn.begin_nested():
        if conn.scalar(select(attempts.c.attempt_id).where(attempts.c.attempt_id == attempt_id)) is not None:
            raise PayloadAttemptError("Cannot reuse a payload attempt")
        inserted = conn.execute(
            attempts.insert()
            .values(
                namespace=binding.namespace,
                kind=holder.kind,
                holder_id=holder.holder_id,
                generation=holder.generation,
                attempt_id=attempt_id,
                worker_id=authority.worker_id,
                seat_epoch=authority.seat_epoch,
                state=PayloadAttemptState.PENDING,
                member_count=len(ordered),
                manifest_hash=fingerprint,
                admitted_at=now,
            )
            .returning(
                attempts.c.namespace,
                attempts.c.kind,
                attempts.c.holder_id,
                attempts.c.generation,
                attempts.c.attempt_id,
                attempts.c.worker_id,
                attempts.c.seat_epoch,
                attempts.c.state,
                attempts.c.member_count,
                attempts.c.manifest_hash,
            )
        ).all()
        if [tuple(row) for row in inserted] != [
            (
                binding.namespace,
                holder.kind,
                holder.holder_id,
                holder.generation,
                attempt_id,
                authority.worker_id,
                authority.seat_epoch,
                PayloadAttemptState.PENDING,
                len(ordered),
                fingerprint,
            )
        ]:
            raise PayloadAttemptError("Expected one exact payload attempt")
        acquired = []
        for page in batched(ordered, _PAGE, strict=False):
            acquired.extend(_acquire_page(conn, binding, authority, attempt_id, page))
        return PendingAttempt(authority, attempt_id, tuple(acquired))


def _coverage_on(
    conn: Connection,
    binding: PayloadBinding,
    handle: PendingAttempt | SealedAttempt,
    *,
    aborting: bool = False,
) -> tuple[datetime, tuple[str | None, ...]]:
    """Reconstruct coverage from independent records and lock the current incarnations.

    The manifest count and hash must match even when a required acquisition
    or claim is missing. A competitor may have installed a first receipt
    since admission. Return the decision time and current receipts in digest order.
    """
    now = require_authority_on(conn, binding, handle.authority)
    return now, _member_evidence_on(conn, binding, handle, lock=True, check_publication=not aborting)


def matches_attempt_on(conn: Connection, binding: PayloadBinding, handle: PendingAttempt | SealedAttempt) -> bool:
    """Read back an exact commit without granting fresh permission to use it."""
    return matches_attempts_on(conn, binding, (handle,))


def matches_attempts_on(conn: Connection, binding: PayloadBinding, handles: Sequence[PendingAttempt | SealedAttempt]) -> bool:
    """Read back a bounded page of distinct attempts of one holder, all of them or none."""
    if (
        not handles
        or any(not isinstance(handle, (PendingAttempt, SealedAttempt)) for handle in handles)
        or not isinstance(binding, PayloadBinding)
    ):
        raise PayloadAttemptError("Expected attempts and their payload binding")
    if not _holder_recorded_on(conn, binding, handles[0].authority):
        return False
    try:
        _attempts_evidence_on(conn, binding, handles, lock=False, check_publication=False)
    except PayloadAttemptError:
        return False
    return True


def matches_reads_on(conn: Connection, binding: PayloadBinding, reads: Mapping[str, SealedAttempt]) -> bool:
    """Compare a bounded page of payloads that were read, each named with the seal it was read under, all of them or none.

    The records of these members are compared, and those of no other member,
    so that a read costs the same whatever the size of its attempt.
    """
    if (
        not reads
        or any(type(key) is not str or not isinstance(sealed, SealedAttempt) for key, sealed in reads.items())
        or not isinstance(binding, PayloadBinding)
    ):
        raise PayloadAttemptError("Expected payload reads and their payload binding")
    seals = {sealed.attempt_id: sealed for sealed in reads.values()}
    if any(seals[sealed.attempt_id] != sealed for sealed in reads.values()):
        raise PayloadAttemptError("Expected one seal for each attempt")
    handles = tuple(seals.values())
    if not _holder_recorded_on(conn, binding, handles[0].authority):
        return False
    try:
        _attempts_evidence_on(
            conn,
            binding,
            handles,
            lock=False,
            check_publication=False,
            named=frozenset((sealed.attempt_id, key) for key, sealed in reads.items()),
        )
    except PayloadAttemptError:
        return False
    return True


def _holder_recorded_on(conn: Connection, binding: PayloadBinding, authority: PayloadAuthority) -> bool:
    key = authority.holder
    h, n = holders.c, namespaces.c
    bound = (
        select(h.reservation_id)
        .join_from(holders, namespaces, h.namespace == n.namespace)
        .where(
            n.store_id == binding.store_id,
            n.root_id == binding.root_id,
            n.namespace == binding.namespace,
            n.state == PayloadProvisioningState.READY,
            n.schema_epoch == SQLITE_SCHEMA_EPOCH,
            h.kind == key.kind,
            h.holder_id == key.holder_id,
            h.generation == key.generation,
            h.reservation_id == authority.reservation_id,
        )
    )
    return bool(conn.scalar(select(bound.exists())))


def _member_evidence_on(
    conn: Connection, binding: PayloadBinding, handle: PendingAttempt | SealedAttempt, *, lock: bool, check_publication: bool
) -> tuple[str | None, ...]:
    """Use the same manifest, claim, receipt and discrepancy evidence on readback."""
    return _attempts_evidence_on(conn, binding, (handle,), lock=lock, check_publication=check_publication)[0]


def _attempts_evidence_on(
    conn: Connection,
    binding: PayloadBinding,
    handles: Sequence[PendingAttempt | SealedAttempt],
    *,
    lock: bool,
    check_publication: bool,
    named: Collection[tuple[str, str]] | None = None,
) -> tuple[tuple[str | None, ...], ...]:
    """Check each attempt of one holder against its own records, with one read for the page.

    A caller that has read some of the members names them, each by its attempt
    and digest. Their records alone are then read. The manifest hash covers
    every member, so it is compared when no members are named.
    """
    authority = handles[0].authority
    holder = authority.holder
    pending = isinstance(handles[0], PendingAttempt)
    by_attempt = {handle.attempt_id: handle for handle in handles}
    if (
        len(handles) > _PAGE
        or len(by_attempt) != len(handles)
        or any(handle.authority != authority or isinstance(handle, PendingAttempt) is not pending for handle in handles)
    ):
        raise PayloadAttemptError("Expected a bounded page of distinct attempts under one authority")
    checked = {
        handle.attempt_id: handle.members
        if named is None
        else tuple(member for member in handle.members if (handle.attempt_id, member.sha256) in named)
        for handle in handles
    }
    if named is not None and (len(named) > _PAGE or not all(checked.values()) or sum(map(len, checked.values())) != len(named)):
        raise PayloadAttemptError("Expected a bounded page of members of these attempts")

    def in_page(attempt_id: ColumnElement[str], sha256: ColumnElement[str]) -> ColumnElement[bool]:
        if named is not None:
            return rows_in((attempt_id, sha256), sorted(named))
        return attempt_id == handles[0].attempt_id if len(handles) == 1 else attempt_id.in_(tuple(by_attempt))

    attempt = attempts.c
    expected = manifest.c
    acquired = acquisitions.c
    claim = claims.c
    digest = digests.c
    expected_count = (
        select(func.count()).select_from(manifest).where(expected.attempt_id == attempt.attempt_id).correlate(attempts).scalar_subquery()
    )
    coverage = (
        select(
            attempt.manifest_hash,
            expected.sha256,
            expected.supplied,
            acquired.incarnation,
            acquired.temp_id,
            acquired.byte_receipt,
            digest.byte_receipt.label("current_receipt"),
            attempt.attempt_id,
            attempt.member_count,
        )
        .select_from(attempts)
        .join(manifest, expected.attempt_id == attempt.attempt_id)
        .join(acquisitions, and_(acquired.attempt_id == expected.attempt_id, acquired.sha256 == expected.sha256))
        .join(claims, and_(claim.attempt_id == acquired.attempt_id, claim.sha256 == acquired.sha256))
        .join(digests, and_(digest.namespace == acquired.namespace, digest.sha256 == acquired.sha256))
        .where(
            # The members that were read lead to their attempts. A whole page starts at its attempts.
            in_page(attempt.attempt_id if named is None else expected.attempt_id, expected.sha256),
            attempt.namespace == binding.namespace,
            attempt.kind == holder.kind,
            attempt.holder_id == holder.holder_id,
            attempt.generation == holder.generation,
            attempt.worker_id == authority.worker_id,
            attempt.seat_epoch == authority.seat_epoch,
            attempt.state == (PayloadAttemptState.PENDING if pending else PayloadAttemptState.SEALED),
            attempt.member_count == expected_count,
            # The whole store shares the namespace, and the whole run the owner of its claims.
            checked_only(acquired.namespace == attempt.namespace),
            acquired.supplied == expected.supplied,
            acquired.protection_ended_by.is_(None),
            checked_only(
                and_(
                    claim.kind == attempt.kind,
                    claim.holder_id == attempt.holder_id,
                    claim.generation == attempt.generation,
                    claim.namespace == attempt.namespace,
                )
            ),
            claim.incarnation == acquired.incarnation,
            claim.protection_ended_by.is_(None),
            claim.retirement_id.is_(None),
            claim.state == (PayloadClaimState.PENDING if pending else PayloadClaimState.SEALED),
            digest.incarnation == acquired.incarnation,
            digest.state == PayloadDigestState.ACTIVE,
            digest.protection_hint == 1,
        )
        # The join equates both keys. Ordering by the acquisition uses
        # the attempt's key range even when a run has many other claims.
        .order_by(acquired.attempt_id, acquired.sha256)
    )
    if lock:
        coverage = coverage.with_for_update(of=digests)
    recorded = select(quarantine_links.c.sha256, quarantine_links.c.original_event_id, quarantine_links.c.attempt_id).where(
        in_page(quarantine_links.c.attempt_id, quarantine_links.c.sha256), quarantine_links.c.namespace == binding.namespace
    )
    versions = {
        (attempt_id, member.sha256): member.quarantine_ids
        for attempt_id, members in checked.items()
        for member in members
        if member.quarantine_ids
    }
    if versions:
        # The primary key makes each (digest, event) unique. Check membership
        # against the immutable handle and the exact count without retaining
        # another manifest of every link, regardless of database collation.
        seen = 0
        with conn.execute(recorded.execution_options(yield_per=_PAGE)) as rows:
            for digest_key, event_id, attempt_id in rows:
                key = attempt_id, digest_key
                if key not in versions:
                    raise PayloadAttemptError("Unexpected payload quarantine link")
                ids = versions[key]
                index = bisect_left(ids, event_id)
                if index == len(ids) or ids[index] != event_id:
                    raise PayloadAttemptError("Unexpected payload quarantine event")
                seen += 1
        if seen != sum(len(ids) for ids in versions.values()):
            raise PayloadAttemptError("Incomplete payload quarantine evidence")
    else:
        # Keep the common case on a single coverage query. A handle with
        # omitted evidence must still fail against the independent links.
        coverage = coverage.where(~recorded.exists())
    if check_publication:
        require_unfrozen_on(conn, binding, ((m.sha256, m.incarnation) for members in checked.values() for m in members))
        # Each currently open discrepancy must have been linked at admission.
        # A later clearance never erases the earlier acquisition evidence.
        linked = (
            select(quarantine_links.c.original_event_id)
            .where(
                quarantine_links.c.attempt_id == acquired.attempt_id,
                quarantine_links.c.namespace == quarantine.c.namespace,
                quarantine_links.c.sha256 == quarantine.c.sha256,
                quarantine_links.c.original_event_id == quarantine.c.original_event_id,
            )
            .correlate(quarantine, acquisitions)
            .exists()
        )
        unseen = (
            select(quarantine.c.original_event_id)
            .where(
                quarantine.c.namespace == acquired.namespace,
                quarantine.c.sha256 == acquired.sha256,
                quarantine.c.clearance_event_id.is_(None),
                ~linked,
            )
            .exists()
        )
        coverage = coverage.where(~unseen)
    fingerprints: dict[str, str] = {}
    observed: dict[str, list[tuple[str, bool]]] = {attempt_id: [] for attempt_id in by_attempt}
    receipts: dict[str, list[str | None]] = {attempt_id: [] for attempt_id in by_attempt}
    with conn.execute(coverage.execution_options(yield_per=_PAGE)) as rows:
        for row in rows:
            handle = by_attempt[row.attempt_id]
            position = len(observed[row.attempt_id])
            if row.member_count != len(handle.members):
                raise PayloadAttemptError("No complete current payload attempt")
            if position >= len(checked[row.attempt_id]):
                raise PayloadAttemptError("Unexpected payload attempt member")
            member = checked[row.attempt_id][position]
            if row.supplied != (row.temp_id is not None) or (row.byte_receipt is not None and row.current_receipt != row.byte_receipt):
                raise PayloadAttemptError("Payload acquisition no longer matches its digest")
            ids = member.quarantine_ids
            if pending:
                if AcquiredMember(row.sha256, row.incarnation, row.byte_receipt, row.temp_id, quarantine_ids=ids) != member:
                    raise PayloadAttemptError("Payload pending member does not match acquisition")
            elif VerifiedMember(row.sha256, row.incarnation, row.byte_receipt, attempt_id=handle.attempt_id, quarantine_ids=ids) != member:
                raise PayloadAttemptError("Payload seal does not match acquisition")
            fingerprints[row.attempt_id] = row.manifest_hash
            observed[row.attempt_id].append((row.sha256, row.supplied))
            receipts[row.attempt_id].append(row.current_receipt)
    for attempt_id, members in checked.items():
        if len(observed[attempt_id]) != len(members):
            raise PayloadAttemptError("No complete current payload attempt")
        if named is None and stable_hash(observed[attempt_id]) != fingerprints[attempt_id]:
            raise PayloadAttemptError("Payload manifest changed after admission")
    return tuple(tuple(receipts[attempt_id]) for attempt_id in by_attempt)


def seal_on(
    conn: Connection,
    binding: PayloadBinding,
    pending: PendingAttempt,
    *,
    verified: tuple[VerifiedMember, ...],
) -> SealedAttempt:
    """Seal all members together. Concurrent verified installs keep the first receipt."""
    if not isinstance(pending, PendingAttempt):
        raise PayloadAttemptError("Expected a pending payload attempt")
    ordered = _ordered(verified, VerifiedMember)
    if len(ordered) != len(pending.members):
        raise PayloadAttemptError("Incomplete payload verification")
    for member, proof in zip(pending.members, ordered, strict=True):
        if (
            proof.attempt_id != pending.attempt_id
            or proof.quarantine_ids != member.quarantine_ids
            or member.sha256 != proof.sha256
            or member.incarnation != proof.incarnation
            or (member.byte_receipt is not None and proof.byte_receipt != member.byte_receipt)
        ):
            raise PayloadAttemptError("Payload verification does not match acquisition")
    now, current = _coverage_on(conn, binding, pending)
    with conn.begin_nested():
        sealed: list[VerifiedMember] = []
        installs: dict[str, str] = {}
        for member, proof, receipt in zip(pending.members, ordered, current, strict=True):
            if receipt is None:
                receipt = proof.byte_receipt
                transition_digest(
                    conn,
                    binding,
                    sha256=member.sha256,
                    expected=DigestVersion(PayloadDigestState.ACTIVE, member.incarnation),
                    state=PayloadDigestState.ACTIVE,
                    byte_receipt=receipt,
                    protection_hint=1,
                    operation_id=pending.attempt_id,
                    actor_id=pending.authority.worker_id,
                )
            if member.byte_receipt is None:
                installs[member.sha256] = receipt
            sealed.append(
                VerifiedMember(
                    member.sha256, member.incarnation, receipt, attempt_id=pending.attempt_id, quarantine_ids=member.quarantine_ids
                )
            )
        for page in batched(installs, _PAGE, strict=False):
            updated = conn.execute(
                acquisitions.update()
                .where(
                    acquisitions.c.namespace == binding.namespace,
                    acquisitions.c.attempt_id == pending.attempt_id,
                    acquisitions.c.sha256.in_(page),
                    acquisitions.c.byte_receipt.is_(None),
                    acquisitions.c.protection_ended_by.is_(None),
                )
                .values(byte_receipt=case({key: installs[key] for key in page}, value=acquisitions.c.sha256))
            )
            if updated.rowcount != len(page):
                raise PayloadAttemptError("Missing payload acquisition receipts")
        for claim_page in batched(((member.sha256, member.incarnation) for member in sealed), _PAGE, strict=False):
            updated = conn.execute(
                claims.update()
                .where(
                    checked_only(claims.c.namespace == binding.namespace),
                    claims.c.attempt_id == pending.attempt_id,
                    rows_in((claims.c.sha256, claims.c.incarnation), claim_page),
                    claims.c.retirement_id.is_(None),
                    claims.c.protection_ended_by.is_(None),
                    claims.c.state == PayloadClaimState.PENDING,
                )
                .values(state=PayloadClaimState.SEALED)
            )
            if updated.rowcount != len(claim_page):
                raise PayloadAttemptError("Missing pending payload claims")
        updated = conn.execute(
            attempts.update()
            .where(
                attempts.c.namespace == binding.namespace,
                attempts.c.attempt_id == pending.attempt_id,
                attempts.c.state == PayloadAttemptState.PENDING,
            )
            .values(state=PayloadAttemptState.SEALED, sealed_at=now)
        )
        if updated.rowcount != 1:
            raise PayloadAttemptError("Expected one sealed payload attempt")
        return SealedAttempt(pending.authority, pending.attempt_id, tuple(sealed))


def require_seal_on(conn: Connection, binding: PayloadBinding, sealed: SealedAttempt) -> datetime:
    """Require exact current coverage and return the locked publication decision time."""
    if not isinstance(sealed, SealedAttempt):
        raise PayloadAttemptError("Expected a sealed payload attempt")
    now, _ = _coverage_on(conn, binding, sealed)
    return now


def require_seals_on(conn: Connection, binding: PayloadBinding, authority: PayloadAuthority, seals: Sequence[SealedAttempt]) -> datetime:
    """Apply :func:`require_seal_on` to a page of one holder's attempts, proving the authority once for the transaction's locks."""
    if any(not isinstance(sealed, SealedAttempt) or sealed.authority != authority for sealed in seals):
        raise PayloadAttemptError("Expected sealed payload attempts of the current authority")
    now = require_authority_on(conn, binding, authority)
    for page in batched(seals, _PAGE, strict=False):
        _attempts_evidence_on(conn, binding, page, lock=True, check_publication=True)
    return now


def require_recorded_seals_on(
    conn: Connection, binding: PayloadBinding, authority: PayloadAuthority, seals: Sequence[SealedAttempt]
) -> None:
    """Compare a page of one holder's attempts with their records, without a lock and without proving the authority."""
    if any(not isinstance(sealed, SealedAttempt) or sealed.authority != authority for sealed in seals):
        raise PayloadAttemptError("Expected sealed payload attempts of the current authority")
    for page in batched(seals, _PAGE, strict=False):
        _attempts_evidence_on(conn, binding, page, lock=False, check_publication=True)


def count_publishable_on(conn: Connection, binding: PayloadBinding, holder: HolderKey, *, after: str | None, last: str) -> int:
    """Lock and count a holder's sealed members in one range of digests that a publication may name now.

    The caller has compared each seal with its records. Those do not change,
    so this checks only what another writer can change: the protection of the
    member, the state of its digest, a freeze for retention and a discrepancy
    that the acquisition has not seen.
    """
    claim, acquired, digest = claims.c, acquisitions.c, digests.c
    unseen = (
        select(quarantine.c.original_event_id)
        .where(
            quarantine.c.namespace == claim.namespace,
            quarantine.c.sha256 == claim.sha256,
            quarantine.c.clearance_event_id.is_(None),
            ~select(quarantine_links.c.original_event_id)
            .where(
                quarantine_links.c.attempt_id == claim.attempt_id,
                quarantine_links.c.namespace == quarantine.c.namespace,
                quarantine_links.c.sha256 == quarantine.c.sha256,
                quarantine_links.c.original_event_id == quarantine.c.original_event_id,
            )
            .correlate(quarantine, claims)
            .exists(),
        )
        .correlate(claims)
        .exists()
    )
    held = (
        select(claim.sha256)
        .select_from(claims)
        .join(acquisitions, and_(acquired.attempt_id == claim.attempt_id, acquired.sha256 == claim.sha256))
        .join(digests, and_(digest.namespace == claim.namespace, digest.sha256 == claim.sha256))
        .where(
            claim.namespace == binding.namespace,
            claim.kind == holder.kind,
            claim.holder_id == holder.holder_id,
            claim.generation == holder.generation,
            claim.sha256 <= last,
            claim.state == PayloadClaimState.SEALED,
            claim.protection_ended_by.is_(None),
            claim.retirement_id.is_(None),
            acquired.incarnation == claim.incarnation,
            acquired.protection_ended_by.is_(None),
            digest.incarnation == claim.incarnation,
            digest.state == PayloadDigestState.ACTIVE,
            digest.protection_hint == 1,
            or_(acquired.byte_receipt.is_(None), acquired.byte_receipt == digest.byte_receipt),
            ~frozen_claim(),
            ~unseen,
        )
        .order_by(claim.sha256)
        .with_for_update(of=digests)
    )
    if after is not None:
        held = held.where(claim.sha256 > after)
    return conn.scalar(select(func.count()).select_from(held.subquery())) or 0


def _claim_pair() -> ColumnElement[bool]:
    c, a = claims.c, acquisitions.c
    return and_(
        c.namespace == a.namespace,
        c.attempt_id == a.attempt_id,
        c.sha256 == a.sha256,
        c.incarnation == a.incarnation,
    )


def _disposition_pairs() -> Select[tuple[str, str, int]]:
    """The exact member keys of a terminal attempt, also usable as a correlated readback."""
    t, m, a, c = attempts.c, manifest.c, acquisitions.c, claims.c
    return (
        select(a.attempt_id, a.sha256, a.incarnation)
        .join_from(acquisitions, manifest, and_(m.attempt_id == a.attempt_id, m.sha256 == a.sha256, m.supplied == a.supplied))
        .join(claims, _claim_pair())
        .where(
            a.attempt_id == t.attempt_id,
            a.namespace == t.namespace,
            c.kind == t.kind,
            c.holder_id == t.holder_id,
            c.generation == t.generation,
            or_(
                and_(t.state.in_((PayloadAttemptState.INVALIDATED, PayloadAttemptState.REAPED)), c.state == PayloadClaimState.PENDING),
                and_(t.state == PayloadAttemptState.RETIRED, c.state == PayloadClaimState.SEALED, a.byte_receipt.is_not(None)),
            ),
        )
        .correlate(attempts)
    )


def attempt_disposition_complete() -> ColumnElement[bool]:
    """Correlate with attempts. Later member retirement must retain this earlier disposition."""
    t, h = attempts.c, holders.c
    retired_holder = (
        select(h.generation)
        .where(
            h.namespace == t.namespace,
            h.kind == t.kind,
            h.holder_id == t.holder_id,
            h.generation == t.generation,
            h.state == PayloadHolderState.RETIRED,
            h.retirement_id == t.disposition_id,
        )
        .correlate(attempts)
        .exists()
    )
    expected = select(func.count()).select_from(manifest).where(manifest.c.attempt_id == t.attempt_id).correlate(attempts)
    ended = (
        _disposition_pairs()
        .where(claims.c.protection_ended_by == t.disposition_id, acquisitions.c.protection_ended_by == t.disposition_id)
        .with_only_columns(func.count())
    )
    return and_(
        t.disposition_id.is_not(None),
        or_(
            t.state.in_((PayloadAttemptState.INVALIDATED, PayloadAttemptState.REAPED)),
            and_(t.state == PayloadAttemptState.RETIRED, retired_holder),
        ),
        expected.scalar_subquery() == t.member_count,
        ended.scalar_subquery() == t.member_count,
    )


def end_attempt_protection_on(
    conn: Connection, binding: PayloadBinding, *, holder: HolderKey, attempt_ids: tuple[str, ...], disposition_id: str
) -> None:
    """After the locked parent update, end both witnesses in the caller's savepoint.

    One page of attempts may cover arbitrarily many members. Select by the
    complete member key and check both writes before proceeding to the next page.
    """
    _require_writer(conn, binding)
    _check_text(disposition_id)
    if not isinstance(holder, HolderKey) or type(attempt_ids) is not tuple or not 1 <= len(attempt_ids) <= _PAGE:
        raise PayloadAttemptError("Expected a bounded page of disposed attempts")
    t, c, a = attempts.c, claims.c, acquisitions.c
    identity = (
        t.namespace == binding.namespace,
        t.kind == holder.kind,
        t.holder_id == holder.holder_id,
        t.generation == holder.generation,
        t.attempt_id.in_(attempt_ids),
        t.disposition_id == disposition_id,
    )
    count, total = conn.execute(
        select(func.count(), func.sum(t.member_count)).where(
            *identity, t.state.in_((PayloadAttemptState.INVALIDATED, PayloadAttemptState.RETIRED))
        )
    ).one()
    if count != len(attempt_ids):
        raise PayloadAttemptError("Missing exact parent disposition")
    candidates = (
        _disposition_pairs()
        .where(*identity, c.retirement_id.is_(None), c.protection_ended_by.is_(None), a.protection_ended_by.is_(None))
        .order_by(a.attempt_id, a.sha256)
        .limit(_PAGE)
    )
    page = candidates
    remaining = total
    while remaining:
        keys = [tuple(row) for row in conn.execute(page)]
        if len(keys) != min(remaining, _PAGE):
            raise PayloadAttemptError("Missing payload disposition members")
        ended = conn.execute(
            claims.update()
            .where(
                c.namespace == binding.namespace,
                c.kind == holder.kind,
                c.holder_id == holder.holder_id,
                c.generation == holder.generation,
                c.retirement_id.is_(None),
                c.protection_ended_by.is_(None),
                rows_in((c.attempt_id, c.sha256, c.incarnation), keys),
            )
            .values(protection_ended_by=disposition_id)
        )
        if ended.rowcount != len(keys):
            raise PayloadAttemptError("Incomplete payload claim disposition")
        matched = select(c.attempt_id).where(_claim_pair(), c.protection_ended_by == disposition_id).exists()
        ended = conn.execute(
            acquisitions.update()
            .where(
                a.namespace == binding.namespace,
                a.protection_ended_by.is_(None),
                rows_in((a.attempt_id, a.sha256, a.incarnation), keys),
                matched,
            )
            .values(protection_ended_by=disposition_id)
        )
        if ended.rowcount != len(keys):
            raise PayloadAttemptError("Incomplete payload acquisition disposition")
        remaining -= len(keys)
        last_attempt, last_digest, _ = keys[-1]
        page = candidates.where(tuple_(a.attempt_id, a.sha256) > tuple_(literal(last_attempt), literal(last_digest)))
    if conn.scalar(select(func.count()).select_from(attempts).where(*identity, attempt_disposition_complete())) != count:
        raise PayloadAttemptError("Incomplete payload attempt disposition")


def require_holder_attempt_dispositions_on(conn: Connection, binding: PayloadBinding, *, holder: HolderKey) -> None:
    """Check all attempts, including previously aborted and reaped members, on retirement and retry."""
    t = attempts.c
    identity = (
        t.namespace == binding.namespace,
        t.kind == holder.kind,
        t.holder_id == holder.holder_id,
        t.generation == holder.generation,
    )
    settled = (PayloadAttemptState.INVALIDATED, PayloadAttemptState.REAPED, PayloadAttemptState.RETIRED)
    if conn.scalar(select(select(t.attempt_id).where(*identity, t.state.not_in(settled)).exists())):
        raise PayloadAttemptError("Incomplete staging attempt dispositions")
    for state in settled:
        # One statement for a large holder would grow with it.
        page = select(t.attempt_id, attempt_disposition_complete()).where(*identity, t.state == state).order_by(t.attempt_id).limit(_PAGE)
        rows = conn.execute(page).all()
        while rows:
            if not all(complete for _, complete in rows):
                raise PayloadAttemptError("Incomplete staging attempt dispositions")
            rows = conn.execute(page.where(t.attempt_id > rows[-1].attempt_id)).all() if len(rows) == _PAGE else []


def abort_on(conn: Connection, binding: PayloadBinding, pending: PendingAttempt, *, disposition_id: str) -> None:
    """Invalidate only the named pending attempt, retaining all attribution."""
    if not isinstance(pending, PendingAttempt):
        raise PayloadAttemptError("Expected a pending payload attempt")
    _check_text(disposition_id)
    now, _ = _coverage_on(conn, binding, pending, aborting=True)
    with conn.begin_nested():
        changed = conn.execute(
            attempts.update()
            .where(
                attempts.c.namespace == binding.namespace,
                attempts.c.attempt_id == pending.attempt_id,
                attempts.c.state == PayloadAttemptState.PENDING,
            )
            .values(
                state=PayloadAttemptState.INVALIDATED,
                invalidated_at=now,
                disposition_id=disposition_id,
            )
        )
        if changed.rowcount != 1:
            raise PayloadAttemptError("Expected one pending payload attempt")
        end_attempt_protection_on(
            conn, binding, holder=pending.authority.holder, attempt_ids=(pending.attempt_id,), disposition_id=disposition_id
        )
        for keys in batched((m.sha256 for m in pending.members), _PAGE, strict=False):
            refresh_hints_on(conn, binding, keys, operation_id=disposition_id, actor_id=pending.authority.worker_id)


def retire_holder_attempts_on(
    conn: Connection, binding: PayloadBinding, *, holder: HolderKey, disposition_id: str, retirement_at: datetime
) -> None:
    """Settle the holder's exact generation under the caller's retirement locks."""
    if not isinstance(holder, HolderKey):
        raise PayloadAttemptError("Expected a payload holder key")
    _check_text(disposition_id)
    recheck_payload_binding(conn, binding)
    owner = conn.scalar(
        select(holders.c.owner_id).where(
            holders.c.kind == holder.kind,
            holders.c.holder_id == holder.holder_id,
            holders.c.generation == holder.generation,
            holders.c.namespace == binding.namespace,
            holders.c.state == PayloadHolderState.RETIRED,
            holders.c.retirement_id == disposition_id,
            holders.c.retired_at == retirement_at,
        )
    )
    if owner is None:
        raise PayloadAttemptError("Expected the exact retired payload holder")
    identity = (
        attempts.c.kind == holder.kind,
        attempts.c.holder_id == holder.holder_id,
        attempts.c.generation == holder.generation,
        attempts.c.namespace == binding.namespace,
    )
    with conn.begin_nested():
        live = conn.execute(
            select(attempts.c.state, func.count())
            .where(*identity, attempts.c.state.in_((PayloadAttemptState.PENDING, PayloadAttemptState.SEALED)))
            .group_by(attempts.c.state)
        ).all()
        for state, count in live:
            attempt_ids = (
                select(attempts.c.attempt_id)
                .where(*identity, attempts.c.state == state)
                .order_by(attempts.c.attempt_id)
                .limit(_PAGE)
                .with_for_update()
            )
            update = attempts.update().where(*identity, attempts.c.state == state).values(disposition_id=disposition_id)
            if state == PayloadAttemptState.PENDING:
                update = update.values(state=PayloadAttemptState.INVALIDATED, invalidated_at=retirement_at)
            else:
                update = update.values(state=PayloadAttemptState.RETIRED)
            remaining = count
            batch = attempt_ids
            while remaining:
                ids = tuple(conn.scalars(batch))
                if len(ids) != min(remaining, _PAGE):
                    raise PayloadAttemptError("Missing payload retirement candidates")
                if conn.execute(update.where(attempts.c.attempt_id.in_(ids))).rowcount != len(ids):
                    raise PayloadAttemptError("Incomplete payload attempt retirement")
                end_attempt_protection_on(conn, binding, holder=holder, attempt_ids=ids, disposition_id=disposition_id)
                remaining -= len(ids)
                batch = attempt_ids.where(attempts.c.attempt_id > ids[-1])
        require_holder_attempt_dispositions_on(conn, binding, holder=holder)
        if not live:
            return
        affected = (
            select(acquisitions.c.sha256)
            .join(attempts, attempts.c.attempt_id == acquisitions.c.attempt_id)
            .where(*identity, attempts.c.disposition_id == disposition_id, acquisitions.c.namespace == binding.namespace)
            .distinct()
            .order_by(acquisitions.c.sha256)
            .limit(_PAGE)
        )
        page = affected
        while keys := tuple(conn.scalars(page)):
            refresh_hints_on(conn, binding, keys, operation_id=disposition_id, actor_id=owner)
            if len(keys) < _PAGE:
                break
            page = affected.where(acquisitions.c.sha256 > keys[-1])


def reap_on(conn: Connection, binding: PayloadBinding, *, attempt_id: str) -> None:
    """Record only a disposition. Keep claims, temp IDs and receipts.

    Physical temp cleanup requires a separate observation of committed
    invalidation or an exact terminal disposition. Never act on this write
    while the caller can still roll back.
    """
    _check_id(attempt_id)
    recheck_payload_binding(conn, binding)
    with conn.begin_nested():
        invalidated = conn.execute(
            attempts.update()
            .where(
                attempts.c.namespace == binding.namespace,
                attempts.c.attempt_id == attempt_id,
                attempts.c.state == PayloadAttemptState.INVALIDATED,
                attempts.c.disposition_id.is_not(None),
                attempts.c.invalidated_at.is_not(None),
                attempt_disposition_complete(),
            )
            .values(state=PayloadAttemptState.REAPED)
        )
        if invalidated.rowcount != 1:
            raise PayloadAttemptError("Expected one invalidated payload attempt")
