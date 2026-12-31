"""Verify a successful collector verdict whose scheduler release is still owed."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import and_, select

from elspeth.contracts.audit import NodeStateCompleted, NodeStateFailed
from elspeth.contracts.engine import CommittedCollectorChild, CommittedCollectorResidual, validated_quarantine_metadata
from elspeth.contracts.enums import FrameKind, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError
from elspeth.contracts.hashing import canonical_json_loads, is_lower_sha256_hex
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.index_use import checked_only
from elspeth.core.landscape._database_ops import ReadSnapshot
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.collector_success import collector_flush_summary, collector_quarantine_error, collector_quarantine_hash
from elspeth.core.landscape.lineage_frames import load_lineage_frame
from elspeth.core.landscape.model_loaders import NodeStateLoader, TokenOutcomeLoader
from elspeth.core.landscape.scheduler.group_losses import (
    group_loss_has_frame,
    group_member_loss_scope,
    is_own_group_frame,
    validated_member_loss_reasons,
)
from elspeth.core.landscape.scheduler.payload_codec import deserialize_row_payload
from elspeth.core.landscape.scheduler.work_items import item_from_mapping, parse_collector_barrier_key
from elspeth.core.landscape.schema import (
    collector_group_failures_table,
    group_losses_table,
    group_records_table,
    node_states_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)


@dataclass(frozen=True, slots=True)
class _Release:
    opener: str
    row_id: str
    roster_size: int
    release_id: str
    representative: str
    output_count: int


def _read_collector_release(snapshot: ReadSnapshot, run_id: str, group_id: str) -> _Release:
    group = group_records_table.c
    released = group_records_table.alias("released")
    token, failure = tokens_table.c, collector_group_failures_table.c
    rows = snapshot.select_all(
        select(
            group.opener_token_id,
            token.row_id,
            group.member_count,
            released.c.group_id,
            released.c.opener_token_id.label("representative"),
            released.c.member_count.label("output_count"),
        )
        .join_from(group_records_table, released, and_(released.c.run_id == group.run_id, released.c.closes_group_id == group.group_id))
        .join(tokens_table, and_(token.run_id == group.run_id, token.token_id == group.opener_token_id))
        .where(
            group.run_id == run_id,
            group.group_id == group_id,
            group.kind == FrameKind.EXPAND.value,
            group.closes_group_id.is_(None),
            released.c.kind == FrameKind.EXPAND.value,
            ~select(1).where(failure.run_id == run_id, failure.group_id == group_id).exists(),
        )
    )
    if len(rows) != 1:
        raise AuditIntegrityError(f"Collector group {group_id!r} requires exactly one successful release")
    row = rows[0]
    if type(row.member_count) is not int or row.member_count <= 0 or type(row.output_count) is not int or row.output_count < 0:
        raise AuditIntegrityError(f"Invalid collector membership counts for {group_id!r}")
    return _Release(row.opener_token_id, row.row_id, row.member_count, row.group_id, row.representative, row.output_count)


def _ordered_arrivals(
    snapshot: ReadSnapshot, run_id: str, name: str, group_id: str, release: _Release, items: Sequence[TokenWorkItem]
) -> tuple[tuple[TokenWorkItem, ...], tuple[LineageFrame, ...]]:
    """Order current carriers by the expansion's original member keys, omitting losses."""
    if not items or items[0].barrier_key is None or parse_collector_barrier_key(items[0].barrier_key) != (name, group_id):
        raise AuditIntegrityError(f"Missing or misaddressed collector holds for {group_id!r}")
    work, frames, tokens = token_work_items_table.c, token_lineage_frames_table.c, tokens_table.c
    held = snapshot.select_all(
        select(token_work_items_table)
        .join(tokens_table, and_(tokens.run_id == work.run_id, tokens.token_id == work.token_id))
        .where(
            work.run_id == run_id,
            work.barrier_key == items[0].barrier_key,
            work.status == TokenWorkStatus.BLOCKED.value,
            tokens.row_id == release.row_id,
        )
    )
    supplied = {item.token_id: item for item in items}
    if (
        len(supplied) != len(items)
        or len(held) != len(items)
        or supplied != {row.token_id: item_from_mapping(row._mapping) for row in held}
    ):
        raise AuditIntegrityError(f"Collector group {group_id!r} has incomplete or divergent BLOCKED membership")

    parents = token_parents_table.c
    roster = snapshot.select_all(
        select(parents.token_id, parents.ordinal)
        .join_from(
            token_parents_table, token_lineage_frames_table, and_(frames.run_id == parents.run_id, frames.token_id == parents.token_id)
        )
        .where(
            parents.run_id == run_id,
            parents.parent_token_id == release.opener,
            frames.group_id == group_id,
            frames.kind == FrameKind.EXPAND.value,
            frames.member_key == parents.token_id,
        )
        .order_by(parents.ordinal)
    )
    if len(roster) != release.roster_size or any(row.ordinal != i for i, row in enumerate(roster)):
        raise AuditIntegrityError(f"Invalid collector expansion ordinals for {group_id!r}")
    losses = validated_member_loss_reasons(
        snapshot.select_all(
            select(group_losses_table, group_loss_has_frame(kind=FrameKind.EXPAND).label("has_frame")).where(
                group_member_loss_scope(run_id=run_id, closer_name=name, group_id=group_id)
            )
        )
    )
    arrivals: dict[str, TokenWorkItem] = {}
    bases: set[tuple[LineageFrame, ...]] = set()
    for chunk in bind_budget_chunks(sorted(supplied)):
        carriers = snapshot.select_all(
            select(frames.token_id, frames.depth, frames.member_key).where(
                frames.run_id == run_id,
                frames.token_id.in_(chunk),
                frames.kind == FrameKind.EXPAND.value,
                frames.group_id == group_id,
                is_own_group_frame(token_lineage_frames_table),
            )
        )
        for carrier in carriers:
            item = supplied[carrier.token_id]
            key, depth = carrier.member_key, carrier.depth
            if (
                item.collector_name != name
                or item.row_id != release.row_id
                or item.barrier_adopted_epoch is None
                or item.barrier_blocked_at is None
                or key in arrivals
                or key in losses
                or type(depth) is not int
                or not 0 <= depth < len(item.lineage_path)
                or item.lineage_path[depth] != LineageFrame(kind=FrameKind.EXPAND, group_id=group_id, member_key=key)
            ):
                raise AuditIntegrityError(f"Collector group {group_id!r} has an inconsistent arrival")
            arrivals[key] = item
            bases.add(item.lineage_path[:depth])
    if (
        len(bases) != 1
        or len(arrivals) != len(items)
        or {item.token_id for item in arrivals.values()} != supplied.keys()
        or arrivals.keys() | losses.keys() != {row.token_id for row in roster}
    ):
        raise AuditIntegrityError(f"Collector group {group_id!r} has an inconsistent roster or enclosing lineage")
    return tuple(arrivals[row.token_id] for row in roster if row.token_id in arrivals), bases.pop()


def _quarantine_positions(reason_json: str | None, name: str, size: int) -> set[int]:
    if reason_json is None:
        return set()
    reason = canonical_json_loads(reason_json)
    if type(reason) is not dict or "action" not in reason or type(reason["action"]) is not str or canonical_json(reason) != reason_json:
        raise AuditIntegrityError(f"Invalid collector success metadata at {name!r}")
    if "metadata" not in reason:
        return set()
    return validated_quarantine_metadata(reason["metadata"], buffered_token_count=size, aggregation_name=name)


def _member_evidence(
    snapshot: ReadSnapshot, run_id: str, node: str, name: str, group_id: str, release: _Release, ordered: Sequence[TokenWorkItem]
) -> tuple[NodeStateCompleted, frozenset[str], frozenset[str]]:
    states, outcomes = node_states_table.c, token_outcomes_table.c
    loader = NodeStateLoader()
    flushes = snapshot.select_all(
        select(node_states_table)
        .where(states.run_id == run_id, states.node_id == node, states.token_id == release.opener)
        .order_by(states.attempt)
    )
    attempts = [loader.load(row) for row in flushes]
    if not attempts:
        raise AuditIntegrityError(f"Collector group {group_id!r} lacks its flush state")
    flush = attempts[-1]
    if not isinstance(flush, NodeStateCompleted) or any(isinstance(a, NodeStateCompleted) for a in attempts[:-1]):
        raise AuditIntegrityError(f"Collector group {group_id!r} lacks a unique successful final flush")
    batch = [deserialize_row_payload(item.row_payload_json).to_dict() for item in ordered]
    if flush.input_hash != stable_hash({"batch_rows": batch}):
        raise AuditIntegrityError(f"Collector group {group_id!r} has divergent flush input")
    excluded = _quarantine_positions(flush.success_reason_json, name, len(batch))
    if next((item.token_id for i, item in enumerate(ordered) if i not in excluded), None) != release.representative:
        raise AuditIntegrityError(f"Collector group {group_id!r} lacks its first surviving representative")
    positions = {item.token_id: i for i, item in enumerate(ordered)}
    quarantined = frozenset(ordered[i].token_id for i in excluded)
    checked: set[str] = set()
    decided: set[str] = set()
    terminal_loader = TokenOutcomeLoader()
    for chunk in bind_budget_chunks(sorted(positions)):
        for row in snapshot.select_all(
            select(node_states_table).where(checked_only(states.run_id == run_id), states.node_id == node, states.token_id.in_(chunk))
        ):
            hold = loader.load(row)
            token_id = hold.token_id
            if (
                not isinstance(hold, (NodeStateCompleted, NodeStateFailed))
                or token_id in checked
                or hold.step_index != flush.step_index
                or hold.duration_ms != flush.duration_ms
                or hold.context_after_json is not None
                or hold.input_hash != stable_hash(batch[positions[token_id]])
            ):
                raise AuditIntegrityError(f"Invalid collector hold for token {token_id!r}")
            checked.add(token_id)
            if token_id in quarantined:
                error = collector_quarantine_error(group_id, positions[token_id])
                if (
                    not isinstance(hold, NodeStateFailed)
                    or hold.error_json != canonical_json(error.to_dict())
                    or hold.output_hash is not None
                ):
                    raise AuditIntegrityError(f"Invalid collector quarantine for token {token_id!r}")
            elif not isinstance(hold, NodeStateCompleted) or hold.output_hash != stable_hash({}) or hold.success_reason_json is not None:
                raise AuditIntegrityError(f"Invalid collector survivor for token {token_id!r}")
        for row in snapshot.select_all(select(token_outcomes_table).where(outcomes.run_id == run_id, outcomes.token_id.in_(chunk))):
            terminal = terminal_loader.load(row)
            token_id = terminal.token_id
            expected: tuple[TerminalOutcome, TerminalPath, str | None]
            if token_id in quarantined:
                expected = (
                    TerminalOutcome.FAILURE,
                    TerminalPath.QUARANTINED_AT_SOURCE,
                    collector_quarantine_hash(group_id, positions[token_id]),
                )
            else:
                expected = (TerminalOutcome.SUCCESS, TerminalPath.COALESCED, None)
            if (
                token_id in decided
                or not terminal.completed
                or terminal.sink_name is not None
                or terminal.batch_id is not None
                or terminal.context_json is not None
                or (terminal.outcome, terminal.path, terminal.error_hash) != expected
            ):
                raise AuditIntegrityError(f"Conflicting collector terminal for token {token_id!r}")
            decided.add(token_id)
    if checked != positions.keys() or not quarantined <= decided:
        raise AuditIntegrityError(f"Missing collector hold or quarantine terminal for {group_id!r}")
    return flush, quarantined, frozenset(decided - quarantined)


def _children(
    snapshot: ReadSnapshot, run_id: str, release: _Release, base: tuple[LineageFrame, ...], step: int
) -> tuple[CommittedCollectorChild, ...]:
    """Reconstruct the strict pop and fresh EXPAND frame, including the empty release."""
    edge, token = token_parents_table.c, tokens_table.c
    other = token_parents_table.alias("other_parent")
    work, outcomes = token_work_items_table.c, token_outcomes_table.c
    rows = snapshot.select_all(
        select(
            edge.token_id,
            edge.ordinal,
            token.row_id,
            token.step_in_pipeline,
            token.join_group_id,
            token.token_data_ref,
            select(1)
            .where(other.c.run_id == run_id, other.c.token_id == edge.token_id, other.c.parent_token_id != release.representative)
            .exists()
            .label("extra_parent"),
            select(1).where(work.run_id == run_id, work.token_id == edge.token_id).exists().label("published"),
            select(1).where(outcomes.run_id == run_id, outcomes.token_id == edge.token_id).exists().label("decided"),
        )
        .join_from(token_parents_table, tokens_table, and_(token.run_id == edge.run_id, token.token_id == edge.token_id))
        .where(edge.run_id == run_id, edge.parent_token_id == release.representative)
        .order_by(edge.ordinal)
    )
    frames = token_lineage_frames_table.c
    minted = snapshot.select_all(select(frames.token_id).where(frames.run_id == run_id, frames.group_id == release.release_id))
    child_ids = {row.token_id for row in rows}
    if (
        len(rows) != release.output_count
        or len(child_ids) != len(rows)
        or len(minted) != len(rows)
        or child_ids != {row.token_id for row in minted}
    ):
        raise AuditIntegrityError(f"Collector release {release.release_id!r} has divergent child membership")
    paths: dict[str, list[LineageFrame]] = {token_id: [] for token_id in child_ids}
    for chunk in bind_budget_chunks(sorted(child_ids)):
        for frame_row in snapshot.select_all(
            select(token_lineage_frames_table)
            .where(frames.run_id == run_id, frames.token_id.in_(chunk))
            .order_by(frames.token_id, frames.depth)
        ):
            depth, frame = load_lineage_frame(frame_row, run_id=run_id)
            path = paths[frame_row.token_id]
            if depth != len(path):
                raise AuditIntegrityError(f"Non-contiguous collector child lineage for {frame_row.token_id!r}")
            path.append(frame)
    children: list[CommittedCollectorChild] = []
    for ordinal, row in enumerate(rows):
        expected = (*base, LineageFrame(kind=FrameKind.EXPAND, group_id=release.release_id, member_key=row.token_id))
        if (
            row.ordinal != ordinal
            or row.row_id != release.row_id
            or row.step_in_pipeline != step
            or row.join_group_id is not None
            or row.extra_parent
            or row.published
            or row.decided
            or not is_lower_sha256_hex(row.token_data_ref)
            or tuple(paths[row.token_id]) != expected
        ):
            raise AuditIntegrityError(f"Collector release {release.release_id!r} has inconsistent child {ordinal}")
        children.append(CommittedCollectorChild(row.token_id, row.token_data_ref, expected))
    return tuple(children)


def read_collector_residual(
    snapshot: ReadSnapshot,
    *,
    run_id: str,
    collector_node_id: str,
    collector_name: str,
    group_id: str,
    items: Sequence[TokenWorkItem],
) -> CommittedCollectorResidual:
    """Validate the release using the same snapshot for every arm and every chunk."""
    try:
        release = _read_collector_release(snapshot, run_id, group_id)
        ordered, base = _ordered_arrivals(snapshot, run_id, collector_name, group_id, release, items)
        flush, quarantined, settled = _member_evidence(snapshot, run_id, collector_node_id, collector_name, group_id, release, ordered)
        children = _children(snapshot, run_id, release, base, flush.step_index)
        outputs = [(child.token_id, child.token_data_ref) for child in children]
        if flush.output_hash != stable_hash(collector_flush_summary(len(ordered), outputs)):
            raise AuditIntegrityError(f"Collector group {group_id!r} has divergent flush output or child order")
    except (ValueError, TypeError, OrchestrationInvariantError) as exc:
        raise AuditIntegrityError(f"Invalid collector release evidence for {collector_name!r}/{group_id!r}") from exc
    return CommittedCollectorResidual(
        collector_node_id=collector_node_id,
        collector_name=collector_name,
        group_id=group_id,
        row_id=release.row_id,
        member_token_ids=tuple(item.token_id for item in ordered),
        quarantined_token_ids=quarantined,
        already_terminal=settled,
        children=children,
    )
