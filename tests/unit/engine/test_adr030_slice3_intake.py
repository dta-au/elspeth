# tests/unit/engine/test_adr030_slice3_intake.py
"""ADR-030 slice 3 — journal-first barrier acceptance (§E.2/§E.3/§E.3a/§E.5, §D, §H).

The §H test battery owed by the slice:

* §H 476 — backdated accept timing: a batch's timeout fire time is a pure
  function of durable state (``barrier_blocked_at(oldest member) +
  timeout_seconds``), invariant whether acceptance happened at the same
  leader's next-iteration intake or at a takeover leader's delayed intake.
* §H 477 — per-firing-group snapshot algebra lives in
  tests/unit/core/landscape/test_scheduler_repository_complete_barrier.py
  (slice-3 step 1); the engine-side wiring (snapshot == buffered batch /
  fired group) is exercised here through the intake-fired flush paths.
* §H 478 — late-branch §E.3a release: a branch arriving after its group
  completed is journal-released by the intake with a ``late_arrival``
  release context and surfaces a FAILURE RowResult.
* §H 479 — §E.5 branch-loss hand-off: the durable loss record commits with
  the branch's own disposition, the must-fail group fails within ONE drain
  step of the loss (record-then-notify), and the loss survives takeover
  (restore seeds executor memory from the ledger).
* §H 480 — §D step-2 EOF gating: the final flush is refused while the
  journal still holds READY/LEASED work that could deposit a new arrival; a
  slow in-flight row joins the SINGLE final batch.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import select, update

from elspeth.contracts import TokenInfo, TransformResult
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT
from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.enums import FrameKind, TerminalOutcome, TerminalPath, TriggerType
from elspeth.contracts.errors import OrchestrationInvariantError, RunLeadershipLostError, RunMembershipLostError
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.types import BranchName, CoalesceName, NodeID
from elspeth.core.config import AggregationSettings
from elspeth.core.dag.group_bindings import CloserKind, GroupBinding
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.schema import (
    group_losses_table,
    run_coordination_table,
    scheduler_events_table,
    token_work_items_table,
)
from elspeth.engine.clock import MockClock
from elspeth.engine.coalesce_executor import CoalesceExecutor, CoalesceOutcome
from elspeth.engine.orchestrator.leader_drain import run_end_of_input_barrier_flush
from elspeth.engine.orchestrator.types import ExecutionCounters, PipelineConfig
from elspeth.engine.processor import _LiveBarrierHold
from elspeth.testing import make_row, make_token_info
from tests.fixtures.factories import make_context
from tests.fixtures.group_lineage import ensure_fork_group_record
from tests.fixtures.landscape import age_barrier_hold
from tests.unit.engine.test_processor import (
    BarrierJournalRestoreContext,
    _make_claimed_work_item,
    _make_factory,
    _make_mock_transform,
    _make_processor,
    _make_source_row,
    _persist_blocked_scheduler_work,
)

AGG_NODE = NodeID("agg-1")


def _agg_processor(
    factory: Any,
    *,
    trigger: dict[str, Any],
    transform: Any,
    clock: Any = None,
    barrier_restore: Any = None,
    output_mode: str = "passthrough",
) -> Any:
    return _make_processor(
        factory,
        node_step_map={NodeID("source-0"): 0, AGG_NODE: 1},
        node_to_next={NodeID("source-0"): AGG_NODE, AGG_NODE: None},
        node_to_plugin={AGG_NODE: transform},
        aggregation_settings={
            AGG_NODE: AggregationSettings(
                name="batch_agg",
                plugin="agg-transform",
                input="default",
                on_error="discard",
                trigger=trigger,
                output_mode=output_mode,
            ),
        },
        clock=clock,
        barrier_restore=barrier_restore,
    )


def _passthrough_flush_transform() -> Mock:
    transform = _make_mock_transform(
        node_id=str(AGG_NODE),
        name="agg-transform",
        is_batch_aware=True,
        on_success="agg_sink",
    )

    def _process(rows: list[Any], ctx: Any) -> TransformResult:
        # success_multi requires ONE shared contract instance across rows.
        from elspeth.contracts.schema_contract import PipelineRow

        shared_contract = rows[0].contract
        return TransformResult.success_multi(
            [PipelineRow(row.to_dict(), shared_contract) for row in rows],
            success_reason={"action": "passthrough"},
        )

    transform.process.side_effect = _process
    return transform


class TestBackdatedAcceptTiming:
    """§H 476 — the trigger anchor is a pure function of durable state."""

    def test_timeout_anchor_is_blocked_at_even_when_adoption_is_delayed(self) -> None:
        """A takeover leader adopting a row 500 s after it blocked inherits the original anchor.

        The intake-pending row blocked at T0; the (resume-shaped) leader's
        first intake runs at T0+500. With live-clock anchoring the timeout
        (1000 s) would fire at T0+1500; the §E.2 backdated accept anchors it
        at T0, so it fires at T0+1000 — invariant under takeover (§H 476).
        """
        clock = MockClock(start=1_700_000_000.0)
        db, factory = _make_factory()
        transform = _passthrough_flush_transform()
        processor = _agg_processor(
            factory,
            trigger={"timeout_seconds": 1000},
            transform=transform,
            clock=clock,
            barrier_restore=BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-takeover",
                barrier_scalars=None,
                batch_id_remap={},
            ),
        )
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )

        # T0: a prior leader deposited the BLOCKED row and crashed before
        # adoption (barrier_adopted_epoch stays NULL).
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        work_item_id = _persist_blocked_scheduler_work(
            factory, processor, token, node_id=AGG_NODE, barrier_key=str(AGG_NODE), adopted=False
        )

        # T0+500: the new leader's first intake adopts with the backdated anchor.
        # The hold's age is measured on the Landscape database clock (ADR-047),
        # which the mock clock cannot move: the 500 seconds are written into
        # the row's past while the mock clock paces the trigger. Real time
        # that passes before the intake adds to the age, hence the wide times.
        clock.advance(500.0)
        age_barrier_hold(db.engine, work_item_id, seconds_ago=500.0)
        intake_results = processor.run_barrier_intake(ctx)
        [arrival] = intake_results
        assert (arrival.token.token_id, arrival.outcome, arrival.path) == (token.token_id, None, TerminalPath.BUFFERED)
        assert processor.run_barrier_intake(ctx) == []
        assert processor.get_aggregation_buffer_count(AGG_NODE) == 1

        # T0+900: not yet — anchored at T0, not at adoption (T0+500).
        clock.advance(400.0)
        should_flush, _ = processor.check_aggregation_timeout(AGG_NODE)
        assert should_flush is False

        # T0+1050: fires. (Live-clock anchoring would not fire until T0+1500.)
        clock.advance(150.0)
        should_flush, trigger_type = processor.check_aggregation_timeout(AGG_NODE)
        assert should_flush is True
        assert trigger_type is TriggerType.TIMEOUT

    def test_buffered_outcome_recorded_at_is_backdated_to_blocked_at(self) -> None:
        """The adoption verb's BUFFERED outcome carries the durable arrival instant."""
        clock = MockClock(start=1_700_000_000.0)
        _db, factory = _make_factory()
        transform = _passthrough_flush_transform()
        processor = _agg_processor(factory, trigger={"count": 5}, transform=transform, clock=clock)
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )

        results = processor.process_row(
            row_index=0,
            source_row=_make_source_row({"value": 1}),
            transforms=[transform],
            ctx=ctx,
            source_row_index=0,
            ingest_sequence=0,
        )
        assert [(r.outcome, r.path) for r in results] == [(None, TerminalPath.BUFFERED)]
        token_id = results[0].token.token_id

        outcome = factory.data_flow.get_token_outcome(token_id)
        assert outcome is not None
        with factory.scheduler._engine.connect() as conn:
            blocked_at = conn.execute(
                select(token_work_items_table.c.barrier_blocked_at).where(token_work_items_table.c.token_id == token_id)
            ).scalar_one()
        assert outcome.recorded_at.replace(tzinfo=None) == blocked_at.replace(tzinfo=None)


class TestLateArrivalRelease:
    """§H 478 / §E.3a — late branches are journal-released by the intake."""

    def test_late_arrival_is_released_with_late_arrival_context(self) -> None:
        late_token = TokenInfo(
            row_id="row-1",
            token_id="tok-late",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-adr030-test", member_key="path_b"),),
        )
        coalesce = Mock(spec=CoalesceExecutor)
        coalesce.accept.return_value = CoalesceOutcome(
            held=False,
            failure_reason="late_arrival_after_merge",
            consumed_tokens=(late_token,),
            late_arrival=True,
        )
        db, factory = _make_factory()
        processor = _make_processor(
            factory,
            coalesce_executor=coalesce,
            coalesce_node_ids={CoalesceName("merge"): NodeID("coalesce::merge")},
            branch_to_coalesce={BranchName("path_a"): CoalesceName("merge"), BranchName("path_b"): CoalesceName("merge")},
            node_step_map={NodeID("coalesce::merge"): 2},
        )
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )
        _persist_blocked_scheduler_work(
            factory, processor, late_token, node_id=NodeID("coalesce::merge"), barrier_key="merge", adopted=False
        )
        processor._live_barrier_holds[late_token.token_id] = _LiveBarrierHold(
            token=late_token, barrier_key="merge", arrived_monotonic=processor._clock.monotonic()
        )

        results, child_items = processor._run_barrier_intake_pass(ctx)

        assert child_items == []
        assert len(results) == 1
        assert (results[0].outcome, results[0].path) == (TerminalOutcome.FAILURE, TerminalPath.UNROUTED)

        with db.connection() as conn:
            status = conn.execute(
                select(token_work_items_table.c.status).where(token_work_items_table.c.token_id == "tok-late")
            ).scalar_one()
            release_contexts = (
                conn.execute(
                    select(scheduler_events_table.c.context_json)
                    .where(scheduler_events_table.c.token_id == "tok-late")
                    .where(scheduler_events_table.c.event_type == "mark_blocked_barrier_terminal")
                )
                .scalars()
                .all()
            )
        # Run-completable: the late row reached TERMINAL in the same drain
        # iteration (§E.3a), so finalize's unresolved-work invariant passes.
        assert status == TokenWorkStatus.TERMINAL.value
        assert len(release_contexts) == 1
        assert '"late_arrival":true' in release_contexts[0]
        assert '"reason":"late_arrival_after_merge"' in release_contexts[0]
        assert '"scope_row_id":"row-1"' in release_contexts[0]
        assert processor.has_unresolved_scheduler_work() is False


class TestGroupLossHandOff:
    """§H 479 / §6.2 — record-then-notify, one-drain-step must-fail, takeover."""

    def _forked_processor(self, factory: Any, coalesce_executor: Any, *, barrier_restore: Any = None) -> Any:
        return _make_processor(
            factory,
            coalesce_executor=coalesce_executor,
            coalesce_node_ids={CoalesceName("merge"): NodeID("coalesce::merge")},
            branch_to_coalesce={"path_a": CoalesceName("merge"), "path_b": CoalesceName("merge")},
            node_step_map={NodeID("coalesce::merge"): 2},
            barrier_restore=barrier_restore,
        )

    def test_loss_staged_for_an_enclosing_closer_that_was_told_is_committed_as_applied(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An inner group's failure stages the enclosing member's loss. Where the enclosing
        coalesce is told in memory at that moment, the loss is committed already adopted."""
        coalesce = Mock(spec=CoalesceExecutor)
        coalesce.notify_branch_lost.return_value = None
        _db, factory = _make_factory()
        processor = self._forked_processor(factory, coalesce)
        remaining = TokenInfo(
            row_id="row-1",
            token_id="tok-inner",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-adr030-test", member_key="path_b"),),
        )
        monkeypatch.setattr(processor, "_resolve_member_token_id", lambda frame: "tok-lost")

        assert processor._settle_member_losses(remaining, "inner_failure", [], escalated=True) == []

        coalesce.notify_branch_lost.assert_called_once()
        (spec,) = processor._pending_group_losses
        assert spec.reason == "group_failed"
        assert spec.applied_in_memory_epoch == processor._require_coordination_token().leader_epoch

    def test_loss_staged_without_an_in_memory_notification_is_left_for_the_replay(self) -> None:
        """A caller that asks for no in-memory notification leaves the loss unadopted."""
        coalesce = Mock(spec=CoalesceExecutor)
        _db, factory = _make_factory()
        processor = self._forked_processor(factory, coalesce)
        losing = TokenInfo(
            row_id="row-1",
            token_id="tok-lost",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-adr030-test", member_key="path_b"),),
        )

        assert processor._settle_member_losses(losing, "quarantined", [], notify_in_memory=False) == []

        coalesce.notify_branch_lost.assert_not_called()
        (spec,) = processor._pending_group_losses
        assert spec.applied_in_memory_epoch is None

    def test_loss_staged_for_an_enclosing_collector_is_left_for_the_replay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A collector is not told inside the walk: its loss is applied by the intake replay, so an
        inner group's failure recorded against an enclosing scope member stays unadopted."""
        coalesce = Mock(spec=CoalesceExecutor)
        _db, factory = _make_factory()
        processor = self._forked_processor(factory, coalesce)
        frame = LineageFrame(kind=FrameKind.EXPAND, group_id="g-outer", member_key="member-1")
        remaining = TokenInfo(row_id="row-1", token_id="tok-inner", row_data=make_row({}), lineage_path=(frame,))
        binding = GroupBinding(
            kind=FrameKind.EXPAND,
            opener_node_id=NodeID("outer-explode"),
            opener_name="outer_explode",
            closer_node_id=NodeID("collector-outer"),
            closer_name="outer_stitch",
            closer_kind=CloserKind.COLLECTOR,
            policy="require_all",
            member_roster=(),
        )
        monkeypatch.setattr(processor, "_first_bound_frame", lambda token: (frame, binding))
        monkeypatch.setattr(processor, "_resolve_member_token_id", lambda frame: "tok-lost")

        assert processor._settle_member_losses(remaining, "inner_failure", [], escalated=True) == []

        coalesce.notify_branch_lost.assert_not_called()
        (spec,) = processor._pending_group_losses
        assert (spec.closer_name, spec.reason) == ("outer_stitch", "group_failed")
        assert spec.applied_in_memory_epoch is None

    def test_loss_staged_by_a_worker_with_no_executor_is_left_for_the_replay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A worker that holds no coalesce executor cannot tell the closer, so its loss stays unadopted."""
        _db, factory = _make_factory()
        processor = self._forked_processor(factory, None)
        remaining = TokenInfo(
            row_id="row-1",
            token_id="tok-inner",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-adr030-test", member_key="path_b"),),
        )
        monkeypatch.setattr(processor, "_resolve_member_token_id", lambda frame: "tok-lost")

        assert processor._settle_member_losses(remaining, "inner_failure", [], escalated=True) == []

        (spec,) = processor._pending_group_losses
        assert spec.applied_in_memory_epoch is None

    def test_loss_record_rides_the_failing_branch_disposition(self) -> None:
        """A failing branch's durable loss commits with its mark_failed, and the
        require_all must-fail consequence surfaces in the SAME drain step."""
        held_token = TokenInfo(
            row_id="row-1",
            token_id="tok-held",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-adr030-test", member_key="path_a"),),
        )
        coalesce = Mock(spec=CoalesceExecutor)
        # The in-claim notify (retained at N=1) fails the group immediately.
        coalesce.notify_branch_lost.return_value = CoalesceOutcome(
            held=False,
            failure_reason="branch_lost:path_b",
            consumed_tokens=(held_token,),
        )
        db, factory = _make_factory()
        processor = self._forked_processor(factory, coalesce)
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )
        # Sibling A is durably held (post-adoption image).
        _persist_blocked_scheduler_work(
            factory, processor, held_token, node_id=NodeID("coalesce::merge"), barrier_key="merge", adopted=True
        )
        opener = factory.data_flow.create_token(held_token.row_id, coordination_token=processor._require_coordination_token())
        ensure_fork_group_record(factory, run_id="test-run", group_id="fg-adr030-test", opener_token_id=opener.token_id)

        # Branch B's claim ends in a lossy FAILURE disposition.
        losing_token = TokenInfo(
            row_id="row-1",
            token_id="tok-lost",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-adr030-test", member_key="path_b"),),
        )
        sibling_results = processor._settle_member_losses(losing_token, "quarantined:boom", [])
        assert len(sibling_results) == 1  # must-fail within the same drain step
        assert sibling_results[0].token.token_id == "tok-held"

        # The staged loss rides the claim's own disposition transaction.
        # Frame-authenticated (spec §6.2): the claim guard checks the staged
        # spec's (group_id, member_key) against the CLAIMED token's own
        # lineage_path, which is the losing token's own frame here.
        claimed = _make_claimed_work_item(token_id="tok-lost", lineage_path=losing_token.lineage_path)
        losses = processor._take_claim_group_losses(claimed)
        assert len(losses) == 1
        (spec,) = losses
        assert (spec.closer_name, spec.group_id, spec.member_key, spec.token_id) == ("merge", "fg-adr030-test", "path_b", "tok-lost")

        # Drive the disposition the drain would issue and prove atomic commit.
        from tests.unit.engine.test_processor import _persist_token_for_scheduler

        _persist_token_for_scheduler(factory, losing_token, ingest_sequence=0)
        member_token = processor._require_member_token()
        item = factory.scheduler.enqueue_ready_claimed(
            member_token=member_token,
            token_id="tok-lost",
            row_id="row-1",
            node_id="coalesce::merge",
            step_index=2,
            ingest_sequence=0,
            row_payload_json=factory.scheduler.serialize_row_payload(losing_token.row_data),
            lease_owner=member_token.worker_id,
            lease_seconds=60,
        )
        factory.scheduler.mark_failed(
            work_item_id=item.work_item_id,
            expected_lease_owner=member_token.worker_id,
            member_token=member_token,
            group_losses=losses,
        )
        with db.connection() as conn:
            loss_rows = conn.execute(select(group_losses_table)).mappings().all()
        assert len(loss_rows) == 1
        assert loss_rows[0]["member_key"] == "path_b"
        # The coalesce was told inside the claim, so the row is committed
        # already adopted: nothing is left for a replay.
        assert spec.applied_in_memory_epoch == processor._require_coordination_token().leader_epoch
        assert loss_rows[0]["adopted_epoch"] == spec.applied_in_memory_epoch
        # GroupLossSpec carries no recorded_by (unlike the retired
        # BranchLossSpec): the disposition layer stamps the lease owner it
        # already holds — the attribution invariant moves to this durable
        # ledger row.
        assert loss_rows[0]["recorded_by"] == member_token.worker_id

        # The next intake marks the loss adopted; the in-memory replay dedups
        # via has_recorded_branch_loss (record-then-notify already ran).
        coalesce.has_recorded_branch_loss.return_value = True
        results, child_items = processor._run_barrier_intake_pass(ctx)
        assert results == [] and child_items == []
        coalesce.notify_branch_lost.assert_called_once()  # the in-claim call only
        with db.connection() as conn:
            adopted_epoch = conn.execute(select(group_losses_table.c.adopted_epoch)).scalar_one()
        assert adopted_epoch == 1

    def _take_the_seat_over(self, db: Any, factory: Any) -> None:
        """Another worker takes the lapsed seat, as a resume does."""
        with db.engine.begin() as conn:
            lapsed = read_landscape_transaction_time(conn) - timedelta(seconds=1)
            conn.execute(update(run_coordination_table).values(leader_heartbeat_expires_at=lapsed))
        factory.run_coordination.acquire_run_leadership(
            run_id="test-run", worker_id=mint_worker_id("test-run"), window_seconds=60.0, entry_point="resume"
        )

    def _claim_that_lost_a_branch(self, made: tuple[Any, Any] | None = None) -> tuple[Any, Any, Any, Any, Any]:
        """A leader's claim whose branch was lost, its enclosing coalesce told, the loss staged as applied.

        ``made`` is a (database, factory) pair holding run "test-run" led by the test leader; an
        in-memory one is built when it is not given.
        """
        from tests.unit.engine.test_processor import _persist_token_for_scheduler

        coalesce = Mock(spec=CoalesceExecutor)
        coalesce.notify_branch_lost.return_value = None
        db, factory = made if made is not None else _make_factory()
        processor = self._forked_processor(factory, coalesce)
        losing_token = TokenInfo(
            row_id="row-1",
            token_id="tok-lost",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-adr030-test", member_key="path_b"),),
        )
        assert processor._settle_member_losses(losing_token, "quarantined:boom", []) == []
        losses = processor._take_claim_group_losses(_make_claimed_work_item(token_id="tok-lost", lineage_path=losing_token.lineage_path))
        (spec,) = losses
        assert spec.applied_in_memory_epoch == processor._require_coordination_token().leader_epoch
        _persist_token_for_scheduler(factory, losing_token, ingest_sequence=0)
        member_token = processor._require_member_token()
        item = factory.scheduler.enqueue_ready_claimed(
            member_token=member_token,
            token_id="tok-lost",
            row_id="row-1",
            node_id="coalesce::merge",
            step_index=2,
            ingest_sequence=0,
            row_payload_json=factory.scheduler.serialize_row_payload(losing_token.row_data),
            lease_owner=member_token.worker_id,
            lease_seconds=60,
        )
        return db, factory, processor, item, losses

    @pytest.mark.parametrize("deposed", [False, True])
    def test_a_deposed_leader_commits_no_loss_with_its_claim(self, deposed: bool) -> None:
        """A loss staged as applied rides the claim's disposition. Once another worker holds the
        seat, the old leader's disposition is refused and no loss row is written."""
        self.check_no_loss_with_the_claim(deposed)

    def check_no_loss_with_the_claim(self, deposed: bool, made: tuple[Any, Any] | None = None) -> None:
        db, factory, processor, item, losses = self._claim_that_lost_a_branch(made)
        member_token = processor._require_member_token()

        def dispose() -> None:
            factory.scheduler.mark_failed(
                work_item_id=item.work_item_id,
                expected_lease_owner=member_token.worker_id,
                member_token=member_token,
                group_losses=losses,
            )

        if deposed:
            self._take_the_seat_over(db, factory)
            with pytest.raises(RunMembershipLostError):
                dispose()
        else:
            dispose()

        with db.connection() as conn:
            adopted = conn.execute(select(group_losses_table.c.adopted_epoch)).scalars().all()
        assert adopted == ([] if deposed else [losses[0].applied_in_memory_epoch])

    @pytest.mark.parametrize("deposed", [False, True])
    def test_a_deposed_leader_commits_no_loss_outside_a_claim(self, deposed: bool) -> None:
        """A loss staged as applied by a walk outside any claim rides the leader's own barrier
        completion. Once another worker leads, that completion is refused and no loss row is written."""
        self.check_no_loss_outside_a_claim(deposed)

    @pytest.mark.parametrize("check", ["with_the_claim", "outside_a_claim"])
    def test_the_deposed_leader_checks_run_on_a_database_built_by_the_caller(self, check: str) -> None:
        """The PostgreSQL variant hands these checks its own database and run; the same hand-over on SQLite."""
        from elspeth.core.landscape.database import LandscapeDB
        from tests.fixtures.landscape import make_recorder_with_run
        from tests.unit.engine.test_processor import _TEST_LEADER_WORKER_ID

        for deposed in (False, True):
            db = LandscapeDB.in_memory()
            setup = make_recorder_with_run(
                run_id="test-run",
                source_node_id="source-0",
                source_plugin_name="test-source",
                leader_worker_id=_TEST_LEADER_WORKER_ID,
                db=db,
            )
            if check == "with_the_claim":
                self.check_no_loss_with_the_claim(deposed, (db, setup.factory))
            else:
                self.check_no_loss_outside_a_claim(deposed, (db, setup.factory))

    def check_no_loss_outside_a_claim(self, deposed: bool, made: tuple[Any, Any] | None = None) -> None:
        db, factory, processor, _item, losses = self._claim_that_lost_a_branch(made)
        held_token = TokenInfo(
            row_id="row-1",
            token_id="tok-held",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-adr030-test", member_key="path_a"),),
        )
        _persist_blocked_scheduler_work(
            factory, processor, held_token, node_id=NodeID("coalesce::merge"), barrier_key="merge", adopted=True
        )
        coordination_token = processor._require_coordination_token()

        def complete() -> None:
            factory.scheduler.mark_blocked_barrier_terminal(
                barrier_key="merge",
                token_ids=("tok-held",),
                coordination_token=coordination_token,
                group_losses=losses,
            )

        if deposed:
            self._take_the_seat_over(db, factory)
            with pytest.raises(RunLeadershipLostError):
                complete()
        else:
            complete()

        with db.connection() as conn:
            adopted = conn.execute(select(group_losses_table.c.adopted_epoch)).scalars().all()
        assert adopted == ([] if deposed else [losses[0].applied_in_memory_epoch])

    def test_loss_survives_takeover_via_restore_ledger_seed(self) -> None:
        """§E.4/§E.5: the new leader rebuilds lost_branches from the durable ledger."""
        _db, factory = _make_factory()
        bootstrap = self._forked_processor(factory, Mock(spec=CoalesceExecutor))
        # Durable image left by the dead leader: branch A held+adopted at the
        # coalesce, branch B's loss recorded with its disposition.
        held_token = TokenInfo(
            row_id="row-1",
            token_id="tok-held",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-adr030-test", member_key="path_a"),),
        )
        _persist_blocked_scheduler_work(
            factory, bootstrap, held_token, node_id=NodeID("coalesce::merge"), barrier_key="merge", adopted=True
        )
        # Simulate the OPEN node_state hold that accept() writes (§E.2: the
        # adoption CAS committed AND accept() ran before the crash).  Without
        # this the restore reconcile classifies the row as a crash-window
        # holdless item and resets it to intake-pending instead of restoring it.
        factory.execution.begin_node_state(
            token_id="tok-held",
            node_id="coalesce::merge",
            member_token=bootstrap._require_member_token(),
            step_index=2,
            input_data={},
            attempt=FIRST_NODE_ATTEMPT,
            resume_checkpoint_id=None,
        )
        losing_token = TokenInfo(
            row_id="row-1",
            token_id="tok-lost",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-adr030-test", member_key="path_b"),),
        )
        from tests.unit.engine.test_processor import _persist_token_for_scheduler

        _persist_token_for_scheduler(factory, losing_token, ingest_sequence=0)
        member_token = bootstrap._require_member_token()
        item = factory.scheduler.enqueue_ready_claimed(
            member_token=member_token,
            token_id="tok-lost",
            row_id="row-1",
            node_id="coalesce::merge",
            step_index=2,
            ingest_sequence=0,
            row_payload_json=factory.scheduler.serialize_row_payload(losing_token.row_data),
            lease_owner=member_token.worker_id,
            lease_seconds=60,
        )
        from elspeth.core.landscape.scheduler_repository import GroupLossSpec

        factory.scheduler.mark_failed(
            work_item_id=item.work_item_id,
            expected_lease_owner=member_token.worker_id,
            member_token=member_token,
            group_losses=(
                GroupLossSpec(
                    closer_name="merge",
                    group_id="fg-adr030-test",
                    member_key="path_b",
                    token_id="tok-lost",
                    reason="quarantined:boom",
                ),
            ),
        )

        takeover_coalesce = Mock(spec=CoalesceExecutor)
        self._forked_processor(
            factory,
            takeover_coalesce,
            barrier_restore=BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-takeover",
                barrier_scalars=None,
                batch_id_remap={},
            ),
        )
        # restore_from_journal received the ledger-seeded scalars for the
        # still-pending key: the loss did NOT die with the dead leader.
        restore_call = takeover_coalesce.restore_from_journal.call_args
        assert restore_call is not None
        # Keyed on GroupLossSpec.group_id directly (WS4 Task 9, C-2) — no
        # more row_id translation for this merge.
        seeded = restore_call.kwargs["scalars"]
        assert ("merge", "fg-adr030-test") in seeded
        assert dict(seeded[("merge", "fg-adr030-test")].lost_branches) == {"path_b": "quarantined:boom"}
        assert [i.token_id for i in restore_call.kwargs["items"]] == ["tok-held"]


class TestEofGating:
    """§H 480 / §D steps 2-3 — journal quiescence gates the final flush."""

    def test_eof_flush_refused_while_journal_has_in_flight_work(self) -> None:
        _db, factory = _make_factory()
        transform = _passthrough_flush_transform()
        processor = _agg_processor(factory, trigger={"count": 50}, transform=transform)
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )

        # A slow worker's in-flight row: deposited READY, never claimed.
        slow_token = make_token_info(row_id="row-slow", token_id="tok-slow", data={"value": 9})
        from tests.unit.engine.test_processor import _persist_token_for_scheduler

        _persist_token_for_scheduler(factory, slow_token, ingest_sequence=3)
        factory.scheduler.enqueue_ready(
            member_token=processor._require_member_token(),
            token_id="tok-slow",
            row_id="row-slow",
            node_id=str(AGG_NODE),
            step_index=1,
            ingest_sequence=3,
            row_payload_json=factory.scheduler.serialize_row_payload(slow_token.row_data),
        )

        config = MagicMock(spec=PipelineConfig)
        config.aggregation_settings = {str(AGG_NODE): MagicMock(spec=AggregationSettings)}
        with pytest.raises(OrchestrationInvariantError, match="End-of-input barrier flush refused"):
            run_end_of_input_barrier_flush(
                config=config,
                processor=processor,
                ctx=ctx,
                counters=ExecutionCounters(),
                pending_tokens={},
                coalesce_executor=None,
                coalesce_node_map={},
                check_coordination_latch=None,
            )

    def test_in_flight_row_joins_the_single_final_batch(self) -> None:
        """§D step 3: once the journal quiesces, EOF flushes exactly ONE batch
        containing every member — the slow row is not split into its own batch."""
        _db, factory = _make_factory()
        transform = _passthrough_flush_transform()
        processor = _agg_processor(factory, trigger={"count": 50}, transform=transform)
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )

        for index in range(2):
            results = processor.process_row(
                row_index=index,
                source_row=_make_source_row({"value": index}),
                transforms=[transform],
                ctx=ctx,
                source_row_index=index,
                ingest_sequence=index,
            )
            assert [(r.outcome, r.path) for r in results] == [(None, TerminalPath.BUFFERED)]

        # Journal quiesced; both arrivals adopted into ONE in-progress batch.
        assert processor.count_unquiesced_scheduler_work() == 0
        assert processor.get_aggregation_buffer_count(AGG_NODE) == 2

        flush_results, child_items = processor.handle_timeout_flush(
            node_id=AGG_NODE,
            transform=transform,
            ctx=ctx,
            trigger_type=TriggerType.END_OF_SOURCE,
        )
        assert child_items == []
        assert len(flush_results) == 2
        assert all(r.scheduler_pending_sink for r in flush_results)

        batches = factory.execution.get_batches(processor.run_id)
        completed = [batch for batch in batches if batch.status.value == "completed"]
        assert len(completed) == 1, "the in-flight arrivals join a SINGLE final batch"
        member_ids = {m.token_id for m in factory.execution.get_batch_members(completed[0].batch_id)}
        assert len(member_ids) == 2
        assert processor.has_blocked_barrier_work() is False


class TestIntakeFiredCountFlush:
    """§E.2 owned change — the count trigger fires from the intake step."""

    def test_count_flush_fires_in_the_triggering_arrivals_drain(self) -> None:
        _db, factory = _make_factory()
        transform = _passthrough_flush_transform()
        processor = _agg_processor(factory, trigger={"count": 2}, transform=transform)
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )

        first = processor.process_row(
            row_index=0,
            source_row=_make_source_row({"value": 1}),
            transforms=[transform],
            ctx=ctx,
            source_row_index=0,
            ingest_sequence=0,
        )
        assert [(r.outcome, r.path) for r in first] == [(None, TerminalPath.BUFFERED)]

        second = processor.process_row(
            row_index=1,
            source_row=_make_source_row({"value": 2}),
            transforms=[transform],
            ctx=ctx,
            source_row_index=1,
            ingest_sequence=1,
        )
        # The triggering arrival surfaces as BUFFERED; the flush fires from
        # the NEXT drain iteration's intake — still within the same
        # process_row call (one extra BLOCKED→consumed transition, §E.2).
        outcomes = [(r.outcome, r.path) for r in second]
        assert outcomes[0] == (None, TerminalPath.BUFFERED)
        sink_bound = [r for r in second if r.path is TerminalPath.DEFAULT_FLOW]
        assert len(sink_bound) == 2, "terminal passthrough flush emits both members"
        assert all(r.scheduler_pending_sink for r in sink_bound)

        # Every member — the trigger arrival included — was a consumed BLOCKED
        # row; nothing rode a claim.
        with _db.connection() as conn:
            statuses = (
                conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.barrier_key == str(AGG_NODE)))
                .scalars()
                .all()
            )
        # Passthrough terminal flush hands both members BLOCKED -> PENDING_SINK
        # in the ONE atomic completion; post-sink terminalization runs later.
        assert sorted(statuses) == [TokenWorkStatus.PENDING_SINK.value, TokenWorkStatus.PENDING_SINK.value]
