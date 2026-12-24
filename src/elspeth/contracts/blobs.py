"""Blob storage contracts shared below the web layer.

Layer: L0. No upward imports.

This module hosts the blob closed sets, record DTOs, exception family,
and service protocol used by both the web blob service and lower-layer
inline blob content resolution. When a value type is needed below the
web layer, the dependency direction is preserved by moving the contract
down instead of importing upward from L3.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar, Literal, Protocol, get_args
from uuid import UUID, uuid5

from elspeth.contracts.composer_effect_receipts import EffectArgumentsDigest, EffectOrigin, SnapshotImport, UserRequest
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.literal_values import literal_values
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind

AllowedMimeType = Literal[
    "text/csv",
    "text/plain",
    "application/json",
    "application/x-jsonlines",
    "application/jsonl",
    "text/jsonl",
]
"""Closed set of MIME types accepted for data-oriented blob uploads.

Deliberately EXCLUDES the binary document set: every text consumer —
decoders, the string-content ``create_blob``/``update_blob`` tools, inline
content resolution — keeps rejecting binary MIME values by construction.
Binary documents enter only through the authenticated upload/paste
boundary (elspeth-0c6a343921)."""

ALLOWED_MIME_TYPES: frozenset[str] = frozenset(get_args(AllowedMimeType))
"""Runtime view derived from ``AllowedMimeType`` to prevent drift."""

BinaryDocumentMimeType = Literal[
    "image/jpeg",
    "image/png",
    "application/pdf",
]
"""Closed set of MIME types for binary document blobs (Textract inline)."""

BINARY_DOCUMENT_MIME_TYPES: frozenset[str] = frozenset(get_args(BinaryDocumentMimeType))
"""Runtime view derived from ``BinaryDocumentMimeType`` to prevent drift."""

StorageMimeType = Literal[
    "text/csv",
    "text/plain",
    "application/json",
    "application/x-jsonlines",
    "application/jsonl",
    "text/jsonl",
    "image/jpeg",
    "image/png",
    "application/pdf",
]
"""Storage-level union: what a persisted managed blob may declare.

Enforced by the blob service's write and row-read guards. Kept as an explicit Literal
(rather than a type alias union) so ``get_args`` yields the flat member
set; the derivation test pins it equal to the union of the two derived
closed sets."""

STORAGE_MIME_TYPES: frozenset[str] = frozenset(get_args(StorageMimeType))
"""Runtime view derived from ``StorageMimeType`` to prevent drift."""

BlobStatus = Literal["ready", "pending", "error"]
FinalizeBlobStatus = Literal["ready", "error"]
BlobCreator = Literal["user", "assistant", "pipeline"]
BlobRunLinkDirection = Literal["input", "output"]

# Runtime frozensets are derived from the Literal aliases so static and
# runtime views share one edit site. These mirror DB CHECK constraints
# and are used by write-boundary assertions and Tier 1 read guards.
BLOB_STATUSES: frozenset[str] = frozenset(get_args(BlobStatus))
FINALIZE_BLOB_STATUSES: frozenset[str] = frozenset(get_args(FinalizeBlobStatus))
BLOB_CREATORS: frozenset[str] = frozenset(get_args(BlobCreator))
BLOB_RUN_LINK_DIRECTIONS: frozenset[str] = frozenset(get_args(BlobRunLinkDirection))

# Public authoring sentinel used when a blob-backed source has no public path.
BLOB_REF_PATH_PREFIX = "blob:"

_FORK_BLOB_NAMESPACE = UUID("d9e427b4-6f14-59ba-9f45-2ad41a923fb7")
_FORK_BLOB_SCHEMA = "elspeth.session-fork-blob.v1"


def fork_blob_id(*, target_session_id: UUID, source_blob_id: UUID) -> UUID:
    """Return the public deterministic identity for one forked blob."""
    if type(target_session_id) is not UUID:
        raise TypeError(f"target_session_id must be UUID, got {type(target_session_id).__name__}")
    if type(source_blob_id) is not UUID:
        raise TypeError(f"source_blob_id must be UUID, got {type(source_blob_id).__name__}")
    return uuid5(
        _FORK_BLOB_NAMESPACE,
        canonical_json(
            {
                "schema": _FORK_BLOB_SCHEMA,
                "target_session_id": str(target_session_id),
                "source_blob_id": str(source_blob_id),
            }
        ),
    )


@dataclass(frozen=True, slots=True)
class BlobForkPlanEntry:
    """One exact source-to-child blob custody item frozen at fork staging."""

    source_blob_id: UUID
    target_blob_id: UUID
    content_hash: str
    size_bytes: int

    def __post_init__(self) -> None:
        if type(self.source_blob_id) is not UUID or type(self.target_blob_id) is not UUID:
            raise TypeError("BlobForkPlanEntry ids must be exact UUID values")
        if (
            type(self.content_hash) is not str
            or len(self.content_hash) != 64
            or any(character not in "0123456789abcdef" for character in self.content_hash)
        ):
            raise ValueError("BlobForkPlanEntry.content_hash must be lowercase SHA-256")
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise TypeError("BlobForkPlanEntry.size_bytes must be a non-negative exact integer")


@dataclass(frozen=True, slots=True)
class BlobForkWriteFence:
    """Exact session-operation receipt lease authorizing staged-child blob writes."""

    source_session_id: UUID
    target_session_id: UUID
    operation_id: str
    lease_token: str
    attempt: int

    def __post_init__(self) -> None:
        if type(self.source_session_id) is not UUID or type(self.target_session_id) is not UUID:
            raise TypeError("BlobForkWriteFence session ids must be exact UUID values")
        if type(self.operation_id) is not str or not 1 <= len(self.operation_id) <= 128:
            raise ValueError("BlobForkWriteFence.operation_id must be a non-empty bounded string")
        if type(self.lease_token) is not str or not 1 <= len(self.lease_token) <= 256:
            raise ValueError("BlobForkWriteFence.lease_token must be a non-empty bounded string")
        if type(self.attempt) is not int or self.attempt < 1:
            raise TypeError("BlobForkWriteFence.attempt must be a positive exact integer")


@dataclass(frozen=True, slots=True)
class BlobRecord:
    """Represents a row from the blobs table.

    Inline-blob provenance fields are populated only for LLM-authored
    modalities. The database enforces their all-or-nothing invariant;
    web blob read guards mirror the enum-membership checks.
    """

    id: UUID
    session_id: UUID
    filename: str
    mime_type: StorageMimeType
    size_bytes: int
    content_hash: str | None
    storage_path: str
    created_at: datetime
    created_by: BlobCreator
    source_description: str | None
    status: BlobStatus
    creation_modality: CreationModality
    created_from_message_id: str | None
    creating_model_identifier: str | None
    creating_model_version: str | None
    creating_provider: str | None
    creating_composer_skill_hash: str | None
    creating_arguments_hash: str | None


@dataclass(frozen=True, slots=True)
class InlineCustodyRequest:
    """Exact bytes and provenance for one idempotent inline-source write.

    ``content`` is deliberately excluded from ``repr`` because these requests
    can cross exception and diagnostic boundaries. The deterministic identity
    is derived by the blob service from its SHA-256 digest, never by rendering
    the bytes into logs or audit records.
    """

    session_id: UUID
    filename: str
    content: bytes = field(repr=False)
    mime_type: AllowedMimeType
    source_description: str | None
    creation_modality: CreationModality
    created_from_message_id: str
    creating_model_identifier: str | None
    creating_model_version: str | None
    creating_provider: str | None
    creating_composer_skill_hash: str | None
    creating_arguments_hash: str | None
    identity_arguments_hash: str | None = None


@dataclass(frozen=True, slots=True)
class BlobRunLinkRecord:
    """Represents a row from the blob_run_links table."""

    blob_id: UUID
    run_id: UUID
    direction: BlobRunLinkDirection


def _guard_frozen_attr(instance: Exception, name: str, value: object) -> None:
    """Prevent post-construction mutation of declared exception payloads.

    Exception-chain dunders remain writable so ``raise ... from ...`` and
    ``add_note()`` continue to work. First-time writes during ``__init__``
    are allowed; subsequent reassignment raises.
    """
    frozen: frozenset[str] = type(instance)._FROZEN_ATTRS  # type: ignore[attr-defined]
    if name in frozen and name in instance.__dict__:
        raise AttributeError(
            f"{type(instance).__name__}.{name} is frozen after construction; "
            "exception attributes flow into HTTP responses and audit telemetry."
        )
    Exception.__setattr__(instance, name, value)


class BlobError(Exception):
    """Base class for structured blob lifecycle errors."""


class BlobNotFoundError(BlobError):
    """Raised when a blob lookup fails."""

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"blob_id"})

    def __init__(self, blob_id: str) -> None:
        super().__init__(f"Blob {blob_id} not found")
        self.blob_id = blob_id

    def __setattr__(self, name: str, value: object) -> None:
        _guard_frozen_attr(self, name, value)


class BlobActiveRunError(BlobError):
    """Raised when attempting to delete a blob linked to an active run."""

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"blob_id", "run_id"})

    def __init__(self, blob_id: str, *, run_id: str) -> None:
        super().__init__(f"Blob {blob_id} is linked to active run {run_id} and cannot be deleted")
        self.blob_id = blob_id
        self.run_id = run_id

    def __setattr__(self, name: str, value: object) -> None:
        _guard_frozen_attr(self, name, value)


class BlobPendingProposalError(BlobError):
    """Raised when a pending proposal still authorizes use of a blob."""

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"blob_id", "proposal_id"})

    def __init__(self, blob_id: str, *, proposal_id: str) -> None:
        super().__init__(f"Blob {blob_id} is referenced by pending proposal {proposal_id} and cannot be deleted")
        self.blob_id = blob_id
        self.proposal_id = proposal_id

    def __setattr__(self, name: str, value: object) -> None:
        _guard_frozen_attr(self, name, value)


class BlobInProgressForkError(BlobError):
    """Raised when deletion would invalidate a frozen session-fork plan."""

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"blob_id", "operation_id"})

    def __init__(self, blob_id: str, *, operation_id: str) -> None:
        super().__init__(f"Blob {blob_id} is frozen by in-progress session fork {operation_id} and cannot be deleted")
        self.blob_id = blob_id
        self.operation_id = operation_id

    def __setattr__(self, name: str, value: object) -> None:
        _guard_frozen_attr(self, name, value)


class BlobForkFenceLostError(BlobError):
    """Raised before a staged-child blob write when its exact lease is no longer live."""

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"operation_id", "attempt"})

    def __init__(self, operation_id: str, *, attempt: int) -> None:
        super().__init__(f"Session fork {operation_id} attempt {attempt} no longer owns its blob-write fence")
        self.operation_id = operation_id
        self.attempt = attempt

    def __setattr__(self, name: str, value: object) -> None:
        _guard_frozen_attr(self, name, value)


class BlobQuotaExceededError(BlobError):
    """Raised when a blob creation would exceed the session storage quota."""

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"session_id", "current_bytes", "limit_bytes"})

    def __init__(self, session_id: str, *, current_bytes: int, limit_bytes: int) -> None:
        super().__init__(f"Session {session_id} blob storage ({current_bytes} bytes) would exceed quota ({limit_bytes} bytes)")
        self.session_id = session_id
        self.current_bytes = current_bytes
        self.limit_bytes = limit_bytes

    def __setattr__(self, name: str, value: object) -> None:
        _guard_frozen_attr(self, name, value)


class IdentityStorageQuotaExceededError(BlobQuotaExceededError):
    """The identity's live blobs would exceed its cap or the container ceiling."""

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset(
        {"session_id", "current_bytes", "limit_bytes", "identity_id", "cap", "ceiling", "usage", "additional_bytes", "scope"}
    )

    def __init__(
        self,
        session_id: str,
        *,
        identity_id: str,
        cap: int | None,
        ceiling: int | None,
        usage: int,
        additional_bytes: int,
        scope: Literal["identity", "container"] | None = None,
    ) -> None:
        bounds = [bound for bound in (cap, ceiling) if bound is not None]
        if not bounds:
            raise ValueError("IdentityStorageQuotaExceededError requires a cap or ceiling")
        if scope is None:
            # Legacy direct callers supplied one shared measure for both bounds.
            scope = "container" if cap is None or (ceiling is not None and ceiling < cap) else "identity"
        limit = cap if scope == "identity" else ceiling
        if limit is None:
            raise ValueError("Storage refusal scope requires its matching limit")
        subject = f"Identity {identity_id}" if scope == "identity" else "Shared container"
        BlobError.__init__(
            self,
            f"{subject} blob storage ({usage} bytes) plus {additional_bytes} bytes would exceed its storage quota ({limit} bytes)",
        )
        self.session_id = session_id
        self.current_bytes = usage
        self.limit_bytes = limit
        self.identity_id = identity_id
        self.cap = cap
        self.ceiling = ceiling
        self.usage = usage
        self.additional_bytes = additional_bytes
        self.scope = scope


class StorageAccountingUnavailableError(BlobError):
    """A byte admitting write cannot establish its storage accounting."""

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"session_id"})

    def __init__(self, session_id: str) -> None:
        super().__init__(f"Storage accounting for session {session_id} is unavailable; the blob write is refused")
        self.session_id = session_id

    def __setattr__(self, name: str, value: object) -> None:
        _guard_frozen_attr(self, name, value)


class BlobStateError(BlobError):
    """Raised when a blob's status precludes the requested operation."""

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"blob_id"})

    def __init__(self, blob_id: str, *, message: str) -> None:
        super().__init__(message)
        self.blob_id = blob_id

    def __setattr__(self, name: str, value: object) -> None:
        _guard_frozen_attr(self, name, value)


class BlobIntegrityError(BlobError):
    """Raised when a blob's on-disk content does not match its stored hash.

    This is a Tier 1 integrity violation: the system wrote both the file
    and the hash, so mismatch means corruption, tampering, or a write-path
    bug. Callers must propagate it rather than batching or suppressing it.
    """

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"blob_id", "expected_hash", "actual_hash"})

    def __init__(self, blob_id: str, *, expected: str, actual: str) -> None:
        super().__init__(f"Blob {blob_id} content integrity failure: stored hash {expected[:16]}... != computed hash {actual[:16]}...")
        self.blob_id = blob_id
        self.expected_hash = expected
        self.actual_hash = actual

    def __setattr__(self, name: str, value: object) -> None:
        _guard_frozen_attr(self, name, value)


class BlobContentMissingError(BlobError):
    """Raised when a ready blob row points at an absent backing file.

    Distinct from ``BlobNotFoundError``: metadata exists and claims the
    blob is ready, but the committed bytes are gone. This is a Tier 1
    integrity failure.
    """

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"blob_id", "storage_path"})

    def __init__(self, blob_id: str, *, storage_path: str) -> None:
        super().__init__(f"Blob {blob_id} content missing: ready metadata points at absent backing file {storage_path}")
        self.blob_id = blob_id
        self.storage_path = storage_path

    def __setattr__(self, name: str, value: object) -> None:
        _guard_frozen_attr(self, name, value)


InlineBlobNotAdmittedReason = Literal["unverified", "oversized", "aggregate_oversized"]


class InlineBlobNotAdmittedError(BlobStateError):
    """A preflight inline-blob snapshot holds no verified bytes for this blob.

    ``unverified``: the blob was missing, not ready, its hash disagreed with
    the marker, or it was never part of the snapshot. ``oversized`` and
    ``aggregate_oversized``: its bytes exceed the per-reference or the
    aggregate inline cap, named by ``limit_bytes``; runtime substitution
    enforces the same caps, so such a reference can never run.

    A ``BlobStateError`` so consumers that already map a not-ready blob to a
    field-scoped refusal keep doing so.
    """

    _FROZEN_ATTRS: ClassVar[frozenset[str]] = frozenset({"blob_id", "reason", "limit_bytes"})

    def __init__(self, blob_id: str, *, reason: InlineBlobNotAdmittedReason, limit_bytes: int | None) -> None:
        if (reason == "unverified") != (limit_bytes is None):
            raise ValueError("InlineBlobNotAdmittedError: limit_bytes is required exactly for an oversized reason")
        if reason == "unverified":
            message = f"Blob {blob_id} has no verified inline bytes in this snapshot"
        else:
            scope = "per-file" if reason == "oversized" else "aggregate"
            message = f"Blob {blob_id} exceeds the {scope} inline limit of {limit_bytes} bytes"
        super().__init__(blob_id, message=message)
        self.reason = reason
        self.limit_bytes = limit_bytes


@dataclass(frozen=True, slots=True)
class BlobFinalizationError:
    """Record of a per-blob finalization failure.

    Returned in ``BlobFinalizationResult.errors`` so callers decide how
    to surface failures without the blob service owning that policy.
    """

    blob_id: UUID
    exc_type: str
    detail: str


@dataclass(frozen=True, slots=True)
class BlobFinalizationResult:
    """Result of batch blob finalization: successes and per-blob errors.

    Partial failure is expected: one blob's operational error must not
    prevent finalization of remaining blobs.
    """

    finalized: Sequence[BlobRecord]
    errors: Sequence[BlobFinalizationError]

    def __post_init__(self) -> None:
        freeze_fields(self, "finalized", "errors")


@dataclass(frozen=True, slots=True)
class BlobForkCleanupError:
    """One explicit failure while cleaning a fork child blob."""

    blob_id: UUID
    exc_type: str
    detail: str


@dataclass(frozen=True, slots=True)
class BlobForkCleanupResult:
    """Idempotent whole-child fork cleanup outcome."""

    deleted_ids: Sequence[UUID]
    errors: Sequence[BlobForkCleanupError]

    def __post_init__(self) -> None:
        freeze_fields(self, "deleted_ids", "errors")


class BlobServiceProtocol(Protocol):
    """Protocol for blob persistence and lifecycle operations."""

    async def create_blob(
        self,
        session_id: UUID,
        filename: str,
        content: bytes,
        mime_type: StorageMimeType,
        created_by: BlobCreator = "user",
        source_description: str | None = None,
        *,
        session_operation_context: SessionOperationContext,
        origin: UserRequest | SnapshotImport,
    ) -> BlobRecord:
        """Create a blob from content bytes.

        Writes content to storage, computes its hash, and persists
        metadata. ``session_operation_context`` is the caller's exact
        session-operation fence (a CREATE or COMPOSE operation on
        ``session_id``); the write is refused when the fence is stale or the
        context does not own the session.
        """
        ...

    async def reserve_inline_custody(
        self,
        request: InlineCustodyRequest,
        *,
        session_operation_context: SessionOperationContext,
        origin: EffectOrigin,
        effect_arguments: EffectArgumentsDigest,
    ) -> BlobRecord:
        """Idempotently materialize one deterministic inline-source blob."""
        ...

    async def get_blob(
        self,
        blob_id: UUID,
        *,
        session_operation_context: SessionOperationContext,
    ) -> BlobRecord:
        """Get blob metadata under the caller's session-operation fence.

        Raises ``BlobNotFoundError`` if missing — or if the blob is not in
        the custody of the fence's session, so a foreign blob is
        indistinguishable from a missing one.
        """
        ...

    def get_blob_sync(self, blob_id: UUID, context: SessionOperationContext) -> BlobRecord:
        """Get scoped metadata synchronously for a preflight worker."""
        ...

    def get_blobs_sync(self, blob_ids: Iterable[UUID], context: SessionOperationContext) -> tuple[BlobRecord, ...]:
        """Get several blobs' scoped metadata in one fenced transaction, in ascending id order.

        Every record is read under one exact-fence check, so all of them come
        from one snapshot. A blob that is missing or outside the fence's
        session custody fails the whole read with ``BlobNotFoundError``, as
        ``get_blob_sync`` does for one. Duplicate ids are read once; no ids
        returns ``()`` without opening a transaction.
        """
        ...

    def read_blob_content_sync(self, blob_id: UUID, context: SessionOperationContext) -> tuple[BlobRecord, bytes]:
        """Read one fenced, verified metadata/content version in a preflight worker."""
        ...

    async def list_blobs(
        self,
        session_id: UUID,
        limit: int | None = 50,
        offset: int = 0,
    ) -> list[BlobRecord]:
        """List blobs for a session, newest first."""
        ...

    async def delete_blob(
        self,
        blob_id: UUID,
        *,
        session_operation_context: SessionOperationContext,
        origin: EffectOrigin,
    ) -> None:
        """Delete blob metadata and backing file under an ARCHIVE/COMPOSE fence.

        Raises ``BlobActiveRunError`` if linked to an active run,
        ``BlobPendingProposalError`` if a pending proposal retains the blob,
        and ``BlobNotFoundError`` if the blob does not exist or is not in the
        custody of the fence's session.
        """
        ...

    async def read_blob_content(
        self,
        blob_id: UUID,
        *,
        session_operation_context: SessionOperationContext,
    ) -> bytes:
        """Read the raw content of a ready blob under a read-capable fence.

        Only ready blobs are readable. The stored hash is verified before
        bytes are returned. Operational misses raise ``BlobNotFoundError``
        or ``BlobStateError``; integrity anomalies raise
        ``BlobContentMissingError`` or ``BlobIntegrityError``. A stale fence
        raises before any byte is read.
        """
        ...

    async def read_blob_content_prefix_verified(
        self,
        blob_id: UUID,
        *,
        prefix_bytes: int,
        session_operation_context: SessionOperationContext,
    ) -> tuple[bytes, str, int]:
        """Stream a ready blob, verifying its full content hash incrementally.

        Mirrors :meth:`read_blob_content`'s lifecycle and integrity guards
        (only ready blobs readable; a missing backing file raises
        ``BlobContentMissingError``; a hash mismatch raises
        ``BlobIntegrityError``; a NULL stored hash raises
        ``AuditIntegrityError``) but never materializes the full blob in
        memory: content is read and hashed in bounded chunks, retaining
        only the first ``prefix_bytes`` bytes. Memory use is O(chunk size +
        ``prefix_bytes``) regardless of blob size.

        Returns ``(prefix, verified_content_hash, total_size_bytes)`` where
        ``prefix`` is at most ``prefix_bytes`` long and ``verified_content_hash``
        is the sha256 hex digest already confirmed to match the blob's stored
        ``content_hash``.
        """
        ...

    async def read_blob_preview(
        self,
        blob_id: UUID,
        *,
        limit_bytes: int,
        session_operation_context: SessionOperationContext,
    ) -> tuple[bytes, bool]:
        """Read at most ``limit_bytes`` of a ready blob for an inline preview.

        Returns ``(prefix, truncated)``. Shares ``read_blob_content``'s
        lifecycle, missing-file, and fence guards but does not verify the
        full content hash, because that would require reading the whole
        blob and defeat the preview's resource cap.
        """
        ...

    async def link_blob_to_run(
        self,
        blob_id: UUID,
        run_id: UUID,
        direction: BlobRunLinkDirection,
        *,
        session_operation_context: SessionOperationContext,
    ) -> None:
        """Record a blob-to-run linkage under the run's EXECUTE fence.

        Raises ``RuntimeError`` if direction is outside the declared
        closed set or the blob and run belong to different sessions.
        """
        ...

    async def get_blob_run_links(
        self,
        blob_id: UUID,
    ) -> list[BlobRunLinkRecord]:
        """Get all run links for a blob."""
        ...

    async def copy_blobs_for_fork(
        self,
        source_session_id: UUID,
        target_session_id: UUID,
        plan: tuple[BlobForkPlanEntry, ...],
        write_fence: BlobForkWriteFence,
        *,
        checkpoint: Callable[[], Awaitable[None]],
    ) -> dict[UUID, BlobRecord]:
        """Copy exactly the frozen plan from source to target session.

        ``checkpoint`` is awaited around each potentially long content copy so
        the caller can renew and verify its operation receipt lease.
        """
        ...

    async def cleanup_blobs_for_fork(
        self,
        source_session_id: UUID,
        target_session_id: UUID,
        operation_id: str,
        *,
        live_write_fence: BlobForkWriteFence | None = None,
    ) -> BlobForkCleanupResult:
        """Clean blobs from the named source's same-principal fork child.

        By default the exact parent operation must already be failed. During
        same-request compensation, ``live_write_fence`` instead authorizes
        cleanup while the operation still owns its staged child, allowing the
        caller to settle the final failure reason exactly once afterward.
        """
        ...

    def run_output_write_admission(
        self,
        run_id: UUID,
        *,
        session_operation_context: SessionOperationContext,
        until_answered: Callable[[Callable[[], None]], None],
    ) -> AbstractContextManager[None]:
        """Bind every local output write to durable, pre-write capacity.

        ``until_answered`` runs each of its store statements and decides how
        long one that gets no answer is tried again.
        """
        ...

    async def finalize_run_output_blobs(
        self,
        run_id: UUID,
        success: bool,
        *,
        session_operation_context: SessionOperationContext,
    ) -> BlobFinalizationResult:
        """Finalize pending output blobs for a completed or failed run.

        Processes each blob independently and returns both successful
        finalizations and per-blob error records. Runs under the run's
        EXECUTE fence; the run must be in the custody of the fence's session.
        """
        ...


BlobDeletionPhase = Literal["intent", "staged", "purge_pending"]


BlobReplacementPhase = Literal["intent", "swap_pending", "purge_pending"]
_BLOB_DELETION_PHASES = frozenset(literal_values(BlobDeletionPhase))
_BLOB_REPLACEMENT_PHASES = frozenset(literal_values(BlobReplacementPhase))


@dataclass(frozen=True, slots=True)
class BlobAtomicDeletionObligation:
    """Post-commit purge from the live atomic deletion driver.

    Atomic drivers delete metadata and insert this obligation together. They
    record paths and timestamps, but no operation or content-hash evidence;
    callers must not treat this narrower obligation as a qualified plan.
    """

    blob_id: UUID
    session_id: UUID
    storage_path: str
    tombstone_path: str | None
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if type(self.blob_id) is not UUID or type(self.session_id) is not UUID:
            raise TypeError("BlobAtomicDeletionObligation identities must be exact UUID values")
        if type(self.storage_path) is not str or not self.storage_path.strip():
            raise ValueError("BlobAtomicDeletionObligation.storage_path must be nonblank")
        if self.tombstone_path is not None:
            if type(self.tombstone_path) is not str or not self.tombstone_path.strip():
                raise ValueError("BlobAtomicDeletionObligation.tombstone_path must be nonblank when present")
            if self.storage_path == self.tombstone_path:
                raise ValueError("BlobAtomicDeletionObligation paths must differ")
        if type(self.created_at) is not datetime or type(self.updated_at) is not datetime:
            raise TypeError("BlobAtomicDeletionObligation timestamps must be exact datetimes")
        if self.created_at.utcoffset() is None or self.updated_at.utcoffset() is None:
            raise ValueError("BlobAtomicDeletionObligation timestamps must be timezone-aware")
        if self.updated_at < self.created_at:
            raise ValueError("BlobAtomicDeletionObligation.updated_at must not precede created_at")


@dataclass(frozen=True, slots=True)
class BlobDeletionPlan:
    """Durable, operation-qualified filesystem deletion obligation."""

    blob_id: UUID
    session_id: UUID
    storage_path: str
    tombstone_path: str
    operation_id: str
    operation_epoch: int
    operation_kind: SessionOperationKind
    phase: BlobDeletionPhase
    blob_snapshot_hash: str
    expected_file_present: bool
    expected_file_size: int | None
    expected_file_hash: str | None
    created_at: datetime
    updated_at: datetime
    blob: BlobRecord | None

    def __post_init__(self) -> None:
        if type(self.blob_id) is not UUID or type(self.session_id) is not UUID:
            raise TypeError("BlobDeletionPlan identities must be exact UUID values")
        if type(self.storage_path) is not str or not self.storage_path.strip():
            raise ValueError("BlobDeletionPlan.storage_path must be nonblank")
        if type(self.tombstone_path) is not str or not self.tombstone_path.strip():
            raise ValueError("BlobDeletionPlan.tombstone_path must be nonblank")
        if self.storage_path == self.tombstone_path:
            raise ValueError("BlobDeletionPlan paths must differ")
        if type(self.operation_id) is not str or not self.operation_id.strip():
            raise ValueError("BlobDeletionPlan.operation_id must be nonblank")
        if type(self.operation_epoch) is not int or self.operation_epoch < 1:
            raise ValueError("BlobDeletionPlan.operation_epoch must be positive")
        if type(self.operation_kind) is not SessionOperationKind or self.operation_kind not in {
            SessionOperationKind.ARCHIVE,
            SessionOperationKind.COMPOSE,
            SessionOperationKind.PROPOSAL,
            SessionOperationKind.SESSION_FORK,
        }:
            raise ValueError("BlobDeletionPlan.operation_kind is invalid")
        if self.phase not in _BLOB_DELETION_PHASES:
            raise ValueError("BlobDeletionPlan.phase is invalid")
        if (
            type(self.blob_snapshot_hash) is not str
            or len(self.blob_snapshot_hash) != 64
            or any(character not in "0123456789abcdef" for character in self.blob_snapshot_hash)
        ):
            raise ValueError("BlobDeletionPlan.blob_snapshot_hash must be lowercase SHA-256")
        self.require_file_evidence(self.expected_file_present, self.expected_file_size, self.expected_file_hash)
        if type(self.created_at) is not datetime or type(self.updated_at) is not datetime:
            raise TypeError("BlobDeletionPlan timestamps must be exact datetimes")
        if self.created_at.utcoffset() is None or self.updated_at.utcoffset() is None:
            raise ValueError("BlobDeletionPlan timestamps must be timezone-aware")
        if self.updated_at < self.created_at:
            raise ValueError("BlobDeletionPlan.updated_at must not precede created_at")
        if self.blob is not None and (type(self.blob) is not BlobRecord or self.blob.id != self.blob_id):
            raise ValueError("BlobDeletionPlan.blob must match blob_id")

    @staticmethod
    def require_file_evidence(present: bool, size: int | None, digest: str | None) -> None:
        """Admission and durable preparation use exactly the same evidence domain."""
        if type(present) is not bool:
            raise TypeError("BlobDeletionPlan.expected_file_present must be bool")
        if present:
            if type(size) is not int or size < 0:
                raise ValueError("BlobDeletionPlan.expected_file_size must be non-negative when bytes are present")
            if type(digest) is not str or len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
                raise ValueError("BlobDeletionPlan.expected_file_hash must be lowercase SHA-256 when bytes are present")
        elif size is not None or digest is not None:
            raise ValueError("BlobDeletionPlan absent-file evidence must not carry size or hash")


@dataclass(frozen=True, slots=True)
class BlobReplacementPlan:
    """Durable, invocation-qualified filesystem replacement obligation."""

    replacement_id: UUID
    blob_id: UUID
    session_id: UUID
    storage_path: str
    staging_path: str
    backup_path: str
    operation_id: str
    operation_epoch: int
    operation_kind: SessionOperationKind
    lease_token: str
    owner_instance_id: str
    phase: BlobReplacementPhase
    old_blob_snapshot_hash: str
    replacement_blob_snapshot_hash: str
    created_at: datetime
    updated_at: datetime
    old_blob: BlobRecord
    replacement_blob: BlobRecord

    def __post_init__(self) -> None:
        if type(self.replacement_id) is not UUID or type(self.blob_id) is not UUID or type(self.session_id) is not UUID:
            raise TypeError("BlobReplacementPlan identities must be exact UUID values")
        # Every field is read directly: this is a type ELSPETH owns, so a
        # reflective getattr would only hide a misspelt field name behind a
        # confident AttributeError-free probe (ADR-032; masquerade gate).
        for field_name, text in (
            ("storage_path", self.storage_path),
            ("staging_path", self.staging_path),
            ("backup_path", self.backup_path),
            ("operation_id", self.operation_id),
            ("lease_token", self.lease_token),
            ("owner_instance_id", self.owner_instance_id),
        ):
            if type(text) is not str or not text.strip():
                raise ValueError(f"BlobReplacementPlan.{field_name} must be nonblank")
        if len({self.storage_path, self.staging_path, self.backup_path}) != 3:
            raise ValueError("BlobReplacementPlan paths must be distinct")
        if type(self.operation_epoch) is not int or self.operation_epoch < 1:
            raise ValueError("BlobReplacementPlan.operation_epoch must be positive")
        if type(self.operation_kind) is not SessionOperationKind or self.operation_kind not in {
            SessionOperationKind.COMPOSE,
            SessionOperationKind.PROPOSAL,
        }:
            raise ValueError("BlobReplacementPlan.operation_kind must be COMPOSE or PROPOSAL")
        if self.phase not in _BLOB_REPLACEMENT_PHASES:
            raise ValueError("BlobReplacementPlan.phase is invalid")
        for field_name, digest in (
            ("old_blob_snapshot_hash", self.old_blob_snapshot_hash),
            ("replacement_blob_snapshot_hash", self.replacement_blob_snapshot_hash),
        ):
            if type(digest) is not str or len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
                raise ValueError(f"BlobReplacementPlan.{field_name} must be lowercase SHA-256")
        if type(self.created_at) is not datetime or type(self.updated_at) is not datetime:
            raise TypeError("BlobReplacementPlan timestamps must be exact datetimes")
        if self.created_at.utcoffset() is None or self.updated_at.utcoffset() is None:
            raise ValueError("BlobReplacementPlan timestamps must be timezone-aware")
        if self.updated_at < self.created_at:
            raise ValueError("BlobReplacementPlan.updated_at must not precede created_at")
        if type(self.old_blob) is not BlobRecord or type(self.replacement_blob) is not BlobRecord:
            raise TypeError("BlobReplacementPlan snapshots must be exact BlobRecord values")
        if self.old_blob.id != self.blob_id or self.replacement_blob.id != self.blob_id:
            raise ValueError("BlobReplacementPlan snapshots must match blob_id")
        if self.old_blob.session_id != self.session_id or self.replacement_blob.session_id != self.session_id:
            raise ValueError("BlobReplacementPlan snapshots must match session_id")
        if self.old_blob.storage_path != self.storage_path or self.replacement_blob.storage_path != self.storage_path:
            raise ValueError("BlobReplacementPlan snapshots must match storage_path")
        if blob_record_snapshot_hash(self.old_blob) != self.old_blob_snapshot_hash:
            raise ValueError("BlobReplacementPlan old snapshot hash does not match metadata")
        if blob_record_snapshot_hash(self.replacement_blob) != self.replacement_blob_snapshot_hash:
            raise ValueError("BlobReplacementPlan replacement snapshot hash does not match metadata")

    def require_current_metadata(self, current: BlobRecord | None) -> None:
        """Recovery and admission require the same complete phase snapshot."""
        if current != (self.replacement_blob if self.phase == "purge_pending" else self.old_blob):
            raise AuditIntegrityError("replacement recovery metadata differs from the complete durable snapshot")


@dataclass(frozen=True, slots=True)
class BlobMutationObservation:
    """Transient fenced metadata/debt observation; grants no durable admission."""

    blob: BlobRecord | None
    deletion: BlobDeletionPlan | BlobAtomicDeletionObligation | None
    replacement: BlobReplacementPlan | None


@dataclass(frozen=True, slots=True)
class BlobCreationObligation:
    """Exact pending reservation left for a later current operation."""

    record: BlobRecord
    operation_id: str
    operation_epoch: int
    operation_kind: SessionOperationKind

    def __post_init__(self) -> None:
        if type(self.record) is not BlobRecord or self.record.status != "pending":
            raise ValueError("BlobCreationObligation.record must be an exact pending blob")
        if type(self.operation_id) is not str or not self.operation_id.strip():
            raise ValueError("BlobCreationObligation.operation_id must be nonblank")
        if type(self.operation_epoch) is not int or self.operation_epoch < 1:
            raise ValueError("BlobCreationObligation.operation_epoch must be positive")
        if type(self.operation_kind) is not SessionOperationKind or self.operation_kind not in {
            SessionOperationKind.CREATE,
            SessionOperationKind.COMPOSE,
            SessionOperationKind.PROPOSAL,
        }:
            raise ValueError("BlobCreationObligation.operation_kind is invalid")


def blob_record_snapshot_hash(record: BlobRecord) -> str:
    """Hash every persisted blob field used by deletion admission."""
    if type(record) is not BlobRecord:
        raise TypeError("record must be an exact BlobRecord")
    payload = {
        "id": str(record.id),
        "session_id": str(record.session_id),
        "filename": record.filename,
        "mime_type": record.mime_type,
        "size_bytes": record.size_bytes,
        "content_hash": record.content_hash,
        "storage_path": record.storage_path,
        "created_at": record.created_at.isoformat(),
        "created_by": record.created_by,
        "source_description": record.source_description,
        "status": record.status,
        "creation_modality": record.creation_modality.value,
        "created_from_message_id": record.created_from_message_id,
        "creating_model_identifier": record.creating_model_identifier,
        "creating_model_version": record.creating_model_version,
        "creating_provider": record.creating_provider,
        "creating_composer_skill_hash": record.creating_composer_skill_hash,
        "creating_arguments_hash": record.creating_arguments_hash,
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def names_same_blob(value: str, blob_id: str) -> bool:
    """Whether ``value`` names the blob ``blob_id``: the same UUID, in either hex case.

    ``blob_id`` must be the canonical identifier from owned blob metadata.
    This comparison is not a UUID validator for two arbitrary input strings.

    The binding path admits exactly one spelling variance — ``is_widened_blob_ref``
    matches a ``blob_ref`` against the hyphenated UUID form with ``[0-9a-fA-F]``
    digits and the runtime binds it through ``UUID(...)`` — so an upper-case
    marker the LLM authored is the SAME bound blob as the lower-case id the
    store records. A retention guard that compared spellings read such a
    bound blob as unbound (elspeth-f123a7b3d2). Two hyphenated UUID texts
    denote one UUID iff they are equal ignoring case, so that is the whole
    comparison; a braced or unhyphenated spelling is rejected by the contract,
    never bound, and therefore a non-match here — as is any non-UUID string,
    which cannot name a blob at all. No parse, no exception path.
    """
    return value.lower() == blob_id.lower()
