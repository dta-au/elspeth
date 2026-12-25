"""Prepare scheduler dependencies outside the writer and publish on its fenced connection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import TYPE_CHECKING

from sqlalchemy import Connection, RowMapping, or_, select

from elspeth.contracts.errors import AuditIntegrityError, SchedulerLeaseLostError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_dependencies import DependencyManifest
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.payload_store import EphemeralPayloadStore
from elspeth.contracts.scheduler import BarrierEmission, TokenWorkStatus
from elspeth.core.index_use import checked_only
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.scheduler.ended_leases import held_by_departed_clause, read_departed_holders
from elspeth.core.landscape.scheduler.payload_codec import deserialize_row_payload, scrubbed_row_payload_json
from elspeth.core.landscape.scheduler.work_items import item_from_mapping, work_item_id
from elspeth.core.landscape.schema import payload_publications_table, runs_table, token_work_items_table, undecided_failed_work_clause
from elspeth.core.payload_ledger.member import for_claim, for_member
from elspeth.core.payload_ledger.publication import PayloadPublicationDiscrepancy, PublicationReceipt, require_prior_publication_on
from elspeth.core.payload_ledger.row_references import RowReferences, require_dependency_roles_on
from elspeth.core.payload_ledger.runtime import RunPayloadPublication, RunPayloadStore

if TYPE_CHECKING:
    from elspeth.contracts.coordination import WorkerMembershipToken
    from elspeth.contracts.payload_store import PayloadStore


@dataclass(frozen=True, slots=True)
class _Envelope:
    """One version of an item. Leasing changes ownership, not the payload."""

    run_id: str
    token_id: str
    row_id: str
    node_id: str | None
    step_index: int
    row_payload_json: str
    attempt: int
    on_success_sink: str | None
    pending_sink_name: str | None = None
    held_queue: str | None = None
    held_barrier: str | None = None

    @classmethod
    def from_row(cls, row: RowMapping) -> _Envelope:
        blocked = row["status"] == TokenWorkStatus.BLOCKED.value
        image = cls(
            row["run_id"],
            row["token_id"],
            row["row_id"],
            row["node_id"],
            row["step_index"],
            row["row_payload_json"],
            row["attempt"],
            row["on_success_sink"],
            row["pending_sink_name"],
            row["queue_key"] if blocked else None,
            row["barrier_key"] if blocked else None,
        )
        if image.item_id != row["work_item_id"]:
            raise AuditIntegrityError("Scheduler payload belongs to a different work item")
        return image

    @classmethod
    def from_emission(cls, run_id: str, emission: BarrierEmission) -> _Envelope:
        if emission.row_id is None or emission.step_index is None:
            raise AuditIntegrityError("Scheduler payload emission requires a complete resume cursor")
        return cls(
            run_id,
            emission.token_id,
            emission.row_id,
            emission.node_id,
            emission.step_index,
            emission.row_payload_json,
            emission.attempt,
            emission.on_success_sink,
            emission.sink_name,
        )

    @property
    def item_id(self) -> str:
        return work_item_id(self.run_id, self.token_id, self.node_id, self.attempt)

    @property
    def operation_id(self) -> str:
        if self.pending_sink_name is not None:
            phase = TokenWorkStatus.PENDING_SINK
        elif self.held_queue is not None or self.held_barrier is not None:
            phase = TokenWorkStatus.BLOCKED
        else:
            phase = TokenWorkStatus.READY
        return f"token_work_items:{self.item_id}:{phase.value}"

    @property
    def publication_id(self) -> str:
        return stable_hash(
            (
                self.operation_id,
                self.run_id,
                self.token_id,
                self.row_id,
                self.node_id,
                self.step_index,
                self.attempt,
                self.on_success_sink,
                self.pending_sink_name,
                self.held_queue,
                self.held_barrier,
                sha256(self.row_payload_json.encode("utf-8")).hexdigest(),
            )
        )

    def manifest(self, store: RunPayloadStore) -> DependencyManifest:
        plan = store.dependencies
        if store.run_id != self.run_id or plan is None:
            raise AuditIntegrityError("Scheduler payload requires the current RUN's dependency plan")
        row = deserialize_row_payload(self.row_payload_json)
        if self.pending_sink_name is not None:
            # The parked cursor resumes directly at the sink, never the original transform.
            return DependencyManifest()
        if self.held_barrier is not None:
            return plan.classify(row, node_id=plan.barrier_node_id(self.held_barrier))
        if self.node_id is not None:
            return plan.classify(row, node_id=self.node_id)
        return DependencyManifest()

    def prepare(self, store: RunPayloadStore, *, settled: bool = False) -> RunPayloadPublication:
        """``settled`` marks an envelope whose references were decided when it was published."""
        return RowReferences(store, row_id=self.row_id, settled=settled).prepare(
            self.manifest(store),
            operation_id=self.operation_id,
            publication_id=self.publication_id,
            owner_table="token_work_items",
            owner_key=self.item_id,
            refused=lambda: (self.item_id, sha256(self.row_payload_json.encode("utf-8")).hexdigest()),
        )

    def check(self, conn: Connection, receipt: PublicationReceipt, store: RunPayloadStore) -> None:
        """Compare the persisted row's own projection, without acquiring inside the fence."""
        if (
            receipt.owner_table != token_work_items_table.name
            or receipt.owner_key != self.item_id
            or receipt.holder.holder_id != self.run_id
            or receipt.operation_id != self.operation_id
            or receipt.publication_id != self.publication_id
            or not require_dependency_roles_on(
                conn, store, row_id=self.row_id, manifest=self.manifest(store), published=receipt.associations
            )
        ):
            raise AuditIntegrityError("Prepared scheduler payload differs from the persisted work item")


@dataclass(frozen=True, slots=True)
class PreparedRotation:
    prior: RunPayloadPublication
    ready: RunPayloadPublication


@dataclass(frozen=True, slots=True)
class SchedulerPayloads:
    """The scheduler shares one run store and dependency plan with the recorder."""

    store: PayloadStore | None = None

    def for_member(self, member_token: WorkerMembershipToken) -> SchedulerPayloads:
        if not isinstance(self.store, RunPayloadStore):
            return self
        return SchedulerPayloads(for_member(self.store, member_token=member_token))

    def prepare(
        self,
        *,
        run_id: str,
        token_id: str,
        row_id: str,
        node_id: str | None,
        step_index: int,
        row_payload_json: str,
        attempt: int,
        on_success_sink: str | None,
    ) -> RunPayloadPublication | None:
        if not isinstance(self.store, RunPayloadStore):
            return None
        image = _Envelope(run_id, token_id, row_id, node_id, step_index, row_payload_json, attempt, on_success_sink)
        return image.prepare(self.store)

    def prepare_emission(self, *, run_id: str, emission: BarrierEmission) -> RunPayloadPublication | None:
        if not isinstance(self.store, RunPayloadStore):
            return None
        return _Envelope.from_emission(run_id, emission).prepare(self.store)

    def prepare_claim(
        self,
        *,
        member_token: WorkerMembershipToken,
        item_id: str,
        row_payload_json: str | None,
        sink_name: str | None,
        queue_key: str | None,
        barrier_key: str | None,
    ) -> tuple[SchedulerPayloads, RunPayloadPublication | None]:
        """Scope new envelopes to the live claim. Its final CAS remains with the caller."""
        if not isinstance(self.store, RunPayloadStore):
            return self, None
        items = token_work_items_table.c
        with self.store.db.read_only_connection() as conn:
            prior = (
                conn.execute(select(token_work_items_table).where(items.work_item_id == item_id, items.run_id == member_token.run_id))
                .mappings()
                .one_or_none()
            )
        if prior is None:
            # The disposition owner verifies the recovery event after the
            # failed preparation or writer has left its transaction.
            raise SchedulerLeaseLostError(work_item_id=item_id, lease_owner=member_token.worker_id, run_id=member_token.run_id)
        claimed = for_claim(self.store, member_token=member_token, work_item=item_from_mapping(prior))
        scoped = SchedulerPayloads(claimed)
        if row_payload_json is None:
            return scoped, None
        image = replace(
            _Envelope.from_row(prior),
            row_payload_json=row_payload_json,
            pending_sink_name=sink_name,
            held_queue=queue_key,
            held_barrier=barrier_key,
        )
        return scoped, image.prepare(claimed)

    def prepare_barrier(
        self, *, run_id: str, barrier_key: str, ready: Sequence[BarrierEmission], pending: Sequence[BarrierEmission]
    ) -> dict[str, RunPayloadPublication]:
        """Passthrough retains the held item ID. Generated rows start at their own cursor."""
        if not isinstance(self.store, RunPayloadStore):
            return {}
        held: dict[str, RowMapping] = {}
        items = token_work_items_table.c
        if pending:
            with self.store.db.read_only_connection() as conn:
                for chunk in bind_budget_chunks(tuple(e.token_id for e in pending)):
                    for row in conn.execute(
                        select(items.token_id, items.row_id, items.node_id, items.step_index, items.attempt, items.on_success_sink).where(
                            items.run_id == run_id,
                            items.status == TokenWorkStatus.BLOCKED.value,
                            items.barrier_key == barrier_key,
                            items.token_id.in_(chunk),
                        )
                    ).mappings():
                        held[row["token_id"]] = row
        prepared: dict[str, RunPayloadPublication] = {}
        for emission in (*ready, *pending):
            if emission.sink_name is not None and emission.token_id in held:
                # Passthrough replaces the held bytes. Fetch only the cursor above.
                cursor = held[emission.token_id]
                image = _Envelope(
                    run_id,
                    emission.token_id,
                    cursor["row_id"],
                    cursor["node_id"],
                    cursor["step_index"],
                    emission.row_payload_json,
                    cursor["attempt"],
                    cursor["on_success_sink"],
                    emission.sink_name,
                )
            else:
                image = _Envelope.from_emission(run_id, emission)
            proof = image.prepare(self.store)
            prepared[proof.receipt.owner_key] = proof
        return prepared

    def publish_batch_on(
        self, conn: Connection, *, run_id: str, item_ids: Sequence[str], prepared: Mapping[str, RunPayloadPublication]
    ) -> None:
        """Read back each actual output of a checked batch before making it runnable."""
        if not item_ids:
            return
        if not isinstance(self.store, RunPayloadStore):
            self._require_payload_free_on(conn, run_id)
            return
        if len(prepared) != len(item_ids) or set(prepared) != set(item_ids):
            raise AuditIntegrityError("Prepared scheduler payload set differs from the written work items")
        items = token_work_items_table.c
        for chunk in bind_budget_chunks(tuple(item_ids)):
            rows = (
                conn.execute(select(token_work_items_table).where(checked_only(items.run_id == run_id), items.work_item_id.in_(chunk)))
                .mappings()
                .all()
            )
            if len(rows) != len(chunk):
                raise AuditIntegrityError("Missing scheduler work item after publication")
            for row in rows:
                self.publish_on(conn, prepared[row["work_item_id"]], work_item=row)

    def existing_on(self, conn: Connection, rows: Sequence[RowMapping]) -> tuple[_Envelope, ...]:
        """Check the exact bytes before interpreting or acquiring a saved cursor's dependencies.

        Discovery grants no authority. The caller must still match the full
        declaration and the fresh seals before using the row.
        """
        if not rows:
            return ()
        if not isinstance(self.store, RunPayloadStore):
            self._require_payload_free_on(conn, rows[0]["run_id"])
            return ()
        holder = self.store.authority.holder
        pub = payload_publications_table.c
        images = tuple(_Envelope.from_row(row) for row in rows)
        for chunk in bind_budget_chunks(images):
            expected = {image.publication_id: (image.item_id, image.operation_id) for image in chunk}
            found = conn.execute(
                select(pub.publication_id, pub.owner_key, pub.operation_id).where(
                    pub.namespace == self.store.binding.namespace,
                    pub.kind == holder.kind,
                    pub.holder_id == holder.holder_id,
                    pub.generation == holder.generation,
                    pub.owner_table == token_work_items_table.name,
                    pub.publication_id.in_(tuple(expected)),
                )
            )
            if {row.publication_id: (row.owner_key, row.operation_id) for row in found} != expected:
                raise PayloadPublicationDiscrepancy("Scheduler cursor differs from its prior publication")
        return images

    def prepare_hold(self, *, run_id: str, item_id: str, token_id: str, barrier_key: str) -> RunPayloadPublication | None:
        if not isinstance(self.store, RunPayloadStore):
            return None
        items = token_work_items_table.c
        with self.store.db.read_only_connection() as conn:
            row = (
                conn.execute(
                    select(token_work_items_table).where(
                        items.run_id == run_id,
                        items.work_item_id == item_id,
                        items.token_id == token_id,
                        items.barrier_key == barrier_key,
                        items.status == TokenWorkStatus.BLOCKED.value,
                        items.barrier_adopted_epoch.is_(None),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            (image,) = self.existing_on(conn, (row,))
        return image.prepare(self.store, settled=True)

    def verify_holds(self, images: Sequence[_Envelope]) -> None:
        """Reacquire under the new seat before restoring a barrier, without rewriting its history."""
        if not isinstance(self.store, RunPayloadStore) or not images:
            return
        proofs = [image.prepare(self.store, settled=True) for image in images]
        with self.store.db.read_only_connection() as conn:
            self.store.require_read_authority_on(conn)
            for proof in proofs:
                require_prior_publication_on(conn, proof.receipt)

    def prepare_rotations(
        self,
        *,
        run_id: str,
        expired_peer_of: str | None = None,
    ) -> dict[str, PreparedRotation] | None:
        """Discover candidates only. Eligibility and the actual image are rechecked under the leader fence."""
        if not isinstance(self.store, RunPayloadStore):
            return None
        items = token_work_items_table.c
        with self.store.db.read_only_connection() as conn:
            query = select(token_work_items_table).where(items.run_id == run_id)
            if expired_peer_of is None:
                query = query.where(undecided_failed_work_clause())
            else:
                query = query.where(
                    items.status == TokenWorkStatus.LEASED.value,
                    items.pending_sink_name.is_(None),
                    items.lease_owner.is_distinct_from(expired_peer_of),
                    or_(
                        items.lease_expires_at < read_landscape_decision_time(conn),
                        held_by_departed_clause(read_departed_holders(conn, run_id=run_id)),
                    ),
                )
            rows = conn.execute(query).mappings().all()
            if expired_peer_of is None and any(row["row_payload_json"] == scrubbed_row_payload_json(row["work_item_id"]) for row in rows):
                # The locked sweep reports the exact purged rows before re-drive.
                return {}
            candidates = self.existing_on(conn, rows)
        rotations = {}
        for image in candidates:
            rotations[image.item_id] = PreparedRotation(
                image.prepare(self.store, settled=True), replace(image, attempt=image.attempt + 1).prepare(self.store, settled=True)
            )
        return rotations

    def publish_rotations_on(
        self,
        conn: Connection,
        *,
        run_id: str,
        rows: Sequence[RowMapping],
        next_ids: Mapping[str, str],
        prepared: Mapping[str, PreparedRotation] | None,
    ) -> None:
        prior_ids = [row["work_item_id"] for row in rows if next_ids[row["work_item_id"]] != row["work_item_id"]]
        if not prior_ids:
            return
        if prepared is None:
            self._require_payload_free_on(conn, run_id)
            return
        outputs: dict[str, RunPayloadPublication] = {}
        for row in rows:
            prior_id = row["work_item_id"]
            if prior_id == next_ids[prior_id]:
                continue  # A pending-sink lease retains both its identity and its payload.
            if prior_id not in prepared:
                raise AuditIntegrityError("Missing prepared rotation for a scheduler work item")
            rotation = prepared[prior_id]
            self.publish_on(conn, rotation.prior, work_item=row, replay=True)
            outputs[rotation.ready.receipt.owner_key] = rotation.ready
        self.publish_batch_on(conn, run_id=run_id, item_ids=[next_ids[item_id] for item_id in prior_ids], prepared=outputs)

    def _require_payload_free_on(self, conn: Connection, run_id: str) -> None:
        mode = conn.execute(select(runs_table.c.payload_mode).where(runs_table.c.run_id == run_id)).scalar_one()
        if mode == PayloadRunMode.RUNNABLE:
            raise AuditIntegrityError("A RUNNABLE scheduler item requires a bound payload publication")
        if mode is None and self.store is None:
            # Unmanaged scheduler state carries neither an admission nor a payload store.
            return
        if mode != PayloadRunMode.AUDIT_ONLY or (self.store is not None and not isinstance(self.store, EphemeralPayloadStore)):
            raise AuditIntegrityError("Scheduler payload store does not match the authorized run mode")

    def check_on(self, conn: Connection, prepared: RunPayloadPublication | None, *, work_item: RowMapping) -> None:
        if prepared is None:
            self._require_payload_free_on(conn, work_item["run_id"])
            return
        if not isinstance(self.store, RunPayloadStore):
            raise AuditIntegrityError("A prepared scheduler payload requires a bound RUN")
        _Envelope.from_row(work_item).check(conn, prepared.receipt, self.store)

    def publish_on(self, conn: Connection, prepared: RunPayloadPublication | None, *, work_item: RowMapping, replay: bool = False) -> None:
        self.check_on(conn, prepared, work_item=work_item)
        if prepared is None:
            return
        if replay:
            prepared.require_prior_on(conn)
        else:
            prepared.publish_on(conn)
