"""A committed inner merge retains the live continuation on takeover."""

from dataclasses import replace
from typing import Any

import pytest

from elspeth.contracts.audit import FIRST_NODE_ATTEMPT
from elspeth.contracts.enums import FrameKind, NodeType, RoutingMode, error_edge_label
from elspeth.contracts.error_hash import compute_error_hash
from elspeth.contracts.identity import LineageFrame, lineage_path_from_json
from elspeth.contracts.results import FailureInfo
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.types import CoalesceName, NodeID
from elspeth.core.config import CoalesceSettings
from elspeth.core.dag.group_bindings import GroupBindingRegistry
from elspeth.core.landscape.scheduler_repository import GroupLoss
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator.outcomes import flush_coalesce_pending, handle_coalesce_timeouts
from elspeth.engine.orchestrator.types import ExecutionCounters
from elspeth.engine.processor import BarrierJournalRestoreContext, RowProcessor
from elspeth.engine.work_items import WorkItem
from tests.fixtures.factories import make_context
from tests.fixtures.group_bindings import registered_coalesce_binding
from tests.fixtures.group_lineage import ensure_fork_group_record
from tests.fixtures.landscape import leader_coordination_token, register_test_node
from tests.fixtures.plugins import FailTransform
from tests.integration.pipeline.test_barrier_intake_dispositions import (
    _T0,
    COALESCE_NODE,
    MERGE,
    RUN_ID,
    _arrive_via_intake,
    _branch_token,
    _real_coalesce_executor,
    _usurp_seat,
    _work_item_row,
)
from tests.unit.engine.test_processor import _make_factory, _make_processor


@pytest.mark.parametrize("entry", ["arrival", "timeout", "eof"])
@pytest.mark.parametrize("via_transform", [False, True], ids=["direct", "via-transform"])
def test_nested_committed_merge_recovers_the_same_ready_cursor(monkeypatch: pytest.MonkeyPatch, entry: str, via_transform: bool) -> None:
    clock = MockClock(start=_T0)
    db, factory = _make_factory()
    outer, outer_node = CoalesceName("outer"), NodeID("coalesce::outer")
    frame = LineageFrame(kind=FrameKind.FORK, group_id="fg-outer", member_key="left")
    node_to_next: dict[NodeID, NodeID | None] = {COALESCE_NODE: outer_node}
    steps = {COALESCE_NODE: 2, outer_node: 3}
    plugins: dict[NodeID, FailTransform] = {}
    edges: dict[tuple[NodeID, str], str] = {}
    sinks: dict[str, str] = {}
    transform_node = NodeID("after-merge")
    if via_transform:
        transform = FailTransform("handled failure after inner merge", on_error="errors")
        register_test_node(factory.data_flow, RUN_ID, transform_node, plugin_name=transform.name)
        transform.node_id = transform_node
        sinks["errors"] = register_test_node(factory.data_flow, RUN_ID, "errors", node_type=NodeType.SINK, plugin_name="csv")
        label = error_edge_label(transform.name)
        edge = factory.data_flow.register_edge(
            transform_node, sinks["errors"], label, RoutingMode.DIVERT, coordination_token=leader_coordination_token(factory, RUN_ID)
        )
        edges[transform_node, label] = edge.edge_id
        plugins[transform_node] = transform
        node_to_next = {COALESCE_NODE: transform_node, transform_node: outer_node}
        steps = {COALESCE_NODE: 2, transform_node: 3, outer_node: 4}

    def processor(restore: BarrierJournalRestoreContext | None = None) -> RowProcessor:
        executor = _real_coalesce_executor(factory, clock, policy="require_all" if entry == "arrival" else "best_effort")
        executor.register_coalesce(
            CoalesceSettings(name=outer, branches=["left", "right"], policy="require_all", merge="union", on_success="out"),
            outer_node,
            output_schema=SchemaContract(mode="OBSERVED", fields=(), locked=False),
        )
        bindings = GroupBindingRegistry(
            bindings=(
                registered_coalesce_binding(executor, MERGE, fork_gate="inner_fork"),
                registered_coalesce_binding(executor, outer, fork_gate="outer_fork"),
            )
        )
        return _make_processor(
            factory,
            coalesce_executor=executor,
            coalesce_node_ids={MERGE: COALESCE_NODE, outer: outer_node},
            branch_to_coalesce=bindings.branch_to_coalesce(),
            group_bindings=bindings,
            node_to_next=node_to_next,
            node_to_plugin=plugins,
            node_step_map=steps,
            edge_map=edges,
            coalesce_on_success_map={outer: "out"},
            sink_names=frozenset({"out", *sinks}),
            sink_ids=sinks,
            clock=clock,
            barrier_restore=restore,
            stamp_blocked_rows_adopted=False,
        )

    live = processor()
    factory.data_flow.create_row_with_token(
        coordination_token=live._require_coordination_token(),
        source_node_id="source-0",
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        row_id="row-1",
        token_id="outer-opener",
        data={},
    )
    ensure_fork_group_record(factory, run_id=RUN_ID, group_id=frame.group_id, opener_token_id="outer-opener")
    continuations: list[WorkItem] = []

    def interrupt(*, merged_item: WorkItem, **kwargs: Any) -> None:
        continuations.append(merged_item)
        raise RuntimeError("interrupted before continuation")

    # The coordinator captures its completion callback during construction.
    with monkeypatch.context() as patch:
        patch.setattr(live._barrier_intake if entry == "arrival" else live, "_complete_coalesce_fire", interrupt)
        token = _branch_token("a")
        assert _arrive_via_intake(factory, live, replace(token, lineage_path=(frame, *token.lineage_path))) == []
        with pytest.raises(RuntimeError, match="interrupted before continuation"):
            if entry == "arrival":
                token = _branch_token("b")
                _arrive_via_intake(factory, live, replace(token, lineage_path=(frame, *token.lineage_path)), ingest_sequence=1)
            else:
                if entry == "timeout":
                    clock.advance(3600)
                sweep = handle_coalesce_timeouts if entry == "timeout" else flush_coalesce_pending
                assert live._coalesce_executor is not None
                sweep(
                    live._coalesce_executor,
                    {MERGE: COALESCE_NODE, outer: outer_node},
                    live,
                    make_context(coordination_token=live._require_coordination_token()),
                    ExecutionCounters(),
                    {},
                )
    (expected,) = continuations
    assert expected.current_node_id == COALESCE_NODE
    assert expected.coalesce_node_id == outer_node
    assert expected.coalesce_name == outer
    assert expected.join_group_id
    assert expected.token.lineage_path == (frame,)
    _usurp_seat(db)
    resumed = processor(BarrierJournalRestoreContext(resume_checkpoint_id="nested-takeover", barrier_scalars=None, batch_id_remap={}))

    row = _work_item_row(db, expected.token.token_id)
    assert row["status"] == TokenWorkStatus.READY.value
    assert lineage_path_from_json(row["lineage_path_json"]) == expected.token.lineage_path
    assert row["node_id"] == expected.current_node_id
    assert row["coalesce_name"] == expected.coalesce_name
    assert row["coalesce_node_id"] == expected.coalesce_node_id
    assert row["join_group_id"] == expected.join_group_id

    # This inner merge continues from the inner node, bound to the outer closer.
    # Only a lease still carrying processing work can deliver the outer sibling.
    loss = GroupLoss("loss-right", RUN_ID, outer, frame.group_id, "right", "right-token", "group_failed", "leader", clock.now_utc(), None)
    scheduler = factory.scheduler
    pending = scheduler.group_losses.has_pending_coalesce_sibling
    assert pending(loss, node_id=outer_node)
    assert not pending(replace(loss, member_key="left"), node_id=outer_node)
    assert not pending(replace(loss, group_id="other"), node_id=outer_node)
    authority = resumed._require_coordination_token()
    leased = scheduler.claim_ready(member_token=authority.membership, lease_owner=authority.worker_id, lease_seconds=30)
    assert leased is not None and leased.token_id == expected.token.token_id
    assert leased.status is TokenWorkStatus.LEASED
    assert leased.node_id == COALESCE_NODE and leased.coalesce_node_id == outer_node
    recovered = resumed._work_codec.work_item_from_scheduler(leased)
    assert recovered.current_node_id == expected.current_node_id
    assert recovered.coalesce_node_id == outer_node and recovered.coalesce_name == outer
    assert recovered.join_group_id == expected.join_group_id
    assert recovered.token.lineage_path == expected.token.lineage_path
    assert scheduler.serialize_row_payload(recovered.token.row_data) == scheduler.serialize_row_payload(expected.token.row_data)
    assert pending(loss, node_id=outer_node)
    next_node = resumed._nav.resolve_next_node(COALESCE_NODE)
    if not via_transform:
        assert next_node == outer_node
        return
    assert next_node == transform_node
    transform = plugins[transform_node]
    # Process the next transform on the recovered claim so the error sink has
    # the failed node visit, recorded verdict and DIVERT it must prove on claim.
    ctx = make_context(
        run_id=RUN_ID,
        token=recovered.token,
        landscape=factory.plugin_audit_writer(),
        coordination_token=authority,
        member_token=authority.membership,
        work_item=leased,
    )
    transform.on_start(ctx)
    result, failed, destination = resumed._transform_executor.execute_transform(transform, recovered.token, ctx, attempt=FIRST_NODE_ATTEMPT)
    assert destination == "errors"
    assert result.recorded_reason is not None and result.pending_decision is not None
    error = FailureInfo.from_recorded(result.recorded_reason)
    scheduler.mark_pending_sink(
        member_token=authority.membership,
        expected_lease_owner=authority.worker_id,
        work_item_id=leased.work_item_id,
        row_payload_json=scheduler.serialize_row_payload(failed.row_data),
        sink_name=destination,
        outcome="failure",
        path="on_error_routed",
        error_hash=compute_error_hash(error.message, exception_type=error.exception_type),
        error_message=error.message,
        pending_decision=result.pending_decision,
    )
    sink_lease = scheduler.claim_pending_sink(
        coordination_token=authority,
        lease_owner=authority.worker_id,
        lease_seconds=30,
        sink_ids=sinks,
        edge_ids=edges,
    )
    assert sink_lease is not None and sink_lease.status is TokenWorkStatus.LEASED
    assert sink_lease.token_id == leased.token_id
    assert sink_lease.coalesce_node_id == outer_node
    assert sink_lease.pending_decision == result.pending_decision
    assert not pending(loss, node_id=outer_node)
