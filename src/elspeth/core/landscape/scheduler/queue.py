"""Queue intake for scheduler work items: enqueue verbs and fenced ingest.

Persisting READY continuations (plain, claimed-in-transaction, and the
composed fenced leader INGEST). Depends on the lease repository for the
in-transaction claim CAS. Extracted from ``TokenSchedulerRepository``
(archived issue elspeth-ef9c36d767).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.engine import Connection, RowMapping

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import RoutingMode, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, RunWorkerEvictedError
from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.contracts.identity import LineageFrame, lineage_path_to_json
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef
from elspeth.contracts.scheduler import BarrierEmission, SchedulerEventType, SourceIngestSpec, TokenWorkItem, TokenWorkStatus
from elspeth.core.landscape.database import Tier1Engine
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.payload_fencing import leader_payload_preparation
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction, fenced_member_transaction
from elspeth.core.landscape.scheduler.events import SchedulerEventStore
from elspeth.core.landscape.scheduler.leases import SchedulerLeaseRepository
from elspeth.core.landscape.scheduler.payloads import SchedulerPayloads
from elspeth.core.landscape.scheduler.work_items import (
    insert_work_item_idempotent,
    insert_work_items,
    item_from_mapping,
    prepare_fresh_pending_sink_item,
    ready_work_item_values,
    validate_work_item_references,
)
from elspeth.core.landscape.scheduler.work_items import (
    work_item_id as make_work_item_id,
)
from elspeth.core.landscape.schema import active_worker_fence_clause, pending_sink_bundle_clause, token_work_items_table

if TYPE_CHECKING:
    from elspeth.contracts.audit import Row, Token
    from elspeth.contracts.errors import ExecutionError
    from elspeth.core.landscape.data_flow_repository import DataFlowRepository
    from elspeth.core.landscape.execution.node_payloads import PreparedRoutingEvent
    from elspeth.core.landscape.execution_repository import ExecutionRepository
    from elspeth.core.landscape.scheduler.payloads import PreparedImage


class SchedulerQueueRepository:
    """Persists READY token continuations into the scheduler queue."""

    def __init__(
        self,
        engine: Tier1Engine,
        *,
        events: SchedulerEventStore,
        leases: SchedulerLeaseRepository,
        payloads: SchedulerPayloads | None = None,
    ) -> None:
        self._engine = engine
        self._events = events
        self._leases = leases
        self._payloads = payloads if payloads is not None else SchedulerPayloads()

    def enqueue_ready(
        self,
        *,
        member_token: WorkerMembershipToken,
        token_id: str,
        row_id: str,
        node_id: str | None,
        step_index: int,
        ingest_sequence: int,
        row_payload_json: str,
        attempt: int = 1,
        queue_key: str | None = None,
        barrier_key: str | None = None,
        on_success_sink: str | None = None,
        join_group_id: str | None = None,
        lineage_path: tuple[LineageFrame, ...] = (),
        coalesce_node_id: str | None = None,
        coalesce_name: str | None = None,
        row_union_name: str | None = None,
        collector_name: str | None = None,
    ) -> TokenWorkItem:
        """Persist a READY token continuation.

        Token lineage and coalesce cursor fields are durable resume metadata:
        workers that claim this row later must be able to rebuild the same
        ``TokenInfo`` and ``WorkItem`` without any live in-memory queue state.

        Membership authority is required even on an idempotent replay.
        """
        run_id = member_token.run_id
        work_item_id = make_work_item_id(run_id, token_id, node_id, attempt)
        prepared = self._payloads.for_member(member_token).prepare(
            cursor=(
                ingest_sequence,
                join_group_id,
                lineage_path_to_json(lineage_path),
                coalesce_node_id,
                coalesce_name,
                row_union_name,
                collector_name,
            ),
            run_id=run_id,
            token_id=token_id,
            row_id=row_id,
            node_id=node_id,
            step_index=step_index,
            row_payload_json=row_payload_json,
            attempt=attempt,
            on_success_sink=on_success_sink,
        )
        with fenced_member_transaction(self._engine, member_token=member_token, verb="enqueue_ready") as conn:
            # The row becomes available at Landscape database time (ADR-047):
            # claim_ready admits it against that same clock, so a caller clock
            # — whole seconds behind or microseconds ahead of the database —
            # can neither park the row nor make it claimable early.
            available_at = read_landscape_transaction_time(conn)
            values = ready_work_item_values(
                run_id=run_id,
                token_id=token_id,
                row_id=row_id,
                node_id=node_id,
                step_index=step_index,
                ingest_sequence=ingest_sequence,
                row_payload_json=row_payload_json,
                available_at=available_at,
                attempt=attempt,
                queue_key=queue_key,
                barrier_key=barrier_key,
                on_success_sink=on_success_sink,
                join_group_id=join_group_id,
                lineage_path=lineage_path,
                coalesce_node_id=coalesce_node_id,
                coalesce_name=coalesce_name,
                row_union_name=row_union_name,
                collector_name=collector_name,
            )
            validate_work_item_references(
                conn,
                run_id=run_id,
                token_id=token_id,
                row_id=row_id,
                ingest_sequence=ingest_sequence,
                node_id=node_id,
                coalesce_node_id=coalesce_node_id,
            )
            inserted = insert_work_item_idempotent(conn, values=values, operation="enqueue READY scheduler work")
            row = conn.execute(select(token_work_items_table).where(token_work_items_table.c.work_item_id == work_item_id)).mappings().one()
            image_hash = self._payloads.publish_on(conn, prepared, work_item=row, replay=not inserted)
            if inserted:
                self._events.record(
                    conn,
                    event_type=SchedulerEventType.ENQUEUE,
                    image_hash=image_hash,
                    run_id=run_id,
                    token_id=token_id,
                    work_item_id=work_item_id,
                    node_id=node_id,
                    from_status=None,
                    to_status=TokenWorkStatus.READY,
                    from_lease_owner=None,
                    to_lease_owner=None,
                    from_attempt=None,
                    to_attempt=attempt,
                    recorded_at=available_at,
                )
        return item_from_mapping(row)

    def enqueue_ready_claimed(
        self,
        *,
        member_token: WorkerMembershipToken,
        token_id: str,
        row_id: str,
        node_id: str | None,
        step_index: int,
        ingest_sequence: int,
        row_payload_json: str,
        lease_owner: str,
        lease_seconds: int,
        attempt: int = 1,
        queue_key: str | None = None,
        barrier_key: str | None = None,
        on_success_sink: str | None = None,
        join_group_id: str | None = None,
        lineage_path: tuple[LineageFrame, ...] = (),
        coalesce_node_id: str | None = None,
        coalesce_name: str | None = None,
        row_union_name: str | None = None,
        collector_name: str | None = None,
    ) -> TokenWorkItem:
        """Persist and claim READY work for an active registered worker.

        ``lease_owner`` is also the durable ``run_workers`` identity.  The
        membership fence runs before any payload mutation, then rides the
        claim UPDATE CAS so eviction between the entry check and claim rolls
        back the INSERT and both scheduler events.

        """
        return self._enqueue_ready_claimed(
            member_token=member_token,
            token_id=token_id,
            row_id=row_id,
            node_id=node_id,
            step_index=step_index,
            ingest_sequence=ingest_sequence,
            row_payload_json=row_payload_json,
            lease_owner=lease_owner,
            lease_seconds=lease_seconds,
            attempt=attempt,
            queue_key=queue_key,
            barrier_key=barrier_key,
            on_success_sink=on_success_sink,
            join_group_id=join_group_id,
            lineage_path=lineage_path,
            coalesce_node_id=coalesce_node_id,
            coalesce_name=coalesce_name,
            row_union_name=row_union_name,
            collector_name=collector_name,
        )

    def _enqueue_ready_claimed(
        self,
        *,
        member_token: WorkerMembershipToken,
        token_id: str,
        row_id: str,
        node_id: str | None,
        step_index: int,
        ingest_sequence: int,
        row_payload_json: str,
        lease_owner: str,
        lease_seconds: int,
        attempt: int,
        queue_key: str | None,
        barrier_key: str | None,
        on_success_sink: str | None,
        join_group_id: str | None,
        coalesce_node_id: str | None,
        coalesce_name: str | None,
        row_union_name: str | None = None,
        collector_name: str | None = None,
        lineage_path: tuple[LineageFrame, ...] = (),
    ) -> TokenWorkItem:
        run_id = member_token.run_id
        if lease_owner != member_token.worker_id:
            raise ValueError("enqueue lease owner must match membership token")
        prepared = self._payloads.for_member(member_token).prepare(
            cursor=(
                ingest_sequence,
                join_group_id,
                lineage_path_to_json(lineage_path),
                coalesce_node_id,
                coalesce_name,
                row_union_name,
                collector_name,
            ),
            run_id=run_id,
            token_id=token_id,
            row_id=row_id,
            node_id=node_id,
            step_index=step_index,
            row_payload_json=row_payload_json,
            attempt=attempt,
            on_success_sink=on_success_sink,
        )
        with fenced_member_transaction(self._engine, member_token=member_token, verb="enqueue_ready_claimed") as conn:
            row = self.enqueue_ready_claimed_on(
                conn,
                prepared_scheduler=prepared,
                run_id=run_id,
                token_id=token_id,
                row_id=row_id,
                node_id=node_id,
                step_index=step_index,
                ingest_sequence=ingest_sequence,
                row_payload_json=row_payload_json,
                lease_owner=lease_owner,
                lease_seconds=lease_seconds,
                attempt=attempt,
                queue_key=queue_key,
                barrier_key=barrier_key,
                on_success_sink=on_success_sink,
                join_group_id=join_group_id,
                lineage_path=lineage_path,
                coalesce_node_id=coalesce_node_id,
                coalesce_name=coalesce_name,
                row_union_name=row_union_name,
                collector_name=collector_name,
                worker_id=member_token.worker_id,
            )
        return item_from_mapping(row)

    def enqueue_ready_claimed_on(
        self,
        conn: Connection,
        *,
        prepared_scheduler: PreparedImage | None,
        run_id: str,
        token_id: str,
        row_id: str,
        node_id: str | None,
        step_index: int,
        ingest_sequence: int,
        row_payload_json: str,
        lease_owner: str,
        lease_seconds: int,
        attempt: int = 1,
        queue_key: str | None = None,
        barrier_key: str | None = None,
        on_success_sink: str | None = None,
        join_group_id: str | None = None,
        lineage_path: tuple[LineageFrame, ...] = (),
        coalesce_node_id: str | None = None,
        coalesce_name: str | None = None,
        row_union_name: str | None = None,
        collector_name: str | None = None,
        worker_id: str | None = None,
    ) -> RowMapping:
        """Connection-accepting enqueue-and-claim: composes into the caller's transaction.

        Extracted from :meth:`enqueue_ready_claimed` so the fenced ingest verb
        (:meth:`ingest_row_with_initial_claim`, ADR-030 §C.4 row 9) can
        compose the reference validation + idempotent insert + ENQUEUE/CLAIM
        events onto ONE connection with the rows/tokens inserts.  Standalone
        production callers pass ``worker_id``; the strict membership check is
        then the first database statement in this method and the claim UPDATE
        rechecks membership. ``None`` is reserved for ingest, whose
        leader-epoch CAS is the outer fence.

        A successful claim registers its exact item deadline on ``conn``.
        The outer commit guard refuses an overlong remaining body; this
        helper neither commits nor refreshes the returned lease snapshot.
        """
        work_item_id = make_work_item_id(run_id, token_id, node_id, attempt)
        # Available at the caller transaction's database time (ADR-047); the
        # claim CAS below takes a fresh sample after locking the item.
        available_at = read_landscape_transaction_time(conn)
        values = ready_work_item_values(
            run_id=run_id,
            token_id=token_id,
            row_id=row_id,
            node_id=node_id,
            step_index=step_index,
            ingest_sequence=ingest_sequence,
            row_payload_json=row_payload_json,
            available_at=available_at,
            attempt=attempt,
            queue_key=queue_key,
            barrier_key=barrier_key,
            on_success_sink=on_success_sink,
            join_group_id=join_group_id,
            lineage_path=lineage_path,
            coalesce_node_id=coalesce_node_id,
            coalesce_name=coalesce_name,
            row_union_name=row_union_name,
            collector_name=collector_name,
        )
        if worker_id is not None:
            fence_holds = conn.execute(select(active_worker_fence_clause(worker_id=worker_id, run_id=run_id))).scalar()
            if not fence_holds:
                raise RunWorkerEvictedError(worker_id=worker_id, run_id=run_id)
        validate_work_item_references(
            conn,
            run_id=run_id,
            token_id=token_id,
            row_id=row_id,
            ingest_sequence=ingest_sequence,
            node_id=node_id,
            coalesce_node_id=coalesce_node_id,
        )
        inserted = insert_work_item_idempotent(conn, values=values, operation="enqueue and claim READY scheduler work")
        row = conn.execute(select(token_work_items_table).where(token_work_items_table.c.work_item_id == work_item_id)).mappings().one()
        image_hash = self._payloads.publish_on(conn, prepared_scheduler, work_item=row, replay=not inserted)
        if inserted:
            self._events.record(
                conn,
                event_type=SchedulerEventType.ENQUEUE,
                image_hash=image_hash,
                run_id=run_id,
                token_id=token_id,
                work_item_id=work_item_id,
                node_id=node_id,
                from_status=None,
                to_status=TokenWorkStatus.READY,
                from_lease_owner=None,
                to_lease_owner=None,
                from_attempt=None,
                to_attempt=attempt,
                recorded_at=available_at,
            )
        if row["status"] == TokenWorkStatus.READY.value:
            claimed = self._leases.claim_ready_row(
                conn,
                row=row,
                run_id=run_id,
                lease_owner=lease_owner,
                lease_seconds=lease_seconds,
                strict_membership_fenced=worker_id is not None,
            )
            if claimed is not None:
                row = claimed
        return row

    def ingest_row_with_initial_claim(
        self,
        *,
        coordination_token: CoordinationToken,
        source: SourceIngestSpec,
        data_flow: DataFlowRepository,
        execution: ExecutionRepository,
        node_id: str | None,
        step_index: int,
        row_payload_json: str,
        lease_owner: str,
        lease_seconds: int,
        queue_key: str | None = None,
        barrier_key: str | None = None,
        on_success_sink: str | None = None,
        join_group_id: str | None = None,
        lineage_path: tuple[LineageFrame, ...] = (),
        coalesce_node_id: str | None = None,
        coalesce_name: str | None = None,
        row_union_name: str | None = None,
        collector_name: str | None = None,
    ) -> tuple[Row, Token, TokenWorkItem]:
        """Fenced leader INGEST (ADR-030 §C.4 row 9): one IMMEDIATE transaction.

        Composes (1) the verify-and-extend epoch fence, (2) the ``rows`` +
        ``tokens`` inserts through the owned data-flow repository, (3) the
        source completion state through the owned execution repository,
        and (4) the initial enqueue-and-claim — on ONE connection. A stale
        epoch refuses the WHOLE ingest: the rows insert rolls back with
        everything else, so a deposed leader woken mid-ingest leaves no
        orphan ``rows`` row (crash-walk step 8). The UNIQUE
        ``(run_id, ingest_sequence)`` constraint becomes a true backstop.

        ``coordination_token`` is REQUIRED — this verb has no legacy callers.
        Raises :class:`~elspeth.contracts.errors.RunLeadershipLostError` on a
        fence miss (``fence_refusal`` evented on a fresh connection).

        Ingested work is available immediately, and "immediately" is Landscape
        database time read inside the fenced transaction (ADR-047), not the
        leader's process clock. ``available_at`` is compared against that same
        clock by ``claim_ready``, so a leader whose clock ran fast can no
        longer enqueue work that its own next claim refuses as not-yet-due.
        """
        # Execution's source-recovery component imports scheduler codecs;
        # defer nominal dependency imports until their modules are initialized.
        from elspeth.core.landscape.data_flow_repository import DataFlowRepository
        from elspeth.core.landscape.execution_repository import ExecutionRepository

        if type(source) is not SourceIngestSpec:
            raise TypeError("scheduler ingest requires a SourceIngestSpec")
        if type(data_flow) is not DataFlowRepository:
            raise TypeError("scheduler ingest requires an exact DataFlowRepository")
        if type(execution) is not ExecutionRepository:
            raise TypeError("scheduler ingest requires an exact ExecutionRepository")
        if not isinstance(coordination_token, CoordinationToken):
            raise TypeError("scheduler ingest requires a CoordinationToken")
        if lease_owner != coordination_token.worker_id:
            raise ValueError("ingest lease owner must match coordination token")
        run_id = coordination_token.run_id
        with leader_payload_preparation(self._engine, coordination_token=coordination_token, verb="ingest_row_with_initial_claim"):
            prepared = data_flow.prepare_source_row(coordination_token=coordination_token, source=source)
            prepared_scheduler = self._payloads.prepare(
                cursor=(
                    source.ingest_sequence,
                    join_group_id,
                    lineage_path_to_json(lineage_path),
                    coalesce_node_id,
                    coalesce_name,
                    row_union_name,
                    collector_name,
                ),
                initial=prepared if data_flow.tokens._payload_store is self._payloads.store else None,
                run_id=run_id,
                token_id=source.token_id,
                row_id=source.row_id,
                node_id=node_id,
                step_index=step_index,
                row_payload_json=row_payload_json,
                attempt=1,
                on_success_sink=on_success_sink,
            )
        with fenced_leader_transaction(
            self._engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="ingest_row_with_initial_claim",
        ) as conn:
            row_record, token_record = data_flow.insert_row_with_token_on(conn, coordination_token=coordination_token, prepared=prepared)
            if row_record.row_id != source.row_id or token_record.token_id != source.token_id:
                raise AuditIntegrityError(
                    f"Fenced ingest for run_id={run_id!r} returned row/token identities that differ from its SourceIngestSpec"
                )
            execution.record_completed_node_state_on(
                conn,
                coordination_token=coordination_token,
                token_id=source.token_id,
                node_id=source.source_node_id,
                step_index=0,
                input_data=source.data,
                output_data=source.data,
                duration_ms=0,
            )
            scheduled = self.enqueue_ready_claimed_on(
                conn,
                prepared_scheduler=prepared_scheduler,
                run_id=run_id,
                token_id=source.token_id,
                row_id=source.row_id,
                node_id=node_id,
                step_index=step_index,
                ingest_sequence=source.ingest_sequence,
                row_payload_json=row_payload_json,
                lease_owner=lease_owner,
                lease_seconds=lease_seconds,
                queue_key=queue_key,
                barrier_key=barrier_key,
                on_success_sink=on_success_sink,
                join_group_id=join_group_id,
                lineage_path=lineage_path,
                coalesce_node_id=coalesce_node_id,
                coalesce_name=coalesce_name,
                row_union_name=row_union_name,
                collector_name=collector_name,
            )
        return row_record, token_record, item_from_mapping(scheduled)

    def ingest_quarantine_row_with_pending_sink(
        self,
        *,
        coordination_token: CoordinationToken,
        source: SourceIngestSpec,
        data_flow: DataFlowRepository,
        execution: ExecutionRepository,
        validation_error_id: str | None,
        source_state_id: str,
        failure: ExecutionError,
        divert_event: PreparedRoutingEvent,
        pending_sink: BarrierEmission,
    ) -> tuple[Row, Token, TokenWorkItem]:
        """Fenced leader QUARANTINE INGEST: a rejected source row's whole audit record in ONE transaction.

        The source-quarantine analogue of :meth:`ingest_row_with_initial_claim`.
        One IMMEDIATE, leader-epoch-fenced transaction composes (1) the
        ``rows`` + ``tokens`` inserts and the validation-error link, (2) the
        step-0 FAILED source node_state carrying the bounded quarantine error,
        (3) the DIVERT routing event on the ``__quarantine__`` edge, and (4) the
        durable PENDING_SINK handoff to the quarantine sink — born parked on the
        node_id-NULL terminal lane, owner-attributed to the ingesting leader,
        exactly as an atomic barrier completion parks a generated sink-bound
        output. A crash therefore leaves either none of it or all of it: no
        sink-bound token exists only in memory (QR-1), and resume re-drives the
        parked item through the ordinary pending-sink drain, never through the
        source schema.

        ``divert_event`` is prepared before the transaction (its reason bytes
        are durable first) by ``prepare_routing_event_for_new_state`` for the
        pre-minted ``source_state_id``.
        """
        from elspeth.core.landscape.data_flow_repository import DataFlowRepository
        from elspeth.core.landscape.execution_repository import ExecutionRepository

        if type(source) is not SourceIngestSpec:
            raise TypeError("quarantine ingest requires a SourceIngestSpec")
        if type(data_flow) is not DataFlowRepository:
            raise TypeError("quarantine ingest requires an exact DataFlowRepository")
        if type(execution) is not ExecutionRepository:
            raise TypeError("quarantine ingest requires an exact ExecutionRepository")
        if type(coordination_token) is not CoordinationToken:
            raise TypeError("quarantine ingest requires a CoordinationToken")
        if type(pending_sink) is not BarrierEmission:
            raise TypeError("quarantine ingest requires a BarrierEmission pending-sink image")
        if (
            pending_sink.token_id != source.token_id
            or pending_sink.row_id != source.row_id
            or pending_sink.ingest_sequence != source.ingest_sequence
            or pending_sink.outcome != TerminalOutcome.FAILURE.value
            or pending_sink.path != TerminalPath.QUARANTINED_AT_SOURCE.value
        ):
            raise AuditIntegrityError(
                "Quarantine ingest pending-sink image does not describe this source row's (FAILURE, QUARANTINED_AT_SOURCE) handoff"
            )
        if divert_event.event.state_id != source_state_id:
            raise AuditIntegrityError("Quarantine ingest DIVERT event does not belong to the source state it records")
        if divert_event.event.mode is not RoutingMode.DIVERT or pending_sink.pending_decision != PendingDecisionRef(
            PendingDecisionKind.SOURCE_QUARANTINE, divert_event.event.event_id
        ):
            raise AuditIntegrityError("Quarantine ingest pending decision does not identify the source DIVERT event")
        source_reason_hash = divert_event.event.reason_hash
        if not is_lower_sha256_hex(source_reason_hash):
            raise AuditIntegrityError("Quarantine ingest DIVERT event requires a valid reason hash")
        run_id = coordination_token.run_id
        # Rejected external data may need repr serialization and has no runnable consumers.
        with leader_payload_preparation(
            self._engine, coordination_token=coordination_token, verb="ingest_quarantine_row_with_pending_sink"
        ):
            prepared = data_flow.prepare_source_row(coordination_token=coordination_token, source=source, quarantined=True)
            prepared_scheduler = self._payloads.prepare_emission(run_id=run_id, emission=pending_sink)
        with fenced_leader_transaction(
            self._engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="ingest_quarantine_row_with_pending_sink",
        ) as conn:
            row_record, token_record = data_flow.insert_row_with_token_on(conn, coordination_token=coordination_token, prepared=prepared)
            if row_record.row_id != source.row_id or token_record.token_id != source.token_id:
                raise AuditIntegrityError(
                    f"Quarantine ingest for run_id={run_id!r} returned row/token identities that differ from its SourceIngestSpec"
                )
            if validation_error_id is not None:
                data_flow.errors.link_validation_error_to_row_on(
                    conn,
                    run_id=coordination_token.run_id,
                    error_id=validation_error_id,
                    row_id=row_record.row_id,
                )
            execution.node_states.record_failed_source_quarantine_state_on(
                conn,
                token_id=source.token_id,
                source_node_id=source.source_node_id,
                input_data=source.data,
                error=failure,
                coordination_token=coordination_token,
                state_id=source_state_id,
            )
            execution.node_states.record_routing_event_on(
                divert_event,
                conn=conn,
                run_id=run_id,
                owner="ingest_quarantine_row_with_pending_sink",
            )
            parked = self._park_source_quarantine_on(
                conn,
                run_id=run_id,
                emission=pending_sink,
                source_reason_hash=source_reason_hash,
                parked_lease_owner=coordination_token.worker_id,
            )
            self._payloads.publish_on(conn, prepared_scheduler, work_item=parked)
        return row_record, token_record, item_from_mapping(parked)

    def _park_source_quarantine_on(
        self,
        conn: Connection,
        *,
        run_id: str,
        emission: BarrierEmission,
        source_reason_hash: str,
        parked_lease_owner: str,
    ) -> RowMapping:
        """Insert the born-parked PENDING_SINK handoff of a source-quarantined row, and its event, on ``conn``.

        The same terminal-lane image an atomic barrier completion parks for a
        generated sink-bound output (:func:`prepare_fresh_pending_sink_item`),
        attributed to the ingesting leader. The bundle predicate is checked on
        the written row: a parked item the resume drain could never claim is
        refused inside the ingest transaction.
        """
        values, event = prepare_fresh_pending_sink_item(
            conn,
            run_id=run_id,
            emission=emission,
            context={"reason": "source_quarantine_ingest", "source_reason_hash": source_reason_hash},
            database_now=read_landscape_transaction_time(conn),
            parked_lease_owner=parked_lease_owner,
            refusal_prefix=f"Source-quarantine ingest for run_id={run_id!r}",
        )
        insert_work_items(conn, values=[values], operation="source-quarantine pending-sink handoff")
        self._events.record_many(conn, records=[event])
        work_item_id = values["work_item_id"]
        bundle_complete = conn.execute(
            select(pending_sink_bundle_clause()).where(token_work_items_table.c.work_item_id == work_item_id)
        ).scalar_one()
        if not bundle_complete:
            raise AuditIntegrityError(
                f"Source-quarantine ingest for run_id={run_id!r} token_id={emission.token_id!r} parked an incomplete "
                "durable sink bundle; the resume drain could never claim it."
            )
        return conn.execute(select(token_work_items_table).where(token_work_items_table.c.work_item_id == work_item_id)).mappings().one()
