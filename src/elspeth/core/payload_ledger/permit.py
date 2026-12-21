"""Reconstruct a Web permit's staging evidence without granting execution authority."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from sqlalchemy import Connection, select

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import PayloadAdmissionError, RunPayloadAdmission, SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadAssociation,
    PayloadAuthority,
    PayloadBinding,
    PayloadHolderKind,
    PayloadRunMode,
    _validate_id,
)
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_start_admission import RunStartAdmissionState
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadHolderState
from elspeth.core.landscape.schema import payload_acquisition_quarantines_table as links
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_associations_table as fields
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.admission import _permit_state, matches_admission_on, run_header_publication_keys
from elspeth.core.payload_ledger.arbitration import _transaction
from elspeth.core.payload_ledger.attempts import matches_attempt_on, require_holder_attempt_dispositions_on
from elspeth.core.payload_ledger.authority import permit_stage_identity
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.publication import matches_publication_on, prepare_receipt
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadRequest, _policy

_BLOB = "web_blob:"


@dataclass(frozen=True, slots=True)
class _Recovered:
    admission: RunPayloadAdmission
    associations: tuple[PayloadAssociation, ...] = ()
    prepared: bool = False


def _seals_on(conn: Connection, binding: PayloadBinding, stage: PayloadAuthority) -> tuple[SealedAttempt, ...]:
    """Only pre-header attempts are eligible. A restart can have newer, seat-bound attempts too."""
    a, m, q = attempts.c, acquisitions.c, links.c
    selection = (
        select(a.attempt_id, a.state)
        .where(
            a.kind == stage.holder.kind,
            a.holder_id == stage.holder.holder_id,
            a.generation == stage.holder.generation,
            a.seat_epoch.is_(None),
            a.state.in_((PayloadAttemptState.PENDING, PayloadAttemptState.SEALED)),
        )
        .order_by(a.attempt_id)
    )
    seals = []
    with conn.execute(selection).yield_per(100) as rows:
        for attempt_id, state in rows:
            if state == PayloadAttemptState.PENDING:
                # The permit may be in use by another process. Only a proven
                # disposition, including cancellation, can end its protection.
                raise PayloadAdmissionError("Web staging has a pending payload acquisition")
            members = []
            for member in conn.execute(select(acquisitions).where(m.attempt_id == attempt_id).order_by(m.sha256)):
                if not member.supplied or member.byte_receipt is None:
                    raise PayloadAdmissionError("Web staging requires a supplied, verified payload")
                evidence = select(q.original_event_id).where(
                    q.namespace == binding.namespace, q.attempt_id == attempt_id, q.sha256 == member.sha256
                )
                members.append(
                    VerifiedMember(
                        member.sha256,
                        member.incarnation,
                        member.byte_receipt,
                        attempt_id=attempt_id,
                        quarantine_ids=tuple(sorted(conn.scalars(evidence))),
                    )
                )
            sealed = SealedAttempt(stage, attempt_id, tuple(members))
            if not matches_attempt_on(conn, binding, sealed):
                raise PayloadAdmissionError("Incomplete Web staging evidence")
            seals.append(sealed)
    return tuple(seals)


def _published_on(conn: Connection, admission: RunPayloadAdmission) -> tuple[PayloadAssociation, ...]:
    """Use the exact original publication, including non-blob preflight dependencies."""
    stage = admission.staging
    publication_id, operation_id = run_header_publication_keys(stage.reservation_id)
    associations = tuple(
        PayloadAssociation(row.field_name, row.sha256, row.critical)
        for row in conn.execute(select(fields).where(fields.c.publication_id == publication_id))
    )
    receipt = prepare_receipt(
        admission.binding,
        stage,
        publication_id=publication_id,
        operation_id=operation_id,
        owner_table="runs",
        owner_key=stage.holder.holder_id,
        seals=admission.sealed,
        associations=associations,
        source_load=None,
    )
    if not matches_publication_on(conn, receipt):
        raise PayloadAdmissionError("Missing or inconsistent Web header publication")
    return receipt.associations


def _cancelled(binding: PayloadBinding, stage: PayloadAuthority, request_id: str) -> RunPayloadAdmission:
    disposition = stable_hash(("web-cancel", request_id, stage.reservation_id))
    return RunPayloadAdmission(binding, stage, request_id, (), PayloadRunMode.CANCELLED, cancellation_id=disposition)


def _recover(db: LandscapeDB, root: Path, permit: RunStartPermitBinding, *, cancelling: bool, policy: RunPayloadPolicy) -> _Recovered:
    if type(permit) is not RunStartPermitBinding:
        raise PayloadAdmissionError("Web payload staging requires an exact start permit")
    run_id = permit.run_id
    _validate_id(run_id, 64)
    request_id, owner_id = permit_stage_identity(permit)
    h, r = holders.c, runs.c
    latest = select(holders).where(h.kind == PayloadHolderKind.RUN, h.holder_id == run_id).order_by(h.generation.desc()).limit(1)
    header = select(r.payload_mode, r.status, r.completed_at, r.payloads_purged_at).where(r.run_id == run_id)
    with _transaction(db, policy.limits, policy.deadline(), read_only=True) as conn:
        bound = conn.scalar(select(permits.c.run_id).where(permits.c.permit_id == permit.permit_id))
        if bound is not None and bound != run_id:
            raise PayloadAdmissionError("Start permit already belongs to another RUN")
        known = conn.execute(select(latest.exists() | header.exists())).scalar_one()
    if not known:
        # Only a genuinely new request can provision or propose a deadline.
        request = replace(RunPayloadRequest.create(db, run_id=run_id, policy=policy), owner_id=owner_id, request_id=request_id)
        fresh = RunPayloadContext.stage(db, root=root, run_id=run_id, request=request, policy=policy, permit=permit)
        if cancelling:
            return _Recovered(_cancelled(fresh.store.binding, fresh.store.authority, request_id))
        return _Recovered(fresh.admission)

    binding = require_ready_payload_root(db, root)
    with _transaction(db, policy.limits, policy.deadline()) as conn:
        row = conn.execute(latest.with_for_update()).one_or_none()
        if (
            row is None
            or row.namespace != binding.namespace
            or row.request_id != request_id
            or row.owner_id != owner_id
            or row.expire_unadmitted
        ):
            raise PayloadAdmissionError("Web payload reservation does not match the issued permit")
        recheck_payload_binding(conn, binding)
        stage = PayloadAuthority(
            HolderKey(PayloadHolderKind.RUN, run_id, row.generation),
            owner_id,
            None,
            reservation_id=row.reservation_id,
            staging_permit=permit,
        )
        run = conn.execute(header).one_or_none()
        if run is None:
            if row.state != PayloadHolderState.STAGING or row.expires_at != row.reserved_until:
                raise PayloadAdmissionError("Web payload reservation is no longer staged")
            if cancelling:
                return _Recovered(_cancelled(binding, stage, request_id))
            return _Recovered(RunPayloadAdmission(binding, stage, request_id, _seals_on(conn, binding, stage), PayloadRunMode.RUNNABLE))
        if _permit_state(conn, run_id, permit) is not RunStartAdmissionState.PREPARED or run.payloads_purged_at is not None:
            raise PayloadAdmissionError("Web payload recovery requires the original unmarked PREPARED run")
        if cancelling and run.payload_mode == PayloadRunMode.CANCELLED:
            cancelled = _cancelled(binding, stage, request_id)
            if not matches_admission_on(conn, run_id=run_id, admission=cancelled, permit=permit):
                raise PayloadAdmissionError("Web cancellation does not match its original disposition")
            require_holder_attempt_dispositions_on(conn, binding, holder=stage.holder)
            return _Recovered(cancelled)
        open_run = run.status == RunStatus.RUNNING and run.completed_at is None
        interrupted = run.status == RunStatus.INTERRUPTED and run.completed_at is not None
        if run.payload_mode != PayloadRunMode.RUNNABLE or not (open_run or (cancelling and interrupted)):
            raise PayloadAdmissionError("Web permit does not authorize restarting this RUN")
        admission = RunPayloadAdmission(binding, stage, request_id, _seals_on(conn, binding, stage), PayloadRunMode.RUNNABLE)
        if not matches_admission_on(conn, run_id=run_id, admission=admission, permit=permit):
            raise PayloadAdmissionError("Web permit does not match the committed admission")
        return _Recovered(admission, _published_on(conn, admission), prepared=True)


def stage_for_permit(
    db: LandscapeDB,
    *,
    root: Path,
    permit: RunStartPermitBinding,
    expected_blobs: tuple[PayloadAssociation, ...] = (),
    policy: RunPayloadPolicy | None = None,
) -> RunPayloadContext:
    """Recover the exact preflight. The caller still stages any missing admitted blobs."""
    effective = _policy(db, policy)
    if (
        type(expected_blobs) is not tuple
        or any(
            not isinstance(role, PayloadAssociation)
            or not role.critical
            or not role.field_name.startswith(_BLOB)
            or not role.field_name.removeprefix(_BLOB).strip()
            for role in expected_blobs
        )
        or len({role.field_name for role in expected_blobs}) != len(expected_blobs)
    ):
        raise PayloadAdmissionError("Expected distinct critical Web blob roles")
    recovered = _recover(db, root, permit, cancelling=False, policy=effective)
    admission = recovered.admission
    keys = {member.sha256 for seal in admission.sealed for member in seal.members}
    if recovered.prepared:
        associations = recovered.associations
        if {role for role in associations if role.field_name.startswith(_BLOB)} != set(expected_blobs):
            raise PayloadAdmissionError("Prepared Web blob roles differ from the issued permit")
    else:
        associations = tuple(role for role in expected_blobs if role.sha256 in keys)
        if keys != {role.sha256 for role in associations}:
            raise PayloadAdmissionError("Web permit does not declare every sealed staging payload")
    context = RunPayloadContext.from_admission(db, admission=admission, associations=associations, permit=permit, policy=effective)
    if not recovered.prepared:
        # A promoted generation must first get a new seat. Until then its
        # historical seals can identify a header but cannot authorize reads.
        for key in sorted(keys):
            context.store.retrieve(key)
    return context


def cancellation_for_permit(
    db: LandscapeDB, *, root: Path, permit: RunStartPermitBinding, policy: RunPayloadPolicy | None = None
) -> RunPayloadAdmission:
    """Return the exact decision to compose into materialize_cancelled_permit."""
    return _recover(db, root, permit, cancelling=True, policy=_policy(db, policy)).admission
