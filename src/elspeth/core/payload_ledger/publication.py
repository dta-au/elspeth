"""Publish checked payload dependencies in the owning DML transaction.

The publication manifest, column associations and source declarations are
independent witnesses. The compact undirected graph can be traversed without
scanning every past operation that reported the same directed link.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched
from typing import TypedDict

from sqlalchemy import ColumnElement, Connection, RowMapping, and_, literal, or_, select, tuple_

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import SealedAttempt
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadAssociation,
    PayloadAuthority,
    PayloadBinding,
    PayloadHolderKind,
    PayloadPublicationError,
    PayloadRunMode,
    UsePin,
    _digest,
    _text,
)
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import (
    PayloadClaimState,
    PayloadDeclarationKind,
    PayloadDueState,
    PayloadEdgeRole,
    PayloadHolderState,
    runs_table,
)
from elspeth.core.landscape.schema import payload_adjacency_table as adjacency
from elspeth.core.landscape.schema import payload_associations_table as columns
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_declarations_table as declarations
from elspeth.core.landscape.schema import payload_edges_table as edges
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.landscape.schema import payload_topology_table as topology
from elspeth.core.payload_ledger.admission import RunAdmissionResult
from elspeth.core.payload_ledger.attempts import require_seals_on
from elspeth.core.payload_ledger.authority import _require_writer, require_authority_on
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.bulk_rows import PackedRows, SharedValue, pack_rows, unpack

_PAGE = 100
PUBLICATION_RECEIPT_PAGE_SIZE = 100
# Rows of recorded evidence that one statement compares.
_COMPARED_ROWS = 1000
# Even when the driver's default is higher, an individual SQLite connection
# can have the traditional 999-variable limit. Each obligation binds all columns.
_OBLIGATION_BATCH = min(_PAGE, 999 // len(obligations.c))
_PUBLICATION_BATCH = min(_PAGE, 999 // len(publications.c))


class PayloadPublicationDiscrepancy(PayloadPublicationError):
    """The independent publication witnesses disagree under namespace arbitration."""


@dataclass(frozen=True, slots=True)
class SourceLoadDeclaration:
    """The metadata, embedded snapshot child and any required classification input."""

    metadata_sha256: str | None
    snapshot_child_sha256: str | None = None
    classification_input_sha256: str | None = None

    def __post_init__(self) -> None:
        for key in (self.metadata_sha256, self.snapshot_child_sha256, self.classification_input_sha256):
            if key is not None:
                _digest(key)
                if self.metadata_sha256 is None:
                    raise PayloadPublicationError("A source dependency edge requires metadata")

    def matches_associations(self, associations: Sequence[PayloadAssociation]) -> bool:
        """Match each declared role to its exact direct or embedded field."""
        by_field: dict[str, str] = {}
        for association in associations:
            name = association.field_name
            if name in ("output_data_ref", "source_snapshot_ref", "input_data_ref"):
                if name in by_field:
                    return False
                by_field[name] = association.sha256
        metadata = by_field["output_data_ref"] if "output_data_ref" in by_field else None
        child = by_field["source_snapshot_ref"] if "source_snapshot_ref" in by_field else None
        if metadata != self.metadata_sha256 or child != self.snapshot_child_sha256:
            return False
        # Without a snapshot child the authenticated input distinguishes a
        # non-snapshot operation from missing snapshot metadata.
        if self.classification_input_sha256 is not None or (metadata is not None and child is None):
            source_input = by_field["input_data_ref"] if "input_data_ref" in by_field else None
            return source_input == self.classification_input_sha256
        return True


@dataclass(frozen=True, slots=True)
class PayloadObligation:
    sha256: str
    incarnation: int
    attempt_id: str
    critical: bool


@dataclass(frozen=True, slots=True)
class PublicationReceipt:
    """Exact immutable identity for confirming a caller's commit, without granting authority."""

    publication_id: str
    namespace: str
    holder: HolderKey
    operation_id: str
    owner_table: str
    owner_key: str
    obligations: tuple[PayloadObligation, ...]
    associations: tuple[PayloadAssociation, ...]
    source_load: SourceLoadDeclaration | None

    @property
    def manifest_hash(self) -> str:
        source = self.source_load
        return stable_hash(
            {
                "publication": (self.publication_id, self.namespace, self.operation_id),
                "holder": (self.holder.kind.value, self.holder.holder_id, str(self.holder.generation)),
                "owner": (self.owner_table, self.owner_key),
                "obligations": [(m.sha256, str(m.incarnation), m.attempt_id, m.critical) for m in self.obligations],
                "associations": [(a.field_name, a.sha256, a.critical) for a in self.associations],
                "source_load": None
                if source is None
                else (source.metadata_sha256, source.snapshot_child_sha256, source.classification_input_sha256),
            }
        )


@dataclass(frozen=True, slots=True, order=True)
class PayloadNeighbor:
    sha256: str
    incarnation: int

    def __post_init__(self) -> None:
        _digest(self.sha256)
        if type(self.incarnation) is not int or not 1 <= self.incarnation < 2**63:
            raise PayloadPublicationError("Invalid publication incarnation")


@dataclass(frozen=True, slots=True)
class NeighborPage:
    neighbors: tuple[PayloadNeighbor, ...]
    next_sha256: str | None
    revision: int
    discrepancy: bool


@dataclass(frozen=True, slots=True)
class ProvenancePage:
    next_publication_id: str | None
    discrepancy: bool
    neighbors: tuple[PayloadNeighbor, ...]


def prepare_receipt(
    binding: PayloadBinding,
    authority: PayloadAuthority,
    *,
    publication_id: str,
    operation_id: str,
    owner_table: str,
    owner_key: str,
    seals: tuple[SealedAttempt, ...],
    associations: tuple[PayloadAssociation, ...],
    source_load: SourceLoadDeclaration | None,
) -> PublicationReceipt:
    """Describe one exact publication for a new write or an independent readback."""
    if not isinstance(binding, PayloadBinding) or not isinstance(authority, PayloadAuthority):
        raise PayloadPublicationError("Expected a payload binding and holder authority")
    _text(publication_id, 64)
    _text(operation_id, 128)
    _text(owner_table, 64)
    _text(owner_key)
    if type(associations) is not tuple or any(not isinstance(a, PayloadAssociation) for a in associations):
        raise PayloadPublicationError("Expected a tuple of payload associations")
    if len({(a.field_name, a.sha256) for a in associations}) != len(associations):
        raise PayloadPublicationError("Duplicate payload association")
    if source_load is not None:
        if not isinstance(source_load, SourceLoadDeclaration) or owner_table != "operations":
            raise PayloadPublicationError("Source declarations belong to source operations")
        if not source_load.matches_associations(associations):
            raise PayloadPublicationError("Source declaration disagrees with the operation fields")
    if type(seals) is not tuple or any(not isinstance(seal, SealedAttempt) or seal.authority != authority for seal in seals):
        raise PayloadPublicationError("Expected current seals belonging to the publishing authority")
    required = {a.sha256 for a in associations}
    critical = {a.sha256 for a in associations if a.critical}
    members = [PayloadObligation(m.sha256, m.incarnation, seal.attempt_id, m.sha256 in critical) for seal in seals for m in seal.members]
    if len(required) != len(members) or {m.sha256 for m in members} != required:
        raise PayloadPublicationError("Expected exact sealed coverage of the publication")
    return PublicationReceipt(
        publication_id,
        binding.namespace,
        authority.holder,
        operation_id,
        owner_table,
        owner_key,
        tuple(sorted(members, key=lambda m: m.sha256)),
        tuple(sorted(associations, key=lambda a: (a.field_name, a.sha256))),
        source_load,
    )


def require_derived_receipt(
    receipt: PublicationReceipt, binding: PayloadBinding, authority: PayloadAuthority, seals: tuple[SealedAttempt, ...]
) -> None:
    """The receipt must be exactly the one its own identity, associations and seals give under this authority."""
    derived = prepare_receipt(
        binding,
        authority,
        publication_id=receipt.publication_id,
        operation_id=receipt.operation_id,
        owner_table=receipt.owner_table,
        owner_key=receipt.owner_key,
        seals=seals,
        associations=receipt.associations,
        source_load=receipt.source_load,
    )
    if derived != receipt:
        raise PayloadPublicationError("Unexpected RUN publication receipt")


class _HeaderRow(TypedDict):
    publication_id: str
    namespace: str
    kind: PayloadHolderKind
    holder_id: str
    generation: int
    operation_id: str
    owner_table: str
    owner_key: str
    manifest_hash: str
    member_count: int


class _ObligationRow(TypedDict):
    publication_id: str
    namespace: str
    sha256: str
    incarnation: int
    attempt_id: str
    kind: PayloadHolderKind
    holder_id: str
    generation: int
    critical: bool
    retirement_id: None
    settled_by: None


class _AssociationRow(TypedDict):
    publication_id: str
    namespace: str
    field_name: str
    sha256: str
    incarnation: int
    critical: bool
    retirement_id: None


class _DeclarationRow(TypedDict):
    publication_id: str
    operation_id: str
    kind: PayloadDeclarationKind
    metadata_sha256: str | None
    snapshot_child_sha256: str | None
    classification_input_sha256: str | None
    edge_count: int


class _EdgeRow(TypedDict):
    publication_id: str
    namespace: str
    role: PayloadEdgeRole
    left_sha256: str
    left_incarnation: int
    right_sha256: str
    right_incarnation: int
    retirement_id: None
    settled_by: None


type _Pair = tuple[PayloadNeighbor, PayloadNeighbor]


@dataclass(slots=True)
class _Projection:
    """Transaction-local SQL parameters rebuilt from the immutable receipt for each write or readback."""

    members: list[_ObligationRow]
    fields: list[_AssociationRow]
    declaration: _DeclarationRow
    links: list[_EdgeRow]
    pairs: set[_Pair]


def _project(receipt: PublicationReceipt) -> _Projection:
    holder = receipt.holder
    namespace = receipt.namespace
    publication_id = receipt.publication_id
    versions = {m.sha256: m.incarnation for m in receipt.obligations}
    members: list[_ObligationRow] = [
        {
            "publication_id": publication_id,
            "namespace": namespace,
            "sha256": m.sha256,
            "incarnation": m.incarnation,
            "attempt_id": m.attempt_id,
            "kind": holder.kind,
            "holder_id": holder.holder_id,
            "generation": holder.generation,
            "critical": m.critical,
            "retirement_id": None,
            "settled_by": None,
        }
        for m in receipt.obligations
    ]
    fields: list[_AssociationRow] = [
        {
            "publication_id": publication_id,
            "namespace": namespace,
            "field_name": a.field_name,
            "sha256": a.sha256,
            "incarnation": versions[a.sha256],
            "critical": a.critical,
            "retirement_id": None,
        }
        for a in receipt.associations
    ]
    links: list[_EdgeRow] = []
    pairs: set[_Pair] = set()
    source = receipt.source_load
    if source is not None and source.metadata_sha256 is not None:
        metadata = source.metadata_sha256
        left = PayloadNeighbor(metadata, versions[metadata])
        for role, target in (
            (PayloadEdgeRole.SNAPSHOT_CHILD, source.snapshot_child_sha256),
            (PayloadEdgeRole.CLASSIFICATION_INPUT, source.classification_input_sha256),
        ):
            if target is None:
                continue
            right = PayloadNeighbor(target, versions[target])
            links.append(
                {
                    "publication_id": publication_id,
                    "namespace": namespace,
                    "role": role,
                    "left_sha256": metadata,
                    "left_incarnation": left.incarnation,
                    "right_sha256": target,
                    "right_incarnation": right.incarnation,
                    "retirement_id": None,
                    "settled_by": None,
                }
            )
            if left != right:
                pairs.add((min(left, right), max(left, right)))
    return _Projection(members, fields, _declaration(receipt, edge_count=len(links)), links, pairs)


def _declaration(receipt: PublicationReceipt, *, edge_count: int) -> _DeclarationRow:
    source = receipt.source_load
    return {
        "publication_id": receipt.publication_id,
        "operation_id": receipt.operation_id,
        "kind": PayloadDeclarationKind.PLAIN if source is None else PayloadDeclarationKind.SOURCE_LOAD,
        "metadata_sha256": None if source is None else source.metadata_sha256,
        "snapshot_child_sha256": None if source is None else source.snapshot_child_sha256,
        "classification_input_sha256": None if source is None else source.classification_input_sha256,
        "edge_count": edge_count,
    }


def _same_rows(
    observed: Sequence[RowMapping],
    expected: Sequence[_ObligationRow | _AssociationRow | _DeclarationRow | _EdgeRow],
) -> bool:
    # Compare the complete projection without depending on RETURNING order.
    return len(observed) == len(expected) and {frozenset(r.items()) for r in observed} == {frozenset(r.items()) for r in expected}


def _digest_ranges[T: (_ObligationRow, _AssociationRow)](expected: list[T]) -> Iterator[tuple[str | None, str | None, list[T]]]:
    """Split expected rows into adjacent digest ranges, so that no statement grows with the publication.

    A range is open at its start and closed at its end. The first has no
    start and the last no end, so an unexpected row falls into one of them.
    All rows of one digest stay together.
    """
    if len(expected) <= _COMPARED_ROWS:
        yield None, None, expected
        return
    ordered = sorted(expected, key=lambda row: row["sha256"])
    start, after = 0, None
    while start < len(ordered):
        end = min(start + _COMPARED_ROWS, len(ordered))
        while end < len(ordered) and ordered[end]["sha256"] == ordered[end - 1]["sha256"]:
            end += 1
        last = ordered[end - 1]["sha256"]
        yield after, last if end < len(ordered) else None, ordered[start:end]
        start, after = end, last


def _within(digest: ColumnElement[str], after: str | None, last: str | None) -> tuple[ColumnElement[bool], ...]:
    return tuple(
        bound for bound in (None if after is None else digest > after, None if last is None else digest <= last) if bound is not None
    )


def _header(receipt: PublicationReceipt) -> _HeaderRow:
    """The stored row of this publication, except for its time."""
    return {
        "publication_id": receipt.publication_id,
        "namespace": receipt.namespace,
        "kind": receipt.holder.kind,
        "holder_id": receipt.holder.holder_id,
        "generation": receipt.holder.generation,
        "operation_id": receipt.operation_id,
        "owner_table": receipt.owner_table,
        "owner_key": receipt.owner_key,
        "manifest_hash": receipt.manifest_hash,
        "member_count": len(receipt.obligations),
    }


def _same_header(row: RowMapping | None, header: _HeaderRow) -> bool:
    return row is not None and all(row[name] == value for name, value in header.items())


@dataclass(frozen=True, slots=True)
class _PairState:
    revision: int
    settled: bool


def _pair_state(conn: Connection, namespace: str, pair: _Pair) -> _PairState | None:
    left, right = pair
    row = conn.execute(
        select(adjacency.c.revision, adjacency.c.retired_by).where(
            adjacency.c.namespace == namespace,
            adjacency.c.left_sha256 == left.sha256,
            adjacency.c.left_incarnation == left.incarnation,
            adjacency.c.right_sha256 == right.sha256,
            adjacency.c.right_incarnation == right.incarnation,
        )
    ).one_or_none()
    if row is None:
        return None
    return _PairState(row.revision, row.retired_by is not None)


def _has_witness(conn: Connection, namespace: str, pair: _Pair) -> bool:
    # A due edge stays independently visible until its exact group settles.
    # Each orientation is a bounded probe of the unsettled edge index.
    for left, right in (pair, pair[::-1]):
        if (
            conn.scalar(
                select(edges.c.publication_id)
                .where(
                    edges.c.namespace == namespace,
                    edges.c.left_sha256 == left.sha256,
                    edges.c.left_incarnation == left.incarnation,
                    edges.c.right_sha256 == right.sha256,
                    edges.c.right_incarnation == right.incarnation,
                    edges.c.settled_by.is_(None),
                )
                .limit(1)
            )
            is not None
        ):
            return True
    return False


def _connect_on(conn: Connection, namespace: str, pairs: set[_Pair]) -> None:
    """Advance the namespace revision once if any new structural pair is needed."""
    if not pairs:
        return
    previous = conn.scalar(select(topology.c.revision).where(topology.c.namespace == namespace).with_for_update())
    new: list[_Pair] = []
    for pair in sorted(pairs):
        installed = _pair_state(conn, namespace, pair)
        if installed is not None and installed.settled:
            raise PayloadPublicationDiscrepancy("The exact adjacency has already settled")
        if (installed is not None) != _has_witness(conn, namespace, pair):
            raise PayloadPublicationDiscrepancy("Payload adjacency and unsettled provenance disagree")
        if installed is None:
            new.append(pair)
        elif previous is None or previous < installed.revision:
            raise PayloadPublicationDiscrepancy("Payload adjacency exceeds the current topology revision")
    if not new:
        return
    if previous is None:
        revision = 1
        row = conn.execute(
            topology.insert().values(namespace=namespace, revision=revision).returning(topology.c.namespace, topology.c.revision)
        ).one_or_none()
        if row is None or tuple(row) != (namespace, revision):
            raise PayloadPublicationError("Expected the first topology revision")
    else:
        revision = previous + 1
        changed = conn.execute(
            topology.update().where(topology.c.namespace == namespace, topology.c.revision == previous).values(revision=revision)
        )
        if changed.rowcount != 1:
            raise PayloadPublicationError("Expected one new topology revision")
    for left, right in new:
        added = conn.execute(
            adjacency.insert()
            .values(
                namespace=namespace,
                left_sha256=left.sha256,
                left_incarnation=left.incarnation,
                right_sha256=right.sha256,
                right_incarnation=right.incarnation,
                revision=revision,
            )
            .returning(adjacency)
        ).one_or_none()
        if added is None or tuple(added) != (namespace, left.sha256, left.incarnation, right.sha256, right.incarnation, revision, None):
            raise PayloadPublicationError("Expected the exact new adjacency")


def _matching_claim() -> ColumnElement[bool]:
    """Corroborate the obligation with its exact member and disposition."""
    claim, member = claims.c, obligations.c
    return (
        select(claim.attempt_id)
        .where(
            claim.namespace == member.namespace,
            claim.sha256 == member.sha256,
            claim.kind == member.kind,
            claim.holder_id == member.holder_id,
            claim.generation == member.generation,
            claim.attempt_id == member.attempt_id,
            claim.incarnation == member.incarnation,
            claim.state == PayloadClaimState.SEALED,
            claim.retirement_id.is_not_distinct_from(member.retirement_id),
        )
        .exists()
    )


def matches_publication_on(conn: Connection, receipt: PublicationReceipt) -> bool:
    """Confirm an exact commit by independently checking its current projection.

    Receipt matching is a read-only observation. Any new operation needs a
    fresh authority, protection and seal check on its own transaction.
    """
    return matches_publication_page_on(conn, (receipt,))


def matches_publication_page_on(conn: Connection, receipts: tuple[PublicationReceipt, ...]) -> bool:
    """Confirm a bounded page in one transaction, retaining each row's publication identity."""
    if not conn.in_transaction() or not all(isinstance(receipt, PublicationReceipt) for receipt in receipts):
        raise PayloadPublicationError("Publication confirmation requires a transaction and an exact receipt")
    keys = tuple(receipt.publication_id for receipt in receipts)
    if not 1 <= len(keys) <= PUBLICATION_RECEIPT_PAGE_SIZE or len(set(keys)) != len(keys):
        raise PayloadPublicationError("Expected a bounded page of distinct publication receipts")
    recorded = {
        row["publication_id"]: row for row in conn.execute(select(publications).where(publications.c.publication_id.in_(keys))).mappings()
    }
    if len(recorded) != len(keys) or any(not _same_header(recorded[receipt.publication_id], _header(receipt)) for receipt in receipts):
        return False
    projected = tuple(_project(receipt) for receipt in receipts)
    if not _same_rows(
        conn.execute(select(declarations).where(declarations.c.publication_id.in_(keys))).mappings().all(),
        [rows.declaration for rows in projected],
    ):
        return False
    for after, last, members in _digest_ranges([member for rows in projected for member in rows.members]):
        held = (obligations.c.publication_id.in_(keys), *_within(obligations.c.sha256, after, last))
        if not _same_rows(conn.execute(select(obligations).where(*held).limit(len(members) + 1)).mappings().all(), members):
            return False
        if members and conn.scalar(select(obligations.c.sha256).where(*held, ~_matching_claim()).limit(1)) is not None:
            return False
    for after, last, fields in _digest_ranges([field for rows in projected for field in rows.fields]):
        named = (columns.c.publication_id.in_(keys), *_within(columns.c.sha256, after, last))
        if not _same_rows(conn.execute(select(columns).where(*named).limit(len(fields) + 1)).mappings().all(), fields):
            return False
    links = [link for rows in projected for link in rows.links]
    if not _same_rows(conn.execute(select(edges).where(edges.c.publication_id.in_(keys)).limit(len(links) + 1)).mappings().all(), links):
        return False
    for receipt, rows in zip(receipts, projected, strict=True):
        if not rows.pairs:
            continue
        current = conn.scalar(select(topology.c.revision).where(topology.c.namespace == receipt.namespace))
        for pair in rows.pairs:
            installed = _pair_state(conn, receipt.namespace, pair)
            if current is None or installed is None or installed.settled or installed.revision > current:
                return False
    return True


def require_prior_publication_on(conn: Connection, receipt: PublicationReceipt) -> None:
    """Confirm a previous publication under newly verified seals after restart.

    Only the original attempt IDs come from history. The immutable manifest
    must corroborate those IDs and the exact current holder, owner, roles,
    criticality, digest incarnations and source declaration independently.
    This comparison grants no authority. The caller checks fresh seals first.
    """
    require_prior_publication_page_on(conn, (receipt,))


def require_prior_publication_page_on(conn: Connection, receipts: tuple[PublicationReceipt, ...]) -> None:
    """Confirm a bounded page of previous publications, each against its own members."""
    members = obligations.c
    original: dict[str, dict[str, str]] = {receipt.publication_id: {} for receipt in receipts}
    for row in conn.execute(
        select(members.publication_id, members.sha256, members.attempt_id)
        .where(members.publication_id.in_(tuple(original)))
        .limit(sum(len(receipt.obligations) for receipt in receipts) + 1)
    ):
        original[row.publication_id][row.sha256] = row.attempt_id
    if any(original[receipt.publication_id].keys() != {member.sha256 for member in receipt.obligations} for receipt in receipts):
        raise PayloadPublicationDiscrepancy("Payload members differ from the prior publication")
    prior = tuple(
        replace(
            receipt,
            obligations=tuple(
                replace(member, attempt_id=original[receipt.publication_id][member.sha256]) for member in receipt.obligations
            ),
        )
        for receipt in receipts
    )
    if not matches_publication_page_on(conn, prior):
        raise PayloadPublicationDiscrepancy("Payload does not match the prior publication")


@dataclass(frozen=True, slots=True)
class StagedPublication:
    """The publication of a run header with all of its rows, packed before the writer of the header opens."""

    receipt: PublicationReceipt
    seals: tuple[SealedAttempt, ...]
    header: _HeaderRow
    obligations: PackedRows
    associations: PackedRows


def prepare_staging(
    binding: PayloadBinding,
    authority: PayloadAuthority,
    *,
    publication_id: str,
    operation_id: str,
    owner_table: str,
    owner_key: str,
    seals: tuple[SealedAttempt, ...],
    associations: tuple[PayloadAssociation, ...],
) -> StagedPublication:
    receipt = prepare_receipt(
        binding,
        authority,
        publication_id=publication_id,
        operation_id=operation_id,
        owner_table=owner_table,
        owner_key=owner_key,
        seals=seals,
        associations=associations,
        source_load=None,
    )
    holder = receipt.holder
    shared = (SharedValue("publication_id", receipt.publication_id), SharedValue("namespace", receipt.namespace))
    owner = (SharedValue("kind", holder.kind), SharedValue("holder_id", holder.holder_id), SharedValue("generation", holder.generation))
    versions = {m.sha256: m.incarnation for m in receipt.obligations}
    return StagedPublication(
        receipt,
        seals,
        _header(receipt),
        pack_rows(
            shared + owner,
            ("sha256", "incarnation", "attempt_id", "critical"),
            ((m.sha256, m.incarnation, m.attempt_id, m.critical) for m in receipt.obligations),
        ),
        pack_rows(
            shared,
            ("field_name", "sha256", "incarnation", "critical"),
            ((a.field_name, a.sha256, versions[a.sha256], a.critical) for a in receipt.associations),
        ),
    )


def _insert_headers_on(conn: Connection, headers: Sequence[_HeaderRow], now: datetime) -> None:
    """Insert each publication, and compare the stored row."""
    # SQLite returns stored UTC timestamps without a timezone.
    stamp = now.replace(tzinfo=None) if conn.dialect.name == "sqlite" else now
    for page in batched(headers, _PUBLICATION_BATCH, strict=False):
        stored = {
            row["publication_id"]: row
            for row in conn.execute(
                publications.insert().returning(publications), [{**header, "published_at": now} for header in page]
            ).mappings()
        }
        if len(stored) != len(page):
            raise PayloadPublicationError("Expected one exact payload publication")
        for header in page:
            row = stored.get(header["publication_id"])
            if row is None or not _same_header(row, header) or row["published_at"] != stamp:
                raise PayloadPublicationError("Expected one exact payload publication")


def _insert_declarations_on(conn: Connection, rows: Iterable[_DeclarationRow]) -> None:
    for page in batched(rows, _PAGE, strict=False):
        declared = conn.execute(declarations.insert().returning(declarations), list(page)).mappings().all()
        if not _same_rows(declared, page):
            raise PayloadPublicationError("Incomplete payload declaration evidence")


def _write_staged_on(conn: Connection, publication: StagedPublication, now: datetime) -> None:
    """Insert the publication of a run header, whose rows are as many as the run takes over.

    They were packed before the writer opened. The new rows are counted here. The
    leader compares each of them with the receipt when it activates the run,
    outside this writer.
    """
    _insert_headers_on(conn, (publication.header,), now)
    members, fields = publication.obligations, publication.associations
    inserted = 0
    for rows in unpack(conn.dialect, obligations, members):
        statement = obligations.insert().from_select(members.columns, rows)
        inserted += conn.execute(statement.execution_options(preserve_rowcount=True)).rowcount
    if inserted != members.count:
        raise PayloadPublicationError("Incomplete payload obligations of a RUN header")
    inserted = 0
    for rows in unpack(conn.dialect, columns, fields):
        statement = columns.insert().from_select(fields.columns, rows)
        inserted += conn.execute(statement.execution_options(preserve_rowcount=True)).rowcount
    if inserted != fields.count:
        raise PayloadPublicationError("Incomplete payload associations of a RUN header")
    _insert_declarations_on(conn, (_declaration(publication.receipt, edge_count=0),))


def _write_on(conn: Connection, receipts: Sequence[PublicationReceipt], now: datetime) -> None:
    """Insert a page of distinct publications. Every stored row is compared with the receipt it came from."""
    projected = [_project(receipt) for receipt in receipts]
    _insert_headers_on(conn, [_header(receipt) for receipt in receipts], now)
    for member_page in batched((member for rows in projected for member in rows.members), _OBLIGATION_BATCH, strict=False):
        admitted = conn.execute(obligations.insert().returning(obligations), list(member_page)).mappings().all()
        if not _same_rows(admitted, member_page):
            raise PayloadPublicationError("Incomplete payload obligation evidence")
    for field_page in batched((field for rows in projected for field in rows.fields), _PAGE, strict=False):
        associated = conn.execute(columns.insert().returning(columns), list(field_page)).mappings().all()
        if not _same_rows(associated, field_page):
            raise PayloadPublicationError("Incomplete payload association evidence")
    _insert_declarations_on(conn, (rows.declaration for rows in projected))
    for receipt, rows in zip(receipts, projected, strict=True):
        if rows.links:
            # Check older independent witnesses before adding this operation's
            # provenance. A new publication must never paper over a missing pair.
            _connect_on(conn, receipt.namespace, rows.pairs)
            linked = conn.execute(edges.insert().returning(edges), rows.links).mappings().all()
            if not _same_rows(linked, rows.links):
                raise PayloadPublicationError("Incomplete payload edge evidence")


def write_publications_on(conn: Connection, receipts: Sequence[PublicationReceipt], now: datetime) -> None:
    """Insert a page of publications whose authority and seals the caller has already proven in this transaction."""
    _write_on(conn, receipts, now)


def _require_active_on(conn: Connection, namespace: str, holder: HolderKey, now: datetime) -> None:
    owner = holders.c
    active = (
        owner.namespace == namespace,
        owner.kind == holder.kind,
        owner.holder_id == holder.holder_id,
        owner.generation == holder.generation,
        owner.state == PayloadHolderState.ACTIVE,
    )
    if holder.kind is PayloadHolderKind.RUN:
        run = runs_table.c
        exact = (
            select(owner.generation)
            .join_from(
                holders,
                runs_table,
                and_(run.run_id == owner.holder_id, run.payload_generation == owner.generation),
            )
            .where(*active, run.payload_mode == PayloadRunMode.RUNNABLE, run.payloads_purged_at.is_(None))
        )
    else:
        grant = grants.c
        exact = (
            select(owner.generation)
            .join_from(
                holders,
                grants,
                and_(
                    grant.namespace == owner.namespace,
                    grant.kind == owner.kind,
                    grant.holder_id == owner.holder_id,
                    grant.generation == owner.generation,
                    grant.expires_at == owner.expires_at,
                ),
            )
            .where(*active, grant.closed_at.is_(None), grant.expires_at > now)
        )
    if conn.scalar(exact) != holder.generation:
        raise PayloadPublicationError("Expected a live published RUN or SHARE holder")


def _publish_on(
    conn: Connection,
    binding: PayloadBinding,
    authority: PayloadAuthority,
    page: Sequence[tuple[PublicationReceipt, tuple[SealedAttempt, ...]]],
) -> None:
    """Publish a page of distinct operations of one holder. Each keeps its own publication and evidence."""
    receipts = {receipt.publication_id: receipt for receipt, _ in page}
    operations = {receipt.operation_id: receipt for receipt in receipts.values()}
    holder = authority.holder
    if (
        not 1 <= len(page) <= PUBLICATION_RECEIPT_PAGE_SIZE
        or len(operations) != len(page)
        or (len(page) > 1 and holder.kind is not PayloadHolderKind.RUN)
        or any(receipt.holder != holder for receipt in receipts.values())
    ):
        raise PayloadPublicationError("Expected a bounded page of distinct publications")
    seals = tuple({seal.attempt_id: seal for _, held in page for seal in held}.values())
    if seals:
        # Exact coverage includes every field and both endpoints. The seal
        # check locks the active incarnations and checks freeze and issuance
        # in bounded batches while retaining the namespace lock.
        now = require_seals_on(conn, binding, authority, seals)
    else:
        now = require_authority_on(conn, binding, authority)
    _require_active_on(conn, binding.namespace, holder, now)
    request = and_(
        publications.c.kind == holder.kind,
        publications.c.holder_id == holder.holder_id,
        publications.c.generation == holder.generation,
    )
    if holder.kind is PayloadHolderKind.RUN:
        request = and_(request, publications.c.operation_id.in_(tuple(operations)))
    prior: dict[str, PublicationReceipt] = {}
    for identity, operation in conn.execute(
        select(publications.c.publication_id, publications.c.operation_id).where(
            or_(request, publications.c.publication_id.in_(tuple(receipts)))
        )
    ):
        # The row must be the same publication of the same operation. A share has only one publication.
        if identity not in receipts or receipts[identity].operation_id != operation:
            raise PayloadPublicationDiscrepancy("Conflicting publication identity or prior evidence")
        prior[identity] = receipts[identity]
    if prior and not matches_publication_page_on(conn, tuple(prior.values())):
        raise PayloadPublicationDiscrepancy("Conflicting publication identity or prior evidence")
    fresh = [receipt for identity, receipt in receipts.items() if identity not in prior]
    if fresh:
        with conn.begin_nested():
            _write_on(conn, fresh, now)


def publish_on(
    conn: Connection,
    binding: PayloadBinding,
    authority: PayloadAuthority,
    *,
    publication_id: str,
    operation_id: str,
    owner_table: str,
    owner_key: str,
    seals: tuple[SealedAttempt, ...],
    associations: tuple[PayloadAssociation, ...],
    source_load: SourceLoadDeclaration | None,
    expected_receipt: PublicationReceipt | None = None,
) -> PublicationReceipt:
    """Publish one exact active RUN or SHARE dependency set beside its owning DML."""
    receipt = prepare_receipt(
        binding,
        authority,
        publication_id=publication_id,
        operation_id=operation_id,
        owner_table=owner_table,
        owner_key=owner_key,
        seals=seals,
        associations=associations,
        source_load=source_load,
    )
    if expected_receipt is not None and receipt != expected_receipt:
        raise PayloadPublicationError("Unexpected RUN publication receipt")
    _publish_on(conn, binding, authority, ((receipt, seals),))
    return receipt


def publish_receipt_page_on(
    conn: Connection,
    binding: PayloadBinding,
    authority: PayloadAuthority,
    page: Sequence[tuple[PublicationReceipt, tuple[SealedAttempt, ...]]],
) -> None:
    """Publish a bounded page of one active RUN's operations beside their owning DML, with the checks of :func:`publish_on`."""
    for receipt, seals in page:
        require_derived_receipt(receipt, binding, authority, seals)
    _publish_on(conn, binding, authority, page)


def store_staged_rows_on(
    conn: Connection, binding: PayloadBinding, authority: PayloadAuthority, publication: StagedPublication, *, source_pin: UsePin | None
) -> None:
    """Store the rows of a RUN header before its admission takes the lock that every payload writer needs.

    A replay publishes every payload of its source, and PostgreSQL lets others
    write payloads until the admission locks the namespace. The source and the
    reservation are locked first, in the order of the admission. The admission
    then decides under all locks whether each payload is still held. Nobody
    sees these rows before the commit of the header.

    A RUN that was admitted before, or whose reservation has ended, gets no
    rows here. Its admission says so.
    """
    from elspeth.core.payload_ledger.pins import lock_source_and_target_on

    holder, h, p = authority.holder, holders.c, publications.c
    if not isinstance(publication, StagedPublication) or publication.receipt.holder != holder:
        raise PayloadPublicationError("Expected the prepared publication of this reservation")
    _require_writer(conn, binding)
    if source_pin is not None:
        lock_source_and_target_on(conn, binding, source_pin, target=holder)
    state = conn.scalar(
        select(h.state)
        .where(
            h.namespace == binding.namespace,
            h.kind == holder.kind,
            h.holder_id == holder.holder_id,
            h.generation == holder.generation,
            h.reservation_id == authority.reservation_id,
        )
        .with_for_update()
    )
    if state != PayloadHolderState.STAGING:
        return
    earlier = or_(
        p.publication_id == publication.receipt.publication_id,
        and_(p.kind == holder.kind, p.holder_id == holder.holder_id, p.generation == holder.generation),
    )
    if conn.scalar(select(p.publication_id).where(earlier).limit(1)) is not None:
        raise PayloadPublicationDiscrepancy("Conflicting publication identity or prior evidence")
    with conn.begin_nested():
        _write_staged_on(conn, publication, read_landscape_decision_time(conn))


def publish_staging_on(
    conn: Connection, binding: PayloadBinding, authority: PayloadAuthority, *, admission: RunAdmissionResult, publication: StagedPublication
) -> PublicationReceipt:
    """Accept the stored rows of a RUN header only inside its admission, which has checked every seal under its locks."""
    if not isinstance(admission, RunAdmissionResult) or not isinstance(publication, StagedPublication):
        raise PayloadPublicationError("Expected the current RUN admission and its prepared publication")
    admission.require_staging_on(conn, binding, authority, publication.seals)
    p, holder = publications.c, authority.holder
    stored = (
        conn.execute(select(publications).where(p.kind == holder.kind, p.holder_id == holder.holder_id, p.generation == holder.generation))
        .mappings()
        .all()
    )
    if len(stored) != 1 or not _same_header(stored[0], publication.header):
        raise PayloadPublicationError("Expected the stored rows of this RUN header and no others")
    return publication.receipt


def _witnesses_on(
    conn: Connection,
    namespace: str,
    origin: PayloadNeighbor,
    after_sha256: str | None,
    size: int,
    *,
    reverse: bool,
) -> set[PayloadNeighbor]:
    """Seek past a whole endpoint pair, including all its repeated provenance."""
    edge = edges.c
    start, end = (edge.left_sha256, edge.left_incarnation), (edge.right_sha256, edge.right_incarnation)
    if reverse:
        start, end = end, start
    probe = (
        select(*end)
        .where(edge.namespace == namespace, start[0] == origin.sha256, start[1] == origin.incarnation, edge.settled_by.is_(None))
        .order_by(*end)
        .limit(1)
    )
    query = probe if after_sha256 is None else probe.where(end[0] > after_sha256)
    witnesses: set[PayloadNeighbor] = set()
    while len(witnesses) < size:
        row = conn.execute(query).one_or_none()
        if row is None:
            break
        neighbor = PayloadNeighbor(row[0], row[1])
        if neighbor.sha256 == origin.sha256:
            # A self-reference has provenance, but adds no reachable member.
            query = probe.where(end[0] > origin.sha256)
            continue
        witnesses.add(neighbor)
        query = probe.where(tuple_(*end) > tuple_(literal(neighbor.sha256), literal(neighbor.incarnation)))
    return witnesses


def neighbors_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    sha256: str,
    incarnation: int,
    after_sha256: str | None = None,
    limit: int = _PAGE,
) -> NeighborPage:
    """Compare both compact directions against independently indexed edge witnesses.

    A caller may advance its persistent frontier only on matching topology
    revisions and a clean page. A discrepancy calls for a locked quarantine
    decision, never traversal or deletion based on the incomplete page.
    """
    origin = PayloadNeighbor(sha256, incarnation)
    if after_sha256 is not None:
        _digest(after_sha256)
    if type(limit) is not int or not 1 <= limit <= _PAGE:
        raise PayloadPublicationError("Invalid adjacency page size")
    recheck_payload_binding(conn, binding)
    current = conn.scalar(select(topology.c.revision).where(topology.c.namespace == binding.namespace))
    revision = 0 if current is None else current
    size = limit + 1
    compact: set[PayloadNeighbor] = set()
    witnesses: set[PayloadNeighbor] = set()
    discrepancy = False
    graph = adjacency.c
    for reverse in (False, True):
        start, end = (graph.left_sha256, graph.left_incarnation), (graph.right_sha256, graph.right_incarnation)
        if reverse:
            start, end = end, start
        query = (
            select(*end, graph.revision)
            .where(graph.namespace == binding.namespace, start[0] == sha256, start[1] == incarnation, graph.retired_by.is_(None))
            .order_by(*end)
            .limit(size)
        )
        if after_sha256 is not None:
            query = query.where(end[0] > after_sha256)
        for key, version, installed in conn.execute(query):
            if installed > revision:
                discrepancy = True
            compact.add(PayloadNeighbor(key, version))
        witnesses.update(_witnesses_on(conn, binding.namespace, origin, after_sha256, size, reverse=reverse))

    # One lookahead exposes both missing directions and an incarnation split
    # at a cursor boundary. A digest-only cursor cannot safely skip that split.
    head = sorted(compact)[:size]
    if discrepancy or head != sorted(witnesses)[:size] or len({m.sha256 for m in head}) != len(head):
        return NeighborPage((), None, revision, True)
    return NeighborPage(tuple(head[:limit]), head[limit - 1].sha256 if len(head) > limit else None, revision, False)


type _Link = tuple[str, PayloadEdgeRole, str, int, str, int, str | None]


def _expected_links_on(conn: Connection, namespace: str, sources: dict[str, SourceLoadDeclaration]) -> set[_Link] | None:
    """Rebuild roles from source declarations, checking independent field/obligation versions."""
    if not sources:
        return set()
    field, member = columns.c, obligations.c
    projection = (
        select(
            field.publication_id,
            field.field_name,
            field.sha256,
            field.critical,
            field.incarnation,
            member.incarnation.label("expected_incarnation"),
            _matching_claim().label("matched_claim"),
            field.retirement_id,
            member.retirement_id.label("retirement"),
        )
        .select_from(
            columns.outerjoin(
                obligations,
                and_(member.publication_id == field.publication_id, member.sha256 == field.sha256, member.namespace == field.namespace),
            )
        )
        .where(
            field.publication_id.in_(tuple(sources)),
            field.namespace == namespace,
            field.field_name.in_(("output_data_ref", "source_snapshot_ref", "input_data_ref")),
        )
        .limit(3 * len(sources) + 1)
    )
    fields: dict[str, list[PayloadAssociation]] = {key: [] for key in sources}
    versions: dict[tuple[str, str], tuple[int, str | None]] = {}
    for row in conn.execute(projection):
        if not row.matched_claim or row.incarnation != row.expected_incarnation or row.retirement_id != row.retirement:
            return None
        fields[row.publication_id].append(PayloadAssociation(row.field_name, row.sha256, row.critical))
        versions[row.publication_id, row.sha256] = (row.incarnation, row.retirement_id)
    expected: set[_Link] = set()
    for key, source in sources.items():
        if not source.matches_associations(fields[key]):
            return None
        left = source.metadata_sha256
        if left is None:
            continue
        # An edge belongs to its metadata publication. Retiring its child
        # alone leaves this provenance intact.
        left_version, retirement = versions[key, left]
        for role, right in (
            (PayloadEdgeRole.SNAPSHOT_CHILD, source.snapshot_child_sha256),
            (PayloadEdgeRole.CLASSIFICATION_INPUT, source.classification_input_sha256),
        ):
            if right is not None:
                right_version, _ = versions[key, right]
                expected.add((key, role, left, left_version, right, right_version, retirement))
    return expected


def provenance_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    sha256: str,
    incarnation: int,
    after_publication_id: str | None = None,
    limit: int = _PAGE,
) -> ProvenancePage:
    """Check a bounded page of current and retiring member declarations.

    Freeze the member before advancing a persistent cursor. Starting from the
    obligations exposes omitted declarations, zero edges, self-references and
    missing duplicate provenance that a compact adjacency cannot distinguish.
    """
    origin = PayloadNeighbor(sha256, incarnation)
    if after_publication_id is not None:
        _text(after_publication_id, 64)
    if type(limit) is not int or not 1 <= limit <= _PAGE:
        raise PayloadPublicationError("Invalid provenance page size")
    recheck_payload_binding(conn, binding)
    member, publication, declared, field = obligations.c, publications.c, declarations.c, columns.c
    # Scope every probe to one exact obligation. An overlapping claim from
    # another publication cannot supply a missing field or change this grade.
    matching = select(field.publication_id).where(
        field.publication_id == member.publication_id,
        field.sha256 == member.sha256,
        field.incarnation == member.incarnation,
        field.namespace == member.namespace,
    )
    # A retired, unsettled obligation must still be visible in the DUE
    # stream. Discovering only existing DUE rows cannot detect a lost one.
    r = retirements.c
    due = select(r.retirement_id).where(
        r.retirement_id == member.retirement_id,
        r.namespace == member.namespace,
        r.kind == member.kind,
        r.holder_id == member.holder_id,
        r.generation == member.generation,
        r.sha256 == member.sha256,
        r.incarnation == member.incarnation,
        r.state == PayloadDueState.DUE,
    )
    probe = (
        select(
            member.publication_id,
            member.critical,
            or_(member.retirement_id.is_(None), due.exists()).label("valid_retirement"),
            _matching_claim().label("matched_claim"),
            matching.exists().label("has_field"),
            matching.where(field.critical.is_(True)).exists().label("field_critical"),
            matching.where(field.retirement_id.is_distinct_from(member.retirement_id)).exists().label("split_retirement"),
            publication.owner_table,
            publication.operation_id,
            declared.operation_id.label("declared_operation"),
            declared.kind,
            declared.metadata_sha256,
            declared.snapshot_child_sha256,
            declared.classification_input_sha256,
            declared.edge_count,
        )
        .select_from(
            obligations.outerjoin(
                publications,
                and_(
                    member.publication_id == publication.publication_id,
                    member.namespace == publication.namespace,
                    member.kind == publication.kind,
                    member.holder_id == publication.holder_id,
                    member.generation == publication.generation,
                ),
            ).outerjoin(declarations, declared.publication_id == member.publication_id)
        )
        .where(
            member.namespace == binding.namespace,
            member.sha256 == origin.sha256,
            member.incarnation == origin.incarnation,
            member.settled_by.is_(None),
        )
        .order_by(member.publication_id)
        .limit(limit + 1)
    )
    if after_publication_id is not None:
        probe = probe.where(member.publication_id > after_publication_id)
    records = conn.execute(probe).all()
    if not records:
        return ProvenancePage(None, False, ())
    mismatch = ProvenancePage(None, True, ())
    keys: list[str] = []
    sources: dict[str, SourceLoadDeclaration] = {}
    for row in records[:limit]:
        keys.append(row.publication_id)
        if (
            not row.valid_retirement
            or not row.matched_claim
            or not row.has_field
            or row.critical != row.field_critical
            or row.split_retirement
        ):
            return mismatch
        if row.operation_id is None or row.operation_id != row.declared_operation:
            return mismatch
        child, source_input = row.snapshot_child_sha256, row.classification_input_sha256
        if row.edge_count != (child is not None) + (source_input is not None):
            return mismatch
        if row.kind == PayloadDeclarationKind.PLAIN:
            if row.metadata_sha256 is not None or row.edge_count:
                return mismatch
        elif row.kind == PayloadDeclarationKind.SOURCE_LOAD and row.owner_table == "operations":
            if row.metadata_sha256 is None and row.edge_count:
                return mismatch
            sources[row.publication_id] = SourceLoadDeclaration(row.metadata_sha256, child, source_input)
        else:
            return mismatch
    remaining = _expected_links_on(conn, binding.namespace, sources)
    if remaining is None:
        return mismatch
    # Return only peers of this exact member. An unrelated field can share
    # the publication without belonging to this connected component.
    peers: set[PayloadNeighbor] = set()
    for edge in conn.execute(select(edges).where(edges.c.publication_id.in_(keys)).limit(2 * len(keys) + 1)):
        link = (
            edge.publication_id,
            edge.role,
            edge.left_sha256,
            edge.left_incarnation,
            edge.right_sha256,
            edge.right_incarnation,
            edge.retirement_id,
        )
        if edge.namespace != binding.namespace or link not in remaining:
            return mismatch
        if sha256 in (edge.left_sha256, edge.right_sha256):
            if edge.settled_by is not None:
                return mismatch
            peers.add(PayloadNeighbor(edge.left_sha256, edge.left_incarnation))
            peers.add(PayloadNeighbor(edge.right_sha256, edge.right_incarnation))
        remaining.remove(link)
    if remaining:
        return mismatch
    peers.discard(origin)
    return ProvenancePage(keys[-1] if len(records) > limit else None, False, tuple(sorted(peers)))
