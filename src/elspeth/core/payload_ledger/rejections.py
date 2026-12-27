"""Record refused dependency declarations without admitting any payloads.

A refused row reference does not refuse the row. The decision belongs to the
row and the reference, so every later envelope of that row, a retry and a
resumed run all find the same one.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from time import monotonic

from sqlalchemy import Connection, select

from elspeth.contracts.errors import AuditIntegrityError, PayloadNotYetVisibleError
from elspeth.contracts.payload_dependencies import DependencyFailure, DependencyManifest, DependencyRejection
from elspeth.contracts.payload_identity import HolderKey, _check_digest, _validate_id
from elspeth.contracts.payload_policy import OperationDeadline
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.journal import defer_journal_delivery
from elspeth.core.landscape.schema import PayloadAuditEventKind
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.payload_ledger.arbitration import _transaction
from elspeth.core.payload_ledger.discrepancy import _Event, _insert_event_on
from elspeth.core.payload_ledger.durability import durable_phase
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
    with defer_journal_delivery(ledger.db.engine):
        _save_rejection(ledger, _deadline(ledger), event_id, event)


def _deadline(ledger: LedgerStore) -> OperationDeadline:
    return OperationDeadline(monotonic() + ledger.limits.statement_timeout_ms / 1000)


# Like every step of the ledger, the two saves below are repeated in a new
# transaction after a wait that came before their COMMIT.
def _save_rejection(ledger: LedgerStore, deadline: OperationDeadline, event_id: str, event: _Event) -> None:
    def save(conn: Connection) -> None:
        ledger._authorize(conn)
        if not _matches_on(conn, namespace=ledger.binding.namespace, event_id=event_id, expected=event):
            _insert_event_on(conn, ledger.binding, event_id, event)

    def saved(conn: Connection, _done: None) -> bool:
        return _matches_on(conn, namespace=ledger.binding.namespace, event_id=event_id, expected=event)

    durable_phase(
        ledger.db,
        deadline,
        "settle",
        transaction=partial(_transaction, ledger.db, ledger.limits, deadline),
        body=save,
        confirm=saved,
    )


_REFUSED = "payload_reference_refused"


# The two reasons for which a reference that a step reads is left out of its published row.
_REFUSED_DIGEST = frozenset({DependencyFailure.UNREGISTERED_PAYLOAD.value, DependencyFailure.NOT_YET_VISIBLE.value})


@dataclass(frozen=True, slots=True)
class RefusedReference:
    """The RUN's one decision about a digest in a row, with the fields that carried it and the steps that read them."""

    sha256: str
    failure: DependencyFailure
    fields: tuple[str, ...]
    steps: tuple[str, ...]
    batch_output: bool = False

    def error(self) -> PayloadNotFoundError | PayloadNotYetVisibleError:
        """What the step that reads the reference reports, in this run and in its replay."""
        if self.failure is DependencyFailure.NOT_YET_VISIBLE:
            return PayloadNotYetVisibleError(self.sha256, fields=self.fields)
        return PayloadNotFoundError(self.sha256)


def _refused_reference(sha256: str, evidence_json: str) -> RefusedReference:
    evidence = json.loads(evidence_json)
    if evidence["action"] != _REFUSED or evidence["failure"] not in _REFUSED_DIGEST:
        raise AuditIntegrityError("Payload reference refusal carries another decision")
    fields = tuple(sorted({reference["field"] for reference in evidence["references"]}))
    steps = tuple(sorted({reference["node_id"] for reference in evidence["references"]}))
    return RefusedReference(
        sha256, DependencyFailure(evidence["failure"]), fields, steps, evidence["owner_table"] == "aggregation_result_outputs"
    )


def _refused_digest_event(namespace: str, holder: HolderKey, reference: tuple[str, ...]) -> str:
    return stable_hash((_REFUSED, namespace, holder.holder_id, str(holder.generation), *reference))


def refused_references_on(
    conn: Connection, *, namespace: str, holder: HolderKey, references: Collection[tuple[str, ...]]
) -> dict[tuple[str, ...], RefusedReference]:
    """Return the decision for each (row ID, digest) that this RUN has refused, or for each (row ID, digest, step) named later."""
    expected = {_refused_digest_event(namespace, holder, reference): reference for reference in references}
    found: dict[tuple[str, ...], RefusedReference] = {}
    for chunk in bind_budget_chunks(tuple(expected)):
        rows = conn.execute(
            select(events.c.event_id, events.c.namespace, events.c.sha256, events.c.event_kind, events.c.evidence_json).where(
                events.c.event_id.in_(chunk)
            )
        )
        for row in rows:
            reference = expected[row.event_id]
            if row.namespace != namespace or row.sha256 != reference[1] or row.event_kind != PayloadAuditEventKind.DECISION:
                raise AuditIntegrityError("Payload reference refusal differs from its row and digest")
            found[reference] = _refused_reference(reference[1], row.evidence_json)
    return found


def refusal_for_step_on(
    conn: Connection,
    *,
    namespace: str,
    holder: HolderKey,
    row_ids: tuple[str, ...],
    sha256: str,
    step: str | None,
    accepted_before_batch: Callable[[str, str], bool] | None = None,
) -> RefusedReference | None:
    """Return the refusal that one step gets when it reads a digest for these rows.

    A late file is refused only to the steps that the record names, because an
    earlier step of the row may have read it. A step can also be named alone,
    by a later envelope or by its own late read. ``step`` is None for a caller
    whose reads no envelope declares. It gets each decision about the row.
    """
    named = () if step is None else ((row_id, sha256, step) for row_id in row_ids)
    references = [*((row_id, sha256) for row_id in row_ids), *named]
    found = refused_references_on(conn, namespace=namespace, holder=holder, references=references)
    for row_id in row_ids:
        if step is not None and (row_id, sha256, step) in found:
            return found[row_id, sha256, step]
        if (row_id, sha256) in found:
            decision = found[row_id, sha256]
            if step is None or step in decision.steps:
                return decision
            if decision.failure is DependencyFailure.NOT_YET_VISIBLE:
                continue
            # A batch may pass a sibling's refusal to a row whose own
            # earlier reader had already accepted this digest.
            if decision.batch_output and accepted_before_batch is not None and accepted_before_batch(row_id, step):
                continue
            return decision
    return None


def _present_on(conn: Connection, event_ids: Iterable[str]) -> frozenset[str]:
    return frozenset(
        event_id
        for chunk in bind_budget_chunks(tuple(event_ids))
        for event_id in conn.scalars(select(events.c.event_id).where(events.c.event_id.in_(chunk)))
    )


def _all_present_on(conn: Connection, *, event_ids: frozenset[str]) -> bool:
    return _present_on(conn, event_ids) == event_ids


def record_refused_references(
    ledger: LedgerStore,
    *,
    row_id: str,
    malformed: tuple[DependencyRejection, ...] = (),
    unreadable: Mapping[str, tuple[DependencyRejection, ...]],
    further_steps: Mapping[str, tuple[DependencyRejection, ...]] | None = None,
    owner_table: str,
    owner_key: str,
    envelope_sha256: str,
) -> None:
    """Commit each refusal once for the row, under the caller's current worker fence.

    The first envelope that carries the reference is retained as evidence. A
    later one, or another worker, finds that decision and does not replace it.
    ``further_steps`` names readers of a late file one by one: those that the
    first envelope did not lead to, or the step whose own read was late.
    """
    further_steps = {} if further_steps is None else further_steps
    if not ledger.authority.active_run or not (malformed or unreadable or further_steps):
        raise AuditIntegrityError("Expected refused payload references for an active run")
    _check_digest(envelope_sha256)
    _validate_id(owner_table, 64)
    _validate_id(owner_key, 128)
    _validate_id(row_id, 64)
    holder = ledger.authority.holder
    namespace = ledger.binding.namespace
    actor = ledger.authority.worker_id

    def event(event_id: str, sha256: str, failure: DependencyFailure, refused: tuple[DependencyRejection, ...]) -> _Event:
        evidence = {
            "action": _REFUSED,
            "run_id": holder.holder_id,
            "generation": str(holder.generation),
            "row_id": row_id,
            "owner_table": owner_table,
            "owner_key": owner_key,
            "envelope_sha256": envelope_sha256,
            "failure": failure.value,
            "references": [
                {"node_id": r.node_id, "field": r.field, "kind": r.kind.value, "index": r.index, "limit": r.limit} for r in refused
            ],
        }
        return _Event(sha256, PayloadAuditEventKind.DECISION, f"refuse:{event_id}", actor, canonical_json(evidence))

    planned: dict[str, _Event] = {}
    for digest, refused in unreadable.items():
        _check_digest(digest)
        (failure,) = {r.failure for r in refused}
        if failure.value not in _REFUSED_DIGEST:
            raise AuditIntegrityError("Expected a reference that no step can read")
        event_id = _refused_digest_event(namespace, holder, (row_id, digest))
        planned[event_id] = event(event_id, digest, failure, refused)
    for digest, refused in further_steps.items():
        for step in dict.fromkeys(r.node_id for r in refused):
            event_id = _refused_digest_event(namespace, holder, (row_id, digest, step))
            planned[event_id] = event(event_id, digest, DependencyFailure.NOT_YET_VISIBLE, tuple(r for r in refused if r.node_id == step))
    for r in malformed:
        identity = (_REFUSED, namespace, holder.holder_id, str(holder.generation), row_id, r.node_id, r.kind, r.field, r.index, r.failure)
        event_id = stable_hash(identity)
        planned[event_id] = event(event_id, envelope_sha256, r.failure, (r,))
    with ledger.db.read_only_connection() as conn:
        # A row carries the same malformed value through each of its envelopes.
        if _all_present_on(conn, event_ids=frozenset(planned)):
            return
    with defer_journal_delivery(ledger.db.engine):
        _save_refused(ledger, _deadline(ledger), planned)


def _save_refused(ledger: LedgerStore, deadline: OperationDeadline, planned: Mapping[str, _Event]) -> None:
    def save(conn: Connection) -> None:
        # This locks the RUN's holder, so two workers cannot both insert one decision.
        ledger._authorize(conn)
        present = _present_on(conn, planned)
        for event_id, decision in planned.items():
            if event_id not in present:
                _insert_event_on(conn, ledger.binding, event_id, decision)

    def saved(conn: Connection, _done: None) -> bool:
        return _all_present_on(conn, event_ids=frozenset(planned))

    durable_phase(
        ledger.db,
        deadline,
        "settle",
        transaction=partial(_transaction, ledger.db, ledger.limits, deadline),
        body=save,
        confirm=saved,
    )
