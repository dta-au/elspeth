"""Real follower membership and corresponding leased work on a runnable graph."""

from pathlib import Path

from elspeth.contracts.coordination import WorkerMembershipToken, mint_worker_id
from elspeth.contracts.enums import NodeType
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.canonical import stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import make_factory, register_test_node
from tests.fixtures.run_payload_admission import _RUN, active_run_payload


def _writers(db: LandscapeDB, tmp_path: Path) -> tuple[RunPayloadStore, RunPayloadStore, WorkerMembershipToken]:
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("step", node_type=NodeType.TRANSFORM, plugin_name="identity")
    graph.add_edge("source", "step", label="continue")
    plan = PayloadDependencyPlan.from_graph(graph)
    leader = active_run_payload(db, tmp_path / "payload", _RUN, dependencies=plan)
    member = RunCoordinationRepository(db.engine).admit_follower(
        run_id=_RUN, worker_id=mint_worker_id(_RUN), config_hash=stable_hash({}), window_seconds=300, payload_binding=leader.binding
    )
    return leader, member_payload_store(db, binding=leader.binding, member_token=member, dependencies=plan), member


def _claimed_item(leader: RunPayloadStore, member: WorkerMembershipToken) -> TokenWorkItem:
    token = leader.authority.token
    assert token is not None and token.run_id == member.run_id
    factory = make_factory(leader.db, payload_store=leader)
    register_test_node(factory.data_flow, member.run_id, "source", node_type=NodeType.SOURCE, plugin_name="csv")
    register_test_node(factory.data_flow, member.run_id, "step", plugin_name="identity")
    data = {"value": 1}
    row, child = factory.data_flow.create_row_with_token(
        "source", 0, data, row_id="row", token_id="token", source_row_index=0, ingest_sequence=0, coordination_token=token
    )
    payload = PipelineRow(data, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    follower = member_payload_store(leader.db, binding=leader.binding, member_token=member, dependencies=leader.dependencies)
    scheduler = make_factory(leader.db, payload_store=follower).scheduler
    return scheduler.enqueue_ready_claimed(
        member_token=member,
        token_id=child.token_id,
        row_id=row.row_id,
        node_id="step",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=scheduler.serialize_row_payload(payload),
        lease_owner=member.worker_id,
        lease_seconds=300,
    )
