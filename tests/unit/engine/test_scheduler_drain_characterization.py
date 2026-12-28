# tests/unit/engine/test_scheduler_drain_characterization.py
"""Characterization net for the RowProcessor scheduler-drain subsystem.

Pins the CURRENT observable behavior of the durable scheduler claim/drain
loop at the RowProcessor surface BEFORE the SchedulerDrain extraction
(archived issue elspeth-c49f33d6e4, component 3). Every test here must pass
unchanged against both the pre-move and post-move trees:

1. Recovery-drain ordering (``drain_scheduled_work``): durable PENDING_SINK
   rows left by a prior crashed worker are recovered — recover_expired_leases
   -> terminalize_pending_sinks_with_terminal_outcomes -> claim_pending_sink —
   BEFORE the first claim_ready, and the reconstructed RowResult carries
   ``scheduler_pending_sink=True`` with the parked outcome/path/sink.
2. Claim -> disposition mapping and fence arguments: a sink-bound result parks
   the claim PENDING_SINK (lease owner kept, membership-fence ``worker_id``
   threaded, returned result tagged); a claimed-token FAILURE marks FAILED;
   a non-sink terminal result marks TERMINAL; unregistered (legacy/N=0)
   builds thread ``worker_id=None`` (unfenced).
3. Clean abandonment: SchedulerLeaseLostError drops the in-flight result, and
   RunWorkerEvictedError propagates unchanged. Both clear staged §E.5 branch
   losses and issue NO disposition write against the abandoned claim.
4. Active-claim heartbeat: between claim and disposition,
   ``_heartbeat_active_claim`` refreshes the claimed lease at most once per
   heartbeat interval; outside an active claim it is a no-op.
5. Maintenance cadence: non-recovery drains run scheduler maintenance every
   SCHEDULER_MAINTENANCE_INTERVAL drains; the FOLLOWER-mode build skips lease
   recovery entirely (ADR-030 §C.3 — the explicit ProcessorMode from
   elspeth-577179bba1, replacing the old triple-None sentinel inference),
   while any LEADER-mode build requires a coordination token before recovery;
   direct pre-coordination repository harnesses use the separately named
   legacy adapter instead of production maintenance.

The observables are durable scheduler rows, returned RowResults, and the
verb order recorded by a delegating scheduler wrapper — not processor
internals — so the net survives the extraction. ``_drain_scheduler_claims``
and ``_heartbeat_active_claim`` are called by their private names on purpose:
those names are load-bearing (orchestrator/follower.py and
test_adr030_loosened_invariant_guard.py call them) and the extraction must
leave delegates behind.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any, NoReturn, cast
from unittest.mock import patch

import pytest
from sqlalchemy import delete, event, insert, select, update

from elspeth.contracts import RowResult, TokenInfo
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT, TokenRef
from elspeth.contracts.batch_runtime import TimeBoundedCall
from elspeth.contracts.enums import FrameKind, NodeType, RoutingMode, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import (
    AuditIntegrityError,
    OrchestrationInvariantError,
    RunLeadershipLostError,
    RunMembershipLostError,
    RunWorkerEvictedError,
    SchedulerLeaseLostError,
)
from elspeth.contracts.events import EngineSpanCompleted, EngineSpanName, EngineSpanStatus
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.contracts.results import FailureInfo
from elspeth.contracts.scheduler import GroupLossSpec, SchedulerEventType, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.types import CollectorName, NodeID, RowUnionName
from elspeth.core.dag.group_bindings import GroupBindingRegistry
from elspeth.core.landscape.lease_deadlines import LeaseDeadlineExpiredError
from elspeth.core.landscape.scheduler.read_model import SchedulerReadModel
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    run_coordination_events_table,
    run_workers_table,
    runs_table,
    scheduler_events_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
)
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.clock import MockClock
from elspeth.engine.processor import SCHEDULER_MAINTENANCE_INTERVAL, DAGTraversalContext, RowProcessor
from elspeth.engine.retry import RetryManager
from elspeth.engine.scheduler_drain import PENDING_SINK_SWEEP_SECONDS, ProcessorMode
from elspeth.engine.spans import SpanFactory
from elspeth.engine.work_items import WorkItem
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.group_lineage import ensure_expand_group_record
from tests.fixtures.landscape import (
    RecorderSetup,
    expire_leader_seat,
    expire_lease,
    expire_worker,
    leader_coordination_token,
    make_recorder_with_run,
    member_token_for,
    register_test_node,
)
from tests.fixtures.plugins import PassTransform
from tests.helpers.tree_gate import iter_gate_sources

NODE_ID = "normalize"
LEADER_OWNER = "leader-a"
CRASHED_OWNER = "crashed-worker"

_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)
_PAYLOAD = TokenSchedulerRepository.serialize_row_payload(PipelineRow({"id": 1}, _CONTRACT))


class _RecordingScheduler:
    """Explicit delegating wrapper over the real scheduler repository.

    Records ``(verb, kwargs)`` for the drain-relevant verbs in invocation
    order, then delegates to the real repository — the durable behavior is
    exactly the real repository's.

    Every delegated member is written out. There is deliberately no catch-all
    ``__getattr__``: a scheduler member this wrapper does not name raises
    ``AttributeError`` at the call site, so a drain path that starts using a
    new verb shows up here instead of slipping past unrecorded. Only keyword
    arguments are recorded, which is what every ``calls_for(...)`` assertion in
    this module reads.
    """

    _RECORDED = frozenset(
        {
            "recover_expired_leases",
            "terminalize_pending_sinks_with_terminal_outcomes",
            "claim_pending_sink",
            "claim_ready",
            "mark_pending_sink",
            "mark_failed",
            "mark_terminal",
            "mark_blocked",
            "heartbeat_lease",
            "enqueue_ready_claimed",
            "enqueue_ready",
        }
    )

    def __init__(self, inner: TokenSchedulerRepository) -> None:
        self._inner = inner
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _record(self, verb: str, kwargs: dict[str, Any]) -> None:
        assert verb in self._RECORDED, f"{verb!r} is recorded but missing from _RECORDED"
        self.calls.append((verb, dict(kwargs)))

    # -- recorded drain verbs -------------------------------------------

    def recover_expired_leases(self, *args: Any, **kwargs: Any) -> Any:
        self._record("recover_expired_leases", kwargs)
        return self._inner.recover_expired_leases(*args, **kwargs)

    def terminalize_pending_sinks_with_terminal_outcomes(self, *args: Any, **kwargs: Any) -> Any:
        self._record("terminalize_pending_sinks_with_terminal_outcomes", kwargs)
        return self._inner.terminalize_pending_sinks_with_terminal_outcomes(*args, **kwargs)

    def claim_pending_sink(self, *args: Any, **kwargs: Any) -> Any:
        self._record("claim_pending_sink", kwargs)
        return self._inner.claim_pending_sink(*args, **kwargs)

    def claim_ready(self, *args: Any, **kwargs: Any) -> Any:
        self._record("claim_ready", kwargs)
        return self._inner.claim_ready(*args, **kwargs)

    def mark_pending_sink(self, *args: Any, **kwargs: Any) -> Any:
        self._record("mark_pending_sink", kwargs)
        return self._inner.mark_pending_sink(*args, **kwargs)

    def mark_failed(self, *args: Any, **kwargs: Any) -> Any:
        self._record("mark_failed", kwargs)
        return self._inner.mark_failed(*args, **kwargs)

    def mark_terminal(self, *args: Any, **kwargs: Any) -> Any:
        self._record("mark_terminal", kwargs)
        return self._inner.mark_terminal(*args, **kwargs)

    def mark_blocked(self, *args: Any, **kwargs: Any) -> Any:
        self._record("mark_blocked", kwargs)
        return self._inner.mark_blocked(*args, **kwargs)

    def heartbeat_lease(self, *args: Any, **kwargs: Any) -> Any:
        self._record("heartbeat_lease", kwargs)
        return self._inner.heartbeat_lease(*args, **kwargs)

    def enqueue_ready_claimed(self, *args: Any, **kwargs: Any) -> Any:
        self._record("enqueue_ready_claimed", kwargs)
        return self._inner.enqueue_ready_claimed(*args, **kwargs)

    def enqueue_ready(self, *args: Any, **kwargs: Any) -> Any:
        self._record("enqueue_ready", kwargs)
        return self._inner.enqueue_ready(*args, **kwargs)

    # -- unrecorded members the drain paths still reach ------------------

    # The atomic disposition-plus-child-enqueue verbs are deliberately NOT in
    # ``_RECORDED``: several tests assert ``calls_for("mark_terminal") == []``
    # precisely to prove the drain took the atomic variant instead of the plain
    # one, so recording them here would not change any assertion but would blur
    # that distinction. This mirrors the previous wrapper's behaviour exactly.
    def mark_terminal_with_ready_children(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.mark_terminal_with_ready_children(*args, **kwargs)

    def mark_failed_with_ready_children(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.mark_failed_with_ready_children(*args, **kwargs)

    def mark_pending_sink_with_ready_children(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.mark_pending_sink_with_ready_children(*args, **kwargs)

    def peer_active_leases(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.peer_active_leases(*args, **kwargs)

    def count_unquiesced_work(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.count_unquiesced_work(*args, **kwargs)

    def list_blocked_barrier_items(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.list_blocked_barrier_items(*args, **kwargs)

    def count_blocked_barrier_items(self, *, run_id: str) -> int:
        return self._inner.count_blocked_barrier_items(run_id=run_id)

    @property
    def reads(self) -> SchedulerReadModel:
        return self._inner.reads

    def list_unadopted_group_losses(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.list_unadopted_group_losses(*args, **kwargs)

    @staticmethod
    def serialize_row_payload(row: Any) -> str:
        return TokenSchedulerRepository.serialize_row_payload(row)

    @staticmethod
    def deserialize_row_payload(row_payload_json: str) -> Any:
        return TokenSchedulerRepository.deserialize_row_payload(row_payload_json)

    def verbs(self) -> list[str]:
        return [name for name, _ in self.calls]

    def calls_for(self, verb: str) -> list[dict[str, Any]]:
        assert verb in self._RECORDED, f"{verb!r} is not a recorded verb — calls_for would be vacuously empty"
        return [kwargs for name, kwargs in self.calls if name == verb]


def _build(
    *,
    lease_owner: str | None,
    register_leader: str | None = LEADER_OWNER,
    bind_leader_token: bool | None = None,
    bind_run_coordination: bool = False,
    heartbeat_seconds: int = 60,
    mode: ProcessorMode = ProcessorMode.LEADER,
    span_factory: SpanFactory | None = None,
    setup: RecorderSetup | None = None,
    transform: PassTransform | None = None,
    retry_manager: RetryManager | None = None,
) -> tuple[RowProcessor, _RecordingScheduler, RecorderSetup, MockClock]:
    """Real RowProcessor over a real scheduler DB behind the recording wrapper."""
    if setup is None:
        setup = make_recorder_with_run(
            run_id="run-drain-char",
            source_node_id="source-1",
            leader_worker_id=register_leader,
        )
        register_test_node(setup.data_flow, setup.run_id, NODE_ID)
    if mode is ProcessorMode.FOLLOWER and lease_owner is not None:
        _register_worker(setup, lease_owner)
    edge_map = {}
    if transform is not None and transform.on_error is not None and transform.on_error != "discard":
        destination = transform.on_error
        register_test_node(setup.data_flow, setup.run_id, destination, node_type=NodeType.SINK)
        edge = setup.data_flow.register_edge(
            NODE_ID, destination, "__error_0__", RoutingMode.DIVERT, coordination_token=setup.coordination_token
        )
        edge_map[(NodeID(NODE_ID), edge.label)] = edge.edge_id
    clock = MockClock(start=1_750_000_000.0)
    spy = _RecordingScheduler(setup.factory.scheduler)
    processor = RowProcessor(
        execution=setup.execution,
        data_flow=setup.data_flow,
        span_factory=span_factory if span_factory is not None else SpanFactory(),
        run_id=setup.run_id,
        source_node_id=NodeID(setup.source_node_id),
        source_on_success="default",
        group_bindings=GroupBindingRegistry(bindings=()),
        traversal=DAGTraversalContext(
            # A real step for NODE_ID so resolve_sink_step() (used by the
            # pending-sink reconstruction) resolves to max(steps) + 1.
            node_step_map={NodeID(setup.source_node_id): 0, NodeID(NODE_ID): 1},
            node_to_plugin={NodeID(NODE_ID): transform} if transform is not None else {},
            node_to_next={NodeID(NODE_ID): None} if transform is not None else {},
            coalesce_node_map={},
        ),
        scheduler=cast(TokenSchedulerRepository, spy),
        edge_map=edge_map,
        retry_manager=retry_manager,
        scheduler_lease_owner=lease_owner,
        scheduler_heartbeat_seconds=heartbeat_seconds,
        coordination_token=(
            leader_coordination_token(setup.factory, setup.run_id)
            if bind_leader_token is True or (bind_leader_token is None and register_leader is not None and mode is ProcessorMode.LEADER)
            else None
        ),
        # ADR-030 D4 type split: a FOLLOWER carries exactly its membership
        # authority for its registered lease owner (harness construction — no
        # membership-fenced verb is reached from this processor yet).
        member_token=(
            member_token_for(setup.db.engine, run_id=setup.run_id, worker_id=lease_owner)
            if mode is ProcessorMode.FOLLOWER and lease_owner is not None
            else None
        ),
        run_coordination=(setup.factory.run_coordination if bind_run_coordination else None),
        answered_beats=AnsweredBeats() if bind_run_coordination else None,
        clock=clock,
        mode=mode,
        check_coordination_latch=None,
        stop_cause=None,
    )
    return processor, spy, setup, clock


def _ctx(setup: RecorderSetup, *, worker_id: str | None = None) -> PluginContext:
    if worker_id is not None:
        return PluginContext(
            run_id=setup.run_id,
            config={},
            member_token=member_token_for(setup.db.engine, run_id=setup.run_id, worker_id=worker_id),
        )
    return PluginContext(run_id=setup.run_id, config={}, coordination_token=leader_coordination_token(setup.factory, setup.run_id))


def _register_worker(setup: RecorderSetup, worker_id: str) -> None:
    """Register a run_workers identity so the membership fence admits its claims."""
    registered_at = datetime.now(UTC)
    with setup.db.engine.begin() as conn:
        if (
            conn.execute(
                select(run_workers_table.c.worker_id).where(
                    run_workers_table.c.run_id == setup.run_id,
                    run_workers_table.c.worker_id == worker_id,
                )
            ).first()
            is not None
        ):
            return
        conn.execute(
            insert(run_workers_table).values(
                worker_id=worker_id,
                run_id=setup.run_id,
                role="follower",
                status="active",
                registered_at=registered_at,
                heartbeat_expires_at=registered_at + timedelta(hours=1),
            )
        )


def _enqueue_ready(
    setup: RecorderSetup,
    scheduler: _RecordingScheduler,
    clock: MockClock,
    *,
    sequence: int,
    lineage_path: tuple[LineageFrame, ...] = (),
) -> tuple[str, TokenInfo]:
    """Enqueue a READY continuation; return (work_item_id, token).

    ``lineage_path`` (spec §6.2): the claim guard authenticates a staged
    group-loss spec against the CLAIMED item's own lineage_path, so tests
    staging a loss must enqueue one carrying the matching frame.
    """
    row, token = setup.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
        source_node_id=setup.source_node_id,
        row_index=sequence,
        data={"id": sequence},
        source_row_index=sequence,
        ingest_sequence=sequence,
    )
    item = scheduler.enqueue_ready(
        member_token=leader_coordination_token(setup.factory, setup.run_id).membership,
        token_id=token.token_id,
        row_id=row.row_id,
        node_id=NODE_ID,
        step_index=1,
        ingest_sequence=sequence,
        row_payload_json=_PAYLOAD,
        lineage_path=lineage_path,
    )
    token_info = TokenInfo(row_id=row.row_id, token_id=token.token_id, row_data=PipelineRow({"id": sequence}, _CONTRACT))
    return item.work_item_id, token_info


def _unscheduled_work_item(setup: RecorderSetup, *, sequence: int, collector_name: CollectorName | None = None) -> WorkItem:
    row, token = setup.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
        source_node_id=setup.source_node_id,
        row_index=sequence,
        data={"id": sequence},
        source_row_index=sequence,
        ingest_sequence=sequence,
    )
    # A collector cursor always accompanies an EXPAND member (the compound
    # barrier_key is derived from the cursor AND the innermost EXPAND frame).
    lineage_path = (
        () if collector_name is None else (LineageFrame(kind=FrameKind.EXPAND, group_id=f"eg-{sequence}", member_key=token.token_id),)
    )
    if collector_name is not None:
        # A real expansion mints its group record with its frames; the
        # barrier key reads that record for the member's frame.
        opener = setup.data_flow.create_token(row.row_id, coordination_token=leader_coordination_token(setup.factory, setup.run_id))
        ensure_expand_group_record(setup.factory, run_id=setup.run_id, group_id=f"eg-{sequence}", opener_token_id=opener.token_id)
    return WorkItem(
        token=TokenInfo(
            row_id=row.row_id, token_id=token.token_id, row_data=PipelineRow({"id": sequence}, _CONTRACT), lineage_path=lineage_path
        ),
        current_node_id=NodeID(NODE_ID),
        collector_name=collector_name,
    )


def _park_pending_sink(
    setup: RecorderSetup,
    scheduler: _RecordingScheduler,
    clock: MockClock,
    *,
    sequence: int,
    owner: str = CRASHED_OWNER,
) -> tuple[str, TokenInfo]:
    """Claim a READY row under ``owner`` and park it PENDING_SINK (crash image)."""
    work_item_id, token = _enqueue_ready(setup, scheduler, clock, sequence=sequence)
    claimed = scheduler.claim_ready(
        member_token=member_token_for(setup.db.engine, run_id=setup.run_id, worker_id=owner),
        lease_owner=owner,
        lease_seconds=300,
    )
    assert claimed is not None and claimed.work_item_id == work_item_id
    scheduler.mark_pending_sink(
        member_token=member_token_for(setup.db.engine, run_id=setup.run_id, worker_id=owner),
        work_item_id=work_item_id,
        row_payload_json=_PAYLOAD,
        sink_name="default",
        outcome=TerminalOutcome.SUCCESS.value,
        path=TerminalPath.DEFAULT_FLOW.value,
        error_hash=None,
        error_message=None,
        expected_lease_owner=owner,
    )
    return work_item_id, token


def _lease_a_parked_row(setup: RecorderSetup, work_item_id: str, token: TokenInfo) -> None:
    """Give a parked row to CRASHED_OWNER for its sink write, under a lease that still runs."""
    setup.execution.record_completed_node_state(
        token_id=token.token_id,
        node_id=setup.source_node_id,
        step_index=0,
        input_data=token.row_data.to_dict(),
        output_data=token.row_data.to_dict(),
        duration_ms=0.0,
        coordination_token=setup.coordination_token,
    )
    with setup.db.engine.begin() as conn:
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.work_item_id == work_item_id)
            .values(status=TokenWorkStatus.LEASED.value, lease_owner=CRASHED_OWNER, lease_expires_at=datetime.now(UTC) + timedelta(hours=1))
        )


def _row_status(setup: RecorderSetup, work_item_id: str) -> tuple[str, str | None]:
    with setup.db.engine.connect() as conn:
        return conn.execute(  # type: ignore[return-value]
            select(token_work_items_table.c.status, token_work_items_table.c.lease_owner).where(
                token_work_items_table.c.work_item_id == work_item_id
            )
        ).one()


def _durable_claim_image(
    setup: RecorderSetup,
    work_item_id: str,
) -> tuple[dict[str, Any], tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    """Item plus both event planes a clean-abandon path must not mutate."""
    with setup.db.engine.connect() as conn:
        item = dict(
            conn.execute(select(token_work_items_table).where(token_work_items_table.c.work_item_id == work_item_id)).mappings().one()
        )
        scheduler_events = tuple(
            dict(row)
            for row in conn.execute(
                select(scheduler_events_table)
                .where(scheduler_events_table.c.run_id == setup.run_id)
                .order_by(scheduler_events_table.c.event_id)
            ).mappings()
        )
        coordination_events = tuple(
            dict(row)
            for row in conn.execute(
                select(run_coordination_events_table)
                .where(run_coordination_events_table.c.run_id == setup.run_id)
                .order_by(run_coordination_events_table.c.event_id)
            ).mappings()
        )
    return item, scheduler_events, coordination_events


def _sink_bound_result(token: TokenInfo) -> RowResult:
    return RowResult(
        token=token,
        final_data=token.row_data,
        outcome=TerminalOutcome.SUCCESS,
        path=TerminalPath.DEFAULT_FLOW,
        sink_name="default",
    )


def _error_sink_bound_result(setup: RecorderSetup, token: TokenInfo, ctx: PluginContext, edge_id: str) -> RowResult:
    from elspeth.engine.executors.transform import TransformExecutor
    from tests.fixtures.plugins import FailTransform

    # Let the actual claim own the failed attempt, error and DIVERT. Keep the
    # executor's transform span separate from the row-span observer.
    transform = FailTransform("handled transform failure", name="transform", on_error="errors")
    transform.node_id = NODE_ID
    transform.on_start(ctx)
    executor = TransformExecutor(
        execution=setup.execution,
        data_flow=setup.data_flow,
        span_factory=SpanFactory(),
        step_resolver=lambda _: ctx.require_work_item().step_index,
        error_edge_ids={NodeID(NODE_ID): edge_id},
        check_coordination_latch=None,
        stop_cause=None,
    )
    result, token, sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)
    assert sink == "errors"
    assert result.recorded_reason is not None and result.pending_decision is not None
    return RowResult(
        token=token,
        final_data=token.row_data,
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.ON_ERROR_ROUTED,
        sink_name=sink,
        error=FailureInfo.from_recorded(result.recorded_reason),
        pending_decision=result.pending_decision,
    )


def _dropped_result(token: TokenInfo) -> RowResult:
    """Non-sink terminal result: drives the mark_terminal disposition arm."""
    return RowResult(token=token, final_data=token.row_data, outcome=TerminalOutcome.SUCCESS, path=TerminalPath.FILTER_DROPPED)


def _failed_result(token: TokenInfo) -> RowResult:
    """Claimed-token FAILURE result: drives the mark_failed disposition arm."""
    return RowResult(token=token, final_data=token.row_data, outcome=TerminalOutcome.FAILURE, path=TerminalPath.UNROUTED)


def test_recovery_drain_recovers_parked_pending_sinks_before_claiming_ready() -> None:
    """drain_scheduled_work: recover -> terminalize -> claim_pending_sink run
    BEFORE the first claim_ready; the reconstructed result is pending-sink
    tagged and the row is re-leased (NOT terminalized) under this worker."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    _register_worker(setup, CRASHED_OWNER)
    parked_item_id, parked_token = _park_pending_sink(setup, spy, clock, sequence=0)
    ready_item_id, ready_token = _enqueue_ready(setup, spy, clock, sequence=1)

    def fake_process(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        return _dropped_result(kwargs["token"]), []

    spy.calls.clear()
    with patch.object(processor, "_process_single_token", new=fake_process):
        results = processor.drain_scheduled_work(_ctx(setup))

    verbs = spy.verbs()
    first_claim_ready = verbs.index("claim_ready")
    first_pending_claim = verbs.index("claim_pending_sink")
    assert first_pending_claim < first_claim_ready, "pending-sink recovery must run before the claim_ready loop"
    assert verbs.index("recover_expired_leases") < first_pending_claim
    assert verbs.index("terminalize_pending_sinks_with_terminal_outcomes") < first_pending_claim

    by_token = {result.token.token_id: result for result in results}
    recovered = by_token[parked_token.token_id]
    assert recovered.scheduler_pending_sink is True
    assert recovered.outcome is TerminalOutcome.SUCCESS
    assert recovered.path is TerminalPath.DEFAULT_FLOW
    assert recovered.sink_name == "default"
    assert recovered.error is None

    # Re-leased under THIS worker; terminalization is deferred to the
    # post-sink callback (mark_sink_bound_scheduler_terminal), not the drain.
    status, owner = _row_status(setup, parked_item_id)
    assert status == TokenWorkStatus.LEASED.value
    assert owner == LEADER_OWNER

    # The READY row was processed and terminalized in the same drain.
    assert by_token[ready_token.token_id].path is TerminalPath.FILTER_DROPPED
    status, _owner = _row_status(setup, ready_item_id)
    assert status == TokenWorkStatus.TERMINAL.value


@pytest.mark.parametrize("waiting", [2, 6])
def test_recovery_repairs_waiting_sink_rows_once_whatever_their_number(waiting: int) -> None:
    """The repair reads every waiting row, so it must not run again for each claim."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    _register_worker(setup, CRASHED_OWNER)
    parked = [_park_pending_sink(setup, spy, clock, sequence=i)[1] for i in range(waiting)]

    spy.calls.clear()
    results = processor.drain_scheduled_work(_ctx(setup))

    assert [result.token.token_id for result in results] == [token.token_id for token in parked]
    # The last claim finds nothing, and the last sweep frees nothing, so no claim follows it.
    assert len(spy.calls_for("claim_pending_sink")) == waiting + 1
    assert len(spy.calls_for("terminalize_pending_sinks_with_terminal_outcomes")) == 1


def test_recovery_repairs_a_written_row_whose_dead_worker_loses_its_lease_during_the_drain() -> None:
    """The sink wrote the row and its worker died before the handoff mark. Its
    lease expires after the first repair: the row is repaired, never written again."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    _register_worker(setup, CRASHED_OWNER)
    _waiting_id, waiting = _park_pending_sink(setup, spy, clock, sequence=0)
    written_id, written = _park_pending_sink(setup, spy, clock, sequence=1)
    _lease_a_parked_row(setup, written_id, written)
    items = token_work_items_table.c
    with setup.db.engine.begin() as conn:
        conn.execute(
            insert(token_outcomes_table).values(
                outcome_id="outcome-written",
                run_id=setup.run_id,
                token_id=written.token_id,
                outcome=TerminalOutcome.SUCCESS.value,
                path=TerminalPath.DEFAULT_FLOW.value,
                completed=1,
                recorded_at=datetime.now(UTC),
                sink_name="default",
            )
        )
    claim = spy.claim_pending_sink

    def claim_then_lose_the_worker(**kwargs: Any) -> Any:
        claimed = claim(**kwargs)
        long_ago = datetime.now(UTC) - timedelta(days=1)
        with setup.db.engine.begin() as conn:
            conn.execute(
                update(token_work_items_table)
                .where(items.work_item_id == written_id, items.status == TokenWorkStatus.LEASED.value)
                .values(lease_expires_at=long_ago)
            )
            conn.execute(
                update(run_workers_table).where(run_workers_table.c.worker_id == CRASHED_OWNER).values(heartbeat_expires_at=long_ago)
            )
        return claimed

    with patch.object(spy, "claim_pending_sink", new=claim_then_lose_the_worker):
        results = processor.drain_scheduled_work(_ctx(setup))

    assert [result.token.token_id for result in results] == [waiting.token_id]
    assert _row_status(setup, written_id)[0] == TokenWorkStatus.TERMINAL.value


def test_recovery_takes_the_row_of_a_dead_worker_whose_lease_expires_during_the_last_repair() -> None:
    """A pass that only repairs written rows claims nothing, and still sweeps once more before it ends."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    _register_worker(setup, CRASHED_OWNER)
    written_id, written = _park_pending_sink(setup, spy, clock, sequence=0)
    held_id, held = _park_pending_sink(setup, spy, clock, sequence=1)
    _lease_a_parked_row(setup, held_id, held)
    with setup.db.engine.begin() as conn:
        conn.execute(
            insert(token_outcomes_table).values(
                outcome_id="outcome-written",
                run_id=setup.run_id,
                token_id=written.token_id,
                outcome=TerminalOutcome.SUCCESS.value,
                path=TerminalPath.DEFAULT_FLOW.value,
                completed=1,
                recorded_at=datetime.now(UTC),
                sink_name="default",
            )
        )
    repair = spy.terminalize_pending_sinks_with_terminal_outcomes
    repairs: list[Any] = []

    def repair_then_lose_the_worker(**kwargs: Any) -> Any:
        repairs.append(repair(**kwargs))
        if len(repairs) == 1:
            assert repairs[0]
            expire_lease(setup.db.engine, held_id, seconds_ago=86_400)
            expire_worker(setup.db.engine, CRASHED_OWNER, seconds_ago=86_400)
        return repairs[-1]

    with patch.object(spy, "terminalize_pending_sinks_with_terminal_outcomes", new=repair_then_lose_the_worker):
        results = processor.drain_scheduled_work(_ctx(setup))

    assert [result.token.token_id for result in results] == [held.token_id]
    assert _row_status(setup, written_id)[0] == TokenWorkStatus.TERMINAL.value


@pytest.mark.parametrize("stopped", [False, True], ids=["running", "stopped-meanwhile"])
@pytest.mark.parametrize("waiting", [1, 3])
def test_recovery_takes_the_row_of_a_dead_worker_whose_lease_expires_during_the_last_claim(waiting: int, stopped: bool) -> None:
    """After a stop nothing else sweeps, so the pass that claims the waiting rows must take this one too."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    _register_worker(setup, CRASHED_OWNER)
    rows = [_park_pending_sink(setup, spy, clock, sequence=i) for i in range(waiting + 1)]
    held_id, held = rows[-1]
    _lease_a_parked_row(setup, held_id, held)
    ctx = _ctx(setup)
    ctx.shutdown_event = Event()
    claim = spy.claim_pending_sink
    claims = 0

    def claim_then_lose_the_worker(**kwargs: Any) -> Any:
        nonlocal claims
        claimed = claim(**kwargs)
        claims += 1
        if claims == waiting:
            expire_lease(setup.db.engine, held_id, seconds_ago=86_400)
            expire_worker(setup.db.engine, CRASHED_OWNER, seconds_ago=86_400)
            if stopped:
                ctx.shutdown_event.set()
        return claimed

    with patch.object(spy, "claim_pending_sink", new=claim_then_lose_the_worker):
        results = processor.drain_scheduled_work(ctx)

    assert [result.token.token_id for result in results] == [token.token_id for _id, token in rows]


@pytest.mark.parametrize(
    ("waiting", "seconds_per_claim", "sweeps"),
    [
        (0, 0.0, 1),
        (1, 0.0, 2),
        (6, 0.0, 2),
        (6, 1.0, 3),  # Before the first claim, after five seconds, and after the last claim.
        (3, PENDING_SINK_SWEEP_SECONDS, 4),  # Never more than one before each look for a row.
    ],
)
def test_recovery_sweeps_expired_leases_by_time_and_once_at_the_end(waiting: int, seconds_per_claim: float, sweeps: int) -> None:
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    _register_worker(setup, CRASHED_OWNER)
    for i in range(waiting):
        _park_pending_sink(setup, spy, clock, sequence=i)
    claim = spy.claim_pending_sink

    def slow_claim(**kwargs: Any) -> Any:
        clock.advance(seconds_per_claim)
        return claim(**kwargs)

    spy.calls.clear()
    results: list[RowResult] = []
    with patch.object(spy, "claim_pending_sink", new=slow_claim):
        processor._scheduler_drain._drain_preexisting_pending_sinks(results)

    assert len(results) == waiting
    assert len(spy.calls_for("recover_expired_leases")) == sweeps <= waiting + 1


def test_recovery_statements_per_waiting_row() -> None:
    """A quick waiting row costs its claim and its restore, and no sweep."""
    counts = {}
    for waiting in (2, 4, 6):
        processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
        _register_worker(setup, CRASHED_OWNER)
        for i in range(waiting):
            _park_pending_sink(setup, spy, clock, sequence=i)
        statements: list[str] = []

        def note(_conn: Any, _cursor: Any, statement: str, *_rest: Any, into: list[str] = statements) -> None:
            into.append(statement)

        event.listen(setup.db.engine, "before_cursor_execute", note)
        processor._scheduler_drain._drain_preexisting_pending_sinks([])
        event.remove(setup.db.engine, "before_cursor_execute", note)
        counts[waiting] = len(statements)

    # A run without stored files reads its mode at the lock and again at the claim.
    assert counts[6] - counts[4] == counts[4] - counts[2] == 2 * 21, counts


def test_recovery_notices_a_lost_leadership_at_the_next_claim() -> None:
    """No sweep runs between two quick claims, so the claim itself refuses a leader that was replaced."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    _register_worker(setup, CRASHED_OWNER)
    for i in range(3):
        _park_pending_sink(setup, spy, clock, sequence=i)
    claim = spy.claim_pending_sink

    def claim_then_lose_the_seat(**kwargs: Any) -> Any:
        claimed = claim(**kwargs)
        expire_leader_seat(setup.db, setup.run_id)
        setup.factory.run_coordination.acquire_run_leadership(
            run_id=setup.run_id, worker_id="successor", window_seconds=300, entry_point="resume"
        )
        return claimed

    spy.calls.clear()
    results: list[RowResult] = []
    with patch.object(spy, "claim_pending_sink", new=claim_then_lose_the_seat), pytest.raises(RunLeadershipLostError):
        processor._scheduler_drain._drain_preexisting_pending_sinks(results)

    assert len(results) == 1
    assert len(spy.calls_for("claim_pending_sink")) == 2
    assert len(spy.calls_for("recover_expired_leases")) == 1


def _end_leases_after_claim(
    setup: RecorderSetup, spy: _RecordingScheduler, number: int, *owners: str, then: Callable[[], None] = lambda: None
) -> Any:
    """A claim verb that ends every lease of ``owners`` once ``number`` rows are claimed, and their membership if not the leader's."""
    claim, claimed_ids = spy.claim_pending_sink, []

    def claim_then_end(**kwargs: Any) -> Any:
        claimed = claim(**kwargs)
        claimed_ids.append(claimed)
        if len(claimed_ids) == number:
            long_ago = datetime.now(UTC) - timedelta(days=1)
            items, workers = token_work_items_table.c, run_workers_table.c
            with setup.db.engine.begin() as conn:
                ended = conn.execute(
                    update(token_work_items_table)
                    .where(items.status == TokenWorkStatus.LEASED.value, items.lease_owner.in_(owners))
                    .values(lease_expires_at=long_ago)
                )
                assert ended.rowcount
                conn.execute(
                    update(run_workers_table)
                    .where(workers.worker_id.in_(owners), workers.worker_id != LEADER_OWNER)
                    .values(heartbeat_expires_at=long_ago)
                )
            then()
        return claimed

    return patch.object(spy, "claim_pending_sink", new=claim_then_end)


@pytest.mark.parametrize("dead_worker", ["a-dead-worker", "z-dead-worker"], ids=["name-below-the-leader", "name-above-the-leader"])
def test_recovery_finds_a_row_whose_worker_dies_between_two_sweeps(dead_worker: str) -> None:
    assert sorted(["a-dead-worker", LEADER_OWNER, "z-dead-worker"]) == ["a-dead-worker", LEADER_OWNER, "z-dead-worker"]
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    _register_worker(setup, CRASHED_OWNER)
    _register_worker(setup, dead_worker)
    parked = [_park_pending_sink(setup, spy, clock, sequence=i) for i in range(4)]
    held_id, held = parked[1]
    with setup.db.engine.begin() as conn:
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.work_item_id == held_id)
            .values(status=TokenWorkStatus.LEASED.value, lease_owner=dead_worker, lease_expires_at=datetime.now(UTC) + timedelta(hours=1))
        )

    results: list[RowResult] = []
    with _end_leases_after_claim(setup, spy, 1, dead_worker):
        processor._scheduler_drain._drain_preexisting_pending_sinks(results)

    others = [token.token_id for work_item_id, token in parked if work_item_id != held_id]
    assert [result.token.token_id for result in results] == [*others, held.token_id]


def test_recovery_claims_a_row_once_when_its_own_lease_ends_during_the_drain() -> None:
    """The rows stay with this worker until it writes them, however long the drain takes."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    _register_worker(setup, CRASHED_OWNER)
    parked = [_park_pending_sink(setup, spy, clock, sequence=i) for i in range(8)]
    spy.calls.clear()

    # The next sweep is due at once, so it meets the ended leases while rows still wait.
    with _end_leases_after_claim(setup, spy, 5, LEADER_OWNER, then=lambda: clock.advance(PENDING_SINK_SWEEP_SECONDS)):
        results = processor.drain_scheduled_work(_ctx(setup))

    assert len(spy.calls_for("recover_expired_leases")) >= 3
    assert [result.token.token_id for result in results] == [token.token_id for _work_item_id, token in parked]
    held = (TokenWorkStatus.LEASED.value, LEADER_OWNER)
    assert {tuple(_row_status(setup, work_item_id)) for work_item_id, _token in parked} == {held}


def test_eof_claims_all_ready_continuations_without_recovering_pending_sinks() -> None:
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    _register_worker(setup, CRASHED_OWNER)
    parked, _ = _park_pending_sink(setup, spy, clock, sequence=0)
    ready = [_enqueue_ready(setup, spy, clock, sequence=i) for i in (1, 2)]

    def fake_process(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        return _dropped_result(kwargs["token"]), []

    spy.calls.clear()
    with patch.object(processor, "_process_single_token", new=fake_process):
        results = processor.drain_ready_continuations(_ctx(setup))

    assert [result.token.token_id for result in results] == [token.token_id for _, token in ready]
    assert "claim_pending_sink" not in spy.verbs()
    assert _row_status(setup, parked)[0] == TokenWorkStatus.PENDING_SINK.value


def test_recovery_drain_requires_token_before_lease_recovery() -> None:
    """A tokenless leader cannot construct a processor or reach recovery."""
    with pytest.raises(OrchestrationInvariantError, match="requires leadership authority"):
        _build(lease_owner=None, register_leader=None)


def test_barrier_intake_pass_entry_refuses_a_stale_pending_group_loss() -> None:
    """Ruling 44 (R2): take_pending_group_losses() — the callable every
    barrier-intake-pass arm now drains through (Ruling 43) — has no frame
    authentication against a claimed token, unlike take_claim_group_losses.
    That is safe only because nothing is staged when an out-of-claim arm
    runs; this was true by construction across Rulings 38/39/42/43 but
    never actually asserted. A stale spec left behind by an in-claim path
    that staged without draining before releasing its claim must be loud at
    the very next intake pass, not silently swept up by the next
    out-of-claim drain."""
    processor, spy, setup, _clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    processor._pending_group_losses.append(
        GroupLossSpec(
            closer_name="merge",
            group_id="fg-merge",
            member_key="left",
            token_id="tok-stale",
            reason="leaked across a claim boundary",
        )
    )

    spy.calls.clear()
    with pytest.raises(OrchestrationInvariantError, match="Barrier-intake pass entry"):
        processor.drain_scheduled_work(_ctx(setup))

    # The guard fires before any claim is attempted.
    assert spy.calls_for("claim_ready") == []


def test_sink_bound_result_parks_pending_sink_with_fenced_owner_and_tags_result() -> None:
    """A sink-bound success parks the claim PENDING_SINK: lease owner kept,
    membership fence worker_id threaded, parked metadata mirrors the result,
    and the returned result is tagged scheduler_pending_sink=True."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER)
    work_item_id, _token = _enqueue_ready(setup, spy, clock, sequence=0)

    def fake_process(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        return _sink_bound_result(kwargs["token"]), []

    spy.calls.clear()
    with patch.object(processor, "_process_single_token", new=fake_process):
        results = processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    assert len(results) == 1
    assert results[0].scheduler_pending_sink is True

    parks = spy.calls_for("mark_pending_sink")
    assert len(parks) == 1
    park = parks[0]
    assert park["work_item_id"] == work_item_id
    assert park["expected_lease_owner"] == LEADER_OWNER
    assert park["member_token"] == leader_coordination_token(setup.factory, setup.run_id).membership
    assert park["sink_name"] == "default"
    assert park["outcome"] == TerminalOutcome.SUCCESS.value
    assert park["path"] == TerminalPath.DEFAULT_FLOW.value
    assert park["error_hash"] is None
    assert park["error_message"] is None

    assert spy.calls_for("mark_terminal") == []
    assert spy.calls_for("mark_failed") == []
    status, owner = _row_status(setup, work_item_id)
    assert status == TokenWorkStatus.PENDING_SINK.value
    assert owner == LEADER_OWNER, "mark_pending_sink keeps the claimant's lease_owner"


def test_claimed_token_failure_marks_failed_with_fence() -> None:
    """A claimed-token FAILURE (non-sink-bound) drives mark_failed with the
    proven lease owner and the membership-fence worker_id."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER)
    work_item_id, _token = _enqueue_ready(setup, spy, clock, sequence=0)

    def fake_process(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        return _failed_result(kwargs["token"]), []

    spy.calls.clear()
    with patch.object(processor, "_process_single_token", new=fake_process):
        results = processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    assert len(results) == 1
    assert results[0].outcome is TerminalOutcome.FAILURE

    fails = spy.calls_for("mark_failed")
    assert len(fails) == 1
    assert fails[0]["work_item_id"] == work_item_id
    assert fails[0]["expected_lease_owner"] == LEADER_OWNER
    assert fails[0]["member_token"] == leader_coordination_token(setup.factory, setup.run_id).membership
    assert spy.calls_for("mark_pending_sink") == []
    assert spy.calls_for("mark_terminal") == []
    status, _owner = _row_status(setup, work_item_id)
    assert status == TokenWorkStatus.FAILED.value


def test_error_sink_pending_disposition_marks_row_span_error() -> None:
    """A handled failure is an ERROR row even when durably routed to an error sink."""
    from elspeth.contracts.enums import error_edge_label

    events: list[EngineSpanCompleted] = []
    spans = SpanFactory(telemetry_emit=events.append)
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, span_factory=spans)
    sink = register_test_node(setup.data_flow, setup.run_id, "errors", node_type=NodeType.SINK, plugin_name="csv")
    edge = setup.data_flow.register_edge(
        NODE_ID, sink, error_edge_label("transform"), RoutingMode.DIVERT, coordination_token=setup.coordination_token
    )
    ctx = PluginContext(
        run_id=setup.run_id,
        config={},
        coordination_token=setup.coordination_token,
        landscape=setup.factory.plugin_audit_writer(),
    )
    work_item_id, _token = _enqueue_ready(setup, spy, clock, sequence=1)

    def handled_failure(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        return _error_sink_bound_result(setup, kwargs["token"], kwargs["ctx"], edge.edge_id), []

    with (
        spans.trace_scope(setup.run_id, datetime.now(UTC)),
        patch.object(
            processor,
            "_process_single_token",
            new=handled_failure,
        ),
    ):
        processor._drain_scheduler_claims(ctx=ctx, pending_items={}, recover_pending_sinks=False)

    status, _owner = _row_status(setup, work_item_id)
    assert status == TokenWorkStatus.PENDING_SINK.value
    parked, _, _ = _durable_claim_image(setup, work_item_id)
    (error,) = setup.data_flow.get_transform_errors_for_run(setup.run_id)
    (route,) = setup.query.get_all_routing_events_for_run(setup.run_id)
    assert route.mode is RoutingMode.DIVERT and route.edge_id == edge.edge_id
    assert parked["pending_decision_ref"] == error.error_id
    assert parked["pending_decision_state_id"] == route.state_id
    assert len(events) == 1
    assert events[0].name is EngineSpanName.ROW
    assert events[0].status is EngineSpanStatus.ERROR
    assert events[0].exception_type == "RowResultError"


def test_failed_disposition_marks_row_span_error() -> None:
    """A handled failure is an ERROR row after its ordinary FAILED disposition commits."""
    events: list[EngineSpanCompleted] = []
    spans = SpanFactory(telemetry_emit=events.append)
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, span_factory=spans)
    work_item_id, _token = _enqueue_ready(setup, spy, clock, sequence=0)

    def handled_failure(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        return _failed_result(kwargs["token"]), []

    with (
        spans.trace_scope(setup.run_id, datetime.now(UTC)),
        patch.object(
            processor,
            "_process_single_token",
            new=handled_failure,
        ),
    ):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    status, _owner = _row_status(setup, work_item_id)
    assert status == TokenWorkStatus.FAILED.value
    assert len(events) == 1
    assert events[0].name is EngineSpanName.ROW
    assert events[0].status is EngineSpanStatus.ERROR
    assert events[0].exception_type == "RowResultError"


def test_non_sink_terminal_uses_membership_derived_from_leader() -> None:
    """An omitted lease owner derives the registered leader's membership."""
    processor, spy, setup, clock = _build(lease_owner=None)
    work_item_id, _token = _enqueue_ready(setup, spy, clock, sequence=0)

    def fake_process(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        return _dropped_result(kwargs["token"]), []

    spy.calls.clear()
    with patch.object(processor, "_process_single_token", new=fake_process):
        results = processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    assert len(results) == 1
    terms = spy.calls_for("mark_terminal")
    assert len(terms) == 1
    assert terms[0]["work_item_id"] == work_item_id
    assert terms[0]["expected_lease_owner"] == processor._scheduler_lease_owner
    assert terms[0]["member_token"] == leader_coordination_token(setup.factory, setup.run_id).membership
    status, _owner = _row_status(setup, work_item_id)
    assert status == TokenWorkStatus.TERMINAL.value


def test_child_ready_enqueue_rolls_back_when_parent_terminal_event_fails() -> None:
    """TS-00 children and the parent TS-08 disposition are one commit.

    A process can die at any statement boundary.  Model the durable failure
    point by rejecting the parent's scheduler event after its row UPDATE.  No
    child READY row or ENQUEUE event may survive while the parent lease stays
    reprocessable.
    """
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER)
    parent_work_item_id, _parent_token = _enqueue_ready(setup, spy, clock, sequence=0)
    child_item = _unscheduled_work_item(setup, sequence=1)

    def produce_child(**kwargs: Any) -> tuple[RowResult, list[WorkItem]]:
        return _dropped_result(kwargs["token"]), [child_item]

    real_record = setup.factory.scheduler.events.record

    def reject_parent_terminal_event(conn: Any, *, event_type: SchedulerEventType, **kwargs: Any) -> None:
        if event_type is SchedulerEventType.MARK_TERMINAL:
            raise RuntimeError("injected parent terminal event failure")
        real_record(conn, event_type=event_type, **kwargs)

    with (
        patch.object(processor, "_process_single_token", new=produce_child),
        patch.object(setup.factory.scheduler.events, "record", new=reject_parent_terminal_event),
        pytest.raises(RuntimeError, match="injected parent terminal event failure"),
    ):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    with setup.db.engine.connect() as conn:
        parent_status = conn.execute(
            select(token_work_items_table.c.status).where(token_work_items_table.c.work_item_id == parent_work_item_id)
        ).scalar_one()
        child_rows = conn.execute(
            select(token_work_items_table.c.work_item_id).where(
                token_work_items_table.c.run_id == setup.run_id,
                token_work_items_table.c.token_id == child_item.token.token_id,
            )
        ).all()
        child_events = conn.execute(
            select(scheduler_events_table.c.event_id).where(
                scheduler_events_table.c.run_id == setup.run_id,
                scheduler_events_table.c.token_id == child_item.token.token_id,
            )
        ).all()

    assert parent_status == TokenWorkStatus.LEASED.value
    assert child_rows == []
    assert child_events == []


def test_row_span_covers_terminal_disposition_failure() -> None:
    """A durable disposition write is part of the claimed row operation."""
    events: list[EngineSpanCompleted] = []
    spans = SpanFactory(telemetry_emit=events.append)
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, span_factory=spans)
    _work_item_id, _parent_token = _enqueue_ready(setup, spy, clock, sequence=0)

    def dropped(**kwargs: Any) -> tuple[RowResult, list[WorkItem]]:
        return _dropped_result(kwargs["token"]), []

    real_record = setup.factory.scheduler.events.record

    def reject_terminal_event(conn: Any, *, event_type: SchedulerEventType, **kwargs: Any) -> None:
        if event_type is SchedulerEventType.MARK_TERMINAL:
            raise RuntimeError("injected row disposition failure")
        real_record(conn, event_type=event_type, **kwargs)

    with (
        spans.trace_scope(setup.run_id, datetime.now(UTC)),
        patch.object(processor, "_process_single_token", new=dropped),
        patch.object(setup.factory.scheduler.events, "record", new=reject_terminal_event),
        pytest.raises(RuntimeError, match="injected row disposition failure"),
    ):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    assert len(events) == 1
    assert events[0].name is EngineSpanName.ROW
    assert events[0].status is EngineSpanStatus.ERROR
    assert events[0].exception_type == "RuntimeError"


def test_child_and_parent_disposition_roll_back_when_branch_loss_write_fails() -> None:
    """The child, parent event, and §6.2 loss share one commit boundary."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER)
    loss_frame = LineageFrame(kind=FrameKind.FORK, group_id="fg-merge", member_key="left")
    parent_work_item_id, parent_token = _enqueue_ready(setup, spy, clock, sequence=0, lineage_path=(loss_frame,))
    child_item = _unscheduled_work_item(setup, sequence=1)

    def produce_child(**kwargs: Any) -> tuple[RowResult, list[WorkItem]]:
        # Staged HERE, inside the simulated processing of the claimed item —
        # matching real production ordering (Ruling 44's barrier-intake-pass
        # entry guard now refuses a loss staged before this iteration's
        # intake pass has even run).
        processor._pending_group_losses.append(
            GroupLossSpec(
                closer_name="merge",
                group_id=loss_frame.group_id,
                member_key=loss_frame.member_key,
                token_id=parent_token.token_id,
                reason="test branch loss",
            )
        )
        return _dropped_result(kwargs["token"]), [child_item]

    with (
        patch.object(processor, "_process_single_token", new=produce_child),
        patch(
            "elspeth.core.landscape.scheduler.dispositions.record_group_losses",
            side_effect=RuntimeError("injected branch-loss write failure"),
        ),
        pytest.raises(RuntimeError, match="injected branch-loss write failure"),
    ):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    with setup.db.engine.connect() as conn:
        parent_status = conn.execute(
            select(token_work_items_table.c.status).where(token_work_items_table.c.work_item_id == parent_work_item_id)
        ).scalar_one()
        child_rows = conn.execute(
            select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.token_id == child_item.token.token_id)
        ).all()
        parent_terminal_events = conn.execute(
            select(scheduler_events_table.c.event_id).where(
                scheduler_events_table.c.token_id == parent_token.token_id,
                scheduler_events_table.c.event_type == SchedulerEventType.MARK_TERMINAL.value,
            )
        ).all()

    assert parent_status == TokenWorkStatus.LEASED.value
    assert child_rows == []
    assert parent_terminal_events == []


@pytest.mark.parametrize(
    ("parent_result", "rejected_event"),
    [
        pytest.param(_failed_result, SchedulerEventType.MARK_FAILED, id="failed"),
        pytest.param(_sink_bound_result, SchedulerEventType.MARK_PENDING_SINK, id="pending-sink"),
    ],
)
def test_child_ready_enqueue_rolls_back_when_nonterminal_parent_event_fails(
    parent_result: Any,
    rejected_event: SchedulerEventType,
) -> None:
    """TS-00 children share the TS-09/TS-10 parent commit boundary."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER)
    parent_work_item_id, _parent_token = _enqueue_ready(setup, spy, clock, sequence=0)
    child_item = _unscheduled_work_item(setup, sequence=1)

    def produce_child(**kwargs: Any) -> tuple[RowResult, list[WorkItem]]:
        return parent_result(kwargs["token"]), [child_item]

    real_record = setup.factory.scheduler.events.record

    def reject_parent_event(conn: Any, *, event_type: SchedulerEventType, **kwargs: Any) -> None:
        if event_type is rejected_event:
            raise RuntimeError("injected parent disposition event failure")
        real_record(conn, event_type=event_type, **kwargs)

    with (
        patch.object(processor, "_process_single_token", new=produce_child),
        patch.object(setup.factory.scheduler.events, "record", new=reject_parent_event),
        pytest.raises(RuntimeError, match="injected parent disposition event failure"),
    ):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    with setup.db.engine.connect() as conn:
        parent_status = conn.execute(
            select(token_work_items_table.c.status).where(token_work_items_table.c.work_item_id == parent_work_item_id)
        ).scalar_one()
        child_rows = conn.execute(
            select(token_work_items_table.c.work_item_id).where(
                token_work_items_table.c.run_id == setup.run_id,
                token_work_items_table.c.token_id == child_item.token.token_id,
            )
        ).all()
        child_events = conn.execute(
            select(scheduler_events_table.c.event_id).where(
                scheduler_events_table.c.run_id == setup.run_id,
                scheduler_events_table.c.token_id == child_item.token.token_id,
            )
        ).all()

    assert parent_status == TokenWorkStatus.LEASED.value
    assert child_rows == []
    assert child_events == []


def test_expansion_restart_reuses_children_and_delivers_each_once() -> None:
    """Crash/restart proof for the production expansion and scheduler seams."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    parent_work_item_id, parent_token = _enqueue_ready(setup, spy, clock, sequence=1)
    parent_calls = 0
    child_calls: dict[str, int] = {}
    expansion_ids_by_attempt: list[tuple[str, ...]] = []

    def expand_parent_or_finish_child(**kwargs: Any) -> tuple[RowResult, list[WorkItem]]:
        nonlocal parent_calls
        token = cast(TokenInfo, kwargs["token"])
        if token.token_id != parent_token.token_id:
            child_calls[token.token_id] = child_calls.get(token.token_id, 0) + 1
            return _dropped_result(token), []

        parent_calls += 1
        payloads = ({"item": 1}, {"item": 2})
        children, _expand_group_id = setup.data_flow.expand_token(
            member_token=kwargs["ctx"].require_member_token(),
            work_item=kwargs["ctx"].require_work_item(),
            parent_ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
            row_id=token.row_id,
            child_payloads=payloads,
            output_contract=_CONTRACT,
            step_in_pipeline=1,
        )
        expansion_ids_by_attempt.append(tuple(child.token_id for child in children))
        child_items = [
            WorkItem(
                token=TokenInfo(
                    row_id=child.row_id,
                    token_id=child.token_id,
                    row_data=PipelineRow(payload, _CONTRACT),
                    lineage_path=child.lineage_path,
                ),
                current_node_id=NodeID(NODE_ID),
            )
            for child, payload in zip(children, payloads, strict=True)
        ]
        return _dropped_result(token), child_items

    real_record = setup.factory.scheduler.events.record

    def reject_first_parent_event(conn: Any, *, event_type: SchedulerEventType, **kwargs: Any) -> None:
        if event_type is SchedulerEventType.MARK_TERMINAL:
            raise RuntimeError("injected crash before parent scheduler commit")
        real_record(conn, event_type=event_type, **kwargs)

    with (
        patch.object(processor, "_process_single_token", new=expand_parent_or_finish_child),
        patch.object(setup.factory.scheduler.events, "record", new=reject_first_parent_event),
        pytest.raises(RuntimeError, match="injected crash before parent scheduler commit"),
    ):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    assert parent_calls == 1
    with setup.db.engine.connect() as conn:
        assert (
            conn.execute(
                select(token_work_items_table.c.status).where(token_work_items_table.c.work_item_id == parent_work_item_id)
            ).scalar_one()
            == TokenWorkStatus.LEASED.value
        )
        assert (
            conn.execute(
                select(token_work_items_table.c.token_id).where(token_work_items_table.c.token_id.in_(expansion_ids_by_attempt[0]))
            ).all()
            == []
        )
        assert (
            len(
                conn.execute(
                    select(token_parents_table.c.token_id).where(token_parents_table.c.parent_token_id == parent_token.token_id)
                ).all()
            )
            == 2
        )

    # A real successor takes the expired leader seat, evicts the old leader,
    # and recovers its expired item through the public fenced verb.
    clock.advance(1_000)
    expire_lease(setup.db.engine, parent_work_item_id)
    expire_leader_seat(setup.db, setup.run_id)
    successor = setup.factory.run_coordination.acquire_run_leadership(
        run_id=setup.run_id,
        worker_id="restart-reaper",
        window_seconds=300,
        entry_point="resume",
    )
    processor, spy, setup, clock = _build(lease_owner=successor.worker_id, setup=setup)
    recovered = setup.factory.scheduler.recover_expired_leases(
        coordination_token=successor,
    )
    assert recovered == 1
    with patch.object(processor, "_process_single_token", new=expand_parent_or_finish_child):
        results = processor.drain_scheduled_work(_ctx(setup))

    assert parent_calls == 2
    assert expansion_ids_by_attempt[1] == expansion_ids_by_attempt[0]
    assert child_calls == dict.fromkeys(expansion_ids_by_attempt[0], 1)
    assert {result.token.token_id for result in results} == {parent_token.token_id, *expansion_ids_by_attempt[0]}

    with setup.db.engine.connect() as conn:
        final_rows = conn.execute(
            select(token_work_items_table.c.token_id, token_work_items_table.c.status).where(
                token_work_items_table.c.token_id.in_((parent_token.token_id, *expansion_ids_by_attempt[0]))
            )
        ).all()
        enqueue_counts = {
            token_id: len(
                conn.execute(
                    select(scheduler_events_table.c.event_id).where(
                        scheduler_events_table.c.token_id == token_id,
                        scheduler_events_table.c.event_type == SchedulerEventType.ENQUEUE.value,
                    )
                ).all()
            )
            for token_id in expansion_ids_by_attempt[0]
        }

    assert set(final_rows) == {
        (parent_token.token_id, TokenWorkStatus.TERMINAL.value),
        *((token_id, TokenWorkStatus.TERMINAL.value) for token_id in expansion_ids_by_attempt[0]),
    }
    assert enqueue_counts == dict.fromkeys(expansion_ids_by_attempt[0], 1)


def test_lease_lost_mid_processing_abandons_result_and_writes_no_disposition() -> None:
    """SchedulerLeaseLostError abandonment: already-proven results are
    returned (none here), staged branch losses are cleared, and NO
    mark_* disposition is issued for the abandoned claim."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER)
    work_item_id, token = _enqueue_ready(setup, spy, clock, sequence=0)

    def fake_process(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        # Staged HERE, inside the simulated processing of the claimed item —
        # matching real production ordering (Ruling 44's barrier-intake-pass
        # entry guard now refuses a loss staged before this iteration's
        # intake pass has even run). The lease-lost abandonment clears the
        # staging list unconditionally (scheduler_drain.py's abandonment
        # arms), never reaching the claim guard — a real frame match is not
        # required here.
        processor._pending_group_losses.append(
            GroupLossSpec(
                closer_name="merge",
                group_id="fg-merge",
                member_key="left",
                token_id=token.token_id,
                reason="staged before the lease was lost",
            )
        )
        raise SchedulerLeaseLostError(work_item_id=work_item_id, lease_owner=LEADER_OWNER, run_id=setup.run_id)

    spy.calls.clear()
    with patch.object(processor, "_process_single_token", new=fake_process):
        results = processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    assert results == []
    assert processor._pending_group_losses == [], "staged §6.2 losses are discarded with the abandoned claim"
    verbs = spy.verbs()
    assert "mark_failed" not in verbs
    assert "mark_terminal" not in verbs
    assert "mark_pending_sink" not in verbs
    # The row is left as the peer's rewrite left it — still LEASED here (the
    # test never actually reaped it); the drain must not touch it further.
    status, owner = _row_status(setup, work_item_id)
    assert status == TokenWorkStatus.LEASED.value
    assert owner == LEADER_OWNER


def test_handled_scheduler_lease_loss_marks_row_span_error() -> None:
    """Clean abandonment is handled control flow but not a successful row claim."""
    events: list[EngineSpanCompleted] = []
    spans = SpanFactory(telemetry_emit=events.append)
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, span_factory=spans)
    work_item_id, _token = _enqueue_ready(setup, spy, clock, sequence=0)

    def lose_claim(**_kwargs: Any) -> tuple[RowResult, list[Any]]:
        raise SchedulerLeaseLostError(work_item_id=work_item_id, lease_owner=LEADER_OWNER, run_id=setup.run_id)

    with (
        spans.trace_scope(setup.run_id, datetime.now(UTC)),
        patch.object(processor, "_process_single_token", new=lose_claim),
    ):
        assert processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False) == []

    assert len(events) == 1
    assert events[0].name is EngineSpanName.ROW
    assert events[0].status is EngineSpanStatus.ERROR
    assert events[0].exception_type == "SchedulerLeaseLostError"


def _coordination_signal(kind: str, *, work_item_id: str, run_id: str) -> Exception:
    if kind == "deadline":
        return LeaseDeadlineExpiredError("item lease has insufficient completion reserve")
    if kind == "lease":
        return SchedulerLeaseLostError(work_item_id=work_item_id, lease_owner=LEADER_OWNER, run_id=run_id)
    if kind == "eviction":
        return RunWorkerEvictedError(worker_id=LEADER_OWNER, run_id=run_id, reason="claim re-probe found the member departed")
    if kind == "membership":
        return RunMembershipLostError(run_id=run_id, worker_id=LEADER_OWNER, verb="heartbeat_lease")
    return RunLeadershipLostError(run_id=run_id, worker_id=LEADER_OWNER, leader_epoch=1, verb="heartbeat_lease")


def _raise(error: BaseException) -> NoReturn:
    raise error


def _raise_linked(error: Exception, lower_level_error: OSError, link: str) -> NoReturn:
    """Raise ``error`` linked to ``lower_level_error`` as an explicit cause, an implicit context, or from None."""
    if link == "cause":
        raise error from lower_level_error
    try:
        _raise(lower_level_error)
    except OSError:
        if link == "from-none":
            raise error from None
        _raise(error)


def _expected_links(lower_level_error: OSError, link: str) -> tuple[BaseException | None, BaseException | None, bool]:
    """``(__cause__, __context__, __suppress_context__)`` as ``_raise_linked`` leaves them."""
    if link == "cause":
        return (lower_level_error, None, True)
    if link == "from-none":
        return (None, lower_level_error, True)
    return (None, lower_level_error, False)


def _stage_group_loss(processor: RowProcessor, token: TokenInfo) -> None:
    processor._pending_group_losses.append(
        GroupLossSpec(
            closer_name="merge",
            group_id="fg-merge",
            member_key="left",
            token_id=token.token_id,
            reason="staged before the processing error",
        )
    )


@pytest.mark.parametrize("link", ["cause", "context", "from-none"])
@pytest.mark.parametrize("arrives", ["post-error-heartbeat", "inside-processing"])
@pytest.mark.parametrize("kind", ["lease", "eviction", "membership", "leadership", "deadline"])
def test_tier_1_processing_error_leaves_the_drain_as_itself_after_a_coordination_signal(kind: str, arrives: str, link: str) -> None:
    """A Tier-1 error raised while processing a claimed token leaves the drain as itself.

    It does so when a completion deadline expires or the claim's lease, the worker's
    membership or the run's leadership is found lost during propagation, whether the
    post-error claim heartbeat or a check inside processing finds it. The
    error keeps its own cause, context and suppression flag, the coordination
    signal is noted on it, no mark_* disposition is written for the claim, the
    claim row and its scheduler events are unchanged, and a staged group loss
    is cleared.
    """
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER)
    work_item_id, token = _enqueue_ready(setup, spy, clock, sequence=0)
    lower_level_error = OSError("connection reset")
    tier_1_error = AuditIntegrityError("claimed token's ledger row disagrees with the work item")
    signal = _coordination_signal(kind, work_item_id=work_item_id, run_id=setup.run_id)
    claim_images: list[tuple[dict[str, Any], tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]] = []

    def fail_with_tier_1(**_kwargs: Any) -> tuple[RowResult, list[Any]]:
        _stage_group_loss(processor, token)
        claim_images.append(_durable_claim_image(setup, work_item_id))
        try:
            _raise_linked(tier_1_error, lower_level_error, link)
        except AuditIntegrityError:
            if arrives == "inside-processing":
                _raise(signal)
            raise

    def post_error_heartbeat() -> None:
        if arrives == "post-error-heartbeat":
            _raise(signal)

    spy.calls.clear()
    with (
        patch.object(processor, "_process_single_token", new=fail_with_tier_1),
        patch.object(processor._scheduler_drain, "heartbeat_active_claim", new=post_error_heartbeat),
        pytest.raises((AuditIntegrityError, type(signal))) as exc_info,
    ):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    assert exc_info.value is tier_1_error
    links = (tier_1_error.__cause__, tier_1_error.__context__, tier_1_error.__suppress_context__)
    expected = _expected_links(lower_level_error, link)
    assert links[0] is expected[0]
    assert links[1] is expected[1]
    assert links[2] is expected[2]
    signal_notes = [note for note in tier_1_error.__notes__ if f": {type(signal).__name__}: " in note]
    assert len(signal_notes) == 1
    verbs = spy.verbs()
    assert "mark_failed" not in verbs
    assert "mark_terminal" not in verbs
    assert "mark_pending_sink" not in verbs
    assert len(claim_images) == 1
    assert _durable_claim_image(setup, work_item_id)[:2] == claim_images[0][:2]
    assert processor._pending_group_losses == []


def test_lease_loss_after_an_ordinary_processing_error_abandons_the_claim() -> None:
    """An ordinary processing error followed by lease loss abandons the claim and returns."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER)
    work_item_id, _token = _enqueue_ready(setup, spy, clock, sequence=0)

    def fail_with_plugin_error(**_kwargs: Any) -> tuple[RowResult, list[Any]]:
        raise ValueError("plugin failure")

    def lose_lease() -> None:
        raise SchedulerLeaseLostError(work_item_id=work_item_id, lease_owner=LEADER_OWNER, run_id=setup.run_id)

    spy.calls.clear()
    with (
        patch.object(processor, "_process_single_token", new=fail_with_plugin_error),
        patch.object(processor._scheduler_drain, "heartbeat_active_claim", new=lose_lease),
    ):
        results = processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    assert results == []
    verbs = spy.verbs()
    assert "mark_failed" not in verbs
    assert "mark_terminal" not in verbs
    assert "mark_pending_sink" not in verbs


@pytest.mark.parametrize("link", ["cause", "context", "from-none"])
@pytest.mark.parametrize("processing_error_kind", ["tier-1", "ordinary"])
@pytest.mark.parametrize("kind", ["eviction", "membership"])
def test_failure_bookkeeping_refused_by_the_membership_fence(kind: str, processing_error_kind: str, link: str) -> None:
    """A membership refusal of the failure bookkeeping supersedes an ordinary processing error, never a Tier-1 one.

    Either way the claim row and its scheduler events are unchanged, and a
    group loss staged for the claim's own lineage is dropped: the bookkeeping
    call names none and none stays staged.
    """
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER)
    work_item_id, token = _enqueue_ready(
        setup,
        spy,
        clock,
        sequence=0,
        lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-merge", member_key="left"),),
    )
    lower_level_error = OSError("connection reset")
    processing_error: Exception = (
        AuditIntegrityError("claimed token's ledger row disagrees with the work item")
        if processing_error_kind == "tier-1"
        else ValueError("plugin failure")
    )
    refusal = _coordination_signal(kind, work_item_id=work_item_id, run_id=setup.run_id)
    claim_images: list[tuple[dict[str, Any], tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]] = []

    delivered_losses: list[tuple[GroupLossSpec, ...]] = []

    def fail_processing(**_kwargs: Any) -> tuple[RowResult, list[Any]]:
        _stage_group_loss(processor, token)
        claim_images.append(_durable_claim_image(setup, work_item_id))
        _raise_linked(processing_error, lower_level_error, link)

    def refuse_failure_bookkeeping(**kwargs: Any) -> None:
        delivered_losses.append(tuple(kwargs["group_losses"]))
        raise refusal

    spy.calls.clear()
    with (
        patch.object(processor, "_process_single_token", new=fail_processing),
        patch.object(processor._scheduler_drain, "heartbeat_active_claim", new=lambda: None),
        patch.object(spy, "mark_failed", new=refuse_failure_bookkeeping),
        pytest.raises(type(processing_error) if processing_error_kind == "tier-1" else type(refusal)) as exc_info,
    ):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    if processing_error_kind == "tier-1":
        assert exc_info.value is processing_error
        links = (processing_error.__cause__, processing_error.__context__, processing_error.__suppress_context__)
        expected = _expected_links(lower_level_error, link)
        assert links[0] is expected[0]
        assert links[1] is expected[1]
        assert links[2] is expected[2]
        assert len([note for note in processing_error.__notes__ if f": {type(refusal).__name__}: " in note]) == 1
    else:
        assert exc_info.value is refusal
        assert refusal.__context__ is processing_error
    assert len(claim_images) == 1
    assert _durable_claim_image(setup, work_item_id)[:2] == claim_images[0][:2]
    assert delivered_losses == [()]
    assert processor._pending_group_losses == []


@pytest.mark.parametrize("surviving_peer", [False, True], ids=["leader-only", "with-follower-peer"])
def test_heartbeat_membership_loss_propagates_without_failure_disposition(surviving_peer: bool) -> None:
    """A heartbeat membership refusal is not a plugin-processing failure.

    A successor evicting the claimant must propagate RunWorkerEvictedError
    directly whether the registry also contains a surviving follower.
    The claimed item and both event planes stay byte-for-byte at the image
    observed immediately after deletion; no mark_* disposition follows.
    """
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, heartbeat_seconds=60)
    if surviving_peer:
        _register_worker(setup, "worker-peer")
    work_item_id, token = _enqueue_ready(setup, spy, clock, sequence=0)
    refused_image: list[tuple[dict[str, Any], tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]] = []

    def fake_process(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        # Staged HERE, inside the simulated processing of the claimed item —
        # matching real production ordering (Ruling 44's barrier-intake-pass
        # entry guard now refuses a loss staged before this iteration's
        # intake pass has even run).
        processor._pending_group_losses.append(
            GroupLossSpec(
                closer_name="merge",
                group_id="fg-merge",
                member_key="left",
                token_id=token.token_id,
                reason="staged before membership loss",
            )
        )
        expire_leader_seat(setup.db, setup.run_id)
        setup.factory.run_coordination.acquire_run_leadership(
            run_id=setup.run_id,
            worker_id="successor",
            window_seconds=300,
            entry_point="resume",
        )
        refused_image.append(_durable_claim_image(setup, work_item_id))
        clock.advance(61.0)
        processor._heartbeat_active_claim()
        raise AssertionError("membership-refused heartbeat must not return")

    spy.calls.clear()
    with (
        patch.object(processor, "_process_single_token", new=fake_process),
        pytest.raises(RunMembershipLostError) as exc_info,
    ):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    assert exc_info.value.worker_id == LEADER_OWNER
    assert exc_info.value.run_id == setup.run_id
    assert processor._pending_group_losses == []
    assert len(refused_image) == 1
    current_image = _durable_claim_image(setup, work_item_id)
    assert current_image[:2] == refused_image[0][:2]
    prior_event_ids = {event["event_id"] for event in refused_image[0][2]}
    refusals = [event for event in current_image[2] if event["event_id"] not in prior_event_ids]
    assert len(refusals) == 1
    assert refusals[0]["event_type"] == "fence_refusal"
    assert refusals[0]["worker_id"] == LEADER_OWNER
    assert len(spy.calls_for("heartbeat_lease")) == 1
    assert spy.calls_for("mark_failed") == []
    assert spy.calls_for("mark_terminal") == []
    assert spy.calls_for("mark_pending_sink") == []
    status, owner = _row_status(setup, work_item_id)
    assert status == TokenWorkStatus.LEASED.value
    assert owner == LEADER_OWNER


def test_deleted_membership_is_corruption_and_cannot_mutate_claim() -> None:
    """Physical removal of the permanent membership row fails as audit corruption."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, heartbeat_seconds=60)
    work_item_id, _token = _enqueue_ready(setup, spy, clock, sequence=0)
    refused_image: list[tuple[dict[str, Any], tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]] = []

    def delete_registration(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        with setup.db.engine.begin() as conn:
            deleted = conn.execute(delete(run_workers_table).where(run_workers_table.c.worker_id == LEADER_OWNER))
        assert deleted.rowcount == 1
        refused_image.append(_durable_claim_image(setup, work_item_id))
        clock.advance(61.0)
        processor._heartbeat_active_claim()
        raise AssertionError("corrupt membership must refuse heartbeat")

    with (
        patch.object(processor, "_process_single_token", new=delete_registration),
        pytest.raises(AuditIntegrityError, match="unregistered worker_id"),
    ):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    assert len(refused_image) == 1
    assert _durable_claim_image(setup, work_item_id) == refused_image[0]
    assert _row_status(setup, work_item_id) == (TokenWorkStatus.LEASED.value, LEADER_OWNER)


def test_heartbeat_refreshes_active_claim_once_per_interval_and_is_noop_outside() -> None:
    """Between claim and disposition, _heartbeat_active_claim writes at most
    one lease refresh per heartbeat interval; outside an active claim it is
    a no-op."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, heartbeat_seconds=60)
    work_item_id, _token = _enqueue_ready(setup, spy, clock, sequence=0)

    def fake_process(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        processor._heartbeat_active_claim()  # within the interval: no write
        clock.advance(61.0)
        processor._heartbeat_active_claim()  # past the interval: exactly one write
        processor._heartbeat_active_claim()  # same instant: no second write
        return _dropped_result(kwargs["token"]), []

    spy.calls.clear()
    with patch.object(processor, "_process_single_token", new=fake_process):
        processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)

    beats = spy.calls_for("heartbeat_lease")
    assert len(beats) == 1
    assert beats[0]["work_item_id"] == work_item_id
    assert beats[0]["lease_owner"] == LEADER_OWNER
    assert beats[0]["member_token"] == leader_coordination_token(setup.factory, setup.run_id).membership

    # After the drain the claim is no longer active: even a long-overdue
    # heartbeat writes nothing.
    clock.advance(3600.0)
    processor._heartbeat_active_claim()
    assert len(spy.calls_for("heartbeat_lease")) == 1


def test_non_recovery_drains_run_maintenance_every_interval() -> None:
    """Scheduler maintenance (lease recovery) fires on every
    SCHEDULER_MAINTENANCE_INTERVAL-th non-recovery drain, fenced by the bound
    coordination token."""
    processor, spy, setup, _clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    ctx = _ctx(setup)

    spy.calls.clear()
    for _ in range(SCHEDULER_MAINTENANCE_INTERVAL - 1):
        processor._drain_scheduler_claims(ctx=ctx, pending_items={}, recover_pending_sinks=False)
    assert spy.calls_for("recover_expired_leases") == [], "maintenance must not fire before the interval elapses"

    processor._drain_scheduler_claims(ctx=ctx, pending_items={}, recover_pending_sinks=False)
    recoveries = spy.calls_for("recover_expired_leases")
    assert len(recoveries) == 1
    assert set(recoveries[0]) == {"coordination_token", "stall_budget_seconds"}
    assert recoveries[0]["coordination_token"].worker_id == LEADER_OWNER


def test_every_reclaim_of_the_leader_spares_the_longest_stated_call() -> None:
    """Maintenance and pending-sink recovery both pass the limit derived from the transforms."""

    class _LongCall(PassTransform, TimeBoundedCall):
        determinism = PassTransform.determinism
        longest_call_seconds = 3600.0

    processor, spy, setup, _clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True, transform=_LongCall())
    spy.calls.clear()
    processor.reap_expired_peer_leases()
    processor.drain_scheduled_work(_ctx(setup))
    recoveries = spy.calls_for("recover_expired_leases")
    assert len(recoveries) >= 3
    assert {call["stall_budget_seconds"] for call in recoveries} == {4200.0}


def test_production_maintenance_evicts_only_stale_same_run_follower() -> None:
    processor, _spy, setup, clock = _build(
        lease_owner=LEADER_OWNER,
        bind_leader_token=True,
        bind_run_coordination=True,
    )
    now = clock.now_utc()
    same_run_target = "stale-same-run-follower"
    leader_role_target = "stale-leader-role"
    foreign_run_id = "run-drain-char-foreign"
    foreign_target = "stale-foreign-run-follower"
    with setup.db.engine.begin() as conn:
        conn.execute(
            insert(runs_table).values(
                run_id=foreign_run_id,
                started_at=now,
                config_hash=fake_sha256("config"),
                settings_json="{}",
                payload_mode=PayloadRunMode.AUDIT_ONLY,
                rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                canonical_version="v1",
                status="running",
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        )
        for worker_id, run_id, role in (
            (same_run_target, setup.run_id, "follower"),
            (leader_role_target, setup.run_id, "leader"),
            (foreign_target, foreign_run_id, "follower"),
        ):
            conn.execute(
                insert(run_workers_table).values(
                    worker_id=worker_id,
                    run_id=run_id,
                    role=role,
                    status="active",
                    registered_at=now,
                    heartbeat_expires_at=now - timedelta(hours=1),
                )
            )

    assert processor.reap_expired_peer_leases() == 0

    with setup.db.engine.connect() as conn:
        statuses = dict(
            conn.execute(
                select(run_workers_table.c.worker_id, run_workers_table.c.status).where(
                    run_workers_table.c.worker_id.in_((same_run_target, leader_role_target, foreign_target))
                )
            ).all()
        )
        evicted_worker_ids = (
            conn.execute(
                select(run_coordination_events_table.c.worker_id).where(
                    run_coordination_events_table.c.run_id == setup.run_id,
                    run_coordination_events_table.c.event_type == "worker_evict",
                )
            )
            .scalars()
            .all()
        )

    assert statuses == {
        same_run_target: "evicted",
        leader_role_target: "active",
        foreign_target: "active",
    }
    assert evicted_worker_ids == [same_run_target]


def test_immediate_enqueue_uses_registered_membership_for_explicit_and_derived_owner() -> None:
    registered, registered_spy, registered_setup, _clock = _build(lease_owner=LEADER_OWNER)
    registered_pending: dict[str, WorkItem] = {}
    registered_spy.calls.clear()

    registered_item = registered._scheduler_drain.enqueue_work_item(
        _unscheduled_work_item(registered_setup, sequence=20),
        registered_pending,
        claim_immediately=True,
    )

    assert registered_item.status is TokenWorkStatus.LEASED
    assert registered_spy.verbs() == ["enqueue_ready_claimed"]
    assert registered_item.work_item_id in registered_pending

    derived, derived_spy, derived_setup, _clock = _build(lease_owner=None)
    derived_pending: dict[str, WorkItem] = {}
    derived_spy.calls.clear()

    derived_item = derived._scheduler_drain.enqueue_work_item(
        _unscheduled_work_item(derived_setup, sequence=21),
        derived_pending,
        claim_immediately=True,
    )

    assert derived_item.status is TokenWorkStatus.LEASED
    assert derived_spy.verbs() == ["enqueue_ready_claimed"]
    assert derived_item.work_item_id in derived_pending


def test_enqueue_work_item_forwards_collector_name_claimed() -> None:
    """WS3 drain-forwarding pin: a WorkItem carrying collector_name survives
    the REAL enqueue_work_item -> enqueue_ready_claimed call (:1178). This
    drives the actual coordinator method (no monkeypatch of enqueue_work_item
    or _process_single_token) and spies at the scheduler boundary, unlike the
    existing ready-emission parity test whose enqueue capture is behind a
    monkeypatched drain call and so cannot see a forwarding gap here."""
    processor, spy, setup, _clock = _build(lease_owner=LEADER_OWNER)
    pending: dict[str, WorkItem] = {}
    spy.calls.clear()

    processor._scheduler_drain.enqueue_work_item(
        _unscheduled_work_item(setup, sequence=30, collector_name=CollectorName("intake")),
        pending,
        claim_immediately=True,
    )

    [kwargs] = spy.calls_for("enqueue_ready_claimed")
    assert kwargs["collector_name"] == "intake"


def test_enqueue_work_item_forwards_collector_name_unclaimed() -> None:
    """Same pin as above for the claim_immediately=False branch (:1201's
    plain enqueue_ready call)."""
    processor, spy, setup, _clock = _build(lease_owner=LEADER_OWNER)
    pending: dict[str, WorkItem] = {}
    spy.calls.clear()

    processor._scheduler_drain.enqueue_work_item(
        _unscheduled_work_item(setup, sequence=31, collector_name=CollectorName("intake")),
        pending,
        claim_immediately=False,
    )

    [kwargs] = spy.calls_for("enqueue_ready")
    assert kwargs["collector_name"] == "intake"


def test_drain_claims_forwards_row_union_metadata_from_pending_items() -> None:
    """WS4 Task 12 drain-forwarding pin (preflight-t8-13.md §3, the ":256"
    Protocol-signature/":638" re-dispatch coupled pair): a pending in-memory
    WorkItem carrying row_union_node_id/row_union_name survives
    drain_claims's fast re-dispatch path (:609's ``claimed.work_item_id in
    pending_items`` branch) into ``_process_single_token`` unchanged.
    ``TestReadyEmissionEnqueueParity`` does not cover this — that class
    derives its enqueue side from a monkeypatched call inside
    ``enqueue_work_item``, and ``drain_claims`` is never invoked by it; this
    drives the real ``drain_claims`` coordinator method directly (no
    monkeypatch of ``drain_claims`` itself), only ``_process_single_token``
    is faked, to observe exactly what it was called with."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    work_item_id, token = _enqueue_ready(setup, spy, clock, sequence=40)

    row_union_node_id = NodeID("row_union::variant_union")
    row_union_name = RowUnionName("variant_union")
    pending_item = WorkItem(
        token=token,
        current_node_id=NodeID(NODE_ID),
        row_union_node_id=row_union_node_id,
        row_union_name=row_union_name,
    )

    captured: dict[str, Any] = {}

    def fake_process(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        captured.update(kwargs)
        return _dropped_result(kwargs["token"]), []

    with patch.object(processor, "_process_single_token", new=fake_process):
        processor._scheduler_drain.drain_claims(
            ctx=_ctx(setup),
            pending_items={work_item_id: pending_item},
            recover_pending_sinks=False,
        )

    assert captured["row_union_node_id"] == row_union_node_id
    assert captured["row_union_name"] == row_union_name


def test_drain_claims_forwards_collector_name_from_pending_items() -> None:
    """Integration item 17: the collector cursor survives drain_claims's fast
    re-dispatch path (the ``claimed.work_item_id in pending_items`` branch)
    into ``_process_single_token`` unchanged — the mirror of the row_union
    pin above; only ``_process_single_token`` is faked."""
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, bind_leader_token=True)
    work_item_id, token = _enqueue_ready(setup, spy, clock, sequence=41)
    pending_item = WorkItem(token=token, current_node_id=NodeID(NODE_ID), collector_name=CollectorName("stitch"))

    captured: dict[str, Any] = {}

    def fake_process(**kwargs: Any) -> tuple[RowResult, list[Any]]:
        captured.update(kwargs)
        return _dropped_result(kwargs["token"]), []

    with patch.object(processor, "_process_single_token", new=fake_process):
        processor._scheduler_drain.drain_claims(
            ctx=_ctx(setup),
            pending_items={work_item_id: pending_item},
            recover_pending_sinks=False,
        )

    assert captured["collector_name"] == CollectorName("stitch")


def test_immediate_enqueue_requires_member_and_has_no_legacy_production_references() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    drain_path = repo_root / "src/elspeth/engine/scheduler_drain.py"
    drain_tree = ast.parse(drain_path.read_text(encoding="utf-8"), filename=str(drain_path))
    enqueue_method = next(node for node in ast.walk(drain_tree) if isinstance(node, ast.FunctionDef) and node.name == "enqueue_work_item")
    claim_call = next(
        node
        for node in ast.walk(enqueue_method)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "enqueue_ready_claimed"
    )
    assert any(keyword.arg == "member_token" for keyword in claim_call.keywords)

    legacy_references: list[tuple[str, str]] = []
    for parsed in iter_gate_sources(repo_root / "src/elspeth"):
        source_path = parsed.path
        tree = parsed.tree
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or node.attr != "enqueue_ready_claimed_legacy_unfenced":
                continue
            cursor: ast.AST | None = node
            while cursor is not None and not isinstance(cursor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                cursor = parents.get(cursor)
            assert isinstance(cursor, (ast.FunctionDef, ast.AsyncFunctionDef))
            legacy_references.append((str(source_path.relative_to(repo_root)), cursor.name))

    assert legacy_references == []


def test_follower_build_skips_recovery_and_leader_without_token_refuses() -> None:
    """ADR-030 §C.3: the FOLLOWER-mode build must NOT run
    recover_expired_leases; a LEADER-mode build must hold a token.

    elspeth-577179bba1 made follower-ness an explicit ProcessorMode instead
    of the old triple-None inference (token=None + run_coordination=None +
    registered lease owner). The production follower build passes
    mode=FOLLOWER and returns before the strict token boundary. Direct
    pre-coordination tests recover through the named repository adapter, not
    by downgrading this production maintenance path."""
    follower, follower_spy, _fsetup, _fclock = _build(lease_owner="follower-1", mode=ProcessorMode.FOLLOWER)
    assert follower.reap_expired_peer_leases() == 0
    assert follower_spy.calls_for("recover_expired_leases") == [], "follower builds must never reap peer leases"

    with pytest.raises(OrchestrationInvariantError, match="requires leadership authority"):
        _build(lease_owner=None, register_leader=None)

    # The old sentinel shape WITHOUT the explicit mode remains a LEADER-mode
    # build, but it cannot select an unfenced transaction from missing authority.
    with pytest.raises(OrchestrationInvariantError, match="requires leadership authority"):
        _build(lease_owner="follower-1", bind_leader_token=False)
