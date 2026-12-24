# tests/integration/pipeline/test_barrier_intake_dispositions.py
"""ADR-030 slice 3 — intake dispositions over REAL executors (§E.3a / §E.5).

The unit twin (tests/unit/engine/test_adr030_slice3_intake.py) pins the
processor wiring against a mocked CoalesceExecutor; this file drives the
SAME dispositions through the PRODUCTION CoalesceExecutor over real
repositories, so the completed-keys machinery, the merge/fail policies and
the audit writes are all real:

* §E.3a late-branch release — a branch arriving after its group completed is
  adopted, rejected by the executor's completed-keys check, and
  journal-released with ``late_arrival`` context in the SAME drain iteration;
  the §D quiescence predicate is then satisfied (run can finalize COMPLETED,
  no stranded BLOCKED row). Both frames: the completing leader's own intake
  AND a takeover leader inheriting the unreleased late row (§E.4).
* §E.5 branch-loss replay — a follower-recorded durable loss
  (``adopted_epoch IS NULL``) is adopted journal-first and replayed through
  ``notify_branch_lost`` in ONE intake pass: a must-fail (require_all) group
  FAILS within that iteration (not at a timeout), and a best-effort merge
  fires carrying ``branches_lost`` audit content equal to the table row.
* §E.5 takeover survival — a loss recorded by a dead leader is re-derived
  from the ledger at restore (checkpoint scalar ABSENT — proving the table,
  not the D3 scalar, is the truth), and the group reaches the same terminal
  disposition as the no-crash run.

Implementation note (recon-spec deviation, pinned deliberately): the §E.3a
release happens AFTER the fenced adoption CAS — design §E.3a's rule fires
"when intake adoption hits a completed key", so the released row carries a
stamped ``barrier_adopted_epoch``, not NULL. The durable trace reads:
adopted by epoch E, then released as late.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select, update

from elspeth.contracts import TokenInfo
from elspeth.contracts.enums import FrameKind, GroupSettlementReason, TerminalOutcome, TerminalPath
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.scheduler import GroupLossSpec, SchedulerEventType, TokenWorkStatus
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.types import BranchName, CoalesceName, NodeID
from elspeth.core.config import CoalesceSettings
from elspeth.core.dag.group_bindings import GroupBindingRegistry
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.database import begin_write
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler_repository import record_group_loss
from elspeth.core.landscape.schema import (
    group_losses_table,
    node_states_table,
    run_coordination_table,
    scheduler_events_table,
    token_outcomes_table,
    token_work_items_table,
)
from elspeth.engine.clock import MockClock
from elspeth.engine.coalesce_executor import CoalesceExecutor
from elspeth.engine.orchestrator.leader_drain import run_end_of_input_barrier_flush
from elspeth.engine.orchestrator.outcomes import accumulate_row_outcomes
from elspeth.engine.orchestrator.types import ExecutionCounters, PipelineConfig
from elspeth.engine.processor import BarrierJournalRestoreContext, _LiveBarrierHold
from elspeth.engine.spans import SpanFactory
from elspeth.engine.tokens import TokenManager
from elspeth.testing import make_row
from tests.fixtures.factories import make_context
from tests.fixtures.group_bindings import registered_coalesce_binding
from tests.fixtures.group_lineage import ensure_fork_group_record
from tests.integration.pipeline.test_coalesce_sweep_escalation_durability import _mint_group_member_token
from tests.unit.engine.test_processor import (
    _make_factory,
    _make_processor,
    _persist_blocked_scheduler_work,
    _persist_token_for_scheduler,
)

_T0 = 1_750_000_000.0
RUN_ID = "test-run"
USURPER = "worker-usurper"
COALESCE_NODE = NodeID("coalesce::merge")
MERGE = CoalesceName("merge")


def _usurp_seat(db: LandscapeDB, worker_id: str = USURPER) -> None:
    """Expire the incumbent, then mint the takeover through the real authority API."""
    with begin_write(db.engine) as conn:
        expired = read_landscape_transaction_time(conn) - timedelta(seconds=1)
        conn.execute(
            update(run_coordination_table)
            .where(run_coordination_table.c.run_id == RUN_ID)
            .values(
                leader_heartbeat_expires_at=expired,
            )
        )
    RunCoordinationRepository(db.engine).acquire_run_leadership(
        run_id=RUN_ID, worker_id=worker_id, window_seconds=300, entry_point="resume"
    )


def _real_coalesce_executor(factory: Any, clock: MockClock, *, policy: str, branches: tuple[str, ...] = ("a", "b")) -> CoalesceExecutor:
    token_manager = TokenManager(factory.data_flow, step_resolver=lambda node_id: 2)
    executor = CoalesceExecutor(
        execution=factory.execution,
        span_factory=SpanFactory(),
        token_manager=token_manager,
        run_id=RUN_ID,
        step_resolver=lambda node_id: 2,
        clock=clock,
        data_flow=factory.data_flow,
        barrier_restore_reads=factory.barrier_restore,
    )
    executor.register_coalesce(
        CoalesceSettings(
            name="merge",
            branches=list(branches),
            policy=policy,
            merge="union",
            on_success="out",
            # best_effort validation requires a timeout; it is deliberately
            # enormous — these tests prove dispositions fire WITHOUT it.
            timeout_seconds=3600.0 if policy == "best_effort" else None,
        ),
        COALESCE_NODE,
        output_schema=SchemaContract(mode="OBSERVED", fields=(), locked=False),
    )
    return executor


def _coalesce_processor(
    factory: Any,
    executor: CoalesceExecutor,
    clock: MockClock,
    *,
    barrier_restore: Any = None,
    stamp_blocked_rows_adopted: bool = True,
) -> Any:
    bindings = GroupBindingRegistry(bindings=(registered_coalesce_binding(executor, MERGE, fork_gate="branch_fork"),))
    return _make_processor(
        factory,
        coalesce_executor=executor,
        coalesce_node_ids={MERGE: COALESCE_NODE},
        group_bindings=bindings,
        branch_to_coalesce=bindings.branch_to_coalesce(),
        node_step_map={COALESCE_NODE: 2},
        coalesce_on_success_map={MERGE: "out"},
        sink_names=frozenset({"out"}),
        clock=clock,
        barrier_restore=barrier_restore,
        stamp_blocked_rows_adopted=stamp_blocked_rows_adopted,
    )


def _branch_token(branch: str, *, token_id: str | None = None, row_id: str = "row-1", fork_group_id: str = "fg-row-1") -> TokenInfo:
    """Fabricate a fork-branch token carrying a REAL FORK lineage frame.

    ``fork_group_id`` defaults to a fixed value so sibling branches minted by
    separate ``_branch_token`` calls within one test share the same fork
    group — exactly what coalesce_tokens' strict pop (rulings 24/28) expects
    of true siblings.
    """
    return TokenInfo(
        row_id=row_id,
        token_id=token_id or f"tok-branch-{branch}",
        row_data=make_row({f"field_{branch}": 1}),
        lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id=fork_group_id, member_key=branch),),
    )


def _seed_intake_fork_group(factory: RecorderFactory, member: TokenInfo, *, member_count: int = 2) -> None:
    """Persist one opener shared by the crafted arrivals and losses."""
    frame = member.lineage_path[-1]
    opener = replace(member, token_id=f"opener-{frame.group_id}", lineage_path=member.lineage_path[:-1])
    _persist_token_for_scheduler(factory, opener)
    ensure_fork_group_record(factory, run_id=RUN_ID, group_id=frame.group_id, opener_token_id=opener.token_id, member_count=member_count)


def _arrive_via_intake(factory: Any, processor: Any, token: TokenInfo, *, ingest_sequence: int = 0) -> list[Any]:
    """One branch arrival on the live path: BLOCKED deposit + stash + intake."""
    ctx = make_context(
        landscape=factory.plugin_audit_writer(),
        coordination_token=processor._require_coordination_token(),
        member_token=processor._require_member_token(),
    )
    _persist_blocked_scheduler_work(
        factory,
        processor,
        token,
        node_id=COALESCE_NODE,
        barrier_key="merge",
        adopted=False,
        ingest_sequence=ingest_sequence,
        coalesce_name="merge",
    )
    # META-38: the crafted FORK frame's group gets the group_records row a real
    # fork mints (the merge reads the written release fact for it).
    frame = token.lineage_path[-1]
    binding = processor._group_bindings.binding_for(frame)
    assert binding is not None and binding.closer_name == MERGE
    _seed_intake_fork_group(factory, token, member_count=len(binding.member_roster))
    processor._live_barrier_holds[token.token_id] = _LiveBarrierHold(
        token=token, barrier_key="merge", arrived_monotonic=processor._clock.monotonic()
    )
    return processor.run_barrier_intake(ctx)


def _work_item_row(db: LandscapeDB, token_id: str) -> dict[str, Any]:
    with db.connection() as conn:
        row = conn.execute(select(token_work_items_table).where(token_work_items_table.c.token_id == token_id)).mappings().one()
    return dict(row)


def _release_events(db: LandscapeDB, token_id: str) -> list[dict[str, Any]]:
    with db.connection() as conn:
        return [
            dict(row)
            for row in conn.execute(
                select(scheduler_events_table)
                .where(scheduler_events_table.c.token_id == token_id)
                .where(scheduler_events_table.c.event_type == SchedulerEventType.MARK_BLOCKED_BARRIER_TERMINAL.value)
            ).mappings()
        ]


def _record_foreign_loss(db: LandscapeDB, clock: MockClock, factory: Any, *, branch: str, token_id: str, reason: str) -> None:
    """A follower-recorded durable loss (production verb, ``adopted_epoch IS NULL``).

    Covers the all-members-lost shape (spec §6.2): the lost member's token
    is minted durably (a fork child always is) even though it never arrived
    at the closer — ``group_losses.token_id`` carries an FK to ``tokens``,
    so the loss row needs a real token to reference.
    """
    token = _branch_token(branch, token_id=token_id)
    _persist_token_for_scheduler(factory, token)
    _seed_intake_fork_group(factory, token)
    with begin_write(db.engine) as conn:
        assert record_group_loss(
            conn,
            run_id=RUN_ID,
            spec=GroupLossSpec(
                closer_name="merge",
                group_id="fg-row-1",
                member_key=branch,
                token_id=token_id,
                reason=reason,
            ),
            recorded_by="worker-follower",
            now=clock.now_utc(),
        )


def _loss_rows(db: LandscapeDB) -> list[dict[str, Any]]:
    with db.connection() as conn:
        return [dict(row) for row in conn.execute(select(group_losses_table)).mappings()]


def _assert_quiescent_and_finalize_ready(processor: Any) -> None:
    """The §D predicate: no BLOCKED holds, zero READY/LEASED journal work —
    a run in this state finalizes COMPLETED once PENDING_SINK rows deliver."""
    assert processor.has_blocked_barrier_work() is False
    assert processor.count_unquiesced_scheduler_work() == 0


@pytest.mark.timeout(120)
class TestLateBranchRelease:
    """§E.3a: the late branch is adopted, rejected and journal-released."""

    def test_late_branch_released_in_same_iteration_run_finalize_ready(self) -> None:
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor = _real_coalesce_executor(factory, clock, policy="first")
        processor = _coalesce_processor(factory, executor, clock)

        # Group (merge, row-1) completes with branch b outstanding.
        results = _arrive_via_intake(factory, processor, _branch_token("a"))
        assert len(results) == 1
        merged_token_id = str(results[0].token.token_id)
        assert results[0].scheduler_pending_sink is True
        merged_row = _work_item_row(db, merged_token_id)
        assert merged_row["status"] == TokenWorkStatus.PENDING_SINK.value
        assert merged_row["pending_sink_name"] == "out"
        assert _work_item_row(db, "tok-branch-a")["status"] == TokenWorkStatus.TERMINAL.value

        # Branch b arrives AFTER completion (the slow-claim-past-merge shape).
        clock.advance(2.0)
        late_results = _arrive_via_intake(factory, processor, _branch_token("b"), ingest_sequence=1)

        # (1)/(2) NOT adopted into a batch/group — released to TERMINAL with
        # late_arrival context in the SAME drain iteration.
        assert [(r.outcome, r.path) for r in late_results] == [(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]
        late_row = _work_item_row(db, "tok-branch-b")
        assert late_row["status"] == TokenWorkStatus.TERMINAL.value
        events = _release_events(db, "tok-branch-b")
        assert len(events) == 1
        context = json.loads(str(events[0]["context_json"]))
        assert context["late_arrival"] is True
        assert context["reason"] == "late_arrival_after_merge"
        assert context["released_by"] == processor._scheduler_lease_owner
        assert context["scope_row_id"] == "row-1"

        # (3) — implemented §E.3a shape (supersedes the recon-spec NULL
        # expectation): adoption PRECEDES the completed-key discovery, so the
        # released row carries the adopting leader's epoch.
        assert late_row["barrier_adopted_epoch"] == 1

        # The executor recorded the late arrival's FAILURE outcome durably.
        with db.connection() as conn:
            outcome_row = (
                conn.execute(
                    select(token_outcomes_table)
                    .where(token_outcomes_table.c.token_id == "tok-branch-b")
                    .where(token_outcomes_table.c.completed == 1)
                )
                .mappings()
                .one()
            )
        assert outcome_row["outcome"] == "failure"

        # (4) Run finalize-ready: no stranded BLOCKED row, journal quiesced.
        _assert_quiescent_and_finalize_ready(processor)

    def test_late_arrival_after_successful_merge_keeps_late_arrival_reason(self) -> None:
        """Group closed by MERGE: the late sibling's reason is the enum's
        LATE_ARRIVAL_AFTER_MERGE member (ADR-042 D1), on the wire byte-for-byte."""
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor = _real_coalesce_executor(factory, clock, policy="first")
        processor = _coalesce_processor(factory, executor, clock)

        # policy=first: branch a's arrival completes the group by MERGE.
        results = _arrive_via_intake(factory, processor, _branch_token("a"))
        assert len(results) == 1
        assert results[0].scheduler_pending_sink is True  # merged, not failed

        clock.advance(2.0)
        _arrive_via_intake(factory, processor, _branch_token("b"), ingest_sequence=1)
        events = _release_events(db, "tok-branch-b")
        assert len(events) == 1
        context = json.loads(str(events[0]["context_json"]))
        assert context["late_arrival"] is True
        assert context["reason"] == GroupSettlementReason.LATE_ARRIVAL_AFTER_MERGE.value == "late_arrival_after_merge"

    def test_survivor_arriving_after_group_failure_gets_scope_group_failed(self) -> None:
        """Group closed by FAILURE: a member arriving after it must carry
        scope_group_failed — NEVER late_arrival_after_merge (spec §2, ADR-042).

        The discriminator is the in-memory closure flavor here (the same
        executor that failed the group sees the straggler); the restore /
        cache-miss twins below prove the DURABLE discriminator agrees."""
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor = _real_coalesce_executor(factory, clock, policy="require_all")
        processor = _coalesce_processor(factory, executor, clock)

        # Branch b is durably lost; branch a's arrival completes the group as
        # FAILURE (the must-fail-within-replay-iteration shape).
        _record_foreign_loss(db, clock, factory, branch="b", token_id="tok-branch-b", reason="quarantined")
        failed_results = _arrive_via_intake(factory, processor, _branch_token("a"))
        assert [(r.outcome, r.path) for r in failed_results] == [(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]

        # The lost member's token is re-presented late (lease-expiry
        # redelivery) against the FAILED-completed key. (Its token row already
        # exists for the loss row's FK; the fixture's token persist is
        # idempotent, so only the journal deposit is new.)
        clock.advance(2.0)
        late_token = _branch_token("b")
        late_results = _arrive_via_intake(factory, processor, late_token, ingest_sequence=1)
        assert [(r.outcome, r.path) for r in late_results] == [(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]
        events = _release_events(db, "tok-branch-b")
        assert len(events) == 1
        context = json.loads(str(events[0]["context_json"]))
        assert context["late_arrival"] is True
        assert context["reason"] == GroupSettlementReason.SCOPE_GROUP_FAILED.value == "scope_group_failed"

    def test_takeover_leader_discriminates_failed_group_straggler_durably(self) -> None:
        """A FRESH executor (no in-memory flavor) meets a straggler of a group
        the dead leader FAILED closed: the released-status Landscape lookup —
        not the plain-completion one — must yield scope_group_failed. This is
        the seam a restore-seeded or FIFO-evicted key reaches in production."""
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor_a = _real_coalesce_executor(factory, clock, policy="require_all")
        processor_a = _coalesce_processor(factory, executor_a, clock)
        _record_foreign_loss(db, clock, factory, branch="b", token_id="tok-branch-b", reason="quarantined")
        failed_results = _arrive_via_intake(factory, processor_a, _branch_token("a"))
        assert [(r.outcome, r.path) for r in failed_results] == [(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]

        # Leader B knows nothing in memory; the key is discovered from the
        # Landscape on the straggler's arrival (cache-miss path).
        _usurp_seat(db)
        executor_b = _real_coalesce_executor(factory, clock, policy="require_all")
        processor_b = _coalesce_processor(factory, executor_b, clock)
        assert executor_b._completed_keys == {}
        clock.advance(2.0)
        late_results = _arrive_via_intake(factory, processor_b, _branch_token("b"), ingest_sequence=1)
        assert [(r.outcome, r.path) for r in late_results] == [(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]
        events = _release_events(db, "tok-branch-b")
        assert len(events) == 1
        context = json.loads(str(events[0]["context_json"]))
        assert context["reason"] == GroupSettlementReason.SCOPE_GROUP_FAILED.value
        # The flavor is now cached as FAILED (False), not merely "completed".
        assert executor_b._completed_keys[("merge", "fg-row-1")] is False

    def test_takeover_leader_discriminates_merged_group_straggler_durably(self) -> None:
        """The merged twin of the test above: a fresh executor's cache-miss
        lookup yields late_arrival_after_merge for a RELEASED group."""
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor_a = _real_coalesce_executor(factory, clock, policy="first")
        processor_a = _coalesce_processor(factory, executor_a, clock)
        results = _arrive_via_intake(factory, processor_a, _branch_token("a"))
        assert results[0].scheduler_pending_sink is True

        _usurp_seat(db)
        executor_b = _real_coalesce_executor(factory, clock, policy="first")
        processor_b = _coalesce_processor(factory, executor_b, clock)
        clock.advance(2.0)
        _arrive_via_intake(factory, processor_b, _branch_token("b"), ingest_sequence=1)
        events = _release_events(db, "tok-branch-b")
        assert len(events) == 1
        context = json.loads(str(events[0]["context_json"]))
        assert context["reason"] == GroupSettlementReason.LATE_ARRIVAL_AFTER_MERGE.value
        assert executor_b._completed_keys[("merge", "fg-row-1")] is True

    def test_fresh_leader_releases_follower_blocked_late_branch(self) -> None:
        """A normal-run leader adopts a follower-blocked row from the journal."""
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor = _real_coalesce_executor(factory, clock, policy="first")
        processor = _coalesce_processor(factory, executor, clock)

        results = _arrive_via_intake(factory, processor, _branch_token("a"))
        assert len(results) == 1 and results[0].scheduler_pending_sink is True

        # Branch b is deposited by another live worker. The leader has no
        # process-local _live_barrier_holds entry and is not a resume leader.
        clock.advance(2.0)
        _persist_blocked_scheduler_work(
            factory,
            processor,
            _branch_token("b"),
            node_id=COALESCE_NODE,
            barrier_key="merge",
            adopted=False,
            ingest_sequence=1,
            coalesce_name="merge",
        )

        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )
        late_results = processor.run_barrier_intake(ctx)

        assert [(r.outcome, r.path) for r in late_results] == [(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]
        late_row = _work_item_row(db, "tok-branch-b")
        assert late_row["status"] == TokenWorkStatus.TERMINAL.value
        assert late_row["barrier_adopted_epoch"] == 1
        events = _release_events(db, "tok-branch-b")
        assert len(events) == 1
        context = json.loads(str(events[0]["context_json"]))
        assert context["late_arrival"] is True
        assert context["scope_row_id"] == "row-1"
        _assert_quiescent_and_finalize_ready(processor)

    def test_takeover_leader_releases_inherited_late_branch(self) -> None:
        """§E.4 inherited disposition: the group completed under leader A; b's
        BLOCKED row arrived but A died before releasing it. Leader B's intake
        (journal rehydration under resume provenance + landscape-reconstructed
        completed keys) performs the SAME release."""
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor_a = _real_coalesce_executor(factory, clock, policy="first")
        processor_a = _coalesce_processor(factory, executor_a, clock)

        results = _arrive_via_intake(factory, processor_a, _branch_token("a"))
        assert len(results) == 1 and results[0].scheduler_pending_sink is True

        # b's BLOCKED row lands; A dies before its intake runs (no release,
        # the live stash dies with the process).
        clock.advance(2.0)
        _persist_blocked_scheduler_work(
            factory,
            processor_a,
            _branch_token("b"),
            node_id=COALESCE_NODE,
            barrier_key="merge",
            adopted=False,
            ingest_sequence=1,
            coalesce_name="merge",
        )

        _usurp_seat(db)
        executor_b = _real_coalesce_executor(factory, clock, policy="first")
        processor_b = _coalesce_processor(
            factory,
            executor_b,
            clock,
            barrier_restore=BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-takeover",
                barrier_scalars=None,
                batch_id_remap={},
            ),
            # b's row is the dead leader's UNADOPTED deposit — it must stay
            # intake-pending through the restore (the journal-first intake,
            # not the restore, dispositions it).
            stamp_blocked_rows_adopted=False,
        )
        # Restore left the intake-pending row for the journal-first intake
        # and reconstructed the completed key from the Landscape.
        assert processor_b.has_blocked_barrier_work() is True
        assert ("merge", "fg-row-1") in executor_b._completed_keys

        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor_b._require_coordination_token(),
            member_token=processor_b._require_member_token(),
        )
        late_results = processor_b.run_barrier_intake(ctx)

        assert [(r.outcome, r.path) for r in late_results] == [(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]
        late_row = _work_item_row(db, "tok-branch-b")
        assert late_row["status"] == TokenWorkStatus.TERMINAL.value
        assert late_row["barrier_adopted_epoch"] == 2, "adopted by the takeover leader's epoch, then released"
        events = _release_events(db, "tok-branch-b")
        assert len(events) == 1
        context = json.loads(str(events[0]["context_json"]))
        assert context["late_arrival"] is True
        assert context["scope_row_id"] == "row-1"
        _assert_quiescent_and_finalize_ready(processor_b)

    def test_restore_releases_adopted_holdless_late_row_against_completed_key(self) -> None:
        """§E.3a + §E.4 crash-window: adopted CAS committed, late release did NOT run.

        This is the crash window between _intake_adopt_coalesce_row step (1) and
        step (3): adopt_blocked_barrier_item committed (barrier_adopted_epoch stamped),
        CoalesceExecutor.accept() identified the late arrival and wrote the FAILED
        node_state + FAILURE outcome (step 2 completed), but mark_blocked_barrier_terminal
        (step 3) never ran because the leader died.

        On takeover, leader B's restore reconcile (§E.3a at restore) must detect the
        adopted BLOCKED row whose key is Landscape-completed and journal-release it,
        so the §D quiescence predicate is satisfied and the run can finalize.
        """
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor_a = _real_coalesce_executor(factory, clock, policy="first")
        processor_a = _coalesce_processor(factory, executor_a, clock)

        # Group (merge, row-1) completes with branch a.
        results = _arrive_via_intake(factory, processor_a, _branch_token("a"))
        assert len(results) == 1 and results[0].scheduler_pending_sink is True

        # b's BLOCKED row arrives and is ADOPTED (adoption CAS committed),
        # but leader A crashes before mark_blocked_barrier_terminal runs.
        # Simulate this by persisting b's row with adopted=True (post-adoption image),
        # but skipping the late-release step.
        clock.advance(2.0)
        _persist_blocked_scheduler_work(
            factory,
            processor_a,
            _branch_token("b"),
            node_id=COALESCE_NODE,
            barrier_key="merge",
            adopted=True,  # CAS committed — barrier_adopted_epoch stamped
            ingest_sequence=1,
            coalesce_name="merge",
        )
        # Confirm b's row is BLOCKED (not yet released).
        b_row_before = _work_item_row(db, "tok-branch-b")
        assert b_row_before["status"] == TokenWorkStatus.BLOCKED.value
        assert b_row_before["barrier_adopted_epoch"] == 1

        # Takeover: leader B restores. The §E.3a restore reconcile must
        # detect the adopted row against the completed key and release it.
        _usurp_seat(db)
        executor_b = _real_coalesce_executor(factory, clock, policy="first")
        # stamp_blocked_rows_adopted=False because b's row is ALREADY adopted;
        # the helper must NOT re-stamp (would increment epoch, confusing the check).
        processor_b = _coalesce_processor(
            factory,
            executor_b,
            clock,
            barrier_restore=BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-takeover",
                barrier_scalars=None,
                batch_id_remap={},
            ),
            stamp_blocked_rows_adopted=False,
        )

        # The restore reconcile ran and released the adopted late row.
        # The §D predicate is satisfied immediately — no intake pass needed.
        b_row_after = _work_item_row(db, "tok-branch-b")
        assert b_row_after["status"] == TokenWorkStatus.TERMINAL.value, (
            "restore §E.3a reconcile must terminal-release adopted-holdless late row"
        )
        events = _release_events(db, "tok-branch-b")
        assert len(events) == 1
        context = json.loads(str(events[0]["context_json"]))
        assert context["late_arrival"] is True
        assert context["restore_reconcile"] is True
        assert context["scope_row_id"] == "row-1"
        # ADR-042: the key RELEASED (merge), so the reconcile reason is merge.
        assert context["reason"] == GroupSettlementReason.LATE_ARRIVAL_AFTER_MERGE.value

        _assert_quiescent_and_finalize_ready(processor_b)

    def test_restore_reconcile_of_failed_group_straggler_says_scope_group_failed(self) -> None:
        """The FAILED twin of the restore reconcile above (ADR-042 / spec §2):
        the key is Landscape-COMPLETED but never RELEASED (require_all group
        failed closed on a durable loss), so the adopted-holdless straggler
        is journal-released with ``scope_group_failed`` — the restore path's
        released-set discrimination, not the executor's in-memory flavor."""
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor_a = _real_coalesce_executor(factory, clock, policy="require_all")
        processor_a = _coalesce_processor(factory, executor_a, clock)

        # b lost durably; a's arrival FAILS the group (completed, not released).
        _record_foreign_loss(db, clock, factory, branch="b", token_id="tok-branch-b", reason="quarantined")
        failed_results = _arrive_via_intake(factory, processor_a, _branch_token("a"))
        assert [(r.outcome, r.path) for r in failed_results] == [(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]

        # b re-presented and ADOPTED under leader A, which dies before the
        # late release runs (the §E.3a crash window).
        clock.advance(2.0)
        _persist_blocked_scheduler_work(
            factory,
            processor_a,
            _branch_token("b"),
            node_id=COALESCE_NODE,
            barrier_key="merge",
            adopted=True,
            ingest_sequence=1,
            coalesce_name="merge",
        )
        assert _work_item_row(db, "tok-branch-b")["status"] == TokenWorkStatus.BLOCKED.value

        _usurp_seat(db)
        executor_b = _real_coalesce_executor(factory, clock, policy="require_all")
        processor_b = _coalesce_processor(
            factory,
            executor_b,
            clock,
            barrier_restore=BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-takeover",
                barrier_scalars=None,
                batch_id_remap={},
            ),
            stamp_blocked_rows_adopted=False,
        )

        assert _work_item_row(db, "tok-branch-b")["status"] == TokenWorkStatus.TERMINAL.value
        events = _release_events(db, "tok-branch-b")
        assert len(events) == 1
        context = json.loads(str(events[0]["context_json"]))
        assert context["late_arrival"] is True
        assert context["restore_reconcile"] is True
        assert context["reason"] == GroupSettlementReason.SCOPE_GROUP_FAILED.value
        _assert_quiescent_and_finalize_ready(processor_b)

    def test_restore_recovers_adopted_holdless_row_against_incomplete_key(self) -> None:
        """§E.3 crash-window: adopted CAS committed, accept() never ran, key NOT completed.

        The crash sequence: adopt_blocked_barrier_item committed (barrier_adopted_epoch
        stamped), then the leader died before CoalesceExecutor.accept() wrote the PENDING
        hold node_state.  Key is still pending (no merge happened yet).

        On takeover, leader B's restore reconcile resets barrier_adopted_epoch to NULL so
        the row becomes intake-pending again.  The first journal-first intake adopts it
        afresh and runs the full accept + trigger path, which may fire a merge — correctly
        producing RowResults that the intake caller commits to the journal.

        The processor MUST be created successfully.  After one intake pass, the merge fires
        (both branches now present for require_all) and quiescence is achieved.
        """
        clock = MockClock(start=_T0)
        db, factory = _make_factory()

        executor_a = _real_coalesce_executor(factory, clock, policy="require_all")
        processor_a = _coalesce_processor(factory, executor_a, clock)

        # Branch a: full live arrival (adopt + accept → held).
        held_results = _arrive_via_intake(factory, processor_a, _branch_token("a"))
        assert held_results == []  # held, not completed

        # Branch b: ADOPTED (CAS stamped) but accept() never ran.
        # Simulate: deposit the BLOCKED row and stamp epoch — no executor.accept call.
        _persist_blocked_scheduler_work(
            factory,
            processor_a,
            _branch_token("b"),
            node_id=COALESCE_NODE,
            barrier_key="merge",
            adopted=True,  # adoption CAS committed
            ingest_sequence=1,
            coalesce_name="merge",
        )
        b_row_before = _work_item_row(db, "tok-branch-b")
        assert b_row_before["status"] == TokenWorkStatus.BLOCKED.value
        assert b_row_before["barrier_adopted_epoch"] == 1

        # Takeover: leader B restores. The crash-window recovery resets b's epoch
        # to NULL (intake-pending) and restore_from_journal sees only branch a.
        _usurp_seat(db)
        executor_b = _real_coalesce_executor(factory, clock, policy="require_all")
        processor_b = _coalesce_processor(
            factory,
            executor_b,
            clock,
            barrier_restore=BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-takeover",
                barrier_scalars=None,
                batch_id_remap={},
            ),
            stamp_blocked_rows_adopted=False,  # b's row is already adopted; reset is done by restore reconcile
        )

        # After restore: branch a is in _pending; branch b's row is back to
        # intake-pending (barrier_adopted_epoch == NULL) after the reset.
        b_row_after_restore = _work_item_row(db, "tok-branch-b")
        assert b_row_after_restore["barrier_adopted_epoch"] is None, (
            "crash-window recovery must reset adopted epoch to NULL for intake re-processing"
        )
        key = ("merge", "fg-row-1")
        assert key in executor_b._pending, "branch a must be in _pending from normal restore"
        assert "a" in executor_b._pending[key].branches

        # has_blocked_barrier_work must be True: branch b's reset row is still BLOCKED.
        assert processor_b.has_blocked_barrier_work() is True

        # One intake pass: branch b is re-adopted and accepted → merge fires (require_all).
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor_b._require_coordination_token(),
            member_token=processor_b._require_member_token(),
        )
        merge_results = processor_b.run_barrier_intake(ctx)
        assert len(merge_results) == 1
        merged = merge_results[0]
        assert merged.outcome is TerminalOutcome.SUCCESS
        assert merged.scheduler_pending_sink is True

        _assert_quiescent_and_finalize_ready(processor_b)


@pytest.mark.timeout(120)
class TestBranchLossReplay:
    """§E.5: follower-recorded losses replay journal-first in ONE intake pass."""

    def test_must_fail_group_fails_within_the_replay_iteration(self) -> None:
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor = _real_coalesce_executor(factory, clock, policy="require_all")
        processor = _coalesce_processor(factory, executor, clock)

        # Branch a held (live arrival); branch b's loss recorded follower-style.
        held_results = _arrive_via_intake(factory, processor, _branch_token("a"))
        assert held_results == []
        _record_foreign_loss(db, clock, factory, branch="b", token_id="tok-branch-b", reason="quarantined:boom")

        # ONE leader intake pass: adopt-the-loss (journal-first) -> replay
        # through notify_branch_lost -> require_all fails the group NOW,
        # not at any timeout (none is configured — failure here proves it).
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )
        results = processor.run_barrier_intake(ctx)

        assert len(results) == 1
        assert (results[0].outcome, results[0].path) == (TerminalOutcome.FAILURE, TerminalPath.UNROUTED)
        assert results[0].token.token_id == "tok-branch-a"
        assert _work_item_row(db, "tok-branch-a")["status"] == TokenWorkStatus.TERMINAL.value

        # (iv) the replay cursor is stamped under the adopting epoch.
        (loss_row,) = _loss_rows(db)
        assert loss_row["adopted_epoch"] == 1
        assert loss_row["reason"] == "quarantined:boom"
        _assert_quiescent_and_finalize_ready(processor)

    def test_must_fail_replay_surfaces_every_held_sibling(self) -> None:
        """The replay arm with TWO held siblings: a and b arrive and are held,
        c's loss is recorded follower-style. The replayed require_all failure
        must surface one (FAILURE, UNROUTED) result per consumed sibling, with
        exactly one carrying the failed-group count — surfacing only the first
        leaves the live rows_failed below the audit derive (exit 4)."""
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor = _real_coalesce_executor(factory, clock, policy="require_all", branches=("a", "b", "c"))
        processor = _coalesce_processor(factory, executor, clock)

        assert _arrive_via_intake(factory, processor, _branch_token("a")) == []
        assert _arrive_via_intake(factory, processor, _branch_token("b"), ingest_sequence=1) == []
        _record_foreign_loss(db, clock, factory, branch="c", token_id="tok-branch-c", reason="quarantined:boom")

        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )
        results = processor.run_barrier_intake(ctx)

        assert sorted(result.token.token_id for result in results) == ["tok-branch-a", "tok-branch-b"]
        assert {(result.outcome, result.path) for result in results} == {(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)}
        assert [result.counts_failed_barrier for result in results].count(True) == 1
        for token_id in ("tok-branch-a", "tok-branch-b"):
            assert _work_item_row(db, token_id)["status"] == TokenWorkStatus.TERMINAL.value
        with db.connection() as conn:
            failed_outcomes = (
                conn.execute(
                    select(token_outcomes_table.c.token_id)
                    .where(token_outcomes_table.c.completed == 1)
                    .where(token_outcomes_table.c.outcome == "failure")
                )
                .scalars()
                .all()
            )
        assert sorted(failed_outcomes) == ["tok-branch-a", "tok-branch-b"]
        _assert_quiescent_and_finalize_ready(processor)

    def test_replayed_failure_commits_its_escalated_outer_loss_with_the_release(self) -> None:
        """The replay arm is an OUT-of-claim root: an escalation loss its
        settlement walk stages has no claim to ride, so the replay drains it
        and commits it in the SAME transaction as its own release
        (``losses_ride_claim=False``, Rulings 39/43). Nested shape: merge_inner
        (require_all over inner_a1/inner_a2) sits on merge_outer's outer_a
        branch; inner_a1 is held, inner_a2's loss is follower-recorded, and
        the leader's replay fails merge_inner, whose consumed token carries
        the OUTER frame, so the walk escalates a loss for outer_a. Riding a
        claim instead would leave that loss staged in the processor with no
        committing consumer — the orphan the drain's pass-entry assertion
        (Ruling 44) exists to catch."""
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor = CoalesceExecutor(
            execution=factory.execution,
            span_factory=SpanFactory(),
            token_manager=TokenManager(factory.data_flow, step_resolver=lambda node_id: 2),
            run_id=RUN_ID,
            step_resolver=lambda node_id: 2,
            clock=clock,
            data_flow=factory.data_flow,
            barrier_restore_reads=factory.barrier_restore,
        )
        inner_node, outer_node = NodeID("coalesce::merge_inner"), NodeID("coalesce::merge_outer")
        merge_inner, merge_outer = CoalesceName("merge_inner"), CoalesceName("merge_outer")
        for name, branches, node, on_success in (
            ("merge_inner", ["inner_a1", "inner_a2"], inner_node, "merge_outer"),
            ("merge_outer", ["outer_a", "outer_b"], outer_node, "out"),
        ):
            executor.register_coalesce(
                CoalesceSettings(name=name, branches=branches, policy="require_all", merge="union", on_success=on_success),
                node,
                output_schema=SchemaContract(mode="OBSERVED", fields=(), locked=False),
            )
        processor = _make_processor(
            factory,
            coalesce_executor=executor,
            coalesce_node_ids={merge_inner: inner_node, merge_outer: outer_node},
            branch_to_coalesce={
                BranchName("inner_a1"): merge_inner,
                BranchName("inner_a2"): merge_inner,
                BranchName("outer_a"): merge_outer,
                BranchName("outer_b"): merge_outer,
            },
            node_step_map={inner_node: 2, outer_node: 3},
            coalesce_on_success_map={merge_inner: "merge_outer", merge_outer: "out"},
            sink_names=frozenset({"out"}),
            clock=clock,
        )
        outer_frame = LineageFrame(kind=FrameKind.FORK, group_id="fg-outer-row1", member_key="outer_a")
        # The outer member tokens a real fork mints (the escalation's
        # resolve_group_member_token targets), then the held inner_a1 sibling.
        _mint_group_member_token(factory, row_id="row-1", token_id="tok-outer-a", group_id="fg-outer-row1", member_key="outer_a")
        _mint_group_member_token(factory, row_id="row-1", token_id="tok-outer-b", group_id="fg-outer-row1", member_key="outer_b")
        outer_opener = factory.data_flow.create_token("row-1", coordination_token=processor._require_coordination_token())
        ensure_fork_group_record(factory, run_id=RUN_ID, group_id=outer_frame.group_id, opener_token_id=outer_opener.token_id)
        # The inner fork was opened FROM the outer_a member (the escalation
        # cross-checks group_records.opener_token_id against it).
        ensure_fork_group_record(factory, run_id=RUN_ID, group_id="fg-inner-row1", opener_token_id="tok-outer-a")
        held = TokenInfo(
            row_id="row-1",
            token_id="tok-inner-a1",
            row_data=make_row({"field": 1}),
            lineage_path=(outer_frame, LineageFrame(kind=FrameKind.FORK, group_id="fg-inner-row1", member_key="inner_a1")),
        )
        _persist_blocked_scheduler_work(
            factory, processor, held, node_id=inner_node, barrier_key="merge_inner", coalesce_name="merge_inner"
        )
        assert executor.accept(held, "merge_inner", coordination_token=processor._require_coordination_token()).held is True

        lost = TokenInfo(
            row_id="row-1",
            token_id="tok-inner-a2",
            row_data=make_row({}),
            lineage_path=(outer_frame, LineageFrame(kind=FrameKind.FORK, group_id="fg-inner-row1", member_key="inner_a2")),
        )
        _persist_token_for_scheduler(factory, lost)
        with begin_write(db.engine) as conn:
            assert record_group_loss(
                conn,
                run_id=RUN_ID,
                spec=GroupLossSpec(
                    closer_name="merge_inner",
                    group_id="fg-inner-row1",
                    member_key="inner_a2",
                    token_id="tok-inner-a2",
                    reason="quarantined:boom",
                ),
                recorded_by="worker-follower",
                now=clock.now_utc(),
            )

        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )
        results = processor.run_barrier_intake(ctx)

        assert [(r.token.token_id, r.outcome, r.path) for r in results] == [
            ("tok-inner-a1", TerminalOutcome.FAILURE, TerminalPath.UNROUTED)
        ]
        assert _work_item_row(db, "tok-inner-a1")["status"] == TokenWorkStatus.TERMINAL.value
        losses = {(row["closer_name"], row["group_id"], row["member_key"]): row for row in _loss_rows(db)}
        assert set(losses) == {("merge_inner", "fg-inner-row1", "inner_a2"), ("merge_outer", "fg-outer-row1", "outer_a")}
        # The escalated loss names the LOST outer member's own token (Ruling 42)
        # and is committed, not merely staged.
        assert losses[("merge_outer", "fg-outer-row1", "outer_a")]["token_id"] == "tok-outer-a"
        assert processor._pending_group_losses == []

    def test_best_effort_merge_carries_branches_lost_from_the_table(self) -> None:
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        executor = _real_coalesce_executor(factory, clock, policy="best_effort")
        processor = _coalesce_processor(factory, executor, clock)

        held_results = _arrive_via_intake(factory, processor, _branch_token("a"))
        assert held_results == []
        _record_foreign_loss(db, clock, factory, branch="b", token_id="tok-branch-b", reason="quarantined:boom")

        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor._require_coordination_token(),
            member_token=processor._require_member_token(),
        )
        results = processor.run_barrier_intake(ctx)

        # The loss completes the best-effort group: merged child emitted as
        # PENDING_SINK in the same completion (terminal coalesce).
        assert len(results) == 1
        merged_result = results[0]
        assert merged_result.outcome is TerminalOutcome.SUCCESS
        assert merged_result.scheduler_pending_sink is True
        merged_row = _work_item_row(db, str(merged_result.token.token_id))
        assert merged_row["status"] == TokenWorkStatus.PENDING_SINK.value
        assert _work_item_row(db, "tok-branch-a")["status"] == TokenWorkStatus.TERMINAL.value

        # branches_lost audit content == the durable table row, not memory.
        with db.connection() as conn:
            contexts = (
                conn.execute(
                    select(node_states_table.c.context_after_json)
                    .where(node_states_table.c.node_id == str(COALESCE_NODE))
                    .where(node_states_table.c.context_after_json.is_not(None))
                )
                .scalars()
                .all()
            )
        merge_contexts = [c for c in contexts if c is not None and "branches_lost" in c]
        assert merge_contexts, "the merge audit record carries branches_lost"
        assert any(json.loads(c).get("branches_lost") == {"b": "quarantined:boom"} for c in merge_contexts)

        (loss_row,) = _loss_rows(db)
        assert loss_row["adopted_epoch"] == 1
        _assert_quiescent_and_finalize_ready(processor)

    @pytest.mark.parametrize("disposition_fault", ["uninterrupted", "retry", "takeover", "first-hold", "first-terminal"])
    def test_loss_survives_takeover_and_group_reaches_same_disposition(
        self, monkeypatch: pytest.MonkeyPatch, disposition_fault: str
    ) -> None:
        """§E.5 takeover survival over the REAL executor: the dead leader
        recorded the loss (rode its disposition txn) but never replayed it.
        The new leader re-derives ``lost_branches`` from the LEDGER (the
        checkpoint scalar is absent — ``barrier_scalars=None`` — proving the
        table is the truth), the replay cursor is stamped without a duplicate
        notify, and the must-fail group reaches the SAME terminal disposition
        as the no-crash run: branch a FAILURE/UNROUTED, journal quiescent."""
        clock = MockClock(start=_T0)
        db, factory = _make_factory()
        branches = ("a", "c", "b")
        executor_a = _real_coalesce_executor(factory, clock, policy="require_all", branches=branches)
        processor_a = _coalesce_processor(factory, executor_a, clock)

        # Leader A: branches a and c held + adopted; b's loss recorded; A dies
        # BEFORE the replay (adopted_epoch stays NULL).
        held_results = _arrive_via_intake(factory, processor_a, _branch_token("a"))
        assert held_results == []
        assert _arrive_via_intake(factory, processor_a, _branch_token("c"), ingest_sequence=1) == []
        _record_foreign_loss(db, clock, factory, branch="b", token_id="tok-branch-b", reason="quarantined:boom")
        (loss_row,) = _loss_rows(db)
        assert loss_row["adopted_epoch"] is None

        _usurp_seat(db)
        executor_b = _real_coalesce_executor(factory, clock, policy="require_all", branches=branches)
        processor_b = _coalesce_processor(
            factory,
            executor_b,
            clock,
            barrier_restore=BarrierJournalRestoreContext(
                resume_checkpoint_id="ckpt-takeover",
                barrier_scalars=None,  # the D3 scalar is GONE; the ledger must carry the loss
                batch_id_remap={},
            ),
        )

        # Restore seeded lost_branches from the durable ledger.
        pending = executor_b._pending[("merge", "fg-row-1")]
        assert dict(pending.lost_branches) == {"b": "quarantined:boom"}
        assert set(pending.branches) == {"a", "c"}

        # Resolve the restored loss during intake, before EOF could classify
        # the group as incomplete and replace the loss-specific verdict.
        config = MagicMock(spec=PipelineConfig)
        config.aggregation_settings = {}
        ctx = make_context(
            landscape=factory.plugin_audit_writer(),
            coordination_token=processor_b._require_coordination_token(),
            member_token=processor_b._require_member_token(),
        )
        if disposition_fault != "uninterrupted":

            def interrupt(*args: Any, **kwargs: Any) -> None:
                raise RuntimeError("fault during group disposition")

            with monkeypatch.context() as patch:
                if disposition_fault == "first-hold":
                    complete_many = factory.execution.node_states.complete_node_states_failed_many

                    def interrupt_after_first_hold(failures: Any, **kwargs: Any) -> None:
                        assert len(failures) == 2
                        complete_many(failures[:1], **kwargs)
                        interrupt()

                    patch.setattr(factory.execution.node_states, "complete_node_states_failed_many", interrupt_after_first_hold)
                elif disposition_fault == "first-terminal":
                    record_terminal = factory.data_flow.record_token_outcome_leader

                    def interrupt_after_first_terminal(*args: Any, **kwargs: Any) -> None:
                        record_terminal(*args, **kwargs)
                        interrupt()

                    patch.setattr(factory.data_flow, "record_token_outcome_leader", interrupt_after_first_terminal)
                else:
                    patch.setattr(processor_b._barrier_intake, "_settle_failed_coalesce_group", interrupt)
                with pytest.raises(RuntimeError, match="fault during group disposition"):
                    processor_b.run_barrier_intake(ctx)
            assert _work_item_row(db, "tok-branch-a")["status"] == TokenWorkStatus.BLOCKED.value
            with db.connection() as conn:
                states = (
                    conn.execute(select(node_states_table.c.status).where(node_states_table.c.node_id == COALESCE_NODE)).scalars().all()
                )
                terminals = (
                    conn.execute(select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.completed == 1)).scalars().all()
                )
            assert states == (["open", "open"] if disposition_fault == "first-hold" else ["failed", "failed"])
            assert len(terminals) == (1 if disposition_fault == "first-terminal" else 0)
            if disposition_fault != "retry":
                _usurp_seat(db, "worker-next")
                executor_b = _real_coalesce_executor(factory, clock, policy="require_all", branches=branches)
                processor_b = _coalesce_processor(
                    factory,
                    executor_b,
                    clock,
                    barrier_restore=BarrierJournalRestoreContext(
                        resume_checkpoint_id="ckpt-after-verdict", barrier_scalars=None, batch_id_remap={}
                    ),
                )
                ctx = make_context(
                    landscape=factory.plugin_audit_writer(),
                    coordination_token=processor_b._require_coordination_token(),
                    member_token=processor_b._require_member_token(),
                )
        failures = processor_b.run_barrier_intake(ctx)
        assert [f.token.token_id for f in failures] == ["tok-branch-a", "tok-branch-c"]
        assert all(f.error is not None and f.error.message == "branch_lost:b" for f in failures)
        counters = ExecutionCounters()
        accumulate_row_outcomes(failures, counters, {})
        run_end_of_input_barrier_flush(
            config=config,
            processor=processor_b,
            ctx=ctx,
            counters=counters,
            pending_tokens={},
            coalesce_executor=executor_b,
            coalesce_node_map={MERGE: COALESCE_NODE},
            check_coordination_latch=None,
        )

        # Same disposition as the no-crash run: held branch a FAILED out.
        assert all(_work_item_row(db, f"tok-branch-{b}")["status"] == TokenWorkStatus.TERMINAL.value for b in ("a", "c"))
        with db.connection() as conn:
            outcomes = conn.execute(
                select(token_outcomes_table.c.token_id, token_outcomes_table.c.outcome, token_outcomes_table.c.path)
                .where(token_outcomes_table.c.completed == 1)
                .order_by(token_outcomes_table.c.token_id)
            ).all()
        assert outcomes == [("tok-branch-a", "failure", "unrouted"), ("tok-branch-c", "failure", "unrouted")]
        (loss_after,) = _loss_rows(db)
        assert loss_after["adopted_epoch"] == processor_b._require_coordination_token().leader_epoch
        assert loss_after["reason"] == "quarantined:boom"
        assert counters.rows_coalesce_failed == 1
        _assert_quiescent_and_finalize_ready(processor_b)
