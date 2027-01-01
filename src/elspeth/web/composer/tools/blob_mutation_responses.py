"""Closed mutation receipts for session files, source bindings and secret wiring."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, JsonValue, field_validator

from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.web.composer.tools.mutation_responses import FrozenItems, MutationPayload, MutationResponseContract, invalid_receipt


class ReadyBlob(MutationPayload):
    """Source binding, creation and replacement receipts all describe ready bytes."""

    blob_id: str
    filename: str
    mime_type: str
    size_bytes: int = Field(ge=0)
    content_hash: str

    @field_validator("content_hash")
    @classmethod
    def _ready_digest(cls, value: str) -> str:
        if not is_lower_sha256_hex(value):
            raise invalid_receipt("A ready blob requires a lowercase SHA-256 digest")
        return value


class CreatedBlob(ReadyBlob):
    originated_in: Literal["this_tool_call"]


class _DeletedBlob(MutationPayload):
    blob_id: str
    deleted: Literal[True]

    @field_validator("deleted", mode="before")
    @classmethod
    def _require_true(cls, value: JsonValue) -> Literal[True]:
        if value is not True:
            raise invalid_receipt("A completed deletion requires a true marker")
        return True


class _BugReport(MutationPayload):
    blob_id: str
    filename: str
    status: Literal["suspected_unverified"]


class _SourceBinding(MutationPayload):
    server_owned_metadata_note: str | None = None


class _SingleSourceBinding(_SourceBinding):
    source_blob: ReadyBlob


class _PluralSourceBinding(_SourceBinding):
    source_blobs: FrozenItems[ReadyBlob] = Field(min_length=1)

    @field_validator("source_blobs")
    @classmethod
    def _distinct_documents(cls, blobs: tuple[ReadyBlob, ...]) -> tuple[ReadyBlob, ...]:
        if len({blob.blob_id for blob in blobs}) != len(blobs) or len({blob.content_hash for blob in blobs}) != len(blobs):
            raise invalid_receipt("A plural source requires distinct blob IDs and document hashes")
        return blobs


class _InlineRef(MutationPayload):
    field_path: str
    filename: str
    superseded_review_ids: FrozenItems[str] | None = Field(default=None, min_length=1)


CREATE_BLOB_RESPONSE = MutationResponseContract(success=(CreatedBlob,))
UPDATE_BLOB_RESPONSE = MutationResponseContract(success=(ReadyBlob,))
DELETE_BLOB_RESPONSE = MutationResponseContract(success=(_DeletedBlob,))
REPORT_COMPOSER_BUG_RESPONSE = MutationResponseContract(success=(_BugReport,))
SET_SOURCE_FROM_BLOB_RESPONSE = MutationResponseContract(success=(_SingleSourceBinding,))
SET_SOURCE_FROM_BLOBS_RESPONSE = MutationResponseContract(success=(_PluralSourceBinding,))
WIRE_BLOB_INLINE_REF_RESPONSE = MutationResponseContract(success=(_InlineRef,))
WIRE_SECRET_REF_RESPONSE = MutationResponseContract(success=())
