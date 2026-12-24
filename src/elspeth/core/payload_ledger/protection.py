"""Exact protection checks on the caller's locked Landscape namespace."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from itertools import batched
from typing import Any

from sqlalchemy import ColumnElement, Connection, Select, String, and_, column, literal, or_, select, values

from elspeth.contracts.payload_identity import HolderKey, PayloadBinding, PayloadLedgerError
from elspeth.core.index_use import rows_in
from elspeth.core.landscape.schema import (
    FROZEN_MEMBER_STATES,
    PayloadAttemptState,
    PayloadClaimState,
    PayloadDigestState,
    PayloadMemberState,
    PayloadPermitState,
    PayloadWorkKind,
    PayloadWorkState,
)
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_manifest_members_table as manifest
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_pin_members_table as pin_members
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.transitions import DigestVersion, transition_digest


class ProtectionState(StrEnum):
    CLEAR = "CLEAR"
    PROTECTED = "PROTECTED"
    QUARANTINED = "QUARANTINED"
    INCONSISTENT = "INCONSISTENT"


_LIVE = (PayloadAttemptState.PENDING, PayloadAttemptState.SEALED)


def _source_probes(namespace: str | ColumnElement[str], sha256: str | ColumnElement[str]) -> tuple[tuple[str, Select[tuple[str]]], ...]:
    """Find each open witness across all incarnations, independent of its peers.

    The guarded disposition columns are set only after physical parent
    evidence, never from a deadline. A missing or partially settled pair
    still blocks the pathname even if the cached hint is zero.
    """
    a, c = acquisitions.c, claims.c
    o, f = obligations.c, associations.c
    m, g = pin_members.c, grants.c
    acquired = select(a.attempt_id).where(a.namespace == namespace, a.sha256 == sha256, a.protection_ended_by.is_(None))
    claimed = select(c.attempt_id).where(c.namespace == namespace, c.sha256 == sha256, c.protection_ended_by.is_(None))
    published = select(o.publication_id).where(o.namespace == namespace, o.sha256 == sha256, o.retirement_id.is_(None))
    attributed = select(f.publication_id).where(f.namespace == namespace, f.sha256 == sha256, f.retirement_id.is_(None))
    pinned = select(m.pin_id).where(m.namespace == namespace, m.sha256 == sha256, m.released_at.is_(None))
    granted = (
        select(c.attempt_id)
        .join_from(claims, grants, and_(c.kind == g.kind, c.holder_id == g.holder_id, c.generation == g.generation))
        .where(c.namespace == namespace, c.sha256 == sha256, c.state == PayloadClaimState.SEALED, g.closed_at.is_(None))
    )
    return (
        ("acquisition", acquired),
        ("claim", claimed),
        ("obligation", published),
        ("association", attributed),
        ("pin", pinned),
        ("grant", granted),
    )


def _has_sources(namespace: str | ColumnElement[str], sha256: str | ColumnElement[str]) -> ColumnElement[bool]:
    return or_(*(query.exists() for _, query in _source_probes(namespace, sha256)))


def has_live_sources_on(conn: Connection, binding: PayloadBinding, keys: tuple[str, ...]) -> bool:
    """Check a page of absent/deleted digests before creating an incarnation."""
    for page in batched(keys, 100, strict=False):
        candidates = values(column("sha256", String(64))).data([(key,) for key in page]).cte("candidates")
        if conn.scalar(select(select(candidates.c.sha256).where(_has_sources(binding.namespace, candidates.c.sha256)).exists())):
            return True
    return False


class ProtectionReason(StrEnum):
    """Closure discrepancies which require an exact protection witness."""

    INCONSISTENT = "closure_protection_inconsistent"
    INCARNATION_SKEW = "closure_protection_incarnation_skew"


class ProtectionSource(StrEnum):
    DIGEST = "digest"
    ACQUISITION = "acquisition"
    CLAIM = "claim"
    OBLIGATION = "obligation"
    ASSOCIATION = "association"
    PIN = "pin"
    GRANT = "grant"


class MismatchKind(StrEnum):
    PROVENANCE = "provenance"
    RETIREMENT_PROJECTION = "retirement_projection"
    FALSE_ZERO = "false_zero"
    FALSE_POSITIVE = "false_positive"
    MISSING_DIGEST = "missing_digest"
    DIGEST_STATE = "digest_state"
    INCARNATION_SKEW = "incarnation_skew"
    MISSING_ATTEMPT = "missing_attempt"
    MISSING_CLAIM = "missing_claim"
    ORPHAN_CLAIM = "orphan_claim"
    ATTEMPT_STATE = "attempt_state"
    CLAIM_STATE = "claim_state"
    DISPOSITION = "disposition"
    RETIREMENT = "retirement"
    NAMESPACE = "namespace"
    HOLDER = "holder"
    HOLDER_KIND = "holder_kind"
    GENERATION = "generation"
    MANIFEST = "manifest"
    RECEIPT = "receipt"
    MISSING_PUBLICATION = "missing_publication"
    MISSING_ASSOCIATION = "missing_association"
    MISSING_OBLIGATION = "missing_obligation"
    CRITICAL = "critical"
    MISSING_PIN = "missing_pin"


type _Scalar = str | int | bool | None


@dataclass(frozen=True, slots=True)
class ProtectionMismatch:
    """One exact discrepancy. The enclosing event already identifies the namespace and digest."""

    kind: MismatchKind
    source: ProtectionSource
    source_id: str
    expected: _Scalar
    observed: _Scalar
    field_name: str | None = None
    generation: int | None = None

    def __post_init__(self) -> None:
        from elspeth.contracts.payload_identity import _validate_id

        if not isinstance(self.kind, MismatchKind) or not isinstance(self.source, ProtectionSource):
            raise PayloadProtectionError("Expected a typed protection mismatch")
        _validate_id(self.source_id, 64)
        if self.field_name is not None:
            if self.source is not ProtectionSource.ASSOCIATION:
                raise PayloadProtectionError("Only an association identifies a field")
            _validate_id(self.field_name, 512)
        if self.generation is not None and (
            self.source is not ProtectionSource.GRANT or type(self.generation) is not int or not 1 <= self.generation < 2**63
        ):
            raise PayloadProtectionError("Expected an exact grant generation")
        for value in (self.expected, self.observed):
            if type(value) is str:
                _validate_id(value, 128)
            elif value is not None and type(value) is not bool and (type(value) is not int or not -(2**63) <= value < 2**63):
                raise PayloadProtectionError("Expected a bounded scalar mismatch")
        if self.expected == self.observed:
            raise PayloadProtectionError("Expected divergent protection evidence")


@dataclass(frozen=True, slots=True)
class ProtectionDiagnostic:
    """The exact mismatch and the closure it blocked."""

    namespace: str
    sha256: str
    incarnation: int
    work_id: str
    seed_sha256: str
    seed_incarnation: int
    witness: ProtectionMismatch

    def __post_init__(self) -> None:
        from elspeth.contracts.payload_identity import _check_version, _validate_id

        _validate_id(self.namespace, 64)
        _check_version(self.sha256, self.incarnation)
        _validate_id(self.work_id, 64)
        _check_version(self.seed_sha256, self.seed_incarnation)
        if not isinstance(self.witness, ProtectionMismatch):
            raise PayloadProtectionError("Expected a protection mismatch")

    @property
    def reason(self) -> str:
        if self.witness.kind is MismatchKind.INCARNATION_SKEW:
            return ProtectionReason.INCARNATION_SKEW.value
        return ProtectionReason.INCONSISTENT.value


RETIREMENT_CONTRADICTION = "retirement_protection_inconsistent"


@dataclass(frozen=True, slots=True)
class RetirementDiagnostic:
    """A selected holder before any closure or deletion work exists."""

    namespace: str
    sha256: str
    incarnation: int
    operation_id: str
    holder: HolderKey
    reservation_id: str
    witness: ProtectionMismatch
    owner_table: str | None = None
    owner_key: str | None = None

    def __post_init__(self) -> None:
        from elspeth.contracts.payload_identity import _check_version, _validate_id

        _validate_id(self.namespace, 64)
        _check_version(self.sha256, self.incarnation)
        _validate_id(self.operation_id, 64)
        _validate_id(self.reservation_id, 32)
        if not isinstance(self.holder, HolderKey) or not isinstance(self.witness, ProtectionMismatch):
            raise PayloadProtectionError("Expected a holder and protection mismatch")
        if self.owner_table is not None or self.owner_key is not None:
            if self.owner_table is None or self.owner_key is None or self.witness.field_name is None:
                raise PayloadProtectionError("Expected the complete physical field identity")
            _validate_id(self.owner_table, 64)
            _validate_id(self.owner_key, 512)

    @property
    def reason(self) -> str:
        return RETIREMENT_CONTRADICTION


@dataclass(frozen=True, slots=True)
class _Check:
    kind: MismatchKind
    condition: ColumnElement[bool]
    expected: _Scalar | ColumnElement[Any]
    observed: _Scalar | ColumnElement[Any]


def _violated(checks: tuple[_Check, ...]) -> ColumnElement[bool]:
    return or_(*(check.condition for check in checks))


@dataclass(frozen=True, slots=True)
class _Probe:
    """Use the same conditions for the EXISTS decision and its one-row failure evidence."""

    source: ProtectionSource
    query: Select[tuple[str]]
    checks: tuple[_Check, ...]
    qualifier: ColumnElement[Any] | None = None

    def first_on(self, conn: Connection) -> ProtectionMismatch | None:
        # Keep native database types. A single SQL CASE combining text, int
        # and boolean observations would coerce or reject legitimate values.
        columns = [self.qualifier if self.qualifier is not None else literal(None)]
        for check in self.checks:
            columns.append(check.condition)
            for value in (check.expected, check.observed):
                columns.append(value if isinstance(value, ColumnElement) else literal(value))
        row = conn.execute(self.query.add_columns(*columns).limit(1)).one_or_none()
        if row is None:
            return None
        source_id, qualifier, *details = row
        for check, (failed, expected, observed) in zip(self.checks, batched(details, 3, strict=True), strict=True):
            if failed:
                return ProtectionMismatch(
                    check.kind,
                    self.source,
                    source_id,
                    expected,
                    observed,
                    field_name=qualifier if self.source is ProtectionSource.ASSOCIATION else None,
                    generation=qualifier if self.source is ProtectionSource.GRANT else None,
                )
        raise PayloadProtectionError("No witness for a selected protection mismatch")


def _attempt_mismatch(namespace: str, sha256: str, incarnation: int, receipt: str | None) -> tuple[_Probe, ...]:
    """Compare both directions independently of the hint and current key."""
    a, c, t, h, e = acquisitions.c, claims.c, attempts.c, holders.c, manifest.c
    pair = and_(c.attempt_id == a.attempt_id, c.sha256 == a.sha256, c.incarnation == a.incarnation, c.namespace == a.namespace)
    holder = and_(h.kind == t.kind, h.holder_id == t.holder_id, h.generation == t.generation, h.namespace == t.namespace)
    checks = (
        _Check(MismatchKind.MISSING_ATTEMPT, t.attempt_id.is_(None), a.attempt_id, None),
        _Check(MismatchKind.DISPOSITION, t.state.not_in(_LIVE), t.disposition_id, a.protection_ended_by),
        _Check(MismatchKind.DISPOSITION, c.protection_ended_by.is_not(None), None, c.protection_ended_by),
        _Check(MismatchKind.INCARNATION_SKEW, a.incarnation != incarnation, incarnation, a.incarnation),
        _Check(MismatchKind.RETIREMENT, c.retirement_id.is_not(None), None, c.retirement_id),
        _Check(MismatchKind.NAMESPACE, t.namespace != namespace, namespace, t.namespace),
        _Check(MismatchKind.HOLDER, h.holder_id.is_(None), t.holder_id, None),
        _Check(MismatchKind.MANIFEST, e.attempt_id.is_(None), a.attempt_id, None),
        _Check(MismatchKind.MISSING_CLAIM, c.attempt_id.is_(None), a.attempt_id, None),
        _Check(MismatchKind.HOLDER_KIND, c.kind != t.kind, t.kind, c.kind),
        _Check(MismatchKind.HOLDER, c.holder_id != t.holder_id, t.holder_id, c.holder_id),
        _Check(MismatchKind.GENERATION, c.generation != t.generation, t.generation, c.generation),
        _Check(MismatchKind.CLAIM_STATE, c.state != t.state, t.state, c.state),
        _Check(
            MismatchKind.RECEIPT,
            and_(t.state == PayloadAttemptState.SEALED, a.byte_receipt.is_(None)),
            receipt if receipt is not None else "present",
            None,
        ),
        _Check(MismatchKind.RECEIPT, and_(a.byte_receipt.is_not(None), a.byte_receipt.is_distinct_from(receipt)), receipt, a.byte_receipt),
    )
    missing = (
        select(a.attempt_id)
        .outerjoin_from(acquisitions, attempts, t.attempt_id == a.attempt_id)
        .outerjoin(holders, holder)
        .outerjoin(manifest, and_(e.attempt_id == a.attempt_id, e.sha256 == a.sha256, e.supplied == a.supplied))
        .outerjoin(claims, pair)
        .where(
            a.namespace == namespace,
            a.sha256 == sha256,
            a.protection_ended_by.is_(None),
            _violated(checks),
        )
    )
    unpaired = (
        _Check(MismatchKind.MISSING_ATTEMPT, t.attempt_id.is_(None), c.attempt_id, None),
        _Check(MismatchKind.ORPHAN_CLAIM, a.attempt_id.is_(None), c.attempt_id, None),
        _Check(MismatchKind.DISPOSITION, a.protection_ended_by.is_not(None), None, a.protection_ended_by),
    )
    orphan = (
        select(c.attempt_id)
        .outerjoin_from(claims, attempts, t.attempt_id == c.attempt_id)
        .outerjoin(acquisitions, pair)
        .where(
            c.namespace == namespace,
            c.sha256 == sha256,
            c.protection_ended_by.is_(None),
            _violated(unpaired),
        )
    )
    return _Probe(ProtectionSource.ACQUISITION, missing, checks), _Probe(ProtectionSource.CLAIM, orphan, unpaired)


def published_claim() -> ColumnElement[bool]:
    """One live publication for this exact claim suffices, including for pins."""
    o, c = obligations.c, claims.c
    return (
        select(o.publication_id)
        .where(
            o.namespace == c.namespace,
            o.kind == c.kind,
            o.holder_id == c.holder_id,
            o.generation == c.generation,
            o.sha256 == c.sha256,
            o.incarnation == c.incarnation,
            o.attempt_id == c.attempt_id,
            o.retirement_id.is_(None),
        )
        .correlate(claims)
        .exists()
    )


def _projection_mismatch(namespace: str, sha256: str, incarnation: int) -> tuple[_Probe, ...]:
    """A publication, field, pin or grant cannot substitute for its exact claim."""
    c, t = claims.c, attempts.c
    o, f, b = obligations.c, associations.c, publications.c
    p, m, g = pins.c, pin_members.c, grants.c
    field_exists = (
        select(f.field_name)
        .where(
            f.publication_id == o.publication_id,
            f.sha256 == o.sha256,
            f.namespace == o.namespace,
            f.incarnation == o.incarnation,
            f.retirement_id.is_(None),
        )
        .exists()
    )
    published_checks = (
        _Check(MismatchKind.INCARNATION_SKEW, o.incarnation != incarnation, incarnation, o.incarnation),
        _Check(MismatchKind.MISSING_PUBLICATION, b.publication_id.is_(None), o.publication_id, None),
        _Check(MismatchKind.MISSING_CLAIM, c.attempt_id.is_(None), o.attempt_id, None),
        _Check(MismatchKind.DISPOSITION, c.protection_ended_by.is_not(None), None, c.protection_ended_by),
        _Check(MismatchKind.RETIREMENT, c.retirement_id.is_not(None), None, c.retirement_id),
        _Check(MismatchKind.CLAIM_STATE, c.state != PayloadClaimState.SEALED, "SEALED", c.state),
        _Check(MismatchKind.MISSING_ATTEMPT, t.attempt_id.is_(None), o.attempt_id, None),
        _Check(MismatchKind.ATTEMPT_STATE, t.state != PayloadAttemptState.SEALED, "SEALED", t.state),
        _Check(MismatchKind.MISSING_ASSOCIATION, ~field_exists, o.publication_id, None),
    )
    published = (
        select(o.publication_id)
        .outerjoin_from(
            obligations,
            publications,
            and_(
                b.publication_id == o.publication_id,
                b.namespace == o.namespace,
                b.kind == o.kind,
                b.holder_id == o.holder_id,
                b.generation == o.generation,
            ),
        )
        .outerjoin(
            claims,
            and_(
                c.attempt_id == o.attempt_id,
                c.sha256 == o.sha256,
                c.namespace == o.namespace,
                c.incarnation == o.incarnation,
                c.kind == o.kind,
                c.holder_id == o.holder_id,
                c.generation == o.generation,
            ),
        )
        .outerjoin(attempts, t.attempt_id == c.attempt_id)
        .where(
            o.namespace == namespace,
            o.sha256 == sha256,
            o.retirement_id.is_(None),
            _violated(published_checks),
        )
    )
    field_checks = (
        _Check(MismatchKind.INCARNATION_SKEW, f.incarnation != incarnation, incarnation, f.incarnation),
        _Check(MismatchKind.MISSING_OBLIGATION, o.publication_id.is_(None), f.publication_id, None),
        _Check(MismatchKind.CRITICAL, and_(f.critical.is_(True), o.critical.is_(False)), True, False),
    )
    field = (
        select(f.publication_id)
        .outerjoin_from(
            associations,
            obligations,
            and_(
                o.publication_id == f.publication_id,
                o.sha256 == f.sha256,
                o.namespace == f.namespace,
                o.incarnation == f.incarnation,
                o.retirement_id.is_(None),
            ),
        )
        .where(
            f.namespace == namespace,
            f.sha256 == sha256,
            f.retirement_id.is_(None),
            _violated(field_checks),
        )
    )
    pin_checks = (
        _Check(MismatchKind.INCARNATION_SKEW, m.incarnation != incarnation, incarnation, m.incarnation),
        _Check(MismatchKind.MISSING_PIN, p.pin_id.is_(None), m.pin_id, None),
        _Check(MismatchKind.DISPOSITION, p.released_at.is_not(None), "active", "released"),
        _Check(MismatchKind.NAMESPACE, p.namespace != namespace, namespace, p.namespace),
        _Check(MismatchKind.MISSING_CLAIM, c.attempt_id.is_(None), m.attempt_id, None),
        _Check(MismatchKind.DISPOSITION, c.protection_ended_by.is_not(None), None, c.protection_ended_by),
        _Check(MismatchKind.RETIREMENT, c.retirement_id.is_not(None), None, c.retirement_id),
        _Check(MismatchKind.CLAIM_STATE, c.state != PayloadClaimState.SEALED, "SEALED", c.state),
        _Check(MismatchKind.MISSING_PUBLICATION, ~published_claim(), m.attempt_id, None),
    )
    pinned = (
        select(m.pin_id)
        .outerjoin_from(pin_members, pins, p.pin_id == m.pin_id)
        .outerjoin(
            claims,
            and_(
                c.attempt_id == m.attempt_id,
                c.sha256 == m.sha256,
                c.namespace == m.namespace,
                c.incarnation == m.incarnation,
                c.kind == p.kind,
                c.holder_id == p.holder_id,
                c.generation == p.generation,
            ),
        )
        .where(
            m.namespace == namespace,
            m.sha256 == sha256,
            m.released_at.is_(None),
            _violated(pin_checks),
        )
    )
    grant_checks = (
        _Check(MismatchKind.INCARNATION_SKEW, c.incarnation != incarnation, incarnation, c.incarnation),
        _Check(MismatchKind.NAMESPACE, g.namespace != namespace, namespace, g.namespace),
        _Check(MismatchKind.DISPOSITION, c.protection_ended_by.is_not(None), None, c.protection_ended_by),
        _Check(MismatchKind.RETIREMENT, c.retirement_id.is_not(None), None, c.retirement_id),
        _Check(MismatchKind.MISSING_PUBLICATION, ~published_claim(), c.attempt_id, None),
    )
    granted = (
        select(g.holder_id)
        .join_from(claims, grants, and_(c.kind == g.kind, c.holder_id == g.holder_id, c.generation == g.generation))
        .where(
            c.namespace == namespace,
            c.sha256 == sha256,
            c.state == PayloadClaimState.SEALED,
            g.closed_at.is_(None),
            _violated(grant_checks),
        )
    )
    return (
        _Probe(ProtectionSource.OBLIGATION, published, published_checks),
        _Probe(ProtectionSource.ASSOCIATION, field, field_checks, f.field_name),
        _Probe(ProtectionSource.PIN, pinned, pin_checks),
        _Probe(ProtectionSource.GRANT, granted, grant_checks, g.generation),
    )


def inspect_protection_on(conn: Connection, binding: PayloadBinding, *, sha256: str, incarnation: int) -> ProtectionState:
    """Inspect this member under namespace arbitration, without holder locks or clocks."""
    state, _ = _inspect_on(conn, binding, sha256, incarnation, diagnose=False)
    return state


def inspect_retirement_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    sha256: str,
    incarnation: int,
) -> tuple[ProtectionState, ProtectionMismatch | None]:
    """Retain the exact mismatch unless a prior quarantine already blocks retirement."""
    state, witness = _inspect_on(conn, binding, sha256, incarnation, diagnose=True)
    if state is ProtectionState.INCONSISTENT:
        q = quarantine.c
        blocked = select(q.original_event_id).where(
            q.namespace == binding.namespace,
            q.sha256 == sha256,
            q.clearance_event_id.is_(None),
        )
        if conn.scalar(blocked.limit(1)) is not None:
            return ProtectionState.QUARANTINED, None
    return state, witness


def _inspect_on(
    conn: Connection, binding: PayloadBinding, sha256: str, incarnation: int, *, diagnose: bool
) -> tuple[ProtectionState, ProtectionMismatch | None]:
    from elspeth.contracts.payload_identity import _check_version

    _check_version(sha256, incarnation)
    recheck_payload_binding(conn, binding)
    ns = binding.namespace
    d, q = digests.c, quarantine.c
    digest = conn.execute(
        select(d.incarnation, d.state, d.protection_hint, d.byte_receipt).where(d.namespace == ns, d.sha256 == sha256)
    ).one_or_none()
    receipt = None if digest is None else digest.byte_receipt
    probes = (*_attempt_mismatch(ns, sha256, incarnation, receipt), *_projection_mismatch(ns, sha256, incarnation))
    protected, inconsistent, blocked = conn.execute(
        select(
            _has_sources(ns, sha256),
            or_(*(probe.query.exists() for probe in probes)),
            select(q.original_event_id).where(q.namespace == ns, q.sha256 == sha256, q.clearance_event_id.is_(None)).exists(),
        )
    ).one()
    if inconsistent:
        if not diagnose:
            return ProtectionState.INCONSISTENT, None
        for probe in probes:
            witness = probe.first_on(conn)
            if witness is not None:
                return ProtectionState.INCONSISTENT, witness
        raise PayloadProtectionError("Protection mismatch lost during locked inspection")

    def digest_error(kind: MismatchKind, expected: _Scalar, observed: _Scalar) -> tuple[ProtectionState, ProtectionMismatch | None]:
        if not diagnose:
            return ProtectionState.INCONSISTENT, None
        if protected and kind in (MismatchKind.FALSE_ZERO, MismatchKind.MISSING_DIGEST, MismatchKind.DIGEST_STATE):
            for code, query in _source_probes(ns, sha256):
                source_id = conn.scalar(query.limit(1))
                if source_id is not None:
                    return ProtectionState.INCONSISTENT, ProtectionMismatch(kind, ProtectionSource(code), source_id, expected, observed)
            raise PayloadProtectionError("Protected source lost during locked inspection")
        return ProtectionState.INCONSISTENT, ProtectionMismatch(kind, ProtectionSource.DIGEST, sha256, expected, observed)

    if digest is None:
        if protected or incarnation != 1:
            return digest_error(MismatchKind.MISSING_DIGEST, incarnation, None)
    else:
        if digest.incarnation != incarnation:
            return digest_error(MismatchKind.INCARNATION_SKEW, incarnation, digest.incarnation)
        if digest.protection_hint != int(protected):
            kind = MismatchKind.FALSE_ZERO if protected else MismatchKind.FALSE_POSITIVE
            return digest_error(kind, int(protected), digest.protection_hint)
        if protected and digest.state != PayloadDigestState.ACTIVE:
            return digest_error(MismatchKind.DIGEST_STATE, PayloadDigestState.ACTIVE.value, digest.state)
        if digest.state == PayloadDigestState.DELETING:
            return ProtectionState.PROTECTED, None
    if blocked:
        return ProtectionState.QUARANTINED, None
    return (ProtectionState.PROTECTED if protected else ProtectionState.CLEAR), None


def diagnose_protection_on(
    conn: Connection, binding: PayloadBinding, *, sha256: str, incarnation: int, work_id: str
) -> ProtectionDiagnostic:
    """Recheck an anomaly under the decision lock before recording it."""
    state, witness = _inspect_on(conn, binding, sha256, incarnation, diagnose=True)
    if state is not ProtectionState.INCONSISTENT or witness is None:
        raise PayloadProtectionError("No current protection mismatch")
    w, m = work.c, members.c
    group = conn.execute(
        select(w.seed_sha256, w.seed_incarnation)
        .join_from(work, members, and_(m.work_id == w.work_id, m.namespace == w.namespace))
        .where(w.namespace == binding.namespace, w.work_id == work_id, m.sha256 == sha256, m.incarnation == incarnation)
    ).one_or_none()
    if group is None:
        raise PayloadProtectionError("No matching closure work for this discrepancy")
    return ProtectionDiagnostic(binding.namespace, sha256, incarnation, work_id, group.seed_sha256, group.seed_incarnation, witness)


def require_unprotected_on(conn: Connection, binding: PayloadBinding, *, sha256: str, incarnation: int, work_id: str) -> None:
    """Require the previously frozen member, then recount inside reservation."""
    recheck_payload_binding(conn, binding)
    m, w, d = members.c, work.c, digests.c
    frozen = (
        select(m.work_id)
        .join_from(members, work, w.work_id == m.work_id)
        .where(
            m.work_id == work_id,
            m.namespace == binding.namespace,
            m.sha256 == sha256,
            m.incarnation == incarnation,
            m.state == PayloadMemberState.VERIFIED,
            w.state == PayloadWorkState.APPROVED,
            w.namespace == m.namespace,
            w.verified_count == w.member_count,
            or_(
                w.kind == PayloadWorkKind.RECONCILE,
                select(d.sha256)
                .where(
                    d.namespace == m.namespace, d.sha256 == m.sha256, d.incarnation == m.incarnation, d.state == PayloadDigestState.ACTIVE
                )
                .exists(),
            ),
        )
    )
    if not conn.scalar(select(frozen.exists())):
        raise PayloadProtectionError("Payload requires its verified frozen member")
    state = inspect_protection_on(conn, binding, sha256=sha256, incarnation=incarnation)
    if state is not ProtectionState.CLEAR:
        raise PayloadProtectionError(f"Payload reservation refused by protection recount ({state.value})")


def quarantine_on(
    conn: Connection, binding: PayloadBinding, *, sha256: str, incarnation: int, work_id: str, reason: str, actor_id: str
) -> str:
    """Retain original evidence of an inconsistent closure decision."""
    from elspeth.core.payload_ledger.discrepancy import record_discrepancy_on

    diagnostic = None
    if reason in ProtectionReason:
        diagnostic = diagnose_protection_on(conn, binding, sha256=sha256, incarnation=incarnation, work_id=work_id)
        reason = diagnostic.reason
    return record_discrepancy_on(
        conn, binding, sha256=sha256, incarnation=incarnation, operation_id=work_id, reason=reason, actor_id=actor_id, diagnostic=diagnostic
    )


def refresh_hints_on(conn: Connection, binding: PayloadBinding, keys: tuple[str, ...], *, operation_id: str, actor_id: str) -> None:
    """Drop saturated hints only after the final independent source is gone."""
    recheck_payload_binding(conn, binding)
    for batch in batched(keys, 100, strict=False):
        released = conn.execute(
            select(digests)
            .where(
                digests.c.namespace == binding.namespace,
                digests.c.sha256.in_(batch),
                digests.c.state == PayloadDigestState.ACTIVE,
                digests.c.protection_hint == 1,
                ~_has_sources(digests.c.namespace, digests.c.sha256),
            )
            .order_by(digests.c.sha256)
            .with_for_update()
        ).all()
        for row in released:
            transition_digest(
                conn,
                binding,
                sha256=row.sha256,
                expected=DigestVersion(PayloadDigestState.ACTIVE, row.incarnation),
                state=PayloadDigestState.ACTIVE,
                byte_receipt=row.byte_receipt,
                protection_hint=0,
                operation_id=operation_id,
                actor_id=actor_id,
            )


class PayloadProtectionError(PayloadLedgerError):
    """An outstanding decision prevents acquiring or retiring this member."""


class PayloadFrozenError(PayloadProtectionError):
    """Retention is deciding the content. The caller can ask again when it has decided."""


def require_unfrozen_on(conn: Connection, binding: PayloadBinding, versions: Iterable[tuple[str, int]]) -> None:
    """Gate exact incarnations under namespace arbitration held by the caller.

    A permit still in flight blocks the pathname across *all* incarnations.
    A settled old member no longer blocks its own revival.
    """
    m = members.c
    p = permits.c
    # Render the fixed states exactly as in the partial index. With bind
    # parameters SQLite also visits every released member in the namespace.
    frozen = tuple(literal(state, type_=String, literal_execute=True) for state in FROZEN_MEMBER_STATES)
    for page in batched(versions, 100, strict=False):
        blocked = select(m.work_id).where(
            m.namespace == binding.namespace,
            m.state.in_(frozen),
            rows_in((m.sha256, m.incarnation), page),
        )
        issued = select(p.issuance_id).where(
            p.namespace == binding.namespace,
            p.state == PayloadPermitState.ISSUING,
            p.sha256.in_([digest for digest, _ in page]),
        )
        if conn.scalar(select(blocked.exists() | issued.exists())):
            raise PayloadFrozenError("Payload is frozen for retention")


def frozen_claim() -> ColumnElement[bool]:
    """The rule of :func:`require_unfrozen_on` for a claim of the enclosing statement."""
    m, p, claim = members.c, permits.c, claims.c
    frozen = tuple(literal(state, type_=String, literal_execute=True) for state in FROZEN_MEMBER_STATES)
    blocked = select(m.work_id).where(
        m.namespace == claim.namespace, m.state.in_(frozen), m.sha256 == claim.sha256, m.incarnation == claim.incarnation
    )
    issued = select(p.issuance_id).where(p.namespace == claim.namespace, p.state == PayloadPermitState.ISSUING, p.sha256 == claim.sha256)
    return blocked.correlate(claims).exists() | issued.correlate(claims).exists()


def require_open_on(conn: Connection, binding: PayloadBinding, *, sha256: str, incarnation: int) -> None:
    """Require the current ACTIVE incarnation before a new source can protect it."""
    recheck_payload_binding(conn, binding)
    d = digests.c
    if (
        type(incarnation) is not int
        or incarnation < 1
        or conn.scalar(
            select(d.incarnation).where(d.namespace == binding.namespace, d.sha256 == sha256, d.state == PayloadDigestState.ACTIVE)
        )
        != incarnation
    ):
        raise PayloadProtectionError("Payload requires its current active incarnation")
    require_unfrozen_on(conn, binding, ((sha256, incarnation),))
