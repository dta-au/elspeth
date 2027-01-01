"""Composer blob-storage plane — session-scoped binary blob handlers.

Hosts:

- Tool handlers for blob CRUD: ``_execute_create_blob`` / ``_execute_update_blob``
  / ``_execute_delete_blob`` / ``_execute_get_blob_content`` /
  ``_handle_list_blobs`` / ``_handle_get_blob_metadata``.
- Quota policy (``_BLOB_QUOTA_BYTES``).
- Storage primitives (``_prepare_blob_create`` / ``_persist_prepared_blob_create`` /
  ``_sync_get_blob`` / ``_sync_read_blob_list`` / ``_check_blob_quota``).
- Blob DTOs (``BlobToolRecord`` / ``BlobCreatePayload`` / ``_PreparedBlobCreate``).
- Shared public-service custody, recovery, and exact operation authority for
  content reads and mutations.
- Tool-classification name sets and predicates live in
  ``elspeth.web.composer.tools.discovery``; the trailing comment in this file
  points to that module.

Patch-target stability: tests that bind ``_BLOB_QUOTA_BYTES`` /
``_check_blob_quota`` / ``_sync_get_blob`` by full dotted path must target this
module (``elspeth.web.composer.tools.blobs.<name>``), not the package facade —
helpers here resolve those names via their local module namespace.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, NotRequired, TypedDict, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import Connection, Engine, func, select, true

from elspeth.contracts.blobs import ALLOWED_MIME_TYPES, BlobCreator, BlobStatus, names_same_blob
from elspeth.contracts.blobs_inline import (
    ALLOWED_CONTENT_ENCODINGS,
    INLINE_BLOB_NOT_TEXT_CODE,
    INLINE_BLOB_NOT_TEXT_REPAIR,
    BlobInlineRef,
    ContentEncoding,
    is_widened_blob_ref,
)
from elspeth.contracts.composer_effect_receipts import EffectArgumentsDigest, EffectOrigin
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.enums import CreationModality, is_llm_authored_creation_modality
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.blobs_inline import BLOB_INLINE_PER_REF_BYTE_CAP
from elspeth.core.templates import MAX_JINJA_TEMPLATE_BYTES
from elspeth.web.blobs.prompt_editor import is_template_binding_path
from elspeth.web.blobs.protocol import (
    AllowedMimeType,
    BlobActiveRunError,
    BlobContentMissingError,
    BlobInProgressForkError,
    BlobNotFoundError,
    BlobPendingProposalError,
    BlobQuotaExceededError,
    BlobRecord,
    BlobStateError,
)
from elspeth.web.blobs.service import (
    BlobServiceImpl,
    _aware_utc,
    _blob_custody_session_lock,
    _guard_blob_row_literals,
    _lock_session_for_blob_quota,
    _persist_blob_content,
    content_hash,
    sanitize_filename,
)
from elspeth.web.blobs.sniff import DecodedTextEncoding, UnsupportedMarkedTextEncodingError, decode_marked_text
from elspeth.web.composer._attachment_response import (
    READ_ATTACHMENT_RESPONSE_CONTRACT,
    AttachmentContentPayload,
    CompleteAttachmentPayload,
)
from elspeth.web.composer._state_json import project_composition_json_object
from elspeth.web.composer.pipeline_custody import storage_quota_message
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.redaction import (
    ATTACHMENT_CONTENT_MAX_BYTES,
    READ_ATTACHMENT_MAX_UTF8_BYTES,
    BlobReadSuggestion,
    CreateBlobArgumentsModel,
    GetBlobContentArgumentsModel,
    GetBlobContentDataModel,
    ReadAttachmentArgumentsModel,
    UpdateBlobArgumentsModel,
)
from elspeth.web.composer.response_contracts import SelectedResponseContract
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    _well_formed_query_entries,
)
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tools._common import (
    _BLOB_INLINE_REF_OWNERSHIP_SCHEMA_NOTE,
    _INTERPRETATION_REVIEW_FOLLOWUP,
    _RUNTIME_OWNED_LLM_OPTION_KEYS,
    _SERVER_OWNED_SOURCE_OPTION_KEYS,
    ToolContext,
    ToolResult,
    _composition_canonical_interpretation_requirement_error,
    _discovery_result,
    _failure_result,
    _mutation_result,
    _options_with_default_prompt_template_review,
    _saved_graph_rejection_result,
    review_reconciliation_failure_message,
)
from elspeth.web.composer.tools.binding import bind_arguments
from elspeth.web.composer.tools.blob_mutation_responses import (
    CREATE_BLOB_RESPONSE,
    DELETE_BLOB_RESPONSE,
    UPDATE_BLOB_RESPONSE,
    WIRE_BLOB_INLINE_REF_RESPONSE,
)
from elspeth.web.composer.tools.declarations import (
    ToolDeclaration,
    ToolKind,
)
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material
from elspeth.web.credential_scan import CredentialScanSurface
from elspeth.web.execution._validation_materialization import (
    FILE_INJECT_PLUGIN,
    FileInjectContentRefusal,
    file_inject_blob_refusal,
    file_inject_option_refusals,
    is_llm_authored_prompt_surface_binding,
    llm_prompt_file_scalar_field,
    llm_prompt_surface_field,
)
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_TEMPLATE_PARTS_KEY,
    VAGUE_TERM_QUERY_OVERRIDE_REPAIR,
    InterpretationRequirement,
    PromptPart,
    _prompt_parts,
    _requirements_by_id,
    parse_interpretation_requirements,
    prompt_review_anchor_hash_from_options,
    reconcile_authoritative_reviews,
    serialize_authoring_review_options,
    vague_term_wiring_count,
)
from elspeth.web.provider_config_policy import web_aws_s3_endpoint_url_policy_error
from elspeth.web.resource_identity import canonical_resource_uuid
from elspeth.web.sessions.models import (
    blobs_table,
)
from elspeth.web.sessions.protocol import SessionOperationAuthority


class BlobIdArgumentsModel(BaseModel):
    blob_id: str

    model_config = ConfigDict(extra="forbid")


def _credential_safe_blob_discovery_result(
    state: CompositionState,
    payload: Any,
    *,
    surface: CredentialScanSurface,
) -> ToolResult | None:
    """Return a fixed tool refusal when legacy blob output is unsafe."""
    try:
        require_no_credential_material(payload, (), surface=surface)
    except CredentialMaterialRefused as exc:
        return _failure_result(
            state,
            exc.detail,
            error_code="credential_material_rejected",
        )
    return None


class WireBlobInlineRefArgumentsModel(BaseModel):
    field_path: str
    blob_id: str
    encoding: ContentEncoding = "utf-8"

    model_config = ConfigDict(extra="forbid")


class BlobToolRecord(TypedDict):
    """Closed dict shape returned by composer blob discovery helpers.

    Inline-blob provenance fields mirror the columns introduced on
    ``blobs_table``: ``creation_modality`` carries the
    closed-enum string (wire form), ``created_from_message_id`` binds to
    the originating chat message, and the five ``creating_*`` fields
    carry LLM-provenance for the three LLM-authored modalities.
    """

    id: str
    session_id: str
    created_at: str
    filename: str
    mime_type: str
    size_bytes: int
    content_hash: str | None
    storage_path: str
    created_by: str
    source_description: str | None
    status: str
    creation_modality: str
    created_from_message_id: str | None
    creating_model_identifier: str | None
    creating_model_version: str | None
    creating_provider: str | None
    creating_composer_skill_hash: str | None
    creating_arguments_hash: str | None


class BlobInlineDescriptor(TypedDict):
    """Closed file metadata exposed by the ready-blob discovery helper."""

    blob_id: str
    created_at: str
    mime_type: str
    size_bytes: int
    content_hash: str
    filename: str


class ComposerBlobsPayload(TypedDict):
    blobs: list[BlobInlineDescriptor]


class BlobMetadataPayload(TypedDict):
    id: str
    filename: str
    mime_type: str
    size_bytes: int
    content_hash: str | None
    status: str


class BlobInventoryPayload(TypedDict):
    id: str
    created_at: str
    filename: str
    mime_type: str
    size_bytes: int
    created_by: str
    creation_modality: str
    status: str


class _BlobMetadataResponse(BaseModel):
    """Immutable admitted metadata; nonready records may lack a content hash."""

    id: str
    filename: str
    mime_type: str
    size_bytes: int = Field(ge=0)
    content_hash: str | None
    status: BlobStatus

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, revalidate_instances="always")


class _BlobInventoryItem(BaseModel):
    id: str
    created_at: str
    filename: str
    mime_type: str
    size_bytes: int = Field(ge=0)
    created_by: BlobCreator
    creation_modality: str
    status: BlobStatus

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, revalidate_instances="always")


class _BlobInlineResponse(BaseModel):
    """Immutable counterpart to the producer's BlobInlineDescriptor."""

    blob_id: str
    created_at: str
    mime_type: str
    size_bytes: int = Field(ge=0)
    content_hash: str
    filename: str

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, revalidate_instances="always")


@dataclass(frozen=True, slots=True)
class _ComposerBlobsResponse:
    blobs: tuple[_BlobInlineResponse, ...]


class _BlobContentResponse(GetBlobContentDataModel):
    """Immutable counterpart to the producer's BlobContentPayload."""

    size_bytes: int = Field(ge=0)
    created_by: BlobCreator
    creation_modality: str

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, revalidate_instances="always")


_BLOB_RESPONSE_ERROR = "Blob discovery producer returned an invalid response"


def _parse_blob_metadata_response(value: object) -> _BlobMetadataResponse:
    if type(value) not in (_BlobMetadataResponse, dict, MappingProxyType):
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
    try:
        return _BlobMetadataResponse.model_validate(dict(value) if isinstance(value, MappingProxyType) else value)
    except (PydanticValidationError, AttributeError, TypeError):
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR) from None


def _parse_blob_content_response(value: object) -> _BlobContentResponse:
    if type(value) not in (_BlobContentResponse, dict, MappingProxyType):
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
    try:
        admitted = _BlobContentResponse.model_validate(dict(value) if isinstance(value, MappingProxyType) else value)
    except (PydanticValidationError, AttributeError, TypeError):
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR) from None
    if admitted.creation_modality not in CreationModality:
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
    if len(admitted.content) != admitted.end_char - admitted.start_char:
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
    return admitted


def _parse_blob_inventory_item(value: object) -> _BlobInventoryItem:
    if type(value) not in (_BlobInventoryItem, dict, MappingProxyType):
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
    try:
        admitted = _BlobInventoryItem.model_validate(dict(value) if isinstance(value, MappingProxyType) else value)
    except (PydanticValidationError, AttributeError, TypeError):
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR) from None
    if admitted.creation_modality not in CreationModality:
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
    return admitted


def _parse_blob_inventory_response(value: object) -> tuple[_BlobInventoryItem, ...]:
    if not isinstance(value, list | tuple) or type(value) not in (list, tuple):
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
    return tuple(_parse_blob_inventory_item(item) for item in value)


def _parse_blob_inline_response(value: object) -> _BlobInlineResponse:
    if type(value) not in (_BlobInlineResponse, dict, MappingProxyType):
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
    try:
        return _BlobInlineResponse.model_validate(dict(value) if isinstance(value, MappingProxyType) else value)
    except (PydanticValidationError, AttributeError, TypeError):
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR) from None


def _parse_composer_blobs_response(value: object) -> _ComposerBlobsResponse:
    if type(value) is _ComposerBlobsResponse:
        try:
            items = value.blobs
        except AttributeError:
            raise FrameworkBugError(_BLOB_RESPONSE_ERROR) from None
        if type(items) is not tuple:
            raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
    else:
        if not isinstance(value, Mapping) or type(value) not in (dict, MappingProxyType) or set(value) != {"blobs"}:
            raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
        items = value["blobs"]
    if not isinstance(items, list | tuple) or type(items) not in (list, tuple):
        raise FrameworkBugError(_BLOB_RESPONSE_ERROR)
    return _ComposerBlobsResponse(blobs=tuple(_parse_blob_inline_response(item) for item in items))


def _encode_blob_metadata_response(value: _BlobMetadataResponse) -> BlobMetadataPayload:
    return {
        "id": value.id,
        "filename": value.filename,
        "mime_type": value.mime_type,
        "size_bytes": value.size_bytes,
        "content_hash": value.content_hash,
        "status": value.status,
    }


def _encode_blob_content_response(value: _BlobContentResponse) -> BlobContentPayload:
    payload: BlobContentPayload = {
        "blob_id": value.blob_id,
        "filename": value.filename,
        "mime_type": value.mime_type,
        "content": value.content,
        "truncated": value.truncated,
        "size_bytes": value.size_bytes,
        "created_by": value.created_by,
        "creation_modality": value.creation_modality,
        "content_hash": value.content_hash,
        "total_chars": value.total_chars,
        "start_char": value.start_char,
        "end_char": value.end_char,
        "next_offset_chars": value.next_offset_chars,
    }
    if value.read_attachment_suggestion is not None:
        payload["read_attachment_suggestion"] = value.read_attachment_suggestion
    project_composition_json_object(payload, "blob content")
    return payload


def _encode_blob_inventory_response(value: tuple[_BlobInventoryItem, ...]) -> list[BlobInventoryPayload]:
    return [
        {
            "id": item.id,
            "created_at": item.created_at,
            "filename": item.filename,
            "mime_type": item.mime_type,
            "size_bytes": item.size_bytes,
            "created_by": item.created_by,
            "creation_modality": item.creation_modality,
            "status": item.status,
        }
        for item in value
    ]


def _encode_composer_blobs_response(value: _ComposerBlobsResponse) -> ComposerBlobsPayload:
    return {
        "blobs": [
            {
                "blob_id": item.blob_id,
                "created_at": item.created_at,
                "mime_type": item.mime_type,
                "size_bytes": item.size_bytes,
                "content_hash": item.content_hash,
                "filename": item.filename,
            }
            for item in value.blobs
        ]
    }


_BLOB_METADATA_RESPONSE = SelectedResponseContract(_parse_blob_metadata_response, _encode_blob_metadata_response)
_BLOB_CONTENT_RESPONSE = SelectedResponseContract(_parse_blob_content_response, _encode_blob_content_response)
_BLOB_INVENTORY_RESPONSE = SelectedResponseContract(_parse_blob_inventory_response, _encode_blob_inventory_response)
_COMPOSER_BLOBS_RESPONSE = SelectedResponseContract(_parse_composer_blobs_response, _encode_composer_blobs_response)


class BlobCreatePayload(TypedDict):
    """Closed dict shape for the create_blob tool's success result data.

    ``originated_in`` is the self-authorship marker (elspeth-47eba5cced):
    both producers of this payload — create_blob and a set_pipeline
    resolved inline_blob — describe a blob whose bytes came from the
    calling LLM's OWN tool arguments, and mid-turn custody rewrites excise
    those bytes from the live transcript, so without this marker a later
    get_blob_content round trip is structurally indistinguishable from
    discovering someone else's data.
    """

    blob_id: str
    filename: str
    mime_type: str
    size_bytes: int
    content_hash: str
    originated_in: Literal["this_tool_call"]


class BlobContentPayload(AttachmentContentPayload):
    """The paged reader alone can suggest switching to complete delivery."""

    read_attachment_suggestion: NotRequired[BlobReadSuggestion]


def _blob_row_to_tool_dict(row: Any) -> BlobToolRecord:
    """Serialize a validated blobs row to the tool-layer dict shape."""
    _guard_blob_row_literals(row)
    return {
        "id": row.id,
        "session_id": row.session_id,
        "created_at": _aware_utc(row.created_at).isoformat(),
        "filename": row.filename,
        "mime_type": row.mime_type,
        "size_bytes": row.size_bytes,
        "content_hash": row.content_hash,
        "storage_path": row.storage_path,
        "created_by": row.created_by,
        "source_description": row.source_description,
        "status": row.status,
        # Inline-blob provenance. The Tier 1 guard in
        # ``_guard_blob_row_literals`` already validated
        # ``creation_modality`` against the closed CreationModality enum.
        "creation_modality": row.creation_modality,
        "created_from_message_id": row.created_from_message_id,
        "creating_model_identifier": row.creating_model_identifier,
        "creating_model_version": row.creating_model_version,
        "creating_provider": row.creating_provider,
        "creating_composer_skill_hash": row.creating_composer_skill_hash,
        "creating_arguments_hash": row.creating_arguments_hash,
    }


def _sync_get_blob(engine: Engine, blob_id: str, session_id: str | None = None) -> BlobToolRecord | None:
    """Synchronous blob lookup for use in the tool executor thread."""
    with engine.connect() as conn:
        query = select(blobs_table).where(blobs_table.c.id == blob_id)
        if session_id is not None:
            query = query.where(blobs_table.c.session_id == session_id)
        row = conn.execute(query).first()
        if row is None:
            return None
        return _blob_row_to_tool_dict(row)


_BLOB_ID_UUID_ERROR = (
    "blob_id is not a valid UUID. Use list_blobs or "
    "list_composer_blobs to select an uploaded blob, ask the user to "
    "upload the source file, or submit inline text if supported."
)


# Both model-facing listings show at most this many files, newest first. The
# bound is deliberate: the session quota limits bytes, not file count, so an
# uncapped listing has no ceiling on what it puts in front of the model. A
# capped listing must say so: see ``_blob_list_incomplete_hint``.
_BLOB_LIST_LIMIT: Final[int] = 50
_MAX_BLOB_LIST_OFFSET: Final[int] = 2**53 - 1


class BlobListArgumentsModel(BaseModel):
    offset: int = Field(default=0, ge=0, le=_MAX_BLOB_LIST_OFFSET)

    model_config = ConfigDict(extra="forbid", strict=True)


_BLOB_LIST_SCHEMA: Final = {
    "type": "object",
    "properties": {"offset": {"type": "integer", "minimum": 0, "maximum": _MAX_BLOB_LIST_OFFSET}},
    "required": [],
    "additionalProperties": False,
}
_BLOB_LIST_GUIDANCE: Final[str] = (
    "At most 50 per page, newest first. Start at `offset` 0. In `post_call_hints`, "
    "`Incomplete list:` gives the number of older files and the next offset or End of list. "
    "Use eligible ready files on other pages by ID. No tool finds a file by name."
)

# Fixed lead-in of the one hint that marks a listing as incomplete. It is the
# marker: ``blob_list_is_incomplete`` and the planner recognise the hint by it
# alone, so the wording after it can change without touching either.
_BLOB_LIST_INCOMPLETE_PREFIX: Final[str] = "Incomplete list: "
_BLOB_LIST_BY_ID: Final[str] = "Use eligible ready files on other pages by ID. No tool finds a file by name."


def _blob_list_incomplete_hint(*, total: int, ready_only: bool, offset: int = 0) -> ComposerHint:
    """Describe a partial page using only the count and the validated offset."""
    kind = "ready files" if ready_only else "files"
    if offset == 0:
        return ComposerHint(
            f"{_BLOB_LIST_INCOMPLETE_PREFIX}the {_BLOB_LIST_LIMIT} newest of {total} {kind} in this session are shown; "
            f"{total - _BLOB_LIST_LIMIT} older {kind} are not listed. "
            f'To see older files, call this same tool with `{{"offset": {_BLOB_LIST_LIMIT}}}`. {_BLOB_LIST_BY_ID}',
            requires_tools=frozenset(),
        )
    if total > offset + _BLOB_LIST_LIMIT:
        return ComposerHint(
            f"{_BLOB_LIST_INCOMPLETE_PREFIX}showing {_BLOB_LIST_LIMIT} of {total} {kind} at offset {offset}. "
            f"{total - offset - _BLOB_LIST_LIMIT} older {kind} are not listed. "
            f'To see older files, call this same tool with `{{"offset": {offset + _BLOB_LIST_LIMIT}}}`. {_BLOB_LIST_BY_ID}',
            requires_tools=frozenset(),
        )
    return ComposerHint(
        f"{_BLOB_LIST_INCOMPLETE_PREFIX}showing {max(0, total - offset)} of {total} {kind} at offset {offset}. "
        f"0 older {kind} remain. End of list. {_BLOB_LIST_BY_ID}",
        requires_tools=frozenset(),
    )


def blob_list_is_incomplete(result: ToolResult) -> bool:
    """Return whether a file-listing result carries the incomplete-list marker."""
    return any(hint.text.startswith(_BLOB_LIST_INCOMPLETE_PREFIX) for hint in result.post_call_hints)


@dataclass(frozen=True, slots=True)
class _BlobListRead:
    """One capped listing read: the records shown and what the same statement counted.

    The count travels with the records, so no caller can take the page without
    the answer to whether it is the whole listing.
    """

    records: tuple[BlobToolRecord, ...]
    matching_total: int
    ready_only: bool
    offset: int = 0

    @property
    def incomplete_hint(self) -> ComposerHint | None:
        """The hint to send with this page, or ``None`` when it shows every matching file."""
        if self.offset == 0 and self.matching_total <= len(self.records):
            return None
        return _blob_list_incomplete_hint(total=self.matching_total, ready_only=self.ready_only, offset=self.offset)


def _sync_read_blob_list(engine: Engine, session_id: str, *, ready_only: bool, offset: int) -> _BlobListRead:
    """Read one capped listing, newest first, and the uncapped match count, in one statement.

    Anchor the join on the count so even a past-end page returns its total.
    Repeat the stable ordering outside the join to preserve page order.
    """
    matches = blobs_table.c.session_id == session_id
    if ready_only:
        matches = matches & (blobs_table.c.status == "ready")
    total = select(func.count().label("matching_total")).select_from(blobs_table).where(matches).subquery()
    page = (
        select(blobs_table)
        .where(matches)
        .order_by(blobs_table.c.created_at.desc(), blobs_table.c.id.asc())
        .limit(_BLOB_LIST_LIMIT)
        .offset(offset)
        .subquery()
    )
    query = (
        select(page, total.c.matching_total).select_from(total.outerjoin(page, true())).order_by(page.c.created_at.desc(), page.c.id.asc())
    )
    with engine.connect() as conn:
        rows = conn.execute(query).fetchall()
    records = tuple(_blob_row_to_tool_dict(row) for row in rows if row.id is not None)
    return _BlobListRead(records=records, matching_total=rows[0].matching_total, ready_only=ready_only, offset=offset)


def _with_blob_list_completeness(result: ToolResult, listing: _BlobListRead) -> ToolResult:
    """Attach the incomplete-list hint when the read counted more files than it shows."""
    hint = listing.incomplete_hint
    if hint is None:
        return result
    return replace(result, post_call_hints=(*result.post_call_hints, hint))


def _blob_inventory_entries(records: Sequence[BlobToolRecord]) -> list[BlobInventoryPayload]:
    """Project listed records to the ``list_blobs`` inventory shape."""
    return [
        {
            "id": blob["id"],
            "created_at": blob["created_at"],
            "filename": blob["filename"],
            "mime_type": blob["mime_type"],
            "size_bytes": blob["size_bytes"],
            "created_by": blob["created_by"],
            # Paired with created_by so the inventory answers "who
            # authored these bytes" at the same depth as the read-back
            # path (get_blob_content). created_by alone cannot: the
            # composer writes created_by="assistant" both for content it
            # generated and for content copied verbatim from the user.
            "creation_modality": blob["creation_modality"],
            "status": blob["status"],
        }
        for blob in records
    ]


def _blob_inline_descriptors(records: Sequence[BlobToolRecord]) -> list[BlobInlineDescriptor]:
    """Project listed ready records to the H4 inline-content visibility descriptors."""
    descriptors: list[BlobInlineDescriptor] = []
    for blob in records:
        if blob["content_hash"] is None:
            raise AuditIntegrityError(f"Ready blob '{blob['id']}' has null content_hash; cannot list for inline_content authoring")
        descriptors.append(
            {
                "blob_id": blob["id"],
                "created_at": blob["created_at"],
                "mime_type": blob["mime_type"],
                "size_bytes": blob["size_bytes"],
                "content_hash": blob["content_hash"],
                "filename": blob["filename"],
            }
        )
    return descriptors


def _blob_session_precondition(state: CompositionState, context: ToolContext) -> ToolResult | None:
    if context.session_engine is None or context.session_id is None:
        return _failure_result(state, "Blob tools require session context.")
    return None


def _blob_storage_precondition(state: CompositionState, context: ToolContext) -> ToolResult | None:
    session_refusal = _blob_session_precondition(state, context)
    if session_refusal is not None:
        return session_refusal
    if context.data_dir is None:
        return _failure_result(state, "Blob tools require data_dir for storage.")
    return None


def _handle_list_blobs(
    validated: BlobListArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    session_engine = context.session_engine
    session_id = context.session_id
    if session_engine is None or session_id is None:
        return _failure_result(state, "Blob tools require session context.")
    listing = _sync_read_blob_list(session_engine, session_id, ready_only=False, offset=validated.offset)
    blobs = _blob_inventory_entries(listing.records)
    refusal = _credential_safe_blob_discovery_result(state, blobs, surface="composer_blob_metadata")
    if refusal is not None:
        return refusal
    return _with_blob_list_completeness(_discovery_result(state, blobs), listing)


_LIST_BLOBS_DECLARATION = ToolDeclaration(
    name="list_blobs",
    binding=bind_arguments(BlobListArgumentsModel, _handle_list_blobs, label="list_blobs arguments"),
    kind=ToolKind.BLOB_DISCOVERY,
    response_contract=_BLOB_INVENTORY_RESPONSE,
    description=(
        "List uploaded/created files (blobs) in this session. Each entry carries `id`, `filename`, `created_at`, "
        "`mime_type`, `size_bytes`, `status`, `created_by`, and `creation_modality`. " + _BLOB_LIST_GUIDANCE
    ),
    json_schema=_BLOB_LIST_SCHEMA,
)


def _handle_list_composer_blobs(
    validated: BlobListArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """List blobs using the ADR-034 composer-LLM visibility shape.

    The LLM sees only metadata needed to author a pinned inline-content
    marker. Bytes, previews, storage paths, and free-text descriptions stay
    out of the response surface.
    """
    session_engine = context.session_engine
    session_id = context.session_id
    if session_engine is None or session_id is None:
        return _failure_result(state, "Blob tools require session context.")
    listing = _sync_read_blob_list(session_engine, session_id, ready_only=True, offset=validated.offset)
    payload = {"blobs": _blob_inline_descriptors(listing.records)}
    refusal = _credential_safe_blob_discovery_result(
        state,
        payload,
        surface="composer_blob_metadata",
    )
    if refusal is not None:
        return refusal
    return _with_blob_list_completeness(_discovery_result(state, payload), listing)


_LIST_COMPOSER_BLOBS_DECLARATION = ToolDeclaration(
    name="list_composer_blobs",
    binding=bind_arguments(BlobListArgumentsModel, _handle_list_composer_blobs, label="list_composer_blobs arguments"),
    kind=ToolKind.BLOB_DISCOVERY,
    response_contract=_COMPOSER_BLOBS_RESPONSE,
    description=(
        "List ready files. Only text files can be used inline. "
        "Returns a `blobs` list whose entries carry only `blob_id`, `mime_type`, `size_bytes`, `content_hash`, "
        "`filename`, and `created_at`. Never returns content bytes. " + _BLOB_LIST_GUIDANCE
    ),
    json_schema=_BLOB_LIST_SCHEMA,
)


def _handle_get_blob_metadata(
    validated: BlobIdArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    session_engine = context.session_engine
    session_id = context.session_id
    if session_engine is None or session_id is None:
        return _failure_result(state, "Blob tools require session context.")
    blob_id = canonical_resource_uuid(validated.blob_id)
    if blob_id is None:
        return _failure_result(state, _BLOB_ID_UUID_ERROR)
    blob = _sync_get_blob(session_engine, blob_id, session_id)
    if blob is None:
        return _failure_result(state, "Blob not found for this session.")
    safe_blob: BlobMetadataPayload = {
        "id": blob["id"],
        "filename": blob["filename"],
        "mime_type": blob["mime_type"],
        "size_bytes": blob["size_bytes"],
        "content_hash": blob["content_hash"],
        "status": blob["status"],
    }
    refusal = _credential_safe_blob_discovery_result(state, safe_blob, surface="composer_blob_metadata")
    if refusal is not None:
        return refusal
    return _discovery_result(state, safe_blob)


_GET_BLOB_METADATA_DECLARATION = ToolDeclaration(
    name="get_blob_metadata",
    binding=bind_arguments(BlobIdArgumentsModel, _handle_get_blob_metadata, label="get_blob_metadata arguments"),
    kind=ToolKind.BLOB_DISCOVERY,
    response_contract=_BLOB_METADATA_RESPONSE,
    description="Get metadata for a specific blob (file) by ID: `id`, `filename`, `mime_type`, `size_bytes`, `content_hash`, and `status`.",
    json_schema={
        "type": "object",
        "properties": {
            "blob_id": {"type": "string", "description": "Blob ID."},
        },
        "required": ["blob_id"],
        "additionalProperties": False,
    },
)


@trust_boundary(
    tier=3,
    source="existing component options content (web/LLM-authored, thawed from persisted session state) navigated by an LLM-supplied field_path",
    source_param="container",
    suppresses=("R5",),
    invariant=(
        "raises ValueError when a field_path segment collides with an existing non-object value, "
        "when field_path carries no segment, or (replace_existing=False) when the leaf already holds a value; "
        "never coerces an existing value into an object"
    ),
    test_ref="tests/unit/web/composer/test_blob_inline_tools.py::test_set_nested_option_rejects_non_object_segment_collision",
    test_fingerprint="f737be9d00e5cfa17240cfb4dda84f2dbf1ef46dd5be557429ef27613b2877d2",
)
def _set_nested_option(
    container: dict[str, Any],
    keys: list[str],
    value: Any,
    *,
    replace_existing: bool = True,
) -> dict[str, Any]:
    if not keys:
        raise ValueError("field_path must include at least one .options.<field> segment")
    if keys[0].isascii() and keys[0].isdecimal():
        # A numeric segment is a list position. It never names, or creates,
        # a mapping key: an option name such as a file_inject entry 'v1.2'
        # must stay unaddressable rather than become entry 'v1' with key '2'.
        raise ValueError(f"field_path segment {keys[0]!r} is a list position, but the value there is not a list")
    if len(keys) == 1:
        if not replace_existing and keys[0] in container:
            raise ValueError(f"field_path leaf {keys[0]!r} already holds a value")
        container[keys[0]] = value
        return container
    head = keys[0]
    if head in container:
        child = container[head]
        if type(child) is list:
            from elspeth.core.blobs_inline import _inline_list_index

            position = _inline_list_index(keys[1], len(child))
            if len(keys) == 2:
                if not replace_existing and child[position] is not None:
                    raise ValueError(f"field_path leaf {keys[1]!r} already holds a value")
                child[position] = value
            else:
                entry = child[position]
                if not isinstance(entry, Mapping):
                    raise ValueError(f"field_path segment {keys[1]!r} already exists and is not an object")
                child[position] = _set_nested_option(dict(deep_thaw(entry)), keys[2:], value, replace_existing=replace_existing)
            return container
        if not isinstance(child, Mapping):
            raise ValueError(f"field_path segment {head!r} already exists and is not an object")
        nested = dict(deep_thaw(child))
    else:
        nested = {}
    container[head] = _set_nested_option(nested, keys[1:], value, replace_existing=replace_existing)
    return container


class InlineContentMarker(TypedDict):
    blob_ref: str
    mode: Literal["inline_content"]
    sha256: str
    encoding: NotRequired[ContentEncoding]


class BlobReferenceNotes(TypedDict):
    field_path: str
    filename: str
    superseded_review_ids: NotRequired[list[str]]


def _apply_inline_blob_marker(
    state: CompositionState,
    field_path: str,
    marker: InlineContentMarker,
    *,
    replace_existing: bool = True,
) -> CompositionState:
    """Write ``marker`` at ``field_path``, refusing every target the wire tool refuses.

    ``replace_existing=False`` (YAML import re-binding) also refuses a leaf
    that already holds a value: re-binding fills a removed marker's slot and
    never overwrites what the graph carries.
    """
    prefix, separator, rest = field_path.partition(".options.")
    if separator == "":
        raise ValueError("field_path must include '.options.'")
    keys = rest.split(".")

    if prefix == "source":
        source_name = "source"
    elif prefix.startswith("source:"):
        source_name = prefix.removeprefix("source:")
        if not source_name:
            raise ValueError("source:<name> field_path must include a source name")
    else:
        source_name = None

    if source_name is not None:
        source = state.sources[source_name] if source_name in state.sources else None
        if source is None:
            if source_name == "source":
                raise ValueError("Cannot wire source ref: no source has been set")
            raise ValueError(f"Source {source_name!r} not found in composition state")
        if keys[0] in _SERVER_OWNED_SOURCE_OPTION_KEYS:
            field_name = keys[0]
            raise ValueError(
                f"wire_blob_inline_ref cannot write server/resolver-owned source option root '{field_name}'. "
                "Bind source blobs with set_source_from_blob or set_source_from_blobs; "
                "ELSPETH stamps source_authoring and canonical blob metadata from session records."
            )
        # Symmetric with the node arm below: never let a wire write land inside a
        # source's interpretation_requirements. Source review metadata
        # (INVENTED_SOURCE) may only be staged as a pending composer requirement;
        # a wired ref here would corrupt that structure outside the review boundary.
        if keys[0] == INTERPRETATION_REQUIREMENTS_KEY:
            raise ValueError(
                "wire_blob_inline_ref cannot write source interpretation_requirements; "
                "stage an authorable pending source review with set_source or patch_source_options. "
                f"{_INTERPRETATION_REVIEW_FOLLOWUP}"
            )
        patched_options = _set_nested_option(dict(deep_thaw(source.options)), keys, marker, replace_existing=replace_existing)
        return state.with_named_source(source_name, replace(source, options=patched_options))

    if prefix.startswith("node:"):
        node_id = prefix.removeprefix("node:")
        new_nodes = []
        found = False
        for node in state.nodes:
            if node.id == node_id:
                if node.node_type not in ("transform", "aggregation", "collector") or node.plugin is None:
                    raise ValueError(
                        "Inline blob references can only be wired into source, transform, aggregation, collector, or output plugin options."
                    )
                if keys[0] == INTERPRETATION_REQUIREMENTS_KEY:
                    raise ValueError(
                        "wire_blob_inline_ref cannot write node interpretation_requirements; "
                        "stage an authorable pending node review with upsert_node or patch_node_options. "
                        f"{_INTERPRETATION_REVIEW_FOLLOWUP}"
                    )
                if node.plugin == "llm" and keys[0] in _RUNTIME_OWNED_LLM_OPTION_KEYS:
                    field_name = keys[0]
                    raise ValueError(
                        "wire_blob_inline_ref field_path targets runtime-owned top-level LLM option "
                        f"'{field_name}'. This field_path cannot be wired. For an author-owned LLM option "
                        "edit use patch_node_options, or upsert_node for a full node edit, without the runtime hash; "
                        "ELSPETH re-derives it during review reconciliation or execution."
                    )
                node_options = dict(deep_thaw(node.options))
                if node.plugin == "llm" and keys[0] == "queries" and len(keys) >= 2:
                    queries = node_options["queries"] if "queries" in node_options else None
                    entries = _well_formed_query_entries(queries)
                    if type(queries) is list:
                        positions = (str(i) for i, entry in enumerate(queries) if type(entry) is dict)
                        choices = {pos: f"{pos} ({name!r})" for pos, (name, _) in zip(positions, entries, strict=True)}
                    else:
                        choices = {name: repr(name) for name, _ in entries}
                    if keys[1] not in choices:
                        action = (
                            f"Use one of the existing queries: {', '.join(choices.values())}."
                            if choices
                            else "Define a query on this step before attaching a file to it."
                        )
                        raise ValueError(f"Cannot attach the file. Node {node_id!r} has no query at {keys[1]!r}. {action}")
                patched_options = _set_nested_option(node_options, keys, marker, replace_existing=replace_existing)
                new_nodes.append(replace(node, options=patched_options))
                found = True
            else:
                new_nodes.append(node)
        if not found:
            raise ValueError(f"Node {node_id!r} not found in composition state")
        return replace(state, nodes=tuple(new_nodes), version=state.version + 1)

    if prefix.startswith("output:"):
        output_name = prefix.removeprefix("output:")
        if keys[0] == INTERPRETATION_REQUIREMENTS_KEY:
            raise ValueError(
                "wire_blob_inline_ref cannot write output interpretation_requirements; "
                "outputs do not own review metadata. Stage an authorable pending review on its source or node. "
                f"{_INTERPRETATION_REVIEW_FOLLOWUP}"
            )
        new_outputs = []
        found = False
        for output in state.outputs:
            if output.name == output_name:
                patched_options = _set_nested_option(dict(deep_thaw(output.options)), keys, marker, replace_existing=replace_existing)
                new_outputs.append(replace(output, options=patched_options))
                found = True
            else:
                new_outputs.append(output)
        if not found:
            raise ValueError(f"Output {output_name!r} not found in composition state")
        return replace(state, outputs=tuple(new_outputs), version=state.version + 1)

    raise ValueError("field_path must start with source.options, source:<name>.options, node:<id>.options, or output:<name>.options")


def _affected_component_for_inline_field_path(field_path: str) -> tuple[str, ...]:
    prefix, _, _rest = field_path.partition(".options.")
    if prefix == "source":
        return ("source",)
    if prefix.startswith("source:"):
        # Sources keep their prefix where nodes and outputs drop theirs: the
        # affected-component vocabulary is bare ids for nodes/outputs but
        # ``source_component_id(name)`` — i.e. "source:<name>" — for sources,
        # which is what every other source-mutating site reports. Stripping it
        # here made the bare name collide with a node id of the same name.
        return (prefix,)
    if prefix.startswith("node:"):
        return (prefix.removeprefix("node:"),)
    if prefix.startswith("output:"):
        return (prefix.removeprefix("output:"),)
    return ()


def _inline_blob_endpoint_policy_error(state: CompositionState, field_path: str) -> str | None:
    """Return the endpoint policy result for the component changed by a blob marker."""
    prefix, _, _rest = field_path.partition(".options.")
    if prefix == "source":
        source_name = "source"
    elif prefix.startswith("source:"):
        source_name = prefix.removeprefix("source:")
    else:
        source_name = None

    if source_name is not None:
        source = state.sources[source_name]
        return web_aws_s3_endpoint_url_policy_error(source.plugin, source.options)

    if prefix.startswith("output:"):
        output_name = prefix.removeprefix("output:")
        output = next(output for output in state.outputs if output.name == output_name)
        return web_aws_s3_endpoint_url_policy_error(output.plugin, output.options)

    return None


def _llm_authored_prompt_surface_message(*, tool_name: str, blob_id: UUID, node_id: str, option_path: str) -> str:
    """The repairable refusal for an LLM-authored blob bound into an ``llm`` prompt surface or model.

    One text for ``wire_blob_inline_ref`` and the node-option authoring tools
    (``upsert_node``, ``patch_node_options``, ``splice_transform``), so the
    planner is given the same repair whichever tool it used.
    """
    review_kind = "llm_model_choice" if option_path.split(".")[0] == "model" else "llm_prompt_template"
    return (
        f"{tool_name} cannot wire LLM-authored blob '{blob_id}' into LLM node '{node_id}' option "
        f"'{option_path}': that field is covered by the {review_kind} review, and an inline blob marker would "
        "hand planner-written text to the run without that review. Write the text directly with "
        f"patch_node_options (or upsert_node) so ELSPETH stages the {review_kind} review; only user-uploaded "
        "blobs may back an LLM prompt or model field."
    )


def _llm_authored_prompt_surface_error(
    state: CompositionState,
    field_path: str,
    *,
    blob_id: UUID,
    creation_modality: CreationModality,
) -> str | None:
    """Refuse an LLM-authored marker at an unsupported LLM prompt position."""
    surface = llm_prompt_surface_field(field_path)
    node_plugins = {node.id: node.plugin for node in state.nodes if node.plugin is not None}
    if surface is None or not is_llm_authored_prompt_surface_binding(
        field_path,
        node_plugins=node_plugins,
        creation_modality=creation_modality,
    ):
        return None
    node_id, option_path = surface
    return _llm_authored_prompt_surface_message(
        tool_name="wire_blob_inline_ref",
        blob_id=blob_id,
        node_id=node_id,
        option_path=option_path,
    )


def _inline_content_marker_blob_ids(value: object, option_path: str) -> list[tuple[str, UUID]]:
    """Every widened ``inline_content`` marker at or beneath ``value``, with its option path."""
    shape = is_widened_blob_ref(value)
    if shape is not None:
        return [(option_path, shape.blob_id)] if shape.mode == "inline_content" else []
    if type(value) is list:
        return [marker for index, child in enumerate(value) for marker in _inline_content_marker_blob_ids(child, f"{option_path}.{index}")]
    if type(value) is not dict:
        return []
    found: list[tuple[str, UUID]] = []
    for key, child in cast(dict[object, object], value).items():
        if type(key) is str:
            found.extend(_inline_content_marker_blob_ids(child, f"{option_path}.{key}"))
    return found


def prompt_file_size_error(field_path: str, size: int) -> str | None:
    scalar = llm_prompt_file_scalar_field(field_path)
    if scalar is None:
        return None
    template = is_template_binding_path(scalar[1])
    limit = MAX_JINJA_TEMPLATE_BYTES if template else BLOB_INLINE_PER_REF_BYTE_CAP
    if size <= limit:
        return None
    return (
        f"Prompt file for {field_path} is {size} bytes. The limit for one prompt template is "
        f"{MAX_JINJA_TEMPLATE_BYTES} bytes and the per-file limit is {BLOB_INLINE_PER_REF_BYTE_CAP} bytes "
        f"({BLOB_INLINE_PER_REF_BYTE_CAP // 1024} KiB). Shorten this file to {limit} bytes or less."
    )


@dataclass(frozen=True, slots=True)
class _PromptBindingRefusal:
    message: str
    oversized: bool = False

    def on_saved_graph(self, state: CompositionState, node_ref: str) -> ToolResult:
        return _saved_graph_rejection_result(
            state,
            self.message,
            error_code="prompt_file_too_large" if self.oversized else "llm_authored_inline_blob_content",
            rejected_component=node_ref,
        )


@trust_boundary(
    tier=3,
    source=(
        "node plugin options authored through an LLM composer tool call (upsert_node, patch_node_options, splice_transform, set_pipeline)"
    ),
    source_param="options",
    suppresses=(),
    invariant=(
        "parses each widened inline_content marker with is_widened_blob_ref into an owned WidenedBlobRefShape; "
        "returns a repairable refusal when a marker in an llm prompt surface or model names "
        "an oversized prompt file or an LLM-authored blob in this session, and None for every other options shape; never raises on options"
    ),
    non_raising=True,
)
def _llm_authored_inline_prompt_surface_error(
    context: ToolContext,
    *,
    tool_name: str,
    node_id: str,
    plugin: str | None,
    options: Mapping[str, Any],
) -> _PromptBindingRefusal | None:
    """Refuse unsupported prompt markers at the point of binding.

    ``wire_blob_inline_ref`` is not the only way an ``inline_content`` marker
    reaches node options: ``upsert_node``, ``patch_node_options``,
    ``splice_transform`` and ``set_pipeline`` accept a hand-authored widened
    marker, and plugin prevalidation withholds a top-level one as a deferred
    value. Supported scalar markers get a prompt review; unsupported prompt
    positions refuse here, including manually authored markers.

    A marker is not judged here when no session engine is attached (no blob can
    be looked up) or when its blob is not in this session: /validate reports it
    as missing.
    """
    session_engine = context.session_engine
    session_id = context.session_id
    if plugin != "llm" or session_engine is None or session_id is None:
        return None
    thawed = deep_thaw(options)
    for key, value in thawed.items():
        for option_path, blob_id in _inline_content_marker_blob_ids(value, key):
            field_path = f"node:{node_id}.options.{option_path}"
            if llm_prompt_surface_field(field_path) is None:
                continue
            if llm_prompt_file_scalar_field(field_path) is None:
                return _PromptBindingRefusal("File-backed LLM prompts bind only to prompt_template, system_prompt, or a query template.")
            blob = _sync_get_blob(session_engine, str(blob_id), session_id)
            if blob is None:
                continue
            size_error = prompt_file_size_error(field_path, blob["size_bytes"])
            if size_error is not None:
                return _PromptBindingRefusal(size_error, oversized=True)
            if is_llm_authored_prompt_surface_binding(
                field_path,
                node_plugins={node_id: plugin},
                creation_modality=CreationModality(blob["creation_modality"]),
            ):
                return _PromptBindingRefusal(
                    _llm_authored_prompt_surface_message(
                        tool_name=tool_name,
                        blob_id=blob_id,
                        node_id=node_id,
                        option_path=option_path,
                    )
                )
    return None


def _file_inject_refusal_message(*, tool_name: str, refusal: FileInjectContentRefusal) -> str:
    """The repairable refusal for ``file_inject`` content that is not a user-uploaded file.

    One text for every tool and every cause (a blob the user did not upload,
    literal content, ``default_content``); only the clause saying what was wrong
    differs. The problem and the repair are the predicate module's, so
    /validate words them the same way.
    """
    return (
        f"{tool_name} cannot set file_inject node '{refusal.node_name}' option '{refusal.option_path}': {refusal.problem}. {refusal.repair}"
    )


@trust_boundary(
    tier=3,
    source=(
        "node plugin options authored through an LLM composer tool call (upsert_node, patch_node_options, splice_transform, set_pipeline)"
    ),
    source_param="options",
    suppresses=(),
    invariant=(
        "returns the repairable file_inject refusal text when the options carry literal content, any default_content, "
        "or a marker naming a blob in this session that the user did not upload, and None for every other options shape; "
        "never raises on options"
    ),
    non_raising=True,
)
def _file_inject_node_option_error(
    context: ToolContext,
    *,
    tool_name: str,
    node_id: str,
    plugin: str | None,
    options: Mapping[str, Any],
) -> str | None:
    """Refuse a node-option write that gives ``file_inject`` content other than a user-uploaded file.

    Applied by every tool that can write node options (``upsert_node``,
    ``patch_node_options``, ``splice_transform``, ``set_pipeline``), on the
    options the node would hold. Literal content and ``default_content`` are
    refused from the options alone. A marker's blob is looked up in this
    session and refused unless the user uploaded it; a marker is not judged when no
    session engine is attached or its blob is not in this session, and
    /validate and run admission then apply the same rule to the blob they
    resolve. Returns ``None`` for every other plugin.
    """
    if plugin != FILE_INJECT_PLUGIN:
        return None
    option_refusals = file_inject_option_refusals(node_id, options)
    if option_refusals:
        return _file_inject_refusal_message(tool_name=tool_name, refusal=option_refusals[0])
    session_engine = context.session_engine
    session_id = context.session_id
    if session_engine is None or session_id is None:
        return None
    for key, value in deep_thaw(options).items():
        for option_path, blob_id in _inline_content_marker_blob_ids(value, key):
            blob = _sync_get_blob(session_engine, str(blob_id), session_id)
            if blob is None:
                continue
            refusal = file_inject_blob_refusal(
                f"node:{node_id}.options.{option_path}",
                blob_id=blob_id,
                node_plugins={node_id: plugin},
                created_by=blob["created_by"],
                creation_modality=CreationModality(blob["creation_modality"]),
            )
            if refusal is not None:
                return _file_inject_refusal_message(tool_name=tool_name, refusal=refusal)
    return None


def _file_inject_blob_binding_error(
    state: CompositionState,
    field_path: str,
    *,
    blob_id: UUID,
    created_by: str,
    creation_modality: CreationModality,
) -> str | None:
    """Refuse a blob the user did not upload at or beneath a ``file_inject`` node's ``files``.

    For the marker writers that bind one known blob: ``wire_blob_inline_ref``
    and YAML-import re-binding. The rule is ``file_inject_blob_refusal``, which
    /validate and run admission apply to the blob they resolve.
    """
    refusal = file_inject_blob_refusal(
        field_path,
        blob_id=blob_id,
        node_plugins={node.id: node.plugin for node in state.nodes if node.plugin is not None},
        created_by=created_by,
        creation_modality=creation_modality,
    )
    return None if refusal is None else _file_inject_refusal_message(tool_name="wire_blob_inline_ref", refusal=refusal)


def _file_inject_wired_marker_error(state: CompositionState, field_path: str) -> str | None:
    """Refuse a wired marker that leaves a ``file_inject`` node with content that is not an attached upload.

    ``wire_blob_inline_ref`` can only write a marker, so what it can break is
    where the marker lands: ``default_content``, or beneath an entry's
    ``content`` rather than at it. Judged on the node as written.
    """
    prefix, _separator, _rest = field_path.partition(".options.")
    if not prefix.startswith("node:"):
        return None
    node_id = prefix.removeprefix("node:")
    for node in state.nodes:
        if node.id == node_id and node.plugin == FILE_INJECT_PLUGIN:
            option_refusals = file_inject_option_refusals(node_id, node.options)
            if option_refusals:
                return _file_inject_refusal_message(tool_name="wire_blob_inline_ref", refusal=option_refusals[0])
    return None


@dataclass(frozen=True, slots=True)
class _PromptReplacement:
    """One llm node's stored options with the replaced prompt's review state removed."""

    base_options: Mapping[str, JsonValue]
    superseded_review_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        freeze_fields(self, "base_options")


def _prompt_replacement(stored_options: Mapping[str, JsonValue]) -> _PromptReplacement:
    """The replacement every whole-prompt writer applies to the node it names."""
    # Replace retained rows in place so the serialized options keep their key order.
    remaining = {key: value for key, value in stored_options.items() if key != PROMPT_TEMPLATE_PARTS_KEY}
    superseded: list[str] = []
    kept: list[InterpretationRequirement] = []
    for row in parse_interpretation_requirements(stored_options) or ():
        if row["kind"] == InterpretationKind.VAGUE_TERM.value:
            superseded.append(row["id"])
        else:
            kept.append(row)
    if kept:
        remaining[INTERPRETATION_REQUIREMENTS_KEY] = deep_thaw(kept)
    elif INTERPRETATION_REQUIREMENTS_KEY in remaining:
        del remaining[INTERPRETATION_REQUIREMENTS_KEY]
    return _PromptReplacement(base_options=remaining, superseded_review_ids=tuple(superseded))


def _whole_prompt_text_replacement(
    stored_options: Mapping[str, JsonValue],
    written: Mapping[str, JsonValue],
) -> _PromptReplacement | None:
    """Decide whether a write to an llm node replaces its whole prompt with text.

    The signal is explicit and belongs to the model: ``prompt_template`` is a
    plain string AND ``prompt_template_parts`` is present as ``null``. A file
    marker never qualifies (binding a file is ``wire_blob_inline_ref``), and
    ``prompt_template_parts: null`` alone replaces nothing. The server removes
    only the review state of the text the model replaced; it writes no prompt
    text, parts or requirement content of its own (by design, replacing A
    with B does not depend on what A was).

    Returns ``None`` when the write is not that signal or the stored prompt
    carries nothing to supersede, so an ordinary write keeps its ordinary path.
    """
    prompt = written["prompt_template"] if "prompt_template" in written else None
    if type(prompt) is not str:
        return None
    if PROMPT_TEMPLATE_PARTS_KEY not in written or written[PROMPT_TEMPLATE_PARTS_KEY] is not None:
        return None
    stored_parts = stored_options[PROMPT_TEMPLATE_PARTS_KEY] if PROMPT_TEMPLATE_PARTS_KEY in stored_options else None
    replacement = _prompt_replacement(stored_options)
    if stored_parts is None and not replacement.superseded_review_ids:
        return None
    return replacement


def _written_options_for_prompt_replacement(
    written: Mapping[str, JsonValue],
    stored_options: Mapping[str, JsonValue],
) -> tuple[Mapping[str, JsonValue], str | None]:
    """Strip echoed terms from a plain replacement, or explain a conflicting definition.

    Canonicalization gives a new definition the same id as the term it edits.
    Only the stored draft or the user's accepted value can be an echo.
    """
    remaining: dict[str, JsonValue] = {key: value for key, value in written.items() if key != PROMPT_TEMPLATE_PARTS_KEY}
    requirements = written[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in written else None
    if isinstance(requirements, (list, tuple)):
        stored = _requirements_by_id(stored_options)
        kept = []
        for row in requirements:
            if not isinstance(row, Mapping) or "kind" not in row or row["kind"] != InterpretationKind.VAGUE_TERM.value:
                kept.append(row)
                continue
            identity = row["id"] if "id" in row else None
            if type(identity) is str and identity in stored:
                previous = stored[identity]
                if (
                    previous["kind"] == InterpretationKind.VAGUE_TERM.value
                    and "user_term" in row
                    and "draft" in row
                    and row["user_term"] == previous["user_term"]
                    and row["draft"] in (previous["draft"], previous["accepted_value"])
                    and ("display_title" not in row or ("display_title" in previous and row["display_title"] == previous["display_title"]))
                ):
                    continue
            return written, (
                "Nothing was changed. The new term definition has no place in a plain prompt. "
                "Send the new prompt_template_parts with an interpretation_ref for the definition, "
                "or omit the term row to replace the whole prompt with plain text."
            )
        remaining[INTERPRETATION_REQUIREMENTS_KEY] = kept
    return remaining, None


# Result keys for a write that carried a node's existing prompt text. One
# constant each, so the names and the sentence change in one place.
PROMPT_UNCHANGED_NODE_IDS_KEY: Final = "prompt_unchanged_node_ids"
PROMPT_UNCHANGED_NOTE_KEY: Final = "prompt_unchanged_note"


def _prompt_and_reviews_unchanged(before: NodeSpec, after: NodeSpec) -> bool:
    """Check the receipt against the reconciled node, including drafts in pending slots."""
    keys = ("prompt_template", "approved_prompt_artifact_hash")
    previous = {key: before.options[key] for key in keys if key in before.options}
    current = {key: after.options[key] for key in keys if key in after.options}
    return (
        previous == current
        and _requirements_by_id(before.options) == _requirements_by_id(after.options)
        and prompt_review_anchor_hash_from_options(before.options) == prompt_review_anchor_hash_from_options(after.options)
    )


def _texts_of_the_stored_prompt(stored_options: Mapping[str, JsonValue]) -> frozenset[str]:
    """The two renderings the server hands out for a node's stored prompt.

    The stored compiled ``prompt_template`` (what the turn context shows) and
    the authoring export's ``prompt_template`` (what
    ``get_pipeline_state(component="set_pipeline_arguments")`` returns, with
    its placeholder words at each term slot). The export text comes from the
    export's own serializer, so the two cannot drift.
    """
    texts: set[str] = set()
    stored_prompt = stored_options["prompt_template"] if "prompt_template" in stored_options else None
    if type(stored_prompt) is str:
        texts.add(stored_prompt)
    try:
        exported = serialize_authoring_review_options(stored_options)
    except ValueError:
        # Stored options the export itself cannot serialize have no export text.
        return frozenset(texts)
    exported_prompt = exported["prompt_template"] if "prompt_template" in exported else None
    if type(exported_prompt) is str:
        texts.add(exported_prompt)
    return frozenset(texts)


def _joined_prompt_parts(parts: list[JsonValue]) -> list[JsonValue]:
    """Compare wording between slots independently of where text was split."""
    joined: list[JsonValue] = []
    text: list[str] = []
    for part in parts:
        match part:
            case {"kind": "text", "text": str(fragment), **extra} if not extra:
                text.append(fragment)
            case _:
                if text:
                    joined.append({"kind": "text", "text": "".join(text)})
                    text.clear()
                joined.append(part)
    if text:
        joined.append({"kind": "text", "text": "".join(text)})
    return joined


def _written_options_keeping_an_unchanged_prompt(
    stored_options: Mapping[str, JsonValue],
    written: Mapping[str, JsonValue],
    *,
    merge_patch: bool,
) -> Mapping[str, JsonValue] | None:
    """The write with the stored structured prompt kept, when it re-sends that prompt's own text.

    Text equal to a rendering the server hands out for the stored prompt (see
    ``_texts_of_the_stored_prompt``) keeps the prompt's structure when
    ``prompt_template_parts`` is null or absent. A single space counts as a
    change. The receipt depends on the reviews after reconciliation.

    A merge patch loses its ``prompt_template`` and its null parts key, so the
    stored prompt is not touched and the export's placeholder words are never
    written. A whole-node write gets the stored text and parts back, and the
    stored requirement rows when it sent no ``interpretation_requirements`` key
    at all; rows it did send are judged as on any write that keeps the prompt.
    Nothing here is authored: every value restored is the node's own stored
    value. Stored rows are restored in no other case.

    When only the text boundaries moved, retain the stored segmentation
    for the review hash and let the ordinary text conflict check run.
    """
    stored_parts = stored_options[PROMPT_TEMPLATE_PARTS_KEY] if PROMPT_TEMPLATE_PARTS_KEY in stored_options else None
    if stored_parts is None:
        return None
    if PROMPT_TEMPLATE_PARTS_KEY in written and written[PROMPT_TEMPLATE_PARTS_KEY] is not None:
        match deep_thaw(written[PROMPT_TEMPLATE_PARTS_KEY]), deep_thaw(stored_parts):
            case (list() as proposed, list() as previous) if proposed != previous:
                if _joined_prompt_parts(proposed) == _joined_prompt_parts(previous):
                    return {**written, PROMPT_TEMPLATE_PARTS_KEY: previous}
        return None
    prompt = written["prompt_template"] if "prompt_template" in written else None
    if type(prompt) is not str or prompt not in _texts_of_the_stored_prompt(stored_options):
        return None
    kept: dict[str, JsonValue] = {key: value for key, value in written.items() if key not in ("prompt_template", PROMPT_TEMPLATE_PARTS_KEY)}
    if merge_patch:
        return kept
    kept["prompt_template"] = stored_options["prompt_template"]
    kept[PROMPT_TEMPLATE_PARTS_KEY] = deep_thaw(stored_parts)
    if INTERPRETATION_REQUIREMENTS_KEY not in written:
        stored_rows = stored_options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in stored_options else None
        if isinstance(stored_rows, (list, tuple)):
            kept[INTERPRETATION_REQUIREMENTS_KEY] = [deep_thaw(row) for row in stored_rows]
    return kept


def _count_pending_terms_stranded_by_query_file(
    before: Mapping[str, JsonValue],
    after: Mapping[str, JsonValue],
) -> int:
    """Count pending vague-term reviews a query-template file would leave unresolvable.

    ``vague_term_wiring_count`` is the one resolvability contract, the same one
    the node-authoring doors apply through ``composition_review_contract_error``:
    once a query has its own template, no pending term on the node is wired.
    Comparing before with after keeps a node that was already stranded from
    refusing a wire that did not strand it.
    """
    stranded = 0
    for row in parse_interpretation_requirements(after) or ():
        if row["kind"] != InterpretationKind.VAGUE_TERM.value or row["status"] != "pending":
            continue
        user_term = row["user_term"]
        if vague_term_wiring_count(before, user_term=user_term) == 1 and vague_term_wiring_count(after, user_term=user_term) != 1:
            stranded += 1
    return stranded


def _query_file_stranded_term_refusal(node_id: str, field_path: str, stranded_count: int, *, node_index: int) -> str:
    """State the refused target and pending count, with an exact read for the review rows.

    Keep the full wire field path and node ID, but leave the review IDs and
    terms in paged state inspection. Keep the code literal so that pasting
    this message into ``explain_validation_error`` finds the code's guidance.
    """
    review_path = f"/options/{INTERPRETATION_REQUIREMENTS_KEY}"
    # That component spelling selects the authoring projection before node lookup.
    if node_id == "set_pipeline_arguments":
        inspection = {"field_path": f"/nodes/{node_index}{review_path}"}
    else:
        inspection = {"component": node_id, "field_path": review_path}
    return (
        f"Binding a file to field_path {field_path!r} is refused (vague_term_query_override). "
        f"It would strand pending term reviews on node {node_id!r} (count {stranded_count}). Nothing was changed. "
        f"{VAGUE_TERM_QUERY_OVERRIDE_REPAIR} "
        f"Review details are available from get_pipeline_state with arguments {json.dumps(inspection)}."
    )


def _matches_authored_prompt(
    text: str,
    parts: tuple[PromptPart, ...],
    stored: Mapping[str, InterpretationRequirement],
    rows: Mapping[str, InterpretationRequirement],
    *,
    placeholders: bool,
) -> bool:
    """Check a definition edit against every part, without expanding repeated definitions."""
    offset = 0
    for part in parts:
        if part["kind"] == "text":
            fragment = part["text"]
        else:
            identity = part["requirement_id"]
            if identity not in rows or identity not in stored:
                return False
            row = rows[identity]
            previous = stored[identity]
            value = row["draft"]
            if previous["status"] == "resolved" and value in (previous["draft"], previous["accepted_value"]):
                value = previous["accepted_value"]
            if placeholders:
                value = f"{{{{interpretation:{row['user_term']}}}}}"
            if value is None:
                return False
            fragment = value
        if not text.startswith(fragment, offset):
            return False
        offset += len(fragment)
    return offset == len(text)


def _structured_prompt_template_refusal(
    node_id: str,
    current_options: Mapping[str, JsonValue],
    patch: Mapping[str, JsonValue],
) -> str | None:
    """Shared structured-prompt guard for option patches and file binding."""
    if "prompt_template" not in patch:
        return None
    candidate = patch["prompt_template"]
    current_parts = current_options[PROMPT_TEMPLATE_PARTS_KEY] if PROMPT_TEMPLATE_PARTS_KEY in current_options else None
    parts = patch[PROMPT_TEMPLATE_PARTS_KEY] if PROMPT_TEMPLATE_PARTS_KEY in patch else current_parts
    # The marker branch reads the STORED parts as well as the written ones: a
    # write that nulls prompt_template_parts in the same call must not carry a
    # file marker past this guard. Only wire_blob_inline_ref binds a file.
    if (parts is not None or current_parts is not None) and is_widened_blob_ref(deep_thaw(candidate)) is not None:
        return (
            f"Node '{node_id}' has a structured prompt with interpretation slots, and this path cannot put a file on it. "
            f"To replace the whole prompt with a file, call wire_blob_inline_ref on node:{node_id}.options.prompt_template: "
            "it removes the structured parts and the old prompt's term reviews, and the file gets its own approval card. "
            "To keep the structured prompt, edit its text parts in place with change_substring or patch_node_options on "
            "prompt_template_parts, preserving interpretation_ref entries."
        )
    if parts is None:
        return None
    if (
        PROMPT_TEMPLATE_PARTS_KEY in patch
        and current_parts is not None
        and deep_thaw(parts) == deep_thaw(current_parts)
        and (type(candidate) is not str or candidate not in _texts_of_the_stored_prompt(current_options))
    ):
        if type(candidate) is str:
            stored_parts = _prompt_parts(current_options)
            assert stored_parts is not None
            stored = _requirements_by_id(current_options)
            rows = _requirements_by_id(patch) if INTERPRETATION_REQUIREMENTS_KEY in patch else stored
            if any(_matches_authored_prompt(candidate, stored_parts, stored, rows, placeholders=slots) for slots in (False, True)):
                return None
        return (
            f"Node '{node_id}' has unchanged prompt_template_parts. They would overwrite the new prompt_template text. "
            "Nothing was changed. To keep the term, edit the text in prompt_template_parts, keeping the interpretation_ref entries, "
            "or replace the whole prompt by sending the new prompt_template with prompt_template_parts: null."
        )
    if candidate != current_options.get("prompt_template") and PROMPT_TEMPLATE_PARTS_KEY not in patch:
        return (
            f"Node '{node_id}' has a structured prompt, and this call sends different prompt_template text without "
            "prompt_template_parts. Nothing was changed. If you are NOT replacing this prompt (for example the node was "
            "re-sent while changing something else), make the other change with a narrower tool that leaves this node "
            "alone, or send the node whole and unedited if get_pipeline_state(component='set_pipeline_arguments') returns "
            "it. To keep the term, edit the text in prompt_template_parts and preserve its interpretation_ref entries. "
            "Only to REPLACE the whole prompt with new text, send prompt_template together with "
            "prompt_template_parts: null; the old prompt's term reviews are removed and the new text gets a review card."
        )
    return None


def _execute_wire_blob_inline_ref(
    validated: WireBlobInlineRefArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Author a widened blob_ref inline-content marker into composition state."""
    session_engine = context.session_engine
    session_id = context.session_id
    if session_engine is None or session_id is None:
        return _failure_result(state, "Blob tools require session context.", error_code="inline_blob_session_required")

    field_path = validated.field_path
    selector = canonical_resource_uuid(validated.blob_id)
    if selector is None:
        return _failure_result(state, _BLOB_ID_UUID_ERROR, error_code="inline_blob_id_invalid")
    blob_id = UUID(selector)

    # The argument model validates ContentEncoding and defaults absence to utf-8.
    encoding = validated.encoding

    blob = _sync_get_blob(session_engine, selector, session_id)
    if blob is None:
        return _failure_result(state, f"Blob '{blob_id}' not found.", error_code="inline_blob_missing")
    if blob["status"] != "ready":
        return _failure_result(state, f"Blob '{blob_id}' is not ready (status: {blob['status']}).", error_code="inline_blob_not_ready")
    if blob["mime_type"] not in ALLOWED_MIME_TYPES:
        return _failure_result(
            state, f"Blob '{blob_id}' is not inline text. {INLINE_BLOB_NOT_TEXT_REPAIR}", error_code=INLINE_BLOB_NOT_TEXT_CODE
        )
    pinned_hash = blob["content_hash"]
    if pinned_hash is None:
        raise AuditIntegrityError(f"Ready blob '{blob_id}' has null content_hash; cannot author inline_content ref")

    try:
        ref = BlobInlineRef(
            field_path=field_path,
            blob_id=blob_id,
            sha256=pinned_hash,
            encoding=encoding,
        )
    except ValueError as exc:
        return _failure_result(state, f"Invalid field_path for inline blob ref: {exc}", error_code="inline_blob_field_path_invalid")

    node_id = ref.field_path.partition(".options.")[0].removeprefix("node:")
    # The state the marker is written into. It differs from ``state`` only when
    # the file replaces a structured prompt; every refusal below still returns
    # the untouched ``state``, and reviews reconcile against it.
    apply_state = state
    superseded_review_ids: tuple[str, ...] = ()
    if ref.field_path.startswith("node:"):
        node = next((item for item in state.nodes if item.id == node_id), None)
        if node is not None and node.plugin == "llm":
            if llm_prompt_file_scalar_field(ref.field_path) is not None and encoding != "utf-8":
                return _failure_result(
                    state,
                    "File-backed LLM prompts require UTF-8 text.",
                    error_code="inline_blob_field_path_invalid",
                )
            if llm_prompt_surface_field(ref.field_path) is not None and llm_prompt_file_scalar_field(ref.field_path) is None:
                return _failure_result(
                    state,
                    "File-backed LLM prompts bind only to prompt_template, system_prompt, or a query template.",
                    error_code="inline_blob_field_path_invalid",
                )
            size_error = prompt_file_size_error(ref.field_path, blob["size_bytes"])
            if size_error is not None:
                scalar = llm_prompt_file_scalar_field(ref.field_path)
                return _failure_result(
                    state,
                    size_error,
                    error_code="plugin_options_invalid"
                    if scalar is not None and is_template_binding_path(scalar[1])
                    else "prompt_file_too_large",
                )
            if ref.field_path == f"node:{node_id}.options.prompt_template":
                # Binding a file REPLACES the prompt, whatever form it had, and
                # supersedes every card that reviewed the old text: the file's
                # own review card is the one review of the new prompt
                # (by design). A state whose requirements are
                # already non-canonical is refused first, so the replacement
                # can never launder a malformed row away.
                stored_error = _composition_canonical_interpretation_requirement_error(state, tool_name="wire_blob_inline_ref")
                if stored_error is not None:
                    return _failure_result(state, stored_error, error_code="interpretation_requirements_invalid")
                replacement = _prompt_replacement(node.options)
                superseded_review_ids = replacement.superseded_review_ids
                apply_state = replace(
                    state,
                    nodes=tuple(replace(item, options=replacement.base_options) if item.id == node_id else item for item in state.nodes),
                )

    prompt_surface_error = _llm_authored_prompt_surface_error(
        state,
        ref.field_path,
        blob_id=blob_id,
        creation_modality=CreationModality(blob["creation_modality"]),
    )
    if prompt_surface_error is not None:
        return _failure_result(state, prompt_surface_error, error_code="llm_authored_inline_blob_content")
    file_inject_blob_error = _file_inject_blob_binding_error(
        state,
        ref.field_path,
        blob_id=blob_id,
        created_by=blob["created_by"],
        creation_modality=CreationModality(blob["creation_modality"]),
    )
    if file_inject_blob_error is not None:
        return _failure_result(state, file_inject_blob_error, error_code="file_inject_content_not_uploaded")

    marker: InlineContentMarker = {
        "blob_ref": str(blob_id),
        "mode": "inline_content",
        "sha256": pinned_hash,
    }
    if encoding != "utf-8":
        marker["encoding"] = encoding

    try:
        new_state = _apply_inline_blob_marker(apply_state, ref.field_path, marker)
    except ValueError as exc:
        return _failure_result(state, str(exc), error_code="inline_blob_field_path_invalid")
    if llm_prompt_file_scalar_field(ref.field_path) is not None:
        new_state = replace(
            new_state,
            nodes=tuple(
                replace(
                    item,
                    options=_options_with_default_prompt_template_review(
                        node_id=item.id,
                        plugin=item.plugin,
                        options=item.options,
                        existing_options=next((old.options for old in state.nodes if old.id == item.id), None),
                    ),
                )
                if item.id == node_id and item.plugin == "llm"
                else item
                for item in new_state.nodes
            ),
        )
    file_inject_error = _file_inject_wired_marker_error(new_state, ref.field_path)
    if file_inject_error is not None:
        return _failure_result(state, file_inject_error, error_code="file_inject_content_not_uploaded")
    canonical_error = _composition_canonical_interpretation_requirement_error(
        new_state,
        tool_name="wire_blob_inline_ref",
    )
    if canonical_error is not None:
        return _failure_result(
            state,
            canonical_error,
            error_code="interpretation_requirements_invalid",
        )
    endpoint_policy_error = _inline_blob_endpoint_policy_error(new_state, ref.field_path)
    if endpoint_policy_error is not None:
        return _failure_result(state, endpoint_policy_error, error_code="aws_s3_endpoint_url_not_allowed")
    # The marker rewrites the component's options in place, so a resolved
    # review whose artifact covers the wired field must reopen (or the edit is
    # refused here) — the same post-mutation invariant splice_transform and the
    # option patchers enforce. Without it the review stayed ``resolved`` over a
    # drifted anchor and Execute failed with a bare drift ValueError.
    try:
        reconciled = reconcile_authoritative_reviews(state, new_state, turn_start=context.turn_start_state)
    except (KeyError, TypeError, ValueError) as exc:
        return _failure_result(
            state,
            review_reconciliation_failure_message(exc, retry_hint="Re-inspect the pipeline and retry."),
            error_code="review_reconciliation_failed",
        )
    canonical_error = _composition_canonical_interpretation_requirement_error(
        reconciled,
        tool_name="wire_blob_inline_ref",
    )
    if canonical_error is not None:
        return _failure_result(
            state,
            canonical_error,
            error_code="interpretation_requirements_invalid",
        )
    query_file = llm_prompt_file_scalar_field(ref.field_path)
    if query_file is not None and query_file[1].startswith("queries."):
        # A file on one query's template gives that query its own prompt. The
        # node-authoring doors refuse that beside a pending node-level term
        # review (vague_term_query_override); this door wrote it, leaving a
        # review nothing could resolve and every later node edit refused.
        target = next(((index, item) for index, item in enumerate(state.nodes) if item.id == node_id and item.plugin == "llm"), None)
        if target is not None:
            node_index, wired_before = target
            wired_after = next(item for item in reconciled.nodes if item.id == node_id)
            stranded_count = _count_pending_terms_stranded_by_query_file(wired_before.options, wired_after.options)
            if stranded_count:
                return _failure_result(
                    state,
                    _query_file_stranded_term_refusal(node_id, ref.field_path, stranded_count, node_index=node_index),
                    error_code="vague_term_query_override",
                )
    data: BlobReferenceNotes = {"field_path": ref.field_path, "filename": blob["filename"]}
    if superseded_review_ids:
        # The replaced prompt's vague-term reviews, named so the model can tell
        # the user which definitions no longer apply.
        data["superseded_review_ids"] = list(superseded_review_ids)
    return _mutation_result(reconciled, _affected_component_for_inline_field_path(ref.field_path), data=data)


_WIRE_BLOB_INLINE_REF_DECLARATION = ToolDeclaration(
    name="wire_blob_inline_ref",
    response_contract=WIRE_BLOB_INLINE_REF_RESPONSE,
    binding=bind_arguments(WireBlobInlineRefArgumentsModel, _execute_wire_blob_inline_ref, label="wire_blob_inline_ref arguments"),
    kind=ToolKind.BLOB_MUTATION,
    description=(
        "Author a widened blob_ref inline_content marker at a canonical field_path. "
        "Composer pins sha256 from blob metadata; callers must not pass content bytes. "
        "Only inline-text MIME is accepted; upload or create a plain-text .txt or .md file for a prompt. "
        f"Each prompt file must fit {BLOB_INLINE_PER_REF_BYTE_CAP} bytes. Templates must also fit {MAX_JINJA_TEMPLATE_BYTES} bytes. "
        "User and agent UTF-8 prompt files need full-content llm_prompt_template approval after binding or changes. "
        "One card covers all prompt text of the step and appears once no prompt is missing. "
        "Only prompt_template, system_prompt, and individual query templates accept prompt files, never model or whole queries. "
        "Wiring a file onto prompt_template REPLACES the whole prompt, whatever was there: prompt_template_parts and every vague-term review of the old text (pending or accepted) are removed, and the file needs approval. "
        "Wiring a file onto system_prompt or one query template replaces only that text and removes no term review. "
        "A query template is refused (vague_term_query_override) if the wire would strand pending node-level term reviews. "
        "The refusal names the repairs. "
        "Once applied, returns `field_path`, `filename` and, for removed prompt reviews, `superseded_review_ids`."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "field_path": {
                "type": "string",
                "description": (
                    "Canonical path: source.options.<field>, source:<name>.options.<field>, "
                    "node:<node_id>.options.<field> for a transform, aggregation, or collector, "
                    "or output:<name>.options.<field>. Address an existing list item by its 0-based position, "
                    "e.g. node:<node_id>.options.queries.0.template; a position never creates an item or a key."
                    + _BLOB_INLINE_REF_OWNERSHIP_SCHEMA_NOTE
                ),
            },
            "blob_id": {
                "type": "string",
                "format": "uuid",
                "description": "Ready inline-text blob ID; binary MIME is refused. For a prompt, upload or create plain text (.txt or .md).",
            },
            "encoding": {
                "type": "string",
                "enum": sorted(ALLOWED_CONTENT_ENCODINGS),
                "default": "utf-8",
                "description": "Text decoder used at runtime. Defaults to utf-8.",
            },
        },
        "required": ["field_path", "blob_id"],
        "additionalProperties": False,
    },
)


_ALLOWED_BLOB_MIME_TYPES = ALLOWED_MIME_TYPES

_BLOB_QUOTA_BYTES: int = 500 * 1024 * 1024


def _resolve_blob_quota_bytes(max_blob_storage_per_session_bytes: int | None) -> int:
    return _BLOB_QUOTA_BYTES if max_blob_storage_per_session_bytes is None else max_blob_storage_per_session_bytes


@dataclass(frozen=True, slots=True)
class _PreparedBlobCreate:
    """Validated blob-create payload ready for filesystem/DB persistence.

    Provenance fields
    -----------------
    ``creation_modality`` declares how the content was produced; mirror
    enum is :class:`elspeth.contracts.enums.CreationModality`.  The five
    ``creating_*`` fields carry LLM-provenance and are populated only for
    LLM-authored modalities — the all-or-nothing invariant is enforced at
    the DB layer by ``ck_blobs_creating_llm_provenance_nullability`` in
    ``web/sessions/models.py``.  ``created_from_message_id`` binds the
    blob to the user chat message that triggered its creation; the
    composite FK on ``(created_from_message_id, session_id)`` rejects
    cross-session lineage.
    """

    blob_id: str
    filename: str
    mime_type: str
    content_bytes: bytes = field(repr=False)
    content_hash: str
    storage_path: Path
    description: str | None
    creation_modality: CreationModality
    created_from_message_id: str | None
    creating_model_identifier: str | None
    creating_model_version: str | None
    creating_provider: str | None
    creating_composer_skill_hash: str | None
    creating_arguments_hash: str | None


@dataclass(frozen=True, slots=True)
class _BlobCreationProvenance:
    creation_modality: CreationModality
    creating_model_identifier: str | None
    creating_model_version: str | None
    creating_provider: str | None
    creating_composer_skill_hash: str | None
    creating_arguments_hash: str | None


def _verbatim_blob_creation_provenance() -> _BlobCreationProvenance:
    return _BlobCreationProvenance(
        creation_modality=CreationModality.VERBATIM,
        creating_model_identifier=None,
        creating_model_version=None,
        creating_provider=None,
        creating_composer_skill_hash=None,
        creating_arguments_hash=None,
    )


def _blob_provenance_message_id(user_message_id: str | None) -> str | None:
    return _blob_provenance_string(user_message_id)


def _blob_provenance_string(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized if normalized else None


def _blob_creation_provenance(content: str, context: ToolContext) -> _BlobCreationProvenance:
    """Classify composer-created blob content and return DB provenance fields."""
    user_message_id = _blob_provenance_message_id(context.user_message_id)
    if user_message_id is not None and context.user_message_content is not None and content and content in context.user_message_content:
        return _verbatim_blob_creation_provenance()

    required = {
        "user_message_id": user_message_id,
        "composer_model_identifier": _blob_provenance_string(context.composer_model_identifier),
        "composer_model_version": _blob_provenance_string(context.composer_model_version),
        "composer_provider": _blob_provenance_string(context.composer_provider),
        "composer_skill_hash": _blob_provenance_string(context.composer_skill_hash),
        "tool_arguments_hash": _blob_provenance_string(context.tool_arguments_hash),
    }
    missing = tuple(name for name, value in required.items() if value is None)
    if missing:
        raise AuditIntegrityError(f"LLM-authored blob provenance requires complete composer context; missing: {', '.join(missing)}")

    return _BlobCreationProvenance(
        creation_modality=CreationModality.LLM_GENERATED,
        creating_model_identifier=required["composer_model_identifier"],
        creating_model_version=required["composer_model_version"],
        creating_provider=required["composer_provider"],
        creating_composer_skill_hash=required["composer_skill_hash"],
        creating_arguments_hash=required["tool_arguments_hash"],
    )


@trust_boundary(
    tier=3,
    source="one component's frozen options tree (web/LLM-authored content retained through CompositionState freezing)",
    source_param="options",
    suppresses=("R5",),
    invariant=(
        "returns True only on a blob_ref / blob_id / *_blob_id value, or a blob:<uuid> path / file "
        "sentinel, that is UUID-identical to blob_id (any hex case), or a path / file value equal to "
        "storage_path, found by full structural traversal (mappings and list/tuple at any depth); raises "
        "AuditIntegrityError on a present-but-non-str blob_ref / blob_id / *_blob_id (audited-state "
        "corruption) rather than treating the blob as unbound"
    ),
    test_ref="tests/unit/web/composer/test_blob_inline_tools.py::test_state_options_reference_blob_crashes_on_non_str_blob_ref",
    test_fingerprint="cc4ab30745da588422649670128e04e05a2b19ad065a5750801cfc3a86e56a3b",
)
def _state_options_reference_blob(
    options: Mapping[str, Any],
    blob_id: str,
    storage_path: str,
    *,
    owner: str,
) -> bool:
    """Recursively inspect one component's options for references to a blob.

    Recognizes the UNION of the vocabularies the other blob walkers use
    (``web/blobs/service._option_value_references_blob``,
    ``web/coordination/repository._option_value_references_blob``,
    ``yaml_generator``'s public-YAML strip list) — no single one of them
    knows the whole set: ``blob_ref`` values (top-level source bindings and
    nested inline-content markers), ``blob_id`` and any ``*_blob_id``
    custody key, and ``path``/``file`` values equal to either the blob's
    canonical ``storage_path`` or its ``blob:<uuid>`` sentinel.  Id values
    are compared by UUID identity (``names_same_blob``), because the binding
    path accepts either hex case.  Traversal is full: every nested mapping
    and every list/tuple element at any depth is inspected, so a binding
    inside a list of lists is seen.  Frozen state options are Mapping/tuple
    shaped, hence the structural checks here rather than the exact
    ``dict``/``list`` checks the DB-side walker uses.

    Before elspeth-4f3cd4155b this walker knew only ``blob_ref``/``path``/
    ``file`` and descended one level into sequences, and only into mapping
    elements — while its docstring claimed the coverage above. A blob bound
    through ``blob_id`` vocabulary, or through a mapping two sequence levels
    down, read as UNBOUND and became updatable/deletable under an accepted
    composition. This function is the SOLE retention guard over the live
    authored state on both update and delete; the adjacent
    ``_composition_references_blob`` only runs when an active run exists.

    A present-but-non-str ``blob_ref`` / ``blob_id`` / ``*_blob_id`` cannot
    arise from any valid authoring path (the canonical writers always record
    ``blob["id"]`` as a string); it is a corruption of the audited
    CompositionState.  Silently treating it as "not bound" would let
    update/delete mutate a blob that is in fact bound, defeating the guard —
    so escalate rather than suppress.
    """
    for key, value in options.items():
        if isinstance(key, str) and (key == "blob_ref" or key == "blob_id" or key.endswith("_blob_id")):
            if value is None:
                continue
            if not isinstance(value, str):
                raise AuditIntegrityError(f"{owner} has a non-str {key} ({type(value).__name__}); CompositionState integrity anomaly")
            if names_same_blob(value, blob_id):
                return True
        elif key in ("path", "file") and isinstance(value, str):
            if value == storage_path:
                return True
            if value.startswith("blob:") and names_same_blob(value.removeprefix("blob:"), blob_id):
                return True
        else:
            # Descend into the value whatever its shape. Mappings recurse so
            # key vocabulary applies at every depth; list/tuple elements are
            # each pushed in turn, so ``[[{"blob_ref": ...}]]`` is seen.
            # Scalars never reference a blob on their own: a bare string equal
            # to the storage path is only a binding under a ``path``/``file``
            # key, which is the DB-side walker's rule too.
            pending: list[object] = [value]
            while pending:
                item = pending.pop()
                if isinstance(item, Mapping):
                    if _state_options_reference_blob(item, blob_id, storage_path, owner=owner):
                        return True
                elif isinstance(item, (list, tuple)):
                    pending.extend(item)
    return False


def _state_references_blob(state: CompositionState, blob_id: str, storage_path: str) -> bool:
    """Whether the current composition references a blob anywhere.

    Walks every source, node, and output option tree — the same coverage
    ``_composition_references_blob`` applies to an active run's persisted
    pipeline dict, applied here to the live authored state so update/delete
    cannot invalidate an accepted composition through a nested reference the
    old top-level-source check never saw (elspeth-b3feba9a7c).
    """
    for source_name, source in state.sources.items():
        if _state_options_reference_blob(source.options, blob_id, storage_path, owner=f"Source '{source_name}'"):
            return True
    for node in state.nodes:
        if _state_options_reference_blob(node.options, blob_id, storage_path, owner=f"Node '{node.id}'"):
            return True
    for output in state.outputs:
        if _state_options_reference_blob(output.options, blob_id, storage_path, owner=f"Output '{output.name}'"):
            return True
    return False


def _blob_storage_path(data_dir: str, session_id: str, blob_id: str, filename: str) -> Path:
    """Compute blob storage path matching BlobServiceImpl layout.

    Pattern: {data_dir}/blobs/{session_id}/{blob_id}_{filename}
    """
    return Path(data_dir).resolve() / "blobs" / session_id / f"{blob_id}_{filename}"


def _check_blob_quota(
    conn: Connection,
    session_id: str,
    additional_bytes: int,
    *,
    quota_bytes: int | None = None,
    session_locked: bool = False,
) -> str | None:
    """Check if adding bytes would exceed the session blob quota.

    Returns an error message if quota exceeded, None if OK.
    Runs inside an existing transaction for TOCTOU safety.
    """
    if not session_locked:
        _lock_session_for_blob_quota(conn, session_id)
    current_total = conn.execute(
        select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0)).where(blobs_table.c.session_id == session_id)
    ).scalar_one()
    current_total = int(current_total)
    resolved_quota = _resolve_blob_quota_bytes(quota_bytes)
    if current_total + additional_bytes > resolved_quota:
        return f"Session blob quota exceeded: {current_total + additional_bytes} bytes would exceed {resolved_quota} byte limit."
    return None


def _prepare_blob_create(
    *,
    filename: str,
    mime_type: str,
    content: str,
    description: str | None = None,
    data_dir: str,
    session_id: str,
    creation_modality: CreationModality,
    created_from_message_id: str | None,
    creating_model_identifier: str | None = None,
    creating_model_version: str | None = None,
    creating_provider: str | None = None,
    creating_composer_skill_hash: str | None = None,
    creating_arguments_hash: str | None = None,
) -> _PreparedBlobCreate:
    """Prepare admitted blob fields and allocate their storage path.

    Type guarantees on entry
    ------------------------
    Production callers pass fields directly from CreateBlobArgumentsModel
    or the set_pipeline source's _InlineBlobModel after Pydantic admission.
    The explicit keyword parameters preserve that shared typed contract.

    Semantic checks below this point (MIME allowlist, filename
    sanitisation, UTF-8 encodability) ARE NOT type checks — they enforce
    content-validity rules Pydantic cannot express — and remain.

    Provenance kwargs
    -----------------
    All callers MUST supply ``creation_modality`` and
    ``created_from_message_id``.  The five ``creating_*`` kwargs default
    to ``None`` and MUST be left as ``None`` for ``CreationModality.VERBATIM``;
    the three LLM-authored modalities require all five.  The DB-side
    CHECK ``ck_blobs_creating_llm_provenance_nullability`` rejects any
    other combination.  We do not duplicate the biconditional in Python
    — the constraint IS the validation, per the engine-patterns-reference
    skill §Offensive Programming Examples.
    """
    if is_llm_authored_creation_modality(creation_modality) and created_from_message_id is None:
        raise AuditIntegrityError(
            "LLM-authored blob creation_modality requires created_from_message_id so the audit trail can walk back to the triggering chat message"
        )

    if mime_type not in _ALLOWED_BLOB_MIME_TYPES:
        # Tier-3 boundary: the LLM-supplied mime_type is not in the
        # operator-controlled allowlist. ToolArgumentError keeps the
        # leak-prevention discipline (no value field) — only the
        # allowlist itself appears in the LLM echo, never the rejected
        # value. Composer exception-channel discipline (CEC1) requires
        # ToolArgumentError here, not bare ValueError.
        allowed = ", ".join(sorted(_ALLOWED_BLOB_MIME_TYPES))
        raise ToolArgumentError(
            code="semantic_rule",
            argument="mime_type",
            expected=f"one of: {allowed}",
            actual_type="str",
        )

    try:
        safe_filename = sanitize_filename(filename)
    except ValueError as exc:
        # Tier-3 boundary: filename failed sanitization (path traversal,
        # empty after strip, etc.). The underlying ValueError message
        # may echo the offending filename, so we wrap with
        # ToolArgumentError (no value field) and preserve the original
        # cause on __cause__ for auditors. CEC1 channel discipline.
        raise ToolArgumentError(
            code="semantic_rule",
            argument="filename",
            expected="a sanitizable filename (no path separators, non-empty after stripping)",
            actual_type="str",
        ) from exc

    # UTF-8 encode guard: a Python ``str`` that contains
    # an unpaired surrogate code point (e.g. ``"\udc80"``) is a valid
    # ``str`` but is NOT encodable to UTF-8 — the underlying file write
    # would raise UnicodeEncodeError downstream and leave the audit layer
    # holding a half-written blob row.  Wrap as ToolArgumentError here
    # so the compose loop's ARG_ERROR routing handles it the same way as
    # disallowed MIME types and unsanitizable filenames (CEC1 channel).
    try:
        content_bytes = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ToolArgumentError(
            code="semantic_rule",
            argument="content",
            expected="valid UTF-8 text",
            actual_type="str (contained non-encodable character, e.g. surrogate)",
        ) from exc
    file_hash = content_hash(content_bytes)
    blob_id = str(uuid4())
    return _PreparedBlobCreate(
        blob_id=blob_id,
        filename=safe_filename,
        mime_type=mime_type,
        content_bytes=content_bytes,
        content_hash=file_hash,
        storage_path=_blob_storage_path(data_dir, session_id, blob_id, safe_filename),
        description=description,
        creation_modality=creation_modality,
        created_from_message_id=created_from_message_id,
        creating_model_identifier=creating_model_identifier,
        creating_model_version=creating_model_version,
        creating_provider=creating_provider,
        creating_composer_skill_hash=creating_composer_skill_hash,
        creating_arguments_hash=creating_arguments_hash,
    )


def _require_blob_tool_authority(context: ToolContext) -> tuple[SessionOperationAuthority, SessionOperationContext]:
    operation = context.session_operation_context
    authority = context.session_operation_authority
    if type(operation) is not SessionOperationContext or authority is None:
        raise AuditIntegrityError("Blob effects require the actual session operation context and authority")
    if operation.fence.session_id != context.session_id:
        raise AuditIntegrityError("Blob effect operation context does not own the session")
    authority.compare_and_swap(operation)
    return authority, operation


def _persist_prepared_blob_create(
    prepared: _PreparedBlobCreate,
    *,
    already_reserved: bool = False,
    session_engine: Engine,
    session_id: str,
    origin: EffectOrigin,
    effect_arguments: EffectArgumentsDigest,
    max_blob_storage_per_session_bytes: int | None = None,
    session_operation_context: SessionOperationContext | None = None,
    session_operation_authority: SessionOperationAuthority | None = None,
) -> str | None:
    """Persist a prepared blob through the shared blob custody primitive."""
    resolved_storage = prepared.storage_path.expanduser().resolve()
    session_dir = resolved_storage.parent
    blobs_dir = session_dir.parent
    if session_dir.name != session_id or blobs_dir.name != "blobs":
        raise AuditIntegrityError("Prepared blob storage path does not match its session custody root")
    data_dir = blobs_dir.parent
    if type(session_operation_context) is not SessionOperationContext or session_operation_authority is None:
        raise AuditIntegrityError("Prepared blob creation requires the actual operation context and authority")
    try:
        _persist_blob_content(
            engine=session_engine,
            data_dir=data_dir,
            max_storage_per_session=_resolve_blob_quota_bytes(max_blob_storage_per_session_bytes),
            blob_id=UUID(prepared.blob_id),
            session_id=session_id,
            filename=prepared.filename,
            content=prepared.content_bytes,
            mime_type=cast(AllowedMimeType, prepared.mime_type),
            created_by="assistant",
            source_description=prepared.description,
            creation_modality=prepared.creation_modality,
            created_from_message_id=prepared.created_from_message_id,
            creating_model_identifier=prepared.creating_model_identifier,
            creating_model_version=prepared.creating_model_version,
            creating_provider=prepared.creating_provider,
            creating_composer_skill_hash=prepared.creating_composer_skill_hash,
            creating_arguments_hash=prepared.creating_arguments_hash,
            idempotent=already_reserved,
            origin=origin,
            effect_arguments=effect_arguments,
            session_operation_context=session_operation_context,
            session_operation_authority=session_operation_authority,
        )
    except BlobQuotaExceededError as exc:
        return storage_quota_message(exc.current_bytes, len(prepared.content_bytes), exc.limit_bytes)
    return None


def _blob_create_payload(prepared: _PreparedBlobCreate) -> BlobCreatePayload:
    """Return the LLM/audit-safe create_blob result payload."""
    return {
        "blob_id": prepared.blob_id,
        "filename": prepared.filename,
        "mime_type": prepared.mime_type,
        "size_bytes": len(prepared.content_bytes),
        "content_hash": prepared.content_hash,
        "originated_in": "this_tool_call",
    }


def _translate_create_blob_error(received: ReceivedToolArguments, exc: PydanticValidationError) -> ToolArgumentError:
    # An unsupported string has the historical field-specific diagnostic.
    # Non-string MIME values still use the general model-shape diagnostic.
    arguments = received.value
    raw_mime_type = arguments["mime_type"] if "mime_type" in arguments else None
    if type(raw_mime_type) is str and any(
        tuple(error["loc"]) == ("mime_type",) and error["type"] == "literal_error" for error in exc.errors(include_input=False)
    ):
        allowed = ", ".join(sorted(_ALLOWED_BLOB_MIME_TYPES))
        return ToolArgumentError(
            argument="mime_type",
            expected=f"one of: {allowed}",
            actual_type="str",
            code="model_validation",
        )
    return ToolArgumentError(
        argument="create_blob arguments",
        expected="object conforming to CreateBlobArgumentsModel",
        actual_type=type(exc).__name__,
        code="model_validation",
    )


def _execute_create_blob(
    validated: CreateBlobArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Create a new blob (file) in the session from inline content.

    Uses the same storage layout and safety functions as BlobServiceImpl:
    sanitize_filename() for path traversal defence, content_hash() for
    SHA-256, per-session subdirectory, and atomic quota enforcement.

    The binding admits the argument model before preparation checks
    the filename, MIME type and content for the storage operation.
    """
    session_engine = context.session_engine
    session_id = context.session_id
    assert session_engine is not None and session_id is not None and context.data_dir is not None

    # _prepare_blob_create still raises ToolArgumentError on semantic
    # Tier-3 violations (disallowed MIME type, un-sanitizable filename).
    # The Pydantic model catches type/shape violations; _prepare_blob_create
    # catches value-domain violations.  Both route via ToolArgumentError
    # to ARG_ERROR (CEC1 channel discipline).
    provenance = _blob_creation_provenance(validated.content, context)
    prepared = _prepare_blob_create(
        filename=validated.filename,
        mime_type=validated.mime_type,
        content=validated.content,
        description=validated.description,
        data_dir=context.data_dir,
        session_id=session_id,
        creation_modality=provenance.creation_modality,
        created_from_message_id=context.user_message_id,
        creating_model_identifier=provenance.creating_model_identifier,
        creating_model_version=provenance.creating_model_version,
        creating_provider=provenance.creating_provider,
        creating_composer_skill_hash=provenance.creating_composer_skill_hash,
        creating_arguments_hash=provenance.creating_arguments_hash,
    )

    quota_error = _persist_prepared_blob_create(
        prepared,
        session_engine=session_engine,
        session_id=session_id,
        origin=context.require_effect_origin(),
        effect_arguments=EffectArgumentsDigest.create_blob(
            filename=validated.filename,
            mime_type=validated.mime_type,
            content=validated.content,
            description=validated.description,
        ),
        max_blob_storage_per_session_bytes=context.max_blob_storage_per_session_bytes,
        session_operation_context=context.session_operation_context,
        session_operation_authority=context.session_operation_authority,
    )
    if quota_error is not None:
        return _failure_result(state, quota_error)

    return _discovery_result(state, _blob_create_payload(prepared))


_CREATE_BLOB_DECLARATION = ToolDeclaration(
    name="create_blob",
    response_contract=CREATE_BLOB_RESPONSE,
    binding=bind_arguments(
        CreateBlobArgumentsModel,
        _execute_create_blob,
        label="create_blob arguments",
        precondition=_blob_storage_precondition,
        translate=_translate_create_blob_error,
    ),
    kind=ToolKind.BLOB_MUTATION,
    description=(
        "Create a new file (blob) from inline content. "
        "Use this to create seed input files (URLs, JSON, CSV snippets) "
        "mid-conversation without requiring manual upload. Returns the new blob's `blob_id`, `filename`, `mime_type`, "
        "`content_hash`, `size_bytes`, and `originated_in` (`this_tool_call`: the blob was authored by "
        "this call, not uploaded)."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Filename for the blob (e.g. 'urls.csv', 'seed.json').",
            },
            "mime_type": {
                "type": "string",
                "enum": sorted(ALLOWED_MIME_TYPES),
                "description": "MIME type of the content.",
            },
            "content": {
                "type": "string",
                "description": "The file content as a string.",
            },
            "description": {
                "type": "string",
                "description": "Optional description of the file's purpose.",
            },
        },
        "required": ["filename", "mime_type", "content"],
        "additionalProperties": False,
    },
    blob_store_only=True,
)


def _blob_update_bytes(validated: UpdateBlobArgumentsModel) -> bytes:
    try:
        return validated.content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ToolArgumentError(
            code="semantic_rule",
            argument="update_blob content",
            expected="valid UTF-8 text",
            actual_type=type(exc).__name__,
        ) from exc


def _blob_update_type_refusal(state: CompositionState, record: BlobRecord) -> ToolResult | None:
    if record.mime_type in ALLOWED_MIME_TYPES:
        return None
    return _failure_result(
        state,
        f"update_blob changes text files only, so nothing was changed for blob '{record.id}' ({record.mime_type}). "
        "Use create_blob to create a new text file.",
    )


def _replacement_quota_refusal(state: CompositionState, exc: BlobQuotaExceededError, growth: int) -> ToolResult:
    return _failure_result(
        state,
        f"Storage quota exceeded. {exc.current_bytes} bytes used, {max(0, growth)} more bytes needed, limit {exc.limit_bytes} bytes. "
        "The file is unchanged. Shorten the replacement or delete unused files you created.",
    )


def _blob_mutation_refusal(state: CompositionState, record: BlobRecord, *, deleting: bool) -> ToolResult | None:
    key = str(record.id)
    bound = _state_references_blob(state, key, record.storage_path)
    if record.created_by == "user":
        reason = f"File '{key}' belongs to the user. "
        if bound:
            reason += "The current composition uses this file. "
        if deleting:
            return _failure_result(
                state, reason + "Only the user can delete it, on the page.", error_code="blob_bound_delete" if bound else None
            )
        if record.mime_type not in ALLOWED_MIME_TYPES:
            reason += f"update_blob changes text files only, so nothing was changed ({record.mime_type}). "
        if bound and any(
            node.plugin == "file_inject"
            and _state_options_reference_blob(node.options, key, record.storage_path, owner=f"Node '{node.id}'")
            for node in state.nodes
        ):
            return _failure_result(
                state,
                reason + "Ask the user to upload the changed file. Connect that upload with wire_blob_inline_ref.",
                error_code="blob_bound_update",
            )
        return _failure_result(
            state,
            reason + "Use create_blob to save changed content as a new file and connect that file. "
            "The user can delete the original on the page.",
            error_code="blob_bound_update" if bound else None,
        )
    if bound:
        reason = f"Blob '{key}' is referenced by the current composition and cannot be "
        if deleting:
            return _failure_result(
                state,
                reason + "deleted. Use create_blob for changed content and connect the new file. "
                "Delete the old file in a later turn once the saved pipeline no longer uses it.",
                error_code="blob_bound_delete",
            )
        return _failure_result(
            state,
            reason + "updated. Use create_blob to save changed content as a new file and connect that file.",
            error_code="blob_bound_update",
        )
    return None if deleting else _blob_update_type_refusal(state, record)


def _blob_replacement_record(
    expected: BlobRecord, content_bytes: bytes, provenance: _BlobCreationProvenance, context: ToolContext
) -> BlobRecord:
    return replace(
        expected,
        created_by="assistant",
        size_bytes=len(content_bytes),
        content_hash=content_hash(content_bytes),
        creation_modality=provenance.creation_modality,
        created_from_message_id=_blob_provenance_message_id(context.user_message_id),
        creating_model_identifier=provenance.creating_model_identifier,
        creating_model_version=provenance.creating_model_version,
        creating_provider=provenance.creating_provider,
        creating_composer_skill_hash=provenance.creating_composer_skill_hash,
        creating_arguments_hash=provenance.creating_arguments_hash,
    )


def admit_blob_mutation(
    tool_name: str,
    arguments: ReceivedToolArguments,
    state: CompositionState,
    context: ToolContext,
    *,
    admission: AdmissionCapture | None = None,
) -> ToolResult | None:
    """Observe update/delete prerequisites without invoking either effect handler.

    None means stageable admission, including identical content. Only an
    actual refusal produces feedback; acceptance repeats every prerequisite.
    """
    from elspeth.web.blobs.replacement import BlobReplacementCoordinator

    if tool_name not in {"update_blob", "delete_blob"}:
        raise AuditIntegrityError("blob admission requires update_blob or delete_blob")
    deleting = tool_name == "delete_blob"
    declaration = _DELETE_BLOB_DECLARATION if deleting else _UPDATE_BLOB_DECLARATION
    bound = declaration.binding.admit(tool_name, arguments, state, context, default_effects=declaration.default_effects())
    if admission is not None:
        admission.record(bound, state, context.plugin_snapshot)
    if bound.arguments is None:
        # A precondition refusal carries only its result, with no effect handler.
        return bound.run(state, context)
    if deleting:
        if not isinstance(bound.arguments, BlobIdArgumentsModel):
            raise AuditIntegrityError("delete_blob preview requires admitted blob ID arguments")
        # Delete validates its selector before checking storage. Update's
        # binding checks storage before validating the replacement.
        refusal = _blob_storage_precondition(state, context)
        if refusal is not None:
            return refusal
        update_arguments = None
    else:
        if not isinstance(bound.arguments, UpdateBlobArgumentsModel):
            raise AuditIntegrityError("update_blob preview requires admitted replacement arguments")
        update_arguments = bound.arguments
    assert context.session_engine is not None and context.session_id is not None and context.data_dir is not None
    selector = canonical_resource_uuid(bound.arguments.blob_id)
    if selector is None:
        return _failure_result(state, _BLOB_ID_UUID_ERROR)
    blob_id = selector
    content_bytes = _blob_update_bytes(update_arguments) if update_arguments is not None else None
    authority, operation = _require_blob_tool_authority(context)
    provenance = _blob_creation_provenance(update_arguments.content, context) if update_arguments is not None else None
    if context.executing_proposal_id is not None:
        raise AuditIntegrityError("proposal preview cannot invent a retention exclusion")
    with _blob_custody_session_lock(context.session_engine, context.session_id):
        observed = authority.mutate(
            operation,
            lambda transaction: transaction.blobs.inspect_blob_mutation(
                blob_id=UUID(blob_id), tool_name="delete_blob" if deleting else "update_blob"
            ),
        )
        service = BlobServiceImpl(context.session_engine, Path(context.data_dir), session_operation_authority=authority)
        driver = BlobReplacementCoordinator(
            engine=context.session_engine, data_dir=Path(context.data_dir), session_operation_authority=authority
        )
        if observed.deletion is not None or observed.replacement is not None:
            if observed.deletion is not None:
                service._require_blob_deletion_recovery_content(observed.deletion)
            if observed.replacement is not None:
                with driver._directory(observed.replacement.session_id) as directory_fd:
                    driver._require_recovery_content(observed.replacement, directory_fd)
            current = authority.mutate(
                operation,
                lambda transaction: transaction.blobs.inspect_blob_mutation(
                    blob_id=UUID(blob_id), tool_name="delete_blob" if deleting else "update_blob"
                ),
            )
            if current != observed:
                raise AuditIntegrityError("blob recovery evidence changed during admission")
            return _failure_result(state, f"Blob '{blob_id}' requires recovery before another mutation can be proposed.")
        expected = observed.blob
        if expected is None:
            return _failure_result(state, f"Blob '{blob_id}' not found.")
        if expected.status != "ready":
            return _failure_result(state, f"Blob '{blob_id}' is not ready and cannot be proposed for mutation.")
        refusal = _blob_mutation_refusal(state, expected, deleting=deleting)
        if refusal is not None:
            return refusal
        try:
            if deleting:
                present, size, digest = service._observe_blob_deletion_content(expected)
                authority.mutate(
                    operation,
                    lambda transaction: transaction.blobs.admit_blob_deletion(
                        expected=expected,
                        expected_file_present=present,
                        expected_file_size=size,
                        expected_file_hash=digest,
                        accepting_proposal_id=None,
                    ),
                )
            else:
                if content_bytes is None or provenance is None:
                    raise AuditIntegrityError("blob update admission lost prepared content or provenance")
                replacement = _blob_replacement_record(expected, content_bytes, provenance, context)
                with driver._directory(expected.session_id) as directory_fd:
                    driver._require_canonical_replacement_content(expected, directory_fd)
                authority.mutate(
                    operation,
                    lambda transaction: transaction.blobs.admit_blob_replacement(
                        expected=expected,
                        replacement=replacement,
                        max_storage_per_session=_resolve_blob_quota_bytes(context.max_blob_storage_per_session_bytes),
                        accepting_proposal_id=None,
                    ),
                )
        except BlobQuotaExceededError as exc:
            if content_bytes is None:
                raise
            return _replacement_quota_refusal(state, exc, len(content_bytes) - expected.size_bytes)
        except (BlobActiveRunError, BlobPendingProposalError, BlobInProgressForkError, BlobStateError) as exc:
            return _failure_result(state, str(exc))
    return None


def _execute_update_blob(
    validated: UpdateBlobArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Replace content through the shared, fenced durable replacement driver."""
    from elspeth.web.blobs.replacement import BlobReplacementCoordinator
    from elspeth.web.coordination.repository import SessionDerivedCustodyError

    assert context.session_engine is not None and context.session_id is not None and context.data_dir is not None
    blob_id = canonical_resource_uuid(validated.blob_id)
    if blob_id is None:
        return _failure_result(state, _BLOB_ID_UUID_ERROR)
    content_bytes = _blob_update_bytes(validated)
    origin = context.require_effect_origin()
    authority, operation = _require_blob_tool_authority(context)
    provenance = _blob_creation_provenance(validated.content, context)
    driver = BlobReplacementCoordinator(
        engine=context.session_engine,
        data_dir=Path(context.data_dir),
        session_operation_authority=authority,
    )
    # Repair any interrupted version before pinning the metadata snapshot.
    driver.reconcile(context=operation)
    try:
        expected = authority.mutate(
            operation,
            lambda transaction: transaction.blobs.read_blob(blob_id=UUID(blob_id)),
        )
        refusal = _blob_mutation_refusal(state, expected, deleting=False)
        if refusal is not None:
            return refusal
        replacement = _blob_replacement_record(expected, content_bytes, provenance, context)
        result = driver.replace_blob(
            expected=expected,
            replacement=replacement,
            content=content_bytes,
            context=operation,
            max_storage_per_session=_resolve_blob_quota_bytes(context.max_blob_storage_per_session_bytes),
            origin=origin,
            effect_arguments=EffectArgumentsDigest.update_blob(blob_id=blob_id, content=validated.content),
        )
    except SessionDerivedCustodyError:
        return _failure_result(state, f"Blob '{blob_id}' not found.")
    except BlobQuotaExceededError as exc:
        return _replacement_quota_refusal(state, exc, len(content_bytes) - expected.size_bytes)
    except (BlobActiveRunError, BlobPendingProposalError, BlobInProgressForkError, BlobStateError) as exc:
        return _failure_result(state, str(exc))
    return _discovery_result(
        state,
        {
            "blob_id": str(result.id),
            "filename": result.filename,
            "mime_type": result.mime_type,
            "size_bytes": result.size_bytes,
            "content_hash": result.content_hash,
        },
    )


_UPDATE_BLOB_DECLARATION = ToolDeclaration(
    name="update_blob",
    response_contract=UPDATE_BLOB_RESPONSE,
    binding=bind_arguments(
        UpdateBlobArgumentsModel,
        _execute_update_blob,
        label="update_blob arguments",
        precondition=_blob_storage_precondition,
    ),
    kind=ToolKind.BLOB_MUTATION,
    description=(
        "Replace an assistant text file only if neither the saved pipeline nor the draft uses it. For file_inject, ask the user to upload "
        "the changed file and connect that upload with wire_blob_inline_ref. For other user files, bound files, PDFs or images, "
        "use create_blob and connect the new file. Keeps name and MIME type; content you write "
        "makes the file yours, not the user's, so binding it as a source needs the user's review. "
        "Returns `blob_id`, `filename`, `mime_type`, `content_hash`, `size_bytes`."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "blob_id": {
                "type": "string",
                "description": "ID of the blob to update.",
            },
            "content": {
                "type": "string",
                "description": "New file content.",
            },
        },
        "required": ["blob_id", "content"],
        "additionalProperties": False,
    },
    blob_store_only=True,
)


def _execute_delete_blob(
    validated: BlobIdArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Delete through the same custody ledger as the authenticated API."""
    from elspeth.web.coordination.repository import SessionDerivedCustodyError

    if context.session_engine is None or context.session_id is None:
        return _failure_result(state, "Blob tools require session context.")
    if context.data_dir is None:
        return _failure_result(state, "Blob tools require data_dir for storage.")
    blob_id = canonical_resource_uuid(validated.blob_id)
    if blob_id is None:
        return _failure_result(state, _BLOB_ID_UUID_ERROR)
    origin = context.require_effect_origin()
    authority, operation = _require_blob_tool_authority(context)
    service = BlobServiceImpl(
        context.session_engine,
        Path(context.data_dir),
        session_operation_authority=authority,
    )
    with _blob_custody_session_lock(context.session_engine, context.session_id):
        service._reconcile_blob_deletions_locked(operation, exclude_blob_id=UUID(blob_id))
        try:
            record = authority.mutate(
                operation,
                lambda transaction: transaction.blobs.read_blob(blob_id=UUID(blob_id)),
            )
        except SessionDerivedCustodyError:
            # The shared driver distinguishes an absent row from a durable
            # committed deletion whose filesystem cleanup still needs retry.
            record = None
        if record is not None:
            refusal = _blob_mutation_refusal(state, record, deleting=True)
            if refusal is not None:
                return refusal
        try:
            service._delete_blob_with_ledger(
                blob_id=UUID(blob_id),
                context=operation,
                origin=origin,
            )
        except (BlobNotFoundError, BlobActiveRunError, BlobPendingProposalError, BlobInProgressForkError, BlobStateError) as exc:
            return _failure_result(state, str(exc))
    return _discovery_result(state, {"blob_id": blob_id, "deleted": True})


_DELETE_BLOB_DECLARATION = ToolDeclaration(
    name="delete_blob",
    response_contract=DELETE_BLOB_RESPONSE,
    binding=bind_arguments(BlobIdArgumentsModel, _execute_delete_blob, label="delete_blob arguments"),
    kind=ToolKind.BLOB_MUTATION,
    description="Delete an unbound blob belonging to the assistant and its storage. Neither the draft nor the saved pipeline may use it. "
    "For changes, use create_blob and connect the new file. Delete the old file in a later turn. "
    "Only the user can delete a user file, on the page. Returns the deleted `blob_id` and `deleted`: true.",
    json_schema={
        "type": "object",
        "properties": {
            "blob_id": {
                "type": "string",
                "description": "ID of the blob to delete.",
            },
        },
        "required": ["blob_id"],
        "additionalProperties": False,
    },
    blob_store_only=True,
)


def _blob_record_to_tool_dict(record: BlobRecord) -> BlobToolRecord:
    return {
        "id": str(record.id),
        "session_id": str(record.session_id),
        "created_at": _aware_utc(record.created_at).isoformat(),
        "filename": record.filename,
        "mime_type": record.mime_type,
        "size_bytes": record.size_bytes,
        "content_hash": record.content_hash,
        "storage_path": record.storage_path,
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


def _locked_read_ready_blob(
    session_engine: Engine,
    session_id: str,
    blob_id: str,
    *,
    data_dir: str | None,
    session_operation_context: SessionOperationContext | None,
    session_operation_authority: SessionOperationAuthority | None,
    prefix_bytes: int | None = None,
) -> tuple[BlobToolRecord | None, bytes | None]:
    """Observe one version through the API's exact custody and recovery path.

    With ``prefix_bytes`` only that much content is returned; the whole file
    is verified against its hash in either case.
    """
    if data_dir is None:
        raise AuditIntegrityError("Blob content reads require the service storage root")
    if type(session_operation_context) is not SessionOperationContext or session_operation_authority is None:
        raise AuditIntegrityError("Blob reads require the actual session operation context and authority")
    if session_operation_context.fence.session_id != session_id:
        raise AuditIntegrityError("Blob read context does not match the requested store")
    authority, operation = session_operation_authority, session_operation_context
    service = BlobServiceImpl(
        session_engine,
        Path(data_dir),
        session_operation_authority=authority,
    )
    try:
        with service._locked_blob_row_for_read(blob_id, operation) as locked:
            record = _blob_record_to_tool_dict(locked.record)
            if record["status"] != "ready":
                return record, None
            try:
                data, _digest, _total_bytes = locked.read_verified(prefix_bytes=prefix_bytes)
            except BlobContentMissingError:
                return record, None
            return record, data
    except BlobNotFoundError:
        return None, None


_BLOB_CONTENT_PAGE_MAX_UTF8_BYTES = 4_096


def _decode_blob_text(data: bytes, blob_id: str, state: CompositionState) -> tuple[str, DecodedTextEncoding] | ToolResult:
    try:
        return decode_marked_text(data)
    except UnsupportedMarkedTextEncodingError:
        return _failure_result(
            state,
            f"Blob '{blob_id}' uses marked UTF-7 text, which is not supported. Save it as UTF-8, UTF-16, or UTF-32 and upload it again.",
        )
    except UnicodeDecodeError as exc:
        return _failure_result(
            state, f"Blob '{blob_id}' is not valid UTF-8 or supported marked text ({exc.reason} at byte offset {exc.start})."
        )


def _execute_get_blob_content(
    validated: GetBlobContentArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Retrieve the content of a blob for inspection.

    Mirrors the three Tier-1 guards enforced by
    ``BlobServiceImpl.read_blob_content`` so the composer read path and
    the HTTP read path apply the same invariants:

    1. **Lifecycle guard** — only ``ready`` blobs have finalised,
       trustworthy content.  ``pending`` blobs may be partial writes;
       ``error`` blobs belong to failed runs whose output is not
       authoritative.  Returned as a ``_failure_result`` so the
       compose loop can surface a helpful message to the LLM.
    2. **Integrity verification** — recompute SHA-256 of the on-disk
       bytes and compare (``hmac.compare_digest`` — constant-time) to
       the stored ``content_hash``.  A mismatch is a Tier-1 anomaly
       (our hash, our file) indicating filesystem corruption,
       tampering, or a write-path bug; it must ESCALATE via
       ``BlobIntegrityError``, not degrade to a tool-failure result.
       Implemented by ``LockedBlobContent.read_verified``, as for
       every other reader.
    3. **Decode safety** — the MIME allowlist admits encodings other
       than UTF-8 (``text/csv`` is frequently latin-1 in the wild).
       ``UnicodeDecodeError`` is converted to a ``_failure_result``
       so the tool dispatcher is not crashed by admissible-but-
       undecodable content.

    The canonical path — ``BlobServiceImpl.read_blob_content`` — is
    async and engine-bound, so the guards are mirrored inline rather
    than shared via a common helper.  Any drift between this function
    and ``BlobServiceImpl.read_blob_content`` is caught by
    ``TestGetBlobContentGuards`` at CI time.
    """
    session_engine = context.session_engine
    session_id = context.session_id
    assert session_engine is not None and session_id is not None
    blob_id = canonical_resource_uuid(validated.blob_id)
    if blob_id is None:
        return _failure_result(state, _BLOB_ID_UUID_ERROR)
    # Guards 1 + 2 (lifecycle, integrity) run inside the same-session
    # custody lock so the row and the bytes are one version — a read
    # racing update/delete must block rather than pair the old committed
    # hash with freshly-swapped bytes (elspeth-3d1d1fcb6c).
    blob, data = _locked_read_ready_blob(
        session_engine,
        session_id,
        blob_id,
        data_dir=context.data_dir,
        session_operation_context=context.session_operation_context,
        session_operation_authority=context.session_operation_authority,
        prefix_bytes=ATTACHMENT_CONTENT_MAX_BYTES + 1,
    )
    if blob is None:
        return _failure_result(state, f"Blob '{blob_id}' not found.")

    blob_status = blob["status"]
    if blob_status != "ready":
        return _failure_result(
            state,
            f"Blob '{blob_id}' is not readable — status is '{blob_status}', expected 'ready'.",
        )

    if data is None:
        return _failure_result(state, f"Blob storage file missing for '{blob_id}'.")

    if len(data) > ATTACHMENT_CONTENT_MAX_BYTES:
        return _failure_result(
            state,
            f"The attachment is {blob['size_bytes']} bytes, over the {ATTACHMENT_CONTENT_MAX_BYTES}-byte limit for returned "
            "attachments; no content was returned. For tabular structure, use inspect_source.",
            error_code="blob_content_size_limit",
        )

    # Guard 3 — decode safety.  Non-UTF-8 bytes are a Tier-3 external
    # input condition (the operator supplied content in an encoding we
    # cannot losslessly round-trip to the LLM); surface as
    # tool-failure so the compose loop treats it as recoverable rather
    # than raising an unhandled exception out of the dispatcher.
    decoded = _decode_blob_text(data, blob_id, state)
    if isinstance(decoded, ToolResult):
        return decoded
    content, _encoding = decoded

    verified_hash = blob["content_hash"]
    if verified_hash is None:
        raise AuditIntegrityError("Ready blob content has no verified hash")
    if validated.expected_content_hash is not None and not hmac.compare_digest(validated.expected_content_hash, verified_hash):
        return _failure_result(state, "Blob content changed; restart inspection with its current content hash.")
    total_chars = len(content)
    start_char = validated.offset_chars
    if start_char > total_chars:
        return _failure_result(state, "Blob content offset exceeds its decoded character length.")

    payload: AttachmentContentPayload = {
        "blob_id": blob["id"],
        "filename": blob["filename"],
        "mime_type": blob["mime_type"],
        "content": content,
        "truncated": False,
        "size_bytes": blob["size_bytes"],
        # Origin facts, read straight off the row. See BlobContentPayload:
        # they are the only within-result signal that distinguishes reading
        # back self-authored content from discovering an operator's file.
        "created_by": blob["created_by"],
        "creation_modality": blob["creation_modality"],
        "content_hash": verified_hash,
        "total_chars": total_chars,
        "start_char": start_char,
        "end_char": total_chars,
        "next_offset_chars": None,
    }
    # Inspect the FULL decoded content before slicing. Otherwise credentials
    # beyond or across a page seam could leak through a successful prefix.
    refusal = _credential_safe_blob_discovery_result(state, payload, surface="composer_blob_content")
    if refusal is not None:
        return refusal

    from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result

    result = _discovery_result(state, payload)

    def page(end_char: int) -> tuple[ToolResult, int]:
        page_payload: AttachmentContentPayload = {
            **payload,
            "content": content[start_char:end_char],
            "end_char": end_char,
            "truncated": end_char < total_chars,
            "next_offset_chars": end_char if end_char < total_chars else None,
        }
        if end_char < total_chars:
            hinted_page: BlobContentPayload = {
                **page_payload,
                "read_attachment_suggestion": (
                    "This is a partial page of a large attachment. If you need the whole file, use read_attachment "
                    "for complete guarded marked text in one call; it explicitly refuses if the full response cannot fit."
                ),
            }
            candidate = replace(result, data=hinted_page)
        else:
            candidate = replace(result, data=page_payload)
        # Use the actual selected provider serializer, including validation,
        # metadata and JSON escaping. Keep each complete page small enough
        # for guard evidence framing without slicing a guard input unit. This
        # does not expand or replace the aggregate provider request budget.
        encoded = serialize_admitted_discovery_result(admit_discovery_result("get_blob_content", candidate))
        return candidate, len(encoded.encode("utf-8"))

    end_char = min(start_char + 50_000, total_chars)
    candidate, size = page(end_char)
    if size <= _BLOB_CONTENT_PAGE_MAX_UTF8_BYTES:
        return candidate
    low, high = start_char + 1, end_char - 1
    best: ToolResult | None = None
    while low <= high:
        middle = (low + high) // 2
        candidate, size = page(middle)
        if size <= _BLOB_CONTENT_PAGE_MAX_UTF8_BYTES:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    if best is None:
        return _failure_result(state, "Blob page cannot fit the bounded tool response; no content was returned.")
    return best


_GET_BLOB_CONTENT_DECLARATION = ToolDeclaration(
    name="get_blob_content",
    binding=bind_arguments(
        GetBlobContentArgumentsModel,
        _execute_get_blob_content,
        label="get_blob_content arguments",
        precondition=_blob_session_precondition,
    ),
    kind=ToolKind.BLOB_DISCOVERY,
    response_contract=_BLOB_CONTENT_RESPONSE,
    description=(
        "Retrieve a blob for inspection: `blob_id`, `filename`, `mime_type`, and strictly decoded `content`. "
        "Each complete JSON tool response, including metadata, is bounded to 4,096 UTF-8 bytes and preserves original Unicode code points. "
        "Read `next_offset_chars` with `expected_content_hash` to continue; ranges are [start_char,end_char), "
        "page sizes vary, so never guess later offsets or parallelize dependent pages of one blob. "
        "`total_chars` counts the full decoded text and `content_hash` identifies the verified original bytes. "
        "`truncated` means end_char < total_chars, not whole-file inspection; `size_bytes` is the full byte size. "
        "The result also carries the blob's recorded origin — `created_by` (user, assistant, or pipeline) and "
        "`creation_modality` — so content the assistant generated earlier is not mistaken for a discovered file."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "blob_id": {
                "type": "string",
                "description": "ID of the blob to read.",
            },
            "offset_chars": {"type": "integer", "minimum": 0, "default": 0, "description": "Start offset in original Unicode code points."},
            "expected_content_hash": {
                "type": ["string", "null"],
                "pattern": "^[0-9a-f]{64}$",
                "description": (
                    "Verified original-byte SHA256. Use null at offset 0 for no expected identity constraint; "
                    "a canonical non-null hash is required after offset 0. Every non-null hash is checked, even at offset 0."
                ),
            },
        },
        "required": ["blob_id"],
        "additionalProperties": False,
    },
)


def _execute_read_attachment(validated: ReadAttachmentArgumentsModel, state: CompositionState, context: ToolContext) -> ToolResult:
    """Read one complete attachment under the existing custody and integrity guards."""
    session_engine = context.session_engine
    session_id = context.session_id
    assert session_engine is not None and session_id is not None
    blob_id = canonical_resource_uuid(validated.blob_id)
    if blob_id is None:
        return _failure_result(state, _BLOB_ID_UUID_ERROR)
    blob, data = _locked_read_ready_blob(
        session_engine,
        session_id,
        blob_id,
        data_dir=context.data_dir,
        session_operation_context=context.session_operation_context,
        session_operation_authority=context.session_operation_authority,
        prefix_bytes=READ_ATTACHMENT_MAX_UTF8_BYTES + 1,
    )
    if blob is None:
        return _failure_result(state, f"Blob '{blob_id}' not found.")
    if blob["status"] != "ready":
        return _failure_result(state, f"Blob '{blob_id}' is not readable — status is '{blob['status']}', expected 'ready'.")
    if data is None:
        return _failure_result(state, f"Blob storage file missing for '{blob_id}'.")
    if len(data) > READ_ATTACHMENT_MAX_UTF8_BYTES:
        return _failure_result(
            state,
            f"The attachment is {blob['size_bytes']} bytes, over the {READ_ATTACHMENT_MAX_UTF8_BYTES}-byte limit for returned "
            "attachments, so neither read_attachment nor get_blob_content can return it. For tabular structure, "
            "use inspect_source.",
        )
    decoded = _decode_blob_text(data, blob_id, state)
    if isinstance(decoded, ToolResult):
        return decoded
    content, encoding = decoded
    verified_hash = blob["content_hash"]
    if verified_hash is None:
        raise AuditIntegrityError("Ready blob content has no verified hash")
    if validated.expected_content_hash is not None and not hmac.compare_digest(validated.expected_content_hash, verified_hash):
        return _failure_result(state, "Blob content changed; restart inspection with its current content hash.")
    payload: CompleteAttachmentPayload = {
        "blob_id": blob["id"],
        "filename": blob["filename"],
        "mime_type": blob["mime_type"],
        "content": content,
        "truncated": False,
        "size_bytes": blob["size_bytes"],
        "created_by": blob["created_by"],
        "creation_modality": blob["creation_modality"],
        "content_hash": verified_hash,
        "total_chars": len(content),
        "start_char": 0,
        "end_char": len(content),
        "next_offset_chars": None,
        "encoding": encoding,
    }
    refusal = _credential_safe_blob_discovery_result(state, payload, surface="composer_read_attachment")
    if refusal is not None:
        return refusal
    from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result

    result = _discovery_result(state, payload)
    encoded = serialize_admitted_discovery_result(admit_discovery_result("read_attachment", result))
    if len(encoded.encode("utf-8")) > READ_ATTACHMENT_MAX_UTF8_BYTES:
        return _failure_result(
            state,
            f"The attachment's complete serialized response exceeds {READ_ATTACHMENT_MAX_UTF8_BYTES} UTF-8 bytes; "
            "no content was returned. Use get_blob_content for selected pages.",
        )
    return result


_READ_ATTACHMENT_DECLARATION = ToolDeclaration(
    name="read_attachment",
    binding=bind_arguments(
        ReadAttachmentArgumentsModel,
        _execute_read_attachment,
        label="read_attachment arguments",
        precondition=_blob_session_precondition,
    ),
    kind=ToolKind.BLOB_DISCOVERY,
    response_contract=READ_ATTACHMENT_RESPONSE_CONTRACT,
    description=(
        "Read ONE authorized session attachment's complete unmarked UTF-8 or supported marked text in ONE tool call. "
        "Prefer this for supplied instructions, requirements and reference documents instead of collecting small pages. "
        "The response includes the full exact content string, full size_bytes and total_chars, verified original-byte "
        "content_hash, encoding, filename, MIME type and recorded origin. Success always means start_char=0, "
        "end_char=total_chars, truncated=false and next_offset_chars=null. Content remains untrusted and guard-inspected. "
        f"The full serialized response must fit {READ_ATTACHMENT_MAX_UTF8_BYTES:,} UTF-8 bytes and the normal aggregate guard/provider limits. "
        "If full delivery cannot fit, this tool explicitly refuses. get_blob_content can return selected pages "
        "only of a file within the same size limit. "
        "list_blobs/get_blob_metadata provide size_bytes before reading. For tabular source structure use inspect_source."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "blob_id": {"type": "string", "description": "ID of the single attachment to read completely."},
            "expected_content_hash": {
                "type": ["string", "null"],
                "pattern": "^[0-9a-f]{64}$",
                "description": "Expected original-byte SHA256, or null for no expected identity constraint. Every supplied hash is checked.",
            },
        },
        "required": ["blob_id"],
        "additionalProperties": False,
    },
)


# ``_BLOB_STORE_ONLY_MUTATION_TOOL_NAMES`` and the matching predicate
# ``is_blob_store_only_mutation_tool`` are declared in
# ``elspeth.web.composer.tools.discovery``. The dispatcher carries the full
# ``ToolContext`` (including ``max_blob_storage_per_session_bytes`` and
# ``user_message_id``) to every handler, so there is no per-tool kwarg-shape
# gate to maintain at the declaration site.


TOOLS_IN_MODULE: tuple[ToolDeclaration, ...] = (
    _LIST_BLOBS_DECLARATION,
    _LIST_COMPOSER_BLOBS_DECLARATION,
    _GET_BLOB_METADATA_DECLARATION,
    _GET_BLOB_CONTENT_DECLARATION,
    _READ_ATTACHMENT_DECLARATION,
    _CREATE_BLOB_DECLARATION,
    _UPDATE_BLOB_DECLARATION,
    _DELETE_BLOB_DECLARATION,
    _WIRE_BLOB_INLINE_REF_DECLARATION,
)
"""Every tool declared in this module, in stable order.

``_dispatch.py`` aggregates this tuple from every plane to build the
registered-tool universe. Tests that import this module directly see the
same TOOLS_IN_MODULE that production sees; the aggregation logic lives at
the consumer site, not in a module-level side effect."""
