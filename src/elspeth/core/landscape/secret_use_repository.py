"""Lifecycle repository for declared secret accesses."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import ColumnElement

from elspeth.contracts.audit import (
    SecretAuditActivity,
    SecretDeclaration,
    SecretResolution,
    SecretResolutionFailureClass,
    SecretResolutionSource,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.ids import generate_id
from elspeth.core.landscape._database_ops import _safe_database_error_message
from elspeth.core.landscape.database import LandscapeDB, SQLiteBeginBusy, sqlite_standing_wait
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.schema import runs_table, secret_resolutions_table

if TYPE_CHECKING:
    from elspeth.core.security.command_accesses import CommandSecretAccess

_SOURCES = frozenset(("env", "keyvault", "user"))
_FAILURE_CLASSES = frozenset(("not_found", "access_refused", "transport_error", "invalid_response"))


def _minimal_sqlite_write_wait() -> int:
    """Give read-only commands one immediate write attempt before log fallback."""
    return 1


def _finite_nonnegative(value: float, field_name: str) -> None:
    if type(value) not in (int, float) or math.isinf(value) or math.isnan(value) or value < 0:
        raise AuditIntegrityError(f"{field_name} must be a finite non-negative number")


class SecretUseRepository:
    """Commit access begin before lookup and settle it with one compare-and-set."""

    def __init__(self, db: LandscapeDB, *, no_wait: bool = False) -> None:
        if type(no_wait) is not bool:
            raise TypeError("secret access write wait control must be an exact bool")
        self._db = db
        self._sqlite_busy_timeout_ms: Callable[[], int] | None = _minimal_sqlite_write_wait if no_wait else sqlite_standing_wait(db.engine)

    def _require_writable(self) -> None:
        if self._db.is_read_only:
            raise RuntimeError("secret access writes require a writable Landscape handle")

    def begin(self, activity: SecretAuditActivity, declaration: SecretDeclaration) -> str:
        """Commit one pending access before its lookup starts."""
        self._require_writable()
        if type(activity) is not SecretAuditActivity or type(declaration) is not SecretDeclaration:
            raise TypeError("secret access begin requires exact owned activity and declaration types")
        resolution_id = generate_id()
        values = {
            "resolution_id": resolution_id,
            "occurrence_id": activity.occurrence_id,
            "occurrence_kind": activity.occurrence_kind,
            "run_id": activity.run_id,
            "timestamp": time.time(),
            "settled_at": None,
            "env_var_name": declaration.env_var_name,
            "principal_id": declaration.principal_id,
            "source": declaration.source,
            "vault_url": declaration.vault_url,
            "secret_name": declaration.secret_name,
            "outcome": "pending",
            "failure_class": None,
            "fingerprint": None,
            "resolution_latency_ms": None,
        }
        try:
            with self._db.write_connection(sqlite_busy_timeout_ms=self._sqlite_busy_timeout_ms) as connection:
                connection.execute(secret_resolutions_table.insert(), values)
        except (SQLAlchemyError, SQLiteBeginBusy) as exc:
            raise LandscapeRecordError(
                _safe_database_error_message(
                    operation="begin_secret_resolution",
                    action="write",
                    exc=exc,
                    context=f"occurrence_kind={activity.occurrence_kind}",
                )
            ) from exc
        return resolution_id

    def record_command(
        self,
        activity: SecretAuditActivity,
        accesses: Sequence[CommandSecretAccess],
        *,
        existing_run_id: str | None,
    ) -> None:
        """Insert the finished accesses of one command in one transaction."""
        self._require_writable()
        if type(activity) is not SecretAuditActivity:
            raise TypeError("command secret recording requires an exact owned activity")
        from elspeth.core.security.command_accesses import CommandSecretAccess

        if not accesses or any(type(access) is not CommandSecretAccess for access in accesses):
            raise TypeError("command secret recording requires finished owned accesses")
        try:
            with self._db.write_connection(sqlite_busy_timeout_ms=self._sqlite_busy_timeout_ms) as connection:
                linked_run_id = None
                if existing_run_id is not None:
                    linked_run_id = connection.execute(
                        select(runs_table.c.run_id).where(runs_table.c.run_id == existing_run_id)
                    ).scalar_one_or_none()
                for access in accesses:
                    if access.settled_at is None or access.latency_ms is None:
                        raise AuditIntegrityError("command secret accesses must be settled before recording")
                    _finite_nonnegative(access.latency_ms, "resolution_latency_ms")
                    resolution_id = generate_id()
                    connection.execute(
                        secret_resolutions_table.insert(),
                        {
                            "resolution_id": resolution_id,
                            "occurrence_id": activity.occurrence_id,
                            "occurrence_kind": activity.occurrence_kind,
                            "run_id": linked_run_id,
                            "timestamp": access.began_at,
                            "settled_at": None,
                            "env_var_name": access.declaration.env_var_name,
                            "principal_id": access.declaration.principal_id,
                            "source": access.declaration.source,
                            "vault_url": access.declaration.vault_url,
                            "secret_name": access.declaration.secret_name,
                            "outcome": "pending",
                            "failure_class": None,
                            "fingerprint": None,
                            "resolution_latency_ms": None,
                        },
                    )
                    result = connection.execute(
                        update(secret_resolutions_table)
                        .where(secret_resolutions_table.c.resolution_id == resolution_id)
                        .where(secret_resolutions_table.c.outcome == "pending")
                        .where(secret_resolutions_table.c.settled_at.is_(None))
                        .values(
                            source=access.source,
                            outcome="failure" if access.failure_class is not None else "success",
                            failure_class=access.failure_class,
                            fingerprint=access.fingerprint,
                            settled_at=access.settled_at,
                            resolution_latency_ms=access.latency_ms,
                        )
                    )
                    if result.rowcount != 1:
                        raise AuditIntegrityError(f"Expected one pending command secret resolution for {resolution_id!r}")
        except (SQLAlchemyError, SQLiteBeginBusy) as exc:
            raise LandscapeRecordError(
                _safe_database_error_message(
                    operation="record_command_secret_resolutions",
                    action="write",
                    exc=exc,
                    context=f"occurrence_kind={activity.occurrence_kind}",
                )
            ) from exc

    def settle_success(
        self,
        resolution_id: str,
        *,
        source: SecretResolutionSource,
        fingerprint: str | None,
        resolution_latency_ms: float,
    ) -> None:
        self._settle(
            resolution_id,
            source=source,
            outcome="success",
            failure_class=None,
            fingerprint=fingerprint,
            resolution_latency_ms=resolution_latency_ms,
        )

    def settle_failure(
        self,
        resolution_id: str,
        *,
        source: SecretResolutionSource | None,
        failure_class: SecretResolutionFailureClass,
        resolution_latency_ms: float,
    ) -> None:
        self._settle(
            resolution_id,
            source=source,
            outcome="failure",
            failure_class=failure_class,
            fingerprint=None,
            resolution_latency_ms=resolution_latency_ms,
        )

    def _settle(
        self,
        resolution_id: str,
        *,
        source: SecretResolutionSource | None,
        outcome: str,
        failure_class: SecretResolutionFailureClass | None,
        fingerprint: str | None,
        resolution_latency_ms: float,
    ) -> None:
        self._require_writable()
        if type(resolution_id) is not str or not resolution_id:
            raise AuditIntegrityError("resolution_id must be non-empty text")
        if source is not None and source not in _SOURCES:
            raise AuditIntegrityError(f"Unsupported secret resolution source: {source!r}")
        if failure_class is not None and failure_class not in _FAILURE_CLASSES:
            raise AuditIntegrityError(f"Unsupported secret resolution failure class: {failure_class!r}")
        if fingerprint is not None and (len(fingerprint) != 64 or not all(character in "0123456789abcdef" for character in fingerprint)):
            raise AuditIntegrityError("Secret resolution fingerprint must be 64-character lowercase hexadecimal text")
        _finite_nonnegative(resolution_latency_ms, "resolution_latency_ms")
        statement = (
            update(secret_resolutions_table)
            .where(secret_resolutions_table.c.resolution_id == resolution_id)
            .where(secret_resolutions_table.c.outcome == "pending")
            .where(secret_resolutions_table.c.settled_at.is_(None))
            .values(
                source=source,
                outcome=outcome,
                failure_class=failure_class,
                fingerprint=fingerprint,
                settled_at=time.time(),
                resolution_latency_ms=resolution_latency_ms,
            )
        )
        try:
            with self._db.write_connection(sqlite_busy_timeout_ms=self._sqlite_busy_timeout_ms) as connection:
                result = connection.execute(statement)
                if result.rowcount != 1:
                    raise AuditIntegrityError(f"Expected one pending secret resolution for {resolution_id!r}")
        except (SQLAlchemyError, SQLiteBeginBusy) as exc:
            raise LandscapeRecordError(
                _safe_database_error_message(
                    operation="settle_secret_resolution",
                    action="write",
                    exc=exc,
                    context=f"resolution_id={resolution_id}",
                )
            ) from exc

    def link_occurrence_to_run(self, occurrence_id: str, run_id: str) -> None:
        """Link every still-unlinked access in one occurrence after its run exists."""
        self._require_writable()
        if type(occurrence_id) is not str or not occurrence_id or type(run_id) is not str or not run_id:
            raise AuditIntegrityError("Secret occurrence and run identifiers must be non-empty text")
        statement = (
            update(secret_resolutions_table)
            .where(secret_resolutions_table.c.occurrence_id == occurrence_id)
            .where(secret_resolutions_table.c.run_id.is_(None))
            .values(run_id=run_id)
        )
        try:
            with self._db.write_connection(sqlite_busy_timeout_ms=self._sqlite_busy_timeout_ms) as connection:
                result = connection.execute(statement)
                if result.rowcount < 1:
                    raise AuditIntegrityError(f"Expected at least one unlinked secret resolution for occurrence {occurrence_id!r}")
        except (SQLAlchemyError, SQLiteBeginBusy) as exc:
            raise LandscapeRecordError(
                _safe_database_error_message(
                    operation="link_secret_resolution_occurrence",
                    action="write",
                    exc=exc,
                    context=f"occurrence_id={occurrence_id} run_id={run_id}",
                )
            ) from exc

    def link_occurrence_to_existing_run(self, occurrence_id: str, run_id: str) -> bool:
        """Link an occurrence when the named run is already present."""
        self._require_writable()
        if type(occurrence_id) is not str or not occurrence_id or type(run_id) is not str or not run_id:
            raise AuditIntegrityError("Secret occurrence and run identifiers must be non-empty text")
        try:
            with self._db.write_connection(sqlite_busy_timeout_ms=self._sqlite_busy_timeout_ms) as connection:
                present = connection.execute(select(runs_table.c.run_id).where(runs_table.c.run_id == run_id)).scalar_one_or_none()
                if present is None:
                    return False
                result = connection.execute(
                    update(secret_resolutions_table)
                    .where(secret_resolutions_table.c.occurrence_id == occurrence_id)
                    .where(secret_resolutions_table.c.run_id.is_(None))
                    .values(run_id=run_id)
                )
                if result.rowcount < 1:
                    raise AuditIntegrityError(f"Expected at least one unlinked secret resolution for occurrence {occurrence_id!r}")
        except (SQLAlchemyError, SQLiteBeginBusy) as exc:
            raise LandscapeRecordError(
                _safe_database_error_message(
                    operation="link_secret_resolution_occurrence_if_run_exists",
                    action="write",
                    exc=exc,
                    context=f"occurrence_id={occurrence_id} run_id={run_id}",
                )
            ) from exc
        return True

    def run_exists(self, run_id: str) -> bool:
        """Whether the current Landscape already contains the named run."""
        if type(run_id) is not str or not run_id:
            raise AuditIntegrityError("run_id must be non-empty text")
        with self._db.read_only_connection() as connection:
            return connection.execute(select(runs_table.c.run_id).where(runs_table.c.run_id == run_id)).scalar_one_or_none() is not None

    def get_for_occurrence(self, occurrence_id: str) -> list[SecretResolution]:
        return self._get(secret_resolutions_table.c.occurrence_id == occurrence_id)

    def get_for_run(self, run_id: str) -> list[SecretResolution]:
        return self._get(secret_resolutions_table.c.run_id == run_id)

    def _get(self, predicate: ColumnElement[bool]) -> list[SecretResolution]:
        with self._db.read_only_connection() as connection:
            rows = connection.execute(
                select(secret_resolutions_table)
                .where(predicate)
                .order_by(secret_resolutions_table.c.timestamp, secret_resolutions_table.c.resolution_id)
            ).fetchall()
        return [
            SecretResolution(
                resolution_id=row.resolution_id,
                occurrence_id=row.occurrence_id,
                occurrence_kind=row.occurrence_kind,
                run_id=row.run_id,
                timestamp=row.timestamp,
                settled_at=row.settled_at,
                env_var_name=row.env_var_name,
                principal_id=row.principal_id,
                source=row.source,
                outcome=row.outcome,
                failure_class=row.failure_class,
                fingerprint=row.fingerprint,
                vault_url=row.vault_url,
                secret_name=row.secret_name,
                resolution_latency_ms=row.resolution_latency_ms,
            )
            for row in rows
        ]
