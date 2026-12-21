"""Settle-member seam, CloserKind.COLLECTOR dispatch (WS3+WS4 integration item 14).

Two layers. The SEAM (`RowProcessor._record_group_member_terminals`) against
a real Landscape store: the collector's EXPAND anchor/pop, the survivor
(SUCCESS, COALESCED) write, the failure (FAILURE, UNROUTED) write plus ONE
escalation walk over the members' shared remaining lineage, and the store's
own double-write detection — the mechanism the intake's missing-terminal
skip is load-bearing against. The DISPATCH
(`BarrierIntakeCoordinator._dispose_collector_outcome` /
`_replay_group_losses`) with recording doubles: which members reach the
seam with which kwargs, and what rides the fire / release transactions.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from elspeth.contracts import RowResult, TokenInfo
from elspeth.contracts.enums import CollectorGroupFailureReason, FrameKind, GroupSettlementReason, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError, SchedulerLeaseLostError
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import GroupLossSpec
from elspeth.contracts.types import CoalesceName, CollectorName, NodeID
from elspeth.core.dag.group_bindings import GroupBinding, GroupBindingRegistry
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.group_settlement import FailedGroup
from elspeth.core.landscape.scheduler import BarrierRestoreReadModel
from elspeth.core.landscape.scheduler.group_losses import GroupLossRepository
from elspeth.core.landscape.scheduler.work_items import collector_barrier_key
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.barrier_coordination import BarrierIntakeCoordinator, BarrierIntakeDispositionKind
from elspeth.engine.clock import MockClock
from elspeth.engine.executors.collector import CollectorOutcome
from elspeth.engine.processor import CollectorRelease
from elspeth.engine.work_items import WorkItem, WorkItemFactory
from elspeth.testing import make_contract, make_token_info
from tests.fixtures.group_bindings import collector_binding
from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run
from tests.unit.engine.test_barrier_coordination import (
    FakeNav,
    RecordingAggregationExecutor,
    RecordingScheduler,
    _batch_aware_transform,
)
from tests.unit.engine.test_processor import _make_factory, _make_processor, _persist_token_for_scheduler
from tests.unit.engine.test_settle_member_seam import _StubGroupBindingRegistry, coalesce_binding

OUTER_FORK = LineageFrame(kind=FrameKind.FORK, group_id="fg_outer", member_key="left")
EXPAND = LineageFrame(kind=FrameKind.EXPAND, group_id="eg-1", member_key="m")


def _member(token_id: str, *, path: tuple[LineageFrame, ...] = (OUTER_FORK, EXPAND)) -> TokenInfo:
    return make_token_info(row_id="row-1", token_id=token_id, lineage_path=path)


def _seam_processor(*, bindings: dict[tuple[str, str], GroupBinding] | None = None) -> tuple[Any, Any]:
    _db, factory = _make_factory()
    registry = _StubGroupBindingRegistry(bindings=dict(bindings or {}))
    coalesce_node_ids = {CoalesceName(b.closer_name): b.closer_node_id for b in (bindings or {}).values()}
    return factory, _make_processor(factory, group_bindings=registry, coalesce_node_ids=coalesce_node_ids)


# ---------------------------------------------------------------------------
# The seam against a real store
# ---------------------------------------------------------------------------


class TestSeamCollectorArm:
    def test_survivors_record_success_coalesced_with_no_escalation_walk(self) -> None:
        factory, proc = _seam_processor()
        members = (_member("tok-a"), _member("tok-b"))
        for token in members:
            _persist_token_for_scheduler(factory, token)

        with patch.object(proc, "_settle_member_losses", return_value=[]) as walk:
            cascaded = proc._record_group_member_terminals(
                members,
                group_id=EXPAND.group_id,
                failure_reason="",
                child_items=[],
                group_failed=False,
                frame_kind=FrameKind.EXPAND,
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.COALESCED,
            )

        assert cascaded == []
        walk.assert_not_called()
        for token in members:
            recorded = factory.data_flow.get_token_outcome(token.token_id)
            assert recorded is not None
            assert (recorded.completed, recorded.outcome, recorded.path, recorded.sink_name, recorded.error_hash) == (
                True,
                TerminalOutcome.SUCCESS,
                TerminalPath.COALESCED,
                None,
                None,
            )

    def test_failed_group_records_failure_unrouted_and_walks_the_shared_remaining_lineage_once(self) -> None:
        factory, proc = _seam_processor()
        members = (_member("tok-a"), _member("tok-b"))
        for token in members:
            _persist_token_for_scheduler(factory, token)

        with patch.object(proc, "_settle_member_losses", return_value=[]) as walk:
            proc._record_group_member_terminals(
                members,
                group_id=EXPAND.group_id,
                failure_reason="collector_missing_members",
                child_items=[],
                group_failed=True,
                frame_kind=FrameKind.EXPAND,
            )

        assert walk.call_count == 1
        (remaining_token, reason, _child_items), kwargs = walk.call_args
        assert remaining_token.lineage_path == (OUTER_FORK,)
        assert reason == "collector_missing_members"
        assert kwargs == {"escalated": True}
        for token in members:
            recorded = factory.data_flow.get_token_outcome(token.token_id)
            assert recorded is not None
            assert (recorded.outcome, recorded.path) == (TerminalOutcome.FAILURE, TerminalPath.UNROUTED)
            # META-40 (spec §6.3): a survivor of the FAILING group terminates
            # under the closed settlement vocabulary, never the executor's
            # cause (the cause lives on the survivor's own hold node_state).
            assert recorded.error_hash == compute_error_hash(GroupSettlementReason.SCOPE_GROUP_FAILED.value)
            assert recorded.error_hash != compute_error_hash("collector_missing_members")

    def test_failed_group_escalates_a_group_failed_loss_against_the_enclosing_bound_frame(self) -> None:
        """The walk for real: the members' remaining lineage is an OUTER fork
        frame bound to a coalesce, so exactly one `group_failed` loss is
        staged for it (spec §6.3 item 5)."""
        factory, proc = _seam_processor(bindings={("fg_outer", "left"): coalesce_binding("merge_outer", member_key="left")})
        members = (_member("tok-a"), _member("tok-b"))
        for token in members:
            _persist_token_for_scheduler(factory, token)

        with patch.object(proc, "_resolve_member_token_id", return_value="tok-outer-left"):
            proc._record_group_member_terminals(
                members,
                group_id=EXPAND.group_id,
                failure_reason="collector_missing_members",
                child_items=[],
                group_failed=True,
                frame_kind=FrameKind.EXPAND,
            )

        assert proc._take_pending_group_losses() == (
            GroupLossSpec(
                closer_name="merge_outer", group_id="fg_outer", member_key="left", token_id="tok-outer-left", reason="group_failed"
            ),
        )

    @pytest.mark.parametrize(
        ("frame_kind", "innermost"),
        [
            pytest.param(FrameKind.EXPAND, OUTER_FORK, id="expand-kind-fork-anchor"),
            pytest.param(FrameKind.FORK, EXPAND, id="fork-kind-expand-anchor"),
        ],
    )
    def test_anchor_kind_must_match_the_closer_kind(self, frame_kind: FrameKind, innermost: LineageFrame) -> None:
        _factory, proc = _seam_processor()
        token = _member("tok-a", path=(innermost,))
        closer_group = EXPAND.group_id if frame_kind is FrameKind.EXPAND else OUTER_FORK.group_id
        with pytest.raises(OrchestrationInvariantError, match=rf"has no innermost {frame_kind.name} frame"):
            proc._record_group_member_terminals(
                (token,), group_id=closer_group, failure_reason="x", child_items=[], group_failed=False, frame_kind=frame_kind
            )

    def test_the_store_rejects_a_second_terminal_for_the_same_member(self) -> None:
        """Why the intake filters already-terminal members BEFORE the seam:
        a member the executor quarantined already holds its terminal, and
        the store's uniqueness index — not the seam — is what refuses a
        second one."""
        factory, proc = _seam_processor()
        token = _member("tok-a")
        _persist_token_for_scheduler(factory, token)
        write: dict[str, Any] = {
            "group_id": EXPAND.group_id,
            "failure_reason": "",
            "child_items": [],
            "group_failed": False,
            "frame_kind": FrameKind.EXPAND,
        }
        proc._record_group_member_terminals((token,), outcome=TerminalOutcome.SUCCESS, path=TerminalPath.COALESCED, **write)
        with pytest.raises(LandscapeRecordError):
            proc._record_group_member_terminals((token,), outcome=TerminalOutcome.SUCCESS, path=TerminalPath.COALESCED, **write)


# ---------------------------------------------------------------------------
# The dispatch with recording doubles
# ---------------------------------------------------------------------------


class _RecordingDataFlow:
    def __init__(self, *, terminal_token_ids: frozenset[str] = frozenset()) -> None:
        self.terminal_token_ids = terminal_token_ids

    def get_token_outcome(self, token_id: str) -> SimpleNamespace | None:
        if token_id in self.terminal_token_ids:
            return SimpleNamespace(completed=True)
        return None

    def record_token_outcome(self, **kwargs: object) -> None:
        raise AssertionError("the intake never writes a terminal directly")


class _LossReplayExecutor:
    def __init__(self, *, outcome: CollectorOutcome | None, replayed: frozenset[tuple[str, str, str]] = frozenset()) -> None:
        self.outcome = outcome
        self.replayed = replayed
        self.notified: list[tuple[str, str, str, str, object]] = []

    def has_pending_group_closes(self) -> bool:
        return False

    def require_group_owner(self, collector_name: str, group_id: str) -> None:
        assert (collector_name, group_id) == ("stitch", "eg-1")

    def has_replayed_member_loss(self, collector_name: str, group_id: str, member_key: str) -> bool:
        return (collector_name, group_id, member_key) in self.replayed

    def notify_member_lost(self, collector_name: str, group_id: str, member_key: str, reason: str, ctx: object) -> CollectorOutcome | None:
        self.notified.append((collector_name, group_id, member_key, reason, ctx))
        return self.outcome

    def accept(self, *args: object, **kwargs: object) -> CollectorOutcome:
        raise AssertionError("not reached")


class _Recorder:
    def __init__(self, *, release: CollectorRelease) -> None:
        self.release = release
        self.seam_calls: list[dict[str, object]] = []
        self.fire_calls: list[dict[str, object]] = []
        self.route_calls: list[dict[str, object]] = []
        self.completed: list[tuple[str, TerminalOutcome, TerminalPath]] = []
        self.staged: list[GroupLossSpec] = []
        # ONE ordered log across every recorded seam (C3 review I-1): the
        # seam-before-fire ordering is the whole reason item 14 exists, and
        # separate per-seam lists cannot see an interleaving change. Completion
        # telemetry is logged here too, so an emission ahead of the durable
        # fire is visible as an ordering change.
        self.sequence: list[str] = []
        # Raised by complete_collector_fire after it is logged: the journal
        # transition failing (a lost lease inside complete_barrier).
        self.fire_error: Exception | None = None

    def record_group_member_terminals(self, consumed_tokens: tuple[TokenInfo, ...], **kwargs: object) -> list[RowResult]:
        self.sequence.append("seam")
        self.seam_calls.append({"consumed": tuple(t.token_id for t in consumed_tokens), **kwargs})
        return []

    def complete_collector_fire(self, **kwargs: object) -> None:
        self.sequence.append("fire")
        self.fire_calls.append(dict(kwargs))
        if self.fire_error is not None:
            raise self.fire_error

    def route_collector_release(self, **kwargs: object) -> CollectorRelease:
        self.sequence.append("route")
        self.route_calls.append(dict(kwargs))
        return self.release

    def emit_token_completed(self, token: TokenInfo, *, outcome: TerminalOutcome, path: TerminalPath, sink_name: str | None = None) -> None:
        self.sequence.append("completed")
        self.completed.append((token.token_id, outcome, path))

    def take_pending_group_losses(self) -> tuple[GroupLossSpec, ...]:
        staged = tuple(self.staged)
        self.staged.clear()
        return staged


def _coordinator(
    *,
    scheduler: RecordingScheduler,
    executor: object,
    recorder: _Recorder,
    data_flow: _RecordingDataFlow,
    resume_checkpoint_id: str | None = None,
    policy: str = "require_all",
    outer: GroupBinding | None = None,
) -> BarrierIntakeCoordinator:
    nav = FakeNav(transform=_batch_aware_transform())
    setup = make_recorder_with_run(run_id="run-1", leader_worker_id="leader-1")
    restore_reads = Mock(spec=BarrierRestoreReadModel)
    restore_reads.get_max_node_state_attempts.return_value = {}
    restore_reads.row_id_for_token.return_value = "row-1"
    restore_reads.pending_empty_expansion_groups.return_value = ()
    member_tokens = {"eg-1": {"m": "tok-a"}, "eg-2": {"m": "tok-b"}, "eg-3": {"m": "tok-c"}}
    for loss in scheduler.losses:
        member_tokens[loss.group_id][loss.member_key] = loss.token_id

    collector = collector_binding(
        opener_node_id=NodeID("explode"), closer_node_id=NodeID("collector-node"), closer_name="stitch", policy=policy
    )
    return BarrierIntakeCoordinator(
        run_id="run-1",
        scheduler=scheduler,
        data_flow=data_flow,  # type: ignore[arg-type]
        execution=SimpleNamespace(
            member_keys_for_group=lambda *, run_id, group_id: tuple(member_tokens[group_id]),
            get_group_record=lambda *, run_id, group_id: SimpleNamespace(member_count=len(member_tokens[group_id])),
            resolve_group_member_token=lambda *, run_id, kind, group_id, member_key: member_tokens[group_id][member_key],
        ),
        barrier_restore_reads=restore_reads,
        aggregation_executor=RecordingAggregationExecutor(),
        coalesce_executor=None,
        nav=nav,
        work_items=WorkItemFactory(nav),
        clock=MockClock(start=100.0),
        aggregation_settings={},
        coalesce_node_ids={} if outer is None else {CoalesceName(outer.closer_name): outer.closer_node_id},
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
        scheduler_lease_owner="leader-1",
        live_barrier_holds={},
        resume_checkpoint_id=resume_checkpoint_id,
        flush_batch=lambda node_id, transform, ctx, trigger_type: ((), []),
        complete_coalesce_fire=lambda **kwargs: None,
        merged_continuation_cursor=lambda token, name: (_ for _ in ()).throw(AssertionError("not reached")),
        terminal_coalesce_row_result=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("not reached")),
        emit_token_completed=recorder.emit_token_completed,
        settle_failed_coalesce_group=lambda consumed_tokens, **kwargs: [],
        record_group_member_terminals=recorder.record_group_member_terminals,
        take_pending_group_losses=recorder.take_pending_group_losses,
        group_bindings=GroupBindingRegistry(bindings=(collector,) if outer is None else (collector, outer)),
        collector_executor=executor,  # type: ignore[arg-type]
        collector_node_ids={CollectorName("stitch"): NodeID("collector-node")},
        complete_collector_fire=recorder.complete_collector_fire,
        route_collector_release=recorder.route_collector_release,
    )


def _released(*members: TokenInfo, released: tuple[TokenInfo, ...] = (), quarantined: tuple[TokenInfo, ...] = ()) -> CollectorOutcome:
    """A successful flush: every consumed member not in ``quarantined`` survived."""
    quarantined_ids = {token.token_id for token in quarantined}
    return CollectorOutcome(
        held=False,
        released_tokens=released,
        consumed_tokens=members,
        surviving_tokens=tuple(token for token in members if token.token_id not in quarantined_ids),
        quarantined_tokens=quarantined,
        collector_name="stitch",
        group_id="eg-1",
    )


class TestDispatchRelease:
    @pytest.mark.parametrize("sink_release", [False, True], ids=["continuation", "terminal-sink"])
    def test_quarantined_member_is_reported_after_fire_in_both_release_arms(self, sink_release: bool) -> None:
        quarantined = _member("tok-q")
        survivor = _member("tok-a")
        released = _member("tok-out", path=(OUTER_FORK,))
        sink_result = RowResult(
            token=released,
            final_data=released.row_data,
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="out",
        )
        continuation = WorkItem(token=released, current_node_id=NodeID("after"))
        recorder = _Recorder(
            release=CollectorRelease(items=() if sink_release else (continuation,), sink_results=(sink_result,) if sink_release else ())
        )
        coordinator = _coordinator(
            scheduler=RecordingScheduler(pending=[]),
            executor=object(),
            recorder=recorder,
            data_flow=_RecordingDataFlow(terminal_token_ids=frozenset({"tok-q"})),
        )
        outcome = CollectorOutcome(
            held=False,
            released_tokens=(released,),
            consumed_tokens=(quarantined, survivor),
            surviving_tokens=(survivor,),
            quarantined_tokens=(quarantined,),
            collector_name="stitch",
            group_id="eg-1",
        )

        disposition = coordinator._dispose_collector_outcome(outcome, scope_row_id="row-1")

        assert disposition is not None
        # The quarantine completion is published only after the journal fire.
        assert recorder.sequence == ["seam", "route", "fire", "completed"]
        assert recorder.completed == [("tok-q", TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)]
        assert recorder.seam_calls[0]["consumed"] == ("tok-a",)
        [quarantine_result] = [result for result in disposition.results if result.token.token_id == "tok-q"]
        assert (quarantine_result.outcome, quarantine_result.path, quarantine_result.scheduler_pending_sink) == (
            TerminalOutcome.FAILURE,
            TerminalPath.QUARANTINED_AT_SOURCE,
            False,
        )
        if sink_release:
            assert disposition.kind is BarrierIntakeDispositionKind.PENDING_SINK
            assert [(result.token.token_id, result.scheduler_pending_sink) for result in disposition.results] == [
                ("tok-q", False),
                ("tok-out", True),
            ]
        else:
            assert disposition.kind is BarrierIntakeDispositionKind.READY_CONTINUATION
            assert disposition.child_items == (continuation,)

    @pytest.mark.parametrize(
        ("consumed", "survivors", "quarantined", "message"),
        [
            pytest.param(("tok-a", "tok-b"), ("tok-b",), ("tok-a", "tok-a"), "duplicate quarantined token", id="duplicate-quarantined"),
            pytest.param(("tok-a", "tok-b"), ("tok-a", "tok-a"), ("tok-b",), "duplicate surviving token", id="duplicate-surviving"),
            pytest.param(
                ("tok-a", "tok-b"), ("tok-a", "tok-b"), ("tok-x",), "quarantined token outside consumed", id="quarantined-outside-consumed"
            ),
            pytest.param(
                ("tok-a", "tok-b"), ("tok-a", "tok-x"), ("tok-b",), "surviving token outside consumed", id="surviving-outside-consumed"
            ),
            pytest.param(("tok-a", "tok-b"), ("tok-a",), ("tok-a",), "quarantined token overlaps survivor", id="overlap-survivor"),
            pytest.param(("tok-a", "tok-b", "tok-c"), ("tok-a",), ("tok-b",), "do not partition", id="member-in-neither"),
            # The shape a release built without its partition takes: the
            # coordinator would then report no quarantined member at all.
            pytest.param(("tok-a", "tok-q"), (), (), "do not partition", id="no-partition"),
        ],
    )
    def test_successful_flush_partition_refuses_invalid_members(
        self, consumed: tuple[str, ...], survivors: tuple[str, ...], quarantined: tuple[str, ...], message: str
    ) -> None:
        with pytest.raises(OrchestrationInvariantError, match=message):
            CollectorOutcome(
                held=False,
                consumed_tokens=tuple(_member(token_id) for token_id in consumed),
                surviving_tokens=tuple(_member(token_id) for token_id in survivors),
                quarantined_tokens=tuple(_member(token_id) for token_id in quarantined),
                collector_name="stitch",
                group_id="eg-1",
            )

    @pytest.mark.parametrize("shape", ["held", "group-failure", "plugin-free-close"])
    @pytest.mark.parametrize("arm", ["surviving", "quarantined"])
    def test_only_a_successful_flush_carries_a_partition(self, shape: str, arm: str) -> None:
        member = _member("tok-a")

        def build(partitioned: bool) -> CollectorOutcome:
            return CollectorOutcome(
                held=shape == "held",
                consumed_tokens=(member,),
                surviving_tokens=(member,) if partitioned and arm == "surviving" else (),
                quarantined_tokens=(member,) if partitioned and arm == "quarantined" else (),
                collector_name="stitch",
                group_id="eg-1",
                failure_reason=CollectorGroupFailureReason.COLLECTOR_MISSING_MEMBERS if shape == "group-failure" else None,
                closed_without_plugin=GroupSettlementReason.ALL_MEMBERS_LOST.value if shape == "plugin-free-close" else None,
            )

        build(partitioned=False)  # control: the same outcome without a partition is valid
        with pytest.raises(OrchestrationInvariantError, match="only a successful flush carries"):
            build(partitioned=True)

    def test_only_unterminalized_members_reach_the_seam_and_the_fire_rides_after(self) -> None:
        survivors = (_member("tok-a"), _member("tok-b"))
        quarantined = _member("tok-q")
        released_token = make_token_info(row_id="row-1", token_id="tok-out", lineage_path=(OUTER_FORK,))
        continuation = WorkItem(token=released_token, current_node_id=NodeID("after"))
        recorder = _Recorder(release=CollectorRelease(items=(continuation,), sink_results=()))
        recorder.staged.append(
            GroupLossSpec(closer_name="merge_outer", group_id="fg_outer", member_key="left", token_id="t", reason="group_failed")
        )
        coordinator = _coordinator(
            scheduler=RecordingScheduler(pending=[]),
            executor=object(),
            recorder=recorder,
            data_flow=_RecordingDataFlow(terminal_token_ids=frozenset({"tok-q"})),
        )

        disposition = coordinator._dispose_collector_outcome(
            _released(survivors[0], quarantined, survivors[1], released=(released_token,), quarantined=(quarantined,)), scope_row_id="row-1"
        )

        assert recorder.seam_calls == [
            {
                "consumed": ("tok-a", "tok-b"),
                "group_id": "eg-1",
                "failure_reason": "",
                "child_items": [],
                "group_failed": False,
                "frame_kind": FrameKind.EXPAND,
                "outcome": TerminalOutcome.SUCCESS,
                "path": TerminalPath.COALESCED,
            }
        ]
        assert recorder.route_calls == [{"collector_name": CollectorName("stitch"), "released_tokens": (released_token,)}]
        [fire] = recorder.fire_calls
        assert fire["collector_name"] == CollectorName("stitch")
        assert fire["group_id"] == "eg-1"
        assert tuple(t.token_id for t in fire["consumed_tokens"]) == ("tok-a", "tok-q", "tok-b")
        assert fire["release"] is recorder.release
        assert [spec.closer_name for spec in fire["group_losses"]] == ["merge_outer"]
        # The uq_group_records_opener sustainer: member terminals land BEFORE
        # the journal transition consumes the rows (coalesce_tokens' order).
        assert recorder.sequence == ["seam", "route", "fire", "completed"]
        assert disposition is not None
        assert disposition.kind is BarrierIntakeDispositionKind.READY_CONTINUATION
        assert disposition.child_items == (continuation,)

    def test_a_raising_fire_publishes_no_quarantine_completion(self) -> None:
        """The journal transition failing (a lost lease inside complete_barrier)
        propagates: no quarantine completion event escapes and no disposition
        is returned, so nothing is counted for a release that did not commit."""
        quarantined = _member("tok-q")
        released = _member("tok-out", path=(OUTER_FORK,))
        recorder = _Recorder(release=CollectorRelease(items=(WorkItem(token=released, current_node_id=NodeID("after")),), sink_results=()))
        recorder.fire_error = SchedulerLeaseLostError(work_item_id="wi-q", lease_owner="leader-1", run_id="run-1")
        coordinator = _coordinator(
            scheduler=RecordingScheduler(pending=[]),
            executor=object(),
            recorder=recorder,
            data_flow=_RecordingDataFlow(terminal_token_ids=frozenset({"tok-q"})),
        )

        with pytest.raises(SchedulerLeaseLostError):
            coordinator._dispose_collector_outcome(
                _released(_member("tok-a"), quarantined, released=(released,), quarantined=(quarantined,)), scope_row_id="row-1"
            )

        assert recorder.sequence == ["seam", "route", "fire"]
        assert recorder.completed == []

    def test_terminal_collector_release_is_a_pending_sink_disposition(self) -> None:
        released_token = make_token_info(row_id="row-1", token_id="tok-out")
        sink_result = RowResult(
            token=released_token,
            final_data=released_token.row_data,
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="out",
        )
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=(sink_result,)))
        coordinator = _coordinator(
            scheduler=RecordingScheduler(pending=[]), executor=object(), recorder=recorder, data_flow=_RecordingDataFlow()
        )

        disposition = coordinator._dispose_collector_outcome(_released(_member("tok-a"), released=(released_token,)), scope_row_id="row-1")

        assert disposition is not None
        assert disposition.kind is BarrierIntakeDispositionKind.PENDING_SINK
        [result] = disposition.results
        assert (result.token.token_id, result.sink_name, result.scheduler_pending_sink) == ("tok-out", "out", True)


class TestDispatchFailure:
    def test_failed_group_terminalizes_members_through_the_seam_and_releases_their_rows(self) -> None:
        members = (_member("tok-a"), _member("tok-b"))
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        recorder.staged.append(
            GroupLossSpec(closer_name="merge_outer", group_id="fg_outer", member_key="left", token_id="t", reason="group_failed")
        )
        scheduler = RecordingScheduler(pending=[])
        coordinator = _coordinator(scheduler=scheduler, executor=object(), recorder=recorder, data_flow=_RecordingDataFlow())
        outcome = CollectorOutcome(
            held=False, consumed_tokens=members, collector_name="stitch", group_id="eg-1", failure_reason="collector_missing_members"
        )

        disposition = coordinator._dispose_collector_outcome(outcome, scope_row_id="row-1")

        assert recorder.seam_calls == [
            {
                "consumed": ("tok-a", "tok-b"),
                "group_id": "eg-1",
                "failure_reason": "collector_missing_members",
                "child_items": [],
                "group_failed": True,
                "frame_kind": FrameKind.EXPAND,
                # Live: no member carries a prior terminal (a resumed recorded
                # verdict may; elspeth-5887fb7928 CODEX-R2).
                "already_terminal": frozenset(),
            }
        ]
        assert scheduler.calls == ["release"]
        assert scheduler.release_contexts == [{"reason": "collector_missing_members", "released_by": "leader-1", "scope_row_id": "row-1"}]
        assert recorder.fire_calls == []
        assert recorder.completed == [
            ("tok-a", TerminalOutcome.FAILURE, TerminalPath.UNROUTED),
            ("tok-b", TerminalOutcome.FAILURE, TerminalPath.UNROUTED),
        ]
        assert {key: note.failure_reason for key, note in coordinator._failed_group_notes.items()} == {
            ("stitch", "eg-1"): "collector_missing_members"
        }
        assert disposition is not None
        assert disposition.kind is BarrierIntakeDispositionKind.TERMINAL
        assert [(r.token.token_id, r.outcome, r.path, r.error.exception_type if r.error else None) for r in disposition.results] == [
            ("tok-a", TerminalOutcome.FAILURE, TerminalPath.UNROUTED, "CollectorGroupFailure"),
            ("tok-b", TerminalOutcome.FAILURE, TerminalPath.UNROUTED, "CollectorGroupFailure"),
        ]

    def test_failure_release_carries_the_seams_staged_escalation(self) -> None:
        """Ruling 43 shape: the escalation the seam stages while terminalizing
        the members rides the SAME mark_blocked_barrier_terminal commit."""
        members = (_member("tok-a"),)
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        captured: list[dict[str, object]] = []

        class _Scheduler(RecordingScheduler):
            def mark_blocked_barrier_terminal(self, **kwargs: object) -> int:  # type: ignore[override]
                captured.append(dict(kwargs))
                return 1

        staged = GroupLossSpec(closer_name="merge_outer", group_id="fg_outer", member_key="left", token_id="t", reason="group_failed")
        recorder.staged.append(staged)
        coordinator = _coordinator(scheduler=_Scheduler(pending=[]), executor=object(), recorder=recorder, data_flow=_RecordingDataFlow())
        outcome = CollectorOutcome(
            held=False, consumed_tokens=members, collector_name="stitch", group_id="eg-1", failure_reason="collector_missing_members"
        )

        coordinator._dispose_collector_outcome(outcome, scope_row_id="row-1")

        [call] = captured
        assert call["barrier_key"] == collector_barrier_key("stitch", "eg-1")
        assert call["token_ids"] == ("tok-a",)
        assert call["group_losses"] == (staged,)

    def test_plugin_free_close_with_nothing_consumed_moves_no_rows(self) -> None:
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        scheduler = RecordingScheduler(pending=[])
        coordinator = _coordinator(
            scheduler=scheduler, executor=object(), recorder=recorder, data_flow=_RecordingDataFlow(), policy="best_effort"
        )
        outcome = CollectorOutcome(held=False, collector_name="stitch", group_id="eg-1", closed_without_plugin="all_members_lost")
        assert coordinator._dispose_collector_outcome(outcome, scope_row_id="row-1") is None
        assert scheduler.calls == []
        assert recorder.seam_calls == []


class TestCollectorEnclosingLoss:
    def _nested_coordinator(self) -> BarrierIntakeCoordinator:
        return _coordinator(
            scheduler=RecordingScheduler(pending=[]),
            executor=object(),
            recorder=_Recorder(release=CollectorRelease(items=(), sink_results=())),
            data_flow=_RecordingDataFlow(),
            policy="best_effort",
            outer=coalesce_binding("merge_outer", member_key="left"),
        )

    @pytest.mark.parametrize("source", ["live", "restored", "both"])
    def test_all_lost_parks_one_distinct_enclosing_loss(self, source: str) -> None:
        coordinator = self._nested_coordinator()
        group = FailedGroup(
            closer_name="stitch", group_id="eg-1", enclosing=OUTER_FORK, enclosing_closer_name="merge_outer", all_members_lost=True
        )
        outcome = CollectorOutcome(held=False, collector_name="stitch", group_id="eg-1", closed_without_plugin="all_members_lost")
        with (
            patch.object(coordinator._settlement, "failed_groups", return_value=(group,)),
            patch.object(coordinator._settlement, "roster_settled", return_value=True),
            patch.object(coordinator._settlement, "enclosing_frame", return_value=(OUTER_FORK, "merge_outer")),
            patch.object(coordinator._settlement, "escalated_member_token", return_value="opener"),
            patch.object(coordinator, "_stage_escalation_loss") as stage,
        ):
            if source != "live":
                coordinator._repark_restored_group_failures()
            if source != "restored":
                assert coordinator._dispose_collector_outcome(outcome, scope_row_id="row-1") is None
            assert coordinator.count_parked_group_failures() == 1
            assert coordinator.owes_escalation()
            coordinator._stage_pending_escalations()
            stage.assert_called_once()
            assert stage.call_args.args == (
                GroupLossSpec(
                    closer_name="merge_outer", group_id="fg_outer", member_key="left", token_id="opener", reason="all_members_lost"
                ),
            )
            assert not coordinator.owes_escalation()

    @pytest.mark.parametrize("failure_first", [False, True])
    def test_failure_and_all_lost_notes_cannot_replace_each_other(self, failure_first: bool) -> None:
        coordinator = self._nested_coordinator()
        outcome = CollectorOutcome(held=False, collector_name="stitch", group_id="eg-1", closed_without_plugin="all_members_lost")

        def fail() -> None:
            coordinator.note_group_failed(closer_name="stitch", group_id="eg-1", reason="collector_missing_members")

        def close() -> None:
            coordinator._dispose_collector_outcome(outcome, scope_row_id="row-1")

        first, second = (fail, close) if failure_first else (close, fail)
        first()
        parked = coordinator._failed_group_notes.copy()
        with pytest.raises(AuditIntegrityError, match="conflicting"):
            second()
        assert coordinator._failed_group_notes == parked

    def test_all_lost_cannot_also_claim_a_collector_failure(self) -> None:
        coordinator = self._nested_coordinator()
        outcome = CollectorOutcome(
            held=False,
            collector_name="stitch",
            group_id="eg-1",
            closed_without_plugin="all_members_lost",
            failure_reason=CollectorGroupFailureReason.COLLECTOR_MISSING_MEMBERS,
        )
        with pytest.raises(OrchestrationInvariantError, match="all_members_lost"):
            coordinator._dispose_collector_outcome(outcome, scope_row_id="row-1")
        assert coordinator._failed_group_notes == {}

    def test_empty_expansion_does_not_owe_an_enclosing_loss(self) -> None:
        coordinator = self._nested_coordinator()
        outcome = CollectorOutcome(held=False, collector_name="stitch", group_id="eg-1", closed_without_plugin="empty_expansion")
        assert coordinator._dispose_collector_outcome(outcome, scope_row_id="row-1") is None
        assert coordinator._failed_group_notes == {}

    def test_unadopted_all_lost_waits_for_scheduled_sibling(self) -> None:
        coordinator = self._nested_coordinator()
        loss = SimpleNamespace(closer_name="merge_outer", reason="all_members_lost", loss_id="outer-loss")
        scheduler = Mock(spec=TokenSchedulerRepository)
        scheduler.group_losses = Mock(spec_set=GroupLossRepository)
        scheduler.adopt_group_losses.side_effect = AssertionError("adopted before scheduled sibling")
        scheduler.list_unadopted_group_losses.return_value = [loss]
        scheduler.group_losses.has_pending_coalesce_sibling.return_value = True
        coordinator._scheduler = scheduler

        assert coordinator._replay_group_losses(PluginContext(run_id="run-1", config={}, landscape=None)) == []
        scheduler.group_losses.has_pending_coalesce_sibling.assert_called_once_with(loss, node_id=NodeID("coalesce::merge_outer"))
        scheduler.adopt_group_losses.assert_not_called()


class TestLossReplayArm:
    def _loss(self) -> SimpleNamespace:
        return SimpleNamespace(
            loss_id="loss-1", closer_name="stitch", group_id="eg-1", member_key="m2", reason="quarantined", token_id="tok-lost"
        )

    def test_loss_replay_release_reports_quarantined_member(self) -> None:
        quarantined = _member("tok-q")
        released = _member("tok-out", path=(OUTER_FORK,))
        outcome = CollectorOutcome(
            held=False,
            consumed_tokens=(_member("tok-a"), quarantined),
            surviving_tokens=(_member("tok-a"),),
            quarantined_tokens=(quarantined,),
            released_tokens=(released,),
            collector_name="stitch",
            group_id="eg-1",
        )
        executor = _LossReplayExecutor(outcome=outcome)
        recorder = _Recorder(release=CollectorRelease(items=(WorkItem(token=released, current_node_id=NodeID("after")),), sink_results=()))
        coordinator = _coordinator(
            scheduler=RecordingScheduler(pending=[], losses=[self._loss()]),
            executor=executor,
            recorder=recorder,
            data_flow=_RecordingDataFlow(terminal_token_ids=frozenset({"tok-q"})),
        )

        pass_outcome = coordinator.run_intake_pass(PluginContext(run_id="run-1", config={}, landscape=None))

        [disposition] = pass_outcome.dispositions
        assert disposition.kind is BarrierIntakeDispositionKind.READY_CONTINUATION
        assert [(result.token.token_id, result.path) for result in disposition.results] == [("tok-q", TerminalPath.QUARANTINED_AT_SOURCE)]
        assert recorder.completed == [("tok-q", TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)]
        assert recorder.sequence == ["seam", "route", "fire", "completed"]

    def test_replay_notifies_with_the_intake_ctx_and_disposes_the_outcome(self) -> None:
        members = (_member("tok-a"),)
        outcome = CollectorOutcome(
            held=False, consumed_tokens=members, collector_name="stitch", group_id="eg-1", failure_reason="collector_missing_members"
        )
        executor = _LossReplayExecutor(outcome=outcome)
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        scheduler = RecordingScheduler(pending=[], losses=[self._loss()])
        coordinator = _coordinator(scheduler=scheduler, executor=executor, recorder=recorder, data_flow=_RecordingDataFlow())
        ctx = PluginContext(run_id="run-1", config={}, landscape=None)

        pass_outcome = coordinator.run_intake_pass(ctx)

        assert scheduler.calls == ["list_pending", "adopt_losses", "release"]
        assert executor.notified == [("stitch", "eg-1", "m2", "quarantined", ctx)]
        assert [d.kind for d in pass_outcome.dispositions] == [BarrierIntakeDispositionKind.TERMINAL]

    def test_replay_skips_a_loss_already_in_executor_memory(self) -> None:
        executor = _LossReplayExecutor(outcome=None, replayed=frozenset({("stitch", "eg-1", "m2")}))
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        scheduler = RecordingScheduler(pending=[], losses=[self._loss()])
        coordinator = _coordinator(scheduler=scheduler, executor=executor, recorder=recorder, data_flow=_RecordingDataFlow())

        coordinator.run_intake_pass(PluginContext(run_id="run-1", config={}, landscape=None))

        assert scheduler.calls == ["list_pending", "adopt_losses"]
        assert executor.notified == []

    def test_replay_without_a_context_fails_closed_on_a_collector_loss(self) -> None:
        executor = _LossReplayExecutor(outcome=None)
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        coordinator = _coordinator(
            scheduler=RecordingScheduler(pending=[], losses=[self._loss()]),
            executor=executor,
            recorder=recorder,
            data_flow=_RecordingDataFlow(),
        )
        with pytest.raises(OrchestrationInvariantError, match="no PluginContext"):
            coordinator.replay_durable_group_losses()
        assert executor.notified == []


class _SweepExecutor:
    """Executor double for the post-restore sweep: returns each scripted
    batch of outcomes per call; a scripted exception is raised on that call
    (the real executor stashes undelivered outcomes and re-delivers on retry)."""

    def __init__(self, script: list[tuple[CollectorOutcome, ...] | Exception], *, pending_closes: bool = False) -> None:
        self.script = list(script)
        self.calls: list[object] = []
        self.pending_closes = pending_closes

    def has_pending_group_closes(self) -> bool:
        return self.pending_closes

    def flush_restored_complete_groups(self, ctx: object) -> tuple[CollectorOutcome, ...]:
        self.calls.append(ctx)
        step = self.script.pop(0) if self.script else ()
        if isinstance(step, Exception):
            raise step
        self.pending_closes = False
        return step

    def has_replayed_member_loss(self, *args: object) -> bool:
        return True

    def accept(self, *args: object, **kwargs: object) -> CollectorOutcome:
        raise AssertionError("not reached")


class TestPostRestoreFlushSweep:
    """META-31: a resumed processor's parked complete rosters are closed by
    the PluginContext-bearing sweep on the first intake pass after the
    restore and disposed through the seam like a live outcome. The sweep's
    position relative to the loss replay in that pass is NOT a contract
    (22ce94253 review M-1): the restore rebuilds losses from the full
    ledger, so the replay never reaches a parked key either way."""

    def _failure(self, group_id: str = "eg-1", token_id: str = "tok-a") -> CollectorOutcome:
        return CollectorOutcome(
            held=False,
            consumed_tokens=(_member(token_id),),
            collector_name="stitch",
            group_id=group_id,
            failure_reason="collector_missing_members",
        )

    def test_restored_close_release_reports_quarantined_member(self) -> None:
        quarantined = _member("tok-q")
        released = _member("tok-out", path=(OUTER_FORK,))
        outcome = CollectorOutcome(
            held=False,
            consumed_tokens=(_member("tok-a"), quarantined),
            surviving_tokens=(_member("tok-a"),),
            quarantined_tokens=(quarantined,),
            released_tokens=(released,),
            collector_name="stitch",
            group_id="eg-1",
        )
        executor = _SweepExecutor(script=[(outcome,)])
        recorder = _Recorder(release=CollectorRelease(items=(WorkItem(token=released, current_node_id=NodeID("after")),), sink_results=()))
        coordinator = _coordinator(
            scheduler=RecordingScheduler(pending=[]),
            executor=executor,
            recorder=recorder,
            data_flow=_RecordingDataFlow(terminal_token_ids=frozenset({"tok-q"})),
            resume_checkpoint_id="ckpt-1",
        )

        pass_outcome = coordinator.run_intake_pass(PluginContext(run_id="run-1", config={}, landscape=None))

        [disposition] = pass_outcome.dispositions
        assert disposition.kind is BarrierIntakeDispositionKind.READY_CONTINUATION
        assert [(result.token.token_id, result.path) for result in disposition.results] == [("tok-q", TerminalPath.QUARANTINED_AT_SOURCE)]
        assert recorder.completed == [("tok-q", TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)]
        assert recorder.sequence == ["seam", "route", "fire", "completed"]

    def test_sweep_runs_once_and_disposes_through_the_seam(self) -> None:
        executor = _SweepExecutor(script=[(self._failure(),)])
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        scheduler = RecordingScheduler(pending=[], losses=[])
        coordinator = _coordinator(
            scheduler=scheduler, executor=executor, recorder=recorder, data_flow=_RecordingDataFlow(), resume_checkpoint_id="ckpt-1"
        )
        ctx = PluginContext(run_id="run-1", config={}, landscape=None)

        first = coordinator.run_intake_pass(ctx)
        second = coordinator.run_intake_pass(ctx)

        assert executor.calls == [ctx]
        assert [c["group_failed"] for c in recorder.seam_calls] == [True]
        assert scheduler.calls == ["list_pending", "release", "list_pending"]
        assert [d.kind for d in first.dispositions] == [BarrierIntakeDispositionKind.TERMINAL]
        assert second.dispositions == ()

    def test_sweep_is_not_owed_on_a_fresh_run(self) -> None:
        executor = _SweepExecutor(script=[(self._failure(),)])
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        coordinator = _coordinator(
            scheduler=RecordingScheduler(pending=[]), executor=executor, recorder=recorder, data_flow=_RecordingDataFlow()
        )
        coordinator.run_intake_pass(PluginContext(run_id="run-1", config={}, landscape=None))
        assert executor.calls == []

    def test_sweep_exception_propagates_and_stays_owed_for_the_retry(self) -> None:
        executor = _SweepExecutor(script=[RuntimeError("flush plugin failed"), (self._failure(),)])
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        coordinator = _coordinator(
            scheduler=RecordingScheduler(pending=[]),
            executor=executor,
            recorder=recorder,
            data_flow=_RecordingDataFlow(),
            resume_checkpoint_id="ckpt-1",
        )
        ctx = PluginContext(run_id="run-1", config={}, landscape=None)
        with pytest.raises(RuntimeError, match="flush plugin failed"):
            coordinator.run_intake_pass(ctx)
        assert recorder.seam_calls == []
        retry = coordinator.run_intake_pass(ctx)
        assert len(executor.calls) == 2
        assert [d.kind for d in retry.dispositions] == [BarrierIntakeDispositionKind.TERMINAL]

    @pytest.mark.parametrize("restored", [False, True], ids=["fresh-deferred", "restored"])
    def test_a_raising_disposition_holds_the_remaining_swept_outcomes_for_the_retry(
        self, monkeypatch: pytest.MonkeyPatch, restored: bool
    ) -> None:
        """22ce94253 review I-1: the executor has durably closed every swept
        group by the time it returns; an outcome whose disposition raises,
        and every outcome after it, must survive to the next pass."""
        outcomes = (self._failure("eg-1", "tok-a"), self._failure("eg-2", "tok-b"), self._failure("eg-3", "tok-c"))
        executor = _SweepExecutor(script=[outcomes], pending_closes=not restored)
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        seam = recorder.record_group_member_terminals
        armed = [True]

        def raising_seam(consumed_tokens: tuple[TokenInfo, ...], **kwargs: object) -> list[RowResult]:
            if armed[0] and consumed_tokens[0].token_id == "tok-b":
                armed[0] = False
                raise LandscapeRecordError("terminal write failed")
            return seam(consumed_tokens, **kwargs)

        monkeypatch.setattr(recorder, "record_group_member_terminals", raising_seam)
        scheduler = RecordingScheduler(pending=[])
        coordinator = _coordinator(
            scheduler=scheduler,
            executor=executor,
            recorder=recorder,
            data_flow=_RecordingDataFlow(),
            resume_checkpoint_id="ckpt-1" if restored else None,
        )
        ctx = PluginContext(run_id="run-1", config={}, landscape=None)

        with pytest.raises(LandscapeRecordError, match="terminal write failed"):
            coordinator.run_intake_pass(ctx)

        assert [c["consumed"] for c in recorder.seam_calls] == [("tok-a",)]
        held = [o.group_id for o in coordinator._undisposed_sweep_outcomes]
        assert (coordinator._collector_restore_sweep_owed, held) == (restored, ["eg-2", "eg-3"])
        assert executor.has_pending_group_closes() is False

        retry = coordinator.run_intake_pass(ctx)

        assert executor.calls == [ctx], "the executor returned normally; the retry resumes from the held list"
        assert [c["consumed"] for c in recorder.seam_calls] == [("tok-a",), ("tok-b",), ("tok-c",)]
        assert [d.kind for d in retry.dispositions] == [BarrierIntakeDispositionKind.TERMINAL] * 2
        assert (coordinator._collector_restore_sweep_owed, coordinator._undisposed_sweep_outcomes) == (False, [])
        assert scheduler.calls == ["list_pending", "release", "list_pending", "release", "release"]
        assert coordinator.run_intake_pass(ctx).dispositions == ()

    def test_a_lost_lease_inside_a_disposition_keeps_the_sweep_owed(self) -> None:
        """The reviewer's reachable raise: ``mark_blocked_barrier_terminal``
        -> ``SchedulerLeaseLostError`` AFTER the seam wrote eg-2's terminals.
        The retry re-disposes eg-2 from the held list (the seam's own
        missing-terminal skip / duplicate detection covers the re-run) and
        then eg-3; nothing is dropped and eg-1 is never disposed twice."""
        outcomes = (self._failure("eg-1", "tok-a"), self._failure("eg-2", "tok-b"), self._failure("eg-3", "tok-c"))
        executor = _SweepExecutor(script=[outcomes])
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))

        class _LeaseLosingScheduler(RecordingScheduler):
            def __init__(self) -> None:
                super().__init__(pending=[])
                self.armed = True

            def mark_blocked_barrier_terminal(self, *, token_ids: Any, release_context: Any = None, **kwargs: object) -> int:
                if self.armed and tuple(token_ids) == ("tok-b",):
                    self.armed = False
                    raise SchedulerLeaseLostError(work_item_id="wi-b", lease_owner="leader-1", run_id="run-1")
                return super().mark_blocked_barrier_terminal(token_ids=token_ids, release_context=release_context, **kwargs)

        scheduler = _LeaseLosingScheduler()
        coordinator = _coordinator(
            scheduler=scheduler, executor=executor, recorder=recorder, data_flow=_RecordingDataFlow(), resume_checkpoint_id="ckpt-1"
        )
        ctx = PluginContext(run_id="run-1", config={}, landscape=None)

        with pytest.raises(SchedulerLeaseLostError):
            coordinator.run_intake_pass(ctx)
        held = [o.group_id for o in coordinator._undisposed_sweep_outcomes]
        assert (coordinator._collector_restore_sweep_owed, held) == (True, ["eg-2", "eg-3"])

        retry = coordinator.run_intake_pass(ctx)

        assert executor.calls == [ctx]
        assert [c["consumed"] for c in recorder.seam_calls] == [("tok-a",), ("tok-b",), ("tok-b",), ("tok-c",)]
        assert [d.kind for d in retry.dispositions] == [BarrierIntakeDispositionKind.TERMINAL] * 2
        assert [r["scope_row_id"] for r in scheduler.release_contexts] == ["row-1"] * 3
        assert (coordinator._collector_restore_sweep_owed, coordinator._undisposed_sweep_outcomes) == (False, [])


class TestCollectorMemberCountersMeta32:
    """META-32 (a): collector members consumed into a release carry
    (SUCCESS, COALESCED) with sink_name None and are NOT counted; the release
    is an ordinary (SUCCESS, DEFAULT_FLOW) success. So N members + 1 release
    derive rows_succeeded == 1 and rows_coalesced == 0."""

    def test_members_are_uncounted_and_the_release_counts_once(self) -> None:
        from elspeth.contracts.audit import TokenRef
        from elspeth.engine.orchestrator import run_status

        factory, proc = _seam_processor()
        members = (_member("tok-a"), _member("tok-b"), _member("tok-c"))
        for token in members:
            _persist_token_for_scheduler(factory, token)
        proc._record_group_member_terminals(
            members,
            group_id=EXPAND.group_id,
            failure_reason="",
            child_items=[],
            group_failed=False,
            frame_kind=FrameKind.EXPAND,
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.COALESCED,
        )
        released = make_token_info(row_id="row-1", token_id="tok-out")
        _persist_token_for_scheduler(factory, released)
        factory.data_flow.record_token_outcome_leader(
            coordination_token=leader_coordination_token(factory, "test-run"),
            ref=TokenRef(token_id="tok-out", run_id="test-run"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="out",
        )

        _status, counters = run_status.derive_terminal_status_from_audit(factory, "test-run")
        assert (counters.rows_succeeded, counters.rows_coalesced) == (1, 0)

        # The discriminator is load-bearing: counting every (SUCCESS, COALESCED)
        # row would tally the three members as outputs.
        with patch.object(run_status, "is_counted_coalesced_output", return_value=True):
            _status, mutated = run_status.derive_terminal_status_from_audit(factory, "test-run")
        assert (mutated.rows_succeeded, mutated.rows_coalesced) == (4, 3)


class TestCoalesceFailVerdictKeyMeta38:
    """META-38 sixth site: a collector release arriving at a coalesce carries
    its release-group EXPAND frame innermost; the coalesce's FAIL verdict
    must be parked under the BRANCH's FORK group (a search), never under
    the release group ``[-1]`` names."""

    def _coordinator(self) -> BarrierIntakeCoordinator:
        recorder = _Recorder(release=CollectorRelease(items=(), sink_results=()))
        return _coordinator(
            scheduler=RecordingScheduler(pending=[]), executor=_SweepExecutor(script=[]), recorder=recorder, data_flow=_RecordingDataFlow()
        )

    def test_release_token_verdict_is_keyed_on_the_fork_group_not_the_release_group(self) -> None:
        coordinator = self._coordinator()
        fork = LineageFrame(kind=FrameKind.FORK, group_id="fg-1", member_key="analysis")
        release = LineageFrame(kind=FrameKind.EXPAND, group_id="rel-1", member_key="tok-rel")
        token = make_token_info(row_id="row-1", token_id="tok-rel", lineage_path=(OUTER_FORK, fork, release))

        coordinator._note_coalesce_group_failed_from_token(closer_name="merge", token=token, reason="group_failed")

        assert {key: note.failure_reason for key, note in coordinator._failed_group_notes.items()} == {("merge", "fg-1"): "group_failed"}

    def test_a_path_with_no_fork_frame_fails_closed(self) -> None:
        coordinator = self._coordinator()
        token = make_token_info(row_id="row-1", token_id="tok-x", lineage_path=(EXPAND,))
        with pytest.raises(OrchestrationInvariantError, match="no FORK"):
            coordinator._note_coalesce_group_failed_from_token(closer_name="merge", token=token, reason="group_failed")
        assert coordinator._failed_group_notes == {}


class TestSeamTruncatesThroughReleaseFramesMeta38:
    """META-38 fifth site: the settle seam's consumed-token pop. A consumed
    member that is itself a collector release (collector-in-collector)
    carries its own release-group EXPAND frame ABOVE the frame the closer
    closes; the seam truncates through it — the caller supplies the
    closer's group id, the durable release fact is read, nothing is derived
    from ``[-1]``."""

    def test_release_member_of_the_outer_group_is_truncated_at_the_outer_frame(self) -> None:
        from elspeth.contracts.audit import TokenRef

        factory, proc = _seam_processor()
        run_id = "test-run"
        row, root = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run_id),
            source_node_id="source-0",
            row_index=1,
            data={"seed": 1},
            source_row_index=1,
            ingest_sequence=1,
        )
        contract = make_contract()
        outer_members, outer_gid = factory.data_flow.expand_token(
            member_token=leader_coordination_token(factory, run_id).membership,
            parent_ref=TokenRef(token_id=root.token_id, run_id=run_id),
            row_id=row.row_id,
            child_payloads=[{"p": 0}],
            output_contract=contract,
        )
        inner_members, inner_gid = factory.data_flow.expand_token(
            member_token=leader_coordination_token(factory, run_id).membership,
            parent_ref=TokenRef(token_id=outer_members[0].token_id, run_id=run_id),
            row_id=row.row_id,
            child_payloads=[{"s": 0}],
            output_contract=contract,
        )
        committed = factory.data_flow.collect_tokens(
            coordination_token=leader_coordination_token(factory, run_id),
            member_refs=[TokenRef(token_id=inner_members[0].token_id, run_id=run_id)],
            group_id=inner_gid,
            collector_node_id="collector-inner",
            output_payloads=[{"assembled": True}],
            output_contracts=[contract],
        )
        [release] = committed.children
        lineage = factory.data_flow.load_lineage_paths(run_id, [release.token_id])[release.token_id]
        release_token = make_token_info(row_id=row.row_id, token_id=release.token_id, lineage_path=lineage)
        assert [f.group_id for f in lineage] == [outer_gid, committed.release_group_id]

        with patch.object(proc, "_settle_member_losses", return_value=[]) as walk:
            proc._record_group_member_terminals(
                (release_token,),
                group_id=outer_gid,
                failure_reason="collector_missing_members",
                child_items=[],
                group_failed=True,
                frame_kind=FrameKind.EXPAND,
            )

        # The escalation walk continues from the path BELOW the outer frame —
        # the release-group frame is gone too, never left as a phantom.
        (remaining_token, _reason, _items), _kwargs = walk.call_args
        assert remaining_token.lineage_path == ()
        # The walk read the fact for the release frame (skipped) and for the
        # outer frame (its own group) — both from the durable row.
        assert proc._token_manager._release_group_memo == {(run_id, committed.release_group_id): True, (run_id, outer_gid): False}
