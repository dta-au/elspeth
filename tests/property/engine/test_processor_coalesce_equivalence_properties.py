"""Property tests for coalesce trigger semantics in RowProcessor.

Verifies the node-based trigger (`current_node_id == coalesce_node_id`) is
equivalent to legacy step-based triggering for reachable states.
"""

from __future__ import annotations

from dataclasses import dataclass

from hypothesis import given, settings
from hypothesis import strategies as st

from elspeth.contracts import NodeType, TokenInfo
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.types import CoalesceName, NodeID
from elspeth.core.dag.group_bindings import CloserKind, GroupBinding, GroupBindingRegistry
from elspeth.engine.processor import DAGTraversalContext, RowProcessor
from elspeth.engine.spans import SpanFactory
from elspeth.testing import make_row
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db


@st.composite
def _reachable_step_states(draw: st.DrawFn) -> tuple[int, int, int]:
    """Generate ``step_count, coalesce_step, current_step`` in reachable order."""
    step_count = draw(st.integers(min_value=1, max_value=10))
    coalesce_step = draw(st.integers(min_value=1, max_value=step_count))
    current_step = draw(st.integers(min_value=1, max_value=coalesce_step))
    return step_count, coalesce_step, current_step


def _make_processor(
    *,
    step_count: int,
    coalesce_name: CoalesceName | None,
    coalesce_node_id: NodeID | None,
    coalesce_executor: _CoalesceExecutorFake | None,
) -> tuple[RowProcessor, _CoalesceExecutorFake]:
    """Construct a minimal processor with deterministic step/node mappings."""
    db = make_landscape_db()
    factory = make_factory(db)
    run_id = "test-run"
    source_node_id = NodeID("source-0")

    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    coordination_token = leader_token_for(db, run_id)
    factory.data_flow.register_node(
        coordination_token=coordination_token,
        plugin_name="test-source",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id=source_node_id,
        schema_config=SchemaConfig.from_dict({"mode": "observed"}),
    )

    node_ids = [NodeID(f"node-{i}") for i in range(1, step_count + 1)]
    node_step_map = {source_node_id: 0}
    for idx, node_id in enumerate(node_ids, start=1):
        node_step_map[node_id] = idx

    node_to_next = {node_id: (node_ids[i + 1] if i + 1 < len(node_ids) else None) for i, node_id in enumerate(node_ids)}

    traversal = DAGTraversalContext(
        node_step_map=node_step_map,
        node_to_plugin={},
        node_to_next=node_to_next,
        coalesce_node_map={coalesce_name: coalesce_node_id} if coalesce_name is not None and coalesce_node_id is not None else {},
    )

    bindings: tuple[GroupBinding, ...] = ()
    if coalesce_name is not None and coalesce_node_id is not None:
        bindings = (
            GroupBinding(
                kind=FrameKind.FORK,
                opener_node_id=NodeID("gate::branch_fork"),
                opener_name="branch_fork",
                closer_node_id=coalesce_node_id,
                closer_name=coalesce_name,
                closer_kind=CloserKind.COALESCE,
                policy="require_all",
                member_roster=("path_a", "path_b"),
            ),
        )
    processor = RowProcessor(
        execution=factory.execution,
        data_flow=factory.data_flow,
        span_factory=SpanFactory(),
        run_id=run_id,
        source_node_id=source_node_id,
        source_on_success="default",
        traversal=traversal,
        group_bindings=GroupBindingRegistry(bindings=bindings),
        coalesce_executor=coalesce_executor,
        scheduler=factory.scheduler,
        coordination_token=coordination_token,
        check_coordination_latch=None,
        stop_cause=None,
    )

    return processor, coalesce_executor if coalesce_executor is not None else _CoalesceExecutorFake()


@dataclass(frozen=True, slots=True)
class _BarrierAcceptResult:
    held: bool
    merged_token: None


class _AcceptRecorder:
    def __init__(self) -> None:
        self.call_count = 0
        self.return_value = _BarrierAcceptResult(held=True, merged_token=None)

    def __call__(self, *args, **kwargs) -> _BarrierAcceptResult:
        self.call_count += 1
        return self.return_value

    def assert_not_called(self) -> None:
        assert self.call_count == 0


class _CoalesceExecutorFake:
    def __init__(self) -> None:
        self.accept = _AcceptRecorder()


class TestCoalesceTriggerEquivalence:
    """Compare old step-based predicate vs new node-based predicate."""

    @given(
        step_state=_reachable_step_states(),
        has_executor=st.booleans(),
        has_branch=st.booleans(),
        has_coalesce_name=st.booleans(),
    )
    @settings(max_examples=250, deadline=None)
    def test_maybe_coalesce_matches_legacy_step_semantics_for_reachable_states(
        self,
        step_state: tuple[int, int, int],
        has_executor: bool,
        has_branch: bool,
        has_coalesce_name: bool,
    ) -> None:
        """For reachable states (current_step <= coalesce_step), predicates match."""
        step_count, coalesce_step, current_step = step_state

        coalesce_name = CoalesceName("merge") if has_coalesce_name else None
        coalesce_node_id = NodeID(f"node-{coalesce_step}") if has_coalesce_name else None
        current_node_id = NodeID(f"node-{current_step}")

        executor = _CoalesceExecutorFake()
        processor, coalesce_executor = _make_processor(
            step_count=step_count,
            coalesce_name=coalesce_name,
            coalesce_node_id=coalesce_node_id,
            coalesce_executor=executor if has_executor else None,
        )

        lineage_path: tuple[LineageFrame, ...] = ()
        if has_branch:
            lineage_path = (LineageFrame(kind=FrameKind.FORK, group_id="fork-1", member_key="path_a"),)
        token = TokenInfo(
            row_id="row-1",
            token_id="token-1",
            row_data=make_row({"v": 1}),
            lineage_path=lineage_path,
        )

        handled, result = processor._maybe_coalesce_token(
            token,
            current_node_id=current_node_id,
            coalesce_node_id=coalesce_node_id,
            coalesce_name=coalesce_name,
        )

        legacy_should_handle = has_executor and has_branch and has_coalesce_name and current_step >= coalesce_step
        # ADR-030 §B (slice 5): a follower (no executor) arriving at the
        # coalesce node is ALSO handled — it gets (True, None) → mark_blocked
        # so the leader's intake adopts the arrival. The old predicate required
        # has_executor; the new predicate does NOT gate on has_executor for the
        # "at coalesce node" case (only for "before coalesce node" the executor
        # check is irrelevant because current_step < coalesce_step returns early).
        node_should_handle_with_executor = has_executor and has_branch and has_coalesce_name and current_step == coalesce_step
        node_should_handle_without_executor = (not has_executor) and has_branch and has_coalesce_name and current_step == coalesce_step
        node_should_handle = node_should_handle_with_executor or node_should_handle_without_executor
        # Legacy (step-based) predicate is only compatible with the executor arm.
        assert legacy_should_handle == node_should_handle_with_executor
        assert handled is node_should_handle

        # Slice 3 re-pin (ADR-030 §E.2): acceptance is journal-first — the
        # in-claim accept is gone for every arm. A handled token records its
        # arrival for the drain, leader and follower alike (elspeth-5887fb7928
        # AC-R4): the drain persists the BLOCKED row's barrier_key and held row
        # from it, and the leader's next intake consumes it.
        coalesce_executor.accept.assert_not_called()
        assert result is None
        if node_should_handle:
            hold = processor._live_barrier_holds["token-1"]
            assert hold.barrier_key == "merge"
            assert hold.token is token
        else:
            assert "token-1" not in processor._live_barrier_holds
