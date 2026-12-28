"""Original inputs accepted at run admission."""

from __future__ import annotations

from dataclasses import dataclass

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_identity import (
    PayloadAssociation,
    PayloadAuthority,
    PayloadBinding,
    PayloadLedgerError,
    PayloadRunMode,
    _validate_id,
)


class PayloadAdmissionError(PayloadLedgerError):
    """The run header, staged payloads and admission authority must agree."""


@dataclass(frozen=True, slots=True)
class AuditOnlyAdmission:
    """Explicit zero obligations. No payload authority may be derived from this header."""


@dataclass(frozen=True, slots=True)
class RunPayloadAdmission:
    """Immutable preflight inputs. A cancelled start cannot publish any bytes."""

    binding: PayloadBinding
    staging: PayloadAuthority
    request_id: str
    inputs: tuple[PayloadAssociation, ...]
    mode: PayloadRunMode
    source_run_id: str | None = None

    def __post_init__(self) -> None:
        _validate_id(self.request_id, 128)
        if (
            not isinstance(self.binding, PayloadBinding)
            or not isinstance(self.staging, PayloadAuthority)
            or self.staging.active_run
            or type(self.inputs) is not tuple
            or any(type(role) is not PayloadAssociation for role in self.inputs)
            or tuple(sorted(set(self.inputs), key=lambda role: (role.field_name, role.sha256, role.critical))) != self.inputs
            or not isinstance(self.mode, PayloadRunMode)
            or self.mode is PayloadRunMode.AUDIT_ONLY
        ):
            raise PayloadAdmissionError("Expected an exact staged RUN request")
        if self.source_run_id is not None:
            _validate_id(self.source_run_id, 64)
            if self.source_run_id == self.staging.run_id:
                raise PayloadAdmissionError("A run cannot inherit itself")
        if self.mode is PayloadRunMode.CANCELLED and (self.inputs or self.source_run_id is not None or self.staging.staging_permit is None):
            raise PayloadAdmissionError("Cancellation requires a permit and no inputs")

    @property
    def input_roles(self) -> tuple[tuple[str, str, bool], ...]:
        return tuple((role.field_name, role.sha256, role.critical) for role in self.inputs)

    def fingerprint(self) -> str:
        permit = self.staging.staging_permit
        return stable_hash(
            (
                (self.binding.store_id, self.binding.namespace, self.binding.root_id),
                self.staging.run_id,
                self.staging.worker_id,
                self.request_id,
                None if permit is None else (permit.permit_id, str(permit.permit_epoch), permit.subject_hash),
                self.mode.value,
                self.source_run_id,
                self.input_roles,
            )
        )
