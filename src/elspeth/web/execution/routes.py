"""REST endpoints and WebSocket for pipeline execution.

POST /api/sessions/{session_id}/validate — dry-run validation
POST /api/sessions/{session_id}/execute — start background run
GET  /api/runs/{run_id}                 — run status
POST /api/runs/{run_id}/cancel          — cancel run
GET  /api/runs/{run_id}/results         — run results (terminal only)
WS   /ws/runs/{run_id}                  — live progress stream

All endpoints require authentication. Session-scoped endpoints verify
session ownership. Run-scoped endpoints verify run ownership via the
run's parent session.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import tempfile
from collections.abc import AsyncIterator, Coroutine, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import quote
from uuid import UUID, uuid4, uuid5

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, StreamingResponse
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.types import Receive, Scope, Send

from elspeth.contracts import errors as contract_errors
from elspeth.contracts.generation import ModelWaitNotice
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.service_waits import model_wait_of_run
from elspeth.web.async_workers import run_stream_read_in_worker, run_sync_in_worker
from elspeth.web.auth.middleware import require_pipeline_user
from elspeth.web.auth.models import AuthenticationError, UserIdentity
from elspeth.web.auth.session_token import SessionBinding
from elspeth.web.blobs.protocol import BlobNotFoundError
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.prompt_guard import PromptGuardRefused
from elspeth.web.composer.protocol import ComposerAdmissionRefused, ComposerService, ComposerServiceError
from elspeth.web.composer.provider_gateway import _BadRequestLLMError
from elspeth.web.composer.provider_quota import ProviderInvocationFamily, ProviderInvocationOwner
from elspeth.web.composer_stream_auth import ComposerStreamAuthServices
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.identity_authority import RepositoryIdentityAuthority
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.repository import SessionOperationConflictError, SessionOperationRecordDamagedError
from elspeth.web.coordination.websocket_ticket_authority import RepositorySessionWebsocketTicketAuthority
from elspeth.web.credential_guard import CredentialMaterialRefused
from elspeth.web.execution.accounting import load_run_accounting_for_settings
from elspeth.web.execution.completion_gates import parse_completion_gates
from elspeth.web.execution.diagnostics import (
    RunDiagnosticsAuditUnavailableError,
    llm_safe_diagnostics_snapshot,
    load_run_diagnostics_for_settings,
)
from elspeth.web.execution.envelope import EnvironmentReferenceEnvelopeRefused, LiteralCredentialEnvelopeRefused
from elspeth.web.execution.errors import (
    BlobSourcePathMismatchError,
    CompletionGateIntegrityError,
    ExecuteRequestValidationError,
    ExecutionApprovalRequired,
    ExecutionReadinessError,
    InvalidRunEventCursorError,
    NoCompositionStateError,
    PipelineValidationError,
    RunSessionIntegrityError,
    SemanticContractViolationError,
    UnresolvedInterpretationPlaceholderError,
    interpretation_review_http_detail,
)
from elspeth.web.execution.fanout_guard import FANOUT_GUARD_ERROR_TYPE, ExecutionFanoutGuardRequired
from elspeth.web.execution.http_errors import (
    ExecutionAcknowledgementRequired,
    interpretation_review_http_exception,
    pipeline_validation_http_exception,
)
from elspeth.web.execution.outputs import (
    RunOutputsAuditUnavailableError,
    filesystem_path_candidates,
    load_run_outputs_for_settings,
)
from elspeth.web.execution.preview import DEFAULT_ARTIFACT_PREVIEW_BYTE_CAP, build_artifact_preview_from_head
from elspeth.web.execution.progress import ProgressBroadcaster
from elspeth.web.execution.protocol import ExecutionService, StateAccessError
from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader
from elspeth.web.execution.schemas import (
    RUN_STATUS_NON_TERMINAL_VALUES,
    RUN_STATUS_TERMINAL_VALUES,
    CancelledData,
    CompletedData,
    ExecuteRequest,
    ExecuteResponse,
    FailedData,
    ModelWaitFrame,
    RunDiagnosticsEvaluationResponse,
    RunDiagnosticsResponse,
    RunDiagnosticsWorkingView,
    RunEvent,
    RunEventType,
    RunOutputArtifact,
    RunOutputArtifactPreview,
    RunOutputsResponse,
    RunResultsResponse,
    RunStatusResponse,
    RunWaitingFrame,
    ValidationResult,
    WebSocketTicketResponse,
    revalidated_with_discard_summary,
)
from elspeth.web.execution.secret_guard import SECRET_GUARD_ERROR_TYPE, ExecutionSecretApprovalRequired
from elspeth.web.execution.service import acquire_execute_lease, close_execute_lease_before_transfer
from elspeth.web.execution.websocket_close import TRANSIENT_BACKEND_FAILURES, RunStreamCloseCode
from elspeth.web.execution.websocket_ticket import WebSocketTicketStore
from elspeth.web.interpretation_state import InterpretationReviewCapacityError, InterpretationReviewIntegrityError
from elspeth.web.middleware.rate_limit import get_rate_limiter
from elspeth.web.paths import allowed_sink_directories
from elspeth.web.required_work import (
    RequiredAuthorityKind,
    RequiredWorkAuthority,
    RequiredWorkBinding,
    RequiredWorkCoordinator,
    RequiredWorkRole,
)
from elspeth.web.sessions.converters import state_from_committed_record
from elspeth.web.sessions.http_group_reduction import http_route_template, preserve_http_exception_context, reduce_for_http
from elspeth.web.sessions.ownership import verify_session_ownership
from elspeth.web.sessions.prompt_file_review import PromptFileReviewStale
from elspeth.web.sessions.protocol import (
    DAMAGED_RUN_DETAIL,
    CompositionStateNotFoundError,
    DamagedRunRecordError,
    RunDiagnosticsAuditAuthority,
    RunDiagnosticsAuthorityLostError,
    RunEventRecord,
    RunNotFoundError,
    RunRecord,
    SessionNotFoundError,
    SessionServiceProtocol,
    TerminalSessionRunStatus,
)
from elspeth.web.sessions.routes._helpers import (
    _get_session_compose_lock_registry,
    _litellm_error_detail,
    _persist_run_diagnostics_llm_calls,
)

slog = structlog.get_logger()
_ARTIFACT_SNAPSHOT_CHUNK_SIZE = 1024 * 1024
_DOWNLOAD_WAIT_SECONDS = 60
_downloads: dict[str, _UserDownloads] = {}
_ARTIFACT_BYTES_CONTENT = {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}
_ARTIFACT_DOWNLOAD_HEADERS = {
    "Content-Disposition": {"schema": {"type": "string"}},
    "Accept-Ranges": {"schema": {"type": "string", "enum": ["bytes"]}},
    "Content-Length": {"schema": {"type": "integer"}},
}


# ── Dependency providers (using app.state, matching existing pattern) ──


class _UserDownloads:
    def __init__(self) -> None:
        self.slots = asyncio.Semaphore(4)
        self.requests = 0  # Includes waiting requests.


async def _download_lifetime() -> AsyncIterator[ExitStack]:
    with ExitStack() as cleanup:
        yield cleanup


async def _get_execution_service(request: Request) -> ExecutionService:
    return cast(ExecutionService, request.app.state.execution_service)


async def _get_session_service(request: Request) -> SessionServiceProtocol:
    return cast(SessionServiceProtocol, request.app.state.session_service)


def _get_websocket_ticket_store(app: Any) -> WebSocketTicketStore | RepositorySessionWebsocketTicketAuthority:
    store = app.state.websocket_ticket_store
    if not isinstance(store, (WebSocketTicketStore, RepositorySessionWebsocketTicketAuthority)):
        raise TypeError("WebSocket ticket authority is not configured")
    return store


async def _close_execute_lease_before_transfer(
    lease: SessionOperationLease,
    *,
    cancellation: asyncio.CancelledError | None = None,
    primary: BaseException | None = None,
) -> None:
    await close_execute_lease_before_transfer(lease, primary=primary if primary is not None else cancellation)


@dataclass(frozen=True)
class _ArtifactFileSnapshot:
    path: Path
    size_bytes: int
    content_hash: str


@dataclass(frozen=True)
class _ArtifactPreviewHeadSnapshot:
    total_size_bytes: int
    content_hash: str
    head_bytes: bytes


@dataclass(frozen=True)
class _ByteRange:
    start: int
    end_inclusive: int

    @property
    def length(self) -> int:
        return self.end_inclusive - self.start + 1


class _ArtifactContentDriftError(HTTPException):
    """An artifact candidate differs from its recorded content identity."""


class _ArtifactPurgedOrMovedError(HTTPException):
    """An artifact candidate no longer exists at its recorded location."""


def _artifact_content_drift_http(
    artifact: RunOutputArtifact,
    *,
    actual_size_bytes: int,
) -> HTTPException:
    return _ArtifactContentDriftError(
        status_code=409,
        detail={
            "error_type": "artifact_content_drift",
            "path_or_uri": artifact.path_or_uri,
            "expected_size_bytes": artifact.size_bytes,
            "actual_size_bytes": actual_size_bytes,
            "expected_content_hash": artifact.content_hash,
        },
    )


def _reject_artifact_content_drift(
    artifact: RunOutputArtifact,
    *,
    actual_size_bytes: int,
    actual_content_hash: str,
) -> None:
    if actual_size_bytes != artifact.size_bytes or actual_content_hash != artifact.content_hash:
        raise _artifact_content_drift_http(
            artifact,
            actual_size_bytes=actual_size_bytes,
        )


def _artifact_purged_or_moved_http(artifact: RunOutputArtifact) -> HTTPException:
    return _ArtifactPurgedOrMovedError(
        status_code=410,
        detail={
            "error_type": "artifact_purged_or_moved",
            "path_or_uri": artifact.path_or_uri,
        },
    )


def _resolved_allowed_artifact_paths(
    artifact: RunOutputArtifact,
    *,
    data_dir: str | Path,
    session_id: str | None,
    object_store_error_type: str,
) -> tuple[Path, ...]:
    fs_paths = filesystem_path_candidates(artifact.path_or_uri)
    if fs_paths is None:
        raise HTTPException(
            status_code=415,
            detail={
                "error_type": object_store_error_type,
                "path_or_uri": artifact.path_or_uri,
            },
        )

    allowed = allowed_sink_directories(str(data_dir), session_id=session_id)
    resolved_paths: list[Path] = []
    seen_paths: set[Path] = set()
    for fs_path in fs_paths:
        try:
            resolved = fs_path.resolve()
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail={"error_type": "artifact_path_resolution_failed"},
            ) from exc
        if resolved in seen_paths:
            continue
        if any(resolved.is_relative_to(base) for base in allowed):
            resolved_paths.append(resolved)
            seen_paths.add(resolved)

    if not resolved_paths:
        raise HTTPException(
            status_code=403,
            detail={
                "error_type": "output_path_outside_allowlist",
                "path_or_uri": artifact.path_or_uri,
            },
        )
    return tuple(resolved_paths)


def _unlink_path(path: Path) -> None:
    path.unlink(missing_ok=True)


def _download_content_disposition(filename: str) -> str:
    quoted = quote(filename, safe="")
    if quoted != filename:
        return f"attachment; filename*=utf-8''{quoted}"
    return f'attachment; filename="{filename}"'


def _range_not_satisfiable_http(size_bytes: int) -> HTTPException:
    return HTTPException(
        status_code=416,
        detail={"error_type": "range_not_satisfiable"},
        headers={"Content-Range": f"bytes */{size_bytes}"},
    )


def _parse_single_range(range_header: str | None, *, size_bytes: int) -> _ByteRange | None:
    if range_header is None:
        return None
    if not range_header.startswith("bytes=") or "," in range_header:
        raise _range_not_satisfiable_http(size_bytes)

    range_spec = range_header.removeprefix("bytes=")
    start_raw, separator, end_raw = range_spec.partition("-")
    if separator == "":
        raise _range_not_satisfiable_http(size_bytes)

    try:
        if start_raw == "":
            suffix_length = int(end_raw)
            if suffix_length <= 0:
                raise ValueError
            start = max(size_bytes - suffix_length, 0)
            end_inclusive = size_bytes - 1
        else:
            start = int(start_raw)
            end_inclusive = size_bytes - 1 if end_raw == "" else int(end_raw)
    except ValueError:
        raise _range_not_satisfiable_http(size_bytes) from None

    if size_bytes <= 0 or start < 0 or end_inclusive < start or start >= size_bytes:
        raise _range_not_satisfiable_http(size_bytes)

    return _ByteRange(
        start=start,
        end_inclusive=min(end_inclusive, size_bytes - 1),
    )


@trust_boundary(
    tier=3,
    source="the optional client-supplied HTTP Range request header on the artefact download endpoint; "
    "clients may omit it, and any present value is attacker-controlled text",
    source_param="request",
    suppresses=("R1",),
    invariant="returns None when the client sent no Range header, and raises HTTPException (416 "
    "range_not_satisfiable) for any present header that is malformed or unsatisfiable against "
    "size_bytes; never fabricates or clamps a range from an unparsable header",
    test_ref="tests/unit/web/execution/test_outputs_routes.py::test_requested_byte_range_rejects_a_malformed_range_header",
    test_fingerprint="a4ad3768a999a76d9f242f4c8a881d6f6f2496740a23bd3369ae0f1a3d610934",
)
def _requested_byte_range(request: Request, *, size_bytes: int) -> _ByteRange | None:
    """Read the optional ``Range`` request header and parse it against ``size_bytes``.

    Absence of the header is a legal client choice and must become ``None``
    for the caller, so the read is a ``.get()`` on Tier-3 HTTP input rather
    than an assertion about an owned mapping. Every present value goes
    straight into :func:`_parse_single_range`, which rejects anything it
    cannot parse with a 416 rather than guessing an offset.
    """
    return _parse_single_range(request.headers.get("range"), size_bytes=size_bytes)


def _stream_temp_snapshot(path: Path, *, byte_range: _ByteRange | None = None) -> Iterator[bytes]:
    try:
        with path.open("rb") as source:
            remaining: int | None
            if byte_range is None:
                remaining = None
            else:
                source.seek(byte_range.start)
                remaining = byte_range.length

            while remaining is None or remaining > 0:
                read_size = _ARTIFACT_SNAPSHOT_CHUNK_SIZE if remaining is None else min(_ARTIFACT_SNAPSHOT_CHUNK_SIZE, remaining)
                chunk = source.read(read_size)
                if not chunk:
                    break
                if remaining is not None:
                    remaining -= len(chunk)
                yield chunk
    finally:
        _unlink_path(path)


class _TempSnapshotStreamingResponse(StreamingResponse):
    def __init__(
        self,
        snapshot_path: Path,
        *,
        headers: Mapping[str, str],
        status_code: int = 200,
        byte_range: _ByteRange | None = None,
    ) -> None:
        self._snapshot_path = snapshot_path
        super().__init__(
            _stream_temp_snapshot(snapshot_path, byte_range=byte_range),
            status_code=status_code,
            media_type="application/octet-stream",
            headers=headers,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            _unlink_path(self._snapshot_path)


def _copy_artifact_to_temp_snapshot(path: Path, snapshot_dir: Path, cleanup: ExitStack) -> _ArtifactFileSnapshot:
    digest = hashlib.sha256()
    size_bytes = 0
    temp_path: Path | None = None
    snapshot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with (
            path.open("rb") as source,
            tempfile.NamedTemporaryFile(
                "wb",
                prefix="elspeth-run-output-",
                suffix=".snapshot",
                delete=False,
                dir=snapshot_dir,
            ) as temp_file,
        ):
            temp_path = Path(temp_file.name)
            cleanup.callback(_unlink_path, temp_path)
            while chunk := source.read(_ARTIFACT_SNAPSHOT_CHUNK_SIZE):
                size_bytes += len(chunk)
                digest.update(chunk)
                temp_file.write(chunk)
    except Exception:
        if temp_path is not None:
            _unlink_path(temp_path)
        raise

    assert temp_path is not None
    return _ArtifactFileSnapshot(
        path=temp_path,
        size_bytes=size_bytes,
        content_hash=digest.hexdigest(),
    )


async def _verified_artifact_file_snapshot(
    resolved: Path,
    artifact: RunOutputArtifact,
    *,
    snapshot_dir: Path,
    cleanup: ExitStack,
) -> _ArtifactFileSnapshot:
    try:
        snapshot = await run_stream_read_in_worker(_copy_artifact_to_temp_snapshot, resolved, snapshot_dir, cleanup)
    except FileNotFoundError:
        raise _artifact_purged_or_moved_http(artifact) from None

    try:
        _reject_artifact_content_drift(
            artifact,
            actual_size_bytes=snapshot.size_bytes,
            actual_content_hash=snapshot.content_hash,
        )
    except HTTPException:
        _unlink_path(snapshot.path)
        raise

    return snapshot


def _read_artifact_preview_head(path: Path, *, byte_cap: int) -> _ArtifactPreviewHeadSnapshot:
    digest = hashlib.sha256()
    total_size_bytes = 0
    head = bytearray()
    with path.open("rb") as source:
        while chunk := source.read(_ARTIFACT_SNAPSHOT_CHUNK_SIZE):
            total_size_bytes += len(chunk)
            digest.update(chunk)
            remaining_head_bytes = byte_cap - len(head)
            if remaining_head_bytes > 0:
                head.extend(chunk[:remaining_head_bytes])

    return _ArtifactPreviewHeadSnapshot(
        total_size_bytes=total_size_bytes,
        content_hash=digest.hexdigest(),
        head_bytes=bytes(head),
    )


async def _verified_artifact_preview_head(
    resolved: Path,
    artifact: RunOutputArtifact,
    *,
    byte_cap: int = DEFAULT_ARTIFACT_PREVIEW_BYTE_CAP,
) -> _ArtifactPreviewHeadSnapshot:
    try:
        snapshot = await run_sync_in_worker(_read_artifact_preview_head, resolved, byte_cap=byte_cap)
    except FileNotFoundError:
        raise _artifact_purged_or_moved_http(artifact) from None

    _reject_artifact_content_drift(
        artifact,
        actual_size_bytes=snapshot.total_size_bytes,
        actual_content_hash=snapshot.content_hash,
    )
    return snapshot


async def _verified_artifact_file_snapshot_from_candidates(
    artifact: RunOutputArtifact,
    *,
    data_dir: str | Path,
    session_id: str | None,
    snapshot_dir: Path,
    cleanup: ExitStack,
) -> tuple[Path, _ArtifactFileSnapshot]:
    candidates = _resolved_allowed_artifact_paths(
        artifact,
        data_dir=data_dir,
        session_id=session_id,
        object_store_error_type="object_store_artifact_not_streamable",
    )
    purged_error: HTTPException | None = None
    drift_error: HTTPException | None = None
    for resolved in candidates:
        try:
            snapshot = await _verified_artifact_file_snapshot(
                resolved,
                artifact,
                snapshot_dir=snapshot_dir,
                cleanup=cleanup,
            )
        except _ArtifactPurgedOrMovedError as exc:
            purged_error = exc
            continue
        except _ArtifactContentDriftError as exc:
            drift_error = exc
            continue
        return resolved, snapshot

    if drift_error is not None:
        raise drift_error
    if purged_error is not None:
        raise purged_error
    raise _artifact_purged_or_moved_http(artifact)


async def _verified_artifact_preview_head_from_candidates(
    artifact: RunOutputArtifact,
    *,
    data_dir: str | Path,
    session_id: str | None,
) -> tuple[Path, _ArtifactPreviewHeadSnapshot]:
    candidates = _resolved_allowed_artifact_paths(
        artifact,
        data_dir=data_dir,
        session_id=session_id,
        object_store_error_type="object_store_artifact_not_previewable",
    )
    purged_error: HTTPException | None = None
    drift_error: HTTPException | None = None
    for resolved in candidates:
        try:
            snapshot = await _verified_artifact_preview_head(resolved, artifact)
        except _ArtifactPurgedOrMovedError as exc:
            purged_error = exc
            continue
        except _ArtifactContentDriftError as exc:
            drift_error = exc
            continue
        return resolved, snapshot

    if drift_error is not None:
        raise drift_error
    if purged_error is not None:
        raise purged_error
    raise _artifact_purged_or_moved_http(artifact)


# ── Ownership verification helpers ────────────────────────────────────
#
# Session-ownership verification lives in ``web/sessions/ownership.py`` as
# ``verify_session_ownership`` so ``execution/routes.py`` and
# ``audit_readiness/routes.py`` share a single IDOR-safe implementation.
# Run-ownership verification remains here — only execution/ runs care.


async def _existing_keyed_execution(
    service: SessionServiceProtocol, session_id: UUID, state_id: UUID | None, run_id: UUID | None
) -> dict[str, str] | None:
    if run_id is None:
        return None
    run = await service.find_run(run_id)
    if run is None:
        return None
    if run.session_id != session_id or run.id != run_id:
        raise contract_errors.AuditIntegrityError("Keyed run does not belong to its derived session identity")
    if run.state_id != state_id:
        raise HTTPException(
            status_code=409,
            detail={"error_type": "execution_key_conflict", "detail": "This execution key already identifies a different revision."},
        )
    return {"run_id": str(run.id)}


async def _verify_run_ownership(run_id: UUID, user: UserIdentity, request: Request) -> RunRecord:
    """Verify the run exists and belongs to the current user's session.

    Looks up the run's parent session and checks ownership.
    Returns 404 (not 403) to avoid leaking run existence (IDOR).
    Returns the verified run record so callers can scope further checks
    (e.g. the per-session sink allowlist, elspeth-bdc17cfdb1) to the
    run's owning session without a second lookup.
    """
    session_service: SessionServiceProtocol = request.app.state.session_service
    settings: WebSettings = request.app.state.settings
    try:
        # A row that cannot be read keeps the general integrity answer here: its owner is not known yet.
        run = await session_service.get_run(run_id)
    except RunNotFoundError:
        raise HTTPException(status_code=404, detail="Run not found") from None

    try:
        session = await session_service.get_session(run.session_id)
    except SessionNotFoundError:
        raise HTTPException(status_code=404, detail="Run not found") from None

    if session.archived_at is not None or session.user_id != user.user_id or session.auth_provider_type != settings.auth_provider:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


def _run_not_found_http() -> HTTPException:
    """Canonical IDOR-safe not-found response for run-scoped routes."""
    return HTTPException(status_code=404, detail="Run not found")


class _RunStatusNotFoundError(Exception):
    """Run disappeared between ownership verification and status projection."""


class _RunStatusIntegrityError(Exception):
    """Run status accounting projection failed internal integrity validation."""


@dataclass(frozen=True, slots=True)
class _LoadedRunStatus:
    """Run status projection paired with the exact session-row snapshot used to build it."""

    response: RunStatusResponse
    record: RunRecord


def _run_integrity_http(exc: ValidationError | _RunStatusIntegrityError) -> HTTPException:
    detail: dict[str, Any] = {
        "code": "run_integrity_error",
        # "detail" (not "message"): parseResponse (frontend/src/api/client.ts)
        # reads nestedDetail.detail as the human-readable string, with no
        # "message" fallback; keeps this site in shape-lockstep with
        # _run_accounting_integrity_http in sessions/routes/_helpers.py.
        "detail": "Run status failed internal accounting validation.",
    }
    if isinstance(exc, ValidationError):
        detail["validation_errors"] = exc.errors(include_url=False, include_context=False, include_input=False)
    else:
        detail["error"] = str(exc)
    return HTTPException(status_code=500, detail=detail)


async def _load_run_status_snapshot_with_accounting(
    run_id: UUID,
    *,
    app: Any,
    service: ExecutionService,
) -> _LoadedRunStatus:
    """Load run status with Landscape-derived accounting when a run has audit data."""
    session_service: SessionServiceProtocol = app.state.session_service
    try:
        run_record = await session_service.get_run(run_id)
    except RunNotFoundError as exc:
        raise _RunStatusNotFoundError from exc

    accounting = None
    notice = None
    if run_record.landscape_run_id:
        ids = (run_record.landscape_run_id,)
        terminal, active = (ids, ()) if run_record.status in RUN_STATUS_TERMINAL_VALUES else ((), ids)
        try:
            accounting_batch = await run_sync_in_worker(
                load_run_accounting_for_settings,
                app.state.settings,
                terminal,
                *active,
            )
            notice = accounting_batch.notice_for(run_record.landscape_run_id)
        except ValueError as exc:
            raise _RunStatusIntegrityError(str(exc)) from exc
        if run_record.landscape_run_id in accounting_batch.corrupt:
            # Single-run surface: the explicit integrity status IS the
            # structured per-run error envelope. The loader no longer raises,
            # so the corruption marker must be converted here — silently
            # dropping accounting would present the corrupt run as a run
            # with no projection at all (elspeth-d5578ccd98).
            corruption = accounting_batch.corrupt[run_record.landscape_run_id]
            raise _RunStatusIntegrityError(
                f"Landscape accounting for run {run_record.landscape_run_id!r} failed integrity validation: "
                + "; ".join(corruption.violations)
            )
        if run_record.landscape_run_id in accounting_batch.accounting:
            accounting = accounting_batch.accounting[run_record.landscape_run_id]

    status = await service.get_status(run_id, accounting=accounting, run_record=run_record)
    if notice:
        status = RunStatusResponse(**(dict(status) | {"resume_notice": notice}))
    return _LoadedRunStatus(response=status, record=run_record)


async def _load_run_status_with_accounting(
    run_id: UUID,
    *,
    app: Any,
    service: ExecutionService,
) -> RunStatusResponse:
    """Load run status with accounting, returning only the public status response."""
    loaded = await _load_run_status_snapshot_with_accounting(run_id, app=app, service=service)
    return loaded.response


def _build_terminal_run_event(current: RunStatusResponse, *, cancelled_run_record: RunRecord | None = None) -> RunEvent:
    """Synthesize a terminal RunEvent from authoritative run status.

    ``current`` comes from our session database and is therefore Tier 1.
    Impossible terminal states must raise rather than degrade into
    partial client-visible payloads.

    Phase 2.2 (elspeth-0de989c56d): the operator-completion subset
    (``completed``, ``completed_with_failures``, ``empty``) all map to the
    SSE ``event_type="completed"`` envelope; the operator-completion status
    travels in the ``CompletedData.status`` discriminator so the frontend
    can render the widened taxonomy without re-deriving from row counts.
    """
    completion_status = current.status
    if completion_status == "completed" or completion_status == "completed_with_failures" or completion_status == "empty":
        if current.landscape_run_id is None:
            raise RuntimeError(f"Completed run {current.run_id} has no landscape_run_id — Tier 1 anomaly (audit trail incomplete)")
        if current.accounting is None:
            raise RuntimeError(f"Completed run {current.run_id} has no accounting — Tier 1 anomaly (audit trail incomplete)")
        try:
            payload: CompletedData | FailedData | CancelledData = CompletedData(
                status=completion_status,
                accounting=current.accounting,
                landscape_run_id=current.landscape_run_id,
            )
        except ValidationError as exc:
            raise RuntimeError(
                f"Completed run {current.run_id} failed CompletedData validation — Tier 1 anomaly (audit trail inconsistent): {exc}"
            ) from exc
        event_type: RunEventType = "completed"
    elif current.status == "failed":
        if current.error is None:
            raise RuntimeError(f"Failed run {current.run_id} has no error message — Tier 1 anomaly (error column NULL on terminal failure)")
        payload = FailedData(
            detail=current.error,
            node_id=None,
        )
        event_type = "failed"
    elif current.status == "cancelled":
        if current.accounting is not None:
            payload = CancelledData(
                source_rows_processed=current.accounting.source.rows_processed,
                tokens_succeeded=current.accounting.tokens.succeeded,
                tokens_failed=current.accounting.tokens.failed,
                tokens_quarantined=current.accounting.routing.quarantined,
                tokens_routed_success=current.accounting.routing.routed_success,
                tokens_routed_failure=current.accounting.routing.routed_failure,
            )
        else:
            if cancelled_run_record is None:
                raise RuntimeError(
                    f"Cancelled run {current.run_id} has no accounting and no RunRecord counters — "
                    f"Tier 1 anomaly (cancellation replay cannot be reconstructed)"
                )
            if str(cancelled_run_record.id) != current.run_id:
                raise RuntimeError(
                    f"Cancelled replay RunRecord mismatch: status run {current.run_id} received counters for run {cancelled_run_record.id}"
                )
            if cancelled_run_record.status != "cancelled":
                raise RuntimeError(f"Cancelled replay RunRecord status mismatch for run {current.run_id}: {cancelled_run_record.status!r}")
            payload = CancelledData(
                source_rows_processed=cancelled_run_record.rows_processed,
                tokens_succeeded=cancelled_run_record.rows_succeeded,
                tokens_failed=cancelled_run_record.rows_failed,
                tokens_quarantined=cancelled_run_record.rows_quarantined,
                tokens_routed_success=cancelled_run_record.rows_routed_success,
                tokens_routed_failure=cancelled_run_record.rows_routed_failure,
            )
        event_type = "cancelled"
    else:
        raise RuntimeError(f"_build_terminal_run_event called for non-terminal status {current.status!r}")

    timestamp = current.finished_at or current.started_at
    if timestamp is None:
        raise RuntimeError(f"Terminal run {current.run_id} has no timestamps — Tier 1 anomaly (both finished_at and started_at are NULL)")
    return RunEvent(
        run_id=current.run_id,
        timestamp=timestamp,
        event_type=event_type,
        data=payload,
    )


def _run_event_from_record(record: RunEventRecord) -> RunEvent:
    return record.replay()


def _counted(label: str, count: int) -> str:
    """Return a small English count phrase."""
    if count == 1:
        return f"1 {label}"
    return f"{count} {label}s"


def _summarize_counts(prefix: str, counts: Mapping[Any, int]) -> str | None:
    """Render snapshot counts without implying hidden progress."""
    if not counts:
        return None
    details = ", ".join(f"{name}={count}" for name, count in sorted(counts.items()))
    return f"{prefix} include {details}."


def _diagnostics_evidence(diagnostics: RunDiagnosticsResponse) -> list[str]:
    """Build plain-English evidence from the visible diagnostics snapshot."""
    evidence: list[str] = []
    if diagnostics.cancel_requested:
        evidence.append("Cancellation has been requested; active work is draining toward a terminal cancelled status.")
    token_count = diagnostics.summary.token_count
    if token_count > 0:
        evidence.append(f"{_counted('token', token_count)} {'is' if token_count == 1 else 'are'} visible in the runtime trace.")
        if diagnostics.summary.preview_truncated:
            evidence.append(f"The preview is limited to the first {_counted('token', diagnostics.summary.preview_limit)}.")

    state_summary = _summarize_counts("Node states", diagnostics.summary.state_counts)
    if state_summary is not None:
        evidence.append(state_summary)

    operation_summary = _summarize_counts("Operation records", diagnostics.summary.operation_counts)
    if operation_summary is not None:
        evidence.append(operation_summary)

    for artifact in diagnostics.artifacts[:3]:
        evidence.append(f"Saved output is visible at {artifact.path_or_uri}.")
    if len(diagnostics.artifacts) > 3:
        additional_artifacts = len(diagnostics.artifacts) - 3
        evidence.append(
            f"{_counted('additional saved output', additional_artifacts)} {'is' if additional_artifacts == 1 else 'are'} visible."
        )

    if diagnostics.summary.latest_activity_at is not None:
        evidence.append(f"Latest recorded activity is {diagnostics.summary.latest_activity_at.isoformat()}.")

    if not evidence:
        evidence.append("No tokens, operations, or saved outputs are visible yet.")
    return evidence


def _fallback_diagnostics_working_view(
    explanation: str,
    diagnostics: RunDiagnosticsResponse,
) -> RunDiagnosticsWorkingView:
    """Synthesize a working view when the LLM returns plain text."""
    has_runtime_records = bool(
        diagnostics.summary.token_count or diagnostics.summary.state_counts or diagnostics.summary.operation_counts or diagnostics.artifacts
    )
    if diagnostics.artifacts:
        headline = "The run has produced saved output"
    elif diagnostics.cancel_requested:
        headline = "Cancellation requested"
    elif has_runtime_records:
        headline = "Runtime records are updating"
    else:
        headline = "No runtime records are visible yet"

    if explanation.strip():
        meaning = explanation.strip()
    elif diagnostics.cancel_requested:
        meaning = "The server has received the cancel request and is waiting for active work to stop."
    elif has_runtime_records:
        meaning = "The run has visible runtime records, so the server is doing work beyond showing the spinner."
    else:
        meaning = "The run may still be setting up; no bounded runtime records are visible in Landscape yet."

    next_steps: list[str] = []
    if diagnostics.artifacts:
        next_steps.append("Check the saved output path when the run completes.")
    if diagnostics.run_status in RUN_STATUS_NON_TERMINAL_VALUES:
        next_steps.append("Refresh diagnostics if the visible evidence does not change soon.")

    return RunDiagnosticsWorkingView(
        headline=headline,
        evidence=_diagnostics_evidence(diagnostics),
        meaning=meaning,
        next_steps=next_steps,
    )


def _strip_json_code_fence(text: str) -> str:
    """Accept fenced JSON defensively while the prompt still forbids it."""
    lines = text.strip().splitlines()
    if len(lines) >= 3 and lines[0].strip().startswith("```") and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1]).strip()
    return text.strip()


def _parse_run_diagnostics_working_view(
    explanation: str,
    diagnostics: RunDiagnosticsResponse,
) -> tuple[str, RunDiagnosticsWorkingView]:
    """Parse the composer JSON response, falling back to visible evidence."""
    stripped = explanation.strip()
    try:
        working_view = RunDiagnosticsWorkingView.model_validate_json(_strip_json_code_fence(stripped))
    except ValidationError:
        return stripped, _fallback_diagnostics_working_view(stripped, diagnostics)
    return working_view.meaning, working_view


# ── Router ─────────────────────────────────────────────────────────────


def create_execution_router() -> APIRouter:
    """Create the execution router with REST + WebSocket endpoints."""
    router = APIRouter(tags=["execution"])

    # ── Session-scoped endpoints (validate, execute) ──────────────────

    @router.post(
        "/api/sessions/{session_id}/validate",
        response_model=ValidationResult,
    )
    async def validate_session_pipeline(
        session_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        state_id: UUID | None = None,
        service: ExecutionService = Depends(_get_execution_service),  # noqa: B008
        session_service: SessionServiceProtocol = Depends(_get_session_service),  # noqa: B008
    ) -> ValidationResult:
        """Dry-run validation using real engine code paths.

        Before delegating, both arms run the backend surfacer in repair mode
        over the session's newest state (elspeth-03f5728c33): a
        compose that dies after persisting its mutating turn (deferred
        cancellation, convergence timeout, plugin crash) never reaches the
        finalize surfacer, leaving pending interpretation requirements with
        zero event rows — validation then blocks on interpretation_review
        while the review list renders empty, with nothing the user can
        resolve. The repair pass is idempotent and touches only sites with no
        evidence in any resolution status, so it is a no-op on every state a
        finalize already surfaced.
        """
        await verify_session_ownership(session_id, user, request)
        interpretation_surfacing = request.app.state.interpretation_surfacing
        lease = await SessionOperationLease.acquire(
            session_service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.BLOB_READ,
            owner_instance_id=session_service.session_operation_owner_instance_id,
            lease_seconds=session_service.session_operation_lease_seconds,
        )
        try:
            if state_id is None:
                current_record = await session_service.get_current_state(session_id)
                if current_record is not None:
                    await interpretation_surfacing.surface_pending_interpretation_reviews(
                        state_from_committed_record(current_record),
                        session_id=str(session_id),
                        current_state_id=str(current_record.id),
                        only_missing_evidence=True,
                        session_operation_context=lease.context,
                    )
                return await service.validate(
                    session_id,
                    session_operation_context=lease.context,
                    user_id=user.user_id,
                )
            # Check ownership before reading a saved state; an unreadable owned
            # row is an integrity failure, not a missing one.
            try:
                state_record = await session_service.get_state(state_id, visible_session_id=session_id)
            except CompositionStateNotFoundError as exc:
                raise HTTPException(status_code=404, detail="State not found") from exc
            # The web UI always validates by explicit state_id (executionStore
            # passes the loaded head), so the head gets the same repair pass as
            # in the None arm above, under the same BLOB_READ lease. An older
            # version is validated as it stands: its reviews are not the newest
            # draft's, and nothing is decided or carded for that one here.
            composition_state = state_from_committed_record(state_record)
            current_record = await session_service.get_current_state(session_id)
            if current_record is not None and current_record.id == state_record.id:
                await interpretation_surfacing.surface_pending_interpretation_reviews(
                    composition_state,
                    session_id=str(session_id),
                    current_state_id=str(state_record.id),
                    only_missing_evidence=True,
                    session_operation_context=lease.context,
                )
            return await service.validate_state(
                composition_state,
                session_operation_context=lease.context,
                user_id=user.user_id,
                session_id=session_id,
                completion_gates=parse_completion_gates(state_record.composer_meta),
            )
        finally:
            close_error: BaseExceptionGroup[BaseException] | None = None
            try:
                await lease.close()
            except BaseExceptionGroup as error:
                close_error = error
            if close_error is not None:
                with preserve_http_exception_context(close_error):
                    raise reduce_for_http(close_error, method=request.method, route=http_route_template(request))

    @router.post(
        "/api/sessions/{session_id}/execute",
        status_code=202,
        response_model=ExecuteResponse,
        responses={
            409: {
                "description": (
                    "Execution conflicts with current state. For execution_admission_busy, retry the same key and revision. "
                    "execution_key_conflict means the key already identifies a different revision."
                ),
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["detail"],
                            "properties": {
                                "detail": {"anyOf": [{"type": "object"}, {"type": "string"}]},
                                "error_type": {"type": "string"},
                            },
                        }
                    }
                },
            },
            422: {
                "description": "The request or workflow is invalid. execution_key_requires_state_id requires a pinned state_id.",
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["detail"],
                            "properties": {
                                "detail": {
                                    "anyOf": [{"type": "array", "items": {"type": "object"}}, {"type": "object"}, {"type": "string"}]
                                },
                            },
                        }
                    }
                },
            },
            428: {
                "model": ExecutionAcknowledgementRequired,
                "description": "Display the indicated risk and resubmit the reviewed revision with its acknowledgement token.",
            },
        },
    )
    async def execute_pipeline(
        session_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        state_id: UUID | None = None,
        execute_request: ExecuteRequest | None = Body(default=None),  # noqa: B008
        service: ExecutionService = Depends(_get_execution_service),  # noqa: B008
        session_service: SessionServiceProtocol = Depends(_get_session_service),  # noqa: B008
    ) -> dict[str, str]:
        """Start a background pipeline run. Returns run_id immediately.

        RunAlreadyActiveError propagates to the app-level exception handler
        (Seam Contract D) which returns the canonical 409 envelope:
        {"detail": str(exc), "error_type": "run_already_active"}.
        """
        await verify_session_ownership(session_id, user, request)
        settings: WebSettings = request.app.state.settings
        fanout_ack_token = execute_request.fanout_ack_token if execute_request is not None else None
        secret_ack_token = execute_request.secret_ack_token if execute_request is not None else None
        key = execute_request.execution_key if execute_request is not None else None
        requested_run_id = None
        if key is not None:
            if state_id is None:
                raise HTTPException(
                    status_code=422,
                    detail={"error_type": "execution_key_requires_state_id", "detail": "Pin state_id when using an execution key."},
                )
            # Unkeyed runs use UUIDv4. The v5 ID and its pinned revision commit
            # together in the existing fenced run admission transaction.
            requested_run_id = uuid5(session_id, f"elspeth:execute:v1:{key}")
            replay = await _existing_keyed_execution(session_service, session_id, state_id, requested_run_id)
            if replay is not None:
                return replay
        try:
            obligation, lease = await acquire_execute_lease(
                session_service,
                request.app.state.execution_lease_release_registry,
                session_id=session_id,
            )
        except SessionOperationRecordDamagedError:
            # Nobody holds the session: there is nothing to try again for.
            raise
        except SessionOperationConflictError:
            # The owner may have admitted our run between the read and claim.
            replay = await _existing_keyed_execution(session_service, session_id, state_id, requested_run_id)
            if replay is not None:
                return replay
            if requested_run_id is not None:
                raise HTTPException(
                    status_code=409,
                    detail={"error_type": "execution_admission_busy", "detail": "Session busy. Retry with the same key and revision."},
                ) from None
            raise
        transferred = False
        request_cancellation: asyncio.CancelledError | None = None
        try:
            obligation.assert_business_dispatch(lease.context)
            # A previous holder may already have completed and released the
            # fence after our first read. Recheck under the acquired fence.
            replay = await _existing_keyed_execution(session_service, session_id, state_id, requested_run_id)
            if replay is not None:
                return replay
            run_id = await service.execute(
                session_id,
                state_id,
                session_operation_lease=lease,
                user_id=user.user_id,
                auth_provider_type=settings.auth_provider,
                fanout_ack_token=fanout_ack_token,
                secret_ack_token=secret_ack_token,
                requested_run_id=requested_run_id,
            )
            transferred = True
        except asyncio.CancelledError as error:
            request_cancellation = error
            raise
        except StateAccessError:
            # IDOR contract: the "state does not exist" and
            # "state belongs to another session" branches in the
            # service MUST surface here as byte-identical 404
            # responses.  Distinguishable ``detail`` strings would
            # let an authenticated attacker probe arbitrary UUIDs
            # against their own /execute and learn which ones exist
            # in OTHER users' sessions — the same oracle commit
            # e73a921a closed on ``send_message``.  If a future
            # refactor needs diagnostic precision, route it through
            # server-side audit/telemetry, never through the HTTP
            # response body.
            raise HTTPException(status_code=404, detail="State not found") from None
        except ExecutionApprovalRequired as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "error_type": exc.reason.value,
                    "detail": f"Run admission refused: {exc.reason.value}",
                    "binding": exc.binding.as_json(),
                },
            ) from exc
        except BlobNotFoundError:
            # IDOR contract (mirrors StateAccessError above): the
            # nonexistent-blob and cross-session-blob branches MUST
            # surface here as byte-identical 404 responses.  Before
            # this handler existed, nonexistent-blob propagated as a
            # 500 while cross-session-blob returned a 404 — the IDOR
            # status itself was a side channel.
            raise HTTPException(status_code=404, detail="Blob not found") from None
        except BlobSourcePathMismatchError as exc:
            # Tier 1 audit-integrity violation: composer-stored source
            # path diverges from the canonical blob storage_path.  The
            # exception carries both paths for operator triage; we log
            # them server-side but redact them from the HTTP response
            # because the path discloses internal storage layout to any
            # caller (including the LLM agent driving the composer in
            # an MCP context).
            # Per the logging-telemetry-policy skill §Logging Policy, slog is
            # permitted for audit-system failures.  Tier 1 corruption of
            # composition_states.source.options.path qualifies: the
            # audit row exists but its content is structurally invalid,
            # so neither audit (Landscape — not yet open for this run)
            # nor operational telemetry can capture the divergence.
            # slog is the only channel the operator can use to
            # correlate the redacted HTTP body with the actual paths.
            slog.error(
                "blob_source_path_mismatch",
                blob_id=exc.blob_id,
                session_id=exc.session_id,
                stored_path=exc.stored_path,
                canonical_path=exc.canonical_path,
            )
            public_detail = (
                "Composer-stored blob source path is not "
                "structurally valid for the bound blob.  This "
                "indicates a bug in composer persistence; the "
                "operator must investigate the captured "
                "composition state."
            )
            raise HTTPException(
                status_code=500,
                detail={
                    "error_type": "blob_source_path_mismatch",
                    "detail": public_detail,
                    "kind": "blob_source_path_mismatch",
                    "message": public_detail,
                },
            ) from exc
        except CompletionGateIntegrityError as exc:
            slog.error(
                "completion_gate_integrity_failure",
                session_id=exc.session_id,
                state_id=exc.state_id,
            )
            public_detail = "Persisted completion-gate facts failed integrity validation."
            raise HTTPException(
                status_code=500,
                detail={
                    "error_type": "completion_gate_integrity_failure",
                    "detail": public_detail,
                    "kind": "completion_gate_integrity_failure",
                    "message": public_detail,
                },
            ) from exc
        except ExecutionSecretApprovalRequired as exc:
            raise HTTPException(
                status_code=428,
                detail={
                    "error_type": SECRET_GUARD_ERROR_TYPE,
                    "detail": str(exc),
                    "secret_guard": exc.guard.to_dict(),
                },
            ) from exc
        except ExecutionFanoutGuardRequired as exc:
            raise HTTPException(
                status_code=428,
                detail={
                    "error_type": FANOUT_GUARD_ERROR_TYPE,
                    "detail": str(exc),
                    "fanout_guard": exc.guard.to_dict(),
                },
            ) from exc
        except SemanticContractViolationError as exc:
            # Structured 422 with the same payload shape /validate
            # surfaces. Status 422 (Unprocessable Entity) — the
            # request was syntactically valid but the composition
            # fails plugin-declared semantic contracts.
            raise HTTPException(
                status_code=422,
                detail={
                    "error_type": "semantic_contract_violation",
                    "detail": str(exc),
                    "kind": "semantic_contract_violation",
                    "errors": [
                        {
                            "component": entry.component,
                            "message": entry.message,
                            "severity": entry.severity,
                        }
                        for entry in exc.entries
                    ],
                    "semantic_contracts": [
                        {
                            "from_id": contract.from_id,
                            "to_id": contract.to_id,
                            "consumer_plugin": contract.consumer_plugin,
                            "producer_plugin": contract.producer_plugin,
                            "producer_field": contract.producer_field,
                            "consumer_field": contract.consumer_field,
                            "outcome": contract.outcome.value,
                            "requirement_code": contract.requirement.requirement_code,
                        }
                        for contract in exc.contracts
                    ],
                },
            ) from exc
        except UnresolvedInterpretationPlaceholderError as exc:
            # The banner lists every open site without parsing the message.
            pending_detail = interpretation_review_http_detail(exc.sites, retry="execute")
            if exc.needs_shield_edit:
                pending_detail["detail"] = (
                    "The safety settings changed after this pipeline was saved. Ask Composer to update the pipeline description, "
                    "then acknowledge the prompt shield card before running."
                )
            raise HTTPException(
                status_code=422,
                detail={
                    "error_type": pending_detail["error_type"],
                    "detail": pending_detail["detail"],
                    "kind": "interpretation_placeholder_unresolved",
                    "message": pending_detail["detail"],
                    "placeholders": pending_detail["placeholders"],
                    "interpretation_sites": [
                        {
                            "component_id": site.component_id,
                            "component_type": site.component_type,
                            "kind": site.kind.value,
                            "user_term": site.user_term,
                        }
                        for site in exc.sites
                    ],
                },
            ) from exc
        except PipelineValidationError as exc:
            # Fail-closed pre-run validation: the composed pipeline failed the
            # dry-run validate_pipeline BEFORE any run was created. 422 mirrors the
            # SemanticContractViolationError precedent (syntactically valid request,
            # non-executable composition). The structured ``errors`` mirror the /validate
            # ValidationResult.errors shape so the frontend banner needs no string parsing.
            raise pipeline_validation_http_exception(exc) from exc
        except PromptFileReviewStale as exc:
            raise HTTPException(
                status_code=422,
                detail={"error_type": exc.error_code, "kind": exc.error_code, "detail": str(exc)},
            ) from exc
        except ExecutionReadinessError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "error_type": "execution_not_ready",
                    "detail": "Pipeline is not ready for execution.",
                    "kind": "execution_not_ready",
                    "blockers": [blocker.model_dump() for blocker in exc.blockers],
                },
            ) from exc
        except (InterpretationReviewCapacityError, InterpretationReviewIntegrityError) as exc:
            raise interpretation_review_http_exception(exc, operation="execute") from exc
        except (LiteralCredentialEnvelopeRefused, EnvironmentReferenceEnvelopeRefused) as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "error_type": exc.reason.value,
                    "detail": "The pipeline contains content that cannot be saved for execution.",
                },
            ) from None
        except ExecuteRequestValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except NoCompositionStateError:
            # An unpinned execute found no checkpoint in the owned session.
            raise HTTPException(status_code=404, detail="State not found") from None
        finally:
            if not transferred and not obligation.completion_required:
                await _close_execute_lease_before_transfer(lease, cancellation=request_cancellation, primary=sys.exception())
        return {"run_id": str(run_id)}

    # ── Run-scoped endpoints (status, cancel, results) ────────────────

    @router.get(
        "/api/runs/{run_id}",
        response_model=RunStatusResponse,
    )
    async def get_run_status(
        run_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        service: ExecutionService = Depends(_get_execution_service),  # noqa: B008
    ) -> RunStatusResponse:
        """Return current run status."""
        await _verify_run_ownership(run_id, user, request)
        try:
            status = await _load_run_status_with_accounting(run_id, app=request.app, service=service)
        except _RunStatusNotFoundError:
            raise _run_not_found_http() from None
        except (ValidationError, _RunStatusIntegrityError) as exc:
            raise _run_integrity_http(exc) from exc
        if status.status in RUN_STATUS_TERMINAL_VALUES and status.landscape_run_id is not None and status.discard_summary is None:
            from elspeth.web.execution.discard_summary import load_discard_summaries_for_settings

            discard_summaries = await run_sync_in_worker(
                load_discard_summaries_for_settings,
                request.app.state.settings,
                (status.landscape_run_id,),
            )
            if status.landscape_run_id in discard_summaries:
                # NOT model_copy(update=...): that bypasses validators, and
                # this attach is exactly where the accounting/discard-summary
                # reconciliation invariant must fire (elspeth-43f52d69a4).
                try:
                    status = revalidated_with_discard_summary(status, discard_summaries[status.landscape_run_id])
                except ValidationError as exc:
                    raise _run_integrity_http(exc) from exc
        return status

    @router.get(
        "/api/runs/{run_id}/diagnostics",
        response_model=RunDiagnosticsResponse,
    )
    async def get_run_diagnostics(
        run_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        limit: int = Query(50, ge=1, le=100),
        service: ExecutionService = Depends(_get_execution_service),  # noqa: B008
    ) -> RunDiagnosticsResponse:
        """Return a bounded Landscape diagnostics snapshot for a run."""
        await _verify_run_ownership(run_id, user, request)
        try:
            status = await _load_run_status_with_accounting(run_id, app=request.app, service=service)
        except _RunStatusNotFoundError:
            raise _run_not_found_http() from None
        except (ValidationError, _RunStatusIntegrityError) as exc:
            raise _run_integrity_http(exc) from exc

        # Raw link, not the ``or status.run_id`` fallback: the loader needs
        # ``None`` to mean "never admitted to Landscape" so a missing store
        # file for a linked run raises instead of reading as a clean run
        # (elspeth-1d24bb0d96).
        try:
            return await run_sync_in_worker(
                load_run_diagnostics_for_settings,
                request.app.state.settings,
                run_id=status.run_id,
                landscape_run_id=status.landscape_run_id,
                run_status=status.status,
                cancel_requested=status.cancel_requested,
                limit=limit,
            )
        except RunDiagnosticsAuditUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error_type": "run_diagnostics_audit_unavailable",
                    "landscape_run_id": exc.landscape_run_id,
                    "audit_location": exc.audit_location,
                },
            ) from exc

    @router.post(
        "/api/runs/{run_id}/diagnostics/evaluate",
        response_model=RunDiagnosticsEvaluationResponse,
    )
    async def evaluate_run_diagnostics(
        run_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        limit: int = Query(50, ge=1, le=100),
        service: ExecutionService = Depends(_get_execution_service),  # noqa: B008
    ) -> RunDiagnosticsEvaluationResponse:
        """Ask the configured LLM to explain the current diagnostics snapshot."""
        run = await _verify_run_ownership(run_id, user, request)
        rate_limiter = await get_rate_limiter(request)
        await rate_limiter.check(user.user_id)
        try:
            status = await _load_run_status_with_accounting(run_id, app=request.app, service=service)
        except _RunStatusNotFoundError:
            raise _run_not_found_http() from None
        except (ValidationError, _RunStatusIntegrityError) as exc:
            raise _run_integrity_http(exc) from exc

        # Same raw-link contract as GET /diagnostics above: a linked run with
        # a missing store must 503 here too, BEFORE any LLM evaluation runs
        # against a projection that would misreport evidence loss as a clean
        # run (elspeth-1d24bb0d96).
        try:
            diagnostics = await run_sync_in_worker(
                load_run_diagnostics_for_settings,
                request.app.state.settings,
                run_id=status.run_id,
                landscape_run_id=status.landscape_run_id,
                run_status=status.status,
                cancel_requested=status.cancel_requested,
                limit=limit,
            )
        except RunDiagnosticsAuditUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error_type": "run_diagnostics_audit_unavailable",
                    "landscape_run_id": exc.landscape_run_id,
                    "audit_location": exc.audit_location,
                },
            ) from exc

        composer: ComposerService = request.app.state.composer_service
        settings: WebSettings = request.app.state.settings
        recorder = BufferingRecorder()
        audit_authority = RunDiagnosticsAuditAuthority(
            run_id=run.id,
            session_id=run.session_id,
            state_id=run.state_id,
        )

        async def _persist_diagnostics_llm_calls(*, plugin_crash_pending: bool) -> None:
            # elspeth-0fcf68d50f: diagnostics audit rows land in the same
            # per-session ``chat_messages`` sequence the compose loop
            # writes, so serialize on the same per-session compose lock the
            # freeform route holds. The lock wraps ONLY this persist
            # step — never the LLM call above — so a slow diagnostics
            # evaluation cannot starve an in-flight compose turn, and the
            # lock order (compose lock, then the service's internal
            # session write lock inside the persist) matches every
            # compose-route writer, so no inverted-order deadlock exists.
            # The write itself re-proves ``audit_authority`` durably in
            # the same transaction as the insert.
            compose_lock = await _get_session_compose_lock_registry(request).get_lock(str(run.session_id))
            async with compose_lock:
                await _persist_run_diagnostics_llm_calls(
                    request.app.state.session_service,
                    audit_authority,
                    recorder.llm_calls,
                    plugin_crash_pending=plugin_crash_pending,
                )

        try:
            session_service: SessionServiceProtocol = request.app.state.session_service
            async with await SessionOperationLease.acquire(
                session_service.session_operation_authority,
                session_id=run.session_id,
                operation_kind=SessionOperationKind.COMPOSE,
                owner_instance_id=session_service.session_operation_owner_instance_id,
                lease_seconds=session_service.session_operation_lease_seconds,
            ) as diagnostics_lease:
                coordinator = RequiredWorkCoordinator(
                    RequiredWorkAuthority(RequiredAuthorityKind.SYNCHRONOUS_COMPOSE, diagnostics_lease.context, invocation_id=str(uuid4()))
                )
                owner = ProviderInvocationOwner(
                    service=session_service, required_work=RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN)
                )
                try:
                    explanation = await composer.explain_run_diagnostics(
                        llm_safe_diagnostics_snapshot(diagnostics),
                        recorder=recorder,
                        session_operation_context=diagnostics_lease.context,
                        provider_custody=owner.mint(ProviderInvocationFamily.PRIMARY),
                    )
                finally:
                    coordinator.assert_completed()
        except PromptGuardRefused as exc:
            await _persist_diagnostics_llm_calls(plugin_crash_pending=True)
            raise HTTPException(status_code=exc.http_status, detail=exc.to_payload()) from exc
        except _BadRequestLLMError as exc:
            await _persist_diagnostics_llm_calls(plugin_crash_pending=True)
            # Provider rejected the request (400-class). Carrier exposes
            # `provider_detail` / `provider_status_code` precisely because
            # `str(exc)` is redacted to the class-name wrap. Delegate to
            # `_litellm_error_detail` — the same helper sessions routes use
            # — so the staging-debug surface is symmetric across endpoints.
            raise HTTPException(
                status_code=502,
                detail=_litellm_error_detail(
                    "run_diagnostics_explanation_failed",
                    exc,
                    expose_provider_error=settings.composer_expose_provider_errors,
                ),
            ) from exc
        except ComposerAdmissionRefused as exc:
            await _persist_diagnostics_llm_calls(plugin_crash_pending=True)
            if isinstance(exc, CredentialMaterialRefused):
                raise HTTPException(status_code=422, detail=exc.to_payload()) from exc
            raise HTTPException(
                status_code=403,
                detail={"error_type": "composer_admission_refused", "failure_code": "admission_refused", "detail": str(exc)},
            ) from exc
        except ComposerServiceError as exc:
            await _persist_diagnostics_llm_calls(plugin_crash_pending=True)
            raise HTTPException(
                status_code=502,
                detail={"error_type": "run_diagnostics_explanation_failed", "detail": str(exc)},
            ) from exc
        except BaseException as error:
            await _persist_diagnostics_llm_calls(plugin_crash_pending=True)
            unwind_error = error
        else:
            try:
                await _persist_diagnostics_llm_calls(plugin_crash_pending=False)
            except RunDiagnosticsAuthorityLostError as lost:
                # Custody moved (run/session/state binding no longer holds)
                # before the audit row could land. Refuse to hand back an
                # unaudited explanation — audit rows are the product here.
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error_type": "run_diagnostics_audit_authority_lost",
                        "detail": (
                            f"Run diagnostics audit authority lost ({lost.reason}); the explanation was discarded because its audit row could not be written."
                        ),
                    },
                ) from lost

            explanation, working_view = _parse_run_diagnostics_working_view(explanation, diagnostics)
            return RunDiagnosticsEvaluationResponse(
                run_id=status.run_id,
                generated_at=datetime.now(UTC),
                explanation=explanation,
                working_view=working_view,
            )

        with preserve_http_exception_context(unwind_error):
            raise reduce_for_http(
                unwind_error,
                method=request.method,
                route=http_route_template(request),
            )

    @router.post("/api/runs/{run_id}/cancel")
    async def cancel_run(
        run_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        service: ExecutionService = Depends(_get_execution_service),  # noqa: B008
    ) -> dict[str, str | bool]:
        """Cancel a run. Idempotent on terminal runs. 409 when the request is stored and a damaged record keeps it waiting."""
        await _verify_run_ownership(run_id, user, request)
        try:
            await service.cancel(run_id, user=user)
            status = await _load_run_status_with_accounting(run_id, app=request.app, service=service)
        except DamagedRunRecordError as damage:
            session_service: SessionServiceProtocol = request.app.state.session_service
            run = await session_service.get_run(run_id)
            if run.cancel_requested_at is None or run.status in RUN_STATUS_TERMINAL_VALUES:
                raise
            raise HTTPException(
                status_code=409,
                detail=f"{DAMAGED_RUN_DETAIL} Your request to stop the run is kept and takes effect once the record is repaired.",
            ) from damage
        except _RunStatusNotFoundError:
            raise _run_not_found_http() from None
        except (ValidationError, _RunStatusIntegrityError) as exc:
            raise _run_integrity_http(exc) from exc
        return {"status": status.status, "cancel_requested": status.cancel_requested}

    @router.get(
        "/api/runs/{run_id}/results",
        response_model=RunResultsResponse,
    )
    async def get_run_results(
        run_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        service: ExecutionService = Depends(_get_execution_service),  # noqa: B008
    ) -> RunResultsResponse:
        """Return final run results. 409 if run is not terminal."""
        await _verify_run_ownership(run_id, user, request)
        try:
            status = await _load_run_status_with_accounting(run_id, app=request.app, service=service)
        except _RunStatusNotFoundError:
            raise _run_not_found_http() from None
        except (ValidationError, _RunStatusIntegrityError) as exc:
            raise _run_integrity_http(exc) from exc
        if status.status in RUN_STATUS_NON_TERMINAL_VALUES:
            raise HTTPException(
                status_code=409,
                detail=f"Run is still {status.status}",
            )
        if status.landscape_run_id is not None and status.discard_summary is None:
            from elspeth.web.execution.discard_summary import load_discard_summaries_for_settings

            discard_summaries = await run_sync_in_worker(
                load_discard_summaries_for_settings,
                request.app.state.settings,
                (status.landscape_run_id,),
            )
            if status.landscape_run_id in discard_summaries:
                # Same revalidating attach as get_run_status: the terminal
                # RunResultsResponse below re-validates too, but failing here
                # routes the contradiction through the structured
                # run_integrity_error envelope instead of a bare 500.
                try:
                    status = revalidated_with_discard_summary(status, discard_summaries[status.landscape_run_id])
                except ValidationError as exc:
                    raise _run_integrity_http(exc) from exc
        # mypy can't narrow a Literal through frozenset membership — the
        # cast is safe because RUN_STATUS_NON_TERMINAL_VALUES is the exact
        # complement of RunResultsResponse's Literal values, enforced by a
        # module-load assertion in schemas.py.
        # Phase 2.2 (elspeth-0de989c56d): cast to the canonical 5-value
        # TerminalSessionRunStatus, not a hardcoded 3-value tuple — the
        # latter would mislead readers into thinking the API still uses the
        # narrow taxonomy after the widening.
        terminal_status = cast(TerminalSessionRunStatus, status.status)
        return RunResultsResponse(
            run_id=status.run_id,
            status=terminal_status,
            accounting=status.accounting,
            resume_notice=status.resume_notice,
            landscape_run_id=status.landscape_run_id,
            error=status.error,
            discard_summary=status.discard_summary,
        )

    # ── WebSocket Endpoint ─────────────────────────────────────────────

    @router.websocket("/ws/runs/{run_id}")
    async def websocket_run_progress(
        websocket: WebSocket,
        run_id: str,
        ticket: str | None = None,
        token: str | None = None,
        after_sequence: int = 0,
    ) -> None:
        """Stream RunEvent JSON payloads for a specific run.

        Authentication uses a short-lived, single-use ?ticket=<opaque> query
        parameter minted by POST /api/runs/{run_id}/ws-ticket. Session JWTs
        are never accepted in the WebSocket URL.
        Close code 4001 on auth failure — client MUST NOT auto-reconnect
        on 4001 (ticket must be refreshed or user must re-authenticate).
        """
        broadcaster: ProgressBroadcaster = websocket.app.state.broadcaster
        service: ExecutionService = websocket.app.state.execution_service

        if token is not None:
            await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Use a WebSocket ticket, not a session token")
            return
        if ticket is None:
            await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Missing WebSocket ticket")
            return
        store = _get_websocket_ticket_store(websocket.app)
        credential = await run_sync_in_worker(store.consume, ticket=ticket, run_id=run_id)
        if credential is None:
            await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Invalid or expired WebSocket ticket")
            return
        user = credential.user
        binding = credential.binding
        if not await _run_stream_authorized(websocket, user, binding):
            await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Session is no longer active")
            return
        identity_authority = cast(RepositoryIdentityAuthority, websocket.app.state.identity_authority)
        settings: WebSettings = websocket.app.state.settings
        user_authorized = await run_sync_in_worker(
            identity_authority.holds_active_human_role,
            identity_id=user.user_id,
            provider=settings.auth_provider,
            role="user",
        )
        if not user_authorized:
            await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="User role is no longer active")
            return

        await websocket.accept()
        if type(after_sequence) is not int or after_sequence < 0:
            await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE, reason="Invalid run event cursor")
            return

        reader = websocket.app.state.run_progress_reader
        if not isinstance(reader, RepositoryRunProgressReader):
            raise TypeError("Run progress reader is not configured")
        if not reader.runs_in_this_process:
            await _until_either_side_ends(
                websocket, _poll_durable_run_progress(websocket, run_id, user, service, reader, after_sequence, binding)
            )
            return

        # IDOR protection: verify authenticated user owns this run's session
        try:
            run_ownership = await service.verify_run_ownership(user, run_id)
        except RunNotFoundError:
            run_ownership = False
        except RunSessionIntegrityError as integrity_exc:
            # Tier-1 sessions-DB corruption: an existing run references a
            # session row that does not exist. This is NOT a Tier-3 not-found
            # case — surfacing it as 4004 would launder internal referential
            # corruption into a benign client response. Landscape carries the
            # run audit, not this sessions-DB invariant breach, so slog is the
            # operator channel (the logging-telemetry-policy skill §Logging
            # Policy: audit-system failure). Close 1011 (internal error),
            # mirroring the seed-snapshot integrity handling below.
            try:
                slog.error(
                    "websocket_run_ownership_session_integrity_error",
                    run_id=run_id,
                    session_id=integrity_exc.session_id,
                    exc_class=type(integrity_exc).__name__,
                )
            finally:
                try:
                    await websocket.close(
                        code=RunStreamCloseCode.INTERNAL_ERROR, reason="Run ownership check failed internal integrity validation"
                    )
                finally:
                    raise integrity_exc
        except ValueError as integrity_exc:
            try:
                slog.error("websocket_run_ownership_integrity_error", run_id=run_id, exc_class=type(integrity_exc).__name__)
            finally:
                try:
                    await websocket.close(
                        code=RunStreamCloseCode.INTERNAL_ERROR, reason="Run ownership check failed internal integrity validation"
                    )
                finally:
                    raise integrity_exc
        if not run_ownership:
            await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE, reason="Run not found")
            return

        await _until_either_side_ends(
            websocket, _relay_live_run_progress(websocket, run_id, user, service, reader, broadcaster, after_sequence, binding)
        )

    # NOTE on placement: the run-outputs endpoints sit AFTER
    # websocket_run_progress in this file rather than next to
    # get_run_diagnostics (their conceptual sibling). Reason: the
    # tier-model allowlist (config/cicd/enforce_tier_model/web.yaml)
    # uses AST-path-based fingerprints which include the function's
    # body-level index. Inserting siblings BEFORE websocket_run_progress
    # shifts that index and invalidates the existing allowlist entries.
    # Appending here keeps existing fingerprints stable.

    @router.get(
        "/api/runs/{run_id}/outputs",
        response_model=RunOutputsResponse,
    )
    async def get_run_outputs(
        run_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        service: ExecutionService = Depends(_get_execution_service),  # noqa: B008
    ) -> RunOutputsResponse:
        """Return the FULL manifest of sink-write artefacts for a run.

        Distinct from ``GET /api/runs/{run_id}/diagnostics``, whose
        ``artifacts`` field is capped at 20 for operator-UI pacing. This
        endpoint is the audit-evidence retrieval surface — every artefact
        the run wrote, with ``content_hash`` and ``exists_now``.
        """
        run = await _verify_run_ownership(run_id, user, request)
        try:
            status = await _load_run_status_with_accounting(run_id, app=request.app, service=service)
        except _RunStatusNotFoundError:
            raise _run_not_found_http() from None
        except (ValidationError, _RunStatusIntegrityError) as exc:
            raise _run_integrity_http(exc) from exc

        landscape_run_id = status.landscape_run_id or status.run_id
        try:
            return await run_sync_in_worker(
                load_run_outputs_for_settings,
                request.app.state.settings,
                run_id=status.run_id,
                landscape_run_id=landscape_run_id,
                session_id=str(run.session_id),
            )
        except RunOutputsAuditUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error_type": "run_outputs_audit_unavailable",
                    "landscape_run_id": exc.landscape_run_id,
                    "audit_location": exc.audit_location,
                },
            ) from exc

    @router.get(
        "/api/runs/{run_id}/outputs/{artifact_id}/content",
        response_class=Response,
        openapi_extra={
            "parameters": [
                {
                    "name": "Range",
                    "in": "header",
                    "required": False,
                    "description": "Request one byte range, e.g. bytes=0-1023.",
                    "schema": {"type": "string"},
                }
            ]
        },
        responses={
            200: {"description": "Complete artifact bytes.", "content": _ARTIFACT_BYTES_CONTENT, "headers": _ARTIFACT_DOWNLOAD_HEADERS},
            206: {
                "description": "Requested byte range.",
                "content": _ARTIFACT_BYTES_CONTENT,
                "headers": {**_ARTIFACT_DOWNLOAD_HEADERS, "Content-Range": {"schema": {"type": "string"}}},
            },
            416: {"description": "Invalid or unsatisfiable byte range.", "headers": {"Content-Range": {"schema": {"type": "string"}}}},
        },
    )
    async def get_run_output_content(
        run_id: UUID,
        artifact_id: str,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        cleanup: Annotated[ExitStack, Depends(_download_lifetime, scope="request")],
        service: ExecutionService = Depends(_get_execution_service),  # noqa: B008
    ) -> Any:
        """Stream the bytes of one artefact written by a run.

        Path-allowlist guard: refuses any artefact whose ``path_or_uri``
        resolves outside the canonical sink set for the run's owning
        session — that session's own ``data_dir/outputs/<session>`` plus its
        ``data_dir/blobs/<session>/`` subtree (elspeth-bdc17cfdb1). This
        is defence-in-depth — the path was already allowlisted at write
        time, but the audit row is read-mutable in principle and the
        read-side guard MUST NOT trust it.

        Returns:
        * 200 with file bytes when path is in-allowlist and exists.
        * 403 when path is outside allowlist.
        * 404 when artefact is not in the run's manifest.
        * 410 when path was in-allowlist but file no longer exists.
        """
        run = await _verify_run_ownership(run_id, user, request)
        try:
            status = await _load_run_status_with_accounting(run_id, app=request.app, service=service)
        except _RunStatusNotFoundError:
            raise _run_not_found_http() from None
        except (ValidationError, _RunStatusIntegrityError) as exc:
            raise _run_integrity_http(exc) from exc

        landscape_run_id = status.landscape_run_id or status.run_id
        try:
            manifest = await run_sync_in_worker(
                load_run_outputs_for_settings,
                request.app.state.settings,
                run_id=status.run_id,
                landscape_run_id=landscape_run_id,
                session_id=str(run.session_id),
            )
        except RunOutputsAuditUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error_type": "run_outputs_audit_unavailable",
                    "landscape_run_id": exc.landscape_run_id,
                    "audit_location": exc.audit_location,
                },
            ) from exc
        artifact = next(
            (a for a in manifest.artifacts if a.artifact_id == artifact_id),
            None,
        )
        if artifact is None:
            raise HTTPException(
                status_code=404,
                detail={"error_type": "artifact_not_found", "artifact_id": artifact_id},
            )

        data_dir = request.app.state.settings.data_dir

        downloads = _downloads.setdefault(user.user_id, _UserDownloads())
        downloads.requests += 1

        @cleanup.callback
        def finish_request() -> None:
            downloads.requests -= 1
            if not downloads.requests:
                del _downloads[user.user_id]

        try:
            async with asyncio.timeout(_DOWNLOAD_WAIT_SECONDS):
                await downloads.slots.acquire()
        except TimeoutError:
            detail = "Four of your downloads are still running. Try again when one has finished."
            raise HTTPException(status_code=429, detail=detail) from None
        cleanup.callback(downloads.slots.release)
        if await request.is_disconnected():
            return Response(status_code=499)

        # Audit-evidence integrity: the artifact row and the on-disk file are
        # read-mutable in principle, so an in-allowlist file can be overwritten
        # after the run. Verify the current bytes match the audit-recorded size
        # AND content_hash before streaming; otherwise we would serve
        # non-audited content under the artifact's identity, breaking the
        # audit-evidence retrieval contract (elspeth-50189c547c). content_hash is
        # the whole-file SHA-256 for every file-streamable sink, so a whole-file
        # comparison is correct — and catches same-size byte substitution, which
        # a size check alone would miss.
        resolved, snapshot = await _verified_artifact_file_snapshot_from_candidates(
            artifact,
            data_dir=data_dir,
            session_id=str(run.session_id),
            snapshot_dir=Path(request.app.state.settings.data_dir) / ".run-output-snapshots",
            cleanup=cleanup,
        )
        try:
            byte_range = _requested_byte_range(request, size_bytes=snapshot.size_bytes)
        except HTTPException:
            _unlink_path(snapshot.path)
            raise

        response_headers = {
            "Accept-Ranges": "bytes",
            "Content-Disposition": _download_content_disposition(resolved.name),
            "Content-Length": str(snapshot.size_bytes if byte_range is None else byte_range.length),
        }
        status_code = 200
        if byte_range is not None:
            status_code = 206
            response_headers["Content-Range"] = f"bytes {byte_range.start}-{byte_range.end_inclusive}/{snapshot.size_bytes}"

        return _TempSnapshotStreamingResponse(
            snapshot.path,
            headers=response_headers,
            status_code=status_code,
            byte_range=byte_range,
        )

    @router.get(
        "/api/runs/{run_id}/outputs/{artifact_id}/preview",
        response_model=RunOutputArtifactPreview,
    )
    async def get_run_output_preview(
        run_id: UUID,
        artifact_id: str,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        service: ExecutionService = Depends(_get_execution_service),  # noqa: B008
    ) -> RunOutputArtifactPreview:
        """Return a bounded head-of-file preview of one sink-write artefact.

        Companion to ``/content``: where ``/content`` streams the full
        file, ``/preview`` reads at most 256 KiB or 100 rows so the
        operator UI can render an inline preview without a full
        download. Same path-allowlist guard, same ownership check —
        the only behavioural difference is bounded read.

        Returns:
        * 200 with ``RunOutputArtifactPreview`` on success.
        * 403 when path is outside allowlist.
        * 404 when artefact is not in the run's manifest.
        * 410 when path was in-allowlist but file no longer exists
          (frontend treats this as the "no longer available on disk"
          state, mirroring the manifest's ``exists_now=False``).
        * 415 when the artefact is non-file (object-store URI).
        """
        run = await _verify_run_ownership(run_id, user, request)
        try:
            status = await _load_run_status_with_accounting(run_id, app=request.app, service=service)
        except _RunStatusNotFoundError:
            raise _run_not_found_http() from None
        except (ValidationError, _RunStatusIntegrityError) as exc:
            raise _run_integrity_http(exc) from exc

        landscape_run_id = status.landscape_run_id or status.run_id
        try:
            manifest = await run_sync_in_worker(
                load_run_outputs_for_settings,
                request.app.state.settings,
                run_id=status.run_id,
                landscape_run_id=landscape_run_id,
                session_id=str(run.session_id),
            )
        except RunOutputsAuditUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error_type": "run_outputs_audit_unavailable",
                    "landscape_run_id": exc.landscape_run_id,
                    "audit_location": exc.audit_location,
                },
            ) from exc
        artifact = next(
            (a for a in manifest.artifacts if a.artifact_id == artifact_id),
            None,
        )
        if artifact is None:
            raise HTTPException(
                status_code=404,
                detail={"error_type": "artifact_not_found", "artifact_id": artifact_id},
            )

        data_dir = request.app.state.settings.data_dir

        resolved, snapshot = await _verified_artifact_preview_head_from_candidates(
            artifact,
            data_dir=data_dir,
            session_id=str(run.session_id),
        )

        return build_artifact_preview_from_head(
            resolved,
            artifact_id=artifact_id,
            total_size_bytes=snapshot.total_size_bytes,
            head_bytes=snapshot.head_bytes,
        )

    @router.post(
        "/api/runs/{run_id}/ws-ticket",
        response_model=WebSocketTicketResponse,
    )
    async def create_run_websocket_ticket(
        run_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> WebSocketTicketResponse:
        """Issue a short-lived one-use credential for the progress WebSocket."""
        await _verify_run_ownership(run_id, user, request)
        auth = cast(ComposerStreamAuthServices, request.app.state.composer_stream_auth)
        binding = auth.decode(request.state.auth_token).binding
        ticket = await run_sync_in_worker(_get_websocket_ticket_store(request.app).issue, run_id=run_id, user=user, binding=binding)
        return WebSocketTicketResponse(ticket=ticket.ticket, expires_at=ticket.expires_at)

    return router


async def _run_stream_authorized(websocket: WebSocket, user: UserIdentity, binding: SessionBinding) -> bool:
    auth = cast(ComposerStreamAuthServices, websocket.app.state.composer_stream_auth)
    try:
        await run_sync_in_worker(auth.provider.authorize_binding, user, binding)
        authority = cast(RepositoryIdentityAuthority, websocket.app.state.identity_authority)
        settings: WebSettings = websocket.app.state.settings
        return await run_sync_in_worker(
            authority.holds_active_human_role,
            identity_id=user.user_id,
            provider=settings.auth_provider,
            role="user",
        )
    except AuthenticationError:
        return False


async def _until_either_side_ends(websocket: WebSocket, events: Coroutine[Any, Any, None]) -> None:
    """Send the events of a run until they end or the browser does.

    A stop of the server closes every socket and then waits for its handler.
    One that only sends would notice neither before the run's next event.
    """

    async def watch_disconnect() -> None:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return

    disconnect = asyncio.create_task(watch_disconnect(), name="run-progress-disconnect")
    sender = asyncio.create_task(events, name="run-progress-events")
    try:
        done, _ = await asyncio.wait((disconnect, sender), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        disconnect.cancel()
        sender.cancel()
        await asyncio.gather(disconnect, sender, return_exceptions=True)


async def _close_stream_of_damaged_run(websocket: WebSocket, run_id: str, *, phase: str, damage: DamagedRunRecordError) -> None:
    """End the stream for good; the page then reads the run list, which says that the record is damaged.

    Not raised again: recovery has reported the damage, and the application's handler for it answers HTTP requests only.
    """
    try:
        slog.error("websocket_run_status_integrity_error", run_id=run_id, phase=phase, exc_class=type(damage).__name__)
    finally:
        await websocket.close(code=RunStreamCloseCode.INTERNAL_ERROR, reason="Run record failed integrity validation")


type _Waits = tuple[datetime | None, ModelWaitNotice | None]


async def _say_whether_it_waits(websocket: WebSocket, run_id: str, said: _Waits) -> _Waits:
    """Send changes only. A listener in another process knows nothing of model retries."""
    since: datetime | None = await run_sync_in_worker(websocket.app.state.audit_waits.since, run_id)
    if since != said[0]:
        await websocket.send_json(RunWaitingFrame(run_id=run_id, since=since).model_dump(mode="json"))
    model = model_wait_of_run(run_id)
    if model != said[1]:
        await websocket.send_json(ModelWaitFrame(run_id=run_id, wait=model).model_dump(mode="json"))
    return since, model


async def _relay_live_run_progress(
    websocket: WebSocket,
    run_id: str,
    user: UserIdentity,
    service: ExecutionService,
    reader: RepositoryRunProgressReader,
    broadcaster: ProgressBroadcaster,
    after_sequence: int,
    binding: SessionBinding,
) -> None:
    """Send the present state of a run of this process, then its events as they happen."""
    # Subscribe BEFORE checking terminal status to close the race
    # window where a run finishes between get_status() and subscribe().
    # If subscribed first, any terminal event broadcast during the check
    # lands in the queue and won't be lost.
    queue = broadcaster.subscribe(run_id)
    try:
        # Seed: if the run already reached a terminal state before the
        # client connected (short runs, page refresh), send the terminal
        # status immediately and close.
        try:
            current_snapshot = await _load_run_status_snapshot_with_accounting(UUID(run_id), app=websocket.app, service=service)
        except _RunStatusNotFoundError:
            await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE, reason="Run not found")
            return
        except DamagedRunRecordError as damage:
            await _close_stream_of_damaged_run(websocket, run_id, phase="seed", damage=damage)
            return
        except (ValueError, _RunStatusIntegrityError) as integrity_exc:
            # Tier-1 accounting projection failed integrity validation on
            # the seed snapshot. The close frame is the routed outcome for
            # the external client, but the operator needs the detail to
            # diagnose the divergence — Landscape carries the run audit,
            # not this projection failure, so slog is the only channel
            # (the logging-telemetry-policy skill §Logging Policy:
            # audit-system failure).
            try:
                slog.error(
                    "websocket_run_status_integrity_error",
                    run_id=run_id,
                    phase="seed",
                    exc_class=type(integrity_exc).__name__,
                )
            finally:
                try:
                    await websocket.close(code=RunStreamCloseCode.INTERNAL_ERROR, reason="Run status failed internal accounting validation")
                finally:
                    raise integrity_exc
        current = current_snapshot.response
        max_replayed_sequence = after_sequence
        replayed_terminal = False
        stored = await run_sync_in_worker(reader.read_newest, identity_id=user.user_id, run_id=UUID(run_id), after_sequence=after_sequence)
        if stored is None:
            await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE, reason="Run not found")
            return
        for persisted in stored:
            if not await _run_stream_authorized(websocket, user, binding):
                await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Session is no longer active")
                return
            replay_event = _run_event_from_record(persisted)
            await websocket.send_json(replay_event.model_dump(mode="json"))
            max_replayed_sequence = persisted.sequence
            if replay_event.event_type in ("completed", "cancelled", "failed"):
                replayed_terminal = True
        if replayed_terminal:
            await websocket.close(code=RunStreamCloseCode.NORMAL)
            return
        if current.status in RUN_STATUS_TERMINAL_VALUES:
            event = _build_terminal_run_event(current, cancelled_run_record=current_snapshot.record)
            if not await _run_stream_authorized(websocket, user, binding):
                await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Session is no longer active")
                return
            await websocket.send_json(event.model_dump(mode="json"))
            await websocket.close(code=RunStreamCloseCode.NORMAL)
            return
        waits: _Waits = (None, None)
        while True:
            if not await _run_stream_authorized(websocket, user, binding):
                await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Session is no longer active")
                return
            waits = await _say_whether_it_waits(websocket, run_id, waits)
            try:
                event = await asyncio.wait_for(queue.get(), timeout=1.0)
            except TimeoutError:
                # Idle timeout — a terminal broadcast may have been missed.
                # Re-check authoritative run status instead of sending an
                # ad-hoc payload outside the RunEvent contract.
                try:
                    try:
                        current_snapshot = await _load_run_status_snapshot_with_accounting(UUID(run_id), app=websocket.app, service=service)
                    except _RunStatusNotFoundError as vanished_exc:
                        # Tier-1 referential corruption, NOT the seed path's
                        # client-facing not-found. The seed snapshot proved
                        # this run row existed, and no ELSPETH writer deletes
                        # a ``runs`` row: ``decide_and_soft_archive`` physically
                        # deletes only a session with NO durable history and
                        # soft-archives one that has a run, and run admission
                        # shares the per-session ARCHIVE fence, so the
                        # ``runs.session_id`` cascade never fires for an
                        # existing run. A row that vanished mid-stream is
                        # an invariant breach, reclassified here so the
                        # integrity arm below records it, closes 1011 and
                        # re-raises; closing 4004 would launder corruption
                        # into a benign client answer.
                        raise _RunStatusIntegrityError(
                            f"Run {run_id} row vanished after the seed snapshot proved it existed"
                        ) from vanished_exc
                except DamagedRunRecordError as damage:
                    await _close_stream_of_damaged_run(websocket, run_id, phase="idle_recheck", damage=damage)
                    return
                except (ValueError, _RunStatusIntegrityError) as integrity_exc:
                    # Same Tier-1 integrity failure handling as the seed
                    # path, on the idle-timeout recheck. Record the detail
                    # before signalling internal-error close (see seed
                    # handler above for the logging-channel rationale).
                    try:
                        slog.error(
                            "websocket_run_status_integrity_error",
                            run_id=run_id,
                            phase="idle_recheck",
                            exc_class=type(integrity_exc).__name__,
                        )
                    finally:
                        try:
                            await websocket.close(
                                code=RunStreamCloseCode.INTERNAL_ERROR, reason="Run status failed internal accounting validation"
                            )
                        finally:
                            raise integrity_exc
                current = current_snapshot.response
                if current.status in RUN_STATUS_TERMINAL_VALUES:
                    terminal_event = _build_terminal_run_event(current, cancelled_run_record=current_snapshot.record)
                    if not await _run_stream_authorized(websocket, user, binding):
                        await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Session is no longer active")
                        return
                    await websocket.send_json(terminal_event.model_dump(mode="json"))
                    await websocket.close(code=RunStreamCloseCode.NORMAL)
                    break
                continue
            if event.event_sequence is not None and event.event_sequence <= max_replayed_sequence:
                continue
            if not await _run_stream_authorized(websocket, user, binding):
                await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Session is no longer active")
                return
            await websocket.send_json(event.model_dump(mode="json"))
            if event.event_sequence is not None:
                max_replayed_sequence = event.event_sequence
            # "error" events are non-terminal (per-row exceptions).
            # "completed", "cancelled", and "failed" are terminal.
            if event.event_type in ("completed", "cancelled", "failed"):
                await websocket.close(code=RunStreamCloseCode.NORMAL)
                break
    except WebSocketDisconnect:
        pass  # Client disconnected — fall through to finally
    except InvalidRunEventCursorError:
        await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE, reason="Invalid run event cursor")
    except (ConnectionError, OSError) as exc:
        # Not split into BACKEND_UNAVAILABLE. This arm cannot see a backend
        # outage: the only database read in the loop above is
        # `_load_run_status_snapshot_with_accounting`, which raises
        # SQLAlchemyError and so escapes past here entirely. What lands
        # here is `send_json` to a socket the client has already dropped,
        # which is why the close below is itself wrapped -- there is
        # usually no longer a peer to receive any code at all.
        slog.error(
            "websocket_handler_error",
            run_id=run_id,
            error=str(exc),
        )
        try:
            await websocket.close(code=RunStreamCloseCode.INTERNAL_ERROR, reason="Internal server error")
        except (WebSocketDisconnect, ConnectionError, OSError) as close_err:
            slog.error("websocket_close_failed", run_id=run_id, error=str(close_err))
    finally:
        broadcaster.unsubscribe(run_id, queue)


async def _poll_durable_run_progress(
    websocket: WebSocket,
    run_id: str,
    user: UserIdentity,
    service: ExecutionService,
    reader: RepositoryRunProgressReader,
    after_sequence: int,
    binding: SessionBinding,
) -> None:
    """Poll bounded committed pages; local queues cannot supply peer events."""
    try:
        parsed_run_id = UUID(run_id)
    except ValueError:
        parsed_run_id = None
    if parsed_run_id is None:
        await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE, reason="Invalid run event cursor")
        return

    # A new listener gets the present state, and after that every event.
    read = reader.read_newest
    waits: _Waits = (None, None)
    try:
        while True:
            if not await _run_stream_authorized(websocket, user, binding):
                await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Session is no longer active")
                return
            records = await run_sync_in_worker(read, identity_id=user.user_id, run_id=parsed_run_id, after_sequence=after_sequence)
            read = reader.read_after
            if records is None:
                await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE, reason="Run not found")
                return
            for record in records:
                if not await _run_stream_authorized(websocket, user, binding):
                    await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Session is no longer active")
                    return
                event = _run_event_from_record(record)
                await websocket.send_json(event.model_dump(mode="json"))
                after_sequence = record.sequence
                if event.event_type in ("completed", "cancelled", "failed"):
                    await websocket.close(code=RunStreamCloseCode.NORMAL)
                    return
            if records:
                # Drain all committed pages before considering a fallback.
                continue
            try:
                snapshot = await _load_run_status_snapshot_with_accounting(parsed_run_id, app=websocket.app, service=service)
            except _RunStatusNotFoundError as exc:
                raise _RunStatusIntegrityError("Run row vanished after the authorized event read") from exc
            if snapshot.response.status in RUN_STATUS_TERMINAL_VALUES:
                # Recheck after status: a terminal event may have committed
                # between the first page read and the terminal snapshot.
                final_records = await run_sync_in_worker(
                    reader.read_after, identity_id=user.user_id, run_id=parsed_run_id, after_sequence=after_sequence
                )
                if final_records is None:
                    await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE, reason="Run not found")
                    return
                if final_records:
                    continue
                terminal = _build_terminal_run_event(snapshot.response, cancelled_run_record=snapshot.record)
                if not await _run_stream_authorized(websocket, user, binding):
                    await websocket.close(code=RunStreamCloseCode.AUTH_FAILED, reason="Session is no longer active")
                    return
                await websocket.send_json(terminal.model_dump(mode="json"))
                await websocket.close(code=RunStreamCloseCode.NORMAL)
                return
            waits = await _say_whether_it_waits(websocket, run_id, waits)
            await asyncio.sleep(0.25)
    except WebSocketDisconnect:
        return
    except InvalidRunEventCursorError:
        await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE, reason="Invalid run event cursor")
    except DamagedRunRecordError as damage:
        await _close_stream_of_damaged_run(websocket, run_id, phase="durable_poll", damage=damage)
    except (ValueError, contract_errors.AuditIntegrityError, _RunStatusIntegrityError, RunSessionIntegrityError) as exc:
        try:
            slog.error("websocket_run_status_integrity_error", run_id=run_id, phase="durable_poll", exc_class=type(exc).__name__)
        finally:
            try:
                await websocket.close(code=RunStreamCloseCode.INTERNAL_ERROR, reason="Run progress failed internal integrity validation")
            finally:
                raise
    except TRANSIENT_BACKEND_FAILURES as exc:
        # MUST stay above the broad arm below, which would otherwise shadow it:
        # every member of this tuple is a SQLAlchemyError subclass, so writing
        # the arms the other way round leaves this one permanently unreachable
        # while the code still compiles and still closes the socket -- just
        # with the wrong code, and with no client able to tell. The ordering is
        # pinned behaviourally in tests/unit/web/execution/test_websocket.py.
        try:
            slog.error("websocket_run_progress_backend_unavailable", run_id=run_id, exc_class=type(exc).__name__)
        finally:
            await websocket.close(code=RunStreamCloseCode.BACKEND_UNAVAILABLE, reason="Run progress temporarily unavailable")
        raise
    except (SQLAlchemyError, ConnectionError, OSError) as exc:
        try:
            slog.error("websocket_handler_error", run_id=run_id, exc_class=type(exc).__name__)
        finally:
            await websocket.close(code=RunStreamCloseCode.INTERNAL_ERROR, reason="Run progress unavailable")
        raise
