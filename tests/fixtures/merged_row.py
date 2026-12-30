"""Record a fork and its merge through the same Landscape writers as a run."""

from elspeth.contracts.audit import Token, TokenRef
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.landscape.factory import RecorderFactory
from tests.fixtures.landscape import claim_test_work_item, leader_coordination_token


def fork_for_merge(factory: RecorderFactory, root: Token) -> list[Token]:
    member = leader_coordination_token(factory, root.run_id).membership
    claim = claim_test_work_item(factory, member_token=member, token_id=root.token_id, node_id=None)
    children, _ = factory.data_flow.fork_token(
        parent_ref=TokenRef(token_id=root.token_id, run_id=root.run_id),
        row_id=root.row_id,
        branches=["path_a", "path_b"],
        member_token=member,
        work_item=claim,
    )
    factory.scheduler.mark_terminal(member_token=member, work_item_id=claim.work_item_id, expected_lease_owner=member.worker_id)
    return children


def record_merge(factory: RecorderFactory, parents: list[Token], payload: PipelineRow, *, node_id: str = "merge") -> Token:
    return factory.data_flow.coalesce_tokens(
        parent_refs=[TokenRef(token_id=parent.token_id, run_id=parent.run_id) for parent in parents],
        row_id=parents[0].row_id,
        merged_payload=payload.to_dict(),
        merged_contract=payload.contract,
        step_in_pipeline=1,
        coalesce_node_id=node_id,
        coordination_token=leader_coordination_token(factory, parents[0].run_id),
    )
