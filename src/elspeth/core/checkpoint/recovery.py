"""Recovery protocol for resuming failed runs.

Provides the API for determining if and how a failed run can be resumed:
- can_resume(run_id) - Check if run can be resumed (failed status + checkpoint exists)
- get_resume_point(run_id) - Get checkpoint info for resuming

The actual resume logic (Orchestrator.resume()) is implemented separately.
"""

from __future__ import annotations

import sys
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.engine import Connection, Row

from elspeth import UNINSTALLED_VERSION
from elspeth import __version__ as ENGINE_VERSION
from elspeth.contracts import (
    Checkpoint,
    ResumeCheck,
    ResumePoint,
    RunStatus,
    SchemaContract,
    hashing,
)
from elspeth.contracts.barrier_scalars import BarrierScalars
from elspeth.contracts.checkpoint import ResumeRefusalCause, check_stored_rate_limit_policy, check_stored_run_mode_resumable
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError, EmptyResumeStateError
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.group_binding_view import GroupBindingView
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.json_parser import check_json_depth
from elspeth.contracts.rate_limit import RateLimitPolicy
from elspeth.core.checkpoint.compatibility import CheckpointCompatibilityValidator
from elspeth.core.checkpoint.manager import CheckpointCorruptionError, CheckpointManager
from elspeth.core.checkpoint.serialization import _reject_duplicate_object_pairs, checkpoint_loads
from elspeth.core.dag.group_bindings import CloserKind
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.group_settlement import GroupSettlementReads, assert_expand_member_count
from elspeth.core.landscape.lineage_frames import load_member_keys, require_member_key
from elspeth.core.landscape.model_loaders import RunLoader
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler import BarrierJournalRepository, SchedulerEventStore, SchedulerReadModel
from elspeth.core.landscape.scheduler.group_losses import (
    group_loss_has_frame,
    group_member_loss_query,
    raise_misplaced_group_loss,
    raise_unmatched_group_loss,
    validated_member_loss_reasons,
)
from elspeth.core.landscape.scheduler.work_items import collector_barrier_key
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    group_losses_table,
    group_records_table,
    node_states_table,
    nodes_table,
    run_sources_table,
    run_start_admissions_table,
    runs_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_work_items_table,
)
from elspeth.core.landscape.source_lifecycle import incomplete_sources as _incomplete_sources

if TYPE_CHECKING:
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.dag.bound_regions import BoundRegion
    from elspeth.core.dag.group_bindings import GroupBinding

_CHECKPOINT_STATE_CACHE_MAX = 16
_RESUMABLE_RUN_STATUSES = frozenset({RunStatus.FAILED, RunStatus.INTERRUPTED})
# (checkpoint_id, barrier_scalars_json) — keyed by payload so a re-read of the
# same checkpoint row with mutated JSON cannot serve a stale deserialization.
_CheckpointStateCacheKey = tuple[str, str | None]


__all__ = [
    "GroupSatisfiabilityMode",
    "GroupSatisfiabilityResumeGate",
    "GroupUnsatisfiableResumeError",
    "NonResumableRunError",
    "RecoveryManager",
    "ResumeCheck",  # Re-exported from contracts for convenience
    "ResumePoint",  # Re-exported from contracts for convenience
    "SourceLifecycleResumeGate",
    "UnsatisfiableGroupMember",
    "check_group_satisfiability_resumable",
    "check_http_effects_resumable",
    "check_recorded_work_resumable",
    "check_run_canonical_version_resumable",
    "check_run_engine_version_resumable",
    "check_run_open_to_command_line_resume",
    "check_run_status_resumable",
    "check_source_lifecycle_resumable",
    "group_binding_view_from_bindings",
    "group_binding_view_from_graph",
]


def check_http_effects_resumable(graph: ExecutionGraph) -> ResumeCheck:
    """Refuse automatic re-dispatch of a web search POST after interruption.

    The HTTP call is recorded after network dispatch. A process can die after
    the remote server accepts a POST but before its call reaches Landscape;
    scheduler recovery cannot distinguish that state from an unsent request.
    Until a pre-dispatch reservation and reconciliation record exist, even a
    read-only POST search must be resumed by an operator, not automatically.
    The same pure gate serves advisory and enforcing resume admission.
    """
    for node in graph.get_nodes():
        if node.plugin_name != "web_scrape":
            continue
        method = node.config.get("method", "GET")
        if method != "GET":
            return ResumeCheck(
                can_resume=False,
                reason=(
                    f"web_scrape method {method!r} has no pre-dispatch effect reservation; "
                    "a prior request may have reached the remote service without an audit call"
                ),
                cause=ResumeRefusalCause.UNCERTAIN_REMOTE_EFFECT,
            )
    return ResumeCheck(can_resume=True)


# TIER-2: Operator-interpretable refuse signal — the audit DB is intact and
# truthful; the run's CURRENT status (e.g. RUNNING: another worker holds the
# run mid-flight) means resuming now would be incorrect. Same register as
# elspeth.contracts.errors.IncompleteSourceResumeError: an operator-facing
# precondition failure carrying run_id + reason, NOT audit corruption
# (contrast the run-immutability guard's AuditIntegrityError in
# RunLifecycleRepository.update_run_status).
class NonResumableRunError(Exception):
    """Operational refusal of resume or export admission with its observed cause.

    ``RecoveryManager.can_resume()`` is ADVISORY — callers may skip it — so
    ``resume()`` re-checks the run status at entry via the same shared
    implementation (:func:`check_run_status_resumable`) and raises this
    error before any mutation (elspeth-2f23292372, operator option b).

    Carries ``run_id`` and the human-readable ``reason`` from the shared
    check so CLI/API callers can surface a precise "not resumable" outcome
    without parsing the exception text.
    """

    def __init__(self, run_id: str, reason: str, *, cause: ResumeRefusalCause) -> None:
        self.run_id = run_id
        self.reason = reason
        self.cause = cause
        super().__init__(f"Cannot resume run {run_id!r}: {reason}")


def _fetch_run(db: LandscapeDB, run_id: str) -> Row[Any] | None:
    """Fetch the ``runs`` row for ``run_id``, or None if absent."""
    with db.engine.connect() as conn:
        return conn.execute(select(runs_table).where(runs_table.c.run_id == run_id)).fetchone()


def check_run_status_resumable(
    db: LandscapeDB, run_id: str, *, rate_limit_policy: RateLimitPolicy | None = None
) -> tuple[RunStatus | None, ResumeCheck]:
    """Check existence, run status, payload retention, mode and any supplied operator policy.

    Advisory callers may have no execution context. The enforcing resume
    path always supplies the injected policy, including a disabled registry.

    SINGLE shared implementation for the advisory ``can_resume`` surface and
    the enforcing entry guard in ``ResumeCoordinator.resume()`` — the two
    must never drift (elspeth-2f23292372).

    Returns:
        ``(run_status, check)``: ``run_status`` is ``None`` when the run does
        not exist. ``check`` carries ``can_resume=True`` when the status alone
        does not preclude resume; checkpoint existence, topology, and contract
        integrity remain ``can_resume``'s remit, not this function's.

    Raises:
        CheckpointCorruptionError: If the persisted status is not a valid
            ``RunStatus`` — audit corruption, never a clean refuse.
    """
    run = _fetch_run(db, run_id)
    if run is None:
        return None, ResumeCheck(can_resume=False, reason=f"Run {run_id} not found", cause=ResumeRefusalCause.RUN_NOT_FOUND)

    try:
        run_status = RunStatus(run.status)
    except ValueError as exc:
        raise CheckpointCorruptionError(f"Run {run_id} has invalid status {run.status!r}; audit trail is corrupt") from exc

    if run_status == RunStatus.COMPLETED:
        return run_status, ResumeCheck(can_resume=False, reason="Run already completed successfully", cause=ResumeRefusalCause.RUN_TERMINAL)

    if run_status is not RunStatus.RUNNING and run_status not in _RESUMABLE_RUN_STATUSES:
        return run_status, ResumeCheck(
            can_resume=False, reason=f"Run status {run_status.value!r} is not resumable", cause=ResumeRefusalCause.RUN_TERMINAL
        )

    if run.payloads_purged_at is not None:
        return run_status, ResumeCheck(
            can_resume=False, reason="Run payloads were purged. Start a new run.", cause=ResumeRefusalCause.PAYLOADS_PURGED
        )

    mode_check = check_stored_run_mode_resumable(run_id, RunLoader().load(run).run_mode)
    if not mode_check.can_resume:
        return run_status, mode_check

    if run_status == RunStatus.RUNNING:
        # §B.3 + §H test #2(c) (epoch 21, ADR-030, slice 4 flip):
        #
        # RUNNING + LIVE seat → REFUSED (name incumbent, direct to `elspeth
        # join`); slice 2 shipped this arm.
        #
        # RUNNING + EXPIRED/ABSENT seat → RESUMABLE (dead-leader takeover):
        # the seat's expiry IS the proof of lost custody; check-then-act here
        # is acceptable because the leadership CAS in ``acquire_run_leadership``
        # (the first durable act of resume()) is the true arbiter.
        #
        # Lives in the SHARED implementation so the advisory can_resume() and
        # the enforcing resume() entry guard produce the SAME verdict
        # (the elspeth-2f23292372 parity contract).
        leader = RunCoordinationRepository(db.engine).seat_holder(run_id=run_id)
        if leader is not None and leader.seat_live:
            reason = (
                f"Run is in progress under live leader {leader.leader_worker_id!r} "
                f"(seat expires {leader.leader_heartbeat_expires_at.isoformat()}) — "
                "use `elspeth join` to attach as a follower"
            )
            return run_status, ResumeCheck(can_resume=False, reason=reason, cause=ResumeRefusalCause.LEADER_LIVE)
    if rate_limit_policy is not None:
        return run_status, check_stored_rate_limit_policy(run.rate_limit_policy_json, rate_limit_policy)
    return run_status, ResumeCheck(can_resume=True)


def check_run_open_to_command_line_resume(db: LandscapeDB, run_id: str) -> ResumeCheck:
    """Whether a resume from outside the service that admitted the run may take it.

    A run with a start permit belongs to the web service for as long as it is
    RUNNING. ``acquire_run_leadership`` decides this under the seat lock; the
    dry runs and the hints ask here, so that they announce the same answer
    in the same words.
    Not part of ``RecoveryManager.can_resume``: the service itself resumes
    its own running runs through that.
    """
    with db.read_only_connection() as conn:
        owned = conn.execute(
            select(run_start_admissions_table.c.run_id)
            .join(runs_table, runs_table.c.run_id == run_start_admissions_table.c.run_id)
            .where(run_start_admissions_table.c.run_id == run_id, runs_table.c.status == RunStatus.RUNNING.value)
        ).one_or_none()
    if owned is None:
        return ResumeCheck(can_resume=True)
    return ResumeCheck(
        can_resume=False,
        reason=(
            "this run was started by the web service and is still running there; the service continues it by itself. "
            "To take it over from the command line, end it first with `elspeth abandon`."
        ),
        cause=ResumeRefusalCause.RUN_OWNED_BY_ADMITTING_SERVICE,
    )


def check_run_canonical_version_resumable(db: LandscapeDB, run_id: str) -> ResumeCheck:
    """Shared canonical-version verdict for resume admission and advisory views."""
    run = _fetch_run(db, run_id)
    if run is None:
        return ResumeCheck(can_resume=False, reason=f"Run {run_id} not found", cause=ResumeRefusalCause.RUN_NOT_FOUND)
    if run.canonical_version != hashing.CANONICAL_VERSION:
        return ResumeCheck(
            can_resume=False,
            reason=f"canonical version changed from {run.canonical_version!r} to {hashing.CANONICAL_VERSION!r}",
            cause=ResumeRefusalCause.CANONICAL_VERSION_CHANGED,
        )
    return ResumeCheck(can_resume=True)


def check_run_engine_version_resumable(db: LandscapeDB, run_id: str) -> ResumeCheck:
    """Check the recorded release without requiring frozen registries during CLI preflight."""
    lifecycle = RecorderFactory.read_only(db).run_lifecycle
    try:
        recorded = lifecycle.get_runtime_val_manifest(run_id)
    except LandscapeRecordError:
        raise
    except AuditIntegrityError as exc:
        raise CheckpointCorruptionError(f"Run {run_id} has an unreadable runtime VAL manifest") from exc

    # As in parse_json_strict, bound nesting even on decoders that can
    # consume deeper documents than Python can traverse.
    max_depth = sys.getrecursionlimit()
    check_depth = recorded.count("[") + recorded.count("{") > max_depth
    try:
        if check_depth:
            check_json_depth(recorded, max_depth=max_depth)
        manifest = hashing.canonical_json_loads(recorded, object_pairs_hook=_reject_duplicate_object_pairs)
    except (AuditIntegrityError, ValueError, RecursionError) as exc:
        raise CheckpointCorruptionError(f"Run {run_id} has an unreadable runtime VAL manifest") from exc
    if type(manifest) is not dict:
        raise CheckpointCorruptionError(f"Run {run_id} runtime VAL manifest must be a JSON object")
    # Only an intact registry envelope can establish release drift. The
    # orchestrator compares the full registry contents before taking over.
    if (
        manifest.keys() - {"engine_version"} != {"declaration_contracts", "expected_contract_sites", "tier_1_errors"}
        or type(manifest["declaration_contracts"]) is not list
        or type(manifest["expected_contract_sites"]) is not dict
        or type(manifest["tier_1_errors"]) is not list
    ):
        raise CheckpointCorruptionError(f"Run {run_id} runtime VAL manifest has invalid registry fields")

    if "engine_version" not in manifest:
        recorded_release = "an earlier release"
    else:
        version = manifest["engine_version"]
        if type(version) is not str or not version or not version.isprintable() or any(char.isspace() for char in version):
            raise CheckpointCorruptionError(f"Run {run_id} runtime VAL manifest has an invalid engine_version")
        if UNINSTALLED_VERSION in (version, ENGINE_VERSION):
            return ResumeCheck(
                can_resume=False,
                cause=ResumeRefusalCause.ENGINE_VERSION_CHANGED,
                reason="The ELSPETH release is unknown for this run or installation. Restart the pipeline with an installed release.",
            )
        if version == ENGINE_VERSION:
            return ResumeCheck(can_resume=True)
        recorded_release = f"ELSPETH {version}"

    return ResumeCheck(
        can_resume=False,
        cause=ResumeRefusalCause.ENGINE_VERSION_CHANGED,
        reason=(
            f"Checkpoints cannot be resumed across releases. This run was recorded by {recorded_release}. "
            f"This is ELSPETH {ENGINE_VERSION}. Restart the pipeline from the beginning."
        ),
    )


@dataclass(frozen=True, slots=True)
class SourceLifecycleResumeGate:
    """Facts + verdict from the shared source-lifecycle resume gate.

    ``lifecycle_by_source`` carries every declared source (name → state);
    ``incomplete_sources`` is the subset outside
    ``SOURCE_COMPLETE_LIFECYCLE_STATES`` — the exact payload
    ``IncompleteSourceResumeError`` requires. ``check`` is the advisory
    verdict: ``can_resume=False`` iff ``incomplete_sources`` is non-empty.
    An empty ``lifecycle_by_source`` passes this gate vacuously; the
    no-recorded-work refuse (``EmptyResumeStateError``) stays with its
    existing owners.
    """

    lifecycle_by_source: Mapping[str, str]
    incomplete_sources: Mapping[str, str]
    check: ResumeCheck

    def __post_init__(self) -> None:
        # Both mappings are built fresh per gate call from one SQL read, and
        # ``incomplete_sources`` is a derived subset of ``lifecycle_by_source``
        # — so the two share str values but no container. Freezing them keeps
        # the gate's evidence identical between the advisory ``can_resume()``
        # read and the enforcing ``resume()`` guard, which is the whole point
        # of the elspeth-1f5b83cd28 parity contract. Both readers are
        # read-only: ``resume()`` truth-tests ``lifecycle_by_source`` and hands
        # ``incomplete_sources`` to ``IncompleteSourceResumeError``, which
        # copies it via ``dict(source_states)``.
        freeze_fields(self, "lifecycle_by_source", "incomplete_sources")


def check_source_lifecycle_resumable(db: LandscapeDB, run_id: str) -> SourceLifecycleResumeGate:
    """Source-lifecycle portion of :meth:`RecoveryManager.can_resume`.

    SINGLE shared implementation for the advisory ``can_resume`` surface and
    the enforcing ``IncompleteSourceResumeError`` guard in
    ``ResumeCoordinator.resume()`` — the two must never drift
    (elspeth-1f5b83cd28; same parity contract as
    :func:`check_run_status_resumable`, elspeth-2f23292372). Resume never
    reopens a source (NullSource stands in): it re-drives only the durable
    scheduler work of rows the run already ingested, so a source that never
    reached a complete lifecycle state (``SOURCE_COMPLETE_LIFECYCLE_STATES``)
    may have unread rows that no resume can recover.
    """
    with db.engine.connect() as conn:
        rows = conn.execute(
            select(run_sources_table.c.source_name, run_sources_table.c.lifecycle_state).where(run_sources_table.c.run_id == run_id)
        ).fetchall()
    lifecycle_by_source = {str(row.source_name): str(row.lifecycle_state) for row in rows}
    incomplete_sources = _incomplete_sources(lifecycle_by_source)
    if incomplete_sources:
        source_summary = ", ".join(f"{source}={state}" for source, state in sorted(incomplete_sources.items()))
        reason = (
            f"source lifecycle is incomplete ({source_summary}) — resume replays only "
            "persisted row payloads, so unread source rows may exist; start a fresh run"
        )
        return SourceLifecycleResumeGate(
            lifecycle_by_source=lifecycle_by_source,
            incomplete_sources=incomplete_sources,
            check=ResumeCheck(can_resume=False, reason=reason, cause=ResumeRefusalCause.SOURCE_NOT_EXHAUSTED),
        )
    return SourceLifecycleResumeGate(
        lifecycle_by_source=lifecycle_by_source,
        incomplete_sources=incomplete_sources,
        check=ResumeCheck(can_resume=True),
    )


def _require_recorded_work(run_id: str, recorded_sources: Collection[str]) -> None:
    """Refuse a run with no ``run_sources`` rows: it has no recorded work to resume.

    ADR-025 §3: this is the "nothing to resume, start fresh" outcome (an
    ``on_start`` failure, a source-level abort before the first ingest, or a
    crash between the run-start checkpoint and source registration). The audit
    trail truthfully records that the run did no work, so it is not Tier-1
    corruption. ``EmptyResumeStateError`` lets the CLI present a clean refusal.
    Recovery and the advisory verdicts share this one decision.
    """
    if not recorded_sources:
        raise EmptyResumeStateError(run_id=run_id)


def check_recorded_work_resumable(run_id: str, recorded_sources: Collection[str]) -> ResumeCheck:
    """Report recovery's empty-state refusal using the sources already read for guidance."""
    try:
        _require_recorded_work(run_id, recorded_sources)
    except EmptyResumeStateError as exc:
        return ResumeCheck(can_resume=False, reason=str(exc), cause=ResumeRefusalCause.NO_RECORDED_WORK)
    return ResumeCheck(can_resume=True)


class GroupSatisfiabilityMode(StrEnum):
    """Which question the group-satisfiability gate answers; chosen at each call site.

    ``ENTRY`` serves the resume entry gates (the advisory ``can_resume`` and
    the enforcing guard in ``resume()``): can a resumed run still settle
    every bound member? A member a failed inner group will settle once the
    resumed run stages its loss is accepted there. ``TERMINAL`` serves the
    end-of-run post-condition: has every bound member settled now? It never
    accepts a member on the strength of work still owed.
    """

    ENTRY = "entry"
    TERMINAL = "terminal"


@dataclass(frozen=True, slots=True)
class UnsatisfiableGroupMember:
    """One minted member of a bound group that no resume can ever settle."""

    closer_name: str
    group_id: str
    member_key: str
    kind: FrameKind


@dataclass(frozen=True, slots=True)
class GroupSatisfiabilityResumeGate:
    """Facts + verdict from the shared group-satisfiability resume gate.

    SINGLE shared implementation for the advisory ``can_resume`` surface and
    the enforcing entry guard in ``ResumeCoordinator.resume()`` — the two
    must never drift (the check_source_lifecycle_resumable precedent,
    elspeth-1f5b83cd28; spec §8).
    """

    unsatisfiable_members: tuple[UnsatisfiableGroupMember, ...]
    check: ResumeCheck


# TIER-2: same operator-refusal register as NonResumableRunError above — the
# audit DB is intact; the durable group state proves the roster can never
# close, so resuming would wedge at the barrier forever (the B3 dishonesty
# spec §5 names). Carries the members so CLI/API callers surface the exact
# scope/group/member without parsing text.
class GroupUnsatisfiableResumeError(Exception):
    """Raised by ``ResumeCoordinator.resume()`` when a bound group can never settle."""

    def __init__(self, run_id: str, members: Sequence[UnsatisfiableGroupMember]) -> None:
        if not members:
            raise ValueError("GroupUnsatisfiableResumeError requires at least one member")
        self.run_id = run_id
        self.members = tuple(members)
        summary = "; ".join(f"closer {m.closer_name!r} group {m.group_id!r} member {m.member_key!r}" for m in self.members)
        super().__init__(
            f"Cannot resume run {run_id!r}: {len(self.members)} bound-group member(s) are terminal "
            f"without settlement — neither arrived at their closer nor named in group_losses ({summary}). "
            "The group roster can never close; investigate the audit evidence instead of resuming over it."
        )


def _group_member_is_settled_or_live(
    conn: Connection,
    *,
    run_id: str,
    closer_name: str,
    group_id: str,
    member_key: str,
) -> bool:
    """The three-limb satisfiability check for one minted member (spec §8).

    The caller has already checked the group's recorded losses. Live: a
    frame-bearing token with no completed terminal. Arrived: a journal row for the member that was HELD
    at this closer's barrier — the address columns name the barrier and
    ``barrier_blocked_at`` proves the hold. The address alone is not
    arrival: ``coalesce_name`` / ``row_union_name`` / ``collector_name`` /
    ``barrier_key`` are the member's barrier BINDING address (schema, spec
    §4.3), stamped on every in-region work item from the moment it is
    created, so a member that died inside the region before reaching its
    closer carries the same address as one the closer consumed. Only
    ``mark_blocked`` writes ``barrier_blocked_at`` (Task 1.3); a released
    or failed-group member keeps its stamp after the hold resolves, a
    diverted or dropped member never gets one (elspeth-76e936568e).
    """
    frames = token_lineage_frames_table
    live = conn.execute(
        select(frames.c.token_id)
        .where(
            frames.c.run_id == run_id,
            frames.c.group_id == group_id,
            frames.c.member_key == member_key,
            ~select(token_outcomes_table.c.outcome_id)
            .where(
                token_outcomes_table.c.run_id == run_id,
                token_outcomes_table.c.token_id == frames.c.token_id,
                token_outcomes_table.c.completed == 1,
            )
            .exists(),
        )
        .limit(1)
    ).fetchone()
    if live is not None:
        return True

    # Seek the member's frames before probing its work items. An inner join
    # can make SQLite walk the entire run's journal before finding a frame.
    work = token_work_items_table.c
    arrived = conn.execute(
        select(frames.c.token_id)
        .where(
            frames.c.run_id == run_id,
            frames.c.group_id == group_id,
            frames.c.member_key == member_key,
            select(work.work_item_id)
            .where(
                work.run_id == frames.c.run_id,
                work.token_id == frames.c.token_id,
                work.barrier_blocked_at.is_not(None),
                or_(
                    work.coalesce_name == closer_name,
                    work.row_union_name == closer_name,
                    # Collector rows: collector_name is the address column; their
                    # barrier_key is the compound "collector:<name>:<group-id>"
                    # (WS4 Task 6), so the bare-equality barrier_key disjunct
                    # below cannot match them — do not drop this disjunct.
                    work.collector_name == closer_name,
                    work.barrier_key == closer_name,
                    # The compound collector address itself, built by THE single
                    # construction site (never re-derived inline; the interlock
                    # canary pins this call).
                    work.barrier_key == collector_barrier_key(closer_name, group_id),
                ),
            )
            .correlate(frames)
            .exists(),
        )
        .limit(1)
    ).fetchone()
    return arrived is not None


def check_group_satisfiability_resumable(
    db: LandscapeDB,
    run_id: str,
    bindings: GroupBindingView,
    *,
    mode: GroupSatisfiabilityMode,
) -> GroupSatisfiabilityResumeGate:
    """Group-satisfiability portion of :meth:`RecoveryManager.can_resume` (spec §8).

    SINGLE shared implementation for the advisory ``can_resume`` surface and
    the enforcing ``GroupUnsatisfiableResumeError`` guard in
    ``ResumeCoordinator.resume()`` — the two must never drift (the
    check_source_lifecycle_resumable two-surface precedent) — and for the
    end-of-run post-condition. Every minted member of every bound group must
    be non-terminal, arrived at its closer, or named in ``group_losses``;
    otherwise refuse with closer, group, and member named. Unbound groups are
    inert provenance and never refuse.

    In ``ENTRY`` mode a member that fails those three checks is still
    accepted when restore can stage the loss owed by an enclosed bound
    group (:meth:`GroupSettlementReads.member_recoverable`). This includes a
    nonempty ``require_all`` collector roster whose every member loss is
    recorded and whose failure verdict is still due. ``TERMINAL`` mode never
    accepts on that ground.
    """
    unsatisfiable: list[UnsatisfiableGroupMember] = []
    owners: dict[str, str] = {}
    with db.read_only_connection() as conn:
        # --- FORK groups: roster authority is the declared branch list. ---
        fork_rows = conn.execute(
            select(token_lineage_frames_table.c.group_id, token_lineage_frames_table.c.member_key)
            .where(
                token_lineage_frames_table.c.run_id == run_id,
                token_lineage_frames_table.c.kind == FrameKind.FORK.value,
            )
            .distinct()
        ).fetchall()
        # One pass over the result: rescanning every (group, member) pair once per
        # group made this check quadratic in the group count (#187).
        fork_members_by_group: defaultdict[str, set[str]] = defaultdict(set)
        for row in fork_rows:
            fork_members_by_group[str(row.group_id)].add(
                require_member_key(row.member_key, context=f"token_lineage_frames for group {row.group_id!r} (run {run_id!r})")
            )

        for group_id in sorted(fork_members_by_group):
            seen = fork_members_by_group[group_id]
            bound = {member for member in seen if member in bindings.fork_branch_closers}
            if not bound:
                continue  # fully unbound fork: pure fan-out, no roster watching
            if bound != seen:
                raise AuditIntegrityError(
                    f"Fork group {group_id!r} in run {run_id!r} violates whole-roster closure "
                    f"(ruling 23): members {sorted(seen - bound)} are unbound while "
                    f"{sorted(bound)} bind a closer. Config/audit disagreement."
                )
            sample = next(iter(bound))
            closer_name = owners[group_id] = bindings.fork_branch_closers[sample]
            roster = bindings.fork_branch_rosters[sample]
            losses = validated_member_loss_reasons(
                conn.execute(group_member_loss_query(run_id=run_id, closer_name=closer_name, group_id=group_id, kind=FrameKind.FORK))
            )
            for member_key in roster:
                if member_key not in losses and not _group_member_is_settled_or_live(
                    conn, run_id=run_id, closer_name=closer_name, group_id=group_id, member_key=member_key
                ):
                    unsatisfiable.append(
                        UnsatisfiableGroupMember(closer_name=closer_name, group_id=group_id, member_key=member_key, kind=FrameKind.FORK)
                    )

        # --- EXPAND groups: roster authority is group_records + frames. ---
        if bindings.scope_opener_closers:
            expand_rows = conn.execute(
                select(
                    group_records_table.c.group_id,
                    group_records_table.c.member_count,
                    node_states_table.c.node_id,
                )
                .select_from(
                    group_records_table.join(
                        node_states_table,
                        (group_records_table.c.opener_token_id == node_states_table.c.token_id)
                        & (group_records_table.c.run_id == node_states_table.c.run_id),
                    )
                )
                .where(
                    group_records_table.c.run_id == run_id,
                    group_records_table.c.kind == FrameKind.EXPAND.value,
                    node_states_table.c.node_id.in_(sorted(bindings.scope_opener_closers)),
                )
                .distinct()
            ).fetchall()
            for row in expand_rows:
                group_id = str(row.group_id)
                closer_name = owners[group_id] = bindings.scope_opener_closers[str(row.node_id)]
                minted = load_member_keys(
                    conn.execute(
                        select(token_lineage_frames_table.c.member_key)
                        .where(
                            token_lineage_frames_table.c.run_id == run_id,
                            token_lineage_frames_table.c.group_id == group_id,
                            token_lineage_frames_table.c.kind == FrameKind.EXPAND.value,
                        )
                        .distinct()
                    ),
                    run_id=run_id,
                    group_id=group_id,
                )
                assert_expand_member_count(run_id=run_id, group_id=group_id, declared=int(row.member_count), minted=len(minted))
                losses = validated_member_loss_reasons(
                    conn.execute(group_member_loss_query(run_id=run_id, closer_name=closer_name, group_id=group_id, kind=FrameKind.EXPAND))
                )
                for member_key in sorted(minted):
                    if member_key not in losses and not _group_member_is_settled_or_live(
                        conn, run_id=run_id, closer_name=closer_name, group_id=group_id, member_key=member_key
                    ):
                        unsatisfiable.append(
                            UnsatisfiableGroupMember(
                                closer_name=closer_name, group_id=group_id, member_key=member_key, kind=FrameKind.EXPAND
                            )
                        )

        # A group with no surviving frame of its bound kind can escape discovery above.
        ledger = group_losses_table
        unmatched = conn.execute(
            select(ledger.c.run_id, ledger.c.closer_name, ledger.c.group_id, ledger.c.member_key, ledger.c.token_id)
            .where(ledger.c.run_id == run_id, ~group_loss_has_frame(kind=bindings.closer_frame_kinds))
            .limit(1)
        ).first()
        if unmatched is not None:
            raise_unmatched_group_loss(unmatched._mapping)

        # The frame proves the member, not the closer: two closers can bind the
        # same kind. A loss filed under another one would leave its own group
        # short of a loss and hand the other closer a group it never opened.
        for row in conn.execute(select(ledger.c.closer_name, ledger.c.group_id).where(ledger.c.run_id == run_id).distinct()):
            owner = owners[row.group_id] if row.group_id in owners else None
            if owner != row.closer_name:
                raise_misplaced_group_loss(run_id=run_id, group_id=row.group_id, closer_name=row.closer_name, owner=owner)

    if unsatisfiable and mode is GroupSatisfiabilityMode.ENTRY:
        unsatisfiable = _members_no_resume_can_settle(db, run_id, bindings, unsatisfiable)
    if unsatisfiable:
        shown = unsatisfiable[:5]
        detail = "; ".join(f"{m.kind.value} group {m.group_id!r} member {m.member_key!r} at closer {m.closer_name!r}" for m in shown)
        suffix = "" if len(unsatisfiable) <= 5 else f" (+{len(unsatisfiable) - 5} more)"
        reason = (
            f"{len(unsatisfiable)} bound-group member(s) can never settle — each is terminal without "
            f"arriving at its closer and without a group_losses record: {detail}{suffix}"
        )
        return GroupSatisfiabilityResumeGate(
            unsatisfiable_members=tuple(unsatisfiable),
            check=ResumeCheck(can_resume=False, reason=reason, cause=ResumeRefusalCause.GROUP_UNSATISFIABLE),
        )
    return GroupSatisfiabilityResumeGate(unsatisfiable_members=(), check=ResumeCheck(can_resume=True))


def _members_no_resume_can_settle(
    db: LandscapeDB,
    run_id: str,
    bindings: GroupBindingView,
    unsatisfiable: list[UnsatisfiableGroupMember],
) -> list[UnsatisfiableGroupMember]:
    """Drop the members a resumed run will settle by staging an owed group-failure loss.

    Each member here is already neither lost, live nor arrived. Reads only;
    the repositories are built on the first unsatisfiable member, so a run
    whose members all settle issues no extra query.
    """
    factory = RecorderFactory(db)
    reads = GroupSettlementReads(
        execution=factory.execution,
        data_flow=factory.data_flow,
        scheduler=TokenSchedulerRepository(db.engine),
        memoize_lineage_for_pass=True,
    )
    return [
        member
        for member in unsatisfiable
        if not reads.member_recoverable(
            run_id=run_id,
            bindings=bindings,
            restore=factory.barrier_restore,
            member=LineageFrame(kind=member.kind, group_id=member.group_id, member_key=member.member_key),
        )
    ]


def group_binding_view_from_bindings(bindings: Iterable[GroupBinding], *, regions: Sequence[BoundRegion] | None = None) -> GroupBindingView:
    """Project group bindings into the binding facts the settlement reads take.

    A FORK binding contributes every declared branch (whole-roster, ruling
    23); an EXPAND binding contributes its opener node. The discriminator is
    ``GroupBinding.kind`` — an EXPAND binding's ``member_roster`` is ``()``
    by contract (runtime roster authority is ``group_records``), so roster
    emptiness must never be used to tell the kinds apart. Coalesce and
    collector closers also contribute their node ids; row-union closers do
    not, because a failed row-union group is not recognised from the record.
    """
    fork_branch_closers: dict[str, str] = {}
    fork_branch_rosters: dict[str, tuple[str, ...]] = {}
    scope_opener_closers: dict[str, str] = {}
    coalesce_closer_nodes: dict[str, str] = {}
    collector_closer_nodes: dict[str, str] = {}
    require_all_collectors: set[str] = set()
    for binding in bindings:
        if binding.kind is FrameKind.FORK:
            roster = tuple(binding.member_roster)
            for branch in roster:
                fork_branch_closers[branch] = binding.closer_name
                fork_branch_rosters[branch] = roster
        else:  # FrameKind.EXPAND
            scope_opener_closers[str(binding.opener_node_id)] = binding.closer_name
        if binding.closer_kind is CloserKind.COALESCE:
            coalesce_closer_nodes[binding.closer_name] = str(binding.closer_node_id)
        elif binding.closer_kind is CloserKind.COLLECTOR:
            collector_closer_nodes[binding.closer_name] = str(binding.closer_node_id)
            if binding.policy == "require_all":
                require_all_collectors.add(binding.closer_name)
    enclosing_fork_closers: dict[str, str] | None = None
    enclosing_expand_closers: dict[str, str] | None = None
    if regions is not None:
        enclosing_by_node = {
            node: region.binding for region in sorted(regions, key=lambda region: region.depth) for node in region.member_node_ids
        }
        enclosing_fork_closers = {}
        enclosing_expand_closers = {}
        for region in regions:
            if region.binding.closer_kind not in (CloserKind.COALESCE, CloserKind.COLLECTOR):
                continue
            enclosing = enclosing_by_node.get(region.binding.opener_node_id)
            if enclosing is not None:
                parents = enclosing_fork_closers if enclosing.kind is FrameKind.FORK else enclosing_expand_closers
                parents[region.binding.closer_name] = enclosing.closer_name
    return GroupBindingView(
        fork_branch_closers=fork_branch_closers,
        fork_branch_rosters=fork_branch_rosters,
        scope_opener_closers=scope_opener_closers,
        coalesce_closer_nodes=coalesce_closer_nodes,
        collector_closer_nodes=collector_closer_nodes,
        require_all_collectors=frozenset(require_all_collectors),
        enclosing_fork_closers=enclosing_fork_closers,
        enclosing_expand_closers=enclosing_expand_closers,
    )


def group_binding_view_from_graph(graph: ExecutionGraph) -> GroupBindingView:
    """Project the builder's group-binding registry into the gate's input.

    THE single seam coupling the satisfiability gate to the DAG layer; the
    projection itself is :func:`group_binding_view_from_bindings`.
    """
    return group_binding_view_from_bindings(graph.get_group_bindings().bindings, regions=graph.get_bound_regions())


class RecoveryManager:
    """Manages recovery of failed runs from checkpoints.

    Recovery protocol:
    1. Check if run can be resumed (failed status + checkpoint exists)
    2. Load checkpoint and barrier scalar metadata
    3. Resume re-drives the run's durable scheduler work (READY / LEASED /
       BLOCKED / PENDING_SINK items); no source row is ever re-derived

    Usage:
        recovery = RecoveryManager(db, checkpoint_manager)

        check = recovery.can_resume(run_id)
        if check.can_resume:
            resume_point = recovery.get_resume_point(run_id)
            # Pass resume_point to Orchestrator.resume()
    """

    def __init__(self, db: LandscapeDB, checkpoint_manager: CheckpointManager) -> None:
        """Initialize with Landscape database and checkpoint manager.

        Args:
            db: LandscapeDB instance for querying run status
            checkpoint_manager: CheckpointManager for loading checkpoints
        """
        self._db = db
        self._checkpoint_manager = checkpoint_manager
        self._checkpoint_state_cache: dict[_CheckpointStateCacheKey, BarrierScalars | None] = {}

    def can_resume(self, run_id: str, graph: ExecutionGraph) -> ResumeCheck:
        """Check if a run can be resumed.

        A run can be resumed if:
        - It exists in the database
        - Its mode is live and its status admits recovery
        - Its canonical version and engine release match
        - At least one checkpoint exists for recovery
        - The checkpoint's upstream topology is compatible with current graph
        - Every declared source reached a complete lifecycle state
          (``SOURCE_COMPLETE_LIFECYCLE_STATES``) — the same precondition
          ``resume()`` enforces via ``IncompleteSourceResumeError``
        - Every minted member of every bound group is satisfiable (spec §8) —
          the same precondition ``resume()`` enforces via
          ``GroupUnsatisfiableResumeError``
        - The stored schema contract passes integrity verification (if present)

        Args:
            run_id: The run to check
            graph: The current execution graph to validate against

        Returns:
            ResumeCheck with can_resume=True if resumable,
            or can_resume=False with reason explaining why not.

        Raises:
            CheckpointCorruptionError: If the manifest or schema contract fails integrity checks.
                This is a Tier 1 failure - corruption cannot be silently ignored.
        """
        # Existence + status checks live in check_run_status_resumable so
        # this advisory surface and the enforcing entry guard in
        # ResumeCoordinator.resume() share ONE implementation.
        _run_status, status_check = check_run_status_resumable(self._db, run_id)
        if not status_check.can_resume:
            return status_check

        version_check = check_run_canonical_version_resumable(self._db, run_id)
        if not version_check.can_resume:
            return version_check

        engine_check = check_run_engine_version_resumable(self._db, run_id)
        if not engine_check.can_resume:
            return engine_check

        checkpoint = self._checkpoint_manager.get_latest_checkpoint(run_id)
        if checkpoint is None:
            # F1 Task 3.2: journal-flavoured refuse — the checkpoint row is the
            # run's resume BASELINE (scalars + topology anchor); buffered work
            # itself lives in journal BLOCKED rows. D4 (Task 3.3) guarantees a
            # sequence-0 baseline exists for every checkpointing-enabled run.
            return ResumeCheck(
                can_resume=False,
                reason="Run has no resume baseline (run predates run-start checkpointing or checkpointing was disabled)",
                cause=ResumeRefusalCause.CHECKPOINT_MISSING,
            )

        # Validate topological compatibility
        validator = CheckpointCompatibilityValidator()
        topology_check = validator.validate(checkpoint, graph, recorded_nodes=lambda: self._recorded_nodes(run_id))
        if not topology_check.can_resume:
            return topology_check

        effect_check = check_http_effects_resumable(graph)
        if not effect_check.can_resume:
            return effect_check

        # Source-lifecycle completeness (elspeth-1f5b83cd28): the same shared
        # gate resume() enforces via IncompleteSourceResumeError. A clean,
        # interpretable refuse, so it precedes the contract-corruption raise.
        lifecycle_gate = check_source_lifecycle_resumable(self._db, run_id)
        if not lifecycle_gate.check.can_resume:
            return lifecycle_gate.check

        # Group satisfiability (spec §8; ADR-038 amendment, ADR-042 D4):
        # every minted member of every bound group must be non-terminal,
        # arrived at its closer, or named in group_losses, or owed a loss by
        # a failed inner group that the resumed run will stage — otherwise no
        # resume can ever close the roster and the run would wedge at the
        # barrier. Same shared implementation and mode as resume()'s
        # enforcing guard.
        group_gate = check_group_satisfiability_resumable(
            self._db, run_id, group_binding_view_from_graph(graph), mode=GroupSatisfiabilityMode.ENTRY
        )
        if not group_gate.check.can_resume:
            return group_gate.check

        # Verify schema contract integrity (Tier 1 - raises on corruption)
        # This must happen AFTER topology validation passes, as contract
        # corruption is a more serious failure than config mismatch.
        # Note: Returns None if no contract stored (valid for legacy runs)
        self.verify_contract_integrity(run_id)

        return ResumeCheck(can_resume=True)

    def _recorded_nodes(self, run_id: str) -> dict[str, dict[str, object]]:
        """The configuration of each node of the run, as recorded at the start."""
        nodes: dict[str, dict[str, object]] = {}
        with self._db.read_only_connection() as conn:
            for node_id, recorded in conn.execute(
                select(nodes_table.c.node_id, nodes_table.c.config_json).where(nodes_table.c.run_id == run_id)
            ):
                try:
                    config = hashing.canonical_json_loads(recorded, object_pairs_hook=_reject_duplicate_object_pairs)
                except (AuditIntegrityError, ValueError, RecursionError) as exc:
                    raise CheckpointCorruptionError(f"Run {run_id} has an unreadable configuration of node {node_id}") from exc
                if type(config) is not dict:
                    raise CheckpointCorruptionError(f"The configuration of node {node_id} in run {run_id} must be a JSON object")
                nodes[node_id] = config
        return nodes

    def get_resume_point(self, run_id: str, graph: ExecutionGraph) -> ResumePoint:
        """Get the resume point for a failed run.

        Returns all information needed to resume processing:
        - The checkpoint itself (for audit trail)
        - Sequence number for ordering
        - Deserialized barrier scalar metadata (if any)

        Args:
            run_id: The run to get resume point for
            graph: The current execution graph to validate against

        Returns:
            ResumePoint if run can be resumed.

        Raises:
            NonResumableRunError: The observed admission check refused resume.
        """
        check = self.can_resume(run_id, graph)
        if not check.can_resume:
            assert check.reason is not None and check.cause is not None
            raise NonResumableRunError(run_id, check.reason, cause=check.cause)

        # get_latest_checkpoint is a raw persistence read: it returns a
        # checkpoint or None and raises CheckpointCorruptionError on malformed
        # data. Compatibility is the validator's job, below.
        # No handler: corruption propagates.
        checkpoint = self._checkpoint_manager.get_latest_checkpoint(run_id)
        if checkpoint is None:
            raise NonResumableRunError(run_id, "Run has no resume baseline", cause=ResumeRefusalCause.CHECKPOINT_MISSING)

        topology_check = CheckpointCompatibilityValidator().validate(checkpoint, graph)
        if not topology_check.can_resume:
            assert topology_check.reason is not None and topology_check.cause is not None
            raise NonResumableRunError(run_id, topology_check.reason, cause=topology_check.cause)

        self.verify_contract_integrity(run_id)
        barrier_scalars = self._restore_barrier_scalars(checkpoint)

        return ResumePoint(
            checkpoint=checkpoint,
            sequence_number=checkpoint.sequence_number,
            barrier_scalars=barrier_scalars,
        )

    def count_work_awaiting_resume(self, run_id: str) -> tuple[int, int]:
        """Count what a resume will drive on, as (scheduler work items, rows).

        Public resume-inspection surface: resume re-drives exactly this work
        (it never re-derives a source row), so the CLI resume preflight
        reports it as what a resume will process. It is the run's non-terminal
        work (READY / LEASED / BLOCKED / PENDING_SINK) and its FAILED work that
        decided nothing, which resume returns to READY.
        """
        return SchedulerReadModel(self._db.engine).count_work_awaiting_resume(run_id=run_id)

    def count_blocked_barrier_items(self, run_id: str) -> int:
        """Count journal BLOCKED barrier holds for a run.

        Public resume-inspection surface (F1): "what will be restored rather
        than re-driven" is the journal's BLOCKED rows with a non-NULL
        ``barrier_key``. Used by the resume coordinator's quiescence gate
        (a run whose remaining work is blocked barrier holds must NOT
        early-complete) and by the CLI resume preflight display.
        """
        return BarrierJournalRepository(self._db.engine, events=SchedulerEventStore()).count_blocked_barrier_items(run_id=run_id)

    def _restore_barrier_scalars(self, checkpoint: Checkpoint) -> BarrierScalars | None:
        """Deserialize barrier scalar metadata once per observed checkpoint payload."""
        key = (checkpoint.checkpoint_id, checkpoint.barrier_scalars_json)
        if key in self._checkpoint_state_cache:
            return self._checkpoint_state_cache[key]

        scalars: BarrierScalars | None = None
        if checkpoint.barrier_scalars_json:
            # checkpoint_loads preserves float fidelity for the trigger-offset latches
            raw = checkpoint_loads(checkpoint.barrier_scalars_json)
            scalars = BarrierScalars.from_dict(raw)

        if len(self._checkpoint_state_cache) >= _CHECKPOINT_STATE_CACHE_MAX:
            oldest_key = next(iter(self._checkpoint_state_cache))
            del self._checkpoint_state_cache[oldest_key]
        self._checkpoint_state_cache[key] = scalars
        return scalars

    def _get_run(self, run_id: str) -> Row[Any] | None:
        """Get run metadata from the database.

        Args:
            run_id: The run to fetch

        Returns:
            Row result with run data, or None if not found
        """
        return _fetch_run(self._db, run_id)

    def verify_contract_integrity(self, run_id: str) -> SchemaContract:
        """Verify schema contract integrity for a run.

        Per ADR-025 §3 Decision 5, ``run_sources.schema_contract_json`` is the
        single authoritative writer/reader for per-source schema contracts;
        ``runs.schema_contract_json`` is no longer consulted. Every declared
        source in a run must have a recorded contract before any row from
        that source enters the pipeline. A run interrupted before source
        registration has no recorded work to resume.

        Verifies hash integrity on every source's contract. Returns the
        contract of the lowest-ordered ``source_node_id`` (deterministic)
        for the legacy single-source consumer surface — multi-source
        callers must reach into ``RunLifecycleRepository.get_run_source_resume_records``
        for per-source contracts.

        Args:
            run_id: Run to verify

        Returns:
            SchemaContract - the first source's contract, ordered by ``source_node_id``.

        Raises:
            EmptyResumeStateError: If no ``run_sources`` rows exist.
            CheckpointCorruptionError: If the run is missing or a recorded
                source has a missing or malformed contract or a mismatched hash.
                Per the Tier-1 trust model
                (docs/guides/data-trust-and-error-handling.md §The Three-Tier Trust Model),
                bad data in the audit trail crashes immediately.
        """
        factory = RecorderFactory(self._db)

        # Verify the run exists (Tier-1: missing run = corruption surfaced to caller).
        if factory.run_lifecycle.get_run(run_id) is None:
            raise CheckpointCorruptionError(f"Run '{run_id}' not found in audit trail. Resume cannot proceed against an unrecorded run.")

        try:
            source_records = factory.run_lifecycle.get_run_source_resume_records(run_id)
        except AuditIntegrityError as e:
            # get_run_source_resume_records raises AuditIntegrityError on every per-source
            # corruption mode: missing schema JSON, missing contract JSON, missing or
            # mismatched contract hash. Convert to CheckpointCorruptionError so the
            # checkpoint-resume call surface stays a single exception type.
            raise CheckpointCorruptionError(
                f"Contract integrity verification failed for run '{run_id}': {e}. "
                f"Resume aborted - per-source contract metadata is corrupt or missing."
            ) from e
        except (ValueError, KeyError) as e:
            # ContractAuditRecord.from_json() raises json.JSONDecodeError (subclass of
            # ValueError) for malformed JSON, or KeyError for missing required fields.
            # Both indicate Tier-1 data corruption — stored contract JSON is garbage.
            raise CheckpointCorruptionError(
                f"Contract integrity verification failed for run '{run_id}': {e}. "
                f"Resume aborted - stored per-source contract JSON is malformed (database corruption)."
            ) from e

        _require_recorded_work(run_id, source_records)

        # Deterministic single-source return for the legacy caller surface.
        # Multi-source callers should reach into ``get_run_source_resume_records``
        # for per-source contracts; this method only confirms integrity and
        # exposes the canonical first-source view for the unit-test contract.
        first_source_node_id = sorted(source_records)[0]
        return source_records[first_source_node_id].schema_contract
