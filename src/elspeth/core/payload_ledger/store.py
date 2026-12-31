"""Run and worker fences for the payload store."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import partial

from sqlalchemy import ColumnElement, Connection, Select, select

from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import SchedulerLeaseLostError
from elspeth.contracts.payload_identity import (
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadRunMode,
    RunTakenOverError,
    _validate_id,
)
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus
from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.fenced_proofs import proofs_on
from elspeth.core.landscape.journal import defer_journal_delivery
from elspeth.core.landscape.run_coordination_repository import (
    payload_event_id,
    record_coordination_event,
    verify_and_extend_leader_fence,
    verify_membership_fence,
)
from elspeth.core.landscape.run_start_admission import RunStartAdmissionState
from elspeth.core.landscape.schema import (
    SQLITE_SCHEMA_EPOCH,
    PayloadProvisioningState,
    payload_namespaces_table,
    payload_store_identity_table,
    payload_uses_table,
    token_work_items_table,
)
from elspeth.core.landscape.schema import operations_table as operations
from elspeth.core.landscape.schema import run_attributions_table as attributions
from elspeth.core.landscape.schema import run_coordination_events_table as events
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.arbitration import _transaction
from elspeth.core.payload_ledger.binding import PayloadBindingError, recheck_payload_binding
from elspeth.core.payload_ledger.durability import durable_phase
from elspeth.core.payload_ledger.provisioning import require_ready_registration_on
from elspeth.core.payload_ledger.uses import PayloadUse, recorded_on, write_uses_on


def _item_claim(member: WorkerMembershipToken, item: TokenWorkItem) -> ColumnElement[bool]:
    work = token_work_items_table.c
    return (
        (work.run_id == member.run_id)
        & (work.work_item_id == item.work_item_id)
        & (work.attempt == item.attempt)
        & (work.row_id == item.row_id)
        & (work.token_id == item.token_id)
        & (work.lease_owner == member.worker_id)
        & (work.status == TokenWorkStatus.LEASED)
    )


@dataclass(frozen=True, slots=True)
class LedgerStore:
    """One preflight or worker scope, including its exact seat epoch."""

    db: LandscapeDB
    binding: PayloadBinding
    authority: PayloadAuthority
    policy: RunPayloadPolicy
    prepared_permit: RunStartPermitBinding | None = None
    open_operation_id: str | None = None

    def __post_init__(self) -> None:
        if self.policy.continuation_run_id is not None and self.policy.continuation_run_id != self.authority.run_id:
            raise PayloadAuthorityError("Continuation policy belongs to another run")
        if self.prepared_permit is not None and (
            self.authority.token is None
            or type(self.prepared_permit) is not RunStartPermitBinding
            or self.prepared_permit.run_id != self.authority.token.run_id
        ):
            raise PayloadAuthorityError("Prepared payload access requires the matching RUN")
        if self.open_operation_id is not None:
            _validate_id(self.open_operation_id, 64)
            if self.authority.token is None:
                raise PayloadAuthorityError("Operation outputs require an active RUN")

    def _authorize(self, conn: Connection) -> None:
        """Fence before writing. A follower locks its worker and item before the run, never the seat."""
        if conn.engine is not self.db.engine or not self.authority.active_run:
            raise PayloadAuthorityError("Expected this RUN's active writer")
        options = conn.get_execution_options()
        if (
            not conn.in_transaction()
            or WRITE_INTENT_OPTION not in options
            or options[WRITE_INTENT_OPTION] is not True
            or conn.dialect.name not in ("sqlite", "postgresql")
            or not isinstance(self.binding, PayloadBinding)
            or not isinstance(self.binding.store_id, str)
            or re.fullmatch(r"[0-9a-f]{32}", self.binding.store_id) is None
        ):
            raise PayloadBindingError("Expected a payload binding and a write transaction")
        member, item = self.authority.member_token, self.authority.item
        if member is not None:
            verify_membership_fence(conn, member_token=member, verb="payload_acquisition")
            if (
                item is not None
                and conn.scalar(select(token_work_items_table.c.work_item_id).where(_item_claim(member, item)).with_for_update()) is None
            ):
                raise SchedulerLeaseLostError(work_item_id=item.work_item_id, lease_owner=member.worker_id, run_id=member.run_id)
        token = self.authority.token
        if token is not None:
            verify_and_extend_leader_fence(conn, token=token, window_seconds=self.policy.window_seconds, verb="payload_acquisition")
            if self.open_operation_id is not None:
                # Lock the operation after the seat and before the run.
                op = operations.c
                current = conn.scalar(
                    select(op.operation_id)
                    .where(op.operation_id == self.open_operation_id, op.run_id == token.run_id, op.status == "open")
                    .with_for_update()
                )
                if current != self.open_operation_id:
                    raise PayloadAuthorityError("Output acquisition requires the RUN's open operation")
        # BEGIN IMMEDIATE already serializes SQLite writers. Its joined
        # authority read checks the header, namespace and singleton together.
        locked = conn.dialect.name == "postgresql"
        if locked:
            r = runs.c
            owner = self._locked_worker_run().scalar_subquery() if token is not None else self.authority.run_id
            # Writers still exclude each other. Renewing the seat already shares
            # this run's key, and a full update lock would wait for that share.
            if conn.scalar(select(r.run_id).where(r.run_id == owner).with_for_update(key_share=True)) is None:
                raise PayloadAuthorityError("Worker no longer owns this RUN")
            recheck_payload_binding(conn, self.binding)
        if not self._current_on(conn, binding_locked=locked):
            raise self.lost_run_on(conn)

    def lost_run_on(self, conn: Connection) -> PayloadAuthorityError:
        """The error of a worker that no longer owns the run, which tells a member about a new leader."""
        auth = self.authority
        epoch = conn.scalar(select(seats.c.leader_epoch).where(seats.c.run_id == auth.run_id))
        if auth.member_token is not None and auth.seat_epoch is not None and epoch is not None and epoch > auth.seat_epoch:
            return RunTakenOverError()
        return PayloadAuthorityError("Worker no longer owns this RUN")

    def _locked_worker_run(self) -> Select[tuple[str]]:
        # The run lock depends on this result, so PostgreSQL takes the
        # worker lock first even when both locks share one statement.
        w = workers.c
        return (
            select(w.run_id)
            .where(w.run_id == self.authority.run_id, w.worker_id == self.authority.worker_id, w.role == "leader", w.status == "active")
            .correlate(None)
            .with_for_update()
        )

    def _current_on(self, conn: Connection, *, binding_locked: bool = False) -> bool:
        return conn.scalar(self._current_query(conn, binding_locked=binding_locked)) == self.authority.run_id

    def _current_query(self, conn: Connection, *, binding_locked: bool = False) -> Select[tuple[str]]:
        auth = self.authority
        r, seat, worker, permit = runs.c, seats.c, workers.c, permits.c
        live = (
            select(r.run_id)
            .join(seats, seat.run_id == r.run_id)
            .join(workers, worker.run_id == r.run_id)
            .where(
                r.run_id == auth.run_id,
                r.payload_namespace == self.binding.namespace,
                r.payload_mode == PayloadRunMode.RUNNABLE,
                r.payload_admission_hash.is_not(None),
                r.status == RunStatus.RUNNING,
                r.completed_at.is_(None),
                seat.leader_epoch == auth.seat_epoch,
                worker.worker_id == auth.worker_id,
                worker.status == "active",
            )
        )
        if not binding_locked:
            n, identity = payload_namespaces_table.c, payload_store_identity_table.c
            live = (
                live.join(payload_namespaces_table, n.namespace == r.payload_namespace)
                .join(payload_store_identity_table, identity.store_id == n.store_id)
                .where(
                    n.state == PayloadProvisioningState.READY,
                    n.schema_epoch == SQLITE_SCHEMA_EPOCH,
                    n.store_id == self.binding.store_id,
                    n.root_id == self.binding.root_id,
                    identity.singleton_id == 1,
                    ~select(identity.singleton_id).where(identity.singleton_id != 1).exists(),
                )
            )
        a = attributions.c
        attributed = select(a.run_id).where(a.run_id == auth.run_id)
        if self.policy.read_user_id is None:
            live = live.where(~attributed.exists())
        else:
            live = live.where(
                attributed.where(
                    a.initiated_by_user_id == self.policy.read_user_id, a.auth_provider_type == self.policy.read_auth_provider_type
                ).exists()
            )
        leader = (worker.role == "leader") & (seat.leader_worker_id == auth.worker_id)
        if auth.member_token is not None:
            live = live.where((worker.role == "follower") | leader)
            if auth.item is not None:
                live = live.where(select(token_work_items_table.c.work_item_id).where(_item_claim(auth.member_token, auth.item)).exists())
        else:
            live = live.where(leader)
        if self.open_operation_id is not None:
            op = operations.c
            live = live.where(
                select(op.operation_id)
                .where(op.operation_id == self.open_operation_id, op.run_id == auth.run_id, op.status == "open")
                .exists()
            )
        prepared = select(permit.run_id).where(permit.run_id == auth.run_id, permit.state == RunStartAdmissionState.PREPARED)
        if self.prepared_permit is None:
            live = live.where(~prepared.exists())
        else:
            expected = self.prepared_permit
            live = live.where(
                prepared.where(
                    permit.permit_id == expected.permit_id,
                    permit.permit_epoch == expected.permit_epoch,
                    permit.subject_hash == expected.subject_hash,
                ).exists()
            )
        if not binding_locked and auth.token is not None and proofs_on(conn) is not None:
            # The owner already fenced the seat. Lock membership before
            # sharing the header and registration across composed writes.
            if conn.dialect.name == "postgresql":
                live = live.where(r.run_id == self._locked_worker_run().scalar_subquery())
            live = live.with_for_update(read=True, of=(runs, payload_namespaces_table))
        return live

    def plugin_registration_on(self, conn: Connection, key: str, *, declared: bool) -> tuple[bool, bool]:
        """Check current authority, registration and this reader's membership in one snapshot."""
        u = payload_uses_table.c
        content = select(u.digest).where(
            u.namespace == self.binding.namespace, u.owner_kind == "RUN", u.purpose == "CONTENT", u.digest == key
        )
        own = content.where(u.owner_id == self.authority.run_id)
        if not declared:
            own = own.where(u.site == "")
        row = conn.execute(self._current_query(conn).add_columns(content.exists(), own.exists())).one_or_none()
        if row is None:
            raise self.lost_run_on(conn)
        return row[1], row[2]

    def register(self, facts: Collection[PayloadUse]) -> None:
        def save(conn: Connection) -> None:
            if any(
                (use.namespace, use.owner_kind, use.owner_id) != (self.binding.namespace, "RUN", self.authority.run_id) for use in facts
            ):
                raise PayloadAuthorityError("Unexpected payload owner")
            write_uses_on(conn, facts)

        def confirmed(conn: Connection, _done: None) -> bool:
            require_ready_registration_on(conn, self.binding)
            return recorded_on(conn, facts) == set(facts)

        self.settle(save, confirmed, members=len(facts))

    def record_file_failure(self, key: str, kind: str, step: str | None) -> None:
        auth, event_type = self.authority, f"payload_{kind}"
        query = select(events.c.event_id).where(events.c.event_id == payload_event_id(auth.run_id, event_type, key))
        context = {"digest": key, "kind": kind}
        if step is not None:
            context["step"] = step
        if auth.item is not None:
            context["work_item_id"] = auth.item.work_item_id

        def save(conn: Connection) -> None:
            if conn.scalar(query) is None:
                record_coordination_event(
                    conn,
                    run_id=auth.run_id,
                    event_type=event_type,
                    worker_id=auth.worker_id,
                    leader_epoch=auth.token.leader_epoch if auth.token is not None else None,
                    recorded_at=read_landscape_decision_time(conn),
                    context=context,
                )

        def confirmed(conn: Connection, _done: None) -> bool:
            return conn.scalar(query) is not None

        self.settle(save, confirmed)

    def settle[T](self, save: Callable[[Connection], T], confirmed: Callable[[Connection, T], bool], *, members: int = 0) -> None:
        """Commit one independent decision, fencing every attempt before its first write."""
        deadline = self.policy.deadline(members=members)

        def fenced(conn: Connection) -> T:
            self._authorize(conn)
            return save(conn)

        with defer_journal_delivery(self.db.engine):
            durable_phase(
                self.db,
                deadline,
                transaction=partial(_transaction, self.db, self.policy.limits, deadline),
                body=fenced,
                confirm=confirmed,
            )
