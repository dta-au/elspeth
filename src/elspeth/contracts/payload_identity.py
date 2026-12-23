"""Portable payload identities, grants and typed refusal reasons.

These values name requests and observations. Each operation checks current
ownership against Landscape before using them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path

from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus


class PayloadHolderKind(StrEnum):
    RUN = "RUN"
    SHARE = "SHARE"


class PayloadRunMode(StrEnum):
    RUNNABLE = "RUNNABLE"
    CANCELLED = "CANCELLED"
    AUDIT_ONLY = "AUDIT_ONLY"


class PayloadLedgerError(Exception):
    """Base class for payload ledger refusals."""


@dataclass(frozen=True, slots=True)
class PayloadBinding:
    """An exact READY binding of one payload root. Grants nothing by itself."""

    store_id: str
    namespace: str
    root_id: str
    root: Path


class PayloadAuthorityError(PayloadLedgerError):
    """The supplied identity cannot act for this holder generation."""


class RunTakenOverError(PayloadAuthorityError):
    """A member's run has a new leader. The message is the text the operator reads."""

    def __init__(self) -> None:
        super().__init__(
            "Another process has taken over this run. This worker stopped; its open rows are processed by the other one. Nothing is lost."
        )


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
    staging_permit: RunStartPermitBinding | None = field(default=None, kw_only=True, repr=False)
    token: CoordinationToken | None = field(default=None, kw_only=True)
    member_token: WorkerMembershipToken | None = field(default=None, kw_only=True)
    item: TokenWorkItem | None = field(default=None, kw_only=True, repr=False)

    @property
    def active_run(self) -> bool:
        """Distinguish the two worker scopes from a staging or share reservation."""
        return self.token is not None or self.member_token is not None

    @property
    def expire_unadmitted(self) -> bool:
        """A direct preflight can expire without a permit cancellation."""
        return self.holder.kind is PayloadHolderKind.RUN and not self.active_run and self.staging_permit is None

    def __post_init__(self) -> None:
        if not isinstance(self.holder, HolderKey):
            raise PayloadAuthorityError("Expected a payload holder key")
        _validate_id(self.worker_id, 128)
        if self.staging_permit is not None and (
            type(self.staging_permit) is not RunStartPermitBinding
            or self.holder.kind is not PayloadHolderKind.RUN
            or self.active_run
            or self.staging_permit.run_id != self.holder.holder_id
        ):
            raise PayloadAuthorityError("Expected the exact permit of a staged RUN")
        if type(self.reservation_id) is not str or re.fullmatch(r"[0-9a-f]{32}", self.reservation_id) is None:
            raise PayloadAuthorityError("Invalid payload reservation identifier")
        if self.member_token is not None:
            member = self.member_token
            if (
                self.token is not None
                or type(member) is not WorkerMembershipToken
                or self.holder.kind is not PayloadHolderKind.RUN
                or type(self.seat_epoch) is not int
                or self.seat_epoch < 1
                or type(member.run_id) is not str
                or member.run_id != self.holder.holder_id
                or type(member.worker_id) is not str
                or member.worker_id != self.worker_id
            ):
                raise PayloadAuthorityError("Expected the exact run membership")
            item = self.item
            if item is not None:
                if (
                    type(item) is not TokenWorkItem
                    or type(item.run_id) is not str
                    or item.run_id != member.run_id
                    or type(item.lease_owner) is not str
                    or item.lease_owner != member.worker_id
                    or item.status is not TokenWorkStatus.LEASED
                    or type(item.attempt) is not int
                    or item.attempt < 1
                ):
                    raise PayloadAuthorityError("Expected this member's exact leased work item")
                for identifier in (item.work_item_id, item.token_id, item.row_id):
                    _validate_id(identifier, 64)
            return
        if self.item is not None:
            raise PayloadAuthorityError("Item authority requires membership")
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


class PayloadAttemptError(PayloadLedgerError):
    """An attempted transition does not cover the exact current acquisition."""


class PayloadUnderRemovalError(PayloadAttemptError):
    """Retention is removing the content. The acquisition claimed nothing and waits for the removal."""


# What the operator can do when a run waited for a removal that nobody is working on. They name no payload and no path.
PAYLOAD_REMOVAL_STOPPED = (
    "The run stores content whose removal was begun and has stopped before its end. "
    "Run {command} again: it finishes the removal. "
    "Then `elspeth resume` continues the run; start it again if resume is refused."
)
PAYLOAD_REMOVAL_UNRESOLVED = (
    "The run stores content whose removal was requested, and the command ended before it recorded the result. "
    "Run {command} again: it names the file. Then follow the guidance for an unresolved issuance in "
    "docs/runbooks/database-maintenance.md. When that is settled, `elspeth resume` continues the run; "
    "start it again if resume is refused."
)


class PayloadUnregisteredError(PayloadAttemptError):
    """The store has no usable registration for a digest whose bytes were not supplied.

    The ledger is consistent. A contradiction, a hold for investigation or a
    storage fault never raises this type.
    """

    def __init__(self, digests: tuple[str, ...]) -> None:
        for digest in digests:
            _check_digest(digest)
        if not digests:
            raise ValueError("Expected at least one unregistered payload digest")
        super().__init__(
            "This managed store has no registered payload with a current receipt for a referenced digest. "
            "Check the reference and stage the original bytes in this store before retrying."
        )
        self.digests = frozenset(digests)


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


class PayloadPublicationError(PayloadLedgerError):
    """The publication does not match its authority, dependencies or prior identity."""


def _text(value: str, limit: int | None = None) -> None:
    if type(value) is not str or not value or "\x00" in value or (limit is not None and len(value) > limit):
        raise PayloadPublicationError("Invalid payload publication identifier")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PayloadPublicationError("Invalid payload publication identifier") from exc


def _digest(value: str) -> None:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise PayloadPublicationError("Invalid publication digest")


@dataclass(frozen=True, slots=True)
class PayloadAssociation:
    field_name: str
    sha256: str
    critical: bool

    def __post_init__(self) -> None:
        _text(self.field_name, 512)
        _digest(self.sha256)
        if type(self.critical) is not bool:
            raise PayloadPublicationError("Expected explicit payload criticality")


_MAX_DURATION = timedelta(minutes=5)


class PayloadPinError(PayloadLedgerError):
    """The requested protection or handoff lacks exact, current evidence."""


def _check_time(value: datetime) -> None:
    if type(value) is not datetime or value.utcoffset() != timedelta(0):
        raise PayloadPinError("Expected an aware UTC time")


@dataclass(frozen=True, slots=True)
class ShareGrant:
    """Identity authenticated by the caller, including the immutable expiry ceiling."""

    namespace: str
    holder: HolderKey
    scope: str
    grant_hash: str
    expires_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.holder, HolderKey) or self.holder.kind is not PayloadHolderKind.SHARE:
            raise PayloadPinError("A grant requires a SHARE holder")
        _validate_id(self.namespace, 64)
        _validate_id(self.scope, 128)
        _check_digest(self.grant_hash)
        _check_time(self.expires_at)


@dataclass(frozen=True, slots=True)
class PinMember:
    sha256: str
    incarnation: int
    attempt_id: str

    def __post_init__(self) -> None:
        _check_version(self.sha256, self.incarnation)
        _check_id(self.attempt_id)


def _check_members(members: tuple[PinMember, ...]) -> None:
    if type(members) is not tuple or not members or any(not isinstance(m, PinMember) for m in members):
        raise PayloadPinError("Expected a nonempty pin manifest")
    if tuple(m.sha256 for m in members) != tuple(sorted({m.sha256 for m in members})):
        raise PayloadPinError("Expected distinct pin members in digest order")


@dataclass(frozen=True, slots=True)
class UsePin:
    pin_id: str
    namespace: str
    holder: HolderKey
    owner_id: str
    issued_at: datetime
    expires_at: datetime
    members: tuple[PinMember, ...]
    manifest_hash: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _validate_id(self.pin_id, 64)
        _validate_id(self.namespace, 64)
        _validate_id(self.owner_id, 128)
        _check_time(self.issued_at)
        _check_time(self.expires_at)
        # The interval of an issuance is bounded where it is issued. A recorded
        # end can lie later, because its owner's progress moves it.
        if not isinstance(self.holder, HolderKey) or self.expires_at <= self.issued_at:
            raise PayloadPinError("Invalid pin holder or duration")
        _check_members(self.members)
        # Immutable members let each page check the full header without
        # hashing the complete manifest again. Replacement recomputes it.
        object.__setattr__(self, "manifest_hash", stable_hash([(m.sha256, str(m.incarnation), m.attempt_id) for m in self.members]))


@dataclass(frozen=True, slots=True)
class ImportAcceptance:
    import_id: str
    pin_id: str
    destination_id: str
    manifest_hash: str
    accepted_at: datetime

    def __post_init__(self) -> None:
        _validate_id(self.import_id, 64)
        _validate_id(self.pin_id, 64)
        _validate_id(self.destination_id, 128)
        _check_digest(self.manifest_hash)
        _check_time(self.accepted_at)
