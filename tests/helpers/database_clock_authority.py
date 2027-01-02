from __future__ import annotations

import ast
import copy
import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from elspeth_lints.core.ast_dump import stable_ast_dump
from tests.helpers.tree_gate import iter_gate_files

_ROOT = Path(__file__).resolve().parents[2]

# These verbs decide custody, liveness, expiry, takeover, or stale-owner
# eligibility.  A ``now`` supplied by their caller is therefore authority, not
# a harmless audit timestamp.
_CLOCK_AUTHORITY_VERBS = frozenset(
    {
        "_acquire_terminal_leadership_on",
        "_acquire_run_leadership_on",
        "_rotate_expired_leases",
        "acquire_export_leadership",
        "acquire_reconciliation_leadership",
        "acquire_lease",
        "acquire_run_leadership",
        "admit_follower",
        "claim_pending_sink",
        "claim_preparation",
        "claim_ready",
        "claim_ready_row",
        "dead_non_leader_workers",
        "depart_worker",
        "evict_worker",
        "fenced_leader_transaction",
        "fenced_write",
        "heartbeat_lease",
        "live_leader",
        "seat_holder",
        "leader_gone",
        "peer_active_leases",
        "recover_expired_leases",
        "register_run_leader_on",
        "renew_export_leadership",
        "release_seat",
        "require_leader_fence_on",
        "takeover_expired",
        "verify_and_extend_leader_fence",
        "worker_heartbeat",
    }
)

_SENSITIVE_SYMBOLS = _CLOCK_AUTHORITY_VERBS | {
    "CheckpointManager.delete_checkpoints",
    "FollowerProcessor._best_effort_depart",
    "FollowerProcessor._drain_loop",
    "FollowerProcessor.__init__",
    "JoinAdmissionService.join_run",
    "RunHeartbeatThread.__init__",
    "RunHeartbeatThread._beat_once",
    "SinkEffectFinalization._validate_effect_authority",
    "SinkEffectLifecycle.complete_member_result",
    "SinkEffectLifecycle.mark_response_lost",
    "check_run_status_resumable",
}

_PROCESS_CLOCKS = frozenset(
    {
        "date.today",
        "datetime.date.today",
        "datetime.datetime.now",
        "datetime.datetime.today",
        "datetime.datetime.utcnow",
        "datetime.now",
        "datetime.today",
        "datetime.utcnow",
        "elspeth.core.landscape._helpers.now",
        "time.monotonic",
        "time.time",
    }
)
_FORENSIC_NAMES = frozenset({"created_at", "occurred_at", "recorded_at", "timestamp", "forensic_timestamp"})
_AUTHORITY_DEADLINES = frozenset(
    {
        "available_at",
        "barrier_blocked_at",
        "heartbeat_expires_at",
        "leader_heartbeat_expires_at",
        "lease_expires_at",
    }
)
_AUTHORITY_TABLE_NAMES = frozenset(
    {
        "run_coordination_table",
        "run_workers_table",
        "sink_effects_table",
        "token_work_items_table",
    }
)
_CALLER_CLOCK_MARKERS = ("clock", "cutoff", "deadline", "expire", "now", "time", "wall")
_DATABASE_CLOCK_MARKERS = ("current_timestamp", "database_now", "database_time", "transaction_timestamp")
_DURATION_MARKERS = ("budget", "duration", "grace", "interval", "seconds", "timeout", "ttl", "window")
_NON_CLOCK_CONTEXT_PARAMETERS = frozenset({"cls", "conn", "engine", "repo", "repository", "row", "self", "token"})
_IDENTITY_PARAMETER_MARKERS = ("context", "generation", "owner", "role", "token", "worker")
_NEUTRAL_ABSOLUTE_NAMES = frozenset({"epoch_seconds", "marker", "moment", "observed", "timeout_at"})
_AUTHORITY_SCOPE_PREFIXES = (
    "src/elspeth/core/checkpoint/",
    "src/elspeth/core/landscape/",
    "src/elspeth/engine/orchestrator/",
)
# D8.1 (elspeth-43ddb79074): e4471634… → e48a6829…, +2 identities: the export seat
# (acquire_export_leadership / _acquire_terminal_leadership_on, ADR-048 §4) reads the
# Landscape clock to judge the lapsed seat it takes. Re-derived from the printed output.
# BARRIER-ADOPT (elspeth-ee18e446ff, ADR-030 D4): e48a6829… → ba944a5b…, +1 identity:
# reset_adoption_marker_to_pending moved off a bare begin_write onto
# fenced_leader_transaction, and every fence reads the Landscape clock to verify-and-
# extend the seat — so fencing a verb makes it a clock boundary even when the verb's
# own UPDATE writes no timestamp. Re-derived from the printed output.
# SINKFX (elspeth-43ddb79074, ADR-048 D8.5): ba944a5b… → 81fd6c8f…, +4 identities:
# begin_attempt, record_attempt_result, reserve and _reserve_export gained
# fenced_leader_transaction, and the same rule applies — the fence's verify-and-extend
# reads the Landscape clock, so fencing a verb makes it a clock boundary. The identity
# rows below are the UNION of both lanes' additions (86 at the tip + 4 = 90); this
# digest was re-derived by RUNNING the gate on the merged tree, because it hashes the
# source tree's DISCOVERY ORDER rather than this literal, so it cannot be computed by
# reasoning about rows and the literal's own row order is not load-bearing.
# CKPT-SNAP (elspeth-43ddb79074, ADR-048 D8.5): 81fd6c8f… → the value below.
# +2 identities: the audit-export registry's two public write verbs,
# register_candidate and register_verified_candidate, each open their OWN
# fenced_leader_transaction over one shared connection helper, so each reads the
# Landscape clock to judge the seat it extends — boundaries purely because they fence,
# since the snapshot and chunk rows they write carry no authority timestamp.
# -1 identity: CheckpointManager._fenced_or_plain_write is DELETED with its method, so
# its row goes with it. THIS LANE IS THE ONLY ONE CARRYING A MINUS TERM: a mechanical
# union of the row sets resurrects a row whose definition no longer exists, and the
# gate then reports it as stale rather than as a merge artefact. Row set is therefore
# UNION MINUS DELETIONS: 90 (tip at landing) + 2 - 1 = 91, AST-counted on the rebased
# tree. The digest below was re-derived by RUNNING the gate on that tree, never computed
# by reasoning about rows: it hashes the source tree's DISCOVERY ORDER, so the order of
# this literal is not load-bearing and was resolved purely for readability.
# AGG-ERROR-EDGE (elspeth-d2e3f29d10, operator ruling B5): e41b6c7f… → the value
# below, +1 identity: ErrorAuditRepository.record_batch_transform_errors_leader opens
# its own fenced_leader_transaction (one transform_errors row per member of a FAILED
# aggregation batch), so it reads the Landscape clock to verify-and-extend the seat.
# Re-derived by RUNNING the gate on the changed tree.
# C4 (recorded FAILED verdict, operator ruling 2026-09-23): f130aec7… → the value
# below, one identity exchanged: ErrorAuditRepository.record_batch_transform_errors_leader
# (deleted; its INSERT is now a connection helper) leaves, and
# ExecutionRepository.complete_aggregation_failure arrives — it opens the ONE
# fenced_leader_transaction that records the whole verdict. Re-derived by RUNNING the gate.
# CODEX-R2 (elspeth-5887fb7928 R4, a collector group's FAILED verdict is one
# transaction): 3adddc41… → the value below, +1 identity:
# ExecutionRepository.complete_collector_failure opens the ONE
# fenced_leader_transaction that fails the flush state and every member hold.
# Re-derived by RUNNING the gate on the changed tree.
# E3 (lane ruling 2026-09-26, option A2): 66e5132f… → the value below, +1 identity:
# SchedulerLeaseRepository.requeue_undecided_failed_work, resume's leader verb that
# returns an outcomeless FAILED item to READY. Re-derived from the live inventory.
# QR (lane 5887, the fenced source-quarantine ingest): 62e34418… → the value below, one
# identity leaves and two arrive: DataFlowRepository.create_quarantine_row_with_token
# (deleted) leaves; SchedulerQueueRepository.ingest_quarantine_row_with_pending_sink (the
# ONE fenced_leader_transaction recording a rejected row's whole audit record) and
# NodeStateRepository.record_failed_source_quarantine_state_on (its step-0 FAILED state,
# fence-extended on the caller's connection) arrive. Re-derived by RUNNING the gate.
# QR H2 (resume coverage check): c864f58d… → the value below, +1 identity:
# SchedulerLeaseRepository.verify_resume_coverage. Re-derived by RUNNING the gate.
# RunCoordinationRepository.live_leader renamed seat_holder: aecd8513… → the value
# below, same identity count, symbol text only. Re-derived by RUNNING the gate.
# RunCoordinationRepository.live_leader admitted (a delegation facade over
# seat_holder; no clock read of its own): 0449862b… → the value below, +1
# identity. Re-derived by RUNNING the gate.
# Coalesce failure settlement opens a fenced leader transaction to record
# member holds and terminal outcomes together.
# Export renewal, its live-seat predicate, fresh readback and the four
# transaction callbacks that consume that readback.
# Scheduler discovery and rotation preparation use their own decision clocks.
# SinkEffectLifecycle.reopen_plan opens one fenced_leader_transaction, +1 identity.
# RunCoordinationRepository.leader_gone reads its own decision time under the seat lock.
# SecretUseRepository.begin writes the pending access and its recording time: +1 identity.
# Call begin and settlement share a fenced transaction. Command recording writes both access times (+4 identities).
# DataFlowRepository.record_source_boundary_failure records a failed source row in one fenced transaction;
# NodeStateRepository.record_failed_source_state_on writes its step on that connection (+2 identities).
# Re-derived by RUNNING the gate.
_CLOCK_BOUNDARY_DIGEST = "19dcaad65074c850fd9d4ba461857958f24c0a26e79a1057179f5c55a25fa54e"


def _name_has_clock_marker(name: str) -> bool:
    lowered = name.lower()
    tokens = tuple(filter(None, re.split(r"[^a-z0-9]+|_", lowered)))
    return (
        lowered.endswith(("_at", "_timestamp"))
        or any(token in {"clock", "cutoff", "deadline", "expiry", "now", "timestamp", "wall"} for token in tokens)
        or any(token.startswith("expire") for token in tokens)
        or "epoch_seconds" in lowered
    )


def _is_positive_seconds_modifier(node: ast.expr, name: str = "window_seconds") -> bool:
    return (
        isinstance(node, ast.JoinedStr)
        and len(node.values) == 3
        and isinstance(node.values[0], ast.Constant)
        and node.values[0].value == "+"
        and isinstance(node.values[1], ast.FormattedValue)
        and isinstance(node.values[1].value, ast.Name)
        and node.values[1].value.id == name
        and isinstance(node.values[2], ast.Constant)
        and node.values[2].value == " seconds"
    )


@dataclass(frozen=True, order=True)
class ClockViolation:
    path: str
    symbol: str
    line: int
    kind: str
    detail: str


@dataclass(frozen=True, order=True)
class ClockBoundary:
    path: str
    symbol: str
    identity_fingerprint: str


@dataclass(frozen=True)
class _FunctionRecord:
    path: str
    symbol: str
    node: ast.FunctionDef | ast.AsyncFunctionDef
    called_names: frozenset[str]
    called_qualified: frozenset[str]
    return_called_names: frozenset[str]
    return_called_qualified: frozenset[str]
    imports: frozenset[tuple[str, str]]


# Closed identity set for the current authority surface.  Task 6 may change
# annotations and remove ``now``, but moving, duplicating, or adding an
# authority definition requires an explicit review of this gate.
_REVIEWED_CLOCK_BOUNDARY_IDENTITIES = frozenset(
    {
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.acquire_reconciliation_leadership"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.materialize_cancelled_permit"),
        ("src/elspeth/core/landscape/run_start_admission.py", "RunStartAdmissionRepository.mark_executing"),
        ("src/elspeth/core/landscape/run_start_admission.py", "RunStartAdmissionRepository.reset_prepared_initialization"),
        ("src/elspeth/engine/orchestrator/run_lifecycle.py", "RunLifecycleCoordinator.initialize_database_phase"),
        ("src/elspeth/core/checkpoint/manager.py", "CheckpointManager.create_checkpoint"),
        ("src/elspeth/core/checkpoint/manager.py", "CheckpointManager.delete_checkpoints"),
        ("src/elspeth/core/checkpoint/recovery.py", "RecoveryManager.can_resume"),
        ("src/elspeth/core/checkpoint/recovery.py", "RecoveryManager.get_resume_point"),
        ("src/elspeth/core/checkpoint/recovery.py", "check_run_status_resumable"),
        ("src/elspeth/core/landscape/data_flow/errors.py", "ErrorAuditRepository.record_validation_error"),
        ("src/elspeth/core/landscape/data_flow/graph.py", "GraphAuditRepository.register_edge"),
        ("src/elspeth/core/landscape/data_flow/graph.py", "GraphAuditRepository.register_node"),
        ("src/elspeth/core/landscape/data_flow/outcomes.py", "TokenOutcomeRepository.record_token_outcome_leader"),
        ("src/elspeth/core/landscape/data_flow/tokens.py", "RowTokenRepository._insert_child_tokens_on"),
        ("src/elspeth/core/landscape/data_flow/tokens.py", "RowTokenRepository.coalesce_tokens"),
        ("src/elspeth/core/landscape/data_flow/tokens.py", "RowTokenRepository.collect_tokens"),
        ("src/elspeth/core/landscape/data_flow/tokens.py", "RowTokenRepository.create_row_with_token"),
        ("src/elspeth/core/landscape/data_flow/tokens.py", "RowTokenRepository.create_token"),
        ("src/elspeth/core/landscape/data_flow/tokens.py", "RowTokenRepository.expand_token"),
        ("src/elspeth/core/landscape/data_flow/tokens.py", "RowTokenRepository.finalize_coalesce_effect"),
        ("src/elspeth/core/landscape/data_flow/tokens.py", "RowTokenRepository.fork_token"),
        ("src/elspeth/core/landscape/data_flow/tokens.py", "RowTokenRepository.insert_row_with_token_on"),
        ("src/elspeth/core/landscape/execution/audit_export_snapshots.py", "AuditExportSnapshotRepository.register_candidate"),
        ("src/elspeth/core/landscape/execution/audit_export_snapshots.py", "AuditExportSnapshotRepository.register_verified_candidate"),
        ("src/elspeth/core/landscape/execution/batches.py", "BatchRepository.complete_batch"),
        ("src/elspeth/core/landscape/execution/batches.py", "BatchRepository.create_batch"),
        ("src/elspeth/core/landscape/execution/batches.py", "BatchRepository.retry_batch"),
        ("src/elspeth/core/landscape/execution/batches.py", "BatchRepository.update_batch_status"),
        ("src/elspeth/core/landscape/execution/calls.py", "CallAuditRepository._dispatch_transaction"),
        ("src/elspeth/core/landscape/execution/calls.py", "CallAuditRepository._record_operation_call_payload_refs"),
        ("src/elspeth/core/landscape/execution/calls.py", "CallAuditRepository._settle_call"),
        ("src/elspeth/core/landscape/execution/calls.py", "CallAuditRepository.allocate_operation_call_index"),
        ("src/elspeth/core/landscape/execution/calls.py", "CallAuditRepository.begin_call"),
        ("src/elspeth/core/landscape/execution/calls.py", "CallAuditRepository.record_operation_call"),
        ("src/elspeth/core/landscape/execution/calls.py", "CallAuditRepository.record_verification_decision"),
        ("src/elspeth/core/landscape/secret_use_repository.py", "SecretUseRepository.record_command"),
        ("src/elspeth/core/landscape/execution/node_states.py", "NodeStateRepository.begin_node_states_many"),
        ("src/elspeth/core/landscape/execution/node_states.py", "NodeStateRepository.record_completed_node_state"),
        ("src/elspeth/core/landscape/execution/node_states.py", "NodeStateRepository.record_completed_node_state_on"),
        ("src/elspeth/core/landscape/execution/node_states.py", "NodeStateRepository.record_failed_source_quarantine_state_on"),
        ("src/elspeth/core/landscape/execution/node_states.py", "NodeStateRepository.record_failed_source_state_on"),
        ("src/elspeth/core/landscape/data_flow_repository.py", "DataFlowRepository.record_source_boundary_failure"),
        ("src/elspeth/core/landscape/execution/operations.py", "OperationRepository.begin_operation"),
        ("src/elspeth/core/landscape/execution/operations.py", "OperationRepository.complete_operation"),
        ("src/elspeth/core/landscape/execution/sink_effect_finalization.py", "SinkEffectFinalization._finalize_on"),
        ("src/elspeth/core/landscape/execution/sink_effect_finalization.py", "SinkEffectFinalization._validate_effect_authority"),
        ("src/elspeth/core/landscape/execution/sink_effect_finalization.py", "SinkEffectFinalization.finalize"),
        ("src/elspeth/core/landscape/execution/sink_effect_lifecycle.py", "SinkEffectLifecycle.acquire_lease"),
        ("src/elspeth/core/landscape/execution/sink_effect_lifecycle.py", "SinkEffectLifecycle.begin_attempt"),
        ("src/elspeth/core/landscape/execution/sink_effect_lifecycle.py", "SinkEffectLifecycle.claim_preparation"),
        ("src/elspeth/core/landscape/execution/sink_effect_lifecycle.py", "SinkEffectLifecycle.complete_member_result"),
        ("src/elspeth/core/landscape/execution/sink_effect_lifecycle.py", "SinkEffectLifecycle.complete_plan"),
        ("src/elspeth/core/landscape/execution/sink_effect_lifecycle.py", "SinkEffectLifecycle.heartbeat_lease"),
        ("src/elspeth/core/landscape/execution/sink_effect_lifecycle.py", "SinkEffectLifecycle.mark_response_lost"),
        ("src/elspeth/core/landscape/execution/sink_effect_lifecycle.py", "SinkEffectLifecycle.record_attempt_result"),
        ("src/elspeth/core/landscape/execution/sink_effect_lifecycle.py", "SinkEffectLifecycle.reopen_plan"),
        ("src/elspeth/core/landscape/execution/sink_effect_lifecycle.py", "SinkEffectLifecycle.takeover_expired"),
        ("src/elspeth/core/landscape/execution/sink_effect_reservation.py", "SinkEffectReservation._reserve_export"),
        ("src/elspeth/core/landscape/execution/sink_effect_reservation.py", "SinkEffectReservation.reserve"),
        ("src/elspeth/core/landscape/execution/sink_effects.py", "SinkEffectRepository.acquire_lease"),
        ("src/elspeth/core/landscape/execution/sink_effects.py", "SinkEffectRepository.claim_preparation"),
        ("src/elspeth/core/landscape/execution/sink_effects.py", "SinkEffectRepository.heartbeat_lease"),
        ("src/elspeth/core/landscape/execution/sink_effects.py", "SinkEffectRepository.takeover_expired"),
        ("src/elspeth/core/landscape/execution/source_completion_recovery.py", "SourceCompletionReconciler.reconcile"),
        ("src/elspeth/core/landscape/execution_repository.py", "ExecutionRepository.complete_aggregation_failure"),
        ("src/elspeth/core/landscape/execution_repository.py", "ExecutionRepository.complete_aggregation_result"),
        ("src/elspeth/core/landscape/execution_repository.py", "ExecutionRepository.complete_coalesce_failure"),
        ("src/elspeth/core/landscape/execution_repository.py", "ExecutionRepository.complete_collector_failure"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository._acquire_terminal_leadership_on"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository._acquire_run_leadership_on"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository._finalize_follower_admission_on"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository._finalize_leader_registration_on"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository._insert_worker_row"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.acquire_export_leadership.confirm"),
        (
            "src/elspeth/core/landscape/run_coordination_repository.py",
            "RunCoordinationRepository.acquire_reconciliation_leadership.confirm",
        ),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.acquire_run_leadership.confirm"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.renew_export_leadership"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.renew_export_leadership.confirm"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "_confirmed_seat"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "_live_export"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.acquire_export_leadership"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.acquire_run_leadership"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.admit_follower"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.dead_non_leader_workers"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.evict_worker"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.seat_holder"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.leader_gone"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.live_leader"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.register_run_leader_on"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.release_seat"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.worker_heartbeat"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "_renew_leader_deadline_on"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "fenced_leader_transaction"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "require_leader_fence_on"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "verify_and_extend_leader_fence"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.complete_run"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.finalize_run"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.record_preflight_results"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.record_run_source"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.link_secret_occurrence"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.record_source_field_resolution"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.set_export_failed_unless_completed"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.set_export_pending_unless_completed"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.set_export_status"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.update_run_source_contract"),
        ("src/elspeth/core/landscape/run_lifecycle_repository.py", "RunLifecycleRepository.update_run_status"),
        ("src/elspeth/core/landscape/scheduler/barrier.py", "BarrierJournalRepository._terminalize_consumed_barrier_rows"),
        ("src/elspeth/core/landscape/scheduler/barrier.py", "BarrierJournalRepository._transition_passthrough_pending_sink"),
        ("src/elspeth/core/landscape/scheduler/barrier.py", "BarrierJournalRepository.adopt_blocked_barrier_item"),
        ("src/elspeth/core/landscape/scheduler/barrier.py", "BarrierJournalRepository.complete_barrier"),
        ("src/elspeth/core/landscape/scheduler/barrier.py", "BarrierJournalRepository.mark_blocked_barrier_pending_sink_many"),
        ("src/elspeth/core/landscape/scheduler/barrier.py", "BarrierJournalRepository.mark_blocked_barrier_terminal"),
        ("src/elspeth/core/landscape/scheduler/barrier.py", "BarrierJournalRepository.reset_adoption_marker_to_pending"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository._transition"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository._transition_on"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository._transition_with_ready_children"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository.mark_blocked"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository.mark_failed"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository.mark_failed_with_ready_children"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository.mark_pending_sink"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository.mark_pending_sink_terminal"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository.mark_pending_sink_terminal_many"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository.mark_pending_sink_with_ready_children"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository.mark_terminal"),
        ("src/elspeth/core/landscape/scheduler/dispositions.py", "SchedulerDispositionRepository.mark_terminal_with_ready_children"),
        (
            "src/elspeth/core/landscape/scheduler/dispositions.py",
            "SchedulerDispositionRepository.terminalize_pending_sinks_with_terminal_outcomes",
        ),
        ("src/elspeth/core/landscape/scheduler/fencing.py", "fenced_write"),
        ("src/elspeth/core/landscape/scheduler/group_losses.py", "GroupLossRepository.adopt_group_losses"),
        ("src/elspeth/core/landscape/scheduler/group_losses.py", "GroupLossRepository.stage_escalation_loss"),
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository._candidate_on"),
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository._prepare_candidate"),
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository._rotate_expired_leases"),
        ("src/elspeth/core/landscape/scheduler/payloads.py", "SchedulerPayloads.prepare_rotations"),
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository.claim_pending_sink"),
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository.claim_ready"),
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository.claim_ready_row"),
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository.heartbeat_lease"),
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository.peer_active_leases"),
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository.recover_expired_leases"),
        # Resume's leader verb returning a FAILED item whose token has no
        # outcome to READY (lane ruling 2026-09-26, option A2): it clears the
        # lease columns under the epoch fence and stamps Landscape decision time.
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository.requeue_undecided_failed_work"),
        # Resume's coverage check (QR H2): stamps its value-free resume_refused
        # coordination event with Landscape decision time under the epoch fence.
        ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository.verify_resume_coverage"),
        ("src/elspeth/core/landscape/scheduler/queue.py", "SchedulerQueueRepository.ingest_row_with_initial_claim"),
        ("src/elspeth/core/landscape/scheduler/queue.py", "SchedulerQueueRepository.ingest_quarantine_row_with_pending_sink"),
        ("src/elspeth/core/landscape/scheduler_repository.py", "TokenSchedulerRepository.claim_pending_sink"),
        ("src/elspeth/core/landscape/scheduler_repository.py", "TokenSchedulerRepository.claim_ready"),
        ("src/elspeth/core/landscape/scheduler_repository.py", "TokenSchedulerRepository.heartbeat_lease"),
        ("src/elspeth/core/landscape/scheduler_repository.py", "TokenSchedulerRepository.recover_expired_leases"),
        ("src/elspeth/engine/orchestrator/resume.py", "ResumeCoordinator.resume"),
        # `elspeth abandon` (release/0.8.0): the operator verb reads the seat
        # through seat_holder, judges resumability through
        # check_run_status_resumable, and takes/vacates the seat through
        # acquire_run_leadership / release_seat. Three identities added from
        # the live inventory on this tree, none removed; the digest below is
        # re-derived from the same scan.
        ("src/elspeth/engine/orchestrator/abandon.py", "_resume_verdict"),
        ("src/elspeth/engine/orchestrator/abandon.py", "abandon_leaderless_run"),
        ("src/elspeth/engine/orchestrator/abandon.py", "inspect_leaderless_run"),
    }
)

# This is the external authority API contract, not the discovery allowlist.
# Structural discovery below independently finds any function that compares or
# mutates custody/lease fields, then follows its local callers.  These entries
# merely keep delegation-only facades/protocols visible when their bodies have
# no direct SQL decision.
_REQUIRED_AUTHORITY_PUBLIC_SURFACE = frozenset(
    {
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.acquire_reconciliation_leadership"),
        ("src/elspeth/core/checkpoint/manager.py", "CheckpointManager.delete_checkpoints"),
        ("src/elspeth/core/checkpoint/recovery.py", "check_run_status_resumable"),
        ("src/elspeth/core/landscape/execution/sink_effects.py", "SinkEffectRepository.acquire_lease"),
        ("src/elspeth/core/landscape/execution/sink_effects.py", "SinkEffectRepository.claim_preparation"),
        ("src/elspeth/core/landscape/execution/sink_effects.py", "SinkEffectRepository.heartbeat_lease"),
        ("src/elspeth/core/landscape/execution/sink_effects.py", "SinkEffectRepository.takeover_expired"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.acquire_export_leadership"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.acquire_run_leadership"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.admit_follower"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.seat_holder"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.leader_gone"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.live_leader"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.renew_export_leadership"),
        ("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository.worker_heartbeat"),
        ("src/elspeth/core/landscape/scheduler/fencing.py", "fenced_write"),
        ("src/elspeth/core/landscape/scheduler_repository.py", "TokenSchedulerRepository.claim_pending_sink"),
        ("src/elspeth/core/landscape/scheduler_repository.py", "TokenSchedulerRepository.claim_ready"),
        ("src/elspeth/core/landscape/scheduler_repository.py", "TokenSchedulerRepository.heartbeat_lease"),
        ("src/elspeth/core/landscape/scheduler_repository.py", "TokenSchedulerRepository.recover_expired_leases"),
    }
)


def _assigned_names(node: ast.expr) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.List, ast.Tuple)):
        return {name for item in node.elts for name in _assigned_names(item)}
    return set()


def _identifier_names(node: ast.AST) -> set[str]:
    return {
        candidate.attr if isinstance(candidate, ast.Attribute) else candidate.id
        for candidate in ast.walk(node)
        if isinstance(candidate, (ast.Attribute, ast.Name))
    }


def _mapping_alias_root(name: str, assignments: dict[str, ast.expr]) -> str:
    """Return the shared mapping object name behind a chain of simple aliases."""

    cursor = name
    seen: set[str] = set()
    while cursor not in seen:
        seen.add(cursor)
        value = assignments.get(cursor)
        if not isinstance(value, ast.Name) or value.id not in assignments:
            break
        cursor = value.id
    return cursor


def _scoped_nodes(node: ast.AST) -> tuple[ast.AST, ...]:
    nodes: list[ast.AST] = []

    class Visitor(ast.NodeVisitor):
        def generic_visit(self, candidate: ast.AST) -> None:
            nodes.append(candidate)
            super().generic_visit(candidate)

        def visit_FunctionDef(self, candidate: ast.FunctionDef) -> None:
            nodes.append(candidate)
            if candidate is node:
                super().generic_visit(candidate)

        def visit_AsyncFunctionDef(self, candidate: ast.AsyncFunctionDef) -> None:
            nodes.append(candidate)
            if candidate is node:
                super().generic_visit(candidate)

        def visit_Lambda(self, candidate: ast.Lambda) -> None:
            nodes.append(candidate)

    Visitor().visit(node)
    return tuple(nodes)


def _has_authority_ordering_comparison(
    node: ast.AST,
    imports: Iterable[tuple[str, str]] = (),
) -> bool:
    assignments = _local_assignments(node) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else {}
    assignments.update(
        {
            local: ast.Name(id=origin.rsplit(".", 1)[-1], ctx=ast.Load())
            for local, origin in imports
            if origin.rsplit(".", 1)[-1] in {"ge", "gt", "le", "lt", "text"}
        }
    )

    def comparison_uses_deadline(candidate: ast.Compare) -> bool:
        expressions = (candidate.left, *candidate.comparators)
        return bool(
            set().union(*(_identifier_names(_resolved_expression(expression, assignments)) for expression in expressions))
            & _AUTHORITY_DEADLINES
        )

    return any(
        (
            isinstance(candidate, ast.Compare)
            and any(isinstance(operator, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for operator in candidate.ops)
            and comparison_uses_deadline(candidate)
        )
        or (isinstance(candidate, ast.Call) and _sqlalchemy_ordering_callable(candidate.func, assignments, candidate.args))
        for candidate in _scoped_nodes(node)
    )


def _local_assignments(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, ast.expr]:
    assignments: dict[str, ast.expr] = {}

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, candidate: ast.FunctionDef) -> None:
            if candidate is node:
                for statement in candidate.body:
                    self.visit(statement)

        def visit_AsyncFunctionDef(self, candidate: ast.AsyncFunctionDef) -> None:
            if candidate is node:
                for statement in candidate.body:
                    self.visit(statement)

        def visit_Assign(self, candidate: ast.Assign) -> None:
            for target in candidate.targets:
                if isinstance(target, ast.Name):
                    assignments[target.id] = candidate.value
                elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                    mapping_name = _mapping_alias_root(target.value.id, assignments)
                    target_key = _resolved_mapping_key(target.slice, assignments)
                    if target_key is None:
                        assignments[mapping_name] = ast.Name(id="__unknown_mapping__", ctx=ast.Load())
                        continue
                    existing = _mapping_items(assignments.get(mapping_name, ast.Dict(keys=[], values=[])), assignments)
                    merged = dict(existing or ())
                    merged[target_key] = candidate.value
                    assignments[mapping_name] = ast.Dict(
                        keys=[ast.Constant(key) for key in merged],
                        values=list(merged.values()),
                    )
            self.generic_visit(candidate.value)

        def visit_AnnAssign(self, candidate: ast.AnnAssign) -> None:
            if isinstance(candidate.target, ast.Name) and candidate.value is not None:
                assignments[candidate.target.id] = candidate.value
                self.generic_visit(candidate.value)

        def visit_AugAssign(self, candidate: ast.AugAssign) -> None:
            if isinstance(candidate.op, ast.BitOr) and isinstance(candidate.target, ast.Name):
                mapping_name = _mapping_alias_root(candidate.target.id, assignments)
                existing = _mapping_items(assignments.get(mapping_name, ast.Dict(keys=[], values=[])), assignments)
                incoming = _mapping_items(candidate.value, assignments)
                if existing is not None and incoming is not None:
                    merged = dict(existing)
                    merged.update(incoming)
                    assignments[mapping_name] = ast.Dict(
                        keys=[ast.Constant(key) for key in merged],
                        values=list(merged.values()),
                    )
                else:
                    assignments[mapping_name] = ast.Name(id="__unknown_mapping__", ctx=ast.Load())
            self.generic_visit(candidate.value)

        def visit_Expr(self, candidate: ast.Expr) -> None:
            call = candidate.value
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "update"
                and isinstance(call.func.value, ast.Name)
                and len(call.args) <= 1
            ):
                mapping_name = _mapping_alias_root(call.func.value.id, assignments)
                incoming = _mapping_items(call.args[0], assignments) if call.args else ()
                incoming_items = list(incoming or ())
                if incoming is not None:
                    for keyword in call.keywords:
                        if keyword.arg is not None:
                            incoming_items.append((keyword.arg, keyword.value))
                        else:
                            expanded = _mapping_items(keyword.value, assignments)
                            if expanded is None:
                                incoming = None
                                break
                            incoming_items.extend(expanded)
                existing = _mapping_items(assignments.get(mapping_name, ast.Dict(keys=[], values=[])), assignments)
                if incoming is not None and existing is not None:
                    merged = dict(existing)
                    merged.update(incoming_items)
                    assignments[mapping_name] = ast.Dict(
                        keys=[ast.Constant(key) for key in merged],
                        values=list(merged.values()),
                    )
            elif (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "setdefault"
                and isinstance(call.func.value, ast.Name)
                and len(call.args) in {1, 2}
                and not call.keywords
            ):
                mapping_name = _mapping_alias_root(call.func.value.id, assignments)
                key = _resolved_mapping_key(call.args[0], assignments)
                value = call.args[1] if len(call.args) == 2 else ast.Constant(None)
                existing = _mapping_items(assignments.get(mapping_name, ast.Dict(keys=[], values=[])), assignments)
                if key is not None and existing is not None:
                    merged = dict(existing)
                    merged.setdefault(key, value)
                    assignments[mapping_name] = ast.Dict(
                        keys=[ast.Constant(item_key) for item_key in merged],
                        values=list(merged.values()),
                    )
                else:
                    assignments[mapping_name] = ast.Name(id="__unknown_mapping__", ctx=ast.Load())
            self.generic_visit(candidate)

    Visitor().visit(node)
    return assignments


def _mapping_items(
    node: ast.expr,
    assignments: dict[str, ast.expr],
    *,
    seen: frozenset[str] = frozenset(),
) -> tuple[tuple[str, ast.expr], ...] | None:
    if isinstance(node, ast.Name) and node.id not in seen:
        value = assignments.get(node.id)
        if value is not None:
            return _mapping_items(value, assignments, seen=seen | {node.id})
        return None
    if isinstance(node, ast.Dict):
        items: list[tuple[str, ast.expr]] = []
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                nested = _mapping_items(value, assignments, seen=seen)
                if nested is None:
                    return None
                items.extend(nested)
                continue
            resolved_key = _resolved_mapping_key(key, assignments)
            if resolved_key is None:
                return None
            items.append((resolved_key, value))
        return tuple(items)
    if isinstance(node, ast.Call) and _terminal_name(node.func) == "dict":
        if node.args:
            return None
        items = []
        for keyword in node.keywords:
            if keyword.arg is not None:
                items.append((keyword.arg, keyword.value))
                continue
            nested = _mapping_items(keyword.value, assignments, seen=seen)
            if nested is None:
                return None
            items.extend(nested)
        return tuple(items)
    return None


def _deadline_values(call: ast.Call, assignments: dict[str, ast.expr]) -> tuple[ast.expr, ...]:
    values = [keyword.value for keyword in call.keywords if keyword.arg in _AUTHORITY_DEADLINES]
    for argument in call.args:
        items = _mapping_items(argument, assignments)
        if items is not None:
            values.extend(value for key, value in items if key in _AUTHORITY_DEADLINES)
    for keyword in call.keywords:
        if keyword.arg is None:
            items = _mapping_items(keyword.value, assignments)
            if items is not None:
                values.extend(value for key, value in items if key in _AUTHORITY_DEADLINES)
    return tuple(values)


def _targets_authority_table(node: ast.AST, assignments: dict[str, ast.expr] | None = None) -> bool:
    bindings = assignments or {}
    return any(
        isinstance(candidate, ast.Call)
        and _resolved_terminal(candidate.func, bindings) in {"insert", "update"}
        and candidate.args
        and _terminal_name(_resolved_expression(candidate.args[0], bindings)) in _AUTHORITY_TABLE_NAMES
        for candidate in ast.walk(node)
    )


def _references_authority_table(node: ast.expr, assignments: dict[str, ast.expr], imports: dict[str, str]) -> bool:
    for candidate in ast.walk(_resolved_expression(node, assignments)):
        if not isinstance(candidate, ast.expr):
            continue
        resolved = _normalized_callable(candidate, assignments)
        chain = _attribute_chain(resolved)
        if chain is None:
            continue
        head, *tail = chain.split(".")
        origin = ".".join((imports.get(head, head), *tail))
        if origin in _AUTHORITY_TABLE_NAMES or any(
            origin == f"elspeth.core.landscape.schema.{table}" or origin.startswith(f"elspeth.core.landscape.schema.{table}.")
            for table in _AUTHORITY_TABLE_NAMES
        ):
            return True
    return False


def _resolved_expression(node: ast.expr, assignments: dict[str, ast.expr], *, seen: frozenset[str] = frozenset()) -> ast.expr:
    if isinstance(node, ast.Name) and node.id not in seen and node.id in assignments:
        return _resolved_expression(assignments[node.id], assignments, seen=seen | {node.id})
    return node


def _resolved_mapping_key(node: ast.expr, assignments: dict[str, ast.expr]) -> str | None:
    resolved = _resolved_expression(node, assignments)
    if isinstance(resolved, ast.Constant) and isinstance(resolved.value, str):
        return resolved.value
    if isinstance(resolved, ast.BinOp) and isinstance(resolved.op, ast.Add):
        left = _resolved_mapping_key(resolved.left, assignments)
        right = _resolved_mapping_key(resolved.right, assignments)
        return left + right if left is not None and right is not None else None
    if isinstance(resolved, ast.Attribute):
        return resolved.attr
    return None


def _normalized_callable(
    node: ast.expr,
    assignments: dict[str, ast.expr],
    *,
    seen: frozenset[str] = frozenset(),
) -> ast.expr:
    if isinstance(node, ast.Name) and node.id not in seen and node.id in assignments:
        return _normalized_callable(assignments[node.id], assignments, seen=seen | {node.id})
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in assignments:
        receiver = node.value
        receiver_seen: set[str] = set()
        while receiver.id not in receiver_seen and isinstance(assignments.get(receiver.id), ast.Name):
            receiver_seen.add(receiver.id)
            receiver = assignments[receiver.id]
        if receiver is not node.value:
            return ast.Attribute(value=receiver, attr=node.attr, ctx=ast.Load())
    if isinstance(node, ast.Subscript):
        key = _resolved_mapping_key(node.slice, assignments)
        container = _resolved_expression(node.value, assignments)
        if key is not None and isinstance(container, ast.Dict):
            items = _mapping_items(container, assignments)
            if items is not None and key in dict(items):
                return _normalized_callable(dict(items)[key], assignments, seen=seen)
        if key is not None and isinstance(container, ast.Call) and _terminal_name(container.func) == "vars" and container.args:
            return ast.Attribute(value=container.args[0], attr=key, ctx=ast.Load())
    if isinstance(node, ast.Call) and _terminal_name(node.func) in {"getattr", "__getattribute__"}:
        method_getattribute = isinstance(node.func, ast.Attribute) and node.func.attr == "__getattribute__"
        receiver = node.func.value if method_getattribute else node.args[0] if node.args else None
        key_node = node.args[0] if method_getattribute and node.args else node.args[1] if len(node.args) >= 2 else None
        attribute = _resolved_mapping_key(key_node, assignments) if key_node is not None else None
        if receiver is not None and attribute is not None:
            return ast.Attribute(value=receiver, attr=attribute, ctx=ast.Load())
    if isinstance(node, ast.Call) and _terminal_name(_normalized_callable(node.func, assignments, seen=seen)) == "partial" and node.args:
        return _normalized_callable(node.args[0], assignments, seen=seen)
    return node


def _bound_callable_arguments(node: ast.expr, assignments: dict[str, ast.expr]) -> tuple[ast.expr, ...]:
    resolved = _resolved_expression(node, assignments)
    if isinstance(resolved, ast.Call) and _terminal_name(_normalized_callable(resolved.func, assignments)) == "partial" and resolved.args:
        return (*_bound_callable_arguments(resolved.args[0], assignments), *resolved.args[1:])
    return ()


def _sqlalchemy_ordering_callable(
    node: ast.expr,
    assignments: dict[str, ast.expr],
    arguments: Sequence[ast.expr] = (),
) -> bool:
    def is_deadline(receiver: ast.expr) -> bool:
        return bool(_identifier_names(_resolved_expression(receiver, assignments)) & _AUTHORITY_DEADLINES)

    resolved = _normalized_callable(node, assignments)
    all_arguments = (*_bound_callable_arguments(node, assignments), *arguments)
    if isinstance(resolved, ast.Attribute) and resolved.attr in {"__ge__", "__gt__", "__le__", "__lt__", "between"}:
        return is_deadline(resolved.value)
    if (
        isinstance(resolved, ast.Attribute)
        and _attribute_chain(resolved) in {"operator.ge", "operator.gt", "operator.le", "operator.lt"}
        and all_arguments
    ):
        return is_deadline(all_arguments[0])
    if isinstance(resolved, ast.Call):
        factory = _normalized_callable(resolved.func, assignments)
        return (
            isinstance(factory, ast.Attribute)
            and factory.attr == "op"
            and is_deadline(factory.value)
            and len(resolved.args) == 1
            and isinstance(resolved.args[0], ast.Constant)
            and resolved.args[0].value in {"<", "<=", ">", ">="}
        )
    return False


def _static_sql_text(node: ast.expr, assignments: dict[str, ast.expr]) -> str | None:
    resolved = _resolved_expression(node, assignments)
    if isinstance(resolved, ast.Constant) and isinstance(resolved.value, str):
        return resolved.value
    if isinstance(resolved, ast.JoinedStr):
        rendered: list[str] = []
        for part in resolved.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                rendered.append(part.value)
            elif isinstance(part, ast.FormattedValue):
                formatted = _resolved_expression(part.value, assignments)
                if isinstance(formatted, ast.Constant) and isinstance(formatted.value, str):
                    rendered.append(formatted.value)
                else:
                    rendered.append(ast.unparse(part.value))
        return "".join(rendered)
    if isinstance(resolved, ast.BinOp) and isinstance(resolved.op, ast.Add):
        left = _static_sql_text(resolved.left, assignments)
        right = _static_sql_text(resolved.right, assignments)
        return left + right if left is not None and right is not None else None
    if isinstance(resolved, ast.Call) and (_terminal_name(resolved.func) or "").endswith("text") and len(resolved.args) == 1:
        return _static_sql_text(resolved.args[0], assignments)
    if (
        isinstance(resolved, ast.Call)
        and isinstance(resolved.func, ast.Attribute)
        and resolved.func.attr == "join"
        and len(resolved.args) == 1
        and isinstance(resolved.args[0], (ast.List, ast.Tuple))
    ):
        separator = _static_sql_text(resolved.func.value, assignments)
        parts = [_static_sql_text(item, assignments) for item in resolved.args[0].elts]
        if separator is not None and all(part is not None for part in parts):
            return separator.join(part for part in parts if part is not None)
    return None


def _sql_code_only(statement: str) -> str:
    """Remove SQL literals/comments before recognizing authority syntax."""

    return re.sub(
        r"'(?:''|[^'])*'|--[^\n]*|/\*.*?\*/",
        " ",
        statement,
        flags=re.DOTALL,
    )


def _resolved_terminal(node: ast.expr, assignments: dict[str, ast.expr]) -> str | None:
    return _terminal_name(_normalized_callable(node, assignments))


def _raw_sql_deadline_mutation(node: ast.Call, assignments: dict[str, ast.expr] | None = None) -> bool:
    bindings = assignments or {}
    terminal = _resolved_terminal(node.func, bindings)
    if terminal not in {"exec_driver_sql", "execute"} or not node.args:
        return False
    statement_node = _resolved_expression(node.args[0], bindings)
    statement = _static_sql_text(statement_node, bindings)
    if statement is None:
        return False
    rendered = _sql_code_only(statement).lower()
    dynamic_interpolation = isinstance(statement_node, ast.JoinedStr) and any(
        isinstance(part, ast.FormattedValue)
        and not (isinstance((resolved := _resolved_expression(part.value, bindings)), ast.Constant) and isinstance(resolved.value, str))
        for part in statement_node.values
    )
    authority_table = any(table.removesuffix("_table") in rendered for table in _AUTHORITY_TABLE_NAMES)
    write_mutation = bool(re.search(r"\b(?:insert|merge|replace|update|upsert)\b", rendered))
    deadline_decision = authority_table and (
        bool(re.search(r"\bdelete\b", rendered)) or bool(re.search(r"\bselect\b.*\bwhere\b", rendered, flags=re.DOTALL))
    )
    return (write_mutation or deadline_decision) and (
        any(deadline in rendered for deadline in _AUTHORITY_DEADLINES) or (dynamic_interpolation and authority_table)
    )


def _raw_sql_database_clock(node: ast.Call, assignments: dict[str, ast.expr]) -> bool:
    if not node.args:
        return False
    statement = _static_sql_text(node.args[0], assignments)
    return statement is not None and bool(re.search(r"\b(?:current_timestamp|transaction_timestamp)\b", _sql_code_only(statement).lower()))


def _is_sqlalchemy_statement_expression(
    node: ast.expr,
    assignments: dict[str, ast.expr],
    imports: dict[str, str],
    parameters: set[str],
    binding_scopes: Sequence[dict[str, list[ast.AST]]],
    path: str,
) -> bool:
    cursor = _resolved_expression(node, assignments)
    while isinstance(cursor, ast.Call) and isinstance(cursor.func, ast.Attribute) and isinstance(cursor.func.value, ast.Call):
        cursor = cursor.func.value
    if not isinstance(cursor, ast.Call):
        return False
    constructor = _normalized_callable(cursor.func, assignments)
    if not _reference_bindings_are_proven(cursor.func, assignments, imports, binding_scopes, path):
        return False
    chain = _attribute_chain(constructor)
    if chain is None:
        return False
    head, *tail = chain.split(".")
    if head in parameters or any(chain == name or chain.startswith(f"{name}.") for name in assignments):
        return False
    origin = ".".join((imports.get(head, head), *tail))
    if len(tail) == 1 and tail[0] in {"delete", "insert", "update"} and imports.get(head, "").startswith("elspeth.core.landscape.schema."):
        return True
    return origin in {
        "sqlalchemy.delete",
        "sqlalchemy.insert",
        "sqlalchemy.select",
        "sqlalchemy.update",
        "sqlalchemy.dialects.sqlite.insert",
        "sqlalchemy.dialects.postgresql.insert",
    } or (head not in imports and chain in {"delete", "insert", "select", "update"})


def _has_authority_deadline_write(
    node: ast.AST,
    imports: Iterable[tuple[str, str]] = (),
) -> bool:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    assignments = _local_assignments(node)
    assignments.update(
        {
            local: ast.Name(id=origin.rsplit(".", 1)[-1], ctx=ast.Load())
            for local, origin in imports
            if origin.rsplit(".", 1)[-1] in {"ge", "gt", "le", "lt", "text"}
        }
    )
    for candidate in _scoped_nodes(node):
        if not isinstance(candidate, ast.Call):
            continue
        if _raw_sql_deadline_mutation(candidate, assignments):
            return True
        if _resolved_terminal(candidate.func, assignments) in {"exec_driver_sql", "execute"} and candidate.args:
            statement = _static_sql_text(candidate.args[0], assignments)
            if statement is None and any(
                _name_has_clock_marker(name)
                for argument in (*candidate.args[1:], *(keyword.value for keyword in candidate.keywords))
                for name in _identifier_names(argument)
            ):
                return True
        if _terminal_name(candidate.func) != "values":
            continue
        if _deadline_values(candidate, assignments):
            return True
        unresolved_mapping = any(_mapping_items(argument, assignments) is None for argument in candidate.args) or any(
            keyword.arg is None and _mapping_items(keyword.value, assignments) is None for keyword in candidate.keywords
        )
        if unresolved_mapping and _targets_authority_table(candidate, assignments):
            return True
    return False


def _is_direct_authority_boundary(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    imports: Iterable[tuple[str, str]] = (),
) -> bool:
    """Recognize authority by what it decides/writes, never by its name."""

    return _has_authority_ordering_comparison(node, imports) or _has_authority_deadline_write(node, imports)


def _function_records(sources: dict[str, str]) -> tuple[_FunctionRecord, ...]:
    records: list[_FunctionRecord] = []
    for path, source in sorted(sources.items()):
        tree = ast.parse(source, filename=path)
        imports: dict[str, str] = {}
        for candidate in ast.walk(tree):
            if isinstance(candidate, ast.Import):
                for alias in candidate.names:
                    imports[alias.asname or alias.name.split(".")[0]] = alias.name
            elif isinstance(candidate, ast.ImportFrom):
                imported_module = _relative_import_module(path, candidate)
                for alias in candidate.names:
                    imports[alias.asname or alias.name] = f"{imported_module}.{alias.name}"
        object_types: dict[str, str] = {}
        for candidate in ast.walk(tree):
            if not isinstance(candidate, ast.Assign) or not isinstance(candidate.value, ast.Call):
                continue
            object_type: str | None = None
            if isinstance(candidate.value.func, ast.Name) and candidate.value.func.id in imports:
                object_type = imports[candidate.value.func.id]
            elif (
                _terminal_name(candidate.value.func) == "import_module"
                and candidate.value.args
                and isinstance(candidate.value.args[0], ast.Constant)
                and isinstance(candidate.value.args[0].value, str)
            ):
                object_type = candidate.value.args[0].value
            if object_type is not None:
                for target in candidate.targets:
                    if isinstance(target, ast.Name):
                        object_types[target.id] = object_type
        module = _module_name(path)
        local_classes = {candidate.name for candidate in tree.body if isinstance(candidate, ast.ClassDef)}
        if module is not None:
            for candidate in ast.walk(tree):
                if (
                    isinstance(candidate, ast.Assign)
                    and isinstance(candidate.value, ast.Call)
                    and isinstance(candidate.value.func, ast.Name)
                    and candidate.value.func.id in local_classes
                ):
                    for target in candidate.targets:
                        if isinstance(target, ast.Name):
                            object_types[target.id] = f"{module}.{candidate.value.func.id}"
        callable_aliases: dict[str, str] = {}
        module_assignments = [candidate for candidate in tree.body if isinstance(candidate, (ast.Assign, ast.AnnAssign))]

        def callable_reference(
            value: ast.expr,
            source_imports: dict[str, str] = imports,
            source_aliases: dict[str, str] = callable_aliases,
        ) -> str | None:
            if (
                isinstance(value, ast.Attribute)
                and isinstance(value.value, ast.Call)
                and callable_reference(value.value.func) == "importlib.import_module"
                and value.value.args
                and isinstance(value.value.args[0], ast.Constant)
                and isinstance(value.value.args[0].value, str)
            ):
                return f"{value.value.args[0].value}.{value.attr}"
            chain = _attribute_chain(value)
            if chain is not None:
                head, *tail = chain.split(".")
                origin = source_imports.get(head) or source_aliases.get(head)
                if origin is not None:
                    return ".".join((origin, *tail))
            if isinstance(value, ast.Call) and value.args:
                called = callable_reference(value.func)
                if called == "functools.partial":
                    return callable_reference(value.args[0])
                if (
                    _terminal_name(value.func) == "getattr"
                    and len(value.args) >= 2
                    and isinstance(value.args[1], ast.Constant)
                    and isinstance(value.args[1].value, str)
                ):
                    receiver = callable_reference(value.args[0])
                    if receiver is not None:
                        return f"{receiver}.{value.args[1].value}"
            return None

        changed = True
        while changed:
            changed = False
            for candidate in module_assignments:
                targets = candidate.targets if isinstance(candidate, ast.Assign) else (candidate.target,)
                value = candidate.value
                if value is None or (reference := callable_reference(value)) is None:
                    continue
                for target in targets:
                    if isinstance(target, ast.Name) and callable_aliases.get(target.id) != reference:
                        callable_aliases[target.id] = reference
                        changed = True

        instance_callable_aliases: dict[tuple[str, str], str] = {}
        for class_node in (candidate for candidate in tree.body if isinstance(candidate, ast.ClassDef)):
            class_assignments: dict[str, ast.expr] = {}
            for method in class_node.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    class_assignments.update(_local_assignments(method))
            for candidate in ast.walk(class_node):
                targets: tuple[ast.expr, ...] = ()
                value: ast.expr | None = None
                if isinstance(candidate, ast.Assign):
                    targets = tuple(candidate.targets)
                    value = candidate.value
                elif isinstance(candidate, ast.AnnAssign):
                    targets = (candidate.target,)
                    value = candidate.value
                elif (
                    isinstance(candidate, ast.Call)
                    and _terminal_name(candidate.func) in {"setattr", "__setattr__"}
                    and len(candidate.args) >= 3
                    and isinstance(candidate.args[0], ast.Name)
                    and candidate.args[0].id == "self"
                ):
                    attribute = _resolved_mapping_key(candidate.args[1], class_assignments)
                    if attribute is None:
                        continue
                    targets = (ast.Attribute(value=ast.Name(id="self", ctx=ast.Load()), attr=attribute, ctx=ast.Store()),)
                    value = candidate.args[2]
                if value is None or (reference := callable_reference(value)) is None:
                    continue
                for target in targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Attribute)
                        and isinstance(target.value.value, ast.Name)
                        and target.value.value.id == "self"
                        and target.value.attr == "__dict__"
                        and (attribute := _resolved_mapping_key(target.slice, class_assignments)) is not None
                    ):
                        target = ast.Attribute(value=ast.Name(id="self", ctx=ast.Load()), attr=attribute, ctx=ast.Store())
                    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                        instance_callable_aliases[(class_node.name, target.attr)] = reference

        class Visitor(ast.NodeVisitor):
            def __init__(
                self,
                source_path: str,
                source_imports: dict[str, str],
                source_object_types: dict[str, str],
                source_callable_aliases: dict[str, str],
                source_instance_callable_aliases: dict[tuple[str, str], str],
                source_module: str | None,
                source_local_classes: set[str],
            ) -> None:
                self.source_path = source_path
                self.source_imports = source_imports
                self.source_object_types = source_object_types
                self.source_callable_aliases = source_callable_aliases
                self.source_instance_callable_aliases = source_instance_callable_aliases
                self.source_module = source_module
                self.source_local_classes = source_local_classes
                self.stack: list[str] = []

            def qualified_call(self, node: ast.expr) -> str | None:
                chain = _attribute_chain(node)
                if chain is None:
                    return None
                head, *tail = chain.split(".")
                imported = self.source_imports.get(head) or self.source_object_types.get(head) or self.source_callable_aliases.get(head)
                if imported is not None:
                    return ".".join((imported, *(tail or (["__call__"] if head in self.source_object_types else []))))
                if self.source_module is None:
                    return None
                if head == "self" and len(self.stack) > 1:
                    instance_origin = self.source_instance_callable_aliases.get((self.stack[0], tail[0])) if tail else None
                    if instance_origin is not None:
                        return ".".join((instance_origin, *tail[1:]))
                    return ".".join((self.source_module, *self.stack[:-1], *tail))
                if head in self.source_local_classes or not tail:
                    return ".".join((self.source_module, head, *tail))
                return None

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                self.stack.append(node.name)
                self.generic_visit(node)
                self.stack.pop()

            def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                self.stack.append(node.name)
                symbol = ".".join(self.stack)
                called = frozenset(
                    name
                    for candidate in ast.walk(node)
                    if isinstance(candidate, ast.Call)
                    if (name := _terminal_name(candidate.func)) is not None
                )
                assignments = _local_assignments(node)
                qualified = frozenset(
                    reference
                    for candidate in ast.walk(node)
                    if isinstance(candidate, ast.Call)
                    if (
                        reference := self.qualified_call(
                            assignments.get(candidate.func.id, candidate.func) if isinstance(candidate.func, ast.Name) else candidate.func
                        )
                    )
                    is not None
                )
                # A caller-owned durability wrapper may invoke a bound
                # transaction factory. Retain the underlying authority edge.
                qualified |= frozenset(
                    reference
                    for candidate in ast.walk(node)
                    if isinstance(candidate, ast.Call)
                    and candidate.args
                    and self.qualified_call(candidate.func) == "functools.partial"
                    and (reference := self.qualified_call(candidate.args[0])) is not None
                )
                returned_names: set[str] = set()
                returned_qualified: set[str] = set()

                def collect_returned(expression: ast.AST, seen: frozenset[str] = frozenset()) -> None:
                    if isinstance(expression, ast.Name) and expression.id not in seen and expression.id in assignments:
                        collect_returned(assignments[expression.id], seen | {expression.id})
                    if isinstance(expression, ast.expr):
                        reference = self.qualified_call(expression)
                        if reference is not None:
                            returned_qualified.add(reference)
                    if isinstance(expression, ast.Call):
                        if isinstance(expression.func, ast.Name) and expression.func.id in assignments:
                            collect_returned(assignments[expression.func.id], seen | {expression.func.id})
                        terminal = _terminal_name(expression.func)
                        if terminal is not None:
                            returned_names.add(terminal)
                        called_reference = self.qualified_call(expression.func)
                        if called_reference is not None:
                            returned_qualified.add(called_reference)
                    for child in ast.iter_child_nodes(expression):
                        collect_returned(child, seen)

                class ReturnVisitor(ast.NodeVisitor):
                    def visit_FunctionDef(self, candidate: ast.FunctionDef) -> None:
                        if candidate is node:
                            self.generic_visit(candidate)

                    def visit_AsyncFunctionDef(self, candidate: ast.AsyncFunctionDef) -> None:
                        if candidate is node:
                            self.generic_visit(candidate)

                    def visit_Return(self, candidate: ast.Return) -> None:
                        if candidate.value is not None:
                            collect_returned(candidate.value)

                ReturnVisitor().visit(node)
                records.append(
                    _FunctionRecord(
                        self.source_path,
                        symbol,
                        node,
                        called,
                        qualified,
                        frozenset(returned_names),
                        frozenset(returned_qualified),
                        frozenset(self.source_imports.items()),
                    )
                )
                self.generic_visit(node)
                self.stack.pop()

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self._visit_function(node)

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self._visit_function(node)

        Visitor(path, imports, object_types, callable_aliases, instance_callable_aliases, module, local_classes).visit(tree)
    return tuple(records)


def _module_name(path: str) -> str | None:
    if not path.startswith("src/") or not path.endswith(".py"):
        return None
    module = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
    return module.removesuffix(".__init__")


def _missing_required_boundaries(sources: dict[str, str]) -> frozenset[tuple[str, str]]:
    actual = {(record.path, record.symbol) for record in _function_records(sources)}
    required_in_scope = {identity for identity in _REQUIRED_AUTHORITY_PUBLIC_SURFACE if identity[0] in sources}
    return frozenset(required_in_scope - actual)


def _discover_authority_boundaries(sources: dict[str, str]) -> tuple[ClockBoundary, ...]:
    records = _function_records(sources)
    record_identities = {(record.path, record.symbol) for record in records}
    identities = {
        (record.path, record.symbol)
        for record in records
        if (not record.path.startswith("src/") or record.path.startswith(_AUTHORITY_SCOPE_PREFIXES))
        and _is_direct_authority_boundary(record.node, record.imports)
    }
    identities.update(identity for identity in _REQUIRED_AUTHORITY_PUBLIC_SURFACE if identity in record_identities)

    # Pull in delegation-only wrappers from authority implementation scopes.
    # The seed names come from structural evidence/public API, not an allowed
    # verb list, so a newly named wrapper cannot hide a decision.
    changed = True
    while changed:
        changed = False
        authority_references = {f"{module}.{symbol}" for path, symbol in identities if (module := _module_name(path)) is not None}
        for record in records:
            identity = (record.path, record.symbol)
            if identity in identities or not record.path.startswith(_AUTHORITY_SCOPE_PREFIXES):
                continue
            if record.called_qualified & authority_references:
                identities.add(identity)
                changed = True

    return tuple(
        ClockBoundary(path, symbol, hashlib.sha256(f"{path}:{symbol}".encode()).hexdigest()[:16]) for path, symbol in sorted(identities)
    )


def _record_returns_inline_database_clock(record: _FunctionRecord) -> bool:
    for returned in _record_return_values(record):
        for call in (child for child in _reachable_expression_nodes(returned) if isinstance(child, ast.Call)):
            if (
                isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "func"
                and call.func.attr in {"current_timestamp", "transaction_timestamp"}
                and not call.args
                and not call.keywords
                and dict(record.imports).get("func") in {None, "sqlalchemy.func"}
                and not any(
                    parameter.arg == "func"
                    for parameter in (*record.node.args.posonlyargs, *record.node.args.args, *record.node.args.kwonlyargs)
                )
            ) or (
                _terminal_name(call.func) == "read_landscape_transaction_time"
                and (dict(record.imports).get("read_landscape_transaction_time") or "").startswith("elspeth.core.landscape.")
            ):
                return True
    return False


def _function_return_values(function: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[ast.expr, ...]:
    returned: list[ast.expr] = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            if node is function:
                self.generic_visit(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            if node is function:
                self.generic_visit(node)

        def visit_Return(self, node: ast.Return) -> None:
            if node.value is not None:
                returned.append(node.value)

    Visitor().visit(function)
    return tuple(returned)


def _record_return_values(record: _FunctionRecord) -> tuple[ast.expr, ...]:
    return _function_return_values(record.node)


def _reachable_expression_nodes(node: ast.AST) -> Iterable[ast.AST]:
    yield node
    if isinstance(node, ast.IfExp) and isinstance(node.test, ast.Constant):
        yield from _reachable_expression_nodes(node.body if node.test.value else node.orelse)
        return
    for child in ast.iter_child_nodes(node):
        yield from _reachable_expression_nodes(child)


def _lexical_binding_sites(scope: ast.AST) -> dict[str, list[ast.AST]]:
    """Collect every binding in this scope, including definitions in branches."""
    bindings: dict[str, list[ast.AST]] = {}
    assignment_scope = (
        ast.FunctionDef(
            name="<module>",
            args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
            body=scope.body,
            decorator_list=[],
        )
        if isinstance(scope, ast.Module)
        else scope
    )
    assignments = _local_assignments(assignment_scope) if isinstance(assignment_scope, (ast.FunctionDef, ast.AsyncFunctionDef)) else {}
    # Mapping-value analysis folds subscript writes into a synthetic dict;
    # retain namespace alias origins separately so that folding cannot erase
    # ``namespace = globals(); namespace['dependency'] = replacement``.
    namespace_aliases: set[str] = set()
    changed = True
    while changed:
        changed = False
        for candidate in _scoped_nodes(scope):
            targets = (
                candidate.targets
                if isinstance(candidate, ast.Assign)
                else (candidate.target,)
                if isinstance(candidate, ast.AnnAssign)
                else ()
            )
            value = candidate.value if isinstance(candidate, (ast.Assign, ast.AnnAssign)) else None
            if (
                isinstance(value, ast.Call)
                and _resolved_terminal(value.func, assignments) in {"globals", "locals", "vars"}
                and not value.args
            ) or (isinstance(value, ast.Name) and value.id in namespace_aliases):
                for target in targets:
                    if isinstance(target, ast.Name) and target.id not in namespace_aliases:
                        namespace_aliases.add(target.id)
                        changed = True

    class BindingVisitor(ast.NodeVisitor):
        def bind(self, name: str, node: ast.AST) -> None:
            bindings.setdefault(name, []).append(node)

        def visit_Name(self, node: ast.Name) -> None:
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                self.bind(node.id, node)

        def mutation(self, receiver: ast.expr, key: ast.expr | None, node: ast.AST) -> None:
            if isinstance(receiver, ast.Name) and receiver.id in namespace_aliases:
                self.bind((_resolved_mapping_key(key, assignments) or "*") if key is not None else "*", node)
                return
            resolved = _normalized_callable(receiver, assignments)
            if isinstance(resolved, ast.Call) and _resolved_terminal(resolved.func, assignments) in {"globals", "locals", "vars"}:
                if resolved.args:
                    self.mutation(resolved.args[0], None, node)
                else:
                    self.bind((_resolved_mapping_key(key, assignments) or "*") if key is not None else "*", node)
                return
            chain = _attribute_chain(resolved)
            if chain is not None:
                self.bind(chain.split(".", 1)[0], node)
            elif "sys.modules" in ast.unparse(resolved) or "__name__" in ast.unparse(resolved):
                self.bind((_resolved_mapping_key(key, assignments) or "*") if key is not None else "*", node)

        def visit_Attribute(self, node: ast.Attribute) -> None:
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                self.mutation(node.value, ast.Constant(node.attr), node)
            self.generic_visit(node)

        def visit_Subscript(self, node: ast.Subscript) -> None:
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                self.mutation(node.value, node.slice, node)
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            function = _normalized_callable(node.func, assignments)
            terminal = _terminal_name(function)
            if terminal in {"exec", "eval"}:
                self.bind("*", node)
            elif terminal in {"setattr", "delattr", "setitem", "delitem"} and len(node.args) >= 2:
                self.mutation(node.args[0], node.args[1], node)
            elif isinstance(function, ast.Attribute) and terminal in {"__setitem__", "__delitem__"} and node.args:
                self.mutation(function.value, node.args[0], node)
            elif isinstance(function, ast.Attribute) and terminal == "update":
                if node.args:
                    for argument in node.args:
                        items = _mapping_items(argument, assignments)
                        if items is None:
                            self.mutation(function.value, None, node)
                        else:
                            for key, _value in items:
                                self.mutation(function.value, ast.Constant(key), node)
                for keyword in node.keywords:
                    self.mutation(function.value, ast.Constant(keyword.arg) if keyword.arg is not None else None, node)
            self.generic_visit(node)

        def visit_arg(self, node: ast.arg) -> None:
            self.bind(node.arg, node)
            self.generic_visit(node)

        def definition_expressions(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            for expression in (*node.decorator_list, *node.args.defaults, *(value for value in node.args.kw_defaults if value is not None)):
                self.visit(expression)

        def visit_Import(self, node: ast.Import) -> None:
            for alias in node.names:
                self.bind(alias.asname or alias.name.split(".")[0], node)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            for alias in node.names:
                self.bind(alias.asname or alias.name, node)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            if node is scope:
                self.generic_visit(node)
            else:
                self.bind(node.name, node)
                self.definition_expressions(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            if node is scope:
                self.generic_visit(node)
            else:
                self.bind(node.name, node)
                self.definition_expressions(node)

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.bind(node.name, node)
            for expression in (*node.decorator_list, *node.bases, *(keyword.value for keyword in node.keywords)):
                self.visit(expression)

        def visit_Lambda(self, node: ast.Lambda) -> None:
            for expression in (*node.args.defaults, *(value for value in node.args.kw_defaults if value is not None)):
                self.visit(expression)

        def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
            if node.name is not None:
                self.bind(node.name, node)
            self.generic_visit(node)

        def visit_MatchAs(self, node: ast.MatchAs) -> None:
            if node.name is not None:
                self.bind(node.name, node)
            self.generic_visit(node)

        def visit_MatchStar(self, node: ast.MatchStar) -> None:
            if node.name is not None:
                self.bind(node.name, node)

        def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
            if node.rest is not None:
                self.bind(node.rest, node)
            self.generic_visit(node)

    BindingVisitor().visit(scope)
    return bindings


def _reference_bindings_are_proven(
    reference: ast.expr,
    assignments: dict[str, ast.expr],
    imports: dict[str, str],
    scopes: Sequence[dict[str, list[ast.AST]]],
    path: str,
    *,
    seen: frozenset[str] = frozenset(),
) -> bool:
    chain = _attribute_chain(reference)
    if chain is None:
        return False
    head = chain.split(".", 1)[0]
    if head in seen or any("*" in scope for scope in scopes):
        return False
    sites = next((scope[head] for scope in reversed(scopes) if head in scope), [])
    if not sites:
        return head not in imports
    if len(sites) != 1:
        return False
    site = sites[0]
    if isinstance(site, ast.ImportFrom):
        origins = {f"{_relative_import_module(path, site)}.{alias.name}" for alias in site.names if (alias.asname or alias.name) == head}
        return origins == {imports.get(head)}
    if isinstance(site, ast.Import):
        origins = {alias.name for alias in site.names if (alias.asname or alias.name.split(".")[0]) == head}
        return origins == {imports.get(head)}
    if isinstance(site, ast.Name) and isinstance(site.ctx, ast.Store) and head in assignments:
        return _reference_bindings_are_proven(assignments[head], assignments, imports, scopes, path, seen=seen | {head})
    return False


def _connection_context_identities(records: tuple[_FunctionRecord, ...], sources: dict[str, str]) -> set[tuple[str, str]]:
    """Prove context generators yield their transaction connection, plus relays.

    A connection's construction is not an unresolved timestamp.  The proof
    follows owned ``begin_write`` contexts and exact return relays; an
    annotation or a function name alone cannot establish it.
    """
    proven: set[tuple[str, str]] = set()
    module_bindings = {path: _lexical_binding_sites(ast.parse(source, filename=path)) for path, source in sources.items()}
    local_bindings = {id(record.node): _lexical_binding_sites(record.node) for record in records}

    def has_unique_module_binding(record: _FunctionRecord, name: str, *, imported: bool) -> bool:
        if "*" in module_bindings[record.path]:
            return False
        sites = module_bindings[record.path].get(name, [])
        if len(sites) != 1:
            return False
        if not imported:
            return isinstance(sites[0], (ast.FunctionDef, ast.AsyncFunctionDef))
        site = sites[0]
        if not isinstance(site, ast.ImportFrom):
            return False
        origins = {
            f"{_relative_import_module(record.path, site)}.{alias.name}" for alias in site.names if (alias.asname or alias.name) == name
        }
        return origins == {dict(record.imports).get(name)}

    for record in records:
        if not has_unique_module_binding(record, record.symbol, imported=False):
            continue
        imports = dict(record.imports)
        nodes = _scoped_nodes(record.node)
        yields = [node for node in nodes if isinstance(node, (ast.Yield, ast.YieldFrom))]
        if len(yields) != 1 or not isinstance(yields[0], ast.Yield) or not isinstance(yields[0].value, ast.Name):
            continue
        if _function_return_values(record.node):
            continue
        if not (
            len(record.node.decorator_list) == 1
            and isinstance(record.node.decorator_list[0], ast.Name)
            and imports.get(record.node.decorator_list[0].id) == "contextlib.contextmanager"
        ):
            continue
        connection_name = yields[0].value.id
        # The leader's direct begin_write must also prove the first CAS,
        # proof registration and conditional renewal on this same connection.
        if (record.path, record.symbol) == (_COORDINATION_SOURCE, "fenced_leader_transaction") and (
            imports.get("begin_write") != "elspeth.core.landscape.database.begin_write"
            or _first_fence_contract_violations(sources[record.path])
        ):
            continue
        contexts = [
            node
            for node in nodes
            if isinstance(node, ast.With)
            and any(
                isinstance(item.optional_vars, ast.Name)
                and item.optional_vars.id == connection_name
                and isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Name)
                and imports.get(item.context_expr.func.id) == "elspeth.core.landscape.database.begin_write"
                for item in node.items
            )
            and yields[0] in tuple(ast.walk(node))
        ]
        connection_bindings = local_bindings[id(record.node)].get(connection_name, [])
        dependencies = {
            local
            for local, origin in record.imports
            if origin in {"contextlib.contextmanager", "elspeth.core.landscape.database.begin_write"}
        }
        if (
            len(contexts) == 1
            and len(connection_bindings) == 1
            and any(item.optional_vars is connection_bindings[0] for item in contexts[0].items)
            and "*" not in local_bindings[id(record.node)]
            and not dependencies & local_bindings[id(record.node)].keys()
            and all(has_unique_module_binding(record, name, imported=True) for name in dependencies)
        ):
            proven.add((record.path, record.symbol))

    changed = True
    while changed:
        changed = False
        references = {f"{module}.{symbol}" for path, symbol in proven if (module := _module_name(path)) is not None}
        for record in records:
            identity = (record.path, record.symbol)
            if identity in proven:
                continue
            if record.node.decorator_list or not has_unique_module_binding(record, record.symbol, imported=False):
                continue
            if any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in _scoped_nodes(record.node)):
                continue
            returns = _function_return_values(record.node)
            imports = dict(record.imports)
            module = _module_name(record.path)
            if returns and all(
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and "*" not in local_bindings[id(record.node)]
                and value.func.id not in local_bindings[id(record.node)]
                and has_unique_module_binding(record, value.func.id, imported=value.func.id in imports)
                and imports.get(value.func.id, f"{module}.{value.func.id}") in references
                for value in returns
            ):
                proven.add(identity)
                changed = True
    return proven


_DECISION_CLOCK_MODULE = "src/elspeth/core/landscape/database_clock.py"
_DECISION_CLOCK_CONTROL = """
from datetime import UTC, datetime
from sqlalchemy import DateTime, func
from elspeth.contracts.errors import AuditIntegrityError

def read_landscape_decision_time(conn):
    dialect = conn.dialect.name
    if dialect == "postgresql":
        stamped = conn.scalar(func.clock_timestamp())
        if type(stamped) is not datetime or stamped.tzinfo is None or stamped.utcoffset() is None:
            raise AuditIntegrityError(f"Tier 1: PostgreSQL clock_timestamp returned {type(stamped).__name__}, expected an aware datetime")
        return stamped.astimezone(UTC)
    if dialect == "sqlite":
        stamped = conn.scalar(func.strftime("%Y-%m-%d %H:%M:%f", "now", type_=DateTime()))
        if type(stamped) is not datetime or stamped.tzinfo is not None:
            raise AuditIntegrityError(f"Tier 1: SQLite strftime returned {type(stamped).__name__}, expected a naive UTC datetime")
        return stamped.replace(tzinfo=UTC)
    raise NotImplementedError(f"read_landscape_decision_time is not implemented for dialect {dialect!r}")
"""


def _clock_lexical_scopes(tree: ast.Module) -> tuple[ast.AST, ...]:
    return (
        tree,
        *(
            node if not isinstance(node, ast.ClassDef) else ast.Module(body=node.body, type_ignores=[])
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ),
    )


def _clock_captured_alias_is_mutated(tree: ast.Module, protected: set[str]) -> bool:
    """Retain alias origins when mutation occurs in a different lexical scope."""
    aliases = set(protected)
    declarations: dict[str, list[ast.AST]] = {}
    changed = True
    while changed:
        changed = False
        for assignment in ast.walk(tree):
            if not isinstance(assignment, (ast.Assign, ast.AnnAssign)) or assignment.value is None:
                continue
            value = assignment.value
            # A call result is a value, while a bare reference or container
            # retains a capability that an inner scope can later mutate.
            if any(isinstance(node, ast.Call) for node in ast.walk(value)):
                continue
            if not any(isinstance(node, ast.Name) and node.id in aliases for node in ast.walk(value)):
                continue
            targets = assignment.targets if isinstance(assignment, ast.Assign) else (assignment.target,)
            for target in targets:
                for binding in ast.walk(target):
                    if isinstance(binding, ast.Name) and isinstance(binding.ctx, ast.Store):
                        if binding.id not in aliases:
                            aliases.add(binding.id)
                            changed = True
                        if binding not in declarations.setdefault(binding.id, []):
                            declarations[binding.id].append(binding)
    if not declarations:
        return False
    scopes = [(scope, _lexical_binding_sites(scope)) for scope in _clock_lexical_scopes(tree)]
    for scope, bindings in scopes:
        for alias in aliases - protected:
            for binding in bindings.get(alias, []):
                if binding in declarations[alias]:
                    continue
                # A fresh local in a disjoint function is not a write to a
                # captured alias. Keep module, nested and indirect writes.
                if (
                    isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and isinstance(binding, ast.Name)
                    and isinstance(binding.ctx, ast.Store)
                    and not any(isinstance(part, (ast.Global, ast.Nonlocal)) and alias in part.names for part in ast.walk(scope))
                ):
                    origins = [owner for owner, sites in scopes if any(item in declarations[alias] for item in sites.get(alias, []))]
                    if origins and all(
                        isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and owner not in ast.walk(scope)
                        and scope not in ast.walk(owner)
                        and not any(isinstance(part, (ast.Global, ast.Nonlocal)) and alias in part.names for part in ast.walk(owner))
                        for owner in origins
                    ):
                        continue
                return True
    return False


def _decision_clock_source_is_owned(sources: dict[str, str]) -> bool:
    """Admit a fresh clock by its owned implementation, never its spelling.

    This deliberately narrow recipe proves both dialects, the connection
    subject, UTC conversion, and refusal paths. The transaction-clock helper
    is a separate authority and cannot substitute for this function.
    """
    source = sources.get(_DECISION_CLOCK_MODULE)
    if source is None:
        return False
    tree = ast.parse(source)
    name = "read_landscape_decision_time"
    definitions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name]
    if len(definitions) != 1 or definitions[0] not in tree.body:
        return False
    helper = definitions[0]
    if not isinstance(helper, ast.FunctionDef) or helper.decorator_list:
        return False
    expected = _function(ast.parse(_DECISION_CLOCK_CONTROL), name)
    if expected is None:
        raise AssertionError("decision clock control lost its helper")
    if (
        helper.args.posonlyargs
        or [argument.arg for argument in helper.args.args] != ["conn"]
        or helper.args.kwonlyargs
        or helper.args.defaults
        or helper.args.vararg is not None
        or helper.args.kwarg is not None
    ):
        return False

    # Error messages are diagnostic prose; every executed expression and
    # control-flow statement remains part of the exact source recipe.
    def body_shape(function: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, ...]:
        class RefusalMessage(ast.NodeTransformer):
            def visit_Raise(self, node: ast.Raise) -> ast.Raise:
                if isinstance(node.exc, ast.Call) and len(node.exc.args) == 1:
                    argument = node.exc.args[0]
                    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                        node.exc.args = [ast.Constant("refused")]
                    elif isinstance(argument, ast.JoinedStr):
                        argument.values = [value for value in argument.values if not isinstance(value, ast.Constant)]
                return node

        clone = ast.parse(ast.unparse(function)).body[0]
        assert isinstance(clone, (ast.FunctionDef, ast.AsyncFunctionDef))
        return tuple(ast.dump(RefusalMessage().visit(statement), include_attributes=False) for statement in _executable_statements(clone))

    if body_shape(helper) != body_shape(expected):
        return False
    module_bindings = _lexical_binding_sites(tree)
    if module_bindings.get(name) != [helper] or "*" in module_bindings:
        return False
    expected_imports = {
        "UTC": "datetime.UTC",
        "datetime": "datetime.datetime",
        "DateTime": "sqlalchemy.DateTime",
        "func": "sqlalchemy.func",
        "AuditIntegrityError": "elspeth.contracts.errors.AuditIntegrityError",
    }
    for local, origin in expected_imports.items():
        sites = module_bindings.get(local, [])
        if len(sites) != 1 or not isinstance(sites[0], ast.ImportFrom):
            return False
        imports = {f"{sites[0].module}.{alias.name}" for alias in sites[0].names if (alias.asname or alias.name) == local}
        if imports != {origin}:
            return False
    # No enclosing definition may replace a trusted module dependency at
    # runtime through global assignment, namespace mutation, or a code write.
    protected = {*expected_imports, name, "type", "str", "NotImplementedError"}
    for scope in _clock_lexical_scopes(tree)[1:]:
        bindings = _lexical_binding_sites(scope)
        if "*" in bindings or any(bindings.get(dependency) for dependency in protected):
            return False
    if _clock_captured_alias_is_mutated(tree, protected):
        return False
    for path, consumer in sources.items():
        if path == _DECISION_CLOCK_MODULE:
            continue
        consumer_tree = ast.parse(consumer)
        consumer_scopes = _clock_lexical_scopes(consumer_tree)
        clock_module = "elspeth.core.landscape.database_clock"
        for scope in consumer_scopes:
            scope_bindings = _lexical_binding_sites(scope)
            for imported in _scoped_nodes(scope):
                aliases: list[str] = []
                if isinstance(imported, ast.ImportFrom):
                    module = _relative_import_module(path, imported)
                    aliases = [
                        alias.asname or alias.name
                        for alias in imported.names
                        if (origin := f"{module}.{alias.name}") == f"{clock_module}.{name}"
                        or origin == clock_module
                        or clock_module.startswith(origin + ".")
                    ]
                elif isinstance(imported, ast.Import):
                    aliases = [
                        alias.asname or alias.name.split(".")[0]
                        for alias in imported.names
                        if alias.name == clock_module or clock_module.startswith(alias.name + ".")
                    ]
                for alias in aliases:
                    if _clock_captured_alias_is_mutated(consumer_tree, {alias}):
                        return False
                    if scope_bindings.get(alias) != [imported] or "*" in scope_bindings:
                        return False
                    for nested_scope in consumer_scopes:
                        if nested_scope is scope:
                            continue
                        nested_bindings = _lexical_binding_sites(nested_scope)
                        # A separate local import is checked in its own scope;
                        # writes through an inherited module/helper alias are
                        # forbidden wherever that alias can be captured.
                        if "*" in nested_bindings or any(
                            not isinstance(binding, (ast.Import, ast.ImportFrom)) for binding in nested_bindings.get(alias, [])
                        ):
                            return False
    return not any(module_bindings.get(name) for name in ("type", "str", "NotImplementedError"))


def _clock_returning_references(
    sources: dict[str, str],
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Summarize process, pure-database, and unresolved clock wrappers."""

    records = _function_records(sources)
    decision_clock_identity = (
        "src/elspeth/core/landscape/database_clock.py",
        "read_landscape_decision_time",
    )
    owned_decision_clock = _decision_clock_source_is_owned(sources)
    process_identities: set[tuple[str, str]] = set()
    database_candidates: set[tuple[str, str]] = set()
    unresolved_identities: set[tuple[str, str]] = set()
    if owned_decision_clock:
        database_candidates.add(decision_clock_identity)
    else:
        # An implementation retaining this public name cannot silently fall
        # back to the otherwise-admitted transaction-time clock domain.
        unresolved_identities.add(decision_clock_identity)

    def references(identities: set[tuple[str, str]]) -> set[str]:
        return {f"{module}.{symbol}" for path, symbol in identities if (module := _module_name(path)) is not None}

    object_aliases: dict[str, str] = {}
    for path, source in sources.items():
        module = _module_name(path)
        if module is None:
            continue
        tree = ast.parse(source, filename=path)
        local_classes = {candidate.name for candidate in tree.body if isinstance(candidate, ast.ClassDef)}
        for candidate in tree.body:
            if (
                isinstance(candidate, ast.Assign)
                and isinstance(candidate.value, ast.Call)
                and isinstance(candidate.value.func, ast.Name)
                and candidate.value.func.id in local_classes
            ):
                for target in candidate.targets:
                    if isinstance(target, ast.Name):
                        object_aliases[f"{module}.{target.id}"] = f"{module}.{candidate.value.func.id}"

    def canonical_references(record: _FunctionRecord) -> frozenset[str]:
        expanded = set(record.return_called_qualified)
        for reference in tuple(expanded):
            for alias, object_type in object_aliases.items():
                if reference == alias or reference.startswith(f"{alias}."):
                    suffix = reference.removeprefix(alias)
                    expanded.add(f"{object_type}{suffix or '.__call__'}")
        return frozenset(expanded)

    changed = True
    while changed:
        changed = False
        process_references = references(process_identities)
        database_references = references(database_candidates)
        for record in records:
            identity = (record.path, record.symbol)
            returned_references = canonical_references(record)
            if identity not in process_identities and returned_references & (_PROCESS_CLOCKS | process_references):
                process_identities.add(identity)
                changed = True
            if identity not in database_candidates and (
                _record_returns_inline_database_clock(record) or bool(returned_references & database_references)
            ):
                database_candidates.add(identity)
                changed = True

    transparent_calls = {"case", "cast", "choose", "coalesce", "func", "literal", "timedelta"}
    known_references = _PROCESS_CLOCKS | references(process_identities) | references(database_candidates)
    record_references = {f"{module}.{record.symbol}" for record in records if (module := _module_name(record.path)) is not None}
    for record in records:
        if owned_decision_clock and (record.path, record.symbol) == decision_clock_identity:
            # Only this source-proven helper may introduce clock_timestamp.
            # Arbitrary inline SQL functions and same-named imports remain
            # unresolved at deadline sinks.
            continue
        module = _module_name(record.path)
        parameter_names = {
            parameter.arg for parameter in (*record.node.args.posonlyargs, *record.node.args.args, *record.node.args.kwonlyargs)
        }

        def is_transparent_reference(reference: str, record_module: str | None = module) -> bool:
            terminal = reference.rsplit(".", 1)[-1]
            return terminal in transparent_calls and (
                (record_module is not None and reference == f"{record_module}.{terminal}") or reference.startswith("sqlalchemy.")
            )

        unresolved_references = {
            reference
            for reference in canonical_references(record)
            if reference not in known_references
            and reference not in {"sqlalchemy.func.current_timestamp", "sqlalchemy.func.transaction_timestamp"}
            and reference.rsplit(".", 1)[-1] not in parameter_names
            and not is_transparent_reference(reference)
        }
        unresolved_names = {
            name
            for name in record.return_called_names
            if name not in transparent_calls
            and name not in {"current_timestamp", "read_landscape_transaction_time", "transaction_timestamp"}
        }
        if unresolved_references or (
            unresolved_names and not canonical_references(record) and any(_name_has_clock_marker(name) for name in unresolved_names)
        ):
            unresolved_identities.add((record.path, record.symbol))

    changed = True
    while changed:
        changed = False
        unresolved_references = references(unresolved_identities)
        for record in records:
            identity = (record.path, record.symbol)
            if identity not in unresolved_identities and canonical_references(record) & (
                unresolved_references | (record_references - known_references)
            ):
                unresolved_identities.add(identity)
                changed = True

    # A relay that returns a source-proven connection context is not a clock
    # wrapper. Keep process provenance (including call arguments) intact.
    unresolved_identities.difference_update(_connection_context_identities(records, sources))
    database_identities = database_candidates - process_identities - unresolved_identities

    reexports: dict[str, str] = {}
    wildcard_reexports: list[tuple[str, str]] = []
    for path, source in sources.items():
        module = _module_name(path)
        if module is None:
            continue
        tree = ast.parse(source, filename=path)
        for candidate in tree.body:
            if not isinstance(candidate, ast.ImportFrom):
                continue
            origin = _relative_import_module(path, candidate)
            if any(alias.name == "*" for alias in candidate.names):
                wildcard_reexports.append((module, origin))
                continue
            for alias in candidate.names:
                reexports[f"{module}.{alias.asname or alias.name}"] = f"{origin}.{alias.name}"

    def with_reexports(base: set[str]) -> frozenset[str]:
        expanded = set(base)
        for reference in tuple(expanded):
            for alias, object_type in object_aliases.items():
                if reference == f"{object_type}.__call__":
                    expanded.add(alias)
                elif reference.startswith(f"{object_type}."):
                    expanded.add(f"{alias}.{reference.removeprefix(f'{object_type}.')}")
        changed = True
        while changed:
            changed = False
            for alias, origin in reexports.items():
                if origin in expanded and alias not in expanded:
                    expanded.add(alias)
                    changed = True
            for alias_module, origin_module in wildcard_reexports:
                for reference in tuple(expanded):
                    if reference.startswith(f"{origin_module}."):
                        suffix = reference.removeprefix(f"{origin_module}.")
                        if "." in suffix:
                            continue
                        alias = f"{alias_module}.{suffix}"
                        if alias not in expanded:
                            expanded.add(alias)
                            changed = True
        return frozenset(expanded)

    return (
        with_reexports(references(process_identities)),
        with_reexports(references(database_identities)),
        with_reexports(references(unresolved_identities)),
    )


def _clock_domain_returning_references(sources: dict[str, str]) -> tuple[frozenset[str], frozenset[str]]:
    records = _function_records(sources)
    sessions: set[tuple[str, str]] = set()
    landscape: set[tuple[str, str]] = set()

    def references(identities: set[tuple[str, str]]) -> set[str]:
        return {f"{module}.{symbol}" for path, symbol in identities if (module := _module_name(path)) is not None}

    changed = True
    while changed:
        changed = False
        session_references = references(sessions)
        landscape_references = references(landscape)
        for record in records:
            identity = (record.path, record.symbol)
            rendered_returns = " ".join(ast.unparse(value).lower() for value in _record_return_values(record))
            if identity not in sessions and (
                ("session" in rendered_returns and any(marker in rendered_returns for marker in _DATABASE_CLOCK_MARKERS))
                or bool(record.return_called_qualified & session_references)
            ):
                sessions.add(identity)
                changed = True
            if identity not in landscape and (
                ("landscape" in rendered_returns and any(marker in rendered_returns for marker in _DATABASE_CLOCK_MARKERS))
                or bool(record.return_called_qualified & landscape_references)
            ):
                landscape.add(identity)
                changed = True
    return frozenset(references(sessions)), frozenset(references(landscape))


def _terminal_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "__getattribute__"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        return node.args[0].value
    if (
        isinstance(node, ast.Call)
        and _terminal_name(node.func) in {"getattr", "__getattribute__"}
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ):
        return node.args[1].value
    return None


def _attribute_chain(node: ast.expr) -> str | None:
    parts: list[str] = []
    cursor: ast.expr = node
    while isinstance(cursor, ast.Attribute):
        parts.append(cursor.attr)
        cursor = cursor.value
    if not isinstance(cursor, ast.Name):
        return None
    parts.append(cursor.id)
    return ".".join(reversed(parts))


def _looks_like_authority_receiver(node: ast.expr) -> bool:
    rendered = ast.unparse(node).lower()
    return any(marker in rendered for marker in ("checkpoint", "coordination", "effect", "landscape", "repo", "scheduler"))


class _ClockScanner(ast.NodeVisitor):
    def __init__(
        self,
        source: str,
        *,
        path: str,
        authority_terminals: frozenset[str] | None = None,
        external_process_callables: frozenset[str] = frozenset(),
        external_database_callables: frozenset[str] = frozenset(),
        external_unresolved_callables: frozenset[str] = frozenset(),
        external_sessions_callables: frozenset[str] = frozenset(),
        external_landscape_callables: frozenset[str] = frozenset(),
        proven_database_parameters: frozenset[tuple[str, str, str]] = frozenset(),
        export_renewal_proven: bool = False,
    ) -> None:
        self._source = source
        self._path = path
        self._tree = ast.parse(source, filename=path)
        self._imports: dict[str, str] = {}
        self._wildcard_imports: set[str] = set()
        self._object_types: dict[str, str] = {}
        self._module_assignments: dict[str, ast.expr] = {}
        self._instance_assignments: dict[str, ast.expr] = {}
        self._scope_assignments: dict[int, dict[str, ast.expr]] = {}
        self._assignment_stack: list[dict[str, ast.expr]] = []
        self._binding_scopes = [_lexical_binding_sites(self._tree)]
        self._wrappers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self._class_wrappers: dict[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self._node_classes: dict[int, str] = {}
        self._class_instance_assignments: dict[str, dict[str, ast.expr]] = {}
        self._flow_environments: dict[int, dict[str, ast.expr]] = {}
        self._symbol_stack: list[str] = []
        self._class_stack: list[str] = []
        self._parameter_stack: list[set[str]] = []
        self._all_parameter_stack: list[set[str]] = []
        self._provenance_cycle = False
        discovered = _discover_authority_boundaries({path: source})
        self._authority_symbols = {(boundary.path, boundary.symbol) for boundary in discovered}
        self._authority_terminals = frozenset(
            set(_CLOCK_AUTHORITY_VERBS)
            | set(authority_terminals or ())
            | {symbol.rsplit(".", 1)[-1] for _path, symbol in _REQUIRED_AUTHORITY_PUBLIC_SURFACE}
            | {boundary.symbol.rsplit(".", 1)[-1] for boundary in discovered}
        )
        self._external_process_callables = external_process_callables
        self._external_database_callables = external_database_callables
        self._external_unresolved_callables = external_unresolved_callables
        self._external_sessions_callables = external_sessions_callables
        self._external_landscape_callables = external_landscape_callables
        self._proven_database_parameters = proven_database_parameters
        self._export_renewal_proven = export_renewal_proven
        self.violations: list[ClockViolation] = []
        self._collect_bindings()
        self._build_flow_bindings()

    @staticmethod
    def _binding_key(node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return ast.unparse(node)
        return None

    def _bind_assignment(self, bindings: dict[str, ast.expr], target: ast.expr, value: ast.expr) -> None:
        if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)) and len(target.elts) == len(value.elts):
            for item_target, item_value in zip(target.elts, value.elts, strict=True):
                self._bind_assignment(bindings, item_target, item_value)
            return
        key = self._binding_key(target)
        if key is not None:
            bindings[key] = value

    def _collect_bindings(self) -> None:
        scanner = self

        class BindingVisitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.bindings = scanner._module_assignments
                self.class_depth = 0

            def visit_Import(self, node: ast.Import) -> None:
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    scanner._imports[local] = alias.name

            def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
                imported_module = _relative_import_module(scanner._path, node)
                for alias in node.names:
                    if alias.name == "*":
                        scanner._wildcard_imports.add(imported_module)
                    else:
                        local = alias.asname or alias.name
                        scanner._imports[local] = f"{imported_module}.{alias.name}"
                        if alias.name in {"ge", "gt", "le", "lt", "text"}:
                            scanner._module_assignments[local] = ast.Name(id=alias.name, ctx=ast.Load())

            def visit_Assign(self, node: ast.Assign) -> None:
                for target in node.targets:
                    scanner._bind_assignment(self.bindings, target, node.value)
                    key = scanner._binding_key(target)
                    if key is not None and key.startswith("self."):
                        scanner._instance_assignments[key] = node.value
                    if self.class_depth == 0 and isinstance(target, ast.Name) and isinstance(node.value, ast.Call):
                        if isinstance(node.value.func, ast.Name) and node.value.func.id in scanner._imports:
                            scanner._object_types[target.id] = scanner._imports[node.value.func.id]
                        elif (
                            scanner._call_terminal(node.value.func) == "import_module"
                            and node.value.args
                            and isinstance(node.value.args[0], ast.Constant)
                            and isinstance(node.value.args[0].value, str)
                        ):
                            scanner._object_types[target.id] = node.value.args[0].value
                self.generic_visit(node.value)

            def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
                if node.value is not None:
                    scanner._bind_assignment(self.bindings, node.target, node.value)
                    key = scanner._binding_key(node.target)
                    if key is not None and key.startswith("self."):
                        scanner._instance_assignments[key] = node.value
                    self.generic_visit(node.value)

            def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                if self.class_depth == 0:
                    scanner._wrappers[node.name] = node
                previous = self.bindings
                self.bindings = scanner._scope_assignments.setdefault(id(node), {})
                for statement in node.body:
                    self.visit(statement)
                self.bindings = previous

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self._visit_function(node)

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self._visit_function(node)

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                self.class_depth += 1
                self.generic_visit(node)
                self.class_depth -= 1

        BindingVisitor().visit(self._tree)

    @staticmethod
    def _union_expression(values: Iterable[ast.expr]) -> ast.expr | None:
        flattened: list[ast.expr] = []
        seen: set[str] = set()
        for value in values:
            candidates = value.elts if isinstance(value, ast.Tuple) and getattr(value, "_clock_union", False) else (value,)
            for candidate in candidates:
                rendered = ast.dump(candidate, include_attributes=False)
                if rendered not in seen:
                    seen.add(rendered)
                    flattened.append(candidate)
        if not flattened:
            return None
        if len(flattened) == 1:
            return flattened[0]
        union = ast.Tuple(elts=flattened, ctx=ast.Load())
        union._clock_union = True  # type: ignore[attr-defined]
        return union

    @classmethod
    def _merge_environments(cls, *environments: dict[str, ast.expr]) -> dict[str, ast.expr]:
        merged: dict[str, ast.expr] = {}
        for key in set().union(*(environment.keys() for environment in environments)):
            value = cls._union_expression(environment[key] for environment in environments if key in environment)
            if value is not None:
                merged[key] = value
        return merged

    def _record_expression_environment(self, node: ast.AST | None, environment: dict[str, ast.expr]) -> None:
        if node is None:
            return
        self._flow_environments[id(node)] = environment.copy()
        if isinstance(node, ast.NamedExpr):
            self._record_expression_environment(node.value, environment)
            self._bind_flow_target(node.target, node.value, environment)
            self._record_expression_environment(node.target, environment)
            return
        if (
            isinstance(node, ast.Call)
            and _terminal_name(node.func) in {"setattr", "__setattr__"}
            and len(node.args) >= 3
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "self"
        ):
            for argument in node.args:
                self._record_expression_environment(argument, environment)
            attribute = _resolved_mapping_key(node.args[1], environment)
            if attribute is not None:
                environment[f"self.{attribute}"] = node.args[2]
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            self._record_expression_environment(child, environment)

    def _bind_flow_target(self, target: ast.expr, value: ast.expr, environment: dict[str, ast.expr]) -> None:
        if isinstance(target, ast.Name):
            environment[target.id] = value
            return
        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
            environment[f"self.{target.attr}"] = value
            return
        if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
            for item_target, item_value in zip(target.elts, value.elts, strict=False):
                self._bind_flow_target(item_target, item_value, environment)
            return
        if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
            name = _mapping_alias_root(target.value.id, environment)
            target_key = _resolved_mapping_key(target.slice, environment)
            if target_key is None:
                environment[name] = ast.Name(id="__unknown_mapping__", ctx=ast.Load())
                return
            existing = environment.get(name)
            items = _mapping_items(existing, {}) if existing is not None else ()
            if items is None:
                items = ()
            filtered = [(key, item_value) for key, item_value in items if key != target_key]
            filtered.append((target_key, value))
            environment[name] = ast.Dict(
                keys=[ast.Constant(key) for key, _item_value in filtered],
                values=[item_value for _key, item_value in filtered],
            )
            return
        if (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Attribute)
            and isinstance(target.value.value, ast.Name)
            and target.value.value.id == "self"
            and target.value.attr == "__dict__"
        ):
            attribute = _resolved_mapping_key(target.slice, environment)
            if attribute is not None:
                environment[f"self.{attribute}"] = value

    def _apply_flow_mapping_update(self, call: ast.Call, environment: dict[str, ast.expr]) -> bool:
        resolved_func = _normalized_callable(call.func, environment)
        if (
            not isinstance(resolved_func, ast.Attribute)
            or resolved_func.attr not in {"__setitem__", "setdefault", "update"}
            or not isinstance(resolved_func.value, ast.Name)
            or (resolved_func.attr == "update" and len(call.args) > 1)
        ):
            return False
        name = resolved_func.value.id
        if resolved_func.attr in {"__setitem__", "setdefault"}:
            if len(call.args) not in {1, 2} or call.keywords:
                environment[name] = ast.Name(id="__unknown_mapping__", ctx=ast.Load())
                return True
            key = _resolved_mapping_key(call.args[0], environment)
            existing = _mapping_items(environment[name], {}) if name in environment else ()
            if key is None or existing is None:
                environment[name] = ast.Name(id="__unknown_mapping__", ctx=ast.Load())
                return True
            merged = dict(existing)
            value = call.args[1] if len(call.args) == 2 else ast.Constant(None)
            if resolved_func.attr == "__setitem__":
                merged[key] = value
            else:
                merged.setdefault(key, value)
            environment[name] = ast.Dict(keys=[ast.Constant(item_key) for item_key in merged], values=list(merged.values()))
            return True
        incoming = _mapping_items(call.args[0], environment) if call.args else ()
        if incoming is None:
            environment[name] = ast.Name(id="__unknown_mapping__", ctx=ast.Load())
            return True
        incoming_items = list(incoming)
        for keyword in call.keywords:
            if keyword.arg is not None:
                incoming_items.append((keyword.arg, keyword.value))
            else:
                expanded = _mapping_items(keyword.value, environment)
                if expanded is None:
                    environment[name] = ast.Name(id="__unknown_mapping__", ctx=ast.Load())
                    return True
                incoming_items.extend(expanded)
        existing = _mapping_items(environment[name], {}) if name in environment else ()
        if existing is None:
            existing = ()
        merged = dict(existing)
        merged.update(incoming_items)
        environment[name] = ast.Dict(
            keys=[ast.Constant(key) for key in merged],
            values=list(merged.values()),
        )
        return True

    def _analyze_flow_block(self, statements: Sequence[ast.stmt], environment: dict[str, ast.expr]) -> dict[str, ast.expr]:
        current = environment.copy()
        for statement in statements:
            self._flow_environments[id(statement)] = current.copy()
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(statement, ast.Assign):
                self._record_expression_environment(statement.value, current)
                for target in statement.targets:
                    self._record_expression_environment(target, current)
                    self._bind_flow_target(target, statement.value, current)
                continue
            if isinstance(statement, ast.AnnAssign):
                self._record_expression_environment(statement.value, current)
                if statement.value is not None:
                    self._bind_flow_target(statement.target, statement.value, current)
                continue
            if isinstance(statement, ast.AugAssign):
                self._record_expression_environment(statement.value, current)
                if isinstance(statement.op, ast.BitOr) and isinstance(statement.target, ast.Name):
                    mapping_name = _mapping_alias_root(statement.target.id, current)
                    existing = _mapping_items(current.get(mapping_name, ast.Dict(keys=[], values=[])), current)
                    incoming = _mapping_items(statement.value, current)
                    if existing is None or incoming is None:
                        current[mapping_name] = ast.Name(id="__unknown_mapping__", ctx=ast.Load())
                    else:
                        merged = dict(existing)
                        merged.update(incoming)
                        current[mapping_name] = ast.Dict(
                            keys=[ast.Constant(key) for key in merged],
                            values=list(merged.values()),
                        )
                continue
            if isinstance(statement, ast.Expr):
                self._record_expression_environment(statement.value, current)
                if isinstance(statement.value, ast.Call):
                    self._apply_flow_mapping_update(statement.value, current)
                continue
            if isinstance(statement, ast.If):
                self._record_expression_environment(statement.test, current)
                body = self._analyze_flow_block(statement.body, current)
                alternate = self._analyze_flow_block(statement.orelse, current) if statement.orelse else current.copy()
                current = self._merge_environments(body, alternate)
                continue
            if isinstance(statement, (ast.With, ast.AsyncWith)):
                for item in statement.items:
                    self._record_expression_environment(item.context_expr, current)
                    if item.optional_vars is not None:
                        self._bind_flow_target(item.optional_vars, item.context_expr, current)
                current = self._analyze_flow_block(statement.body, current)
                continue
            if isinstance(statement, (ast.For, ast.AsyncFor, ast.While)):
                self._record_expression_environment(getattr(statement, "iter", None), current)
                self._record_expression_environment(getattr(statement, "test", None), current)
                loop_environment = current.copy()
                if isinstance(statement, (ast.For, ast.AsyncFor)):
                    iterable = _resolved_expression(statement.iter, current)
                    if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
                        value = self._union_expression(iterable.elts)
                    else:
                        value = ast.Name(id="__unknown_clock_provenance__", ctx=ast.Load())
                    if value is not None:
                        self._bind_flow_target(statement.target, value, loop_environment)
                body = self._analyze_flow_block(statement.body, loop_environment)
                alternate = self._analyze_flow_block(statement.orelse, current) if statement.orelse else current.copy()
                current = self._merge_environments(current, body, alternate)
                continue
            if isinstance(statement, ast.Match):
                self._record_expression_environment(statement.subject, current)
                paths: list[dict[str, ast.expr]] = [current.copy()]
                for case in statement.cases:
                    case_environment = current.copy()
                    capture_names = {
                        candidate.name
                        for candidate in ast.walk(case.pattern)
                        if isinstance(candidate, (ast.MatchAs, ast.MatchStar)) and candidate.name is not None
                    }
                    for name in capture_names:
                        case_environment[name] = statement.subject
                    self._record_expression_environment(case.guard, case_environment)
                    paths.append(self._analyze_flow_block(case.body, case_environment))
                current = self._merge_environments(*paths)
                continue
            if isinstance(statement, ast.Try):
                body = self._analyze_flow_block(statement.body, current)
                paths = [body]
                paths.extend(self._analyze_flow_block(handler.body, current) for handler in statement.handlers)
                if statement.orelse:
                    paths.append(self._analyze_flow_block(statement.orelse, body))
                current = self._merge_environments(*paths)
                if statement.finalbody:
                    current = self._analyze_flow_block(statement.finalbody, current)
                continue
            for child in ast.iter_child_nodes(statement):
                if isinstance(child, ast.expr):
                    self._record_expression_environment(child, current)
        return current

    def _build_flow_bindings(self) -> None:
        scanner = self

        class ClassVisitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.classes: list[str] = []

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                self.classes.append(node.name)
                scanner._node_classes[id(node)] = ".".join(self.classes)
                self.generic_visit(node)
                self.classes.pop()

            def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                class_name = ".".join(self.classes)
                if class_name:
                    scanner._node_classes[id(node)] = class_name
                    scanner._class_wrappers[(class_name, node.name)] = node
                    class_bindings = scanner._class_instance_assignments.setdefault(class_name, {})
                    function_assignments = scanner._scope_assignments.get(id(node), {})
                    for candidate in ast.walk(node):
                        if isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                            targets = candidate.targets if isinstance(candidate, ast.Assign) else (candidate.target,)
                            value = candidate.value
                            if value is None:
                                continue
                            for target in targets:
                                key = scanner._binding_key(target)
                                if (
                                    key is None
                                    and isinstance(target, ast.Subscript)
                                    and isinstance(target.value, ast.Attribute)
                                    and isinstance(target.value.value, ast.Name)
                                    and target.value.value.id == "self"
                                    and target.value.attr == "__dict__"
                                    and (attribute := _resolved_mapping_key(target.slice, function_assignments)) is not None
                                ):
                                    key = f"self.{attribute}"
                                if key is not None and key.startswith("self."):
                                    union = scanner._union_expression((*([class_bindings[key]] if key in class_bindings else []), value))
                                    if union is not None:
                                        class_bindings[key] = union
                        elif (
                            isinstance(candidate, (ast.For, ast.AsyncFor))
                            and isinstance(candidate.target, ast.Attribute)
                            and isinstance(candidate.target.value, ast.Name)
                            and candidate.target.value.id == "self"
                            and isinstance(candidate.iter, (ast.List, ast.Tuple, ast.Set))
                        ):
                            key = f"self.{candidate.target.attr}"
                            value = scanner._union_expression(candidate.iter.elts)
                            if value is not None:
                                union = scanner._union_expression((*([class_bindings[key]] if key in class_bindings else []), value))
                                if union is not None:
                                    class_bindings[key] = union
                        elif (
                            isinstance(candidate, ast.Call)
                            and _terminal_name(candidate.func) in {"setattr", "__setattr__"}
                            and len(candidate.args) >= 3
                            and isinstance(candidate.args[0], ast.Name)
                            and candidate.args[0].id == "self"
                        ):
                            attribute = _resolved_mapping_key(candidate.args[1], function_assignments)
                            if attribute is None:
                                continue
                            key = f"self.{attribute}"
                            union = scanner._union_expression(
                                (*([class_bindings[key]] if key in class_bindings else []), candidate.args[2])
                            )
                            if union is not None:
                                class_bindings[key] = union
                self.generic_visit(node)

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self._visit_function(node)

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self._visit_function(node)

        ClassVisitor().visit(self._tree)
        self._analyze_flow_block(self._tree.body, {})
        for function in (node for node in ast.walk(self._tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
            class_name = self._node_classes.get(id(function), "")
            initial = self._flow_environments.get(id(function), {}).copy()
            initial.update(self._class_instance_assignments.get(class_name, {}))
            self._analyze_flow_block(function.body, initial)

    def _lookup_assignment(
        self,
        key: str,
        *,
        scope: int | None = None,
        at_node: ast.AST | None = None,
    ) -> ast.expr | None:
        if at_node is not None:
            value = self._flow_environments.get(id(at_node), {}).get(key)
            if value is not None:
                return value
        if scope is not None:
            value = self._scope_assignments.get(scope, {}).get(key)
            if value is not None:
                return value
        else:
            for bindings in reversed(self._assignment_stack):
                value = bindings.get(key)
                if value is not None:
                    return value
        class_name = ".".join(self._class_stack)
        if class_name:
            value = self._class_instance_assignments.get(class_name, {}).get(key)
            if value is not None:
                return value
        return self._module_assignments.get(key)

    def _current_assignments(self, node: ast.AST | None = None) -> dict[str, ast.expr]:
        if node is not None and id(node) in self._flow_environments:
            return self._flow_environments[id(node)].copy()
        assignments = {**self._module_assignments, **self._instance_assignments}
        for bindings in self._assignment_stack:
            assignments.update(bindings)
        return assignments

    def _qualified(self, node: ast.expr) -> str | None:
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Call)
            and self._call_terminal(node.value.func) == "import_module"
            and node.value.args
            and isinstance(node.value.args[0], ast.Constant)
            and isinstance(node.value.args[0].value, str)
        ):
            return f"{node.value.args[0].value}.{node.attr}"
        chain = _attribute_chain(node)
        if chain is None:
            return None
        head, *tail = chain.split(".")
        imported = self._imports.get(head) or self._object_types.get(head) or head
        return ".".join((imported, *tail))

    def _external_qualified_candidates(self, node: ast.expr) -> frozenset[str]:
        candidates = {qualified for qualified in (self._qualified(node),) if qualified is not None}
        chain = _attribute_chain(node)
        if chain is not None and chain.split(".", 1)[0] not in self._imports:
            candidates.update(f"{module}.{chain}" for module in self._wildcard_imports)
        return frozenset(candidates)

    def _call_terminal(self, node: ast.expr, *, seen: frozenset[str] = frozenset(), scope: int | None = None) -> str | None:
        terminal = _terminal_name(node)
        if isinstance(node, ast.Name) and node.id not in seen:
            value = self._lookup_assignment(node.id, scope=scope, at_node=node)
            if value is not None:
                return self._call_terminal(value, seen=seen | {node.id}, scope=scope)
        return terminal

    def _is_process_clock_callable(self, node: ast.expr, *, seen: frozenset[str] = frozenset(), scope: int | None = None) -> bool:
        if isinstance(node, ast.Tuple) and getattr(node, "_clock_union", False):
            return any(self._is_process_clock_callable(item, seen=seen, scope=scope) for item in node.elts)
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and isinstance(node.slice, ast.Constant):
            container = self._lookup_assignment(node.value.id, scope=scope, at_node=node)
            if isinstance(container, (ast.List, ast.Tuple)) and isinstance(node.slice.value, int):
                try:
                    return self._is_process_clock_callable(container.elts[node.slice.value], seen=seen, scope=scope)
                except IndexError:
                    return False
        if self._external_qualified_candidates(node) & (_PROCESS_CLOCKS | self._external_process_callables):
            return True
        if isinstance(node, ast.Name):
            if node.id in seen:
                self._provenance_cycle = True
                return False
            imported = self._imports.get(node.id)
            if imported in _PROCESS_CLOCKS:
                return True
            value = self._lookup_assignment(node.id, scope=scope, at_node=node)
            if value is not None and self._is_process_clock_callable(value, seen=seen | {node.id}, scope=scope):
                return True
            wrapper = self._wrappers.get(node.id)
            if wrapper is not None:
                return any(
                    self._expression_uses_process_clock(candidate, seen=seen | {node.id}, scope=id(wrapper))
                    for candidate in _function_return_values(wrapper)
                )
        key = self._binding_key(node)
        if key is not None and key in seen:
            self._provenance_cycle = True
            return False
        if key is not None and key not in seen:
            value = self._lookup_assignment(key, scope=scope, at_node=node)
            if value is not None and self._is_process_clock_callable(value, seen=seen | {key}, scope=scope):
                return True
        terminal = _terminal_name(node)
        if isinstance(node, ast.Attribute) and terminal is not None and terminal in seen:
            self._provenance_cycle = True
            return False
        if isinstance(node, ast.Attribute) and terminal is not None and terminal not in seen:
            class_name = self._node_classes.get(id(node), ".".join(self._class_stack))
            wrapper = self._class_wrappers.get((class_name, terminal)) if class_name else self._wrappers.get(terminal)
            if wrapper is not None:
                return any(
                    self._expression_uses_process_clock(candidate, seen=seen | {terminal}, scope=id(wrapper))
                    for candidate in _function_return_values(wrapper)
                )
        if isinstance(node, ast.Lambda):
            return self._expression_uses_process_clock(node.body, seen=seen, scope=scope)
        if isinstance(node, ast.Call) and self._qualified(node.func) == "functools.partial" and node.args:
            return self._is_process_clock_callable(node.args[0], seen=seen, scope=scope)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2:
            receiver = self._qualified(node.args[0])
            attribute = node.args[1]
            clock_attribute = not isinstance(attribute, ast.Constant) or attribute.value in {
                "monotonic",
                "now",
                "time",
                "utcnow",
            }
            return receiver in {"datetime", "datetime.datetime", "time"} and clock_attribute
        if (
            isinstance(node, ast.Call)
            and self._qualified(node.func) in {"operator.attrgetter", "operator.methodcaller"}
            and node.args
            and (not isinstance(node.args[0], ast.Constant) or node.args[0].value in {"monotonic", "now", "time", "today", "utcnow"})
        ):
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value in {"monotonic", "now", "time", "today", "utcnow"}
            and (
                (
                    isinstance(node.func.value, ast.Attribute)
                    and node.func.value.attr == "__dict__"
                    and self._qualified(node.func.value.value) in {"datetime", "datetime.datetime", "time"}
                )
                or (
                    isinstance(node.func.value, ast.Call)
                    and _terminal_name(node.func.value.func) == "vars"
                    and node.func.value.args
                    and self._qualified(node.func.value.args[0]) in {"datetime", "datetime.datetime", "time"}
                )
            )
        ):
            return True
        return (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Call)
            and _terminal_name(node.value.func) == "vars"
            and node.value.args
            and self._qualified(node.value.args[0]) in {"datetime", "datetime.datetime", "time"}
            and isinstance(node.slice, ast.Constant)
            and node.slice.value in {"monotonic", "now", "time", "today", "utcnow"}
        )

    def _is_unresolved_clock_callable(self, node: ast.expr) -> bool:
        qualified_candidates = self._external_qualified_candidates(node)
        if qualified_candidates & self._external_unresolved_callables:
            return True
        if isinstance(node, ast.Name) and (wrapper := self._wrappers.get(node.id)) is not None:
            parameter_names = {parameter.arg for parameter in (*wrapper.args.posonlyargs, *wrapper.args.args, *wrapper.args.kwonlyargs)}
            returned_calls = [
                candidate
                for returned in _function_return_values(wrapper)
                for candidate in _reachable_expression_nodes(returned)
                if isinstance(candidate, ast.Call)
            ]
            if returned_calls and all(isinstance(call.func, ast.Name) and call.func.id in parameter_names for call in returned_calls):
                return False
            return bool(returned_calls)
        qualified = self._qualified(node)
        terminal = _terminal_name(node)
        return (
            qualified is not None
            and terminal is not None
            and _name_has_clock_marker(terminal)
            and qualified not in self._external_database_callables
            and qualified not in self._external_process_callables
            and (
                (isinstance(node, ast.Name) and node.id in self._imports)
                or (
                    isinstance(node, ast.Attribute)
                    and _attribute_chain(node) is not None
                    and _attribute_chain(node).split(".", 1)[0] in {*self._imports, *self._object_types}
                )
            )
        )

    def _is_database_clock_callable(
        self,
        node: ast.expr,
        *,
        seen: frozenset[str] = frozenset(),
        scope: int | None = None,
    ) -> bool:
        if isinstance(node, ast.Tuple) and getattr(node, "_clock_union", False):
            return all(self._is_database_clock_callable(item, seen=seen, scope=scope) for item in node.elts)
        if self._external_qualified_candidates(node) & self._external_database_callables:
            return True
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "func"
            and node.attr in {"current_timestamp", "transaction_timestamp"}
            and self._imports.get("func") in {None, "sqlalchemy.func"}
            and self._lookup_assignment("func", scope=scope, at_node=node) is None
            and not any("func" in parameters for parameters in self._all_parameter_stack)
        ):
            return True
        if isinstance(node, ast.Name):
            if node.id in seen:
                return False
            value = self._lookup_assignment(node.id, scope=scope, at_node=node)
            if value is not None and self._is_database_clock_callable(value, seen=seen | {node.id}, scope=scope):
                return True
            wrapper = self._wrappers.get(node.id)
            if wrapper is not None:
                return any(
                    self._expression_uses_database_clock(candidate, seen=seen | {node.id}, scope=id(wrapper))
                    for candidate in _function_return_values(wrapper)
                )
            if node.id == "read_landscape_transaction_time" and (self._imports.get(node.id) or "").startswith("elspeth.core.landscape."):
                return True
        terminal = _terminal_name(node)
        if isinstance(node, ast.Attribute) and terminal is not None and terminal not in seen:
            class_name = self._node_classes.get(id(node), ".".join(self._class_stack))
            wrapper = self._class_wrappers.get((class_name, terminal)) if class_name else None
            if wrapper is not None:
                return any(
                    self._expression_uses_database_clock(candidate, seen=seen | {terminal}, scope=id(wrapper))
                    for candidate in _function_return_values(wrapper)
                )
        return False

    def _expression_uses_database_clock(
        self,
        node: ast.AST,
        *,
        seen: frozenset[str] = frozenset(),
        scope: int | None = None,
    ) -> bool:
        if isinstance(node, ast.IfExp) and isinstance(node.test, ast.Constant):
            return self._expression_uses_database_clock(node.body if node.test.value else node.orelse, seen=seen, scope=scope)
        if isinstance(node, ast.expr):
            key = self._binding_key(node)
            if key is not None and key not in seen:
                value = self._lookup_assignment(key, scope=scope, at_node=node)
                if value is not None and self._expression_uses_database_clock(value, seen=seen | {key}, scope=scope):
                    return True
        if isinstance(node, ast.Call) and self._is_database_clock_callable(node.func, seen=seen, scope=scope):
            return True
        return any(self._expression_uses_database_clock(child, seen=seen, scope=scope) for child in ast.iter_child_nodes(node))

    def _clock_sources(self, node: ast.AST, *, seen: frozenset[str] = frozenset(), scope: int | None = None) -> frozenset[str]:
        # Only this reviewed CASE preserves the locked export deadline.
        # Continue tracing the fresh timestamp for every other worker.
        if (
            self._export_renewal_proven
            and self._symbol() == "_renew_leader_deadline_on"
            and isinstance(node, ast.Call)
            and ast.unparse(node) == "case((export, seat.leader_heartbeat_expires_at), else_=expires)"
        ):
            return self._clock_sources(node.keywords[0].value, seen=seen, scope=scope)
        sources: set[str] = set()
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and isinstance(node.slice, ast.Constant):
            container = self._lookup_assignment(node.value.id, scope=scope, at_node=node)
            if isinstance(container, (ast.List, ast.Tuple)) and isinstance(node.slice.value, int):
                try:
                    sources.update(self._clock_sources(container.elts[node.slice.value], seen=seen, scope=scope))
                except IndexError:
                    sources.add("unresolved")
        if isinstance(node, ast.expr):
            key = self._binding_key(node)
            if key is not None and key in seen:
                self._provenance_cycle = True
            elif key is not None:
                value = self._lookup_assignment(key, scope=scope, at_node=node)
                if value is not None:
                    sources.update(self._clock_sources(value, seen=seen | {key}, scope=scope))

        if isinstance(node, ast.Name):
            lowered = node.id.lower()
            if node.id == "__unknown_clock_provenance__":
                sources.add("unresolved")
            if lowered in _FORENSIC_NAMES:
                sources.add("forensic")
            if any(node.id in params for params in self._parameter_stack):
                sources.add("database" if (self._path, self._symbol(), node.id) in self._proven_database_parameters else "caller")
            if self._is_process_clock_callable(node, seen=seen, scope=scope):
                sources.add("process")
        elif isinstance(node, ast.Attribute):
            lowered = node.attr.lower()
            if lowered.endswith("_id") and not _name_has_clock_marker(node.attr):
                # An identity read (``run.run_id``, ``token.worker_id``) is not
                # a clock, whatever clock the object it hangs off was built
                # with (``Run(started_at=now())``); it contributes no source,
                # so a deadline written from it still reads missing-database-time.
                return frozenset(sources)
            if lowered in _FORENSIC_NAMES:
                sources.add("forensic")
            if self._is_process_clock_callable(node, seen=seen, scope=scope):
                sources.add("process")
            elif self._is_database_clock_callable(node, seen=seen, scope=scope):
                sources.add("database")
        elif isinstance(node, ast.Call):
            process_clock = self._is_process_clock_callable(node.func, scope=scope)
            if process_clock:
                sources.add("process")
            database_clock = not process_clock and self._is_database_clock_callable(node.func, scope=scope)
            if database_clock:
                sources.add("database")
            if not process_clock and not database_clock and self._is_unresolved_clock_callable(node.func):
                sources.add("unresolved")

        children: list[ast.AST] = list(ast.iter_child_nodes(node))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "order_by":
            # A column referenced only to ORDER a query (``.order_by(t.c.created_at)``)
            # is a sort key, not a clock the query decides on: the rows it yields
            # inherit no clock source from it. The receiver chain is still walked,
            # so a WHERE or VALUES on the same query keeps its provenance.
            children = [node.func]
        for child in children:
            sources.update(self._clock_sources(child, seen=seen, scope=scope))
        return frozenset(sources)

    def _expression_uses_process_clock(self, node: ast.AST, *, seen: frozenset[str] = frozenset(), scope: int | None = None) -> bool:
        if isinstance(node, ast.IfExp) and isinstance(node.test, ast.Constant):
            return self._expression_uses_process_clock(node.body if node.test.value else node.orelse, seen=seen, scope=scope)
        if isinstance(node, ast.expr):
            key = self._binding_key(node)
            if key is not None and key not in seen:
                value = self._lookup_assignment(key, scope=scope, at_node=node)
                if value is not None and self._expression_uses_process_clock(value, seen=seen | {key}, scope=scope):
                    return True
        if isinstance(node, ast.Call) and self._is_process_clock_callable(node.func, seen=seen, scope=scope):
            return True
        return any(self._expression_uses_process_clock(child, seen=seen, scope=scope) for child in ast.iter_child_nodes(node))

    def _clock_domains(
        self,
        node: ast.expr,
        *,
        seen: frozenset[str] = frozenset(),
        scope: int | None = None,
    ) -> frozenset[str]:
        if isinstance(node, ast.Name) and node.id not in seen:
            value = self._lookup_assignment(node.id, scope=scope, at_node=node)
            if value is not None:
                return self._clock_domains(value, seen=seen | {node.id}, scope=scope)
        if isinstance(node, ast.Call):
            called = (self._qualified(node.func) or self._call_terminal(node.func, scope=scope) or "").lower()
        else:
            called = (self._qualified(node) or _terminal_name(node) or "").lower()
        is_clock = any(marker in called for marker in ("clock", "database_now", "database_time", "transaction_time"))
        domains: set[str] = set()
        if is_clock and "session" in called:
            domains.add("sessions")
        if is_clock and "landscape" in called:
            domains.add("landscape")
        if isinstance(node, ast.Call):
            qualified = self._external_qualified_candidates(node.func)
            if qualified & self._external_sessions_callables:
                domains.add("sessions")
            if qualified & self._external_landscape_callables:
                domains.add("landscape")
            if isinstance(node.func, ast.Name) and node.func.id not in seen and (wrapper := self._wrappers.get(node.func.id)) is not None:
                domains.update(
                    domain
                    for returned in _function_return_values(wrapper)
                    for domain in self._clock_domains(returned, seen=seen | {node.func.id}, scope=id(wrapper))
                )
        domains.update(
            domain
            for child in ast.iter_child_nodes(node)
            if isinstance(child, ast.expr)
            for domain in self._clock_domains(child, seen=seen, scope=scope)
        )
        return frozenset(domains)

    def _clock_domain(self, node: ast.expr, *, seen: frozenset[str] = frozenset(), scope: int | None = None) -> str | None:
        domains = self._clock_domains(node, seen=seen, scope=scope)
        return next(iter(domains)) if len(domains) == 1 else None

    def _symbol(self) -> str:
        return ".".join((*self._class_stack, *self._symbol_stack)) or "<module>"

    def _sensitive(self) -> bool:
        return (
            (self._path, self._symbol()) in self._authority_symbols
            or (self._path, self._symbol()) in _REQUIRED_AUTHORITY_PUBLIC_SURFACE
            or (not self._path.startswith("src/") and self._symbol().rsplit(".", 1)[-1] in self._authority_terminals)
        )

    def _emit(self, node: ast.AST, kind: str, detail: str) -> None:
        self.violations.append(ClockViolation(self._path, self._symbol(), node.lineno, kind, detail))

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._class_stack.append(node.name)
        self.generic_visit(node)
        self._class_stack.pop()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._symbol_stack.append(node.name)
        self._assignment_stack.append(self._scope_assignments.get(id(node), {}))
        self._binding_scopes.append(_lexical_binding_sites(node))
        parameters = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        all_parameters = {parameter.arg for parameter in parameters}
        if node.args.vararg is not None:
            all_parameters.add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            all_parameters.add(node.args.kwarg.arg)
        clock_parameters = {
            parameter.arg
            for parameter in parameters
            if parameter.arg.lower() not in _FORENSIC_NAMES
            and (
                not any(marker in parameter.arg.lower() for marker in _DURATION_MARKERS)
                or parameter.arg.lower().endswith(("_at", "_timestamp"))
                or "epoch_seconds" in parameter.arg.lower()
            )
            and (
                _name_has_clock_marker(parameter.arg)
                or (
                    parameter.annotation is not None
                    and any(marker in ast.unparse(parameter.annotation).lower() for marker in ("date", "datetime", "timestamp"))
                )
            )
        }
        self._all_parameter_stack.append(all_parameters)
        self._parameter_stack.append(clock_parameters)
        self.generic_visit(node)
        self._parameter_stack.pop()
        self._all_parameter_stack.pop()
        self._assignment_stack.pop()
        self._binding_scopes.pop()
        self._symbol_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _neutral_caller_parameters(self, node: ast.AST) -> set[str]:
        candidates = self._resolved_parameter_names(node)
        if self._export_renewal_proven and self._symbol() == "RunCoordinationRepository.renew_export_leadership":
            # This exact context takes a reserved Connection. Only the
            # Landscape query after the two locks supplies the timestamp.
            candidates = candidates - {"reserved"}
        resolved_node = self._resolved_value_expression(node)
        return {
            name
            for name in candidates
            if name not in _NON_CLOCK_CONTEXT_PARAMETERS
            and (self._path, self._symbol(), name) not in self._proven_database_parameters
            and name.lower() not in _FORENSIC_NAMES
            and not name.endswith("_id")
            and not self._duration_is_database_offset(resolved_node, name)
            and (
                "epoch_seconds" in name.lower()
                or name.lower().endswith(("_at", "_timestamp"))
                or (
                    not any(marker in name.lower() for marker in _IDENTITY_PARAMETER_MARKERS)
                    and not any(marker in name.lower() for marker in _DURATION_MARKERS)
                )
            )
        }

    def _resolved_value_expression(self, node: ast.AST, *, seen: frozenset[str] = frozenset()) -> ast.AST:
        if isinstance(node, ast.Name) and node.id not in seen:
            value = self._lookup_assignment(node.id, at_node=node)
            if value is not None:
                return self._resolved_value_expression(value, seen=seen | {node.id})
        return node

    def _resolved_parameter_names(self, node: ast.AST, *, seen: frozenset[str] = frozenset()) -> set[str]:
        parameters = set().union(*self._all_parameter_stack) if self._all_parameter_stack else set()
        resolved: set[str] = set()
        if isinstance(node, ast.Name):
            if node.id in parameters:
                resolved.add(node.id)
            if node.id not in seen:
                value = self._lookup_assignment(node.id, at_node=node)
                if value is not None:
                    resolved.update(self._resolved_parameter_names(value, seen=seen | {node.id}))
        for child in ast.iter_child_nodes(node):
            resolved.update(self._resolved_parameter_names(child, seen=seen))
        return resolved

    @staticmethod
    def _duration_is_database_offset(node: ast.AST, name: str) -> bool:
        occurrences = [candidate for candidate in ast.walk(node) if isinstance(candidate, ast.Name) and candidate.id == name]
        if not occurrences:
            return False
        safe_occurrences: set[int] = set()
        for candidate in ast.walk(node):
            if not isinstance(candidate, ast.BinOp) or not isinstance(candidate.op, (ast.Add, ast.Sub)):
                continue
            left_names = _identifier_names(candidate.left)
            right_names = _identifier_names(candidate.right)
            left_rendered = ast.unparse(candidate.left).lower()
            right_rendered = ast.unparse(candidate.right).lower()
            if name in left_names and any(marker in right_rendered for marker in _DATABASE_CLOCK_MARKERS):
                safe_occurrences.update(id(item) for item in ast.walk(candidate.left) if isinstance(item, ast.Name) and item.id == name)
            if name in right_names and any(marker in left_rendered for marker in _DATABASE_CLOCK_MARKERS):
                safe_occurrences.update(id(item) for item in ast.walk(candidate.right) if isinstance(item, ast.Name) and item.id == name)
        for candidate in ast.walk(node):
            if (
                isinstance(candidate, ast.Call)
                and isinstance(candidate.func, ast.Attribute)
                and isinstance(candidate.func.value, ast.Name)
                and candidate.func.value.id == "func"
                and candidate.func.attr == "datetime"
                and len(candidate.args) == 2
                and (
                    _is_positive_seconds_modifier(candidate.args[1], name)
                    or (
                        isinstance(candidate.args[1], ast.JoinedStr)
                        and len(candidate.args[1].values) == 3
                        and isinstance(candidate.args[1].values[0], ast.Constant)
                        and candidate.args[1].values[0].value == "+"
                        and isinstance(candidate.args[1].values[1], ast.FormattedValue)
                        and name in _identifier_names(candidate.args[1].values[1].value)
                        and isinstance(candidate.args[1].values[2], ast.Constant)
                        and candidate.args[1].values[2].value == " seconds"
                    )
                )
                and isinstance(candidate.args[0], ast.Call)
                and isinstance(candidate.args[0].func, ast.Attribute)
                and isinstance(candidate.args[0].func.value, ast.Name)
                and candidate.args[0].func.value.id == "func"
                and candidate.args[0].func.attr in {"current_timestamp", "transaction_timestamp"}
            ):
                safe_occurrences.update(id(item) for item in ast.walk(candidate.args[1]) if isinstance(item, ast.Name) and item.id == name)
        return all(id(occurrence) in safe_occurrences for occurrence in occurrences)

    def _forwarded_absolute_parameters(self, node: ast.AST) -> set[str]:
        parameters = set().union(*self._all_parameter_stack) if self._all_parameter_stack else set()
        return {
            name
            for name in self._resolved_parameter_names(node)
            if name in parameters
            and (name.lower() in _NEUTRAL_ABSOLUTE_NAMES or "epoch_seconds" in name.lower() or name.lower().endswith(("_at", "_timestamp")))
        }

    def _emit_authority_time_sources(
        self,
        node: ast.AST,
        *,
        detail: str,
        detect_neutral_caller: bool = True,
        database_authoritative: bool = False,
    ) -> None:
        self._provenance_cycle = False
        sources = set(self._clock_sources(node))
        if database_authoritative:
            sources.add("database")
        provenance_cycle = self._provenance_cycle
        if detect_neutral_caller and self._neutral_caller_parameters(node):
            sources.add("caller")
        for source in sorted(sources & {"caller", "forensic", "process"}):
            self._emit(node, f"{source}-clock-authority", detail)
        if "unresolved" in sources:
            self._emit(node, "unresolved-clock-provenance", detail)
        if "database" not in sources:
            self._emit(node, "missing-database-time", detail)
        if "sessions" in self._clock_domains(node):
            self._emit(node, "cross-database-clock-authority", "sessions -> landscape")
        if provenance_cycle:
            self._emit(node, "cyclic-clock-provenance", detail)

    def visit_Return(self, node: ast.Return) -> None:
        if self._sensitive() and node.value is not None:
            self._provenance_cycle = False
            sources = self._clock_sources(node.value)
            raw_clock_result = isinstance(node.value, ast.Name) or (
                isinstance(node.value, ast.Call) and self._is_process_clock_callable(node.value.func)
            )
            if raw_clock_result and "process" in sources:
                self._emit(node, "authority-returns-nondatabase-clock", ast.unparse(node.value))
        self.generic_visit(node)

    def _bounded_select(self, node: ast.Call, assignments: dict[str, ast.expr]) -> bool:
        """Recognize execute(query.limit(n)) on a single local SELECT. Predicates are still visited."""
        match node:
            case ast.Call(
                func=ast.Attribute(attr="execute"),
                args=[ast.Call(func=ast.Attribute(value=ast.Name(id=name), attr="limit"), args=[ast.Constant(value=n)], keywords=[])],
                keywords=[],
            ) if type(n) is int and n > 0:
                pass
            case _:
                return False
        if not self._binding_scopes or len(self._binding_scopes[-1].get(name, [])) != 1:
            return False
        match assignments.get(name):
            case ast.Call(func=ast.Attribute(value=ast.Call(func=ast.Name(id="select") as constructor), attr="where")):
                return self._imports.get("select") == "sqlalchemy.select" and _reference_bindings_are_proven(
                    constructor, assignments, self._imports, self._binding_scopes, self._path
                )
            case _:
                return False

    def _discovery_select(self, node: ast.Call, assignments: dict[str, ast.expr]) -> bool:
        """Both discovery branches refine the same SELECT on the inspected connection.

        Check every binding, including the two conditional assignments. The
        ordinary comparison visitor still inspects the availability/expiry
        clocks and the transaction owners still need fresh deadline samples.
        """
        key = (self._path, self._symbol())
        if key == ("src/elspeth/core/landscape/scheduler/leases.py", "SchedulerLeaseRepository._candidate_on"):
            # Bind the correlated source sequence and the check of the selected
            # row as well as the query. Only READY consults database time.
            candidates = [fn for fn in ast.walk(self._tree) if isinstance(fn, ast.FunctionDef) and fn.name == "_candidate_on"]
            if len(candidates) != 1 or hashlib.sha256(stable_ast_dump(candidates[0]).encode()).hexdigest() != (
                "a89254c5d5a4063ac72106bca38c1b67ebdb5fd64b6cba14cf8ecf00d15cc960"
            ):
                return False
            shape = (
                "select(token_work_items_table, source.label('source_sequence')).where(items.run_id == run_id, waiting_work_clause(status))",
                "query.where(items.available_at <= read_landscape_decision_time(conn))",
                "query.add_columns(pending_sink_bundle_clause().label('_pending_sink_bundle_complete'))",
                "query.order_by(items.ingest_sequence, items.step_index, items.creation_seq).limit(1)",
                "conn.execute(query)",
            )
            clauses = {
                "rows_table": "elspeth.core.landscape.schema",
                "waiting_work_clause": "elspeth.core.landscape.schema",
                "pending_sink_bundle_clause": "elspeth.core.landscape.schema",
            }
        elif key == ("src/elspeth/core/landscape/scheduler/payloads.py", "SchedulerPayloads.prepare_rotations"):
            shape = (
                "select(token_work_items_table).where(items.run_id == run_id)",
                "query.where(undecided_failed_work_clause())",
                "query.where(items.status == TokenWorkStatus.LEASED.value, items.pending_sink_name.is_(None), "
                "items.lease_owner.is_distinct_from(expired_peer_of), "
                "or_(items.lease_expires_at < read_landscape_decision_time(conn), "
                "held_by_departed_clause(read_departed_holders(conn, run_id=run_id))))",
                "conn.execute(query)",
            )
            clauses = {
                "undecided_failed_work_clause": "elspeth.core.landscape.schema",
                "held_by_departed_clause": "elspeth.core.landscape.scheduler.ended_leases",
                "read_departed_holders": "elspeth.core.landscape.scheduler.ended_leases",
                "or_": "sqlalchemy",
            }
        else:
            return False
        if len(self._binding_scopes[-1].get("query", [])) != len(shape) - 1 or ast.unparse(node) != shape[-1]:
            return False
        query_values = sorted(
            (
                stmt
                for stmt in ast.walk(self._tree)
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and stmt.targets[0] in self._binding_scopes[-1]["query"]
            ),
            key=lambda stmt: stmt.lineno,
        )
        if tuple(ast.unparse(stmt.value) for stmt in query_values) != shape[:-1] or query_values[-1].lineno >= node.lineno:
            return False
        origins = {
            "select": "sqlalchemy.select",
            "read_landscape_decision_time": "elspeth.core.landscape.database_clock.read_landscape_decision_time",
            "token_work_items_table": "elspeth.core.landscape.schema.token_work_items_table",
            "TokenWorkStatus": "elspeth.contracts.scheduler.TokenWorkStatus",
            **{clause: f"{module}.{clause}" for clause, module in clauses.items()},
        }
        return all(
            self._imports.get(name) == expected
            and _reference_bindings_are_proven(
                ast.Name(id=name, ctx=ast.Load()), assignments, self._imports, self._binding_scopes, self._path
            )
            for name, expected in origins.items()
        )

    def visit_Call(self, node: ast.Call) -> None:
        called = self._call_terminal(node.func)
        dynamic_getattr = (
            isinstance(node.func, ast.Call)
            and _terminal_name(node.func.func) in {"getattr", "__getattribute__"}
            and (
                (
                    _terminal_name(node.func.func) == "getattr"
                    and (len(node.func.args) < 2 or not isinstance(node.func.args[1], ast.Constant))
                )
                or (
                    _terminal_name(node.func.func) == "__getattribute__"
                    and (not node.func.args or not isinstance(node.func.args[0], ast.Constant))
                )
            )
        )
        if (
            dynamic_getattr
            and node.func.args
            and (_looks_like_authority_receiver(node.func.args[0]) or self._sensitive())
            and (node.args or node.keywords)
        ):
            self._emit(node, "dynamic-authority-getattr", ast.unparse(node.func))
            for argument in (*node.args, *(keyword.value for keyword in node.keywords)):
                for source in sorted(self._clock_sources(argument) & {"caller", "forensic", "process"}):
                    self._emit(argument, f"{source}-clock-authority", "dynamic getattr")
        if called in self._authority_terminals:
            for argument in node.args:
                if isinstance(argument, ast.Starred):
                    self._emit(argument, "dynamic-authority-args", called)
                    continue
                if "sessions" in self._clock_domains(argument):
                    self._emit(node, "cross-database-clock-forwarding", "sessions -> landscape")
                if self._clock_sources(argument) & {"caller", "forensic", "process"} or self._forwarded_absolute_parameters(argument):
                    self._emit(argument, "caller-clock-positional-forwarding", called)
            for keyword in node.keywords:
                if "sessions" in self._clock_domains(keyword.value):
                    self._emit(node, "cross-database-clock-forwarding", "sessions -> landscape")
                if keyword.arg is not None and (
                    self._clock_sources(keyword.value) & {"caller", "forensic", "process"}
                    or self._forwarded_absolute_parameters(keyword.value)
                ):
                    self._emit(keyword.value, "caller-clock-forwarding", called)
                elif keyword.arg is None and self._mapping_contains_clock(keyword.value):
                    self._emit(keyword.value, "caller-clock-kwargs-escape", called)
                elif keyword.arg is None and _mapping_items(keyword.value, self._current_assignments(keyword.value)) is None:
                    self._emit(keyword.value, "dynamic-authority-kwargs", called)

        if called == "values":
            assignments = self._current_assignments(node)
            for keyword in node.keywords:
                if keyword.arg in _AUTHORITY_DEADLINES and not (isinstance(keyword.value, ast.Constant) and keyword.value.value is None):
                    self._emit_authority_time_sources(keyword.value, detail=keyword.arg)
                elif keyword.arg is None:
                    items = _mapping_items(keyword.value, assignments)
                    if items is not None:
                        for key, value in items:
                            if key in _AUTHORITY_DEADLINES and not (isinstance(value, ast.Constant) and value.value is None):
                                self._emit_authority_time_sources(value, detail=key)
                    elif _targets_authority_table(node, assignments):
                        self._emit(keyword.value, "dynamic-authority-mapping", ast.unparse(keyword.value))
            for argument in node.args:
                items = _mapping_items(argument, assignments)
                if items is None:
                    if _targets_authority_table(node, assignments):
                        self._emit(argument, "dynamic-authority-mapping", ast.unparse(argument))
                    continue
                for key, value in items:
                    if key in _AUTHORITY_DEADLINES and not (isinstance(value, ast.Constant) and value.value is None):
                        self._emit_authority_time_sources(value, detail=key)

        assignments = self._current_assignments(node)
        if called == "on_conflict_do_update":
            for keyword in node.keywords:
                if keyword.arg == "set_":
                    self._emit_execution_parameter_clocks(keyword.value, assignments, authority_table=True)
        if (
            called == "execute"
            and node.args
            and _is_sqlalchemy_statement_expression(
                node.args[0], assignments, self._imports, set().union(*self._all_parameter_stack), self._binding_scopes, self._path
            )
        ):
            authority_table = self._sensitive() and _references_authority_table(node.args[0], assignments, self._imports)
            for payload in (*node.args[1:], *(keyword.value for keyword in node.keywords if keyword.arg == "parameters")):
                self._emit_execution_parameter_clocks(payload, assignments, authority_table=authority_table)
        if _sqlalchemy_ordering_callable(node.func, assignments, node.args):
            compared = ast.copy_location(
                ast.Tuple(elts=[*_bound_callable_arguments(node.func, assignments), *node.args], ctx=ast.Load()),
                node,
            )
            self._emit_authority_time_sources(compared, detail=ast.unparse(node))

        raw_terminal = _resolved_terminal(node.func, assignments)
        if _raw_sql_deadline_mutation(node, assignments):
            payload = ast.copy_location(
                ast.Tuple(elts=list(node.args[1:]) + [keyword.value for keyword in node.keywords], ctx=ast.Load()),
                node,
            )
            self._emit_authority_time_sources(
                payload,
                detail="raw SQL deadline mutation",
                database_authoritative=_raw_sql_database_clock(node, assignments),
            )
        elif (
            raw_terminal in {"exec_driver_sql", "execute"}
            and node.args
            and _static_sql_text(node.args[0], assignments) is None
            and not _is_sqlalchemy_statement_expression(
                node.args[0], assignments, self._imports, set().union(*self._all_parameter_stack), self._binding_scopes, self._path
            )
            and not self._bounded_select(node, assignments)
            and not self._discovery_select(node, assignments)
        ):
            payload = ast.copy_location(
                ast.Tuple(elts=list(node.args[1:]) + [keyword.value for keyword in node.keywords], ctx=ast.Load()),
                node,
            )
            payload_sources = self._clock_sources(payload)
            if self._sensitive() or payload_sources & {"caller", "forensic", "process", "unresolved"}:
                self._emit(node, "dynamic-authority-raw-sql", ast.unparse(node.args[0]))
                self._emit_authority_time_sources(payload, detail="dynamic raw SQL")

        if called in {"FollowerProcessor", "RunHeartbeatThread"}:
            for keyword in node.keywords:
                if keyword.arg == "now_fn":
                    self._emit(keyword.value, "injected-process-clock", called)

        called_text = ast.unparse(node.func).lower()
        target_domain = "sessions" if "session" in called_text else "landscape" if "landscape" in called_text else None
        if target_domain is not None:
            for argument in (*node.args, *(keyword.value for keyword in node.keywords)):
                for argument_domain in self._clock_domains(argument) - {target_domain}:
                    self._emit(node, "cross-database-clock-forwarding", f"{argument_domain} -> {target_domain}")
        self.generic_visit(node)

    def _emit_execution_parameter_clocks(
        self,
        payload: ast.expr,
        assignments: dict[str, ast.expr],
        *,
        authority_table: bool,
        seen: frozenset[str] = frozenset(),
    ) -> None:
        if isinstance(payload, ast.Name):
            if payload.id in seen:
                if authority_table:
                    self._emit(payload, "dynamic-authority-mapping", "cyclic execution parameters")
                return
            seen = seen | {payload.id}
        resolved = _resolved_expression(payload, assignments)
        if isinstance(resolved, (ast.List, ast.Tuple)):
            for item in resolved.elts:
                self._emit_execution_parameter_clocks(item, assignments, authority_table=authority_table, seen=seen)
            return
        if isinstance(resolved, ast.ListComp):
            self._emit_execution_parameter_clocks(resolved.elt, assignments, authority_table=authority_table, seen=seen)
            return
        unproven_dict = any(
            isinstance(candidate, ast.Call)
            and _terminal_name(candidate.func) == "dict"
            and (
                self._qualified(candidate.func) not in {"dict", "builtins.dict"}
                or not _reference_bindings_are_proven(candidate.func, assignments, self._imports, self._binding_scopes, self._path)
            )
            for candidate in ast.walk(resolved)
        )
        items = None if unproven_dict else _mapping_items(resolved, assignments)
        if items is None:
            if authority_table:
                self._emit(payload, "dynamic-authority-mapping", ast.unparse(payload))
            return
        for key, value in items:
            if key in _AUTHORITY_DEADLINES and not (isinstance(value, ast.Constant) and value.value is None):
                self._emit_authority_time_sources(value, detail=key)

    def _mapping_contains_clock(self, node: ast.expr, *, seen: frozenset[str] = frozenset()) -> bool:
        if isinstance(node, ast.Dict):
            return any(
                isinstance(key, ast.Constant) and isinstance(key.value, str) and _name_has_clock_marker(key.value)
                for key in node.keys
                if key is not None
            ) or any(bool(self._clock_sources(value) & {"caller", "forensic", "process"}) for value in node.values)
        if isinstance(node, ast.Name) and node.id not in seen:
            value = self._lookup_assignment(node.id, at_node=node)
            return value is not None and self._mapping_contains_clock(value, seen=seen | {node.id})
        if isinstance(node, ast.Call) and _terminal_name(node.func) == "dict":
            return any(keyword.arg is not None and _name_has_clock_marker(keyword.arg) for keyword in node.keywords)
        return False

    def visit_Compare(self, node: ast.Compare) -> None:
        assignments = self._current_assignments(node)
        expressions = (node.left, *node.comparators)
        names = set().union(*(_identifier_names(_resolved_expression(expression, assignments)) for expression in expressions))
        if names & _AUTHORITY_DEADLINES and any(isinstance(operator, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for operator in node.ops):
            self._emit_authority_time_sources(node, detail=ast.unparse(node))
        domains = set().union(*(self._clock_domains(expression) for expression in (node.left, *node.comparators)))
        if len(domains) > 1:
            self._emit(node, "cross-database-clock-comparison", ast.unparse(node))
        self.generic_visit(node)

    def scan(self) -> tuple[ClockViolation, ...]:
        self.visit(self._tree)
        return tuple(sorted(set(self.violations)))


def _scan_source(source: str, *, path: str = "<mutation>") -> tuple[ClockViolation, ...]:
    return _ClockScanner(source, path=path).scan()


def _scan_sources(sources: dict[str, str]) -> tuple[ClockViolation, ...]:
    violations: list[ClockViolation] = []
    boundaries = _discover_authority_boundaries(sources)
    terminals = frozenset(boundary.symbol.rsplit(".", 1)[-1] for boundary in boundaries)
    process_callables, database_callables, unresolved_callables = _clock_returning_references(sources)
    sessions_callables, landscape_callables = _clock_domain_returning_references(sources)
    proven_database_parameters = (
        frozenset(
            {("src/elspeth/core/landscape/run_coordination_repository.py", "RunCoordinationRepository._insert_worker_row", "database_now")}
        )
        if _worker_registration_sources_are_proven(sources)
        else frozenset()
    )
    export_proven = _export_renewal_sources_are_proven(sources)
    if export_proven:
        proven_database_parameters |= {(_COORDINATION_SOURCE, "_live_export", "now")}
    for relative, source in sources.items():
        violations.extend(
            _ClockScanner(
                source,
                path=relative,
                authority_terminals=terminals,
                external_process_callables=process_callables,
                external_database_callables=database_callables,
                external_unresolved_callables=unresolved_callables,
                external_sessions_callables=sessions_callables,
                external_landscape_callables=landscape_callables,
                proven_database_parameters=proven_database_parameters,
                export_renewal_proven=export_proven and relative == _COORDINATION_SOURCE,
            ).scan()
        )
    forensic_transfers = (
        _reviewed_call_created_at_transfers(sources) | _reviewed_source_row_transfers(sources) | _reviewed_dispatch_transfers(sources)
    )
    return tuple(sorted(set(violations) - forensic_transfers))


def _reviewed_source_row_transfers(sources: dict[str, str]) -> set[ClockViolation]:
    """One prepared row carries its creation time into the audit INSERTs.

    The receiving writer runs under a seat that this transaction verified and
    extended with database time before it reads the record. Require all four exact producer/consumer
    bodies, including the INSERT mapping, and only the prepared keyword.
    """
    path = "src/elspeth/core/landscape/data_flow/tokens.py"
    if path not in sources:
        return set()
    reviewed = {
        "RowTokenRepository.prepare_source_row": "4136ce4c3ee7b0eff750b94ff7f5ca80d1cac553d3cf2b77efdb79b0ddbc3b11",
        "RowTokenRepository._row_insert_values": "2d83178df19d86c4ef41095c7ea6bff79947b88a2fb485c503771967fe07139b",
        "RowTokenRepository.create_row_with_token": "5baf2a2831cfb96e8efe4963fa40cd69eaf5bd24b47a27b787dbbe82e2c116b8",
        "RowTokenRepository.insert_row_with_token_on": "cab699018155819c44ff81f260bdd7e2a44837b4ec69f14d4c10c7a7026760f7",
    }
    records = [row for row in _function_records({path: sources[path]}) if row.symbol in reviewed]
    if len(records) != len(reviewed) or {row.symbol for row in records} != reviewed.keys():
        return set()
    if any(hashlib.sha256(stable_ast_dump(row.node).encode()).hexdigest() != reviewed[row.symbol] for row in records):
        return set()
    return {
        ClockViolation(path, row.symbol, keyword.value.lineno, "caller-clock-forwarding", "insert_row_with_token_on")
        for row in records
        if row.symbol == "RowTokenRepository.create_row_with_token"
        for call in ast.walk(row.node)
        if isinstance(call, ast.Call) and _terminal_name(call.func) == "insert_row_with_token_on"
        for keyword in call.keywords
        if keyword.arg == "prepared" and isinstance(keyword.value, ast.Name) and keyword.value.id == "prepared"
    }


def _reviewed_dispatch_transfers(sources: dict[str, str]) -> set[ClockViolation]:
    """The two facades pass CallAdmission unchanged to the explicit begin_call signature.

    Dispatch has no clock allowance. Pin its body to keep the fence independent
    of process time. The sink's identically named settlement method writes
    timing evidence on an already held connection.
    Review both ends of each transfer again if any of those bodies change.
    """
    owners = {
        "CallAuditRepository": "src/elspeth/core/landscape/execution/calls.py",
        "ExecutionRepository": "src/elspeth/core/landscape/execution_repository.py",
        "PluginAuditWriterAdapter": "src/elspeth/core/landscape/plugin_audit_writer.py",
        "SinkEffectLifecycle": "src/elspeth/core/landscape/execution/sink_effect_lifecycle.py",
    }
    reviewed = {
        "CallAuditRepository._dispatch_transaction": "c28630eacb3559af68a4134504d3c6b63c15c52cbd2254870925c090eba047e7",
        "CallAuditRepository.begin_call": "e3a4a92c2d6c3e5087145b47e2e30a52ff4cf1c0a8d38aff71483e198b384067",
        "CallAuditRepository._settle_call": "37ca819f5cde4894e667cd8e9a8b8848bb64592b22bb42f0c44ba321fe8472de",
        "CallAuditRepository._settle_on": "76b580f1e87ddc0045ba8282a333bf42aea130b9ba47f29e94bf9304770463fd",
        "SinkEffectLifecycle.record_attempt_result": "6de2d47cd302dbb728308a86763a610a6f5e8566f8ea02bba7dfc5ab9e2efc9a",
        "SinkEffectLifecycle.mark_response_lost": "bfb4a8ac20bb3080faf4246e86c472650aec04fed534488559995b00047f1569",
        "SinkEffectLifecycle._settle_call": "acec5082433e5cf5fbab378d9fafc6e799c3d8b2a989fbf328a8d2560a3c72b3",
        "SinkEffectLifecycle._insert_call": "940491147696d79c8c84ccd2b1592e3cc2512819d2c4bad3633a31a228230170",
        "ExecutionRepository.begin_call": "62c04a4493031655c794c311b40b0d3bc4017081694ee39b342b41f0dabccfa4",
        "PluginAuditWriterAdapter.begin_call": "72f3f10db3a476cbcd0f87430829e3c5309689aef97b4a600e820d9f74b84673",
    }
    if not set(owners.values()) <= sources.keys():
        return set()
    records = [r for r in _function_records({p: sources[p] for p in owners.values()}) if r.symbol in reviewed]
    if len(records) != len(reviewed) or {r.symbol for r in records} != reviewed.keys():
        return set()
    transfers: set[ClockViolation] = set()
    for record in records:
        owner, method = record.symbol.split(".")
        if record.path != owners[owner] or hashlib.sha256(stable_ast_dump(record.node).encode()).hexdigest() != reviewed[record.symbol]:
            return set()
        for call in ast.walk(record.node):
            if not isinstance(call, ast.Call):
                continue
            name = _terminal_name(call.func)
            if name == "begin_call" and method == "begin_call":
                [argument] = call.keywords
                transfers.add(ClockViolation(record.path, record.symbol, argument.value.lineno, "dynamic-authority-kwargs", name))
            elif name == "_settle_call" and owner == "SinkEffectLifecycle":
                for keyword in call.keywords:
                    if keyword.arg == "timestamp" or (keyword.arg == "latency_ms" and method == "mark_response_lost"):
                        transfers.add(ClockViolation(record.path, record.symbol, keyword.value.lineno, "caller-clock-forwarding", name))
    return transfers


def _reviewed_call_created_at_transfers(sources: dict[str, str]) -> set[ClockViolation]:
    """Exact audit-only timestamp forwards; custody still uses the callee's DB fence.

    Pin both facades and the complete final callee. Any new authority use,
    changed receiver, or altered forwarding body withdraws this admission.
    """
    # Both adapters forward effect_class. One timestamp records creation and
    # settlement of the finished call, still under the database-time fence.
    # The journal receives prepared call data and, after insertion, materialized references.
    reviewed = {
        (
            "src/elspeth/core/landscape/execution/calls.py",
            "CallAuditRepository.record_operation_call",
        ): "53cff88f92b97df43dd544469cdd3200f904628b3dfdfa6068b7cd0c9edb02c2",
        (
            "src/elspeth/core/landscape/execution_repository.py",
            "ExecutionRepository.record_operation_call",
        ): "b2ab0f781c454a1eff919da6e500be9707817e3e22701a3acb2159221bf0895d",
        (
            "src/elspeth/core/landscape/plugin_audit_writer.py",
            "PluginAuditWriterAdapter.record_operation_call",
        ): "579fe62d104476cf83381de53f042896d604a966abbf1908c12e44aa1de60e4f",
    }
    paths = {path for path, _symbol in reviewed}
    if not paths <= sources.keys():
        return set()
    records = {
        (record.path, record.symbol): record
        for record in _function_records({path: sources[path] for path in paths})
        if (record.path, record.symbol) in reviewed
    }
    if records.keys() != reviewed.keys() or any(
        hashlib.sha256(stable_ast_dump(records[key].node).encode()).hexdigest() != digest for key, digest in reviewed.items()
    ):
        return set()
    return {
        ClockViolation(record.path, record.symbol, keyword.value.lineno, "caller-clock-forwarding", "record_operation_call")
        for record in records.values()
        if record.symbol != "CallAuditRepository.record_operation_call"
        for call in ast.walk(record.node)
        if isinstance(call, ast.Call) and _terminal_name(call.func) == "record_operation_call"
        for keyword in call.keywords
        if keyword.arg == "created_at" and isinstance(keyword.value, ast.Name) and keyword.value.id == "created_at"
    }


def _scan_production(paths: Iterable[str] | None = None) -> tuple[ClockViolation, ...]:
    relative_paths = tuple(
        paths
        if paths is not None
        else (
            relative
            for source_file in iter_gate_files(_ROOT / "src/elspeth")
            if (relative := source_file.relative_to(_ROOT).as_posix()).startswith(_AUTHORITY_SCOPE_PREFIXES)
        )
    )
    sources = {relative: (_ROOT / relative).read_text(encoding="utf-8") for relative in relative_paths}
    return _scan_sources(sources)


def _relative_import_module(path: str, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    module = _module_name(path) or ""
    package = module if path.endswith("/__init__.py") else module.rsplit(".", 1)[0]
    package_parts = package.split(".") if package else []
    keep = max(0, len(package_parts) - (node.level - 1))
    prefix = package_parts[:keep]
    if node.module:
        prefix.extend(node.module.split("."))
    return ".".join(prefix)


def _sessions_import_violations(sources: dict[str, str]) -> tuple[str, ...]:
    forbidden_prefixes = ("elspeth.web.coordination", "elspeth.web.sessions")
    dependencies: dict[str, set[str]] = {}
    direct_details: dict[str, list[str]] = {}
    for relative, source in sorted(sources.items()):
        module_name = _module_name(relative)
        if module_name is None:
            continue
        tree = ast.parse(source, filename=relative)
        module_dependencies = dependencies.setdefault(module_name, set())
        details = direct_details.setdefault(module_name, [])
        import_module_aliases = {"__import__"}
        importlib_aliases = {"importlib"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = _relative_import_module(relative, node)
                origins = {module, *(f"{module}.{alias.name}" for alias in node.names)}
                module_dependencies.update(origins)
                if node.module == "importlib":
                    import_module_aliases.update(alias.asname or alias.name for alias in node.names if alias.name == "import_module")
                details.extend(f"{relative}:{node.lineno} {origin}" for origin in origins if origin.startswith(forbidden_prefixes))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    module_dependencies.add(alias.name)
                    if alias.name == "importlib":
                        importlib_aliases.add(alias.asname or alias.name)
                    if alias.name.startswith(forbidden_prefixes):
                        details.append(f"{relative}:{node.lineno} {alias.name}")
        assignments = _local_assignments(
            ast.FunctionDef(
                name="<module>",
                args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
                body=tree.body,
                decorator_list=[],
            )
        )
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            resolved_func = _normalized_callable(node.func, assignments)
            terminal = _terminal_name(resolved_func)
            qualified = _attribute_chain(resolved_func)
            is_loader = (
                terminal in import_module_aliases
                or terminal == "__import__"
                or (
                    qualified is not None
                    and qualified.rsplit(".", 1)[-1] == "import_module"
                    and qualified.split(".", 1)[0] in importlib_aliases
                )
            )
            loader_arguments = (*_bound_callable_arguments(node.func, assignments), *node.args)
            imported = _static_sql_text(loader_arguments[0], assignments) if loader_arguments else None
            if is_loader and imported is not None:
                if imported.startswith("."):
                    package_keyword = next((keyword.value for keyword in node.keywords if keyword.arg == "package"), None)
                    package = _static_sql_text(package_keyword, assignments) if package_keyword is not None else None
                    if package is not None:
                        level = len(imported) - len(imported.lstrip("."))
                        package_parts = package.split(".")
                        prefix = package_parts[: max(0, len(package_parts) - (level - 1))]
                        suffix = imported.lstrip(".")
                        imported = ".".join((*prefix, *(suffix.split(".") if suffix else ())))
                if terminal == "__import__":
                    fromlist = next((keyword.value for keyword in node.keywords if keyword.arg == "fromlist"), None)
                    if isinstance(fromlist, (ast.List, ast.Tuple)):
                        imported_names = [
                            item.value for item in fromlist.elts if isinstance(item, ast.Constant) and isinstance(item.value, str)
                        ]
                        if any(f"{imported}.{name}".startswith(forbidden_prefixes) for name in imported_names):
                            imported = next(
                                f"{imported}.{name}" for name in imported_names if f"{imported}.{name}".startswith(forbidden_prefixes)
                            )
                module_dependencies.add(imported)
                if imported.startswith(forbidden_prefixes):
                    details.append(f"{relative}:{node.lineno} {imported}")

    tainted = {module for module, details in direct_details.items() if details}
    changed = True
    while changed:
        changed = False
        for module, imported in dependencies.items():
            if module in tainted:
                continue
            if any(dependency == taint or dependency.startswith(f"{taint}.") for dependency in imported for taint in tainted):
                tainted.add(module)
                changed = True

    violations: list[str] = []
    for relative in sorted(sources):
        if not relative.startswith(("src/elspeth/core/landscape/", "src/elspeth/core/checkpoint/")):
            continue
        module = _module_name(relative)
        if module not in tainted:
            continue
        details = direct_details.get(module) or [f"{relative}:1 transitive Sessions clock reexport"]
        violations.extend(details)
    return tuple(violations)


def _clock_boundary_inventory() -> tuple[ClockBoundary, ...]:
    sources = {
        source_file.relative_to(_ROOT).as_posix(): source_file.read_text(encoding="utf-8")
        for source_file in iter_gate_files(_ROOT / "src/elspeth")
    }
    return _discover_authority_boundaries(sources)


def _format_violations(violations: Sequence[ClockViolation]) -> str:
    return "\n".join(f"{item.path}:{item.line} {item.symbol}: {item.kind} ({item.detail})" for item in violations)


def _function(tree: ast.AST, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    matches = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name]
    assert len(matches) == 1, f"expected exactly one {name}, found {len(matches)}"
    return matches[0]


def _connection_execute_calls(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "conn"
        and node.func.attr in {"exec_driver_sql", "execute"}
    ]


def _executable_statements(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
    return [
        statement
        for statement in function.body
        if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str))
    ]


def _full_token_predicates(statement: ast.AST) -> set[tuple[str, str]]:
    predicates: set[tuple[str, str]] = set()
    candidates: tuple[ast.AST, ...]
    if isinstance(statement, ast.Call) and _terminal_name(statement.func) == "and_":
        candidates = tuple(statement.args)
    else:
        candidates = (statement,)
    for candidate in candidates:
        if not isinstance(candidate, ast.Compare) or len(candidate.ops) != 1 or not isinstance(candidate.ops[0], ast.Eq):
            continue
        operands = (candidate.left, candidate.comparators[0])
        chains = [_attribute_chain(operand) for operand in operands]
        if all(chain is not None for chain in chains):
            left_chain, right_chain = (chain for chain in chains if chain is not None)
            if left_chain.startswith("run_coordination_table.c.") and right_chain.startswith("token."):
                predicates.add((left_chain.rsplit(".", 1)[-1], right_chain.rsplit(".", 1)[-1]))
            if right_chain.startswith("run_coordination_table.c.") and left_chain.startswith("token."):
                predicates.add((right_chain.rsplit(".", 1)[-1], left_chain.rsplit(".", 1)[-1]))
    return predicates


def _statement_chain(statement: ast.expr) -> tuple[ast.Call | None, dict[str, list[ast.Call]]]:
    methods: dict[str, list[ast.Call]] = {}
    cursor = statement
    while isinstance(cursor, ast.Call) and isinstance(cursor.func, ast.Attribute):
        methods.setdefault(cursor.func.attr, []).append(cursor)
        cursor = cursor.func.value
    return (cursor if isinstance(cursor, ast.Call) else None), methods


def _deadline_expression_is_database_authoritative(
    expression: ast.expr,
    verify: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[bool, bool]:
    def is_database_clock(node: ast.expr) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "func"
            and node.func.attr in {"current_timestamp", "transaction_timestamp"}
            and not node.args
            and not node.keywords
        )

    def is_duration(node: ast.expr) -> bool:
        return (isinstance(node, ast.Name) and node.id == "window_seconds") or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "timedelta"
            and not node.args
            and len(node.keywords) == 1
            and node.keywords[0].arg == "seconds"
            and isinstance(node.keywords[0].value, ast.Name)
            and node.keywords[0].value.id == "window_seconds"
        )

    def is_database_deadline(node: ast.expr) -> bool:
        if isinstance(node, ast.IfExp):
            return is_database_deadline(node.body) and is_database_deadline(node.orelse)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return (is_database_clock(node.left) and is_duration(node.right)) or (is_database_clock(node.right) and is_duration(node.left))
        if isinstance(node, ast.Call) and _is_canonical_sqlite_strftime(node) and len(node.args) == 3:
            return True
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "func"
            and node.func.attr == "datetime"
            and len(node.args) == 2
            and not node.keywords
            and is_database_clock(node.args[0])
            and _is_positive_seconds_modifier(node.args[1])
        )

    database_time = is_database_deadline(expression)
    rendered = ast.unparse(expression).lower()
    parameter_names = {
        parameter.arg
        for parameter in (*verify.args.posonlyargs, *verify.args.args, *verify.args.kwonlyargs)
        if parameter.arg not in _NON_CLOCK_CONTEXT_PARAMETERS
        and not parameter.arg.endswith("_id")
        and parameter.arg != "window_seconds"
        and (parameter.arg.lower() in _NEUTRAL_ABSOLUTE_NAMES or not any(marker in parameter.arg.lower() for marker in _DURATION_MARKERS))
    }
    caller_or_process = bool(_identifier_names(expression) & parameter_names) or any(
        process_clock in rendered for process_clock in _PROCESS_CLOCKS
    )
    return database_time, caller_or_process


def _first_fence_dependency_is_rebound(
    tree: ast.Module,
    name: str,
    scopes: Sequence[ast.FunctionDef | ast.AsyncFunctionDef],
) -> bool:
    def import_binds(candidate: ast.AST) -> bool:
        if isinstance(candidate, ast.Import):
            return any((alias.asname or alias.name.split(".")[0]) == name for alias in candidate.names)
        if isinstance(candidate, ast.ImportFrom):
            return any((alias.asname or alias.name) == name for alias in candidate.names)
        return False

    direct_module_imports = sum(import_binds(statement) for statement in tree.body)
    module_bindings = _local_assignments(
        ast.FunctionDef(
            name="<module>",
            args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
            body=tree.body,
            decorator_list=[],
        )
    )

    def call_rebinds(call: ast.Call) -> bool:
        if _terminal_name(call.func) in {"eval", "exec"}:
            return True
        if (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "update"
            and isinstance(call.func.value, ast.Call)
            and _terminal_name(call.func.value.func) in {"globals", "locals", "vars"}
        ):
            if any(keyword.arg == name for keyword in call.keywords):
                return True
            for argument in (*call.args, *(keyword.value for keyword in call.keywords if keyword.arg is None)):
                items = _mapping_items(argument, module_bindings)
                if items is None or any(key == name for key, _value in items):
                    return True
        if isinstance(call.func, ast.Attribute) and call.func.attr == "__setitem__" and isinstance(call.func.value, ast.Call):
            return (
                _terminal_name(call.func.value.func) in {"globals", "locals", "vars"}
                and len(call.args) >= 2
                and _resolved_mapping_key(call.args[0], module_bindings) == name
            )
        if _terminal_name(call.func) == "setitem" and len(call.args) >= 3 and isinstance(call.args[0], ast.Call):
            return (
                _terminal_name(call.args[0].func) in {"globals", "locals", "vars"}
                and _resolved_mapping_key(call.args[1], module_bindings) == name
            )
        return (
            _terminal_name(call.func) == "setattr"
            and len(call.args) >= 3
            and _resolved_mapping_key(call.args[1], module_bindings) == name
            and ("sys.modules" in ast.unparse(call.args[0]) or "__name__" in ast.unparse(call.args[0]))
        )

    def target_rebinds(target: ast.expr) -> bool:
        return name in _assigned_names(target) or (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Call)
            and isinstance(target.value.func, ast.Name)
            and target.value.func.id in {"globals", "locals", "vars"}
            and _resolved_mapping_key(target.slice, module_bindings) == name
        )

    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and statement.name == name:
            return True
        targets: tuple[ast.expr, ...] = ()
        if isinstance(statement, ast.Assign):
            targets = tuple(statement.targets)
        elif isinstance(statement, (ast.AnnAssign, ast.AugAssign)):
            targets = (statement.target,)
        if any(target_rebinds(target) for target in targets):
            return True
        if import_binds(statement):
            if direct_module_imports > 1:
                return True
            continue
        if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and any(
            import_binds(candidate) for candidate in ast.walk(statement)
        ):
            return True
        if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and any(
            (isinstance(candidate, ast.Name) and isinstance(candidate.ctx, ast.Store) and candidate.id == name)
            or (isinstance(candidate, (ast.MatchAs, ast.MatchStar)) and candidate.name == name)
            for candidate in ast.walk(statement)
        ):
            return True
        if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and any(
            call_rebinds(candidate) for candidate in ast.walk(statement) if isinstance(candidate, ast.Call)
        ):
            return True
    for scope in scopes:
        parameters = {
            argument.arg
            for argument in (
                *scope.args.posonlyargs,
                *scope.args.args,
                *scope.args.kwonlyargs,
                *((scope.args.vararg,) if scope.args.vararg is not None else ()),
                *((scope.args.kwarg,) if scope.args.kwarg is not None else ()),
            )
        }
        if (
            name in parameters
            or any(import_binds(candidate) for candidate in ast.walk(scope))
            or any(
                (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == name)
                or (isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name == name)
                or (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and target_rebinds(node))
                for node in ast.walk(scope)
            )
        ):
            return True
        if any(call_rebinds(candidate) for candidate in ast.walk(scope) if isinstance(candidate, ast.Call)):
            return True
    return False


# SQLAlchemy's SQLite DateTime storage format. A fence deadline written with
# ``strftime`` in exactly this format (fraction included) compares byte-for-byte
# against a bound ``datetime`` of the same instant; ``CURRENT_TIMESTAMP`` alone
# is fractionless text that sorts before such a bound value.
_SQLITE_STORAGE_FORMAT = "%Y-%m-%d %H:%M:%S.000000"


def _is_canonical_sqlite_strftime(call: ast.Call) -> bool:
    """``func.strftime(<storage format>, func.current_timestamp()[, '+N seconds'])`` and nothing else."""
    return (
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "func"
        and call.func.attr == "strftime"
        and not call.keywords
        and len(call.args) in {2, 3}
        and isinstance(call.args[0], ast.Constant)
        and call.args[0].value == _SQLITE_STORAGE_FORMAT
        and isinstance(call.args[1], ast.Call)
        and isinstance(call.args[1].func, ast.Attribute)
        and isinstance(call.args[1].func.value, ast.Name)
        and call.args[1].func.value.id == "func"
        and call.args[1].func.attr == "current_timestamp"
        and not call.args[1].args
        and not call.args[1].keywords
        and (len(call.args) == 2 or _is_positive_seconds_modifier(call.args[2]))
    )


def _first_fence_statement_is_effect_free(statement: ast.expr) -> bool:
    for call in (candidate for candidate in ast.walk(statement) if isinstance(candidate, ast.Call)):
        terminal = _terminal_name(call.func)
        if terminal in {"update", "where", "values"}:
            continue
        if (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "func"
            and call.func.attr in {"current_timestamp", "datetime", "transaction_timestamp"}
            and (call.func.attr == "datetime" or not call.args)
            and not call.keywords
        ):
            continue
        if _is_canonical_sqlite_strftime(call):
            continue
        if (
            isinstance(call.func, ast.Name)
            and call.func.id == "timedelta"
            and not call.args
            and len(call.keywords) == 1
            and call.keywords[0].arg == "seconds"
            and isinstance(call.keywords[0].value, ast.Name)
            and call.keywords[0].value.id == "window_seconds"
        ):
            continue
        return False
    return True


def _is_owned_token_refusal_before_fence(statement: ast.stmt, tree: ast.Module, owner: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Recognize only an effect-free nominal rejection before acquiring SQL authority."""
    if not isinstance(statement, ast.If) or statement.orelse or len(statement.body) != 1:
        return False
    expected_test = ast.parse("not isinstance(token, CoordinationToken)", mode="eval").body
    if ast.dump(statement.test) != ast.dump(expected_test):
        return False
    refusal = statement.body[0]
    if not (
        isinstance(refusal, ast.Raise)
        and refusal.cause is None
        and isinstance(refusal.exc, ast.Call)
        and isinstance(refusal.exc.func, ast.Name)
        and refusal.exc.func.id == "TypeError"
        and not refusal.exc.keywords
        and len(refusal.exc.args) == 1
        and isinstance(refusal.exc.args[0], ast.Constant)
        and isinstance(refusal.exc.args[0].value, str)
    ):
        return False
    owned_import = any(
        isinstance(candidate, ast.ImportFrom)
        and candidate.level == 0
        and candidate.module == "elspeth.contracts.coordination"
        and any(alias.name == "CoordinationToken" and alias.asname is None for alias in candidate.names)
        for candidate in tree.body
    )
    if not owned_import:
        return False
    for name in ("CoordinationToken", "isinstance", "TypeError"):
        if _first_fence_dependency_is_rebound(tree, name, (owner,)):
            return False
        if any(
            isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and candidate.name == name
            for candidate in ast.walk(owner)
        ):
            return False
        if any(
            (isinstance(candidate, ast.ExceptHandler) and candidate.name == name)
            or (isinstance(candidate, ast.Name) and isinstance(candidate.ctx, ast.Del) and candidate.id == name)
            for candidate in ast.walk(tree)
        ):
            return False
        if name != "CoordinationToken" and any(
            (isinstance(candidate, ast.ImportFrom) and any((alias.asname or alias.name) == name for alias in candidate.names))
            or (isinstance(candidate, ast.Import) and any((alias.asname or alias.name.split(".")[0]) == name for alias in candidate.names))
            for candidate in ast.walk(tree)
        ):
            return False
    return True


_SCOPED_LEADER_TRANSACTION = """
@contextmanager
def fenced_leader_transaction(engine: Tier1Engine, *, token: CoordinationToken, window_seconds: float, verb: str) -> Iterator[Connection]:
    if not isinstance(token, CoordinationToken):
        raise TypeError("leader fencing requires a CoordinationToken")
    try:
        with begin_write(engine) as conn:
            verify_and_extend_leader_fence(conn, token=token, window_seconds=window_seconds, verb=verb)
            open_fenced_proofs(conn)[_leader_deadline_key(token)] = True
            yield conn
            if has_issued_deadline(conn, key=_leader_deadline_key(token)):
                _renew_leader_deadline_on(conn, token=token, window_seconds=window_seconds, verb=verb)
    except RunLeadershipLostError:
        _record_best_effort_event(engine, run_id=token.run_id, event_type="fence_refusal", worker_id=token.worker_id, leader_epoch=token.leader_epoch, recorded_at=datetime.now(UTC), context={"verb": verb})
        raise
"""


def _scoped_leader_owner(tree: ast.Module, owner: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Require the exact proof registration, yield, renewal and forensic refusal."""
    if not isinstance(owner, ast.FunctionDef) or owner not in tree.body:
        return False
    expected = ast.parse(_SCOPED_LEADER_TRANSACTION).body[0]
    actual = copy.copy(owner)
    actual.body = list(_executable_statements(owner))
    if stable_ast_dump(actual) != stable_ast_dump(expected):
        return False
    bindings = _lexical_binding_sites(tree)
    required = {
        "begin_write": "elspeth.core.landscape.database",
        "open_fenced_proofs": "elspeth.core.landscape.fenced_proofs",
    }
    for name, module in required.items():
        imports = [
            node
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == module
            for alias in node.names
            if alias.name == name and alias.asname is None
        ]
        if len(imports) != 1 or bindings.get(name) != imports:
            return False
    return not bindings.get("type") and not _clock_captured_alias_is_mutated(tree, {*required, "type"})


def _leader_fence_contexts(owner: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.With]:
    return [
        node
        for node in ast.walk(owner)
        if isinstance(node, ast.With)
        and any(isinstance(item.context_expr, ast.Call) and _terminal_name(item.context_expr.func) == "begin_write" for item in node.items)
    ]


def _first_fence_contract_violations(source: str) -> tuple[str, ...]:
    tree = ast.parse(source)
    problems: list[str] = []
    import_origins: dict[str, str] = {}
    if any(isinstance(candidate, ast.ImportFrom) and any(alias.name == "*" for alias in candidate.names) for candidate in ast.walk(tree)):
        problems.append("wildcard-first-fence-import")
    for candidate in ast.walk(tree):
        if isinstance(candidate, ast.ImportFrom) and candidate.module:
            for alias in candidate.names:
                import_origins[alias.asname or alias.name] = f"{candidate.module}.{alias.name}"
        elif isinstance(candidate, ast.Import):
            for alias in candidate.names:
                import_origins[alias.asname or alias.name.split(".")[0]] = alias.name
    verify_matches = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "verify_and_extend_leader_fence"
    ]
    owner_matches = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "fenced_leader_transaction"
    ]
    if len(verify_matches) != 1:
        problems.append("verifier-definition-cardinality")
    if len(owner_matches) != 1:
        problems.append("transaction-owner-cardinality")
    if len(verify_matches) != 1 or len(owner_matches) != 1:
        return tuple(problems)
    verify = verify_matches[0]
    owner = owner_matches[0]
    parameter_names = {parameter.arg for parameter in (*verify.args.posonlyargs, *verify.args.args, *verify.args.kwonlyargs)}
    if any(_name_has_clock_marker(parameter) for parameter in parameter_names):
        problems.append("caller-time-parameter")
    if verify.decorator_list:
        problems.append("decorated-verifier")
    if isinstance(verify, ast.AsyncFunctionDef) or any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in ast.walk(verify)):
        problems.append("async-or-generator-verifier")
    if any(default is not None for function in (verify, owner) for default in (*function.args.defaults, *function.args.kw_defaults)):
        problems.append("effectful-fence-default")
    if owner.decorator_list and not (
        len(owner.decorator_list) == 1
        and isinstance(owner.decorator_list[0], ast.Name)
        and owner.decorator_list[0].id == "contextmanager"
        and import_origins.get("contextmanager") == "contextlib.contextmanager"
    ):
        problems.append("decorated-transaction-owner")

    shadowed = (
        "verify_and_extend_leader_fence"
        in {parameter.arg for parameter in (*owner.args.posonlyargs, *owner.args.args, *owner.args.kwonlyargs)}
        or any(
            (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == "verify_and_extend_leader_fence")
            or (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node is not owner
                and node.name == "verify_and_extend_leader_fence"
            )
            for node in ast.walk(owner)
        )
        or any(
            "verify_and_extend_leader_fence" in _assigned_names(target)
            for statement in tree.body
            for target in (
                tuple(statement.targets)
                if isinstance(statement, ast.Assign)
                else (statement.target,)
                if isinstance(statement, (ast.AnnAssign, ast.AugAssign))
                else ()
            )
        )
        or any(
            (
                isinstance(candidate, ast.ImportFrom)
                and any((alias.asname or alias.name) == "verify_and_extend_leader_fence" for alias in candidate.names)
            )
            or (
                isinstance(candidate, ast.Import)
                and any((alias.asname or alias.name.split(".")[0]) == "verify_and_extend_leader_fence" for alias in candidate.names)
            )
            for candidate in ast.walk(tree)
        )
    )
    if shadowed:
        problems.append("shadowed-verifier")
    dependencies = ["RunLeadershipLostError", "begin_write", "func", "run_coordination_table", "timedelta", "update"]
    if owner.decorator_list:
        dependencies.append("contextmanager")
    for dependency in dependencies:
        if _first_fence_dependency_is_rebound(tree, dependency, (verify, owner)):
            problems.append(f"shadowed-first-fence-dependency:{dependency}")
    expected_origins = {
        "RunLeadershipLostError": "elspeth.contracts.errors.RunLeadershipLostError",
        "begin_write": "elspeth.core.landscape.database.begin_write",
        "contextmanager": "contextlib.contextmanager",
        "func": "sqlalchemy.func",
        "run_coordination_table": "elspeth.core.landscape.schema.run_coordination_table",
        "timedelta": "datetime.timedelta",
        "update": "sqlalchemy.update",
    }
    for dependency, expected_origin in expected_origins.items():
        origin = import_origins.get(dependency)
        if origin is not None and origin != expected_origin:
            problems.append(f"untrusted-first-fence-dependency:{dependency}")

    transactions = _leader_fence_contexts(owner)
    if len(transactions) != 1:
        problems.append("transaction-owner-cardinality")
    else:
        transaction = transactions[0]

        def transaction_path(
            statements: Sequence[ast.stmt],
            *,
            container: ast.AST,
            field: str,
        ) -> list[tuple[Sequence[ast.stmt], int, ast.AST, str]] | None:
            for index, statement in enumerate(statements):
                if statement is transaction:
                    return [(statements, index, container, field)]
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                child_blocks: list[tuple[Sequence[ast.stmt], ast.AST, str]] = []
                for child_field in ("body", "orelse", "finalbody"):
                    child = getattr(statement, child_field, None)
                    if isinstance(child, list) and all(isinstance(item, ast.stmt) for item in child):
                        child_blocks.append((child, statement, child_field))
                if isinstance(statement, (ast.Try, ast.TryStar)):
                    child_blocks.extend((handler.body, handler, "body") for handler in statement.handlers)
                if isinstance(statement, ast.Match):
                    child_blocks.extend((case.body, case, "body") for case in statement.cases)
                for child, child_container, child_field in child_blocks:
                    nested = transaction_path(child, container=child_container, field=child_field)
                    if nested is not None:
                        return [(statements, index, container, field), *nested]
            return None

        path = transaction_path(owner.body, container=owner, field="body")
        unreachable_or_conditional = path is None
        if path is not None:
            for statements, index, container, field in path:
                preceding = statements[:index]
                if any(
                    isinstance(statement, (ast.Return, ast.Raise, ast.If, ast.For, ast.AsyncFor, ast.While, ast.Match))
                    and not _is_owned_token_refusal_before_fence(statement, tree, owner)
                    for statement in preceding
                ):
                    unreachable_or_conditional = True
                if container is owner:
                    continue
                if isinstance(container, (ast.Try, ast.TryStar)) and field == "body":
                    continue
                unreachable_or_conditional = True
        if unreachable_or_conditional:
            problems.append("conditional-or-unreachable-transaction-owner")
        if any(
            isinstance(candidate, ast.If)
            and isinstance(candidate.test, ast.Constant)
            and not candidate.test.value
            and any(descendant is transaction for descendant in ast.walk(candidate))
            for candidate in ast.walk(owner)
        ):
            problems.append("unreachable-transaction-owner")
        transaction_nodes = {id(candidate) for candidate in ast.walk(transaction)}
        if any(
            id(candidate) not in transaction_nodes
            and isinstance(candidate, ast.Call)
            and _terminal_name(candidate.func) in {"begin", "execute"}
            for candidate in ast.walk(owner)
        ):
            problems.append("effect-before-or-outside-transaction")
        if len(transaction.items) != 1:
            problems.append("additional-transaction-context")
        item = transaction.items[0]
        transaction_connection = item.optional_vars.id if isinstance(item.optional_vars, ast.Name) else None
        context = item.context_expr
        exact_context = (
            isinstance(context, ast.Call)
            and isinstance(context.func, ast.Name)
            and context.func.id == "begin_write"
            and len(context.args) == 1
            and isinstance(context.args[0], ast.Name)
            and context.args[0].id == "engine"
            and not context.keywords
            and transaction_connection == "conn"
        )
        if not exact_context:
            problems.append("invalid-transaction-owner")
        if isinstance(context, ast.Call) and any(
            isinstance(candidate, ast.Call) and candidate is not context for argument in context.args for candidate in ast.walk(argument)
        ):
            problems.append("sql-in-transaction-context")
        if not transaction.body:
            problems.append("empty-transaction")
        else:
            first = transaction.body[0]
            valid_verifier_call = (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Call)
                and isinstance(first.value.func, ast.Name)
                and first.value.func.id == "verify_and_extend_leader_fence"
            )
            if not valid_verifier_call:
                problems.append("helper-or-sql-before-fence")
            else:
                expected_keywords = {"token": "token", "verb": "verb", "window_seconds": "window_seconds"}
                actual_keywords = {keyword.arg: keyword.value for keyword in first.value.keywords if keyword.arg is not None}
                exact_call = (
                    transaction_connection is not None
                    and len(first.value.args) == 1
                    and isinstance(first.value.args[0], ast.Name)
                    and first.value.args[0].id == transaction_connection
                    and set(actual_keywords) == set(expected_keywords)
                    and all(
                        isinstance(actual_keywords[key], ast.Name) and actual_keywords[key].id == value
                        for key, value in expected_keywords.items()
                    )
                )
                if not exact_call:
                    problems.append("verifier-connection-mismatch")
            yields = [candidate for candidate in ast.walk(transaction) if isinstance(candidate, (ast.Yield, ast.YieldFrom))]
            owner_yields = [candidate for candidate in ast.walk(owner) if isinstance(candidate, (ast.Yield, ast.YieldFrom))]
            if not (
                len(yields) == 1
                and owner_yields == yields
                and isinstance(yields[0], ast.Yield)
                and isinstance(yields[0].value, ast.Name)
                and yields[0].value.id == "conn"
                and any(isinstance(statement, ast.Expr) and statement.value is yields[0] for statement in transaction.body)
            ):
                problems.append("invalid-transaction-yield")

    statements = _executable_statements(verify)
    if not statements:
        return (*problems, "empty-fence")
    first = statements[0]
    result_name: str | None = None
    execute: ast.Call | None = None
    if (
        isinstance(first, ast.Assign)
        and len(first.targets) == 1
        and isinstance(first.targets[0], ast.Name)
        and isinstance(first.value, ast.Call)
    ):
        result_name = first.targets[0].id
        execute = first.value
    if not (
        execute is not None
        and isinstance(execute.func, ast.Attribute)
        and isinstance(execute.func.value, ast.Name)
        and execute.func.value.id == "conn"
        and execute.func.attr == "execute"
        and len(execute.args) == 1
        and not execute.keywords
    ):
        problems.append("first-effect-not-direct-execute")
        return tuple(problems)

    statement = execute.args[0]
    root, methods = _statement_chain(statement)
    exact_root_update = (
        root is not None
        and isinstance(root.func, ast.Name)
        and root.func.id == "update"
        and len(root.args) == 1
        and isinstance(root.args[0], ast.Name)
        and root.args[0].id == "run_coordination_table"
        and not root.keywords
    )
    nested_sql = [
        candidate
        for candidate in ast.walk(statement)
        if isinstance(candidate, ast.Call) and _terminal_name(candidate.func) in {"delete", "insert", "select", "update"}
    ]
    if not exact_root_update or len(nested_sql) != 1 or nested_sql[0] is not root:
        problems.append("first-effect-not-seat-update")
    if not _first_fence_statement_is_effect_free(statement):
        problems.append("effectful-first-fence-expression")

    where_calls = methods.get("where", [])
    where_arguments = tuple(where_calls[0].args) if len(where_calls) == 1 and not where_calls[0].keywords else ()
    predicates = set().union(*(_full_token_predicates(argument) for argument in where_arguments)) if where_arguments else set()
    exact_predicates = len(where_arguments) == 3 and len(predicates) == 3
    for expected in (("run_id", "run_id"), ("leader_worker_id", "worker_id"), ("leader_epoch", "leader_epoch")):
        if expected not in predicates:
            problems.append(f"missing-full-token-predicate:{expected[0]}")
    if not exact_predicates:
        problems.append("nonexact-token-where")

    values_calls = methods.get("values", [])
    assignments = _local_assignments(verify)
    deadline_values = _deadline_values(values_calls[0], assignments) if len(values_calls) == 1 else ()
    identity_admission = (
        len(values_calls) == 1
        and ast.dump(values_calls[0].keywords[0].value, include_attributes=False)
        == ast.dump(ast.parse("run_coordination_table.c.leader_epoch", mode="eval").body, include_attributes=False)
        if len(values_calls) == 1
        and not values_calls[0].args
        and len(values_calls[0].keywords) == 1
        and values_calls[0].keywords[0].arg == "leader_epoch"
        else False
    )
    if identity_admission:
        problems.extend(_split_leader_issuance_violations(tree, verify, owner))
    elif len(deadline_values) != 1:
        problems.append("missing-database-time-expression")
    else:
        database_time, caller_or_process = _deadline_expression_is_database_authoritative(deadline_values[0], verify)
        if not database_time:
            problems.append("missing-database-time-expression")
        if caller_or_process:
            problems.append("caller-or-process-deadline")

    if len(statements) < 2 or result_name is None or not isinstance(statements[1], ast.If):
        problems.append("missing-cardinality-one-refusal")
    else:
        refusal = statements[1]
        test = refusal.test
        exact_rowcount = (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.NotEq)
            and isinstance(test.left, ast.Attribute)
            and isinstance(test.left.value, ast.Name)
            and test.left.value.id == result_name
            and test.left.attr == "rowcount"
            and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == 1
        )
        first_refusal_statement = next(
            (
                statement
                for statement in refusal.body
                if not (
                    isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str)
                )
            ),
            None,
        )
        raises_lost = (
            isinstance(first_refusal_statement, ast.Raise)
            and isinstance(first_refusal_statement.exc, ast.Call)
            and _terminal_name(first_refusal_statement.exc.func) == "RunLeadershipLostError"
        )
        if not exact_rowcount or not raises_lost:
            problems.append("missing-cardinality-one-refusal")
    return tuple(problems)


_EXPORT_STATUS_RECIPE = """
_TAKEOVER_FLIPPABLE_RUN_STATUSES = (RunStatus.FAILED.value, RunStatus.INTERRUPTED.value)
_IMMUTABLE_SUCCESS_RUN_STATUSES = (RunStatus.COMPLETED.value, RunStatus.COMPLETED_WITH_FAILURES.value, RunStatus.EMPTY.value)
_EXPORT_SEAT_RUN_STATUSES = (*_TAKEOVER_FLIPPABLE_RUN_STATUSES, *_IMMUTABLE_SUCCESS_RUN_STATUSES)
"""

_LEADER_RENEWAL_RECIPE = """
def _utc(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value

def _export_worker(token):
    worker = run_workers_table.c
    return and_(worker.run_id == token.run_id, worker.worker_id == token.worker_id, worker.entry_point == "export")

def _live_export(token, now):
    worker, run = run_workers_table.c, runs_table.c
    return and_(
        run_coordination_table.c.leader_heartbeat_expires_at > now,
        select(worker.worker_id)
        .join(runs_table, run.run_id == worker.run_id)
        .where(
            _export_worker(token),
            worker.status == "active",
            worker.role == "leader",
            worker.heartbeat_expires_at == run_coordination_table.c.leader_heartbeat_expires_at,
            run.status.in_(_EXPORT_SEAT_RUN_STATUSES),
        )
        .exists(),
    )

def _renew_leader_deadline_on(conn, *, token, window_seconds, verb):
    database_now = read_landscape_decision_time(conn)
    expires = database_now + timedelta(seconds=window_seconds)
    export = select(run_workers_table.c.worker_id).where(_export_worker(token)).exists()
    seat, worker = run_coordination_table.c, run_workers_table.c
    member = select(worker.worker_id).where(
        worker.run_id == token.run_id, worker.worker_id == token.worker_id, worker.role == "leader", worker.status == "active"
    )
    ordinary = member.where(worker.entry_point != "export").exists()
    renewed = conn.execute(
        update(run_coordination_table)
        .where(run_coordination_table.c.run_id == token.run_id,
               run_coordination_table.c.leader_worker_id == token.worker_id,
               run_coordination_table.c.leader_epoch == token.leader_epoch,
               ordinary | _live_export(token, database_now))
        .values(leader_heartbeat_expires_at=case((export, seat.leader_heartbeat_expires_at), else_=expires),
                updated_at=case((export, seat.updated_at), else_=database_now))
        .returning(seat.leader_heartbeat_expires_at)
    ).scalar_one_or_none()
    if renewed is None:
        inconsistent = select(seat.run_id).where(
            seat.run_id == token.run_id,
            seat.leader_worker_id == token.worker_id,
            seat.leader_epoch == token.leader_epoch,
            ~member.where(worker.entry_point.is_not(None)).exists(),
        )
        if conn.scalar(inconsistent) is not None:
            raise AuditIntegrityError(f"Leader seat for run {token.run_id!r} has no active run_workers row with its leadership purpose")
        raise RunLeadershipLostError(run_id=token.run_id, worker_id=token.worker_id, leader_epoch=token.leader_epoch, verb=verb)
    record_issued_deadline(conn, key=_leader_deadline_key(token), expires_at=_utc(renewed), window_seconds=window_seconds)
"""

_LEADER_REGISTRATION_RECIPE = """
def _finalize_leader_registration_on(conn, *, token, window_seconds):
    database_now = read_landscape_decision_time(conn)
    expires = database_now + timedelta(seconds=window_seconds)
    seat = conn.execute(
        update(run_coordination_table)
        .where(run_coordination_table.c.run_id == token.run_id,
               run_coordination_table.c.leader_worker_id == token.worker_id,
               run_coordination_table.c.leader_epoch == token.leader_epoch)
        .values(leader_heartbeat_expires_at=expires, updated_at=database_now)
    )
    if seat.rowcount != 1:
        raise RunLeadershipLostError(run_id=token.run_id, worker_id=token.worker_id, leader_epoch=token.leader_epoch, verb="finalize_leader_registration")
    member = conn.execute(
        update(run_workers_table)
        .where(run_workers_table.c.run_id == token.run_id,
               run_workers_table.c.worker_id == token.worker_id,
               run_workers_table.c.role == "leader",
               run_workers_table.c.status == "active")
        .values(heartbeat_expires_at=expires)
    )
    if member.rowcount != 1:
        raise AuditIntegrityError(f"Newly registered leader {token.worker_id!r} has no active same-run leader membership")
    record_issued_deadline(conn, key=_leader_deadline_key(token), expires_at=expires, window_seconds=window_seconds)
    record_issued_deadline(conn, key=_worker_deadline_key(run_id=token.run_id, worker_id=token.worker_id), expires_at=expires, window_seconds=window_seconds)
    return expires
"""

_DEADLINE_KEY_RECIPES = """
def _leader_deadline_key(token):
    return DeadlineKey(DeadlineKind.LEADER, (token.run_id, token.worker_id, str(token.leader_epoch)))

def _worker_deadline_key(*, run_id, worker_id):
    return DeadlineKey(DeadlineKind.WORKER, (run_id, worker_id))
"""

_FOLLOWER_ADMISSION_RECIPE = """
def _finalize_follower_admission_on(conn, *, run_id, worker_id, window_seconds):
    database_now = read_landscape_decision_time(conn)
    live_seat = conn.execute(
        select(run_coordination_table.c.run_id).where(
            run_coordination_table.c.run_id == run_id,
            run_coordination_table.c.leader_worker_id.is_not(None),
            run_coordination_table.c.leader_heartbeat_expires_at >= database_now,
        )
    ).one_or_none()
    if live_seat is None:
        raise JoinRefusedError(run_id, "leader seat expired during follower admission")
    expires = database_now + timedelta(seconds=window_seconds)
    renewed = conn.execute(
        update(run_workers_table)
        .where(run_workers_table.c.run_id == run_id,
               run_workers_table.c.worker_id == worker_id,
               run_workers_table.c.role == "follower",
               run_workers_table.c.status == "active")
        .values(heartbeat_expires_at=expires)
    )
    if renewed.rowcount != 1:
        raise AuditIntegrityError(f"Newly admitted follower {worker_id!r} has no active same-run membership")
    record_issued_deadline(conn, key=_worker_deadline_key(run_id=run_id, worker_id=worker_id), expires_at=expires, window_seconds=window_seconds)
    return expires
"""


_WORKER_INSERT_RECIPE = """
def _insert_worker_row(conn, *, run_id, worker_id, role, window_seconds, entry_point, database_now):
    expires = database_now + timedelta(seconds=window_seconds)
    conn.execute(
        insert(run_workers_table).values(
            worker_id=worker_id, run_id=run_id, role=role, status="active",
            registered_at=database_now, heartbeat_expires_at=expires,
            pid=os.getpid(), hostname=socket.gethostname(), entry_point=entry_point,
        )
    )
    record_issued_deadline(conn, key=_worker_deadline_key(run_id=run_id, worker_id=worker_id), expires_at=expires, window_seconds=window_seconds)
"""


def _clock_recipe_matches(tree: ast.Module, name: str, recipe: str, *, static_method: bool = False, instance_method: bool = False) -> bool:
    """Check an explicit SQL/registration sequence, including all control flow."""
    matches = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name]
    if len(matches) != 1 or not isinstance(matches[0], ast.FunctionDef):
        return False
    function = matches[0]
    local_names = set(_lexical_binding_sites(function))
    dependencies = {
        node.id
        for node in ast.walk(function)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in local_names
    }
    if _clock_captured_alias_is_mutated(tree, dependencies | {name, "RunCoordinationRepository"}):
        return False
    if static_method or instance_method:
        owners = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "RunCoordinationRepository"]
        if (
            len(owners) != 1
            or function not in owners[0].body
            or [ast.unparse(node) for node in function.decorator_list] != (["staticmethod"] if static_method else [])
        ):
            return False
        owner = owners[0]
        if owner.bases or owner.keywords or owner.decorator_list or _lexical_binding_sites(tree).get(owner.name) != [owner]:
            return False
        if _lexical_binding_sites(ast.Module(body=owner.body, type_ignores=[])).get(name) != [function]:
            return False
        if any(
            _lexical_binding_sites(scope).get(owner.name)
            for scope in ast.walk(tree)
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
        ):
            return False
    elif function not in tree.body or function.decorator_list:
        return False
    expected = _function(ast.parse(recipe), name)
    if expected is None:
        raise AssertionError(f"missing clock recipe {name}")

    def signature_shape(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        arguments = ast.parse(ast.unparse(node)).body[0].args
        for parameter in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
            parameter.annotation = None
        return ast.dump(arguments, include_attributes=False)

    if signature_shape(function) != signature_shape(expected):
        return False
    if tuple(ast.dump(node, include_attributes=False) for node in _executable_statements(function)) != tuple(
        ast.dump(node, include_attributes=False) for node in _executable_statements(expected)
    ):
        return False
    if not (static_method or instance_method) and _lexical_binding_sites(tree).get(name) != [function]:
        return False
    for scope in (node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
        bindings = _lexical_binding_sites(scope)
        if "*" in bindings or bindings.get(name):
            return False
    return True


def _split_leader_issuance_violations(
    tree: ast.Module,
    verifier: ast.FunctionDef | ast.AsyncFunctionDef,
    owner: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[str, ...]:
    """Prove admission precedes fresh issuance and successful body-tail renewal."""
    problems: list[str] = []
    for function, parameters in (
        (verifier, ("conn", "token", "window_seconds", "verb")),
        (owner, ("engine", "token", "window_seconds", "verb")),
    ):
        bindings = _lexical_binding_sites(function)
        for parameter in parameters:
            sites = bindings.get(parameter, [])
            if len(sites) != 1 or not isinstance(sites[0], ast.arg):
                problems.append(f"rebound-split-fence-input:{function.name}:{parameter}")
    expected_call = ast.parse("_renew_leader_deadline_on(conn, token=token, window_seconds=window_seconds, verb=verb)").body[0]
    statements = _executable_statements(verifier)
    if len(statements) != 3 or ast.dump(statements[-1], include_attributes=False) != ast.dump(expected_call, include_attributes=False):
        problems.append("split-fence-renewal-order-or-subject")
    if not _clock_recipe_matches(tree, "_renew_leader_deadline_on", _LEADER_RENEWAL_RECIPE):
        problems.append("unproven-leader-deadline-renewal")
    for helper in ("_export_worker", "_live_export", "_utc"):
        if not _clock_recipe_matches(tree, helper, _LEADER_RENEWAL_RECIPE):
            problems.append(f"unproven-export-deadline-dependency:{helper}")
    bindings = _lexical_binding_sites(tree)
    for recipe in ast.parse(_EXPORT_STATUS_RECIPE).body:
        assert isinstance(recipe, ast.Assign) and isinstance(recipe.targets[0], ast.Name)
        name = recipe.targets[0].id
        matching = [node for node in tree.body if isinstance(node, ast.Assign) and stable_ast_dump(node) == stable_ast_dump(recipe)]
        if len(matching) != 1 or bindings.get(name) != matching[0].targets:
            problems.append(f"unproven-export-status-set:{name}")
    if not _clock_recipe_matches(tree, "_leader_deadline_key", _DEADLINE_KEY_RECIPES):
        problems.append("unproven-leader-deadline-key")
    expected_refusal = ast.parse(
        "if result.rowcount != 1:\n"
        "    raise RunLeadershipLostError(run_id=token.run_id, worker_id=token.worker_id, leader_epoch=token.leader_epoch, verb=verb)\n"
    ).body[0]
    if len(statements) < 2 or ast.dump(statements[1], include_attributes=False) != ast.dump(expected_refusal, include_attributes=False):
        problems.append("split-fence-refusal-subject")
    expected_tail = ast.parse(
        "if has_issued_deadline(conn, key=_leader_deadline_key(token)):\n"
        "    _renew_leader_deadline_on(conn, token=token, window_seconds=window_seconds, verb=verb)\n"
    ).body[0]
    scoped = _scoped_leader_owner(tree, owner)
    transactions = _leader_fence_contexts(owner)
    if (
        len(transactions) != 1
        or len(transactions[0].body) != (4 if scoped else 3)
        or (not scoped and bool(owner.decorator_list))
        or ast.dump(transactions[0].body[-1], include_attributes=False) != ast.dump(expected_tail, include_attributes=False)
    ):
        problems.append("missing-or-unconditional-leader-tail-renewal")
    imports = {
        alias.asname or alias.name: f"{node.module}.{alias.name}"
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    dependencies = {
        "begin_write": "elspeth.core.landscape.database.begin_write",
        "read_landscape_decision_time": "elspeth.core.landscape.database_clock.read_landscape_decision_time",
        "record_issued_deadline": "elspeth.core.landscape.lease_deadlines.record_issued_deadline",
        "has_issued_deadline": "elspeth.core.landscape.lease_deadlines.has_issued_deadline",
        "DeadlineKey": "elspeth.core.landscape.lease_deadlines.DeadlineKey",
        "DeadlineKind": "elspeth.core.landscape.lease_deadlines.DeadlineKind",
        "RunStatus": "elspeth.contracts.enums.RunStatus",
        "UTC": "datetime.UTC",
        "timedelta": "datetime.timedelta",
        "and_": "sqlalchemy.and_",
        "case": "sqlalchemy.case",
        "select": "sqlalchemy.select",
        "update": "sqlalchemy.update",
        "run_coordination_table": "elspeth.core.landscape.schema.run_coordination_table",
        "run_workers_table": "elspeth.core.landscape.schema.run_workers_table",
        "runs_table": "elspeth.core.landscape.schema.runs_table",
        "RunLeadershipLostError": "elspeth.contracts.errors.RunLeadershipLostError",
        "AuditIntegrityError": "elspeth.contracts.errors.AuditIntegrityError",
    }
    scopes = tuple(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    for name, origin in dependencies.items():
        if imports.get(name) != origin or _first_fence_dependency_is_rebound(tree, name, scopes):
            problems.append(f"untrusted-split-fence-dependency:{name}")
    if _lexical_binding_sites(tree).get("str") or any(_lexical_binding_sites(scope).get("str") for scope in scopes):
        problems.append("untrusted-split-fence-dependency:str")
    return tuple(problems)


def _leader_registration_contract_violations(source: str) -> tuple[str, ...]:
    """The final paired issuance preserves active membership and one stamp."""
    tree = ast.parse(source)
    problems: list[str] = []
    if not _clock_recipe_matches(tree, "_finalize_leader_registration_on", _LEADER_REGISTRATION_RECIPE, static_method=True):
        problems.append("unproven-paired-registration-finalizer")
    for name in ("_leader_deadline_key", "_worker_deadline_key"):
        if not _clock_recipe_matches(tree, name, _DEADLINE_KEY_RECIPES):
            problems.append(f"unproven-registration-key:{name}")
    scopes = tuple(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    imports = {
        alias.asname or alias.name: f"{node.module}.{alias.name}"
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    for name, origin in {
        "read_landscape_decision_time": "elspeth.core.landscape.database_clock.read_landscape_decision_time",
        "record_issued_deadline": "elspeth.core.landscape.lease_deadlines.record_issued_deadline",
        "DeadlineKey": "elspeth.core.landscape.lease_deadlines.DeadlineKey",
        "DeadlineKind": "elspeth.core.landscape.lease_deadlines.DeadlineKind",
        "timedelta": "datetime.timedelta",
        "update": "sqlalchemy.update",
        "run_coordination_table": "elspeth.core.landscape.schema.run_coordination_table",
        "run_workers_table": "elspeth.core.landscape.schema.run_workers_table",
        "RunLeadershipLostError": "elspeth.contracts.errors.RunLeadershipLostError",
        "AuditIntegrityError": "elspeth.contracts.errors.AuditIntegrityError",
    }.items():
        if imports.get(name) != origin or _first_fence_dependency_is_rebound(tree, name, scopes):
            problems.append(f"untrusted-registration-dependency:{name}")
    for builtin in ("str", "staticmethod"):
        if _lexical_binding_sites(tree).get(builtin) or any(_lexical_binding_sites(scope).get(builtin) for scope in scopes):
            problems.append(f"untrusted-registration-dependency:{builtin}")
    return tuple(problems)


def _follower_admission_contract_violations(source: str) -> tuple[str, ...]:
    """Recheck the locked seat before issuing the active follower's deadline."""
    tree = ast.parse(source)
    problems = list(_leader_registration_contract_violations(source))
    if not _clock_recipe_matches(tree, "_finalize_follower_admission_on", _FOLLOWER_ADMISSION_RECIPE, static_method=True):
        problems.append("unproven-follower-admission-finalizer")
    imports = {
        alias.asname or alias.name: f"{node.module}.{alias.name}"
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    scopes = tuple(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    for name, origin in {"select": "sqlalchemy.select", "JoinRefusedError": "elspeth.contracts.errors.JoinRefusedError"}.items():
        if imports.get(name) != origin or _first_fence_dependency_is_rebound(tree, name, scopes):
            problems.append(f"untrusted-follower-admission-dependency:{name}")
    return tuple(problems)


def _leader_deadline_sources_are_proven(sources: dict[str, str]) -> bool:
    """Source proof reusable by the mutation gate's subordinate-edge checks.

    The renewal helper requires its caller's full-token admission lock; the
    registration finalizers require their caller's seat/member locks. This
    predicate proves the implementations and the leader context's call order.
    Caller-owned registration lock edges are checked by the mutation gate.
    """
    source = sources.get("src/elspeth/core/landscape/run_coordination_repository.py")
    if source is None:
        return False
    tree = ast.parse(source)
    verifiers = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "verify_and_extend_leader_fence"]
    owners = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "fenced_leader_transaction"]
    if len(verifiers) != 1 or len(owners) != 1:
        return False
    verifier, owner = verifiers[0], owners[0]
    return (
        verifier is not None
        and owner is not None
        and _decision_clock_source_is_owned(sources)
        and not _first_fence_contract_violations(source)
        and not _split_leader_issuance_violations(tree, verifier, owner)
        and not _leader_registration_contract_violations(source)
        and not _follower_admission_contract_violations(source)
    )


_COORDINATION_SOURCE = "src/elspeth/core/landscape/run_coordination_repository.py"
_CONFIRMED_SEAT_RECIPE = """
def _confirmed_seat(conn: Connection, token: CoordinationToken, expires: datetime, *, export: bool) -> bool:
    seat, worker = run_coordination_table.c, run_workers_table.c
    statement = (
        select(seat.run_id)
        .join(run_workers_table, and_(worker.worker_id == seat.leader_worker_id, worker.run_id == seat.run_id))
        .where(
            seat.run_id == token.run_id,
            seat.leader_worker_id == token.worker_id,
            seat.leader_epoch == token.leader_epoch,
            seat.leader_heartbeat_expires_at == expires,
            worker.role == "leader",
            worker.status == "active",
            worker.heartbeat_expires_at == expires,
        )
    )
    if export:
        _bound_heartbeat_statement_waits(conn)
        statement = statement.where(_live_export(token, read_landscape_decision_time(conn)))
    return conn.scalar(statement) == token.run_id
"""

_EXPORT_RENEWAL_RECIPE = """
def renew_export_leadership(self, *, token: CoordinationToken, window_seconds: float, reserved: Connection | None = None) -> None:
    if type(token) is not CoordinationToken:
        raise TypeError("Export renewal requires an exact CoordinationToken")

    def confirm(conn: Connection) -> bool:
        return _confirmed_seat(conn, token, expires, export=True)

    seat, worker = run_coordination_table.c, run_workers_table.c
    with durable_engine_transaction(self._engine, confirm=confirm, reserved=reserved) as conn:
        _bound_heartbeat_statement_waits(conn)
        conn.execute(select(seat.run_id).where(seat.run_id == token.run_id).with_for_update()).one_or_none()
        conn.execute(select(worker.worker_id).where(_export_worker(token)).with_for_update()).one_or_none()
        now = read_landscape_decision_time(conn)
        expires = now + timedelta(seconds=window_seconds)
        renewed = conn.execute(
            update(run_coordination_table)
            .where(
                seat.run_id == token.run_id, seat.leader_worker_id == token.worker_id,
                seat.leader_epoch == token.leader_epoch, _live_export(token, now),
            )
            .values(leader_heartbeat_expires_at=expires, updated_at=now)
        )
        if renewed.rowcount != 1:
            raise RunLeadershipLostError(run_id=token.run_id, worker_id=token.worker_id, leader_epoch=token.leader_epoch, verb="renew_export")
        member = conn.execute(
            update(run_workers_table)
            .where(_export_worker(token), worker.role == "leader", worker.status == "active")
            .values(heartbeat_expires_at=expires)
        )
        if member.rowcount != 1:
            raise AuditIntegrityError("Expected one active export worker")
        record_issued_deadline(conn, key=_leader_deadline_key(token), expires_at=expires, window_seconds=window_seconds)
        record_issued_deadline(
            conn, key=_worker_deadline_key(run_id=token.run_id, worker_id=token.worker_id),
            expires_at=expires, window_seconds=window_seconds,
        )
"""


def _export_renewal_sources_are_proven(sources: dict[str, str]) -> bool:
    """Only the two locked renewals and fresh confirmation may supply _live_export's time."""
    if _COORDINATION_SOURCE not in sources:
        return False
    tree = ast.parse(sources[_COORDINATION_SOURCE])
    if not _clock_recipe_matches(tree, "renew_export_leadership", _EXPORT_RENEWAL_RECIPE, instance_method=True):
        return False
    if not _clock_recipe_matches(tree, "_confirmed_seat", _CONFIRMED_SEAT_RECIPE):
        return False
    if not _leader_deadline_sources_are_proven(sources):
        return False
    if not any(
        isinstance(node, ast.ImportFrom)
        and node.module == "elspeth.core.payload_ledger.durability"
        and any(alias.name == "durable_engine_transaction" and alias.asname is None for alias in node.names)
        for node in tree.body
    ):
        return False
    scopes = tuple(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    if _first_fence_dependency_is_rebound(tree, "durable_engine_transaction", scopes):
        return False
    # The three complete recipes each call the predicate once. Reject any
    # additional reference, including an extracted or imported callable.
    references = 0
    for path, source in sources.items():
        for part in ast.walk(tree if path == _COORDINATION_SOURCE else ast.parse(source)):
            if isinstance(part, ast.Name) and part.id == "_live_export":
                references += 1
            if (
                (isinstance(part, ast.Attribute) and part.attr == "_live_export")
                or (isinstance(part, ast.alias) and part.name == "_live_export")
                or (isinstance(part, ast.Constant) and part.value == "_live_export")
            ):
                return False
    return references == 3


_WORKER_HEARTBEAT_RECIPE = """
def worker_heartbeat(self, *, member_token, window_seconds):
    if not isinstance(member_token, WorkerMembershipToken):
        raise TypeError("worker heartbeat requires a WorkerMembershipToken")
    try:
        with fenced_heartbeat_transaction(self._engine, member_token=member_token, verb="worker_heartbeat") as conn:
            role, entry_point = conn.execute(
                select(run_workers_table.c.role, run_workers_table.c.entry_point).where(
                    run_workers_table.c.run_id == member_token.run_id,
                    run_workers_table.c.worker_id == member_token.worker_id,
                )
            ).one()
            if entry_point == "export" or (role == "leader" and entry_point is None):
                raise RunMembershipLostError(run_id=member_token.run_id, worker_id=member_token.worker_id, verb="worker_heartbeat")
            database_now = read_landscape_decision_time(conn)
            expires = database_now + timedelta(seconds=window_seconds)
            conn.execute(
                update(run_workers_table)
                .where(run_workers_table.c.run_id == member_token.run_id, run_workers_table.c.worker_id == member_token.worker_id)
                .values(heartbeat_expires_at=expires)
            )
            record_issued_deadline(conn, key=_worker_deadline_key(run_id=member_token.run_id, worker_id=member_token.worker_id), expires_at=expires, window_seconds=window_seconds)
            leader_renewed = False
            if role == "leader":
                renewed = conn.execute(
                    update(run_coordination_table)
                    .where(run_coordination_table.c.run_id == member_token.run_id, run_coordination_table.c.leader_worker_id == member_token.worker_id)
                    .values(leader_heartbeat_expires_at=expires, updated_at=database_now)
                )
                leader_renewed = renewed.rowcount == 1
            seat = conn.execute(
                select(run_coordination_table.c.leader_worker_id, run_coordination_table.c.leader_epoch,
                       (run_coordination_table.c.leader_heartbeat_expires_at >= database_now).label("seat_live"))
                .where(run_coordination_table.c.run_id == member_token.run_id)
            ).one_or_none()
            if seat is None:
                raise AuditIntegrityError(f"Run {member_token.run_id!r} has no run_coordination seat row; "
                                          "worker registration requires a seat created atomically by begin_run.")
            if leader_renewed:
                record_issued_deadline(conn, key=DeadlineKey(DeadlineKind.LEADER, (member_token.run_id, member_token.worker_id, str(seat.leader_epoch))), expires_at=expires, window_seconds=window_seconds)
    except RunMembershipLostError:
        _record_best_effort_event(self._engine, run_id=member_token.run_id, event_type="fence_refusal", worker_id=member_token.worker_id,
                                  leader_epoch=None, recorded_at=datetime.now(UTC), context={"verb": "worker_heartbeat", "fence": "membership"})
        return WorkerMembershipLost(member_token=member_token)
    except (SQLiteBeginBusy, LockWaitStopped) as exc:
        raise HeartbeatUnansweredError("lock") from exc
    except DBAPIError as exc:
        reason = transient_reason(exc, self._engine)
        if reason is None:
            raise
        raise HeartbeatUnansweredError(reason) from exc
    return CoordinationSnapshot(leader_worker_id=seat.leader_worker_id, leader_epoch=int(seat.leader_epoch),
                                seat_live=seat.leader_worker_id is not None and bool(seat.seat_live), worker_active=True, worker_role=role)
"""


def _worker_heartbeat_contract_violations(source: str) -> tuple[str, ...]:
    """Verify paired deadlines and register only the seat actually renewed."""
    tree = ast.parse(source)
    problems = list(_leader_registration_contract_violations(source))
    if not _clock_recipe_matches(tree, "worker_heartbeat", _WORKER_HEARTBEAT_RECIPE, instance_method=True):
        problems.append("unproven-worker-heartbeat-issuance")
    imports = {
        alias.asname or alias.name: f"{node.module}.{alias.name}"
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    scopes = tuple(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    for name, origin in {
        "WorkerMembershipToken": "elspeth.contracts.coordination.WorkerMembershipToken",
        "WorkerMembershipLost": "elspeth.contracts.coordination.WorkerMembershipLost",
        "CoordinationSnapshot": "elspeth.contracts.coordination.CoordinationSnapshot",
        "RunMembershipLostError": "elspeth.contracts.errors.RunMembershipLostError",
        "HeartbeatUnansweredError": "elspeth.contracts.errors.HeartbeatUnansweredError",
        "SQLiteBeginBusy": "elspeth.core.landscape.database.SQLiteBeginBusy",
        "transient_reason": "elspeth.core.payload_ledger.arbitration.transient_reason",
        "DBAPIError": "sqlalchemy.exc.DBAPIError",
        "select": "sqlalchemy.select",
        "datetime": "datetime.datetime",
        "UTC": "datetime.UTC",
    }.items():
        if imports.get(name) != origin or _first_fence_dependency_is_rebound(tree, name, scopes):
            problems.append(f"untrusted-worker-heartbeat-dependency:{name}")
    for builtin in ("isinstance", "TypeError", "bool", "int", "str"):
        if _lexical_binding_sites(tree).get(builtin) or any(_lexical_binding_sites(scope).get(builtin) for scope in scopes):
            problems.append(f"untrusted-worker-heartbeat-dependency:{builtin}")
    return tuple(problems)


def _worker_registration_contract_violations(source: str) -> tuple[str, ...]:
    """Prove the worker INSERT and every direct caller's shared sample.

    This is a closed caller set, not a parameter annotation granting clock
    authority. A fresh sample must dominate the call on the same connection;
    role, identity, duration and admission provenance are forwarded exactly.
    """
    tree = ast.parse(source)
    problems: list[str] = []
    if not _clock_recipe_matches(tree, "_insert_worker_row", _WORKER_INSERT_RECIPE, static_method=True):
        problems.append("unproven-worker-registration-insert")
    if not _clock_recipe_matches(tree, "_worker_deadline_key", _DEADLINE_KEY_RECIPES):
        problems.append("unproven-worker-registration-key")
    parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    expected_callers = {
        "register_run_leader_on": ("leader", "entry_point"),
        "_acquire_run_leadership_on": ("leader", "entry_point"),
        "_acquire_terminal_leadership_on": ("leader", "purpose"),
        "admit_follower": ("follower", '"join"'),
    }
    observed: set[str] = set()
    references = [node for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == "_insert_worker_row"]
    for reference in references:
        call = parents[id(reference)]
        owner = call
        while not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            owner = parents[id(owner)]
        if not isinstance(owner, ast.FunctionDef) or owner.name not in expected_callers or owner.name in observed:
            problems.append("unknown-or-repeated-worker-registration-caller")
            continue
        observed.add(owner.name)
        if owner.decorator_list:
            problems.append("decorated-worker-registration-caller")
        container = parents[id(owner)]
        if not isinstance(container, ast.ClassDef) or container.name != "RunCoordinationRepository":
            problems.append("foreign-worker-registration-receiver")
        role, entry = expected_callers[owner.name]
        expected = ast.parse(
            f'self._insert_worker_row(conn, run_id=run_id, worker_id=worker_id, role="{role}", '
            f"window_seconds=window_seconds, entry_point={entry}, database_now=database_now)",
            mode="eval",
        ).body
        if (
            not isinstance(call, ast.Call)
            or call.func is not reference
            or ast.dump(call, include_attributes=False) != ast.dump(expected, include_attributes=False)
        ):
            problems.append("worker-registration-sample-or-subject-forwarding")
            continue
        assignments = [
            node
            for node in _scoped_nodes(owner)
            if isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "database_now"
        ]
        bindings = _lexical_binding_sites(owner)
        if any(len(bindings.get(name, [])) != 1 for name in ("self", "run_id", "worker_id", "window_seconds")):
            problems.append("worker-registration-rebound-subject")
        sample_shape = ast.dump(ast.parse("read_landscape_decision_time(conn)", mode="eval").body, include_attributes=False)
        if (
            len(assignments) != 1
            or len(bindings.get("database_now", [])) != 1
            or ast.dump(assignments[0].value, include_attributes=False) != sample_shape
        ):
            problems.append("worker-registration-unproven-caller-clock")
            continue
        if len(bindings.get("conn", [])) != 1:
            problems.append("worker-registration-rebound-connection")
        sample = assignments[0]
        sample_parent = parents[id(sample)]
        dominating = False
        branch: ast.AST = call
        while branch is not owner:
            parent = parents[id(branch)]
            if parent is sample_parent:
                for _field, items in ast.iter_fields(parent):
                    if isinstance(items, list) and sample in items and branch in items and items.index(sample) < items.index(branch):
                        dominating = True
            branch = parent
        if not dominating:
            problems.append("worker-registration-sample-does-not-dominate")
    if observed != set(expected_callers):
        problems.append("worker-registration-caller-inventory")
    imports = {
        alias.asname or alias.name: f"{node.module}.{alias.name}"
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    imports.update({alias.asname or alias.name: alias.name for node in tree.body if isinstance(node, ast.Import) for alias in node.names})
    scopes = tuple(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    for name, origin in {
        "read_landscape_decision_time": "elspeth.core.landscape.database_clock.read_landscape_decision_time",
        "record_issued_deadline": "elspeth.core.landscape.lease_deadlines.record_issued_deadline",
        "DeadlineKey": "elspeth.core.landscape.lease_deadlines.DeadlineKey",
        "DeadlineKind": "elspeth.core.landscape.lease_deadlines.DeadlineKind",
        "timedelta": "datetime.timedelta",
        "insert": "sqlalchemy.insert",
        "run_workers_table": "elspeth.core.landscape.schema.run_workers_table",
        "os": "os",
        "socket": "socket",
    }.items():
        if imports.get(name) != origin or _first_fence_dependency_is_rebound(tree, name, scopes):
            problems.append(f"untrusted-worker-registration-dependency:{name}")
    return tuple(problems)


def _worker_registration_sources_are_proven(sources: dict[str, str]) -> bool:
    """Only the reviewed admission callers may supply the INSERT's clock."""
    path = "src/elspeth/core/landscape/run_coordination_repository.py"
    source = sources.get(path)
    if source is None or _worker_registration_contract_violations(source) or not _decision_clock_source_is_owned(sources):
        return False
    if any(isinstance(node, ast.Constant) and node.value == "_insert_worker_row" for node in ast.walk(ast.parse(source))):
        return False
    for other_path, other_source in sources.items():
        if other_path == path:
            continue
        for node in ast.walk(ast.parse(other_source)):
            if (
                (isinstance(node, ast.Attribute) and node.attr == "_insert_worker_row")
                or (isinstance(node, ast.Name) and node.id == "_insert_worker_row")
                or (isinstance(node, ast.Constant) and node.value == "_insert_worker_row")
            ):
                return False
    return True
