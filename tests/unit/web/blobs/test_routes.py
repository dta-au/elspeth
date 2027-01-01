"""Tests for blob REST API routes — upload, download, IDOR, MIME enforcement.

Security boundaries tested:
- IDOR protection: blobs cannot be accessed across session boundaries
- storage_path exclusion: internal filesystem paths never leak to API consumers
- MIME type allowlist: only data-oriented types accepted (no executables, images)
- Size limit enforcement: prevents resource exhaustion via oversized uploads
- Content-Disposition header: safe download filename for audit evidence export
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import structlog
from fastapi import FastAPI
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.blobs import routes as blob_routes
from elspeth.web.blobs.prompt_text_routes import create_prompt_text_router
from elspeth.web.blobs.protocol import BlobPendingProposalError
from elspeth.web.blobs.routes import create_blobs_router
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.config import WebSettings
from elspeth.web.coordination.quota_authority import begin_provider_attempt_on_connection
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import session_operation_receipts_table, sessions_table
from elspeth.web.sessions.routes import create_session_router
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity, wire_test_pipeline_user_authority
from tests.helpers.stage_entry import require_stage_entry
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness

# ---------------------------------------------------------------------------
# Test app factory
# ---------------------------------------------------------------------------


def _make_app(
    tmp_path,
    user_id: str = "alice",
    max_upload_bytes: int = 10 * 1024 * 1024,
) -> tuple[FastAPI, SessionServiceImpl, BlobServiceImpl]:
    """Create a test app with session and blob routes."""
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id=user_id)
    session_service = FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )
    blob_service = BlobServiceImpl(engine, tmp_path)

    app = FastAPI()

    identity = UserIdentity(user_id=user_id, username=user_id)

    async def mock_user():
        return identity

    app.dependency_overrides[get_current_user] = mock_user

    settings = WebSettings(
        data_dir=tmp_path,
        max_upload_bytes=max_upload_bytes,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    app.state.settings = settings
    wire_test_pipeline_user_authority(app, identity_id=user_id, engine=engine)
    app.state.session_service = session_service
    app.state.blob_service = blob_service

    from elspeth.web.middleware.rate_limit import ComposerRateLimiter

    app.state.rate_limiter = ComposerRateLimiter(limit=100)

    app.include_router(create_session_router())
    app.include_router(create_blobs_router())
    app.include_router(create_prompt_text_router())

    return app, session_service, blob_service


def _create_session(client: TestClient, title: str = "Test") -> str:
    """Create a session and return its ID."""
    resp = client.post("/api/sessions", json={"title": title})
    assert resp.status_code == 201
    session_id: str = resp.json()["id"]
    return session_id


def _upload_blob(
    client: TestClient,
    session_id: str,
    content: bytes = b"col1,col2,col3\na,b,c",
    filename: str = "data.csv",
    content_type: str = "text/csv",
) -> dict[str, Any]:
    """Upload a blob and return the response body."""
    resp = client.post(
        f"/api/sessions/{session_id}/blobs",
        files={"file": (filename, io.BytesIO(content), content_type)},
    )
    assert resp.status_code == 201
    body: dict[str, Any] = resp.json()
    return body


def _insert_session_fork_operation(blob_service: BlobServiceImpl, session_id: str, *, status: str) -> str:
    """Persist one valid session-fork operation for a REST retention test."""
    operation_id = str(uuid4())
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "session_id": session_id,
        "operation_id": operation_id,
        "kind": "session_fork",
        "status": status,
        "request_hash": "f" * 64,
        "attempt": 1,
        "created_at": now,
        "updated_at": now,
    }
    if status == "in_progress":
        values.update(lease_token="fork-lease", lease_expires_at=now + timedelta(hours=1))
    elif status == "failed":
        values.update(settled_at=now, failure_code="operation_failed")
    elif status == "completed":
        target_session_id = str(uuid4())
        with blob_service._engine.begin() as conn:
            conn.execute(
                sessions_table.insert().values(
                    id=target_session_id,
                    user_id="alice",
                    auth_provider_type="local",
                    title="Fork child",
                    forked_from_session_id=session_id,
                    created_at=now,
                    updated_at=now,
                )
            )
        values.update(
            settled_at=now,
            result_session_id=target_session_id,
            response_hash="e" * 64,
        )
    else:
        raise AssertionError(f"unsupported test fork status {status!r}")
    with blob_service._engine.begin() as conn:
        conn.execute(session_operation_receipts_table.insert().values(**values))
    return operation_id


# ---------------------------------------------------------------------------
# Upload tests
# ---------------------------------------------------------------------------


class TestUploadBlob:
    """Blob upload: creation, MIME validation, size enforcement."""

    def test_upload_blob_returns_201_with_metadata(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        body = _upload_blob(client, session_id)

        assert "id" in body
        assert body["filename"] == "data.csv"
        assert body["mime_type"] == "text/csv"
        assert body["status"] == "ready"
        # storage_path MUST NOT be in the response — internal implementation detail
        assert "storage_path" not in body

    def test_upload_blob_rejects_disallowed_mime_type(self, tmp_path) -> None:
        """MIME allowlist: image/gif is neither a data format nor an
        approved binary document (jpeg/png/pdf are admitted since
        elspeth-0c6a343921 through the signature-verified binary branch)."""
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("anim.gif", io.BytesIO(b"GIF89a\x00"), "image/gif")},
        )
        assert resp.status_code == 415

    def test_upload_csv_with_excel_mime_accepted(self, tmp_path) -> None:
        """Browsers report .csv as application/vnd.ms-excel on Windows.

        The server-side content sniff detects text/csv from the actual
        content, overriding the browser's (untrusted) MIME declaration.
        """
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("data.csv", io.BytesIO(b"name,age,city\nAlice,30,London"), "application/vnd.ms-excel")},
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["mime_type"] == "text/csv"

    def test_upload_csv_with_octet_stream_mime_accepted(self, tmp_path) -> None:
        """Some browsers send application/octet-stream for unknown extensions."""
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("data.csv", io.BytesIO(b"x,y,z\n1,2,3"), "application/octet-stream")},
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["mime_type"] == "text/csv"

    def test_upload_blob_enforces_size_limit(self, tmp_path) -> None:
        """Resource exhaustion: oversized uploads rejected before full read."""
        app, _, _ = _make_app(tmp_path, max_upload_bytes=100)
        client = TestClient(app)
        session_id = _create_session(client)

        big_content = b"x" * 200
        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("big.csv", io.BytesIO(big_content), "text/csv")},
        )
        assert resp.status_code == 413


# ---------------------------------------------------------------------------
# List and metadata
# ---------------------------------------------------------------------------


class TestListAndMetadata:
    """Blob listing and metadata retrieval."""

    def test_session_blob_list_defaults_to_100(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        parameters = app.openapi()["paths"]["/api/sessions/{session_id}/blobs"]["get"]["parameters"]
        limit = next(parameter for parameter in parameters if parameter["name"] == "limit")
        assert limit["schema"]["default"] == 100

    def test_list_blobs_returns_session_blobs(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        _upload_blob(client, session_id, filename="a.csv")
        _upload_blob(client, session_id, filename="b.csv")

        resp = client.get(f"/api/sessions/{session_id}/blobs")
        assert resp.status_code == 200
        assert len(resp.json()) == 2

    def test_get_blob_metadata_excludes_storage_path(self, tmp_path) -> None:
        """storage_path is an internal detail — never exposed to API consumers."""
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        blob = _upload_blob(client, session_id)
        blob_id = blob["id"]

        resp = client.get(f"/api/sessions/{session_id}/blobs/{blob_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert "storage_path" not in body
        assert body["filename"] == "data.csv"


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


class TestDownloadBlob:
    """Blob download: content integrity and Content-Disposition header."""

    def test_download_blob_returns_content(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        content = b"col1,col2\n1,2\n3,4"
        blob = _upload_blob(client, session_id, content=content)
        blob_id = blob["id"]

        resp = client.get(f"/api/sessions/{session_id}/blobs/{blob_id}/content")
        assert resp.status_code == 200
        assert resp.content == content

    def test_download_content_disposition_header(self, tmp_path) -> None:
        """RFC 5987 encoded filename in Content-Disposition for safe export."""
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        blob = _upload_blob(client, session_id, filename="data.csv")
        blob_id = blob["id"]

        resp = client.get(f"/api/sessions/{session_id}/blobs/{blob_id}/content")
        assert resp.status_code == 200
        cd = resp.headers.get("content-disposition", "")
        assert "attachment" in cd
        assert "data.csv" in cd
        response = app.openapi()["paths"]["/api/sessions/{session_id}/blobs/{blob_id}/content"]["get"]["responses"]["200"]
        assert resp.headers["content-type"].split(";")[0] in response["content"]
        assert all(name in resp.headers for name in response["headers"])


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


class TestPreviewBlob:
    """Blob preview: bounded inline read, not a full download."""

    def test_preview_returns_bounded_prefix_without_full_content_read(self, tmp_path, monkeypatch) -> None:
        app, _, blob_service = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)
        content = b"a" * 6000
        blob = _upload_blob(client, session_id, content=content, content_type="text/plain", filename="large.txt")

        async def fail_full_read(blob_id):
            raise AssertionError(f"preview must not call read_blob_content({blob_id})")

        monkeypatch.setattr(blob_service, "read_blob_content", fail_full_read)

        resp = client.get(f"/api/sessions/{session_id}/blobs/{blob['id']}/preview?limit=5000")

        assert resp.status_code == 200
        assert resp.content == b"a" * 5000
        assert resp.headers["x-preview-truncated"] == "true"
        assert resp.headers["x-preview-limit"] == "5000"


class TestDeleteBlob:
    def test_live_delete_requires_human_archive_custody(self, tmp_path, monkeypatch) -> None:
        """blobs/routes.py:543 and sessions/composer_effect_receipts.py:103 bind a human delete."""
        app, sessions, service = _make_app(tmp_path)
        client = TestClient(app)
        sid = _create_session(client)
        blob = _upload_blob(client, sid)
        url = f"/api/sessions/{sid}/blobs/{blob['id']}"
        delete = service.delete_blob
        fences = []

        async def observe(blob_id, *, session_operation_context, origin):
            assert type(origin) is UserRequest
            assert session_operation_context.operation_kind is SessionOperationKind.ARCHIVE
            assert session_operation_context.fence.session_id == sid
            fences.append(session_operation_context.fence)
            if len(fences) == 1:
                with service._engine.begin() as conn:
                    begin_provider_attempt_on_connection(
                        conn,
                        session_operation_context=session_operation_context,
                        source="composer",
                        policy=sessions._chargeable_admission_policy,
                    )
            await delete(blob_id, session_operation_context=session_operation_context, origin=origin)

        monkeypatch.setattr(service, "delete_blob", observe)
        try:
            with pytest.raises(AuditIntegrityError, match="User effect origin has Composer provider custody"):
                client.delete(url)
        finally:
            assert len(fences) == 1
        assert client.get(f"{url}/content").content == b"col1,col2,col3\na,b,c"
        assert client.delete(url).status_code == 204
        assert len(fences) == 2 and fences[1].operation_epoch > fences[0].operation_epoch
        assert client.get(f"{url}/content").status_code == 404

    @pytest.mark.parametrize(
        ("fork_status", "expected_status"),
        [("in_progress", 409), ("completed", 204), ("failed", 204)],
    )
    def test_session_fork_retention_lifecycle(self, tmp_path, fork_status: str, expected_status: int) -> None:
        app, _, blob_service = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)
        blob = _upload_blob(client, session_id)
        operation_id = _insert_session_fork_operation(blob_service, session_id, status=fork_status)

        response = client.delete(f"/api/sessions/{session_id}/blobs/{blob['id']}")

        assert response.status_code == expected_status
        if fork_status == "in_progress":
            assert operation_id in response.json()["detail"]
            assert client.get(f"/api/sessions/{session_id}/blobs/{blob['id']}/content").status_code == 200
        else:
            assert client.get(f"/api/sessions/{session_id}/blobs/{blob['id']}/content").status_code == 404

    def test_pending_proposal_conflict_returns_409(self, tmp_path, monkeypatch) -> None:
        app, _, blob_service = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)
        blob = _upload_blob(client, session_id)

        async def reject_pending_proposal(blob_id, *, session_operation_context, origin) -> None:
            entered()
            assert type(origin) is UserRequest
            del session_operation_context
            raise BlobPendingProposalError(str(blob_id), proposal_id="proposal-pending")

        monkeypatch.setattr(blob_service, "delete_blob", reject_pending_proposal)

        with require_stage_entry() as entered:
            response = client.delete(f"/api/sessions/{session_id}/blobs/{blob['id']}")

        assert response.status_code == 409
        assert "proposal-pending" in response.json()["detail"]


# ---------------------------------------------------------------------------
# IDOR protection — CRITICAL security boundary
# ---------------------------------------------------------------------------


class TestIDORProtection:
    """IDOR: blob access from a different session must return 404, not the blob.

    These tests protect against the most dangerous class of authorization
    bypass: accessing another user's audit evidence by guessing blob IDs.
    404 (not 403) prevents information leakage about blob existence.
    """

    def _make_two_session_app(self, tmp_path) -> tuple[TestClient, TestClient]:
        """Create shared-DB app with two users, each with a session."""
        engine = create_session_engine(
            "sqlite:///:memory:",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        initialize_session_schema(engine)
        session_service = FencedSessionServiceHarness(
            engine,
            telemetry=build_sessions_telemetry(),
            log=structlog.get_logger("test"),
        )
        blob_service = BlobServiceImpl(engine, tmp_path)

        settings = WebSettings(
            data_dir=tmp_path,
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        def make_app_for_user(uid: str) -> FastAPI:
            with engine.begin() as conn:
                ensure_test_identity(conn, identity_id=uid)
            app = FastAPI()
            identity = UserIdentity(user_id=uid, username=uid)

            async def mock_user():
                return identity

            app.dependency_overrides[get_current_user] = mock_user
            app.state.session_service = session_service
            app.state.blob_service = blob_service
            app.state.settings = settings
            wire_test_pipeline_user_authority(app, identity_id=uid, engine=engine)

            from elspeth.web.middleware.rate_limit import ComposerRateLimiter

            app.state.rate_limiter = ComposerRateLimiter(limit=100)

            app.include_router(create_session_router())
            app.include_router(create_blobs_router())
            app.include_router(create_prompt_text_router())
            return app

        alice_app = make_app_for_user("alice")
        bob_app = make_app_for_user("bob")

        return TestClient(alice_app), TestClient(bob_app)

    def test_blob_access_from_wrong_session_returns_404(self, tmp_path) -> None:
        """GET metadata for another user's blob returns 404."""
        alice, bob = self._make_two_session_app(tmp_path)

        alice_session = _create_session(alice, "Alice Session")
        bob_session = _create_session(bob, "Bob Session")
        blob = _upload_blob(alice, alice_session)

        resp = bob.get(f"/api/sessions/{bob_session}/blobs/{blob['id']}")
        assert resp.status_code == 404

    def test_blob_delete_from_wrong_session_is_a_no_op_204(self, tmp_path) -> None:
        """DELETE another user's blob is indistinguishable from deleting a missing one.

        The service reads as the caller's session fence, so a foreign blob is
        a ``BlobNotFoundError`` there, and the fenced route's delete is
        idempotent (a missing blob is 204, the cleanup-capable shape the
        contract gate mandates). The same 204 for "missing" and "not yours"
        leaks nothing; the blob itself is untouched.
        """
        alice, bob = self._make_two_session_app(tmp_path)

        alice_session = _create_session(alice, "Alice Session")
        bob_session = _create_session(bob, "Bob Session")
        blob = _upload_blob(alice, alice_session)

        resp = bob.delete(f"/api/sessions/{bob_session}/blobs/{blob['id']}")
        assert resp.status_code == 204
        missing = bob.delete(f"/api/sessions/{bob_session}/blobs/{uuid4()}")
        assert missing.status_code == 204
        assert alice.get(f"/api/sessions/{alice_session}/blobs/{blob['id']}/content").content

    def test_blob_download_from_wrong_session_returns_404(self, tmp_path) -> None:
        """GET content for another user's blob returns 404."""
        alice, bob = self._make_two_session_app(tmp_path)

        alice_session = _create_session(alice, "Alice Session")
        bob_session = _create_session(bob, "Bob Session")
        blob = _upload_blob(alice, alice_session)

        resp = bob.get(f"/api/sessions/{bob_session}/blobs/{blob['id']}/content")
        assert resp.status_code == 404

    def test_blob_preview_from_wrong_session_returns_404(self, tmp_path) -> None:
        """GET bounded preview for another user's blob returns 404."""
        alice, bob = self._make_two_session_app(tmp_path)

        alice_session = _create_session(alice, "Alice Session")
        bob_session = _create_session(bob, "Bob Session")
        blob = _upload_blob(alice, alice_session)

        resp = bob.get(f"/api/sessions/{bob_session}/blobs/{blob['id']}/preview")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Blob lifecycle enforcement — download guard (elspeth-182cbb262b)
# ---------------------------------------------------------------------------


class TestDownloadLifecycleGuard:
    """Download route must reject non-ready blobs with 409 Conflict.

    Bug: elspeth-182cbb262b — download_blob_content serves blobs that
    are still pending or already error, because the route never enforces
    the blob lifecycle before reading storage.

    Uses direct DB seeding (not asyncio service calls) to create
    non-ready blobs — avoids the deprecated asyncio.get_event_loop()
    pattern and matches the established test style in test_service.py.
    """

    @staticmethod
    def _seed_blob(
        engine,
        session_id: str,
        blob_id: str,
        status: str,
        storage_path: str,
        content_hash: str | None = None,
        size_bytes: int = 0,
    ) -> None:
        """Insert a blob row directly into the DB for test setup."""
        from datetime import UTC, datetime

        from elspeth.web.sessions.models import blobs_table

        with engine.begin() as conn:
            conn.execute(
                blobs_table.insert().values(
                    id=blob_id,
                    session_id=session_id,
                    filename="output.csv",
                    mime_type="text/csv",
                    size_bytes=size_bytes,
                    content_hash=content_hash,
                    storage_path=storage_path,
                    created_at=datetime.now(UTC),
                    created_by="pipeline",
                    source_description="test",
                    status=status,
                )
            )

    def test_download_pending_blob_returns_409(self, tmp_path) -> None:
        """Pending blob: content not finalized, download must be rejected."""
        from uuid import uuid4

        app, _, blob_service = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        blob_id = str(uuid4())
        storage = tmp_path / "blobs" / session_id / f"{blob_id}_output.csv"
        storage.parent.mkdir(parents=True, exist_ok=True)
        storage.write_bytes(b"not-yet-finalized")

        self._seed_blob(blob_service._engine, session_id, blob_id, "pending", str(storage))

        resp = client.get(f"/api/sessions/{session_id}/blobs/{blob_id}/content")
        assert resp.status_code == 409, f"Expected 409 Conflict for pending blob, got {resp.status_code}"
        assert "pending" in resp.json()["detail"]

    def test_download_error_blob_returns_409(self, tmp_path) -> None:
        """Error blob: run failed, content must not be served."""
        from uuid import uuid4

        app, _, blob_service = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        blob_id = str(uuid4())
        storage = tmp_path / "blobs" / session_id / f"{blob_id}_output.csv"
        storage.parent.mkdir(parents=True, exist_ok=True)
        storage.write_bytes(b"partial-output")

        self._seed_blob(blob_service._engine, session_id, blob_id, "error", str(storage))

        resp = client.get(f"/api/sessions/{session_id}/blobs/{blob_id}/content")
        assert resp.status_code == 409, f"Expected 409 Conflict for error blob, got {resp.status_code}"
        assert "error" in resp.json()["detail"]

    def test_download_ready_blob_still_works(self, tmp_path) -> None:
        """Sanity check: ready blobs are still downloadable after the guard."""
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        content = b"col1,col2\n1,2"
        blob = _upload_blob(client, session_id, content=content)

        resp = client.get(f"/api/sessions/{session_id}/blobs/{blob['id']}/content")
        assert resp.status_code == 200
        assert resp.content == content

    def test_download_tampered_blob_returns_500(self, tmp_path) -> None:
        """Integrity failure: tampered file on disk returns 500, not content."""
        from pathlib import Path

        app, _, blob_service = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        # Upload a valid blob, then tamper with the backing file
        blob = _upload_blob(client, session_id, content=b"original-content")
        blob_id = blob["id"]

        # Find and tamper the backing file
        from elspeth.web.sessions.models import blobs_table

        with blob_service._engine.connect() as conn:
            row = conn.execute(blobs_table.select().where(blobs_table.c.id == blob_id)).first()
        # Tier 1 read guard — the upload we just made cannot have vanished;
        # a None here would indicate a catastrophic test-harness bug
        # (concurrent delete, DB corruption).  Crash offensively rather
        # than carry the Optional through the tamper sequence.
        assert row is not None, f"blob {blob_id} vanished between upload and tamper"
        Path(row.storage_path).write_bytes(b"tampered-content")

        resp = client.get(f"/api/sessions/{session_id}/blobs/{blob_id}/content")
        assert resp.status_code == 500, f"Expected 500 for tampered blob, got {resp.status_code}"
        assert "integrity" in resp.json()["detail"].lower()

    def test_download_ready_blob_with_missing_backing_file_returns_500(self, tmp_path) -> None:
        """Ready blob metadata with a missing file must surface as integrity failure."""
        from pathlib import Path

        app, _, blob_service = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        blob = _upload_blob(client, session_id, content=b"original-content")
        blob_id = blob["id"]

        from elspeth.web.sessions.models import blobs_table

        with blob_service._engine.connect() as conn:
            row = conn.execute(blobs_table.select().where(blobs_table.c.id == blob_id)).first()
        assert row is not None, f"blob {blob_id} vanished between upload and unlink"
        Path(row.storage_path).unlink()

        resp = client.get(f"/api/sessions/{session_id}/blobs/{blob_id}/content")
        assert resp.status_code == 500, f"Expected 500 for missing backing file, got {resp.status_code}"
        assert "integrity" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# Filename validation at the HTTP boundary (elspeth-12e778e606, elspeth-3b189ef8a5)
# ---------------------------------------------------------------------------


class TestFilenameValidation:
    """Malformed filenames must produce 4xx, never 500."""

    @pytest.mark.parametrize("inline", [False, True])
    def test_blank_basename_is_explained_but_spaces_are_preserved(self, tmp_path, inline: bool) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        blobs = f"/api/sessions/{_create_session(client)}/blobs"

        def upload(name: str):
            if inline:
                return client.post(f"{blobs}/inline", json={"filename": name, "content": "a,b", "mime_type": "text/csv"})
            return client.post(blobs, files={"file": (name, io.BytesIO(b"a,b"), "text/csv")})

        for name in ("   ", "folder/   "):
            refused = upload(name)
            assert refused.status_code == 422
            assert "blank" in refused.text.lower()
        assert client.get(blobs).json() == []
        admitted = upload("my data.csv")
        assert admitted.status_code == 201
        assert admitted.json()["filename"] == "my data.csv"

    def test_multipart_upload_rejects_dotdot_filename(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("..", io.BytesIO(b"a,b,c\n1,2,3\n"), "text/csv")},
        )
        assert resp.status_code == 422
        assert "invalid filename" in resp.json()["detail"].lower()

    def test_multipart_upload_rejects_dot_filename(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": (".", io.BytesIO(b"a,b,c\n1,2,3\n"), "text/csv")},
        )
        assert resp.status_code == 422

    def test_inline_rejects_empty_filename(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs/inline",
            json={"filename": "", "content": "{}", "mime_type": "application/json"},
        )
        assert resp.status_code == 422

    def test_inline_rejects_dotdot_filename(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs/inline",
            json={"filename": "..", "content": "{}", "mime_type": "application/json"},
        )
        assert resp.status_code == 422

    def test_a_name_with_a_nul_is_refused_on_both_uploads(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        blobs = f"/api/sessions/{_create_session(client)}/blobs"
        # The client library escapes a NUL in a form field, so the form is written out here.
        form = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a\0.csv"\r\nContent-Type: text/csv\r\n\r\na,b\r\n--b--\r\n'

        multipart = client.post(blobs, content=form, headers={"content-type": "multipart/form-data; boundary=b"})
        inline = client.post(f"{blobs}/inline", json={"filename": "a\0.csv", "content": "a,b", "mime_type": "text/csv"})

        assert (multipart.status_code, inline.status_code) == (422, 422)
        assert "invalid filename" in multipart.json()["detail"].lower()
        assert client.get(blobs).json() == []


# ---------------------------------------------------------------------------
# Inline endpoint — mime_type contract (elspeth-f7daa8c016)
# ---------------------------------------------------------------------------


class TestInlineBlobRequest:
    """/blobs/inline rejects malformed bodies and uses mime_type (not content_type)."""

    def test_inline_happy_path_records_mime_type(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs/inline",
            json={
                "filename": "data.json",
                "content": '{"a": 1}',
                "mime_type": "application/json",
            },
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["filename"] == "data.json"
        assert body["mime_type"] == "application/json"

    def test_inline_happy_path_records_authenticated_user_authorship(self, tmp_path) -> None:
        """Inline REST uploads are user-authored; assistant blobs come from composer tools."""
        app, _, _ = _make_app(tmp_path, user_id="regular-user")
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs/inline",
            json={
                "filename": "data.json",
                "content": '{"a": 1}',
                "mime_type": "application/json",
            },
        )

        assert resp.status_code == 201
        assert resp.json()["created_by"] == "user"

    def test_inline_rejects_legacy_content_type_field(self, tmp_path) -> None:
        """The old `content_type` key must not silently downgrade to text/plain."""
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs/inline",
            json={
                "filename": "data.json",
                "content": '{"a": 1}',
                "content_type": "application/json",  # wrong key name
            },
        )
        # extra="forbid" + mime_type missing → 422, never a silent text/plain
        assert resp.status_code == 422

    def test_inline_rejects_unsupported_mime_type(self, tmp_path) -> None:
        """Literal-typed mime_type rejects values outside the allowlist."""
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs/inline",
            json={
                "filename": "photo.png",
                "content": "fake",
                "mime_type": "image/png",
            },
        )
        assert resp.status_code == 422

    def test_inline_default_mime_type_is_text_plain(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs/inline",
            json={"filename": "notes.txt", "content": "hello"},
        )
        assert resp.status_code == 201
        assert resp.json()["mime_type"] == "text/plain"


def test_upload_with_a_character_across_the_end_of_the_type_sample_is_accepted(tmp_path) -> None:
    """The type check looks at the first 8,192 bytes, which here end inside the letter."""
    app, _, _ = _make_app(tmp_path)
    client = TestClient(app)
    session_id = _create_session(client)

    head = b"name,age,city\nAlice,30,"
    content = head + b"x" * (8_192 - 1 - len(head)) + "\u00e9\nBob,31,Paris\n".encode()
    assert content[8_191:8_193] == "\u00e9".encode()
    resp = client.post(
        f"/api/sessions/{session_id}/blobs",
        files={"file": ("data.csv", io.BytesIO(content), "text/csv")},
    )
    assert resp.status_code == 201, resp.text
    assert (resp.json()["mime_type"], resp.json()["size_bytes"]) == ("text/csv", len(content))


# ---------------------------------------------------------------------------
# UTF-16 upload support (elspeth-3e6a7e0cdb)
# ---------------------------------------------------------------------------


class TestUTF16Uploads:
    """Non-UTF-8 text uploads with BOMs must not be rejected as binary."""

    def test_utf16_le_csv_upload_accepted(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        # UTF-16 LE BOM + 3-column CSV (the sniffer's CSV floor is 3 fields)
        content = b"\xff\xfe" + "name,age,city\nAlice,30,London\n".encode("utf-16-le")
        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("data.csv", io.BytesIO(content), "text/csv")},
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["mime_type"] == "text/csv"

    def test_utf16_be_plain_text_upload_accepted(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        content = b"\xfe\xff" + "hello world\n".encode("utf-16-be")
        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("note.txt", io.BytesIO(content), "text/plain")},
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["mime_type"] == "text/plain"


# ---------------------------------------------------------------------------
# Binary-document admission (elspeth-0c6a343921): jpeg/png/pdf uploads under
# normal blob custody, signature-verified against the DECLARED MIME type.
# ---------------------------------------------------------------------------

_JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
_PDF_BYTES = b"%PDF-1.7\n1 0 obj\n%%EOF"


class TestBinaryDocumentUpload:
    @pytest.mark.parametrize(
        ("filename", "content_type", "content"),
        [
            ("page-1.jpg", "image/jpeg", _JPEG_BYTES),
            ("page-1.png", "image/png", _PNG_BYTES),
            ("doc.pdf", "application/pdf", _PDF_BYTES),
        ],
    )
    def test_valid_binary_upload_admitted_with_full_provenance(self, tmp_path, filename: str, content_type: str, content: bytes) -> None:
        import hashlib

        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        body = _upload_blob(client, session_id, content=content, filename=filename, content_type=content_type)

        assert body["mime_type"] == content_type
        assert body["size_bytes"] == len(content)
        assert body["content_hash"] == hashlib.sha256(content).hexdigest()
        assert body["status"] == "ready"
        assert body["created_by"] == "user"
        assert body["source_description"] == "uploaded"

    def test_empty_binary_body_rejected(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("empty.png", io.BytesIO(b""), "image/png")},
        )
        assert resp.status_code == 422

    def test_binary_over_textract_inline_ceiling_rejected(self, tmp_path, monkeypatch) -> None:
        binary_ceiling = len(_PNG_BYTES) + 16
        monkeypatch.setattr(blob_routes, "BINARY_DOCUMENT_MAX_BYTES", binary_ceiling)
        # App-level limit above the binary ceiling so THIS gate is the one
        # that fires (the general limit is a separate 413).
        app, _, _ = _make_app(tmp_path, max_upload_bytes=binary_ceiling + 1024)
        client = TestClient(app)
        session_id = _create_session(client)

        oversized = _PNG_BYTES + b"\x00" * binary_ceiling
        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("big.png", io.BytesIO(oversized), "image/png")},
        )
        assert resp.status_code == 413
        assert "Textract inline ceiling" in resp.json()["detail"]

    @pytest.mark.parametrize(
        ("filename", "content_type", "content"),
        [
            # A different known signature is a mismatch, never a reclassification.
            ("fake.png", "image/png", _JPEG_BYTES),
            ("fake.jpg", "image/jpeg", _PNG_BYTES),
            # Leading bytes defeat the offset-zero rule.
            ("bom.pdf", "application/pdf", b"\xef\xbb\xbf" + _PDF_BYTES),
            ("space.pdf", "application/pdf", b" " + _PDF_BYTES),
            # An embedded signature later in the payload does not count.
            ("embedded.pdf", "application/pdf", b"garbage" + _PDF_BYTES),
            # Truncated signature.
            ("short.jpg", "image/jpeg", b"\xff\xd8"),
        ],
    )
    def test_signature_disagreement_rejected(self, tmp_path, filename: str, content_type: str, content: bytes) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": (filename, io.BytesIO(content), content_type)},
        )
        assert resp.status_code == 415
        assert "signature" in resp.json()["detail"].lower()

    @pytest.mark.parametrize(
        "content_type",
        [
            # An ASCII-only PDF decodes as UTF-8, so the text sniffer would
            # classify it text/plain; declaring a text/none MIME must not
            # smuggle a known binary signature past the binary branch's
            # declared-MIME/signature agreement and size admission.
            "text/plain",
            "application/octet-stream",
        ],
    )
    def test_binary_signature_declared_as_text_rejected(self, tmp_path, content_type: str) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("doc.pdf", io.BytesIO(_PDF_BYTES), content_type)},
        )
        assert resp.status_code == 415
        assert "signature" in resp.json()["detail"].lower()

    def test_unsupported_binary_mime_stays_rejected(self, tmp_path) -> None:
        """TIFF is a non-goal: it falls through to the text path's 415."""
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs",
            files={"file": ("doc.tiff", io.BytesIO(b"II*\x00rest"), "image/tiff")},
        )
        assert resp.status_code == 415

    def test_inline_text_route_rejects_binary_signature_content(self, tmp_path) -> None:
        """A pasted string carrying a known binary signature is the same
        declaration mismatch as the upload route's text-path smuggle."""
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs/inline",
            json={"filename": "doc.txt", "mime_type": "text/plain", "content": _PDF_BYTES.decode("ascii")},
        )
        assert resp.status_code == 415
        assert "signature" in resp.json()["detail"].lower()

    def test_inline_text_route_rejects_binary_mime(self, tmp_path) -> None:
        """The string-content inline route keeps its text-only vocabulary."""
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)

        resp = client.post(
            f"/api/sessions/{session_id}/blobs/inline",
            json={"filename": "x.png", "mime_type": "image/png", "content": "not really binary"},
        )
        assert resp.status_code == 422

    def test_binary_blob_downloads_byte_identical(self, tmp_path) -> None:
        app, _, _ = _make_app(tmp_path)
        client = TestClient(app)
        session_id = _create_session(client)
        body = _upload_blob(client, session_id, content=_PDF_BYTES, filename="doc.pdf", content_type="application/pdf")

        resp = client.get(f"/api/sessions/{session_id}/blobs/{body['id']}/content")
        assert resp.status_code == 200
        assert resp.content == _PDF_BYTES
        assert resp.headers["content-type"].startswith("application/pdf")
