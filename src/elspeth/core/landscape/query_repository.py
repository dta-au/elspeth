"""QueryRepository: read-only queries for audit trail entities.

Provides the external read-only API used by MCP server, exporter, CLI,
and TUI. Does NOT need LandscapeDB — only read-only database ops for queries.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from typing import Any

import structlog
from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.engine import Row as SARow

from elspeth.contracts import (
    Call,
    NodeState,
    NodeStateStatus,
    RoutingEvent,
    Row,
    RowLineage,
    SchedulerEvent,
    Token,
    TokenOutcome,
    TokenParent,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json_loads
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.payload_store import IntegrityError as PayloadIntegrityError
from elspeth.contracts.payload_store import PayloadNotFoundError, PayloadStore
from elspeth.contracts.row_data import RowDataResult, RowDataState
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.index_use import checked_only
from elspeth.core.landscape._database_ops import ReadOnlyDatabaseOps
from elspeth.core.landscape.lineage_frames import load_lineage_frame
from elspeth.core.landscape.model_loaders import (
    CallLoader,
    NodeStateLoader,
    RoutingEventLoader,
    RowLoader,
    SchedulerEventLoader,
    TokenLoader,
    TokenOutcomeLoader,
    TokenParentLoader,
)
from elspeth.core.landscape.scheduler.work_items import item_from_mapping
from elspeth.core.landscape.schema import (
    artifacts_table,
    calls_table,
    coalesce_effects_table,
    node_states_table,
    routing_events_table,
    rows_table,
    scheduler_events_table,
    sink_effect_members_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.landscape.step_verification import assert_deterministic_results
from elspeth.core.payload_ledger.files import MissingPayloadError
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.core.payload_ledger.row_references import require_direct_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import require_coalesce_hashes, site_prefix

logger = structlog.get_logger(__name__)


def standing_node_failure(run_id: str) -> ColumnElement[bool]:
    """A failed attempt that no later attempt of the same token at the same node replaced."""
    states = node_states_table.c
    later = node_states_table.alias("later_attempt").c
    replaced = (
        select(later.state_id)
        .where(later.token_id == states.token_id, later.node_id == states.node_id, later.attempt > states.attempt)
        .correlate(node_states_table)
        .exists()
    )
    return and_(states.run_id == run_id, states.status == NodeStateStatus.FAILED, ~replaced)


class QueryRepository:
    """Read-only query repository for audit trail entities."""

    _QUERY_CHUNK_SIZE = 500

    def get_sink_error_handoffs(self, *, run_id: str, token_id: str, row_id: str) -> tuple[TokenWorkItem, ...]:
        """Read exact durable handoffs, including terminalized predecessor work.

        The caller must verify sink/disposition/hash and unique ownership before
        exposing a cause. A hash alone is never a lookup authority.
        """
        query = (
            select(token_work_items_table)
            .where(token_work_items_table.c.run_id == run_id)
            .where(token_work_items_table.c.token_id == token_id)
            .where(token_work_items_table.c.row_id == row_id)
            .where(token_work_items_table.c.pending_sink_name.is_not(None))
            .order_by(token_work_items_table.c.work_item_id)
        )
        return tuple(item_from_mapping(row._mapping) for row in self._ops.execute_fetchall(query))

    def __init__(
        self,
        ops: ReadOnlyDatabaseOps,
        *,
        row_loader: RowLoader,
        token_loader: TokenLoader,
        token_parent_loader: TokenParentLoader,
        node_state_loader: NodeStateLoader,
        routing_event_loader: RoutingEventLoader,
        call_loader: CallLoader,
        token_outcome_loader: TokenOutcomeLoader,
        scheduler_event_loader: SchedulerEventLoader | None = None,
        payload_store: PayloadStore | None = None,
    ) -> None:
        self._ops = ops
        self._row_loader = row_loader
        self._token_loader = token_loader
        self._token_parent_loader = token_parent_loader
        self._node_state_loader = node_state_loader
        self._routing_event_loader = routing_event_loader
        self._call_loader = call_loader
        self._token_outcome_loader = token_outcome_loader
        self._scheduler_event_loader = scheduler_event_loader or SchedulerEventLoader()
        self._payload_store = payload_store

    def verify_deterministic_results(self, *, source_run_id: str, current_run_id: str) -> None:
        """Compare finalized evidence after the last drain."""
        assert_deterministic_results(self._ops, source_run_id, current_run_id, self._payload_store)

    def get_rows(self, run_id: str) -> list[Row]:
        """Get all rows for a run.

        Args:
            run_id: Run ID

        Returns:
            List of Row models, ordered by row_index
        """
        order_column = rows_table.c.ingest_sequence if "ingest_sequence" in rows_table.c else rows_table.c.row_index
        query = select(rows_table).where(rows_table.c.run_id == run_id).order_by(order_column)
        db_rows = self._ops.execute_fetchall(query)
        return [self._row_loader.load(r) for r in db_rows]

    def get_tokens(self, row_id: str) -> list[Token]:
        """Get all tokens for a row.

        Args:
            row_id: Row ID

        Returns:
            List of Token models, ordered by created_at then token_id
            for deterministic export signatures.
        """
        query = select(tokens_table).where(tokens_table.c.row_id == row_id).order_by(tokens_table.c.created_at, tokens_table.c.token_id)
        db_rows = self._ops.execute_fetchall(query)
        return [self._token_loader.load(r) for r in db_rows]

    def get_node_states_for_token(self, token_id: str) -> list[NodeState]:
        """Get all node states for a token.

        Args:
            token_id: Token ID

        Returns:
            List of NodeState models (discriminated union), ordered by (step_index, attempt)
        """
        # Order by (step_index, attempt) for deterministic ordering across retries
        query = (
            select(node_states_table)
            .where(node_states_table.c.token_id == token_id)
            .order_by(node_states_table.c.step_index, node_states_table.c.attempt)
        )
        db_rows = self._ops.execute_fetchall(query)
        return [self._node_state_loader.load(r) for r in db_rows]

    def get_row(self, row_id: str) -> Row | None:
        """Get a row by ID.

        Args:
            row_id: Row ID

        Returns:
            Row model or None if not found
        """
        query = select(rows_table).where(rows_table.c.row_id == row_id)
        r = self._ops.execute_fetchone(query)
        if r is None:
            return None
        return self._row_loader.load(r)

    def get_rows_by_ids(self, row_ids: Sequence[str]) -> list[Row]:
        """Get rows by ID with one query per chunk. A missing row is left out, and the order is not defined."""
        ordered = tuple(dict.fromkeys(row_ids))
        rows: list[Row] = []
        for offset in range(0, len(ordered), self._QUERY_CHUNK_SIZE):
            query = select(rows_table).where(rows_table.c.row_id.in_(ordered[offset : offset + self._QUERY_CHUNK_SIZE]))
            rows.extend(self._row_loader.load(row) for row in self._ops.execute_fetchall(query))
        return rows

    def _retrieve_and_parse_payload(self, row: Row, source_data_ref: str) -> dict[str, object]:
        """Authenticate the row's own reference before loading a source payload."""
        row_id = row.row_id
        if isinstance(self._payload_store, RunPayloadStore | DiagnosticPayloadStore):
            prefix = site_prefix(run_id=row.run_id, table="rows", durable_key=row_id)
            with self._payload_store.db.read_only_connection() as conn:
                require_direct_on(conn, self._payload_store, prefix, "source_data_ref", source_data_ref, owner_id=row.run_id)
        if self._payload_store is None:
            raise ValueError("Cannot retrieve payload: payload store not configured")

        # PayloadIntegrityError = hash mismatch (corruption/tampering),
        # OSError = storage backend failure. Both translate to
        # AuditIntegrityError with context, matching
        # execution_repository.get_call_response_data().
        try:
            payload_bytes = self._payload_store.retrieve(source_data_ref)
        except MissingPayloadError as exc:
            raise PayloadNotFoundError(source_data_ref) from exc
        except PayloadIntegrityError as e:
            raise AuditIntegrityError(f"Payload integrity check failed for row {row_id} (ref={source_data_ref}): {e}") from e
        except OSError as e:
            logger.warning(
                "payload_retrieval_failed",
                row_id=row_id,
                source_data_ref=source_data_ref,
                error_type=type(e).__name__,
                exc_info=True,
            )
            raise AuditIntegrityError(f"Payload retrieval failed for row {row_id}: reason=payload_store_os_error") from e

        try:
            decoded_data = canonical_json_loads(payload_bytes.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise AuditIntegrityError(f"Corrupt payload for row {row_id} (ref={source_data_ref}): {e}") from e

        match decoded_data:
            case dict() as data:
                if (
                    isinstance(self._payload_store, RunPayloadStore | DiagnosticPayloadStore)
                    and set(data) != {"_repr"}
                    and row.source_data_hash != source_data_ref
                ):
                    raise AuditIntegrityError("Source row hash differs from its registered payload")
                return data
            case _:
                actual_type = type(decoded_data).__name__
                raise AuditIntegrityError(
                    f"Corrupt payload for row {row_id} (ref={source_data_ref}): expected JSON object, got {actual_type}"
                )

    def _load_payload_if_present(self, row: Row, source_data_ref: str) -> tuple[dict[str, Any] | None, bool]:
        """Return the source payload and its availability for explanation."""
        try:
            return self._retrieve_and_parse_payload(row, source_data_ref), True
        except PayloadNotFoundError as exc:
            logger.debug("Payload missing, continuing without source data", content_hash=exc.content_hash)
            return None, False

    def get_row_data(self, row_id: str) -> RowDataResult:
        """Get the payload data for a row with explicit state.

        Returns a RowDataResult with explicit state indicating why data
        may be unavailable. This replaces the previous ambiguous None return.

        Args:
            row_id: Row ID

        Returns:
            RowDataResult with state and data (if available)
        """
        row = self.get_row(row_id)
        if row is None:
            return RowDataResult(state=RowDataState.ROW_NOT_FOUND, data=None)

        if row.source_data_ref is None:
            return RowDataResult(state=RowDataState.NEVER_STORED, data=None)

        if self._payload_store is None:
            return RowDataResult(state=RowDataState.STORE_NOT_CONFIGURED, data=None)

        try:
            data = self._retrieve_and_parse_payload(row, row.source_data_ref)
            # Detect repr-fallback sentinel: quarantined data that couldn't be
            # canonically serialized is stored as {"_repr": repr(data)}.
            # Callers must know this is a lossy snapshot, not the real payload.
            if set(data.keys()) == {"_repr"}:
                return RowDataResult(state=RowDataState.REPR_FALLBACK, data=data)
            return RowDataResult(state=RowDataState.AVAILABLE, data=data)
        except PayloadNotFoundError as exc:
            logger.debug("Payload missing, returning MISSING state", content_hash=exc.content_hash)
            return RowDataResult(state=RowDataState.MISSING, data=None)

    def _load_lineage_paths(self, token_ids: Sequence[str]) -> dict[str, tuple[LineageFrame, ...]]:
        """Batch-load lineage paths from token_lineage_frames, keyed by token_id.

        Deliberately NOT run-scoped: a token_id is globally unique to exactly
        one run, and this backs query methods (``get_tokens_by_ids``) that are
        themselves intentionally unscoped by run. Tokens with no frames rows
        map to (). Depth gaps or duplicate depths are audit corruption.
        """
        ordered_token_ids = tuple(dict.fromkeys(token_ids))
        paths: dict[str, list[tuple[int, LineageFrame]]] = {token_id: [] for token_id in ordered_token_ids}
        for offset in range(0, len(ordered_token_ids), self._QUERY_CHUNK_SIZE):
            chunk = ordered_token_ids[offset : offset + self._QUERY_CHUNK_SIZE]
            query = select(
                token_lineage_frames_table.c.token_id,
                token_lineage_frames_table.c.run_id,
                token_lineage_frames_table.c.depth,
                token_lineage_frames_table.c.kind,
                token_lineage_frames_table.c.group_id,
                token_lineage_frames_table.c.member_key,
            ).where(token_lineage_frames_table.c.token_id.in_(chunk))
            for row in self._ops.execute_fetchall(query):
                paths[row.token_id].append(load_lineage_frame(row, run_id=row.run_id))
        result: dict[str, tuple[LineageFrame, ...]] = {}
        for token_id, entries in paths.items():
            entries.sort(key=lambda entry: entry[0])
            depths = [depth for depth, _frame in entries]
            if depths != list(range(len(depths))):
                raise AuditIntegrityError(f"token_lineage_frames for token {token_id!r} has non-dense depths {depths} — audit corruption")
            result[token_id] = tuple(frame for _depth, frame in entries)
        return result

    def get_token(self, token_id: str) -> Token | None:
        """Get a token by ID.

        Args:
            token_id: Token ID

        Returns:
            Token model or None if not found
        """
        query = select(tokens_table).where(tokens_table.c.token_id == token_id)
        r = self._ops.execute_fetchone(query)
        if r is None:
            return None
        lineage_path = self._load_lineage_paths([token_id])[token_id]
        return self._token_loader.load(r, lineage_path=lineage_path)

    def get_token_for_run(self, run_id: str, token_id: str) -> Token | None:
        """Get a token by ID, scoped to a run."""
        query = select(tokens_table).where(tokens_table.c.run_id == run_id, tokens_table.c.token_id == token_id)
        r = self._ops.execute_fetchone(query)
        if r is None:
            return None
        lineage_path = self._load_lineage_paths([token_id])[token_id]
        return self._token_loader.load(r, lineage_path=lineage_path)

    def get_tokens_by_ids(self, token_ids: Sequence[str]) -> list[Token]:
        """Get tokens by ID with one chunked batch query per input chunk.

        Results follow the first-seen order of ``token_ids`` and omit missing
        tokens. This read is intentionally unscoped by run so callers that
        validate Tier-1 lineage relationships can distinguish missing parents
        from cross-run parent corruption after hydration.
        """
        if not token_ids:
            return []

        ordered_token_ids = tuple(dict.fromkeys(token_ids))
        rows_by_id: dict[str, SARow[Any]] = {}
        for offset in range(0, len(ordered_token_ids), self._QUERY_CHUNK_SIZE):
            chunk = ordered_token_ids[offset : offset + self._QUERY_CHUNK_SIZE]
            query = select(tokens_table).where(tokens_table.c.token_id.in_(chunk))
            for row in self._ops.execute_fetchall(query):
                rows_by_id[row.token_id] = row

        lineage_paths = self._load_lineage_paths(list(rows_by_id.keys()))
        tokens_by_id = {
            token_id: self._token_loader.load(row, lineage_path=lineage_paths[token_id]) for token_id, row in rows_by_id.items()
        }
        return [tokens_by_id[token_id] for token_id in ordered_token_ids if token_id in tokens_by_id]

    def get_token_parents(self, token_id: str) -> list[TokenParent]:
        """Get parent relationships for a token (backward lineage).

        Args:
            token_id: Token ID (the child)

        Returns:
            List of TokenParent models (ordered by ordinal)
        """
        query = select(token_parents_table).where(token_parents_table.c.token_id == token_id).order_by(token_parents_table.c.ordinal)
        db_rows = self._ops.execute_fetchall(query)
        return [self._token_parent_loader.load(r) for r in db_rows]

    def require_coalesce_parents(self, token: Token, parent_ids: tuple[str, ...]) -> None:
        """Both materialized and completed merges have a durable parent identity."""
        e = coalesce_effects_table.c
        query = select(e.step_in_pipeline, e.expected_token_data_ref, e.parent_set_hash, e.effect_hash).where(
            e.run_id == token.run_id, e.result_token_id == token.token_id
        )
        effect = self._ops.execute_fetchone(query)
        step, ref = token.step_in_pipeline, token.token_data_ref
        if effect is None or step is None or ref is None or (step, ref) != (effect.step_in_pipeline, effect.expected_token_data_ref):
            raise AuditIntegrityError(f"Cannot check token_parents for '{token.token_id}' without a matching coalesce_effects row.")
        try:
            require_coalesce_hashes(parent_ids, step, ref, effect.parent_set_hash, effect.effect_hash)
        except AuditIntegrityError as exc:
            raise AuditIntegrityError(f"Ordered token_parents for '{token.token_id}' do not match the hashes in coalesce_effects.") from exc

    def get_scheduler_events(
        self,
        *,
        run_id: str,
        token_id: str | None = None,
        work_item_id: str | None = None,
    ) -> list[SchedulerEvent]:
        """Get scheduler transition events for a run, optionally narrowed to a token or work item."""
        predicates = [scheduler_events_table.c.run_id == run_id]
        if token_id is not None:
            predicates.append(scheduler_events_table.c.token_id == token_id)
        if work_item_id is not None:
            predicates.append(scheduler_events_table.c.work_item_id == work_item_id)
        query = select(scheduler_events_table).where(*predicates).order_by(scheduler_events_table.c.seq)
        db_rows = self._ops.execute_fetchall(query)
        return [self._scheduler_event_loader.load(r) for r in db_rows]

    def get_effect_artifact_members(self, run_id: str) -> dict[str, tuple[str, ...]]:
        """Map effect-linked artifacts to their ordered pipeline member tokens."""
        query = (
            select(artifacts_table.c.artifact_id, sink_effect_members_table.c.token_id)
            .select_from(
                artifacts_table.join(
                    sink_effect_members_table,
                    artifacts_table.c.sink_effect_id == sink_effect_members_table.c.effect_id,
                )
            )
            .where(artifacts_table.c.run_id == run_id)
            .where(artifacts_table.c.sink_effect_id.isnot(None))
            .order_by(artifacts_table.c.created_at, artifacts_table.c.artifact_id, sink_effect_members_table.c.ordinal)
        )
        members: dict[str, list[str]] = {}
        for row in self._ops.execute_fetchall(query):
            members.setdefault(row.artifact_id, []).append(row.token_id)
        return {artifact_id: tuple(token_ids) for artifact_id, token_ids in members.items()}

    def get_token_children(self, parent_token_id: str) -> list[TokenParent]:
        """Get child relationships for a token (forward lineage).

        Enables forward lineage queries: "what tokens were created from this parent?"
        This closes the audit trail gap where COALESCED tokens store join_group_id
        but forward traversal required reading node state output_data.

        Args:
            parent_token_id: Token ID (the parent)

        Returns:
            List of TokenParent models where this token is the parent.
            A fork or expansion numbers children in emission order. For a
            merge the sole child edge gives this parent's input position.
        """
        query = (
            select(token_parents_table)
            .where(token_parents_table.c.parent_token_id == parent_token_id)
            .order_by(token_parents_table.c.ordinal, token_parents_table.c.token_id)
        )
        db_rows = self._ops.execute_fetchall(query)
        return [self._token_parent_loader.load(r) for r in db_rows]

    def get_routing_events(self, state_id: str) -> list[RoutingEvent]:
        """Get routing events for a node state.

        Args:
            state_id: State ID

        Returns:
            List of RoutingEvent models, ordered by ordinal then event_id
            for deterministic export signatures.
        """
        query = (
            select(routing_events_table)
            .where(routing_events_table.c.state_id == state_id)
            .order_by(routing_events_table.c.ordinal, routing_events_table.c.event_id)
        )
        db_rows = self._ops.execute_fetchall(query)
        return [self._routing_event_loader.load(r) for r in db_rows]

    def get_calls(self, state_id: str) -> list[Call]:
        """Get external calls for a node state.

        Args:
            state_id: State ID

        Returns:
            List of Call models, ordered by call_index
        """
        query = select(calls_table).where(calls_table.c.state_id == state_id).order_by(calls_table.c.call_index)
        db_rows = self._ops.execute_fetchall(query)
        return [self._call_loader.load(r) for r in db_rows]

    # === Batch Query Methods for State Sets (ech8: N+1 query fix for lineage) ===
    #
    # These methods fetch entities for a set of state IDs in a single query,
    # replacing the N+1 pattern where per-state queries nested inside loops.

    def get_routing_events_for_states(self, state_ids: list[str]) -> list[RoutingEvent]:
        """Get routing events for multiple states in one query.

        Chunks state_ids to stay within SQLite's SQLITE_MAX_VARIABLE_NUMBER
        limit (default 999).

        Note: Each chunk is a separate query. For completed runs this is safe.
        For in-progress runs, concurrent writes between chunks could produce
        inconsistent results. Query only completed runs for reliable results.

        Args:
            state_ids: List of state IDs to query

        Returns:
            List of RoutingEvent models, ordered by execution order
            (step_index, attempt, ordinal, event_id)
        """
        if not state_ids:
            return []

        queries = []
        for offset in range(0, len(state_ids), self._QUERY_CHUNK_SIZE):
            chunk = state_ids[offset : offset + self._QUERY_CHUNK_SIZE]
            query = (
                select(
                    routing_events_table,
                    node_states_table.c.step_index,
                    node_states_table.c.attempt,
                )
                .join(
                    node_states_table,
                    and_(
                        routing_events_table.c.state_id == node_states_table.c.state_id,
                        routing_events_table.c.run_id == node_states_table.c.run_id,
                    ),
                )
                .where(routing_events_table.c.state_id.in_(chunk))
            )
            queries.append(query)

        all_db_rows = [row for db_rows in self._ops.execute_fetchall_many(queries) for row in db_rows]
        # Sort with total ordering: state_id breaks ties when multiple tokens
        # share the same step_index/attempt (e.g., forked paths at the same step).
        all_db_rows.sort(key=lambda r: (r.step_index, r.attempt, r.state_id, r.ordinal, r.event_id))
        return [self._routing_event_loader.load(r) for r in all_db_rows]

    def get_calls_for_states(self, state_ids: list[str]) -> list[Call]:
        """Get external calls for multiple states in one query.

        Chunks state_ids to stay within SQLite's SQLITE_MAX_VARIABLE_NUMBER
        limit (default 999).

        Note: Each chunk is a separate query. For completed runs this is safe.
        For in-progress runs, concurrent writes between chunks could produce
        inconsistent results. Query only completed runs for reliable results.

        Args:
            state_ids: List of state IDs to query

        Returns:
            List of Call models, ordered by execution order
            (step_index, attempt, call_index)
        """
        if not state_ids:
            return []

        queries = []
        for offset in range(0, len(state_ids), self._QUERY_CHUNK_SIZE):
            chunk = state_ids[offset : offset + self._QUERY_CHUNK_SIZE]
            query = (
                select(
                    calls_table,
                    node_states_table.c.step_index,
                    node_states_table.c.attempt,
                )
                .join(node_states_table, calls_table.c.state_id == node_states_table.c.state_id)
                .where(calls_table.c.state_id.in_(chunk))
            )
            queries.append(query)

        all_db_rows = [row for db_rows in self._ops.execute_fetchall_many(queries) for row in db_rows]
        # Sort with total ordering: state_id breaks ties when multiple tokens
        # share the same step_index/attempt (e.g., forked paths at the same step).
        all_db_rows.sort(key=lambda r: (r.step_index, r.attempt, r.state_id, r.call_index))
        return [self._call_loader.load(r) for r in all_db_rows]

    # === Batch Query Methods (Bug 76r: N+1 query fix for exporter) ===
    #
    # These methods fetch all entities for a run in a single query,
    # replacing the N+1 pattern where per-entity queries nested inside loops.

    def get_all_tokens_for_run(self, run_id: str) -> list[Token]:
        """Get all tokens for a run (batch query).

        Args:
            run_id: Run ID

        Returns:
            List of Token models, ordered by row_id then created_at
        """
        # JOIN through rows table to filter by run_id
        query = (
            select(tokens_table)
            .join(rows_table, tokens_table.c.row_id == rows_table.c.row_id)
            .where(rows_table.c.run_id == run_id)
            .order_by(tokens_table.c.row_id, tokens_table.c.created_at, tokens_table.c.token_id)
        )
        db_rows = self._ops.execute_fetchall(query)
        return [self._token_loader.load(r) for r in db_rows]

    def get_all_node_states_for_run(self, run_id: str) -> list[NodeState]:
        """Get all node states for a run (batch query).

        Args:
            run_id: Run ID

        Returns:
            List of NodeState models, ordered by token_id then step_index then attempt
        """
        # node_states has run_id denormalized (see the engine-patterns-reference
        # skill §Composite Primary Key Pattern: nodes Table)
        query = (
            select(node_states_table)
            .where(node_states_table.c.run_id == run_id)
            .order_by(
                node_states_table.c.token_id,
                node_states_table.c.step_index,
                node_states_table.c.attempt,
            )
        )
        db_rows = self._ops.execute_fetchall(query)
        return [self._node_state_loader.load(r) for r in db_rows]

    def get_all_routing_events_for_run(self, run_id: str) -> list[RoutingEvent]:
        """Get all routing events for a run (batch query).

        Args:
            run_id: Run ID

        Returns:
            List of RoutingEvent models, ordered by execution order
            (step_index, attempt, ordinal, event_id)
        """
        # JOIN through node_states to filter by run_id
        query = (
            select(routing_events_table)
            .join(
                node_states_table,
                and_(
                    routing_events_table.c.state_id == node_states_table.c.state_id,
                    routing_events_table.c.run_id == node_states_table.c.run_id,
                ),
            )
            .where(routing_events_table.c.run_id == run_id)
            .order_by(
                node_states_table.c.step_index,
                node_states_table.c.attempt,
                node_states_table.c.state_id,
                routing_events_table.c.ordinal,
                routing_events_table.c.event_id,
            )
        )
        db_rows = self._ops.execute_fetchall(query)
        return [self._routing_event_loader.load(r) for r in db_rows]

    def get_all_calls_for_run(self, run_id: str) -> list[Call]:
        """Get all calls (state-parented) for a run (batch query).

        Note: Operation-parented calls are fetched separately via get_operation_calls.
        This method only returns calls parented by node_states.

        Args:
            run_id: Run ID

        Returns:
            List of Call models, ordered by execution order
            (step_index, attempt, call_index)
        """
        # JOIN through node_states to filter by run_id
        # Only state-parented calls (state_id IS NOT NULL)
        query = (
            select(calls_table)
            .join(node_states_table, calls_table.c.state_id == node_states_table.c.state_id)
            .where(node_states_table.c.run_id == run_id)
            .order_by(
                node_states_table.c.step_index,
                node_states_table.c.attempt,
                node_states_table.c.state_id,
                calls_table.c.call_index,
            )
        )
        db_rows = self._ops.execute_fetchall(query)
        return [self._call_loader.load(r) for r in db_rows]

    def get_all_token_parents_for_run(self, run_id: str) -> list[TokenParent]:
        """Get all token parent relationships for a run (batch query).

        Args:
            run_id: Run ID

        Returns:
            List of TokenParent models, ordered by token_id then ordinal
        """
        query = (
            select(token_parents_table)
            .where(token_parents_table.c.run_id == run_id)
            .order_by(token_parents_table.c.token_id, token_parents_table.c.ordinal)
        )
        db_rows = self._ops.execute_fetchall(query)
        return [self._token_parent_loader.load(r) for r in db_rows]

    def get_all_token_outcomes_for_run(self, run_id: str) -> list[TokenOutcome]:
        """Get all token outcomes for a run (batch query).

        Args:
            run_id: Run ID

        Returns:
            List of TokenOutcome models, ordered by token_id then recorded_at
        """
        query = (
            select(token_outcomes_table)
            .where(token_outcomes_table.c.run_id == run_id)
            .order_by(token_outcomes_table.c.token_id, token_outcomes_table.c.recorded_at)
        )
        db_rows = self._ops.execute_fetchall(query)
        return [self._token_outcome_loader.load(r) for r in db_rows]

    # === Chunked Export Read APIs (elspeth-3ae79a4775: bounded-memory export) ===
    #
    # These methods let the exporter stream a run's row family in bounded
    # batches instead of preloading every child collection for the run.
    # Contract: grouping a set-scoped result by parent id yields exactly the
    # same per-parent sequences as grouping the corresponding full-run getter.
    # Each parent's children always land in a single IN-chunk (chunks partition
    # the parent ids) ordered by the same ORDER BY, so per-parent order is
    # exact. The flat cross-parent order follows input-chunk order — callers
    # must group by parent id, not rely on the flat sequence.
    #
    # Note: Each chunk/page is a separate query. For completed runs this is
    # safe. For in-progress runs, concurrent writes between queries could
    # produce inconsistent results. Query only completed runs.

    def iter_rows_for_run(self, run_id: str, *, batch_size: int = _QUERY_CHUNK_SIZE) -> Iterator[list[Row]]:
        """Iterate rows for a run in bounded batches (keyset pagination).

        Yields lists of Row models in the same global order as
        :meth:`get_rows` (``ingest_sequence`` ascending), loading at most
        ``batch_size`` rows per query. ``ingest_sequence`` is ``NOT NULL``
        and unique per run (``UniqueConstraint("run_id", "ingest_sequence")``),
        so it is an exact keyset cursor: no row can be skipped or duplicated
        between pages.

        Args:
            run_id: Run ID
            batch_size: Maximum rows per yielded batch (must be >= 1)

        Yields:
            Non-empty lists of Row models, ordered by ingest_sequence

        Raises:
            ValueError: If batch_size < 1
            AuditIntegrityError: If a row has NULL ingest_sequence — the
                schema declares the column NOT NULL, so this is Tier-1
                audit-database corruption
        """
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {batch_size}")
        last_ingest_sequence: int | None = None
        while True:
            query = select(rows_table).where(rows_table.c.run_id == run_id)
            if last_ingest_sequence is not None:
                query = query.where(rows_table.c.ingest_sequence > last_ingest_sequence)
            query = query.order_by(rows_table.c.ingest_sequence).limit(batch_size)
            db_rows = self._ops.execute_fetchall(query)
            if not db_rows:
                return
            last_ingest_sequence = db_rows[-1].ingest_sequence
            if last_ingest_sequence is None:
                raise AuditIntegrityError(
                    f"Row '{db_rows[-1].row_id}' in run {run_id!r} has NULL ingest_sequence — the schema "
                    f"declares it NOT NULL, so this is a Tier-1 audit-database integrity violation."
                )
            yield [self._row_loader.load(r) for r in db_rows]
            if len(db_rows) < batch_size:
                return

    def get_tokens_for_rows(self, run_id: str, row_ids: Sequence[str]) -> list[Token]:
        """Get tokens for a set of rows (chunked batch query).

        Within each row, tokens are ordered by (created_at, token_id) — the
        same per-row ordering as :meth:`get_tokens` and
        :meth:`get_all_tokens_for_run`. Chunks row_ids to stay within
        SQLite's SQLITE_MAX_VARIABLE_NUMBER limit (default 999).

        Args:
            run_id: Run ID (guards against cross-run contamination)
            row_ids: Row IDs to fetch tokens for

        Returns:
            List of Token models; group by row_id for per-row sequences
        """
        if not row_ids:
            return []
        tokens: list[Token] = []
        for offset in range(0, len(row_ids), self._QUERY_CHUNK_SIZE):
            chunk = row_ids[offset : offset + self._QUERY_CHUNK_SIZE]
            query = (
                select(tokens_table)
                .where(checked_only(tokens_table.c.run_id == run_id))
                .where(tokens_table.c.row_id.in_(chunk))
                .order_by(tokens_table.c.row_id, tokens_table.c.created_at, tokens_table.c.token_id)
            )
            tokens.extend(self._token_loader.load(r) for r in self._ops.execute_fetchall(query))
        return tokens

    def get_token_parents_for_tokens(self, token_ids: Sequence[str]) -> list[TokenParent]:
        """Get parent relationships for a set of tokens (chunked batch query).

        Within each token, parents are ordered by ordinal — the same
        per-token ordering as :meth:`get_token_parents` and
        :meth:`get_all_token_parents_for_run`. Chunks token_ids to stay
        within SQLite's SQLITE_MAX_VARIABLE_NUMBER limit (default 999).

        Args:
            token_ids: Child token IDs to fetch parent links for

        Returns:
            List of TokenParent models; group by token_id for per-token sequences
        """
        if not token_ids:
            return []
        parents: list[TokenParent] = []
        for offset in range(0, len(token_ids), self._QUERY_CHUNK_SIZE):
            chunk = token_ids[offset : offset + self._QUERY_CHUNK_SIZE]
            query = (
                select(token_parents_table)
                .where(token_parents_table.c.token_id.in_(chunk))
                .order_by(token_parents_table.c.token_id, token_parents_table.c.ordinal)
            )
            parents.extend(self._token_parent_loader.load(r) for r in self._ops.execute_fetchall(query))
        return parents

    def get_node_states_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[NodeState]:
        """Get node states for a set of tokens (chunked batch query).

        Within each token, states are ordered by (step_index, attempt) — the
        same per-token ordering as :meth:`get_node_states_for_token` and
        :meth:`get_all_node_states_for_run`. Chunks token_ids to stay within
        SQLite's SQLITE_MAX_VARIABLE_NUMBER limit (default 999).

        Args:
            run_id: Run ID (guards against cross-run contamination)
            token_ids: Token IDs to fetch states for

        Returns:
            List of NodeState models; group by token_id for per-token sequences
        """
        if not token_ids:
            return []
        states: list[NodeState] = []
        for offset in range(0, len(token_ids), self._QUERY_CHUNK_SIZE):
            chunk = token_ids[offset : offset + self._QUERY_CHUNK_SIZE]
            query = (
                select(node_states_table)
                .where(checked_only(node_states_table.c.run_id == run_id))
                .where(node_states_table.c.token_id.in_(chunk))
                .order_by(
                    node_states_table.c.token_id,
                    node_states_table.c.step_index,
                    node_states_table.c.attempt,
                )
            )
            states.extend(self._node_state_loader.load(r) for r in self._ops.execute_fetchall(query))
        return states

    def get_token_outcomes_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[TokenOutcome]:
        """Get token outcomes for a set of tokens (chunked batch query).

        Within each token, outcomes are ordered by recorded_at — the same
        per-token ordering as :meth:`get_all_token_outcomes_for_run`. Chunks
        token_ids to stay within SQLite's SQLITE_MAX_VARIABLE_NUMBER limit
        (default 999).

        Args:
            run_id: Run ID (guards against cross-run contamination)
            token_ids: Token IDs to fetch outcomes for

        Returns:
            List of TokenOutcome models; group by token_id for per-token sequences
        """
        if not token_ids:
            return []
        outcomes: list[TokenOutcome] = []
        for offset in range(0, len(token_ids), self._QUERY_CHUNK_SIZE):
            chunk = token_ids[offset : offset + self._QUERY_CHUNK_SIZE]
            query = (
                select(token_outcomes_table)
                .where(token_outcomes_table.c.run_id == run_id)
                .where(token_outcomes_table.c.token_id.in_(chunk))
                .order_by(token_outcomes_table.c.token_id, token_outcomes_table.c.recorded_at)
            )
            outcomes.extend(self._token_outcome_loader.load(r) for r in self._ops.execute_fetchall(query))
        return outcomes

    def get_scheduler_events_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[SchedulerEvent]:
        """Get scheduler transition events for a set of tokens (chunked batch query).

        Within each token, events are ordered by (recorded_at, event_id) —
        the same per-token ordering as :meth:`get_scheduler_events`. Chunks
        token_ids to stay within SQLite's SQLITE_MAX_VARIABLE_NUMBER limit
        (default 999).

        Args:
            run_id: Run ID (guards against cross-run contamination)
            token_ids: Token IDs to fetch scheduler events for

        Returns:
            List of SchedulerEvent models; group by token_id for per-token sequences
        """
        if not token_ids:
            return []
        events: list[SchedulerEvent] = []
        for offset in range(0, len(token_ids), self._QUERY_CHUNK_SIZE):
            chunk = token_ids[offset : offset + self._QUERY_CHUNK_SIZE]
            query = (
                select(scheduler_events_table)
                .where(scheduler_events_table.c.run_id == run_id)
                .where(scheduler_events_table.c.token_id.in_(chunk))
                .order_by(scheduler_events_table.c.seq)
            )
            events.extend(self._scheduler_event_loader.load(r) for r in self._ops.execute_fetchall(query))
        return events

    # === Explain Methods (Graceful Degradation) ===

    def explain_row(self, run_id: str, row_id: str) -> RowLineage | None:
        """Get lineage with the recorded hash even when the payload file is missing.

        Args:
            run_id: Run this row belongs to
            row_id: Row ID to explain

        Returns:
            RowLineage with hash and optionally source data, or None if row not found

        Raises:
            AuditIntegrityError: If row exists but belongs to a different run,
                payload data is corrupt, fails integrity check,
                or cannot be retrieved due to infrastructure failure
        """
        row = self.get_row(row_id)
        if row is None:
            return None

        # Validate row belongs to the specified run — cross-run mismatch is a
        # caller bug or data corruption, not a normal "not found" case
        if row.run_id != run_id:
            raise AuditIntegrityError(f"Row {row_id} belongs to run {row.run_id}, not {run_id}")

        source_data: dict[str, Any] | None = None
        payload_available = False

        if row.source_data_ref is not None and self._payload_store is not None:
            source_data, payload_available = self._load_payload_if_present(row, row.source_data_ref)

        return RowLineage(
            row_id=row.row_id,
            run_id=row.run_id,
            source_node_id=row.source_node_id,
            row_index=row.row_index,
            source_row_index=row.source_row_index,
            ingest_sequence=row.ingest_sequence,
            source_data_hash=row.source_data_hash,
            created_at=row.created_at,
            source_data=source_data,
            payload_available=payload_available,
        )
