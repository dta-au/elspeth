"""Fenced payload evidence for routing decisions and typed fetch completions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from elspeth.contracts import NodeType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_dependencies import DependencyKind, DependencyManifest
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.payload_store import EphemeralPayloadStore
from elspeth.core.payload_ledger.member import for_claim, for_member
from elspeth.core.payload_ledger.row_references import Uses, prepare_uses, settle_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import site_prefix, site_uses

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection

    from elspeth.contracts import RoutingEvent
    from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.scheduler import TokenWorkItem
    from elspeth.core.landscape.database import LandscapeDB


def node_writer(
    db: LandscapeDB,
    store: PayloadStore | None,
    *,
    run_id: str,
    mode: str,
    member_token: WorkerMembershipToken | None = None,
    work_item: TokenWorkItem | None = None,
    coordination_token: CoordinationToken | None = None,
) -> RunPayloadStore | None:
    """Choose the exact worker scope before acquiring any payload bytes."""
    if member_token is not None and member_token.run_id != run_id:
        raise AuditIntegrityError("Cannot prepare node evidence for a foreign run")
    if mode == PayloadRunMode.AUDIT_ONLY and (store is None or isinstance(store, EphemeralPayloadStore)):
        return None
    if mode != PayloadRunMode.RUNNABLE or not isinstance(store, RunPayloadStore) or store.db is not db or store.run_id != run_id:
        raise AuditIntegrityError("Node evidence requires the registered RUN payload store")
    if member_token is None:
        if coordination_token is None or store.authority.token != coordination_token:
            raise AuditIntegrityError("Composed node evidence requires the leader payload store")
        return store
    if work_item is not None:
        return for_claim(store, member_token=member_token, work_item=work_item)
    return for_member(store, member_token=member_token)


def hold_routing_reason(store: RunPayloadStore, event: RoutingEvent) -> None:
    """Hold a recorded decision's reason before a later step or a resumed leader reads it."""
    if event.reason_ref is None or event.reason_ref != event.reason_hash:
        raise AuditIntegrityError("Routing event has no exact durable reason")
    key = site_prefix(run_id=store.run_id, table="routing_events", durable_key=event.event_id)
    facts = site_uses(
        namespace=store.binding.namespace,
        run_id=store.run_id,
        prefix=key,
        direct=(("reason_ref", event.reason_ref),),
        manifest=DependencyManifest(),
    )
    with store.db.read_only_connection() as conn:
        store.require_read_authority_on(conn)
        settle_on(conn, store, {key: facts}, prior=True)


@dataclass(frozen=True, slots=True)
class RoutingPayload:
    """One verified reason is shared across a whole decision, including a fork."""

    store: RunPayloadStore
    node_id: str
    ref: str
    supplied: Uses

    @classmethod
    def acquire(cls, store: RunPayloadStore, *, node_id: str, ref: str, reason: bytes, supplied_ref: bool) -> RoutingPayload:
        DependencyManifest.routing(ref, node_id=node_id, reason_bytes=reason)
        return cls(store, node_id, ref, store.verify((ref,), content=None if supplied_ref else {ref: reason}))

    def publish_on(self, conn: Connection, event: RoutingEvent, *, prior: bool) -> None:
        """Bind the durable event ID, which may differ from a retry's default."""
        if event.reason_ref != self.ref or event.reason_hash != self.ref:
            raise AuditIntegrityError("Routing event differs from its prepared reason")
        prefix = site_prefix(run_id=self.store.run_id, table="routing_events", durable_key=event.event_id)
        facts = site_uses(
            namespace=self.store.binding.namespace,
            run_id=self.store.run_id,
            prefix=prefix,
            direct=(("reason_ref", self.ref),),
            manifest=DependencyManifest(),
        )
        settle_on(conn, self.store, {prefix: facts + self.supplied}, prior=prior)


@dataclass(frozen=True, slots=True)
class PreparedRoutingEvent:
    event: RoutingEvent
    payload: RoutingPayload | None


def check_route(
    event: RoutingEvent,
    payload: RoutingPayload | None,
    *,
    run_id: str,
    mode: str,
    node_id: str,
) -> None:
    if event.reason_hash is None:
        if event.reason_ref is not None or payload is not None:
            raise AuditIntegrityError("Unexpected payload on a routing event without a reason")
        return
    if mode == PayloadRunMode.AUDIT_ONLY and payload is None:
        return
    if (
        mode != PayloadRunMode.RUNNABLE
        or payload is None
        or payload.store.run_id != run_id
        or payload.node_id != node_id
        or event.reason_ref != event.reason_hash
    ):
        raise AuditIntegrityError("Routing decision lacks its exact prepared reason")


@dataclass(frozen=True, slots=True)
class FetchPublication:
    """An exact, typed projection of the completion metadata destined for one state."""

    node_id: str
    plugin_name: str
    reason_json: str
    store: RunPayloadStore
    prefix: str
    uses: Uses

    @classmethod
    def prepare(
        cls, writer: RunPayloadStore, *, state_id: str, node_id: str, plugin_name: str, reason_json: str | None
    ) -> FetchPublication:
        plan = writer.dependencies
        if plan is None:
            raise AuditIntegrityError("Fetch completion requires a compiled payload dependency plan")
        manifest = plan.fetch_dependencies_from_json(node_id, reason_json).require_runnable()
        expected = DependencyKind.FETCH if plugin_name == "blob_fetch" else DependencyKind.PROCESSED
        if reason_json is None or len(manifest.entries) != 1 or manifest.entries[0].kind is not expected:
            raise AuditIntegrityError("Fetch dependency plan differs from the registered producer")
        key = site_prefix(run_id=writer.run_id, table="node_states", durable_key=state_id)
        return cls(node_id, plugin_name, reason_json, writer, key, prepare_uses(writer, key, manifest=manifest))


FETCH_PLUGINS = ("blob_fetch", "web_scrape")


def is_fetch_owner(mode: str, node_type: str, plugin_name: str) -> bool:
    """Audit-only rows have no RUN evidence. Lookalike metadata never declares a dependency."""
    return mode != PayloadRunMode.AUDIT_ONLY and node_type == NodeType.TRANSFORM and plugin_name in FETCH_PLUGINS


def publish_fetch_on(
    conn: Connection,
    prepared: FetchPublication | None,
    *,
    mode: str,
    run_id: str,
    state_id: str,
    node_id: str,
    node_type: str,
    plugin_name: str,
    reason_json: str | None,
) -> None:
    """Check against the persisted state and producer, never just the caller's JSON."""
    if not is_fetch_owner(mode, node_type, plugin_name):
        if prepared is not None:
            raise AuditIntegrityError("Unexpected fetch publication for node completion")
        return
    if (
        mode != PayloadRunMode.RUNNABLE
        or prepared is None
        or prepared.node_id != node_id
        or prepared.plugin_name != plugin_name
        or prepared.reason_json != reason_json
        or prepared.prefix != site_prefix(run_id=run_id, table="node_states", durable_key=state_id)
    ):
        raise AuditIntegrityError("Node completion lacks its exact prepared fetch evidence")
    plan = prepared.store.dependencies
    if plan is None:
        raise AuditIntegrityError("Missing fetch producer plan")
    manifest = plan.fetch_dependencies_from_json(node_id, reason_json).require_runnable()
    expected = site_uses(namespace=prepared.store.binding.namespace, run_id=run_id, prefix=prepared.prefix, direct=(), manifest=manifest)
    if len(expected) != 1 or tuple(use for use in prepared.uses if use.site) != expected:
        raise AuditIntegrityError("Fetch metadata differs from its prepared sites")
    settle_on(conn, prepared.store, {prepared.prefix: prepared.uses}, prior=False)
