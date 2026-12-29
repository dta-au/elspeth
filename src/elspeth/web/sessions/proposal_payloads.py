"""The session's proposal facts and their browser projections."""

from __future__ import annotations

from typing import Annotated, Literal, NewType, NotRequired, TypedDict
from uuid import UUID

from pydantic import AfterValidator, Field, JsonValue, TypeAdapter, ValidationError, with_config

from elspeth.contracts.composer_admission import AdmissionRecord
from elspeth.contracts.composer_audit import PipelineDispatchAuditPayload
from elspeth.contracts.composer_state import CompositionJsonObject
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json
from elspeth.web.sessions.pipeline_settlement_payloads import (
    ComposerRevocationEvidence,
    Hash,
    PipelineAcceptedEvidence,
    PipelineDispatchEvidence,
)
from elspeth.web.sessions.protocol import ComposerDensityDefault, ComposerTrustMode, PipelineProposalRejectionReason, ProposalEventType

# Keys vary by tool and are checked by the writer's own manifest projection.
ProposalDisplay = NewType("ProposalDisplay", CompositionJsonObject)


def _uuid(value: str) -> str:
    if str(UUID(value)) != value:
        raise ValueError("noncanonical proposal identifier")
    return value


_ID = Annotated[str, AfterValidator(_uuid)]


@with_config(extra="forbid")
class _Admission(AdmissionRecord):
    pass


@with_config(extra="forbid")
class _ToolCreated(TypedDict):
    schema: Literal["tool_proposal_created.v2"]
    tool_call_id: str
    tool_name: str
    status: Literal["pending"]
    base_state_id: _ID | None
    private_arguments_hash: Hash


class _ToolCreatedStored(_ToolCreated):
    admission: _Admission


@with_config(extra="forbid")
class _Absent(TypedDict):
    kind: Literal["absent"]


@with_config(extra="forbid")
class _Present(TypedDict):
    kind: Literal["present"]
    state_id: _ID
    composition_content_hash: Hash


@with_config(extra="forbid")
class _Operation(TypedDict):
    operation_id: _ID
    session_operation_id: _ID
    session_operation_epoch: Annotated[int, Field(gt=0)]
    attempt: Annotated[int, Field(gt=0)]


@with_config(extra="forbid")
class _PipelineCreated(TypedDict):
    schema: Literal["pipeline_proposal_created.v4"]
    tool_call_id: str
    tool_name: Literal["set_pipeline"]
    status: Literal["pending"]
    draft_hash: Hash
    base: _Absent | _Present
    repair_count: Annotated[int, Field(ge=0)]
    skill_hash: Hash
    custody_result: Literal["not_required", "ready"]
    private_arguments_hash: Hash
    provenance_hash: Hash
    audit_payload_hash: Hash
    composer_operation: _Operation | None


class _PipelineCreatedStored(_PipelineCreated):
    admission_reference: _ID
    candidate_evidence_id: str | None


@with_config(extra="forbid")
class _ToolAccepted(TypedDict):
    committed_state_id: _ID


class _ToolAcceptedStored(_ToolAccepted):
    admission: _Admission | None


@with_config(extra="forbid")
class _ToolRejected(TypedDict):
    status: Literal["rejected"]


class _ToolRejectedStored(_ToolRejected):
    admission: NotRequired[_Admission]


class _Ineligible(_ToolRejected):
    schema: Literal["tool_proposal_rejected.v1"]
    operation_status: Literal["failed"]
    error_code: Literal["proposal_tool_not_eligible"]


@with_config(extra="forbid")
class _PipelineRejected(_ToolRejected):
    schema: Literal["pipeline_proposal_rejected.v1"]
    tool_call_id: str
    tool_name: Literal["set_pipeline"]
    outcome: Literal["failed", "rejected", "superseded"]
    reason_code: PipelineProposalRejectionReason
    draft_hash: Hash
    dispatch: PipelineDispatchAuditPayload | None


@with_config(extra="forbid")
class _Changed(TypedDict):
    trust_mode: ComposerTrustMode
    prior_trust_mode: ComposerTrustMode
    density_default: ComposerDensityDefault


@with_config(extra="forbid")
class _Revoked(TypedDict):
    required_trust_mode: ComposerTrustMode
    current_trust_mode: ComposerTrustMode


type _Shared = _Ineligible | _PipelineRejected | _Changed | _Revoked | ComposerRevocationEvidence | PipelineAcceptedEvidence
type PublicProposalEvent = _ToolCreated | _PipelineCreated | _ToolAccepted | _ToolRejected | _Shared
type StoredProposalEvent = _ToolCreatedStored | _PipelineCreatedStored | _ToolAcceptedStored | _ToolRejectedStored | _Shared

_CREATION = TypeAdapter[_ToolCreatedStored | _PipelineCreatedStored](_ToolCreatedStored | _PipelineCreatedStored)
_ACCEPTANCE = TypeAdapter(_ToolAcceptedStored)
_REJECTION = TypeAdapter[_ToolRejectedStored | _Ineligible | _PipelineRejected](_ToolRejectedStored | _Ineligible | _PipelineRejected)
_CHANGE = TypeAdapter(_Changed)
_REVOCATION = TypeAdapter[_Revoked | ComposerRevocationEvidence](_Revoked | ComposerRevocationEvidence)


def read_proposal_event(kind: ProposalEventType, payload: JsonValue, *, has_proposal: bool) -> StoredProposalEvent:
    """Admit precisely the payload variants written under this event kind."""
    if type(payload) is not dict:
        raise AuditIntegrityError("Tier 1: proposal_events.payload is not a JSON object")
    if has_proposal == (kind == "trust_mode.changed"):
        raise AuditIntegrityError("Proposal event has inconsistent ownership")
    try:
        match kind:
            case "proposal.created":
                return _CREATION.validate_python(payload, strict=True)
            case "proposal.accepted":
                if "schema" in payload:
                    return PipelineAcceptedEvidence.model_validate_json(canonical_json(payload))
                return _ACCEPTANCE.validate_python(payload, strict=True)
            case "proposal.rejected":
                rejection = _REJECTION.validate_python(payload, strict=True)
                if "reason_code" in payload:
                    reason = payload["reason_code"]
                    expected = "superseded" if reason == "superseded" else "rejected" if reason == "operator_rejected" else "failed"
                    if payload["outcome"] != expected:
                        raise AuditIntegrityError("Pipeline proposal rejection outcome is inconsistent")
                    if payload["dispatch"] is not None:
                        PipelineDispatchEvidence.model_validate(payload["dispatch"])
                return rejection
            case "trust_mode.changed":
                return _CHANGE.validate_python(payload, strict=True)
            case "auto_commit.revoked":
                return _REVOCATION.validate_python(payload, strict=True)
    except (ValidationError, ValueError, TypeError, RecursionError) as exc:
        if kind == "proposal.created":
            raise AuditIntegrityError("Proposal creation event fields are malformed") from exc
        raise AuditIntegrityError("Stored proposal event payload is malformed") from exc
    raise AuditIntegrityError("Unknown proposal event type")
