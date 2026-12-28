"""Prepare operation payloads outside the writer, then publish on the owner's connection."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from sqlalchemy import Connection, Row, select

from elspeth.contracts import Determinism, Operation, OperationType
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json_loads
from elspeth.contracts.payload_dependencies import DependencyManifest
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.payload_store import EphemeralPayloadStore, PayloadStore
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.reproducibility import _validate_node_determinism_values
from elspeth.core.landscape.schema import nodes_table, operations_table, runs_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.row_references import Uses, prepare_uses, require_direct_on, settle_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import recorded_on, site_prefix, site_uses

SOURCE_SNAPSHOT_VERSION = 3


def _source_output_child(content: bytes, expected_hash: str | None) -> str | None:
    """Classify the submitted bytes. Ordinary outputs have neither snapshot field."""
    try:
        metadata = canonical_json_loads(content)
    except (ValueError, UnicodeDecodeError) as exc:
        raise AuditIntegrityError("Source snapshot metadata is invalid") from exc
    if type(metadata) is not dict:
        raise AuditIntegrityError("Source snapshot metadata has an invalid shape")
    if "source_snapshot_ref" not in metadata and "source_snapshot_version" not in metadata:
        return None
    if set(metadata) != {"source_snapshot_ref", "source_snapshot_version"}:
        raise AuditIntegrityError("Source snapshot metadata has an invalid shape")
    version = metadata["source_snapshot_version"]
    child = metadata["source_snapshot_ref"]
    if type(version) is not int or version != SOURCE_SNAPSHOT_VERSION or type(child) is not str or not re.fullmatch(r"[0-9a-f]{64}", child):
        raise AuditIntegrityError("Source snapshot metadata has an invalid version or reference")
    if stable_hash(metadata) != expected_hash:
        raise AuditIntegrityError("Source snapshot metadata differs from the completed operation")
    return child


def source_snapshot_ref(content: bytes, *, expected_hash: str | None) -> str:
    """Read the single required child from bounded, authenticated snapshot metadata."""
    child = _source_output_child(content, expected_hash)
    if child is None:
        raise AuditIntegrityError("Source snapshot metadata has an invalid shape")
    return child


def _owner_on(conn: Connection, run_id: str, node_id: str) -> tuple[PayloadRunMode, Determinism, str]:
    row = conn.execute(
        select(runs_table.c.payload_mode, nodes_table.c.determinism, nodes_table.c.plugin_name)
        .join_from(runs_table, nodes_table, runs_table.c.run_id == nodes_table.c.run_id)
        .where(runs_table.c.run_id == run_id, nodes_table.c.node_id == node_id)
    ).one_or_none()
    if row is None or row.payload_mode not in (PayloadRunMode.RUNNABLE, PayloadRunMode.AUDIT_ONLY):
        raise AuditIntegrityError("Operation has no active payload owner for its run and node")
    determinism = _validate_node_determinism_values([row.determinism], run_id=run_id)[0]
    return PayloadRunMode(row.payload_mode), determinism, row.plugin_name


@dataclass(frozen=True, slots=True)
class OperationPayload:
    """One prepared input or output, with its grade basis and exact publication."""

    ref: str | None
    digest: str | None
    mode: PayloadRunMode
    determinism: Determinism
    plugin_name: str
    store: RunPayloadStore | None
    prefix: str
    uses: Uses
    prior: Uses

    def _record_on(self, conn: Connection, operation: Operation) -> Row[Any] | None:
        """Match the entire operation and the grade basis in the same read."""
        return conn.execute(
            select(operations_table)
            .filter_by(**operation.to_dict())
            .join_from(operations_table, runs_table, operations_table.c.run_id == runs_table.c.run_id)
            .join_from(
                operations_table,
                nodes_table,
                (operations_table.c.run_id == nodes_table.c.run_id) & (operations_table.c.node_id == nodes_table.c.node_id),
            )
            .where(
                runs_table.c.payload_mode == self.mode.value,
                nodes_table.c.determinism == self.determinism.value,
                nodes_table.c.plugin_name == self.plugin_name,
            )
        ).one_or_none()

    def publish_on(self, conn: Connection, operation: Operation) -> Row[Any]:
        row = self._record_on(conn, operation)
        if row is None:
            raise AuditIntegrityError("Operation row differs from its prepared payload or ownership")
        if self.store is not None:
            settle_on(conn, self.store, {self.prefix: self.prior}, prior=True)
            settle_on(conn, self.store, {self.prefix: self.prior + self.uses}, prior=False)
        return row

    def matches_on(self, conn: Connection, operation: Operation) -> bool:
        if self._record_on(conn, operation) is None:
            return False
        if self.store is None:
            return True
        settle_on(conn, self.store, {self.prefix: self.prior + self.uses}, prior=True)
        return recorded_on(conn, self.uses) == set(self.uses)


def hold_operation_input(store: RunPayloadStore, *, operation_id: str, ref: str) -> None:
    """Check the original operation's input before hydration."""
    prefix = site_prefix(run_id=store.run_id, table="operations", durable_key=operation_id)
    with store.db.read_only_connection() as conn:
        require_direct_on(conn, store, prefix, "input_data_ref", ref)


def _require_non_snapshot(store: RunPayloadStore, input_ref: str) -> None:
    """An ordinary source output needs its authenticated classification input."""
    content = store.retrieve_bounded(input_ref, max_bytes=1024)
    if content is None:
        raise AuditIntegrityError("Source snapshot input exceeds the classification bound")
    try:
        data = canonical_json_loads(content)
    except (ValueError, UnicodeDecodeError) as exc:
        raise AuditIntegrityError("Source snapshot input is malformed") from exc
    if type(data) is not dict or stable_hash(data) != input_ref:
        raise AuditIntegrityError("Source snapshot input differs from its operation")
    if "snapshot_for_resume" in data and data["snapshot_for_resume"] is not False:
        raise AuditIntegrityError("Source snapshot input requires valid snapshot metadata")


def prepare_operation_payload(
    db: LandscapeDB,
    store: PayloadStore | None,
    token: CoordinationToken,
    *,
    operation_id: str,
    node_id: str,
    operation_type: OperationType,
    content: bytes | None,
    opened: Operation | None = None,
) -> OperationPayload:
    """Validate the writer before acquiring bytes. Completion also binds source edges."""
    require_no_active_transaction(db.engine)
    with db.read_only_connection() as conn:
        mode, determinism, plugin_name = _owner_on(conn, token.run_id, node_id)
    fields: list[tuple[str, str]] = []
    dependencies = DependencyManifest()
    prefix = site_prefix(run_id=token.run_id, table="operations", durable_key=operation_id)
    owner = store
    if mode is PayloadRunMode.RUNNABLE:
        if not isinstance(store, RunPayloadStore) or store.db is not db or store.authority.token != token:
            raise AuditIntegrityError("A RUNNABLE operation requires its leader's bound payload store")
        if opened is not None:
            if opened.input_data_ref != opened.input_data_hash or opened.output_data_ref is not None or opened.output_data_hash is not None:
                raise AuditIntegrityError("Invalid payload bindings on the open operation")
            store = store.for_operation(operation_id)
        if operation_type == "source_load" and plugin_name == "blob_rows":
            # The plugin checks the entire configured list before the first
            # row, including for local execution with no staged Web copies.
            if store.dependencies is None:
                raise AuditIntegrityError("A blob_rows operation requires its compiled payload dependency plan")
            dependencies = store.dependencies.source_dependencies(node_id).require_runnable()
            if not dependencies.entries:
                raise AuditIntegrityError("Missing blob_rows descriptor dependencies")
    elif store is not None and not isinstance(store, EphemeralPayloadStore):
        raise AuditIntegrityError("An audit-only operation cannot use a durable payload store")

    source = opened is not None and operation_type == "source_load"
    child = None
    ref = digest = None
    if content is not None:
        digest = sha256(content).hexdigest()
        if source:
            child = _source_output_child(content, digest)
        if store is not None:
            ref = digest if isinstance(store, RunPayloadStore) else store.store(content)
            if ref != digest:
                raise AuditIntegrityError("Operation payload store returned a different content hash")
    if not isinstance(store, RunPayloadStore):
        return OperationPayload(ref, digest, mode, determinism, plugin_name, None, prefix, (), ())

    prior: Uses = ()
    if opened is not None:
        inputs = () if opened.input_data_ref is None else (("input_data_ref", opened.input_data_ref),)
        prior = site_uses(namespace=store.binding.namespace, run_id=store.run_id, prefix=prefix, direct=inputs, manifest=dependencies)
        with db.read_only_connection() as conn:
            settle_on(conn, store, {prefix: prior}, prior=True)
        dependencies = DependencyManifest()
        if child is not None:
            fields.append(("source_snapshot_ref", child))
        elif source and ref is not None and opened.input_data_ref is not None:
            _require_non_snapshot(store, opened.input_data_ref)
    if ref is not None:
        fields.append(("input_data_ref" if opened is None else "output_data_ref", ref))
    fresh = {ref: content} if ref is not None and content is not None else None
    uses = prepare_uses(store, prefix, direct=tuple(fields), manifest=dependencies, content=fresh)
    assert isinstance(owner, RunPayloadStore)
    return OperationPayload(ref, digest, mode, determinism, plugin_name, owner, prefix, uses, prior)
