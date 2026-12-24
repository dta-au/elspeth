"""Durable discrepancy evidence on a caller-owned Landscape transaction.

Commit with durable_transaction and the corresponding matches_*_on readback
before relying on a recorded decision. A readback confirms an operation even
after later decisions. It grants no current authority.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict
from uuid import uuid4

from sqlalchemy import Connection, select

from elspeth.contracts.payload_admission import AcquiredMember, PendingAttempt, SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import (
    PayloadBinding,
    PayloadLedgerError,
    _check_id,
    _check_quarantine_ids,
    _check_text,
    _check_version,
    _validate_id,
)
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, PayloadAuditEventKind, PayloadProvisioningState
from elspeth.core.landscape.schema import payload_acquisition_quarantines_table as links
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.payload_ledger.attempts import _member_evidence_on, require_seal_on
from elspeth.core.payload_ledger.authority import _utc, require_authority_on
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.files import MissKind, PayloadObservation, VerifiedRepair
from elspeth.core.payload_ledger.protection import (
    RETIREMENT_CONTRADICTION,
    MismatchKind,
    ProtectionDiagnostic,
    ProtectionReason,
    ProtectionSource,
    ProtectionState,
    RetirementDiagnostic,
    inspect_protection_on,
    require_open_on,
)


class PayloadDiscrepancyError(PayloadLedgerError):
    """The decision or its link to the original evidence was not exact."""


@dataclass(frozen=True, slots=True)
class _Event:
    sha256: str
    kind: PayloadAuditEventKind
    operation_id: str
    actor_id: str
    evidence_json: str

    def __post_init__(self) -> None:
        _validate_id(self.operation_id, 128)
        _validate_id(self.actor_id, 128)


def _insert_event_on(conn: Connection, binding: PayloadBinding, event_id: str, event: _Event) -> None:
    recorded_at = read_landscape_decision_time(conn)
    values = {
        "event_id": event_id,
        "namespace": binding.namespace,
        "sha256": event.sha256,
        "event_kind": event.kind,
        "operation_id": event.operation_id,
        "actor_id": event.actor_id,
        "evidence_json": event.evidence_json,
    }
    row = conn.execute(events.insert().values(**values, recorded_at=recorded_at).returning(events)).mappings().one_or_none()
    if row is None or _utc(row["recorded_at"]) != recorded_at or any(row[name] != value for name, value in values.items()):
        raise PayloadDiscrepancyError("Expected one exact payload audit event")


def _require_links_on(
    conn: Connection,
    binding: PayloadBinding,
    sha256: str,
    original_event_id: str,
    repair_event_id: str | None,
    clearance_event_id: str | None,
) -> None:
    # SQLite RETURNING precedes AFTER triggers. Check both links on the
    # resulting row while this operation can still roll back its savepoint.
    q = quarantine.c
    linked = conn.scalar(
        select(q.original_event_id).where(
            q.namespace == binding.namespace,
            q.sha256 == sha256,
            q.original_event_id == original_event_id,
            q.repair_event_id == repair_event_id,
            q.clearance_event_id == clearance_event_id,
        )
    )
    if linked != original_event_id:
        raise PayloadDiscrepancyError("Quarantine links differ from the recorded decision")


def _original_on(conn: Connection, binding: PayloadBinding, original_event_id: str, event: _Event) -> str:
    with conn.begin_nested():
        _insert_event_on(conn, binding, original_event_id, event)
        values = {
            "original_event_id": original_event_id,
            "namespace": binding.namespace,
            "sha256": event.sha256,
            "repair_event_id": None,
            "clearance_event_id": None,
            "original_kind": PayloadAuditEventKind.DISCREPANCY,
            "repair_kind": PayloadAuditEventKind.REPAIR,
            "clearance_kind": PayloadAuditEventKind.CLEARANCE,
        }
        row = conn.execute(quarantine.insert().values(**values).returning(quarantine)).mappings().one_or_none()
        if row is None or dict(row) != values:
            raise PayloadDiscrepancyError("Expected one new unresolved quarantine")
        _require_links_on(conn, binding, event.sha256, original_event_id, None, None)
    return original_event_id


def _matches_on(conn: Connection, binding: PayloadBinding, original_event_id: str, event: _Event, *, event_id: str | None = None) -> bool:
    """Match an immutable event through the exact role on its quarantine."""
    e, q, n = events.c, quarantine.c, namespaces.c
    link = {
        PayloadAuditEventKind.DISCREPANCY: q.original_event_id,
        PayloadAuditEventKind.REPAIR: q.repair_event_id,
        PayloadAuditEventKind.CLEARANCE: q.clearance_event_id,
    }[event.kind]
    identity = conn.scalar(
        select(e.event_id)
        .join_from(events, quarantine, link == e.event_id)
        .join(namespaces, n.namespace == q.namespace)
        .where(
            n.namespace == binding.namespace,
            n.root_id == binding.root_id,
            n.store_id == binding.store_id,
            n.state == PayloadProvisioningState.READY,
            n.schema_epoch == SQLITE_SCHEMA_EPOCH,
            q.original_event_id == original_event_id,
            q.sha256 == event.sha256,
            e.namespace == q.namespace,
            e.sha256 == q.sha256,
            e.event_kind == event.kind,
            e.operation_id == event.operation_id,
            e.actor_id == event.actor_id,
            e.evidence_json == event.evidence_json,
        )
    )
    return identity is not None and (event_id is None or identity == event_id)


def _recorded_on(conn: Connection, binding: PayloadBinding, event_id: str, event: _Event) -> bool:
    """Match an immutable event that opened no quarantine."""
    e, n = events.c, namespaces.c
    identity = conn.scalar(
        select(e.event_id)
        .join_from(events, namespaces, n.namespace == e.namespace)
        .where(
            n.namespace == binding.namespace,
            n.root_id == binding.root_id,
            n.store_id == binding.store_id,
            n.state == PayloadProvisioningState.READY,
            n.schema_epoch == SQLITE_SCHEMA_EPOCH,
            e.event_id == event_id,
            e.sha256 == event.sha256,
            e.event_kind == event.kind,
            e.operation_id == event.operation_id,
            e.actor_id == event.actor_id,
            e.evidence_json == event.evidence_json,
        )
    )
    return identity is not None


class _MismatchEvidence(TypedDict):
    kind: MismatchKind
    source: ProtectionSource
    source_id: str
    expected: str | int | bool | None
    observed: str | int | bool | None
    field_name: NotRequired[str]
    generation: NotRequired[int]


class _ClosureGroup(TypedDict):
    work_id: str
    seed_sha256: str
    seed_incarnation: int


class _ContradictionEvidence(TypedDict):
    incarnation: int
    reason: str


class _ClosureEvidence(_ContradictionEvidence):
    decision: Literal[ProtectionState.INCONSISTENT]
    group: _ClosureGroup
    witness: _MismatchEvidence


class _RetirementOwner(TypedDict):
    kind: str
    holder_id: str
    generation: int
    reservation_id: str
    owner_table: NotRequired[str]
    owner_key: NotRequired[str]


class _RetirementEvidence(_ContradictionEvidence):
    decision: Literal[ProtectionState.INCONSISTENT]
    retirement: _RetirementOwner
    witness: _MismatchEvidence


def _contradiction(
    binding: PayloadBinding,
    sha256: str,
    incarnation: int,
    operation_id: str,
    reason: str,
    actor_id: str,
    diagnostic: ProtectionDiagnostic | RetirementDiagnostic | None,
) -> _Event:
    _check_version(sha256, incarnation)
    if type(reason) is not str or not reason or "\x00" in reason:
        raise PayloadDiscrepancyError("Expected an exact discrepancy reason")
    try:
        reason.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PayloadDiscrepancyError("Expected a UTF-8 discrepancy reason") from exc
    evidence: _ContradictionEvidence
    if diagnostic is None:
        evidence = {"incarnation": incarnation, "reason": reason}
    else:
        if (
            not isinstance(diagnostic, ProtectionDiagnostic | RetirementDiagnostic)
            or not isinstance(binding, PayloadBinding)
            or diagnostic.namespace != binding.namespace
            or diagnostic.sha256 != sha256
            or diagnostic.incarnation != incarnation
            or (diagnostic.work_id if isinstance(diagnostic, ProtectionDiagnostic) else diagnostic.operation_id) != operation_id
            or diagnostic.reason != reason
        ):
            raise PayloadDiscrepancyError("Expected the diagnostic for this exact work")
        mismatch = diagnostic.witness
        detail: _MismatchEvidence = {
            "kind": mismatch.kind,
            "source": mismatch.source,
            "source_id": mismatch.source_id,
            "expected": mismatch.expected,
            "observed": mismatch.observed,
        }
        if mismatch.field_name is not None:
            detail["field_name"] = mismatch.field_name
        if mismatch.generation is not None:
            detail["generation"] = mismatch.generation
        if isinstance(diagnostic, RetirementDiagnostic):
            owner: _RetirementOwner = {
                "kind": diagnostic.holder.kind.value,
                "holder_id": diagnostic.holder.holder_id,
                "generation": diagnostic.holder.generation,
                "reservation_id": diagnostic.reservation_id,
            }
            if diagnostic.owner_table is not None and diagnostic.owner_key is not None:
                owner["owner_table"] = diagnostic.owner_table
                owner["owner_key"] = diagnostic.owner_key
            evidence = _RetirementEvidence(
                incarnation=incarnation,
                reason=reason,
                decision=ProtectionState.INCONSISTENT,
                retirement=owner,
                witness=detail,
            )
        else:
            evidence = _ClosureEvidence(
                incarnation=incarnation,
                reason=reason,
                decision=ProtectionState.INCONSISTENT,
                group={
                    "work_id": diagnostic.work_id,
                    "seed_sha256": diagnostic.seed_sha256,
                    "seed_incarnation": diagnostic.seed_incarnation,
                },
                witness=detail,
            )
    return _Event(sha256, PayloadAuditEventKind.DISCREPANCY, operation_id, actor_id, json.dumps(evidence, sort_keys=True))


def record_discrepancy_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    sha256: str,
    incarnation: int,
    operation_id: str,
    reason: str,
    actor_id: str,
    diagnostic: ProtectionDiagnostic | RetirementDiagnostic | None = None,
) -> str:
    """Record a locked inconsistency. A missing digest or skewed version can itself be the discrepancy."""
    event = _contradiction(binding, sha256, incarnation, operation_id, reason, actor_id, diagnostic)
    if diagnostic is None and (reason in ProtectionReason or reason == RETIREMENT_CONTRADICTION):
        raise PayloadDiscrepancyError("Expected a diagnostic for a protection discrepancy")
    recheck_payload_binding(conn, binding)
    return _original_on(conn, binding, uuid4().hex, event)


def matches_discrepancy_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    original_event_id: str,
    sha256: str,
    incarnation: int,
    operation_id: str,
    reason: str,
    actor_id: str,
    diagnostic: ProtectionDiagnostic | RetirementDiagnostic | None = None,
) -> bool:
    _validate_id(original_event_id, 64)
    event = _contradiction(binding, sha256, incarnation, operation_id, reason, actor_id, diagnostic)
    if diagnostic is None and (reason in ProtectionReason or reason == RETIREMENT_CONTRADICTION):
        return False
    return _matches_on(conn, binding, original_event_id, event)


def _observation_event(observation: PayloadObservation, actor_id: str) -> _Event:
    if not isinstance(observation.kind, MissKind):
        raise PayloadDiscrepancyError("Expected the filesystem miss classification")
    _check_id(observation.event_id)
    _check_version(observation.sha256, observation.incarnation)
    _check_id(observation.attempt_id)
    _check_text(observation.byte_receipt)
    _check_quarantine_ids(observation.quarantine_ids)
    if observation.temp_id is not None:
        _check_id(observation.temp_id)
    evidence = _observation_evidence(observation, kind=observation.kind, temp_id=observation.temp_id)
    return _Event(observation.sha256, PayloadAuditEventKind.DISCREPANCY, observation.attempt_id, actor_id, evidence)


def _observation_evidence(member: PayloadObservation | VerifiedMember, *, kind: MissKind, temp_id: str | None) -> str:
    return json.dumps(
        {
            "kind": kind.value,
            "incarnation": member.incarnation,
            "byte_receipt": member.byte_receipt,
            "temp_id": temp_id,
            "quarantine_ids": member.quarantine_ids,
        },
        sort_keys=True,
    )


def recorded_missing_on(conn: Connection, binding: PayloadBinding, sealed: SealedAttempt) -> str | None:
    """Identify an unrepaired local miss on this attempt after a failed seal check.

    The caller has checked the live holder and namespace. Recheck the
    acquisition independently of subsequent reports, without granting read
    authority. Visibility delays and other contradictions are not absences.
    """
    _member_evidence_on(conn, binding, sealed, lock=True, check_publication=False)
    a, q, e = acquisitions.c, quarantine.c, events.c
    members = {member.sha256: member for member in sealed.members}
    query = (
        select(q.sha256, q.original_event_id, e.evidence_json)
        .join_from(acquisitions, quarantine, (a.namespace == q.namespace) & (a.sha256 == q.sha256))
        .join(events, q.original_event_id == e.event_id)
        .where(
            a.namespace == binding.namespace,
            a.attempt_id == sealed.attempt_id,
            q.clearance_event_id.is_(None),
            q.repair_event_id.is_(None),
            e.namespace == q.namespace,
            e.sha256 == q.sha256,
            e.event_kind == PayloadAuditEventKind.DISCREPANCY,
            e.operation_id == sealed.attempt_id,
            e.actor_id == sealed.authority.worker_id,
        )
        .order_by(q.sha256, q.original_event_id)
    )
    with conn.execute(query.execution_options(yield_per=100)) as rows:
        for digest, event_id, evidence in rows:
            member = members[digest]
            if event_id not in member.quarantine_ids and evidence == _observation_evidence(member, kind=MissKind.MISSING, temp_id=None):
                return member.sha256
    return None


def observe_on(conn: Connection, binding: PayloadBinding, attempt: PendingAttempt | SealedAttempt, observation: PayloadObservation) -> str:
    """Record the lookup failure against the exact still-held acquisition and receipt.

    A confirmed absence opens a quarantine. A file that storage has not shown
    yet is not a contradiction: its event is kept as evidence, and the payload
    stays usable and removable for every holder.
    """
    if (
        not isinstance(attempt, PendingAttempt | SealedAttempt)
        or not isinstance(observation, PayloadObservation)
        or observation.binding != binding
        or observation.attempt_id != attempt.attempt_id
    ):
        raise PayloadDiscrepancyError("Expected an observation from this attempt and namespace")
    event = _observation_event(observation, attempt.authority.worker_id)
    member = next((m for m in attempt.members if m.sha256 == observation.sha256), None)
    if (
        member is None
        or member.incarnation != observation.incarnation
        or member.byte_receipt != observation.byte_receipt
        or member.quarantine_ids != observation.quarantine_ids
        or observation.temp_id != (member.temp_id if isinstance(member, AcquiredMember) else None)
    ):
        raise PayloadDiscrepancyError("Observation differs from the acquired payload")
    require_authority_on(conn, binding, attempt.authority)
    # Reporting a miss grants no new protection. Another reader may have
    # recorded a discrepancy after admission of this same held read.
    _member_evidence_on(conn, binding, attempt, lock=True, check_publication=False)
    if observation.kind is MissKind.MISSING:
        return _original_on(conn, binding, observation.event_id, event)
    with conn.begin_nested():
        _insert_event_on(conn, binding, observation.event_id, event)
    return observation.event_id


def matches_observation_on(conn: Connection, binding: PayloadBinding, observation: PayloadObservation) -> bool:
    """An exact recorded observation survives abort or later settlement of its attempt."""
    if not isinstance(observation, PayloadObservation) or observation.binding != binding:
        return False
    worker = conn.scalar(
        select(attempts.c.worker_id).where(attempts.c.namespace == binding.namespace, attempts.c.attempt_id == observation.attempt_id)
    )
    if worker is None:
        return False
    event = _observation_event(observation, worker)
    if observation.kind is MissKind.MISSING:
        return _matches_on(conn, binding, observation.event_id, event)
    return _recorded_on(conn, binding, observation.event_id, event)


def _repair_event(observation: PayloadObservation, sealed: SealedAttempt, proof: VerifiedRepair) -> _Event:
    if (
        not isinstance(observation, PayloadObservation)
        or not isinstance(sealed, SealedAttempt)
        or not isinstance(proof, VerifiedRepair)
        or not isinstance(proof.verified, VerifiedMember)
    ):
        raise PayloadDiscrepancyError("Expected a verified reinstall and its seal")
    _check_id(proof.temp_id)
    _check_id(proof.original_event_id)
    verified = proof.verified
    if (
        proof.original_event_id != observation.event_id
        or proof.temp_id == observation.temp_id
        or verified.attempt_id == observation.attempt_id
        or verified.attempt_id != sealed.attempt_id
        or verified.sha256 != observation.sha256
        or verified.incarnation != observation.incarnation
        or verified.byte_receipt != observation.byte_receipt
        or verified.quarantine_ids != tuple(sorted((*observation.quarantine_ids, observation.event_id)))
        or verified not in sealed.members
    ):
        raise PayloadDiscrepancyError("Repair differs from the discrepancy or its sealed acquisition")
    authority = sealed.authority
    evidence = json.dumps(
        {
            "original_event_id": observation.event_id,
            "original_attempt_id": observation.attempt_id,
            "incarnation": verified.incarnation,
            "byte_receipt": verified.byte_receipt,
            "temp_id": proof.temp_id,
            "quarantine_ids": verified.quarantine_ids,
            "kind": authority.holder.kind,
            "holder_id": authority.holder.holder_id,
            "generation": authority.holder.generation,
            "reservation_id": authority.reservation_id,
            "seat_epoch": authority.seat_epoch,
        },
        sort_keys=True,
    )
    return _Event(verified.sha256, PayloadAuditEventKind.REPAIR, sealed.attempt_id, authority.worker_id, evidence)


def _link_on(conn: Connection, binding: PayloadBinding, original_event_id: str, event: _Event, *, prior_repair_id: str | None) -> str:
    event_id = uuid4().hex
    q = quarantine.c
    link = q.repair_event_id if prior_repair_id is None else q.clearance_event_id
    with conn.begin_nested():
        _insert_event_on(conn, binding, event_id, event)
        changed = conn.execute(
            quarantine.update()
            .where(
                q.namespace == binding.namespace,
                q.sha256 == event.sha256,
                q.original_event_id == original_event_id,
                q.repair_event_id == prior_repair_id,
                q.clearance_event_id.is_(None),
            )
            .values({link: event_id})
        )
        if changed.rowcount != 1:
            raise PayloadDiscrepancyError("Expected one exact quarantine transition")
        if prior_repair_id is None:
            _require_links_on(conn, binding, event.sha256, original_event_id, event_id, None)
        else:
            _require_links_on(conn, binding, event.sha256, original_event_id, prior_repair_id, event_id)
    return event_id


def record_repair_on(
    conn: Connection, binding: PayloadBinding, observation: PayloadObservation, sealed: SealedAttempt, *, proof: VerifiedRepair
) -> str:
    """Link an independently verified reinstall to the miss. Quarantine remains open."""
    event = _repair_event(observation, sealed, proof)
    require_seal_on(conn, binding, sealed)
    a = acquisitions.c
    if (
        not matches_observation_on(conn, binding, observation)
        or conn.scalar(
            select(a.temp_id).where(
                a.namespace == binding.namespace,
                a.sha256 == observation.sha256,
                a.attempt_id == sealed.attempt_id,
                a.supplied.is_(True),
            )
        )
        != proof.temp_id
    ):
        raise PayloadDiscrepancyError("Reinstall lacks original evidence or the exact supplied temp")
    return _link_on(conn, binding, observation.event_id, event, prior_repair_id=None)


def matches_repair_on(
    conn: Connection, binding: PayloadBinding, observation: PayloadObservation, sealed: SealedAttempt, *, proof: VerifiedRepair
) -> bool:
    event = _repair_event(observation, sealed, proof)
    return matches_observation_on(conn, binding, observation) and _matches_on(conn, binding, observation.event_id, event)


def _clearance_event(observation: PayloadObservation, repair_event_id: str, operation_id: str, actor_id: str) -> _Event:
    _check_id(repair_event_id)
    evidence = json.dumps(
        {
            "original_event_id": observation.event_id,
            "repair_event_id": repair_event_id,
            "incarnation": observation.incarnation,
            "byte_receipt": observation.byte_receipt,
        },
        sort_keys=True,
    )
    return _Event(observation.sha256, PayloadAuditEventKind.CLEARANCE, operation_id, actor_id, evidence)


def clear_quarantine_on(
    conn: Connection,
    binding: PayloadBinding,
    observation: PayloadObservation,
    sealed: SealedAttempt,
    *,
    proof: VerifiedRepair,
    repair_event_id: str,
    operation_id: str,
    actor_id: str,
) -> str:
    """Record an authorized operator's decision for one verified reinstall.

    The caller owns operator authorization. A general discrepancy or an
    assertion about an external restore provides no installation evidence.
    """
    repair = _repair_event(observation, sealed, proof)
    clearance = _clearance_event(observation, repair_event_id, operation_id, actor_id)
    require_open_on(conn, binding, sha256=observation.sha256, incarnation=observation.incarnation)
    if not matches_observation_on(conn, binding, observation) or not _matches_on(
        conn, binding, observation.event_id, repair, event_id=repair_event_id
    ):
        raise PayloadDiscrepancyError("Clearance requires the recorded repair of this observation")

    # The repair's owner can have retired. Its acquisition links and verified
    # outcome survive, but a later discrepancy requires fresh verification.
    d, q, link = digests.c, quarantine.c, links.c
    receipt = conn.scalar(select(d.byte_receipt).where(d.namespace == binding.namespace, d.sha256 == observation.sha256).with_for_update())
    covered = select(link.original_event_id).where(
        link.namespace == q.namespace,
        link.sha256 == q.sha256,
        link.original_event_id == q.original_event_id,
        link.attempt_id == sealed.attempt_id,
    )
    unseen = select(q.original_event_id).where(
        q.namespace == binding.namespace,
        q.sha256 == observation.sha256,
        q.clearance_event_id.is_(None),
        ~covered.exists(),
    )
    if (
        receipt != observation.byte_receipt
        or conn.scalar(select(unseen.exists()))
        or inspect_protection_on(conn, binding, sha256=observation.sha256, incarnation=observation.incarnation)
        is not ProtectionState.QUARANTINED
    ):
        raise PayloadDiscrepancyError("Clearance requires current consistent protection and verified evidence")
    return _link_on(conn, binding, observation.event_id, clearance, prior_repair_id=repair_event_id)


def matches_clearance_on(
    conn: Connection,
    binding: PayloadBinding,
    observation: PayloadObservation,
    sealed: SealedAttempt,
    *,
    proof: VerifiedRepair,
    repair_event_id: str,
    clearance_event_id: str,
    operation_id: str,
    actor_id: str,
) -> bool:
    """Confirm the operator, exact decision and both immutable predecessors."""
    _check_id(clearance_event_id)
    repair = _repair_event(observation, sealed, proof)
    clearance = _clearance_event(observation, repair_event_id, operation_id, actor_id)
    return (
        matches_observation_on(conn, binding, observation)
        and _matches_on(conn, binding, observation.event_id, repair, event_id=repair_event_id)
        and _matches_on(conn, binding, observation.event_id, clearance, event_id=clearance_event_id)
    )
