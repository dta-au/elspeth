"""Token outcome persistence and ADR-019 policy (split from ``DataFlowRepository``).

Owns the ``token_outcomes`` audit aggregate: recording (outcome, path)
terminals with the ADR-019 discriminator-field and cross-table invariant
validation, the deferred I1a/I1b sweeps, and the outcome read models used by
resume and explain.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Select, and_, bindparam, literal, or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.engine import Row as SQLAlchemyRow
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql import visitors
from sqlalchemy.sql.dml import UpdateBase
from sqlalchemy.sql.elements import TextClause

from elspeth.contracts import (
    AggregationParentDisposition,
    NodeType,
    TokenOutcome,
)
from elspeth.contracts.audit import _TERMINAL_PAIR_FIELD_CONSTRAINTS, DISCARD_SINK_NAME, TokenRef
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import BatchStatus, NodeStateStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.scheduler import BarrierTerminalOutcomeSpec, GroupLossSpec, TokenWorkItem
from elspeth.core.canonical import canonical_json
from elspeth.core.ids import generate_id
from elspeth.core.index_use import checked_only
from elspeth.core.landscape._database_ops import DatabaseOps, ReadSnapshot
from elspeth.core.landscape._helpers import now
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.data_flow.ownership import RowTokenOwnership
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.item_fencing import fenced_item_transaction
from elspeth.core.landscape.model_loaders import TokenOutcomeLoader
from elspeth.core.landscape.ports import LandscapeConnectionProvider
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import (
    artifacts_table,
    batches_table,
    node_states_table,
    nodes_table,
    sink_effect_members_table,
    sink_effects_table,
    token_outcomes_table,
    token_parents_table,
    tokens_table,
)

__all__ = [
    "TokenOutcomeRepository",
    "TokenOutcomeWrite",
    "record_buffered_outcome_guarded",
    "record_terminal_outcomes_guarded",
]

# IN-clause chunk size for token-id lock queries — stays under SQLite's
# default 999 bound-parameter ceiling (the node_states.py convention) and
# keeps each PostgreSQL extended-protocol statement far below its 32767
# bind cap on large sink flushes.
_TOKEN_ID_CHUNK_SIZE = 500

# Candidate rows per run-end orphan-sweep partition; each partition's distinct
# parent ids bind one witness SELECT (<= 900 ids plus two run_id binds), the
# repository's convention under SQLite's historical 999-variable limit.
_ORPHAN_SWEEP_PARTITION_ROWS = 900


@dataclass(frozen=True, slots=True)
class TokenOutcomeWrite:
    """One outcome's data for a caller-owned atomic batch."""

    ref: TokenRef
    outcome: TerminalOutcome | None
    path: TerminalPath
    sink_name: str | None = None
    sink_node_id: str | None = None
    artifact_id: str | None = None
    batch_id: str | None = None
    error_hash: str | None = None
    context: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        freeze_fields(self, "context")


def _abandonment_contradiction(ref: TokenRef, path: TerminalPath) -> AuditIntegrityError:
    description = "a completed terminal outcome" if path is TerminalPath.ABANDONED else "an ABANDONED outcome"
    return AuditIntegrityError(
        f"Cannot record {path.value!r} for token {ref.token_id!r}: {description} already exists; "
        "decided-plus-abandoned history is forbidden (ADR-038)"
    )


class TokenOutcomeRepository:
    """Token (outcome, path) terminal recording and outcome read models."""

    def __init__(
        self,
        db: LandscapeConnectionProvider,
        ops: DatabaseOps,
        *,
        token_outcome_loader: TokenOutcomeLoader,
        ownership: RowTokenOwnership,
    ) -> None:
        self._db = db
        self._ops = ops
        self._token_outcome_loader = token_outcome_loader
        self._ownership = ownership

    def _execute_fetchone(self, query: Select[Any], *, conn: Connection | None) -> Any | None:
        if not isinstance(query, Select):
            raise TypeError("_execute_fetchone requires a SQLAlchemy Select")
        self._refuse_mutating_select(query)
        if conn is None:
            return self._ops.execute_fetchone(query)
        try:
            rows = conn.execute(query).fetchmany(2)
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(f"execute_fetchone failed — database rejected audit query: {type(exc).__name__}") from exc
        if len(rows) > 1:
            raise LandscapeRecordError("execute_fetchone matched multiple rows — single-row audit query is ambiguous")
        if not rows:
            return None
        return rows[0]

    @staticmethod
    def _execute_lock_query(conn: Connection, query: Select[Any], *, operation: str) -> list[Any]:
        """Execute one PostgreSQL row-lock query with recorder-safe errors."""
        if not isinstance(query, Select):
            raise TypeError("_execute_lock_query requires a SQLAlchemy Select")
        TokenOutcomeRepository._refuse_mutating_select(query)
        try:
            return list(conn.execute(query).fetchall())
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(f"{operation} failed — database rejected audit lock query: {type(exc).__name__}") from exc

    @staticmethod
    def _refuse_mutating_select(query: Select[Any]) -> None:
        """Refuse writable CTEs and opaque SQL fragments inside a SELECT tree."""
        if any(isinstance(fragment, (UpdateBase, TextClause)) for fragment in visitors.iterate(query)):
            raise TypeError("Select query contains DML or raw SQL")

    def lock_token_outcome_dependencies(self, refs: Sequence[TokenRef], *, conn: Connection) -> None:
        """Take token locks first, in stable order, for composed outcome writes.

        PostgreSQL's global order is ``tokens.token_id`` then
        ``node_states.state_id`` then ``artifacts.artifact_id``. Callers that
        compose state/artifact mutations with outcomes must invoke this before
        touching either downstream table. Sorting and de-duplicating here also
        gives overlapping multi-token sink batches one common acquisition
        order; ascending chunks keep every statement under the dialect
        bound-parameter ceilings without changing that order, because chunk
        N's ids all sort before chunk N+1's. Non-PostgreSQL dialects skip the
        query entirely: SQLite ignores ``FOR UPDATE`` because
        ``BEGIN IMMEDIATE`` already owns the file's write slot for the
        complete boundary, so the statement would lock nothing while a large
        flush could exceed the default 999-parameter ceiling.
        """
        if conn.dialect.name != "postgresql":
            return
        token_ids = sorted({ref.token_id for ref in refs})
        for offset in range(0, len(token_ids), _TOKEN_ID_CHUNK_SIZE):
            chunk = token_ids[offset : offset + _TOKEN_ID_CHUNK_SIZE]
            query = (
                select(tokens_table.c.token_id)
                .where(tokens_table.c.token_id.in_(chunk))
                .order_by(tokens_table.c.token_id)
                .with_for_update(of=tokens_table)
            )
            self._execute_lock_query(conn, query, operation="record_token_outcome token lock")

    def _lock_cross_table_witnesses(
        self,
        ref: TokenRef,
        outcome: TerminalOutcome | None,
        path: TerminalPath,
        *,
        artifact_id: str | None,
        conn: Connection,
    ) -> None:
        """Lock PostgreSQL witnesses in table/primary-key order.

        The canonical order is ``tokens`` (already locked by the caller), then
        ``node_states.state_id``, then ``artifacts.artifact_id``.  Lock every
        existing state for the token so an I3-negative witness cannot change
        from FAILED/OPEN to COMPLETED.  The token lock prevents a missing state
        from appearing through a concurrent FK-mediated insert.
        """
        if conn.dialect.name != "postgresql":
            return

        pair = (outcome, path)
        if pair not in {
            (TerminalOutcome.TRANSIENT, TerminalPath.SINK_FALLBACK_TO_FAILSINK),
            (TerminalOutcome.FAILURE, TerminalPath.SINK_DISCARDED),
        }:
            return

        artifact_state_id: str | None = None
        if pair == (TerminalOutcome.TRANSIENT, TerminalPath.SINK_FALLBACK_TO_FAILSINK) and artifact_id is not None:
            artifact_state_query = (
                select(artifacts_table.c.produced_by_state_id)
                .where(artifacts_table.c.artifact_id == artifact_id)
                .where(artifacts_table.c.run_id == ref.run_id)
            )
            artifact_state_row = self._execute_fetchone(artifact_state_query, conn=conn)
            if artifact_state_row is None:
                raise AuditIntegrityError(
                    f"ADR-019 I1c violation for token {ref.token_id}: artifact_id={artifact_id!r} "
                    "did not exist when outcome validation acquired its witness locks."
                )
            artifact_state_id = artifact_state_row.produced_by_state_id

        state_predicate = and_(
            node_states_table.c.token_id == ref.token_id,
            checked_only(node_states_table.c.run_id == ref.run_id),
        )
        if artifact_state_id is not None:
            state_predicate = or_(state_predicate, node_states_table.c.state_id == artifact_state_id)
        state_lock_query = (
            select(node_states_table.c.state_id)
            .where(state_predicate)
            .order_by(node_states_table.c.state_id)
            .with_for_update(of=node_states_table)
        )
        self._execute_lock_query(conn, state_lock_query, operation="record_token_outcome node-state witness lock")

        if artifact_id is None:
            return
        artifact_lock_query = (
            select(artifacts_table.c.artifact_id, artifacts_table.c.produced_by_state_id)
            .where(artifacts_table.c.artifact_id == artifact_id)
            .where(artifacts_table.c.run_id == ref.run_id)
            .order_by(artifacts_table.c.artifact_id)
            .with_for_update(of=artifacts_table)
        )
        locked_artifacts = self._execute_lock_query(
            conn,
            artifact_lock_query,
            operation="record_token_outcome artifact witness lock",
        )
        if not locked_artifacts:
            raise AuditIntegrityError(
                f"ADR-019 I1c violation for token {ref.token_id}: artifact_id={artifact_id!r} "
                "disappeared while outcome validation acquired its witness locks."
            )
        if locked_artifacts and artifact_state_id is not None and locked_artifacts[0].produced_by_state_id != artifact_state_id:
            raise AuditIntegrityError(
                f"ADR-019 I1c violation for token {ref.token_id}: artifact_id={artifact_id!r} "
                "changed its producing node_state during outcome validation."
            )

    @staticmethod
    def _refuse_abandonment_contradiction(
        ref: TokenRef,
        *,
        path: TerminalPath,
        conn: Connection,
    ) -> None:
        """Refuse either half of decided-plus-abandoned after the token lock."""
        abandoning = path is TerminalPath.ABANDONED
        if TokenOutcomeRepository._contradicted_on(conn, ref.run_id, (ref.token_id,), abandoning=abandoning):
            raise _abandonment_contradiction(ref, path)

    @staticmethod
    def _contradicted_on(conn: Connection, run_id: str, token_ids: Collection[str], *, abandoning: bool) -> frozenset[str]:
        """The tokens whose stored history forbids an ABANDONED (``abandoning``) or a decided outcome."""
        stored = token_outcomes_table.c
        contradiction = stored.completed == 1 if abandoning else stored.path == TerminalPath.ABANDONED.value
        found: set[str] = set()
        for chunk in bind_budget_chunks(sorted(set(token_ids))):
            found.update(
                conn.execute(
                    select(stored.token_id).where(stored.run_id == run_id, stored.token_id.in_(chunk), contradiction).distinct()
                ).scalars()
            )
        return frozenset(found)

    @staticmethod
    def _validate_outcome_fields(
        outcome: TerminalOutcome | None,
        path: TerminalPath,
        *,
        sink_name: str | None,
        batch_id: str | None,
        error_hash: str | None,
    ) -> None:
        """Validate discriminator fields for the (outcome, path) pair.

        Per ADR-019, producers declare both axes; the recorder must crash before
        writing an ambiguous audit row if the pair is illegal or if required,
        exact, or forbidden discriminator fields are violated.
        """
        pair = (outcome, path)
        if pair not in _TERMINAL_PAIR_FIELD_CONSTRAINTS:
            raise ValueError(
                f"Unhandled (outcome, path) pair in validation: {pair!r}. "
                "See ADR-019 mapping table and update _TERMINAL_PAIR_FIELD_CONSTRAINTS."
            )
        constraints = _TERMINAL_PAIR_FIELD_CONSTRAINTS[pair]
        field_values = {
            "sink_name": sink_name,
            "batch_id": batch_id,
            "error_hash": error_hash,
        }
        pair_label = f"({outcome.name if outcome else 'NULL'}, {path.name})"
        for field_name in constraints.required:
            if field_values[field_name] is None:
                raise ValueError(
                    f"{pair_label} outcome requires {field_name} but got None. Contract violation — see ADR-019 Implementation Notes."
                )
        for field_name, expected in constraints.exact.items():
            if field_values[field_name] != expected:
                raise ValueError(
                    f"{pair_label} outcome requires {field_name}={expected!r}, "
                    f"got {field_values[field_name]!r}. "
                    "Contract violation — see ADR-019 Implementation Notes."
                )
        for field_name in constraints.forbidden:
            if field_values[field_name] is not None:
                raise ValueError(
                    f"{pair_label} outcome forbids {field_name}, got {field_values[field_name]!r}. "
                    "Contract violation — see ADR-019 Implementation Notes."
                )

    def _validate_cross_table_invariants(
        self,
        ref: TokenRef,
        outcome: TerminalOutcome | None,
        path: TerminalPath,
        *,
        sink_name: str | None,
        sink_node_id: str | None,
        artifact_id: str | None,
        conn: Connection | None = None,
        lock_witnesses: bool = True,
    ) -> None:
        """Validate ADR-019 real-time cross-table invariants.

        I1c validates exact failsink node-state and artifact witnesses for
        failsink fallback. I3 validates that discard records do not coexist
        with a completed sink node-state for the same token.
        """
        pair = (outcome, path)

        if conn is not None and lock_witnesses:
            self._lock_cross_table_witnesses(ref, outcome, path, artifact_id=artifact_id, conn=conn)

        if pair == (TerminalOutcome.TRANSIENT, TerminalPath.SINK_FALLBACK_TO_FAILSINK):
            if sink_node_id is None:
                raise AuditIntegrityError(
                    f"ADR-019 I1c violation for token {ref.token_id}: "
                    "(TRANSIENT, SINK_FALLBACK_TO_FAILSINK) requires an exact "
                    "failsink node_id witness."
                )
            if artifact_id is None:
                raise AuditIntegrityError(
                    f"ADR-019 I1c violation for token {ref.token_id}: "
                    "(TRANSIENT, SINK_FALLBACK_TO_FAILSINK) requires an exact "
                    "failsink artifact_id witness."
                )

            completed_sink_state_query = (
                select(node_states_table.c.state_id, node_states_table.c.node_id)
                .select_from(
                    node_states_table.join(
                        nodes_table,
                        and_(
                            node_states_table.c.node_id == nodes_table.c.node_id,
                            node_states_table.c.run_id == nodes_table.c.run_id,
                        ),
                    )
                )
                .where(node_states_table.c.token_id == ref.token_id)
                .where(node_states_table.c.run_id == ref.run_id)
                .where(node_states_table.c.node_id == sink_node_id)
                .where(node_states_table.c.status == NodeStateStatus.COMPLETED.value)
                .where(nodes_table.c.node_type == NodeType.SINK.value)
            )
            completed_sink_state = self._execute_fetchone(completed_sink_state_query, conn=conn)
            if completed_sink_state is None:
                raise AuditIntegrityError(
                    f"ADR-019 I1c violation for token {ref.token_id}: "
                    "failsink fallback requires a paired COMPLETED sink "
                    f"node_state at sink_node_id={sink_node_id!r}."
                )

            legacy_artifact_query = (
                select(artifacts_table.c.artifact_id)
                .select_from(
                    artifacts_table.join(
                        node_states_table,
                        and_(
                            artifacts_table.c.produced_by_state_id == node_states_table.c.state_id,
                            artifacts_table.c.run_id == node_states_table.c.run_id,
                        ),
                    ).join(
                        nodes_table,
                        and_(
                            node_states_table.c.node_id == nodes_table.c.node_id,
                            node_states_table.c.run_id == nodes_table.c.run_id,
                        ),
                    )
                )
                .where(artifacts_table.c.artifact_id == artifact_id)
                .where(artifacts_table.c.run_id == ref.run_id)
                .where(artifacts_table.c.sink_node_id == sink_node_id)
                .where(node_states_table.c.node_id == sink_node_id)
                .where(node_states_table.c.status == NodeStateStatus.COMPLETED.value)
                .where(nodes_table.c.node_type == NodeType.SINK.value)
            )
            artifact_row = self._execute_fetchone(legacy_artifact_query, conn=conn)
            if artifact_row is None:
                effect_artifact_query = (
                    select(artifacts_table.c.artifact_id)
                    .select_from(
                        artifacts_table.join(
                            sink_effects_table,
                            and_(
                                artifacts_table.c.sink_effect_id == sink_effects_table.c.effect_id,
                                artifacts_table.c.run_id == sink_effects_table.c.run_id,
                                artifacts_table.c.sink_node_id == sink_effects_table.c.sink_node_id,
                            ),
                        ).join(
                            sink_effect_members_table,
                            sink_effect_members_table.c.effect_id == sink_effects_table.c.effect_id,
                        )
                    )
                    .where(artifacts_table.c.artifact_id == artifact_id)
                    .where(artifacts_table.c.run_id == ref.run_id)
                    .where(artifacts_table.c.sink_node_id == sink_node_id)
                    .where(sink_effect_members_table.c.token_id == ref.token_id)
                    .where(sink_effect_members_table.c.run_id == ref.run_id)
                )
                artifact_row = self._execute_fetchone(effect_artifact_query, conn=conn)
            if artifact_row is None:
                raise AuditIntegrityError(
                    f"ADR-019 I1c violation for token {ref.token_id}: "
                    f"failsink node {completed_sink_state.node_id!r} has no "
                    f"artifact_id={artifact_id!r} witness produced by a "
                    "COMPLETED sink node_state at this sink."
                )

        if pair == (TerminalOutcome.FAILURE, TerminalPath.SINK_DISCARDED):
            if sink_name != DISCARD_SINK_NAME:
                raise AuditIntegrityError(
                    f"ADR-019 I3 violation for token {ref.token_id}: "
                    f"SINK_DISCARDED requires sink_name={DISCARD_SINK_NAME!r}, "
                    f"got {sink_name!r}."
                )

            completed_sink_state_query = (
                select(node_states_table.c.state_id)
                .select_from(
                    node_states_table.join(
                        nodes_table,
                        and_(
                            node_states_table.c.node_id == nodes_table.c.node_id,
                            node_states_table.c.run_id == nodes_table.c.run_id,
                        ),
                    )
                )
                .where(node_states_table.c.token_id == ref.token_id)
                .where(checked_only(node_states_table.c.run_id == ref.run_id))
                .where(node_states_table.c.status == NodeStateStatus.COMPLETED.value)
                .where(nodes_table.c.node_type == NodeType.SINK.value)
            )
            completed_sink_state = self._execute_fetchone(completed_sink_state_query, conn=conn)
            if completed_sink_state is not None:
                raise AuditIntegrityError(
                    f"ADR-019 I3 violation for token {ref.token_id}: discard "
                    "recording contradicts an existing COMPLETED sink "
                    f"node_state ({completed_sink_state.state_id})."
                )

    def record_token_outcome(
        self,
        ref: TokenRef,
        outcome: TerminalOutcome | None,
        path: TerminalPath,
        *,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        sink_name: str | None = None,
        sink_node_id: str | None = None,
        artifact_id: str | None = None,
        batch_id: str | None = None,
        error_hash: str | None = None,
        context: Mapping[str, object] | None = None,
        group_losses: tuple[GroupLossSpec, ...] = (),
    ) -> str:
        """Record an item outcome only while the worker still owns its claim.

        ``group_losses`` are the bound groups' members this outcome loses. They
        commit with it: a process that dies before its claim closes would
        otherwise leave a finished member that no resume can account for.
        """
        # The scheduler package imports this module through its barrier repository.
        from elspeth.core.landscape.scheduler.group_losses import record_group_losses

        if ref.run_id != member_token.run_id or ref.token_id != work_item.token_id:
            raise AuditIntegrityError("record_token_outcome: token reference does not belong to the claimed work item")
        self._validate_outcome_fields(outcome, path, sink_name=sink_name, batch_id=batch_id, error_hash=error_hash)
        context_json = canonical_json(context) if context is not None else None
        try:
            with fenced_item_transaction(
                self._db.engine, member_token=member_token, work_item=work_item, verb="record_token_outcome"
            ) as conn:
                if group_losses:
                    record_group_losses(
                        conn,
                        run_id=member_token.run_id,
                        specs=group_losses,
                        recorded_by=member_token.worker_id,
                        now=read_landscape_transaction_time(conn),
                    )
                return self.record_token_outcome_on(
                    ref,
                    outcome,
                    path,
                    conn=conn,
                    sink_name=sink_name,
                    sink_node_id=sink_node_id,
                    artifact_id=artifact_id,
                    batch_id=batch_id,
                    error_hash=error_hash,
                    context_json=context_json,
                )
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(f"record_token_outcome transaction boundary failed: {type(exc).__name__}") from exc

    def record_token_outcome_leader(
        self,
        ref: TokenRef,
        outcome: TerminalOutcome | None,
        path: TerminalPath,
        *,
        coordination_token: CoordinationToken,
        sink_name: str | None = None,
        sink_node_id: str | None = None,
        artifact_id: str | None = None,
        batch_id: str | None = None,
        error_hash: str | None = None,
        context: Mapping[str, object] | None = None,
    ) -> str:
        """Record a finalization outcome under the leader epoch fence."""
        if ref.run_id != coordination_token.run_id:
            raise AuditIntegrityError("record_token_outcome_leader: token reference does not belong to the authority's run")
        self._validate_outcome_fields(outcome, path, sink_name=sink_name, batch_id=batch_id, error_hash=error_hash)
        context_json = canonical_json(context) if context is not None else None
        try:
            with fenced_leader_transaction(
                self._db.engine,
                token=coordination_token,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="record_token_outcome_leader",
            ) as conn:
                return self.record_token_outcome_on(
                    ref,
                    outcome,
                    path,
                    conn=conn,
                    sink_name=sink_name,
                    sink_node_id=sink_node_id,
                    artifact_id=artifact_id,
                    batch_id=batch_id,
                    error_hash=error_hash,
                    context_json=context_json,
                )
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(f"record_token_outcome_leader transaction boundary failed: {type(exc).__name__}") from exc

    def record_token_outcome_on(
        self,
        ref: TokenRef,
        outcome: TerminalOutcome | None,
        path: TerminalPath,
        *,
        sink_name: str | None = None,
        sink_node_id: str | None = None,
        artifact_id: str | None = None,
        batch_id: str | None = None,
        error_hash: str | None = None,
        context_json: str | None,
        conn: Connection,
        dependencies_prelocked: bool = False,
    ) -> str:
        """Record a token's (outcome, path) audit terminal in the audit trail.

        Called at the moment the producer determines the terminal pair. For
        BUFFERED tokens (outcome=None, path=BUFFERED), a second call records
        the actual lifecycle terminal when the batch flushes.

        Validates that the token belongs to the specified run_id before recording.
        Cross-run contamination crashes immediately per Tier 1 trust model.

        Args:
            ref: TokenRef bundling token_id and run_id
            outcome: TerminalOutcome lifecycle answer, or None for BUFFERED
            path: TerminalPath provenance answer (always required)
            sink_name: For paths that reach a sink (REQUIRED for those)
            sink_node_id: Forward-compatible Phase 4 witness keyword for
                failsink-paired outcomes. Accepted but not written in Phase 1.
            artifact_id: Forward-compatible Phase 4 witness keyword for
                failsink-paired outcomes. Accepted but not written in Phase 1.
            batch_id: For BATCH_CONSUMED / BUFFERED (REQUIRED)
            error_hash: Error witness for failure/transient error paths
            context_json: Context canonicalized by the caller before opening
                its transaction, or None when no context is supplied.

        Returns:
            outcome_id for tracking

        Raises:
            ValueError: If required fields for outcome type are missing
            AuditIntegrityError: If token does not belong to the specified run
            IntegrityError: If terminal outcome already exists for token
        """
        self._validate_outcome_fields(
            outcome,
            path,
            sink_name=sink_name,
            batch_id=batch_id,
            error_hash=error_hash,
        )
        # Every Tier-1 read and the dependent insert use the caller's exact
        # fenced transaction, which holds SQLite's writer slot.
        # Outcome inserts acquire a token FK lock even for pairs without a
        # cross-table invariant. Make that dependency explicit and first
        # for every repository-owned outcome transaction. Composed callers
        # prelock their whole batch before any state/artifact mutations.
        if not dependencies_prelocked:
            self.lock_token_outcome_dependencies((ref,), conn=conn)
        self._ownership.validate_token_run_ownership(ref, conn=conn)
        self._refuse_abandonment_contradiction(ref, path=path, conn=conn)
        self._validate_cross_table_invariants(
            ref,
            outcome,
            path,
            sink_name=sink_name,
            sink_node_id=sink_node_id,
            artifact_id=artifact_id,
            conn=conn,
            lock_witnesses=not dependencies_prelocked,
        )

        outcome_id = f"out_{generate_id()[:12]}"
        completed = outcome is not None
        stmt = token_outcomes_table.insert().values(
            outcome_id=outcome_id,
            run_id=ref.run_id,
            token_id=ref.token_id,
            outcome=outcome.value if outcome is not None else None,
            path=path.value,
            completed=1 if completed else 0,
            recorded_at=now(),
            sink_name=sink_name,
            batch_id=batch_id,
            error_hash=error_hash,
            context_json=context_json,
        )
        try:
            result = conn.execute(stmt)
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(
                f"record_token_outcome failed for token_id={ref.token_id!r} — database rejected audit write: {type(exc).__name__}"
            ) from exc
        if result.rowcount == 0:
            raise LandscapeRecordError(f"record_token_outcome: zero rows affected for token_id={ref.token_id!r} — audit write failed")
        return outcome_id

    def record_token_outcomes_on(
        self,
        conn: Connection,
        *,
        run_id: str,
        outcomes: Sequence[TokenOutcomeWrite],
        dependencies_prelocked: bool = False,
    ) -> list[str]:
        """Validate ordered outcomes and insert them on one fenced connection.

        In-batch abandonment contradictions receive the same refusal as
        sequential scalar writes. Duplicate completed outcomes remain database
        constraint failures, rolling back the caller's entire transaction.
        """
        if not outcomes:
            return []
        if not dependencies_prelocked:
            self.lock_token_outcome_dependencies(tuple(item.ref for item in outcomes), conn=conn)
        values: list[dict[str, object]] = []
        outcome_ids: list[str] = []
        # The token locks are held, so facts read once for the whole batch stay true.
        owners = self._ownership.read_token_owners_on(conn, [item.ref.token_id for item in outcomes])
        deciding = [item.ref.token_id for item in outcomes if item.path is not TerminalPath.ABANDONED]
        abandoning = [item.ref.token_id for item in outcomes if item.path is TerminalPath.ABANDONED]
        abandoned = set(self._contradicted_on(conn, run_id, deciding, abandoning=False))
        completed = set(self._contradicted_on(conn, run_id, abandoning, abandoning=True))
        for item in outcomes:
            ref = item.ref
            if ref.run_id != run_id:
                raise AuditIntegrityError("Token outcome belongs to another run")
            self._validate_outcome_fields(
                item.outcome,
                item.path,
                sink_name=item.sink_name,
                batch_id=item.batch_id,
                error_hash=item.error_hash,
            )
            context_json = canonical_json(item.context) if item.context is not None else None
            self._ownership.require_read_owner(ref, owners)
            if ref.token_id in (completed if item.path is TerminalPath.ABANDONED else abandoned):
                raise _abandonment_contradiction(ref, item.path)
            self._validate_cross_table_invariants(
                ref,
                item.outcome,
                item.path,
                sink_name=item.sink_name,
                sink_node_id=item.sink_node_id,
                artifact_id=item.artifact_id,
                conn=conn,
                lock_witnesses=not dependencies_prelocked,
            )
            outcome_id = f"out_{generate_id()[:12]}"
            outcome_ids.append(outcome_id)
            values.append(
                {
                    "outcome_id": outcome_id,
                    "run_id": run_id,
                    "token_id": ref.token_id,
                    "outcome": item.outcome.value if item.outcome is not None else None,
                    "path": item.path.value,
                    "completed": 1 if item.outcome is not None else 0,
                    "recorded_at": now(),
                    "sink_name": item.sink_name,
                    "batch_id": item.batch_id,
                    "error_hash": item.error_hash,
                    "context_json": context_json,
                }
            )
            if item.path is TerminalPath.ABANDONED:
                abandoned.add(ref.token_id)
            if item.outcome is not None:
                completed.add(ref.token_id)
        try:
            result = conn.execute(token_outcomes_table.insert().returning(token_outcomes_table.c.outcome_id), values)
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(f"record_token_outcomes_on failed — database rejected audit write: {type(exc).__name__}") from exc
        if len(result.fetchall()) != len(values):
            raise LandscapeRecordError("record_token_outcomes_on: zero rows or incomplete batch — audit write failed")
        return outcome_ids

    def record_parent_outcomes_on(
        self,
        conn: Connection,
        *,
        run_id: str,
        dispositions: Sequence[AggregationParentDisposition],
        batch_id: str | None = None,
    ) -> None:
        """Record prelocked coalesce or aggregation parents in one atomic batch."""
        self.record_token_outcomes_on(
            conn,
            run_id=run_id,
            outcomes=tuple(
                TokenOutcomeWrite(
                    ref=item.parent_ref,
                    outcome=item.outcome,
                    path=item.path,
                    batch_id=batch_id if item.path is TerminalPath.BATCH_CONSUMED else None,
                    error_hash=item.error_hash,
                )
                for item in dispositions
            ),
            dependencies_prelocked=True,
        )

    def find_orphaned_transient_parents(self, run_id: str) -> list[SQLAlchemyRow[Any]]:
        """Find I1a parent tokens with no child token outcome witnesses.

        Both steps of the sweep read ONE snapshot; see
        :func:`_orphaned_transient_parents_in`.
        """
        with self._ops.read_snapshot() as snapshot:
            return _orphaned_transient_parents_in(snapshot, run_id)

    def find_orphaned_batch_consumptions(self, run_id: str) -> list[str]:
        """Find I1b batch IDs consumed by tokens whose batch did not complete."""
        completed_batch_witness = (
            select(batches_table.c.batch_id)
            .where(batches_table.c.batch_id == token_outcomes_table.c.batch_id)
            .where(batches_table.c.run_id == run_id)
            .where(batches_table.c.status == BatchStatus.COMPLETED.value)
        )
        query = (
            select(token_outcomes_table.c.batch_id)
            .distinct()
            .where(token_outcomes_table.c.run_id == run_id)
            .where(token_outcomes_table.c.path == TerminalPath.BATCH_CONSUMED.value)
            .where(token_outcomes_table.c.outcome == TerminalOutcome.TRANSIENT.value)
            .where(~completed_batch_witness.exists())
        )
        return [row.batch_id for row in self._ops.execute_fetchall(query)]

    def sweep_deferred_invariants_or_crash(self, run_id: str) -> None:
        """Sweep ADR-019 deferred I1a/I1b invariants at a stable run boundary."""
        orphan_parents = self.find_orphaned_transient_parents(run_id)
        if orphan_parents:
            examples = ", ".join(f"{row.token_id} (path={row.path})" for row in orphan_parents[:10])
            raise AuditIntegrityError(
                f"ADR-019 I1a violation: {len(orphan_parents)} fork/expand "
                "parent token(s) have no child token_outcomes rows at run-end. "
                f"Examples: {examples}."
            )

        orphan_batches = self.find_orphaned_batch_consumptions(run_id)
        if orphan_batches:
            examples = ", ".join(orphan_batches[:10])
            raise AuditIntegrityError(
                f"ADR-019 I1b violation: {len(orphan_batches)} batch_id(s) had "
                "BATCH_CONSUMED tokens but the batch never reached "
                f"BatchStatus.COMPLETED. Examples: {examples}."
            )

    def get_token_outcome(self, token_id: str) -> TokenOutcome | None:
        """Get the terminal outcome for a token.

        Returns the terminal outcome if one exists, otherwise the most
        recent non-terminal outcome (BUFFERED).

        Args:
            token_id: Token to look up

        Returns:
            TokenOutcome dataclass or None if no outcome recorded
        """
        # Get most recent outcome (terminal preferred)
        query = (
            select(token_outcomes_table)
            .where(token_outcomes_table.c.token_id == token_id)
            .order_by(
                token_outcomes_table.c.completed.desc(),  # Terminal first
                token_outcomes_table.c.recorded_at.desc(),  # Then by time
            )
            .limit(1)
        )
        result = self._ops.execute_fetchone(query)
        if result is None:
            return None
        return self._token_outcome_loader.load(result)

    def get_token_outcomes_for_row(self, run_id: str, row_id: str) -> list[TokenOutcome]:
        """Get all token outcomes for a row in a single query.

        Uses JOIN to avoid N+1 query pattern when resolving row_id to tokens.
        Critical for explain() disambiguation with forks/expands.

        Args:
            run_id: Run ID to filter by (prevents cross-run contamination)
            row_id: Row ID

        Returns:
            List of TokenOutcome objects, empty if no outcomes recorded.
            Ordered by recorded_at for deterministic behavior.
        """
        # Single JOIN query: tokens + outcomes
        query = (
            select(
                token_outcomes_table.c.outcome_id,
                token_outcomes_table.c.run_id,
                token_outcomes_table.c.token_id,
                token_outcomes_table.c.outcome,
                token_outcomes_table.c.path,
                token_outcomes_table.c.completed,
                token_outcomes_table.c.recorded_at,
                token_outcomes_table.c.sink_name,
                token_outcomes_table.c.batch_id,
                token_outcomes_table.c.error_hash,
                token_outcomes_table.c.context_json,
            )
            .join(
                tokens_table,
                token_outcomes_table.c.token_id == tokens_table.c.token_id,
            )
            .where(tokens_table.c.row_id == row_id)
            .where(token_outcomes_table.c.run_id == run_id)
            .order_by(token_outcomes_table.c.recorded_at)
        )
        rows = self._ops.execute_fetchall(query)
        return [self._token_outcome_loader.load(r) for r in rows]


def record_buffered_outcome_guarded(
    conn: Connection,
    *,
    run_id: str,
    token_id: str,
    batch_id: str,
    recorded_at: datetime,
    context: Mapping[str, object] | None = None,
) -> str:
    """Record one backdated BUFFERED outcome inside a caller-owned transaction.

    The scheduler barrier's fenced adoption transaction (ADR-030 §E.2) owns
    ``conn`` and supplies the hold's durable ``barrier_blocked_at`` arrival
    stamp as ``recorded_at`` — the audit's accept instant is invariant under
    leader takeover, so backdating stays confined to this writer instead of
    widening :meth:`TokenOutcomeRepository.record_token_outcome`. The ADR-019
    (NULL, BUFFERED) discriminator rule runs through the SAME
    ``_validate_outcome_fields`` validator as every repository-recorded
    outcome, so a constraint change enforces on both paths.
    """
    TokenOutcomeRepository._validate_outcome_fields(
        None,
        TerminalPath.BUFFERED,
        sink_name=None,
        batch_id=batch_id,
        error_hash=None,
    )
    context_json = canonical_json(context) if context is not None else None
    outcome_id = f"out_{generate_id()[:12]}"
    stmt = token_outcomes_table.insert().values(
        outcome_id=outcome_id,
        run_id=run_id,
        token_id=token_id,
        outcome=None,
        path=TerminalPath.BUFFERED.value,
        completed=0,
        recorded_at=recorded_at,
        batch_id=batch_id,
        context_json=context_json,
    )
    try:
        result = conn.execute(stmt)
    except SQLAlchemyError as exc:
        raise LandscapeRecordError(
            f"record_buffered_outcome_guarded failed for token_id={token_id!r} — database rejected audit write: {type(exc).__name__}"
        ) from exc
    if result.rowcount == 0:
        raise LandscapeRecordError(f"record_buffered_outcome_guarded: zero rows affected for token_id={token_id!r} — audit write failed")
    return outcome_id


def record_terminal_outcomes_guarded(
    conn: Connection,
    *,
    run_id: str,
    outcomes: Sequence[BarrierTerminalOutcomeSpec],
    recorded_at: datetime,
) -> list[str]:
    """Insert a barrier's terminal outcomes together on its fenced connection.

    Validate every pair before executing the batch. The caller owns replay
    reconciliation and the transaction, so a duplicate terminal or any other
    database refusal rolls back the whole barrier completion.
    """
    values: list[dict[str, object]] = []
    outcome_ids: list[str] = []
    for item in outcomes:
        TokenOutcomeRepository._validate_outcome_fields(
            item.outcome,
            item.path,
            sink_name=None,
            batch_id=None,
            error_hash=item.error_hash,
        )
        outcome_id = f"out_{generate_id()[:12]}"
        outcome_ids.append(outcome_id)
        values.append(
            {
                "outcome_id": outcome_id,
                "run_id": run_id,
                "token_id": item.token_id,
                "outcome": item.outcome.value,
                "path": item.path.value,
                "completed": 1,
                "recorded_at": recorded_at,
                "error_hash": item.error_hash,
            }
        )
    if not values:
        return []
    try:
        result = conn.execute(token_outcomes_table.insert().returning(token_outcomes_table.c.outcome_id), values)
    except SQLAlchemyError as exc:
        raise LandscapeRecordError(
            f"record_terminal_outcomes_guarded failed — database rejected audit write: {type(exc).__name__}"
        ) from exc
    if len(result.fetchall()) != len(values):
        raise LandscapeRecordError("record_terminal_outcomes_guarded: incomplete batch — audit write failed")
    return outcome_ids


def _orphaned_transient_parents_in(snapshot: ReadSnapshot, run_id: str) -> list[SQLAlchemyRow[Any]]:
    """Read the I1a orphan sweep for ``run_id`` from one snapshot.

    A transient fork/expand parent outcome is witnessed when an edge of this
    run names it as parent and the edge's child token has any outcome in this
    run. Candidate parent outcomes stream in partitions; each partition's
    witnessed parent ids are read in one bounded SELECT. The former single
    correlated ``NOT EXISTS`` statement was quadratic on SQLite with no or
    stale statistics; this shape is linear with none or fresh. Residual: when
    ``sqlite_stat1`` recorded ``token_parents`` as tiny (about 1-40 rows),
    each witness SELECT scans all of ``token_parents``, every run, once per
    900-candidate partition, which with many foreign-run edges can cost more
    than the former statement. Only an operator ``ANALYZE`` (database
    maintenance runbook) creates that state; the product never runs
    ``ANALYZE`` or ``PRAGMA optimize``. Python holds one partition plus the
    orphans found.
    Both steps must share ``snapshot``: mixing snapshots can report an orphan
    that no committed state has, or miss one that every state has.

    Returns one ``(token_id, path)`` row per orphaned outcome row (duplicate
    outcome rows stay duplicated), ordered by ``(token_id, path)`` under the
    database's collation (the former statement had no defined order).
    """
    parent_paths = (
        TerminalPath.FORK_PARENT.value,
        TerminalPath.EXPAND_PARENT.value,
    )
    candidates = (
        select(token_outcomes_table.c.token_id, token_outcomes_table.c.path)
        .where(token_outcomes_table.c.run_id == run_id)
        .where(token_outcomes_table.c.path.in_(parent_paths))
        .where(token_outcomes_table.c.outcome == TerminalOutcome.TRANSIENT.value)
        .order_by(token_outcomes_table.c.token_id, token_outcomes_table.c.path)
    )
    child_outcomes = token_outcomes_table.alias("child_outcomes")
    # SELECT 1, not a column: (run_id, token_id) then covers the probe. With a
    # non-covered column, SQLite on stale ANALYZE statistics (tables believed
    # tiny) scanned child outcomes once per edge (measured quadratic).
    child_witness = (
        select(literal(1))
        .where(child_outcomes.c.token_id == token_parents_table.c.token_id)
        .where(child_outcomes.c.run_id == run_id)
        .exists()
    )
    # Built once: binding each partition's ids at execution keeps the loop
    # from leaving a statement per partition (holding its ids) for the
    # cyclic collector, so live memory stays at one partition.
    witnesses = (
        select(token_parents_table.c.parent_token_id)
        .distinct()
        .where(token_parents_table.c.run_id == run_id)
        .where(token_parents_table.c.parent_token_id.in_(bindparam("parent_ids", expanding=True)))
        .where(child_witness)
    )
    orphans: list[SQLAlchemyRow[Any]] = []
    with snapshot.stream_partitions(candidates, _ORPHAN_SWEEP_PARTITION_ROWS) as partitions:
        for partition in partitions:
            parent_ids = list(dict.fromkeys(row.token_id for row in partition))
            witnessed = {row.parent_token_id for row in snapshot.select_all(witnesses, {"parent_ids": parent_ids})}
            orphans.extend(row for row in partition if row.token_id not in witnessed)
    return orphans
