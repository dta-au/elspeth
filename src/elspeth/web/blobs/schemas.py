"""Pydantic request/response models for blob API endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from elspeth.contracts.blobs import STORAGE_MIME_TYPES, BlobQuotaExceededError, IdentityStorageQuotaExceededError
from elspeth.web.blobs.protocol import (
    AllowedMimeType,
    BlobCreator,
    BlobStatus,
    StorageMimeType,
)
from elspeth.web.blobs.service import sanitize_filename

_BLOB_BYTES_CONTENT = {mime: {"schema": {"type": "string", "format": "binary"}} for mime in sorted(STORAGE_MIME_TYPES)}
BLOB_DOWNLOAD_RESPONSE = {
    "description": "Stored file bytes, with the recorded media type.",
    "content": _BLOB_BYTES_CONTENT,
    "headers": {"Content-Disposition": {"schema": {"type": "string"}}, "X-Content-SHA256": {"schema": {"type": "string"}}},
}
BLOB_PREVIEW_RESPONSE = {
    "description": "A bounded prefix, with the recorded media type.",
    "content": _BLOB_BYTES_CONTENT,
    "headers": {"X-Preview-Truncated": {"schema": {"type": "boolean"}}, "X-Preview-Limit": {"schema": {"type": "integer"}}},
}


def session_storage_quota_detail(exc: BlobQuotaExceededError, needed: int | None = None) -> dict[str, str | None]:
    detail = {
        "error_type": "storage_quota_exceeded",
        "dimension": "storage",
        "scope": "session",
        "limit": str(exc.limit_bytes),
        "cap": None,
        "ceiling": None,
        "usage": str(exc.current_bytes),
        **({"needed": str(needed)} if needed is not None else {}),
    }
    if type(exc) is IdentityStorageQuotaExceededError:
        detail.update(scope=exc.scope, detail=str(exc), cap=None if exc.cap is None else str(exc.cap))
        detail["ceiling"] = None if exc.ceiling is None else str(exc.ceiling)
    return detail


# Wire-form Literal mirror of contracts.enums.CreationModality (Phase 5a
# Task 2.5). The API surface uses a Literal alias rather than the StrEnum
# directly so the strict-mode Pydantic ``_StrictResponse`` can accept the
# value as a plain string (StrEnum strict validation requires the actual
# enum instance, which would force every test fixture and route caller
# to import the enum just to construct a response). The mapping to the
# StrEnum happens at the L3 read boundary in
# ``elspeth.web.blobs.service._row_to_blob_record``.
BlobCreationModalityWire = Literal[
    "verbatim",
    "llm_generated",
    "disambiguated",
    "llm_generated_then_amended",
]


class _StrictResponse(BaseModel):
    """Tier 1 base for blob responses — no coercion, no extras.

    ``extra="forbid"`` is load-bearing here: it mechanically enforces the
    "storage_path is never included" promise in ``BlobMetadataResponse``.
    A future refactor that accidentally forwards ``record.storage_path``
    into the response constructor crashes rather than leaking the
    internal filesystem path to clients.
    """

    model_config = ConfigDict(strict=True, extra="forbid")


class BlobMetadataResponse(_StrictResponse):
    """Response for blob metadata endpoints.

    storage_path is never included — it's an internal implementation detail.

    The narrowed ``mime_type``, ``created_by``, and ``status`` types give
    typed API consumers exhaustive-match support: a ``match body.status``
    block across (ready, pending, error) is statically checkable, and
    drift from the DB CHECK constraints is caught at API schema time
    rather than by the client's runtime handling.
    """

    id: str
    session_id: str
    filename: str
    mime_type: StorageMimeType
    size_bytes: int
    content_hash: str | None
    created_at: datetime
    created_by: BlobCreator
    source_description: str | None = None
    status: BlobStatus
    # Inline-blob provenance (Phase 5a Task 2.5). ``creation_modality`` is
    # typed as the closed enum so a typed API consumer's ``match`` block
    # over the four modality values is exhaustive at the type system
    # level; drift from the DB CHECK is caught at API schema time rather
    # than by the client's runtime handling.  The ``creating_*`` fields
    # are nullable because the four modalities split into "verbatim"
    # (all NULL) and the three LLM-authored variants (all non-NULL); the
    # all-or-nothing invariant is enforced upstream at the DB CHECK.
    creation_modality: BlobCreationModalityWire
    created_from_message_id: str | None = None
    creating_model_identifier: str | None = None
    creating_model_version: str | None = None
    creating_provider: str | None = None
    creating_composer_skill_hash: str | None = None
    creating_arguments_hash: str | None = None


class CreateInlineBlobRequest(BaseModel):
    """Request body for creating a blob from inline content (JSON body).

    This is the Tier 3 trust boundary for inline blob creation — every
    field is validated here so the route layer never has to coerce or
    translate malformed input into HTTP errors.

    - ``filename`` is run through :func:`sanitize_filename`, which rejects
      empty/``.``/``..`` names and strips path-traversal components.  A
      failure surfaces as a 422 via FastAPI's ``RequestValidationError``.
    - ``mime_type`` is a closed ``Literal`` over the allowed set so the
      caller cannot declare an unsupported type.  Default remains
      ``text/plain`` to preserve the previous ergonomic default.
    - ``extra="forbid"`` rejects unknown keys.  Previously a caller who
      sent ``content_type`` (the old field name) or ``mime-type`` got a
      silent fallback to the default MIME — now they get a 422.
    """

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1)
    content: str
    mime_type: AllowedMimeType = "text/plain"

    @field_validator("filename")
    @classmethod
    def _validate_filename(cls, value: str) -> str:
        return sanitize_filename(value)
