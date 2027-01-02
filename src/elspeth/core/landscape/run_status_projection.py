"""Audit-derived run-status counter projections."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import Select, and_, case, func, select

from elspeth.contracts import NodeStateStatus, NodeType
from elspeth.contracts.enums import FrameKind, GroupSettlementReason, TerminalOutcome
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.source_end import SourceCutShort
from elspeth.core.landscape._database_ops import ReadOnlyDatabaseOps
from elspeth.core.landscape.data_flow.serialization import decode_recorded_json
from elspeth.core.landscape.rejected_rows import RefusedFailedRows, discarded_by_source, refused_failed_rows
from elspeth.core.landscape.schema import (
    RunSourceLifecycleState,
    node_states_table,
    nodes_table,
    run_sources_table,
    token_lineage_frames_table,
    token_outcomes_table,
    tokens_table,
    validation_errors_table,
)
from elspeth.core.landscape.terminal_transform_failures import failed_collector_groups


def cut_short_sources(run_ids: Sequence[str]) -> Select[tuple[str, str, str | None]]:
    """Select run, name and reason of every source of these runs that was not read to its end.

    ``run_sources`` names the validation error that ended such a source. The
    reason is NULL only in a damaged store: the error is missing or belongs to
    another run or source.
    """
    errors, sources = validation_errors_table.c, run_sources_table.c
    refusal = and_(errors.error_id == sources.cut_short_error_id, errors.run_id == sources.run_id, errors.node_id == sources.source_node_id)
    return (
        select(sources.run_id, sources.source_name, errors.error.label("reason"))
        .select_from(run_sources_table.outerjoin(validation_errors_table, refusal))
        .where(
            sources.run_id.in_(run_ids),
            (sources.lifecycle_state == RunSourceLifecycleState.CUT_SHORT.value) | sources.cut_short_error_id.is_not(None),
        )
        .order_by(sources.run_id, sources.source_name)
    )


class AuditRunStatusProjection:
    """Reconstruct terminal run counters from durable audit tables."""

    def __init__(self, ops: ReadOnlyDatabaseOps) -> None:
        self._ops = ops

    def count_failed_collector_groups(self, run_id: str) -> int:
        """Count immutable group-level failure verdicts (G), including empty groups.

        G comes from the counting authority's
        :func:`~elspeth.core.landscape.terminal_transform_failures.failed_collector_groups`,
        the one definition the web accounting and the MCP run summary also count.
        """
        row = self._ops.execute_fetchone(select(func.count()).select_from(failed_collector_groups((run_id,)).subquery()))
        if row is None:
            raise AuditIntegrityError("count_failed_collector_groups returned no row for a COUNT aggregate")
        return int(row[0])

    def count_refused_failed_rows(self, run_id: str) -> RefusedFailedRows:
        """Count the rows that had failed before their output refused them."""
        refused = refused_failed_rows((run_id,)).subquery()
        on_fallback = case((refused.c.outcome == TerminalOutcome.TRANSIENT.value, 1))
        rejected_by_source = case((refused.c.rejected_by_source, 1))
        row = self._ops.execute_fetchone(select(func.count(on_fallback), func.count(rejected_by_source)).select_from(refused))
        if row is None:
            raise AuditIntegrityError("count_refused_failed_rows returned no row for a COUNT aggregate")
        return RefusedFailedRows(on_fallback=int(row[0]), rejected_by_source=int(row[1]))

    def count_rows_discarded_by_source(self, run_id: str) -> int:
        """Count the rows that a source of this run rejected and discarded; no other count holds them."""
        row = self._ops.execute_fetchone(select(func.count()).select_from(validation_errors_table).where(discarded_by_source((run_id,))))
        if row is None:
            raise AuditIntegrityError("count_rows_discarded_by_source returned no row for a COUNT aggregate")
        return int(row[0])

    def sink_received_rows(self, run_id: str, node_id: str) -> bool:
        """Include refusals, fallback deliveries and work before a resume."""
        states = node_states_table.c
        row = self._ops.execute_fetchone(select(states.node_id).where(states.run_id == run_id, states.node_id == node_id).limit(1))
        return row is not None

    def sources_cut_short(self, run_id: str) -> tuple[SourceCutShort, ...]:
        """List the sources of this run that were not read to their end, each with its reason."""
        rows = self._ops.execute_fetchall(cut_short_sources((run_id,)))
        for row in rows:
            if not row.reason:
                raise AuditIntegrityError(f"Run {run_id!r}: source {row.source_name!r} was cut short without a recorded reason")
        return tuple(SourceCutShort(source_name=row.source_name, reason=row.reason) for row in rows)

    def count_distinct_source_rows_with_terminal_outcome(self, run_id: str) -> int:
        """Count the distinct source rows that reached a terminal outcome.

        ``rows_processed`` semantics — the canonical definition (F2,
        elspeth-resume-fork-reemit) — is "one per *source row*", NOT one per
        terminal token.  The live processing loops increment ``rows_processed``
        exactly once per source row pulled from the source iterator
        (``resume.py`` ``run_resume_processing_loop`` and the main
        ``_run_main_processing_loop``), and structural fan-out
        (fork / expand) or fan-in (aggregation / coalesce) never moves that
        counter.  Reconstructing it from the audit trail therefore CANNOT be a
        per-token tally: a 1-source-row fork emits two leaf tokens, a
        3-source-row aggregation emits one result token, a 1-source-row expand
        emits N children — yet each contributes exactly its *source rows* to
        ``rows_processed`` (1, 3, 1 respectively).

        ``row_id`` is the stable source-row identity — it never changes across
        fork, coalesce or aggregation (docs/contracts/system-operations.md
        §Identity Semantics):
        fork and expand children inherit their parent's ``row_id``
        (``tokens.expand_token`` / ``fork_token`` pass ``row_id=parent.row_id``),
        and aggregation's ``BATCH_CONSUMED`` tokens retain their own source
        ``row_id`` while the synthetic result token reuses one of them.  So the
        faithful reconstruction is the count of DISTINCT ``row_id`` among tokens
        that reached a *terminal* outcome (``completed = 1``) — this counts each
        source row once regardless of how many tokens it spawned, and matches an
        uninterrupted run field-for-field (verified across fork / aggregation /
        expand archetypes).

        ``completed = 1`` is the terminal boundary: it includes structural
        TRANSIENT parents (``FORK_PARENT`` / ``EXPAND_PARENT``) and
        ``BATCH_CONSUMED`` tokens (all terminal), and excludes non-terminal
        ``BUFFERED`` rows (``completed = 0``) — a row whose only audit record is
        ``BUFFERED`` has not yet been processed to a terminal state, so it must
        not inflate ``rows_processed``.

        Args:
            run_id: Run ID

        Returns:
            Distinct source-row count among terminal token outcomes.

        Raises:
            AuditIntegrityError: If the count query returns no row — a
                ``COUNT`` aggregate always returns exactly one row, so a NULL
                result indicates Tier-1 audit-database corruption.
        """
        query = (
            select(func.count(func.distinct(tokens_table.c.row_id)))
            .select_from(
                token_outcomes_table.join(
                    tokens_table,
                    (token_outcomes_table.c.token_id == tokens_table.c.token_id) & (token_outcomes_table.c.run_id == tokens_table.c.run_id),
                )
            )
            .where(token_outcomes_table.c.run_id == run_id)
            .where(token_outcomes_table.c.completed == 1)
        )
        r = self._ops.execute_fetchone(query)
        if r is None:
            raise AuditIntegrityError(
                f"count_distinct_source_rows_with_terminal_outcome returned no row for run {run_id!r} — "
                f"a COUNT aggregate must always return exactly one row; a NULL result is a Tier-1 "
                f"audit-database integrity violation."
            )
        return int(r[0])

    def count_failed_coalesce_barrier_rows(self, run_id: str) -> int:
        """Count distinct (barrier node, fork group) barriers that FAILED.

        ``rows_coalesce_failed`` semantics (elspeth-7294de558e): the counter is
        per failed *barrier group* — one pending key ``(barrier_name,
        fork_group_id)``, the key the coalesce and row_union executors hold a
        group under — NOT per branch token.  The durable evidence is the
        family of FAILED ``node_states`` those executors write at the barrier
        node: one FAILED state per *arrived branch token*, all sharing the
        same ``(node_id, fork group)``.  A naive count of FAILED states (or of
        the per-branch ``(FAILURE, UNROUTED)`` ``token_outcomes``, which carry
        no node attribution at all) over-reports a 2-branch barrier failure as
        2; the faithful reconstruction is the count of DISTINCT
        ``(node_id, fork group)`` pairs.

        The group, not the source row: sibling EXPAND members share one
        ``row_id``, and each opens its own fork group (the executors re-keyed
        from ``row_id`` to ``fork_group_id`` for exactly this, spec §5 /
        arch-M1). Keying on ``row_id`` collapsed two failed groups of one
        exploded row into one while the live counter counted both — the
        second tolerated live/audit corner, now closed. The fork group is the
        token's innermost FORK lineage frame (``path_fork_group_id``, the
        executors' own accessor), read from ``token_lineage_frames``.

        ANCHOR CHOICE (pinned by
        ``tests/unit/core/landscape/test_query_methods.py::TestAuditRunStatusProjection``):
        the query anchors on ``node_states.status = 'failed'`` joined to
        ``nodes.node_type IN ('coalesce', 'row_union')`` — indexed, structural columns —
        rather than on the ``failure_reason`` strings inside ``error_json``
        (stringly, unindexed, and ambiguous: ``all_branches_lost`` is written
        by two different resolution paths).  The fork group comes from the
        ``token_lineage_frames`` join on the token's deepest FORK frame; a
        FAILED barrier state whose token has no FORK frame is Tier-1
        corruption (the executors refuse such a token before writing).

        ONE exclusion, applied Python-side on the parsed error payload: a
        ``late_arrival_after_merge`` state is a straggler token rejected AFTER
        the barrier already resolved — it is not itself a barrier failure.
        After a *failed* merge the pair is already counted via the barrier's
        own ``_fail_pending`` states (the DISTINCT collapse absorbs the
        straggler); after a *successful* merge the pair must not be counted at
        all, which only the reason exclusion guarantees.

        Breadth: every failed barrier with a FAILED state is counted —
        arrival-time failures (branch-lost cascades via
        ``_evaluate_after_loss``, immediate merge failures such as
        ``select_branch_not_arrived``) as well as timeout/flush sweeps. A group
        that failed with ZERO arrived members (a loss or a
        ``best_effort_timeout_no_arrivals`` / ``first_timeout_no_arrivals``
        timeout before any arrival) leaves no state when it fails; it becomes
        visible here only through a later straggler's late-arrival FAILED
        state. The live accumulator counts the same evidence (the
        ``counts_failed_barrier`` result marker); the one tolerated corner
        (audit exceeds live) is documented at ``_PARITY_EXCLUDED_FIELDS``
        (elspeth-ff6d48c180).

        Cumulativity: resume re-drives record under the SAME ``run_id``
        (resume provenance lives in ``resume_checkpoint_id``), so a single
        run-scoped query covers run-1 failures AND resumed-run failures, and
        the DISTINCT collapse dedupes a barrier that recorded states in both.

        Args:
            run_id: Run ID

        Returns:
            Distinct failed-barrier count for the run (run-1 + all resumes).

        Raises:
            AuditIntegrityError: If a FAILED barrier node_state carries no
                parseable ``error_json`` — the write side requires an error
                payload for FAILED states, so its absence is Tier-1
                audit-database corruption — or its token has no FORK lineage
                frame to name the group.
        """
        deeper_fork_frame = token_lineage_frames_table.alias("deeper_fork_frame")
        innermost_fork_depth = (
            select(func.max(deeper_fork_frame.c.depth))
            .where(deeper_fork_frame.c.run_id == node_states_table.c.run_id)
            .where(deeper_fork_frame.c.token_id == node_states_table.c.token_id)
            .where(deeper_fork_frame.c.kind == FrameKind.FORK.value)
            .scalar_subquery()
        )
        query = (
            select(
                node_states_table.c.node_id,
                tokens_table.c.row_id,
                token_lineage_frames_table.c.group_id.label("fork_group_id"),
                node_states_table.c.error_json,
            )
            .select_from(
                node_states_table.join(
                    nodes_table,
                    (node_states_table.c.node_id == nodes_table.c.node_id) & (node_states_table.c.run_id == nodes_table.c.run_id),
                )
                .join(
                    tokens_table,
                    (node_states_table.c.token_id == tokens_table.c.token_id) & (node_states_table.c.run_id == tokens_table.c.run_id),
                )
                .outerjoin(
                    token_lineage_frames_table,
                    (token_lineage_frames_table.c.run_id == node_states_table.c.run_id)
                    & (token_lineage_frames_table.c.token_id == node_states_table.c.token_id)
                    & (token_lineage_frames_table.c.kind == FrameKind.FORK.value)
                    & (token_lineage_frames_table.c.depth == innermost_fork_depth),
                )
            )
            .where(node_states_table.c.run_id == run_id)
            .where(node_states_table.c.status == NodeStateStatus.FAILED.value)
            .where(nodes_table.c.node_type.in_((NodeType.COALESCE.value, NodeType.ROW_UNION.value)))
        )
        failed_barriers: set[tuple[str, str]] = set()
        for db_row in self._ops.execute_fetchall(query):
            if db_row.error_json is None:
                raise AuditIntegrityError(
                    f"FAILED barrier node_state for node {db_row.node_id!r} / row {db_row.row_id!r} in run "
                    f"{run_id!r} has no error_json — the write side requires an error payload for FAILED "
                    f"states, so this is a Tier-1 audit-database integrity violation."
                )
            try:
                error_payload = decode_recorded_json(db_row.error_json)
            except AuditIntegrityError as exc:
                raise AuditIntegrityError(
                    f"FAILED barrier node_state for node {db_row.node_id!r} / row {db_row.row_id!r} in run "
                    f"{run_id!r} has unparseable or non-object error_json"
                ) from exc
            # Exclude benign stragglers arriving after a successful coalesce
            # merge or row_union release. Every other FAILED payload — including
            # ExecutionError shapes with no failure_reason — is a real failed
            # barrier. .get() reads the optional discriminator across the valid
            # payload shapes without crashing on the keyless one.
            if error_payload.get("failure_reason") in {GroupSettlementReason.LATE_ARRIVAL_AFTER_MERGE.value, "late_arrival_after_release"}:
                continue
            if db_row.fork_group_id is None:
                raise AuditIntegrityError(
                    f"FAILED barrier node_state for node {db_row.node_id!r} / row {db_row.row_id!r} in run "
                    f"{run_id!r} belongs to a token with no FORK lineage frame — a barrier holds only branch "
                    f"tokens of a fork group, so this is a Tier-1 audit-database integrity violation."
                )
            failed_barriers.add((db_row.node_id, db_row.fork_group_id))
        return len(failed_barriers)
