"""Operator finalization of a leaderless RUNNING run (elspeth-5dd23f4df9).

ADR-030 §C.3 makes ``elspeth resume`` the recovery verb for a leaderless run:
the run-status gate admits RUNNING + expired seat as the dead-leader takeover
arm. Resume's source-lifecycle gate (ADR-038, elspeth-1f5b83cd28) then
refuses whenever a source is outside ``SOURCE_DELIVERS_NO_MORE_STATES``,
because resume replays only persisted row payloads. The ingest loop is
pull-then-process, so ``EXHAUSTED`` is recorded only after the LAST row's
traversal returns — and a leader that dies mid-run is, by construction,
mid-loop. The two designs therefore leave a run that is RUNNING, refused by
resume, and reachable by no other verb: its followers' finished work strands
and the run never reaches a terminal state.

The refusal is correct (unread source rows may exist; the lifecycle state
cannot say). What was missing is the honest way out. This module is the
engine behind ``elspeth abandon``: take the dead seat through the SAME
takeover CAS resume uses, finalize INTERRUPTED under that token, depart
the followers and vacate the seat. During finalization, the ADR-038 sweep
records ``(NULL, ABANDONED)`` for each undecided token without a prior
abandonment when the run is structurally non-resumable. A non-live mode,
no checkpoint, no source records or any incomplete source suffices.
A canonical or engine version mismatch alone leaves undecided tokens pending.

This is the mechanism the web orphan reaper already applies to its own runs
(``web/app.py::_finalize_orphaned_landscape_runs``), exposed to the operator.

Nothing here decides fate per token or bypasses a fence: the preflight is
advisory and read-only; ``acquire_run_leadership`` is the arbiter; every
durable write rides the existing leader-fenced verbs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts import RunStatus
from elspeth.contracts.checkpoint import ResumeCheck, ResumeRefusalCause
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, mint_worker_id
from elspeth.contracts.enums import TerminalPath
from elspeth.contracts.errors import AbandonRefusedError
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.checkpoint import CheckpointCorruptionError, CheckpointManager
from elspeth.core.checkpoint.recovery import (
    check_recorded_work_resumable,
    check_run_canonical_version_resumable,
    check_run_engine_version_resumable,
    check_run_open_to_command_line_resume,
    check_run_status_resumable,
    check_source_lifecycle_resumable,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import token_outcomes_table, token_work_items_table, tokens_table

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LeaderlessRunPreflight:
    """Read-only facts the operator sees before ``--execute``.

    ``refusal`` is ``None`` exactly when abandon may proceed: the run exists,
    is RUNNING, and its leader seat is vacant or expired. ``resume_check`` is
    the verdict of the SAME shared gates ``elspeth resume`` consults (run
    status, canonical and engine versions, source lifecycle, resume baseline,
    recorded work and the service that admitted the run).
    For an admissible run, ``forecast_abandoned_tokens`` counts new ADR-038
    records for a non-live mode, a missing checkpoint, no source records
    or any incomplete source. It is None when no sweep applies.
    """

    run_id: str
    run_status: RunStatus | None
    leader_worker_id: str | None
    seat_expires_at: datetime | None
    seat_live: bool
    source_lifecycle: Mapping[str, str]
    resume_check: ResumeCheck
    work_item_counts: Mapping[str, int]
    undecided_tokens: int
    forecast_abandoned_tokens: int | None
    refusal: str | None
    refusal_cause: ResumeRefusalCause | None

    def __post_init__(self) -> None:
        freeze_fields(self, "source_lifecycle", "work_item_counts")
        if (self.refusal is None) != (self.refusal_cause is None):
            raise ValueError("Abandon refusal must carry both reason and cause")

    @property
    def admissible(self) -> bool:
        return self.refusal is None


@dataclass(frozen=True, slots=True)
class AbandonOutcome:
    """What ``abandon_leaderless_run`` durably did."""

    run_id: str
    run_status: RunStatus
    worker_id: str
    leader_epoch: int
    abandoned_tokens: int | None


def _resume_verdict(db: LandscapeDB, run_id: str, source_check: ResumeCheck, recorded_sources: Collection[str]) -> ResumeCheck:
    """The graph-independent slice of ``RecoveryManager.can_resume``.

    Check status, versions, source lifecycle, resume baseline, recorded work
    and, last, whether the run still belongs to the web service: only for a
    run that can be resumed at all does ending it first open the way.
    Graph-dependent checks (topology, contract integrity) stay with
    the resume pre-flight — evaluating them here without the rebuilt graph
    could refuse falsely, and this verdict is advisory.
    """
    _run_status, status_check = check_run_status_resumable(db, run_id)
    if not status_check.can_resume:
        return status_check
    version_check = check_run_canonical_version_resumable(db, run_id)
    if not version_check.can_resume:
        return version_check
    engine_check = check_run_engine_version_resumable(db, run_id)
    if not engine_check.can_resume:
        return engine_check
    if not source_check.can_resume:
        return source_check
    if CheckpointManager(db).get_latest_checkpoint(run_id) is None:
        return ResumeCheck(
            can_resume=False, reason="no resume baseline exists (checkpointing was disabled)", cause=ResumeRefusalCause.CHECKPOINT_MISSING
        )
    work_check = check_recorded_work_resumable(run_id, recorded_sources)
    if not work_check.can_resume:
        return work_check
    return check_run_open_to_command_line_resume(db, run_id)


@dataclass(frozen=True, slots=True)
class _RunWorkSnapshot:
    """One-connection read of the run's scheduler work and token decisions."""

    work_item_counts: Mapping[str, int]
    undecided_tokens: int

    def __post_init__(self) -> None:
        freeze_fields(self, "work_item_counts")


def _read_run_work(db: LandscapeDB, run_id: str) -> _RunWorkSnapshot:
    """Read-only facts about the run's work, taken on ONE connection.

    ``undecided_tokens`` counts tokens with no ``completed=1`` outcome row —
    including those already abandoned by a previous finalization.
    """
    decided = (
        select(token_outcomes_table.c.outcome_id)
        .where(token_outcomes_table.c.run_id == run_id)
        .where(token_outcomes_table.c.token_id == tokens_table.c.token_id)
        .where(token_outcomes_table.c.completed == 1)
        .exists()
    )
    with db.engine.connect() as conn:
        status_rows = conn.execute(
            select(token_work_items_table.c.status, func.count())
            .where(token_work_items_table.c.run_id == run_id)
            .group_by(token_work_items_table.c.status)
            .order_by(token_work_items_table.c.status)
        ).fetchall()
        undecided = conn.execute(
            select(func.count()).select_from(tokens_table).where(tokens_table.c.run_id == run_id).where(~decided)
        ).scalar_one()
    return _RunWorkSnapshot(
        work_item_counts={str(row[0]): int(row[1]) for row in status_rows},
        undecided_tokens=int(undecided),
    )


def inspect_leaderless_run(db: LandscapeDB, run_id: str) -> LeaderlessRunPreflight:
    """Advisory, read-only preflight for ``elspeth abandon``.

    Check-then-act is acceptable here for the same reason it is in the resume
    entry guard: the takeover CAS in :func:`abandon_leaderless_run` is the
    true arbiter, and a seat revived between this read and that write is
    refused there with zero mutation.
    """
    factory = RecorderFactory(db)
    run = factory.run_lifecycle.get_run(run_id)
    if run is None:
        return LeaderlessRunPreflight(
            run_id=run_id,
            run_status=None,
            leader_worker_id=None,
            seat_expires_at=None,
            seat_live=False,
            source_lifecycle={},
            resume_check=ResumeCheck(can_resume=False, reason=f"Run {run_id} not found", cause=ResumeRefusalCause.RUN_NOT_FOUND),
            work_item_counts={},
            undecided_tokens=0,
            forecast_abandoned_tokens=None,
            refusal=f"Run {run_id} not found",
            refusal_cause=ResumeRefusalCause.RUN_NOT_FOUND,
        )

    leader = RunCoordinationRepository(db.engine).seat_holder(run_id=run_id)
    source_gate = check_source_lifecycle_resumable(db, run_id)
    try:
        resume_check = _resume_verdict(db, run_id, source_gate.check, source_gate.lifecycle_by_source)
    except CheckpointCorruptionError as damage:
        # The recorded release and the checkpoint are needed to resume the run, not to end it.
        resume_check = ResumeCheck(
            can_resume=False, reason=f"its resume record is damaged ({damage})", cause=ResumeRefusalCause.RUN_RECORD_DAMAGED
        )

    refusal: str | None
    refusal_cause: ResumeRefusalCause | None
    if run.status is not RunStatus.RUNNING:
        refusal_cause = ResumeRefusalCause.RUN_NOT_RUNNING
        refusal = f"run status is {run.status.value!r}, already terminal; nothing to abandon" + (
            f" (it is resumable: use `elspeth resume {run_id} --settings <settings_file>`)" if resume_check.can_resume else ""
        )
    elif leader is not None and leader.seat_live:
        refusal_cause = ResumeRefusalCause.LEADER_LIVE
        refusal = (
            f"run is led by live leader {leader.leader_worker_id!r} "
            f"(seat expires {leader.leader_heartbeat_expires_at.isoformat()}) — "
            f"use `elspeth join {run_id} --settings <settings_file>` to attach as a follower, or wait for the seat to lapse"
        )
    else:
        refusal = None
        refusal_cause = None

    work = _read_run_work(db, run_id)
    return LeaderlessRunPreflight(
        run_id=run_id,
        run_status=run.status,
        leader_worker_id=None if leader is None else leader.leader_worker_id,
        seat_expires_at=None if leader is None else leader.leader_heartbeat_expires_at,
        seat_live=leader is not None and leader.seat_live,
        source_lifecycle=source_gate.lifecycle_by_source,
        resume_check=resume_check,
        work_item_counts=work.work_item_counts,
        undecided_tokens=work.undecided_tokens,
        forecast_abandoned_tokens=factory.run_lifecycle.forecast_abandoned_token_count(run_id) if refusal is None else None,
        refusal=refusal,
        refusal_cause=refusal_cause,
    )


def _acquire_leaderless_run_seat(factory: RecorderFactory, *, run_id: str, payload_binding: PayloadBinding | None) -> CoordinationToken:
    """Take the dead leader's seat through the takeover CAS (epoch+1) for one abandon.

    The mutation-fencing gate admits exactly this helper for the ``abandon``
    entry point, the way it admits ``web/app.py``'s orphan finaliser for
    ``orphan-finalize``: one run-bound ``mint_worker_id``, the nominal
    liveness window, and a literal entry-point label.
    """
    return factory.run_coordination.acquire_run_leadership(
        run_id=run_id,
        worker_id=mint_worker_id(run_id),
        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
        entry_point="abandon",
        payload_binding=payload_binding,
    )


def abandon_leaderless_run(
    db: LandscapeDB,
    run_id: str,
    *,
    payload_binding: PayloadBinding | None = None,
    on_seat_release_error: Callable[[SQLAlchemyError], None] | None = None,
) -> AbandonOutcome:
    """Take the dead leader's seat and finalize the run as INTERRUPTED.

    Pass the verified payload binding to check the saved admission and
    inherited content in the takeover transaction.

    Three durable acts, each an existing leader-fenced verb:

    1. ``acquire_run_leadership`` — the §B.4 takeover CAS (epoch+1), which
       identity-evicts the deposed leader and refuses a live seat with
       ``NonResumableRunError`` and zero mutation;
    2. ``complete_run(INTERRUPTED)`` under that token — the fenced finalize
       arm: ADR-038 abandons every undecided token and fails open effect
       operations on structural refusal. Followers depart in either case;
    3. ``release_seat`` — seat hygiene (ADR-030 §D), after the stamp.

    Raises:
        AbandonRefusedError: The preflight refused (missing, terminal, or
            live-led run). Nothing was written.
        NonResumableRunError: The seat came back to life between the
            preflight and the CAS. Nothing was written.
        SQLAlchemyError: A database operation failed. If releasing the seat
            fails after the stamp, notify the caller before re-raising.
    """
    preflight = inspect_leaderless_run(db, run_id)
    if preflight.refusal is not None:
        assert preflight.refusal_cause is not None
        raise AbandonRefusedError(run_id, preflight.refusal, cause=preflight.refusal_cause)

    factory = RecorderFactory(db)
    coordination_token = _acquire_leaderless_run_seat(factory, run_id=run_id, payload_binding=payload_binding)
    factory.run_lifecycle.complete_run(RunStatus.INTERRUPTED, coordination_token=coordination_token)
    interrupted = AbandonOutcome(
        run_id=run_id,
        run_status=RunStatus.INTERRUPTED,
        worker_id=coordination_token.worker_id,
        leader_epoch=coordination_token.leader_epoch,
        abandoned_tokens=None,
    )
    try:
        with db.engine.connect() as conn:
            abandoned_tokens = conn.execute(
                select(func.count())
                .select_from(token_outcomes_table)
                .where(token_outcomes_table.c.run_id == run_id, token_outcomes_table.c.path == TerminalPath.ABANDONED.value)
            ).scalar_one()
    except SQLAlchemyError as exc:
        # Interruption is already durable. The operator can inspect the count later.
        logger.warning("Could not read abandoned token count for interrupted run %r (%s)", run_id, type(exc).__name__)
        return interrupted
    finally:
        try:
            factory.run_coordination.release_seat(token=coordination_token)
        except SQLAlchemyError as exc:
            if on_seat_release_error is not None:
                on_seat_release_error(exc)
            raise
    return replace(interrupted, abandoned_tokens=abandoned_tokens)
