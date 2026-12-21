"""Exact payload acquisitions and the evidence accepted at run admission."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_identity import (
    PayloadAttemptError,
    PayloadAuthority,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadRunMode,
    UsePin,
    _check_digest,
    _check_id,
    _check_quarantine_ids,
    _check_text,
    _check_version,
)
from elspeth.contracts.run_start import RunStartPermitBinding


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


class PayloadAdmissionError(PayloadLedgerError):
    """The run header, staged payloads and admission authority must agree."""


@dataclass(frozen=True, slots=True)
class AuditOnlyAdmission:
    """Explicit zero obligations. No payload authority may be derived from this header."""


@dataclass(frozen=True, slots=True)
class RunPayloadAdmission:
    """One exact staging request. A cancellation retires all its remaining work."""

    binding: PayloadBinding
    staging: PayloadAuthority
    request_id: str
    sealed: tuple[SealedAttempt, ...]
    mode: PayloadRunMode
    cancellation_id: str | None = field(default=None, kw_only=True)
    source_pin: UsePin | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.binding, PayloadBinding)
            or not isinstance(self.staging, PayloadAuthority)
            or self.staging.holder.kind is not PayloadHolderKind.RUN
            or self.staging.active_run
            or type(self.request_id) is not str
            or not 1 <= len(self.request_id) <= 128
            or not isinstance(self.mode, PayloadRunMode)
            or self.mode is PayloadRunMode.AUDIT_ONLY
        ):
            raise PayloadAdmissionError("Expected an exact staged RUN request")
        if (
            type(self.sealed) is not tuple
            or any(not isinstance(s, SealedAttempt) or s.authority != self.staging for s in self.sealed)
            or any(member.attempt_id != seal.attempt_id for seal in self.sealed for member in seal.members)
            or len({s.attempt_id for s in self.sealed}) != len(self.sealed)
        ):
            raise PayloadAdmissionError("Expected distinct seals of the same staged RUN")
        if self.mode is PayloadRunMode.CANCELLED:
            if (
                self.sealed
                or self.source_pin is not None
                or type(self.cancellation_id) is not str
                or not 1 <= len(self.cancellation_id) <= 64
            ):
                raise PayloadAdmissionError("Cancellation requires one disposition and no publication")
        elif self.cancellation_id is not None:
            raise PayloadAdmissionError("Unexpected cancellation disposition")
        if self.source_pin is not None and (
            not isinstance(self.source_pin, UsePin)
            or self.source_pin.owner_id != self.staging.reservation_id
            or self.source_pin.namespace != self.binding.namespace
        ):
            raise PayloadAdmissionError("Source pin does not belong to this reservation")

    def fingerprint(self, permit: RunStartPermitBinding | None) -> str:
        """Commit the exact receipt selection independently of argument order."""
        return stable_hash(
            {
                "binding": (self.binding.store_id, self.binding.namespace, self.binding.root_id),
                "run": (self.staging.holder.holder_id, str(self.staging.holder.generation)),
                "request": (self.staging.worker_id, self.staging.reservation_id, self.request_id),
                "permit": None if permit is None else (permit.permit_id, str(permit.permit_epoch), permit.subject_hash),
                "mode": self.mode.value,
                "cancellation": self.cancellation_id,
                "source_pin": None
                if self.source_pin is None
                else (
                    self.source_pin.pin_id,
                    self.source_pin.holder.kind.value,
                    self.source_pin.holder.holder_id,
                    str(self.source_pin.holder.generation),
                    self.source_pin.issued_at.isoformat(),
                    self.source_pin.expires_at.isoformat(),
                    self.source_pin.manifest_hash,
                ),
                "sealed": [
                    (seal.attempt_id, [(m.sha256, str(m.incarnation), m.byte_receipt, m.quarantine_ids) for m in seal.members])
                    for seal in sorted(self.sealed, key=lambda s: s.attempt_id)
                ],
            }
        )
