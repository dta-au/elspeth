"""Durable begin/settle boundary for trusted secret declarations."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from elspeth.contracts.audit import (
    SecretAuditActivity,
    SecretDeclaration,
    SecretResolutionFailureClass,
    SecretResolutionSource,
)
from elspeth.core.landscape.secret_use_repository import SecretUseRepository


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
        if type(declaration) is not SecretDeclaration:
            raise TypeError("secret access recording requires an exact owned declaration")
        resolution_id = self.repository.begin(self.activity, declaration)
        return SecretAccessAttempt(self.repository, resolution_id, time.perf_counter())

    def link_to_run(self, run_id: str) -> None:
        self.repository.link_occurrence_to_run(self.activity.occurrence_id, run_id)
