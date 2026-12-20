"""Landscape payload fields, holder attribution and replay-grade evidence.

The architecture inventory owns the reviewed names of ordinary text columns.
This module interprets direct fields by identity, never by suffix or length.
A declaration can protect a recovery payload independently of its grade.
Readers neither nominate work nor authorize a storage effect.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from sqlalchemy import (
    ColumnElement,
    CompoundSelect,
    Connection,
    MetaData,
    Select,
    String,
    and_,
    cast,
    func,
    literal,
    or_,
    select,
    union_all,
)

from elspeth.contracts import NodeType, RoutingMode, RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadRunMode,
    _check_digest,
    _check_version,
)
from elspeth.core.landscape.database import WRITE_INTENT_OPTION
from elspeth.core.landscape.model_loaders import validate_run_lifecycle_row
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadDigestState, PayloadHolderState, metadata
from elspeth.core.landscape.schema import calls_table as calls
from elspeth.core.landscape.schema import edges_table as edges
from elspeth.core.landscape.schema import node_states_table as states
from elspeth.core.landscape.schema import nodes_table as nodes
from elspeth.core.landscape.schema import operations_table as operations
from elspeth.core.landscape.schema import payload_associations_table as fields
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_retirements_table as receipts
from elspeth.core.landscape.schema import routing_events_table as routes
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.admission import run_header_publication_keys
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.provisioning import PARENT_NAMESPACE, require_ready_registration_on
from elspeth.core.payload_ledger.publication import PublicationReceipt, _matching_claim

_PAGE = 100


class PayloadEvidenceError(PayloadLedgerError):
    """A retained record has incomplete or inconsistent payload evidence."""


class FieldAssociationError(PayloadEvidenceError):
    """One exact field failed the current owner's replay predicate."""

    def __init__(self, owner_table: str, owner_key: str, field_name: str, expected: bool, observed: bool | None) -> None:
        super().__init__("Missing or inconsistent replay-critical field association")
        self.owner_table = owner_table
        self.owner_key = owner_key
        self.field_name = field_name
        self.expected = expected
        self.observed = observed


class FieldRole(StrEnum):
    SOURCE = "source"
    TOKEN = "token"
    INPUT = "operation_input"
    OUTPUT = "operation_output"
    REQUEST = "request"
    RESPONSE = "response"
    ROUTING = "routing_reason"
    AGGREGATION = "aggregation_output"
    COALESCE = "coalesce_recovery"
    SINK_MEMBER = "sink_member"
    EXPORT = "export_store"
    ENVELOPE = "embedded_dependencies"
    LEDGER = "ledger_evidence"
    OTHER = "not_a_payload_reference"


@dataclass(frozen=True, slots=True)
class LandscapeField:
    role: FieldRole
    width: int | None


LANDSCAPE_FIELDS: Mapping[str, LandscapeField] = MappingProxyType(
    {
        "rows.source_data_ref": LandscapeField(FieldRole.SOURCE, 256),
        "tokens.token_data_ref": LandscapeField(FieldRole.TOKEN, 64),
        "operations.input_data_ref": LandscapeField(FieldRole.INPUT, 256),
        "operations.output_data_ref": LandscapeField(FieldRole.OUTPUT, 256),
        "calls.request_ref": LandscapeField(FieldRole.REQUEST, 256),
        "calls.response_ref": LandscapeField(FieldRole.RESPONSE, 256),
        "routing_events.reason_ref": LandscapeField(FieldRole.ROUTING, 256),
        "aggregation_result_outputs.token_data_ref": LandscapeField(FieldRole.AGGREGATION, 64),
        "coalesce_effects.expected_token_data_ref": LandscapeField(FieldRole.COALESCE, 64),
        "sink_effect_members.payload_hash": LandscapeField(FieldRole.SINK_MEMBER, 64),
        "audit_export_snapshots.signed_manifest_ref": LandscapeField(FieldRole.EXPORT, 71),
        "audit_export_snapshot_chunks.content_ref": LandscapeField(FieldRole.EXPORT, 71),
    }
)

# Embedded references use the producer's typed manifest. A JSON value is
# never independently interpreted as a collection of parent addresses.
_ENVELOPES = frozenset(
    {
        "node_states.success_reason_json",
        "token_work_items.row_payload_json",
    }
)
_LEDGER_KEYS = frozenset(
    {
        "payload_digests.sha256",
        "payload_audit_events.sha256",
        "payload_quarantine.sha256",
        "payload_manifest_members.sha256",
        "payload_acquisitions.sha256",
        "payload_acquisition_quarantines.sha256",
        "payload_claims.sha256",
        "payload_retirements.sha256",
        "payload_obligations.sha256",
        "payload_associations.sha256",
        "payload_declarations.metadata_sha256",
        "payload_declarations.snapshot_child_sha256",
        "payload_declarations.classification_input_sha256",
        "payload_edges.left_sha256",
        "payload_edges.right_sha256",
        "payload_adjacency.left_sha256",
        "payload_adjacency.right_sha256",
        "payload_work.seed_sha256",
        "payload_members.sha256",
        "payload_members.cursor_sha256",
        "payload_members.parent_sha256",
        "payload_reservations.sha256",
        "payload_permits.sha256",
        "payload_pin_members.sha256",
        "payload_reconciliation.sha256",
    }
)


def classify_landscape_fields(
    model: MetaData,
    *,
    other_text: Mapping[str, tuple[str, ...]],
) -> Mapping[str, LandscapeField]:
    """Compare the explicit partition against every live String, including Text."""
    live = {
        f"{table.name}.{column.name}": column.type.length
        for table in model.tables.values()
        for column in table.columns
        if isinstance(column.type, String)
    }
    reviewed = dict(LANDSCAPE_FIELDS)
    for table_name, names in other_text.items():
        for name in names:
            key = f"{table_name}.{name}"
            if key in reviewed or key not in live:
                raise PayloadEvidenceError(f"Duplicate or absent Landscape field: {key}")
            role = FieldRole.ENVELOPE if key in _ENVELOPES else FieldRole.OTHER
            reviewed[key] = LandscapeField(FieldRole.LEDGER, 64) if key in _LEDGER_KEYS else LandscapeField(role, live[key])
    if live.keys() != reviewed.keys() or not live.keys() >= (_LEDGER_KEYS | _ENVELOPES):
        raise PayloadEvidenceError(f"Unclassified or obsolete Landscape fields: {sorted(live.keys() ^ reviewed.keys())}")
    for key, spec in reviewed.items():
        if live[key] != spec.width:
            raise PayloadEvidenceError(f"Unexpected Landscape reference width: {key}")
    return MappingProxyType(reviewed)


def _snapshot(conn: Connection, binding: PayloadBinding) -> None:
    """All pages stay in this transaction. Writers hold namespace arbitration."""
    options = conn.get_execution_options()
    if WRITE_INTENT_OPTION in options and options[WRITE_INTENT_OPTION] is True:
        recheck_payload_binding(conn, binding)
        return
    require_ready_registration_on(conn, binding)
    if conn.dialect.name == "postgresql" and conn.get_isolation_level() not in ("REPEATABLE READ", "SERIALIZABLE"):
        raise PayloadEvidenceError("Payload reports require a stable PostgreSQL snapshot")


def _headers_on(conn: Connection) -> None:
    """Distinguish an explicit empty publication from missing header evidence."""
    r, h, p, o = runs.c, holders.c, publications.c, obligations.c
    size = select(func.count()).select_from(obligations).where(o.publication_id == p.publication_id).scalar_subquery()
    headers = (
        select(
            r.run_id,
            r.payload_generation,
            r.payload_mode,
            r.status,
            r.completed_at,
            r.payloads_purged_at,
            h.namespace,
            h.reservation_id,
            h.state,
            h.retirement_id,
            p.publication_id,
            p.operation_id,
            p.member_count,
            p.manifest_hash,
            size.label("actual_size"),
        )
        .outerjoin_from(
            runs,
            holders,
            and_(
                h.kind == PayloadHolderKind.RUN,
                h.holder_id == r.run_id,
                h.generation == r.payload_generation,
            ),
        )
        .outerjoin(
            publications,
            and_(
                p.namespace == h.namespace,
                p.kind == h.kind,
                p.holder_id == h.holder_id,
                p.generation == h.generation,
                p.owner_table == "runs",
                p.owner_key == r.run_id,
            ),
        )
    )
    with conn.execute(headers.execution_options(yield_per=_PAGE)) as records:
        for row in records:
            try:
                status = RunStatus(row.status)
            except ValueError as exc:
                raise AuditIntegrityError(f"Invalid run status {row.status!r} for run {row.run_id}") from exc
            validate_run_lifecycle_row(row.run_id, status, row.completed_at)
            if row.payload_mode == PayloadRunMode.AUDIT_ONLY and row.payload_generation is None and row.payloads_purged_at is None:
                continue
            if row.namespace != PARENT_NAMESPACE or row.reservation_id is None:
                raise PayloadEvidenceError("Retained RUN lacks a bound payload generation")
            if row.payload_mode == PayloadRunMode.CANCELLED:
                if (
                    row.state != PayloadHolderState.RETIRED
                    or row.retirement_id is None
                    or row.publication_id is not None
                    or row.status != RunStatus.INTERRUPTED
                    or row.completed_at is None
                    or row.payloads_purged_at is not None
                ):
                    raise PayloadEvidenceError("Inconsistent cancelled RUN disposition")
                continue
            publication, operation = run_header_publication_keys(row.reservation_id)
            if (
                row.payload_mode != PayloadRunMode.RUNNABLE
                or row.state != PayloadHolderState.ACTIVE
                or row.publication_id != publication
                or row.operation_id != operation
                or row.member_count != row.actual_size
            ):
                raise PayloadEvidenceError("Retained RUN lacks its exact admission publication")
            if row.member_count == 0:
                holder = HolderKey(PayloadHolderKind.RUN, row.run_id, row.payload_generation)
                empty = PublicationReceipt(publication, row.namespace, holder, operation, "runs", row.run_id, (), (), None)
                if row.manifest_hash != empty.manifest_hash:
                    raise PayloadEvidenceError("Invalid empty RUN publication")


def _ordinal_key(conn: Connection, key: ColumnElement[str], ordinal: ColumnElement[int]) -> ColumnElement[str]:
    """The same two-element canonical JSON array as the sink and aggregation writers."""
    if conn.dialect.name == "sqlite":
        return func.json_array(key, ordinal)
    return literal("[") + cast(func.to_json(key), String) + literal(",") + cast(ordinal, String) + literal("]")


def _physical_fields(conn: Connection) -> CompoundSelect[Any]:
    """Independent source of expected references, including both call parents."""
    sources: list[Select[Any]] = []
    for key, descriptor in LANDSCAPE_FIELDS.items():
        if descriptor.role is FieldRole.EXPORT:
            continue
        table_name, field_name = key.split(".")
        table = metadata.tables[table_name]
        ref = table.c[field_name]
        primary = tuple(table.primary_key.columns)
        owner: ColumnElement[str] = primary[0]
        if descriptor.role in (FieldRole.AGGREGATION, FieldRole.SINK_MEMBER):
            owner = _ordinal_key(conn, primary[0], primary[1])
        base = (
            select(
                owner.label("owner_key"),
                literal(table_name).label("owner_table"),
                literal(field_name).label("field_name"),
                ref.label("sha256"),
            )
            .select_from(table)
            .where(ref.is_not(None))
        )
        if table is calls:
            for parent, field in ((states, calls.c.state_id), (operations, calls.c.operation_id)):
                sources.append(base.add_columns(parent.c.run_id).join(parent, field == parent.c[field.name]))
        else:
            sources.append(base.add_columns(table.c.run_id))
    return union_all(*sources)


def _published_fields(namespace: str) -> Select[Any]:
    """Evidence belongs to one RUN generation, acquisition and disposition."""
    p, o, f, r = publications.c, obligations.c, fields.c, runs.c
    return (
        select(p.owner_key, p.owner_table, f.field_name, f.sha256, r.run_id, f.critical, o.incarnation, o.retirement_id)
        .join_from(
            publications,
            obligations,
            and_(
                p.publication_id == o.publication_id,
                p.namespace == o.namespace,
                p.kind == o.kind,
                p.holder_id == o.holder_id,
                p.generation == o.generation,
            ),
        )
        .join(
            fields,
            and_(
                f.publication_id == o.publication_id,
                f.namespace == o.namespace,
                f.sha256 == o.sha256,
                f.incarnation == o.incarnation,
                f.retirement_id.is_not_distinct_from(o.retirement_id),
            ),
        )
        .join(runs, and_(r.run_id == o.holder_id, r.payload_generation == o.generation, r.payload_holder_kind == o.kind))
        .where(
            o.namespace == namespace,
            o.kind == PayloadHolderKind.RUN,
            r.payload_mode == PayloadRunMode.RUNNABLE,
            _matching_claim(),
        )
    )


def require_complete_on(conn: Connection, binding: PayloadBinding) -> None:
    """Refuse purge if any retained header or physical field lacks exact coverage."""
    _snapshot(conn, binding)
    _headers_on(conn)
    # An independent set difference also sees unledgered business records.
    # Return only one counterexample, regardless of the number of owners.
    physical = _physical_fields(conn).subquery()
    o, d, t = obligations.c, digests.c, receipts.c
    current = select(d.sha256).where(
        d.namespace == o.namespace,
        d.sha256 == o.sha256,
        d.incarnation == o.incarnation,
        d.state == PayloadDigestState.ACTIVE,
    )
    history = select(t.retirement_id).where(
        t.retirement_id == o.retirement_id,
        t.namespace == o.namespace,
        t.kind == o.kind,
        t.holder_id == o.holder_id,
        t.generation == o.generation,
        t.sha256 == o.sha256,
        t.incarnation == o.incarnation,
    )
    covered = (
        _published_fields(PARENT_NAMESPACE)
        .where(
            or_(
                and_(o.retirement_id.is_(None), current.exists()),
                and_(o.retirement_id.is_not(None), runs.c.payloads_purged_at.is_not(None), history.exists()),
            )
        )
        .subquery()
    )
    missing = select(physical).except_(
        select(
            covered.c.owner_key,
            covered.c.owner_table,
            covered.c.field_name,
            covered.c.sha256,
            covered.c.run_id,
        )
    )
    mismatch = conn.execute(missing.limit(1)).first()
    if mismatch is not None:
        if not is_lower_sha256_hex(mismatch.sha256):
            raise PayloadEvidenceError(f"Invalid payload digest on {mismatch.owner_table}.{mismatch.field_name}")
        raise PayloadEvidenceError(f"Missing payload association for {mismatch.owner_table}.{mismatch.field_name}")


def require_grade_fields_on(
    conn: Connection,
    *,
    namespace: str,
    holder: HolderKey,
    sha256: str,
    incarnation: int,
    critical: CompoundSelect[Any],
) -> None:
    """A sibling with the same bytes cannot supply a missing or misgraded field."""
    _check_version(sha256, incarnation)
    if holder.kind is not PayloadHolderKind.RUN or namespace != PARENT_NAMESPACE:
        raise PayloadEvidenceError("Physical replay grades require the parent RUN")
    physical = _physical_fields(conn).subquery()
    expected = select(physical).where(physical.c.run_id == holder.holder_id, physical.c.sha256 == sha256).subquery()
    o = obligations.c
    evidence = (
        _published_fields(namespace)
        .where(
            o.holder_id == holder.holder_id,
            o.generation == holder.generation,
            o.sha256 == sha256,
            o.incarnation == incarnation,
            o.retirement_id.is_(None),
        )
        .subquery()
    )
    grade = critical.subquery()
    actual, recorded, qualified = expected.c, evidence.c, grade.c
    # Quarantine replay reads source diversion reasons independently of the
    # node-determinism grade predicate. Ordinary routing evidence is recovery only.
    route = (
        select(routes.c.event_id)
        .join_from(
            routes,
            states,
            and_(routes.c.state_id == states.c.state_id, routes.c.run_id == states.c.run_id),
        )
        .join(nodes, and_(states.c.node_id == nodes.c.node_id, states.c.run_id == nodes.c.run_id))
        .join(
            edges,
            and_(routes.c.edge_id == edges.c.edge_id, routes.c.run_id == edges.c.run_id),
        )
        .where(
            routes.c.run_id == holder.holder_id,
            routes.c.event_id == actual.owner_key,
            nodes.c.node_type == NodeType.SOURCE,
            nodes.c.node_id == edges.c.from_node_id,
            edges.c.label == "__quarantine__",
            routes.c.mode == RoutingMode.DIVERT,
        )
    )
    expected_flag = or_(qualified.owner_key.is_not(None), and_(actual.owner_table == routes.name, route.exists()))
    mismatch = (
        select(actual.owner_table, actual.owner_key, actual.field_name, expected_flag, recorded.critical)
        .outerjoin_from(
            expected,
            evidence,
            and_(
                actual.owner_key == recorded.owner_key,
                actual.owner_table == recorded.owner_table,
                actual.field_name == recorded.field_name,
                actual.sha256 == recorded.sha256,
            ),
        )
        .outerjoin(
            grade,
            and_(
                actual.owner_key == qualified.owner_key,
                actual.owner_table == qualified.owner_table,
                actual.field_name == qualified.field_name,
                actual.sha256 == qualified.sha256,
            ),
        )
        .where(or_(recorded.owner_key.is_(None), recorded.critical.is_distinct_from(expected_flag)))
        .order_by(actual.owner_table, actual.owner_key, actual.field_name)
    )
    problem = conn.execute(mismatch.limit(1)).one_or_none()
    if problem is not None:
        raise FieldAssociationError(*problem)


@dataclass(frozen=True, slots=True)
class PayloadAttribution:
    namespace: str
    holder: HolderKey
    sha256: str
    incarnation: int
    critical: bool
    retirement_id: str | None


def iter_attributions_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    sha256: str,
    include_history: bool = False,
) -> Iterator[PayloadAttribution]:
    """Report current claims once per holder and incarnation, independent of due status.

    Historical rows are opt-in for audit. They use the frozen retirement
    decision even after the digest has been reinstalled at another incarnation.
    """
    from elspeth.core.payload_ledger.retirement import matches_retirement_decision_on

    _check_digest(sha256)
    _snapshot(conn, binding)
    c, a, d, o, f, t = claims.c, attempts.c, digests.c, obligations.c, fields.c, receipts.c
    critical = (
        select(f.publication_id)
        .join_from(
            fields,
            obligations,
            and_(
                f.publication_id == o.publication_id,
                f.namespace == o.namespace,
                f.sha256 == o.sha256,
                f.incarnation == o.incarnation,
            ),
        )
        .where(
            o.namespace == c.namespace,
            o.kind == c.kind,
            o.holder_id == c.holder_id,
            o.generation == c.generation,
            o.sha256 == c.sha256,
            o.incarnation == c.incarnation,
            o.retirement_id.is_(None),
            f.retirement_id.is_(None),
            f.critical.is_(True),
        )
    )
    current = (
        select(c.kind, c.holder_id, c.generation, c.incarnation, critical.exists().label("critical"), c.retirement_id)
        .join_from(
            claims,
            attempts,
            and_(
                c.attempt_id == a.attempt_id,
                c.kind == a.kind,
                c.holder_id == a.holder_id,
                c.generation == a.generation,
                c.namespace == a.namespace,
                c.state == a.state,
            ),
        )
        .join(digests, and_(d.namespace == c.namespace, d.sha256 == c.sha256, d.incarnation == c.incarnation))
        .where(
            c.namespace == binding.namespace,
            c.sha256 == sha256,
            c.protection_ended_by.is_(None),
            c.retirement_id.is_(None),
            a.state.in_((PayloadAttemptState.SEALED, PayloadAttemptState.PENDING)),
            d.state == PayloadDigestState.ACTIVE,
        )
        .distinct()
    )
    historical = select(t.kind, t.holder_id, t.generation, t.incarnation, t.critical, t.retirement_id).where(
        t.namespace == binding.namespace,
        t.sha256 == sha256,
    )
    evidence = (union_all(current, historical) if include_history else current).subquery()
    query = select(evidence).order_by(evidence.c.kind, evidence.c.holder_id, evidence.c.generation, evidence.c.incarnation)
    with conn.execute(query.execution_options(yield_per=_PAGE)) as records:
        for row in records:
            if row.retirement_id is not None and not matches_retirement_decision_on(conn, binding, retirement_id=row.retirement_id):
                raise PayloadEvidenceError("Historical attribution lacks its exact retirement decision")
            holder = HolderKey(PayloadHolderKind(row.kind), row.holder_id, row.generation)
            yield PayloadAttribution(binding.namespace, holder, sha256, row.incarnation, row.critical, row.retirement_id)
