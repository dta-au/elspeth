"""Automatic durable run handoff and authoritative terminal reconciliation."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import batched, pairwise
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, cast
from uuid import UUID

import structlog
from opentelemetry import metrics
from sqlalchemy import Connection, Engine, select
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AbandonRefusedError, AuditIntegrityError, WriteLockHeldError
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectDescriptorMode, SinkEffectInputKind, SinkEffectState
from elspeth.core.checkpoint.manager import CheckpointManager
from elspeth.core.checkpoint.recovery import (
    NonResumableRunError,
    check_run_engine_version_resumable,
    check_source_lifecycle_resumable,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import _REVIVING_ENTRY_POINTS, fenced_leader_transaction
from elspeth.core.landscape.schema import (
    run_coordination_events_table,
    run_start_admissions_table,
    scheduler_events_table,
    sink_effects_table,
    token_outcomes_table,
    token_work_items_table,
)
from elspeth.core.landscape.sink_effect_diagnostics import recover_uncertain_writes
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.files import PayloadUnavailableError
from elspeth.core.payload_ledger.provisioning import PayloadProvisioningError, PayloadRootUnreadableError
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
from elspeth.web.coordination.lifecycle import SessionOperationLease, store_gave_no_answer, store_refused
from elspeth.web.coordination.quota_authority import RUN_TOKEN_USAGE_PAGE, TokenUsageEntry
from elspeth.web.coordination.repository import SessionOperationConflictError, SessionOperationRecordDamagedError
from elspeth.web.execution.accounting import load_run_accounting_from_db
from elspeth.web.execution.envelope import ExecutionEnvelopeRefused
from elspeth.web.execution.schemas import CancelledData, CompletedData, FailedData, RunAccounting
from elspeth.web.execution.service import (
    _run_token_usage_entries,
    _structural_traceback_frames,
    close_execute_lease_before_transfer,
    run_lease_owned_in_thread,
)
from elspeth.web.execution.settlement import (
    CONTINUATIONS_USED_UP,
    DEFERRAL_HOLDS,
    ENDED_IN_AUDIT,
    MID_READ,
    UPDATE_REASONS,
    RecoveryDeferralCause,
    RecoveryPassOwner,
    RecoverySettlement,
    RunRecoveryDeferred,
    select_recovery_settlement,
    stored_recovery_settlement,
    waits_for_a_secret,
)
from elspeth.web.landscape_access import audit_store_did_not_answer, record_of_run, store_refuses_writes
from elspeth.web.sessions.protocol import (
    SESSION_TERMINAL_RUN_STATUS_VALUES,
    DamagedRunRecordError,
    RecoverySettlementSupersededError,
    RunRecord,
    SessionOperationMutationTransaction,
    SessionRunStatus,
    UnnamedRunRowError,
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


@dataclass(frozen=True)
class RecoveryObservation:
    """Advisory Landscape observation; the engine still owns takeover CAS."""

    status: RunStatus | None
    live_leader: bool
    accounting: RunAccounting | None
    token_usage_entries: tuple[TokenUsageEntry, ...] = ()
    sources_complete: bool | None = None
    admission_prepared: bool = False
    # The epoch of the run's newest leadership; None when none is recorded.
    leader_epoch: int | None = None
    # False only after 20 leaderships without progress. A gap of at least a day resets the count.
    advances: bool = True
    # Whether the run wrote rows to an output. Asked only of an interrupted run,
    # whose user is told that a new run writes those rows again.
    rows_written: bool = False
    uncertain_outputs: str | None = None


# A run is handed over for continuation while its leader epoch is below this,
# and after that for as long as it advances. The epoch is a count of
# leaderships, not of continuations: the first leader is 1 (2 after a prepared
# restart) and every later leadership of any kind adds one, a continuation
# that is then refused included. An ordinary run sees a handful at most: one
# for each server restart, crash or lost session lease while it is in flight.
# Twenty consecutive leaderships without progress end the run. A gap of at
# least a day resets the count, even if earlier retries spanned several days.
# A store that accepts leadership writes but refuses later writes intermittently can still reach this limit.
RESUME_LEADER_EPOCH_CEILING = 20
_RESUME_LEADERSHIP_GAP = timedelta(days=1)

# The states a work item reaches once and that repeating its in-flight work
# does not reach again: held for a batch or join, waiting for its sink, done.
_ADVANCED_WORK_STATES = (TokenWorkStatus.BLOCKED.value, TokenWorkStatus.PENDING_SINK.value, TokenWorkStatus.TERMINAL.value)

# A continuation whose worker fails before it reaches the engine takes no
# leadership, so the epoch does not move and the ceiling above never sees it.
# This bounds those: hand-overs in a row at one leader epoch, but not one that
# met what waits for its repair (``waits_for_its_repair``) or a store that gave
# no answer. Three, because one retry outlives a short fault, a second covers a
# fault that spans a periodic pass (300 s by default), and a setup that has
# failed three times with nothing changed in the audit record will fail again. Counted in this
# process's memory only: a restart starts the count again, and a restart is
# itself a reason to try once more.
HANDOVERS_AT_ONE_EPOCH_LIMIT = 3

# A server that stops writes at most this many finished rows of a run to the
# output first; with more, it leaves the run as it is. The watchdog ends a
# stopping server after 30 s, and a write cut off there costs the next server
# the rest of that write's lease. On a loaded machine the write of 300 rows took
# 4.9 s and that of 100 rows 8.5 s; the figure is to be measured again on a
# quiet one.
ROWS_WRITTEN_AT_A_STOP = 300


def should_settle_mid_read(observation: RecoveryObservation) -> bool:
    """A prepared admission can restart even though its sources are all ready."""
    return (
        observation.status in {RunStatus.RUNNING, RunStatus.INTERRUPTED}
        and observation.sources_complete is False
        and not observation.admission_prepared
    )


def ends_instead_of_continuing(observation: RecoveryObservation, *, handovers: int) -> RecoverySettlement | None:
    """How a run that is running, or was stopped in order, ends when it cannot go on; None when it can be continued.

    The one answer for the recovery pass and for a server that stops: a run
    is left to the next server only when that server will take it.
    ``handovers`` counts the hand-overs at the run's present epoch that this
    process made in a row. The leadership ceiling bounds those that took the
    engine seat and brought the run no further; the count bounds those that
    did not take it.
    """
    if should_settle_mid_read(observation):
        return MID_READ
    if not observation.advances or handovers >= HANDOVERS_AT_ONE_EPOCH_LIMIT:
        return CONTINUATIONS_USED_UP
    return None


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
    with db.read_only_connection() as conn:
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


def _read_interruption(landscape_url: str, run_id: str, *, create_tables: bool, passphrase: str | None) -> tuple[str | None, bool]:
    """``_interruption_entry_point`` on its own Landscape connection, and whether the run is interrupted now."""
    with LandscapeDB.from_url(landscape_url, create_tables=create_tables, passphrase=passphrase) as db, record_of_run(run_id):
        entry_point = _interruption_entry_point(db, run_id)
        # Read after the leadership: a run that another process has taken over
        # since it was observed is running again, and that leadership is not
        # the one that interrupted it.
        run = RecorderFactory(db).run_lifecycle.get_run(run_id)
    return entry_point, run is not None and run.status == RunStatus.INTERRUPTED


def interruption_entry_point(landscape_url: str, run_id: str, *, create_tables: bool, passphrase: str | None = None) -> str | None:
    """The entry point of the leadership behind the run's latest status change, or None if not found."""
    entry_point, _interrupted = _read_interruption(landscape_url, run_id, create_tables=create_tables, passphrase=passphrase)
    return entry_point


def interrupted_by_its_owner(landscape_url: str, run_id: str, *, create_tables: bool, passphrase: str | None = None) -> bool:
    """Whether Landscape positively shows the run interrupted, and by its owner; not found is False."""
    entry_point, interrupted = _read_interruption(landscape_url, run_id, create_tables=create_tables, passphrase=passphrase)
    return interrupted and entry_point in _OWNER_ENTRY_POINTS


def _rows_reached_an_output(conn: Connection, run_id: str) -> bool:
    """Whether the run wrote rows to an output, or began a write whose end its audit record does not hold."""
    written = select(sink_effects_table.c.effect_id).where(
        sink_effects_table.c.run_id == run_id,
        sink_effects_table.c.state.in_((SinkEffectState.IN_FLIGHT.value, SinkEffectState.FINALIZED.value)),
        sink_effects_table.c.input_kind == SinkEffectInputKind.PIPELINE_MEMBERS.value,
        sink_effects_table.c.descriptor_mode != SinkEffectDescriptorMode.NO_PUBLICATION.value,
    )
    return conn.execute(written.limit(1)).first() is not None


def _advanced_in_the_last_leaderships(conn: Connection, run_id: str, leaderships: int) -> bool:
    """Whether progress or a gap between leaderships rules out a recovery loop.

    A run advances when a token gets its final outcome, or arrives for the
    first time at a node's batch or join, at its sink, or at its end. Each
    happens a limited number of times in a run, and repeated in-flight work
    does not produce it again. A completed node is not an advance: a row that
    stops its worker at the second step completes the first one every time.

    The two times compared come from different processes, so an advance has to
    be strictly later. A run with fewer leaderships on record has all of its
    history within them.
    """
    acquisitions = conn.scalars(
        select(run_coordination_events_table.c.recorded_at)
        .where(run_coordination_events_table.c.run_id == run_id, run_coordination_events_table.c.event_type == "leader_acquire")
        .order_by(run_coordination_events_table.c.seq.desc())
        .limit(leaderships)
    ).all()
    if len(acquisitions) < leaderships or any(newer - older >= _RESUME_LEADERSHIP_GAP for newer, older in pairwise(acquisitions)):
        return True
    taken = acquisitions[-1]
    ended = select(token_outcomes_table.c.outcome_id).where(
        token_outcomes_table.c.run_id == run_id,
        token_outcomes_table.c.completed == 1,
        token_outcomes_table.c.recorded_at > taken,
    )
    if conn.execute(ended.limit(1)).first() is not None:
        return True
    arrival = scheduler_events_table.alias("arrival")
    earlier = scheduler_events_table.alias("earlier")
    arrived_before = (
        select(earlier.c.seq)
        .where(
            earlier.c.run_id == arrival.c.run_id,
            earlier.c.token_id == arrival.c.token_id,
            earlier.c.to_status == arrival.c.to_status,
            earlier.c.node_id.is_not_distinct_from(arrival.c.node_id),
            earlier.c.seq < arrival.c.seq,
        )
        .exists()
    )
    first_arrival = select(arrival.c.seq).where(
        arrival.c.run_id == run_id,
        arrival.c.to_status.in_(_ADVANCED_WORK_STATES),
        arrival.c.recorded_at > taken,
        ~arrived_before,
    )
    return conn.execute(first_arrival.limit(1)).first() is not None


def _observe_continuation(db: LandscapeDB, run_id: str, status: RunStatus) -> RecoveryObservation:
    """What the audit record says about going on with the run; its seat, its calls and its counters are not read."""
    sources_complete = check_source_lifecycle_resumable(db, run_id).check.can_resume
    with db.read_only_connection() as conn:
        admission_state = conn.execute(
            select(run_start_admissions_table.c.state).where(run_start_admissions_table.c.run_id == run_id)
        ).scalar_one_or_none()
        # Every leadership is recorded with its epoch, so the newest record has the run's present one.
        leader_epoch = conn.execute(
            select(run_coordination_events_table.c.leader_epoch)
            .where(
                run_coordination_events_table.c.run_id == run_id,
                run_coordination_events_table.c.event_type == "leader_acquire",
            )
            .order_by(run_coordination_events_table.c.seq.desc())
            .limit(1)
        ).scalar_one_or_none()
        advances = (
            status not in {RunStatus.RUNNING, RunStatus.INTERRUPTED}
            or leader_epoch is None
            or leader_epoch < RESUME_LEADER_EPOCH_CEILING
            or _advanced_in_the_last_leaderships(conn, run_id, RESUME_LEADER_EPOCH_CEILING)
        )
    return RecoveryObservation(
        status,
        False,
        None,
        sources_complete=sources_complete,
        admission_prepared=admission_state == "prepared",
        leader_epoch=leader_epoch,
        advances=advances,
    )


def leaves_it_to_the_next_server(db: LandscapeDB, run_id: str) -> bool:
    """Whether a server that stops leaves a live run as it is, instead of ending it in order.

    It does when recovery can continue the run and many finished rows still
    wait for the output. Ending it in order writes those rows first, and a run
    is continued just as well after that, so with few of them that is better:
    a next server of another build cannot continue the run, and its user then
    has the finished rows. A write that has begun is finished: its lease
    outlives the worker, and the next server would wait for it.

    A store that hangs in these reads ends as a killed server does: the
    watchdog ends the process, nothing has been written, and the next server
    continues the run.
    """
    run = RecorderFactory(db).run_lifecycle.get_run(run_id)
    if run is None or run.status != RunStatus.RUNNING:
        return False
    if ends_instead_of_continuing(_observe_continuation(db, run_id, run.status), handovers=0) is not None:
        return False
    # A write has a lease while it is prepared and while it is published, and at no other time.
    begun = select(sink_effects_table.c.effect_id).where(
        sink_effects_table.c.run_id == run_id, sink_effects_table.c.lease_expires_at.is_not(None)
    )
    # A finished row has the output it goes to; a continued run claims it before it writes, and it is leased then.
    waiting = select(token_work_items_table.c.work_item_id).where(
        token_work_items_table.c.run_id == run_id,
        token_work_items_table.c.status.in_((TokenWorkStatus.PENDING_SINK.value, TokenWorkStatus.LEASED.value)),
        token_work_items_table.c.pending_sink_name.is_not(None),
    )
    with db.read_only_connection() as conn:
        if conn.execute(begun.limit(1)).first() is not None:
            return False
        return conn.execute(waiting.offset(ROWS_WRITTEN_AT_A_STOP).limit(1)).first() is not None


def observe_run(landscape_url: str, run_id: str, *, create_tables: bool, passphrase: str | None = None) -> RecoveryObservation:
    with LandscapeDB.from_url(landscape_url, create_tables=create_tables, passphrase=passphrase) as db:
        repositories = RecorderFactory(db)
        with record_of_run(run_id):
            run = repositories.run_lifecycle.get_run(run_id)
            if run is None:
                return RecoveryObservation(None, False, None)
            entries = _run_token_usage_entries(db, landscape_run_id=run_id)
            continuation = _observe_continuation(db, run_id, run.status)
            needs_leadership = run.status in {RunStatus.RUNNING, RunStatus.FAILED, RunStatus.INTERRUPTED}
            if needs_leadership:
                # Found here, before any step that would take the seat.
                repositories.run_coordination.require_seat(run_id=run_id)
            with db.read_only_connection() as conn:
                rows_written = run.status == RunStatus.INTERRUPTED and _rows_reached_an_output(conn, run_id)
            accounting = None if run.status == RunStatus.RUNNING else load_run_accounting_from_db(db, landscape_run_id=run_id)
        # Reads the store's clock, so its failure is not the run's.
        live_leader = needs_leadership and repositories.run_coordination.live_leader(run_id=run_id) is not None
        if run.status == RunStatus.RUNNING and not live_leader:
            _require_resume_record(db, run_id)
        return replace(
            continuation,
            live_leader=live_leader,
            accounting=accounting,
            token_usage_entries=entries,
            rows_written=rows_written,
        )


def _require_resume_record(db: LandscapeDB, run_id: str) -> None:
    """Read what a resume of the run, and the ending of a running one, read first.

    Damage found here is reported once; met by either of them, it would fail every pass.
    """
    with record_of_run(run_id):
        check_run_engine_version_resumable(db, run_id)
        CheckpointManager(db).get_latest_checkpoint(run_id)


def require_resume_record(landscape_url: str, run_id: str, *, create_tables: bool, passphrase: str | None = None) -> None:
    """``_require_resume_record`` on its own Landscape connection."""
    with LandscapeDB.from_url(landscape_url, create_tables=create_tables, passphrase=passphrase) as db:
        _require_resume_record(db, run_id)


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
        # What was not read is in no count, so the run says it, as an uninterrupted one does.
        cut_short = " ".join(accounting.sources_cut_short)
        recovered = observation.uncertain_outputs or "Recovered authoritative failed Landscape run"
        if status == "failed":
            error = f"{recovered}: {cut_short}" if cut_short else recovered
        else:
            error = cut_short or None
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
    """Whether recovery's own settlement wrote this terminal status."""
    return stored_recovery_settlement(status=run.status, cancellation_source=run.cancellation_source) is not None


def _only_closing_steps_left(run: RunRecord) -> bool:
    """Whether an ended run is one of the two populations ``_close_projected_run`` finishes."""
    return run.saga_state is RunSagaState.CANCEL_PENDING or _settled_by_recovery(run)


def _visit_reads_interrupter(run: RunRecord, observation: RecoveryObservation) -> bool:
    """Whether a visit depends on who interrupted this run: to continue it or choose its ending, or to close its own settlement."""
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
    if run.status == "pending" and settlement.source is not CancellationSource.OPERATOR:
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
    if _settled_by_recovery(run):
        # The first pass already committed its cause. A later upgrade may
        # select a different entry; never relabel the durable user outcome.
        if run.error is None or run.recovery_required_reason is None:
            raise AuditIntegrityError("Recovered settlement has no stored cause or message")
    else:
        transaction.runs.mark_recovery_settlement(
            run_id=run.id, reason=settlement.reason, message=settlement.message, source=settlement.source
        )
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


def file_store_did_not_answer(failure: BaseException) -> bool:
    """Whether ``failure`` is a file store giving no answer, as opposed to an answer that refuses.

    No answer is an operating system error from reading or closing a run's
    files: a stale handle, an I/O error, a time limit, a refused permission, a
    folder that is away. A later read may succeed, and it says nothing about
    the run. "No such file" in a store that is there and wrong bytes are
    answers, and stay the errors they are. The payload ledger wraps the system
    error one hop down; the identity record tells that its root is there, so a
    root or a record that cannot be found or read is no answer, and a record
    that differs is. A refused shared-pool admission is an ``OSError`` too, but
    no file was read. A group is no answer when every member is.
    """
    if isinstance(failure, BaseExceptionGroup):
        return all(file_store_did_not_answer(member) for member in failure.exceptions)
    if isinstance(failure, (PayloadBindingError, PayloadProvisioningError, PayloadRootUnreadableError, PayloadUnavailableError)):
        return isinstance(failure.__cause__, OSError)
    return isinstance(failure, OSError) and not isinstance(failure, (FileNotFoundError, WORKER_ADMISSION_REFUSED))


# The lease of a pass ended while it worked on one run: its time ran out, or
# another process took the session. The other reasons say that the stored fence
# is not there or is not what this process wrote, and stay failures.
_LEASE_LOST = frozenset(
    {FenceLossReason.LEASE_EXPIRED, FenceLossReason.STALE_EPOCH, FenceLossReason.RELEASED, FenceLossReason.OWNER_INACTIVE}
)


def recovery_deferral_cause(failure: BaseException) -> RecoveryDeferralCause | None:
    """What ``failure`` of a visit makes its one run wait for; None when the visit itself failed.

    A group makes the run wait when every member does, and is a lost lease when
    one of them is.
    """
    if isinstance(failure, RunRecoveryDeferred):
        return failure.cause
    if isinstance(failure, PoolTimeoutError):
        return RecoveryDeferralCause.POOL_UNANSWERED
    if isinstance(failure, SessionOperationFenceLost):
        return RecoveryDeferralCause.SESSION_LEASE_LOST if failure.reason in _LEASE_LOST else None
    if isinstance(failure, BaseExceptionGroup):
        causes = [recovery_deferral_cause(member) for member in failure.exceptions]
        if None in causes:
            return None
        return RecoveryDeferralCause.SESSION_LEASE_LOST if RecoveryDeferralCause.SESSION_LEASE_LOST in causes else causes[0]
    return RecoveryDeferralCause.FILE_STORE_UNANSWERED if file_store_did_not_answer(failure) else None


def is_retryable_recovery_failure(failure: BaseException, session_engine: Engine) -> bool:
    """The one retry classification for recovery passes: whether the session store gave no answer.

    The periodic sweeper retries exactly these failures of a whole pass, a
    group only when every member is one. Anything else is an answer, which
    asking again at the next interval cannot change. A failure at one run
    never reaches the sweeper.
    """
    if isinstance(failure, BaseExceptionGroup):
        return all(is_retryable_recovery_failure(member, session_engine) for member in failure.exceptions)
    return store_gave_no_answer(failure, session_engine)


@dataclass(frozen=True)
class RunOnHold:
    """Why recovery left a run as it is; the next pass looks at it again."""

    cause: RecoveryDeferralCause
    # The type of the failure, for a visit that failed; None for every other cause.
    error_type: str | None = None


_DEFERRAL_ACTIONS: Mapping[RecoveryDeferralCause, str] = MappingProxyType(
    {
        RecoveryDeferralCause.AUDIT_STORE_UNANSWERED: "none; the next recovery pass looks at this run again",
        RecoveryDeferralCause.SESSION_STORE_UNANSWERED: "none; the next recovery pass looks at this run again",
        RecoveryDeferralCause.POOL_UNANSWERED: "none; the next recovery pass looks at this run again",
        RecoveryDeferralCause.STORE_WRITE_REFUSED: "check free space and write rights on the audit and session databases. Each pass checks again",
        RecoveryDeferralCause.FILE_STORE_UNANSWERED: (
            "restore the file store if it stays away; each recovery pass looks at this run again"
        ),
        RecoveryDeferralCause.SESSION_LEASE_LOST: "none; the next recovery pass looks at this run again",
        RecoveryDeferralCause.SECRET_UNAVAILABLE: (
            "restore the credential, or the local package that its profile needs; each recovery pass looks at this run again"
        ),
    }
)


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
        audit_engine: Engine | None = None,
        session_engine: Engine | None = None,
    ) -> None:
        self._sessions = session_service
        self._execution = execution_service
        self._blobs = blob_service
        self._landscape_url = landscape_url
        self._create_tables = create_tables
        self._landscape_passphrase = landscape_passphrase
        # An engine of the audit store, held by the process for its lifetime.
        # Each observation opens and closes its own database, so a failed one
        # leaves no engine behind to say which driver's error it was. Without
        # this engine no failure is judged and every one stays an error.
        self._audit_engine = audit_engine
        # The session store's engine, for the same question about a visit that failed there.
        self._session_engine = session_engine
        # The answer of the pass in progress: the runs that it could not decide and that an early look can help.
        self._undecided_now: set[str] = set()
        # The runs that the pass in progress left without a full look, so what is remembered about them stays.
        self._keeps_logged_state: set[str] = set()
        self._left_for_periodic: set[str] = set()
        # Every run that recovery left as it is, and why: found by the pass
        # in progress, and as logged so far.
        self._found_on_hold: dict[str, RunOnHold] = {}
        self._start_owner = RecoveryPassOwner()
        self._on_hold: dict[str, RunOnHold] = {}
        # For each run this process handed over for continuation: the leader
        # epoch observed at the last hand-over and how many hand-overs in a
        # row were made at that epoch. A hand-over that reaches the engine
        # moves the epoch; one whose worker fails before that does not, and
        # only this count sees it. Kept until the run has ended.
        self._handed_over: dict[str, tuple[int | None, int]] = {}
        # Runs handed over for continuation since the last periodic pass
        # began, by that pass or by an early one after it.
        self._handed_over_since_periodic: set[str] = set()
        # The runs whose record the last visit found damaged, with the failure
        # that showed it. Each was reported when it entered.
        self._damaged_runs: Mapping[str, str] = {}
        # The runs that the current pass has found damaged so far.
        self._found_damaged: set[str] = set()
        # How many run rows without a valid id the last pass passed over.
        self._unnamed_rows = 0
        # What the session store refused the last list of runs with; None once it gave one.
        self._list_refused_by: str | None = None
        # Whether a pass of this process had the list of runs: the one at the start has to.
        self._has_listed = False

    async def recover(self, *, early: bool = False) -> frozenset[str]:
        """Visit every recoverable run; a failure at one run is that run's alone.

        Whatever a visit raises, an integrity failure included, holds up only
        its own run. The run is left as it is for the next pass, the other runs
        are recovered, and nothing is raised: one run never stops a server or
        its start. The failure is logged as it happens, with the run and the
        failure's type, once for as long as it lasts. Raised is only what
        belongs to the whole pass, such as a session store that gives no answer
        when it is asked for the runs. A store that refuses the list, as a full
        or a read-only one does, ends the pass with nothing decided: every run
        stays as it is, the refusal is logged once for as long as it lasts, and
        the next pass asks again. Only the first pass, made at the start,
        raises it: a server does not start on such a store. Cancellation (a BaseException) still ends the pass at once.

        An ``early`` pass, made between two periodic ones, hands a running run
        over for continuation only when this process has not done so since the
        last periodic pass began; the pass at start-up is a periodic one. A
        run whose continuations keep failing therefore uses them up over
        several periodic intervals, not at once. Everything else an early pass
        does as any other: it settles a run whose audit record has ended,
        carries out a cancel, and ends a run whose continuations are used up.

        A run that cannot be decided now (``RunRecoveryDeferred``) waits in
        the same way for its store or its credential. It is on the one list of
        runs on hold with its cause, as a run whose visit failed is, and is
        logged when it enters that list and when it leaves it.

        Damage to one run's own record (``DamagedRunRecordError``) has its own
        report: only that run waits until its record is repaired,
        and every pass looks at it once more. The run is left as it was found,
        with one exception: the accounting of a run that Landscape still shows
        as running is read only after recovery has taken it over and ended it,
        or has materialized a user's cancel. A pass that could not look keeps
        the run on the list: it leaves only when its record was read and found
        sound, or when nothing is left to recover.

        Returns the runs this pass could not decide now: deferred, with an
        engine seat that is still live, or with a failure that a later try can
        outlive. A damaged run and any other failed one are not among them:
        looking sooner does not help them.
        """
        if not early:
            self._handed_over_since_periodic.clear()
        # First the leases of this server that ran out and that nothing here holds: they are in the way of the rest.
        await self._execution.release_ended_run_leases(
            self._sessions.session_operation_authority,
            owner_instance_id=self._sessions.session_operation_owner_instance_id,
        )
        # Read before the list: a run that a worker leaves open from here on is not forgotten by this pass.
        self._start_owner = RecoveryPassOwner()
        left_open = self._execution.get_left_open_runs()
        try:
            listed = await self._sessions.list_recoverable_run_records()
        except Exception as refusal:
            if not self._has_listed or self._session_engine is None or not store_refused(refusal, self._session_engine):
                raise
            self._report_refused_list(type(refusal).__name__)
            return frozenset()
        self._has_listed = True
        self._report_refused_list(None)
        candidates = [entry for entry in listed if not isinstance(entry, UnnamedRunRowError)]
        self._report_unnamed_rows(len(listed) - len(candidates))
        self._undecided_now = set()
        self._left_for_periodic = set()
        self._found_on_hold = {}
        self._found_damaged = set()
        candidate_ids = {
            candidate.run_id if isinstance(candidate, DamagedRunRecordError) else str(candidate.id) for candidate in candidates
        }
        await self._remember_only_open_runs(left_open, candidate_ids)
        for candidate in candidates:
            if isinstance(candidate, DamagedRunRecordError):
                self._set_aside(candidate)
                continue
            if str(candidate.id) in self._execution.get_live_run_ids():
                continue
            try:
                await self._recover_candidate(candidate, early=early)
            except Exception as failure:
                self._leave_for_next_pass(str(candidate.id), failure)
            except BaseExceptionGroup as ended:
                # The pass was cancelled while the lease of a failed visit was closing.
                cancelled, failures = ended.split(asyncio.CancelledError)
                if cancelled is None or not isinstance(failures, ExceptionGroup):
                    raise
                self._leave_for_next_pass(str(candidate.id), failures.exceptions[0])
                raise asyncio.CancelledError from ended
        # A run on hold is not looked at twice: its store would be waited for once more in this pass.
        unread = self._damaged_runs.keys() - self._found_damaged - self._found_on_hold.keys()
        sound: set[str] = set()
        for run_id in sorted(unread):
            try:
                if not await self._still_damaged(run_id):
                    sound.add(run_id)
            except Exception as failure:
                # Nothing was read, so the run stays on the list of damaged ones.
                self._leave_for_next_pass(run_id, failure)
        self._keep_damaged_runs({run_id: error_type for run_id, error_type in self._damaged_runs.items() if run_id not in sound})
        for run_id in self._on_hold.keys() - self._found_on_hold.keys() - self._keeps_logged_state:
            self._log_hold_ended(run_id, self._on_hold.pop(run_id))
        holds = {run_id: DEFERRAL_HOLDS[hold.cause] for run_id, hold in self._found_on_hold.items()}
        for run_id in self._undecided_now - holds.keys():
            holds[run_id] = "waiting"
        # Closing work can still need a visit after the run has ended.
        for candidate in candidates:
            if isinstance(candidate, RunRecord) and candidate.status in SESSION_TERMINAL_RUN_STATUS_VALUES:
                holds.pop(str(candidate.id), None)
        self._execution.publish_run_holds(holds, self._left_for_periodic, self._start_owner)
        return frozenset(self._undecided_now)

    def _report_refused_list(self, error_type: str | None) -> None:
        """Say that the store refuses the list of runs, once for each cause, and once that it gives it again."""
        before, self._list_refused_by = self._list_refused_by, error_type
        if error_type == before:
            return
        if error_type is None:
            slog.info("run_recovery_list_answered", error_type=before)
        else:
            slog.error(
                "run_recovery_list_refused",
                error_type=error_type,
                operator_action=(
                    "look at the session database: it refuses to list the runs that wait for recovery, as with a full disk; "
                    "until then no run is recovered, and each recovery pass asks again"
                ),
            )

    def _report_unnamed_rows(self, rows: int) -> None:
        """Say how many run rows carry no valid id, each time the number changes; never what they hold instead."""
        if rows != self._unnamed_rows:
            self._unnamed_rows = rows
            slog.error(
                "run_recovery_rows_without_an_id", rows=rows, operator_action="repair the ids of these run rows; none of them is recovered"
            )

    def _leave_for_next_pass(self, run_id: str, failure: Exception) -> None:
        """Put a run that this pass could not finish on the list of runs on hold; log it when its cause is new."""
        cause = recovery_deferral_cause(failure)
        if cause is None and self._session_engine is not None and store_gave_no_answer(failure, self._session_engine):
            cause = RecoveryDeferralCause.SESSION_STORE_UNANSWERED
        if cause is None and self._audit_engine is not None and store_refuses_writes(failure, self._audit_engine):
            cause = RecoveryDeferralCause.STORE_WRITE_REFUSED
        hold = RunOnHold(RecoveryDeferralCause.VISIT_FAILED, error_type=type(failure).__name__) if cause is None else RunOnHold(cause)
        if cause is not None or self._a_later_try_can_outlive(failure):
            self._undecided_now.add(run_id)
        self._found_on_hold[run_id] = hold
        logged = self._on_hold.get(run_id)
        if logged == hold:
            return
        if logged is not None and logged.cause is not hold.cause:
            self._log_hold_ended(run_id, logged)
        self._on_hold[run_id] = hold
        if hold.cause is RecoveryDeferralCause.VISIT_FAILED:
            slog.error(
                "run_recovery_candidate_failed",
                run_id=run_id,
                error_type=hold.error_type,
                traceback_frames=_structural_traceback_frames(failure),
                operator_action="none at first, each recovery pass looks at this run again; a failure that stays needs a repair",
            )
        else:
            slog.warning("run_recovery_deferred", run_id=run_id, cause=hold.cause.value, operator_action=_DEFERRAL_ACTIONS[hold.cause])

    def _a_later_try_can_outlive(self, failure: Exception) -> bool:
        return self._session_engine is not None and is_retryable_recovery_failure(failure, self._session_engine)

    def _log_hold_ended(self, run_id: str, hold: RunOnHold) -> None:
        if hold.cause is RecoveryDeferralCause.VISIT_FAILED:
            slog.info("run_recovery_candidate_no_longer_fails", run_id=run_id, error_type=hold.error_type)
        else:
            slog.info("run_recovery_no_longer_deferred", run_id=run_id, cause=hold.cause.value)

    async def _remember_only_open_runs(self, left_open: frozenset[str], candidate_ids: set[str]) -> None:
        """Forget what is remembered about runs that no pass looks at again, so that it does not pile up.

        A run missing from the candidates has not always ended: while another
        operation or its own worker holds the session lease it is not a
        candidate either. So the run's own stored record decides, whoever
        holds its session. A record that is damaged or cannot be read now
        decides nothing.
        """
        self._keeps_logged_state = set()
        for run_id in (self._on_hold.keys() | left_open | self._handed_over.keys()) - candidate_ids:
            try:
                run = await self._sessions.read_recoverable_run_record(UUID(run_id))
            except DamagedRunRecordError:
                self._keeps_logged_state.add(run_id)
                continue
            except Exception as failure:
                self._leave_for_next_pass(run_id, failure)
                continue
            if run is not None and run.status not in SESSION_TERMINAL_RUN_STATUS_VALUES:
                self._keeps_logged_state.add(run_id)
        open_runs = candidate_ids | self._keeps_logged_state | self._found_on_hold.keys()
        self._execution.forget_left_open_runs(left_open - open_runs)
        for run_id in self._handed_over.keys() - open_runs:
            del self._handed_over[run_id]

    def _handovers_at(self, run_id: str, leader_epoch: int | None) -> int:
        """How many hand-overs in a row this process made for the run at ``leader_epoch``."""
        if run_id not in self._handed_over:
            return 0
        at_epoch, count = self._handed_over[run_id]
        return count if at_epoch == leader_epoch else 0

    def _count_handover(self, run_id: str, observation: RecoveryObservation) -> None:
        self._handed_over[run_id] = (observation.leader_epoch, self._handovers_at(run_id, observation.leader_epoch) + 1)
        self._handed_over_since_periodic.add(run_id)
        # A transfer alone cannot prove the worker can write again.
        if run_id in self._on_hold and self._on_hold[run_id].cause is RecoveryDeferralCause.STORE_WRITE_REFUSED:
            self._keeps_logged_state.add(run_id)

    def takeover_got_no_answer(self, run_id: str, cause: RecoveryDeferralCause | None = None) -> None:
        """Take one hand-over out of the count: a store or the run's record kept the engine from the run.

        A store gave the worker no answer before it had the engine seat, the
        payload store could not be used, or the run's own record is damaged.
        Each of them can be put right, so none of them uses up the run's
        continuations, however long it lasts. A worker that had the seat
        already moved the run to a new epoch, where the count starts again.
        On the event loop, publish the reason the worker gave. Without a
        specific cause, report that the run is waiting for recovery.
        """
        if run_id in self._handed_over:
            at_epoch, count = self._handed_over[run_id]
            self._handed_over[run_id] = (at_epoch, max(0, count - 1))
        if cause is not None:
            self._leave_for_next_pass(run_id, RunRecoveryDeferred(cause))
        self._execution.set_start_hold(run_id, "waiting" if cause is None else DEFERRAL_HOLDS[cause], self._start_owner)

    async def _observe(self, run_id: str) -> RecoveryObservation:
        """Observe one run on its own connection; an audit store that gives no answer defers that run."""
        try:
            return await run_sync_in_worker(
                observe_run,
                self._landscape_url,
                run_id,
                create_tables=self._create_tables,
                passphrase=self._landscape_passphrase,
            )
        except (DBAPIError, LandscapeRecordError) as failure:
            self._defer_if_unanswered(failure)
            raise

    async def _interrupted_by_its_owner(self, run_id: str) -> bool:
        """``interrupted_by_its_owner`` for one run; an audit store that gives no answer defers that run."""
        try:
            return await run_sync_in_worker(
                interrupted_by_its_owner,
                self._landscape_url,
                run_id,
                create_tables=self._create_tables,
                passphrase=self._landscape_passphrase,
            )
        except (DBAPIError, LandscapeRecordError) as failure:
            self._defer_if_unanswered(failure)
            raise

    async def _require_resume_record(self, run_id: str) -> None:
        """``require_resume_record`` for a run its owner stopped and that goes on; for a running one ``observe_run`` made these reads.

        Not for every interrupted run: one that only closes needs none of them.
        """
        try:
            await run_sync_in_worker(
                require_resume_record,
                self._landscape_url,
                run_id,
                create_tables=self._create_tables,
                passphrase=self._landscape_passphrase,
            )
        except (DBAPIError, LandscapeRecordError) as failure:
            self._defer_if_unanswered(failure)
            raise

    async def _goes_on(self, run: RunRecord, observation: RecoveryObservation) -> bool:
        """Whether an open run without a stored cancel is continued, as long as nothing ends it.

        It is while its audit record says running, and also when Landscape
        shows that its owner stopped it in order: no user asked for that stop.
        The one answer for a visit and for the second look at a damaged run.
        """
        return observation.status == RunStatus.RUNNING or (
            observation.status == RunStatus.INTERRUPTED and await self._interrupted_by_its_owner(str(run.id))
        )

    def _defer_if_unanswered(self, failure: DBAPIError | LandscapeRecordError) -> None:
        """Defer an unanswered request or a write refusal, preserving the cause."""
        if self._audit_engine is not None and store_refuses_writes(failure, self._audit_engine):
            raise RunRecoveryDeferred(RecoveryDeferralCause.STORE_WRITE_REFUSED) from failure
        if self._audit_engine is not None and audit_store_did_not_answer(failure, self._audit_engine):
            raise RunRecoveryDeferred(RecoveryDeferralCause.AUDIT_STORE_UNANSWERED) from failure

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
            observation = await self._observe(run_id)
            if observation.live_leader:
                # The records of a run at work are still being written. The leader of an ended run repairs nothing.
                return run.status in SESSION_TERMINAL_RUN_STATUS_VALUES
            with record_of_run(run_id):
                _require_records_agree(run, observation)
            handed_over = observation.status in {None, RunStatus.RUNNING}
            if _visit_reads_interrupter(run, observation):
                if run.status in SESSION_TERMINAL_RUN_STATUS_VALUES:
                    await self._interrupter_of(run)
                else:
                    handovers = self._handovers_at(run_id, observation.leader_epoch)
                    # A visit that ends the run instead reads neither its resume record nor its permit.
                    handed_over = (
                        await self._goes_on(run, observation) and ends_instead_of_continuing(observation, handovers=handovers) is None
                    )
                    if handed_over:
                        await self._require_resume_record(run_id)
            if handed_over or run.saga_state is RunSagaState.ADMISSION_REFUSAL_PENDING:
                # An ended run is closed whatever its permit says.
                await self._sessions.verify_recoverable_start_permit(run)
        except DamagedRunRecordError:
            return True
        return False

    def _set_aside(self, damage: DamagedRunRecordError) -> None:
        """Report a damaged run once in this process for each cause, for as long as its record stays damaged."""
        self._found_damaged.add(damage.run_id)
        self._keeps_logged_state.add(damage.run_id)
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
            with record_of_run(str(run.id)):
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
            if settlement is None or file_store_did_not_answer(exc):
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
        rebind is not an attempt: a live owner may still be closing. Nor is a
        file store that gives no answer: that run waits for the store.
        """
        # Read before the first write, so that a damaged leadership record leaves the run as it was found.
        outputs_were_preserved = (
            _settled_by_recovery(run) and observation.status == RunStatus.INTERRUPTED and await self._interrupter_of(run) == "abandon"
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
            if file_store_did_not_answer(exc):
                raise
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

    async def _interrupter_of(self, run: RunRecord) -> str | None:
        """Who interrupted this run (read only for interrupted runs recovery settled).

        An audit store that gives no answer defers the run.
        """
        try:
            return await run_sync_in_worker(
                interruption_entry_point,
                self._landscape_url,
                str(run.id),
                create_tables=self._create_tables,
                passphrase=self._landscape_passphrase,
            )
        except (DBAPIError, LandscapeRecordError) as failure:
            self._defer_if_unanswered(failure)
            raise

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
                    stopping=self._execution.execution_lease_release_registry.recovery.instance_draining,
                )

    async def _reconcile_or_transfer(
        self,
        run: RunRecord,
        observation: RecoveryObservation,
        lease: SessionOperationLease,
        *,
        goes_on: bool = False,
        settle_drift: bool = False,
    ) -> bool:
        """Base's route: reconcile a terminal Landscape run, else hand the run to ``recover_run``.

        ``goes_on``: the run is handed over although its audit record says
        interrupted, because its owner stopped it in order.

        With ``settle_drift``, an envelope refusal at ``recover_run``'s own
        restore sites (after every check it makes before a restore) settles
        the run when the refusal selects a settlement. Returns whether the
        lease was transferred to an executor.
        """
        if observation.status is not None and observation.status != RunStatus.RUNNING and not goes_on:
            if observation.status in {RunStatus.FAILED, RunStatus.INTERRUPTED}:
                # A session that has recorded an ending keeps it.
                taken_over = (
                    observation.status == RunStatus.INTERRUPTED
                    and run.status not in SESSION_TERMINAL_RUN_STATUS_VALUES
                    and await self._interrupter_of(run) == "abandon"
                )
                ending = ENDED_IN_AUDIT.told_with(rows_written=observation.rows_written) if taken_over else None
                if await run_lease_owned_in_thread(
                    lease,
                    partial(
                        self._reconcile_resumable_terminal,
                        run,
                        observation.status,
                        lease,
                        asyncio.get_running_loop(),
                        ending,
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
            before_start = (
                refused.reason in UPDATE_REASONS
                and observation.status is None
                # RunRecord requires routed and quarantined counts to be subsets of these outcomes.
                and run.rows_processed == run.rows_succeeded == run.rows_failed == 0
                and not await self._sessions.has_run_events(run.id)
            )
            settlement = select_recovery_settlement(
                sources_complete=None, cause=refused.reason, user_intent=False, before_start=before_start
            )
            if settlement is None:
                if waits_for_a_secret(refused.reason):
                    raise RunRecoveryDeferred(RecoveryDeferralCause.SECRET_UNAVAILABLE) from refused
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
            except (DBAPIError, LandscapeRecordError) as failure:
                # The audit record is written first. Without its answer the
                # run is not settled in Sessions; the next pass reads which
                # way that write went.
                self._defer_if_unanswered(failure)
                raise
            abandoned_here = True
            observation = await self._observe(str(run.id))
        try:
            # A FAILED run is never settled here: its own failure stands. It
            # takes the deferral below, and the next pass reconciles it to
            # ``failed`` as base does.
            if observation.status == RunStatus.INTERRUPTED:
                settlement = settlement.told_with(rows_written=observation.rows_written)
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
                        uncertain_outputs=recover_uncertain_writes(
                            db, repositories.execution.sink_effects.get_open_pipeline_effects(str(run.id))
                        )
                        if current.status is RunStatus.FAILED
                        else None,
                    )
                    lease.guard_external_effect()
                    asyncio.run_coroutine_threadsafe(
                        self._reconcile_terminal(run, observation, lease, settlement, preserve_outputs=preserve_outputs),
                        loop,
                    ).result()
            except RecoverySettlementSupersededError:
                # Both transactions rolled back. A value, not an error: the
                # user's cancel is an ordinary outcome that the caller logs.
                return True
            finally:
                repositories.run_coordination.release_seat(token=token)
        return False

    async def _recover_candidate(self, candidate: RunRecord, *, early: bool = False) -> None:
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
        except SessionOperationRecordDamagedError as damage:
            # A relative of the conflict, but no other work ends it: the run waits for the repair of the record.
            self._set_aside(DamagedRunRecordError(str(candidate.id), error_type=damage.error_type))
            return
        except SessionOperationConflictError:
            self._keeps_logged_state.add(str(candidate.id))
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
            run = await self._sessions.read_recoverable_run_record(candidate.id)
            if run is None:
                return
            observation = await self._observe(str(run.id))
            await run_sync_in_worker(lease.guard_external_effect)
            if observation.live_leader:
                self._undecided_now.add(str(run.id))
                self._keeps_logged_state.add(str(run.id))
                return
            with record_of_run(str(run.id)):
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
                        cancelled_observation = await self._observe(str(run.id))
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
            # A stored cancel has returned above. An abandon, or an
            # interruption not found, takes base's route below.
            goes_on = await self._goes_on(run, observation)
            handovers = self._handovers_at(str(run.id), observation.leader_epoch)
            ending = ends_instead_of_continuing(observation, handovers=handovers) if goes_on else None
            if ending is MID_READ:
                await self._settle_recovery(run, observation, lease, ending)
                return
            # The drift verdict is the envelope refusal at ``recover_run``'s own
            # restore sites, so a run reaches it only after the checks base
            # makes before that restore, in base's order. Governance off: the
            # lease fence, a durable cancel, the admission assessment, then the
            # archived/owner check. Governance on: the lease fence, a durable
            # cancel and the archived/owner check; base restores before it
            # assesses admission in that mode, so the verdict precedes
            # admission there. A run refused by any of these checks takes
            # base's route unchanged.
            if ending is not None:
                # Every earlier hand-over ended without the audit record
                # ending. Stop handing the run over: end it in the audit
                # record first, then in Sessions, and tell its user to run it
                # again. An audit store that gives no answer defers the run
                # instead (``_observe``), so nothing is settled without it.
                slog.warning(
                    "run_recovery_continuations_used_up",
                    run_id=str(run.id),
                    leader_epoch=observation.leader_epoch,
                    leader_epoch_ceiling=RESUME_LEADER_EPOCH_CEILING,
                    handovers_at_this_epoch=handovers,
                    handovers_limit=HANDOVERS_AT_ONE_EPOCH_LIMIT,
                )
                await self._settle_recovery(run, observation, lease, ending)
                return
            if goes_on and observation.status == RunStatus.INTERRUPTED:
                await self._require_resume_record(str(run.id))
            # Without an audit record only a start that this server tried has to
            # wait. A run that an earlier server left queued starts now.
            tried_here = str(run.id) in self._on_hold or str(run.id) in self._execution.get_left_open_runs()
            if early and ((observation.status is None and tried_here) or (goes_on and str(run.id) in self._handed_over_since_periodic)):
                self._keeps_logged_state.add(str(run.id))
                self._left_for_periodic.add(str(run.id))
                slog.info("run_recovery_left_to_the_periodic_pass", run_id=str(run.id), leader_epoch=observation.leader_epoch)
                return
            # A run whose audit header is still PREPARED restarts unless its
            # envelope is refused, and then ends the same way.
            transferred = await self._reconcile_or_transfer(run, observation, lease, goes_on=goes_on, settle_drift=True)
            if transferred:
                self._execution.set_start_hold(str(run.id), None, self._start_owner)
            if transferred and not goes_on:
                self._keeps_logged_state.add(str(run.id))
            if transferred and goes_on:
                self._count_handover(str(run.id), observation)
        except DamagedRunRecordError as damage:
            # Settled here, so that a cancel or a store failure during the close below leaves alone, as for a sound run.
            self._set_aside(damage)
        finally:
            if not transferred and not obligation.completion_required:
                await close_execute_lease_before_transfer(lease, primary=sys.exception())
