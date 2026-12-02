"""Unit tests for WorkItem cursor objects and factory helpers."""

from __future__ import annotations

import pytest

from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.types import CoalesceName, CollectorName, NodeID, RowUnionName
from elspeth.engine.dag_navigator import DAGNavigator
from elspeth.engine.work_items import WorkItem, WorkItemFactory
from elspeth.testing import make_token_info


def test_work_item_boundary_is_outside_dag_navigator() -> None:
    assert WorkItem.__module__ == "elspeth.engine.work_items"
    assert WorkItemFactory.__module__ == "elspeth.engine.work_items"
    assert not hasattr(DAGNavigator, "create_work_item")
    assert not hasattr(DAGNavigator, "create_continuation_work_item")


def test_factory_rejects_mismatched_coalesce_name_and_node_id() -> None:
    alpha_node = NodeID("coalesce::alpha")
    beta_node = NodeID("coalesce::beta")
    navigator = DAGNavigator(
        node_to_plugin={},
        node_to_next={alpha_node: None, beta_node: None},
        coalesce_node_ids={CoalesceName("alpha"): alpha_node, CoalesceName("beta"): beta_node},
        structural_node_ids=frozenset({alpha_node, beta_node}),
        coalesce_name_by_node_id={alpha_node: CoalesceName("alpha"), beta_node: CoalesceName("beta")},
        coalesce_on_success_map={},
        sink_names=frozenset(),
    )

    with pytest.raises(OrchestrationInvariantError, match="coalesce metadata mismatch"):
        WorkItemFactory(navigator).create(
            token=make_token_info(data={"value": 1}),
            current_node_id=beta_node,
            coalesce_name=CoalesceName("alpha"),
            coalesce_node_id=beta_node,
        )


def test_row_union_metadata_must_be_supplied_as_a_pair() -> None:
    with pytest.raises(OrchestrationInvariantError, match="row_union fields must be both set or both None"):
        WorkItem(
            token=make_token_info(data={"value": 1}),
            current_node_id=NodeID("row_union::merge"),
            row_union_name=RowUnionName("merge"),
        )


def test_work_item_cannot_target_two_barrier_kinds() -> None:
    with pytest.raises(OrchestrationInvariantError, match="cannot target more than one barrier kind"):
        WorkItem(
            token=make_token_info(data={"value": 1}),
            current_node_id=NodeID("coalesce::merge"),
            coalesce_node_id=NodeID("coalesce::merge"),
            coalesce_name=CoalesceName("merge"),
            row_union_node_id=NodeID("row_union::merge"),
            row_union_name=RowUnionName("merge"),
        )


def test_work_item_cannot_target_collector_and_coalesce_together() -> None:
    """WS4 Task 6: collector_name joins the mutual-exclusion count alongside
    coalesce/row_union — it has no node_id companion (see the WorkItem
    docstring), so this is the collector-specific pin that
    test_work_item_cannot_target_two_barrier_kinds (coalesce+row_union)
    doesn't cover."""
    with pytest.raises(OrchestrationInvariantError, match="cannot target more than one barrier kind"):
        WorkItem(
            token=make_token_info(data={"value": 1}),
            current_node_id=NodeID("coalesce::merge"),
            coalesce_node_id=NodeID("coalesce::merge"),
            coalesce_name=CoalesceName("merge"),
            collector_name=CollectorName("stitch"),
        )


def test_work_item_collector_name_alone_is_a_legal_bound_cursor() -> None:
    """The bare-name shape (no collector_node_id companion) is legal on its
    own — only the multi-kind combination is refused."""
    item = WorkItem(
        token=make_token_info(data={"value": 1}),
        current_node_id=NodeID("stitch"),
        collector_name=CollectorName("stitch"),
    )
    assert item.collector_name == CollectorName("stitch")
    assert item.coalesce_name is None
    assert item.row_union_name is None


def test_factory_resolves_coalesce_name_from_node_id() -> None:
    node_id = NodeID("coalesce::merge")
    navigator = DAGNavigator(
        node_to_plugin={},
        node_to_next={node_id: None},
        coalesce_node_ids={CoalesceName("merge"): node_id},
        structural_node_ids=frozenset({node_id}),
        coalesce_name_by_node_id={node_id: CoalesceName("merge")},
        coalesce_on_success_map={},
        sink_names=frozenset(),
    )

    item = WorkItemFactory(navigator).create(
        token=make_token_info(data={"value": 1}),
        current_node_id=node_id,
        coalesce_node_id=node_id,
    )

    assert item.coalesce_name == CoalesceName("merge")


def test_factory_accepts_matching_coalesce_name_and_node_id() -> None:
    node_id = NodeID("coalesce::merge")
    navigator = DAGNavigator(
        node_to_plugin={},
        node_to_next={node_id: None},
        coalesce_node_ids={CoalesceName("merge"): node_id},
        structural_node_ids=frozenset({node_id}),
        coalesce_name_by_node_id={node_id: CoalesceName("merge")},
        coalesce_on_success_map={},
        sink_names=frozenset(),
    )

    item = WorkItemFactory(navigator).create(
        token=make_token_info(data={"value": 1}),
        current_node_id=node_id,
        coalesce_name=CoalesceName("merge"),
        coalesce_node_id=node_id,
    )

    assert item.coalesce_node_id == node_id


def test_factory_passes_collector_name_through_without_resolving_a_node_id() -> None:
    """Unlike coalesce/row_union, collector carries no node-id companion and
    no navigator resolver call — see the WorkItem docstring's WS4 Task 6
    note for why."""
    node_id = NodeID("stitch")
    navigator = DAGNavigator(
        node_to_plugin={},
        node_to_next={node_id: None},
        coalesce_node_ids={},
        structural_node_ids=frozenset({node_id}),
        coalesce_name_by_node_id={},
        coalesce_on_success_map={},
        sink_names=frozenset(),
    )

    item = WorkItemFactory(navigator).create(
        token=make_token_info(data={"value": 1}),
        current_node_id=node_id,
        collector_name=CollectorName("stitch"),
    )

    assert item.collector_name == CollectorName("stitch")
    assert item.coalesce_name is None
    assert item.row_union_name is None
