"""Record refused dependency declarations without admitting any payloads."""

from __future__ import annotations

from functools import partial
from time import monotonic

from sqlalchemy import Connection, select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_dependencies import DependencyManifest
from elspeth.contracts.payload_identity import _check_digest, _validate_id
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.journal import defer_journal_delivery
from elspeth.core.landscape.schema import PayloadAuditEventKind
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.payload_ledger.arbitration import _transaction
from elspeth.core.payload_ledger.discrepancy import _Event, _insert_event_on
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.store import LedgerStore


def _matches_on(conn: Connection, *, namespace: str, event_id: str, expected: _Event) -> bool:
    row = conn.execute(select(events).where(events.c.event_id == event_id)).one_or_none()
    if row is None:
        return False
    if (
        row.namespace != namespace
        or row.event_kind != expected.kind
        or row.sha256 != expected.sha256
        or row.operation_id != expected.operation_id
        or row.actor_id != expected.actor_id
        or row.evidence_json != expected.evidence_json
    ):
        raise AuditIntegrityError("Payload dependency refusal differs from the earlier decision")
    return True


def record_rejection(
    ledger: LedgerStore,
    manifest: DependencyManifest,
    *,
    owner_table: str,
    owner_key: str,
    envelope_sha256: str,
) -> None:
    """Commit an idempotent refusal under the caller's current worker fence.

    The digest identifies the rejected envelope. It neither identifies a
    missing child nor grants permission to store or read any of its bytes.
    Only the configured consumer's coordinates and typed reasons are retained.
    """
    if not ledger.authority.active_run or not manifest.rejections:
        raise AuditIntegrityError("Expected a rejected dependency manifest for an active run")
    _check_digest(envelope_sha256)
    _validate_id(owner_table, 64)
    _validate_id(owner_key, 128)
    holder = ledger.authority.holder
    namespace = ledger.binding.namespace
    identity = (namespace, holder.holder_id, str(holder.generation), owner_table, owner_key, envelope_sha256)
    operation_id = f"reject:{stable_hash(identity)}"
    actor = ledger.authority.worker_id
    event_id = stable_hash((operation_id, actor))
    evidence = canonical_json(
        {
            "action": "payload_dependency_rejected",
            "run_id": holder.holder_id,
            "generation": str(holder.generation),
            "owner_table": owner_table,
            "owner_key": owner_key,
            "rejections": [
                {
                    "node_id": rejection.node_id,
                    "field": rejection.field,
                    "kind": rejection.kind.value,
                    "failure": rejection.failure.value,
                    "index": rejection.index,
                    "limit": rejection.limit,
                }
                for rejection in manifest.rejections
            ],
        }
    )
    event = _Event(envelope_sha256, PayloadAuditEventKind.DECISION, operation_id, actor, evidence)
    confirm = partial(_matches_on, namespace=namespace, event_id=event_id, expected=event)
    deadline = monotonic() + ledger.limits.statement_timeout_ms / 1000
    opener = partial(_transaction, ledger.db, ledger.limits, deadline)
    with (
        defer_journal_delivery(ledger.db.engine),
        durable_transaction(ledger.db, transaction=opener, confirm=confirm) as conn,
    ):
        ledger._authorize(conn)
        if not confirm(conn):
            _insert_event_on(conn, ledger.binding, event_id, event)
