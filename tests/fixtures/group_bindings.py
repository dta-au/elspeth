"""Bindings for fixtures that construct a barrier without an ExecutionGraph."""

from elspeth.contracts.enums import FrameKind
from elspeth.contracts.types import NodeID
from elspeth.core.dag.group_bindings import CloserKind, GroupBinding
from elspeth.engine.coalesce_executor import CoalesceExecutor


def registered_coalesce_binding(executor: CoalesceExecutor, closer_name: str, *, fork_gate: str) -> GroupBinding:
    """Use the same roster, policy and closer node registered on the test executor."""
    settings = executor._settings[closer_name]
    return GroupBinding(
        kind=FrameKind.FORK,
        opener_node_id=NodeID(f"gate::{fork_gate}"),
        opener_name=fork_gate,
        closer_node_id=executor._node_ids[closer_name],
        closer_name=closer_name,
        closer_kind=CloserKind.COALESCE,
        policy=settings.policy,
        member_roster=tuple(settings.branches),
    )


def collector_binding(*, opener_node_id: NodeID, closer_node_id: NodeID, closer_name: str, policy: str) -> GroupBinding:
    """Declare a scoped collector whose EXPAND roster is minted at runtime."""
    return GroupBinding(
        kind=FrameKind.EXPAND,
        opener_node_id=opener_node_id,
        opener_name=str(opener_node_id),
        closer_node_id=closer_node_id,
        closer_name=closer_name,
        closer_kind=CloserKind.COLLECTOR,
        policy=policy,
        member_roster=(),
    )
