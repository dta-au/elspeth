"""Custody-safe materialization for canonical ``set_pipeline`` proposals.

The preliminary candidate builder is deliberately side-effect free: it may
validate ``source.inline_blob`` using prepared bytes and a provisional path,
but it cannot publish those bytes.  This module owns the narrow transition
from that acceptable draft to exact proposal arguments containing only a
deterministic ``source.blob_id``.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import Engine, select

from elspeth.contracts.blobs import (
    AllowedMimeType,
    BlobContentMissingError,
    BlobQuotaExceededError,
    BlobRecord,
    IdentityStorageQuotaExceededError,
    InlineCustodyRequest,
)
from elspeth.contracts.composer_effect_receipts import EffectArgumentsDigest, EffectOrigin
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.blobs.service import (
    BlobServiceImpl,
    _blob_custody_session_lock,
    _normalized_inline_custody_fields,
    _persist_blob_content,
    content_hash,
    inline_custody_blob_id,
    inline_custody_storage_path,
    open_blob_custody_content,
    sanitize_filename,
)
from elspeth.web.composer.authority_hashing import canonical_json_and_hash, composer_authority_hash, project_composer_authority_payload
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.inline_content import INLINE_CONTENT_MARKER
from elspeth.web.composer.received_arguments import DispatchableArguments
from elspeth.web.coordination.quota_authority import session_storage_bytes_on_connection, storage_bytes_used_on_connection
from elspeth.web.sessions.models import blobs_table
from elspeth.web.sessions.protocol import SessionOperationAuthority, SessionOperationMutationTransaction

if TYPE_CHECKING:
    from elspeth.web.composer.tools.blobs import _PreparedBlobCreate


def _detached_json(value: Any) -> Any:
    """Detach a decoded JSON tree without coercing or canonicalizing it."""
    if type(value) is dict:
        return {key: _detached_json(child) for key, child in value.items()}
    if type(value) is list:
        return [_detached_json(child) for child in value]
    return value


def inline_custody_manifest_redaction_input(arguments: Mapping[str, Any]) -> dict[str, JsonValue]:
    """Restore a schema-valid shell solely for manifest redaction.

    Dispatch auditing removes the whole untrusted ``inline_blob`` value before
    validation. The manifest still needs a structurally valid value so it can
    redact other sensitive pipeline fields; this shell contains no user bytes
    and is projected back to the whole-value marker before persistence.
    """
    restored = _detached_json(dict(arguments))
    if type(restored) is not dict:
        raise AuditIntegrityError("Pipeline custody manifest input must remain an object")

    def _restore(value: Any) -> None:
        if type(value) is dict:
            for key, child in value.items():
                if key == "inline_blob" and child == INLINE_CONTENT_MARKER:
                    value[key] = {
                        "filename": "redacted-inline-content",
                        "mime_type": "text/plain",
                        "content": INLINE_CONTENT_MARKER,
                    }
                else:
                    _restore(child)
        elif type(value) is list:
            for child in value:
                _restore(child)

    _restore(restored)
    return cast(dict[str, JsonValue], restored)


@dataclass(frozen=True, slots=True)
class PipelineCustodyPreparation:
    """Pure result produced before custody performs filesystem or DB I/O.

    ``max_storage_per_session`` is the storage ceiling the plan authorized
    this preparation under. Finalization — whether mid-plan or deferred
    into a later staging settlement — refuses to enforce any other value:
    the plan-time and settle-time quotas are plumbed from independent
    sources (planner custody config vs route settings read), and without
    this recorded ceiling nothing would trip if they diverged.
    """

    arguments: CustodySafeArguments
    authority_arguments_canonical: str
    arguments_digest: EffectArgumentsDigest
    request: InlineCustodyRequest
    blob_id: UUID
    max_storage_per_session: int
    additional_requests: tuple[InlineCustodyRequest, ...] = ()

    def __post_init__(self) -> None:
        if type(self.max_storage_per_session) is not int or self.max_storage_per_session <= 0:
            raise AuditIntegrityError("Pipeline custody max_storage_per_session must be a positive exact integer")


@dataclass(frozen=True, slots=True)
class _DraftInlineContent:
    """The inline file of a draft, as far as custody compares it with the prepared file."""

    content: str = field(repr=False)
    mime_type: str
    filename: str
    description: str | None

    @classmethod
    def parse(cls, inline_blob: Mapping[str, Any]) -> _DraftInlineContent:
        """Read the four fields of an authored ``inline_blob`` or refuse it."""
        content = inline_blob["content"] if "content" in inline_blob else None
        mime_type = inline_blob["mime_type"] if "mime_type" in inline_blob else None
        filename = inline_blob["filename"] if "filename" in inline_blob else None
        description = inline_blob["description"] if "description" in inline_blob else None
        if type(content) is not str:
            raise AuditIntegrityError("Pipeline custody inline content must be a string")
        if type(mime_type) is not str:
            raise AuditIntegrityError("Pipeline custody inline MIME type must be a string")
        if type(filename) is not str:
            raise AuditIntegrityError("Pipeline custody inline filename must be a string")
        if description is not None and type(description) is not str:
            raise AuditIntegrityError("Pipeline custody inline description must be a string or null")
        return cls(content, mime_type, filename, description)


def _validate_prepared_inline_blob(inline: _DraftInlineContent, prepared: _PreparedBlobCreate) -> None:
    """Fail closed unless candidate bytes exactly match removed arguments."""
    try:
        inline_bytes = inline.content.encode("utf-8")
        inline_safe_filename = sanitize_filename(inline.filename)
    except (UnicodeEncodeError, ValueError) as exc:
        raise AuditIntegrityError("Pipeline custody inline candidate metadata is invalid") from exc

    prepared_hash = content_hash(prepared.content_bytes)
    if type(prepared.content_hash) is not str or not hmac.compare_digest(prepared.content_hash, prepared_hash):
        raise AuditIntegrityError("Pipeline custody prepared content hash does not match prepared bytes")
    if not hmac.compare_digest(inline_bytes, prepared.content_bytes):
        raise AuditIntegrityError("Pipeline custody prepared bytes do not match inline arguments")
    if inline.mime_type != prepared.mime_type:
        raise AuditIntegrityError("Pipeline custody prepared MIME type does not match inline arguments")
    if inline_safe_filename != prepared.filename:
        raise AuditIntegrityError("Pipeline custody prepared filename does not match inline arguments")
    if inline.description != prepared.description:
        raise AuditIntegrityError("Pipeline custody prepared description does not match inline arguments")


def prompt_call_arguments_hash(arguments: Mapping[str, JsonValue], prepared_source: _PreparedBlobCreate | None) -> str:
    """Hash original call arguments with a stable stand-in for source bytes.

    Direct source creation assigns a fresh ID on each call. Prompt provenance
    therefore uses the source's declared file metadata and content hash.
    """
    skeleton = _detached_json(dict(arguments))
    if prepared_source is not None:
        source = skeleton.get("source")
        if type(source) is not dict:
            raise AuditIntegrityError("Pipeline custody requires canonical source arguments")
        inline_blob = source.get("inline_blob")
        if type(inline_blob) is not dict:
            raise AuditIntegrityError("Pipeline custody requires canonical source.inline_blob arguments")
        _validate_prepared_inline_blob(_DraftInlineContent.parse(inline_blob), prepared_source)
        # Preserve every declared field of the original call. Only the source
        # bytes are replaced; source creation itself keeps its own identity.
        del inline_blob["content"]
        inline_blob["content_hash"] = prepared_source.content_hash
    return composer_authority_hash(skeleton)


def _inline_request(session_uuid: UUID, item: _PreparedBlobCreate) -> InlineCustodyRequest:
    if type(item.description) not in {str, type(None)}:
        raise AuditIntegrityError("Prepared inline custody description must be str or None")
    return InlineCustodyRequest(
        session_id=session_uuid,
        filename=item.filename,
        content=item.content_bytes,
        mime_type=cast(AllowedMimeType, item.mime_type),
        source_description=item.description,
        creation_modality=item.creation_modality,
        created_from_message_id=item.created_from_message_id or "",
        creating_model_identifier=item.creating_model_identifier,
        creating_model_version=item.creating_model_version,
        creating_provider=item.creating_provider,
        creating_composer_skill_hash=item.creating_composer_skill_hash,
        creating_arguments_hash=item.creating_arguments_hash,
    )


def prepare_pipeline_custody(
    arguments: DispatchableArguments,
    prepared: _PreparedBlobCreate | None,
    *,
    session_id: str,
    max_storage_per_session: int,
    prompt_blobs: tuple[tuple[str, _PreparedBlobCreate], ...] = (),
    prompt_arguments_hash: str | None = None,
) -> PipelineCustodyPreparation:
    """Replace inline source and prompt content with deterministic blob ids.

    ``creating_arguments_hash`` is intentionally excluded from the UUID5
    identity.  The safe arguments must contain the UUID before their hash can
    be computed, so the request is first used only to derive that UUID and is
    then rebound to the hash of the final, custody-safe arguments.

    ``max_storage_per_session`` is stamped onto the preparation as the
    ceiling this plan authorized; finalization refuses any other value.
    """
    try:
        session_uuid = UUID(session_id)
    except (TypeError, ValueError) as exc:
        raise AuditIntegrityError("Pipeline custody session_id must be a canonical UUID string") from exc
    if str(session_uuid) != session_id:
        raise AuditIntegrityError("Pipeline custody session_id must be a canonical UUID string")

    safe_arguments = arguments.to_wire()
    if prepared is None and not prompt_blobs:
        raise AuditIntegrityError("Pipeline custody requires at least one prepared file")

    requests: list[InlineCustodyRequest] = []
    prompt_markers: list[dict[str, str]] = []
    if prepared is not None:
        source = safe_arguments["source"] if "source" in safe_arguments else None
        if type(source) is not dict:
            raise AuditIntegrityError("Pipeline custody requires canonical set_pipeline source arguments")
        inline_blob = source["inline_blob"] if "inline_blob" in source else None
        if type(inline_blob) is not dict:
            raise AuditIntegrityError("Pipeline custody requires canonical source.inline_blob arguments")
        _validate_prepared_inline_blob(_DraftInlineContent.parse(inline_blob), prepared)
        if "blob_id" in source and source["blob_id"] is not None:
            raise AuditIntegrityError("Pipeline custody refuses source arguments containing both blob_id and inline_blob")
        options = source["options"] if "options" in source else None
        if options is not None and type(options) is not dict:
            raise AuditIntegrityError("Pipeline custody requires canonical source.options arguments")
        if type(options) is dict and "blob_ref" in options:
            raise AuditIntegrityError("Pipeline custody refuses caller-authored source.options.blob_ref")
        source_request = _inline_request(session_uuid, prepared)
        requests.append(source_request)
        del source["inline_blob"]
        source["blob_id"] = str(inline_custody_blob_id(source_request))

    for path, item in prompt_blobs:
        prefix, separator, option_path = path.partition(".options.")
        if separator == "" or not prefix.startswith("node:"):
            raise AuditIntegrityError("Pipeline custody prompt path is invalid")
        node_id = prefix.removeprefix("node:")
        nodes = safe_arguments.get("nodes")
        if type(nodes) is not list:
            raise AuditIntegrityError("Pipeline custody requires node arguments")
        matches = [node for node in nodes if type(node) is dict and node.get("id") == node_id]
        if len(matches) != 1:
            raise AuditIntegrityError("Pipeline custody prompt node is ambiguous")
        options = matches[0].get("options")
        if type(options) is not dict:
            raise AuditIntegrityError("Pipeline custody prompt options are invalid")
        keys = option_path.split(".")
        container = options
        if len(keys) == 3 and keys[0] == "queries" and keys[2] == "template":
            queries = options.get("queries")
            if type(queries) is list:
                matches_query = [q for index, q in enumerate(queries) if type(q) is dict and (q.get("name") or str(index)) == keys[1]]
                if len(matches_query) != 1:
                    raise AuditIntegrityError("Pipeline custody prompt query is ambiguous")
                container = matches_query[0]
            elif type(queries) is dict and type(queries.get(keys[1])) is dict:
                container = queries[keys[1]]
            else:
                raise AuditIntegrityError("Pipeline custody prompt query is missing")
        elif len(keys) != 1 or keys[0] not in {"prompt_template", "system_prompt"}:
            raise AuditIntegrityError("Pipeline custody prompt field is invalid")
        member = container.get(keys[-1])
        if type(member) is not dict or type(member.get("inline_blob")) is not dict:
            raise AuditIntegrityError("Pipeline custody prompt inline_blob is missing")
        _validate_prepared_inline_blob(_DraftInlineContent.parse(member["inline_blob"]), item)
        prompt_request = _inline_request(session_uuid, item)
        requests.append(prompt_request)
        marker = {
            "blob_ref": str(inline_custody_blob_id(prompt_request)),
            "mode": "inline_content",
            "sha256": item.content_hash,
        }
        container[keys[-1]] = marker
        prompt_markers.append(marker)
    if prompt_markers:
        identity_hash = prompt_arguments_hash or composer_authority_hash(safe_arguments)
        source_count = 1 if prepared is not None else 0
        for index, marker in enumerate(prompt_markers, start=source_count):
            request = replace(requests[index], identity_arguments_hash=identity_hash)
            requests[index] = request
            marker["blob_ref"] = str(inline_custody_blob_id(request))
    authority_canonical, authority_hash = canonical_json_and_hash(project_composer_authority_payload(safe_arguments))
    arguments_digest = EffectArgumentsDigest.set_pipeline(authority_hash=authority_hash)
    rebound: list[InlineCustodyRequest] = []
    for request in requests:
        blob_id = inline_custody_blob_id(request)
        final_arguments_hash = (
            (prompt_arguments_hash or arguments_digest.value) if request.creation_modality is not CreationModality.VERBATIM else None
        )
        final_request = replace(request, creating_arguments_hash=final_arguments_hash)
        if inline_custody_blob_id(final_request) != blob_id:
            raise AuditIntegrityError("Pipeline custody identity changed after safe argument hashing")
        rebound.append(final_request)
    return PipelineCustodyPreparation(
        arguments=CustodySafeArguments.of_rewritten(safe_arguments),
        authority_arguments_canonical=authority_canonical,
        arguments_digest=arguments_digest,
        request=rebound[0],
        blob_id=inline_custody_blob_id(rebound[0]),
        max_storage_per_session=max_storage_per_session,
        additional_requests=tuple(rebound[1:]),
    )


def storage_quota_message(used: int, needed: int, limit: int) -> str:
    return (
        f"Storage quota exceeded. {used} bytes used, {needed} bytes needed for new files, limit {limit} bytes. "
        "No new files were saved. Shorten the files or delete unused files you created."
    )


def pipeline_quota_message(
    error: BlobQuotaExceededError,
    preparation: PipelineCustodyPreparation,
    engine: Engine,
    *,
    direct_source: _PreparedBlobCreate | None = None,
) -> str:
    """Report the complete request after rollback, excluding repeated and previously settled files."""
    sizes = {inline_custody_blob_id(item): len(item.content) for item in (preparation.request, *preparation.additional_requests)}
    if direct_source is not None:
        sizes[UUID(direct_source.blob_id)] = len(direct_source.content_bytes)
    used = error.current_bytes
    if len(sizes) > 1:
        sid = str(preparation.request.session_id)
        with engine.connect() as connection:
            existing = connection.scalars(
                select(blobs_table.c.id).where(blobs_table.c.session_id == sid, blobs_table.c.id.in_([str(key) for key in sizes]))
            )
            for key in existing:
                del sizes[UUID(key)]
            # The quota evidence includes reservations made earlier in this
            # transaction. Report usage after rollback for the same limit.
            if type(error) is IdentityStorageQuotaExceededError:
                used = storage_bytes_used_on_connection(connection, identity_id=error.identity_id if error.scope == "identity" else None)
            elif type(error) is BlobQuotaExceededError:
                used = session_storage_bytes_on_connection(connection, session_id=sid)
            else:
                raise error
    return storage_quota_message(used, sum(sizes.values()), error.limit_bytes)


def reserve_pipeline_files(
    preparation: PipelineCustodyPreparation,
    *,
    engine: Engine,
    data_dir: str | Path,
    origin: EffectOrigin,
    context: SessionOperationContext,
    authority: SessionOperationAuthority,
    direct_source: _PreparedBlobCreate | None = None,
) -> None:
    """Reserve the entire call before publishing any file.

    One fenced transaction rolls back every new reservation on quota refusal.
    Existing deterministic files cost nothing on retry. The direct tool's
    source keeps its fresh ID and must be new at this first reservation.
    """
    if not preparation.additional_requests and direct_source is None:
        return
    session = preparation.request.session_id
    pending: list[tuple[BlobRecord, bool]] = []
    requests = [(request, inline_custody_blob_id(request), True) for request in (preparation.request, *preparation.additional_requests)]
    if direct_source is not None:
        requests.insert(0, (_inline_request(session, direct_source), UUID(direct_source.blob_id), False))
    for request, key, reusable in requests:
        fields = _normalized_inline_custody_fields(request)
        path = inline_custody_storage_path(Path(data_dir), session_id=fields["session_id"], blob_id=str(key), filename=fields["filename"])
        pending.append(
            (
                BlobRecord(
                    id=key,
                    session_id=request.session_id,
                    filename=fields["filename"],
                    mime_type=fields["mime_type"],
                    size_bytes=fields["size_bytes"],
                    content_hash=fields["content_hash"],
                    storage_path=str(path),
                    created_at=datetime.now(UTC),
                    created_by="assistant",
                    status="pending",
                    source_description=fields["source_description"],
                    creation_modality=request.creation_modality,
                    created_from_message_id=fields["created_from_message_id"],
                    creating_model_identifier=fields["creating_model_identifier"],
                    creating_model_version=fields["creating_model_version"],
                    creating_provider=fields["creating_provider"],
                    creating_composer_skill_hash=fields["creating_composer_skill_hash"],
                    creating_arguments_hash=fields["creating_arguments_hash"],
                ),
                reusable,
            )
        )

    def reserve(transaction: SessionOperationMutationTransaction) -> None:
        for record, reusable in pending:
            transaction.blobs.reserve_blob(
                record=record, max_storage_per_session=preparation.max_storage_per_session, idempotent=reusable, origin=origin
            )

    service = BlobServiceImpl(engine, Path(data_dir), session_operation_authority=authority)
    with _blob_custody_session_lock(engine, str(session)):
        service._reconcile_blob_deletions_locked(context)
        service._reconcile_abandoned_creations_locked(context)
        authority.mutate(context, reserve)


async def finalize_pipeline_custody(
    preparation: PipelineCustodyPreparation,
    *,
    engine: Engine,
    data_dir: str | Path,
    max_storage_per_session: int,
    origin: EffectOrigin,
    effect_arguments: EffectArgumentsDigest,
    session_operation_context: SessionOperationContext | None = None,
    session_operation_authority: SessionOperationAuthority | None = None,
) -> BlobRecord:
    """Materialize a prepared inline source through the shared blob service."""
    if type(session_operation_context) is not SessionOperationContext:
        raise TypeError("pipeline custody requires an exact SessionOperationContext")
    if session_operation_context.fence.session_id != str(preparation.request.session_id):
        raise AuditIntegrityError("Pipeline custody operation targets a different session")
    if session_operation_authority is None:
        raise AuditIntegrityError("Pipeline custody requires the session operation authority")
    if max_storage_per_session != preparation.max_storage_per_session:
        raise AuditIntegrityError("Pipeline custody enforcement ceiling diverges from the plan-time ceiling")
    service = BlobServiceImpl(
        engine,
        Path(data_dir),
        max_storage_per_session=max_storage_per_session,
        session_operation_authority=session_operation_authority,
    )
    if preparation.additional_requests:
        await run_sync_in_worker(
            reserve_pipeline_files,
            preparation,
            engine=engine,
            data_dir=data_dir,
            origin=origin,
            context=session_operation_context,
            authority=session_operation_authority,
        )
    records: list[BlobRecord] = []
    for request in (preparation.request, *preparation.additional_requests):
        record = await service.reserve_inline_custody(
            request,
            session_operation_context=session_operation_context,
            origin=origin,
            effect_arguments=effect_arguments,
        )
        blob_id = inline_custody_blob_id(request)
        if record.id != blob_id:
            raise AuditIntegrityError("Inline custody returned a blob id different from the prepared proposal")
        # The fence proof is synchronous SQL, so it runs inside the same worker
        # call as the comparison and read it must follow.
        await run_sync_in_worker(
            verify_finalized_pipeline_custody,
            replace(preparation, request=request, blob_id=blob_id, additional_requests=()),
            record,
            data_dir=data_dir,
            session_operation_context=session_operation_context,
            session_operation_authority=session_operation_authority,
        )
        records.append(record)
    return records[0]


def finalize_pipeline_custody_sync(
    preparation: PipelineCustodyPreparation,
    *,
    engine: Engine,
    data_dir: str | Path,
    max_storage_per_session: int,
    origin: EffectOrigin,
    effect_arguments: EffectArgumentsDigest,
    session_operation_context: SessionOperationContext | None,
    session_operation_authority: SessionOperationAuthority | None,
) -> BlobRecord:
    """Settle deterministic custody from the synchronous direct tool handler."""
    if type(session_operation_context) is not SessionOperationContext or session_operation_authority is None:
        raise AuditIntegrityError("Pipeline custody requires the actual session operation context and authority")
    if session_operation_context.fence.session_id != str(preparation.request.session_id):
        raise AuditIntegrityError("Pipeline custody operation targets a different session")
    if max_storage_per_session != preparation.max_storage_per_session:
        raise AuditIntegrityError("Pipeline custody enforcement ceiling diverges from the plan-time ceiling")
    records: list[BlobRecord] = []
    for request in (preparation.request, *preparation.additional_requests):
        fields = _normalized_inline_custody_fields(request)
        blob_id = inline_custody_blob_id(request)
        record = _persist_blob_content(
            engine=engine,
            data_dir=Path(data_dir),
            max_storage_per_session=max_storage_per_session,
            blob_id=blob_id,
            session_id=request.session_id,
            filename=fields["filename"],
            content=request.content,
            mime_type=fields["mime_type"],
            created_by="assistant",
            source_description=fields["source_description"],
            creation_modality=request.creation_modality,
            created_from_message_id=fields["created_from_message_id"],
            creating_model_identifier=fields["creating_model_identifier"],
            creating_model_version=fields["creating_model_version"],
            creating_provider=fields["creating_provider"],
            creating_composer_skill_hash=fields["creating_composer_skill_hash"],
            creating_arguments_hash=fields["creating_arguments_hash"],
            idempotent=True,
            origin=origin,
            effect_arguments=effect_arguments,
            session_operation_context=session_operation_context,
            session_operation_authority=session_operation_authority,
        )
        if type(record) is not BlobRecord:
            raise AuditIntegrityError("Fenced pipeline custody persistence returned a raw row")
        verify_finalized_pipeline_custody(
            replace(preparation, request=request, blob_id=blob_id, additional_requests=()),
            record,
            data_dir=data_dir,
            session_operation_context=session_operation_context,
            session_operation_authority=session_operation_authority,
        )
        records.append(record)
    return records[0]


def verify_finalized_pipeline_custody(
    preparation: PipelineCustodyPreparation,
    record: BlobRecord,
    *,
    data_dir: str | Path,
    session_operation_context: SessionOperationContext,
    session_operation_authority: SessionOperationAuthority,
) -> None:
    """Verify the settled row and file, then prove the caller still holds its fence.

    The comparison and the byte read come first; the fence proof follows on
    every outcome. Losing the fence is permanent (the operation epoch only
    grows) and every writer that could change this row or file needs the
    fence, so a fence still held after the read covers the whole read. A proof
    taken before the read would miss a takeover that lands during it.

    ``compare_and_swap`` is a fresh, locked read of the fence row against the
    database clock. It never extends the lease.

    - Fence lost: ``SessionOperationFenceLost`` propagates, even when the row
      and file matched, and in place of any discrepancy, never chained to it:
      a successor may legitimately have changed or removed the file. This
      includes a lease that expired with no successor, because an owner
      without a live lease must not settle custody.
    - Fence held: a discrepancy is an integrity failure of our own custody and
      raises unchanged; a match returns.
    - Fence unknown: the proof's own failure propagates in place of any
      discrepancy, unchained.
    """
    if type(preparation) is not PipelineCustodyPreparation:
        raise TypeError("preparation must be an exact PipelineCustodyPreparation")
    if type(record) is not BlobRecord:
        raise TypeError("record must be an exact BlobRecord")
    if type(session_operation_context) is not SessionOperationContext:
        raise TypeError("session_operation_context must be an exact SessionOperationContext")
    if session_operation_context.fence.session_id != str(preparation.request.session_id):
        raise AuditIntegrityError("Pipeline custody operation targets a different session")
    discrepancy = _observe_custody_discrepancy(preparation, record, data_dir=data_dir)
    # No exception is being handled here, so a fence loss or proof failure
    # raised by this call carries no discrepancy as its context.
    session_operation_authority.compare_and_swap(session_operation_context)
    if discrepancy is not None:
        raise discrepancy


def _observe_custody_discrepancy(
    preparation: PipelineCustodyPreparation,
    record: BlobRecord,
    *,
    data_dir: str | Path,
) -> AuditIntegrityError | FileNotFoundError | None:
    """Return the discrepancy the comparison found, or ``None`` on a match.

    The caller decides what the discrepancy means only after it has proved its
    fence. A successor's delete between the existence check and the read
    surfaces as ``FileNotFoundError``, so that waits for the proof too.
    """
    try:
        _compare_finalized_custody(preparation, record, data_dir=data_dir)
    except (AuditIntegrityError, FileNotFoundError) as observed:
        return observed
    return None


def _compare_finalized_custody(
    preparation: PipelineCustodyPreparation,
    record: BlobRecord,
    *,
    data_dir: str | Path,
) -> None:
    """Compare the settled row and file with what the preparation promised.

    Agreeing on the blob id shows only that the write was addressed correctly;
    it cannot show that the persisted row and the file on disk carry the bytes
    and provenance this plan authorized. Every field is re-derived through the
    SAME normalization and path formula the settlement insert uses, then
    compared on exact runtime type as well as value — a ``size_bytes`` of
    ``8.0`` equals ``8`` and must still not settle.

    Two deliberate narrowings:

    ``created_at`` is checked for shape only. The column is
    ``DateTime(timezone=True)`` and the write stamps an aware value, but the
    SQLite round-trip returns it naive, so awareness is not a property this
    storage layer can promise on every backend.

    The settled bytes are read as every blob reader reads them: the file, its
    session directory and the blob root must not be links. The operator's
    configured parents may be: ``inline_custody_storage_path`` resolves
    ``data_dir``.
    """
    request = preparation.request
    fields = _normalized_inline_custody_fields(request)
    storage_path = inline_custody_storage_path(
        Path(data_dir),
        session_id=fields["session_id"],
        blob_id=str(preparation.blob_id),
        filename=fields["filename"],
    )
    settled: tuple[tuple[str, object, object], ...] = (
        ("id", record.id, preparation.blob_id),
        ("session_id", record.session_id, request.session_id),
        ("filename", record.filename, fields["filename"]),
        ("mime_type", record.mime_type, fields["mime_type"]),
        ("size_bytes", record.size_bytes, fields["size_bytes"]),
        ("content_hash", record.content_hash, fields["content_hash"]),
        ("storage_path", record.storage_path, str(storage_path)),
        ("created_by", record.created_by, "assistant"),
        ("source_description", record.source_description, fields["source_description"]),
        ("status", record.status, "ready"),
        ("creation_modality", record.creation_modality, fields["creation_modality"]),
        ("created_from_message_id", record.created_from_message_id, fields["created_from_message_id"]),
        ("creating_model_identifier", record.creating_model_identifier, fields["creating_model_identifier"]),
        ("creating_model_version", record.creating_model_version, fields["creating_model_version"]),
        ("creating_provider", record.creating_provider, fields["creating_provider"]),
        ("creating_composer_skill_hash", record.creating_composer_skill_hash, fields["creating_composer_skill_hash"]),
        ("creating_arguments_hash", record.creating_arguments_hash, fields["creating_arguments_hash"]),
    )
    for field_name, actual, expected in settled:
        if type(actual) is not type(expected) or actual != expected:
            raise AuditIntegrityError(f"Inline custody finalization returned mismatched {field_name}")
    if type(record.created_at) is not datetime:
        raise AuditIntegrityError("Inline custody finalization returned mismatched created_at")
    try:
        with open_blob_custody_content(storage_path, session_id=fields["session_id"], blob_id=str(preparation.blob_id)) as handle:
            stored_bytes = handle.read(len(request.content) + 1)
    except BlobContentMissingError as exc:
        raise AuditIntegrityError("Inline custody finalization returned a missing storage file") from exc
    if not hmac.compare_digest(stored_bytes, request.content):
        raise AuditIntegrityError("Inline custody finalization returned mismatched storage bytes")
