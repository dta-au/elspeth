"""Reopen the exact committed Web start. Rebuild uncommitted inputs from Sessions."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.payload_admission import PayloadAdmissionError, RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAuthority, PayloadRunMode, _validate_id
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_start_admission import RunStartAdmissionState
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.admission import _permit_state, load_admission_on, permit_stage_identity
from elspeth.core.payload_ledger.arbitration import _transaction
from elspeth.core.payload_ledger.provisioning import provision_payload_root, require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadContext, _policy

_BLOB = "web_blob:"


def _recover(
    db: LandscapeDB, root: Path, permit: RunStartPermitBinding, *, cancelling: bool, policy: RunPayloadPolicy
) -> RunPayloadAdmission | None:
    if type(permit) is not RunStartPermitBinding:
        raise PayloadAdmissionError("Web payload staging requires an exact start permit")
    run_id = permit.run_id
    _validate_id(run_id, 64)

    r = runs.c
    with _transaction(db, policy.limits, policy.deadline(), read_only=True) as conn:
        bound = conn.scalar(select(permits.c.run_id).where(permits.c.permit_id == permit.permit_id))
        if bound is not None and bound != run_id:
            raise PayloadAdmissionError("Start permit already belongs to another RUN")
        run = conn.execute(select(r.status, r.completed_at).where(r.run_id == run_id)).one_or_none()
        if run is None:
            if bound is not None:
                raise PayloadAdmissionError("Permit without a RUN header")
            return None
        if _permit_state(conn, run_id, permit) is not RunStartAdmissionState.PREPARED:
            raise PayloadAdmissionError("Recovery requires the original PREPARED permit")
    binding = require_ready_payload_root(db, root)
    with db.read_only_connection() as conn:
        admission = load_admission_on(conn, binding, run_id)
        if admission.staging.staging_permit != permit or _permit_state(conn, run_id, permit) is not RunStartAdmissionState.PREPARED:
            raise PayloadAdmissionError("Prepared admission changed")
        if cancelling and admission.mode is PayloadRunMode.CANCELLED:
            return admission
        run = conn.execute(select(r.status, r.completed_at).where(r.run_id == run_id)).one()
        open_run = run.status == RunStatus.RUNNING and run.completed_at is None
        interrupted = run.status == RunStatus.INTERRUPTED and run.completed_at is not None
        if admission.mode != PayloadRunMode.RUNNABLE or not (open_run or (cancelling and interrupted)):
            raise PayloadAdmissionError("Web permit does not authorize restarting this RUN")
        return admission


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
    admission = _recover(db, root, permit, cancelling=False, policy=effective)
    if admission is None:
        return RunPayloadContext.stage(db, root=root, run_id=permit.run_id, policy=effective, permit=permit)
    if {role for role in admission.inputs if role.field_name.startswith(_BLOB)} != set(expected_blobs):
        raise PayloadAdmissionError("Prepared Web blob roles differ from the issued permit")
    return RunPayloadContext.from_admission(db, admission=admission, permit=permit, policy=effective)


def cancellation_for_permit(
    db: LandscapeDB, *, root: Path, permit: RunStartPermitBinding, policy: RunPayloadPolicy | None = None
) -> RunPayloadAdmission:
    """Return the exact decision to compose into materialize_cancelled_permit."""
    admission = _recover(db, root, permit, cancelling=True, policy=_policy(db, policy))
    if admission is not None:
        return admission
    request_id, owner_id = permit_stage_identity(permit)
    stage = PayloadAuthority(permit.run_id, owner_id, None, staging_permit=permit)
    return RunPayloadAdmission(provision_payload_root(db, root), stage, request_id, (), PayloadRunMode.CANCELLED)
