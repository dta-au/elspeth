"""Continuation and journal keys follow the enclosing scope through releases."""

from unittest.mock import MagicMock, patch

import pytest

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.scheduler import GroupLossSpec
from elspeth.contracts.types import CoalesceName, CollectorName, NodeID
from elspeth.core.dag.group_bindings import CloserKind, GroupBinding
from elspeth.core.landscape.scheduler.work_items import collector_barrier_key
from elspeth.engine.coalesce_executor import CoalesceExecutor, CoalesceOutcome
from elspeth.engine.work_items import WorkItem
from elspeth.testing import make_contract, make_token_info
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import leader_coordination_token
from tests.unit.engine.test_processor import _make_factory, _make_processor, _persist_token_for_scheduler
from tests.unit.engine.test_processor_collector_wiring import TestNestedReleaseCursor as _NestedFixture
from tests.unit.engine.test_processor_collector_wiring import TestReleaseCursorWalk as _ReleaseFixture


@pytest.mark.parametrize("branch", ["path_a", "path_u", "consumer_path"])
@pytest.mark.parametrize("entry", ["completion", "intake", "loss"])
def test_innermost_bound_scope_wins(branch: str, entry: str) -> None:
    db, factory = _make_factory()
    try:
        processor = _NestedFixture()._processor(factory)
        outer = LineageFrame(kind=FrameKind.FORK, group_id="outer-fork", member_key=branch)
        merged = make_token_info(data={"v": 1}, lineage_path=(outer, _NestedFixture.OUTER_EXPAND))
        outcome = CoalesceOutcome(held=False, merged_token=merged, consumed_tokens=(), coalesce_name="merge", join_group_id="joined")
        captured: list[WorkItem] = []
        if entry == "completion":
            with (
                patch.object(processor, "_complete_coalesce_fire"),
                patch.object(processor, "drain_released_continuations", return_value=[]) as drain,
            ):
                processor.complete_coalesce_merge(
                    coalesce_name=CoalesceName("merge"),
                    consumed_tokens=(),
                    merged_token=merged,
                    join_group_id="joined",
                    coalesce_node_id=NodeID("coalesce::merge"),
                    ctx=make_context(),
                )
            drain.assert_called_once()
            captured.extend(drain.call_args.args[0])
        elif entry == "intake":
            _persist_token_for_scheduler(factory, merged)
            with patch.object(processor._scheduler, "complete_barrier", return_value=0):
                disposition = processor._barrier_intake._fire_coalesce_merge(CoalesceName("merge"), outcome, scope_row_id=merged.row_id)
            captured.extend(disposition.child_items)
        else:
            executor = MagicMock(spec=CoalesceExecutor)
            executor.notify_branch_lost.return_value = outcome
            binding = GroupBinding(
                kind=FrameKind.FORK,
                opener_node_id=NodeID("inner-fork"),
                opener_name="inner_fork",
                closer_node_id=NodeID("coalesce::merge"),
                closer_name="merge",
                closer_kind=CloserKind.COALESCE,
                policy="best_effort",
                member_roster=("left", "right"),
            )
            inner = LineageFrame(kind=FrameKind.FORK, group_id="inner-fork-group", member_key="right")
            # The notification is only ever reached with the member's loss already staged.
            processor._stage_group_loss(
                GroupLossSpec(
                    closer_name="merge", group_id=inner.group_id, member_key=inner.member_key, token_id=merged.token_id, reason="failed"
                )
            )
            with patch.object(processor, "_coalesce_executor", executor), patch.object(processor, "_complete_coalesce_fire"):
                processor._notify_coalesce_closer_of_loss(binding, inner, merged, "failed", captured)
        assert len(captured) == 1
        item = captured[0]
        assert item.join_group_id == "joined"
        assert item.published_by_barrier is (entry == "loss")
        assert (item.coalesce_name, item.row_union_name, item.collector_name) == (None, None, CollectorName("outer_stitch"))
    finally:
        db.close()


def test_nested_release_barrier_key_uses_outer_member_group() -> None:
    db, factory = _make_factory()
    try:
        fixture = _ReleaseFixture()
        registry = fixture._registry()
        row_id, root_id = fixture._seed_root(factory)
        [member], group_id = factory.data_flow.expand_token(
            member_token=leader_coordination_token(factory, "test-run").membership,
            parent_ref=TokenRef(token_id=root_id, run_id="test-run"),
            row_id=row_id,
            child_payloads=[{"page": 1}],
            output_contract=make_contract(),
        )
        registry.register_expand_group(group_id, opener_name="outer_explode")
        release = fixture._collect_release(factory, scope_parent_id=member.token_id, row_id=row_id)
        processor = _make_processor(factory, group_bindings=registry)
        item = WorkItem(token=release, current_node_id=NodeID("collector-outer"), collector_name=CollectorName("outer_stitch"))
        assert processor._barrier_key_for_blocked_item(item) == collector_barrier_key("outer_stitch", group_id)
        assert processor._enclosing_collector_cursor(release) == CollectorName("outer_stitch")
    finally:
        db.close()
