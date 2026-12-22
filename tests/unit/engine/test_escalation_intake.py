"""Spec §6.3: intake-only escalation. One loss against the ENCLOSING bound
frame, staged in the adoption transaction, authenticated against the durable
roster authority; verdicts wait for settlement; best_effort enclosing
closers still receive the loss.

Harness built directly on real Landscape audit tables (real fork_token/
create_token/record_token_outcome writes via `_make_factory`'s in-memory DB)
rather than the full Orchestrator: escalation reads durable group_records /
token_lineage_frames / token_outcomes state. The parking, staging, and
owed-work tests use `_UnusedCoalesceExecutor` to inspect ledger state.
The composition test wires a real `CoalesceExecutor` and drives two passes
to check that replay settles the enclosing closer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import Token
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import FrameKind, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.types import CoalesceName, NodeID
from elspeth.core.config import CoalesceSettings
from elspeth.core.dag.group_bindings import CloserKind, GroupBinding, GroupBindingRegistry
from elspeth.core.landscape.schema import group_losses_table, group_records_table
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.clock import MockClock
from elspeth.engine.coalesce_executor import CoalesceExecutor
from elspeth.engine.spans import SpanFactory
from elspeth.engine.tokens import TokenManager
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import leader_coordination_token
from tests.unit.engine.test_processor import _TEST_LEADER_WORKER_ID, _make_factory, _make_processor


def _fork_tokens(factory: Any, parent: Token, branches: list[str], *, coordination_token: CoordinationToken) -> tuple[list[Token], str]:
    """Create fork lineage under a real live item lease for the parent."""
    member_token = coordination_token.membership
    work_item = factory.scheduler.enqueue_ready_claimed(
        member_token=member_token,
        token_id=parent.token_id,
        row_id=parent.row_id,
        node_id=None,
        step_index=0,
        ingest_sequence=0,
        row_payload_json="{}",
        lease_owner=member_token.worker_id,
        lease_seconds=60,
        lineage_path=parent.lineage_path,
    )
    return factory.data_flow.fork_token(
        TokenRef(token_id=parent.token_id, run_id=coordination_token.run_id),
        parent.row_id,
        branches,
        member_token=member_token,
        work_item=work_item,
        parent_lineage_path=parent.lineage_path,
    )


class _UnusedCoalesceExecutor:
    """Coalesce executor stand-in for intake tests that inspect the ledger.

    Its presence enables intake. During replay, `has_recorded_branch_loss`
    returns `False`, letting replay call `notify_branch_lost`, which returns
    `None` without producing a verdict. The tests that replay losses check
    ledger idempotence and what work is still owed. ``failed_groups`` names the
    groups it reports as closed by failure.
    """

    def __init__(self) -> None:
        self.failed_groups: set[tuple[str, str]] = set()
        self.notified: list[tuple[str, str, str]] = []

    def has_recorded_branch_loss(self, *args: Any, **kwargs: Any) -> bool:
        return False

    def notify_branch_lost(self, *, coalesce_name: Any, fork_group_id: str, lost_branch: str, **_kwargs: Any) -> Any:
        self.notified.append((str(coalesce_name), fork_group_id, lost_branch))
        return None

    def closed_by_failure(self, coalesce_name: str, fork_group_id: str) -> bool:
        return (coalesce_name, fork_group_id) in self.failed_groups


@dataclass
class _NestedIntakeHarness:
    coordinator: Any  # RowProcessor — brief names the attribute `coordinator`
    factory: Any
    run_id: str
    ctx: Any
    outer_group_id: str | None = None
    outer_member_key: str | None = None
    outer_closer_name: str | None = None
    outer_member_token_id: str | None = None
    inner_group_id: str | None = None
    inner_closer_name: str | None = None
    inner_member_tokens: dict[str, str] = field(default_factory=dict)
    solo_group_id: str | None = None
    solo_closer_name: str | None = None
    solo_member_tokens: dict[str, str] = field(default_factory=dict)

    @property
    def inner_opener_token_id(self) -> str:
        assert self.outer_member_token_id is not None
        return self.outer_member_token_id

    def group_losses(self) -> list[Any]:
        return self.factory.scheduler.list_group_losses(run_id=self.run_id)

    def _terminalize(self, token_id: str) -> None:
        self.factory.data_flow.record_token_outcome_leader(
            coordination_token=self.coordinator._require_coordination_token(),
            ref=TokenRef(token_id=token_id, run_id=self.run_id),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash=compute_error_hash("quarantined"),
        )

    def fail_inner_group_and_settle_all_members(self) -> None:
        self.coordinator._barrier_intake.note_group_failed(
            closer_name=self.inner_closer_name, group_id=self.inner_group_id, reason="quarantined"
        )
        for token_id in self.inner_member_tokens.values():
            self._terminalize(token_id)

    def fail_inner_group_leaving_one_member_live(self) -> None:
        self.coordinator._barrier_intake.note_group_failed(
            closer_name=self.inner_closer_name, group_id=self.inner_group_id, reason="quarantined"
        )
        first_key = next(iter(self.inner_member_tokens))
        self._terminalize(self.inner_member_tokens[first_key])

    def settle_remaining_member(self) -> None:
        for token_id in self.inner_member_tokens.values():
            outcome = self.factory.data_flow.get_token_outcome(token_id)
            if outcome is None or not outcome.completed:
                self._terminalize(token_id)

    def reark_inner_failure(self) -> None:
        """Re-park the SAME (closer_name, group_id) note — simulates a
        takeover re-deriving an identical FAIL verdict from durable state
        (note_group_failed's own docstring)."""
        self.coordinator._barrier_intake.note_group_failed(
            closer_name=self.inner_closer_name, group_id=self.inner_group_id, reason="quarantined"
        )

    def fail_group_and_settle_all_members(self) -> None:
        self.coordinator._barrier_intake.note_group_failed(
            closer_name=self.solo_closer_name, group_id=self.solo_group_id, reason="quarantined"
        )
        for token_id in self.solo_member_tokens.values():
            self._terminalize(token_id)

    def outer_group_failed(self) -> bool:
        assert self.outer_member_token_id is not None
        outcome = self.factory.data_flow.get_token_outcome(self.outer_member_token_id)
        return outcome is not None and outcome.completed and outcome.outcome is TerminalOutcome.FAILURE


@pytest.fixture
def nested_intake_harness():
    def _build(*, inner_policy: str = "require_all", outer_policy: str = "require_all", nesting: bool = True):
        run_id = "test-run"
        _db, factory = _make_factory(run_id=run_id)
        coordination_token = leader_coordination_token(factory, run_id)
        _, root = factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"value": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=coordination_token,
        )

        h = _NestedIntakeHarness(
            coordinator=None,
            factory=factory,
            run_id=run_id,
            ctx=make_context(run_id=run_id, coordination_token=coordination_token, member_token=coordination_token.membership),
        )

        if nesting:
            outer_children, outer_group_id = _fork_tokens(factory, root, ["outer_a"], coordination_token=coordination_token)
            (outer_child,) = outer_children
            inner_children, inner_group_id = _fork_tokens(
                factory, outer_child, ["inner_1", "inner_2"], coordination_token=coordination_token
            )
            outer_binding = GroupBinding(
                kind=FrameKind.FORK,
                opener_node_id=NodeID("outer-opener"),
                opener_name="outer-opener",
                closer_node_id=NodeID("coalesce::outer_closer"),
                closer_name="outer_closer",
                closer_kind=CloserKind.COALESCE,
                policy=outer_policy,
                member_roster=("outer_a",),
            )
            inner_binding = GroupBinding(
                kind=FrameKind.FORK,
                opener_node_id=NodeID("inner-opener"),
                opener_name="inner-opener",
                closer_node_id=NodeID("coalesce::inner_closer"),
                closer_name="inner_closer",
                closer_kind=CloserKind.COALESCE,
                policy=inner_policy,
                member_roster=("inner_1", "inner_2"),
            )
            registry = GroupBindingRegistry(bindings=(outer_binding, inner_binding))
            coalesce_node_ids = {
                CoalesceName("outer_closer"): NodeID("coalesce::outer_closer"),
                CoalesceName("inner_closer"): NodeID("coalesce::inner_closer"),
            }
            h.outer_group_id = outer_group_id
            h.outer_member_key = "outer_a"
            h.outer_closer_name = "outer_closer"
            h.outer_member_token_id = outer_child.token_id
            h.inner_group_id = inner_group_id
            h.inner_closer_name = "inner_closer"
            h.inner_member_tokens = {child.lineage_path[-1].member_key: child.token_id for child in inner_children}
        else:
            solo_children, solo_group_id = _fork_tokens(factory, root, ["solo_1", "solo_2"], coordination_token=coordination_token)
            solo_binding = GroupBinding(
                kind=FrameKind.FORK,
                opener_node_id=NodeID("solo-opener"),
                opener_name="solo-opener",
                closer_node_id=NodeID("coalesce::solo_closer"),
                closer_name="solo_closer",
                closer_kind=CloserKind.COALESCE,
                policy=inner_policy,
                member_roster=("solo_1", "solo_2"),
            )
            registry = GroupBindingRegistry(bindings=(solo_binding,))
            coalesce_node_ids = {CoalesceName("solo_closer"): NodeID("coalesce::solo_closer")}
            h.solo_group_id = solo_group_id
            h.solo_closer_name = "solo_closer"
            h.solo_member_tokens = {child.lineage_path[-1].member_key: child.token_id for child in solo_children}

        proc = _make_processor(
            factory,
            run_id=run_id,
            group_bindings=registry,
            coalesce_executor=_UnusedCoalesceExecutor(),
            coalesce_node_ids=coalesce_node_ids,
            scheduler_lease_owner=_TEST_LEADER_WORKER_ID,
        )
        h.coordinator = proc
        return h

    return _build


def test_fail_verdict_with_settled_roster_stages_enclosing_loss(nested_intake_harness):
    """Inner require_all coalesce fails; all inner members settled durably.
    ONE group_losses row appears against the OUTER frame — (outer closer,
    outer group, outer member) — with reason 'group_failed' and the inner
    group's opener token as token_id. Kills the
    escalation-against-failing-frame mutant (asserting the OUTER group_id,
    not the failed group's)."""
    h = nested_intake_harness(inner_policy="require_all", outer_policy="require_all")
    h.fail_inner_group_and_settle_all_members()
    h.coordinator.run_barrier_intake(h.ctx)
    ledger = h.group_losses()
    escalated = [loss for loss in ledger if loss.reason == "group_failed"]
    assert len(escalated) == 1
    (loss,) = escalated
    assert loss.group_id == h.outer_group_id  # enclosing, NOT fg_inner
    assert loss.member_key == h.outer_member_key
    assert loss.closer_name == h.outer_closer_name
    assert loss.token_id == h.inner_opener_token_id


def test_fail_verdict_with_unsettled_roster_defers(nested_intake_harness):
    """A member still live (no terminal, no loss): the verdict parks; no
    escalated row this pass. It stages on a later pass once the member
    settles."""
    h = nested_intake_harness(inner_policy="require_all", outer_policy="require_all")
    h.fail_inner_group_leaving_one_member_live()
    h.coordinator.run_barrier_intake(h.ctx)
    assert [loss for loss in h.group_losses() if loss.reason == "group_failed"] == []
    h.settle_remaining_member()
    h.coordinator.run_barrier_intake(h.ctx)
    assert len([loss for loss in h.group_losses() if loss.reason == "group_failed"]) == 1


def test_outermost_fail_verdict_discards_note(nested_intake_harness):
    """No enclosing bound frame: today's behaviour verbatim (ruling 19) —
    nothing escalated, members already terminalized FAILURE/UNROUTED."""
    h = nested_intake_harness(nesting=False)
    h.fail_group_and_settle_all_members()
    h.coordinator.run_barrier_intake(h.ctx)
    assert [loss for loss in h.group_losses() if loss.reason == "group_failed"] == []


def test_parked_outermost_failure_owes_no_enclosing_loss(nested_intake_harness):
    h = nested_intake_harness(nesting=False)
    h.fail_group_and_settle_all_members()

    assert h.coordinator._barrier_intake.count_parked_group_failures() == 0


def test_parked_failure_owes_nothing_once_enclosing_loss_is_recorded(nested_intake_harness):
    h = nested_intake_harness()
    h.fail_inner_group_and_settle_all_members()
    h.coordinator.run_barrier_intake(h.ctx)
    assert any(loss.reason == "group_failed" and loss.group_id == h.outer_group_id for loss in h.group_losses())
    h.reark_inner_failure()

    assert h.coordinator._barrier_intake.count_parked_group_failures() == 0


def test_parked_failure_owes_an_enclosing_loss_while_its_roster_is_open(nested_intake_harness):
    h = nested_intake_harness()
    h.fail_inner_group_leaving_one_member_live()

    assert h.coordinator._barrier_intake.count_parked_group_failures() == 1


def test_best_effort_enclosing_closer_still_receives_the_loss(nested_intake_harness):
    """Settlement propagation is policy-independent (§6.4): the loss is
    staged and notified; the enclosing best_effort closer absorbs it (its
    own group does NOT fail)."""
    h = nested_intake_harness(inner_policy="require_all", outer_policy="best_effort")
    h.fail_inner_group_and_settle_all_members()
    h.coordinator.run_barrier_intake(h.ctx)
    assert len([loss for loss in h.group_losses() if loss.reason == "group_failed"]) == 1
    assert h.outer_group_failed() is False


def test_escalation_staging_is_idempotent_across_redrive(nested_intake_harness):
    """Escalated rows are materialized derivations, idempotent on the natural
    key, re-derivable at takeover (§6.3 item 3).

    `_stage_pending_escalations` deletes a note once it stages — a bare
    second `run_barrier_intake()` call with no re-park has nothing parked to
    redrive and would pin nothing (it would pass identically against a
    regressed implementation that staged a SECOND, distinct row). Re-park
    the identical note between passes to actually exercise
    `record_group_loss`'s natural-key idempotent tolerance."""
    h = nested_intake_harness(inner_policy="require_all", outer_policy="require_all")
    h.fail_inner_group_and_settle_all_members()
    h.coordinator.run_barrier_intake(h.ctx)
    h.reark_inner_failure()  # simulate takeover re-deriving the identical FAIL verdict
    h.coordinator.run_barrier_intake(h.ctx)  # re-derive
    assert len([loss for loss in h.group_losses() if loss.reason == "group_failed"]) == 1


@pytest.mark.parametrize("failed", [True, False], ids=["closed-by-failure", "closed-by-merge"])
def test_a_repeated_loss_at_a_closed_group_reaches_the_enclosing_closer_once(nested_intake_harness, failed: bool):
    """A loss at a group that failed owes the enclosing member's loss; at a group that merged it owes nothing."""
    h = nested_intake_harness()
    executor = h.coordinator._coalesce_executor
    if failed:
        executor.failed_groups.add((h.inner_closer_name, h.inner_group_id))
    h.settle_remaining_member()

    for _repeat in range(3):
        for _again in range(2):
            h.coordinator._barrier_intake.note_loss_at_coalesce(coalesce_name=h.inner_closer_name, group_id=h.inner_group_id)
        h.coordinator.run_barrier_intake(h.ctx)
        h.coordinator.run_barrier_intake(h.ctx)

    expected = [(h.outer_closer_name, h.outer_group_id, h.outer_member_key)] if failed else []
    assert [(loss.closer_name, loss.group_id, loss.member_key) for loss in h.group_losses()] == expected
    assert executor.notified == expected
    assert h.coordinator._barrier_intake.count_parked_group_failures() == 0


def test_staged_escalation_replays_and_settles_the_enclosing_closer_on_next_pass():
    """Composition test (review round 1, finding 3): the generic replay
    mechanism and the staged row's fields are each pinned separately
    elsewhere in this file — this proves the COMPOSITION. A real (non-
    double) CoalesceExecutor is wired for the enclosing ("outer_closer")
    closer; the inner group fails and settles exactly as in the other
    tests, but this time the SECOND `run_barrier_intake()` pass's replay
    step must actually call the real executor's `notify_branch_lost` and
    observe it settle the outer closer's row — proven via the same public
    `has_recorded_branch_loss` dedup check `_replay_group_losses` itself
    uses before calling `notify_branch_lost`."""
    run_id = "test-run"
    _db, factory = _make_factory(run_id=run_id)
    coordination_token = leader_coordination_token(factory, run_id)
    _, root = factory.data_flow.create_row_with_token(
        "source-0",
        0,
        {"value": 1},
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=coordination_token,
    )

    outer_children, outer_group_id = _fork_tokens(factory, root, ["outer_a"], coordination_token=coordination_token)
    (outer_child,) = outer_children
    inner_children, inner_group_id = _fork_tokens(factory, outer_child, ["inner_1", "inner_2"], coordination_token=coordination_token)

    outer_binding = GroupBinding(
        kind=FrameKind.FORK,
        opener_node_id=NodeID("outer-opener"),
        opener_name="outer-opener",
        closer_node_id=NodeID("coalesce::outer_closer"),
        closer_name="outer_closer",
        closer_kind=CloserKind.COALESCE,
        policy="require_all",
        member_roster=("outer_a",),
    )
    inner_binding = GroupBinding(
        kind=FrameKind.FORK,
        opener_node_id=NodeID("inner-opener"),
        opener_name="inner-opener",
        closer_node_id=NodeID("coalesce::inner_closer"),
        closer_name="inner_closer",
        closer_kind=CloserKind.COALESCE,
        policy="require_all",
        member_roster=("inner_1", "inner_2"),
    )
    registry = GroupBindingRegistry(bindings=(outer_binding, inner_binding))
    coalesce_node_ids = {
        CoalesceName("outer_closer"): NodeID("coalesce::outer_closer"),
        CoalesceName("inner_closer"): NodeID("coalesce::inner_closer"),
    }

    # A REAL CoalesceExecutor for "outer_closer" — the enclosing closer this
    # test proves gets genuinely notified/settled. CoalesceSettings.branches
    # requires >=2 entries (pydantic min_length); "outer_b" is never
    # exercised — the GroupBinding's own member_roster (the settlement
    # walk's roster authority) is the SEPARATE, single-member authority that
    # actually governs this test's escalation.
    token_manager = TokenManager(factory.data_flow, step_resolver=lambda node_id: 2)
    outer_executor = CoalesceExecutor(
        execution=factory.execution,
        span_factory=SpanFactory(),
        token_manager=token_manager,
        run_id=run_id,
        step_resolver=lambda node_id: 2,
        clock=MockClock(start=100.0),
        data_flow=factory.data_flow,
        barrier_restore_reads=factory.barrier_restore,
    )
    outer_executor.register_coalesce(
        CoalesceSettings(
            name="outer_closer",
            branches={"outer_a": "outer_a", "outer_b": "outer_b"},
            policy="require_all",
            merge="union",
            on_success="default",
        ),
        NodeID("coalesce::outer_closer"),
    )

    proc = _make_processor(
        factory,
        run_id=run_id,
        group_bindings=registry,
        coalesce_executor=outer_executor,
        coalesce_node_ids=coalesce_node_ids,
        scheduler_lease_owner=_TEST_LEADER_WORKER_ID,
    )
    ctx = make_context(run_id=run_id, coordination_token=coordination_token, member_token=coordination_token.membership)

    # Fail the inner group and settle all its members (identical to the
    # single-pass tests above).
    proc._barrier_intake.note_group_failed(closer_name="inner_closer", group_id=inner_group_id, reason="quarantined")
    for child in inner_children:
        factory.data_flow.record_token_outcome_leader(
            coordination_token=coordination_token,
            ref=TokenRef(token_id=child.token_id, run_id=run_id),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash=compute_error_hash("quarantined"),
        )

    # Pass 1: stages the escalated loss against "outer_closer" durably.
    proc.run_barrier_intake(ctx)
    escalated = [loss for loss in factory.scheduler.list_group_losses(run_id=run_id) if loss.reason == "group_failed"]
    assert len(escalated) == 1
    assert escalated[0].closer_name == "outer_closer"
    # Not yet replayed — staging (pass 1) is a durable write only, never an
    # in-memory notify (§6.3 item 1).
    assert escalated[0].adopted_epoch is None

    # Pass 2: replay drains the pass-1 escalated row and calls the REAL
    # executor's notify_branch_lost — require_all with one lost branch
    # fails the group immediately, and the executor settles (completes)
    # this row.
    proc.run_barrier_intake(ctx)

    (replayed,) = [loss for loss in factory.scheduler.list_group_losses(run_id=run_id) if loss.reason == "group_failed"]
    assert replayed.adopted_epoch is not None, "the staged row must be marked adopted by pass 2's replay"

    # The genuinely settled proof: notify_branch_lost's own "already
    # completed" dedup (the same check _replay_group_losses relies on for
    # idempotent re-drives) now no-ops a repeat call — the real executor
    # considers this row's coalesce resolved, not merely "not yet told".
    # Keyed on outer_group_id (WS4 Task 8 re-key), not row.row_id — the
    # completed-keys/Landscape dedup check would miss under the wrong key,
    # as it did before this fix (the group settled under outer_group_id,
    # a lookup by row_id would find nothing and re-run the loss).
    assert (
        outer_executor.notify_branch_lost("outer_closer", outer_group_id, "outer_a", "group_failed", coordination_token=coordination_token)
        is None
    )


def test_a_parked_failure_whose_roster_is_open_is_not_owed(nested_intake_harness):
    """No intake pass can stage a verdict until its members settle, so the end of input does not wait on it."""
    h = nested_intake_harness(inner_policy="require_all", outer_policy="require_all")
    h.fail_inner_group_leaving_one_member_live()
    assert h.coordinator.owes_escalation() is False


def test_a_parked_failure_whose_roster_has_settled_is_owed(nested_intake_harness):
    h = nested_intake_harness(inner_policy="require_all", outer_policy="require_all")
    h.fail_inner_group_and_settle_all_members()
    assert h.coordinator.owes_escalation() is True


def test_a_staged_loss_no_pass_has_replayed_is_owed(nested_intake_harness):
    """The pass that stages the loss consumes the parked verdict; the loss itself is still owed to the enclosing closer."""
    h = nested_intake_harness(inner_policy="require_all", outer_policy="require_all")
    h.fail_inner_group_and_settle_all_members()
    h.coordinator.run_barrier_intake(h.ctx)
    (staged,) = [loss for loss in h.group_losses() if loss.reason == "group_failed"]
    assert staged.adopted_epoch is None
    assert h.coordinator.owes_escalation() is True


@pytest.mark.parametrize("decision", ["count", "boolean"])
@pytest.mark.parametrize("lineage", ["clean", "crossed-member", "frameless"])
def test_owed_group_work_decisions_check_unadopted_loss_lineage(nested_intake_harness, decision: str, lineage: str) -> None:
    h = nested_intake_harness(nesting=False)
    intake = h.coordinator._barrier_intake
    with h.factory._db.engine.begin() as conn:
        if lineage == "frameless":
            token_id = conn.execute(
                select(group_records_table.c.opener_token_id).where(
                    group_records_table.c.run_id == h.run_id, group_records_table.c.group_id == h.solo_group_id
                )
            ).scalar_one()
        else:
            token_id = h.solo_member_tokens["solo_2" if lineage == "crossed-member" else "solo_1"]
        conn.execute(
            group_losses_table.insert().values(
                loss_id="unadopted-solo-loss",
                run_id=h.run_id,
                closer_name=h.solo_closer_name,
                group_id=h.solo_group_id,
                member_key="solo_1",
                token_id=token_id,
                reason="quarantined",
                recorded_by="worker:test",
                recorded_at=datetime(2026, 6, 12, tzinfo=UTC),
            )
        )
    if decision == "count":
        decide, expected = intake.count_owed_group_work, (1, 0)
    else:
        decide, expected = intake.owes_escalation, True
    if lineage == "clean":
        assert decide() == expected
    else:
        with pytest.raises(AuditIntegrityError, match="carries no matching minted lineage frame") as failure:
            decide()
        assert repr(h.solo_group_id) in str(failure.value) and repr(token_id) in str(failure.value)


def test_nothing_parked_and_nothing_unreplayed_is_not_owed(nested_intake_harness):
    h = nested_intake_harness(inner_policy="require_all", outer_policy="require_all")
    assert h.coordinator.owes_escalation() is False
    h.fail_inner_group_and_settle_all_members()
    h.coordinator.run_barrier_intake(h.ctx)
    h.coordinator.run_barrier_intake(h.ctx)
    (replayed,) = [loss for loss in h.group_losses() if loss.reason == "group_failed"]
    assert replayed.adopted_epoch is not None
    assert h.coordinator.owes_escalation() is False
