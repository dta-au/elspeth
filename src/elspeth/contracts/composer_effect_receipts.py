"""Owned identities and audit projections for durable Composer file effects."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal, TypedDict, final
from uuid import UUID

from elspeth.contracts.composer_admission import require_admission_reference
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import is_lower_sha256_hex, stable_hash
from elspeth.contracts.literal_values import literal_values
from elspeth.contracts.session_operation import SessionOperationFence
from elspeth.contracts.tool_calls import PROVIDER_TOOL_CALL_ID_MAX_LENGTH


def _require_identity(value: str) -> None:
    if type(value) is not str or not value.strip():
        raise AuditIntegrityError("Composer effect receipt identity must be nonblank")


@final
@dataclass(frozen=True, slots=True)
class EffectArgumentsDigest:
    """SHA-256 of the effective arguments, computed before file persistence.

    The raw constructor checks only the shape of the digest. It cannot
    establish how the value was derived. Flat tool factories hash their
    fields here. Pipeline factories wrap hashes computed by the web producers.
    """

    value: str

    def __post_init__(self) -> None:
        if type(self.value) is not str or not is_lower_sha256_hex(self.value):
            raise AuditIntegrityError("Composer effect arguments require a lowercase SHA-256 digest")

    @classmethod
    def empty(cls) -> EffectArgumentsDigest:
        """Non-tool writes carry no Composer arguments."""
        return cls(stable_hash({}))

    @classmethod
    def set_pipeline(cls, *, authority_hash: str) -> EffectArgumentsDigest:
        """Wrap the web producer's order-aware hash of the unwrapped, custody-safe pipeline."""
        return cls(authority_hash)

    @classmethod
    def emit_pipeline_proposal(cls, *, envelope_hash: str) -> EffectArgumentsDigest:
        """Wrap the web producer's hash of the planner envelope around the order-aware projection."""
        return cls(envelope_hash)

    @classmethod
    def create_blob(cls, *, filename: str, mime_type: str, content: str, description: str | None) -> EffectArgumentsDigest:
        return cls(stable_hash({"filename": filename, "mime_type": mime_type, "content": content, "description": description}))

    @classmethod
    def update_blob(cls, *, blob_id: str, content: str) -> EffectArgumentsDigest:
        return cls(stable_hash({"blob_id": blob_id, "content": content}))

    @classmethod
    def delete_blob(cls, *, blob_id: UUID) -> EffectArgumentsDigest:
        return cls(stable_hash({"blob_id": str(blob_id)}))

    @classmethod
    def report_composer_bug(
        cls,
        *,
        summary: str,
        expected_behavior: str,
        observed_behavior: str,
        guidance_reference: str | None,
        related_tool: str | None,
    ) -> EffectArgumentsDigest:
        return cls(
            stable_hash(
                {
                    "summary": summary,
                    "expected_behavior": expected_behavior,
                    "observed_behavior": observed_behavior,
                    "guidance_reference": guidance_reference,
                    "related_tool": related_tool,
                }
            )
        )


class EffectKind(StrEnum):
    CREATE = "create"
    REPLACE = "replace"
    DELETE = "delete"
    CUSTODY = "custody"
    APPROVAL_CUSTODY = "approval_custody"


type EffectOutcome = Literal["missing_evidence", "audited_partial", "settled", "proposal_backed"]
type EffectSnapshotStatus = Literal["ready", "deleted"]
_EFFECT_SNAPSHOT_STATUSES: Final = literal_values(EffectSnapshotStatus)

# Planner candidates, proposals and receipts share one stored identity.
PLANNER_TOOL_CALL_ID_MAX_LENGTH: Final = 512

_TOOL_EFFECTS = {
    "create_blob": frozenset({EffectKind.CREATE}),
    "report_composer_bug": frozenset({EffectKind.CREATE}),
    "update_blob": frozenset({EffectKind.REPLACE}),
    "delete_blob": frozenset({EffectKind.DELETE}),
    "set_pipeline": frozenset({EffectKind.CUSTODY, EffectKind.APPROVAL_CUSTODY}),
    "emit_pipeline_proposal": frozenset({EffectKind.CUSTODY}),
}


@final
@dataclass(frozen=True, slots=True)
class ToolEffectBinding:
    fence: SessionOperationFence
    provider_attempt_id: str
    user_message_id: str
    tool_call_id: str
    tool_name: str
    admission_reference: str
    candidate_evidence_id: str | None = None
    proposal_locator: UUID | None = None

    def __post_init__(self) -> None:
        if type(self.fence) is not SessionOperationFence:
            raise AuditIntegrityError("Composer effect binding requires an owned fence")
        require_admission_reference(self.admission_reference)
        _validate_call(self.provider_attempt_id, self.user_message_id, self.tool_call_id, self.tool_name, self.candidate_evidence_id)
        _validate_locator(self.tool_name, self.proposal_locator)


@final
@dataclass(frozen=True, slots=True)
class ComposerToolCall:
    binding: ToolEffectBinding

    def __post_init__(self) -> None:
        if type(self.binding) is not ToolEffectBinding:
            raise AuditIntegrityError("Composer effect origin requires an owned tool binding")


@final
@dataclass(frozen=True, slots=True)
class ProposalAcceptance:
    proposal_id: UUID

    def __post_init__(self) -> None:
        if type(self.proposal_id) is not UUID:
            raise AuditIntegrityError("Proposal effect origin requires an owned proposal ID")


@final
@dataclass(frozen=True, slots=True)
class UserRequest:
    pass


@final
@dataclass(frozen=True, slots=True)
class ForkCopy:
    pass


@final
@dataclass(frozen=True, slots=True)
class SnapshotImport:
    pass


type EffectOrigin = ComposerToolCall | ProposalAcceptance | UserRequest | ForkCopy | SnapshotImport


class EffectSnapshotWire(TypedDict):
    blob_id: str
    content_hash: str | None
    size_bytes: int
    status: EffectSnapshotStatus


@final
@dataclass(frozen=True, slots=True)
class EffectResultSnapshot:
    blob_id: str
    content_hash: str | None
    size_bytes: int
    status: EffectSnapshotStatus

    def __post_init__(self) -> None:
        _require_identity(self.blob_id)
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise AuditIntegrityError("Composer effect snapshot has invalid blob metadata")
        if self.content_hash is None:
            if self.size_bytes != 0 or self.status != "deleted":
                raise AuditIntegrityError("Composer effect snapshot has invalid blob metadata for an absent file")
        elif not is_lower_sha256_hex(self.content_hash):
            raise AuditIntegrityError("Composer effect snapshot has invalid blob metadata")
        status: object = self.status
        if type(status) is not str or status not in _EFFECT_SNAPSHOT_STATUSES:
            raise AuditIntegrityError("Composer effect snapshot has invalid status")

    def to_dict(self) -> EffectSnapshotWire:
        return {"blob_id": self.blob_id, "content_hash": self.content_hash, "size_bytes": self.size_bytes, "status": self.status}


def _validate_call(attempt_id: str, user_message_id: str, call_id: str, tool_name: str, candidate_id: str | None) -> None:
    for value in (attempt_id, user_message_id, call_id, tool_name):
        _require_identity(value)
    if tool_name not in _TOOL_EFFECTS or (candidate_id is not None) != (tool_name == "emit_pipeline_proposal"):
        raise AuditIntegrityError("Composer effect receipt has invalid tool or candidate custody")
    call_id_limit = PLANNER_TOOL_CALL_ID_MAX_LENGTH if candidate_id is not None else PROVIDER_TOOL_CALL_ID_MAX_LENGTH
    if len(call_id) > call_id_limit:
        raise AuditIntegrityError("Composer effect receipt tool call ID exceeds the stored limit")
    if candidate_id is not None:
        _require_identity(candidate_id)
        domain, _, digest = candidate_id.partition(":")
        if domain != "planner-candidate" or not is_lower_sha256_hex(digest):
            raise AuditIntegrityError("Composer effect receipt has an invalid planner candidate identity")


def _validate_locator(tool_name: str, proposal_locator: UUID | None) -> None:
    if proposal_locator is not None and (type(proposal_locator) is not UUID or tool_name != "set_pipeline"):
        raise AuditIntegrityError("Composer effect receipt has invalid proposal locator")


@final
@dataclass(frozen=True, slots=True)
class ComposerEffectReceipt:
    """One committed resource effect of a Composer tool call.

    ``arguments_hash`` covers the A8 effective semantic mutation arguments:
    the authority projection of custody-safe arguments including deterministic
    blob IDs, computed after rebinding and before the transactional insert.
    ``admission_reference`` names the operation the call was admitted as, before
    that preparation.
    """

    session_id: str
    operation_id: str
    operation_epoch: int
    provider_attempt_id: str
    user_message_id: str
    tool_call_id: str
    tool_name: str
    blob_id: str
    effect_kind: EffectKind
    arguments_hash: str
    admission_reference: str
    result_snapshot: EffectResultSnapshot
    result_hash: str
    candidate_evidence_id: str | None
    proposal_locator: UUID | None
    created_at: datetime

    def __post_init__(self) -> None:
        for value in (self.session_id, self.operation_id, self.blob_id):
            _require_identity(value)
        if type(self.operation_epoch) is not int or self.operation_epoch < 1 or type(self.created_at) is not datetime:
            raise AuditIntegrityError("Composer effect receipt has invalid operation epoch or creation time")
        _validate_call(self.provider_attempt_id, self.user_message_id, self.tool_call_id, self.tool_name, self.candidate_evidence_id)
        _validate_locator(self.tool_name, self.proposal_locator)
        if type(self.effect_kind) is not EffectKind or self.effect_kind not in _TOOL_EFFECTS[self.tool_name]:
            raise AuditIntegrityError("Composer effect receipt has invalid tool and effect kind pairing")
        if (self.proposal_locator is not None) != (self.effect_kind is EffectKind.APPROVAL_CUSTODY):
            raise AuditIntegrityError("Composer effect receipt has inconsistent approval custody")
        if not all(is_lower_sha256_hex(value) for value in (self.arguments_hash, self.result_hash)):
            raise AuditIntegrityError("Composer effect receipt has invalid digest")
        require_admission_reference(self.admission_reference)
        if (
            type(self.result_snapshot) is not EffectResultSnapshot
            or self.result_snapshot.blob_id != self.blob_id
            or (self.result_snapshot.status == "deleted") != (self.effect_kind is EffectKind.DELETE)
            or stable_hash(self.result_snapshot.to_dict()) != self.result_hash
        ):
            raise AuditIntegrityError("Composer effect receipt has inconsistent resource snapshot")


@final
@dataclass(frozen=True, slots=True)
class ComposerEffectReceiptFinding:
    receipt: ComposerEffectReceipt
    outcome: EffectOutcome
    evidence_id: str | None

    @property
    def session_id(self) -> str:
        return self.receipt.session_id

    @property
    def operation_id(self) -> str:
        return self.receipt.operation_id

    @property
    def operation_epoch(self) -> int:
        return self.receipt.operation_epoch

    @property
    def tool_call_id(self) -> str:
        return self.receipt.tool_call_id

    @property
    def blob_id(self) -> str:
        return self.receipt.blob_id


@final
@dataclass(frozen=True, slots=True)
class SessionAuditExport:
    composer_effect_receipts: tuple[ComposerEffectReceiptFinding, ...]
