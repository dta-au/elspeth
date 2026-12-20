"""Claim and seal independent payload attempts on the caller's write connection.

The caller commits admission before byte I/O. Verification runs outside this
module and outside the transaction. Neither a pending handle nor a previously
returned seal is current authority without the corresponding locked recheck.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched
from typing import TypedDict
from uuid import uuid4

from sqlalchemy import Connection, RowMapping, and_, case, func, select

from elspeth.contracts.hashing import stable_hash
from elspeth.core.landscape.schema import (
    PayloadAttemptState,
    PayloadClaimState,
    PayloadDigestState,
    PayloadHolderKind,
    PayloadHolderState,
)
from elspeth.core.landscape.schema import payload_acquisition_quarantines_table as quarantine_links
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_manifest_members_table as manifest
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.payload_ledger.authority import HolderKey, PayloadAuthority, require_authority_on
from elspeth.core.payload_ledger.binding import PayloadBinding, PayloadLedgerError, recheck_payload_binding
from elspeth.core.payload_ledger.transitions import DigestVersion, transition_digest

# The widest member insert has eight bind parameters per row.
_PAGE = 100


class PayloadAttemptError(PayloadLedgerError):
    """An attempted transition does not cover the exact current acquisition."""


def _check_id(value: str) -> None:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise PayloadAttemptError("Invalid payload attempt or temp UUID")


def _check_text(value: str) -> None:
    if type(value) is not str or not 1 <= len(value) <= 64 or "\x00" in value:
        raise PayloadAttemptError("Invalid payload receipt or disposition")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PayloadAttemptError("Invalid payload receipt or disposition") from exc


def _check_digest(sha256: str) -> None:
    if type(sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise PayloadAttemptError("Invalid payload digest")


def _check_version(sha256: str, incarnation: int) -> None:
    _check_digest(sha256)
    if type(incarnation) is not int or not 1 <= incarnation < 2**63:
        raise PayloadAttemptError("Invalid payload incarnation")


def _check_quarantine_ids(ids: tuple[str, ...]) -> None:
    if type(ids) is not tuple:
        raise PayloadAttemptError("Expected immutable payload quarantine evidence")
    for event_id in ids:
        _check_text(event_id)
    if ids and tuple(sorted(set(ids))) != ids:
        raise PayloadAttemptError("Expected distinct ordered payload quarantine IDs")


@dataclass(frozen=True, slots=True)
class ClaimRequest:
    sha256: str
    supplied: bool

    def __post_init__(self) -> None:
        _check_digest(self.sha256)
        if type(self.supplied) is not bool:
            raise PayloadAttemptError("Expected a boolean payload supply declaration")


@dataclass(frozen=True, slots=True)
class AcquiredMember:
    sha256: str
    incarnation: int
    byte_receipt: str | None
    temp_id: str | None
    quarantine_ids: tuple[str, ...] = field(kw_only=True)

    def __post_init__(self) -> None:
        _check_version(self.sha256, self.incarnation)
        _check_quarantine_ids(self.quarantine_ids)
        if self.byte_receipt is not None:
            _check_text(self.byte_receipt)
        if self.temp_id is not None:
            _check_id(self.temp_id)
        elif self.byte_receipt is None:
            raise PayloadAttemptError("Payload adoption requires a current receipt")


@dataclass(frozen=True, slots=True)
class VerifiedMember:
    """Freshly observed bytes for one admitted attempt and discrepancy version."""

    sha256: str
    incarnation: int
    byte_receipt: str
    attempt_id: str = field(kw_only=True)
    quarantine_ids: tuple[str, ...] = field(kw_only=True)

    def __post_init__(self) -> None:
        _check_version(self.sha256, self.incarnation)
        _check_text(self.byte_receipt)
        _check_id(self.attempt_id)
        _check_quarantine_ids(self.quarantine_ids)

    @classmethod
    def for_attempt(cls, pending: PendingAttempt, member: AcquiredMember, *, byte_receipt: str) -> VerifiedMember:
        """Bind the outcome of byte verification to the exact acquired member."""
        if not isinstance(pending, PendingAttempt):
            raise PayloadAttemptError("Expected a pending payload attempt")
        pending.require_member(member)
        return cls(
            member.sha256,
            member.incarnation,
            byte_receipt,
            attempt_id=pending.attempt_id,
            quarantine_ids=member.quarantine_ids,
        )


@dataclass(frozen=True, slots=True)
class PendingAttempt:
    authority: PayloadAuthority
    attempt_id: str
    members: tuple[AcquiredMember, ...]

    def __post_init__(self) -> None:
        _check_id(self.attempt_id)
        if (
            not isinstance(self.authority, PayloadAuthority)
            or type(self.members) is not tuple
            or not self.members
            or any(not isinstance(m, AcquiredMember) for m in self.members)
        ):
            raise PayloadAttemptError("Expected a pending payload acquisition")

    def require_member(self, member: AcquiredMember) -> None:
        """Require an exact member of this ordered acquisition before byte I/O."""
        if not isinstance(member, AcquiredMember):
            raise PayloadAttemptError("Expected an acquired payload member")
        position = bisect_left(self.members, member.sha256, key=lambda m: m.sha256)
        if position == len(self.members) or self.members[position] != member:
            raise PayloadAttemptError("Payload verification has no matching acquisition")


@dataclass(frozen=True, slots=True)
class SealedAttempt:
    authority: PayloadAuthority
    attempt_id: str
    members: tuple[VerifiedMember, ...]

    def __post_init__(self) -> None:
        _check_id(self.attempt_id)
        if (
            not isinstance(self.authority, PayloadAuthority)
            or type(self.members) is not tuple
            or not self.members
            or any(not isinstance(m, VerifiedMember) for m in self.members)
        ):
            raise PayloadAttemptError("Expected verified payload members")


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


def _require_returned_members(
    returned: Sequence[RowMapping],
    rows: Sequence[_ManifestRow | _AcquisitionRow | _QuarantineLinkRow | _ClaimRow],
) -> None:
    # RETURNING has no portable ordering. Match every stored row, including
    # evidence and ownership. The primary keys make duplicates impossible.
    if len(returned) != len(rows) or {frozenset(r.items()) for r in returned} != {frozenset(r.items()) for r in rows}:
        raise PayloadAttemptError("Payload member insert did not preserve exact coverage")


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
    # A live acquisition contradicts DELETED even if its recorded incarnation
    # differs or its claim disappeared. Only revival pays for this extra check.
    deleted = [row.sha256 for row in current.values() if row.state == PayloadDigestState.DELETED]
    if (
        deleted
        and conn.scalar(
            select(acquisitions.c.attempt_id)
            .join(attempts, attempts.c.attempt_id == acquisitions.c.attempt_id)
            .where(
                acquisitions.c.namespace == binding.namespace,
                acquisitions.c.sha256.in_(deleted),
                attempts.c.namespace == binding.namespace,
                attempts.c.state.in_((PayloadAttemptState.PENDING, PayloadAttemptState.SEALED)),
            )
            .limit(1)
        )
        is not None
    ):
        raise PayloadAttemptError("Cannot revive a payload with a live acquisition")
    links = conn.execute(
        select(quarantine.c.sha256, quarantine.c.original_event_id).where(
            quarantine.c.namespace == binding.namespace,
            quarantine.c.sha256.in_(keys),
            quarantine.c.clearance_event_id.is_(None),
        )
    ).all()
    quarantined: dict[str, list[str]] = {}
    for link in links:
        quarantined.setdefault(link.sha256, []).append(link.original_event_id)

    acquired: list[AcquiredMember] = []
    for member in page:
        key = member.sha256
        row = current.get(key)
        prior = DigestVersion(PayloadDigestState(row.state), row.incarnation) if row is not None else None
        if prior is not None and prior.state is PayloadDigestState.DELETING:
            raise PayloadAttemptError("Cannot acquire a deleting payload")
        if key in quarantined and (prior is None or prior.state is not PayloadDigestState.ACTIVE):
            raise PayloadAttemptError("Cannot install or revive a quarantined payload")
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
                quarantine_ids=tuple(sorted(quarantined[key])) if key in quarantined else (),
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
    _require_returned_members(conn.execute(acquisitions.insert().returning(acquisitions), admitted).mappings().all(), admitted)
    for batch in batched(links, _PAGE, strict=False):
        evidence: list[_QuarantineLinkRow] = [
            {"attempt_id": attempt_id, "namespace": binding.namespace, "sha256": row.sha256, "original_event_id": row.original_event_id}
            for row in batch
        ]
        _require_returned_members(conn.execute(quarantine_links.insert().returning(quarantine_links), evidence).mappings().all(), evidence)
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
        }
        for m in acquired
    ]
    _require_returned_members(conn.execute(claims.insert().returning(claims), protected).mappings().all(), protected)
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
    authority = handle.authority
    now = require_authority_on(conn, binding, authority)
    holder = authority.holder
    pending = isinstance(handle, PendingAttempt)
    attempt = attempts.c
    expected = manifest.c
    acquired = acquisitions.c
    claim = claims.c
    digest = digests.c
    expected_count = select(func.count()).select_from(manifest).where(expected.attempt_id == handle.attempt_id).scalar_subquery()
    coverage = (
        select(
            attempt.manifest_hash,
            expected.sha256,
            expected.supplied,
            acquired.incarnation,
            acquired.temp_id,
            acquired.byte_receipt,
            digest.byte_receipt.label("current_receipt"),
        )
        .select_from(attempts)
        .join(manifest, expected.attempt_id == attempt.attempt_id)
        .join(acquisitions, and_(acquired.attempt_id == expected.attempt_id, acquired.sha256 == expected.sha256))
        .join(claims, and_(claim.attempt_id == acquired.attempt_id, claim.sha256 == acquired.sha256))
        .join(digests, and_(digest.namespace == acquired.namespace, digest.sha256 == acquired.sha256))
        .where(
            attempt.attempt_id == handle.attempt_id,
            attempt.namespace == binding.namespace,
            attempt.kind == holder.kind,
            attempt.holder_id == holder.holder_id,
            attempt.generation == holder.generation,
            attempt.worker_id == authority.worker_id,
            attempt.seat_epoch == authority.seat_epoch,
            attempt.state == (PayloadAttemptState.PENDING if pending else PayloadAttemptState.SEALED),
            attempt.member_count == expected_count,
            attempt.member_count == len(handle.members),
            acquired.namespace == attempt.namespace,
            acquired.supplied == expected.supplied,
            claim.kind == attempt.kind,
            claim.holder_id == attempt.holder_id,
            claim.generation == attempt.generation,
            claim.namespace == attempt.namespace,
            claim.incarnation == acquired.incarnation,
            claim.state == (PayloadClaimState.PENDING if pending else PayloadClaimState.SEALED),
            digest.incarnation == acquired.incarnation,
            digest.state == PayloadDigestState.ACTIVE,
            digest.protection_hint == 1,
        )
        .order_by(digest.sha256)
        .with_for_update(of=digests)
    )
    recorded = select(quarantine_links.c.sha256, quarantine_links.c.original_event_id).where(
        quarantine_links.c.attempt_id == handle.attempt_id, quarantine_links.c.namespace == binding.namespace
    )
    versions: dict[str, list[str]] = {}
    if any(member.quarantine_ids for member in handle.members):
        for key, event_id in conn.execute(recorded):
            versions.setdefault(key, []).append(event_id)
    else:
        # Keep the common case on a single coverage query. A handle with
        # omitted evidence must still fail against the independent links.
        coverage = coverage.where(~recorded.exists())
    if not aborting:
        # Each currently open discrepancy must have been linked at admission.
        # A later clearance never erases the earlier acquisition evidence.
        linked = (
            select(quarantine_links.c.original_event_id)
            .where(
                quarantine_links.c.attempt_id == handle.attempt_id,
                quarantine_links.c.namespace == quarantine.c.namespace,
                quarantine_links.c.sha256 == quarantine.c.sha256,
                quarantine_links.c.original_event_id == quarantine.c.original_event_id,
            )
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
    fingerprint: str | None = None
    observed: list[tuple[str, bool]] = []
    receipts: list[str | None] = []
    with conn.execute(coverage).yield_per(_PAGE) as rows:
        for position, row in enumerate(rows):
            if position >= len(handle.members):
                raise PayloadAttemptError("Unexpected payload attempt member")
            member = handle.members[position]
            if row.supplied != (row.temp_id is not None) or (row.byte_receipt is not None and row.current_receipt != row.byte_receipt):
                raise PayloadAttemptError("Payload acquisition no longer matches its digest")
            ids = tuple(sorted(versions[row.sha256])) if row.sha256 in versions else ()
            if pending:
                if AcquiredMember(row.sha256, row.incarnation, row.byte_receipt, row.temp_id, quarantine_ids=ids) != member:
                    raise PayloadAttemptError("Payload pending member does not match acquisition")
            elif VerifiedMember(row.sha256, row.incarnation, row.byte_receipt, attempt_id=handle.attempt_id, quarantine_ids=ids) != member:
                raise PayloadAttemptError("Payload seal does not match acquisition")
            fingerprint = row.manifest_hash
            observed.append((row.sha256, row.supplied))
            receipts.append(row.current_receipt)
    if len(observed) != len(handle.members):
        raise PayloadAttemptError("No complete current payload attempt")
    if stable_hash(observed) != fingerprint:
        raise PayloadAttemptError("Payload manifest changed after admission")
    return now, tuple(receipts)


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
                )
                .values(byte_receipt=case({key: installs[key] for key in page}, value=acquisitions.c.sha256))
            )
            if updated.rowcount != len(page):
                raise PayloadAttemptError("Missing payload acquisition receipts")
        updated = conn.execute(
            claims.update()
            .where(
                claims.c.namespace == binding.namespace,
                claims.c.attempt_id == pending.attempt_id,
                claims.c.state == PayloadClaimState.PENDING,
            )
            .values(state=PayloadClaimState.SEALED)
        )
        if updated.rowcount != len(sealed):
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


def require_seal_on(conn: Connection, binding: PayloadBinding, sealed: SealedAttempt) -> None:
    """Require exact current coverage inside the caller's publication transaction."""
    if not isinstance(sealed, SealedAttempt):
        raise PayloadAttemptError("Expected a sealed payload attempt")
    _coverage_on(conn, binding, sealed)


def _refresh_hints(
    conn: Connection,
    binding: PayloadBinding,
    keys: tuple[str, ...],
    *,
    operation_id: str,
    actor_id: str,
) -> None:
    """Release a hint only after the last live acquisition loses protection.

    Ignore wall time. Even if its claim is missing, a live acquisition
    remains evidence of work in progress until a recorded disposition.
    """
    protected = (
        select(acquisitions.c.attempt_id)
        .join(attempts, attempts.c.attempt_id == acquisitions.c.attempt_id)
        .where(
            acquisitions.c.namespace == digests.c.namespace,
            acquisitions.c.sha256 == digests.c.sha256,
            acquisitions.c.incarnation == digests.c.incarnation,
            attempts.c.namespace == digests.c.namespace,
            attempts.c.state.in_((PayloadAttemptState.PENDING, PayloadAttemptState.SEALED)),
        )
        .exists()
    )
    released = conn.execute(
        select(digests)
        .where(
            digests.c.namespace == binding.namespace,
            digests.c.sha256.in_(keys),
            digests.c.state == PayloadDigestState.ACTIVE,
            digests.c.protection_hint == 1,
            ~protected,
        )
        .order_by(digests.c.sha256)
        .with_for_update()
    ).all()
    for row in released:
        transition_digest(
            conn,
            binding,
            sha256=row.sha256,
            expected=DigestVersion(PayloadDigestState.ACTIVE, row.incarnation),
            state=PayloadDigestState.ACTIVE,
            byte_receipt=row.byte_receipt,
            protection_hint=0,
            operation_id=operation_id,
            actor_id=actor_id,
        )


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
        for keys in batched((m.sha256 for m in pending.members), _PAGE, strict=False):
            _refresh_hints(conn, binding, keys, operation_id=disposition_id, actor_id=pending.authority.worker_id)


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
                remaining -= len(ids)
                batch = attempt_ids.where(attempts.c.attempt_id > ids[-1])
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
            _refresh_hints(conn, binding, keys, operation_id=disposition_id, actor_id=owner)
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
            )
            .values(state=PayloadAttemptState.REAPED)
        )
        if invalidated.rowcount != 1:
            raise PayloadAttemptError("Expected one invalidated payload attempt")
