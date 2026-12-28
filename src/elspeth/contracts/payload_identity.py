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
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus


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
    """The supplied identity cannot act for this run."""


class RunTakenOverError(PayloadAuthorityError):
    """A member's run has a new leader. The message is the text the operator reads."""

    def __init__(self) -> None:
        super().__init__(
            "Another process has taken over this run. This worker stopped; its open rows are processed by the other one. Nothing is lost."
        )


def _validate_id(value: str, limit: int) -> None:
    if type(value) is not str or not 1 <= len(value) <= limit or "\x00" in value:
        raise PayloadAuthorityError("Invalid payload identifier")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PayloadAuthorityError("Invalid payload identifier") from exc


@dataclass(frozen=True, slots=True)
class PayloadAuthority:
    """A run worker or preflight request. Every deciding transaction must recheck it."""

    run_id: str
    worker_id: str
    seat_epoch: int | None
    staging_permit: RunStartPermitBinding | None = field(default=None, kw_only=True, repr=False)
    token: CoordinationToken | None = field(default=None, kw_only=True)
    member_token: WorkerMembershipToken | None = field(default=None, kw_only=True)
    item: TokenWorkItem | None = field(default=None, kw_only=True, repr=False)

    @property
    def active_run(self) -> bool:
        """Distinguish the two worker scopes from a preflight request."""
        return self.token is not None or self.member_token is not None

    def __post_init__(self) -> None:
        _validate_id(self.run_id, 64)
        _validate_id(self.worker_id, 128)
        if self.staging_permit is not None and (
            type(self.staging_permit) is not RunStartPermitBinding or self.active_run or self.staging_permit.run_id != self.run_id
        ):
            raise PayloadAuthorityError("Expected the exact permit of a staged RUN")
        if self.member_token is not None:
            member = self.member_token
            if (
                self.token is not None
                or type(member) is not WorkerMembershipToken
                or type(self.seat_epoch) is not int
                or self.seat_epoch < 1
                or type(member.run_id) is not str
                or member.run_id != self.run_id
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
            type(self.seat_epoch) is not int
            or self.seat_epoch < 1
            or not isinstance(self.token, CoordinationToken)
            or type(self.token.run_id) is not str
            or type(self.token.worker_id) is not str
            or type(self.token.leader_epoch) is not int
            or self.token.run_id != self.run_id
            or self.token.worker_id != self.worker_id
            or self.token.leader_epoch != self.seat_epoch
        ):
            raise PayloadAuthorityError("Expected the exact run leader token")


class PayloadUnregisteredError(PayloadLedgerError):
    """The store has no usable registration for a digest whose bytes were not supplied.

    The ledger is consistent. A contradiction or a storage fault never raises this type.
    """

    def __init__(self, digests: tuple[str, ...]) -> None:
        for digest in digests:
            _check_digest(digest)
        if not digests:
            raise ValueError("Expected at least one unregistered payload digest")
        super().__init__(
            "This managed store has no accessible registration for a referenced digest. "
            "Check the reference and stage the original bytes in this store before retrying."
        )
        self.digests = frozenset(digests)


def _check_digest(sha256: str) -> None:
    if type(sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise PayloadLedgerError("Invalid payload digest")


@dataclass(frozen=True, slots=True)
class PayloadAssociation:
    field_name: str
    sha256: str
    critical: bool

    def __post_init__(self) -> None:
        _validate_id(self.field_name, 512)
        _check_digest(self.sha256)
        if type(self.critical) is not bool:
            raise PayloadLedgerError("Expected explicit payload criticality")


class PayloadGrantError(PayloadLedgerError):
    """The requested protection or handoff lacks exact, current evidence."""


def _check_time(value: datetime) -> None:
    if type(value) is not datetime or value.utcoffset() != timedelta(0):
        raise PayloadGrantError("Expected an aware UTC time")


@dataclass(frozen=True, slots=True)
class ShareGrant:
    """Identity authenticated by the caller, including the immutable expiry ceiling."""

    namespace: str
    grant_id: str
    scope: str
    grant_hash: str
    expires_at: datetime

    def __post_init__(self) -> None:
        _validate_id(self.grant_id, 64)
        if self.scope not in ("inspect", "import"):
            raise PayloadGrantError("Invalid review grant issue")
        _validate_id(self.namespace, 64)
        _validate_id(self.scope, 128)
        _check_digest(self.grant_hash)
        _check_time(self.expires_at)


@dataclass(frozen=True, slots=True)
class ImportAcceptance:
    import_id: str
    grant_id: str
    destination_id: str
    manifest_hash: str
    accepted_at: datetime

    def __post_init__(self) -> None:
        _validate_id(self.import_id, 64)
        _validate_id(self.grant_id, 64)
        _validate_id(self.destination_id, 128)
        _check_digest(self.manifest_hash)
        _check_time(self.accepted_at)
