"""Retire one exact payload owner and incarnation, independently of deletion.

Discovery only nominates work. A deciding caller takes the terminal seat when
needed, then uses the same fenced transaction to commit the mark, grade and
evidence. Nothing here opens a database, requests a deletion or touches bytes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from sqlalchemy import ColumnElement, Connection, Row, Select, and_, func, or_, select, tuple_

from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, canonical_json_loads, stable_hash
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadRunMode,
    _check_version,
    _validate_id,
)
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.lease_deadlines import has_issued_deadline
from elspeth.core.landscape.reproducibility import (
    _REPLAY_ONLY_DETERMINISM,
    _replay_critical_deleted_ref_query,
    _validate_node_determinism_values,
)
from elspeth.core.landscape.run_coordination_repository import _leader_deadline_key
from elspeth.core.landscape.schema import (
    PayloadAttemptState,
    PayloadAuditEventKind,
    PayloadClaimState,
    PayloadDigestState,
    PayloadDueState,
    PayloadHolderState,
)
from elspeth.core.landscape.schema import nodes_table as nodes
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_edges_table as edges
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_retirements_table as receipts
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.authority import _lock_leader, _require_writer, _utc
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.protection import (
    MismatchKind,
    ProtectionMismatch,
    ProtectionSource,
    ProtectionState,
    RetirementDiagnostic,
    inspect_retirement_on,
    refresh_hints_on,
    require_unfrozen_on,
)
from elspeth.core.payload_ledger.provisioning import require_ready_registration_on
from elspeth.core.payload_ledger.publication import provenance_on
from elspeth.core.payload_ledger.semantics import FieldAssociationError, require_grade_fields_on

_PAGE = 100
# A seat or worker whose heartbeat lapsed less than this long ago still counts as live. A time this close to
# the start of a live holder counts as not before it.
CLOCK_MARGIN_SECONDS = 300
_TERMINAL = (RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_FAILURES, RunStatus.EMPTY, RunStatus.FAILED)


class PayloadRetirementError(PayloadLedgerError):
    """The selected owner no longer qualifies or its evidence is inconsistent."""


class PayloadRetirementQuarantined(PayloadRetirementError):
    """An existing unresolved quarantine already blocks this digest."""


@dataclass(frozen=True, slots=True)
class RetirementCursor:
    holder: HolderKey
    sha256: str
    incarnation: int

    def __post_init__(self) -> None:
        if not isinstance(self.holder, HolderKey):
            raise PayloadRetirementError("Invalid retirement holder")
        _check_version(self.sha256, self.incarnation)


@dataclass(frozen=True, slots=True)
class RetirementCandidate:
    namespace: str
    holder: HolderKey
    reservation_id: str
    sha256: str
    incarnation: int
    cutoff: datetime
    status: RunStatus | None
    completed_at: datetime | None

    @property
    def cursor(self) -> RetirementCursor:
        return RetirementCursor(self.holder, self.sha256, self.incarnation)

    def __post_init__(self) -> None:
        _validate_id(self.namespace, 64)
        _validate_id(self.reservation_id, 32)
        if not isinstance(self.holder, HolderKey) or type(self.cutoff) is not datetime or self.cutoff.tzinfo is not UTC:
            raise PayloadRetirementError("Invalid retirement candidate")
        _check_version(self.sha256, self.incarnation)
        if self.status is None:
            if self.completed_at is not None:
                raise PayloadRetirementError("Unexpected completion time for a retired reservation")
        elif (
            self.holder.kind is not PayloadHolderKind.RUN
            or type(self.status) is not RunStatus
            or self.status not in _TERMINAL
            or type(self.completed_at) is not datetime
            or self.completed_at.tzinfo is not UTC
            or self.completed_at >= self.cutoff
        ):
            raise PayloadRetirementError("Expected an eligible terminal RUN")


@dataclass(frozen=True, slots=True)
class RetirementReceipt:
    candidate: RetirementCandidate
    retirement_id: str
    actor_id: str
    retired_at: datetime
    critical: bool
    decision_hash: str


class PayloadRetirementContradiction(PayloadRetirementError):
    """The exact blocked owner and first mismatch, before closure discovery."""

    def __init__(
        self,
        candidate: RetirementCandidate,
        retirement_id: str,
        witness: ProtectionMismatch,
        message: str,
        *,
        owner_table: str | None = None,
        owner_key: str | None = None,
    ) -> None:
        super().__init__(message)
        self.candidate = candidate
        self.diagnostic = RetirementDiagnostic(
            candidate.namespace,
            candidate.sha256,
            candidate.incarnation,
            retirement_id,
            candidate.holder,
            candidate.reservation_id,
            witness,
            owner_table,
            owner_key,
        )


def retired_holder_predicate() -> ColumnElement[bool]:
    """Retired stage or closed grant, with runs and grants outer joined to their exact generation."""
    h, r, g = holders.c, runs.c, grants.c
    unpublished = (
        ~select(publications.c.publication_id)
        .where(publications.c.kind == h.kind, publications.c.holder_id == h.holder_id, publications.c.generation == h.generation)
        .exists()
    )
    staging = and_(
        g.holder_id.is_(None),
        h.expires_at == h.reserved_until,
        unpublished,
        or_(
            r.run_id.is_(None),
            and_(r.payload_mode == PayloadRunMode.CANCELLED, r.status == RunStatus.INTERRUPTED, r.completed_at.is_not(None)),
        ),
    )
    closed = and_(h.kind == PayloadHolderKind.SHARE, g.closed_at == h.retired_at, g.expires_at == h.expires_at)
    return and_(h.state == PayloadHolderState.RETIRED, h.expires_at.is_not(None), or_(staging, closed))


def oldest_live_start_on(conn: Connection, namespace: str, now: datetime) -> datetime | None:
    """The earliest start among the holders of this store that can still stage a payload.

    A staging holder, a share or an unadmitted run is live until its expiry.
    An admitted run is live while it is running and its leader seat or one
    of its other workers has a current heartbeat: the rule a takeover uses
    for a seat whose holder stopped without releasing it.
    """
    h, r, seat, w = holders.c, runs.c, seats.c, workers.c
    recent = now - timedelta(seconds=CLOCK_MARGIN_SECONDS)
    led = select(seat.run_id).where(seat.run_id == r.run_id, seat.leader_worker_id.is_not(None), seat.leader_heartbeat_expires_at >= recent)
    joined = select(w.worker_id).where(w.run_id == r.run_id, w.role != "leader", w.status == "active", w.heartbeat_expires_at >= recent)
    executing = select(r.run_id).where(
        r.run_id == h.holder_id,
        r.payload_generation == h.generation,
        r.status == RunStatus.RUNNING,
        r.completed_at.is_(None),
        or_(led.exists(), joined.exists()),
    )
    admitted = and_(h.kind == PayloadHolderKind.RUN, h.state == PayloadHolderState.ACTIVE, h.expires_at.is_(None), executing.exists())
    reserved = and_(h.expires_at.is_not(None), h.expires_at > recent)
    start = conn.scalar(
        select(func.min(h.created_at)).where(h.namespace == namespace, h.state != PayloadHolderState.RETIRED, or_(admitted, reserved))
    )
    if start is None:
        return None
    if type(start) is not datetime:
        raise PayloadLedgerError("Expected a holder start time")
    return start if start.tzinfo is not None else start.replace(tzinfo=now.tzinfo)


def _eligible(namespace: str, cutoff: datetime) -> Select[Any]:
    """One live member per generation even for repeated publications and attempts."""
    c, h, r, g, p, d = claims.c, holders.c, runs.c, grants.c, pins.c, digests.c
    # Probe the active incarnation in the requested namespace from each
    # ordered claim. A namespace-driven join sorts the entire eligible set
    # before returning even a single lookahead member on SQLite.
    active = (
        select(d.sha256)
        .where(
            d.namespace == namespace,
            d.namespace == c.namespace,
            d.sha256 == c.sha256,
            d.incarnation == c.incarnation,
            d.state == PayloadDigestState.ACTIVE,
        )
        .exists()
    )
    terminal = and_(
        h.kind == PayloadHolderKind.RUN,
        h.state == PayloadHolderState.ACTIVE,
        r.payload_mode == PayloadRunMode.RUNNABLE,
        r.status.in_(_TERMINAL),
        r.completed_at < cutoff,
    )
    retired = retired_holder_predicate()
    # A RUN mark applies to the whole source, including readers of another
    # member. An elapsed deadline alone cannot discount an unreleased pin.
    held = (
        select(p.pin_id).where(p.kind == h.kind, p.holder_id == h.holder_id, p.generation == h.generation, p.released_at.is_(None)).exists()
    )
    sibling = claims.alias("sibling")
    s = sibling.c
    pending = (
        select(s.attempt_id)
        .join_from(sibling, attempts, s.attempt_id == attempts.c.attempt_id)
        .where(
            s.namespace == c.namespace,
            s.kind == c.kind,
            s.holder_id == c.holder_id,
            s.generation == c.generation,
            s.sha256 == c.sha256,
            s.incarnation == c.incarnation,
            attempts.c.state == PayloadAttemptState.PENDING,
        )
        .exists()
    )
    return (
        select(c.kind, c.holder_id, c.generation, c.sha256, c.incarnation, h.reservation_id, r.payload_mode, r.status, r.completed_at)
        .join_from(
            claims, holders, and_(h.namespace == c.namespace, h.kind == c.kind, h.holder_id == c.holder_id, h.generation == c.generation)
        )
        .outerjoin(runs, and_(h.kind == PayloadHolderKind.RUN, r.run_id == h.holder_id, r.payload_generation == h.generation))
        .outerjoin(grants, and_(g.namespace == h.namespace, g.kind == h.kind, g.holder_id == h.holder_id, g.generation == h.generation))
        .where(
            c.retirement_id.is_(None),
            active,
            or_(terminal, retired),
            ~held,
            ~pending,
        )
        .distinct()
    )


def _candidate(row: Row[Any], namespace: str, cutoff: datetime) -> RetirementCandidate:
    terminal = row.payload_mode == PayloadRunMode.RUNNABLE
    return RetirementCandidate(
        namespace,
        HolderKey(PayloadHolderKind(row.kind), row.holder_id, row.generation),
        row.reservation_id,
        row.sha256,
        row.incarnation,
        cutoff,
        RunStatus(row.status) if terminal else None,
        _utc(row.completed_at) if terminal else None,
    )


def retirement_page_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    cutoff: datetime,
    after: RetirementCursor | None = None,
    limit: int = _PAGE,
    snapshot: bool = False,
) -> tuple[RetirementCandidate, ...]:
    """Seek candidates before taking any seats. Snapshot mode only projects eligibility."""
    if type(limit) is not int or not 1 <= limit <= _PAGE or (after is not None and not isinstance(after, RetirementCursor)):
        raise PayloadRetirementError("Invalid retirement page")
    if snapshot is True:
        require_ready_registration_on(conn, binding)
    else:
        recheck_payload_binding(conn, binding)
    if type(cutoff) is not datetime or cutoff.tzinfo is not UTC or cutoff > read_landscape_decision_time(conn):
        raise PayloadRetirementError("Expected a fixed UTC cutoff no later than database time")
    c = claims.c
    order = (c.kind, c.holder_id, c.generation, c.sha256, c.incarnation)
    query = _eligible(binding.namespace, cutoff)
    if after is not None:
        key = after.holder
        query = query.where(tuple_(*order) > (key.kind, key.holder_id, key.generation, after.sha256, after.incarnation))
    return tuple(_candidate(row, binding.namespace, cutoff) for row in conn.execute(query.order_by(*order).limit(limit)))


def lock_retirement_on(
    conn: Connection, binding: PayloadBinding, candidate: RetirementCandidate, *, token: CoordinationToken | None = None
) -> None:
    """Take the seat, header and holder before the arbiter's namespace lock."""
    _require_writer(conn, binding)
    if not isinstance(candidate, RetirementCandidate) or candidate.namespace != binding.namespace:
        raise PayloadRetirementError("Expected an exact retirement nomination in this namespace")
    key = candidate.holder
    if token is not None:
        if (
            candidate.status is None
            or type(token) is not CoordinationToken
            or token.run_id != key.holder_id
            or not has_issued_deadline(conn, key=_leader_deadline_key(token))
        ):
            raise PayloadRetirementError("Expected the nominated RUN's fenced terminal transaction")
        _lock_leader(conn, token)
    if candidate.status is not None:
        if conn.scalar(select(seats.c.leader_epoch).where(seats.c.run_id == key.holder_id).with_for_update()) is None:
            raise PayloadRetirementError("Terminal RUN has no coordination seat")
        if (
            conn.scalar(
                select(runs.c.run_id).where(runs.c.run_id == key.holder_id, runs.c.payload_generation == key.generation).with_for_update()
            )
            is None
        ):
            raise PayloadRetirementError("Missing the nominated RUN generation")
    h = holders.c
    locked = conn.scalar(
        select(h.reservation_id)
        .where(h.namespace == binding.namespace, h.kind == key.kind, h.holder_id == key.holder_id, h.generation == key.generation)
        .with_for_update()
    )
    if locked != candidate.reservation_id:
        raise PayloadRetirementError("Missing retirement reservation")


def _run(conn: Connection, candidate: RetirementCandidate) -> Row[Any] | None:
    if candidate.status is None:
        return None
    r = runs.c
    return conn.execute(
        select(r.reproducibility_grade, r.payloads_purged_at).where(
            r.run_id == candidate.holder.holder_id,
            r.payload_generation == candidate.holder.generation,
            r.payload_mode == PayloadRunMode.RUNNABLE,
            r.status == candidate.status,
            r.completed_at == candidate.completed_at,
        )
    ).one_or_none()


def _verify_current(conn: Connection, binding: PayloadBinding, candidate: RetirementCandidate) -> ProtectionMismatch | None:
    key = candidate.holder
    c, d = claims.c, digests.c
    current = conn.scalar(
        select(d.incarnation)
        .where(d.namespace == binding.namespace, d.sha256 == candidate.sha256, d.state == PayloadDigestState.ACTIVE)
        .with_for_update()
    )
    if current != candidate.incarnation:
        raise PayloadRetirementError("Retirement does not name the current ACTIVE incarnation")
    eligible = conn.execute(
        _eligible(binding.namespace, candidate.cutoff).where(
            c.kind == key.kind,
            c.holder_id == key.holder_id,
            c.generation == key.generation,
            c.sha256 == candidate.sha256,
            c.incarnation == candidate.incarnation,
        )
    ).one_or_none()
    if eligible is None or _candidate(eligible, binding.namespace, candidate.cutoff) != candidate:
        raise PayloadRetirementError("Owner is no longer eligible for this retirement")
    require_unfrozen_on(conn, binding, ((candidate.sha256, candidate.incarnation),))
    state, mismatch = inspect_retirement_on(conn, binding, sha256=candidate.sha256, incarnation=candidate.incarnation)
    if state is ProtectionState.INCONSISTENT and mismatch is not None:
        return mismatch
    if state is ProtectionState.QUARANTINED:
        raise PayloadRetirementQuarantined("Quarantined owner cannot retire")
    if state not in (ProtectionState.CLEAR, ProtectionState.PROTECTED):
        raise PayloadRetirementError("Inconsistent owner cannot retire")
    cursor = None
    while True:
        page = provenance_on(conn, binding, sha256=candidate.sha256, incarnation=candidate.incarnation, after_publication_id=cursor)
        if page.discrepancy:
            return ProtectionMismatch(MismatchKind.PROVENANCE, ProtectionSource.DIGEST, candidate.sha256, True, False)
        if page.next_publication_id is None:
            return None
        cursor = page.next_publication_id


@dataclass(frozen=True, slots=True)
class _Projection:
    claims: int
    obligations: int
    fields: int
    links: int
    critical: bool
    fingerprint: str


def _claim_member(candidate: RetirementCandidate) -> tuple[ColumnElement[bool], ...]:
    c = claims.c
    key = candidate.holder
    return (
        c.namespace == candidate.namespace,
        c.kind == key.kind,
        c.holder_id == key.holder_id,
        c.generation == key.generation,
        c.sha256 == candidate.sha256,
        c.incarnation == candidate.incarnation,
    )


def _published_member(candidate: RetirementCandidate) -> tuple[ColumnElement[bool], ...]:
    o = obligations.c
    key = candidate.holder
    return (
        o.namespace == candidate.namespace,
        o.kind == key.kind,
        o.holder_id == key.holder_id,
        o.generation == key.generation,
        o.sha256 == candidate.sha256,
        o.incarnation == candidate.incarnation,
    )


def _check_ends(row: Row[Any], retirement_id: str | None) -> None:
    """Both witnesses name the first disposition, before and after D19."""
    if row.attempt_state == PayloadAttemptState.SEALED:
        valid = row.state == PayloadClaimState.SEALED and row.disposition_id is None
        expected = retirement_id
    elif row.attempt_state == PayloadAttemptState.RETIRED:
        expected = row.disposition_id
        valid = (
            row.state == PayloadClaimState.SEALED
            and expected is not None
            and row.holder_state == PayloadHolderState.RETIRED
            and row.holder_retirement == expected
        )
    else:
        expected = row.disposition_id
        valid = (
            row.attempt_state in (PayloadAttemptState.INVALIDATED, PayloadAttemptState.REAPED)
            and row.state == PayloadClaimState.PENDING
            and expected is not None
        )
    if (
        not valid
        or row.retirement_id != retirement_id
        or row.acquired is None
        or row.claim_end != expected
        or row.acquisition_end != expected
    ):
        raise PayloadRetirementError("Incomplete or inconsistent claim protection evidence")


def _has_unclaimed_acquisition(conn: Connection, candidate: RetirementCandidate) -> bool:
    """Check ended acquisitions too, which active protection probes cannot see."""
    c, t, a = claims.c, attempts.c, acquisitions.c
    key = candidate.holder
    owner = select(t.attempt_id).where(t.kind == key.kind, t.holder_id == key.holder_id, t.generation == key.generation)
    member = select(a.attempt_id).where(
        a.namespace == candidate.namespace, a.sha256 == candidate.sha256, a.incarnation == candidate.incarnation
    )
    # Small owners can share a digest with many other holders. Large runs
    # can have many attempts for unrelated digests. The bounded probe only
    # chooses which index to walk. Both paths check the complete intersection.
    if conn.scalar(owner.offset(_PAGE).limit(1)) is None:
        selected, other, attempt_id = owner, member, t.attempt_id
    else:
        selected, other, attempt_id = member, owner, a.attempt_id
    claimed = select(c.attempt_id).where(c.attempt_id == attempt_id, *_claim_member(candidate))
    unclaimed = selected.where(other.where(t.attempt_id == a.attempt_id).exists(), ~claimed.exists())
    return bool(conn.scalar(select(unclaimed.exists())))


def _projection(conn: Connection, candidate: RetirementCandidate, retirement_id: str | None) -> _Projection:
    """Hash ordered, immutable evidence in bounded reads even for a common digest."""
    c, t, a, h = claims.c, attempts.c, acquisitions.c, holders.c
    o, f, e, p = obligations.c, associations.c, edges.c, publications.c
    fingerprint = sha256()
    count = members = fields = links = 0
    critical = False
    pair = and_(a.attempt_id == c.attempt_id, a.sha256 == c.sha256, a.namespace == c.namespace, a.incarnation == c.incarnation)
    if _has_unclaimed_acquisition(conn, candidate):
        raise PayloadRetirementError("Missing claim protection for selected acquisition")
    records = (
        select(
            c.attempt_id,
            c.state,
            c.retirement_id,
            c.protection_ended_by.label("claim_end"),
            t.state.label("attempt_state"),
            t.disposition_id,
            h.state.label("holder_state"),
            h.retirement_id.label("holder_retirement"),
            a.attempt_id.label("acquired"),
            a.supplied,
            a.byte_receipt,
            a.protection_ended_by.label("acquisition_end"),
        )
        .join_from(claims, attempts, c.attempt_id == t.attempt_id)
        .join(holders, and_(h.namespace == c.namespace, h.kind == c.kind, h.holder_id == c.holder_id, h.generation == c.generation))
        .outerjoin(acquisitions, pair)
        .where(*_claim_member(candidate))
        .order_by(c.attempt_id)
    )
    with conn.execute(records.execution_options(yield_per=_PAGE)) as claim_rows:
        for row in claim_rows:
            _check_ends(row, retirement_id)
            count += 1
            # A later reap preserves the original invalidation ID. Bind that
            # immutable disposition while allowing INVALIDATED to become REAPED.
            fingerprint.update(
                canonical_json(("claim", row.attempt_id, row.state, row.supplied, row.byte_receipt, row.disposition_id)).encode()
            )
    if not count:
        raise PayloadRetirementError("Missing selected payload claims")
    selected = _published_member(candidate)
    projected = (
        select(
            o.publication_id,
            o.retirement_id,
            o.attempt_id,
            o.critical,
            p.manifest_hash,
            f.field_name,
            f.critical.label("field_critical"),
            f.retirement_id.label("field_retirement"),
        )
        .join_from(obligations, publications, p.publication_id == o.publication_id)
        .outerjoin(associations, and_(f.publication_id == o.publication_id, f.sha256 == o.sha256))
        .where(*selected)
        .order_by(o.publication_id, f.field_name)
    )
    previous = None
    with conn.execute(projected.execution_options(yield_per=_PAGE)) as field_rows:
        for row in field_rows:
            if row.retirement_id != retirement_id or row.field_retirement != retirement_id or row.field_name is None:
                raise PayloadRetirementError("Missing or inconsistent publication fields")
            if previous != row.publication_id:
                members += 1
                previous = row.publication_id
                fingerprint.update(
                    canonical_json(("publication", row.publication_id, row.attempt_id, row.manifest_hash, row.critical)).encode()
                )
            fields += 1
            critical = critical or row.field_critical
            fingerprint.update(canonical_json(("field", row.field_name, row.field_critical)).encode())
    # The directed edge belongs to its left (metadata) digest. The immutable
    # endpoints and compact adjacency remain through group settlement.
    edge_records = (
        select(e.publication_id, e.role, e.right_sha256, e.right_incarnation, e.retirement_id)
        .where(
            e.publication_id.in_(select(o.publication_id).where(*selected)),
            e.left_sha256 == candidate.sha256,
            e.left_incarnation == candidate.incarnation,
            e.namespace == candidate.namespace,
        )
        .order_by(e.publication_id, e.role, e.right_sha256)
    )
    with conn.execute(edge_records.execution_options(yield_per=_PAGE)) as edge_rows:
        for row in edge_rows:
            if row.retirement_id != retirement_id:
                raise PayloadRetirementError("Inconsistent edge disposition")
            links += 1
            fingerprint.update(
                canonical_json(("edge", row.publication_id, row.role, row.right_sha256, str(row.right_incarnation))).encode()
            )
    return _Projection(count, members, fields, links, critical, fingerprint.hexdigest())


def _physical_critical(conn: Connection, candidate: RetirementCandidate) -> bool:
    if candidate.status is None:
        return False
    run_id = candidate.holder.holder_id
    _validate_node_determinism_values(
        conn.scalars(select(nodes.c.determinism).where(nodes.c.run_id == run_id).distinct()).all(), run_id=run_id
    )
    critical = _replay_critical_deleted_ref_query(
        run_id=run_id, non_reproducible_values=_REPLAY_ONLY_DETERMINISM, deleted_refs=(candidate.sha256,)
    )
    require_grade_fields_on(
        conn,
        namespace=candidate.namespace,
        holder=candidate.holder,
        sha256=candidate.sha256,
        incarnation=candidate.incarnation,
        critical=critical,
    )
    return conn.execute(critical.limit(1)).first() is not None


def _current_evidence_on(
    conn: Connection,
    binding: PayloadBinding,
    candidate: RetirementCandidate,
    retirement_id: str,
) -> tuple[_Projection, bool]:
    mismatch = _verify_current(conn, binding, candidate)
    if mismatch is not None:
        message = "Incomplete retirement provenance" if mismatch.kind is MismatchKind.PROVENANCE else "Inconsistent retirement protection"
        raise PayloadRetirementContradiction(candidate, retirement_id, mismatch, message)
    try:
        projection = _projection(conn, candidate, None)
    except PayloadRetirementError as exc:
        witness = ProtectionMismatch(
            MismatchKind.RETIREMENT_PROJECTION, ProtectionSource.DIGEST, candidate.sha256, "complete projection", str(exc)
        )
        raise PayloadRetirementContradiction(candidate, retirement_id, witness, str(exc)) from exc
    try:
        physical = _physical_critical(conn, candidate)
    except FieldAssociationError as exc:
        witness = ProtectionMismatch(
            MismatchKind.MISSING_ASSOCIATION if exc.observed is None else MismatchKind.CRITICAL,
            ProtectionSource.ASSOCIATION,
            stable_hash((exc.owner_table, exc.owner_key, exc.field_name)),
            exc.expected,
            exc.observed,
            field_name=exc.field_name,
        )
        raise PayloadRetirementContradiction(
            candidate, retirement_id, witness, str(exc), owner_table=exc.owner_table, owner_key=exc.owner_key
        ) from exc
    if physical and not projection.critical:
        witness = ProtectionMismatch(MismatchKind.CRITICAL, ProtectionSource.DIGEST, candidate.sha256, True, False)
        raise PayloadRetirementContradiction(
            candidate, retirement_id, witness, "A replay-critical reference lacks its published classification"
        )
    return projection, physical


def confirm_contradiction_on(
    conn: Connection,
    binding: PayloadBinding,
    refusal: PayloadRetirementContradiction,
) -> RetirementDiagnostic:
    """Recheck under the caller's fresh holder and namespace arbitration before recording."""
    if not isinstance(refusal, PayloadRetirementContradiction) or refusal.candidate.namespace != binding.namespace:
        raise PayloadRetirementError("Expected a contradiction for this namespace")
    recheck_payload_binding(conn, binding)
    diagnostic = refusal.diagnostic
    if conn.scalar(select(receipts.c.retirement_id).where(receipts.c.retirement_id == diagnostic.operation_id)) is not None:
        raise PayloadRetirementError("Retirement was already decided")
    try:
        _current_evidence_on(conn, binding, refusal.candidate, diagnostic.operation_id)
    except PayloadRetirementContradiction as current:
        if current.diagnostic == diagnostic:
            return current.diagnostic
        raise PayloadRetirementError("Retirement discrepancy changed") from current
    raise PayloadRetirementError("No current retirement discrepancy")


def _clamp(prior: Grade | None, critical: bool) -> Grade | None:
    if prior is Grade.REPLAY_REPRODUCIBLE and critical:
        return Grade.ATTRIBUTABLE_ONLY
    return prior


def _mark(
    conn: Connection, candidate: RetirementCandidate, token: CoordinationToken | None, *, now: datetime, critical: bool
) -> tuple[Grade | None, datetime | None]:
    if candidate.cutoff > now:
        raise PayloadRetirementError("Retirement cutoff exceeds database time")
    run = _run(conn, candidate)
    if run is None:
        if candidate.status is not None:
            raise PayloadRetirementError("Terminal RUN eligibility changed")
        return None, None
    try:
        grade = None if run.reproducibility_grade is None else Grade(run.reproducibility_grade)
    except ValueError as exc:
        raise AuditIntegrityError(f"Invalid reproducibility grade for run {candidate.holder.holder_id}") from exc
    after = _clamp(grade, critical)
    mark = now if run.payloads_purged_at is None else _utc(run.payloads_purged_at)
    changes = run.payloads_purged_at is None or grade != after
    run_id = candidate.holder.holder_id
    deadline = conn.scalar(select(seats.c.leader_heartbeat_expires_at).where(seats.c.run_id == run_id))
    if token is None:
        if changes or deadline is not None:
            raise PayloadRetirementError("This RUN retirement requires a fenced terminal seat")
    elif deadline is None or _utc(deadline) <= now:
        raise PayloadRetirementError("The terminal seat elapsed before retirement")
    if changes:
        r = runs.c
        marked = conn.execute(
            runs.update()
            .where(
                r.run_id == run_id,
                r.payload_generation == candidate.holder.generation,
                r.payload_mode == PayloadRunMode.RUNNABLE,
                r.status == candidate.status,
                r.completed_at == candidate.completed_at,
                r.completed_at < candidate.cutoff,
                r.reproducibility_grade == grade,
                r.payloads_purged_at == run.payloads_purged_at,
            )
            .values(payloads_purged_at=mark, reproducibility_grade=after)
        )
        if marked.rowcount != 1:
            raise PayloadRetirementError("Terminal RUN mark or grade changed")
    return grade, mark


def _evidence(
    candidate: RetirementCandidate,
    projection: _Projection,
    *,
    actor_id: str,
    retirement_id: str,
    now: datetime,
    prior: Grade | None,
    mark: datetime | None,
    physical: bool,
) -> str:
    key = candidate.holder
    return canonical_json(
        {
            "retirement_id": retirement_id,
            "actor_id": actor_id,
            "namespace": candidate.namespace,
            "kind": key.kind,
            "holder_id": key.holder_id,
            "generation": str(key.generation),
            "reservation_id": candidate.reservation_id,
            "sha256": candidate.sha256,
            "incarnation": str(candidate.incarnation),
            "cutoff": candidate.cutoff.isoformat(),
            "status": candidate.status,
            "completed_at": None if candidate.completed_at is None else candidate.completed_at.isoformat(),
            "retired_at": now.isoformat(),
            "payloads_purged_at": None if mark is None else mark.isoformat(),
            "physical_critical": physical,
            "critical": projection.critical,
            "grade_before": prior,
            "grade_after": _clamp(prior, projection.critical),
            "projection_hash": projection.fingerprint,
            "claims": projection.claims,
            "obligations": projection.obligations,
            "fields": projection.fields,
            "links": projection.links,
        }
    )


def _event_id(retirement_id: str) -> str:
    return stable_hash(("retirement", retirement_id))


def _read_decision(conn: Connection, namespace: str, retirement_id: str) -> tuple[RetirementReceipt, _Projection] | None:
    """Rebuild the exact decision from the event and independent owner rows."""
    r, e, h = receipts.c, events.c, holders.c
    row = conn.execute(
        select(receipts, e.evidence_json, e.actor_id, h.reservation_id)
        .join_from(receipts, events, r.retirement_id == e.operation_id)
        .join(holders, and_(r.namespace == h.namespace, r.kind == h.kind, r.holder_id == h.holder_id, r.generation == h.generation))
        .where(
            r.retirement_id == retirement_id,
            r.namespace == namespace,
            e.event_id == _event_id(retirement_id),
            e.event_kind == PayloadAuditEventKind.DECISION,
            e.namespace == r.namespace,
            e.sha256 == r.sha256,
            e.recorded_at == r.retired_at,
        )
    ).one_or_none()
    if row is None or sha256(row.evidence_json.encode()).hexdigest() != row.decision_hash:
        return None
    saved = canonical_json_loads(row.evidence_json)
    candidate = RetirementCandidate(
        namespace,
        HolderKey(PayloadHolderKind(row.kind), row.holder_id, row.generation),
        row.reservation_id,
        row.sha256,
        row.incarnation,
        datetime.fromisoformat(saved["cutoff"]),
        None if saved["status"] is None else RunStatus(saved["status"]),
        None if saved["completed_at"] is None else datetime.fromisoformat(saved["completed_at"]),
    )
    receipt = RetirementReceipt(candidate, retirement_id, row.actor_id, _utc(row.retired_at), row.critical, row.decision_hash)
    prior = None if saved["grade_before"] is None else Grade(saved["grade_before"])
    physical = saved["physical_critical"]
    if type(physical) is not bool or (physical and not receipt.critical):
        return None
    run = _run(conn, candidate)
    mark = None
    if run is not None:
        if run.payloads_purged_at is None:
            return None
        mark = _utc(run.payloads_purged_at)
        after = _clamp(prior, receipt.critical)
        if run.reproducibility_grade != after and not (
            after is Grade.REPLAY_REPRODUCIBLE and run.reproducibility_grade == Grade.ATTRIBUTABLE_ONLY
        ):
            return None
    elif candidate.status is not None or prior is not None or physical:
        return None
    projection = _Projection(saved["claims"], saved["obligations"], saved["fields"], saved["links"], row.critical, saved["projection_hash"])
    expected = _evidence(
        candidate,
        projection,
        actor_id=receipt.actor_id,
        retirement_id=receipt.retirement_id,
        now=receipt.retired_at,
        prior=prior,
        mark=mark,
        physical=physical,
    )
    return (receipt, projection) if expected == row.evidence_json else None


def matches_retirement_decision_on(conn: Connection, binding: PayloadBinding, *, retirement_id: str) -> bool:
    """Check the independent decision and sticky mark in bounded reads.

    The deciding caller verifies namespace authority, eligibility and live
    provenance separately. The event digest alone does not prove absence of
    protection.
    """
    _validate_id(retirement_id, 64)
    return _read_decision(conn, binding.namespace, retirement_id) is not None


def matches_retirement_on(conn: Connection, receipt: RetirementReceipt) -> bool:
    """Confirm immutable projections and the sticky mark after an uncertain commit.

    Settlement changes the DUE cursor and can release the digest. A later
    critical retirement can also further clamp this same RUN.
    """
    decision = _read_decision(conn, receipt.candidate.namespace, receipt.retirement_id)
    if decision is None or decision[0] != receipt:
        return False
    return decision[1] == _projection(conn, receipt.candidate, receipt.retirement_id)


def _next_page(keys: tuple[ColumnElement[Any], ...], *filters: ColumnElement[bool]) -> ColumnElement[bool]:
    """Use a shrinking live set and a fixed bind count under the namespace lock."""
    page = select(*keys).where(*filters).order_by(*keys).limit(_PAGE).correlate(None)
    return and_(*filters, tuple_(*keys).in_(page))


def _remaining(expected: int, observed: int) -> int:
    if observed != min(expected, _PAGE):
        raise PayloadRetirementError("Incomplete retirement projection")
    return expected - observed


def _retire_claims(conn: Connection, receipt: RetirementReceipt, remaining: int) -> None:
    """End live pairs in lockstep. Older attempt dispositions stay authoritative."""
    candidate, retirement_id = receipt.candidate, receipt.retirement_id
    c, a = claims.c, acquisitions.c
    selected = _claim_member(candidate)
    unretired = (*selected, c.retirement_id.is_(None))
    live = (*unretired, c.state == PayloadClaimState.SEALED, c.protection_ended_by.is_(None))
    claim_ended = (
        select(c.attempt_id)
        .where(
            *selected,
            c.attempt_id == a.attempt_id,
            c.state == PayloadClaimState.SEALED,
            c.retirement_id == retirement_id,
            c.protection_ended_by == retirement_id,
        )
        .exists()
    )
    ordered = select(c.attempt_id).where(*live).order_by(c.attempt_id).limit(_PAGE)
    page = ordered
    while remaining and (ids := tuple(conn.scalars(page))):
        claimed = conn.execute(
            claims.update().where(*live, c.attempt_id.in_(ids)).values(retirement_id=retirement_id, protection_ended_by=retirement_id)
        )
        if len(ids) > remaining or claimed.rowcount != len(ids):
            raise PayloadRetirementError("Incomplete retirement projection for live claims")
        acquired = conn.execute(
            acquisitions.update()
            .where(
                a.namespace == candidate.namespace,
                a.sha256 == candidate.sha256,
                a.incarnation == candidate.incarnation,
                a.attempt_id.in_(ids),
                a.protection_ended_by.is_(None),
                claim_ended,
            )
            .values(protection_ended_by=retirement_id)
        )
        if acquired.rowcount != len(ids):
            raise PayloadRetirementError("Incomplete retirement projection for live acquisitions")
        remaining -= len(ids)
        page = ordered.where(c.attempt_id > ids[-1])
    # An invalidation or earlier holder retirement ended both protections.
    # D19 only annotates the claim with the exact logical retirement.
    historical = _next_page((c.attempt_id,), *unretired, c.protection_ended_by.is_not(None))
    while remaining:
        batch = conn.execute(claims.update().where(historical).values(retirement_id=retirement_id))
        remaining = _remaining(remaining, batch.rowcount)


def _record_ownership(conn: Connection, receipt: RetirementReceipt, evidence: str, projection: _Projection) -> None:
    candidate = receipt.candidate
    key = candidate.holder
    retirement_id = receipt.retirement_id
    created = conn.execute(
        receipts.insert()
        .values(
            retirement_id=retirement_id,
            namespace=candidate.namespace,
            kind=key.kind,
            holder_id=key.holder_id,
            generation=key.generation,
            sha256=candidate.sha256,
            incarnation=candidate.incarnation,
            critical=receipt.critical,
            decision_hash=receipt.decision_hash,
            retired_at=receipt.retired_at,
            state=PayloadDueState.DUE,
            revision=1,
        )
        .returning(receipts.c.retirement_id)
    ).scalar_one_or_none()
    if created != retirement_id:
        raise PayloadRetirementError("Missing retirement receipt")
    recorded = conn.execute(
        events.insert()
        .values(
            event_id=_event_id(retirement_id),
            namespace=candidate.namespace,
            sha256=candidate.sha256,
            event_kind=PayloadAuditEventKind.DECISION,
            operation_id=retirement_id,
            actor_id=receipt.actor_id,
            recorded_at=receipt.retired_at,
            evidence_json=evidence,
        )
        .returning(events.c.operation_id)
    ).scalar_one_or_none()
    if recorded != retirement_id:
        raise PayloadRetirementError("Missing retirement audit evidence")
    _retire_claims(conn, receipt, projection.claims)
    o, f, e = obligations.c, associations.c, edges.c
    selected = _published_member(candidate)
    published = _next_page((o.publication_id,), *selected, o.retirement_id.is_(None))
    remaining = projection.obligations
    while remaining:
        batch = conn.execute(obligations.update().where(published).values(retirement_id=retirement_id))
        remaining = _remaining(remaining, batch.rowcount)
    ids = select(o.publication_id).where(*selected, o.retirement_id == retirement_id)
    fields = _next_page(
        (f.publication_id, f.field_name),
        f.publication_id.in_(ids),
        f.namespace == candidate.namespace,
        f.sha256 == candidate.sha256,
        f.incarnation == candidate.incarnation,
        f.retirement_id.is_(None),
    )
    remaining = projection.fields
    while remaining:
        batch = conn.execute(associations.update().where(fields).values(retirement_id=retirement_id))
        remaining = _remaining(remaining, batch.rowcount)
    links = _next_page(
        (e.publication_id, e.role, e.right_sha256),
        e.publication_id.in_(ids),
        e.namespace == candidate.namespace,
        e.left_sha256 == candidate.sha256,
        e.left_incarnation == candidate.incarnation,
        e.retirement_id.is_(None),
    )
    remaining = projection.links
    while remaining:
        batch = conn.execute(edges.update().where(links).values(retirement_id=retirement_id))
        remaining = _remaining(remaining, batch.rowcount)


def retire_on(
    conn: Connection,
    binding: PayloadBinding,
    candidate: RetirementCandidate,
    *,
    retirement_id: str,
    actor_id: str,
    token: CoordinationToken | None = None,
) -> RetirementReceipt:
    """Commit no effects here. Return a provisional receipt for the caller's durable transaction."""
    _validate_id(retirement_id, 64)
    _validate_id(actor_id, 128)
    lock_retirement_on(conn, binding, candidate, token=token)
    recheck_payload_binding(conn, binding)
    saved = conn.execute(select(receipts).where(receipts.c.retirement_id == retirement_id)).one_or_none()
    if saved is not None:
        previous = RetirementReceipt(candidate, retirement_id, actor_id, _utc(saved.retired_at), saved.critical, saved.decision_hash)
        if not matches_retirement_on(conn, previous):
            raise PayloadRetirementError("Retirement id does not match this decision")
        return previous
    projection, physical = _current_evidence_on(conn, binding, candidate, retirement_id)
    now = read_landscape_decision_time(conn)
    with conn.begin_nested():
        prior, mark = _mark(conn, candidate, token, now=now, critical=projection.critical)
        evidence = _evidence(
            candidate, projection, actor_id=actor_id, retirement_id=retirement_id, now=now, prior=prior, mark=mark, physical=physical
        )
        receipt = RetirementReceipt(candidate, retirement_id, actor_id, now, projection.critical, sha256(evidence.encode()).hexdigest())
        _record_ownership(conn, receipt, evidence, projection)
        if not matches_retirement_on(conn, receipt):
            raise PayloadRetirementError("Retirement decision readback failed")
        refresh_hints_on(conn, binding, (candidate.sha256,), operation_id=retirement_id, actor_id=actor_id)
    return receipt
