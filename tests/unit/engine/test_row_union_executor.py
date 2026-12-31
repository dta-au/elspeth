# tests/unit/engine/test_row_union_executor.py
"""Unit tests for RowUnionExecutor (elspeth-a5b86149d4 v1 contract).

The row_union barrier holds fork-branch tokens per (row_union_name,
fork_group_id) — re-keyed WS4 Task 12, spec §5 arch-M1: sibling EXPAND
members share row_id but fork into distinct concurrent FORK groups, so the
group id, not the row id, is the collision-free key — and releases the
ORIGINAL tokens as one indivisible group in declared branch order once every
declared branch has arrived. v1 is require_all with no partial release:
timeouts, lost branches, and end-of-source flushes fail the whole pending
group closed.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, create_autospec

import pytest

from elspeth.contracts import TokenInfo
from elspeth.contracts.audit import NodeAttempt
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import FrameKind, NodeStateStatus, TerminalOutcome
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.types import NodeID
from elspeth.core.config import RowUnionSettings
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.core.landscape.scheduler import BarrierRestoreReadModel
from elspeth.engine.clock import MockClock
from elspeth.engine.row_union_executor import RowUnionExecutor, RowUnionOutcome, RowUnionRestoreEntry
from elspeth.testing import make_field, make_row
from tests.fixtures.landscape import make_recorder_with_run

_state_counter = itertools.count(1)


@pytest.fixture
def coordination_token() -> Iterator[CoordinationToken]:
    setup = make_recorder_with_run(run_id="run_1")
    try:
        yield setup.coordination_token
    finally:
        setup.db.close()


def _next_state_id() -> str:
    return f"state_{next(_state_counter):04d}"


def _make_contract() -> SchemaContract:
    fields = [
        make_field("amount", original_name="amount", python_type=int, required=True, source="declared"),
    ]
    return SchemaContract(fields=tuple(fields), mode="FLEXIBLE", locked=True)


def _make_token(
    row_id: str = "row_1",
    token_id: str = "tok_1",
    branch_name: str = "branch_a",
    data: dict[str, Any] | None = None,
    fork_group_id: str = "fg-row-union-test",
) -> TokenInfo:
    row_data = make_row(data if data is not None else {"amount": 100}, contract=_make_contract())
    lineage_path = (LineageFrame(kind=FrameKind.FORK, group_id=fork_group_id, member_key=branch_name),)
    return TokenInfo(row_id=row_id, token_id=token_id, row_data=row_data, lineage_path=lineage_path)


def _make_settings(
    name: str = "variant_union",
    branches: list[str] | dict[str, str] | None = None,
    timeout_seconds: float | None = None,
) -> RowUnionSettings:
    return RowUnionSettings(
        name=name,
        branches=branches if branches is not None else ["branch_a", "branch_b"],
        on_success="union_out",
        timeout_seconds=timeout_seconds,
    )


def _make_executor(
    clock: MockClock | None = None,
    *,
    max_completed_keys: int = 10000,
) -> tuple[RowUnionExecutor, MagicMock, MagicMock, MockClock]:
    execution = MagicMock(spec=ExecutionRepository)
    execution.begin_node_state.side_effect = lambda **kw: SimpleNamespace(state_id=_next_state_id())
    # has_completed_group_for_node / has_released_group_for_node / has_group_loss
    # live on BarrierRestoreReadModel, not ExecutionRepository (spec-checked
    # here) — a fully autospec'd read-model INSTANCE (not a bare `spec=` on
    # an unbound function, which would require every call site to also pass
    # `self`) gives correctly bound-method-shaped mocks. WS4 Task 12 re-key:
    # the live accept()/notify/restore paths query only the group-keyed
    # siblings now — no row-keyed dual read kept alongside these.
    _read_model_autospec = create_autospec(BarrierRestoreReadModel, instance=True)
    execution.has_completed_group_for_node = _read_model_autospec.has_completed_group_for_node
    execution.has_completed_group_for_node.return_value = False
    execution.has_released_group_for_node = _read_model_autospec.has_released_group_for_node
    execution.has_released_group_for_node.return_value = False
    execution.has_group_loss = _read_model_autospec.has_group_loss
    execution.has_group_loss.return_value = False
    data_flow = MagicMock(spec=DataFlowRepository)
    if clock is None:
        clock = MockClock(start=100.0)
    executor = RowUnionExecutor(
        execution,
        object(),
        "run_1",
        step_resolver=lambda node_id: 5,
        clock=clock,
        data_flow=data_flow,
        max_completed_keys=max_completed_keys,
        barrier_restore_reads=SimpleNamespace(
            has_completed_group_for_node=execution.has_completed_group_for_node,
            has_released_group_for_node=execution.has_released_group_for_node,
            has_group_loss=execution.has_group_loss,
        ),
    )
    return executor, execution, data_flow, clock


def _register(executor: RowUnionExecutor, settings: RowUnionSettings | None = None) -> RowUnionSettings:
    settings = settings or _make_settings()
    executor.register_row_union(settings, NodeID("node_union"))
    return settings


class TestAcceptHoldAndRelease:
    def test_first_arrival_is_held(self, coordination_token: CoordinationToken) -> None:
        executor, execution, data_flow, _clock = _make_executor()
        _register(executor)
        outcome = executor.accept(_make_token(branch_name="branch_a"), "variant_union", coordination_token=coordination_token)
        assert outcome.held is True
        assert outcome.released_tokens == ()
        execution.begin_node_state.assert_called_once()
        assert execution.begin_node_state.call_args.kwargs["member_token"] == coordination_token.membership
        data_flow.record_token_outcome_leader.assert_not_called()

    def test_full_group_releases_original_tokens_in_declared_order(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, _data_flow, _clock = _make_executor()
        _register(executor)
        tok_b = _make_token(token_id="tok_b", branch_name="branch_b")
        tok_a = _make_token(token_id="tok_a", branch_name="branch_a")
        assert executor.accept(tok_b, "variant_union", coordination_token=coordination_token).held is True
        outcome = executor.accept(tok_a, "variant_union", coordination_token=coordination_token)
        assert outcome.held is False
        assert outcome.failure_reason is None
        # Declared order [branch_a, branch_b], not arrival order [b, a].
        # Ruling 27: release pops the shared innermost FORK frame off each
        # released token, so these are NEW TokenInfo objects (same token_id,
        # popped lineage_path), not the original tok_a/tok_b instances.
        assert [t.token_id for t in outcome.released_tokens] == [tok_a.token_id, tok_b.token_id]
        assert all(t.lineage_path == () for t in outcome.released_tokens)
        assert outcome.row_union_name == "variant_union"

    def test_release_completes_node_states_without_terminal_outcomes(self, coordination_token: CoordinationToken) -> None:
        executor, execution, data_flow, _clock = _make_executor()
        _register(executor)
        executor.accept(_make_token(token_id="tok_a", branch_name="branch_a"), "variant_union", coordination_token=coordination_token)
        executor.accept(_make_token(token_id="tok_b", branch_name="branch_b"), "variant_union", coordination_token=coordination_token)
        statuses = [call.kwargs["status"] for call in execution.complete_node_state.call_args_list]
        assert statuses == [NodeStateStatus.COMPLETED, NodeStateStatus.COMPLETED]
        assert all(call.kwargs["member_token"] == coordination_token.membership for call in execution.complete_node_state.call_args_list)
        # Released tokens are NOT terminal at the barrier: they continue
        # downstream, so no token outcome is recorded here.
        data_flow.record_token_outcome_leader.assert_not_called()

    def test_duplicate_arrival_crashes(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, _data_flow, _clock = _make_executor()
        _register(executor)
        executor.accept(_make_token(token_id="tok_1", branch_name="branch_a"), "variant_union", coordination_token=coordination_token)
        with pytest.raises(OrchestrationInvariantError, match="Duplicate arrival"):
            executor.accept(_make_token(token_id="tok_2", branch_name="branch_a"), "variant_union", coordination_token=coordination_token)

    def test_unregistered_name_crashes(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, _data_flow, _clock = _make_executor()
        with pytest.raises(OrchestrationInvariantError, match="not registered"):
            executor.accept(_make_token(), "ghost_union", coordination_token=coordination_token)

    def test_token_without_branch_crashes(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, _data_flow, _clock = _make_executor()
        _register(executor)
        token = TokenInfo(row_id="row_1", token_id="tok_1", row_data=make_row({"amount": 1}, contract=_make_contract()))
        with pytest.raises(OrchestrationInvariantError, match="branch_name"):
            executor.accept(token, "variant_union", coordination_token=coordination_token)

    def test_unexpected_branch_crashes(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, _data_flow, _clock = _make_executor()
        _register(executor)
        with pytest.raises(OrchestrationInvariantError, match="not in expected branches"):
            executor.accept(_make_token(branch_name="ghost_branch"), "variant_union", coordination_token=coordination_token)


class TestSiblingForkGroupsShareRowId:
    def test_sibling_fork_groups_sharing_row_id_release_independently(self, coordination_token: CoordinationToken) -> None:
        # WS4 Task 12 discriminator (elspeth-14660ce1c0, spec §5 arch-M1):
        # EXPAND siblings share row_id but fork into distinct concurrent
        # FORK groups. Under the pre-Task-12 row_id key, group g-b's first
        # arrival (b1, branch_a) would collide with group g-a's already-held
        # branch_a entry (a1) as a "Duplicate arrival" crash — both share
        # row_id="row-1" and branch_name="branch_a". Keying on fork_group_id
        # keeps g-a and g-b independent: b1 holds cleanly, and g-a still
        # releases as soon as its own second branch (a2) arrives.
        executor, _execution, _data_flow, _clock = _make_executor()
        _register(executor)
        a1 = _make_token(row_id="row-1", token_id="t-a1", branch_name="branch_a", fork_group_id="g-a")
        a2 = _make_token(row_id="row-1", token_id="t-a2", branch_name="branch_b", fork_group_id="g-a")
        b1 = _make_token(row_id="row-1", token_id="t-b1", branch_name="branch_a", fork_group_id="g-b")

        assert executor.accept(a1, "variant_union", coordination_token=coordination_token).held is True
        assert executor.accept(b1, "variant_union", coordination_token=coordination_token).held is True

        released = executor.accept(a2, "variant_union", coordination_token=coordination_token)

        assert released.held is False
        assert {t.token_id for t in released.released_tokens} == {"t-a1", "t-a2"}
        assert ("variant_union", "g-b") in executor._pending


class TestLateArrival:
    def test_late_arrival_after_release_fails_closed(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, data_flow, _clock = _make_executor()
        _register(executor)
        executor.accept(_make_token(token_id="tok_a", branch_name="branch_a"), "variant_union", coordination_token=coordination_token)
        executor.accept(_make_token(token_id="tok_b", branch_name="branch_b"), "variant_union", coordination_token=coordination_token)
        late = executor.accept(
            _make_token(token_id="tok_late", branch_name="branch_a"), "variant_union", coordination_token=coordination_token
        )
        assert late.held is False
        assert late.late_arrival is True
        assert late.outcomes_recorded is True
        assert late.failure_reason == "late_arrival_after_release"
        assert data_flow.record_token_outcome_leader.call_args.kwargs["outcome"] is TerminalOutcome.FAILURE
        assert data_flow.record_token_outcome_leader.call_args.kwargs["coordination_token"] is coordination_token

    def test_a_row_that_was_taken_up_again_begins_its_claim_above_the_recorded_attempts(
        self, coordination_token: CoordinationToken
    ) -> None:
        executor, execution, _data_flow, _clock = _make_executor()
        _register(executor)
        for branch_name, recorded in (("branch_a", 2), ("branch_b", 0), ("branch_a", 3)):
            token = replace(
                _make_token(token_id=f"tok_{recorded}", branch_name=branch_name),
                resume_attempt_offset=recorded,
                resume_checkpoint_id="cp-0",
            )
            executor.accept(token, "variant_union", coordination_token=coordination_token)
        # The last one came after the release, so its state is that of a late arrival.
        attempts = [call.kwargs["attempt"] for call in execution.begin_node_state.call_args_list]
        assert attempts == [NodeAttempt(number=number, claim_first=number) for number in (2, 0, 3)]

    def test_straggler_after_timeout_closure_carries_timeout_reason(self, coordination_token: CoordinationToken) -> None:
        clock = MockClock(start=100.0)
        executor, _execution, _data_flow, _ = _make_executor(clock=clock)
        _register(executor, _make_settings(timeout_seconds=5.0))
        executor.accept(_make_token(token_id="tok_a", branch_name="branch_a"), "variant_union", coordination_token=coordination_token)
        clock.advance(10.0)
        assert executor.check_timeouts("variant_union", coordination_token=coordination_token)[0].failure_reason == "row_union_timeout"

        late = executor.accept(
            _make_token(token_id="tok_late", branch_name="branch_b"), "variant_union", coordination_token=coordination_token
        )

        assert late.late_arrival is True
        # The group never released — a straggler's audit record must carry
        # the group's true closure reason, not "late_arrival_after_release".
        assert late.failure_reason == "row_union_timeout"

    def test_straggler_after_flush_closure_carries_flush_reason(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, _data_flow, _clock = _make_executor()
        _register(executor)
        executor.accept(_make_token(token_id="tok_a", branch_name="branch_a"), "variant_union", coordination_token=coordination_token)
        assert executor.flush_pending(coordination_token=coordination_token)[0].failure_reason == "row_union_incomplete_at_flush"

        late = executor.accept(
            _make_token(token_id="tok_late", branch_name="branch_b"), "variant_union", coordination_token=coordination_token
        )

        assert late.late_arrival is True
        assert late.failure_reason == "row_union_incomplete_at_flush"

    def test_landscape_fallback_distinguishes_released_from_failed_closure(self, coordination_token: CoordinationToken) -> None:
        executor, execution, _data_flow, _clock = _make_executor()
        _register(executor)
        execution.has_completed_group_for_node.return_value = True
        execution.has_released_group_for_node.return_value = False

        late = executor.accept(
            _make_token(token_id="tok_late", branch_name="branch_a"), "variant_union", coordination_token=coordination_token
        )

        assert late.late_arrival is True
        # A FAILED closure found through the Landscape point read must not be
        # reported as a release.
        assert late.failure_reason == "row_union_group_failed"

    def test_landscape_failed_closure_preserves_durable_branch_loss_reason(self, coordination_token: CoordinationToken) -> None:
        executor, execution, _data_flow, _clock = _make_executor()
        _register(executor)
        execution.has_completed_group_for_node.return_value = True
        execution.has_released_group_for_node.return_value = False
        execution.has_group_loss.return_value = True

        late = executor.accept(
            _make_token(token_id="tok_late", branch_name="branch_a"), "variant_union", coordination_token=coordination_token
        )

        assert late.late_arrival is True
        assert late.failure_reason == "row_union_branch_lost"
        execution.has_group_loss.assert_called_once_with(
            run_id="run_1",
            closer_name="variant_union",
            group_id="fg-row-union-test",
        )

    def test_landscape_fallback_released_closure_is_late_arrival_after_release(self, coordination_token: CoordinationToken) -> None:
        executor, execution, _data_flow, _clock = _make_executor()
        _register(executor)
        execution.has_completed_group_for_node.return_value = True
        execution.has_released_group_for_node.return_value = True

        late = executor.accept(
            _make_token(token_id="tok_late", branch_name="branch_a"), "variant_union", coordination_token=coordination_token
        )

        assert late.late_arrival is True
        assert late.failure_reason == "late_arrival_after_release"


class TestTimeouts:
    def test_reports_whether_any_registered_barrier_has_a_timeout(self) -> None:
        # Source idle polling reads this to decide whether the run needs a
        # wall-clock sweep at all; calling it IS the surface assertion.
        without_timeout, _execution, _data_flow, _clock = _make_executor()
        _register(without_timeout)
        assert without_timeout.has_timeout_configured() is False

        with_timeout, _execution, _data_flow, _clock = _make_executor()
        _register(with_timeout, _make_settings(timeout_seconds=5.0))
        assert with_timeout.has_timeout_configured() is True

    def test_timeout_fails_whole_group(self, coordination_token: CoordinationToken) -> None:
        clock = MockClock(start=100.0)
        executor, execution, data_flow, _ = _make_executor(clock=clock)
        _register(executor, _make_settings(timeout_seconds=5.0))
        tok_a = _make_token(token_id="tok_a", branch_name="branch_a")
        executor.accept(tok_a, "variant_union", coordination_token=coordination_token)
        clock.advance(4.0)
        assert executor.check_timeouts("variant_union", coordination_token=coordination_token) == []
        clock.advance(1.0)
        outcomes = executor.check_timeouts("variant_union", coordination_token=coordination_token)
        assert len(outcomes) == 1
        assert outcomes[0].failure_reason == "row_union_timeout"
        assert outcomes[0].consumed_tokens == (tok_a,)
        assert outcomes[0].outcomes_recorded is True
        assert execution.complete_node_state.call_args.kwargs["status"] is NodeStateStatus.FAILED
        assert data_flow.record_token_outcome_leader.call_args.kwargs["outcome"] is TerminalOutcome.FAILURE
        assert data_flow.record_token_outcome_leader.call_args.kwargs["coordination_token"] is coordination_token

    def test_no_timeout_configured_never_times_out(self, coordination_token: CoordinationToken) -> None:
        clock = MockClock(start=100.0)
        executor, _execution, _data_flow, _ = _make_executor(clock=clock)
        _register(executor)
        executor.accept(_make_token(branch_name="branch_a"), "variant_union", coordination_token=coordination_token)
        clock.advance(10_000.0)
        assert executor.check_timeouts("variant_union", coordination_token=coordination_token) == []


class TestFlushPending:
    def test_flush_fails_incomplete_groups(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, data_flow, _clock = _make_executor()
        _register(executor)
        tok_a = _make_token(token_id="tok_a", branch_name="branch_a")
        executor.accept(tok_a, "variant_union", coordination_token=coordination_token)
        outcomes = executor.flush_pending(coordination_token=coordination_token)
        assert len(outcomes) == 1
        assert outcomes[0].failure_reason == "row_union_incomplete_at_flush"
        assert outcomes[0].consumed_tokens == (tok_a,)
        data_flow.record_token_outcome_leader.assert_called_once()

    def test_flush_with_no_pending_is_empty(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, _data_flow, _clock = _make_executor()
        _register(executor)
        assert executor.flush_pending(coordination_token=coordination_token) == []


class TestBranchLoss:
    def test_arrival_between_durable_loss_and_replay_settles_all_held_siblings(self, coordination_token: CoordinationToken) -> None:
        executor, execution, data_flow, _clock = _make_executor()
        _register(executor, _make_settings(branches=["branch_a", "branch_b", "branch_c"]))
        first = _make_token(token_id="tok_a", branch_name="branch_a")
        second = _make_token(token_id="tok_b", branch_name="branch_b")
        assert executor.accept(first, "variant_union", coordination_token=coordination_token).held

        # The follower has committed C's loss. Intake adopts B before replaying C.
        execution.has_group_loss.return_value = True
        assert executor.accept(second, "variant_union", coordination_token=coordination_token).held
        data_flow.record_token_outcome_leader.assert_not_called()
        failed = executor.notify_branch_lost(
            "variant_union", "fg-row-union-test", "branch_c", "error_routed", coordination_token=coordination_token
        )
        assert failed is not None
        assert failed.failure_reason == "row_union_branch_lost"
        assert failed.consumed_tokens == (first, second)
        assert data_flow.record_token_outcome_leader.call_count == 2
        assert executor.flush_pending(coordination_token=coordination_token) == []

    def test_first_arrival_after_durable_loss_counts_the_group_once(self, coordination_token: CoordinationToken) -> None:
        executor, execution, _data_flow, _clock = _make_executor()
        _register(executor, _make_settings(branches=["branch_a", "branch_b", "branch_c"]))
        execution.has_group_loss.return_value = True
        for branch, expected_first in (("branch_a", True), ("branch_b", False)):
            outcome = executor.accept(
                _make_token(token_id=branch, branch_name=branch), "variant_union", coordination_token=coordination_token
            )
            assert outcome.failure_reason == "row_union_branch_lost"
            assert outcome.first_failure_evidence is expected_first

    def test_lost_branch_fails_arrived_siblings(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, data_flow, _clock = _make_executor()
        _register(executor)
        tok_a = _make_token(token_id="tok_a", branch_name="branch_a")
        executor.accept(tok_a, "variant_union", coordination_token=coordination_token)
        outcome = executor.notify_branch_lost(
            coordination_token=coordination_token,
            row_union_name="variant_union",
            fork_group_id="fg-row-union-test",
            lost_branch="branch_b",
            reason="diverted_to_error_sink",
        )
        assert outcome is not None
        assert outcome.failure_reason == "row_union_branch_lost"
        assert outcome.consumed_tokens == (tok_a,)
        data_flow.record_token_outcome_leader.assert_called_once()
        assert executor.has_recorded_branch_loss("variant_union", "fg-row-union-test", "branch_b") is True

    @pytest.mark.parametrize("lost_branch", ["unknown", "branch_a"])
    def test_inconsistent_branch_loss_preserves_held_group(self, lost_branch: str, coordination_token: CoordinationToken) -> None:
        executor, _execution, data_flow, _clock = _make_executor()
        _register(executor)
        first = _make_token(token_id="tok_a", branch_name="branch_a")
        assert executor.accept(first, "variant_union", coordination_token=coordination_token).held
        with pytest.raises(OrchestrationInvariantError, match=lost_branch):
            executor.notify_branch_lost(
                "variant_union", "fg-row-union-test", lost_branch, "error_routed", coordination_token=coordination_token
            )
        assert not executor.has_recorded_branch_loss("variant_union", "fg-row-union-test", lost_branch)
        data_flow.record_token_outcome_leader.assert_not_called()
        outcome = executor.accept(
            _make_token(token_id="tok_b", branch_name="branch_b"), "variant_union", coordination_token=coordination_token
        )
        assert [token.token_id for token in outcome.released_tokens] == ["tok_a", "tok_b"]

    def test_lost_branch_with_no_pending_marks_group_dead(self, coordination_token: CoordinationToken) -> None:
        executor, _execution, _data_flow, _clock = _make_executor()
        _register(executor)
        outcome = executor.notify_branch_lost(
            coordination_token=coordination_token,
            row_union_name="variant_union",
            fork_group_id="fg-row-union-test",
            lost_branch="branch_b",
            reason="diverted_to_error_sink",
        )
        assert outcome is None
        # A sibling arriving afterwards must fail closed, never wait forever.
        late = executor.accept(
            _make_token(token_id="tok_a", branch_name="branch_a"), "variant_union", coordination_token=coordination_token
        )
        assert late.held is False
        # 2026-08-24 re-review R2: the specific reason, not merely "is not
        # None" — a loss-driven closure must NOT be recorded as a release
        # (in-memory arm; the durable point-read arm's equivalent
        # discrimination is pinned separately by
        # test_landscape_fallback_distinguishes_released_from_failed_closure).
        # "late_arrival_after_release" here would mean this closure was
        # wrongly recorded as a release.
        assert late.failure_reason == "row_union_branch_lost"

    def test_lost_branch_after_release_records_nothing(self, coordination_token: CoordinationToken) -> None:
        # Replaying a notification after release must preserve the group's verdict.
        executor, _execution, data_flow, _clock = _make_executor()
        _register(executor)
        executor.accept(_make_token(token_id="tok_a", branch_name="branch_a"), "variant_union", coordination_token=coordination_token)
        executor.accept(_make_token(token_id="tok_b", branch_name="branch_b"), "variant_union", coordination_token=coordination_token)

        outcome = executor.notify_branch_lost(
            coordination_token=coordination_token,
            row_union_name="variant_union",
            fork_group_id="fg-row-union-test",
            lost_branch="branch_a",
            reason="routed_to_sink",
        )

        assert outcome is None
        assert executor.has_recorded_branch_loss("variant_union", "fg-row-union-test", "branch_a") is False
        data_flow.record_token_outcome_leader.assert_not_called()
        # 2026-08-24 re-review R2 (comment corrected re-review round 2 — the
        # prior wording implied an ordering dependency that does not
        # exist): the post-release notify_branch_lost call above must not
        # overwrite the closure kind — a genuine straggler for this key is
        # still reported against the release, not the branch loss it just
        # no-op'd on. This probe reaches the late-arrival arm for two
        # reasons, neither about check order: "branch_a" is a legitimately
        # declared branch, so accept()'s branch-validity check passes on
        # its own merits; and the release already deleted `_pending[key]`,
        # so there is no held group left for this arrival to be a
        # duplicate within.
        straggler = executor.accept(
            _make_token(token_id="tok_straggler", branch_name="branch_a"), "variant_union", coordination_token=coordination_token
        )
        assert straggler.failure_reason == "late_arrival_after_release"

    def test_lost_branch_after_evicted_release_uses_durable_completion_before_recording(
        self, coordination_token: CoordinationToken
    ) -> None:
        executor, execution, _data_flow, _clock = _make_executor(max_completed_keys=1)
        _register(executor)
        # WS4 Task 12: sibling groups now collide on row_id (arch-M1), so
        # each "row" here needs its own fork_group_id to stay independent —
        # row_id is retained only as a token-identity label.
        for row_id in ("row_1", "row_2"):
            fg = f"fg-{row_id}"
            executor.accept(
                _make_token(row_id=row_id, token_id=f"{row_id}-a", branch_name="branch_a", fork_group_id=fg),
                "variant_union",
                coordination_token=coordination_token,
            )
            executor.accept(
                _make_token(row_id=row_id, token_id=f"{row_id}-b", branch_name="branch_b", fork_group_id=fg),
                "variant_union",
                coordination_token=coordination_token,
            )
        execution.has_completed_group_for_node.reset_mock()
        execution.has_completed_group_for_node.return_value = True
        execution.has_released_group_for_node.return_value = True

        outcome = executor.notify_branch_lost(
            coordination_token=coordination_token,
            row_union_name="variant_union",
            fork_group_id="fg-row_1",
            lost_branch="branch_a",
            reason="routed_to_sink",
        )

        assert outcome is None
        assert executor.has_recorded_branch_loss("variant_union", "fg-row_1", "branch_a") is False
        execution.has_completed_group_for_node.assert_called_once_with(
            run_id="run_1",
            node_id="node_union",
            group_id="fg-row_1",
        )

    def test_recorded_loss_indexes_are_bounded_with_durable_fallback_after_eviction(self, coordination_token: CoordinationToken) -> None:
        executor, execution, _data_flow, _clock = _make_executor(max_completed_keys=1)
        _register(executor)
        execution.has_group_loss.side_effect = (  # white-box cache regression
            lambda *, run_id, closer_name, group_id: run_id == "run_1" and closer_name == "variant_union" and group_id == "fg-row_1"
        )
        for row_id in ("row_1", "row_2"):
            executor.notify_branch_lost(
                coordination_token=coordination_token,
                row_union_name="variant_union",
                fork_group_id=f"fg-{row_id}",
                lost_branch="branch_b",
                reason="diverted_to_error_sink",
            )

        assert len(executor._recorded_losses) <= 1  # resident-memory bound is the contract
        assert len(executor._recorded_loss_groups) <= 1  # resident-memory bound is the contract
        late = executor.accept(
            _make_token(row_id="row_1", token_id="tok_a", branch_name="branch_a", fork_group_id="fg-row_1"),
            "variant_union",
            coordination_token=coordination_token,
        )

        assert late.held is False
        assert late.failure_reason == "row_union_branch_lost"
        execution.has_group_loss.assert_called_once_with(
            run_id="run_1",
            closer_name="variant_union",
            group_id="fg-row_1",
        )

    def test_durable_release_precedes_a_recent_branch_loss_hint(self, coordination_token: CoordinationToken) -> None:
        executor, execution, _data_flow, _clock = _make_executor(max_completed_keys=1)
        _register(executor)
        executor.notify_branch_lost(
            coordination_token=coordination_token,
            row_union_name="variant_union",
            fork_group_id="fg-row_1",
            lost_branch="branch_b",
            reason="error_routed",
        )
        # Close a different group to evict fg-row_1 from the completion cache
        # while leaving its recent branch-loss hint resident.
        executor.accept(
            _make_token(row_id="row_2", token_id="tok_2a", branch_name="branch_a", fork_group_id="fg-row_2"),
            "variant_union",
            coordination_token=coordination_token,
        )
        executor.accept(
            _make_token(row_id="row_2", token_id="tok_2b", branch_name="branch_b", fork_group_id="fg-row_2"),
            "variant_union",
            coordination_token=coordination_token,
        )
        execution.has_completed_group_for_node.return_value = True
        execution.has_released_group_for_node.return_value = True

        late = executor.accept(
            _make_token(row_id="row_1", token_id="tok_late", branch_name="branch_a", fork_group_id="fg-row_1"),
            "variant_union",
            coordination_token=coordination_token,
        )

        assert late.held is False
        assert late.failure_reason == "late_arrival_after_release"
        execution.has_released_group_for_node.assert_called_once()


class TestRestoreFromJournal:
    def test_durable_loss_point_read_fails_pending_sibling_instead_of_reopening_group(self, coordination_token: CoordinationToken) -> None:
        executor, execution, data_flow, _clock = _make_executor()
        _register(executor)
        restored = _make_token(token_id="tok_a", branch_name="branch_a")
        execution.has_group_loss.return_value = True

        outcomes = executor.restore_from_journal(
            entries=(RowUnionRestoreEntry(restored, "variant_union", "state-a", 90.0),), coordination_token=coordination_token
        )

        assert len(outcomes) == 1
        assert outcomes[0].failure_reason == "row_union_branch_lost"
        assert outcomes[0].consumed_tokens == (restored,)
        data_flow.record_token_outcome_leader.assert_called_once()
        execution.has_group_loss.assert_called_once_with(
            run_id="run_1",
            closer_name="variant_union",
            group_id="fg-row-union-test",
        )

    def test_all_durable_loss_reads_finish_before_any_recovery_state_mutation(self, coordination_token: CoordinationToken) -> None:
        executor, execution, data_flow, _clock = _make_executor()
        _register(executor)
        # Distinct fork_group_id per entry: both share branch_name="branch_a",
        # so without a distinct group id they'd collide as a duplicate
        # restored branch within one group (arch-M1 — this is exactly the
        # sibling-fork-group shape the re-key exists to keep independent).
        restored_a = _make_token(row_id="row_1", token_id="tok_a", branch_name="branch_a", fork_group_id="fg-a")
        restored_b = _make_token(row_id="row_2", token_id="tok_b", branch_name="branch_a", fork_group_id="fg-b")
        execution.has_group_loss.side_effect = (
            True,
            RuntimeError("second durable loss read failed"),
        )

        with pytest.raises(RuntimeError, match="second durable loss read failed"):
            executor.restore_from_journal(
                coordination_token=coordination_token,
                entries=(
                    RowUnionRestoreEntry(restored_a, "variant_union", "state-a", 90.0),
                    RowUnionRestoreEntry(restored_b, "variant_union", "state-b", 91.0),
                ),
            )

        execution.complete_node_state.assert_not_called()
        data_flow.record_token_outcome_leader.assert_not_called()
        assert executor._pending == {}

    def test_reconcile_released_group_refuses_recorded_loss_key(self, coordination_token: CoordinationToken) -> None:
        # Isolate the recorded-loss check from the pending and completed keys.
        executor, _execution, _data_flow, _clock = _make_executor()
        _register(executor)
        executor._remember_branch_loss("variant_union", "fg-row-union-test", "branch_b")

        with pytest.raises(OrchestrationInvariantError, match="non-pristine"):
            executor.reconcile_released_group(
                coordination_token=coordination_token,
                entries=(
                    RowUnionRestoreEntry(_make_token(token_id="tok_a", branch_name="branch_a"), "variant_union", None, 90.0),
                    RowUnionRestoreEntry(_make_token(token_id="tok_b", branch_name="branch_b"), "variant_union", None, 91.0),
                ),
            )

    def test_reconcile_released_group_completes_only_still_open_states(self, coordination_token: CoordinationToken) -> None:
        executor, execution, _data_flow, _clock = _make_executor()
        _register(executor)
        tok_a = _make_token(token_id="tok_a", branch_name="branch_a")
        tok_b = _make_token(token_id="tok_b", branch_name="branch_b")

        outcome = executor.reconcile_released_group(
            coordination_token=coordination_token,
            entries=(
                RowUnionRestoreEntry(tok_b, "variant_union", "state-b", 91.0),
                RowUnionRestoreEntry(tok_a, "variant_union", None, 90.0),
            ),
        )

        assert [t.token_id for t in outcome.released_tokens] == [tok_a.token_id, tok_b.token_id]
        assert all(t.lineage_path == () for t in outcome.released_tokens)
        execution.complete_node_state.assert_called_once()
        assert execution.complete_node_state.call_args.kwargs["state_id"] == "state-b"

    def test_partial_group_resumes_and_releases_when_sibling_arrives(self, coordination_token: CoordinationToken) -> None:
        executor, execution, _data_flow, _clock = _make_executor()
        _register(executor)
        restored = _make_token(token_id="tok_a", branch_name="branch_a")

        outcomes = executor.restore_from_journal(
            coordination_token=coordination_token,
            entries=(
                RowUnionRestoreEntry(
                    token=restored,
                    row_union_name="variant_union",
                    state_id="state-restored",
                    arrival_time=90.0,
                ),
            ),
        )

        assert outcomes == ()
        sibling = _make_token(token_id="tok_b", branch_name="branch_b")
        released = executor.accept(sibling, "variant_union", coordination_token=coordination_token)
        assert [t.token_id for t in released.released_tokens] == [restored.token_id, sibling.token_id]
        assert all(t.lineage_path == () for t in released.released_tokens)
        completed_state_ids = [call.kwargs["state_id"] for call in execution.complete_node_state.call_args_list]
        assert completed_state_ids[0] == "state-restored"
        assert len(completed_state_ids) == 2

    def test_fully_adopted_group_returns_release_for_scheduler_completion(self, coordination_token: CoordinationToken) -> None:
        executor, execution, _data_flow, _clock = _make_executor()
        _register(executor)
        tok_a = _make_token(token_id="tok_a", branch_name="branch_a")
        tok_b = _make_token(token_id="tok_b", branch_name="branch_b")

        outcomes = executor.restore_from_journal(
            coordination_token=coordination_token,
            entries=(
                RowUnionRestoreEntry(tok_a, "variant_union", "state-a", 90.0),
                RowUnionRestoreEntry(tok_b, "variant_union", "state-b", 91.0),
            ),
        )

        assert len(outcomes) == 1
        assert [t.token_id for t in outcomes[0].released_tokens] == [tok_a.token_id, tok_b.token_id]
        assert all(t.lineage_path == () for t in outcomes[0].released_tokens)
        assert [call.kwargs["state_id"] for call in execution.complete_node_state.call_args_list] == ["state-a", "state-b"]

    def test_restored_entry_at_released_key_fails_as_late_arrival_instead_of_reopening(self, coordination_token: CoordinationToken) -> None:
        # elspeth-6d37341e45 crash window: _fail_late_arrival died between
        # begin_node_state and complete_node_state, leaving an OPEN hold at a
        # key that already released. Restore must fail it with the true
        # late-arrival reason, not reopen the closed group to die by
        # timeout/EOF flush under an untruthful reason.
        executor, execution, data_flow, _clock = _make_executor()
        _register(executor)
        execution.has_completed_group_for_node.return_value = True
        execution.has_released_group_for_node.return_value = True
        residual = _make_token(token_id="tok_late", branch_name="branch_a")

        outcomes = executor.restore_from_journal(
            entries=(RowUnionRestoreEntry(residual, "variant_union", "state-late", 90.0),), coordination_token=coordination_token
        )

        assert len(outcomes) == 1
        assert outcomes[0].failure_reason == "late_arrival_after_release"
        assert outcomes[0].consumed_tokens == (residual,)
        assert outcomes[0].outcomes_recorded is True
        assert execution.complete_node_state.call_args.kwargs["state_id"] == "state-late"
        assert execution.complete_node_state.call_args.kwargs["status"] is NodeStateStatus.FAILED
        # The begin-crash residual never recorded an outcome (record follows
        # complete_node_state in _fail_late_arrival), so restore records it
        # exactly once.
        data_flow.record_token_outcome_leader.assert_called_once()
        assert data_flow.record_token_outcome_leader.call_args.kwargs["outcome"] is TerminalOutcome.FAILURE
        assert executor._pending == {}

    def test_restored_entry_at_failed_closed_key_carries_conservative_failure_reason(self, coordination_token: CoordinationToken) -> None:
        # The key closed by _fail_pending (timeout / EOF flush); the original
        # reason is not cheaply recoverable from the Landscape point read, so
        # the residual carries the conservative group-failed closure, exactly
        # like the live late-arrival arm's cache-miss path.
        executor, execution, _data_flow, _clock = _make_executor()
        _register(executor)
        execution.has_completed_group_for_node.return_value = True
        execution.has_released_group_for_node.return_value = False

        outcomes = executor.restore_from_journal(
            coordination_token=coordination_token,
            entries=(RowUnionRestoreEntry(_make_token(token_id="tok_late", branch_name="branch_a"), "variant_union", "state-late", 90.0),),
        )

        assert len(outcomes) == 1
        assert outcomes[0].failure_reason == "row_union_group_failed"
        assert executor._pending == {}

    def test_restored_entry_at_loss_closed_key_fails_once_with_branch_loss_reason(self, coordination_token: CoordinationToken) -> None:
        # A loss-closed key satisfies BOTH the closed-key classification and
        # the durable-loss point read; the restored entry must fail exactly
        # once, with the loss reason.
        executor, execution, data_flow, _clock = _make_executor()
        _register(executor)
        execution.has_completed_group_for_node.return_value = True
        execution.has_released_group_for_node.return_value = False
        execution.has_group_loss.return_value = True

        outcomes = executor.restore_from_journal(
            coordination_token=coordination_token,
            entries=(RowUnionRestoreEntry(_make_token(token_id="tok_late", branch_name="branch_a"), "variant_union", "state-late", 90.0),),
        )

        assert len(outcomes) == 1
        assert outcomes[0].failure_reason == "row_union_branch_lost"
        data_flow.record_token_outcome_leader.assert_called_once()

    def test_closed_key_failure_leaves_sibling_open_key_pending(self, coordination_token: CoordinationToken) -> None:
        # Closure is a per-key classification: a residual at a closed key must
        # not disturb a genuinely-open group restored in the same call.
        executor, execution, _data_flow, _clock = _make_executor()
        _register(executor)
        # Both tokens share branch_name="branch_a" — WS4 Task 12: only a
        # distinct fork_group_id keeps them as independent groups now that
        # grouping no longer keys on row_id (arch-M1).
        execution.has_completed_group_for_node.side_effect = lambda *, run_id, node_id, group_id: group_id == "fg-1"
        execution.has_released_group_for_node.return_value = True
        residual = _make_token(row_id="row_1", token_id="tok_late", branch_name="branch_a", fork_group_id="fg-1")
        open_hold = _make_token(row_id="row_2", token_id="tok_open", branch_name="branch_a", fork_group_id="fg-2")

        outcomes = executor.restore_from_journal(
            coordination_token=coordination_token,
            entries=(
                RowUnionRestoreEntry(residual, "variant_union", "state-late", 90.0),
                RowUnionRestoreEntry(open_hold, "variant_union", "state-open", 91.0),
            ),
        )

        assert [outcome.failure_reason for outcome in outcomes] == ["late_arrival_after_release"]
        assert outcomes[0].consumed_tokens == (residual,)
        assert ("variant_union", "fg-2") in executor._pending


class TestOutcomeInvariants:
    def test_held_with_released_tokens_rejected(self) -> None:
        with pytest.raises(OrchestrationInvariantError):
            RowUnionOutcome(held=True, released_tokens=(_make_token(),))

    def test_released_and_failure_mutually_exclusive(self) -> None:
        with pytest.raises(OrchestrationInvariantError):
            RowUnionOutcome(held=False, released_tokens=(_make_token(),), failure_reason="boom")

    def test_registered_names_listed(self) -> None:
        executor, _execution, _data_flow, _clock = _make_executor()
        _register(executor)
        assert executor.get_registered_names() == ["variant_union"]
