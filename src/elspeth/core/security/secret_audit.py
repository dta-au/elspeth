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
from elspeth.core.landscape.errors import LandscapeRecordError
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
        principal_id=declaration.principal_id,
        occurrence_kind=occurrence_kind,
        outcome=outcome,
    )


def record_secret_access_begin_without_landscape(
    declaration: SecretDeclaration,
    *,
    occurrence_kind: SecretAccessLogOccurrenceKind,
) -> None:
    """Write a value-free marker immediately before an external secret call."""
    if type(declaration) is not SecretDeclaration:
        raise TypeError("secret access begin logging requires an exact owned declaration")
    if occurrence_kind not in _SECRET_ACCESS_LOG_OCCURRENCE_KINDS:
        raise ValueError("unsupported log-only secret access occurrence kind")
    structlog.get_logger(__name__).info(
        "secret_access_begin",
        secret_name=declaration.env_var_name,
        principal_id=declaration.principal_id,
        occurrence_kind=occurrence_kind,
        outcome="pending",
    )


@dataclass(slots=True)
class SecretAccessAttempt:
    """One begun access; a crash may deliberately leave it pending."""

    _repository: SecretUseRepository | None = field(repr=False)
    _resolution_id: str | None
    _declaration: SecretDeclaration
    _occurrence_kind: SecretAccessLogOccurrenceKind
    _started: float
    _log_on_write_failure: bool = False
    _settled: bool = False

    def _latency_ms(self) -> float:
        return (time.perf_counter() - self._started) * 1000.0

    def success(self, *, source: SecretResolutionSource, fingerprint: str | None = None) -> None:
        if self._settled:
            raise RuntimeError("secret access attempt is already settled")
        if self._repository is None:
            record_secret_access_without_landscape(
                self._declaration,
                occurrence_kind=self._occurrence_kind,
                outcome=SecretLogOutcome.SUCCESS,
            )
        else:
            assert self._resolution_id is not None
            try:
                self._repository.settle_success(
                    self._resolution_id,
                    source=source,
                    fingerprint=fingerprint,
                    resolution_latency_ms=self._latency_ms(),
                )
            except (LandscapeRecordError, RuntimeError):
                if not self._log_on_write_failure:
                    raise
                record_secret_access_without_landscape(
                    self._declaration,
                    occurrence_kind=self._occurrence_kind,
                    outcome=SecretLogOutcome.SUCCESS,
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
        if self._repository is None:
            record_secret_access_without_landscape(
                self._declaration,
                occurrence_kind=self._occurrence_kind,
                outcome=SecretLogOutcome.FAILURE,
            )
        else:
            assert self._resolution_id is not None
            try:
                self._repository.settle_failure(
                    self._resolution_id,
                    source=source,
                    failure_class=failure_class,
                    resolution_latency_ms=self._latency_ms(),
                )
            except (LandscapeRecordError, RuntimeError):
                if not self._log_on_write_failure:
                    raise
                record_secret_access_without_landscape(
                    self._declaration,
                    occurrence_kind=self._occurrence_kind,
                    outcome=SecretLogOutcome.FAILURE,
                )
        self._settled = True


class SecretAccessRecorder:
    """Bind every access in one command/request/worker occurrence to Landscape."""

    __slots__ = ("_log_on_write_failure", "activity", "repository")

    def __init__(
        self,
        repository: SecretUseRepository | None,
        activity: SecretAuditActivity,
        *,
        log_on_write_failure: bool = False,
    ) -> None:
        if (repository is not None and type(repository) is not SecretUseRepository) or type(activity) is not SecretAuditActivity:
            raise TypeError("secret access recorder requires exact owned repository and activity types")
        self.repository = repository
        self.activity = activity
        self._log_on_write_failure = log_on_write_failure

    @classmethod
    def without_landscape(cls, occurrence_kind: SecretResolutionOccurrenceKind) -> SecretAccessRecorder:
        """Return the same recorder boundary backed by one outcome log per access."""
        if occurrence_kind not in _SECRET_ACCESS_LOG_OCCURRENCE_KINDS:
            raise ValueError("unsupported log-only secret access occurrence kind")
        return cls(
            None,
            SecretAuditActivity(occurrence_id="log-only", occurrence_kind=occurrence_kind, run_id=None),
        )

    def begin(self, declaration: SecretDeclaration) -> SecretAccessAttempt:
        """Commit one pending access and return its settlement handle."""
        if type(declaration) is not SecretDeclaration:
            raise TypeError("secret access recording requires exact owned declarations")
        repository = self.repository
        started = time.perf_counter()
        if repository is None:
            return SecretAccessAttempt(None, None, declaration, self.activity.occurrence_kind, started)
        try:
            resolution_id = repository.begin(self.activity, declaration)
        except (LandscapeRecordError, RuntimeError):
            if not self._log_on_write_failure:
                raise
            self.repository = None
            return SecretAccessAttempt(
                None,
                None,
                declaration,
                self.activity.occurrence_kind,
                started,
                self._log_on_write_failure,
            )
        return SecretAccessAttempt(
            repository,
            resolution_id,
            declaration,
            self.activity.occurrence_kind,
            started,
            self._log_on_write_failure,
        )

    def link_to_run(self, run_id: str) -> None:
        if self.repository is not None:
            self.repository.link_occurrence_to_run(self.activity.occurrence_id, run_id)

    def link_to_existing_run(self, run_id: str) -> bool:
        """Link persistent access rows when the run already exists."""
        if self.repository is None:
            return False
        return self.repository.link_occurrence_to_existing_run(self.activity.occurrence_id, run_id)

    def has_persistent_records(self) -> bool:
        """Whether this occurrence wrote at least one Landscape row."""
        return self.repository is not None and bool(self.repository.get_for_occurrence(self.activity.occurrence_id))
