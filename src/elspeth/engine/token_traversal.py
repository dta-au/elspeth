"""TokenTraversalEngine: the per-token DAG traversal state machine.

Extracted from ``RowProcessor`` (archived issue elspeth-c49f33d6e4, component 4 — the
final slice of the god-class split). Owns ``process_single_token`` (the per-token
DAG traversal loop) and its transform / gate / terminal handler family.

Processor-owned collaborators (navigation, executors, coalesce, telemetry, audit
recording, the scheduler-lease heartbeat) are reached at CALL time through
``self._processor.<seam>`` — never captured at construction. Test-seam contract:
patching ``processor._process_single_token`` intercepts drain-driven work (the
SchedulerDrainHost seam resolves it on the processor at call time), but the
traversal loop dispatches its handler family on the ENGINE itself — patching
``processor._handle_transform_node`` / ``_handle_transform_error_status``
intercepts only DIRECT calls to those thin delegates, not loop-driven dispatch;
to intercept the loop, patch ``processor._token_traversal.<handler>`` instead.
The ``_Transform*`` / ``_Gate*`` discriminated-union outcome types live
here and are re-exported from ``processor.py`` for callers that import them there.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from elspeth.contracts import RowResult, TokenInfo, TransformProtocol, TransformResult
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import RoutingKind, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, MaxRetriesExceeded, OrchestrationInvariantError
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.results import FailureInfo
from elspeth.contracts.types import BranchName, CoalesceName, CollectorName, NodeID, RowUnionName
from elspeth.core.config import GateSettings
from elspeth.core.dag.group_bindings import CloserKind
from elspeth.engine._best_effort import best_effort
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.admission import shutdown_requested
from elspeth.engine.scheduler_drain import ClaimProgress, UnstartedWorkInterrupted
from elspeth.engine.work_items import WorkItem

if TYPE_CHECKING:
    from elspeth.contracts.schema_contract import PipelineRow
    from elspeth.engine.executors import GateOutcome
    from elspeth.engine.processor import RowProcessor

logger = logging.getLogger(__name__)


def _branch_loss_reason(transform_result: TransformResult, *, default: str) -> str:
    """Bounded loss-ledger category for a failed transform result.

    ONE derivation for both error arms (quarantine and error-routed) —
    coalesce_branch_losses.reason / group_losses.reason is a String(64)
    category token; the failure detail travels as an error_hash, never here.
    Categories that carry their own audit meaning pass through explicitly;
    everything else takes the arm's default.
    """
    if transform_result.recorded_reason is not None:
        category = transform_result.recorded_reason.category
    elif transform_result.reason is not None:
        category = transform_result.reason["reason"]
    else:
        return default
    if category == "retry_exhausted":
        return "max_retries_exceeded"
    if category == "expand_width_exceeded":
        # The expand-width fence (elspeth-258bd49d81): the refusal must be
        # explicit in the loss ledger, not folded into "quarantined".
        return "expand_width_exceeded"
    return default


# --- Discriminated union types for _process_single_token extraction ---


@dataclass(frozen=True, slots=True)
class _TransformContinue:
    """Token should advance to the next node in the DAG."""

    updated_token: TokenInfo
    updated_sink: str


@dataclass(frozen=True, slots=True)
class _TransformTerminal:
    """Token has reached a terminal state (completed, failed, quarantined, etc.)."""

    result: RowResult | tuple[RowResult, ...]


type _TransformOutcome = _TransformContinue | _TransformTerminal


@dataclass(frozen=True, slots=True)
class _GateContinue:
    """Gate says advance to next node (or jump to a specific node)."""

    updated_token: TokenInfo
    updated_sink: str
    next_node_id: NodeID | None = None  # None = next structural node


@dataclass(frozen=True, slots=True)
class _GateTerminal:
    """Gate has routed, forked, or diverted the token to a terminal state."""

    result: RowResult | tuple[RowResult, ...]


type _GateOutcome = _GateContinue | _GateTerminal


class TokenTraversalEngine:
    """DAG token-traversal state machine, extracted from RowProcessor (c49 component 4).

    Reaches processor-owned seams at call time via ``self._processor`` so tests
    that patch those methods on the processor continue to intercept them.
    """

    def __init__(self, processor: RowProcessor) -> None:
        self._processor = processor

    def handle_transform_node(
        self,
        transform: TransformProtocol,
        current_token: TokenInfo,
        ctx: PluginContext,
        node_id: NodeID,
        child_items: list[WorkItem],
        coalesce_name: CoalesceName | None,
        current_on_success_sink: str,
        *,
        attempt_offset: int,
        row_union_name: RowUnionName | None = None,
        claim_progress: ClaimProgress = ClaimProgress.UNCLAIMED,
    ) -> _TransformOutcome:
        """Handle a single transform node: execute with retry, route errors, handle multi-row.

        Args:
            transform: The transform plugin to execute.
            current_token: Token being processed through the DAG.
            ctx: Plugin context for the current run.
            node_id: Current DAG node ID (needed for deaggregation expand_token() and
                child work item creation via WorkItemFactory.create_continuation()).
            child_items: Mutable list — deaggregation appends child work items here.
            coalesce_name: Coalesce point name for fork branches (or None).
            current_on_success_sink: Current sink name, may be updated by transform.on_success.

        Resume state (attempt offset and checkpoint provenance) is carried on
        current_token.resume_attempt_offset and current_token.resume_checkpoint_id
        and flow through to execute_transform without explicit threading.

        Returns:
            _TransformContinue: Token should advance to next node (updated token + updated sink).
            _TransformTerminal: Token reached terminal state (FAILED, QUARANTINED, ROUTED, or EXPANDED).
        """
        # 1. Execute transform with retry
        try:
            transform_result, current_token, error_sink = self._processor._execute_transform_with_retry(
                transform=transform,
                token=current_token,
                ctx=ctx,
                attempt_offset=attempt_offset,
                claim_progress=claim_progress,
            )
            # Emit TransformCompleted telemetry AFTER Landscape recording succeeds
            # (Landscape recording happens inside _execute_transform_with_retry)
            self._processor._emit_transform_completed(
                token=current_token,
                transform=transform,
                transform_result=transform_result,
            )
        except MaxRetriesExceeded as e:
            # Defensive backstop for test seams or future processor
            # implementations that raise above Processor's audited conversion.
            # RowProcessor._execute_transform_with_retry owns normal retry
            # exhaustion and returns a routable error result; an exception that
            # still reaches this boundary has no trustworthy on_error target in
            # scope, so preserve the fail-closed UNROUTED/barrier-loss behavior.
            error_hash = compute_error_hash(str(e), exception_type=type(e).__name__)
            self._processor._data_flow.record_token_outcome(
                member_token=ctx.require_member_token(),
                work_item=ctx.require_work_item(),
                ref=TokenRef(token_id=current_token.token_id, run_id=self._processor._run_id),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.UNROUTED,
                error_hash=error_hash,
                group_losses=self._processor.member_loss_specs(current_token, "max_retries_exceeded"),
            )
            # Emit TokenCompleted telemetry AFTER Landscape recording
            self._processor._emit_token_completed(
                current_token,
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.UNROUTED,
            )
            # Notify coalesce if this is a forked branch
            sibling_results = self._processor._settle_member_losses(
                current_token,
                "max_retries_exceeded",
                child_items,
                committed_with_outcome=True,
            )
            current_result = RowResult(
                token=current_token,
                final_data=current_token.row_data,
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.UNROUTED,
                error=FailureInfo.from_max_retries_exceeded(e),
            )
            if sibling_results:
                return _TransformTerminal(result=(current_result, *sibling_results))
            return _TransformTerminal(result=current_result)

        # 2. Handle error status
        if transform_result.status == "error":
            return self.handle_transform_error_status(
                transform_result,
                current_token,
                error_sink,
                child_items,
                ctx=ctx,
            )

        # 3. Track on_success for sink routing at end of chain
        updated_sink = current_on_success_sink
        if transform.on_success is not None:
            updated_sink = transform.on_success

        # 4. Handle multi-row output (deaggregation)
        # NOTE: This is ONLY for non-aggregation transforms. Aggregation
        # transforms route through _process_batch_aggregation_node() above.
        if transform_result.is_multi_row:
            if transform_result.rows is None:
                raise OrchestrationInvariantError("is_multi_row guarantees rows is not None")
            if len(transform_result.rows) == 0:
                # Spec §4.3 (2026-08-22 synthesis correction): an empty expansion
                # mints a durable group record (member_count=0) — the referent a
                # bound require_all empty-group failure needs — but ONLY for an
                # opener: the mint is gated on creates_tokens. A plain filter's
                # success_empty() is not an expansion and mints nothing.
                # Idempotent per opener under re-driven claims.
                if transform.creates_tokens:
                    group_id = self._processor._token_manager.record_empty_expansion(
                        current_token,
                        member_token=ctx.require_member_token(),
                    )
                    if node_id in self._processor._opener_binding_by_node_id:
                        binding = self._processor._opener_binding_by_node_id[node_id]
                        if binding.closer_kind is CloserKind.COLLECTOR:
                            # A follower cannot close a group: only the leader has
                            # CollectorExecutor and coordination authority. Its
                            # intake sweep discovers the durable zero-member row.
                            executor = self._processor._collector_executor
                            if executor is not None:
                                executor.notify_empty_group(binding.closer_name, group_id, ctx)
                self._processor._record_dropped_by_filter_outcome(
                    ctx=ctx,
                    token=current_token,
                    transform_name=transform.name,
                    node_id=node_id,
                    path_label="after success_empty()",
                    loss_reason="dropped_by_filter",
                )
                self._processor._emit_token_completed(
                    current_token,
                    outcome=TerminalOutcome.SUCCESS,
                    path=TerminalPath.FILTER_DROPPED,
                )
                sibling_results = self._processor._settle_member_losses(
                    current_token,
                    "dropped_by_filter",
                    child_items,
                    committed_with_outcome=True,
                )
                current_result = RowResult(
                    token=current_token,
                    final_data=current_token.row_data,
                    outcome=TerminalOutcome.SUCCESS,
                    path=TerminalPath.FILTER_DROPPED,
                )
                if sibling_results:
                    return _TransformTerminal(result=(current_result, *sibling_results))
                return _TransformTerminal(result=current_result)

            # Validate transform is allowed to create tokens
            if not transform.creates_tokens:
                raise RuntimeError(
                    f"Transform '{transform.name}' returned multi-row result "
                    f"but has creates_tokens=False. Either set creates_tokens=True "
                    f"or return single row via TransformResult.success(row). "
                    f"(Multi-row is allowed in aggregation passthrough mode.)"
                )

            # Expand-width fence (elspeth-258bd49d81): refuse an over-wide
            # expansion HERE, ahead of the eager mint transaction, and route
            # the parent through the ordinary transform error channel — the
            # transform's own on_error decides quarantine vs error sink, and
            # _settle_member_losses records the enclosing-group losses with
            # the explicit expand_width_exceeded reason. The would-be group is
            # never minted, so nothing downstream can wait on it. TokenManager
            # carries the same ceiling as a fail-closed backstop at the mint
            # seam for callers without a loss channel.
            width_ceiling = self._processor._max_expand_group_width
            if width_ceiling is not None and len(transform_result.rows) > width_ceiling:
                refusal = TransformResult.error(
                    {
                        "reason": "expand_width_exceeded",
                        "message": (
                            f"Expansion at transform '{transform.name}' would mint {len(transform_result.rows)} "
                            f"members, exceeding max_expand_group_width={width_ceiling}. Refused before the "
                            f"mint transaction (settings.max_expand_group_width)."
                        ),
                    },
                    retryable=False,
                )
                if transform.on_error != "discard":
                    if transform_result.opener_state_id is None:
                        raise OrchestrationInvariantError("Expansion refusal requires the successful opener state")
                    refusal.pending_decision = PendingDecisionRef(PendingDecisionKind.EXPANSION_REFUSAL, transform_result.opener_state_id)
                # error_sink from the execute call above is None here (the
                # transform SUCCEEDED; the engine refuses the expansion), so
                # route by the transform's own on_error — always non-None at
                # runtime (TransformSettings requires it).
                return self.handle_transform_error_status(refusal, current_token, transform.on_error, child_items, ctx=ctx)

            return self._mint_expansion(
                transform_result.rows,
                current_token,
                ctx=ctx,
                node_id=node_id,
                child_items=child_items,
                coalesce_name=coalesce_name,
                row_union_name=row_union_name,
                on_success_sink=updated_sink,
            )

        # 5. Single row success — continue to next node
        # (current_token already updated by _execute_transform_with_retry)
        return _TransformContinue(updated_token=current_token, updated_sink=updated_sink)

    def _mint_expansion(
        self,
        rows: Sequence[PipelineRow],
        current_token: TokenInfo,
        *,
        ctx: PluginContext,
        node_id: NodeID,
        child_items: list[WorkItem],
        coalesce_name: CoalesceName | None,
        row_union_name: RowUnionName | None,
        on_success_sink: str,
    ) -> _TransformTerminal:
        """Commit an expansion's children, or match them to the ones a lost claim committed, and queue their work."""
        # Deaggregation: create child tokens for each output row
        # NOTE: Parent EXPANDED outcome is recorded atomically in expand_token()
        # Contract consistency is enforced by TransformResult.success_multi()
        output_contract = rows[0].contract
        child_tokens, _expand_group_id = self._processor._token_manager.expand_token(
            parent_token=current_token,
            expanded_rows=[r.to_dict() for r in rows],
            output_contract=output_contract,
            node_id=node_id,
            member_token=ctx.require_member_token(),
            work_item=ctx.require_work_item(),
        )

        # A declared scope opener's children are bound members of an
        # EXPAND group that closes at a collector (spec §3): they carry
        # the collector CURSOR and nothing else — inside the scope the
        # collector is the innermost barrier, and the enclosing
        # coalesce/row_union cursor (if any) is re-derived from the
        # remaining lineage when the collector releases
        # (RowProcessor._released_collector_cursor). An unbound expansion
        # keeps today's shape exactly.
        bound_collector: CollectorName | None = None
        if node_id in self._processor._opener_binding_by_node_id:
            opener_binding = self._processor._opener_binding_by_node_id[node_id]
            if opener_binding.closer_kind is CloserKind.COLLECTOR:
                bound_collector = CollectorName(opener_binding.closer_name)
        if bound_collector is not None:
            for child_token in child_tokens:
                child_items.append(
                    self._processor._work_items.create_continuation(
                        token=child_token,
                        current_node_id=node_id,
                        collector_name=bound_collector,
                        on_success_sink=on_success_sink,
                    )
                )
            return _TransformTerminal(
                result=RowResult(
                    token=current_token,
                    final_data=current_token.row_data,
                    outcome=TerminalOutcome.TRANSIENT,
                    path=TerminalPath.EXPAND_PARENT,
                )
            )

        # Queue each child for continued processing.
        # Pass on_success_sink so terminal children inherit the
        # expanding transform's sink instead of defaulting to source_on_success.
        # Children born during a re-drive get fresh token_ids with no prior node_states,
        # so they use the default resume_attempt_offset=0 / resume_checkpoint_id=None.
        # Expansion only appends an EXPAND frame, so every child inherits
        # the parent's fork-branch membership and pending barrier.
        on_branch = current_token.branch_name is not None
        child_coalesce_name = coalesce_name if on_branch else None
        child_row_union_name = row_union_name if on_branch else None
        for child_token in child_tokens:
            child_items.append(
                self._processor._work_items.create_continuation(
                    token=child_token,
                    current_node_id=node_id,
                    coalesce_name=child_coalesce_name,
                    row_union_name=child_row_union_name,
                    on_success_sink=on_success_sink,
                )
            )

        # NOTE: Parent EXPANDED outcome is recorded atomically in expand_token()
        # to eliminate crash window between child creation and outcome recording.
        return _TransformTerminal(
            result=RowResult(
                token=current_token,
                final_data=current_token.row_data,
                outcome=TerminalOutcome.TRANSIENT,
                path=TerminalPath.EXPAND_PARENT,
            )
        )

    def finish_committed_expansion(
        self,
        token: TokenInfo,
        ctx: PluginContext,
        *,
        coalesce_name: CoalesceName | None,
        row_union_name: RowUnionName | None,
    ) -> tuple[RowResult | tuple[RowResult, ...], list[WorkItem]]:
        """Queue the children a lost claim's expansion committed, from their recorded rows. No plugin is called."""
        rows, step = self._processor._token_manager.read_committed_expansion(
            token, member_token=ctx.require_member_token(), work_item=ctx.require_work_item()
        )
        node_id = next((node for node, at in self._processor._node_step_map.items() if at == step), None)
        transform = None if node_id is None else self._processor._nav.resolve_plugin_for_node(node_id)
        if node_id is None or transform is None or isinstance(transform, GateSettings) or transform.on_success is None:
            raise AuditIntegrityError(
                f"Expansion of token {token.token_id!r} is recorded at step {step}, which is no transform of this graph"
            )
        child_items: list[WorkItem] = []
        minted = self._mint_expansion(
            rows,
            token,
            ctx=ctx,
            node_id=node_id,
            child_items=child_items,
            coalesce_name=coalesce_name,
            row_union_name=row_union_name,
            on_success_sink=transform.on_success,
        )
        return minted.result, child_items

    def handle_transform_error_status(
        self,
        transform_result: TransformResult,
        current_token: TokenInfo,
        error_sink: str | None,
        child_items: list[WorkItem],
        *,
        ctx: PluginContext,
    ) -> _TransformTerminal:
        """Handle transform error status: quarantine (discard) or route to error sink.

        Args:
            transform_result: The failed transform result.
            current_token: Token that failed processing.
            error_sink: "discard" for quarantine, or a sink name for error routing.
            child_items: Mutable list — coalesce notifications may append child work items.

        Returns:
            _TransformTerminal with QUARANTINED or ROUTED_ON_ERROR outcome.
        """
        # Expansion-width refusal follows a successful transform and has no
        # recorded failure. Only synthetic errors retain the old string form.
        recorded = transform_result.recorded_reason
        if error_sink == "discard" or (error_sink is not None and self._processor._group_bindings.is_error_routable_closer(error_sink)):
            # Intentionally discarded - QUARANTINED. Also covers rule 9
            # (spec §7, WS3 Task 9b, Ruling 50): on_error naming this
            # transform's own enclosing region's closer settles EXACTLY as
            # this branch — same terminal path, same branch_loss_reason,
            # same group_losses row (closer/group/member/reason) — because
            # spec §7 rule 9 requires the explicit route to settle "exactly
            # as the omitted-on_error twin does". The DIVERT edge into the
            # closer is a STRUCTURAL AUDIT MARKER only (WS2 Task 11's build
            # side, recorded separately via record_routing_event) — the
            # failing token must NEVER arrive at the closer as a
            # pseudo-member through it; it terminalizes right here, exactly
            # like a plain discard.
            # The QUARANTINED path tolerates an "unknown_error" fallback for
            # historical reasons; do NOT extend that fallback to ROUTED_ON_ERROR
            # below — see the offensive guard in the routed branch.
            # The durable branch-loss reason is a bounded category token
            # (coalesce_branch_losses.reason, String(64)); the failure detail
            # travels as compute_error_hash(error_detail) on the token outcome,
            # never inline — an unbounded repr overflows the column on
            # PostgreSQL and the audit write kills the run (elspeth-74b795208f).
            error_detail = (
                recorded.text if recorded is not None else (str(transform_result.reason) if transform_result.reason else "unknown_error")
            )
            branch_loss_reason = _branch_loss_reason(transform_result, default="quarantined")
            quarantine_error_hash = compute_error_hash(error_detail)
            self._processor._data_flow.record_token_outcome(
                member_token=ctx.require_member_token(),
                work_item=ctx.require_work_item(),
                ref=TokenRef(token_id=current_token.token_id, run_id=self._processor._run_id),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.QUARANTINED_AT_SOURCE,
                error_hash=quarantine_error_hash,
                group_losses=self._processor.member_loss_specs(current_token, branch_loss_reason),
            )
            # Emit TokenCompleted telemetry AFTER Landscape recording
            self._processor._emit_token_completed(
                current_token,
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.QUARANTINED_AT_SOURCE,
            )
            # Notify coalesce if this is a forked branch
            sibling_results = self._processor._settle_member_losses(
                current_token,
                branch_loss_reason,
                child_items,
                committed_with_outcome=True,
            )
            current_result = RowResult(
                token=current_token,
                final_data=current_token.row_data,
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.QUARANTINED_AT_SOURCE,
            )
            if sibling_results:
                return _TransformTerminal(result=(current_result, *sibling_results))
            return _TransformTerminal(result=current_result)

        # Routed to error sink — emit ROUTED_ON_ERROR (DIVERT semantics).
        # NOTE: Do NOT record the outcome here - the token hasn't been written yet.
        # SinkExecutor.write() records the outcome AFTER sink durability is achieved.
        #
        # Offensive: refuse to fabricate Tier-1 audit data. If the upstream
        # transform did not provide a reason, that is a producer bug; crashing
        # here is correct because emitting `FailureInfo.message="unknown_error"`
        # would create a deterministic error_hash collision across unrelated
        # falsy-error failures and falsify the audit trail.
        if recorded is None and not transform_result.reason:
            raise OrchestrationInvariantError(
                "ROUTED_ON_ERROR requires transform_result.reason; refusing to "
                "fabricate FailureInfo.message='unknown_error' for audit hashing"
            )
        # Category token only (see the quarantine arm above): the detail rides
        # the FailureInfo below, which the accumulator hashes onto the outcome.
        branch_loss_reason = _branch_loss_reason(transform_result, default="error_routed")

        sibling_results = self._processor._settle_member_losses(
            current_token,
            branch_loss_reason,
            child_items,
        )
        # Capture the originating transform error so the audit trail records both
        # sink_name and error_hash on the ROUTED_ON_ERROR outcome (mirror of DIVERTED's
        # contract). The accumulator converts FailureInfo.message -> error_hash before
        # the pending-sink record is handed to SinkExecutor for durable recording.
        failure = (
            FailureInfo.from_recorded(recorded)
            if recorded is not None
            else FailureInfo(exception_type="TransformError", message=str(transform_result.reason))
        )
        current_result = RowResult(
            token=current_token,
            final_data=current_token.row_data,
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.ON_ERROR_ROUTED,
            sink_name=error_sink,
            error=failure,
            pending_decision=transform_result.pending_decision,
        )
        if sibling_results:
            return _TransformTerminal(result=(current_result, *sibling_results))
        return _TransformTerminal(result=current_result)

    def handle_gate_node(
        self,
        gate: GateSettings,
        current_token: TokenInfo,
        ctx: PluginContext,
        node_id: NodeID,
        child_items: list[WorkItem],
        coalesce_node_id: NodeID | None,
        coalesce_name: CoalesceName | None,
        current_on_success_sink: str,
        row_union_node_id: NodeID | None = None,
        row_union_name: RowUnionName | None = None,
        *,
        attempt_offset: int,
    ) -> _GateOutcome:
        """Handle a gate node: evaluate, then fork/route/divert/continue.

        Args:
            gate: Gate configuration to evaluate.
            current_token: Token being processed through the DAG.
            ctx: Plugin context for the current run.
            node_id: Current DAG node ID (passed to gate executor and used for
                fork child work item creation).
            child_items: Mutable list — fork paths append child work items here.
            coalesce_node_id: Coalesce barrier node for fork branches (or None).
            coalesce_name: Coalesce point name for fork branches (or None).
            current_on_success_sink: Current sink name, carried forward or overridden by jumps.

        Returns:
            _GateTerminal: Gate routed to sink, forked to paths, or diverted (contains result + child_items populated).
            _GateContinue: Gate says continue — updated_token, updated_sink, and optional next_node_id for jumps.
        """
        # 1. Execute gate
        outcome = self._processor._gate_executor.execute_config_gate(
            gate_config=gate,
            node_id=node_id,
            token=current_token,
            ctx=ctx,
            token_manager=self._processor._token_manager,
            attempt_offset=attempt_offset,
        )
        current_token = outcome.updated_token

        # 2. Emit GateEvaluated telemetry AFTER Landscape recording succeeds
        # (Landscape recording happens inside execute_config_gate)
        with best_effort(
            "GateEvaluated telemetry after gate audit",
            run_id=self._processor._run_id,
            token_id=current_token.token_id,
            gate_name=gate.name,
        ):
            self._processor._emit_gate_evaluated(
                token=current_token,
                gate_name=gate.name,
                gate_node_id=node_id,
                routing_mode=outcome.result.action.mode,
                destinations=self._processor._get_gate_destinations(outcome),
            )

        # 3. A configured row-level evaluation failure is terminal for this
        # token only. The source loop can continue with unaffected rows.
        if outcome.error is not None:
            return self.handle_gate_error_outcome(
                outcome,
                current_token,
                child_items,
                ctx=ctx,
            )

        # 4. Check if gate routed to a sink
        if outcome.sink_name is not None:
            # NOTE: Do NOT record ROUTED outcome here - the token hasn't been written yet.
            # SinkExecutor.write() records the outcome AFTER sink durability is achieved.
            # Notify coalesce if this is a forked branch
            # Category token only (String(64) audit column, elspeth-74b795208f):
            # the sink name is durably recorded on the ROUTED token outcome.
            sibling_results = self._processor._settle_member_losses(
                current_token,
                "gate_routed_to_sink",
                child_items,
            )
            current_result = RowResult(
                token=current_token,
                final_data=current_token.row_data,
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.GATE_ROUTED,
                sink_name=outcome.sink_name,
            )
            if sibling_results:
                return _GateTerminal(result=(current_result, *sibling_results))
            return _GateTerminal(result=current_result)

        if outcome.discarded:
            self._processor._record_gate_discarded_outcome(
                ctx=ctx,
                token=current_token,
                gate_name=gate.name,
                node_id=node_id,
                loss_reason="gate_discarded",
            )
            with best_effort(
                "TokenCompleted telemetry after gate discard audit",
                run_id=self._processor._run_id,
                token_id=current_token.token_id,
                gate_node_id=node_id,
                gate_name=gate.name,
            ):
                self._processor._emit_token_completed(
                    current_token,
                    outcome=TerminalOutcome.SUCCESS,
                    path=TerminalPath.GATE_DISCARDED,
                )
            sibling_results = self._processor._settle_member_losses(
                current_token,
                "gate_discarded",
                child_items,
                committed_with_outcome=True,
            )
            current_result = RowResult(
                token=current_token,
                final_data=current_token.row_data,
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.GATE_DISCARDED,
            )
            if sibling_results:
                return _GateTerminal(result=(current_result, *sibling_results))
            return _GateTerminal(result=current_result)

        # 5. Fork to paths
        if outcome.result.action.kind == RoutingKind.FORK_TO_PATHS:
            return self.handle_gate_fork(outcome, current_token, node_id, child_items)

        # 6. Jump to specific node
        if outcome.next_node_id is not None:
            # Validate jump target exists in the DAG (our data — crash on invariant violation).
            # Without this check, a nonexistent target silently passes the coalesce ordering
            # check below (both .get() calls return None → condition is False) and only fails
            # one iteration later with a less informative error from resolve_plugin_for_node().
            if outcome.next_node_id not in self._processor._node_step_map:
                raise OrchestrationInvariantError(
                    f"Gate at node '{node_id}' jumped token '{current_token.token_id}' to "
                    f"node '{outcome.next_node_id}' which is not in the DAG step map. "
                    f"Known nodes: {sorted(self._processor._node_step_map.keys())}"
                )

            updated_sink = current_on_success_sink
            resolved_sink = self._processor._nav.resolve_jump_target_sink(outcome.next_node_id)
            if resolved_sink is not None:
                updated_sink = resolved_sink

            # Re-validate barrier ordering invariants after gate jump.
            # The initial check at entry only validates the starting node.
            # A gate jump can move the token past its coalesce or row_union
            # node, which would silently bypass barrier handling.
            #
            # IMPORTANT: Use outcome.next_node_id (not the caller's node_id param)
            # because we're validating the JUMP TARGET, not the current position.
            #
            # A row merged by its outermost coalesce keeps that coalesce's name
            # (see _merged_continuation_cursor), so a gate downstream of the
            # barrier still sees it here. That token has been through the
            # barrier; only a gate upstream of the barrier can jump past it.
            #
            # The tuple is deliberately TWO-way where process_single_token's
            # entry check is three-way (it also covers collector). The two
            # sites have different threat models, so the asymmetry is
            # justified rather than merely harmless (archived issue
            # elspeth-494491978d):
            #
            #   - The entry check validates an ARBITRARY work item's starting
            #     cursor. Work items are rehydrated from the durable scheduler
            #     store (SchedulerWorkCodec.work_item_from_scheduler —
            #     "rehydrate a scheduler work item from its durable payload
            #     snapshot"), so a cursor naming a barrier is not trusted to be
            #     well-ordered and every barrier kind must be covered.
            #   - This site validates a JUMP TARGET resolved in-process from
            #     the build-time route map. In graphs built by
            #     ExecutionGraph.from_plugin_instances — the only graph
            #     constructor in src/ (grepping src/elspeth/ for a bare
            #     ExecutionGraph constructor call matches this comment and
            #     nothing else, because the search string appears here; tests
            #     DO build one directly, ~350 sites, which is exactly how the
            #     raw-invocation pins below reach shapes the builder refuses)
            #     — a gate jump past a collector
            #     barrier cannot be authored. ONE guard closes it:
            #     validate_sese_regions (barrier-scopes spec §7 rule 4), run
            #     straight-line at builder.py:1884 over every bound region.
            #     Every collector is one: a collector with no `scopes:` entry
            #     is rejected (builder.py:700-706) and group_bindings.py:303-315
            #     mints an EXPAND binding for every scope unconditionally.
            #
            #     DERIVED, not restated: any non-DIVERT gate->target edge makes
            #     the target forward-reachable from the opener, so rule 4 walks
            #     it; the walk does not expand through the closer, so a walked
            #     path avoiding the closer ends either at a sink (sink-inside
            #     limb) or at a node with no success path back to the closer
            #     (no-path-to-closer limb). DIVERT edges are the only ones rule
            #     4 skips, and they only ever target sinks or closers
            #     (builder.py:1439/1478/1504/1524/1963), never a processing
            #     node — so an on_error leg can never become a next_node_id.
            #     And _node_step_map's ORDER is a topological sort of the FULL
            #     graph (builder.py:1971 calls ExecutionGraph.build_step_map,
            #     which just numbers get_pipeline_node_sequence — an
            #     nx.topological_sort over the whole edge set), so this trigger
            #     gate_step < barrier_step < jump_target_step implies no path
            #     from the target back to the collector — exactly what rule 4
            #     rejects. This arm's trigger set is a SUBSET of rule 4's.
            #
            #     Two refusals fire EARLIER on particular shapes and are NOT
            #     what makes this safe: routing onto the collector's own
            #     on_success connection trips the duplicate-producer check
            #     (builder.py:1018-1024), and that shape and a queue target
            #     both trip rule 4's sink-inside limb ahead of the
            #     no-path-to-closer limb. Neuter BOTH and that limb still
            #     refuses all three (verified by mutation, 2026-08-26).
            #     Neutering only ONE is not that experiment and does not show
            #     it: with duplicate-producer alone neutered the sink-inside
            #     limb catches the closer_output shape, and with sink-inside
            #     alone neutered duplicate-producer still catches it. BOTH is
            #     what isolates the guard that actually holds the line.
            #
            #     Scope of the guarantee: no token may leave a bound region on
            #     a SUCCESS path except through its closer. A DIVERT leg
            #     (on_error) CAN leave it — rule 4 skips DIVERT edges by
            #     construction — and that is intended: the loss ledger carries
            #     it. `group_losses` records the escaped member against its own
            #     group with reason='error_routed', and the token keeps its
            #     `token_lineage_frames` expand frame on the way out, which is
            #     what makes the attribution land. Verified by 12 engine runs
            #     2026-08-26 (single worker, SQLite, json_explode +
            #     batch_stats); NOT verified under the concurrent scheduler.
            #     Note this is the DIVERT path only — `fork_token` drops
            #     `expand_group_id` on the FORK path.
            #
            #     Pinned in tests/unit/core/dag/test_bound_regions.py::TestSESEWalk
            #     (test_gate_jump_onto_collector_output_rejected_by_duplicate_producer,
            #     test_gate_queue_mediated_escape_from_collector_scope_rejected,
            #     test_gate_sink_escape_from_collector_scope_rejected), alongside
            #     test_gate_inside_collector_scope_builds. Those three pin the
            #     refusals that fire FIRST. The load-bearing no-path-to-closer
            #     limb — the subject of BREAKAGE TRIGGER (a) below — is pinned
            #     separately, by
            #     test_collector_region_gate_leg_without_path_to_closer_rejected
            #     and its _control_builds sibling.
            #
            # BREAKAGE TRIGGER — widen this tuple to three-way if ANY of these
            # stops holding: (a) rule 4's no-path-to-closer limb is narrowed or
            # made conditional; (b) a collector becomes authorable without a
            # `scopes:` entry, or a scope stops minting an EXPAND binding;
            # (c) a graph reaches TokenTraversalEngine by any route other than
            # from_plugin_instances; (d) a gate route target can resolve to a
            # node reached only by a DIVERT edge. None of this is a reason not
            # to widen the tuple — it is three lines and one parameter — only
            # the reason it is not load-bearing today.
            gate_step = self._processor._node_step_map[node_id]
            jump_target_step = self._processor._node_step_map[outcome.next_node_id]
            for barrier_node_id, barrier_name, barrier_kind in (
                (coalesce_node_id, coalesce_name, "coalesce"),
                (row_union_node_id, row_union_name, "row_union"),
            ):
                if barrier_node_id is None or barrier_name is None:
                    continue
                barrier_step = self._processor._node_step_map[barrier_node_id]
                if gate_step < barrier_step < jump_target_step:
                    raise OrchestrationInvariantError(
                        f"Gate jump moved token '{current_token.token_id}' to node '{outcome.next_node_id}' "
                        f"(step {jump_target_step}) which is past its {barrier_kind} node '{barrier_node_id}' "
                        f"(step {barrier_step}). This would bypass barrier handling."
                    )

            return _GateContinue(
                updated_token=current_token,
                updated_sink=updated_sink,
                next_node_id=outcome.next_node_id,
            )

        # 7. CONTINUE: config gate says "proceed to next structural node."
        if outcome.result.action.kind != RoutingKind.CONTINUE:
            raise OrchestrationInvariantError(
                f"Unhandled config gate routing kind {outcome.result.action.kind!r} "
                f"for token {current_token.token_id} at node '{node_id}'. "
                f"Expected CONTINUE when no sink_name, fork, or next_node_id is set."
            )
        return _GateContinue(updated_token=current_token, updated_sink=current_on_success_sink)

    def handle_gate_error_outcome(
        self,
        outcome: GateOutcome,
        current_token: TokenInfo,
        child_items: list[WorkItem],
        *,
        ctx: PluginContext,
    ) -> _GateTerminal:
        """Terminalize one gate-expression failure without aborting the run."""
        failure = outcome.error
        if failure is None:
            raise OrchestrationInvariantError("Gate error handling requires FailureInfo evidence")

        if outcome.discarded or (
            outcome.sink_name is not None and self._processor._group_bindings.is_error_routable_closer(outcome.sink_name)
        ):
            # Also covers rule 9 (spec §7, WS3 Task 9b, Ruling 50): on_error
            # naming this gate's own enclosing region's closer settles
            # EXACTLY as this branch — same terminal path, same reason,
            # same group_losses row — because spec §7 rule 9 requires the
            # explicit route to settle "exactly as the omitted-on_error
            # twin does". The DIVERT edge into the closer is a STRUCTURAL
            # AUDIT MARKER only (WS2 Task 11's build side, recorded
            # separately via record_routing_event) — the failing token
            # must NEVER arrive at the closer as a pseudo-member through
            # it; it terminalizes right here, exactly like a plain discard.
            error_hash = compute_error_hash(
                failure.message,
                exception_type=failure.exception_type,
            )
            self._processor._data_flow.record_token_outcome(
                member_token=ctx.require_member_token(),
                work_item=ctx.require_work_item(),
                ref=TokenRef(token_id=current_token.token_id, run_id=self._processor._run_id),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.GATE_ERROR_DISCARDED,
                error_hash=error_hash,
                group_losses=self._processor.member_loss_specs(current_token, "gate_error_discarded"),
            )
            with best_effort(
                "TokenCompleted telemetry after gate-error discard audit",
                run_id=self._processor._run_id,
                token_id=current_token.token_id,
                failure_type=failure.exception_type,
            ):
                self._processor._emit_token_completed(
                    current_token,
                    outcome=TerminalOutcome.FAILURE,
                    path=TerminalPath.GATE_ERROR_DISCARDED,
                )
            # Category token only (String(64) audit column, elspeth-74b795208f):
            # exception class names are plugin-defined and unbounded; the
            # failure detail is hashed onto the token outcome above.
            sibling_results = self._processor._settle_member_losses(
                current_token,
                "gate_error_discarded",
                child_items,
                committed_with_outcome=True,
            )
            current_result = RowResult(
                token=current_token,
                final_data=current_token.row_data,
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.GATE_ERROR_DISCARDED,
            )
            if sibling_results:
                return _GateTerminal(result=(current_result, *sibling_results))
            return _GateTerminal(result=current_result)

        error_sink = outcome.sink_name
        if error_sink is None:
            raise OrchestrationInvariantError("Gate DIVERT outcome requires a named error sink or discarded=True")

        # Category token only (String(64) audit column, elspeth-74b795208f);
        # the FailureInfo on the routed result carries the detail.
        sibling_results = self._processor._settle_member_losses(
            current_token,
            "gate_error_routed",
            child_items,
        )
        current_result = RowResult(
            token=current_token,
            final_data=current_token.row_data,
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.ON_ERROR_ROUTED,
            sink_name=error_sink,
            error=failure,
            pending_decision=outcome.pending_decision,
        )
        if sibling_results:
            return _GateTerminal(result=(current_result, *sibling_results))
        return _GateTerminal(result=current_result)

    def handle_gate_fork(
        self,
        outcome: GateOutcome,
        current_token: TokenInfo,
        node_id: NodeID,
        child_items: list[WorkItem],
    ) -> _GateTerminal:
        """Handle fork-to-paths routing: build child work items for each fork branch.

        Iterates child tokens from the gate outcome, resolves coalesce info for each
        branch, and appends continuation or terminal work items to child_items.

        Args:
            outcome: Config gate outcome containing child tokens and routing info.
            current_token: Parent token being forked.
            node_id: Current gate node ID for continuation work items.
            child_items: Mutable list — fork paths append child work items here.

        Returns:
            _GateTerminal with FORKED outcome for the parent token.
        """
        for child_token in outcome.child_tokens:
            name = child_token.branch_name
            branch = BranchName(name) if name else None
            coalesce_name = None
            row_union_name = None
            if branch and branch in self._processor._branch_to_coalesce:
                coalesce_name = self._processor._branch_to_coalesce[branch]
            elif branch and branch in self._processor._branch_to_row_union:
                row_union_name = self._processor._branch_to_row_union[branch]
            elif branch and branch in self._processor._branch_to_sink:
                child_items.append(self._processor._work_items.create(token=child_token, current_node_id=None))
                continue
            elif branch and branch in self._processor._unbound_branch_first_node:
                child_items.append(
                    self._processor._work_items.create(
                        token=child_token, current_node_id=self._processor._unbound_branch_first_node[branch]
                    )
                )
                continue

            child_items.append(
                self._processor._work_items.create_continuation(
                    token=child_token,
                    current_node_id=node_id,
                    coalesce_name=coalesce_name,
                    row_union_name=row_union_name,
                )
            )

        # NOTE: Parent FORKED outcome is now recorded atomically in fork_token()
        # to eliminate crash window between child creation and outcome recording.
        return _GateTerminal(
            result=RowResult(
                token=current_token,
                final_data=current_token.row_data,
                outcome=TerminalOutcome.TRANSIENT,
                path=TerminalPath.FORK_PARENT,
            )
        )

    def validate_barrier_ordering(
        self,
        token: TokenInfo,
        current_node_id: NodeID | None,
        barrier_node_id: NodeID | None,
        barrier_name: str | None,
        barrier_kind: str,
    ) -> None:
        """Reject work items that start downstream of their configured barrier.

        Barrier handling triggers only on exact node equality. A malformed work
        item starting past either barrier would therefore skip it silently.

        Raises:
            OrchestrationInvariantError: If the token starts downstream of its barrier.
        """
        if (
            barrier_node_id is not None
            and current_node_id is not None
            and barrier_name is not None
            and current_node_id != barrier_node_id
            and current_node_id in self._processor._node_step_map
            and barrier_node_id in self._processor._node_step_map
        ):
            current_step = self._processor._node_step_map[current_node_id]
            barrier_step = self._processor._node_step_map[barrier_node_id]
            if current_step > barrier_step:
                raise OrchestrationInvariantError(
                    f"Token {token.token_id} started at node '{current_node_id}' (step {current_step}), "
                    f"which is downstream of {barrier_kind} '{barrier_name}' (step {barrier_step}). "
                    f"Work items with {barrier_kind} metadata must start at or before the barrier."
                )

    def handle_terminal_token(
        self,
        current_token: TokenInfo,
        current_on_success_sink: str,
    ) -> RowResult:
        """Handle a token that has traversed all nodes: resolve final sink, return result.

        Determines the effective sink from:
        1. branch_to_sink mapping (for fork branches routing directly to sinks)
        2. last_on_success_sink (inherited from transforms or source)

        If the token has a branch_name that maps to a direct sink via _branch_to_sink,
        that takes precedence. Otherwise, the accumulated on_success sink is used.

        Raises:
            OrchestrationInvariantError: If no effective sink can be determined (indicates
                a DAG construction or on_success configuration bug).

        Returns:
            RowResult with COMPLETED outcome and resolved sink_name.
        """
        # Determine sink name from explicit routing maps. Fork children
        # targeting direct sinks are resolved via _branch_to_sink (built from
        # DAG COPY edges at construction time). Non-fork tokens use the last
        # transform's on_success or the source's on_success.
        effective_sink = current_on_success_sink
        if current_token.branch_name is not None:
            branch = BranchName(current_token.branch_name)
            if branch in self._processor._branch_to_sink:
                effective_sink = self._processor._branch_to_sink[branch]

        if not effective_sink or not effective_sink.strip():
            raise OrchestrationInvariantError(
                f"No effective sink for token {current_token.token_id}: "
                f"last_on_success_sink={current_on_success_sink!r}, "
                f"branch_name={current_token.branch_name!r}. "
                f"This indicates a DAG construction or on_success configuration bug."
            )

        return RowResult(
            token=current_token,
            final_data=current_token.row_data,
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name=effective_sink,
        )

    def process_single_token(
        self,
        token: TokenInfo,
        ctx: PluginContext,
        current_node_id: NodeID | None,
        coalesce_node_id: NodeID | None = None,
        coalesce_name: CoalesceName | None = None,
        on_success_sink: str | None = None,
        row_union_node_id: NodeID | None = None,
        row_union_name: RowUnionName | None = None,
        collector_name: CollectorName | None = None,
        *,
        attempt_offset: int,
    ) -> tuple[RowResult | tuple[RowResult, ...] | None, list[WorkItem]]:
        """Process a single token through processing nodes starting at node_id.

        Args:
            token: Token to process; token.resume_attempt_offset and
                token.resume_checkpoint_id carry the resume state for this token
                and propagate automatically through all node_state writes.
            ctx: Plugin context
            current_node_id: Node ID to start processing from. None is valid only
                for terminal work items that already have explicit sink context
                (inherited on_success_sink or branch_to_sink mapping).
            coalesce_node_id: Node ID at which fork children should coalesce
            coalesce_name: Name of the coalesce point for merging
            row_union_node_id: Node ID for the pending row union
            row_union_name: Name of the pending row union
            collector_name: Name of the collector for a bound expansion
            on_success_sink: Inherited sink from parent (e.g. terminal deagg parent's on_success)
            attempt_offset: Starting audit attempt offset for lease-recovered work

        Returns:
            The outcome and child work items. Settling sibling losses can return
            a tuple of outcomes. A journal-held token can return no outcome.
        """
        current_token = token
        # MUTATION CONTRACT: child_items is passed by reference to _handle_transform_node(),
        # _handle_gate_node() and _settle_member_losses().
        # These methods append child WorkItems (fork paths, deaggregation, coalesce merges)
        # directly into this list. The caller returns child_items alongside the RowResult.
        # Do NOT replace with return-value-based patterns without updating all call sites.
        child_items: list[WorkItem] = []

        # current_node_id=None skips traversal loop entirely, so only allow it
        # when sink routing is explicit (inherited sink or branch->sink map).
        if current_node_id is None:
            has_branch_sink = (
                current_token.branch_name is not None and BranchName(current_token.branch_name) in self._processor._branch_to_sink
            )
            if on_success_sink is None and not has_branch_sink:
                raise OrchestrationInvariantError(
                    f"Token {token.token_id} has current_node_id=None without explicit terminal sink context. "
                    "Expected inherited on_success_sink or branch_to_sink mapping."
                )

        last_on_success_sink: str = on_success_sink if on_success_sink is not None else self._processor._source_on_success
        if coalesce_name is not None and current_node_id is not None:
            coalesce_node_id_for_name = self._processor._coalesce_node_ids[coalesce_name]
            if coalesce_node_id_for_name == current_node_id and self._processor._nav.resolve_next_node(current_node_id) is None:
                last_on_success_sink = self._processor._nav.resolve_coalesce_sink(
                    coalesce_name,
                    context=f"start of token processing for token '{token.token_id}'",
                )

        collector_node_id = self._processor._collector_node_for_cursor(collector_name) if collector_name is not None else None
        for barrier_node_id, barrier_name, barrier_kind in (
            (coalesce_node_id, coalesce_name, "coalesce"),
            (row_union_node_id, row_union_name, "row_union"),
            (collector_node_id, collector_name, "collector"),
        ):
            self.validate_barrier_ordering(token, current_node_id, barrier_node_id, barrier_name, barrier_kind)

        node_id: NodeID | None = current_node_id
        max_inner_iterations = len(self._processor._node_to_next) + 1
        inner_iterations = 0
        # A transform-local zero attempts is insufficient: an earlier gate or
        # transform in this claim may already have produced effects. Only the
        # first executable node (a gate or an ordinary transform) may preserve
        # the original claim as unstarted. Structural traversal and lease
        # checks do not revoke it. Once a gate or transform has run, a stop
        # before a later transform is a cancel after partial work.
        claim_progress = ClaimProgress.UNSTARTED if ctx.work_item is not None else ClaimProgress.UNCLAIMED
        while node_id is not None:
            inner_iterations += 1
            if inner_iterations > max_inner_iterations:
                raise OrchestrationInvariantError(
                    f"Inner traversal exceeded {max_inner_iterations} iterations for token "
                    f"{token.token_id}. Possible cycle in node_to_next map."
                )
            # Refresh active scheduler lease (archived issue elspeth-ddde8144b6).
            # No-op when no claim is active. Raises SchedulerLeaseLostError
            # when the lease was reaped by a peer — propagates up to
            # ``_drain_scheduler_claims`` which catches it specifically and
            # abandons this iteration cleanly.
            self._processor._heartbeat_active_claim()
            handled, result = self._processor._maybe_coalesce_token(
                current_token,
                current_node_id=node_id,
                coalesce_node_id=coalesce_node_id,
                coalesce_name=coalesce_name,
            )
            if handled:
                return (result, child_items)

            handled, result = self._processor._maybe_row_union_token(
                current_token,
                current_node_id=node_id,
                row_union_node_id=row_union_node_id,
                row_union_name=row_union_name,
            )
            if handled:
                return (result, child_items)

            handled, result = self._processor._maybe_collector_token(
                current_token,
                current_node_id=node_id,
                collector_name=collector_name,
            )
            if handled:
                return (result, child_items)

            next_node_id = self._processor._nav.resolve_next_node(node_id)
            plugin = self._processor._nav.resolve_plugin_for_node(node_id)
            if plugin is None:
                # Non-processing structural nodes (e.g. coalesce) are traversed but not executed.
                node_id = next_node_id
                continue

            # Nominal (negative) dispatch — elspeth-8783933d99, ADR-032
            # addendum. node_to_plugin is closed by construction (graph_wiring
            # builds it from config.transforms + config.gates and raises on
            # anything else), so "not a GateSettings" IS the transform arm.
            # TransformProtocol conformance is deliberately NOT measured here:
            # widening the runtime_checkable protocol silently de-classified
            # every implementation missing the new member and the dispatch
            # raise fired mid-traversal (ef5e6e593).
            if isinstance(plugin, GateSettings):
                if claim_progress is ClaimProgress.UNSTARTED and shutdown_requested(ctx.shutdown_event):
                    # Nothing in this claim has run: leave it undecided
                    # rather than evaluate the gate and then refuse the
                    # transform behind it as an attempted failure.
                    raise UnstartedWorkInterrupted
                claim_progress = ClaimProgress.STARTED
                # NOTE: child_items is mutated inside (fork paths, coalesce notifications).
                gate_outcome = self.handle_gate_node(
                    plugin,
                    current_token,
                    ctx,
                    node_id,
                    child_items,
                    coalesce_node_id,
                    coalesce_name,
                    last_on_success_sink,
                    row_union_node_id,
                    row_union_name,
                    attempt_offset=attempt_offset,
                )
                if isinstance(gate_outcome, _GateTerminal):
                    return gate_outcome.result, child_items
                current_token = gate_outcome.updated_token
                last_on_success_sink = gate_outcome.updated_sink
                if gate_outcome.next_node_id is not None:
                    node_id = gate_outcome.next_node_id
                    continue
            else:
                # Complementary arm: ``node_to_plugin`` is closed by
                # construction, so "not a GateSettings" IS the transform.
                # No third arm exists to guard — a `not isinstance(...)`
                # re-test here would still admit any future third kind
                # into this branch, so it guarded nothing.
                row_transform = plugin
                # Check if this is a batch-aware transform at an aggregation node
                transform_node_id = row_transform.node_id
                if (
                    row_transform.is_batch_aware
                    and transform_node_id is not None
                    and transform_node_id in self._processor._aggregation_settings
                ):
                    # Use engine buffering for aggregation
                    return self._processor._process_batch_aggregation_node(
                        transform=row_transform,
                        current_token=current_token,
                        child_items=child_items,
                    )

                # ADR-030 §B (slice 5, follower aggregation barrier hand-off):
                # a follower has no AggregationSettings (trigger evaluation is
                # leader-only per §B.2).  If this batch-aware transform sits at
                # a known aggregation node, the follower must NOT execute it
                # row-wise — doing so produces wrong aggregate output and
                # bypasses the leader's barrier.  The arrival is recorded, then
                # (None, []) sends _drain_scheduler_claims to its ``result is
                # None and not child_items`` arm, which marks the row BLOCKED
                # under the aggregation barrier key with the token as it
                # arrived here. The leader's next journal-intake adopts that
                # row and runs trigger evaluation.
                if (
                    row_transform.is_batch_aware
                    and transform_node_id is not None
                    and transform_node_id in self._processor._follower_barrier_node_ids
                ):
                    logger.debug(
                        "follower: aggregation barrier hold for token %r at node %r — marking blocked; leader adopts via journal-intake",
                        current_token.token_id,
                        transform_node_id,
                    )
                    self._processor._record_barrier_arrival(current_token, barrier_key=str(transform_node_id))
                    return None, child_items

                # NOTE: child_items is mutated inside (deagg appends, coalesce notifications).
                transform_outcome = self.handle_transform_node(
                    row_transform,
                    current_token,
                    ctx,
                    node_id,
                    child_items,
                    coalesce_name,
                    last_on_success_sink,
                    attempt_offset=attempt_offset,
                    row_union_name=row_union_name,
                    claim_progress=claim_progress,
                )
                claim_progress = ClaimProgress.STARTED
                if isinstance(transform_outcome, _TransformTerminal):
                    return transform_outcome.result, child_items
                current_token = transform_outcome.updated_token
                last_on_success_sink = transform_outcome.updated_sink

            node_id = next_node_id

        result = self.handle_terminal_token(current_token, last_on_success_sink)
        return result, child_items
