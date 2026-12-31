"""Atomic collector success evidence, written on the release mint's connection."""

from __future__ import annotations

import json
from collections.abc import Sequence
from hashlib import sha256
from typing import TYPE_CHECKING, TypedDict

from sqlalchemy import select

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.engine import CollectorSuccessVerdict, validated_quarantine_metadata
from elspeth.contracts.enums import FrameKind, NodeStateStatus, NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, ExecutionError
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.index_use import checked_only
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.model_loaders import TokenOutcomeLoader
from elspeth.core.landscape.schema import (
    group_records_table,
    node_states_table,
    nodes_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_parents_table,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection

    from elspeth.core.landscape.data_flow.outcomes import TokenOutcomeRepository
    from elspeth.core.landscape.execution.node_states import NodeStateRepository


def collector_quarantine_error(group_id: str, index: int) -> ExecutionError:
    return ExecutionError(
        exception=f"quarantined_in_group:{group_id}:{index}",
        exception_type="CollectorMemberQuarantine",
        phase="collector_flush",
    )


def collector_quarantine_hash(group_id: str, index: int) -> str:
    """Match the engine's error hash for this always nonempty message."""
    return sha256(collector_quarantine_error(group_id, index).exception.encode()).hexdigest()[:16]


def open_collector_holds(conn: Connection, *, run_id: str, node_id: str, group_id: str, any_collector: bool = False) -> set[str]:
    """Include carriers omitted from the survivor list, including nested releases."""
    frames = token_lineage_frames_table.c
    states = node_states_table.c
    at_node = states.node_id == node_id
    if any_collector:
        # A bare recorder call cannot establish the owner from a verdict.
        # With a verdict, scope the check to the named node. A nested
        # closer may have an abandoned OPEN flush on an earlier attempt.
        nodes = nodes_table.c
        collectors = select(nodes.node_id).where(nodes.run_id == run_id, nodes.node_type == NodeType.COLLECTOR)
        at_node = at_node | states.node_id.in_(collectors)
    carriers = select(frames.token_id).where(frames.run_id == run_id, frames.group_id == group_id)
    return set(
        conn.scalars(
            select(states.state_id).where(
                checked_only(states.run_id == run_id),
                at_node,
                states.status == NodeStateStatus.OPEN,
                states.token_id.in_(carriers),
            )
        )
    )


def checked_arrival_refs(verdict: CollectorSuccessVerdict, survivors: Sequence[TokenRef], *, node_id: str) -> tuple[TokenRef, ...]:
    refs = tuple(arrival.ref for arrival in verdict.arrivals)
    if len({ref.token_id for ref in refs} | {verdict.opener_token_id}) != len(refs) + 1:
        raise AuditIntegrityError("collect_tokens: duplicate collector token identity")
    if len({arrival.state_id for arrival in verdict.arrivals} | {verdict.flush_state_id}) != len(refs) + 1:
        raise AuditIntegrityError("collect_tokens: duplicate collector state identity")
    if tuple(a.ref for a in verdict.arrivals if a.quarantine_hash is None) != tuple(survivors):
        raise AuditIntegrityError("collect_tokens: representative or ordered surviving roster disagrees with the verdict")
    reason = json.loads(verdict.metadata.success_reason_json) if verdict.metadata.success_reason_json is not None else {}
    quarantined = (
        validated_quarantine_metadata(reason["metadata"], buffered_token_count=len(refs), aggregation_name=node_id)
        if "metadata" in reason
        else set()
    )
    if quarantined != {index for index, arrival in enumerate(verdict.arrivals) if arrival.quarantine_hash is not None}:
        raise AuditIntegrityError("collect_tokens: quarantine dispositions disagree with the flush metadata")
    return refs


class CollectorFlushSummary(TypedDict):
    """Canonical output of the flush state, including the release order."""

    released_count: int
    member_count: int
    ordered_outputs: tuple[tuple[str, str], ...]


def collector_flush_summary(member_count: int, outputs: Sequence[tuple[str, str]]) -> CollectorFlushSummary:
    """Bind each child ID and payload reference in mint order, including an empty release."""
    return {"released_count": len(outputs), "member_count": member_count, "ordered_outputs": tuple(outputs)}


def _check_arrival_terminals(conn: Connection, verdict: CollectorSuccessVerdict, *, run_id: str, group_id: str, replay: bool) -> None:
    """Read under the arrival token locks, before publishing any release."""
    outcomes = token_outcomes_table.c
    expected: dict[str, str | None] = {}
    for index, arrival in enumerate(verdict.arrivals):
        if arrival.quarantine_hash is not None and arrival.quarantine_hash != collector_quarantine_hash(group_id, index):
            raise AuditIntegrityError(f"collect_tokens: collector quarantine hash disagrees with arrival {index} in group {group_id!r}")
        expected[arrival.ref.token_id] = arrival.quarantine_hash
    loader = TokenOutcomeLoader()
    for chunk in bind_budget_chunks(sorted(expected)):
        rows = conn.execute(select(token_outcomes_table).where(outcomes.run_id == run_id, outcomes.token_id.in_(chunk)))
        for row in rows:
            terminal = loader.load(row)
            # ABANDONED can never settle. Rule 6 forbids aggregations in
            # bound regions, so a collector arrival cannot be BUFFERED either.
            if not terminal.completed:
                raise AuditIntegrityError(f"collect_tokens: collector arrival {terminal.token_id!r} was {terminal.path.value}")
            if not replay:
                raise AuditIntegrityError(f"collect_tokens: collector arrival {terminal.token_id!r} already has a terminal outcome")
            error_hash = expected.pop(terminal.token_id)
            pair = (
                (TerminalOutcome.SUCCESS, TerminalPath.COALESCED)
                if error_hash is None
                else (TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
            )
            if (
                (terminal.outcome, terminal.path) != pair
                or terminal.error_hash != error_hash
                or terminal.sink_name is not None
                or terminal.batch_id is not None
                or terminal.context_json is not None
            ):
                raise AuditIntegrityError("collect_tokens: prior collector terminal disagrees with replay verdict")
    # Survivors settle after mint. Every quarantine committed with the release.
    if replay and any(error_hash is not None for error_hash in expected.values()):
        raise AuditIntegrityError("collect_tokens: missing collector quarantine terminal on replay")


def validate_collector_on(
    verdict: CollectorSuccessVerdict,
    conn: Connection,
    *,
    run_id: str,
    node_id: str,
    step: int | None,
    group_id: str,
    frame_depth: int,
    prior_outputs: Sequence[tuple[str, str]] | None,
) -> None:
    """After token locks, lock all hold and guard IDs together in global order."""
    replay = prior_outputs is not None
    _check_arrival_terminals(conn, verdict, run_id=run_id, group_id=group_id, replay=replay)
    groups = group_records_table.c
    group = conn.execute(
        select(groups.member_count).where(
            groups.run_id == run_id,
            groups.group_id == group_id,
            groups.kind == FrameKind.EXPAND,
            groups.opener_token_id == verdict.opener_token_id,
            groups.closes_group_id.is_(None),
        )
    ).one_or_none()
    if group is None:
        raise AuditIntegrityError("collect_tokens: flush guard does not belong to the expansion opener")
    # The strict pop established the depth. A nested release carrier
    # need not be the original child identified by this frame.
    keys = tuple(a.lineage_path[frame_depth].member_key for a in verdict.arrivals)
    parents = token_parents_table.c
    roster = conn.execute(
        select(parents.token_id, parents.ordinal)
        .where(parents.run_id == run_id, parents.parent_token_id == verdict.opener_token_id)
        .order_by(parents.ordinal)
    ).all()
    arrived = set(keys)
    if (
        len(roster) != group.member_count
        or any(row.ordinal != index for index, row in enumerate(roster))
        or tuple(row.token_id for row in roster if row.token_id in arrived) != keys
    ):
        raise AuditIntegrityError("collect_tokens: arrival order disagrees with expansion parent ordinals")

    holds = {arrival.state_id: index for index, arrival in enumerate(verdict.arrivals)}
    if open_collector_holds(conn, run_id=run_id, node_id=node_id, group_id=group_id) != (set() if replay else set(holds)):
        raise AuditIntegrityError("collect_tokens: live collector holds disagree with the proposed release")
    states = node_states_table.c
    for chunk in bind_budget_chunks(sorted([*holds, verdict.flush_state_id])):
        rows = conn.execute(
            select(node_states_table)
            .where(
                states.state_id.in_(chunk),
                checked_only(states.run_id == run_id),
                checked_only(states.node_id == node_id),
                states.step_index == step,
            )
            .order_by(states.state_id)
            .with_for_update()
        ).all()
        if len(rows) != len(chunk):
            raise AuditIntegrityError("collect_tokens: missing or misbound collector hold or flush state")
        for row in rows:
            flush = row.state_id == verdict.flush_state_id
            arrival = None if flush else verdict.arrivals[holds[row.state_id]]
            if row.token_id != (verdict.opener_token_id if arrival is None else arrival.ref.token_id):
                raise AuditIntegrityError("collect_tokens: state does not belong to the declared collector token")
            if prior_outputs is None:
                if row.status != NodeStateStatus.OPEN:
                    raise AuditIntegrityError("collect_tokens: collector state is not OPEN")
                continue

            quarantined = arrival is not None and arrival.quarantine_hash is not None
            error = collector_quarantine_error(group_id, holds[row.state_id]) if quarantined else None
            expected_hash = stable_hash(collector_flush_summary(len(verdict.arrivals), prior_outputs)) if flush else stable_hash({})
            if (
                row.status != (NodeStateStatus.FAILED if quarantined else NodeStateStatus.COMPLETED)
                or row.completed_at is None
                or row.duration_ms != verdict.duration_ms
                or row.output_hash != (None if quarantined else expected_hash)
                or row.error_json != (canonical_json(error.to_dict()) if error is not None else None)
                or row.success_reason_json != (verdict.metadata.success_reason_json if flush else None)
                or row.context_after_json != (verdict.metadata.context_after_json if flush else None)
            ):
                raise AuditIntegrityError("collect_tokens: prior collector state disagrees with replay verdict")


def complete_collector_on(
    verdict: CollectorSuccessVerdict,
    conn: Connection,
    *,
    run_id: str,
    group_id: str,
    outputs: Sequence[tuple[str, str]],
    node_states: NodeStateRepository,
    outcomes: TokenOutcomeRepository,
) -> None:
    """Complete the prelocked holds and quarantine terminals before the flush."""
    # The data_flow package also imports the token mint that calls this writer.
    from elspeth.core.landscape.data_flow.outcomes import TokenOutcomeWrite

    node_states.complete_node_states_completed_many(
        [(a.state_id, {}, verdict.duration_ms) for a in verdict.arrivals if a.quarantine_hash is None],
        conn=conn,
    )
    node_states.complete_node_states_failed_many(
        [
            (a.state_id, verdict.duration_ms, collector_quarantine_error(group_id, index))
            for index, a in enumerate(verdict.arrivals)
            if a.quarantine_hash is not None
        ],
        conn=conn,
    )
    outcomes.record_token_outcomes_on(
        conn,
        run_id=run_id,
        outcomes=tuple(
            TokenOutcomeWrite(
                ref=arrival.ref,
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.QUARANTINED_AT_SOURCE,
                error_hash=arrival.quarantine_hash,
            )
            for arrival in verdict.arrivals
            if arrival.quarantine_hash is not None
        ),
        dependencies_prelocked=True,
    )
    node_states.complete_node_state_on(
        verdict.flush_state_id,
        NodeStateStatus.COMPLETED,
        run_id=run_id,
        output_data=collector_flush_summary(len(verdict.arrivals), outputs),
        duration_ms=verdict.duration_ms,
        serialized_metadata=verdict.metadata,
        conn=conn,
    )
