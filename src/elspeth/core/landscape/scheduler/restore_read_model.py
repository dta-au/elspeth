"""Barrier restore read models over token outcomes.

These queries encode ADR-030 crash-window semantics for journal restore. They
live with scheduler/barrier recovery rather than the generic token-outcome
writer so the persistence layer does not own restore policy.

**Group-collector-node-resolution family (META-22)**: :meth:`BarrierRestoreReadModel.resolve_group_collector_node`
is the durable derivation of "which node(s) has this group completed at" —
a SET, not a single value, since a nested outer group's frame is carried by
every descendant token at any depth (I-6), so it can legitimately show
completions at more than one node once inner scopes have also completed.
Journal restore and EXPAND binding re-derivation use
:meth:`BarrierRestoreReadModel.collector_member_completions` to isolate
evidence that can contradict this group's configured owner.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Protocol, TypeGuard

from sqlalchemy import String, and_, case, column, false, func, literal, or_, select, true, values
from sqlalchemy.sql import ColumnElement, FromClause, Select, Subquery
from sqlalchemy.sql.selectable import Exists

from elspeth.contracts import (
    AggregationMemberAction,
    AggregationResultMember,
    CommittedAggregationChild,
    CommittedAggregationOutputReceipt,
    CommittedAggregationResidual,
    CommittedCoalesceResidual,
    NodeStateStatus,
    RecordedAggregationFailure,
    RoutingMode,
    TokenOutcome,
)
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coalesce_enums import MergeStrategy
from elspeth.contracts.engine import CommittedCollectorResidual
from elspeth.contracts.enums import (
    BatchStatus,
    CollectorGroupFailureReason,
    FrameKind,
    GroupSettlementReason,
    OutputMode,
    TerminalOutcome,
    TerminalPath,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.identity import LineageFrame, innermost_own_frame, pop_fork_frame
from elspeth.contracts.scheduler import GROUP_FAILED_REASON, CollectorGroupAwaitingVerdict, TokenWorkItem, TokenWorkStatus
from elspeth.core.index_use import checked_only
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape.batch_lineage import batch_retry_lineage_ids, recorded_failure_verdict_condition
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.collector_group_failure_holds import RecordedCollectorGroupFailureHold, parse_collector_group_failure_hold
from elspeth.core.landscape.data_flow.serialization import decode_recorded_json
from elspeth.core.landscape.lineage_frames import load_lineage_frame, load_member_keys
from elspeth.core.landscape.model_loaders import TokenOutcomeLoader
from elspeth.core.landscape.scheduler.collector_residual import read_collector_residual
from elspeth.core.landscape.scheduler.group_losses import (
    assert_group_loss_has_frame,
    group_loss_has_frame,
    group_member_candidates,
    group_member_loss_query,
    group_member_witness_query,
    is_own_group_frame,
    validated_member_loss_reasons,
)
from elspeth.core.landscape.scheduler.pending_transform import check_divert_reason
from elspeth.core.landscape.schema import (
    aggregation_result_members_table,
    aggregation_result_outputs_table,
    aggregation_results_table,
    batch_members_table,
    batches_table,
    coalesce_effect_members_table,
    coalesce_effects_table,
    collector_group_failures_table,
    empty_group_clause,
    group_losses_table,
    group_records_table,
    node_states_table,
    nodes_table,
    routing_events_table,
    runs_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
    transform_errors_table,
)
from elspeth.core.payload_ledger.uses import require_coalesce_hashes

_TOKEN_ID_CHUNK_SIZE = 500
_FAILURE_CANDIDATE_PAGE_SIZE = 1000


def _branch_names(value: object) -> TypeGuard[list[str]]:
    return type(value) is list and all(type(branch) is str and branch for branch in value)


def _recorded_coalesce_group_verdict(error_json: str) -> tuple[str, tuple[str, ...]] | None:
    """Distinguish a failed group from a cleanup or late-member hold in the journal."""
    error = decode_recorded_json(error_json)
    if "type" in error:
        if (
            error.keys() != {"exception", "type", "phase"}
            or error["phase"] != "coalesce_merge_cleanup"
            or not all(type(error[key]) is str and error[key] for key in ("exception", "type"))
        ):
            raise ValueError("invalid merge cleanup evidence")
        return None

    required = {"failure_reason", "expected_branches", "branches_arrived", "merge_policy", "member_disposition"}
    if not required <= error.keys() <= required | {"timeout_ms", "select_branch"}:
        raise ValueError("invalid coalesce failure fields")
    reason = error["failure_reason"]
    expected = error["expected_branches"]
    arrived = error["branches_arrived"]
    if type(reason) is not str or not reason or not _branch_names(expected) or not expected or not _branch_names(arrived):
        raise ValueError("invalid cause or branch roster")
    if len(set(expected)) != len(expected) or len(set(arrived)) != len(arrived) or not set(arrived) <= set(expected):
        raise ValueError("invalid branch roster")
    policy = error["merge_policy"]
    if type(policy) is not str:
        raise ValueError("invalid coalesce merge policy")
    strategy = MergeStrategy(policy)
    disposition = error["member_disposition"]
    if reason in (GroupSettlementReason.LATE_ARRIVAL_AFTER_MERGE, GroupSettlementReason.SCOPE_GROUP_FAILED):
        if arrived or disposition != reason or error.keys() != required:
            raise ValueError("invalid late member evidence")
        return None
    if not arrived or disposition != GroupSettlementReason.SCOPE_GROUP_FAILED:
        raise ValueError("invalid failed group evidence")
    if "timeout_ms" in error and (type(error["timeout_ms"]) is not int or error["timeout_ms"] < 0):
        raise ValueError("invalid coalesce timeout")
    if "select_branch" in error and (strategy != MergeStrategy.SELECT or error["select_branch"] not in expected):
        raise ValueError("invalid coalesce select branch")
    return reason, tuple(arrived)


@dataclass(frozen=True, slots=True)
class GroupRecordRow:
    """One durable group roster-authority row (spec §4.3)."""

    run_id: str
    group_id: str
    kind: str
    opener_token_id: str
    member_count: int
    # META-38's written release fact: non-NULL only for a collector RELEASE
    # group, whose "opener" is a group member, never a declared scope opener.
    closes_group_id: str | None


@dataclass(frozen=True, slots=True)
class CollectorAdoptionHistory:
    """Collector-scoped facts that prevent a holdless arrival from replaying as new.

    Group facts that a nested collector can also produce for an enclosing
    group are keyed ``(collector node_id, group_id)``: an inner collector's
    members carry the outer group's frame, so a completion there is not the
    outer group settling at the outer collector. ``released_group_ids`` names
    the group the release closed (``group_records.closes_group_id``), which
    only that group's own collector writes, so it needs no node key.
    ``adopted_loss_groups`` is keyed the way the loss ledger is,
    ``(collector name, group_id)`` (``group_losses.closer_name`` holds the
    collector's name, not its node id), and names each group with at least
    one member loss a leader already adopted (``adopted_epoch`` set).
    """

    state_token_ids: frozenset[str]
    settled_groups: frozenset[tuple[str, str]]
    released_group_ids: frozenset[str]
    failed_groups: frozenset[tuple[str, str]]
    terminal_token_ids: frozenset[str]
    adopted_loss_groups: frozenset[tuple[str, str]]


def collector_scoped_completion_conflict(
    *,
    durable_node_ids: frozenset[str],
    config_node_id: str,
) -> frozenset[str] | None:
    """Check membership in the group's own collector completions (META-35).

    A pending group can have no completed member holds. Once there is
    evidence, the configured node must be among those returned by
    :meth:`BarrierRestoreReadModel.collector_member_completions`.
    """
    if durable_node_ids and config_node_id not in durable_node_ids:
        return durable_node_ids
    return None


def _completed_group_pairs(run_id: str, node_ids: frozenset[str]) -> Select[tuple[str, str]]:
    """Enumerate every frame of each completed token at the requested nodes."""
    states = node_states_table.c
    frames = token_lineage_frames_table.c
    # Here and in _carrier_states, keep run equality as a residual test so
    # SQLite probes by token, not by a run prefix. Without statistics the
    # planner otherwise breaks that tie by index creation order.
    return (
        select(states.node_id, frames.group_id)
        .join_from(
            node_states_table,
            token_lineage_frames_table,
            and_(states.token_id == frames.token_id, (states.run_id == frames.run_id).is_(True)),
        )
        .where(states.run_id == run_id, states.node_id.in_(node_ids), states.completed_at.is_not(None))
        .distinct()
    )


def _group_carriers(run_id: str, group_ids: Sequence[str]) -> Subquery:
    """The distinct carrier tokens of the requested groups."""
    frames = token_lineage_frames_table.c
    return (
        select(frames.run_id, frames.token_id, frames.group_id)
        .where(frames.run_id == run_id, frames.group_id.in_(group_ids))
        .distinct()
        .subquery()
    )


def _carrier_states(carriers: Subquery) -> ColumnElement[bool]:
    """Join a carrier to its node states by token and run."""
    states = node_states_table.c
    return and_(states.token_id == carriers.c.token_id, (states.run_id == carriers.c.run_id).is_(True))


def _completions_for_groups(run_id: str, group_ids: Sequence[str]) -> Select[tuple[str, str]]:
    """Start from the distinct carriers of the requested groups, then look up their states."""
    carriers = _group_carriers(run_id, group_ids)
    return (
        select(node_states_table.c.node_id, carriers.c.group_id)
        .join_from(carriers, node_states_table, _carrier_states(carriers))
        .where(node_states_table.c.completed_at.is_not(None))
        .distinct()
    )


def _settled_tokens(run_id: str, node_id: str, group_id: str | ColumnElement[str], *, released_only: bool = False) -> Select[tuple[str]]:
    """Probe a single node by carrier token, stopping at the first qualifying attempt."""
    frames = token_lineage_frames_table.c
    states = node_states_table.c
    completion = select(states.state_id).where(
        states.token_id == frames.token_id,
        states.run_id == frames.run_id,
        states.node_id == node_id,
        states.completed_at.is_not(None),
    )
    if released_only:
        completion = completion.where(states.status == NodeStateStatus.COMPLETED.value)
    return select(frames.token_id).where(
        frames.run_id == run_id,
        frames.group_id == group_id,
        completion.correlate(token_lineage_frames_table).exists(),
    )


class _ReleaseGroupLookup(Protocol):
    def __call__(self, *, run_id: str, group_id: str) -> bool: ...


class BarrierRestoreReadModel:
    """Read-only audit queries used by barrier journal restore."""

    def __init__(
        self,
        ops: DatabaseOps,
        *,
        dialect_name: str,
        token_outcome_loader: TokenOutcomeLoader,
        is_release_group: _ReleaseGroupLookup,
    ) -> None:
        self._ops = ops
        self._dialect_name = dialect_name
        self._token_outcome_loader = token_outcome_loader
        self._is_release_group = is_release_group

    def _load_lineage_paths(self, run_id: str, token_ids: Sequence[str]) -> dict[str, tuple[LineageFrame, ...]]:
        """Batch-load lineage paths from token_lineage_frames (outermost first)."""
        ordered_token_ids = tuple(dict.fromkeys(token_ids))
        paths: dict[str, list[tuple[int, LineageFrame]]] = {token_id: [] for token_id in ordered_token_ids}
        for offset in range(0, len(ordered_token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = ordered_token_ids[offset : offset + _TOKEN_ID_CHUNK_SIZE]
            rows = self._ops.execute_fetchall(
                select(
                    token_lineage_frames_table.c.token_id,
                    token_lineage_frames_table.c.depth,
                    token_lineage_frames_table.c.kind,
                    token_lineage_frames_table.c.group_id,
                    token_lineage_frames_table.c.member_key,
                )
                .where(token_lineage_frames_table.c.run_id == run_id)
                .where(token_lineage_frames_table.c.token_id.in_(chunk))
            )
            for row in rows:
                paths[row.token_id].append(load_lineage_frame(row, run_id=run_id))
        result: dict[str, tuple[LineageFrame, ...]] = {}
        for token_id, entries in paths.items():
            entries.sort(key=lambda entry: entry[0])
            depths = [depth for depth, _frame in entries]
            if depths != list(range(len(depths))):
                raise AuditIntegrityError(f"token_lineage_frames for token {token_id!r} (run {run_id!r}) has non-dense depths {depths}")
            result[token_id] = tuple(frame for _depth, frame in entries)
        return result

    def verify_lineage_journal_consistency(self, run_id: str, items: Sequence[TokenWorkItem]) -> None:
        """Codec-vs-table bidirectional check (spec §4.3): each journal row's
        decoded lineage_path must equal the token's token_lineage_frames rows
        exactly (both directions — a frames row absent from the codec path
        and a codec frame absent from the table are BOTH AuditIntegrityError).

        One divergence is sanctioned (ruling 27, as in
        ``RowTokenRepository._assert_parent_lineage``): a row_union releases
        the original token with its FORK frame popped, and the frames table
        keeps the mint path, so a token a later barrier holds after that
        release carries its mint frames minus that ONE FORK frame. The
        durable witness is the token's own journal row at the row_union
        barrier (``barrier_key`` equal to ``row_union_name``) having left
        BLOCKED; a row of the same token at any other barrier is not one.
        """
        table_paths = self._load_lineage_paths(run_id, [item.token_id for item in items])
        divergent = [item for item in items if item.lineage_path != table_paths[item.token_id]]
        if not divergent:
            return
        released: set[str] = set()
        for chunk in bind_budget_chunks(sorted({item.token_id for item in divergent})):
            released.update(
                str(row.token_id)
                for row in self._ops.execute_fetchall(
                    select(token_work_items_table.c.token_id)
                    .where(token_work_items_table.c.run_id == run_id)
                    .where(token_work_items_table.c.token_id.in_(chunk))
                    # Every journal row of a branch token carries the union's
                    # name; the union's own barrier row is the one keyed by it.
                    .where(token_work_items_table.c.row_union_name.is_not(None))
                    .where(token_work_items_table.c.barrier_key == token_work_items_table.c.row_union_name)
                    .where(token_work_items_table.c.status != TokenWorkStatus.BLOCKED.value)
                    .distinct()
                )
            )
        for item in divergent:
            mint = table_paths[item.token_id]
            if item.token_id in released and any(
                frame.kind is FrameKind.FORK and item.lineage_path == pop_fork_frame(mint, group_id=frame.group_id) for frame in mint
            ):
                continue
            raise AuditIntegrityError(
                f"lineage journal/table divergence for token {item.token_id!r} (run {run_id!r}): "
                f"journal={item.lineage_path!r} table={mint!r}"
            )

    def list_live_buffered_outcomes(self, ref: TokenRef, *, aggregation_node_id: str | None = None) -> list[TokenOutcome]:
        """All live BUFFERED outcomes for one token, or only those of one aggregation node.

        "Live" means the token has no completed outcome; a flushed token's
        BUFFERED row is dead history and exempt. A passthrough aggregation
        releases the token it held, so a live token carries one BUFFERED row
        for every aggregation that has held it. ``aggregation_node_id`` keeps
        the rows accepted into that node's batches, a retried batch included:
        a token reaches a node once, so more than one of those rows signals a
        duplicate barrier acceptance that restore must refuse loudly.
        """
        terminal = token_outcomes_table.alias("terminal_outcomes")
        terminal_witness = (
            select(terminal.c.outcome_id)
            .where(terminal.c.token_id == ref.token_id)
            .where(terminal.c.run_id == ref.run_id)
            .where(terminal.c.completed == 1)
            .exists()
        )
        query = (
            select(token_outcomes_table)
            .where(token_outcomes_table.c.token_id == ref.token_id)
            .where(token_outcomes_table.c.run_id == ref.run_id)
            .where(token_outcomes_table.c.completed == 0)
            .where(token_outcomes_table.c.path == TerminalPath.BUFFERED.value)
            .where(~terminal_witness)
            .order_by(token_outcomes_table.c.recorded_at, token_outcomes_table.c.outcome_id)
        )
        if aggregation_node_id is not None:
            query = query.where(
                select(batches_table.c.batch_id)
                .where(batches_table.c.batch_id == token_outcomes_table.c.batch_id)
                .where(batches_table.c.run_id == ref.run_id)
                .where(batches_table.c.aggregation_node_id == aggregation_node_id)
                .correlate(token_outcomes_table)
                .exists()
            )
        return [self._token_outcome_loader.load(row) for row in self._ops.execute_fetchall(query)]

    def get_max_node_state_attempts(
        self,
        run_id: str,
        token_ids: Sequence[str],
        *,
        step_index: int | None = None,
    ) -> dict[str, int]:
        """Max ``node_states.attempt`` per token for resume attempt offsets."""
        result: dict[str, int] = {}
        for i in range(0, len(token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = list(token_ids[i : i + _TOKEN_ID_CHUNK_SIZE])
            query = (
                select(node_states_table.c.token_id, func.max(node_states_table.c.attempt).label("max_attempt"))
                .where(checked_only(node_states_table.c.run_id == run_id))
                .where(node_states_table.c.token_id.in_(chunk))
                .group_by(node_states_table.c.token_id)
            )
            if step_index is not None:
                query = query.where(node_states_table.c.step_index == step_index)
            for row in self._ops.execute_fetchall(query):
                result[row.token_id] = int(row.max_attempt)
        return result

    def get_max_node_state_attempts_for_node(
        self,
        run_id: str,
        token_ids: Sequence[str],
        *,
        node_id: str,
    ) -> dict[str, int]:
        """Max ``node_states.attempt`` per token, scoped to ONE node (Task 7, META-14.1).

        Sibling of :meth:`get_max_node_state_attempts`, not a widening of it:
        that method's callers (``barrier_coordination.py``, ``scheduler_drain.py``)
        derive a token's resume attempt at the SAME node it is about to
        re-arrive at, where an unscoped max is the intended shape or is
        additionally scoped by ``step_index``. The collector's opener-attempt
        derivation is different in kind — the opener token visited at least
        one OTHER node (wherever it triggered the expansion) before the
        collector node ever wrote it a node_state at all, so an unscoped (or
        merely ``step_index``-scoped) read risks picking up that PRODUCER
        node's attempt instead of the collector's own flush-guard history,
        exactly the failure mode ``scheduler_drain.py``'s sink attempt-offset
        comment warns about ("producer-node attempts must not inflate the
        offset"). A dedicated node-scoped method removes the ambiguity
        entirely rather than relying on step_index correlation, which a
        constant step_resolver (as in this module's own test fixtures) cannot
        even exercise.
        """
        result: dict[str, int] = {}
        for i in range(0, len(token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = list(token_ids[i : i + _TOKEN_ID_CHUNK_SIZE])
            query = (
                select(node_states_table.c.token_id, func.max(node_states_table.c.attempt).label("max_attempt"))
                .where(checked_only(node_states_table.c.run_id == run_id))
                .where(node_states_table.c.node_id == node_id)
                .where(node_states_table.c.token_id.in_(chunk))
                .group_by(node_states_table.c.token_id)
            )
            for row in self._ops.execute_fetchall(query):
                result[row.token_id] = int(row.max_attempt)
        return result

    def get_open_node_state_ids(
        self,
        run_id: str,
        *,
        node_ids: Sequence[str],
        token_ids: Sequence[str],
    ) -> dict[str, str]:
        """Outstanding OPEN node_state ids per token, at the given node(s).

        Generalised (Task 7, first collector user — was "coalesce-hold" only):
        parameterised by ``node_ids`` from the start, so it already worked for
        any barrier node with an accept-time hold journaled as a PENDING
        node_state (canon item 11) — coalesce, and now the collector's
        per-member arrival holds and M-4's restored-state_id cross-check.
        """
        if not node_ids:
            return {}
        result: dict[str, str] = {}
        for i in range(0, len(token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = list(token_ids[i : i + _TOKEN_ID_CHUNK_SIZE])
            query = (
                select(node_states_table.c.token_id, node_states_table.c.state_id)
                .where(checked_only(node_states_table.c.run_id == run_id))
                .where(node_states_table.c.node_id.in_(list(node_ids)))
                .where(node_states_table.c.token_id.in_(chunk))
                .where(node_states_table.c.status == NodeStateStatus.OPEN.value)
                .order_by(node_states_table.c.token_id, node_states_table.c.attempt)
            )
            for row in self._ops.execute_fetchall(query):
                result[row.token_id] = row.state_id
        return result

    def get_collector_adoption_history(
        self,
        *,
        run_id: str,
        node_ids: frozenset[str],
        collector_names: frozenset[str],
        token_ids: tuple[str, ...],
        group_ids: frozenset[str],
    ) -> CollectorAdoptionHistory:
        """Read the accept and closure evidence for adopted collector journal rows.

        Any collector state for the same token proves this is not the pristine
        adopt-before-accept window. A settled collector group, release group,
        failure verdict, or terminal outcome likewise prevents re-adoption of
        a holdless residual. All reads are run-scoped; state and verdict reads
        also use the configured collector node set, and settled and failed
        groups carry the node they were recorded at.

        Adopted member losses are read per ``(collector name, group)`` from the
        loss ledger, scoped to ``collector_names``. An adopted loss is never
        listed again by the intake replay, and intake opens a group without
        reading the ledger, so only the executor's restore of a pending group
        brings such a loss back into memory. An unadopted loss is not reported:
        the replay still delivers it, and opens the group to do so.

        Every read runs in ONE snapshot: followers keep writing node states,
        outcomes, lineage frames, group records and losses while the leader
        restores, so separate reads could each see a different moment.
        """
        states: set[str] = set()
        terminals: set[str] = set()
        settled: set[tuple[str, str]] = set()
        released: set[str] = set()
        failed: set[tuple[str, str]] = set()
        adopted_losses: set[tuple[str, str]] = set()
        with self._ops.read_snapshot() as snapshot:
            if node_ids:
                for chunk in bind_budget_chunks(token_ids, binds_per_item=2):
                    rows = snapshot.select_all(
                        select(node_states_table.c.token_id)
                        .where(checked_only(node_states_table.c.run_id == run_id))
                        .where(node_states_table.c.node_id.in_(node_ids))
                        .where(node_states_table.c.token_id.in_(chunk))
                        .distinct()
                    )
                    states.update(str(row.token_id) for row in rows)
            for chunk in bind_budget_chunks(token_ids, binds_per_item=2):
                rows = snapshot.select_all(
                    select(token_outcomes_table.c.token_id)
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.token_id.in_(chunk))
                    .where(token_outcomes_table.c.completed == 1)
                    .distinct()
                )
                terminals.update(str(row.token_id) for row in rows)
            for chunk in bind_budget_chunks(tuple(group_ids), binds_per_item=2):
                if node_ids:
                    carriers = _group_carriers(run_id, chunk)
                    rows = snapshot.select_all(
                        select(node_states_table.c.node_id, carriers.c.group_id)
                        .join_from(carriers, node_states_table, _carrier_states(carriers))
                        .where(node_states_table.c.completed_at.is_not(None), node_states_table.c.node_id.in_(node_ids))
                        .distinct()
                    )
                    settled.update((str(row.node_id), str(row.group_id)) for row in rows)
                    rows = snapshot.select_all(
                        select(collector_group_failures_table.c.collector_node_id, collector_group_failures_table.c.group_id)
                        .where(collector_group_failures_table.c.run_id == run_id)
                        .where(collector_group_failures_table.c.collector_node_id.in_(node_ids))
                        .where(collector_group_failures_table.c.group_id.in_(chunk))
                        .distinct()
                    )
                    failed.update((str(row.collector_node_id), str(row.group_id)) for row in rows)
                rows = snapshot.select_all(
                    select(group_records_table.c.closes_group_id)
                    .where(group_records_table.c.run_id == run_id)
                    .where(group_records_table.c.closes_group_id.in_(chunk))
                    .distinct()
                )
                released.update(str(row.closes_group_id) for row in rows)
                if collector_names:
                    rows = snapshot.select_all(
                        select(group_losses_table, group_loss_has_frame(kind=FrameKind.EXPAND).label("has_frame"))
                        .where(group_losses_table.c.run_id == run_id)
                        .where(group_losses_table.c.closer_name.in_(collector_names))
                        .where(group_losses_table.c.group_id.in_(chunk))
                        .where(group_losses_table.c.adopted_epoch.isnot(None))
                    )
                    for row in rows:
                        assert_group_loss_has_frame(row._mapping)
                        adopted_losses.add((str(row.closer_name), str(row.group_id)))
        return CollectorAdoptionHistory(
            state_token_ids=frozenset(states),
            settled_groups=frozenset(settled),
            released_group_ids=frozenset(released),
            failed_groups=frozenset(failed),
            terminal_token_ids=frozenset(terminals),
            adopted_loss_groups=frozenset(adopted_losses),
        )

    def get_recorded_collector_group_failures(
        self,
        run_id: str,
        *,
        node_ids: Sequence[str],
        token_ids: Sequence[str],
    ) -> dict[str, RecordedCollectorGroupFailureHold]:
        """Members whose accept-time hold records their collector group's FAILED verdict.

        ``complete_collector_failure`` completes every arrived member's hold
        FAILED with one ``CollectorGroupFailure`` error, in the verdict's own
        transaction. Such a hold on a member the journal still holds BLOCKED
        is a recorded verdict whose disposition the crashed process never
        finished. Returns ``token_id -> (node_id, group_id, failure_reason)`` for those
        holds at ``node_ids``. A FAILED hold of any other kind (a quarantined
        member of a successful flush) is not a group verdict and is not
        returned.

        Raises:
            AuditIntegrityError: A group-failure hold whose ``error_json`` is
                not the shape the verdict writes (our own Tier-1 data).
        """
        if not node_ids:
            return {}
        result: dict[str, RecordedCollectorGroupFailureHold] = {}
        for i in range(0, len(token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = list(token_ids[i : i + _TOKEN_ID_CHUNK_SIZE])
            query = (
                select(node_states_table.c.token_id, node_states_table.c.node_id, node_states_table.c.error_json)
                .where(checked_only(node_states_table.c.run_id == run_id))
                .where(node_states_table.c.node_id.in_(list(node_ids)))
                .where(node_states_table.c.token_id.in_(chunk))
                .where(node_states_table.c.status == NodeStateStatus.FAILED.value)
            )
            for row in self._ops.execute_fetchall(query):
                hold = parse_collector_group_failure_hold(str(row.token_id), str(row.node_id), row.error_json)
                if hold is None:
                    continue
                if row.token_id in result:
                    raise AuditIntegrityError(f"Token {row.token_id!r} holds more than one collector group-failure verdict")
                result[str(row.token_id)] = hold
        return result

    def get_group_record(self, *, run_id: str, group_id: str) -> GroupRecordRow | None:
        """Durable roster authority for one group (spec §5 'minted')."""
        query = select(
            group_records_table.c.run_id,
            group_records_table.c.group_id,
            group_records_table.c.kind,
            group_records_table.c.opener_token_id,
            group_records_table.c.member_count,
            group_records_table.c.closes_group_id,
        ).where(
            group_records_table.c.run_id == run_id,
            group_records_table.c.group_id == group_id,
        )
        row = self._ops.execute_fetchone(query)
        if row is None:
            return None
        return GroupRecordRow(
            run_id=row.run_id,
            group_id=row.group_id,
            kind=row.kind,
            opener_token_id=row.opener_token_id,
            member_count=row.member_count,
            closes_group_id=row.closes_group_id,
        )

    def pending_empty_expansion_groups(self, *, run_id: str, opener_node_ids: Sequence[str]) -> tuple[tuple[str, str], ...]:
        """Zero-member groups awaiting a require_all collector verdict.

        A follower can mint the group under membership authority but cannot
        write the leader-fenced failure marker. Match the opener's completed
        or open node state to this run's declared require_all opener nodes;
        the marker anti-join makes the leader sweep idempotent on takeover.

        This runs in each intake pass. The groups are found first and by
        themselves, in the index of empty groups, and only then joined to the
        states of their openers. In one join SQLite visits every group or
        every node state of the run instead.
        """
        if not opener_node_ids:
            return ()
        groups, failures = group_records_table.c, collector_group_failures_table.c
        owed = select(groups.group_id).where(
            groups.run_id == run_id,
            groups.kind == FrameKind.EXPAND.value,
            empty_group_clause(),
            groups.closes_group_id.is_(None),
            ~select(failures.group_id).where(failures.run_id == groups.run_id, failures.group_id == groups.group_id).exists(),
        )
        found = group_records_table.alias("found")
        query = (
            select(found.c.group_id, node_states_table.c.node_id)
            .distinct()
            .join(node_states_table, node_states_table.c.token_id == found.c.opener_token_id)
            .where(found.c.run_id == run_id, found.c.group_id.in_(owed), node_states_table.c.node_id.in_(opener_node_ids))
        )
        return tuple((str(row.group_id), str(row.node_id)) for row in self._ops.execute_fetchall(query))

    def collector_groups_awaiting_verdict(
        self, *, run_id: str, closers: Sequence[tuple[str, str, str]]
    ) -> tuple[CollectorGroupAwaitingVerdict, ...]:
        """Collector groups the loss ledger names that no closer has closed yet.

        ``closers`` is ``(closer_name, collector_node_id, policy)`` per
        configured collector.

        A group is closed when any of these durable facts holds:

        - a group-failure marker exists (every ``require_all`` failure writes
          one);
        - a token carrying the group's frame completed a node state at the
          collector node (a flush that ran);
        - the policy is ``best_effort`` and every roster member is in the
          ledger. That close writes nothing at all, so the ledger and the
          roster size are its only durable trace.

        This is the ONE answer to "which ledger groups still owe a verdict":
        the resume's work check, the stop-time owed-work check and the
        restore that rebuilds ledger-only groups all read it, so they cannot
        disagree about a group.

        Raises ``AuditIntegrityError`` for an open group whose loss names no
        recorded group, or that has more lost members than members.
        """
        awaiting: list[CollectorGroupAwaitingVerdict] = []
        for closer_name, collector_node_id, policy in closers:
            lost = func.count(func.distinct(group_losses_table.c.member_key)).label("lost")
            adopted = func.count(group_losses_table.c.adopted_epoch).label("adopted")
            invalid = func.sum(case((group_loss_has_frame(kind=FrameKind.EXPAND), 0), else_=1)).label("invalid")
            completed_here = _settled_tokens(run_id, collector_node_id, group_losses_table.c.group_id).exists()
            query = (
                select(group_losses_table.c.group_id, group_records_table.c.member_count, lost, adopted, invalid)
                # Outer: a loss whose group has no record must reach the check
                # below, not vanish from the answer.
                .outerjoin(
                    group_records_table,
                    and_(
                        group_records_table.c.run_id == group_losses_table.c.run_id,
                        group_records_table.c.group_id == group_losses_table.c.group_id,
                    ),
                )
                .outerjoin(
                    collector_group_failures_table,
                    and_(
                        collector_group_failures_table.c.run_id == group_losses_table.c.run_id,
                        collector_group_failures_table.c.group_id == group_losses_table.c.group_id,
                    ),
                )
                .where(
                    group_losses_table.c.run_id == run_id,
                    group_losses_table.c.closer_name == closer_name,
                    collector_group_failures_table.c.group_id.is_(None),
                    ~completed_here,
                )
                .group_by(group_losses_table.c.group_id, group_records_table.c.member_count)
                .order_by(group_losses_table.c.group_id)
            )
            for row in self._ops.execute_fetchall(query):
                # Both tables are written by the engine alone. A loss without
                # its group's record, or more lost members than the group has,
                # is damaged audit data; answering "nothing owed" from it would
                # let a run finish without the group's verdict.
                if row.member_count is None:
                    raise AuditIntegrityError(
                        f"group_losses names group {row.group_id!r} at closer {closer_name!r} (run {run_id!r}) but no group record exists for it"
                    )
                if int(row.lost) > int(row.member_count):
                    raise AuditIntegrityError(
                        f"group {row.group_id!r} at closer {closer_name!r} (run {run_id!r}) has {int(row.lost)} lost members "
                        f"recorded but only {int(row.member_count)} members"
                    )
                if int(row.invalid) > 0:
                    raise AuditIntegrityError(
                        f"Group {row.group_id!r} at closer {closer_name!r} in run {run_id!r} has losses without matching minted lineage frames."
                    )
                if policy == "best_effort" and int(row.lost) == int(row.member_count):
                    continue
                awaiting.append(
                    CollectorGroupAwaitingVerdict(
                        closer_name=closer_name,
                        group_id=str(row.group_id),
                        has_adopted_loss=int(row.adopted) > 0,
                    )
                )
        return tuple(awaiting)

    def get_token_mint_step(self, *, run_id: str, token_id: str) -> int | None:
        """``tokens.step_in_pipeline`` of one token: the step of the node that minted it.

        For an EXPAND member this is the EXPANDING node's step, written in the
        same transaction as the group's ``group_records`` row
        (``expand_token``) — the one durable fact that places an expansion at
        a node without consulting ``node_states``. That independence is what
        ``RowProcessor._rederive_expand_binding`` needs to tell an undeclared
        expansion from a declared opener whose node_state is missing
        (elspeth-353d097dbb). ``None`` for an unknown token or a NULL step;
        the caller fails closed on either.
        """
        query = select(tokens_table.c.step_in_pipeline).where(
            tokens_table.c.token_id == token_id,
            tokens_table.c.run_id == run_id,
        )
        row = self._ops.execute_fetchone(query)
        if row is None or row.step_in_pipeline is None:
            return None
        return int(row.step_in_pipeline)

    def get_group_member_keys(self, *, run_id: str, group_id: str) -> frozenset[str]:
        """DISTINCT member identities minted into one group (identity set, never a count).

        CAVEAT (M-3): an empty ``frozenset()`` is ambiguous between "no such
        group_id exists" and "a legal M=0 group exists with zero members"
        (record_empty_expansion / collect_tokens M=0 both mint the latter).
        Callers that must distinguish the two cases need ``get_group_record``
        first — its ``None`` vs a real row with ``member_count == 0`` makes
        the distinction this method cannot.
        """
        query = (
            select(token_lineage_frames_table.c.member_key)
            .where(
                token_lineage_frames_table.c.run_id == run_id,
                token_lineage_frames_table.c.group_id == group_id,
            )
            .distinct()
        )
        rows = self._ops.execute_fetchall(query)
        return load_member_keys(rows, run_id=run_id, group_id=group_id)

    def get_group_member_ordinals(self, *, run_id: str, opener_token_id: str) -> dict[str, int]:
        """member token_id -> opener expansion ordinal (spec §5 flush order, decision 11).

        Resolved from the OPENER's ``token_parents`` rows -- never from an
        arriving token's own parent chain (a member whose subtree
        forked-and-coalesced arrives as a merged token with a fresh token_id).

        CAVEAT (M-4): keyed on ``parent_token_id`` alone, with no group
        discrimination. Task 3's collect_tokens makes a MEMBER token the
        parent of its own release children (``token_parents.parent_token_id
        = representative.token_id``) -- if the same token_id ever both opens
        a roster (this method's ``opener_token_id`` sense) AND receives
        release children as a collect representative, their ordinals would
        collide in the result. ``uq_group_records_opener`` blocks a token
        from opening two groups today, which prevents this in practice, but
        that guarantee is not enforced HERE -- see also the schema comment on
        ``uq_group_records_opener`` for the collect-release opener's
        weaker (eventually-sustained) invariant.
        """
        query = select(token_parents_table.c.token_id, token_parents_table.c.ordinal).where(
            token_parents_table.c.run_id == run_id,
            token_parents_table.c.parent_token_id == opener_token_id,
        )
        rows = self._ops.execute_fetchall(query)
        return {row.token_id: row.ordinal for row in rows}

    def has_completed_group_for_node(self, *, run_id: str, node_id: str, group_id: str) -> bool:
        """Return whether one group completed at one node in one run.

        Two sibling groups can share a row_id at one closer node (spec §5,
        arch M1), so completion is tested per GROUP, never per row: any
        completed node_state at the node whose token carries a lineage frame
        in the group.

        DEPTH-AGNOSTIC (I-6): the join matches ``group_id`` at ANY frame
        depth on the token's lineage path, not only its innermost frame. A
        token whose path carries an ENCLOSING group_id (e.g. an inner
        collect release nested inside an outer expand) reports that outer
        group as "completed" too, once the inner one completes at this node
        -- this is intentional (an enclosing group's membership includes
        every token descended from it, at any depth), not a bug, but it means
        this method answers "did SOME token carrying this group_id complete
        here", not "did THIS group's own closer complete here".
        """
        query = _settled_tokens(run_id, node_id, group_id).limit(1)
        return self._ops.execute_fetchone(query) is not None

    def collector_member_completions(self, *, run_id: str, group_id: str, collector_nodes_by_opener: Mapping[str, str]) -> frozenset[str]:
        """Completed member holds for this expansion, scoped by the graph's opener bindings.

        A descendant's holds carry this group's frame below their own. Its
        flush guard instead runs on its opener token, which can be a direct
        member here. Exclude that guard only at the child opener's bound node.
        """
        if not collector_nodes_by_opener:
            raise ValueError("Collector ownership checks require at least one collector binding")
        frames = token_lineage_frames_table
        carriers = (
            select(frames.c.run_id, frames.c.token_id)
            .where(
                frames.c.run_id == run_id,
                frames.c.group_id == group_id,
                frames.c.kind == FrameKind.EXPAND.value,
                is_own_group_frame(frames),
            )
            .distinct()
            .subquery()
        )
        states = node_states_table
        child = group_records_table
        opener = node_states_table.alias("child_opener")
        child_flush = (
            select(1)
            .where(
                child.c.run_id == states.c.run_id,
                child.c.opener_token_id == states.c.token_id,
                child.c.kind == FrameKind.EXPAND.value,
                child.c.closes_group_id.is_(None),
                child.c.group_id != group_id,
                # Keep run equality residual so SQLite probes the opener by
                # token rather than scanning every node state in the run.
                (opener.c.run_id == child.c.run_id).is_(True),
                opener.c.token_id == child.c.opener_token_id,
                states.c.node_id == case(dict(collector_nodes_by_opener), value=opener.c.node_id),
            )
            .correlate(states)
            .exists()
        )
        query = (
            select(states.c.node_id)
            .join_from(carriers, states, _carrier_states(carriers))
            .where(
                states.c.completed_at.is_not(None),
                # A whole run completes at a few collectors. The carriers are the narrow side.
                checked_only(states.c.node_id.in_(tuple(collector_nodes_by_opener.values()))),
                ~child_flush,
            )
            .distinct()
        )
        return frozenset(str(row.node_id) for row in self._ops.execute_fetchall(query))

    def resolve_group_collector_node(self, *, run_id: str, group_id: str) -> frozenset[str]:
        """The set of DURABLE node_ids where ``group_id`` shows a completed
        node_state (Task 7, META-22).

        Same depth-agnostic join as :meth:`has_completed_group_for_node`
        (I-6): any completed node_state whose token carries ``group_id``'s
        frame, at any depth, DISTINCT on node_id. Deliberately a SET, not a
        single value — nesting makes "exactly one node" false on healthy
        data: an OUTER group's frame is carried by every descendant token at
        ANY depth (see :func:`test_group_completion_joins_match_any_frame_depth_not_only_innermost`,
        the sibling test this method's own test file already documents this
        against), so a doubly-nested descendant completing at an INNER
        collector's node legitimately adds that inner node to this set
        alongside the outer group's own closer node. That is not ambiguity
        to resolve to one value — it is the same intentional any-depth
        semantic :meth:`has_completed_group_for_node` already has, applied
        to node identity instead of a boolean.

        Empty before the group has completed anywhere — there is no durable
        evidence yet, and config remains the only source before completion
        (a still-pending group's eventual collector cannot be cross-checked
        this way).

        Use :meth:`collector_member_completions` for owner cross-checks.
        """
        query = _completions_for_groups(run_id, (group_id,)).with_only_columns(node_states_table.c.node_id)
        return frozenset(str(row.node_id) for row in self._ops.execute_fetchall(query))

    def get_settled_member_token_ids(self, *, run_id: str, node_id: str, group_id: str) -> frozenset[str]:
        """Token ids that settled ``group_id``'s roster at ``node_id`` (Task 7, META-20b).

        The durable twin of :meth:`has_completed_group_for_node` — same join,
        same DEPTH-AGNOSTIC semantics (I-6: matches ``group_id`` at any frame
        depth on the token's lineage path), but projecting
        ``node_states.token_id`` instead of an existence/``limit(1)`` check.
        Reconstructs `CollectorExecutor`'s in-memory settled-token-id memory
        (I-3, fix round 2) from durable state after a takeover or a
        ``max_completed_keys`` eviction (fix round 3, META-20b) — both
        producers of an empty in-memory set are the same class of gap, and
        this read is the honest fix for both.

        Returns TOKEN_IDS, not member_keys: ``accept()`` compares
        ``token.token_id`` against this set, and the two diverge for a merged
        member whose durable frame's member_key differs from the token_id
        that carries it (T4-5 prep's B-8) — do not "helpfully" convert to
        member_keys.
        """
        query = _settled_tokens(run_id, node_id, group_id).distinct()
        return frozenset(row.token_id for row in self._ops.execute_fetchall(query))

    def has_released_group_for_node(self, *, run_id: str, node_id: str, group_id: str) -> bool:
        """Status-COMPLETED variant (row_union release discrimination).

        Same DEPTH-AGNOSTIC join as ``has_completed_group_for_node`` (I-6):
        matches ``group_id`` at any frame depth, not only innermost. The
        additional ``status == COMPLETED`` predicate is what discriminates
        this from the plain-completion variant -- a FAILED or other
        terminal-but-non-COMPLETED node_state with ``completed_at`` set
        satisfies ``has_completed_group_for_node`` but not this method.
        """
        query = _settled_tokens(run_id, node_id, group_id, released_only=True).limit(1)
        return self._ops.execute_fetchone(query) is not None

    def groups_opened_under(self, *, run_id: str, group_id: str, member_key: str) -> tuple[GroupRecordRow, ...]:
        """Fork and expand groups whose opener token carries one member's frame.

        The frame is carried at any depth, so a group opened two levels below
        the member is returned as well; the caller decides which of them the
        member encloses directly. Collector release groups are left out: their
        opener is a member of the group they closed, never a declared opener.
        """
        query = (
            select(
                group_records_table.c.run_id,
                group_records_table.c.group_id,
                group_records_table.c.kind,
                group_records_table.c.opener_token_id,
                group_records_table.c.member_count,
                group_records_table.c.closes_group_id,
            )
            .distinct()
            .join(
                token_lineage_frames_table,
                and_(
                    token_lineage_frames_table.c.run_id == group_records_table.c.run_id,
                    token_lineage_frames_table.c.token_id == group_records_table.c.opener_token_id,
                ),
            )
            .where(
                group_records_table.c.run_id == run_id,
                group_records_table.c.closes_group_id.is_(None),
                token_lineage_frames_table.c.group_id == group_id,
                token_lineage_frames_table.c.member_key == member_key,
            )
            .order_by(group_records_table.c.group_id)
        )
        return tuple(
            GroupRecordRow(
                run_id=str(row.run_id),
                group_id=str(row.group_id),
                kind=str(row.kind),
                opener_token_id=str(row.opener_token_id),
                member_count=int(row.member_count),
                closes_group_id=None,
            )
            for row in self._ops.execute_fetchall(query)
        )

    def expand_group_opener_node(self, *, run_id: str, group_id: str, opener_node_ids: Sequence[str]) -> str | None:
        """The one declared opener node an expand group's opener token passed through.

        ``None`` when the group is not an expand group opened at any of
        ``opener_node_ids`` (an undeclared expansion, or a release group).

        Raises:
            AuditIntegrityError: The opener token holds a node state at more
                than one declared opener node.
        """
        if not opener_node_ids:
            return None
        query = self._expand_group_opener_query(run_id=run_id, group_id=group_id, opener_node_ids=opener_node_ids).distinct()
        nodes = sorted(str(row.node_id) for row in self._ops.execute_fetchall(query))
        if len(nodes) > 1:
            raise AuditIntegrityError(
                f"Expand group {group_id!r} (run {run_id!r}) has an opener token with node states at several declared openers: {nodes}"
            )
        return nodes[0] if nodes else None

    @staticmethod
    def _expand_group_opener_query(
        *, run_id: str, group_id: str | ColumnElement[str], opener_node_ids: Sequence[str]
    ) -> Select[tuple[str]]:
        return (
            select(node_states_table.c.node_id)
            .select_from(
                group_records_table.join(
                    node_states_table,
                    and_(
                        checked_only(node_states_table.c.run_id == group_records_table.c.run_id),
                        node_states_table.c.token_id == group_records_table.c.opener_token_id,
                    ),
                )
            )
            .where(
                group_records_table.c.run_id == run_id,
                group_records_table.c.group_id == group_id,
                group_records_table.c.kind == FrameKind.EXPAND.value,
                group_records_table.c.closes_group_id.is_(None),
                node_states_table.c.node_id.in_(list(opener_node_ids)),
            )
        )

    def collector_group_failure_node(self, *, run_id: str, group_id: str) -> tuple[str, str] | None:
        """The collector node and reason of one group's recorded failure, if present."""
        query = select(collector_group_failures_table.c.collector_node_id, collector_group_failures_table.c.failure_reason).where(
            collector_group_failures_table.c.run_id == run_id,
            collector_group_failures_table.c.group_id == group_id,
        )
        row = self._ops.execute_fetchone(query)
        return None if row is None else (str(row.collector_node_id), str(row.failure_reason))

    def has_empty_collector_verdict(self, *, run_id: str, group_id: str, node_id: str) -> bool:
        """Check that an empty verdict agrees with the declared group and its frames."""
        verdict = self._empty_collector_verdict_query(run_id=run_id, group_id=group_id, node_id=node_id)
        return self._ops.execute_fetchone(verdict.limit(1)) is not None

    @staticmethod
    def _empty_collector_verdict_query(
        *, run_id: str, group_id: str | ColumnElement[str], node_id: str | ColumnElement[str]
    ) -> Select[tuple[int]]:
        failures = collector_group_failures_table
        records = group_records_table
        frames = token_lineage_frames_table
        has_frames = select(1).where(frames.c.run_id == records.c.run_id, frames.c.group_id == records.c.group_id).exists()
        return (
            select(1)
            .join_from(failures, records, and_(records.c.run_id == failures.c.run_id, records.c.group_id == failures.c.group_id))
            .where(
                failures.c.run_id == run_id,
                failures.c.group_id == group_id,
                failures.c.collector_node_id == node_id,
                failures.c.failure_reason == CollectorGroupFailureReason.EMPTY_EXPANSION.value,
                records.c.kind == FrameKind.EXPAND.value,
                records.c.closes_group_id.is_(None),
                records.c.member_count == 0,
                ~has_frames,
            )
        )

    @staticmethod
    def _collector_activity(
        *, run_id: str, group_id: ColumnElement[str], node_id: str | ColumnElement[str], opener_token_id: str | ColumnElement[str]
    ) -> ColumnElement[bool]:
        """A collector that lost its entire roster cannot have held, flushed or released it."""
        states = node_states_table.c
        frames = token_lineage_frames_table.c
        releases = group_records_table.alias("collector_releases")
        opener = (
            select(1)
            .where(states.run_id == run_id, states.node_id == node_id, states.token_id == opener_token_id)
            .correlate_except(node_states_table)
        )
        # Check just this group's carriers. A join can put every attempt at
        # the collector in the outer loop, including unrelated successful rows.
        attempt = (
            select(1)
            .where(states.token_id == frames.token_id, states.node_id == node_id, states.run_id == frames.run_id)
            .correlate_except(node_states_table)
            .limit(1)
            .scalar_subquery()
        )
        held = (
            select(1)
            .where(frames.run_id == run_id, frames.group_id == group_id, attempt.is_not(None))
            .correlate_except(token_lineage_frames_table)
            .limit(1)
            .scalar_subquery()
        )
        released = select(1).where(releases.c.run_id == run_id, releases.c.closes_group_id == group_id).correlate_except(releases)
        return or_(opener.exists(), held.is_not(None), released.exists())

    def has_collector_activity(self, *, run_id: str, group_id: str, node_id: str, opener_token_id: str) -> bool:
        activity = self._collector_activity(run_id=run_id, group_id=literal(group_id), node_id=node_id, opener_token_id=opener_token_id)
        return self._ops.execute_fetchone(select(1).where(activity)) is not None

    def group_failure_candidates(
        self,
        *,
        run_id: str,
        coalesce_closer_nodes: Mapping[str, str],
        collector_by_node: Mapping[str, str],
        empty_collector_by_opener: Mapping[str, str],
        scope_opener_nodes: Sequence[str],
        fork_branch_closers: Mapping[str, str],
        enclosing_fork_closers: Mapping[str, str] | None,
        check_group_lineage: Callable[[str], None],
        best_effort_by_opener: Mapping[str, str] | None = None,
    ) -> Iterator[tuple[str, str]]:
        """Yield potential enclosing losses in closer and group order. Point reads prove the exact roster.

        Each page takes the next group ids that carry failure evidence at one
        closer and then tests only those, so memory holds one page and no page
        reads the settled history before its cursor again. Only the groups that
        may owe a loss are fetched, and the last id of a full page.
        """
        nodes_by_collector: dict[str, list[str]] = {}
        for node_id, name in collector_by_node.items():
            nodes_by_collector.setdefault(name, []).append(node_id)
        for closer_name in sorted({*coalesce_closer_nodes, *nodes_by_collector}):
            after: str | None = None
            while True:
                page = self._ops.execute_fetchall(
                    self._failure_candidate_page(
                        run_id=run_id,
                        closer_name=closer_name,
                        collector_nodes=nodes_by_collector.get(closer_name, ()),
                        after=after,
                        coalesce_closer_nodes=coalesce_closer_nodes,
                        collector_by_node=collector_by_node,
                        empty_collector_by_opener=empty_collector_by_opener,
                        scope_opener_nodes=scope_opener_nodes,
                        fork_branch_closers=fork_branch_closers,
                        enclosing_fork_closers=enclosing_fork_closers,
                        best_effort_by_opener=best_effort_by_opener,
                    )
                )
                for row in page:
                    if row.delivery_unproven is None:
                        # The last id of a full page, of a group that owes nothing.
                        continue
                    group_id = str(row.group_id)
                    if row.delivery_unproven:
                        check_group_lineage(group_id)
                        raise AuditIntegrityError(
                            f"SQL and Python member lineage checks disagree for group {group_id!r} in run {run_id!r}."
                        )
                    yield closer_name, group_id
                if not page or page[-1].position != _FAILURE_CANDIDATE_PAGE_SIZE:
                    break
                after = str(page[-1].group_id)

    def _failure_candidate_page(
        self,
        *,
        run_id: str,
        closer_name: str,
        collector_nodes: Sequence[str],
        after: str | None,
        coalesce_closer_nodes: Mapping[str, str],
        collector_by_node: Mapping[str, str],
        empty_collector_by_opener: Mapping[str, str],
        scope_opener_nodes: Sequence[str],
        fork_branch_closers: Mapping[str, str],
        enclosing_fork_closers: Mapping[str, str] | None,
        best_effort_by_opener: Mapping[str, str] | None,
    ) -> Select[tuple[str, int, bool | None]]:
        """The groups that may owe an enclosing loss among the next ones with failure evidence at one closer.

        ``position`` counts the tested groups. The group at the page size is
        returned in any case: it shows that the page is full, and the next page
        starts after it. ``delivery_unproven`` is NULL if that group owes nothing,
        and true for a group whose enclosing loss is on record while its member
        lineage is not valid.
        """
        failures = collector_group_failures_table
        losses = group_losses_table.c

        def next_groups(evidence: Select[tuple[str]], group_id: ColumnElement[str]) -> Select[tuple[str]]:
            """One arm of the page: seek past the cursor, and never read more than a page."""
            if after is not None:
                evidence = evidence.where(group_id > after)
            return evidence.order_by(group_id).limit(_FAILURE_CANDIDATE_PAGE_SIZE)

        arms: list[Select[tuple[str]]] = []
        if closer_name in coalesce_closer_nodes:
            lost = select(losses.group_id).where(losses.run_id == run_id, losses.closer_name == closer_name).distinct()
            arms.append(next_groups(lost, losses.group_id))
        if collector_nodes:
            recorded = select(failures.c.group_id).where(failures.c.run_id == run_id, failures.c.collector_node_id.in_(collector_nodes))
            arms.append(next_groups(recorded, failures.c.group_id))
            if best_effort_by_opener and closer_name in best_effort_by_opener.values():
                # No verdict is written when a best_effort collector loses every member.
                # Losses are unique by member. Include inconsistent counts and let the
                # point read refuse conflicting evidence, even if a verdict also exists.
                groups = group_records_table.c
                declared = func.max(groups.member_count)
                all_lost = (
                    select(losses.group_id)
                    .outerjoin(group_records_table, and_(groups.run_id == losses.run_id, groups.group_id == losses.group_id))
                    .where(losses.run_id == run_id, losses.closer_name == closer_name)
                    .group_by(losses.group_id)
                    .having(or_(declared.is_(None), func.count() >= declared))
                )
                arms.append(next_groups(all_lost, losses.group_id))
        found = [arm.subquery() for arm in arms]
        first, *rest = (select(arm.c.group_id) for arm in found)
        evidence = first.union(*rest).subquery() if rest else found[0]
        candidates = (
            select(
                literal(closer_name).label("closer_name"),
                evidence.c.group_id,
                func.row_number().over(order_by=evidence.c.group_id).label("position"),
            )
            .order_by(evidence.c.group_id)
            .limit(_FAILURE_CANDIDATE_PAGE_SIZE)
            .subquery()
        )
        survives: list[ColumnElement[bool]] = []
        delivered: ColumnElement[bool] | None = None
        if enclosing_fork_closers:
            delivered = self._has_delivered_enclosing_loss(
                run_id=run_id,
                candidates=candidates,
                fork_branch_closers=fork_branch_closers,
                enclosing_fork_closers=enclosing_fork_closers,
                best_effort_by_opener=best_effort_by_opener,
                collector_by_node=collector_by_node,
                scope_opener_nodes=scope_opener_nodes,
            )
            if collector_by_node:
                # Empty verdicts have their own proof. A stray frame must not make one look delivered.
                records = group_records_table
                claims_empty = (
                    select(1)
                    .join_from(failures, records, and_(records.c.run_id == failures.c.run_id, records.c.group_id == failures.c.group_id))
                    .where(
                        failures.c.run_id == run_id,
                        failures.c.group_id == candidates.c.group_id,
                        or_(failures.c.failure_reason == CollectorGroupFailureReason.EMPTY_EXPANSION.value, records.c.member_count == 0),
                        candidates.c.closer_name.in_(tuple(collector_by_node.values())),
                    )
                    .correlate(candidates)
                    .exists()
                )
                delivered = and_(~claims_empty, delivered)
            invalid_lineage = self._has_invalid_group_member_lineage(
                run_id=run_id, group_id=candidates.c.group_id, dialect_name=self._dialect_name
            )
            # CASE gates the member scan on delivery.
            survives.append(case((delivered, invalid_lineage), else_=True))
        if coalesce_closer_nodes and fork_branch_closers:
            survives.append(
                ~self._has_released_coalesce_candidate(
                    run_id=run_id,
                    candidates=candidates,
                    coalesce_closer_nodes=coalesce_closer_nodes,
                    fork_branch_closers=fork_branch_closers,
                )
            )
        if empty_collector_by_opener:
            opener = (
                self._expand_group_opener_query(run_id=run_id, group_id=candidates.c.group_id, opener_node_ids=scope_opener_nodes)
                .with_only_columns(func.min(node_states_table.c.node_id))
                .having(func.count(node_states_table.c.node_id.distinct()) == 1)
                .correlate(candidates)
                .scalar_subquery()
            )
            expected_node = case(dict(empty_collector_by_opener), value=opener)
            survives.append(
                ~self._empty_collector_verdict_query(run_id=run_id, group_id=candidates.c.group_id, node_id=expected_node)
                .where(candidates.c.closer_name.in_(tuple(collector_by_node.values())))
                .correlate(candidates)
                .exists()
            )
        delivery_unproven = false() if delivered is None else func.coalesce(delivered, false())
        # The limit removes nothing. It keeps the database from merging this
        # query into the outer one, which would test each group twice.
        tested = (
            select(
                candidates.c.group_id,
                candidates.c.position,
                case((and_(true(), *survives), delivery_unproven)).label("delivery_unproven"),
            )
            .order_by(candidates.c.group_id)
            .limit(_FAILURE_CANDIDATE_PAGE_SIZE)
            .subquery()
        )
        return (
            select(tested.c.group_id, tested.c.position, tested.c.delivery_unproven)
            .where(or_(tested.c.delivery_unproven.is_not(None), tested.c.position == _FAILURE_CANDIDATE_PAGE_SIZE))
            .order_by(tested.c.group_id)
        )

    @staticmethod
    def _has_invalid_group_member_lineage(*, run_id: str, group_id: str | ColumnElement[str], dialect_name: str) -> ColumnElement[bool]:
        """Mirror the group settlement check for candidates the page can prune."""
        member = token_lineage_frames_table.alias("group_member")
        path = token_lineage_frames_table.alias("member_path")
        record = group_records_table.alias("member_group")
        opener = token_lineage_frames_table.alias("member_opener_path")
        carrier_path = (path.c.token_id == member.c.token_id, path.c.run_id == member.c.run_id)
        opener_path = (opener.c.token_id == record.c.opener_token_id, opener.c.run_id == record.c.run_id)

        def invalid_frame(frames: FromClause) -> ColumnElement[bool]:
            invalid = [frames.c.group_id == "", frames.c.member_key == "", frames.c.kind.not_in(tuple(kind.value for kind in FrameKind))]
            if dialect_name == "sqlite":
                invalid.extend(
                    (
                        func.typeof(frames.c.depth) != "integer",
                        func.typeof(frames.c.group_id) != "text",
                        func.typeof(frames.c.member_key) != "text",
                    )
                )
            return or_(*invalid)

        # With integer depths, the primary key guarantees uniqueness and
        # the extrema and row count establish density. Check suffixes too.
        invalid_carrier_path = (
            select(func.count())
            .where(*carrier_path)
            .having(
                or_(
                    func.min(path.c.depth) != 0,
                    func.max(path.c.depth) != func.count() - 1,
                    func.count().filter(invalid_frame(path)) > 0,
                )
            )
            .correlate(member)
            .exists()
        )
        opener_last_depth = select(func.max(opener.c.depth)).where(*opener_path).correlate(record).scalar_subquery()
        invalid_opener_path = select(1).where(*opener_path, or_(opener.c.depth < 0, invalid_frame(opener))).correlate(record).exists()
        matching_opener_frame = (
            select(1)
            .where(
                *opener_path,
                opener.c.depth == path.c.depth,
                opener.c.kind == path.c.kind,
                opener.c.group_id == path.c.group_id,
                opener.c.member_key == path.c.member_key,
            )
            .correlate(record, path)
            .exists()
        )
        crossed_prefix = (
            select(1).where(*carrier_path, path.c.depth < member.c.depth, ~matching_opener_frame).correlate(member, record).exists()
        )
        # Each occurrence must sit immediately after the opener's full path.
        # Two occurrences on one token have distinct depths, so one must fail.
        # The dense carrier prefix proves every opener depth exists within those bounds.
        return (
            select(1)
            .select_from(member.outerjoin(record, and_(record.c.run_id == member.c.run_id, record.c.group_id == member.c.group_id)))
            .where(
                member.c.run_id == run_id,
                member.c.group_id == group_id,
                or_(
                    invalid_carrier_path,
                    record.c.group_id.is_(None),
                    invalid_opener_path,
                    member.c.depth != func.coalesce(opener_last_depth + 1, 0),
                    crossed_prefix,
                ),
            )
            .correlate_except(member, record)
            .exists()
        )

    def _has_released_coalesce_candidate(
        self,
        *,
        run_id: str,
        candidates: Subquery,
        coalesce_closer_nodes: Mapping[str, str],
        fork_branch_closers: Mapping[str, str],
    ) -> Exists:
        records = group_records_table
        frames = token_lineage_frames_table.alias("roster_frame")
        losses = group_losses_table.alias("candidate_loss")
        scope = (frames.c.run_id == run_id, frames.c.group_id == candidates.c.group_id)
        wrong_kind = select(1).where(*scope, frames.c.kind == FrameKind.EXPAND.value).limit(1).correlate(candidates).exists()
        branches = (
            values(column("member_key", String), column("closer_name", String)).data(list(fork_branch_closers.items())).cte("fork_branches")
        )
        # Sort the configured keys in SQL, using the same collation as the frame index.
        by_closer = branches.c.closer_name
        by_member = branches.c.member_key
        roster = select(
            by_closer,
            by_member,
            func.lead(by_member).over(partition_by=by_closer, order_by=by_member).label("next_key"),
            func.row_number().over(partition_by=by_closer, order_by=by_member).label("position"),
        ).cte("ordered_fork_roster")

        def has_frame_in_gap(*bounds: ColumnElement[bool]) -> ColumnElement[bool]:
            return select(frames.c.token_id).where(*scope, *bounds).limit(1).correlate(candidates, roster).scalar_subquery().is_not(None)

        outside_roster = (
            select(1)
            .where(
                roster.c.closer_name == candidates.c.closer_name,
                or_(
                    and_(roster.c.position == 1, has_frame_in_gap(frames.c.member_key < roster.c.member_key)),
                    and_(
                        roster.c.next_key.is_not(None),
                        has_frame_in_gap(frames.c.member_key > roster.c.member_key, frames.c.member_key < roster.c.next_key),
                    ),
                    and_(roster.c.next_key.is_(None), has_frame_in_gap(frames.c.member_key > roster.c.member_key)),
                ),
            )
            .correlate(candidates)
            .exists()
        )
        has_roster = select(1).where(branches.c.closer_name == candidates.c.closer_name).correlate(candidates).exists()
        # A closer with no roster cannot account for any frame in the group.
        wrong_member = or_(outside_roster, and_(~has_roster, has_frame_in_gap()))
        wrong_loss = (
            select(1)
            .where(
                losses.c.run_id == run_id,
                losses.c.group_id == candidates.c.group_id,
                losses.c.closer_name == candidates.c.closer_name,
                ~group_loss_has_frame(losses, kind=FrameKind.FORK),
            )
            .correlate(candidates)
            .exists()
        )
        closer_node = case(dict(coalesce_closer_nodes), value=candidates.c.closer_name)
        # Probe each candidate's own carriers. A set of the run's released
        # groups would be built again for every page.
        carriers = token_lineage_frames_table.alias("released_carrier")
        states = node_states_table.c
        released = (
            select(1)
            .where(
                carriers.c.run_id == run_id,
                carriers.c.group_id == candidates.c.group_id,
                select(1)
                .where(
                    states.token_id == carriers.c.token_id,
                    (states.run_id == carriers.c.run_id).is_(True),
                    states.node_id == closer_node,
                    states.completed_at.is_not(None),
                    states.status == NodeStateStatus.COMPLETED.value,
                )
                .correlate(carriers, candidates)
                .exists(),
            )
            .correlate(candidates)
            .exists()
        )
        return (
            select(1)
            .where(
                released,
                records.c.run_id == run_id,
                records.c.group_id == candidates.c.group_id,
                records.c.kind == FrameKind.FORK.value,
                ~wrong_kind,
                ~wrong_member,
                ~wrong_loss,
            )
            .correlate(candidates)
            .exists()
        )

    @staticmethod
    def _verified_collector_delivery(
        *,
        run_id: str,
        closer: ColumnElement[str],
        delivery: FromClause,
        best_effort_by_opener: Mapping[str, str],
        collector_by_node: Mapping[str, str],
        scope_opener_nodes: Sequence[str],
    ) -> ColumnElement[bool]:
        """Only prune deliveries whose evidence agrees with the best_effort point read."""
        records = group_records_table.c
        losses = group_losses_table.c
        frames = token_lineage_frames_table.c
        failures = collector_group_failures_table.c
        states = node_states_table.c
        node = case({name: node_id for node_id, name in collector_by_node.items()}, value=closer)
        opener = (
            select(func.min(states.node_id))
            .where(
                checked_only(states.run_id == run_id), states.token_id == records.opener_token_id, states.node_id.in_(scope_opener_nodes)
            )
            .having(func.count(states.node_id.distinct()) == 1)
            .correlate(group_records_table)
            .scalar_subquery()
        )
        # Each loss names a distinct member and must have that exact EXPAND
        # frame. Equality with the minted and declared counts proves coverage.
        loss_count = (
            select(func.count())
            .where(losses.run_id == run_id, losses.closer_name == closer, losses.group_id == records.group_id)
            .correlate_except(group_losses_table)
        )
        minted = (
            select(func.count(frames.member_key.distinct()))
            .where(frames.run_id == run_id, frames.group_id == records.group_id)
            .correlate(group_records_table)
            .scalar_subquery()
        )
        verdict = select(1).where(failures.run_id == run_id, failures.group_id == records.group_id).correlate(group_records_table).exists()
        carriers = group_member_candidates(
            run_id=run_id, kind=FrameKind.FORK, group_id=delivery.c.group_id, member_key=delivery.c.member_key
        )
        # Multiple candidates need the point read's ancestry walk. A delivery
        # attached to a consumed predecessor is not proof of settlement.
        unique_opener = (
            carriers.with_only_columns(func.count())
            .having(func.count() == 1, func.min(carriers.selected_columns.token_id) == records.opener_token_id)
            .exists()
        )
        return and_(
            unique_opener,
            records.kind == FrameKind.EXPAND.value,
            records.closes_group_id.is_(None),
            records.member_count > 0,
            case(dict(best_effort_by_opener), value=opener) == closer,
            or_(
                # A partial roster can owe an ordinary recorded plugin failure.
                and_(verdict, delivery.c.reason == GROUP_FAILED_REASON, loss_count.scalar_subquery() < records.member_count),
                and_(
                    ~verdict,
                    delivery.c.reason == GroupSettlementReason.ALL_MEMBERS_LOST.value,
                    minted == records.member_count,
                    loss_count.where(group_loss_has_frame(kind=FrameKind.EXPAND)).scalar_subquery() == records.member_count,
                    loss_count.scalar_subquery() == records.member_count,
                    ~BarrierRestoreReadModel._collector_activity(
                        run_id=run_id, group_id=records.group_id, node_id=node, opener_token_id=records.opener_token_id
                    ),
                ),
            ),
        )

    @staticmethod
    def _has_delivered_enclosing_loss(
        *,
        run_id: str,
        candidates: Subquery,
        fork_branch_closers: Mapping[str, str],
        enclosing_fork_closers: Mapping[str, str],
        best_effort_by_opener: Mapping[str, str] | None,
        collector_by_node: Mapping[str, str],
        scope_opener_nodes: Sequence[str],
    ) -> Exists:
        """Find delivery evidence for a candidate whose member lineage still needs checking."""
        records = group_records_table
        own_frame = token_lineage_frames_table.alias("failure_witness")
        ancestor = token_lineage_frames_table.alias("ancestor_frame")
        opener_frame = token_lineage_frames_table.alias("opener_frame")
        enclosing_loss = group_losses_table.alias("enclosing_loss")
        witness_token = group_member_witness_query(run_id=run_id, group_id=candidates.c.group_id).correlate(candidates).scalar_subquery()
        parent_closer = case(dict(enclosing_fork_closers), value=candidates.c.closer_name)
        ancestor_closer = case(dict(fork_branch_closers), value=ancestor.c.member_key)
        query = (
            select(1)
            .where(
                records.c.run_id == run_id,
                records.c.group_id == candidates.c.group_id,
                own_frame.c.run_id == records.c.run_id,
                own_frame.c.group_id == records.c.group_id,
                own_frame.c.token_id == witness_token,
                ancestor.c.run_id == own_frame.c.run_id,
                ancestor.c.token_id == own_frame.c.token_id,
                ancestor.c.depth < own_frame.c.depth,
                ancestor.c.kind == FrameKind.FORK.value,
                ancestor_closer == parent_closer,
                opener_frame.c.run_id == records.c.run_id,
                opener_frame.c.token_id == records.c.opener_token_id,
                opener_frame.c.depth == ancestor.c.depth,
                opener_frame.c.kind == ancestor.c.kind,
                opener_frame.c.group_id == ancestor.c.group_id,
                opener_frame.c.member_key == ancestor.c.member_key,
                enclosing_loss.c.run_id == ancestor.c.run_id,
                enclosing_loss.c.closer_name == parent_closer,
                enclosing_loss.c.group_id == ancestor.c.group_id,
                enclosing_loss.c.member_key == ancestor.c.member_key,
                enclosing_loss.c.token_id == records.c.opener_token_id,
                group_loss_has_frame(enclosing_loss, kind=FrameKind.FORK),
            )
            .correlate(candidates)
        )
        if best_effort_by_opener:
            query = query.where(
                or_(
                    candidates.c.closer_name.not_in(tuple(best_effort_by_opener.values())),
                    BarrierRestoreReadModel._verified_collector_delivery(
                        run_id=run_id,
                        closer=candidates.c.closer_name,
                        delivery=enclosing_loss,
                        best_effort_by_opener=best_effort_by_opener,
                        collector_by_node=collector_by_node,
                        scope_opener_nodes=scope_opener_nodes,
                    ),
                )
            )
        return query.exists()

    def get_completed_group_ids_for_nodes(
        self,
        run_id: str,
        node_ids: frozenset[str],
    ) -> set[tuple[str, str]]:
        """Completed ``(node_id, group_id)`` pairs -- the group-keyed restore sweep.

        DEPTH-AGNOSTIC (I-6): same any-depth join as
        ``has_completed_group_for_node``. A token whose lineage path carries
        MULTIPLE group_ids (nested groups) emits one ``(node_id, group_id)``
        pair PER depth once it completes at that node -- an enclosing
        group's id appears here alongside its nested group's id, not just
        the innermost one.
        """
        if not node_ids:
            return set()
        query = _completed_group_pairs(run_id, node_ids)
        rows = self._ops.execute_fetchall(query)
        return {(row.node_id, row.group_id) for row in rows}

    def get_released_group_ids_for_nodes(
        self,
        run_id: str,
        node_ids: frozenset[str],
    ) -> set[tuple[str, str]]:
        """Status-COMPLETED ``(node_id, group_id)`` pairs -- the group-keyed
        released sweep (F-1, elspeth-14660ce1c0).

        Released-only sibling of :meth:`get_completed_group_ids_for_nodes`:
        a FAILED closure has ``completed_at`` set too, so a released-group
        classification must filter on status. Two sibling fork groups can
        share a row_id at one row_union node (spec §5, arch-M1), so the
        crash-window holdless-reconcile's release probe discriminates by
        GROUP, never by row. DEPTH-AGNOSTIC (I-6) like its completed-pairs
        sibling: a token whose lineage path carries multiple group_ids
        emits one ``(node_id, group_id)`` pair per depth once it releases at
        that node.
        """
        if not node_ids:
            return set()
        query = _completed_group_pairs(run_id, node_ids).where(node_states_table.c.status == NodeStateStatus.COMPLETED.value)
        rows = self._ops.execute_fetchall(query)
        return {(row.node_id, row.group_id) for row in rows}

    def row_id_for_token(self, *, run_id: str, token_id: str) -> str | None:
        """Return the durable row_id for one token, or None if it never minted.

        The unified ``group_losses`` ledger carries no ``row_id`` (spec
        §5/§6.2); the barrier intake coordinator resolves the row-scoped
        ``scope_row_id`` for its two group-loss replay fires (the row_union
        completion and the coalesce merge) from the token's own
        durable row here. Every group-keyed executor call takes
        ``loss.group_id`` directly and never needs this.
        """
        query = select(tokens_table.c.row_id).where(
            tokens_table.c.token_id == token_id,
            tokens_table.c.run_id == run_id,
        )
        row = self._ops.execute_fetchone(query)
        return None if row is None else str(row.row_id)

    def has_group_loss(self, *, run_id: str, closer_name: str, group_id: str) -> bool:
        """Return whether the unified ledger records any loss for one bound group.

        WS4 Task 12 re-key: replaces ``has_branch_loss_for_group`` (retired —
        that method joined through ``tokens`` to recover a row_id the
        unified ``group_losses`` ledger never needed in the first place;
        ``group_losses`` carries ``group_id`` directly, spec §6.2
        unification). No dual read — the join predecessor is gone, not kept
        alongside this as a second path.
        """
        query = group_member_loss_query(run_id=run_id, closer_name=closer_name, group_id=group_id, kind=FrameKind.FORK)
        return bool(validated_member_loss_reasons(self._ops.execute_fetchall(query)))

    def has_group_member_loss(self, *, run_id: str, closer_name: str, group_id: str, member_key: str) -> bool:
        """Return whether the durable group_losses ledger records THIS member's loss.

        Unlike ``has_branch_loss_for_group`` (row+closer_name-keyed, a
        retired-table compatibility shape), ``group_losses`` carries
        ``group_id`` and ``member_key`` directly (spec §6.2 unification) —
        no join through ``tokens`` needed. WS4 fix-round 2 (I-4): the
        collector's in-memory ``has_recorded_member_loss`` consults this as
        its durable fallback, since a resumed worker's in-memory
        ``_pending`` state carries no history of losses recorded before
        open, after close, or across a takeover.
        """
        query = group_member_loss_query(run_id=run_id, closer_name=closer_name, group_id=group_id, kind=FrameKind.EXPAND).where(
            group_losses_table.c.member_key == member_key
        )
        return bool(validated_member_loss_reasons(self._ops.execute_fetchall(query)))

    def get_group_member_losses(self, *, run_id: str, closer_name: str, group_id: str) -> dict[str, str]:
        """member_key -> reason for EVERY recorded loss of one bound group,
        adopted or not (§E.4 takeover restore read, collector twin of
        ``list_group_losses``).

        WS4 fix-round 2 (b): a takeover executor rebuilds ``pending.lost``
        from this at restore. It must read the FULL ledger — the
        journal-first replay only ever sees ``list_unadopted_group_losses``,
        and a loss the crashed leader already adopted is in neither the
        unadopted queue nor the rebuilt executor's memory unless this read
        supplies it. Append-only ledger, first durable record per member
        wins (``record_group_loss`` is idempotent on the natural key), so
        one reason per member_key.
        """
        query = group_member_loss_query(run_id=run_id, closer_name=closer_name, group_id=group_id, kind=FrameKind.EXPAND)
        return validated_member_loss_reasons(self._ops.execute_fetchall(query))

    def find_failed_unrouted_terminal_token_ids(self, run_id: str, token_ids: Sequence[str]) -> frozenset[str]:
        """Token ids holding terminal ``(FAILURE, UNROUTED)`` outcomes.

        This is the ADR-030 §E.3a restore reconcile signature for a crash after
        terminal writes but before BLOCKED scheduler rows are released: an
        aggregation flush's Tier-1 cross-check violation
        (``RowProcessor._record_flush_violation``), a late row_union arrival,
        and a row_union failed closure. A failed flush's discard terminals
        commit inside ``complete_barrier`` with the release (operator ruling
        B3), so ``(FAILURE, QUARANTINED_AT_SOURCE)`` is deliberately not read.
        """
        if not token_ids:
            return frozenset()
        # A barrier's member set has no row cap: the read runs in chunks of the
        # shared bind budget through one read snapshot.
        chunk_rows = self._ops.execute_fetchall_many(
            [
                select(token_outcomes_table.c.token_id)
                .where(token_outcomes_table.c.run_id == run_id)
                .where(token_outcomes_table.c.token_id.in_(chunk))
                .where(token_outcomes_table.c.completed == 1)
                .where(token_outcomes_table.c.outcome == TerminalOutcome.FAILURE.value)
                .where(token_outcomes_table.c.path == TerminalPath.UNROUTED.value)
                for chunk in bind_budget_chunks(tuple(token_ids))
            ]
        )
        return frozenset(row.token_id for rows in chunk_rows for row in rows)

    def get_recorded_coalesce_failure(
        self, run_id: str, node_id: str, items: Sequence[TokenWorkItem]
    ) -> tuple[str, tuple[TokenWorkItem, ...]] | None:
        """Recover the original group verdict from the atomically failed, still-blocked holds."""
        by_token = {item.token_id: item for item in items}
        states = node_states_table.c
        rows = self._ops.execute_fetchall_many(
            [
                select(states.token_id, states.error_json).where(
                    checked_only(states.run_id == run_id),
                    states.node_id == node_id,
                    states.status == NodeStateStatus.FAILED.value,
                    states.token_id.in_(chunk),
                )
                for chunk in bind_budget_chunks(tuple(by_token))
            ]
        )
        members: dict[str, TokenWorkItem] = {}
        expected: tuple[str, ...] = ()
        cause: str | None = None
        for chunk_rows in rows:
            for row in chunk_rows:
                try:
                    verdict = _recorded_coalesce_group_verdict(row.error_json)
                except (AuditIntegrityError, KeyError, TypeError, ValueError) as exc:
                    raise AuditIntegrityError(f"Malformed failed coalesce hold for token {row.token_id!r}") from exc
                if verdict is None:
                    continue
                reason, branches = verdict
                own = innermost_own_frame(
                    by_token[row.token_id].lineage_path, is_release_group=lambda gid: self._is_release_group(run_id=run_id, group_id=gid)
                )
                if own is None or own[1].kind is not FrameKind.FORK:
                    raise AuditIntegrityError(f"Failed coalesce hold for token {row.token_id!r} has no owning FORK frame")
                branch = own[1].member_key
                if branch in members or (cause is not None and verdict != (cause, expected)):
                    raise AuditIntegrityError(f"Failed coalesce holds at {node_id!r} disagree on their roster or cause")
                cause, expected = reason, branches
                members[branch] = by_token[row.token_id]
        if cause is None:
            return None
        if len(expected) != len(members) or set(expected) != set(members):
            raise AuditIntegrityError(f"Failed coalesce holds at {node_id!r} do not cover their recorded branch roster")
        return cause, tuple(members[branch] for branch in expected)

    def get_committed_collector_residual(
        self,
        *,
        run_id: str,
        collector_node_id: str,
        collector_name: str,
        group_id: str,
        items: Sequence[TokenWorkItem],
    ) -> CommittedCollectorResidual:
        """Prove the whole unpublished collector verdict before repairing any survivor."""
        with self._ops.read_snapshot() as snapshot:
            return read_collector_residual(
                snapshot,
                run_id=run_id,
                collector_node_id=collector_node_id,
                collector_name=collector_name,
                group_id=group_id,
                items=items,
            )

    def get_committed_coalesce_residual(
        self,
        run_id: str,
        *,
        coalesce_node_id: str,
        coalesce_name: str,
        group_id: str,
        blocked_token_ids: Sequence[str],
    ) -> CommittedCoalesceResidual | None:
        """Return an exact completed coalesce effect still lacking continuation.

        elspeth-8655045f98 (arch-M1 site #4): keyed on group_id, not row_id.
        Two sibling fork groups can share row_id and each commit their own
        completed merge at this node — a row_id-only predicate cannot tell
        them apart and misreads the second legitimate residual as
        corruption (found >1 completed effect receipt). group_id is
        collision-free: it is the closing FORK group's id, written by the
        coalesce writer from its own pre-pop shared_group_id.
        """
        if not blocked_token_ids:
            return None
        effect_rows = self._ops.execute_fetchall(
            select(coalesce_effects_table)
            .where(coalesce_effects_table.c.run_id == run_id)
            .where(coalesce_effects_table.c.coalesce_node_id == coalesce_node_id)
            .where(coalesce_effects_table.c.group_id == group_id)
            .where(coalesce_effects_table.c.status == "completed")
            .order_by(coalesce_effects_table.c.effect_id)
        )
        if not effect_rows:
            outcomes = token_outcomes_table.c
            for offset in range(0, len(blocked_token_ids), _TOKEN_ID_CHUNK_SIZE):
                chunk = blocked_token_ids[offset : offset + _TOKEN_ID_CHUNK_SIZE]
                if (
                    self._ops.execute_fetchone(
                        select(outcomes.token_id)
                        .where(
                            outcomes.run_id == run_id,
                            outcomes.token_id.in_(chunk),
                            outcomes.completed == 1,
                            outcomes.path == TerminalPath.COALESCED.value,
                        )
                        .limit(1)
                    )
                    is not None
                ):
                    raise AuditIntegrityError("Coalesced parent lacks a completed effect receipt")
            return None
        if len(effect_rows) != 1:
            raise AuditIntegrityError(f"Coalesce residual {coalesce_name!r}/{group_id!r} has {len(effect_rows)} completed effect receipts")
        effect = effect_rows[0]
        members = self._ops.execute_fetchall(
            select(
                coalesce_effect_members_table.c.parent_token_id,
                coalesce_effect_members_table.c.parent_state_id,
                coalesce_effect_members_table.c.ordinal,
            )
            .where(coalesce_effect_members_table.c.run_id == run_id)
            .where(coalesce_effect_members_table.c.effect_id == effect.effect_id)
            .order_by(coalesce_effect_members_table.c.ordinal)
        )
        member_ids = tuple(str(row.parent_token_id) for row in members)
        if (
            not member_ids
            or tuple(int(row.ordinal) for row in members) != tuple(range(len(members)))
            or any(type(row.parent_state_id) is not str or not row.parent_state_id for row in members)
        ):
            raise AuditIntegrityError(f"Coalesce residual effect {effect.effect_id!r} has incomplete ordered membership")
        blocked_set = frozenset(blocked_token_ids)
        member_set = frozenset(member_ids)
        blocked_members = member_set & blocked_set
        if not blocked_members:
            return None
        if blocked_members != member_set:
            raise AuditIntegrityError(f"Coalesce residual effect {effect.effect_id!r} has only a partial BLOCKED member set")

        terminal_rows = []
        for i in range(0, len(member_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = member_ids[i : i + _TOKEN_ID_CHUNK_SIZE]
            terminal_rows.extend(
                self._ops.execute_fetchall(
                    select(
                        token_outcomes_table.c.token_id,
                        token_outcomes_table.c.outcome,
                        token_outcomes_table.c.path,
                    )
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.token_id.in_(chunk))
                    .where(token_outcomes_table.c.completed == 1)
                )
            )
        if len(terminal_rows) != len(member_ids):
            raise AuditIntegrityError(f"Coalesce residual effect {effect.effect_id!r} lacks exact terminal parent outcomes")
        terminals = {str(row.token_id): row for row in terminal_rows}
        if len(terminals) != len(member_ids):
            raise AuditIntegrityError(f"Coalesce residual effect {effect.effect_id!r} has duplicate terminal parent outcomes")
        for member_id in member_ids:
            outcome = terminals[member_id]
            # member-outcome join binding retired with the outcome column;
            # the result-token binding (tokens.join_group_id + composite FK)
            # is the durable anchor, checked below.
            if not (outcome.outcome == TerminalOutcome.SUCCESS.value and outcome.path == TerminalPath.COALESCED.value):
                raise AuditIntegrityError(f"Coalesce residual effect {effect.effect_id!r} has divergent parent outcomes")

        token = self._ops.execute_fetchone(
            select(
                tokens_table.c.token_id,
                tokens_table.c.row_id,
                tokens_table.c.join_group_id,
                tokens_table.c.token_data_ref,
                tokens_table.c.step_in_pipeline,
            )
            .where(tokens_table.c.run_id == run_id)
            .where(tokens_table.c.token_id == effect.result_token_id)
        )
        if (
            token is None
            or token.row_id != effect.row_id
            or not token.join_group_id
            or token.join_group_id != effect.result_join_group_id
            or token.token_data_ref != effect.expected_token_data_ref
            or token.step_in_pipeline != effect.step_in_pipeline
            or type(token.token_data_ref) is not str
            or type(token.step_in_pipeline) is not int
        ):
            raise AuditIntegrityError(f"Coalesce residual effect {effect.effect_id!r} has divergent result-token identity")
        require_coalesce_hashes(member_ids, token.step_in_pipeline, token.token_data_ref, effect.parent_set_hash, effect.effect_hash)
        has_result_outcome = self._ops.execute_fetchone(
            select(token_outcomes_table.c.outcome_id)
            .where(token_outcomes_table.c.run_id == run_id)
            .where(token_outcomes_table.c.token_id == token.token_id)
            .limit(1)
        )
        has_result_work = self._ops.execute_fetchone(
            select(token_work_items_table.c.work_item_id)
            .where(token_work_items_table.c.run_id == run_id)
            .where(token_work_items_table.c.token_id == token.token_id)
            .limit(1)
        )
        if has_result_outcome is not None or has_result_work is not None:
            raise AuditIntegrityError(f"Coalesce residual effect {effect.effect_id!r} result already has continuation evidence")
        return CommittedCoalesceResidual(
            effect_id=str(effect.effect_id),
            coalesce_node_id=coalesce_node_id,
            coalesce_name=coalesce_name,
            row_id=str(effect.row_id),
            result_token_id=str(token.token_id),
            result_lineage_path=self._load_lineage_paths(run_id, [str(token.token_id)])[str(token.token_id)],
            result_join_group_id=str(token.join_group_id),
            token_data_ref=token.token_data_ref,
            step_in_pipeline=token.step_in_pipeline,
            member_token_ids=member_ids,
        )

    def list_committed_aggregation_residuals(
        self,
        run_id: str,
        *,
        aggregation_node_id: str,
        blocked_token_ids: Sequence[str],
    ) -> tuple[CommittedAggregationResidual, ...]:
        """Return exact committed aggregation receipts still stranded BLOCKED.

        A receipt is admitted only when the completed batch/node result, exact
        ordered membership, terminal BATCH_CONSUMED inputs, claimed expansion
        group, ordered self-contained child tokens, and absence of any child
        scheduler/outcome continuation agree. Partial or mixed images fail
        closed instead of being mistaken for replayable buffered work.
        """
        if not blocked_token_ids:
            return ()

        consumed_rows = []
        for i in range(0, len(blocked_token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = tuple(blocked_token_ids[i : i + _TOKEN_ID_CHUNK_SIZE])
            consumed_rows.extend(
                self._ops.execute_fetchall(
                    select(token_outcomes_table.c.token_id, token_outcomes_table.c.batch_id)
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.token_id.in_(chunk))
                    .where(token_outcomes_table.c.completed == 1)
                    .where(token_outcomes_table.c.outcome == TerminalOutcome.TRANSIENT.value)
                    .where(token_outcomes_table.c.path == TerminalPath.BATCH_CONSUMED.value)
                    .order_by(token_outcomes_table.c.batch_id, token_outcomes_table.c.token_id)
                )
            )
        batch_ids = tuple(sorted({str(row.batch_id) for row in consumed_rows if row.batch_id is not None}))
        residuals: list[CommittedAggregationResidual] = []
        blocked_set = frozenset(blocked_token_ids)

        for batch_id in batch_ids:
            batch_row = self._ops.execute_fetchone(
                select(
                    batches_table.c.batch_id,
                    batches_table.c.aggregation_node_id,
                    batches_table.c.expansion_group_id,
                    batches_table.c.status,
                    node_states_table.c.status.label("node_state_status"),
                    node_states_table.c.output_hash,
                )
                .select_from(
                    batches_table.join(
                        node_states_table,
                        and_(
                            batches_table.c.aggregation_state_id == node_states_table.c.state_id,
                            batches_table.c.run_id == node_states_table.c.run_id,
                        ),
                    )
                )
                .where(batches_table.c.batch_id == batch_id)
                .where(batches_table.c.run_id == run_id)
                .where(batches_table.c.aggregation_node_id == aggregation_node_id)
            )
            if batch_row is None:
                batch_identity = self._ops.execute_fetchone(
                    select(batches_table.c.aggregation_node_id, batches_table.c.status)
                    .where(batches_table.c.batch_id == batch_id)
                    .where(batches_table.c.run_id == run_id)
                )
                if (
                    batch_identity is not None
                    and batch_identity.aggregation_node_id == aggregation_node_id
                    and batch_identity.status != BatchStatus.COMPLETED.value
                ):
                    continue
                raise AuditIntegrityError(
                    f"Committed aggregation residual batch {batch_id!r} is missing, foreign, or belongs to another node"
                )
            if (
                batch_row.status != BatchStatus.COMPLETED.value
                or batch_row.node_state_status != NodeStateStatus.COMPLETED.value
                or type(batch_row.expansion_group_id) is not str
                or not batch_row.expansion_group_id
                or type(batch_row.output_hash) is not str
                or not batch_row.output_hash
            ):
                raise AuditIntegrityError(
                    f"Committed aggregation residual batch {batch_id!r} lacks a completed node/result expansion receipt"
                )

            member_rows = self._ops.execute_fetchall(
                select(batch_members_table.c.token_id, batch_members_table.c.ordinal)
                .where(batch_members_table.c.batch_id == batch_id)
                .where(batch_members_table.c.run_id == run_id)
                .order_by(batch_members_table.c.ordinal)
            )
            member_ids = tuple(str(row.token_id) for row in member_rows)
            if not member_ids or tuple(int(row.ordinal) for row in member_rows) != tuple(range(len(member_rows))):
                raise AuditIntegrityError(f"Committed aggregation residual batch {batch_id!r} has non-contiguous membership")
            if not frozenset(member_ids).issubset(blocked_set):
                raise AuditIntegrityError(
                    f"Committed aggregation residual batch {batch_id!r} is not represented by its exact BLOCKED member set"
                )

            terminal_rows = []
            for i in range(0, len(member_ids), _TOKEN_ID_CHUNK_SIZE):
                chunk = member_ids[i : i + _TOKEN_ID_CHUNK_SIZE]
                terminal_rows.extend(
                    self._ops.execute_fetchall(
                        select(
                            token_outcomes_table.c.token_id,
                            token_outcomes_table.c.outcome,
                            token_outcomes_table.c.path,
                            token_outcomes_table.c.batch_id,
                        )
                        .where(token_outcomes_table.c.run_id == run_id)
                        .where(token_outcomes_table.c.token_id.in_(chunk))
                        .where(token_outcomes_table.c.completed == 1)
                        .order_by(token_outcomes_table.c.token_id, token_outcomes_table.c.recorded_at)
                    )
                )
            terminals_by_token: dict[str, list[Any]] = {}
            for row in terminal_rows:
                terminals_by_token.setdefault(str(row.token_id), []).append(row)
            for member_id in member_ids:
                terminal = terminals_by_token[member_id] if member_id in terminals_by_token else []
                if len(terminal) != 1:
                    raise AuditIntegrityError(
                        f"Committed aggregation residual batch {batch_id!r} member {member_id!r} does not have one terminal outcome"
                    )
                outcome = terminal[0]
                batch_consumed = (
                    outcome.outcome == TerminalOutcome.TRANSIENT.value
                    and outcome.path == TerminalPath.BATCH_CONSUMED.value
                    and outcome.batch_id == batch_id
                )
                quarantined = (
                    outcome.outcome == TerminalOutcome.FAILURE.value
                    and outcome.path == TerminalPath.QUARANTINED_AT_SOURCE.value
                    and outcome.batch_id is None
                )
                if not (batch_consumed or quarantined):
                    raise AuditIntegrityError(
                        f"Committed aggregation residual batch {batch_id!r} member {member_id!r} has a divergent terminal outcome"
                    )

            # expand_group_id retired from tokens (D2 flip): a child of THIS
            # expansion is identified by its own token_lineage_frames row
            # (kind='expand', group_id=batch_row.expansion_group_id) instead
            # of the deleted tokens.expand_group_id column.
            child_rows = self._ops.execute_fetchall(
                select(
                    tokens_table.c.token_id,
                    tokens_table.c.row_id,
                    tokens_table.c.token_data_ref,
                    tokens_table.c.step_in_pipeline,
                    token_parents_table.c.parent_token_id,
                    token_parents_table.c.ordinal,
                )
                .select_from(
                    tokens_table.join(
                        token_parents_table,
                        and_(
                            tokens_table.c.token_id == token_parents_table.c.token_id,
                            tokens_table.c.run_id == token_parents_table.c.run_id,
                        ),
                    ).join(
                        token_lineage_frames_table,
                        and_(
                            tokens_table.c.token_id == token_lineage_frames_table.c.token_id,
                            tokens_table.c.run_id == token_lineage_frames_table.c.run_id,
                        ),
                    )
                )
                .where(tokens_table.c.run_id == run_id)
                .where(token_lineage_frames_table.c.kind == FrameKind.EXPAND.value)
                .where(token_lineage_frames_table.c.group_id == batch_row.expansion_group_id)
                .order_by(token_parents_table.c.ordinal)
            )
            if not child_rows or tuple(int(row.ordinal) for row in child_rows) != tuple(range(len(child_rows))):
                raise AuditIntegrityError(f"Committed aggregation residual batch {batch_id!r} has no exact ordered child set")
            parent_ids = {str(row.parent_token_id) for row in child_rows}
            if len(parent_ids) != 1 or not parent_ids.issubset(frozenset(member_ids)):
                raise AuditIntegrityError(f"Committed aggregation residual batch {batch_id!r} has divergent child parentage")
            # Restore reconstructs a continuation for each of these named children.
            # A matching EXPAND frame alone does not validate the child's mint path.
            try:
                self._load_lineage_paths(run_id, [str(row.token_id) for row in child_rows])
            except AuditIntegrityError as error:
                raise AuditIntegrityError(
                    f"Committed aggregation residual batch {batch_id!r}, group {batch_row.expansion_group_id!r}: {error}"
                ) from error

            children: list[CommittedAggregationChild] = []
            for row in child_rows:
                if type(row.token_data_ref) is not str or not row.token_data_ref or type(row.step_in_pipeline) is not int:
                    raise AuditIntegrityError(f"Committed aggregation residual batch {batch_id!r} has an incomplete child receipt")
                child_has_outcome = self._ops.execute_fetchone(
                    select(token_outcomes_table.c.outcome_id)
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.token_id == row.token_id)
                    .limit(1)
                )
                child_has_work = self._ops.execute_fetchone(
                    select(token_work_items_table.c.work_item_id)
                    .where(token_work_items_table.c.run_id == run_id)
                    .where(token_work_items_table.c.token_id == row.token_id)
                    .limit(1)
                )
                if child_has_outcome is not None or child_has_work is not None:
                    raise AuditIntegrityError(
                        f"Committed aggregation residual batch {batch_id!r} child {row.token_id!r} already has continuation evidence"
                    )
                children.append(
                    CommittedAggregationChild(
                        token_id=str(row.token_id),
                        row_id=str(row.row_id),
                        expand_group_id=str(batch_row.expansion_group_id),
                        token_data_ref=row.token_data_ref,
                        step_in_pipeline=row.step_in_pipeline,
                        parent_token_id=str(row.parent_token_id),
                        ordinal=row.ordinal,
                    )
                )

            residuals.append(
                CommittedAggregationResidual(
                    batch_id=batch_id,
                    aggregation_node_id=aggregation_node_id,
                    output_hash=batch_row.output_hash,
                    member_token_ids=member_ids,
                    children=tuple(children),
                )
            )

        return tuple(residuals)

    def list_committed_aggregation_output_receipts(
        self,
        run_id: str,
        *,
        aggregation_node_id: str,
        blocked_token_ids: Sequence[str],
    ) -> tuple[CommittedAggregationOutputReceipt, ...]:
        """Return completed aggregation outputs that have no routing claim."""
        if not blocked_token_ids:
            return ()
        candidate_batch_ids: set[str] = set()
        for i in range(0, len(blocked_token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = tuple(blocked_token_ids[i : i + _TOKEN_ID_CHUNK_SIZE])
            rows = self._ops.execute_fetchall(
                select(aggregation_results_table.c.batch_id)
                .select_from(
                    aggregation_results_table.join(
                        batch_members_table,
                        and_(
                            aggregation_results_table.c.batch_id == batch_members_table.c.batch_id,
                            aggregation_results_table.c.run_id == batch_members_table.c.run_id,
                        ),
                    ).join(
                        batches_table,
                        and_(
                            aggregation_results_table.c.batch_id == batches_table.c.batch_id,
                            aggregation_results_table.c.run_id == batches_table.c.run_id,
                        ),
                    )
                )
                .where(aggregation_results_table.c.run_id == run_id)
                # A member that an earlier passthrough aggregation released
                # also belongs to that node's completed batch; only this
                # node's receipts can still owe these members a release.
                .where(batches_table.c.aggregation_node_id == aggregation_node_id)
                .where(batch_members_table.c.token_id.in_(chunk))
                .distinct()
            )
            candidate_batch_ids.update(str(row.batch_id) for row in rows)

        blocked_set = frozenset(blocked_token_ids)
        receipts: list[CommittedAggregationOutputReceipt] = []
        claimed_member_ids: set[str] = set()
        for batch_id in sorted(candidate_batch_ids):
            header = self._ops.execute_fetchone(
                select(
                    aggregation_results_table,
                    batches_table.c.aggregation_node_id,
                    batches_table.c.aggregation_state_id.label("batch_state_id"),
                    batches_table.c.expansion_group_id,
                    batches_table.c.status.label("batch_status"),
                    batches_table.c.retry_of_batch_id,
                    node_states_table.c.status.label("node_status"),
                    node_states_table.c.output_hash.label("node_output_hash"),
                )
                .select_from(
                    aggregation_results_table.join(
                        batches_table,
                        and_(
                            aggregation_results_table.c.batch_id == batches_table.c.batch_id,
                            aggregation_results_table.c.run_id == batches_table.c.run_id,
                        ),
                    ).join(
                        node_states_table,
                        and_(
                            aggregation_results_table.c.aggregation_state_id == node_states_table.c.state_id,
                            aggregation_results_table.c.run_id == node_states_table.c.run_id,
                        ),
                    )
                )
                .where(aggregation_results_table.c.batch_id == batch_id)
                .where(aggregation_results_table.c.run_id == run_id)
            )
            if header is None:
                raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} is missing its batch or node state")
            if header.expansion_group_id is not None:
                raise AuditIntegrityError(
                    f"Aggregation result receipt {batch_id!r} already has expansion claim {header.expansion_group_id!r} "
                    "but still has BLOCKED members"
                )
            try:
                output_mode = OutputMode(str(header.output_mode))
            except ValueError as exc:
                raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has unknown output mode") from exc
            shape_parent_valid = (
                (
                    output_mode is OutputMode.TRANSFORM
                    and header.output_shape in {"single", "multi"}
                    and header.expansion_parent_token_id is not None
                )
                or (output_mode is OutputMode.TRANSFORM and header.output_shape == "empty" and header.expansion_parent_token_id is None)
                or (
                    output_mode is OutputMode.PASSTHROUGH
                    and header.output_shape in {"empty", "multi"}
                    and header.expansion_parent_token_id is None
                )
            )
            if (
                header.aggregation_node_id != aggregation_node_id
                or header.batch_state_id != header.aggregation_state_id
                or header.batch_status != BatchStatus.COMPLETED.value
                or header.node_status != NodeStateStatus.COMPLETED.value
                or not shape_parent_valid
                or header.output_hash != header.node_output_hash
                or type(header.output_hash) is not str
            ):
                raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has divergent completion identity")

            member_rows = self._ops.execute_fetchall(
                select(batch_members_table.c.token_id, batch_members_table.c.ordinal)
                .where(batch_members_table.c.batch_id == batch_id)
                .where(batch_members_table.c.run_id == run_id)
                .order_by(batch_members_table.c.ordinal)
            )
            member_ids = tuple(str(row.token_id) for row in member_rows)
            if not member_ids or tuple(int(row.ordinal) for row in member_rows) != tuple(range(len(member_rows))):
                raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has invalid batch membership")
            if not frozenset(member_ids).issubset(blocked_set) or claimed_member_ids.intersection(member_ids):
                raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} lacks an exact non-overlapping BLOCKED member set")

            disposition_rows = self._ops.execute_fetchall(
                select(aggregation_result_members_table)
                .where(aggregation_result_members_table.c.batch_id == batch_id)
                .where(aggregation_result_members_table.c.run_id == run_id)
                .order_by(aggregation_result_members_table.c.ordinal)
            )
            if (
                tuple(int(row.ordinal) for row in disposition_rows) != tuple(range(len(member_ids)))
                or tuple(str(row.token_id) for row in disposition_rows) != member_ids
            ):
                raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has divergent ordered member actions")
            members: list[AggregationResultMember] = []
            for ordinal, row in enumerate(disposition_rows):
                try:
                    action = AggregationMemberAction(str(row.action))
                except ValueError as exc:
                    raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has unknown member action") from exc
                if action is AggregationMemberAction.QUARANTINE:
                    if row.error_hash != sha256(f"quarantined_in_batch:{batch_id}:{ordinal}".encode()).hexdigest()[:16]:
                        raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has divergent quarantine action")
                elif row.error_hash is not None:
                    raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has error_hash on a non-quarantine action")
                members.append(
                    AggregationResultMember(
                        member_ref=TokenRef(token_id=str(row.token_id), run_id=run_id),
                        action=action,
                        error_hash=row.error_hash,
                    )
                )
            actions = tuple(member.action for member in members)
            if output_mode is OutputMode.TRANSFORM and header.output_shape != "empty":
                if any(action not in {AggregationMemberAction.CONSUME_BATCH, AggregationMemberAction.QUARANTINE} for action in actions):
                    raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has illegal transform member actions")
                first_consumed = next(
                    (member.member_ref.token_id for member in members if member.action is AggregationMemberAction.CONSUME_BATCH),
                    None,
                )
                if first_consumed is None or header.expansion_parent_token_id != first_consumed:
                    raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has a divergent expansion parent")
            elif output_mode is OutputMode.TRANSFORM:
                if any(action not in {AggregationMemberAction.DROP_FILTERED, AggregationMemberAction.QUARANTINE} for action in actions):
                    raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has illegal empty transform member actions")
            elif header.output_shape == "multi":
                if any(action is not AggregationMemberAction.CONTINUE_PASSTHROUGH for action in actions):
                    raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has illegal passthrough member actions")
            elif any(action is not AggregationMemberAction.DROP_FILTERED for action in actions):
                raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has illegal empty passthrough member actions")
            terminal_member_ids: list[str] = []
            for i in range(0, len(member_ids), _TOKEN_ID_CHUNK_SIZE):
                chunk = member_ids[i : i + _TOKEN_ID_CHUNK_SIZE]
                terminal_rows = self._ops.execute_fetchall(
                    select(token_outcomes_table.c.token_id)
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.token_id.in_(chunk))
                    .where(token_outcomes_table.c.completed == 1)
                )
                terminal_member_ids.extend(str(row.token_id) for row in terminal_rows)
            if terminal_member_ids:
                raise AuditIntegrityError(
                    f"Aggregation result receipt {batch_id!r} has members with terminal outcomes: {sorted(terminal_member_ids)!r}"
                )
            # A receipt committed by a resumed flush completes a RETRY batch;
            # its members' live BUFFERED acceptances keep the original
            # batch_id (immutable acceptance history), so the liveness proof
            # binds against the durable retry lineage.
            lineage_batch_ids = frozenset(
                batch_retry_lineage_ids(
                    self._ops.execute_fetchone,
                    batch_id=batch_id,
                    run_id=run_id,
                    aggregation_node_id=aggregation_node_id,
                    retry_of_batch_id=(str(header.retry_of_batch_id) if header.retry_of_batch_id is not None else None),
                )
            )
            for member_id in member_ids:
                live = self.list_live_buffered_outcomes(
                    TokenRef(token_id=member_id, run_id=run_id), aggregation_node_id=aggregation_node_id
                )
                if len(live) != 1 or live[0].batch_id not in lineage_batch_ids:
                    raise AuditIntegrityError(
                        f"Aggregation result receipt {batch_id!r} lacks one live BUFFERED outcome per member within the batch retry lineage"
                    )

            output_rows = self._ops.execute_fetchall(
                select(aggregation_result_outputs_table)
                .where(aggregation_result_outputs_table.c.batch_id == batch_id)
                .where(aggregation_result_outputs_table.c.run_id == run_id)
                .order_by(aggregation_result_outputs_table.c.ordinal)
            )
            output_refs = tuple(str(row.token_data_ref) for row in output_rows)
            if (
                tuple(int(row.ordinal) for row in output_rows) != tuple(range(len(output_rows)))
                or (header.output_shape == "empty" and len(output_refs) != 0)
                or (header.output_shape == "single" and len(output_refs) != 1)
                or (header.output_shape == "multi" and len(output_refs) == 0)
                or (output_mode is OutputMode.PASSTHROUGH and header.output_shape == "multi" and len(output_refs) != len(member_ids))
                or any(len(ref) != 64 or any(character not in "0123456789abcdef" for character in ref) for ref in output_refs)
            ):
                raise AuditIntegrityError(f"Aggregation result receipt {batch_id!r} has invalid ordered output references")
            receipts.append(
                CommittedAggregationOutputReceipt(
                    batch_id=batch_id,
                    aggregation_node_id=aggregation_node_id,
                    aggregation_state_id=str(header.aggregation_state_id),
                    output_mode=output_mode.value,
                    output_shape=str(header.output_shape),
                    output_hash=str(header.output_hash),
                    output_refs=output_refs,
                    member_token_ids=member_ids,
                    members=tuple(members),
                    expansion_parent_token_id=(
                        str(header.expansion_parent_token_id) if header.expansion_parent_token_id is not None else None
                    ),
                )
            )
            claimed_member_ids.update(member_ids)
        return tuple(receipts)

    def list_recorded_aggregation_failures(
        self,
        run_id: str,
        *,
        aggregation_node_id: str,
        blocked_token_ids: Sequence[str],
    ) -> tuple[RecordedAggregationFailure, ...]:
        """Return recorded FAILED batch verdicts whose members are still BLOCKED.

        A batch transform that returned an error records its verdict in one
        transaction (``ExecutionRepository.complete_aggregation_failure``); a
        crash after that commit but before the members' journal disposition
        leaves the members BLOCKED behind a final verdict. Selection is the one
        verdict predicate (``recorded_failure_verdict_condition``); every
        selected verdict is then proved whole before it is returned, since
        resume dispositions from it without re-invoking the plugin.

        Raises:
            AuditIntegrityError: A verdict's members are not all BLOCKED (a
                barrier completion is atomic, so it released all or none), its
                membership is malformed or overlaps another verdict, a member
                lacks exactly one ``transform_errors`` row at the node, the
                rows disagree with each other or with the FAILED flush
                node_state's reason, or the DIVERT routing does not match the
                recorded destination and exact reason bytes.
        """
        if not blocked_token_ids:
            return ()
        candidate_batch_ids: set[str] = set()
        for i in range(0, len(blocked_token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = tuple(blocked_token_ids[i : i + _TOKEN_ID_CHUNK_SIZE])
            rows = self._ops.execute_fetchall(
                select(batches_table.c.batch_id)
                .select_from(
                    batches_table.join(
                        batch_members_table,
                        and_(
                            batches_table.c.batch_id == batch_members_table.c.batch_id,
                            batches_table.c.run_id == batch_members_table.c.run_id,
                        ),
                    )
                )
                .where(batches_table.c.run_id == run_id)
                .where(batches_table.c.aggregation_node_id == aggregation_node_id)
                .where(batch_members_table.c.token_id.in_(chunk))
                .where(recorded_failure_verdict_condition())
                .distinct()
            )
            candidate_batch_ids.update(str(row.batch_id) for row in rows)

        blocked_set = frozenset(blocked_token_ids)
        verdicts: list[RecordedAggregationFailure] = []
        claimed_member_ids: set[str] = set()
        for batch_id in sorted(candidate_batch_ids):
            header = self._ops.execute_fetchone(
                select(
                    batches_table.c.aggregation_state_id,
                    node_states_table.c.node_id.label("state_node_id"),
                    node_states_table.c.status.label("state_status"),
                    node_states_table.c.error_json,
                    runs_table.c.payload_mode,
                )
                .select_from(
                    batches_table.join(
                        node_states_table,
                        and_(
                            batches_table.c.aggregation_state_id == node_states_table.c.state_id,
                            batches_table.c.run_id == node_states_table.c.run_id,
                        ),
                    ).join(runs_table, batches_table.c.run_id == runs_table.c.run_id)
                )
                .where(batches_table.c.batch_id == batch_id)
                .where(batches_table.c.run_id == run_id)
            )
            if (
                header is None
                or header.state_node_id != aggregation_node_id
                or header.state_status != NodeStateStatus.FAILED.value
                or type(header.error_json) is not str
            ):
                raise AuditIntegrityError(f"Recorded FAILED verdict of batch {batch_id!r} lacks its FAILED flush node_state and reason")
            state_id = str(header.aggregation_state_id)

            member_rows = self._ops.execute_fetchall(
                select(batch_members_table.c.token_id, batch_members_table.c.ordinal)
                .where(batch_members_table.c.batch_id == batch_id)
                .where(batch_members_table.c.run_id == run_id)
                .order_by(batch_members_table.c.ordinal)
            )
            member_ids = tuple(str(row.token_id) for row in member_rows)
            if not member_ids or tuple(int(row.ordinal) for row in member_rows) != tuple(range(len(member_rows))):
                raise AuditIntegrityError(f"Recorded FAILED verdict of batch {batch_id!r} has invalid batch membership")
            if not frozenset(member_ids).issubset(blocked_set) or claimed_member_ids.intersection(member_ids):
                raise AuditIntegrityError(
                    f"Recorded FAILED verdict of batch {batch_id!r} lacks an exact non-overlapping BLOCKED member set"
                )

            error_rows = self._ops.execute_fetchall(
                select(
                    transform_errors_table.c.token_id,
                    transform_errors_table.c.error_details_json,
                    transform_errors_table.c.destination,
                )
                .where(checked_only(transform_errors_table.c.run_id == run_id))
                .where(checked_only(transform_errors_table.c.transform_id == aggregation_node_id))
                # A batch has no row cap: select its members with a subquery
                # over the recorded membership instead of binding each id.
                .where(
                    transform_errors_table.c.token_id.in_(
                        select(batch_members_table.c.token_id)
                        .where(batch_members_table.c.batch_id == batch_id)
                        .where(batch_members_table.c.run_id == run_id)
                    )
                )
            )
            if sorted(str(row.token_id) for row in error_rows) != sorted(member_ids):
                raise AuditIntegrityError(
                    f"Recorded FAILED verdict of batch {batch_id!r} needs exactly one transform_errors row per member at "
                    f"node {aggregation_node_id!r}; found {len(error_rows)} for {len(member_ids)} members"
                )
            recorded = {(row.error_details_json, row.destination) for row in error_rows}
            if len(recorded) != 1:
                raise AuditIntegrityError(
                    f"Recorded FAILED verdict of batch {batch_id!r} has members with divergent reasons or destinations"
                )
            ((recorded_reason_json, recorded_destination),) = recorded
            if recorded_reason_json != header.error_json:
                raise AuditIntegrityError(
                    f"Recorded FAILED verdict of batch {batch_id!r}: the transform_errors reason disagrees with the flush node_state's"
                )
            reason_json, destination = header.error_json, str(recorded_destination)

            routes = self._ops.execute_fetchall(
                select(routing_events_table.c.mode, routing_events_table.c.reason_hash, routing_events_table.c.reason_ref).where(
                    routing_events_table.c.run_id == run_id, routing_events_table.c.state_id == state_id
                )
            )
            route_modes = [row.mode for row in routes]
            expected_modes = [] if destination == "discard" else [RoutingMode.DIVERT.value]
            if route_modes != expected_modes:
                raise AuditIntegrityError(
                    f"Recorded FAILED verdict of batch {batch_id!r} (destination {destination!r}) has flush routing "
                    f"{route_modes!r}; expected {expected_modes!r}"
                )
            if routes:
                (route,) = routes
                check_divert_reason(
                    text=reason_json,
                    payload_mode=header.payload_mode,
                    reason_hash=route.reason_hash,
                    reason_ref=route.reason_ref,
                    owner=f"Recorded FAILED verdict of batch {batch_id!r}",
                )
            verdicts.append(
                RecordedAggregationFailure(
                    batch_id=batch_id,
                    aggregation_node_id=aggregation_node_id,
                    aggregation_state_id=state_id,
                    member_token_ids=member_ids,
                    reason_json=reason_json,
                    destination=destination,
                )
            )
            claimed_member_ids.update(member_ids)
        return tuple(verdicts)

    def find_released_node_state_token_ids(
        self,
        run_id: str,
        *,
        node_ids: Sequence[str],
        token_ids: Sequence[str],
    ) -> frozenset[str]:
        """Token ids holding a status-COMPLETED node_state at the given nodes.

        Token-scoped sibling of :meth:`get_released_group_ids_for_nodes`:
        release evidence for a (node, group) key proves the GROUP released,
        but a late-arrival residual shares that key while its own closure at
        the barrier node is FAILED. Restore's released-group reconstruction
        must admit only tokens the release itself completed.
        """
        if not node_ids:
            return frozenset()
        result: set[str] = set()
        for i in range(0, len(token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = list(token_ids[i : i + _TOKEN_ID_CHUNK_SIZE])
            query = (
                select(node_states_table.c.token_id)
                .where(checked_only(node_states_table.c.run_id == run_id))
                .where(node_states_table.c.node_id.in_(list(node_ids)))
                .where(node_states_table.c.token_id.in_(chunk))
                .where(node_states_table.c.completed_at.isnot(None))
                .where(node_states_table.c.status == NodeStateStatus.COMPLETED.value)
            )
            result.update(row.token_id for row in self._ops.execute_fetchall(query))
        return frozenset(result)

    def find_duplicate_live_buffered_acceptances(self, run_id: str) -> list[tuple[str, int]]:
        """Run-wide sweep for tokens with conflicting live BUFFERED acceptances.

        A passthrough aggregation releases the token it held, so a later
        aggregation may hold the same token again and a live token legally
        carries one BUFFERED row per hold. Two rules separate that history
        from a double write:

        - one row per aggregation node. A token reaches a node once and a
          retried batch keeps its members' original acceptance rows, so two
          rows whose batches belong to one node are a duplicate whatever
          those batches are;
        - at most one OPEN hold. A hold is settled only by its batch's result
          receipt: the ``continue_passthrough`` member row that
          ``complete_aggregation_result`` commits together with the COMPLETED
          batch, on the acceptance batch or on a retry of it. The token's
          journal row leaves the barrier only after that commit, so every
          hold before the latest one has the receipt, and a hold without it
          still owns the token;
        - the open hold is the token's LATEST hold. Holds are ordered by
          ``nodes.sequence_in_pipeline`` of the hold's aggregation node. The
          run registers each node once (the key is node and run, so a resume
          cannot renumber) with its position in one topological order of the
          graph: every edge goes from a lower number to a higher one, no two
          nodes of a run share a number, and a token only moves along edges.
          Two holds of a token therefore have the same number only at the
          same node, which the first rule reports. ``recorded_at`` is not
          used: it is a wall clock, the accept time is backdated, and two
          rows can tie. A hold at a node without a number cannot be ordered
          and is reported.

        Returns ``(token_id, conflicting row count)`` in token order.
        """
        terminal = token_outcomes_table.alias("terminal_outcomes")
        terminal_witness = (
            select(terminal.c.outcome_id)
            .where(terminal.c.token_id == token_outcomes_table.c.token_id)
            .where(terminal.c.run_id == run_id)
            .where(terminal.c.completed == 1)
            .correlate(token_outcomes_table)
            .exists()
        )
        receipt = aggregation_result_members_table
        holds = (
            token_outcomes_table.outerjoin(
                batches_table,
                and_(batches_table.c.batch_id == token_outcomes_table.c.batch_id, batches_table.c.run_id == token_outcomes_table.c.run_id),
            )
            .outerjoin(
                receipt,
                and_(
                    receipt.c.batch_id == token_outcomes_table.c.batch_id,
                    receipt.c.run_id == token_outcomes_table.c.run_id,
                    receipt.c.token_id == token_outcomes_table.c.token_id,
                    receipt.c.action == AggregationMemberAction.CONTINUE_PASSTHROUGH.value,
                ),
            )
            .outerjoin(
                nodes_table,
                and_(nodes_table.c.node_id == batches_table.c.aggregation_node_id, nodes_table.c.run_id == batches_table.c.run_id),
            )
        )
        hold_step = nodes_table.c.sequence_in_pipeline
        live = and_(
            token_outcomes_table.c.run_id == run_id,
            token_outcomes_table.c.completed == 0,
            token_outcomes_table.c.path == TerminalPath.BUFFERED.value,
            ~terminal_witness,
        )
        # Every token whose rows are not all at different nodes, that has more
        # than one row without a receipt on its own acceptance batch, whose
        # row without such a receipt is not its latest hold, or that has a
        # row at a node without a sequence number. A hold settled on a RETRY of its batch
        # has no receipt on its own batch either, so these are suspects; the
        # retry chain decides below.
        suspect_query = (
            select(token_outcomes_table.c.token_id)
            .select_from(holds)
            .where(live)
            .group_by(token_outcomes_table.c.token_id)
            .having(
                or_(
                    func.count() > func.count(batches_table.c.aggregation_node_id.distinct()),
                    func.count() - func.count(receipt.c.batch_id) > 1,
                    func.max(case((receipt.c.batch_id.is_(None), hold_step))) < func.max(hold_step),
                    func.count(hold_step) < func.count(),
                )
            )
            .order_by(token_outcomes_table.c.token_id)
        )
        suspects = [str(row.token_id) for row in self._ops.execute_fetchall(suspect_query)]
        retries_of: dict[str, tuple[str, ...]] = {}
        duplicates: list[tuple[str, int]] = []
        for chunk in bind_budget_chunks(suspects):
            rows_by_token: dict[str, list[tuple[str | None, str | None, bool]]] = {token_id: [] for token_id in chunk}
            steps_by_token: dict[str, list[int | None]] = {token_id: [] for token_id in chunk}
            for row in self._ops.execute_fetchall(
                select(
                    token_outcomes_table.c.token_id,
                    token_outcomes_table.c.batch_id,
                    batches_table.c.aggregation_node_id,
                    receipt.c.batch_id.label("receipt_batch_id"),
                    hold_step.label("hold_step"),
                )
                .select_from(holds)
                .where(live)
                .where(token_outcomes_table.c.token_id.in_(chunk))
            ):
                rows_by_token[str(row.token_id)].append((row.batch_id, row.aggregation_node_id, row.receipt_batch_id is not None))
                steps_by_token[str(row.token_id)].append(row.hold_step)
            for token_id in chunk:
                token_rows = rows_by_token[token_id]
                steps = steps_by_token[token_id]
                nodes = [node_id for _batch_id, node_id, _settled in token_rows]
                open_rows = [
                    index
                    for index, (batch_id, node_id, settled) in enumerate(token_rows)
                    if not settled
                    and (
                        batch_id is None
                        or node_id is None
                        or not self._continued_on_a_retry(run_id, token_id, batch_id=batch_id, node_id=node_id, retries_of=retries_of)
                    )
                ]
                conflicting = set(open_rows) if len(open_rows) > 1 else set()
                conflicting.update(index for index, (_batch_id, node_id, _settled) in enumerate(token_rows) if node_id is None)
                conflicting.update(index for index, step in enumerate(steps) if step is None)
                if len(open_rows) == 1 and (open_step := steps[open_rows[0]]) is not None:
                    # The one open hold and every hold the journal places after it.
                    later = [index for index, step in enumerate(steps) if step is not None and step > open_step]
                    if later:
                        conflicting.update([open_rows[0], *later])
                conflicting.update(index for index, (_batch_id, node_id, _settled) in enumerate(token_rows) if nodes.count(node_id) > 1)
                if conflicting:
                    duplicates.append((token_id, len(conflicting)))
        return duplicates

    def _continued_on_a_retry(
        self, run_id: str, token_id: str, *, batch_id: str, node_id: str, retries_of: dict[str, tuple[str, ...]]
    ) -> bool:
        """Whether a retry of ``batch_id`` committed a receipt that continued ``token_id``."""
        if batch_id not in retries_of:
            chain: list[str] = []
            ancestor_id = batch_id
            while True:
                retry = self._ops.execute_fetchone(
                    select(batches_table.c.batch_id, batches_table.c.aggregation_node_id)
                    .where(batches_table.c.retry_of_batch_id == ancestor_id)
                    .where(batches_table.c.run_id == run_id)
                )
                if retry is None:
                    break
                if retry.batch_id == batch_id or retry.batch_id in chain or retry.aggregation_node_id != node_id:
                    raise AuditIntegrityError(
                        f"aggregation batch {batch_id!r} has a cyclic or wrong-node retry {retry.batch_id!r} — audit corruption"
                    )
                chain.append(str(retry.batch_id))
                ancestor_id = str(retry.batch_id)
            retries_of[batch_id] = tuple(chain)
        retry_ids = retries_of[batch_id]
        if not retry_ids:
            return False
        return (
            self._ops.execute_fetchone(
                select(aggregation_result_members_table.c.batch_id)
                .where(aggregation_result_members_table.c.batch_id.in_(retry_ids))
                .where(aggregation_result_members_table.c.run_id == run_id)
                .where(aggregation_result_members_table.c.token_id == token_id)
                .where(aggregation_result_members_table.c.action == AggregationMemberAction.CONTINUE_PASSTHROUGH.value)
            )
            is not None
        )
