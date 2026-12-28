"""Record refused dependency declarations without admitting any payloads.

A refused row reference does not refuse the row. The decision belongs to the
row and the reference, so every later envelope of that row, a retry and a
resumed run all find the same one.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Set
from dataclasses import dataclass

from sqlalchemy import Connection, select

from elspeth.contracts.errors import AuditIntegrityError, PayloadNotYetVisibleError
from elspeth.contracts.payload_dependencies import ROW_READ_KINDS, DependencyFailure, DependencyKind, DependencyRejection
from elspeth.contracts.payload_identity import _check_digest, _validate_id
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.schema import payload_refusals_table as refusals
from elspeth.core.landscape.schema import rows_table
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.core.payload_ledger.uses import reader_refusal, refusal_key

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


def _load_on(conn: Connection, namespace: str, run_id: str, keys: Collection[str]) -> dict[str, tuple[str, str | None, str, str]]:
    f = refusals.c
    query = select(refusals).where(f.namespace == namespace, f.run_id == run_id)
    return {
        row.decision_key: (row.row_id, row.digest, row.worker_id, row.evidence_json)
        for page in bind_budget_chunks(sorted(keys))
        for row in conn.execute(query.where(f.decision_key.in_(page)))
    }


def _decode(key: str, row_id: str, digest: str | None, actor: str, encoded: str) -> RefusedReference | None:
    evidence = json.loads(encoded)
    if set(evidence) != {"action", "step", "owner_table", "owner_key", "envelope_sha256", "failure", "references"} or any(
        set(ref) != {"node_id", "field", "kind", "index", "limit"} for ref in evidence["references"]
    ):
        raise AuditIntegrityError("Unexpected payload refusal fields")
    _validate_id(row_id, 64)
    _validate_id(actor, 128)
    _validate_id(evidence["owner_table"], 64)
    _validate_id(evidence["owner_key"], 128)
    _check_digest(evidence["envelope_sha256"])
    if evidence["action"] != _REFUSED or canonical_json(evidence) != encoded:
        raise AuditIntegrityError("Payload refusal has invalid evidence")
    failure = DependencyFailure(evidence["failure"])
    step = evidence["step"]
    refs = tuple(
        DependencyRejection(r["node_id"], r["field"], DependencyKind(r["kind"]), failure, r["index"], r["limit"])
        for r in evidence["references"]
    )
    if not refs or any(r.kind not in ROW_READ_KINDS for r in refs):
        raise AuditIntegrityError("Only row inputs can be refused")
    if digest is None:
        if len(refs) != 1 or step is not None or key != refusal_key(row_id=row_id, reference=refs[0]):
            raise AuditIntegrityError("Malformed input refusal differs from its key")
        return None
    if (
        failure.value not in _REFUSED_DIGEST
        or key != refusal_key(row_id=row_id, reference=digest, step=step)
        or (step is not None and (failure is not DependencyFailure.NOT_YET_VISIBLE or any(r.node_id != step for r in refs)))
    ):
        raise AuditIntegrityError("Payload refusal differs from its row, digest or step")
    return RefusedReference(
        digest,
        failure,
        tuple(sorted({r.field for r in refs})),
        tuple(sorted({r.node_id for r in refs})),
        evidence["owner_table"] == "aggregation_result_outputs",
    )


def refused_references_on(
    conn: Connection, *, namespace: str, run_id: str, references: Collection[tuple[str, ...]]
) -> dict[tuple[str, ...], RefusedReference]:
    expected = {refusal_key(row_id=ref[0], reference=ref[1], step=ref[2] if len(ref) == 3 else None): ref for ref in references}
    found = {}
    for key, record in _load_on(conn, namespace, run_id, expected).items():
        decision = _decode(key, *record)
        if decision is None or record[:2] != expected[key][:2]:
            raise AuditIntegrityError("Missing digest in row decision")
        found[expected[key]] = decision
    return found


def refusal_for_step_on(
    conn: Connection,
    *,
    namespace: str,
    run_id: str,
    row_ids: tuple[str, ...],
    sha256: str,
    step: str | None,
    accepted_before_batch: Set[tuple[str, str, str]] = frozenset(),
) -> RefusedReference | None:
    """Return the refusal that one step gets when it reads a digest for these rows.

    A late file is refused only to the steps that the record names, because an
    earlier step of the row may have read it. A step can also be named alone,
    by a later envelope or by its own late read. ``step`` is None for a caller
    whose reads no envelope declares. It gets each decision about the row.
    """
    named = () if step is None else ((row_id, sha256, step) for row_id in row_ids)
    references = [*((row_id, sha256) for row_id in row_ids), *named]
    found = refused_references_on(conn, namespace=namespace, run_id=run_id, references=references)
    return reader_refusal(row_ids=row_ids, digest=sha256, step=step, decisions=found, accepted_before_batch=accepted_before_batch)


def source_row_id(run_id: str, node_id: str, index: int) -> str:
    """A retry before the source owner committed must find the same decisions."""
    return stable_hash((run_id, node_id, index))[:32]


def _source_evidence(encoded: str, position: str, digest: str) -> str | None:
    evidence = json.loads(encoded)
    if evidence["owner_table"] == "rows" and (evidence["owner_key"], evidence["envelope_sha256"]) != (position, digest):
        raise AuditIntegrityError("Source refusal belongs to a different envelope")
    step: str | None = evidence["step"]
    return step


def source_is_current_on(conn: Connection, ledger: LedgerStore, row_id: str, position: str, digest: str) -> bool:
    """Read any prior refusals in the same indexed statement as the preparation fence."""
    f = refusals.c
    query = (
        ledger._current_query(conn)
        .outerjoin(refusals, (f.namespace == ledger.binding.namespace) & (f.run_id == ledger.authority.run_id) & (f.row_id == row_id))
        .add_columns(f.decision_key, f.digest, f.worker_id, f.evidence_json)
    )
    current = False
    for record in conn.execute(query):
        current = True
        if record.decision_key is not None:
            _decode(record.decision_key, row_id, record.digest, record.worker_id, record.evidence_json)
            _source_evidence(record.evidence_json, position, digest)
    return current


def prepare_source_refusals(
    ledger: LedgerStore, row_id: str, node_id: str, index: int, position: str, digest: str, parent: str | None
) -> None:
    """Check the original source envelope and carry parent decisions into a replay's own row."""
    run_id, namespace = ledger.authority.run_id, ledger.binding.namespace
    f, r = refusals.c, rows_table.c
    planned: dict[str, tuple[str, str | None, str, str]] = {}
    with ledger.db.read_only_connection() as conn:
        origin = row_id
        if parent is not None:
            parent_id = conn.execute(
                select(r.row_id).where(
                    r.run_id == parent, r.source_node_id == node_id, r.source_row_index == index, r.source_data_hash == digest
                )
            ).scalar_one_or_none()
            if parent_id is None:
                raise AuditIntegrityError("Replay source row differs from its recorded position or contents")
            origin = parent_id
        query = select(refusals).where(f.namespace == namespace, f.run_id == (parent or run_id), f.row_id == origin)
        for row in conn.execute(query):
            decision = _decode(row.decision_key, origin, row.digest, row.worker_id, row.evidence_json)
            step = _source_evidence(row.evidence_json, position, digest)
            # Malformed fields are classified from the original bytes again.
            if parent is not None and decision is not None:
                key = refusal_key(row_id=row_id, reference=decision.sha256, step=step)
                planned[key] = (row_id, decision.sha256, ledger.authority.worker_id, row.evidence_json)
    if planned:
        _save_refusals(ledger, row_id, planned)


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
    actor = ledger.authority.worker_id
    planned: dict[str, tuple[str, str | None, str, str]] = {}

    def plan(digest: str | None, refused: tuple[DependencyRejection, ...], step: str | None = None) -> None:
        (failure,) = {r.failure for r in refused}
        key = refusal_key(row_id=row_id, reference=refused[0] if digest is None else digest, step=step)
        evidence = {
            "action": _REFUSED,
            "step": step,
            "owner_table": owner_table,
            "owner_key": owner_key,
            "envelope_sha256": envelope_sha256,
            "failure": failure.value,
            "references": [
                {"node_id": r.node_id, "field": r.field, "kind": r.kind.value, "index": r.index, "limit": r.limit} for r in refused
            ],
        }
        planned[key] = (row_id, digest, actor, canonical_json(evidence))
        _decode(key, *planned[key])

    for digest, refused in unreadable.items():
        plan(digest, refused)
    for digest, refused in further_steps.items():
        for step in dict.fromkeys(r.node_id for r in refused):
            plan(digest, tuple(r for r in refused if r.node_id == step), step)
    for rejection in malformed:
        plan(None, (rejection,))

    _save_refusals(ledger, row_id, planned)


def _save_refusals(ledger: LedgerStore, row_id: str, planned: dict[str, tuple[str, str | None, str, str]]) -> None:
    namespace, run_id = ledger.binding.namespace, ledger.authority.run_id

    def save(conn: Connection) -> dict[str, tuple[str, str | None, str, str]]:
        existing = _load_on(conn, namespace, run_id, planned)
        missing = [
            {
                "namespace": namespace,
                "run_id": run_id,
                "decision_key": key,
                "row_id": row_id,
                "digest": planned[key][1],
                "worker_id": planned[key][2],
                "evidence_json": planned[key][3],
            }
            for key in sorted(planned.keys() - existing.keys())
        ]
        if missing:
            conn.execute(refusals.insert(), missing)
        winners = _load_on(conn, namespace, run_id, planned)
        if winners != planned | existing:
            raise AuditIntegrityError("Payload refusal was not retained")
        for key, record in winners.items():
            _decode(key, *record)
        return winners

    def saved(conn: Connection, winners: dict[str, tuple[str, str | None, str, str]]) -> bool:
        return _load_on(conn, namespace, run_id, planned) == winners

    ledger.settle(save, saved)
