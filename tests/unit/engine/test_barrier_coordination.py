"""BarrierIntakeCoordinator boundary tests (elspeth-e76a186916).

Barrier adoption used to be choreography spread across RowProcessor,
the scheduler repository, and the aggregation/coalesce executors, with the
crash-window ordering (open batch -> fenced adopt -> feed memory -> evaluate
trigger) preserved only by caller convention and docstring prose. The
coordinator owns that ordered sequence behind one intake contract that
returns typed dispositions.

These tests pin the boundary with hand-rolled recording fakes:

* the disposition taxonomy (held / terminal / pending-sink /
  ready-continuation / flush-fired);
* the ordering invariants — batch membership opens BEFORE the fenced
  adoption, executor memory is fed ONLY on the adopted=True arm, and the
  aggregation trigger is evaluated from the same intake step as the
  triggering arrival's adoption;
* fail-closed on orphan barrier keys.

Behavioral (repository-backed) coverage lives in
tests/unit/engine/test_adr030_slice3_intake.py and
tests/integration/pipeline/test_barrier_intake_dispositions.py — this file
is the coordinator-level contract net.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from elspeth.contracts import TokenInfo, TransformProtocol
from elspeth.contracts.barrier_scalars import BarrierScalars, CoalescePendingScalars
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import FrameKind, NodeStateStatus, TerminalOutcome, TerminalPath, TriggerType
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError
from elspeth.contracts.group_binding_view import GroupBindingView
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.results import RowResult, failed_barrier_group_results
from elspeth.contracts.scheduler import GroupLossSpec, TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.types import CoalesceName, NodeID, RowUnionName
from elspeth.core.config import GateSettings, RowUnionSettings
from elspeth.core.dag.group_bindings import CloserKind, GroupBinding, GroupBindingRegistry
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.core.landscape.scheduler import BarrierRestoreReadModel
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository, token_from_journal_item
from elspeth.engine.barrier_coordination import (
    BarrierIntakeCoordinator,
    BarrierIntakeDispositionKind,
    BarrierJournalRestoreContext,
    BarrierRecoveryCoordinator,
    _LiveBarrierHold,
)
from elspeth.engine.clock import MockClock
from elspeth.engine.coalesce_executor import CoalesceExecutor, CoalesceOutcome
from elspeth.engine.row_union_executor import RowUnionExecutor, RowUnionOutcome
from elspeth.engine.work_items import WorkItem, WorkItemFactory
from tests.fixtures.group_bindings import collector_binding

_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)
_NOW = datetime(2026, 7, 3, 12, 0, 0, tzinfo=UTC)
# The coordinator's MockClock starts at 100.0; a live hold's witness is the
# monotonic reading the accept path took when the arrival was stashed.
_LIVE_ARRIVAL_MONOTONIC = 100.0
_AGG_NODE = NodeID("agg-node")
_COALESCE = CoalesceName("merge")
_INTAKE_LEADER = CoordinationToken(run_id="run-1", worker_id="leader-1", leader_epoch=1)


def _payload() -> str:
    return TokenSchedulerRepository.serialize_row_payload(PipelineRow({"id": 1}, _CONTRACT))


def _token(token_id: str = "tok-1", row_id: str = "row-1", *, lineage_path: tuple[LineageFrame, ...] = ()) -> TokenInfo:
    return TokenInfo(row_id=row_id, token_id=token_id, row_data=PipelineRow({"id": 1}, _CONTRACT), lineage_path=lineage_path)


def _branch_token(token_id: str = "tok-1", *, branch: str = "a") -> TokenInfo:
    """A token held at a coalesce barrier carries its branch's FORK frame —
    the group the settle seam and the FAIL-verdict park key on (META-38:
    found by search, handed in by the caller)."""
    return _token(token_id, lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-barrier-coordination-test", member_key=branch),))


def _blocked_row(
    *,
    barrier_key: str,
    token_id: str = "tok-1",
    row_id: str = "row-1",
    branch_name: str | None = None,
    fork_group_id: str = "fg-barrier-coordination-test",
    adopted_epoch: int | None = None,
    blocked_at: datetime | None = _NOW,
) -> TokenWorkItem:
    lineage_path = () if branch_name is None else (LineageFrame(kind=FrameKind.FORK, group_id=fork_group_id, member_key=branch_name),)
    return TokenWorkItem(
        work_item_id=f"wi-{token_id}",
        run_id="run-1",
        token_id=token_id,
        row_id=row_id,
        node_id=str(_AGG_NODE),
        step_index=1,
        ingest_sequence=1,
        row_payload_json=_payload(),
        status=TokenWorkStatus.BLOCKED,
        attempt=1,
        available_at=_NOW,
        created_at=_NOW,
        updated_at=_NOW,
        barrier_key=barrier_key,
        barrier_blocked_at=blocked_at,
        barrier_adopted_epoch=adopted_epoch,
        lineage_path=lineage_path,
        coalesce_name=barrier_key if barrier_key == str(_COALESCE) else None,
        row_union_name=barrier_key if barrier_key == "variant_union" else None,
    )


def _collector_blocked_row(token_id: str, group_id: str, *, adopted_epoch: int = 1) -> TokenWorkItem:
    from elspeth.core.landscape.scheduler.work_items import collector_barrier_key

    return replace(
        _blocked_row(barrier_key=collector_barrier_key("stitch", group_id), token_id=token_id, adopted_epoch=adopted_epoch),
        collector_name="stitch",
        lineage_path=(LineageFrame(kind=FrameKind.EXPAND, group_id=group_id, member_key=token_id),),
    )


class RecordingScheduler:
    """Scheduler fake recording the fenced-verb call sequence."""

    def __init__(self, *, pending: list[TokenWorkItem], adopted: bool = True, losses: list[SimpleNamespace] | None = None) -> None:
        self.pending = pending
        self.adopted = adopted
        self.losses = losses or []
        self.calls: list[str] = []
        self.release_contexts: list[dict[str, object]] = []

    def list_pending_blocked_barrier_items(self, *, run_id: str) -> list[TokenWorkItem]:
        self.calls.append("list_pending")
        return list(self.pending)

    def adopt_blocked_barrier_item(self, **kwargs: object) -> SimpleNamespace:
        self.calls.append("adopt")
        return SimpleNamespace(adopted=self.adopted)

    def mark_blocked_barrier_terminal(self, *, token_ids, release_context=None, **kwargs: object) -> int:
        self.calls.append("release")
        if release_context is not None:
            self.release_contexts.append(dict(release_context))
        return len(tuple(token_ids))

    def list_unadopted_group_losses(
        self, *, run_id: str, verify_lineage: bool = False, bindings: GroupBindingView | None = None
    ) -> list[object]:
        return list(self.losses)

    def adopt_group_losses(self, **kwargs: object) -> None:
        self.calls.append("adopt_losses")

    def database_now(self) -> datetime:
        """The Landscape database clock the engine measures hold ages against (ADR-047): the fake's stamp instant."""
        return _NOW

    def list_group_losses(
        self, *, run_id: str, closer_names: frozenset[str], group_id: str, verify_lineage: bool, frame_kind: FrameKind
    ) -> list[SimpleNamespace]:
        return [loss for loss in self.losses if loss.closer_name in closer_names and loss.group_id == group_id]


class RecordingAggregationExecutor:
    def __init__(self, *, should_flush: bool = False) -> None:
        self.should_flush = should_flush
        self.calls: list[str] = []
        self.accepted: list[TokenInfo] = []
        self.accept_times: list[float] = []

    def open_batch_membership(self, node_id: NodeID, *, coordination_token: CoordinationToken) -> tuple[str, int]:
        assert coordination_token is _INTAKE_LEADER
        self.calls.append("open_batch")
        return ("batch-1", 0)

    def accept_adopted_row(self, node_id: NodeID, token: TokenInfo, *, accept_time: float) -> None:
        self.calls.append("accept")
        self.accepted.append(token)
        self.accept_times.append(accept_time)

    def check_flush_status(self, node_id: NodeID) -> tuple[bool, TriggerType | None]:
        self.calls.append("check_flush")
        return (self.should_flush, TriggerType.COUNT if self.should_flush else None)


class RecordingCoalesceExecutor:
    def __init__(self, outcome: CoalesceOutcome) -> None:
        self.outcome = outcome
        self.accepted: list[str] = []
        self.arrival_times: list[float] = []

    def accept(
        self,
        *,
        token: TokenInfo,
        coalesce_name: str,
        arrival_time: float,
        coordination_token: CoordinationToken,
    ) -> CoalesceOutcome:
        assert coordination_token is _INTAKE_LEADER
        self.accepted.append(token.token_id)
        self.arrival_times.append(arrival_time)
        return self.outcome

    def has_recorded_branch_loss(self, coalesce_name: str, fork_group_id: str, branch_name: str) -> bool:
        return True

    def notify_branch_lost(self, **kwargs: object) -> CoalesceOutcome | None:
        return None

    def closed_by_failure(self, coalesce_name: str, fork_group_id: str) -> bool:
        return False


class RecordingRowUnionExecutor:
    def __init__(self, outcome: RowUnionOutcome | None, *, accept_outcome: RowUnionOutcome | None = None) -> None:
        self.outcome = outcome
        self.accept_outcome = accept_outcome
        self.notifications: list[dict[str, object]] = []

    def accept(
        self,
        *,
        token: TokenInfo,
        row_union_name: str,
        arrival_time: float,
        coordination_token: CoordinationToken,
    ) -> RowUnionOutcome:
        assert self.accept_outcome is not None, "test did not configure an accept outcome"
        return self.accept_outcome

    def has_recorded_branch_loss(self, row_union_name: str, fork_group_id: str, branch_name: str) -> bool:
        return False

    def notify_branch_lost(self, **kwargs: object) -> RowUnionOutcome | None:
        self.notifications.append(dict(kwargs))
        return self.outcome


_DEFAULT_NEXT_NODE = NodeID("after-merge")


class FakeNav:
    def __init__(self, *, next_node: NodeID | None = _DEFAULT_NEXT_NODE, transform: object | None = None) -> None:
        self.next_node = next_node
        self.transform = transform

    def resolve_plugin_for_node(self, node_id: NodeID) -> object | None:
        return self.transform

    def resolve_next_node(self, node_id: NodeID) -> NodeID | None:
        return self.next_node

    def resolve_coalesce_node(self, coalesce_name: CoalesceName) -> NodeID:
        assert coalesce_name == _COALESCE
        return NodeID("coalesce-node")


def _batch_aware_transform() -> Mock:
    """Specced protocol mock — satisfies the runtime TransformProtocol check."""
    transform = Mock(spec=TransformProtocol)
    transform.is_batch_aware = True
    return transform


def _make_coordinator(
    *,
    scheduler: RecordingScheduler,
    aggregation_executor: RecordingAggregationExecutor | None = None,
    coalesce_executor: RecordingCoalesceExecutor | None = None,
    coalesce_branches: tuple[str, ...] = ("a", "b"),
    coalesce_policy: str = "require_all",
    row_union_executor: RecordingRowUnionExecutor | None = None,
    row_union_branches: tuple[str, ...] = ("control", "treatment"),
    collector_executor: object | None = None,
    nav: FakeNav | None = None,
    live_holds: dict[str, _LiveBarrierHold] | None = None,
    flush_calls: list[tuple[NodeID, TriggerType]] | None = None,
    fire_calls: list[dict[str, object]] | None = None,
    record_group_member_terminals_calls: list[dict[str, object]] | None = None,
    settle_failed_coalesce_group_calls: list[dict[str, object]] | None = None,
    take_pending_group_losses_result: tuple[GroupLossSpec, ...] = (),
    take_pending_group_losses_calls: list[int] | None = None,
    resume_checkpoint_id: str | None = None,
) -> BarrierIntakeCoordinator:
    from elspeth.contracts.types import CollectorName

    def _flush_batch(node_id: NodeID, transform: object, ctx: object, trigger_type: TriggerType):
        if flush_calls is not None:
            flush_calls.append((node_id, trigger_type))
        flush_token = _token(token_id="tok-flush", row_id="row-flush")
        result = RowResult(
            token=flush_token,
            final_data=flush_token.row_data,
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="default",
        )
        return (result,), [WorkItem(token=flush_token, current_node_id=NodeID("after-merge"))]

    def _complete_coalesce_fire(**kwargs: object) -> None:
        if fire_calls is not None:
            fire_calls.append(dict(kwargs))

    def _record_group_member_terminals(
        consumed_tokens: tuple[TokenInfo, ...],
        *,
        group_id: str,
        failure_reason: str,
        child_items: list[WorkItem],
        group_failed: bool,
    ) -> list[RowResult]:
        if record_group_member_terminals_calls is not None:
            record_group_member_terminals_calls.append(
                {
                    "consumed_tokens": consumed_tokens,
                    "group_id": group_id,
                    "failure_reason": failure_reason,
                    "child_items": child_items,
                    "group_failed": group_failed,
                }
            )
        return []

    def _settle_failed_coalesce_group(
        consumed_tokens: tuple[TokenInfo, ...],
        *,
        coalesce_name: CoalesceName,
        group_id: str,
        failure_reason: str,
        child_items: list[WorkItem],
        losses_ride_claim: bool,
        resume_recorded_terminals: bool = False,
    ) -> list[RowResult]:
        if settle_failed_coalesce_group_calls is not None:
            settle_failed_coalesce_group_calls.append(
                {
                    "consumed_tokens": consumed_tokens,
                    "coalesce_name": coalesce_name,
                    "group_id": group_id,
                    "failure_reason": failure_reason,
                    "losses_ride_claim": losses_ride_claim,
                }
            )
        return list(failed_barrier_group_results(consumed_tokens, exception_type="CoalesceFailure", failure_reason=failure_reason))

    def _take_pending_group_losses() -> tuple[GroupLossSpec, ...]:
        if take_pending_group_losses_calls is not None:
            take_pending_group_losses_calls.append(1)
        return take_pending_group_losses_result

    def _terminal_coalesce_row_result(token: TokenInfo, coalesce_name: CoalesceName, *, join_group_id: str, context: str) -> RowResult:
        return RowResult(
            token=token,
            final_data=token.row_data,
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.COALESCED,
            sink_name="merged_sink",
            join_group_id=join_group_id,
        )

    resolved_nav = nav or FakeNav(transform=_batch_aware_transform())
    # row_id_for_token (spec §5/§6.2 transitional resolution): every fixture
    # in this module shares row_id="row-1" by default, so a constant
    # resolver matches the existing single-row scenarios.
    restore_reads = SimpleNamespace(
        get_max_node_state_attempts=lambda run_id, token_ids: {},
        row_id_for_token=lambda run_id, token_id: "row-1",
    )
    bindings: list[GroupBinding] = []
    if coalesce_executor is not None:
        bindings.append(
            GroupBinding(
                kind=FrameKind.FORK,
                opener_node_id=NodeID("gate::coalesce_fork"),
                opener_name="coalesce_fork",
                closer_node_id=NodeID("coalesce-node"),
                closer_name=_COALESCE,
                closer_kind=CloserKind.COALESCE,
                member_roster=coalesce_branches,
                policy=coalesce_policy,
            )
        )
    if row_union_executor is not None:
        bindings.append(
            GroupBinding(
                kind=FrameKind.FORK,
                opener_node_id=NodeID("gate::variant_fork"),
                opener_name="variant_fork",
                closer_node_id=NodeID("row_union::variant_union"),
                closer_name="variant_union",
                closer_kind=CloserKind.ROW_UNION,
                member_roster=row_union_branches,
                policy="require_all",
            )
        )
    if collector_executor is not None:
        bindings.append(
            collector_binding(
                opener_node_id=NodeID("explode"), closer_node_id=NodeID("collector::stitch"), closer_name="stitch", policy="best_effort"
            )
        )
    return BarrierIntakeCoordinator(
        run_id="run-1",
        scheduler=scheduler,
        # These disposition doubles capture terminal writes without persisting them.
        data_flow=SimpleNamespace(record_token_outcome_leader=lambda **kwargs: None, get_token_outcome=lambda token_id: None),
        execution=SimpleNamespace(resolve_group_member_token=lambda *, run_id, kind, group_id, member_key: f"tok-{member_key}"),
        barrier_restore_reads=restore_reads,
        aggregation_executor=aggregation_executor or RecordingAggregationExecutor(),
        coalesce_executor=coalesce_executor,
        nav=resolved_nav,
        work_items=WorkItemFactory(resolved_nav),
        clock=MockClock(start=100.0),
        aggregation_settings={_AGG_NODE: object()} if aggregation_executor is not None else {},
        coalesce_node_ids={_COALESCE: NodeID("coalesce-node")} if coalesce_executor is not None else {},
        coordination_token=_INTAKE_LEADER,
        scheduler_lease_owner="leader-1",
        live_barrier_holds=live_holds if live_holds is not None else {},
        resume_checkpoint_id=resume_checkpoint_id,
        flush_batch=_flush_batch,
        complete_coalesce_fire=_complete_coalesce_fire,
        merged_continuation_cursor=lambda token, name: (name if token.branch_name is None else None, None, None),
        terminal_coalesce_row_result=_terminal_coalesce_row_result,
        emit_token_completed=lambda token, *, outcome, path, sink_name=None: None,
        settle_failed_coalesce_group=_settle_failed_coalesce_group,
        record_group_member_terminals=_record_group_member_terminals,
        take_pending_group_losses=_take_pending_group_losses,
        group_bindings=GroupBindingRegistry(bindings=tuple(bindings)),
        row_union_executor=row_union_executor,
        row_union_node_ids=({RowUnionName("variant_union"): NodeID("row_union::variant_union")} if row_union_executor is not None else {}),
        complete_row_union_fire=lambda **kwargs: None,
        released_row_union_items=lambda **kwargs: (),
        collector_executor=collector_executor,
        collector_node_ids=({CollectorName("stitch"): NodeID("collector::stitch")} if collector_executor is not None else {}),
    )


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(shutdown_event=None)


class TestAggregationIntakeOrdering:
    def test_held_arrival_opens_batch_before_adopt_and_accepts_after(self) -> None:
        row = _blocked_row(barrier_key=str(_AGG_NODE))
        # Share ONE call log between the scheduler and executor fakes so the
        # cross-object ordering (the invariant this ticket moves behind the
        # coordinator boundary) is directly assertable.
        combined: list[str] = []
        scheduler = RecordingScheduler(pending=[row])
        scheduler.calls = combined
        agg = RecordingAggregationExecutor(should_flush=False)
        agg.calls = combined
        holds = {row.token_id: _LiveBarrierHold(token=_token(), barrier_key=str(_AGG_NODE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)}
        coordinator = _make_coordinator(scheduler=scheduler, aggregation_executor=agg, live_holds=holds)

        outcome = coordinator.run_intake_pass(_ctx())

        assert [d.kind for d in outcome.dispositions] == [BarrierIntakeDispositionKind.HELD]
        [arrival] = outcome.results
        assert (arrival.token.token_id, arrival.outcome, arrival.path) == (row.token_id, None, TerminalPath.BUFFERED)
        assert outcome.child_items == []
        # Ordering by construction: open batch -> fenced adopt -> feed memory
        # -> trigger evaluation, all within one intake step.
        assert combined.index("open_batch") < combined.index("adopt") < combined.index("accept") < combined.index("check_flush")

    def test_idempotent_skip_arm_does_not_feed_memory(self) -> None:
        row = _blocked_row(barrier_key=str(_AGG_NODE))
        scheduler = RecordingScheduler(pending=[row], adopted=False)
        agg = RecordingAggregationExecutor()
        coordinator = _make_coordinator(scheduler=scheduler, aggregation_executor=agg)

        outcome = coordinator.run_intake_pass(_ctx())

        assert outcome.dispositions == ()
        assert "accept" not in agg.calls
        assert "check_flush" not in agg.calls

    def test_count_trigger_fires_flush_in_same_intake_step(self) -> None:
        row = _blocked_row(barrier_key=str(_AGG_NODE))
        scheduler = RecordingScheduler(pending=[row])
        agg = RecordingAggregationExecutor(should_flush=True)
        holds = {row.token_id: _LiveBarrierHold(token=_token(), barrier_key=str(_AGG_NODE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)}
        flush_calls: list[tuple[NodeID, TriggerType]] = []
        coordinator = _make_coordinator(
            scheduler=scheduler,
            aggregation_executor=agg,
            live_holds=holds,
            flush_calls=flush_calls,
        )

        outcome = coordinator.run_intake_pass(_ctx())

        assert [d.kind for d in outcome.dispositions] == [BarrierIntakeDispositionKind.FLUSH_FIRED]
        assert flush_calls == [(_AGG_NODE, TriggerType.COUNT)]
        assert [(r.token.token_id, r.outcome, r.path) for r in outcome.results] == [
            (row.token_id, None, TerminalPath.BUFFERED),
            ("tok-flush", TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW),
        ]
        assert len(outcome.child_items) == 1

    def _shared_log(self, *, should_flush: bool) -> tuple[RecordingScheduler, RecordingAggregationExecutor, list[str], dict]:
        row = _blocked_row(barrier_key=str(_AGG_NODE))
        combined: list[str] = []
        scheduler = RecordingScheduler(pending=[row])
        scheduler.calls = combined
        agg = RecordingAggregationExecutor(should_flush=should_flush)
        agg.calls = combined
        holds = {row.token_id: _LiveBarrierHold(token=_token(), barrier_key=str(_AGG_NODE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)}
        return scheduler, agg, combined, holds

    def test_fresh_pass_evaluates_a_satisfied_trigger_only_after_adopting_the_arrival(self) -> None:
        """Uninterrupted batch composition: the pending arrival joins the batch its trigger closes."""
        scheduler, agg, combined, holds = self._shared_log(should_flush=True)
        flush_calls: list[tuple[NodeID, TriggerType]] = []
        coordinator = _make_coordinator(scheduler=scheduler, aggregation_executor=agg, live_holds=holds, flush_calls=flush_calls)

        coordinator.run_intake_pass(_ctx())

        assert combined.count("check_flush") == 1
        assert combined.index("accept") < combined.index("check_flush")
        assert len(flush_calls) == 1

    def test_restored_pass_fires_a_satisfied_trigger_before_adopting_another_arrival(self) -> None:
        """A restored batch that already satisfies its trigger closes without the next arrival."""
        scheduler, agg, combined, holds = self._shared_log(should_flush=True)
        flush_calls: list[tuple[NodeID, TriggerType]] = []
        coordinator = _make_coordinator(
            scheduler=scheduler, aggregation_executor=agg, live_holds=holds, flush_calls=flush_calls, resume_checkpoint_id="ckpt-1"
        )

        coordinator.run_intake_pass(_ctx())

        assert combined.index("check_flush") < combined.index("open_batch")
        assert len(flush_calls) == 2
        evaluations = combined.count("check_flush")
        scheduler.pending = []
        coordinator.run_intake_pass(_ctx())
        assert combined.count("check_flush") == evaluations, "the restore observation is owed once, not on every pass"

    def test_fire_deferred_by_shutdown_runs_before_the_next_adoption(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A stop between adoption and fire leaves the fire owed; it then precedes the next arrival."""
        scheduler, agg, combined, holds = self._shared_log(should_flush=True)
        flush_calls: list[tuple[NodeID, TriggerType]] = []
        coordinator = _make_coordinator(scheduler=scheduler, aggregation_executor=agg, live_holds=holds, flush_calls=flush_calls)
        event = Event()
        ctx = SimpleNamespace(shutdown_event=event)
        accept = agg.accept_adopted_row

        def stop_after_accept(node_id: NodeID, token: TokenInfo, *, accept_time: float) -> None:
            accept(node_id, token, accept_time=accept_time)
            event.set()

        with monkeypatch.context() as stop_patch:
            stop_patch.setattr(agg, "accept_adopted_row", stop_after_accept)
            outcome = coordinator.run_intake_pass(ctx)
        assert [d.kind for d in outcome.dispositions] == [BarrierIntakeDispositionKind.HELD]
        assert flush_calls == []

        event.clear()
        del combined[:]
        outcome = coordinator.run_intake_pass(ctx)

        assert combined.index("check_flush") < combined.index("open_batch")
        assert outcome.dispositions[0].kind is BarrierIntakeDispositionKind.FLUSH_FIRED
        assert len(flush_calls) == 2


class TestIntakeArrivalInstant:
    """Which instant an adopted row is accepted at (ADR-047 with a live witness).

    A live arrival (this process stashed the hold) is accepted at the exact
    monotonic reading the accept path witnessed. Only a journal-only row —
    a leader takeover, no stash — takes the durable ``barrier_blocked_at``
    aged against the Landscape database clock and backdated onto the
    monotonic scale. The durable stamp is whole-second on SQLite, so a live
    arrival routed through it would be misordered around a second boundary.
    """

    def test_live_hold_is_accepted_at_its_witnessed_arrival_not_the_backdated_stamp(self) -> None:
        # The durable stamp is 30 s before the fake's database clock, so the
        # backdated instant would be 100.0 - 30 = 70.0; the witness says 99.25.
        row = _blocked_row(barrier_key=str(_AGG_NODE), blocked_at=_NOW - timedelta(seconds=30))
        scheduler = RecordingScheduler(pending=[row])
        agg = RecordingAggregationExecutor(should_flush=False)
        holds = {row.token_id: _LiveBarrierHold(token=_token(), barrier_key=str(_AGG_NODE), arrived_monotonic=99.25)}
        coordinator = _make_coordinator(scheduler=scheduler, aggregation_executor=agg, live_holds=holds)

        coordinator.run_intake_pass(_ctx())

        assert agg.accept_times == [99.25]
        assert holds == {}

    def test_journal_only_row_is_accepted_at_the_database_aged_stamp_backdated_onto_the_monotonic_scale(self) -> None:
        row = _blocked_row(barrier_key=str(_AGG_NODE), blocked_at=_NOW - timedelta(seconds=30))
        scheduler = RecordingScheduler(pending=[row])
        agg = RecordingAggregationExecutor(should_flush=False)
        coordinator = _make_coordinator(scheduler=scheduler, aggregation_executor=agg, live_holds={})

        coordinator.run_intake_pass(_ctx())

        # clock.monotonic() (100.0) minus (database_now - barrier_blocked_at) (30 s).
        assert agg.accept_times == [pytest.approx(70.0, rel=0, abs=1e-9)]

    def test_coalesce_live_hold_is_accepted_at_its_witnessed_arrival(self) -> None:
        row = _blocked_row(barrier_key=str(_COALESCE), blocked_at=_NOW - timedelta(seconds=30))
        scheduler = RecordingScheduler(pending=[row])
        coalesce = RecordingCoalesceExecutor(CoalesceOutcome(held=True))
        holds = {row.token_id: _LiveBarrierHold(token=_token(), barrier_key=str(_COALESCE), arrived_monotonic=99.25)}
        coordinator = _make_coordinator(scheduler=scheduler, coalesce_executor=coalesce, live_holds=holds)

        coordinator.run_intake_pass(_ctx())

        assert coalesce.arrival_times == [99.25]


class TestAggregationIntakeDispatch:
    """Nominal (negative) dispatch at the intake flush seam (elspeth-8783933d99).

    The flush guard must key on GateSettings nominally: a gate at the barrier
    node is its own defect, a non-batch-aware transform is a different one,
    and a transform-shaped plugin that fails TransformProtocol conformance is
    NEITHER — protocol membership is measured, not declared, and must not
    masquerade as "DAG/config inconsistency".
    """

    def _fired_row_setup(self) -> tuple[RecordingScheduler, RecordingAggregationExecutor, dict[str, _LiveBarrierHold]]:
        row = _blocked_row(barrier_key=str(_AGG_NODE))
        scheduler = RecordingScheduler(pending=[row])
        agg = RecordingAggregationExecutor(should_flush=True)
        holds = {row.token_id: _LiveBarrierHold(token=_token(), barrier_key=str(_AGG_NODE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)}
        return scheduler, agg, holds

    def test_gate_at_aggregation_node_raises_gate_specific_error(self) -> None:
        gate = GateSettings(
            name="not-a-transform", input="default", condition="True", on_error="discard", routes={"true": "default", "false": "default"}
        )
        scheduler, agg, holds = self._fired_row_setup()
        coordinator = _make_coordinator(
            scheduler=scheduler,
            aggregation_executor=agg,
            live_holds=holds,
            nav=FakeNav(transform=gate),
        )

        with pytest.raises(OrchestrationInvariantError, match="resolves to gate"):
            coordinator.run_intake_pass(_ctx())

    def test_non_batch_aware_transform_at_aggregation_node_raises(self) -> None:
        from tests.fixtures.nonconforming_transform import NonConformingTransform

        transform = NonConformingTransform(node_id=str(_AGG_NODE), is_batch_aware=False)
        scheduler, agg, holds = self._fired_row_setup()
        coordinator = _make_coordinator(
            scheduler=scheduler,
            aggregation_executor=agg,
            live_holds=holds,
            nav=FakeNav(transform=transform),
        )

        with pytest.raises(OrchestrationInvariantError, match="is not batch-aware"):
            coordinator.run_intake_pass(_ctx())

    def test_non_conforming_batch_aware_transform_flushes(self) -> None:
        """A batch-aware transform missing a TransformProtocol member still flushes."""
        from tests.fixtures.nonconforming_transform import NonConformingTransform

        transform = NonConformingTransform(node_id=str(_AGG_NODE), is_batch_aware=True)
        assert not isinstance(transform, TransformProtocol)  # precondition, not the pin
        scheduler, agg, holds = self._fired_row_setup()
        flush_calls: list[tuple[NodeID, TriggerType]] = []
        coordinator = _make_coordinator(
            scheduler=scheduler,
            aggregation_executor=agg,
            live_holds=holds,
            nav=FakeNav(transform=transform),
            flush_calls=flush_calls,
        )

        outcome = coordinator.run_intake_pass(_ctx())

        assert [d.kind for d in outcome.dispositions] == [BarrierIntakeDispositionKind.FLUSH_FIRED]
        assert flush_calls == [(_AGG_NODE, TriggerType.COUNT)]


class TestCoalesceIntakeTaxonomy:
    def test_held_arrival(self) -> None:
        row = _blocked_row(barrier_key=str(_COALESCE))
        scheduler = RecordingScheduler(pending=[row])
        coalesce = RecordingCoalesceExecutor(CoalesceOutcome(held=True))
        holds = {row.token_id: _LiveBarrierHold(token=_token(), barrier_key=str(_COALESCE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)}
        coordinator = _make_coordinator(scheduler=scheduler, coalesce_executor=coalesce, live_holds=holds)

        outcome = coordinator.run_intake_pass(_ctx())

        assert [d.kind for d in outcome.dispositions] == [BarrierIntakeDispositionKind.HELD]
        assert coalesce.accepted == [row.token_id]

    def test_late_arrival_releases_row_and_returns_terminal(self) -> None:
        row = _blocked_row(barrier_key=str(_COALESCE))
        scheduler = RecordingScheduler(pending=[row])
        coalesce = RecordingCoalesceExecutor(
            CoalesceOutcome(
                held=False,
                failure_reason="late_arrival_after_merge",
                late_arrival=True,
            )
        )
        holds = {
            row.token_id: _LiveBarrierHold(token=_branch_token(), barrier_key=str(_COALESCE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)
        }
        coordinator = _make_coordinator(scheduler=scheduler, coalesce_executor=coalesce, live_holds=holds)

        outcome = coordinator.run_intake_pass(_ctx())

        assert [d.kind for d in outcome.dispositions] == [BarrierIntakeDispositionKind.TERMINAL]
        assert len(outcome.results) == 1
        assert outcome.results[0].outcome is TerminalOutcome.FAILURE
        assert scheduler.release_contexts and scheduler.release_contexts[0]["late_arrival"] is True

    def test_late_arrival_without_a_reason_is_an_executor_contract_violation(self) -> None:
        """ADR-042: the two late-arrival flavors are not interchangeable, so the
        coordinator never defaults a missing reason — it fails closed before
        any release write."""
        row = _blocked_row(barrier_key=str(_COALESCE))
        scheduler = RecordingScheduler(pending=[row])
        coalesce = RecordingCoalesceExecutor(CoalesceOutcome(held=False, failure_reason=None, late_arrival=True))
        holds = {row.token_id: _LiveBarrierHold(token=_token(), barrier_key=str(_COALESCE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)}
        coordinator = _make_coordinator(scheduler=scheduler, coalesce_executor=coalesce, live_holds=holds)

        with pytest.raises(OrchestrationInvariantError, match="no failure_reason"):
            coordinator.run_intake_pass(_ctx())
        assert scheduler.release_contexts == []

    def test_late_arrival_first_failure_evidence_counts_the_failed_barrier(self) -> None:
        """A straggler into a group that failed with ZERO arrived members is
        the group's first FAILED barrier state — the audit derive's unit — so
        its result carries the group's one ``counts_failed_barrier``."""
        row = _blocked_row(barrier_key=str(_COALESCE))
        scheduler = RecordingScheduler(pending=[row])
        coalesce = RecordingCoalesceExecutor(
            CoalesceOutcome(held=False, failure_reason="scope_group_failed", late_arrival=True, first_failure_evidence=True)
        )
        holds = {
            row.token_id: _LiveBarrierHold(token=_branch_token(), barrier_key=str(_COALESCE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)
        }
        coordinator = _make_coordinator(scheduler=scheduler, coalesce_executor=coalesce, live_holds=holds)

        outcome = coordinator.run_intake_pass(_ctx())

        assert [result.counts_failed_barrier for result in outcome.results] == [True]

    def test_late_arrival_after_a_member_bearing_failure_is_not_counted_again(self) -> None:
        row = _blocked_row(barrier_key=str(_COALESCE))
        scheduler = RecordingScheduler(pending=[row])
        coalesce = RecordingCoalesceExecutor(CoalesceOutcome(held=False, failure_reason="scope_group_failed", late_arrival=True))
        holds = {
            row.token_id: _LiveBarrierHold(token=_branch_token(), barrier_key=str(_COALESCE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)
        }
        coordinator = _make_coordinator(scheduler=scheduler, coalesce_executor=coalesce, live_holds=holds)

        outcome = coordinator.run_intake_pass(_ctx())

        assert [result.counts_failed_barrier for result in outcome.results] == [False]

    def test_arrival_completed_group_failure_surfaces_every_consumed_token(self) -> None:
        """An arrival that completes a group FAILURE (e.g. select_branch_not_arrived
        under quorum) surfaces one result per consumed token — the arriving
        token AND each held sibling — through the one failed-group seam, never
        the arriving token alone (the live rows_failed would then undercount
        the audit derive and the run would end on a counter mismatch)."""
        row = _blocked_row(barrier_key=str(_COALESCE))
        scheduler = RecordingScheduler(pending=[row])
        arriving = _branch_token("tok-1", branch="b")
        sibling = _branch_token("tok-sibling", branch="c")
        coalesce = RecordingCoalesceExecutor(
            CoalesceOutcome(held=False, failure_reason="select_branch_not_arrived", consumed_tokens=(arriving, sibling))
        )
        holds = {row.token_id: _LiveBarrierHold(token=arriving, barrier_key=str(_COALESCE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)}
        settle_calls: list[dict[str, object]] = []
        coordinator = _make_coordinator(
            scheduler=scheduler,
            coalesce_executor=coalesce,
            coalesce_branches=("a", "b", "c"),
            coalesce_policy="quorum",
            live_holds=holds,
            settle_failed_coalesce_group_calls=settle_calls,
        )

        outcome = coordinator.run_intake_pass(_ctx())

        assert settle_calls == [
            {
                "consumed_tokens": (arriving, sibling),
                "coalesce_name": _COALESCE,
                "group_id": "fg-barrier-coordination-test",
                "failure_reason": "select_branch_not_arrived",
                "losses_ride_claim": False,
            }
        ]
        assert [result.token.token_id for result in outcome.results] == ["tok-1", "tok-sibling"]
        assert [(result.outcome, result.path) for result in outcome.results] == [(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)] * 2
        assert [result.counts_failed_barrier for result in outcome.results] == [True, False]

    def test_nonterminal_merge_returns_ready_continuation(self) -> None:
        row = _blocked_row(barrier_key=str(_COALESCE))
        scheduler = RecordingScheduler(pending=[row])
        merged = _token(token_id="tok-merged", row_id="row-1")
        consumed = (_token(token_id="tok-a"), _token(token_id="tok-b"))
        coalesce = RecordingCoalesceExecutor(
            CoalesceOutcome(held=False, merged_token=merged, consumed_tokens=consumed, join_group_id="join-1")
        )
        holds = {row.token_id: _LiveBarrierHold(token=_token(), barrier_key=str(_COALESCE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)}
        fire_calls: list[dict[str, object]] = []
        coordinator = _make_coordinator(
            scheduler=scheduler,
            coalesce_executor=coalesce,
            live_holds=holds,
            fire_calls=fire_calls,
        )

        outcome = coordinator.run_intake_pass(_ctx())

        assert [d.kind for d in outcome.dispositions] == [BarrierIntakeDispositionKind.READY_CONTINUATION]
        assert len(outcome.child_items) == 1
        assert outcome.child_items[0].token.token_id == "tok-merged"
        assert len(fire_calls) == 1
        assert fire_calls[0]["merged_item"] is outcome.child_items[0]

    def test_terminal_merge_returns_pending_sink(self) -> None:
        row = _blocked_row(barrier_key=str(_COALESCE))
        scheduler = RecordingScheduler(pending=[row])
        merged = _token(token_id="tok-merged", row_id="row-1")
        coalesce = RecordingCoalesceExecutor(
            CoalesceOutcome(held=False, merged_token=merged, consumed_tokens=(_token(token_id="tok-a"),), join_group_id="join-1")
        )
        holds = {row.token_id: _LiveBarrierHold(token=_token(), barrier_key=str(_COALESCE), arrived_monotonic=_LIVE_ARRIVAL_MONOTONIC)}
        fire_calls: list[dict[str, object]] = []
        coordinator = _make_coordinator(
            scheduler=scheduler,
            coalesce_executor=coalesce,
            live_holds=holds,
            nav=FakeNav(next_node=None),
            fire_calls=fire_calls,
        )

        outcome = coordinator.run_intake_pass(_ctx())

        assert [d.kind for d in outcome.dispositions] == [BarrierIntakeDispositionKind.PENDING_SINK]
        assert len(outcome.results) == 1
        assert outcome.results[0].scheduler_pending_sink is True
        assert outcome.child_items == []
        assert len(fire_calls) == 1 and "merged_sink_result" in fire_calls[0]


class TestIntakeFailClosed:
    def test_orphan_barrier_key_raises(self) -> None:
        row = _blocked_row(barrier_key="not-a-barrier")
        scheduler = RecordingScheduler(pending=[row])
        coordinator = _make_coordinator(
            scheduler=scheduler,
            aggregation_executor=RecordingAggregationExecutor(),
        )

        with pytest.raises(AuditIntegrityError, match="orphan barrier_key"):
            coordinator.run_intake_pass(_ctx())


class TestRowUnionLossReplay:
    def test_follower_loss_fails_leader_held_sibling(self) -> None:
        held = _token(token_id="held-token", row_id="row-1")
        loss = SimpleNamespace(
            loss_id="loss-1",
            closer_name="variant_union",
            token_id="lost-token",
            group_id="fg-barrier-coordination-test",
            member_key="control",
            reason="error_routed",
        )
        scheduler = RecordingScheduler(pending=[], losses=[loss])
        row_union = RecordingRowUnionExecutor(
            RowUnionOutcome(
                held=False,
                consumed_tokens=(held,),
                failure_reason="row_union_branch_lost",
                row_union_name="variant_union",
                outcomes_recorded=True,
            )
        )
        coordinator = _make_coordinator(scheduler=scheduler, row_union_executor=row_union)

        outcome = coordinator.run_intake_pass(_ctx())

        assert row_union.notifications == [
            {
                "coordination_token": _INTAKE_LEADER,
                "row_union_name": "variant_union",
                "fork_group_id": "fg-barrier-coordination-test",
                "lost_branch": "control",
                "reason": "error_routed",
            }
        ]
        assert [item.kind for item in outcome.dispositions] == [BarrierIntakeDispositionKind.TERMINAL]
        assert [result.token.token_id for result in outcome.results] == ["held-token"]
        assert [result.counts_failed_barrier for result in outcome.results] == [True]
        assert [result.error.exception_type if result.error else None for result in outcome.results] == ["RowUnionFailure"]

    def test_follower_loss_surfaces_every_leader_held_sibling(self) -> None:
        """Two held siblings: the replayed failure surfaces one result per
        consumed token, exactly one carrying the failed-group count."""
        held = (_token(token_id="held-a", row_id="row-1"), _token(token_id="held-b", row_id="row-1"))
        loss = SimpleNamespace(
            loss_id="loss-1",
            closer_name="variant_union",
            token_id="lost-token",
            group_id="fg-barrier-coordination-test",
            member_key="control",
            reason="error_routed",
        )
        row_union = RecordingRowUnionExecutor(
            RowUnionOutcome(
                held=False,
                consumed_tokens=held,
                failure_reason="row_union_branch_lost",
                row_union_name="variant_union",
                outcomes_recorded=True,
            )
        )
        coordinator = _make_coordinator(
            scheduler=RecordingScheduler(pending=[], losses=[loss]),
            row_union_executor=row_union,
            row_union_branches=("control", "treatment_a", "treatment_b"),
        )

        outcome = coordinator.run_intake_pass(_ctx())

        assert [result.token.token_id for result in outcome.results] == ["held-a", "held-b"]
        assert {(result.outcome, result.path) for result in outcome.results} == {(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)}
        assert [result.counts_failed_barrier for result in outcome.results] == [True, False]


class TestRowUnionIntake:
    def test_arrival_completed_group_failure_is_an_executor_contract_break(self) -> None:
        """RowUnionExecutor.accept returns only held / late arrival / release;
        a v1 row_union group fails only by sweep or branch loss. A whole-group
        failure out of accept() is therefore refused, never surfaced as a
        one-token result that would undercount its consumed members."""
        row = _blocked_row(barrier_key="variant_union", branch_name="control")
        scheduler = RecordingScheduler(pending=[row])
        consumed = (_token("tok-1"), _token("tok-2"))
        row_union = RecordingRowUnionExecutor(
            None,
            accept_outcome=RowUnionOutcome(
                held=False, consumed_tokens=consumed, failure_reason="row_union_branch_lost", row_union_name="variant_union"
            ),
        )
        coordinator = _make_coordinator(scheduler=scheduler, row_union_executor=row_union)

        with pytest.raises(OrchestrationInvariantError, match="invalid state"):
            coordinator.run_intake_pass(_ctx())
        assert scheduler.release_contexts == []

    def test_late_arrival_first_failure_evidence_counts_the_failed_barrier(self) -> None:
        row = _blocked_row(barrier_key="variant_union", branch_name="control")
        scheduler = RecordingScheduler(pending=[row])
        row_union = RecordingRowUnionExecutor(
            None,
            accept_outcome=RowUnionOutcome(
                held=False,
                consumed_tokens=(_token("tok-1"),),
                failure_reason="row_union_branch_lost",
                row_union_name="variant_union",
                outcomes_recorded=True,
                late_arrival=True,
                first_failure_evidence=True,
            ),
        )
        coordinator = _make_coordinator(scheduler=scheduler, row_union_executor=row_union)

        outcome = coordinator.run_intake_pass(_ctx())

        assert [result.counts_failed_barrier for result in outcome.results] == [True]


class TestGroupLossReplayAndRestore:
    """Task 7 (spec §5/§6.2): the ledger row carries no row_id — replay and
    takeover restore both resolve it from the loss's token_id via the durable
    tokens row, and restore reads the FULL loss table regardless of
    adopted_epoch."""

    def test_replay_keys_the_coalesce_notify_on_the_durable_group_id(self) -> None:
        """Covers the all-members-lost shape too: the member token exists
        durably even when it never arrived at the closer.

        WS4 Task 8 re-key: the coalesce arm's identity now comes straight
        from ``loss.group_id`` — ``group_losses`` already carries it
        (`group_losses.py:51`), so there is no more row_id translation step
        for THIS call. This supersedes the pre-Task-8 version of this test,
        which proved the opposite point (that replay resolved row_id from
        the durable token row rather than a nonexistent loss.row_id) — that
        translation still happens in ``_row_id_for_loss`` for the row_union
        arm and ``scope_row_id``, both untouched here, but the coalesce
        notify no longer depends on it.
        """
        notified: list[dict[str, object]] = []

        class _NotifyingCoalesce:
            def has_recorded_branch_loss(self, coalesce_name: str, fork_group_id: str, branch_name: str) -> bool:
                return False

            def notify_branch_lost(self, **kwargs: object) -> None:
                notified.append(kwargs)
                return None

            def closed_by_failure(self, coalesce_name: str, fork_group_id: str) -> bool:
                return False

        loss = SimpleNamespace(
            loss_id="loss-1",
            closer_name="merge",
            token_id="tok-lost",
            group_id="grp-1",
            member_key="path_a",
            reason="quarantined",
        )
        scheduler = RecordingScheduler(pending=[], losses=[loss])
        coordinator = _make_coordinator(scheduler=scheduler, coalesce_executor=_NotifyingCoalesce(), coalesce_branches=("path_a", "path_b"))

        coordinator.run_intake_pass(_ctx())

        assert notified == [
            {
                "coordination_token": _INTAKE_LEADER,
                "coalesce_name": "merge",
                "fork_group_id": "grp-1",
                "lost_branch": "path_a",
                "reason": "quarantined",
            }
        ]

    def test_takeover_restore_seeds_executor_from_full_table_not_unadopted_subset(self) -> None:
        """Spec §6.2 stated requirement: takeover restore reads the FULL
        table regardless of adopted_epoch. Kills the
        restore-filtered-by-adopted_epoch mutant."""
        adopted_loss = SimpleNamespace(
            loss_id="loss-adopted",
            closer_name="merge",
            token_id="tok-a",
            group_id="grp-a",
            member_key="path_a",
            reason="quarantined",
            adopted_epoch=3,
        )
        unadopted_loss = SimpleNamespace(
            loss_id="loss-unadopted",
            closer_name="merge",
            token_id="tok-b",
            group_id="grp-b",
            member_key="path_b",
            reason="error_routed",
            adopted_epoch=None,
        )
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = []
        scheduler.list_group_losses.return_value = [adopted_loss, unadopted_loss]
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        coalesce = Mock(spec=CoalesceExecutor)
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()
        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=coalesce,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={_COALESCE: NodeID("coalesce-node")},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        # Keyed on loss.group_id directly (WS4 Task 9, C-2) — no more
        # row_id_for_token translation for this merge.
        seeded = coalesce.restore_from_journal.call_args.kwargs["scalars"]
        assert ("merge", "grp-a") in seeded
        assert ("merge", "grp-b") in seeded
        assert dict(seeded[("merge", "grp-a")].lost_branches) == {"path_a": "quarantined"}
        assert dict(seeded[("merge", "grp-b")].lost_branches) == {"path_b": "error_routed"}

    def test_checkpointed_loss_survives_merge_with_a_second_durable_loss_on_the_same_group(self) -> None:
        """WS4 META-24 witness: a group-keyed checkpoint scalar must MERGE
        with (not be silently dropped by) the durable group_losses read for
        the SAME group.

        Crash-record: branch 'a' was lost and checkpointed BEFORE the crash
        (``barrier_scalars.coalesce`` — what a live ``get_barrier_scalars()``
        would have emitted, WS4 Task 8, group-keyed). Branch 'b' was lost
        AFTER that checkpoint but before the crash landed durably (present
        only in ``group_losses``, not yet checkpointed). Restore must
        produce ONE seeded scalars entry for the group carrying BOTH losses.

        This is the mechanism the hand-traced C-2 gap threatened: the old
        row-keyed merge (``key = (loss.closer_name, self._row_id_for_loss
        (loss))``) could never find the group-keyed checkpoint entry as
        ``existing`` (a row-keyed key never matches a group-keyed one), so it
        would silently create a SEPARATE, row-keyed, branch-'a'-losing entry
        — dropping the checkpoint's branch-'a' loss from the group any
        restore-time reader actually keys on.
        """
        checkpoint = BarrierScalars(
            aggregation={},
            coalesce={("merge", "fg-crash"): CoalescePendingScalars(lost_branches={"a": "checkpointed_loss"})},
        )
        second_loss = SimpleNamespace(
            loss_id="loss-b",
            closer_name="merge",
            token_id="tok-b",
            group_id="fg-crash",
            member_key="b",
            reason="post_checkpoint_loss",
            adopted_epoch=None,
        )
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = []
        scheduler.list_group_losses.return_value = [second_loss]
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        coalesce = Mock(spec=CoalesceExecutor)
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()
        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=coalesce,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={_COALESCE: NodeID("coalesce-node")},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=checkpoint, batch_id_remap={})
        )

        seeded = coalesce.restore_from_journal.call_args.kwargs["scalars"]
        # ONE entry for the group, carrying BOTH losses merged — not a
        # dropped checkpoint loss and not two disjoint entries.
        assert set(seeded) == {("merge", "fg-crash")}
        assert dict(seeded[("merge", "fg-crash")].lost_branches) == {
            "a": "checkpointed_loss",
            "b": "post_checkpoint_loss",
        }


class TestLineageJournalConsistencyWiring:
    """Spec §4.3 codec-vs-table bidirectional check must run at restore entry,
    before any executor restore call mutates state (Task 11 Step 8)."""

    def test_restore_from_journal_calls_the_bidirectional_lineage_check(self) -> None:
        row = _blocked_row(barrier_key="variant_union")
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = [row]
        scheduler.list_group_losses.return_value = []
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.has_completed_group_for_node.return_value = False
        reads.has_group_loss.return_value = False
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()
        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=Mock(spec=CoalesceExecutor),
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        reads.verify_lineage_journal_consistency.assert_called_once_with("run-1", [row])

    def test_restore_from_journal_fails_closed_on_lineage_divergence_before_any_mutation(self) -> None:
        row = _blocked_row(barrier_key="variant_union")
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = [row]
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.verify_lineage_journal_consistency.side_effect = AuditIntegrityError(
            "lineage journal/table divergence for token 'tok-1' (run 'run-1')"
        )
        row_union = Mock(spec=RowUnionExecutor)
        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=Mock(spec=CoalesceExecutor),
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        with pytest.raises(AuditIntegrityError, match="lineage journal/table divergence"):
            coordinator.restore_from_journal(
                BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
            )

        row_union.restore_from_journal.assert_not_called()


class TestCollectorAdoptionRecovery:
    @staticmethod
    def _restore(
        rows: list[TokenWorkItem],
        *,
        open_ids: dict[str, str],
        state_tokens: frozenset[str] = frozenset(),
        settled_groups: frozenset[tuple[str, str]] = frozenset(),
        released_groups: frozenset[str] = frozenset(),
        failed_groups: frozenset[tuple[str, str]] = frozenset(),
        terminal_tokens: frozenset[str] = frozenset(),
        adopted_loss_groups: frozenset[tuple[str, str]] = frozenset(),
        reset_count: int = 0,
        reset_error: AuditIntegrityError | None = None,
        release_groups: frozenset[str] = frozenset(),
    ) -> tuple[Mock, Mock, Mock]:
        from elspeth.contracts.types import CollectorName
        from elspeth.core.landscape.scheduler.restore_read_model import CollectorAdoptionHistory
        from elspeth.engine.executors.collector import CollectorExecutor

        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = rows
        scheduler.list_group_losses.return_value = []
        scheduler.reset_adoption_marker_to_pending.return_value = reset_count
        scheduler.reset_adoption_marker_to_pending.side_effect = reset_error
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 0 for row in rows}
        reads.get_open_node_state_ids.return_value = open_ids
        reads.get_collector_adoption_history.return_value = CollectorAdoptionHistory(
            state_token_ids=state_tokens,
            settled_groups=settled_groups,
            released_group_ids=released_groups,
            failed_groups=failed_groups,
            terminal_token_ids=terminal_tokens,
            adopted_loss_groups=adopted_loss_groups,
        )
        collector = Mock(spec=CollectorExecutor)
        # The executor's release predicate answers from the written group
        # record: true only for a group a collector minted for its release.
        collector.is_release_group.side_effect = lambda group_id: group_id in release_groups
        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            collector_executor=collector,
            collector_node_ids={CollectorName("stitch"): NodeID("collector::stitch")},
        )
        try:
            coordinator.restore_from_journal(
                BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
            )
        except AuditIntegrityError as exc:
            if reset_error is None:
                raise
            assert exc is reset_error
        except OrchestrationInvariantError:
            scheduler.reset_adoption_marker_to_pending.assert_not_called()
            collector.restore_from_journal.assert_not_called()
            raise
        return scheduler, reads, collector

    @pytest.mark.parametrize("shape", ("one", "mixed", "zero_holds", "two_groups"))
    def test_pre_hold_arrivals_reset_and_leave_restore_input(self, shape: str) -> None:
        first = _collector_blocked_row("tok-first", "group-a")
        second = _collector_blocked_row("tok-second", "group-a")
        third = _collector_blocked_row("tok-third", "group-b")
        cases = {
            "one": ([first], {}, [first]),
            "mixed": ([first, second], {first.token_id: "hold-first"}, [second]),
            "zero_holds": ([first, second], {}, [first, second]),
            "two_groups": ([first, second, third], {first.token_id: "hold-first"}, [second, third]),
        }
        rows, open_ids, reset = cases[shape]
        scheduler, _, collector = self._restore(rows, open_ids=open_ids, state_tokens=frozenset(open_ids), reset_count=len(reset))
        scheduler.reset_adoption_marker_to_pending.assert_called_once_with(
            work_item_ids=[row.work_item_id for row in reset],
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            expected_count=len(reset),
        )
        collector.restore_from_journal.assert_called_once()
        assert collector.restore_from_journal.call_args.kwargs["items"] == [row for row in rows if row not in reset]
        assert set(collector.restore_from_journal.call_args.kwargs["state_ids"]) == set(open_ids)

    def test_open_hold_is_restored_without_reset(self) -> None:
        row = _collector_blocked_row("tok-first", "group-a")
        scheduler, _, collector = self._restore([row], open_ids={row.token_id: "hold-first"}, state_tokens=frozenset({row.token_id}))
        scheduler.reset_adoption_marker_to_pending.assert_not_called()
        assert collector.restore_from_journal.call_args.kwargs["items"] == [row]

    def test_open_hold_alone_prevents_reset(self) -> None:
        """The OPEN-hold read on its own keeps a row out of the reset.

        Durably an OPEN hold is also a state in the history read, so the
        other cases cannot tell the two facts apart; this one withholds the
        history so only the OPEN-hold read can keep the row restored.
        """
        row = _collector_blocked_row("tok-first", "group-a")
        scheduler, _, collector = self._restore([row], open_ids={row.token_id: "hold-first"})
        scheduler.reset_adoption_marker_to_pending.assert_not_called()
        assert collector.restore_from_journal.call_args.kwargs["items"] == [row]

    def test_reset_arrival_is_adopted_and_accepted_on_next_intake(self) -> None:
        from elspeth.engine.executors.collector import CollectorExecutor, CollectorOutcome

        pending = _collector_blocked_row("tok-first", "group-a", adopted_epoch=1)
        scheduler = RecordingScheduler(pending=[replace(pending, barrier_adopted_epoch=None)])
        collector = Mock(spec=CollectorExecutor)
        collector.is_release_group.return_value = False
        collector.accept.return_value = CollectorOutcome(held=True)
        collector.has_pending_group_closes.return_value = False
        collector.flush_restored_complete_groups.return_value = []
        coordinator = _make_coordinator(scheduler=scheduler, collector_executor=collector)

        coordinator.run_intake_pass(_ctx())

        assert scheduler.calls == ["list_pending", "adopt"]
        collector.accept.assert_called_once()
        assert collector.accept.call_args.args[0].token_id == pending.token_id
        assert collector.accept.call_args.args[1] == "stitch"

    @pytest.mark.parametrize("evidence", ("state", "settled", "release", "failure", "terminal", "adopted_loss"))
    def test_holdless_history_is_not_reset(self, evidence: str) -> None:
        row = _collector_blocked_row("tok-first", "group-a")
        if evidence == "release":
            with pytest.raises(OrchestrationInvariantError, match="Committed collector residual recovery requires"):
                self._restore([row], open_ids={}, released_groups=frozenset({"group-a"}))
            return
        scheduler, _, collector = self._restore(
            [row],
            open_ids={},
            state_tokens=frozenset({row.token_id}) if evidence == "state" else frozenset(),
            settled_groups=frozenset({("collector::stitch", "group-a")}) if evidence == "settled" else frozenset(),
            failed_groups=frozenset({("collector::stitch", "group-a")}) if evidence == "failure" else frozenset(),
            terminal_tokens=frozenset({row.token_id}) if evidence == "terminal" else frozenset(),
            adopted_loss_groups=frozenset({("stitch", "group-a")}) if evidence == "adopted_loss" else frozenset(),
        )
        scheduler.reset_adoption_marker_to_pending.assert_not_called()
        assert collector.restore_from_journal.call_args.kwargs["items"] == [row]

    @pytest.mark.parametrize("shape", ("open_hold_in_group", "loss_in_another_group", "loss_at_another_collector"))
    def test_adopted_loss_blocks_reset_only_for_its_own_holdless_group(self, shape: str) -> None:
        """An adopted loss keeps a pre-hold row adopted only when its own group has no OPEN hold.

        With another member's OPEN hold, the executor restores the group and
        rebuilds its losses from the full ledger, so the reset row rejoins a
        group that already holds the loss. A loss in another group, or the
        same group id at another collector, is not this group's loss.
        """
        held = _collector_blocked_row("tok-held", "group-a")
        pre_hold = _collector_blocked_row("tok-pre-hold", "group-a")
        rows, open_ids, losses = {
            "open_hold_in_group": ([held, pre_hold], {held.token_id: "hold-held"}, frozenset({("stitch", "group-a")})),
            "loss_in_another_group": ([pre_hold], {}, frozenset({("stitch", "group-b")})),
            "loss_at_another_collector": ([pre_hold], {}, frozenset({("inner", "group-a")})),
        }[shape]
        scheduler, _, collector = self._restore(
            rows, open_ids=open_ids, state_tokens=frozenset(open_ids), adopted_loss_groups=losses, reset_count=1
        )
        scheduler.reset_adoption_marker_to_pending.assert_called_once_with(
            work_item_ids=[pre_hold.work_item_id],
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            expected_count=1,
        )
        assert collector.restore_from_journal.call_args.kwargs["items"] == [row for row in rows if row is not pre_hold]

    def test_open_hold_in_another_group_does_not_lift_the_adopted_loss(self) -> None:
        """Only an OPEN hold in the row's own group puts that group on the restore path."""
        held_elsewhere = _collector_blocked_row("tok-held", "group-b")
        pre_hold = _collector_blocked_row("tok-pre-hold", "group-a")
        scheduler, _, collector = self._restore(
            [held_elsewhere, pre_hold],
            open_ids={held_elsewhere.token_id: "hold-held"},
            state_tokens=frozenset({held_elsewhere.token_id}),
            adopted_loss_groups=frozenset({("stitch", "group-a")}),
        )
        scheduler.reset_adoption_marker_to_pending.assert_not_called()
        assert collector.restore_from_journal.call_args.kwargs["items"] == [held_elsewhere, pre_hold]

    @pytest.mark.parametrize("evidence", ("settled", "failure"))
    def test_group_evidence_at_another_collector_does_not_block_reset(self, evidence: str) -> None:
        """An inner collector's completion or verdict carries the enclosing group's id but is not that group's own."""
        row = _collector_blocked_row("tok-first", "group-a")
        elsewhere = frozenset({("collector::inner", "group-a")})
        scheduler, _, collector = self._restore(
            [row],
            open_ids={},
            settled_groups=elsewhere if evidence == "settled" else frozenset(),
            failed_groups=elsewhere if evidence == "failure" else frozenset(),
            reset_count=1,
        )
        scheduler.reset_adoption_marker_to_pending.assert_called_once_with(
            work_item_ids=[row.work_item_id],
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            expected_count=1,
        )
        assert collector.restore_from_journal.call_args.kwargs["items"] == []

    def test_nested_release_row_is_keyed_by_its_enclosing_group(self) -> None:
        """A release held at an outer collector carries its release frame innermost; the key names the outer group."""
        row = _collector_blocked_row("tok-release", "group-outer")
        row = replace(
            row, lineage_path=(*row.lineage_path, LineageFrame(kind=FrameKind.EXPAND, group_id="group-release", member_key="tok-release"))
        )
        scheduler, _, collector = self._restore(
            [row],
            open_ids={row.token_id: "hold-release"},
            state_tokens=frozenset({row.token_id}),
            release_groups=frozenset({"group-release"}),
        )
        scheduler.reset_adoption_marker_to_pending.assert_not_called()
        assert collector.restore_from_journal.call_args.kwargs["items"] == [row]

    @pytest.mark.parametrize("shape", ("key_names_release_group", "innermost_frame_is_an_open_group", "every_frame_is_a_release"))
    def test_collector_row_whose_key_disagrees_with_its_own_frame_is_refused(self, shape: str) -> None:
        """The restore still refuses a row whose key is not the one its own frame derives."""
        from elspeth.core.landscape.scheduler.work_items import collector_barrier_key

        row = _collector_blocked_row("tok-release", "group-outer")
        row = replace(
            row, lineage_path=(*row.lineage_path, LineageFrame(kind=FrameKind.EXPAND, group_id="group-inner", member_key="tok-release"))
        )
        release_groups = frozenset({"group-inner"})
        if shape == "key_names_release_group":
            row = replace(row, barrier_key=collector_barrier_key("stitch", "group-inner"))
        elif shape == "innermost_frame_is_an_open_group":
            release_groups = frozenset()
        else:
            release_groups = frozenset({"group-inner", "group-outer"})
        with pytest.raises(AuditIntegrityError, match="journal corruption"):
            self._restore([row], open_ids={row.token_id: "hold-release"}, release_groups=release_groups)

    def test_refused_reset_stops_before_collector_hydration(self) -> None:
        """The reset verb's own exact-count refusal propagates; nothing is restored into the executor."""
        row = _collector_blocked_row("tok-first", "group-a")
        refusal = AuditIntegrityError("reset_adoption_marker_to_pending reset 0 BLOCKED rows; expected exactly 1.")
        scheduler, _, collector = self._restore([row], open_ids={}, reset_error=refusal)
        scheduler.reset_adoption_marker_to_pending.assert_called_once()
        collector.restore_from_journal.assert_not_called()


class TestRowUnionRecovery:
    def test_mixed_topology_scopes_loss_restore_read_to_configured_coalesces(self) -> None:
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = []
        scheduler.list_group_losses.return_value = []
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        coalesce = Mock(spec=CoalesceExecutor)
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()
        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=coalesce,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={_COALESCE: NodeID("coalesce-node")},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        scheduler.list_group_losses.assert_called_once_with(
            run_id="run-1",
            closer_names=frozenset({"merge"}),
            verify_lineage=True,
            frame_kind=FrameKind.FORK,
        )

    def test_intake_pending_row_union_group_is_left_for_next_intake(self) -> None:
        row = _blocked_row(barrier_key="variant_union")
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = [row]
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-1",
                barrier_scalars=None,
                batch_id_remap={},
            )
        )

        reads.get_open_node_state_ids.assert_not_called()

    def test_adopted_holdless_row_is_reset_for_journal_first_intake(self) -> None:
        row = _blocked_row(barrier_key="variant_union", branch_name="control", adopted_epoch=1)
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = [row]
        scheduler.list_group_losses.return_value = []
        scheduler.reset_adoption_marker_to_pending.return_value = 1
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 0}
        reads.get_open_node_state_ids.return_value = {}
        # Adoption crash: accept() never ran, so no terminal outcome exists.
        reads.find_failed_unrouted_terminal_token_ids.return_value = frozenset()
        reads.get_released_group_ids_for_nodes.return_value = frozenset()
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        scheduler.reset_adoption_marker_to_pending.assert_called_once_with(
            work_item_ids=[row.work_item_id],
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
        )
        row_union.restore_from_journal.assert_called_once_with(
            entries=[], coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1)
        )

    def test_failed_closure_holdless_group_resets_to_intake_instead_of_release_reconcile(self) -> None:
        # Crash window: _fail_pending committed FAILED node states (which have
        # completed_at) but the BLOCKED scheduler rows were never terminalized
        # AND no terminal outcomes were recorded yet. These holdless rows must
        # NOT classify as a released group — reconcile_released_group would
        # refuse them and wedge the resume. With no recorded outcome, the safe
        # disposition is reset-to-intake so the live arm replays state +
        # outcome + release on re-accept.
        rows = [
            _blocked_row(barrier_key="variant_union", token_id="tok-control", branch_name="control", adopted_epoch=1),
            _blocked_row(barrier_key="variant_union", token_id="tok-treatment", branch_name="treatment", adopted_epoch=1),
        ]
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = rows
        scheduler.list_group_losses.return_value = []
        scheduler.reset_adoption_marker_to_pending.return_value = 2
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 1 for row in rows}
        reads.get_open_node_state_ids.return_value = {}
        reads.find_failed_unrouted_terminal_token_ids.return_value = frozenset()
        # FAILED closures are completed_at-stamped but not released.
        reads.get_released_group_ids_for_nodes.return_value = frozenset()
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        row_union.reconcile_released_group.assert_not_called()
        scheduler.reset_adoption_marker_to_pending.assert_called_once_with(
            work_item_ids=[row.work_item_id for row in rows],
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
        )
        row_union.restore_from_journal.assert_called_once_with(
            entries=[], coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1)
        )

    def test_already_terminal_holdless_rows_journal_release_instead_of_reset(self) -> None:
        # elspeth-e18928f7cb: _fail_pending committed FAILED node states AND
        # terminal (FAILURE, UNROUTED) outcomes, but the process died before
        # mark_blocked_barrier_terminal released the BLOCKED journal rows.
        # Resetting these already-terminal holds re-drives accept() at the
        # closed key, whose late-arrival arm records a SECOND terminal outcome
        # — an ix_token_outcomes_terminal_unique IntegrityError on every
        # resume attempt. They must be journal-released here instead.
        rows = [
            _blocked_row(barrier_key="variant_union", token_id="tok-control", branch_name="control", adopted_epoch=1),
            _blocked_row(barrier_key="variant_union", token_id="tok-treatment", branch_name="treatment", adopted_epoch=1),
        ]
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = rows
        scheduler.mark_blocked_barrier_terminal.return_value = 1
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 1 for row in rows}
        reads.get_open_node_state_ids.return_value = {}
        reads.get_released_group_ids_for_nodes.return_value = frozenset()
        reads.find_failed_unrouted_terminal_token_ids.return_value = frozenset({"tok-control", "tok-treatment"})
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        scheduler.reset_adoption_marker_to_pending.assert_not_called()
        row_union.reconcile_released_group.assert_not_called()
        released_calls = scheduler.mark_blocked_barrier_terminal.call_args_list
        assert [call.kwargs["token_ids"] for call in released_calls] == [("tok-control",), ("tok-treatment",)]
        for call in released_calls:
            assert call.kwargs["barrier_key"] == "variant_union"
            assert call.kwargs["release_context"]["restore_reconcile"] is True
        row_union.restore_from_journal.assert_called_once_with(
            entries=[], coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1)
        )

    def test_mixed_terminal_and_unrecorded_holdless_rows_split_release_and_reset(self) -> None:
        # Crash inside _fail_pending's per-entry loop: the first entry's
        # complete_node_state + record_token_outcome both committed; the crash
        # hit before the second entry recorded. The terminal row is
        # journal-released; only the unrecorded row is reset for the live
        # replay path.
        rows = [
            _blocked_row(barrier_key="variant_union", token_id="tok-control", branch_name="control", adopted_epoch=1),
            _blocked_row(barrier_key="variant_union", token_id="tok-treatment", branch_name="treatment", adopted_epoch=1),
        ]
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = rows
        scheduler.mark_blocked_barrier_terminal.return_value = 1
        scheduler.reset_adoption_marker_to_pending.return_value = 1
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 1 for row in rows}
        reads.get_open_node_state_ids.return_value = {}
        reads.get_released_group_ids_for_nodes.return_value = frozenset()
        reads.find_failed_unrouted_terminal_token_ids.return_value = frozenset({"tok-control"})
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        released_calls = scheduler.mark_blocked_barrier_terminal.call_args_list
        assert [call.kwargs["token_ids"] for call in released_calls] == [("tok-control",)]
        scheduler.reset_adoption_marker_to_pending.assert_called_once_with(
            work_item_ids=["wi-tok-treatment"],
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
        )
        row_union.restore_from_journal.assert_called_once_with(
            entries=[], coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1)
        )

    def test_late_arrival_residual_is_journal_released_not_replayed_as_group(self) -> None:
        # Crash window: a surplus branch token failed late after its group
        # released (_fail_late_arrival committed the FAILED node state and the
        # terminal FAILURE/UNROUTED outcome) but the process died before
        # mark_blocked_barrier_terminal. Release evidence for the shared row id
        # must NOT reconstruct the lone residual as the original group —
        # reconcile_released_group would refuse the incomplete branch set and
        # wedge the resume. The residual's audit trail is already terminal;
        # only its BLOCKED journal row still needs releasing.
        row = _blocked_row(barrier_key="variant_union", token_id="tok-late", branch_name="control", adopted_epoch=1)
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = [row]
        scheduler.list_group_losses.return_value = []
        scheduler.mark_blocked_barrier_terminal.return_value = 1
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 1}
        reads.get_open_node_state_ids.return_value = {}
        reads.get_released_group_ids_for_nodes.return_value = frozenset({("row_union::variant_union", "fg-barrier-coordination-test")})
        reads.find_released_node_state_token_ids.return_value = frozenset()
        reads.find_failed_unrouted_terminal_token_ids.return_value = frozenset({"tok-late"})
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        row_union.reconcile_released_group.assert_not_called()
        scheduler.reset_adoption_marker_to_pending.assert_not_called()
        scheduler.mark_blocked_barrier_terminal.assert_called_once()
        call = scheduler.mark_blocked_barrier_terminal.call_args
        assert call.kwargs["barrier_key"] == "variant_union"
        assert call.kwargs["token_ids"] == ("tok-late",)
        assert call.kwargs["release_context"]["late_arrival"] is True
        assert call.kwargs["release_context"]["restore_reconcile"] is True
        assert call.kwargs["release_context"]["scope_row_id"] == "row-1"
        row_union.restore_from_journal.assert_called_once_with(
            entries=[], coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1)
        )

    def test_late_arrival_residual_without_terminal_outcome_resets_to_intake(self) -> None:
        # Narrower slice of the same window: the FAILED node state committed
        # but the process died before record_token_outcome (or adoption
        # committed and accept() never ran at all). The token holds no
        # COMPLETED state so it is not a member of the released group, and its
        # audit trail is incomplete, so the journal row must NOT be
        # terminalized here — reset it to intake-pending and let the live
        # late-arrival arm replay state + outcome + release on re-accept.
        row = _blocked_row(barrier_key="variant_union", token_id="tok-late", branch_name="control", adopted_epoch=1)
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = [row]
        scheduler.list_group_losses.return_value = []
        scheduler.reset_adoption_marker_to_pending.return_value = 1
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 1}
        reads.get_open_node_state_ids.return_value = {}
        reads.get_released_group_ids_for_nodes.return_value = frozenset({("row_union::variant_union", "fg-barrier-coordination-test")})
        reads.find_released_node_state_token_ids.return_value = frozenset()
        reads.find_failed_unrouted_terminal_token_ids.return_value = frozenset()
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        row_union.reconcile_released_group.assert_not_called()
        scheduler.mark_blocked_barrier_terminal.assert_not_called()
        scheduler.reset_adoption_marker_to_pending.assert_called_once_with(
            work_item_ids=[row.work_item_id],
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
        )
        row_union.restore_from_journal.assert_called_once_with(
            entries=[], coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1)
        )

    def test_residual_partition_preserves_genuine_released_group_reconcile(self) -> None:
        # A genuine post-release crash group (row-1: every branch row is still
        # journalled because complete_barrier never committed) and a stranded
        # late-arrival residual (row-2) restored together: the group must
        # reconcile exactly as before and the residual must be journal-released
        # without contaminating the group's entries.
        group_rows = [
            _blocked_row(barrier_key="variant_union", token_id="tok-control", branch_name="control", adopted_epoch=1),
            _blocked_row(barrier_key="variant_union", token_id="tok-treatment", branch_name="treatment", adopted_epoch=1),
        ]
        # WS4 Task 12: the residual must carry its OWN fork_group_id, not
        # just its own row_id -- group_rows and residual now partition on
        # group identity (arch-M1), and both default to the same fork frame
        # otherwise (row_id stays distinct too, since scope_row_id below is
        # a genuinely separate, still row-scoped concept).
        residual = _blocked_row(
            barrier_key="variant_union",
            token_id="tok-late",
            row_id="row-2",
            branch_name="control",
            fork_group_id="fg-residual",
            adopted_epoch=1,
        )
        rows = [*group_rows, residual]
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = rows
        scheduler.list_group_losses.return_value = []
        scheduler.mark_blocked_barrier_terminal.return_value = 1
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 0 for row in rows}
        reads.get_open_node_state_ids.return_value = {}
        reads.get_released_group_ids_for_nodes.return_value = frozenset(
            {("row_union::variant_union", "fg-barrier-coordination-test"), ("row_union::variant_union", "fg-residual")}
        )
        reads.find_released_node_state_token_ids.return_value = frozenset({"tok-control", "tok-treatment"})
        reads.find_failed_unrouted_terminal_token_ids.return_value = frozenset({"tok-late"})
        row_union = Mock(spec=RowUnionExecutor)
        restored_tokens = tuple(token_from_journal_item(row, attempt_offset=1, resume_checkpoint_id="ckpt-1") for row in group_rows)
        row_union.reconcile_released_group.return_value = RowUnionOutcome(
            held=False,
            released_tokens=restored_tokens,
            consumed_tokens=restored_tokens,
            row_union_name="variant_union",
        )
        row_union.restore_from_journal.return_value = ()
        completions: list[dict[str, object]] = []

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
            released_row_union_items=lambda **kwargs: (),
            complete_row_union_fire=lambda **kwargs: completions.append(dict(kwargs)),
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        row_union.reconcile_released_group.assert_called_once()
        entries = row_union.reconcile_released_group.call_args.kwargs["entries"]
        assert {entry.token.token_id for entry in entries} == {"tok-control", "tok-treatment"}
        scheduler.mark_blocked_barrier_terminal.assert_called_once()
        assert scheduler.mark_blocked_barrier_terminal.call_args.kwargs["token_ids"] == ("tok-late",)
        assert scheduler.mark_blocked_barrier_terminal.call_args.kwargs["release_context"]["scope_row_id"] == "row-2"
        scheduler.reset_adoption_marker_to_pending.assert_not_called()
        assert len(completions) == 1
        assert completions[0]["consumed_tokens"] == restored_tokens

    def test_residual_membership_is_scoped_to_its_own_union_node(self) -> None:
        # Chained unions: released tokens keep their token ids downstream, so
        # a token that released at an upstream union holds a COMPLETED state
        # there. When it strands as a late-arrival residual at a DOWNSTREAM
        # union, membership classification must consult only the downstream
        # union's node — the upstream state must not promote the residual
        # into the released group.
        row = _blocked_row(barrier_key="union_b", token_id="tok-chained", branch_name="control", adopted_epoch=1)
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = [row]
        scheduler.list_group_losses.return_value = []
        scheduler.mark_blocked_barrier_terminal.return_value = 1
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 1}
        reads.get_open_node_state_ids.return_value = {}
        reads.get_released_group_ids_for_nodes.return_value = frozenset({("row_union::union_b", "fg-barrier-coordination-test")})

        def _members_at(run_id: str, *, node_ids: list[str], token_ids: list[str]) -> frozenset[str]:
            # tok-chained's COMPLETED state lives at upstream union A only.
            return frozenset({"tok-chained"}) if "row_union::union_a" in node_ids else frozenset()

        reads.find_released_node_state_token_ids.side_effect = _members_at
        reads.find_failed_unrouted_terminal_token_ids.return_value = frozenset({"tok-chained"})
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={
                RowUnionName("union_a"): NodeID("row_union::union_a"),
                RowUnionName("union_b"): NodeID("row_union::union_b"),
            },
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        reads.find_released_node_state_token_ids.assert_called_once()
        assert reads.find_released_node_state_token_ids.call_args.kwargs["node_ids"] == ["row_union::union_b"]
        row_union.reconcile_released_group.assert_not_called()
        scheduler.mark_blocked_barrier_terminal.assert_called_once()
        assert scheduler.mark_blocked_barrier_terminal.call_args.kwargs["barrier_key"] == "union_b"

    def test_post_release_crash_reconciles_completed_group_and_continuation(self) -> None:
        rows = [
            _blocked_row(barrier_key="variant_union", token_id="tok-control", branch_name="control", adopted_epoch=1),
            _blocked_row(barrier_key="variant_union", token_id="tok-treatment", branch_name="treatment", adopted_epoch=1),
        ]
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = rows
        scheduler.list_group_losses.return_value = []
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 0 for row in rows}
        reads.get_open_node_state_ids.return_value = {}
        reads.get_released_group_ids_for_nodes.return_value = frozenset({("row_union::variant_union", "fg-barrier-coordination-test")})
        reads.find_released_node_state_token_ids.return_value = frozenset({"tok-control", "tok-treatment"})
        row_union = Mock(spec=RowUnionExecutor)
        restored_tokens = tuple(token_from_journal_item(row, attempt_offset=1, resume_checkpoint_id="ckpt-1") for row in rows)
        row_union.reconcile_released_group.return_value = RowUnionOutcome(
            held=False,
            released_tokens=restored_tokens,
            consumed_tokens=restored_tokens,
            row_union_name="variant_union",
        )
        row_union.restore_from_journal.return_value = ()
        completions: list[dict[str, object]] = []

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
            released_row_union_items=lambda **kwargs: (),
            complete_row_union_fire=lambda **kwargs: completions.append(dict(kwargs)),
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        row_union.reconcile_released_group.assert_called_once()
        assert len(completions) == 1
        assert completions[0]["consumed_tokens"] == restored_tokens

    def test_released_group_item_with_null_barrier_blocked_at_raises(self) -> None:
        # The sibling restore loop below (and journal_restore / barrier.py)
        # refuse NULL barrier_blocked_at on the same journal-row shape; the
        # released-group reconcile loop must not silently substitute "now".
        rows = [
            _blocked_row(
                barrier_key="variant_union",
                token_id="tok-control",
                branch_name="control",
                adopted_epoch=1,
                blocked_at=None,
            ),
            _blocked_row(barrier_key="variant_union", token_id="tok-treatment", branch_name="treatment", adopted_epoch=1),
        ]
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = rows
        scheduler.list_group_losses.return_value = []
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 0 for row in rows}
        reads.get_open_node_state_ids.return_value = {}
        reads.get_released_group_ids_for_nodes.return_value = frozenset({("row_union::variant_union", "fg-barrier-coordination-test")})
        reads.find_released_node_state_token_ids.return_value = frozenset({"tok-control", "tok-treatment"})
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
            released_row_union_items=lambda **kwargs: (),
            complete_row_union_fire=lambda **kwargs: None,
        )

        with pytest.raises(AuditIntegrityError, match="NULL barrier_blocked_at"):
            coordinator.restore_from_journal(
                BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
            )

    def test_released_group_reconciles_without_preloading_the_loss_ledger(self) -> None:
        # Durable release evidence is authoritative during recovery. The
        # coordinator must reconcile it without loading the append-only loss
        # history into the executor at all.
        rows = [
            _blocked_row(barrier_key="variant_union", token_id="tok-control", branch_name="control", adopted_epoch=1),
            _blocked_row(barrier_key="variant_union", token_id="tok-treatment", branch_name="treatment", adopted_epoch=1),
        ]
        loss = SimpleNamespace(
            closer_name="variant_union",
            token_id="tok-treatment",
            member_key="treatment",
            reason="error_routed",
        )
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = rows
        scheduler.list_group_losses.return_value = [loss]
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 0 for row in rows}
        reads.get_open_node_state_ids.return_value = {}
        reads.get_released_group_ids_for_nodes.return_value = frozenset({("row_union::variant_union", "fg-barrier-coordination-test")})
        reads.find_released_node_state_token_ids.return_value = frozenset({"tok-control", "tok-treatment"})
        row_union = RowUnionExecutor(
            Mock(spec=ExecutionRepository),
            object(),
            "run-1",
            step_resolver=lambda node_id: 5,
            clock=MockClock(start=100.0),
            data_flow=Mock(spec=DataFlowRepository),
            barrier_restore_reads=reads,
        )
        row_union.register_row_union(
            RowUnionSettings(name="variant_union", branches=["control", "treatment"], on_success="union_out"),
            NodeID("row_union::variant_union"),
        )
        completions: list[dict[str, object]] = []

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
            released_row_union_items=lambda **kwargs: (),
            complete_row_union_fire=lambda **kwargs: completions.append(dict(kwargs)),
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        scheduler.list_group_losses.assert_not_called()
        assert row_union.has_recorded_branch_loss("variant_union", "fg-barrier-coordination-test", "treatment") is False
        assert len(completions) == 1
        assert {token.token_id for token in completions[0]["consumed_tokens"]} == {"tok-control", "tok-treatment"}

    def test_durable_loss_fails_restored_sibling_and_emits_completion(self) -> None:
        row = _blocked_row(barrier_key="variant_union", branch_name="control", adopted_epoch=1)
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = [row]
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 0}
        reads.get_open_node_state_ids.return_value = {row.token_id: "state-1"}
        reads.has_group_loss.return_value = True
        # The group never closed: no completed rows exist at the union node,
        # so restore's closed-key classification must fall through to the
        # durable-loss point read.
        reads.has_completed_group_for_node.return_value = False
        execution = Mock(spec=ExecutionRepository)
        data_flow = Mock(spec=DataFlowRepository)
        row_union = RowUnionExecutor(
            execution,
            object(),
            "run-1",
            step_resolver=lambda node_id: 5,
            clock=MockClock(start=100.0),
            data_flow=data_flow,
            barrier_restore_reads=reads,
        )
        row_union.register_row_union(
            RowUnionSettings(name="variant_union", branches=["control", "treatment"], on_success="union_out"),
            NodeID("row_union::variant_union"),
        )
        completions: list[dict[str, object]] = []
        emitted: list[tuple[str, TerminalOutcome | None, TerminalPath]] = []

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=execution,
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
            complete_row_union_fire=lambda **kwargs: completions.append(dict(kwargs)),
            emit_token_completed=lambda token, *, outcome, path: emitted.append((token.token_id, outcome, path)),
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        scheduler.list_group_losses.assert_not_called()
        reads.has_group_loss.assert_called_once_with(
            run_id="run-1",
            closer_name="variant_union",
            group_id="fg-barrier-coordination-test",
        )
        assert len(completions) == 1
        assert emitted == [(row.token_id, TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]

    def test_open_state_late_arrival_residual_fails_at_restore_with_release_reason(self) -> None:
        # elspeth-6d37341e45: _fail_late_arrival crashed between
        # begin_node_state and complete_node_state. The residual still holds an
        # OPEN hold state, so it is NOT holdless and the released-group
        # residual partition (elspeth-d9e244a5cb) cannot classify it. The
        # executor restore must fail it against the durable closure instead of
        # reopening the released key as a pending group that later dies by
        # timeout/EOF flush under an untruthful reason.
        row = _blocked_row(barrier_key="variant_union", branch_name="control", adopted_epoch=1)
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = [row]
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 0}
        reads.get_open_node_state_ids.return_value = {row.token_id: "state-1"}
        reads.has_group_loss.return_value = False
        reads.has_completed_group_for_node.return_value = True
        reads.has_released_group_for_node.return_value = True
        execution = Mock(spec=ExecutionRepository)
        data_flow = Mock(spec=DataFlowRepository)
        row_union = RowUnionExecutor(
            execution,
            object(),
            "run-1",
            step_resolver=lambda node_id: 5,
            clock=MockClock(start=100.0),
            data_flow=data_flow,
            barrier_restore_reads=reads,
        )
        row_union.register_row_union(
            RowUnionSettings(name="variant_union", branches=["control", "treatment"], on_success="union_out"),
            NodeID("row_union::variant_union"),
        )
        completions: list[dict[str, object]] = []
        emitted: list[tuple[str, TerminalOutcome | None, TerminalPath]] = []

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=execution,
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
            complete_row_union_fire=lambda **kwargs: completions.append(dict(kwargs)),
            emit_token_completed=lambda token, *, outcome, path: emitted.append((token.token_id, outcome, path)),
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(resume_checkpoint_id="ckpt-1", barrier_scalars=None, batch_id_remap={})
        )

        # The residual's hold is completed FAILED with the true closure reason,
        # its terminal outcome is recorded exactly once (the begin-crash window
        # never recorded one), and its journal row is committed through the
        # completion seam — not reset to intake, not reopened as pending.
        assert len(completions) == 1
        assert emitted == [(row.token_id, TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]
        assert execution.complete_node_state.call_args.kwargs["state_id"] == "state-1"
        assert execution.complete_node_state.call_args.kwargs["status"] is NodeStateStatus.FAILED
        assert execution.complete_node_state.call_args.kwargs["error"].failure_reason == "late_arrival_after_release"
        data_flow.record_token_outcome_leader.assert_called_once()
        scheduler.reset_adoption_marker_to_pending.assert_not_called()

    def test_adopted_partial_group_restores_executor_memory(self) -> None:
        row = _blocked_row(
            barrier_key="variant_union",
            branch_name="control",
            adopted_epoch=1,
        )
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = [row]
        scheduler.list_group_losses.return_value = []
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 0}
        reads.get_open_node_state_ids.return_value = {row.token_id: "state-1"}
        row_union = Mock(spec=RowUnionExecutor)
        row_union.restore_from_journal.return_value = ()

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-1",
                barrier_scalars=None,
                batch_id_remap={},
            )
        )

        row_union.restore_from_journal.assert_called_once()
        entries = row_union.restore_from_journal.call_args.kwargs["entries"]
        assert len(entries) == 1
        assert entries[0].token.token_id == row.token_id
        assert entries[0].token.resume_attempt_offset == 1
        assert entries[0].state_id == "state-1"
        scheduler.list_group_losses.assert_not_called()

    def test_fully_adopted_group_commits_released_continuations(self) -> None:
        rows = [
            _blocked_row(
                barrier_key="variant_union",
                token_id="tok-control",
                branch_name="control",
                adopted_epoch=1,
            ),
            _blocked_row(
                barrier_key="variant_union",
                token_id="tok-treatment",
                branch_name="treatment",
                adopted_epoch=1,
            ),
        ]
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.database_now.return_value = _NOW
        scheduler.list_blocked_barrier_items.return_value = rows
        scheduler.list_group_losses.return_value = []
        reads = Mock(spec=BarrierRestoreReadModel)
        reads.find_duplicate_live_buffered_acceptances.return_value = []
        reads.get_max_node_state_attempts.return_value = {row.token_id: 0 for row in rows}
        reads.get_open_node_state_ids.return_value = {row.token_id: f"state-{row.token_id}" for row in rows}
        row_union = Mock(spec=RowUnionExecutor)
        restored_tokens = tuple(token_from_journal_item(row, attempt_offset=1, resume_checkpoint_id="ckpt-1") for row in rows)
        row_union.restore_from_journal.return_value = (
            RowUnionOutcome(
                held=False,
                released_tokens=restored_tokens,
                consumed_tokens=restored_tokens,
                row_union_name="variant_union",
            ),
        )
        releases: list[tuple[str, ...]] = []
        completions: list[dict[str, object]] = []

        coordinator = BarrierRecoveryCoordinator(
            run_id="run-1",
            scheduler=scheduler,
            barrier_restore_reads=reads,
            execution=Mock(spec=ExecutionRepository),
            aggregation_executor=RecordingAggregationExecutor(),
            coalesce_executor=None,
            clock=MockClock(start=100.0),
            aggregation_settings={},
            coalesce_node_ids={},
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker-1", leader_epoch=1),
            scheduler_lease_owner="worker-1",
            row_union_executor=row_union,
            row_union_node_ids={RowUnionName("variant_union"): NodeID("row_union::variant_union")},
            released_row_union_items=lambda *, row_union_name, released_tokens: (
                releases.append(tuple(token.token_id for token in released_tokens)) or ()
            ),
            complete_row_union_fire=lambda **kwargs: completions.append(dict(kwargs)),
        )

        coordinator.restore_from_journal(
            BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-1",
                barrier_scalars=None,
                batch_id_remap={},
            )
        )

        assert releases == [("tok-control", "tok-treatment")]
        assert len(completions) == 1
        assert completions[0]["consumed_tokens"] == restored_tokens
