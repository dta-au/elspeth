"""Durable, handle-free authority for cross-session run recovery writes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple, cast, final
from uuid import UUID

from sqlalchemy import ColumnElement, Connection, Engine, LargeBinary, Row, select, update
from sqlalchemy import cast as sa_cast
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from elspeth.contracts.advisory_locks import ELSPETH_SESSIONS_LOCK_CLASSID
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.coordination.contracts import CancellationSource, RecoveryRequiredReason, RunSagaState
from elspeth.web.coordination.database_clock import database_now as sessions_database_now
from elspeth.web.coordination.lifecycle import store_gave_no_answer
from elspeth.web.coordination.run_start_permit_authority import RepositoryRunStartPermitAuthority
from elspeth.web.sessions.locking import locked_session_transaction, process_session_lock
from elspeth.web.sessions.models import (
    run_start_permits_table,
    runs_table,
    session_operation_fences_table,
    sessions_table,
    web_instances_table,
)
from elspeth.web.sessions.protocol import (
    LANDSCAPE_RECONCILIATION_ABSENT_SUFFIX,
    LANDSCAPE_RECONCILIATION_COMPLETE_SUFFIX,
    LANDSCAPE_RECONCILIATION_PENDING_SUFFIX,
    SESSION_RUN_STATUS_VALUES,
    SESSION_TERMINAL_RUN_STATUS_VALUES,
    DamagedRunRecordError,
    RunRecord,
    SessionRunStatus,
    UnnamedRunRowError,
)


class _Candidate(NamedTuple):
    """The stored ids of one run row that recovery must look at."""

    id: str
    session_id: str


def _candidate(run_id: object, session_id: object) -> _Candidate | None:
    """The row's ids, or ``None`` when one of them is no id, so that the row names no run."""
    if type(run_id) is not str or type(session_id) is not str:
        return None
    try:
        UUID(run_id), UUID(session_id)
    except ValueError:
        return None
    return _Candidate(run_id, session_id)


def _ensure_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _run_record_from_row(row: Any) -> RunRecord:
    """Construct the immutable run snapshot returned by recovery authority."""
    return RunRecord(
        id=UUID(row.id),
        session_id=UUID(row.session_id),
        state_id=UUID(row.state_id),
        status=cast("SessionRunStatus", row.status),
        started_at=_ensure_utc(row.started_at),
        finished_at=_ensure_utc(row.finished_at) if row.finished_at is not None else None,
        rows_processed=row.rows_processed,
        rows_succeeded=row.rows_succeeded,
        rows_failed=row.rows_failed,
        rows_routed_success=row.rows_routed_success,
        rows_routed_failure=row.rows_routed_failure,
        rows_quarantined=row.rows_quarantined,
        error=row.error,
        landscape_run_id=row.landscape_run_id,
        pipeline_yaml=row.pipeline_yaml,
        cancel_requested_at=_ensure_utc(row.cancel_requested_at) if row.cancel_requested_at is not None else None,
        cancellation_source=CancellationSource(row.cancellation_source) if row.cancellation_source is not None else None,
        saga_state=RunSagaState(row.saga_state),
        recovery_required_reason=RecoveryRequiredReason(row.recovery_required_reason) if row.recovery_required_reason is not None else None,
    )


def _recoverable_run_predicate() -> ColumnElement[bool]:
    """Runs the recovery pass must still visit.

    Active runs, runs whose saga is still mid-flight, and a user-cancelled run
    whose terminal status landed but whose closing steps did not. The owner
    marks the saga terminal only after both the terminal event and output
    finalization succeed, so a terminal status with ``cancel_pending`` means a
    crash, a missing event or a failed finalize (which may already have marked
    the blob ``error``), and nothing else would ever close it. A run whose
    closing steps finished has saga ``terminal`` and is never revisited. A run
    whose stored status is none of the known ones is visited too, unless its
    saga is ``recovery_required``, so that its damaged record is reported.
    """
    return (runs_table.c.saga_state != "recovery_required") & (
        runs_table.c.status.in_(("pending", "running"))
        | runs_table.c.status.not_in(sorted(SESSION_RUN_STATUS_VALUES))
        | runs_table.c.saga_state.in_(("running", "admission_refusal_pending"))
        | (
            (runs_table.c.saga_state == "cancel_pending")
            & runs_table.c.status.in_(sorted(SESSION_TERMINAL_RUN_STATUS_VALUES))
            & runs_table.c.session_id.in_(select(sessions_table.c.id).where(sessions_table.c.archived_at.is_(None)))
        )
    )


@final
class RepositoryGlobalRunRecoveryAuthority:
    """Cross-session recovery writer with durable per-session fencing.

    Candidate discovery is intentionally optimistic. Every cancellation is
    re-evaluated under the same per-session lock used by ordinary run writes,
    against database time, the current session fence, and PostgreSQL instance
    membership. Reconciliation markers use one globally ordered
    multi-session transaction so the public batch remains atomic.
    """

    __slots__ = ("_engine",)

    def __init__(self, engine: Engine) -> None:
        if engine.dialect.name not in {"postgresql", "sqlite"}:
            raise NotImplementedError(f"global run recovery authority not implemented for {engine.dialect.name}")
        self._engine = engine

    @staticmethod
    def _validate_cancel_request(
        *,
        max_age_seconds: int | None,
        exclude_run_ids: frozenset[str],
        reason: str | None,
    ) -> None:
        if max_age_seconds is not None and (type(max_age_seconds) is not int or max_age_seconds < 0):
            raise ValueError("max_age_seconds must be a non-negative exact integer or None")
        if type(exclude_run_ids) is not frozenset or any(type(run_id) is not str for run_id in exclude_run_ids):
            raise TypeError("exclude_run_ids must be a frozenset of exact strings")
        if type(reason) not in {str, type(None)}:
            raise TypeError("reason must be an exact string or None")

    @staticmethod
    def _open_session_fence(conn: Connection, session_id: str) -> Row[Any] | None:
        """Lock and read the session's own rows; ``None`` when the session is gone or archived."""
        session = conn.execute(
            select(sessions_table.c.archived_at).where(sessions_table.c.id == session_id).with_for_update()
        ).one_or_none()
        if session is None or session.archived_at is not None:
            return None
        fence = conn.execute(
            select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == session_id).with_for_update()
        ).one_or_none()
        if fence is None:
            raise AuditIntegrityError("Active run has no durable session-operation fence")
        return fence

    def _fence_allows_recovery(self, conn: Connection, fence: Row[Any], *, database_now: datetime) -> bool:
        if fence.released_at is not None:
            return True
        if type(fence.lease_expires_at) is not datetime:
            raise AuditIntegrityError("Session-operation fence has an invalid lease expiry")
        if _ensure_utc(fence.lease_expires_at) > database_now:
            return False
        if self._engine.dialect.name == "sqlite":
            return True

        owner = conn.execute(
            select(web_instances_table.c.lease_expires_at)
            .where(web_instances_table.c.instance_id == fence.owner_instance_id)
            .with_for_update()
        ).one_or_none()
        if owner is None:
            return False
        if type(owner.lease_expires_at) is not datetime:
            raise AuditIntegrityError("Web-instance membership has an invalid lease expiry")
        return _ensure_utc(owner.lease_expires_at) <= database_now

    def _session_allows_recovery(self, conn: Connection, *, session_id: str, database_now: datetime) -> bool:
        fence = self._open_session_fence(conn, session_id)
        return fence is not None and self._fence_allows_recovery(conn, fence, database_now=database_now)

    @contextmanager
    def _record_of(self, run_id: str) -> Iterator[None]:
        """Name a failure to read this one run's rows as damage to its record; a store that gives no answer stays its own error.

        The database's error counts as well as the parser's: SQLite reports a
        stored text that is not valid UTF-8 as an ``OperationalError``. A
        number stored where a time belongs is a ``TypeError``.
        """
        try:
            yield
        except (AuditIntegrityError, ValueError, TypeError, SQLAlchemyError) as failure:
            if store_gave_no_answer(failure, self._engine):
                raise
            raise DamagedRunRecordError(run_id, error_type=type(failure).__name__) from failure

    def _candidates(self) -> list[_Candidate | None]:
        """The ids of every row that recovery must look at; ``None`` for a row with a malformed id.

        SQLite can hold an id that is no UTF-8, and its driver then refuses the
        whole list. Only then are the ids read as bytes, each row by itself.
        """
        ids = (runs_table.c.id, runs_table.c.session_id)
        with self._engine.connect() as conn:
            try:
                return [_candidate(*row) for row in conn.execute(select(*ids).where(_recoverable_run_predicate()))]
            except OperationalError:
                if self._engine.dialect.name != "sqlite":
                    raise
            as_bytes = select(*(sa_cast(column, LargeBinary) for column in ids)).where(_recoverable_run_predicate())
            return [_candidate(*(stored.decode(errors="replace") for stored in row)) for row in conn.execute(as_bytes)]

    def list_recoverable_run_records(self) -> tuple[RunRecord | DamagedRunRecordError | UnnamedRunRowError, ...]:
        """Discover candidates without cancelling or claiming them.

        A caller must acquire fresh EXECUTE authority before projecting anything.
        Every candidate is rechecked under the ordinary session lock. A run whose
        own row, whose session's fence, or whose owner's membership row cannot be
        read takes its place in the result as the error that names it, so that
        one damaged row does not hide every other candidate. Only a store that
        gives no answer ends the discovery.
        A row whose run or session id is itself malformed belongs to no run. It
        takes its place as the error that says so, for the caller to count.
        """
        result: list[RunRecord | DamagedRunRecordError | UnnamedRunRowError] = []
        for candidate in self._candidates():
            if candidate is None:
                result.append(UnnamedRunRowError())
                continue
            with locked_session_transaction(self._engine, candidate.session_id) as conn:
                database_now = sessions_database_now(conn)
                try:
                    with self._record_of(candidate.id):
                        if not self._session_allows_recovery(conn, session_id=candidate.session_id, database_now=database_now):
                            continue
                        row = conn.execute(
                            select(runs_table).where(runs_table.c.id == candidate.id, _recoverable_run_predicate())
                        ).one_or_none()
                        if row is not None:
                            result.append(_run_record_from_row(row))
                except DamagedRunRecordError as damage:
                    # Under the run's id in its one form.
                    result.append(DamagedRunRecordError(str(UUID(candidate.id)), error_type=damage.error_type))
        return tuple(result)

    def read_recoverable_run_record(self, run_id: UUID) -> RunRecord | None:
        """Read one run as discovery would, whoever holds its session now; ``None`` once it is no candidate.

        Takes no lock and no lease and writes nothing. A row that cannot be read
        raises the error that names the run.
        """
        with self._engine.connect() as conn, self._record_of(str(run_id)):
            row = conn.execute(
                select(runs_table)
                .join(sessions_table, sessions_table.c.id == runs_table.c.session_id)
                .where(runs_table.c.id == str(run_id), sessions_table.c.archived_at.is_(None), _recoverable_run_predicate())
            ).one_or_none()
            return None if row is None else _run_record_from_row(row)

    def verify_recoverable_start_permit(self, run: RunRecord) -> None:
        """Read the start permit of a run as its visit would, without a lease; a damaged one raises the error that names the run."""
        with self._engine.connect() as conn, self._record_of(str(run.id)):
            row = conn.execute(select(run_start_permits_table).where(run_start_permits_table.c.run_id == str(run.id))).one_or_none()
            RepositoryRunStartPermitAuthority.verify_row(row, cancel_requested=run.cancel_requested_at is not None)

    def _cancel_candidate(
        self,
        *,
        run_id: str,
        session_id: str,
        max_age_seconds: int | None,
        exclude_run_ids: frozenset[str],
        reason: str | None,
    ) -> RunRecord | None:
        with locked_session_transaction(self._engine, session_id) as conn:
            database_now = sessions_database_now(conn)
            if not self._session_allows_recovery(conn, session_id=session_id, database_now=database_now):
                return None
            row = conn.execute(select(runs_table).where(runs_table.c.id == run_id).with_for_update()).one_or_none()
            if row is None or row.session_id != session_id or row.status not in {"pending", "running"}:
                return None
            if run_id in exclude_run_ids:
                return None
            cutoff: datetime | None = None
            if max_age_seconds is not None and max_age_seconds > 0:
                if type(row.started_at) is not datetime:
                    raise AuditIntegrityError("Active run has an invalid start timestamp")
                cutoff = database_now - timedelta(seconds=max_age_seconds)
                if _ensure_utc(row.started_at) > cutoff:
                    return None

            values: dict[str, Any] = {
                "status": "cancelled",
                "finished_at": database_now,
            }
            if reason is not None:
                values["error"] = reason
            predicates: list[ColumnElement[bool]] = [
                runs_table.c.id == run_id,
                runs_table.c.session_id == session_id,
                runs_table.c.status.in_(("pending", "running")),
            ]
            if cutoff is not None:
                predicates.append(runs_table.c.started_at <= cutoff)
            updated = conn.execute(update(runs_table).where(*predicates).values(**values).returning(runs_table)).one_or_none()
            return _run_record_from_row(updated) if updated is not None else None

    def cancel_orphaned_run_records(
        self,
        *,
        max_age_seconds: int | None,
        exclude_run_ids: frozenset[str],
        reason: str | None,
    ) -> tuple[RunRecord, ...]:
        self._validate_cancel_request(
            max_age_seconds=max_age_seconds,
            exclude_run_ids=exclude_run_ids,
            reason=reason,
        )
        with self._engine.connect() as conn:
            candidates = conn.execute(
                select(runs_table.c.id, runs_table.c.session_id)
                .where(runs_table.c.status.in_(("pending", "running")))
                .order_by(runs_table.c.session_id, runs_table.c.started_at, runs_table.c.id)
            ).all()

        cancelled: list[RunRecord] = []
        for candidate in candidates:
            record = self._cancel_candidate(
                run_id=candidate.id,
                session_id=candidate.session_id,
                max_age_seconds=max_age_seconds,
                exclude_run_ids=exclude_run_ids,
                reason=reason,
            )
            if record is not None:
                cancelled.append(record)
        return tuple(cancelled)

    def mark_landscape_reconciliation_outcomes(
        self,
        *,
        complete_run_ids: frozenset[UUID],
        absent_run_ids: frozenset[UUID],
    ) -> None:
        overlap = complete_run_ids & absent_run_ids
        if overlap:
            raise ValueError("Landscape reconciliation outcome sets overlap")

        outcomes = (
            (complete_run_ids, LANDSCAPE_RECONCILIATION_COMPLETE_SUFFIX),
            (absent_run_ids, LANDSCAPE_RECONCILIATION_ABSENT_SUFFIX),
        )
        requested_ids = frozenset(str(run_id) for run_ids, _suffix in outcomes for run_id in run_ids)
        if not requested_ids:
            return
        with self._engine.connect() as conn:
            discovered = conn.execute(select(runs_table.c.id, runs_table.c.session_id).where(runs_table.c.id.in_(requested_ids))).all()
        session_ids = tuple(sorted({row.session_id for row in discovered}))

        with ExitStack() as process_stack:
            for session_id in session_ids:
                process_stack.enter_context(process_session_lock(self._engine, session_id))
            with self._engine.begin() as conn:
                if self._engine.dialect.name == "postgresql":
                    for session_id in session_ids:
                        conn.exec_driver_sql(
                            "SELECT pg_catalog.pg_advisory_xact_lock(%s, pg_catalog.hashtext(%s))",
                            (ELSPETH_SESSIONS_LOCK_CLASSID, session_id),
                        )
                pending_updates: list[tuple[str, str, str]] = []
                for run_ids, closed_suffix in outcomes:
                    for run_id in sorted(run_ids, key=str):
                        run_id_text = str(run_id)
                        row = conn.execute(
                            select(runs_table.c.status, runs_table.c.error).where(runs_table.c.id == run_id_text).with_for_update()
                        ).one_or_none()
                        if row is None or row.status != "cancelled" or type(row.error) is not str:
                            raise ValueError("Run is not an exact pending Landscape reconciliation candidate")
                        if row.error.endswith(closed_suffix):
                            continue
                        if not row.error.endswith(LANDSCAPE_RECONCILIATION_PENDING_SUFFIX):
                            raise ValueError("Run is not an exact pending Landscape reconciliation candidate")
                        updated_error = row.error[: -len(LANDSCAPE_RECONCILIATION_PENDING_SUFFIX)] + closed_suffix
                        pending_updates.append((run_id_text, row.error, updated_error))
                for run_id_text, prior_error, updated_error in pending_updates:
                    result = conn.execute(
                        update(runs_table)
                        .where(
                            runs_table.c.id == run_id_text,
                            runs_table.c.status == "cancelled",
                            runs_table.c.error == prior_error,
                        )
                        .values(error=updated_error)
                    )
                    if result.rowcount != 1:
                        raise RuntimeError("Landscape reconciliation marker update lost its compare-and-swap")
