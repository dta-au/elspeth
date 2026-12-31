"""Source/sink operation lifecycle persistence (split from ``ExecutionRepository``).

Owns the ``operations`` table: operations are the source/sink equivalent of
node_states — a parent context for external calls made during load() or
write(). Operation-parented call rows themselves live with
:class:`~elspeth.core.landscape.execution.calls.CallAuditRepository`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from sqlalchemy import bindparam, func, select
from sqlalchemy.engine import Connection

from elspeth.contracts import FrameworkBugError, Operation, OperationType
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape._helpers import now
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapePostCommitError
from elspeth.core.landscape.execution.operation_payloads import prepare_operation_payload
from elspeth.core.landscape.model_loaders import OperationLoader
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import operations_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.durability import durable_transaction

if TYPE_CHECKING:
    from elspeth.contracts.payload_store import PayloadStore

_COMPLETABLE_OPERATION_STATUSES = frozenset({"completed", "failed"})


def _elapsed_milliseconds(*, started_at: datetime, completed_at: datetime) -> float:
    """Return a non-negative elapsed duration across SQLite/PG timestamp shapes."""
    normalized_start = started_at if started_at.tzinfo is not None else started_at.replace(tzinfo=UTC)
    normalized_end = completed_at if completed_at.tzinfo is not None else completed_at.replace(tzinfo=UTC)
    return max(0.0, (normalized_end - normalized_start).total_seconds() * 1000.0)


class OperationRepository:
    """Source/sink operation lifecycle for the audit trail."""

    def __init__(
        self,
        db: LandscapeDB,
        ops: DatabaseOps,
        *,
        operation_loader: OperationLoader,
        payload_store: PayloadStore | None = None,
    ) -> None:
        self._db = db
        self._ops = ops
        self._operation_loader = operation_loader
        self._payload_store = payload_store

    def begin_operation(
        self,
        node_id: str,
        operation_type: OperationType,
        *,
        coordination_token: CoordinationToken,
        input_data: Mapping[str, object] | None = None,
        sink_effect_id: str | None = None,
    ) -> Operation:
        """Begin an operation for source/sink I/O.

        Operations are the source/sink equivalent of node_states - they provide
        a parent context for external calls made during load() or write().

        Args:
            coordination_token: Leader seat of the run this operation belongs to
            node_id: Source or sink node performing the operation
            operation_type: Type of operation
            input_data: Optional input context (stored via payload store)
            sink_effect_id: Stable epoch-26 effect identity for sink writes

        Returns:
            Operation with operation_id for call attribution
        """
        # Use pure UUID for operation_id - run_id + node_id can exceed 64 chars
        # (run_id=36 + node_id=45 + prefixes would be 94+ chars)
        operation_id = f"op_{uuid4().hex}"  # "op_" + 32 hex = 35 chars, well under 64

        prepared = prepare_operation_payload(
            self._db,
            self._payload_store,
            coordination_token,
            operation_id=operation_id,
            node_id=node_id,
            operation_type=operation_type,
            content=None if input_data is None else canonical_json(input_data).encode("utf-8"),
        )

        def confirm(conn: Connection) -> bool:
            return prepared.matches_on(conn, operation)

        timestamp = now()
        with durable_transaction(
            self._db,
            transaction=partial(
                fenced_leader_transaction,
                self._db.engine,
                token=coordination_token,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="begin_operation",
            ),
            confirm=confirm,
        ) as conn:
            previous_index = conn.execute(
                select(func.max(operations_table.c.occurrence_index)).where(
                    operations_table.c.run_id == coordination_token.run_id,
                    operations_table.c.node_id == node_id,
                    operations_table.c.operation_type == operation_type,
                    # MAX already ignores NULL. Spell out the partial index predicate.
                    operations_table.c.occurrence_index.is_not(None),
                )
            ).scalar_one()
            occurrence_index = 0 if previous_index is None else previous_index + 1
            operation = Operation(
                operation_id=operation_id,
                run_id=coordination_token.run_id,
                node_id=node_id,
                operation_type=operation_type,
                occurrence_index=occurrence_index,
                started_at=timestamp,
                status="open",
                sink_effect_id=sink_effect_id,
                input_data_ref=prepared.ref,
                input_data_hash=prepared.digest,
            )
            self._ops.execute_insert_on(conn, operations_table.insert().values(**operation.to_dict()))
            prepared.publish_on(conn, operation)
        return operation

    def complete_operation(
        self,
        operation_id: str,
        status: Literal["completed", "failed"],
        *,
        coordination_token: CoordinationToken,
        output_data: Mapping[str, object] | None = None,
        error: str | None = None,
        duration_ms: float | None = None,
    ) -> None:
        """Complete an operation.

        Args:
            operation_id: Operation to complete
            status: Final status ('completed' or 'failed')
            output_data: Optional output context
            error: Error message if failed
            duration_ms: Operation duration

        Raises:
            FrameworkBugError: If operation doesn't exist or is already completed
        """
        # Validate lifecycle invariants before persisting — matches Operation.__post_init__.
        # These are Tier 1 guards: impossible states in the audit trail are framework bugs.
        if status not in _COMPLETABLE_OPERATION_STATUSES:
            raise FrameworkBugError(
                f"complete_operation({operation_id!r}): unsupported status {status!r}; "
                f"expected one of {sorted(_COMPLETABLE_OPERATION_STATUSES)}"
            )
        if duration_ms is None:
            raise FrameworkBugError(f"complete_operation({operation_id!r}): status={status!r} but duration_ms is None")
        if status == "completed" and error is not None:
            raise FrameworkBugError(f"complete_operation({operation_id!r}): status='completed' but error is set")
        if status == "failed" and error is None:
            raise FrameworkBugError(f"complete_operation({operation_id!r}): status='failed' but error is None")
        if status == "failed" and error == "":
            raise FrameworkBugError(f"complete_operation({operation_id!r}): status='failed' but error must not be empty")

        # Refuse invalid completions before any byte I/O. A RUN writer also
        # locks and checks the open row at each acquisition. Only the final
        # compare-and-set below can publish the prepared evidence.
        require_no_active_transaction(self._db.engine)
        opened = self.get_operation(operation_id)
        if opened is None:
            raise FrameworkBugError(f"Completing non-existent operation: {operation_id}")
        if opened.run_id != coordination_token.run_id:
            raise AuditIntegrityError("Cannot complete an operation belonging to a foreign run")
        if opened.status != "open":
            raise FrameworkBugError(
                f"Completing already-completed operation {operation_id}: current status={opened.status}, new status={status}"
            )
        # Canonical JSON normalizes 1.0 to 1. Validate the submitted types
        # before encoding, then classify the exact bytes being published.
        if (
            opened.operation_type == "source_load"
            and output_data is not None
            and (
                ("source_snapshot_version" in output_data and type(output_data["source_snapshot_version"]) is not int)
                or ("source_snapshot_ref" in output_data and type(output_data["source_snapshot_ref"]) is not str)
            )
        ):
            raise AuditIntegrityError("Source snapshot metadata has an invalid version or reference")
        prepared = prepare_operation_payload(
            self._db,
            self._payload_store,
            coordination_token,
            operation_id=operation_id,
            node_id=opened.node_id,
            operation_type=opened.operation_type,
            content=None if output_data is None else canonical_json(output_data).encode("utf-8"),
            opened=opened,
        )
        completed = replace(
            opened,
            completed_at=now(),
            status=status,
            error_message=error,
            duration_ms=duration_ms,
            output_data_hash=prepared.digest,
            output_data_ref=prepared.ref,
        )

        def confirm(conn: Connection) -> bool:
            return prepared.matches_on(conn, completed)

        stmt = (
            operations_table.update()
            .filter_by(**opened.to_dict())
            .values(
                completed_at=completed.completed_at,
                status=status,
                error_message=error,
                duration_ms=duration_ms,
                output_data_hash=prepared.digest,
                output_data_ref=prepared.ref,
            )
        )
        with durable_transaction(
            self._db,
            transaction=partial(
                fenced_leader_transaction,
                self._db.engine,
                token=coordination_token,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="complete_operation",
            ),
            confirm=confirm,
        ) as conn:
            result = conn.execute(stmt)
            if result.rowcount != 1:
                # Distinguish "doesn't exist" from "already completed" for diagnostics
                check = conn.execute(
                    select(operations_table.c.status, operations_table.c.run_id).where(operations_table.c.operation_id == operation_id)
                ).fetchone()
                if check is None:
                    raise FrameworkBugError(f"Completing non-existent operation: {operation_id}")
                if check.run_id != coordination_token.run_id:
                    raise AuditIntegrityError("Cannot complete an operation belonging to a foreign run")
                if check.status == "open":
                    raise AuditIntegrityError("Open operation changed during payload preparation")
                raise FrameworkBugError(
                    f"Completing already-completed operation {operation_id}: current status={check.status}, new status={status}"
                )

            row = prepared.publish_on(conn, completed)

        try:
            self._operation_loader.load(row)
        except AuditIntegrityError as exc:
            raise LandscapePostCommitError(f"Operation {operation_id} became unreadable immediately after completion: {exc}") from exc

    def fail_open_effect_operations_for_run(
        self,
        run_id: str,
        *,
        completed_at: datetime,
        error_message: str,
        conn: Connection,
    ) -> tuple[Operation, ...]:
        """Fail open effect-linked operations inside a caller-owned transaction.

        This is the run-finalization primitive. It deliberately does not open
        or commit a transaction: the terminal run stamp, token abandonment,
        and these operation transitions must share one atomic fence. Only
        ``open`` rows with a durable sink-effect identity are candidates;
        completed, failed, pending, and legacy effect-less operations remain
        immutable.
        """
        if not error_message or len(error_message) > 256:
            raise FrameworkBugError("effect-operation finalization requires a non-empty error_message of at most 256 characters")

        candidates = conn.execute(
            select(operations_table)
            .where(operations_table.c.run_id == run_id)
            .where(operations_table.c.sink_effect_id.is_not(None))
            .where(operations_table.c.status == "open")
            .order_by(operations_table.c.operation_id)
            .with_for_update()
        ).fetchall()
        if not candidates:
            return ()
        # ONE statement executed once over every locked row (ADR-048: a DML
        # construction executes exactly once inside its fence, never per
        # iteration); the per-row duration rides in as a bound parameter.
        rows = [
            {
                "failed_operation_id": candidate.operation_id,
                "failed_duration_ms": _elapsed_milliseconds(started_at=candidate.started_at, completed_at=completed_at),
            }
            for candidate in candidates
        ]
        result = conn.execute(
            operations_table.update()
            .where(operations_table.c.operation_id == bindparam("failed_operation_id"))
            .where(operations_table.c.status == "open")
            .values(
                status="failed",
                completed_at=completed_at,
                duration_ms=bindparam("failed_duration_ms"),
                error_message=error_message,
            ),
            rows,
        )
        if result.rowcount != len(rows):
            raise AuditIntegrityError(
                f"effect-operation finalization lost locked open rows: expected {len(rows)} updates, affected {result.rowcount}"
            )
        updated = conn.execute(
            select(operations_table)
            .where(operations_table.c.operation_id.in_([candidate.operation_id for candidate in candidates]))
            .order_by(operations_table.c.operation_id)
        ).fetchall()
        return tuple(self._operation_loader.load(row) for row in updated)

    def get_operation(self, operation_id: str) -> Operation | None:
        """Get an operation by ID.

        Args:
            operation_id: Operation ID to retrieve

        Returns:
            Operation model or None if not found
        """
        query = select(operations_table).where(operations_table.c.operation_id == operation_id)
        row = self._ops.execute_fetchone(query)
        if row is None:
            return None

        return self._operation_loader.load(row)

    def get_operations_for_run(self, run_id: str) -> list[Operation]:
        """Get all operations for a run.

        Args:
            run_id: Run ID

        Returns:
            List of Operation models, ordered by started_at
        """
        query = select(operations_table).where(operations_table.c.run_id == run_id).order_by(operations_table.c.started_at)
        db_rows = self._ops.execute_fetchall(query)
        return [self._operation_loader.load(row) for row in db_rows]
