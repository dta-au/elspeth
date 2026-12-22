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
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadRunMode
from elspeth.contracts.payload_store import EphemeralPayloadStore, PayloadStore
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.reproducibility import _REPLAY_ONLY_DETERMINISM, _validate_node_determinism_values
from elspeth.core.landscape.schema import nodes_table, operations_table, runs_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.publication import SourceLoadDeclaration
from elspeth.core.payload_ledger.published import hold_published
from elspeth.core.payload_ledger.runtime import RunPayloadPublication, RunPayloadStore

SOURCE_SNAPSHOT_VERSION = 2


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
    publication: RunPayloadPublication | None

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
        if self.publication is not None:
            self.publication.publish_on(conn)
        return row

    def matches_on(self, conn: Connection, operation: Operation) -> bool:
        return self._record_on(conn, operation) is not None and (self.publication is None or self.publication.matches_on(conn))


def _begin_identity(operation_id: str) -> tuple[str, str]:
    return stable_hash(("operations", operation_id, "begin")), f"begin:{operation_id}"


def hold_operation_input(store: RunPayloadStore, *, operation_id: str, ref: str) -> None:
    """Hold this RUN's own recorded operation input before a read."""
    hold_published(
        store,
        owner_table="operations",
        owner_key=operation_id,
        field_name="input_data_ref",
        ref=ref,
        identities=(_begin_identity(operation_id),),
    )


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
    fields: list[PayloadAssociation] = []
    if mode is PayloadRunMode.RUNNABLE:
        if not isinstance(store, RunPayloadStore) or store.db is not db or store.authority.token != token:
            raise AuditIntegrityError("A RUNNABLE operation requires its leader's bound payload store")
        if opened is not None:
            if opened.input_data_ref != opened.input_data_hash or opened.output_data_ref is not None or opened.output_data_hash is not None:
                raise AuditIntegrityError("Invalid payload bindings on the open operation")
            store = store.for_operation(operation_id)
        elif operation_type == "source_load" and plugin_name == "blob_rows":
            # The plugin checks the entire configured list before the first
            # row, including for local execution with no staged Web copies.
            if store.dependencies is None:
                raise AuditIntegrityError("A blob_rows operation requires its compiled payload dependency plan")
            dependencies = store.dependencies.source_dependencies(node_id).require_runnable()
            if not dependencies.entries:
                raise AuditIntegrityError("Missing blob_rows descriptor dependencies")
            fields.extend(PayloadAssociation(entry.location, entry.sha256, True) for entry in dependencies.entries)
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
            ref = store.store(content)
            if ref != digest:
                raise AuditIntegrityError("Operation payload store returned a different content hash")
    if not isinstance(store, RunPayloadStore) or (ref is None and not source and not fields):
        return OperationPayload(ref, digest, mode, determinism, plugin_name, None)

    # The D19 grade query includes hashed operation fields on replay-only
    # nodes. The embedded child itself is used only by finite-source resume.
    critical = determinism in _REPLAY_ONLY_DETERMINISM
    if ref is not None:
        fields.append(PayloadAssociation("input_data_ref" if opened is None else "output_data_ref", ref, critical))
    declaration = None
    classification_input = None
    if source and opened is not None:
        if child is not None:
            fields.append(PayloadAssociation("source_snapshot_ref", child, False))
        elif ref is not None:
            classification_input = opened.input_data_ref
            if classification_input is not None:
                fields.append(PayloadAssociation("input_data_ref", classification_input, critical))
        declaration = SourceLoadDeclaration(ref, snapshot_child_sha256=child, classification_input_sha256=classification_input)

    publication_id, publication_operation = (
        _begin_identity(operation_id) if opened is None else (stable_hash(("operations", operation_id, "complete")), operation_id)
    )
    publication = store.prepare(
        tuple(fields),
        operation_id=publication_operation,
        publication_id=publication_id,
        owner_table="operations",
        owner_key=operation_id,
        source_load=declaration,
    )
    if classification_input is not None:
        _require_non_snapshot(store, classification_input)
    return OperationPayload(ref, digest, mode, determinism, plugin_name, publication)
