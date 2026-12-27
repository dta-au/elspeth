"""RunLifecycleCoordinator: fresh-run lifecycle ownership for the orchestrator.

Extracted from ``Orchestrator.run`` / ``Orchestrator._initialize_database_phase``
/ ``Orchestrator._execute_export_phase`` (archived issue elspeth-9e71ae82a4). The
facade keeps thin delegators; this coordinator owns the ordering.

CRASH-BEHAVIOUR CONTRACT (do not reorder):
- Startup and the run body share failure handling after the seat is minted.
  The heartbeat starts before the first plugin effect (ADR-030 §A.3).
- Stop the heartbeat before releasing the seat. Cleanup releases a confirmed
  terminal run or a caller's relinquished seat, even if reporting fails.
- Terminal status is derived from the audit trail on ALL paths (ADR-030 §D);
  live loop counters are demoted to a parity cross-check.

The two facade-owned seams (``initialize_database_phase``, ``execute_run``)
are injected per call as bound methods so tests that monkeypatch
``Orchestrator._initialize_database_phase`` (test_adr_019_sweep_durability)
or stub instance methods keep intercepting. Tests that previously patched
``…orchestrator.core.export_landscape`` patch this module instead.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol

from elspeth.contracts import (
    ExportStatus,
    RunStatus,
    SecretResolutionInput,
)
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.coordination import (
    DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    CoordinationToken,
    StoreUnansweredPolicy,
    mint_worker_id,
)
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import (
    GracefulShutdownError,
    OrchestrationInvariantError,
    RunStartStoppedError,
)
from elspeth.contracts.events import (
    PhaseAction,
    PhaseChanged,
    PhaseCompleted,
    PhaseStarted,
    PipelinePhase,
    RateLimitSummary,
    RunStarted,
)
from elspeth.contracts.payload_admission import AuditOnlyAdmission, PayloadAdmissionError, RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import EphemeralPayloadStore
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY, RateLimitPolicy
from elspeth.contracts.run_prompt_input import RunPromptInputEvidence
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.ids import generate_id
from elspeth.core.landscape.export_read_model import _EXPORT_TERMINAL
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.held_locks import START_STOPS, LockWaitStopped, RunLockWaits, limit_waits
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository, RunStartAdmissionState
from elspeth.core.payload_ledger.admission import matches_admission_on
from elspeth.core.payload_ledger.admission_check import check_admission
from elspeth.core.payload_ledger.arbitration import repeat_while_held
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.inheritance import check_ephemeral_source, prepare_source_pin, release_source_pin
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine._best_effort import best_effort
from elspeth.engine._tier_1_chain import raise_keeping_own_links
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator.authority_guard import CallerAuthorityGuard
from elspeth.engine.orchestrator.bootstrap import prepare_for_run
from elspeth.engine.orchestrator.export import (
    _close_failed_export_binding,
    _validate_audit_export_binding_provenance,
    export_landscape,
    prepare_audit_export_binding,
)
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from elspeth.engine.orchestrator.run_finalization import RunFinalization, cleanup_after_the_end
from elspeth.engine.orchestrator.run_mode_policy import AdmittedRun, admit_source_run, require_runtime_run_mode
from elspeth.engine.orchestrator.run_state import _RunFailedWithPartialResultError, interrupted_run
from elspeth.engine.orchestrator.run_status import (
    assert_bound_groups_settled_from_audit,
    assert_terminal_counter_parity,
    cli_completion_for,
    derive_terminal_status_from_audit,
)
from elspeth.engine.orchestrator.shutdown import interrupt_context, stop_signal_context
from elspeth.engine.orchestrator.source_compatibility import admit_source_configuration
from elspeth.engine.orchestrator.source_lifecycle_recorder import SourceReadProgress
from elspeth.engine.orchestrator.source_replay import prepare_audited_sources
from elspeth.engine.orchestrator.unanswered_ending import leaves_run_for_successor
from elspeth.engine.spans import _canonical_trace_started_at

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Iterator

    from elspeth.contracts.audit_export import AuditExportContentStore, AuditExportContentStoreResolver
    from elspeth.contracts.coordination import StopCause
    from elspeth.contracts.payload_identity import PayloadAssociation
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.plugin_policy_audit import WebPluginPolicyEvidence
    from elspeth.contracts.preflight import PreflightResult
    from elspeth.contracts.sink_effects import SinkEffectRuntimeBinding
    from elspeth.core.config import ElspethSettings
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.events import EventBusProtocol
    from elspeth.core.landscape import LandscapeDB
    from elspeth.engine.orchestrator.ceremony import RunCeremony
    from elspeth.engine.orchestrator.checkpointing import CheckpointCoordinator
    from elspeth.engine.orchestrator.source_replay import AuditedSource
    from elspeth.engine.orchestrator.types import PipelineConfig, RunResult
    from elspeth.engine.spans import SpanFactory


def resolve_new_run_id(
    run_id: str | None,
    permit: RunStartPermitBinding | None,
    admission: RunPayloadAdmission | AuditOnlyAdmission | None,
    context: RunPayloadContext | None,
) -> str:
    """Choose one ID before preflight, including for an exact retry."""
    identities = [] if run_id is None else [run_id]
    if permit is not None:
        if type(permit) is not RunStartPermitBinding:
            raise PayloadAdmissionError("Expected an exact RUN start permit")
        identities.append(permit.run_id)
    if context is not None:
        if type(context) is not RunPayloadContext:
            raise PayloadAdmissionError("Expected a staged RUN payload context")
        identities.append(context.run_id)
    if type(admission) is RunPayloadAdmission:
        if admission.mode is not PayloadRunMode.RUNNABLE:
            raise PayloadAdmissionError("Only a runnable staging request may execute")
        identities.append(admission.staging.holder.holder_id)
    elif admission is not None and type(admission) is not AuditOnlyAdmission:
        raise PayloadAdmissionError("Expected a typed RUN admission")
    if not identities:
        return generate_id()
    if any(type(value) is not str or not 1 <= len(value) <= 64 or value != identities[0] for value in identities):
        raise PayloadAdmissionError("Run ID, start permit and staged payloads must identify the same RUN")
    return identities[0]


class InitializeDatabasePhase(Protocol):
    """Facade-bound DATABASE-phase seam (``Orchestrator._initialize_database_phase``)."""

    def __call__(
        self,
        config: PipelineConfig,
        payload_store: PayloadStore,
        secret_resolutions: list[SecretResolutionInput] | None,
        *,
        run_id: str | None = None,
        initiated_by_user_id: str | None = None,
        auth_provider_type: str | None = None,
        openrouter_catalog_sha256: str,
        openrouter_catalog_source: str,
        answered_beats: AnsweredBeats,
        web_plugin_policy_evidence: WebPluginPolicyEvidence | None = None,
        run_prompt_inputs: tuple[RunPromptInputEvidence, ...] = (),
        run_start_permit: RunStartPermitBinding | None = None,
        payload_admission: RunPayloadAdmission | AuditOnlyAdmission | None = None,
        payload_associations: tuple[PayloadAssociation, ...] = (),
        payload_context: RunPayloadContext | None = None,
        payload_dependencies: PayloadDependencyPlan | None = None,
        pre_effect_guard: Callable[[], None] | None = None,
    ) -> tuple[RecorderFactory, Any, CoordinationToken]: ...


class ExecuteRun(Protocol):
    """Facade-bound run-body seam (``Orchestrator._execute_run``)."""

    def __call__(
        self,
        factory: RecorderFactory,
        run_id: str,
        config: PipelineConfig,
        graph: ExecutionGraph,
        settings: ElspethSettings | None = None,
        *,
        admitted_run: AdmittedRun | None = None,
        payload_store: PayloadStore,
        shutdown_event: threading.Event,
        coordination_token: CoordinationToken,
        answered_beats: AnsweredBeats,
        check_coordination_latch: Callable[[], None] | None,
        stop_cause: Callable[[], StopCause] | None,
        before_plugin_effects: Callable[[], RecorderFactory | None] | None = None,
    ) -> RunResult: ...


class RunLifecycleCoordinator:
    """Owns fresh-run bootstrap, heartbeat lifecycle, finalize ordering and ceremonies."""

    def __init__(
        self,
        *,
        db: LandscapeDB,
        events: EventBusProtocol,
        ceremony: RunCeremony,
        checkpoints: CheckpointCoordinator,
        span_factory: SpanFactory,
        canonical_version: str,
        rate_limit_policy: RateLimitPolicy = NO_RATE_LIMIT_REGISTRY,
        issued_runs: Mapping[int, AdmittedRun] | None = None,
        source_progress: SourceReadProgress | None = None,
    ) -> None:
        self._issued_runs = issued_runs if issued_runs is not None else {}
        self._source_progress = source_progress if source_progress is not None else SourceReadProgress()
        self._db = db
        self._events = events
        self._ceremony = ceremony
        self._checkpoints = checkpoints
        self._span_factory = span_factory
        self._canonical_version = canonical_version
        self._rate_limit_policy = rate_limit_policy

    def _payload_context(
        self,
        payload_store: PayloadStore,
        *,
        run_id: str,
        permit: RunStartPermitBinding | None,
        admission: RunPayloadAdmission | AuditOnlyAdmission | None,
        associations: tuple[PayloadAssociation, ...],
        context: RunPayloadContext | None,
        policy: RunPayloadPolicy | None = None,
    ) -> RunPayloadContext | None:
        """Accept only a bound staging request or an explicitly transient port."""
        if type(associations) is not tuple:
            raise PayloadAdmissionError("Expected exact run payload associations")
        if policy is not None and type(policy) is not RunPayloadPolicy:
            raise PayloadAdmissionError("Expected a typed RUN payload policy")
        if context is not None:
            if policy is not None and policy != context.store.policy:
                raise PayloadAdmissionError("Payload policy differs from the staged RUN")
            if (
                context.db is not self._db
                or context.store is not payload_store
                or context.run_id != run_id
                or context.admission.mode is not PayloadRunMode.RUNNABLE
                or (admission is not None and context.admission != admission)
                or (associations and context.associations != associations)
            ):
                raise PayloadAdmissionError("Payload context does not match this RUN, store and staging selection")
            return context
        if isinstance(payload_store, FilesystemPayloadStore):
            if admission is None and permit is None and not associations:
                return RunPayloadContext.stage(self._db, root=payload_store.base_path, run_id=run_id, policy=policy)
            if type(admission) is not RunPayloadAdmission or admission.binding.root != payload_store.base_path:
                raise PayloadAdmissionError("Filesystem execution requires its exact staged RUN request")
            return RunPayloadContext.from_admission(self._db, admission=admission, associations=associations, permit=permit, policy=policy)
        if (
            not isinstance(payload_store, EphemeralPayloadStore)
            or permit is not None
            or policy is not None
            or associations
            or (admission is not None and type(admission) is not AuditOnlyAdmission)
        ):
            raise PayloadAdmissionError("Only an ephemeral store without payload obligations can use audit-only admission")
        return None

    def _retire_failed_staging(self, context: RunPayloadContext) -> None:
        """Withdraw only this invocation's abandoned pre-header reservation."""
        with best_effort("Retire uncommitted RUN staging", run_id=context.run_id):
            if RecorderFactory.read_only(self._db).run_lifecycle.get_run(context.run_id) is None:
                context.retire_staging()

    @contextmanager
    def _source_payloads(
        self,
        context: RunPayloadContext | None,
        *,
        mode: RunMode,
        source_run_id: str | None,
        permit: RunStartPermitBinding | None = None,
        locally_staged: bool = False,
    ) -> Iterator[tuple[RunPayloadContext | None, bool]]:
        """Keep pins through activation. A committed retry hydrates under its new seat."""
        if context is None:
            if mode is not RunMode.LIVE:
                if source_run_id is None:
                    raise OrchestrationInvariantError("Replay/verify source run ID is missing")
                check_ephemeral_source(self._db, source_run_id=source_run_id)
            yield None, False
            return
        admission = context.admission
        pin = None
        committed = False
        try:
            if mode is not RunMode.LIVE:
                if source_run_id is None:
                    raise OrchestrationInvariantError("Replay/verify source run ID is missing")
                with self._db.read_only_connection() as conn:
                    committed = matches_admission_on(conn, run_id=context.run_id, admission=admission, permit=permit)
                if committed:
                    # The promoted RUN already owns the inherited publications.
                    # Do not issue another pin or read with stale staging authority.
                    pin = admission.source_pin
                else:
                    pin = repeat_while_held(
                        self._db,
                        lambda: prepare_source_pin(self._db, admission=admission, source_run_id=source_run_id, mode=mode),
                        policy=context.store.policy,
                    )
                    if pin is not None:
                        context = context.inherit(pin)
            yield context, committed
        except PayloadCommitUnknown:
            # A retry must establish whether the exact promotion committed.
            raise
        except START_STOPS:
            # The lock may still be held, and the stop does not wait for it.
            # Retention clears the reservation and the pin after their end.
            raise
        except BaseException:
            limit_waits(self._db.engine)
            if locally_staged:
                self._retire_failed_staging(context)
            if pin is not None and not committed and admission.source_pin is None:
                with best_effort("Release source pin after refused RUN", run_id=context.run_id):
                    release_source_pin(self._db, admission=admission, pin=pin)
            raise
        if pin is not None:
            # A stop is for the run, which has started. Retention then clears the pin.
            with suppress(LockWaitStopped):
                repeat_while_held(self._db, lambda: release_source_pin(self._db, admission=admission, pin=pin), policy=context.store.policy)

    def _report_stopped_start(self, run_id: str, _type: type[BaseException] | None, exc: BaseException | None, _trace: object) -> None:
        """Say how far a start came that a stop ended during a wait for a held lock."""
        if isinstance(exc, START_STOPS):
            recorded = RecorderFactory.read_only(self._db).run_lifecycle.get_run(run_id) is not None
            raise RunStartStoppedError(run_id, stage="activation" if recorded else "start") from exc

    def _record_stopped_start(
        self, factory: RecorderFactory, token: CoordinationToken, start_time: float, *, permit: RunStartPermitBinding | None
    ) -> None:
        """Record that a stop interrupted a run whose header is written.

        A run with a start permit stays prepared: the web's recovery cancels
        or starts it, once its seat has lapsed.
        """
        if permit is not None:
            return
        finalization = RunFinalization()
        try:
            with best_effort("Record the stop of a starting run", run_id=token.run_id):
                self._ceremony.emit_interrupted_ceremony(
                    token.run_id, factory, interrupted_run(token.run_id), start_time, finalization=finalization, coordination_token=token
                )
        finally:
            finalization.release(factory, coordination_token=token)

    @staticmethod
    def _release_startup_seat(factory: RecorderFactory, token: CoordinationToken) -> None:
        with best_effort("Release run seat after pre-effect refusal", run_id=token.run_id):
            factory.run_coordination.release_seat(token=token)

    @staticmethod
    @contextmanager
    def _seat_kept_during_activation(factory: RecorderFactory, token: CoordinationToken, answered_beats: AnsweredBeats) -> Iterator[None]:
        """Renew the new run's seat while it takes over its payloads.

        That lasts as long as there are payloads, and the heartbeat of the run
        starts only after it. However this block is left, the thread is told to
        end. If its last beat waits for the database longer than the stop does,
        it ends after that beat. A beat renews only this worker's own seat, so
        the caller may release the seat, and a start that succeeded goes on.
        """
        heartbeat = RunHeartbeatThread(factory.run_coordination, member_token=token.membership, answered_beats=answered_beats)
        heartbeat.start()
        try:
            yield
        finally:
            with suppress(TimeoutError):
                heartbeat.stop()
        heartbeat.check_and_raise()

    def initialize_database_phase(
        self,
        config: PipelineConfig,
        payload_store: PayloadStore,
        secret_resolutions: list[SecretResolutionInput] | None,
        *,
        run_id: str | None = None,
        initiated_by_user_id: str | None = None,
        auth_provider_type: str | None = None,
        openrouter_catalog_sha256: str,
        openrouter_catalog_source: str,
        answered_beats: AnsweredBeats,
        web_plugin_policy_evidence: WebPluginPolicyEvidence | None = None,
        run_prompt_inputs: tuple[RunPromptInputEvidence, ...] = (),
        run_start_permit: RunStartPermitBinding | None = None,
        payload_admission: RunPayloadAdmission | AuditOnlyAdmission | None = None,
        payload_associations: tuple[PayloadAssociation, ...] = (),
        payload_context: RunPayloadContext | None = None,
        payload_dependencies: PayloadDependencyPlan | None = None,
        pre_effect_guard: Callable[[], None] | None = None,
    ) -> tuple[RecorderFactory, Any, CoordinationToken]:
        """Execute the DATABASE phase: create factory, begin run, record secrets.

        Args:
            config: Pipeline configuration.
            payload_store: PayloadStore for audit compliance.
            secret_resolutions: Optional secret resolution records.
            run_id: Optional caller-supplied run ID for audit correlation.
            initiated_by_user_id: Optional authenticated web user that initiated the run.
            auth_provider_type: Optional auth provider namespace for the initiating user.

        Returns:
            Tuple of (factory, run, coordination_token) where run has run_id
            and config_hash attributes. Fresh runs mint their epoch-1 seat
            atomically with the run header. An exact prepared-permit retry
            acquires a new seat before regenerating its pure initialization
            metadata; observing an existing run never confers its old token.

        Raises:
            Exception: Re-raises any database connection or initialization failure.
        """

        phase_start = time.perf_counter()
        locally_staged = payload_context is None and payload_admission is None
        try:
            self._events.emit(PhaseStarted(phase=PipelinePhase.DATABASE, action=PhaseAction.CONNECTING))

            # Serialize the first source's schema for resume type restoration.
            # This enables proper type coercion (datetime/Decimal) when resuming
            # from JSON payloads. Per-source schema contracts live exclusively in
            # ``run_sources`` (one row per declared source), populated by
            # ``run_main_processing_loop`` as each source iterates — this is the
            # G6 (elspeth-2e2f2184ab) contract. The run-level ``schema_contract``
            # singleton was deleted because writers and the integrity verifier
            # disagreed about which surface was authoritative.
            # ``runs.source_schema_json`` remains as the first source's typed-
            # resume header (single-source legacy shape) and is scheduled for
            # deletion when G6 (elspeth-2e2f2184ab) lands; multi-source resume
            # already reads per-source schemas from ``run_sources.schema_json``.
            first_source_name = next(iter(config.sources))
            first_source = config.sources[first_source_name]
            source_schema_json = json.dumps(first_source.output_schema.model_json_schema())

            run_id = resolve_new_run_id(run_id, run_start_permit, payload_admission, payload_context)
            payload_context = self._payload_context(
                payload_store,
                run_id=run_id,
                permit=run_start_permit,
                admission=payload_admission,
                associations=payload_associations,
                context=payload_context,
            )
            if payload_context is not None:
                payload_store = payload_context.store
                payload_admission = payload_context.admission
                payload_associations = payload_context.associations
            elif payload_admission is None:
                payload_admission = AuditOnlyAdmission()
            header_factory = RecorderFactory(self._db, payload_store=payload_store)
            worker_id = mint_worker_id(run_id)
            configured_mode = config.config["run_mode"] if "run_mode" in config.config else RunMode.LIVE
            replay_from_run_id = config.config["replay_from"] if "replay_from" in config.config else None
            policy = RunPayloadPolicy() if payload_context is None else payload_context.store.policy
            admission_check = partial(check_admission, self._db, payload_admission, permit=run_start_permit)
            checked = repeat_while_held(self._db, admission_check, policy=policy)
            run = repeat_while_held(
                self._db,
                lambda: header_factory.run_lifecycle.begin_run(
                    config=config.config,
                    rate_limit_policy=self._rate_limit_policy,
                    run_mode=RunMode(configured_mode),
                    replay_from_run_id=replay_from_run_id,
                    canonical_version=self._canonical_version,
                    source_schema_json=source_schema_json,
                    run_id=run_id,
                    initiated_by_user_id=initiated_by_user_id,
                    auth_provider_type=auth_provider_type,
                    openrouter_catalog_sha256=openrouter_catalog_sha256,
                    openrouter_catalog_source=openrouter_catalog_source,
                    leader_worker_id=worker_id,
                    web_plugin_policy_evidence=web_plugin_policy_evidence,
                    run_prompt_inputs=run_prompt_inputs,
                    run_start_permit=run_start_permit,
                    payload_admission=payload_admission,
                    payload_associations=payload_associations,
                    checked=checked,
                ),
                policy=policy,
            )
            admissions = RunStartAdmissionRepository(self._db)
            if run_start_permit is not None:
                admission = admissions.observe(run_start_permit)
                if admission is None or admission.state is not RunStartAdmissionState.PREPARED:
                    raise NonResumableRunError(
                        run.run_id,
                        "run has crossed its first-effect boundary; checkpoint resume is required",
                        cause=ResumeRefusalCause.FIRST_EFFECT_BOUNDARY_CROSSED,
                    )
            # An observed admission (including lost-reply readback) confers no
            # token. Only this invocation's fresh identity can claim epoch one.
            leader = header_factory.run_coordination.seat_holder(run_id=run.run_id)
            if leader is not None and leader.leader_worker_id == worker_id and leader.leader_epoch == 1 and leader.seat_live:
                coordination_token = CoordinationToken(run_id=run.run_id, worker_id=worker_id, leader_epoch=1)
            elif run_start_permit is not None:
                if payload_context is None:
                    raise PayloadAdmissionError("Prepared restart requires the promoted payload generation")
                coordination_token = repeat_while_held(
                    self._db,
                    lambda: header_factory.run_coordination.acquire_run_leadership(
                        run_id=run.run_id,
                        worker_id=worker_id,
                        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                        entry_point="prepared-restart",
                        payload_binding=payload_context.admission.binding,
                    ),
                    policy=policy,
                )
            else:
                raise PayloadAdmissionError(f"Run {run.run_id!r} already committed. Inspect or resume the existing run.")
            try:
                if run_start_permit is not None and pre_effect_guard is not None:
                    pre_effect_guard()
                if payload_context is not None:
                    # Activation resolves the promoted generation under the leader
                    # fence before a prepared restart resets initialization state.
                    with self._seat_kept_during_activation(header_factory, coordination_token, answered_beats):
                        active = payload_context.activate(
                            token=coordination_token, prepared_permit=run_start_permit, dependencies=payload_dependencies
                        )
                    factory = RecorderFactory(self._db, payload_store=active)
                else:
                    factory = header_factory
                if run_start_permit is not None:
                    admissions.reset_prepared_initialization(run_start_permit, coordination_token=coordination_token)
            except START_STOPS:
                limit_waits(self._db.engine)
                self._record_stopped_start(header_factory, coordination_token, phase_start, permit=run_start_permit)
                raise
            except BaseException:
                limit_waits(self._db.engine)
                self._release_startup_seat(header_factory, coordination_token)
                raise

            # Until the caller receives the token this phase owns the seat.
            try:
                self._record_deferred_secret_resolutions(factory, secret_resolutions, coordination_token=coordination_token)
                started = RunStarted(
                    timestamp=_canonical_trace_started_at(run.started_at),
                    run_id=run.run_id,
                    config_hash=run.config_hash,
                    source_plugin=first_source.name,
                    rate_limit_policy=RateLimitSummary.from_policy(self._rate_limit_policy),
                )
                self._ceremony.emit_telemetry(started)
                self._events.emit(started)
                self._events.emit(PhaseCompleted(phase=PipelinePhase.DATABASE, duration_seconds=time.perf_counter() - phase_start))
            except START_STOPS:
                limit_waits(self._db.engine)
                self._record_stopped_start(factory, coordination_token, phase_start, permit=run_start_permit)
                raise
            except BaseException:
                limit_waits(self._db.engine)
                # No source has been read in this phase, so nothing could
                # continue this run: it is recorded as failed whatever the
                # caller asked for when the audit database gives no answer.
                finalization = RunFinalization()
                try:
                    with best_effort("Finalize failed database initialization", run_id=run.run_id):
                        self._ceremony.emit_failed_ceremony(
                            run.run_id, factory, phase_start, finalization=finalization, coordination_token=coordination_token
                        )
                finally:
                    finalization.release(factory, coordination_token=coordination_token)
                raise
        except BaseException as e:
            limit_waits(self._db.engine)
            # Retention clears what a stop leaves, as in _source_payloads.
            clears = locally_staged and not isinstance(e, START_STOPS)
            if clears and payload_context is not None and not isinstance(e, PayloadCommitUnknown):
                self._retire_failed_staging(payload_context)
            self._ceremony.emit_phase_error(PipelinePhase.DATABASE, e)
            raise  # CRITICAL: Always re-raise - database connection failure is fatal

        return factory, run, coordination_token

    @staticmethod
    def _record_deferred_secret_resolutions(
        factory: RecorderFactory,
        secret_resolutions: list[SecretResolutionInput] | None,
        *,
        coordination_token: CoordinationToken,
    ) -> None:
        """Forward the epoch-1 leader token by value into the deferred secret-resolution write (ADR-048 §3)."""
        if secret_resolutions:
            factory.run_lifecycle.record_secret_resolutions(secret_resolutions, coordination_token=coordination_token)

    @staticmethod
    def _record_preflight_results(
        factory: RecorderFactory,
        preflight_results: PreflightResult | None,
        *,
        coordination_token: CoordinationToken,
    ) -> None:
        """Forward the leader token by value into the deferred pre-flight write (ADR-048 §3)."""
        if preflight_results is not None:
            factory.run_lifecycle.record_preflight_results(preflight_results, coordination_token=coordination_token)

    def _delete_checkpoints_after_success(self, *, coordination_token: CoordinationToken) -> None:
        """Purge the finalized run's resume anchors under the leader token (ADR-048 §3).

        The delete is epoch-fenced (ADR-030 §C.4 row 5): a deposed leader
        cannot destroy the new leader's checkpoints, and the token travels
        here by value from the seat ``begin_run`` minted.
        """
        self._checkpoints.delete_checkpoints(coordination_token=coordination_token)

    def execute_export_phase(
        self,
        factory: RecorderFactory,
        run_id: str,
        settings: ElspethSettings,
        sink_factory: Callable[[str], SinkEffectRuntimeBinding],
        *,
        payload_store: PayloadStore,
        audit_export_content_store: AuditExportContentStore,
        audit_export_content_store_resolver: AuditExportContentStoreResolver,
        worker_id: str,
        coordination_token: CoordinationToken,
    ) -> None:
        """Execute the EXPORT phase: export Landscape data to configured sink.

        Args:
            factory: RecorderFactory for status tracking.
            run_id: Run identifier.
            settings: Full settings (export config accessed from settings.landscape.export).
            sink_factory: Creates a fresh sink instance by name for export.

        Raises:
            Exception: Re-raises any export failure (run is still "completed" in Landscape).
        """

        export_config = settings.landscape.export
        binding, sink_effect_admission = prepare_audit_export_binding(settings, sink_factory)
        with ExitStack() as prepared_sink:
            prepared_sink.callback(_close_failed_export_binding, binding)
            _validate_audit_export_binding_provenance(settings, binding)
            factory.run_lifecycle.set_export_status(
                status=ExportStatus.PENDING,
                export_format=export_config.format,
                export_sink=export_config.sink,
                coordination_token=coordination_token,
            )

            phase_start = time.perf_counter()
            try:
                self._events.emit(PhaseStarted(phase=PipelinePhase.EXPORT, action=PhaseAction.EXPORTING, target=export_config.sink))

                # Emit telemetry PhaseChanged for EXPORT
                self._ceremony.emit_telemetry(
                    PhaseChanged(
                        timestamp=datetime.now(UTC),
                        run_id=run_id,
                        phase=PipelinePhase.EXPORT,
                        action=PhaseAction.EXPORTING,
                    )
                )

                # From this call onwards the export operation owns sink teardown.
                prepared_sink.pop_all()
                export_landscape(
                    self._db,
                    run_id,
                    settings,
                    sink_factory,
                    prepared_binding=binding,
                    sink_effect_admission=sink_effect_admission,
                    payload_store=payload_store,
                    audit_export_content_store=audit_export_content_store,
                    audit_export_content_store_resolver=audit_export_content_store_resolver,
                    worker_id=worker_id,
                    coordination_token=coordination_token,
                )

                factory.run_lifecycle.set_export_status(status=ExportStatus.COMPLETED, coordination_token=coordination_token)
                self._events.emit(PhaseCompleted(phase=PipelinePhase.EXPORT, duration_seconds=time.perf_counter() - phase_start))
            except BaseException as export_error:
                self._ceremony.emit_phase_error(PipelinePhase.EXPORT, export_error, target=export_config.sink)
                with best_effort(
                    "Export status FAILED recording",
                    run_id=run_id,
                    original_error=type(export_error).__name__,
                ):
                    factory.run_lifecycle.set_export_status(
                        status=ExportStatus.FAILED,
                        error=str(export_error),
                        coordination_token=coordination_token,
                    )
                # Re-raise so caller knows export failed
                # (run is still "completed" in Landscape)
                raise

    def run(
        self,
        config: PipelineConfig,
        graph: ExecutionGraph | None = None,
        settings: ElspethSettings | None = None,
        *,
        admitted_run: AdmittedRun | None = None,
        payload_store: PayloadStore,
        payload_policy: RunPayloadPolicy | None = None,
        audit_export_content_store: AuditExportContentStore | None = None,
        audit_export_content_store_resolver: AuditExportContentStoreResolver | None = None,
        secret_resolutions: list[SecretResolutionInput] | None = None,
        preflight_results: PreflightResult | None = None,
        shutdown_event: threading.Event | None = None,
        sink_factory: Callable[[str], SinkEffectRuntimeBinding] | None = None,
        run_id: str | None = None,
        initiated_by_user_id: str | None = None,
        auth_provider_type: str | None = None,
        openrouter_catalog_sha256: str | None = None,
        openrouter_catalog_source: str | None = None,
        web_plugin_policy_evidence: WebPluginPolicyEvidence | None = None,
        run_prompt_inputs: tuple[RunPromptInputEvidence, ...] = (),
        check_coordination_latch: Callable[[], None] | None,
        stop_cause: Callable[[], StopCause] | None,
        stop_ends_waits: Callable[[], bool] | None = None,
        initialize_database_phase: InitializeDatabasePhase,
        pre_effect_guard: Callable[[], None] | None = None,
        run_start_permit: RunStartPermitBinding | None = None,
        payload_admission: RunPayloadAdmission | AuditOnlyAdmission | None = None,
        payload_associations: tuple[PayloadAssociation, ...] = (),
        payload_context: RunPayloadContext | None = None,
        store_unanswered: StoreUnansweredPolicy = StoreUnansweredPolicy.FAIL,
        execute_run: ExecuteRun,
    ) -> RunResult:
        """Execute a pipeline run (see ``Orchestrator.run`` for the public contract).

        The two seams (``initialize_database_phase``, ``execute_run``) are the
        facade's bound delegator methods, resolved at each ``Orchestrator.run``
        call so class- and instance-level test patches are honoured.

        Raises:
            OrchestrationInvariantError: If graph or payload_store is not provided
        """
        if graph is None:
            raise OrchestrationInvariantError("ExecutionGraph is required. Build with ExecutionGraph.from_plugin_instances()")
        if payload_store is None:
            raise OrchestrationInvariantError("PayloadStore is required for audit compliance.")

        run_id = resolve_new_run_id(run_id, run_start_permit, payload_admission, payload_context)
        runtime_mode = require_runtime_run_mode(config, settings, admitted_run, self._issued_runs)
        admit_source_run(self._db, runtime_mode, current_run_id=run_id)
        audited_sources: Mapping[str, AuditedSource] | None = None
        source_run_id = runtime_mode.replay_from if runtime_mode.mode is not RunMode.LIVE else None
        if runtime_mode.mode is not RunMode.LIVE:
            if source_run_id is None:
                raise OrchestrationInvariantError("Replay/verify source run ID is missing")
            admit_source_configuration(
                RecorderFactory.read_only(self._db),
                source_run_id=source_run_id,
                config=config,
                canonical_version=self._canonical_version,
            )

        # Fail fast on missing export resources (elspeth-749e75a59b): when
        # export is enabled, the sink factory and durable content-store
        # resources are REQUIRED and must be validated BEFORE any irreversible
        # work — run-row creation, pipeline processing, terminal finalize,
        # checkpoint deletion, and leader-seat release. The identical checks
        # at the export-phase call site below remain as a fail-closed backstop
        # (and narrow the Optional types for the execute_export_phase call).
        if settings is not None and settings.landscape.export.enabled:
            if sink_factory is None:
                raise ValueError(
                    "Export is enabled but no sink_factory was provided to orchestrator.run(). "
                    "The caller must supply a sink_factory so the export phase can create "
                    "a fresh sink instance (the pipeline's sinks are already closed)."
                )
            if audit_export_content_store is None:
                raise ValueError(
                    "Export is enabled but no audit_export_content_store was provided; "
                    "the durable winning store must be resolved explicitly."
                )
            if audit_export_content_store_resolver is None:
                raise ValueError(
                    "Export is enabled but no audit_export_content_store_resolver was provided; "
                    "prior immutable winning store IDs must remain resolvable."
                )

        # ADR-010 §Decision 3: assert registry non-empty and freeze both
        # registries before any row is processed. prepare_for_run() is
        # idempotent when the registry is already frozen (short-circuits on
        # repeat calls from multi-run test suites). The non-empty assertion
        # only fires on the first call per process lifetime; subsequent calls
        # trust the earlier freeze was performed after a passing assertion.
        prepare_for_run()

        # Schema validation now happens in ExecutionGraph.validate() during graph construction
        self._checkpoints.reset_sequence()

        # OpenRouter catalog snapshot is mandatory for the audit trail —
        # every run records which model catalog blessed its decisions.
        # Resolution happens at the L3 entry point (web lifespan, CLI
        # bootstrap) so the engine (L2) doesn't import from plugins (L3);
        # arrival here with ``None`` is a programmer bug in the caller
        # and crashes loudly rather than writing NULL into the audit row.
        if openrouter_catalog_sha256 is None or openrouter_catalog_source is None:
            raise OrchestrationInvariantError(
                "openrouter_catalog_sha256 and openrouter_catalog_source are required. "
                "Resolve via plugins.transforms.llm.model_catalog.read_openrouter_catalog_snapshot_id() "
                "at the L3 entry point (web lifespan or CLI bootstrap) and pass through."
            )

        # DATABASE phase - create factory and begin run (mints the epoch-1
        # leader seat — ADR-030 uniformity rule)
        if check_coordination_latch is not None:
            check_coordination_latch()
        locally_staged = payload_context is None and payload_admission is None
        dependencies = (
            PayloadDependencyPlan.from_graph(graph)
            if isinstance(payload_store, FilesystemPayloadStore) or payload_context is not None
            else None
        )
        caller_authority = CallerAuthorityGuard(check_coordination_latch)
        _heartbeat: RunHeartbeatThread | None = None

        def _check_authority_while_waiting() -> None:
            # Before the heartbeat starts, only the caller can lose the run.
            if _heartbeat is not None:
                _heartbeat.check_and_raise()
            caller_authority.check()

        # From here on the run waits for a lock that is held, until a stop. The
        # end of a run that did not complete is written with ordinary limits.
        lock_waits = RunLockWaits(self._db.engine, run_id=run_id, stop=shutdown_event, check_authority=_check_authority_while_waiting)
        with ExitStack() as startup_failure:
            startup_failure.push(partial(self._report_stopped_start, run_id))
            lock_waits.start()
            startup_failure.callback(lock_waits.end)
            staged = repeat_while_held(
                self._db,
                lambda: self._payload_context(
                    payload_store,
                    run_id=run_id,
                    permit=run_start_permit,
                    admission=payload_admission,
                    associations=payload_associations,
                    context=payload_context,
                    policy=payload_policy,
                ),
                policy=payload_policy or RunPayloadPolicy(),
            )
            with self._source_payloads(
                staged,
                mode=runtime_mode.mode,
                source_run_id=source_run_id,
                permit=run_start_permit,
                locally_staged=locally_staged,
            ) as (payload_context, committed):
                if payload_context is not None:
                    payload_store = payload_context.store
                if source_run_id is not None and not committed:
                    audited_sources = prepare_audited_sources(
                        RecorderFactory.read_only(self._db, payload_store=payload_store),
                        source_run_id,
                        config.sources,
                        source_store=payload_store,
                    )
                if payload_context is not None:
                    payload_admission = payload_context.admission
                    payload_associations = payload_context.associations
                elif payload_admission is None:
                    payload_admission = AuditOnlyAdmission()
                answered_beats = AnsweredBeats()
                factory, run, coordination_token = initialize_database_phase(
                    config,
                    payload_store,
                    secret_resolutions,
                    run_id=run_id,
                    initiated_by_user_id=initiated_by_user_id,
                    auth_provider_type=auth_provider_type,
                    openrouter_catalog_sha256=openrouter_catalog_sha256,
                    openrouter_catalog_source=openrouter_catalog_source,
                    answered_beats=answered_beats,
                    web_plugin_policy_evidence=web_plugin_policy_evidence,
                    run_prompt_inputs=run_prompt_inputs,
                    run_start_permit=run_start_permit,
                    payload_admission=payload_admission,
                    payload_associations=payload_associations,
                    payload_context=payload_context,
                    payload_dependencies=dependencies,
                    pre_effect_guard=pre_effect_guard if run_start_permit is not None else None,
                )
                startup_failure.callback(self._release_startup_seat, factory, coordination_token)
                startup_failure.callback(lock_waits.limit)
            if payload_context is not None:
                if factory.payload_store is None:
                    raise PayloadAdmissionError("RUN admission did not activate a payload store")
                payload_store = factory.payload_store
            if source_run_id is not None and committed:
                audited_sources = prepare_audited_sources(
                    RecorderFactory.read_only(self._db, payload_store=payload_store),
                    source_run_id,
                    config.sources,
                    source_store=payload_store,
                )
            factory.audited_sources = audited_sources
            if pre_effect_guard is not None:
                pre_effect_guard()
            startup_failure.pop_all()
        finalization = RunFinalization()
        left_for_successor = False
        completed_result: RunResult | None = None
        run_start_time = time.perf_counter()
        run_span_stack = ExitStack()
        # One rule for a stop, from the first row to the last write of the run, whichever that is.
        until_the_last_write = ExitStack()

        try:
            self._record_preflight_results(factory, preflight_results, coordination_token=coordination_token)
            _heartbeat = RunHeartbeatThread(
                factory.run_coordination, member_token=coordination_token.membership, answered_beats=answered_beats
            )
            _heartbeat.start()

            def _check_combined_coordination_latch() -> None:
                """Require both the engine seat and optional caller authority."""
                _heartbeat.check_and_raise()
                caller_authority.check()

            def begin_plugin_effects() -> RecorderFactory | None:
                nonlocal factory, payload_store
                _check_combined_coordination_latch()
                if run_start_permit is not None:
                    if payload_context is None:
                        raise PayloadAdmissionError("RUN start permit requires the promoted payload generation")
                    RunStartAdmissionRepository(self._db).mark_executing(run_start_permit, coordination_token=coordination_token)
                    payload_store = payload_context.activate(token=coordination_token, dependencies=dependencies)
                    factory = RecorderFactory(self._db, payload_store=payload_store)
                    factory.audited_sources = audited_sources
                    return factory
                return None

            _check_combined_coordination_latch()
            run_span_stack.enter_context(
                self._span_factory.run_span(
                    run.run_id,
                    trace_started_at=run.started_at,
                )
            )
            active_event, active_cause = until_the_last_write.enter_context(
                stop_signal_context(shutdown_event, stop_cause, ends_waits=lock_waits.second_signal)
            )
            until_the_last_write.enter_context(
                lock_waits.stopped_by(active_event, ends_waits=stop_ends_waits, tells=shutdown_event is None)
            )
            result = execute_run(
                factory,
                run.run_id,
                config,
                graph,
                settings,
                admitted_run=admitted_run,
                payload_store=payload_store,
                shutdown_event=active_event,
                coordination_token=coordination_token,
                answered_beats=answered_beats,
                # ADR-030 §A.3 / §C.2: wire the heartbeat latch into the
                # per-row drain boundary so a deposed leader raises
                # RunWorkerEvictedError without waiting for the next fenced
                # write to refuse.  The latch is an optimization on top of the
                # epoch/membership fences — both independently refuse the same
                # writes — but the latch surfaces the condition proactively.
                check_coordination_latch=_check_combined_coordination_latch,
                stop_cause=active_cause,
                before_plugin_effects=begin_plugin_effects,
            )

            # ADR-030 §D (audit-derived terminal status on ALL paths — bug
            # elspeth-ff6d48c180): the normal completion arm now derives its
            # terminal status AND counters from the audit trail, exactly like
            # both resume branches. Sequencing is sound here: _execute_run
            # returned only after the end-of-source flushes, the sink writes
            # and sweep_deferred_invariants_or_crash committed, so every
            # outcome is visible to the derive. The live loop counters are
            # demoted to a parity cross-check (loud on unexplained mismatch;
            # the one documented rows_coalesce_failed corner, audit exceeding
            # live, is tolerated — see assert_terminal_counter_parity).
            _check_combined_coordination_latch()
            # Durable post-condition beside the deferred-invariant sweep: no
            # bound group converged unsettled (elspeth-76e936568e). Same
            # contract — the run is still RUNNING, a refusal propagates to the
            # except arms below and finalizes FAILED.
            assert_bound_groups_settled_from_audit(self._db, run.run_id, graph)
            terminal_status, audit_counters = derive_terminal_status_from_audit(factory, run.run_id)
            assert_terminal_counter_parity(live=result, audit=audit_counters, run_id=run.run_id)

            # Complete run with reproducibility grade computation
            _check_combined_coordination_latch()
            result = audit_counters.to_run_result(run.run_id, terminal_status)
            rows_discarded_by_source = factory.run_status_projection.count_rows_discarded_by_source(run.run_id)
            completed_result = result
            finalization.finalize(factory, terminal_status, coordination_token=coordination_token)

            # Delete checkpoints on successful completion (checkpoints are
            # for recovery, not needed after success). LEADER WORK: the
            # delete is epoch-fenced (ADR-030 §C.4 row 5), so it must run
            # BEFORE the seat release vacates the fence's CAS target.
            _check_combined_coordination_latch()
            with cleanup_after_the_end(run.run_id):
                self._delete_checkpoints_after_success(coordination_token=coordination_token)

            # Emit telemetry AFTER Landscape finalize succeeds
            run_duration = time.perf_counter() - run_start_time
            self._ceremony.emit_run_finished(
                run_id=run.run_id,
                status=terminal_status,
                row_count=result.rows_processed,
                duration_seconds=run_duration,
            )

            # EXPORT phase - post-run landscape export (if enabled). A failed run
            # has none: it can still be resumed, so its audit record is not final.
            if settings is not None and settings.landscape.export.enabled and terminal_status in _EXPORT_TERMINAL:
                if sink_factory is None:
                    raise ValueError(
                        "Export is enabled but no sink_factory was provided to orchestrator.run(). "
                        "The caller must supply a sink_factory so the export phase can create "
                        "a fresh sink instance (the pipeline's sinks are already closed)."
                    )
                if audit_export_content_store is None:
                    raise ValueError(
                        "Export is enabled but no audit_export_content_store was provided; "
                        "the durable winning store must be resolved explicitly."
                    )
                if audit_export_content_store_resolver is None:
                    raise ValueError(
                        "Export is enabled but no audit_export_content_store_resolver was provided; "
                        "prior immutable winning store IDs must remain resolvable."
                    )
                _check_combined_coordination_latch()
                # The run is complete, and the export does not look for a stop. So the
                # first Ctrl-C ends it, also while it waits for a lock.
                with interrupt_context(active_event, end_waits=lock_waits.interrupting_signal) if shutdown_event is None else nullcontext():
                    self.execute_export_phase(
                        factory,
                        run.run_id,
                        settings,
                        sink_factory,
                        payload_store=payload_store,
                        audit_export_content_store=audit_export_content_store,
                        audit_export_content_store_resolver=audit_export_content_store_resolver,
                        worker_id=coordination_token.worker_id,
                        coordination_token=coordination_token,
                    )

            # ADR-030 §A.3: stop the heartbeat thread BEFORE releasing the
            # seat — the thread must not beat the seat after it is vacated.
            finalization.stop_heartbeat(_heartbeat)

            # Seat hygiene (ADR-030 §D): the leader releases its seat AFTER
            # the terminal finalize succeeds AND after the export phase, whose
            # status writes are leader-fenced (ADR-048): a vacated seat would
            # refuse them. Best-effort — a failed release leaves the seat to
            # lapse on its liveness window; it must never un-complete a run.
            finalization.release(factory, coordination_token=coordination_token)
            until_the_last_write.close()

            _heartbeat.raise_fatal_failure()

            # Emit RunSummary event with final metrics.  Map the new
            # terminal status onto the CLI exit-code taxonomy via
            # ``cli_completion_for`` so the operator-facing CLI summary
            # remains coherent with /api/runs/{rid}.
            cli_status, exit_code = cli_completion_for(terminal_status)
            total_duration = time.perf_counter() - run_start_time
            self._ceremony.emit_run_summary(
                run_id=run.run_id,
                status=cli_status,
                rows_processed=result.rows_processed,
                rows_succeeded=result.rows_succeeded,
                rows_failed=result.rows_failed,
                rows_quarantined=result.rows_quarantined,
                rows_sent_to_fallback=result.rows_sent_to_fallback,
                rows_split_or_combined=result.rows_split_or_combined,
                rows_discarded_by_source=rows_discarded_by_source,
                duration_seconds=total_duration,
                exit_code=exit_code,
                rows_routed_success=result.rows_routed_success,
                rows_routed_failure=result.rows_routed_failure,
                routed_destinations=result.routed_destinations,
                collector_groups_failed=result.collector_groups_failed,
                sources_cut_short=result.sources_cut_short,
            )

            return result

        except BaseException as caught:
            exc = interrupted_run(run.run_id) if isinstance(caught, LockWaitStopped) else caught
            if not isinstance(exc, GracefulShutdownError):
                # A failure is recorded with ordinary limits.
                until_the_last_write.close()
                lock_waits.limit()
                with best_effort("Stop fresh run heartbeat during failure", run_id=run.run_id):
                    finalization.stop_heartbeat(_heartbeat)
            pending = exc.original_error if isinstance(exc, _RunFailedWithPartialResultError) else exc
            caller_authority.raise_on_loss(pending)
            if finalization.status is RunStatus.RUNNING:
                # An ending is about to be recorded. The caller is asked once
                # more first. Then an audit database that gave no answer may
                # leave the run for a successor (unanswered_ending.py); the
                # states are this process's own, since that database is away.
                caller_authority.ask_before_stamp(pending)
                left_for_successor = leaves_run_for_successor(
                    store_unanswered,
                    pending,
                    self._source_progress.states(run.run_id, config.sources),
                    run_id=run.run_id,
                    heartbeat_failure=finalization.heartbeat_failure(_heartbeat),
                )
            if not left_for_successor:
                with finalization.may_be_left_open(run.run_id), best_effort("Report fresh run failure", run_id=run.run_id):
                    if finalization.status is RunStatus.RUNNING:
                        if isinstance(exc, GracefulShutdownError):
                            self._ceremony.emit_interrupted_ceremony(
                                run.run_id, factory, exc, run_start_time, finalization=finalization, coordination_token=coordination_token
                            )
                        else:
                            self._ceremony.emit_failed_ceremony(
                                run.run_id,
                                factory,
                                run_start_time,
                                exc.partial_result if isinstance(exc, _RunFailedWithPartialResultError) else None,
                                finalization=finalization,
                                coordination_token=coordination_token,
                            )
                    elif finalization.status is not None and completed_result is not None and not finalization.release_attempted:
                        self._ceremony.emit_partial_summary(
                            run_id=run.run_id,
                            result=completed_result,
                            rows_discarded_by_source=rows_discarded_by_source,
                            start_time=run_start_time,
                        )
            if isinstance(exc, _RunFailedWithPartialResultError):
                raise_keeping_own_links(exc.original_error.with_traceback(exc.original_traceback))
            if finalization.left_open_by is not None:
                raise exc from finalization.left_open_by
            if exc is not caught:
                raise exc from caught
            raise
        finally:
            try:
                with best_effort("Stop fresh run heartbeat during cleanup", run_id=run.run_id):
                    finalization.stop_heartbeat(_heartbeat)
                finalization.release(
                    factory,
                    coordination_token=coordination_token,
                    authority_lost=caller_authority.lost,
                    left_for_successor=left_for_successor,
                )
            finally:
                try:
                    until_the_last_write.close()
                finally:
                    lock_waits.end()
                    self._source_progress.forget(run.run_id)
                    try:
                        run_span_stack.__exit__(*sys.exc_info())
                    finally:
                        try:
                            self._ceremony.safe_flush_telemetry()
                        finally:
                            finalization.check_final_heartbeat(_heartbeat)
