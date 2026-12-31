"""A stored start permit for a run that a test inserted without the admission transaction."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import Connection, insert

from elspeth.contracts.chargeable_admission import AdmissionPolicyEvidence, ChargeableAdmissionDecision, QuotaDisposition
from elspeth.contracts.hashing import stable_hash
from elspeth.web.sessions.models import run_start_permits_table


def store_issued_permit(connection: Connection, run_id: str) -> None:
    """Write the permit that admission would have issued for ``run_id``."""
    decision = ChargeableAdmissionDecision(
        refusal_reason=None,
        evidence=AdmissionPolicyEvidence(quota_disposition=QuotaDisposition.NOT_CONFIGURED, secret_wiring_hash="a" * 64),
    )
    subject = {
        "session_operation_id": str(uuid4()),
        "session_operation_epoch": 1,
        "run_owner_instance_id": "test-owner",
        "run_owner_epoch": 1,
        "envelope_hash": "b" * 64,
        "topology_hash": "c" * 64,
        "source_manifest_hash": "d" * 64,
        "checkpoint_subject_hash": "b" * 64,
        "deployment_generation": "test",
        "session_epoch": 1,
        "landscape_epoch": 1,
        "coordination_protocol": 1,
        "admission_decision_hash": decision.canonical_hash,
    }
    now = datetime.now(UTC)
    connection.execute(
        insert(run_start_permits_table).values(
            **subject,
            run_id=run_id,
            start_state="start_permitted",
            permit_id=str(uuid4()),
            permit_epoch=1,
            permit_subject_hash=stable_hash({"run_id": run_id, **subject}),
            issued_at=now,
            admission_decision=decision.model_dump(mode="json"),
            decided_at=now,
        )
    )
