"""Effect-only sink execution with durable artifact and diversion recording."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass, replace
from functools import reduce
from types import MappingProxyType
from typing import TYPE_CHECKING, NamedTuple, cast

from pydantic import ValidationError

import elspeth.contracts.errors as contract_errors
from elspeth.contracts import (
    Artifact,
    ExecutionError,
    NodeStateOpen,
    PendingOutcome,
    SinkProtocol,
    TokenInfo,
)
from elspeth.contracts.audit import NodeAttempt, NodeState, NodeStateFailed, TokenRef
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.declaration_contracts import (
    AggregateDeclarationContractViolation,
    BoundaryInputs,
    BoundaryOutputs,
    DeclarationContractViolation,
    DispatchSite,
    registered_declaration_contracts_for_site,
)
from elspeth.contracts.diversion import OutputRefusalKind, RowDiversion
from elspeth.contracts.enums import NodeStateStatus, NodeType, RoutingMode, RunMode, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import (
    AuditIntegrityError,
    FrameworkBugError,
    HeaderSpelledDeclarationViolation,
    OrchestrationInvariantError,
    PluginContractViolation,
    RunLeadershipLostError,
    RunMembershipLostError,
    SinkDiversionReason,
    SinkRequiredFieldsViolation,
    SinkTransactionalInvariantError,
)
from elspeth.contracts.field_spelling import DeclaredSpellings
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import canonical_json_loads, stable_hash
from elspeth.contracts.header_modes import first_free_fallback_name, merge_original_header_contracts, with_rendered_headers
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.safe_validation_errors import safe_validation_error_text
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.secret_scrub import scrub_payload_for_audit, scrub_text_for_audit
from elspeth.contracts.sink import OutputValidationResult
from elspeth.contracts.sink_effect_http import HTTPSinkEffectCapability, SinkEffectHTTPEnvironment, SinkEffectHTTPPostFactory
from elspeth.contracts.sink_effects import (
    DIVERSION_REASON_FIELD,
    DIVERSION_TIMESTAMP_FIELD,
    DIVERTED_FROM_FIELD,
    SinkEffectAttemptAction,
    SinkEffectAttemptState,
    SinkEffectAuditContextCapability,
    SinkEffectFinalizationMember,
    SinkEffectInputKind,
    SinkEffectMemberCandidate,
    SinkEffectPipelineMembersInput,
    SinkEffectReservationRequest,
    SinkEffectRole,
    SinkEffectRoutingContext,
    SinkEffectRuntimeBinding,
)
from elspeth.contracts.types import NodeID
from elspeth.core.canonical import canonical_json as pipeline_canonical_json
from elspeth.core.canonical import normalize_for_canonical
from elspeth.core.clock import Clock
from elspeth.core.config import sink_effect_target_config
from elspeth.core.landscape.data_flow.serialization import read_node_error
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_attempt_results import decode_sink_effect_returned_result
from elspeth.core.landscape.execution.sink_effect_identity import compute_pipeline_effect_request_hashes, resolve_sink_effect_members
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.core.operations import _render_exception
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.clock import DEFAULT_CLOCK
from elspeth.engine.executors.declaration_dispatch import run_boundary_checks
from elspeth.engine.executors.declared_input_miss import classify_declared_input_miss, declared_input_proof_entry
from elspeth.engine.executors.refused_rows_effect import RefusedRowsEffect
from elspeth.engine.executors.replay_sink_effect import VirtualReplaySinkEffect, durable_diversion_attributions
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionRequest,
    SinkEffectExecutionSeam,
    SinkOutputHeldError,
    _SinkEffectAdapter,
)
from elspeth.engine.executors.sink_refusal import refusal_context, schema_refusal, verify_recorded_refusal
from elspeth.engine.executors.sink_required_fields import _format_optional_missing_fields_context
from elspeth.engine.spans import SpanFactory

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    import threading

    from elspeth.contracts.routing import EdgeInfo
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.landscape.factory import RecorderFactory


def _resume_target_headers(
    factory: RecorderFactory, run_id: str, graph: ExecutionGraph, node_id: str, fields: set[str], target_fields: tuple[str, ...]
) -> dict[str, str]:
    """Read each incoming producer's evidence; walk through single-input transforms for fields it hasn't recorded yet."""
    sources = factory.run_lifecycle.get_source_field_resolutions(run_id)

    def producer_headers(edge: EdgeInfo) -> dict[str, str]:
        stages = []
        while True:
            producer = graph.get_node_info(edge.from_node)
            observed: dict[str, str] = {}
            if edge.mode is not RoutingMode.DIVERT or producer.node_type is NodeType.SOURCE:
                _, output = factory.data_flow.get_node_contracts(run_id, producer.node_id)
                if output is not None:
                    observed = {field.normalized_name: field.original_name for field in output.fields}
            if producer.node_type is NodeType.SOURCE:
                record = sources.get(producer.node_id)
                mapping = record.resolution_mapping if record is not None else None
                if mapping is None and len(graph.get_sources()) == 1:
                    mapping = factory.run_lifecycle.get_source_field_resolution(run_id)
                if mapping is not None:
                    if len(set(mapping.values())) != len(mapping):
                        raise ValueError("Source field-resolution mapping has duplicate normalized names")
                    observed.update((key, original) for original, key in mapping.items())
                break
            incoming = graph.get_incoming_edges(producer.node_id)
            if producer.node_type not in (NodeType.TRANSFORM, NodeType.GATE, NodeType.QUEUE) or len(incoming) != 1:
                break
            if producer.node_type is NodeType.TRANSFORM and edge.mode is not RoutingMode.DIVERT:
                stages.append((producer, observed))
            # A failed transform forwards its input, before any successful rename.
            edge = incoming[0]

        for transform, durable in reversed(stages):
            observed = transform.forwarded_original_headers(observed) | durable
        return observed

    candidates = [producer_headers(edge) for edge in graph.get_incoming_edges(node_id)]
    known: dict[str, str] = {}
    for key in fields:
        names = {candidate.get(key) for candidate in candidates}
        if len(names) == 1 and None not in names:
            known[key] = candidates[0][key]
        elif len(names) > 1 and (key in target_fields or names.intersection(target_fields)):
            raise ValueError(f"Original header spelling for {key!r} is ambiguous across incoming routes")
    return known


def validate_original_header_target(
    factory: RecorderFactory, run_id: str, node_id: str, sink: SinkProtocol, *, graph: ExecutionGraph
) -> OutputValidationResult:
    """Restore this sink's post-transform names before inspecting its existing target."""
    _, contract = factory.data_flow.get_node_contracts(run_id, node_id)
    if contract is not None:
        sink.bind_original_header_contract(contract)
    result = sink.validate_output_target()
    if not result.target_fields or not sink.input_schema.model_fields:
        return result
    observed = {} if contract is None else {field.normalized_name: field.original_name for field in contract.fields}
    fields = set(sink.input_schema.model_fields) - observed.keys()
    if not fields or (result.valid and set(result.target_fields) <= set(observed.values())):
        return result
    # The target can predate the run. A sparse first append may have recorded
    # only some of its fields; a default normalized spelling is no proof of identity.
    known = _resume_target_headers(factory, run_id, graph, node_id, fields, result.target_fields)
    if not known:
        return result
    # Once a rename has transferred a spelling, the old key cannot explain a
    # second on-disk field through the renderer's identity fallback.
    occupied = set(observed.values())
    if any(
        original in occupied and (key in result.target_fields or key in sink.declared_required_fields) for key, original in known.items()
    ):
        return OutputValidationResult.failure("Original header spelling is already owned by a different recorded sink field")
    resolution = {original: key for key, original in known.items()}
    if len(known) != len(resolution):
        return OutputValidationResult.failure("Multiple declared fields map to the same original header")
    sink.set_resume_field_resolution(resolution)
    return sink.validate_output_target()


@dataclass(frozen=True, slots=True)
class DiversionCounts:
    """Split sink diversion counts by ADR-019 terminal flavor."""

    failsink_mode: int = 0
    discard_mode: int = 0

    @property
    def total(self) -> int:
        return self.failsink_mode + self.discard_mode


@dataclass(frozen=True, slots=True)
class _MemberDiversion:
    """Why one output refused one row."""

    reason: str
    reason_hash: str
    error_hash: str
    kind: OutputRefusalKind
    type_fields: tuple[str, ...] = ()
    # Set when the sink never saw the row, because a field it requires is missing.
    missing_fields: SinkRequiredFieldsViolation | None = None

    @classmethod
    def before_the_sink(
        cls,
        reason: str,
        *,
        kind: OutputRefusalKind,
        type_fields: tuple[str, ...] = (),
        missing_fields: SinkRequiredFieldsViolation | None = None,
    ) -> _MemberDiversion:
        """A refusal by what the sink declares. ``reason`` names no row or token, so equal refusals have equal hashes."""
        return cls(
            reason=reason,
            reason_hash=stable_hash({"diversion_reason": reason}),
            error_hash=compute_error_hash(reason),
            kind=kind,
            type_fields=type_fields,
            missing_fields=missing_fields,
        )


class _OutputRow(NamedTuple):
    """A row as an output gets it."""

    token: TokenInfo
    row: dict[str, object]


_BoundaryViolation = DeclarationContractViolation | AggregateDeclarationContractViolation | PluginContractViolation


@dataclass(frozen=True, slots=True)
class _RowCheck:
    """What one check of a write's rows against the output's declarations found.

    ``refused`` holds the rows that do not fit, each with its reason. A finding
    that is no fault of a row is in ``ends_run``; then no row is refused.
    """

    refused: Mapping[str, _MemberDiversion]
    ends_run: _BoundaryViolation | None = None

    def __post_init__(self) -> None:
        freeze_fields(self, "refused")


class _FallbackRow(NamedTuple):
    """A row its output refused, as it goes to the fallback, with its state at that output."""

    enriched: _OutputRow
    caller_index: int
    primary_state: NodeState
    generated_keys: tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class _DurablePartition:
    """Which rows one output accepted and which it refused, from its recorded effects."""

    effect_id_by_token: Mapping[str, str]
    accepted_token_ids: frozenset[str]
    diversion_by_token: Mapping[str, _MemberDiversion]

    def __post_init__(self) -> None:
        freeze_fields(self, "effect_id_by_token", "diversion_by_token")


@dataclass(frozen=True, slots=True)
class _EffectPrimaryWrite:
    artifact: Artifact
    diversions: tuple[RowDiversion, ...]
    diversion_error_hashes: Mapping[int, str]
    diversion_reason_hashes: Mapping[int, str]
    accepted_token_ids: frozenset[str]
    primary_effect_id_by_token: Mapping[str, str]

    def __post_init__(self) -> None:
        freeze_fields(self, "diversion_error_hashes", "diversion_reason_hashes", "primary_effect_id_by_token")


class SinkExecutor:
    """Executes sinks with artifact recording.

    Every non-empty batch executes through the sink-effect protocol:
    1. Open or recover the batch's node states.
    2. Reconcile or publish the primary effect and finalize accepted members.
    3. Route diverted members through a linked failsink effect or durable discard.
    4. Checkpoint only after the selected terminal path is exact.

    CRITICAL: Every token reaching a sink gets a node_state at the primary
    sink. Accepted rows get COMPLETED; diverted rows get FAILED (the row
    didn't reach its destination). Failsink-mode diverted tokens also get
    a second node_state at the failsink (COMPLETED — the row was written
    there). Discard-mode diverted tokens have only the primary FAILED state.

    Note: Unlike TransformExecutor/GateExecutor/AggregationExecutor, SinkExecutor
    does NOT use StepResolver. Sinks are not DAG processing nodes — their step is
    always max(processing_steps) + 1, computed by RowProcessor.resolve_sink_step()
    and passed as step_in_pipeline by the orchestrator. This is intentional: sinks
    exist after all processing nodes and have a fixed, deterministic step position.

    Example:
        executor = SinkExecutor(execution, data_flow, span_factory, run_id)
        artifact, diversion_counts = executor.write(
            sink=my_sink,
            tokens=tokens_to_write,
            ctx=ctx,
            step_in_pipeline=5,
            sink_name="output",
            pending_outcome=pending,
            join_group_id_by_token={t.token_id: None for t in tokens_to_write},
            effect_mode="write",
        )
        print(diversion_counts.total)
    """

    def __init__(
        self,
        execution: ExecutionRepository,
        data_flow: DataFlowRepository,
        span_factory: SpanFactory,
        run_id: str,
        *,
        factory: RecorderFactory | None = None,
        worker_id: str | None = None,
        coordination_token: CoordinationToken | None = None,
        clock: Clock = DEFAULT_CLOCK,
        sink_effect_fault_hook: Callable[[SinkEffectExecutionSeam], None] | None = None,
        shutdown_event: threading.Event | None = None,
        check_coordination_latch: Callable[[], None] | None = None,
        make_shutdown_error: Callable[[], BaseException] | None = None,
        sink_effect_bindings: Mapping[str, SinkEffectRuntimeBinding] | None = None,
        declared_input_proof: Mapping[NodeID, frozenset[str]] = MappingProxyType({}),
        blocked_outputs: Set[str] = frozenset(),
    ) -> None:
        """Initialize executor.

        Args:
            execution: Execution repository for node states, routing, artifacts
            data_flow: Data flow repository for token outcomes
            span_factory: Retained for callers. SinkFlushCoordinator owns the sink span.
            run_id: Run identifier for artifact registration
            coordination_token: The run's current leader token (ADR-048).
                Every durable sink effect requires this token and its owning factory.
            declared_input_proof: The build's declared-input proof
                (``ExecutionGraph.get_declared_input_proof``): node_id -> the
                required fields that every row on a live edge provably carries.
                A sink that requires a field must have an entry.
        """
        self._execution = execution
        self._data_flow = data_flow
        self._run_id = run_id
        self._factory = factory
        self._coordination_token = coordination_token
        # A deterministic per-run owner lets separate processes look like the
        # same live lease holder and dispatch the same external effect. Normal
        # orchestration threads its registered coordination worker id; direct
        # executor callers still receive a process-unique owner.
        self._worker_id = worker_id or f"sink-effects:{run_id}:{uuid.uuid4().hex}"
        # Sink-effect lease waits measure and sleep on this clock (the
        # orchestrator's), so a controlled clock never blocks a real thread.
        self._clock = clock
        self._sink_effect_fault_hook = sink_effect_fault_hook
        self._shutdown_event = shutdown_event
        self._check_coordination_latch = check_coordination_latch
        self._make_shutdown_error = make_shutdown_error
        self._sink_effect_bindings = MappingProxyType(dict(sink_effect_bindings or {}))
        self._declared_input_proof = declared_input_proof
        self._blocked_outputs = blocked_outputs

    def _http_factory_for_sink(self, sink_name: str, sink: SinkProtocol, ctx: PluginContext) -> SinkEffectHTTPPostFactory | None:
        binding = self._sink_effect_bindings.get(sink_name)
        if binding is not None and (binding.sink is not sink or binding.sink_name != sink_name):
            raise OrchestrationInvariantError("sink HTTP binding does not match the current sink")
        factory = None if binding is None else binding.http_post_factory
        if ctx.run_mode is not RunMode.LIVE:
            if factory is not None:
                raise OrchestrationInvariantError("nonlive sink cannot carry HTTP authority")
            return None
        if isinstance(sink, HTTPSinkEffectCapability):
            if not isinstance(factory, SinkEffectHTTPPostFactory):
                raise OrchestrationInvariantError("HTTP sink requires its admitted nominal HTTP factory")
            if factory.safe_config_fingerprint != stable_hash(sink.config):
                raise OrchestrationInvariantError("sink HTTP factory safe configuration changed")
        elif factory is not None:
            raise OrchestrationInvariantError("non-HTTP sink cannot carry HTTP authority")
        return factory

    def _require_coordination_token(self) -> CoordinationToken:
        """The leader token every fenced sink-effect verb requires (ADR-048)."""
        if not isinstance(self._coordination_token, CoordinationToken):
            raise OrchestrationInvariantError(
                "effect-capable sink execution requires the run's coordination token: durable sink effects are "
                "leader-fenced Landscape writes with no unfenced arm (ADR-048). Construct SinkExecutor with "
                "coordination_token — the orchestrator threads the processor's leader token through the sink flush."
            )
        return self._coordination_token

    def _complete_states_failed(
        self,
        *,
        states: list[tuple[TokenInfo, NodeStateOpen]],
        duration_ms: float,
        error: ExecutionError,
    ) -> None:
        """Complete all opened sink states as FAILED."""
        if not states:
            return
        per_token_ms = duration_ms / len(states)
        for _, state in states:
            self._execution.complete_node_state(
                member_token=self._require_coordination_token().membership,
                state_id=state.state_id,
                status=NodeStateStatus.FAILED,
                duration_ms=per_token_ms,
                error=error,
            )

    def _best_effort_cleanup(
        self,
        states: list[tuple[TokenInfo, NodeStateOpen]],
        original_error: Exception,
        phase: str,
    ) -> None:
        """Best-effort cleanup of OPEN states before re-raising a system error.

        On FrameworkBugError/AuditIntegrityError, the system is crashing. But
        leaving node_states permanently OPEN is itself a Tier 1 violation —
        they falsely claim "in progress" when no processing is happening.
        Attempt to close them as FAILED; if that also fails, log and let the
        original error propagate.
        """
        cleanup_error = ExecutionError(
            exception=str(original_error),
            exception_type=type(original_error).__name__,
            phase=phase,
        )
        try:
            self._complete_states_failed(
                states=states,
                duration_ms=0.0,
                error=cleanup_error,
            )
        except (RunLeadershipLostError, RunMembershipLostError):
            raise
        except contract_errors.TIER_1_ERRORS:
            raise  # Audit corruption during cleanup is higher priority than original error
        except Exception as cleanup_exc:
            logger.warning(
                "Best-effort cleanup of %d OPEN states failed during %s crash — "
                "states may remain OPEN. Original error: %s. Cleanup error: %s: %s",
                len(states),
                type(original_error).__name__,
                original_error,
                type(cleanup_exc).__name__,
                cleanup_exc,
            )

    @staticmethod
    def _require_fields_at_commit(
        sink: SinkProtocol,
        rows: list[dict[str, object]],
        *,
        contracts: list[SchemaContract] | None = None,
    ) -> None:
        """Refuse the run when a required field that the check saw is gone at the write.

        Args:
            sink: Sink the rows are about to be written to.
            rows: The rows that ``_check_rows`` found to fit.
            contracts: Optional per-row SchemaContracts for context-aware error
                messages. When provided, a missing-field error annotates any
                field that is optional in the row's contract, pointing at
                coalesce merge as the likely root cause.
        """
        if sink.declared_required_fields:
            # TWO-LAYER SINK INVARIANT ARCHITECTURE (ADR-010 §H2 landing scope F3).
            #
            # This inline check is the TRANSACTIONAL BACKSTOP (Layer 2).
            # It runs INSIDE the sink's commit boundary where the dispatcher-
            # owned pre-write contract (Layer 1 — SinkRequiredFieldsContract)
            # cannot see partial state. The two layers serve different audit
            # purposes:
            #
            #   * Layer 1 (pre-write declaration contract): intent validation.
            #     Triage SQL: WHERE exception_type = 'SinkRequiredFieldsViolation'
            #     (the concrete 2C contract class).
            #   * Layer 2 (THIS check): transactional backstop.
            #     Triage SQL: WHERE exception_type = 'SinkTransactionalInvariantError'.
            #
            # Before F3 both layers raised PluginContractViolation and the
            # audit trail conflated pre-write contract failures with
            # commit-boundary state-divergence failures. The reclassification
            # to SinkTransactionalInvariantError separates the triage surfaces
            # so auditors can distinguish "intent validation failed" from
            # "state diverged mid-transaction".
            #
            # Both classes are in TIER_1_ERRORS (neither can be absorbed by
            # on_error routing).
            #
            # Caller invariant: when contracts is provided, len(contracts) == len(rows).
            # Both call sites build them from the same tokens iterable, so a desync
            # would be a refactor bug — assert it loudly rather than silently masking.
            if contracts is not None and len(contracts) != len(rows):
                raise OrchestrationInvariantError(
                    f"Sink '{sink.name}' _require_fields_at_commit received {len(rows)} rows "
                    f"but {len(contracts)} contracts. These must be paired 1:1."
                )
            for row_index, row in enumerate(rows):
                missing = sorted(f for f in sink.declared_required_fields if f not in row)
                if not missing:
                    continue
                row_contract = None if contracts is None else contracts[row_index]
                contract_context = _format_optional_missing_fields_context(missing=missing, row_contract=row_contract)
                raise SinkTransactionalInvariantError(
                    f"Sink '{sink.name}' row {row_index} is missing required fields "
                    f"{missing} at the transactional commit boundary. This is "
                    f"the Layer 2 transactional backstop (ADR-010 F3); "
                    f"if a Layer 1 pre-write SinkRequiredFieldsContract is "
                    f"registered it should have fired first. If Layer 1 "
                    f"passed and Layer 2 fired, row state diverged between "
                    f"contract evaluation and commit — investigate "
                    f"cross-token mutation or mid-batch field "
                    f"removal.{contract_context}"
                )

    @staticmethod
    def _build_boundary_error(
        *,
        exc: DeclarationContractViolation | AggregateDeclarationContractViolation | PluginContractViolation,
        phase: str,
    ) -> ExecutionError:
        return ExecutionError(
            exception=str(exc),
            exception_type=type(exc).__name__,
            phase=phase,
            context=exc.to_audit_dict(),
        )

    def _record_boundary_failure_operation(
        self,
        *,
        sink_node_id: str,
        sink_name: str,
        violation: BaseException,
    ) -> None:
        """Record the failed ``sink_write`` operation for a pre-reservation boundary failure.

        A sink write normally gets its operation from the sink-effect
        reservation (``SinkEffectReservation._insert_or_compare_operation``),
        which inserts one ``sink_write`` row keyed on the effect identity and
        flips it to ``completed`` at finalization. A boundary violation raises
        *before* any effect is reserved, so that row is never created and the
        run would otherwise finish carrying no failed operation naming the sink
        that raised (elspeth-207c9fbb0b). Sources do not have this gap: the
        ``source_load`` operation wraps the whole source lifecycle, so a source
        boundary failure fails an operation that already exists.

        Within a single attempt this never duplicates the reservation's row:
        reaching the reservation means that attempt's validation passed.

        It is NOT unique per node across attempts, and callers must not read it
        that way. A redrive whose batch composition changed is a supported
        shape (``test_retry_with_mixed_interrupted_and_fresh_members_progresses``):
        an earlier attempt can reserve an effect and then be interrupted,
        leaving an ``open`` row, while the redrive's wider batch fails the
        boundary before reservation and writes this ``failed`` row — two
        ``sink_write`` rows at one node for what an operator would call one
        write. ``uq_operations_sink_effect_id`` cannot collapse them because
        this row's effect id is NULL. The stranded ``open`` row is the known
        residual tracked as elspeth-800d00c03e.

        THIS ROW SHAPE IS A STOPGAP, not settled design — read it that way
        before building on it. The three caveats above (not unique per node
        across attempts, a NULL effect id the unique index cannot use, and a
        stranded ``open`` sibling) are not independent: they share one root.
        ``sink_write`` operations are owned by the effect RESERVATION, so their
        identity is the EFFECT, and nothing covers the ATTEMPT. This method
        inserts an effect-less row into an effect-keyed table and then explains
        why that is tolerable. The shape that dissolves all three is to open the
        ``sink_write`` operation at the START of the write attempt, before
        boundary validation, and let the reservation ATTACH the effect id to the
        row that already exists: one operation per attempt, uniqueness intact,
        no NULL-effect special case, and elspeth-800d00c03e's stranded ``open``
        row becomes the same row rather than a second one. That is the right fix
        and it is deliberately not attempted here — it reshapes an audit record
        the reservation and finalization paths both depend on.

        A run can also legitimately carry several sink_write rows at *different*
        nodes: a batch whose primary effect finalized and whose failsink then
        failed its boundary has a completed primary row alongside this failed
        failsink row, because they record two writes to two nodes.

        The row carries no ``sink_effect_id``: there is no durable effect to
        point at. ``ck_operations_sink_effect_type`` constrains only the
        reverse direction (an effect id implies ``sink_write``), so a
        ``sink_write`` with no effect id is the schema's own encoding of "a
        write attempt that died before acquiring an effect identity".

        Tier-1: this is an audit record. A failure to write it propagates and
        fails the run rather than being swallowed alongside the violation —
        audit corruption is categorically worse than the boundary error.

        What that costs, stated precisely because it is easy to over-promise:
        at THIS level the boundary error survives as the raised error's
        ``__context__``. It does not survive the run. ``Orchestrator.run``
        re-raises ``from None``, so on this path no ``PluginContractViolation``
        appears anywhere in the final chain, the persisted run error is empty,
        and the exception *type* a caller sees changes — anything catching
        ``PluginContractViolation`` around the sink write behaves differently
        when the audit write is the thing that failed. This exposure is not
        introduced here: ``_complete_states_failed`` and
        ``_record_boundary_failure_outcomes`` already write to the audit DB in
        this same ``except`` branch. This call is a third such write.
        """
        operation = self._execution.begin_operation(
            coordination_token=self._require_coordination_token(),
            node_id=sink_node_id,
            operation_type="sink_write",
            input_data=scrub_payload_for_audit({"sink_plugin": sink_name}),
        )
        # track_operation's canonical renderer: the violation text can
        # interpolate row values, so it is scrubbed before it reaches the audit
        # trail, and an unrenderable message degrades to the (secret-free) type.
        self._execution.complete_operation(
            coordination_token=self._require_coordination_token(),
            operation_id=operation.operation_id,
            status="failed",
            error=_render_exception(violation),
            duration_ms=0.0,
        )

    def _record_boundary_failure_outcomes(
        self,
        *,
        tokens: Sequence[TokenInfo],
        sink_name: str,
        phase: str,
        violation: (DeclarationContractViolation | AggregateDeclarationContractViolation | PluginContractViolation),
    ) -> None:
        """Record FAILED token_outcomes for a finding before the write that ends the run.

        Such a finding is no fault of a row (``_check_rows``), so it holds for
        every row of the write. Callers pass only the fresh open members this
        attempt terminalizes.
        """
        base_context = dict(violation.to_audit_dict())
        failing_token_id = base_context["token_id"] if "token_id" in base_context else None
        failing_row_id = base_context["row_id"] if "row_id" in base_context else None
        error_hash = compute_error_hash(f"{type(violation).__name__}:{sink_name}:{phase}")

        for token in tokens:
            context = dict(base_context)
            context["token_id"] = token.token_id
            context["row_id"] = token.row_id
            if failing_token_id is not None:
                context["failing_token_id"] = failing_token_id
            if failing_row_id is not None:
                context["failing_row_id"] = failing_row_id
            try:
                self._data_flow.record_token_outcome_leader(
                    coordination_token=self._require_coordination_token(),
                    ref=TokenRef(token_id=token.token_id, run_id=self._run_id),
                    outcome=TerminalOutcome.FAILURE,
                    path=TerminalPath.UNROUTED,
                    error_hash=error_hash,
                    context=context,
                )
            except LandscapeRecordError as record_failure:
                raise AuditIntegrityError(
                    f"Failed to record {type(violation).__name__} FAILED outcome for token "
                    f"{token.token_id!r} during {phase} at sink {sink_name!r}. "
                    f"Node states are already FAILED but terminal token_outcomes are incomplete. "
                    f"Recorder failure: {type(record_failure).__name__}: {record_failure}. "
                    f"Original violation: {violation!s}"
                ) from record_failure

    def _proven_fields(self, sink: SinkProtocol, *, sink_node_id: str) -> frozenset[str]:
        """The required fields that the build proved present on every row that reaches this output on a live edge."""
        if not sink.declared_required_fields:
            return frozenset()
        return declared_input_proof_entry(
            self._declared_input_proof,
            node_id=NodeID(sink_node_id),
            declared=sink.declared_required_fields,
            component=f"Sink '{sink.name}'",
        )

    def _check_rows(
        self,
        sink: SinkProtocol,
        *,
        sink_name: str,
        sink_node_id: str,
        rows: Sequence[_OutputRow],
        promised: frozenset[str] | None,
        check_schema: bool = True,
    ) -> _RowCheck:
        """Check each row once against what the output declares: required fields (ADR-017), then the input schema.

        A row that does not fit is refused alone and goes the output's
        ``on_write_failure`` way. A value of a wrong type is a data error and
        costs its row, whoever promised the type.

        Three findings are no fault of a row and end the run:

        - a required field that the build proved present is missing: a source or
          a transform promised it, so our code lost it. This is the rule of the
          transform and batch seams (``classify_declared_input_miss``);
        - a name this sink declares (schema field, required field, or a column
          option such as a custom ``headers`` key) is the header spelling of a
          field the row carries (operator ruling 2026-09-25). It would never
          meet that field, and refusing every row would hide a wrong setting.
          The build refused every case a participating, closed upstream proves;
        - any other boundary contract is violated.

        The check depends on the row and the settings only and records nothing,
        so a resume repeats it with the same result.

        Args:
            sink_name: The output's name in the settings. A reason names it, since
                two outputs can use one plugin.
            promised: The fields the build proved present. None for rows that
                come without a promise: their source, a step or another output
                refused them.
            check_schema: False for a failure output, which exists to take rows
                that did not fit and gets fields its schema does not name.
        """
        refused: dict[str, _MemberDiversion] = {}
        # Resolved through each token's own contract — the one a lookup of the
        # row would use — on the failsink path too, whose enriched rows carry
        # no contract of their own but keep every field of the token's.
        declared = DeclaredSpellings.of(reads=sink.declared_read_fields, creates=())
        has_contracts = any(contract.applies_to(sink) for contract in registered_declaration_contracts_for_site(DispatchSite.BOUNDARY))
        outputs = BoundaryOutputs()
        for token, row in rows:
            contract = token.row_data.contract
            if not declared.is_empty:
                spellings = declared.in_row(row_keys=frozenset(row), forwarded_keys=(), contract=contract)
                if spellings:
                    return _RowCheck({}, HeaderSpelledDeclarationViolation(component=f"Sink '{sink.name}'", spellings=spellings))
            if has_contracts:
                try:
                    run_boundary_checks(
                        inputs=BoundaryInputs(
                            plugin=sink,
                            node_id=sink_node_id,
                            run_id=self._run_id,
                            row_id=token.row_id,
                            token_id=token.token_id,
                            static_contract=sink.declared_required_fields,
                            row_data=row,
                            row_contract=None if promised is None else contract,
                        ),
                        outputs=outputs,
                    )
                except SinkRequiredFieldsViolation as violation:
                    missing = sink.declared_required_fields - row.keys()
                    if (
                        classify_declared_input_miss(missing=missing, proven=promised or frozenset(), payload_keys=frozenset(row))
                        != "absent"
                    ):
                        return _RowCheck({}, violation)
                    refused[token.token_id] = _MemberDiversion.before_the_sink(
                        f"Output '{sink_name}' does not take this row: it lacks the required field(s) {', '.join(sorted(missing))}",
                        kind=OutputRefusalKind.MISSING_FIELD,
                        missing_fields=violation,
                    )
                    continue
                except (DeclarationContractViolation, AggregateDeclarationContractViolation) as violation:
                    return _RowCheck({}, violation)
            if check_schema:
                try:
                    sink.input_schema.model_validate(row)
                except ValidationError as exc:
                    kind, type_fields = schema_refusal(exc, sink.input_schema)
                    refused[token.token_id] = _MemberDiversion.before_the_sink(
                        f"Output '{sink_name}' does not take this row: {safe_validation_error_text(exc, sink.input_schema)}",
                        kind=kind,
                        type_fields=type_fields,
                    )
        return _RowCheck(refused)

    def _bind_original_headers(
        self,
        *,
        sink: SinkProtocol,
        rows: list[dict[str, object]],
        tokens: list[TokenInfo],
        node_id: str,
        run_mode: RunMode,
        generated_by_row: Sequence[tuple[str, ...]] | None = None,
    ) -> None:
        """Give a sink that writes original headers the names of the fields in these rows."""
        # Batch joins can normalize disagreeing spellings. Bind each member's
        # own contract, including only the diverted members for a failsink.
        if run_mode is RunMode.LIVE and sink.needs_resume_field_resolution:
            try:
                if generated_by_row is None:
                    descriptions = (with_rendered_headers(token.row_data.contract, row) for token, row in zip(tokens, rows, strict=True))
                    generated_keys: frozenset[str] = frozenset()
                else:
                    descriptions = (
                        with_rendered_headers(token.row_data.contract, (name for name in row if name not in added))
                        for token, row, added in zip(tokens, rows, generated_by_row, strict=True)
                    )
                    generated_keys = frozenset(key for added in generated_by_row for key in added)
                candidate = reduce(merge_original_header_contracts, descriptions)
            except ValueError as conflict:
                raise PluginContractViolation(str(conflict)) from conflict
            durable = self._data_flow.update_node_output_contract(
                node_id,
                candidate,
                member_token=self._require_coordination_token().membership,
                rendered_headers=sink.declared_display_headers(),
                generated_keys=generated_keys,
            )
            sink.bind_original_header_contract(durable)

    def _merge_batch_contract(self, tokens: list[TokenInfo]) -> SchemaContract:
        """Describe the sink-bound tokens' row contracts with one batch contract.

        The tokens of one batch can come from several producers — two observed
        sources feeding one sink, two fork branches, a transform's rows beside
        rows that bypassed it — and each producer's contract is a truthful
        description of its own rows. ``SchemaContract.merge_for_batch`` is the
        J1 description join (ADR-050): a field the producers type differently
        is described as ``object``, nullable is OR, required is AND. It never
        raises on a type difference, so a heterogeneous batch is written, not
        aborted (before ADR-050 two observed sources disagreeing on ``id``
        ended the run here with exit 4).

        What can still fail is a contract that is not a contract at all — a
        duplicate normalized name, a ``python_type`` outside the allowed set —
        and that is a framework bug; TIER_1/audit-integrity errors propagate
        untouched.
        """
        contract_merge_start = time.perf_counter()
        try:
            batch_contract = tokens[0].row_data.contract
            if len(tokens) > 2 and all(token.row_data.contract is batch_contract for token in tokens):
                # A multi-row join normalizes field order even when every row
                # shares one contract. One self-join preserves that result.
                return batch_contract.merge_for_batch(batch_contract)
            for token in tokens[1:]:
                batch_contract = batch_contract.merge_for_batch(token.row_data.contract)
        except contract_errors.TIER_1_ERRORS:
            raise
        except Exception as e:
            merge_duration_ms = (time.perf_counter() - contract_merge_start) * 1000
            raise FrameworkBugError(f"Contract merge failed after {merge_duration_ms:.1f}ms: {e}") from e
        return batch_contract

    def _open_primary_states(
        self,
        *,
        tokens: list[TokenInfo],
        rows: list[dict[str, object]],
        sink_node_id: str,
        step_in_pipeline: int,
    ) -> list[tuple[TokenInfo, NodeStateOpen]]:
        """Open node_states for ALL tokens at the primary sink (PRE-PHASE).

        Opened BEFORE I/O so that Phase 1 failures can record FAILED states,
        preserving the invariant that every token reaches a terminal state. We
        don't yet know which tokens will be diverted — that's discovered by
        effect preparation or commit — so we open states for ALL tokens and partition later. On a
        begin failure, best-effort close any partially-opened states before
        re-raising (TIER_1 and generic paths both clean up then propagate).
        """
        all_states: list[tuple[TokenInfo, NodeStateOpen]] = []
        try:
            # ExecutionRepository declares begin_node_states_many directly, so the
            # bulk path needs no capability probe (ADR-032: never dispatch on a
            # structural Protocol). Resumed tokens still take the singular API,
            # which alone carries per-token attempt/checkpoint provenance.
            can_use_bulk_begin = all(token.resume_attempt_offset == 0 and token.resume_checkpoint_id is None for token in tokens)
            if can_use_bulk_begin:
                opened_states = self._execution.begin_node_states_many(
                    tuple(
                        (
                            token.token_id,
                            sink_node_id,
                            step_in_pipeline,
                            row,
                        )
                        for token, row in zip(tokens, rows, strict=True)
                    ),
                    coordination_token=self._require_coordination_token(),
                )
                all_states.extend(zip(tokens, opened_states, strict=True))
            else:
                for token, input_dict in zip(tokens, rows, strict=True):
                    state = self._execution.begin_node_state(
                        token_id=token.token_id,
                        node_id=sink_node_id,
                        member_token=self._require_coordination_token().membership,
                        step_index=step_in_pipeline,
                        input_data=input_dict,
                        attempt=NodeAttempt.begins_claim(token.resume_attempt_offset),
                        resume_checkpoint_id=token.resume_checkpoint_id,
                    )
                    all_states.append((token, state))
        except (RunLeadershipLostError, RunMembershipLostError):
            raise
        except contract_errors.TIER_1_ERRORS as e:
            if all_states:
                self._best_effort_cleanup(all_states, e, "begin_node_state")
            raise
        except Exception as e:
            if all_states:
                self._best_effort_cleanup(all_states, e, "begin_node_state")
            raise
        return all_states

    def _open_or_reuse_effect_states(
        self,
        *,
        tokens: list[TokenInfo],
        rows: list[dict[str, object]],
        sink_node_id: str,
        step_in_pipeline: int,
        role: SinkEffectRole = SinkEffectRole.PRIMARY,
    ) -> tuple[list[tuple[TokenInfo, NodeState]], frozenset[str]]:
        """Reuse current states and return their durable sink-effect member IDs."""
        if self._factory is None:
            raise OrchestrationInvariantError("effect state recovery requires the owning RecorderFactory")
        token_ids = tuple(token.token_id for token in tokens)
        open_ids = self._execution.get_open_node_state_ids(
            self._run_id,
            node_ids=(sink_node_id,),
            token_ids=token_ids,
        )
        durable_members = self._execution.sink_effects.get_members_for_tokens(
            run_id=self._run_id,
            sink_node_id=sink_node_id,
            role=role,
            token_ids=token_ids,
        )
        durable_token_ids = frozenset(member.token_id for member in durable_members)
        if not open_ids and not durable_members:
            return [
                (token, state)
                for token, state in self._open_primary_states(
                    tokens=tokens,
                    rows=rows,
                    sink_node_id=sink_node_id,
                    step_in_pipeline=step_in_pipeline,
                )
            ], durable_token_ids
        # A retry batch may mix interrupted members (durable membership or an
        # open state) with genuinely fresh members; reservation partitions the
        # union into recovered and new effects, so recovery must not demand
        # full durable coverage of the batch (elspeth-d1a1399381). Fresh
        # members get newly opened states; interrupted members must still
        # produce their exact durable witness or fail closed.
        fresh_tokens: list[TokenInfo] = []
        fresh_rows: list[dict[str, object]] = []
        for token, row in zip(tokens, rows, strict=True):
            if token.token_id not in durable_token_ids and token.token_id not in open_ids:
                fresh_tokens.append(token)
                fresh_rows.append(row)
        fresh_state_by_token: dict[str, NodeState] = {}
        if fresh_tokens:
            for token, opened in self._open_primary_states(
                tokens=fresh_tokens,
                rows=fresh_rows,
                sink_node_id=sink_node_id,
                step_in_pipeline=step_in_pipeline,
            ):
                fresh_state_by_token[token.token_id] = opened
        states: list[tuple[TokenInfo, NodeState]] = []
        for token in tokens:
            if token.token_id in fresh_state_by_token:
                states.append((token, fresh_state_by_token[token.token_id]))
                continue
            if token.token_id in open_ids:
                open_state_id = open_ids[token.token_id]
                state = self._execution.get_node_state(open_state_id)
            else:
                candidates = [
                    item for item in self._factory.query.get_node_states_for_token(token.token_id) if item.node_id == sink_node_id
                ]
                state = max(candidates, key=lambda item: (item.attempt, item.started_at, item.state_id)) if candidates else None
            if state is None or state.token_id != token.token_id or state.node_id != sink_node_id:
                raise AuditIntegrityError("interrupted sink effect current node-state witness is divergent")
            states.append((token, state))
        return states, durable_token_ids

    @staticmethod
    def _member_error_hashes(
        *,
        tokens: list[TokenInfo],
        pending_outcome: PendingOutcome,
        error_hash_by_token: Mapping[str, str | None],
        sink_name: str,
    ) -> dict[str, str | None]:
        """Return each token's own error reference, checked against the batch's outcome and path."""
        token_ids = [token.token_id for token in tokens]
        if len(error_hash_by_token) != len(token_ids) or set(error_hash_by_token) != set(token_ids):
            raise OrchestrationInvariantError(f"Sink '{sink_name}' received error references that do not name exactly the batch's tokens.")
        member_error_hashes: dict[str, str | None] = {}
        checked: set[str | None] = {pending_outcome.error_hash}
        for token_id in token_ids:
            member_error_hash = error_hash_by_token[token_id]
            if member_error_hash not in checked:
                # Same pair/error-reference rules as the queued outcome.
                try:
                    replace(pending_outcome, error_hash=member_error_hash)
                except ValueError as exc:
                    raise OrchestrationInvariantError(
                        f"Sink '{sink_name}' received an error reference that its outcome and path do not allow."
                    ) from exc
                checked.add(member_error_hash)
            member_error_hashes[token_id] = member_error_hash
        return member_error_hashes

    def _write_primary_effect(
        self,
        *,
        sink: SinkProtocol,
        effect_mode: str,
        rows: list[dict[str, object]],
        tokens: list[TokenInfo],
        pending_outcome: PendingOutcome,
        all_states: list[tuple[TokenInfo, NodeState]],
        durable_member_ids: frozenset[str],
        sink_name: str,
        sink_node_id: str,
        join_group_id_by_token: Mapping[str, str | None],
        error_hash_by_token: Mapping[str, str | None],
        refusals: Mapping[str, _MemberDiversion] | None,
        ends_run: _BoundaryViolation | None,
        ctx: PluginContext,
    ) -> _EffectPrimaryWrite:
        """Publish one primary batch through the durable effect coordinator.

        ``refusals`` is set for rows that this output refuses by what it
        declares, one reason per row. They are recorded as diverted and the
        output never sees them. ``ends_run`` is the finding of the same check
        that is no fault of a row: it is recorded for every row and raised.

        ``pending_outcome`` supplies the batch's common outcome and path.
        Each member's error reference comes from ``error_hash_by_token``, so
        rows with different errors share one effect and keep their own
        reference in the member identity, the routing context and the
        finalization record.
        """
        if self._factory is None:
            raise OrchestrationInvariantError("effect-capable sink execution requires the owning RecorderFactory")
        if pending_outcome.outcome is None:
            raise OrchestrationInvariantError("buffered outcomes cannot cross the sink-effect publication boundary")
        member_error_hashes = self._member_error_hashes(
            tokens=tokens,
            pending_outcome=pending_outcome,
            error_hash_by_token=error_hash_by_token,
            sink_name=sink_name,
        )

        row_contracts = [token.row_data.contract for token in tokens]
        try:
            if ends_run is not None:
                raise ends_run
            if refusals is None:
                self._bind_original_headers(sink=sink, rows=rows, tokens=tokens, node_id=sink_node_id, run_mode=ctx.run_mode)
                self._require_fields_at_commit(sink, rows, contracts=row_contracts)
        except (DeclarationContractViolation, AggregateDeclarationContractViolation, PluginContractViolation) as violation:
            failing = [
                (token, state) for token, state in all_states if type(state) is NodeStateOpen and token.token_id not in durable_member_ids
            ]
            self._complete_states_failed(
                states=failing,
                duration_ms=0.0,
                error=self._build_boundary_error(exc=violation, phase="sink_write"),
            )
            self._record_boundary_failure_outcomes(
                tokens=[token for token, _state in failing],
                sink_name=sink_name,
                phase="sink_write",
                violation=violation,
            )
            self._record_boundary_failure_operation(
                sink_node_id=sink_node_id,
                sink_name=sink_name,
                violation=violation,
            )
            raise

        requires_audit_context = isinstance(sink, SinkEffectAuditContextCapability) and sink.requires_audit_context
        canonical_rows: list[dict[str, object]] = []
        for row in rows:
            normalized = canonical_json_loads(pipeline_canonical_json(row))
            if type(normalized) is not dict:  # pragma: no cover - rows are dictionaries by construction
                raise OrchestrationInvariantError("sink-effect row canonicalization did not produce a mapping")
            canonical_rows.append(normalized)
        candidates_list = []
        for token, row in zip(tokens, canonical_rows, strict=True):
            member_error_hash = member_error_hashes[token.token_id]
            member_context = (
                SinkEffectRoutingContext(outcome=pending_outcome.outcome, path=pending_outcome.path, error_hash=member_error_hash)
                if requires_audit_context
                else None
            )
            if isinstance(sink, SinkEffectAuditContextCapability) and sink.requires_error_reason:
                from elspeth.engine.executors.sink_error_reason import resolve_sink_error_reason

                if member_context is None:
                    raise OrchestrationInvariantError("readable sink error reasons require audit routing context")
                member_context = replace(
                    member_context,
                    error_reason=resolve_sink_error_reason(
                        self._factory,
                        run_id=self._run_id,
                        token_id=token.token_id,
                        row_id=token.row_id,
                        sink_node_id=sink_node_id,
                        sink_name=sink_name,
                        outcome=pending_outcome.outcome,
                        path=pending_outcome.path,
                        error_hash=member_error_hash,
                    ),
                )
            if isinstance(sink, SinkEffectAuditContextCapability) and sink.requires_disposition_reason:
                from elspeth.engine.executors.sink_disposition_reason import resolve_sink_disposition_reason

                if member_context is None:
                    raise OrchestrationInvariantError("readable sink disposition reasons require audit routing context")
                member_context = replace(
                    member_context,
                    disposition_reason=resolve_sink_disposition_reason(
                        self._factory,
                        run_id=self._run_id,
                        token_id=token.token_id,
                        row_id=token.row_id,
                        sink_node_id=sink_node_id,
                        sink_name=sink_name,
                        outcome=pending_outcome.outcome,
                        path=pending_outcome.path,
                        error_hash=member_error_hash,
                        row=row,
                    ),
                )
            candidates_list.append(
                SinkEffectMemberCandidate(
                    token_id=token.token_id,
                    row=row,
                    pending_identity=(
                        member_context.pending_identity()
                        if member_context is not None
                        else {
                            "error_hash": member_error_hash,
                            "outcome": pending_outcome.outcome.value,
                            "path": pending_outcome.path.value,
                        }
                    ),
                    routing_context=member_context,
                )
            )
        candidates = tuple(candidates_list)
        members = resolve_sink_effect_members(self._factory, candidates)
        config_hash, requested_target_hash = compute_pipeline_effect_request_hashes(
            run_id=self._run_id,
            sink_node_id=sink_node_id,
            role=SinkEffectRole.PRIMARY,
            sink_config={
                "effect_mode": effect_mode,
                "sink_name": sink_name,
                "sink_type": f"{type(sink).__module__}.{type(sink).__qualname__}",
            },
            target_config=sink_effect_target_config(sink.config, plugin_name=sink.name),
            members=members,
        )
        reservation = SinkEffectReservationRequest(
            run_id=self._run_id,
            sink_node_id=sink_node_id,
            role=SinkEffectRole.PRIMARY,
            input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            requested_target_hash=requested_target_hash,
            members=members,
            audit_export_snapshot_id=None,
            config_hash=config_hash,
            replacing_target=True,
            primary_effect_id=None,
        )
        finalization_members = tuple(
            SinkEffectFinalizationMember(
                ordinal=member.ordinal,
                output_data={"row": dict(member.row)},
                duration_ms=0.0,
                outcome=pending_outcome.outcome,
                path=pending_outcome.path,
                sink_name=sink_name,
                join_group_id=(join_group_id_by_token[member.token_id] if pending_outcome.path is TerminalPath.COALESCED else None),
                error_hash=member_error_hashes[member.token_id],
            )
            for member in members
        )
        sink._reset_diversion_log()
        effect_adapter: SinkProtocol | VirtualReplaySinkEffect | RefusedRowsEffect
        if refusals is not None:
            effect_adapter = RefusedRowsEffect(
                sink_node_id=sink_node_id,
                hashes_by_token={token_id: (refusal.reason_hash, refusal.error_hash) for token_id, refusal in refusals.items()},
            )
        elif ctx.run_mode is RunMode.LIVE:
            effect_adapter = sink
        else:
            if ctx.replay_from is None:
                raise OrchestrationInvariantError("replay sink execution requires a source run")
            effect_adapter = VirtualReplaySinkEffect(factory=self._factory, source_run_id=ctx.replay_from, sink_node_id=sink_node_id)
        http_factory = None if refusals is not None else self._http_factory_for_sink(sink_name, sink, ctx)
        result = SinkEffectCoordinator(
            bind_original_headers=sink.bind_original_header_contract
            if refusals is None and ctx.run_mode is RunMode.LIVE and sink.needs_resume_field_resolution
            else None,
            factory=self._factory,
            worker_id=self._worker_id,
            coordination_token=self._require_coordination_token(),
            clock=self._clock,
            fault_hook=self._sink_effect_fault_hook,
            shutdown_event=self._shutdown_event,
            check_coordination_latch=self._check_coordination_latch,
            make_shutdown_error=self._make_shutdown_error,
            http_post_factory=http_factory,
            http_environment=(
                SinkEffectHTTPEnvironment(telemetry_emit=ctx.telemetry_emit, rate_limit_registry=ctx.rate_limit_registry)
                if http_factory is not None
                else None
            ),
        ).execute_with_lease_wait(
            SinkEffectExecutionRequest(
                reservation=reservation,
                effect_input=SinkEffectPipelineMembersInput(
                    members=members,
                    target_snapshot_members=members,
                    # Placeholder like the snapshot beside it: the coordinator
                    # re-derives both from durable records per effect
                    # (_request_for_effect) before any sink sees them.
                    target_delivered_member_count=len(members),
                ),
                finalization_members=finalization_members,
            ),
            cast(_SinkEffectAdapter, effect_adapter),  # live capability was admitted; replay adapter is owned
        )
        partition = self._durable_partition(
            sink=sink,
            sink_node_id=sink_node_id,
            role=SinkEffectRole.PRIMARY,
            token_ids=tuple(member.token_id for member in members),
        )
        diversions: list[RowDiversion] = []
        diversion_error_hashes: dict[int, str] = {}
        diversion_reason_hashes: dict[int, str] = {}
        for index, token in enumerate(tokens):
            if token.token_id not in partition.diversion_by_token:
                continue
            diversion = partition.diversion_by_token[token.token_id]
            if refusals is not None and refusals[token.token_id].reason_hash == diversion.reason_hash:
                # The same check gives the same words again after a cut.
                diversion = refusals[token.token_id]
            diversions.append(
                RowDiversion(
                    row_index=index,
                    reason=diversion.reason,
                    row_data=token.row_data.to_dict(),
                    kind=diversion.kind,
                    type_fields=diversion.type_fields,
                )
            )
            diversion_error_hashes[index] = diversion.error_hash
            diversion_reason_hashes[index] = diversion.reason_hash
        return _EffectPrimaryWrite(
            artifact=result.artifact,
            diversions=tuple(diversions),
            diversion_error_hashes=diversion_error_hashes,
            diversion_reason_hashes=diversion_reason_hashes,
            accepted_token_ids=partition.accepted_token_ids,
            primary_effect_id_by_token=partition.effect_id_by_token,
        )

    def _durable_partition(
        self,
        *,
        sink: SinkProtocol,
        sink_node_id: str,
        role: SinkEffectRole,
        token_ids: tuple[str, ...],
    ) -> _DurablePartition:
        """Read which of these rows the output accepted, and why it refused the others."""
        durable_members = self._execution.sink_effects.get_members_for_tokens(
            run_id=self._run_id,
            sink_node_id=sink_node_id,
            role=role,
            token_ids=token_ids,
        )
        requested = frozenset(token_ids)
        if {member.token_id for member in durable_members} != requested:
            raise AuditIntegrityError("durable effect partition does not cover every requested token")
        # A recovered batch may span several effects whose member ordinals each
        # restart at zero, so dispositions and attribution are keyed by
        # (effect_id, ordinal), never by ordinal alone (elspeth-a6eba4b4e2).
        durable_by_key = {(member.effect_id, member.ordinal): member for member in durable_members}
        diverted_keys = {(member.effect_id, member.ordinal) for member in durable_members if member.prepared_disposition == "diverted"}
        effect_ids = tuple(dict.fromkeys(member.effect_id for member in durable_members))
        single_effect = len(effect_ids) == 1
        returned_diversions = sink._get_diversions()
        # The in-memory diversion log indexes rows within one effect's member
        # list; across several effects those indexes are ambiguous, so a
        # spanning batch recovers from each effect's durable attribution only.
        returned_by_ordinal = {item.row_index: item for item in returned_diversions} if single_effect else {}
        attribution_by_key: dict[tuple[str, int], tuple[str, str]] = {}

        def merge_attribution(effect_id: str, raw_attribution: object) -> None:
            for ordinal, reason_hash, error_hash in durable_diversion_attributions(raw_attribution):
                key = (effect_id, ordinal)
                value = (reason_hash, error_hash)
                if key in attribution_by_key:
                    if attribution_by_key[key] == value:
                        continue
                    raise AuditIntegrityError("effect diversion attribution sources diverge for one durable member")
                attribution_by_key[key] = value

        for effect_id in effect_ids:
            effect = self._execution.sink_effects.get_effect(effect_id)
            if effect is None:
                raise AuditIntegrityError("durable effect partition references a missing effect")
            plan = SinkEffectCoordinator._load_plan(effect)
            # The caller may hold only some rows of a finished effect, so the plan
            # is held to the effect's own members and not to this batch.
            SinkEffectCoordinator._require_plan_members(plan, len(self._execution.sink_effects.get_members(effect_id)))
            plan_evidence = deep_thaw(plan.safe_evidence)
            if type(plan_evidence) is not dict:
                raise AuditIntegrityError("durable effect plan evidence must be an object")
            if "diversion_attribution" in plan_evidence:
                plan_attribution = plan_evidence["diversion_attribution"]
            else:
                plan_attribution = []
            merge_attribution(effect_id, plan_attribution)
            if not diverted_keys:
                continue
            # Commit-time diversions (e.g. database constraints) cannot exist in
            # the plan, which is durably bound before commit. Their attribution
            # lives in the durable returned commit/reconcile attempt evidence,
            # recorded before finalization — recover it from there.
            for attempt in self._execution.sink_effects.get_attempts(effect_id):
                if (
                    attempt.state is not SinkEffectAttemptState.RETURNED
                    or attempt.action not in (SinkEffectAttemptAction.COMMIT, SinkEffectAttemptAction.RECONCILE)
                    or attempt.evidence_json is None
                ):
                    continue
                decoded = decode_sink_effect_returned_result(attempt.action, attempt.evidence_json)
                attempt_evidence = deep_thaw(decoded.evidence)
                if type(attempt_evidence) is not dict:
                    raise AuditIntegrityError("durable effect attempt evidence must be an object")
                if "diversion_attribution" in attempt_evidence:
                    attempt_attribution = attempt_evidence["diversion_attribution"]
                else:
                    attempt_attribution = []
                merge_attribution(effect_id, attempt_attribution)
        # The live log holds what this process refused. After a cut, rows that an
        # earlier process refused are known from durable attribution alone; the
        # next check requires that attribution for every one of them.
        if not {(effect_ids[0], ordinal) for ordinal in returned_by_ordinal} <= diverted_keys:
            raise AuditIntegrityError("effect result diversion evidence does not match the durable member partition")
        # A finished effect can also have refused rows whose end was recorded
        # before a cut; those are not asked for again.
        already_ended = attribution_by_key.keys() - diverted_keys
        if already_ended:
            recorded_as_diverted = {
                (member.effect_id, member.ordinal)
                for effect_id in {effect_id for effect_id, _ordinal in already_ended}
                for member in self._execution.sink_effects.get_members(effect_id)
                if member.prepared_disposition == "diverted" and member.token_id not in requested
            }
            if not already_ended <= recorded_as_diverted:
                raise AuditIntegrityError("effect attributes a diversion to a member it did not divert")
        if not diverted_keys <= attribution_by_key.keys():
            raise AuditIntegrityError("effect is missing durable diversion attribution")
        diversion_by_token: dict[str, _MemberDiversion] = {}
        for diverted_key in diverted_keys:
            _effect_id, ordinal = diverted_key
            reason_hash, error_hash = attribution_by_key[diverted_key]
            if ordinal in returned_by_ordinal:
                returned = returned_by_ordinal[ordinal]
                reason = returned.reason
                kind, type_fields = returned.kind, returned.type_fields
                if stable_hash({"diversion_reason": reason}) != reason_hash or compute_error_hash(reason) != error_hash:
                    raise AuditIntegrityError("live reason disagrees with durable attribution")
            else:
                reason = f"effect-diversion:{reason_hash}"
                kind, type_fields = OutputRefusalKind.REJECTED, ()
            diversion_by_token[durable_by_key[diverted_key].token_id] = _MemberDiversion(
                reason=reason, reason_hash=reason_hash, error_hash=error_hash, kind=kind, type_fields=type_fields
            )
        return _DurablePartition(
            effect_id_by_token={member.token_id: member.effect_id for member in durable_members},
            accepted_token_ids=frozenset(member.token_id for member in durable_members if member.prepared_disposition == "accepted"),
            diversion_by_token=diversion_by_token,
        )

    @staticmethod
    def _disclosable_diversion_reason(*, reason: str, reason_hash: str) -> str:
        """The sink's own reason when it can be disclosed verbatim, else the hash form.

        One rule for both diversion anchors, so exactly one invariant holds on
        every path: what lands in ``ExecutionError.exception`` is EITHER the
        verbatim reason — which ``_write_primary_effect`` proved hashes to
        ``reason_hash`` before building the ``RowDiversion`` — OR the
        ``effect-diversion:<hash>`` form naming that same evidence. Nothing else
        is ever recorded, so the ``diversion_reason_hash`` in ``context`` always
        checks out against the text sitting beside it.

        Two independent conditions force the hash form:

        * A recovered batch has no live diversion log, so ``RowDiversion.reason``
          is already this exact string (``_write_primary_effect``).
        * A reason quoting a driver error can trip the audit scrubber, which
          replaces the WHOLE string rather than the matched span. Falling back
          here rather than letting ``ExecutionError`` scrub in place is the
          difference between "no disclosure, still checkable" and
          "``<redacted-secret>`` whose neighbouring hash it does not match" —
          precisely for the sinks whose reasons are most worth reading
          (``database_sink`` constraint violations, ``dataverse`` HTTP bodies).

        Decided per TOKEN, not per batch. A crash between two
        ``complete_node_state`` calls can split one batch's anchors across a
        live and a recovered attempt (``_open_or_reuse_effect_states``,
        elspeth-d1a1399381), leaving some tokens with prose and some with the
        hash form. That is tolerable because both texts are honest and both are
        checkable — unlike ``output_data``, which feeds ``output_hash`` and is
        therefore held to the hash form on every path so one logical state
        cannot hash differently by recovery provenance.
        """
        hash_form = f"effect-diversion:{reason_hash}"
        if reason == hash_form or scrub_text_for_audit(reason) != reason:
            return hash_form
        return reason

    def _handle_failsink_effect_diversions(
        self,
        *,
        failsink: SinkProtocol,
        failsink_name: str,
        failsink_effect_mode: str,
        failsink_edge_id: str,
        primary_effect_id_by_token: Mapping[str, str],
        primary_divert_states: list[tuple[TokenInfo, int, NodeState]],
        diversion_by_index: dict[int, RowDiversion],
        diversion_error_hashes: Mapping[int, str],
        diversion_reason_hashes: Mapping[int, str],
        sink_name: str,
        step_in_pipeline: int,
        ctx: PluginContext,
        on_token_written: Callable[[TokenInfo], None] | None,
    ) -> DiversionCounts:
        """Close the state of each row at the output that refused it, then publish one linked failsink effect.

        A row the failsink refuses as well is discarded there: a failsink's own
        ``on_write_failure`` is always ``discard``. So is a row without a field
        the failsink requires; it does not reach the effect.
        """
        if self._factory is None or failsink.node_id is None:
            raise OrchestrationInvariantError("linked failsink effects require an owning factory and sink node")
        failsink_node_id = failsink.node_id
        timestamp_run_id = self._run_id
        if ctx.run_mode is not RunMode.LIVE:
            if ctx.replay_from is None:
                raise OrchestrationInvariantError("replay failsink execution requires a source run")
            timestamp_run_id = ctx.replay_from
        run = self._factory.run_lifecycle.get_run(timestamp_run_id)
        if run is None:
            raise OrchestrationInvariantError("linked failsink effect run is missing")
        seen_run_ids = {run.run_id}
        while run.replay_from_run_id is not None:
            if run.replay_from_run_id in seen_run_ids:
                raise AuditIntegrityError("linked failsink source run ancestry contains a cycle")
            seen_run_ids.add(run.replay_from_run_id)
            source_run = self._factory.run_lifecycle.get_run(run.replay_from_run_id)
            if source_run is None:
                raise AuditIntegrityError("linked failsink source run ancestry is missing")
            run = source_run
        stable_timestamp = SinkEffectCoordinator._utc(run.started_at).isoformat()
        fallback_rows: list[_FallbackRow] = []
        for token, index, primary_state in primary_divert_states:
            diversion = diversion_by_index[index]
            reason_hash = diversion_reason_hashes[index]
            raw_row = dict(diversion.row_data)
            reason_key = first_free_fallback_name(DIVERSION_REASON_FIELD, raw_row)
            raw_row[reason_key] = f"effect-diversion:{reason_hash}"
            source_key = first_free_fallback_name(DIVERTED_FROM_FIELD, raw_row)
            raw_row[source_key] = sink_name
            time_key = first_free_fallback_name(DIVERSION_TIMESTAMP_FIELD, raw_row)
            raw_row[time_key] = stable_timestamp
            try:
                row = normalize_for_canonical(raw_row)
            except (TypeError, ValueError) as exc:
                raise AuditIntegrityError(
                    f"Sink effect lineage audit integrity violation: member {token.token_id!r} has non-canonical sink-boundary input"
                ) from exc
            fallback_rows.append(_FallbackRow(_OutputRow(token, row), index, primary_state, (reason_key, source_key, time_key)))

        enriched = [entry.enriched for entry in fallback_rows]
        check = self._check_rows(
            failsink, sink_name=failsink_name, sink_node_id=failsink_node_id, rows=enriched, promised=None, check_schema=False
        )
        refused = dict(check.refused)
        self._let_refused_rows_go(failsink, rows=enriched, refused=refused)
        self._close_refusing_states(
            failsink_name=failsink_name,
            failsink_edge_id=failsink_edge_id,
            primary_divert_states=primary_divert_states,
            diversion_by_index=diversion_by_index,
            diversion_reason_hashes=diversion_reason_hashes,
        )
        failsink_states = self._reuse_or_open_states(
            rows=[row for row in enriched if row.token.token_id in refused],
            sink_node_id=failsink_node_id,
            step_in_pipeline=step_in_pipeline + 1,
        )
        writable = [entry for entry in fallback_rows if entry.enriched.token.token_id not in refused]
        if writable:
            partition, written_states = self._publish_fallback_effect(
                failsink=failsink,
                failsink_name=failsink_name,
                failsink_node_id=failsink_node_id,
                failsink_effect_mode=failsink_effect_mode,
                primary_effect_id_by_token=primary_effect_id_by_token,
                fallback_rows=writable,
                ends_run=check.ends_run,
                diversion_error_hashes=diversion_error_hashes,
                step_in_pipeline=step_in_pipeline,
                ctx=ctx,
            )
            refused.update(partition.diversion_by_token)
            failsink_states.extend(written_states)

        if on_token_written is not None:
            for token, _index, _primary_state in primary_divert_states:
                if token.token_id not in refused:
                    on_token_written(token)
        discard_count = self._handle_discard_diversions(
            divert_states=[(token, state, refused[token.token_id]) for token, state in failsink_states if token.token_id in refused],
            on_token_written=on_token_written,
        )
        return DiversionCounts(failsink_mode=len(primary_divert_states) - discard_count, discard_mode=discard_count)

    def _close_refusing_states(
        self,
        *,
        failsink_name: str,
        failsink_edge_id: str,
        primary_divert_states: Sequence[tuple[TokenInfo, int, NodeState]],
        diversion_by_index: Mapping[int, RowDiversion],
        diversion_reason_hashes: Mapping[int, str],
    ) -> None:
        """Record at the output that refused each row why it did, and where the row is sent.

        This comes before the fallback writes. The sink's own words exist only
        in this process, and once the fallback's write is final its rows have
        their end and no resume asks for them again. That a row was written is
        told by the fallback's own state and by the row's end, never here.
        """
        if self._factory is None:
            raise OrchestrationInvariantError("linked failsink effects require an owning factory")
        for token, index, primary_state in primary_divert_states:
            current = self._execution.get_node_state(primary_state.state_id)
            reason_hash = diversion_reason_hashes[index]
            diversion = diversion_by_index[index]
            reason: SinkDiversionReason = {"diversion_reason": f"effect-diversion:{reason_hash}"}
            if isinstance(current, NodeStateOpen):
                # A cut can fall between the two records. The same route is not recorded twice.
                self._execution.record_routing_event(
                    member_token=self._require_coordination_token().membership,
                    state_id=current.state_id,
                    edge_id=failsink_edge_id,
                    mode=RoutingMode.DIVERT,
                    reason=reason,
                )
                self._execution.complete_node_state(
                    member_token=self._require_coordination_token().membership,
                    state_id=current.state_id,
                    status=NodeStateStatus.FAILED,
                    output_data={"diverted_to": failsink_name, "reason_hash": reason_hash},
                    duration_ms=0.0,
                    # Same audit column and same disclosure contract as the
                    # discard anchor, so it gets the same treatment: a quarantined
                    # row's primary state named only the hash, leaving failsink
                    # mode as undiagnosable as discard mode was
                    # (elspeth-9595abb7b0). The routing event above keeps the hash
                    # form — that is a typed routing payload, not the operator's
                    # reason surface.
                    error=ExecutionError(
                        exception=self._disclosable_diversion_reason(
                            reason=diversion_by_index[index].reason,
                            reason_hash=reason_hash,
                        ),
                        exception_type="SinkDiversion",
                        phase="write",
                        context=refusal_context(token, reason_hash, diversion.kind, diversion.type_fields),
                    ),
                )
            elif isinstance(current, NodeStateFailed):
                events = self._factory.query.get_routing_events(current.state_id)
                if len(events) != 1 or events[0].edge_id != failsink_edge_id or events[0].mode is not RoutingMode.DIVERT:
                    raise AuditIntegrityError("a refused row has divergent primary routing evidence")
                recorded = {} if current.error_json is None else read_node_error(current.error_json)
                verify_recorded_refusal(recorded, reason_hash, diversion.kind)
            else:
                raise AuditIntegrityError("a refused row's primary anchor is not OPEN or FAILED")

    @staticmethod
    def _let_refused_rows_go(sink: SinkProtocol, *, rows: Sequence[_OutputRow], refused: Mapping[str, _MemberDiversion]) -> None:
        """Ask the output to give up rows it never saw; one that must keep every row raises, as for a row it refuses itself."""
        sink._reset_diversion_log()
        sink._log_diversions(
            [
                RowDiversion(
                    row_index=index,
                    reason=refused[token.token_id].reason,
                    row_data=row,
                    kind=refused[token.token_id].kind,
                    type_fields=refused[token.token_id].type_fields,
                )
                for index, (token, row) in enumerate(rows)
                if token.token_id in refused
            ]
        )
        sink._reset_diversion_log()

    def _discard_refused_rows(
        self,
        *,
        refusals: Mapping[str, _MemberDiversion],
        sink_node_id: str,
        step_in_pipeline: int,
        rows: Sequence[_OutputRow],
        on_token_written: Callable[[TokenInfo], None] | None,
    ) -> DiversionCounts:
        """Discard the rows that this output refuses by what it declares.

        What the output needs goes on the row's state here. If the source had
        rejected the row already, its reason stays on the state there.
        """
        states = self._reuse_or_open_states(
            rows=rows,
            sink_node_id=sink_node_id,
            step_in_pipeline=step_in_pipeline,
        )
        return DiversionCounts(
            discard_mode=self._handle_discard_diversions(
                divert_states=[(token, state, refusals[token.token_id]) for token, state in states], on_token_written=on_token_written
            )
        )

    def _reuse_or_open_states(
        self,
        *,
        rows: Sequence[_OutputRow],
        sink_node_id: str,
        step_in_pipeline: int,
    ) -> list[tuple[TokenInfo, NodeState]]:
        """Return each row's state at a sink that writes no effect for it; a state from before a cut is used again."""
        if self._factory is None:
            raise OrchestrationInvariantError("sink state recovery requires the owning RecorderFactory")
        states: list[tuple[TokenInfo, NodeState]] = []
        fresh: list[_OutputRow] = []
        for entry in rows:
            token = entry.token
            earlier = [state for state in self._factory.query.get_node_states_for_token(token.token_id) if state.node_id == sink_node_id]
            if earlier:
                states.append((token, max(earlier, key=lambda state: (state.attempt, state.started_at, state.state_id))))
            else:
                fresh.append(entry)
        if fresh:
            states.extend(
                self._open_primary_states(
                    tokens=[entry.token for entry in fresh],
                    rows=[entry.row for entry in fresh],
                    sink_node_id=sink_node_id,
                    step_in_pipeline=step_in_pipeline,
                )
            )
        return states

    def _publish_fallback_effect(
        self,
        *,
        failsink: SinkProtocol,
        failsink_name: str,
        failsink_node_id: str,
        failsink_effect_mode: str,
        primary_effect_id_by_token: Mapping[str, str],
        fallback_rows: Sequence[_FallbackRow],
        ends_run: _BoundaryViolation | None,
        diversion_error_hashes: Mapping[int, str],
        step_in_pipeline: int,
        ctx: PluginContext,
    ) -> tuple[_DurablePartition, list[tuple[TokenInfo, NodeState]]]:
        """Write the refused rows to the failsink as one effect; return what it accepted and the rows' states there."""
        if failsink_name in self._blocked_outputs:
            raise SinkOutputHeldError(failsink_name, [entry.enriched.token.token_id for entry in fallback_rows])
        if self._factory is None:
            raise OrchestrationInvariantError("linked failsink effects require an owning factory")
        diverted_tokens = [entry.enriched.token for entry in fallback_rows]
        enriched_rows = [entry.enriched.row for entry in fallback_rows]
        failsink_states, failsink_durable_member_ids = self._open_or_reuse_effect_states(
            tokens=diverted_tokens,
            rows=enriched_rows,
            sink_node_id=failsink_node_id,
            step_in_pipeline=step_in_pipeline + 1,
            role=SinkEffectRole.FAILSINK,
        )
        try:
            if ends_run is not None:
                raise ends_run
            self._bind_original_headers(
                sink=failsink,
                rows=enriched_rows,
                tokens=diverted_tokens,
                node_id=failsink_node_id,
                run_mode=ctx.run_mode,
                generated_by_row=[entry.generated_keys for entry in fallback_rows],
            )
            self._require_fields_at_commit(failsink, enriched_rows)
        except (DeclarationContractViolation, AggregateDeclarationContractViolation, PluginContractViolation) as violation:
            # Terminalize fresh open failsink members. Durable members retain
            # their recovery witnesses. The state at the refusing output is
            # closed already and keeps its own reason.
            boundary_error = self._build_boundary_error(exc=violation, phase="failsink_write")
            failing = [
                (token, state)
                for token, state in failsink_states
                if type(state) is NodeStateOpen and token.token_id not in failsink_durable_member_ids
            ]
            self._complete_states_failed(
                states=failing,
                duration_ms=0.0,
                error=boundary_error,
            )
            self._record_boundary_failure_outcomes(
                tokens=[token for token, _state in failing],
                sink_name=failsink_name,
                phase="failsink_write",
                violation=violation,
            )
            # No failsink effect was reserved for this attempt's fresh members.
            # The primary effect already completed its operation, so record
            # the boundary rejection as a failed operation here.
            self._record_boundary_failure_operation(
                sink_node_id=failsink_node_id,
                sink_name=failsink_name,
                violation=violation,
            )
            raise
        if isinstance(failsink, SinkEffectAuditContextCapability) and (
            failsink.requires_error_reason or failsink.requires_disposition_reason
        ):
            from elspeth.contracts.errors import SinkEffectCapabilityError

            raise SinkEffectCapabilityError("Readable CSV error retention lacks a durable linked-diversion cause")
        candidates = tuple(
            SinkEffectMemberCandidate(
                token_id=token.token_id,
                row=row,
                pending_identity={
                    "error_hash": diversion_error_hashes[index],
                    "outcome": TerminalOutcome.TRANSIENT.value,
                    "path": TerminalPath.SINK_FALLBACK_TO_FAILSINK.value,
                    "primary_effect_id": primary_effect_id_by_token[token.token_id],
                },
                primary_effect_id=primary_effect_id_by_token[token.token_id],
                routing_context=(
                    SinkEffectRoutingContext(
                        outcome=TerminalOutcome.TRANSIENT,
                        path=TerminalPath.SINK_FALLBACK_TO_FAILSINK,
                        error_hash=diversion_error_hashes[index],
                        primary_effect_id=primary_effect_id_by_token[token.token_id],
                    )
                    if isinstance(failsink, SinkEffectAuditContextCapability) and failsink.requires_audit_context
                    else None
                ),
            )
            for (token, row), index, _state, _keys in fallback_rows
        )
        members = resolve_sink_effect_members(self._factory, candidates)
        config_hash, requested_target_hash = compute_pipeline_effect_request_hashes(
            run_id=self._run_id,
            sink_node_id=failsink_node_id,
            role=SinkEffectRole.FAILSINK,
            sink_config={
                "effect_mode": failsink_effect_mode,
                "sink_name": failsink_name,
                "sink_type": f"{type(failsink).__module__}.{type(failsink).__qualname__}",
            },
            target_config=sink_effect_target_config(failsink.config, plugin_name=failsink.name),
            members=members,
        )
        reservation = SinkEffectReservationRequest(
            run_id=self._run_id,
            sink_node_id=failsink_node_id,
            role=SinkEffectRole.FAILSINK,
            input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            requested_target_hash=requested_target_hash,
            members=members,
            audit_export_snapshot_id=None,
            config_hash=config_hash,
            replacing_target=True,
            primary_effect_id=None,
        )
        caller_index_by_token = {entry.enriched.token.token_id: entry.caller_index for entry in fallback_rows}
        finalization_members = tuple(
            SinkEffectFinalizationMember(
                ordinal=member.ordinal,
                output_data={"row": dict(member.row)},
                duration_ms=0.0,
                outcome=TerminalOutcome.TRANSIENT,
                path=TerminalPath.SINK_FALLBACK_TO_FAILSINK,
                sink_name=failsink_name,
                error_hash=diversion_error_hashes[caller_index_by_token[member.token_id]],
            )
            for member in members
        )
        failsink._reset_diversion_log()
        effect_adapter: SinkProtocol | VirtualReplaySinkEffect
        if ctx.run_mode is RunMode.LIVE:
            effect_adapter = failsink
        else:
            if ctx.replay_from is None:
                raise OrchestrationInvariantError("replay failsink execution requires a source run")
            effect_adapter = VirtualReplaySinkEffect(
                factory=self._factory, source_run_id=ctx.replay_from, sink_node_id=failsink_node_id, role=SinkEffectRole.FAILSINK
            )
        http_factory = self._http_factory_for_sink(failsink_name, failsink, ctx)
        SinkEffectCoordinator(
            bind_original_headers=failsink.bind_original_header_contract
            if ctx.run_mode is RunMode.LIVE and failsink.needs_resume_field_resolution
            else None,
            factory=self._factory,
            worker_id=self._worker_id,
            coordination_token=self._require_coordination_token(),
            clock=self._clock,
            fault_hook=self._sink_effect_fault_hook,
            shutdown_event=self._shutdown_event,
            check_coordination_latch=self._check_coordination_latch,
            make_shutdown_error=self._make_shutdown_error,
            http_post_factory=http_factory,
            http_environment=(
                SinkEffectHTTPEnvironment(telemetry_emit=ctx.telemetry_emit, rate_limit_registry=ctx.rate_limit_registry)
                if http_factory is not None
                else None
            ),
        ).execute_with_lease_wait(
            SinkEffectExecutionRequest(
                reservation=reservation,
                effect_input=SinkEffectPipelineMembersInput(
                    members=members,
                    target_snapshot_members=members,
                    target_delivered_member_count=len(members),
                ),
                finalization_members=finalization_members,
            ),
            cast(_SinkEffectAdapter, effect_adapter),
        )
        partition = self._durable_partition(
            sink=failsink,
            sink_node_id=failsink_node_id,
            role=SinkEffectRole.FAILSINK,
            token_ids=tuple(token.token_id for token in diverted_tokens),
        )
        return partition, failsink_states

    def _handle_discard_diversions(
        self,
        *,
        divert_states: list[tuple[TokenInfo, NodeState, _MemberDiversion]],
        on_token_written: Callable[[TokenInfo], None] | None,
    ) -> int:
        """PHASE 3 (discard mode): drop diverted tokens with a FAILED state at the output that refused them.

        That output is the primary sink, or the failsink when it refuses a row
        as well. No routing_event (no DAG edge for discard) — the row does not
        reach its destination. Records SINK_DISCARDED outcomes and checkpoints.
        Returns the number of discarded tokens.

        The FAILED state's error is this token's ONLY disclosure of why the sink
        refused the row: discard-mode leaves no operation failed (the batch
        effect really did publish, so ``sink_write`` completes and
        ``failure_detail`` is correctly empty) and no ``validation_errors`` row.
        ``RunDiagnosticDiscard`` states that contract — sink discard "leaves a
        token whose failed node state already discloses the reason" — so a state
        carrying only the durable hash makes a discarded row undiagnosable on
        every surface at once (elspeth-9595abb7b0).

        ``output_data`` deliberately keeps the hash form while ``error`` carries
        the reason: only the former is hashed into ``output_hash``, which must
        not depend on whether the state was recovered. See
        ``_disclosable_diversion_reason`` for what ``error`` may hold and why
        that field can afford to vary where ``output_data`` cannot.
        """
        discard_count = 0
        for token, state, diversion in divert_states:
            recovery_stable_reason = f"effect-diversion:{diversion.reason_hash}"
            # The sink's own words when they can be disclosed verbatim, else the
            # hash form; the reason hash rides along in `context` either way, so
            # the recorded text always checks out against the durable evidence.
            disclosed_reason = self._disclosable_diversion_reason(reason=diversion.reason, reason_hash=diversion.reason_hash)

            # FAILED — the row didn't reach its destination (discarded).
            discard_error = ExecutionError(
                exception=disclosed_reason,
                exception_type="SinkDiscard",
                phase="write",
                context={
                    **({} if diversion.missing_fields is None else diversion.missing_fields.to_audit_dict()),
                    **refusal_context(token, diversion.reason_hash, diversion.kind, diversion.type_fields),
                },
            )
            current = self._execution.get_node_state(state.state_id)
            if isinstance(current, NodeStateOpen):
                self._execution.complete_node_state(
                    member_token=self._require_coordination_token().membership,
                    state_id=current.state_id,
                    status=NodeStateStatus.FAILED,
                    output_data={"discarded": True, "reason": recovery_stable_reason},
                    duration_ms=0.0,
                    error=discard_error,
                )
            elif not isinstance(current, NodeStateFailed):
                raise AuditIntegrityError("recovered sink discard anchor is not OPEN or FAILED")

            error_hash = diversion.error_hash
            # ADR-019: discard-mode diversions are predicate-input
            # failures, not transient failsink bookkeeping.
            existing = self._data_flow.get_token_outcome(token.token_id)
            # A token that a passthrough aggregation held and released still
            # carries that hold's BUFFERED row; only a completed outcome is a
            # recovered discard to compare against.
            if existing is None or not existing.completed:
                self._data_flow.record_token_outcome_leader(
                    coordination_token=self._require_coordination_token(),
                    ref=TokenRef(token_id=token.token_id, run_id=self._run_id),
                    outcome=TerminalOutcome.FAILURE,
                    path=TerminalPath.SINK_DISCARDED,
                    error_hash=error_hash,
                    sink_name="__discard__",
                )
            elif (
                existing.outcome is not TerminalOutcome.FAILURE
                or existing.path is not TerminalPath.SINK_DISCARDED
                or existing.error_hash != error_hash
                or existing.sink_name != "__discard__"
            ):
                raise AuditIntegrityError("recovered sink discard outcome is divergent")
            discard_count += 1

        # Checkpoint diverted tokens — discard recording is now durable.
        # Discard is idempotent, but checkpointing keeps resume state consistent.
        if on_token_written is not None:
            for token, _state, _diversion in divert_states:
                try:
                    on_token_written(token)
                except (RunLeadershipLostError, RunMembershipLostError):
                    raise
                except contract_errors.TIER_1_ERRORS:
                    raise
                except Exception as exc:
                    raise AuditIntegrityError(
                        f"Checkpoint failed after discard recording for diverted token {token.token_id}. "
                        f"Original error: {type(exc).__name__}: {exc}"
                    ) from exc

        return discard_count

    def write(
        self,
        sink: SinkProtocol,
        tokens: list[TokenInfo],
        ctx: PluginContext,
        step_in_pipeline: int,
        *,
        sink_name: str,
        pending_outcome: PendingOutcome | None,
        join_group_id_by_token: Mapping[str, str | None],
        error_hash_by_token: Mapping[str, str | None],
        effect_mode: str | None = None,
        failsink: SinkProtocol | None = None,
        failsink_name: str | None = None,
        failsink_effect_mode: str | None = None,
        failsink_edge_id: str | None = None,
        on_token_written: Callable[[TokenInfo], None] | None = None,
    ) -> tuple[Artifact | None, DiversionCounts]:
        """Write tokens to sink with artifact recording and failsink routing.

        CRITICAL: creates or reuses one node_state per token before effect
        publication, then finalizes states and outcomes from durable effect
        evidence. Direct ``sink.write``/``sink.flush`` publication is forbidden.

        This is the ONLY place terminal outcomes should be recorded for sink-bound
        tokens. Recording here (not in the orchestrator processing loop) ensures the
        token outcome contract is honored:
        - Invariant 3: "COMPLETED/ROUTED implies the token has a completed sink node_state"
        - Invariant 4: "Completed sink node_state implies a terminal token_outcome"

        Flow:
        - Check each row once against what the sink declares. A row that does
          not fit is refused alone; the sink never sees it.
        - Open or recover node states for all primary members.
        - Execute/reconcile the primary effect and persist its partition.
        - Finalize accepted members; route diverted members to a linked effect
          or record discard evidence.

        Args:
            sink: Sink plugin to write to
            tokens: Tokens to write (may be empty)
            ctx: Plugin context
            step_in_pipeline: Current position in DAG (Orchestrator is authority)
            sink_name: Name of the sink (for token_outcome recording)
            pending_outcome: PendingOutcome containing outcome and optional error_hash.
                    Required - all sink-bound tokens must have their outcome recorded.
            join_group_id_by_token: Per-token merge-event identity (ruling 20):
                    a merge is an event carried by PendingOutcome/RowResult, never
                    TokenInfo, so this map is the only source for the COALESCED
                    finalization member's join_group_id. Callers pass an
                    all-None map for non-coalesce lanes.
            error_hash_by_token: Per-token error reference. The rows of one batch
                    share an outcome and path but can have failed for different
                    reasons, so the map names exactly the batch's tokens. A
                    missing or extra token is refused.
            effect_mode: Validated sink-effect mode. Required for non-empty batches.
            failsink: Resolved failsink instance (or None for discard mode)
            failsink_name: Config-level name of the failsink (for outcome recording)
            failsink_effect_mode: Validated publication mode for the linked failsink.
            failsink_edge_id: Edge ID of the __failsink__ DIVERT edge in the DAG
            on_token_written: Optional callback called for each token after its
                             path completes durably. Primary tokens are checkpointed
                             after Phase 2, diverted tokens after Phase 3.

        Returns:
            Tuple of (Artifact if tokens were written else None, diversion counts)

        Raises:
            OrchestrationInvariantError: If a non-empty batch has no validated effect mode.
            Exception: Propagated from effect inspection, preparation, commit, reconciliation, or audit recording.
        """
        if not tokens:
            return None, DiversionCounts()
        # Refuse a replaced caller before opening sink node states or
        # reserving an effect. The adapter-level guard still rechecks before
        # publication, but that later check cannot undo admission audit writes.
        if self._check_coordination_latch is not None:
            self._check_coordination_latch()
        if effect_mode is None:
            raise OrchestrationInvariantError(
                f"Sink '{sink_name}' reached execution without a validated effect mode; legacy publication is forbidden"
            )

        # pending_outcome is required for all sink-bound tokens.
        # PendingTokenMap allows None in its type alias, but _route_to_sink()
        # always wraps in PendingOutcome. None here means a routing bug.
        if pending_outcome is None:
            raise OrchestrationInvariantError(
                f"Sink '{sink_name}' received pending_outcome=None — all sink-bound tokens must have a PendingOutcome."
            )

        # Sink must have node_id assigned by orchestrator before execution
        if sink.node_id is None:
            raise OrchestrationInvariantError(f"Sink '{sink.name}' executed without node_id - orchestrator bug")
        sink_node_id: str = sink.node_id

        rows = [_OutputRow(token, token.row_data.to_dict()) for token in tokens]
        # The build's proof speaks of live edges. A failed row comes over an
        # error edge, as it was before the source or the step refused it.
        arrives_live = pending_outcome.outcome is TerminalOutcome.SUCCESS
        check = self._check_rows(
            sink,
            sink_name=sink_name,
            sink_node_id=sink_node_id,
            rows=rows,
            promised=self._proven_fields(sink, sink_node_id=sink_node_id) if arrives_live else None,
        )
        refusals = check.refused
        if refusals:
            self._let_refused_rows_go(sink, rows=rows, refused=refusals)
        refused_rows = [entry for entry in rows if entry.token.token_id in refusals]
        kept_rows = [entry for entry in rows if entry.token.token_id not in refusals]
        kept_ids = {token.token_id for token, _row in kept_rows}

        def write_group(group: list[_OutputRow], group_refusals: Mapping[str, _MemberDiversion] | None) -> tuple[Artifact, DiversionCounts]:
            other_group = kept_ids if group_refusals is not None else refusals.keys()
            return self._write_group(
                sink=sink,
                entries=group,
                refusals=group_refusals,
                ends_run=check.ends_run,
                ctx=ctx,
                step_in_pipeline=step_in_pipeline,
                sink_name=sink_name,
                sink_node_id=sink_node_id,
                pending_outcome=pending_outcome,
                join_group_id_by_token={key: value for key, value in join_group_id_by_token.items() if key not in other_group},
                error_hash_by_token={key: value for key, value in error_hash_by_token.items() if key not in other_group},
                effect_mode=effect_mode,
                failsink=failsink,
                failsink_name=failsink_name,
                failsink_effect_mode=failsink_effect_mode,
                failsink_edge_id=failsink_edge_id,
                on_token_written=on_token_written,
            )

        artifact: Artifact | None = None
        written = DiversionCounts()
        if kept_rows:
            artifact, written = write_group(kept_rows, None)
        refused = DiversionCounts()
        if refused_rows and failsink is None:
            refused = self._discard_refused_rows(
                refusals=refusals,
                sink_node_id=sink_node_id,
                step_in_pipeline=step_in_pipeline,
                rows=refused_rows,
                on_token_written=on_token_written,
            )
        elif refused_rows:
            _, refused = write_group(refused_rows, refusals)
        return artifact, DiversionCounts(
            failsink_mode=written.failsink_mode + refused.failsink_mode, discard_mode=written.discard_mode + refused.discard_mode
        )

    def _write_group(
        self,
        *,
        sink: SinkProtocol,
        entries: Sequence[_OutputRow],
        refusals: Mapping[str, _MemberDiversion] | None,
        ends_run: _BoundaryViolation | None,
        ctx: PluginContext,
        step_in_pipeline: int,
        sink_name: str,
        sink_node_id: str,
        pending_outcome: PendingOutcome,
        join_group_id_by_token: Mapping[str, str | None],
        error_hash_by_token: Mapping[str, str | None],
        effect_mode: str,
        failsink: SinkProtocol | None,
        failsink_name: str | None,
        failsink_effect_mode: str | None,
        failsink_edge_id: str | None,
        on_token_written: Callable[[TokenInfo], None] | None,
    ) -> tuple[Artifact, DiversionCounts]:
        """Record one effect for these rows, then route each row it diverted.

        ``refusals`` is set when the output refuses every one of these rows by
        what it declares; nothing is published for them.
        """
        tokens = [entry.token for entry in entries]
        # The exact member payloads for effect identity and preparation.
        rows = [entry.row for entry in entries]

        # Scope the sink row contract to the primary operation. The caller's
        # context may be reused by later operations with different row shapes.
        primary_ctx = ctx.for_contract(self._merge_batch_contract(tokens) if refusals is None else None)

        # CRITICAL: Clear state_id before entering operation context.
        primary_ctx.state_id = None

        # ── PRE-PHASE: Open or recover node_states for the durable effect ──
        all_states, durable_member_ids = self._open_or_reuse_effect_states(
            tokens=tokens,
            rows=rows,
            sink_node_id=sink_node_id,
            step_in_pipeline=step_in_pipeline,
        )

        effect_write = self._write_primary_effect(
            sink=sink,
            effect_mode=effect_mode,
            rows=rows,
            tokens=tokens,
            pending_outcome=pending_outcome,
            all_states=all_states,
            durable_member_ids=durable_member_ids,
            sink_name=sink_name,
            sink_node_id=sink_node_id,
            join_group_id_by_token=join_group_id_by_token,
            error_hash_by_token=error_hash_by_token,
            refusals=refusals,
            ends_run=ends_run,
            ctx=primary_ctx,
        )
        diversions = effect_write.diversions

        # ── PHASE 2: Partition and complete primary tokens ──
        diverted_indices = {d.row_index for d in diversions}
        primary_tokens = [(token, i) for i, token in enumerate(tokens) if i not in diverted_indices]
        diverted_tokens = [(token, i) for i, token in enumerate(tokens) if i in diverted_indices]

        artifact = effect_write.artifact

        if primary_tokens and on_token_written is not None:
            for token, _index in primary_tokens:
                if token.token_id not in effect_write.accepted_token_ids:
                    raise AuditIntegrityError("durable effect partition disagrees with accepted primary tokens")
                try:
                    on_token_written(token)
                except (RunLeadershipLostError, RunMembershipLostError):
                    raise
                except contract_errors.TIER_1_ERRORS:
                    raise
                except Exception as exc:
                    raise AuditIntegrityError(
                        f"Checkpoint failed after durable sink effect for token {token.token_id}. "
                        f"Original error: {type(exc).__name__}: {exc}"
                    ) from exc

        # ── PHASE 3: Handle diversions ──
        # Diverted tokens already have node_states at the PRIMARY sink from
        # the pre-phase. These are the routing anchors — routing_event.state_id
        # points here. Failsink-mode tokens ALSO get a NEW state at the
        # failsink node (the destination).
        diversion_counts = DiversionCounts()
        if diverted_tokens:
            state_by_token_id = {token.token_id: state for token, state in all_states}
            primary_divert_states = [(token, idx, state_by_token_id[token.token_id]) for token, idx in diverted_tokens]
            diversion_by_index = {d.row_index: d for d in diversions}

            if failsink is not None:
                if failsink_name is None or failsink_effect_mode is None or failsink_edge_id is None:
                    raise OrchestrationInvariantError("effect-capable failsink execution requires its name, mode, and routing edge")
                failsink_ctx = ctx.for_contract(None)
                failsink_ctx.state_id = None
                diversion_counts = self._handle_failsink_effect_diversions(
                    failsink=failsink,
                    failsink_name=failsink_name,
                    failsink_effect_mode=failsink_effect_mode,
                    failsink_edge_id=failsink_edge_id,
                    primary_effect_id_by_token=effect_write.primary_effect_id_by_token,
                    primary_divert_states=primary_divert_states,
                    diversion_by_index=diversion_by_index,
                    diversion_error_hashes=effect_write.diversion_error_hashes,
                    diversion_reason_hashes=effect_write.diversion_reason_hashes,
                    sink_name=sink_name,
                    step_in_pipeline=step_in_pipeline,
                    ctx=failsink_ctx,
                    on_token_written=on_token_written,
                )
            else:
                discard_count = self._handle_discard_diversions(
                    divert_states=[
                        (
                            token,
                            state,
                            _MemberDiversion(
                                reason=diversion_by_index[index].reason,
                                reason_hash=effect_write.diversion_reason_hashes[index],
                                error_hash=effect_write.diversion_error_hashes[index],
                                kind=diversion_by_index[index].kind,
                                type_fields=diversion_by_index[index].type_fields,
                            ),
                        )
                        for token, index, state in primary_divert_states
                    ],
                    on_token_written=on_token_written,
                )
                diversion_counts = DiversionCounts(discard_mode=discard_count)

        return artifact, diversion_counts
