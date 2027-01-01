"""Import a shared pipeline and its frozen files into a new session.

A share link minted with import allowed carries a private manifest of the
files its graph uses, each frozen into the payload store under its sha256.
Importing it (``POST /api/sessions/shared/{token}/import``) gives the
recipient a new session holding a copy of the graph and of those files.

Hold the signed grant through a verified, private Sessions copy and a
Landscape acceptance decision. After acceptance the recipient can finish
seeding from that copy even when the original grant has closed. A supplied
Idempotency-Key identifies one operation for this recipient and exact link.

Normal blob quotas and YAML import checks apply to the provisional session.
Its first seed publishes the session and consumes the accepted copy in one
transaction. Only an unpublished attempt can be archived on failure.

The server authors no pipeline structure: the graph is the sharer's own,
regenerated from the content-addressed snapshot, and the seeder runs every
check a pasted-YAML import runs.

Layer: L3 (application).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Final, Literal, TypedDict, cast
from uuid import UUID, uuid4

import structlog
from fastapi import HTTPException, Request
from pydantic import ValidationError
from sqlalchemy import Dialect

from elspeth.contracts.blobs import (
    BlobQuotaExceededError,
    BlobServiceProtocol,
    IdentityStorageQuotaExceededError,
    StorageAccountingUnavailableError,
    StorageMimeType,
)
from elspeth.contracts.blobs_inline import ContentEncoding
from elspeth.contracts.composer_effect_receipts import SnapshotImport
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.payload_identity import PayloadGrantError
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.payload_ledger.files import MissingPayloadError
from elspeth.web.auth.models import UserIdentity
from elspeth.web.blobs.schemas import session_storage_quota_detail
from elspeth.web.composer.state import CompositionMetadataNameError, CompositionRestoreError, CompositionState
from elspeth.web.composer.yaml_generator import generate_public_yaml
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.repository import SessionOperationConflictError
from elspeth.web.paths import normalise_session_relative_path
from elspeth.web.sessions.archive_quarantine import ArchiveQuarantineError
from elspeth.web.sessions.creation import create_session_with_cancellation_cleanup
from elspeth.web.sessions.protocol import SessionNotFoundError, SessionRecord, SessionServiceProtocol
from elspeth.web.sessions.routes.composer.state import (
    ImportStateYamlRequest,
    InlineBlobBindingRequest,
    SharedImportFile,
    SinkPathBindingRequest,
    SourceBlobRowsBindingRequest,
    require_draft_that_can_be_opened,
)
from elspeth.web.sessions.shared_imports import (
    CopyManifest,
    ImportCapacityExceeded,
    ImportConflict,
    ImportGone,
    ImportRecord,
    ImportRequest,
    ImportStatus,
    PreparedImport,
    SessionImportRepository,
)
from elspeth.web.shareable_reviews.file_manifest import SinkPathEntry, file_binding_from_json
from elspeth.web.shareable_reviews.models import SharedImportResponse
from elspeth.web.shareable_reviews.service import ParsedSnapshot, ShareableReviewService, ShareFileEntry, run_pinned_worker

if TYPE_CHECKING:
    from elspeth.web.sessions.routes.workflow.library import LibraryStateSeeder

__all__ = ["ImportArchiveFailed", "ImportNotAllowedError", "import_shared_snapshot"]

_log = structlog.get_logger()

_FALLBACK_TITLE = "Copy of shared pipeline"
_CLEANUP_PAGE = 10
# Allow a full maximum session operation lease in addition to the live
# fence check. A paused worker must win the same attempt row to publish.
_ORPHAN_AFTER_SECONDS = 3600

SHARED_IMPORT_DESCRIPTION_PREFIX: Final = "imported from a shared link ("
"""Start of the ``source_description`` of every file copied in by a shared-link import."""


def shared_import_description(payload_digest: str) -> str:
    """The ``source_description`` an imported file records (readers match :data:`SHARED_IMPORT_DESCRIPTION_PREFIX`)."""
    return f"{SHARED_IMPORT_DESCRIPTION_PREFIX}{payload_digest})"


SharedImportErrorType = Literal["shared_pipeline_name_not_text", "shared_pipeline_unreadable", "shared_import_unavailable"]


class SharedImportErrorDetail(TypedDict):
    """The body of a shared-link refusal this module raises: a stable error type and one sentence."""

    error_type: SharedImportErrorType
    detail: str


class ImportNotAllowedError(Exception):
    """The share link is view-only: its sharer did not allow import."""


class ImportArchiveFailed(Exception):
    """Mark an import error whose partially built session could not be archived."""

    def __init__(self, archive_error: BaseException) -> None:
        super().__init__("Failed to archive a partially imported session")
        self.archive_error = archive_error
        self.__cause__ = archive_error


@dataclass(frozen=True, slots=True)
class _FrozenCopy:
    """One frozen file's verified bytes and its manifest entry."""

    entry: ShareFileEntry
    content: bytes


@dataclass(frozen=True, slots=True)
class _InlineSite:
    sha256: str
    encoding: ContentEncoding


@dataclass(frozen=True, slots=True)
class _BindingPlan:
    """Every manifest binding site, pointing at the sha256 of its file, plus the sink paths."""

    source_blob_ref: Mapping[str, str]
    source_blob_rows: Mapping[str, Sequence[str]]
    inline_content: Mapping[str, _InlineSite]
    sink_paths: Mapping[str, Mapping[str, SinkPathBindingRequest]]

    def __post_init__(self) -> None:
        freeze_fields(self, "source_blob_ref", "source_blob_rows", "inline_content", "sink_paths")

    def import_request(self, *, public_yaml: str, blob_ids: dict[str, str]) -> ImportStateYamlRequest:
        """The seeder request that re-binds every site to the recipient's copy."""
        return ImportStateYamlRequest(
            yaml=public_yaml,
            source_blob_ids={name: blob_ids[sha256] for name, sha256 in self.source_blob_ref.items()} or None,
            source_blob_rows={
                name: SourceBlobRowsBindingRequest(blob_ids=[blob_ids[sha256] for sha256 in shas])
                for name, shas in self.source_blob_rows.items()
            }
            or None,
            inline_blob_bindings={
                field_path: InlineBlobBindingRequest(blob_id=blob_ids[site.sha256], encoding=site.encoding)
                for field_path, site in self.inline_content.items()
            }
            or None,
            sink_path_bindings={output: dict(options) for output, options in self.sink_paths.items()} or None,
        )


def _plan_sink_paths(entries: Sequence[SinkPathEntry]) -> dict[str, dict[str, SinkPathBindingRequest]]:
    """Map each recorded sink path to the seeder's ``sink_path_bindings`` shape.

    The manifest is server-written, but the importer does not trust it to
    stay inside the recipient's folder: a relative path that is not already
    normalised (empty, absolute, ``..``, a backslash, a control character,
    over-long), one the binding request refuses (credential-shaped) or an
    option bound twice is an integrity anomaly, raised before any session
    exists.
    """
    bindings: dict[str, dict[str, SinkPathBindingRequest]] = {}
    for entry in entries:
        try:
            normalised = normalise_session_relative_path(entry.relative_path)
        except ValueError as exc:
            raise AuditIntegrityError(f"share manifest sink path for output {entry.output!r} is invalid: {exc}") from exc
        if normalised != entry.relative_path:
            raise AuditIntegrityError(f"share manifest sink path for output {entry.output!r} is not normalised")
        if entry.output not in bindings:
            bindings[entry.output] = {}
        options = bindings[entry.output]
        if entry.option in options:
            raise AuditIntegrityError(f"share manifest sink path binds output {entry.output!r} option {entry.option!r} twice")
        try:
            options[entry.option] = SinkPathBindingRequest(folder=entry.folder, relative_path=entry.relative_path)
        except ValidationError as exc:
            # The binding request refuses a credential-shaped path. The share
            # side never records one, so meeting it here is corruption, not
            # a recipient error. The value itself is not echoed.
            reasons = sorted({error["type"] for error in exc.errors(include_url=False, include_input=False, include_context=False)})
            raise AuditIntegrityError(
                f"share manifest sink path for output {entry.output!r} is invalid: refused by the binding request ({', '.join(reasons)})"
            ) from None
    return bindings


def _plan_bindings(entries: Sequence[ShareFileEntry], sink_paths: Sequence[SinkPathEntry]) -> _BindingPlan:
    """Map every binding site in the manifest to the sha256 of its file.

    The manifest is Tier-1 (our own digest-verified snapshot, already parsed
    by the share service), so a site bound twice or a ``blob_rows`` list with
    a gap is corruption, not something to repair.
    """
    source_blob_ref: dict[str, str] = {}
    rows: dict[str, dict[int, str]] = {}
    inline_content: dict[str, _InlineSite] = {}
    for entry in entries:
        sha256 = entry["sha256"]
        for raw in entry["bindings"]:
            binding = file_binding_from_json(raw)
            if binding.kind == "source_blob_ref" and binding.source_name is not None:
                if binding.source_name in source_blob_ref:
                    raise AuditIntegrityError(f"share manifest binds source {binding.source_name!r} twice")
                source_blob_ref[binding.source_name] = sha256
            elif binding.kind == "source_blob_rows" and binding.source_name is not None and binding.row_index is not None:
                source_rows = rows.setdefault(binding.source_name, {})
                if binding.row_index in source_rows:
                    raise AuditIntegrityError(f"share manifest binds source {binding.source_name!r} row {binding.row_index} twice")
                source_rows[binding.row_index] = sha256
            elif binding.kind == "inline_content" and binding.field_path is not None and binding.encoding is not None:
                if binding.field_path in inline_content:
                    raise AuditIntegrityError(f"share manifest binds {binding.field_path!r} twice")
                inline_content[binding.field_path] = _InlineSite(sha256=sha256, encoding=binding.encoding)
            else:
                raise AuditIntegrityError(f"share manifest binding {raw!r} does not match its kind")
    source_blob_rows: dict[str, list[str]] = {}
    for source_name, by_index in rows.items():
        if sorted(by_index) != list(range(len(by_index))):
            raise AuditIntegrityError(f"share manifest rows for source {source_name!r} are not numbered 0..n-1")
        source_blob_rows[source_name] = [by_index[index] for index in range(len(by_index))]
    return _BindingPlan(
        source_blob_ref=source_blob_ref,
        source_blob_rows=source_blob_rows,
        inline_content=inline_content,
        sink_paths=_plan_sink_paths(sink_paths),
    )


async def _copy_files(
    *,
    request: Request,
    session: SessionRecord,
    session_service: SessionServiceProtocol,
    copies: Sequence[_FrozenCopy],
    payload_digest: str,
) -> dict[str, str]:
    """Create one blob per frozen file in the new session; return sha256 → blob id.

    Quota refusals map exactly as the upload route (``create_blob_upload``)
    maps them.
    """
    blob_service: BlobServiceProtocol = request.app.state.blob_service
    lease = await SessionOperationLease.acquire(
        session_service.session_operation_authority,
        session_id=session.id,
        operation_kind=SessionOperationKind.CREATE,
        owner_instance_id=session_service.session_operation_owner_instance_id,
        lease_seconds=session_service.session_operation_lease_seconds,
    )
    try:
        blob_ids: dict[str, str] = {}
        for copy in copies:
            entry = copy.entry
            # The share service's manifest parser admitted only members of
            # STORAGE_MIME_TYPES; mypy cannot follow that frozenset membership
            # test to the Literal, so cast. The blob service re-checks it.
            mime_type = cast(StorageMimeType, entry["mime_type"])
            try:
                record = await blob_service.create_blob(
                    session.id,
                    entry["filename"],
                    copy.content,
                    mime_type,
                    created_by="user",
                    source_description=shared_import_description(payload_digest),
                    session_operation_context=lease.context,
                    origin=SnapshotImport(),
                )
            except IdentityStorageQuotaExceededError as exc:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "error_type": "storage_quota_exceeded",
                        "detail": str(exc),
                        "dimension": "storage",
                        "scope": exc.scope,
                        "limit": str(exc.limit_bytes),
                        "cap": None if exc.cap is None else str(exc.cap),
                        "ceiling": None if exc.ceiling is None else str(exc.ceiling),
                        "usage": str(exc.usage),
                    },
                ) from None
            except StorageAccountingUnavailableError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from None
            except BlobQuotaExceededError as exc:
                raise HTTPException(status_code=413, detail=session_storage_quota_detail(exc)) from None
            # The copy must be the frozen file the sharer shared (spec §2 step 4).
            if record.content_hash != entry["sha256"]:
                raise AuditIntegrityError(
                    f"imported copy of {entry['filename']!r} hashes to {record.content_hash!r}, not the shared {entry['sha256']!r}"
                )
            blob_ids[entry["sha256"]] = str(record.id)
        return blob_ids
    finally:
        await lease.close()


def unreadable_shared_composition(exc: CompositionRestoreError) -> HTTPException:
    """The one refusal for a shared snapshot whose composition cannot be restored.

    The view and the import answer alike: a stable 422 that no retry can fix.
    A non-text saved name keeps its own error type.
    """
    detail: SharedImportErrorDetail
    if type(exc) is CompositionMetadataNameError:
        detail = {"error_type": "shared_pipeline_name_not_text", "detail": "The shared pipeline name must be text."}
    else:
        detail = {"error_type": "shared_pipeline_unreadable", "detail": "The shared pipeline cannot be read."}
    return HTTPException(status_code=422, detail=detail)


@dataclass(frozen=True, slots=True)
class _SeedPlan:
    bindings: _BindingPlan
    public_yaml: str
    title: str


def _plan_seed(snapshot: ParsedSnapshot, dialect: Dialect) -> _SeedPlan:
    if not snapshot.import_allowed:
        raise ImportNotAllowedError("this share link does not allow import")
    plan = _plan_bindings(snapshot.files, snapshot.sink_paths)
    try:
        composition = CompositionState.from_dict(snapshot.blob["composition_snapshot"])
    except CompositionRestoreError as exc:
        raise unreadable_shared_composition(exc) from exc
    require_draft_that_can_be_opened(
        composition,
        dialect=dialect,
        remedy="Ask the person who shared it to correct the pipeline and share it again.",
        prompt_remedy="Ask the person who shared it to put the complete prompt in a UTF-8 text file, bind it to this field and share it again.",
    )
    public_yaml = generate_public_yaml(composition)
    # Validate the request shape that does not depend on the new blob ids
    # (the YAML length cap) before anything is created. 422 matches what
    # the YAML-import route answers for the same over-cap body.
    try:
        ImportStateYamlRequest(yaml=public_yaml)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_url=False, include_input=False, include_context=False),
        ) from None
    name = composition.metadata.name.strip()
    title = f"Copy of {name}" if name else _FALLBACK_TITLE
    return _SeedPlan(plan, public_yaml, title)


def _operation_id(request: Request) -> UUID | None:
    values = request.headers.getlist("idempotency-key")
    if not values:
        return None
    try:
        identifier = UUID(values[0])
    except ValueError:
        identifier = None
    if len(values) != 1 or identifier is None or values[0] != str(identifier):
        raise HTTPException(status_code=422, detail="Idempotency-Key must be one canonical UUID")
    return identifier


def _published(record: ImportRecord) -> SharedImportResponse:
    if record.status is not ImportStatus.PUBLISHED or record.session_id is None or record.state_id is None:
        raise AuditIntegrityError("Expected a published shared import")
    return SharedImportResponse(session_id=record.session_id, state_id=str(record.state_id))


async def _archive_orphans(repository: SessionImportRepository, session_service: SessionServiceProtocol) -> None:
    """Withdraw inactive drafts before admitting more private storage.

    The drafts belong to any user, not to the one whose import runs this pass.
    A draft that cannot be deleted is reported and stays withdrawn and hidden;
    it never ends this import.
    """
    for orphan in await run_pinned_worker(repository.orphans, limit=_CLEANUP_PAGE, idle_seconds=_ORPHAN_AFTER_SECONDS):
        try:
            await session_service.archive_session(orphan)
        except (SessionNotFoundError, SessionOperationConflictError):
            # A concurrent cleanup has already removed or claimed this draft.
            continue
        except (ArchiveQuarantineError, AuditIntegrityError, SessionOperationFenceLost, OSError) as exc:
            # Damage or a disk fault of this one draft. A fault of the store still ends the import.
            # The error's own text can name a local path, so only its type is recorded.
            _log.error(
                "shared_import_draft_cleanup_failed",
                session_id=str(orphan),
                error_type=type(exc).__name__,
                errno=exc.errno if isinstance(exc, OSError) else None,
            )


async def _prepare(
    *,
    token: str,
    key: ImportRequest,
    repository: SessionImportRepository,
    service: ShareableReviewService,
    settings: WebSettings,
    session_service: SessionServiceProtocol,
) -> ImportRecord:
    """Commit the exact transfer decision under the original grant."""
    async with service.hold_snapshot(token=token) as (payload, snapshot, held):
        # Reject an unreadable graph before allocating durable storage.
        await run_pinned_worker(_plan_seed, snapshot, repository.engine.dialect)
        size = sum(entry["size_bytes"] for entry in snapshot.files)
        if size > settings.max_blob_storage_per_session_bytes:
            raise HTTPException(status_code=413, detail="Shared files exceed this session's storage limit")
        await run_pinned_worker(service.grants.cleanup, limit=_CLEANUP_PAGE)
        await run_pinned_worker(repository.reconcile, service.grants, limit=_CLEANUP_PAGE)
        await _archive_orphans(repository, session_service)
        await run_pinned_worker(repository.discard_unclaimed, limit=_CLEANUP_PAGE, idle_seconds=_ORPHAN_AFTER_SECONDS)
        manifest = CopyManifest(
            key,
            held.import_id,
            uuid4(),
            payload.grant,
            payload.session_id,
            payload.state_id,
            len(snapshot.files),
            len(snapshot.snapshot_bytes) + size,
        )
        files: list[bytes] = []
        for entry in snapshot.files:
            try:
                files.append(await run_pinned_worker(held.retrieve, entry["sha256"]))
            except MissingPayloadError as exc:
                raise PayloadNotFoundError(entry["sha256"]) from exc
        copy = await run_pinned_worker(PreparedImport, manifest, snapshot.snapshot_bytes, tuple(files))
        await run_pinned_worker(repository.prepare, copy)
        receipt = await run_pinned_worker(
            held.accept_import,
            import_id=manifest.import_id,
            destination_id=str(manifest.destination_id),
            manifest_hash=manifest.manifest_hash,
        )
        return await run_pinned_worker(repository.accept, manifest, receipt)


async def _consume(
    *,
    record: ImportRecord,
    repository: SessionImportRepository,
    request: Request,
    user: UserIdentity,
    seed: LibraryStateSeeder,
) -> SharedImportResponse:
    if record.status is ImportStatus.PUBLISHED:
        # Concurrent consumption can settle the receipt after the initial
        # lookup. Check that it still belongs to this live destination.
        if await run_pinned_worker(repository.lookup, record.manifest.request) != record:
            raise AuditIntegrityError("Conflicting shared import publication")
        return _published(record)
    if record.status is not ImportStatus.ACCEPTED:
        raise AuditIntegrityError("Expected a committed import acceptance")
    manifest = record.manifest
    copy = await run_pinned_worker(repository.read_copy, manifest)
    snapshot = await run_pinned_worker(ShareableReviewService.parse_snapshot, copy.snapshot)
    plan = await run_pinned_worker(_plan_seed, snapshot, repository.engine.dialect)
    copies = tuple(_FrozenCopy(entry, content) for entry, content in zip(snapshot.files, copy.files, strict=True))
    payload_digest = f"sha256:{manifest.grant.grant_hash}"
    session_service: SessionServiceProtocol = request.app.state.session_service
    session = await create_session_with_cancellation_cleanup(
        session_service, user.user_id, plan.title, manifest.request.auth_provider_type, shared_import=record
    )
    try:
        blob_ids = await _copy_files(
            request=request,
            session=session,
            session_service=session_service,
            copies=copies,
            payload_digest=payload_digest,
        )
        files: list[SharedImportFile] = [{"sha256": item.entry["sha256"], "blob_id": blob_ids[item.entry["sha256"]]} for item in copies]
        seeded = await seed(
            session=session,
            body=plan.bindings.import_request(public_yaml=plan.public_yaml, blob_ids=blob_ids),
            request=request,
            user=user,
            composer_meta_updates={
                "shared_import": {
                    "payload_digest": payload_digest,
                    "shared_by_user_id": snapshot.blob["created_by_user_id"],
                    "shared_by_username": snapshot.blob["created_by_username"],
                    "shared_from_session_id": str(manifest.source_session_id),
                    "shared_from_state_id": str(manifest.source_state_id),
                    "files": files,
                }
            },
        )
        committed = await run_pinned_worker(repository.lookup, manifest.request)
        if committed is None or committed.session_id != session.id or str(committed.state_id) != seeded.id:
            raise AuditIntegrityError("The seeded session differs from its accepted import")
        return _published(committed)
    except BaseException as import_exc:
        # A lost acknowledgement after commit must preserve the published
        # result. Only a successful withdrawal permits archival.
        try:
            if await run_pinned_worker(repository.abandon, record, session.id):
                await session_service.archive_session(session.id)
        except Exception as archive_exc:
            raise import_exc from ImportArchiveFailed(archive_exc)
        raise


async def _import(
    *, token: str, request: Request, user: UserIdentity, key: ImportRequest, repository: SessionImportRepository
) -> SharedImportResponse:
    service: ShareableReviewService = request.app.state.shareable_review_service
    prior = await run_pinned_worker(repository.lookup, key) if key.keyed else None
    if prior is not None and prior.status is ImportStatus.PUBLISHED:
        return _published(prior)
    try:
        seed: LibraryStateSeeder = request.app.state.library_state_seeder
    except AttributeError as exc:
        unavailable: SharedImportErrorDetail = {
            "error_type": "shared_import_unavailable",
            "detail": "Importing a shared pipeline is unavailable",
        }
        raise HTTPException(status_code=503, detail=unavailable) from exc
    session_service: SessionServiceProtocol = request.app.state.session_service
    try:
        if prior is None:
            record = await _prepare(
                token=token,
                key=key,
                repository=repository,
                service=service,
                settings=request.app.state.settings,
                session_service=session_service,
            )
        else:
            await _archive_orphans(repository, session_service)
            if prior.status is ImportStatus.PREPARED:
                resolved = await run_pinned_worker(repository.resolve, prior.manifest, service.grants)
                if resolved is None:
                    raise ImportGone("The prior shared import was never accepted")
                record = resolved
            else:
                record = prior
        return await _consume(record=record, repository=repository, request=request, user=user, seed=seed)
    except (ImportConflict, ImportCapacityExceeded) as exc:
        if key.keyed and not isinstance(exc.__cause__, ImportArchiveFailed):
            winner = await run_pinned_worker(repository.lookup, key)
            if winner is not None and winner.status is ImportStatus.PUBLISHED:
                return _published(winner)
        raise


async def import_shared_snapshot(*, token: str, request: Request, user: UserIdentity) -> SharedImportResponse:
    """Start a fresh import, or replay this recipient's exact keyed operation."""
    settings: WebSettings = request.app.state.settings
    supplied = _operation_id(request)
    key = ImportRequest(
        user.user_id,
        settings.auth_provider,
        supplied if supplied is not None else uuid4(),
        sha256(token.encode()).hexdigest(),
        keyed=supplied is not None,
    )
    repository = SessionImportRepository(request.app.state.session_engine, private_file_limit=settings.max_blob_storage_per_session_bytes)
    try:
        return await _import(token=token, request=request, user=user, key=key, repository=repository)
    except ImportGone:
        raise HTTPException(status_code=410, detail="The shared import is no longer available") from None
    except ImportCapacityExceeded:
        raise HTTPException(status_code=413, detail="Outstanding shared imports exceed this account's private copy limit") from None
    except (ImportConflict, PayloadGrantError):
        raise HTTPException(status_code=409, detail="The shared import conflicts with another request or is still pending") from None
