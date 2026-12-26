"""TransformExecutor - wraps transform.process() with audit recording."""

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

import elspeth.contracts.errors as contract_errors
from elspeth.contracts import (
    BatchTransformRuntime,
    TokenInfo,
    TransformProtocol,
    TransformResult,
)
from elspeth.contracts.audit import NodeAttempt, TokenRef
from elspeth.contracts.coordination import StopCause
from elspeth.contracts.declaration_contracts import (
    AggregateDeclarationContractViolation,
    DeclarationContractViolation,
    PostEmissionInputs,
    PostEmissionOutputs,
    PreEmissionInputs,
    derive_effective_input_fields,
)
from elspeth.contracts.enums import (
    NodeStateStatus,
    RoutingMode,
    TerminalOutcome,
    TerminalPath,
)
from elspeth.contracts.errors import (
    AuditIntegrityError,
    DeclaredInputFieldAbsentViolation,
    HeaderSpelledDeclarationViolation,
    OrchestrationInvariantError,
    PassThroughContractViolation,
    PluginContractViolation,
    RecordedReason,
    RunLeadershipLostError,
    RunMembershipLostError,
    RunWorkerEvictedError,
    SchedulerLeaseLostError,
    SchemaPromiseUnmetByRowViolation,
    ZeroEmissionSuccessContractViolation,
)
from elspeth.contracts.field_collision import can_overwrite_input_fields, detect_field_collisions
from elspeth.contracts.field_spelling import DeclaredSpellings
from elspeth.contracts.limiter_wait import cancel_limiter_waits_on, exclude_limiter_waits, renew_claim_during_limiter_waits
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef
from elspeth.contracts.plugin_context import PluginContext, plugin_context_scope
from elspeth.contracts.plugin_roles import author_promised_input_fields
from elspeth.contracts.safe_validation_errors import safe_validation_error_text
from elspeth.contracts.scheduler import GroupLossSpec
from elspeth.contracts.types import NodeID, StepResolver
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.data_flow.serialization import record_transform_reason
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.core.landscape.lease_deadlines import LeaseDeadlineExpiredError
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.admission import (
    AdmissionPermit,
    WorkAdmissionRefused,
    admit_work,
    confirm_user_stop,
    hand_back_on_host_stop,
    shutdown_requested,
)
from elspeth.engine.executors.declaration_dispatch import (
    run_post_emission_checks,
    run_pre_emission_checks,
)
from elspeth.engine.executors.declared_input_miss import classify_declared_input_miss, declared_input_proof_entry
from elspeth.engine.executors.declared_output_types import verify_produced_output_types
from elspeth.engine.executors.evidence_limit import require_bounded_evidence
from elspeth.engine.executors.non_canonical_output import non_canonical_output_violation, output_validation_violation
from elspeth.engine.executors.payload_scope import payload_row_scope
from elspeth.engine.executors.schema_config_mode import verify_schema_promises_of_row
from elspeth.engine.executors.state_guard import NodeStateGuard
from elspeth.engine.spans import SpanFactory

if TYPE_CHECKING:
    from elspeth.contracts import TransformErrorReason
    from elspeth.contracts.coordination import WorkerMembershipToken
    from elspeth.contracts.evidence_fields_complete import CompleteFields
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.engine.batch_adapter import SharedBatchAdapter


class TransformResultError(Exception):
    """Marker for a handled TransformResult.error operation outcome."""


@dataclass(frozen=True, slots=True)
class _NodeSpellingSurface:
    """One transform's field-name spelling surface, as the preflight checks it per row.

    ``spellings`` holds the node's declarations, each reduced once from config;
    ``forwards_input`` is ``can_overwrite_input_fields`` (a created name can
    shadow only a field the node carries forward) and ``removed_input_fields``
    what it removes from that.
    """

    spellings: DeclaredSpellings
    forwards_input: bool
    removed_input_fields: frozenset[str]


def record_transform_error_with_routing(
    *,
    ctx: PluginContext,
    execution: ExecutionRepository,
    error_edge_ids: dict[NodeID, str],
    decision_kind: Literal[PendingDecisionKind.TRANSFORM_ERROR, PendingDecisionKind.TRANSFORM_EXCEPTION],
    state_id: str | None,
    token: TokenInfo,
    transform: TransformProtocol,
    row: "dict[str, Any] | PipelineRow",
    error_details: "TransformErrorReason",
    on_error: str,
    complete_fields: "CompleteFields | None" = None,
) -> tuple[RecordedReason, PendingDecisionRef | None]:
    """Record a transform error + its DIVERT routing_event (audit trail).

    Shared, sequencing-agnostic error-audit routine (elspeth-aeb0a8f756):
    used by TransformExecutor's error-result branch (which records BEFORE
    terminal completion) and by RowProcessor's exception conversions
    (which record AFTER the failed attempt has closed its state).
    Each caller owns completion sequencing and identifies its decision
    explicitly so replay can check the corresponding state evidence.

    ``row`` accepts a plain dict or a PipelineRow: canonicalization
    normalizes PipelineRow via ``.to_dict()``, so the persisted row_hash /
    row_data_json are identical either way.

    Return the recorded reason and the exact error/attempt pair for a DIVERT.
    """
    node_id = transform.node_id
    if node_id is None:
        raise OrchestrationInvariantError(f"Transform '{transform.name}' executed without node_id - orchestrator bug")

    # Validate the complete DIVERT envelope before writing either half. A
    # transform_error without its required routing_event is contradictory
    # audit evidence and cannot be repaired after the first insert commits.
    divert: tuple[str, str] | None = None
    if on_error != "discard":
        if state_id is None:
            # The executor passes guard.state_id (never None); the processor
            # passes the id NodeStateGuard stamped on the propagating
            # exception (ctx.state_id is scope-restored during unwind) — a
            # missing id here means no attempt ever opened a node state, and
            # there is no state to attach the DIVERT to.
            raise OrchestrationInvariantError(
                f"state_id is required to record the DIVERT routing_event for transform '{node_id}' (on_error={on_error!r})"
            )
        try:
            error_edge_id = error_edge_ids[NodeID(node_id)]
        except KeyError as exc:
            raise OrchestrationInvariantError(
                f"Transform '{node_id}' has on_error={on_error!r} but no "
                f"DIVERT edge registered. DAG construction should have created an "
                f"__error_{{name}}__ edge in from_plugin_instances()."
            ) from exc
        divert = (state_id, error_edge_id)

    recorded_reason = record_transform_reason(error_details, complete_fields=complete_fields)
    receipt = ctx.record_transform_error(
        token_id=token.token_id,
        transform_id=node_id,
        row=row,
        error_details=recorded_reason.reason,
        destination=on_error,
        recorded_reason=recorded_reason,
    )

    # Record DIVERT routing_event for audit trail (AUD-002), co-located with
    # the transform_error record. 'discard' has no destination edge.
    if divert is not None:
        divert_state_id, error_edge_id = divert
        if receipt.error_id is None:
            raise OrchestrationInvariantError(f"Transform '{node_id}' DIVERT requires a recorded transform error")
        decision = PendingDecisionRef(decision_kind, receipt.error_id, divert_state_id)
        execution.record_routing_event(
            member_token=ctx.require_member_token(),
            state_id=divert_state_id,
            edge_id=error_edge_id,
            mode=RoutingMode.DIVERT,
            reason=recorded_reason.reason,
            recorded_reason=recorded_reason,
        )
        return recorded_reason, decision
    return recorded_reason, None


def _no_bound_member(token: TokenInfo, reason: str) -> tuple[GroupLossSpec, ...]:
    """The loss resolver of an executor built without group bindings: only an unbound token has no loss."""
    if token.lineage_path:
        raise OrchestrationInvariantError(
            f"Token {token.token_id!r} belongs to a group, but this executor was built without a way to name the member "
            f"lost with it (reason {reason!r})."
        )
    return ()


# Contracts of one node that a worker remembers as recorded. Rows with ever
# different field sets go past it: their further contracts are recorded again.
_MAX_RECORDED_CONTRACTS = 64


class TransformExecutor:
    """Executes transforms with audit recording.

    Wraps transform.process() to:
    1. Record node state start
    2. Time the operation
    3. Populate audit fields in result
    4. Record node state completion
    5. Emit OpenTelemetry span

    Node state terminality is controlled by NodeStateGuard: if any
    post-processing step (output hashing, contract evolution) raises
    before the state is explicitly completed, the guard auto-completes
    it as FAILED. The narrow scheduler ownership-loss path preserves the
    stale attempt OPEN because a replacement generation owns terminal audit.

    Example:
        executor = TransformExecutor(execution, span_factory, step_resolver, data_flow=data_flow)
        result, updated_token, error_sink = executor.execute_transform(
            transform=my_transform,
            token=token,
            ctx=ctx,
        )
    """

    def __init__(
        self,
        execution: ExecutionRepository,
        span_factory: SpanFactory,
        step_resolver: StepResolver,
        data_flow: DataFlowRepository,
        max_workers: int | None = None,
        error_edge_ids: dict[NodeID, str] | None = None,
        before_terminal_audit: Callable[[], None] | None = None,
        declared_input_proof: Mapping[NodeID, frozenset[str]] = MappingProxyType({}),
        member_loss_specs: Callable[[TokenInfo, str], tuple[GroupLossSpec, ...]] = _no_bound_member,
        *,
        check_coordination_latch: Callable[[], None] | None,
        stop_cause: Callable[[], StopCause] | None,
    ) -> None:
        """Initialize executor.

        Args:
            execution: Execution repository for audit trail
            span_factory: Span factory for tracing
            step_resolver: Resolves NodeID to 1-indexed audit step position
            data_flow: Data flow repository for schema contract updates.
            max_workers: Maximum concurrent workers (None = no limit)
            error_edge_ids: Map of transform node_id -> DIVERT edge_id for error routing.
                           Built by the processor from the edge_map using error_edge_label().
                           Only populated for transforms with on_error pointing to a real sink.
            declared_input_proof: The build's declared-input proof
                (``ExecutionGraph.get_declared_input_proof``, carried on the
                processor's ``DAGTraversalContext``): node_id -> the declared
                input fields every arriving row provably carries. The preflight
                classifies a declared-input miss by it. The empty default serves
                executors built for transforms that declare no input; a
                transform that declares one and has no entry is refused on its
                first row (``OrchestrationInvariantError``).
            member_loss_specs: Names the group member lost with a token, for the
                outcome this executor records itself
                (``RowProcessor.member_loss_specs``). The default serves
                executors whose tokens belong to no group and refuses any other.
            check_coordination_latch: The caller's authority check, asked when
                a stop is in hand and before it refuses a transform
                (``engine.admission.confirm_user_stop``).
            stop_cause: Names the cause of a stop in hand
                (``contracts.coordination.StopCause``); None for a run
                whose stops are all its user's.
        """
        self._execution = execution
        self._data_flow = data_flow
        self._spans = span_factory
        self._step_resolver = step_resolver
        self._max_workers = max_workers
        self._error_edge_ids = error_edge_ids or {}
        self._before_terminal_audit = before_terminal_audit
        self._member_loss_specs = member_loss_specs
        self._check_coordination_latch = check_coordination_latch
        self._stop_cause = stop_cause
        # Adapter storage keyed by node_id — one SharedBatchAdapter per
        # row-pipelined batch transform, owned by the executor (not monkey-patched
        # onto the transform instance).
        self._batch_adapters: dict[str, SharedBatchAdapter] = {}
        # The field-name spelling rule's per-node surface, keyed by node_id and
        # computed on a node's first row: its declarations are a pure function
        # of the transform's config, fixed once construction finishes, so the
        # preflight pays only the predicate's membership legs per row.
        self._spelling_surfaces: dict[str, _NodeSpellingSurface] = {}
        # The output contracts this worker has recorded for each node of its run.
        self._recorded_contracts: dict[tuple[WorkerMembershipToken, str], set[SchemaContract]] = {}
        # The build's declared-input proof, and each node's verified entry,
        # resolved on the node's first row (a pure function of the build).
        self._declared_input_proof = declared_input_proof
        self._declared_input_proven: dict[str, frozenset[str]] = {}
        self._promised_input_fields: dict[str, frozenset[str]] = {}
        # OpenTelemetry counter for pass-through cross-check violations now lives
        # at module scope in engine.executors.pass_through (ADR-009 §Clause 2).
        # Both this executor and the processor's batch-flush cross-check share
        # the same instrument without needing constructor plumbing.

    def _verify_ownership_before_terminal_audit(self) -> None:
        """Fence terminal audit writes after a potentially long plugin call."""
        if self._before_terminal_audit is not None:
            self._before_terminal_audit()

    def _record_terminal_contract_failure(
        self,
        *,
        transform: TransformProtocol,
        token: TokenInfo,
        ctx: PluginContext,
        violation: DeclarationContractViolation | AggregateDeclarationContractViolation,
    ) -> None:
        """Persist the matching FAILED token_outcome for a run-ending violation.

        The declaration-contract hierarchy is Tier 1 (elspeth-82d4c5146c): the
        run crashes, so nothing downstream will ever describe the token's fate
        and run accounting would otherwise report a pending token on a finished
        run. This method writes that missing terminal record, and with it the
        loss of the token's group member: resume settles the group from it.

        THE PARAMETER TYPE IS THE GATE, and the question it answers is "does
        this violation END THE RUN?" — not "is it Tier 1?". The two are close
        but not the same, so do not simplify this to a tier test.

        What must NOT reach here is a violation that gets ROUTED.
        ``RowProcessor._convert_contract_violation_to_error_result`` converts
        every non-Tier-1 ``PluginContractViolation`` into a routable transform
        error, the token continues to the transform's ``on_error`` destination,
        and the routing path that terminalizes it there owns its single
        ``token_outcomes`` row. Pre-recording FAILURE/UNROUTED as well is a
        second write for the same token, which the partial unique index on
        ``token_outcomes`` rejects (elspeth-181db83da7).

        The annotation admits ``UnexpectedEmptyEmissionViolation``, which is
        Tier 2 — and that is CORRECT, because nothing routes it:
        ``DeclarationContractViolation`` is a SIBLING of
        ``PluginContractViolation`` (both descend from ``AuditEvidenceBase``,
        neither from the other), so the processor's clause never matches it and
        it still aborts the run. It therefore still needs the record. If
        elspeth-409ba268c6 makes that class routable, this annotation must
        narrow with it.

        Narrowing the annotation rather than testing at runtime keeps the rule
        where a reader and mypy both meet it — at the call site. The five sites
        raising a bare ``PluginContractViolation`` simply do not call this, and
        the post-emission handler splits its ``except`` so the routable Tier-2
        ``ZeroEmissionSuccessContractViolation`` takes the same no-record path.
        ``PassThroughContractViolation`` is admitted through its
        ``DeclarationContractViolation`` base.
        """
        if self._data_flow is None:
            raise OrchestrationInvariantError(
                f"TransformExecutor.data_flow is None but contract-violation failures for "
                f"transform '{transform.name}' must record terminal token_outcomes."
            )

        if type(violation) is PassThroughContractViolation:
            summary = f"PassThroughContractViolation:{transform.name}:{sorted(violation.divergence_set)}"
        else:
            summary = f"{type(violation).__name__}:{transform.name}"
        error_hash = compute_error_hash(summary)
        audit_context = violation.to_audit_dict()

        try:
            self._data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id=ctx.run_id),
                member_token=ctx.require_member_token(),
                work_item=ctx.require_work_item(),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.UNROUTED,
                error_hash=error_hash,
                context=audit_context,
                group_losses=self._member_loss_specs(token, "contract_violation"),
            )
        except LandscapeRecordError as record_failure:
            raise AuditIntegrityError(
                f"Failed to record {type(violation).__name__} FAILED outcome for token "
                f"{token.token_id!r} (transform={transform.name!r}, node={transform.node_id!r}). "
                f"Node state is already FAILED but terminal token_outcome is missing. "
                f"Recorder failure: {type(record_failure).__name__}: {record_failure}. "
                f"Original violation: {violation!s}"
            ) from record_failure

    def _get_batch_adapter(self, transform: BatchTransformRuntime) -> "SharedBatchAdapter":
        """Get or create shared batch adapter for a row-pipelined transform.

        Creates adapter once per transform and stores it in the executor's
        own dict (keyed by node_id). On first call, connects the adapter as
        the transform's output port.

        Caller must verify ``isinstance(transform, BatchTransformRuntime)``
        before calling.

        Args:
            transform: Row-pipelined batch transform (must have node_id set)

        Returns:
            SharedBatchAdapter for this transform
        """
        from elspeth.engine.batch_adapter import SharedBatchAdapter

        # node_id is always set by orchestrator before execution
        node_id = transform.node_id
        if node_id is None:
            raise OrchestrationInvariantError("node_id must be set before execute_transform")

        if node_id not in self._batch_adapters:
            adapter = SharedBatchAdapter()
            self._batch_adapters[node_id] = adapter

            # Connect output (one-time setup)
            # Cap pool_size to max_workers if configured (global concurrency limit)
            max_pending = transform.batch_pool_size
            if self._max_workers is not None:
                max_pending = min(max_pending, self._max_workers)
            transform.connect_output(output=adapter, max_pending=max_pending)

        return self._batch_adapters[node_id]

    def _run_preflight(
        self,
        *,
        transform: TransformProtocol,
        token: TokenInfo,
        input_dict: dict[str, Any],
        ctx: PluginContext,
        node_id: str,
    ) -> tuple[frozenset[str], frozenset[str]]:
        """Run pre-invocation checks before the transform executes.

        Owns the preflight phase: lifecycle guard, field-collision policy,
        pre-emission declaration-contract dispatch (with terminal outcome
        recording), and input-schema validation. Violations raise; the
        caller's NodeStateGuard auto-fails the node state, so this helper
        never touches the guard.

        Returns:
            Tuple of (effective_input_fields, static_contract), derived once
            here and reused by the post-emission call site (panel F1
            resolution: contracts use the caller-derived set, not their own
            re-derivation).
        """
        # --- LIFECYCLE GUARD (pre-execution) ---
        # Centralized check: ensure on_start() was called before process().
        # All transforms are system-owned and must inherit BaseTransform.
        # AttributeError here means a transform violates the interface contract.
        if not transform._on_start_called:
            # Tier 1, deliberately, and NOT a PluginContractViolation. Every
            # other check in this preflight is a function of THE ROW, so
            # routing it per-row through on_error is honest. This one is a
            # function of THE RUN: on_start() either ran for this transform or
            # it did not, identically for every row. Routed, it would quarantine
            # the entire dataset and report PARTIAL — telling the operator their
            # data was bad when the engine never started the plugin
            # (elspeth-181db83da7 review). ADR-008 §Alternative 3 rejects
            # exactly that disposition. OrchestrationInvariantError is how this
            # file reports every other engine-state invariant (see the node_id
            # guards above); being TIER_1-registered, it is re-raised by
            # ``RowProcessor._execute_transform_with_retry`` before any
            # conversion, and run finalization stamps the undecided tokens
            # ABANDONED per ADR-038.
            raise OrchestrationInvariantError(
                f"Transform '{transform.name}' was called before on_start(). "
                f"This is an engine lifecycle bug — on_start() must be called "
                f"before any process() invocation."
            )

        # --- FIELD-NAME SPELLING (pre-execution) ---
        # The runtime residual of the field-name spelling rule (operator ruling
        # 2026-09-25): a name this transform DECLARES — a read (schema field,
        # required or column option) or a created target — that is the header
        # spelling of a field the arriving row carries. The build refused every
        # case a participating upstream proves (validate_declared_field_spellings);
        # an abstaining or open upstream is settled here, on the row, with the
        # same predicate. It runs BEFORE the pre-emission dispatch on purpose:
        # a header-spelled declared input would otherwise reach
        # DeclaredRequiredFieldsContract as a MISSING field — a Tier-1 abort for
        # what is an operator configuration error — and a header-spelled target
        # would reach process() and write a second key beside the field it
        # names. Raised as a Tier-2 PluginContractViolation, so it routes via
        # on_error with one stable, value-free reason.
        if node_id not in self._spelling_surfaces:
            self._spelling_surfaces[node_id] = _NodeSpellingSurface(
                spellings=DeclaredSpellings.of(reads=transform.declared_read_fields, creates=transform.declared_created_fields),
                forwards_input=can_overwrite_input_fields(
                    passes_through_input=transform.passes_through_input,
                    forwards_input_fields=transform.forwards_input_fields,
                ),
                removed_input_fields=transform.removed_input_fields,
            )
        surface = self._spelling_surfaces[node_id]
        # A node that declares nothing pays nothing here; otherwise a declared
        # read the row carries costs one set test, and only a name it does not
        # carry is resolved — through the row's own contract, the resolution
        # its lookups use, so ``Name`` under a source ``field_mapping`` names
        # the renamed field exactly as ``row['Name']`` would read it.
        if not surface.spellings.is_empty:
            row_keys = frozenset(input_dict)
            spellings = surface.spellings.in_row(
                row_keys=row_keys,
                forwarded_keys=row_keys - surface.removed_input_fields if surface.forwards_input else frozenset(),
                contract=token.row_data.contract,
            )
            if spellings:
                raise HeaderSpelledDeclarationViolation(component=f"Transform '{transform.name}'", spellings=spellings)

        # --- FIELD COLLISION ENFORCEMENT (pre-execution) ---
        # Centralized check: if this transform declares output fields AND its
        # write path preserves the input row, verify none collide with input
        # fields BEFORE running the transform. This prevents wasted API calls
        # AND makes collision detection mandatory (not opt-in per plugin).
        # The capability key is load-bearing: declared_output_fields is a
        # guarantee claim, and a transform that builds its output from a fresh
        # dict (select_only field_mapper) consumes-and-replaces rather than
        # overwrites — arming on the declaration alone was a 100% row-loss
        # false positive (elspeth-6ea3619737). See can_overwrite_input_fields.
        if transform.declared_output_fields and surface.forwards_input:
            collisions = detect_field_collisions(
                set(input_dict),
                transform.declared_output_fields,
            )
            if collisions is not None:
                collision_violation = PluginContractViolation(
                    f"Transform '{transform.name}' would overwrite existing input fields "
                    f"{collisions}. This is a pipeline configuration error — the transform's "
                    f"output fields collide with fields already present in the row."
                )
                raise collision_violation

        # --- PRE-EMISSION DECLARATION-CONTRACT DISPATCH (ADR-010 §Decision 3 + F2) ---
        # Fires BEFORE generic input_schema validation so the current
        # pre-emission adopter (DeclaredRequiredFieldsContract) can attribute missing
        # declared input fields to ADR-013 rather than collapsing them into a
        # generic validation error when the schema requires the same field.
        # It also runs BEFORE transform.process() so a missing-field crash in
        # the plugin body cannot steal attribution from the declaration surface.
        effective_input_fields = derive_effective_input_fields(token.row_data)

        # --- DECLARED-INPUT MISS ROUTER (pre-execution; ADR-013 Amendment 2026-09-27) ---
        # A declared input field the row does not carry, where the build never
        # proved it present (an observed or open upstream) and the payload does
        # not carry it either, is a fact about this row: refused here, before
        # process(), and routed via on_error with a value-free, row-invariant
        # reason. A miss that touches a PROVEN field, or a field the payload
        # carries while the contract lost it, is our bug: it falls through to
        # the UNCHANGED DeclaredRequiredFieldsContract below, which aborts on
        # the full missing set. This is engine row validation, not an ADR-010
        # adopter — the dispatcher routes nothing, and the contract keeps its
        # one Tier-1 violation class.
        declared_input = transform.declared_input_fields
        if declared_input:
            # Resolved on the node's first row, miss or not: a node the proof
            # does not cover is a wiring defect of every run, not only of the
            # runs whose data happens to be sparse.
            if node_id not in self._declared_input_proven:
                self._declared_input_proven[node_id] = declared_input_proof_entry(
                    self._declared_input_proof,
                    node_id=NodeID(node_id),
                    declared=declared_input,
                    component=f"Transform '{transform.name}'",
                )
            missing_input = declared_input - effective_input_fields
            if missing_input:
                miss_kind = classify_declared_input_miss(
                    missing=missing_input,
                    proven=self._declared_input_proven[node_id],
                    payload_keys=frozenset(input_dict),
                )
                if miss_kind == "absent":
                    raise DeclaredInputFieldAbsentViolation(
                        component=f"Transform '{transform.name}'",
                        fields=tuple(sorted(missing_input)),
                    )

        static_contract = transform.effective_static_contract()
        try:
            run_pre_emission_checks(
                inputs=PreEmissionInputs(
                    plugin=transform,
                    node_id=node_id,
                    run_id=ctx.run_id,
                    row_id=token.row_id,
                    token_id=token.token_id,
                    input_row=token.row_data,
                    static_contract=static_contract,
                    effective_input_fields=effective_input_fields,
                ),
            )
        except (DeclarationContractViolation, AggregateDeclarationContractViolation) as violation:
            self._record_terminal_contract_failure(
                transform=transform,
                token=token,
                ctx=ctx,
                violation=violation,
            )
            raise

        # --- INPUT VALIDATION (pre-execution) ---
        # Validate input against input_schema before calling process().
        # A row that does not fit fails alone: what sent it here may have
        # promised nothing about the field.
        # ADR-013 declaration checks run first so missing declared fields stay
        # on the declaration-contract audit surface instead of being diluted
        # into ordinary schema validation failures.
        try:
            transform.input_schema.model_validate(input_dict, strict=True)
        except ValidationError as e:
            input_violation = PluginContractViolation(
                f"Transform '{transform.name}' input validation failed: {safe_validation_error_text(e, transform.input_schema)}."
            )
            raise input_violation from e

        # Check the payload itself, as in row_side_miss. A contract entry
        # alone cannot satisfy a promise, and a present null does satisfy it.
        if node_id not in self._promised_input_fields:
            self._promised_input_fields[node_id] = author_promised_input_fields(transform, static_contract=static_contract)
        promised = self._promised_input_fields[node_id]
        if promised and (absent := promised.difference(input_dict)):
            raise SchemaPromiseUnmetByRowViolation(
                component=f"Transform '{transform.name}'",
                absent_fields=tuple(sorted(absent)),
                unnamed_field_count=0,
                several_inputs=False,
            )

        return effective_input_fields, static_contract

    def _invoke_transform(
        self,
        *,
        permit: AdmissionPermit,
        transform: TransformProtocol,
        batch_runtime: BatchTransformRuntime | None,
        token: TokenInfo,
        ctx: PluginContext,
        state_id: str,
    ) -> TransformResult:
        """Invoke the transform and return its result (invocation phase).

        Owns invocation-mode selection: synchronous ``transform.process()``
        vs the row-pipelined batch runtime (``accept()`` + waiter). Exceptions
        propagate unhandled — the caller owns timing, span, FAILED completion,
        and timeout eviction, because those bracket ``guard.complete()`` and
        must stay with the guard.
        """
        permit.consume()
        if batch_runtime is not None:
            # Batch transform: use accept() with SharedBatchAdapter
            # One adapter per transform, multiple waiters per adapter
            adapter = self._get_batch_adapter(batch_runtime)

            # Register waiter for THIS token AND attempt (before accept!)
            # Using (token_id, state_id) ensures retry safety: if a timeout
            # occurs and retry happens, the new attempt's waiter won't receive
            # stale results from the previous attempt.
            waiter = adapter.register(token.token_id, state_id)

            # The engine waits for this row. Its worker can fan out into many
            # queries, so establish the shared budget before submitting work.
            # Provider time and AIMD backoff still count toward the timeout.
            wait_ended = threading.Event()
            with exclude_limiter_waits() as waits, cancel_limiter_waits_on(wait_ended):
                try:
                    # Snapshot claim authority. A timed-out worker can finish after
                    # the scheduler restores this context or starts another claim.
                    batch_runtime.accept(token.row_data, ctx.for_contract(ctx.contract))
                    result = waiter.wait(timeout=batch_runtime.batch_wait_timeout, shutdown_event=ctx.shutdown_event, waits=waits)
                finally:
                    # Nobody takes this attempt's result any more. A worker that
                    # still waits for the limiter ends there and sends nothing.
                    wait_ended.set()
        else:
            # Regular transform: synchronous process()
            result = transform.process(token.row_data, ctx)
        return result

    def _verify_success_emissions(
        self,
        *,
        result: TransformResult,
        transform: TransformProtocol,
        token: TokenInfo,
        ctx: PluginContext,
        node_id: str,
        static_contract: frozenset[str],
        effective_input_fields: frozenset[str],
    ) -> None:
        """Verify a success result's emitted rows (success-audit phase, part 1).

        Owns the zero-emission declaration path, post-emission
        declaration-contract dispatch (ADR-010 §Decision 3 + §Semantics
        amendment 2026-04-20, audit-complete collect-then-raise dispatcher)
        with terminal-failure recording, and per-row output-schema validation.
        Violations raise; the caller's NodeStateGuard auto-fails the state.

        ``static_contract`` + ``effective_input_fields`` are the
        preflight-derived values, reused here (panel F1 resolution — single
        caller-side derivation).
        """
        if result.row is not None:
            emitted_rows: tuple[Any, ...] = (result.row,)
        elif result.rows is not None:
            emitted_rows = tuple(result.rows)
        else:
            emitted_rows = ()
        used_success_empty = result.rows is not None and len(result.rows) == 0
        try:
            run_post_emission_checks(
                inputs=PostEmissionInputs(
                    plugin=transform,
                    node_id=node_id,
                    run_id=ctx.run_id,
                    row_id=token.row_id,
                    token_id=token.token_id,
                    input_row=token.row_data,
                    static_contract=static_contract,
                    effective_input_fields=effective_input_fields,
                ),
                outputs=PostEmissionOutputs(
                    emitted_rows=emitted_rows,
                    used_success_empty=used_success_empty,
                ),
            )
        except ZeroEmissionSuccessContractViolation:
            # Tier 2: routed by the processor, so the on_error destination —
            # not this executor — writes the token's terminal outcome.
            raise
        except (
            DeclarationContractViolation,
            AggregateDeclarationContractViolation,
            PassThroughContractViolation,
        ) as violation:
            self._record_terminal_contract_failure(
                transform=transform,
                token=token,
                ctx=ctx,
                violation=violation,
            )
            raise

        # ADR-014, Tier 2: a promise of the author's options that this row's data
        # broke. After the dispatch, so any fault of the transform's code wins.
        verify_schema_promises_of_row(transform=transform, input_row=token.row_data, emitted_rows=emitted_rows)

        for idx, emitted_row in enumerate(emitted_rows):
            try:
                transform.output_schema.model_validate(emitted_row.to_dict(), strict=True)
            except ValidationError as e:
                raise output_validation_violation(
                    producer=f"Transform '{transform.name}'",
                    emitted_row_index=idx,
                    output_schema=transform.output_schema,
                    exc=e,
                ) from e

        # ADR-050, Tier 2: the declared concrete types against the values the
        # transform PRODUCED (created, or rewrote from the input row); a
        # DeclaredOutputTypeViolation is routed by the processor like every
        # PluginContractViolation. Runs after the dispatched declaration
        # contracts, so completeness (every created field stamped) has passed.
        verify_produced_output_types(transform=transform, input_row=token.row_data, emitted_rows=emitted_rows)

    def _populate_result_audit_fields(
        self,
        *,
        result: TransformResult,
        transform: TransformProtocol,
        input_hash: str,
        duration_ms: float,
    ) -> None:
        """Populate audit fields on the result (both success and error results).

        Wraps stable_hash calls to convert canonicalization errors to
        PluginContractViolation: stable_hash calls canonical_json, which
        rejects NaN, Infinity, and non-serializable types.

        That violation is Tier 2 and therefore ROUTED, not fatal: the processor
        converts it to a transform error and the ``on_error`` destination owns
        the token's terminal outcome (elspeth-181db83da7). This method records
        nothing itself. It used to terminalize the token here, which was
        correct only while the violation still crashed the run
        (elspeth-82d4c5146c); ``token`` and ``run_id`` existed solely to feed
        that call and are gone with it.
        """
        result.input_hash = input_hash
        try:
            if result.row is not None:
                result.output_hash = stable_hash(result.row)
            elif result.rows is not None:
                result.output_hash = stable_hash(result.rows)
            else:
                result.output_hash = None
        except (TypeError, ValueError) as e:
            raise non_canonical_output_violation(
                producer=f"Transform '{transform.name}'",
                output_schema=transform.output_schema,
                result=result,
                exc=e,
            ) from e
        result.duration_ms = duration_ms

    def _prepare_success_completion(
        self,
        *,
        result: TransformResult,
        transform: TransformProtocol,
        token: TokenInfo,
        ctx: PluginContext,
        node_id: str,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Extract output data + record contract evolution (success-audit phase, part 2).

        Runs immediately before the shell completes the state as COMPLETED.
        Owns the has-output-data invariant, output-data extraction for the
        audit trail, and output-contract evolution recording. Recording
        happens BEFORE guard.complete() in the shell so a recording failure
        auto-fails the state (no "completed-then-crash" window — B1
        terminality doctrine).

        Returns:
            Output data (single row dict, or list of row dicts for
            multi-row results) for the COMPLETED node-state record.
        """
        # TransformResult.success() or success_multi() always sets output data
        if not result.has_output_data:
            raise RuntimeError(f"Transform '{transform.name}' returned success but has no output data")

        # Extract dicts for audit trail (Tier 1: full trust - store plain dicts)
        # Transforms return PipelineRow — extract underlying dicts for storage
        output_data: dict[str, Any] | list[dict[str, Any]]
        if result.row is not None:
            output_data = result.row.to_dict()
        else:
            if result.rows is None:
                raise OrchestrationInvariantError("has_output_data guarantees rows when row is None")
            output_data = [r.to_dict() for r in result.rows]

        # Record the transform's output contract BEFORE completing the state.
        # This ensures that if contract recording fails, the state is
        # auto-completed as FAILED by the guard (no "completed-then-crash"
        # window).  Fix for B1 terminality bug.
        #
        # Use the contract from the result directly — the plugin emitted
        # it and success_multi() guarantees all rows share the same instance.
        output_contract = None
        if result.row is not None:
            output_contract = result.row.contract
        elif result.rows is not None and result.rows:
            output_contract = result.rows[0].contract

        if output_contract is not None and output_contract is not token.row_data.contract:
            self._record_output_contract(ctx.require_member_token(), node_id, output_contract)

        return output_data

    def _record_output_contract(self, member_token: WorkerMembershipToken, node_id: str, contract: SchemaContract) -> None:
        """Fold an emitted contract into the node's record, once for each contract that this worker emits there.

        The record only grows by such folds, whichever worker makes them, and
        folding a contract a second time changes nothing. So what this worker
        has recorded need not be recorded again for every row. Only its own
        record counts: a worker that joined the run and emits another contract
        meets the record with its own first emission and is refused there if
        the types differ. A worker that is no longer a member of the run is
        refused by the completion of the node state, which follows at once.
        """
        if self._data_flow is None:
            raise OrchestrationInvariantError("TransformExecutor.data_flow is None but contract evolution requires DataFlowRepository")
        recorded = self._recorded_contracts.setdefault((member_token, node_id), set())
        if contract in recorded:
            return
        self._data_flow.update_node_output_contract(member_token=member_token, node_id=node_id, contract=contract)
        if len(recorded) < _MAX_RECORDED_CONTRACTS:
            recorded.add(contract)

    def execute_transform(
        self,
        transform: TransformProtocol,
        token: TokenInfo,
        ctx: PluginContext,
        *,
        attempt: NodeAttempt,
    ) -> tuple[TransformResult, TokenInfo, str | None]:
        """Execute a transform with full audit recording and error routing.

        This method handles a SINGLE ATTEMPT. Retry logic is the caller's
        responsibility (e.g., RetryManager wraps this for retryable transforms).
        Each attempt gets its own node_state record with attempt number tracked
        by the caller.

        Supports two execution modes:
        1. Synchronous: transform.process() returns TransformResult immediately
        2. Asynchronous row-pipelined batch runtime: transform.accept() submits work,
           results flow through output port and are awaited synchronously

        Error Routing:
        - TransformResult.error() is a LEGITIMATE processing failure
        - Routes to configured sink via transform.on_error
        - OrchestrationInvariantError if transform errors without on_error config
        - A raised ``PluginContractViolation`` that is not registered Tier 1 —
          the preflight collision and input-schema checks, the output checks
          including the ADR-050 declared-type check, a plugin's own raise — is
          converted by the processor into a routed transform error
          (elspeth-181db83da7); a Tier-1 declaration violation records the
          token's terminal and ends the run; any other exception is a bug
          and propagates (not routed)

        The step position in the DAG is resolved internally via StepResolver
        using transform.node_id, rather than being passed as a parameter.

        Resume state (attempt offset and checkpoint provenance) is read from the
        token itself (token.resume_attempt_offset, token.resume_checkpoint_id).
        These fields propagate automatically via TokenInfo.with_updated_data()
        (which uses dataclasses.replace) so no explicit threading is needed.

        Args:
            transform: Transform plugin to execute
            token: Current token with row data; token.resume_attempt_offset and
                token.resume_checkpoint_id carry the resume state for this token.
            ctx: Plugin context
            attempt: Attempt within the token's work, with the one at which this claim began

        Returns:
            Tuple of (TransformResult with audit fields, updated TokenInfo, error_sink)
            where error_sink is:
            - None if transform succeeded
            - "discard" if transform errored and on_error == "discard"
            - The sink name if transform errored and on_error is a sink name

        Raises:
            Exception: Re-raised from transform.process() after recording failure
            OrchestrationInvariantError: Transform returned an error without on_error configured
        """
        permit = admit_work(ctx.shutdown_event)
        if permit is None:
            # This refusal can decide the row. A caller that lost its
            # authority raises the same signal as a user's stop, so the
            # latch says which it is first.
            confirm_user_stop(self._check_coordination_latch)
            raise WorkAdmissionRefused("shutdown requested before transform admission")
        if transform.node_id is None:
            raise OrchestrationInvariantError(f"Transform '{transform.name}' executed without node_id - orchestrator bug")
        # Narrowed once; all downstream node-id plumbing uses this local.
        node_id = transform.node_id

        # Resolve step position from node_id (injected StepResolver)
        step = self._step_resolver(NodeID(node_id))

        # Extract dict from PipelineRow for Landscape recording (Landscape
        # stores raw dicts, not PipelineRow objects). The input hash is the
        # one begin_node_state() derives from this dict and records; the
        # executor reads it from the opened state rather than hashing again.
        input_dict = token.row_data.to_dict()

        # Detect row-pipelined concurrent transforms (accept/connect_output pattern).
        # ``is_batch_aware`` is intentionally not used here: that flag belongs to
        # aggregation via BatchTransformProtocol, a separate concept.
        # Nominal opt-in dispatch (ADR-032): a transform participates in the
        # row-pipelined batch runtime by inheriting BatchTransformRuntime (via
        # BatchTransformMixin) — never by structural shape.
        batch_runtime: BatchTransformRuntime | None = (
            transform if isinstance(transform, BatchTransformRuntime) and transform.batch_runtime_enabled else None
        )

        # NodeStateGuard guarantees the node state reaches terminal status.
        # If any unhandled exception occurs before guard.complete() is called
        # (e.g., in output hashing or contract evolution), the guard auto-
        # completes the state as FAILED.
        with (
            self._spans.transform_span(
                transform.name,
                node_id=node_id,
                token_id=token.token_id,
                run_id=ctx.run_id,
            ) as transform_span,
            NodeStateGuard(
                self._execution,
                token_id=token.token_id,
                node_id=node_id,
                member_token=ctx.require_member_token(),
                step_index=step,
                input_data=input_dict,
                # resume_attempt_offset is the generation base (run-1 max+1 for a re-driven token;
                # 0 for run-1 tokens); `attempt` counts the claim and its retries within this generation.
                attempt=attempt.raised_by(token.resume_attempt_offset),
                resume_checkpoint_id=token.resume_checkpoint_id,
                auto_fail_phase="transform_execution",
            ) as guard,
        ):
            # --- PREFLIGHT (pre-invocation checks) ---
            # Lifecycle guard, field-collision enforcement, pre-emission
            # declaration-contract dispatch (ADR-010/ADR-013), and input-schema
            # validation. Violations raise and the guard auto-fails the state.
            effective_input_fields, static_contract = self._run_preflight(
                transform=transform,
                token=token,
                input_dict=input_dict,
                ctx=ctx,
                node_id=node_id,
            )

            # Set per-token execution metadata only for this operation. The
            # shared context is reused across plugin calls, so these fields
            # must restore even when transform execution or post-processing
            # raises.
            with (
                plugin_context_scope(
                    ctx,
                    state_id=guard.state_id,
                    operation_id=None,
                    node_id=node_id,
                    contract=token.row_data.contract,
                    token=token,
                ),
                payload_row_scope(ctx, (token,)),
            ):
                start = time.perf_counter()
                try:
                    # Invocation-mode selection (sync process() vs batch-runtime
                    # accept()+wait) lives in _invoke_transform; timing, FAILED
                    # completion, and timeout eviction stay here with the guard.
                    with renew_claim_during_limiter_waits(self._before_terminal_audit):
                        result = self._invoke_transform(
                            permit=permit,
                            transform=transform,
                            batch_runtime=batch_runtime,
                            token=token,
                            ctx=ctx,
                            state_id=guard.state_id,
                        )
                    duration_ms = (time.perf_counter() - start) * 1000
                except SchedulerLeaseLostError:
                    # A renewal during a limiter wait can find the claim gone.
                    # This worker goes on with other rows then, and they must not
                    # wait behind this row's FIFO slot.
                    if batch_runtime is not None:
                        batch_runtime.evict_submission(token.token_id, guard.state_id)
                    raise
                except (RunWorkerEvictedError, RunLeadershipLostError, RunMembershipLostError, LeaseDeadlineExpiredError):
                    raise
                except contract_errors.TIER_1_ERRORS:
                    self._verify_ownership_before_terminal_audit()
                    raise  # Tier 1 errors must crash — never record as row FAILED
                except PluginContractViolation:
                    self._verify_ownership_before_terminal_audit()
                    raise  # The guard records the violation's structured evidence.
                except Exception as e:
                    duration_ms = (time.perf_counter() - start) * 1000
                    try:
                        # The waiter has gone. Retire its local FIFO slot before a
                        # heartbeat or audit write can refuse the old claim.
                        if isinstance(e, TimeoutError) and batch_runtime is not None:
                            batch_runtime.evict_submission(token.token_id, guard.state_id)
                    except Exception as evict_err:
                        raise RuntimeError(f"Failed to evict timed-out submission for token {token.token_id}") from evict_err
                    finally:
                        self._verify_ownership_before_terminal_audit()
                        guard.complete_failed_exception(e, duration_ms=duration_ms, phase=None)
                    raise

                self._verify_ownership_before_terminal_audit()
                if result.status == "error" and shutdown_requested(ctx.shutdown_event):
                    # A plugin that sees the stop while it waits returns it as
                    # an error result. This row's error is about to be
                    # recorded, and a lost authority is never a row error.
                    # Nor is a host's stop: the attempt ends here, as failed,
                    # and the row stays undecided.
                    confirm_user_stop(self._check_coordination_latch)
                    hand_back_on_host_stop(ctx.shutdown_event, stop_cause=self._stop_cause)

                # -- Post-processing (GUARDED by NodeStateGuard) --
                # If any of the following steps raise before guard.complete() is
                # called, the guard auto-completes the state as FAILED in __exit__.

                # Post-emission declaration-contract dispatch + output-schema
                # validation. Runs BEFORE output hashing below so declaration
                # violations keep attribution over canonicalization failures.
                if result.status == "success":
                    # A batch worker received its own context. Carry its
                    # rejected calls back before a later output check can
                    # replace the accepted result with a routed violation.
                    if result.success_reason is not None and "metadata" in result.success_reason:
                        metadata = result.success_reason["metadata"]
                        if "rejected_attempts" in metadata:
                            ctx.rejected_attempts = tuple(metadata["rejected_attempts"])
                    self._verify_success_emissions(
                        result=result,
                        transform=transform,
                        token=token,
                        ctx=ctx,
                        node_id=node_id,
                        static_contract=static_contract,
                        effective_input_fields=effective_input_fields,
                    )

                # Populate audit fields (success and error results alike); a
                # canonicalization failure raises PluginContractViolation.
                self._populate_result_audit_fields(
                    result=result,
                    transform=transform,
                    input_hash=guard.state.input_hash,
                    duration_ms=duration_ms,
                )
                completion_metadata = require_bounded_evidence(
                    result, producer=f"Transform '{transform.name}'", input_rows=(token.row_data,)
                )

                # Initialize error_sink - will be set if transform errors with on_error configured
                error_sink: str | None = None

                # Complete node state
                if result.status == "success":
                    # Output-data extraction + contract-evolution recording
                    # (record-before-complete — B1 terminality doctrine: a
                    # recording failure must auto-fail the state via the guard).
                    output_data = self._prepare_success_completion(
                        result=result,
                        transform=transform,
                        token=token,
                        ctx=ctx,
                        node_id=node_id,
                    )

                    # NOW complete as COMPLETED — all validation has succeeded
                    guard.complete(
                        NodeStateStatus.COMPLETED,
                        output_data=output_data,
                        duration_ms=duration_ms,
                        serialized_metadata=completion_metadata,
                    )

                    # Update token with new PipelineRow, preserving all lineage metadata
                    # For multi-row results, keep original row_data (engine will expand tokens later)
                    if result.row is not None:
                        # Single-row result: transforms return PipelineRow with correct contract
                        updated_token = token.with_updated_data(result.row)
                    else:
                        # Multi-row result: keep original row_data (engine will expand tokens later)
                        result.opener_state_id = guard.state_id
                        updated_token = token
                else:
                    # Transform returned error status (not exception)
                    # This is a LEGITIMATE processing failure, not a bug
                    self._spans.mark_error(transform_span, TransformResultError())

                    # Handle error routing - on_error is part of TransformProtocol
                    on_error = transform.on_error
                    # on_error is always set (required by TransformSettings) — Tier 1 invariant
                    if on_error is None:
                        raise OrchestrationInvariantError(
                            f"Transform '{transform.name}' has on_error=None — this should be impossible since TransformSettings requires on_error"
                        )

                    # Set error_sink so caller knows where the error was routed
                    error_sink = on_error

                    # result.reason MUST be set for error results - TransformResult.error() requires it.
                    # If None, that's a bug in the transform (constructed error result without reason).
                    if result.reason is None:
                        raise OrchestrationInvariantError(
                            f"Transform '{transform.name}' returned error but reason is None. "
                            'Use TransformResult.error({{"reason": "...", ...}}) to create error results.'
                        )
                    # Record transform_error + DIVERT routing_event BEFORE terminal
                    # completion (record-before-complete, elspeth-2d65e04912 —
                    # same B1 doctrine as the success path above): once
                    # guard.complete() runs the guard stands down, and a failing
                    # audit write would escape its terminality protection. If a
                    # write raises here, the guard auto-fails the state
                    # (phase='transform_execution', carrying the audit-write
                    # error rather than result.reason) and the error propagates —
                    # fail-closed, never completed-then-crashed.
                    result.recorded_reason, result.pending_decision = record_transform_error_with_routing(
                        decision_kind=PendingDecisionKind.TRANSFORM_ERROR,
                        ctx=ctx,
                        execution=self._execution,
                        error_edge_ids=self._error_edge_ids,
                        state_id=guard.state_id,
                        token=token,
                        transform=transform,
                        row=input_dict,  # Use extracted dict for Landscape recording
                        error_details=result.reason,
                        on_error=on_error,
                        complete_fields=result.complete_fields,
                    )
                    result.reason = result.recorded_reason.reason

                    guard.complete(
                        NodeStateStatus.FAILED,
                        duration_ms=duration_ms,
                        error=result.recorded_reason.reason,
                        recorded_reason=result.recorded_reason,
                        context_after=result.context_after,
                    )

                    updated_token = token

        return result, updated_token, error_sink
