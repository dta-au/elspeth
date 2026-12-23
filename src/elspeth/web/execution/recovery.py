"""Automatic durable run handoff and authoritative terminal reconciliation."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, Literal, cast
from uuid import UUID

import structlog
from opentelemetry import metrics
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AbandonRefusedError, AuditIntegrityError, WriteLockHeldError
from elspeth.core.checkpoint.manager import CheckpointCorruptionError, CheckpointManager
from elspeth.core.checkpoint.recovery import (
    NonResumableRunError,
    check_run_engine_version_resumable,
    check_source_lifecycle_resumable,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import _REVIVING_ENTRY_POINTS, fenced_leader_transaction
from elspeth.core.landscape.schema import run_coordination_events_table, run_start_admissions_table
from elspeth.engine.orchestrator.abandon import abandon_leaderless_run
from elspeth.plugins.sinks._local_file_effects import LocalFilePreconditionError
from elspeth.web.async_workers import WORKER_ADMISSION_REFUSED, run_sync_in_worker
from elspeth.web.blobs.protocol import BlobNotFoundError, BlobQuotaExceededError, BlobStateError
from elspeth.web.coordination.contracts import (
    CancellationSource,
    FenceLossReason,
    RecoveryRequiredReason,
    RunSagaState,
    SessionOperationFenceLost,
    SessionOperationKind,
)
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.quota_authority import RUN_TOKEN_USAGE_PAGE, TokenUsageEntry
from elspeth.web.coordination.repository import SessionOperationConflictError
from elspeth.web.execution.accounting import load_run_accounting_from_db
from elspeth.web.execution.envelope import ExecutionEnvelopeRefused
from elspeth.web.execution.schemas import CancelledData, CompletedData, FailedData, RunAccounting
from elspeth.web.execution.service import (
    _run_token_usage_entries,
    _structural_traceback_frames,
    close_execute_lease_before_transfer,
    run_lease_owned_in_thread,
)
from elspeth.web.execution.settlement import ENDED_IN_AUDIT, RecoverySettlement, select_recovery_settlement, waits_for_a_secret
from elspeth.web.sessions.protocol import (
    SESSION_TERMINAL_RUN_STATUS_VALUES,
    DamagedRunRecordError,
    RecoverySettlementSupersededError,
    RunRecord,
    SessionOperationMutationTransaction,
    SessionRunStatus,
)

if TYPE_CHECKING:
    from elspeth.web.blobs.service import BlobServiceImpl
    from elspeth.web.execution.service import ExecutionServiceImpl
    from elspeth.web.sessions.service import SessionServiceImpl

slog = structlog.get_logger()

_DAMAGED_RUN_RECORDS_COUNTER = metrics.get_meter(__name__).create_counter(
    "execution.damaged_run_records_total",
    description="Runs whose own stored record recovery found damaged, once per run and process. Attribute: error_type.",
)


@contextmanager
def _record_of(run_id: str) -> Iterator[None]:
    """Name an integrity failure met here as damage to this one run's record.

    Only for reads of the run's own rows, on a store that is already open and
    was found sound: opening the store, building its readers and reading its
    clock stay outside, because their failures belong to every run. A run's
    values are parsed as well as checked, so damage also arrives as a
    ``ValueError``. The recorder reports a store that did not answer as a
    ``LandscapeRecordError`` raised from the database's own error; that is the
    store, not the run, and it passes through.
    """
    try:
        yield
    except (AuditIntegrityError, CheckpointCorruptionError, ValueError) as failure:
        if isinstance(failure, LandscapeRecordError) and isinstance(failure.__cause__, SQLAlchemyError):
            raise
        raise DamagedRunRecordError(run_id, error_type=type(failure).__name__) from failure


@dataclass(frozen=True)
class RecoveryObservation:
    """Advisory Landscape observation; the engine still owns takeover CAS."""

    status: RunStatus | None
    live_leader: bool
    accounting: RunAccounting | None
    token_usage_entries: tuple[TokenUsageEntry, ...] = ()
    sources_complete: bool | None = None
    admission_prepared: bool = False


def should_settle_mid_read(observation: RecoveryObservation) -> bool:
    """A prepared admission can restart even though its sources are all ready."""
    return (
        observation.status in {RunStatus.RUNNING, RunStatus.INTERRUPTED}
        and observation.sources_complete is False
        and not observation.admission_prepared
    )


# Terminal-status leaderships (``acquire_export_leadership`` /
# ``acquire_reconciliation_leadership``) observe a terminal run without changing
# its status, so they never explain how the run reached that status.
_STATUS_PRESERVING_ENTRY_POINTS = frozenset({"export", "reconciliation"})

# The leaderships under which a run's owner executes it. A run interrupted while
# the newest of them was its latest status change was interrupted by that owner
# (a drain, or the loss of its session operation), not by an abandon. "run" is
# the first leader's registration, not a takeover; the rest are exactly the
# takeovers that revive a run, read from the coordination repository's own set.
_OWNER_ENTRY_POINTS: frozenset[str] = frozenset({"run"}) | _REVIVING_ENTRY_POINTS

# How many of a run's newest leaderships are read to learn who interrupted it.
# That leadership is normally at or near the top: a draining owner interrupts
# under its own leadership, and recovery settles a run it takes over in the same
# pass, under one reconciliation leadership, so its abandon sits second from the
# top. The margin covers a few exports or recovery attempts in between. A run
# whose interruption is not among them takes base's path, and the read never
# grows with how many passes a run has been stuck.
_INTERRUPTION_LOOKUP_LEADERSHIPS = 8


def _interruption_entry_point(db: LandscapeDB, run_id: str) -> str | None:
    """The entry point of the leadership behind the run's latest status change, or None if not found.

    Only the most recent status-changing leadership counts: an older abandon
    followed by a resume (or any later leader) belongs to an earlier
    interruption. Only the newest ``_INTERRUPTION_LOOKUP_LEADERSHIPS`` are read; a
    leadership older than that is not found. Leadership event contexts are our
    own audit data, so a malformed one is an integrity failure, not a default.
    """
    with db.engine.connect() as conn:
        rows = conn.execute(
            select(run_coordination_events_table.c.context_json)
            .where(
                run_coordination_events_table.c.run_id == run_id,
                run_coordination_events_table.c.event_type == "leader_acquire",
            )
            .order_by(run_coordination_events_table.c.seq.desc())
            .limit(_INTERRUPTION_LOOKUP_LEADERSHIPS)
        ).scalars()
        for context_json in rows:
            try:
                context = json.loads(context_json)
            except json.JSONDecodeError as exc:
                raise AuditIntegrityError("Invalid Landscape leadership event context") from exc
            if type(context) is not dict or "entry_point" not in context:
                raise AuditIntegrityError("Invalid Landscape leadership event context")
            entry_point = context["entry_point"]
            if type(entry_point) is not str:
                raise AuditIntegrityError("Invalid Landscape leadership event entry point")
            if entry_point in _STATUS_PRESERVING_ENTRY_POINTS:
                continue
            return entry_point
    return None


def interruption_entry_point(landscape_url: str, run_id: str, *, create_tables: bool, passphrase: str | None = None) -> str | None:
    """``_interruption_entry_point`` on its own Landscape connection."""
    with LandscapeDB.from_url(landscape_url, create_tables=create_tables, passphrase=passphrase) as db, _record_of(run_id):
        return _interruption_entry_point(db, run_id)


def interrupted_by_its_owner(landscape_url: str, run_id: str, *, create_tables: bool, passphrase: str | None = None) -> bool:
    """Whether Landscape positively shows the run's owner interrupted it; not found is False."""
    return interruption_entry_point(landscape_url, run_id, create_tables=create_tables, passphrase=passphrase) in _OWNER_ENTRY_POINTS


def observe_run(landscape_url: str, run_id: str, *, create_tables: bool, passphrase: str | None = None) -> RecoveryObservation:
    with LandscapeDB.from_url(landscape_url, create_tables=create_tables, passphrase=passphrase) as db:
        repositories = RecorderFactory(db)
        with _record_of(run_id):
            run = repositories.run_lifecycle.get_run(run_id)
            if run is None:
                return RecoveryObservation(None, False, None)
            entries = _run_token_usage_entries(db, landscape_run_id=run_id)
            sources_complete = check_source_lifecycle_resumable(db, run_id).check.can_resume
            needs_leadership = run.status in {RunStatus.RUNNING, RunStatus.FAILED, RunStatus.INTERRUPTED}
            with db.engine.connect() as conn:
                admission_state = conn.execute(
                    select(run_start_admissions_table.c.state).where(run_start_admissions_table.c.run_id == run_id)
                ).scalar_one_or_none()
            if needs_leadership:
                # Found here, before any step that would take the seat.
                repositories.run_coordination.require_seat(run_id=run_id)
            accounting = None if run.status == RunStatus.RUNNING else load_run_accounting_from_db(db, landscape_run_id=run_id)
        # Reads the store's clock, so its failure is not the run's.
        live_leader = needs_leadership and repositories.run_coordination.live_leader(run_id=run_id) is not None
        if run.status == RunStatus.RUNNING and not live_leader:
            # A resume and an ending both read these. Damage found here is
            # reported once; met by either of them, it would fail every pass.
            with _record_of(run_id):
                check_run_engine_version_resumable(db, run_id)
                CheckpointManager(db).get_latest_checkpoint(run_id)
        return RecoveryObservation(
            run.status,
            live_leader,
            accounting,
            entries,
            sources_complete,
            admission_prepared=admission_state == "prepared",
        )


def _require_records_agree(run: RunRecord, observation: RecoveryObservation) -> None:
    """Refuse a run whose two ended records contradict each other, before anything is written for it."""
    if observation.status is None or observation.status == RunStatus.RUNNING:
        return
    if run.saga_state is RunSagaState.ADMISSION_REFUSAL_PENDING:
        if observation.status not in {RunStatus.FAILED, RunStatus.INTERRUPTED}:
            raise AuditIntegrityError("Admission refusal conflicts with a successful Landscape result")
    elif (
        run.status in SESSION_TERMINAL_RUN_STATUS_VALUES
        and not _only_closing_steps_left(run)
        and run.status != _session_status_for(observation.status)
    ):
        raise AuditIntegrityError("Recovered Sessions terminal status contradicts Landscape")


def _session_status_for(status: RunStatus) -> SessionRunStatus:
    """The session status an ended Landscape run is projected to."""
    return cast(SessionRunStatus, "cancelled" if status == RunStatus.INTERRUPTED else status.value)


def project_terminal(
    transaction: SessionOperationMutationTransaction,
    *,
    run: RunRecord,
    observation: RecoveryObservation,
    stored_failure_detail: bool = False,
) -> None:
    """Commit status, audited counters and one terminal event together.

    ``stored_failure_detail`` is for the closing repair of recovery's own
    populations only: a Sessions-failed run's repaired event carries its
    stored ``error``. Base's route keeps base's event detail.
    """
    accounting = observation.accounting
    assert accounting is not None
    assert observation.status is not None and observation.status != RunStatus.RUNNING
    status = _session_status_for(observation.status)
    if run.status in SESSION_TERMINAL_RUN_STATUS_VALUES and run.status != status:
        raise AuditIntegrityError("Recovered Sessions terminal status contradicts Landscape")
    if stored_failure_detail and run.status == "failed":
        error = run.error
    else:
        error = "Recovered authoritative failed Landscape run" if status == "failed" else None
    counters = {
        "rows_processed": accounting.source.rows_processed,
        "rows_succeeded": accounting.tokens.succeeded,
        "rows_failed": accounting.tokens.failed,
        "rows_routed_success": accounting.routing.routed_success,
        "rows_routed_failure": accounting.routing.routed_failure,
        "rows_quarantined": accounting.routing.quarantined,
    }
    if run.status == "pending":
        transaction.runs.transition_run_status(
            run_id=run.id,
            status="running",
            error=None,
            landscape_run_id=str(run.id) if run.landscape_run_id is None else None,
            **counters,
        )
    if run.status not in SESSION_TERMINAL_RUN_STATUS_VALUES:
        transaction.runs.transition_run_status(
            run_id=run.id,
            status=status,
            error=error,
            landscape_run_id=str(run.id) if run.status != "pending" and run.landscape_run_id is None else None,
            **counters,
        )
    if status == "failed":
        payload = FailedData(detail=cast(str, error), node_id=None).model_dump(mode="json")
        event_type = "failed"
    elif status == "cancelled":
        payload = CancelledData(
            source_rows_processed=accounting.source.rows_processed,
            tokens_succeeded=accounting.tokens.succeeded,
            tokens_failed=accounting.tokens.failed,
            tokens_quarantined=accounting.routing.quarantined,
            tokens_routed_success=accounting.routing.routed_success,
            tokens_routed_failure=accounting.routing.routed_failure,
        ).model_dump(mode="json")
        event_type = "cancelled"
    else:
        payload = CompletedData(
            status=cast(Literal["completed", "completed_with_failures", "empty"], status),
            accounting=accounting,
            landscape_run_id=str(run.id),
        ).model_dump(mode="json")
        event_type = "completed"
    transaction.runs.append_terminal_run_event_once(
        run_id=run.id,
        timestamp=datetime.now(UTC),
        event_type=cast(Literal["failed", "cancelled", "completed"], event_type),
        data=payload,
    )


# How long a terminal run may keep failing its closing steps before recovery
# gives up. Measured from ``runs.finished_at`` (database time, written with the
# terminal status), so the bound survives restarts and crash loops with no new
# state. 15 min is three passes at the 300 s default interval: enough for a
# transient disk or database fault to clear, while a fault that outlives it is
# persistent and retrying it every pass forever is the unbounded-growth defect.
_CLOSE_RETRY_WINDOW = timedelta(minutes=15)
_CLOSE_FAILURE_MESSAGE = "Some output files of this run could not be finalized; the problem has been logged for an operator."
_CLOSE_ENVIRONMENT_ERRORS = (
    OSError,
    SQLAlchemyError,
    BlobNotFoundError,
    BlobQuotaExceededError,
    BlobStateError,
    LocalFilePreconditionError,
)


def _log_settlement_superseded(run: RunRecord, settlement: RecoverySettlement) -> None:
    # The user cancelled after this pass read the run; the settlement
    # transaction rolled back. The next pass takes the user-cancel path.
    slog.warning(
        "run_recovery_settlement_deferred",
        run_id=str(run.id),
        settlement=settlement.kind.value,
        exc_class=RecoverySettlementSupersededError.__name__,
        operator_action="none; the next recovery pass re-observes this run",
    )


def _settled_by_recovery(run: RunRecord) -> bool:
    """Whether recovery's own settlement wrote this terminal status.

    Only the settlement writer stores ``cancellation_source='reconciler'``.
    """
    return run.status == "cancelled" and run.cancellation_source is CancellationSource.RECONCILER


def _only_closing_steps_left(run: RunRecord) -> bool:
    """Whether an ended run is one of the two populations ``_close_projected_run`` finishes."""
    return run.saga_state is RunSagaState.CANCEL_PENDING or _settled_by_recovery(run)


def _visit_reads_interrupter(run: RunRecord, observation: RecoveryObservation) -> bool:
    """Whether a visit depends on who interrupted this run: to choose its ending, or to close its own settlement."""
    if observation.status != RunStatus.INTERRUPTED:
        return False
    if run.status in SESSION_TERMINAL_RUN_STATUS_VALUES:
        return _settled_by_recovery(run)
    return run.cancel_requested_at is None


def repair_terminal_event(transaction: SessionOperationMutationTransaction, *, run: RunRecord, observation: RecoveryObservation) -> bool:
    """Ensure a run whose terminal status is durable has its one terminal event.

    Idempotent (``append_terminal_run_event_once``). Returns False when no
    honest payload can be built, which the caller counts as a failed attempt.
    """
    if run.status not in SESSION_TERMINAL_RUN_STATUS_VALUES:
        raise AuditIntegrityError("Terminal event repair requires a terminal session run")
    if (
        observation.status is not None
        and observation.status != RunStatus.RUNNING
        and observation.accounting is not None
        and _session_status_for(observation.status) == run.status
    ):
        project_terminal(transaction, run=run, observation=observation, stored_failure_detail=True)
        return True
    if run.status == "cancelled":
        # No agreeing Landscape accounting (for example a run cancelled before
        # it started): the run's own stored counters are the record.
        transaction.runs.append_terminal_run_event_once(
            run_id=run.id,
            timestamp=datetime.now(UTC),
            event_type="cancelled",
            data=CancelledData(
                source_rows_processed=run.rows_processed,
                tokens_succeeded=run.rows_succeeded,
                tokens_failed=run.rows_failed,
                tokens_quarantined=run.rows_quarantined,
                tokens_routed_success=run.rows_routed_success,
                tokens_routed_failure=run.rows_routed_failure,
            ).model_dump(mode="json"),
        )
        return True
    if run.status == "failed":
        if run.error is None:
            # RunRecord enforces an error on every failed run: this is damage, not a retryable attempt.
            raise AuditIntegrityError("Failed session run has no error")
        transaction.runs.append_terminal_run_event_once(
            run_id=run.id,
            timestamp=datetime.now(UTC),
            event_type="failed",
            data=FailedData(detail=run.error, node_id=None).model_dump(mode="json"),
        )
        return True
    # A completed outcome's event carries Landscape accounting; without an
    # agreeing observation there is nothing honest to write.
    return False


def project_settlement(
    transaction: SessionOperationMutationTransaction,
    *,
    run: RunRecord,
    observation: RecoveryObservation,
    settlement: RecoverySettlement,
) -> None:
    """Write the final user outcome and its typed audit reason atomically."""
    if run.cancel_requested_at is not None:
        raise AuditIntegrityError("User cancellation cannot be replaced by recovery settlement")
    # ``run`` is a snapshot from before this transaction; a user cancel may
    # have landed since. Checked first, before any status transition.
    transaction.runs.require_recovery_settlement_open(run_id=run.id)
    if run.status in SESSION_TERMINAL_RUN_STATUS_VALUES and run.status != "cancelled":
        raise AuditIntegrityError("Recovery settlement contradicts a terminal session run")
    accounting = observation.accounting
    counters = {
        "rows_processed": accounting.source.rows_processed if accounting is not None else run.rows_processed,
        "rows_succeeded": accounting.tokens.succeeded if accounting is not None else run.rows_succeeded,
        "rows_failed": accounting.tokens.failed if accounting is not None else run.rows_failed,
        "rows_routed_success": accounting.routing.routed_success if accounting is not None else run.rows_routed_success,
        "rows_routed_failure": accounting.routing.routed_failure if accounting is not None else run.rows_routed_failure,
        "rows_quarantined": accounting.routing.quarantined if accounting is not None else run.rows_quarantined,
    }
    if run.status == "pending":
        transaction.runs.transition_run_status(
            run_id=run.id,
            status="running",
            error=None,
            landscape_run_id=str(run.id) if observation.status is not None and run.landscape_run_id is None else None,
            **counters,
        )
    if run.status not in SESSION_TERMINAL_RUN_STATUS_VALUES:
        transaction.runs.transition_run_status(
            run_id=run.id,
            status="cancelled",
            error=settlement.message,
            landscape_run_id=str(run.id)
            if observation.status is not None and run.status != "pending" and run.landscape_run_id is None
            else None,
            **counters,
        )
    if run.status == "cancelled" and run.cancellation_source is not None and run.cancellation_source.value == "reconciler":
        # The first pass already committed its cause. A later upgrade may
        # select a different entry; never relabel the durable user outcome.
        if run.error is None or run.recovery_required_reason is None:
            raise AuditIntegrityError("Recovered settlement has no stored cause or message")
    else:
        transaction.runs.mark_recovery_settlement(run_id=run.id, reason=settlement.reason, message=settlement.message)
    transaction.runs.append_terminal_run_event_once(
        run_id=run.id,
        timestamp=datetime.now(UTC),
        event_type="cancelled",
        data=CancelledData(
            source_rows_processed=counters["rows_processed"],
            tokens_succeeded=counters["rows_succeeded"],
            tokens_failed=counters["rows_failed"],
            tokens_quarantined=counters["rows_quarantined"],
            tokens_routed_success=counters["rows_routed_success"],
            tokens_routed_failure=counters["rows_routed_failure"],
        ).model_dump(mode="json"),
    )


def is_retryable_recovery_failure(failure: BaseException) -> bool:
    """The one retry classification for recovery passes.

    The periodic sweeper retries exactly these failures of a whole pass: an
    OperationalError, a refused shared-pool admission, or an ExceptionGroup
    made only of refused admissions. Anything else cannot be fixed by retrying
    the next interval. A failure at one run never reaches it.
    """
    if isinstance(failure, (OperationalError, WORKER_ADMISSION_REFUSED)):
        return True
    if isinstance(failure, ExceptionGroup):
        _refusals, other = failure.split(WORKER_ADMISSION_REFUSED)
        return other is None
    return False


class RunRecoveryCoordinator:
    """Claim expired web ownership, then reconcile or transfer to an executor."""

    def __init__(
        self,
        session_service: SessionServiceImpl,
        execution_service: ExecutionServiceImpl,
        blob_service: BlobServiceImpl,
        *,
        landscape_url: str,
        create_tables: bool,
        landscape_passphrase: str | None = None,
    ) -> None:
        self._sessions = session_service
        self._execution = execution_service
        self._blobs = blob_service
        self._landscape_url = landscape_url
        self._create_tables = create_tables
        self._landscape_passphrase = landscape_passphrase
        # Runs whose credential is missing: found by this pass, and logged so far.
        # A run that this pass could not decide keeps its logged state.
        self._secret_away: set[str] = set()
        self._undecided: set[str] = set()
        self._logged_secret_away: set[str] = set()
        # The runs whose last visit failed, with the type of that failure:
        # found by this pass, and logged so far.
        self._failed: dict[str, str] = {}
        self._logged_failed: dict[str, str] = {}
        # The runs whose record the last visit found damaged, with the failure
        # that showed it. Each was reported when it entered.
        self._damaged_runs: Mapping[str, str] = {}
        # The runs that the current pass has found damaged so far.
        self._found_damaged: set[str] = set()

    async def recover(self) -> None:
        """Visit every recoverable run; a failure at one run is that run's alone.

        Whatever a visit raises, an integrity failure included, holds up only
        its own run. The run is left as it is for the next pass, the other runs
        are recovered, and nothing is raised: one run never stops a server or
        its start. The failure is logged as it happens, with the run and the
        failure's type, once for as long as it lasts. Raised is only what
        belongs to the whole pass, such as a session store that cannot list the
        runs. Cancellation (a BaseException) still ends the pass at once.

        Damage to one run's own record (``DamagedRunRecordError``) has its own
        report: only that run waits until its record is repaired,
        and every pass looks at it once more. The run is left as it was found,
        with one exception: the accounting of a run that Landscape still shows
        as running is read only after recovery has taken it over and ended it,
        or has materialized a user's cancel. A pass that could not look keeps
        the run on the list: it leaves only when its record was read and found
        sound, or when nothing is left to recover.
        """
        # Read before the list: a run that a worker leaves open from here on is not forgotten by this pass.
        left_open = self._execution.get_left_open_runs()
        candidates = await self._sessions.list_recoverable_run_records()
        candidate_ids = {
            candidate.run_id if isinstance(candidate, DamagedRunRecordError) else str(candidate.id) for candidate in candidates
        }
        self._secret_away.clear()
        self._failed = {}
        self._undecided = set()
        self._undecided |= await self._waiting_unseen((self._logged_secret_away | self._logged_failed.keys() | left_open) - candidate_ids)
        self._found_damaged = set()
        self._execution.forget_left_open_runs(left_open - candidate_ids - self._undecided)
        for candidate in candidates:
            if isinstance(candidate, DamagedRunRecordError):
                self._set_aside(candidate)
                continue
            if str(candidate.id) in self._execution.get_live_run_ids():
                continue
            try:
                await self._recover_candidate(candidate)
            except Exception as failure:
                self._leave_for_next_pass(str(candidate.id), failure)
            except BaseExceptionGroup as ended:
                # The pass was cancelled while the lease of a failed visit was closing.
                cancelled, failures = ended.split(asyncio.CancelledError)
                if cancelled is None or not isinstance(failures, ExceptionGroup):
                    raise
                self._leave_for_next_pass(str(candidate.id), failures.exceptions[0])
                raise asyncio.CancelledError from ended
        self._log_changed_waits()
        unread = self._damaged_runs.keys() - self._found_damaged - self._failed.keys()
        sound: set[str] = set()
        for run_id in sorted(unread):
            try:
                if not await self._still_damaged(run_id):
                    sound.add(run_id)
            except Exception as failure:
                self._leave_for_next_pass(run_id, failure)
        self._keep_damaged_runs({run_id: error_type for run_id, error_type in self._damaged_runs.items() if run_id not in sound})
        # A run that this pass could not look at keeps its logged failure.
        failed = {run_id: kind for run_id, kind in self._logged_failed.items() if run_id in self._undecided} | self._failed
        for run_id in self._logged_failed.keys() - failed.keys():
            slog.info("run_recovery_candidate_no_longer_fails", run_id=run_id, error_type=self._logged_failed[run_id])
        self._logged_failed = failed

    def _leave_for_next_pass(self, run_id: str, failure: Exception) -> None:
        """Log a run whose visit failed when its failure is new or of another type than the last one."""
        self._undecided.add(run_id)
        self._failed[run_id] = type(failure).__name__
        if self._logged_failed.get(run_id) != self._failed[run_id]:
            self._logged_failed[run_id] = self._failed[run_id]
            slog.error(
                "run_recovery_candidate_failed",
                run_id=run_id,
                error_type=self._failed[run_id],
                traceback_frames=_structural_traceback_frames(failure),
                operator_action="none at first, each recovery pass looks at this run again; a failure that stays needs a repair",
            )

    async def _waiting_unseen(self, waiting: set[str]) -> set[str]:
        """Those of these runs, which are no candidates, that are open or damaged: another operation holds their session."""
        unseen = set()
        for run_id in waiting:
            try:
                run = await self._sessions.read_recoverable_run_record(UUID(run_id))
            except DamagedRunRecordError:
                unseen.add(run_id)
                continue
            except Exception as failure:
                self._leave_for_next_pass(run_id, failure)
                continue
            if run is not None and run.status not in SESSION_TERMINAL_RUN_STATUS_VALUES:
                unseen.add(run_id)
        return unseen

    def _log_changed_waits(self) -> None:
        """Log each run whose wait for a credential began or ended with this pass."""
        waiting = self._secret_away | (self._logged_secret_away & self._undecided)
        for run_id in waiting - self._logged_secret_away:
            slog.warning(
                "run_recovery_deferred",
                run_id=run_id,
                cause="secret_unavailable",
                operator_action="restore the credential, or the local package that its profile needs; each recovery pass looks at this run again",
            )
        for run_id in self._logged_secret_away - waiting:
            slog.info("run_recovery_no_longer_deferred", run_id=run_id, cause="secret_unavailable")
        self._logged_secret_away = waiting

    async def _still_damaged(self, run_id: str) -> bool:
        """Read a listed run that this pass did not find damaged, as a visit would, without a lease and without writing.

        The visit may have been kept out by an operation in the run's session or
        by another server, which may also have taken the repaired run up. The
        start permit is read here for a run whose source read was cut short or
        whose execution input is missing, too. A visit ends such a run without
        reading its permit, so a damaged one keeps it listed only until then.
        """
        try:
            run = await self._sessions.read_recoverable_run_record(UUID(run_id))
            if run is None:
                return False
            observation = await run_sync_in_worker(
                observe_run,
                self._landscape_url,
                run_id,
                create_tables=self._create_tables,
                passphrase=self._landscape_passphrase,
            )
            if observation.live_leader:
                # The records of a run at work are still being written. The leader of an ended run repairs nothing.
                return run.status in SESSION_TERMINAL_RUN_STATUS_VALUES
            with _record_of(run_id):
                _require_records_agree(run, observation)
            if _visit_reads_interrupter(run, observation):
                await run_sync_in_worker(self._interrupter_of, run)
            if observation.status in {None, RunStatus.RUNNING} or run.saga_state is RunSagaState.ADMISSION_REFUSAL_PENDING:
                # An ended run is closed whatever its permit says.
                await self._sessions.verify_recoverable_start_permit(run)
        except DamagedRunRecordError:
            return True
        return False

    def _set_aside(self, damage: DamagedRunRecordError) -> None:
        """Report a damaged run once in this process for each cause, for as long as its record stays damaged."""
        self._found_damaged.add(damage.run_id)
        self._undecided.add(damage.run_id)
        if self._damaged_runs.get(damage.run_id) == damage.error_type:
            return
        slog.error(
            "run_recovery_record_damaged",
            run_id=damage.run_id,
            error_type=damage.error_type,
            operator_action="repair this run's stored record; the next recovery pass then recovers the run",
        )
        _DAMAGED_RUN_RECORDS_COUNTER.add(1, {"error_type": damage.error_type})
        self._keep_damaged_runs({**self._damaged_runs, damage.run_id: damage.error_type})

    def _keep_damaged_runs(self, damaged_runs: Mapping[str, str]) -> None:
        if damaged_runs != self._damaged_runs:
            self._damaged_runs = damaged_runs
            self._execution.set_damaged_runs(damaged_runs)

    async def _rebind(self, run: RunRecord, lease: SessionOperationLease) -> bool:
        try:
            await run_sync_in_worker(
                self._sessions.session_operation_authority.mutate,
                lease.context,
                lambda tx: tx.runs.rebind_run_ownership(run_id=run.id),
            )
        except SessionOperationFenceLost:
            return False
        return True

    async def _rebind_for_recover_run(self, run: RunRecord, lease: SessionOperationLease) -> bool:
        """Claim a run for ``recover_run``, which decides on the run's start permit.

        The permit is read before the first write, so a damaged one leaves the
        run as it was found. Only that read names damage: the transaction
        around it checks the lease, which is not part of the run's record.
        """

        def verify(tx: SessionOperationMutationTransaction) -> None:
            with _record_of(str(run.id)):
                tx.runs.verify_start_permit_for_recovery(run_id=run.id)

        try:
            await run_sync_in_worker(self._sessions.session_operation_authority.mutate, lease.context, verify)
        except SessionOperationFenceLost:
            return False
        return await self._rebind(run, lease)

    async def _reconcile_terminal(
        self,
        run: RunRecord,
        observation: RecoveryObservation,
        lease: SessionOperationLease,
        settlement: RecoverySettlement | None = None,
        *,
        preserve_outputs: bool = False,
    ) -> None:
        """Project the terminal outcome, then finish the run's outputs.

        ``preserve_outputs`` is for a settlement of a run THIS recovery took
        over from a dead leader. Its partial artefacts may still be served by
        the run-outputs route today (it verifies bytes against the audit
        hash, not run status), so recovery leaves the files and blob rows
        exactly as found and only closes its own output step.
        """
        if preserve_outputs and settlement is None:
            raise AuditIntegrityError("Only a recovery settlement may preserve run outputs")
        if not await self._rebind(run, lease):
            return
        await self._reconcile_token_usage(run, observation, lease)
        await run_sync_in_worker(
            self._sessions.session_operation_authority.mutate,
            lease.context,
            lambda tx: (
                project_settlement(tx, run=run, observation=observation, settlement=settlement)
                if settlement is not None
                else project_terminal(tx, run=run, observation=observation)
            ),
        )
        if preserve_outputs:
            await run_sync_in_worker(
                self._sessions.session_operation_authority.mutate,
                lease.context,
                lambda tx: tx.runs.mark_recovery_outputs_finalized(run_id=run.id, finalize_failure=None),
            )
            return
        try:
            result = await self._blobs.finalize_run_output_blobs(
                run.id,
                success=settlement is None and observation.status not in {RunStatus.FAILED, RunStatus.INTERRUPTED},
                session_operation_context=lease.context,
            )
        except _CLOSE_ENVIRONMENT_ERRORS as exc:
            if settlement is None:
                raise
            await self._close_failed_attempt(
                await self._sessions.get_run(run.id), lease, cause="output_finalization_failed", blob_errors=[type(exc).__name__]
            )
            return
        if not result.errors:
            await run_sync_in_worker(
                self._sessions.session_operation_authority.mutate,
                lease.context,
                lambda tx: tx.runs.mark_recovery_outputs_finalized(run_id=run.id, finalize_failure=None),
            )
        elif settlement is not None:
            # The settled status landed in the transaction above; the snapshot
            # predates it, so re-read for finished_at. Bounded like any other
            # failed closing step: a settlement is never retried forever.
            await self._close_failed_attempt(
                await self._sessions.get_run(run.id),
                lease,
                cause="output_finalization_failed",
                blob_errors=[error.exc_type for error in result.errors],
            )

    async def _close_projected_run(self, run: RunRecord, observation: RecoveryObservation, lease: SessionOperationLease) -> None:
        """Finish the closing steps of a run whose terminal status is already durable.

        Only for the two terminal populations base never had: a user-cancelled
        run (saga ``cancel_pending``) and recovery's own settlement
        (``_settled_by_recovery``) whose closing steps did not finish. Every
        other terminal row keeps base's route.

        Repairs a missing terminal event, retries output finalization, and
        marks the saga terminal only when both succeeded (the owner's order).
        Retries are bounded by age, not count: once the run has been terminal
        longer than ``_CLOSE_RETRY_WINDOW`` (from ``runs.finished_at``), a
        failed attempt closes the saga with the failure recorded and an
        operator error logged, so the run fails closed and visibly. A refused
        rebind is not an attempt: a live owner may still be closing.
        """
        # Read before the first write, so that a damaged leadership record leaves the run as it was found.
        outputs_were_preserved = (
            _settled_by_recovery(run)
            and observation.status == RunStatus.INTERRUPTED
            and await run_sync_in_worker(self._interrupter_of, run) == "abandon"
        )
        if not await self._rebind(run, lease):
            return
        event_written = await run_sync_in_worker(
            self._sessions.session_operation_authority.mutate,
            lease.context,
            lambda tx: repair_terminal_event(tx, run=run, observation=observation),
        )
        if outputs_were_preserved:
            # The settlement preserved the outputs of a run recovery took over
            # (``preserve_outputs``); its re-entry after a crash does the same
            # and only closes the output step. A cancelled run's event is
            # always repairable from its stored counters.
            await run_sync_in_worker(
                self._sessions.session_operation_authority.mutate,
                lease.context,
                lambda tx: tx.runs.mark_recovery_outputs_finalized(run_id=run.id, finalize_failure=None),
            )
            return
        try:
            result = await self._blobs.finalize_run_output_blobs(
                run.id,
                success=run.status not in {"failed", "cancelled"},
                session_operation_context=lease.context,
            )
        except _CLOSE_ENVIRONMENT_ERRORS as exc:
            await self._close_failed_attempt(
                run,
                lease,
                cause="terminal_event_unrepairable" if not event_written else "output_finalization_failed",
                blob_errors=[type(exc).__name__],
            )
            return
        if event_written and not result.errors:
            await run_sync_in_worker(
                self._sessions.session_operation_authority.mutate,
                lease.context,
                lambda tx: tx.runs.mark_recovery_outputs_finalized(run_id=run.id, finalize_failure=None),
            )
            return
        await self._close_failed_attempt(
            run,
            lease,
            cause="terminal_event_unrepairable" if not event_written else "output_finalization_failed",
            blob_errors=[error.exc_type for error in result.errors],
        )

    def _interrupter_of(self, run: RunRecord) -> str | None:
        """Who interrupted this run (read only for interrupted runs recovery settled)."""
        return interruption_entry_point(
            self._landscape_url,
            str(run.id),
            create_tables=self._create_tables,
            passphrase=self._landscape_passphrase,
        )

    async def _close_failed_attempt(self, run: RunRecord, lease: SessionOperationLease, *, cause: str, blob_errors: list[str]) -> None:
        """Retry a failed closing step on later passes, until the run is too old to keep retrying.

        ``run`` must be read after its terminal status landed. Past the
        window an operator error is logged and the run leaves discovery:
        an output failure closes the saga with the failure shown to the
        user; an unrepairable event (only ever a successful run's, whose
        Sessions outcome disagrees with Landscape) is own-data corruption,
        so the run fails closed as ``recovery_required`` with its outcome
        text untouched.
        """
        finished_at = run.finished_at
        if finished_at is None:
            raise AuditIntegrityError("Terminal session run has no finished_at")
        # Application clock against database-written finished_at: skew is
        # seconds against a 15 min window.
        terminal_for = datetime.now(UTC) - finished_at
        if terminal_for < _CLOSE_RETRY_WINDOW:
            slog.warning(
                "run_recovery_close_retry",
                run_id=str(run.id),
                cause=cause,
                blob_errors=blob_errors,
                terminal_for_seconds=int(terminal_for.total_seconds()),
                retry_window_seconds=int(_CLOSE_RETRY_WINDOW.total_seconds()),
            )
            return
        if cause == "output_finalization_failed":
            await run_sync_in_worker(
                self._sessions.session_operation_authority.mutate,
                lease.context,
                lambda tx: tx.runs.mark_recovery_outputs_finalized(run_id=run.id, finalize_failure=_CLOSE_FAILURE_MESSAGE),
            )
        else:
            await run_sync_in_worker(
                self._sessions.session_operation_authority.mutate,
                lease.context,
                lambda tx: tx.runs.mark_unclosable_success_recovery_required(run_id=run.id),
            )
        slog.error(
            "run_recovery_close_abandoned",
            run_id=str(run.id),
            cause=cause,
            blob_errors=blob_errors,
            terminal_for_seconds=int(terminal_for.total_seconds()),
            operator_action="inspect this run's output blobs and storage; recovery no longer retries it",
        )

    async def _reconcile_token_usage(self, run: RunRecord, observation: RecoveryObservation, lease: SessionOperationLease) -> None:
        """Replay exact durable call identities before releasing recovery custody.

        A missing physical outcome remains pending; absence is never evidence
        of zero spend. Governed outcomes use their admitted attempt identity,
        so the ledger writer can settle them without process-local state.
        """
        if observation.token_usage_entries:
            await run_sync_in_worker(lease.guard_external_effect)
            unsettled = await self._sessions.unsettled_run_token_usage(
                session_operation_context=lease.context,
                run_id=run.id,
                entries=observation.token_usage_entries,
            )
            for page in batched(unsettled, RUN_TOKEN_USAGE_PAGE, strict=False):
                await run_sync_in_worker(lease.guard_external_effect)
                await self._sessions.record_token_usage(
                    session_operation_context=lease.context,
                    source="run",
                    run_id=run.id,
                    entries=page,
                )

    async def _reconcile_or_transfer(
        self,
        run: RunRecord,
        observation: RecoveryObservation,
        lease: SessionOperationLease,
        *,
        settle_drift: bool = False,
    ) -> bool:
        """Base's route: reconcile a terminal Landscape run, else hand the run to ``recover_run``.

        With ``settle_drift``, an envelope refusal at ``recover_run``'s own
        restore sites (after every check it makes before a restore) settles
        the run when the refusal selects a settlement. Returns whether the
        lease was transferred to an executor.
        """
        if observation.status is not None and observation.status != RunStatus.RUNNING:
            if observation.status in {RunStatus.FAILED, RunStatus.INTERRUPTED}:
                # A session that has recorded an ending keeps it.
                taken_over = (
                    observation.status == RunStatus.INTERRUPTED
                    and run.status not in SESSION_TERMINAL_RUN_STATUS_VALUES
                    and await run_sync_in_worker(self._interrupter_of, run) == "abandon"
                )
                if await run_lease_owned_in_thread(
                    lease,
                    partial(
                        self._reconcile_resumable_terminal,
                        run,
                        observation.status,
                        lease,
                        asyncio.get_running_loop(),
                        ENDED_IN_AUDIT if taken_over else None,
                        taken_over,
                    ),
                    name="run-terminal-reconciliation",
                ):
                    _log_settlement_superseded(run, ENDED_IN_AUDIT)
            else:
                await self._reconcile_terminal(run, observation, lease)
            return False
        # A run without its execution input ends below as recovery-required and never reaches ``recover_run``.
        input_missing = observation.status is None and await self._sessions.get_run_execution_input(run.id) is None
        if not await (self._rebind(run, lease) if input_missing else self._rebind_for_recover_run(run, lease)):
            return False
        await self._reconcile_token_usage(run, observation, lease)
        if input_missing:
            await run_sync_in_worker(
                self._sessions.session_operation_authority.mutate,
                lease.context,
                lambda tx: tx.runs.mark_recovery_required(run_id=run.id, reason=RecoveryRequiredReason.MISSING_BASELINE),
            )
            return False
        if not settle_drift:
            return await self._execution.recover_run(run, lease, resume_existing=observation.status is not None)

        async def settle(refused: ExecutionEnvelopeRefused) -> bool:
            # True means the settlement took this refusal, not that the run is
            # now settled. ``_settle_recovery`` also returns after writing
            # nothing when it defers: the rebind is refused (the fence was
            # lost), the abandon is refused (a competing leader took the seat,
            # or the run ended after observation), or the re-observed run is
            # not one it settles (for example FAILED by its owner). A user
            # cancel that supersedes it ends the run instead. In each case the
            # next pass observes a changed run, so recording recovery-required
            # here would claim a mismatch for a run whose state is now another
            # actor's. The pre-fix drift step deferred the same way.
            # A run interrupted while reading its input was settled before this
            # route; one whose sources are not complete here has not begun any.
            settlement = select_recovery_settlement(sources_complete=None, cause=refused.reason, user_intent=False)
            if settlement is None:
                if waits_for_a_secret(refused.reason):
                    self._secret_away.add(str(run.id))
                    return True
                return False
            await self._settle_recovery(run, observation, lease, settlement)
            return True

        return await self._execution.recover_run(
            run,
            lease,
            resume_existing=observation.status is not None,
            settle_envelope_refusal=settle,
        )

    async def _settle_recovery(
        self,
        run: RunRecord,
        observation: RecoveryObservation,
        lease: SessionOperationLease,
        settlement: RecoverySettlement,
    ) -> None:
        abandoned_here = False
        if observation.status == RunStatus.RUNNING and settlement.abandon_running:

            def abandon() -> None:
                with LandscapeDB.from_url(
                    self._landscape_url,
                    create_tables=self._create_tables,
                    passphrase=self._landscape_passphrase,
                ) as db:
                    abandon_leaderless_run(db, str(run.id), payload_binding=self._execution.recovery_payload_binding(db, str(run.id)))

            # Base rebinds before its first write for a RUNNING row and writes
            # nothing when the rebind is refused; the takeover is such a write.
            if not await self._rebind(run, lease):
                return
            await run_sync_in_worker(lease.guard_external_effect)
            try:
                await run_sync_in_worker(abandon)
            except (AbandonRefusedError, NonResumableRunError, WriteLockHeldError) as exc:
                # A competing leader (e.g. a CLI resume) took the seat, or the
                # run became terminal, after observation. That is a normal
                # outcome, not a recovery failure: write nothing and let the
                # next pass observe the new state.
                slog.warning(
                    "run_recovery_settlement_deferred",
                    run_id=str(run.id),
                    settlement=settlement.kind.value,
                    exc_class=type(exc).__name__,
                    operator_action="none; the next recovery pass re-observes this run",
                )
                return
            abandoned_here = True
            observation = await run_sync_in_worker(
                observe_run,
                self._landscape_url,
                str(run.id),
                create_tables=self._create_tables,
                passphrase=self._landscape_passphrase,
            )
        try:
            # A FAILED run is never settled here: its own failure stands. It
            # takes the deferral below, and the next pass reconciles it to
            # ``failed`` as base does.
            if observation.status == RunStatus.INTERRUPTED:
                if await run_lease_owned_in_thread(
                    lease,
                    partial(
                        self._reconcile_resumable_terminal,
                        run,
                        observation.status,
                        lease,
                        asyncio.get_running_loop(),
                        settlement,
                        # Only this call's own abandon keeps the outputs. A run
                        # found already interrupted (only its owner's own
                        # interruption reaches here) finalizes them as base does.
                        abandoned_here,
                    ),
                    name="run-recovery-settlement",
                ):
                    _log_settlement_superseded(run, settlement)
            elif observation.status is None:
                await self._reconcile_terminal(run, observation, lease, settlement)
            else:
                slog.warning(
                    "run_recovery_settlement_deferred",
                    run_id=str(run.id),
                    settlement=settlement.kind.value,
                    landscape_status=observation.status.value,
                    operator_action="none; the next recovery pass re-observes this run",
                )
                return
        except RecoverySettlementSupersededError:
            # The direct (not lease-owned) settlement above.
            _log_settlement_superseded(run, settlement)

    def _reconcile_resumable_terminal(
        self,
        run: RunRecord,
        expected_status: RunStatus,
        lease: SessionOperationLease,
        loop: asyncio.AbstractEventLoop,
        settlement: RecoverySettlement | None = None,
        preserve_outputs: bool = False,
    ) -> bool:
        """Hold Landscape authority across projection and output finalization.

        With ``settlement``, the same held seat covers the settled projection,
        so the session outcome is durable before the seat is released. Returns
        True only when a user cancel superseded the settlement.

        The worker owns the Landscape transaction; Sessions transactions run
        briefly on the event loop's workers. No Sessions transaction spans a
        Landscape call. The seat row lock prevents CLI takeover even if this
        process pauses beyond its lease window.
        """
        with LandscapeDB.from_url(
            self._landscape_url,
            create_tables=self._create_tables,
            passphrase=self._landscape_passphrase,
        ) as db:
            repositories = RecorderFactory(db)
            try:
                token = repositories.run_coordination.acquire_reconciliation_leadership(
                    run_id=str(run.id),
                    worker_id=mint_worker_id(str(run.id)),
                    window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                    expected_status=expected_status,
                    payload_binding=self._execution.recovery_payload_binding(db, str(run.id)),
                )
            except NonResumableRunError:
                return False
            try:
                with fenced_leader_transaction(
                    db.engine,
                    token=token,
                    window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                    verb="web_terminal_reconciliation",
                ):
                    current = repositories.run_lifecycle.get_run(str(run.id))
                    if current is None or current.status != expected_status:
                        raise AuditIntegrityError("Landscape status changed under terminal reconciliation authority")
                    observation = RecoveryObservation(
                        current.status,
                        False,
                        load_run_accounting_from_db(db, landscape_run_id=str(run.id)),
                        _run_token_usage_entries(db, landscape_run_id=str(run.id)),
                    )
                    lease.guard_external_effect()
                    asyncio.run_coroutine_threadsafe(
                        self._reconcile_terminal(run, observation, lease, settlement, preserve_outputs=preserve_outputs),
                        loop,
                    ).result()
            except RecoverySettlementSupersededError:
                # Both transactions rolled back. Reported as a value, never
                # raised: this runs as a lease-owned task, and the lease
                # records a raised exception as a failed child at close even
                # when the awaiter handles it. A returned exception instance
                # is not a supported result.
                return True
            finally:
                repositories.run_coordination.release_seat(token=token)
        return False

    async def _recover_candidate(self, candidate: RunRecord) -> None:
        registry = self._execution.execution_lease_release_registry
        obligation = registry.admit(
            self._sessions.session_operation_authority,
            session_id=candidate.session_id,
            owner_instance_id=self._sessions.session_operation_owner_instance_id,
            lease_seconds=self._sessions.session_operation_lease_seconds,
        )
        try:
            lease = await SessionOperationLease.acquire(
                self._sessions.session_operation_authority,
                session_id=candidate.session_id,
                operation_kind=SessionOperationKind.EXECUTE,
                owner_instance_id=self._sessions.session_operation_owner_instance_id,
                lease_seconds=self._sessions.session_operation_lease_seconds,
                execution_obligation=obligation,
            )
        except SessionOperationConflictError:
            self._undecided.add(str(candidate.id))
            return
        except SessionOperationFenceLost as exc:
            # Candidate discovery is advisory: archive can win before acquire.
            # Missing/corrupt authority must still surface as an integrity failure.
            if exc.reason is FenceLossReason.OWNER_INACTIVE:
                return
            raise
        transferred = False
        try:
            obligation.assert_business_dispatch(lease.context)
            run = await self._sessions.get_run(candidate.id)
            observation = await run_sync_in_worker(
                observe_run,
                self._landscape_url,
                str(run.id),
                create_tables=self._create_tables,
                passphrase=self._landscape_passphrase,
            )
            await run_sync_in_worker(lease.guard_external_effect)
            if observation.live_leader:
                return
            with _record_of(str(run.id)):
                _require_records_agree(run, observation)
            if run.saga_state is RunSagaState.ADMISSION_REFUSAL_PENDING:
                # Base's branch. Its only writer also writes status ``failed``,
                # so it precedes the Sessions-terminal routing below.
                if not await self._rebind_for_recover_run(run, lease):
                    return
                await self._reconcile_token_usage(run, observation, lease)
                transferred = await self._execution.recover_run(run, lease, resume_existing=observation.status is not None)
                return
            if run.status in SESSION_TERMINAL_RUN_STATUS_VALUES:
                # Sessions has already committed the outcome: recovery never
                # abandons or settles it. The two populations base never had
                # take the bounded close; every other terminal row takes base's
                # route, with no mid-read or drift step.
                if _only_closing_steps_left(run):
                    await self._close_projected_run(run, observation, lease)
                    return
                transferred = await self._reconcile_or_transfer(run, observation, lease)
                return
            if observation.status is None and await self._sessions.get_run_execution_input(run.id) is None:
                # Durable admission writes the run and its execution input in one
                # transaction, so this is damage. Checked before every branch that
                # would restore an envelope (user cancel, build drift), which
                # would otherwise raise out of the recovery pass.
                if not await self._rebind(run, lease):
                    return
                await self._reconcile_token_usage(run, observation, lease)
                await run_sync_in_worker(
                    self._sessions.session_operation_authority.mutate,
                    lease.context,
                    lambda tx: tx.runs.mark_recovery_required(run_id=run.id, reason=RecoveryRequiredReason.MISSING_BASELINE),
                )
                return
            if run.cancel_requested_at is not None and observation.status in {
                None,
                RunStatus.RUNNING,
                RunStatus.INTERRUPTED,
                RunStatus.FAILED,
            }:
                # A successful engine result is immutable and wins over a late
                # cancel: those observations take the terminal reconcile below.
                if observation.status in {RunStatus.INTERRUPTED, RunStatus.FAILED}:
                    await run_lease_owned_in_thread(
                        lease,
                        partial(self._reconcile_resumable_terminal, run, observation.status, lease, asyncio.get_running_loop()),
                        name="run-user-cancel-reconciliation",
                    )
                else:
                    if not await self._rebind_for_recover_run(run, lease):
                        return
                    await self._reconcile_token_usage(run, observation, lease)
                    transferred = await self._execution.recover_run(run, lease, resume_existing=observation.status is not None)
                    if not transferred:
                        cancelled_observation = await run_sync_in_worker(
                            observe_run,
                            self._landscape_url,
                            str(run.id),
                            create_tables=self._create_tables,
                            passphrase=self._landscape_passphrase,
                        )
                        if cancelled_observation.status in {RunStatus.INTERRUPTED, RunStatus.FAILED}:
                            await run_lease_owned_in_thread(
                                lease,
                                partial(
                                    self._reconcile_resumable_terminal,
                                    run,
                                    cancelled_observation.status,
                                    lease,
                                    asyncio.get_running_loop(),
                                ),
                                name="run-user-cancel-reconciliation",
                            )
                return
            if should_settle_mid_read(observation) and (
                # An interrupted run settles here only when Landscape shows its
                # owner interrupted it (a drain, or the loss of its session
                # operation). An abandon, or an
                # interruption not found, takes base's route below.
                observation.status == RunStatus.RUNNING
                or await run_sync_in_worker(
                    interrupted_by_its_owner,
                    self._landscape_url,
                    str(run.id),
                    create_tables=self._create_tables,
                    passphrase=self._landscape_passphrase,
                )
            ):
                settlement = select_recovery_settlement(sources_complete=False, cause=None, user_intent=False)
                if settlement is None:
                    raise AuditIntegrityError("An interrupted read must select a recovery settlement")
                await self._settle_recovery(run, observation, lease, settlement)
                return
            # The drift verdict is the envelope refusal at ``recover_run``'s own
            # restore sites, so a run reaches it only after the checks base
            # makes before that restore, in base's order. Governance off: the
            # lease fence, a durable cancel, the admission assessment, then the
            # archived/owner check. Governance on: the lease fence, a durable
            # cancel and the archived/owner check; base restores before it
            # assesses admission in that mode, so the verdict precedes
            # admission there. A run refused by any of these checks takes
            # base's route unchanged. A run whose audit header is still PREPARED
            # restarts unless its envelope is refused, and then ends the same way.
            transferred = await self._reconcile_or_transfer(run, observation, lease, settle_drift=True)
        except DamagedRunRecordError as damage:
            # Settled here, so that a cancel or a store failure during the close below leaves alone, as for a sound run.
            self._set_aside(damage)
        finally:
            if not transferred and not obligation.completion_required:
                await close_execute_lease_before_transfer(lease, primary=sys.exception())
