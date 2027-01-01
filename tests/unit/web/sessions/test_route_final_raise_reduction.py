"""Mounted routes presenting grouped failures after their own recorders."""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import DEFAULT, create_autospec, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from structlog.testing import capture_logs

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.web.audit_readiness.service import ReadinessService
from elspeth.web.auth.models import UserIdentity
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.llm_response_parsing import build_llm_call_record
from elspeth.web.composer.yaml_generator import generate_public_yaml
from elspeth.web.coordination.approval_authority import ApprovalBinding
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.coordination.library_authority import RepositoryLibraryAuthority
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material
from elspeth.web.execution import routes as execution_routes
from elspeth.web.execution.schemas import RunDiagnosticsResponse, RunDiagnosticSummary, RunStatusResponse
from elspeth.web.interpretation_state import UnregisteredStoredDecisionReviewError
from elspeth.web.middleware.rate_limit import ComposerRateLimiter
from elspeth.web.secrets.service import ScopedSecretResolver, WebSecretService
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.http_group_reduction import reduce_for_http
from elspeth.web.sessions.models import runs_table, session_operation_receipts_table, session_read_admissions_table
from elspeth.web.sessions.operation_receipts import settle_operation_receipt
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    OperationReceiptActive,
    OperationReceiptFailed,
    SessionNotFoundError,
    SessionReceiptInProgressError,
)
from elspeth.web.sessions.routes import sessions as session_routes
from elspeth.web.sessions.routes.composer import state as state_routes
from elspeth.web.sessions.routes.workflow import library as library_routes
from elspeth.web.sessions.routes.workflow.approvals import ApprovalBindingCompiler
from elspeth.web.sessions.telemetry import _FakeCounter, build_sessions_telemetry
from elspeth.web.shareable_reviews import importer as share_importer
from elspeth.web.shareable_reviews import routes as share_routes
from elspeth.web.shareable_reviews.service import ShareableReviewService
from elspeth.web.shareable_reviews.signer import ShareTokenSigner
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.earlier_release_reviews import EARLIER_RELEASE_PUBLIC_DETAIL
from tests.helpers.secret_audit import recorded_scoped_secret_accesses
from tests.unit.web.coordination.test_library_authority import _grant
from tests.unit.web.execution.test_routes import _execution_service
from tests.unit.web.sessions import test_route_group_reduction_http as group_http
from tests.unit.web.sessions import test_route_lease_wrapper as lease_http
from tests.unit.web.sessions.test_routes import _compose_session_operation_context, _save_test_composition_state
from tests.unit.web.shareable_reviews import test_service as review_fixtures
from tests.unit.web.shareable_reviews.test_service import ReviewStore, _ok_validation
from tests.unit.web.test_app import _settings

review_store = review_fixtures.payload_store

operation_store = group_http.operation_store
group_route_app = group_http.group_route_app
expired_releases = lease_http.expired_releases


def _assert_fault_response(response):
    assert response.status_code == 500, response.text
    assert response.text == "Internal Server Error"


def _expire_read_admission(engine: Engine, context: SessionOperationContext) -> None:
    fence = context.fence
    table = session_read_admissions_table
    with engine.begin() as conn:
        expires_at = database_now(conn) - timedelta(seconds=1)
        expired = conn.execute(
            update(table)
            .where(
                table.c.session_id == fence.session_id,
                table.c.operation_id == fence.operation_id,
                table.c.lease_token == fence.lease_token,
            )
            # Preserve the schema's admission-before-expiry constraint.
            .values(admitted_at=expires_at - timedelta(seconds=1), expires_at=expires_at)
        )
        assert expired.rowcount == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "payload", "expected_kind", "expected_body_error"),
    [
        pytest.param("POST", "/validate", {}, SessionOperationKind.BLOB_READ, None, id="validate"),
        pytest.param(
            "POST",
            "/state/e2e-seed",
            {
                "json": {
                    "state": {
                        "version": 1,
                        "sources": {},
                        "nodes": [],
                        "edges": [],
                        "outputs": [],
                        "metadata": {"name": "Seed pipeline", "description": ""},
                    }
                }
            },
            SessionOperationKind.COMPOSE,
            None,
            id="e2e-seed",
        ),
        pytest.param("GET", "/state/yaml", {}, SessionOperationKind.COMPOSE, None, id="yaml-export"),
        pytest.param(
            "POST",
            "/blobs",
            {"files": {"file": ("test.txt", b"plain text", "text/plain")}},
            SessionOperationKind.CREATE,
            None,
            id="blob-upload",
        ),
        pytest.param(
            "POST",
            "/blobs/inline",
            {"json": {"filename": "test.txt", "content": "plain text"}},
            SessionOperationKind.CREATE,
            None,
            id="blob-inline",
        ),
        pytest.param("GET", "/blobs/{blob_id}", {}, SessionOperationKind.BLOB_READ, None, id="blob-metadata"),
        pytest.param("GET", "/blobs/{blob_id}/content", {}, SessionOperationKind.BLOB_READ, None, id="blob-download"),
        pytest.param("GET", "/blobs/{blob_id}/preview", {}, SessionOperationKind.BLOB_READ, None, id="blob-preview"),
        pytest.param("DELETE", "/blobs/{blob_id}", {}, SessionOperationKind.ARCHIVE, None, id="blob-delete"),
        pytest.param(
            "PUT",
            "/blobs/{blob_id}/prompt-text",
            {"json": {"content": "plain text", "expected_sha256": "0" * 64, "node_id": "prompt", "field_path": "template"}},
            SessionOperationKind.COMPOSE,
            HTTPException,  # The expected hash deliberately differs from the stored text's hash.
            id="prompt-save",
        ),
        pytest.param("GET", "/audit-readiness", {}, SessionOperationKind.BLOB_READ, None, id="audit-readiness"),
        pytest.param("POST", "/mark-ready-for-review", {}, SessionOperationKind.COMPOSE, None, id="share-ready"),
        pytest.param("GET", "/shareable-files", {}, SessionOperationKind.BLOB_READ, None, id="share-files"),
        pytest.param(
            "POST", "/approvals", {"json": {"approver_identity_id": "reviewer"}}, SessionOperationKind.BLOB_READ, None, id="approval"
        ),
    ],
)
async def test_explicit_lease_close_presents_integrity_leaf(
    operation_store, group_route_app, expired_releases, tmp_path, method, path, payload, expected_kind, expected_body_error, review_store
):
    engine, _, _, service, sid = operation_store
    group_route_app.state.settings = _settings(tmp_path, e2e_state_seed_enabled=True, workflow_governance="on")
    blob_service = _install_readiness_and_share_services(group_route_app, operation_store, tmp_path, review_store)
    if path == "/approvals":
        await _save_test_composition_state(
            service, sid, CompositionStateData(metadata_={"name": "Approval", "description": ""}, is_valid=True), provenance="session_seed"
        )
        # The route compiles its binding through its own protocol, which the execution double lacks.
        compiler = create_autospec(ApprovalBindingCompiler, instance=True, spec_set=True)
        compiler.compile_approval_binding.return_value = create_autospec(ApprovalBinding, instance=True, spec_set=True)
        group_route_app.state.execution_service = compiler
    elif path in {"/audit-readiness", "/mark-ready-for-review", "/shareable-files"}:
        await _save_test_composition_state(service, sid, group_http._restorable_state(), provenance="session_seed")
    elif path == "/state/yaml":
        source = tmp_path / "blobs" / str(sid) / "input.csv"
        output = tmp_path / "outputs" / str(sid) / "out.csv"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("value\n1\n", encoding="utf-8")
        output.parent.mkdir(parents=True, exist_ok=True)
        await _save_test_composition_state(
            service,
            sid,
            CompositionStateData(
                sources={
                    "source": {
                        "plugin": "csv",
                        "on_success": "out",
                        "options": {"path": str(source), "schema": {"mode": "observed"}},
                        "on_validation_failure": "discard",
                    }
                },
                outputs=[
                    {
                        "name": "out",
                        "plugin": "csv",
                        "options": {"path": str(output), "schema": {"mode": "observed"}},
                        "on_write_failure": "discard",
                    }
                ],
                metadata_={"name": "YAML export", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
    elif "{blob_id}" in path:
        async with _compose_session_operation_context(service, sid) as context:
            blob = await blob_service.create_blob(
                sid, "test.txt", b"plain text", "text/plain", session_operation_context=context, origin=UserRequest()
            )
        path = path.format(blob_id=blob.id)
    original_close = SessionOperationLease.close
    integrity = AuditIntegrityError("owned operation work failed during explicit close")
    observed_groups = []
    delivered = []
    handle_integrity = group_route_app.exception_handlers[AuditIntegrityError]

    async def fail_owned_work():
        raise integrity

    async def observe_integrity(request, error):
        delivered.append(error)
        return await handle_integrity(request, error)

    async def expire_and_close(lease: SessionOperationLease) -> None:
        assert lease.context.operation_kind is expected_kind
        body_error = sys.exception()
        if expected_body_error is None:
            assert body_error is None
        else:
            assert isinstance(body_error, expected_body_error)
            assert body_error.status_code == 409
            assert body_error.detail["error_code"] == "prompt_file_stale"
        lease.create_task(fail_owned_work())
        if expected_kind is SessionOperationKind.BLOB_READ:
            _expire_read_admission(engine, lease.context)
        else:
            group_http._expire_fence(engine, lease.context)
        try:
            await original_close(lease)
        except BaseExceptionGroup as error:
            observed_groups.append(error)
            raise

    group_route_app.add_exception_handler(AuditIntegrityError, observe_integrity)
    with patch.object(SessionOperationLease, "close", new=expire_and_close):
        async with group_http._client(group_route_app) as client:
            response = await client.request(method, f"/api/sessions/{sid}{path}", **payload)

    if expected_kind is SessionOperationKind.BLOB_READ:
        assert expired_releases == []
    else:
        assert len(expired_releases) == 1
    (close_group,) = observed_groups
    fence_loss, observed_integrity = group_http.originals(close_group)
    assert isinstance(fence_loss, SessionOperationFenceLost)
    assert fence_loss.reason is FenceLossReason.LEASE_EXPIRED
    assert observed_integrity is integrity
    assert delivered == [integrity]
    group_http._assert_integrity_response(response)


def _library_fork_path(app, operation_store, tmp_path, composition):
    engine, _, _, _, sid = operation_store
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="carol")
    _grant(engine, "carol")
    library = RepositoryLibraryAuthority(engine, payload_store=FilesystemPayloadStore(tmp_path / "payloads" / "library"))
    app.state.library_authority = library
    entry = library.publish(
        session_id=str(sid),
        state=composition,
        title="Seed source",
        published_by="alice",
        compartment_id="test-compartment",
        record=lambda _event: None,
    )
    library.accept(entry_id=entry.entry_id, curator="carol", note=None, record=lambda _event: None)
    return f"/api/library/{entry.entry_id}/fork"


def _install_readiness_and_share_services(app, operation_store, tmp_path, review_store: ReviewStore) -> BlobServiceImpl:
    engine, repository, _, service, _ = operation_store
    settings = app.state.settings
    execution = _execution_service()
    execution.validate.return_value = _ok_validation()
    execution.validate_state.return_value = _ok_validation()
    app.state.execution_service = execution
    secrets = create_autospec(WebSecretService, instance=True, spec_set=True)
    secrets.list_refs.return_value = []
    resolver = ScopedSecretResolver(
        secrets,
        auth_provider_type=settings.auth_provider,
        secret_recorder_factory=recorded_scoped_secret_accesses,
    )
    app.state.scoped_secret_resolver = resolver
    readiness = ReadinessService(execution_service=execution, session_service=service, scoped_secret_resolver=resolver)
    app.state.readiness_service = readiness
    blob_service = BlobServiceImpl(engine, tmp_path, session_operation_authority=repository)
    app.state.blob_service = blob_service
    app.state.share_grants = review_store.grants
    app.state.shareable_review_service = ShareableReviewService(
        session_service=service,
        execution_service=execution,
        readiness_service=readiness,
        signer=ShareTokenSigner(settings.shareable_link_signing_key.get_secret_value()),
        settings=settings,
        sessions_db_engine=engine,
        session_operation_authority=repository,
        grants=review_store.grants,
        telemetry=app.state.sessions_telemetry,
        blob_service=app.state.blob_service,
    )
    return blob_service


async def _shared_import_path(app, client, operation_store, tmp_path, review_store: ReviewStore):
    _, _, _, _, sid = operation_store
    _install_readiness_and_share_services(app, operation_store, tmp_path, review_store)
    preview = await client.get(f"/api/sessions/{sid}/shareable-files")
    assert preview.status_code == 200, preview.text
    shared = await client.post(
        f"/api/sessions/{sid}/mark-ready-for-review",
        json={"allow_import": True, "file_manifest_fingerprint": preview.json()["manifest_fingerprint"]},
    )
    assert shared.status_code == 200, shared.text
    return f"/api/sessions/shared/{shared.json()['token']}/import"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route_module", "route_template", "archive_fails"),
    [
        pytest.param(state_routes, "/api/sessions/{session_id}/state/yaml", False, id="seed-import-yaml"),
        pytest.param(library_routes, "/api/library/{entry_id}/fork", False, id="seed-library-fork"),
        pytest.param(share_routes, "/api/sessions/shared/{token}/import", False, id="seed-shared-import"),
        pytest.param(library_routes, "/api/library/{entry_id}/fork", True, id="seed-library-fork-archive-fails"),
        pytest.param(share_routes, "/api/sessions/shared/{token}/import", True, id="seed-shared-import-archive-fails"),
    ],
)
async def test_seed_close_presents_integrity_leaf(
    operation_store, group_route_app, expired_releases, tmp_path, route_module, route_template, archive_fails, review_store, monkeypatch
):
    engine, _, _, service, sid = operation_store
    group_route_app.state.settings = _settings(tmp_path, workflow_governance="on")
    telemetry = build_sessions_telemetry()
    group_route_app.state.sessions_telemetry = telemetry
    counter = telemetry.import_archive_failed_total
    assert isinstance(counter, _FakeCounter)
    secrets = create_autospec(WebSecretService, instance=True, spec_set=True)
    secrets.list_refs.return_value = []
    group_route_app.state.scoped_secret_resolver = ScopedSecretResolver(
        secrets,
        auth_provider_type="local",
        secret_recorder_factory=recorded_scoped_secret_accesses,
    )
    origin = await _save_test_composition_state(service, sid, group_http._restorable_state(), provenance="session_seed")
    composition = state_from_record(origin)
    original_close = SessionOperationLease.close
    original_archive = service.archive_session
    archive_error = OSError("private archive error detail")
    # A shared import becomes visible in the seed transaction. It may
    # only be archived on the branch where that transaction failed.
    seed_error = LookupError("shared seed failed before publication") if route_module is share_routes and archive_fails else None
    headers = {"Idempotency-Key": str(uuid4())} if route_module is share_routes else {}
    integrity = AuditIntegrityError("owned seeder work failed during explicit close")
    handle_integrity = group_route_app.exception_handlers[AuditIntegrityError]
    observed_groups = []
    archive_records = []
    events = []
    delivered = []

    async def fail_owned_work():
        raise integrity

    async def expire_and_close(lease):
        if lease.context.operation_kind is not SessionOperationKind.COMPOSE:
            await original_close(lease)
            return
        assert sys.exception() is seed_error
        lease.create_task(fail_owned_work())
        group_http._expire_fence(engine, lease.context)
        try:
            await original_close(lease)
        except BaseExceptionGroup as error:
            observed_groups.append(error)
            if route_module is share_routes and not archive_fails:
                raise error from LookupError("existing seeder cause")
            raise

    async def observe_archive(session_id):
        archive_records.append((session_id, sys.exception()))
        if archive_fails:
            events.append("archive_failed")
            raise archive_error
        await original_archive(session_id)
        events.append("archived")

    def observe_reduction(error, *, method, route):
        assert observed_groups == [error]
        assert len(counter.calls) == int(archive_fails)
        events.append("reduced")
        return reduce_for_http(error, method=method, route=route)

    async def observe_integrity(request, error):
        delivered.append(error)
        events.append("presented")
        return await handle_integrity(request, error)

    group_route_app.add_exception_handler(AuditIntegrityError, observe_integrity)
    async with group_http._client(group_route_app) as client:
        payload = None
        if route_module is state_routes:
            path = f"/api/sessions/{sid}/state/yaml"
            payload = {"yaml": generate_public_yaml(composition)}
        elif route_module is library_routes:
            path = _library_fork_path(group_route_app, operation_store, tmp_path, composition)
        else:
            path = await _shared_import_path(group_route_app, client, operation_store, tmp_path, review_store)

        if seed_error is not None:

            async def fail_save(*_args, **_kwargs):
                raise seed_error

            monkeypatch.setattr(service, "save_composition_state_with_interpretations", fail_save)

        with (
            patch.object(SessionOperationLease, "close", new=expire_and_close),
            patch.object(service, "archive_session", new=observe_archive),
            patch.object(route_module, "reduce_for_http", new=observe_reduction),
        ):
            response = await client.post(path, json=payload, headers=headers)

    (expired,) = expired_releases
    (original_group,) = observed_groups
    fence_loss, observed_integrity = group_http.originals(original_group)
    assert isinstance(fence_loss, SessionOperationFenceLost)
    assert fence_loss.reason is FenceLossReason.LEASE_EXPIRED
    assert observed_integrity is integrity
    assert delivered == [integrity]
    group_http._assert_integrity_response(response)
    seeded_id = UUID(expired.fence.session_id)
    if archive_fails:
        (call,) = counter.calls
        amount, attributes, context = call
        assert (amount, attributes, context) == (1, {"route": route_template, "exc_class": "OSError"}, None)
        assert attributes is not None
        assert all(str(archive_error) not in str(value) for value in attributes.values())
        assert "session_id" not in attributes
        assert all(str(seeded_id) not in str(value) and str(sid) not in str(value) for value in attributes.values())
    else:
        assert counter.calls == []
    if route_module is state_routes:
        assert seeded_id == sid
        assert archive_records == []
        assert events == ["reduced", "presented"]
    elif route_module is share_routes and seed_error is None:
        assert seeded_id != sid
        assert archive_records == []
        assert events == ["reduced", "presented"]
        async with group_http._client(group_route_app) as client:
            recovered = await client.post(path, headers=headers)
        assert recovered.status_code == 201, recovered.text
        assert recovered.json()["session_id"] == str(seeded_id)
        assert recovered.json()["state_id"] == str((await service.get_current_state(seeded_id)).id)
    else:
        assert seeded_id != sid
        assert archive_records == [(seeded_id, original_group)]
        if archive_fails:
            assert events == ["archive_failed", "reduced", "presented"]
        else:
            assert events == ["archived", "reduced", "presented"]
            with pytest.raises(SessionNotFoundError):
                await service.get_session(seeded_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["archive", "telemetry"])
async def test_library_fork_never_reduces_a_cleanup_group(operation_store, group_route_app, tmp_path, origin):
    _, _, _, service, sid = operation_store
    group_route_app.state.settings = _settings(tmp_path, workflow_governance="on")
    group_route_app.state.scoped_secret_resolver = None
    group_route_app.state.sessions_telemetry = build_sessions_telemetry()
    source = await _save_test_composition_state(service, sid, group_http._restorable_state(), provenance="session_seed")
    path = _library_fork_path(group_route_app, operation_store, tmp_path, state_from_record(source))
    cleanup = BaseExceptionGroup("cleanup interrupted", [asyncio.CancelledError(), OSError("cleanup failed")])

    async def fail_seed(**_kwargs):
        raise ExceptionGroup("seed failed", [AuditIntegrityError("seed integrity")])

    async def fail_archive(_session_id):
        if origin == "archive":
            raise cleanup
        raise OSError("archive failed")

    group_route_app.state.library_state_seeder = fail_seed
    with (
        patch.object(service, "archive_session", new=fail_archive),
        patch.object(library_routes, "record_import_archive_failed", side_effect=cleanup) as record,
        patch.object(library_routes, "reduce_for_http", wraps=reduce_for_http) as reduce_group,
    ):
        async with group_http._client(group_route_app, raise_app_exceptions=True) as client:
            with pytest.raises(BaseExceptionGroup) as raised:
                await client.post(path)
    assert raised.value is cleanup
    assert record.call_count == int(origin == "telemetry")
    reduce_group.assert_not_called()


@pytest.mark.asyncio
async def test_shared_import_keeps_primary_error_and_types_archive_cause(operation_store, group_route_app, tmp_path, review_store):
    _, _, _, service, sid = operation_store
    await _save_test_composition_state(service, sid, group_http._restorable_state(), provenance="session_seed")
    async with group_http._client(group_route_app) as client:
        path = await _shared_import_path(group_route_app, client, operation_store, tmp_path, review_store)

    import_error = LookupError("seeding failed")
    archive_error = OSError("archiving failed")

    async def fail_seed(**_kwargs):
        raise import_error

    async def fail_archive(_session_id):
        raise archive_error

    group_route_app.state.library_state_seeder = fail_seed
    request = Request({"type": "http", "app": group_route_app, "headers": []})
    with patch.object(service, "archive_session", new=fail_archive), pytest.raises(LookupError) as caught:
        await share_importer.import_shared_snapshot(
            token=path.split("/")[-2], request=request, user=UserIdentity(user_id="alice", username="alice")
        )

    assert type(caught.value) is LookupError
    assert caught.value is import_error
    cause = caught.value.__cause__
    assert isinstance(cause, share_importer.ImportArchiveFailed)
    assert cause.archive_error is archive_error
    assert cause.__cause__ is archive_error


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["refusal", "fault"])
async def test_diagnostics_persists_original_before_final_raise(operation_store, group_route_app, expired_releases, failure):
    engine, _, _, service, sid = operation_store
    state = await _save_test_composition_state(service, sid, CompositionStateData(is_valid=True), provenance="session_seed")
    run_id = uuid4()
    started_at = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            runs_table.insert().values(id=str(run_id), session_id=str(sid), state_id=str(state.id), status="pending", started_at=started_at)
        )
    diagnostics = RunDiagnosticsResponse(
        run_id=str(run_id),
        landscape_run_id=str(run_id),
        run_status="pending",
        summary=RunDiagnosticSummary(
            token_count=0,
            preview_limit=50,
            preview_truncated=False,
            discard_count=0,
            state_counts={},
            operation_counts={},
            latest_activity_at=None,
        ),
        tokens=[],
        operations=[],
        artifacts=[],
        discards=[],
    )
    execution_service = _execution_service()
    execution_service.get_status.return_value = RunStatusResponse(
        run_id=str(run_id),
        status="pending",
        started_at=started_at,
        finished_at=None,
        error=None,
        landscape_run_id=None,
    )
    group_route_app.state.execution_service = execution_service
    group_route_app.state.rate_limiter = ComposerRateLimiter(limit=100)
    persist = service.add_run_diagnostics_audit_messages_atomic
    original_at_persist = []
    persisted = []
    body_errors = []

    class FailingComposer:
        async def explain_run_diagnostics(self, snapshot, *, recorder, session_operation_context, provider_custody):
            assert provider_custody.context is session_operation_context
            assert provider_custody.service is service
            try:
                if failure == "refusal":
                    require_no_credential_material("ghp_" + "a" * 36, (), surface="composer_provider_response")
                    pytest.fail("The planted value must be refused")
                raise KeyError("diagnostics projection failed")
            except (CredentialMaterialRefused, KeyError) as error:
                body_errors.append(error)
                recorder.record_llm_call(
                    build_llm_call_record(
                        model_requested="test/diagnostics",
                        messages=[{"role": "user", "content": "Summarize the run"}],
                        tools=None,
                        status=ComposerLLMCallStatus.MALFORMED_RESPONSE if failure == "refusal" else ComposerLLMCallStatus.API_ERROR,
                        started_at=started_at,
                        started_ns=time.monotonic_ns(),
                        temperature=None,
                        seed=None,
                        error_class=type(error).__name__,
                        error_message="Diagnostics call failed",
                        failure=error,
                    )
                )
                group_http._expire_fence(engine, session_operation_context)
                raise

    async def observe_persist(authority, drafts):
        original_at_persist.append(sys.exception())
        assert authority.run_id == run_id
        assert len(drafts) == 1
        persisted.extend(await persist(authority, drafts))

    group_route_app.state.composer_service = FailingComposer()
    with (
        patch.object(execution_routes, "load_run_diagnostics_for_settings", return_value=diagnostics),
        patch.object(service, "add_run_diagnostics_audit_messages_atomic", new=observe_persist),
    ):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/runs/{run_id}/diagnostics/evaluate")

    assert len(expired_releases) == 1
    (original,) = original_at_persist
    assert isinstance(original, ExceptionGroup)
    body, close = group_http.originals(original)
    assert body_errors == [body]
    assert isinstance(close, SessionOperationFenceLost)
    assert close.reason is FenceLossReason.LEASE_EXPIRED
    (audit_row,) = persisted
    assert audit_row.tool_calls[0]["run_id"] == str(run_id)
    if failure == "refusal":
        assert response.status_code == 422, response.text
        assert "credential_material_rejected" in response.text
    else:
        _assert_fault_response(response)


async def _fork_request(service, sid):
    async with await lease_http._acquire(service, sid) as setup:
        message = await service.add_message(
            sid,
            "user",
            "Original request",
            writer_principal="route_user_message",
            session_operation_context=setup.context,
        )
    return {
        "operation_id": str(uuid4()),
        "from_message_id": str(message.id),
        "new_message_content": "Changed request",
    }


@pytest_asyncio.fixture
async def settled_fork(operation_store, group_route_app, tmp_path):
    engine, repository, _, service, sid = operation_store
    body = await _fork_request(service, sid)
    blob_service = BlobServiceImpl(engine, tmp_path, session_operation_authority=repository)
    group_route_app.state.blob_service = blob_service
    telemetry = build_sessions_telemetry()
    group_route_app.state.sessions_telemetry = telemetry
    counter = telemetry.fork_settled_close_failed_total
    assert isinstance(counter, _FakeCounter)
    settle = service.settle_fork_operation_receipt
    settled_children = []

    async def settle_and_record(command):
        child = await settle(command)
        settled_children.append(str(child.id))
        return child

    def read_receipt():
        receipts = session_operation_receipts_table.c
        with engine.connect() as conn:
            return conn.execute(
                select(receipts.status, receipts.result_session_id, receipts.failure_code).where(
                    receipts.session_id == str(sid), receipts.operation_id == body["operation_id"]
                )
            ).one()

    def completed_child_id():
        (child_id,) = settled_children
        assert read_receipt() == ("completed", child_id, None)
        return child_id

    with (
        patch.object(service, "settle_fork_operation_receipt", new=settle_and_record),
        patch.object(service, "reserve_operation_receipt", wraps=service.reserve_operation_receipt) as reserve,
        patch.object(
            session_routes, "reserve_or_replay_operation_receipt", wraps=session_routes.reserve_or_replay_operation_receipt
        ) as reserve_or_replay,
        patch.object(service, "fail_fork_operation_receipt", wraps=service.fail_fork_operation_receipt) as fail_fork,
        patch.object(service, "fail_operation_receipt", wraps=service.fail_operation_receipt) as fail_receipt,
        patch.object(blob_service, "cleanup_blobs_for_fork", wraps=blob_service.cleanup_blobs_for_fork) as cleanup_blobs,
    ):
        yield SimpleNamespace(
            body=body,
            path=f"/api/sessions/{sid}/fork",
            counter=counter,
            settled_children=settled_children,
            read_receipt=read_receipt,
            completed_child_id=completed_child_id,
            reserve=reserve,
            reserve_or_replay=reserve_or_replay,
            fail_fork=fail_fork,
            fail_receipt=fail_receipt,
            cleanup_blobs=cleanup_blobs,
        )


def _assert_no_fork_compensation(fork):
    fork.fail_fork.assert_not_called()
    fork.fail_receipt.assert_not_called()
    fork.cleanup_blobs.assert_not_called()


@pytest.mark.asyncio
async def test_fork_settled_close_integrity_presents_original_leaf(operation_store, group_route_app, settled_fork):
    engine, _, _, _, _ = operation_store
    original_close = SessionOperationLease.close
    integrity = AuditIntegrityError("owned settled fork work failed during close")
    observed_groups = []
    delivered = []
    handle_integrity = group_route_app.exception_handlers[AuditIntegrityError]

    async def fail_owned_work():
        raise integrity

    async def expire_and_close(lease):
        if lease.context.fence.session_id not in settled_fork.settled_children:
            await original_close(lease)
            return
        lease.create_task(fail_owned_work())
        group_http._expire_fence(engine, lease.context)
        try:
            await original_close(lease)
        except BaseExceptionGroup as error:
            observed_groups.append(error)
            raise

    async def observe_integrity(request, error):
        delivered.append(error)
        return await handle_integrity(request, error)

    group_route_app.add_exception_handler(AuditIntegrityError, observe_integrity)
    with patch.object(SessionOperationLease, "close", new=expire_and_close):
        async with group_http._client(group_route_app) as client:
            response = await client.post(settled_fork.path, json=settled_fork.body)
            child_id = settled_fork.completed_child_id()
            child = await client.get(f"/api/sessions/{child_id}")

    (close_group,) = observed_groups
    fence_loss, observed_integrity = group_http.originals(close_group)
    assert isinstance(fence_loss, SessionOperationFenceLost)
    assert fence_loss.reason is FenceLossReason.LEASE_EXPIRED
    assert observed_integrity is integrity
    group_http._assert_integrity_response(response)
    assert delivered == [integrity]
    _assert_no_fork_compensation(settled_fork)
    assert child.status_code == 200, child.text
    assert child.json()["id"] == child_id


@pytest.mark.asyncio
async def test_fork_settled_close_fence_group_returns_created(group_route_app, settled_fork):
    original_close = SessionOperationLease.close

    async def fail_owned_work():
        raise ExceptionGroup(
            "settled fork child close failed", [SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED) for _ in range(2)]
        )

    async def close_with_group(lease):
        if lease.context.fence.session_id in settled_fork.settled_children:
            lease.create_task(fail_owned_work())
        await original_close(lease)

    with patch.object(SessionOperationLease, "close", new=close_with_group):
        async with group_http._client(group_route_app) as client:
            response = await client.post(settled_fork.path, json=settled_fork.body)

    assert response.status_code == 201, response.text
    assert response.json()["session_id"] == settled_fork.completed_child_id()
    assert settled_fork.counter.calls == [(1, {"exc_class": "SessionOperationFenceLost"}, None)] * 2
    settled_fork.reserve_or_replay.assert_awaited_once()
    settled_fork.reserve.assert_awaited_once()
    _assert_no_fork_compensation(settled_fork)


@pytest.mark.asyncio
async def test_fork_settled_lone_fence_loss_returns_created_without_rejoin(operation_store, group_route_app, settled_fork):
    engine, _, _, _, _ = operation_store
    original_close = SessionOperationLease.close

    async def expire_and_close(lease):
        if lease.context.fence.session_id in settled_fork.settled_children:
            group_http._expire_fence(engine, lease.context)
        await original_close(lease)

    with patch.object(SessionOperationLease, "close", new=expire_and_close):
        async with group_http._client(group_route_app) as client:
            response = await client.post(settled_fork.path, json=settled_fork.body)

    assert response.status_code == 201, response.text
    assert response.json()["session_id"] == settled_fork.completed_child_id()
    assert settled_fork.counter.calls == [(1, {"exc_class": "SessionOperationFenceLost"}, None)]
    settled_fork.reserve_or_replay.assert_awaited_once()
    settled_fork.reserve.assert_awaited_once()
    _assert_no_fork_compensation(settled_fork)


@pytest.mark.asyncio
@pytest.mark.parametrize("settle_error_kind", ["ordinary", "integrity", "grouped-integrity"])
async def test_fork_settle_error_after_commit_returns_created_without_compensation(
    operation_store, group_route_app, settled_fork, settle_error_kind
):
    engine, _, _, service, sid = operation_store
    settle_and_record = service.settle_fork_operation_receipt
    original_close = SessionOperationLease.close
    integrity = AuditIntegrityError("settlement integrity failed")
    settle_error: Exception = RuntimeError("after commit")
    if settle_error_kind == "integrity":
        settle_error = integrity
    elif settle_error_kind == "grouped-integrity":
        settle_error = ExceptionGroup("settlement failed after commit", [settle_error, integrity])
    telemetry = group_route_app.state.sessions_telemetry
    delivered = []
    closing = []
    handle_integrity = group_route_app.exception_handlers[AuditIntegrityError]

    async def commit_then_raise(command):
        await settle_and_record(command)
        raise settle_error

    async def observe_close(lease):
        if settled_fork.settled_children:
            closing.append(lease)
            if settle_error_kind == "ordinary" and lease.context.fence.session_id in settled_fork.settled_children:
                group_http._expire_fence(engine, lease.context)
        await original_close(lease)

    async def observe_integrity(request, error):
        delivered.append(error)
        return await handle_integrity(request, error)

    group_route_app.add_exception_handler(AuditIntegrityError, observe_integrity)
    with (
        patch.object(service, "settle_fork_operation_receipt", new=commit_then_raise),
        patch.object(SessionOperationLease, "close", new=observe_close),
    ):
        async with group_http._client(group_route_app) as client:
            response = await client.post(settled_fork.path, json=settled_fork.body)

    _assert_no_fork_compensation(settled_fork)
    child_id = settled_fork.completed_child_id()
    assert [lease.context.fence.session_id for lease in closing] == [child_id, str(sid)]
    assert all(lease.closed for lease in closing)
    assert telemetry.fork_settle_reread_failed_total.calls == []
    if settle_error_kind == "ordinary":
        assert response.status_code == 201, response.text
        assert response.json()["session_id"] == child_id
        settled_fork.reserve_or_replay.assert_awaited_once()
        settled_fork.reserve.assert_awaited_once()
        assert delivered == []
        assert telemetry.fork_settle_error_after_commit_total.calls == [(1, {"exc_class": "RuntimeError"}, None)]
        assert settled_fork.counter.calls == [(1, {"exc_class": "SessionOperationFenceLost"}, None)]
    else:
        group_http._assert_integrity_response(response)
        assert delivered == [integrity]
        assert telemetry.fork_settle_error_after_commit_total.calls == []
        assert settled_fork.counter.calls == []


@pytest.mark.asyncio
async def test_fork_settle_failure_without_commit_compensates(operation_store, group_route_app, settled_fork):
    _, _, _, service, sid = operation_store
    get_receipt = service.get_operation_receipt
    receipt_reads = []
    receipts_before_cleanup = []

    async def fail_settlement(command):
        raise RuntimeError("DB write failed")

    async def observe_receipt(**kwargs):
        receipt = await get_receipt(**kwargs)
        receipt_reads.append(receipt)
        return receipt

    def observe_receipt_before_cleanup(*args, **kwargs):
        receipts_before_cleanup.append(settled_fork.read_receipt())
        return DEFAULT

    settled_fork.cleanup_blobs.side_effect = observe_receipt_before_cleanup
    with (
        patch.object(service, "settle_fork_operation_receipt", new=fail_settlement),
        patch.object(service, "get_operation_receipt", new=observe_receipt),
    ):
        async with group_http._client(group_route_app) as client:
            response = await client.post(settled_fork.path, json=settled_fork.body)

    _, settlement_receipt = receipt_reads
    assert isinstance(settlement_receipt, OperationReceiptActive)
    settled_fork.cleanup_blobs.assert_awaited_once()
    ((status, child_id, failure_code),) = receipts_before_cleanup
    assert status == "in_progress"
    assert child_id is not None
    assert failure_code is None
    settled_fork.fail_fork.assert_awaited_once()
    settled_fork.fail_receipt.assert_not_called()
    assert settled_fork.read_receipt() == ("failed", None, "operation_failed")
    assert response.status_code == 500, response.text
    assert response.json() == {
        "detail": {
            "error_type": "session_operation_terminal_failure",
            "failure_code": "operation_failed",
            "detail": "The operation failed.",
            "request_id": response.headers["X-Request-ID"],
        }
    }
    assert [session.id for session in await service.list_sessions("alice", "local")] == [sid]


@pytest.mark.asyncio
async def test_fork_lease_close_cancellation_escapes_past_the_primary(operation_store, group_route_app, settled_fork):
    """A cancellation from a fork lease close is never kept as a note on the primary.

    Settlement fails before commit, so the route compensates and then drains
    both leases with that failure in flight. The child lease close raises a
    cancellation: it escapes as itself, and the parent lease still closes.
    """
    _, _, _, service, _ = operation_store
    cancellation = asyncio.CancelledError("lease close cancelled")
    drain_leases = session_routes._close_fork_operation_leases
    original_close = SessionOperationLease.close
    drains = []
    closed_in_drain = []

    async def fail_settlement(command):
        raise RuntimeError("DB write failed")

    async def observe_drain(child, parent, primary, **kwargs):
        drains.append((child, parent, primary))
        await drain_leases(child, parent, primary, **kwargs)

    async def cancel_child_close(lease):
        await original_close(lease)
        if drains and lease is drains[-1][0]:
            closed_in_drain.append("child")
            raise cancellation
        if drains and lease is drains[-1][1]:
            closed_in_drain.append("parent")

    delivered = None
    with (
        patch.object(service, "settle_fork_operation_receipt", new=fail_settlement),
        patch.object(session_routes, "_close_fork_operation_leases", new=observe_drain),
        patch.object(SessionOperationLease, "close", new=cancel_child_close),
    ):
        async with group_http._client(group_route_app) as client:
            try:
                await client.post(settled_fork.path, json=settled_fork.body)
            except BaseException as error:
                delivered = error

    ((child, parent, primary),) = drains
    assert primary is not None
    assert delivered is cancellation
    assert closed_in_drain == ["child", "parent"]
    assert child.closed and parent.closed
    settled_fork.fail_fork.assert_awaited_once()


@pytest.mark.asyncio
async def test_fork_settle_integrity_after_commit_survives_a_close_cancellation(operation_store, group_route_app, settled_fork):
    """A close cancellation escapes as itself; the committed settlement's integrity failure is still logged."""
    _, _, _, service, _ = operation_store
    settle_and_record = service.settle_fork_operation_receipt
    original_close = SessionOperationLease.close
    integrity = AuditIntegrityError("settlement integrity failed")
    cancellation = asyncio.CancelledError("lease close cancelled")
    cancelled = []

    async def commit_then_raise(command):
        await settle_and_record(command)
        raise integrity

    async def cancel_child_close(lease):
        await original_close(lease)
        if lease.context.fence.session_id in settled_fork.settled_children:
            cancelled.append(lease)
            raise cancellation

    delivered = None
    with (
        patch.object(service, "settle_fork_operation_receipt", new=commit_then_raise),
        patch.object(SessionOperationLease, "close", new=cancel_child_close),
    ):
        async with group_http._client(group_route_app) as client:
            with capture_logs() as logs:
                try:
                    await client.post(settled_fork.path, json=settled_fork.body)
                except BaseException as error:
                    delivered = error

    assert delivered is cancellation
    pending = [record for record in logs if record["event"] == "session.fork_lease_cleanup_pending_integrity_failure"]
    assert [(record["exc_class"], record["log_level"]) for record in pending] == [("AuditIntegrityError", "error")]
    assert len(cancelled) == 1
    settled_fork.completed_child_id()
    _assert_no_fork_compensation(settled_fork)


@pytest.mark.asyncio
async def test_fork_settle_error_with_unknown_outcome_raises_original_without_compensation(operation_store, group_route_app, settled_fork):
    _, _, _, service, _ = operation_store
    settle_and_record = service.settle_fork_operation_receipt
    get_receipt = service.get_operation_receipt
    settle_error = RuntimeError("after commit")
    reread_error = OperationalError("receipt read", None, RuntimeError("read failed"))
    delivered = []

    async def commit_then_raise(command):
        await settle_and_record(command)
        raise settle_error

    async def fail_read_after_commit(**kwargs):
        # The reservation helper reads the receipt before it claims it.
        if settled_fork.settled_children:
            raise reread_error
        return await get_receipt(**kwargs)

    async def observe_error(scope, receive, send):
        try:
            await group_route_app(scope, receive, send)
        except RuntimeError as error:
            delivered.append(error)
            raise

    with (
        patch.object(service, "settle_fork_operation_receipt", new=commit_then_raise),
        patch.object(service, "get_operation_receipt", side_effect=fail_read_after_commit) as read,
    ):
        async with group_http._client(observe_error) as client:
            response = await client.post(settled_fork.path, json=settled_fork.body)

    _assert_no_fork_compensation(settled_fork)
    settled_fork.completed_child_id()
    _assert_fault_response(response)
    (delivered_error,) = delivered
    assert delivered_error is settle_error
    assert settle_error.__cause__ is None
    assert settle_error.__context__ is None
    reservation_read, settlement_read = read.await_args_list
    assert reservation_read == settlement_read
    telemetry = group_route_app.state.sessions_telemetry
    assert telemetry.fork_settle_reread_failed_total.calls == [(1, {"outcome": "read_error", "exc_class": "OperationalError"}, None)]
    assert telemetry.fork_settle_error_after_commit_total.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "missing", "unknown"])
async def test_fork_settle_error_with_failed_or_missing_receipt_raises_original(operation_store, group_route_app, settled_fork, outcome):
    """Only a still-active receipt is compensated after a settlement error.

    A failed receipt is written through the real store. The store refuses to
    delete a receipt that has events, so a missing receipt after reservation
    means a corrupt store: the settlement read returns None, the reader's own
    result for an absent row, and the arm raises the original error.
    """
    engine, _, _, service, sid = operation_store
    get_receipt = service.get_operation_receipt
    settle_error = RuntimeError("settlement failed")
    receipt_reads = []
    delivered = []

    unknown_receipt = object()

    async def change_receipt_then_raise(command):
        if outcome == "failed":
            # The real reader verifies the terminal event hash as well as the row.
            with engine.begin() as conn:
                settle_operation_receipt(
                    conn,
                    command.authority.parent.receipt_fence,
                    now=database_now(conn),
                    actor="test",
                    failure_code="operation_failed",
                )
        elif outcome == "missing":
            # Sentinel: the append-only event chain refuses the receipt's deletion.
            receipts = session_operation_receipts_table
            with pytest.raises(IntegrityError, match="append-only"), engine.begin() as conn:
                conn.execute(
                    receipts.delete().where(receipts.c.session_id == str(sid), receipts.c.operation_id == settled_fork.body["operation_id"])
                )
            assert settled_fork.read_receipt()[0] == "in_progress"
        raise settle_error

    async def observe_receipt(**kwargs):
        receipt = await get_receipt(**kwargs)
        if outcome == "missing" and receipt_reads:
            # The settlement read reports the absent row a corrupt store would leave.
            assert isinstance(receipt, OperationReceiptActive)
            receipt = None
        if outcome == "unknown" and receipt_reads:
            # A receipt shape the route does not know must never reach compensation.
            receipt = unknown_receipt
        receipt_reads.append(receipt)
        return receipt

    async def observe_error(scope, receive, send):
        try:
            await group_route_app(scope, receive, send)
        except RuntimeError as error:
            delivered.append(error)
            raise

    with (
        patch.object(service, "settle_fork_operation_receipt", new=change_receipt_then_raise),
        patch.object(service, "get_operation_receipt", new=observe_receipt),
    ):
        async with group_http._client(observe_error) as client:
            response = await client.post(settled_fork.path, json=settled_fork.body)

    # The reservation read comes first; the settlement read is the last. No retry may follow.
    _, settlement_receipt = receipt_reads
    if outcome == "failed":
        assert isinstance(settlement_receipt, OperationReceiptFailed)
    elif outcome == "missing":
        assert settlement_receipt is None
    else:
        assert settlement_receipt is unknown_receipt
    _assert_no_fork_compensation(settled_fork)
    (delivered_error,) = delivered
    assert delivered_error is settle_error
    assert delivered_error.__cause__ is None
    assert delivered_error.__context__ is None
    _assert_fault_response(response)
    telemetry = group_route_app.state.sessions_telemetry
    expected_reread_calls = [] if outcome == "unknown" else [(1, {"outcome": outcome, "exc_class": "RuntimeError"}, None)]
    assert telemetry.fork_settle_reread_failed_total.calls == expected_reread_calls
    assert telemetry.fork_settle_error_after_commit_total.calls == []


@pytest.mark.asyncio
async def test_fork_reservation_reduces_without_rejoining(operation_store, group_route_app, expired_releases):
    engine, _, _, service, sid = operation_store
    body = await _fork_request(service, sid)
    reserve = service.reserve_operation_receipt
    attempts = []

    async def expire_first_reservation(*args, session_operation_context, **kwargs):
        attempts.append(session_operation_context)
        if len(attempts) == 1:
            group_http._expire_fence(engine, session_operation_context)
        return await reserve(*args, session_operation_context=session_operation_context, **kwargs)

    with patch.object(service, "reserve_operation_receipt", new=expire_first_reservation):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/fork", json=body)

    assert len(attempts) == 1, "A grouped reservation loss must leave the route without rejoining"
    assert expired_releases == attempts
    group_http._assert_fence_response(response)


@pytest.mark.asyncio
async def test_fork_reservation_integrity_diagnostic_uses_request_operation_id(operation_store, group_route_app):
    _, _, _, service, sid = operation_store
    body = await _fork_request(service, sid)
    integrity = AuditIntegrityError("fork reservation integrity failure")
    handle_integrity = group_route_app.exception_handlers[AuditIntegrityError]
    delivered = []

    async def observe_integrity(request, error):
        delivered.append(error)
        return await handle_integrity(request, error)

    group_route_app.add_exception_handler(AuditIntegrityError, observe_integrity)
    with (
        patch.object(service, "reserve_operation_receipt", side_effect=integrity) as reserve,
        patch.object(session_routes, "_log_last_resort_diagnostic") as diagnostic,
    ):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/fork", json=body)

    reserve.assert_awaited_once()
    group_http._assert_integrity_response(response)
    assert delivered == [integrity]
    diagnostic.assert_called_once()
    assert diagnostic.call_args.args[1] == "session.fork_rewrite_integrity_error"
    assert diagnostic.call_args.kwargs["operation_id"] == body["operation_id"]


@pytest.mark.asyncio
async def test_fork_cleanup_presents_integrity_leaf(operation_store, group_route_app, expired_releases):
    engine, _, _, service, sid = operation_store
    body = await _fork_request(service, sid)
    adopt = SessionOperationLease.adopt_fork_child
    children = []
    integrity = AuditIntegrityError("owned fork child failed")
    delivered = []
    handle_integrity = group_route_app.exception_handlers[AuditIntegrityError]

    async def fail_owned_work():
        raise integrity

    async def adopt_and_register(*args, **kwargs):
        child = await adopt(*args, **kwargs)
        children.append(child)
        child.create_task(fail_owned_work())
        return child

    async def interrupt_copy(*args, **kwargs):
        (child,) = children
        group_http._expire_fence(engine, child.context)
        # Bypass ordinary fork failure settlement so reverse-close owns
        # both observations from this still-open child lease.
        raise asyncio.CancelledError("copy interrupted")

    async def observe_integrity(request, error):
        delivered.append(error)
        return await handle_integrity(request, error)

    group_route_app.state.blob_service = SimpleNamespace(copy_blobs_for_fork=interrupt_copy)
    group_route_app.add_exception_handler(AuditIntegrityError, observe_integrity)
    with patch.object(SessionOperationLease, "adopt_fork_child", new=adopt_and_register):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/fork", json=body)

    (child,) = children
    assert child.closed
    assert expired_releases == [child.context]
    assert delivered == [integrity]
    assert integrity.__cause__ is None
    group_http._assert_integrity_response(response)


@pytest.mark.asyncio
async def test_fork_cleanup_records_original_nonintegrity_group_before_reduction(operation_store):
    _, _, _, service, sid = operation_store
    lease = await lease_http._acquire(service, sid)
    refusal = StarletteHTTPException(422)
    original = ExceptionGroup("owned fork work failed", [SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED), refusal])
    recorded = []

    async def fail_owned_work():
        raise original

    def observe_diagnostic(*args, **kwargs):
        recorded.append(sys.exception())

    lease.create_task(fail_owned_work())
    with (
        patch.object(session_routes, "_log_last_resort_diagnostic", new=observe_diagnostic),
        pytest.raises(StarletteHTTPException) as presented,
    ):
        await session_routes._close_fork_operation_leases(lease, None, None)

    assert lease.closed
    assert recorded == [original]
    assert presented.value is refusal
    assert refusal.__context__ is None


@pytest.mark.asyncio
async def test_delete_propagates_single_archive_fault_without_group_reduction(operation_store, group_route_app):
    _, _, _, service, sid = operation_store
    execution = _execution_service()
    execution.get_session_lock.return_value = asyncio.Lock()
    group_route_app.state.execution_service = execution
    fault = LookupError("archive failed")
    with (
        patch.object(service, "archive_session", side_effect=fault),
        patch.object(session_routes, "reduce_for_http", wraps=reduce_for_http) as reduce_group,
    ):
        async with group_http._client(group_route_app, raise_app_exceptions=True) as client:
            with pytest.raises(LookupError) as raised:
                await client.delete(f"/api/sessions/{sid}")
    assert raised.value is fault
    reduce_group.assert_not_called()
    execution.cleanup_session_lock.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["receipt", "fence", "fault"])
async def test_delete_reduces_archive_escape(operation_store, group_route_app, expired_releases, failure):
    engine, repository, _, service, sid = operation_store
    execution_service = _execution_service()
    execution_service.get_session_lock.return_value = asyncio.Lock()
    group_route_app.state.execution_service = execution_service
    if failure == "receipt":
        async with await lease_http._acquire(service, sid) as setup:
            await service.reserve_operation_receipt(
                session_id=sid,
                operation_id=str(uuid4()),
                kind="state_revert",
                request_hash="a" * 64,
                actor="composer_route",
                lease_seconds=30,
                session_operation_context=setup.context,
            )

    mutate = repository.mutate
    archive = service.archive_session
    archived_errors = []
    rendered = []
    fault = KeyError("archive decision failed")
    handle_http = group_route_app.exception_handlers[StarletteHTTPException]

    def archive_decision(context, operation):
        assert context.operation_kind is SessionOperationKind.ARCHIVE
        if failure != "receipt":
            group_http._expire_fence(engine, context)
            if failure == "fault":
                raise fault
        try:
            return mutate(context, operation)
        except SessionReceiptInProgressError:
            group_http._expire_fence(engine, context)
            raise

    async def observe_archive(*args, **kwargs):
        try:
            await archive(*args, **kwargs)
        except ExceptionGroup as original:
            archived_errors.append(original)
            raise

    async def observe_http(request, error):
        rendered.append(error)
        return await handle_http(request, error)

    group_route_app.add_exception_handler(StarletteHTTPException, observe_http)
    with patch.object(repository, "mutate", new=archive_decision), patch.object(service, "archive_session", new=observe_archive):
        async with group_http._client(group_route_app) as client:
            response = await client.delete(f"/api/sessions/{sid}")

    assert len(expired_releases) == 1
    (original,) = archived_errors
    first, close = group_http.originals(original)
    assert isinstance(close, SessionOperationFenceLost)
    assert close.reason is FenceLossReason.LEASE_EXPIRED
    if failure == "receipt":
        assert isinstance(first, SessionReceiptInProgressError)
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": "Cannot archive a session while a session operation is in progress."}
        (http_error,) = rendered
        assert http_error.__cause__ is first
    elif failure == "fence":
        assert isinstance(first, SessionOperationFenceLost)
        group_http._assert_fence_response(response)
    else:
        assert first is fault
        _assert_fault_response(response)
    assert (await service.get_session(sid)).archived_at is None


async def _revert_request(service, sid):
    target = await _save_test_composition_state(service, sid, group_http._restorable_state("csv", "before"), provenance="session_seed")
    await _save_test_composition_state(service, sid, group_http._restorable_state("json", "after"), provenance="session_seed")
    return {"operation_id": str(uuid4()), "state_id": str(target.id)}


def _assert_revert_failure(response, failure):
    if failure == "fence" or failure == "terminal-receipt":
        group_http._assert_fence_response(response)
    elif failure == "integrity":
        group_http._assert_integrity_response(response)
    else:
        _assert_fault_response(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["fence", "integrity", "fault"])
async def test_revert_reservation_reduces_final_escape(operation_store, group_route_app, expired_releases, failure):
    engine, _, _, service, sid = operation_store
    body = await _revert_request(service, sid)
    reserve = service.reserve_operation_receipt
    attempted = []

    async def expired_reservation(*args, session_operation_context, **kwargs):
        attempted.append(session_operation_context)
        group_http._expire_fence(engine, session_operation_context)
        if failure == "integrity":
            raise AuditIntegrityError("receipt reservation audit failed")
        if failure == "fault":
            raise KeyError("receipt reservation failed")
        return await reserve(*args, session_operation_context=session_operation_context, **kwargs)

    with patch.object(service, "reserve_operation_receipt", new=expired_reservation):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/state/revert", json=body)

    assert len(attempted) == 1
    assert expired_releases == attempted
    _assert_revert_failure(response, failure)


@pytest.mark.asyncio
async def test_revert_reservation_hands_a_stored_review_refusal_to_the_client(operation_store, group_route_app):
    _engine, _, _, service, sid = operation_store
    body = await _revert_request(service, sid)
    attempted = []

    async def refuse_in_reservation(*args, session_operation_context, **kwargs):
        attempted.append(session_operation_context)
        raise UnregisteredStoredDecisionReviewError(component_id="node", user_term="retired term")

    with patch.object(service, "reserve_operation_receipt", new=refuse_in_reservation):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/state/revert", json=body)

    assert len(attempted) == 1
    assert response.status_code == 409, response.text
    body = response.json()
    assert type(body["detail"].pop("request_id")) is str
    assert body == {"detail": EARLIER_RELEASE_PUBLIC_DETAIL}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["fence", "integrity", "fault", "terminal-receipt"])
async def test_revert_guard_reduces_final_escape(operation_store, group_route_app, expired_releases, failure):
    engine, repository, _, service, sid = operation_store
    body = await _revert_request(service, sid)
    fail_receipt = service.fail_operation_receipt
    attempted = []

    async def fail_in_guard(*args, session_operation_context, **kwargs):
        attempted.append(session_operation_context)
        group_http._expire_fence(engine, session_operation_context)
        if failure == "fence":
            # A completed receipt masks the lease check in the actual fail
            # operation. Supply the real authority failure at this seam so
            # the unchanged guard joins it with its independent close loss.
            repository.compare_and_swap(session_operation_context)
            pytest.fail("The expired lease unexpectedly passed its authority check")
        if failure == "integrity":
            raise AuditIntegrityError("receipt read failed integrity")
        if failure == "fault":
            raise KeyError("receipt cleanup failed")
        return await fail_receipt(*args, session_operation_context=session_operation_context, **kwargs)

    with patch.object(service, "fail_operation_receipt", new=fail_in_guard):
        async with group_http._client(group_route_app) as client:
            response = await client.post(f"/api/sessions/{sid}/state/revert", json=body)

    assert len(attempted) == 1
    assert expired_releases == attempted
    _assert_revert_failure(response, failure)
    head = await service.get_current_state(sid)
    assert head is not None and str(head.derived_from_state_id) == body["state_id"]
