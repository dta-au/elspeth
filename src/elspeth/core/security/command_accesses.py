"""Value-free secret access outcomes retained until a command's Landscape opens."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog

from elspeth.contracts.audit import (
    SecretAuditActivity,
    SecretDeclaration,
    SecretResolutionFailureClass,
    SecretResolutionOccurrenceKind,
    SecretResolutionSource,
)
from elspeth.core.ids import generate_id
from elspeth.core.security.secret_audit import SecretLogOutcome, record_secret_access_without_landscape

if TYPE_CHECKING:
    from elspeth.core.landscape.database import LandscapeDB


@dataclass(slots=True)
class CommandSecretAccess:
    """One command lookup with timing and outcome metadata, never its value."""

    declaration: SecretDeclaration
    began_at: float = field(default_factory=time.time)
    _started: float = field(default_factory=time.perf_counter, repr=False)
    settled_at: float | None = None
    latency_ms: float | None = None
    source: SecretResolutionSource | None = None
    fingerprint: str | None = None
    failure_class: SecretResolutionFailureClass | None = None

    def _settle(self, source: SecretResolutionSource | None) -> None:
        if self.settled_at is not None:
            raise RuntimeError("secret access is already settled")
        self.settled_at = time.time()
        self.latency_ms = (time.perf_counter() - self._started) * 1000.0
        self.source = source

    def success(self, *, source: SecretResolutionSource, fingerprint: str | None = None) -> None:
        self._settle(source)
        self.fingerprint = fingerprint

    def failure(self, failure_class: SecretResolutionFailureClass, *, source: SecretResolutionSource | None) -> None:
        self._settle(source)
        self.failure_class = failure_class


class CommandSecretAccesses:
    """Collect one command's accesses and emit them once without changing its outcome."""

    __slots__ = ("_store_opener", "_waiting", "_written", "activity", "occurrence_id", "run_id", "store_url_override")

    def __init__(
        self,
        kind: SecretResolutionOccurrenceKind,
        run_id: str | None = None,
        *,
        store_url_override: str | None = None,
    ) -> None:
        self.activity = SecretAuditActivity(occurrence_id=generate_id(), occurrence_kind=kind, run_id=None)
        self.run_id = run_id
        self.store_url_override = store_url_override
        self.occurrence_id: str | None = None
        self._waiting: list[CommandSecretAccess] = []
        self._written = 0
        self._store_opener: Callable[[], LandscapeDB | None] | None = None

    @property
    def waiting_accesses(self) -> tuple[CommandSecretAccess, ...]:
        return tuple(self._waiting)

    def set_store_opener(self, opener: Callable[[], LandscapeDB | None]) -> None:
        """Keep the command's established store selection for its final audit attempt."""
        self._store_opener = opener

    def begin(self, declaration: SecretDeclaration) -> CommandSecretAccess:
        if type(declaration) is not SecretDeclaration:
            raise TypeError("command secret access requires an exact owned declaration")
        access = CommandSecretAccess(declaration)
        self._waiting.append(access)
        return access

    def environment(self, name: str) -> str | None:
        """Read one environment value named by a trusted declaration."""
        access = self.begin(SecretDeclaration(env_var_name=name, source="env"))
        value = os.environ.get(name)
        if value is None or value == "":
            access.failure("not_found", source="env")
        else:
            access.success(source="env")
        return value

    def _log_waiting(self) -> None:
        interrupted: BaseException | None = None
        for access in tuple(self._waiting):
            if access.settled_at is None:
                outcome = SecretLogOutcome.PENDING
            elif access.failure_class is not None:
                outcome = SecretLogOutcome.FAILURE
            else:
                outcome = SecretLogOutcome.SUCCESS
            try:
                record_secret_access_without_landscape(
                    access.declaration,
                    occurrence_kind=self.activity.occurrence_kind,
                    outcome=outcome,
                )
            except BaseException as exc:
                if interrupted is None:
                    interrupted = exc
            else:
                self._waiting.remove(access)
        if interrupted is not None:
            raise interrupted

    def _clear_committed_occurrence(self, repository: object) -> None:
        from elspeth.core.landscape.secret_use_repository import SecretUseRepository

        if type(repository) is not SecretUseRepository:
            raise TypeError("command secret write requires an exact owned repository")
        try:
            rows = repository.get_for_occurrence(self.activity.occurrence_id)
        except BaseException:
            return
        if len(rows) == self._written + len(self._waiting):
            self._mark_written()

    def _mark_written(self) -> None:
        self.occurrence_id = self.activity.occurrence_id
        self._written += len(self._waiting)
        self._waiting.clear()

    def store_accesses(self, db: LandscapeDB, *, no_wait: bool = False) -> None:
        """Write retained outcomes once; a refused mid-command write remains pending."""
        if not self._waiting:
            return
        from elspeth.core.landscape.secret_use_repository import SecretUseRepository

        repository = SecretUseRepository(db, no_wait=no_wait)
        try:
            repository.record_command(self.activity, self._waiting, existing_run_id=self.run_id)
        except Exception as exc:
            structlog.get_logger(__name__).info("secret_access_not_stored", error_type=type(exc).__name__)
            return
        except BaseException:
            self._clear_committed_occurrence(repository)
            raise
        self._mark_written()

    def finish(self) -> None:
        """Use an established existing store when possible; otherwise emit outcome logs."""
        if not self._waiting:
            return
        opener = self._store_opener
        if opener is None:
            self._log_waiting()
            return
        try:
            db = opener()
            if db is None:
                self._log_waiting()
                return
            with db:
                self.store_accesses(db, no_wait=True)
            if self._waiting:
                self._log_waiting()
        except Exception:
            self._log_waiting()
        except BaseException:
            with suppress(BaseException):
                self._log_waiting()
            raise


_current: ContextVar[CommandSecretAccesses] = ContextVar("command_secret_accesses")


def current_accesses() -> CommandSecretAccesses:
    """Return the active command collection; missing ownership is a programming error."""
    return _current.get()


def active_accesses() -> CommandSecretAccesses | None:
    """Return the active collection at shared CLI helpers that also have non-command callers."""
    return _current.get(None)


@contextmanager
def command_accesses(
    kind: SecretResolutionOccurrenceKind,
    *,
    run_id: str | None = None,
    store_url_override: str | None = None,
) -> Iterator[CommandSecretAccesses]:
    """Own one command collection through ordinary exits and noticed interruptions."""
    accesses = CommandSecretAccesses(kind, run_id, store_url_override=store_url_override)
    token = _current.set(accesses)
    try:
        yield accesses
    finally:
        try:
            accesses.finish()
        finally:
            _current.reset(token)
