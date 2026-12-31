"""Permit writes within an already validated session EXECUTE transaction."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.engine import Row

from elspeth.contracts.chargeable_admission import (
    AdmissionPolicyEvidence,
    AdmissionRefusalReason,
    ApprovalDisposition,
    ChargeableAdmissionDecision,
    ChargeableAdmissionPolicy,
    QuotaDisposition,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.web.coordination.approval_authority import (
    ApprovalGateInputs,
    RepositoryApprovalAuthority,
    evaluate_approval_gate,
)
from elspeth.web.coordination.chargeable_admission_authority import RepositoryChargeableAdmissionAuthority
from elspeth.web.coordination.contracts import SessionOperationContext, StartPermitState
from elspeth.web.coordination.mutation_connection_registry import _resolve_mutation_connection
from elspeth.web.sessions.models import (
    composition_states_table,
    run_execution_inputs_table,
    run_start_permits_table,
    runs_table,
    session_operation_fences_table,
)
from elspeth.web.sessions.protocol import RunStartPermitRecord


class RepositoryRunStartPermitAuthority:
    """No connection escapes; the registry token expires with the fenced transaction."""

    @staticmethod
    def create_pending(connection_token: str, *, run_id: str) -> None:
        _resolve_mutation_connection(connection_token).execute(insert(run_start_permits_table).values(run_id=run_id, start_state="pending"))

    @staticmethod
    def _assess(
        connection_token: str,
        *,
        run_id: str,
        context: SessionOperationContext,
        now: datetime,
        policy: ChargeableAdmissionPolicy,
        approval: ApprovalGateInputs | None = None,
    ) -> tuple[Row[Any], ChargeableAdmissionDecision]:
        if policy.workflow_governance_on and not isinstance(approval, ApprovalGateInputs):
            raise AuditIntegrityError("Governed run admission requires approval input")
        conn = _resolve_mutation_connection(connection_token)
        decision = RepositoryChargeableAdmissionAuthority.assess(connection_token, session_id=context.fence.session_id, policy=policy)
        run = conn.execute(select(runs_table).where(runs_table.c.id == run_id).with_for_update()).one()
        if run.session_id != context.fence.session_id:
            raise AuditIntegrityError("Run permit session custody mismatch")
        state = conn.execute(
            select(composition_states_table.c.id)
            .where(composition_states_table.c.id == run.state_id, composition_states_table.c.session_id == run.session_id)
            .with_for_update()
        ).one_or_none()
        if state is None:
            raise AuditIntegrityError("Run permit composition state custody mismatch")
        if decision.allowed and policy.workflow_governance_on:
            assert approval is not None
            approved = RepositoryApprovalAuthority.approved_bindings(connection_token, session_id=run.session_id, state_id=run.state_id)
            reason = evaluate_approval_gate(approved=approved, compiled=approval.binding)
            approval_disposition = {
                None: ApprovalDisposition.MATCHED,
                AdmissionRefusalReason.APPROVAL_REQUIRED: ApprovalDisposition.REQUIRED,
                AdmissionRefusalReason.APPROVAL_BINDING_MISMATCH: ApprovalDisposition.BINDING_MISMATCH,
            }[reason]
            evidence = AdmissionPolicyEvidence(
                **{
                    **decision.evidence.model_dump(),
                    "schema_version": 3,
                    "approval_disposition": approval_disposition,
                    "approval_binding_hash": stable_hash(approval.binding.as_json()),
                }
            )
            decision = ChargeableAdmissionDecision(refusal_reason=reason, evidence=evidence)
        row = conn.execute(select(run_start_permits_table).where(run_start_permits_table.c.run_id == run_id).with_for_update()).one()
        if row.start_state in {"refused", "cancelled_before_permit"} or row.execution_refusal is not None:
            return row, decision
        if row.start_state == "start_permitted":
            previous = RepositoryRunStartPermitAuthority._record(row)
            assert previous.admission_decision is not None
            prior_evidence = previous.admission_decision.evidence
            current_evidence = decision.evidence
            generation_changed = (
                prior_evidence.secret_wiring_hash != policy.secret_wiring_hash
                or prior_evidence.schema_version != current_evidence.schema_version
                or prior_evidence.approval_binding_hash != current_evidence.approval_binding_hash
            )
            if decision.allowed and generation_changed:
                refusal_evidence = (
                    current_evidence
                    if current_evidence.schema_version == 3
                    else AdmissionPolicyEvidence(
                        quota_disposition=QuotaDisposition.NOT_ASSESSED, secret_wiring_hash=policy.secret_wiring_hash
                    )
                )
                decision = ChargeableAdmissionDecision(
                    refusal_reason=AdmissionRefusalReason.POLICY_GENERATION_CHANGED,
                    evidence=refusal_evidence,
                )
        if not decision.allowed:
            if row.start_state == "pending":
                conn.execute(
                    update(run_start_permits_table)
                    .where(run_start_permits_table.c.run_id == run_id)
                    .values(
                        start_state="refused",
                        admission_decision=decision.model_dump(mode="json"),
                        admission_decision_hash=decision.canonical_hash,
                        decided_at=now,
                    )
                )
            else:
                conn.execute(
                    update(run_start_permits_table)
                    .where(run_start_permits_table.c.run_id == run_id)
                    .values(
                        execution_refusal=decision.model_dump(mode="json"),
                    )
                )
            assert decision.refusal_reason is not None
            conn.execute(
                update(runs_table)
                .where(runs_table.c.id == run_id)
                .values(
                    status="failed",
                    saga_state="admission_refusal_pending",
                    finished_at=now,
                    error=f"Run admission refused: {decision.refusal_reason.value}",
                )
            )
            row = conn.execute(select(run_start_permits_table).where(run_start_permits_table.c.run_id == run_id)).one()
        return row, decision

    @staticmethod
    def assess(
        connection_token: str,
        *,
        run_id: str,
        context: SessionOperationContext,
        now: datetime,
        policy: ChargeableAdmissionPolicy,
        approval: ApprovalGateInputs | None = None,
    ) -> RunStartPermitRecord:
        """Persist refusals before restoration without authorizing a start."""
        row, _ = RepositoryRunStartPermitAuthority._assess(
            connection_token, run_id=run_id, context=context, now=now, policy=policy, approval=approval
        )
        return RepositoryRunStartPermitAuthority._record(row)

    @staticmethod
    def issue(
        connection_token: str,
        *,
        run_id: str,
        context: SessionOperationContext,
        now: datetime,
        policy: ChargeableAdmissionPolicy,
        approval: ApprovalGateInputs | None = None,
    ) -> RunStartPermitRecord:
        row, decision = RepositoryRunStartPermitAuthority._assess(
            connection_token, run_id=run_id, context=context, now=now, policy=policy, approval=approval
        )
        conn = _resolve_mutation_connection(connection_token)
        if row.start_state == "pending":
            run = conn.execute(select(runs_table).where(runs_table.c.id == run_id)).one()
            if run.status != "pending" or run.cancel_requested_at is not None:
                raise AuditIntegrityError("Pending permit has an inconsistent run state")
            envelope = conn.execute(select(run_execution_inputs_table).where(run_execution_inputs_table.c.run_id == run_id)).one()
            fence = conn.execute(
                select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == run.session_id)
            ).one()
            subject = {
                "session_operation_id": context.fence.operation_id,
                "session_operation_epoch": context.fence.operation_epoch,
                "run_owner_instance_id": fence.owner_instance_id,
                "run_owner_epoch": context.fence.operation_epoch,
                "envelope_hash": envelope.canonical_input_digest,
                "topology_hash": envelope.topology_digest,
                "source_manifest_hash": envelope.source_manifest_digest,
                "checkpoint_subject_hash": envelope.canonical_input_digest,
                "deployment_generation": envelope.deployment_generation,
                "session_epoch": envelope.session_epoch,
                "landscape_epoch": envelope.landscape_epoch,
                "coordination_protocol": envelope.coordination_protocol,
                "admission_decision_hash": decision.canonical_hash,
            }
            conn.execute(
                update(run_start_permits_table)
                .where(run_start_permits_table.c.run_id == run_id)
                .values(
                    **subject,
                    start_state="start_permitted",
                    permit_id=str(uuid4()),
                    permit_epoch=1,
                    permit_subject_hash=stable_hash({"run_id": run_id, **subject}),
                    issued_at=now,
                    admission_decision=decision.model_dump(mode="json"),
                    decided_at=now,
                )
            )
            conn.execute(update(runs_table).where(runs_table.c.id == run_id).values(saga_state="start_permit_issued"))
            row = conn.execute(select(run_start_permits_table).where(run_start_permits_table.c.run_id == run_id)).one()
        return RepositoryRunStartPermitAuthority._record(row)

    @staticmethod
    def observe_for_cleanup(connection_token: str, *, run_id: str, context: SessionOperationContext) -> RunStartPermitRecord:
        conn = _resolve_mutation_connection(connection_token)
        run = conn.execute(select(runs_table).where(runs_table.c.id == run_id)).one()
        if run.session_id != context.fence.session_id or run.cancel_requested_at is None:
            raise AuditIntegrityError("Cleanup permit observation requires the cancelled run's exact session custody")
        row = conn.execute(select(run_start_permits_table).where(run_start_permits_table.c.run_id == run_id)).one()
        if row.start_state == "pending":
            raise AuditIntegrityError("Cancelled pending permit was not settled by cancellation authority")
        return RepositoryRunStartPermitAuthority._record(row)

    @staticmethod
    def verify_for_recovery(connection_token: str, *, run_id: str, cancel_requested: bool) -> None:
        """Read the permit that recovery is about to decide on, inside its fenced transaction."""
        row = (
            _resolve_mutation_connection(connection_token)
            .execute(select(run_start_permits_table).where(run_start_permits_table.c.run_id == run_id))
            .one_or_none()
        )
        RepositoryRunStartPermitAuthority.verify_row(row, cancel_requested=cancel_requested)

    @staticmethod
    def verify_row(row: Row[Any] | None, *, cancel_requested: bool) -> None:
        """Check the stored permit of a run that recovery decides on; nothing is decided or written.

        Admission stores a run and its permit in one transaction, and a cancel
        settles a pending permit in the transaction that records the cancel. So
        no crash leaves a run without its permit, or a cancelled run with a
        pending one.
        """
        if row is None:
            raise AuditIntegrityError("Admitted run has no start permit")
        if cancel_requested and row.start_state == "pending":
            raise AuditIntegrityError("Cancelled pending permit was not settled by cancellation authority")
        RepositoryRunStartPermitAuthority._record(row)

    @staticmethod
    def _record(row: Row[Any]) -> RunStartPermitRecord:
        decision = (
            ChargeableAdmissionDecision.model_validate_json(json.dumps(row.admission_decision), strict=True)
            if row.admission_decision is not None
            else None
        )
        if decision is not None and decision.canonical_hash != row.admission_decision_hash:
            raise AuditIntegrityError("Run admission evidence hash mismatch")
        state = StartPermitState(row.start_state)
        if state in {StartPermitState.START_PERMITTED, StartPermitState.REFUSED} and decision is None:
            raise AuditIntegrityError("Decided permit lacks admission evidence")
        if decision is not None and decision.allowed != (state is StartPermitState.START_PERMITTED):
            raise AuditIntegrityError("Permit state contradicts admission decision")
        if state is StartPermitState.START_PERMITTED:
            subject = {
                "session_operation_id": row.session_operation_id,
                "session_operation_epoch": row.session_operation_epoch,
                "run_owner_instance_id": row.run_owner_instance_id,
                "run_owner_epoch": row.run_owner_epoch,
                "envelope_hash": row.envelope_hash,
                "topology_hash": row.topology_hash,
                "source_manifest_hash": row.source_manifest_hash,
                "checkpoint_subject_hash": row.checkpoint_subject_hash,
                "deployment_generation": row.deployment_generation,
                "session_epoch": row.session_epoch,
                "landscape_epoch": row.landscape_epoch,
                "coordination_protocol": row.coordination_protocol,
                "admission_decision_hash": row.admission_decision_hash,
            }
            if stable_hash({"run_id": row.run_id, **subject}) != row.permit_subject_hash:
                raise AuditIntegrityError("Run permit subject hash mismatch")
        refusal = (
            ChargeableAdmissionDecision.model_validate_json(json.dumps(row.execution_refusal), strict=True)
            if row.execution_refusal is not None
            else None
        )
        if refusal is not None and (refusal.allowed or state is not StartPermitState.START_PERMITTED):
            raise AuditIntegrityError("Recovery refusal contradicts permit state")
        return RunStartPermitRecord(
            run_id=row.run_id,
            state=StartPermitState(row.start_state),
            permit_id=row.permit_id,
            permit_epoch=row.permit_epoch,
            subject_hash=row.permit_subject_hash,
            issued_at=row.issued_at,
            cancelled_at=row.cancelled_at,
            admission_decision=decision,
            execution_refusal=refusal,
        )
