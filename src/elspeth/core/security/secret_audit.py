"""Durable begin/settle boundary for trusted secret declarations."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

import structlog

from elspeth.contracts.audit import (
    SecretAuditActivity,
    SecretDeclaration,
    SecretResolutionFailureClass,
    SecretResolutionOccurrenceKind,
    SecretResolutionSource,
)
from elspeth.core.landscape.secret_use_repository import SecretUseRepository

SecretLogOccurrenceKind = Literal["mcp", "audit_export_verify", "power_automate_verify"]
SecretAccessLogOccurrenceKind = SecretResolutionOccurrenceKind | SecretLogOccurrenceKind


class SecretLogOutcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"


_SECRET_ACCESS_LOG_OCCURRENCE_KINDS = (
    "run",
    "validate",
    "explain",
    "resume",
    "export_resume",
    "abandon",
    "join",
    "web_validate",
    "web_launch",
    "web_worker",
    "enroll",
    "mcp",
    "audit_export_verify",
    "power_automate_verify",
)


def record_secret_access_without_landscape(
    declaration: SecretDeclaration,
    *,
    occurrence_kind: SecretAccessLogOccurrenceKind,
    outcome: SecretLogOutcome,
) -> None:
    """Write one value-free access outcome where no writable Landscape exists."""
    if type(declaration) is not SecretDeclaration:
        raise TypeError("secret access logging requires an exact owned declaration")
    if occurrence_kind not in _SECRET_ACCESS_LOG_OCCURRENCE_KINDS:
        raise ValueError("unsupported log-only secret access occurrence kind")
    if type(outcome) is not SecretLogOutcome:
        raise TypeError("log-only secret access outcome must be an exact owned outcome")
    structlog.get_logger(__name__).info(
        "secret_access",
        secret_name=declaration.env_var_name,
        occurrence_kind=occurrence_kind,
        outcome=outcome,
    )


@dataclass(slots=True)
class SecretAccessAttempt:
    """One begun access; a crash may deliberately leave it pending."""

    _repository: SecretUseRepository = field(repr=False)
    _resolution_id: str
    _started: float
    _settled: bool = False

    def _latency_ms(self) -> float:
        return (time.perf_counter() - self._started) * 1000.0

    def success(self, *, source: SecretResolutionSource, fingerprint: str | None = None) -> None:
        if self._settled:
            raise RuntimeError("secret access attempt is already settled")
        self._repository.settle_success(
            self._resolution_id,
            source=source,
            fingerprint=fingerprint,
            resolution_latency_ms=self._latency_ms(),
        )
        self._settled = True

    def failure(
        self,
        failure_class: SecretResolutionFailureClass,
        *,
        source: SecretResolutionSource | None,
    ) -> None:
        if self._settled:
            raise RuntimeError("secret access attempt is already settled")
        self._repository.settle_failure(
            self._resolution_id,
            source=source,
            failure_class=failure_class,
            resolution_latency_ms=self._latency_ms(),
        )
        self._settled = True


class SecretAccessRecorder:
    """Bind every access in one command/request/worker occurrence to Landscape."""

    __slots__ = ("activity", "repository")

    def __init__(self, repository: SecretUseRepository, activity: SecretAuditActivity) -> None:
        if type(repository) is not SecretUseRepository or type(activity) is not SecretAuditActivity:
            raise TypeError("secret access recorder requires exact owned repository and activity types")
        self.repository = repository
        self.activity = activity

    def begin(self, declaration: SecretDeclaration) -> SecretAccessAttempt:
        """Commit one pending access and return its settlement handle."""
        return self.begin_many((declaration,))[0]

    def begin_many(self, declarations: tuple[SecretDeclaration, ...]) -> tuple[SecretAccessAttempt, ...]:
        """Commit known accesses together before returning their settlement handles."""
        if type(declarations) is not tuple:
            raise TypeError("secret access recording requires exact owned declarations")
        if any(type(declaration) is not SecretDeclaration for declaration in declarations):
            raise TypeError("secret access recording requires exact owned declarations")
        started = time.perf_counter()
        resolution_ids = self.repository.begin_many(self.activity, declarations)
        return tuple(SecretAccessAttempt(self.repository, resolution_id, started) for resolution_id in resolution_ids)

    def link_to_run(self, run_id: str) -> None:
        self.repository.link_occurrence_to_run(self.activity.occurrence_id, run_id)
