"""One table of lineage shapes, asked of every function that resolves a continuation's barrier.

A released or merged token continues to the nearest barrier that still binds
it: an enclosing scope's collector, or a fork branch's coalesce or row union,
whichever frame is nearer. Each resolver below must give the table's answer
for every shape, so a resolver that stops at the first frame, or reads the
fork frame past a nearer scope, fails a named row.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from elspeth.contracts.enums import FrameKind
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.types import BranchName, CoalesceName, CollectorName, NodeID, RowUnionName
from elspeth.core.dag.group_bindings import CloserKind, GroupBinding, GroupBindingRegistry
from elspeth.engine.processor import RowProcessor
from elspeth.testing import make_token_info
from tests.unit.engine.test_processor import _make_factory, _make_processor

_MERGE = CoalesceName("merge")
_UNION = RowUnionName("union")
_STITCH = CollectorName("outer_stitch")
_COMPLETED = CoalesceName("just_completed")

# Frames the fixture's processor knows: branch path_a feeds coalesce "merge", branch
# path_u feeds row union "union", branch consumer_path feeds an ordinary consumer, and
# expansion group g-outer is bound to collector "outer_stitch".
_A = LineageFrame(kind=FrameKind.FORK, group_id="fg-a", member_key="path_a")
_U = LineageFrame(kind=FrameKind.FORK, group_id="fg-u", member_key="path_u")
_CONSUMER = LineageFrame(kind=FrameKind.FORK, group_id="fg-c", member_key="consumer_path")
_SCOPE = LineageFrame(kind=FrameKind.EXPAND, group_id="g-outer", member_key="m")

_NONE = (None, None, None)

# name -> (lineage outermost first, nearest bound barrier as (coalesce, row union, collector))
_SHAPES: dict[str, tuple[tuple[LineageFrame, ...], tuple[CoalesceName | None, RowUnionName | None, CollectorName | None]]] = {
    "nearer-collector-than-coalesce": ((_A, _SCOPE), (None, None, _STITCH)),
    "nearer-collector-than-union": ((_U, _SCOPE), (None, None, _STITCH)),
    "collector-inside-unbound-fork": ((_CONSUMER, _SCOPE), (None, None, _STITCH)),
    "nearer-coalesce-than-collector": ((_SCOPE, _A), (_MERGE, None, None)),
    "nearer-union-than-collector": ((_SCOPE, _U), (None, _UNION, None)),
    "unbound-fork-inside-collector": ((_SCOPE, _CONSUMER), (None, None, _STITCH)),
    "unbound-fork-inside-collector-inside-coalesce": ((_A, _SCOPE, _CONSUMER), (None, None, _STITCH)),
    "unbound-fork-inside-coalesce": ((_A, _CONSUMER), (_MERGE, None, None)),
    "unbound-fork-with-no-barrier": ((_CONSUMER,), _NONE),
    "no-frame": ((), _NONE),
    "outer-coalesce": ((_A,), (_MERGE, None, None)),
    "outer-collector": ((_SCOPE,), (None, None, _STITCH)),
    "two-unbound-forks-inside-collector": ((_SCOPE, _CONSUMER, _CONSUMER), (None, None, _STITCH)),
    "unbound-fork-outside-a-union": ((_CONSUMER, _U), (None, _UNION, None)),
}


def _processor() -> RowProcessor:
    """Collector "inner_stitch" releases into a later node; the frames above are what its tokens carry."""
    _db, factory = _make_factory()
    registry = GroupBindingRegistry(
        bindings=(
            GroupBinding(
                kind=FrameKind.EXPAND,
                opener_node_id=NodeID("outer-explode"),
                opener_name="outer_explode",
                closer_node_id=NodeID("collector-outer"),
                closer_name="outer_stitch",
                closer_kind=CloserKind.COLLECTOR,
                policy="require_all",
                member_roster=(),
            ),
        )
    )
    registry.register_expand_group("g-outer", opener_name="outer_explode")
    inner, after_inner = NodeID("collector-inner"), NodeID("after-inner")
    processor = _make_processor(
        factory,
        branch_to_coalesce={BranchName("path_a"): _MERGE},
        branch_to_row_union={BranchName("path_u"): _UNION},
        coalesce_node_ids={_MERGE: NodeID("coalesce::merge")},
        row_union_node_ids={_UNION: NodeID("row_union::union")},
        collector_node_ids={CollectorName("inner_stitch"): inner},
        node_step_map={NodeID("source-0"): 0, inner: 1, after_inner: 2},
        node_to_next={NodeID("source-0"): inner, inner: after_inner, after_inner: None},
        group_bindings=registry,
    )
    # The frames model ordinary groups that no test mints; none is a release group.
    processor._token_manager.is_release_group = Mock(return_value=False)
    return processor


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_the_release_cursor_names_the_nearest_bound_barrier(shape: str) -> None:
    lineage, expected = _SHAPES[shape]

    assert _processor()._released_collector_cursor(make_token_info(data={}, lineage_path=lineage)) == expected


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_the_merge_cursor_names_the_nearest_bound_barrier(shape: str) -> None:
    """With no bound frame left, a merge keeps the name of the coalesce it just completed only when
    no fork frame remains: that name carries a terminal coalesce's sink, and an unbound fork's
    branch continues through its own consumer instead."""
    lineage, expected = _SHAPES[shape]
    if expected == _NONE:
        expected = (None, None, None) if lineage else (_COMPLETED, None, None)

    assert _processor()._merged_continuation_cursor(make_token_info(data={}, lineage_path=lineage), _COMPLETED) == expected


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_a_collector_release_continues_to_the_nearest_bound_barrier(shape: str) -> None:
    lineage, expected = _SHAPES[shape]
    processor = _processor()
    token = make_token_info(data={}, lineage_path=lineage)

    release = processor.route_collector_release(collector_name=CollectorName("inner_stitch"), released_tokens=(token,))

    assert [(item.coalesce_name, item.row_union_name, item.collector_name) for item in release.items] == [expected]


# A row union's release reads only the token's own frame. The shapes below need the walk
# to continue past an unbound fork to the scope beyond it. The graph builder refuses a row
# union inside a scope and a fork inside a row union's branch, so no built pipeline has them.
_UNION_RELEASE_STOPS_AT_THE_OWN_FRAME = frozenset(
    {"unbound-fork-inside-collector", "unbound-fork-inside-collector-inside-coalesce", "two-unbound-forks-inside-collector"}
)


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_a_row_union_release_owes_the_enclosing_collector(shape: str) -> None:
    lineage, expected = _SHAPES[shape]
    seen = _processor()._enclosing_collector_cursor(make_token_info(data={}, lineage_path=lineage))

    if shape in _UNION_RELEASE_STOPS_AT_THE_OWN_FRAME:
        assert (seen, expected[2]) == (None, _STITCH)
    else:
        assert seen == expected[2]
