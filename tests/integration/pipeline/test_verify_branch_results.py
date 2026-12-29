"""Durable row and branch identities cross page boundaries on both database engines."""

from dataclasses import replace

import pytest

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import NodeStateStatus, NodeType, RoutingMode
from elspeth.contracts.errors import AuditIntegrityError, VerificationMismatchError
from elspeth.core.landscape import LandscapeDB, step_verification
from elspeth.core.landscape.data_flow.tokens import _TokenEnvelope
from tests.fixtures.base_classes import create_observed_contract
from tests.fixtures.landscape import claim_test_work_item, make_recorder_with_run, register_test_node
from tests.fixtures.stores import MockPayloadStore


def check_branch_results(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(step_verification, "_PAGE", 1)
    for run_id in ("original", "same", "swapped", "diverted", "rerouted"):
        run = make_recorder_with_run(db=db, run_id=run_id, source_node_id="input")
        leader = run.coordination_token
        for kind in (NodeType.TRANSFORM, NodeType.GATE, NodeType.COLLECTOR, NodeType.AGGREGATION, NodeType.COALESCE):
            register_test_node(run.data_flow, run_id, kind.value, node_type=kind)
        row, parent = run.data_flow.create_row_with_token(
            "input", 0, {"x": 1}, source_row_index=0, ingest_sequence=0, coordination_token=leader
        )
        state = run.execution.record_completed_node_state(parent.token_id, "gate", 1, {}, {"x": 1}, 1.0, coordination_token=leader)
        mode = RoutingMode.DIVERT if run_id == "rerouted" else RoutingMode.MOVE
        edge = run.data_flow.register_edge("gate", "transform", "next", mode, coordination_token=leader)
        run.execution.record_routing_event(state.state_id, edge.edge_id, mode, member_token=leader.membership)
        children, _ = run.data_flow.fork_token(
            TokenRef(token_id=parent.token_id, run_id=run_id),
            row.row_id,
            ["left", "right"],
            step_in_pipeline=1,
            member_token=leader.membership,
            work_item=claim_test_work_item(run.factory, member_token=leader.membership, token_id=parent.token_id, node_id="input"),
        )
        for slot in (0, 1) if run_id == "original" else (1, 0):
            run.execution.record_completed_node_state(
                children[slot].token_id,
                "transform",
                2,
                {},
                {"x": 1 - slot if run_id == "swapped" else slot},
                1.0,
                coordination_token=leader,
            )
        register_test_node(run.data_flow, run_id, "reject")
        register_test_node(run.data_flow, run_id, "errors", node_type=NodeType.SINK)
        error_edge = run.data_flow.register_edge("reject", "errors", "bad", RoutingMode.DIVERT, coordination_token=leader)
        failure = run.execution.begin_node_state(children[0].token_id, "reject", 3, {}, member_token=leader.membership)
        if run_id == "diverted":
            run.execution.record_routing_event(failure.state_id, error_edge.edge_id, RoutingMode.DIVERT, member_token=leader.membership)
        run.execution.complete_node_state(
            failure.state_id, NodeStateStatus.FAILED, duration_ms=1.0, error={"reason": "bad_row"}, member_token=leader.membership
        )
    run.query.verify_deterministic_results(source_run_id="original", current_run_id="same")
    with pytest.raises(VerificationMismatchError, match=r": 2 differences\..*transform.*row 0.*member /0"):
        run.query.verify_deterministic_results(source_run_id="original", current_run_id="swapped")
    with pytest.raises(VerificationMismatchError, match=r": 1 difference\..*gate.*row 0"):
        run.query.verify_deterministic_results(source_run_id="original", current_run_id="rerouted")
    with pytest.raises(VerificationMismatchError, match=r": 1 difference\..*reject.*row 0"):
        run.query.verify_deterministic_results(source_run_id="original", current_run_id="diverted")


def test_verify_branch_results(monkeypatch: pytest.MonkeyPatch) -> None:
    with LandscapeDB.in_memory() as db:
        check_branch_results(db, monkeypatch)


def check_wide_expansion(db: LandscapeDB, width: int) -> None:
    for run_id in ("live-wide", "verify-wide"):
        run = make_recorder_with_run(db=db, run_id=run_id, source_node_id="input")
        leader = run.coordination_token
        register_test_node(run.data_flow, run_id, "next")
        row, parent = run.data_flow.create_row_with_token("input", 0, {}, source_row_index=0, ingest_sequence=0, coordination_token=leader)
        children, _ = run.data_flow.expand_token(
            TokenRef(token_id=parent.token_id, run_id=run_id),
            row.row_id,
            [{"x": i} for i in range(width)],
            member_token=leader.membership,
            output_contract=create_observed_contract({"x": 0}),
            step_in_pipeline=1,
        )
        for slot, child in enumerate(children):
            changed = run_id == "verify-wide" and slot in (2, 10)
            run.execution.record_completed_node_state(
                child.token_id, "next", 2, {}, {"x": -slot if changed else slot}, 1.0, coordination_token=leader
            )
    with pytest.raises(VerificationMismatchError, match=r": 2 differences\. First at step 2 .*member /2\."):
        run.query.verify_deterministic_results(source_run_id="live-wide", current_run_id="verify-wide")


def test_first_member_in_numeric_order() -> None:
    with LandscapeDB.in_memory() as db:
        check_wide_expansion(db, 12)


def test_contract_only_change_and_purged_payload() -> None:
    store = MockPayloadStore()
    data = {"x": 1}
    contract = create_observed_contract(data)
    left = store.store(_TokenEnvelope.encode(data, contract).content)
    right = store.store(_TokenEnvelope.encode(data, replace(contract, locked=False)).content)
    assert left != right
    identity = (1, "source", 1, 3, "join", "/0", 0)
    pair = (identity, ("first", left), ("second", right))
    differences = step_verification._Differences()
    step_verification._resolve(store, ("live", "verify"), [pair], differences)
    differences.report()
    assert store.delete(left)
    with pytest.raises(AuditIntegrityError, match=r"Cannot verify deterministic step results.*unavailable or purged"):
        step_verification._resolve(store, ("live", "verify"), [pair], differences)
